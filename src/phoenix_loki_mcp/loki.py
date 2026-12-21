"""Filmworkz Loki WebSocket API client, health probe, and watchfolder manager.

Built on the Filmworkz Loki 2025.4 / 2026.1 nested-JSON WebSocket protocol on
port 9092, plus optional SSH-based config, share-mapping, and watchfolder
administration.

Safety invariants:
- `CancelAllJobs` is explicitly forbidden and blocked at the wire layer.
- Watchfolder toggles always create a timestamped SHA-256 preimage backup.
- `render_preset` supports `dry_run=True` to inspect exact wire payloads first.
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlparse

from .config import TargetSpec
from .transport import WindowsTransport, ps_quote
from .ws_client import WebSocketError, websocket_request

READ_ONLY_COMMANDS = frozenset(
    {
        "GetPresets",
        "GetJobStatus",
        "GetQueuedJobs",
        "GetInProgressJobs",
        "GetCompletedJobs",
        "GetFailedJobs",
        "GetLokiServerVersion",
        "GetLokiType",
        "GetConnectedNodesList",
        "GetDrivesInfo",
        "GetWatchFolders",
        "GetPresetsDetailed",
        "GetEffectsWithParams",
        "GetSourceClipData",
        "GetExportOptions",
        "GetPathContents",
        "GetNodePaths",
        "GetRenderingPreferences",
    }
)

WRITE_COMMANDS = frozenset(
    {
        "RenderPreset",
        "CancelJob",
        "ChangeJobPriority",
        "CreatePreset",
        "UpdatePreset",
        "DeletePreset",
        "CreateWatchFolder",
        "UpdateWatchFolder",
        "DeleteWatchFolder",
        "EnableWatchFolder",
        "DisableWatchFolder",
        "SetRenderingPreferences",
        "SetNodePaths",
        "CreateFolder",
    }
)

# Commands that target one render node and need the envelope `nodeId`.
NODE_COMMANDS = frozenset({"GetNodePaths", "GetRenderingPreferences", "SetRenderingPreferences", "SetNodePaths"})

FORBIDDEN_COMMANDS = frozenset({"CancelAllJobs"})
ALLOWED_COMMANDS = READ_ONLY_COMMANDS | WRITE_COMMANDS
VALID_STATUS_LEVELS = frozenset({"statusOnly", "statusBasic", "statusFull"})

QUEUE_COMMAND_MAP = {
    "queued": "GetQueuedJobs",
    "in_progress": "GetInProgressJobs",
    "completed": "GetCompletedJobs",
    "failed": "GetFailedJobs",
}


class LokiProtocolError(RuntimeError):
    """Raised when Loki rejects a command or returns a malformed response."""


def encode_loki_command(
    command_name: str, data: dict[str, Any] | None = None, *, node_id: str | None = None
) -> str:
    """Encode a Filmworkz Loki nested-JSON WebSocket command frame."""
    if command_name in FORBIDDEN_COMMANDS:
        raise LokiProtocolError(
            f"Loki command '{command_name}' is intentionally blocked for fleet safety."
        )
    if command_name not in ALLOWED_COMMANDS:
        raise LokiProtocolError(f"Loki command is not allowlisted: {command_name}")
    payload: dict[str, Any] = {"commandName": command_name}
    if data is not None:
        if not isinstance(data, dict):
            raise LokiProtocolError("Loki command data must be a JSON object")
        payload["data"] = json.dumps(data, separators=(",", ":"), sort_keys=True)
    if node_id:
        payload["nodeId"] = node_id
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


_HUMAN_READABLE_DATA = re.compile(r'("data"\s*:\s*)"(.*?)"(\s*,\s*\n\s*"id"\s*:)', re.S)


def _parse_human_readable(raw: str) -> dict[str, Any] | None:
    """Parse Loki 2026.1 `humanReadable` frames.

    Some commands (e.g. GetPresets, GetConnectedNodesList, GetDrivesInfo) return
    a pretty-printed envelope whose `data` string embeds unescaped JSON, which is
    not valid JSON as a whole. Lift the `data` payload out and parse the rest.
    """
    if not isinstance(raw, str):
        return None
    match = _HUMAN_READABLE_DATA.search(raw)
    if not match:
        return None
    envelope = raw[: match.start()] + match.group(1) + "null" + match.group(3) + raw[match.end():]
    try:
        outer = json.loads(envelope)
    except json.JSONDecodeError:
        return None
    if not isinstance(outer, dict):
        return None
    outer["data"] = match.group(2)
    return outer


def _lift_embedded_json(text: str, key: str) -> str:
    """Turn `"key":"{...}"` (unescaped JSON inside a string) into `"key":{...}`.

    Loki 2026.1 `GetPresetsDetailed` embeds each preset as raw JSON inside the
    `presetData` string without escaping it.
    """
    marker = f'"{key}":"'
    out: list[str] = []
    pos = 0
    while True:
        start = text.find(marker, pos)
        if start < 0 or start + len(marker) >= len(text) or text[start + len(marker)] not in "{[":
            out.append(text[pos:])
            return "".join(out)
        body_start = start + len(marker)
        depth = 0
        in_str = False
        esc = False
        end = -1
        for i in range(body_start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end < 0 or end + 1 >= len(text) or text[end + 1] != '"':
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos:start] + f'"{key}":' + text[body_start : end + 1])
        pos = end + 2


def decode_loki_response(raw: str | bytes) -> dict[str, Any]:
    """Decode a Filmworkz Loki WebSocket response (handling nested JSON `data`)."""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise LokiProtocolError("Loki response is not valid UTF-8 JSON") from exc
    try:
        outer = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        outer = _parse_human_readable(raw)
        if outer is None:
            raise LokiProtocolError("Loki response is not valid UTF-8 JSON") from exc
    if not isinstance(outer, dict):
        raise LokiProtocolError("Loki response root is not a JSON object")
    nested = outer.get("data")
    if isinstance(nested, str):
        stripped = nested.strip()
        if stripped.startswith(("{", "[")):
            try:
                outer["data"] = json.loads(stripped)
            except json.JSONDecodeError:
                try:
                    outer["data"] = json.loads(_lift_embedded_json(stripped, "presetData"))
                except json.JSONDecodeError:
                    pass
    if outer.get("error") is True or outer.get("success") is False:
        data = outer.get("data")
        msg = (
            (data.get("Message") if isinstance(data, dict) else None)
            or outer.get("message")
            or data
            or "Loki command failed"
        )
        raise LokiProtocolError(f"{outer.get('commandName') or 'Loki'}: {msg}")
    return outer


class LokiClient:
    """High-level client for Filmworkz Loki WebSocket API and host diagnostics."""

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 10.0,
        sender: Callable[[str], str] | None = None,
    ):
        self.url = url
        self.timeout = timeout
        self._sender = sender or (lambda payload: websocket_request(self.url, payload, timeout=self.timeout))

    def request(
        self, command_name: str, data: dict[str, Any] | None = None, *, node_id: str | None = None
    ) -> dict[str, Any]:
        wire = encode_loki_command(command_name, data, node_id=node_id)
        try:
            raw = self._sender(wire)
        except (WebSocketError, OSError, TimeoutError) as exc:
            raise LokiProtocolError(f"Loki WebSocket connection failed ({self.url}): {exc}") from exc
        return decode_loki_response(raw)

    def get_presets(self, search: str | None = None) -> dict[str, Any]:
        resp = self.request("GetPresets")
        data = resp.get("data")
        presets = data if isinstance(data, list) else (data.get("presets", []) if isinstance(data, dict) else [])
        if search:
            needle = search.lower()
            presets = [
                p for p in presets
                if needle in json.dumps(p, ensure_ascii=False).lower()
            ]
        return {
            "ok": True,
            "url": self.url,
            "count": len(presets),
            "presets": presets,
            "raw_meta": {k: v for k, v in resp.items() if k != "data"},
        }

    def get_job_status(self, job_id: str, status_level: str = "statusBasic") -> dict[str, Any]:
        if not job_id or not job_id.strip():
            raise LokiProtocolError("job_id is required")
        if status_level not in VALID_STATUS_LEVELS:
            raise LokiProtocolError(
                f"Invalid status_level '{status_level}'. Use one of: {sorted(VALID_STATUS_LEVELS)}"
            )
        resp = self.request("GetJobStatus", {"jobId": job_id.strip(), "statusLevel": status_level})
        return {"ok": True, "url": self.url, "job_id": job_id.strip(), "status_level": status_level, "response": resp}

    def get_queue(
        self,
        queue: str = "all",
        *,
        limit: int = 50,
        search: str | None = None,
    ) -> dict[str, Any]:
        selected = list(QUEUE_COMMAND_MAP.keys()) if queue == "all" else [queue]
        result: dict[str, Any] = {"ok": True, "url": self.url, "queues": {}, "counts": {}}
        for q_name in selected:
            cmd = QUEUE_COMMAND_MAP.get(q_name)
            if not cmd:
                raise LokiProtocolError(
                    f"Unknown queue '{q_name}'. Use queued, in_progress, completed, failed, or all."
                )
            resp = self.request(cmd)
            items = resp.get("data")
            if not isinstance(items, list):
                items = [items] if items is not None else []
            if search:
                needle = search.lower()
                items = [it for it in items if needle in json.dumps(it, ensure_ascii=False).lower()]
            result["counts"][q_name] = len(items)
            result["queues"][q_name] = items[:limit] if limit > 0 else items
        if "in_progress" in result["queues"]:
            result["stalled"] = find_stalled_jobs(
                result["queues"]["in_progress"],
                result["queues"].get("completed") or self._safe_items("GetCompletedJobs"),
            )
        return result

    def _safe_items(self, command: str) -> list[Any]:
        try:
            items = self.request(command).get("data")
        except LokiProtocolError:
            return []
        return items if isinstance(items, list) else []

    def render_preset(
        self,
        *,
        source: str,
        output: str,
        preset_id: str,
        priority: int = 50,
        dry_run: bool = False,
        verify_preset: bool = False,
        in_position: str = "",
        out_position: str = "",
    ) -> dict[str, Any]:
        """Queue one RenderPreset job.

        `in_position`/`out_position` are inclusive source timecodes
        (`HH:MM:SS:FF`) that limit the render to part of the clip.
        """
        if not source or not output or not preset_id:
            raise LokiProtocolError("source, output, and preset_id are all required")
        if not isinstance(priority, int) or isinstance(priority, bool) or not 0 <= priority <= 100:
            raise LokiProtocolError("priority must be an integer between 0 and 100")

        payload_data = {
            "source": source,
            "output": output,
            "presetId": preset_id,
            "priority": priority,
        }
        if bool(in_position) != bool(out_position):
            raise LokiProtocolError("in_position and out_position must be given together")
        if in_position:
            for tc in (in_position, out_position):
                if not re.fullmatch(r"\d{2}:\d{2}:\d{2}[:;]\d{2}", tc):
                    raise LokiProtocolError(f"Position must be a timecode HH:MM:SS:FF, got {tc!r}")
            payload_data["inPosition"] = in_position
            payload_data["outPosition"] = out_position
        wire = encode_loki_command("RenderPreset", payload_data)

        preset_match = None
        if verify_preset:
            all_presets = self.get_presets()["presets"]
            for p in all_presets:
                if isinstance(p, dict) and (
                    str(p.get("id", "")) == preset_id
                    or str(p.get("presetId", "")) == preset_id
                    or str(p.get("name", "")) == preset_id
                ):
                    preset_match = p
                    break
            if preset_match is None:
                raise LokiProtocolError(
                    f"Preset '{preset_id}' was not found in GetPresets ({len(all_presets)} presets checked)."
                )

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "url": self.url,
                "wire_payload": wire,
                "request": payload_data,
                "preset_verified": preset_match is not None if verify_preset else None,
            }

        resp = self.request("RenderPreset", payload_data)
        job_id = self._find_new_job_id(resp.get("data"), payload_data)
        if job_id is None:
            job_id = self._find_new_job_id(self._safe_items("GetInProgressJobs"), payload_data)
        return {
            "ok": True,
            "dry_run": False,
            "url": self.url,
            "job_id": job_id,
            "request": payload_data,
            "response": resp,
        }

    @staticmethod
    def _find_new_job_id(items: Any, request: dict[str, Any]) -> str | None:
        """RenderPreset answers with the whole queue, not the new job: find ours by its fields."""
        if not isinstance(items, list):
            return None
        best: tuple[float, str] | None = None
        for item in items:
            if not isinstance(item, dict):
                continue
            if (item.get("Source"), item.get("Output"), item.get("PresetId")) != (
                request["source"], request["output"], request["presetId"]
            ):
                continue
            if (item.get("InPosition") or "") != request.get("inPosition", "") or (
                item.get("OutPosition") or ""
            ) != request.get("outPosition", ""):
                continue
            jid = (item.get("Job") or {}).get("id")
            created = _loki_time(item.get("CreateTime")) or 0.0
            if jid and (best is None or created >= best[0]):
                best = (created, jid)
        return best[1] if best else None

    def render_batch(
        self,
        jobs: list[dict[str, Any]],
        *,
        dry_run: bool = False,
        verify_presets: bool = False,
        submit_interval: float = 2.0,
    ) -> dict[str, Any]:
        """Submit multiple RenderPreset jobs sequentially with structured per-job receipts.

        Loki 2026.1 can lose a job when several RenderPreset requests arrive within
        milliseconds ("Cannot get next job: internal WebSocket error"): the job shows
        as in progress but never reaches a node. Jobs are spaced by `submit_interval`.
        """
        if not jobs:
            raise LokiProtocolError("jobs list must not be empty")
        known_preset_ids: set[str] | None = None
        if verify_presets:
            known_preset_ids = set()
            for p in self.get_presets()["presets"]:
                if isinstance(p, dict):
                    for field in ("id", "presetId", "name"):
                        if p.get(field):
                            known_preset_ids.add(str(p[field]))

        receipts: list[dict[str, Any]] = []
        succeeded = 0
        failed = 0
        for idx, job in enumerate(jobs):
            if idx and not dry_run and submit_interval > 0:
                time.sleep(submit_interval)
            src = str(job.get("source") or "")
            out = str(job.get("output") or "")
            pid = str(job.get("preset_id") or job.get("presetId") or "")
            prio = int(job.get("priority", 50))
            in_pos = str(job.get("in_position") or job.get("inPosition") or "")
            out_pos = str(job.get("out_position") or job.get("outPosition") or "")
            if known_preset_ids is not None and pid not in known_preset_ids:
                receipts.append({"index": idx, "ok": False, "error": f"Unknown preset_id: {pid}"})
                failed += 1
                continue
            try:
                res = self.render_preset(
                    source=src,
                    output=out,
                    preset_id=pid,
                    priority=prio,
                    dry_run=dry_run,
                    verify_preset=False,
                    in_position=in_pos,
                    out_position=out_pos,
                )
                receipts.append({"index": idx, **res})
                succeeded += 1
            except LokiProtocolError as exc:
                receipts.append({"index": idx, "ok": False, "source": src, "error": str(exc)})
                failed += 1

        return {
            "ok": failed == 0,
            "dry_run": dry_run,
            "url": self.url,
            "total": len(jobs),
            "succeeded": succeeded,
            "failed": failed,
            "jobs": receipts,
        }

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        if not job_id or not job_id.strip():
            raise LokiProtocolError("job_id is required")
        resp = self.request("CancelJob", {"jobId": job_id.strip()})
        return {"ok": True, "url": self.url, "job_id": job_id.strip(), "response": resp}

    def change_job_priority(self, job_id: str, priority: int) -> dict[str, Any]:
        if not job_id or not job_id.strip():
            raise LokiProtocolError("job_id is required")
        if not isinstance(priority, int) or isinstance(priority, bool) or not 0 <= priority <= 100:
            raise LokiProtocolError("priority must be an integer between 0 and 100")
        resp = self.request("ChangeJobPriority", {"jobId": job_id.strip(), "priority": priority})
        return {
            "ok": True,
            "url": self.url,
            "job_id": job_id.strip(),
            "priority": priority,
            "response": resp,
        }

    def wait_job(
        self,
        job_id: str,
        *,
        status_level: str = "statusBasic",
        poll_interval: float = 3.0,
        timeout_seconds: float = 600.0,
    ) -> dict[str, Any]:
        """Poll `GetJobStatus` until the job reaches a terminal state or timeout expires."""
        if not job_id or not job_id.strip():
            raise LokiProtocolError("job_id is required")
        terminal = {"completed", "complete", "failed", "error", "cancelled", "canceled", "aborted"}
        start = time.monotonic()
        polls = 0
        last_resp: dict[str, Any] = {}
        last_status = "unknown"

        while True:
            polls += 1
            res = self.get_job_status(job_id.strip(), status_level=status_level)
            last_resp = res["response"]
            data = last_resp.get("data")
            status_val = None
            if isinstance(data, dict):
                status_val = data.get("JobStatus") or data.get("jobStatus") or data.get("status")
            elif isinstance(data, str):
                status_val = data
            last_status = str(status_val or "unknown")
            if last_status.strip().lower() in terminal:
                return {
                    "ok": last_status.strip().lower() in {"completed", "complete"},
                    "url": self.url,
                    "job_id": job_id.strip(),
                    "terminal": True,
                    "final_status": last_status,
                    "polls": polls,
                    "elapsed_seconds": round(time.monotonic() - start, 2),
                    "response": last_resp,
                }
            if (time.monotonic() - start) >= timeout_seconds:
                return {
                    "ok": False,
                    "url": self.url,
                    "job_id": job_id.strip(),
                    "terminal": False,
                    "timed_out": True,
                    "final_status": last_status,
                    "polls": polls,
                    "elapsed_seconds": round(time.monotonic() - start, 2),
                    "response": last_resp,
                }
            time.sleep(max(0.25, poll_interval))


def _loki_time(value: Any) -> float | None:
    """Parse Loki's 'Sunday, 20 December 2026 04:41:42' timestamps."""
    if not value or not isinstance(value, str):
        return None
    try:
        return time.mktime(time.strptime(value.split(", ", 1)[-1], "%d %B %Y %H:%M:%S"))
    except ValueError:
        return None


def find_stalled_jobs(in_progress: list[Any], completed: list[Any]) -> list[dict[str, Any]]:
    """Flag in-progress jobs that a later-created job has already overtaken on a single queue.

    That pattern is what a job lost to Loki's submission race looks like: it stays
    "in progress" while newer jobs start and finish. Cancel and resubmit it.
    """
    done_created = [
        (_loki_time(j.get("CreateTime")), _loki_time(j.get("EndTime")))
        for j in completed if isinstance(j, dict)
    ]
    stalled = []
    for job in in_progress:
        if not isinstance(job, dict):
            continue
        created = _loki_time(job.get("CreateTime"))
        if created is None:
            continue
        overtaken = [c for c, e in done_created if c is not None and e is not None and c >= created]
        if overtaken:
            stalled.append({
                "job_id": (job.get("Job") or {}).get("id"),
                "created": job.get("CreateTime"),
                "overtaken_by": len(overtaken),
                "hint": "newer jobs finished while this one stayed in progress; it was probably never sent to a "
                        "node. Cancel it with loki_manage_job and submit it again.",
            })
    return stalled


def parse_jsonc(raw: str | None) -> Any:
    """Parse JSON with optional UTF-8 BOM and `//` line comments (used in Loki `nodeConfig.json`)."""
    if not raw:
        return None
    cleaned = raw.lstrip("\ufeff")
    stripped = re.sub(r"(?m)^\s*//.*$", "", cleaned)
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _tcp_check(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_check(url: str, timeout: float = 4.0) -> dict[str, Any]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"reachable": True, "status": resp.status}
    except urllib.error.HTTPError as exc:
        return {"reachable": True, "status": exc.code}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)}


def probe_loki_status(target: TargetSpec, include_host_details: bool = True, timeout: float = 8.0) -> dict[str, Any]:
    """Probe Loki network ports (9092 WS, 8085 UI, 8081 TCP), queue counts, and optional host state."""
    ws_url = target.loki_url or f"ws://{target.ssh_host or target.name}:9092"
    parsed = urlparse(ws_url)
    host = parsed.hostname or target.ssh_host or target.name
    ws_port = parsed.port or 9092
    ui_url = target.loki_ui_url or f"http://{host}:8085/"

    ports = {
        "ws_api_9092": _tcp_check(host, ws_port, timeout=min(3.0, timeout)),
        "node_tcp_8081": _tcp_check(host, target.loki_tcp_port, timeout=min(3.0, timeout)),
        "web_ui_8085": _http_check(ui_url, timeout=min(4.0, timeout)),
    }

    api_probe: dict[str, Any] = {"ok": False}
    if ports["ws_api_9092"]:
        client = LokiClient(ws_url, timeout=timeout)
        try:
            presets = client.get_presets()
            queues = client.get_queue("all", limit=5)
            api_probe = {
                "ok": True,
                "preset_count": presets["count"],
                "queue_counts": queues["counts"],
            }
        except LokiProtocolError as exc:
            api_probe = {"ok": False, "error": str(exc)}
    else:
        api_probe = {"ok": False, "error": f"TCP port {ws_port} unreachable on {host}"}

    host_details: dict[str, Any] | None = None
    if include_host_details and (target.transport == "local" or target.ssh_host):
        transport = WindowsTransport(target)
        loki_root = target.loki_root
        try:
            if transport.use_python():
                host_details = transport.run_win_py("loki_status", {"loki_root": loki_root}, timeout=35)
            else:
                host_details = transport.run_powershell_json(
                    f"""
                $root = {ps_quote(loki_root)}
                $procs = @(Get-Process -Name LokiServer,LokiNode,WebServerTest,loki -ErrorAction SilentlyContinue |
                    Select-Object ProcessName,Id,SessionId,CPU,WorkingSet64)
                $cfgDir = Join-Path $root 'Config'
                $serverCfgPath = Join-Path $cfgDir 'serverConfig.json'
                $serverCfg = if (Test-Path -LiteralPath $serverCfgPath -PathType Leaf) {{
                    [IO.File]::ReadAllText($serverCfgPath)
                }} else {{ $null }}
                $nodeCfgPath = Join-Path $cfgDir 'nodeConfig.json'
                $nodeCfg = if (Test-Path -LiteralPath $nodeCfgPath -PathType Leaf) {{
                    [IO.File]::ReadAllText($nodeCfgPath)
                }} else {{ $null }}
                $shares = @{{}}
                foreach ($sf in @('C:\\ProgramData\\phoenix-loki-mcp\\LokiShareMappings.json', 'C:\\ProgramData\\phoenix-loki-mcp\\LokiNodeShareMappings.json')) {{
                    if (Test-Path -LiteralPath $sf -PathType Leaf) {{
                        $shares[(Split-Path -Leaf $sf)] = [IO.File]::ReadAllText($sf) | ConvertFrom-Json
                    }}
                }}
                $watchDir = Join-Path $root 'watchFolders'
                $watchCount = if (Test-Path -LiteralPath $watchDir) {{ @(Get-ChildItem -LiteralPath $watchDir -Filter '*.json' -File).Count }} else {{ 0 }}
                $presetDir = Join-Path $root 'presets'
                $presetFileCount = if (Test-Path -LiteralPath $presetDir) {{ @(Get-ChildItem -LiteralPath $presetDir -File).Count }} else {{ 0 }}
                $result = [ordered]@{{
                    ok = $true
                    loki_root = $root
                    loki_root_exists = (Test-Path -LiteralPath $root)
                    processes = $procs
                    watchfolder_files = $watchCount
                    preset_files = $presetFileCount
                    server_config_raw = $serverCfg
                    node_config_raw = $nodeCfg
                    share_mappings = $shares
                }}
                """,
                    timeout=35,
                )
            if isinstance(host_details, dict) and host_details.get("ok"):
                host_details["server_config"] = parse_jsonc(host_details.pop("server_config_raw", None))
                host_details["node_config"] = parse_jsonc(host_details.pop("node_config_raw", None))
        except Exception as exc:
            host_details = {"ok": False, "error": str(exc)}

    return {
        "ok": bool(api_probe.get("ok") or (host_details and host_details.get("ok"))),
        "target": target.name,
        "ws_url": ws_url,
        "ui_url": ui_url,
        "ports": ports,
        "api": api_probe,
        "host": host_details,
    }


def list_preset_files(target: TargetSpec, search: str | None = None) -> dict[str, Any]:
    """Offline fallback: list preset files under `C:\\Loki 2.0\\root\\presets` when Loki WS is stopped."""
    transport = WindowsTransport(target)
    loki_root = target.loki_root
    if transport.use_python():
        raw = transport.run_win_py("loki_presets_disk", {"loki_root": loki_root}, timeout=25)
    else:
        raw = transport.run_powershell_json(
            f"""
        $dir = Join-Path {ps_quote(loki_root)} 'presets'
        if (-not (Test-Path -LiteralPath $dir -PathType Container)) {{
            $result = [ordered]@{{ ok = $true; source = 'disk'; directory = $dir; exists = $false; count = 0; presets = @() }}
        }} else {{
            $items = @(Get-ChildItem -LiteralPath $dir -File -ErrorAction SilentlyContinue | Sort-Object Name | ForEach-Object {{
                [ordered]@{{
                    name = $_.BaseName
                    file_name = $_.Name
                    path = $_.FullName
                    bytes = $_.Length
                    last_write_utc = $_.LastWriteTimeUtc.ToString('o')
                }}
            }})
            $result = [ordered]@{{ ok = $true; source = 'disk'; directory = $dir; exists = $true; count = $items.Count; presets = $items }}
        }}
        """,
            timeout=25,
        )
    if search and isinstance(raw.get("presets"), list):
        needle = search.lower()
        raw["presets"] = [p for p in raw["presets"] if needle in json.dumps(p).lower()]
        raw["count"] = len(raw["presets"])
    return raw


def list_watchfolders(target: TargetSpec) -> dict[str, Any]:
    """List and parse Loki watchfolder JSON definitions on the target host."""
    transport = WindowsTransport(target)
    loki_root = target.loki_root
    if transport.use_python():
        return transport.run_win_py("loki_watchfolders_list", {"loki_root": loki_root}, timeout=25)
    return transport.run_powershell_json(
        f"""
        $dir = Join-Path {ps_quote(loki_root)} 'watchFolders'
        if (-not (Test-Path -LiteralPath $dir)) {{
            $result = [ordered]@{{ ok = $true; directory = $dir; exists = $false; watchfolders = @() }}
        }} else {{
            $items = @()
            foreach ($f in @(Get-ChildItem -LiteralPath $dir -Filter '*.json' -File | Sort-Object Name)) {{
                $raw = Get-Content -LiteralPath $f.FullName -Raw
                $hash = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash
                $parsed = $null
                try {{ $parsed = $raw | ConvertFrom-Json }} catch {{}}
                $items += [ordered]@{{
                    file_name = $f.Name
                    path = $f.FullName
                    sha256 = $hash
                    last_write_utc = $f.LastWriteTimeUtc.ToString('o')
                    enabled = if ($null -ne $parsed -and $null -ne $parsed.PSObject.Properties['enabled']) {{ [bool]$parsed.enabled }} else {{ $null }}
                    config = $parsed
                }}
            }}
            $result = [ordered]@{{ ok = $true; directory = $dir; exists = $true; count = $items.Count; watchfolders = $items }}
        }}
        """,
        timeout=25,
    )


def set_watchfolder_enabled(
    target: TargetSpec,
    watchfolder_name: str,
    enabled: bool,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Toggle a Loki watchfolder's `enabled` flag with a SHA-256 preimage backup."""
    if not watchfolder_name or "/" in watchfolder_name or "\\" in watchfolder_name or ".." in watchfolder_name:
        raise LokiProtocolError("watchfolder_name must be a plain filename or stem without path separators")
    fname = watchfolder_name if watchfolder_name.lower().endswith(".json") else f"{watchfolder_name}.json"
    transport = WindowsTransport(target)
    loki_root = target.loki_root
    if transport.use_python():
        return transport.run_win_py(
            "loki_watchfolder_toggle",
            {"loki_root": loki_root, "fname": fname, "enabled": bool(enabled), "dry_run": bool(dry_run)},
            timeout=25,
        )
    return transport.run_powershell_json(
        f"""
        $dir = Join-Path {ps_quote(loki_root)} 'watchFolders'
        $path = Join-Path $dir {ps_quote(fname)}
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {{
            throw "Watchfolder not found: $path"
        }}
        $beforeHash = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
        $obj = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        $beforeEnabled = [bool]$obj.enabled
        $targetEnabled = ${str(bool(enabled)).lower()}
        $isDry = ${str(bool(dry_run)).lower()}
        if ($isDry) {{
            $result = [ordered]@{{
                ok = $true
                dry_run = $true
                path = $path
                before_enabled = $beforeEnabled
                target_enabled = $targetEnabled
                before_sha256 = $beforeHash
            }}
        }} else {{
            $backupDir = Join-Path {ps_quote(loki_root)} 'watchFolders\\.backups'
            $null = New-Item -ItemType Directory -Path $backupDir -Force
            $stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
            $backupPath = Join-Path $backupDir ("{fname}.pre-toggle-$stamp.json")
            Copy-Item -LiteralPath $path -Destination $backupPath -Force
            $obj.enabled = $targetEnabled
            $obj | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $path -Encoding UTF8
            $afterHash = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
            $result = [ordered]@{{
                ok = $true
                dry_run = $false
                path = $path
                backup_path = $backupPath
                before_enabled = $beforeEnabled
                after_enabled = $targetEnabled
                before_sha256 = $beforeHash
                after_sha256 = $afterHash
                note = 'Loki may require a queue-empty service restart to reload modified watchfolder definitions.'
            }}
        }}
        """,
        timeout=25,
    )

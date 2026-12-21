"""Loki preset and watchfolder management, render preflight, and output audit.

Everything here drives the Loki 2026.1 WebSocket API (port 9092); filesystem
checks (frame listing, DPX headers, free space) run locally when the folder is
reachable from this machine, or on the Loki host over SSH via `win_py`.

Learned from production batches:
- A preset's `framePadding` must match the source's digit count, or output
  frame names come out wrong. Preflight refuses a mismatch.
- Loki's own folder listing (`GetPathContents`) reports one range per sequence
  and hides missing frames, so the audit always reads the files themselves.
- Loki writes `(0)`-prefixed duplicates when an output frame already exists, so
  recovery renders go to a separate folder by default.
- `RenderPreset` accepts inclusive `inPosition`/`outPosition` source timecodes,
  which lets the audit re-render only the missing ranges.
"""

from __future__ import annotations

import datetime
import json
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from . import win_py as _win_py
from .config import DEFAULT_CONFIG_PATH, TargetSpec
from .loki import LokiClient, LokiProtocolError
from .transport import WindowsTransport

SEQ_RE = re.compile(r"^(?P<prefix>.*)\[(?P<first>\d+)-(?P<last>\d+)\](?P<ext>\.[A-Za-z0-9]+)$")
COLLISION_RE = re.compile(r"^\(\d+\)")
BACKUP_DIR = DEFAULT_CONFIG_PATH.parent / "backups"


# --------------------------------------------------------------------------- helpers


def _data(resp: dict[str, Any]) -> Any:
    return resp.get("data")


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


def _pp(path: str) -> PurePosixPath | PureWindowsPath:
    """Windows paths (drive letter, UNC or backslashes) stay Windows; others are POSIX (mounted folders)."""
    if "\\" in path or re.match(r"^[A-Za-z]:", path):
        return PureWindowsPath(path)
    return PurePosixPath(path)


def _win_split(path: str) -> tuple[str, str]:
    """Split a Windows or POSIX path into (folder, name)."""
    pw = _pp(path)
    return str(pw.parent), pw.name


def parse_sequence(path: str) -> dict[str, Any] | None:
    """Parse Loki sequence notation `folder\\name[first-last].ext`."""
    folder, name = _win_split(path)
    m = SEQ_RE.match(name)
    if not m:
        return None
    return {
        "folder": folder,
        "prefix": m.group("prefix"),
        "first": int(m.group("first")),
        "last": int(m.group("last")),
        "padding": len(m.group("first")),
        "ext": m.group("ext").lower(),
    }


def frames_to_ranges(frames: list[int]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for f in sorted(set(frames)):
        if ranges and f == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], f)
        else:
            ranges.append((f, f))
    return ranges


def _tc_to_frames(tc: dict[str, Any] | str, fps: int) -> int:
    if isinstance(tc, str):
        hh, mm, ss, ff = (int(x) for x in re.split(r"[:;]", tc))
    else:
        hh, mm, ss, ff = (int(tc.get(k, 0)) for k in ("hour", "minute", "second", "frame"))
    return ((hh * 60 + mm) * 60 + ss) * fps + ff


def _frames_to_tc(total: int, fps: int) -> str:
    ff = total % fps
    s = total // fps
    return f"{(s // 3600) % 24:02d}:{(s // 60) % 60:02d}:{s % 60:02d}:{ff:02d}"


def _save_backup(kind: str, name: str, payload: Any) -> str | None:
    """Keep a local JSON copy of a preset or watchfolder before changing it."""
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80]
        path = BACKUP_DIR / f"{kind}-{safe}-{stamp}.json"
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return str(path)
    except OSError:
        return None


def _run_fs(target: TargetSpec, action: str, payload: dict[str, Any], probe: str, timeout: int = 600) -> dict[str, Any]:
    if os.path.isdir(probe) or target.transport == "local":
        res = _win_py.dispatch_win_py(action, payload)
        res["access"] = "local"
        return res
    if not target.ssh_host:
        raise LokiProtocolError(
            f"Folder {probe!r} is not reachable here and target {target.name!r} has no ssh_host; "
            "mount the folder locally or configure SSH for the Loki host."
        )
    res = WindowsTransport(target).run_win_py(action, payload, timeout=timeout)
    res["access"] = "ssh"
    return res


def scan_folder(target: TargetSpec, folder: str, *, ext: str = "dpx", read_headers: bool = True) -> dict[str, Any]:
    """List frames in a folder: locally when reachable here, else on the Loki host over SSH."""
    res = _run_fs(target, "scan_frames", {"folder": folder, "ext": ext, "read_headers": read_headers}, folder)
    if not res.get("ok", True) and "rows" not in res:
        raise LokiProtocolError(f"scan of {folder!r} failed: {res.get('error')}")
    return res


# --------------------------------------------------------------------------- catalogues


class LokiCatalog:
    """Cached effect and export-format catalogues from one Loki server."""

    def __init__(self, client: LokiClient):
        self.client = client
        self._effects: list[dict[str, Any]] | None = None

    def effects(self) -> list[dict[str, Any]]:
        if self._effects is None:
            self._effects = [e for e in _as_list(_data(self.client.request("GetEffectsWithParams"))) if isinstance(e, dict)]
        return self._effects

    def find_effect(self, ref: str) -> dict[str, Any] | None:
        needle = ref.strip().lower()
        for e in self.effects():
            if needle in {str(e.get("id", "")).lower(), str(e.get("name", "")).lower(), str(e.get("nameShort", "")).lower()}:
                return e
        return None

    def export_formats(self, *, width: int = 1920, height: int = 1080, framerate: str = "24.000",
                       pixel_data_type: int = 6, pixel_format_type: int = 2, scan_type: int = 0) -> list[dict[str, Any]]:
        resp = self.client.request(
            "GetExportOptions",
            {"width": int(width), "height": int(height), "framerate": str(framerate),
             "pixelDataType": int(pixel_data_type), "pixelFormatType": int(pixel_format_type), "scanType": int(scan_type)},
        )
        out = []
        for container in _as_list(_data(resp)):
            if not isinstance(container, dict):
                continue
            for codec in _as_list(container.get("codecs")):
                if isinstance(codec, dict):
                    out.append({"container": container.get("container"), **codec})
        return out


def presets_detailed(client: LokiClient) -> list[dict[str, Any]]:
    rows = []
    for item in _as_list(_data(client.request("GetPresetsDetailed"))):
        if not isinstance(item, dict):
            continue
        body = item.get("presetData")
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except json.JSONDecodeError:
                pass
        rows.append({"name": item.get("name"), "locked": item.get("locked"), "preset": body})
    return rows


def find_preset(client: LokiClient, name: str) -> dict[str, Any] | None:
    for row in presets_detailed(client):
        if str(row.get("name")) == name:
            return row
    return None


# --------------------------------------------------------------------------- presets


def _coerce_param(spec: dict[str, Any], value: Any) -> tuple[Any, str | None]:
    """Check one effect parameter against its Loki schema. Returns (value, error)."""
    ptype = str(spec.get("type", ""))
    pid = spec.get("id")
    if ptype == "Bool":
        if isinstance(value, bool):
            return value, None
        if str(value).lower() in {"true", "false"}:
            return str(value).lower() == "true", None
        return value, f"{pid}: expected true/false, got {value!r}"
    if ptype in {"Int", "Float", "Double"}:
        try:
            num = int(value) if ptype == "Int" else float(value)
        except (TypeError, ValueError):
            return value, f"{pid}: expected a number, got {value!r}"
        rng = spec.get("range")
        if isinstance(rng, list) and len(rng) == 2 and not (rng[0] <= num <= rng[1]):
            return num, f"{pid}: {num} is outside {rng[0]}..{rng[1]}"
        return num, None
    if ptype == "Enum":
        choices = spec.get("enumerators") or []
        if choices and value not in choices:
            for c in choices:
                if str(c).lower() == str(value).lower():
                    return c, None
            return value, f"{pid}: {value!r} is not one of {choices}"
    return value, None


def build_preset(
    catalog: LokiCatalog,
    *,
    name: str,
    effects: list[dict[str, Any]] | None = None,
    export_format: str = "dpx/Nucoda",
    export_params: dict[str, Any] | None = None,
    frame_padding: int = 7,
    same_as_source: bool = True,
    scene_detect: bool = False,
    output_start_timecode: str = "",
    format_context: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Build a Loki 2026.1 preset from friendly fields, validated against the server's catalogues.

    effects: [{"effect": "DVO Dust" | "ASC3", "params": {"basicMode.mode": "Heavy"}}, ...]
    export_format: an exportFormatId (`dpx/Nucoda`), a container (`dpx`) or a codec name.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not name or not name.strip():
        errors.append("name is required")
    input_fx = []
    for idx, item in enumerate(effects or []):
        ref = str(item.get("effect") or item.get("id") or item.get("name") or "")
        eff = catalog.find_effect(ref) if ref else None
        if eff is None:
            errors.append(f"effects[{idx}]: unknown effect {ref!r} (see loki_inspect what=effects)")
            continue
        if eff.get("licensed") is False:
            errors.append(f"effects[{idx}]: {eff.get('name')} ({eff.get('id')}) is not licensed on this Loki")
        specs = {str(p.get("id")): p for p in _as_list(eff.get("params")) if isinstance(p, dict)}
        params: dict[str, Any] = {}
        for key, val in (item.get("params") or {}).items():
            spec = specs.get(key)
            if spec is None:
                matches = [s for s in specs.values() if str(s.get("name", "")).lower() == str(key).lower()]
                if len(matches) == 1:
                    spec = matches[0]
                    key = str(spec.get("id"))
            if spec is None:
                errors.append(f"effects[{idx}] {eff.get('name')}: unknown parameter {key!r}")
                continue
            coerced, err = _coerce_param(spec, val)
            if err:
                errors.append(f"effects[{idx}] {eff.get('name')}: {err}")
            params[key] = coerced
        input_fx.append({
            "id": eff.get("id"),
            "normalize": bool(item.get("normalize", False)),
            "version": eff.get("version") or [1, 0],
            "params": params,
        })
    if not input_fx:
        warnings.append("preset has no effects: Loki will only transcode")

    ctx = format_context or {}
    codecs = catalog.export_formats(**ctx)
    needle = export_format.strip().lower()
    codec = next((c for c in codecs if str(c.get("exportFormatId", "")).lower() == needle), None)
    codec = codec or next((c for c in codecs if str(c.get("container", "")).lower() == needle), None)
    codec = codec or next((c for c in codecs if str(c.get("name", "")).lower() == needle), None)
    export_block: dict[str, Any] = {}
    if codec is None:
        errors.append(f"unknown export format {export_format!r}; available: "
                      f"{sorted({str(c.get('exportFormatId')) for c in codecs})}")
    else:
        wanted = dict(export_params or {})
        out_params = []
        for p in _as_list(codec.get("params")):
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id"))
            if pid == "tempFilesLocally" and pid not in wanted:
                continue
            value = wanted.pop(pid, p.get("value"))
            choices = p.get("values")
            if isinstance(choices, list) and choices and value not in choices:
                hit = next((c for c in choices if str(c).lower() == str(value).lower()), None)
                if hit is None:
                    errors.append(f"export {pid}: {value!r} is not one of {choices}")
                else:
                    value = hit
            if isinstance(value, bool):
                value = "true" if value else "false"
            out_params.append({"id": pid, "value": str(value)})
        for extra in wanted:
            errors.append(f"export parameter {extra!r} does not exist for {codec.get('exportFormatId')}")
        export_block = {
            "exportFormatId": codec.get("exportFormatId"),
            "name": codec.get("name"),
            "container": codec.get("container"),
            "params": out_params,
        }
    if not isinstance(frame_padding, int) or not 1 <= frame_padding <= 12:
        errors.append("frame_padding must be an integer 1..12")
    preset = {
        "name": name,
        "sameAsSource": bool(same_as_source),
        "sceneDetect": bool(scene_detect),
        "framePadding": frame_padding,
        "inputFx": input_fx,
        "exportParams": export_block,
    }
    if output_start_timecode:
        preset["outputStartTimecode"] = output_start_timecode
    return preset, warnings, errors


def manage_preset(client: LokiClient, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """list | get | validate | create | update | clone | delete. Changes default to dry_run."""
    dry_run = bool(params.get("dry_run", True))
    name = str(params.get("name") or "").strip()

    if action == "list":
        rows = presets_detailed(client)
        if params.get("search"):
            needle = str(params["search"]).lower()
            rows = [r for r in rows if needle in json.dumps(r, ensure_ascii=False).lower()]
        return {"ok": True, "count": len(rows), "presets": rows}

    if action == "get":
        row = find_preset(client, name)
        if row is None:
            raise LokiProtocolError(f"Preset {name!r} not found")
        return {"ok": True, **row}

    if action == "delete":
        row = find_preset(client, name)
        if row is None:
            raise LokiProtocolError(f"Preset {name!r} not found")
        users = [w.get("id") for w in _as_list(_data(client.request("GetWatchFolders")))
                 if isinstance(w, dict) and w.get("presetId") == name]
        active = []
        for cmd in ("GetQueuedJobs", "GetInProgressJobs"):
            for job in _as_list(_data(client.request(cmd))):
                if isinstance(job, dict) and job.get("PresetId") == name:
                    active.append((job.get("Job") or {}).get("id"))
        if (users or active) and not params.get("force"):
            raise LokiProtocolError(
                f"Preset {name!r} is still used by watchfolders {users} and queued/running jobs {active}; "
                "change or remove them first, or pass force=true."
            )
        if row.get("locked"):
            raise LokiProtocolError(f"Preset {name!r} is locked in Loki")
        if dry_run:
            return {"ok": True, "dry_run": True, "would_delete": row, "watchfolders_using": users, "jobs_using": active}
        backup = _save_backup("preset", name, row)
        client.request("DeletePreset", {"name": name})
        return {"ok": True, "dry_run": False, "deleted": name, "backup_path": backup}

    # create / update / validate / clone need a preset body
    if action == "clone":
        src = find_preset(client, str(params.get("source_name") or ""))
        if src is None:
            raise LokiProtocolError(f"source_name {params.get('source_name')!r} not found")
        body = dict(src["preset"] or {})
        body["name"] = name
        body.pop("spec", None)
        preset, warnings, errors = body, [], []
        action_cmd = "CreatePreset"
    else:
        if params.get("preset"):
            preset = dict(params["preset"])
            preset["name"] = name or preset.get("name", "")
            name = str(preset["name"])
            warnings, errors = [], []
            if not isinstance(preset.get("exportParams"), dict):
                errors.append("preset.exportParams must be an object")
            for p in _as_list((preset.get("exportParams") or {}).get("params")):
                if isinstance(p, dict) and not isinstance(p.get("value"), str):
                    p["value"] = ("true" if p["value"] else "false") if isinstance(p.get("value"), bool) else str(p.get("value"))
        else:
            catalog = LokiCatalog(client)
            existing = find_preset(client, name) if action == "update" else None
            base = (existing or {}).get("preset") or {}
            effects = params.get("effects")
            if effects is None and base:
                effects = [{"effect": fx.get("id"), "params": fx.get("params") or {}, "normalize": fx.get("normalize", False)}
                           for fx in _as_list(base.get("inputFx"))]
            export_format = params.get("export_format") or (base.get("exportParams") or {}).get("exportFormatId") or "dpx/Nucoda"
            export_params = params.get("export_params")
            if export_params is None and base:
                export_params = {p["id"]: p["value"] for p in _as_list((base.get("exportParams") or {}).get("params"))
                                 if isinstance(p, dict) and "id" in p}
            preset, warnings, errors = build_preset(
                catalog,
                name=name,
                effects=effects,
                export_format=export_format,
                export_params=export_params,
                frame_padding=int(params.get("frame_padding", base.get("framePadding", 7))),
                same_as_source=bool(params.get("same_as_source", base.get("sameAsSource", True))),
                scene_detect=bool(params.get("scene_detect", base.get("sceneDetect", False))),
                output_start_timecode=str(params.get("output_start_timecode", base.get("outputStartTimecode", "")) or ""),
            )
        action_cmd = "UpdatePreset" if action == "update" else "CreatePreset"

    existing = find_preset(client, name) if name else None
    if action in {"create", "clone"} and existing is not None:
        errors.append(f"Preset {name!r} already exists; use action=update")
    if action == "update" and existing is None:
        errors.append(f"Preset {name!r} does not exist; use action=create")
    if action == "update" and existing and existing.get("locked"):
        errors.append(f"Preset {name!r} is locked in Loki")

    padding_check = None
    if params.get("check_source"):
        padding_check = check_padding(client, str(params["check_source"]), int(preset.get("framePadding", 0)))
        if not padding_check["ok"]:
            errors.append(padding_check["detail"])

    result: dict[str, Any] = {
        "ok": not errors,
        "action": action,
        "preset": preset,
        "warnings": warnings,
        "errors": errors,
        "padding_check": padding_check,
    }
    if action == "validate" or errors or dry_run:
        result["dry_run"] = True
        if action == "update" and existing:
            result["current"] = existing.get("preset")
        return result
    backup = _save_backup("preset", name, existing) if existing else None
    resp = client.request(action_cmd, preset)
    result.update({"dry_run": False, "backup_path": backup, "response": _data(resp)})
    return result


def check_padding(client: LokiClient, source: str, preset_padding: int) -> dict[str, Any]:
    seq = parse_sequence(source)
    if seq is None:
        return {"ok": True, "detail": "source is not an image sequence; padding not applicable"}
    ok = seq["padding"] == preset_padding
    return {
        "ok": ok,
        "source_padding": seq["padding"],
        "preset_padding": preset_padding,
        "detail": (f"frame padding matches ({preset_padding} digits)" if ok else
                   f"preset framePadding {preset_padding} != source {seq['padding']} digits: "
                   "output frame names would not match the source"),
    }


# --------------------------------------------------------------------------- watchfolders

_WF_FIELDS = {
    "id": "id", "source_folder": "sourceFolder", "output_folder": "outputFolder", "move_folder": "moveFolder",
    "move_fail_folder": "moveFailFolder", "append_name": "appendName", "job_priority": "jobPriority",
    "preset_id": "presetId", "enabled": "enabled", "recursive": "recursive",
}


def _norm(path: str) -> str:
    return str(PureWindowsPath(path)).rstrip("\\/").lower() if path else ""  # Loki paths are Windows


def _inside(child: str, parent: str) -> bool:
    c, p = _norm(child), _norm(parent)
    return bool(c and p) and (c == p or c.startswith(p + "\\"))


def watchfolders_api(client: LokiClient) -> list[dict[str, Any]]:
    return [w for w in _as_list(_data(client.request("GetWatchFolders"))) if isinstance(w, dict)]


def manage_watchfolder(client: LokiClient, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """list | get | create | update | delete | enable | disable through the Loki API."""
    dry_run = bool(params.get("dry_run", True))
    current = watchfolders_api(client)
    if action == "list":
        return {"ok": True, "source": "websocket", "count": len(current), "watchfolders": current}
    wf_id = str(params.get("id") or params.get("watchfolder_name") or "").strip()
    if wf_id.lower().endswith(".json"):
        wf_id = wf_id[:-5]
    if not wf_id:
        raise LokiProtocolError("id is required")
    existing = next((w for w in current if str(w.get("id")) == wf_id), None)
    if action == "get":
        if existing is None:
            raise LokiProtocolError(f"Watchfolder {wf_id!r} not found")
        return {"ok": True, "watchfolder": existing}

    if action in {"enable", "disable", "delete"}:
        if existing is None:
            raise LokiProtocolError(f"Watchfolder {wf_id!r} not found")
        cmd = {"enable": "EnableWatchFolder", "disable": "DisableWatchFolder", "delete": "DeleteWatchFolder"}[action]
        if dry_run:
            return {"ok": True, "dry_run": True, "command": cmd, "watchfolder": existing}
        backup = _save_backup("watchfolder", wf_id, existing) if action == "delete" else None
        client.request(cmd, {"id": wf_id})
        after = next((w for w in watchfolders_api(client) if str(w.get("id")) == wf_id), None)
        return {"ok": True, "dry_run": False, "command": cmd, "backup_path": backup, "watchfolder": after}

    if action not in {"create", "update"}:
        raise LokiProtocolError(f"Unknown watchfolder action {action!r}")
    if action == "create" and existing is not None:
        raise LokiProtocolError(f"Watchfolder {wf_id!r} already exists; use action=update")
    if action == "update" and existing is None:
        raise LokiProtocolError(f"Watchfolder {wf_id!r} not found; use action=create")

    body = dict(existing or {"appendName": "", "jobPriority": 50, "enabled": False, "recursive": False,
                             "moveFolder": "", "moveFailFolder": ""})
    for key, wire in _WF_FIELDS.items():
        if key in params and params[key] is not None:
            body[wire] = params[key]
    body["id"] = wf_id
    errors: list[str] = []
    for req in ("sourceFolder", "outputFolder", "presetId"):
        if not body.get(req):
            errors.append(f"{req} is required")
    if not isinstance(body.get("jobPriority"), int) or not 0 <= body["jobPriority"] <= 100:
        errors.append("job_priority must be 0..100")
    src = body.get("sourceFolder", "")
    for wire in ("outputFolder", "moveFolder", "moveFailFolder"):
        if body.get(wire) and _norm(body[wire]) == _norm(src):
            errors.append(f"{wire} must differ from sourceFolder")
        elif body.get(wire) and _inside(body[wire], src) and body.get("recursive"):
            errors.append(f"{wire} is inside a recursive sourceFolder: Loki would pick its own output up again")
    for other in current:
        if str(other.get("id")) != wf_id and _norm(other.get("sourceFolder", "")) == _norm(src):
            errors.append(f"watchfolder {other.get('id')!r} already watches {src}")
    if body.get("presetId") and find_preset(client, str(body["presetId"])) is None:
        errors.append(f"preset {body['presetId']!r} does not exist")
    result = {"ok": not errors, "action": action, "watchfolder": body, "errors": errors, "current": existing}
    if errors or dry_run:
        result["dry_run"] = True
        return result
    backup = _save_backup("watchfolder", wf_id, existing) if existing else None
    client.request("CreateWatchFolder" if action == "create" else "UpdateWatchFolder", body)
    after = next((w for w in watchfolders_api(client) if str(w.get("id")) == wf_id), None)
    result.update({"dry_run": False, "backup_path": backup, "watchfolder": after})
    return result


# --------------------------------------------------------------------------- inspect


def inspect(client: LokiClient, what: str, params: dict[str, Any]) -> dict[str, Any]:
    if what == "server":
        nodes = _as_list(_data(client.request("GetConnectedNodesList")))
        out: dict[str, Any] = {
            "ok": True,
            "version": _data(client.request("GetLokiServerVersion")),
            "type": _data(client.request("GetLokiType")),
            "drives": _data(client.request("GetDrivesInfo")),
            "nodes": nodes,
        }
        for node in nodes:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            for cmd, key in (("GetNodePaths", "paths"), ("GetRenderingPreferences", "rendering_preferences")):
                try:
                    node[key] = _data(client.request(cmd, node_id=str(node["id"])))
                except LokiProtocolError as exc:
                    node[key] = {"error": str(exc)}
        return out
    if what == "effects":
        effects = LokiCatalog(client).effects()
        if params.get("search"):
            needle = str(params["search"]).lower()
            effects = [e for e in effects if needle in f"{e.get('id')} {e.get('name')} {e.get('nameShort')}".lower()]
        if not params.get("include_params"):
            effects = [{k: e.get(k) for k in ("id", "name", "nameShort", "version", "licensed")} | {"param_count": len(_as_list(e.get("params")))}
                       for e in effects]
        return {"ok": True, "count": len(effects), "effects": effects}
    if what == "export_formats":
        ctx = {k: params[k] for k in ("width", "height", "framerate", "pixel_data_type", "pixel_format_type", "scan_type") if k in params}
        if "framerate" in ctx:
            ctx["framerate"] = f"{float(ctx['framerate']):.3f}"
        formats = LokiCatalog(client).export_formats(**ctx)
        if params.get("search"):
            needle = str(params["search"]).lower()
            formats = [f for f in formats if needle in json.dumps(f).lower()]
        return {"ok": True, "count": len(formats), "formats": formats}
    if what == "source":
        source = str(params.get("path") or "")
        if not source:
            raise LokiProtocolError("path is required (sequence notation like D:\\shots\\A001_[0086400-0087000].dpx, a movie file, or a folder)")
        if not parse_sequence(source) and not re.search(r"\.[A-Za-z0-9]{2,5}$", source):
            items = _as_list(_data(client.request("GetPathContents", {"path": source})))
            seqs = [i for i in items if isinstance(i, dict) and i.get("isSource")]
            return {"ok": True, "folder": source, "sources": seqs,
                    "hint": "pass one of these as path (folder\\itemName) for clip details"}
        return {"ok": True, "source": _data(client.request("GetSourceClipData", {"source": source}))}
    if what == "browse":
        path = str(params.get("path") or "")
        if not path:
            return {"ok": True, "drives": _data(client.request("GetDrivesInfo"))}
        return {"ok": True, "path": path, "items": _data(client.request("GetPathContents", {"path": path}))}
    raise LokiProtocolError(f"Unknown inspect target {what!r}")


def node_settings(client: LokiClient, params: dict[str, Any]) -> dict[str, Any]:
    """Read or change one node's render threads/memory or output/cache paths."""
    node_id = str(params.get("node_id") or "")
    if not node_id:
        nodes = _as_list(_data(client.request("GetConnectedNodesList")))
        if len(nodes) != 1:
            raise LokiProtocolError(f"node_id is required ({len(nodes)} nodes connected)")
        node_id = str(nodes[0].get("id"))
    before_prefs = _data(client.request("GetRenderingPreferences", node_id=node_id))
    before_paths = _data(client.request("GetNodePaths", node_id=node_id))
    prefs = {k: params[k] for k in ("render_frame_threads", "render_tile_threads", "render_dvo_threads", "image_memory_pool") if params.get(k) is not None}
    paths = {k: params[k] for k in ("output_path", "cache_path") if params.get(k)}
    out: dict[str, Any] = {"ok": True, "node_id": node_id, "rendering_preferences": before_prefs, "paths": before_paths}
    if not prefs and not paths:
        return out
    new_prefs = None
    if prefs:
        cur = before_prefs if isinstance(before_prefs, dict) else {}
        new_prefs = {
            "renderFrameThreads": int(prefs.get("render_frame_threads", cur.get("renderFrameThreads", 0))),
            "renderTileThreads": int(prefs.get("render_tile_threads", cur.get("renderTileThreads", 1))),
            "renderDVOThreads": int(prefs.get("render_dvo_threads", cur.get("renderDVOThreads", 0))),
            "imageMemoryPool": int(prefs.get("image_memory_pool", cur.get("imageMemoryPool", 0))),
        }
    new_paths = None
    if paths:
        cur = before_paths if isinstance(before_paths, dict) else {}
        new_paths = {"output": paths.get("output_path", cur.get("output", "")), "cache": paths.get("cache_path", cur.get("cache", ""))}
    out["proposed"] = {"rendering_preferences": new_prefs, "paths": new_paths}
    if params.get("dry_run", True):
        out["dry_run"] = True
        return out
    if new_prefs:
        client.request("SetRenderingPreferences", new_prefs, node_id=node_id)
    if new_paths:
        client.request("SetNodePaths", new_paths, node_id=node_id)
    out["dry_run"] = False
    out["after"] = {
        "rendering_preferences": _data(client.request("GetRenderingPreferences", node_id=node_id)),
        "paths": _data(client.request("GetNodePaths", node_id=node_id)),
    }
    return out


# --------------------------------------------------------------------------- preflight


def _source_info(client: LokiClient, source: str) -> dict[str, Any]:
    return _data(client.request("GetSourceClipData", {"source": source})) or {}


def preflight(
    client: LokiClient,
    target: TargetSpec,
    jobs: list[dict[str, Any]],
    *,
    check_filesystem: bool = True,
    free_space_margin: float = 0.27,
) -> dict[str, Any]:
    """Check RenderPreset jobs before queueing them. Never changes anything."""
    presets = {r["name"]: r for r in presets_detailed(client)}
    effects = {e.get("id"): e for e in LokiCatalog(client).effects()}
    nodes = _as_list(_data(client.request("GetConnectedNodesList")))
    report: list[dict[str, Any]] = []
    space_need: dict[str, int] = {}
    space_free: dict[str, int | None] = {}
    all_ok = True
    for idx, job in enumerate(jobs):
        checks: list[dict[str, Any]] = []

        def add(name: str, status: str, detail: str) -> None:
            checks.append({"check": name, "status": status, "detail": detail})

        source = str(job.get("source") or "")
        output = str(job.get("output") or "")
        preset_id = str(job.get("preset_id") or job.get("presetId") or "")
        add("nodes", "pass" if nodes else "fail", f"{len(nodes)} render node(s) connected")
        out_dir, out_name = _win_split(output) if output else ("", "")
        if not output:
            add("output", "fail", "output is required")
        elif not re.search(r"\.[A-Za-z0-9]{2,5}$", out_name):
            add("output", "fail", f"output must be a full file name with extension (e.g. {output.rstrip(chr(92))}\\NAME_.dpx), "
                                  "Loki passes it straight to the renderer")
        else:
            add("output", "pass", f"writes into {out_dir} as {out_name}")
        row = presets.get(preset_id)
        if row is None:
            add("preset", "fail", f"preset {preset_id!r} not found")
            preset = {}
        else:
            preset = row.get("preset") or {}
            add("preset", "pass", f"preset {preset_id!r} found")
            missing = [fx.get("id") for fx in _as_list(preset.get("inputFx")) if fx.get("id") not in effects]
            unlicensed = [fx.get("id") for fx in _as_list(preset.get("inputFx")) if effects.get(fx.get("id"), {}).get("licensed") is False]
            if missing or unlicensed:
                add("effects", "fail", f"unknown effects {missing}, unlicensed effects {unlicensed}")
            else:
                add("effects", "pass", f"{len(_as_list(preset.get('inputFx')))} effect(s) available and licensed")
            out_ext = os.path.splitext(out_name)[1].lstrip(".").lower()
            container = str((preset.get("exportParams") or {}).get("container") or "").lower()
            if out_ext and container and out_ext != container:
                add("extension", "warn", f"output extension .{out_ext} differs from preset container {container}")
        info: dict[str, Any] = {}
        try:
            info = _source_info(client, source)
            rng = info.get("clipRange") or {}
            add("source", "pass", f"{info.get('imageSizeAndFormat', {}).get('width')}x{info.get('imageSizeAndFormat', {}).get('height')} "
                                  f"@ {info.get('framerate')} fps, {int(rng.get('end', -1)) - int(rng.get('start', 0)) + 1} frames "
                                  f"from frame {info.get('startFrame')}, start TC {(info.get('startTimecode') or {}).get('timecodeString')}")
        except LokiProtocolError as exc:
            add("source", "fail", f"Loki cannot read the source: {exc}. Image sequences need the form folder\\name[first-last].ext")
        seq = parse_sequence(source)
        if seq and preset:
            pc = check_padding(client, source, int(preset.get("framePadding", 0)))
            add("padding", "pass" if pc["ok"] else "fail", pc["detail"])
        if job.get("in_position") or job.get("out_position"):
            add("range", "pass", f"partial render {job.get('in_position')} - {job.get('out_position')}")

        if check_filesystem and seq and output:
            try:
                src_scan = scan_folder(target, seq["folder"], ext=seq["ext"].lstrip("."), read_headers=False)
                want = set(range(seq["first"], seq["last"] + 1))
                pat = re.compile(rf"^{re.escape(seq['prefix'])}(\d+){re.escape(seq['ext'])}$", re.I)
                have = {int(m.group(1)): r[1] for r in src_scan["rows"] if (m := pat.match(r[0]))}
                src_missing = sorted(want - set(have))
                if src_missing:
                    add("source_frames", "warn", f"{len(src_missing)} frame(s) missing in the source itself: {frames_to_ranges(src_missing)[:10]}")
                else:
                    add("source_frames", "pass", f"all {len(want)} source frames present")
                est = sum(have.get(f, 0) for f in want)
                out_scan = scan_folder(target, out_dir, ext=os.path.splitext(out_name)[1].lstrip(".") or "dpx", read_headers=False)
                out_prefix = os.path.splitext(out_name)[0]
                opat = re.compile(rf"^{re.escape(out_prefix)}(\d+)\.", re.I)
                clash = [int(m.group(1)) for r in out_scan["rows"] if (m := opat.match(r[0])) and int(m.group(1)) in want]
                if clash:
                    add("collisions", "fail", f"{len(clash)} output frame(s) already exist (Loki would write '(0)' duplicates): "
                                              f"{frames_to_ranges(clash)[:10]}")
                else:
                    add("collisions", "pass", "no existing output frames in range")
                drive = PureWindowsPath(out_dir).drive.upper() or out_dir
                space_need[drive] = space_need.get(drive, 0) + est
                space_free[drive] = out_scan.get("disk_free_bytes")
            except Exception as exc:  # filesystem access is best effort
                add("filesystem", "warn", f"filesystem checks skipped: {exc}")
        ok = not any(c["status"] == "fail" for c in checks)
        all_ok = all_ok and ok
        report.append({"index": idx, "ok": ok, "source": source, "output": output, "preset_id": preset_id, "checks": checks})

    space: list[dict[str, Any]] = []
    for drive, need in space_need.items():
        free = space_free.get(drive)
        want_bytes = int(need * (1 + free_space_margin))
        fits = free is None or free >= want_bytes
        all_ok = all_ok and fits
        space.append({
            "drive": drive, "estimated_output_bytes": need, "needed_with_margin": want_bytes,
            "free_bytes": free, "margin": free_space_margin, "status": "pass" if fits else "fail",
            "note": "estimate assumes output frames the size of the source frames",
        })
    return {"ok": all_ok, "go": all_ok, "jobs": report, "disk_space": space}


# --------------------------------------------------------------------------- audit


def audit_pair(
    client: LokiClient | None,
    target: TargetSpec,
    *,
    source: str,
    output: str,
    output_prefix: str | None = None,
    expected_padding: int | None = None,
    expected_bit_depth: int | None = None,
    read_headers: bool = True,
) -> dict[str, Any]:
    """Compare one Loki output folder against its source sequence, frame by frame."""
    seq = parse_sequence(source)
    if seq is None:
        raise LokiProtocolError("source must use sequence notation folder\\name[first-last].ext")
    out_dir, out_name = _win_split(output)
    guess_prefix = False
    if re.search(r"\.[A-Za-z0-9]{2,5}$", out_name):
        prefix = output_prefix if output_prefix is not None else os.path.splitext(out_name)[0]
        out_ext = os.path.splitext(out_name)[1].lower()
    else:
        out_dir = output
        prefix = output_prefix if output_prefix is not None else seq["prefix"]
        guess_prefix = output_prefix is None
        out_ext = seq["ext"]
    pad = expected_padding or seq["padding"]
    want = list(range(seq["first"], seq["last"] + 1))

    src_scan = scan_folder(target, seq["folder"], ext=seq["ext"].lstrip("."), read_headers=read_headers)
    spat = re.compile(rf"^{re.escape(seq['prefix'])}(\d+){re.escape(seq['ext'])}$", re.I)
    src_rows = {int(m.group(1)): r for r in src_scan["rows"] if (m := spat.match(r[0]))}
    src_missing = [f for f in want if f not in src_rows]
    ref_hdr = next((r[2] for r in src_rows.values() if r[2] and r[2][0]), None)

    out_scan = scan_folder(target, out_dir, ext=out_ext.lstrip("."), read_headers=read_headers)
    if guess_prefix:
        # Loki writes <output name><frame number>: an output named "reel" next to
        # source "reel.0086400.dpx" gives "reel0086400.dpx". Use whichever spelling
        # the folder actually holds.
        bare = prefix.rstrip("._- ")
        if bare and bare != prefix:
            def hits(p: str) -> int:
                rx = re.compile(rf"^{re.escape(p)}(\d+){re.escape(out_ext)}$", re.I)
                return sum(1 for r in out_scan["rows"] if rx.match(r[0]))
            if hits(bare) > hits(prefix):
                prefix = bare
    opat = re.compile(rf"^{re.escape(prefix)}(\d+){re.escape(out_ext)}$", re.I)
    present: dict[int, list[Any]] = {}
    wrong_padding: list[str] = []
    collisions: list[str] = []
    strays: list[str] = []
    for row in out_scan["rows"]:
        name = row[0]
        if COLLISION_RE.match(name):
            collisions.append(name)
            continue
        m = opat.match(name)
        if not m:
            strays.append(name)
            continue
        if len(m.group(1)) != pad:
            wrong_padding.append(name)
        present[int(m.group(1))] = row

    broken: dict[int, str] = {}
    mismatched: dict[int, str] = {}
    for f, row in present.items():
        size, hdr = row[1], row[2]
        if size == 0:
            broken[f] = "zero bytes"
        elif out_ext == ".dpx" and read_headers:
            if not hdr or not hdr[0]:
                broken[f] = "not a readable DPX (truncated or bad magic)"
            elif hdr[1] and hdr[1] != size:
                broken[f] = f"truncated: {size} bytes, header declares {hdr[1]}"
            else:
                problems = []
                if ref_hdr and (hdr[2], hdr[3]) != (ref_hdr[2], ref_hdr[3]):
                    problems.append(f"{hdr[2]}x{hdr[3]} vs source {ref_hdr[2]}x{ref_hdr[3]}")
                if expected_bit_depth and hdr[4] != expected_bit_depth:
                    problems.append(f"{hdr[4]}-bit, expected {expected_bit_depth}")
                if problems:
                    mismatched[f] = "; ".join(problems)

    expected = [f for f in want if f not in src_missing]
    missing = [f for f in expected if f not in present]
    extra = sorted(f for f in present if f < seq["first"] or f > seq["last"])
    to_redo = sorted(set(missing) | set(broken))
    ok = not (to_redo or mismatched or collisions or wrong_padding)
    return {
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "source": source,
        "output_folder": out_dir,
        "output_prefix": prefix,
        "access": out_scan.get("access"),
        "expected_frames": len(expected),
        "present_frames": len(present),
        "source_missing": frames_to_ranges(src_missing),
        "missing": frames_to_ranges(missing),
        "broken": {str(k): v for k, v in sorted(broken.items())[:50]},
        "broken_count": len(broken),
        "header_mismatch": {str(k): v for k, v in sorted(mismatched.items())[:50]},
        "header_mismatch_count": len(mismatched),
        "collision_files": collisions[:50],
        "collision_count": len(collisions),
        "wrong_padding": wrong_padding[:20],
        "wrong_padding_count": len(wrong_padding),
        "outside_range": frames_to_ranges(extra),
        "stray_files": strays[:20],
        "redo_ranges": frames_to_ranges(to_redo),
        "disk_free_bytes": out_scan.get("disk_free_bytes"),
    }


def recovery_jobs(
    client: LokiClient,
    *,
    source: str,
    output_folder: str,
    output_prefix: str,
    redo_ranges: list[tuple[int, int]],
    preset_id: str,
    recovery_folder: str | None = None,
    priority: int = 60,
) -> dict[str, Any]:
    """Turn frame ranges into RenderPreset jobs limited by source timecode."""
    info = _source_info(client, source)
    if info.get("isDropFrame"):
        raise LokiProtocolError("drop-frame sources are not supported for automatic recovery ranges")
    fps = int(round(float(info.get("framerate") or 0)))
    if fps <= 0:
        raise LokiProtocolError(f"source frame rate unknown: {info.get('framerate')!r}")
    seq = parse_sequence(source) or {}
    # clipRange counts from 0; startFrame is the first file's frame number.
    start_frame = int(info.get("startFrame", seq.get("first", 0)) or 0)
    start_tc = _tc_to_frames(info.get("startTimecode") or "00:00:00:00", fps)
    ext = seq.get("ext", ".dpx")
    # A fresh folder per run: re-running recovery into a folder that already holds
    # frames would make Loki write "(0)" duplicates.
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = recovery_folder or str(_pp(output_folder) / "_loki_recovery" / stamp)
    out_file = str(_pp(folder) / f"{output_prefix}{ext}")
    jobs = []
    for a, b in redo_ranges:
        jobs.append({
            "source": source,
            "output": out_file,
            "preset_id": preset_id,
            "priority": priority,
            "in_position": _frames_to_tc(start_tc + (a - start_frame), fps),
            "out_position": _frames_to_tc(start_tc + (b - start_frame), fps),
            "frames": [a, b],
        })
    return {"recovery_folder": folder, "fps": fps, "jobs": jobs}


def promote_recovery(
    client: LokiClient | None,
    target: TargetSpec,
    *,
    source: str,
    output: str,
    recovery_folder: str,
    output_prefix: str | None = None,
    move_collisions: bool = True,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Put checked recovery frames into the output, then re-audit.

    Only frames the audit still needs are taken. Each must be a readable,
    complete DPX the size of a good output frame. Frames they replace and
    `(0)` duplicates go to `<recovery_folder>/replaced`; nothing is deleted.
    """
    before = audit_pair(client, target, source=source, output=output, output_prefix=output_prefix)
    needed = {f for a, b in before["redo_ranges"] for f in range(a, b + 1)}
    seq = parse_sequence(source) or {}
    pad = seq.get("padding", 7)
    prefix = before["output_prefix"]
    ext = os.path.splitext(_win_split(output)[1])[1].lower() or seq.get("ext", ".dpx")
    rec = scan_folder(target, recovery_folder, ext=ext.lstrip("."), read_headers=True)
    out_scan = scan_folder(target, before["output_folder"], ext=ext.lstrip("."), read_headers=True)
    good_ref = next((r[2] for r in out_scan["rows"] if r[2] and r[2][0] and r[1] and r[2][1] == r[1]), None)
    pat = re.compile(rf"^{re.escape(prefix)}(\d{{{pad}}}){re.escape(ext)}$", re.I)
    usable, rejected = [], {}
    for name, size, hdr in rec["rows"]:
        m = pat.match(name)
        if not m or int(m.group(1)) not in needed:
            continue
        if ext == ".dpx":
            if not hdr or not hdr[0] or (hdr[1] and hdr[1] != size) or size == 0:
                rejected[name] = "incomplete or unreadable DPX"
                continue
            if good_ref and (hdr[2], hdr[3], hdr[4]) != (good_ref[2], good_ref[3], good_ref[4]):
                rejected[name] = f"{hdr[2]}x{hdr[3]} {hdr[4]}-bit differs from the rest of the output"
                continue
        usable.append(name)
    still_missing = sorted(needed - {int(pat.match(n).group(1)) for n in usable})
    move_aside = before["collision_files"] if move_collisions else []
    res = _run_fs(target, "promote_frames", {
        "output_folder": before["output_folder"],
        "recovery_folder": recovery_folder,
        "backup_dir": str(_pp(recovery_folder) / "replaced"),
        "names": sorted(usable),
        "move_aside": move_aside,
        "dry_run": dry_run,
    }, recovery_folder)
    if not res.get("ok"):
        raise LokiProtocolError(f"promote failed: {res.get('error')}")
    out = {
        "ok": True,
        "dry_run": dry_run,
        "needed_frames": len(needed),
        "usable_recovery_frames": len(usable),
        "rejected": rejected,
        "not_in_recovery": frames_to_ranges(still_missing),
        "result": res,
    }
    if not dry_run:
        out["audit_after"] = audit_pair(client, target, source=source, output=output, output_prefix=output_prefix)
        out["ok"] = out["audit_after"]["ok"]
    return out

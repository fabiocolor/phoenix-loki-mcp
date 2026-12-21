"""End-to-end MCP stdio subprocess, stateful Loki WebSocket, and win_py worker tests."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from phoenix_loki_mcp import win_py
from phoenix_loki_mcp.config import TargetRegistry, TargetSpec
from phoenix_loki_mcp.loki import LokiProtocolError
from phoenix_loki_mcp.tools import ToolDispatcher


_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class StatefulMockLokiServer:
    """Faithful RFC 6455 stateful mock Loki 2.0 WebSocket server for E2E testing."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(16)
        self.sock.settimeout(0.5)
        self._stop = threading.Event()
        self.presets = [
            {"id": "preset-dryclean-10bit", "name": "DVO Dry Clean 10-bit Log DPX"},
            {"id": "preset-degrain-16bit", "name": "DVO Grain 16-bit Log DPX"},
        ]
        self.jobs: dict[str, dict] = {}
        self._next_id = 100
        self.seen_commands: list[str] = []
        self._thread = threading.Thread(target=self._loop, daemon=True)

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self.sock.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle_conn(conn)
            finally:
                conn.close()

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(5)
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = conn.recv(4096)
            if not chunk:
                return
            raw += chunk
        head_bytes, tail = raw.split(b"\r\n\r\n", 1)
        key = ""
        for line in head_bytes.decode("ascii", "replace").splitlines():
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        conn.sendall(
            f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        buf = bytearray(tail)

        def read_exact(n: int) -> bytes:
            while len(buf) < n:
                more = conn.recv(4096)
                if not more:
                    raise EOFError()
                buf.extend(more)
            out = bytes(buf[:n])
            del buf[:n]
            return out

        h0, h1 = read_exact(2)
        masked = bool(h1 & 0x80)
        ln = h1 & 0x7F
        if ln == 126:
            (ln,) = struct.unpack("!H", read_exact(2))
        elif ln == 127:
            (ln,) = struct.unpack("!Q", read_exact(8))
        mask = read_exact(4) if masked else b""
        payload = bytearray(read_exact(ln))
        if masked:
            for i in range(len(payload)):
                payload[i] ^= mask[i % 4]

        outer = json.loads(payload.decode("utf-8"))
        cmd = outer["commandName"]
        self.seen_commands.append(cmd)
        inner = json.loads(outer["data"]) if isinstance(outer.get("data"), str) else outer.get("data", {})
        resp_obj = self._dispatch(cmd, inner)
        resp_bytes = json.dumps(resp_obj).encode("utf-8")
        frame = bytearray([0x81])
        if len(resp_bytes) < 126:
            frame.append(len(resp_bytes))
        elif len(resp_bytes) < 65536:
            frame.append(126)
            frame.extend(struct.pack("!H", len(resp_bytes)))
        else:
            frame.append(127)
            frame.extend(struct.pack("!Q", len(resp_bytes)))
        frame.extend(resp_bytes)
        conn.sendall(bytes(frame))

    def _dispatch(self, cmd: str, data: dict) -> dict:
        if cmd == "GetPresets":
            return {"response": "Success", "data": json.dumps(self.presets)}
        if cmd == "RenderPreset":
            self._next_id += 1
            jid = f"job-{self._next_id}"
            self.jobs[jid] = {
                "jobId": jid,
                "source": data["source"],
                "output": data["output"],
                "presetId": data["presetId"],
                "priority": data.get("priority", 50),
                "JobStatus": "Queued",
                "polls": 0,
            }
            return {"response": "Success", "data": json.dumps({"jobId": jid, "status": "Queued"})}
        if cmd == "GetJobStatus":
            jid = data["jobId"]
            job = self.jobs.get(jid)
            if not job:
                return {"response": "Error", "data": f"Unknown job {jid}"}
            job["polls"] += 1
            # Advance status naturally on each poll unless cancelled or explicitly forced
            if job["JobStatus"] == "Queued" and job["polls"] >= 2:
                job["JobStatus"] = "InProgress"
            elif job["JobStatus"] == "InProgress" and job["polls"] >= 3:
                job["JobStatus"] = "Completed"
            if data.get("statusOnly"):
                return {"response": "Success", "data": json.dumps({"JobStatus": job["JobStatus"]})}
            return {"response": "Success", "data": json.dumps(job)}
        if cmd == "GetQueuedJobs":
            return {"response": "Success", "data": json.dumps([j for j in self.jobs.values() if j["JobStatus"] == "Queued"])}
        if cmd == "GetInProgressJobs":
            return {"response": "Success", "data": json.dumps([j for j in self.jobs.values() if j["JobStatus"] == "InProgress"])}
        if cmd == "GetCompletedJobs":
            return {"response": "Success", "data": json.dumps([j for j in self.jobs.values() if j["JobStatus"] == "Completed"])}
        if cmd == "GetFailedJobs":
            return {"response": "Success", "data": json.dumps([j for j in self.jobs.values() if j["JobStatus"] == "Failed"])}
        if cmd == "ChangeJobPriority":
            job = self.jobs[data["jobId"]]
            job["priority"] = data["priority"]
            return {"response": "Success", "data": json.dumps({"jobId": job["jobId"], "priority": job["priority"]})}
        if cmd == "CancelJob":
            job = self.jobs[data["jobId"]]
            job["JobStatus"] = "Cancelled"
            return {"response": "Success", "data": json.dumps({"jobId": job["jobId"], "JobStatus": "Cancelled"})}
        return {"response": "Error", "data": f"Unsupported {cmd}"}


class TestMcpSubprocessLokiAndWinPy(unittest.TestCase):
    def test_live_mcp_stdio_subprocess_full_loki_lifecycle(self):
        srv = StatefulMockLokiServer()
        srv.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "targets.json"
                proc = subprocess.Popen(
                    [sys.executable, "-m", "phoenix_loki_mcp", "--config", str(cfg)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                assert proc.stdin and proc.stdout

                def rpc(msg: dict):
                    proc.stdin.write(json.dumps(msg) + "\n")
                    proc.stdin.flush()
                    if "id" not in msg:
                        return None
                    return json.loads(proc.stdout.readline())

                try:
                    init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
                    self.assertEqual(init["result"]["serverInfo"]["name"], "phoenix-loki-mcp")
                    rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})

                    # Register mock Loki target
                    up = rpc({
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "targets_manage", "arguments": {
                            "action": "upsert", "name": "mock-loki", "loki_url": srv.ws_url, "set_default": True
                        }},
                    })
                    self.assertFalse(up["result"]["isError"])

                    # Query presets
                    pr = rpc({
                        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "loki_presets", "arguments": {"target": "mock-loki", "search": "dry clean"}},
                    })
                    self.assertEqual(pr["result"]["structuredContent"]["count"], 1)

                    # Dry-run render preset with verify_preset=True
                    dr = rpc({
                        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                        "params": {"name": "loki_render_preset", "arguments": {
                            "target": "mock-loki",
                            "source": r"M:\Film\R01\0000001.dpx",
                            "output": r"R:\Film\R01",
                            "preset_id": "preset-dryclean-10bit",
                            "dry_run": True,
                            "verify_preset": True,
                        }},
                    })
                    self.assertTrue(dr["result"]["structuredContent"]["preset_verified"])
                    self.assertTrue(dr["result"]["structuredContent"]["dry_run"])

                    # Live submit single job
                    sub = rpc({
                        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                        "params": {"name": "loki_render_preset", "arguments": {
                            "target": "mock-loki",
                            "source": r"M:\Film\R01\0000001.dpx",
                            "output": r"R:\Film\R01",
                            "preset_id": "preset-dryclean-10bit",
                            "priority": 60,
                            "dry_run": False,
                            "verify_preset": True,
                        }},
                    })
                    jid = sub["result"]["structuredContent"]["response"]["data"]["jobId"]

                    # Change priority
                    ch = rpc({
                        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                        "params": {"name": "loki_manage_job", "arguments": {
                            "target": "mock-loki", "action": "change_priority", "job_id": jid, "priority": 90
                        }},
                    })
                    self.assertEqual(ch["result"]["structuredContent"]["response"]["data"]["priority"], 90)

                    # Wait until completed
                    wt = rpc({
                        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                        "params": {"name": "loki_wait_job", "arguments": {
                            "target": "mock-loki", "job_id": jid, "poll_interval": 0.25, "timeout_seconds": 5.0
                        }},
                    })
                    self.assertTrue(wt["result"]["structuredContent"]["ok"])
                    self.assertEqual(wt["result"]["structuredContent"]["final_status"], "Completed")

                    # Submit batch of 2 jobs and cancel one
                    bt = rpc({
                        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                        "params": {"name": "loki_render_preset", "arguments": {
                            "target": "mock-loki",
                            "dry_run": False,
                            "verify_preset": True,
                            "jobs": [
                                {"source": r"M:\Film\R02\0000001.dpx", "output": r"R:\Film\R02", "preset_id": "preset-dryclean-10bit"},
                                {"source": r"M:\Film\R03\0000001.dpx", "output": r"R:\Film\R03", "preset_id": "preset-degrain-16bit"},
                            ],
                        }},
                    })
                    self.assertEqual(bt["result"]["structuredContent"]["succeeded"], 2)
                    jid2 = bt["result"]["structuredContent"]["jobs"][0]["response"]["data"]["jobId"]

                    cc = rpc({
                        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                        "params": {"name": "loki_manage_job", "arguments": {
                            "target": "mock-loki", "action": "cancel", "job_id": jid2
                        }},
                    })
                    self.assertEqual(cc["result"]["structuredContent"]["response"]["data"]["JobStatus"], "Cancelled")

                    # Queue summary
                    q = rpc({
                        "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                        "params": {"name": "loki_queue", "arguments": {"target": "mock-loki", "queue": "all"}},
                    })
                    self.assertEqual(q["result"]["structuredContent"]["counts"]["completed"], 1)
                    self.assertEqual(q["result"]["structuredContent"]["counts"]["queued"], 1)

                    # Negative: unknown tool returns JSON-RPC error without crashing server
                    bad = rpc({
                        "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                        "params": {"name": "nonexistent_tool", "arguments": {}},
                    })
                    self.assertIn("error", bad)

                    # Negative: invalid tool arguments return structured isError=True
                    bad_args = rpc({
                        "jsonrpc": "2.0", "id": 12, "method": "tools/call",
                        "params": {"name": "loki_manage_job", "arguments": {"target": "mock-loki", "action": "change_priority", "job_id": jid, "priority": 999}},
                    })
                    self.assertTrue(bad_args["result"]["isError"])

                    # Still alive after errors
                    pong = rpc({"jsonrpc": "2.0", "id": 13, "method": "ping"})
                    self.assertEqual(pong["result"], {})
                finally:
                    proc.stdin.close()
                    proc.wait(timeout=5)
                    proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()
                self.assertEqual(proc.returncode, 0)
                self.assertNotIn("CancelAllJobs", srv.seen_commands)
        finally:
            srv.stop()

    def test_win_py_actions_and_staging_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Watchfolder list + dry-run + live toggle + SHA-256 backup
            loki_root = root / "loki_root"
            wf_dir = loki_root / "watchFolders"
            wf_dir.mkdir(parents=True)
            wf_file = wf_dir / "test_wf.json"
            wf_file.write_text(json.dumps({"name": "TestWF", "enabled": True}) + "\n", encoding="utf-8")

            listed = win_py.dispatch_win_py("loki_watchfolders_list", {"loki_root": str(loki_root)})
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 1)
            self.assertTrue(listed["watchfolders"][0]["enabled"])

            dry = win_py.dispatch_win_py("loki_watchfolder_toggle", {
                "loki_root": str(loki_root), "fname": "test_wf.json", "enabled": False, "dry_run": True
            })
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["before_enabled"])
            self.assertFalse(dry["target_enabled"])

            toggled = win_py.dispatch_win_py("loki_watchfolder_toggle", {
                "loki_root": str(loki_root), "fname": "test_wf.json", "enabled": False, "dry_run": False
            })
            self.assertTrue(toggled["ok"])
            self.assertNotEqual(toggled["before_sha256"], toggled["after_sha256"])
            self.assertTrue(Path(toggled["backup_path"]).is_file())

            # Staging dir prep + refuse overwrite + promote
            final_dir = root / "exports" / "R01"
            stg_dir = root / "exports" / ".phoenix-mcp-staging" / "job1" / "R01"
            prep = win_py.dispatch_win_py("prepare_export_dir", {
                "target_dir": str(final_dir), "staging_dir": str(stg_dir), "allow_existing": False, "staged": True
            })
            self.assertTrue(prep["ok"])
            (stg_dir / "0000001.dpx").write_bytes(b"SDPX" + b"\x00" * 2070)
            promo = win_py.dispatch_win_py("promote_staging", {
                "staging_folder": str(stg_dir), "target_folder": str(final_dir)
            })
            self.assertTrue(promo["ok"])
            self.assertTrue((final_dir / "0000001.dpx").is_file())

            # Second prep with allow_existing=False must fail cleanly
            blocked = win_py.dispatch_win_py("prepare_export_dir", {
                "target_dir": str(final_dir), "staging_dir": str(stg_dir), "allow_existing": False, "staged": True
            })
            self.assertFalse(blocked["ok"])
            self.assertIn("already contains DPX", blocked["error"])

    def test_negative_validation_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = ToolDispatcher(TargetRegistry(Path(tmp) / "targets.json"))
            disp.dispatch("targets_manage", {"action": "upsert", "name": "t1", "ssh_host": "t1", "set_default": True})
            # Invalid DPX bit depth / padding / composition folder chars
            with self.assertRaises(ValueError):
                disp.dispatch("phoenix_render", {"action": "export_dpx", "project": "P", "composition": "R01", "output_root": "D:/out", "bit_depth": 12})
            with self.assertRaises(ValueError):
                disp.dispatch("phoenix_render", {"action": "export_dpx", "project": "P", "composition": "R01", "output_root": "D:/out", "padding": 4})
            with self.assertRaises(ValueError):
                disp.dispatch("phoenix_render", {"action": "export_dpx", "project": "P", "composition": "R01/bad", "output_root": "D:/out"})
            # Watchfolder path traversal blocked
            with self.assertRaises(LokiProtocolError):
                disp.dispatch("loki_watchfolders", {"target": "t1", "action": "set_enabled", "watchfolder_name": "../evil.json", "enabled": False})
            # Loki priority bounds blocked
            with self.assertRaises(LokiProtocolError):
                disp.dispatch("loki_manage_job", {"target": "t1", "action": "change_priority", "job_id": "j1", "priority": 101})


if __name__ == "__main__":
    unittest.main()

"""Tests for pure-stdlib RFC 6455 WebSocket client and Filmworkz Loki client."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import unittest

from phoenix_loki_mcp.loki import (
    LokiClient,
    LokiProtocolError,
    decode_loki_response,
    encode_loki_command,
    parse_jsonc,
)
from phoenix_loki_mcp.ws_client import websocket_request

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _serve_single_ws_exchange(response_fn):
    """Start a tiny loopback RFC 6455 server handling one text frame exchange."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def worker():
        conn, _ = srv.accept()
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            hdr_part, buf_tail = data.split(b"\r\n\r\n", 1)
            headers = hdr_part.decode("iso-8859-1").split("\r\n")
            ws_key = ""
            for h in headers[1:]:
                if h.lower().startswith("sec-websocket-key:"):
                    ws_key = h.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((ws_key + _WS_GUID).encode()).digest()).decode()
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            rx = bytearray(buf_tail)

            def read_exact(n: int) -> bytes:
                while len(rx) < n:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    rx.extend(chunk)
                out = bytes(rx[:n])
                del rx[:n]
                return out

            # Read masked client frame
            b0, b1 = read_exact(2)
            length = b1 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", read_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", read_exact(8))
            mask = read_exact(4)
            payload = read_exact(length)
            unmasked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload)).decode("utf-8")

            reply = response_fn(unmasked).encode("utf-8")
            frame = bytearray([0x81])
            if len(reply) < 126:
                frame.append(len(reply))
            elif len(reply) < 65536:
                frame.append(126)
                frame.extend(struct.pack("!H", len(reply)))
            else:
                frame.append(127)
                frame.extend(struct.pack("!Q", len(reply)))
            frame.extend(reply)
            conn.sendall(bytes(frame))
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return port, t


class TestWebSocketAndLoki(unittest.TestCase):
    def test_stdlib_websocket_roundtrip(self):
        seen = []

        def responder(msg: str) -> str:
            seen.append(json.loads(msg))
            return json.dumps(
                {
                    "commandName": "GetPresets",
                    "error": False,
                    "data": json.dumps([{"id": "p1", "name": "DRY CLEAN REEL"}]),
                }
            )

        port, thread = _serve_single_ws_exchange(responder)
        client = LokiClient(f"ws://127.0.0.1:{port}", timeout=5.0)
        res = client.get_presets()
        thread.join(timeout=2.0)

        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["presets"][0]["name"], "DRY CLEAN REEL")
        self.assertEqual(seen[0]["commandName"], "GetPresets")

    def test_websocket_large_payload_16bit_length(self):
        big_text = "A" * 1000
        port, thread = _serve_single_ws_exchange(lambda m: m)
        reply = websocket_request(f"ws://127.0.0.1:{port}", big_text, timeout=5.0)
        thread.join(timeout=2.0)
        self.assertEqual(reply, big_text)

    def test_cancel_all_jobs_strictly_blocked(self):
        with self.assertRaises(LokiProtocolError) as ctx:
            encode_loki_command("CancelAllJobs")
        self.assertIn("blocked", str(ctx.exception).lower())

    def test_unlisted_command_rejected(self):
        with self.assertRaises(LokiProtocolError):
            encode_loki_command("DropDatabase")

    def test_nested_json_encode_and_decode(self):
        wire = encode_loki_command("GetJobStatus", {"jobId": "j-1", "statusLevel": "statusBasic"})
        outer = json.loads(wire)
        self.assertEqual(outer["commandName"], "GetJobStatus")
        self.assertEqual(json.loads(outer["data"]), {"jobId": "j-1", "statusLevel": "statusBasic"})

        decoded = decode_loki_response(
            json.dumps({"commandName": "GetJobStatus", "error": False, "data": '{"JobStatus":"Completed"}'})
        )
        self.assertEqual(decoded["data"]["JobStatus"], "Completed")

    def test_decode_human_readable_frames(self):
        # Loki 2026.1 embeds unescaped JSON inside a pretty-printed envelope.
        raw = (
            '{\n  "data": "[{"name":"DRY CLEAN REEL","locked":false}]",\n  "id": null,\n'
            '  "command": 26,\n  "error": false,\n  "commandName": "GetPresets",\n  "humanReadable": true\n}'
        )
        resp = decode_loki_response(raw)
        self.assertEqual(resp["commandName"], "GetPresets")
        self.assertEqual(resp["data"], [{"name": "DRY CLEAN REEL", "locked": False}])
        err = (
            '{\n  "data": "{\\u0022Message\\u0022:\\u0022Preset does not exist\\u0022}",\n  "id": null,\n'
            '  "command": 7,\n  "error": true,\n  "commandName": "RenderPreset"\n}'
        )
        with self.assertRaises(LokiProtocolError):
            decode_loki_response(err)
        with self.assertRaises(LokiProtocolError):
            decode_loki_response("not json at all")

    def test_render_preset_dry_run_and_batch(self):
        sent = []

        def fake_sender(wire: str) -> str:
            req = json.loads(wire)
            sent.append(req)
            if req["commandName"] == "GetPresets":
                return json.dumps({"error": False, "data": json.dumps([{"id": "dry_reel", "name": "DRY CLEAN REEL"}])})
            return json.dumps({"error": False, "data": json.dumps({"jobId": "job-123"})})

        client = LokiClient("ws://mock:9092", sender=fake_sender)
        dry = client.render_preset(
            source=r"R:\IN\shot01",
            output=r"R:\OUT\shot01",
            preset_id="dry_reel",
            priority=40,
            dry_run=True,
            verify_preset=True,
        )
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["preset_verified"])
        self.assertEqual(len(sent), 1)  # Only GetPresets, never RenderPreset

        batch = client.render_batch(
            [
                {"source": r"R:\IN\a", "output": r"R:\OUT\a", "preset_id": "dry_reel", "priority": 50},
                {"source": r"R:\IN\b", "output": r"R:\OUT\b", "preset_id": "missing_preset", "priority": 50},
            ],
            dry_run=False,
            verify_presets=True,
        )
        self.assertFalse(batch["ok"])
        self.assertEqual(batch["succeeded"], 1)
        self.assertEqual(batch["failed"], 1)

    def test_queue_and_manage_job(self):
        def fake_sender(wire: str) -> str:
            req = json.loads(wire)
            cmd = req["commandName"]
            if cmd == "GetQueuedJobs":
                return json.dumps({"error": False, "data": json.dumps([{"id": "q1"}, {"id": "q2"}])})
            if cmd in {"GetInProgressJobs", "GetCompletedJobs", "GetFailedJobs"}:
                return json.dumps({"error": False, "data": "[]"})
            if cmd in {"CancelJob", "ChangeJobPriority"}:
                return json.dumps({"error": False, "data": "ok"})
            raise AssertionError(cmd)

        client = LokiClient("ws://mock:9092", sender=fake_sender)
        q = client.get_queue("all")
        self.assertEqual(q["counts"]["queued"], 2)
        self.assertEqual(q["counts"]["failed"], 0)
        self.assertTrue(client.cancel_job("q1")["ok"])
        self.assertTrue(client.change_job_priority("q2", 80)["ok"])
        with self.assertRaises(LokiProtocolError):
            client.change_job_priority("q2", 101)

    def test_parse_jsonc_and_wait_job(self):
        parsed = parse_jsonc('{\n  // comment line\n  "port": 8081\n}\n')
        self.assertEqual(parsed, {"port": 8081})

        states = iter(["Queued", "InProgress", "Completed"])

        def fake_sender(wire: str) -> str:
            st = next(states)
            return json.dumps({"error": False, "data": json.dumps({"JobStatus": st})})

        client = LokiClient("ws://mock:9092", sender=fake_sender)
        res = client.wait_job("job-42", poll_interval=0.01, timeout_seconds=5.0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["terminal"])
        self.assertEqual(res["final_status"], "Completed")
        self.assertEqual(res["polls"], 3)


if __name__ == "__main__":
    unittest.main()

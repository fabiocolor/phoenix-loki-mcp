"""Tests for MCP stdio server, tool schemas, redaction, and safety guards."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from phoenix_loki_mcp.config import TargetRegistry, TargetSpec, redact_sensitive
from phoenix_loki_mcp.mcp_server import McpServer, serve_stdio
from phoenix_loki_mcp.phoenix import PhoenixClient
from phoenix_loki_mcp.tools import TOOLS, ToolDispatcher


class TestMcpServerAndGuards(unittest.TestCase):
    def test_redaction_strips_keys_and_secrets(self):
        raw = "Activated ABCD-1234-EF56-7890 and Resolve ABCDE-12345-FGHIJ-67890-KLMNO password=supersecret"
        cleaned = redact_sensitive(raw)
        self.assertNotIn("ABCD-1234-EF56-7890", cleaned)
        self.assertNotIn("ABCDE-12345-FGHIJ-67890-KLMNO", cleaned)
        self.assertNotIn("supersecret", cleaned)
        self.assertIn("[REDACTED-KEY]", cleaned)

    def test_mcp_initialize_tools_and_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = TargetRegistry(Path(tmp) / "targets.json")
            server = McpServer(ToolDispatcher(reg))

            init = server.handle_message(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
            )
            self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
            self.assertEqual(init["result"]["serverInfo"]["name"], "phoenix-loki-mcp")

            listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_names = [t["name"] for t in listed["result"]["tools"]]
            self.assertEqual(len(tool_names), len(TOOLS))
            self.assertEqual(len(tool_names), 16)
            for n in ("get_status", "run_script", "run_script_unsafe", "get_api", "search_api", "get_docs",
                      "get_whats_new", "describe_project", "describe_effects", "get_image", "get_thumbnails",
                      "verify_output", "list_presets", "read_preset", "write_preset", "delete_preset"):
                self.assertIn(n, tool_names)
            for t in listed["result"]["tools"]:
                self.assertIn("readOnlyHint", t["annotations"])
                self.assertIn("title", t["annotations"])
            self.assertIn("run_script", init["result"]["instructions"])

            # Notification returns None
            self.assertIsNone(server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

            docs = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                          "params": {"name": "get_docs", "arguments": {"document": "SAFETY.md"}}})
            self.assertFalse(docs["result"]["isError"])
            self.assertIn("CancelAllJobs", docs["result"]["structuredContent"]["text"])

            res_list = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}})
            uris = [r["uri"] for r in res_list["result"]["resources"]]
            self.assertIn("phoenix-loki://docs/SKILLS.md", uris)
            res_read = server.handle_message({"jsonrpc": "2.0", "id": 5, "method": "resources/read",
                                              "params": {"uri": "phoenix-loki://docs/SKILLS.md"}})
            self.assertIn("Batch DVO clean", res_read["result"]["contents"][0]["text"])

            unknown = server.handle_message({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                                             "params": {"name": "nope", "arguments": {}}})
            self.assertEqual(unknown["error"]["code"], -32601)
            missing = server.handle_message({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                             "params": {"name": "search_api", "arguments": {}}})
            self.assertTrue(missing["result"]["isError"])

    def test_stdio_ndjson_and_content_length_framing(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "targets.json"
            # NDJSON test
            req = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n"
            out = io.BytesIO()
            rc = serve_stdio(config_path=cfg, stdin=io.BytesIO(req.encode()), stdout=out)
            self.assertEqual(rc, 0)
            resp = json.loads(out.getvalue().decode().strip())
            self.assertEqual(resp["id"], 10)
            self.assertEqual(resp["result"], {})

            # Content-Length framing test
            body = json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}).encode()
            framed = f"Content-Length: {len(body)}\r\n\r\n".encode() + body
            out2 = io.BytesIO()
            rc2 = serve_stdio(config_path=cfg, stdin=io.BytesIO(framed), stdout=out2)
            self.assertEqual(rc2, 0)
            raw = out2.getvalue().decode()
            self.assertTrue(raw.startswith("Content-Length:"))
            payload = json.loads(raw.split("\r\n\r\n", 1)[1])
            self.assertEqual(payload["id"], 11)

    def test_target_registry_and_phoenix_dry_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = TargetRegistry(Path(tmp) / "targets.json")
            disp = ToolDispatcher(reg)
            disp.dispatch(
                "targets_manage",
                {
                    "action": "upsert",
                    "name": "loki-ctl",
                    "ssh_host": "loki-ctl",
                    "phoenix_version": "2026.3",
                    "loki_url": "ws://192.0.2.10:9092",
                    "set_default": True,
                },
            )
            listed = disp.dispatch("targets_manage", {"action": "list"})
            self.assertEqual(listed["default_target"], "loki-ctl")

            # Dry run DPX export
            preview = disp.dispatch(
                "phoenix_render",
                {
                    "action": "export_dpx",
                    "project": "Film_R01",
                    "composition": "R01",
                    "output_root": r"D:\Exports",
                    "bit_depth": 16,
                    "padding": 7,
                    "record_in": 86400,
                    "length": 24,
                    "dry_run": True,
                },
            )
            self.assertTrue(preview["ok"])
            self.assertTrue(preview["dry_run"])
            self.assertEqual(preview["export_template"], r"D:\Exports\R01\$f.dpx")
            self.assertEqual(preview["export_format"], "rgb16_log")

            # Dry run staged DPX export
            staged = disp.dispatch(
                "phoenix_render",
                {
                    "action": "export_dpx",
                    "project": "Film_R01",
                    "composition": "R01",
                    "output_root": r"D:\Exports",
                    "bit_depth": 16,
                    "padding": 7,
                    "record_in": 86400,
                    "length": 24,
                    "staged": True,
                    "dry_run": True,
                },
            )
            self.assertTrue(staged["ok"])
            self.assertTrue(staged["staged"])
            self.assertIn(".phoenix-mcp-staging", staged["staging_folder"])

            # Dry run audio + QuickTime media export
            media_prev = disp.dispatch(
                "phoenix_render",
                {
                    "action": "export_media",
                    "project": "Film_R01",
                    "composition": "R01",
                    "export_path": r"D:\Exports\R01.mov",
                    "use_quicktime": True,
                    "export_audio": {"bits": 24, "channels": 2, "audio_only": False},
                    "dry_run": True,
                },
            )
            self.assertTrue(media_prev["ok"])
            self.assertIn("--use-quicktime", media_prev["arguments"])
            self.assertIn("--export-audio", media_prev["arguments"])

            # Batch dry run & FW2026.1 capture-list block
            batch_prev = disp.dispatch(
                "phoenix_batch",
                {
                    "commands": ["--project Film_R01 --composition R01 --scene-detect 0.7"],
                    "dry_run": True,
                },
            )
            self.assertTrue(batch_prev["ok"])
            ops_prev = disp.dispatch(
                "phoenix_batch",
                {
                    "mode": "ops",
                    "project": "Film_R01",
                    "composition": "R01",
                    "commands": [r"splice Z:\shots\001.dpx 100 - V1"],
                    "dry_run": True,
                },
            )
            self.assertTrue(ops_prev["ok"])
            self.assertEqual(ops_prev["flag"], "--ops-file")
            with self.assertRaises(ValueError):
                disp.dispatch("phoenix_batch", {"commands": ["--capture-list"], "dry_run": True})

            # Direct FW2026.1 capture-list block
            phx = PhoenixClient(TargetSpec(name="ws9", ssh_host="grade-ws9", phoenix_version="2026.1"))
            with self.assertRaises(ValueError):
                phx._run_cli(["--capture-list"])


if __name__ == "__main__":
    unittest.main()

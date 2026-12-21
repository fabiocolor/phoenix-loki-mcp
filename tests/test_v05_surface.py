"""0.5 surface: script sandbox, references, docs, what's new, frame viewing and preset guards."""

from __future__ import annotations

import base64
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from phoenix_loki_mcp import frames, knowledge  # noqa: E402
from phoenix_loki_mcp.config import TargetRegistry, TargetSpec  # noqa: E402
from phoenix_loki_mcp.library import api_stub  # noqa: E402
from phoenix_loki_mcp.loki import ALLOWED_COMMANDS  # noqa: E402
from phoenix_loki_mcp.script_runner import ScriptRejected, check_safe, run_in_child  # noqa: E402
from phoenix_loki_mcp.tools import ToolDispatcher, call_tool  # noqa: E402


def write_dpx(path: Path, w: int, h: int, frame: int, value: int, transfer: int = 3) -> None:
    """Minimal 10-bit RGB filled (method A) DPX with a horizontal ramp plus a constant offset."""
    off = 8192
    hdr = bytearray(off)
    hdr[0:4] = b"SDPX"
    struct.pack_into(">I", hdr, 4, off)
    struct.pack_into(">I", hdr, 16, off + w * h * 4)
    struct.pack_into(">I", hdr, 772, w)
    struct.pack_into(">I", hdr, 776, h)
    hdr[800], hdr[801], hdr[802], hdr[803] = 50, transfer, transfer, 10
    struct.pack_into(">H", hdr, 804, 1)
    struct.pack_into(">I", hdr, 808, off)
    hdr[1920:1924] = bytes([0x01, 0x00, 0x00, frame % 24 // 10 * 16 + frame % 24 % 10])
    struct.pack_into("<I", hdr, 2064, frame)
    px = bytearray()
    for _y in range(h):
        for x in range(w):
            r = min(1023, value + x * 4)
            px += struct.pack(">I", (r << 22) | (value << 12) | (value << 2))
    path.write_bytes(bytes(hdr) + bytes(px))


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


class TestSandbox(unittest.TestCase):
    def test_refusals(self):
        for bad in ("import os", "open('x')", "x = ().__class__", "'{0.__class__}'.format(1)",
                    "getattr(1, 'real')", "from subprocess import run", "eval('1')",
                    "g = (i for i in [1]); g.gi_frame"):
            with self.assertRaises(ScriptRejected, msg=bad):
                check_safe(bad)

    def test_allowed(self):
        check_safe("import math, json\nfrom collections import Counter\nresult = f'{math.pi:.2f}'")

    def test_child_runs_and_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = str(Path(tmp) / "targets.json")
            refused = run_in_child("result = type(phoenix).__name__", safe=True, timeout=30, config_path=cfg)
            self.assertFalse(refused["ok"])
            self.assertIn("refused", refused["error"])
            res = run_in_child("import math\nprint('hi')\nresult = {'pi': round(math.pi, 3)}",
                               safe=True, timeout=30, config_path=cfg)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["result"], {"pi": 3.142})
            self.assertIn("hi", res["output"])
            err = run_in_child("x = 1\nraise ValueError('boom')", safe=True, timeout=30, config_path=cfg)
            self.assertFalse(err["ok"])
            self.assertIn("boom", err["error"])
            self.assertIn("line 2", err["error"])
            docs = run_in_child("result = mcp_tool('get_docs', document='SKILLS.md')['sections'][:2]",
                                safe=True, timeout=30, config_path=cfg)
            self.assertTrue(docs["ok"], docs)
            self.assertEqual(len(docs["result"]), 2)
            blocked = run_in_child("mcp_tool('run_script_unsafe', script='1')", safe=True, timeout=30, config_path=cfg)
            self.assertFalse(blocked["ok"])
            unsafe = run_in_child("import os\nresult = os.path.basename('/a/b.txt')", safe=False, timeout=30,
                                  config_path=cfg)
            self.assertEqual(unsafe["result"], "b.txt")
            slow = run_in_child("import time\ntime.sleep(5)", safe=True, timeout=1, config_path=cfg)
            self.assertTrue(slow.get("timed_out"))

    def test_loki_command_guard_in_script(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = TargetRegistry(Path(tmp) / "targets.json")
            reg.upsert(TargetSpec(name="lab", transport="ssh", ssh_host="lab", loki_url="ws://127.0.0.1:9"), set_default=True)
            res = run_in_child("loki.command('CancelAllJobs')", safe=True, timeout=30, config_path=str(reg.config_path))
            self.assertFalse(res["ok"])
            self.assertIn("blocked", res["error"])


class TestReferences(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = ToolDispatcher(TargetRegistry(Path(self.tmp.name) / "targets.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_library_stub(self):
        stub = api_stub()
        for needle in ("class Phoenix", "class Loki", "def audit(", "def cli(", "def save_watchfolder(", "mcp_tool"):
            self.assertIn(needle, stub)
        one = call_tool(self.d, "get_api", {"api": "library", "types": ["Loki.audit"]})
        self.assertIn("def audit(", one["text"])
        self.assertNotIn("def cli(", one["text"])

    def test_search(self):
        res = call_tool(self.d, "search_api", {"pattern": "watchfolder", "api": "library"})
        self.assertTrue(any("save_watchfolder" in h for h in res["matches"]["library"]))
        res = call_tool(self.d, "search_api", {"pattern": "ChangeJobPosition", "api": "loki_commands"})
        self.assertIn("not implemented", res["matches"]["loki_commands"][0])

    def test_loki_reference_matches_code(self):
        text = (knowledge.DOCS_DIR / "LOKI_API.md").read_text("utf-8")
        available = set()
        for title, body in knowledge._sections(text, "### "):
            if title and body.split("\n")[1].startswith("available"):
                available |= {t.strip() for t in title.split(",")}
        self.assertEqual(available, set(ALLOWED_COMMANDS))
        cmds = call_tool(self.d, "get_api", {"api": "loki_commands", "types": ["RenderPreset"]})
        self.assertIn("inPosition", cmds["text"])

    def test_docs_and_whats_new(self):
        idx = call_tool(self.d, "get_docs", {})
        self.assertIn("Batch DVO clean on Loki", idx["sections"])
        sec = call_tool(self.d, "get_docs", {"section": "watchfolder"})
        self.assertIn("save_watchfolder", sec["text"])
        new = call_tool(self.d, "get_whats_new", {"since": "2026.1.006"})
        self.assertFalse(any(e["product"] == "Loki" for e in new["entries"]))
        self.assertTrue(any(e["product"] == "Phoenix" and e["version"].startswith("2026.3") for e in new["entries"]))
        by_date = call_tool(self.d, "get_whats_new", {"since": "2026-12-01", "product": "Loki"})
        self.assertEqual(len(by_date["entries"]), 1)

    def test_agent_preset_name_rules(self):
        with self.assertRaises(ValueError):
            call_tool(self.d, "write_preset", {"name": "Client Grade", "kind": "loki", "effects": []})
        with self.assertRaises(ValueError):
            call_tool(self.d, "delete_preset", {"name": "Client Grade", "kind": "loki"})


class TestFrames(unittest.TestCase):
    def test_image_and_grid(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "R1"
            folder.mkdir()
            for f in range(86400, 86420):
                write_dpx(folder / f"A001_{f:07d}.dpx", 128, 96, f, 300 + (f - 86400) * 10)
            spec = TargetSpec(name="local", transport="local")
            img = frames.get_image(spec, str(folder), frame=86405, max_dimension=64)
            self.assertEqual(img["width"], 128)
            self.assertEqual(img["view"], "log")
            w, h = png_size(base64.b64decode(img["_image_png"]))
            self.assertEqual((w, h), (64, 48))
            raw = frames.get_image(spec, str(folder / "A001_0086400.dpx"), view="raw", roi=[0.5, 0.0, 0.5, 1.0])
            self.assertEqual(raw["view"], "raw")
            self.assertEqual(png_size(base64.b64decode(raw["_image_png"])), (64, 96))
            grid = frames.get_thumbnails(spec, str(folder), count=6, max_dimension=300)
            self.assertEqual(grid["shown"], 6)
            self.assertEqual(grid["cells"][0]["frame"], 86400)
            self.assertEqual(grid["cells"][-1]["frame"], 86419)
            gw, gh = png_size(base64.b64decode(grid["_image_png"]))
            self.assertLessEqual(gw, 300)
            # pixel check: decode the first PNG row of the raw view and compare with the DPX code value >> 2
            data = base64.b64decode(raw["_image_png"])
            idat = data[data.index(b"IDAT") + 4:]
            rows = zlib.decompressobj().decompress(idat)
            self.assertEqual(rows[0], 0)  # filter byte
            self.assertEqual(tuple(rows[1:4]), ((300 + 64 * 4) >> 2, 300 >> 2, 300 >> 2))



class TestLicenceAndSetup(unittest.TestCase):
    def test_licence_failure_is_plain(self):
        from phoenix_loki_mcp.phoenix import _flag_licence
        raw = _flag_licence({"ok": True, "exit_code": 4294967295,
                             "lines": ["License Failure: Phoenix Finish 2026.3.001 (-)", "No valid license found"]})
        self.assertFalse(raw["ok"])
        self.assertTrue(raw["licence_failure"])
        self.assertIn("no valid licence", raw["error"])

    def test_setup_writes_json_and_toml_with_backups(self):
        import os
        from unittest import mock
        from phoenix_loki_mcp import setup_clients
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".cursor").mkdir()
            (Path(home) / ".cursor" / "mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}}')
            (Path(home) / ".codex").mkdir()
            with mock.patch.dict(os.environ, {"HOME": home}), mock.patch("shutil.which", return_value=None):
                dry = setup_clients.setup(["cursor", "codex"], dry_run=True)
                self.assertIn("would_set", dry["results"]["cursor"])
                res = setup_clients.setup(["cursor", "codex"])
                again = setup_clients.setup(["cursor", "codex"])
            cur = json.loads((Path(home) / ".cursor" / "mcp.json").read_text())
            self.assertIn("other", cur["mcpServers"])
            self.assertIn("phoenix-loki", cur["mcpServers"])
            self.assertTrue(res["results"]["cursor"]["backup"])
            self.assertIn("[mcp_servers.phoenix_loki]", (Path(home) / ".codex" / "config.toml").read_text())
            self.assertFalse(again["results"]["cursor"]["changed"])
            self.assertFalse(again["results"]["codex"]["changed"])


class VersionAwareTests(unittest.TestCase):
    """Behaviour that has to hold from Phoenix/Nucoda 2025.4 to the latest release."""

    def test_notes_root_read_from_prefs(self) -> None:
        from phoenix_loki_mcp.win_py import _notes_root_from_prefs
        with tempfile.TemporaryDirectory() as base:
            ver = Path(base) / "FW2025_4"
            self.assertEqual(_notes_root_from_prefs(str(ver), base), str(Path(base) / "Notes"))
            allusers = ver / "root" / "Users" / "AllUsers"
            allusers.mkdir(parents=True)
            (allusers / "general.prefs").write_bytes(
                b'{\r\n    compositionNotesRootDir "X:\\comp\\"\r\n    notesRootDir "D:\\Nucoda\\2025_4\\notes\\"\r\n}\r\n')
            self.assertEqual(_notes_root_from_prefs(str(ver), base), "D:\\Nucoda\\2025_4\\notes")
            user = ver / "root" / "Users" / "Default"
            user.mkdir(parents=True)
            (user / "general.prefs").write_bytes(b'    notesRootDir "E:\\notes"\n')
            self.assertEqual(_notes_root_from_prefs(str(ver), base), "E:\\notes")

    def test_effect_version_looked_up(self) -> None:
        from unittest import mock
        from phoenix_loki_mcp.phoenix import PhoenixClient
        lines = ["                                          DVO Dust                      ASC3 (version: 2.0)",
                 "                                     DVO Dry Clean                  DvoDust2 (version: 3.0)"]
        client = PhoenixClient(TargetSpec(name="local", transport="local"))
        with mock.patch.object(PhoenixClient, "list_items", return_value={"ok": True, "lines": lines}) as li:
            self.assertEqual(client.effect_info("DvoDust2"), {"version": "3 0", "gui_name": "DVO Dry Clean", "listed": True})
            self.assertEqual(client.effect_info("DvoDust2")["version"], "3 0")
            self.assertEqual(li.call_count, 1)
            self.assertEqual(client.effect_info("NotThere")["version"], "1 0")

    def test_unknown_and_missing_arguments(self) -> None:
        d = ToolDispatcher(TargetRegistry(Path(tempfile.mkdtemp()) / "targets.json"))
        with self.assertRaisesRegex(ValueError, "unknown argument.*code"):
            call_tool(d, "run_script", {"code": "print(1)"})
        with self.assertRaisesRegex(ValueError, "missing required.*script"):
            call_tool(d, "run_script", {"script": ""})

    def test_first_frame_path(self) -> None:
        from phoenix_loki_mcp.tools import first_frame_path
        spec = TargetSpec(name="local", transport="local")
        with tempfile.TemporaryDirectory() as tmp:
            for f in (86401, 86400, 86402):
                (Path(tmp) / f"A001_{f:07d}.dpx").write_bytes(b"x")
            first = tmp + "/A001_0086400.dpx"
            self.assertEqual(first_frame_path(spec, tmp + "/A001_%07d.dpx"), first)
            self.assertEqual(first_frame_path(spec, tmp + "/A001_#######.dpx"), first)
            self.assertEqual(first_frame_path(spec, tmp), first)
            self.assertEqual(first_frame_path(spec, tmp + "/clip.mov"), tmp + "/clip.mov")
    def test_mcp_tool_accepts_name_argument(self) -> None:
        res = run_in_child('try:\n    mcp_tool("read_preset", kind="loki", name="MCP_x")\nexcept Exception as e:\n    result = str(e)',
                           safe=True, timeout=60, config_path=str(Path(tempfile.mkdtemp()) / "t.json"))
        self.assertTrue(res["ok"], res)
        self.assertNotIn("multiple values", str(res["result"]))
    def test_licences_read_without_keys(self) -> None:
        import datetime
        from phoenix_loki_mcp.win_py import _licences
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "1234-5678-9012-3456.lic").write_text(
                "LICENSE digitalvis phoenix_ultimate 2029.1 17-dec-2026 1 sig=\"SECRETSIG\" hostid=abc\n")
            (Path(d) / "License.lic").write_text("LICENSE digitalvis loki 2099.9 31-dec-2099 uncounted hostid=ANY\n")
            rows = _licences(datetime.date(2026, 12, 20), (d,))
        self.assertEqual([(r["product"], r["expired"], r["file"]) for r in rows],
                         [("phoenix_ultimate", True, "…3456.lic"), ("loki", False, "License.lic")])
        self.assertNotIn("SECRETSIG", json.dumps(rows))
        self.assertNotIn("1234-5678", json.dumps(rows))
    def test_pref_dir_user_then_allusers(self) -> None:
        from phoenix_loki_mcp.win_py import _pref_dir
        with tempfile.TemporaryDirectory() as base:
            ver = Path(base) / "FW2026_3"
            for who, body in (("AllUsers", b'  projectRootDir "\\\\nas\\phoenix\\Projects\\"\n  cacheRootDir "S:\\cache\\"\n'),
                              ("MCP_TEST", b'  projectRootDir "D:\\lab\\projects\\"\n')):
                (ver / "root" / "Users" / who).mkdir(parents=True)
                (ver / "root" / "Users" / who / "general.prefs").write_bytes(body)
            self.assertEqual(_pref_dir(str(ver), "projectRootDir", "MCP_TEST"), "D:\\lab\\projects")
            self.assertEqual(_pref_dir(str(ver), "projectRootDir", "Default"), "\\\\nas\\phoenix\\Projects")
            self.assertEqual(_pref_dir(str(ver), "cacheRootDir", "MCP_TEST"), "S:\\cache")
            self.assertIsNone(_pref_dir(str(ver), "notesRootDir", "MCP_TEST"))
    def test_dpx_frame_size(self) -> None:
        from phoenix_loki_mcp.tools import dpx_frame_size
        spec = TargetSpec(name="local", transport="local")
        with tempfile.TemporaryDirectory() as tmp:
            write_dpx(Path(tmp) / "A001_0086400.dpx", 64, 36, 0, 100)
            self.assertEqual(dpx_frame_size(spec, tmp + "/A001_0086400.dpx"), (64, 36))
            self.assertIsNone(dpx_frame_size(spec, tmp + "/clip.mov"))

if __name__ == "__main__":
    unittest.main()


class TestLittleEndianTimecode(unittest.TestCase):
    def test_xpds_timecode_is_read_in_file_byte_order(self):
        import struct, tempfile
        from pathlib import Path
        from phoenix_loki_mcp import dpx, win_py
        buf = bytearray(2068 + 64)
        buf[0:4] = b"XPDS"
        struct.pack_into("<I", buf, 16, len(buf))
        struct.pack_into("<I", buf, 772, 64)
        struct.pack_into("<I", buf, 776, 32)
        buf[801], buf[802], buf[803] = 3, 1, 10
        struct.pack_into("<f", buf, 1940, 24.0)
        struct.pack_into("<I", buf, 1920, 0x01000107)  # 01:00:01:07 as a little-endian word
        self.assertEqual(win_py._tc_bytes(bytes(buf)).hex(), "01000107")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp, "a.0086431.dpx")
            p.write_bytes(bytes(buf))
            self.assertEqual(dpx.read_dpx_header(p).timecode, "01:00:01:07")
        buf[0:4] = b"SDPX"
        buf[1920:1924] = bytes.fromhex("01000107")
        self.assertEqual(win_py._tc_bytes(bytes(buf)).hex(), "01000107")

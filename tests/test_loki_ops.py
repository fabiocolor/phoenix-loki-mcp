"""Offline tests for Loki preset/watchfolder management, preflight helpers and the output audit."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from phoenix_loki_mcp import loki_ops  # noqa: E402
from phoenix_loki_mcp.config import TargetSpec  # noqa: E402
from phoenix_loki_mcp.loki import (  # noqa: E402
    LokiClient,
    LokiProtocolError,
    decode_loki_response,
    encode_loki_command,
)
from test_comp_dpx_sqlite import _write_synthetic_dpx  # noqa: E402

EFFECTS = [
    {
        "id": "DvoDust2", "name": "DVO Dry Clean", "nameShort": "DVO Dry Clean", "version": [3, 0], "licensed": True,
        "params": [
            {"id": "fStrength", "name": "Strength", "type": "Float", "default": 1, "range": [0, 2]},
            {"id": "nMode", "name": "Mode", "type": "Enum", "default": "Luma", "enumerators": ["Luma", "RGB"]},
            {"id": "bEnable", "name": "Enable", "type": "Bool", "default": True},
        ],
    },
    {"id": "DvoSteady", "name": "DVO Steady", "nameShort": "DVO Steady", "version": [1, 0], "licensed": False, "params": []},
]
EXPORTS = [
    {
        "container": "dpx",
        "codecs": [{
            "exportFormatId": "dpx/Nucoda", "name": "DPX",
            "params": [
                {"id": "mode", "type": "Enum", "values": ["big endian", "little endian"], "value": "big endian"},
                {"id": "depth", "type": "Enum", "values": ["16 bit RGB", "10 bit RGB"], "value": "10 bit RGB"},
                {"id": "monochrome", "type": "Bool", "value": False},
                {"id": "tempFilesLocally", "type": "Bool", "value": False},
            ],
        }],
    }
]


class FakeLoki:
    """Minimal in-memory Loki server speaking the 2026.1 envelope."""

    def __init__(self):
        self.presets: dict[str, dict] = {}
        self.watchfolders: list[dict] = []
        self.sent: list[dict] = []
        self.source_info = {
            "framerate": "24.000", "clipRange": {"start": 0, "end": 29}, "startFrame": 86400, "isDropFrame": False,
            "startTimecode": {"hour": 1, "minute": 0, "second": 0, "frame": 0, "timecodeString": "01:00:00:00"},
            "imageSizeAndFormat": {"width": 640, "height": 360},
        }

    def __call__(self, wire: str) -> str:
        msg = json.loads(wire)
        self.sent.append(msg)
        cmd = msg["commandName"]
        data = json.loads(msg["data"]) if "data" in msg else None
        out: object = None
        if cmd == "GetEffectsWithParams":
            out = EFFECTS
        elif cmd == "GetExportOptions":
            out = EXPORTS
        elif cmd == "GetPresetsDetailed":
            # Loki embeds presetData as unescaped JSON inside a string; reproduce that.
            items = ",".join(
                '{"name":"%s","locked":false,"presetData":"%s"}' % (n, json.dumps(p, separators=(",", ":")))
                for n, p in self.presets.items()
            )
            return '{\r\n  "data": "[%s]",\r\n  "id": null,\r\n  "commandName": "%s",\r\n  "humanReadable": true\r\n}' % (items, cmd)
        elif cmd in ("CreatePreset", "UpdatePreset"):
            body = {k: v for k, v in data.items() if k != "name"}
            self.presets[data["name"]] = body
            out = body
        elif cmd == "DeletePreset":
            self.presets.pop(data["name"], None)
        elif cmd == "GetWatchFolders":
            out = self.watchfolders
        elif cmd in ("CreateWatchFolder", "UpdateWatchFolder"):
            self.watchfolders = [w for w in self.watchfolders if w["id"] != data["id"]] + [data]
        elif cmd in ("EnableWatchFolder", "DisableWatchFolder"):
            for w in self.watchfolders:
                if w["id"] == data["id"]:
                    w["enabled"] = cmd == "EnableWatchFolder"
        elif cmd == "DeleteWatchFolder":
            self.watchfolders = [w for w in self.watchfolders if w["id"] != data["id"]]
        elif cmd in ("GetQueuedJobs", "GetInProgressJobs", "GetConnectedNodesList"):
            out = [{"id": "NODE1"}] if cmd == "GetConnectedNodesList" else []
        elif cmd == "GetSourceClipData":
            out = self.source_info
        return json.dumps({"data": json.dumps(out), "error": False, "commandName": cmd})


def _client() -> tuple[LokiClient, FakeLoki]:
    fake = FakeLoki()
    return LokiClient("ws://fake:9092", sender=fake), fake


class TestHelpers(unittest.TestCase):
    def test_parse_sequence_and_ranges(self):
        seq = loki_ops.parse_sequence(r"D:\scans\A001\A001_[00086400-00086429].dpx")
        self.assertEqual(seq["folder"], r"D:\scans\A001")
        self.assertEqual((seq["prefix"], seq["first"], seq["last"], seq["padding"], seq["ext"]), ("A001_", 86400, 86429, 8, ".dpx"))
        self.assertIsNone(loki_ops.parse_sequence(r"D:\scans\clip.mov"))
        self.assertEqual(loki_ops.frames_to_ranges([5, 3, 4, 9, 11, 10]), [(3, 5), (9, 11)])

    def test_node_id_envelope_and_new_commands(self):
        wire = json.loads(encode_loki_command("GetNodePaths", node_id="NODE1"))
        self.assertEqual(wire["nodeId"], "NODE1")
        with self.assertRaises(LokiProtocolError):
            encode_loki_command("CancelAllJobs")
        with self.assertRaises(LokiProtocolError):
            encode_loki_command("ClearJobLogs", {"logsType": 0})

    def test_presets_detailed_embedded_json(self):
        raw = ('{\r\n  "data": "[{"name":"A","locked":false,"presetData":"{"framePadding":7,'
               '"inputFx":[{"id":"ASC3","params":{"basicMode.mode":"Medium"}}]}"}]",\r\n  "id": null,\r\n'
               '  "commandName": "GetPresetsDetailed"\r\n}')
        resp = decode_loki_response(raw)
        self.assertEqual(resp["data"][0]["presetData"]["framePadding"], 7)

    def test_error_frame_message(self):
        raw = json.dumps({"data": json.dumps({"Message": "Path field cannot be empty"}), "error": True, "commandName": "GetPathContents"})
        with self.assertRaisesRegex(LokiProtocolError, "Path field cannot be empty"):
            decode_loki_response(raw)

    def test_render_preset_positions(self):
        client, fake = _client()
        res = client.render_preset(source="s", output="o.dpx", preset_id="p", dry_run=True,
                                   in_position="01:00:00:05", out_position="01:00:00:07")
        self.assertIn("inPosition", res["wire_payload"])
        with self.assertRaises(LokiProtocolError):
            client.render_preset(source="s", output="o.dpx", preset_id="p", dry_run=True, in_position="5")
        with self.assertRaises(LokiProtocolError):
            client.render_preset(source="s", output="o.dpx", preset_id="p", dry_run=True, in_position="5", out_position="9")


class TestPresets(unittest.TestCase):
    def test_validate_reports_every_problem(self):
        client, _ = _client()
        res = loki_ops.manage_preset(client, "validate", {
            "name": "BAD",
            "effects": [{"effect": "DVO Dry Clean", "params": {"fStrength": 5, "Mode": "Chroma", "nope": 1}},
                        {"effect": "DVO Steady"}, {"effect": "Missing"}],
            "export_format": "dpx", "export_params": {"depth": "11 bit RGB", "bogus": 1},
            "frame_padding": 7, "check_source": r"D:\s\A_[00000000-00000009].dpx",
        })
        self.assertFalse(res["ok"])
        text = " | ".join(res["errors"])
        for needle in ("outside 0..2", "'Chroma' is not one of", "unknown parameter 'nope'", "not licensed",
                       "unknown effect 'Missing'", "'11 bit RGB'", "'bogus' does not exist", "framePadding 7 != source 8"):
            self.assertIn(needle, text)

    def test_create_update_clone_delete(self):
        client, fake = _client()
        res = loki_ops.manage_preset(client, "create", {
            "name": "DC", "effects": [{"effect": "dvo dry clean", "params": {"Strength": 1.2, "nMode": "rgb"}}],
            "export_format": "DPX", "export_params": {"monochrome": False}, "frame_padding": 8,
        })
        self.assertTrue(res["dry_run"])
        self.assertNotIn("DC", fake.presets)
        fx = res["preset"]["inputFx"][0]
        self.assertEqual((fx["id"], fx["params"]), ("DvoDust2", {"fStrength": 1.2, "nMode": "RGB"}))
        params = {p["id"]: p["value"] for p in res["preset"]["exportParams"]["params"]}
        self.assertEqual(params, {"mode": "big endian", "depth": "10 bit RGB", "monochrome": "false"})

        loki_ops.manage_preset(client, "create", {"name": "DC", "effects": [{"effect": "DvoDust2"}], "frame_padding": 8, "dry_run": False})
        self.assertIn("DC", fake.presets)
        up = loki_ops.manage_preset(client, "update", {"name": "DC", "export_params": {"depth": "16 bit RGB"}, "dry_run": False})
        self.assertTrue(up["ok"])
        self.assertEqual(fake.presets["DC"]["framePadding"], 8)
        self.assertIn({"id": "depth", "value": "16 bit RGB"}, fake.presets["DC"]["exportParams"]["params"])
        dup = loki_ops.manage_preset(client, "create", {"name": "DC", "dry_run": False})
        self.assertFalse(dup["ok"])
        loki_ops.manage_preset(client, "clone", {"name": "DC2", "source_name": "DC", "dry_run": False})
        self.assertIn("DC2", fake.presets)

        fake.watchfolders.append({"id": "W", "sourceFolder": "D:\\in", "presetId": "DC2"})
        with self.assertRaisesRegex(LokiProtocolError, "still used by watchfolders"):
            loki_ops.manage_preset(client, "delete", {"name": "DC2", "dry_run": False})
        loki_ops.manage_preset(client, "delete", {"name": "DC2", "dry_run": False, "force": True})
        self.assertNotIn("DC2", fake.presets)


class TestWatchfolders(unittest.TestCase):
    def test_validation_and_lifecycle(self):
        client, fake = _client()
        fake.presets["P"] = {"framePadding": 7}
        bad = loki_ops.manage_watchfolder(client, "create", {
            "id": "W", "source_folder": "D:\\in", "output_folder": "D:\\in\\out", "preset_id": "P", "recursive": True,
        })
        self.assertIn("inside a recursive sourceFolder", " ".join(bad["errors"]))
        missing = loki_ops.manage_watchfolder(client, "create", {"id": "W", "source_folder": "D:\\in", "output_folder": "D:\\out", "preset_id": "NOPE"})
        self.assertIn("preset 'NOPE' does not exist", " ".join(missing["errors"]))
        ok = loki_ops.manage_watchfolder(client, "create", {
            "id": "W", "source_folder": "D:\\in", "output_folder": "D:\\out", "preset_id": "P", "dry_run": False,
        })
        self.assertTrue(ok["ok"])
        self.assertFalse(ok["watchfolder"]["enabled"])
        loki_ops.manage_watchfolder(client, "update", {"id": "W", "job_priority": 70, "dry_run": False})
        self.assertEqual(fake.watchfolders[0]["jobPriority"], 70)
        self.assertEqual(fake.watchfolders[0]["outputFolder"], "D:\\out")
        loki_ops.manage_watchfolder(client, "enable", {"id": "W", "dry_run": False})
        self.assertTrue(fake.watchfolders[0]["enabled"])
        dup = loki_ops.manage_watchfolder(client, "create", {"id": "W2", "source_folder": "d:\\IN\\", "output_folder": "D:\\o2", "preset_id": "P"})
        self.assertIn("already watches", " ".join(dup["errors"]))
        loki_ops.manage_watchfolder(client, "delete", {"id": "W", "dry_run": False})
        self.assertEqual(fake.watchfolders, [])


class TestAudit(unittest.TestCase):
    def test_audit_finds_damage_and_builds_recovery(self):
        client, _ = _client()
        target = TargetSpec(name="local", transport="local")
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp, "src"), Path(tmp, "out")
            src.mkdir()
            out.mkdir()
            for f in range(86400, 86430):
                _write_synthetic_dpx(src / f"A001_{f:08d}.dpx", frame_num=f, bit_depth=10, width=640, height=360)
                if f in (86405, 86406, 86407):
                    continue
                _write_synthetic_dpx(out / f"A001_{f:08d}.dpx", frame_num=f, bit_depth=10, width=640, height=360)
            (out / "A001_00086410.dpx").write_bytes(b"")
            data = (out / "A001_00086415.dpx").read_bytes()
            (out / "A001_00086415.dpx").write_bytes(data[: len(data) - 10])
            (out / "(0)A001_00086420.dpx").write_bytes(data)
            _write_synthetic_dpx(out / "A001_00086421.dpx", frame_num=86421, bit_depth=10, width=320, height=180)

            res = loki_ops.audit_pair(client, target, source=str(src / "A001_[00086400-00086429].dpx"),
                                      output=str(out / "A001_.dpx"), expected_bit_depth=10)
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["missing"], [(86405, 86407)])
            self.assertEqual(set(res["broken"]), {"86410", "86415"})
            self.assertEqual(res["collision_files"], ["(0)A001_00086420.dpx"])
            self.assertIn("86421", res["header_mismatch"])
            self.assertEqual(res["redo_ranges"], [(86405, 86407), (86410, 86410), (86415, 86415)])

            rec = loki_ops.recovery_jobs(client, source=str(src / "A001_[00086400-00086429].dpx"),
                                         output_folder=res["output_folder"], output_prefix="A001_",
                                         redo_ranges=res["redo_ranges"], preset_id="DC")
            first = rec["jobs"][0]
            self.assertEqual((first["in_position"], first["out_position"]), ("01:00:00:05", "01:00:00:07"))
            self.assertIn("_loki_recovery", first["output"])
            self.assertTrue(first["output"].endswith("A001_.dpx"))

            clean = Path(tmp, "clean")
            clean.mkdir()
            for f in range(86400, 86430):
                _write_synthetic_dpx(clean / f"A001_{f:08d}.dpx", frame_num=f, bit_depth=10, width=640, height=360)
            ok = loki_ops.audit_pair(client, target, source=str(src / "A001_[00086400-00086429].dpx"), output=str(clean))
            self.assertEqual(ok["status"], "PASS")

    def test_audit_folder_output_matches_loki_naming_without_dot(self):
        # Source "reel.0086400.dpx", output folder only: Loki writes "reel0086400.dpx".
        client, _ = _client()
        target = TargetSpec(name="local", transport="local")
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp, "src"), Path(tmp, "out")
            src.mkdir()
            out.mkdir()
            for f in range(86400, 86410):
                _write_synthetic_dpx(src / f"reel.{f:07d}.dpx", frame_num=f, bit_depth=10, width=320, height=180)
                if f != 86404:
                    _write_synthetic_dpx(out / f"reel{f:07d}.dpx", frame_num=f, bit_depth=10, width=320, height=180)
            res = loki_ops.audit_pair(client, target, source=str(src / "reel.[0086400-0086409].dpx"), output=str(out))
            self.assertEqual(res["output_prefix"], "reel")
            self.assertEqual(res["present_frames"], 9)
            self.assertEqual(res["redo_ranges"], [(86404, 86404)])
            self.assertEqual(res["stray_files"], [])

    def test_promote_recovery_moves_aside_and_reaudits(self):
        client, _ = _client()
        target = TargetSpec(name="local", transport="local")
        with tempfile.TemporaryDirectory() as tmp:
            src, out, rec = Path(tmp, "src"), Path(tmp, "out"), Path(tmp, "rec")
            for d in (src, out, rec):
                d.mkdir()
            for f in range(100, 110):
                _write_synthetic_dpx(src / f"S_{f:04d}.dpx", frame_num=f, bit_depth=10, width=64, height=32)
                if f != 103:
                    _write_synthetic_dpx(out / f"S_{f:04d}.dpx", frame_num=f, bit_depth=10, width=64, height=32)
            (out / "S_0105.dpx").write_bytes(b"")
            (out / "(0)S_0101.dpx").write_bytes(b"dup")
            for f in (103, 105):
                _write_synthetic_dpx(rec / f"S_{f:04d}.dpx", frame_num=f, bit_depth=10, width=64, height=32)
            _write_synthetic_dpx(rec / "S_0106.dpx", frame_num=106, bit_depth=10, width=64, height=32)  # not needed
            source = str(src / "S_[0100-0109].dpx")

            preview = loki_ops.promote_recovery(client, target, source=source, output=str(out), recovery_folder=str(rec))
            self.assertTrue(preview["dry_run"])
            self.assertEqual(preview["result"]["would_add"], ["S_0103.dpx"])
            self.assertEqual(preview["result"]["would_replace"], ["S_0105.dpx"])
            self.assertTrue((out / "(0)S_0101.dpx").exists())

            done = loki_ops.promote_recovery(client, target, source=source, output=str(out), recovery_folder=str(rec), dry_run=False)
            self.assertTrue(done["ok"], done)
            self.assertEqual(done["audit_after"]["status"], "PASS")
            self.assertTrue((rec / "replaced" / "S_0105.dpx").exists())
            self.assertTrue((rec / "replaced" / "(0)S_0101.dpx").exists())
            self.assertTrue((rec / "S_0106.dpx").exists())


if __name__ == "__main__":
    unittest.main()

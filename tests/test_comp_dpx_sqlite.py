"""Tests for Phoenix .comp/.spec authoring, read-only SQLite inspection, and DPX verification."""

from __future__ import annotations

import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from phoenix_loki_mcp.comp import (
    build_format_spec,
    build_note_file,
    inject_effect_into_comp,
    inspect_phoenix_project_local,
    parse_comp_summary,
    parse_param_layout_configs,
    update_effect_params_in_text,
)
from phoenix_loki_mcp.dpx import expected_timecode_for_frame, verify_dpx_folder_local

SAMPLE_COMP = """Content
{
 rootPackages 1 "491efb7c-75dc-4b64-8e6c-c523aae9504f" ;
 count 2 ;
 Source
 {
  RGBADescriptor
  {
   filePath "D:\\LAB_TESTS\\clips\\tinterillo.mov" ;
  }
 }
 Composition
 {
  version 1 ;
  effectGraphs 0 ;
  compositionName "plain" ;
  compositionAUID "491efb7c-75dc-4b64-8e6c-c523aae9504f" ;
  frameRate 24/1 ;
  TimelineSlot
  {
   slotID 0 ;
   slotChannel 1 ;
   editRate 24/1 ;
   Sequence
   {
    sequenceType 1 ;
    EffectClip
    {
     clipType 1 ;
     clipLength 96 ;
     graph "9c839e38-120d-48f5-8edf-815e747e5186" 0 ;
    }
   }
  }
 }
}
"""


def _write_synthetic_dpx(
    path: Path,
    *,
    frame_num: int,
    bit_depth: int = 16,
    transfer: int = 3,
    colorimetric: int = 3,
    fps: float = 24.0,
    width: int = 2048,
    height: int = 1556,
    private_frame: int | None = None,
    override_tc_bytes: bytes | None = None,
    declared_size: int | None = None,
) -> None:
    buf = bytearray(2068 + 64)
    buf[0:4] = b"SDPX"
    struct.pack_into(">I", buf, 16, declared_size if declared_size is not None else len(buf))
    struct.pack_into(">I", buf, 772, width)
    struct.pack_into(">I", buf, 776, height)
    buf[801] = transfer
    buf[802] = colorimetric
    buf[803] = bit_depth
    pframe = frame_num if private_frame is None else private_frame
    struct.pack_into("<I", buf, 2064, pframe)
    struct.pack_into(">f", buf, 1940, fps)
    if override_tc_bytes is not None:
        buf[1920:1924] = override_tc_bytes
    else:
        tc = expected_timecode_for_frame(pframe, fps)
        hh, mm, ss, ff = [int(part) for part in tc.split(":")]
        for idx, val in enumerate((hh, mm, ss, ff)):
            buf[1920 + idx] = ((val // 10) << 4) | (val % 10)
    path.write_bytes(bytes(buf))


class TestCompSqliteAndDpx(unittest.TestCase):
    def test_format_spec_generation(self):
        spec = build_format_spec(
            width=2048,
            height=1556,
            fps=24,
            bit_depth=10,
            output_clip=True,
            extra_outputs=[{"width": 1920, "height": 1080, "convert_mode": "crop"}],
            extra_source_scales=[{"scale": 2, "bit_depth": 10, "convert_filter": "gaussian"}],
        )
        self.assertIn("colourScaling=filmlog", spec)
        self.assertIn("outputClip=true", spec)
        self.assertIn("width=2048", spec)
        self.assertIn("width=1920", spec)
        self.assertIn("scale=2", spec)

    def test_comp_multi_effect_chain_update_and_note(self):
        # 1. Inject first effect
        step1, meta1 = inject_effect_into_comp(
            SAMPLE_COMP,
            effect_type="DvoFrameLock",
            gui_name="DVO Frame Lock",
            new_composition_name="restored",
            params={
                "fSafety": 0.25,
                "bMuteOnUnsafeOffsetX": True,
                "eLockFocus": "Target Hint",
            },
            roi=[0.05, 0.05, 0.05, 0.05],
        )
        self.assertEqual(meta1["mode"], "created")
        self.assertNotIn("491efb7c-75dc-4b64-8e6c-c523aae9504f", step1)

        # 2. Chain second effect onto the SAME clip
        step2, meta2 = inject_effect_into_comp(
            step1,
            effect_type="DvoDust2",
            gui_name="DVO Dry Clean",
            effect_version="3 0",
            params={"fThreshold": 0.4},
            regenerate_auid=False,
        )
        self.assertEqual(meta2["mode"], "chained")

        # 3. Edit parameter in-place & insert new parameter
        step3, upd_meta = update_effect_params_in_text(
            step2,
            effect_type="DvoFrameLock",
            params={"fSafety": 0.75, "bSourceNegative": True},
        )
        self.assertIn("fSafety", upd_meta["updated_params"])
        self.assertIn("bSourceNegative", upd_meta["inserted_params"])

        summary = parse_comp_summary(step3)
        self.assertEqual(summary["name"], "restored")
        self.assertEqual([fx["type_id"] for fx in summary["effects"]], ["DvoFrameLock", "DvoDust2"])
        fl_params = {p["key"]: p["current_value"] for p in summary["effects"][0]["params"]}
        self.assertIn("7.500000e-01", fl_params["fSafety"])
        self.assertIn("1", fl_params["bSourceNegative"])

        # 4. Author standalone .note file and verify round-trip parse
        note_text = build_note_file(
            name="ARCHIVAL_RESTORE",
            effects=[
                {"effect_type": "DvoFrameLock", "gui_name": "DVO Frame Lock", "params": {"fSafety": 0.5}},
                {"effect_type": "DvoDust2", "gui_name": "DVO Dry Clean", "effect_version": "3 0"},
            ],
        )
        note_summary = parse_comp_summary(note_text)
        self.assertEqual(note_summary["kind"], "note")
        self.assertEqual(note_summary["name"], "ARCHIVAL_RESTORE")
        self.assertEqual(len(note_summary["effects"]), 2)

    def test_parse_param_layout_configs(self):
        sample = """paramConfigurations
{
    DvoFrameLock
    [
        newPage "Main"
        param "fSafety"
        param "eLockFocus"
        actionButton "Reset" "Effect.Reset"
    ]
    LayerComposite
    [
        newPage "layer composite"
        param "mode"
    ]
}
"""
        parsed = parse_param_layout_configs(sample, effect_filter="DvoFrame")
        self.assertEqual(parsed["effect_count"], 1)
        self.assertIn("DvoFrameLock", parsed["effects"])
        self.assertEqual(parsed["effects"]["DvoFrameLock"]["params"], ["fSafety", "eLockFocus"])

    def test_sqlite_project_inspection(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "MY_REEL_R01"
            proj.mkdir()
            (proj / "Project.sqldb").write_bytes(b"")
            (proj / "project.lock").write_text("Process ID: 4321\n", encoding="utf-8")
            (proj / "project.lock.owner").write_text("GRADE-WS5\\admin\n", encoding="utf-8")

            c = sqlite3.connect(proj / "Composition.sqldb")
            c.execute("CREATE TABLE CompositionDB (key TEXT, value BLOB)")
            c.execute(
                "INSERT INTO CompositionDB VALUES (?, ?)",
                (
                    r"contentFolder\R01.Composition",
                    b'compositionName "R01_MAIN" ; frameRate 24/1 ; markIn 86400 ; markOut 86496 ;',
                ),
            )
            c.commit()
            c.close()

            s = sqlite3.connect(proj / "Source.sqldb")
            s.execute("CREATE TABLE SourceDB (key TEXT, value BLOB)")
            s.execute(
                "INSERT INTO SourceDB VALUES (?, ?)",
                (
                    r"contentFolder\Source\clip1.Source",
                    rb'filePath "N:\Projects\Test\scan0001.dpx" ;',
                ),
            )
            s.commit()
            s.close()

            info = inspect_phoenix_project_local(proj)
            self.assertTrue(info["ok"])
            self.assertEqual(info["composition_count"], 1)
            self.assertEqual(info["compositions"][0]["name"], "R01_MAIN")
            self.assertEqual(info["compositions"][0]["expected_frames"], 96)
            self.assertEqual(info["compositions"][0]["record_in"], 86400)
            self.assertEqual(info["compositions"][0]["record_out"], 86495)
            self.assertEqual(info["source_paths"], [r"N:\Projects\Test\scan0001.dpx"])
            self.assertTrue(info["locked"])
            self.assertEqual(info["locks"][0]["owner"], r"GRADE-WS5\admin")
            self.assertEqual(info["locks"][0]["owner_pid"], 4321)

    def test_dpx_verification_with_name_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "LOKI_OUT"
            folder.mkdir()
            for fnum in range(0, 4):
                _write_synthetic_dpx(folder / f"SYN_{fnum:07d}.dpx", frame_num=fnum, bit_depth=16)
            bare = verify_dpx_folder_local(folder, expected_bit_depth=16, expected_padding=7)
            self.assertFalse(bare["ok"])
            res = verify_dpx_folder_local(
                folder, expected_bit_depth=16, expected_padding=7, expected_first_frame=0,
                expected_count=4, name_prefix="SYN_",
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["first_frame"], res["last_frame"]), (0, 3))

    def test_dpx_verification_pass_and_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "R01"
            folder.mkdir()
            for fnum in range(86400, 86405):
                _write_synthetic_dpx(folder / f"{fnum:07d}.dpx", frame_num=fnum, bit_depth=16)

            ok_res = verify_dpx_folder_local(
                folder,
                expected_bit_depth=16,
                expected_padding=7,
                expected_first_frame=86400,
                expected_count=5,
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["status"], "PASS")
            self.assertEqual(ok_res["first_timecode"], "01:00:00:00")
            self.assertEqual(ok_res["last_timecode"], "01:00:00:04")

            # Add a Loki collision-prefixed file and check separate detection
            _write_synthetic_dpx(folder / "(0)0086400.dpx", frame_num=86400, bit_depth=16)
            strict_res = verify_dpx_folder_local(folder, expected_bit_depth=16, expected_padding=7)
            self.assertFalse(strict_res["ok"])
            self.assertEqual(strict_res["collision_files_detected"], 1)

            ignored_res = verify_dpx_folder_local(
                folder,
                expected_bit_depth=16,
                expected_padding=7,
                expected_first_frame=86400,
                expected_count=5,
                ignore_collision_prefixed=True,
            )
            self.assertTrue(ignored_res["ok"])
            self.assertEqual(ignored_res["collision_files_detected"], 1)

            # Introduce a gap
            (folder / "0086402.dpx").unlink()
            gap_res = verify_dpx_folder_local(
                folder, expected_bit_depth=16, expected_padding=7, ignore_collision_prefixed=True
            )
            self.assertFalse(gap_res["ok"])
            self.assertTrue(any("gap" in e.lower() for e in gap_res["errors"]))


if __name__ == "__main__":
    unittest.main()

"""Paint mattes: reading and writing against a synthetic project in the form Phoenix saves."""

from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from phoenix_loki_mcp import paint
from phoenix_loki_mcp.config import TargetRegistry
from phoenix_loki_mcp.library import Phoenix
from phoenix_loki_mcp.tools import ToolDispatcher
from phoenix_loki_mcp.transport import _get_win_py_source

BS = chr(92)
COMP = "11111111-1111-4111-8111-111111111111"
GRAPH_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
GRAPH_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def crlf(lines: list[str]) -> bytes:
    return "".join(line + "\r\n" for line in lines).encode() + b"\x00"


def composition() -> bytes:
    def clip(length: int, offset: int, graph: str, flags: str) -> list[str]:
        lines = ["   EffectClip 1.0 -1", "   {", "    clipType 1 ;", f"    clipLength {length} ;", "    version 1 ;"]
        if offset:
            lines.append(f"    clipOffset {offset} ;")
        return lines + [f'    graph "{graph}" {flags} ;', "   }"]

    return crlf(["Composition 1.0 -1", "{", " version 1 ;", f' effectGraphs 2 "{GRAPH_A}" "{GRAPH_B}" ;', ' compositionName "REEL" ;',
                 f' compositionAUID "{COMP}" ;', " frameRate 24/1 ;", " TimelineSlot 1.0 -1", " {", "  slotID 0 ;", "  slotChannel 1 ;",
                 "  Sequence 1.0 -1", "  {", "   sequenceType 1 ;", "   Filler 1.0 -1", "   {", "    fillerType 1 ;", "    fillerLength 1000 ;", "   }",
                 *clip(10, 0, GRAPH_A, "1 1 0 0 0 0 0 0 2 0"), *clip(20, 10, GRAPH_B, "1 1 0 0 0 0 0 0 2 0"),
                 *clip(5, 30, "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "0"), "  }", " }", "}"])


def graph(graph_id: str, layers: int = 1) -> bytes:
    lines = ["EffectNode 1.0 -1", "{", ' template "clip" ;', " {", f'  graphID "{graph_id}" ;', '  child "layerList" ;', "  {",
             f"   childIDCounter {layers + 2} ;", '   path "-1.FxLayers" ;', '   child "layer" ;', "   {", "    version 2 ;", '    name "CC Layer" ;',
             "    iscclayer 1 ;", "    childID 1 ;", "   }"]
    for n in range(2, layers + 2):
        lines += ['   child "layer" ;', "   {", "    version 2 ;", f'    name "DVO Layer {n}" ;', "    iscclayer 0 ;", f"    childID {n} ;",
                  f'    path "-1.FxLayers.Layer-{n}" ;',
                  '    child "atomic" ;', "    {", '     default "PaintAlphaLayerPaintMatte" ;', '     type "PaintAlpha" 1 0 ;', '     name "Matte Paint" ;',
                  f'     path "-1.FxLayers.Layer-{n}.-1.-5.PaintAlpha" ;', "    }",
                  '    child "atomic" ;', "    {", '     default "BlendLayerPaintMatte" ;', '     type "Blend" 1 0 ;', '     name "Matte Paint combine" ;',
                  f'     path "-1.FxLayers.Layer-{n}.-1.-5.Blend" ;', "    }", "   }"]
    return crlf(lines + ["  }", " }", "}"])


def make_project(folder: Path, layers_b: int = 1) -> Path:
    folder.mkdir(parents=True)
    for name, table in (("Composition", "CompositionDB"), ("Effect", "EffectDB"), ("AuxParam", "AuxParamDB")):
        db = sqlite3.connect(folder / f"{name}.sqldb")
        db.execute(f"create table {table} (key text primary key, value blob)")
        if name == "Composition":
            db.execute("insert into CompositionDB values (?, ?)", (f"contentFolder{BS}Composition{BS}{COMP}.Composition", composition()))
        if name == "Effect":
            db.execute("insert into EffectDB values (?, ?)", (f"contentFolder{BS}EffectNode{BS}{GRAPH_A}.EffectNode", graph(GRAPH_A)))
            db.execute("insert into EffectDB values (?, ?)", (f"contentFolder{BS}EffectNode{BS}{GRAPH_B}.EffectNode", graph(GRAPH_B, layers_b)))
        db.commit()
        db.close()
    return folder


def rows(folder: Path, name: str, table: str) -> dict[str, bytes]:
    db = sqlite3.connect(folder / f"{name}.sqldb")
    try:
        return {k: bytes(v) for k, v in db.execute(f"select key, value from {table}")}
    finally:
        db.close()


def digest(folder: Path) -> dict[str, str]:
    return {n: hashlib.sha256((folder / n).read_bytes()).hexdigest() for n in ("Effect.sqldb", "AuxParam.sqldb")}


class PaintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = make_project(self.root / "PROJECT")
        self.base = {"project_path": str(self.project), "backup_dir": str(self.root / "backups")}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, **options):
        return paint.paint_write({**self.base, **options})

    def read(self, **options):
        return paint.paint_read({**self.base, **options})

    def test_empty_project_reads_as_unpainted(self) -> None:
        result = self.read(include_unpainted=True)
        self.assertEqual(result["totals"], {"clips": 3, "painted_clips": 0, "frames": 0, "strokes": 0, "rectangles": 0})
        self.assertEqual([c["record_in"] for c in result["clips"]], [1000, 1010])

    def test_write_then_read_back(self) -> None:
        strokes = [{"frame": 1003, "points": [[0.25, 0.5], [0.75, 0.5]], "brush_size": 60},
                   {"frame": 1003, "points": [[0.1, 0.1]], "brush_size": 60},
                   {"frame": 1015, "points": [[1024, 778], [2048, 0]], "brush_size": 101, "softness": 0.25}]
        with self.assertRaises(paint.PaintError):
            self.write(strokes=strokes)
        first = self.write(strokes=strokes[:2])
        self.assertTrue(first["changed"])
        self.assertEqual((first["frames_added"], first["strokes_added"], first["readback"]), (1, 2, "exact"))
        second = self.write(strokes=strokes[2:], width=2048, height=1556)
        self.assertEqual(second["clips"][0]["record_in"], 1010)

        result = self.read(include_points=True)
        self.assertEqual(result["totals"]["frames"], 2)
        self.assertEqual(result["totals"]["strokes"], 3)
        frame = result["clips"][0]["layers"][0]["frames"][0]
        self.assertEqual((frame["record_frame"], frame["brush_size"], frame["softness"], frame["kind"]), (1003, 60.0, None, "PaintAlphaEffect"))
        self.assertEqual(frame["stroke_points"][0], [[0.25, 0.5], [0.75, 0.5]])
        self.assertEqual(len(frame["stroke_points"][1]), 2)
        pixels = self.read(include_points=True, width=2048, height=1556, record_in=1010)
        frame = pixels["clips"][0]["layers"][0]["frames"][0]
        self.assertEqual((frame["record_frame"], frame["softness"]), (1015, 0.25))
        self.assertEqual(frame["stroke_points"], [[[1024.0, 778.0], [2048.0, 0.0]]])

        aux = rows(self.project, "AuxParam", "AuxParamDB")
        store = aux[paint._PT_STORE_KEY]
        self.assertTrue(store.startswith(b"auxParamStore\r\n{\r\n auxParam\r\n") and store.endswith(b"}\r\n\x00"))
        ids = [m.decode() for m in __import__("re").findall(rb'id "([0-9a-f-]+)"', store)]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(store.count(f'owner "{GRAPH_A}"'.encode()), 1)
        self.assertEqual(store.count(f'owner "{GRAPH_B}"'.encode()), 1)
        row = next(v for k, v in aux.items() if k.endswith(".param") and b"activeRange 15 15" in v)
        self.assertIn(b'child "softness" "softness" "Float" ;', row)
        self.assertIn(b'currentValue "float" 1.010000e+02 FloatByteData 42ca0000 ;', row)
        self.assertTrue(row.endswith(b" numStrokes -1 ;\r\n}\r\n\x00"))
        painted = rows(self.project, "Effect", "EffectDB")[f"contentFolder{BS}EffectNode{BS}{GRAPH_B}.EffectNode"]
        self.assertIn(b'      typeID "PaintAlpha" ;\r\n', painted)
        self.assertIn(b"          activeRange 15 15 ;\r\n", painted)
        self.assertIn(b'     default "BlendLayerPaintMatte" ;', painted)
        self.assertNotIn(b'name "Matte Paint" ;', painted)

    def test_sets_stay_in_frame_order_and_modes(self) -> None:
        self.write(strokes=[{"frame": 1008, "points": [[0.5, 0.5]], "brush_size": 40}, {"frame": 1002, "points": [[0.5, 0.5]], "brush_size": 40}])
        self.write(strokes=[{"frame": 1005, "points": [[0.5, 0.5]], "brush_size": 40}])
        block = paint._pt_paint_blocks(rows(self.project, "Effect", "EffectDB")[f"contentFolder{BS}EffectNode{BS}{GRAPH_A}.EffectNode"])[0]
        self.assertEqual([s["first"] for s in block["sets"]], [2, 5, 8])
        self.assertEqual(sorted(s["child"] for s in block["sets"]), [0, 1, 2])
        self.assertEqual(block["counter"], 3)
        with self.assertRaisesRegex(paint.PaintError, "already has paint"):
            self.write(strokes=[{"frame": 1005, "points": [[0.2, 0.2]], "brush_size": 40}])
        replaced = self.write(strokes=[{"frame": 1005, "points": [[0.2, 0.2]], "brush_size": 90}], mode="replace")
        self.assertEqual((replaced["paint_sets_removed"], replaced["frames_added"]), (3, 1))
        self.assertEqual(self.read()["totals"]["frames"], 1)
        cleared = self.write(mode="clear", record_in=1000, record_out=1009)
        self.assertEqual(cleared["paint_sets_removed"], 1)
        self.assertEqual(self.read()["totals"]["frames"], 0)
        emptied = rows(self.project, "Effect", "EffectDB")[f"contentFolder{BS}EffectNode{BS}{GRAPH_A}.EffectNode"]
        self.assertEqual(emptied, graph(GRAPH_A))

    def test_refusals_change_nothing(self) -> None:
        before = digest(self.project)
        stroke = {"frame": 1003, "points": [[0.5, 0.5], [0.6, 0.6]], "brush_size": 50}
        cases = [
            ({"strokes": [{**stroke, "frame": 999}]}, "not inside any clip"),
            ({"strokes": [{**stroke, "frame": 1031}]}, "no effect layer"),
            ({"strokes": [{**stroke, "points": [[3000, 20]]}]}, "outside the picture"),
            ({"strokes": [stroke, {**stroke, "brush_size": 70}]}, "different brush settings"),
            ({"strokes": [{**stroke, "brush_size": 0}]}, "brush_size"),
            ({"strokes": []}, "No strokes"),
            ({"strokes": [stroke], "composition": "OTHER"}, "not found"),
            ({"strokes": [stroke], "mode": "merge"}, "mode must be"),
        ]
        for options, message in cases:
            with self.assertRaisesRegex(paint.PaintError, message):
                self.write(**options)
        with self.assertRaisesRegex(paint.PaintError, "Phoenix is running"):
            paint.paint_write({**self.base, "strokes": [stroke]}, ["phoenix_finish.exe"])
        lock = self.project / "abc.lock"
        lock.write_text("")
        Path(str(lock) + ".owner").write_text("SOMEWHERE-ELSE")
        with self.assertRaisesRegex(paint.PaintError, "locked by another machine"):
            self.write(strokes=[stroke])
        plan = self.write(strokes=[stroke], dry_run=True)
        self.assertEqual((plan["dry_run"], plan["frames_added"], plan["locked_by"]), (True, 1, ["SOMEWHERE-ELSE"]))
        self.assertEqual(digest(self.project), before)
        self.assertFalse((self.root / "backups").exists())

    def test_layer_must_be_named_when_a_clip_has_several(self) -> None:
        project = make_project(self.root / "TWO", layers_b=2)
        base = {"project_path": str(project), "backup_dir": str(self.root / "b2")}
        stroke = {"frame": 1012, "points": [[0.5, 0.5]], "brush_size": 50}
        with self.assertRaisesRegex(paint.PaintError, "several effect layers"):
            paint.paint_write({**base, "strokes": [stroke]})
        paint.paint_write({**base, "strokes": [stroke], "layer": "DVO Layer 3"})
        layers = paint.paint_read({**base, "include_unpainted": True})["clips"][1]["layers"]
        self.assertEqual([(layer["layer"], layer["painted_frames"]) for layer in layers], [("DVO Layer 2", 0), ("DVO Layer 3", 1)])

    def test_restore_undoes_one_write(self) -> None:
        original = rows(self.project, "Effect", "EffectDB")
        first = self.write(strokes=[{"frame": 1003, "points": [[0.5, 0.5]], "brush_size": 50}])
        middle = rows(self.project, "Effect", "EffectDB")
        second = self.write(strokes=[{"frame": 1004, "points": [[0.4, 0.4]], "brush_size": 50}])
        self.assertTrue((Path(second["backup"]) / "receipt.json").is_file())
        with self.assertRaisesRegex(paint.PaintError, "changed since"):
            paint.paint_restore({"backup": first["backup"]})
        self.assertEqual(paint.paint_restore({"backup": second["backup"], "dry_run": True})["paint_rows_to_remove"], 1)
        undone = paint.paint_restore({"backup": second["backup"]})
        self.assertEqual((undone["restored"], undone["paint_rows_removed"]), (True, 1))
        self.assertEqual(rows(self.project, "Effect", "EffectDB"), middle)
        self.assertFalse(paint.paint_restore({"backup": second["backup"]})["restored"])
        paint.paint_restore({"backup": first["backup"]})
        self.assertEqual(rows(self.project, "Effect", "EffectDB"), original)
        aux = rows(self.project, "AuxParam", "AuxParamDB")
        self.assertEqual(list(aux), [paint._PT_STORE_KEY])
        self.assertEqual(aux[paint._PT_STORE_KEY], paint._PT_EMPTY_STORE)

    def test_soft_rectangles_are_written_and_read(self) -> None:
        report = self.write(width=2000, height=1000,
                            rectangles=[{"frame": 1003, "left": 500, "top": 250, "right": 1000, "bottom": 500},
                                        {"frame": 1003, "left": 1500, "top": 600, "right": 1400, "bottom": 900},
                                        {"frame": 1005, "left": 0, "top": 0, "right": 200, "bottom": 100}],
                            strokes=[{"frame": 1005, "points": [[1000, 500], [1200, 500]], "brush_size": 40}])
        self.assertEqual((report["frames_added"], report["strokes_added"], report["rectangles_added"]), (2, 1, 3))
        frames = self.read(include_points=True, width=2000, height=1000)["clips"][0]["layers"][0]["frames"]
        self.assertEqual([(f["record_frame"], f["strokes"], f["rectangles"], f["brush_size"]) for f in frames],
                         [(1003, 0, 2, None), (1005, 1, 1, 40.0)])
        self.assertEqual(frames[0]["rectangle_boxes"], [
            {"name": "softRect0", "left": 500.0, "top": 250.0, "right": 1000.0, "bottom": 500.0},
            {"name": "softRect1", "left": 1400.0, "top": 600.0, "right": 1500.0, "bottom": 900.0}])
        self.assertEqual(frames[1]["rectangle_boxes"], [{"name": "softRect0", "left": 0.0, "top": 0.0, "right": 200.0, "bottom": 100.0}])
        self.assertEqual(self.read()["totals"], {"clips": 3, "painted_clips": 1, "frames": 2, "strokes": 1, "rectangles": 3})

        aux = rows(self.project, "AuxParam", "AuxParamDB")
        only = next(v for k, v in aux.items() if k.endswith(".param") and b"strokesSet" not in v)
        both = next(v for k, v in aux.items() if k.endswith(".param") and b"strokesSet" in v)
        # Rectangles alone sit in the first paint layer of the row; next to strokes they take the second.
        self.assertIn(b' child "paintLayer0" "paintLayer" "PaintAlphaEffect" ;\r\n {\r\n  child "paintMatte" "paintMatte" "PaintMatte" ;\r\n'
                      b'  {\r\n   child "softRect0" "softRect" "SoftRect" ;\r\n   {\r\n    child "rect" "rect" "rect" ;\r\n    {\r\n'
                      b'     child "x0" "x0" "Float" ;\r\n     {\r\n      currentValue "float" 2.500000e-01 FloatByteData 3e800000 ;\r\n', only)
        self.assertIn(b'    child "dabSize" "dabSize" "Float" ;\r\n    {\r\n     currentValue "float" 5.000000e+00 FloatByteData 40a00000 ;\r\n'
                      b'    }\r\n   }\r\n   childIdCounter 2 ;\r\n  }\r\n }\r\n childIdCounter 1 ;\r\n numStrokes -1 ;\r\n}\r\n\x00', only)
        self.assertIn(b' child "paintLayer1" "paintLayer" "PaintAlphaEffect" ;\r\n {\r\n  child "paintMatte" "paintMatte" "PaintMatte" ;\r\n'
                      b'  {\r\n   child "softRect0" "softRect" "SoftRect" ;', both)
        self.assertTrue(both.endswith(b"   childIdCounter 1 ;\r\n  }\r\n }\r\n childIdCounter 2 ;\r\n numStrokes 1 ;\r\n}\r\n\x00"))

        for bad in ({"frame": 1003, "left": 0.1, "top": 0.1, "right": 0.1, "bottom": 0.4}, {"frame": 1003, "left": 0.1, "top": 0.1, "right": 0.2},
                    {"frame": 99, "left": 0.1, "top": 0.1, "right": 0.2, "bottom": 0.2}):
            with self.assertRaises(paint.PaintError):
                self.write(mode="replace", rectangles=[bad])

    def test_reaches_the_library_and_the_remote_worker(self) -> None:
        phoenix = Phoenix(ToolDispatcher(TargetRegistry(self.root / "no-targets.json")))
        written = phoenix.paint("write", project_path=str(self.project), backup_dir=str(self.root / "b3"),
                                strokes=[{"frame": 1001, "points": [[0.5, 0.5]], "brush_size": 50}])
        self.assertTrue(written["changed"])
        self.assertEqual(phoenix.paint("read", project_path=str(self.project))["totals"]["frames"], 1)
        refused = phoenix.paint("write", project_path=str(self.project), strokes=[{"frame": 1001, "points": [[0.5, 0.5]], "brush_size": 50}])
        self.assertFalse(refused["ok"])
        self.assertIn("already has paint", refused["error"])

        scope: dict = {"__name__": "__main__"}
        exec(compile(_get_win_py_source(), "worker", "exec"), scope)
        result = scope["dispatch_win_py"]("paint", {"action": "read", "project_path": str(self.project)})
        self.assertEqual(result["totals"]["frames"], 1)


if __name__ == "__main__":
    unittest.main()

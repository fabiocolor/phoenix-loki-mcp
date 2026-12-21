"""Phoenix paint mattes: read and write Matte Paint brush strokes and soft rectangles in a project's databases.

Phoenix keeps paint outside the composition. A clip's effect graph (`Effect.sqldb`) has one Matte Paint
block per effect layer; the block lists one paint set per painted frame, and each set points at a row in
`AuxParam.sqldb` that holds the brush size and the stroke points, and any soft rectangles. `auxParamStore`
in the same database is the register of those rows.

Reading opens the databases read-only. Writing changes `Effect.sqldb` and `AuxParam.sqldb` directly, so it
is done only while Phoenix is not running on the machine and no other machine holds the project's lock: both files are copied
to a backup first, every changed row is compared with what was read before it is replaced, both databases
change in one transaction, and the result is read back and compared with the plan.

This file is also sent to remote Windows hosts as part of the worker script, so it uses the standard
library only and keeps its own names prefixed with `paint_` or `_pt_`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

_PT_BS = chr(92)
_PT_STORE_KEY = "contentFolder" + _PT_BS + "AuxParams" + _PT_BS + "auxParamStore"
_PT_EMPTY_STORE = b"auxParamStore\r\n{\r\n}\r\n\x00"
_PT_STROKE = re.compile(rb'child "(\d+)" "" "Stroke"\s*;\s*\{\s*currentValue "custom" HexDataToken (\d+) ([0-9a-fA-F]+)\s*;')
_PT_RANGE = re.compile(rb"activeRange\s+(-?\d+)\s+(-?\d+)\s*;")
_PT_SIZE = re.compile(rb'child "size" "size" "Float"\s*;\s*\{\s*currentValue "float" ([0-9.eE+-]+)')
_PT_SOFT = re.compile(rb'child "softness" "softness" "Float"\s*;\s*\{\s*currentValue "float" ([0-9.eE+-]+)')
_PT_KIND = re.compile(rb'child "paintLayer\d+" "paintLayer" "(\w+)"')
_PT_ATOMIC = re.compile(
    rb'(?P<ind>[ \t]*)child "atomic" ;\r\n(?P=ind)\{\r\n(?P=ind) default "PaintAlphaLayerPaintMatte" ;\r\n'
    rb'(?P=ind) type "PaintAlpha" (?P<ver>\d+ \d+) ;\r\n'
)
_PT_SET = re.compile(
    rb'child "paintLayers(\d+)" "paintLayers" "PaintAlphaLayers"\s*;\s*\{\s*activeRange\s+(-?\d+)\s+(-?\d+)\s*;\s*'
    rb'childIdCounter\s+(\d+)\s*;\s*auxRefV3 "([0-9a-fA-F-]+)" (\d+) (\d+) (\d+)\s*;\s*numStrokes\s+(-?\d+)\s*;\s*\}'
)
_PT_COMPONENT = re.compile(rb"^[ \t]*(TimelineSlot|Filler|EffectClip)[ \t]+\d+(?:\.\d+)?[ \t]+-?\d+[ \t]*\r?$", re.M)
_PT_ANY_COMPONENT = re.compile(rb"^[ \t]*([A-Z]\w+)[ \t]+\d+\.\d+[ \t]+-?\d+[ \t]*\r?$", re.M)
_PT_KNOWN_COMPONENTS = {b"Composition", b"Timecode", b"TimelineSlot", b"Sequence", b"Filler", b"EffectClip"}
_PT_RECT = re.compile(rb'child "(softRect\d+)" "softRect" "SoftRect"\s*;\s*\{(.*?)\r?\n   \}', re.S)
_PT_KEY = re.compile(rb"([0-9.eE+-]+) FloatByteData [0-9a-f]+ ([0-9.eE+-]+) FloatByteData [0-9a-f]+ (\d+) (\d+) (\d+) (\d+)")
_PT_DAB_SIZE = 5.0  # the value Phoenix saves with every soft rectangle
_PT_PHOENIX_PROCESSES = {"phoenix_finish.exe", "nucoda.exe", "phoenixbackgroundtaskhost.exe"}


class PaintError(ValueError):
    """A paint read or write was refused; the message says why and nothing was changed."""


def _pt_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)


def _pt_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _pt_row(db: sqlite3.Connection, table: str, key: str) -> bytes | None:
    found = db.execute(f"select value from {table} where key=?", (key,)).fetchone()
    return bytes(found[0]) if found else None


def _pt_graph_key(graph: str) -> str:
    return "contentFolder" + _PT_BS + "EffectNode" + _PT_BS + graph + ".EffectNode"


def _pt_aux_key(aux_id: str) -> str:
    return "contentFolder" + _PT_BS + "AuxParams" + _PT_BS + aux_id + ".param"


def _pt_float(value: float) -> bytes:
    raw = int.from_bytes(struct.pack(">f", value), "big")
    return f'currentValue "float" {value:.6e} FloatByteData {raw:x}'.encode()


def _pt_project(project_path: str) -> Path:
    folder = Path(project_path)
    missing = [n for n in ("Composition.sqldb", "Effect.sqldb") if not (folder / n).is_file()]
    if missing:
        raise PaintError(f"Not a Phoenix project folder (missing {', '.join(missing)}): {folder}")
    return folder


# --- compositions and clips --------------------------------------------------


def _pt_compositions(folder: Path) -> list[dict[str, Any]]:
    with closing(_pt_ro(folder / "Composition.sqldb")) as db:
        rows = db.execute("select key, value from CompositionDB where key like '%.Composition'").fetchall()
    out = []
    for key, value in rows:
        value = bytes(value)
        name = re.search(rb'compositionName "([^"]*)"', value)
        auid = re.search(rb'compositionAUID "([0-9a-fA-F-]+)"', value)
        if name and auid:
            out.append({"key": key, "name": name.group(1).decode("utf-8", "replace"), "auid": auid.group(1).decode(), "text": value})
    return out


def _pt_pick_composition(folder: Path, composition: str | None) -> dict[str, Any]:
    comps = _pt_compositions(folder)
    if not comps:
        raise PaintError(f"No composition found in {folder}")
    if composition is None:
        if len(comps) == 1:
            return comps[0]
        raise PaintError("The project has several compositions; name one: " + ", ".join(sorted(c["name"] for c in comps)))
    found = [c for c in comps if composition in (c["name"], c["auid"])]
    if len(found) != 1:
        raise PaintError(f"Composition {composition!r} not found (or not unique). Available: " + ", ".join(sorted(c["name"] for c in comps)))
    return found[0]


def _pt_clips(text: bytes) -> list[dict[str, Any]]:
    """Clips of every timeline slot, in order, with the record frame each one starts at."""
    marks = list(_PT_COMPONENT.finditer(text))
    unknown = sorted({m.group(1).decode() for m in _PT_ANY_COMPONENT.finditer(text) if m.group(1) not in _PT_KNOWN_COMPONENTS})
    clips: list[dict[str, Any]] = []
    slot, position, index = -1, 0, 0
    for i, mark in enumerate(marks):
        body = text[mark.end():marks[i + 1].start() if i + 1 < len(marks) else len(text)]
        kind = mark.group(1)
        if kind == b"TimelineSlot":
            slot, position, index = slot + 1, 0, 0
            continue
        if kind == b"Filler":
            length = re.search(rb"fillerLength\s+(\d+)", body)
            position += int(length.group(1)) if length else 0
            continue
        length = re.search(rb"clipLength\s+(\d+)", body)
        if not length:
            continue
        offset = re.search(rb"clipOffset\s+(-?\d+)", body)
        graph = re.search(rb'graph "([0-9a-fA-F-]+)" ([^;]*);', body)
        clips.append({
            "slot": slot, "index": index, "record_in": position, "length": int(length.group(1)),
            "offset": int(offset.group(1)) if offset else 0,
            "graph": graph.group(1).decode() if graph else None,
            "has_effects": bool(graph) and graph.group(2).strip() != b"0",
            "unknown_components": unknown,
        })
        position += int(length.group(1))
        index += 1
    return clips


# --- effect graphs -----------------------------------------------------------


def _pt_layer_names(graph: bytes) -> dict[int, str]:
    names = {}
    for m in re.finditer(rb'child "layer" ;\s*\{(.*?)childID (\d+) ;', graph, re.S):
        name = re.search(rb'name "([^"]*)"', m.group(1))
        names[int(m.group(2))] = name.group(1).decode("utf-8", "replace") if name else ""
    return names


def _pt_paint_blocks(graph: bytes) -> list[dict[str, Any]]:
    """Every Matte Paint block in a clip's effect graph: one per effect layer."""
    names = _pt_layer_names(graph)
    blocks = []
    for m in _PT_ATOMIC.finditer(graph):
        ind = m.group("ind")
        close = graph.find(b"\r\n" + ind + b"}\r\n", m.end() - 2)
        if close < 0:
            continue
        end = close + len(ind) + 5
        body = graph[m.start():end]
        path = re.search(rb'\r\n' + re.escape(ind) + rb' path "([^"]*)" ;\r\n' + re.escape(ind) + rb'\}\r\n$', body)
        if not path:
            continue
        layer = re.search(rb"Layer-(\d+)", path.group(1))
        layer_id = int(layer.group(1)) if layer else None
        sets = [{"child": int(s.group(1)), "first": int(s.group(2)), "last": int(s.group(3)), "inner_counter": int(s.group(4)),
                 "aux_id": s.group(5).decode(), "hash_a": int(s.group(6)), "hash_b": int(s.group(7)), "flag": int(s.group(8)),
                 "num_strokes": int(s.group(9))} for s in _PT_SET.finditer(body)]
        counter = re.search(rb"\r\n" + re.escape(ind) + rb"     childIdCounter (\d+) ;\r\n" + re.escape(ind) + rb"    \}\r\n", body)
        effect_id = re.search(rb'uuid "([0-9a-fA-F-]+)"', body)
        blocks.append({
            "start": m.start(), "end": end, "indent": ind.decode(), "version": m.group("ver").decode(), "path": path.group(1).decode(),
            "layer_id": layer_id, "layer": names.get(layer_id, "") if layer_id is not None else "",
            "painted": b"Effect 1.0 -1" in body, "sets": sets,
            "counter": int(counter.group(1)) if counter else len(sets),
            "effect_id": effect_id.group(1).decode() if effect_id else None,
            "bytes": body,
        })
    return blocks


def _pt_build_block(block: dict[str, Any], sets: list[dict[str, Any]], counter: int, effect_id: str) -> bytes:
    """A Matte Paint block in the form Phoenix saves it: empty when there are no sets."""
    ind, lines = block["indent"], []
    lines += ['child "atomic" ;', "{", ' default "PaintAlphaLayerPaintMatte" ;', f' type "PaintAlpha" {block["version"]} ;']
    if not sets:
        lines += [' name "Matte Paint" ;']
    else:
        lines += [" Effect 1.0 -1", " {", "  version 1 0 ;", "  numInputs 2 ;", '  typeID "PaintAlpha" ;', f'  uuid "{effect_id}" ;',
                  "  attributes", "  {", '   guiName "Matte Paint" ;', '   rootParam "effectParameter" "PaintAlpha" ;', "   Param 1.0 -1", "   {",
                  '    child "frames" "frames" "PaintAlphaFrames" ;', "    {"]
        for s in sets:
            lines += [f'     child "paintLayers{s["child"]}" "paintLayers" "PaintAlphaLayers" ;', "     {",
                      f'      activeRange {s["first"]} {s["last"]} ;', f'      childIdCounter {s["inner_counter"]} ;',
                      f'      auxRefV3 "{s["aux_id"]}" {s["hash_a"]} {s["hash_b"]} {s["flag"]} ;', f'      numStrokes {s["num_strokes"]} ;', "     }"]
        lines += [f"     childIdCounter {counter} ;", "    }", "   }", "  }", " }"]
    lines += [f' path "{block["path"]}" ;', "}"]
    return b"".join((ind + line).encode() + b"\r\n" for line in lines)


# --- stroke rows ---------------------------------------------------------------


def _pt_decode_aux(value: bytes) -> dict[str, Any]:
    active = _PT_RANGE.search(value)
    size = _PT_SIZE.search(value)
    soft = _PT_SOFT.search(value)
    kind = _PT_KIND.search(value)
    strokes = []
    for m in _PT_STROKE.finditer(value):
        raw = bytes.fromhex(m.group(3).decode("ascii"))
        if len(raw) != int(m.group(2)) or len(raw) % 8:
            raise PaintError("A stored stroke has an unexpected length")
        floats = struct.unpack("<" + "f" * (len(raw) // 4), raw)
        strokes.append([(floats[i], floats[i + 1]) for i in range(0, len(floats), 2)])
    rects = []
    for m in _PT_RECT.finditer(value):
        coords = {}
        for axis in (b"x0", b"y0", b"x1", b"y1"):
            seg = re.search(rb'child "' + axis + rb'" "' + axis + rb'" "Float"\s*;\s*\{(.*?)\r?\n     \}', m.group(2), re.S)
            if not seg:
                continue
            keyed = re.search(rb'keyList (\d+) "float" (.*)', seg.group(1), re.S)
            if keyed:
                coords[axis.decode()] = {"keys": [[float(t), float(v)] for v, t, _, _, _, _ in _PT_KEY.findall(keyed.group(2))]}
            else:
                constant = re.search(rb'currentValue "float" ([0-9.eE+-]+)(?: FloatByteData ([0-9a-fA-F]+))?', seg.group(1))
                if constant:
                    exact = constant.group(2)
                    coords[axis.decode()] = {"value": struct.unpack(">f", int(exact, 16).to_bytes(4, "big"))[0] if exact
                                             else float(constant.group(1))}
        rects.append({"name": m.group(1).decode(), "coords": coords})
    return {"first": int(active.group(1)) if active else None, "last": int(active.group(2)) if active else None,
            "brush_size": float(size.group(1)) if size else None, "softness": float(soft.group(1)) if soft else None,
            "kind": kind.group(1).decode() if kind else None, "strokes": strokes, "rects": rects}


def _pt_build_aux(frame: int, brush_size: float | None, paths: list[list[tuple[float, float]]], softness: float | None = None,
                  rects: list[tuple[float, float, float, float]] | None = None) -> bytes:
    """A paint row for one frame, in Phoenix's native units: brush strokes with one brush, soft rectangles, or both.

    Phoenix keeps the strokes in one paint layer of the row and the rectangles in the next.
    """
    rects = rects or []
    lines = ["auxParam", "{", " isHidden 0 ;", " isPrivate 0 ;", " renderInvalidation 1 ;", " isComparable 1 ;", " analyze 0 0 ;",
             ' guiName "Paint Layers" ;', f" activeRange {frame} {frame} ;"]
    layers = 0
    if paths:
        lines += [f' child "paintLayer{layers}" "paintLayer" "PaintAlphaEffect" ;', " {",
                  '  child "paintMatte" "paintMatte" "PaintMatte" ;', "  {", '   child "strokesSet0" "strokesSet" "StrokeSet" ;', "   {",
                  '    child "brush" "brush" "Brush" ;', "    {", '     child "size" "size" "Float" ;', "     {",
                  "      " + _pt_float(float(brush_size or 0)).decode() + " ;", "     }"]
        if softness is not None:
            lines += ['     child "softness" "softness" "Float" ;', "     {", "      " + _pt_float(softness).decode() + " ;", "     }"]
        lines += ["    }", '    child "strokes" "strokes" "Strokes" ;', "    {"]
        for index, points in enumerate(paths):
            payload = struct.pack("<" + "f" * (2 * len(points)), *(v for point in points for v in point))
            lines += [f'     child "{index}" "" "Stroke" ;', "     {", f'      currentValue "custom" HexDataToken {len(payload)} {payload.hex()} ;', "     }"]
        lines += [f"     childIdCounter {len(paths)} ;", "    }", "   }", "   childIdCounter 1 ;", "  }", " }"]
        layers += 1
    if rects:
        lines += [f' child "paintLayer{layers}" "paintLayer" "PaintAlphaEffect" ;', " {", '  child "paintMatte" "paintMatte" "PaintMatte" ;', "  {"]
        for index, rect in enumerate(rects):
            lines += [f'   child "softRect{index}" "softRect" "SoftRect" ;', "   {", '    child "rect" "rect" "rect" ;', "    {"]
            for axis, value in zip(("x0", "y0", "x1", "y1"), rect):
                lines += [f'     child "{axis}" "{axis}" "Float" ;', "     {", "      " + _pt_float(value).decode() + " ;", "     }"]
            lines += ["    }", '    child "dabSize" "dabSize" "Float" ;', "    {", "     " + _pt_float(_PT_DAB_SIZE).decode() + " ;", "    }", "   }"]
        lines += [f"   childIdCounter {len(rects)} ;", "  }", " }"]
        layers += 1
    lines += [f" childIdCounter {layers} ;", f" numStrokes {len(paths) if layers > 1 else -1} ;", "}"]
    return b"".join(line.encode() + b"\r\n" for line in lines) + b"\x00"


def _pt_store_add(store: bytes, owner: str, entries: list[dict[str, Any]]) -> bytes:
    """Register new paint rows in auxParamStore, which Phoenix keeps sorted by id."""
    for entry in entries:
        if entry["aux_id"].encode() in store:
            raise PaintError("A new paint row id is already registered; nothing written")
        blob = (f' auxParam\r\n {{\r\n  id "{entry["aux_id"]}" ;\r\n  type "PaintAlphaLayers" ;\r\n'
                f'  hash {entry["hash_a"]} {entry["hash_b"]} ;\r\n  owner "{owner}" ;\r\n }}\r\n').encode()
        ids = list(re.finditer(rb' auxParam\r\n \{\r\n  id "([0-9a-fA-F-]+)"', store))
        tail = store.rfind(b"}\r\n\x00")
        if tail < 0:
            raise PaintError("auxParamStore has an unexpected form; nothing written")
        at = next((m.start() for m in ids if m.group(1).decode() > entry["aux_id"]), tail)
        store = store[:at] + blob + store[at:]
    return store


# --- reading -------------------------------------------------------------------


def _pt_native_to_image(point: tuple[float, float], width: float | None, height: float | None) -> list[float]:
    x, y = point[0], 1.0 - point[1]
    if width and height:
        return [round(x * width, 2), round(y * height, 2)]
    return [round(x, 6), round(y, 6)]


def _pt_rect_at(coords: dict[str, Any], axis: str, frame: int) -> float | None:
    item = coords.get(axis)
    if not item:
        return None
    if "value" in item:
        return item["value"]
    keys = item.get("keys") or []
    if not keys:
        return None
    earlier = [k for k in keys if k[0] <= frame]
    return (earlier[-1] if earlier else keys[0])[1]


def paint_read(p: dict[str, Any]) -> dict[str, Any]:
    """Paint in a project: per clip and effect layer, the painted frames with their strokes and soft rectangles."""
    folder = _pt_project(p["project_path"])
    comp = _pt_pick_composition(folder, p.get("composition"))
    record_in, record_out = p.get("record_in"), p.get("record_out")
    include_points = bool(p.get("include_points", False))
    width, height = p.get("width"), p.get("height")
    max_frames = int(p.get("max_frames", 200))
    clips_out, totals, listed, truncated = [], {"clips": 0, "painted_clips": 0, "frames": 0, "strokes": 0, "rectangles": 0}, 0, False
    aux_path = folder / "AuxParam.sqldb"
    with closing(_pt_ro(folder / "Effect.sqldb")) as effect:
        aux = _pt_ro(aux_path) if aux_path.is_file() else None
        try:
            for clip in _pt_clips(comp["text"]):
                clip_out = clip["record_in"] + clip["length"] - 1
                if (record_in is not None and clip_out < record_in) or (record_out is not None and clip["record_in"] > record_out):
                    continue
                totals["clips"] += 1
                if not clip["graph"]:
                    continue
                graph = _pt_row(effect, "EffectDB", _pt_graph_key(clip["graph"]))
                if graph is None:
                    continue
                layers = []
                for block in _pt_paint_blocks(graph):
                    frames = []
                    for item in block["sets"]:
                        record = clip["record_in"] + item["first"] - clip["offset"]
                        if (record_in is not None and record < record_in) or (record_out is not None and record > record_out):
                            continue
                        row = _pt_row(aux, "AuxParamDB", _pt_aux_key(item["aux_id"])) if aux else None
                        decoded = _pt_decode_aux(row) if row else {"strokes": [], "rects": [], "brush_size": None, "softness": None, "kind": None}
                        entry: dict[str, Any] = {"record_frame": record, "brush_size": decoded["brush_size"], "softness": decoded["softness"],
                                                 "kind": decoded["kind"],
                                                 "strokes": len(decoded["strokes"]), "rectangles": len(decoded["rects"]),
                                                 "in_clip": 0 <= item["first"] - clip["offset"] < clip["length"]}
                        if item["last"] != item["first"]:
                            entry["record_frame_last"] = clip["record_in"] + item["last"] - clip["offset"]
                        if row is None:
                            entry["missing_row"] = True
                        totals["frames"] += 1
                        totals["strokes"] += len(decoded["strokes"])
                        totals["rectangles"] += len(decoded["rects"])
                        if include_points:
                            if listed >= max_frames:
                                truncated = True
                            else:
                                listed += 1
                                entry["stroke_points"] = [[_pt_native_to_image(pt, width, height) for pt in s] for s in decoded["strokes"]]
                                rects = []
                                for rect in decoded["rects"]:
                                    values = [_pt_rect_at(rect["coords"], axis, item["first"]) for axis in ("x0", "y0", "x1", "y1")]
                                    if any(v is None for v in values):
                                        continue
                                    a, b = _pt_native_to_image((values[0], values[1]), width, height), _pt_native_to_image((values[2], values[3]), width, height)
                                    rects.append({"name": rect["name"], "left": min(a[0], b[0]), "top": min(a[1], b[1]),
                                                  "right": max(a[0], b[0]), "bottom": max(a[1], b[1])})
                                entry["rectangle_boxes"] = rects
                        frames.append(entry)
                    layers.append({"layer": block["layer"], "layer_id": block["layer_id"], "painted_frames": len(frames),
                                   "frames": sorted(frames, key=lambda f: f["record_frame"])})
                if any(layer["painted_frames"] for layer in layers):
                    totals["painted_clips"] += 1
                clips_out.append({"slot": clip["slot"], "clip": clip["index"], "record_in": clip["record_in"], "record_out": clip_out,
                                  "graph": clip["graph"], "layers": layers})
        finally:
            if aux:
                aux.close()
    if not p.get("include_unpainted", False):
        clips_out = [c for c in clips_out if any(layer["painted_frames"] for layer in c["layers"])]
    result = {"ok": True, "project_path": str(folder), "composition": comp["name"], "composition_auid": comp["auid"],
              "coordinates": "pixels from the top-left corner" if width and height else "0 to 1 from the top-left corner",
              "totals": totals, "clips": clips_out}
    if truncated:
        result["truncated"] = f"points listed for the first {max_frames} painted frames; narrow record_in/record_out or raise max_frames"
    return result


# --- writing -------------------------------------------------------------------


def _pt_image_to_native(point: Any, width: float | None, height: float | None) -> tuple[float, float]:
    x, y = float(point[0]), float(point[1])
    if width and height:
        x, y = x / float(width), y / float(height)
    if not (-0.01 < x < 1.01 and -0.01 < y < 1.01):
        raise PaintError(f"Stroke point outside the picture: {point}. Give width and height for pixel coordinates, or use 0 to 1.")
    return (x, 1.0 - y)


def _pt_backup_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    if os.name == "nt":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "phoenix-loki-mcp" / "paint-backups"
    return Path.home() / ".config" / "phoenix-loki-mcp" / "paint-backups"


def _pt_locked_by(folder: Path) -> list[str]:
    """Machines named by the project's lock files: Phoenix writes a lock with an owner when it opens a project."""
    owners = []
    for lock in sorted(folder.glob("*.lock")):
        owner = Path(str(lock) + ".owner")
        owners.append(owner.read_text("utf-8-sig", "replace").strip() if owner.is_file() else "")
    return owners


def _pt_this_machine() -> str:
    return os.environ.get("COMPUTERNAME") or os.uname().nodename


def _pt_guard(folder: Path, phoenix_processes: list[str]) -> None:
    elsewhere = sorted({o for o in _pt_locked_by(folder) if o and o.lower() != _pt_this_machine().lower()})
    if elsewhere:
        raise PaintError("The project is locked by another machine (" + ", ".join(elsewhere) + "). Phoenix there may have it open, and "
                         "that cannot be checked from here. Write the paint from that machine, with Phoenix closed.")
    if phoenix_processes:
        raise PaintError("Phoenix is running on this machine (" + ", ".join(sorted(set(phoenix_processes))) +
                         "). Close it first: paint is written into the project databases and Phoenix must not have them open.")
    for name in ("Effect.sqldb", "AuxParam.sqldb"):
        for suffix in ("-journal", "-wal"):
            if (folder / (name + suffix)).exists():
                raise PaintError(f"{name}{suffix} exists: the project was not closed cleanly or is in use. Nothing written.")


def _pt_plan(folder: Path, p: dict[str, Any]) -> dict[str, Any]:
    comp = _pt_pick_composition(folder, p.get("composition"))
    clips = [c for c in _pt_clips(comp["text"]) if c["slot"] == int(p.get("slot", 0))]
    if not clips:
        raise PaintError(f"Timeline slot {p.get('slot', 0)} has no clips")
    if clips[0]["unknown_components"]:
        raise PaintError("The composition has timeline items this writer does not know (" + ", ".join(clips[0]["unknown_components"]) +
                         "), so frame positions cannot be trusted. Nothing written.")
    width, height = p.get("width"), p.get("height")
    mode = p.get("mode", "add")
    if mode not in ("add", "replace", "clear"):
        raise PaintError("mode must be add, replace or clear")
    strokes = p.get("strokes") or []
    rectangles = p.get("rectangles") or []
    if mode == "clear":
        if strokes or rectangles:
            raise PaintError("mode clear takes record_in and record_out, not strokes or rectangles")
        if p.get("record_in") is None or p.get("record_out") is None:
            raise PaintError("mode clear needs record_in and record_out")
    elif not strokes and not rectangles:
        raise PaintError("No strokes or rectangles given")

    def clip_of(frame: int) -> dict[str, Any]:
        clip = next((c for c in clips if c["record_in"] <= frame < c["record_in"] + c["length"]), None)
        if clip is None:
            raise PaintError(f"Record frame {frame} is not inside any clip of slot {p.get('slot', 0)}")
        return clip

    by_clip: dict[int, dict[int, dict[str, Any]]] = {}
    for stroke in strokes:
        frame = int(stroke["frame"])
        clip = clip_of(frame)
        size = float(stroke.get("brush_size", p.get("brush_size", 0)) or 0)
        if size <= 0:
            raise PaintError("Each stroke needs a brush_size above 0 (or give one brush_size for all)")
        points = [_pt_image_to_native(pt, width, height) for pt in stroke.get("points") or []]
        if not points:
            raise PaintError(f"A stroke on frame {frame} has no points")
        if len(points) == 1:
            points = points * 2
        soft = stroke.get("softness", p.get("softness"))
        if soft is not None and not 0 <= float(soft) <= 1:
            raise PaintError("softness is between 0 and 1")
        soft = None if soft is None else float(soft)
        slot = by_clip.setdefault(clip["index"], {}).setdefault(frame, {"brush_size": size, "softness": soft, "paths": [], "rects": []})
        if slot["brush_size"] != size or slot["softness"] != soft:
            raise PaintError(f"Frame {frame} has strokes with different brush settings. One paint set per frame is written, "
                             "so use one brush size and softness per frame.")
        slot["paths"].append(points)
    for rect in rectangles:
        frame = int(rect["frame"])
        clip = clip_of(frame)
        try:
            a = _pt_image_to_native((rect["left"], rect["top"]), width, height)
            b = _pt_image_to_native((rect["right"], rect["bottom"]), width, height)
        except KeyError as exc:
            raise PaintError(f"A rectangle on frame {frame} needs left, top, right and bottom (missing {exc})") from None
        box = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
        if box[0] == box[2] or box[1] == box[3]:
            raise PaintError(f"A rectangle on frame {frame} has no area")
        slot = by_clip.setdefault(clip["index"], {}).setdefault(frame, {"brush_size": None, "softness": None, "paths": [], "rects": []})
        slot["rects"].append(box)
    if mode == "clear":
        for clip in clips:
            if clip["record_in"] <= int(p["record_out"]) and clip["record_in"] + clip["length"] - 1 >= int(p["record_in"]):
                by_clip.setdefault(clip["index"], {})

    changes, new_rows, summary = [], [], []
    with closing(_pt_ro(folder / "Effect.sqldb")) as effect:
        for clip_index in sorted(by_clip):
            clip = next(c for c in clips if c["index"] == clip_index)
            where = f"clip {clip_index} (record {clip['record_in']} to {clip['record_in'] + clip['length'] - 1})"
            if not clip["graph"] or not clip["has_effects"]:
                raise PaintError(f"{where} has no effect layer, so there is no matte to paint on. Add the effect as a layer first.")
            key = _pt_graph_key(clip["graph"])
            before = _pt_row(effect, "EffectDB", key)
            if before is None:
                raise PaintError(f"{where}: its effect graph is missing from the project")
            blocks = _pt_paint_blocks(before)
            if not blocks:
                raise PaintError(f"{where} has no effect layer with a Matte Paint, so there is nothing to paint on. Add the effect as a layer first.")
            wanted = p.get("layer")
            if wanted is None:
                if len(blocks) > 1:
                    raise PaintError(f"{where} has several effect layers; name one with layer=: " + ", ".join(repr(b["layer"]) for b in blocks))
                block = blocks[0]
            else:
                match = [b for b in blocks if wanted in (b["layer"], b["layer_id"], str(b["layer_id"]))]
                if len(match) != 1:
                    raise PaintError(f"{where}: layer {wanted!r} not found (or not unique). Layers: " + ", ".join(repr(b["layer"]) for b in blocks))
                block = match[0]
            if _pt_build_block(block, block["sets"], block["counter"], block["effect_id"] or "") != block["bytes"]:
                raise PaintError(f"{where}: its Matte Paint block has a form this writer does not know. Nothing written.")

            def local(frame: int, clip: dict[str, Any] = clip) -> int:
                return frame - clip["record_in"] + clip["offset"]

            if mode == "add":
                kept, counter = list(block["sets"]), block["counter"]
                taken = {s["first"] for s in kept}
                clash = sorted(f for f in by_clip[clip_index] if local(f) in taken)
                if clash:
                    raise PaintError(f"{where} already has paint on record frame(s) {clash[:8]}. Use mode='replace' to replace the clip's paint, "
                                     "or leave those frames out.")
            elif mode == "replace":
                kept, counter = [], 0
            else:
                lo, hi = local(int(p["record_in"])), local(int(p["record_out"]))
                kept, counter = [s for s in block["sets"] if not (lo <= s["first"] <= hi)], block["counter"]
            added = []
            for frame in sorted(by_clip[clip_index]):
                item = by_clip[clip_index][frame]
                aux_id = str(uuid.uuid4())
                added.append({"child": counter, "first": local(frame), "last": local(frame),
                              "inner_counter": (1 if item["paths"] else 0) + (1 if item["rects"] else 0), "aux_id": aux_id,
                              "hash_a": secrets.randbits(32), "hash_b": secrets.randbits(32), "flag": 0,
                              "num_strokes": len(item["paths"]) + len(item["rects"]),
                              "record_frame": frame, "brush_size": item["brush_size"], "softness": item["softness"], "paths": item["paths"],
                              "rects": item["rects"], "owner": clip["graph"]})
                counter += 1
            sets = sorted(kept + added, key=lambda item: (item["first"], item["child"]))
            effect_id = block["effect_id"] if (block["painted"] and mode != "replace" and block["effect_id"]) else str(uuid.uuid4())
            after_block = _pt_build_block(block, sets, counter if sets else 0, effect_id)
            after = before[:block["start"]] + after_block + before[block["end"]:]
            removed = len(block["sets"]) - len(kept)
            if after != before:
                changes.append({"key": key, "before": before, "after": after, "graph": clip["graph"]})
            for item in added:
                new_rows.append({"key": _pt_aux_key(item["aux_id"]), "value": _pt_build_aux(item["first"], item["brush_size"], item["paths"], item["softness"], item["rects"]), **item})
            summary.append({"clip": clip_index, "record_in": clip["record_in"], "record_out": clip["record_in"] + clip["length"] - 1,
                            "layer": block["layer"], "frames_added": len(added), "strokes_added": sum(len(a["paths"]) for a in added),
                            "rectangles_added": sum(len(a["rects"]) for a in added),
                            "paint_sets_removed": removed, "paint_sets_kept": len(kept)})
    return {"composition": comp, "mode": mode, "changes": changes, "new_rows": new_rows, "summary": summary}


def paint_write(p: dict[str, Any], phoenix_processes: list[str] | None = None) -> dict[str, Any]:
    """Write Matte Paint strokes and soft rectangles into a closed project. See the module docstring for the protocol."""
    folder = _pt_project(p["project_path"])
    if not (folder / "AuxParam.sqldb").is_file():
        raise PaintError(f"AuxParam.sqldb is missing from {folder}")
    plan = _pt_plan(folder, p)
    report = {"ok": True, "project_path": str(folder), "composition": plan["composition"]["name"], "mode": plan["mode"],
              "clips": plan["summary"], "frames_added": sum(c["frames_added"] for c in plan["summary"]),
              "strokes_added": sum(c["strokes_added"] for c in plan["summary"]),
              "rectangles_added": sum(c["rectangles_added"] for c in plan["summary"]),
              "paint_sets_removed": sum(c["paint_sets_removed"] for c in plan["summary"])}
    if p.get("dry_run"):
        report.update({"dry_run": True, "locked_by": _pt_locked_by(folder), "phoenix_running": sorted(set(phoenix_processes or []))})
        return report
    if not plan["changes"] and not plan["new_rows"]:
        report["changed"] = False
        return report
    _pt_guard(folder, phoenix_processes or [])

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)
    backup = _pt_backup_root(p.get("backup_dir")) / re.sub(r"[^A-Za-z0-9_.-]", "_", folder.name) / stamp
    backup.mkdir(parents=True)
    before_sha = {}
    for name in ("Effect.sqldb", "AuxParam.sqldb"):
        shutil.copy2(folder / name, backup / name)
        before_sha[name] = _pt_sha(backup / name)
        if _pt_sha(folder / name) != before_sha[name]:
            raise PaintError(f"{name} changed while it was being backed up. Nothing written.")

    owners: dict[str, list[dict[str, Any]]] = {}
    for row in plan["new_rows"]:
        owners.setdefault(row["owner"], []).append(row)
    db = sqlite3.connect(str(folder / "Effect.sqldb"), timeout=10, isolation_level=None)
    try:
        db.execute("attach database ? as aux", (str(folder / "AuxParam.sqldb"),))
        if any(str(db.execute(f"pragma {schema}.journal_mode").fetchone()[0]).lower() == "wal" for schema in ("main", "aux")):
            raise PaintError("The project databases are in WAL mode, which this writer does not handle. Nothing written.")
        db.execute("begin immediate")
        try:
            store_before = _pt_row(db, "aux.AuxParamDB", _PT_STORE_KEY)
            store_after = store_before if store_before is not None else _PT_EMPTY_STORE
            for owner, rows in owners.items():
                store_after = _pt_store_add(store_after, owner, rows)
            for change in plan["changes"]:
                done = db.execute("update main.EffectDB set value=? where key=? and value=?", (change["after"], change["key"], change["before"]))
                if done.rowcount != 1:
                    raise PaintError("A clip's effect graph changed since it was read. Nothing written.")
            if store_before is None:
                db.execute("insert into aux.AuxParamDB(key, value) values(?, ?)", (_PT_STORE_KEY, store_after))
            elif store_after != store_before:
                done = db.execute("update aux.AuxParamDB set value=? where key=? and value=?", (store_after, _PT_STORE_KEY, store_before))
                if done.rowcount != 1:
                    raise PaintError("The paint register changed since it was read. Nothing written.")
            for row in plan["new_rows"]:
                db.execute("insert into aux.AuxParamDB(key, value) values(?, ?)", (row["key"], row["value"]))
            for schema in ("main", "aux"):
                if db.execute(f"pragma {schema}.integrity_check").fetchone()[0] != "ok":
                    raise PaintError("Database integrity check failed before commit. Nothing written.")
            db.execute("commit")
        except BaseException:
            db.execute("rollback")
            raise
    finally:
        db.close()

    with closing(_pt_ro(folder / "Effect.sqldb")) as effect, closing(_pt_ro(folder / "AuxParam.sqldb")) as aux, closing(_pt_ro(backup / "Effect.sqldb")) as old:
        for change in plan["changes"]:
            if _pt_row(effect, "EffectDB", change["key"]) != change["after"]:
                raise PaintError(f"Readback differs for an effect graph. Restore from {backup}")
        for row in plan["new_rows"]:
            stored = _pt_row(aux, "AuxParamDB", row["key"])
            decoded = _pt_decode_aux(stored) if stored else None
            if stored != row["value"] or len(decoded["strokes"]) != len(row["paths"]) or len(decoded["rects"]) != len(row["rects"]):
                raise PaintError(f"Readback differs for a paint row. Restore from {backup}")
        changed = {c["key"] for c in plan["changes"]}
        for key, value in old.execute("select key, value from EffectDB"):
            if key not in changed and key != "writeAccessTestEntry" and _pt_row(effect, "EffectDB", key) != bytes(value):
                raise PaintError(f"An effect graph outside the plan changed. Restore from {backup}")
    after_sha = {name: _pt_sha(folder / name) for name in ("Effect.sqldb", "AuxParam.sqldb")}
    receipt = {"schema": "phoenix-loki-mcp.paint-write.v1", "written_utc": stamp, "project_path": str(folder),
               "composition": plan["composition"]["name"], "composition_auid": plan["composition"]["auid"], "mode": plan["mode"],
               "sha256_before": before_sha, "sha256_after": after_sha,
               "graphs": [{"key": c["key"], "sha256_after": hashlib.sha256(c["after"]).hexdigest()} for c in plan["changes"]],
               "rows_added": [{"key": r["key"], "record_frame": r["record_frame"], "brush_size": r["brush_size"], "strokes": len(r["paths"]),
                               "rectangles": len(r["rects"])}
                              for r in plan["new_rows"]], "clips": plan["summary"]}
    (backup / "receipt.json").write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    report.update({"changed": True, "backup": str(backup), "readback": "exact", "sqlite_integrity": "ok",
                   "next": "Render the painted frames to confirm the picture; undo this write with action='restore' and this backup."})
    return report


def paint_restore(p: dict[str, Any], phoenix_processes: list[str] | None = None) -> dict[str, Any]:
    """Undo one paint write: put the changed effect graphs back and remove the paint rows it added.

    Phoenix rewrites small housekeeping rows whenever it opens a project, so the undo works on the rows the
    write touched, not on whole files. It is refused when one of those graphs has changed since the write.
    """
    backup = Path(p["backup"])
    receipt_path = backup / "receipt.json"
    if not receipt_path.is_file():
        raise PaintError(f"No receipt.json in {backup}")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    folder = _pt_project(p.get("project_path") or receipt["project_path"])
    if _pt_sha(backup / "Effect.sqldb") != receipt["sha256_before"]["Effect.sqldb"]:
        raise PaintError("The backup copy of Effect.sqldb does not match its receipt. Nothing restored.")
    graphs = receipt.get("graphs") or []
    added = [row["key"] for row in receipt.get("rows_added") or []]
    with closing(_pt_ro(backup / "Effect.sqldb")) as old, closing(_pt_ro(folder / "Effect.sqldb")) as now:
        before = {g["key"]: _pt_row(old, "EffectDB", g["key"]) for g in graphs}
        current = {g["key"]: _pt_row(now, "EffectDB", g["key"]) for g in graphs}
    if any(value is None for value in before.values()):
        raise PaintError("The backup does not hold every graph the write changed. Nothing restored.")
    moved = [g["key"] for g in graphs if current[g["key"]] is None or hashlib.sha256(current[g["key"]]).hexdigest() != g["sha256_after"]]
    with closing(_pt_ro(folder / "AuxParam.sqldb")) as aux:
        left = sum(1 for key in added if _pt_row(aux, "AuxParamDB", key) is not None)
    if all(current[k] == before[k] for k in before) and not left:
        return {"ok": True, "restored": False, "note": "The project already matches the backup."}
    if moved and not p.get("force"):
        raise PaintError(f"{len(moved)} clip(s) painted by this write have changed since (someone saved the project). Undoing would discard "
                         "that work; pass force=True only if that is intended.")
    if p.get("dry_run"):
        return {"ok": True, "dry_run": True, "project_path": str(folder), "graphs_to_put_back": len(graphs), "paint_rows_to_remove": len(added)}
    _pt_guard(folder, phoenix_processes or [])
    db = sqlite3.connect(str(folder / "Effect.sqldb"), timeout=10, isolation_level=None)
    try:
        db.execute("attach database ? as aux", (str(folder / "AuxParam.sqldb"),))
        db.execute("begin immediate")
        try:
            for key, value in before.items():
                db.execute("update main.EffectDB set value=? where key=?", (value, key))
            removed = 0
            store = _pt_row(db, "aux.AuxParamDB", _PT_STORE_KEY)
            for key in added:
                removed += db.execute("delete from aux.AuxParamDB where key=?", (key,)).rowcount
                aux_id = key.rsplit(_PT_BS, 1)[-1][:-len(".param")]
                if store is not None:
                    store = re.sub(rb' auxParam\r\n \{\r\n  id "' + re.escape(aux_id.encode()) + rb'" ;\r\n.*?\r\n \}\r\n', b"", store, count=1, flags=re.S)
            if store is not None:
                db.execute("update aux.AuxParamDB set value=? where key=?", (store, _PT_STORE_KEY))
            for schema in ("main", "aux"):
                if db.execute(f"pragma {schema}.integrity_check").fetchone()[0] != "ok":
                    raise PaintError("Database integrity check failed before commit. Nothing restored.")
            db.execute("commit")
        except BaseException:
            db.execute("rollback")
            raise
    finally:
        db.close()
    return {"ok": True, "restored": True, "project_path": str(folder), "from": str(backup), "graphs_put_back": len(graphs),
            "paint_rows_removed": removed}

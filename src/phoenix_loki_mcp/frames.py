"""get_image / get_thumbnails: show DPX frames from disk to the agent as PNG pictures."""

from __future__ import annotations

import base64
import math
import re
import struct
import zlib
from typing import Any

from .config import TargetSpec
from .loki_ops import _pp, _run_fs, scan_folder

# 3x5 pixel font for frame labels
_FONT = {
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111",
    "4": "101101111001001", "5": "111100111001111", "6": "111100111101111", "7": "111001001001001",
    "8": "111101111101111", "9": "111101111001111", ":": "000010000010000", "-": "000000111000000",
    " ": "000000000000000", "#": "101111101111101",
}


def png_bytes(width: int, height: int, rgb: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    stride = width * 3
    raw = b"".join(b"\x00" + rgb[y * stride:(y + 1) * stride] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _draw_label(canvas: bytearray, cw: int, x0: int, y0: int, text: str, scale: int = 2) -> None:
    text = "".join(ch if ch in _FONT else " " for ch in text)
    bw, bh = (len(text) * 4 + 1) * scale, 7 * scale
    for y in range(y0, y0 + bh):
        for x in range(x0, x0 + bw):
            i = (y * cw + x) * 3
            if 0 <= i < len(canvas) - 2:
                canvas[i:i + 3] = b"\x00\x00\x00"
    for n, ch in enumerate(text):
        bits = _FONT[ch]
        for r in range(5):
            for c in range(3):
                if bits[r * 3 + c] == "1":
                    for dy in range(scale):
                        for dx in range(scale):
                            x = x0 + (1 + n * 4 + c) * scale + dx
                            y = y0 + (1 + r) * scale + dy
                            i = (y * cw + x) * 3
                            if 0 <= i < len(canvas) - 2:
                                canvas[i:i + 3] = b"\xff\xff\x00"


def _frame_number(name: str) -> int | None:
    m = re.search(r"(\d+)\.[A-Za-z0-9]+$", name)
    return int(m.group(1)) if m else None


def _sample(target: TargetSpec, files: list[str], max_w: int, max_h: int, roi: list[float] | None,
            view: str) -> dict[str, Any]:
    payload = {"files": files, "max_w": max_w, "max_h": max_h, "roi": roi, "view": view}
    return _run_fs(target, "sample_frames", payload, str(_pp(files[0]).parent), timeout=300)


def _resolve_file(target: TargetSpec, path: str, frame: int | None) -> str:
    if re.search(r"\.dpx$", path, re.I) and frame is None:
        return path
    listing = scan_folder(target, path, read_headers=False)
    rows = [r[0] for r in listing.get("rows", [])]
    if not rows:
        raise ValueError(f"no DPX frames in {path}")
    if frame is None:
        name = rows[0]
    else:
        hits = [n for n in rows if _frame_number(n) == int(frame)]
        if not hits:
            raise ValueError(f"frame {frame} not found in {path}")
        name = hits[0]
    return str(_pp(path) / name)


def get_image(target: TargetSpec, path: str, *, frame: int | None = None, max_dimension: int = 1024,
              roi: list[float] | None = None, view: str = "auto") -> dict[str, Any]:
    if str(path).lower().endswith(".exr"):
        raise ValueError("EXR viewing is not supported yet; DPX only")
    md = max(64, min(int(max_dimension), 4096))
    file = _resolve_file(target, path, frame)
    res = _sample(target, [file], md, md, roi, view)
    if not res.get("frames"):
        raise ValueError((res.get("errors") or [{}])[0].get("error") or "could not read the frame")
    f = res["frames"][0]
    rgb = zlib.decompress(base64.b64decode(f.pop("rgb_z")))
    png = png_bytes(f["w"], f["h"], rgb)
    info = {k: f[k] for k in ("path", "width", "height", "bit_depth", "transfer", "timecode", "view")}
    info["shown_size"] = [f["w"], f["h"]]
    info["note"] = ("log DPX shown through an approximate Cineon-to-display conversion; not a graded or "
                    "calibrated view" if f["view"] == "log" else "code values shown as-is")
    return {"ok": True, **info, "_image_png": base64.b64encode(png).decode("ascii")}


def get_thumbnails(target: TargetSpec, folder: str, *, count: int = 12, start: int | None = None,
                   end: int | None = None, max_dimension: int = 1024, view: str = "auto") -> dict[str, Any]:
    count = max(1, min(int(count), 48))
    md = max(256, min(int(max_dimension), 4096))
    listing = scan_folder(target, folder, read_headers=False)
    names = [r[0] for r in listing.get("rows", []) if _frame_number(r[0]) is not None]
    names.sort(key=lambda n: (_frame_number(n), n))
    if start is not None:
        names = [n for n in names if _frame_number(n) >= int(start)]
    if end is not None:
        names = [n for n in names if _frame_number(n) <= int(end)]
    if not names:
        raise ValueError(f"no DPX frames in {folder} for that range")
    if len(names) <= count:
        picks = names
    else:
        picks = [names[round(i * (len(names) - 1) / (count - 1))] for i in range(count)] if count > 1 else [names[0]]
    cols = max(1, math.ceil(math.sqrt(len(picks) * 1.5)))
    cols = min(cols, len(picks))
    rows_n = math.ceil(len(picks) / cols)
    gap = 4
    cell = (md - (cols - 1) * gap) // cols
    res = _sample(target, [str(_pp(folder) / n) for n in picks], cell, cell, None, view)
    frames = res.get("frames") or []
    if not frames:
        raise ValueError((res.get("errors") or [{}])[0].get("error") or "could not read frames")
    cw = max(f["w"] for f in frames)
    ch = max(f["h"] for f in frames)
    W, H = cols * cw + (cols - 1) * gap, rows_n * ch + (rows_n - 1) * gap
    canvas = bytearray(b"\x20" * (W * H * 3))
    cells = []
    for idx, f in enumerate(frames):
        rgb = zlib.decompress(base64.b64decode(f["rgb_z"]))
        cx, cy = (idx % cols) * (cw + gap), (idx // cols) * (ch + gap)
        for y in range(f["h"]):
            off = ((cy + y) * W + cx) * 3
            canvas[off:off + f["w"] * 3] = rgb[y * f["w"] * 3:(y + 1) * f["w"] * 3]
        name = f["path"].replace("\\", "/").rsplit("/", 1)[-1]
        num = _frame_number(name)
        _draw_label(canvas, W, cx + 2, cy + 2, str(num) if num is not None else str(idx + 1))
        cells.append({"cell": idx + 1, "file": name, "frame": num, "timecode": f["timecode"]})
    png = png_bytes(W, H, bytes(canvas))
    return {"ok": True, "folder": folder, "frames_in_range": len(names), "shown": len(frames),
            "columns": cols, "cells": cells, "errors": res.get("errors") or [],
            "view": frames[0]["view"], "source_size": [frames[0]["width"], frames[0]["height"]],
            "_image_png": base64.b64encode(png).decode("ascii")}

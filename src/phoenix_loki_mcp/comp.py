"""Phoenix .comp / .note / .spec authoring, paramLayout schema parsing, and SQLite inspection.

Supports:
- Zero-launch read-only SQLite inspection of `Composition.sqldb`, `Source.sqldb`, and `*.lock`.
- Multi-output & proxy `--format-spec` generation.
- Parsing `.comp` compositions and `.note` effect bins.
- Multi-effect chaining (`inject_effect_into_comp` on both clean AND already-effected clips).
- In-place parameter editing (`update_effect_params_in_text`) and effect removal (`remove_effect_from_comp`).
- Standalone `.note` generation (`build_note_file`) usable via `--set-note` or `C:\\Phoenix\\Notes`.
- Parsing Phoenix's shipped `paramLayout.configs` to discover effect controls without launching Phoenix.
"""

from __future__ import annotations

import ntpath
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any


def build_format_spec(
    *,
    width: int,
    height: int,
    fps: float = 24,
    bit_depth: int = 10,
    color_scaling: str = "filmlog",
    channels: str = "rgb",
    convert_mode: str = "none",
    convert_filter: str = "lanczos",
    source_scale: int = 1,
    aspect_ratio: str | None = None,
    output_clip: bool | None = None,
    extra_outputs: list[dict[str, Any]] | None = None,
    extra_source_scales: list[dict[str, Any]] | None = None,
) -> str:
    """Build a Phoenix `--format-spec` file supporting single/multi outputs and proxy scales."""
    lines = [f"colourScaling={color_scaling}"]
    if output_clip is not None:
        lines.append(f"outputClip={'true' if output_clip else 'false'}")

    def _emit_output(cfg: dict[str, Any]) -> None:
        w = int(cfg["width"])
        h = int(cfg["height"])
        f_val = cfg.get("fps", fps)
        f_str = str(int(f_val)) if float(f_val).is_integer() else str(f_val)
        ar = cfg.get("aspect_ratio") or f"{w}/{h}"
        lines.append("[output]")
        lines.append(f"width={w}")
        lines.append(f"height={h}")
        if cfg.get("channels", channels):
            lines.append(f"channels={cfg.get('channels', channels)}")
        if cfg.get("bit_depth", bit_depth):
            lines.append(f"bitDepth={int(cfg.get('bit_depth', bit_depth))}")
        lines.append(f"fps={f_str}")
        if cfg.get("fields"):
            lines.append(f"fields={cfg['fields']}")
        lines.append(f"aspectRatio={ar}")
        lines.append(f"convertMode={cfg.get('convert_mode', convert_mode)}")
        if cfg.get("convert_filter", convert_filter):
            lines.append(f"convertFilter={cfg.get('convert_filter', convert_filter)}")
        lines.append("")

    _emit_output(
        {
            "width": width,
            "height": height,
            "fps": fps,
            "bit_depth": bit_depth,
            "channels": channels,
            "aspect_ratio": aspect_ratio,
            "convert_mode": convert_mode,
            "convert_filter": convert_filter,
        }
    )
    for out_cfg in extra_outputs or []:
        _emit_output(out_cfg)

    sources = [{"scale": source_scale, "bit_depth": bit_depth}]
    if extra_source_scales:
        sources.extend(extra_source_scales)
    for src in sources:
        lines.append("[source]")
        lines.append(f"scale={int(src.get('scale', 1))}")
        lines.append(f"bitDepth={int(src.get('bit_depth', bit_depth))}")
        if src.get("convert_filter"):
            lines.append(f"convertFilter={src['convert_filter']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _infer_param_kind_and_value(key: str, spec: Any) -> tuple[str, str]:
    """Return `(PhoenixKind, currentValueLine)` for a parameter spec."""
    if isinstance(spec, dict) and "value" in spec:
        kind = str(spec.get("type") or "")
        val = spec["value"]
    else:
        val = spec
        kind = ""

    if not kind:
        if isinstance(val, bool):
            kind = "Bool"
        elif key.startswith("f") and isinstance(val, (int, float)):
            kind = "Float"
        elif key.startswith("b"):
            kind = "Bool"
        elif key.startswith("e"):
            kind = "Enum"
        elif isinstance(val, float):
            kind = "Float"
        elif isinstance(val, int):
            kind = "Int"
        else:
            kind = "Enum"

    if kind == "Float":
        current = f'currentValue "float" {float(val):e} ;'
    elif kind == "Bool":
        bval = 1 if (bool(val) and str(val).lower() not in ("0", "false", "no")) else 0
        current = f'currentValue "bool" {bval} ;'
    elif kind == "Enum":
        current = f'currentValue "int" "{val}" ;'
    elif kind == "Int":
        current = f'currentValue "int" {int(val)} ;'
    elif kind == "String":
        escaped = str(val).replace('"', '\\"')
        current = f'currentValue "string" "{escaped}" ;'
    else:
        raise ValueError(f"Unsupported Phoenix parameter type {kind!r} for key {key!r}")
    return kind, current


def _format_param_block(key: str, spec: Any, indent: str = "        ") -> list[str]:
    kind, current = _infer_param_kind_and_value(key, spec)
    return [
        f'{indent}child "{key}" "{key}" "{kind}" ;',
        f"{indent}{{",
        f"{indent} {current}",
        f"{indent}}}",
    ]


def _format_rect_roi(
    roi: list[float] | tuple[float, float, float, float], indent: str = "        "
) -> list[str]:
    if len(roi) != 4:
        raise ValueError("roi must be a 4-element list/tuple [left, top, right, bottom]")
    lines = [f'{indent}child "gRectROI" "gRectROI" "rect" ;', f"{indent}{{"]
    for side, val in zip(("left", "top", "right", "bottom"), roi):
        lines.extend(
            [
                f'{indent} child "{side}" "{side}" "Float" ;',
                f"{indent} {{",
                f'{indent}  currentValue "float" {float(val):e} ;',
                f"{indent} }}",
            ]
        )
    lines.append(f"{indent}}}")
    return lines


def _build_atomic_effect_lines(
    *,
    effect_type: str,
    gui_name: str,
    effect_version: str,
    fx_uuid: str,
    params: dict[str, Any] | None = None,
    roi: list[float] | None = None,
    base_indent: str = "    ",
    path: str | None = None,
) -> list[str]:
    p_indent = base_indent + "    "
    param_lines: list[str] = []
    if params:
        for key, spec in params.items():
            param_lines.extend(_format_param_block(key, spec, indent=p_indent))
    if roi is not None:
        param_lines.extend(_format_rect_roi(roi, indent=p_indent))

    b = base_indent
    return [
        f'{b}child "atomic" ;',
        f"{b}{{",
        f'{b} type "{effect_type}" {effect_version} ;',
        f"{b} Effect 1.0 -1",
        f"{b} {{",
        f"{b}  version {effect_version} ;",
        f"{b}  numInputs 1 ;",
        f'{b}  typeID "{effect_type}" ;',
        f'{b}  uuid "{fx_uuid}" ;',
        f"{b}  attributes",
        f"{b}  {{",
        f'{b}   guiName "{gui_name}" ;',
        f'{b}   rootParam "{effect_type}" "Group" ;',
        f"{b}   Param 1.0 -1",
        f"{b}   {{",
        *param_lines,
        f"{b}   }}",
        f"{b}  }}",
        f"{b} }}",
        f'{b} path "{path or "-1.Fx." + effect_type}" ;',
        f"{b}}}",
    ]


# The matte tools Phoenix gives every effect layer, in the order it saves them:
# (default, type, version, name, path under the layer, has a cacheID).
_LAYER_ATOMICS = (
    ("MaterialReaderLayerReader", "MaterialReader", "3 0", "Matte Source", "-1.-1.MaterialReader", True),
    ("BlendLayerReader", "Blend", "1 0", "Matte Source combine", "-1.-1.Blend", False),
    ("DifferenceLayerDiff", "Difference", "1 0", "Diff Matte", "-1.-2.Difference", False),
    ("BlendLayerDiff", "Blend", "1 0", "Matte Diff combine", "-1.-2.Blend", False),
    ("KeyerLayerKeyer", "Keyer", "4 0", "Keyer", "-1.-3.Keyer", False),
    ("BlendLayerKeyer", "Blend", "1 0", "Keyer combine", "-1.-3.Blend", False),
    ("ShapesLayerShape", "Shapes", "1 0", "Shapes", "-1.-4.Shapes", False),
    ("BlendLayerShape", "Blend", "1 0", "Shapes combine", "-1.-4.Blend", False),
    ("PaintAlphaLayerPaintMatte", "PaintAlpha", "1 0", "Matte Paint", "-1.-5.PaintAlpha", False),
    ("BlendLayerPaintMatte", "Blend", "1 0", "Matte Paint combine", "-1.-5.Blend", False),
    (None, "MatteTools", "1 0", "Matte Tools", "-1.MatteTools", False),
    (None, "LayerComposite", "3 0", "Layer Router", "LayerComposite", False),
)

_CC_LAYER_LINES = [
    '    child "layer" ;', "    {", "     version 2 ;", '     name "CC Layer" ;', "     iscclayer 1 ;", "     isBaseLayer 1 ;",
    "     keyerConnect -3 ;", "     childID 1 ;", "     defaultLayer 1 ;", "    }",
]


def _build_layer_lines(layer_id: int, name: str, effect_lines: list[str]) -> list[str]:
    """An effect layer as Phoenix saves it in a `.comp`: its matte tools, then the list holding its effects."""
    root = f"-1.FxLayers.Layer-{layer_id}"
    lines = ['    child "layer" ;', "    {", "     version 2 ;", f'     name "{name}" ;', "     iscclayer 0 ;", "     isBaseLayer 0 ;",
             "     keyerConnect -3 ;", f"     childID {layer_id} ;", f'     path "{root}" ;']
    for default, kind, version, label, tail, cached in _LAYER_ATOMICS:
        lines += ['     child "atomic" ;', "     {"]
        if default:
            lines.append(f'      default "{default}" ;')
        lines += [f'      type "{kind}" {version} ;', f'      name "{label}" ;']
        if cached:
            lines.append(f'      cacheID "FxLayers.Layer-{layer_id}.{kind}" ;')
        lines += [f'      path "{root}.{tail}" ;', "     }"]
    lines += ['     child "list" ;', "     {", f'      path "{root}.Fx" ;', *effect_lines, "     }", "    }"]
    return lines


def parse_comp_summary(text: str) -> dict[str, Any]:
    """Parse a Phoenix `.comp` or `.note` text file into structured metadata."""
    comp_name = re.search(r'\bcompositionName\s+"([^"]*)"\s*;', text)
    comp_auid = re.search(r'\bcompositionAUID\s+"([0-9a-fA-F-]+)"\s*;', text)
    frame_rate = re.search(r"\bframeRate\s+(\d+)/(\d+)\s*;", text)
    note_name = re.search(r'EffectBinEntry\b.*?name\s+"([^"]*)"\s*;', text, flags=re.DOTALL)

    sources = [m.group(1) for m in re.finditer(r'\bfilePath\s+"([^"]+)"\s*;', text)]
    graphs = [
        {"graph_id": m.group(1), "enabled_flags": m.group(2).strip()}
        for m in re.finditer(r'\bgraph\s+"([0-9a-fA-F-]+)"\s+([^;]+);', text)
    ]

    effects: list[dict[str, Any]] = []
    # Match balanced Effect 1.0 -1 { ... } blocks reliably
    for m in re.finditer(r"Effect\s+[0-9.]+\s+-?\d+\s*\{", text):
        start = m.end() - 1
        depth = 0
        end = start
        for idx in range(start, len(text)):
            ch = text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = idx
                    break
        body = text[start + 1 : end]
        type_id = re.search(r'\btypeID\s+"([^"]+)"\s*;', body)
        gui_name = re.search(r'\bguiName\s+"([^"]+)"\s*;', body)
        fx_uuid = re.search(r'\buuid\s+"([0-9a-fA-F-]+)"\s*;', body)
        version = re.search(r"\bversion\s+([^;]+);", body)
        params = [
            {"key": pm.group(1), "type": pm.group(2), "current_value": pm.group(3).strip()}
            for pm in re.finditer(
                r'child\s+"([^"]+)"\s+"[^"]+"\s+"([^"]+)"\s*;\s*\{\s*currentValue\s+([^;]+);',
                body,
                flags=re.DOTALL,
            )
        ]
        if type_id:
            effects.append(
                {
                    "type_id": type_id.group(1),
                    "gui_name": gui_name.group(1) if gui_name else type_id.group(1),
                    "uuid": fx_uuid.group(1) if fx_uuid else None,
                    "version": version.group(1).strip() if version else None,
                    "params": params,
                }
            )

    # Phoenix's own saves list an effect as a reference only (type, name, path), without the
    # Effect parameter block that injected or note files carry. Report those too.
    seen = {e["uuid"] for e in effects}
    for m in re.finditer(r'child\s+"atomic"\s*;\s*\{\s*type\s+"([^"]+)"\s+(\d+)\s+(\d+)\s*;(.*?)\}', text, flags=re.DOTALL):
        block = m.group(4)
        if re.search(r"Effect\s+[0-9.]+\s+-?\d+\s*\{", block):
            continue  # full block already parsed above
        name = re.search(r'\bname\s+"([^"]*)"\s*;', block)
        epath = re.search(r'\bpath\s+"([^"]*)"\s*;', block)
        effects.append({
            "type_id": m.group(1),
            "gui_name": name.group(1) if name else m.group(1),
            "uuid": None,
            "version": f"{m.group(2)} {m.group(3)}",
            "path": epath.group(1) if epath else None,
            "params": [],
            "params_note": "Phoenix saved this effect as a reference without its parameter values",
        })
    del seen

    fps_val: float | None = None
    if frame_rate and int(frame_rate.group(2)) != 0:
        fps_val = int(frame_rate.group(1)) / int(frame_rate.group(2))

    clip_lengths = [int(x) for x in re.findall(r"\bclipLength\s+(\d+)\s*;", text)]
    return {
        "kind": "note" if "EffectBinEntry" in text else "composition",
        "name": (comp_name.group(1) if comp_name else (note_name.group(1) if note_name else None)),
        "composition_auid": comp_auid.group(1) if comp_auid else None,
        "frame_rate": fps_val,
        "source_files": sorted(set(sources)),
        "clip_count": len(graphs),
        "graphs": graphs,
        "effects": effects,
        "max_clip_length": max(clip_lengths) if clip_lengths else None,
    }


def inject_effect_into_comp(
    comp_text: str,
    *,
    effect_type: str,
    gui_name: str | None = None,
    effect_version: str = "1 0",
    new_composition_name: str | None = None,
    params: dict[str, Any] | None = None,
    roi: list[float] | None = None,
    clip_index: int = 0,
    regenerate_auid: bool = True,
    as_layer: bool = False,
    layer_name: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Inject or chain a DVO/OFX EffectNode onto a clip in a saved `.comp` file.

    Works on BOTH effect-free clips (`graph "<uuid>" 0 ;`) AND clips that already
    have an `EffectNode` chain (appends a new `child "atomic"` inside that clip's
    `path "-1.Fx" ;` list so multiple DVOs/OFX plugins can be stacked cleanly!).

    With `as_layer` the effect goes into a new effect layer of the clip. A layer has its own
    mattes (Matte Paint among them), so the effect can then be kept off parts of the picture.
    """
    nl = "\r\n" if "\r\n" in comp_text else "\n"
    all_graphs = list(re.finditer(r'graph "([0-9a-fA-F-]+)" ([^;]+);', comp_text))
    if not all_graphs:
        raise ValueError("No clip graph declaration (`graph \"<uuid>\" ... ;`) found in composition.")
    if clip_index < 0 or clip_index >= len(all_graphs):
        raise ValueError(f"clip_index {clip_index} out of range (found {len(all_graphs)} clip(s))")

    target_match = all_graphs[clip_index]
    graph_id = target_match.group(1)
    flags = target_match.group(2).strip()
    label = gui_name or effect_type
    fx_uuid = str(uuid.uuid4())

    # The clip's effect node, when it has one: from its graphID to the close of the node.
    node_start = comp_text.find(f'graphID "{graph_id}"') if flags != "0" else -1
    node_close = re.compile(r"\r?\n  \}\r?\n \}").search(comp_text, node_start) if node_start >= 0 else None
    node = comp_text[node_start:node_close.start()] if node_close else None
    list_close = re.compile(r"\r?\n   \}")
    layer_id: int | None = None
    layer_label = layer_name or label

    def effect_lines(indent: str, path: str | None = None) -> list[str]:
        return _build_atomic_effect_lines(effect_type=effect_type, gui_name=label, effect_version=effect_version, fx_uuid=fx_uuid,
                                          params=params, roi=roi, base_indent=indent, path=path)

    def layer_lines(new_id: int) -> list[str]:
        return _build_layer_lines(new_id, layer_label, effect_lines("      ", f"-1.FxLayers.Layer-{new_id}.Fx.{effect_type}"))

    def set_layer_count(text: str, count: int) -> str:
        # The ninth number of a clip's graph line is the number of layers in its effect graph.
        numbers = flags.split()
        if len(numbers) < 10:
            return text
        numbers[8] = str(count)
        return text.replace(f'graph "{graph_id}" {target_match.group(2)};', f'graph "{graph_id}" {" ".join(numbers)} ;', 1)

    if node is not None and as_layer:
        layers = re.search(r'child "layerList"\s*;\s*\{', node)
        if layers:
            counter = re.compile(r"childIDCounter (\d+) ;").search(node, layers.end())
            close = list_close.search(node, layers.end())
            if not counter or not close:
                raise ValueError("The clip's layer list has a form this tool does not know")
            layer_id = int(counter.group(1))
            node = (node[:counter.start()] + f"childIDCounter {layer_id + 1} ;" + node[counter.end():close.start()]
                    + nl + nl.join(layer_lines(layer_id)) + node[close.start():])
        else:
            fx_list = re.search(r'child "list"\s*;\s*\{\s*path "-1\.Fx"\s*;', node)
            close = list_close.search(node, fx_list.end()) if fx_list else None
            if not close:
                raise ValueError("The clip's effect node has a form this tool does not know")
            layer_id = 2
            block = ['   child "layerList" ;', "   {", "    childIDCounter 3 ;", '    path "-1.FxLayers" ;', *_CC_LAYER_LINES, *layer_lines(layer_id), "   }"]
            node = node[:close.end()] + nl + nl.join(block) + node[close.end():]
        updated = comp_text[:node_start] + node + comp_text[node_close.start():]
        updated = set_layer_count(updated, len(re.findall(r'child "layer"\s*;', node)))
        mode = "chained"
    elif node is not None:
        fx_list = re.search(r'child "list"\s*;\s*\{\s*path "-1\.Fx"\s*;', node)
        close = list_close.search(node, fx_list.end()) if fx_list else None
        at = node_start + close.start() if close else node_close.start() - len(nl) - 4
        updated = comp_text[:at] + nl + nl.join(effect_lines("    ")) + comp_text[at:]
        mode = "chained"
    else:
        if as_layer:
            layer_id = 2
            children = ['   child "list" ;', "   {", '    path "-1.Fx" ;', "   }", '   child "layerList" ;', "   {", "    childIDCounter 3 ;",
                        '    path "-1.FxLayers" ;', *_CC_LAYER_LINES, *layer_lines(layer_id), "   }"]
        else:
            children = ['   child "list" ;', "   {", '    path "-1.Fx" ;', *effect_lines("    "), "   }"]
        node_lines = [" EffectNode", " {", '  template "clip" ;', "  {", f'   graphID "{graph_id}" ;', *children, "  }", " }"]
        comp_marker = nl + " Composition" + nl
        if comp_marker not in comp_text:
            raise ValueError("Could not locate top-level `Composition` block in `.comp` file")
        cut = comp_text.index(comp_marker) + len(nl)
        head, comp = comp_text[:cut], comp_text[cut:]

        comp = comp.replace(
            f'graph "{graph_id}" 0 ;',
            f'graph "{graph_id}" 1 1 0 0 0 0 0 0 {2 if as_layer else 1} 0 ;',
            1,
        )
        eg_match = re.search(r"effectGraphs\s+(\d+)([^;]*);", comp)
        if not eg_match:
            raise ValueError("Could not locate `effectGraphs` declaration in `.comp` file")
        old_count = int(eg_match.group(1))
        existing_ids = eg_match.group(2).rstrip()
        if f'"{graph_id}"' not in existing_ids:
            new_eg = f'effectGraphs {old_count + 1}{existing_ids} "{graph_id}" ;'
            comp = comp[: eg_match.start()] + new_eg + comp[eg_match.end() :]
        updated = head + nl.join(node_lines) + nl + comp
        mode = "created"

    if new_composition_name:
        updated = re.sub(
            r'compositionName "[^"]*" ;',
            f'compositionName "{new_composition_name}" ;',
            updated,
            count=1,
        )

    old_auid_match = re.search(r'compositionAUID "([0-9a-fA-F-]+)"', updated)
    final_auid = old_auid_match.group(1) if old_auid_match else None
    if regenerate_auid and old_auid_match:
        new_auid = str(uuid.uuid4())
        updated = updated.replace(old_auid_match.group(1), new_auid)
        final_auid = new_auid

    meta = {
        "mode": mode,
        "effect_type": effect_type,
        "gui_name": label,
        "effect_version": effect_version,
        "effect_uuid": fx_uuid,
        "graph_id": graph_id,
        "composition_auid": final_auid,
        "composition_name": new_composition_name,
        "param_count": len(params or {}) + (1 if roi is not None else 0),
    }
    if layer_id is not None:
        meta.update({"layer": layer_label, "layer_id": layer_id})
    return updated, meta


def update_effect_params_in_text(
    text: str,
    *,
    effect_type: str,
    params: dict[str, Any],
    effect_index: int = 0,
) -> tuple[str, dict[str, Any]]:
    """Update or insert parameter values inside an existing Effect block in a `.comp` or `.note`."""
    if not params:
        raise ValueError("params dictionary must not be empty")
    nl = "\r\n" if "\r\n" in text else "\n"

    matches: list[tuple[int, int]] = []
    for m in re.finditer(r"Effect\s+[0-9.]+\s+-?\d+\s*\{", text):
        start = m.end() - 1
        depth = 0
        end = start
        for idx in range(start, len(text)):
            if text[idx] == "{":
                depth += 1
            elif text[idx] == "}":
                depth -= 1
                if depth == 0:
                    end = idx + 1
                    break
        block = text[start:end]
        if re.search(r'\btypeID\s+"' + re.escape(effect_type) + r'"\s*;', block):
            matches.append((start, end))

    if not matches:
        raise ValueError(f"No Effect block with typeID '{effect_type}' found in file.")
    if effect_index < 0 or effect_index >= len(matches):
        raise ValueError(f"effect_index {effect_index} out of range (found {len(matches)} matching effect(s))")

    start, end = matches[effect_index]
    block = text[start:end]
    updated_keys: list[str] = []
    inserted_keys: list[str] = []

    for key, spec in params.items():
        kind, current_line = _infer_param_kind_and_value(key, spec)
        existing_re = re.compile(
            r'(child\s+"' + re.escape(key) + r'"\s+"[^"]+"\s+"[^"]+"\s*;\s*\{\s*)currentValue\s+[^;]+;',
            flags=re.DOTALL,
        )
        if existing_re.search(block):
            block = existing_re.sub(lambda m: m.group(1) + current_line, block, count=1)
            updated_keys.append(key)
        else:
            # Insert into Param 1.0 -1 { ... }
            pm = re.search(r"(Param\s+1\.0\s+-1\s*\{)", block)
            if not pm:
                raise ValueError(f"Effect '{effect_type}' has no Param block to insert '{key}' into.")
            new_child = nl + nl.join(_format_param_block(key, spec, indent="        "))
            ins = pm.end()
            block = block[:ins] + new_child + block[ins:]
            inserted_keys.append(key)

    new_text = text[:start] + block + text[end:]
    return new_text, {
        "effect_type": effect_type,
        "effect_index": effect_index,
        "updated_params": updated_keys,
        "inserted_params": inserted_keys,
    }


def build_note_file(
    *,
    name: str,
    effects: list[dict[str, Any]],
    description: str = "",
    width: int = 2048,
    height: int = 1556,
    fps: float = 24.0,
) -> str:
    """Build a standalone Phoenix `.note` file (EffectBinEntry) usable with `--set-note` or Notes bin."""
    if not effects:
        raise ValueError("At least one effect specification is required to build a .note file")

    graph_id = str(uuid.uuid4())
    atomic_blocks: list[str] = []
    for fx in effects:
        fx_type = str(fx["effect_type"])
        gui_name = str(fx.get("gui_name") or fx_type)
        fx_ver = str(fx.get("effect_version") or "1 0")
        atomic_blocks.extend(
            _build_atomic_effect_lines(
                effect_type=fx_type,
                gui_name=gui_name,
                effect_version=fx_ver,
                fx_uuid=str(uuid.uuid4()),
                params=fx.get("params"),
                roi=fx.get("roi"),
                base_indent="    ",
            )
        )

    lines = [
        "EffectBinEntry 1.0 -1",
        "{",
        f' name "{name}" ;',
        f' description "{description}" ;',
        " snapShotTime 0.000000e+00 ;",
        " frame 0.000000e+00 ;",
        " trackNum 100000 ;",
        " referencesSourceMaterial 0 ;",
        f' recordTimecode "{fps:.1f}.00:00:00:00" ;',
        f' sourceTimecode "{fps:.1f}.00:00:00:00" ;',
        f' originalSourceTimecode "{fps:.1f}.00:00:00:00" ;',
        " eventNumber 1 ;",
        ' tapeName "master" ;',
        ' originalTapename "" ;',
        ' formatExtension "dpx" ;',
        " EffectBinReferenceProperties 1.0 -1",
        " {",
        f"  masterWidth {int(width)} ;",
        f"  masterHeight {int(height)} ;",
        "  masterAspect 1.000000e+00 ;",
        "  subregionX0 0.000000e+00 ;",
        "  subregionY0 0.000000e+00 ;",
        "  subregionX1 1.000000e+00 ;",
        "  subregionY1 1.000000e+00 ;",
        "  cmsApplied 0 ;",
        "  acesPreviewUnapplied 0 ;",
        " }",
        " EffectNode 1.0 -1",
        " {",
        '  template "clip" ;',
        "  {",
        f'   graphID "{graph_id}" ;',
        '   child "list" ;',
        "   {",
        '    path "-1.Fx" ;',
        *atomic_blocks,
        "   }",
        "  }",
        " }",
        "}",
    ]
    return "\r\n".join(lines) + "\r\n"


def parse_param_layout_configs(text: str, effect_filter: str | None = None) -> dict[str, Any]:
    """Parse Phoenix's `paramLayout.configs` to extract effect names, UI pages, and param IDs."""
    effects: dict[str, dict[str, Any]] = {}
    rx_filter = re.compile(effect_filter, re.IGNORECASE) if effect_filter else None

    for m in re.finditer(r"(?m)^\s*([A-Za-z0-9_.-]+)\s*\r?\n\s*\[(.*?)\r?\n\s*\]", text, flags=re.DOTALL):
        fx_name = m.group(1)
        if rx_filter and not rx_filter.search(fx_name):
            continue
        body = m.group(2)
        pages: list[str] = []
        params: list[str] = []
        actions: list[dict[str, str]] = []
        for line in body.splitlines():
            s = line.strip()
            if pm := re.match(r'^newPage\s+"([^"]+)"', s):
                pages.append(pm.group(1))
            elif pm := re.match(r'^param\s+"([^"]+)"', s):
                params.append(pm.group(1))
            elif am := re.match(r'^actionButton\s+"([^"]+)"\s+"([^"]+)"', s):
                actions.append({"label": am.group(1), "command": am.group(2)})
        effects[fx_name] = {
            "pages": pages,
            "params": params,
            "param_count": len(params),
            "actions": actions,
        }
    return {"effect_count": len(effects), "effects": effects}


def inspect_phoenix_project_local(project_path: str | Path) -> dict[str, Any]:
    """Inspect a Phoenix project folder read-only via SQLite (`Composition.sqldb` & `Source.sqldb`).

    Never launches Phoenix and never modifies any database or lock file.
    """
    folder = Path(project_path)
    if not folder.is_dir():
        return {"ok": False, "error": f"Phoenix project folder not found: {folder}"}

    comp_db = folder / "Composition.sqldb"
    src_db = folder / "Source.sqldb"
    proj_db = folder / "Project.sqldb"
    missing = [name for name, p in [("Project.sqldb", proj_db), ("Composition.sqldb", comp_db)] if not p.is_file()]
    if missing:
        return {"ok": False, "project_path": str(folder), "error": f"Missing required project files: {missing}"}

    compositions: list[dict[str, Any]] = []
    conn = sqlite3.connect(comp_db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)
    try:
        rows = conn.execute(
            "SELECT key, value FROM CompositionDB WHERE key LIKE 'contentFolder%Composition'"
        ).fetchall()
    finally:
        conn.close()

    for key, blob in rows:
        text_val = bytes(blob).decode("utf-8", "replace") if isinstance(blob, (bytes, bytearray, memoryview)) else str(blob)
        name_m = re.search(r'\bcompositionName\s+"([^"]+)"\s*;', text_val)
        if not name_m:
            continue
        rate_m = re.search(r"\bframeRate\s+(\d+)/(\d+)\s*;", text_val)
        mi_m = re.search(r"\bmarkIn\s+(-?\d+)\s*;", text_val)
        mo_m = re.search(r"\bmarkOut\s+(-?\d+)\s*;", text_val)
        fps = (int(rate_m.group(1)) / int(rate_m.group(2))) if rate_m and int(rate_m.group(2)) else None

        expected: int | None = None
        record_in: int | None = None
        if mi_m and mo_m and (int(mo_m.group(1)) - int(mi_m.group(1))) > 0:
            record_in = int(mi_m.group(1))
            expected = int(mo_m.group(1)) - record_in
        else:
            slots = re.split(r"\bTimelineSlot\s+\d+(?:\.\d+)?\s+-?\d+\s*", text_val)[1:]
            video_slots = [s for s in slots if re.search(r"\bslotChannel\s+1\s*;", s)]
            candidates = video_slots or slots or [text_val]
            lengths = [
                (sum(int(v) for v in re.findall(r"\bclipLength\s+(\d+)\s*;", slot)), slot)
                for slot in candidates
            ]
            best_len, best_slot = max(lengths, key=lambda item: item[0])
            if best_len > 0:
                expected = best_len
                filler = re.search(r"\bfillerLength\s+(\d+)\s*;", best_slot)
                record_in = int(filler.group(1)) if filler else 0

        compositions.append(
            {
                "db_key": key,
                "name": name_m.group(1),
                "frame_rate": fps,
                "expected_frames": expected,
                "record_in": record_in,
                "record_out": (record_in + expected - 1) if (record_in is not None and expected) else None,
            }
        )

    source_paths: list[str] = []
    if src_db.is_file():
        sconn = sqlite3.connect(src_db.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)
        try:
            srows = sconn.execute(
                r"SELECT value FROM SourceDB WHERE key LIKE 'contentFolder\Source\%.Source'"
            ).fetchall()
        finally:
            sconn.close()
        seen: set[str] = set()
        for (blob,) in srows:
            text_val = bytes(blob).decode("utf-8", "replace") if isinstance(blob, (bytes, bytearray, memoryview)) else str(blob)
            for m in re.finditer(r'\bfilePath\s+"([^"]+)"\s*;', text_val):
                val = m.group(1).strip()
                if not val:
                    continue
                norm = ntpath.normcase(ntpath.normpath(val))
                if norm not in seen:
                    seen.add(norm)
                    source_paths.append(val)

    locks: list[dict[str, Any]] = []
    for lock_file in sorted(folder.glob("*.lock")):
        owner_file = Path(str(lock_file) + ".owner")
        owner = owner_file.read_text(encoding="utf-8-sig", errors="replace").strip() if owner_file.is_file() else None
        lock_text = lock_file.read_text(encoding="utf-8", errors="replace")
        pid_m = re.search(r"(?i)(?:process\s*id|pid)\s*[:=]?\s*(\d+)", lock_text)
        locks.append(
            {
                "name": lock_file.name,
                "path": str(lock_file),
                "owner": owner,
                "owner_pid": int(pid_m.group(1)) if pid_m else None,
            }
        )

    return {
        "ok": True,
        "project": folder.name,
        "project_path": str(folder),
        "composition_count": len(compositions),
        "compositions": compositions,
        "source_path_count": len(source_paths),
        "source_paths": source_paths,
        "locked": len(locks) > 0,
        "locks": locks,
    }

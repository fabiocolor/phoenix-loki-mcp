"""MCP tool definitions, JSON schemas, annotations, and unified dispatcher."""

from __future__ import annotations

import re
from typing import Any

from . import __version__
from .config import TargetRegistry, TargetSpec
from .loki import (
    LokiClient,
    LokiProtocolError,
    list_preset_files,
    list_watchfolders,
    probe_loki_status,
    set_watchfolder_enabled,
)
from . import loki_ops
from .phoenix import PhoenixClient
from .transport import WindowsTransport


def _schema(
    properties: dict[str, Any],
    *,
    required: list[str] | None = None,
    additional_properties: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": additional_properties,
    }
    if required:
        out["required"] = required
    return out


def _ann(*, read_only: bool = False, destructive: bool = False, idempotent: bool = False) -> dict[str, Any]:
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": True,
    }


# Internal operations used by the script library and the CLI (not listed over MCP).
OPS: list[dict[str, Any]] = [
    # --- Phoenix Finish / Nucoda ---
    {
        "name": "phoenix_discover",
        "description": (
            "Discover installed Filmworkz Phoenix Finish and Nucoda executables, active processes, "
            "licences (product, version, expiry; never keys), and native `--testlock` GUI lock status on a target."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string", "description": "Configured target name, SSH alias (e.g. 'grade-ws1'), or 'local'."},
                "check_lock": {"type": "boolean", "default": True, "description": "Run native `--testlock` probe (cleans leaked FW2026.1 child PIDs)."},
                "lock_timeout": {"type": "integer", "default": 20, "minimum": 5, "maximum": 120},
            }
        ),
    },
    {
        "name": "phoenix_workspace",
        "description": (
            "Zero-launch inspection of Phoenix/Nucoda installation roots: `users` profiles, `notes` bins, "
            "`ocio_luts` (ACES 1.3/2.0 OCIO v2 configs, Dolby LUTs, CMS), `format_specs`, `effect_schema` "
            "(parses `paramLayout.configs` for exact DVO/effect parameter IDs), and `logs` (latest log tail + minidumps)."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["users", "notes", "ocio_luts", "format_specs", "effect_schema", "logs"],
                },
                "app": {"type": "string", "enum": ["phoenix", "nucoda"], "default": "phoenix"},
                "version_folder": {"type": "string", "description": "Optional version folder (e.g. 'FW2026_3', 'FW2025_4')."},
                "effect_filter": {"type": "string", "description": "Optional regex filter for kind='effect_schema'."},
                "tail_lines": {"type": "integer", "default": 80, "minimum": 10, "maximum": 500},
            },
            required=["kind"],
        ),
    },
    {
        "name": "phoenix_list",
        "description": (
            "List Phoenix projects, compositions in a project, clips, tracks, HUD burn-ins, "
            "or installed DVO/OFX effects & parameter IDs (`--effect-ids [param-ids]`)."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string", "description": "Target name, SSH alias, or 'local'."},
                "kind": {
                    "type": "string",
                    "enum": ["projects", "compositions", "clips", "tracks", "huds", "effects", "effect_params"],
                    "description": "What to list.",
                },
                "project": {"type": "string", "description": "Required for compositions, clips, tracks."},
                "composition": {"type": "string", "description": "Required for tracks."},
                "track_type": {"type": "string", "enum": ["video", "audio"], "default": "video"},
                "filter_regex": {"type": "string", "description": "Optional case-insensitive regex to filter output lines."},
                "show_associated_clips": {"type": "boolean", "default": False},
                "user": {"type": "string", "description": "Phoenix user profile (defaults to target config or 'Default')."},
                "phoenix_version": {"type": "string", "description": "Optional version override (e.g. '2025.4', '2026.3')."},
                "preferred_app": {"type": "string", "enum": ["phoenix", "nucoda"], "default": "phoenix"},
                "timeout": {"type": "integer", "default": 90, "minimum": 10, "maximum": 600},
            },
            required=["kind"],
        ),
    },
    {
        "name": "phoenix_inspect_project",
        "description": (
            "Zero-launch read-only inspection of a Phoenix project directory (`Composition.sqldb`, `Source.sqldb`, "
            "`*.lock` / `*.lock.owner`). Returns compositions, frame rates, exact frame counts, record ranges, "
            "referenced source media paths (with optional reachability check), and lock owners without launching Phoenix."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "project_path": {"type": "string", "description": "Local, UNC, or target-host path to the Phoenix project folder."},
                "target": {"type": "string", "description": "Target host when project_path is remote."},
                "probe_sources": {"type": "boolean", "default": False, "description": "Test whether each referenced source media file exists on the host."},
            },
            required=["project_path"],
        ),
    },
    {
        "name": "phoenix_paint",
        "description": (
            "Paint mattes in a Phoenix project, straight from its databases (Phoenix is not launched). `read` lists the "
            "painted frames per clip and effect layer with brush strokes and soft rectangles. `write` adds Matte Paint "
            "brush strokes and soft rectangles to an effect layer of a closed project: both databases are backed up, "
            "changed in one transaction and read back. `restore` undoes one write. Writing is refused while Phoenix "
            "runs on the machine or another machine holds the project's lock."
        ),
        "annotations": _ann(read_only=False, destructive=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {"type": "string", "enum": ["read", "write", "restore"]},
                "project_path": {"type": "string", "description": "Project folder holding Effect.sqldb and AuxParam.sqldb."},
                "composition": {"type": "string", "description": "Composition name; optional when the project has one."},
                "record_in": {"type": "integer"},
                "record_out": {"type": "integer"},
                "include_points": {"type": "boolean", "default": False},
                "include_unpainted": {"type": "boolean", "default": False},
                "max_frames": {"type": "integer", "default": 200},
                "width": {"type": "number", "description": "Picture width: with height, points are pixels from the top-left corner."},
                "height": {"type": "number"},
                "strokes": {"type": "array", "items": {"type": "object"},
                            "description": "write: [{frame, points: [[x, y], ...], brush_size, softness}]"},
                "rectangles": {"type": "array", "items": {"type": "object"},
                               "description": "write: [{frame, left, top, right, bottom}], same coordinates as the points"},
                "brush_size": {"type": "number", "description": "Brush diameter in picture pixels, for strokes that give none."},
                "softness": {"type": "number", "description": "0 (hard edge) to 1; omitted = Phoenix's default."},
                "layer": {"type": ["string", "integer"], "description": "Effect layer name or number when a clip has several."},
                "slot": {"type": "integer", "default": 0, "description": "Timeline slot (video track), 0 is the first."},
                "mode": {"type": "string", "enum": ["add", "replace", "clear"], "default": "add"},
                "backup_dir": {"type": "string"},
                "backup": {"type": "string", "description": "restore: the backup folder a write reported."},
                "force": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
            },
            required=["action"],
        ),
    },
    {
        "name": "phoenix_project",
        "description": (
            "Manage Phoenix project lifecycle headlessly: `attach` (optional `--remove-cache`), `detach`, "
            "`create_from_media` (auto-generates single/multi-output & proxy `--format-spec` and splices source media), "
            "or guarded `remove_project` / `remove_composition` / `remove_clip`."
        ),
        "annotations": _ann(read_only=False, destructive=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["attach", "detach", "create_from_media", "remove_project", "remove_composition", "remove_clip"],
                },
                "project": {"type": "string"},
                "project_path": {"type": "string", "description": "Required for action='attach'."},
                "composition": {"type": "string"},
                "clip": {"type": "string"},
                "remove_cache": {"type": "boolean", "default": False},
                "source_media": {"type": "string", "description": "Source media path for create_from_media."},
                "width": {"type": "integer", "default": 2048},
                "height": {"type": "integer", "default": 1556},
                "fps": {"type": "number", "default": 24},
                "bit_depth": {"type": "integer", "enum": [8, 10, 12, 16], "default": 10},
                "color_scaling": {"type": "string", "default": "filmlog"},
                "output_clip": {"type": "boolean"},
                "extra_outputs": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
                "extra_source_scales": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
                "source_in": {"type": "integer", "default": 0},
                "length": {"type": "integer"},
                "confirm": {"type": "boolean", "default": False, "description": "Required True for remove_* actions."},
                "dry_run": {"type": "boolean", "default": False},
                "user": {"type": "string"},
                "phoenix_version": {"type": "string"},
                "timeout": {"type": "integer", "default": 180},
            },
            required=["action"],
        ),
    },
    {
        "name": "phoenix_media",
        "description": (
            "Automate Phoenix media ingest, EDL/AAF import & export, capture/conform, timeline splicing/overwriting "
            "(including `--set-note` to apply `.note` effect stacks), grade-preserving source replacement, and track management."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": [
                        "import_clip", "import_movie", "import_folder", "reload_metadata",
                        "import_edl", "export_edl", "capture", "conform",
                        "splice", "overwrite", "splice_adjust", "overwrite_adjust",
                        "add_version", "replace_source",
                        "add_track", "rename_track", "toggle_lock", "toggle_monitor", "move_track", "delete_track",
                    ],
                },
                "project": {"type": "string"},
                "composition": {"type": "string"},
                "path": {"type": "string", "description": "Media, folder, or EDL/AAF file path."},
                "track": {"type": "string", "description": "Track specifier like 'V1', 'V2', 'A1'."},
                "track_name": {"type": "string"},
                "track_type": {"type": "string", "enum": ["video", "audio"]},
                "track_index": {"type": "integer"},
                "source_in": {"type": "integer"},
                "record_in": {"type": "integer"},
                "length": {"type": "integer"},
                "set_note": {"type": "string", "description": "Apply saved Phoenix `.note` stack on splice/overwrite."},
                "clip_name": {"type": "string"},
                "description": {"type": "string"},
                "library_folder": {"type": "string"},
                "filter_format": {"type": "string"},
                "filter_res": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                "splice_order": {"type": "string", "enum": ["file", "timecode"]},
                "force_import": {"type": "boolean", "default": False},
                "edl_mode": {"type": "string", "enum": ["new", "add", "mark"], "default": "new"},
                "autoconform": {"type": "boolean", "default": False},
                "import_material": {"type": "boolean", "default": False},
                "conform_material": {"type": "boolean", "default": False},
                "merge_from": {"type": "string"},
                "match": {"type": "array", "items": {"type": "string", "enum": ["source", "record", "clip"]}},
                "lut_layers": {"type": "boolean", "default": False},
                "cdl_layers": {"type": "boolean", "default": False},
                "import_bookmarks": {"type": "boolean", "default": False},
                "use_frame_numbers": {"type": "boolean", "default": False},
                "handle_length": {"type": "integer"},
                "exact_timecode": {"type": "boolean", "default": False},
                "match_name": {"type": "boolean"},
                "dry_run": {"type": "boolean", "default": False},
                "user": {"type": "string"},
                "phoenix_version": {"type": "string"},
                "timeout": {"type": "integer", "default": 300},
            },
            required=["action", "project"],
        ),
    },
    {
        "name": "phoenix_composition",
        "description": (
            "Save/load/inspect `.comp` & `.note` files, chain/inject DVO or OFX effects (`inject_effect`), edit parameters "
            "in-place (`update_params`), author standalone `.note` effect presets (`create_note`), run `--scene-detect`, "
            "or generate proxies (`generate_proxies` with optional `--range` and `--clip-name`)."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": [
                        "save_comp", "load_comp", "inspect_comp", "inject_effect",
                        "update_params", "create_note", "scene_detect", "generate_proxies",
                    ],
                },
                "project": {"type": "string"},
                "composition": {"type": "string"},
                "comp_path": {"type": "string", "description": "Input/target `.comp` or `.note` path."},
                "output_comp_path": {"type": "string", "description": "Destination `.comp` or `.note` path."},
                "effect_type": {"type": "string", "description": "Phoenix effect typeID (e.g. 'DvoFrameLock', 'DvoDust2', or OFX ID)."},
                "gui_name": {"type": "string", "description": "Display name for injected effect."},
                "effect_version": {"type": "string", "description": "e.g. \"3 0\"; omitted = looked up from the installed app's effect list"},
                "new_composition_name": {"type": "string"},
                "params": {
                    "type": "object",
                    "description": "Map of param_id -> scalar or {'type': 'Float'|'Bool'|'Enum'|'Int'|'String', 'value': ...}.",
                    "additionalProperties": True,
                },
                "roi": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Optional gRectROI inset fractions [left, top, right, bottom].",
                },
                "clip_index": {"type": "integer", "default": 0, "minimum": 0},
                "effect_index": {"type": "integer", "default": 0, "minimum": 0},
                "regenerate_auid": {"type": "boolean", "default": True},
                "as_layer": {"type": "boolean", "default": False,
                             "description": "inject_effect: put the effect in a new effect layer of the clip. A layer has its own mattes, "
                                            "so Matte Paint (phoenix_paint) can then keep the effect off parts of the picture."},
                "layer_name": {"type": "string", "description": "Name of the new layer; default is the effect's name."},
                "load_after_inject": {"type": "boolean", "default": False},
                "note_name": {"type": "string", "description": "Preset name for create_note."},
                "note_effects": {
                    "type": "array",
                    "description": "List of effect specs ({effect_type, gui_name, effect_version, params, roi}) for create_note.",
                    "items": {"type": "object", "additionalProperties": True},
                },
                "note_description": {"type": "string", "default": ""},
                "width": {"type": "integer", "default": 2048},
                "height": {"type": "integer", "default": 1556},
                "fps": {"type": "number", "default": 24.0},
                "sensitivity": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "fields": {"type": "boolean", "default": False},
                "apply_effects": {"type": "boolean", "default": False},
                "clip_name": {"type": "string"},
                "frame_range": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 2},
                "length": {"type": "integer"},
                "dry_run": {"type": "boolean", "default": False},
                "user": {"type": "string"},
                "phoenix_version": {"type": "string"},
                "timeout": {"type": "integer", "default": 300},
            },
            required=["action"],
        ),
    },
    {
        "name": "phoenix_render",
        "description": (
            "Render Phoenix output caches (`render_output`), run hardened log-DPX exports (`export_dpx` with optional "
            "`staged=True` staging, auto-heal up to N isolated bad frames, and atomic promotion), or general media/audio "
            "exports (`export_media`). Defaults to `dry_run=True`."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {"type": "string", "enum": ["render_output", "export_dpx", "export_media"]},
                "project": {"type": "string"},
                "composition": {"type": "string"},
                "output_root": {"type": "string", "description": "Parent directory for export_dpx (creates <output_root>/<composition>)."},
                "export_path": {"type": "string", "description": "Full output path template for export_media."},
                "bit_depth": {"type": "integer", "enum": [10, 16], "default": 16},
                "padding": {"type": "integer", "enum": [6, 7, 8], "default": 7},
                "record_in": {"type": "integer"},
                "length": {"type": "integer"},
                "output_format": {"type": "string"},
                "export_format": {"type": "string"},
                "export_mode": {"type": "string", "enum": ["single", "multi"], "default": "single"},
                "multi_mode": {"type": "string", "enum": ["visible-src", "tracks-src", "visible-rec", "tracks-rec"]},
                "export_handles": {"type": "integer"},
                "smpte_level_clip": {"type": "boolean"},
                "scale_colour": {"type": "string", "enum": ["smpte2cgr", "cgr2smpte"]},
                "video_codec": {"type": "string"},
                "audio_codec": {"type": "string"},
                "use_quicktime": {"type": "boolean", "default": False},
                "export_audio": {
                    "type": "object",
                    "description": "Audio export options: {bits, channels, files, retime, audio_only}.",
                    "properties": {
                        "bits": {"type": "integer", "enum": [16, 24]},
                        "channels": {"type": "integer", "enum": [1, 2, 4, 6, 8]},
                        "files": {"type": "integer", "enum": [1, 2]},
                        "retime": {"type": "number"},
                        "audio_only": {"type": "boolean"},
                    },
                },
                "burn_in": {"type": "string"},
                "render_all_frames": {"type": "boolean", "default": False},
                "allow_existing": {"type": "boolean", "default": False},
                "staged": {"type": "boolean", "default": False, "description": "Export to staging, verify + auto-heal, then atomically promote."},
                "auto_heal_max_frames": {"type": "integer", "default": 8, "minimum": 0, "maximum": 32},
                "verify_after_export": {"type": "boolean", "default": True},
                "ofx_plugin_path": {"type": "string", "description": "Optional directory prepended to OFX_PLUGIN_PATH."},
                "dry_run": {"type": "boolean", "default": True},
                "user": {"type": "string"},
                "phoenix_version": {"type": "string"},
                "timeout": {"type": "integer", "default": 1800},
            },
            required=["action", "project", "composition"],
        ),
    },
    {
        "name": "phoenix_auto_fix",
        "description": (
            "Phoenix Finish 2026.4+ defect analysis. Reports measurements and recommended DVOs by default. "
            "apply=true changes the project's clip effect stacks. Use dry_run=true to preview the command."
        ),
        "annotations": _ann(read_only=False, destructive=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "project": {"type": "string"},
                "composition": {"type": "string"},
                "apply": {"type": "boolean", "default": False},
                "source": {"type": "boolean", "default": False},
                "record_in": {"type": "integer"},
                "length": {"type": "integer", "minimum": 1},
                "dry_run": {"type": "boolean", "default": False},
                "user": {"type": "string"},
                "phoenix_version": {"type": "string"},
                "timeout": {"type": "integer", "default": 1800},
            },
            required=["project", "composition"],
        ),
    },
    {
        "name": "phoenix_batch",
        "description": (
            "Execute a sequence of Phoenix CLI commands in a single Phoenix process startup via `--batch-file` "
            "(any full CLI lines), `--ops-file` (splice/overwrite/add-version/replace-source rows), or `--export-batch` "
            "(mode=export, Phoenix Finish 2026.4+). Defaults to `dry_run=True`."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "commands": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "mode": {"type": "string", "enum": ["batch", "ops", "export"], "default": "batch"},
                "project": {"type": "string", "description": "Required for mode='ops' or mode='export'."},
                "composition": {"type": "string", "description": "Required for mode='ops'."},
                "dry_run": {"type": "boolean", "default": True},
                "user": {"type": "string"},
                "phoenix_version": {"type": "string"},
                "ofx_plugin_path": {"type": "string"},
                "timeout": {"type": "integer", "default": 1800},
            },
            required=["commands"],
        ),
    },
    {
        "name": "phoenix_verify_dpx",
        "description": (
            "Verify a Phoenix or Loki DPX output folder: checks SDPX/XPDS magic, declared vs actual bytes, resolution, "
            "bit depth, log tags (3/3), numeric padding, Nucoda private frame offset, BCD timecode vs FPS, contiguous range, "
            "and Loki `(0)` collision-prefixed files."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "folder": {"type": "string", "description": "Local/mounted or remote target path to the DPX folder."},
                "target": {"type": "string", "description": "Target host if folder is not mounted locally."},
                "expected_bit_depth": {"type": "integer", "enum": [8, 10, 12, 16]},
                "expected_padding": {"type": "integer", "default": 7, "minimum": 1, "maximum": 12},
                "expected_first_frame": {"type": "integer"},
                "expected_count": {"type": "integer"},
                "require_log": {"type": "boolean", "default": True},
                "check_private_frame": {"type": "boolean", "default": True},
                "check_timecode": {"type": "boolean", "default": True},
                "ignore_collision_prefixed": {"type": "boolean", "default": False},
                "name_prefix": {"type": "string", "default": "", "description": "Fixed filename prefix before the frame number, e.g. 'SYN_' for SYN_0000000.dpx (Loki keeps the source prefix)."},
            },
            required=["folder"],
        ),
    },
    # --- Filmworkz Loki ---
    {
        "name": "loki_status",
        "description": (
            "Probe Filmworkz Loki health: WebSocket API (9092), HTTP Web UI (8085), node TCP (8081), "
            "queue summary counts, and parsed host process, `serverConfig.json`, `nodeConfig.json`, and SMB share mapping state."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string", "description": "Target name, SSH alias, or ws://host:9092 URL."},
                "include_host_details": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 8.0},
            }
        ),
    },
    {
        "name": "loki_presets",
        "description": (
            "Query deployed Filmworkz Loki presets via WebSocket `GetPresets` (with optional `fallback_disk=True` "
            "to inspect `C:\\Loki 2.0\\root\\presets` when Loki services are stopped)."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "search": {"type": "string", "description": "Optional case-insensitive filter string."},
                "fallback_disk": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 10.0},
            }
        ),
    },
    {
        "name": "loki_queue",
        "description": "Inspect Loki queues (`queued`, `in_progress`, `completed`, `failed`, or `all`) via WebSocket.",
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "queue": {"type": "string", "enum": ["queued", "in_progress", "completed", "failed", "all"], "default": "all"},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
                "search": {"type": "string"},
                "timeout": {"type": "number", "default": 10.0},
            }
        ),
    },
    {
        "name": "loki_job_status",
        "description": "Fetch live status of a single Loki job via WebSocket `GetJobStatus`.",
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "job_id": {"type": "string"},
                "status_level": {"type": "string", "enum": ["statusOnly", "statusBasic", "statusFull"], "default": "statusBasic"},
                "timeout": {"type": "number", "default": 10.0},
            },
            required=["job_id"],
        ),
    },
    {
        "name": "loki_wait_job",
        "description": "Wait with bounded polling until a Loki job reaches a terminal state (`Completed`, `Failed`, `Cancelled`).",
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "job_id": {"type": "string"},
                "status_level": {"type": "string", "enum": ["statusOnly", "statusBasic", "statusFull"], "default": "statusBasic"},
                "poll_interval": {"type": "number", "default": 3.0, "minimum": 0.5, "maximum": 60.0},
                "timeout_seconds": {"type": "number", "default": 600.0, "minimum": 1.0, "maximum": 86400.0},
            },
            required=["job_id"],
        ),
    },
    {
        "name": "loki_render_preset",
        "description": (
            "Submit a single job or a batch of jobs to Loki via WebSocket `RenderPreset`. "
            "Defaults to `dry_run=True` to preview wire payloads and optionally verify preset IDs first."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "source": {"type": "string", "description": "Single-job source file or sequence path."},
                "output": {"type": "string", "description": "Single-job output path."},
                "preset_id": {"type": "string", "description": "Single-job Loki preset ID."},
                "priority": {"type": "integer", "default": 50, "minimum": 0, "maximum": 100},
                "in_position": {"type": "string", "description": "Optional inclusive start timecode HH:MM:SS:FF in the source's timecode (partial render)."},
                "out_position": {"type": "string", "description": "Optional inclusive end timecode HH:MM:SS:FF."},
                "jobs": {
                    "type": "array",
                    "description": "Optional batch list of {source, output, preset_id, priority} objects.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "source": {"type": "string"},
                            "output": {"type": "string"},
                            "preset_id": {"type": "string"},
                            "priority": {"type": "integer", "default": 50, "minimum": 0, "maximum": 100},
                            "in_position": {"type": "string"},
                            "out_position": {"type": "string"},
                        },
                        "required": ["source", "output", "preset_id"],
                    },
                },
                "verify_preset": {"type": "boolean", "default": True},
                "dry_run": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 15.0},
            }
        ),
    },
    {
        "name": "loki_manage_job",
        "description": (
            "Manage one exact Loki job: `cancel` (`CancelJob`) or `change_priority` (`ChangeJobPriority`; higher runs "
            "first). Cancelling a job that never reached a node can take longer than usual. "
            "Global `CancelAllJobs` is intentionally blocked."
        ),
        "annotations": _ann(read_only=False, destructive=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {"type": "string", "enum": ["cancel", "change_priority"]},
                "job_id": {"type": "string"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 100, "description": "Required for change_priority."},
                "timeout": {"type": "number", "default": 30.0},
            },
            required=["action", "job_id"],
        ),
    },
    {
        "name": "loki_watchfolders",
        "description": (
            "Manage Loki watchfolders through the Loki API (no service restart needed): `list`, `get`, `create`, "
            "`update` (only the fields you pass change), `enable`, `disable`, `delete`. Create/update check that the "
            "preset exists, folders are set, no other watchfolder watches the same folder, and that output/move folders "
            "are not inside a recursive source. Changes default to dry_run=true and keep a local JSON backup. "
            "`backend=disk` lists or toggles the JSON files directly when Loki is stopped."
        ),
        "annotations": _ann(read_only=False, destructive=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {"type": "string", "enum": ["list", "get", "create", "update", "enable", "disable", "delete", "set_enabled"], "default": "list"},
                "backend": {"type": "string", "enum": ["api", "disk", "auto"], "default": "auto"},
                "id": {"type": "string", "description": "Watchfolder id (also accepted as watchfolder_name)."},
                "watchfolder_name": {"type": "string"},
                "source_folder": {"type": "string"},
                "output_folder": {"type": "string"},
                "preset_id": {"type": "string"},
                "move_folder": {"type": "string", "description": "Where Loki moves sources after success (optional)."},
                "move_fail_folder": {"type": "string", "description": "Where Loki moves sources after failure (optional)."},
                "append_name": {"type": "string", "description": "Text appended to output names."},
                "job_priority": {"type": "integer", "minimum": 0, "maximum": 100},
                "recursive": {"type": "boolean", "description": "Also process subfolders."},
                "enabled": {"type": "boolean"},
                "dry_run": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 15.0},
            }
        ),
    },
    {
        "name": "loki_presets_manage",
        "description": (
            "Create, edit, copy, check and delete Loki presets. Actions: `list` (full preset bodies), `get`, `validate`, "
            "`create`, `update`, `clone`, `delete`. Build a preset from friendly fields: `effects` "
            "[{effect: 'DVO Dust' or 'ASC3', params: {'basicMode.mode': 'Heavy'}}] and `export_format` "
            "('dpx/Nucoda', 'exr', 'mov', ...) with `export_params` ({'depth': '16 bit RGB'}); every effect, parameter, "
            "range, choice and export option is checked against this Loki's own catalogue. Or pass a raw `preset` body. "
            "`check_source` compares frame padding with a real source (wrong padding gives wrong output names). "
            "`update` changes only what you pass. Delete refuses while a watchfolder or queued job uses the preset. "
            "Changes default to dry_run=true and keep a local JSON backup."
        ),
        "annotations": _ann(read_only=False, destructive=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {"type": "string", "enum": ["list", "get", "validate", "create", "update", "clone", "delete"], "default": "list"},
                "name": {"type": "string"},
                "source_name": {"type": "string", "description": "For clone: the preset to copy."},
                "search": {"type": "string"},
                "effects": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "effect": {"type": "string", "description": "Effect id or name, e.g. 'DVO Dust', 'Dry Clean', 'ASC3'."},
                            "params": {"type": "object", "description": "Parameter id (or display name) -> value."},
                            "normalize": {"type": "boolean", "default": False},
                        },
                        "required": ["effect"],
                    },
                },
                "export_format": {"type": "string", "description": "exportFormatId, container or codec name (default dpx/Nucoda)."},
                "export_params": {"type": "object", "description": "Export parameter id -> value; unspecified ones take Loki's defaults."},
                "frame_padding": {"type": "integer", "minimum": 1, "maximum": 12},
                "same_as_source": {"type": "boolean"},
                "scene_detect": {"type": "boolean"},
                "output_start_timecode": {"type": "string"},
                "preset": {"type": "object", "description": "Raw Loki preset body (advanced; bypasses the builder)."},
                "check_source": {"type": "string", "description": "Source sequence to check frame padding against, e.g. D:\\shots\\A_[0000000-0001000].dpx"},
                "force": {"type": "boolean", "default": False, "description": "Delete even if still referenced."},
                "dry_run": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 20.0},
            }
        ),
    },
    {
        "name": "loki_inspect",
        "description": (
            "Read-only Loki catalogue and browsing: `server` (version, connected nodes with their paths and render "
            "threads, drives), `effects` (DVO/OFX effects with licence state and, with include_params, every parameter, "
            "type, range and choice), `export_formats` (containers, codecs and their options for a given picture size), "
            "`source` (Loki's view of a clip or sequence: size, bit depth, fps, frame range, start timecode; pass a folder "
            "to list the sequences in it), `browse` (folders and sequences as Loki sees them)."
        ),
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "what": {"type": "string", "enum": ["server", "effects", "export_formats", "source", "browse"], "default": "server"},
                "path": {"type": "string", "description": "For source/browse."},
                "search": {"type": "string"},
                "include_params": {"type": "boolean", "default": False},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "framerate": {"type": "number"},
                "pixel_data_type": {"type": "integer", "description": "1=8bit 2=16bit 3=half 5=float 6=10bit"},
                "pixel_format_type": {"type": "integer", "description": "1=A 2=RGB 3=RGBA"},
                "scan_type": {"type": "integer", "description": "0=progressive"},
                "timeout": {"type": "number", "default": 30.0},
            }
        ),
    },
    {
        "name": "loki_preflight",
        "description": (
            "Check Loki render jobs before queueing, without changing anything: render nodes connected, preset exists, "
            "its effects licensed, output is a full file name, Loki can read the source, preset frame padding matches the "
            "source, source frames all present, no output frames already there (Loki would write '(0)' duplicates), and "
            "free disk space with a safety margin. Returns go/no-go per job. With submit=true and a clean result it "
            "queues the jobs."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "source": {"type": "string"},
                "output": {"type": "string"},
                "preset_id": {"type": "string"},
                "priority": {"type": "integer", "default": 50, "minimum": 0, "maximum": 100},
                "in_position": {"type": "string"},
                "out_position": {"type": "string"},
                "jobs": {"type": "array", "items": {"type": "object"}, "description": "Batch of {source, output, preset_id, priority, in_position, out_position}."},
                "check_filesystem": {"type": "boolean", "default": True, "description": "List source/output folders (locally or over SSH) for gaps, collisions and free space."},
                "free_space_margin": {"type": "number", "default": 0.27, "minimum": 0, "maximum": 5},
                "submit": {"type": "boolean", "default": False, "description": "Queue the jobs if every check passes."},
                "timeout": {"type": "number", "default": 30.0},
            }
        ),
    },
    {
        "name": "loki_audit",
        "description": (
            "Audit Loki output against its source, frame by frame: missing frames and gaps, zero-byte or truncated "
            "files, unreadable DPX, size/bit-depth mismatches, '(0)' duplicate files from requeues, wrong frame padding, "
            "stray files, and frames missing in the source itself. Reads the files directly (Loki's own listing hides "
            "gaps), locally or on the Loki host over SSH. Builds recovery jobs that re-render only the missing or broken "
            "ranges (by source timecode) into a new timestamped folder under <output>\\_loki_recovery; submit_recovery=true queues them. "
            "Pass one source/output pair or `pairs` for a whole batch. action=promote puts checked recovery frames "
            "(from recovery_folder) into the output: frames they replace and '(0)' duplicates are moved into "
            "<recovery_folder>\\replaced, nothing is deleted; dry_run=true previews; it re-audits afterwards."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "action": {"type": "string", "enum": ["audit", "promote"], "default": "audit"},
                "source": {"type": "string", "description": "Source sequence: folder\\name[first-last].ext"},
                "output": {"type": "string", "description": "Output folder, or the full output file name used for the job (folder\\NAME_.dpx)."},
                "pairs": {"type": "array", "items": {"type": "object"}, "description": "Batch of {source, output, output_prefix?}."},
                "output_prefix": {"type": "string", "description": "Output name before the frame number (default: from output file name, else the source prefix)."},
                "expected_padding": {"type": "integer", "minimum": 1, "maximum": 12},
                "expected_bit_depth": {"type": "integer", "enum": [8, 10, 12, 16]},
                "read_headers": {"type": "boolean", "default": True},
                "preset_id": {"type": "string", "description": "Preset for recovery jobs (needed to build them)."},
                "recovery_folder": {"type": "string", "description": "Where recovery renders go (default: <output>\\_loki_recovery)."},
                "recovery_priority": {"type": "integer", "default": 60, "minimum": 0, "maximum": 100},
                "submit_recovery": {"type": "boolean", "default": False},
                "move_collisions": {"type": "boolean", "default": True, "description": "promote: also move '(0)' duplicates aside."},
                "dry_run": {"type": "boolean", "default": True, "description": "promote only."},
                "timeout": {"type": "number", "default": 30.0},
            }
        ),
    },
    {
        "name": "loki_node_settings",
        "description": (
            "Read or change one Loki render node's settings: render frame/tile/DVO threads, image memory pool (MB), and "
            "default output/cache paths. Without new values it only reads. Changes default to dry_run=true."
        ),
        "annotations": _ann(read_only=False, destructive=False),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "node_id": {"type": "string", "description": "Node id from loki_inspect what=server (optional with one node)."},
                "render_frame_threads": {"type": "integer", "minimum": 1},
                "render_tile_threads": {"type": "integer", "minimum": 1},
                "render_dvo_threads": {"type": "integer", "minimum": 1},
                "image_memory_pool": {"type": "integer", "minimum": 256},
                "output_path": {"type": "string"},
                "cache_path": {"type": "string"},
                "dry_run": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 15.0},
            }
        ),
    },
    # --- Registry, Guides & Diagnostics ---
    {
        "name": "targets_manage",
        "description": (
            "List, add/update, remove, or test reachability of configured Phoenix/Loki targets "
            "(no credentials stored: it uses SSH aliases and LAN or VPN URLs)."
        ),
        "annotations": _ann(read_only=False, idempotent=True),
        "inputSchema": _schema(
            {
                "action": {"type": "string", "enum": ["list", "upsert", "remove", "probe"], "default": "list"},
                "name": {"type": "string"},
                "transport": {"type": "string", "enum": ["ssh", "local"], "default": "ssh"},
                "ssh_host": {"type": "string"},
                "phoenix_version": {"type": "string"},
                "phoenix_path": {"type": "string"},
                "phoenix_user": {"type": "string", "default": "Default"},
                "preferred_app": {"type": "string", "enum": ["phoenix", "nucoda"], "default": "phoenix"},
                "backend": {"type": "string", "enum": ["auto", "python", "powershell"], "default": "auto"},
                "loki_url": {"type": "string"},
                "loki_ui_url": {"type": "string"},
                "loki_root": {"type": "string", "default": r"C:\Loki 2.0\root"},
                "notes": {"type": "string"},
                "set_default": {"type": "boolean", "default": False},
            }
        ),
    },
    {
        "name": "phoenix_loki_doctor",
        "description": "Run a combined read-only health check across target reachability, Phoenix CLI/locks, and Loki ports/API.",
        "annotations": _ann(read_only=True, idempotent=True),
        "inputSchema": _schema(
            {
                "target": {"type": "string"},
                "check_phoenix": {"type": "boolean", "default": True},
                "check_loki": {"type": "boolean", "default": True},
            }
        ),
    },
]


_SEQ_EXTS = ("dpx", "exr", "tif", "tiff", "cin")
_PATTERN_RX = re.compile(r"%0?\d*d|#+|\[\d+-\d+\]")


def first_frame_path(spec: TargetSpec, path: str) -> str:
    """Phoenix's --splice wants the first frame FILE of an image sequence; it finds the range itself.

    A folder or a pattern (%07d, ####, [86400-86429]) is turned into that file by listing the folder on the
    target. Anything else (a movie file, a single frame) is returned unchanged.
    """
    sep = "\\" if "\\" in path or ":" in path[:3] else "/"
    trimmed = path.rstrip("\\/")
    cut = max(trimmed.rfind("\\"), trimmed.rfind("/"))
    folder, leaf = trimmed[:cut], trimmed[cut + 1:]
    ext = leaf.rsplit(".", 1)[-1].lower() if "." in leaf else ""
    if ext in _SEQ_EXTS and _PATTERN_RX.search(leaf):
        prefix = _PATTERN_RX.split(leaf, 1)[0]
        exts = (ext,)
    elif not ext:
        folder, prefix, exts = trimmed, "", _SEQ_EXTS
    else:
        return path
    for e in exts:
        try:
            rows = loki_ops.scan_folder(spec, folder, ext=e, read_headers=False).get("rows", [])
        except Exception:
            continue
        names = sorted(str(r[0]) for r in rows if not str(r[0]).startswith("(") and str(r[0]).startswith(prefix))
        if names:
            return folder + sep + names[0]
    return path


def dpx_frame_size(spec: TargetSpec, path: str) -> tuple[int, int] | None:
    """Width and height from a DPX file's header, so a new project matches its source instead of
    defaulting to 2048x1556 (where Phoenix 2026.x places a smaller source unscaled in a corner)."""
    if not path.lower().endswith(".dpx"):
        return None
    cut = max(path.rfind("\\"), path.rfind("/"))
    folder, name = path[:cut], path[cut + 1:]
    try:
        rows = loki_ops.scan_folder(spec, folder, read_headers=True).get("rows", [])
    except Exception:
        return None
    for row in rows:
        if str(row[0]) == name and isinstance(row[2], list) and len(row[2]) > 3 and row[2][0]:
            w, h = int(row[2][2]), int(row[2][3])
            return (w, h) if w > 0 and h > 0 else None
    return None


class ToolDispatcher:
    """Routes MCP and CLI calls to Phoenix, Loki, and Registry implementations."""

    def __init__(self, registry: TargetRegistry | None = None):
        self.registry = registry or TargetRegistry()

    def phoenix_cli(self, target: str | None, arguments: list[str], *, timeout: int = 180,
                    require_unlocked: bool = True, include_user_flag: bool = True) -> dict[str, Any]:
        """One raw Phoenix command line (guards in PhoenixClient._run_cli still apply)."""
        spec = self.registry.resolve(target)
        return PhoenixClient(spec)._run_cli(arguments, timeout=timeout, require_unlocked=require_unlocked,
                                             include_user_flag=include_user_flag)

    def loki_command(self, target: str | None, name: str, data: dict[str, Any] | None = None, *,
                     node_id: str | None = None, timeout: float = 30.0) -> dict[str, Any]:
        """One raw Loki command; only commands tested here are accepted, CancelAllJobs/ClearJobLogs never."""
        spec = self.registry.resolve(target)
        resp = self._loki_client(spec, timeout=timeout).request(name, data, node_id=node_id)
        return {"ok": True, "command": name, **resp}

    def _loki_client(self, target_spec: TargetSpec, timeout: float = 10.0) -> LokiClient:
        ws_url = target_spec.loki_url or f"ws://{target_spec.ssh_host or target_spec.name}:9092"
        return LokiClient(ws_url, timeout=timeout)

    def dispatch(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(args or {})

        if name == "targets_manage":
            action = params.get("action", "list")
            if action == "list":
                all_targets = self.registry.load_all()
                return {
                    "ok": True,
                    "config_path": str(self.registry.config_path),
                    "default_target": self.registry.get_default_name(),
                    "targets": {k: v.to_dict() for k, v in all_targets.items()},
                }
            if action == "upsert":
                tname = params.get("name")
                if not tname:
                    raise ValueError("name is required for targets_manage(action='upsert')")
                spec = TargetSpec(
                    name=tname,
                    transport=params.get("transport", "ssh"),
                    ssh_host=params.get("ssh_host") or (tname if params.get("transport", "ssh") == "ssh" else None),
                    phoenix_version=params.get("phoenix_version"),
                    phoenix_path=params.get("phoenix_path"),
                    phoenix_user=params.get("phoenix_user", "Default"),
                    preferred_app=params.get("preferred_app", "phoenix"),
                    backend=params.get("backend", "auto"),
                    loki_url=params.get("loki_url"),
                    loki_ui_url=params.get("loki_ui_url"),
                    loki_root=params.get("loki_root", r"C:\Loki 2.0\root"),
                    notes=params.get("notes", ""),
                )
                saved = self.registry.upsert(spec, set_default=bool(params.get("set_default", False)))
                return {"ok": True, "saved": spec.to_dict(), "default_target": saved.get("default_target")}
            if action == "remove":
                tname = params.get("name")
                if not tname:
                    raise ValueError("name is required for targets_manage(action='remove')")
                removed = self.registry.remove(tname)
                return {"ok": removed, "removed": tname}
            if action == "probe":
                spec = self.registry.resolve(params.get("name"))
                reach = WindowsTransport(spec).test_reachable()
                return {"ok": bool(reach.get("ok")), "target": spec.to_dict(), "reachability": reach}
            raise ValueError(f"Unknown targets_manage action: {action}")

        if name == "phoenix_loki_doctor":
            spec = self.registry.resolve(params.get("target"))
            out: dict[str, Any] = {"ok": True, "version": __version__, "target": spec.to_dict()}
            if params.get("check_phoenix", True):
                try:
                    out["phoenix"] = PhoenixClient(spec).discover(check_lock=True)
                except Exception as exc:
                    out["phoenix"] = {"ok": False, "error": str(exc)}
            if params.get("check_loki", True):
                try:
                    out["loki"] = probe_loki_status(spec, include_host_details=True)
                except Exception as exc:
                    out["loki"] = {"ok": False, "error": str(exc)}
            return out

        # --- Phoenix tools ---
        if name == "phoenix_discover":
            spec = self.registry.resolve(params.get("target"))
            return PhoenixClient(spec).discover(
                check_lock=bool(params.get("check_lock", True)),
                lock_timeout=int(params.get("lock_timeout", 20)),
            )

        if name == "phoenix_workspace":
            spec = self.registry.resolve(params.get("target"))
            return PhoenixClient(spec).workspace_inspect(
                kind=params["kind"],
                app=params.get("app", "phoenix"),
                version_folder=params.get("version_folder"),
                effect_filter=params.get("effect_filter"),
                tail_lines=int(params.get("tail_lines", 80)),
            )

        if name == "phoenix_list":
            spec = self.registry.resolve(params.get("target"))
            return PhoenixClient(spec).list_items(
                kind=params["kind"],
                project=params.get("project"),
                composition=params.get("composition"),
                track_type=params.get("track_type", "video"),
                filter_regex=params.get("filter_regex"),
                show_associated_clips=bool(params.get("show_associated_clips", False)),
                user=params.get("user"),
                phoenix_version=params.get("phoenix_version"),
                preferred_app=params.get("preferred_app"),
                timeout=int(params.get("timeout", 90)),
            )

        if name == "phoenix_inspect_project":
            target_arg = params.get("target")
            if target_arg:
                spec = self.registry.resolve(target_arg)
            else:
                try:
                    spec = self.registry.resolve(None)
                except ValueError:
                    spec = TargetSpec(name="local", transport="local")
            return PhoenixClient(spec).inspect_project(
                params["project_path"],
                probe_sources=bool(params.get("probe_sources", False)),
            )

        if name == "phoenix_project":
            spec = self.registry.resolve(params.get("target"))
            kwargs = {k: v for k, v in params.items() if k != "target"}
            if kwargs.get("action") == "create_from_media" and kwargs.get("source_media"):
                kwargs["source_media"] = first_frame_path(spec, str(kwargs["source_media"]))
                if kwargs.get("width") is None and kwargs.get("height") is None:
                    size = dpx_frame_size(spec, kwargs["source_media"])
                    if size:
                        kwargs["width"], kwargs["height"] = size
            return PhoenixClient(spec).project_op(**kwargs)

        if name == "phoenix_media":
            spec = self.registry.resolve(params.get("target"))
            kwargs = {k: v for k, v in params.items() if k != "target"}
            if kwargs.get("action") in ("splice", "overwrite") and kwargs.get("path"):
                kwargs["path"] = first_frame_path(spec, str(kwargs["path"]))
            return PhoenixClient(spec).media_op(**kwargs)

        if name == "phoenix_composition":
            target_arg = params.get("target")
            if target_arg:
                spec = self.registry.resolve(target_arg)
            else:
                try:
                    spec = self.registry.resolve(None)
                except ValueError:
                    spec = TargetSpec(name="local", transport="local")
            kwargs = {k: v for k, v in params.items() if k != "target"}
            return PhoenixClient(spec).composition_op(**kwargs)

        if name == "phoenix_paint":
            target_arg = params.get("target")
            if target_arg:
                spec = self.registry.resolve(target_arg)
            else:
                try:
                    spec = self.registry.resolve(None)
                except ValueError:
                    spec = TargetSpec(name="local", transport="local")
            kwargs = {k: v for k, v in params.items() if k != "target"}
            return PhoenixClient(spec).paint_op(**kwargs)

        if name == "phoenix_render":
            spec = self.registry.resolve(params.get("target"))
            kwargs = {k: v for k, v in params.items() if k != "target"}
            return PhoenixClient(spec).render_op(**kwargs)

        if name == "phoenix_auto_fix":
            spec = self.registry.resolve(params.get("target"))
            kwargs = {k: v for k, v in params.items() if k != "target"}
            return PhoenixClient(spec).auto_fix(**kwargs)

        if name == "phoenix_batch":
            spec = self.registry.resolve(params.get("target"))
            kwargs = {k: v for k, v in params.items() if k != "target"}
            return PhoenixClient(spec).run_batch(**kwargs)

        if name == "phoenix_verify_dpx":
            target_arg = params.get("target")
            if target_arg:
                spec = self.registry.resolve(target_arg)
            else:
                try:
                    spec = self.registry.resolve(None)
                except ValueError:
                    spec = TargetSpec(name="local", transport="local")
            kwargs = {k: v for k, v in params.items() if k != "target"}
            return PhoenixClient(spec).verify_dpx(**kwargs)

        # --- Loki tools ---
        if name == "loki_status":
            spec = self.registry.resolve(params.get("target"))
            return probe_loki_status(
                spec,
                include_host_details=bool(params.get("include_host_details", True)),
                timeout=float(params.get("timeout", 8.0)),
            )

        if name == "loki_presets":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 10.0)))
            try:
                res = client.get_presets(search=params.get("search"))
                res["source"] = "websocket"
                return res
            except LokiProtocolError as ws_err:
                if params.get("fallback_disk", True) and (spec.transport == "local" or spec.ssh_host):
                    disk = list_preset_files(spec, search=params.get("search"))
                    disk["websocket_error"] = str(ws_err)
                    return disk
                raise

        if name == "loki_queue":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 10.0)))
            return client.get_queue(
                queue=params.get("queue", "all"),
                limit=int(params.get("limit", 50)),
                search=params.get("search"),
            )

        if name == "loki_job_status":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 10.0)))
            return client.get_job_status(
                job_id=params["job_id"],
                status_level=params.get("status_level", "statusBasic"),
            )

        if name == "loki_wait_job":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=15.0)
            return client.wait_job(
                job_id=params["job_id"],
                status_level=params.get("status_level", "statusBasic"),
                poll_interval=float(params.get("poll_interval", 3.0)),
                timeout_seconds=float(params.get("timeout_seconds", 600.0)),
            )

        if name == "loki_render_preset":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 15.0)))
            dry_run = bool(params.get("dry_run", True))
            verify = bool(params.get("verify_preset", True))
            if params.get("jobs"):
                return client.render_batch(params["jobs"], dry_run=dry_run, verify_presets=verify)
            return client.render_preset(
                source=params.get("source", ""),
                output=params.get("output", ""),
                preset_id=params.get("preset_id", ""),
                priority=int(params.get("priority", 50)),
                dry_run=dry_run,
                verify_preset=verify,
                in_position=str(params.get("in_position") or ""),
                out_position=str(params.get("out_position") or ""),
            )

        if name == "loki_manage_job":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 30.0)))
            action = params["action"]
            if action == "cancel":
                return client.cancel_job(params["job_id"])
            if action == "change_priority":
                if "priority" not in params or params["priority"] is None:
                    raise ValueError("priority is required for action='change_priority'")
                return client.change_job_priority(params["job_id"], int(params["priority"]))
            raise ValueError(f"Unknown loki_manage_job action: {action}")

        if name == "loki_watchfolders":
            spec = self.registry.resolve(params.get("target"))
            action = params.get("action", "list")
            backend = params.get("backend", "auto")
            if action == "set_enabled":
                if params.get("enabled") is None:
                    raise ValueError("enabled is required for set_enabled")
                action = "enable" if params["enabled"] else "disable"
                if backend == "disk":
                    return set_watchfolder_enabled(
                        spec,
                        watchfolder_name=str(params.get("id") or params.get("watchfolder_name") or ""),
                        enabled=bool(params["enabled"]),
                        dry_run=bool(params.get("dry_run", True)),
                    )
            if backend == "disk":
                if action != "list":
                    raise ValueError("backend=disk supports list and set_enabled only; use the API for other changes")
                return list_watchfolders(spec)
            client = self._loki_client(spec, timeout=float(params.get("timeout", 15.0)))
            try:
                return loki_ops.manage_watchfolder(client, action, params)
            except LokiProtocolError as exc:
                if backend == "auto" and action == "list" and "connection failed" in str(exc) and (spec.transport == "local" or spec.ssh_host):
                    disk = list_watchfolders(spec)
                    disk["websocket_error"] = str(exc)
                    return disk
                raise

        if name == "loki_presets_manage":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 20.0)))
            return loki_ops.manage_preset(client, params.get("action", "list"), params)

        if name == "loki_inspect":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 30.0)))
            return loki_ops.inspect(client, params.get("what", "server"), params)

        if name == "loki_node_settings":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 15.0)))
            return loki_ops.node_settings(client, params)

        if name == "loki_preflight":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 30.0)))
            jobs = params.get("jobs") or [{
                k: params.get(k) for k in ("source", "output", "preset_id", "priority", "in_position", "out_position")
                if params.get(k) is not None
            }]
            res = loki_ops.preflight(
                client, spec, jobs,
                check_filesystem=bool(params.get("check_filesystem", True)),
                free_space_margin=float(params.get("free_space_margin", 0.27)),
            )
            if params.get("submit"):
                if res["go"]:
                    res["submitted"] = client.render_batch(jobs, dry_run=False, verify_presets=False)
                else:
                    res["submitted"] = None
                    res["note"] = "not submitted: fix the failed checks first"
            return res

        if name == "loki_audit":
            spec = self.registry.resolve(params.get("target"))
            client = self._loki_client(spec, timeout=float(params.get("timeout", 30.0)))
            if params.get("action") == "promote":
                if not (params.get("source") and params.get("output") and params.get("recovery_folder")):
                    raise ValueError("promote needs source, output and recovery_folder")
                return loki_ops.promote_recovery(
                    client, spec,
                    source=str(params["source"]),
                    output=str(params["output"]),
                    recovery_folder=str(params["recovery_folder"]),
                    output_prefix=params.get("output_prefix"),
                    move_collisions=bool(params.get("move_collisions", True)),
                    dry_run=bool(params.get("dry_run", True)),
                )
            pairs = params.get("pairs") or [{"source": params.get("source"), "output": params.get("output"),
                                             "output_prefix": params.get("output_prefix")}]
            results = []
            all_jobs: list[dict[str, Any]] = []
            for pair in pairs:
                if not pair.get("source") or not pair.get("output"):
                    raise ValueError("each audit needs source and output")
                res = loki_ops.audit_pair(
                    client, spec,
                    source=str(pair["source"]),
                    output=str(pair["output"]),
                    output_prefix=pair.get("output_prefix"),
                    expected_padding=params.get("expected_padding"),
                    expected_bit_depth=params.get("expected_bit_depth"),
                    read_headers=bool(params.get("read_headers", True)),
                )
                if res["redo_ranges"]:
                    preset_id = pair.get("preset_id") or params.get("preset_id")
                    if preset_id:
                        rec = loki_ops.recovery_jobs(
                            client,
                            source=str(pair["source"]),
                            output_folder=res["output_folder"],
                            output_prefix=res["output_prefix"],
                            redo_ranges=res["redo_ranges"],
                            preset_id=str(preset_id),
                            recovery_folder=params.get("recovery_folder"),
                            priority=int(params.get("recovery_priority", 60)),
                        )
                        res["recovery"] = rec
                        all_jobs.extend(rec["jobs"])
                    else:
                        res["recovery"] = {"note": "pass preset_id to build recovery jobs"}
                results.append(res)
            out: dict[str, Any] = {
                "ok": all(r["ok"] for r in results),
                "status": "PASS" if all(r["ok"] for r in results) else "FAIL",
                "audited": len(results),
                "failed": sum(1 for r in results if not r["ok"]),
                "recovery_job_count": len(all_jobs),
                "results": results,
            }
            if params.get("submit_recovery") and all_jobs:
                out["recovery_submitted"] = client.render_batch(
                    [{k: v for k, v in j.items() if k != "frames"} for j in all_jobs], dry_run=False, verify_presets=True
                )
            return out

        raise KeyError(f"Unknown tool: {name}")


# =============================================================================
# Public MCP tools (0.5): a small surface in the style of Blackmagic's Resolve MCP.
# The agent learns the real interface (get_api / search_api / get_docs) and acts
# through run_script with the `phoenix` and `loki` library.
# =============================================================================


def _bm_ann(title: str, *, read_only: bool, destructive: bool = False, idempotent: bool = False,
            open_world: bool = False) -> dict[str, Any]:
    ann: dict[str, Any] = {"title": title, "readOnlyHint": read_only, "openWorldHint": open_world}
    if not read_only:
        ann["destructiveHint"] = destructive
    if idempotent:
        ann["idempotentHint"] = True
    return ann


_TARGET = {"type": "string", "description": "Configured machine name from get_status (default: the default machine)."}
_API_ENUM = ["library", "phoenix_cli", "loki_commands"]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_status",
        "description": "Check which machines are configured and whether Phoenix and Loki are installed, reachable and free. "
                       "Reports Phoenix versions, whether the Phoenix GUI holds the project lock, and Loki's version, "
                       "render nodes and queue counts. Call this first.",
        "inputSchema": _schema({"target": {"type": "string", "description": "Machine name, or \"all\" for every configured machine (default: the default machine)."},
                                "include": {"type": "array", "items": {"type": "string", "enum": ["phoenix", "loki"]},
                                            "description": "Apps to check (default: both)."}}),
        "annotations": _bm_ann("Phoenix & Loki Status", read_only=True, idempotent=True),
    },
    {
        "name": "get_whats_new",
        "description": "Returns what changed in Phoenix, Loki and this server, as observed on real installations: new "
                       "commands, fixed and known problems. Use it to learn about versions released after your training.",
        "inputSchema": _schema({
            "since": {"type": "string", "description": "Last version you know about (e.g. \"2026.1\") or an ISO date (e.g. \"2026-06-01\"). Entries after it are returned."},
            "product": {"type": "string", "enum": ["Phoenix", "Nucoda", "Loki", "phoenix-loki-mcp"]},
        }),
        "annotations": _bm_ann("What's New", read_only=True, idempotent=True),
    },
    {
        "name": "get_api",
        "description": "Returns an API reference for use in `run_script`. `library` (start here): the Python `phoenix` and "
                       "`loki` objects with every method, its arguments and what it does. `phoenix_cli`: the command "
                       "line of the installed Phoenix, read from Phoenix itself. `loki_commands`: every Loki WebSocket "
                       "command with its data, whether it is available here, and its quirks.",
        "inputSchema": _schema({
            "api": {"type": "string", "enum": _API_ENUM, "default": "library"},
            "types": {"type": "array", "items": {"type": "string"},
                      "description": "Return only these entries instead of the whole reference: class or method names "
                                     "for library (e.g. [\"Loki.audit\"]), command names for loki_commands, [\"import\"] "
                                     "to add the EDL/AAF import help for phoenix_cli."},
            "target": _TARGET,
        }),
        "annotations": _bm_ann("Fetch API Reference", read_only=True, idempotent=True),
    },
    {
        "name": "search_api",
        "description": "Searches the API references and returns only the matching methods, Phoenix options or Loki "
                       "commands, so the whole reference does not have to be fetched. `pattern` is a case-insensitive "
                       "regular expression, e.g. \"watchfolder\", \"timecode\", \"--export\".",
        "inputSchema": _schema({
            "pattern": {"type": "string"},
            "api": {"type": "string", "enum": _API_ENUM, "description": "Search one reference only (default: all)."},
            "target": _TARGET,
        }, required=["pattern"]),
        "annotations": _bm_ann("Search API Reference", read_only=True, idempotent=True),
    },
    {
        "name": "get_docs",
        "description": "Returns documentation in full or one section. SKILLS.md (default) holds step-by-step recipes for "
                       "restoration workflows (batch DVO cleaning, audit and re-render, log DPX export, EDL conform, "
                       "delivery checks); prefer a recipe over working a workflow out from the API. SAFETY.md lists "
                       "what is refused and the known limits.",
        "inputSchema": _schema({
            "document": {"type": "string", "enum": ["SKILLS.md", "SAFETY.md", "LOKI_API.md"], "default": "SKILLS.md"},
            "section": {"type": "string", "description": "Section title to return. For SKILLS.md, omit it to list the recipes; pass \"\" for all of it."},
        }),
        "annotations": _bm_ann("Fetch Docs", read_only=True, idempotent=True),
    },
    {
        "name": "run_script",
        "description": "Execute a Python script with the `phoenix` and `loki` objects already created (see get_api) to "
                       "control Phoenix and Loki. NEVER use for tasks unrelated to Phoenix or Loki. Library calls change "
                       "things for real unless given dry_run=True. The script may import only pure modules (math, json, "
                       "re, datetime, ...); files, network and processes are unavailable, use `run_script_unsafe` if "
                       "the task needs them. Call `mcp_tool(name, **arguments)` to run describe_project, "
                       "describe_effects, verify_output and other read tools so big results stay in the script. Set "
                       "`result` to return structured data; print() output is also captured.",
        "inputSchema": _schema({
            "script": {"type": "string", "description": "Python script to execute"},
            "timeout": {"type": "integer", "description": "Timeout in seconds (default: 120, max: 7200). Phoenix exports and waits on Loki jobs need more."},
        }, required=["script"]),
        "annotations": _bm_ann("Run Script", read_only=False, destructive=True),
    },
    {
        "name": "run_script_unsafe",
        "description": "Execute an unrestricted Python script with the `phoenix` and `loki` objects AND full access to "
                       "files, network and processes on the machine running this server. NEVER use when `run_script` "
                       "can do the job. ONLY use when the script genuinely needs that access (e.g. copying media, "
                       "running ffmpeg). NEVER use for tasks unrelated to Phoenix or Loki.",
        "inputSchema": _schema({
            "script": {"type": "string", "description": "Python script to execute"},
            "timeout": {"type": "integer", "description": "Timeout in seconds (default: 120, max: 7200)."},
        }, required=["script"]),
        "annotations": _bm_ann("Run Script (Full System Access)", read_only=False, destructive=True, open_world=True),
    },
    {
        "name": "describe_project",
        "description": "Returns a Phoenix project read straight from its databases, without opening Phoenix or "
                       "disturbing anyone using it: compositions, tracks, clips with source paths and ranges, and who "
                       "holds a lock. probe_sources also checks that each source path exists.",
        "inputSchema": _schema({
            "project_path": {"type": "string", "description": "Project folder containing Composition.sqldb."},
            "probe_sources": {"type": "boolean", "default": False},
            "target": _TARGET,
        }, required=["project_path"]),
        "annotations": _bm_ann("Describe Project", read_only=True, idempotent=True),
    },
    {
        "name": "describe_effects",
        "description": "Returns what a composition's effects actually contain: per clip, each DVO/OFX effect with its "
                       "type id, name and parameter values, plus source paths and frame rate. Give a saved .comp or "
                       ".note file, or a project and composition (Phoenix is started headless to save a temporary "
                       "copy; the project itself is not changed, and it must not be open in the GUI).",
        "inputSchema": _schema({
            "comp_path": {"type": "string", "description": "A .comp or .note file."},
            "project": {"type": "string"},
            "composition": {"type": "string"},
            "target": _TARGET,
        }),
        "annotations": _bm_ann("Describe Effects", read_only=True, idempotent=True),
    },
    {
        "name": "get_image",
        "description": "Returns one DPX frame from disk as an image, with its size, bit depth, transfer and timecode. "
                       "Log DPX are shown through an approximate Cineon-to-display conversion (view=\"raw\" shows the "
                       "code values). Use roi to look closely at part of the frame, e.g. dust or a scratch. When "
                       "looking for a frame, prefer get_thumbnails.",
        "inputSchema": _schema({
            "path": {"type": "string", "description": "A .dpx file, or a folder of DPX frames (then give `frame`)."},
            "frame": {"type": "integer", "description": "Frame number in the file names, when path is a folder (default: the first frame)."},
            "max_dimension": {"type": "integer", "default": 1024, "description": "Longer edge in pixels (max 4096)."},
            "roi": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                    "description": "Region [x, y, width, height] as fractions of the frame, e.g. [0.4, 0.4, 0.2, 0.2]."},
            "view": {"type": "string", "enum": ["auto", "log", "raw"], "default": "auto"},
            "target": _TARGET,
        }, required=["path"]),
        "annotations": _bm_ann("Get Image", read_only=True, idempotent=True),
    },
    {
        "name": "get_thumbnails",
        "description": "Returns evenly spread frames of a DPX folder as one labelled grid image (labels are the frame "
                       "numbers in the file names). Prefer this over repeated get_image calls when the question is about "
                       "a shot or a whole delivery rather than one frame.",
        "inputSchema": _schema({
            "folder": {"type": "string"},
            "count": {"type": "integer", "default": 12, "description": "1 to 48 frames."},
            "start": {"type": "integer", "description": "First frame number of the span (default: the first)."},
            "end": {"type": "integer", "description": "Last frame number of the span (default: the last)."},
            "max_dimension": {"type": "integer", "default": 1024},
            "view": {"type": "string", "enum": ["auto", "log", "raw"], "default": "auto"},
            "target": _TARGET,
        }, required=["folder"]),
        "annotations": _bm_ann("Get Thumbnails", read_only=True, idempotent=True),
    },
    {
        "name": "verify_output",
        "description": "Checks renders without changing anything. kind=\"dpx\": a DPX folder's headers, sizes, bit depth, "
                       "log transfer, timecode run, frame numbers, gaps and \"(0)\" duplicates. kind=\"loki_audit\": a "
                       "Loki output against its source, frame by frame; with preset_id it also plans re-render jobs for "
                       "the bad ranges (queue them with loki.audit(..., submit_recovery=True)). kind=\"loki_preflight\": "
                       "go/no-go for jobs before queueing.",
        "inputSchema": _schema({
            "kind": {"type": "string", "enum": ["dpx", "loki_audit", "loki_preflight"]},
            "folder": {"type": "string", "description": "dpx: the folder to check."},
            "source": {"type": "string", "description": "loki_audit: source sequence."},
            "output": {"type": "string", "description": "loki_audit: output folder."},
            "pairs": {"type": "array", "items": {"type": "object"}, "description": "loki_audit: several {source, output}."},
            "jobs": {"type": "array", "items": {"type": "object"}, "description": "loki_preflight: [{source, output, preset_id, in_position?, out_position?}]."},
            "preset_id": {"type": "string"},
            "expected_bit_depth": {"type": "integer"},
            "expected_padding": {"type": "integer"},
            "expected_first_frame": {"type": "integer"},
            "expected_count": {"type": "integer"},
            "require_log": {"type": "boolean"},
            "name_prefix": {"type": "string", "description": "dpx: text before the frame number (default: detected from the files)."},
            "target": _TARGET,
        }, required=["kind"]),
        "annotations": _bm_ann("Verify Output", read_only=True, idempotent=True),
    },
    {
        "name": "list_presets",
        "description": "Lists Loki presets (with their effects and export format) and Phoenix note presets (.note files "
                       "by bin).",
        "inputSchema": _schema({
            "kind": {"type": "string", "enum": ["all", "loki", "phoenix"], "default": "all"},
            "search": {"type": "string"},
            "target": _TARGET,
        }),
        "annotations": _bm_ann("List Presets", read_only=True, idempotent=True),
    },
    {
        "name": "read_preset",
        "description": "Returns one preset in full: a Loki preset's body, or a Phoenix .note file's effects and "
                       "parameters (name relative to the Notes folder, e.g. \"MCP/dry clean.note\").",
        "inputSchema": _schema({
            "name": {"type": "string"},
            "kind": {"type": "string", "enum": ["loki", "phoenix"]},
            "target": _TARGET,
        }, required=["name", "kind"]),
        "annotations": _bm_ann("Read Preset", read_only=True, idempotent=True),
    },
    {
        "name": "write_preset",
        "description": "Creates or overwrites an agent preset. Loki: the name must start with \"MCP_\"; effects and "
                       "export settings are checked against the server's catalogue (`check_source` also checks the "
                       "frame-number padding). Phoenix: writes Notes\\MCP\\<name>.note from DVO/OFX effects. To change "
                       "other presets use the library in run_script.",
        "inputSchema": _schema({
            "name": {"type": "string"},
            "kind": {"type": "string", "enum": ["loki", "phoenix"]},
            "effects": {"type": "array", "items": {"type": "object"},
                        "description": "Loki: [{\"effect\": name or id, \"params\": {param: value}}]. Phoenix: "
                                       "[{\"effect_type\": type id, \"gui_name\", \"params\": {id: value}, \"roi\"?}]."},
            "export_format": {"type": "string", "description": "Loki: format id, container (\"dpx\") or name."},
            "export_params": {"type": "object"},
            "frame_padding": {"type": "integer"},
            "same_as_source": {"type": "boolean"},
            "check_source": {"type": "string"},
            "description": {"type": "string", "description": "Phoenix note description."},
            "target": _TARGET,
        }, required=["name", "kind", "effects"]),
        "annotations": _bm_ann("Write Preset", read_only=False, destructive=False),
    },
    {
        "name": "delete_preset",
        "description": "Deletes an agent preset: a Loki preset named \"MCP_...\" (refused while a watchfolder or job uses "
                       "it; a backup is kept) or a .note file in Notes\\MCP.",
        "inputSchema": _schema({
            "name": {"type": "string"},
            "kind": {"type": "string", "enum": ["loki", "phoenix"]},
            "target": _TARGET,
        }, required=["name", "kind"]),
        "annotations": _bm_ann("Delete Preset", read_only=False, destructive=True),
    },
]

TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


def _licence_line(x: Any) -> str:
    if not isinstance(x, dict):
        return str(x)
    if not x.get("version"):
        return f"{x.get('product')} ({x.get('file')})"
    state = " EXPIRED" if x.get("expired") else ""
    return f"{x['product']} {x['version']} expires {x.get('expires')}{state} ({x.get('file')})"


def _notes_root(d: "ToolDispatcher", target: str | None, spec: TargetSpec) -> str:
    """The notes folder the app itself uses (notesRootDir in its prefs), e.g. D:\\Nucoda\\2025_4\\notes."""
    app = spec.preferred_app or "phoenix"
    try:
        root = d.dispatch("phoenix_workspace", {"target": target, "kind": "notes", "app": app}).get("notes_root")
    except Exception:
        root = None
    return str(root or (r"C:\Nucoda\Notes" if app == "nucoda" else r"C:\Phoenix\Notes")).rstrip("\\")


def _safe_note_name(name: str) -> str:
    base = name[:-5] if name.lower().endswith(".note") else name
    if not base or any(c in base for c in '\\/:*?"<>|') or base.strip(" .") != base:
        raise ValueError(f"bad note name {name!r}")
    return base


def _frame_names(d: "ToolDispatcher", target: str | None, folder: str) -> list[str]:
    spec = d.registry.resolve(target) if target or d.registry.get_default_name() else TargetSpec(name="local", transport="local")
    rows = loki_ops.scan_folder(spec, folder, read_headers=False).get("rows", [])
    return [r[0] for r in rows if not str(r[0]).startswith("(")]


def _detect_prefix(d: "ToolDispatcher", target: str | None, folder: str) -> str:
    prefixes = {m.group(1) for n in _frame_names(d, target, folder) if (m := re.match(r"^(.*?)(\d+)\.dpx$", n, re.I))}
    return prefixes.pop() if len(prefixes) == 1 else ""


def _detect_padding(d: "ToolDispatcher", target: str | None, folder: str, prefix: str) -> int | None:
    widths = {len(m.group(1)) for n in _frame_names(d, target, folder)
              if (m := re.match(re.escape(prefix) + r"(\d+)\.dpx$", n, re.I))}
    return widths.pop() if len(widths) == 1 else None


def _status_one(d: "ToolDispatcher", target: str | None, include: list[str]) -> dict[str, Any]:
    spec = d.registry.resolve(target)
    out: dict[str, Any] = {"target": spec.name, "host": spec.ssh_host or spec.transport}
    if "phoenix" in include:
        try:
            disc = d.dispatch("phoenix_discover", {"target": spec.name, "check_lock": True})
            installs = disc.get("installations") or []
            lock = disc.get("gui_lock") or {}
            out["phoenix"] = {
                "ok": bool(disc.get("ok", True)),
                "installed": [f"{i.get('app', 'phoenix').capitalize()} {i.get('version')}" for i in installs],
                "selected": disc.get("selected_executable"),
                "running": disc.get("active_processes") or [],
                "gui_lock": lock.get("status"),
                "licences": [_licence_line(x) for x in disc.get("license_features") or []],
                "folders": disc.get("folders") or {},
                "warnings": [f"{k} folder {v['path']} is not reachable; project commands will fail until it is"
                             for k, v in (disc.get("folders") or {}).items()
                             if isinstance(v, dict) and v.get("reachable") is False],
            }
        except Exception as exc:
            out["phoenix"] = {"ok": False, "error": str(exc)}
    if "loki" in include:
        try:
            srv = loki_ops.inspect(d._loki_client(spec, timeout=10.0), "server", {})
            q = d._loki_client(spec, timeout=10.0).get_queue(queue="all", limit=1)
            out["loki"] = {
                "ok": True, "version": srv.get("version"),
                "nodes": [{"id": n.get("id"), "name": n.get("name") or n.get("hostName"), "state": n.get("state") or n.get("status")}
                          for n in srv.get("nodes", []) if isinstance(n, dict)],
                "queue": q.get("counts") or {k: q.get(k) for k in ("queued", "in_progress", "completed", "failed") if k in q},
                "stalled": q.get("stalled") or [],
            }
        except Exception as exc:
            out["loki"] = {"ok": False, "error": str(exc)}
    return out


def call_tool(d: "ToolDispatcher", name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run one public MCP tool."""
    from . import frames, knowledge
    from .script_runner import run_in_child

    p = dict(args or {})
    target = p.get("target")
    schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
    if schema is not None:
        allowed = set(schema.get("properties", {}))
        unknown = sorted(set(p) - allowed)
        if unknown:
            raise ValueError(f"{name}: unknown argument(s) {unknown}; accepted: {sorted(allowed)}")
        missing = [k for k in schema.get("required", []) if p.get(k) in (None, "")]
        if missing:
            raise ValueError(f"{name}: missing required argument(s) {missing}")

    if name == "get_status":
        include = p.get("include") or ["phoenix", "loki"]
        names = list(d.registry.load_all()) if target == "all" else [target]
        machines = [_status_one(d, n, include) for n in names] if names else []
        return {"ok": True, "server_version": __version__, "default_target": d.registry.get_default_name(),
                "configured": sorted(d.registry.load_all()), "machines": machines}

    if name == "get_whats_new":
        return knowledge.whats_new(p.get("since"), p.get("product"))

    if name == "get_api":
        return knowledge.get_api(d, p.get("api", "library"), p.get("types"), target)

    if name == "search_api":
        return knowledge.search_api(d, p["pattern"], p.get("api"), target)

    if name == "get_docs":
        return knowledge.get_docs(p.get("document", "SKILLS.md"), p.get("section"))

    if name in ("run_script", "run_script_unsafe"):
        cfg = str(d.registry.config_path) if getattr(d.registry, "config_path", None) else None
        return run_in_child(str(p.get("script") or ""), safe=(name == "run_script"), timeout=p.get("timeout"),
                            config_path=cfg)

    if name == "describe_project":
        return d.dispatch("phoenix_inspect_project", {"project_path": p["project_path"], "target": target,
                                                      "probe_sources": bool(p.get("probe_sources", False))})

    if name == "describe_effects":
        comp = p.get("comp_path")
        if not comp:
            if not (p.get("project") and p.get("composition")):
                raise ValueError("give comp_path, or project and composition")
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{p['project']}__{p['composition']}")
            comp = rf"C:\ProgramData\phoenix-loki-mcp\describe\{safe}.comp"
            saved = d.dispatch("phoenix_composition", {"target": target, "action": "save_comp", "project": p["project"],
                                                       "composition": p["composition"], "comp_path": comp})
            if not saved.get("ok", True) or saved.get("exit_code") not in (None, 0):
                return {"ok": False, "error": "Phoenix could not save the composition", "phoenix": saved}
        return d.dispatch("phoenix_composition", {"target": target, "action": "inspect_comp", "comp_path": comp})

    if name in ("get_image", "get_thumbnails"):
        spec = d.registry.resolve(target) if target or d.registry.get_default_name() else TargetSpec(name="local", transport="local")
        if name == "get_image":
            return frames.get_image(spec, p["path"], frame=p.get("frame"), max_dimension=p.get("max_dimension", 1024),
                                    roi=p.get("roi"), view=p.get("view", "auto"))
        return frames.get_thumbnails(spec, p["folder"], count=p.get("count", 12), start=p.get("start"), end=p.get("end"),
                                     max_dimension=p.get("max_dimension", 1024), view=p.get("view", "auto"))

    if name == "verify_output":
        kind = p.get("kind")
        keep = {k: v for k, v in p.items() if k not in ("kind",) and v is not None}
        if kind == "dpx":
            if not p.get("folder"):
                raise ValueError("folder is required for kind=dpx")
            allowed = {"folder", "target", "expected_bit_depth", "expected_padding", "expected_first_frame",
                       "expected_count", "require_log", "name_prefix"}
            args_v = {k: v for k, v in keep.items() if k in allowed}
            if "name_prefix" not in args_v:
                args_v["name_prefix"] = _detect_prefix(d, target, str(p["folder"]))
            if "expected_padding" not in args_v:
                args_v["expected_padding"] = _detect_padding(d, target, str(p["folder"]), args_v["name_prefix"]) or 7
            return d.dispatch("phoenix_verify_dpx", args_v)
        if kind == "loki_audit":
            allowed = {"source", "output", "pairs", "preset_id", "expected_bit_depth", "expected_padding", "target"}
            return d.dispatch("loki_audit", {k: v for k, v in keep.items() if k in allowed})
        if kind == "loki_preflight":
            if not p.get("jobs"):
                raise ValueError("jobs is required for kind=loki_preflight")
            return d.dispatch("loki_preflight", {"jobs": p["jobs"], "target": target})
        raise ValueError("kind must be dpx, loki_audit or loki_preflight")

    if name == "list_presets":
        kind = p.get("kind", "all")
        out: dict[str, Any] = {"ok": True}
        if kind in ("all", "loki"):
            try:
                rows = d.dispatch("loki_presets_manage", {"target": target, "action": "list", "search": p.get("search")})
                out["loki"] = [{"name": r.get("name"), "locked": r.get("locked"),
                                "effects": [fx.get("id") for fx in ((r.get("preset") or {}).get("inputFx") or []) if isinstance(fx, dict)],
                                "export": ((r.get("preset") or {}).get("exportParams") or {}).get("exportFormatId"),
                                "padding": (r.get("preset") or {}).get("framePadding")}
                               for r in rows.get("presets", [])]
            except Exception as exc:
                out["loki"] = {"error": str(exc)}
        if kind in ("all", "phoenix"):
            try:
                spec = d.registry.resolve(target)
                notes = d.dispatch("phoenix_workspace", {"target": target, "kind": "notes",
                                                         "app": spec.preferred_app or "phoenix"})
                bins = notes.get("bins", [])
                if p.get("search"):
                    needle = str(p["search"]).lower()
                    bins = [dict(b, notes=[n for n in b["notes"] if needle in n.lower()]) for b in bins]
                    bins = [b for b in bins if b["notes"]]
                out["phoenix"] = {"notes_root": notes.get("notes_root"),
                                  "bins": [{"bin": b["project"], "notes": b["notes"]} for b in bins]}
            except Exception as exc:
                out["phoenix"] = {"error": str(exc)}
        return out

    if name == "read_preset":
        if p["kind"] == "loki":
            return d.dispatch("loki_presets_manage", {"target": target, "action": "get", "name": p["name"]})
        spec = d.registry.resolve(target)
        rel = str(p["name"]).replace("/", "\\").lstrip("\\")
        if ".." in rel.split("\\"):
            raise ValueError("name must stay inside the Notes folder")
        if not rel.lower().endswith(".note"):
            rel += ".note"
        path = _notes_root(d, target, spec) + "\\" + rel
        res = d.dispatch("phoenix_composition", {"target": target, "action": "inspect_comp", "comp_path": path})
        return {"ok": True, "kind": "phoenix", "path": path, **{k: v for k, v in res.items() if k != "path"}}

    if name == "write_preset":
        if p["kind"] == "loki":
            if not str(p["name"]).startswith("MCP_"):
                raise ValueError("write_preset only writes Loki presets named MCP_...; use loki.save_preset() in run_script for others")
            fields = {k: p[k] for k in ("effects", "export_format", "export_params", "frame_padding", "same_as_source",
                                        "check_source") if p.get(k) is not None}
            try:
                d.dispatch("loki_presets_manage", {"target": target, "action": "get", "name": p["name"]})
                action = "update"
            except Exception as exc:
                if "not found" not in str(exc).lower():
                    raise
                action = "create"
            return d.dispatch("loki_presets_manage", {"target": target, "action": action, "name": p["name"],
                                                      "dry_run": False, **fields})
        spec = d.registry.resolve(target)
        base = _safe_note_name(str(p["name"]))
        path = _notes_root(d, target, spec) + "\\MCP\\" + base + ".note"
        return d.dispatch("phoenix_composition", {"target": target, "action": "create_note", "note_name": base,
                                                  "note_effects": p["effects"], "note_description": p.get("description", ""),
                                                  "output_comp_path": path})

    if name == "delete_preset":
        if p["kind"] == "loki":
            if not str(p["name"]).startswith("MCP_"):
                raise ValueError("delete_preset only deletes Loki presets named MCP_...; use loki.delete_preset() in run_script for others")
            return d.dispatch("loki_presets_manage", {"target": target, "action": "delete", "name": p["name"],
                                                      "dry_run": False})
        spec = d.registry.resolve(target)
        base = _safe_note_name(str(p["name"]).replace("MCP/", "").replace("MCP\\", ""))
        path = _notes_root(d, target, spec) + "\\MCP\\" + base + ".note"
        res = WindowsTransport(spec).run_win_py("delete_mcp_note", {"path": path}) if spec.transport != "local" \
            else __import__("phoenix_loki_mcp.win_py", fromlist=["dispatch_win_py"]).dispatch_win_py("delete_mcp_note", {"path": path})
        return res

    raise KeyError(f"Unknown tool: {name}")

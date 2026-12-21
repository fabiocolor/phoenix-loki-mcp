"""Script library injected into `run_script` as `phoenix` and `loki`.

Every public method returns plain JSON data (dicts and lists). Mutating calls run
for real unless you pass `dry_run=True`: the AI client already asked the user
before `run_script` started. Hard safety rules still apply inside every call:
Phoenix's GUI lock check, the FW2026.1 `--capture-list` block, Loki's
`CancelAllJobs`/`ClearJobLogs` block, and refusal to delete presets that are in use.
"""

from __future__ import annotations

import inspect
from typing import Any

# Keep this module free of private module references in the public signatures:
# its docstrings and signatures are the API reference returned by `get_api`.


def _clean(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if v is not None}


class Phoenix:
    """Filmworkz Phoenix Finish / Nucoda on one machine, driven headless through its command line.

    Phoenix has no live scripting API: headless commands only run when no GUI session
    holds the project (the lock is checked before every command). Frame numbers are
    composition record frames unless a method says otherwise.
    """

    def __init__(self, dispatcher: Any, target: str | None = None):
        self._d = dispatcher
        self._t = target

    def _call(self, op: str, **kwargs: Any) -> Any:
        args = _clean(kwargs)
        if self._t is not None:
            args.setdefault("target", self._t)
        return self._d.dispatch(op, args)

    def on(self, target: str) -> "Phoenix":
        """Return the same API bound to another configured machine (see get_status for names)."""
        return Phoenix(self._d, target)

    # --- read -----------------------------------------------------------------
    def status(self, check_lock: bool = True) -> dict:
        """Installed Phoenix/Nucoda versions and executables, running processes, licence feature names and the GUI lock state."""
        return self._call("phoenix_discover", check_lock=check_lock)

    def workspace(self, kind: str, app: str = "phoenix", version_folder: str | None = None,
                  effect_filter: str | None = None, tail_lines: int = 80) -> dict:
        """Read installation files without launching Phoenix.

        kind: "users" | "notes" (note bins under C:\\Phoenix\\Notes) | "ocio_luts" | "format_specs"
        | "effect_schema" (parameter layouts, filter with effect_filter) | "logs" (latest log tail and minidumps).
        """
        return self._call("phoenix_workspace", kind=kind, app=app, version_folder=version_folder,
                          effect_filter=effect_filter, tail_lines=tail_lines)

    def list(self, kind: str, project: str | None = None, composition: str | None = None,
             track_type: str = "video", filter_regex: str | None = None, show_associated_clips: bool = False) -> dict:
        """List through Phoenix itself (launches it headless, needs the project unlocked).

        kind: "projects" | "compositions" (needs project) | "clips" (project's clip list) | "tracks"
        (needs project and composition) | "huds" | "effects" (installed DVO/OFX ids) | "effect_params".
        """
        return self._call("phoenix_list", kind=kind, project=project, composition=composition, track_type=track_type,
                          filter_regex=filter_regex, show_associated_clips=show_associated_clips)

    def describe_project(self, project_path: str, probe_sources: bool = False) -> dict:
        """Read a project folder's databases without launching Phoenix: compositions, tracks, clips, source paths, lock owners.

        project_path is the folder holding Composition.sqldb. probe_sources=True also checks each source path exists.
        """
        return self._call("phoenix_inspect_project", project_path=project_path, probe_sources=probe_sources)

    def help(self, topic: str = "main") -> str:
        """Raw help text of the installed Phoenix command line. topic: "main" or "import" (EDL/AAF import options)."""
        from .knowledge import phoenix_cli_help
        return phoenix_cli_help(self._d, self._t, topic=topic)["text"]

    def verify_dpx(self, folder: str, expected_bit_depth: int | None = None, expected_padding: int = 7,
                   expected_first_frame: int | None = None, expected_count: int | None = None,
                   require_log: bool = True, check_private_frame: bool = True, check_timecode: bool = True,
                   name_prefix: str = "") -> dict:
        """Check a DPX folder: header magic, declared vs real size, resolution, bit depth, log transfer, timecode run, private frame numbers, gaps and "(0)" duplicates.

        name_prefix is the text before the frame number (Loki keeps the source's, e.g. "A001_").
        Returns {"status", "file_count", "first_frame", "last_frame", "first_timecode", "last_timecode",
        "resolutions", "bit_depths", "errors"}.
        """
        return self._call("phoenix_verify_dpx", folder=folder, expected_bit_depth=expected_bit_depth,
                          expected_padding=expected_padding, expected_first_frame=expected_first_frame,
                          expected_count=expected_count, require_log=require_log,
                          check_private_frame=check_private_frame, check_timecode=check_timecode,
                          name_prefix=name_prefix)

    # --- change ---------------------------------------------------------------
    def project(self, action: str, **options: Any) -> dict:
        """Project lifecycle.

        action: "attach" (project_path, remove_cache) | "detach" (project) | "create_from_media" (project,
        composition, source_media = first frame file, folder or A001_%07d.dpx pattern; width, height, fps,
        bit_depth, color_scaling, extra_outputs, extra_source_scales)
        | "remove_project" | "remove_composition" | "remove_clip" (these three need confirm=True).
        """
        return self._call("phoenix_project", action=action, **options)

    def media(self, action: str, project: str, **options: Any) -> dict:
        """Media and edit operations in one project.

        action: "import_clip" | "import_movie" | "import_folder" | "reload_metadata" | "import_edl"
        (path, edl_mode, autoconform, import_material, conform_material, merge_from, match, lut_layers,
        cdl_layers, import_bookmarks) | "export_edl" | "capture" | "conform" | "splice" | "overwrite"
        (path = first frame file, folder or pattern; track, source_in, record_in, length, set_note) | "splice_adjust" | "overwrite_adjust"
        | "add_version" | "replace_source" | "add_track" | "rename_track" | "toggle_lock"
        | "toggle_monitor" | "move_track" | "delete_track".
        """
        return self._call("phoenix_media", action=action, project=project, **options)

    def composition(self, action: str, **options: Any) -> dict:
        """Compositions, effects and notes.

        action: "save_comp" (project, composition, comp_path) | "load_comp" | "inspect_comp" (comp_path)
        | "inject_effect" (comp_path, effect_type, params, roi, clip_index, new_composition_name; chains onto
        existing effects; effect_version and gui_name are read from list("effects") when omitted; as_layer=True
        puts the effect in a new effect layer, named layer_name, which paint("write") can then paint a matte on)
        | "update_params" (comp_path, params, clip_index, effect_index) | "create_note" (note_name,
        note_effects, output_comp_path) | "scene_detect" | "generate_proxies".
        """
        return self._call("phoenix_composition", action=action, **options)

    def paint(self, action: str, project_path: str | None = None, dry_run: bool = False, **options: Any) -> dict:
        """Paint mattes, read and written in the project's databases without launching Phoenix.

        action "read" (project_path, composition, record_in, record_out, include_points, width, height): the painted
        frames of each clip and effect layer, with brush size, softness, stroke count and soft rectangles.
        include_points=True adds the stroke points and rectangle boxes: 0 to 1 from the top-left corner, or pixels
        when width and height are given.

        action "write" (project_path, composition, strokes, rectangles, brush_size, softness, layer, slot, mode,
        width, height, backup_dir): adds Matte Paint, which keeps the layer's effect off the painted picture.
        strokes = [{"frame": record frame, "points": [[x, y], ...], "brush_size": 60, "softness": 0.5}, ...];
        brush_size is the diameter in picture pixels, with one brush size and softness per frame.
        rectangles = [{"frame": record frame, "left": .., "top": .., "right": .., "bottom": ..}, ...].
        Coordinates are 0 to 1 from the top-left corner, or pixels when width and height are given.
        The clip needs an effect layer: one made in Phoenix, or by composition("inject_effect", as_layer=True).
        mode "add" refuses frames that already have paint, "replace" replaces the paint of the clips it touches,
        "clear" (record_in, record_out, nothing to paint) removes paint in that range. Phoenix must not be running
        on the machine and no other machine may hold the project's lock. Both databases are backed up first,
        and the result names the backup folder. Render the painted frames afterwards to check the picture.

        action "restore" (backup, force): undoes one write, unless a clip it painted has been saved since.
        """
        return self._call("phoenix_paint", action=action, project_path=project_path, dry_run=dry_run, **options)

    def render(self, action: str, project: str, composition: str, dry_run: bool = False, **options: Any) -> dict:
        """Render or export.

        action: "render_output" (fill the render cache) | "export_dpx" (output_root: frames go to <output_root>\\<composition>; bit_depth, padding,
        record_in, length, staged, auto_heal_max_frames; verifies the result) | "export_media"
        (export_path; QuickTime/ProRes/EXR/MXF/audio, burn_in).
        """
        return self._call("phoenix_render", action=action, project=project, composition=composition,
                          dry_run=dry_run, **options)

    def auto_fix(self, project: str, composition: str, *, apply: bool = False, source: bool = False,
                 record_in: int | None = None, length: int | None = None, dry_run: bool = False,
                 user: str | None = None, phoenix_version: str | None = None, timeout: int = 1800) -> dict:
        """Measure defects and report recommended DVO effects (Phoenix Finish 2026.4+).

        apply=True adds the effects to clip stacks. Remove the added effects to undo.
        source=True ignores existing effects. Use record_in and length to limit measurement,
        and dry_run=True to preview the command without running Phoenix.
        """
        return self._call("phoenix_auto_fix", project=project, composition=composition,
                          apply=apply, source=source, record_in=record_in, length=length,
                          dry_run=dry_run, user=user, phoenix_version=phoenix_version, timeout=timeout)

    def batch(self, commands: list, mode: str = "batch", project: str | None = None,
              composition: str | None = None, dry_run: bool = False, timeout: int = 1800,
              *, user: str | None = None, phoenix_version: str | None = None, ofx_plugin_path: str = "") -> dict:
        """Run several command lines in one Phoenix startup (--batch-file, or --ops-file with mode="ops").

        Each command is one line of Phoenix options, e.g. '--project "P" --composition "C" --conform'.
        mode="export" uses --export-batch (Phoenix Finish 2026.4+). Supply project and one
        '--composition "C" --export "PATH"' line per export, with optional export flags.
        The library adds --export-mode single if the line omits --export-mode. For numbered
        DPX sequences, use a path ending in $f.dpx with --frame-padding.
        """
        return self._call("phoenix_batch", commands=commands, mode=mode, project=project,
                          composition=composition, dry_run=dry_run, timeout=timeout, user=user,
                          phoenix_version=phoenix_version, ofx_plugin_path=ofx_plugin_path)

    def cli(self, arguments: list, timeout: int = 180, require_unlocked: bool = True) -> dict:
        """Run one raw Phoenix command line, e.g. ["--project", "P", "--list"]. The user flag is added for you.

        Returns exit_code and the output lines. Use help() for the options of the installed version.
        """
        return self._d.phoenix_cli(self._t, [str(a) for a in arguments], timeout=timeout,
                                   require_unlocked=require_unlocked)


class Loki:
    """Filmworkz Loki render server: presets, watchfolders, jobs and render nodes over its WebSocket API (port 9092)."""

    def __init__(self, dispatcher: Any, target: str | None = None):
        self._d = dispatcher
        self._t = target

    def _call(self, op: str, **kwargs: Any) -> Any:
        args = _clean(kwargs)
        if self._t is not None:
            args.setdefault("target", self._t)
        return self._d.dispatch(op, args)

    def _exists(self, op: str, **kwargs: Any) -> bool:
        try:
            return bool(self._call(op, **kwargs).get("ok"))
        except Exception as exc:  # "not found" comes back as an error
            if "not found" in str(exc).lower():
                return False
            raise

    def on(self, target: str) -> "Loki":
        """Return the same API bound to another configured machine."""
        return Loki(self._d, target)

    # --- read -----------------------------------------------------------------
    def status(self) -> dict:
        """Ports, queue counts, server and node config files, processes and shares."""
        return self._call("loki_status")

    def server(self) -> dict:
        """Server version, connected render nodes with their paths and threads, and drives."""
        return self._call("loki_inspect", what="server")

    def effects(self, search: str | None = None, include_params: bool = True) -> dict:
        """Every effect with its licence state and parameter schema (type, range, enum values)."""
        return self._call("loki_inspect", what="effects", search=search, include_params=include_params)

    def export_formats(self, width: int = 1920, height: int = 1080, framerate: float = 24.0,
                       pixel_data_type: int = 6, pixel_format_type: int = 2) -> dict:
        """Export formats and their options for a picture size (pixel_data_type 6 = 10-bit, pixel_format_type 2 = RGB)."""
        return self._call("loki_inspect", what="export_formats", width=width, height=height, framerate=framerate,
                          pixel_data_type=pixel_data_type, pixel_format_type=pixel_format_type)

    def clip(self, source: str) -> dict:
        """Loki's view of a source: size, bit depth, frame rate, range, first frame number and start timecode."""
        return self._call("loki_inspect", what="source", path=source)

    def browse(self, path: str) -> dict:
        """List a folder as Loki sees it. Sequences appear as one item; gaps are NOT shown (use verify_output)."""
        return self._call("loki_inspect", what="browse", path=path)

    def presets(self, search: str | None = None) -> dict:
        """All presets with their full bodies (effects, export format and parameters)."""
        return self._call("loki_presets_manage", action="list", search=search)

    def preset(self, name: str) -> dict:
        """One preset's full body."""
        return self._call("loki_presets_manage", action="get", name=name)

    def watchfolders(self) -> dict:
        """All watchfolders."""
        return self._call("loki_watchfolders", action="list")

    def queue(self, queue: str = "all", limit: int = 50, search: str | None = None) -> dict:
        """Jobs by queue: "queued" | "in_progress" | "completed" | "failed" | "all". Flags stalled jobs."""
        return self._call("loki_queue", queue=queue, limit=limit, search=search)

    def job(self, job_id: str, level: str = "statusBasic") -> dict:
        """One job's status. level: "statusOnly" | "statusBasic" | "statusFull"."""
        return self._call("loki_job_status", job_id=job_id, status_level=level)

    def wait(self, job_id: str, timeout_seconds: float = 600, poll_interval: float = 3) -> dict:
        """Wait until a job is Completed, Failed or Cancelled.

        Returns {"ok" (True only if Completed), "final_status", "terminal", "timed_out"?, "elapsed_seconds"}.
        """
        return self._call("loki_wait_job", job_id=job_id, timeout_seconds=timeout_seconds, poll_interval=poll_interval)

    def preflight(self, jobs: list, check_filesystem: bool = True, free_space_margin: float = 0.27) -> dict:
        """Go/no-go for jobs before queueing: nodes, preset, licensed effects, output name, padding, missing source frames, existing output frames, free space.

        jobs: [{"source", "output", "preset_id", "priority"?, "in_position"?, "out_position"?}].
        """
        return self._call("loki_preflight", jobs=jobs, check_filesystem=check_filesystem,
                          free_space_margin=free_space_margin)

    def audit(self, source: str | None = None, output: str | None = None, pairs: list | None = None,
              preset_id: str | None = None, expected_padding: int | None = None,
              expected_bit_depth: int | None = None, submit_recovery: bool = False) -> dict:
        """Compare output against source frame by frame: missing, empty, truncated, unreadable, wrong size or depth, "(0)" duplicates, strays.

        With preset_id it builds timecode-limited re-render jobs into a new folder under _loki_recovery;
        submit_recovery=True queues them. Then call promote().

        Returns {"status": "PASS"|"FAIL", "results": [one per pair: {"status", "missing", "broken",
        "collision_files", "redo_ranges", "recovery": {"recovery_folder", "jobs"}}], "recovery_submitted":
        {"jobs": [{"job_id", ...}]} when submitted}.
        """
        return self._call("loki_audit", source=source, output=output, pairs=pairs, preset_id=preset_id,
                          expected_padding=expected_padding, expected_bit_depth=expected_bit_depth,
                          submit_recovery=submit_recovery)

    # --- change ---------------------------------------------------------------
    def submit(self, source: str, output: str, preset_id: str, priority: int = 50,
               in_position: str | None = None, out_position: str | None = None, dry_run: bool = False) -> dict:
        """Queue one render. output is a full file pattern such as "D:\\\\out\\\\A001_.dpx".

        in_position/out_position are inclusive source timecodes "HH:MM:SS:FF" (both or neither).
        Returns {"ok", "job_id", "request"}.
        """
        res = self._call("loki_render_preset", source=source, output=output, preset_id=preset_id,
                         priority=priority, in_position=in_position, out_position=out_position, dry_run=dry_run)
        res.pop("response", None)  # Loki answers with the whole queue
        return res

    def submit_batch(self, jobs: list, dry_run: bool = False) -> dict:
        """Queue several renders, 2 s apart (Loki drops jobs that arrive within milliseconds).

        Returns {"jobs": [{"index", "ok", "job_id", ...}]} in the order given.
        """
        res = self._call("loki_render_preset", jobs=jobs, dry_run=dry_run)
        for job in res.get("jobs", []):
            if isinstance(job, dict):
                job.pop("response", None)
        return res

    def cancel(self, job_id: str) -> dict:
        """Cancel one job. There is no cancel-all."""
        return self._call("loki_manage_job", action="cancel", job_id=job_id)

    def set_priority(self, job_id: str, priority: int) -> dict:
        """Change a queued job's priority (higher runs first). Loki 2026.1 cannot reorder the queue otherwise."""
        return self._call("loki_manage_job", action="change_priority", job_id=job_id, priority=priority)

    def save_preset(self, name: str, effects: list | None = None, export_format: str | None = None,
                    export_params: dict | None = None, frame_padding: int | None = None,
                    same_as_source: bool | None = None, scene_detect: bool | None = None,
                    check_source: str | None = None, dry_run: bool = False) -> dict:
        """Create a preset, or update it if it exists (only the fields you pass change).

        effects: [{"effect": "DVO Dry Clean" or id, "params": {"Strength": 1.2, "Mode": "RGB"}}].
        export_format: id, container ("dpx") or name. Every value is checked against this server's catalogue.
        check_source: a source path whose frame-number padding the preset must match. A backup is kept.
        """
        exists = self._exists("loki_presets_manage", action="get", name=name)
        return self._call("loki_presets_manage", action="update" if exists else "create", name=name, effects=effects,
                          export_format=export_format, export_params=export_params, frame_padding=frame_padding,
                          same_as_source=same_as_source, scene_detect=scene_detect, check_source=check_source,
                          dry_run=dry_run)

    def validate_preset(self, name: str, effects: list | None = None, export_format: str | None = None,
                        export_params: dict | None = None, frame_padding: int | None = None,
                        check_source: str | None = None) -> dict:
        """Check a preset definition without saving it."""
        return self._call("loki_presets_manage", action="validate", name=name, effects=effects,
                          export_format=export_format, export_params=export_params, frame_padding=frame_padding,
                          check_source=check_source)

    def clone_preset(self, source_name: str, name: str, dry_run: bool = False) -> dict:
        """Copy a preset under a new name."""
        return self._call("loki_presets_manage", action="clone", source_name=source_name, name=name, dry_run=dry_run)

    def delete_preset(self, name: str, force: bool = False, dry_run: bool = False) -> dict:
        """Delete a preset. Refused while a watchfolder or queued job uses it unless force=True. A backup is kept."""
        return self._call("loki_presets_manage", action="delete", name=name, force=force, dry_run=dry_run)

    def save_watchfolder(self, id: str, source_folder: str | None = None, output_folder: str | None = None,
                         preset_id: str | None = None, move_folder: str | None = None,
                         move_fail_folder: str | None = None, append_name: str | None = None,
                         job_priority: int | None = None, recursive: bool | None = None,
                         enabled: bool | None = None, dry_run: bool = False) -> dict:
        """Create a watchfolder, or update it if the id exists (only the fields you pass change). No Loki restart needed.

        Refuses output or move folders inside a recursive source, duplicate watches and missing presets.
        """
        action = "update" if self._exists("loki_watchfolders", action="get", id=id) else "create"
        return self._call("loki_watchfolders", action=action, id=id, source_folder=source_folder,
                          output_folder=output_folder, preset_id=preset_id, move_folder=move_folder,
                          move_fail_folder=move_fail_folder, append_name=append_name, job_priority=job_priority,
                          recursive=recursive, enabled=enabled, dry_run=dry_run)

    def enable_watchfolder(self, id: str, enabled: bool = True, dry_run: bool = False) -> dict:
        """Enable (or with enabled=False disable) a watchfolder."""
        return self._call("loki_watchfolders", action="enable" if enabled else "disable", id=id, dry_run=dry_run)

    def delete_watchfolder(self, id: str, dry_run: bool = False) -> dict:
        """Delete a watchfolder (its folders and files are left alone)."""
        return self._call("loki_watchfolders", action="delete", id=id, dry_run=dry_run)

    def promote(self, source: str, output: str, recovery_folder: str, dry_run: bool = False) -> dict:
        """Swap re-rendered frames from a recovery folder into the output. Replaced files are moved aside, never deleted; the output is audited again.

        Returns {"result": {"promoted", "moved_aside", "backup_dir"}, "audit_after": {"status", ...}}.
        """
        return self._call("loki_audit", action="promote", source=source, output=output,
                          recovery_folder=recovery_folder, dry_run=dry_run)

    def node_settings(self, node_id: str | None = None, render_frame_threads: int | None = None,
                      render_tile_threads: int | None = None, render_dvo_threads: int | None = None,
                      image_memory_pool: int | None = None, output_path: str | None = None,
                      cache_path: str | None = None, dry_run: bool = False) -> dict:
        """Read a render node's threads, memory pool and default paths; pass values to change them."""
        changing = any(v is not None for v in (render_frame_threads, render_tile_threads, render_dvo_threads,
                                                image_memory_pool, output_path, cache_path))
        return self._call("loki_node_settings", node_id=node_id, render_frame_threads=render_frame_threads,
                          render_tile_threads=render_tile_threads, render_dvo_threads=render_dvo_threads,
                          image_memory_pool=image_memory_pool, output_path=output_path, cache_path=cache_path,
                          dry_run=dry_run if changing else True)

    def command(self, name: str, data: dict | None = None, node_id: str | None = None) -> dict:
        """Send one raw Loki API command, e.g. command("GetLokiServerVersion"). See get_api(api="loki_commands").

        Only commands listed as available there are accepted; CancelAllJobs and ClearJobLogs are always refused.
        """
        return self._d.loki_command(self._t, name, data, node_id=node_id)


def api_stub() -> str:
    """Python-stub style reference generated from the classes above."""
    lines = [
        "# phoenix-loki-mcp script library",
        "# Available inside run_script / run_script_unsafe as `phoenix`, `loki` and `mcp_tool(name, **args)`.",
        "# Set `result` to return data; print() output is captured too.",
        "",
    ]
    for cls in (Phoenix, Loki):
        lines.append(f"class {cls.__name__}:")
        doc = inspect.getdoc(cls) or ""
        lines += [f"    # {ln}" if ln else "    #" for ln in doc.splitlines()]
        for name, fn in cls.__dict__.items():
            if name.startswith("_") or not callable(fn):
                continue
            sig = str(inspect.signature(fn)).replace("(self, ", "(").replace("(self)", "()")
            lines.append(f"    def {name}{sig}: ...")
            for ln in (inspect.getdoc(fn) or "").splitlines():
                lines.append(f"        # {ln}" if ln else "        #")
        lines.append("")
    lines += [
        "def mcp_tool(name: str, **arguments) -> dict: ...",
        "    # Call a read tool from inside a script so big results stay in the script:",
        "    # describe_project, describe_effects, verify_output, get_status, list_presets, read_preset, search_api.",
    ]
    return "\n".join(lines) + "\n"

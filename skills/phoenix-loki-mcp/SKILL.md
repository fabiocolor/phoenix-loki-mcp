---
name: phoenix-loki-mcp
description: Operate Filmworkz Phoenix Finish / Nucoda and Filmworkz Loki through the phoenix_loki MCP server (phoenix-loki-mcp / phoenix-loki-cli). Use for Loki DVO batch work (presets, watchfolders, preflight, queueing, frame-by-frame audits and re-rendering bad frames), Phoenix headless work (projects, EDL/AAF conform, DVO/OFX effect chains and layers, Matte Paint strokes and rectangles, .note presets, log DPX export and verification), and looking at DPX frames.
---

# Phoenix & Loki MCP (`phoenix_loki`)

The server works like Blackmagic's built-in DaVinci Resolve MCP: a few tools, a script runner, and a
reference the agent reads from the server. Its own instructions explain the order; in short:

1. `get_status` first: machines, Phoenix/Nucoda versions and GUI lock, Loki nodes and queue.
2. `get_docs` lists workflow recipes (SKILLS.md); fetch the one that fits before writing code.
3. `search_api` / `get_api` for exact methods (`library`), the installed Phoenix command line
   (`phoenix_cli`) and Loki commands (`loki_commands`). Don't guess method names or Phoenix options.
4. `run_script` to act, with the `phoenix` and `loki` objects. Library calls change things for real
   unless `dry_run=True`; when unsure, dry-run and show the user the plan. `run_script_unsafe` only when
   the task needs files, network or other programs.
5. `get_thumbnails` / `get_image` to look at frames, `verify_output` to check renders,
   `describe_project` / `describe_effects` to read Phoenix work without opening it.
6. `get_whats_new` for Phoenix and Loki behaviour newer than your training; `get_docs("SAFETY.md")` for
   what is refused.

For Phoenix Finish 2026.4 and later, see the `Phoenix Finish 2026.4 export batches and auto-fix`
recipe in `get_docs`. Use `phoenix.batch(..., mode="export", project=...)` for a single-process
export batch and `phoenix.auto_fix(project, composition)` for read-only defect measurement.
Export batches default to `--export-mode single`. Use `$f.dpx` with `--frame-padding 7` for numbered DPX.
`apply=True` writes clip effects. Preview it with `dry_run=True` and keep a project copy or backup before applying.

Rules that matter in practice:

- Never work around the Phoenix GUI lock; someone is using the project.
- After every Loki batch, audit the output (`loki.audit`); Loki's own listing hides missing frames.
- Loki sources use `name_[first-last].ext`; outputs are full file patterns (`D:\OUT\SHOT_.dpx`).
- Keep "rendered", "structurally valid" and "visually approved" as separate claims when reporting.
- Matte Paint (`phoenix.paint`) is read and written in the project's databases with Phoenix closed on that
  machine. Follow the SKILLS.md recipe, keep the backup folder it reports, and render the painted frames.

If the `phoenix_loki` tools are not connected, the same tools run from a shell: `phoenix-loki-cli list-tools`
and `phoenix-loki-cli call <tool> --args '{...}'`. When this skill folder has a `server/` folder, run
`python <this folder>/server/run_cli.py` in place of `phoenix-loki-cli`.

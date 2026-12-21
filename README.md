# phoenix-loki-mcp

[![Version](https://img.shields.io/badge/version-0.5.0-blue?style=flat-square)](https://github.com/fabiocolor/phoenix-loki-mcp/releases)
[![Licence](https://img.shields.io/badge/licence-MIT-green?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-lightgrey?style=flat-square)](#requirements)

An MCP server and command-line tool that let AI agents (Codex, Claude, Cursor and others) drive
**Filmworkz Phoenix Finish / Nucoda** and **Filmworkz Loki**: build and check Loki presets and
watchfolders, queue DVO batches, audit every rendered frame and re-render only the bad ones, conform and
export from Phoenix, paint mattes that keep an effect off parts of the picture, and look at the frames.

It follows the design of Blackmagic's built-in DaVinci Resolve MCP: a small set of tools, a script runner,
and an API reference and recipes the agent reads from the server instead of guessing from training data.
Pure Python standard library, no packages to install. It works with the newest Phoenix and earlier
versions.

[![The Python an agent sends on the left, the frames Phoenix writes on the right](assets/documentation/demo-0.5.jpg)](https://github.com/fabiocolor/phoenix-loki-mcp/releases/download/v0.5.0/phoenix-loki-mcp-0.5-16x9.mp4)

[Full video (1080p, 2 min 34 s)](https://github.com/fabiocolor/phoenix-loki-mcp/releases/download/v0.5.0/phoenix-loki-mcp-0.5-16x9.mp4):
an agent cleans a reel in Loki, re-renders one damaged frame, then builds and exports a Phoenix project.
Footage: *Tina, A Girl of Mexico* (1946) and *Europe at Your Window* (1950), Prelinger Archives.

## How an agent uses it

1. `get_status` shows the machines, installed Phoenix/Nucoda versions, whether the Phoenix GUI holds the
   project, and Loki's nodes and queue.
2. `get_docs` lists recipes for common restoration workflows; `search_api` / `get_api` give the exact
   interface: the Python library, the installed Phoenix's own command-line help, and every Loki command.
3. `run_script` runs Python with ready-made `phoenix` and `loki` objects:

```python
jobs = [{"source": r"D:\scans\R1\A001_[0086400-0087000].dpx",
         "output": r"D:\clean\R1\A001\A001_.dpx", "preset_id": "Dry Clean 10bit"}]
check = loki.preflight(jobs)                       # nodes, licences, padding, missing frames, disk space
if check["go"]:
    sub = loki.submit_batch(jobs)
    loki.wait(sub["jobs"][0]["job_id"], timeout_seconds=3600)
    result = loki.audit(source=jobs[0]["source"], output=r"D:\clean\R1\A001", preset_id="Dry Clean 10bit")
```

4. `get_thumbnails` / `get_image` show the frames; `verify_output` checks them; `describe_project` and
   `describe_effects` read a Phoenix project or composition without opening it.

## Tools (16)

| Tool | What it does |
|---|---|
| `get_status` | Machines, Phoenix/Nucoda versions, GUI lock and licence expiry, Loki version, nodes and queue |
| `get_whats_new` | Behaviour of Phoenix and Loki builds as observed on real installations, and this server's changes |
| `get_api` | Reference: `library` (the `phoenix` / `loki` objects), `phoenix_cli` (read from the installed Phoenix), `loki_commands` (all 57 Loki commands and their status) |
| `search_api` | Regex search across those references |
| `get_docs` | `SKILLS.md` recipes, `SAFETY.md` refusals and limits, `LOKI_API.md` |
| `run_script` | Python with `phoenix`, `loki` and `mcp_tool()`; pure modules only, no files, network or processes |
| `run_script_unsafe` | The same with full system access, for tasks that need files or other programs |
| `describe_project` | A Phoenix project's compositions, tracks, clips, sources and locks, from its databases |
| `describe_effects` | The DVO/OFX effects and parameter values in a `.comp`, `.note` or composition |
| `get_image` | One DPX frame as a picture, optionally a region (log shown through a Cineon-to-display approximation) |
| `get_thumbnails` | A labelled grid of frames spread across a folder |
| `verify_output` | DPX structure checks, Loki output-vs-source audit with re-render plan, Loki preflight |
| `list_presets` / `read_preset` | Loki presets and Phoenix `.note` presets |
| `write_preset` / `delete_preset` | Agent presets only: Loki `MCP_...` presets and `Notes\MCP\*.note` |

Tools carry read-only / destructive hints, so your AI client asks before anything changes. The library
behind `run_script` covers everything else: Phoenix projects, media and EDL/AAF conform, composition and
effect editing, effect layers and Matte Paint, renders and exports, batch files and raw command lines; Loki
presets, watchfolders, jobs, audit and repair, node settings and raw commands.

### Phoenix Finish 2026.4

Use `run_script` with `phoenix.batch(commands, mode="export", project="Film")` to run
multiple exports in one process. Each line starts with `--composition` and includes
`--export PATH`. The library adds `--export-mode single` when the line omits an export
mode. For numbered DPX, use a path ending in `$f.dpx` with `--frame-padding 7`. Use `phoenix.auto_fix("Film", "Reel 1")` to measure defects and report
recommended DVOs, or explicitly set `apply=True` to add the effects to the clips.
Both methods accept `dry_run=True` and check the selected executable's live help before
execution. See [examples and CLI calls](src/phoenix_loki_mcp/docs/SKILLS.md#phoenix-finish-20264-export-batches-and-auto-fix).

## Matte Paint without the GUI

A DVO effect in an effect layer can be kept off parts of the picture with Matte Paint. Phoenix keeps that
paint in the project's databases, and `phoenix.paint` reads and writes it there, with Phoenix closed:

```python
project = r"D:\Projects\REEL1"
paint = phoenix.paint("read", project_path=project, composition="R1_final")   # painted frames per clip and layer
done = phoenix.paint("write", project_path=project, composition="R1_final", width=2048, height=1556,
                     strokes=[{"frame": 86412, "points": [[512, 389], [1536, 1167]], "brush_size": 60}],
                     rectangles=[{"frame": 86415, "left": 600, "top": 400, "right": 1400, "bottom": 1000}])
# done["backup"] is the folder to give phoenix.paint("restore", backup=...) to undo this write
```

- It writes brush strokes and soft rectangles, one frame at a time, and reads both back with their points.
  `brush_size` is the brush diameter in picture pixels.
- The clip needs an effect layer. One made in Phoenix works, and so does one made here:
  `phoenix.composition("inject_effect", ..., as_layer=True)` puts the effect in a new layer with its mattes.
- A write is refused while Phoenix runs on that machine or another machine holds the project's lock. Both
  databases are copied to a backup first, changed in one transaction and read back, and `restore` undoes
  that one write.
- How it was checked: the rows it writes are byte for byte what Phoenix saves for the same strokes and
  rectangles, and painted frames were rendered in Nucoda. Unpainted frames came out bit-identical. Inside a
  rectangle the render equals the picture without the effect from 2 pixels inside its border, and nothing
  changes further than about 40 pixels outside it (2048x1556 frame). Under a brush the effect's changes are
  removed, but Phoenix's own brush matte leaves some pixels one 10-bit code value away from the untouched
  picture. Use a rectangle where the result must be exact.
- Always render the painted frames and look at them. The write proves the data, not the picture.

## Requirements

- Python 3.11 or newer on the machine that runs the server. No third-party packages.
- A Windows workstation with Filmworkz Phoenix Finish or Nucoda, licensed for headless use. The newest release and earlier ones back to 2025.4 are supported. Older releases with the same command line may work but are not tested.
- For remote control: OpenSSH Server on the Windows host and key-based SSH from the controlling machine. Python on the Windows host is optional but recommended (faster, more robust than the PowerShell fallback).
- For Loki: a Loki 2025.x/2026.x controller whose WebSocket API (`9092`) is reachable from the server.

## Install

```bash
git clone https://github.com/fabiocolor/phoenix-loki-mcp.git
cd phoenix-loki-mcp
pip install .          # or run in place: PYTHONPATH=src python3 -m phoenix_loki_mcp
```

This installs two commands: `phoenix-loki-mcp` (the MCP stdio server) and `phoenix-loki-cli` (the same tools from a shell).

## Connect your AI clients

```bash
phoenix-loki-cli setup --dry-run    # shows what it would add
phoenix-loki-cli setup              # registers the server with Codex, Cursor, Claude Code and Claude Desktop if present
```

It keeps a backup of each config file it changes. For Claude Desktop you can instead build a one-click
extension with `python3 scripts/build_mcpb.py` and open `dist/phoenix-loki-mcp.mcpb`. Any other MCP client
can launch `phoenix-loki-mcp` as a stdio server.

## Configure targets

A target is one Phoenix workstation and/or Loki controller. Targets live in `~/.config/phoenix-loki-mcp/targets.json` (override with `--config`). No credentials are stored: remote hosts are reached through your existing SSH aliases.

```bash
phoenix-loki-cli call targets_manage --args '{"action":"upsert","name":"grade-ws1","ssh_host":"grade-ws1","phoenix_version":"2026.3","set_default":true}'
phoenix-loki-cli call targets_manage --args '{"action":"upsert","name":"loki-ctl","ssh_host":"loki-ctl","loki_url":"ws://192.0.2.10:9092"}'
```

Useful fields: `transport` (`ssh` or `local`), `ssh_host`, `phoenix_version`, `phoenix_path`, `phoenix_user`, `preferred_app` (`phoenix` or `nucoda`), `loki_url`, `loki_root`, `backend` (`auto`, `python`, `powershell`). Any SSH alias also works directly as a target name without being registered.

## Quick start from a shell

```bash
phoenix-loki-cli list-tools
phoenix-loki-cli call get_status --target grade-ws1
phoenix-loki-cli call search_api --args '{"pattern":"watchfolder"}'
phoenix-loki-cli call run_script --args '{"script":"result = loki.server()"}'
phoenix-loki-cli call get_thumbnails --args '{"folder":"D:\\OUT\\R1"}' --image-out r1.png
```

`phoenix-loki-cli list-tools --ops` lists the internal operations behind the library; `call` runs those too.

## Tested with

| Component | Version | How it was tested |
|---|---|---|
| Nucoda | 2025.4.004 | 0.5 live run through the MCP server: project from a DPX sequence, `describe_project`, `describe_effects`, DVO Dry Clean injected with the version read from the app, log DPX export, `verify_output`, frames compared before and after, notes folder read from the app's prefs. Matte Paint: strokes and rectangles written, rendered and compared pixel by pixel with unpainted and fully painted renders, on a layer made in the GUI and on one made by `inject_effect`, then undone with `restore`. Earlier, live end-to-end run (50 steps): project creation, EDL round trip, effect chaining, DPX/ProRes export, auto-heal, batch files, teardown |
| Phoenix Restoration & Color | 2026.3.001 | 0.5 live run through the MCP server: project from a DPX sequence pattern (size read from the source), DVO Dry Clean added with the version read from the app, log DPX export, `verify_output`, frames, `.note` write/read/delete, licence and folder checks in `get_status` |
| Loki | 2026.1.006 | 0.5 live run through the MCP server and `run_script`: preset create/delete, preflight, render, audit, repair of a damaged output (missing, truncated, empty and "(0)" frames) and promote, thumbnails and frames. Earlier, end to end: preset build/update/clone/delete, watchfolder create/edit/enable with a real drop-in render, preflight, `RenderPreset` with DVO Dust and DVO Dry Clean to 10-bit DPX, partial-range renders, audit of a damaged output and automatic recovery, priority change, cancel |
| Python | 3.14 (controller), 3.x on Windows | Unit suite and live runs |

## Limits

- Phoenix's headless CLI is the ceiling. Interactive grading and anything the CLI does not expose need the GUI. Matte Paint is the exception: it is read and written in the project's databases.
- Matte Paint is written one frame at a time, with one brush size and softness per frame. Animated paint, the Shapes tool and keys are not written. Writing was rendered and checked on Nucoda 2025.4 only. It needs Phoenix closed on that machine, so it cannot paint into a session someone has open.
- `--render-all-frames` exists only from 2026.x; on 2025.x it is omitted with a warning.
- `--interactive-mode` crashes without a console, so multi-step work uses `--batch-file` / `--ops-file` instead.
- Loki's WebSocket API has no authentication. Keep `9092` on a trusted network or VPN.
- Loki names image-sequence sources `name[first-last].ext`, e.g. `D:\IN\SHOT_[0000000-0000011].dpx`, and `output` must be a full file name with an extension (`D:\OUT\SHOT_.dpx`), not just a folder. Loki keeps the source prefix on output frames, and `verify_output` detects that prefix itself.
- Loki's own folder listing reports one range per sequence and hides missing frames, so the audit and preflight read the files themselves: locally when the folder is mounted here, otherwise on the Loki host over SSH.
- A preset's `framePadding` must match the source's digit count or output names come out wrong; preflight and `check_source` on presets catch this.
- Partial renders take source timecodes, not frame numbers. Drop-frame sources are not supported for automatic recovery ranges.
- Loki 2026.1 drops a job when several `RenderPreset` requests arrive within milliseconds (it shows as in progress but never reaches a node). Batches are spaced 2 s apart, and `loki.queue()` flags such jobs under `stalled`. Its `ChangeJobPosition` command is not implemented, so queue order is set with priorities.
- Not exposed on purpose: `CancelAllJobs`, `ClearJobLogs` (job history is the audit trail). Loki's preview/thumbnail commands are untested; `get_image` and `get_thumbnails` read the DPX files instead.
- `run_script`'s checks guard against accidents, not hostile code; it runs on the machine hosting the server.
- A new project takes its size from the first DPX frame unless `width`/`height` are given; Phoenix 2026.x places a smaller source unscaled in a corner of the default 2048x1556 frame.
- `get_status` warns when an app's projects, notes or media cache folder is unreachable (for example a share that is offline); every project command fails with "Unable to open any project" until it is back.
- `inject_effect` and `create_note` look up each effect's version and name from the installed app when you leave them out; a wrong version makes Phoenix keep only a reference to the effect.
- Phoenix's splice wants the first frame file of a sequence. A folder or a `%07d` / `####` pattern is turned into that file for you.
- Phoenix stops with "License Failure" when the installed version has no licence on that machine; `run_script` reports this plainly. Project creation also fails when the app's media cache preference points at a drive that does not exist.

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The suite covers the MCP framing, a live stdio subprocess round trip, a stateful mock Loki WebSocket server, `.comp` effect and layer injection, read-only SQLite inspection, Matte Paint reads, writes, refusals and undo on a synthetic project, DPX verification, redaction and the safety guards. `scripts/install_skill.py` copies the agent skill in `skills/` into local agent profiles (`--root` adds another skills folder). `scripts/build_skill_bundle.py DEST` builds a self-contained copy of the skill with the server inside it, for machines where nothing should be installed (`--manifest FILE` also records its content hash in a JSON manifest).

## Support

phoenix-loki-mcp is free and open source. Developing it is not free, though: inference, AI subscriptions and compute all cost money. If it is useful to you, you can support the work on [Ko-fi](https://ko-fi.com/fabiocolor) or [PayPal](https://paypal.me/fabiocolor). Any help is welcome, and thank you.

## Licence

MIT. See [LICENSE](LICENSE).

This is an independent project. It is not affiliated with or endorsed by Filmworkz. Phoenix, Nucoda and Loki are trademarks of their owners.

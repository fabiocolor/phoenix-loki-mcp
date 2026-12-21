# Safety rules, refusals and known limits

## How changes are approved

Tools are labelled read-only or destructive, and your AI client asks the user before running a
destructive one. `run_script` is destructive: its library calls change things for real unless you pass
`dry_run=True`. When you are unsure what a call will do, run it once with `dry_run=True` and show the
user the plan.

`run_script` checks the script before it runs: it may import only pure modules (math, json, re, datetime,
time, collections, itertools, functools, statistics and a few more), and it refuses private attributes
(names starting with `_`), `open`, `exec`, `eval`, `getattr` and `str.format` (use f-strings). This guards
against accidents; it is not a wall against hostile code. Use `run_script_unsafe` only when the task needs
files, the network or other programs, for example to copy files or run ffmpeg.

## Always refused

| What | Why |
|---|---|
| Any Phoenix command while the GUI holds the project lock | someone is working in it; ask them to close it |
| `--capture-list` on Phoenix FW2026.1 | crashes Phoenix |
| Loki `CancelAllJobs` | empties every queue on a shared render farm; cancel jobs one by one |
| Loki `ClearJobLogs` | erases the job history audits rely on |
| Deleting a Loki preset a watchfolder or queued job uses (unless `force=True`) | the watchfolder or job would fail |
| A watchfolder whose output or move folder sits inside a recursive source | it would render its own output forever |
| Exporting DPX into a folder that already has frames (unless `allow_existing=True`) | Loki and Phoenix would mix or duplicate frames |
| `write_preset` / `delete_preset` outside `MCP_` Loki presets and the `Notes\MCP` folder | agents' own presets stay separate; change other presets through the library |

## Backups

Before a Loki preset or watchfolder is changed or deleted, its previous body is saved to
`~/.config/phoenix-loki-mcp/backups/` on the machine running this server. Audit promotion moves replaced
frames into `<recovery folder>/replaced`; nothing is deleted.

## Network

Loki's port 9092 has no authentication. Keep it on a LAN or VPN (for example Tailscale), never on the
internet. This server stores no passwords or licence keys and removes key-like strings from its output.

## Known limits

- Phoenix has no live scripting API. Everything runs headless through its command line, and only while
  no GUI session holds the project. You cannot drive an open Phoenix session.
- Phoenix project reads (`describe_project`) come from its databases and may lag behind unsaved GUI work.
- Loki's own folder listing hides gaps inside a sequence; audit from the files with `verify_output`.
- Loki partial renders take source timecodes; drop-frame sources are not supported for recovery jobs.
- Loki 2026.1 cannot reorder its queue (ChangeJobPosition is not implemented); use priorities.
- `get_image` / `get_thumbnails` read DPX only (not EXR yet). Log DPX are shown through an approximate
  Cineon-to-display conversion, not a graded or calibrated view.
- Keep "reachable", "structurally valid" and "visually approved" as separate claims when reporting.

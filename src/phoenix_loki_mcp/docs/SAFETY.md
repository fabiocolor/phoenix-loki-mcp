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

Auto-fix measures by default. `apply=True` adds ordinary DVO effects to the existing project's
clip stacks under the GUI lock check. Preview with `dry_run=True`. Keep a project copy or
backup before applying because Phoenix writes directly to the project and the wrapper
does not create a backup. Remove the added effects to undo auto-fix.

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
| Writing or undoing Matte Paint while Phoenix or Nucoda runs on that machine | the paint goes straight into the project's databases, and Phoenix must not have them open |
| Writing Matte Paint into a project locked by another machine | Phoenix there may have it open, and that cannot be checked from here |
| Writing Matte Paint when a database has a journal file, a clip has no effect layer, or the stored paint has a form this server does not know | the project is in use or was not closed cleanly, or the result could not be trusted |
| `mode="add"` paint on a frame that already has paint | it would hide someone's work; use `replace` or `clear` on purpose |
| Undoing a paint write after a painted clip was saved again (unless `force=True`) | the undo would discard that later work |

## Backups

Before a Loki preset or watchfolder is changed or deleted, its previous body is saved to
`~/.config/phoenix-loki-mcp/backups/` on the machine running this server. Audit promotion moves replaced
frames into `<recovery folder>/replaced`; nothing is deleted.

Every Matte Paint write first copies `Effect.sqldb` and `AuxParam.sqldb` to
`C:\ProgramData\phoenix-loki-mcp\paint-backups\<project>\<time>` on the Phoenix machine (or `backup_dir`),
with a receipt of what it changed. Both databases then change in one transaction, each changed row is
compared with what was read before it is replaced, the result is read back, and every other clip is checked
to be unchanged. `phoenix.paint("restore", backup=...)` undoes that one write: it puts the painted clips
back and removes the paint rows the write added. It does not copy the whole files back, because Phoenix
rewrites small housekeeping rows every time it opens a project.

## Network

Loki's port 9092 has no authentication. Keep it on a LAN or VPN (for example Tailscale), never on the
internet. This server stores no passwords or licence keys and removes key-like strings from its output.

## Known limits

- Phoenix has no live scripting API. Everything runs headless through its command line, and only while
  no GUI session holds the project. You cannot drive an open Phoenix session.
- Phoenix project reads (`describe_project`, `phoenix.paint("read")`) come from its databases and may lag
  behind unsaved GUI work.
- Matte Paint writes are the one place this server changes a Phoenix project without Phoenix. A successful
  write proves the data was stored as planned, not that the picture is right: render the painted frames and
  look at them. It writes single-frame brush strokes and soft rectangles only, with one brush size and
  softness per frame, and was rendered and checked on Nucoda 2025.4.
- Loki's own folder listing hides gaps inside a sequence; audit from the files with `verify_output`.
- Loki partial renders take source timecodes; drop-frame sources are not supported for recovery jobs.
- Loki 2026.1 cannot reorder its queue (ChangeJobPosition is not implemented); use priorities.
- `get_image` / `get_thumbnails` read DPX only (not EXR yet). Log DPX are shown through an approximate
  Cineon-to-display conversion, not a graded or calibrated view.
- Keep "reachable", "structurally valid" and "visually approved" as separate claims when reporting.

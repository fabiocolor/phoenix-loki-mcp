# Workflow recipes for Phoenix and Loki

Each section below is a recipe for a common restoration workflow. Recipes are
self-contained, so fetch only the one you need. The code runs in `run_script`
(`phoenix`, `loki` and `mcp_tool` are already there). Replace the example paths
and names with real ones; check them first with the read calls shown.

## Look before you change anything

```python
status = mcp_tool("get_status")            # machines, Phoenix versions and GUI lock, Loki nodes and queue
srv = loki.server()                        # Loki version, nodes, their paths and threads, drives
fx = loki.effects(search="dvo")            # licensed DVO effects with their parameters
result = {"status": status, "nodes": srv["nodes"], "dvo": [(e["name"], e["licensed"]) for e in fx["effects"]]}
```

Phoenix commands only run when nobody has the project open in the Phoenix GUI.
`phoenix.status()` reports the lock; never close someone's session to get past it.

## Batch DVO clean on Loki

Loki Automation presets carry DVO effects. Phoenix's "Send to Loki" / Loki Render carries export settings
without DVOs; don't confuse the two.

1. Build the preset from effect names. Values are checked against this server's catalogue,
   and `check_source` makes sure the output frame-number padding matches the scans.

```python
loki.save_preset("Dry Clean 10bit", effects=[{"effect": "DVO Dry Clean", "params": {"Strength": 1.2, "Mode": "RGB"}}],
                 export_format="dpx", frame_padding=7, check_source=r"D:\scans\R1\A001_[0086400-0087000].dpx")
```

2. Describe each shot as a job and preflight the batch. Do not queue anything while `go` is False.

```python
jobs = [{"source": r"D:\scans\R1\A001_[0086400-0087000].dpx", "output": r"D:\clean\R1\A001\A001_.dpx",
         "preset_id": "Dry Clean 10bit"}]
check = loki.preflight(jobs)
if not check["go"]:
    result = check
else:
    sub = loki.submit_batch(jobs)
    result = [loki.wait(j["job_id"], timeout_seconds=3600)["final_status"] for j in sub["jobs"]]
```

Give `run_script` a `timeout` long enough for the waits, or submit in one script and wait in another.

3. Audit every shot (next recipe).

The source path uses Loki's sequence notation `name_[first-last].ext`; `loki.browse(folder)` lists it.
The output is a full file pattern, not a folder.

## Audit a finished Loki batch and re-render only the bad frames

```python
pairs = [{"source": r"D:\scans\R1\A001_[0086400-0087000].dpx", "output": r"D:\clean\R1\A001"}]
audit = loki.audit(pairs=pairs, preset_id="Dry Clean 10bit", expected_bit_depth=10)
r = audit["results"][0]
result = {"status": audit["status"], "missing": r["missing"], "broken": r["broken"],
          "duplicates": r["collision_files"], "redo_ranges": r["redo_ranges"]}
```

If the audit fails, re-render just the bad ranges into a fresh `_loki_recovery` folder, wait, then swap them in:

```python
audit = loki.audit(pairs=pairs, preset_id="Dry Clean 10bit", submit_recovery=True)
for job in audit["recovery_submitted"]["jobs"]:
    loki.wait(job["job_id"])
rec = audit["results"][0]["recovery"]["recovery_folder"]
prom = loki.promote(source=pairs[0]["source"], output=pairs[0]["output"], recovery_folder=rec)
result = {"promoted": prom["result"]["promoted"], "audit_after": prom["audit_after"]["status"]}
```

`promote` moves the frames it replaces into `<recovery>/replaced`; nothing is deleted. It audits again at the end.
Loki's own folder listing hides gaps, so always audit from the files, never from `loki.browse`.

## Re-render part of a shot by timecode

```python
clip = loki.clip(r"D:\scans\R1\A001_[0086400-0087000].dpx")   # startTimecode and startFrame
result = loki.submit(r"D:\scans\R1\A001_[0086400-0087000].dpx", r"D:\fix\A001\A001_.dpx", "Dry Clean 10bit",
                     in_position="01:00:10:00", out_position="01:00:12:23")
```

In and out points are inclusive SOURCE timecodes. Drop-frame sources are not supported.

## Set up a watchfolder for drop-in processing

```python
result = loki.save_watchfolder("dryclean_r1", source_folder=r"D:\watch\in", output_folder=r"D:\watch\out",
                               move_folder=r"D:\watch\done", move_fail_folder=r"D:\watch\failed",
                               preset_id="Dry Clean 10bit", job_priority=50, recursive=False, enabled=True)
```

A folder dropped into the source renders into `<output>\<folder name>` and the source moves to `move_folder`.
The output and move folders must not sit inside a recursive source. Disable with
`loki.enable_watchfolder(id, enabled=False)`.

## Export log DPX from a Phoenix composition

```python
res = phoenix.render("export_dpx", project="REEL1", composition="R1_final", output_root=r"E:\deliver",
                     bit_depth=10, padding=7, staged=True)
check = phoenix.verify_dpx(r"E:\deliver\R1_final", expected_bit_depth=10, expected_padding=7)
result = {"export": res.get("ok"), "verify": check["status"], "errors": check["errors"]}
```

Frames land in `<output_root>\<composition>`. `staged=True` renders into a separate folder, repairs a few isolated bad frames, verifies, then moves the
frames into place. Filenames are record frame numbers; timecode and Phoenix's private frame number are
written in each header. Then look at the result with the `get_thumbnails` tool.

## Conform an EDL with CDLs and bookmarks in Phoenix

```python
res = phoenix.media("import_edl", project="REEL1", composition="R1_conform", path=r"E:\edl\R1.edl",
                    edl_mode="new", autoconform=True, cdl_layers=True, import_bookmarks=True)
tracks = phoenix.list("tracks", project="REEL1", composition="R1_conform")
result = {"import": res.get("ok"), "tracks": tracks}
```

`phoenix.help("import")` shows every EDL/AAF import option of the installed version.

## Add a DVO effect to clips of a composition

```python
fx = phoenix.list("effects", filter_regex="Dry Clean|Frame Lock")   # "DVO Dry Clean   DvoDust2 (version: 3.0)"
pa = phoenix.list("effect_params", filter_regex="DvoDust2")           # parameter ids, types and ranges
comp = r"C:\ProgramData\phoenix-loki-mcp\work\R1_final.comp"
phoenix.composition("save_comp", project="REEL1", composition="R1_final", comp_path=comp)
info = phoenix.composition("inspect_comp", comp_path=comp)
for i in range(len(info.get("clips", [])) or 1):
    phoenix.composition("inject_effect", comp_path=comp, effect_type="<type id from fx>", clip_index=i,
                        params={"<param id>": 1.2}, new_composition_name="R1_final_dryclean")
result = phoenix.composition("load_comp", project="REEL1", comp_path=comp)
```

Loading creates a new composition, so the original stays untouched. Check the change with the
`describe_effects` tool before loading.

`effect_version` and `gui_name` are read from the installed app when you leave them out (DVO Dry Clean is
`DvoDust2` "3 0" on 2025.4 and 2026.x). Pass them only to force a value. After Phoenix re-saves a composition
it keeps effects as references (type, name, version) without their parameter block; `describe_effects` lists
both forms.

Add `as_layer=True` to put the effect in a new effect layer instead of on the clip itself
(`layer_name` names it). A layer has its own mattes, so the effect can then be kept off parts of the
picture with the next recipe.

To start from media instead, `phoenix.project("create_from_media", project=..., composition=..., source_media=...)`
makes a project and composition with the clip spliced in. For an image sequence give the first frame file,
the folder, or a pattern (`A001_%07d.dpx`); the server passes Phoenix the first frame and Phoenix finds the range. Custom OFX builds: pass `ofx_plugin_path` to `phoenix.render`.

## Keep an effect off parts of the picture (Matte Paint)

Matte Paint on an effect layer protects the painted picture from that layer's effect, for example to stop
DVO Dry Clean from removing something that is not dirt. The paint lives in the project's databases, so it
is read and written there, with Phoenix closed. Work on the project folder (`project_path`), not its name.

```python
project = r"D:\Projects\REEL1"
before = phoenix.paint("read", project_path=project, composition="R1_final", include_unpainted=True)
layers = [(c["record_in"], c["record_out"], [l["layer"] for l in c["layers"]]) for c in before["clips"]]

plan = dict(project_path=project, composition="R1_final", width=2048, height=1556,
            strokes=[{"frame": 86412, "points": [[512, 389], [700, 420], [1536, 1167]], "brush_size": 60}],
            rectangles=[{"frame": 86415, "left": 600, "top": 400, "right": 1400, "bottom": 1000}])
check = phoenix.paint("write", dry_run=True, **plan)        # what it would add, and whether Phoenix is running
done = phoenix.paint("write", **plan)                       # done["backup"] is the undo folder
out = phoenix.render("export_dpx", project="REEL1", composition="R1_final", output_root=r"E:\check\paint",
                     record_in=86410, length=8)
result = {"layers": layers, "check": check, "written": done.get("readback"), "backup": done.get("backup"), "render": out.get("ok")}
```

- `frame` is the record frame on the timeline. Points and boxes are pixels from the top-left corner when
  `width` and `height` are given, otherwise 0 to 1. `brush_size` is the brush diameter in picture pixels.
  `softness` runs from 0 (hard edge, protects out to about nine tenths of the radius) to 1 (fades from a
  quarter to three quarters of the radius). Leave it out for Phoenix's default.
- One brush size and softness per frame. Paint the same thing on several frames by repeating it per frame.
- A rectangle is exact: inside it the render equals the picture without the effect. A brush removes the
  effect's changes but can leave pixels one code value off, so prefer a rectangle when exactness matters.
- The clip needs an effect layer. `include_unpainted=True` on a read lists every clip's layers. If a clip
  has none, add the effect with `inject_effect(..., as_layer=True)` and load the composition first. When a
  clip has several layers, name one with `layer=`.
- `mode="add"` (default) refuses frames that already have paint. `mode="replace"` replaces all paint of the
  clips it touches. `mode="clear"` with `record_in` and `record_out` removes paint in that range.
- The write is refused while Phoenix or Nucoda runs on that machine, or when another machine holds the
  project's lock. Ask the person to close it. Never stop someone's session.
- `phoenix.paint("restore", backup=done["backup"])` undoes that one write. It is refused when a painted
  clip has been saved again since, unless `force=True`.
- Then render the painted frames and look at them (`get_image`, `get_thumbnails`). Report "written and read
  back" and "looks right in the render" as two separate things.

`phoenix.paint("read", ..., include_points=True)` returns the stroke points and rectangle boxes of existing
paint, for example to copy an operator's paint to another version of a reel. Paint also travels inside a
composition saved with `save_comp`: Phoenix makes new paint rows when it loads the file.

## Check a delivery folder

```python
v = mcp_tool("verify_output", kind="dpx", folder=r"E:\deliver\R1", expected_bit_depth=10)
result = {k: v.get(k) for k in ("status", "file_count", "first_frame", "last_frame", "first_timecode", "errors")}
```

Then call `get_thumbnails` on the folder to look at the pictures, and `get_image` for any frame that looks wrong.

## Summarise a Phoenix project without opening it

```python
p = mcp_tool("describe_project", project_path=r"D:\Projects\REEL1")
result = {"compositions": [(c["name"], c.get("clip_count")) for c in p.get("compositions", [])],
          "locked_by": p.get("locks"), "offline_sources": p.get("offline_sources")}
```

## Tune a Loki render node

```python
s = loki.node_settings()                              # read: threads, memory pool, default paths
result = loki.node_settings(render_dvo_threads=28)    # change one value; the rest stay as they are
```

## Phoenix GUI shortcuts (when a person or desktop-control agent drives the GUI)

Prefer the headless library. Open the Phoenix GUI only for real visual work (for example grading) in an
exclusive session; headless commands then wait for the lock. Verified on FW2025_4 and FW2026.x:

- `P` mark shot under playhead; `Shift+I` go to In
- `Left` / `Right` previous / next frame; `Shift+Left` / `Shift+Right` back / forward one second
- `L` / `K` play / stop; `F` fit viewer; `=` / `-` zoom
- `F6` toggle the configured comparison (e.g. Red Difference); `E` toggle Base / Output
- `Ctrl+S` save; `Ctrl+Z` / `Ctrl+Shift+Z` undo / redo; `F1` Library
- Numeric fields: `Ctrl+A` moves to the start; `Ctrl+A` then `Shift+End` selects

## Phoenix Finish 2026.4 export batches and auto-fix

Call these methods through the MCP `run_script` tool. Both require the selected executable
to advertise the corresponding option in its live help. An older executable gives a
version requirement before the feature runs. `dry_run=True` previews arguments without
launching Phoenix or checking its version.

### Export several outputs in one process

```python
result = phoenix.batch(
    ['--composition "Reel 1" --export "D:\\Out\\R1\\$f.dpx" --frame-padding 7 --export-format rgb10_log',
     '--composition "Reel 2" --export "D:\\Out\\R2\\$f.dpx" --frame-padding 7 --export-format rgb10_log'],
    mode="export", project="Film", dry_run=True,
)
```

Set `dry_run=False` to export. Each command starts with `--composition` and includes
`--export PATH`. The library adds `--export-mode single` if the line omits an export mode
and keeps any explicit mode. Dry-run shows the resulting file. For numbered DPX sequences,
use a filename template such as `$f.dpx` with `--frame-padding 7`. Phoenix Finish 2026.4.007
can use a printf-style DPX export name literally, including the `%07d` in the output folder
and frame names. Blank entries and comment lines starting with `#` are ignored. Use
separate output paths and check the exported files afterwards. Export mode passes native
options straight through and does not use the individual DPX export helper's collision
check or verification. `mode="batch"` and `mode="ops"` keep their existing behavior.

### Measure defects and apply recommended effects

```python
result = phoenix.auto_fix("Film", "Reel 1", source=True, record_in=1001, length=96)
```

By default Phoenix measures with the existing effects in place. Use `source=True` to measure
before those effects. Omit `record_in` and `length` to measure the whole composition.
The `autofix` array preserves each report line's payload as `message` and extracts recognizable
`key=value` fields into `fields`, converting numeric values when possible. Free-form lines
still appear in the array. GPU and VRAM diagnostics are removed before results are parsed.

Use `apply=True, dry_run=True` to preview the write. Before applying, keep a verified project
copy or backup. This command does not make a backup. Once approved in the client, use
`apply=True` without dry-run to add Phoenix's recommended DVO effects to the clips.
The wrapper checks that the project and composition exist and refuses to run while the GUI
lock is active. To undo, remove the effects that auto-fix added from the clip stacks.

The companion CLI accepts the same options as JSON:

```sh
phoenix-loki-cli call phoenix_batch --args '{"project":"Film","mode":"export","commands":["--composition \"Reel 1\" --export \"D:\\Out\\R1\\$f.dpx\" --frame-padding 7"],"dry_run":true}'
phoenix-loki-cli call phoenix_auto_fix --args '{"project":"Film","composition":"Reel 1","source":true,"record_in":1001,"length":96}'
```

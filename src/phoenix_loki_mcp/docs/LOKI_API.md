# Loki WebSocket API reference

Loki 2026.1 serves a WebSocket API on port 9092. Every command is one frame
`{"commandName": NAME, "data": "<JSON object as a string>"}`, plus an envelope field
`nodeId` for commands aimed at one render node. Replies carry `data`; an error reply
has `error: true` and the message in `data.Message`.

In a script, prefer the `loki` library methods (get_api api="library"). They add
the checks Loki doesn't make. Send a raw command with `loki.command(NAME, data, node_id)`.

Status values:
- **available**: tested live on Loki 2026.1.006 and accepted by `loki.command`.
- **blocked**: always refused.
- **not exposed**: present in Loki but not yet tested here, so `loki.command` refuses it.
- **not implemented**: Loki answers that the method is not implemented.

Coverage: 57 commands in Loki 2026.1: 32 available, 2 blocked, 1 not implemented, 22 not exposed.

## Server and nodes

### GetLokiServerVersion
available. No data. Returns the server version string.

### GetLokiType
available. No data.

### GetConnectedNodesList
available. No data. Each node has `id` (use as `nodeId`), name and state.

### GetDrivesInfo
available. No data. Drives with total and free space.

### GetNodePaths
available. Envelope `nodeId`. Returns the node's output and cache paths. Library: `loki.node_settings()`.

### SetNodePaths
available. Envelope `nodeId`; data `{outputPath, cachePath}`. Library: `loki.node_settings(output_path=..., cache_path=...)`.

### GetRenderingPreferences
available. Envelope `nodeId`. Returns renderFrameThreads, renderTileThreads, renderDVOThreads, imageMemoryPool (MB).

### SetRenderingPreferences
available. Envelope `nodeId`; same fields as GetRenderingPreferences. Library: `loki.node_settings(render_dvo_threads=...)`.

### GetNodes, GetNodeMacAddress, SetNodeAllPaths
not exposed.

## Effects, formats and sources

### GetEffectsWithParams
available. No data. Every effect: `id`, `name`, `nameShort`, `version`, `licensed`, and `params` with type
(Bool, Int, Float, Enum), range and enumerators. Examples: DVO Dry Clean is `DvoDust2` (fStrength 0..2,
nMode Luma/RGB); DVO Dust is `ASC3`. Library: `loki.effects(search)`.

### GetEffects
not exposed (GetEffectsWithParams covers it).

### GetExportOptions
available. Data `{width, height, framerate, pixelDataType, pixelFormatType, scanType}`. `framerate` must be
a string such as "24.000". pixelDataType 6 = 10-bit; pixelFormatType 2 = RGB. Library: `loki.export_formats()`.

### GetSourceClipData
available. Data `{source}`: a sequence such as `D:\shots\A001_[0086400-0087000].dpx` or a movie file.
Returns clipRange (start/end counted from 0), `startFrame` (the first file number), `startTimecode`
{hour, minute, second, frame, timecodeString}, framerate ("24.000"), isDropFrame and imageSizeAndFormat.
Library: `loki.clip(source)`.

### GetPathContents
available. Data `{path}`. Items with `isSource` / `isFolder`. A sequence is listed as one range and gaps
inside it are NOT shown; a "(0)" duplicate shows as a separate item. Library: `loki.browse(path)`.

### CreateFolder
available. Data `{path}`.

### GetCurrentFolder, SetCurrentFolder, GetCurrentFolderContents
not exposed.

### GetPreviewImages, GetOriginalImages, GetFrame, GetSourceClip, GetPreviewClip, GetPreviewClipWithPreset, GetSourceClipWithPreset
not exposed. To look at frames use the `get_image` and `get_thumbnails` tools.

## Presets

### GetPresets
available. No data. Preset names and ids.

### GetPresetsDetailed
available. No data. Full preset bodies; `presetData` arrives as unescaped JSON inside a string (the
library repairs it). Library: `loki.presets()`, `loki.preset(name)`.

### CreatePreset, UpdatePreset
available. Data (flat): `{name, sameAsSource, sceneDetect, framePadding, inputFx: [{id, normalize, version,
params: {}}], exportParams: {exportFormatId, name, container, params: [{id, value}]}}`. Export param values
are strings. Library: `loki.save_preset(...)`, which builds and checks this body from effect names.

### DeletePreset
available. Data `{name}`. Library: `loki.delete_preset(name)` refuses presets still used by a watchfolder or job.

### SavePreset
not exposed.

### GetPresetDetail
not exposed: Loki 2026.1 answers "unknown command".

## Jobs

### RenderPreset
available. Data `{source, output, presetId, priority, inPosition?, outPosition?}`. `output` is a full file
pattern (`D:\out\A001_.dpx`). In/out are inclusive SOURCE timecodes "HH:MM:SS:FF"; frame numbers are
refused. The reply is the whole queue, not the new job. Jobs sent within milliseconds of each other can
stall (one shows "in progress" forever): space submissions about 2 s apart. Library: `loki.submit()` and
`loki.submit_batch()` handle both.

### GetQueuedJobs, GetInProgressJobs, GetCompletedJobs, GetFailedJobs
available. No data. Library: `loki.queue()` also flags stalled jobs.

### GetJobStatus
available. Data `{jobId, statusLevel}`; statusLevel statusOnly | statusBasic | statusFull.

### CancelJob
available. Data `{jobId}`. Can take more than 10 s to answer.

### ChangeJobPriority
available. Data `{jobId, priority}`; higher runs first.

### ChangeJobPosition
not implemented: Loki 2026.1 answers "The method or operation is not implemented". Use priorities.

### RenderClip, RenderClipWithEffects, ExportFileFromSpecAndContent, GetFailedAndCompleted, GetProgressAndQueued
not exposed.

### CancelAllJobs
blocked: one call empties every queue on a shared render farm.

### ClearJobLogs
blocked: erases the job history that audits rely on.

## Watchfolders

Stored as `C:\Loki 2.0\root\watchFolders\<id>.json`; changes take effect without restarting Loki.

### GetWatchFolders
available. No data. Fields: id, sourceFolder, outputFolder, moveFolder, moveFailFolder, appendName,
jobPriority, presetId, enabled, recursive.

### CreateWatchFolder, UpdateWatchFolder
available. Data: the fields above; the key is `id` (not watchFolderId). Library: `loki.save_watchfolder()`
refuses loops (output inside a recursive source), duplicate watches and missing presets.

### EnableWatchFolder, DisableWatchFolder, DeleteWatchFolder
available. Data `{id}`.

### WatchFolderRender
not exposed.

A watchfolder renders a dropped folder into `<outputFolder>\<subfolder>` with the source file names and then
moves the source to moveFolder.

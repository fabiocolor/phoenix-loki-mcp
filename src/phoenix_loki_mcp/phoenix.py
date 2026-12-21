"""Filmworkz Phoenix Finish / Nucoda native headless CLI automation engine.

Drives `phoenix_finish.exe` / `nucoda.exe` locally on Windows or remotely over
SSH using UTF-16LE `-EncodedCommand` PowerShell invocations.

Built-in safety & reliability guarantees (learned from production lab use):
- Always enforces native `--testlock` before project/export mutations.
- Cleans up leaked `--testlock` child processes on FW2026.1 without touching
  any existing GUI or unrelated headless PID.
- Uses exact-PID timeout bounding (`ProcessStartInfo` + async stdout/stderr
  draining) so a hung invocation never kills another session.
- Blocks `--capture-list` on FW2026.1 (documented crash).
- Redacts license/activation keys and tokens from all returned output.
- Supports single-process `--batch-file` execution, `.comp` DVO/OFX effect
  injection, zero-launch SQLite project inspection, and DPX header verification.
"""

from __future__ import annotations

import base64
import os
import re
import uuid
from pathlib import Path
from typing import Any

from .comp import (
    build_format_spec,
    build_note_file,
    inject_effect_into_comp,
    inspect_phoenix_project_local,
    parse_comp_summary,
    parse_param_layout_configs,
    update_effect_params_in_text,
)
from .config import TargetSpec, filter_safe_lines, redact_sensitive
from .dpx import verify_dpx_folder_local, verify_dpx_folder_remote
from .transport import WindowsTransport, ps_array, ps_quote
from .win_py import dispatch_win_py

# Shared PowerShell helper snippet injected into Phoenix CLI calls.
_PS_PHOENIX_HELPERS = r"""
function Get-PhoenixVersionFromFolder {
    param([string]$Name)
    if ($Name -match '^(?:FW)?(?<maj>\d{4})[_\.](?<min>\d+)$') {
        return [version]("{0}.{1}" -f $Matches.maj, $Matches.min)
    }
    return [version]'0.0'
}

function Get-PhoenixCandidates {
    $roots = @('C:\Program Files\Phoenix', 'C:\Program Files\Nucoda')
    $items = @()
    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
        foreach ($exeName in @('phoenix_finish.exe', 'nucoda.exe')) {
            foreach ($file in @(Get-ChildItem -LiteralPath $root -Recurse -File -Filter $exeName -ErrorAction SilentlyContinue)) {
                $folderName = $file.Directory.Name
                $ver = Get-PhoenixVersionFromFolder -Name $folderName
                $items += [pscustomobject]@{
                    app = if ($exeName -eq 'phoenix_finish.exe') { 'phoenix' } else { 'nucoda' }
                    version = $ver.ToString(2)
                    version_obj = $ver
                    folder = $folderName
                    path = $file.FullName
                    file_version = if ($file.VersionInfo.FileVersion) { $file.VersionInfo.FileVersion } else { $file.VersionInfo.ProductVersion }
                    last_write_utc = $file.LastWriteTimeUtc.ToString('o')
                }
            }
        }
    }
    return @($items | Sort-Object @{Expression={if ($_.app -eq 'phoenix') {0} else {1}}}, @{Expression={$_.version_obj}; Descending=$true}, @{Expression={$_.last_write_utc}; Descending=$true})
}

function Resolve-PhoenixExe {
    param([string]$ExplicitPath, [string]$RequestedVersion, [string]$PreferredApp = 'phoenix')
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (-not (Test-Path -LiteralPath $ExplicitPath -PathType Leaf)) {
            throw "Configured Phoenix executable not found: $ExplicitPath"
        }
        return (Resolve-Path -LiteralPath $ExplicitPath).Path
    }
    $cands = @(Get-PhoenixCandidates)
    if ($cands.Count -eq 0) {
        throw 'No Phoenix Finish or Nucoda executable found under C:\Program Files\Phoenix or C:\Program Files\Nucoda.'
    }
    if (-not [string]::IsNullOrWhiteSpace($PreferredApp)) {
        $filtered = @($cands | Where-Object { $_.app -eq $PreferredApp })
        if ($filtered.Count -gt 0) { $cands = $filtered }
    }
    if (-not [string]::IsNullOrWhiteSpace($RequestedVersion)) {
        $norm = ($RequestedVersion -replace '^FW', '') -replace '_', '.'
        $wanted = [version]$norm
        $match = $cands | Where-Object { $_.version_obj -eq $wanted } | Select-Object -First 1
        if (-not $match) { throw "Requested Phoenix/Nucoda version $RequestedVersion was not found." }
        return $match.path
    }
    return $cands[0].path
}

function ConvertTo-WinArg {
    param([AllowEmptyString()][string]$Value)
    if ($null -eq $Value -or $Value.Length -eq 0) { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $sb = New-Object Text.StringBuilder
    [void]$sb.Append('"')
    $bs = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq '\') { $bs++; continue }
        if ($ch -eq '"') {
            [void]$sb.Append('\' * (($bs * 2) + 1))
            [void]$sb.Append('"')
        } else {
            if ($bs -gt 0) { [void]$sb.Append('\' * $bs) }
            [void]$sb.Append($ch)
        }
        $bs = 0
    }
    if ($bs -gt 0) { [void]$sb.Append('\' * ($bs * 2)) }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Invoke-PhoenixProc {
    param(
        [Parameter(Mandatory=$true)][string]$Executable,
        [Parameter(Mandatory=$true)][string[]]$Arguments,
        [int]$TimeoutSeconds = 120,
        [string]$OfxPluginPath = ''
    )
    $beforeIds = @(Get-CimInstance Win32_Process -Filter "Name='phoenix_finish.exe' OR Name='nucoda.exe'" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty ProcessId)
    $proc = $null
    $sw = [Diagnostics.Stopwatch]::StartNew()
    try {
        $psi = New-Object Diagnostics.ProcessStartInfo
        $psi.FileName = $Executable
        $psi.WorkingDirectory = Split-Path -Parent $Executable
        $psi.Arguments = (@($Arguments | ForEach-Object { ConvertTo-WinArg -Value ([string]$_) }) -join ' ')
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        if (-not [string]::IsNullOrWhiteSpace($OfxPluginPath)) {
            $existingOfx = $env:OFX_PLUGIN_PATH
            $psi.EnvironmentVariables['OFX_PLUGIN_PATH'] = if ([string]::IsNullOrWhiteSpace($existingOfx)) { $OfxPluginPath } else { "$OfxPluginPath;$existingOfx" }
        }
        $proc = New-Object Diagnostics.Process
        $proc.StartInfo = $psi
        if (-not $proc.Start()) { throw "Failed to start $Executable" }
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        $done = if ($TimeoutSeconds -gt 0) { $proc.WaitForExit($TimeoutSeconds * 1000) } else { $proc.WaitForExit(); $true }
        if (-not $done) {
            $timedPid = $proc.Id
            try { $proc.Kill(); $proc.WaitForExit() } catch {}
            throw "Phoenix command timed out after ${TimeoutSeconds}s (stopped exact PID $timedPid)."
        }
        $proc.WaitForExit()
        $code = $proc.ExitCode
        $stdout = $outTask.Result
        $stderr = $errTask.Result
    } finally {
        $sw.Stop()
        if ($proc) { $proc.Dispose() }
    }
    $cleanedPids = @()
    if ($Arguments -contains '--testlock') {
        $leaked = @(Get-CimInstance Win32_Process -Filter "Name='phoenix_finish.exe' OR Name='nucoda.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.ProcessId -notin $beforeIds -and $_.CommandLine -match '(?i)--testlock' })
        foreach ($lp in $leaked) {
            try { Stop-Process -Id $lp.ProcessId -Force -ErrorAction SilentlyContinue; $cleanedPids += $lp.ProcessId } catch {}
        }
    }
    $lines = @()
    foreach ($blob in @($stdout, $stderr)) {
        if (-not [string]::IsNullOrWhiteSpace($blob)) {
            $lines += @($blob -split '\r?\n' | Where-Object { $_.Length -gt 0 })
        }
    }
    return [pscustomobject]@{
        exit_code = $code
        duration_seconds = [math]::Round($sw.Elapsed.TotalSeconds, 3)
        lines = $lines
        cleaned_testlock_pids = $cleanedPids
    }
}

function Assert-PhoenixCliFeatures {
    param([string]$Executable, [string[]]$Arguments)
    $features = @(@('--auto-fix', '--export-batch') | Where-Object { $_ -in $Arguments })
    if ($features.Count -eq 0) { return }
    $helpResult = Invoke-PhoenixProc -Executable $Executable -Arguments @('--help') -TimeoutSeconds 30
    foreach ($feature in $features) {
        $pattern = '^\s*' + [regex]::Escape($feature) + '(?=\s|$)'
        if ($helpResult.exit_code -ne 0 -or -not ($helpResult.lines -match $pattern)) {
            throw "$feature requires Phoenix Finish 2026.4 or later. The selected executable does not advertise it in --help: $Executable"
        }
    }
}

function Assert-PhoenixAutoFixTarget {
    param([string]$Executable, [string]$UserName, [string]$Project, [string]$Composition)
    $projectList = Invoke-PhoenixProc -Executable $Executable -Arguments @('--user', $UserName, '--list') -TimeoutSeconds 30
    $projectPattern = '^\s*\d+:\s*' + [regex]::Escape($Project) + '(?:\s+\(online\))?(?:\s+-\s+.*)?\s*$'
    if ($projectList.exit_code -ne 0 -or -not ($projectList.lines -cmatch $projectPattern)) {
        throw "Auto-fix needs an existing online project. Could not verify '$Project' in --list."
    }
    $compList = Invoke-PhoenixProc -Executable $Executable -Arguments @('--user', $UserName, '--project', $Project, '--list') -TimeoutSeconds 30
    $compPattern = '^\s*\d+:\s*' + [regex]::Escape($Composition) + '(?:\s+\(online\))?(?:\s+-\s+.*)?\s*$'
    if ($compList.exit_code -ne 0 -or -not ($compList.lines -cmatch $compPattern)) {
        throw "Auto-fix needs an existing composition. Could not verify '$Composition' in '$Project'."
    }
}

function Assert-PhoenixUnlocked {
    param([string]$Executable, [int]$LockTimeoutSeconds = 30)
    $r = Invoke-PhoenixProc -Executable $Executable -Arguments @('--testlock') -TimeoutSeconds $LockTimeoutSeconds
    if ($r.exit_code -eq 1) {
        throw 'Phoenix GUI lock is active (--testlock returned 1). Close the interactive GUI before running headless operations.'
    }
    if ($r.exit_code -ne 0) {
        throw "Phoenix --testlock returned unexpected exit code $($r.exit_code)."
    }
    return $r
}
"""


def _flag_licence(raw: dict[str, Any]) -> dict[str, Any]:
    """Say plainly when Phoenix stopped because it has no licence on this machine."""
    lines = raw.get("lines") if isinstance(raw.get("lines"), list) else []
    if any("License Failure" in str(ln) or "No valid license found" in str(ln) for ln in lines):
        raw["ok"] = False
        raw["licence_failure"] = True
        raw["error"] = ("Phoenix has no valid licence for this version on this machine (License Failure). "
                        "Try another installed version or app (get_status lists them) or another machine; "
                        "licences are managed in Filmworkz's licence tool, not through this server.")
    elif raw.get("exit_code") not in (None, 0) and not raw.get("error"):
        # Give the agent Phoenix's own reason (e.g. "No files found matching ...") instead of just an exit code.
        why = [str(ln).strip() for ln in lines
               if re.search(r"error|no files|not found|failed|cannot|invalid", str(ln), re.I)
               and "Archive.Lex" not in str(ln)]
        raw["ok"] = False
        raw["error"] = f"Phoenix exited with code {raw.get('exit_code')}" + (f": {why[-1]}" if why else "")
    return raw


def _strip_ansi(line: str) -> str:
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)


_GPU_DIAGNOSTIC = re.compile(
    r"^\s*\[(?:GPUCAPS|gpuPipeline|VRAM_BUDGET|POOL_[^\]]*|RESIDENCY|GUSDIAG[^\]]*)\]", re.I
)
_AUTOFIX_FIELD = re.compile(r'(?<![^\s,;])([\w.-]+)\s*=\s*("(?:[^"\\]|\\.)*"|[^\s,;]+)')


def _parse_autofix(lines: list[str]) -> list[dict[str, Any]]:
    records = []
    for line in lines:
        match = re.match(r"^\s*\[AUTOFIX\]\s*(.*)$", _strip_ansi(line))
        if not match:
            continue
        message = match[1]
        fields: dict[str, Any] = {}
        for name, value in _AUTOFIX_FIELD.findall(message):
            if re.fullmatch(r"[+-]?[0-9]+", value):
                fields[name] = int(value)
            elif re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
                number = float(value)
                fields[name] = number if abs(number) != float("inf") else value
            else:
                fields[name] = value[1:-1] if value.startswith('"') else value
        records.append({"message": message, "fields": fields})
    return records


def _clean_cli_output(
    raw: dict[str, Any], *, max_lines: int = 300, autofix: bool = False
) -> dict[str, Any]:
    lines = [str(line) for line in _as_list(raw.get("lines"))
             if not _GPU_DIAGNOSTIC.match(_strip_ansi(str(line)))]
    if autofix:
        # Measurements earlier in a long run still belong in the structured report.
        raw["autofix"] = _parse_autofix([redact_sensitive(line) for line in lines])
    if "lines" in raw:
        raw["lines"] = filter_safe_lines(lines, max_lines=max_lines)
    if raw.get("error"):
        raw["error"] = redact_sensitive(str(raw["error"]))
    return raw


def _as_list(val: Any) -> list[Any]:
    """Normalize PowerShell 5.1 ConvertTo-Json array quirks (single-element unwrap or `{}` for empty `@()`)."""
    if val is None or val == {}:
        return []
    if isinstance(val, list):
        return val
    return [val]


def _parse_list_lines(lines: list[str]) -> list[dict[str, Any]]:
    """Parse Phoenix `--list` output lines like `1: MyProject (online) - D:\\Phoenix\\MyProject`."""
    items: list[dict[str, Any]] = []
    for raw in lines:
        clean = _strip_ansi(raw).strip()
        m = re.match(r"^(?P<idx>\d+):\s*(?P<name>.+?)(?:\s+-\s+(?P<detail>.+))?$", clean)
        if not m:
            continue
        name = m.group("name").strip()
        detail = (m.group("detail") or "").strip() or None
        availability = None
        av_m = re.match(r"^(?P<clean>.+?)\s+\((?P<avail>online|offline)\)$", name, flags=re.IGNORECASE)
        if av_m:
            name = av_m.group("clean").strip()
            availability = av_m.group("avail").lower()
        items.append(
            {
                "index": int(m.group("idx")),
                "name": name,
                "detail": detail,
                "availability": availability,
            }
        )
    return items


class PhoenixClient:
    """High-level controller for Filmworkz Phoenix Finish / Nucoda on a target host."""

    def __init__(self, target: TargetSpec):
        self.target = target
        self.transport = WindowsTransport(target)

    def _run_cli(
        self,
        arguments: list[str],
        *,
        user: str | None = None,
        phoenix_version: str | None = None,
        phoenix_path: str | None = None,
        preferred_app: str | None = None,
        require_unlocked: bool = True,
        lock_timeout: int = 30,
        timeout: int = 180,
        ofx_plugin_path: str = "",
        include_user_flag: bool = True,
        auto_fix_target: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        eff_version = phoenix_version or self.target.phoenix_version or ""
        eff_path = phoenix_path or self.target.phoenix_path or ""
        eff_user = user or self.target.phoenix_user or "Default"
        eff_app = preferred_app or self.target.preferred_app or "phoenix"

        # Guard: FW2026.1 crashes on --capture-list
        if "--capture-list" in arguments and ("2026.1" in eff_version or "2026_1" in eff_version or "FW2026_1" in eff_path):
            raise ValueError("--capture-list is blocked on Phoenix FW2026.1 due to a documented native crash.")

        full_args = (["--user", eff_user] if include_user_flag else []) + [str(a) for a in arguments]
        autofix = "--auto-fix" in full_args
        gated = autofix or "--export-batch" in full_args
        require_unlocked = require_unlocked or gated
        transport_timeout = max(timeout + lock_timeout + 30, 90) + (30 if gated else 0)
        target_check = ""
        if auto_fix_target:
            project, composition = auto_fix_target
            target_check = (
                f"Assert-PhoenixAutoFixTarget -Executable $exe -UserName {ps_quote(eff_user)} "
                f"-Project {ps_quote(project)} -Composition {ps_quote(composition)}"
            )
            transport_timeout += 60
        if self.transport.use_python():
            raw = self.transport.run_win_py(
                "run_cli",
                {
                    "phoenix_path": eff_path,
                    "phoenix_version": eff_version,
                    "preferred_app": eff_app,
                    "arguments": full_args,
                    "require_unlocked": require_unlocked,
                    "lock_timeout": int(lock_timeout),
                    "timeout": int(timeout),
                    "ofx_plugin_path": ofx_plugin_path,
                    **({"auto_fix_target": [eff_user, *auto_fix_target]} if auto_fix_target else {}),
                },
                timeout=transport_timeout,
            )
            return _flag_licence(_clean_cli_output(raw, autofix=autofix))

        lock_stmt = (
            f"$lockCheck = Assert-PhoenixUnlocked -Executable $exe -LockTimeoutSeconds {int(lock_timeout)}"
            if require_unlocked
            else "$lockCheck = $null"
        )

        script = (
            _PS_PHOENIX_HELPERS
            + f"""
            $exe = Resolve-PhoenixExe -ExplicitPath {ps_quote(eff_path)} -RequestedVersion {ps_quote(eff_version)} -PreferredApp {ps_quote(eff_app)}
            $runArgs = {ps_array(full_args)}
            if ({ps_quote("--capture-list")} -in $runArgs -and $exe -match 'FW2026_1') {{
                throw '--capture-list is blocked on Phoenix FW2026_1 due to a documented native crash.'
            }}
            $warnings = @()
            if ({ps_quote("--render-all-frames")} -in $runArgs) {{
                $vObj = Get-PhoenixVersionFromFolder -Name (Split-Path -Leaf (Split-Path -Parent $exe))
                if ($vObj -gt [version]'0.0' -and $vObj -lt [version]'2026.0') {{
                    $runArgs = @($runArgs | Where-Object {{ $_ -ne '--render-all-frames' }})
                    $warnings += "--render-all-frames requires Phoenix/Nucoda 2026.x+; omitted on $((Split-Path -Leaf (Split-Path -Parent $exe)))."
                }}
            }}
            {lock_stmt}
            Assert-PhoenixCliFeatures -Executable $exe -Arguments $runArgs
            {target_check}
            $run = Invoke-PhoenixProc -Executable $exe -Arguments $runArgs -TimeoutSeconds {int(timeout)} -OfxPluginPath {ps_quote(ofx_plugin_path)}
            $result = [ordered]@{{
                ok = ($run.exit_code -eq 0)
                executable = $exe
                arguments = $runArgs
                exit_code = $run.exit_code
                duration_seconds = $run.duration_seconds
                lines = @($run.lines)
                cleaned_testlock_pids = if ($lockCheck) {{ @($lockCheck.cleaned_testlock_pids) }} else {{ @() }}
            }}
            if ($warnings.Count -gt 0) {{ $result['warnings'] = $warnings }}
            """
        )
        raw = self.transport.run_powershell_json(script, timeout=transport_timeout)
        return _flag_licence(_clean_cli_output(raw, autofix=autofix))

    def discover(self, *, check_lock: bool = True, lock_timeout: int = 20) -> dict[str, Any]:
        """Discover Phoenix/Nucoda installations, active processes, Reprise feature names, and GUI lock."""
        eff_version = self.target.phoenix_version or ""
        eff_path = self.target.phoenix_path or ""
        eff_app = self.target.preferred_app or "phoenix"
        if self.transport.use_python():
            return self.transport.run_win_py(
                "discover",
                {
                    "target": self.target.name,
                    "phoenix_path": eff_path,
                    "phoenix_version": eff_version,
                    "preferred_app": eff_app,
                    "user": self.target.phoenix_user or "Default",
                    "check_lock": bool(check_lock),
                    "lock_timeout": int(lock_timeout),
                },
                timeout=lock_timeout + 30,
            )
        check_lock_flag = "$true" if check_lock else "$false"
        script = (
            _PS_PHOENIX_HELPERS
            + f"""
            $cands = @(Get-PhoenixCandidates | ForEach-Object {{
                [ordered]@{{
                    app = $_.app
                    version = $_.version
                    folder = $_.folder
                    path = $_.path
                    file_version = $_.file_version
                    last_write_utc = $_.last_write_utc
                }}
            }})
            $selected = $null
            if ($cands.Count -gt 0) {{
                try {{ $selected = Resolve-PhoenixExe -ExplicitPath {ps_quote(eff_path)} -RequestedVersion {ps_quote(eff_version)} }} catch {{ $selected = $cands[0].path }}
            }}
            $procs = @(Get-CimInstance Win32_Process -Filter "Name='phoenix_finish.exe' OR Name='nucoda.exe'" -ErrorAction SilentlyContinue | ForEach-Object {{
                $cl = [string]$_.CommandLine
                $mode = if ($cl -match '(?i)--export\\b') {{ 'export' }} elseif ($cl -match '(?i)--render-output\\b') {{ 'render-output' }} elseif ($cl -match '(?i)--testlock\\b') {{ 'testlock' }} else {{ 'gui' }}
                [ordered]@{{
                    name = $_.Name
                    pid = $_.ProcessId
                    session_id = $_.SessionId
                    mode = $mode
                }}
            }})
            $features = @()
            $repriseDir = 'C:\\ProgramData\\Reprise\\digitalvis'
            if (Test-Path -LiteralPath $repriseDir -PathType Container) {{
                $features = @(Get-ChildItem -LiteralPath $repriseDir -File -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name | Sort-Object)
            }}
            $lockStatus = 'not_checked'
            $lockExit = $null
            $cleaned = @()
            if ({check_lock_flag} -and $selected) {{
                try {{
                    $lr = Invoke-PhoenixProc -Executable $selected -Arguments @('--testlock') -TimeoutSeconds {int(lock_timeout)}
                    $lockExit = $lr.exit_code
                    $cleaned = @($lr.cleaned_testlock_pids)
                    $lockStatus = if ($lr.exit_code -eq 0) {{ 'unlocked' }} elseif ($lr.exit_code -eq 1) {{ 'gui_lock_active' }} else {{ "unexpected_exit_$($lr.exit_code)" }}
                }} catch {{
                    $lockStatus = 'probe_error: ' + $_.Exception.Message
                }}
            }}
            $result = [ordered]@{{
                ok = $true
                target = {ps_quote(self.target.name)}
                computer_name = $env:COMPUTERNAME
                selected_executable = $selected
                installations = $cands
                active_processes = $procs
                license_features = $features
                gui_lock = [ordered]@{{
                    status = $lockStatus
                    exit_code = $lockExit
                    cleaned_testlock_pids = $cleaned
                }}
            }}
            """
        )
        res = self.transport.run_powershell_json(script, timeout=lock_timeout + 30)
        if res.get("ok"):
            for key in ("installations", "active_processes", "license_features"):
                if key in res:
                    res[key] = _as_list(res[key])
            if isinstance(res.get("gui_lock"), dict) and "cleaned_testlock_pids" in res["gui_lock"]:
                res["gui_lock"]["cleaned_testlock_pids"] = _as_list(res["gui_lock"]["cleaned_testlock_pids"])
        return res

    def list_items(
        self,
        kind: str,
        *,
        project: str | None = None,
        composition: str | None = None,
        track_type: str = "video",
        filter_regex: str | None = None,
        show_associated_clips: bool = False,
        user: str | None = None,
        phoenix_version: str | None = None,
        preferred_app: str | None = None,
        timeout: int = 90,
    ) -> dict[str, Any]:
        """List projects, compositions, clips, tracks, HUDs, or installed DVO/OFX effects."""
        args: list[str] = []
        include_user = True
        if kind == "projects":
            args = ["--list"]
        elif kind == "compositions":
            if not project:
                raise ValueError("project is required to list compositions")
            args = ["--project", project, "--list"]
        elif kind == "clips":
            if not project:
                raise ValueError("project is required to list clips")
            args = ["--project", project, "--clip-list"] + (["s"] if show_associated_clips else [])
        elif kind == "tracks":
            if not project or not composition:
                raise ValueError("project and composition are required to list tracks")
            if track_type not in {"video", "audio"}:
                raise ValueError("track_type must be 'video' or 'audio'")
            args = ["--project", project, "--composition", composition, "--list-tracks", track_type]
        elif kind == "huds":
            args = ["--burn-in"]
        elif kind == "effects":
            args = ["--effect-ids"]
        elif kind == "effect_params":
            args = ["--effect-ids", "param-ids"]
        else:
            raise ValueError(
                f"Unknown list kind '{kind}'. Use projects, compositions, clips, tracks, huds, effects, or effect_params."
            )

        res = self._run_cli(
            args,
            user=user,
            phoenix_version=phoenix_version,
            preferred_app=preferred_app,
            timeout=timeout,
            include_user_flag=include_user,
        )
        lines = res.get("lines", [])
        if filter_regex:
            rx = re.compile(filter_regex, re.IGNORECASE)
            lines = [ln for ln in lines if rx.search(ln)]

        out: dict[str, Any] = {
            "ok": res.get("ok", False),
            "kind": kind,
            "executable": res.get("executable"),
            "exit_code": res.get("exit_code"),
            "duration_seconds": res.get("duration_seconds"),
        }
        if kind in {"projects", "compositions"}:
            parsed = _parse_list_lines(lines)
            out["count"] = len(parsed)
            out["items"] = parsed
            out["raw_tail"] = lines[-20:]
        else:
            out["line_count"] = len(lines)
            out["lines"] = lines[:250]
        if res.get("error"):
            out["error"] = res["error"]
        return out

    def paint_op(self, action: str, **options: Any) -> dict[str, Any]:
        """Read paint from a project's databases, write Matte Paint strokes into a closed project, or restore a backup."""
        payload = {"action": action, **{k: v for k, v in options.items() if v is not None}}
        where = payload.get("project_path") or payload.get("backup") or ""
        if where and Path(where).is_dir() and os.name != "nt":
            return dispatch_win_py("paint", payload)
        return self.transport.run_win_py("paint", payload, timeout=int(options.get("timeout") or 300))

    def inspect_project(self, project_path: str, *, probe_sources: bool = False) -> dict[str, Any]:
        """Inspect a Phoenix project folder read-only (SQLite + lock audit), zero Phoenix launch."""
        # If running locally on the same path, use pure Python SQLite directly.
        local_path = Path(project_path)
        if local_path.is_dir() and (local_path / "Composition.sqldb").is_file():
            info = inspect_phoenix_project_local(local_path)
            if probe_sources and info.get("ok"):
                info["source_reachability"] = [
                    {"path": p, "exists": Path(p).exists()} for p in info.get("source_paths", [])
                ]
            return info

        # Otherwise run read-only inspection on the Windows target host.
        if self.transport.use_python():
            return self.transport.run_win_py(
                "inspect_project",
                {"project_path": project_path, "probe_sources": bool(probe_sources)},
                timeout=45,
            )

        probe_flag = "$true" if probe_sources else "$false"
        py_inline = (
            "import json,ntpath,pathlib,re,sqlite3,sys;"
            "d=pathlib.Path(sys.argv[1]);"
            "probe=sys.argv[2]=='1';"
            "res={'ok':True,'project':d.name,'project_path':str(d),'compositions':[],'source_paths':[],'locks':[]};"
            "cdb=d/'Composition.sqldb';sdb=d/'Source.sqldb';"
            "assert cdb.is_file(), f'Missing Composition.sqldb in {d}';"
            "c=sqlite3.connect(cdb.resolve().as_uri()+'?mode=ro&immutable=1',uri=True,timeout=2);"
            "rows=c.execute(\"SELECT key,value FROM CompositionDB WHERE key LIKE 'contentFolder%Composition'\").fetchall();c.close();"
            "\nfor k,b in rows:\n"
            " t=bytes(b).decode('utf-8','replace') if isinstance(b,(bytes,bytearray,memoryview)) else str(b)\n"
            " nm=re.search(r'\\bcompositionName\\s+\"([^\"]+)\"\\s*;',t)\n"
            " if not nm: continue\n"
            " rm=re.search(r'\\bframeRate\\s+(\\d+)/(\\d+)\\s*;',t)\n"
            " mi=re.search(r'\\bmarkIn\\s+(-?\\d+)\\s*;',t);mo=re.search(r'\\bmarkOut\\s+(-?\\d+)\\s*;',t)\n"
            " fps=(int(rm.group(1))/int(rm.group(2))) if rm and int(rm.group(2)) else None\n"
            " if mi and mo and int(mo.group(1))-int(mi.group(1))>0:\n"
            "  rin=int(mi.group(1));exp=int(mo.group(1))-rin\n"
            " else:\n"
            "  slots=re.split(r'\\bTimelineSlot\\s+\\d+(?:\\.\\d+)?\\s+-?\\d+\\s*',t)[1:]\n"
            "  vs=[s for s in slots if re.search(r'\\bslotChannel\\s+1\\s*;',s)] or slots or [t]\n"
            "  exp,sel=max(((sum(int(x) for x in re.findall(r'\\bclipLength\\s+(\\d+)\\s*;',s)),s) for s in vs),key=lambda i:i[0])\n"
            "  fil=re.search(r'\\bfillerLength\\s+(\\d+)\\s*;',sel);rin=int(fil.group(1)) if fil else 0\n"
            " res['compositions'].append({'db_key':k,'name':nm.group(1),'frame_rate':fps,'expected_frames':exp,'record_in':rin,'record_out':(rin+exp-1) if exp else None})\n"
            "seen=set()\n"
            "if sdb.is_file():\n"
            " sc=sqlite3.connect(sdb.resolve().as_uri()+'?mode=ro&immutable=1',uri=True,timeout=2)\n"
            " srows=sc.execute(r\"SELECT value FROM SourceDB WHERE key LIKE 'contentFolder\\Source\\%.Source'\").fetchall();sc.close()\n"
            " for (b,) in srows:\n"
            "  t=bytes(b).decode('utf-8','replace') if isinstance(b,(bytes,bytearray,memoryview)) else str(b)\n"
            "  for m in re.finditer(r'\\bfilePath\\s+\"([^\"]+)\"\\s*;',t):\n"
            "   v=m.group(1).strip();nk=ntpath.normcase(ntpath.normpath(v))\n"
            "   if v and nk not in seen: seen.add(nk);res['source_paths'].append(v)\n"
            "for lf in sorted(d.glob('*.lock')):\n"
            " of=pathlib.Path(str(lf)+'.owner')\n"
            " ow=of.read_text('utf-8-sig','replace').strip() if of.is_file() else None\n"
            " res['locks'].append({'name':lf.name,'path':str(lf),'owner':ow})\n"
            "res['locked']=len(res['locks'])>0;res['composition_count']=len(res['compositions']);res['source_path_count']=len(res['source_paths'])\n"
            "if probe: res['source_reachability']=[{'path':p,'exists':pathlib.Path(p).exists()} for p in res['source_paths']]\n"
            "print(json.dumps(res))\n"
        )
        py_b64 = base64.b64encode(py_inline.encode("utf-8")).decode("ascii")
        script = f"""
        $projPath = {ps_quote(project_path)}
        if (-not (Test-Path -LiteralPath $projPath -PathType Container)) {{
            throw "Phoenix project folder not accessible on target: $projPath"
        }}
        $pyExe = (Get-Command python,python3,py -ErrorAction SilentlyContinue | Select-Object -First 1).Source
        if ($pyExe) {{
            $code = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String({ps_quote(py_b64)}))
            $tmpPy = Join-Path $env:TEMP ("phx_inspect_" + [guid]::NewGuid().ToString('N') + ".py")
            try {{
                [IO.File]::WriteAllText($tmpPy, $code, [Text.UTF8Encoding]::new($false))
                $probeArg = if ({probe_flag}) {{ '1' }} else {{ '0' }}
                $out = & $pyExe $tmpPy $projPath $probeArg 2>&1
                if ($LASTEXITCODE -ne 0) {{ throw ($out -join "`n") }}
                $result = ($out -join "`n") | ConvertFrom-Json
            }} finally {{
                Remove-Item -LiteralPath $tmpPy -Force -ErrorAction SilentlyContinue
            }}
        }} else {{
            # Fallback without Python on Windows: inspect required files and lock owners.
            $locks = @(Get-ChildItem -LiteralPath $projPath -Force -File -Filter '*.lock' -ErrorAction SilentlyContinue | ForEach-Object {{
                $ow = if (Test-Path ($_.FullName + '.owner')) {{ (Get-Content -LiteralPath ($_.FullName + '.owner') -Raw).Trim() }} else {{ $null }}
                [ordered]@{{ name = $_.Name; path = $_.FullName; owner = $ow }}
            }})
            $result = [ordered]@{{
                ok = $true
                project = Split-Path -Leaf $projPath
                project_path = $projPath
                has_project_db = Test-Path (Join-Path $projPath 'Project.sqldb')
                has_composition_db = Test-Path (Join-Path $projPath 'Composition.sqldb')
                has_source_db = Test-Path (Join-Path $projPath 'Source.sqldb')
                locked = ($locks.Count -gt 0)
                locks = $locks
                note = 'Python was not found on target for SQLite parsing; lock and file inventory returned.'
            }}
        }}
        """
        return self.transport.run_powershell_json(script, timeout=45)

    def project_op(
        self,
        action: str,
        *,
        project: str | None = None,
        project_path: str | None = None,
        composition: str | None = None,
        clip: str | None = None,
        remove_cache: bool = False,
        source_media: str | None = None,
        width: int = 2048,
        height: int = 1556,
        fps: float = 24,
        bit_depth: int = 10,
        color_scaling: str = "filmlog",
        output_clip: bool | None = None,
        extra_outputs: list[dict[str, Any]] | None = None,
        extra_source_scales: list[dict[str, Any]] | None = None,
        source_in: int = 0,
        length: int | None = None,
        confirm: bool = False,
        dry_run: bool = False,
        user: str | None = None,
        phoenix_version: str | None = None,
        timeout: int = 180,
    ) -> dict[str, Any]:
        """Manage Phoenix project lifecycle: attach, detach, create_from_media, remove_*."""
        if action == "attach":
            if not project_path:
                raise ValueError("project_path is required for action='attach'")
            args = ["--attach-project", project_path]
            if remove_cache:
                args.append("--remove-cache")
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            res = self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)
            joined = "\n".join(res.get("lines", []))
            if "without removing cache (project version does not match executable)" in joined:
                # Phoenix exits 0 here although nothing was attached.
                res["ok"] = False
                res["error"] = "Phoenix did not attach the project: it was saved by another version and its cache has to be cleared."
                res["hint"] = "Re-run attach with remove_cache=True."
            return res

        if action == "detach":
            if not project:
                raise ValueError("project is required for action='detach'")
            args = ["--detach-project", project]
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)

        if action == "create_from_media":
            if not project or not composition or not source_media:
                raise ValueError("project, composition, and source_media are required for create_from_media")
            spec_text = build_format_spec(
                width=width,
                height=height,
                fps=fps,
                bit_depth=bit_depth,
                color_scaling=color_scaling,
                output_clip=output_clip,
                extra_outputs=extra_outputs,
                extra_source_scales=extra_source_scales,
            )
            splice_args = [
                "--project",
                project,
                "--composition",
                composition,
                "--splice",
                source_media,
                "--source-in",
                str(source_in),
            ]
            if length is not None and length > 0:
                splice_args.extend(["--length", str(length)])
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "action": action,
                    "format_spec": spec_text,
                    "arguments": ["--format-spec", "<temp.spec>", *splice_args],
                }
            eff_version = phoenix_version or self.target.phoenix_version or ""
            eff_path = self.target.phoenix_path or ""
            eff_user = user or self.target.phoenix_user or "Default"
            eff_app = self.target.preferred_app or "phoenix"
            if self.transport.use_python():
                res = self.transport.run_win_py(
                    "create_from_media",
                    {
                        "phoenix_path": eff_path,
                        "phoenix_version": eff_version,
                        "preferred_app": eff_app,
                        "user": eff_user,
                        "project": project,
                        "composition": composition,
                        "source_media": source_media,
                        "source_in": int(source_in),
                        "record_in": 0,
                        "length": length if (length is not None and length > 0) else None,
                        "spec_text": spec_text,
                        "timeout": int(timeout),
                    },
                    timeout=timeout + 45,
                )
                _clean_cli_output(res, max_lines=200)
                return _flag_licence({"action": "create_from_media", "project": project, "composition": composition, **res})
            spec_b64 = base64.b64encode(spec_text.encode("utf-8")).decode("ascii")
            script = (
                _PS_PHOENIX_HELPERS
                + f"""
                $exe = Resolve-PhoenixExe -ExplicitPath {ps_quote(eff_path)} -RequestedVersion {ps_quote(eff_version)}
                $lockCheck = Assert-PhoenixUnlocked -Executable $exe -LockTimeoutSeconds 30
                $specFile = Join-Path $env:TEMP ("phx_spec_" + [guid]::NewGuid().ToString('N') + ".spec")
                try {{
                    [IO.File]::WriteAllBytes($specFile, [Convert]::FromBase64String({ps_quote(spec_b64)}))
                    $args = @('--user', {ps_quote(eff_user)}, '--format-spec', $specFile) + {ps_array(splice_args)}
                    $run = Invoke-PhoenixProc -Executable $exe -Arguments $args -TimeoutSeconds {int(timeout)}
                    $result = [ordered]@{{
                        ok = ($run.exit_code -eq 0)
                        action = 'create_from_media'
                        executable = $exe
                        project = {ps_quote(project)}
                        composition = {ps_quote(composition)}
                        exit_code = $run.exit_code
                        duration_seconds = $run.duration_seconds
                        lines = @($run.lines)
                    }}
                }} finally {{
                    Remove-Item -LiteralPath $specFile -Force -ErrorAction SilentlyContinue
                }}
                """
            )
            res = self.transport.run_powershell_json(script, timeout=timeout + 45)
            _clean_cli_output(res, max_lines=200)
            return _flag_licence(res)

        if action in {"remove_project", "remove_composition", "remove_clip"}:
            if not confirm and not dry_run:
                raise ValueError(f"Destructive action '{action}' requires confirm=True (or dry_run=True).")
            if action == "remove_project":
                if not project:
                    raise ValueError("project is required for remove_project")
                args = ["--remove-project", project]
            elif action == "remove_composition":
                if not project or not composition:
                    raise ValueError("project and composition are required for remove_composition")
                args = ["--project", project, "--remove-composition", composition]
            else:
                if not project or not clip:
                    raise ValueError("project and clip are required for remove_clip")
                args = ["--project", project, "--remove-clip", clip]
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)

        raise ValueError(
            f"Unknown project action '{action}'. Use attach, detach, create_from_media, remove_project, remove_composition, or remove_clip."
        )

    def media_op(
        self,
        action: str,
        *,
        project: str,
        composition: str | None = None,
        path: str | None = None,
        track: str | None = None,
        track_name: str | None = None,
        track_type: str | None = None,
        track_index: int | None = None,
        source_in: int | None = None,
        record_in: int | None = None,
        length: int | None = None,
        set_note: str | None = None,
        clip_name: str | None = None,
        description: str | None = None,
        library_folder: str | None = None,
        filter_format: str | None = None,
        filter_res: list[int] | None = None,
        splice_order: str | None = None,
        force_import: bool = False,
        edl_mode: str = "new",
        autoconform: bool = False,
        import_material: bool = False,
        conform_material: bool = False,
        merge_from: str | None = None,
        match: list[str] | None = None,
        lut_layers: bool = False,
        cdl_layers: bool = False,
        import_bookmarks: bool = False,
        use_frame_numbers: bool = False,
        handle_length: int | None = None,
        exact_timecode: bool = False,
        match_name: bool | None = None,
        dry_run: bool = False,
        user: str | None = None,
        phoenix_version: str | None = None,
        timeout: int = 300,
    ) -> dict[str, Any]:
        """Run Phoenix media ingest, EDL/AAF import/export, conform, splice/overwrite, or track ops."""
        args: list[str] = ["--project", project]
        if composition:
            args.extend(["--composition", composition])

        if action in {"import_clip", "import_movie", "import_folder"}:
            if not path:
                raise ValueError(f"path is required for {action}")
            flag = {"import_clip": "--import-clip", "import_movie": "--import-movie", "import_folder": "--import-folder"}[action]
            args.extend([flag, path])
            if library_folder:
                args.extend(["--folder", library_folder])
            if force_import:
                args.append("--force-import")
            if filter_format:
                args.extend(["--filter-format", filter_format])
            if filter_res and len(filter_res) == 2:
                args.extend(["--filter-res", str(filter_res[0]), str(filter_res[1])])
            if splice_order:
                args.extend(["--splice-order", splice_order])
        elif action == "reload_metadata":
            if not path:
                raise ValueError("path is required for reload_metadata")
            args.extend(["--reload-metadata", path])
        elif action == "import_edl":
            if not path:
                raise ValueError("path is required for import_edl")
            if edl_mode not in {"new", "add", "mark"}:
                raise ValueError("edl_mode must be 'new', 'add', or 'mark'")
            args.extend(["--import-edl", path, f"--{edl_mode}"])
            if autoconform:
                args.append("--autoconform")
            if import_material:
                args.append("--import-material")
            if conform_material:
                args.append("--conform-material")
            if merge_from:
                args.extend(["--merge-from", merge_from])
                if match:
                    args.extend(["--match", *match])
            if lut_layers:
                args.append("--lut-layers")
            if cdl_layers:
                args.append("--cdl-layers")
            if import_bookmarks:
                args.append("--import-bookmarks")
        elif action == "export_edl":
            if not composition or not path:
                raise ValueError("composition and path are required for export_edl")
            if track:
                args.extend(["--track", track])
            args.extend(["--export-edl", path])
            if use_frame_numbers:
                args.append("--use-frame-numbers")
        elif action == "capture":
            if not path:
                raise ValueError("path is required for capture")
            args.extend(["--capture", path])
            if handle_length is not None:
                args.extend(["--handle-length", str(handle_length)])
            if exact_timecode:
                args.append("--exact-timecode")
            if match_name is not None:
                args.extend(["--match-name", "true" if match_name else "false"])
        elif action == "conform":
            if not composition:
                raise ValueError("composition is required for conform")
            args.append("--conform")
        elif action in {"splice", "overwrite", "splice_adjust", "overwrite_adjust", "add_version", "replace_source"}:
            if not composition:
                raise ValueError(f"composition is required for {action}")
            if action in {"splice", "overwrite", "add_version", "replace_source"}:
                if not path:
                    raise ValueError(f"path is required for {action}")
                flag = "--" + action.replace("_", "-")
                args.extend([flag, path])
            else:
                args.append("--" + action.replace("_", "-"))
            if track:
                args.extend(["--track", track])
            if source_in is not None:
                args.extend(["--source-in", str(source_in)])
            if record_in is not None:
                args.extend(["--record-in", str(record_in)])
            if length is not None:
                args.extend(["--length", str(length)])
            if set_note:
                args.extend(["--set-note", set_note])
            if clip_name:
                args.extend(["--clip-name", clip_name])
            if description:
                args.extend(["--clip-description", description])
        elif action in {"add_track", "rename_track", "toggle_lock", "toggle_monitor", "move_track", "delete_track"}:
            if not composition:
                raise ValueError(f"composition is required for {action}")
            if action == "add_track":
                if track_type not in {"video", "audio"}:
                    raise ValueError("track_type must be 'video' or 'audio' for add_track")
                args.extend(["--add-track", track_type])
            elif action == "rename_track":
                if not track or not track_name:
                    raise ValueError("track and track_name are required for rename_track")
                args.extend(["--rename-track", track, track_name])
            elif action == "toggle_lock":
                if not track:
                    raise ValueError("track is required for toggle_lock")
                args.extend(["--toggle-track-lock", track])
            elif action == "toggle_monitor":
                if not track:
                    raise ValueError("track is required for toggle_monitor")
                args.extend(["--toggle-track-monitor", track])
            elif action == "move_track":
                if not track or track_index is None:
                    raise ValueError("track and track_index are required for move_track")
                args.extend(["--move-track", track, str(track_index)])
            elif action == "delete_track":
                if not track:
                    raise ValueError("track is required for delete_track")
                args.extend(["--delete-track", track])
        else:
            raise ValueError(f"Unknown media action '{action}'")

        if dry_run:
            return {"ok": True, "dry_run": True, "action": action, "arguments": args}
        if action == "export_edl" and path:
            self._ensure_parent_dir(path)
        return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)

    def _read_text_file(self, path: str) -> str:
        local_file = Path(path)
        if local_file.is_file():
            return local_file.read_text(encoding="cp1252", errors="replace")
        if self.transport.use_python():
            res = self.transport.run_win_py("read_file", {"path": path}, timeout=30)
        else:
            res = self.transport.run_powershell_json(
                f"""
            $p = {ps_quote(path)}
            if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {{ throw "File not found: $p" }}
            $result = [ordered]@{{ ok = $true; b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($p)) }}
            """,
                timeout=30,
            )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or f"Unable to read {path}")
        return base64.b64decode(res["b64"]).decode("cp1252", errors="replace")

    def _write_text_file(self, path: str, content: str, *, local_hint: bool = False) -> None:
        if local_hint or (self.target.transport == "local" and Path(path).parent.exists()):
            out = Path(path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(content, encoding="cp1252")
            return
        b64 = base64.b64encode(content.encode("cp1252")).decode("ascii")
        if self.transport.use_python():
            push = self.transport.run_win_py("write_file", {"path": path, "b64": b64}, timeout=30)
        else:
            push = self.transport.run_powershell_json(
                f"""
            $out = {ps_quote(path)}
            $dir = Split-Path -Parent $out
            if ($dir -and -not (Test-Path -LiteralPath $dir)) {{ $null = New-Item -ItemType Directory -Path $dir -Force }}
            [IO.File]::WriteAllBytes($out, [Convert]::FromBase64String({ps_quote(b64)}))
            $result = [ordered]@{{ ok = $true; path = $out }}
            """,
                timeout=30,
            )
        if not push.get("ok"):
            raise RuntimeError(push.get("error") or f"Unable to write {path}")

    def _ensure_parent_dir(self, path: str) -> None:
        if self.target.transport == "local":
            parent = Path(path).parent
            if str(parent):
                parent.mkdir(parents=True, exist_ok=True)
            return
        if self.transport.use_python():
            res = self.transport.run_win_py("ensure_parent_dir", {"path": path}, timeout=20)
        else:
            res = self.transport.run_powershell_json(
                f"""
            $dir = Split-Path -Parent {ps_quote(path)}
            if ($dir -and -not (Test-Path -LiteralPath $dir)) {{ $null = New-Item -ItemType Directory -Path $dir -Force }}
            $result = [ordered]@{{ ok = $true; parent = $dir }}
            """,
                timeout=20,
            )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or f"Unable to create parent directory for {path}")

    def effect_info(self, effect_type: str) -> dict[str, str]:
        """Version and GUI name of an installed effect, from `--effect-ids` (e.g. DvoDust2 -> "3 0", "DVO Dry Clean").

        Versions differ between effects and releases, and a wrong one makes Phoenix ignore the effect, so it is
        looked up rather than guessed. Falls back to "1 0" when the effect is not listed."""
        cache = self.__dict__.setdefault("_effect_cache", {})
        if effect_type not in cache:
            info = {"version": "1 0", "gui_name": effect_type, "listed": False}
            try:
                res = self.list_items(kind="effects", filter_regex=rf"\s{re.escape(effect_type)}\s+\(version")
                for line in res.get("lines", []):
                    m = re.match(r"\s*(.*?)\s+(\S+)\s+\(version:\s*(\d+)\.(\d+)\)", line)
                    if m and m.group(2) == effect_type:
                        info = {"version": f"{m.group(3)} {m.group(4)}", "gui_name": m.group(1), "listed": True}
                        break
            except Exception:
                pass
            cache[effect_type] = info
        return cache[effect_type]

    def composition_op(
        self,
        action: str,
        *,
        project: str | None = None,
        composition: str | None = None,
        comp_path: str | None = None,
        output_comp_path: str | None = None,
        effect_type: str | None = None,
        gui_name: str | None = None,
        effect_version: str | None = None,
        new_composition_name: str | None = None,
        params: dict[str, Any] | None = None,
        roi: list[float] | None = None,
        clip_index: int = 0,
        effect_index: int = 0,
        regenerate_auid: bool = True,
        as_layer: bool = False,
        layer_name: str | None = None,
        load_after_inject: bool = False,
        note_name: str | None = None,
        note_effects: list[dict[str, Any]] | None = None,
        note_description: str = "",
        width: int = 2048,
        height: int = 1556,
        fps: float = 24.0,
        sensitivity: float | None = None,
        fields: bool = False,
        apply_effects: bool = False,
        clip_name: str | None = None,
        frame_range: list[int] | None = None,
        length: int | None = None,
        dry_run: bool = False,
        user: str | None = None,
        phoenix_version: str | None = None,
        timeout: int = 300,
    ) -> dict[str, Any]:
        """Save/load/inspect `.comp`, chain/edit DVO/OFX effects, author `.note` presets, scene-detect, or generate proxies."""
        if action == "save_comp":
            if not project or not composition or not comp_path:
                raise ValueError("project, composition, and comp_path are required for save_comp")
            args = ["--project", project, "--composition", composition, "--save-composition", comp_path]
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            self._ensure_parent_dir(comp_path)
            return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)

        if action == "load_comp":
            if not project or not comp_path:
                raise ValueError("project and comp_path are required for load_comp")
            args = ["--project", project, "--load-composition", comp_path]
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)

        if action == "inspect_comp":
            if not comp_path:
                raise ValueError("comp_path is required for inspect_comp")
            text = self._read_text_file(comp_path)
            summary = parse_comp_summary(text)
            return {"ok": True, "path": comp_path, **summary}

        if action == "inject_effect":
            if not comp_path or not effect_type:
                raise ValueError("comp_path and effect_type are required for inject_effect")
            out_path = output_comp_path or comp_path
            if not effect_version or not gui_name:
                found = self.effect_info(effect_type)
                effect_version = effect_version or found["version"]
                gui_name = gui_name or found["gui_name"]
            is_local = Path(comp_path).is_file()
            src_text = self._read_text_file(comp_path)
            updated, meta = inject_effect_into_comp(
                src_text,
                effect_type=effect_type,
                gui_name=gui_name,
                effect_version=effect_version,
                new_composition_name=new_composition_name,
                params=params,
                roi=roi,
                clip_index=clip_index,
                regenerate_auid=regenerate_auid,
                as_layer=as_layer,
                layer_name=layer_name,
            )
            if dry_run:
                return {"ok": True, "dry_run": True, "output_comp_path": out_path, **meta}
            self._write_text_file(out_path, updated, local_hint=is_local)
            result: dict[str, Any] = {"ok": True, "output_comp_path": out_path, **meta}
            if load_after_inject:
                if not project:
                    raise ValueError("project is required when load_after_inject=True")
                result["load_result"] = self._run_cli(
                    ["--project", project, "--load-composition", out_path],
                    user=user,
                    phoenix_version=phoenix_version,
                    timeout=timeout,
                )
                result["ok"] = bool(result["load_result"].get("ok"))
            return result

        if action == "update_params":
            if not comp_path or not effect_type or not params:
                raise ValueError("comp_path, effect_type, and params are required for update_params")
            out_path = output_comp_path or comp_path
            if not effect_version or not gui_name:
                found = self.effect_info(effect_type)
                effect_version = effect_version or found["version"]
                gui_name = gui_name or found["gui_name"]
            is_local = Path(comp_path).is_file()
            src_text = self._read_text_file(comp_path)
            updated, meta = update_effect_params_in_text(
                src_text,
                effect_type=effect_type,
                params=params,
                effect_index=effect_index,
            )
            if dry_run:
                return {"ok": True, "dry_run": True, "output_comp_path": out_path, **meta}
            self._write_text_file(out_path, updated, local_hint=is_local)
            result = {"ok": True, "output_comp_path": out_path, **meta}
            if load_after_inject:
                if not project:
                    raise ValueError("project is required when load_after_inject=True")
                result["load_result"] = self._run_cli(
                    ["--project", project, "--load-composition", out_path],
                    user=user,
                    phoenix_version=phoenix_version,
                    timeout=timeout,
                )
                result["ok"] = bool(result["load_result"].get("ok"))
            return result

        if action == "create_note":
            if not output_comp_path or not note_name:
                raise ValueError("output_comp_path and note_name are required for create_note")
            fx_list = note_effects
            if not fx_list and effect_type:
                fx_list = [
                    {
                        "effect_type": effect_type,
                        "gui_name": gui_name or effect_type,
                        "effect_version": effect_version,
                        "params": params,
                        "roi": roi,
                    }
                ]
            if not fx_list:
                raise ValueError("Provide either note_effects or effect_type for create_note")
            fx_list = [dict(fx) for fx in fx_list]
            for fx in fx_list:
                if fx.get("effect_type") and not (fx.get("effect_version") and fx.get("gui_name")):
                    found = self.effect_info(str(fx["effect_type"]))
                    fx["effect_version"] = fx.get("effect_version") or found["version"]
                    fx["gui_name"] = fx.get("gui_name") or found["gui_name"]
            note_text = build_note_file(
                name=note_name,
                effects=fx_list,
                description=note_description,
                width=width,
                height=height,
                fps=fps,
            )
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "output_note_path": output_comp_path,
                    "note_name": note_name,
                    "effect_count": len(fx_list),
                    "preview_chars": len(note_text),
                }
            # Write locally if Unix/local path whose parent exists, else target Windows host.
            is_local = self.target.transport == "local" or (
                not re.match(r"^[A-Za-z]:[\\/]|^\\\\", output_comp_path) and Path(output_comp_path).parent.exists()
            )
            self._write_text_file(output_comp_path, note_text, local_hint=is_local)
            return {
                "ok": True,
                "output_note_path": output_comp_path,
                "note_name": note_name,
                "effect_count": len(fx_list),
            }

        if action == "scene_detect":
            if not project or not composition:
                raise ValueError("project and composition are required for scene_detect")
            args = ["--project", project, "--composition", composition, "--scene-detect"]
            if sensitivity is not None:
                if not 0.0 <= float(sensitivity) <= 1.0:
                    raise ValueError("sensitivity must be between 0.0 and 1.0")
                args.append(str(sensitivity))
            if fields:
                args.append("fields")
            if apply_effects:
                args.append("apply-effects")
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)

        if action == "generate_proxies":
            if not project or (not composition and not clip_name):
                raise ValueError("project and either composition or clip_name are required for generate_proxies")
            args = ["--project", project]
            if composition:
                args.extend(["--composition", composition])
            if clip_name:
                args.extend(["--clip-name", clip_name])
            if frame_range:
                args.extend(["--range", *[str(x) for x in frame_range[:2]]])
            args.append("--generate-proxies")
            if length is not None and length > 0:
                args.extend(["--length", str(length)])
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout)

        raise ValueError(
            f"Unknown composition action '{action}'. Use save_comp, load_comp, inspect_comp, "
            "inject_effect, update_params, create_note, scene_detect, or generate_proxies."
        )

    def render_op(
        self,
        action: str,
        *,
        project: str,
        composition: str,
        output_root: str | None = None,
        export_path: str | None = None,
        bit_depth: int = 16,
        padding: int = 7,
        record_in: int | None = None,
        length: int | None = None,
        output_format: str | None = None,
        export_format: str | None = None,
        export_mode: str = "single",
        multi_mode: str | None = None,
        export_handles: int | None = None,
        smpte_level_clip: bool | None = None,
        scale_colour: str | None = None,
        video_codec: str | None = None,
        audio_codec: str | None = None,
        use_quicktime: bool = False,
        export_audio: dict[str, Any] | None = None,
        burn_in: str | None = None,
        render_all_frames: bool = False,
        allow_existing: bool = False,
        staged: bool = False,
        auto_heal_max_frames: int = 8,
        verify_after_export: bool = True,
        ofx_plugin_path: str = "",
        dry_run: bool = True,
        user: str | None = None,
        phoenix_version: str | None = None,
        timeout: int = 1800,
    ) -> dict[str, Any]:
        """Run Phoenix cache renders or hardened DPX / media exports (defaults to dry_run=True)."""
        if action == "render_output":
            args = ["--project", project, "--composition", composition, "--render-output"]
            if render_all_frames:
                args.append("--render-all-frames")
            if output_format:
                args.extend(["--output-format", output_format])
            if record_in is not None and record_in >= 0:
                args.extend(["--record-in", str(record_in)])
            if length is not None and length > 0:
                args.extend(["--length", str(length)])
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            return self._run_cli(
                args,
                user=user,
                phoenix_version=phoenix_version,
                ofx_plugin_path=ofx_plugin_path,
                timeout=timeout,
            )

        if action == "export_dpx":
            if not output_root:
                raise ValueError("output_root is required for export_dpx")
            if bit_depth not in {10, 16}:
                raise ValueError("bit_depth must be 10 or 16")
            if padding not in {6, 7, 8}:
                raise ValueError("padding must be 6, 7, or 8")
            if any(ch in composition for ch in ('/', '\\', ':', '*', '?', '"', '<', '>', '|')):
                raise ValueError(f"Composition name contains invalid folder characters: {composition!r}")

            sep = "\\" if ("\\" in output_root or ":" in output_root) else "/"
            final_folder = output_root.rstrip("\\/") + sep + composition
            job_id = uuid.uuid4().hex[:10]
            render_folder = (
                output_root.rstrip("\\/") + sep + ".phoenix-mcp-staging" + sep + job_id + sep + composition
                if staged
                else final_folder
            )
            template = render_folder + sep + "$f.dpx"
            dpx_fmt = export_format or f"rgb{bit_depth}_log"

            args = [
                "--project",
                project,
                "--composition",
                composition,
                "--export",
                template,
                "--export-mode",
                "single",
                "--frame-padding",
                str(padding),
                "--export-format",
                dpx_fmt,
            ]
            if output_format:
                args.extend(["--output-format", output_format])
            if record_in is not None and record_in >= 0:
                args.extend(["--record-in", str(record_in)])
            if length is not None and length > 0:
                args.extend(["--length", str(length)])
            if smpte_level_clip is not None:
                args.extend(["--smpte-level-clip", "true" if smpte_level_clip else "false"])

            preview = {
                "ok": True,
                "dry_run": dry_run,
                "action": "export_dpx",
                "project": project,
                "composition": composition,
                "output_folder": final_folder,
                "staging_folder": render_folder if staged else None,
                "staged": staged,
                "auto_heal_max_frames": auto_heal_max_frames if staged else 0,
                "export_template": template,
                "bit_depth": bit_depth,
                "padding": padding,
                "export_format": dpx_fmt,
                "record_in": record_in,
                "length": length,
                "arguments": args,
            }
            if dry_run:
                return preview

            if self.transport.use_python():
                prep = self.transport.run_win_py(
                    "prepare_export_dir",
                    {
                        "target_dir": final_folder,
                        "staging_dir": render_folder,
                        "allow_existing": bool(allow_existing),
                        "staged": bool(staged),
                    },
                    timeout=30,
                )
            else:
                prep = self.transport.run_powershell_json(
                    f"""
                $final = {ps_quote(final_folder)}
                $render = {ps_quote(render_folder)}
                $allow = ${str(bool(allow_existing)).lower()}
                if (Test-Path -LiteralPath $final -PathType Container) {{
                    $existing = @(Get-ChildItem -LiteralPath $final -File -Filter '*.dpx' -ErrorAction SilentlyContinue)
                    if ($existing.Count -gt 0 -and -not $allow) {{
                        throw "Output folder already contains $($existing.Count) DPX file(s): $final. Pass allow_existing=True to override."
                    }}
                }}
                $null = New-Item -ItemType Directory -Path $render -Force
                $result = [ordered]@{{ ok = $true; render_folder = $render; final_folder = $final }}
                """,
                    timeout=30,
                )
            if not prep.get("ok"):
                return prep

            run_res = self._run_cli(
                args,
                user=user,
                phoenix_version=phoenix_version,
                ofx_plugin_path=ofx_plugin_path,
                timeout=timeout,
            )
            out: dict[str, Any] = {**preview, "dry_run": False, **run_res}
            if not run_res.get("ok"):
                return out

            if verify_after_export or staged:
                ver = self.verify_dpx(
                    render_folder,
                    expected_bit_depth=bit_depth,
                    expected_padding=padding,
                    expected_first_frame=record_in,
                    expected_count=length,
                    require_log=dpx_fmt.endswith("_log"),
                )
                out["verification"] = ver

                # Optional bounded auto-heal for staged exports when exact range is known
                if (
                    not ver.get("ok")
                    and staged
                    and auto_heal_max_frames > 0
                    and record_in is not None
                    and length is not None
                    and length > 0
                ):
                    healed = self._try_auto_heal_dpx(
                        project=project,
                        composition=composition,
                        staging_folder=render_folder,
                        record_in=record_in,
                        length=length,
                        bit_depth=bit_depth,
                        padding=padding,
                        dpx_fmt=dpx_fmt,
                        max_frames=auto_heal_max_frames,
                        output_format=output_format,
                        smpte_level_clip=smpte_level_clip,
                        ofx_plugin_path=ofx_plugin_path,
                        user=user,
                        phoenix_version=phoenix_version,
                    )
                    out["auto_heal"] = healed
                    if healed.get("attempted"):
                        ver = self.verify_dpx(
                            render_folder,
                            expected_bit_depth=bit_depth,
                            expected_padding=padding,
                            expected_first_frame=record_in,
                            expected_count=length,
                            require_log=dpx_fmt.endswith("_log"),
                        )
                        out["verification"] = ver

                if not ver.get("ok"):
                    out["ok"] = False
                    return out

            if staged:
                if self.transport.use_python():
                    promo = self.transport.run_win_py(
                        "promote_staging",
                        {"staging_folder": render_folder, "target_folder": final_folder},
                        timeout=60,
                    )
                else:
                    promo = self.transport.run_powershell_json(
                        f"""
                    $staging = {ps_quote(render_folder)}
                    $final = {ps_quote(final_folder)}
                    $backup = $final + '.pre-promote-' + (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
                    $hadExisting = Test-Path -LiteralPath $final -PathType Container
                    $promoted = $false
                    try {{
                        if ($hadExisting) {{
                            Move-Item -LiteralPath $final -Destination $backup -Force
                        }}
                        Move-Item -LiteralPath $staging -Destination $final -Force
                        $promoted = $true
                        if ($hadExisting -and (Test-Path -LiteralPath $backup)) {{
                            Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
                        }}
                        $result = [ordered]@{{ ok = $true; promoted = $true; replaced_existing = $hadExisting; final_folder = $final }}
                    }} catch {{
                        if (-not $promoted -and $hadExisting -and (Test-Path -LiteralPath $backup) -and -not (Test-Path -LiteralPath $final)) {{
                            Move-Item -LiteralPath $backup -Destination $final -Force -ErrorAction SilentlyContinue
                        }}
                        throw
                    }}
                    """,
                        timeout=60,
                    )
                out["promotion"] = promo
                out["ok"] = bool(promo.get("ok"))
            return out

        if action == "export_media":
            if not export_path:
                raise ValueError("export_path is required for export_media")
            args = [
                "--project",
                project,
                "--composition",
                composition,
                "--export",
                export_path,
                "--export-mode",
                export_mode,
            ]
            if export_mode == "multi":
                if not multi_mode:
                    raise ValueError("multi_mode is required when export_mode='multi'")
                args.extend(["--multi-mode", multi_mode])
            if export_format:
                args.extend(["--export-format", export_format])
            if output_format:
                args.extend(["--output-format", output_format])
            if use_quicktime:
                args.append("--use-quicktime")
            if padding:
                args.extend(["--frame-padding", str(padding)])
            if record_in is not None and record_in >= 0:
                args.extend(["--record-in", str(record_in)])
            if length is not None and length > 0:
                args.extend(["--length", str(length)])
            if export_handles is not None:
                args.extend(["--export-handles", str(export_handles)])
            if smpte_level_clip is not None:
                args.extend(["--smpte-level-clip", "true" if smpte_level_clip else "false"])
            if scale_colour:
                args.extend(["--scale-colour", scale_colour])
            if video_codec:
                args.extend(["--video-codec", video_codec])
            if audio_codec:
                args.extend(["--audio-codec", audio_codec])
            if export_audio:
                args.append("--export-audio")
                if export_audio.get("bits") is not None:
                    args.extend(["bits", str(export_audio["bits"])])
                if export_audio.get("channels") is not None:
                    args.extend(["channels", str(export_audio["channels"])])
                if export_audio.get("files") is not None:
                    args.extend(["files", str(export_audio["files"])])
                if export_audio.get("retime") is not None:
                    args.extend(["retime", str(export_audio["retime"])])
                if export_audio.get("audio_only"):
                    args.append("audioOnly")
            if burn_in:
                args.extend(["--burn-in", burn_in])
            if dry_run:
                return {"ok": True, "dry_run": True, "action": action, "arguments": args}
            self._ensure_parent_dir(export_path)
            return self._run_cli(
                args,
                user=user,
                phoenix_version=phoenix_version,
                ofx_plugin_path=ofx_plugin_path,
                timeout=timeout,
            )

        raise ValueError(f"Unknown render action '{action}'. Use render_output, export_dpx, or export_media.")

    def _try_auto_heal_dpx(
        self,
        *,
        project: str,
        composition: str,
        staging_folder: str,
        record_in: int,
        length: int,
        bit_depth: int,
        padding: int,
        dpx_fmt: str,
        max_frames: int,
        output_format: str | None,
        smpte_level_clip: bool | None,
        ofx_plugin_path: str,
        user: str | None,
        phoenix_version: str | None,
    ) -> dict[str, Any]:
        """Identify up to `max_frames` missing/corrupt DPX frames in staging and re-render 3-frame windows."""
        if self.transport.use_python():
            scan = self.transport.run_win_py(
                "scan_bad_dpx",
                {"staging_folder": staging_folder, "first": record_in, "last": record_in + length - 1, "padding": padding},
                timeout=60,
            )
        else:
            scan = self.transport.run_powershell_json(
                f"""
            $folder = {ps_quote(staging_folder)}
            $first = [int64]{record_in}
            $last = [int64]{record_in + length - 1}
            $pad = {padding}
            $bad = New-Object System.Collections.Generic.List[int64]
            for ($f = $first; $f -le $last; $f++) {{
                $name = $f.ToString('D' + $pad) + '.dpx'
                $p = Join-Path $folder $name
                if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {{
                    $bad.Add($f); continue
                }}
                $fi = Get-Item -LiteralPath $p
                if ($fi.Length -lt 2068) {{
                    $bad.Add($f); continue
                }}
                $hdr = New-Object byte[] 4
                $fs = [IO.File]::Open($p, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
                try {{ [void]$fs.Read($hdr, 0, 4) }} finally {{ $fs.Dispose() }}
                $magic = [Text.Encoding]::ASCII.GetString($hdr)
                if ($magic -ne 'SDPX' -and $magic -ne 'XPDS') {{ $bad.Add($f) }}
            }}
            $result = [ordered]@{{ ok = $true; bad_frames = @($bad) }}
            """,
                timeout=60,
            )
        bad_frames = [int(x) for x in _as_list(scan.get("bad_frames"))]
        if not bad_frames or len(bad_frames) > max_frames:
            return {
                "attempted": False,
                "bad_count": len(bad_frames),
                "max_frames": max_frames,
                "reason": "zero_bad_frames" if not bad_frames else "exceeds_max_frames",
            }

        repaired: list[int] = []
        sep = "\\" if ("\\" in staging_folder or ":" in staging_folder) else "/"
        for frame in bad_frames:
            win_in = max(record_in, frame - 1)
            win_len = min(3, (record_in + length) - win_in)
            scratch = staging_folder + sep + f".heal-{frame}"
            args = [
                "--project",
                project,
                "--composition",
                composition,
                "--export",
                scratch + sep + "$f.dpx",
                "--export-mode",
                "single",
                "--frame-padding",
                str(padding),
                "--export-format",
                dpx_fmt,
                "--record-in",
                str(win_in),
                "--length",
                str(win_len),
            ]
            if output_format:
                args.extend(["--output-format", output_format])
            if smpte_level_clip is not None:
                args.extend(["--smpte-level-clip", "true" if smpte_level_clip else "false"])
            res = self._run_cli(
                args,
                user=user,
                phoenix_version=phoenix_version,
                ofx_plugin_path=ofx_plugin_path,
                timeout=300,
            )
            if not res.get("ok"):
                continue
            fname = f"{frame:0{padding}d}.dpx"
            if self.transport.use_python():
                cp = self.transport.run_win_py(
                    "copy_heal_frame",
                    {"scratch": scratch, "staging_folder": staging_folder, "fname": fname},
                    timeout=30,
                )
            else:
                cp = self.transport.run_powershell_json(
                    f"""
                $src = Join-Path {ps_quote(scratch)} {ps_quote(fname)}
                $dst = Join-Path {ps_quote(staging_folder)} {ps_quote(fname)}
                if (Test-Path -LiteralPath $src -PathType Leaf) {{
                    Copy-Item -LiteralPath $src -Destination $dst -Force
                    Remove-Item -LiteralPath {ps_quote(scratch)} -Recurse -Force -ErrorAction SilentlyContinue
                    $result = [ordered]@{{ ok = $true }}
                }} else {{
                    $result = [ordered]@{{ ok = $false; error = "Repaired frame missing: $src" }}
                }}
                """,
                    timeout=30,
                )
            if cp.get("ok"):
                repaired.append(frame)

        return {
            "attempted": True,
            "bad_frames": bad_frames,
            "repaired_frames": repaired,
        }

    def auto_fix(
        self,
        project: str,
        composition: str,
        *,
        apply: bool = False,
        source: bool = False,
        record_in: int | None = None,
        length: int | None = None,
        dry_run: bool = False,
        user: str | None = None,
        phoenix_version: str | None = None,
        timeout: int = 1800,
    ) -> dict[str, Any]:
        """Measure defects, or explicitly apply Phoenix's recommended DVO effects."""
        if not project.strip() or not composition.strip():
            raise ValueError("project and composition are required for auto-fix")
        if not all(isinstance(value, bool) for value in (apply, source, dry_run)):
            raise ValueError("apply, source and dry_run must be booleans")
        if length is not None and length <= 0:
            raise ValueError("length must be positive")
        args = ["--project", project, "--composition", composition, "--auto-fix"]
        if apply:
            args.append("apply")
        if source:
            args.append("source")
        if record_in is not None:
            args.extend(["--record-in", str(record_in)])
        if length is not None:
            args.extend(["--length", str(length)])
        if dry_run:
            return {"ok": True, "dry_run": True, "arguments": args, "apply": apply}
        return self._run_cli(args, user=user, phoenix_version=phoenix_version, timeout=timeout,
                             auto_fix_target=(project, composition))

    def run_batch(
        self,
        commands: list[str],
        *,
        mode: str = "batch",
        project: str | None = None,
        composition: str | None = None,
        dry_run: bool = True,
        user: str | None = None,
        phoenix_version: str | None = None,
        ofx_plugin_path: str = "",
        timeout: int = 1800,
    ) -> dict[str, Any]:
        """Run multiple Phoenix commands in one process, including export-only batches."""
        if not commands:
            raise ValueError("commands list must not be empty")
        flags = {"batch": "--batch-file", "ops": "--ops-file", "export": "--export-batch"}
        if mode not in flags:
            raise ValueError("mode must be 'batch', 'ops', or 'export'")
        if mode == "export":
            if not project or not project.strip() or composition is not None:
                raise ValueError("mode='export' requires a project and a --composition on each export line")
            if any(len(cmd.splitlines()) > 1 for cmd in commands):
                raise ValueError("Supply one export command per commands entry")
            commands = [line for cmd in commands if (line := cmd.strip()) and not line.startswith("#")]
            if not commands:
                raise ValueError("At least one export command is required")
            for index, cmd in enumerate(commands):
                tokens = re.findall(r'(?:"[^"]*"|[^"\s])+', cmd)
                if (len(tokens) < 4 or tokens[0] != "--composition" or "--export" not in tokens[2:-1]):
                    raise ValueError("Each export line must start with --composition and include --export PATH")
                if {"--batch-file", "--ops-file", "--project", "-p"}.intersection(tokens):
                    raise ValueError("Export lines cannot change project or run nested batches")
                if "--export-mode" not in tokens:
                    commands[index] = cmd + " --export-mode single"
        if mode == "ops" and (not project or not composition):
            raise ValueError("project and composition are required when mode='ops'")
        for cmd in commands:
            options = re.findall(r'(?:"[^"]*"|[^"\s])+', cmd)
            if {"--auto-fix", "--export-batch"}.intersection(options):
                raise ValueError("Use phoenix.auto_fix or batch mode='export' for Phoenix Finish 2026.4 features")
            if "--capture-list" in cmd:
                raise ValueError("--capture-list is blocked inside batch files for FW2026.1 crash safety.")

        content = "\n".join(c.strip() for c in commands if c.strip()) + "\n"
        flag = flags[mode]
        extra_prefix: list[str] = []
        if project:
            extra_prefix.extend(["--project", project])
        if composition:
            extra_prefix.extend(["--composition", composition])

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "mode": mode,
                "flag": flag,
                "prefix_arguments": extra_prefix,
                "command_count": len(commands),
                "batch_content": content,
            }

        eff_version = phoenix_version or self.target.phoenix_version or ""
        eff_path = self.target.phoenix_path or ""
        eff_user = user or self.target.phoenix_user or "Default"
        eff_app = self.target.preferred_app or "phoenix"
        if self.transport.use_python():
            res = self.transport.run_win_py(
                "run_batch",
                {
                    "phoenix_path": eff_path,
                    "phoenix_version": eff_version,
                    "preferred_app": eff_app,
                    "user": eff_user,
                    "mode": mode,
                    "flag": flag,
                    "prefix_args": extra_prefix,
                    "content": content,
                    "command_count": len(commands),
                    "timeout": int(timeout),
                    "ofx_plugin_path": ofx_plugin_path,
                },
                timeout=timeout + (75 if mode == "export" else 45),
            )
            _clean_cli_output(res, max_lines=300)
            return _flag_licence(res) if mode == "export" else res
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        app_arg = f" -PreferredApp {ps_quote(eff_app)}" if mode == "export" else ""
        script = (
            _PS_PHOENIX_HELPERS
            + f"""
            $exe = Resolve-PhoenixExe -ExplicitPath {ps_quote(eff_path)} -RequestedVersion {ps_quote(eff_version)}{app_arg}
            $lockCheck = Assert-PhoenixUnlocked -Executable $exe -LockTimeoutSeconds 30
            Assert-PhoenixCliFeatures -Executable $exe -Arguments @({ps_quote(flag)})
            $bf = Join-Path $env:TEMP ("phx_batch_" + [guid]::NewGuid().ToString('N') + ".txt")
            try {{
                [IO.File]::WriteAllBytes($bf, [Convert]::FromBase64String({ps_quote(b64)}))
                $args = @('--user', {ps_quote(eff_user)}) + {ps_array(extra_prefix)} + @({ps_quote(flag)}, $bf)
                $run = Invoke-PhoenixProc -Executable $exe -Arguments $args -TimeoutSeconds {int(timeout)} -OfxPluginPath {ps_quote(ofx_plugin_path)}
                $result = [ordered]@{{
                    ok = ($run.exit_code -eq 0)
                    mode = {ps_quote(mode)}
                    executable = $exe
                    exit_code = $run.exit_code
                    duration_seconds = $run.duration_seconds
                    command_count = {len(commands)}
                    lines = @($run.lines)
                }}
            }} finally {{
                Remove-Item -LiteralPath $bf -Force -ErrorAction SilentlyContinue
            }}
            """
        )
        res = self.transport.run_powershell_json(script, timeout=timeout + (75 if mode == "export" else 45))
        _clean_cli_output(res, max_lines=300)
        return _flag_licence(res) if mode == "export" else res

    def workspace_inspect(
        self,
        kind: str,
        *,
        app: str = "phoenix",
        version_folder: str | None = None,
        effect_filter: str | None = None,
        tail_lines: int = 80,
    ) -> dict[str, Any]:
        """Zero-launch inspection of Phoenix/Nucoda workspace roots: users, notes, OCIO/LUTs, format_specs, effect_schema, logs."""
        base_root = r"C:\Phoenix" if app == "phoenix" else r"C:\Nucoda"
        ver_hint = version_folder or ""
        # A target pinned to a version (e.g. "2025.4") reads that version's FW2025_4 root when present.
        tv = str(self.target.phoenix_version or "")
        ver_pref = "FW" + tv.replace(".", "_") if re.fullmatch(r"\d{4}\.\d+", tv) else ""
        if self.transport.use_python():
            raw = self.transport.run_win_py(
                "workspace_inspect",
                {"app": app, "version_folder": ver_hint, "version_preferred": ver_pref, "kind": kind,
                 "tail_lines": int(tail_lines), "user": self.target.phoenix_user or "Default"},
                timeout=25,
            )
            if not raw.get("ok"):
                return raw
            if kind == "effect_schema":
                text = base64.b64decode(raw["b64"]).decode("utf-8", errors="replace")
                parsed = parse_param_layout_configs(text, effect_filter=effect_filter)
                return {"ok": True, "config_path": raw["config_path"], **parsed}
            if kind == "logs" and isinstance(raw.get("latest_tail"), list):
                raw["latest_tail"] = _clean_cli_output({"lines": raw["latest_tail"]}, max_lines=tail_lines)["lines"]
            return raw

        if kind == "effect_schema":
            raw = self.transport.run_powershell_json(
                f"""
                $base = {ps_quote(base_root)}
                $verHint = {ps_quote(ver_hint)}
                $verPref = {ps_quote(ver_pref)}
                if (-not $verHint -and $verPref -and (Test-Path -LiteralPath (Join-Path $base $verPref))) {{ $verHint = $verPref }}
                $verDir = if ($verHint) {{ Join-Path $base $verHint }} else {{
                    (Get-ChildItem -LiteralPath $base -Directory -Filter 'FW*' -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1).FullName
                }}
                if (-not $verDir) {{ throw "No FW* installation root found under $base" }}
                $cfg = Join-Path $verDir 'root\\Presets\\Users\\paramLayout.configs'
                if (-not (Test-Path -LiteralPath $cfg -PathType Leaf)) {{ throw "paramLayout.configs not found at $cfg" }}
                $result = [ordered]@{{
                    ok = $true
                    config_path = $cfg
                    b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($cfg))
                }}
                """,
                timeout=25,
            )
            if not raw.get("ok"):
                return raw
            text = base64.b64decode(raw["b64"]).decode("utf-8", errors="replace")
            parsed = parse_param_layout_configs(text, effect_filter=effect_filter)
            return {"ok": True, "config_path": raw["config_path"], **parsed}

        if kind == "logs":
            raw = self.transport.run_powershell_json(
                f"""
                $base = {ps_quote(base_root)}
                $verHint = {ps_quote(ver_hint)}
                $verPref = {ps_quote(ver_pref)}
                if (-not $verHint -and $verPref -and (Test-Path -LiteralPath (Join-Path $base $verPref))) {{ $verHint = $verPref }}
                $verDir = if ($verHint) {{ Join-Path $base $verHint }} else {{
                    (Get-ChildItem -LiteralPath $base -Directory -Filter 'FW*' -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1).FullName
                }}
                if (-not $verDir) {{ throw "No FW* installation root found under $base" }}
                $logDir = Join-Path $verDir 'root\\logs'
                $logs = if (Test-Path -LiteralPath $logDir) {{
                    @(Get-ChildItem -LiteralPath $logDir -File -Filter '*.txt' -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 10)
                }} else {{ @() }}
                $latestTail = @()
                $latestPath = $null
                if ($logs.Count -gt 0) {{
                    $latestPath = $logs[0].FullName
                    $allLines = [IO.File]::ReadAllLines($latestPath)
                    $take = [Math]::Min({int(tail_lines)}, $allLines.Length)
                    if ($take -gt 0) {{
                        $latestTail = @($allLines[($allLines.Length - $take)..($allLines.Length - 1)])
                    }}
                }}
                $dumpDir = Join-Path $verDir 'root\\System\\minidumps'
                $dumps = if (Test-Path -LiteralPath $dumpDir) {{
                    @(Get-ChildItem -LiteralPath $dumpDir -File -Filter '*.dmp' -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 10 | ForEach-Object {{
                        [ordered]@{{ name = $_.Name; bytes = $_.Length; last_write_utc = $_.LastWriteTimeUtc.ToString('o') }}
                    }})
                }} else {{ @() }}
                $result = [ordered]@{{
                    ok = $true
                    version_root = $verDir
                    log_dir = $logDir
                    recent_logs = @($logs | ForEach-Object {{ [ordered]@{{ name = $_.Name; bytes = $_.Length; last_write_utc = $_.LastWriteTimeUtc.ToString('o') }} }})
                    latest_log = $latestPath
                    latest_tail = $latestTail
                    recent_minidumps = $dumps
                }}
                """,
                timeout=25,
            )
            if raw.get("ok"):
                raw["recent_logs"] = _as_list(raw.get("recent_logs"))
                raw["recent_minidumps"] = _as_list(raw.get("recent_minidumps"))
                raw["latest_tail"] = _clean_cli_output({"lines": raw.get("latest_tail")}, max_lines=tail_lines)["lines"]
            return raw

        if kind in {"users", "notes", "ocio_luts", "format_specs"}:
            res = self.transport.run_powershell_json(
                f"""
                $base = {ps_quote(base_root)}
                $verHint = {ps_quote(ver_hint)}
                $verPref = {ps_quote(ver_pref)}
                if (-not $verHint -and $verPref -and (Test-Path -LiteralPath (Join-Path $base $verPref))) {{ $verHint = $verPref }}
                $verDir = if ($verHint) {{ Join-Path $base $verHint }} else {{
                    (Get-ChildItem -LiteralPath $base -Directory -Filter 'FW*' -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1).FullName
                }}
                if (-not $verDir) {{ throw "No FW* installation root found under $base" }}
                $kind = {ps_quote(kind)}
                if ($kind -eq 'users') {{
                    $uDir = Join-Path $verDir 'root\\Users'
                    $items = if (Test-Path -LiteralPath $uDir) {{ @(Get-ChildItem -LiteralPath $uDir -Directory | Select-Object -ExpandProperty Name | Sort-Object) }} else {{ @() }}
                    $result = [ordered]@{{ ok = $true; kind = 'users'; version_root = $verDir; users = $items }}
                }} elseif ($kind -eq 'notes') {{
                    $nDir = Join-Path $base 'Notes'
                    foreach ($who in @({ps_quote(self.target.phoenix_user or "Default")}, 'AllUsers')) {{
                        $pf = Join-Path $verDir ('root\\Users\\' + $who + '\\general.prefs')
                        if (Test-Path -LiteralPath $pf) {{
                            $m = Select-String -LiteralPath $pf -Pattern '^\\s*notesRootDir\\s+"([^"]+)"' -Encoding Default | Select-Object -First 1
                            if ($m) {{ $nDir = $m.Matches[0].Groups[1].Value.TrimEnd('\\', '/'); break }}
                        }}
                    }}
                    $bins = if (Test-Path -LiteralPath $nDir) {{
                        @(Get-ChildItem -LiteralPath $nDir -ErrorAction SilentlyContinue | ForEach-Object {{
                            if ($_.PSIsContainer) {{
                                $files = @(Get-ChildItem -LiteralPath $_.FullName -File -Filter '*.note' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
                                [ordered]@{{ project = $_.Name; path = $_.FullName; notes = $files }}
                            }} else {{
                                [ordered]@{{ project = '(root)'; path = $_.FullName; notes = @($_.Name) }}
                            }}
                        }})
                    }} else {{ @() }}
                    $result = [ordered]@{{ ok = $true; kind = 'notes'; notes_root = $nDir; bins = $bins }}
                }} elseif ($kind -eq 'ocio_luts') {{
                    $ocioDir = Join-Path $verDir 'root\\OCIO'
                    $dolbyDir = Join-Path $verDir 'root\\DolbyCM-LUTs'
                    $cmsDir = Join-Path $verDir 'root\\cms'
                    $result = [ordered]@{{
                        ok = $true
                        kind = 'ocio_luts'
                        version_root = $verDir
                        ocio_configs = if (Test-Path -LiteralPath $ocioDir) {{ @(Get-ChildItem -LiteralPath $ocioDir -File | Select-Object -ExpandProperty Name | Sort-Object) }} else {{ @() }}
                        dolby_luts = if (Test-Path -LiteralPath $dolbyDir) {{ @(Get-ChildItem -LiteralPath $dolbyDir -File | Select-Object -First 40 -ExpandProperty Name | Sort-Object) }} else {{ @() }}
                        cms_files = if (Test-Path -LiteralPath $cmsDir) {{ @(Get-ChildItem -LiteralPath $cmsDir -File | Select-Object -First 40 -ExpandProperty Name | Sort-Object) }} else {{ @() }}
                    }}
                }} else {{
                    $specDir = Join-Path $verDir 'example_files\\format_specs'
                    $specs = [ordered]@{{}}
                    if (Test-Path -LiteralPath $specDir) {{
                        foreach ($sf in @(Get-ChildItem -LiteralPath $specDir -File -Filter '*.spec' | Sort-Object Name)) {{
                            $specs[$sf.Name] = [IO.File]::ReadAllText($sf.FullName)
                        }}
                    }}
                    $uof = Join-Path $verDir 'example_files\\userOutputFormats.prefs'
                    $result = [ordered]@{{
                        ok = $true
                        kind = 'format_specs'
                        version_root = $verDir
                        specs = $specs
                        user_output_formats_example = if (Test-Path -LiteralPath $uof) {{ [IO.File]::ReadAllText($uof) }} else {{ $null }}
                    }}
                }}
                """,
                timeout=25,
            )
            if res.get("ok"):
                for key in ("users", "bins", "ocio_configs", "dolby_luts", "cms_files"):
                    if key in res:
                        res[key] = _as_list(res[key])
                if "bins" in res:
                    for b in res["bins"]:
                        if isinstance(b, dict) and "notes" in b:
                            b["notes"] = _as_list(b["notes"])
            return res

        raise ValueError(
            f"Unknown workspace kind '{kind}'. Use users, notes, ocio_luts, format_specs, effect_schema, or logs."
        )

    def verify_dpx(
        self,
        folder: str,
        *,
        expected_bit_depth: int | None = None,
        expected_padding: int = 7,
        expected_first_frame: int | None = None,
        expected_count: int | None = None,
        require_log: bool = True,
        check_private_frame: bool = True,
        check_timecode: bool = True,
        ignore_collision_prefixed: bool = False,
        name_prefix: str = "",
    ) -> dict[str, Any]:
        """Verify DPX sequence locally if path exists on this machine, else remotely on target."""
        if Path(folder).is_dir():
            return verify_dpx_folder_local(
                folder,
                expected_bit_depth=expected_bit_depth,
                expected_padding=expected_padding,
                expected_first_frame=expected_first_frame,
                expected_count=expected_count,
                require_log=require_log,
                check_private_frame=check_private_frame,
                check_timecode=check_timecode,
                ignore_collision_prefixed=ignore_collision_prefixed,
                name_prefix=name_prefix,
            )
        return verify_dpx_folder_remote(
            self.target,
            folder,
            expected_bit_depth=expected_bit_depth,
            expected_padding=expected_padding,
            expected_first_frame=expected_first_frame,
            expected_count=expected_count,
            require_log=require_log,
            check_private_frame=check_private_frame,
            check_timecode=check_timecode,
            ignore_collision_prefixed=ignore_collision_prefixed,
            name_prefix=name_prefix,
        )

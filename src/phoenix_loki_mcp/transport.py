"""Local and remote Windows PowerShell execution transport."""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import win_py as _win_py
from .config import TargetSpec, redact_sensitive

JSON_BEGIN = "___PHX_MCP_JSON_BEGIN___"
JSON_END = "___PHX_MCP_JSON_END___"
_REMOTE_PYTHON_CACHE: dict[str, str | None] = {}
_WIN_PY_SOURCE: str | None = None


def _get_win_py_source() -> str:
    global _WIN_PY_SOURCE
    if _WIN_PY_SOURCE is None:
        raw = Path(_win_py.__file__).read_text(encoding="utf-8")
        # paint.py travels with the worker: its functions are defined after the worker's own, before any action runs.
        paint_src = Path(_win_py.__file__).with_name("paint.py").read_text(encoding="utf-8")
        raw += "\n" + paint_src.replace("from __future__ import annotations\n", "", 1)
        # Strip leading module docstring and blank/comment-only lines so the compressed
        # payload stays well under Windows's 8,191-char command-line limit (no scp needed).
        lines = [ln for ln in raw.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        _WIN_PY_SOURCE = "\n".join(lines) + "\n"
    return _WIN_PY_SOURCE


class TransportError(RuntimeError):
    """Raised when local or remote command execution fails."""


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str


def encode_powershell_command(script: str) -> str:
    """Encode a PowerShell script as UTF-16LE base64 for -EncodedCommand."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def ps_quote(value: str) -> str:
    """Safely single-quote a string literal in PowerShell."""
    return "'" + str(value).replace("'", "''") + "'"


def ps_array(items: list[str]) -> str:
    """Render a PowerShell string array literal."""
    if not items:
        return "@()"
    return "@(" + ", ".join(ps_quote(item) for item in items) + ")"


def extract_json_payload(stdout: str, stderr: str = "") -> dict[str, Any]:
    """Extract the delimited JSON object from PowerShell stdout."""
    match = re.search(
        re.escape(JSON_BEGIN) + r"\s*(\{.*?\})\s*" + re.escape(JSON_END),
        stdout,
        flags=re.DOTALL,
    )
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise TransportError(f"Malformed JSON payload from remote helper: {exc}") from exc

    # Fallback: try parsing the last JSON object line
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

    detail = redact_sensitive((stderr or stdout or "no output").strip())
    raise TransportError(f"No structured JSON output returned from target: {detail[:600]}")


class WindowsTransport:
    """Executes PowerShell scripts either locally on Windows or remotely over SSH."""

    def __init__(self, target: TargetSpec, connect_timeout: int = 10):
        self.target = target
        self.connect_timeout = connect_timeout

    def run_powershell(self, script: str, timeout: int = 120) -> CommandResult:
        """Run a PowerShell script on the target Windows host without ever reading ConPTY stdin.

        Windows OpenSSH ConPTY stdin (`[Console]::In.ReadToEnd()` / `ReadLine()`) can hang
        or spin-allocate gigabytes of RAM if a client disconnects or times out. We avoid
        stdin completely across all script sizes:
        - Small scripts (UTF-16LE base64 <= 6,000 chars): direct
          `-NoProfile -NonInteractive -InputFormat None -EncodedCommand <b64>` with `stdin=DEVNULL`.
        - Medium/large scripts (gzip+base64 <= 6,800 chars, ~25-35 KB raw PS): single-line
          gzip-decompress bootstrap via `-InputFormat None -Command "..."` with `stdin=DEVNULL`.
        - Very large payloads (e.g., big `.comp` uploads): upload a temporary `.ps1` via `scp`
          (or local temp file), execute with `-InputFormat None -File`, and delete immediately.
        """
        wrapped = (
            "$ProgressPreference = 'SilentlyContinue'\n"
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            + script
            + "\n"
        )
        direct_encoded = encode_powershell_command(wrapped)

        # Tier 1: Direct -EncodedCommand (handles most probes and CLI calls)
        if len(direct_encoded) <= 6000:
            ps_args = ["-NoProfile", "-NonInteractive", "-InputFormat", "None", "-EncodedCommand", direct_encoded]
            return self._exec_ps_args(ps_args, timeout=timeout)

        # Tier 2: Gzip-compressed UTF-8 payload in -Command (zero stdin, zero temp files)
        gz_b64 = base64.b64encode(gzip.compress(wrapped.encode("utf-8"), compresslevel=9)).decode("ascii")
        if len(gz_b64) <= 6800:
            # Pure ASCII, no double quotes or shell metacharacters inside base64
            bootstrap = (
                f"$m=New-Object IO.MemoryStream(,[Convert]::FromBase64String('{gz_b64}'));"
                "$g=New-Object IO.Compression.GzipStream($m,[IO.Compression.CompressionMode]::Decompress);"
                "$r=New-Object IO.StreamReader($g,[Text.Encoding]::UTF8);"
                "$c=$r.ReadToEnd();$r.Dispose();$g.Dispose();$m.Dispose();Invoke-Expression $c"
            )
            ps_args = ["-NoProfile", "-NonInteractive", "-InputFormat", "None", "-Command", bootstrap]
            return self._exec_ps_args(ps_args, timeout=timeout, raw_ssh_cmd=f'powershell -NoProfile -NonInteractive -InputFormat None -Command "{bootstrap}"')

        # Tier 3: Temporary .ps1 file (local or uploaded over scp), still zero stdin
        if self.target.transport == "local":
            with tempfile.NamedTemporaryFile("w", suffix=".ps1", encoding="utf-8-sig", delete=False) as tf:
                tf.write(wrapped)
                tmp_path = tf.name
            try:
                ps_args = ["-NoProfile", "-NonInteractive", "-InputFormat", "None", "-ExecutionPolicy", "Bypass", "-File", tmp_path]
                return self._exec_ps_args(ps_args, timeout=timeout)
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        if self.target.transport == "ssh":
            ssh_host = self.target.ssh_host or self.target.name
            if not ssh_host:
                raise TransportError("SSH target has no ssh_host configured.")
            scp_exe = shutil.which("scp") or "scp"
            remote_name = f"phx_mcp_{uuid.uuid4().hex}.ps1"
            with tempfile.NamedTemporaryFile("w", suffix=".ps1", encoding="utf-8-sig", delete=False) as tf:
                tf.write(wrapped)
                local_tmp = tf.name
            try:
                up = subprocess.run(
                    [scp_exe, "-q", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.connect_timeout}", local_tmp, f"{ssh_host}:{remote_name}"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if up.returncode != 0:
                    raise TransportError(f"scp upload failed for large script on '{self.target.name}': {up.stderr.strip()}")
            finally:
                try:
                    os.unlink(local_tmp)
                except OSError:
                    pass
            runner = (
                f"$p=Join-Path $HOME '{remote_name}';"
                "try { & $p } finally { Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue }"
            )
            runner_b64 = encode_powershell_command(runner)
            ps_args = ["-NoProfile", "-NonInteractive", "-InputFormat", "None", "-ExecutionPolicy", "Bypass", "-EncodedCommand", runner_b64]
            return self._exec_ps_args(ps_args, timeout=timeout)

        raise TransportError(f"Unsupported transport: {self.target.transport}")

    def _exec_ps_args(self, ps_args: list[str], *, timeout: int, raw_ssh_cmd: str | None = None) -> CommandResult:
        if self.target.transport == "local":
            if os.name != "nt":
                raise TransportError(
                    "Local Phoenix execution requires Windows. "
                    "Use a remote Windows target via SSH (e.g. target='grade-ws1')."
                )
            ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh") or "powershell.exe"
            cmd = [ps_exe, *ps_args]
        elif self.target.transport == "ssh":
            ssh_host = self.target.ssh_host or self.target.name
            if not ssh_host:
                raise TransportError("SSH target has no ssh_host configured.")
            ssh_exe = shutil.which("ssh") or "ssh"
            remote_cmd = raw_ssh_cmd or ("powershell " + " ".join(ps_args))
            cmd = [
                ssh_exe,
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ConnectTimeout={self.connect_timeout}",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=3",
                ssh_host,
                remote_cmd,
            ]
        else:
            raise TransportError(f"Unsupported transport: {self.target.transport}")

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportError(
                f"Transport command timed out after {timeout}s on target '{self.target.name}'."
            ) from exc
        except FileNotFoundError as exc:
            raise TransportError(f"Required executable not found: {cmd[0]}") from exc

        return CommandResult(
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )

    def run_powershell_json(self, script: str, timeout: int = 120) -> dict[str, Any]:
        """Run a PowerShell script that assigns `$result` and returns it as JSON."""
        full_script = (
            "$ErrorActionPreference = 'Stop'\n"
            "$result = $null\n"
            "try {\n"
            f"{script}\n"
            "} catch {\n"
            "  $result = [ordered]@{ ok = $false; error = $_.Exception.Message }\n"
            "}\n"
            f"Write-Output {ps_quote(JSON_BEGIN)}\n"
            "Write-Output ($result | ConvertTo-Json -Depth 12 -Compress)\n"
            f"Write-Output {ps_quote(JSON_END)}\n"
        )
        res = self.run_powershell(full_script, timeout=timeout)
        # Retry once ONLY on pre-execution Windows OpenSSH / CLR startup failures
        # (script never ran, so retrying is safe and side-effect-free).
        if (
            self.target.transport == "ssh"
            and JSON_BEGIN not in res.stdout
            and any(
                marker in (res.stderr or "")
                for marker in ("Thread failed to start", "8007000e", "0xc0000142")
            )
        ):
            time.sleep(1.5)
            res = self.run_powershell(full_script, timeout=timeout)
        return extract_json_payload(res.stdout, res.stderr)

    def detect_remote_python(self) -> str | None:
        """Detect a working Python 3 executable on the remote SSH target (cached per host)."""
        if self.target.transport == "local":
            return "local"
        ssh_host = self.target.ssh_host or self.target.name
        if not ssh_host:
            return None
        if ssh_host in _REMOTE_PYTHON_CACHE:
            return _REMOTE_PYTHON_CACHE[ssh_host]
        ssh_exe = shutil.which("ssh") or "ssh"
        for candidate in ("python", "python3", "py -3"):
            try:
                proc = subprocess.run(
                    [
                        ssh_exe,
                        "-T",
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        f"ConnectTimeout={self.connect_timeout}",
                        ssh_host,
                        f'{candidate} -c "import sys; print(sys.version_info[0])"',
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=12,
                    check=False,
                )
                if proc.returncode == 0 and any(ln.strip() == "3" for ln in proc.stdout.splitlines()):
                    _REMOTE_PYTHON_CACHE[ssh_host] = candidate
                    return candidate
            except Exception:
                continue
        _REMOTE_PYTHON_CACHE[ssh_host] = None
        return None

    def use_python(self) -> bool:
        """Return True when the Python Windows backend should be used for this target."""
        backend = (self.target.backend or "auto").lower()
        if backend == "powershell":
            return False
        if self.target.transport == "local":
            if os.name != "nt":
                raise TransportError(
                    "Local Phoenix execution requires Windows. "
                    "Use a remote Windows target via SSH (e.g. target='grade-ws1')."
                )
            return True
        py_cmd = self.detect_remote_python()
        if backend == "python" and not py_cmd:
            raise TransportError(f"Target '{self.target.name}' requires Python backend but Python 3 was not found.")
        return py_cmd is not None

    def run_win_py(self, action: str, payload: dict[str, Any] | None = None, *, timeout: int = 120) -> dict[str, Any]:
        """Execute a `win_py` action directly (local Windows) or over SSH via Python 3 (zero PowerShell)."""
        args = payload or {}
        if self.target.transport == "local":
            if os.name != "nt":
                raise TransportError(
                    "Local Phoenix execution requires Windows. "
                    "Use a remote Windows target via SSH (e.g. target='grade-ws1')."
                )
            return _win_py.dispatch_win_py(action, args)

        py_cmd = self.detect_remote_python()
        if not py_cmd:
            raise TransportError(f"Python 3 not available on target '{self.target.name}'.")

        ssh_host = self.target.ssh_host or self.target.name
        if not ssh_host:
            raise TransportError("SSH target has no ssh_host configured.")
        ssh_exe = shutil.which("ssh") or "ssh"

        driver = (
            _get_win_py_source()
            + "\n"
            + f"_res = dispatch_win_py({json.dumps(action)}, json.loads({json.dumps(json.dumps(args))}))\n"
            + f"print({json.dumps(JSON_BEGIN)})\n"
            + "print(json.dumps(_res))\n"
            + f"print({json.dumps(JSON_END)})\n"
        )
        z_b64 = base64.b64encode(zlib.compress(driver.encode("utf-8"), level=9)).decode("ascii")

        if len(z_b64) <= 6800:
            remote_cmd = f'{py_cmd} -c "import base64,zlib; exec(zlib.decompress(base64.b64decode(\'{z_b64}\')))"'
        else:
            scp_exe = shutil.which("scp") or "scp"
            remote_name = f"phx_mcp_{uuid.uuid4().hex}.py"
            with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
                tf.write(driver)
                local_tmp = tf.name
            try:
                up = subprocess.run(
                    [scp_exe, "-q", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.connect_timeout}", local_tmp, f"{ssh_host}:{remote_name}"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if up.returncode != 0:
                    raise TransportError(f"scp upload failed for remote Python helper: {up.stderr.strip()}")
            finally:
                try:
                    os.unlink(local_tmp)
                except OSError:
                    pass
            runner_code = (
                f"import os, runpy\n"
                f"p = os.path.expanduser('~/{remote_name}')\n"
                f"try:\n"
                f"    runpy.run_path(p)\n"
                f"finally:\n"
                f"    if os.path.exists(p): os.remove(p)\n"
            )
            r_b64 = base64.b64encode(runner_code.encode("utf-8")).decode("ascii")
            remote_cmd = f'{py_cmd} -c "import base64; exec(base64.b64decode(\'{r_b64}\'))"'

        try:
            proc = subprocess.run(
                [
                    ssh_exe,
                    "-T",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    f"ConnectTimeout={self.connect_timeout}",
                    "-o",
                    "ServerAliveInterval=15",
                    "-o",
                    "ServerAliveCountMax=3",
                    ssh_host,
                    remote_cmd,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportError(
                f"Transport command timed out after {timeout}s on target '{self.target.name}'."
            ) from exc
        except FileNotFoundError as exc:
            raise TransportError(f"Required executable not found: {ssh_exe}") from exc

        return extract_json_payload(proc.stdout, proc.stderr)

    def test_reachable(self, timeout: int = 15) -> dict[str, Any]:
        """Verify basic reachability and return hostname / OS metadata."""
        try:
            if self.use_python():
                return self.run_win_py("test_reachable", {}, timeout=timeout)
            payload = self.run_powershell_json(
                """
                $result = [ordered]@{
                    ok = $true
                    computer_name = $env:COMPUTERNAME
                    user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
                    session_id = (Get-Process -Id $PID).SessionId
                    os_version = [Environment]::OSVersion.VersionString
                }
                """,
                timeout=timeout,
            )
            return payload
        except TransportError as exc:
            return {"ok": False, "error": str(exc)}

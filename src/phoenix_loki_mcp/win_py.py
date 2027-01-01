"""Self-contained pure-stdlib Windows worker executed locally or remotely via Python.

When Python 3 is installed on the target Windows host (or when running locally
on Windows), `WindowsTransport.run_win_py()` dispatches actions here instead of
spawning Windows PowerShell 5.1. Benefits verified in production lab ops:
- ~0.3s startup overhead vs 2-4s for PowerShell 5.1
- Immune to Windows Session 0 non-interactive desktop heap exhaustion
- Immune to PowerShell 5.1 `ConvertTo-Json` single-item / empty-array quirks
- Immune to OpenSSH ConPTY stdin hangs (always runs with `stdin=DEVNULL`)
- Native `sqlite3` immutable RO inspection and native `struct` DPX verification
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import datetime
import hashlib
import json
import ntpath
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time
import uuid
import zlib
from pathlib import Path
from typing import Any

if globals().get("__package__"):
    from .paint import paint_read, paint_restore, paint_write


def _tc_bytes(hdr: bytes) -> bytes:
    """DPX timecode as hh mm ss ff BCD bytes.

    The timecode is a 32-bit word in the file's byte order, so a little-endian
    (XPDS) file stores it as ff ss mm hh.
    """
    raw = bytes(hdr[1920:1924])
    return raw[::-1] if hdr[:4] == b"XPDS" else raw


def _iso_utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _ver_tuple(folder_name: str) -> tuple[int, int]:
    m = re.match(r"^(?:FW)?(\d{4})[_\.](\d+)$", folder_name, re.I)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _get_phoenix_candidates() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for root in (r"C:\Program Files\Phoenix", r"C:\Program Files\Nucoda"):
        if not os.path.isdir(root):
            continue
        for dp, _, files in os.walk(root):
            for fn in files:
                low = fn.lower()
                if low not in ("phoenix_finish.exe", "nucoda.exe"):
                    continue
                full = os.path.join(dp, fn)
                folder = os.path.basename(dp)
                vt = _ver_tuple(folder)
                st = os.stat(full)
                items.append({
                    "app": "phoenix" if low == "phoenix_finish.exe" else "nucoda",
                    "version": f"{vt[0]}.{vt[1]}",
                    "_vt": vt,
                    "folder": folder,
                    "path": full,
                    "file_version": f"{vt[0]}.{vt[1]}",
                    "last_write_utc": _iso_utc(st.st_mtime),
                })
    items.sort(key=lambda x: (0 if x["app"] == "phoenix" else 1, -x["_vt"][0], -x["_vt"][1], x["last_write_utc"]))
    for it in items:
        it.pop("_vt", None)
    return items


def _resolve_phoenix_exe(explicit: str = "", req_ver: str = "", preferred_app: str = "phoenix") -> str:
    if explicit and explicit.strip():
        if not os.path.isfile(explicit):
            raise FileNotFoundError(f"Configured Phoenix executable not found: {explicit}")
        return os.path.abspath(explicit)
    cands = _get_phoenix_candidates()
    if not cands:
        raise FileNotFoundError("No Phoenix Finish or Nucoda executable found under C:\\Program Files\\Phoenix or Nucoda.")
    if preferred_app:
        filt = [c for c in cands if c["app"] == preferred_app]
        if filt:
            cands = filt
    if req_ver:
        norm = re.sub(r"^FW", "", req_ver, flags=re.I).replace("_", ".")
        matched = [c for c in cands if c["version"] == norm or norm.lower() in c["folder"].lower() or norm.lower() in c["path"].lower()]
        if not matched:
            avail = ", ".join(f"{c['app']} {c['version']} ({c['folder']})" for c in cands)
            raise FileNotFoundError(f"Requested Phoenix version '{req_ver}' not found. Available: {avail}")
        return matched[0]["path"]
    return cands[0]["path"]


def _get_proc_cmdline(pid: int) -> str:
    if os.name != "nt":
        return ""
    try:
        ntdll = ctypes.windll.ntdll
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wt.HANDLE
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.CloseHandle.argtypes = [wt.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return ""
        try:
            class US(ctypes.Structure):
                _fields_ = [("Length", wt.USHORT), ("MaximumLength", wt.USHORT), ("Buffer", ctypes.c_void_p)]
            buf = ctypes.create_string_buffer(16384)
            rl = wt.ULONG(0)
            if ntdll.NtQueryInformationProcess(h, 60, buf, len(buf), ctypes.byref(rl)) != 0:
                return ""
            us = US.from_buffer(buf)
            return ctypes.wstring_at(us.Buffer, us.Length // 2) if (us.Buffer and us.Length) else ""
        finally:
            k32.CloseHandle(h)
    except Exception:
        return ""


def _list_procs_by_name(names: set[str]) -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    out = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True, errors="replace")
    procs: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 5 and parts[1].isdigit() and parts[0].lower() in names:
            pid = int(parts[1])
            sess = int(parts[3]) if parts[3].isdigit() else -1
            procs.append({"name": parts[0], "pid": pid, "session_id": sess, "cmdline": _get_proc_cmdline(pid)})
    return procs


def _invoke_phoenix(exe: str, arguments: list[str], timeout: int = 180, ofx_plugin_path: str = "") -> dict[str, Any]:
    is_testlock = "--testlock" in arguments
    before_pids = {p["pid"] for p in _list_procs_by_name({"phoenix_finish.exe", "nucoda.exe"})} if is_testlock else set()
    env = os.environ.copy()
    if ofx_plugin_path:
        env["OFX_PLUGIN_PATH"] = ofx_plugin_path
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [exe, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL, capture_output=True)
        else:
            proc.kill()
        proc.communicate()
        raise TimeoutError(f"Phoenix CLI timed out after {timeout}s (PID {proc.pid} terminated).")
    dur = round(time.monotonic() - t0, 3)
    cleaned: list[int] = []
    if is_testlock:
        time.sleep(0.25)
        for p in _list_procs_by_name({"phoenix_finish.exe", "nucoda.exe"}):
            if p["pid"] not in before_pids and "--testlock" in p["cmdline"]:
                subprocess.run(["taskkill", "/F", "/PID", str(p["pid"])], stdin=subprocess.DEVNULL, capture_output=True)
                cleaned.append(p["pid"])
    merged = (out_b + b"\n" + err_b).decode("utf-8", errors="replace")
    lines = [ln for ln in merged.splitlines() if ln.strip()]
    return {"exit_code": proc.returncode, "duration_seconds": dur, "lines": lines, "cleaned_testlock_pids": cleaned}


def _assert_unlocked(exe: str, lock_timeout: int = 30) -> dict[str, Any]:
    res = _invoke_phoenix(exe, ["--testlock"], timeout=lock_timeout)
    if res["exit_code"] == 1:
        raise RuntimeError(f"Phoenix GUI/project lock active on {exe} (--testlock returned 1). Refusing headless mutation.")
    if res["exit_code"] != 0:
        raise RuntimeError(f"Phoenix --testlock returned unexpected exit code {res['exit_code']}.")
    return res


def _resolve_ver_root(base: str, ver_hint: str = "") -> str:
    if ver_hint:
        p = os.path.join(base, ver_hint)
        if not os.path.isdir(p):
            raise FileNotFoundError(f"Version root not found: {p}")
        return p
    if not os.path.isdir(base):
        raise FileNotFoundError(f"Base root not found: {base}")
    dirs = sorted(
        [d for d in os.listdir(base) if d.upper().startswith("FW") and os.path.isdir(os.path.join(base, d))],
        reverse=True,
    )
    if not dirs:
        raise FileNotFoundError(f"No FW* installation root found under {base}")
    return os.path.join(base, dirs[0])



def _pref_dir(ver_dir: str, key: str, user: str = "Default") -> str | None:
    """A folder setting (e.g. notesRootDir, projectRootDir) from the user's general.prefs, else AllUsers."""
    for who in (user, "AllUsers"):
        prefs = Path(ver_dir) / "root" / "Users" / who / "general.prefs"
        try:
            text = prefs.read_bytes().decode("latin-1")
        except OSError:
            continue
        m = re.search(r'^\s*' + re.escape(key) + r'\s+"([^"]+)"', text, re.M)
        if m and m.group(1).strip():
            return m.group(1).rstrip("\\/")
    return None


def _notes_root_from_prefs(ver_dir: str, base: str, user: str = "Default") -> str:
    """Notes folder as set in the app's prefs (notesRootDir), else <base>\\Notes."""
    return _pref_dir(ver_dir, "notesRootDir", user) or str(Path(base) / "Notes")


def _folder_settings(selected: str | None, app: str, user: str) -> dict[str, Any]:
    """Where the selected app keeps projects, notes and media cache, and whether each is reachable now.
    A projects folder on an offline share makes every project command fail with 'Unable to open any project'."""
    if not selected:
        return {}
    base = r"C:\Nucoda" if (app == "nucoda" or "nucoda" in selected.lower()) else r"C:\Phoenix"
    ver_dir = os.path.join(base, os.path.basename(os.path.dirname(selected)))
    out: dict[str, Any] = {"user": user}
    for label, key in (("projects", "projectRootDir"), ("notes", "notesRootDir"), ("media_cache", "cacheRootDir")):
        path = _pref_dir(ver_dir, key, user)
        if path:
            out[label] = {"path": path, "reachable": os.path.isdir(path)}
    return out

_LICENCE_DIRS = (r"C:\Filmworkz\License", r"C:\Phoenix\License", r"C:\Nucoda\License",
                 r"C:\ProgramData\Reprise\digitalvis")


def _licences(today: "datetime.date | None" = None, dirs: tuple[str, ...] = _LICENCE_DIRS) -> list[dict[str, Any]]:
    """Product, version and expiry of each Filmworkz/RLM licence file. Never keys, signatures or host ids;
    activation keys in file names are cut to their last four digits."""
    today = today or datetime.date.today()
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            path = os.path.join(d, name)
            if not os.path.isfile(path):
                continue
            shown = re.sub(r"\d{4}-\d{4}-\d{4}-(\d{4})", r"…\1", name)
            found = False
            try:
                with open(path, "r", errors="replace") as fh:
                    for line in fh:
                        m = re.match(r"\s*(?:LICENSE|FEATURE|INCREMENT)\s+\S+\s+(\S+)\s+(\S+)\s+(\S+)", line)
                        if not m:
                            continue
                        found = True
                        product, version, exp = m.groups()
                        key = (d, shown, product, version)
                        if key in seen:
                            continue
                        seen.add(key)
                        expired = None
                        if exp.lower() not in ("permanent", "0"):
                            try:
                                expired = datetime.datetime.strptime(exp, "%d-%b-%Y").date() < today
                            except ValueError:
                                pass
                        else:
                            expired = False
                        out.append({"product": product, "version": version, "expires": exp, "expired": expired,
                                    "file": shown, "folder": d})
            except OSError:
                continue
            if not found and d.endswith("digitalvis"):
                out.append({"product": name, "version": None, "expires": None, "expired": None, "file": shown, "folder": d})
    return out


def act_test_reachable(_: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "computer_name": os.environ.get("COMPUTERNAME", ""),
        "user": os.environ.get("USERNAME", ""),
        "backend": "python",
        "python_version": ".".join(map(str, __import__("sys").version_info[:3])),
    }


def act_discover(p: dict[str, Any]) -> dict[str, Any]:
    cands = _get_phoenix_candidates()
    selected = None
    if cands:
        try:
            selected = _resolve_phoenix_exe(p.get("phoenix_path", ""), p.get("phoenix_version", ""), p.get("preferred_app", "phoenix"))
        except Exception:
            selected = cands[0]["path"]
    procs = []
    for pr in _list_procs_by_name({"phoenix_finish.exe", "nucoda.exe"}):
        cl = pr["cmdline"]
        mode = "export" if re.search(r"--export\b", cl, re.I) else "render-output" if re.search(r"--render-output\b", cl, re.I) else "testlock" if re.search(r"--testlock\b", cl, re.I) else "gui"
        procs.append({"name": pr["name"], "pid": pr["pid"], "session_id": pr["session_id"], "mode": mode})
    features = _licences()
    lock_status, lock_exit, cleaned = "not_checked", None, []
    if p.get("check_lock", True) and selected:
        try:
            lr = _invoke_phoenix(selected, ["--testlock"], timeout=int(p.get("lock_timeout", 20)))
            lock_exit = lr["exit_code"]
            cleaned = lr["cleaned_testlock_pids"]
            lock_status = "unlocked" if lock_exit == 0 else "gui_lock_active" if lock_exit == 1 else f"unexpected_exit_{lock_exit}"
        except Exception as exc:
            lock_status = f"probe_error: {exc}"
    return {
        "ok": True,
        "target": p.get("target", ""),
        "computer_name": os.environ.get("COMPUTERNAME", ""),
        "backend": "python",
        "selected_executable": selected,
        "installations": cands,
        "active_processes": procs,
        "license_features": features,
        "folders": _folder_settings(selected, p.get("preferred_app", "phoenix"), str(p.get("user") or "Default")),
        "gui_lock": {"status": lock_status, "exit_code": lock_exit, "cleaned_testlock_pids": cleaned},
    }


def _assert_phoenix_cli_features(exe: str, arguments: list[str]) -> None:
    features = {"--auto-fix", "--export-batch"}.intersection(arguments)
    if not features:
        return
    result = _invoke_phoenix(exe, ["--help"], timeout=30)
    for feature in sorted(features):
        pattern = re.compile(r"^\s*" + re.escape(feature) + r"(?=\s|$)")
        if result["exit_code"] != 0 or not any(pattern.match(line) for line in result["lines"]):
            raise ValueError(
                f"{feature} requires Phoenix Finish 2026.4 or later. "
                f"The selected executable does not advertise it in --help: {exe}"
            )


def _assert_auto_fix_target(exe: str, user: str, project: str, composition: str) -> None:
    checks = (
        (["--user", user, "--list"], project, "an existing online project"),
        (["--user", user, "--project", project, "--list"], composition, "an existing composition"),
    )
    for args, name, context in checks:
        result = _invoke_phoenix(exe, args, timeout=30)
        pattern = re.compile(r"^\s*\d+:\s*" + re.escape(name) + r"(?:\s+\(online\))?(?:\s+-\s+.*)?\s*$")
        if result["exit_code"] != 0 or not any(pattern.match(line) for line in result["lines"]):
            raise ValueError(f"Auto-fix needs {context}. Could not verify {name!r} in --list.")


def act_run_cli(p: dict[str, Any]) -> dict[str, Any]:
    exe = _resolve_phoenix_exe(p.get("phoenix_path", ""), p.get("phoenix_version", ""), p.get("preferred_app", "phoenix"))
    full_args = [str(a) for a in p["arguments"]]
    if "--capture-list" in full_args and "FW2026_1" in exe:
        raise ValueError("--capture-list is blocked on Phoenix FW2026_1 due to a documented native crash.")
    warnings: list[str] = []
    if "--render-all-frames" in full_args:
        vt = _ver_tuple(os.path.basename(os.path.dirname(exe)))
        if vt != (0, 0) and vt < (2026, 0):
            full_args = [a for a in full_args if a != "--render-all-frames"]
            warnings.append(f"--render-all-frames requires Phoenix/Nucoda 2026.x+; omitted on {os.path.basename(os.path.dirname(exe))}.")
    require_unlocked = p.get("require_unlocked", True) or bool({"--auto-fix", "--export-batch"}.intersection(full_args))
    lock_check = _assert_unlocked(exe, int(p.get("lock_timeout", 30))) if require_unlocked else None
    _assert_phoenix_cli_features(exe, full_args)
    if p.get("auto_fix_target"):
        _assert_auto_fix_target(exe, *p["auto_fix_target"])
    run = _invoke_phoenix(exe, full_args, timeout=int(p.get("timeout", 180)), ofx_plugin_path=p.get("ofx_plugin_path", ""))
    res: dict[str, Any] = {
        "ok": run["exit_code"] == 0,
        "executable": exe,
        "arguments": full_args,
        "exit_code": run["exit_code"],
        "duration_seconds": run["duration_seconds"],
        "lines": run["lines"],
        "cleaned_testlock_pids": lock_check["cleaned_testlock_pids"] if lock_check else [],
    }
    if warnings:
        res["warnings"] = warnings
    return res


def act_create_from_media(p: dict[str, Any]) -> dict[str, Any]:
    exe = _resolve_phoenix_exe(p.get("phoenix_path", ""), p.get("phoenix_version", ""), p.get("preferred_app", "phoenix"))
    _assert_unlocked(exe, 30)
    spec_text = p["spec_text"]
    tmp = os.path.join(tempfile.gettempdir(), f"phx_spec_{uuid.uuid4().hex}.spec")
    try:
        Path(tmp).write_text(spec_text, encoding="ascii")
        args = ["--user", p["user"], "--format-spec", tmp, "--project", p["project"], "--composition", p["composition"], "--splice", p["source_media"], "--source-in", str(p["source_in"])]
        if p.get("record_in") is not None and int(p["record_in"]) > 0:
            args.extend(["--record-in", str(p["record_in"])])
        if p.get("length") is not None:
            args.extend(["--length", str(p["length"])])
        run = _invoke_phoenix(exe, args, timeout=int(p.get("timeout", 300)))
        return {"ok": run["exit_code"] == 0, "executable": exe, "exit_code": run["exit_code"], "duration_seconds": run["duration_seconds"], "lines": run["lines"]}
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def act_run_batch(p: dict[str, Any]) -> dict[str, Any]:
    exe = _resolve_phoenix_exe(p.get("phoenix_path", ""), p.get("phoenix_version", ""), p.get("preferred_app", "phoenix"))
    _assert_unlocked(exe, 30)
    _assert_phoenix_cli_features(exe, [p["flag"]])
    tmp = os.path.join(tempfile.gettempdir(), f"phx_batch_{uuid.uuid4().hex}.txt")
    try:
        Path(tmp).write_text(p["content"], encoding="utf-8")
        args = ["--user", p["user"], *p.get("prefix_args", []), p["flag"], tmp]
        run = _invoke_phoenix(exe, args, timeout=int(p.get("timeout", 1800)), ofx_plugin_path=p.get("ofx_plugin_path", ""))
        return {
            "ok": run["exit_code"] == 0,
            "mode": p["mode"],
            "executable": exe,
            "exit_code": run["exit_code"],
            "duration_seconds": run["duration_seconds"],
            "command_count": int(p["command_count"]),
            "lines": run["lines"],
        }
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def act_inspect_project(p: dict[str, Any]) -> dict[str, Any]:
    d = Path(p["project_path"])
    if not d.is_dir():
        raise FileNotFoundError(f"Phoenix project folder not accessible on target: {d}")
    cdb, sdb = d / "Composition.sqldb", d / "Source.sqldb"
    if not cdb.is_file():
        raise FileNotFoundError(f"Missing Composition.sqldb in {d}")
    res: dict[str, Any] = {"ok": True, "project": d.name, "project_path": str(d), "compositions": [], "source_paths": [], "locks": []}
    c = sqlite3.connect(cdb.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)
    try:
        rows = c.execute("SELECT key, value FROM CompositionDB WHERE key LIKE 'contentFolder%Composition'").fetchall()
    finally:
        c.close()
    for k, b in rows:
        t = bytes(b).decode("utf-8", "replace") if isinstance(b, (bytes, bytearray, memoryview)) else str(b)
        nm = re.search(r'\bcompositionName\s+"([^"]+)"\s*;', t)
        if not nm:
            continue
        rm = re.search(r"\bframeRate\s+(\d+)/(\d+)\s*;", t)
        mi = re.search(r"\bmarkIn\s+(-?\d+)\s*;", t)
        mo = re.search(r"\bmarkOut\s+(-?\d+)\s*;", t)
        fps = (int(rm.group(1)) / int(rm.group(2))) if rm and int(rm.group(2)) else None
        if mi and mo and int(mo.group(1)) - int(mi.group(1)) > 0:
            rin = int(mi.group(1))
            exp = int(mo.group(1)) - rin
        else:
            slots = re.split(r"\bTimelineSlot\s+\d+(?:\.\d+)?\s+-?\d+\s*", t)[1:]
            vs = [s for s in slots if re.search(r"\bslotChannel\s+1\s*;", s)] or slots or [t]
            exp, sel = max(((sum(int(x) for x in re.findall(r"\bclipLength\s+(\d+)\s*;", s)), s) for s in vs), key=lambda i: i[0])
            fil = re.search(r"\bfillerLength\s+(\d+)\s*;", sel)
            rin = int(fil.group(1)) if fil else 0
        res["compositions"].append({"db_key": k, "name": nm.group(1), "frame_rate": fps, "expected_frames": exp, "record_in": rin, "record_out": (rin + exp - 1) if exp else None})
    seen: set[str] = set()
    if sdb.is_file():
        sc = sqlite3.connect(sdb.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)
        try:
            srows = sc.execute(r"SELECT value FROM SourceDB WHERE key LIKE 'contentFolder\Source\%.Source'").fetchall()
        finally:
            sc.close()
        for (b,) in srows:
            t = bytes(b).decode("utf-8", "replace") if isinstance(b, (bytes, bytearray, memoryview)) else str(b)
            for m in re.finditer(r'\bfilePath\s+"([^"]+)"\s*;', t):
                v = m.group(1).strip()
                nk = ntpath.normcase(ntpath.normpath(v))
                if v and nk not in seen:
                    seen.add(nk)
                    res["source_paths"].append(v)
    for lf in sorted(d.glob("*.lock")):
        of = Path(str(lf) + ".owner")
        ow = of.read_text("utf-8-sig", "replace").strip() if of.is_file() else None
        res["locks"].append({"name": lf.name, "path": str(lf), "owner": ow})
    res["locked"] = len(res["locks"]) > 0
    res["composition_count"] = len(res["compositions"])
    res["source_path_count"] = len(res["source_paths"])
    if p.get("probe_sources"):
        res["source_reachability"] = [{"path": sp, "exists": os.path.exists(sp)} for sp in res["source_paths"]]
    return res


def act_read_file(p: dict[str, Any]) -> dict[str, Any]:
    path = Path(p["path"])
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    return {"ok": True, "b64": base64.b64encode(path.read_bytes()).decode("ascii")}


def act_write_file(p: dict[str, Any]) -> dict[str, Any]:
    path = Path(p["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(p["b64"]))
    return {"ok": True, "path": str(path)}


def act_ensure_parent_dir(p: dict[str, Any]) -> dict[str, Any]:
    parent = Path(p["path"]).parent
    if str(parent):
        parent.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "parent": str(parent)}


def act_workspace_inspect(p: dict[str, Any]) -> dict[str, Any]:
    base = r"C:\Phoenix" if p.get("app", "phoenix") == "phoenix" else r"C:\Nucoda"
    kind = p["kind"]
    hint = p.get("version_folder") or ""
    pref = p.get("version_preferred") or ""
    if not hint and pref and os.path.isdir(os.path.join(base, pref)):
        hint = pref
    ver_dir = _resolve_ver_root(base, hint)
    if kind == "effect_schema":
        cfg = Path(ver_dir) / "root" / "Presets" / "Users" / "paramLayout.configs"
        if not cfg.is_file():
            raise FileNotFoundError(f"paramLayout.configs not found at {cfg}")
        return {"ok": True, "config_path": str(cfg), "b64": base64.b64encode(cfg.read_bytes()).decode("ascii")}
    if kind == "logs":
        log_dir = Path(ver_dir) / "root" / "logs"
        logs = sorted((f for f in log_dir.glob("*.txt") if f.is_file()), key=lambda f: f.stat().st_mtime, reverse=True)[:10] if log_dir.is_dir() else []
        latest_path = str(logs[0]) if logs else None
        tail_lines = int(p.get("tail_lines", 80))
        latest_tail = logs[0].read_text("utf-8", errors="replace").splitlines()[-tail_lines:] if logs else []
        dump_dir = Path(ver_dir) / "root" / "System" / "minidumps"
        dumps = sorted((f for f in dump_dir.glob("*.dmp") if f.is_file()), key=lambda f: f.stat().st_mtime, reverse=True)[:10] if dump_dir.is_dir() else []
        return {
            "ok": True,
            "version_root": ver_dir,
            "log_dir": str(log_dir),
            "recent_logs": [{"name": f.name, "bytes": f.stat().st_size, "last_write_utc": _iso_utc(f.stat().st_mtime)} for f in logs],
            "latest_log": latest_path,
            "latest_tail": latest_tail,
            "recent_minidumps": [{"name": f.name, "bytes": f.stat().st_size, "last_write_utc": _iso_utc(f.stat().st_mtime)} for f in dumps],
        }
    if kind == "users":
        u_dir = Path(ver_dir) / "root" / "Users"
        users = sorted(d.name for d in u_dir.iterdir() if d.is_dir()) if u_dir.is_dir() else []
        return {"ok": True, "kind": "users", "version_root": ver_dir, "users": users}
    if kind == "notes":
        n_dir = Path(_notes_root_from_prefs(ver_dir, base, str(p.get("user") or "Default")))
        bins = []
        if n_dir.is_dir():
            for ent in sorted(n_dir.iterdir(), key=lambda x: x.name.lower()):
                if ent.is_dir():
                    bins.append({"project": ent.name, "path": str(ent), "notes": sorted(f.name for f in ent.glob("*.note") if f.is_file())})
                else:
                    bins.append({"project": "(root)", "path": str(ent), "notes": [ent.name]})
        return {"ok": True, "kind": "notes", "notes_root": str(n_dir), "bins": bins}
    if kind == "ocio_luts":
        def _files(sub: str, lim: int = 40) -> list[str]:
            dp = Path(ver_dir) / "root" / sub
            return sorted(f.name for f in dp.iterdir() if f.is_file())[:lim] if dp.is_dir() else []
        return {"ok": True, "kind": "ocio_luts", "version_root": ver_dir, "ocio_configs": _files("OCIO", 100), "dolby_luts": _files("DolbyCM-LUTs", 40), "cms_files": _files("cms", 40)}
    if kind == "format_specs":
        spec_dir = Path(ver_dir) / "example_files" / "format_specs"
        specs = {f.name: f.read_text("utf-8", errors="replace") for f in sorted(spec_dir.glob("*.spec"))} if spec_dir.is_dir() else {}
        uof = Path(ver_dir) / "example_files" / "userOutputFormats.prefs"
        return {"ok": True, "kind": "format_specs", "version_root": ver_dir, "specs": specs, "user_output_formats_example": uof.read_text("utf-8", errors="replace") if uof.is_file() else None}
    raise ValueError(f"Unknown workspace kind '{kind}'")


def act_prepare_export_dir(p: dict[str, Any]) -> dict[str, Any]:
    target_dir = Path(p["target_dir"])
    allow_existing = bool(p.get("allow_existing", False))
    staged = bool(p.get("staged", False))
    if staged:
        staging_dir = Path(p["staging_dir"])
        if target_dir.exists() and not allow_existing:
            if any(target_dir.glob("*.dpx")):
                raise RuntimeError(f"Output folder already contains DPX files: {target_dir}. Pass allow_existing=True to replace.")
        staging_dir.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "staging_folder": str(staging_dir)}
    if target_dir.exists() and not allow_existing:
        if any(target_dir.glob("*.dpx")):
            raise RuntimeError(f"Output folder already contains DPX files: {target_dir}. Pass allow_existing=True to overwrite.")
    target_dir.mkdir(parents=True, exist_ok=True)
    return {"ok": True, "folder": str(target_dir)}


def act_scan_bad_dpx(p: dict[str, Any]) -> dict[str, Any]:
    folder = Path(p["staging_folder"])
    first, last, pad = int(p["first"]), int(p["last"]), int(p["padding"])
    bad: list[int] = []
    for f in range(first, last + 1):
        fp = folder / f"{f:0{pad}d}.dpx"
        if not fp.is_file() or fp.stat().st_size < 2068:
            bad.append(f)
            continue
        with fp.open("rb") as fh:
            magic = fh.read(4)
        if magic not in (b"SDPX", b"XPDS"):
            bad.append(f)
    return {"ok": True, "bad_frames": bad}


def act_copy_heal_frame(p: dict[str, Any]) -> dict[str, Any]:
    src = Path(p["scratch"]) / p["fname"]
    dst = Path(p["staging_folder"]) / p["fname"]
    if not src.is_file():
        return {"ok": False, "error": f"Repaired frame missing: {src}"}
    shutil.copy2(src, dst)
    shutil.rmtree(p["scratch"], ignore_errors=True)
    return {"ok": True}


def act_promote_staging(p: dict[str, Any]) -> dict[str, Any]:
    stg = Path(p["staging_folder"])
    dst = Path(p["target_folder"])
    dst.parent.mkdir(parents=True, exist_ok=True)
    bak = None
    if dst.exists():
        bak = Path(f"{dst}.pre-promote-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
        dst.rename(bak)
    try:
        stg.rename(dst)
    except Exception as exc:
        if bak and bak.exists() and not dst.exists():
            bak.rename(dst)
        raise RuntimeError(f"Staging promotion failed (rolled back): {exc}") from exc
    return {"ok": True, "promoted_to": str(dst), "backup_folder": str(bak) if bak else None}


def act_verify_dpx(p: dict[str, Any]) -> dict[str, Any]:
    root = Path(p["folder"])
    if not root.is_dir():
        return {"ok": False, "status": "FAIL", "folder": str(root), "errors": [f"Folder not found: {root}"]}
    coll_rx = re.compile(r"^\(\d+\)\d+\.dpx$", re.I)
    all_dpx = sorted(f for f in root.iterdir() if f.is_file() and f.suffix.lower() == ".dpx")
    collisions = [f.name for f in all_dpx if coll_rx.match(f.name)]
    canon = [f for f in all_dpx if not coll_rx.match(f.name)] if p.get("ignore_collision_prefixed") else all_dpx
    if not canon:
        return {"ok": False, "status": "FAIL", "folder": str(root), "file_count": 0, "collision_files_detected": len(collisions), "errors": [f"No canonical DPX files found in {root}"]}
    pad = int(p.get("expected_padding", 7))
    prefix = str(p.get("name_prefix") or "")
    pat = re.compile(rf"^{re.escape(prefix)}(?P<frame>\d{{{pad},}})\.dpx$", re.I)
    bad_names, pairs, errors = [], [], []
    for f in canon:
        m = pat.match(f.name)
        if not m:
            bad_names.append(f.name)
        else:
            pairs.append((int(m.group("frame")), f))
    if bad_names:
        errors.append(f"{len(bad_names)} filename(s) failed {prefix!r}+numeric {pad}+-digit pattern; first: {bad_names[0]}")
    pairs.sort(key=lambda x: x[0])
    exp_bd = p.get("expected_bit_depth")
    req_log = bool(p.get("require_log", True))
    chk_priv = bool(p.get("check_private_frame", True))
    chk_tc = bool(p.get("check_timecode", True))
    h_errs, frames, ress, bds, magics, fpss = [], [], set(), set(), set(), set()
    total_bytes, first_tc, last_tc, sample_first = 0, None, None, None
    for fnum, f in pairs:
        frames.append(fnum)
        sz = f.stat().st_size
        total_bytes += sz
        if sz < 2068:
            h_errs.append(f"{f.name}: too short ({sz} bytes)")
            continue
        with f.open("rb") as fh:
            hdr = fh.read(2068)
        if len(hdr) != 2068:
            h_errs.append(f"{f.name}: short header read")
            continue
        magic = hdr[0:4].decode("ascii", "replace")
        if magic not in ("SDPX", "XPDS"):
            h_errs.append(f"{f.name}: invalid magic {magic!r}")
            continue
        magics.add(magic)
        e = ">" if magic == "SDPX" else "<"
        (decl_sz,) = struct.unpack(e + "I", hdr[16:20])
        (w,) = struct.unpack(e + "I", hdr[772:776])
        (h,) = struct.unpack(e + "I", hdr[776:780])
        ress.add(f"{w}x{h}")
        xfer, col, bd = hdr[801], hdr[802], hdr[803]
        bds.add(bd)
        (fps,) = struct.unpack(e + "f", hdr[1940:1944])
        fpss.add(round(fps, 4))
        (priv,) = struct.unpack("<I", hdr[2064:2068])
        bcd = lambda b: (((b >> 4) & 0xF) * 10) + (b & 0xF)
        tcb = _tc_bytes(hdr)
        tc = f"{bcd(tcb[0]):02d}:{bcd(tcb[1]):02d}:{bcd(tcb[2]):02d}:{bcd(tcb[3]):02d}"
        if first_tc is None:
            first_tc = tc
            sample_first = {"name": f.name, "path": str(f), "magic": magic, "file_bytes": sz, "declared_size": decl_sz, "width": w, "height": h, "transfer": xfer, "colorimetric": col, "bit_depth": bd, "timecode": tc, "timecode_raw": tcb.hex(), "frame_rate": fps, "private_frame": priv}
        last_tc = tc
        if decl_sz > 0 and sz != decl_sz:
            h_errs.append(f"{f.name}: size {sz} != declared {decl_sz}")
        if exp_bd is not None and bd != int(exp_bd):
            h_errs.append(f"{f.name}: bit_depth {bd} != expected {exp_bd}")
        if req_log and (xfer != 3 or col != 3):
            h_errs.append(f"{f.name}: transfer/colorimetric {xfer}/{col} != 3/3 (Log)")
        if chk_priv and priv != fnum:
            h_errs.append(f"{f.name}: private_frame {priv} != filename frame {fnum}")
        if chk_tc and fps > 0:
            fi = int(round(fps))
            if fi > 0:
                ref = (priv if chk_priv else fnum) % (fi * 86400)
                exp_tc = f"{int((ref // fi // 3600) % 24):02d}:{int((ref // fi // 60) % 60):02d}:{int((ref // fi) % 60):02d}:{int(ref % fi):02d}"
                if tc != exp_tc:
                    h_errs.append(f"{f.name}: timecode {tc} != expected {exp_tc} @ {fps:.3f}fps")
    if h_errs:
        errors.append(f"{len(h_errs)} header check failure(s); first 5: {h_errs[:5]}")
    gaps, dups = [], []
    for i in range(1, len(frames)):
        if frames[i] == frames[i - 1]:
            dups.append(frames[i])
        elif frames[i] != frames[i - 1] + 1:
            gaps.append([frames[i - 1], frames[i]])
    if dups:
        errors.append(f"Duplicate frame numbers detected: {dups[:5]}")
    if gaps:
        errors.append(f"{len(gaps)} sequence gap(s) detected; first 5: {gaps[:5]}")
    exp_cnt, exp_first = p.get("expected_count"), p.get("expected_first_frame")
    if exp_cnt is not None and int(exp_cnt) > 0 and len(frames) != int(exp_cnt):
        errors.append(f"Frame count {len(frames)} != expected {exp_cnt}")
    if exp_first is not None and int(exp_first) >= 0 and frames:
        if frames[0] != int(exp_first):
            errors.append(f"First frame {frames[0]} != expected {exp_first}")
        if exp_cnt is not None and int(exp_cnt) > 0 and frames[-1] != int(exp_first) + int(exp_cnt) - 1:
            errors.append(f"Last frame {frames[-1]} != expected {int(exp_first) + int(exp_cnt) - 1}")
    ok = len(errors) == 0
    return {
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "folder": str(root),
        "file_count": len(frames),
        "collision_files_detected": len(collisions),
        "first_frame": frames[0] if frames else None,
        "last_frame": frames[-1] if frames else None,
        "first_timecode": first_tc,
        "last_timecode": last_tc,
        "resolutions": sorted(ress),
        "bit_depths": sorted(bds),
        "frame_rates": sorted(fpss),
        "magic_values": sorted(magics),
        "total_bytes": total_bytes,
        "errors": errors,
        "sample_first_header": sample_first,
    }


def act_loki_status(p: dict[str, Any]) -> dict[str, Any]:
    root = Path(p["loki_root"])
    procs = _list_procs_by_name({"lokiserver.exe", "lokinode.exe", "webservertest.exe", "loki.exe"})
    cfg_dir = root / "Config"
    sc = (cfg_dir / "serverConfig.json").read_text("utf-8-sig", errors="replace") if (cfg_dir / "serverConfig.json").is_file() else None
    nc = (cfg_dir / "nodeConfig.json").read_text("utf-8-sig", errors="replace") if (cfg_dir / "nodeConfig.json").is_file() else None
    shares = {}
    for sf in (r"C:\ProgramData\phoenix-loki-mcp\LokiShareMappings.json", r"C:\ProgramData\phoenix-loki-mcp\LokiNodeShareMappings.json"):
        sp = Path(sf)
        if sp.is_file():
            try:
                shares[sp.name] = json.loads(sp.read_text("utf-8", errors="replace"))
            except Exception:
                pass
    wd = root / "watchFolders"
    pd = root / "presets"
    return {
        "ok": True,
        "loki_root": str(root),
        "loki_root_exists": root.exists(),
        "processes": [{"name": pr["name"], "pid": pr["pid"], "session_id": pr["session_id"]} for pr in procs],
        "watchfolder_files": len(list(wd.glob("*.json"))) if wd.is_dir() else 0,
        "preset_files": len([f for f in pd.iterdir() if f.is_file()]) if pd.is_dir() else 0,
        "server_config_raw": sc,
        "node_config_raw": nc,
        "share_mappings": shares,
    }


def act_loki_presets_disk(p: dict[str, Any]) -> dict[str, Any]:
    pd = Path(p["loki_root"]) / "presets"
    if not pd.is_dir():
        return {"ok": True, "source": "disk", "directory": str(pd), "exists": False, "count": 0, "presets": []}
    items = [
        {"name": f.stem, "file_name": f.name, "path": str(f), "bytes": f.stat().st_size, "last_write_utc": _iso_utc(f.stat().st_mtime)}
        for f in sorted(pd.iterdir(), key=lambda x: x.name.lower()) if f.is_file()
    ]
    return {"ok": True, "source": "disk", "directory": str(pd), "exists": True, "count": len(items), "presets": items}


def act_loki_watchfolders_list(p: dict[str, Any]) -> dict[str, Any]:
    wd = Path(p["loki_root"]) / "watchFolders"
    if not wd.is_dir():
        return {"ok": True, "directory": str(wd), "exists": False, "count": 0, "watchfolders": []}
    items = []
    for f in sorted(wd.glob("*.json"), key=lambda x: x.name.lower()):
        raw = f.read_bytes()
        h = hashlib.sha256(raw).hexdigest().upper()
        try:
            parsed = json.loads(raw.decode("utf-8-sig", errors="replace"))
        except Exception:
            parsed = None
        items.append({
            "file_name": f.name,
            "path": str(f),
            "sha256": h,
            "last_write_utc": _iso_utc(f.stat().st_mtime),
            "enabled": bool(parsed["enabled"]) if isinstance(parsed, dict) and "enabled" in parsed else None,
            "config": parsed,
        })
    return {"ok": True, "directory": str(wd), "exists": True, "count": len(items), "watchfolders": items}


def act_loki_watchfolder_toggle(p: dict[str, Any]) -> dict[str, Any]:
    wd = Path(p["loki_root"]) / "watchFolders"
    fp = wd / p["fname"]
    if not fp.is_file():
        raise FileNotFoundError(f"Watchfolder not found: {fp}")
    raw = fp.read_bytes()
    before_hash = hashlib.sha256(raw).hexdigest().upper()
    obj = json.loads(raw.decode("utf-8-sig", errors="replace"))
    before_enabled = bool(obj.get("enabled", False))
    target_enabled = bool(p["enabled"])
    if p.get("dry_run"):
        return {"ok": True, "dry_run": True, "path": str(fp), "before_enabled": before_enabled, "target_enabled": target_enabled, "before_sha256": before_hash}
    bdir = wd / ".backups"
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bpath = bdir / f"{fp.name}.pre-toggle-{stamp}.json"
    shutil.copy2(fp, bpath)
    obj["enabled"] = target_enabled
    fp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    after_hash = hashlib.sha256(fp.read_bytes()).hexdigest().upper()
    return {
        "ok": True,
        "dry_run": False,
        "path": str(fp),
        "backup_path": str(bpath),
        "before_enabled": before_enabled,
        "after_enabled": target_enabled,
        "before_sha256": before_hash,
        "after_sha256": after_hash,
        "note": "Loki may require a queue-empty service restart to reload modified watchfolder definitions.",
    }


def act_scan_frames(p: dict[str, Any]) -> dict[str, Any]:
    """List a frame folder compactly: [name, bytes, header] rows plus free disk space.

    header (DPX only, when read_headers): [magic_ok, declared_size, width, height,
    bit_depth, transfer, colorimetric, private_frame, timecode].
    """
    root = Path(p["folder"])
    ext = "." + str(p.get("ext") or "dpx").lower().lstrip(".")
    read_headers = bool(p.get("read_headers", True)) and ext == ".dpx"
    out: dict[str, Any] = {"ok": True, "folder": str(root), "exists": root.is_dir(), "rows": []}
    probe = root if root.is_dir() else root.parent
    try:
        du = shutil.disk_usage(str(probe))
        out["disk_free_bytes"], out["disk_total_bytes"] = du.free, du.total
    except OSError:
        out["disk_free_bytes"] = None
    if not root.is_dir():
        return out
    rows = []
    with os.scandir(root) as it:
        for e in it:
            if not e.is_file() or not e.name.lower().endswith(ext):
                continue
            size = e.stat().st_size
            hdr = None
            if read_headers and size >= 2068:
                try:
                    with open(e.path, "rb") as fh:
                        b = fh.read(2068)
                    be = b[:4] == b"SDPX"
                    if be or b[:4] == b"XPDS":
                        e_ = ">" if be else "<"
                        tc = "".join("%02d" % (((x >> 4) & 15) * 10 + (x & 15)) for x in _tc_bytes(b))
                        hdr = [True, struct.unpack_from(e_ + "I", b, 16)[0], struct.unpack_from(e_ + "I", b, 772)[0],
                               struct.unpack_from(e_ + "I", b, 776)[0], b[803], b[801], b[802],
                               struct.unpack_from("<I", b, 2064)[0], ":".join(tc[i:i + 2] for i in range(0, 8, 2))]
                    else:
                        hdr = [False]
                except OSError:
                    hdr = [False]
            rows.append([e.name, size, hdr])
    rows.sort(key=lambda r: r[0])
    out["rows"] = rows
    return out


def act_promote_frames(p: dict[str, Any]) -> dict[str, Any]:
    """Move checked recovery frames into an output folder. Files they replace, and any
    listed duplicates, are moved into backup_dir first; nothing is deleted."""
    out_dir, rec_dir, bak_dir = Path(p["output_folder"]), Path(p["recovery_folder"]), Path(p["backup_dir"])
    names, extra = list(p.get("names") or []), list(p.get("move_aside") or [])
    for n in names + extra:
        if "/" in n or "\\" in n or n in ("", ".", ".."):
            raise ValueError(f"bad file name: {n!r}")
    missing = [n for n in names if not (rec_dir / n).is_file()]
    if missing:
        raise FileNotFoundError(f"recovery frames missing: {missing[:5]}")
    if p.get("dry_run", True):
        return {"ok": True, "dry_run": True, "would_replace": [n for n in names if (out_dir / n).exists()],
                "would_add": [n for n in names if not (out_dir / n).exists()],
                "would_move_aside": [n for n in extra if (out_dir / n).exists()]}
    bak_dir.mkdir(parents=True, exist_ok=True)
    moved_aside, promoted = [], []
    for n in extra:
        if (out_dir / n).exists():
            shutil.move(str(out_dir / n), str(bak_dir / n))
            moved_aside.append(n)
    for n in names:
        if (out_dir / n).exists():
            shutil.move(str(out_dir / n), str(bak_dir / n))
            moved_aside.append(n)
        shutil.move(str(rec_dir / n), str(out_dir / n))
        promoted.append(n)
    return {"ok": True, "dry_run": False, "promoted": promoted, "moved_aside": moved_aside, "backup_dir": str(bak_dir)}


def _cineon_lut() -> list[int]:
    """Cineon printing-density code values (10-bit) to an approximate display picture (8-bit)."""
    black = 10 ** ((95 - 685) * 0.002 / 0.6)
    lut = []
    for cv in range(1024):
        lin = (10 ** ((cv - 685) * 0.002 / 0.6) - black) / (1 - black)
        lin = min(max(lin, 0.0), 1.0)
        lut.append(int(round(255 * lin ** (1 / 2.2))))
    return lut


def _sample_dpx(path: str, out_w: int, out_h: int, roi: list[float] | None, view: str) -> dict[str, Any]:
    with open(path, "rb") as fh:
        head = fh.read(2048)
        if head[:4] not in (b"SDPX", b"XPDS"):
            raise ValueError(f"not a DPX file: {path}")
        e = ">" if head[:4] == b"SDPX" else "<"
        offset = struct.unpack_from(e + "I", head, 4)[0]
        width, height = struct.unpack_from(e + "I", head, 772)[0], struct.unpack_from(e + "I", head, 776)[0]
        desc, transfer, bits = head[800], head[801], head[803]
        packing = struct.unpack_from(e + "H", head, 804)[0]
        data_off = struct.unpack_from(e + "I", head, 808)[0] or offset
        comps = {50: 3, 51: 4, 52: 4, 6: 1}.get(desc)
        if comps is None:
            raise ValueError(f"DPX descriptor {desc} is not supported for viewing")
        if bits == 10 and packing in (1, 2) and comps == 3:
            row_bytes = width * 4
        elif bits in (12, 16):
            row_bytes = (width * comps * 2 + 3) // 4 * 4
        elif bits == 8:
            row_bytes = (width * comps + 3) // 4 * 4
        elif bits == 10 and comps == 1 and packing in (1, 2):
            row_bytes = (width + 2) // 3 * 4
        else:
            raise ValueError(f"DPX {bits}-bit packing {packing} with {comps} components is not supported for viewing")
        x0, y0, rw, rh = 0.0, 0.0, 1.0, 1.0
        if roi:
            x0, y0, rw, rh = [float(v) for v in roi]
        px0, py0 = int(x0 * width), int(y0 * height)
        pw, ph = max(1, int(rw * width)), max(1, int(rh * height))
        scale = min(out_w / pw, out_h / ph, 1.0)
        ow, oh = max(1, int(pw * scale)), max(1, int(ph * scale))
        use_log = view == "log" or (view == "auto" and transfer == 3)
        lut = _cineon_lut() if use_log else [cv >> 2 for cv in range(1024)]
        xs = [min(width - 1, px0 + int((i + 0.5) * pw / ow)) for i in range(ow)]
        out = bytearray()
        for j in range(oh):
            y = min(height - 1, py0 + int((j + 0.5) * ph / oh))
            fh.seek(data_off + y * row_bytes)
            row = fh.read(row_bytes)
            for x in xs:
                if bits == 10 and comps == 3:
                    w = struct.unpack_from(e + "I", row, x * 4)[0]
                    if packing == 1:
                        r, g, b = (w >> 22) & 1023, (w >> 12) & 1023, (w >> 2) & 1023
                    else:
                        r, g, b = (w >> 20) & 1023, (w >> 10) & 1023, w & 1023
                elif bits == 10:
                    w = struct.unpack_from(e + "I", row, (x // 3) * 4)[0]
                    shift = (22 - 10 * (x % 3)) if packing == 1 else (20 - 10 * (x % 3))
                    r = g = b = (w >> shift) & 1023
                elif bits in (12, 16):
                    vals = struct.unpack_from(e + "%dH" % min(comps, 3), row, x * comps * 2)
                    shift = 2 if (bits == 12 and packing == 2) else 6
                    vals = [(v >> shift) & 1023 for v in vals]
                    r, g, b = (vals[0], vals[0], vals[0]) if comps == 1 else vals[:3]
                else:
                    vals = row[x * comps: x * comps + min(comps, 3)]
                    vals = [v << 2 for v in vals]
                    r, g, b = (vals[0], vals[0], vals[0]) if comps == 1 else vals[:3]
                if desc == 52:
                    r, b = b, r
                out += bytes((lut[r], lut[g], lut[b]))
    tc = "".join("%02d" % (((x >> 4) & 15) * 10 + (x & 15)) for x in _tc_bytes(head))
    return {"path": path, "width": width, "height": height, "bit_depth": bits, "transfer": transfer,
            "view": "log" if use_log else "raw", "w": ow, "h": oh,
            "timecode": ":".join(tc[i:i + 2] for i in range(0, 8, 2)),
            "rgb_z": base64.b64encode(zlib.compress(bytes(out), 6)).decode("ascii")}


def act_sample_frames(p: dict[str, Any]) -> dict[str, Any]:
    """Downscaled 8-bit RGB pictures of DPX frames, for showing to an agent."""
    frames, errors = [], []
    for path in p.get("files") or []:
        try:
            frames.append(_sample_dpx(str(path), int(p.get("max_w", 1024)), int(p.get("max_h", 1024)),
                                      p.get("roi"), str(p.get("view", "auto"))))
        except Exception as exc:
            errors.append({"path": str(path), "error": str(exc)})
    return {"ok": bool(frames), "frames": frames, "errors": errors}


def act_delete_mcp_note(p: dict[str, Any]) -> dict[str, Any]:
    """Delete one .note file, only inside a Notes\\MCP folder."""
    path = Path(p["path"])
    if path.suffix.lower() != ".note" or path.parent.name.upper() != "MCP" or path.parent.parent.name.lower() != "notes":
        raise ValueError("only .note files inside a Notes\\MCP folder can be deleted")
    if not path.is_file():
        raise FileNotFoundError(str(path))
    path.unlink()
    return {"ok": True, "deleted": str(path)}


def _phoenix_process_names() -> list[str]:
    return [x["name"] for x in _list_procs_by_name({"phoenix_finish.exe", "nucoda.exe", "phoenixbackgroundtaskhost.exe"})]


def act_paint(p: dict[str, Any]) -> dict[str, Any]:
    action = p.get("action")
    if action == "read":
        return paint_read(p)
    if action == "write":
        return paint_write(p, _phoenix_process_names())
    if action == "restore":
        return paint_restore(p, _phoenix_process_names())
    raise ValueError("paint action must be read, write or restore")


ACTIONS = {
    "paint": act_paint,
    "test_reachable": act_test_reachable,
    "discover": act_discover,
    "run_cli": act_run_cli,
    "create_from_media": act_create_from_media,
    "run_batch": act_run_batch,
    "inspect_project": act_inspect_project,
    "read_file": act_read_file,
    "write_file": act_write_file,
    "ensure_parent_dir": act_ensure_parent_dir,
    "workspace_inspect": act_workspace_inspect,
    "prepare_export_dir": act_prepare_export_dir,
    "scan_bad_dpx": act_scan_bad_dpx,
    "copy_heal_frame": act_copy_heal_frame,
    "promote_staging": act_promote_staging,
    "verify_dpx": act_verify_dpx,
    "loki_status": act_loki_status,
    "loki_presets_disk": act_loki_presets_disk,
    "loki_watchfolders_list": act_loki_watchfolders_list,
    "loki_watchfolder_toggle": act_loki_watchfolder_toggle,
    "scan_frames": act_scan_frames,
    "promote_frames": act_promote_frames,
    "sample_frames": act_sample_frames,
    "delete_mcp_note": act_delete_mcp_note,
}


def dispatch_win_py(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    fn = ACTIONS.get(action)
    if fn is None:
        return {"ok": False, "error": f"Unknown win_py action: {action}"}
    try:
        return fn(payload)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

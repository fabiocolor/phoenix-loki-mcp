"""Register phoenix-loki-mcp with AI clients, like Resolve's File > Setup AI Assistants."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SERVER_KEY = "phoenix-loki"


def server_command() -> tuple[str, list[str], dict[str, str]]:
    exe = shutil.which("phoenix-loki-mcp")
    if exe:
        return exe, [], {}
    src = str(Path(__file__).resolve().parent.parent)
    return sys.executable, ["-m", "phoenix_loki_mcp"], {"PYTHONPATH": src}


def _home() -> Path:
    return Path(os.environ.get("HOME") or os.environ.get("USERPROFILE") or Path.home())


def _desktop_config() -> Path:
    if sys.platform == "darwin":
        return _home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", _home())) / "Claude" / "claude_desktop_config.json"
    return _home() / ".config" / "Claude" / "claude_desktop_config.json"


def _backup(path: Path) -> str | None:
    if not path.is_file():
        return None
    bak = path.with_name(path.name + time.strftime(".bak-%Y%m%d-%H%M%S"))
    shutil.copy2(path, bak)
    return str(bak)


def _json_client(path: Path, cmd: str, args: list[str], env: dict[str, str], dry_run: bool) -> dict[str, Any]:
    data = json.loads(path.read_text("utf-8")) if path.is_file() else {}
    entry: dict[str, Any] = {"command": cmd, "args": args}
    if env:
        entry["env"] = env
    servers = data.setdefault("mcpServers", {})
    if servers.get(SERVER_KEY) == entry:
        return {"ok": True, "config": str(path), "changed": False}
    if dry_run:
        return {"ok": True, "config": str(path), "would_set": entry}
    servers[SERVER_KEY] = entry
    backup = _backup(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
    return {"ok": True, "config": str(path), "changed": True, "backup": backup}


def _codex(cmd: str, args: list[str], env: dict[str, str], dry_run: bool) -> dict[str, Any]:
    path = _home() / ".codex" / "config.toml"
    text = path.read_text("utf-8") if path.is_file() else ""
    header = "[mcp_servers.phoenix_loki]"
    if header in text:
        return {"ok": True, "config": str(path), "changed": False, "note": "already configured; edit it by hand to change"}
    block = f"\n{header}\ncommand = {json.dumps(cmd)}\nargs = {json.dumps(args)}\n"
    if env:
        block += "env = { " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in env.items()) + " }\n"
    if dry_run:
        return {"ok": True, "config": str(path), "would_append": block}
    backup = _backup(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + block, "utf-8")
    return {"ok": True, "config": str(path), "changed": True, "backup": backup}


def _claude_code(cmd: str, args: list[str], env: dict[str, str], dry_run: bool) -> dict[str, Any]:
    claude = shutil.which("claude")
    if not claude:
        return {"ok": False, "error": "claude command not found"}
    listed = subprocess.run([claude, "mcp", "get", SERVER_KEY], capture_output=True, text=True, timeout=60)
    if listed.returncode == 0:
        return {"ok": True, "changed": False, "note": "already configured (claude mcp get phoenix-loki)"}
    call = [claude, "mcp", "add", "--scope", "user"]
    for k, v in env.items():
        call += ["-e", f"{k}={v}"]
    call += [SERVER_KEY, "--", cmd, *args]
    if dry_run:
        return {"ok": True, "would_run": call}
    res = subprocess.run(call, capture_output=True, text=True, timeout=60)
    return {"ok": res.returncode == 0, "changed": res.returncode == 0, "output": (res.stdout + res.stderr).strip()[-500:]}


def setup(clients: list[str], *, dry_run: bool = False) -> dict[str, Any]:
    cmd, args, env = server_command()
    found = {
        "claude-code": bool(shutil.which("claude")),
        "claude-desktop": _desktop_config().parent.is_dir(),
        "codex": (_home() / ".codex").is_dir() or bool(shutil.which("codex")),
        "cursor": (_home() / ".cursor").is_dir(),
    }
    wanted = [c for c in found if found[c]] if "all" in clients else clients
    results: dict[str, Any] = {}
    for c in wanted:
        try:
            if c == "claude-code":
                results[c] = _claude_code(cmd, args, env, dry_run)
            elif c == "claude-desktop":
                results[c] = _json_client(_desktop_config(), cmd, args, env, dry_run)
            elif c == "codex":
                results[c] = _codex(cmd, args, env, dry_run)
            elif c == "cursor":
                results[c] = _json_client(_home() / ".cursor" / "mcp.json", cmd, args, env, dry_run)
        except Exception as exc:
            results[c] = {"ok": False, "error": str(exc)}
    return {"ok": all(r.get("ok") for r in results.values()) if results else False, "dry_run": dry_run,
            "server": {"command": cmd, "args": args, "env": env}, "clients_found": found, "results": results,
            "next": "Restart the AI client, then ask it to call get_status."}

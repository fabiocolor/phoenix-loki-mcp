"""Reference material for agents: API reference, recipes and what's new.

Like Blackmagic's Resolve MCP, the agent learns the real interface from the server
instead of relying on training data: the Phoenix command-line reference is read
from the installed Phoenix itself, the Loki command reference records what was
tested live, and the script library reference is generated from its code.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

DOCS_DIR = Path(__file__).resolve().parent / "docs"
CACHE_DIR = Path.home() / ".cache" / "phoenix-loki-mcp"

APIS = {
    "library": "Python library available in run_script: `phoenix` and `loki` objects (start here)",
    "phoenix_cli": "Phoenix Finish / Nucoda command line, read from the installed Phoenix (--help and --help-import)",
    "loki_commands": "Loki WebSocket commands with their data, status and quirks",
}

DOCUMENTS = {
    "SKILLS.md": "Step-by-step recipes for common restoration workflows",
    "SAFETY.md": "What the server refuses and why, known limits, and how to work around them",
    "LOKI_API.md": "Loki WebSocket command reference (same as get_api api=loki_commands)",
}

PHOENIX_NOTES = """
# Notes from phoenix-loki-mcp
# - Use phoenix.cli([...]) for one command or phoenix.batch([...]) for several in one startup.
# - Every command first checks the GUI lock (--testlock); commands refuse to run while the GUI holds it.
# - Blocked: --capture-list on FW2026.1 (crashes). Avoid --interactive-mode headless (crashes).
# - Phoenix Finish 2026.4+: use phoenix.batch(..., mode="export", project=...) for --export-batch
#   and phoenix.auto_fix(...) for --auto-fix. The selected executable must advertise the option.
# - Auto-fix measures by default. apply=True writes clip effects; source=True measures before effects.
# - The library adds --user for you; quote PATH arguments that contain spaces only inside batch lines.
"""


def _sections(text: str, level: str = "## ") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    title, buf = "", []
    for line in text.splitlines():
        if line.startswith(level):
            if title or buf:
                out.append((title, "\n".join(buf).strip()))
            title, buf = line[len(level):].strip(), [line]
        else:
            buf.append(line)
    if title or buf:
        out.append((title, "\n".join(buf).strip()))
    return out


def get_docs(document: str = "SKILLS.md", section: str | None = None) -> dict[str, Any]:
    if document not in DOCUMENTS:
        raise ValueError(f"document must be one of {sorted(DOCUMENTS)}")
    text = (DOCS_DIR / document).read_text("utf-8")
    secs = [s for s in _sections(text) if s[0]]
    if section is None and document == "SKILLS.md":
        intro = _sections(text)[0][1] if _sections(text) and not _sections(text)[0][0] else ""
        return {"ok": True, "document": document, "intro": intro,
                "sections": [t for t, _ in secs],
                "hint": "Call get_docs again with `section` set to one of these titles, or section=\"\" for everything."}
    if section:
        needle = section.lower().strip()
        hits = [body for t, body in secs if t.lower() == needle] or [body for t, body in secs if needle in t.lower()]
        if not hits:
            raise ValueError(f"no section matching {section!r}; sections: {[t for t, _ in secs]}")
        return {"ok": True, "document": document, "section": section, "text": "\n\n".join(hits)}
    return {"ok": True, "document": document, "text": text}


def whats_new(since: str | None = None, product: str | None = None) -> dict[str, Any]:
    data = json.loads((DOCS_DIR / "whats_new.json").read_text("utf-8"))
    entries = data["entries"]
    if product:
        entries = [e for e in entries if e["product"].lower() == product.lower()]
    if since:
        s = since.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", s):
            entries = [e for e in entries if not e.get("date") or e["date"] > s[:10]]
        else:
            def key(v: str) -> tuple[int, ...]:
                return tuple(int(x) for x in re.findall(r"\d+", v))
            entries = [e for e in entries if e["product"] == "phoenix-loki-mcp" or key(e["version"]) > key(s)]
    return {"ok": True, "note": data.get("note"), "entries": entries}


def phoenix_cli_help(dispatcher: Any, target: str | None, *, topic: str = "main", refresh: bool = False) -> dict[str, Any]:
    """Help text of the installed Phoenix, cached per machine and topic for a day."""
    flag = {"main": "--help", "import": "--help-import"}.get(topic)
    if flag is None:
        raise ValueError("topic must be 'main' or 'import'")
    spec = dispatcher.registry.resolve(target)
    cache = CACHE_DIR / f"phoenix-help-{re.sub(r'[^A-Za-z0-9_.-]', '_', spec.name)}-{topic}.json"
    if cache.is_file() and not refresh and time.time() - cache.stat().st_mtime < 86400:
        from .phoenix import _GPU_DIAGNOSTIC, _strip_ansi
        cached = json.loads(cache.read_text("utf-8"))
        cached["text"] = "\n".join(
            line for line in cached["text"].splitlines() if not _GPU_DIAGNOSTIC.match(_strip_ansi(line))
        )
        return cached
    raw = dispatcher.phoenix_cli(target, [flag], timeout=90, require_unlocked=False, include_user_flag=False)
    lines = [ln.rstrip() for ln in raw.get("lines", [])]
    # Drop the start-up banner lines that repeat before the usage text.
    start = next((i for i, ln in enumerate(lines) if ln.startswith("Usage:") or ln.startswith("Options")), 0)
    version = next((ln.strip() for ln in lines if re.match(r"^(Phoenix|Nucoda)\b.*\d{4}\.\d", ln)), "")
    out = {"ok": bool(lines), "target": spec.name, "topic": topic, "version": version,
           "executable": raw.get("executable"), "text": "\n".join(lines[start:]) or "\n".join(lines)}
    if out["ok"]:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(out), "utf-8")
    return out


def get_api(dispatcher: Any, api: str = "library", types: list[str] | None = None, target: str | None = None) -> dict[str, Any]:
    if api == "library":
        from .library import api_stub
        text = api_stub()
        if types:
            blocks = _library_blocks(text)
            wanted = {t.lower() for t in types}
            text = "\n".join(b for name, b in blocks if name.lower() in wanted
                             or name.split(".")[-1].lower() in wanted or name.split(".")[0].lower() in wanted)
        return {"ok": True, "api": api, "text": text}
    if api == "phoenix_cli":
        main = phoenix_cli_help(dispatcher, target, topic="main")
        text = main["text"] + "\n" + PHOENIX_NOTES
        if types and any(t.lower() in ("import", "import_edl", "--import-edl") for t in types):
            text += "\n\n" + phoenix_cli_help(dispatcher, target, topic="import")["text"]
        return {"ok": True, "api": api, "version": main.get("version"), "target": main.get("target"), "text": text}
    if api == "loki_commands":
        text = (DOCS_DIR / "LOKI_API.md").read_text("utf-8")
        if types:
            wanted = {t.lower() for t in types}
            text = "\n\n".join(body for title, body in _sections(text, "### ")
                               if any(w in [x.strip().lower() for x in title.split(",")] for w in wanted))
        return {"ok": True, "api": api, "text": text}
    raise ValueError(f"api must be one of {sorted(APIS)}")


def _library_blocks(text: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    cls = ""
    cur_name, cur = "", []
    for line in text.splitlines():
        m_cls = re.match(r"^class (\w+)", line)
        m_def = re.match(r"^\s*def (\w+)", line)
        if m_cls or m_def:
            if cur_name:
                blocks.append((cur_name, "\n".join(cur)))
            if m_cls:
                cls = m_cls.group(1)
                cur_name, cur = cls, [line]
            else:
                cur_name = f"{cls}.{m_def.group(1)}" if line.startswith(" ") else m_def.group(1)
                cur = [line]
        elif cur_name:
            cur.append(line)
    if cur_name:
        blocks.append((cur_name, "\n".join(cur)))
    return blocks


def search_api(dispatcher: Any, pattern: str, api: str | None = None, target: str | None = None) -> dict[str, Any]:
    try:
        rx = re.compile(pattern, re.I)
    except re.error as exc:
        raise ValueError(f"bad regular expression: {exc}") from None
    apis = [api] if api else ["library", "loki_commands", "phoenix_cli"]
    out: dict[str, Any] = {"ok": True, "pattern": pattern, "matches": {}}
    for name in apis:
        try:
            text = get_api(dispatcher, name, target=target)["text"]
        except Exception as exc:  # e.g. no Phoenix reachable for phoenix_cli
            out["matches"][name] = {"error": str(exc)}
            continue
        if name == "library":
            hits = [b for n, b in _library_blocks(text) if rx.search(b)]
            hits = [h for h in hits if not h.startswith("class ")] or hits
        elif name == "loki_commands":
            hits = [b for t, b in _sections(text, "### ") if rx.search(b)]
        else:
            hits, block = [], []
            for line in text.splitlines():
                if re.match(r"^\s{2,6}-", line) or re.match(r"^\S", line):
                    if block and rx.search("\n".join(block)):
                        hits.append("\n".join(block))
                    block = [line]
                else:
                    block.append(line)
            if block and rx.search("\n".join(block)):
                hits.append("\n".join(block))
        out["matches"][name] = hits[:40]
    return out

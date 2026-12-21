#!/usr/bin/env python3
"""Install or verify the phoenix-loki-mcp skill across detected local agent profiles."""

from __future__ import annotations

import argparse
import hashlib
import shutil
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCE_SKILL = REPO_ROOT / "skills" / "phoenix-loki-mcp" / "SKILL.md"

CANDIDATE_SKILL_ROOTS = [
    Path.home() / ".agents" / "skills",
    Path.home() / ".claude" / "skills",
    Path.home() / ".codex" / "skills",
    Path.home() / ".gemini" / "skills",
    Path.home() / ".gemini" / "config" / "skills",
    Path.home() / ".cursor" / "skills",
    Path.home() / ".opencode" / "skills",
    Path.home() / ".config" / "opencode" / "skills",
    Path.home() / ".grok" / "skills",
]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or check phoenix-loki-mcp SKILL.md across agent profiles.")
    parser.add_argument("--check", action="store_true", help="Only verify installed copies without modifying.")
    parser.add_argument("--root", action="append", default=[], type=Path,
                        help="Extra skills folder to install into (repeatable), e.g. ~/.my-agent/skills.")
    args = parser.parse_args()

    src_hash = sha256(SOURCE_SKILL)
    mismatches = 0
    for root in CANDIDATE_SKILL_ROOTS + [r.expanduser() for r in args.root]:
        if not root.parent.exists():
            continue
        dst = root / "phoenix-loki-mcp" / "SKILL.md"
        if args.check:
            status = "MATCH" if (dst.is_file() and sha256(dst) == src_hash) else ("MISSING" if not dst.exists() else "DRIFT")
            if status != "MATCH":
                mismatches += 1
            print(f"{status:7s}  {dst}")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE_SKILL, dst)
            print(f"INSTALLED {dst}")
    return 1 if (args.check and mismatches) else 0


if __name__ == "__main__":
    raise SystemExit(main())

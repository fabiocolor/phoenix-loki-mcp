#!/usr/bin/env python3
"""Build a self-contained copy of the agent skill with the server inside it.

The result is one folder, `phoenix-loki-mcp/`, holding SKILL.md and `server/` (the package plus two
launchers). Copy it into an agent's skills folder and point the MCP client at
`python <skills folder>/phoenix-loki-mcp/server/run_mcp.py`: nothing else to install, and replacing
the folder updates both the skill and the server.

Usage: python3 scripts/build_skill_bundle.py DEST [--manifest FILE]

--manifest FILE records the content hash of the built folder under "phoenix-loki-mcp" in a JSON file of
{skill name: hash}, for setups that distribute skills by comparing folders against such a manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = '''"""Run the phoenix-loki-mcp {what} from this folder, without installing anything."""
import os
import sys
from pathlib import Path

# The folder is replaced as a whole on update and compared by content, so leave no .pyc files in it.
sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from phoenix_loki_mcp.{module} import main  # noqa: E402

raise SystemExit(main())
'''


def tree_hash(root: Path) -> str:
    """SHA-256 over every file's relative path and bytes, in path order."""
    digest = hashlib.sha256()
    files = (x for x in root.rglob("*") if x.is_file() and not x.name.startswith("._"))
    for path in sorted(files, key=lambda x: x.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("dest", type=Path, help="Folder to write phoenix-loki-mcp/ into.")
    parser.add_argument("--manifest", type=Path, help="JSON file of {skill name: hash} to update.")
    args = parser.parse_args()
    out = args.dest.expanduser() / "phoenix-loki-mcp"
    if out.exists():
        shutil.rmtree(out)
    server = out / "server"
    shutil.copytree(ROOT / "src" / "phoenix_loki_mcp", server / "phoenix_loki_mcp",
                    ignore=shutil.ignore_patterns("__pycache__", "*.py[cod]"))
    shutil.copy2(ROOT / "skills" / "phoenix-loki-mcp" / "SKILL.md", out / "SKILL.md")
    shutil.copy2(ROOT / "LICENSE", out / "LICENSE")
    (server / "run_mcp.py").write_text(LAUNCHER.format(what="MCP server", module="mcp_server"), encoding="utf-8")
    (server / "run_cli.py").write_text(LAUNCHER.format(what="command line", module="cli"), encoding="utf-8")
    print(out)
    if args.manifest:
        manifest_path = args.manifest.expanduser()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest[out.name] = tree_hash(out)
        ordered = {name: manifest[name] for name in sorted(manifest)}
        manifest_path.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")
        print(f"{manifest_path}: {out.name} {manifest[out.name][:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

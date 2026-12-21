#!/usr/bin/env python3
"""Build dist/phoenix-loki-mcp.mcpb, a one-click Claude Desktop extension (MCP Bundle).

The bundle holds the server code and a manifest listing its tools; Claude Desktop runs it with the
system's Python 3.11+. Usage: python3 scripts/build_mcpb.py
"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from phoenix_loki_mcp import __version__  # noqa: E402
from phoenix_loki_mcp.tools import TOOLS  # noqa: E402


def main() -> int:
    manifest = {
        "manifest_version": "0.3",
        "name": "phoenix-loki-mcp",
        "display_name": "Filmworkz Phoenix & Loki",
        "version": __version__,
        "description": "Let Claude drive Filmworkz Phoenix Finish / Nucoda and Loki: presets, watchfolders, DVO batches, frame audits, exports.",
        "long_description": (
            "Controls Phoenix and Nucoda headless through their command line and Loki through its WebSocket API. "
            "Claude reads the API reference and workflow recipes from the server, runs scripts against a "
            "`phoenix` and `loki` library, and looks at DPX frames. Configure machines with "
            "`phoenix-loki-cli call targets_manage` (see README). Independent project, not affiliated with Filmworkz."
        ),
        "author": {"name": "Fabiocolor"},
        "license": "MIT",
        "server": {
            "type": "python",
            "entry_point": "server/run.py",
            "mcp_config": {"command": "python3", "args": ["${__dirname}/server/run.py"]},
        },
        "tools": [{"name": t["name"], "description": t["description"]} for t in TOOLS],
        "compatibility": {"platforms": ["darwin", "win32", "linux"], "runtimes": {"python": ">=3.11"}},
    }
    out = ROOT / "dist" / "phoenix-loki-mcp.mcpb"
    out.parent.mkdir(exist_ok=True)
    runner = (
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent / 'lib'))\n"
        "from phoenix_loki_mcp.mcp_server import main\nraise SystemExit(main())\n"
    )
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        z.writestr("server/run.py", runner)
        pkg = ROOT / "src" / "phoenix_loki_mcp"
        for f in sorted(pkg.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                z.write(f, "server/lib/phoenix_loki_mcp/" + f.relative_to(pkg).as_posix())
        z.write(ROOT / "README.md", "README.md")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

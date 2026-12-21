"""CLI companion (`phoenix-loki-cli`) invoking the exact same MCP tool handlers."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import TargetRegistry
from .tools import OPS, TOOL_NAMES, TOOLS, ToolDispatcher, call_tool


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="phoenix-loki-cli",
        description="CLI companion for phoenix-loki-mcp (calls any MCP tool directly with JSON args).",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to targets.json")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)
    lt = sub.add_parser("list-tools", help="Print the MCP tools (and with --ops the internal operations)")
    lt.add_argument("--ops", action="store_true")

    call_p = sub.add_parser("call", help="Invoke a single MCP tool by name")
    call_p.add_argument("tool_name", help="Exact MCP tool name (e.g. phoenix_discover, loki_status)")
    call_p.add_argument("--args", default="{}", help="JSON object of tool arguments")
    call_p.add_argument("--target", default=None, help="Shorthand override for args['target']")
    call_p.add_argument("--image-out", default=None, help="Write an image result (get_image/get_thumbnails) to this PNG file")

    setup_p = sub.add_parser("setup", help="Register this MCP server with AI clients (like Resolve's Setup AI Assistants)")
    setup_p.add_argument("--client", action="append", choices=["claude-code", "claude-desktop", "codex", "cursor", "all"],
                         help="Client to configure (repeatable; default: every client found)")
    setup_p.add_argument("--dry-run", action="store_true", help="Show what would change")

    doc_p = sub.add_parser("doctor", help="Run phoenix_loki_doctor against a target")
    doc_p.add_argument("target", nargs="?", default=None, help="Target name, SSH alias, or 'local'")
    doc_p.add_argument("--no-phoenix", action="store_true")
    doc_p.add_argument("--no-loki", action="store_true")

    args = parser.parse_args(argv)
    dispatcher = ToolDispatcher(TargetRegistry(args.config))

    if args.command == "list-tools":
        for tool in (OPS if args.ops else TOOLS):
            print(f"{tool['name']:24s}  {tool['description'][:110]}")
        return 0

    if args.command == "setup":
        from .setup_clients import setup
        res = setup(args.client or ["all"], dry_run=args.dry_run)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.command == "doctor":
        payload = {
            "target": args.target,
            "check_phoenix": not args.no_phoenix,
            "check_loki": not args.no_loki,
        }
        res = dispatcher.dispatch("phoenix_loki_doctor", payload)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.command == "call":
        try:
            tool_args = json.loads(args.args)
            if not isinstance(tool_args, dict):
                raise ValueError("--args must decode to a JSON object")
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"Invalid --args JSON: {exc}"}), file=sys.stderr)
            return 2
        if args.target is not None:
            tool_args["target"] = args.target
        try:
            if args.tool_name in TOOL_NAMES:
                res = call_tool(dispatcher, args.tool_name, tool_args)
            else:
                res = dispatcher.dispatch(args.tool_name, tool_args)
            img = res.pop("_image_png", None) if isinstance(res, dict) else None
            if img:
                import base64
                out_path = args.image_out or "phoenix-loki-image.png"
                Path(out_path).write_bytes(base64.b64decode(img))
                res["image_written"] = str(Path(out_path).resolve())
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok", True) else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())

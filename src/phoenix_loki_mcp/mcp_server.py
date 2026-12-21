"""Zero-dependency JSON-RPC 2.0 MCP stdio server for Phoenix Finish & Loki.

Supports both newline-delimited JSON-RPC (MCP 2025-06-18 / 2024-11-05) and
LSP-style Content-Length framing, so it works out-of-the-box with T3 Code,
Codex CLI, Claude Code, Cursor, Gemini CLI, and custom MCP clients.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from .config import TargetRegistry
from .knowledge import DOCS_DIR, DOCUMENTS
from .tools import OPS, TOOL_NAMES, TOOLS, ToolDispatcher, call_tool

OP_NAMES = frozenset(t["name"] for t in OPS)

SERVER_NAME = "phoenix-loki-mcp"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


def instructions() -> str:
    return (
        f"phoenix-loki-mcp {__version__} controls Filmworkz Phoenix Finish / Nucoda (headless, through its command "
        "line) and Filmworkz Loki (through its WebSocket API). Call `get_status` first. Call `run_script` to act: "
        "it runs Python with `phoenix` and `loki` objects. Learn the interface with `search_api` and `get_api` "
        "(api=\"library\" first) rather than guessing. Prefer a recipe from SKILLS.md: `get_docs` lists them, and "
        "takes a `section` to fetch one. Use `describe_project` and `describe_effects` to read a Phoenix project "
        "or composition rather than scripting it, `get_image` and `get_thumbnails` to look at frames, and "
        "`verify_output` to check renders. Always use `get_whats_new` to learn about Phoenix and Loki behaviour "
        "you are not aware of. Phoenix commands only run while no GUI session holds the project; never work "
        "around that lock. Matte Paint is read and written in the project's databases with `phoenix.paint`, only "
        "while Phoenix is closed on that machine; use its SKILLS.md recipe. SAFETY.md lists what is refused and "
        "why. Agent presets are written as Loki presets "
        "named MCP_... and Phoenix notes in Notes\\MCP."
    )


def tool_result(value: Any) -> dict[str, Any]:
    """MCP tool result; a `_image_png` field becomes an image content block."""
    if not isinstance(value, dict):
        value = {"ok": True, "result": value}
    image = value.pop("_image_png", None)
    is_err = value.get("ok") is False
    content: list[dict[str, Any]] = []
    if image:
        content.append({"type": "image", "data": image, "mimeType": "image/png"})
    content.append({"type": "text", "text": json.dumps(value, ensure_ascii=False, default=str)})
    return {"content": content, "structuredContent": json.loads(json.dumps(value, default=str)), "isError": is_err}


class McpServer:
    """Stateless JSON-RPC 2.0 MCP server handler."""

    def __init__(self, dispatcher: ToolDispatcher | None = None):
        self.dispatcher = dispatcher or ToolDispatcher()

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return self._error(None, -32600, "Invalid Request: expected JSON object")

        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id -> no response required
        if msg_id is None:
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or SUPPORTED_PROTOCOLS[0])
            negotiated = client_proto if client_proto in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            return self._result(
                msg_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                    "instructions": instructions(),
                },
            )

        if method == "ping":
            return self._result(msg_id, {})

        if method == "tools/list":
            return self._result(msg_id, {"tools": TOOLS})

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not tool_name:
                return self._error(msg_id, -32602, "Missing required parameter: name")
            if tool_name not in TOOL_NAMES and tool_name not in OP_NAMES:
                return self._error(msg_id, -32601, f"Unknown tool: {tool_name}")
            try:
                if tool_name in TOOL_NAMES:
                    value = call_tool(self.dispatcher, str(tool_name), dict(arguments))
                else:  # internal operations stay callable for older clients and the CLI
                    value = self.dispatcher.dispatch(str(tool_name), dict(arguments))
                return self._result(msg_id, tool_result(value))
            except KeyError as exc:
                return self._result(msg_id, tool_result({"ok": False, "error": f"missing or unknown value: {exc}"}))
            except Exception as exc:
                return self._result(msg_id, tool_result({"ok": False, "error": str(exc)}))

        if method == "resources/list":
            return self._result(msg_id, {"resources": [
                {"uri": f"phoenix-loki://docs/{n}", "name": n, "description": d, "mimeType": "text/markdown"}
                for n, d in DOCUMENTS.items()]})

        if method == "resources/read":
            uri = params.get("uri")
            if not uri:
                return self._error(msg_id, -32602, "Missing required parameter: uri")
            name = str(uri).rsplit("/", 1)[-1]
            if name not in DOCUMENTS:
                return self._error(msg_id, -32002, f"Unknown resource: {uri}")
            text = (DOCS_DIR / name).read_text("utf-8")
            return self._result(msg_id, {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}]})

        return self._error(msg_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message, supporting both NDJSON and Content-Length framing."""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            # Consume remaining header lines until blank line
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body:
                return None, "content-length"
            return json.loads(body.decode("utf-8")), "content-length"
        return json.loads(stripped.decode("utf-8")), "ndjson"


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(
    *,
    config_path: Path | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    inp = stdin or sys.stdin.buffer
    out = stdout or sys.stdout.buffer
    server = McpServer(ToolDispatcher(TargetRegistry(config_path)))

    while True:
        try:
            msg, framing = _read_message(inp)
        except json.JSONDecodeError as exc:
            _write_message(out, McpServer._error(None, -32700, f"Parse error: {exc}"), "ndjson")
            continue
        if msg is None:
            return 0
        response = server.handle_message(msg)
        if response is not None:
            _write_message(out, response, framing)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="phoenix-loki-mcp",
        description="Lightweight MCP stdio server for Filmworkz Phoenix Finish / Nucoda and Loki.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to targets.json")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    return serve_stdio(config_path=args.config)


if __name__ == "__main__":
    raise SystemExit(main())

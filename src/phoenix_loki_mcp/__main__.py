"""Allow running the MCP server via `python -m phoenix_loki_mcp`."""

from .mcp_server import main

if __name__ == "__main__":
    raise SystemExit(main())

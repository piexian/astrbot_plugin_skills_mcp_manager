"""A local stdio MCP server for AstrBot integration tests."""

import sys
from pathlib import Path

STDIO_CONFIG = {"command": sys.executable, "args": [str(Path(__file__).resolve())]}
STDIO_ENV = {"ASTRBOT_MCP_STDIO_ALLOWED_COMMANDS": Path(sys.executable).name}

if __name__ == "__main__":
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("management-test")
    if sys.argv[1:] == ["--catalog"]:

        @server.tool(name="catalog.read")
        def read_catalog() -> str:
            return "ready"

    elif len(sys.argv) == 2:
        # With a marker, only the first connection can open the server.
        Path(sys.argv[1]).touch(exist_ok=False)
    server.run(transport="stdio")

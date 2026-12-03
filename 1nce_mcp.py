"""
1NCE IoT Platform MCP Server: entry point for `fastmcp run` / `fastmcp install`.

The implementation lives in the `onece_mcp` package under `src/`. Install it
with `pip install -e .` (or run `uvx 1nce-mcp-server` once published).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from onece_mcp.server import main, mcp  # noqa: E402,F401

if __name__ == "__main__":
    main()

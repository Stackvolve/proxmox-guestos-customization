#!/usr/bin/env python3
"""Entry point for MCP client configs: ``python3 /path/to/guestos_mcp_server.py``.

Adds this directory to ``sys.path`` so no install step is needed.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from guestos_mcp.server import main  # noqa: E402

if __name__ == '__main__':
    raise SystemExit(main())

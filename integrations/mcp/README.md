# Stackvolve GuestOS MCP server

A small [Model Context Protocol](https://modelcontextprotocol.io) server that
lets agent tools drive GuestOS through its REST API. Python 3.9+, standard
library only, stdio transport.

```bash
GUESTOS_URL=https://guestos.lab.example \
GUESTOS_API_TOKEN_FILE=~/.config/guestos/token \
python3 integrations/mcp/guestos_mcp_server.py
```

It never accepts passwords, previews every start before creating anything, uses
`request_id` for idempotent retries and has no delete or cancel tools.

Setup for Claude Code, Claude Desktop, Cursor and other clients, the tool list
and the security model: [docs/AGENT_INTEGRATION.md](../../docs/AGENT_INTEGRATION.md).
Tests: `tests/test_mcp_server.py` (HTTP mocked).

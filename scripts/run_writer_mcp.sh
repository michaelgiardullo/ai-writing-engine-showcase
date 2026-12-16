#!/usr/bin/env bash
# Foreground stdio child for a trusted local MCP host; no logging or service install.
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv-mcp/bin/python -m src.writer_mcp.server "$@"

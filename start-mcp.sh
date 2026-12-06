#!/usr/bin/env bash
# Sobe o servidor MCP (porta 7301). Exige REQUEST_STATE_SECRET (>= 32 bytes).
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] && set -a && . ./.env && set +a
exec uv run --no-project --python 3.12 --with-requirements requirements.txt python servidor-mcp/server.py

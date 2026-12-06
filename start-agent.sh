#!/usr/bin/env bash
# Sobe o agente A2A (porta 7300). O servidor MCP precisa estar no ar.
set -euo pipefail
cd "$(dirname "$0")"
[ -f .env ] && set -a && . ./.env && set +a
exec uv run --no-project --python 3.12 --with-requirements requirements.txt python agente/agent.py

#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if command -v python3 >/dev/null 2>&1; then
    exec python3 "$SCRIPT_DIR/install_mcp_clients.py" "$@"
fi

if command -v uv >/dev/null 2>&1; then
    exec uv run --project "$SCRIPT_DIR/.." python "$SCRIPT_DIR/install_mcp_clients.py" "$@"
fi

echo "Neither python3 nor uv was found on PATH." >&2
echo "Install Python 3.12+ or uv: https://docs.astral.sh/uv/" >&2
exit 1

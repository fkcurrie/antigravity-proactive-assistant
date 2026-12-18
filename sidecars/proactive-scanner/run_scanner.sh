#!/usr/bin/env bash
set -euo pipefail

export PYTHONUNBUFFERED=1
export GODEBUG="netdns=cgo"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLUGIN_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

VENV_DIR="$("$PLUGIN_ROOT/scripts/bootstrap_venv.sh" "$PLUGIN_ROOT")"
exec "$VENV_DIR/bin/proactive-assistant" daemon --startup-delay 15 "$@"

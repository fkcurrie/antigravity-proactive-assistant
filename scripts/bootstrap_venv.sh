#!/usr/bin/env bash
# Self-bootstrapping isolated virtualenv manager for the Proactive Assistant plugin.
# Prints ONLY the resolved venv directory path to stdout; all setup logs go to stderr
# so stdio MCP JSON-RPC framing is never polluted.
set -euo pipefail

PLUGIN_ROOT="${1:-${PROACTIVE_PLUGIN_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}}"
DATA_ROOT="${PROACTIVE_VENV_ROOT:-${XDG_DATA_HOME:-$HOME/.local/share}/agy-proactive-assistant}"
VENV_DIR="$DATA_ROOT/venv"
LOCK_DIR="$DATA_ROOT/.venv.lock"
STAMP_FILE="$VENV_DIR/.installed_stamp"

mkdir -p "$DATA_ROOT"
chmod 700 "$DATA_ROOT" 2>/dev/null || true

# Compute a fast stamp from pyproject.toml + plugin.json so updates trigger reinstall automatically
compute_stamp() {
  if command -v sha256sum >/dev/null 2>&1; then
    cat "$PLUGIN_ROOT/pyproject.toml" "$PLUGIN_ROOT/plugin.json" | sha256sum | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    cat "$PLUGIN_ROOT/pyproject.toml" "$PLUGIN_ROOT/plugin.json" | shasum -a 256 | awk '{print $1}'
  else
    cksum "$PLUGIN_ROOT/pyproject.toml" "$PLUGIN_ROOT/plugin.json" | tr '\n' '-'
  fi
}

DESIRED_STAMP="$(compute_stamp)"

if [ -x "$VENV_DIR/bin/proactive-assistant" ] \
   && [ -x "$VENV_DIR/bin/proactive-assistant-mcp" ] \
   && [ -f "$STAMP_FILE" ] \
   && [ "$(cat "$STAMP_FILE")" = "$DESIRED_STAMP" ]; then
  printf '%s\n' "$VENV_DIR"
  exit 0
fi

# Acquire portable atomic mkdir lock (waits up to 120s for concurrent MCP/sidecar launch)
acquire_lock() {
  local tries=0
  while ! mkdir "$LOCK_DIR" 2>/dev/null; do
    tries=$((tries + 1))
    if [ "$tries" -gt 240 ]; then
      echo "[proactive-assistant] Timed out waiting for venv bootstrap lock $LOCK_DIR" >&2
      exit 1
    fi
    sleep 0.5
  done
  trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT
}

acquire_lock

# Re-check inside lock in case sibling process already completed bootstrap
if [ -x "$VENV_DIR/bin/proactive-assistant" ] \
   && [ -x "$VENV_DIR/bin/proactive-assistant-mcp" ] \
   && [ -f "$STAMP_FILE" ] \
   && [ "$(cat "$STAMP_FILE")" = "$DESIRED_STAMP" ]; then
  printf '%s\n' "$VENV_DIR"
  exit 0
fi

find_python() {
  local cand
  for cand in python3.13 python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c 'import sys, ensurepip, venv; assert sys.version_info >= (3, 11)' >/dev/null 2>&1; then
        command -v "$cand"
        return 0
      fi
    fi
  done
  # Fallback to any python >= 3.11 if uv is available
  if command -v uv >/dev/null 2>&1; then
    for cand in python3.13 python3.12 python3.11 python3; do
      if command -v "$cand" >/dev/null 2>&1; then
        if "$cand" -c 'import sys; assert sys.version_info >= (3, 11)' >/dev/null 2>&1; then
          command -v "$cand"
          return 0
        fi
      fi
    done
  fi
  return 1
}

echo "[proactive-assistant] Bootstrapping isolated Python environment in $VENV_DIR..." >&2

if command -v uv >/dev/null 2>&1; then
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    uv venv --python ">=3.11" "$VENV_DIR" >&2
  fi
  uv pip install --python "$VENV_DIR/bin/python" "$PLUGIN_ROOT" >&2
else
  PY_BIN="$(find_python || true)"
  if [ -z "$PY_BIN" ]; then
    echo "[proactive-assistant] Error: Python >= 3.11 with venv/ensurepip (or uv) is required." >&2
    exit 1
  fi
  if [ ! -x "$VENV_DIR/bin/pip" ]; then
    rm -rf "$VENV_DIR"
    "$PY_BIN" -m venv "$VENV_DIR" >&2
  fi
  "$VENV_DIR/bin/pip" install --quiet --upgrade pip setuptools wheel >&2
  "$VENV_DIR/bin/pip" install --quiet --no-build-isolation "$PLUGIN_ROOT" >&2
fi

printf '%s\n' "$DESIRED_STAMP" > "$STAMP_FILE"
echo "[proactive-assistant] Environment ready." >&2
printf '%s\n' "$VENV_DIR"

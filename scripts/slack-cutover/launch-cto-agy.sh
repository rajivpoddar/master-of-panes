#!/bin/bash
# Must be exec'd by the pinned tmux pane. No global Claude or agy settings edits.
set -euo pipefail
cd -P -- "$(dirname -- "$0")/.."
export AGY_HOME="$PWD" MOP_CTO_AGY_PID="$$"
: "${TMUX_PANE:?CTO agy requires its dedicated tmux pane}"
AGY_BIN=${AGY_BIN:-"$HOME/.local/bin/agy"}
exec "$AGY_BIN" "$@"

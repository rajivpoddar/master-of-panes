#!/bin/bash
# Must be exec'd by the pinned tmux pane. Does not edit Claude settings.
# Native agy loads hooks from ~/.gemini/config/hooks.json and --agent personas
# from ~/.gemini/config/agents/<name>/, not from the process cwd. Publish
# symlinks from this AGY_HOME into that config (never replacing a different
# file) so the pane cwd can be the shared app checkout.
set -euo pipefail
AGY_HOME=$(cd -P -- "$(dirname -- "$0")/.." && pwd -P)
export AGY_HOME MOP_CTO_AGY_PID="$$"
: "${TMUX_PANE:?CTO agy requires its dedicated tmux pane}"
AGY_BIN=${AGY_BIN:-"$HOME/.local/bin/agy"}
APP_CWD=${CTO_APP_CWD:-"$HOME/Downloads/projects/heydonna-app"}
CTO_AGENT=${CTO_AGENT:-heydonna-cto}
GEMINI_CONFIG=${CTO_GEMINI_CONFIG:-"$HOME/.gemini/config"}

publish_link() {
  local src="$1" dst="$2"
  mkdir -p "$(dirname "$dst")"
  if [ -L "$dst" ]; then
    if [ "$(readlink "$dst")" = "$src" ]; then
      return
    fi
    echo "Refusing to retarget $dst" >&2
    exit 1
  fi
  if [ -e "$dst" ]; then
    echo "Refusing to replace $dst" >&2
    exit 1
  fi
  ln -s "$src" "$dst"
}

test -x "$AGY_BIN"
test -d "$APP_CWD"
test -f "$AGY_HOME/.agents/hooks.json"
test -f "$AGY_HOME/agents/$CTO_AGENT/agent.md"
publish_link "$AGY_HOME/.agents/hooks.json" "$GEMINI_CONFIG/hooks.json"
publish_link "$AGY_HOME/agents/$CTO_AGENT" "$GEMINI_CONFIG/agents/$CTO_AGENT"
cd "$APP_CWD"
exec "$AGY_BIN" --agent "$CTO_AGENT" "$@"

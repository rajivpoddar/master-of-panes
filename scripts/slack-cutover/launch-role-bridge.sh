#!/bin/bash
set -euo pipefail
umask 077
role="${1:?expected role}"
case "$role" in
  cto)
    config="$HOME/.config/heydonna/cto-bridge.env"
    pane_config="$HOME/.config/heydonna/cto-tmux-pane.env"
    root="$HOME/Downloads/projects/tmux-slack-bridge"
    node_dir="$HOME/.nvm/versions/node/v22.13.1/bin"
    ;;
  browser-owner)
    config="$HOME/.config/heydonna/browser-owner-bridge.env"
    root="$HOME/projects/tmux-slack-bridge"
    node_dir="$HOME/.local/share/cto-bridge-runtime/node/bin"
    export CTO_CODEX_BIN="$HOME/.local/share/cto-bridge-runtime/bin/codex"
    ;;
  *) exit 64 ;;
esac
export PATH="$node_dir:/opt/homebrew/bin:/usr/bin:/bin"
set -a
source "$config"
if [[ "$role" == cto ]]; then source "$pane_config"; fi
set +a
export ROLE_BRIDGE_STATE_DIR="$HOME/.claude/state/slack-role-bridge/$role"
cd "$root"
exec "$root/node_modules/.bin/tsx" "$root/role-bridge.ts" "$@"

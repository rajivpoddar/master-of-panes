#!/bin/bash
# Must be exec'd by the pinned tmux pane. Does not edit Claude settings.
# Plain `agy` (no --agent, which drops the shell tool) loads ~/.gemini/config/rules
# and ~/.gemini/config/hooks.json for EVERY session. The CTO persona and its
# PreToolUse guard therefore stay in this workspace (.agents/rules, .agents/hooks.json)
# and are loaded only by this launcher's --add-dir. The pane cwd stays the shared
# app checkout. A global hook that returns {} is a deny, so this script removes
# only the config symlinks it previously published instead of leaving them in place.
#
# Bind the pinned pane id and launcher context before exec, including when
# recovery respawns this same script. --rollback-links removes only the config
# symlinks this cutover created (hooks.json, rules/mop-cto-*.md, and the legacy
# agents/<name> link from the --agent cutover).
set -euo pipefail
AGY_HOME=$(cd -P -- "$(dirname -- "$0")/.." && pwd -P)
export AGY_HOME MOP_CTO_AGY_PID="$$"
TRASH="/Users/rajiv/.local/bin/trash"

remove_if_ours() {
  local dst="$1" src="$2"
  if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$src" ]; then
    "$TRASH" "$dst"
  fi
}

unpublish_persona() {
  # Drop only symlinks this cutover created. A regular file or a different target stays.
  local gemini="$1" link target base
  remove_if_ours "$gemini/hooks.json" "$AGY_HOME/.agents/hooks.json"
  for link in "$gemini"/rules/mop-cto-[0-9][0-9].md; do
    [ -L "$link" ] || continue
    target=$(readlink "$link")
    base=$(basename -- "$link")
    if [ "$target" = "$AGY_HOME/rules/$base" ] || [ "$target" = "$AGY_HOME/.agents/rules/$base" ]; then
      "$TRASH" "$link"
    fi
  done
}

rollback_links() {
  local gemini="${CTO_GEMINI_CONFIG:-$HOME/.gemini/config}"
  local agent="${CTO_AGENT:-heydonna-cto}"
  remove_if_ours "$gemini/agents/$agent" "$AGY_HOME/agents/$agent"
  unpublish_persona "$gemini"
}

if [ "${1:-}" = "--rollback-links" ]; then
  if [ "$#" -ne 1 ]; then
    echo "rollback-links takes no other arguments" >&2
    exit 1
  fi
  rollback_links
  exit 0
fi

: "${TMUX_PANE:?CTO agy requires its dedicated tmux pane}"
AGY_BIN=${AGY_BIN:-"$HOME/.local/bin/agy"}
APP_CWD=${CTO_APP_CWD:-"$HOME/Downloads/projects/heydonna-app"}
CTO_AGENT=${CTO_AGENT:-heydonna-cto}
GEMINI_CONFIG=${CTO_GEMINI_CONFIG:-"$HOME/.gemini/config"}

bind_identity() {
  local pane_env="$HOME/.config/heydonna/cto-tmux-pane.env"
  local pinned="" line old_umask tmp
  if [ ! -f "$pane_env" ]; then
    echo "Refusing to start: pinned CTO pane id is not bound" >&2
    exit 1
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      CTO_TMUX_PANE=*) pinned="${line#CTO_TMUX_PANE=}" ;;
      export\ CTO_TMUX_PANE=*) pinned="${line#export CTO_TMUX_PANE=}" ;;
    esac
  done < "$pane_env"
  pinned="${pinned#"${pinned%%[![:space:]]*}"}"
  pinned="${pinned%"${pinned##*[![:space:]]}"}"
  case "$pinned" in
    \'*\') pinned="${pinned#\'}"; pinned="${pinned%\'}" ;;
    \"*\") pinned="${pinned#\"}"; pinned="${pinned%\"}" ;;
  esac
  if ! [[ "$pinned" =~ ^%[0-9]+$ ]]; then
    echo "Refusing to start: pinned CTO pane id is invalid" >&2
    exit 1
  fi
  if [ "$TMUX_PANE" != "$pinned" ]; then
    echo "Refusing to start: this pane is not the pinned CTO pane" >&2
    exit 1
  fi
  old_umask=$(umask)
  umask 077
  tmp="$AGY_HOME/.mop/launcher-context.tmp.$$"
  {
    printf 'CTO_TMUX_PANE=%s\n' "$TMUX_PANE"
    printf 'MOP_CTO_AGY_PID=%s\n' "$$"
    printf 'AGY_HOME=%s\n' "$AGY_HOME"
  } > "$tmp"
  mv -f "$tmp" "$AGY_HOME/.mop/launcher-context"
  umask "$old_umask"
}

test -x "$AGY_BIN"
test -d "$APP_CWD"
test -f "$AGY_HOME/.agents/hooks.json"
RULE_FILES=("$AGY_HOME"/.agents/rules/mop-cto-[0-9][0-9].md)
test -f "${RULE_FILES[0]}"
bind_identity
# The --agent cutover linked agents/<name> without tools:, which left the pane with no shell. Drop only our link.
remove_if_ours "$GEMINI_CONFIG/agents/$CTO_AGENT" "$AGY_HOME/agents/$CTO_AGENT"
# Global rules and the global hook apply to every agy. Remove only ours; --add-dir loads them for this pane.
unpublish_persona "$GEMINI_CONFIG"
cd "$APP_CWD"
# --dangerously-skip-permissions stops the permission prompt (Rajiv DM ts 1796198997.934759).
# It does not skip PreToolUse: the workspace hook still denies destructive run_command calls.
exec "$AGY_BIN" --dangerously-skip-permissions --add-dir "$AGY_HOME" "$@"

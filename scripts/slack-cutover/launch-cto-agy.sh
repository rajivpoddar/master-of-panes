#!/bin/bash
# Must be exec'd by the pinned tmux pane. Does not edit Claude settings.
# Native agy loads hooks from ~/.gemini/config/hooks.json and always-on rule
# files from ~/.gemini/config/rules/, not from the process cwd. It runs plain
# `agy` (no --agent, which would drop the shell tool): the CTO persona is the
# split rule files in $AGY_HOME/rules. Publish symlinks from this AGY_HOME into
# that config (never replacing a different file) so the pane cwd can be the
# shared app checkout.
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

rollback_links() {
  local gemini="${CTO_GEMINI_CONFIG:-$HOME/.gemini/config}"
  local agent="${CTO_AGENT:-heydonna-cto}"
  local link
  remove_if_ours "$gemini/hooks.json" "$AGY_HOME/.agents/hooks.json"
  remove_if_ours "$gemini/agents/$agent" "$AGY_HOME/agents/$agent"
  for link in "$gemini"/rules/mop-cto-[0-9][0-9].md; do
    remove_if_ours "$link" "$AGY_HOME/rules/$(basename -- "$link")"
  done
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
RULE_FILES=("$AGY_HOME"/rules/mop-cto-[0-9][0-9].md)
test -f "${RULE_FILES[0]}"
bind_identity
publish_link "$AGY_HOME/.agents/hooks.json" "$GEMINI_CONFIG/hooks.json"
# The --agent cutover linked agents/<name> without tools:, which left the pane with no shell. Drop only our link.
remove_if_ours "$GEMINI_CONFIG/agents/$CTO_AGENT" "$AGY_HOME/agents/$CTO_AGENT"
# Remove published rule links whose target part no longer exists (persona re-split into fewer parts).
for link in "$GEMINI_CONFIG"/rules/mop-cto-[0-9][0-9].md; do
  if [ -L "$link" ] && [ "$(dirname -- "$(readlink "$link")")" = "$AGY_HOME/rules" ] && [ ! -e "$link" ]; then
    "$TRASH" "$link"
  fi
done
for rule in "${RULE_FILES[@]}"; do
  publish_link "$rule" "$GEMINI_CONFIG/rules/$(basename -- "$rule")"
done
cd "$APP_CWD"
exec "$AGY_BIN" "$@"

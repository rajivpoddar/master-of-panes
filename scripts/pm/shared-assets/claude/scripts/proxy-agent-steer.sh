#!/usr/bin/env bash
# proxy-agent-steer.sh <lane-name> <message-file>      (or: proxy-agent-steer.sh <lane-name> --text "<message>")
# Steer a RUNNING agy proxy lane mid-run (the agy equivalent of SendMessage; Rajiv C0ALZJHGE49 thread 1796391905.282169,
# ts 1796396279.673499). The agy-lane shim tails <state>/inbox/<lane-slug>.jsonl and writes each new line to agy's stdin as its next
# user turn ("STEERING from PM (authorized amendment): <text>"), then logs pm_message_sent / pm_message_delivered stream events.
#   * live agy lane (a process line contains agy-lane/claude and --name <lane-name>): append {"ts","from","text"} as one JSON line to
#     the inbox. Prints STEERED lane=... inbox=... and exits 0.
#   * anything else (Claude/Codex/OpenCode lane, a pi lane, or no such live lane): prints USE_SENDMESSAGE (pi lanes: pm-steer.sh), writes
#     nothing, exits 0.
# Never prints the message text. Only lines appended after the lane started are read.
# Env (tests): PROXY_AGY_STATE_DIR (default ~/.claude/state/agy-lane), PM_STEER_PS_CMD (default ps -axww -o command=),
# PM_STEER_FROM (default pm).
set -euo pipefail

usage() { echo "usage: proxy-agent-steer.sh <lane-name> <message-file> | proxy-agent-steer.sh <lane-name> --text \"<message>\"" >&2; exit 2; }
[ "$#" -ge 2 ] || usage
lane="$1"; [ -n "$lane" ] || usage
text_file=""; text_arg=""
if [ "$2" = "--text" ]; then
  [ "$#" -eq 3 ] || usage
  text_arg="$3"
  [ -n "$(printf '%s' "$text_arg" | tr -d '[:space:]')" ] || { echo "proxy-agent-steer: message is empty" >&2; exit 2; }
else
  [ "$#" -eq 2 ] || usage
  text_file="$2"
  [ -f "$text_file" ] || { echo "proxy-agent-steer: message file not found: $text_file" >&2; exit 2; }
  [ -s "$text_file" ] || { echo "proxy-agent-steer: message file is empty" >&2; exit 2; }
fi

# Same slug rule as agy-lane/claude lane_slug().
slug="$(printf '%s' "$lane" | sed 's/[^A-Za-z0-9._-]/_/g')"
case "$slug" in .*) slug="_$slug" ;; esac

state="${PROXY_AGY_STATE_DIR:-$HOME/.claude/state/agy-lane}"
inbox_dir="$state/inbox"
inbox="$inbox_dir/$slug.jsonl"

if [ -n "${PM_STEER_PS_CMD:-}" ]; then procs="$(bash -c "$PM_STEER_PS_CMD" 2>/dev/null || true)"
else procs="$(ps -axww -o command= 2>/dev/null || true)"; fi
is_agy="$(printf '%s\n' "$procs" | LANE="$lane" awk '
  index($0, "agy-lane/claude") && (i = index($0, " --name " ENVIRON["LANE"])) {
    rest = substr($0, i + 8 + length(ENVIRON["LANE"]), 1)
    if (rest == "" || rest == " ") { found = 1 }
  }
  END { print found ? "yes" : "no" }')"
if [ "$is_agy" != "yes" ]; then
  echo "USE_SENDMESSAGE"
  exit 0
fi

mkdir -p "$inbox_dir"
chmod 700 "$inbox_dir" 2>/dev/null || true
# One O_APPEND write of one complete line (the shim only reads newline-terminated lines).
if [ -n "$text_file" ]; then STEER_TEXT="$(cat "$text_file")"; else STEER_TEXT="$text_arg"; fi
export STEER_TEXT
PM_STEER_FROM="${PM_STEER_FROM:-pm}" python3 -I -c '
import json, os, sys, time
text = os.environ["STEER_TEXT"].rstrip("\n")
rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "from": os.environ["PM_STEER_FROM"], "text": text}
line = (json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
try:
    os.write(fd, line)
finally:
    os.close(fd)
' "$inbox"
echo "STEERED lane=$lane inbox=$inbox"

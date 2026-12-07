#!/usr/bin/env bash
# Wrapper-exit completion relay. Fail open; preserve a local delivery receipt.
set -u
[[ $# == 4 || $# == 5 ]] || exit 0
name=$1 rc=$2 out=$3 receipt=$4
# V2 passes the run-state helper from its own code bundle and owns its queue wake.
state_helper=${5:-"$HOME/.claude/scripts/proxy-run-state.py"}
RESULT_STATUS=''; RESULT_HEAD=''; RESULT_VERDICT=''; RESULT_REASON=''; RESULT_JSON=''; RESULT_MSGJSON=''
reason=''; stop_why=''; frag=''
if [[ "$rc" == 75 && "${PROXY_AGENT_STOP_REASON:-}" == capacity-stop ]]; then
  reason=capacity-stop
  result='CAPACITY: Spark capacity admission refused'
  [[ $# == 4 ]] || result='CAPACITY: proxy segment admission refused'
  display="$result"
  details=''
else
result="$(python3 -I - "$out" <<'PY'
import os,pathlib,re,sys
try:
    lines=pathlib.Path(sys.argv[1]).read_text(errors='replace').splitlines()
    line=next((s.strip() for s in reversed(lines) if re.match(r'^\s*\**\s*(?:RESULT\b|DONE\s*:|BLOCKED\s*:|VERDICT\s*:)', s, re.I)), None)
    if line:
        for key, value in os.environ.items():
            if len(value) >= 6 and re.search(r'token|secret|password|api.?key', key, re.I):
                line = line.replace(value, '[REDACTED]')
        line = re.sub(r'(?i)(bearer\s+)[\w.~/+\-=]+', r'\1[REDACTED]', line)
        line = re.sub(r'(?i)((?:[\w-]*(?:token|secret|password|api[_-]?key)[\w-]*)["\x27]?\s*[:=]\s*)["\x27]?[^\s,;"\x27]+', r'\1[REDACTED]', line)
        line = re.sub(r'\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]+', '[REDACTED]', line)
        line = ''.join(c if c >= ' ' and c != '\x7f' else ' ' for c in line)[:400]
    print(('RESULT ' + line) if line and not line.upper().startswith('RESULT') else (line or 'RESULT UNAVAILABLE reason=no_final_result_line'))
except OSError:
    print('RESULT UNAVAILABLE reason=output_missing')
PY
)"
# Structured exit result (RESULT_BEGIN..RESULT_END JSON block before the final marker line). Fail open: any helper problem leaves the legacy
# result line untouched. A missing/invalid block is marked UNSTRUCTURED and its head is derived from git ls-remote (proxy-agent-notify.py result).
if [[ -f "$HOME/.claude/scripts/proxy-agent-notify.py" && "$result" != 'RESULT UNAVAILABLE reason=output_missing' ]]; then
  structured="$(python3 -I "$HOME/.claude/scripts/proxy-agent-notify.py" result --name "${PROXY_AGENT_RUN_NAME:-$name}" --type "${PROXY_AGENT_STOP_TYPE:-}" \
    --brief "${PROXY_AGENT_STOP_BRIEF:-}" --out "$out" --jsonl "${PROXY_AGENT_STOP_JSONL:-}" \
    --cwd "${PROXY_AGENT_STOP_CWD:-$PWD}" --rc "$rc" --launch-head "${PROXY_AGENT_LAUNCH_HEAD:-}" \
    --lane-started-at "${PROXY_LANE_STARTED_AT:-}" --format shell 2>/dev/null)" || structured=''
  # The helper prints only shlex-quoted RESULT_* assignments.
  if [[ -n "$structured" && "$(printf '%s\n' "$structured" | grep -cvE '^RESULT_[A-Z]+=')" == 0 ]]; then eval "$structured"; fi
fi
display="$result"
case "$RESULT_STATUS" in
  STRUCTURED)
    frag="result=STRUCTURED verdict=$RESULT_VERDICT head=$RESULT_HEAD RESULT_JSON $RESULT_MSGJSON"
    [[ "$result" != 'RESULT UNAVAILABLE reason=no_final_result_line' ]] || display='RESULT STRUCTURED';;
  UNSTRUCTURED)
    frag="head=${RESULT_HEAD:-UNKNOWN} reason=$RESULT_REASON"
    if [[ "$result" == 'RESULT UNAVAILABLE reason=no_final_result_line' ]]; then display='RESULT UNSTRUCTURED'; else frag="result=UNSTRUCTURED $frag"; fi;;
esac
if python3 -I "$state_helper" quota --out "$out" --log "${PROXY_AGENT_STOP_LOG:-}" --jsonl "${PROXY_AGENT_STOP_JSONL:-}"; then
  reason=quota
fi
# Disk-watchdog stop (Rajiv C0ALZJHGE49 thread 1795448835.183169). The watchdog writes a tiny marker file next to the lane log;
# read THAT, never grep a multi-GB log. Only set when quota did not fire, so an existing reason wording is untouched.
if [[ -n "${PROXY_AGENT_STOP_LOG:-}" && -s "${PROXY_AGENT_STOP_LOG}.disk_low" ]]; then
  # Marker body is "disk_low free_kib=<n> low_kib=<n>"; fields 2-3 carry their own keys.
  stop_why="$(cut -d' ' -f2,3 "${PROXY_AGENT_STOP_LOG}.disk_low" 2>/dev/null) action=stopped_wip_preserved"
  [[ -n "$reason" ]] || reason=disk_low
fi
# GitHub rate-limit stop (7 Dec 2026: the shared token hit 0 and lanes ended as a generic BLOCKED that PM read as a stall/ban).
# Look only at the tail of the lane's final output; tag it so PM waits for the reset instead of escalating or changing model.
if [[ -z "$reason" && -f "$out" ]] && tail -c 65536 "$out" 2>/dev/null | grep -qiF 'API rate limit exceeded'; then
  reason=github_rate_limited
fi
details="$(python3 -I "$HOME/.claude/scripts/proxy-observe.py" --stop-info "${PROXY_AGENT_STOP_JSONL:-}" 2>/dev/null)" || details='elapsed_seconds=UNKNOWN last_pushed_head=UNKNOWN'
fi
message="PROXY_STOP name=$name rc=$rc out=$out ${details:+$details }$display${frag:+ $frag}"
# Surface every proxy end in the combined pane log (Rajiv D0AMF0XE6TS ts 1794638003.427449).
mkdir -p "$(dirname "${PROXY_AGENT_COMBINED_LOG:-/tmp/proxy-agent/all.log}")" 2>/dev/null || true
{ printf '%s %s %s [STOPPED] rc=%s %s\n' "$(date +%H:%M:%S)" "$name" "${PROXY_AGENT_STOP_MODEL:-?}" "$rc" "$(printf '%s' "$result" | tr '\n' ' ' | cut -c1-300)" >> "${PROXY_AGENT_COMBINED_LOG:-/tmp/proxy-agent/all.log}"; } 2>/dev/null || true
if [[ -n "$reason" ]]; then
  message="$message reason=$reason model=${PROXY_AGENT_STOP_MODEL:-UNAVAILABLE}"
fi
[[ -z "$stop_why" ]] || message="$message $stop_why"
# Lane worktree reclaim (V2 worker, Rajiv D0AMF0XE6TS thread 1796385656.188549): the worker decided before this relay what happens to the
# lane's own worktree and passes "worktree=remove wip_patch=<path>" or "worktree=retain reason=<why>". Unset for v1 and capacity stops.
[[ -z "${PROXY_AGENT_STOP_WT:-}" ]] || message="$message $PROXY_AGENT_STOP_WT"
# Automatic rung escalation (Rajiv D0AMF0XE6TS ts 1794641763.847759). Fail open: a helper failure leaves the stop message unchanged.
# Runs before `finish`, so the writer fence sees this run as still live and excludes its own name. A disk_low stop is excluded:
# relaunching a lane on a higher rung while / is still below the threshold would immediately refill the disk.
# A github_rate_limited stop is excluded too: a higher rung hits the same exhausted token.
# A raced capacity stop instead waits for its existing capacity-resume queue entry.
esc=''
if [[ "$reason" != quota && "$reason" != disk_low && "$reason" != capacity-stop && "$reason" != github_rate_limited && -f "$HOME/.claude/scripts/proxy-escalate.py" ]]; then
  esc="$(python3 -I "$HOME/.claude/scripts/proxy-escalate.py" --name "${PROXY_AGENT_RUN_NAME:-$name}" --rc "$rc" --out "$out" \
    --jsonl "${PROXY_AGENT_STOP_JSONL:-}" --model "${PROXY_AGENT_STOP_MODEL:-}" --details "$details" --result "$result" 2>/dev/null)" || esc=''
fi
if [[ -n "$esc" ]]; then message="$message $esc"; fi
if [[ "$reason" == capacity-stop && -n "${PROXY_AGENT_STOP_ISSUE_NOTICE:-}" ]]; then
  message="$message ISSUE_THREAD_FOR_PM $PROXY_AGENT_STOP_ISSUE_NOTICE"
fi
if [[ -n "${PROXY_AGENT_STOP_LOG:-}" ]]; then printf '\n[%s] %s\n' "$(date -u +%FT%TZ)" "$message" >> "$PROXY_AGENT_STOP_LOG" 2>/dev/null || true; fi
if [[ -x "$HOME/.claude/scripts/message-pm.sh" ]]; then
  "$HOME/.claude/scripts/message-pm.sh" -- "$message" > "$receipt" 2>&1 || printf 'PROXY_STOP_DELIVERY_UNAVAILABLE\n' >> "$receipt"
else
  printf 'PROXY_STOP_DELIVERY_UNAVAILABLE reason=message_pm_missing\n' > "$receipt"
fi
if [[ -n "${PROXY_AGENT_RUN_TOKEN:-}" && -n "${PROXY_AGENT_RUN_NAME:-}" ]]; then
  status=unavailable
  if [[ "$reason" == capacity-stop ]]; then
    status=capacity-stop
  elif [[ "$result" != 'RESULT UNAVAILABLE reason='* || "$RESULT_STATUS" == STRUCTURED ]]; then
    status=result
  elif [[ "$reason" == quota ]]; then
    status=quota
  elif [[ "$rc" != 0 ]]; then
    status=failed
  fi
  python3 -I "$state_helper" finish --name "$PROXY_AGENT_RUN_NAME" --token "$PROXY_AGENT_RUN_TOKEN" --model "${PROXY_AGENT_STOP_MODEL:-}" --rc "$rc" --reason "$status" --result "$display" \
    --result-status "$RESULT_STATUS" --result-json "$RESULT_JSON" --head "$RESULT_HEAD" \
    || { printf 'PROXY_AGENT_WARN reason=run_state_finish_failed\n' >&2; [[ $# == 4 ]] || exit 2; }
fi
# Launch queue (Rajiv D0AMF0XE6TS thread 1795760160.752879): every proxy stop frees capacity, so drain the queue. Runs after `finish`, detached,
# never blocks or fails the stop (rule 50: fail open); the drainer scrubs this lane's run identity from the env it hands to a relaunch.
if [[ $# == 4 && "${PROXY_QUEUE_DRAIN:-1}" != 0 && -f "$HOME/.claude/scripts/proxy-queue-drain.py" ]]; then
  ( nohup python3 -I "$HOME/.claude/scripts/proxy-queue-drain.py" drain --trigger stop --name "${PROXY_AGENT_RUN_NAME:-$name}" \
      > /dev/null 2>&1 < /dev/null & ) 2>/dev/null || true
fi
exit 0

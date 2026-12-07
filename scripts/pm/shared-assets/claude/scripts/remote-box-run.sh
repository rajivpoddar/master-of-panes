#!/usr/bin/env bash
# remote-box-run.sh <lease args for remote-test-box.sh up> -- <command...>
#
# One proof command for hd-proof-qa / remote-test-runner / box lanes (Rajiv
# C0ALZJHGE49 thread 1795941578.477919, ts 1796225818.572679). Leases a box,
# runs the command, polls until that process exits, and always releases the
# lease. Prints exactly three things: the exit code, the last 40 log lines,
# and one RESULT: line.
#
# Guardrail (Rajiv ts 1796226949.863809, CTO ts 1796225897.699429): the EXIT,
# INT and TERM traps release the lease on error or kill. SIGKILL cannot be
# trapped.
set -u

RTB="${REMOTE_TEST_BOX:-$HOME/.claude/scripts/remote-test-box.sh}"
POLL_SLEEP="${REMOTE_BOX_RUN_POLL_S:-1}"
# Pass the invoking run's progress receipt to every remote-test-box subprocess.
export RTB_WAIT_RUN_ID="${RTB_WAIT_RUN_ID:-}" RTB_WAIT_RECEIPT="${RTB_WAIT_RECEIPT:-}"

lease=()
cmd=()
seen=0
for arg in "$@"; do
  if [[ "$seen" -eq 0 && "$arg" == "--" ]]; then
    seen=1
    continue
  fi
  if [[ "$seen" -eq 0 ]]; then
    lease+=("$arg")
  else
    cmd+=("$arg")
  fi
done

# Owner override: a proxy lane's effective owner is its own PROXY_AGENT_NAME, never
# an --owner copied from a dead predecessor's handoff (the box watchdog and the
# dead-ticket guard would treat the live lane as dead). Unset env: keep --owner.
if [[ -n "${PROXY_AGENT_NAME:-}" ]]; then
  for ((i = 0; i < ${#lease[@]}; i++)); do
    if [[ "${lease[i]}" == "--owner" && $((i + 1)) -lt ${#lease[@]} ]]; then
      if [[ "${lease[i+1]}" != "$PROXY_AGENT_NAME" ]]; then
        echo "OWNER_OVERRIDDEN given=${lease[i+1]} using=${PROXY_AGENT_NAME}" >&2
        lease[i+1]="$PROXY_AGENT_NAME"
      fi
      break
    fi
  done
fi

finish_print() {
  local rc="$1"
  echo "exit=${rc}"
  if [[ -f "$log" ]]; then
    tail -n 40 "$log"
  fi
  echo "RESULT: exit=${rc} box=${box:-none}"
}

if [[ "${#lease[@]}" -eq 0 || "${#cmd[@]}" -eq 0 || ! -x "$RTB" ]]; then
  log=""
  box=""
  finish_print 2
  exit 2
fi

log="$(mktemp "${TMPDIR:-/tmp}/remote-box-run.XXXXXX")" || {
  log=""
  box=""
  finish_print 2
  exit 2
}
box=""
released=0

release_lease() {
  if [[ "$released" -eq 0 ]]; then
    released=1
    if [[ -z "$box" && -f "$log.up" ]]; then
      box="$(sed -n 's/^BOX=//p' "$log.up" | head -n 1 || true)"
    fi
    if [[ -n "$box" ]]; then
      "$RTB" down "$box" >>"$log" 2>&1 || true
    fi
  fi
}
trap 'release_lease' EXIT
trap 'release_lease; exit 130' INT
trap 'release_lease; exit 143' TERM

up_rc=0
"$RTB" up "${lease[@]}" >"$log.up" 2>>"$log" || up_rc=$?
cat "$log.up" >>"$log" 2>/dev/null || true
box="$(sed -n 's/^BOX=//p' "$log.up" | head -n 1 || true)"
if [[ "$up_rc" -ne 0 || -z "$box" ]]; then
  finish_print "${up_rc:-2}"
  exit "${up_rc:-2}"
fi

"$RTB" run "$box" -- "${cmd[@]}" >>"$log" 2>&1 &
pid=$!
until ! kill -0 "$pid" 2>/dev/null; do
  sleep "$POLL_SLEEP"
done
wait "$pid"
rc=$?
finish_print "$rc"
exit "$rc"

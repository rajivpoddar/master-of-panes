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

# Proof artifacts must outlive the lane worktree and be visible while a command runs.
issue=misc
for ((i = 0; i + 1 < ${#lease[@]}; i++)); do
  if [[ "${lease[i]}" == "--pr" && "${lease[i+1]}" =~ ^[0-9]+$ ]]; then
    issue="${lease[i+1]}"
    break
  fi
done
proof_root="${REMOTE_BOX_PROOF_ROOT:-$HOME/.heydonna/proof-runs}"
umask 077
mkdir -p "$proof_root/$issue" || exit 2
run_dir="$(mktemp -d "$proof_root/$issue/run.XXXXXXXX")" || exit 2
log="$run_dir/output.log"
printf 'STARTED run_id=%s\n' "${RTB_WAIT_RUN_ID:-unknown}" > "$log" || exit 2
box=""
released=0

write_receipt() {
  local rc="$1" lane_receipt="${RTB_WAIT_RECEIPT:-}"
  printf 'TERMINAL run_id=%s rc=%s box=%s\n' "${RTB_WAIT_RUN_ID:-unknown}" "$rc" "${box:-none}" > "$run_dir/receipt.tmp" &&
    mv "$run_dir/receipt.tmp" "$run_dir/receipt"
  # The wrapper owns the lane receipt; when it dies (e.g. the harness kills the process group at lane exit), the runner
  # writes a terminal FAILED/ORPHANED line for the run so the waiter never reports an in-flight-but-dead run as pending.
  # Only if the wrapper has not already written a terminal line for this run.
  if [[ -n "$lane_receipt" && "$lane_receipt" == /*.receipt && "$lane_receipt" != *..* ]]; then
    if grep -q "^TERMINAL run_id=${RTB_WAIT_RUN_ID:-unknown} rc=" "$lane_receipt" 2>/dev/null; then
      :
    else
      printf 'TERMINAL run_id=%s rc=%s\n' "${RTB_WAIT_RUN_ID:-unknown}" "$rc" >> "$lane_receipt" 2>/dev/null || true
    fi
  fi
}
printf 'PROOF_RUN_DIR=%s\n' "$run_dir" >&2

# `down` runs in its OWN session, then this wrapper waits for it (bounded). A lane stop is SIGTERM then SIGKILL of
# this process group: begin-release has already set the lease to `releasing`, and a `down` killed mid-SSH leaves the
# reset unfinished, so reap quarantines the box 15 min later ("transport_unknown orphaned reset"). Outside the group
# the reset completes after the lane dies, and the box is handed on only after the verified reset (custody unchanged).
# Rajiv C0ALZJHGE49 thread 1796714951.598329. Without perl, falls back to a plain in-group `down`.
detached_down() {
  local tag="$run_dir/down" waited=0 maxw="${REMOTE_BOX_RUN_DOWN_WAIT_S:-900}" pid
  if ! command -v perl >/dev/null 2>&1; then
    "$RTB" down "$box" >>"$log" 2>&1 || true
    return 0
  fi
  ( perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV' sh -c \
      'echo $$ >"$1.pid"; rc=0; "$2" down "$3" >>"$4" 2>&1 </dev/null || rc=$?; echo "$rc" >"$1.rc"' \
      _ "$tag" "$RTB" "$box" "$log" >/dev/null 2>&1 </dev/null & )
  until [[ -f "$tag.rc" ]]; do
    pid="$(cat "$tag.pid" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null && [[ ! -f "$tag.rc" ]]; then
      break  # the detached down died without a result
    fi
    (( waited >= maxw * 5 )) && break
    waited=$((waited + 1))
    sleep 0.2
  done
}

release_lease() {
  if [[ "$released" -eq 0 ]]; then
    released=1
    if [[ -z "$box" && -f "$log.up" ]]; then
      box="$(sed -n 's/^BOX=//p' "$log.up" | head -n 1 || true)"
    fi
    if [[ -n "$box" ]]; then
      detached_down
    fi
  fi
}
trap 'rc=$?; write_receipt "$rc"; release_lease' EXIT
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

# Read only the local lease ledger. Unknown/unreadable state is not evidence of
# loss; a known expired or fenced lease must not leave a wrapper waiting forever.
lease_lost() {
  python3 -I - "$box" "${RTB_STATE:-$HOME/.cache/rtb-state}" <<'PY'
import json, pathlib, sys, time
alias, root = sys.argv[1], pathlib.Path(sys.argv[2])
if not alias.startswith('rtbl-'):
    sys.exit(2)
try:
    for pool in ('pool-cx33', 'pool'):
        directory = root / pool
        if not directory.is_dir():
            continue
        for path in directory.glob('*.lease'):
            try:
                row = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if row.get('alias') == alias:
                expired = row.get('state') == 'expired' or (row.get('state') == 'leased' and time.time() >= row.get('expires_at', 0))
                sys.exit(0 if expired or row.get('state') in ('releasing', 'broken', 'rebuilding') else 1)
except OSError:
    pass
sys.exit(2)
PY
}

run_on_lease() {
  local pid poll=0 lost=0 rc
  "$RTB" run "$box" -- "$@" >>"$log" 2>&1 &
  pid=$!
  until ! kill -0 "$pid" 2>/dev/null; do
    if (( poll % 5 == 0 )) && lease_lost; then
      printf 'RTB_LEASE_LOST lease=%s\n' "$box" >> "$log"
      lost=1
      # Lease custody is already lost: never issue a second down/reset here.
      released=1
      kill -TERM "$pid" 2>/dev/null || true
      break
    fi
    poll=$((poll + 1))
    sleep "$POLL_SLEEP"
  done
  wait "$pid"
  rc=$?
  [ "$lost" -eq 0 ] || rc=75
  return "$rc"
}

# Rajiv C0ALZJHGE49 thread 1796795566.791369, ts 1796798753.824749:
# “automatically ALSO run scripts/ci/tests when the PR diff (merge-base..head)
# touches .github/workflows/*”. Use the box's pinned checkout and the same lease.
# Keep the proof argv intact (in particular, RTB's standalone typecheck dispatch).
rc=0
for ((i = 0; i + 1 < ${#lease[@]}; i++)); do
  case "${lease[i]}" in
    --pr|--branch|--head)
      run_on_lease bash -ec '
        if [[ $(git rev-parse --is-shallow-repository) != false ]] ||
           ! base=$(git merge-base origin/main HEAD) ||
           ! workflows=$(git diff --no-renames --name-only "$base" HEAD -- .github/workflows/); then
          printf "%s\n" "CI_WORKFLOW_CONTRACTS unavailable: cannot determine workflow diff" >&2
          exit 2
        fi
        if [[ -z "$workflows" ]]; then
          printf "%s\n" "CI_WORKFLOW_CONTRACTS skip: no workflow changes"
          exit 0
        fi
        printf "CI_WORKFLOW_CONTRACTS run: merge_base=%s head=%s\n" "$base" "$(git rev-parse HEAD)"
        PYTHONPATH=scripts/ci python -m pytest scripts/ci/tests -q -p no:cacheprovider
      ' || rc=$?
      break
      ;;
  esac
done
if [ "$rc" -eq 0 ]; then
  run_on_lease "${cmd[@]}" || rc=$?
fi
finish_print "$rc"
exit "$rc"

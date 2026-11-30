#!/usr/bin/env bash
# EDITING RULE: never edit this file in place while launchers run (bash reads scripts by byte offset, so a resumed launcher runs garbage, e.g. "notification: command not found" on 2026-11-14); write a temp file and mv it over (new inode).
# proxy-agent.sh — model-selectable PM agent runner. Runs a PM agent definition out of process through CLIProxyAPI (127.0.0.1:8317),

# while the PM session stays on direct Claude. Default model: auto (S129 quota selector; luna is the GPT fallback). Legacy name luna-agent.sh is a symlink.
# Rajiv DM D0AMF0XE6TS thread 1794087326.732679: "keep pm on direct claude" ... "go".
# Rajiv DM ts 1794102299.043149: "set the correct context window sizes in the wrapper ... make the model configureable".
#
# Usage: proxy-agent.sh <agent-type> <prompt-file> [--cwd DIR] [--model M] [--rung N] [--out FILE] [--max-turns N]
#   <agent-type>  basename of an existing .md in --cwd/.claude/agents, ~/.claude/agents,
#                 or the main heydonna-app/.claude/agents, in that lookup order.
#                 SDK built-ins such as general-purpose or claude work only if a matching
#                 definition file exists; list those directories for currently valid types.
#   <prompt-file> complete one-shot brief (native named-peer steering remains available)
#   --model M     auto: three levels, first usable id wins (type -> level in proxy_agent_type_level, unlisted = MID; Rajiv C0ALZJHGE49 thread 1795351517.305319): TOP grok-4.7 > sarvam-kimi-k3 (gated until Sarvam enables it) > claude-opus-5-5 > gpt-6.2-sol; MID OpenCode (deepseek, glm, hy4; rotating start; NO ornith, 24 Nov) > Sarvam (glm, deepseek, 105b, gemma4; cap SARVAM_PROXY_CAP=4; rotating start) > claude-sonnet-5-5 > gpt-6.1-terra; LOW (light lanes only) ornith > gpt-6-luna > claude-haiku-5-5
#                 aliases are exact models, pinned like any id (resolve_model): luna=gpt-6-luna, haiku=claude-haiku-5-5, terra=gpt-6.1-terra, sonnet=claude-sonnet-5-5, opus=claude-opus-5-5, sol=gpt-6.2-sol (S149), fable, astra exact
#                 Escalate a stalled run with --rung N or --model; a full level never falls up to TOP. An explicit --model (any id or alias; only `auto` walks the tiers) is a PIN (Rajiv D0AMF0XE6TS thread 1795921348.786679, ts 1795921496.807969 "ok"; coordinator: "explicit --model is honored, exception none"): at pool cap or in a recorded 402/429 cooldown the launch QUEUES (rc 74/75, CAPACITY_WAIT), it never falls through to another model.
#                 or any raw CLIProxyAPI model id (unknown ids get a 200k window + stderr warning)
#   --rung N      auto only, 1-3: rung 1 = the type's level, each higher rung one level up, capped at TOP (hd-builder 1-3, hd-proof-qa 1-2 keep their escalation rungs; Rajiv D0AMF0XE6TS thread 1794624936.567599, ts 1794639918.387399)
#   pm-hotfix / pm-proof-qa are compat types: resolved to hd-planner|hd-builder (MODE: PLAN first line -> planner) / hd-proof-qa before selection. hd-investigator = stage 0, diagnose-only, TOP level, never auto-escalated.
# Launch from PM with Bash run_in_background:true; the final report lands in --out
# (default: $PROXY_AGENT_OUT_DIR or /tmp/proxy-agent/<type>-<sanitized-name>-<pid>-<UTC>.md).
# Prints PROXY_AGENT_DONE rc=<n> out=<path>. Same-second launches do not share that path.
set -euo pipefail

usage() { sed -n '2,21p' "$0" >&2; exit 2; }
if [[ "${1:-}" == "--help" ]]; then sed -n '2,21p' "$0"; exit 0; fi
PA_ORIG_ARGV=("$@")  # original launch words, recorded by the run-state queue step so a refused launch can be re-queued exactly
[[ $# -ge 2 ]] || usage
RESUME_NAME=""
if [[ "$1" == "--resume" ]]; then
  RESUME_NAME="$2"; TYPE="resume"; PROMPT_FILE=""; shift 2
else
  TYPE="$1"; PROMPT_FILE="$2"; shift 2
fi
MODEL_EXPLICIT=0
CWD_EXPLICIT=0
CWD="${PROXY_AGENT_CHECKOUT:-/Users/rajiv/Downloads/projects/heydonna-app-proxy}"
MODEL="auto"  # Ordered tier selection below.
RUNG=""       # escalation rung 1-3: rung 1 = the type's level, each step one level up, capped at TOP; empty = rung 1.
OUT=""
MAX_TURNS=""  # default set after arg parsing: effectively no cap (Rajiv C0ALZJHGE49 thread 1795918382.120129, ts 1795942939.952809: "no cap"; hourly S131 steering is the control)
# --data-scope / --qa-mode were the 9ea1b9b free-model scope declarations. They no longer grant anything (see "Free-model guard" below):
# still parsed so a stale caller does not fail its launch, but ignored with a notice.
FREE_SCOPE_FLAG_IGNORED=0
PM_ROLE="${PROXY_AGENT_PM_ROLE:-0}"
# One explicit allowlist; dev types retain their existing routing.
PM_ROLE_TYPES="growth pm-ops-tooling pm-triage-agent customer-artifact-investigator cleanup-pr-runner pm-admission-reviewer donna-influencer explore-issue-agent"
# PM-only skills live in heydonna-app/.claude/skills (Rajiv 2026-11-14, DM D0AMF0XE6TS thread 1794624936.567599: "move all pm skills to
# heydonna-app/.claude/skills so that the dev agents don't get it"). These PM-owned types run from that checkout via the pm-skills plugin.
PM_ROLE_TYPES="$PM_ROLE_TYPES pm-backlog-promoter pm-arch-reviewer e2e-failure-investigator ci-status-investigator mop-main-repair autoscaler-main-repair explee-outreach superproofer spark-lab main-red-skip issue-contract-auditor lifecycle-email-agent pm-lock-release"
PM_TERRA_DEFAULT_TYPES="pm-admission-reviewer customer-artifact-investigator ci-repair-agent e2e-failure-investigator cleanup-pr-runner mop-main-repair pm-ops-tooling pm-triage-agent explore-issue-agent remote-qa-runner remote-test-runner"
case " $PM_ROLE_TYPES " in
  *" $TYPE "*) PM_ROLE=1;;
esac

# Only ordinary unstaged modifications in the dedicated setup clone are restored.
# Keep this callable independently for offline verification (no model/tmux/relay).
proxy_agent_restore_setup_dir() {
  [[ "$1" == "/Users/rajiv/Downloads/projects/heydonna-app-proxy" ]] || return 0
  python3 -I - "$1" "$HOME/.heydonna/proxy-setup-dirt" <<'PY'
import datetime, os, pathlib, subprocess, sys
cwd, archive = sys.argv[1:]
def git(*args):
    return subprocess.check_output(['git', '-C', cwd, '--literal-pathspecs', *args])
entries = git('status', '--porcelain=v1', '-z', '--untracked-files=no').split(b'\0')
entries = [entry for entry in entries if entry]
if not entries or any(entry[:3] != b' M ' for entry in entries):
    sys.exit(0)  # The existing tracked_changes guard handles every other state.
paths = [os.fsdecode(entry[3:]) for entry in entries]
# Submodule dirt cannot be preserved by a superproject patch.
if any((pathlib.Path(cwd) / path).is_dir() for path in paths):
    sys.exit(0)
patch = git('diff', '--binary', '--no-ext-diff', '--no-textconv', '--', *paths)
if not patch:
    sys.exit(0)
archive = pathlib.Path(archive)
archive.mkdir(parents=True, exist_ok=True, mode=0o700)
stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
path = archive / (stamp + '.patch')
with path.open('xb') as stream:
    os.chmod(path, 0o600)
    stream.write(patch)
    stream.flush()
    os.fsync(stream.fileno())
subprocess.run(['git', '-C', cwd, '--literal-pathspecs', 'checkout', '--', *paths], check=True)
print('PROXY_SETUP_DIR_RESTORED patch=' + str(path), file=sys.stderr)
PY
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --cwd) CWD="$2"; CWD_EXPLICIT=1; shift 2;;
    --model) MODEL="$2"; MODEL_EXPLICIT=1; shift 2;;
    --rung) RUNG="$2"; shift 2;;
    --out) OUT="$2"; shift 2;;
    --max-turns) MAX_TURNS="$2"; shift 2;;
    --data-scope|--qa-mode) FREE_SCOPE_FLAG_IGNORED=1; shift 2;;
    --pm-role) PM_ROLE=1; shift;;
    *) usage;;
  esac
done
if [[ "$FREE_SCOPE_FLAG_IGNORED" == 1 ]]; then
  printf 'proxy-agent: --data-scope/--qa-mode ignored: hy4-flash-free and muse-spark-1.3-contributor are unconditionally ineligible (no declaration grants them)\n' >&2
fi
if [[ -z "$MAX_TURNS" ]]; then MAX_TURNS=100000; fi
case "$RUNG" in ''|1|2|3) ;; *) printf 'PROXY_AGENT_FAILED reason=invalid_rung value=%s (use 1, 2 or 3)\n' "$RUNG" >&2; exit 2;; esac

# Disk guard (Rajiv C0ALZJHGE49 thread 1795448835.183169; incident 23 Nov 21:00-21:28 IST): proxy-hd-proof-qa-14675b ran
# `zip -FF` on a truncated trace, its log grew to 76 GB, the Mac disk hit 0 bytes free and every command and hook failed
# for ~30 min. A lane never STARTS below PROXY_AGENT_DISK_MIN_FREE_KIB (default 20 GiB free on /) and the per-lane watchdog
# inside run.sh stops it below PROXY_AGENT_DISK_LOW_KIB (default 10 GiB). Both are read-only checks: nothing is deleted.
# Fail open: an unusable df result never blocks or stops a lane, it only warns.
PROXY_AGENT_DISK_MIN_FREE_KIB="${PROXY_AGENT_DISK_MIN_FREE_KIB:-20971520}"   # 20 GiB at start
PROXY_AGENT_DISK_LOW_KIB="${PROXY_AGENT_DISK_LOW_KIB:-10485760}"             # 10 GiB while running
case "$PROXY_AGENT_DISK_MIN_FREE_KIB" in ''|*[!0-9]*) PROXY_AGENT_DISK_MIN_FREE_KIB=20971520;; esac
case "$PROXY_AGENT_DISK_LOW_KIB" in ''|*[!0-9]*) PROXY_AGENT_DISK_LOW_KIB=10485760;; esac

# Free KiB on / (the boot volume every lane writes to), or non-zero when df is unusable.
proxy_agent_disk_free_kib() {
  local out
  out="$(df -Pk / 2>/dev/null | awk 'NR==2 {print $4; exit}')" || return 1
  case "$out" in ''|*[!0-9]*) return 1;; esac
  printf '%s\n' "$out"
}

# Host capacity is measured at admission, not inferred from the number of live lanes
# (Rajiv, 1795703768.051439). Do not use memory_pressure flags that apply pressure.
proxy_agent_memory_gate() {
  local pressure swap_usage decision free swap_mb
  pressure="$(LC_ALL=C command memory_pressure -Q 2>/dev/null)" || pressure=""
  swap_usage="$(LC_ALL=C command sysctl -n vm.swapusage 2>/dev/null)" || swap_usage=""
  if ! read -r decision free swap_mb < <(
    printf '%s\n%s\n' "$pressure" "$swap_usage" | LC_ALL=C awk \
      -v min_free="${PROXY_AGENT_MIN_FREE_PCT:-20}" -v max_swap="${PROXY_AGENT_MAX_SWAP_MB:-1024}" '
      /^System-wide memory free percentage:[[:blank:]]*[0-9]+%[[:blank:]]*$/ {
        sub(/^.*:[[:blank:]]*/, ""); sub(/%.*/, ""); if ($0 + 0 <= 100) free = $0
      }
      match($0, /[[:blank:]]used[[:blank:]]*=[[:blank:]]*[0-9]+([.][0-9]+)?[BKMGT]([[:blank:]]|$)/) {
        used = substr($0, RSTART, RLENGTH)
        sub(/^.*=[[:blank:]]*/, "", used); sub(/[[:blank:]]+$/, "", used)
        swap = (used + 0) * (1024 ^ (index("BKMGT", substr(used, length(used), 1)) - 3))
      }
      END {
        if (min_free !~ /^[0-9]+([.][0-9]+)?$/ || min_free + 0 > 100) min_free = 20
        if (max_swap !~ /^[0-9]+([.][0-9]+)?$/) max_swap = 1024
        have_free = (free != "")
        have_swap = (swap != "")
        if ((have_free && free + 0 < min_free + 0) || (have_swap && swap > max_swap + 0)) decision = "refuse"
        else decision = (have_free && have_swap ? "allow" : "unknown")
        print decision, (have_free ? free : "unknown"), (have_swap ? sprintf("%.10g", swap) : "unknown")
      }' 2>/dev/null
  ); then
    decision=unknown free=unknown swap_mb=unknown
  fi
  case "$decision" in
    refuse)
      printf 'proxy-agent: REFUSED reason=MEMORY_PRESSURE free=%s swap_used=%s\n' "$free" "$swap_mb" >&2
      return 75;;
    allow)
      if [[ "${PROXY_AGENT_DRY_RUN:-}" == 1 ]]; then
        printf 'proxy-agent: ALLOWED reason=MEMORY_PRESSURE free=%s swap_used=%s\n' "$free" "$swap_mb" >&2
      fi;;
    *)
      printf 'proxy-agent: WARN reason=MEMORY_PRESSURE_UNAVAILABLE free=%s swap_used=%s action=allow\n' "$free" "$swap_mb" >&2;;
  esac
}

STATE_HELPER="$HOME/.claude/scripts/proxy-run-state.py"
unset PROXY_RESUME_ORIGINAL
if [[ -n "$RESUME_NAME" ]]; then
  [[ "$MODEL_EXPLICIT" == 1 && "$MODEL" != auto && "$CWD_EXPLICIT" == 0 ]] || { printf 'PROXY_AGENT_FAILED reason=resume_requires_explicit_model_and_original_cwd\n' >&2; exit 2; }
  [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]] || { printf 'PROXY_AGENT_FAILED reason=resume_dry_run_unavailable\n' >&2; exit 2; }
fi
if [[ "$MODEL" == ernie || "$MODEL" == ernie-flash ]]; then
  if [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]]; then python3 -I "$STATE_HELPER" disable-ernie || true; fi
  printf 'PROXY_AGENT_FAILED reason=ernie_image_input_unsupported\n' >&2
  exit 2
fi
if [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]]; then
  export PROXY_AGENT_RUN_NAME="${RESUME_NAME:-${PROXY_AGENT_NAME:-proxy-$TYPE-$(date -u +%Y%m%dT%H%M%SZ)-$$}}"
  export PROXY_AGENT_NAME="$PROXY_AGENT_RUN_NAME"
  export PROXY_AGENT_RUN_TOKEN="$(date -u +%Y%m%dT%H%M%SZ)-$$-$RANDOM"
  python3 -I "$STATE_HELPER" acquire --name "$PROXY_AGENT_RUN_NAME" --token "$PROXY_AGENT_RUN_TOKEN" || exit 2
  RUN_LOCK_PARENT=1
  trap 'pa_exit_rc=$?; if [[ "${RUN_LOCK_PARENT:-0}" == 1 ]]; then python3 -I "$STATE_HELPER" abandon --name "$PROXY_AGENT_RUN_NAME" --token "$PROXY_AGENT_RUN_TOKEN" --rc "$pa_exit_rc" --disk-low "${PA_DISK_LOW:-0}" --in-process "${PA_IN_PROCESS_OFFERED:-0}" || true; fi; exit "$pa_exit_rc"' EXIT
  if [[ -n "$RESUME_NAME" ]]; then
    RESUME_ASSIGNMENTS="$(python3 -I "$STATE_HELPER" resume --name "$PROXY_AGENT_RUN_NAME" --token "$PROXY_AGENT_RUN_TOKEN")" || exit 2
    eval "$RESUME_ASSIGNMENTS"
    export PROXY_RESUME_ORIGINAL
    case " $PM_ROLE_TYPES " in *" $TYPE "*) PM_ROLE=1;; esac
  fi
  # Lane state machine (Rajiv D0AMF0XE6TS thread 1795436469.682079, ts 1795438159.967189): queued -> running (child confirmed, run.sh) ->
  # done/refused/failed (stop script / this EXIT trap), all written to the pm-ops proxy_run row keyed by lane name. A refusal (rc 75)
  # upserts the proxy_relaunch CAPACITY_WAIT row from the launch spec stored here. Fail open: a ledger problem never blocks a launch.
  _pa_q=(); for _pa_a in ${PA_ORIG_ARGV[@]+"${PA_ORIG_ARGV[@]}"}; do _pa_q+=("--orig-arg=$_pa_a"); done
  python3 -I "$STATE_HELPER" queue --name "$PROXY_AGENT_RUN_NAME" --token "$PROXY_AGENT_RUN_TOKEN" --type "$TYPE" \
    --brief "${PROXY_RESUME_ORIGINAL:-$PROMPT_FILE}" ${_pa_q[@]+"${_pa_q[@]}"} || echo "PROXY_AGENT_WARN reason=run_state_queue_failed" >&2
  # Disk guard at START (Rajiv C0ALZJHGE49 thread 1795448835.183169). Runs AFTER the queue step so the refusal has a proxy_run
  # row and a launch spec, exactly like a capacity refusal: exit 75 -> EXIT trap -> `abandon --rc 75` -> proxy_relaunch row.
  # A copy-on-write job that cannot fit is queued, not lost. Fail open: no usable df reading never refuses a launch.
  if _pa_free="$(proxy_agent_disk_free_kib)"; then
    if [[ "$_pa_free" -lt "$PROXY_AGENT_DISK_MIN_FREE_KIB" ]]; then
      PA_DISK_LOW=1
      printf 'PROXY_AGENT_REFUSED reason=disk_low free_kib=%s min_kib=%s (free up / then relaunch; nothing was deleted)\n' \
        "$_pa_free" "$PROXY_AGENT_DISK_MIN_FREE_KIB" >&2
      exit 75
    fi
  else
    echo 'PROXY_AGENT_WARN reason=disk_free_unavailable' >&2
  fi
fi
# P0 launches do not bypass hard pool caps (Rajiv C0ALZJHGE49 thread 1795437841.011459, ts 1795439359.022079: "drop the P0 override rule.
# preempt the lowest priority agent and use that instead."). PROXY_AGENT_CAP_OVERRIDE=P0:<issue> is now only an IDENTITY marker: read once here,
# then removed from the environment; only the Codex burn check reads this identity (the queue step above already stored it
# in the relaunch spec, so a re-queued P0 is still a P0). rajiv:<slack ts> overrides are untouched. A P0 that finds its pool at cap preempts the
# lowest-priority live lane of THAT pool when preemption is enabled; otherwise the picker tries the rest of its eligible tier.
PA_P0_REF=""; PA_P0_ARMED=0
if [[ "${PROXY_AGENT_CAP_OVERRIDE:-}" =~ ^P0:[0-9]+$ ]]; then PA_P0_REF="$PROXY_AGENT_CAP_OVERRIDE"; unset PROXY_AGENT_CAP_OVERRIDE; fi
# The generic Claude agent is PM-role only for the explicit heartbeat brief.
ROLE_BRIEF="${PROXY_RESUME_ORIGINAL:-$PROMPT_FILE}"
if [[ "$TYPE" == "claude" && -r "$ROLE_BRIEF" ]]; then
  IFS= read -r FIRST_BRIEF_LINE < "$ROLE_BRIEF" || true
  [[ "$FIRST_BRIEF_LINE" =~ ^MODE:[[:space:]]heartbeat($|[[:space:]]) ]] && PM_ROLE=1
fi

# S129 selector (Rajiv D0AMF0XE6TS thread 1794144223.162789, ts 1794145277.032389),
# extended 2026-11-08 (same thread, ts 1794162044.123259): Antigravity Claude before grok and GPT.
# Runs before resolve_model and before the ANTHROPIC_DEFAULT_*_MODEL exports.
# The quota probe runs only when --model is omitted or `auto`. An explicit alias
# skips that probe, but an active exhaustion record (until > now) still remaps
# that model off the main id and off every subagent mapping.
# Probe failures are "unusable", never a crash. Tokens are never printed.
HAIKU_MODEL="claude-haiku-5-5"  # Antigravity/Gemini removed (Rajiv D0AMF0XE6TS thread 1794659684.547559 ts 1794660714.234059: "remove hydrogen/carbon. we can’t use antigravity. only grok, claude, codex")
SONNET_MODEL="grok-4.7"
OPUS_MODEL="grok-4.7"
SELECT_REASON="explicit"

proxy_agent_state_dir() {
  printf '%s\n' "${PROXY_AGENT_STATE_DIR:-$HOME/.cache/proxy-agent}"
}

proxy_agent_fmt_rf() {
  case "$1" in
    none|fail|absent) printf '%s\n' "$1";;
    *)
      case "$1" in
        ''|*[!0-9.]*) printf 'fail\n';;
        *) printf '%.2f\n' "$1";;
      esac
      ;;
  esac
}

proxy_agent_gemini_usable() {
  case "$1" in
    none) return 0;;
    fail|absent) return 1;;
    *)
      case "$1" in
        ''|*[!0-9.]*) return 1;;
      esac
      python3 -I -c 'import sys; sys.exit(0 if float(sys.argv[1]) >= 0.10 else 1)' "$1"
      ;;
  esac
}

# Antigravity Claude "none" means quotaInfo was missing: UNKNOWN, not available.
# A numeric fraction uses the same 10% floor as Gemini. Exhaustion is a stored until-time.
proxy_agent_claude_usable() {
  case "$1" in
    none|fail|absent|"") return 1;;
    *)
      case "$1" in
        ''|*[!0-9.]*) return 1;;
      esac
      python3 -I -c 'import sys; sys.exit(0 if float(sys.argv[1]) >= 0.10 else 1)' "$1"
      ;;
  esac
}

proxy_agent_rr_bump() {
  local dir="$1" i n
  mkdir -p "$dir" 2>/dev/null || { printf '1\n'; return 0; }
  i=1
  while [[ "$i" -le 10 ]]; do
    if mkdir "$dir/rr.lock" 2>/dev/null; then
      n="$(cat "$dir/rr" 2>/dev/null || printf '0\n')"
      case "$n" in
        ''|*[!0-9]*) n=0;;
      esac
      n=$((n + 1))
      printf '%s\n' "$n" > "$dir/rr" 2>/dev/null || true
      rmdir "$dir/rr.lock" 2>/dev/null || true
      printf '%s\n' "$n"
      return 0
    fi
    sleep 0.05
    i=$((i + 1))
  done
  printf '1\n'
}

proxy_agent_read_cache() {
  python3 -I - "$1/quota.json" <<'PY'
import json, sys, time
path = sys.argv[1]
try:
    data = json.load(open(path))
    now = int(time.time())
    age = now - int(data["cached_at"])
    rf = str(data["gemini_rf"])
    gemini_pro = str(data["gemini_pro_rf"])
    grok = str(data["grok"])
    opus = str(data["ag_opus_rf"])
    sonnet = str(data["ag_sonnet_rf"])
    grok_pct = str(data.get("grok_used_pct", "none"))
    grok_resets = str(data.get("grok_resets", ""))
except Exception:
    print("miss")
    raise SystemExit(0)
if age < 0 or age >= 300:
    print("miss")
    raise SystemExit(0)

def fraction_ok(token, allow_none=True):
    if token in ("fail", "absent"):
        return True
    if token == "none":
        return allow_none
    return token.replace(".", "", 1).isdigit() and token.count(".") <= 1

# Claude and Gemini-Pro "none" are unknown, not a cached answer. Re-probe instead of serving them.
if (
    not fraction_ok(rf)
    or not fraction_ok(gemini_pro, False)
    or not fraction_ok(opus, False)
    or not fraction_ok(sonnet, False)
):
    print("miss")
    raise SystemExit(0)
if grok != "fail" and not (len(grok) == 3 and grok.isdigit()):
    print("miss")
    raise SystemExit(0)
print(rf)
print(grok)
print(opus)
print(sonnet)
print(grok_pct)
print(grok_resets)
print(gemini_pro)
PY
}

proxy_agent_write_cache() {
  PROXY_AGENT_CACHE_RF="$2" PROXY_AGENT_CACHE_GROK="$3" \
  PROXY_AGENT_CACHE_OPUS="$4" PROXY_AGENT_CACHE_SONNET="$5" \
  PROXY_AGENT_CACHE_GROK_PCT="${6:-none}" PROXY_AGENT_CACHE_GROK_RESETS="${7:-}" \
  PROXY_AGENT_CACHE_OPUS_UNTIL="${8:-0}" PROXY_AGENT_CACHE_SONNET_UNTIL="${9:-0}" \
  PROXY_AGENT_CACHE_GEMINI_PRO="${10:-fail}" PROXY_AGENT_CACHE_GEMINI_PRO_UNTIL="${11:-0}" \
  PROXY_AGENT_CACHE_GEMINI_FLASH_UNTIL="${12:-0}" PROXY_AGENT_CACHE_GROK_UNTIL="${13:-0}" \
  python3 -I - "$1/quota.json" <<'PY'
import json, os, sys, tempfile, time
path = sys.argv[1]
now = int(time.time())

def as_int(raw):
    try:
        return max(0, int(str(raw).strip() or "0"))
    except (TypeError, ValueError):
        return 0

try:
    existing = json.load(open(path))
    if not isinstance(existing, dict):
        existing = {}
except Exception:
    existing = {}

eu = existing.get("exhausted_until")
if not isinstance(eu, dict):
    eu = {}
else:
    eu = {str(k): as_int(v) for k, v in eu.items() if as_int(v) > 0}

def merged_until(env_key, slot_key, model_id):
    val = max(
        as_int(os.environ.get(env_key, "0")),
        as_int(existing.get(slot_key, 0)),
        as_int(existing.get(model_id + "_exhausted_until", 0)),
        as_int(eu.get(model_id, 0)),
    )
    if val > 0:
        eu[model_id] = val
    return val

opus_until = merged_until("PROXY_AGENT_CACHE_OPUS_UNTIL", "ag_opus_exhausted_until", "claude-opus-5-5-high")
sonnet_until = merged_until("PROXY_AGENT_CACHE_SONNET_UNTIL", "ag_sonnet_exhausted_until", "claude-sonnet-5-5-high")
gemini_pro_until = merged_until("PROXY_AGENT_CACHE_GEMINI_PRO_UNTIL", "gemini_pro_exhausted_until", "gemini-4-argon-high")
gemini_flash_until = max(
    merged_until("PROXY_AGENT_CACHE_GEMINI_FLASH_UNTIL", "gemini_flash_exhausted_until", "gemini-3.8-flash-high"),
    as_int(existing.get("gemini_exhausted_until", 0)),
)
if gemini_flash_until > 0:
    eu["gemini-3.8-flash-high"] = gemini_flash_until
grok_until = merged_until("PROXY_AGENT_CACHE_GROK_UNTIL", "grok_exhausted_until", "grok-4.7")

rf = os.environ.get("PROXY_AGENT_CACHE_RF", "fail")
gemini_pro = os.environ.get("PROXY_AGENT_CACHE_GEMINI_PRO", "fail")
grok = os.environ.get("PROXY_AGENT_CACHE_GROK", "fail")
opus = os.environ.get("PROXY_AGENT_CACHE_OPUS", "fail")
sonnet = os.environ.get("PROXY_AGENT_CACHE_SONNET", "fail")

if opus_until > now:
    opus = "0"
if sonnet_until > now:
    sonnet = "0"
if gemini_pro_until > now:
    gemini_pro = "0"
if gemini_flash_until > now:
    rf = "0"
if grok_until > now:
    grok = "429"

payload = dict(existing)
payload.update({
    "cached_at": now,
    "gemini_pro_rf": gemini_pro,
    "gemini_rf": rf,
    "grok": grok,
    "ag_opus_rf": opus,
    "ag_sonnet_rf": sonnet,
    "grok_used_pct": os.environ.get("PROXY_AGENT_CACHE_GROK_PCT", "none"),
    "grok_resets": os.environ.get("PROXY_AGENT_CACHE_GROK_RESETS", ""),
    "ag_opus_exhausted_until": opus_until,
    "ag_sonnet_exhausted_until": sonnet_until,
    "gemini_pro_exhausted_until": gemini_pro_until,
    "gemini_flash_exhausted_until": gemini_flash_until,
    "gemini_exhausted_until": gemini_flash_until,
    "grok_exhausted_until": grok_until,
    "exhausted_until": eu,
})
folder = os.path.dirname(path) or "."
fd, tmp = tempfile.mkstemp(dir=folder, prefix=".quota-")
try:
    with os.fdopen(fd, "w") as handle:
        json.dump(payload, handle)
        handle.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
except Exception:
    try:
        os.unlink(tmp)
    except Exception:
        pass
PY
}

proxy_agent_probe_gemini() {
  python3 -I - <<'PY'
import glob, json, os, urllib.error, urllib.request

TARGET = "gemini-3.8-flash-high"
PREFIX = "gemini-3.8-flash"
PRO_TARGET = "gemini-4-argon-high"
PRO_PREFIX = "gemini-4-argon"
CLAUDE_TARGETS = ("claude-opus-5-5-high", "claude-sonnet-5-5-high")

def finish(token):
    # Early failure: Gemini Flash, both Claude fractions, and Gemini Pro are unknown.
    print(token)
    print("fail")
    print("fail")
    print("fail")
    raise SystemExit(0)

pattern = os.environ.get(
    "PROXY_AGENT_ANTIGRAVITY_GLOB",
    os.path.expanduser("~/.cli-proxy-api/antigravity-*.json"),
)
chosen = None
pro_hinted = False
for path in sorted(glob.glob(pattern)):
    try:
        data = json.load(open(path))
    except Exception:
        continue
    if not isinstance(data, dict) or data.get("disabled") is True:
        continue
    hints = data.get("antigravity_capability_hints") or {}
    if not isinstance(hints, dict):
        hints = {}
    endpoint = hints.get("endpoint")
    token = data.get("access_token")
    project = hints.get("project_id") or data.get("project_id")
    if isinstance(endpoint, str) and endpoint and isinstance(token, str) and token and isinstance(project, str) and project:
        chosen = (endpoint, token, project)
        model_ids = hints.get("model_ids")
        if isinstance(model_ids, list):
            for item in model_ids:
                if isinstance(item, str) and PRO_PREFIX in item:
                    pro_hinted = True
                    break
        break
if chosen is None:
    finish("fail")
endpoint, token, project = chosen
url = endpoint.rstrip("/") + "/v1internal:fetchAvailableModels"
body = json.dumps({"project": project}).encode()
req = urllib.request.Request(url, data=body, method="POST")
req.add_header("Authorization", "Bearer " + token)
req.add_header("Content-Type", "application/json")
req.add_header("User-Agent", "antigravity")
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read()
        status = getattr(resp, "status", 200)
except Exception:
    finish("fail")
if status != 200:
    finish("fail")
try:
    payload = json.loads(raw.decode("utf-8"))
except Exception:
    finish("fail")

found = {}
pro_found = {}
claude_found = {}

def remember(name, frac):
    if not isinstance(name, str):
        return
    model_id = name.strip().split("/")[-1]
    if PREFIX not in model_id:
        return
    if model_id not in found or (found[model_id] is None and frac is not None):
        found[model_id] = frac

def remember_pro(name, frac):
    if not isinstance(name, str):
        return
    model_id = name.strip().split("/")[-1]
    if PRO_PREFIX not in model_id:
        return
    if model_id not in pro_found or (pro_found[model_id] is None and frac is not None):
        pro_found[model_id] = frac

def remember_claude(name, frac):
    if not isinstance(name, str):
        return
    model_id = name.strip().split("/")[-1]
    if model_id not in CLAUDE_TARGETS:
        return
    if model_id not in claude_found or (claude_found[model_id] is None and frac is not None):
        claude_found[model_id] = frac

def note(name, frac):
    remember(name, frac)
    remember_pro(name, frac)
    remember_claude(name, frac)

def fraction_of(obj):
    if not isinstance(obj, dict):
        return None
    quota = obj.get("quotaInfo")
    if not isinstance(quota, dict):
        quota = obj.get("quota_info")
    if not isinstance(quota, dict):
        return None
    raw_fraction = quota.get("remainingFraction", quota.get("remaining_fraction"))
    if raw_fraction is None:
        if "resetTime" in quota or "reset_time" in quota:
            return 0.0
        return None
    try:
        return float(raw_fraction)
    except (TypeError, ValueError):
        return None

models = payload.get("models") if isinstance(payload, dict) else None
if isinstance(models, dict):
    for key, value in models.items():
        note(key, fraction_of(value) if isinstance(value, dict) else None)
        if isinstance(value, dict):
            for field in ("name", "id", "model", "modelId"):
                if isinstance(value.get(field), str):
                    note(value[field], fraction_of(value))
                    break
elif isinstance(models, list):
    for value in models:
        if not isinstance(value, dict):
            continue
        for field in ("name", "id", "model", "modelId"):
            if isinstance(value.get(field), str):
                note(value[field], fraction_of(value))
                break

def claude_token(model_id):
    if model_id not in claude_found:
        return "absent"
    frac = claude_found[model_id]
    if frac is None:
        return "none"
    return "%.6f" % frac

def pick_family_token(table, target, hinted=False):
    if not table:
        return "none" if hinted else "absent"
    reporting = [(name, frac) for name, frac in table.items() if frac is not None]
    if not reporting:
        return "none"
    def rank(item):
        name = item[0]
        if name == target:
            return (0, 0, 0, name)
        common = 0
        for left, right in zip(name, target):
            if left != right:
                break
            common += 1
        return (1, -common, abs(len(name) - len(target)), name)
    _name, frac = sorted(reporting, key=rank)[0]
    return "%.6f" % frac

gemini_tok = pick_family_token(found, TARGET, False)
gemini_pro_tok = pick_family_token(pro_found, PRO_TARGET, pro_hinted)
print(gemini_tok)
print(claude_token("claude-opus-5-5-high"))
print(claude_token("claude-sonnet-5-5-high"))
print(gemini_pro_tok)
PY
}

proxy_agent_probe_grok() {
  python3 -I - <<'PY'
import json, os, time, urllib.error, urllib.request

def finish(token):
    print(token)
    raise SystemExit(0)

state_dir = os.environ.get("PROXY_AGENT_STATE_DIR") or os.path.expanduser("~/.cache/proxy-agent")
try:
    qdata = json.load(open(os.path.join(state_dir, "quota.json")))
    now = int(time.time())
    eu = qdata.get("exhausted_until") if isinstance(qdata, dict) else {}
    if not isinstance(eu, dict):
        eu = {}
    grok_until = max(
        int(qdata.get("grok_exhausted_until") or 0),
        int(qdata.get("grok-4.7_exhausted_until") or 0),
        int(eu.get("grok-4.7") or 0),
        int(eu.get("grok") or 0),
    )
    if grok_until > now:
        finish("429")
except Exception:
    pass

path = os.environ.get(
    "PROXY_AGENT_CLIENT_ENV",
    os.path.expanduser("~/.config/cliproxyapi/client.env"),
)
key = os.environ.get("CLIPROXY_API_KEY", "")
base = os.environ.get("PROXY_AGENT_GROK_BASE") or os.environ.get("CLIPROXY_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL") or "http://127.0.0.1:8317"
try:
    for line in open(path):
        item = line.strip()
        if item.startswith("export "):
            item = item[len("export "):].strip()
        if item.startswith("CLIPROXY_API_KEY="):
            key = item.split("=", 1)[1].strip().strip('"').strip("'")
        elif item.startswith("CLIPROXY_BASE_URL="):
            base = item.split("=", 1)[1].strip().strip('"').strip("'")
except Exception:
    if not key:
        finish("fail")
if os.environ.get("PROXY_AGENT_GROK_BASE"):
    base = os.environ["PROXY_AGENT_GROK_BASE"]
if not key or not base:
    finish("fail")
timeout = int(os.environ.get("PROXY_AGENT_GROK_TIMEOUT", "30"))
url = base.rstrip("/") + "/v1/messages"
payload = json.dumps({
    "model": "grok-4.7",
    "max_tokens": 1,
    "stream": False,
    "messages": [{"role": "user", "content": "."}],
}).encode()
req = urllib.request.Request(url, data=payload, method="POST")
req.add_header("content-type", "application/json")
req.add_header("authorization", "Bearer " + key)
req.add_header("x-api-key", key)
req.add_header("anthropic-version", "2023-06-01")
raw = b""
status = None
try:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(4096)
        status = getattr(resp, "status", 200)
except urllib.error.HTTPError as exc:
    try:
        raw = exc.read(4096)
    except Exception:
        raw = b""
    status = exc.code
except Exception:
    finish("fail")
text = raw.decode("utf-8", "replace").lower()
quota_error = ("quota" in text or "credit" in text or "billing" in text or "insufficient" in text or "rate" in text or "exceeded" in text)
if status == 200 and "error" in text and quota_error:
    finish("429")
if status == 200 and "error" in text:
    finish("500")
if status == 200:
    finish("200")
if isinstance(status, int) and status > 0:
    finish("%03d" % status)
finish("fail")
PY
}

# 1-token /v1/messages probe for an Antigravity model id. Same cliproxy base as the
# Grok probe. Prints "<status>\n<reset-seconds>". 429 (or a 200 body that says the
# quota was reached) is exhausted for the reset window parsed from the body, else 1h.
# Never treats a 1-token probe 200 as available while recorded exhausted_until > now.
# The body itself is never printed.
proxy_agent_probe_claude_messages() {
  python3 -I - <<'PY'
import json, os, re, time, urllib.error, urllib.request

def finish(status, reset):
    print(status)
    print(int(reset))
    raise SystemExit(0)

def reset_seconds(text):
    match = re.search(r"quotaresettimestamp\s*[:=]\s*['\"]?(\d{4}-\d{2}-\d{2}t\d{2}:\d{2}:\d{2}z?)", text, re.I)
    if match:
        try:
            from datetime import datetime, timezone
            stamp = match.group(1).replace("z", "+00:00")
            return max(1, int(datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc).timestamp()) - int(time.time()))
        except Exception:
            pass
    patterns = (
        (r"resets in\s+(\d+)\s*h\s*(\d+)\s*m\s*(\d+)\s*s", lambda m: int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))),
        (r"resets in\s+(\d+)\s*h\s*(\d+)\s*m", lambda m: int(m.group(1)) * 3600 + int(m.group(2)) * 60),
        (r"resets in\s+(\d+)\s*h", lambda m: int(m.group(1)) * 3600),
        (r"resets in\s+(\d+)\s*m\s*(\d+)\s*s", lambda m: int(m.group(1)) * 60 + int(m.group(2))),
        (r"resets in\s+(\d+)\s*m", lambda m: int(m.group(1)) * 60),
        (r"resets in\s+(\d+)\s*s", lambda m: int(m.group(1))),
    )
    for pattern, calc in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            seconds = calc(match)
            return seconds if seconds > 0 else 3600
    return 3600

model = os.environ.get("PROXY_AGENT_CLAUDE_PROBE_MODEL", "")
# Both local Spark aliases must be probe-able: without it an id that is not in this list returns "fail" and is
# recorded as probe_failed, so the lane is cooled and falls through to a PAID model even though the Spark is healthy and the
# gate above already proved the checkpoint is served. /v1/messages through CLIProxyAPI answers it 200 (verified 22 Nov).
if model not in ("claude-opus-5-5-high", "claude-sonnet-5-5-high", "gemini-4-argon-high", "gemini-3.8-flash-high", "gemini-4-hydrogen-xhigh", "gemini-4-carbon-high", "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "grok-4.7", "gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.2-sol(xhigh)", "gpt-6.2-sol(high)", "gpt-6-astra", "claude-sonnet-4-6", "claude-opus-4-6-thinking", "claude-fable-5-2", "ultra/claude-opus-5-5", "ultra/claude-sonnet-5-5", "ultra/claude-haiku-5-5", "ultra/claude-fable-5-2", "deepseek-direct/deepseek-flash", "deepseek-direct/deepseek-v4-pro", "hy4-flash-free", "deepseek-v4.1-flash", "glm-5.3", "muse-spark-1.3-contributor", "inkling-2-mini", "ornith-1.5-35b-a3b", "qwen3.8-flash-next", "sarvam-glm-5.3", "sarvam-deepseek-v4.1-flash", "sarvam-105b", "sarvam-gemma4", "sarvam-kimi-k3"):
    finish("fail", 0)

state_dir = os.environ.get("PROXY_AGENT_STATE_DIR") or os.path.expanduser("~/.cache/proxy-agent")
try:
    qdata = json.load(open(os.path.join(state_dir, "quota.json")))
    now = int(time.time())
    eu = qdata.get("exhausted_until") if isinstance(qdata, dict) else {}
    if not isinstance(eu, dict):
        eu = {}
    slot_keys = {
        "claude-opus-5-5-high": ("ag_opus_exhausted_until", "claude-opus-5-5-high_exhausted_until"),
        "claude-sonnet-5-5-high": ("ag_sonnet_exhausted_until", "claude-sonnet-5-5-high_exhausted_until"),
        "gemini-4-argon-high": ("gemini_pro_exhausted_until", "gemini-4-argon-high_exhausted_until"),
        "gemini-3.8-flash-high": ("gemini_flash_exhausted_until", "gemini_exhausted_until", "gemini-3.8-flash-high_exhausted_until"),
        "gemini-4-hydrogen-xhigh": ("hydrogen_exhausted_until", "gemini_hydrogen_exhausted_until", "gemini-4-hydrogen-xhigh_exhausted_until"),
    }.get(model, ())
    until = int(eu.get(model) or 0)
    for k in slot_keys:
        v = int(qdata.get(k) or 0)
        if v > until:
            until = v
    if until > now:
        finish("429", until - now)
except Exception:
    pass

path = os.environ.get(
    "PROXY_AGENT_CLIENT_ENV",
    os.path.expanduser("~/.config/cliproxyapi/client.env"),
)
key = os.environ.get("CLIPROXY_API_KEY", "")
base = os.environ.get("PROXY_AGENT_GROK_BASE") or os.environ.get("CLIPROXY_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL") or "http://127.0.0.1:8317"
try:
    for line in open(path):
        item = line.strip()
        if item.startswith("export "):
            item = item[len("export "):].strip()
        if item.startswith("CLIPROXY_API_KEY="):
            key = item.split("=", 1)[1].strip().strip('"').strip("'")
        elif item.startswith("CLIPROXY_BASE_URL=") and not os.environ.get("PROXY_AGENT_GROK_BASE"):
            base = item.split("=", 1)[1].strip().strip('"').strip("'")
except Exception:
    if not key:
        finish("fail", 0)
if os.environ.get("PROXY_AGENT_GROK_BASE"):
    base = os.environ["PROXY_AGENT_GROK_BASE"]
if not key or not base:
    finish("fail", 0)
timeout = int(os.environ.get("PROXY_AGENT_GROK_TIMEOUT", "30"))
url = base.rstrip("/") + "/v1/messages"
payload = json.dumps({
    "model": model,
    "max_tokens": 1,
    "stream": False,
    "messages": [{"role": "user", "content": "."}],
}).encode()
req = urllib.request.Request(url, data=payload, method="POST")
req.add_header("content-type", "application/json")
req.add_header("authorization", "Bearer " + key)
req.add_header("x-api-key", key)
req.add_header("anthropic-version", "2023-06-01")
raw = b""
status = None
try:
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(4096)
        status = getattr(resp, "status", 200)
except urllib.error.HTTPError as exc:
    try:
        raw = exc.read(4096)
    except Exception:
        raw = b""
    status = exc.code
except Exception:
    finish("fail", 0)
text = raw.decode("utf-8", "replace")
low = text.lower()
quota_hit = ("quota reached" in low) or ("individual quota" in low) or (status == 429 and "quota" in low)
if status in (402, 429) or (status == 200 and "error" in low and quota_hit):
    finish(str(status) if status in (402, 429) else "429", reset_seconds(low))
if status == 200 and "error" in low:
    finish("fail", 0)
if status == 200:
    finish("200", 0)
finish("fail", 0)
PY
}

# Prints the epoch until which a model/slot stays exhausted, or 0. Ignores the 5-min cache TTL.
proxy_agent_read_until() {
  python3 -I - "$1/quota.json" "$2" "${3:-}" <<'PY'
import json, sys
path, key, model_id = sys.argv[1], sys.argv[2], sys.argv[3]
value = 0
try:
    data = json.load(open(path))
    candidates = [data.get(key)]
    eu = data.get("exhausted_until") if isinstance(data, dict) else {}
    if not isinstance(eu, dict):
        eu = {}
    if model_id:
        candidates.append(data.get(model_id + "_exhausted_until"))
        candidates.append(eu.get(model_id))
        alias_map = {
            "claude-opus-5-5-high": ("ag_opus_exhausted_until", "ag-opus_exhausted_until"),
            "claude-sonnet-5-5-high": ("ag_sonnet_exhausted_until", "ag-sonnet_exhausted_until"),
            "gemini-4-argon-high": ("gemini_pro_exhausted_until", "gemini-pro_exhausted_until"),
            "gemini-3.8-flash-high": ("gemini_flash_exhausted_until", "gemini_exhausted_until", "gemini-flash_exhausted_until"),
            "grok-4.7": ("grok_exhausted_until",),
            "gpt-6-luna": ("luna_exhausted_until",),
        }
        for k in alias_map.get(model_id, ()):
            candidates.append(data.get(k))
            candidates.append(eu.get(k.replace("_exhausted_until", "")))
    for c in candidates:
        try:
            v = int(c or 0)
            if v > value:
                value = v
        except (TypeError, ValueError):
            pass
except Exception:
    value = 0
if value < 0:
    value = 0
print(value)
PY
}

# $1 token, $2 model id, $3 saved until-epoch. Prints "<token>\n<until>".
# A live until wins over a fraction or a 1-token probe 200. "none" is probed; 200 becomes 1.0; 429 becomes 0 until reset.
proxy_agent_clarify_claude() {
  local token="$1" model="$2" until_now="$3" now probe status reset
  now="$(date +%s 2>/dev/null || printf '0')"
  case "$now" in ''|*[!0-9]*) now=0;; esac
  case "$until_now" in ''|*[!0-9]*) until_now=0;; esac
  if [[ "$until_now" -gt "$now" ]]; then
    printf '0\n%s\n' "$until_now"
    return 0
  fi
  if [[ "$token" != "none" ]]; then
    printf '%s\n0\n' "$token"
    return 0
  fi
  probe="$(PROXY_AGENT_CLAUDE_PROBE_MODEL="$model" proxy_agent_probe_claude_messages 2>/dev/null || printf 'fail\n0\n')"
  status="${probe%%$'\n'*}"
  reset="${probe#*$'\n'}"
  reset="${reset%%$'\n'*}"
  case "$reset" in ''|*[!0-9]*) reset=3600;; esac
  case "$status" in
    200) printf '1.000000\n0\n';;
    429)
      [[ "$reset" -gt 0 ]] || reset=3600
      printf '0\n%s\n' "$((now + reset))"
      ;;
    *) printf 'fail\n0\n';;
  esac
}

# Force a fraction (or status) to exhausted while its exhaustion window is still open. Cache hits and 1-token probe 200s included.
proxy_agent_mask_exhausted() {
  local until now mask_val="${5:-0}"
  until="$(proxy_agent_read_until "$1" "$2" "${4:-}" 2>/dev/null || printf '0\n')"
  until="${until%%$'\n'*}"
  now="$(date +%s 2>/dev/null || printf '0')"
  case "$until" in ''|*[!0-9]*) until=0;; esac
  case "$now" in ''|*[!0-9]*) now=0;; esac
  if [[ "$until" -gt "$now" ]]; then
    printf '%s\n' "$mask_val"
  else
    printf '%s\n' "$3"
  fi
}

# Main model exited with a 429 quota error in the run output (.md) or log (.log).
# Record that model's exhaustion window for its exact model id (and slot alias) in quota.json
# so subsequent auto launches skip it, and print one clear PROXY_AGENT_MODEL_EXHAUSTED line.
proxy_agent_note_log_exhaustion() {
  local model="$1" logfile="${2:-}" outfile="${3:-}" model_id alias
  [[ -n "$logfile" || -n "$outfile" ]] || return 0
  read -r model_id _ _ < <(resolve_model "$model")
  # A reasoning/context suffix is not part of the pool identity: the cooldown must key on the base id the picker reads (`gpt-6.2-sol(xhigh)` -> `gpt-6.2-sol`).
  model_id="${model_id%%(*}"; model_id="${model_id%%\[*}"
  alias="$(proxy_agent_alias_for_id "$model_id")"
  [[ -n "$alias" ]] || alias="$model"
  proxy_agent_log_exhaustion "$model_id" "$alias" "$logfile" "$outfile"
}

# Claude's account switch needs a provider-shaped error, not a mention of 429 in a brief/report.
# 'detect' and 'prework' are read-only; 'claude-cooldown' records the terminal error.
proxy_agent_log_exhaustion() {
  local model_id="$1" alias="$2" logfile="$3" outfile="$4" mode="${5:-legacy}" state
  state="$(proxy_agent_state_dir)"
  if [[ "$mode" != detect && "$mode" != prework ]]; then
    mkdir -p "$state" 2>/dev/null || return 0
    chmod 700 "$state" 2>/dev/null || true
  fi
  PROXY_AGENT_EXHAUST_MODEL_ID="$model_id" PROXY_AGENT_EXHAUST_ALIAS="$alias" \
    python3 -I - "$state/quota.json" "$logfile" "$outfile" "$mode" "${6:-}" "${7:-0}" "${8:-1}" <<'PY'
import json, os, re, sys, tempfile, time

def parse_reset(text):
    stamp = re.search(r"quotaresettimestamp\s*[:=]\s*['\"]?(\d{4}-\d{2}-\d{2}t\d{2}:\d{2}:\d{2}z?)", text, re.I)
    if stamp:
        try:
            from datetime import datetime, timezone
            raw = stamp.group(1).replace("z", "+00:00").replace("Z", "+00:00")
            return ("quotaResetTimeStamp", max(1, int(datetime.fromisoformat(raw).replace(tzinfo=timezone.utc).timestamp()) - int(time.time())))
        except Exception:
            pass
    patterns = (
        (r"resets in\s+(\d+)\s*h\s*(\d+)\s*m\s*(\d+)\s*s", lambda m: (f"{int(m.group(1))}h{int(m.group(2))}m{int(m.group(3))}s", int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)))),
        (r"resets in\s+(\d+)\s*h\s*(\d+)\s*m", lambda m: (f"{int(m.group(1))}h{int(m.group(2))}m", int(m.group(1)) * 3600 + int(m.group(2)) * 60)),
        (r"resets in\s+(\d+)\s*h", lambda m: (f"{int(m.group(1))}h", int(m.group(1)) * 3600)),
        (r"resets in\s+(\d+)\s*m\s*(\d+)\s*s", lambda m: (f"{int(m.group(1))}m{int(m.group(2))}s", int(m.group(1)) * 60 + int(m.group(2)))),
        (r"resets in\s+(\d+)\s*m", lambda m: (f"{int(m.group(1))}m", int(m.group(1)) * 60)),
        (r"resets in\s+(\d+)\s*s", lambda m: (f"{int(m.group(1))}s", int(m.group(1)))),
    )
    for pattern, calc in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            label, seconds = calc(match)
            if seconds > 0:
                return label, seconds
            return "1h", 3600
    return "1h", 3600

def tail(file, start=0):
    try:
        with open(file, "rb") as stream:
            length = stream.seek(0, os.SEEK_END)
            stream.seek(max(start, length - 65536))
            return stream.read().decode(errors="replace")
    except OSError:
        return ""


def error_event(event):
    return event.get("type") == "error" or event.get("is_error") is True or str(event.get("subtype", "")).startswith("error")


def quota_event(event):
    if not error_event(event):
        return None
    errors = event.get("errors") or []
    if not isinstance(errors, list):
        errors = [errors]
    text = "\n".join(str(item or "") for item in (event.get("result"), event.get("message"), event.get("error"), *errors))
    if (re.search(r"[\"'](?:type|code)[\"']\s*:\s*[\"']rate_limit_error[\"']|[\"']status(?:_code)?[\"']\s*:\s*429\b", text, re.I)
            or provider_error.search(text)):
        return text.lower()
    return None


def prework_quota():
    # Only the full, cleanly rendered stream can establish absence of work.
    # Unknown events and content blocks are not evidence of a replay-safe attempt.
    terminal = False
    try:
        with open(jsonl, encoding="utf-8") as transcript:
            for line in transcript:
                if terminal or not line.endswith("\n"):
                    return False
                event = json.loads(line)
                if not isinstance(event, dict):
                    return False
                kind = event.get("type")
                if kind == "result":
                    if not quota_event(event):
                        return False
                    terminal = True
                elif kind in ("assistant", "user"):
                    message = event.get("message")
                    blocks = message.get("content") if isinstance(message, dict) else None
                    if not isinstance(blocks, list) or any(
                        not isinstance(block, dict) or block.get("type") not in ("text", "thinking", "redacted_thinking")
                        for block in blocks
                    ):
                        return False
                elif kind == "error":
                    if not quota_event(event):
                        return False
                elif kind != "system" or event.get("subtype") != "init":
                    return False
    except (OSError, ValueError):
        return False
    return terminal


def claude_failure():
    # A successful CLI result can quote a 429 (or follow a recovered one).
    for line in reversed(tail(jsonl).splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") not in ("error", "result"):
            continue
        if error_event(event):
            if text := quota_event(event):
                return text
            break
        return None
    if cli_rc != "0":
        for text in (tail(logfile, int(log_start)), tail(outfile)):
            if provider_error.search(text):
                return text.lower()
    return None


path, logfile, outfile, mode, jsonl, log_start, cli_rc = sys.argv[1:]
provider_error = re.compile(
    r"^\s*(?:API Error:\s*429\b|(?:Error:\s*)?429\s+(?:rate[_ -]limit|too many requests|quota|\{))"
    r"|^\s*(?:Error:\s*)?You(?:['’]ve| have) hit your (?:usage )?limit(?:[\s.!·-]|$)"
    r"|^\s*(?:API Error:\s*)?(?:usage limit (?:reached|exceeded)|(?:individual )?quota (?:reached|exceeded))\b",
    re.I | re.M,
)
if mode == "prework":
    raise SystemExit(0 if cli_rc != "0" and prework_quota() else 1)
matched_text = None
if mode == "legacy":
    for candidate in (outfile, logfile):
        if not candidate or not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, errors="replace") as stream:
                lines = [line for line in stream.read().splitlines() if line.strip()]
        except OSError:
            continue
        text = "\n".join(lines[-30:]).lower()
        if "429" in text or "402" in text:
            matched_text = text
            break
else:
    matched_text = claude_failure()
if mode == "detect":
    raise SystemExit(0 if matched_text else 1)
if matched_text is None:
    raise SystemExit(0)

resets_in, seconds = parse_reset(matched_text)
model_id = os.environ.get("PROXY_AGENT_EXHAUST_MODEL_ID", "").strip()
alias = os.environ.get("PROXY_AGENT_EXHAUST_ALIAS", "").strip()
if not model_id:
    raise SystemExit(0)

now = int(time.time())
until = now + seconds
try:
    data = json.load(open(path))
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
if "cached_at" in data:
    data["cached_at"] = now
else:
    data["cached_at"] = 0
data.setdefault("gemini_pro_rf", "fail")
data.setdefault("gemini_rf", "fail")
data.setdefault("grok", "fail")
data.setdefault("ag_opus_rf", "fail")
data.setdefault("ag_sonnet_rf", "fail")

eu = data.get("exhausted_until")
if not isinstance(eu, dict):
    eu = {}
eu[model_id] = until
data["exhausted_until"] = eu
data[model_id + "_exhausted_until"] = until

if model_id == "claude-opus-5-5-high" or alias == "ag-opus":
    data["ag_opus_rf"] = "0"
    data["ag_opus_exhausted_until"] = until
elif model_id == "claude-sonnet-5-5-high" or alias == "ag-sonnet":
    data["ag_sonnet_rf"] = "0"
    data["ag_sonnet_exhausted_until"] = until
elif model_id == "gemini-4-argon-high" or alias == "gemini-pro":
    data["gemini_pro_rf"] = "0"
    data["gemini_pro_exhausted_until"] = until
elif model_id == "gemini-3.8-flash-high" or alias == "gemini-flash":
    data["gemini_rf"] = "0"
    data["gemini_flash_exhausted_until"] = until
    data["gemini_exhausted_until"] = until
elif model_id == "grok-4.7" or alias == "grok":
    data["grok"] = "429"
    data["grok_exhausted_until"] = until
elif alias:
    data[alias + "_exhausted_until"] = until

folder = os.path.dirname(path) or "."
fd, tmp = tempfile.mkstemp(dir=folder, prefix=".quota-")
try:
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle)
        handle.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
except Exception:
    try:
        os.unlink(tmp)
    except Exception:
        pass
    raise SystemExit(0)
sys.stderr.write(
    "PROXY_AGENT_MODEL_EXHAUSTED model=%s resets_in=%s seconds=%d until=%d\n"
    % (model_id, resets_in, seconds, until)
)
PY
}

proxy_agent_uses_claude_account() {
  case "$(proxy_agent_router_identity "$1")" in
    claude-opus-5-5-high|claude-sonnet-5-5-high) return 1;; # legacy Antigravity routes
    claude-*) return 0;;
    *) return 1;;
  esac
}

# Serialize recovery callers (the switcher separately locks against hourly/manual
# switches). Lanes from the same old account reuse the replacement, not rotate again.
proxy_agent_switch_after_429() {
  python3 -I - "$1" <<'PY'
import fcntl, pathlib, re, subprocess, sys

home = pathlib.Path.home() / ".claude"
switcher = home / "scripts/cliproxy-claude-switch.py"
pin = home / "state/proxy-claude-account-pin"
old = sys.argv[1].strip().lower()


def finish(reason, ok=False):
    print(reason)
    raise SystemExit(0 if ok else 1)


def run(timeout, *args):
    return subprocess.run([sys.executable, str(switcher), *args], capture_output=True, text=True,
                          errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)


if not switcher.is_file():
    finish("switcher_unavailable")
try:
    help_result = run(5, "--help")
    if help_result.returncode or not re.search(r"(?<![\w-])--on-429(?![\w-])", help_result.stdout):
        finish("on_429_flag_unavailable")
    if not re.search(r"(?<![\w-])--verify-pinned(?![\w-])", help_result.stdout):
        finish("switch_verification_unavailable")
    if not old:
        finish("launch_account_unknown")
    with pin.with_name("proxy-claude-on429.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = pin.read_text().strip().lower()
        if not current:
            finish("current_account_unknown")
        reason = "account_already_switched"
        if current == old:
            result = run(240, "--on-429")
            if result.returncode:
                finish("switch_failed")
            current = pin.read_text().strip().lower()
            if not current or current == old or not any(
                line.startswith(f"SWITCHED claude account={current} ") for line in result.stdout.splitlines()
            ):
                finish("no_confirmed_switch")
            reason = "account_switched"
        verified = run(10, f"--verify-pinned={current}")
        if verified.returncode or verified.stdout.strip() != "VERIFIED claude pin":
            finish("switch_readback_unverified")
        finish(reason, ok=True)
except (OSError, subprocess.SubprocessError):
    finish("switcher_unavailable")
PY
}

proxy_agent_norm_rf() {
  case "$1" in
    none|fail|absent) printf '%s\n' "$1";;
    ''|*[!0-9.]*) printf 'fail\n';;
    *) printf '%s\n' "$1";;
  esac
}

proxy_agent_load_probes() {
  local state="$1" cached gemini gemini_pro grok opus sonnet block rest grok_pct grok_resets grok_usage_json
  local opus_until sonnet_until gemini_pro_until gemini_flash_until grok_until clarified now
  if [[ -n "${PROXY_AGENT_STUB_GEMINI_PRO:-}" || -n "${PROXY_AGENT_STUB_GEMINI:-}" || -n "${PROXY_AGENT_STUB_GROK:-}" || -n "${PROXY_AGENT_STUB_AG_OPUS:-}" || -n "${PROXY_AGENT_STUB_AG_SONNET:-}" || -n "${PROXY_AGENT_STUB_GROK_USED_PCT:-}" ]]; then
    gemini="$(proxy_agent_norm_rf "${PROXY_AGENT_STUB_GEMINI:-fail}")"
    gemini_pro="$(proxy_agent_norm_rf "${PROXY_AGENT_STUB_GEMINI_PRO:-fail}")"
    if [[ -n "${PROXY_AGENT_STUB_GROK:-}" ]]; then
      grok="$PROXY_AGENT_STUB_GROK"
    else
      grok="$(proxy_agent_probe_grok 2>/dev/null || printf 'fail\n')"
    fi
    opus="$(proxy_agent_norm_rf "${PROXY_AGENT_STUB_AG_OPUS:-fail}")"
    sonnet="$(proxy_agent_norm_rf "${PROXY_AGENT_STUB_AG_SONNET:-fail}")"
    grok_pct="${PROXY_AGENT_STUB_GROK_USED_PCT:-none}"
    grok_resets="${PROXY_AGENT_STUB_GROK_RESETS:-}"
    case "$grok" in
      fail|[0-9][0-9][0-9]) ;;
      *) grok=fail;;
    esac
    printf '%s\n%s\n%s\n%s\n%s\n%s\n%s\n' "$gemini" "$grok" "$opus" "$sonnet" "$grok_pct" "$grok_resets" "$gemini_pro"
    return 0
  fi
  cached="$(proxy_agent_read_cache "$state" 2>/dev/null || printf 'miss\n')"
  if [[ "$cached" != "miss" && "$cached" == *$'\n'* ]]; then
    printf '%s\n' "$cached"
    return 0
  fi
  # One live probe for a burst; everyone else waits for quota.json (5 min TTL).
  local lock="$state/probe.lock" held=0 mtime i
  if [[ -d "$lock" ]]; then
    now="$(date +%s 2>/dev/null || printf '0\n')"
    mtime="$(stat -f %m "$lock" 2>/dev/null || printf '0\n')"
    case "$mtime" in
      ''|*[!0-9]*) mtime=0;;
    esac
    if [[ $((now - mtime)) -gt 45 ]]; then
      rmdir "$lock" 2>/dev/null || true
    fi
  fi
  if mkdir "$lock" 2>/dev/null; then
    held=1
  else
    i=0
    while [[ "$i" -lt 60 ]]; do
      cached="$(proxy_agent_read_cache "$state" 2>/dev/null || printf 'miss\n')"
      if [[ "$cached" != "miss" && "$cached" == *$'\n'* ]]; then
        printf '%s\n' "$cached"
        return 0
      fi
      sleep 0.5
      i=$((i + 1))
    done
  fi
  if [[ "$held" -eq 1 ]]; then
    cached="$(proxy_agent_read_cache "$state" 2>/dev/null || printf 'miss\n')"
    if [[ "$cached" != "miss" && "$cached" == *$'\n'* ]]; then
      rmdir "$lock" 2>/dev/null || true
      printf '%s\n' "$cached"
      return 0
    fi
  fi
  block="$(proxy_agent_probe_gemini 2>/dev/null || printf 'fail\nfail\nfail\nfail\n')"
  grok="$(proxy_agent_probe_grok 2>/dev/null || printf 'fail\n')"
  gemini="${block%%$'\n'*}"
  rest="${block#*$'\n'}"
  opus="${rest%%$'\n'*}"
  rest="${rest#*$'\n'}"
  sonnet="${rest%%$'\n'*}"
  gemini_pro="${rest#*$'\n'}"
  gemini_pro="${gemini_pro%%$'\n'*}"
  gemini="$(proxy_agent_norm_rf "$gemini")"
  opus="$(proxy_agent_norm_rf "$opus")"
  sonnet="$(proxy_agent_norm_rf "$sonnet")"
  gemini_pro="$(proxy_agent_norm_rf "$gemini_pro")"
  grok="${grok%%$'\n'*}"
  case "$grok" in
    fail|[0-9][0-9][0-9]) ;;
    *) grok=fail;;
  esac
  opus_until="$(proxy_agent_read_until "$state" ag_opus_exhausted_until claude-opus-5-5-high 2>/dev/null || printf '0\n')"
  sonnet_until="$(proxy_agent_read_until "$state" ag_sonnet_exhausted_until claude-sonnet-5-5-high 2>/dev/null || printf '0\n')"
  gemini_pro_until="$(proxy_agent_read_until "$state" gemini_pro_exhausted_until gemini-4-argon-high 2>/dev/null || printf '0\n')"
  gemini_flash_until="$(proxy_agent_read_until "$state" gemini_flash_exhausted_until gemini-3.8-flash-high 2>/dev/null || printf '0\n')"
  grok_until="$(proxy_agent_read_until "$state" grok_exhausted_until grok-4.7 2>/dev/null || printf '0\n')"
  opus_until="${opus_until%%$'\n'*}"
  sonnet_until="${sonnet_until%%$'\n'*}"
  gemini_pro_until="${gemini_pro_until%%$'\n'*}"
  gemini_flash_until="${gemini_flash_until%%$'\n'*}"
  grok_until="${grok_until%%$'\n'*}"
  clarified="$(proxy_agent_clarify_claude "$opus" claude-opus-5-5-high "$opus_until")"
  opus="${clarified%%$'\n'*}"
  opus_until="${clarified#*$'\n'}"
  opus_until="${opus_until%%$'\n'*}"
  clarified="$(proxy_agent_clarify_claude "$sonnet" claude-sonnet-5-5-high "$sonnet_until")"
  sonnet="${clarified%%$'\n'*}"
  sonnet_until="${clarified#*$'\n'}"
  sonnet_until="${sonnet_until%%$'\n'*}"
  clarified="$(proxy_agent_clarify_claude "$gemini_pro" gemini-4-argon-high "$gemini_pro_until")"
  gemini_pro="${clarified%%$'\n'*}"
  gemini_pro_until="${clarified#*$'\n'}"
  gemini_pro_until="${gemini_pro_until%%$'\n'*}"
  now="$(date +%s 2>/dev/null || printf '0')"
  case "$now" in ''|*[!0-9]*) now=0;; esac
  case "$gemini_flash_until" in ''|*[!0-9]*) gemini_flash_until=0;; esac
  case "$grok_until" in ''|*[!0-9]*) grok_until=0;; esac
  if [[ "$gemini_flash_until" -gt "$now" ]]; then
    gemini="0"
  fi
  if [[ "$grok_until" -gt "$now" ]]; then
    grok="429"
  fi
  grok_pct="none"
  grok_resets=""
  if [[ -x "$HOME/.claude/scripts/grok-weekly-usage.sh" ]]; then
    grok_usage_json="$("$HOME/.claude/scripts/grok-weekly-usage.sh" 2>/dev/null || printf '{"error":"exec_failed"}\n')"
    eval "$(python3 -I - "$grok_usage_json" <<'PY'
import json, sys
raw = sys.argv[1]
pct = "none"
resets = ""
try:
    data = json.loads(raw)
    if "used_pct" in data and isinstance(data["used_pct"], (int, float)):
        pct = str(int(data["used_pct"]))
    if "resets" in data and isinstance(data["resets"], str):
        resets = data["resets"].replace('"', '').replace("'", "")
except Exception:
    pct = "fail"
print(f'grok_pct="{pct}"')
print(f'grok_resets="{resets}"')
PY
)"
  fi
  proxy_agent_write_cache "$state" "$gemini" "$grok" "$opus" "$sonnet" "$grok_pct" "$grok_resets" "$opus_until" "$sonnet_until" "$gemini_pro" "$gemini_pro_until" "$gemini_flash_until" "$grok_until" 2>/dev/null || true
  if [[ "$held" -eq 1 ]]; then
    rmdir "$lock" 2>/dev/null || true
  fi
  printf '%s\n%s\n%s\n%s\n%s\n%s\n%s\n' "$gemini" "$grok" "$opus" "$sonnet" "$grok_pct" "$grok_resets" "$gemini_pro"
}

proxy_agent_canonical_id() {
  # No Codex for proxies (Rajiv C0ALZJHGE49 ts 1794834402.077499): while ~/.claude/state/proxy-no-codex exists, gpt-* ids remap to Claude equivalents.
  if [[ -e "$HOME/.claude/state/proxy-no-codex" ]]; then
    case "$1" in
      luna|gpt-6-luna) printf 'claude-haiku-5-5\n'; return;;
      terra|gpt-6.1-terra) printf 'claude-sonnet-5-5\n'; return;;
      sol|gpt-6.1-sol|gpt-6.2-sol) printf 'claude-opus-5-5\n'; return;;
      astra|gpt-6-astra) printf 'claude-fable-5-2\n'; return;;
    esac
  fi
  case "$1" in
    luna|gpt-6-luna) printf 'gpt-6-luna\n';;
    terra|gpt-6.1-terra) printf 'gpt-6.1-terra\n';;
    sol|gpt-6.2-sol) printf 'gpt-6.2-sol\n';;  # sol alias -> 6.2 (Rajiv ts 1794940770.892719)
    gpt-6.1-sol) printf 'gpt-6.1-sol\n';;
    astra|gpt-6-astra) printf 'gpt-6-astra\n';;
    grok|grok-4.7) printf 'grok-4.7\n';;
    # Antigravity (Gemini + ag-* Claude) is banned: only grok, claude, codex (Rajiv ts 1794660714.234059). Old aliases remap to Claude equivalents.
    gemini-pro|gemini-4-argon-high|carbon|gemini-4-carbon-high|ag-opus|claude-opus-5-5-high) printf 'claude-opus-5-5\n';;
    gemini-flash|gemini-3.8-flash-high) printf 'claude-haiku-5-5\n';;
    hydrogen|gemini-4-hydrogen-xhigh|ag-sonnet|claude-sonnet-5-5-high) printf 'claude-sonnet-5-5\n';;
    *) printf '%s\n' "$1";;
  esac
}

# Epoch until which $1 (canonical model id) stays exhausted, or 0. Read-only.
proxy_agent_exhausted_until() {
  local id="$1" slot until
  case "$id" in
    gemini-3.8-flash-high) slot=gemini_flash_exhausted_until;;
    grok-4.7) slot=grok_exhausted_until;;
    gemini-4-argon-high) slot=gemini_pro_exhausted_until;;
    gemini-4-hydrogen-xhigh) slot=hydrogen_exhausted_until;;
    claude-opus-5-5-high) slot=ag_opus_exhausted_until;;
    claude-sonnet-5-5-high) slot=ag_sonnet_exhausted_until;;
    gpt-6-luna) slot=luna_exhausted_until;;
    gpt-6.1-terra) slot=terra_exhausted_until;;
    gpt-6.1-sol) slot=sol_exhausted_until;;
    gpt-6-astra) slot=astra_exhausted_until;;
    *) slot="${id}_exhausted_until";;
  esac
  until="$(proxy_agent_read_until "$(proxy_agent_state_dir)" "$slot" "$id" 2>/dev/null || printf '0\n')"
  until="${until%%$'\n'*}"
  case "$until" in
    ''|*[!0-9]*) until=0;;
  esac
  printf '%s\n' "$until"
}
# 0 when exact id $1 is inside a RECORDED 402/429 cooldown window (read-only: quota.json, no provider probe; sets PA_COOLDOWN_UNTIL), else 1.
# An explicit --model pin queues on this instead of launching into a known 429, or being replaced (Rajiv D0AMF0XE6TS thread 1795921348.786679, ts 1795921496.807969).
proxy_agent_in_cooldown() {
  local until now
  [[ -f "$(proxy_agent_state_dir)/quota.json" ]] || return 1
  until="$(proxy_agent_exhausted_until "$1")"
  now="$(date +%s 2>/dev/null || printf '0')"
  case "$until" in ''|*[!0-9]*) until=0;; esac
  case "$now" in ''|*[!0-9]*) now=0;; esac
  PA_COOLDOWN_UNTIL="$until"
  [[ "$until" -gt "$now" ]]
}

# Print the id/alias to use for $1 (main|haiku|sonnet|opus) given the chosen id in $2.
# An open exhaustion window is never selected. Next choice is grok-4.7, then the
# role's existing GPT fallback (luna for main/haiku, terra for sonnet/opus).
# Logs one PROXY_AGENT_MODEL_REMAP line when the choice changes. Does not write quota.json.
proxy_agent_avoid_exhausted() {
  local role="$1" chosen="$2" id until now alt alt_until fb state
  state="$(proxy_agent_state_dir)"
  if [[ ! -f "$state/quota.json" ]]; then
    printf '%s\n' "$chosen"
    return 0
  fi
  id="$(proxy_agent_canonical_id "$chosen")"
  until="$(proxy_agent_exhausted_until "$id")"
  now="$(date +%s 2>/dev/null || printf '0')"
  case "$now" in ''|*[!0-9]*) now=0;; esac
  if [[ "$until" -le "$now" ]]; then
    printf '%s\n' "$chosen"
    return 0
  fi
  alt="grok-4.7"
  if [[ "$id" != "$alt" ]]; then
    alt_until="$(proxy_agent_exhausted_until "$alt")"
    if [[ "$alt_until" -le "$now" ]]; then
      printf 'PROXY_AGENT_MODEL_REMAP role=%s from=%s to=%s until=%s\n' "$role" "$id" "$alt" "$until" >&2
      if [[ "$role" == "main" ]]; then
        printf 'grok\n'
      else
        printf '%s\n' "$alt"
      fi
      return 0
    fi
  fi
  case "$role" in
    haiku|main) fb="gpt-6-luna";;
    *) fb="gpt-6.1-terra";;
  esac
  printf 'PROXY_AGENT_MODEL_REMAP role=%s from=%s to=%s until=%s\n' "$role" "$id" "$fb" "$until" >&2
  if [[ "$role" == "main" ]]; then
    case "$fb" in
      gpt-6-luna) printf 'luna\n';;
      gpt-6.1-terra) printf 'terra\n';;
      *) printf '%s\n' "$fb";;
    esac
  else
    printf '%s\n' "$fb"
  fi
}

proxy_agent_apply_exhaustion_remaps() {
  local remapped
  remapped="$(proxy_agent_avoid_exhausted main "$MODEL")"
  MODEL="$remapped"
  remapped="$(proxy_agent_avoid_exhausted haiku "$HAIKU_MODEL")"
  HAIKU_MODEL="$remapped"
  remapped="$(proxy_agent_avoid_exhausted sonnet "$SONNET_MODEL")"
  SONNET_MODEL="$remapped"
  remapped="$(proxy_agent_avoid_exhausted opus "$OPUS_MODEL")"
  OPUS_MODEL="$remapped"
}

proxy_agent_hydrogen_usable() {
  [[ "${PROXY_AGENT_NO_HYDROGEN:-0}" != 1 ]] || return 1
  local until now probe status reset
  until="$(proxy_agent_exhausted_until gemini-4-hydrogen-xhigh)"
  now="$(date +%s 2>/dev/null || printf '0')"
  case "$now" in ''|*[!0-9]*) now=0;; esac
  [[ "$until" -le "$now" ]] || return 1
  if [[ -n "${PROXY_AGENT_STUB_HYDROGEN:-}" ]]; then
    [[ "$PROXY_AGENT_STUB_HYDROGEN" == 200 || "$PROXY_AGENT_STUB_HYDROGEN" == available ]]
    return
  fi
  mkdir -p "$(proxy_agent_state_dir)" 2>/dev/null || return 1
  probe="$(PROXY_AGENT_CLAUDE_PROBE_MODEL=gemini-4-hydrogen-xhigh proxy_agent_probe_claude_messages 2>/dev/null || printf 'fail\n0\n')"
  status="${probe%%$'\n'*}"
  reset="${probe#*$'\n'}"
  if [[ "$status" == 429 ]]; then
    python3 -I - "$(proxy_agent_state_dir)/quota.json" "$reset" <<'PY'
import json, os, sys, tempfile, time
path, raw = sys.argv[1:]
try: seconds = max(1, int(raw))
except Exception: seconds = 3600
until = int(time.time()) + seconds
try: data = json.load(open(path))
except Exception: data = {}
if not isinstance(data, dict): data = {}
eu = data.get("exhausted_until") if isinstance(data.get("exhausted_until"), dict) else {}
eu["gemini-4-hydrogen-xhigh"] = until
data.update({"cached_at": 0, "hydrogen_exhausted_until": until,
              "gemini-4-hydrogen-xhigh_exhausted_until": until, "exhausted_until": eu})
folder = os.path.dirname(path) or "."
fd, tmp = tempfile.mkstemp(dir=folder, prefix=".quota-")
with os.fdopen(fd, "w") as stream: json.dump(data, stream); stream.write("\\n")
os.chmod(tmp, 0o600); os.replace(tmp, path)
PY
  fi
  [[ "$status" == 200 ]]
}

# Subscription-first (Rajiv D0AMF0XE6TS thread 1794573312.657559, ts 1794578432.554649): "we have to use antrigravity
# and grok when it's available. i guess grok4.7 is at sol/opus level, gemini hydrogen is sonnet and carbon opus. we
# should try these first and then fallback to the normal ladder." Carbon has no CLIProxyAPI id yet (400 unknown provider).
# Inkling pool health (Rajiv C0ALZJHGE49 thread 1795597777.761599, ts 1795741969.632649: "Lets put it into service"): the LAN relay's
# GET /v1/models must list the exact id inkling-2-mini. rc 0 = served, 1 = host_down (no answer in 3 s, twice), 2 = model_not_served.
proxy_agent_inkling_served() {
  local url="${INKLING_HEALTH_URL:-http://192.168.68.114:18120/v1/models}" body want="${1:-inkling-2-mini}"
  body="$(curl -s -m 3 --fail "$url" 2>/dev/null)" || { sleep 0.4; body="$(curl -s -m 3 --fail "$url" 2>/dev/null)"; } || true
  [[ -n "$body" ]] || return 1
  printf '%s' "$body" | python3 -I -c 'import json, sys
try: d = json.load(sys.stdin)
except Exception: sys.exit(1)
sys.exit(0 if any(isinstance(m, dict) and m.get("id") == sys.argv[1] for m in (d.get("data") or [])) else 1)' "$want" 2>/dev/null || return 2
  return 0
}
proxy_agent_sub_usable() {
  local id="$1" until now probe status reset
  [[ "${PROXY_AGENT_NO_SUBSCRIPTION:-0}" != 1 ]] || return 1
  until="$(proxy_agent_exhausted_until "$id")"
  now="$(date +%s 2>/dev/null || printf '0')"
  case "$until" in ''|*[!0-9]*) until=0;; esac
  [[ "$until" -le "$now" ]] || return 1
  # Inkling (local Spark vLLM, --max-num-seqs 16 since 28 Nov, was 2): the /v1/models gate (proxy_agent_inkling_served) proves it is
  # served; a /v1/messages probe would take one of the sequences, so skip it (Rajiv ts 1795741969.632649).
  [[ "$id" == inkling-2-mini || "$id" == pi/inkling-2-mini ]] && return 0
  mkdir -p "$(proxy_agent_state_dir)" 2>/dev/null || return 1
  probe="$(PROXY_AGENT_CLAUDE_PROBE_MODEL="$id" proxy_agent_probe_claude_messages 2>/dev/null || printf 'fail\n0\n')"
  status="${probe%%$'\n'*}"
  reset="${probe#*$'\n'}"
  if [[ "$status" == 429 || "$status" == 402 ]]; then
    python3 -I - "$(proxy_agent_state_dir)/quota.json" "$reset" "$id" <<'PY' || true
import json, os, sys, tempfile, time
path, raw, mid = sys.argv[1:]
try: seconds = max(1, int(raw))
except Exception: seconds = 3600
until = int(time.time()) + seconds
try: data = json.load(open(path))
except Exception: data = {}
if not isinstance(data, dict): data = {}
eu = data.get("exhausted_until") if isinstance(data.get("exhausted_until"), dict) else {}
eu[mid] = max(until, int(eu.get(mid, 0) or 0))
data.update({"cached_at": 0, mid + "_exhausted_until": eu[mid], "exhausted_until": eu})
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".quota-")
with os.fdopen(fd, "w") as stream: json.dump(data, stream); stream.write("\n")
os.chmod(tmp, 0o600); os.replace(tmp, path)
PY
  fi
  case "$status" in 200) return 0;; 402|429) return 1;; *) return 2;; esac
}

# OpenCode cap: explicit numeric env, else the first valid file value, else 2.
# A later file line never replaces an earlier valid one. The same function is declared
# into the generated continuation runner (PM decision ts 1795012176.225749).
_OPENCODE_CAP_EXPLICIT=""
[[ "${OPENCODE_PROXY_CAP:-}" =~ ^[0-9]+$ ]] && _OPENCODE_CAP_EXPLICIT="$OPENCODE_PROXY_CAP"
proxy_agent_resolve_opencode_cap() {
  local explicit="${1-}" k v
  if [[ "$explicit" =~ ^[0-9]+$ ]]; then
    printf '%s' "$explicit"
    return 0
  fi
  if [[ -r "$HOME/.claude/state/proxy-caps.env" ]]; then
    while IFS== read -r k v; do
      if [[ "$k" == OPENCODE_PROXY_CAP && "$v" =~ ^[0-9]+$ ]]; then
        printf '%s' "$v"
        return 0
      fi
    done < "$HOME/.claude/state/proxy-caps.env"
  fi
  printf '2'
}

# Sarvam Token Factory cap (Rajiv DM D0AMF0XE6TS ts 1795369553.133189 "Setup proxy agents to use it"): same resolution as the OpenCode cap
# (explicit numeric env, else the first valid proxy-caps.env value, else 4). Declared into the generated continuation runner too.
_SARVAM_CAP_EXPLICIT=""
[[ "${SARVAM_PROXY_CAP:-}" =~ ^[0-9]+$ ]] && _SARVAM_CAP_EXPLICIT="$SARVAM_PROXY_CAP"
proxy_agent_resolve_sarvam_cap() {
  local explicit="${1-}" k v
  if [[ "$explicit" =~ ^[0-9]+$ ]]; then
    printf '%s' "$explicit"
    return 0
  fi
  if [[ -r "$HOME/.claude/state/proxy-caps.env" ]]; then
    while IFS== read -r k v; do
      if [[ "$k" == SARVAM_PROXY_CAP && "$v" =~ ^[0-9]+$ ]]; then
        printf '%s' "$v"
        return 0
      fi
    done < "$HOME/.claude/state/proxy-caps.env"
  fi
  # PM pin (2026-11-23 05:19 IST): proxy-burn-dial.py rewrites proxy-caps.env and drops SARVAM_PROXY_CAP, so a PM-set
  # Sarvam cap lives in its own file the dial never touches. Format: SARVAM_PROXY_CAP=<n>. Remove the file to return to 4.
  if [[ -r "$HOME/.claude/state/sarvam-cap.pin" ]]; then
    while IFS== read -r k v; do
      if [[ "$k" == SARVAM_PROXY_CAP && "$v" =~ ^[0-9]+$ ]]; then
        printf '%s' "$v"
        return 0
      fi
    done < "$HOME/.claude/state/sarvam-cap.pin"
  fi
  printf '4'
}

# Daily dial (morning brief, proxy-burn-dial.py --apply) writes the caps here; explicit env still wins. SPARK_PROXY_CAP is read too (Rajiv C0ALZJHGE49 thread 1795355101.961449, ts 1795356430.728759: Spark pool 8): it used to be skipped, so the pool kept its default of 6.
_PROXY_TOTAL_CAP_ENV="${PROXY_AGENT_TOTAL_CAP:-}"
_PA_CLAUDE_ENV_CAP="${CLAUDE_PROXY_CAP:-${PROXY_AGENT_CLAUDE_CAP:-}}"
_PA_SPARK_ENV_CAP="${SPARK_PROXY_CAP:-}"
_PA_QWEN_ENV_CAP="${QWEN_PROXY_CAP:-}"
# Snapshot caller overrides before the loader mutates shell variables. Continuations
# restore these on every admission so file-derived values never become overrides.
_PA_CAP_KEYS='PROXY_AGENT_TOTAL_CAP PROXY_AGENT_CLAUDE_CAP PM_SUBAGENT_CAP CODEX_PROXY_CAP CLAUDE_PROXY_CAP GROK_PROXY_CAP OPENCODE_PROXY_CAP HY4_PROXY_CAP SARVAM_PROXY_CAP SPARK_PROXY_CAP ULTRA_PROXY_CAP DEEPSEEK_DIRECT_PROXY_CAP'
_PA_CAP_OVERRIDES=''
for _pa_key in $_PA_CAP_KEYS; do
  if [[ -n "${!_pa_key:-}" ]]; then
    printf -v _pa_assignment '%s=%q\n' "$_pa_key" "${!_pa_key}"
    _PA_CAP_OVERRIDES+="$_pa_assignment"$'\n'
  fi
done
# One loader for the launcher AND the generated continuation runner (MoP inkling-cap repair, 2026-11-29): the runner is a fresh bash process whose
# unexported cap variables are gone, so a continuation fell back to each pool's hard-coded default (inkling fell back to a hard-coded 2 while the file said 6) and
# refused lanes the launcher had admitted. Explicit env still wins; the first valid file value wins.
# Inkling has no cap of its own (Rajiv D0AMF0XE6TS thread 1795867385.172389, ts 1795917198.039099: "drop inkling. just use spark proxy cap"): it counts against SPARK_PROXY_CAP.
proxy_agent_load_caps_env() {
  local _k _v
  [[ -r "$HOME/.claude/state/proxy-caps.env" ]] || return 0
  while IFS== read -r _k _v; do
    case "$_k" in
      PROXY_AGENT_TOTAL_CAP|PROXY_AGENT_CLAUDE_CAP|PM_SUBAGENT_CAP|CODEX_PROXY_CAP|CLAUDE_PROXY_CAP|GROK_PROXY_CAP|OPENCODE_PROXY_CAP|HY4_PROXY_CAP|SARVAM_PROXY_CAP|SPARK_PROXY_CAP|ULTRA_PROXY_CAP|DEEPSEEK_DIRECT_PROXY_CAP) [[ -z "${!_k:-}" && "$_v" =~ ^[0-9]+$ ]] && printf -v "$_k" %s "$_v";;
      PROXY_BURN_GATE|CODEX_BURN_MODE) [[ -z "${!_k:-}" ]] && printf -v "$_k" %s "$_v";;
    esac
  done < "$HOME/.claude/state/proxy-caps.env"
  return 0
}
proxy_agent_load_caps_env
# Recompute after the shared loader so a non-numeric env cannot block the file, and so the
# default is 2 when neither the env nor the file has a valid cap. Explicit numeric env still wins.
OPENCODE_PROXY_CAP="$(proxy_agent_resolve_opencode_cap "$_OPENCODE_CAP_EXPLICIT")"
SARVAM_PROXY_CAP="$(proxy_agent_resolve_sarvam_cap "$_SARVAM_CAP_EXPLICIT")"
PROXY_BURN_GATE="${PROXY_BURN_GATE:-enforce}"
if [[ "$PROXY_BURN_GATE" != enforce && "$PROXY_BURN_GATE" != shadow ]]; then
  printf 'proxy-burn: invalid mode=%s; using enforce\n' "$PROXY_BURN_GATE" >&2
  PROXY_BURN_GATE=enforce
fi
# Concurrent-Claude cap (Rajiv D0AMF0XE6TS thread 1794624936.567599, ts 1794632685.538419: "yes, cap concurrent claude proxies").
# Counts live proxy claude processes whose --model is a claude-* id; at/over the cap, claude-* tiers are skipped (reason claude_cap).
PROXY_AGENT_CLAUDE_CAP="${PROXY_AGENT_CLAUDE_CAP:-5}"  # lowered 8→5 at 05:48Z; 5→3 at 09:46Z; raised 3→5 at 12:51Z (Rajiv D0AMF0XE6TS thread 1794659684.547559 ts 1794660569.044089: "raise it"; 4 Claude team accounts)
# Only long-running roles participate in either cap (Rajiv ts 1794737134.234539).
proxy_agent_is_capped() {
  case "$1" in hd-planner|hd-builder|hd-proof-qa|pm-hotfix|pm-proof-qa|hd-investigator|superproofer|spark-lab) return 0;; *) return 1;; esac
}
proxy_agent_live_count() {
  python3 -I "$HOME/.claude/scripts/proxy-cap-count.py" "$1" || printf '999\n'
}
# OpenCode Go pool: hy4-flash-free, deepseek-v4.1-flash, glm-5.3 and muse-spark-1.3-contributor share ONE cap (OPENCODE_PROXY_CAP, default 2).
# Membership is the router-equivalent identity (CTO REVISE of ec3729ed, C0ALZJHGE49 thread 1795010687.065819, ts 1795010788.320629): a decorated
# `deepseek-v4.1-flash(high)` is the same pool id as the canonical name. proxy_agent_router_identity is defined just below; bash resolves it at call time.
proxy_agent_is_opencode_id() {
  local id
  id="$(proxy_agent_router_identity "$1")"
  # Local Spark ids share this unmetered-route guard, not the OpenCode Go pool cap.
  case "$id" in hy4-flash-free|deepseek-v4.1-flash|glm-5.3|muse-spark-1.3-contributor|ornith-1.5-35b-a3b|qwen3.8-flash-next|inkling-2-mini|pi/inkling-2-mini) return 0;; *) return 1;; esac
}
# Sarvam Token Factory pool (CLIProxyAPI openai-compat provider "sarvam-tf"): the five aliases below share ONE cap (SARVAM_PROXY_CAP, default 4).
# Paid credits, not a free/trial id: PROXY_AGENT_FREE_TRIAL_IDS is deliberately untouched, so the free-model guard never refuses them.
# Membership is the router-equivalent identity, like the OpenCode pool.
proxy_agent_is_sarvam_id() {
  local id
  id="$(proxy_agent_router_identity "$1")"
  case "$id" in sarvam-glm-5.3|sarvam-deepseek-v4.1-flash|sarvam-105b|sarvam-gemma4|sarvam-kimi-k3) return 0;; *) return 1;; esac
}
# Direct DeepSeek pool (Rajiv 25 Nov directive below): CLIProxyAPI openai-compat provider "deepseek-direct" (prefix `deepseek-direct`, upstream api.deepseek.com, the existing
# DeepSeek API key). The id is `deepseek-direct/<upstream model>`; the upstream serves exactly deepseek-flash (DeepSeek-V4.1-Flash) and deepseek-v4-pro (GET /models, 25 Nov).
# Explicit `--model` only: never in a tier list, never in the burn dial. Balance-metered, so like Sarvam it has no role exemption. Rajiv C0ALZJHGE49 thread
# 1795597777.761599, ts 1795597998.571509: "use direct deepseek for this so that we don't hit caps. is it wired up on proxy agents?"; $25 bench cap ts 1795598139.238639.
# CTO REVISE of 248ae25b (ts 1795600640.261439): paid deepseek-direct/* launches AND continuations are bench-only, behind ONE admission boundary,
# ~/.claude/scripts/deepseek-direct-gate.py: the scope token PROXY_AGENT_DEEPSEEK_DIRECT_SCOPE=bench:<run-id> must match ~/.claude/state/deepseek-direct-bench.json, whose stop
# flag and budget_usd (vs spent_usd + the in-flight spend of the running lanes) refuse the start, and DEEPSEEK_DIRECT_PROXY_CAP (default 8) caps the live lanes. Every start,
# dry run and continuation re-reads all of it under one flock at that moment; nothing is captured at launch time and the launcher no longer counts this pool itself.
# The old emergency ids (deepseek, deepseek-flash, deepseek-flash-4.1) keep their rajiv:<ts> gate below; this prefix is a different identity.
proxy_agent_is_deepseek_direct_id() {
  local id
  id="$(proxy_agent_router_identity "$1")"
  case "$id" in deepseek-direct/*) return 0;; *) return 1;; esac
}
# Kimi K3 is a Provisioned Throughput model at Sarvam: until Sarvam enables it for the organisation every request is HTTP 400 ("not enabled for your
# organisation"), which proxy_agent_sub_usable reports as rc 2 (probe_failed). Left alone that would (a) burn a probe on every launch and (b) close the
# emergency Muse gate for good (proxy_agent_route_exhausted reads rc 2 as "unknown"). So Kimi has an explicit gate:
#   SARVAM_KIMI_ENABLED=0 (env or proxy-caps.env)  Kimi is off.
#   SARVAM_KIMI_ENABLED=1                          Kimi is always tried (a 400 is still not_enabled, never probe_failed).
#   unset / anything else (auto)                   Kimi is tried; a non-200/402/429 answer marks it unavailable for PROXY_AGENT_SARVAM_KIMI_RETRY_S
#                                                  (default 300 s) in the state file, so it comes back on its own once Sarvam enables it.
proxy_agent_sarvam_kimi_state_file() { printf '%s' "${PROXY_AGENT_SARVAM_KIMI_STATE_FILE:-$HOME/.claude/state/proxy-sarvam-kimi-unavailable}"; }
proxy_agent_sarvam_kimi_flag() {
  local k v
  if [[ "${SARVAM_KIMI_ENABLED:-}" == 0 || "${SARVAM_KIMI_ENABLED:-}" == 1 ]]; then printf '%s' "$SARVAM_KIMI_ENABLED"; return 0; fi
  if [[ -r "$HOME/.claude/state/proxy-caps.env" ]]; then
    while IFS== read -r k v; do
      if [[ "$k" == SARVAM_KIMI_ENABLED && ( "$v" == 0 || "$v" == 1 ) ]]; then printf '%s' "$v"; return 0; fi
    done < "$HOME/.claude/state/proxy-caps.env"
  fi
  printf 'auto'
}
# 0 when Kimi is known unavailable right now (skip it), 1 when it may be tried.
proxy_agent_sarvam_kimi_gated() {
  local until="" now
  [[ "$(proxy_agent_sarvam_kimi_flag)" != 0 ]] || return 0
  [[ "$(proxy_agent_sarvam_kimi_flag)" != 1 ]] || return 1
  if [[ -r "$(proxy_agent_sarvam_kimi_state_file)" ]]; then IFS= read -r until < "$(proxy_agent_sarvam_kimi_state_file)" || true; fi
  case "$until" in ''|*[!0-9]*) return 1;; esac
  now="$(date +%s 2>/dev/null || printf '0')"
  [[ "$until" -gt "$now" ]]
}
# Records "Kimi answered something other than 200/402/429" for the retry window. No-op for dry runs and for a forced flag. Atomic; never fails the launch.
proxy_agent_sarvam_kimi_mark_unavailable() {
  [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]] || return 0
  [[ "$(proxy_agent_sarvam_kimi_flag)" == auto ]] || return 0
  local f dir tmp retry="${PROXY_AGENT_SARVAM_KIMI_RETRY_S:-300}"
  case "$retry" in ''|*[!0-9]*) retry=300;; esac
  f="$(proxy_agent_sarvam_kimi_state_file)"; dir="$(dirname "$f")"
  mkdir -p "$dir" 2>/dev/null || return 0
  tmp="$(mktemp "$dir/.sarvam-kimi.XXXXXX" 2>/dev/null)" || return 0
  { printf '%s\n' "$(( $(date +%s) + retry ))" > "$tmp" && mv -f "$tmp" "$f"; } 2>/dev/null || rm -f "$tmp" 2>/dev/null
  return 0
}
# Judgment/diagnosis lanes (PM 22 Nov 00:33 and 00:42 IST: "NEVER delegate debugging/root cause"): P0 lanes and these roles never route to the
# local Inkling model and are exempt from the MoP bulk-read Read guard (scripts/bulk_read_guard.py reads BULK_READ_EXEMPT and PROXY_AGENT_TYPE).
proxy_agent_is_judgment_lane() {
  [[ -n "${PA_P0_REF:-}" ]] && return 0  # P0 identity only (see the P0 note near the top): a P0 is a judgment lane, it gets no cap bypass
  [[ " ci-repair-agent e2e-failure-investigator hd-investigator customer-artifact-investigator pm-admission-reviewer hd-planner " == *" ${TYPE:-} "* ]]
}
# Muse Spark Contributor trains on prompts: last-resort emergency entry (Rajiv D0AMF0XE6TS thread 1794926930.078169, ts 1794929496.349809).
proxy_agent_is_emergency_muse() {
  [[ "$(proxy_agent_router_identity "$1")" == muse-spark-1.3-contributor ]]
}
# Free-model guard (Rajiv DM D0AMF0XE6TS ts 1794984605.382609, "yes", to: block free/trial OpenCode models (hy4-flash-free,
# muse-spark-1.3-contributor) for agents that read customer content or write prod). Trigger 2026-11-18: customer-data and prod-write
# launches landed on unvetted free models. Only these two ids; deepseek-v4.1-flash and glm-5.3 are not part of that decision.
# ROUTER-EQUIVALENT IDENTITY (CTO REVISE of 3003f414, C0ALZJHGE49 thread 1794985651.254889, ts 1794989163.540309): the literal-id checks above were
# bypassable by a decorated name. CLIProxyAPI 8.0.50 strips a supported reasoning suffix `model(value)` and resolves the provider from the BASE
# model, so `hy4-flash-free(high)` passed a literal compare yet routed to the restricted upstream; resolve_model passes any unrecognized string
# through unchanged, so the launch carried it verbatim. The deny therefore runs on the identity the router derives: lowercase, cut at the first
# `(` (router thinking suffix) or `[` (Claude Code context suffix such as [1m]), trim whitespace. Deliberately a SUPERSET of the router's own
# parse (cuts at the FIRST bracket, case-folds, trims unicode space): this is a deny-side check, so over-matching only refuses more, and no
# permitted id contains `(` or `[`, so a permitted model's identity is its own name and its original argument still flows to --model unchanged.
# Plain ids (the common path, every tier-list entry) skip the interpreter.
proxy_agent_router_identity() {
  case "$1" in
    ''|*[!a-z0-9._-]*) ;;
    *) printf '%s' "$1"; return 0;;
  esac
  python3 -I -c 'import re, sys; print(re.split(r"[(\[]", sys.argv[1].lower(), 1)[0].strip(), end="")' "$1" 2>/dev/null && return 0
  # No interpreter: ASCII-only sed fallback (same cut), never an empty pass-through of the raw string.
  printf '%s' "$1" | tr '\n\r\t' '   ' | tr '[:upper:]' '[:lower:]' | sed -E 's/[([].*$//; s/^[[:space:]]+//; s/[[:space:]]+$//'
}
# The two restricted upstreams and the router aliases that resolve to them (cliproxyapi.conf openai-compatibility `opencode-go`: alias
# `hy4-flash` -> hy4-flash-free, alias `opencode-go-muse-spark-1.3-contributor` -> muse-spark-1.3-contributor). An alias is the same restricted
# model under another name, so it is the same unconditional denial. Single source: the guard, the tier pick and the generated continuation
# all read this list.
PROXY_AGENT_FREE_TRIAL_IDS="hy4-flash-free hy4-flash muse-spark-1.3-contributor opencode-go-muse-spark-1.3-contributor"
proxy_agent_is_free_trial_id() {
  local _id
  for _id in $PROXY_AGENT_FREE_TRIAL_IDS; do [[ "$1" == "$_id" ]] && return 0; done
  return 1
}
# UNCONDITIONAL (CTO REVISE of 970d140 / 9ea1b9b, C0ALZJHGE49 thread 1794985651.254889, ts 1794987952.900739: grant eligibility only from an
# existing restricted execution profile whose authority covers the actual inputs, tools and deployment through resume and continuation;
# "if that authority cannot be established, leave the two IDs ineligible"). No such profile exists: a caller-declared --data-scope, a brief
# or role check, a QA replay mode and a recorded verdict are all assertions that do not bind what the launched tools can read or write.
# So hy4-flash-free and muse-spark-1.3-contributor are never eligible for ANY launch, resume or continuation: there is no allow path, no
# declaration, no sidecar and no env that lifts it. Callers use a vetted model. Only the two ids are covered; deepseek-v4.1-flash, glm-5.3,
# the caps, the Muse emergency gate and every paid route are untouched. Refused in three places: the tier pick (falls to the next tier
# model, before the emergency gate and before `last` is set), the resolved primary (raw --model, and --resume which requires an explicit
# model), and the auto-continuation block of the generated run.sh.
proxy_agent_free_guard_refuses() {
  local _ident
  _ident="$(proxy_agent_router_identity "$1")"
  proxy_agent_is_free_trial_id "$_ident" || return 1
  # Narrow allow (Rajiv D0AMF0XE6TS thread 1795104790.271149, ts 1795104956.054309: "enable it for all builders/provers. they don't
  # touch customer data"): hy4-flash identities only, only for the RESOLVED builder/prover types. Muse and every other type stay denied.
  case "$_ident" in
    hy4-flash-free) [[ "$1" == "hy4-flash-free" ]] && case "${TYPE:-}" in hd-builder|hd-proof-qa|superproofer) return 1;; esac;;  # superproofer added per Rajiv C0ALZJHGE49 thread 1795401234.420199, ts 1795439495.782499 ("remove the guard and try again", for the Tinker rebuild). Other types (customer-artifact investigators/reviewers that read prod transcripts) stay denied.  # exact canonical id only: the hy4-flash alias and decorated forms are not OpenCode-pool counted (CTO REVISE ts 1795105173.231299), so they stay denied
  esac
  return 0
}
# Unresolved automatic selection (CTO REVISE of c901e33 / f1a7f8a, C0ALZJHGE49 thread 1794985651.254889, ts 1794991405.296039). Only the LITERAL
# `auto` is a tier request in proxy_agent_select; a decorated `auto(high)` / `AUTO` / `auto[1m]` falls through to RAW and reaches the router
# verbatim, and CLIProxyAPI 8.0.50 derives the base identity `auto` before resolving it and may pick ANY registered model (including the two
# restricted ones), so the free-model deny above, which sees only the identity `auto`, never fires. A resolved primary is a concrete model:
# literal `auto` was replaced by the tier pick before the primary guard, so an `auto` identity here (fresh launch, --resume --model, or a
# generated continuation) is always an unvetted router choice and is refused.
proxy_agent_is_unresolved_auto() {
  [[ "$(proxy_agent_router_identity "$1")" == auto ]]
}
# Type -> level table: the ONE place a role gets its model level (Rajiv C0ALZJHGE49 thread 1795351517.305319: ts 1795354409.166279 levels and types, ts 1795355545.905379 final mapping;
# principle ts 1795353913.416459: "stronger models should drive weaker ones. so planning should be on top tier, build/proover on mid/low"). Anything not listed is MID.
# A role leaves its level only on an explicit escalation (--rung 2+, --model opus / sol), never by default and never because its own level is full.
# LOW = the LIGHT lanes: the same set that may run in the sandbox fence (Rajiv 24 Nov: D0AMF0XE6TS thread 1795469138.551439, ts 1795483655.065659 "lets just keep it only for light work";
# C0ALZJHGE49 thread 1795481047.444089, ts 1795484559.513619 "drop the 23 Nov burn directive. ornith keeps stalling. only give with light workload. uses sandbox only for light workload as well.").
# Light = disk/file cleanup and deletion (cleanup-pr-runner), triage (pm-triage-agent, pm-backlog-promoter alias) and the heartbeat/digest brief of the generic claude type.
# Ornith (Spark) is listed ONLY in the LOW tier (proxy_agent_tier_models), so only these lanes ever get it. Judgment/read-only investigators (customer-artifact-investigator,
# e2e-failure-investigator) start on Claude anyway (proxy_agent_is_judgment_lane) and stay MID.
proxy_agent_type_level() {
  local _first=""
  case "$1" in
    hd-planner|hd-investigator|pm-admission-reviewer|*-reviewer|explore-issue-agent|growth|donna-influencer|marketing-site-builder|blog-post-builder|spark-lab) printf '%s' TOP;;
    cleanup-pr-runner|pm-triage-agent|pm-backlog-promoter) printf '%s' LOW;;
    claude)
      # The heartbeat/digest brief is light ops work (same first-line test as proxy_agent_cap_exempt); every other generic claude brief stays MID.
      if [[ -r "${ROLE_BRIEF:-}" ]]; then IFS= read -r _first < "$ROLE_BRIEF" || true; fi
      if [[ "$_first" =~ ^MODE:[[:space:]]*(heartbeat|digest)($|[[:space:]]) ]]; then printf '%s' LOW; else printf '%s' MID; fi;;
    hd-builder|hd-proof-qa|remote-test-runner|remote-qa-runner|ci-repair-agent|customer-artifact-investigator|e2e-failure-investigator|mop-main-repair|autoscaler-main-repair|pm-ops-tooling|main-red-skip|superproofer) printf '%s' MID;;
    *) printf '%s' MID;;
  esac
}
# The three levels, escalation order LOW -> MID -> TOP. This is the single source of the level lists: the picker and the emergency eligibility check
# (proxy_agent_emergency_open) both read it. Prints the model ids, no-Codex flag applied.
# The first id not capped, cooled, burn-refused or health-gated wins; a level that has none REFUSES (rc 75, the PM queues the launch) and never borrows from the level above.
# Order by pool (Rajiv C0ALZJHGE49 thread 1795311834.216809, ts 1795315175.684789: "spark -> opencode -> claude proxy -> codex proxy"):
#   TOP  Sonnet -> Fable -> Sol -> Sarvam Kimi -> Grok, with Opus reserved for eligible primary builders. Grok is balance-metered; a 402 cools it.
#        Rajiv 23 Nov 00:19 "Kimi should be top tier": Sarvam Kimi K3 is second, behind its availability gate proxy_agent_sarvam_kimi_gated until Sarvam enables the Provisioned Throughput model)
#   MID  ... after the OpenCode ids come the Sarvam serverless ids sarvam-glm-5.3 / sarvam-deepseek-v4.1-flash / sarvam-105b / sarvam-gemma4 (own cap SARVAM_PROXY_CAP, default 4; the start rotates per launch, proxy_agent_sarvam_rotate)
#   MID  OpenCode Go deepseek-v4.1-flash / glm-5.3 / hy4-flash-free (the start rotates per launch, proxy_agent_opencode_rotate; hy4 stays behind the
#        free-model guard, so only hd-builder / hd-proof-qa take it; glm-5.3 per Rajiv D0AMF0XE6TS thread 1795327362.644159, ts 1795327535.503889) -> claude-sonnet-5-5 -> gpt-6.1-terra
#        NO ornith: 24 Nov (C0ALZJHGE49 thread 1795481047.444089, ts 1795484559.513619) removed Spark from MID; "ornith keeps stalling. only give with light workload."
#   LOW  ornith-1.5-35b-a3b -> Sarvam -> gpt-6-luna -> claude-haiku-5-5 (the ONLY tier that lists ornith, and only light lanes may take it: see proxy_agent_type_level)
# Every level ends with the emergency-only Muse Spark entry (proxy_agent_is_emergency_muse). The old tier names (LIGHT, PLAN, BUILD1-3, PROOF1-2, REVIEW) are retired.
proxy_agent_tier_models() {
  local models _m _kept=""
  case "$1" in
    LOW) models="inkling-2-mini ornith-1.5-35b-a3b sarvam-glm-5.3 sarvam-deepseek-v4.1-flash sarvam-105b sarvam-gemma4 gpt-6-luna claude-haiku-5-5";;  # inkling-2-mini FIRST for light lanes (Rajiv D0AMF0XE6TS thread 1795763208.280539, ts 1795767932.789039); re-enabled 14:18 IST after proxy-tool-inkfix (--strict-mcp-config) proved multi-turn lanes; earns heavier stages only at >=70% over >=20 lanes
    MID) models="inkling-2-mini hy4-flash-free claude-sonnet-5-5 ultra/claude-sonnet-5-5 gpt-6.1-terra";;  # inkling-2-mini FIRST in MID (Rajiv C0ALZJHGE49 thread 1795783481.695039, ts 1795783781.604859 "add inkling to the mid tier as well. maximise it's use")  # OpenCode Go weekly 62% at 1.87 vs 0.28 %/h budget: paid OpenCode ids (glm, deepseek, muse) out of MID until the Mon 30 Nov 05:30 IST reset (Rajiv D0AMF0XE6TS thread 1795513877.716279, ts 1795515247.892709 "ok"); was: glm-5.3 deepseek-v4.1-flash hy4-flash-free claude-sonnet-5-5 gpt-6.1-terra muse-spark-1.3-contributor;  # Sarvam moved to LOW only (Rajiv ts 1795420232.692599); ornith LOW only (Rajiv ts 1795484559.513619, 24 Nov)
    TOP) models="claude-sonnet-5-5 ultra/claude-sonnet-5-5 claude-fable-5-2 gpt-6.2-sol sarvam-kimi-k3 grok-4.7 muse-spark-1.3-contributor";;  # Opus is added only for eligible primary builder picks below.
    *) return 1;;
  esac
  # No Codex for proxies (Rajiv ts 1794834402.077499): drop gpt-* from every rung while the flag file exists.
  if [[ -e "$HOME/.claude/state/proxy-no-codex" ]]; then
    for _m in $models; do [[ "$_m" == gpt-* ]] || _kept="${_kept:+$_kept }$_m"; done
    models="$_kept"
  fi
  # Ornith (Spark) is LIGHT-lane only (Rajiv 24 Nov, C0ALZJHGE49 thread 1795481047.444089, ts 1795484559.513619: "ornith keeps stalling. only give with light workload."; supersedes the
  # 21 Nov ops-only exclusion list, D0AMF0XE6TS thread 1795447123.664959, ts 1795447582.126499). It is no longer in MID or TOP, so this strip covers the one remaining leak: a heavy
  # lane (builder, prover, planner, investigator, admission, ...) that escalates DOWN with an explicit `--model luna|haiku` would otherwise land on the LOW list's ornith first.
  # A lane keeps it only when its own level is LOW (proxy_agent_type_level: cleanup, triage, heartbeat/digest). The 21 Nov list is a subset of this rule.
  if [[ "$(proxy_agent_type_level "${TYPE:-}")" != LOW ]]; then
    _kept=""; for _m in $models; do case "$_m" in ornith-1.5-35b-a3b|qwen3.8-flash-next) ;; *) _kept="${_kept:+$_kept }$_m";; esac; done
    models="$_kept"
  fi
  # Inkling (local Spark, vLLM --max-num-seqs 16 since 28 Nov, was 2; Rajiv C0ALZJHGE49 thread 1795597777.761599, ts 1795741969.632649): kept only for FENCED
  # (PROXY_AGENT_SANDBOX=1) light-work lanes: LOW types (triage, cleanup, heartbeat/digest) and read-only investigators. Unfenced lanes stay
  # GPT/Claude only (Rajiv ts 1795072640.767149) until Rajiv approves Inkling there. The judgment guard in pick_tier still drops it for its own types.
  if ! proxy_agent_inkling_eligible; then
    _kept=""; for _m in $models; do [[ "$_m" == inkling-2-mini ]] || _kept="${_kept:+$_kept }$_m"; done
    models="$_kept"
  fi
  printf '%s\n' "$models"
}
# Single eligibility predicate for both tier and raw Inkling selections.
proxy_agent_inkling_eligible() {
  # Rajiv-approved per-lane override (C0ALZJHGE49 thread 1795708051.426209, ts 1795849435.386649 "can we put it on tess?"): any type may run on Inkling/Tess.
  [[ "${PROXY_AGENT_INKLING_TYPE_OK:-}" =~ ^rajiv:[0-9]+\.[0-9]+$ ]] && { printf 'proxy-agent: INKLING_TYPE_OVERRIDE %s type=%s\n' "$PROXY_AGENT_INKLING_TYPE_OK" "$TYPE" >&2; return 0; }
  # Unfenced allowed (Rajiv D0AMF0XE6TS thread 1795778423.893189, ts 1795784407.240529 "yes to unfenced allow"): MID builder/QA too; pool cap stays 2.
  proxy_agent_is_judgment_lane && return 1
  [[ "$(proxy_agent_type_level "$TYPE")" == LOW ]] && return 0
  case "$TYPE" in docx-artifact-forensics|issue-contract-auditor|hd-builder|hd-proof-qa|remote-qa-runner) return 0;; *) return 1;; esac  # remote-qa-runner: Rajiv D0AMF0XE6TS thread 1795867385.172389 ts 1795918293.443859 "approved" (24h Inkling trial)
}

proxy_agent_unfenced_eligible() {
  [[ "${PROXY_AGENT_SANDBOX:-1}" != 0 ]] && return 0
  case "$1" in
    gpt-*|claude-*|ultra/claude-*) return 0;;
    hy4-flash-free) case "$TYPE" in hd-builder|hd-proof-qa) return 0;; esac;;
    pi/inkling-2-mini) case "$TYPE" in hd-builder|hd-proof-qa|remote-qa-runner) return 0;; esac;;  # pi harness: heavy types run unfenced (fence_policy refuses them fenced)
    inkling-2-mini) return 0;;  # local Spark; Rajiv ts 1795784407.240529 "yes to unfenced allow" (type gate in proxy_agent_inkling_eligible)
  esac
  return 1
}

proxy_agent_codex_p0_only() {
  [[ "$1" == gpt-* && "${CODEX_BURN_MODE:-}" == p0-only ]] || return 1
  [[ -z "${PA_P0_REF:-}" && ! "${PROXY_AGENT_CAP_OVERRIDE:-}" =~ ^rajiv:[0-9]+\.[0-9]+$ ]]
}

# Emergency Muse gate (CTO REVISE 2026-11-17, C0ALZJHGE49 thread 1794931098.013929, ts 1794932145.795929): Muse is emergency-only
# across EVERY route, not merely last within one rung.
# 0 when route $1 is KNOWN unusable right now: refused by the burn gate (capped roles, enforce mode), at its own pool cap, or in a
# 402/429 cooldown (recorded, or a fresh probe answer). 1 when it is usable OR unknown: a probe failure or the operator's
# no-subscription switch never proves exhaustion.
proxy_agent_route_exhausted() {
  local id="$1" rc
  [[ "${PROXY_AGENT_NO_SUBSCRIPTION:-0}" != 1 ]] || return 1
  # Kimi gated off (Sarvam has not enabled it): known unavailable, so it must not hold the emergency Muse gate closed as an "unknown" route.
  if [[ "$id" == sarvam-kimi-k3 ]] && proxy_agent_sarvam_kimi_gated; then return 0; fi
  if proxy_agent_burn_refused "$id"; then return 0; fi
  if proxy_agent_pool_blocked "$id"; then return 0; fi
  if proxy_agent_sub_usable "$id"; then return 1; else rc=$?; fi
  # A Kimi answer other than 200/402/429 is the Provisioned Throughput 400: not enabled, i.e. known unavailable (not "unknown").
  if [[ "$id" == sarvam-kimi-k3 && "$rc" == 2 ]]; then proxy_agent_sarvam_kimi_mark_unavailable; return 0; fi
  [[ "$rc" == 1 ]]
}
# 0 when Muse may be used: EVERY eligible non-emergency route in EVERY tier list (Claude, Grok, Codex and the other OpenCode ids,
# not only the rung being resolved) is known exhausted. The first route that is usable or unknown closes the gate and is named in
# PA_EMERGENCY_BLOCKER. The verdict is computed once per launch and shared by the tier pick and the final-primary guard.
PA_EMERGENCY_VERDICT=""
PA_EMERGENCY_BLOCKER=""
proxy_agent_emergency_open() {
  local tier id seen=" "
  if [[ -n "${PA_EMERGENCY_VERDICT:-}" ]]; then
    [[ "$PA_EMERGENCY_VERDICT" == open ]] && return 0 || return 1
  fi
  for tier in LOW MID TOP; do
    for id in $(proxy_agent_tier_models "$tier"); do
      proxy_agent_is_emergency_muse "$id" && continue
      case "$seen" in *" $id "*) continue;; esac
      seen="$seen$id "
      if ! proxy_agent_route_exhausted "$id"; then
        PA_EMERGENCY_VERDICT=closed
        PA_EMERGENCY_BLOCKER="$id"
        return 1
      fi
    done
  done
  PA_EMERGENCY_VERDICT=open
  return 0
}
# OpenCode Go round-robin (Rajiv C0ALZJHGE49 thread 1795351517.305319: "we should rotate the models each time"; PM relay 22 Nov 21:44 IST: "why OpenCode is still all DeepSeek").
# The tier lists put deepseek-v4.1-flash first among the OpenCode ids, so every launch landed on DeepSeek and glm-5.3 / hy4-flash-free never ran.
# The ring below is the canonical order. Each real (non-dry-run, non-nested) pick of a ring id records itself in the rotation file; the next pick starts on the
# ring id AFTER it. The rotation only reorders which ring id sits in which of the ring-id SLOTS of the tier list: ornith, Claude and Codex ids keep their
# places, and the pick loop still skips a cooled, pool-capped, burn-refused or free-model-guarded id, so a skipped id never stalls the ring. A dry run reads
# the file but never writes it. Concurrent launches can read the same cursor (the write is atomic, the read-modify-write is not): at worst two launches share a start.
PROXY_AGENT_OPENCODE_RING="glm-5.3"  # Rajiv 24 Nov ts 1795486375.339929: GLM-5.3 first (50x) instead of rotating onto DeepSeek V4.1 Flash (10x); DeepSeek/hy4 stay as tier fallbacks
proxy_agent_opencode_rotation_file() { printf '%s' "${PROXY_AGENT_OPENCODE_ROTATION_FILE:-$HOME/.claude/state/proxy-opencode-rotation}"; }
# Prints $1 (space-separated tier models) with its ring ids rotated to start after the last recorded pick. Fewer than two ring ids present: unchanged.
proxy_agent_opencode_rotate() {
  local models="$1" f last="" _m _r start=0 i=0 n=0 ring_order="" out="" taken=0
  local -a ring present
  ring=($PROXY_AGENT_OPENCODE_RING)
  f="$(proxy_agent_opencode_rotation_file)"
  if [[ -r "$f" ]]; then IFS= read -r last < "$f" || true; fi
  for _r in "${ring[@]}"; do
    if [[ "$_r" == "$last" ]]; then start=$(( (i + 1) % ${#ring[@]} )); fi
    i=$((i + 1))
  done
  for (( i = 0; i < ${#ring[@]}; i++ )); do ring_order="${ring_order:+$ring_order }${ring[$(( (start + i) % ${#ring[@]} ))]}"; done
  present=()
  for _r in $ring_order; do
    case " $models " in *" $_r "*) present+=("$_r"); n=$((n + 1));; esac
  done
  if [[ "$n" -lt 2 ]]; then printf '%s\n' "$models"; return 0; fi
  for _m in $models; do
    case " $PROXY_AGENT_OPENCODE_RING " in
      *" $_m "*) out="${out:+$out }${present[$taken]}"; taken=$((taken + 1));;
      *) out="${out:+$out }$_m";;
    esac
  done
  printf '%s\n' "$out"
}
# Records a picked ring id as the rotation cursor. No-op for non-ring ids and for dry runs. Atomic replace; never fails the launch.
proxy_agent_opencode_record() {
  [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]] || return 0
  case " $PROXY_AGENT_OPENCODE_RING " in *" $1 "*) ;; *) return 0;; esac
  local f dir tmp
  f="$(proxy_agent_opencode_rotation_file)"; dir="$(dirname "$f")"
  mkdir -p "$dir" 2>/dev/null || return 0
  tmp="$(mktemp "$dir/.opencode-rotation.XXXXXX" 2>/dev/null)" || return 0
  { printf '%s\n' "$1" > "$tmp" && mv -f "$tmp" "$f"; } 2>/dev/null || rm -f "$tmp" 2>/dev/null
  return 0
}
# Sarvam round-robin: same mechanism as the OpenCode ring above (own cursor file, own ring). The ring holds only the four serverless ids that sit in MID;
# sarvam-kimi-k3 is pinned in TOP behind its availability gate and never rotates. $1 ring (space separated), $2 cursor file, $3 tier models.
proxy_agent_ring_rotate() {
  local ring_str="$1" f="$2" models="$3" last="" _m _r start=0 i=0 n=0 ring_order="" out="" taken=0
  local -a ring present
  ring=($ring_str)
  if [[ -r "$f" ]]; then IFS= read -r last < "$f" || true; fi
  for _r in "${ring[@]}"; do
    if [[ "$_r" == "$last" ]]; then start=$(( (i + 1) % ${#ring[@]} )); fi
    i=$((i + 1))
  done
  for (( i = 0; i < ${#ring[@]}; i++ )); do ring_order="${ring_order:+$ring_order }${ring[$(( (start + i) % ${#ring[@]} ))]}"; done
  present=()
  for _r in $ring_order; do
    case " $models " in *" $_r "*) present+=("$_r"); n=$((n + 1));; esac
  done
  if [[ "$n" -lt 2 ]]; then printf '%s\n' "$models"; return 0; fi
  for _m in $models; do
    case " $ring_str " in
      *" $_m "*) out="${out:+$out }${present[$taken]}"; taken=$((taken + 1));;
      *) out="${out:+$out }$_m";;
    esac
  done
  printf '%s\n' "$out"
}
PROXY_AGENT_SARVAM_RING="sarvam-glm-5.3 sarvam-deepseek-v4.1-flash sarvam-105b sarvam-gemma4"
proxy_agent_sarvam_rotation_file() { printf '%s' "${PROXY_AGENT_SARVAM_ROTATION_FILE:-$HOME/.claude/state/proxy-sarvam-rotation}"; }
proxy_agent_sarvam_rotate() { proxy_agent_ring_rotate "$PROXY_AGENT_SARVAM_RING" "$(proxy_agent_sarvam_rotation_file)" "$1"; }
# Records a picked Sarvam ring id as the cursor. No-op for non-ring ids (Kimi included) and for dry runs.
proxy_agent_sarvam_record() {
  [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]] || return 0
  case " $PROXY_AGENT_SARVAM_RING " in *" $1 "*) ;; *) return 0;; esac
  local f dir tmp
  f="$(proxy_agent_sarvam_rotation_file)"; dir="$(dirname "$f")"
  mkdir -p "$dir" 2>/dev/null || return 0
  tmp="$(mktemp "$dir/.sarvam-rotation.XXXXXX" 2>/dev/null)" || return 0
  { printf '%s\n' "$1" > "$tmp" && mv -f "$tmp" "$f"; } 2>/dev/null || rm -f "$tmp" 2>/dev/null
  return 0
}
proxy_agent_is_opus_id() {
  case "$1" in claude-opus-5-5|ultra/claude-opus-5-5) return 0;; *) return 1;; esac
}

# Rajiv ts 1796025210.007199 and PM clarification: Opus is for P0/P1 lockout implementation.
# Use explicit brief metadata, not mentions in prose. A resumed lane uses its original brief.
proxy_agent_opus_eligible() {
  local brief="${PROXY_RESUME_ORIGINAL:-${ROLE_BRIEF:-}}"
  [[ "$TYPE" == hd-builder && -r "$brief" ]] || return 1
  grep -Eiq '^[[:space:]]*WORKSTREAM:[[:space:]]*lockout[[:space:]]*$' "$brief" || return 1
  [[ -n "${PA_P0_REF:-}" ]] || grep -Eiq '^[[:space:]]*PRIORITY:[[:space:]]*P[01][[:space:]]*$' "$brief"
}

proxy_agent_opus_room() {
  local live
  live="$(proxy_agent_pool_live opus)" && [[ "$live" =~ ^[0-9]+$ && "$live" -lt 2 ]]
}

# Picks the first usable model of a tier into PICK_MODEL. Second argument "nested" is used for the Haiku/Sonnet/Opus alias picks:
# those aliases are exported to the child, and an OpenCode id there would run uncounted by OPENCODE_PROXY_CAP (the live count sees
# only the child's primary --model), so nested picks stay on the existing approved Claude/Grok/Codex routes and never use the pool.
proxy_agent_pick_tier() {
  local tier="$1" nested="${2:-}" id skipped="" last="" models rc emergency_ok=1 gate _m _pref _kept="" _blk=1 _unf_refusal="" _fb_why=""
  models="$(proxy_agent_tier_models "$tier")" || return 1
  if [[ "$nested" == nested ]]; then
    # ultra/* never rides a nested alias either (25 Nov): the cap counter sees primary `claude -p --model ultra/...` processes only, so a nested child on the Ultra credential would burn it uncounted.
    for _m in $models; do proxy_agent_is_opencode_id "$_m" || proxy_agent_is_sarvam_id "$_m" || [[ "$_m" == ultra/* ]] || _kept="${_kept:+$_kept }$_m"; done
    models="$_kept"
  fi
  # Only proof and admission get the new preference; other judgment roles keep
  # their existing relative order, minus the reserved Opus route.
  local preferred="claude-fable-5-2 claude-sonnet-5-5 ultra/claude-sonnet-5-5 gpt-6.1-terra gpt-6.2-sol sarvam-kimi-k3 grok-4.7"
  case "${TYPE:-}" in
    hd-proof-qa|pm-admission-reviewer)
      preferred="claude-sonnet-5-5 ultra/claude-sonnet-5-5 gpt-6.2-sol gpt-6.1-terra claude-fable-5-2 sarvam-kimi-k3 grok-4.7";;
  esac
  if proxy_agent_is_judgment_lane || [[ "${TYPE:-}" == hd-proof-qa ]]; then
    _kept=""
    for _pref in $preferred; do
      for _m in $models; do [[ "$_m" == "$_pref" ]] && _kept="${_kept:+$_kept }$_m"; done
    done
    for _m in $models; do
      case "$_m" in ornith-1.5-35b-a3b|qwen3.8-flash-next|inkling-2-mini|gpt-6-luna|grok-4.7|sarvam-kimi-k3|claude-fable-5-2|claude-sonnet-5-5|ultra/claude-sonnet-5-5|gpt-6.1-terra|gpt-6.2-sol) continue;; esac
      _kept="${_kept:+$_kept }$_m"
    done
    models="$_kept"
  fi
  # Opus is never exported as a nested alias: the subcap counts primary lane processes.
  if [[ "$nested" != nested && "$tier" != LOW ]] && proxy_agent_opus_eligible; then
    _kept="claude-opus-5-5 claude-sonnet-5-5"
    for _m in $models; do [[ "$_m" == claude-sonnet-5-5 ]] || _kept="$_kept $_m"; done
    models="$_kept"
  fi
  # OpenCode ids rotate per launch (see proxy_agent_opencode_rotate). Nested alias picks never contain them.
  if [[ "$nested" != nested ]]; then models="$(proxy_agent_opencode_rotate "$models")"; models="$(proxy_agent_sarvam_rotate "$models")"; fi
  for id in $models; do
    if proxy_agent_is_opus_id "$id" && ! proxy_agent_opus_room; then
      skipped="${skipped:+$skipped,}$id:opus_cap"
      continue
    fi
    # Unfenced model restriction (launch-agent skill; Rajiv D0AMF0XE6TS thread 1795072506.667829, ts 1795072640.767149 "restrict nonfenced models to gpt and claude
    # models"): PROXY_AGENT_SANDBOX=0 walks only GPT/Claude ids (nested aliases too: they run in the same unfenced child). 26 Nov 21:00-21:47Z four unfenced lanes
    # fell through to grok-4.7 and a triage lane to Sarvam. First in the loop, before `last` is set, so an ineligible id is never the fallback pick either.
    # Eligible: gpt-*, claude-*, ultra/claude-*, and the exact hy4-flash-free id for hd-builder/hd-proof-qa only (free window, ts 1795104956.054309 / 1795106112.425109).
    if [[ "$nested" != nested && " ${PA_FALLTHROUGH_SKIP:-} " == *" $id "* ]]; then continue; fi
    if ! proxy_agent_unfenced_eligible "$id"; then
      skipped="${skipped:+$skipped,}$id:unfenced_ineligible"
      [[ "$nested" == nested ]] || printf 'proxy-agent: unfenced_ineligible skip model=%s (PROXY_AGENT_SANDBOX=0: GPT/Claude only)\n' "$id" >&2
      continue
    fi
    # Free-model guard (unconditional): before the emergency gate and before `last` is set, so a refused id can never become the fallback pick.
    if proxy_agent_free_guard_refuses "$id"; then
      skipped="${skipped:+$skipped,}$id:free_model_guard"
      printf 'proxy-agent: REFUSED free-model guard model=%s type=%s (free/trial ids are unconditionally ineligible; trying the next tier model)\n' "$id" "${TYPE:-}" >&2
      continue
    fi
    if proxy_agent_codex_p0_only "$id"; then
      skipped="${skipped:+$skipped,}$id:codex_p0_only"
      continue
    fi
    # Kimi availability gate (see proxy_agent_sarvam_kimi_gated): before `last` is set, so a not-enabled Kimi is never the fallback pick, and it
    # does not set emergency_ok=0 (a known-unavailable route is not an unknown one).
    if [[ "$id" == sarvam-kimi-k3 ]] && proxy_agent_sarvam_kimi_gated; then
      skipped="${skipped:+$skipped,}$id:not_enabled"
      printf 'proxy-agent: not_enabled skip model=%s (Sarvam has not enabled Kimi K3 for the organisation, or SARVAM_KIMI_ENABLED=0)\n' "$id" >&2
      continue
    fi
    # Local Spark health gate: /metrics carries the served model's quoted name without the credentials required by /v1/models.
    # During the Ornith alias transition vLLM reports only its first name, which may still be the legacy Qwen id.
    # Inkling: GET /v1/models must list inkling-2-mini; a miss is REFUSED (counted in skipped) and the next tier entry is tried.
    # Skip these early health probes for disabled pools; normal cap accounting still runs below.
    if [[ "$id" == inkling-2-mini ]] && ! proxy_agent_pool_blocked "$id" off-only; then
      _ink_rc=0; proxy_agent_inkling_served || _ink_rc=$?
      if [[ "$_ink_rc" != 0 ]]; then
        _ink_why=host_down; [[ "$_ink_rc" == 2 ]] && _ink_why=model_not_served
        skipped="${skipped:+$skipped,}$id:$_ink_why"
        printf 'proxy-agent: REFUSED inkling health model=%s reason=%s (relay /v1/models does not list it; trying the next tier model)\n' "$id" "$_ink_why" >&2
        continue
      fi
    fi
    if [[ "$id" == ornith-1.5-35b-a3b || "$id" == qwen3.8-flash-next ]] && ! proxy_agent_pool_blocked "$id" off-only; then
      _spark_url="${QWEN_HEALTH_URL:-http://192.168.68.114:18120/metrics}"
      # ONE retry before declaring the host down: the LAN occasionally drops a single probe under load (measured 4/20 then 0/80 on the same
      # endpoint minutes apart), and a spurious host_down silently routes the lane to a PAID model, which is the exact cost this tier exists to
      # avoid. Worst case is 2 x 3 s for a genuinely dead host, and a real outage still fails both attempts.
      _spark_ids="$(curl -s -m 3 --fail "$_spark_url" 2>/dev/null)" || { sleep 0.4; _spark_ids="$(curl -s -m 3 --fail "$_spark_url" 2>/dev/null)"; }
      if [[ -z "$_spark_ids" ]]; then
        skipped="${skipped:+$skipped,}$id:host_down"
        printf 'proxy-agent: host_down skip model=%s (local Spark /metrics did not answer in 3s, twice)\n' "$id" >&2
        continue
      fi
      # Keep the exact token match; only Ornith can use the legacy Qwen metric as evidence for its alias.
      if [[ "$_spark_ids" != *"\"$id\""* ]] &&
         ! [[ "$id" == ornith-1.5-35b-a3b && "$_spark_ids" == *'"qwen3.8-flash-next"'* ]]; then
        skipped="${skipped:+$skipped,}$id:model_not_served"
        printf 'proxy-agent: model_not_served skip model=%s (local Spark /metrics answered but does not list %s)\n' "$id" "$id" >&2
        continue
      fi
      unset _spark_url _spark_ids
    fi
    # A RECORDED cooldown excludes the id from the walk BEFORE `last` is set and before the P0-armed pool check (CTO REVISE of 38ddb083, ts 1795923971.585069): `last` must never be a
    # cooled id, or the fallback below could hand it to a nested alias (which has no primary guard), and a full but cooled pool must never preempt an incumbent and then be skipped anyway.
    if proxy_agent_in_cooldown "$id"; then
      skipped="${skipped:+$skipped,}$id"
      continue
    fi
    if proxy_agent_is_emergency_muse "$id"; then
      # Emergency only. Rung-local: an earlier probe failure in this rung is unknown, not exhausted. Global: every eligible
      # non-emergency route in every tier list must also be capped, burn-refused or cooled (proxy_agent_emergency_open).
      # The fallback_last pick below never lands on Muse.
      gate=""
      if [[ "$emergency_ok" != 1 ]]; then gate=rung_probe_failed
      elif ! proxy_agent_emergency_open; then gate="${PA_EMERGENCY_BLOCKER:-unknown}"; fi
      if [[ -n "$gate" ]]; then
        skipped="${skipped:+$skipped,}$id:emergency_gate"
        printf 'proxy-agent: emergency_gate skip model=%s blocker=%s\n' "$id" "$gate" >&2
        continue
      fi
    else
      last="$id"
    fi
    # Burn policy is checked before the usability probe.
    if proxy_agent_burn_refused "$id"; then
      skipped="${skipped:+$skipped,}$id:burn_refused"
      continue
    fi
    _blk=1
    if [[ "$nested" == nested ]]; then proxy_agent_pool_blocked "$id" || _blk=0
    else PA_RECORD_POOL=1 PA_P0_ARMED=1 proxy_agent_pool_blocked "$id" || _blk=0; fi
    if [[ "$_blk" == 1 ]]; then
      skipped="${skipped:+$skipped,}$id:pool_cap"
      [[ "$nested" == nested ]] || PA_CAPACITY_SEEN=1
      printf 'proxy-agent: pool_cap skip model=%s\n' "$id" >&2
      continue
    fi
    if proxy_agent_sub_usable "$id"; then
      PICK_MODEL="$id"
      PICK_REASON="${skipped:+cooled:$skipped}"
      PICK_REASON="${PICK_REASON:-first_usable}"
      if [[ "$nested" != nested ]]; then proxy_agent_opencode_record "$id"; proxy_agent_sarvam_record "$id"; fi
      return 0
    else
      rc=$?
      if [[ "$id" == sarvam-kimi-k3 && "$rc" == 2 ]]; then
        # Provisioned Throughput 400 (not enabled): skip for the retry window; not an unknown route, so the emergency gate stays decidable.
        proxy_agent_sarvam_kimi_mark_unavailable
        skipped="${skipped:+$skipped,}$id:not_enabled"
      elif [[ "$rc" != 1 ]]; then
        skipped="${skipped:+$skipped,}$id:probe_failed"
        emergency_ok=0
      else
        skipped="${skipped:+$skipped,}$id"
      fi
    fi
  done
  # Unfenced walk with nothing eligible free: one explicit refusal the PM queues (rc 75), never a Grok/Sarvam/OpenCode fallback.
  [[ "$nested" == nested || "${PROXY_AGENT_SANDBOX:-1}" != 0 ]] || _unf_refusal="proxy-agent: REFUSED unfenced_model_ineligible tier=$tier type=${TYPE:-} (PROXY_AGENT_SANDBOX=0 allows only GPT/Claude, plus exact hy4-flash-free for hd-builder/hd-proof-qa; none free: $skipped)"
  if proxy_agent_burn_enforced || [[ "$nested" != nested && "${PA_CAPACITY_SEEN:-0}" == 1 ]]; then
    # Never use an unchecked fallback after we encountered a cap.
    PICK_MODEL=""
    [[ -z "${_unf_refusal:-}" ]] || printf '%s\n' "$_unf_refusal" >&2
    printf 'proxy-agent: REFUSED no usable tier model (%s)\n' "$skipped" >&2
    return 75
  fi
  # Cap enforcement on the fallback path (MoP proxy cap repair 2026-11-19): the best-effort fallback of a non-enforced role is never a way
  # past a pool cap. `last` is recorded before the pool check above, so it can be a pool-capped id (or empty when every id was refused);
  # exporting it would launch (or, for the nested aliases, hand the child) a model the picker had just skipped as pool_cap. Same fail-closed
  # 75 as the enforced branch. Exempt roles and a valid P0 override still pass proxy_agent_pool_blocked; an unreadable Claude/Grok/Codex count stays fail-open.
  # The fallback also excludes a cooldown recorded DURING the walk (a probe 429/402 writes it after `last` was set).
  if [[ -z "$last" ]]; then _fb_why=no_candidate
  elif proxy_agent_in_cooldown "$last"; then _fb_why=cooldown
  elif proxy_agent_pool_blocked "$last"; then _fb_why=pool_cap
  fi
  if [[ -n "$_fb_why" ]]; then
    PICK_MODEL=""
    [[ -z "${_unf_refusal:-}" ]] || printf '%s\n' "$_unf_refusal" >&2
    printf 'proxy-agent: REFUSED fallback_last %s (%s)\n' "${last:-none}" "$_fb_why" >&2
    return 75
  fi
  PICK_MODEL="$last"; PICK_REASON="fallback_last"
}

# Ordinary burn gate for capped roles in enforce mode (proxy-burn-shadow.py; overrides and exemptions live there).
# Applied to EVERY pick (primary and nested Haiku/Sonnet/Opus aliases) and always before a usability probe.
proxy_agent_burn_enforced() {
  [[ "$PROXY_BURN_GATE" == enforce ]] && proxy_agent_is_capped "$TYPE"
}
# Returns 0 when the burn gate refuses the model id, 1 when it allows it or does not apply.
proxy_agent_burn_refused() {
  proxy_agent_burn_enforced || return 1
  # Grok has no %/h budget. GROK_PROXY_CAP and a 402 cooldown decide; a weekly "unknown" must not queue it.
  case "$1" in
    grok-4.7|grok) return 1;;
    # Claude team accounts are governed by CLAUDE_PROXY_CAP + the account switch only, not by a %/h pace gate (Rajiv C0ALZJHGE49 thread 1795369444.132999,
    # ts 1795371734.283449 "use opus and grok for top tier. calude team accounts have enough headroom" and ts 1795371948.713479 "we have to keep the nubmer of
    # agents below the cap and use all modles. if we hit limits, switch to the next account which headroom. if everything is maxxed out, let me know.")
    claude-*) return 1;;
    # dev@scribie ULTRA route (CLIProxyAPI prefix `ultra`): ULTRA_PROXY_CAP (fixed 4) + a 429 cooldown decide until the hourly burn rate has data
    # (Rajiv D0AMF0XE6TS thread 1795576437.379619, ts 1795590119.110289: "set the cap to 4 initially and measure the burn rate in hourlies").
    ultra/claude-*) return 1;;
    # Direct DeepSeek has no %/h meter either (it is outside the burn dial): DEEPSEEK_DIRECT_PROXY_CAP and a 402/429 cooldown decide.
    deepseek-direct/*) return 1;;
  esac
  # OpenCode Go has no %/h budget meter: OPENCODE_PROXY_CAP and a 402/429 cooldown decide.
  if proxy_agent_is_opencode_id "$1"; then return 1; fi
  # Sarvam Token Factory has no usage meter either (no balance API): SARVAM_PROXY_CAP and a 402/429 cooldown decide; spend is estimated in cost/sarvam-usage.py.
  if proxy_agent_is_sarvam_id "$1"; then return 1; fi
  # proxy-burn-shadow.py resolves the pool from the EXACT model id (model_pool), so a reasoning-suffixed id (`gpt-6.2-sol(xhigh)`) was pool=unknown and
  # refused (coordinator report 2026-11-20). The router bills the base model: ask the gate about the router-equivalent identity.
  python3 -I "$(dirname "$0")/proxy-burn-shadow.py" "$(proxy_agent_router_identity "$1")" "$TYPE" "${PROXY_AGENT_CAP_OVERRIDE:-${PA_P0_REF:-}}" >&2 && return 1
  return 0
}

# Caps do not apply to these launches (Rajiv C0ALZJHGE49 thread 1794919743.223239, ts 1794920944.182879,
# triage removed at ts 1794921123.696379). They still take the first non-cooled model.
proxy_agent_cap_exempt() {
  # No P0 exemption any more (neither the P0:<issue> override nor a brief's `PRIORITY: P0` line): a P0 preempts instead (proxy_agent_p0_preempt).
  case "$1" in
    ci-repair-agent|e2e-failure-investigator|main-red-skip|pm-admission-reviewer|cleanup-pr-runner|pm-ops-tooling|mop-main-repair|autoscaler-main-repair|growth)
      return 0;;
  esac
  if [[ -r "${ROLE_BRIEF:-}" ]]; then
    local first=""
    IFS= read -r first < "$ROLE_BRIEF" || true
    # MODE: ladder = an escalation-ladder run, cap-exempt (Rajiv D0AMF0XE6TS thread 1795825164.773929, ts 1795829620.648699: "A").
    # MODE: admission = a pm-admit-ci.sh run; cap-exempt (Rajiv D0AMF0XE6TS thread 1795825164.773929, ts 1795829108.371699: "the ci admission should be exempt from the cap").
    if [[ "$1" == claude && "$first" =~ ^MODE:[[:space:]]*(heartbeat|digest|admission|ladder)($|[[:space:]]) ]]; then
      return 0
    fi
  fi
  return 1
}

proxy_agent_pool_live() {
  if [[ "${PROXY_AGENT_STUB_POOL_LIVE:-}" == unreadable ]]; then return 1; fi  # tests: an unreadable process table
  if [[ -n "${PROXY_AGENT_STUB_POOL_LIVE:-}" ]]; then
    printf '%s\n' "$PROXY_AGENT_STUB_POOL_LIVE"
    return 0
  fi
  proxy_agent_process_policy count "$1"
}

# Share the process scan with selection; the locked spawn gate also counts durable
# reservations so two starts cannot take the same slot even if the scan misses a child.
proxy_agent_process_policy() {
  python3 -I -c '
import errno, fcntl, json, os, re, subprocess, sys, time
from pathlib import Path

pat = re.compile(r"^\s*(\d+)\s+(?:(?:\S*/)?python3(?:\.\d+)?\s+-I\s+\S*/pi-lane/)?(?:\S*/)?claude\s+-p\s+--name\s+\S+\s+--model\s+(\S+)")
opus = {"claude-opus-5-5", "ultra/claude-opus-5-5"}

def processes():
    out = subprocess.check_output(["/bin/ps", "-axww", "-o", "pid=,command="],
                                  encoding="utf-8", errors="replace", timeout=5)
    matches = (pat.match(line) for line in out.splitlines())
    return {int(m[1]): re.split(r"[(\[]", m[2].lower(), maxsplit=1)[0] for m in matches if m}

def pool(model):
    return "ultra" if model.startswith("ultra/") else "deepseek_direct" if model.startswith("deepseek-direct/") else "claude" if model.startswith("claude-") else "codex" if model.startswith("gpt-") else "grok" if model.startswith("grok") else "spark" if model in ("ornith-1.5-35b-a3b", "qwen3.8-flash-next", "inkling-2-mini", "pi/inkling-2-mini") else "hy4" if model == "hy4-flash-free" else "opencode" if model in ("deepseek-v4.1-flash", "glm-5.3", "muse-spark-1.3-contributor") else "sarvam" if model in ("sarvam-glm-5.3", "sarvam-deepseek-v4.1-flash", "sarvam-105b", "sarvam-gemma4", "sarvam-kimi-k3") else ""

def process_start(pid):
    """Return (state, start time); distinguish a missing process from unreadable ps."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone", None
    except OSError:
        return "unknown", None
    try:
        start = subprocess.check_output(["/bin/ps", "-p", str(pid), "-o", "lstart="],
                                        encoding="utf-8", timeout=5).strip()
        return ("alive", start) if start else ("unknown", None)
    except (OSError, subprocess.SubprocessError):
        return "unknown", None

def read_fences(lock):
    lock.seek(0)
    raw = lock.read().strip()
    if not raw:
        return []
    try:
        entries = json.loads(raw)
        if isinstance(entries, list):
            return entries
    except (ValueError, TypeError):
        pass
    # A legacy reservation has no child identity; keep it for the bounded
    # uncertainty period rather than assuming the child is gone.
    match = re.fullmatch(r"pending owner=(\d+) model=(\S+)", raw)
    if not match:
        raise OSError("unrecognized Claude spawn fence")
    return [{"owner": int(match[1]), "model": match[2], "created": os.fstat(lock.fileno()).st_mtime}]

def write_fences(lock, entries):
    lock.seek(0)
    lock.truncate()
    if entries:
        lock.write(json.dumps(entries, separators=(",", ":")))
    lock.flush()
    os.fsync(lock.fileno())

def reconcile(entries, visible):
    remaining = []
    now = time.time()
    for entry in entries:
        # The caller holds the spawn lock, so the old owner is no longer
        # observing this reservation. Check the child even if its owner lives.
        state, start = process_start(entry["child"]) if entry.get("child") else ("unknown", None)
        expected_start = entry.get("child_start")
        if state == "gone" or (state == "alive" and expected_start and start != expected_start):
            continue  # Child exited or its PID was reused.
        if state == "unknown" or not expected_start:
            since = entry.setdefault("unknown_since", now)
            if now - since >= 600:
                print("PROXY_AGENT_VISIBILITY_EXPIRED model={} seconds=600".format(entry["model"]), file=sys.stderr)
                continue
        else:
            entry.pop("unknown_since", None)
            # Count the verified child from its reservation, not both sources.
            # A later bulk scan can omit it without the child having exited.
            if visible is not None:
                visible.pop(entry["child"], None)
        remaining.append(entry)
    return remaining

def spawn(model, cap, command):
    target_pool = pool(model)
    gate = "spark" if target_pool == "spark" else "claude"
    with (Path.home() / ".claude/state/proxy-claude-spawn.lock").open("a+") as lock:
        until = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    return 75, gate + "_spawn_busy"
                time.sleep(0.05)
        # Re-read a dial-derived Spark cap under the same lock as admission.
        # Match the Bash loader: a newline-terminated, complete key=value row, with explicit env winning.
        if target_pool == "spark" and os.environ.get("PA_SPARK_CAP_SOURCE") == "dial":
            try:
                for line in (Path.home() / ".claude/state/proxy-caps.env").read_bytes().split(b"\n")[:-1]:
                    key, sep, value = line.partition(b"=")
                    if sep and key == b"SPARK_PROXY_CAP" and re.fullmatch(rb"[0-9]+", value):
                        cap = value.decode("ascii")
                        break
                else:
                    cap = os.environ.get("PA_SPARK_FALLBACK", "6")
            except FileNotFoundError:
                cap = os.environ.get("PA_SPARK_FALLBACK", "6")
            if not re.fullmatch(r"[0-9]+", str(cap)):
                return 75, "spark_cap_unavailable"
        try:
            visible = processes()
        except (OSError, subprocess.SubprocessError):
            write_fences(lock, reconcile(read_fences(lock), None))
            return 75, gate + "_spawn_unavailable"
        entries = reconcile(read_fences(lock), visible)
        write_fences(lock, entries)
        # Reconcile excluded scan entries already covered by a verified reservation.
        live = list(visible.values()) + [entry["model"] for entry in entries]
        if target_pool in ("claude", "spark") and sum(pool(m) == target_pool for m in live) >= int(cap):
            return 75, target_pool + "_pool_cap"
        if model in opus and sum(m in opus for m in live) >= 2:
            if sum(pool(m) == "claude" for m in live) >= int(cap):
                return 75, "claude_pool_cap"
            if os.environ.get("PA_ALLOW_OPUS_FALLBACK") != "1":
                return 75, "opus_cap"
            # This is the trusted, locked pre-spawn decision, not a provider rc.
            replacement = model.replace("opus", "sonnet")
            try:
                index = command.index("--model") + 1
                if command[index] != model:
                    return 75, "claude_model_mismatch"
                command[index] = replacement
            except (ValueError, IndexError):
                return 75, "claude_model_mismatch"
            model = replacement
            print(f"PROXY_AGENT_OPUS_CAP_FALLBACK model={model}", file=sys.stderr)
        # Persist an owner reservation before spawn, then record the exact child
        # identity before releasing the lock. A crash in between remains bounded.
        _, owner_start = process_start(os.getpid())
        entry = {"owner": os.getpid(), "owner_start": owner_start, "model": model, "created": time.time()}
        entries.append(entry)
        write_fences(lock, entries)
        # A pipe handshake prevents provider work until its identity is durable.
        # If the owner dies before admission, EOF makes the child exit instead.
        read_fd, write_fd = os.pipe()
        child = None
        try:
            if os.environ.get("PA_ACTUAL_MODEL_FILE"):
                Path(os.environ["PA_ACTUAL_MODEL_FILE"]).write_text(model + "\n")
            wrapper = "import os,sys; fd=int(sys.argv[1]); go=os.read(fd,1); os.close(fd); go == bytes([49]) or sys.exit(75); os.execvp(sys.argv[2],sys.argv[2:])"
            child = subprocess.Popen([sys.executable, "-I", "-c", wrapper, str(read_fd), *command], pass_fds=(read_fd,))
            os.close(read_fd)
            read_fd = None
            entry["child"] = child.pid
            _, entry["child_start"] = process_start(child.pid)
            if not entry["child_start"]:
                raise OSError("child start time unavailable")
            write_fences(lock, entries)
            os.write(write_fd, b"1")
        except BaseException:
            entries.remove(entry)
            write_fences(lock, entries)
            raise
        finally:
            if read_fd is not None:
                os.close(read_fd)
            os.close(write_fd)
        deadline = time.monotonic() + 5
        visible = False
        while child.poll() is None and time.monotonic() < deadline:
            try:
                if child.pid in processes():
                    visible = True
                    break
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(0.05)
        retained = child.poll() is None
        if not retained:
            entries.remove(entry)
            write_fences(lock, entries)
        elif not visible:
            print(f"PROXY_AGENT_VISIBILITY_PENDING pid={child.pid} model={model}", file=sys.stderr)
    rc = child.wait()
    if retained:
        # The child has exited; remove only our own reservation, preserving other
        # recovered children that are still counted against their model caps.
        with (Path.home() / ".claude/state/proxy-claude-spawn.lock").open("r+") as lock:
            until = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        print("PROXY_AGENT_VISIBILITY_FENCE_RETAINED reason=lock_busy", file=sys.stderr)
                        return (128 - rc if rc < 0 else rc), None
                    time.sleep(0.05)
            entries = read_fences(lock)
            entries = [item for item in entries if not (item.get("owner") == os.getpid() and item.get("child") == child.pid and item.get("child_start") == entry.get("child_start"))]
            write_fences(lock, entries)
    return (128 - rc if rc < 0 else rc), None

try:
    if sys.argv[1] == "count":
        which = sys.argv[2]
        print(sum(m in opus if which == "opus" else pool(m) == which for m in processes().values()))
        sys.exit(0)
    rc, reason = spawn(sys.argv[2], sys.argv[3], sys.argv[4:])
except (OSError, subprocess.SubprocessError):
    if sys.argv[1] == "count":
        sys.exit(1)
    rc, reason = 75, ("spark" if pool(sys.argv[2]) == "spark" else "claude") + "_spawn_unavailable"
if reason:
    if pool(sys.argv[2]) == "spark" and os.environ.get("PA_CAPACITY_STOP_FILE"):
        try:
            Path(os.environ["PA_CAPACITY_STOP_FILE"]).write_text(reason + "\n")
        except OSError:
            pass  # the refusal still exits 75 even if the runner marker cannot be written
    print(f"PROXY_AGENT_CAPACITY_STOP rc={rc} model={sys.argv[2]} reason={reason}", file=sys.stderr)
sys.exit(rc)
' "$@"
}

proxy_agent_claude_cap() {
  local cap=4 key value
  value="${_PA_CLAUDE_ENV_CAP-${CLAUDE_PROXY_CAP:-${PROXY_AGENT_CLAUDE_CAP:-}}}"
  if [[ "$value" =~ ^0*([0-3])$ ]]; then cap="${BASH_REMATCH[1]}"; fi
  # An older explicit env value must not override a newer hourly HOLD or reduction.
  if [[ -r "$HOME/.claude/state/proxy-caps.env" ]]; then
    while IFS== read -r key value; do
      case "$key" in
        CLAUDE_PROXY_CAP|PROXY_AGENT_CLAUDE_CAP)
          if [[ "$value" =~ ^0*([0-3])$ && "${BASH_REMATCH[1]}" -lt "$cap" ]]; then cap="${BASH_REMATCH[1]}"; fi;;
      esac
    done < "$HOME/.claude/state/proxy-caps.env"
  fi
  printf '%s\n' "$cap"
}

proxy_agent_spark_cap() {
  local key value cap="${_PA_SPARK_ENV_CAP:-}"
  if [[ -z "$cap" && -r "$HOME/.claude/state/proxy-caps.env" ]]; then
    while IFS== read -r key value; do
      if [[ "$key" == SPARK_PROXY_CAP && "$value" =~ ^[0-9]+$ ]]; then cap="$value"; break; fi
    done < "$HOME/.claude/state/proxy-caps.env"
  fi
  [[ -n "$cap" ]] || cap="${_PA_QWEN_ENV_CAP:-6}"
  [[ "$cap" =~ ^[0-9]+$ ]] || cap=6
  printf '%s\n' "$cap"
}

proxy_agent_run_segment() {
  local id="$1"
  shift
  if [[ "$id" == claude-* ]] || proxy_agent_is_opus_id "$id"; then
    proxy_agent_process_policy spawn "$id" "$(proxy_agent_claude_cap)" "$@"
  elif [[ "$id" == ornith-1.5-35b-a3b || "$id" == qwen3.8-flash-next || "$id" == inkling-2-mini || "$id" == pi/inkling-2-mini ]]; then
    local spark_source=dial
    [[ -z "${_PA_SPARK_ENV_CAP:-}" ]] || spark_source=explicit
    PA_SPARK_CAP_SOURCE="$spark_source" PA_SPARK_FALLBACK="${_PA_QWEN_ENV_CAP:-6}" \
      proxy_agent_process_policy spawn "$id" "$(proxy_agent_spark_cap)" "$@"
  else
    "$@"
  fi
}

# 0 when this model id is at or over its own pool cap. Team Claude's session cap applies to all new
# launches, including roles exempt from the total cap. The OpenCode Go pool has no %/h meter, so OPENCODE_PROXY_CAP
# applies to every new launch, including cap-exempt roles and a P0 override. Otherwise a cooled Claude tier falls
# through to unlimited deepseek-v4.1-flash (2026-11-18: cap 2, 9 live primaries, all ci-repair-agent or growth,
# logs "reason=cooled:claude-sonnet-5-5" with no pool_cap skip). The process match already counts those primaries;
# the early exemption return never consulted it. Existing processes are not touched.
# The id is the router-equivalent identity, so `deepseek-v4.1-flash(high)` is the same admission as the canonical id
# (CTO REVISE ts 1795010788.320629). An unreadable OpenCode count is not a free pass: the id is skipped and tier
# selection tries the next route. The Claude pool also fails CLOSED on an unreadable count (PM 23 Nov: "pool_cap UNAVAILABLE pool=claude" let launches
# past a cap of 2): a Claude id is skipped by the picker, a Claude primary is refused rc 75 and the state machine queues the CAPACITY_WAIT relaunch row.
# Grok and Codex stay fail-open on an unreadable count, and every role exemption stays.
proxy_agent_pool_blocked() {
  local id pool cap live
  PA_LAST_POOL=""; PA_LAST_CAP=""
  id="$(proxy_agent_router_identity "$1")"
  case "$id" in
    claude-*) pool=claude; cap="$(proxy_agent_claude_cap)";;
    # dev@scribie ULTRA credential, own route + own cap (25 Nov): never counted in, or governed by, the team Claude pool.
    ultra/claude-*) pool=ultra; cap="${ULTRA_PROXY_CAP:-4}";;
    # Direct DeepSeek (api.deepseek.com) has no pool here: its only admission is deepseek-direct-gate.py. Any stray caller is told "blocked", never "free".
    deepseek-direct/*) return 0;;
    gpt-*) pool=codex; cap="${CODEX_PROXY_CAP:-8}";;
    grok-4.7|grok) pool=grok; cap="${GROK_PROXY_CAP:-8}";;
    # hy4-flash-free has its own cap, outside the OpenCode Go cap (Rajiv C0ALZJHGE49 thread 1795416243.378619, ts 1795418976.792619: "yes, exempt it. add a spearate cap for hy4"; free tier keeps running while the Go limit refuses glm/deepseek).
    hy4-flash-free) pool=hy4; cap="${HY4_PROXY_CAP:-3}";;
    deepseek-v4.1-flash|glm-5.3|muse-spark-1.3-contributor) pool=opencode; cap="${OPENCODE_PROXY_CAP:-2}";;
    sarvam-glm-5.3|sarvam-deepseek-v4.1-flash|sarvam-105b|sarvam-gemma4|sarvam-kimi-k3) pool=sarvam; cap="${SARVAM_PROXY_CAP:-4}";;
    # Both names point at the same vLLM server. Spark proxy cap defaults to 6; keep the legacy env fallback while jobs roll over.
    ornith-1.5-35b-a3b|qwen3.8-flash-next|inkling-2-mini|pi/inkling-2-mini) pool=spark; cap="${SPARK_PROXY_CAP:-${QWEN_PROXY_CAP:-6}}";;
    # NO separate inkling pool (Rajiv D0AMF0XE6TS thread 1795867385.172389, ts 1795917198.039099: "drop inkling. just use spark proxy cap"): inkling-2-mini and pi/inkling-2-mini share
    # SPARK_PROXY_CAP with the ornith/qwen ids above. The live Spark serves vLLM --max-num-seqs 16 (container spark-lab-inkling-seq16-20261128). The continuation runner loads the
    # same proxy-caps.env (proxy_agent_load_caps_env), so its refusal names spark_pool_cap and uses the file's cap, not a hard-coded default.
    *) return 1;;
  esac
  case "$cap" in ''|*[!0-9]*) return 1;; esac
  # Cap 0 switches the pool off for every role, without a count or a model probe.
  if [[ "$cap" =~ ^0+$ ]]; then
    live=off
  else
    [[ "${2:-}" != off-only ]] || return 1
    # The Sarvam pool, like OpenCode, has no role exemption: paid credits with no meter, so the cap applies to cap-exempt roles and a P0 override too.
    # Team Claude session pacing applies to every launch; total-cap and other role exemptions are unchanged.
    if [[ "$pool" != claude && "$pool" != opencode && "$pool" != hy4 && "$pool" != sarvam && "$pool" != ultra && "$pool" != spark ]] && proxy_agent_cap_exempt "$TYPE"; then return 1; fi
    live="$(proxy_agent_pool_live "$pool")" || live=unknown
    [[ "$live" =~ ^[0-9]+$ ]] || live=unknown
  fi
  PA_LAST_POOL="$pool"; PA_LAST_CAP="$cap"
  if [[ "${PA_RECORD_POOL:-0}" == 1 ]]; then
    # Record the observed count or off switch that made the decision. No nested alias probes enter the receipt.
    PA_POOL_TRIED="${PA_POOL_TRIED:+$PA_POOL_TRIED }$pool=$live/$cap"
    printf 'proxy-agent: pool_checked model=%s pool=%s live=%s cap=%s\n' "$id" "$pool" "$live" "$cap" >&2
  fi
  [[ "$live" != off ]] || return 0
  if [[ "$live" == unknown ]]; then
    printf 'proxy-agent: pool_cap UNAVAILABLE pool=%s\n' "$pool" >&2
    if [[ "$pool" == claude || "$pool" == ultra ]]; then printf 'proxy-agent: pool_cap fail-closed pool=%s (live count unreadable)\n' "$pool" >&2; return 0; fi
    if [[ "$pool" == opencode || "$pool" == hy4 || "$pool" == sarvam || "$pool" == spark ]]; then return 0; fi
    return 1
  fi
  if [[ "${live:-0}" -ge "$cap" ]]; then
    # At cap. A P0 never bypasses it: on the primary pick it preempts the lowest-priority lane of this pool (a free slot = not blocked); anything
    # else, including a P0 with nothing preemptable, stays blocked so the caller skips or refuses the model.
    if [[ "${PA_P0_ARMED:-0}" == 1 && "$cap" -gt 0 ]] && proxy_agent_p0_preempt "$pool" "$1" "$cap"; then return 1; fi
    return 0
  fi
  return 1
}
# Is this launch a P0? The P0:<issue> override (captured above) or a brief whose first line is `PRIORITY: P0`. Identity only: a P0 gets no bypass.
proxy_agent_is_p0_launch() {
  [[ -n "${PA_P0_REF:-}" ]] && return 0
  local first=""
  if [[ -r "${ROLE_BRIEF:-}" ]]; then IFS= read -r first < "$ROLE_BRIEF" || true; fi
  [[ "$first" =~ ^[[:space:]]*(PRIORITY|priority)[[:space:]]*:[[:space:]]*P0($|[[:space:]]) ]]
}
# P0 at cap (Rajiv C0ALZJHGE49 thread 1795437841.011459, ts 1795439359.022079). Returns 0 ONLY when a slot is free for this launch in $1's pool: proxy-preempt.py
# --pool-full stopped the lowest-priority live lane there (ties: newest start; never a P0, a lane mid-push or box lease, or a lane in its last ~5 minutes),
# pushed its clean unpushed commits non-force, recorded its proxy_relaunch CAPACITY_WAIT row and logged PREEMPTED to proxy-cap-overrides.log. A dry run only
# plans. Everything else (off switch, helper missing/failed, nothing preemptable, victim still alive, pool still full after the stop) returns 1 and sets
# a capacity refusal and lets the picker try other eligible pools in the same tier.
proxy_agent_p0_preempt() {
  local pool="$1" id="$2" cap="$3" helper="${PROXY_AGENT_PREEMPT_HELPER:-$HOME/.claude/scripts/proxy-preempt.py}" rc=0 live="" dry=()
  proxy_agent_is_p0_launch || return 1
  # Default OFF until the stop path fences new lease/external-effect acquisition (CTO C0ALZJHGE49 thread 1795441441.525659, ts 1795441848.817099).
  if [[ "${PROXY_AGENT_PREEMPT:-0}" == 0 || ! -r "$helper" ]]; then
    printf 'proxy-agent: P0 at %s pool cap and preemption is unavailable (PROXY_AGENT_PREEMPT=%s helper=%s): queued CAPACITY_WAIT\n' "$pool" "${PROXY_AGENT_PREEMPT:-0}" "$helper" >&2
    return 1
  fi
  [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]] || dry=(--dry-run)
  python3 -I "$helper" --launch-name "${PROXY_AGENT_NAME:-proxy-${TYPE:-agent}-$$}" --model "$id" --pool-full "$pool" --override "${PA_P0_REF:-}" \
    --brief "${ROLE_BRIEF:-}" ${dry[@]+"${dry[@]}"} >&2 || rc=$?
  if [[ "$rc" == 0 ]]; then
    if [[ ${#dry[@]} -eq 0 ]]; then
      live="$(proxy_agent_pool_live "$pool")" || live=""
      if ! [[ "$live" =~ ^[0-9]+$ && "$live" -lt "$cap" ]]; then
        printf 'proxy-agent: P0 preempted a lane but the %s pool is still at cap (live=%s cap=%s): queued CAPACITY_WAIT\n' "$pool" "${live:-unknown}" "$cap" >&2
        return 1
      fi
    fi
    return 0
  fi
  printf 'proxy-agent: P0 at %s pool cap, nothing preemptable (helper rc=%s): queued CAPACITY_WAIT, trying remaining eligible pools in the same tier\n' "$pool" "$rc" >&2
  return 1
}
# PA_P0_ARMED=1 is set only for the PRIMARY pick and the guards on a raw --model (`PA_P0_ARMED=1 proxy_agent_pool_blocked <id>`): only they may
# preempt for a P0. Nested alias picks and availability probes call proxy_agent_pool_blocked unarmed and never do.
# Final-primary OpenCode guard (CTO REVISE 2026-11-17, C0ALZJHGE49 thread 1794931098.013929, ts 1794932145.795929). Runs in
# proxy_agent_select on the RESOLVED primary, RAW included: a raw `--model hy4-flash-free` skips proxy_agent_pick_tier and the burn
# check treats OpenCode ids as unmetered, so without this an explicit pool id launched past OPENCODE_PROXY_CAP (even 0), and an
# explicit Muse skipped the emergency gate. Same pool_blocked decision as the picker: Claude/Grok/Codex exemptions
# still apply, the OpenCode pool cap does not (see proxy_agent_pool_blocked). An exemption is never emergency
# permission for Muse. Returns 75 on refusal, 0 otherwise.
proxy_agent_primary_pool_guard() {
  local model id
  read -r model _ _ < <(resolve_model "$MODEL")
  id="$(proxy_agent_router_identity "$model")"
  if proxy_agent_is_opus_id "$id"; then
    if ! proxy_agent_opus_eligible; then
      printf 'PROXY_AGENT_FAILED reason=opus_reserved model=%s type=%s (requires P0/P1 hd-builder and WORKSTREAM: lockout)\n' "$model" "$TYPE" >&2
      return 2
    fi
    if ! proxy_agent_opus_room; then
      printf 'proxy-agent: REFUSED primary %s (opus_cap)\n' "$model" >&2
      return 77
    fi
  fi
  if proxy_agent_free_guard_refuses "$model"; then
    printf 'proxy-agent: REFUSED free-model guard primary %s identity=%s type=%s\n' "$model" "$id" "$TYPE" >&2
    return 75
  fi
  if proxy_agent_is_unresolved_auto "$model"; then
    printf 'proxy-agent: REFUSED unresolved automatic selection primary %s\n' "$model" >&2
    return 75
  fi
  # The explicitly approved, bench-only DeepSeek path has a separate admission boundary below.
  if proxy_agent_is_deepseek_direct_id "$id"; then return 0; fi
  # pi harness (Rajiv D0AMF0XE6TS thread 1795795143.508019, ts 1795809124.963459): opt-in by exact --model only; pi has no Agent/Task/Skill
  # tools, so only the two conveyor types that run their companion scripts directly may use it.
  if [[ "$id" == pi/inkling-2-mini ]]; then
    if [[ "${MODEL_EXPLICIT:-0}" != 1 || "$model" != "$id" ]]; then
      printf 'PROXY_AGENT_FAILED reason=pi_harness_requires_explicit_model model=%s type=%s (pass --model pi/inkling-2-mini exactly)\n' "$model" "$TYPE" >&2
      return 2
    fi
    case "$TYPE" in
      hd-builder|hd-proof-qa) ;;
      *) printf 'PROXY_AGENT_FAILED reason=pi_harness_type_unsupported model=pi/inkling-2-mini type=%s (pi has no Agent/Task/Skill subagents; only hd-builder and hd-proof-qa, which run companion scripts directly)\n' "$TYPE" >&2
         return 2;;
    esac
  fi
  if ! proxy_agent_unfenced_eligible "$id"; then
    printf 'PROXY_AGENT_FAILED reason=unfenced_model_ineligible model=%s type=%s\n' "$model" "$TYPE" >&2
    return 2
  fi
  if [[ "$id" == inkling-2-mini ]] && { [[ "$model" != "$id" ]] || ! proxy_agent_inkling_eligible; }; then
    printf 'PROXY_AGENT_FAILED reason=inkling_requires_fenced_light_lane model=%s type=%s\n' "$model" "$TYPE" >&2
    return 2
  fi
  if [[ "$id" == gpt-* && -e "$HOME/.claude/state/proxy-no-codex" ]] || proxy_agent_codex_p0_only "$id"; then
    printf 'proxy-agent: REFUSED primary %s (codex disabled by policy)\n' "$model" >&2
    return 75
  fi
  # A RECORDED cooldown is read BEFORE the P0-armed pool check (CTO REVISE of 7aec4e24, C0ALZJHGE49 thread 1795922902.074579, ts 1795922982.463589): with a full pool AND a cooldown the armed
  # check could preempt an incumbent for a P0 and then queue the pinned lane anyway. Same capacity refusal (rc 77) as a full pool; a pinned model queues on it (see proxy_agent_select). The
  # pool is still recorded for the queue row, UNARMED (PA_P0_ARMED stays 0), so no preemption helper is ever called.
  if proxy_agent_in_cooldown "$id"; then
    PA_RECORD_POOL=1 proxy_agent_pool_blocked "$model" || true
    PA_POOL_TRIED="${PA_POOL_TRIED:+$PA_POOL_TRIED }cooldown=$id"
    printf 'proxy-agent: REFUSED primary %s (cooldown until=%s)\n' "$model" "${PA_COOLDOWN_UNTIL:-0}" >&2
    return 77
  fi
  if PA_RECORD_POOL=1 PA_P0_ARMED=1 proxy_agent_pool_blocked "$model"; then
    printf 'proxy-agent: REFUSED primary %s (%s pool_cap)\n' "$model" "${PA_LAST_POOL:-unknown}" >&2
    return 77
  fi
  if [[ "$id" == inkling-2-mini ]] && ! proxy_agent_inkling_served; then
    printf 'proxy-agent: REFUSED primary %s (inkling relay not serving model)\n' "$model" >&2
    return 75
  fi
  if [[ "$id" == pi/inkling-2-mini ]] && ! proxy_agent_inkling_served "${PROXY_PI_SERVED_MODEL:-inkling-2-mini}"; then
    printf 'proxy-agent: REFUSED primary %s (inkling relay not serving %s)\n' "$model" "${PROXY_PI_SERVED_MODEL:-inkling-2-mini}" >&2
    return 75
  fi
  if [[ "$id" == sarvam-kimi-k3 ]] && proxy_agent_sarvam_kimi_gated; then
    printf 'proxy-agent: REFUSED primary %s (not_enabled)\n' "$model" >&2
    return 75
  fi
  if proxy_agent_is_emergency_muse "$id" && ! proxy_agent_emergency_open; then
    printf 'proxy-agent: REFUSED primary %s (emergency_gate blocker=%s)\n' "$model" "${PA_EMERGENCY_BLOCKER:-unknown}" >&2
    return 75
  fi
  return 0
}
# Primary burn check (CTO REVISE 2026-11-15, C0ALZJHGE49 ts 1794754734.596349). Runs in proxy_agent_select right after the
# PRIMARY pick and BEFORE the nested alias picks, which make usability POSTs. A refused primary (e.g. a raw
# claude-opus-5-5, which skips pick_tier) therefore spends no alias probes. Same check, same decisions; only its position moved.
# Returns 75 when enforce mode refuses a capped role's primary; 0 otherwise (shadow mode never refuses).
proxy_agent_primary_burn_check() {
  local _burn_model _burn_window _burn_max _burn_rc=0
  read -r _burn_model _burn_window _burn_max < <(resolve_model "$MODEL")
  # Router-equivalent identity (see proxy_agent_burn_refused): an explicit `--model gpt-6.2-sol(xhigh)` must reach the codex pool decision, not pool=unknown.
  _burn_model="$(proxy_agent_router_identity "$_burn_model")"
  # Grok is balance-metered. The %/h shadow decision is "unknown" and must not refuse the launch.
  case "$_burn_model" in
    grok-4.7|grok) return 0;;
  esac
  # OpenCode Go has no %/h budget meter (cap + cooldown only), same as Grok.
  if proxy_agent_is_opencode_id "$_burn_model"; then return 0; fi
  # Sarvam Token Factory: no %/h meter (cap + cooldown only), same as OpenCode.
  if proxy_agent_is_sarvam_id "$_burn_model"; then return 0; fi
  # dev@scribie ULTRA route (25 Nov): ULTRA_PROXY_CAP + cooldown decide, as in proxy_agent_burn_refused; proxy-burn-shadow.py has no `ultra/` pool and answered pool=unknown, so an explicit --model ultra/... was refused rc 75 in enforce mode.
  case "$_burn_model" in ultra/claude-*) return 0;; esac
  # Direct DeepSeek (25 Nov): outside the burn dial; proxy-burn-shadow.py has no pool for it (it would answer pool=unknown and refuse rc 75 in enforce mode).
  case "$_burn_model" in deepseek-direct/*) return 0;; esac
  python3 -I "$(dirname "$0")/proxy-burn-shadow.py" "$_burn_model" "$TYPE" "${PROXY_AGENT_CAP_OVERRIDE:-${PA_P0_REF:-}}" >&2 || _burn_rc=$?
  if [[ "$_burn_rc" -ne 0 ]]; then
    printf 'proxy-burn: mode=%s decision=would_refuse rc=%s\n' "$PROXY_BURN_GATE" "$_burn_rc" >&2
    if [[ "$PROXY_BURN_GATE" == enforce ]] && proxy_agent_is_capped "$TYPE"; then return 75; fi
  elif [[ "$PROXY_BURN_GATE" == enforce ]] && proxy_agent_is_capped "$TYPE" && [[ "${PROXY_AGENT_CAP_OVERRIDE:-}" =~ ^rajiv:[0-9]+\.[0-9]+$ ]]; then
    printf '%s BURN_OVERRIDE name=%s type=%s model=%s reason=%s\n' "$(date -u +%FT%TZ)" "${PROXY_AGENT_NAME:-}" "$TYPE" "$_burn_model" "$PROXY_AGENT_CAP_OVERRIDE" >> "$HOME/.claude/state/proxy-cap-overrides.log"
  fi
  return 0
}

# hd-* split compat (Rajiv D0AMF0XE6TS thread 1794624936.567599, ts 1794639434.146359 split, ts 1794639511.486209 hd prefix):
# pm-hotfix and pm-proof-qa stay launchable so queued/in-flight briefs and resumes keep working.
# pm-hotfix -> hd-planner when the brief's FIRST line is `MODE: PLAN`, otherwise hd-builder (MODE: IMPLEMENT/REWORK/none). pm-proof-qa -> hd-proof-qa.
proxy_agent_resolve_type() {
  local first_line=""
  REQUESTED_TYPE="$TYPE"
  case "$TYPE" in
    pm-proof-qa) TYPE=hd-proof-qa;;
    pm-hotfix)
      [[ -r "$ROLE_BRIEF" ]] && { IFS= read -r first_line < "$ROLE_BRIEF" || true; }
      if [[ "$first_line" =~ ^MODE:[[:space:]]*PLAN($|[[:space:]]) ]]; then TYPE=hd-planner; else TYPE=hd-builder; fi;;
    *) return 0;;
  esac
  printf 'proxy-agent: compat type %s -> %s\n' "$REQUESTED_TYPE" "$TYPE" >&2
}

proxy_agent_select() {
  local requested="$MODEL" tier="RAW" rung="${RUNG:-1}" max_rung=0 base_level="" idx=1 rung_level=""
  local -a levels=(LOW MID TOP)
  case "$TYPE" in hd-builder) max_rung=3;; hd-proof-qa) max_rung=2;; esac
  case "$requested" in
    auto)
      # The type's level (proxy_agent_type_level; unlisted = MID). Rung 1 stays on it; each higher rung (--rung N, the S131 escalation lever) moves one level up, capped at TOP.
      # A level that is full is never escalated here: the picker refuses (rc 75) and the PM queues the launch.
      base_level="$(proxy_agent_type_level "$TYPE")"
      case "$base_level" in LOW) idx=0;; TOP) idx=2;; *) idx=1;; esac
      idx=$(( idx + rung - 1 ))
      if [[ "$idx" -gt 2 ]]; then idx=2; fi
      tier="${levels[$idx]}";;
    # Explicit aliases are EXACT models (resolve_model: luna=gpt-6-luna, haiku=claude-haiku-5-5, terra=gpt-6.1-terra, sonnet=claude-sonnet-5-5, opus=claude-opus-5-5) and are pinned like any raw
    # id: the tier stays RAW, so a full pool or a recorded cooldown queues the launch instead of walking a level (coordinator, after Rajiv ts 1795921496.807969: "explicit --model is
    # honored, exception none"). The level below is only the rung the run state reports (proxy-escalate.py), never a selection.
    luna|haiku) rung_level=LOW;;
    terra|sonnet) rung_level=MID;;
    opus) rung_level=TOP;;
    # S149: --model sol is the exact gpt-6.2-sol id (tier stays RAW, like astra). A tier here would let the picker return claude-opus-5-5 and override the alias.
    sol) ;;
  esac
  if [[ -n "${RUNG:-}" && "$requested" != auto ]]; then
    printf 'proxy-agent: --rung %s ignored (explicit --model %s)\n' "$RUNG" "$requested" >&2
  elif [[ -n "${RUNG:-}" && "$RUNG" != 1 && "$base_level" == TOP ]]; then
    printf 'proxy-agent: --rung %s ignored (type %s is already TOP)\n' "$RUNG" "$TYPE" >&2
  fi
  SELECT_TIER="$tier"; SELECT_REASON=first_usable; SELECT_RUNG=""
  # Rung for the run state (proxy-escalate.py reads it back; it auto-escalates only hd-builder 1-3 and hd-proof-qa 1-2): LOW/MID = rung 1, TOP = the role's last rung, so a run that
  # is already on TOP reports top_rung instead of being relaunched on the same level. Empty for raw models and every other role.
  if [[ "$max_rung" -gt 0 ]]; then
    case "${rung_level:-$tier}" in LOW|MID) SELECT_RUNG=1;; TOP) SELECT_RUNG="$max_rung";; esac
  fi
  # Exact sol on a conveyor role is that role's top rung, so auto-escalation still reports top_rung instead of rung_unknown.
  if [[ "$requested" == sol && "$max_rung" -gt 0 ]]; then SELECT_RUNG="$max_rung"; fi
  local guard_rc=0 tried_id picked_reason raw_id
  PA_CAPACITY_SEEN=0; PA_POOL_TRIED=""; PA_FALLTHROUGH_SKIP=""; PA_LAST_POOL=""
  # An explicit --model (tier still RAW here: anything but `auto`, so raw ids and the aliases luna/haiku/terra/sonnet/opus/sol/fable/astra alike) is a PIN (Rajiv D0AMF0XE6TS thread 1795921348.786679,
  # ts 1795921496.807969 "ok"; trigger: pools full, so `--model gpt-6.1-terra` ran three lanes on hy4-flash-free). At capacity or cooldown it queues, never falls through.
  PA_PIN_EXACT=0
  if [[ "${MODEL_EXPLICIT:-0}" == 1 && "$requested" != auto && "$tier" == RAW ]]; then PA_PIN_EXACT=1; fi
  while :; do
    if [[ "$tier" != RAW ]]; then
      proxy_agent_pick_tier "$tier" || return 77
      MODEL="$PICK_MODEL"; picked_reason="$PICK_REASON"
      SELECT_REASON="${PA_FALLTHROUGH_SKIP:+pool_fallthrough:}$picked_reason"
    else
      read -r raw_id _ _ < <(resolve_model "$MODEL")
      raw_id="$(proxy_agent_router_identity "$raw_id")"
      if proxy_agent_is_opus_id "$raw_id" && proxy_agent_opus_eligible && ! proxy_agent_opus_room; then
        # Specific exception to exact pins: overflow from Opus goes to Sonnet on the same account route.
        MODEL="${raw_id/opus/sonnet}"
        SELECT_REASON=opus_cap_sonnet
      fi
    fi
    guard_rc=0
    proxy_agent_primary_pool_guard || guard_rc=$?
    [[ "$guard_rc" != 0 ]] || break
    [[ "$guard_rc" == 77 ]] || return "$guard_rc"
    PA_CAPACITY_SEEN=1
    if [[ -n "$RESUME_NAME" || "$PA_PIN_EXACT" == 1 || ( "$MODEL_EXPLICIT" == 1 && "$requested" != auto && "${PROXY_AGENT_PIN_STRICT:-0}" == 1 ) ]]; then
      [[ "$PA_PIN_EXACT" != 1 ]] || printf 'proxy-agent: PIN_QUEUE model=%s (explicit --model is never replaced; the launch queues)\n' "$MODEL" >&2
      return 77
    fi
    read -r tried_id _ _ < <(resolve_model "$MODEL")
    PA_FALLTHROUGH_SKIP="$PA_FALLTHROUGH_SKIP $(proxy_agent_router_identity "$tried_id")"
    if [[ "$tier" == RAW ]]; then
      tier="$(proxy_agent_type_level "$TYPE")"; SELECT_TIER="$tier"
      if [[ "$max_rung" != 0 ]]; then SELECT_RUNG=1; [[ "$tier" != TOP ]] || SELECT_RUNG="$max_rung"; fi
    fi
    printf 'proxy-agent: POOL_FALLTHROUGH model=%s tier=%s\n' "$tried_id" "$tier" >&2
  done
  # Primary burn decision first (covers RAW primaries too): a refused primary returns before any alias usability POST.
  proxy_agent_primary_burn_check || return 75
  # Rajiv D0AMF0XE6TS thread 1795816379.294849, ts 1795828139.744679 ("B" = use pi for any builder/QA lane under the Inkling cap), with the pi
  # wrapper command guard in place (option C, pi-lane/claude.bak-20261128-piguard). A tier-picked inkling-2-mini builder/QA lane runs under pi.
  # PROXY_AGENT_PI_DEFAULT=0 opts out.
  if [[ "$MODEL" == inkling-2-mini && "${PROXY_AGENT_PI_DEFAULT:-1}" != 0 ]]; then
    case "$TYPE" in hd-builder|hd-proof-qa) MODEL=pi/inkling-2-mini; MODEL_EXPLICIT=1; SELECT_REASON="${SELECT_REASON}:pi_default";; esac
  fi
  if [[ "$MODEL" == inkling-2-mini || "$MODEL" == pi/inkling-2-mini ]]; then
    HAIKU_MODEL="$MODEL"; SONNET_MODEL="$MODEL"; OPUS_MODEL="$MODEL"
    return 0
  fi
  # Nested aliases get the same burn gate. A refused alias leaves PICK_MODEL empty; the export block below fails it closed.
  # They never use the OpenCode pool (uncounted by its cap): "nested" keeps them on the existing Claude/Grok/Codex routes.
  proxy_agent_pick_tier LOW nested || true; HAIKU_MODEL="$PICK_MODEL"
  proxy_agent_pick_tier MID nested || true; SONNET_MODEL="$PICK_MODEL"
  proxy_agent_pick_tier TOP nested || true; OPUS_MODEL="$PICK_MODEL"
}

# Short PM housekeeping that may run in-process (Rajiv D0AMF0XE6TS thread 1795929741.230159, ts 1795930538.777379: "ok. also check burn rate before
# returning"): the growth / cleanup-pr-runner / triage agents, plus `claude` briefs whose FIRST line is a morning-brief, growth, heartbeat, hourly,
# digest or escalation-ladder MODE. Builders, QA, 12b, planners, investigators and P0 lanes are never housekeeping, so they never get the offer.
proxy_agent_inprocess_housekeeping() {
  case "$TYPE" in growth|cleanup-pr-runner|pm-triage-agent|pm-backlog-promoter) return 0;; esac
  [[ "$TYPE" == claude && -r "$ROLE_BRIEF" ]] || return 1
  local first
  first="$(grep -m1 -v '^[[:space:]]*$' "$ROLE_BRIEF" 2>/dev/null || true)"
  [[ "$first" =~ ^[[:space:]]*MODE:[[:space:]]*(morning-brief|growth|heartbeat|hourly|digest|pm-escalation-ladder|ladder)([^[:alnum:]_-]|$) ]]
}

# Rajiv D0AMF0XE6TS ts 1795748164.173209: after exhausting the eligible tier, queue an override request. A short housekeeping brief is first offered to
# the PM pane in-process (rc 73, NO queue row) when a PM slot is free AND the PM-pane Claude burn is live-checked at or below its ceiling.
proxy_agent_no_capacity() {
  local name="${PROXY_AGENT_NAME:-proxy-$TYPE-$$}" cap="${PM_SUBAGENT_CAP:-0}" live="" arg rc=0
  [[ "$cap" =~ ^[0-9]+$ ]] || cap=0
  local -a args=()
  # QA, deletion/cleanup and resume must not move to an in-process session. cleanup-pr-runner (a housekeeping type that finalizes merged PRs)
  # is the one cleanup-named type allowed; the brief guard below still refuses any brief that deletes or prunes files.
  local proxy_only=0
  case "$TYPE" in cleanup-pr-runner) ;; hd-proof-qa|*cleanup*|*delet*|*prun*|*retention*) proxy_only=1;; esac
  # A pinned model is never handed to an in-process session (that would run a different model than the one pinned).
  if [[ -n "$RESUME_NAME" ]] || [[ "${PA_PIN_EXACT:-0}" == 1 ]] || [[ "${PROXY_AGENT_PIN_STRICT:-0}" == 1 && "$MODEL_EXPLICIT" == 1 ]]; then proxy_only=1; fi
  if [[ -r "$ROLE_BRIEF" ]] && grep -qiE '(^[[:space:]]*MODE:[[:space:]]*(cleanup|deletion|prune|retention)\b|(delete|trash|prune|clean up) (files|directories|worktrees|scratch|caches|artifacts))' "$ROLE_BRIEF"; then
    proxy_only=1
  fi
  # A P0 identity (PA_P0_REF) is never offered in-process: P0 keeps the existing queue/preempt path (CTO C0ALZJHGE49 thread 1795922902.074579, ts 1795931186.348889).
  if [[ "$proxy_only" == 0 && "$cap" -gt 0 && -z "${PA_P0_REF:-}" ]] && proxy_agent_inprocess_housekeeping; then
    live="$(python3 -I - "$HOME/.claude/state/pm-subagents.json" <<'PYCOUNT'
import json, pathlib, sys
try:
    state = json.loads(pathlib.Path(sys.argv[1]).read_text())
except FileNotFoundError:
    state = {"agents": []}
except (OSError, ValueError):
    sys.exit(1)
if not isinstance(state, dict) or not isinstance(state.get("agents"), list):
    sys.exit(1)
print(sum(1 for a in state["agents"] if isinstance(a, dict) and a.get("status") == "running" and a.get("capExempt") is not True))
PYCOUNT
)" || live=""
    if [[ "$live" =~ ^[0-9]+$ && "$live" -lt "$cap" ]]; then
      # Live burn check, never cached: the same keychain usage source proxy-burn-dial.py reads. Only status=ok returns the offer; over or
      # unreadable queues exactly as before (the helper always exits 0, so an absent or crashing helper reads as unreadable).
      local burn_line burn_status burn_val ceil_val
      burn_line="$(python3 -I "${PROXY_PM_BURN_HELPER:-$(dirname "$0")/proxy-pm-burn.py}" 2>/dev/null | head -1)" || burn_line=""
      burn_status="$(sed -n 's/.*status=\([a-z]*\).*/\1/p' <<<"$burn_line")"
      burn_val="$(sed -n 's/.*burn=\([0-9.]*\).*/\1/p' <<<"$burn_line")"
      ceil_val="$(sed -n 's/.*ceiling=\([0-9.]*\).*/\1/p' <<<"$burn_line")"
      if [[ "$burn_status" == ok && -n "$burn_val" && -n "$ceil_val" ]]; then
        PA_IN_PROCESS_OFFERED=1
        printf 'IN_PROCESS_AVAILABLE type=%s cap=%s live=%s burn=%s ceiling=%s\n' "$TYPE" "$cap" "$live" "$burn_val" "$ceil_val"
        printf 'proxy-agent: IN_PROCESS_AVAILABLE type=%s cap=%s live=%s burn=%s ceiling=%s -> launch this brief in-process via the Agent tool (Skill launch-agent step 4); no queue row created\n' "$TYPE" "$cap" "$live" "$burn_val" "$ceil_val" >&2
        return 73
      fi
      printf 'proxy-agent: IN_PROCESS_REFUSED reason=%s burn=%s ceiling=%s; queueing\n' "$([[ "$burn_status" == over ]] && echo burn || echo unreadable)" "${burn_val:-na}" "${ceil_val:-na}" >&2
    fi
  fi
  for arg in ${PA_ORIG_ARGV[@]+"${PA_ORIG_ARGV[@]}"}; do args+=("--orig-arg=$arg"); done
  if [[ "${PROXY_AGENT_DRY_RUN:-}" == 1 ]]; then args+=(--dry-run); fi
  python3 -I "$(dirname "$0")/proxy-run-state.py" capacity-wait --name "$name" --token "${PROXY_AGENT_RUN_TOKEN:-}" --type "$TYPE" \
    --brief "$ROLE_BRIEF" --pools "$PA_POOL_TRIED" ${args[@]+"${args[@]}"} >&2 || rc=$?
  if [[ "$rc" != 0 ]]; then
    # Older CAPACITY_WAIT ledger path remains available via the EXIT trap.
    printf 'proxy-agent: QUEUE_FAILED lane=%s helper_rc=%s; retaining CAPACITY_WAIT fallback\n' "$name" "$rc" >&2
    return 75
  fi
  return 74
}

# Model table: alias | CLIProxyAPI model id | context window | max output tokens.
# Sources (checked 2026-11-08):
#   gpt-6-luna       OpenAI docs developers.openai.com/api/docs/models/gpt-6-luna: 1,050,000 ctx / 128,000 max output
#   gpt-6.1-terra    OpenAI docs developers.openai.com/api/docs/models/gpt-6.1-terra: 1,050,000 / 128,000
#   gpt-6.1-sol      OpenAI docs developers.openai.com/api/docs/models/gpt-6.1-sol: 1,050,000 / 128,000 (922k max input)
#   gpt-6-astra      served by CLIProxyAPI (/v1/models, owned_by=openai; 1-token probe HTTP 200 on 2026-11-14). No window/output doc found,
#                    so the conservative 200,000 / 32,000 default applies until a source is added (12b review model, ts 1794640502.657479)
#   grok-4.7         docs.x.ai/docs/models/grok-4.7: 500,000 ctx; output NOT stated -> conservative 32,000 (aggregators say 128k-500k)
#   gemini-4-argon-high  Google docs (docs.cloud.google.com .../get-started-with-gemini-4): gemini-4-argon has a unified
#                    1,048,576 input+output limit; default output 65,536. "-high" suffix is the variant the proxy exposes.
#   gemini-3.8-flash-high  aggregators only (haimaker/guptadeepak): 1,048,576 ctx / 65,536 out; no Google doc found.
#   ag-opus / ag-sonnet  Antigravity effort variants of Claude Opus 5.5 / Sonnet 5.5
#                    (cliproxy ids claude-opus-5-5-high, claude-sonnet-5-5-high, owned_by=antigravity).
#                    Claude API models table: 1,000,000 context / 128,000 max output. 1-token probe HTTP 200 on 2026-11-08.
# Claude Code limits: CLAUDE_CODE_AUTO_COMPACT_WINDOW accepts 100000..1000000 (clamped below), and
# CLAUDE_CODE_MAX_CONTEXT_TOKENS sets the assumed window for ids that do not start with "claude-".
# Defined before dry-run so a dry launch can print the resolved id without starting a session.
# A case pattern cannot sit inside $(...): its ")" closes the substitution.
proxy_agent_alias_for_id() {
  case "$1" in
    gpt-6-luna) echo luna;;
    gpt-6.1-terra) echo terra;;
    gpt-6.1-sol) echo sol;;
    gpt-6-astra) echo astra;;
    grok-4.7) echo grok;;
    gemini-4-argon-high) echo gemini-pro;;
    gemini-4-hydrogen-xhigh) echo hydrogen;;
    gemini-4-carbon-high) echo carbon;;
    claude-opus-5-5-high) echo ag-opus;;
    claude-sonnet-5-5-high) echo ag-sonnet;;
    gemini-3.8-flash-high) echo gemini-flash;;
    claude-haiku-5-5) echo haiku;;
    claude-sonnet-5-5) echo sonnet;;
    claude-opus-5-5) echo opus;;
    claude-fable-5-2) echo fable;;
    *) echo "";;
  esac
}

resolve_model() {
  # echoes: <model_id> <window> <max_output>
  # A reasoning-suffixed Codex id (`gpt-6.2-sol(xhigh)`, an explicit --model) keeps its text and takes the window/output of its base model.
  if [[ "$1" == gpt-*\(*\) ]]; then
    local _rm_id _rm_win _rm_max
    read -r _rm_id _rm_win _rm_max < <(resolve_model "${1%%(*}")
    echo "$1 $_rm_win $_rm_max"
    return
  fi
  case "$1" in
    luna)         echo "gpt-6-luna 1050000 128000";;
    terra)        echo "gpt-6.1-terra 1050000 128000";;
    sol)          echo "gpt-6.2-sol 1050000 128000";;
    astra)        echo "gpt-6-astra 200000 32000";;
    grok)         echo "grok-4.7 500000 32000";;
    ernie)        echo "ernie-flash 1024000 921600";;
    hydrogen)     echo "gemini-4-hydrogen-xhigh 1048576 65536";;
    gemini-4-hydrogen-xhigh) echo "gemini-4-hydrogen-xhigh 1048576 65536";;
    gemini-pro)   echo "gemini-4-argon-high 1048576 65536";;
    gemini-flash) echo "gemini-3.8-flash-high 1048576 65536";;
    ag-opus)      echo "claude-opus-5-5-high 1000000 128000";;
    ag-sonnet)    echo "claude-sonnet-5-5-high 1000000 128000";;
    haiku)        echo "claude-haiku-5-5 200000 64000";;
    sonnet)       echo "claude-sonnet-5-5 200000 64000";;
    opus)         echo "claude-opus-5-5 200000 64000";;
    fable)        echo "claude-fable-5-2 200000 64000";;
    # DeepSeek direct (balance-metered, emergencies only; Rajiv D0AMF0XE6TS ts 1794806595.680589). Never in a tier list.
    # (The OpenCode Go entry deepseek-v4.1-flash is a different id and a MID tier entry: see proxy_agent_pick_tier.)
    deepseek|deepseek-flash-4.1) echo "deepseek-flash-4.1 128000 8192";;
    inkling-2-mini) echo "inkling-2-mini 262144 32000";;  # vLLM max_model_len 262144 (served 21 Nov 22:53 IST)
    pi/inkling-2-mini) echo "pi/inkling-2-mini 262144 32000";;  # pi harness on the same served Inkling (Rajiv D0AMF0XE6TS ts 1795809124.963459)
    # Sarvam Token Factory (CLIProxyAPI openai-compat "sarvam-tf"); context windows from the Sarvam /v2/models listing (23 Nov). Reasoning tokens bill as output.
    sarvam-glm-5.3|sarvam-deepseek-v4.1-flash|sarvam-kimi-k3) echo "$1 1048576 32000";;
    sarvam-105b)  echo "sarvam-105b 128000 16000";;
    sarvam-gemma4) echo "sarvam-gemma4 262144 32000";;
    # Keep the local Spark proxy window on both aliases.
    ornith-1.5-35b-a3b|qwen3.8-flash-next) echo "$1 240000 16384";;
    ultra/claude-opus-5-5|ultra/claude-sonnet-5-5|ultra/claude-haiku-5-5) echo "$1 200000 64000";;  # dev@scribie ULTRA route: same window/output as the team id
    # Direct DeepSeek: GET api.deepseek.com/models (25 Nov) reports context_window 1048576 for both ids (max_output_tokens 393216; 32000 matches the other 1M ids here).
    deepseek-direct/deepseek-flash|deepseek-direct/deepseek-v4-pro) echo "$1 1048576 32000";;
    gpt-6.2-sol)  echo "gpt-6.2-sol 1050000 128000";;  # Rajiv D0AMF0XE6TS ts 1794940288.370549; exact id only, not in any tier ladder
    gpt-6-luna|gpt-6.1-terra|gpt-6.1-sol|gpt-6-astra|grok-4.7|gemini-4-argon-high|gemini-3.8-flash-high|gemini-4-hydrogen-xhigh|claude-opus-5-5-high|claude-sonnet-5-5-high|claude-haiku-5-5|claude-sonnet-5-5|claude-opus-5-5|claude-fable-5-2)
                  resolve_model "$(proxy_agent_alias_for_id "$1")";;
    *)            echo "$1 200000 32000";;
  esac
}

# Reasoning effort for proxy lanes. Rajiv D0AMF0XE6TS thread 1795763208.280539, ts 1795770020.421749: "set all proxy agents to use high effort". This supersedes
# the gpt-6.2-sol xhigh pin (Rajiv C0ALZJHGE49 thread 1794677380.515009, ts 1795158067.051479: "put 6.2 sol xhigh agents on it"): every lane that has a reasoning knob runs at "high".
# Mechanism for non-Claude ids = the router's own: CLIProxyAPI strips a `model(level)` suffix, validates the level against the model's supported set and resolves the
# provider from the base id (probed 2026-11-27, each `<id>(high)` answered 200 with text through the router: gpt-6-luna, gpt-6.1-terra, gpt-6.1-sol, gpt-6.2-sol, gpt-6-astra,
# grok-4.7, deepseek-v4.1-flash, glm-5.3, ernie-flash, hy4-flash-free, sarvam-105b, sarvam-glm-5.3, sarvam-deepseek-v4.1-flash, sarvam-gemma4; `gpt-6.2-sol(bogus)` 400
# "valid levels: low, medium, high, xhigh, max"). Claude lanes use Claude Code's own `--effort high` instead (see the ARGS block). NOT changed, no usable knob:
# ornith/qwen (backend 404 on a suffix; MAX_THINKING_TOKENS=2048 stays), inkling-2-mini (native LAN relay, not the router), muse-spark (never launched), sarvam-kimi-k3 (org not enabled),
# deepseek / deepseek-flash-4.1 / deepseek-direct/* (gated or metered, level list not live-proven). The suffix is added ONLY where the launcher emits --model (primary ARGS,
# which the continuation reuses) and the nested Haiku/Sonnet/Opus exports. Selection, tier lists, pool caps, cooldown records, the burn gate, run state and notices all keep
# the canonical id (proxy_agent_router_identity cuts the suffix). An id that already carries a suffix is the caller's explicit choice and is left alone.
PROXY_AGENT_SOL_EFFORT="high"
PROXY_AGENT_EFFORT="high"
proxy_agent_launch_model_id() {
  case "$1" in
    gpt-6.2-sol) printf 'gpt-6.2-sol(%s)\n' "$PROXY_AGENT_SOL_EFFORT";;
    gpt-6-luna|gpt-6.1-terra|gpt-6.1-sol|gpt-6-astra|grok-4.7|deepseek-v4.1-flash|glm-5.3|ernie-flash|hy4-flash-free|sarvam-105b|sarvam-glm-5.3|sarvam-deepseek-v4.1-flash|sarvam-gemma4)
      printf '%s(%s)\n' "$1" "$PROXY_AGENT_EFFORT";;
    *) printf '%s\n' "$1";;
  esac
}

proxy_agent_print_selection() {
  local id window max_out launch
  read -r id window max_out < <(resolve_model "$MODEL")
  launch="$(proxy_agent_launch_model_id "$id")"
  printf 'proxy-agent: tier=%s model=%s reason=%s%s\n' "$SELECT_TIER" "$id" "$SELECT_REASON" "$([[ "$launch" == "$id" ]] || printf ' launch_model=%s' "$launch")" >&2
}

# $0 metering line for the local Inkling pool (no provider bill; the Spark GPU is owned hardware). Inkling only.
proxy_agent_print_metering() {
  local id _w _m
  read -r id _w _m < <(resolve_model "$MODEL")
  if [[ "$id" == pi/inkling-2-mini ]]; then
    printf 'proxy-agent: metering model=pi/inkling-2-mini pool=inkling cost_usd=0.00 route=local-spark harness=pi served_model=%s relay=%s (unmetered local GPU)\n' "${PROXY_PI_SERVED_MODEL:-inkling-2-mini}" "${INKLING_BASE_URL:-http://192.168.68.114:18120}"
    return 0
  fi
  [[ "$id" == inkling-2-mini ]] || return 0
  printf 'proxy-agent: metering model=inkling-2-mini pool=inkling cost_usd=0.00 route=local-spark relay=%s (unmetered local GPU)\n' "${INKLING_BASE_URL:-http://192.168.68.114:18120}"
}

# Cap only the proxy launch paths. In-process Agent hooks are intentionally untouched.
proxy_agent_resolve_type
REVIEW_CAP_HELPER="$(dirname "$0")/proxy-review-cap.py"
proxy_agent_review_cap() {
  case "$TYPE" in
    pm-admission-reviewer|hd-proof-qa)
      local rc=0
      if [[ -r "$REVIEW_CAP_HELPER" ]]; then
        PROXY_REVIEW_CAP_CALLER=proxy-agent python3 -I "$REVIEW_CAP_HELPER" "$1" "$TYPE" "$ROLE_BRIEF" || rc=$?
        [[ "$rc" != 76 ]] || return 76
        [[ "$rc" != 0 ]] || return 0
      fi
      printf 'proxy-agent: REVIEW_CAP_UNKNOWN type=%s reason=helper_unavailable\n' "$TYPE" >&2
      return 76;;
  esac
}
# Fence policy (Rajiv D0AMF0XE6TS thread 1795469138.551439, ts 1795483655.065659, 24 Nov: "lets just keep it only for light work"):
# PROXY_AGENT_SANDBOX=1 is for LIGHT work only (disk/file cleanup and deletion, triage, read-only investigators). Builders, provers/QA,
# admission and box lanes run unfenced: a fenced lane cannot SSH to a box or fetch. The default is unchanged (the heredoc below still
# reads an unset variable as ON); this gate only refuses an EXPLICIT fence request on a heavy type and warns when a heavy type would
# inherit the default. rc 2 = config failure (PROXY_AGENT_FAILED), never rc 75 (that queues CAPACITY_WAIT for a policy refusal).
# Runs after proxy_agent_resolve_type (pm-hotfix/pm-proof-qa compat types are gated as hd-builder/hd-proof-qa) and before any burn probe.
proxy_agent_fence_policy() {
  local sb="${PROXY_AGENT_SANDBOX:-}"
  # Inkling is fenced-only until Rajiv approves it for unfenced lanes (ts 1795072640.767149: unfenced = GPT/Claude only). A raw --model skips the tier loop's guard, so refuse here.
  # Stale since Rajiv ts 1795784407.240529 ("yes to unfenced allow"): only refuse types outside proxy_agent_inkling_eligible (Rajiv ts 1795843752.211929: test unfenced Claude Code lanes with real work).
  if [[ "$sb" == 0 && "$(proxy_agent_router_identity "$MODEL")" == inkling-2-mini ]] && ! proxy_agent_inkling_eligible; then
    printf 'PROXY_AGENT_FAILED reason=unfenced_model_ineligible model=inkling-2-mini type=%s (PROXY_AGENT_SANDBOX=0 allows only GPT/Claude, Rajiv ts 1795072640.767149; Inkling needs Rajiv approval for unfenced lanes)\n' "$TYPE" >&2
    return 2
  fi
  case "$TYPE" in
    hd-builder|hd-proof-qa|remote-qa-runner|remote-test-runner|ci-repair-agent)
      if [[ -n "$sb" && "$sb" != 0 ]]; then
        printf 'PROXY_AGENT_FAILED reason=fence_refused_heavy_lane type=%s (PROXY_AGENT_SANDBOX=%s: the fence is for light work only; builders, provers/QA, admission and box lanes cannot SSH or fetch fenced; launch with PROXY_AGENT_SANDBOX=0)\n' "$TYPE" "$sb" >&2
        return 2
      fi
      if [[ -z "$sb" ]]; then
        printf 'proxy-agent: WARNING fence policy: type=%s is a heavy lane but PROXY_AGENT_SANDBOX is unset (the launcher default is fence ON); pass PROXY_AGENT_SANDBOX=0\n' "$TYPE" >&2
      fi;;
  esac
  printf 'proxy-agent: fence policy light-work-only (PROXY_AGENT_SANDBOX=1 only for cleanup/deletion, triage, read-only investigators; builders, provers/QA, admission and box lanes unfenced) type=%s PROXY_AGENT_SANDBOX=%s\n' "$TYPE" "${sb:-unset}" >&2
}
proxy_agent_fence_policy || exit $?
# Selection can preempt an incumbent for a P0. Refuse known pressure before that side effect.
proxy_agent_memory_gate || exit $?
pa_select_rc=0
proxy_agent_select || pa_select_rc=$?
if [[ "$pa_select_rc" == 77 ]]; then
  pa_capacity_rc=0
  proxy_agent_no_capacity || pa_capacity_rc=$?
  exit "$pa_capacity_rc"
fi
[[ "$pa_select_rc" == 0 ]] || exit "$pa_select_rc"
# Direct DeepSeek emergency gate, on the CANONICAL router identity and BEFORE the dry-run return (CTO REVISE of fbdfbdc, C0ALZJHGE49
# thread 1795038046.056679, ts 1795038184.764339). The earlier gate matched the raw $MODEL after the dry-run exit, so a supported suffix
# (`deepseek-flash-4.1(high)`, `[1m]`), other case or padding skipped it while CLIProxyAPI still routed to the same direct, balance-metered
# `deepseek-api` upstream, and a dry run reported a selection the real launch would refuse. The identity is the router's own
# (proxy_agent_router_identity: lowercase, cut at the first `(` or `[`, trim); `deepseek-flash` is that upstream's own model name (deny side,
# over-matching only refuses more). `deepseek-v4.1-flash` is the OpenCode Go MID entry, a different id: it is not matched here and keeps its
# OpenCode pool-cap path. Emergencies only (Rajiv D0AMF0XE6TS ts 1794806595.680589): the override must be `rajiv:<slack ts>` (a P0:<issue> override
# no longer unlocks it: Rajiv C0ALZJHGE49 ts 1795439359.022079), the same shape the total-cap gate and proxy-burn-shadow.py accept.
proxy_agent_is_direct_deepseek() {
  local ident rid
  ident="$(proxy_agent_router_identity "$1")"
  case "$ident" in deepseek|deepseek-flash|deepseek-flash-4.1) return 0;; esac
  read -r rid _ < <(resolve_model "$ident")
  [[ "$rid" == deepseek-flash-4.1 ]]
}
if proxy_agent_is_direct_deepseek "$MODEL"; then
  if [[ "${PROXY_AGENT_CAP_OVERRIDE:-}" =~ ^rajiv:[0-9]+\.[0-9]+$ ]]; then
    echo "proxy-agent: DeepSeek emergency route for ${PROXY_AGENT_CAP_OVERRIDE}" >&2
  else
    echo "PROXY_AGENT_FAILED reason=deepseek_requires_rajiv_override (set PROXY_AGENT_CAP_OVERRIDE=rajiv:<slack ts>; a P0 override no longer unlocks it)" >&2; exit 2
  fi
fi
# A UTC-second stamp alone is not unique: several same-type proxies started in
# one second overwrite one markdown file, and delivery/jsonl follow that name.
# PROXY_AGENT_NAME (sanitized) plus this process id keeps concurrent launches apart.
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_DIR="${PROXY_AGENT_OUT_DIR:-${LUNA_OUT_DIR:-/tmp/proxy-agent}}"
mkdir -p "$OUT_DIR"
SAFE_NAME="$(printf '%s' "${PROXY_AGENT_NAME:-$TYPE}" | tr -c 'A-Za-z0-9._-' '-')"
while [[ "$SAFE_NAME" == -* ]]; do SAFE_NAME="${SAFE_NAME#-}"; done
while [[ "$SAFE_NAME" == *- ]]; do SAFE_NAME="${SAFE_NAME%-}"; done
if [[ ${#SAFE_NAME} -gt 80 ]]; then SAFE_NAME="${SAFE_NAME:0:80}"; fi
while [[ "$SAFE_NAME" == *- ]]; do SAFE_NAME="${SAFE_NAME%-}"; done
[[ -n "$SAFE_NAME" ]] || SAFE_NAME="agent"
if [[ -z "$OUT" ]]; then
  OUT="$OUT_DIR/$TYPE-$SAFE_NAME-$$-$STAMP.md"
fi
[[ "$OUT" = /* ]] || OUT="$PWD/$OUT"
LOG="${OUT%.md}.log"
DELIVERY="${OUT}.delivery"
JSONL="${OUT%.md}.jsonl"
# Direct DeepSeek bench gate (CTO REVISE of 248ae25b, ts 1795600640.261439): the ONE admission for a deepseek-direct/* start and for a --dry-run of one (a dry run takes
# a slot for PROXY_AGENT_DSD_DRYRUN_HOLD_S seconds, default 0, so concurrent previews see each other). run.sh re-admits every continuation through the same script. It
# checks the bench scope token, the stop flag, the budget and the cap, all read now under one lock. rc 75 = cap (capacity: queueing a retry is meaningful); rc 2 =
# scope, stop, budget, state or a gate failure (fail closed: no gate, no launch). Runs before the dry-run return so a preview reports what the real launch would get.
DSD_GATE="$HOME/.claude/scripts/deepseek-direct-gate.py"
DSD_GRANT="${OUT%.md}.dsd-grant"  # the gate writes the segment's --max-budget-usd here; a stale one is removed at every admission
PA_DSD_ADMITTED=0
PA_DSD_BUDGET=""
PA_DSD_NAME="${PROXY_AGENT_NAME:-proxy-$TYPE-$$}"
read -r _dsd_id _ _ < <(resolve_model "$MODEL")
if proxy_agent_is_deepseek_direct_id "$_dsd_id"; then
  _dsd_args=(admit --name "$PA_DSD_NAME" --model "$_dsd_id" --pid "$$" --jsonl "$JSONL" --log "$LOG" --grant-file "$DSD_GRANT")
  if [[ "${PROXY_AGENT_DRY_RUN:-}" == 1 ]]; then _dsd_args+=(--dry-run --hold "${PROXY_AGENT_DSD_DRYRUN_HOLD_S:-0}"); fi
  _dsd_rc=0
  python3 -I "$DSD_GATE" "${_dsd_args[@]}" >&2 || _dsd_rc=$?
  if [[ "$_dsd_rc" != 0 ]]; then
    [[ "$_dsd_rc" == 75 ]] || _dsd_rc=2
    exit "$_dsd_rc"
  fi
  if [[ "${PROXY_AGENT_DRY_RUN:-}" != 1 ]]; then
    PA_DSD_ADMITTED=1
    # The admission reserved a worst-case segment, and the cap is ENFORCED by claude itself (--max-budget-usd, set on the command below). No readable grant: no launch.
    PA_DSD_BUDGET="$(cat "$DSD_GRANT" 2>/dev/null || true)"
    if [[ ! "$PA_DSD_BUDGET" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
      printf 'PROXY_AGENT_REFUSED reason=deepseek_direct_no_grant model=%s (the gate admitted but left no readable --max-budget-usd: fail closed)\n' "$_dsd_id" >&2
      exit 2
    fi
  fi
fi
# Dry-run stops before checkout, git, credential export, tmux, or launch.
# Stdout is the path line only; model selection stays on stderr.
if [[ "${PROXY_AGENT_DRY_RUN:-}" == "1" ]]; then
  proxy_agent_review_cap preview || exit $?
  proxy_agent_print_selection
  printf 'proxy-agent: nested haiku=%s sonnet=%s opus=%s\n' "${HAIKU_MODEL:-<unset>}" "${SONNET_MODEL:-<unset>}" "${OPUS_MODEL:-<unset>}" >&2
  proxy_agent_print_metering >&2
  if [[ "$(proxy_agent_router_identity "$MODEL")" == pi/inkling-2-mini ]]; then
    printf 'PROXY_AGENT_PI_HARNESS bin=%s pi=%s served_model=%s relay=%s\n' "$HOME/.claude/scripts/pi-lane/claude" "${PROXY_PI_BIN:-/opt/homebrew/bin/pi}" "${PROXY_PI_SERVED_MODEL:-inkling-2-mini}" "${INKLING_BASE_URL:-http://192.168.68.114:18120}" >&2
  fi
  if [[ "$PM_ROLE" == "1" ]]; then
    printf 'PROXY_AGENT_ROUTING role=pm cwd=/Users/rajiv/Downloads/projects/heydonna-app\n' >&2
  else
    printf 'PROXY_AGENT_ROUTING role=dev cwd=%s\n' "$CWD" >&2
  fi
  if [[ -n "${PROXY_AGENT_EXHAUSTION_LOG:-}" || -n "${PROXY_AGENT_EXHAUSTION_OUT:-}" ]]; then
    proxy_agent_note_log_exhaustion "$MODEL" "${PROXY_AGENT_EXHAUSTION_LOG:-}" "${PROXY_AGENT_EXHAUSTION_OUT:-}" || true
  fi
  # Handoff preview (Rajiv D0AMF0XE6TS thread 1795441948.588769): a dry run shows the HANDOFF block this launch would inject. Fail-open, stderr only.
  python3 -I "$HOME/.claude/scripts/proxy-handoff.py" inject --brief "${PROXY_RESUME_ORIGINAL:-$PROMPT_FILE}" --type "$TYPE" --name "${PROXY_AGENT_NAME:-proxy-$TYPE}" --dry-run >&2 2>/dev/null || true
  printf 'PROXY_AGENT_PATHS out=%s delivery=%s jsonl=%s\n' "$OUT" "$DELIVERY" "$JSONL"
  exit 0
fi

# PM-role proxies (triage, hourly, morning brief, digest, cleanup) need PM-only skills/files:
# run them from the PM checkout with user-level settings only (no PM project hooks). (PM 2026-11-08)
if [[ "$PM_ROLE" == "1" && -z "$RESUME_NAME" ]]; then CWD="/Users/rajiv/Downloads/projects/heydonna-app"; fi
# Resolve symlinks before rejecting live slots; never use the PM checkout (except --pm-role).
[[ -d "$CWD" ]] || { echo "PROXY_AGENT_FAILED reason=checkout_missing" >&2; exit 2; }
CWD="$(cd "$CWD" && pwd -P)"
case "$CWD" in
  */heydonna-app-300[1-4]|*/heydonna-app-300[1-4]/*)
    echo "PROXY_AGENT_FAILED reason=live_or_pm_checkout" >&2; exit 2;;
  /Users/rajiv/Downloads/projects/heydonna-app)
    [[ "$PM_ROLE" == "1" ]] || { echo "PROXY_AGENT_FAILED reason=live_or_pm_checkout" >&2; exit 2; };;
esac
[[ "$(git -C "$CWD" rev-parse --show-toplevel)" == "$CWD" ]] || { echo "PROXY_AGENT_FAILED reason=not_clone_root" >&2; exit 2; }
if [[ "$PM_ROLE" != "1" && -z "$RESUME_NAME" ]]; then
  proxy_agent_restore_setup_dir "$CWD" || { echo "PROXY_AGENT_FAILED reason=setup_restore_failed" >&2; exit 2; }
fi
[[ "$PM_ROLE" == "1" || -n "$RESUME_NAME" || -z "$(git -C "$CWD" status --porcelain --untracked-files=no)" ]] || { echo "PROXY_AGENT_FAILED reason=tracked_changes" >&2; exit 2; }
# Keep the dev launch checkout on fresh main (fast-forward only; never reset). Rajiv 2026-11-08 ts 1794116888.584269.
if [[ "$PM_ROLE" != "1" && -z "$RESUME_NAME" ]]; then
  if [[ "$(git -C "$CWD" branch --show-current)" == "main" ]]; then
    git -C "$CWD" fetch -q origin main && git -C "$CWD" merge -q --ff-only origin/main >/dev/null 2>&1 \
      || echo "PROXY_AGENT_WARN reason=checkout_not_fast_forwarded cwd=$CWD" >&2
  else
    echo "PROXY_AGENT_WARN reason=checkout_not_on_main cwd=$CWD branch=$(git -C "$CWD" branch --show-current)" >&2
  fi
fi
PROMPT_FILE="$(cd "$(dirname "$PROMPT_FILE")" && pwd)/$(basename "$PROMPT_FILE")"
export PROXY_AGENT_RUN=1
# MoP bulk-read Read guard inputs (scripts/bulk_read_guard.py): the lane type, and an explicit exemption for judgment lanes.
export PROXY_AGENT_TYPE="$TYPE"
if proxy_agent_is_judgment_lane; then export BULK_READ_EXEMPT=1; fi
if [[ "$PM_ROLE" == "1" ]]; then SETTING_SOURCES="user"; else SETTING_SOURCES="user,project"; fi

# Launch resolution. Same table as the dry-run line; defined above so dry-run can print it.
read -r MODEL_ID WINDOW MAX_OUT < <(resolve_model "$MODEL")
# MODEL_ID stays canonical (run state, notices, stop relay, cooldown records); LAUNCH_MODEL carries the reasoning-effort suffix and is what --model receives.
LAUNCH_MODEL="$(proxy_agent_launch_model_id "$MODEL_ID")"
# Emergency Muse Spark launches are logged (primary model and any nested alias that resolved to it). Best effort, never blocks a launch.
proxy_agent_log_emergency_muse() {
  local role="$1" id="$2" reason
  proxy_agent_is_emergency_muse "$id" || return 0
  reason="${SELECT_REASON:-none}"
  { mkdir -p "$HOME/.claude/state" \
      && printf '%s EMERGENCY_MUSE role=%s name=%s type=%s tier=%s model=%s reason=%s\n' \
        "$(date -u +%FT%TZ)" "$role" "${PROXY_AGENT_NAME:-$TYPE}" "$TYPE" "${SELECT_TIER:-}" "$id" "$reason" \
        >> "$HOME/.claude/state/proxy-emergency-muse.log"; } 2>/dev/null || true
}
proxy_agent_log_emergency_muse primary "$MODEL_ID"
proxy_agent_log_emergency_muse haiku "${HAIKU_MODEL:-}"
proxy_agent_log_emergency_muse sonnet "${SONNET_MODEL:-}"
proxy_agent_log_emergency_muse opus "${OPUS_MODEL:-}"
case "$MODEL" in
  ag-opus|ag-sonnet|luna|terra|sol|astra|grok|hydrogen|ernie|gemini-pro|gemini-flash|gpt-6-luna|gpt-6.1-terra|gpt-6.1-sol|gpt-6.2-sol|gpt-6.2-sol\(*\)|gpt-6-astra|grok-4.7|gemini-4-argon-high|gemini-3.8-flash-high|gemini-4-hydrogen-xhigh|claude-opus-5-5-high|claude-sonnet-5-5-high|haiku|sonnet|opus|fable|claude-haiku-5-5|claude-sonnet-5-5|claude-opus-5-5|claude-fable-5-2) ;;
  ultra/claude-opus-5-5|ultra/claude-sonnet-5-5|ultra/claude-haiku-5-5) ;;  # dev@scribie ULTRA credential via the CLIProxyAPI `ultra` prefix route
  deepseek-direct/deepseek-flash|deepseek-direct/deepseek-v4-pro) ;;  # direct DeepSeek via the CLIProxyAPI openai-compat provider "deepseek-direct" (prefix route); window from resolve_model
  pi/inkling-2-mini) ;;  # pi harness on local Inkling (opt-in, explicit --model only, never a tier entry; Rajiv D0AMF0XE6TS ts 1795809124.963459)
  inkling-2-mini) ;;  # local Inkling 2 Mini (DGX Spark vLLM, native Anthropic API via LAN relay :18120; Rajiv ts 1795741969.632649), 262144-token window
  ornith-1.5-35b-a3b|qwen3.8-flash-next) ;; # same local Spark vLLM service via CLIProxyAPI
  hy4-flash-free|deepseek-v4.1-flash|glm-5.3|muse-spark-1.3-contributor) ;;  # OpenCode Go via CLIProxyAPI; conservative 200000/32000 window until a source is added
  sarvam-glm-5.3|sarvam-deepseek-v4.1-flash|sarvam-105b|sarvam-gemma4|sarvam-kimi-k3) ;;  # Sarvam Token Factory via CLIProxyAPI openai-compat "sarvam-tf"; windows from resolve_model
  deepseek|deepseek-flash-4.1) ;;  # direct DeepSeek: the rajiv:<ts> gate (canonical identity, decorated forms included) runs before the dry-run return above
  *) echo "proxy-agent: model '$MODEL' not in alias table; using 200000-token window (warning)" >&2;;
esac
# Auto-compact window is capped by Claude Code at 1,000,000 tokens.
AUTO_COMPACT=$(( WINDOW > 1000000 ? 1000000 : WINDOW ))

[[ -s "$PROMPT_FILE" ]] || { echo "PROXY_AGENT_FAILED reason=prompt_file_missing_or_empty path=$PROMPT_FILE" >&2; exit 2; }

AGENT_FILE=""
for cand in "$CWD/.claude/agents/$TYPE.md" "$HOME/.claude/agents/$TYPE.md" "/Users/rajiv/Downloads/projects/heydonna-app/.claude/agents/$TYPE.md"; do
  [[ -f "$cand" ]] && { AGENT_FILE="$cand"; break; }
done
[[ -n "$AGENT_FILE" ]] || { echo "PROXY_AGENT_FAILED reason=agent_definition_not_found type=$TYPE" >&2; exit 2; }

# Split frontmatter: body -> system prompt; `tools:` -> --allowedTools (when present and not '*').
BODY="$(awk 'BEGIN{fm=0} NR==1&&/^---$/{fm=1;next} fm==1&&/^---$/{fm=2;next} fm!=1{print}' "$AGENT_FILE")"
TOOLS="$(awk 'NR==1&&/^---$/{fm=1;next} fm==1&&/^---$/{exit} fm==1&&/^tools:/{sub(/^tools:[ ]*/,"");print}' "$AGENT_FILE" | tr -d '[]"' )"

# CLIProxyAPI env, scoped to this child process only. Never echo the key.
# shellcheck disable=SC1091
[[ -r "$HOME/.config/cliproxyapi/client.env" ]] || { printf 'PROXY_AGENT_FAILED reason=client_env_unavailable\n' >&2; exit 2; }
source "$HOME/.config/cliproxyapi/client.env" || { printf 'PROXY_AGENT_FAILED reason=client_env_invalid\n' >&2; exit 2; }
export ANTHROPIC_BASE_URL="${CLIPROXY_BASE_URL:-http://127.0.0.1:8317}"
export ANTHROPIC_AUTH_TOKEN="$CLIPROXY_API_KEY"
unset ANTHROPIC_API_KEY
# S129: nested models come from the pre-launch selector (or the static fallback when --model is explicit).
# An empty alias (burn-refused for a capped role) exports a sentinel that is not a model id, so a nested call fails at the
# proxy instead of unsetting the alias (which would let Claude Code fall back to its built-in id, unchecked).
# A nested pick that lands on gpt-6.2-sol runs at the same effort as the primary (proxy_agent_launch_model_id; sentinels and other ids pass through).
export ANTHROPIC_DEFAULT_HAIKU_MODEL="$(proxy_agent_launch_model_id "${HAIKU_MODEL:-burn-refused-haiku}")"
export ANTHROPIC_DEFAULT_SONNET_MODEL="$(proxy_agent_launch_model_id "${SONNET_MODEL:-burn-refused-sonnet}")"
export ANTHROPIC_DEFAULT_OPUS_MODEL="$(proxy_agent_launch_model_id "${OPUS_MODEL:-burn-refused-opus}")"
export CLAUDE_CODE_ATTRIBUTION_HEADER=0
export PROXY_AGENT=1
# Context sizing for the selected model (Claude Code docs: env-vars, model-config).
export CLAUDE_CODE_MAX_CONTEXT_TOKENS="$WINDOW"
export CLAUDE_CODE_AUTO_COMPACT_WINDOW="$AUTO_COMPACT"
export CLAUDE_CODE_MAX_OUTPUT_TOKENS="$MAX_OUT"
# Per-lane thinking budget for the local Spark model. Qwen 3.8 Flash Next runs with MAX_THINKING_TOKENS 2048 on the dev slots
# (launch-dev-slot-claude.sh qwen38-next, SPARK_MAX_THINKING_TOKENS=2048): its reasoning budget is small enough that a larger
# default eats the 16384-token output window. Only ever a DEFAULT here, so a caller's explicit numeric env still wins.
if [[ "$MODEL_ID" == ornith-1.5-35b-a3b || "$MODEL_ID" == qwen3.8-flash-next ]] && [[ -z "${MAX_THINKING_TOKENS:-}" ]]; then
  export MAX_THINKING_TOKENS=2048
fi
# Inkling: native Claude Code against the Spark LAN relay (attempt-5 recipe, Rajiv ts 1795741969.632649). The CLIProxyAPI key is
# replaced so it is never sent to the relay; nested aliases stay on inkling (the relay serves nothing else). AUTH_TOKEN, not API_KEY:
# the continuation runner unsets ANTHROPIC_API_KEY.
if [[ "$MODEL_ID" == inkling-2-mini ]]; then
  export ANTHROPIC_BASE_URL="${INKLING_BASE_URL:-http://192.168.68.114:18120}"
  export ANTHROPIC_AUTH_TOKEN=local-only
  export ANTHROPIC_DEFAULT_HAIKU_MODEL=inkling-2-mini ANTHROPIC_DEFAULT_SONNET_MODEL=inkling-2-mini ANTHROPIC_DEFAULT_OPUS_MODEL=inkling-2-mini
  export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1 DISABLE_AUTOUPDATER=1
  export CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000
fi
# pi harness: the CLIProxyAPI key never reaches the pi child (local relay only). PROXY_PI_* names survive the run.sh env transfer.
if [[ "$MODEL_ID" == pi/inkling-2-mini ]]; then
  export ANTHROPIC_BASE_URL="${INKLING_BASE_URL:-http://192.168.68.114:18120}"
  export ANTHROPIC_AUTH_TOKEN=local-only
  export PROXY_PI_BASE_URL="${INKLING_BASE_URL:-http://192.168.68.114:18120}" PROXY_PI_BIN="${PROXY_PI_BIN:-/opt/homebrew/bin/pi}"
  export PROXY_PI_SERVED_MODEL="${PROXY_PI_SERVED_MODEL:-inkling-2-mini}"
fi
# -p mode kills background subagents 10m after the last turn; proxy runs own their own bg work (13056 bisect lost 11-08).
export CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="${CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS:-0}"

# Load user + clone project settings, excluding local MoP relays.
# PROXY_AGENT_RUN suppresses reporting side effects, never safety guards.
# Retain the PM project's safety subset as extra settings even when the clone's
# settings contain no such guards. The deny rules below remain unchanged.
SAFETY_SETTINGS="$(mktemp "${TMPDIR:-/tmp}/proxy-agent-safety.XXXXXX")"
# Report-only helpers (heartbeat/hourly) may not act on CI/PR lanes. On 11-16 02:00 IST a heartbeat
# helper ran an unauthorized "gh run rerun" for #13844 (Rajiv D0AMF0XE6TS 1794787507.634289; PM trace 12:10 IST).
_HELPER_READONLY=0
if [[ "${PROXY_AGENT_NAME:-}" == *heartbeat* || "${PROXY_AGENT_NAME:-}" == *hourly* ]] || head -1 "$PROMPT_FILE" 2>/dev/null | grep -qiE '^MODE:[[:space:]]*(heartbeat|hourly)'; then _HELPER_READONLY=1; fi
# No PM-admission grant here (CTO REVISE of 707e4c1, C0ALZJHGE49 thread 1795038046.056679, ts 1795038184.764339): a brief's first line is
# lane-authored text, so it cannot lift the read-only lane's CI admission deny. Read-only helpers stay denied pm-admit-ci.sh; admission runs
# through the existing trusted owner (the PM pane or its in-process agent), never a read-only proxy lane.
HELPER_READONLY="$_HELPER_READONLY" PROXY_AGENT_TYPE_FOR_SANDBOX="$TYPE" PROXY_AGENT_SANDBOX="${PROXY_AGENT_SANDBOX:-1}" python3 - "/Users/rajiv/Downloads/projects/heydonna-app/.claude/settings.json" "$SAFETY_SETTINGS" <<'PY'
import json, sys
src, out = sys.argv[1], sys.argv[2]
want = ("block-cto-mention-without-ladder", "block-invalid-backlog-issue-create",
        "block-status-todo-without-ready-pool", "block-missing-directive-contract-issue-create",
        "block-modal-secret-create", "block-raw-tmux-slot")
keep = []
try:
    for g in json.load(open(src)).get("hooks", {}).get("PreToolUse", []):
        hs = [h for h in g.get("hooks", []) if any(w in h.get("command", "") for w in want)]
        if hs:
            keep.append({"matcher": g.get("matcher", ""), "hooks": hs})
except Exception:
    pass
keep.append({"matcher": "Bash", "hooks": [{"type": "command",
             "command": "bash /Users/rajiv/.claude/hooks/block-force-push-rebase.sh"}]})
# Deletion guard (Rajiv 2026-11-30, same class as the PM pane's guard): every lane (fenced or not) may only delete
# under /tmp (or via the allowlisted trash helper). Without this, unfenced lanes had NO delete protection and fenced
# lanes relied on the PreToolUse hook failing to see Python/Node deletes. The wrapper exits 0 when the script is
# missing (a hook exit 2 would block every Bash call).
keep.append({"matcher": "Bash", "hooks": [{"type": "command",
             "command": "bash /Users/rajiv/.claude/hooks/pretooluse-reason-wrapper.sh /Users/rajiv/.claude/hooks/block-rm-rf-with-clean-next-hint.py"}]})
# MoP bulk-read guard (Rajiv D0AMF0XE6TS ts 1795287629.063499; PM 22 Nov 00:54 IST: proxy lanes must load it). It redirects a >400-line Read or lone
# cat/head/tail without offset/limit to bulk-read, for routine lanes only: the hook exempts judgment/P0 lanes (BULK_READ_EXEMPT, PROXY_AGENT_TYPE) and
# fails open. The wrapper exits 0 when the script is missing (a hook exit 2 would block every Read and Bash).
_guard = "/Users/rajiv/.local/share/master-of-panes/current/scripts/bulk_read_guard.py"
_guard_cmd = "bash -c 'f=\"$1\"; if [ -f \"$f\" ]; then python3 -I \"$f\"; fi; exit 0' _ " + _guard
for _matcher in ("Read", "Bash"):
    keep.append({"matcher": _matcher, "hooks": [{"type": "command", "command": _guard_cmd, "timeout": 8}]})
# P0 preemption fence (CTO C0ALZJHGE49 thread 1795441441.525659, ts 1795441848.817099): a lane that proxy-preempt.py has fenced may not START a push or a
# PR action (git push, gh pr create/merge/edit/ready, pm-admit-ci.sh). The wrapper exits 2 (block) only when proxy-fence.py says so; a missing script or any
# other result passes (fail open). Box leases are gated inside remote-test-box.sh / remote-browser-box.sh / rtb-pool-lease.py. Applies to lanes launched
# after this change (the settings file is generated per launch).
_fence = "/Users/rajiv/.claude/scripts/proxy-fence.py"
_fence_cmd = "bash -c 'f=\"$1\"; if [ -f \"$f\" ]; then python3 -I \"$f\" hook; rc=$?; [ \"$rc\" = 2 ] && exit 2; fi; exit 0' _ " + _fence
keep.append({"matcher": "Bash", "hooks": [{"type": "command", "command": _fence_cmd, "timeout": 8}]})
import os
deny = ["Bash(git reset --hard*)", "Bash(git restore *)",
        "Bash(gh pr merge *)", "Bash(git push --force*)",
        "Bash(git push -f*)"]
deny += ["Bash(ssh *localhost*)", "Bash(ssh *127.0.0.1*)", "Bash(ssh *::1*)", "Bash(ssh *0.0.0.0*)",
         "Bash(ssh *heydonna.local*)", "Bash(ssh *heydonna *)", "Bash(ssh heydonna)", "Bash(ssh *192.168.68.111*)",
         "Bash(ssh *ProxyCommand*)", "Bash(ssh *LocalCommand*)", "Bash(ssh *PermitLocalCommand*)",
         "Bash(*ssh *localhost*)", "Bash(*ssh *127.0.0.1*)", "Bash(*ssh *192.168.68.111*)", "Bash(*ssh *heydonna.local*)"]
# ^ Rajiv ts 1795017876.764629: Remote Login stays on, so ssh back to this Mac is denied (it would run outside the fence).
if os.environ.get("HELPER_READONLY") == "1":
    deny += ["Bash(gh run rerun*)", "Bash(gh run cancel*)", "Bash(gh workflow run*)",
             "Bash(gh pr ready*)", "Bash(gh pr close*)", "Bash(gh pr edit*)",
             "Bash(*pm-admit-ci.sh*)", "Bash(git push*)"]
# Bash sandbox for proxy agents only (this --settings file). Not the PM pane.
# Rajiv DM D0AMF0XE6TS thread 1795004502.133389, ts 1795006580.326659; layer 2 approved
# ("ok", ts 1795011133.027879): agents must not delete directories with Python shutil.
# bypassPermissions (--dangerously-skip-permissions) leaves the sandbox off unless
# allowUnsandboxedCommands is false. No repo root, no $HOME and no .git entry is writable;
# only the paths below are. Network is unrestricted (see below).
# enableWeakerNetworkIsolation lets Go/Security-framework clients (gh) reach trustd for
# TLS verification (the 2026-11-18 x509 OSStatus -26276 failure). GH_TOKEN is exported by
# the runner outside the sandbox (see run.sh generation), never logged.
# Only these commands run outside the sandbox: the two remote-box scripts and lane-worktree.sh (worktree add/remove must
# write the main repo's .git, so it goes through that helper, which only touches /private/tmp/<lane>-* worktrees, runs
# git with hooks suppressed and never removes an unregistered path). Raw "ssh *" and "git worktree *" (plain or RTK
# rewritten) are NOT excluded any more (CTO REVISE on f203baec, C0ALZJHGE49 thread 1795015806.949919, ts 1795015902.846089):
# lanes reach remote boxes only through remote-test-box.sh / remote-browser-box.sh. gh and interpreters (python, node,
# bash, npm) are never excluded.
allow_write = [
    "/tmp",
    "/private/tmp",
    # Browser QA disposable-Convex lease records (remote-qa-convex.py); pq14072e BLOCKED 2026-11-19 04:32 IST on EPERM.
    "/Users/rajiv/.heydonna/qa-convex-leases",
    "/Users/rajiv/.npm",
    "/Users/rajiv/.bun",
    "/Users/rajiv/.cache",
    "/Users/rajiv/.claude/state",
    "/Users/rajiv/.claude/projects",
    "/tmp/proxy-agent",
    "/tmp/agent-progress",
]
# Codex review companion (CODEX_HOME=~/.codex-companions, set in user settings env). Fenced reviewer/builder lanes failed with
# "EPERM initializing ~/.codex-companions" (bd14102c, rw14103, 2026-11-18/19) because the app-server writes its sqlite/log/session
# state there. Only the roles that run the companion get it; nothing else is widened. Its other writes already fit the list above
# (markers under /tmp/codex-app-*.txt and /tmp/codex-review-companion, plan history under ~/.claude/state/codex-review-companion);
# the skill dir is read-only. ~/.codex (auth.json symlink target) is NOT writable: no credential-store write access.
# CTO REVISE of 707e4c1 (C0ALZJHGE49 thread 1795038046.056679, ts 1795038184.764339): that first grant covered the WHOLE home, which also holds
# the shared model/routing config (config.toml, codex-router/, models_cache.json), the auth store (auth.json symlink and its backups),
# the rules/skills/plugins links, memories/, agents/ and RUNBOOK.md, so any planner/builder/reviewer lane could rewrite the model, effort or
# sandbox mode every companion review runs under, or swap the auth link. The grant is now RUNTIME STATE ONLY: the directories the app-server
# creates files in while it runs, its root-level sqlite stores (+ WAL/SHM siblings), the session index and its lock files. Anything not listed
# stays read-only; if a companion run hits EPERM on another runtime path, add that exact path here, never the home or a config path.
_COMPANION_ROLES = ("codex-diag-reviewer", "codex-plan-reviewer", "codex-code-reviewer", "codex-qa-reviewer",
                    "codex-arch-reviewer", "hd-planner", "hd-builder", "hd-proof-qa", "pm-hotfix", "pm-proof-qa")
if os.environ.get("PROXY_AGENT_TYPE_FOR_SANDBOX", "") in _COMPANION_ROLES:
    import glob
    _ch = "/Users/rajiv/.codex-companions"
    allow_write += [_ch + "/" + _d for _d in ("sqlite", "sessions", "shell_snapshots", "thread-writer-locks", "log", "ipc", "tmp",
                                              "cache", "rollout-migrations")]
    # Root-level stores carry a schema version in the name (state_5, logs_2, ...), so enumerate what exists at launch time.
    for _db in sorted(glob.glob(_ch + "/*.sqlite")):
        allow_write += [_db, _db + "-wal", _db + "-shm"]
    allow_write += [_ch + "/session_index.jsonl", _ch + "/.sqlite-maintenance.lock"]
    allow_write += [_ch + "/.tmp/" + _n for _n in ("plugins.sync.lock", "rollout-compression.lock", "rollout-maintenance.lock")]
excluded_commands = [
    "~/.claude/scripts/remote-test-box.sh *",
    "/Users/rajiv/.claude/scripts/remote-test-box.sh *",
    "~/.claude/scripts/remote-browser-box.sh *",
    "/Users/rajiv/.claude/scripts/remote-browser-box.sh *",
    # Browser QA wrapper: provisions disposable Convex (management API) + drives remote-browser-box; same class as the
    # box scripts above. pq14072e/f BLOCKED 2026-11-19 04:32/04:40 IST (lease writes, Convex node probes) inside the fence.
    "~/.claude/scripts/remote-qa-spec.sh *",
    "/Users/rajiv/.claude/scripts/remote-qa-spec.sh *",
    # bulk-read cannot run inside the fence (live probe 22 Nov 01:40 IST: the loopback CLIProxyAPI router is "Operation not permitted" and
    # ~/.local/share/master-of-panes/bulk-read is not writable). Exempt: ONLY this absolute launcher in the release directory (CTO REVISE
    # C0ALZJHGE49 ts 1795293836.257189), never the bare command or a link. Its shebang is the fixed Apple python3 with -IS, it scrubs the environment,
    # binds the router route itself, and enforces the input boundary BEFORE opening anything (tracked source in an approved checkout or registered
    # worktree, restricted classes, size caps, pinned destinations, the DISABLED marker at entry, one hard deadline). code-write is NOT excluded.
    "/Users/rajiv/.local/share/master-of-panes/current/scripts/bulk-read-lane *",
    # Rajiv D0AMF0XE6TS ts 1795017876.764629: exempt ssh; ssh back to this Mac is denied by the permission rules below.
    "ssh *",
]
# Network is intentionally NOT restricted (Rajiv 2026-11-30, steer 1): the sandbox is only for preventing runaway
# deletes. The installed Claude Code (2.1.332) applies no network filtering when the sandbox.network key is absent
# (needsNetworkRestriction = false), which keeps the write fence intact while leaving the network open. The earlier
# 6-host allowlist was dropped because it is the failure mode behind the 2026-11-30 fenced-lane GitHub failures
# ("Proxy CONNECT aborted" / "127.0.0.1:<port> refused"): a strict allowlist with no TTY prompt denies every host
# outside the list, and the list never matched what the lane actually needed. Not adding more hosts.
# Ops-repair lanes must write MoP/autoscaler repos, ~/.claude/scripts and restart launchd (sandbox9 BLOCKED
# 2026-11-18 21:03 IST: "Sandbox denies MoP repository metadata writes and launchd access"). They run
# unsandboxed; deletion/cleanup briefs never go to these types (launch-agent rule, Rajiv ts 1795011960.567969).
_ops_lane = (os.environ.get("PROXY_AGENT_TYPE_FOR_SANDBOX", "") in ("mop-main-repair", "autoscaler-main-repair", "pm-ops-tooling", "pm-triage-agent", "pm-backlog-promoter", "cleanup-pr-runner")  # cleanup-pr-runner: state lane (pm-ops.db, receipts, retros); deletions = own git worktrees + merged branches only (Rajiv D0AMF0XE6TS ts 1795070120.628959)
             or os.environ.get("HELPER_READONLY") == "1")
# Ops/state lanes (MoP + autoscaler repair, PM ops tooling, triage, heartbeat/hourly helpers) must write ~/.claude
# state (pm-ops.db, state files) and restart launchd. Claude Code's sandbox protects .claude paths even when they are
# allow-listed (21:06 IST heartbeat: 16 ops failed with EPERM / "unable to open database file"), so these lanes run
# unsandboxed. Cleanup/deletion briefs never go to these types (launch-agent rule, Rajiv ts 1795011960.567969).
# 2026-11-18 21:08 IST PM: fence was made OPT-IN until the lane-worktree.sh helper is proven through this launcher
# (CTO REVISE on f203baec); the 21:17 live edit below made it default-ON again (Rajiv "sandbox now") and the helper
# rework leaves that default untouched. Compound commands ("cd x && git worktree add ...") don't match the exclusion
# patterns, so the always-on fence broke ordinary lanes (mm14039b) and the 21:06 heartbeat. Cleanup/deletion lanes MUST
# launch with PROXY_AGENT_SANDBOX=1 (launch-agent rule).
_fence_on = (os.environ.get("PROXY_AGENT_SANDBOX", "0") == "1") and not _ops_lane  # opt-in ONLY: cleanup/deletion lanes (launch-agent rule) keep the write fence. 2026-11-30: the fence no longer restricts the network (network key omitted), so the write fence is filesystem-only and git/clone/push work under it. Was: opt-in with a 6-host network allowlist that broke GitHub access.
json.dump({"hooks": {"PreToolUse": keep},
           "permissions": {"deny": deny},
           "sandbox": {
               "enabled": _fence_on,
               "failIfUnavailable": _fence_on,
               "autoAllowBashIfSandboxed": True,
               "allowUnsandboxedCommands": False,
               "enableWeakerNetworkIsolation": True,
               "excludedCommands": excluded_commands,
               "filesystem": {
                   "allowWrite": allow_write,
                   "denyWrite": [],
                   "denyRead": [],
               },
           }}, open(out, "w"))
PY
# Hard total cap on live long-running proxies (S143; Rajiv D0AMF0XE6TS thread 1794659684.547559, ts 1794661097.599409: "dial things down and keep all accounts within limits"). Reviewers are exempt so 12b is never blocked; override with PROXY_AGENT_TOTAL_CAP.
PROXY_AGENT_TOTAL_CAP="${PROXY_AGENT_TOTAL_CAP:-8}"
# Override gate (Rajiv D0AMF0XE6TS thread 1794659684.547559; side-agent review 19:14 IST: three overrides in one evening meant the cap didn't hold).
# An env PROXY_AGENT_TOTAL_CAP above the dialed cap is honoured ONLY with PROXY_AGENT_CAP_OVERRIDE="rajiv:<slack ts>" (a P0 override no longer counts); every use is logged.
_dialed_total="$(sed -n 's/^PROXY_AGENT_TOTAL_CAP=\([0-9][0-9]*\)$/\1/p' "$HOME/.claude/state/proxy-caps.env" 2>/dev/null | head -1)"; _dialed_total="${_dialed_total:-8}"
if [[ -n "$_PROXY_TOTAL_CAP_ENV" && "$_PROXY_TOTAL_CAP_ENV" -gt "$_dialed_total" ]]; then
  if [[ "${PROXY_AGENT_CAP_OVERRIDE:-}" =~ ^rajiv:[0-9]+\.[0-9]+$ ]]; then
    printf '%s %s name=%s type=%s cap=%s->%s reason=%s\n' "$(date -u +%FT%TZ)" OVERRIDE "${PROXY_AGENT_NAME:-}" "$TYPE" "$_dialed_total" "$_PROXY_TOTAL_CAP_ENV" "$PROXY_AGENT_CAP_OVERRIDE" >> "$HOME/.claude/state/proxy-cap-overrides.log"
  else
    printf 'proxy-agent: cap override ignored (needs PROXY_AGENT_CAP_OVERRIDE=rajiv:<ts>; a P0 override no longer raises the cap); using dialed cap %s\n' "$_dialed_total" >&2
    PROXY_AGENT_TOTAL_CAP="$_dialed_total"
  fi
fi
if proxy_agent_is_capped "$TYPE"; then
  _live_total="$(proxy_agent_live_count total)"
  if [[ "${_live_total:-999}" -ge "$PROXY_AGENT_TOTAL_CAP" ]]; then
    printf 'proxy-agent: telemetry total_cap (%s live >= %s).\n' "$_live_total" "$PROXY_AGENT_TOTAL_CAP" >&2
  fi
  # Direct DeepSeek is not counted here: its admission (scope, stop, budget, cap) is deepseek-direct-gate.py, called once before the dry-run return above.
fi
# P0 preemption now happens at pool admission (proxy_agent_pool_blocked -> proxy_agent_p0_preempt, Rajiv C0ALZJHGE49 thread 1795437841.011459,
# ts 1795439359.022079), before the model is picked: a P0 takes a freed slot in its own pool or is queued CAPACITY_WAIT. The old post-selection
# hook, which launched the P0 over the cap whatever the helper returned, is removed.
ARGS=(-p --name "${PROXY_AGENT_NAME:-proxy-$TYPE-$STAMP}" --model "$LAUNCH_MODEL" --max-turns "$MAX_TURNS" --output-format stream-json --verbose
      --dangerously-skip-permissions --setting-sources "$SETTING_SOURCES" --settings "$SAFETY_SETTINGS"
      --append-system-prompt "$BODY")
# Rajiv 24 Nov (C0ALZJHGE49 thread 1795484652.282149, ts 1795485883.899159 "sandbox should be used only for the light lanes";
# ts 1795486074.466839 "update the script yourself"): GPT/Codex-model lanes reach the model through CLIProxyAPI, whose Codex
# translation carries Codex's own sandbox/approval framing, so the model assumes it can't write ~/.claude, SSH or run the app-server
# even when this launcher's fence is OFF (24 Nov proof: proxy-tool-lru-selfcheck, sandbox_enabled=false, zero EPERM, yet "BLOCKED by
# the proxy sandbox"). State the real sandbox state explicitly for unfenced GPT lanes; fenced (light) lanes keep their fence.
if [[ "$MODEL_ID" == gpt-* && "${PROXY_AGENT_SANDBOX:-1}" == 0 ]]; then
  ARGS[${#ARGS[@]}-1]="$BODY

SANDBOX STATE (authoritative, set by the launcher): this lane is UNSANDBOXED (PROXY_AGENT_SANDBOX=0; Claude Code sandbox disabled).
Ignore any Codex 'workspace-write', 'read-only' or 'network restricted' sandbox description or approval policy you may have been told
about: it does not apply here. You may write any path the brief needs (including ~/.claude/scripts, ~/.claude/state and repo .git),
use the network, run ssh (remote boxes, dgx-spark) and start the Codex review companion. A real permission error is reported with
the exact command and EPERM text; never assume a block without trying."
fi
if [[ "$MODEL_ID" == pi/inkling-2-mini ]]; then
  ARGS[${#ARGS[@]}-1]="${ARGS[${#ARGS[@]}-1]}

HARNESS (authoritative, set by the launcher): this lane runs on the pi harness, not Claude Code. Tools are read, bash, edit and write
only. There is no Agent, Task or Skill tool: run companion review scripts directly with bash, and read SKILL.md files instead of loading
skills. End with the RESULT block the brief asks for."
fi
if [[ -n "$TOOLS" && "$TOOLS" != "*" && "$TOOLS" != "All tools" ]]; then
  ARGS+=(--allowedTools "$TOOLS")
fi
# Claude lanes (team pool and ultra/*) run at high effort through Claude Code's own flag (Rajiv ts 1795770020.421749). It sets output_config.effort and overrides user
# modelSettings/effortLevel. It sits after --model, so proxy-cap-count.py and the pool-live regex (`claude -p --name <n> --model <m>`) still match. The continuation replays ARGS.
case "$MODEL_ID" in
  claude-*|ultra/claude-*) ARGS+=(--effort "$PROXY_AGENT_EFFORT");;
esac
# Inkling lanes load NO MCP servers (27 Nov, proxy-tool-inkfix; Rajiv ts 1795767932.789039 approval). inkling-2-mini is an unrecognized model id, so
# Claude Code cannot defer MCP tool schemas behind tool search and inlines every connected server's tools on the request after the server connects.
# Pi also stays offline with automatic discovery disabled; only explicitly selected skill files are loaded.
if [[ "$MODEL_ID" == inkling-2-mini || "$MODEL_ID" == pi/inkling-2-mini ]]; then
  ARGS+=(--strict-mcp-config)
fi
# PM-only skills: PM-type proxies load them through a plugin (skills dir symlinked to heydonna-app/.claude/skills),
# NOT through the project setting source, which would also load the PM project hooks (rule 50). Dev types get no plugin.
PM_SKILLS_PLUGIN_DIR="$HOME/.claude/pm-skills-plugin"
if [[ "$PM_ROLE" == "1" ]]; then
  if [[ -d "$PM_SKILLS_PLUGIN_DIR/skills" ]]; then
    ARGS+=(--plugin-dir "$PM_SKILLS_PLUGIN_DIR")
  else
    echo "PROXY_AGENT_WARN reason=pm_skills_plugin_missing dir=$PM_SKILLS_PLUGIN_DIR" >&2
  fi
  PM_REPO_SKILLS="$HOME/Downloads/projects/heydonna-app/.claude/skills"
  SKILL_NOTE_DIRS="$PM_REPO_SKILLS (PM-only skills) or ~/.claude/skills (shared skills)"
else
  SKILL_NOTE_DIRS="the main checkout .claude/skills or ~/.claude/skills"
fi
# Local Spark lanes (Ornith, the Qwen alias, and Inkling) get a skill ALLOWLIST via skillOverrides, the same mechanism as the old
# Spark dev slots (Rajiv D0AMF0XE6TS ts 1795287887.987329 "restrict the skills will leave more context for work"; ts 1795287991.318829 "recall
# skillOverrides. that was used before on the spark slots."). ~1,400 discovered skills → ~26 "on" (~/.claude/scripts/inkling-skill-overrides.py),
# merged into this lane's --settings file. Other skills can still be read directly as SKILL.md files. Failure to generate leaves the default
# (all skills), fail-open. The merge is an ATOMIC temp-file + rename (CTO REVISE on 20ec646, ts 1795312540.092029): this file can carry the
# sandbox and PreToolUse hooks, so it is never opened for writing in place; a failed write leaves the original byte-identical.
# All proxy lanes use this SAME generator (Rajiv ts 1795698742.957419). The selected agent doc and original brief
# are also the inputs for pi's file index, so explicit and transitive skill references work in both harnesses.
_skill_args=(--agent-file "$AGENT_FILE" --brief "${PROXY_RESUME_ORIGINAL:-$PROMPT_FILE}")
if [[ "$PM_ROLE" != "1" ]]; then _skill_args+=(--cwd "$CWD"); fi
if [[ "${PROXY_AGENT_SKILL_ALLOWLIST:-1}" != 0 ]]; then
  if _frag="$(python3 -I "$HOME/.claude/scripts/proxy-skill-overrides.py" "${_skill_args[@]}" 2>/dev/null)" && [[ -n "$_frag" ]]; then
    FRAG="$_frag" python3 - "$SAFETY_SETTINGS" <<'PY' || echo "PROXY_AGENT_WARN reason=skill_overrides_merge_failed" >&2
import json, os, sys, tempfile
p = sys.argv[1]
d = json.load(open(p))
d.update(json.loads(os.environ["FRAG"]))
data = json.dumps(d)
# CTO REVISE on 20ec646 (C0ALZJHGE49 thread 1795312317.789329, ts 1795312540.092029): this file carries the sandbox and PreToolUse settings, so it is
# never opened for writing in place. Serialize first, write a private temp file in the SAME directory, fsync it, and rename it over the settings file
# only after the whole write succeeded. A failed or interrupted write leaves the original byte-identical (the temp file is removed).
fd, tmp = tempfile.mkstemp(prefix=os.path.basename(p) + ".", suffix=".tmp", dir=os.path.dirname(os.path.abspath(p)))
try:
    with os.fdopen(fd, "w") as fh:
        fh.write(data)
        fh.flush()
        if hasattr(os, "fsync"):
            os.fsync(fh.fileno())
    os.chmod(tmp, os.stat(p).st_mode & 0o7777)
    os.replace(tmp, p)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY
  else
    echo "PROXY_AGENT_WARN reason=skill_overrides_unavailable" >&2
  fi
fi

# Measure after launch preparation and before consuming a review round or starting tmux.
# A refusal reaches the launcher's EXIT trap and preserves the existing capacity-wait path.
proxy_agent_memory_gate || exit $?

# Persist a private runner, not credentials in tmux's command line/global env.
JOB_DIR="$(mktemp -d "${TMPDIR:-/tmp}/proxy-agent-job.XXXXXX")"
CHANNEL="proxy-agent-$$-$STAMP"
NAME="${PROXY_AGENT_NAME:-proxy-$TYPE-$STAMP}"
CLAUDE_BIN="$(command -v claude)"
# Pi uses the same NOTE and --append-system-prompt agent doc. It ignores --settings/--plugin-dir, so give its
# Claude-CLI-shaped wrapper explicit skill paths; pi builds its native listing without loading other project resources.
if [[ "$MODEL_ID" == pi/inkling-2-mini ]]; then
  CLAUDE_BIN="$HOME/.claude/scripts/pi-lane/claude"
  if [[ "$PM_ROLE" == "1" ]]; then
    _pm_skills="$PM_SKILLS_PLUGIN_DIR/skills"
    [[ -d "$_pm_skills" ]] || _pm_skills="$PM_REPO_SKILLS"
    _skill_args+=(--repo-skills "$_pm_skills")
  fi
  if python3 -I "$HOME/.claude/scripts/proxy-skill-overrides.py" --skill-paths "${_skill_args[@]}" > "$JOB_DIR/skills.json"; then
    ARGS+=(--proxy-skill-paths "$JOB_DIR/skills.json")
  else
    echo "PROXY_AGENT_WARN reason=pi_skill_paths_unavailable" >&2
  fi
fi
[[ "$OUT" = /* ]] || OUT="$PWD/$OUT"
[[ "$LOG" = /* ]] || LOG="$PWD/$LOG"
REVIEW_ROUND_TOKEN="$(proxy_agent_review_cap reserve)" || exit $?
{
  printf '#!/bin/bash\nset +e\n'
  # tmux server may predate the caller: explicitly transfer child-only env.
  while IFS= read -r key; do
    case "$key" in
      ANTHROPIC_*|CLAUDE_*|PROXY_*|SPARK_PROXY_CAP|BULK_READ_*|MOP_BULK_READ_*|PATH|HOME) printf 'export %s=%q\n' "$key" "${!key}";;
    esac
  done < <(compgen -e)
  printf 'unset ANTHROPIC_API_KEY CLAUDECODE\n'
  # Own window id, captured inside this pane. Never kill by px-/proxy- name:
  # a later launch can reuse the name. remain-on-exit off so a non-zero exit
  # cannot leave a dead pane if kill-window itself fails.
  printf 'OWN_WINDOW_ID="$(tmux display-message -p -t "$TMUX_PANE" "#{window_id}" 2>/dev/null || true)"\n'
  printf 'tmux set-option -w -t "$TMUX_PANE" remain-on-exit off || true\n'
  printf 'PA_ACTUAL_MODEL=%q; export PA_ACTUAL_MODEL_FILE=%q PA_CAPACITY_STOP_FILE=%q\n' "$MODEL_ID" "$JOB_DIR/actual-model" "$JOB_DIR/capacity-stop"
  printf 'notify_issue_stop() {\n'
  case "$TYPE" in
    hd-planner|hd-builder|hd-proof-qa|hd-investigator)
      printf 'PROXY_AGENT_NAME=%q PROXY_AGENT_STOP_REASON="$pa_stop_reason" python3 -I %q stop --type %q --brief %q --name %q --model "$PA_ACTUAL_MODEL" --out %q --jsonl %q --rc "$rc" </dev/null 2>>%q || true\n' \
        "$NAME" "$HOME/.claude/scripts/proxy-agent-notify.py" "$TYPE" "${PROXY_RESUME_ORIGINAL:-$PROMPT_FILE}" "$NAME" "$OUT" "$JSONL" "$LOG";;
    *) printf ':\n';;
  esac
  printf '}\n'
  printf 'complete() { rc=$?; trap - EXIT; if [[ -s "$PA_ACTUAL_MODEL_FILE" ]]; then IFS= read -r PA_ACTUAL_MODEL < "$PA_ACTUAL_MODEL_FILE"; fi\n'
  # The current runner's marker (not the last segment's output) owns a raced Spark refusal.
  printf 'pa_stop_reason=""; pa_stop_token="$PROXY_AGENT_RUN_TOKEN"; pa_issue_notice=""\n'
  printf 'if [[ "$rc" == 75 && -s "$PA_CAPACITY_STOP_FILE" ]]; then pa_stop_reason=capacity-stop; if [[ -n "$pa_stop_token" ]] && python3 -I %q finish --name "$PROXY_AGENT_RUN_NAME" --token "$pa_stop_token" --model "$PA_ACTUAL_MODEL" --rc 75 --reason capacity-stop --result "CAPACITY: Spark capacity admission refused"; then pa_stop_token=""; fi; pa_issue_notice="$(notify_issue_stop)"; fi\n' "$STATE_HELPER"
  # PROXY_STOP must return before kill-window. Out/log/jsonl stay on disk for diagnosis.
  printf 'PROXY_AGENT_RUN_TOKEN="$pa_stop_token" PROXY_AGENT_STOP_REASON="$pa_stop_reason" PROXY_AGENT_STOP_ISSUE_NOTICE="$pa_issue_notice" PROXY_AGENT_STOP_MODEL="$PA_ACTUAL_MODEL" PROXY_AGENT_STOP_LOG=%q PROXY_AGENT_STOP_JSONL=%q PROXY_AGENT_STOP_TYPE=%q PROXY_AGENT_STOP_BRIEF=%q bash %q %q "$rc" %q %q\n' "$LOG" "$JSONL" "$TYPE" "${PROXY_RESUME_ORIGINAL:-$PROMPT_FILE}" "$HOME/.claude/scripts/proxy-agent-stop.sh" "$NAME" "$OUT" "$DELIVERY"
  # Issue-thread result line (non-capacity stops keep their existing ordering and delivery policy).
  printf '[[ -n "$pa_stop_reason" ]] || notify_issue_stop >/dev/null\n'
  printf 'printf "%%s\\n" "$rc" > %q\n' "$JOB_DIR/rc"
  printf 'printf "PROXY_AGENT_DONE rc=%%s\\n" "$rc"\n'
  printf 'tmux wait-for -S %q\n' "$CHANNEL"
  printf 'if [[ -n "${OWN_WINDOW_ID:-}" ]]; then tmux kill-window -t "$OWN_WINDOW_ID"; fi\n'
  printf 'exit "$rc"; }\n'
  printf "trap complete EXIT\ntrap 'exit 130' INT\ntrap 'exit 143' TERM\ntrap 'exit 129' HUP\n"
  printf 'cd %q || exit 2\n' "$CWD"
  # Per-lane disk watchdog (Rajiv C0ALZJHGE49 thread 1795448835.183169). Every PROXY_AGENT_DISK_WATCH_S seconds (default 60) it
  # checks free space on / and the size of this lane's own out dir and job dir; below PROXY_AGENT_DISK_LOW_KIB it stops this lane
  # with PROXY_STOP reason=disk_low. It NEVER deletes anything: the lane tree, out/log/jsonl and any WIP stay on disk, so the lane
  # is resumable. It signals ONLY the runner's process group (negative pgid), which holds this lane and nothing else: the watchdog
  # itself is moved into its own session/group first, so it cannot kill itself mid-kill, and the launcher (tmux's parent) and the
  # other lanes are in different groups. Never matches on a process name.
  # A group signal is required, not a pid signal: bash defers a trapped TERM until the current foreground pipeline ends, so a
  # runaway child (the 76 GB `zip -FF`) must receive TERM itself. The kill therefore TERMs the whole group, SIGKILLs it 10 s later
  # if anything in it survived, and the runner's own deferred TERM trap then runs its normal completion path.
  # WHY a separate script file: inside run.sh, `$$` in a subshell `( ... & )` is the LAUNCHER's pid and `$(sh -c 'echo $PPID')` is
  # an already-reaped child's pid, so neither could be trusted as the runner's. A standalone script's `$$` is its real pid, and
  # python setpgid(0,0) moves it out of the runner's group before it starts watching. Fail open: an unusable df only logs a warn.
  # PROXY_AGENT_DISK_WATCH=0 switches it off.
  PA_WATCH="$JOB_DIR/disk-watch.sh"
  {
    printf '#!/bin/bash\nset +e\n'
    # runner_pid comes from PA_RUNNER_PID, exported by run.sh as its own $$ (the runner). Never baked in here: the launcher
    # does not know the runner's pid, and a value evaluated in this generator would be the launcher's.
    printf 'runner_pid="${PA_RUNNER_PID:-}" low_kib=%q every=%q max_ticks=%q out_dir=%q job_dir=%q log=%q name=%q\n' \
      "$PROXY_AGENT_DISK_LOW_KIB" "${PROXY_AGENT_DISK_WATCH_S:-60}" \
      "${PROXY_AGENT_DISK_WATCH_MAX_TICKS:-1440}" "$OUT_DIR" "$JOB_DIR" "$LOG" "$NAME"
    cat <<'PA_WATCH_BODY'
pgid="$(ps -o pgid= -p "$runner_pid" 2>/dev/null | tr -d ' ')"
case "$pgid" in ''|*[!0-9]*) printf 'PROXY_AGENT_WARN reason=disk_watch_no_pgid\n' >>"$log"; exit 0;; esac
tick=0
while [[ "$tick" -lt "$max_ticks" ]]; do
  sleep "$every" 2>/dev/null || sleep 60
  kill -0 "$runner_pid" 2>/dev/null || exit 0
  tick=$((tick + 1))
  if free_kib="$(df -Pk / 2>/dev/null | awk 'NR==2 {print $4; exit}')" && [[ -n "$free_kib" && "$free_kib" -ge 0 ]] 2>/dev/null; then
    if [[ "$free_kib" -lt "$low_kib" ]]; then
      printf 'PROXY_AGENT_DISK_LOW free_kib=%s low_kib=%s action=stop_lane reason=disk_low\n' "$free_kib" "$low_kib" >>"$log"
      printf 'PROXY_STOP name=%s reason=disk_low free_kib=%s low_kib=%s action=stop_lane (lane stopped by the disk watchdog; WIP preserved, nothing deleted)\n' \
        "$name" "$free_kib" "$low_kib" >&2
      printf 'PROXY_AGENT_STOP_REASON=disk_low\n' >>"$log"
      # Marker for proxy-agent-stop.sh: the stop relay must tell PM WHY this lane died. A marker file, never a grep of $log:
      # in the 23 Nov incident that log was 76 GB, so reading it back is exactly what must not happen again.
      printf 'disk_low free_kib=%s low_kib=%s\n' "$free_kib" "$low_kib" > "${log}.disk_low" 2>/dev/null
      kill -TERM -"$pgid" 2>/dev/null
      for _ in 1 2 3 4 5 6 7 8 9 10; do sleep 1; kill -0 "$runner_pid" 2>/dev/null || exit 0; done
      kill -KILL -"$pgid" 2>/dev/null
      exit 0
    fi
  else
    printf 'PROXY_AGENT_WARN reason=disk_free_unavailable\n' >>"$log" 2>/dev/null
  fi
  sizes=""
  for d in "$out_dir" "$job_dir"; do
    [[ -d "$d" ]] || continue
    sizes="$sizes $(du -sk "$d" 2>/dev/null | awk 'NR==1 {print $1}')"
  done
  printf '[%s] PROXY_AGENT_DISK free_kib=%s out_kib=%s\n' "$(date -u +%FT%TZ)" "${free_kib:-UNAVAILABLE}" "${sizes# }" >>"$log"
done
PA_WATCH_BODY
  } > "$PA_WATCH"
  chmod 700 "$PA_WATCH"
  # Escape the runner's process group BEFORE watching, so the group kill above cannot take the watchdog with it. PA_RUNNER_PID is
  # expanded by run.sh at run time from run.sh's own $$ = the runner (its process-group leader in tmux).
  printf 'PA_RUNNER_PID=$$\n'
  printf 'PA_WATCH=%q\n' "$PA_WATCH"
  # Drop any marker left by an earlier run of this lane name (a resume reuses the log path); a stale marker must never make a
  # later quit look like a disk stop.
  printf 'rm -f %q 2>/dev/null\n' "$LOG.disk_low"
  printf 'if [[ %q != 0 ]]; then PA_RUNNER_PID="$PA_RUNNER_PID" python3 -I -c '"'"'import os,sys; os.setpgid(0,0); os.execv("/bin/bash", ["bash"]+sys.argv[1:])'"'"' "$PA_WATCH" </dev/null >/dev/null 2>>%q & fi\n' \
    "${PROXY_AGENT_DISK_WATCH:-1}" "$LOG"
  # GH_TOKEN is resolved by the runner, outside the sandbox, at run time (keyring access is blocked inside it).
  # The token is never written to this file or logged; an explicit GH_TOKEN already in the environment wins.
  printf 'if [[ -z "${GH_TOKEN:-}" ]]; then GH_TOKEN="$(gh auth token 2>/dev/null || true)"; fi\n'
  printf 'if [[ -n "${GH_TOKEN:-}" ]]; then export GH_TOKEN; else unset GH_TOKEN; fi\n'
  # Bounded auto-continue (PM 2026-11-12 01:25 IST; side-agent flag + PM diagnosis: proxies
  # ended runs with stop_reason=end_turn/subtype=success and an "Incomplete:" report). After a
  # successful run whose final result lacks a DONE:/BLOCKED:/HANDOFF: marker, resume the SAME
  # session with a fixed continue prompt, up to PROXY_AGENT_MAX_CONTINUE (6) times and within
  # PROXY_AGENT_MAX_WALL_S (10800s). Each continuation streams to numbered files that are then
  # appended to the main jsonl and copied over the main out file, so the stream renderer's
  # truncation never loses earlier events. PROXY_AGENT_NO_CONTINUE=1 disables it.
  printf 'PA_START=$(date +%%s); export PA_START PROXY_AGENT_NOTICE_MODEL=%q\n' "$MODEL_ID"
  printf 'python3 -I - %q %q %q %q %q > %q <<'"'"'PY'"'"'\n' "$PROMPT_FILE" "$NAME" "$MODEL" "$MODEL_ID" "$PM_ROLE" "$LOG"
  printf '%s\n' 'import datetime, pathlib, re, sys' 'brief, name, alias, model, pm = sys.argv[1:]' 'text = pathlib.Path(brief).read_text(errors="replace")' 'refs = []' 'for key in ("ISSUE", "PR"):' '    m = re.search(r"^\s*" + key + r"\s*:\s*#?(\d{3,6})\b", text, re.I | re.M)' '    refs.append(key + ":" + (m.group(1) if m else "UNKNOWN"))' 'print("[{}] LAUNCH name={} {} model_alias={} model_id={} MODE:{}".format(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), name, " ".join(refs), alias, model, "pm" if pm == "1" else "dev"))' 'PY'
  printf '{ cat %q; printf "\\n\\n---\\nNOTE: Project skills may not be discoverable through Skill in proxy sessions. If a skill is unavailable, read its SKILL.md directly from %s and follow its instructions; do not repeatedly self-call an unknown skill.\\nPROXY RUN CONTRACT: end your turn ONLY when the task is finished or truly blocked, with a final line starting DONE:, BLOCKED: (exact external blocker) or HANDOFF:. Ending without a marker auto-resumes this session.\\nDo not send interim progress peer messages to PM; send ONE message only for a blocker that needs a PM decision, plus the final Stop.\\nSANDBOX (OS write fence ON, Rajiv 18 Nov): you can write only to /tmp, \$TMPDIR and caches. git worktree add is blocked, so create checkouts with: ~/.claude/scripts/lane-clone.sh clone /tmp/<lane>-<x> [<branch>|origin/<branch>]. It makes a small sparse checkout (~350 MB) that shares one object mirror instead of a full ~1.2 GB clone, and keeps every source and build-input tree; do not hand-roll git clone in /tmp. Then git fetch origin. Run ~/.claude/scripts/remote-test-box.sh and remote-browser-box.sh as a BARE command: no cd x && prefix, no pipe (| tail, | grep), no redirect (2>&1, > file), no ; or && chaining, or the sandbox refuses its ssh. Read long output from the file the tool saves it to instead of piping. If a needed write is refused, report BLOCKED with the path; never work around the fence. To check out a PR, fetch and check out its BRANCH (git fetch origin <branch> && git checkout -B pr origin/<branch>), never refs/pull/<n>/merge or head, which are GitHub test-merge commits.\\n"; } > %q\n' "$PROMPT_FILE" "$SKILL_NOTE_DIRS" "$JOB_DIR/prompt0.md"
  # Structured exit result contract (Rajiv D0AMF0XE6TS thread 1795436469.682079, ts 1795438159.967189): proxy-agent-notify.py result parses and
  # validates this block at exit; a missing or invalid one is recorded as UNSTRUCTURED. It sits BEFORE the final marker line, so the
  # DONE:/BLOCKED:/HANDOFF: terminal-marker contract (proxy-agent-result.py, auto-continue) is unchanged.
  result_instruction="$(cat <<RESULT_CONTRACT
RESULT BLOCK (required): immediately BEFORE your final DONE:/BLOCKED:/HANDOFF: line, print this block exactly once, valid JSON between the two sentinel lines and nothing else inside:
RESULT_BEGIN
{"lane": "$NAME", "type": "$TYPE", "issue": <issue number or null>, "pr": <PR number or null>, "head": "<full 40-character lowercase sha of the branch tip you pushed, from git rev-parse HEAD>", "verdict": "<DONE|BLOCKED|FAILED|HANDOFF>", "proof_links": ["<https URL of each proof: CI run, PR comment, report>"], "next_stage": "<next stage name or null>", "notes": "<one or two plain sentences>"}
RESULT_END
Your final marker line still follows it (verdict FAILED ends with BLOCKED:). A missing or invalid block is recorded as UNSTRUCTURED and PM derives the head from git ls-remote instead.
RESULT_CONTRACT
)"
  printf 'printf "\\n\\n%%s\\n" %q >> %q\n' "$result_instruction" "$JOB_DIR/prompt0.md"
  if [[ -n "$REVIEW_ROUND_TOKEN" ]]; then
    if [[ "$TYPE" == hd-proof-qa ]]; then
      receipt_instruction='For a completed QA verdict, post exactly one PR comment starting with hd-proof-qa: <PASS|REVISE|BLOCK|FAIL> at <reviewed SHA>.'
    else
      receipt_instruction='For a completed PM 12b verdict, include this receipt line in your result so PM can preserve it in the standard PM 12b verdict comment.'
    fi
    receipt_instruction+=$'\nInclude the following line verbatim in the verdict receipt, not in carry-forwards, S153 dispositions, or setup errors:\n'
    receipt_instruction+="REVIEW_ROUND_RECEIPT: $REVIEW_ROUND_TOKEN"
    printf 'printf "\\n\\n%%s\\n" %q >> %q\n' "$receipt_instruction" "$JOB_DIR/prompt0.md"
  fi
  # Per-issue handoff (Rajiv D0AMF0XE6TS thread 1795441948.588769, ts 1795443398.969229): append the issue's HANDOFF file plus the boot-restate/handoff contract to the brief at run time. proxy-handoff.py is fail-open (always rc 0).
  printf 'python3 -I %q inject --brief %q --type %q --name %q >> %q 2>> %q || true\n' "$HOME/.claude/scripts/proxy-handoff.py" "${PROXY_RESUME_ORIGINAL:-$PROMPT_FILE}" "$TYPE" "$NAME" "$JOB_DIR/prompt0.md" "$LOG"
  printf 'pa_claude_429=0; pa_retry=0\n'
  printf 'TYPE=%q; ROLE_BRIEF=%q; _PA_CLAUDE_ENV_CAP=%q; _PA_SPARK_ENV_CAP=%q; _PA_QWEN_ENV_CAP=%q\n' "$TYPE" "$ROLE_BRIEF" "$_PA_CLAUDE_ENV_CAP" "$_PA_SPARK_ENV_CAP" "$_PA_QWEN_ENV_CAP"
  declare -f proxy_agent_cap_exempt proxy_agent_process_policy proxy_agent_claude_cap proxy_agent_spark_cap proxy_agent_is_opus_id proxy_agent_run_segment
  PA_SEGMENT_ID="$(proxy_agent_router_identity "$MODEL_ID")"
  printf 'PA_SEGMENT_ID=%q; PA_ARGS=(' "$PA_SEGMENT_ID"
  printf '%q ' "${ARGS[@]}"
  printf ')\n'
  if proxy_agent_uses_claude_account "$MODEL_ID"; then
    PA_MODEL="$(proxy_agent_router_identity "$MODEL_ID")"
    printf 'pa_claude_429=1; PA_LOG=%q; PA_OUT=%q; PA_JSONL=%q; PA_JOB=%q; PA_MODEL=%q; PA_ALIAS=%q\n' \
      "$LOG" "$OUT" "$JSONL" "$JOB_DIR" "$PA_MODEL" "$(proxy_agent_alias_for_id "$PA_MODEL")"
    printf 'CLAUDE_PROXY_CAP=%q; PROXY_BURN_GATE=%q; PA_BURN=%q\n' \
      "${CLAUDE_PROXY_CAP:-$PROXY_AGENT_CLAUDE_CAP}" "$PROXY_BURN_GATE" "$(cd "$(dirname "$0")" && pwd)/proxy-burn-shadow.py"
    declare -f proxy_agent_state_dir proxy_agent_log_exhaustion proxy_agent_switch_after_429 proxy_agent_is_capped
  fi
  # Lane state machine: running is recorded ONLY once the child claude process is confirmed (bounded poll, detached, fail-open).
  printf 'if [[ -n "${PROXY_AGENT_RUN_NAME:-}" && -n "${PROXY_AGENT_RUN_TOKEN:-}" ]]; then ( python3 -I %q running --name "$PROXY_AGENT_RUN_NAME" --token "$PROXY_AGENT_RUN_TOKEN" --wait-s %q </dev/null >/dev/null 2>>%q & ) 2>/dev/null; fi\n' "$STATE_HELPER" "${PROXY_AGENT_RUNNING_WAIT_S:-180}" "$LOG"
  printf 'pa_n=0; pa_max=${PROXY_AGENT_MAX_CONTINUE:-6}; pa_wall=${PROXY_AGENT_MAX_WALL_S:-10800}\n'
  printf 'pa_account=""; if [[ "$pa_claude_429" == 1 && -r "$HOME/.claude/state/proxy-claude-account-pin" ]]; then IFS= read -r pa_account < "$HOME/.claude/state/proxy-claude-account-pin"; fi\n'
  declare -f proxy_agent_memory_gate
  printf 'while :; do\n'
  printf 'if [[ "$pa_retry" == 1 ]]; then proxy_agent_memory_gate >> %q 2>&1 || exit $?; fi\n' "$LOG"
  printf 'if [[ "$pa_claude_429" == 1 ]]; then pa_log_start=$(wc -c < "$PA_LOG"); pa_terminal_jsonl="$PA_JSONL"; fi\n'
  # Direct DeepSeek: tell the gate claude is about to start (a lane that never got here spent nothing and is released, not held), then cap the segment.
  if [[ "$PA_DSD_ADMITTED" == 1 ]]; then  # decided here, not in run.sh: MODEL_ID and the helper functions are only defined in run.sh AFTER its first claude command
    printf 'python3 -I %q started --name %q >/dev/null 2>>%q || { printf "PROXY_AGENT_CAPACITY_STOP rc=75 reason=deepseek_direct_gate_started\\n" >&2; rc=75; exit 75; }\n' "$DSD_GATE" "$PA_DSD_NAME" "$LOG"
  fi
  printf 'PA_ALLOW_OPUS_FALLBACK=$((1-pa_retry)) proxy_agent_run_segment "$PA_SEGMENT_ID" %q "${PA_ARGS[@]}" ' "$CLAUDE_BIN"
  if [[ -n "${PA_DSD_BUDGET:-}" ]]; then printf -- '--max-budget-usd %q ' "$PA_DSD_BUDGET"; fi
  printf '< %q 2>> %q | python3 -I -u %q %q %q\n' "$JOB_DIR/prompt0.md" "$LOG" "$HOME/.claude/scripts/proxy-agent-stream.py" "$OUT" "$JSONL"
  printf 'statuses=("${PIPESTATUS[@]}"); pa_cli_rc=${statuses[0]}; rc=$pa_cli_rc; if [[ "$rc" == 0 ]]; then rc=${statuses[1]}; fi\n'
  printf 'if [[ -s "$PA_ACTUAL_MODEL_FILE" ]]; then IFS= read -r PA_ACTUAL_MODEL < "$PA_ACTUAL_MODEL_FILE"; if [[ "$PA_ACTUAL_MODEL" != "$PA_SEGMENT_ID" ]]; then printf "PROXY_AGENT_ACTUAL_MODEL model=%%s\\n" "$PA_ACTUAL_MODEL" >> %q; PA_SEGMENT_ID="$PA_ACTUAL_MODEL"; PA_MODEL="$PA_ACTUAL_MODEL"; PA_ALIAS=sonnet; export PROXY_AGENT_NOTICE_MODEL="$PA_ACTUAL_MODEL"; for ((pa_i=0; pa_i<${#PA_ARGS[@]}-1; pa_i++)); do if [[ "${PA_ARGS[pa_i]}" == --model ]]; then PA_ARGS[pa_i+1]="$PA_ACTUAL_MODEL"; break; fi; done; fi; fi\n' "$LOG"
  # Production-touching / safety-stop agent types NEVER auto-continue (side-agent flag
  # 2026-11-12): a deliberate abort must not be retried. Single-shot by type.
  case "$TYPE" in
    pm-lock-release|prod-*|manual-lease-release|customer-artifact-investigator|remote-qa-runner|pm-admission-reviewer|codex-*|main-red-skip)
      printf 'PROXY_AGENT_NO_CONTINUE=1\n';;
  esac
  # Continuations reuse this launch's resolved model and settings (no re-selection). A free/trial-id run NEVER continues: the launch guard
  # already refuses the restricted ids, and this is the same unconditional denial at the continuation boundary (CTO REVISE 1794987952.900739).
  # The case subject is the router-equivalent identity of the launched model (CTO REVISE ts 1794989163.540309), not the literal argument, so a
  # decorated name cannot slip past here either; the original MODEL_ID itself still flows to --model unchanged.
  printf 'case %q in %s) PROXY_AGENT_NO_CONTINUE=1;; esac\n' "$(proxy_agent_router_identity "$MODEL_ID")" "${PROXY_AGENT_FREE_TRIAL_IDS// /|}|auto"
  # Auto-continuation starts a fresh claude process after the previous one exits, so it is a new admission.
  # Re-check OPENCODE_PROXY_CAP at that spawn with the same identity, counter and pool_blocked decision (CTO REVISE ts 1795010788.320629).
  # The runner uses proxy_agent_resolve_opencode_cap: an explicit numeric launcher env is carried in and wins;
  # with no override the current file is read the same way (first valid value, else 2), not the last file value
  # (PM decision ts 1795012176.225749). A refused continuation exits 75 (capacity-stop), not the prior turn's rc.
  # Role exemption is unchanged: this check runs only for an OpenCode identity, and pool_blocked still skips the exemption for that pool only.
  printf 'MODEL_ID="$PA_SEGMENT_ID"\n'
  declare -f proxy_agent_router_identity
  declare -f proxy_agent_is_opencode_id
  declare -f proxy_agent_pool_live
  declare -f proxy_agent_pool_blocked
  declare -f proxy_agent_resolve_opencode_cap
  declare -f proxy_agent_load_caps_env
  declare -f proxy_agent_is_sarvam_id
  declare -f proxy_agent_is_deepseek_direct_id
  declare -f proxy_agent_resolve_sarvam_cap
  printf 'printf "Continue the task in your brief from exactly where you stopped. Do not end your turn until it is DONE, or BLOCKED with the exact external blocker (or HANDOFF). Do not send interim progress peer messages to PM; send ONE message only for a blocker that needs a PM decision, plus the final Stop.\\n" > %q\n' "$JOB_DIR/continue.md"
  # Also continue after an error_max_turns stop (rc!=0): 4 sol runs died that way on 2026-11-13 with work mid-flight (PM).
  printf 'pa_maxturns() { tail -c 6000 %q 2>/dev/null | grep -q "\\"subtype\\":\\"error_max_turns\\""; }\n' "$JSONL"
  printf '%s\n' 'pa_terminal_429() { [[ "$pa_claude_429" == 1 ]] && proxy_agent_log_exhaustion "$PA_MODEL" "$PA_ALIAS" "$PA_LOG" "$PA_OUT" detect "$pa_terminal_jsonl" "$pa_log_start" "$pa_cli_rc"; }'
  printf 'while [[ ( "$rc" == 0 || $(pa_maxturns && echo 1 || echo 0) == 1 ) && "${PROXY_AGENT_NO_CONTINUE:-0}" != 1 && "$pa_n" -lt "$pa_max" && $(( $(date +%%s) - PA_START )) -lt "$pa_wall" ]]; do\n'
  printf '  if pa_terminal_429 || python3 -I %q quota --out %q --log %q --jsonl %q; then break; fi\n' "$STATE_HELPER" "$OUT" "$LOG" "$JSONL"
  printf '  IFS=$'"'"'\\t'"'"' read -r pa_sid pa_term < <(python3 -I %q %q)\n' "$HOME/.claude/scripts/proxy-agent-result.py" "$JSONL"
  printf '  [[ "$pa_term" == 1 || -z "$pa_sid" ]] && break\n'
  printf '  proxy_agent_memory_gate >> %q 2>&1 || exit $?\n' "$LOG"
  printf '  pa_reason=other; if pa_maxturns; then pa_reason=max_turns; elif [[ "$rc" != 0 ]]; then pa_reason=stream_error; fi\n'
  printf '  pa_n=$((pa_n+1)); printf "[%%s] PROXY_AGENT_CONTINUE n=%%s reason=%%s sid=%%s\\n" "$(date -u +%%FT%%TZ)" "$pa_n" "$pa_reason" "$pa_sid" >> %q\n' "$LOG"
  printf '  if proxy_agent_is_opencode_id "$MODEL_ID"; then\n'
  # The runner loads proxy-caps.env itself (explicit env still wins) so a pi/inkling or spark continuation uses the launcher's cap, not a hard-coded default.
  printf '    unset %s\n' "$_PA_CAP_KEYS"
  printf '%s' "$_PA_CAP_OVERRIDES"
  printf '    proxy_agent_load_caps_env\n'
  if [[ -n "$_OPENCODE_CAP_EXPLICIT" ]]; then
    printf '    OPENCODE_PROXY_CAP=%q\n' "$_OPENCODE_CAP_EXPLICIT"
  else
    printf '    unset OPENCODE_PROXY_CAP\n'
  fi
  printf '    OPENCODE_PROXY_CAP="$(proxy_agent_resolve_opencode_cap "${OPENCODE_PROXY_CAP:-}")"\n'
  printf '    if proxy_agent_pool_blocked "$MODEL_ID"; then pa_pool="${PA_LAST_POOL:-opencode}"; pa_pcap="${PA_LAST_CAP:-$OPENCODE_PROXY_CAP}"; printf "[%%s] PROXY_AGENT_CONTINUE_REFUSED model=%%s cap=%%s reason=%%s_pool_cap capacity-stop\\n" "$(date -u +%%FT%%TZ)" "$MODEL_ID" "$pa_pcap" "$pa_pool" >> %q; printf "PROXY_AGENT_CAPACITY_STOP rc=75 model=%%s cap=%%s reason=%%s_pool_cap\\n" "$MODEL_ID" "$pa_pcap" "$pa_pool" >&2; rc=75; exit 75; fi\n' "$LOG"
  printf '  fi\n'
  # Same re-check for the Sarvam pool: a continuation is a new admission against SARVAM_PROXY_CAP (explicit launcher env wins, else the caps file, else 4).
  # Kimi's availability gate is not re-applied: a lane that already holds a Kimi session keeps it; the gate only decides new picks.
  printf '  if proxy_agent_is_sarvam_id "$MODEL_ID"; then\n'
  if [[ -n "$_SARVAM_CAP_EXPLICIT" ]]; then
    printf '    SARVAM_PROXY_CAP=%q\n' "$_SARVAM_CAP_EXPLICIT"
  else
    printf '    unset SARVAM_PROXY_CAP\n'
  fi
  printf '    SARVAM_PROXY_CAP="$(proxy_agent_resolve_sarvam_cap "${SARVAM_PROXY_CAP:-}")"\n'
  printf '    if proxy_agent_pool_blocked "$MODEL_ID"; then printf "[%%s] PROXY_AGENT_CONTINUE_REFUSED model=%%s cap=%%s reason=sarvam_pool_cap capacity-stop\\n" "$(date -u +%%FT%%TZ)" "$MODEL_ID" "$SARVAM_PROXY_CAP" >> %q; printf "PROXY_AGENT_CAPACITY_STOP rc=75 model=%%s cap=%%s reason=sarvam_pool_cap\\n" "$MODEL_ID" "$SARVAM_PROXY_CAP" >&2; rc=75; exit 75; fi\n' "$LOG"
  printf '  fi\n'
  # Direct DeepSeek: a continuation is a new admission through the SAME gate as the start (deepseek-direct-gate.py admit --continue). The bench scope token (a PROXY_*
  # var, so it is in this runner's env), the stop flag, the budget and the cap are all read at this moment; nothing is captured at launch time and this runner carries no cap.
  # Refused => a resumable capacity-stop (the lane keeps its work; a later resume goes through the start admission again).
  printf '  if proxy_agent_is_deepseek_direct_id "$MODEL_ID"; then\n'
  printf '    pa_dsd_out="$(python3 -I %q admit --continue --name %q --model "$MODEL_ID" --pid %q --jsonl %q --log %q --grant-file %q 2>&1)"; pa_dsd_rc=$?\n' "$DSD_GATE" "$PA_DSD_NAME" "$$" "$JSONL" "$LOG" "$DSD_GRANT"
  printf '    pa_dsd_budget="$(cat %q 2>/dev/null)"\n' "$DSD_GRANT"
  printf '    printf "%%s\\n" "$pa_dsd_out" >> %q\n' "$LOG"
  printf '    if [[ "$pa_dsd_rc" != 0 || ! "$pa_dsd_budget" =~ ^[0-9]+([.][0-9]+)?$ ]]; then printf "[%%s] PROXY_AGENT_CONTINUE_REFUSED model=%%s rc=%%s reason=deepseek_direct_gate capacity-stop\\n" "$(date -u +%%FT%%TZ)" "$MODEL_ID" "$pa_dsd_rc" >> %q; printf "PROXY_AGENT_CAPACITY_STOP rc=75 model=%%s reason=deepseek_direct_gate\\n" "$MODEL_ID" >&2; rc=75; exit 75; fi\n' "$LOG"
  printf '  fi\n'
  printf '  if [[ "$pa_claude_429" == 1 ]]; then pa_log_start=$(wc -c < "$PA_LOG"); fi\n'
  printf '  PA_ALLOW_OPUS_FALLBACK=0 proxy_agent_run_segment "$PA_SEGMENT_ID" %q "${PA_ARGS[@]}" ' "$CLAUDE_BIN"
  printf ' ${pa_dsd_budget:+--max-budget-usd "$pa_dsd_budget"} --resume "$pa_sid" < %q 2>> %q | python3 -I -u %q %q %q\n' "$JOB_DIR/continue.md" "$LOG" "$HOME/.claude/scripts/proxy-agent-stream.py" "$OUT.c" "$JSONL.c"
  printf '  statuses=("${PIPESTATUS[@]}"); pa_cli_rc=${statuses[0]}; rc=$pa_cli_rc; if [[ "$rc" == 0 ]]; then rc=${statuses[1]}; fi\n'
  printf '  cat %q >> %q 2>/dev/null; cp %q %q 2>/dev/null\n' "$JSONL.c" "$JSONL" "$OUT.c" "$OUT"
  printf '  if [[ "$pa_claude_429" == 1 ]]; then pa_terminal_jsonl="$PA_JOB/terminal.jsonl"; mv -f %q "$pa_terminal_jsonl"; fi\n' "$JSONL.c"
  printf '  rm -f %q %q\n' "$JSONL.c" "$OUT.c"
  printf 'done\n'
  # Restart the original brief in the same runner, before the only Stop receipt.
  # Never reselect a rung or cool a replacement account on a recovered failure.
  printf '%s\n' 'if ! pa_terminal_429; then break; fi'
  printf '%s\n' '[[ "$rc" != 0 ]] || rc=1'
  printf '%s\n' 'pa_reason=retry_already_used; pa_switched=0' \
    'if [[ "$pa_retry" == 0 ]]; then' \
    '  if [[ "${PROXY_AGENT_NO_CONTINUE:-0}" == 1 ]]; then pa_reason=single_shot;' \
    '  elif [[ "$pa_n" != 0 || "${statuses[1]}" != 0 ]] || ! proxy_agent_log_exhaustion "$PA_MODEL" "$PA_ALIAS" "$PA_LOG" "$PA_OUT" prework "$PA_JSONL" "$pa_log_start" "$pa_cli_rc"; then pa_reason=prework_not_proven;' \
    '  elif (( $(date +%s) - PA_START >= pa_wall )); then pa_reason=wall_budget;' \
    '  elif proxy_agent_pool_blocked "$PA_MODEL"; then pa_reason=pool_cap;' \
    '  elif pa_reason=$(proxy_agent_switch_after_429 "$pa_account"); then' \
    '    pa_switched=1' \
    '    if (( $(date +%s) - PA_START >= pa_wall )); then pa_reason=wall_budget;' \
    '    elif proxy_agent_pool_blocked "$PA_MODEL"; then pa_reason=pool_cap;' \
    '    elif ! python3 -I "$PA_BURN" "$PA_MODEL" "$TYPE" "${PROXY_AGENT_CAP_OVERRIDE:-}" >> "$PA_LOG" 2>&1 && [[ "$PROXY_BURN_GATE" == enforce ]] && proxy_agent_is_capped "$TYPE"; then pa_reason=burn_gate;' \
    '    elif cp -p "$PA_JSONL" "$PA_JOB/before-429.jsonl" && cp -p "$PA_OUT" "$PA_JOB/before-429.md"; then' \
    '      printf "[%s] PROXY_AGENT_429_RELAUNCH name=%s type=%s model=%s reason=%s\n" "$(date -u +%FT%TZ)" "$PROXY_AGENT_NAME" "$TYPE" "$PA_MODEL" "$pa_reason" >> "$PA_LOG"' \
    '      pa_retry=1; continue' \
    '    else pa_reason=archive_failed; fi' \
    '  else pa_reason=${pa_reason:-switcher_unavailable}; fi' \
    'fi' \
    'printf "[%s] PROXY_AGENT_429_NO_RELAUNCH name=%s model=%s reason=%s\n" "$(date -u +%FT%TZ)" "$PROXY_AGENT_NAME" "$PA_MODEL" "$pa_reason" >> "$PA_LOG"' \
    'if [[ "$pa_switched" == 0 ]]; then proxy_agent_log_exhaustion "$PA_MODEL" "$PA_ALIAS" "$PA_LOG" "$PA_OUT" claude-cooldown "$pa_terminal_jsonl" "$pa_log_start" "$pa_cli_rc" >> "$PA_LOG" 2>&1; fi' \
    'break' 'done'
  printf 'printf "PROXY_AGENT_CONTINUATIONS n=%%s\\n" "$pa_n" >> %q\n' "$LOG"
  printf 'exit "$rc"\n'
} > "$JOB_DIR/run.sh"
chmod 700 "$JOB_DIR/run.sh"
VISIBLE_SESSION="${PROXY_AGENT_TMUX_SESSION:-0}"
# Short tmux window label px-<short-type>-<issue|PR|pid4>. Only the window name is short:
# --name, run state and every log/out/jsonl filename stay proxy-<type>-<stamp>-<pid>.
# The run name is bound to the window by the @proxy_name window option set below; consumers
# read it first and fall back to the legacy px-<run-name> derivation. Fail-open to legacy.
WINDOW_NAME="$(tmux list-windows -a -F '#{window_name}' 2>/dev/null \
  | python3 -I "$HOME/.claude/scripts/proxy-window-label.py" --type "$TYPE" --brief "$PROMPT_FILE" --pid "$$" 2>/dev/null || true)"
[[ "$WINDOW_NAME" =~ ^px-[a-z0-9]+-[0-9]+(-[0-9]+)?$ ]] || WINDOW_NAME="px-${NAME#proxy-}"
proxy_agent_print_selection
if [[ "$MODEL_ID" == inkling-2-mini || "$MODEL_ID" == pi/inkling-2-mini ]]; then proxy_agent_print_metering | tee -a "$LOG" >&2; fi
python3 -I "$STATE_HELPER" start --name "$PROXY_AGENT_RUN_NAME" --token "$PROXY_AGENT_RUN_TOKEN" \
  --type "$TYPE" --brief "$PROMPT_FILE" --cwd "$CWD" --out "$OUT" --model "$MODEL_ID" --pm-role "$PM_ROLE" \
  --role "$TYPE" --rung "${SELECT_RUNG:-}" --lane-started-at "${PROXY_LANE_STARTED_AT:-}" \
  --predecessor "${PROXY_PREDECESSOR:-}" --predecessor-out "${PROXY_PREDECESSOR_OUT:-}" \
  --inherited-head "${PROXY_INHERITED_HEAD:-}" --escalations "${PROXY_ESCALATIONS:-}" || exit 2
# Assignment notices are reserved before their single Slack attempt; any notification
# failure is best-effort and must never prevent the proxy session from starting.
PROXY_AGENT_NAME="$NAME" PROXY_AGENT_NOTICE_MODEL="$MODEL_ID" \
  python3 -I "$HOME/.claude/scripts/proxy-assignment-notice.py" "$TYPE" "$PROMPT_FILE" \
  || echo "PROXY_AGENT_WARN reason=assignment_notice_failed" >&2
# Issue-thread status line (Rajiv DM D0AMF0XE6TS thread 1794720837.453299, ts 1794720957.200479:
# "go. track the issue thread in pm ops db to save lookups."). One line as HeyDonna Alerts into the
# issue's stored assignment thread for hd-* roles. Detached with a bounded budget and fail-open:
# a lookup/post failure only logs and can never delay or block the launch.
case "$TYPE" in
  hd-planner|hd-builder|hd-proof-qa|hd-investigator)
    ( PROXY_AGENT_NAME="$NAME" python3 -I "$HOME/.claude/scripts/proxy-agent-notify.py" launch \
        --type "$TYPE" --brief "$PROMPT_FILE" --name "$NAME" --model "$MODEL_ID" \
        </dev/null >/dev/null 2>>"$LOG" & ) 2>/dev/null || true;;
esac
if tmux has-session -t "=$VISIBLE_SESSION" 2>/dev/null; then
  WINDOW_ID="$(tmux new-window -d -P -F '#{window_id}' -t "$VISIBLE_SESSION:" -n "$WINDOW_NAME" -c "$CWD" "bash $(printf '%q' "$JOB_DIR/run.sh")")"
else
  WINDOW_ID="$(tmux new-session -d -P -F '#{window_id}' -s "$VISIBLE_SESSION" -n "$WINDOW_NAME" -c "$CWD" "bash $(printf '%q' "$JOB_DIR/run.sh")")"
fi
# Bind run name to window (consumers: proxy-escalate, proxy-observe, ready_pool_select, pxtail, heartbeat).
[[ -n "$WINDOW_ID" ]] && { tmux set-option -w -t "$WINDOW_ID" @proxy_name "$NAME" 2>/dev/null || true; }
RUN_LOCK_PARENT=0
tmux wait-for "$CHANNEL"
[[ -s "$JOB_DIR/rc" ]] || { echo "PROXY_AGENT_FAILED reason=missing_completion_rc" >&2; exit 125; }
read -r RC < "$JOB_DIR/rc"
[[ "$RC" =~ ^[0-9]+$ ]] || exit 125
# Clear secret-bearing runner after completion; retain result/rc for inspection.
: > "$JOB_DIR/run.sh"
# Claude's final 429 is recorded inside the runner, where each attempt has its
# own log boundary. Keep the legacy cooldown behavior for every other pool.
if [[ "$RC" -ne 0 ]] && ! proxy_agent_uses_claude_account "$MODEL_ID"; then
  proxy_agent_note_log_exhaustion "$MODEL_ID" "$LOG" "$OUT" || true
fi
# Direct DeepSeek (25 Nov): report the lane's token usage from the stream-json result records that pass the gate's verified_result() (summed; a continuation adds one each;
# budget_stop=N counts the records that ended on the budget stop, whose usage omits the crossing request). Printed to stderr and appended to the lane log, before the DONE line;
# "unavailable" when no complete result carries verified usage. REPORTING ONLY (the gate never frees a reservation from it). Never changes the rc.
if proxy_agent_is_deepseek_direct_id "$MODEL_ID"; then
  python3 -I - "$JSONL" "$MODEL_ID" "$LOG" "$DSD_GATE" <<'PY' >&2 || true
import importlib.util, json, sys
path, model, log, gate = sys.argv[1:5]
# ONE strict check, shared with the gate (CTO REVISE of 56d3ff19, ts 1795605169.603049; of d1c5f257, ts 1795606131.012159): the gate's own verified_result(). An empty, malformed,
# unverified, subtype-less or unterminated record is not counted, so this summary never reports what the gate would not accept. It is REPORTING ONLY: the gate does not read it.
# If the gate cannot be loaded there is no check, and so no verified usage (fail closed).
try:
    spec = importlib.util.spec_from_file_location("dsd_gate", gate)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    verified_result = mod.verified_result
except Exception:
    verified_result = lambda raw: None
keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
tot = dict.fromkeys(keys, 0)
n = 0
capped = 0
try:
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"type":"result"' not in line and '"type": "result"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            # The gate's own complete-record check (a fully terminated line, a named subtype, strict usage). REPORTING ONLY: the gate never frees a reservation from this summary.
            r = verified_result(line) if d.get("type") == "result" else None
            if r is not None:
                n += 1
                for k in keys:
                    tot[k] += r["usage"][k]
                if r["subtype"] == "error_max_budget_usd":
                    capped += 1
except OSError:
    pass
if n:
    msg = "PROXY_AGENT_USAGE model=%s results=%d input_tokens=%d output_tokens=%d cache_read_tokens=%d cache_creation_tokens=%d check=strict budget_stop=%d" % (
        model, n, tot[keys[0]], tot[keys[1]], tot[keys[2]], tot[keys[3]], capped)
else:
    msg = "PROXY_AGENT_USAGE model=%s unavailable (no result event with verified usage in the stream)" % model
print(msg)
try:
    with open(log, "a") as fh:
        fh.write(msg + "\n")
except OSError:
    pass
PY
fi
# Direct DeepSeek lane end: price the lane's PROXY_AGENT_USAGE line (else its stream), add it to spent_usd in the bench state file and free the lane's reservation. Best
# effort and never changes the rc: a lane that dies before this point is settled from its stream by the gate's next reconcile.
if [[ "$PA_DSD_ADMITTED" == 1 ]]; then
  python3 -I "$DSD_GATE" settle --name "$PA_DSD_NAME" --model "$MODEL_ID" --log "$LOG" --jsonl "$JSONL" >&2 || true
fi
echo "PROXY_AGENT_DONE rc=$RC type=$TYPE model=$MODEL_ID window=$WINDOW out=$OUT log=$LOG"
exit "$RC"



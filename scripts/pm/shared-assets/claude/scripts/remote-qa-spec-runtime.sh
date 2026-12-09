#!/usr/bin/env bash
# Runs only on an ephemeral remote-test-box (cwd /work/heydonna-app). Called by remote-qa-spec.sh.
# Runs ONE Playwright E2E spec through the canonical local-repro-preflight (strict-replay fixtures, synthetic-JWT auth,
# LLM proxy on, the box's disposable Modal + the slot's dev Convex), once per leg: GREEN, or GREEN -> RED (mutated) -> GREEN.
#   args: slot head spec mode(run|cleanup) legs("GREEN" | "GREEN,RED,GREEN") test_line project with_deps prod_build(yes|no) trace(yes|no)
#         anchor_run anchor_box anchor_sha llm_mode(strict|onmiss; default strict)
#   llm_mode=onmiss: the box's Modal proxy was baked by the controller (modal-lane.py overlay/prepare --on-miss) with STRICT_FIXTURES=true
#   plus the capture-on-miss admission (unchanged). The PLAYWRIGHT process env is derived from the SELECTED llm_mode instead:
#   strict -> STRICT_FIXTURES=true => pipeline 180 s / test 300 s; onmiss -> STRICT_FIXTURES=false => pipeline 600 s / test 720 s
#   (LLM_PROXY_FIXTURE_CAPTURE stays false). The npx shim forces + reads back that env after the LAST env load (controller env-file
#   install, preflight re-source/default) and refuses with QA_TIMEOUT_MODE_MISMATCH before Playwright/project creation. It also asserts
#   after the legs that the deployed proxy reports qa_onmiss == requested mode (strict runs must report false).
set -uo pipefail
umask 077
cd -P .
# Slot-clone identity (pool boxes): /work/heydonna-app is the real repo and /work/heydonna-app-300N a symlink to it, so `cd -P`
# lands on a name preflight's slot-clone guard rejects. Enter the slot path LOGICALLY only when it is the very same physical
# checkout (inode-equal) on this isolated box; the guard's intent (never deploy from a non-slot/PM checkout) is unchanged.
slot_link="/work/heydonna-app-300$1"
if [[ "$1" =~ ^[1-8]$ ]] && [ "$(basename "$PWD")" != "heydonna-app-300$1" ] && [ -L "$slot_link" ] && [ "$slot_link" -ef "$PWD" ]; then
  cd "$slot_link" || exit 2
  echo "SLOT_CLONE_PATH=logical $PWD -> $(pwd -P)"
fi
slot="$1"; expected_head="$2"; spec="$3"; mode="$4"; legs="$5"; test_line="${6:-}"; project="${7:-}"; with_deps="${8:-no}"; prod_build="${9:-no}"; trace="${10:-no}"
anchor_run="${11:-}"; anchor_box="${12:-}"; anchor_sha="${13:-}"   # controller-owned (remote-qa-spec.sh state), never from box files
llm_mode="${14:-strict}"
controller_run_id="${15:-}"
[[ "$controller_run_id" =~ ^[A-Za-z0-9._-]+$ ]] || { echo 'bad controller run id'; exit 2; }
qa=/root/qa; out="$qa/out"; mkdir -p "$out"
[[ "$slot" =~ ^[1-8]$ && "$expected_head" =~ ^[0-9a-f]{40}$ ]] || { echo 'bad slot/head'; exit 2; }
[[ "$spec" =~ ^tests/e2e/(specs|qa-tests)/[A-Za-z0-9_./-]+\.spec\.ts$ && "$spec" != *..* ]] || { echo 'bad spec path'; exit 2; }
case "$spec" in tests/e2e/qa-tests/*|tests/e2e/specs/qa-tests/*) project=qa-tests;; esac
[[ "$legs" =~ ^(GREEN|RED)(,(GREEN|RED))*$ ]] || { echo 'bad legs'; exit 2; }
[[ -z "$test_line" || "$test_line" =~ ^[1-9][0-9]*$ ]] || { echo 'bad test line'; exit 2; }
[[ -z "$project" || "$project" =~ ^[a-z0-9-]+$ ]] || { echo 'bad project'; exit 2; }
[[ "$prod_build" =~ ^(yes|no)$ && "$trace" =~ ^(yes|no)$ ]] || { echo 'bad prod_build/trace'; exit 2; }
[[ "$llm_mode" =~ ^(strict|onmiss)$ ]] || { echo 'bad llm_mode'; exit 2; }
source /root/qa/modal.env
export MODAL_CONFIG_PATH=/dev/null
set -a; source .env.local; set +a
export REMOTE_QA_RUN_ID="$controller_run_id"
unset CONVEX_DEPLOY_KEY ANTHROPIC_BASE_URL ANTHROPIC_API_KEY MODAL_KEY MODAL_SECRET
[[ "$(git rev-parse HEAD)" = "$expected_head" ]] || { echo 'Wrong head'; exit 2; }
[[ "${CONVEX_DEPLOYMENT:-}" = dev:* ]] || { echo 'Dev deployment required'; exit 2; }
dep="${CONVEX_DEPLOYMENT#dev:}"
case "$dep" in beloved-cardinal-*|loyal-lynx-*|prod-*|'') echo 'Unsafe deployment'; exit 2;; esac
[[ "${CONVEX_ADMIN_KEY%%|*}" = "dev:$dep" ]] || { echo 'Scoped dev admin key required'; exit 2; }
[[ "$NEXT_PUBLIC_CONVEX_URL" = "https://$dep.convex.cloud" ]] || { echo 'Deployment URL mismatch'; exit 2; }
# Synthetic auth only (rule 41), strict replay, proxy on. Capture is never enabled.
export REMOTE_BOX=1 SYNTH_E2E_AUTH=1 NEXT_PUBLIC_SYNTH_E2E_AUTH=1 SYNTH_E2E_NO_CLERK=1 SYNTH_CONVEX_PREVIEW=1
# Mode-derived Playwright-process env (baseline; the npx shim re-asserts it after the LAST env load and reads it back, see write_npx_shim).
# Capture stays OFF in both modes; llm_mode=onmiss only sets STRICT_FIXTURES=false for the Playwright helper deadlines (600 s / 720 s).
# The deployed Modal proxy stays strict + on-miss admission, so the spend policy is unchanged.
if [ "$llm_mode" = onmiss ]; then export STRICT_FIXTURES=false; else export STRICT_FIXTURES=true; fi
export LLM_PROXY_ENABLED=true LLM_PROXY_FIXTURE_CAPTURE=false
# Service-worker network tests assert this is set BEFORE the Playwright driver starts (e.g. sw-uploader-browser-proof spec ~L1416). Always on; inherited by
# preflight -> npx playwright. Inert for specs that do not read it.
export PW_EXPERIMENTAL_SERVICE_WORKER_NETWORK_EVENTS=1
unset E2E_CAPTURE_LEGAL_TESTS_1_TO_3
# Controller-written disposable-Convex ownership receipt (spec mode, --disposable-convex; same contract as capture). Anchors come
# from the controller's ARGUMENTS (its own state), set once, readonly, inherited by preflight -> Playwright -> spawned helpers,
# so a helper can cross-check receipt fields and the file hash right before its own writes (e.g. #12376 grant).
if [ -n "$anchor_run$anchor_box$anchor_sha" ]; then
  [[ "$anchor_run" =~ ^[A-Za-z0-9._-]+$ && "$anchor_box" =~ ^[A-Za-z0-9-]+$ && "$anchor_sha" =~ ^[0-9a-f]{64}$ && -f "$qa/convex-ownership.json" ]] \
    || { echo 'QA_ANCHORS_INVALID (controller anchors malformed or receipt missing)'; exit 2; }
  declare -rx QA_CONTROLLER_RUN_ID="$anchor_run" QA_EXPECTED_HEAD="$expected_head" QA_BOX_ID="$anchor_box" \
    QA_RECEIPT_SHA256="$anchor_sha" QA_CONVEX_OWNERSHIP_PATH="$qa/convex-ownership.json" QA_RUN_ID_PATH="$qa/run-id"
  echo "QA_CONVEX_OWNERSHIP path=$QA_CONVEX_OWNERSHIP_PATH mode=$(stat -c %a "$QA_CONVEX_OWNERSHIP_PATH") file_sha256_matches_anchor=$([ "$(sha256sum "$QA_CONVEX_OWNERSHIP_PATH" | cut -c1-64)" = "$anchor_sha" ] && echo yes || echo no) anchors=QA_CONTROLLER_RUN_ID,QA_EXPECTED_HEAD,QA_BOX_ID,QA_CONVEX_OWNERSHIP_PATH,QA_RECEIPT_SHA256"
  # --stripe-test-env / --flag lanes only (remote-qa-spec.sh pushes these): allowlisted Convex env setter for runtime secrets, e.g.
  #   STRIPE_WEBHOOK_SECRET=<whsec> python3 -I "$QA_CONVEX_ENV_HELPER" set-env --root "$QA_CONVEX_ENV_ROOT" --name STRIPE_WEBHOOK_SECRET --from-env STRIPE_WEBHOOK_SECRET
  if [ -r "$qa/convex-lane.py" ] && [ -r "$qa/convex-root/ownership.json" ]; then
    declare -rx QA_CONVEX_ENV_HELPER="$qa/convex-lane.py" QA_CONVEX_ENV_ROOT="$qa/convex-root"
    echo "QA_CONVEX_ENV_SETTER helper=$QA_CONVEX_ENV_HELPER root=$QA_CONVEX_ENV_ROOT allowlist=set-env allowlist(remote-qa-convex.py)"
  fi
fi
# leg_verdict LEG RC PREFLIGHT_LOG -> prints "ok" or a failure reason. GREEN must exit 0. RED must exit non-zero AND the preflight must report
# a real Playwright failure (playwright_exit>=1); a setup/egress failure with playwright_exit=0 or no result line is NOT a valid RED.
# (LEG_VERDICT_BEGIN/END delimit this function so the test can extract it.)
# LEG_VERDICT_BEGIN
leg_verdict() {
  local leg="$1" rc="$2" log="$3"
  case "$leg" in
    GREEN) [ "$rc" = 0 ] && echo ok || echo "green-failed"; return 0;;
    RED)
      if [ "$rc" = 0 ]; then echo "red-did-not-fail"
      elif sed 's/\x1b\[[0-9;]*[mGKHF]//g' "$log" 2>/dev/null | command grep -qE 'playwright_exit=[1-9][0-9]*'; then echo ok
      else echo "red-failed-outside-playwright"; fi
      return 0;;
    *) echo "bad-leg"; return 0;;
  esac
}
# LEG_VERDICT_END
qa_config() ( unset NODE_OPTIONS; export CONVEX_DEPLOY_KEY="$CONVEX_ADMIN_KEY"; node "$qa/config.cjs" "$1" "$qa/config.json" "$qa/config-before.json" )

preflight_pgid=
stop_preflight_group() {
  [ -z "$preflight_pgid" ] || { kill -TERM -- "-$preflight_pgid" 2>/dev/null || true; preflight_pgid=; }
}
cleanup() {
  local rc=$?
  trap - EXIT; set +e
  stop_preflight_group
  if [ -f "$qa/config-before.json" ] && [ ! -f "$qa/config-restored" ]; then
    qa_config restore >"$out/restore-config.log" 2>&1; r=$?; echo "$r" >"$out/restore-config.rc"
    [ "$r" = 0 ] && touch "$qa/config-restored" || rc=1
  fi
  for f in /tmp/preflight-*-slot"$slot"*.log /tmp/preflight-*-slot"$slot"*.json /tmp/preflight-setup-receipt-slot"$slot".json /tmp/preflight-convex-env-set-namespace.log; do [ ! -f "$f" ] || cp "$f" "$out/"; done
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
[ "$mode" = cleanup ] && exit 0

# CI-compatible signed Stripe webhook replay on this exact core spec. The deployment is verified disposable above.
if [ "$spec" = tests/e2e/specs/core/critical/add-credits-checkout.spec.ts ]; then
  [ -n "$anchor_run" ] && [ -n "$anchor_box" ] && [ -n "$anchor_sha" ] && [ -f "$qa/convex-ownership.json" ] || { echo QA_STRIPE_REQUIRES_DISPOSABLE; exit 3; }
  export STRIPE_E2E_TEST_WEBHOOK_URL="${NEXT_PUBLIC_CONVEX_URL%.convex.cloud}.convex.site/billing/stripe-webhook"
  export STRIPE_E2E_TEST_DEPLOYMENT="$CONVEX_DEPLOYMENT"
  export QA_STRIPE_SCOPED_CONVEX_CLI=1
  export STRIPE_E2E_TEST_WEBHOOK_SECRET="whsec_test_$(python3 -I -c 'import secrets; print(secrets.token_hex(24))')"
  python3 -I - "$qa/config.json" <<'PY_CONFIG' || exit 3
import json, os, sys
p = sys.argv[1]
with open(p) as f: config = json.load(f)
if 'STRIPE_WEBHOOK_SECRET' in config: raise SystemExit('STRIPE_CONFIG_CONFLICT')
config['STRIPE_WEBHOOK_SECRET'] = os.environ['STRIPE_E2E_TEST_WEBHOOK_SECRET']
with open(p, 'w') as f: json.dump(config, f)
PY_CONFIG
  echo 'QA_STRIPE_WEBHOOK_CONFIGURED source=generated_test_secret target=owned_disposable'
fi

# Same config discipline as the capture lane: snapshot once, apply the disposable Modal routing/strict flags, restore at exit.
qa_config snapshot >"$out/setup-config.log" 2>&1 && qa_config apply >>"$out/setup-config.log" 2>&1 || { echo 'config snapshot/apply failed'; exit 3; }

# Playwright runs a project's `dependencies` even when a spec file is named (the file filter does not reach them), so the unrelated
# core-rest-ai-edit spec would run first and gate the target. Single-spec lane: add --no-deps via a PATH shim (no repo edit).
# write_npx_shim DEST REAL_NPX_ABS: DEST rewrites ONLY `npx playwright test ...` (appends --no-deps); every other invocation, including
# `npx playwright install --with-deps ...`, is exec'd byte-for-byte to the ABSOLUTE real npx baked in at creation (never PATH lookup, so no recursion).
# (NPX_SHIM_BEGIN/END delimit this function so the test can extract it.)
# NPX_SHIM_BEGIN
#
# Optional MODE args (3rd+): write_npx_shim DEST REAL LLM_MODE(strict|onmiss) [NO_DEPS(yes|no, default yes)] [LOG_FILE].
# With LLM_MODE the shim ALSO derives the Playwright-process deadline env from the SELECTED llm_mode, right before each `playwright test`
# exec, i.e. AFTER every env load (the controller's .env.local install carrying the slot's STRICT_FIXTURES=true, preflight's re-source and
# its `STRICT_FIXTURES=${STRICT_FIXTURES:-true}` default). The mode is BAKED into the shim at creation, so no slot/box env can override it:
#   strict -> STRICT_FIXTURES=true  LLM_PROXY_ENABLED=true LLM_PROXY_FIXTURE_CAPTURE=false => pipeline 180 s / test 300 s (unchanged)
#   onmiss -> STRICT_FIXTURES=false LLM_PROXY_ENABLED=true LLM_PROXY_FIXTURE_CAPTURE=false => pipeline 600 s / test 720 s
# The deployed Modal proxy (strict + on-miss admission) and the spend policy are NOT touched; only this process env changes.
# It then READS BACK the env the child will inherit (via `env`), recomputes tests/e2e/helpers/pipeline-wait.ts getPipelineTimeout()/
# getTestTimeout() (+120 s) from it, prints `QA_TIMEOUT_MODE ...`, and REFUSES (`QA_TIMEOUT_MODE_MISMATCH`, exit 2, Playwright never
# starts, so no project is created) unless both equal the mode's expected deadlines. Without LLM_MODE the shim is the legacy one.
# (NPX_SHIM_BEGIN/END delimit this function so the test can extract it.)
write_npx_shim() {
  local dest="$1" real="$2" mode="${3:-}" no_deps="${4:-yes}" qa_log="${5:-}" exp_strict exp_p
  [[ "$real" = /* && -x "$real" ]] || { echo "NPX_SHIM_FAILED real npx not an absolute executable: '$real'"; return 1; }
  [[ "$no_deps" =~ ^(yes|no)$ ]] || { echo "NPX_SHIM_FAILED bad no_deps '$no_deps'"; return 1; }
  case "$mode" in
    '') ;;
    strict) exp_strict=true; exp_p=180000;;
    onmiss) exp_strict=false; exp_p=600000;;
    *) echo "NPX_SHIM_FAILED bad llm_mode '$mode'"; return 1;;
  esac
  {
    printf '#!/bin/bash\nreal=%q\nllm_mode=%q\nexp_strict=%q\nexp_p=%q\nexp_t=%q\nno_deps=%q\nqa_log=%q\n' \
      "$real" "$mode" "${exp_strict:-}" "${exp_p:-}" "$([ -n "$mode" ] && echo $((exp_p+120000)) || true)" "$no_deps" "$qa_log"
    cat <<'SHIM'
if [ "${1:-}" = playwright ] && [ "${2:-}" = test ]; then
  if [ -n "$llm_mode" ]; then
    export STRICT_FIXTURES="$exp_strict" LLM_PROXY_ENABLED=true LLM_PROXY_FIXTURE_CAPTURE=false
    rb() { env | sed -n "s/^$1=//p" | head -n 1; }
    s=$(rb STRICT_FIXTURES); e=$(rb LLM_PROXY_ENABLED); c=$(rb LLM_PROXY_FIXTURE_CAPTURE)
    if [ "$e" != true ]; then p=1200000; elif [ "$c" = true ]; then p=3600000; elif [ "$s" = true ]; then p=180000; else p=600000; fi
    t=$((p+120000))
    line="QA_TIMEOUT_MODE llm_mode=$llm_mode STRICT_FIXTURES=$s LLM_PROXY_ENABLED=$e LLM_PROXY_FIXTURE_CAPTURE=$c pipeline_timeout_ms=$p test_timeout_ms=$t expected_pipeline_timeout_ms=$exp_p expected_test_timeout_ms=$exp_t"
    printf '%s\n' "$line"; [ -z "$qa_log" ] || printf '%s\n' "$line" >>"$qa_log"
    if [ "$p" != "$exp_p" ] || [ "$t" != "$exp_t" ] || [ "$s" != "$exp_strict" ]; then
      line="QA_TIMEOUT_MODE_MISMATCH llm_mode=$llm_mode pipeline_timeout_ms=$p test_timeout_ms=$t expected_pipeline_timeout_ms=$exp_p expected_test_timeout_ms=$exp_t (refused before Playwright/project creation)"
      printf '%s\n' "$line" >&2; [ -z "$qa_log" ] || printf '%s\n' "$line" >>"$qa_log"
      exit 2
    fi
  fi
  if [ "$no_deps" = yes ]; then exec "$real" "$@" --no-deps; fi
  exec "$real" "$@"
fi
if [ "${QA_STRIPE_SCOPED_CONVEX_CLI:-}" = 1 ] && [ "${1:-}" = convex ] && [ "${2:-}" = run ] && [ "${3:-}" = --deployment-name ]; then
  [ "${4:-}" = "${STRIPE_E2E_TEST_DEPLOYMENT#dev:}" ] || { printf '%s\n' 'QA_STRIPE_DEPLOYMENT_MISMATCH' >&2; exit 2; }
  shift 4
  CONVEX_DEPLOY_KEY="$CONVEX_ADMIN_KEY" exec "$real" convex run "$@"
fi
exec "$real" "$@"
SHIM
  } >"$dest"
  chmod 755 "$dest"
}
# NPX_SHIM_END
# NPX_RESOLVE_BEGIN
# clean_abs_path PATH EXCLUDE_DIR -> PATH with only absolute entries (drops empty, ".", relative and EXCLUDE_DIR, i.e. our shim dir).
clean_abs_path() {
  local IFS=: d out=''
  for d in $1; do [[ "$d" = /* && "$d" != "$2" && "$d" != "$2/" ]] || continue; out="${out:+$out:}$d"; done
  printf '%s' "$out"
}
# resolve_real_npx CLEAN_PATH REPO_ROOT -> first npx on CLEAN_PATH that is an absolute, executable regular file (symlinks followed)
# outside REPO_ROOT, printed as its physical path. Ignores shell functions/aliases. Prints a reason and returns 1 when none qualifies.
resolve_real_npx() {
  local IFS=: d c dir target reject=''
  for d in $1; do
    c="$d/npx"; [ -e "$c" ] || continue
    dir=$(cd -P "$d" 2>/dev/null && pwd) && target=$(readlink -f "$c" 2>/dev/null) || { reject="$reject $c(unresolvable)"; continue; }
    [[ "$dir" = /* && "$target" = /* ]] || { reject="$reject $c(relative)"; continue; }
    [ -f "$target" ] && [ -x "$target" ] || { reject="$reject $c(not-executable-file)"; continue; }
    case "$dir/" in "${2%/}/"*) reject="$reject $c(inside-repo)"; continue;; esac
    case "$target" in "${2%/}/"*) reject="$reject $c(inside-repo)"; continue;; esac
    # Keep the PATH-entry name (physical dir + /npx), not the symlink target: npx -> npm/bin/npx-cli.js resolves relative to it.
    printf '%s/npx' "$dir"; return 0
  done
  printf 'no valid npx on absolute PATH%s' "${reject:+; rejected:$reject}"; return 1
}
# NPX_RESOLVE_END
spec_sha0=$(sha256sum "$spec" | cut -d' ' -f1)
echo "SPEC=$spec HEAD=$expected_head SPEC_SHA256_ORIGINAL=$spec_sha0 LEGS=$legs" | tee "$out/lane.txt"
# The shim is ALWAYS installed now (it also enforces the mode-derived Playwright deadline env, see write_npx_shim); --no-deps is
# appended only when with_deps != yes, exactly as before.
mkdir -p "$qa/bin"
# Pinned Stripe CLI (2026-12-01, PR #15470 journey spec: `stripe listen` failed spawn_error rc=-2 ENOENT on a browser-pool box).
# Official stripe/stripe-cli GitHub release tarball for linux x86_64, sha256-verified against BOTH the release's
# stripe-linux-checksums.txt and the pin below; installed per run under $qa/tools (no apt, no pool baseline change, wiped with the lease),
# idempotent (reused when the pinned version already answers), exposed on the spec process PATH via $qa/bin/stripe.
# Never logs in, never reads or prints a key; telemetry opted out for the version probe. Fail-open: an install problem prints
# STRIPE_CLI_UNAVAILABLE with the reason and the run continues (a spec that needs stripe then fails on its own, honestly).
# STRIPE_CLI_BEGIN
stripe_cli_ver=1.55.17
stripe_cli_sha=70a049329a4e470948678403106b9dcef944702cb92dbe38ae3cda7d876c0bcd
install_stripe_cli() {  # prints STRIPE_CLI_READY ... | STRIPE_CLI_UNAVAILABLE reason=...; rc 0 only when ready
  local v="$stripe_cli_ver" want="$stripe_cli_sha" d="$qa/tools/stripe-cli-$stripe_cli_ver" t tb="stripe_${stripe_cli_ver}_linux_x86_64.tar.gz" base got line
  base="https://github.com/stripe/stripe-cli/releases/download/v$v"
  if [ -x "$d/stripe" ] && [ "$(STRIPE_CLI_TELEMETRY_OPTOUT=1 "$d/stripe" --version 2>/dev/null | head -1)" = "stripe version $v" ]; then
    ln -sfn "$d/stripe" "$qa/bin/stripe" && echo "STRIPE_CLI_READY version=$v sha256=$want source=cached" && return 0
  fi
  command -v curl >/dev/null 2>&1 || { echo "STRIPE_CLI_UNAVAILABLE reason=no_curl_on_box"; return 1; }
  t=$(mktemp -d "$qa/.stripe-cli-XXXXXX") || { echo "STRIPE_CLI_UNAVAILABLE reason=mktemp_failed"; return 1; }
  if ! curl -fsSL --retry 2 --connect-timeout 15 --max-time 120 -o "$t/$tb" "$base/$tb" 2>/dev/null; then
    rm -rf -- "$t"; echo "STRIPE_CLI_UNAVAILABLE reason=tarball_download_failed"; return 1
  fi
  if ! curl -fsSL --retry 2 --connect-timeout 15 --max-time 60 -o "$t/checksums.txt" "$base/stripe-linux-checksums.txt" 2>/dev/null; then
    rm -rf -- "$t"; echo "STRIPE_CLI_UNAVAILABLE reason=checksums_download_failed"; return 1
  fi
  line=$(grep -E "^[0-9a-f]{64}  $tb\$" "$t/checksums.txt" | head -1)
  got=$(sha256sum "$t/$tb" | cut -d' ' -f1)
  if [ "${line%% *}" != "$want" ] || [ "$got" != "$want" ]; then
    rm -rf -- "$t"; echo "STRIPE_CLI_UNAVAILABLE reason=sha256_mismatch (release checksums line, pin and tarball must all agree)"; return 1
  fi
  mkdir -p "$d" && tar -xzf "$t/$tb" -C "$d" stripe 2>/dev/null && chmod 755 "$d/stripe" || { rm -rf -- "$t"; echo "STRIPE_CLI_UNAVAILABLE reason=extract_failed"; return 1; }
  rm -rf -- "$t"
  [ "$(STRIPE_CLI_TELEMETRY_OPTOUT=1 "$d/stripe" --version 2>/dev/null | head -1)" = "stripe version $v" ] \
    || { echo "STRIPE_CLI_UNAVAILABLE reason=version_probe_failed"; return 1; }
  ln -sfn "$d/stripe" "$qa/bin/stripe" && echo "STRIPE_CLI_READY version=$v sha256=$want source=release_verified"
}
# STRIPE_CLI_END
install_stripe_cli | tee -a "$out/lane.txt"
# Resolve the real npx by walking PATH directly. NOT `command -v`: the box's BOXPATH defines an `npx()` shell function (RTB_VITEST_CAP)
# in this same shell, so `command -v npx` returns the bare word "npx", which dirname/cd turned into "$PWD/npx" (NPX_SHIM_FAILED, #9021).
clean_path=$(clean_abs_path "$PATH" "$qa/bin")
real_npx=$(resolve_real_npx "$clean_path" "$(pwd -P)") || { echo "NPX_SHIM_FAILED ${real_npx:-npx not found on absolute PATH}"; exit 3; }
shim_no_deps=$([ "$with_deps" != yes ] && echo yes || echo no)
write_npx_shim "$qa/bin/npx" "$real_npx" "$([ "$llm_mode" = onmiss ] && echo onmiss || echo strict)" "$shim_no_deps" "$out/timeout-mode.txt" || exit 3
export PATH="$qa/bin:$clean_path"; echo "PLAYWRIGHT_NO_DEPS=$([ "$shim_no_deps" = yes ] && echo shim || echo off) real_npx=$real_npx" | tee -a "$out/lane.txt"
# Expected effective Playwright deadlines for the SELECTED mode (the shim enforces and reads them back before every `playwright test`).
if [ "$llm_mode" = onmiss ]; then exp_pipeline_ms=600000; exp_test_ms=720000; else exp_pipeline_ms=180000; exp_test_ms=300000; fi
: >"$out/timeout-mode.txt"
echo "QA_TIMEOUT_MODE_EXPECTED llm_mode=$llm_mode pipeline_timeout_ms=$exp_pipeline_ms test_timeout_ms=$exp_test_ms (enforced after the last env load, verified before project creation)" | tee -a "$out/lane.txt"
: >"$out/legs.tsv"; printf 'leg\tname\trc\tspec_sha256_during_run\tstate\tverdict\n' >>"$out/legs.tsv"
lane_rc=0; n=0; restored_ok=1
for leg in ${legs//,/ }; do
  n=$((n+1)); tag="leg$n-$leg"; ld="$out/$tag"; mkdir -p "$ld"
  if [ "$leg" = RED ]; then
    if ! git apply --check "$qa/mutate.patch" >"$ld/mutate.log" 2>&1 || ! git apply "$qa/mutate.patch" >>"$ld/mutate.log" 2>&1; then
      echo "RED_PATCH_APPLY_FAILED (see $tag/mutate.log)"; printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$n" "$leg" 90 - patch-failed patch-failed >>"$out/legs.tsv"; lane_rc=1; break
    fi
    git diff -- tests >"$ld/mutation.diff"; sha256sum "$ld/mutation.diff" >>"$out/mutation.sha256"
  fi
  during_sha=$(sha256sum "$spec" | cut -d' ' -f1)
  export E2E_RUN_NAMESPACE="local-repro-slot${slot}-foreground-$(date +%s)-$$"
  export SYNTH_E2E_SUBJECT="synth-local-${E2E_RUN_NAMESPACE#local-repro-slot${slot}-}"
  # Leg lifecycle: kill and verify any Next/egress listener left by the prior leg (stale Next PID => "already running", missing observer heartbeats => egress 409).
  for lp in $((3000+slot)) $((18477+slot)); do
    for _i in 1 2 3 4 5; do
      pids=$(ss -ltnpH "sport = :$lp" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u)
      [ -n "$pids" ] || break
      echo "LEG_PRECLEAN port=$lp killing pids=$(echo $pids)"; kill $pids 2>/dev/null; sleep 2; kill -9 $pids 2>/dev/null; sleep 1
    done
    [ -z "$(ss -ltnH "sport = :$lp" 2>/dev/null)" ] || { echo "LEG_PRECLEAN_FAILED port=$lp still listening"; lane_rc=1; break 2; }
  done
  rm -rf test-results playwright-report
  args=(--spec "$spec" --workers=1)
  [ -z "$test_line" ] || args+=(--test-line "$test_line")
  [ -z "$project" ] || args+=(--project "$project")
  [ "$prod_build" = no ] || args+=(--prod-build)
  # --trace: box-worktree-only edit of the trace/video mode (no timeout/retry change); reverted right after the leg.
  if [ "$trace" = yes ]; then
    cp playwright.config.ts "$qa/playwright.config.ts.orig"
    sed -i -E "s/^(\s*)trace: '[a-z-]+',/\\1trace: 'on',/; s/^(\s*)video: '[a-z-]+',/\\1video: 'on',/" playwright.config.ts
    grep -qE "^\s*trace: 'on'," playwright.config.ts || { echo 'TRACE_PATCH_FAILED'; cp "$qa/playwright.config.ts.orig" playwright.config.ts; lane_rc=1; break; }
  fi
  echo "=== $tag start $(date -u +%FT%TZ) spec_sha256=$during_sha"
  setsid env -u CONVEX_DEPLOY_KEY bash scripts/e2e/local-repro-preflight.sh "${args[@]}" >"$ld/preflight.log" 2>&1 &
  preflight_pgid=$!
  wait "$preflight_pgid"
  rc=$?
  stop_preflight_group
  echo "=== $tag rc=$rc"
  if [ "$trace" = yes ]; then
    cp "$qa/playwright.config.ts.orig" playwright.config.ts
    git diff --quiet -- playwright.config.ts || { echo 'TRACE_RESTORE_FAILED'; lane_rc=1; }
  fi
  state=ok
  if [ "$leg" = RED ]; then
    git apply -R "$qa/mutate.patch" >>"$ld/mutate.log" 2>&1
    after_sha=$(sha256sum "$spec" | cut -d' ' -f1)
    if [ "$after_sha" != "$spec_sha0" ] || ! git diff --quiet -- tests; then state=MUTATION_NOT_RESTORED; restored_ok=0; lane_rc=1; fi
  fi
  verdict=$(leg_verdict "$leg" "$rc" "$ld/preflight.log")
  [ "$verdict" = ok ] || { lane_rc=1; echo "LEG_VERDICT $tag rc=$rc $verdict"; }
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$n" "$leg" "$rc" "$during_sha" "$state" "$verdict" >>"$out/legs.tsv"
  # Evidence: named assertion lines + result counts (ANSI stripped), Playwright log and test-results (screenshots/trace/video on failure).
  sed 's/\x1b\[[0-9;]*[mGKHF]//g' "$ld/preflight.log" | command grep -nE '^\s+[0-9]+\) \[|Error:|expect\(|Expected|Received|Timeout|^\s+(✓|✘|-|ok|x) |[0-9]+ (passed|failed|skipped|did not run|flaky)|PASS|FAIL|424|fixture|FIXTURE|miss|MODAL_READINESS|no-Clerk|Clerk' | head -300 >"$ld/assertions.txt"
  cp -r test-results "$ld/test-results" 2>/dev/null
  if [ "$trace" = yes ]; then
    mkdir -p "$ld/traces"
    find test-results -type f \( -name 'trace.zip' -o -name '*.webm' \) 2>/dev/null | while read -r f; do cp "$f" "$ld/traces/$(echo "${f#test-results/}" | tr '/' '__')"; done
    find "$ld/traces" -type f -exec sha256sum {} + >"$ld/traces.sha256" 2>/dev/null
  fi
  for f in /tmp/preflight-playwright-slot"$slot"-*.log; do [ ! -f "$f" ] || { cp "$f" "$ld/"; rm -f "$f"; }; done
  [ "$state" = ok ] || break
done
# Deployed-proxy mode check (same readiness payload the capture lane's `modal-lane.py ready` reads): qa_onmiss must equal the
# requested mode. A strict run whose proxy could capture, or an on-miss run whose proxy cannot, fails the lane.
if [ -r "$qa/endpoints.env" ]; then
  ( set +u; source "$qa/endpoints.env"
    curl --fail --silent --show-error --max-time 90 --config <(printf 'header = "X-API-Key: %s"\n' "${MODAL_API_KEY:-}") \
      "${MODAL_DOCX_ENDPOINT_URL%/}/llm-proxy-readiness" ) >"$qa/proxy-mode.json" 2>"$out/proxy-mode.err"
  proxy_mode=$(python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); print("%s qa_onmiss=%s" % (d.get("mode"), str(bool(d.get("qa_onmiss"))).lower()))' "$qa/proxy-mode.json" 2>/dev/null || echo "unreadable qa_onmiss=unknown")
  want=$([ "$llm_mode" = onmiss ] && echo true || echo false)
  echo "QA_PROXY_MODE requested=$llm_mode deployed_mode=$proxy_mode" | tee -a "$out/lane.txt"
  [ "$proxy_mode" = "strict qa_onmiss=$want" ] || { echo "QA_PROXY_MODE_MISMATCH expected=strict qa_onmiss=$want" | tee -a "$out/lane.txt"; lane_rc=1; }
else
  echo "QA_PROXY_MODE requested=$llm_mode deployed_mode=unchecked (no endpoints.env: preflight never resolved Modal)" | tee -a "$out/lane.txt"
  [ "$llm_mode" = strict ] || lane_rc=1
fi
sha256sum "$spec" >"$out/spec-final.sha256"
git diff --stat -- tests >"$out/tests-tree-diff-stat.txt"
echo "LANE_RC=$lane_rc" | tee -a "$out/lane.txt"
echo "RESTORED_SPEC_SHA_MATCHES_ORIGINAL=$([ "$(sha256sum "$spec" | cut -d' ' -f1)" = "$spec_sha0" ] && echo yes || echo no)" | tee -a "$out/lane.txt"
cat "$out/legs.tsv"
exit "$lane_rc"

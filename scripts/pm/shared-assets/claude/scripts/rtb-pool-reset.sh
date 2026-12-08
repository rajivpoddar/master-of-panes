#!/usr/bin/env bash
# rtb-pool-reset.sh MODE LEASE_GEN RESET_GEN EXPECT [PRESERVE_REF] - runs as root ON a warm-pool box (piped over ssh by
# remote-test-box.sh, with BASE_MANIFEST prepended by the Mac); never run on the Mac.
#
# CTO REVISE 1 (C0ALZJHGE49 thread 1793248804.396899, ts 1793256903.736229) and REVISE 2 (ts 1793267173.263609):
# - Expected-generation fence: the FIRST action is an atomic compare-and-swap of /var/lib/rtb/gen from EXPECT to the
#   reset's own value. A mismatch exits 4 (POOL_RESET_GEN_MISMATCH) before ANY side effect (no kill, no file change).
# - Fail-closed discovery BEFORE any TERM/KILL: every probe (/proc, cgroups, systemctl, docker, crontab/at, unit files)
#   must succeed; a probe error is exit 1 (POOL_RESET_DISCOVERY_FAILED) and nothing is killed. Discovery is bound to the
#   lease generation: only rtb.slice/rtb-g<LEASE_GEN>-*.scope is accounted work.
# - Baseline by CONTENT: unit files (system + user dirs, generators, transient, drop-ins) are compared as
#   "<sha256>  <path>" against the baked manifest. Any added, missing or modified file is unaccounted -> quarantine.
# - Unaccounted work -> exit 2 POOL_RESET_QUARANTINE with NOTHING killed (discovery runs before any kill).
# - Preemption (MODE=preempt) preserves unpushed owner work before any kill: every local branch, HEAD, the index and the
#   working tree (incl. untracked files) are bundled and pushed to refs/heads/<PRESERVE_REF> with the lease's own deploy
#   key. If that push fails the reset stops (exit 1) and nothing is killed or cleaned.
#
# Box fence values in /var/lib/rtb/gen (flock /var/lib/rtb/fence.lock):
#   <G> lease G may start commands | X<G> lease G expired (no new starts) | R<RG> reset RG running | F<RG> verified free
# BASE_MANIFEST = "<sha256|link:target>  <path>" lines of the baked image (same generator as unit_manifest).
# Modes: release (owner), preempt (authorized preemption), expired (owner gone, work proven stopped), legacy (pre-fence
#        lease, owner release), fresh (new box), probe (expired lease: G -> XG, then IDLE/BUSY report, no kills),
#        rebuild (admin --rebuild of ONE broken member, CTO REVISE ts 1793335296.727759 + REVISE 2 ts 1793339150.780249:
#        fence EXPECT -> R<RG> FIRST and leave it there through destruction; the SAME fail-closed discovery below; refuse
#        on ANY unaccounted item, live lease process, other SSH session, sshd child (accepted / pre-auth, incl. those still
#        in ssh.service) or :22 socket outside this script's own ancestry; seal the SSH listener; discover AGAIN (late
#        launchers); then HOLD reset.lock + fence.lock and serve the controller on the SAME stdin: FINAL re-runs every
#        check right before the provider delete, DONE holds the locks until the box is destroyed, ABORT/EOF refuses.
#        COMMIT (after FINAL_OK, acked POOL_REBUILD_COMMITTED before the controller may issue the delete) marks that the
#        provider delete may be issued: from then on ABORT/EOF/timeout/bad control NEVER restore SSH (CTO REVISE v2 P1,
#        ts 1793342712.674089); the box stays sealed (exit 5) until an authoritative deletion/non-deletion disposition.
#        Never kills anything. Pre-commit refusal: exit 2, fence stays R<RG>, SSH listener restored).
# Exit: 0 OK | 1 fail (box left as-is or fenced R<RG>) | 2 quarantine | 3 another reset running | 4 generation mismatch
set -uo pipefail
MODE="${1:?mode}" LG="${2:?lease gen}" RG="${3:?reset gen}" EXPECT="${4:?expected fence}" PRESERVE_REF="${5:-}"
# Fenced expired-reconcile (CTO ts 1796354127.710799): the controller passes the literal 5th arg `expired-reconcile` ONLY from
# pool_rebuild_one --reconcile-expired (browser pool, ledger state rebuilding after begin-expired-rebuild). It is honoured in rebuild
# mode alone and relaxes ONLY the LEASE_PIDS check (orphaned work inside the dead lease's own cgroup scope; the in-place
# provider rebuild wipes it). Nothing is killed. Every other rebuild check stays enforced.
RECONCILE_EXPIRED=0
if [ "$MODE" = rebuild ] && [ "$PRESERVE_REF" = expired-reconcile ]; then RECONCILE_EXPIRED=1; PRESERVE_REF=""; fi
[[ "$LG" =~ ^[0-9]+$ && "$RG" =~ ^[0-9]+$ && "$EXPECT" =~ ^(|[XRF]?[0-9]+|NONE)$ ]] || { echo "POOL_RESET_FAIL bad_args"; exit 1; }
case "$MODE" in operator-inspect|operator-terminate|release|idle|preempt|expired|legacy|fresh|probe|rebuild|orphan) ;; *) echo "POOL_RESET_FAIL bad_mode"; exit 1;; esac
# Expired-orphan auto reset is FAIL-CLOSED (CTO REVISE ts 1793607077.577799): no ownership/launch exclusion is held from
# the owner observation through snapshot/kill/cleanup, so a returning writer could race it. Refuse before ANY side effect
# (no lock, no CAS, no discovery): the box stays exactly as found. Resolve custody by hand.
[ "$MODE" != orphan ] || { echo "POOL_RESET_ORPHAN_REFUSED gen=$LG reset_gen=$RG expect=$EXPECT (no exclusion held; box untouched)"; exit 1; }
# Operator recovery is deliberately restricted to the single authorized quarantined lease.
case "$MODE" in operator-inspect|operator-terminate)
  [ "$LG:$RG:$EXPECT:$PRESERVE_REF:$(hostname)" = '1047:1052:R1052:/var/lib/rtb/operator-preserved.json:rtb-pool-02-115935' ] || { echo 'POOL_OPERATOR_REFUSED binding (nothing touched)'; exit 2; }
;; esac
ORPHAN=0
[ "$MODE" != preempt ] || [[ "$PRESERVE_REF" =~ ^rtb-preserved/rtbl-[0-9a-f]{16}-[0-9]{6}$ ]] || { echo "POOL_RESET_FAIL bad_preserve_ref"; exit 1; }
W=/work/heydonna-app
R=/var/lib/rtb
PRES=/var/lib/rtb-preserved   # preempt custody bundle store (outside every cleanup path)
CG=/sys/fs/cgroup
mkdir -p "$R" && chmod 700 "$R" || { echo "POOL_RESET_FAIL state_dir"; exit 1; }
exec 7>>"$R/reset.lock" || { echo "POOL_RESET_FAIL lock"; exit 1; }
flock -n 7 || { echo "POOL_RESET_BUSY another reset is running"; exit 3; }
# A committed rebuild (provider delete may have been issued) is never reset/reopened by any mode (CTO REVISE v2 P1).
[ ! -e "$R/rebuild.committed" ] || { echo "POOL_RESET_FAIL rebuild_committed $(cat "$R/rebuild.committed" 2>/dev/null) (sealed quarantine; no side effects)"; exit 1; }

# ---- 1. expected-generation fence (compare-and-swap) BEFORE any side effect ----
cas() {  # cas EXPECTED NEW -> 0 iff the fence held EXPECTED ("NONE" = no file) and now holds NEW
  local cur rc=0
  exec 8>>"$R/fence.lock" && flock -x 8 || return 9
  if [ -e "$R/gen" ]; then cur=$(cat "$R/gen") || rc=9; else cur=NONE; fi
  if [ $rc = 0 ]; then
    if [ "$cur" = "$1" ]; then printf '%s' "$2" >"$R/gen.tmp" && mv "$R/gen.tmp" "$R/gen" || rc=9
    else CAS_SEEN="$cur"; rc=1; fi
  fi
  flock -u 8; exec 8>&-
  return $rc
}
CAS_SEEN=""
if [ "$MODE" = probe ]; then NEW="X$LG"; else NEW="R$RG"; fi
if ! cas "$EXPECT" "$NEW"; then
  # The probe may be re-run on an already-fenced expired lease (X<G> -> X<G>); anything else is a mismatch.
  if [ "$MODE" = probe ] && [ "$CAS_SEEN" = "X$LG" ]; then :
  else echo "POOL_RESET_GEN_MISMATCH expected=$EXPECT box=${CAS_SEEN:-error} (no side effects)"; exit 4; fi
fi
# The controller binds the ledger to R<RG> ONLY on this box-attested line (CTO REVISE 2 P2).
[ "$MODE" != rebuild ] || echo "POOL_REBUILD_CAS fence=R$RG observed"

# ---- 2. fail-closed, generation-bound discovery (NO kills before this succeeds) ----
# discover writes unaccounted items to $R/disc.out, sets LEASE_PIDS / LEASE_SCOPES, returns 0 only if EVERY probe
# succeeded. It runs in THIS shell (redirect, no pipe / process substitution), so its state and status are real.
mycg=$(cut -d: -f3 /proc/self/cgroup) || { echo "POOL_RESET_DISCOVERY_FAILED self_cgroup (nothing killed)"; exit 1; }
keep=" $$ "; p=$$
while [ "$p" -gt 1 ] 2>/dev/null; do
  p=$(awk '{print $4}' "/proc/$p/stat") || { echo "POOL_RESET_DISCOVERY_FAILED ancestry (nothing killed)"; exit 1; }
  keep="$keep$p "
done
is_control() {  # $1 pid $2 cgroup $3 comm
  case "$keep" in *" $1 "*) return 0;; esac
  [ "$2" = "$mycg" ] && return 0
  case "$2" in /|/init.scope|*/user@*.service/init.scope) return 0;; esac
  case "$2" in /user.slice/*/session-*.scope) case "$3" in sshd|sshd-session|sshd-auth) return 0;; esac;; esac
  case "$2" in */user@0.service/*/dbus.service|*/user@0.service/*/launchpadlib-cache-clean.service) return 0;; esac
  return 1
}
# Content manifest of every unit source systemd can load: "<sha256|link:target>  <path>", sorted, strict errors.
unit_manifest() {
  python3 -I - "$LG" <<'PY'
import hashlib, os, re, sys
lg = sys.argv[1]
roots = ["/etc/systemd/system", "/run/systemd/system", "/run/systemd/transient", "/lib/systemd/system",
         "/usr/lib/systemd/system", "/etc/systemd/user", "/usr/lib/systemd/user", "/root/.config/systemd",
         "/run/user/0/systemd/transient", "/etc/systemd/system.control", "/run/systemd/system.control"]
skip = re.compile(r"^/run/systemd/transient/(session-[0-9]+\.scope|rtb\.slice|rtb-g%s-[0-9a-f]+\.scope)$" % re.escape(lg))
out = []
def walk(d):
    for e in os.scandir(d):                      # raises on unreadable dirs -> nonzero exit
        p = e.path
        if e.is_symlink():
            out.append("link:%s  %s" % (os.readlink(p), p))
        elif e.is_dir(follow_symlinks=False):
            walk(p)
        elif e.is_file(follow_symlinks=False):
            if skip.match(p):
                continue
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for c in iter(lambda: f.read(1 << 20), b""):
                    h.update(c)
            out.append("%s  %s" % (h.hexdigest(), p))
        else:
            out.append("special  %s" % p)
for r in roots:
    if os.path.lexists(r):
        if os.path.islink(r):
            out.append("link:%s  %s" % (os.readlink(r), r))
        else:
            walk(r)
out.sort(key=lambda l: l.split("  ", 1)[1])
sys.stdout.write("".join(l + "\n" for l in out))
PY
}
LEASE_PIDS=""; LEASE_SCOPES=""
discover() {
  local d pid cg comm cwd out f n e=0
  LEASE_PIDS=""; LEASE_SCOPES=""
  : >"$R/disc.out" || return 9
  {
    [ "$(stat -fc %T "$CG")" = cgroup2fs ] || { echo "discovery_error cgroup2_unavailable"; e=1; }
    for d in "$CG"/rtb.slice/*.scope; do
      [ -d "$d" ] || continue
      f=$(basename "$d")
      if [ "$LG" -gt 0 ] && [[ "$f" == rtb-g"$LG"-*.scope ]]; then LEASE_SCOPES="$LEASE_SCOPES $f"; continue; fi
      out=$(cat "$d/cgroup.procs") || { [ -d "$d" ] && { echo "discovery_error read $d"; e=1; }; continue; }
      [ -z "$out" ] || echo "foreign_rtb_scope $f"
    done
    for d in /proc/[0-9]*; do
      pid=${d#/proc/}
      if ! cg=$(cut -d: -f3 "$d/cgroup" 2>/dev/null); then [ -d "$d" ] && { echo "discovery_error cgroup pid=$pid"; e=1; }; continue; fi
      if ! comm=$(cat "$d/comm" 2>/dev/null); then [ -d "$d" ] && { echo "discovery_error comm pid=$pid"; e=1; }; continue; fi
      [ -n "$cg" ] || continue                                    # kernel thread
      if [ "$LG" -gt 0 ] && [[ "$cg" == /rtb.slice/rtb-g"$LG"-*.scope ]]; then LEASE_PIDS="$LEASE_PIDS $pid"; continue; fi
      is_control "$pid" "$cg" "$comm" && continue
      case "$cg" in
        /user.slice/*) echo "unfenced_process pid=$pid comm=$comm cg=$cg";;
        /rtb.slice/*) echo "foreign_rtb_process pid=$pid comm=$comm cg=$cg";;
        *) if cwd=$(readlink "$d/cwd" 2>/dev/null); then
             case "$cwd" in /work|/work/*|/root/qa*|/dev/shm*|/tmp/*|/var/tmp/*) echo "escaped_process pid=$pid comm=$comm cwd=$cwd cg=$cg";; esac
           elif [ -d "$d" ]; then echo "discovery_error cwd pid=$pid"; e=1; fi;;
      esac
    done
    if command -v docker >/dev/null; then
      if out=$(docker ps -aq 2>&1); then [ -z "$out" ] || echo "docker_containers n=$(wc -l <<<"$out" | tr -d ' ')"
      else echo "discovery_error docker_ps"; e=1; fi
    fi
    out=$(crontab -l 2>&1); n=$?
    if [ $n = 0 ]; then echo "root_crontab"; elif [[ "$out" != *"no crontab for"* ]]; then echo "discovery_error crontab"; e=1; fi
    for f in /var/spool/cron/crontabs/*; do [ -e "$f" ] && echo "crontab_file $f"; done
    if out=$(atq 2>&1); then [ -z "$out" ] || echo "at_jobs n=$(wc -l <<<"$out" | tr -d ' ')"; else echo "discovery_error atq"; e=1; fi
    if out=$(systemctl list-units --no-legend --plain --all --type=service,timer,socket,path,scope 2>&1); then
      while read -r f _; do case "$f" in run-*) echo "transient_unit $f";; esac; done <<<"$out"
    else echo "discovery_error systemctl_list_units"; e=1; fi
    if ! out=$(systemctl --user -M root@ list-units --no-legend --plain --all 2>&1); then echo "discovery_error user_systemctl"; e=1; fi
    if unit_manifest >"$R/manifest.now"; then
      printf '%s\n' "$BASE_MANIFEST" >"$R/manifest.base" || { echo "discovery_error baseline_write"; e=1; }
      # Paths in the baseline but changed/missing, and paths new or changed on the box (content compare).
      out=$(python3 -I - "$R/manifest.base" "$R/manifest.now" "$MODE" <<'PY'
import sys
def load(p):
    m = {}
    for l in open(p):
        l = l.rstrip("\n")
        if l:
            h, path = l.split("  ", 1)
            m[path] = h
    return m
b, n = load(sys.argv[1]), load(sys.argv[2])
# Provisioning disables these exact Ubuntu enablement links; OS updates can recreate them.
apt_links = {
    '/etc/systemd/system/multi-user.target.wants/unattended-upgrades.service',
    '/etc/systemd/system/timers.target.wants/apt-daily-upgrade.timer',
    '/etc/systemd/system/timers.target.wants/apt-daily.timer',
}
# Rebuild mode only (PM lifecycle action, ladder pel-mx3r98yh-e7a62a0b option A): the one unit file a WebKit-deps apt
# install adds to an unbaked member. Tolerated ONLY as: this exact path, absent from the baseline, a regular
# non-symlink file, owned solely by glib-networking-services per dpkg, and byte-identical to the package's file
# (dpkg --verify clean, plus a fresh sha256 equal to the manifest's). Any other path/state stays unaccounted.
GLIB_PACRUNNER = '/usr/lib/systemd/user/glib-pacrunner.service'
GLIB_PACRUNNER_PKG = 'glib-networking-services'
def glib_pacrunner_ok(p, nh):
    import hashlib, os, subprocess
    try:
        if p != GLIB_PACRUNNER or nh.startswith('link:') or nh == 'special':
            return False
        if os.path.realpath(p) != p or os.path.islink(p) or not os.path.isfile(p):
            return False
        h = hashlib.sha256()
        with open(p, 'rb') as f:
            for c in iter(lambda: f.read(1 << 20), b''):
                h.update(c)
        if h.hexdigest() != nh:
            return False
        env = {'LC_ALL': 'C', 'PATH': '/usr/sbin:/usr/bin:/sbin:/bin'}
        s = subprocess.run(['/usr/bin/dpkg', '-S', '--', p], env=env, capture_output=True, text=True, timeout=30)
        if s.returncode != 0 or s.stdout.strip() != GLIB_PACRUNNER_PKG + ': ' + p:
            return False
        v = subprocess.run(['/usr/bin/dpkg', '--verify', GLIB_PACRUNNER_PKG], env=env, capture_output=True, text=True, timeout=60)
        return v.returncode == 0 and not v.stdout.strip() and not v.stderr.strip()
    except Exception:
        return False
for p in sorted(set(b) | set(n)):
    if sys.argv[3] == 'rebuild' and p not in b and p in apt_links and n[p].startswith('link:'):
        continue
    if sys.argv[3] == 'rebuild' and p not in b and p in n and p == GLIB_PACRUNNER and glib_pacrunner_ok(p, n[p]):
        continue
    if p not in n:
        print("unit_missing " + p)
    elif p not in b:
        print("unit_added " + p)
    elif b[p] != n[p]:
        print("unit_modified " + p)
PY
) || { echo "discovery_error manifest_compare"; e=1; }
      [ -z "$out" ] || printf '%s\n' "$out"
    else echo "discovery_error unit_manifest"; e=1; fi
  } >"$R/disc.out"
  return $e
}
# rebuild mode only: other SSH sessions (anything in a session scope other than this script's own) could launch work
# after any check, so they are unaccounted for a rebuild. Probe error -> nonzero (fail closed).
foreign_sessions() {
  local d cg
  for d in /proc/[0-9]*; do
    if ! cg=$(cut -d: -f3 "$d/cgroup" 2>/dev/null); then [ -d "$d" ] && return 1; continue; fi
    case "$cg" in /user.slice/*/session-*.scope) [ "$cg" = "$mycg" ] || echo "foreign_ssh_session pid=${d#/proc/} cg=$cg";; esac
  done
}
# rebuild mode only: SSH launchers outside this script's own ancestry ($keep: our sshd-session chain and the listener).
# An accepted or pre-auth connection is an sshd child that may still sit in ssh.service (cwd /) before PAM moves it, so
# the check is by comm AND by ssh service cgroup AND by established :22 socket owner. Probe error -> nonzero.
ssh_launchers() {
  local d pid cg comm out line p pids
  for d in /proc/[0-9]*; do
    pid=${d#/proc/}
    case "$keep" in *" $pid "*) continue;; esac
    if ! cg=$(cut -d: -f3 "$d/cgroup" 2>/dev/null); then [ -d "$d" ] && return 1; continue; fi
    if ! comm=$(cat "$d/comm" 2>/dev/null); then [ -d "$d" ] && return 1; continue; fi
    case "$comm" in sshd|sshd-session|sshd-auth) echo "ssh_launcher pid=$pid comm=$comm cg=$cg"; continue;; esac
    case "$cg" in */ssh.service|*/ssh.socket|*/ssh@*.service|*/system-ssh*.slice/*) echo "ssh_service_process pid=$pid comm=$comm cg=$cg";; esac
  done
  out=$(ss -Htnp state established '( sport = :22 )' 2>&1) || return 1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    pids=$(printf '%s\n' "$line" | grep -oE 'pid=[0-9]+' | cut -d= -f2)
    [ -n "$pids" ] || { echo "ssh_socket_unowned $line"; continue; }
    for p in $pids; do case "$keep" in *" $p "*) ;; *) echo "ssh_socket pid=$p";; esac; done
  done <<<"$out"
}
# rebuild mode only: stop accepting new SSH connections (existing sessions, incl. this one, live in session scopes and
# survive). Verified by the absence of any sshd / :22 listener; a probe failure is a seal failure.
SEAL_ATTEMPTED=0
seal_launchers() {
  local out
  SEAL_ATTEMPTED=1
  systemctl stop ssh.socket ssh.service >/dev/null 2>&1
  out=$(ss -Hltnp 2>&1) || return 1
  ! printf '%s\n' "$out" | grep -qE '"sshd"|[:.]22[[:space:]]'
}
unseal_launchers() { systemctl start ssh.socket >/dev/null 2>&1 || systemctl start ssh.service >/dev/null 2>&1; }
# Set once COMMIT is accepted: the provider delete may have been issued, so nothing below may ever unseal.
REBUILD_COMMITTED=0
# Run discovery; a failure (or any discovery_error line) stops the reset with nothing killed.
discover; DRC=$?
if [ $DRC != 0 ] || grep -q '^discovery_error' "$R/disc.out"; then
  echo "POOL_RESET_DISCOVERY_FAILED rc=$DRC (nothing killed)"; grep '^discovery_error' "$R/disc.out" | head; exit 1
fi
NUNACC=$(grep -c . "$R/disc.out")

# Preserve receipt + pidfd-bound operator termination, never a discovery exemption or free receipt.
# Upload deployed rtb-operator-terminate.py to $R first; operator-inspect is the no-signal dry run.
case "$MODE" in operator-inspect|operator-terminate)
  python3 -I "$R/rtb-operator-terminate.py" "$MODE" "$LG" "$RG" "$EXPECT" "$PRESERVE_REF"
  exit $?
;; esac

# ---- 2c. ignored-untracked custody guard (CTO REVISE ts 1793622638.816529) ----
# The preserve snapshot (`git add -A`) and the nothing-to-preserve decision never see IGNORED untracked files, and the
# cleanup below (`git clean -ffdxq`, ignored-entry rm) deletes them. Ignored status is NOT evidence a file is disposable.
# So every ignored untracked path must be on this documented allowlist, else the reset REFUSES before kill/cleanup/free
# (preempt: preserve_failed custody, scopes left frozen; other modes: pre-kill custody quarantine). Nothing is ever
# `git add -f`-ed, bundled or pushed, and file CONTENTS are never read into output (names + hashes only).
# Allowlist = outputs regenerated from tracked sources by a documented command:
#   node_modules/ (bun install, lockfile)   .next/ .open-next/ .wrangler/ .turbo/ (next/opennext/wrangler/turbo build)
#   *.tsbuildinfo next-env.d.ts worker-configuration.d.ts (tsc/next/wrangler types)   __pycache__/ *.pyc *.pyo .pytest_cache/
#   app/api/chat/support/docs-context.generated.ts convex/lib/docs-context.generated.ts (postinstall generate-docs-context)
#   public/processing-videos.json (prebuild generate-overlay-videos)   coverage/ test-results/ playwright-report/
#   .vitest-result.json .vitest/ vitest-*.log logs/ e2e-results/ screenshots/ test-screenshots/ traces/ __screenshots__/
#   reports/ html/ out/ build/ playwright/.cache/ *.egg-info/ (test/dev-server/build run outputs, regenerated by rerunning)   tests/e2e/.auth/ (synthetic
#   storage state, re-minted by global setup)
#   .tsc-cache/ (tsconfig tsBuildInfoFile dir) only while it holds nothing but *.tsbuildinfo files
#   .husky/_/ (husky `prepare` hook stubs) ONLY when every entry content-verifies against the husky generator: h ==
#   node_modules/husky/husky byte-for-byte (or the pinned 9.1.7 sha256), .gitignore/stubs/husky.sh == the pinned 9.1.7 generator sha256s; else refused
# plus ONE env copy: .env.local, only while it byte-matches the sha256 the QA lane recorded in $ENVREC when it installed
# the copy from the slot's authoritative .env.local (any later edit no longer matches -> refused, like the harness rows).
ENVREC=/root/qa/.rtb-env-copies.tsv
# CTO REVISE ts 1793624531.386209: only VERIFIED CACHE directories pass as a whole (folded or not). Run-output directories
# (test-results, playwright-report, coverage, logs, __screenshots__, tests/e2e/.auth) are NEVER passed as a directory:
# a folded one is expanded and EACH file must carry its documented generated-output identity (extension per dir).
# Generic out/ build/ html/ reports/ traces/ e2e-results/ screenshots/ have no proven generator here and always refuse.
# A file whose name looks like an owner secret/env/local/key file refuses everywhere outside the cache dirs.
IGN_CACHE_DIR='^(([^/]+/)*(node_modules|__pycache__|\.pytest_cache|\.vitest|[^/]+\.egg-info)|\.next|\.open-next|\.wrangler|\.turbo|playwright/\.cache)/'
# Run outputs, each tied to its writer (CTO-approved per-file identity; PM 2026-11-02 pool-drain fix):
#   Playwright outputDir/reporters: test-results/**/{trace.zip,video.webm,*.png,*.jpg,*.docx,*.json,*.md,*.txt,*.xml,*.log},
#     test-results/.last-run.json; playwright-report/**; __screenshots__/**/*.png; tests/e2e/.auth/*.json
#   tests/e2e/reporters/critical-phase-marker.ts + critical-ndjson-reporter.ts + helpers/teardown-diagnostics.ts:
#     test-results/*.ndjson   tests/e2e/helpers/fixture-miss-evidence.ts initializeFallbackInventory (mkdtemp):
#     test-results/**/fallback-8715-XXXXXX/*.jsonl   convex/__tests__/strict-fixture-miss-observability.test.ts
#     (mkdtemp test-results/{12133,8715}-wire-XXXXXX): wire.json + fallback dirs inside   login helper: test-results/*.log
#   vitest coverage: coverage/**   dev server (app/actions/browser-log.ts) + QA lanes: logs/*.log
IGN_RUN_FILE='^(([^/]+/)*test-results/([^/]+/)*[^/]+\.(png|jpe?g|webm|zip|json|md|txt|xml|log|ndjson|jsonl|docx)|([^/]+/)*test-results/\.last-run\.json|([^/]+/)*playwright-report/([^/]+/)*[^/]+\.(html|js|css|png|jpe?g|svg|webm|zip|json|txt|md)|coverage/([^/]+/)*([^/]+\.(json|html|css|js|png|svg|xml)|lcov\.info)|logs/[^/]+\.(log|ndjson)|([^/]+/)*__screenshots__/([^/]+/)*[^/]+\.png|tests/e2e/\.auth/[^/]+\.json)$'
# tests/e2e/global-setup.ts writes this exact 16-byte placeholder when absent (gitignored tests/e2e/fixtures/*.mp3).
IGN_TEST_AUDIO=ec364e82d3595c8dea5db114227ac2aac14172fc3f3312846d7f63afe4613036
IGN_FILE_RE='^(([^/]+/)*[^/]+\.(tsbuildinfo|pyc|pyo)|([^/]+/)*vitest-[^/]+\.log|next-env\.d\.ts|worker-configuration\.d\.ts|app/api/chat/support/docs-context\.generated\.ts|convex/lib/docs-context\.generated\.ts|public/processing-videos\.json|\.vitest-result\.json)$'
IGN_OWNERISH='(^|/)(\.env[^/]*|[^/]*\.local|[^/]*\.local\.[^/]+|[^/]*\.pem|[^/]*\.key|id_[^/]*)$'
ign_allowed() {  # $1 path (file, or folded dir ending /) relative to $W
  printf '%s\n' "$1" | grep -qE "$IGN_CACHE_DIR" && return 0
  case "$1" in */) [ "$1" = .husky/_/ ] || [ "$1" = .tsc-cache/ ] || return 1;; esac   # every other folded dir is expanded
  if ! printf '%s\n' "$1" | grep -qE "$IGN_OWNERISH"; then
    printf '%s\n' "$1" | grep -qE "$IGN_FILE_RE|$IGN_RUN_FILE" && return 0
  fi
  case "$1" in
    tests/e2e/fixtures/test-audio.mp3) [ -f "$W/$1" ] && [ ! -L "$W/$1" ] && [ "$(sha256sum <"$W/$1" | cut -c1-64)" = "$IGN_TEST_AUDIO" ] && return 0;;
    .env.local) env_copy_recorded "$1" && return 0; env_copy_qa_path "$1" && return 0;;
    .husky/_/|.husky/_/*) [ -z "$HUSKY_OK" ] && { husky_generated && HUSKY_OK=1 || HUSKY_OK=0; }; [ "$HUSKY_OK" = 1 ] && return 0;;
    .tsc-cache/|.tsc-cache/*) [ -d "$W/.tsc-cache" ] && [ ! -L "$W/.tsc-cache" ] \
                    && [ -z "$(find "$W/.tsc-cache" -mindepth 1 ! \( -type f -name '*.tsbuildinfo' \) -print -quit 2>/dev/null)" ] && return 0;;
  esac
  custody_copied "$1" && return 0
  return 1
}
# CTO ruling C0ALZJHGE49 thread 1793638735.169419, ts 1793667220.698339: a custody output that rtb-custody-copy.sh backed
# up to the Mac (verified size + sha256) passes while its bytes still equal the recorded copy. Hash-bound, per file.
CUSTREC=/root/qa/.rtb-custody-copied.tsv
custody_copied() {  # $1 path relative to $W (files only)
  local f="$W/$1" h wd hh hp hd
  case "$1" in */) return 1;; esac
  [ -f "$f" ] && [ ! -L "$f" ] && [ -f "$CUSTREC" ] && [ ! -L "$CUSTREC" ] || return 1
  h=$(sha256sum <"$f" | cut -c1-64) && wd=$(readlink -f -- "$W") || return 1
  while IFS="$(printf '\t')" read -r hh hp; do
    [ "$hh" = "$h" ] || continue
    hd=$(readlink -f -- "$(dirname -- "$hp")" 2>/dev/null) || continue
    [ "$hd/$(basename -- "$hp")" = "$wd/$1" ] && { echo "POOL_CUSTODY_COPIED path=$1 sha256=$h" >&2; return 0; }
  done <"$CUSTREC"
  return 1
}
env_copy_recorded() {  # $1 = path relative to $W; 0 iff a row "<sha256>\t<canonical path>\t<lease gen>" matches the file's
  # bytes, its canonical path and THIS lease generation ($LG). Rows without the lease column never match (CTO ts 1793627705.456019).
  local f="$W/$1" h wd hh hp hl hd
  [ -f "$f" ] && [ ! -L "$f" ] && [ -r "$ENVREC" ] || return 1
  h=$(sha256sum <"$f" | cut -c1-64) && wd=$(readlink -f -- "$W") || return 1
  [[ "${LG:-0}" =~ ^[1-9][0-9]*$ ]] || return 1
  while IFS="$(printf '\t')" read -r hh hp hl; do
    [[ "$hh" =~ ^[0-9a-f]{64}$ ]] && [ "$hl" = "$LG" ] || continue
    hd=$(readlink -f -- "$(dirname -- "$hp")" 2>/dev/null) || continue
    [ "$hh" = "$h" ] && [ "$hd/$(basename -- "$hp")" = "$wd/$1" ] && return 0
  done <"$ENVREC"
  return 1
}
# PM 2026-11-03 (Rajiv D0AMF0XE6TS thread 1793643430.885279, ts 1793666757.994569: "It is pm's job to manage it and keep
# it operational"): the QA env COPY is never owner work - the authoritative .env.local stays on the slot. /root/qa (and so
# $ENVREC) is wiped by every verified reset, so ANY row naming this exact canonical path was written by a QA lane during
# THIS box lease. Accept it even when the row predates the 3-column (lease) format or the bytes were rewritten later by
# QA tooling (Modal overlay / Convex CLI). Without this, all 8 browser-pool boxes sat custody-quarantined with no exit
# (2026-11-02/03: 2-column rows from pre-REVISE lanes + post-record rewrites). Prints name + sha256 only, never values.
env_copy_qa_path() {  # $1 = path relative to $W
  local f="$W/$1" wd hh hp hd h
  [ -f "$f" ] && [ ! -L "$f" ] || return 1
  wd=$(readlink -f -- "$W") || return 1
  # Legacy lanes (before the ENVREC writer, 2026-11-02 ~07:00-08:00 UTC) left no row. /root/qa is wiped by every verified
  # reset, so /root/qa/run-id plus a /work/heydonna-app-300N alias of $W prove a QA lane (which always installs the env
  # copy) ran during THIS lease.
  if [ ! -e "$ENVREC" ] && [ -f /root/qa/run-id ] && [ ! -L /root/qa/run-id ]; then
    for hp in /work/heydonna-app-300[0-9]; do
      [ -L "$hp" ] && [ "$(readlink -f -- "$hp")" = "$wd" ] || continue
      h=$(sha256sum <"$f" | cut -c1-64)
      echo "POOL_ENV_COPY_DISPOSABLE path=$1 sha256=$h (legacy QA lane copy: run-id + $hp alias; deleted by reset)" >&2
      return 0
    done
    return 1
  fi
  [ -f "$ENVREC" ] && [ ! -L "$ENVREC" ] || return 1
  while IFS="$(printf '\t')" read -r hh hp _; do
    [[ "$hh" =~ ^[0-9a-f]{64}$ ]] && [ -n "$hp" ] || continue
    hd=$(readlink -f -- "$(dirname -- "$hp")" 2>/dev/null) || continue
    if [ "$hd/$(basename -- "$hp")" = "$wd/$1" ]; then
      h=$(sha256sum <"$f" | cut -c1-64)
      echo "POOL_ENV_COPY_DISPOSABLE path=$1 sha256=$h (QA lane copy recorded for this lease; deleted by reset)" >&2
      return 0
    fi
  done <"$ENVREC"
  return 1
}
HUSKY_STUB=34fe496008be71d8fdd446b2cce81e4bb0406109c130eafc583fbd9fe33244e2 HUSKY_GI=684888c0ebb17f374298b65ee2807526c066094c701bcc7ebbe1c1095f494fc1 HUSKY_SH=21122903fca7209a13c991e5be68780636e28f1b8f0ae7ea07ed0065dfe37268 HUSKY_H=70200b200ca709b0622784f93839a5b2872333a917a09afddefd7dc2d8cdc680
husky_generated() {  # 0 iff $W/.husky/_ holds ONLY regular files that equal husky's generator output
  local d="$W/.husky/_" e n h
  [ -d "$d" ] && [ ! -L "$d" ] || return 1
  for e in "$d"/* "$d"/.[!.]* "$d"/..?*; do
    [ -e "$e" ] || [ -L "$e" ] || continue
    [ -f "$e" ] && [ ! -L "$e" ] || return 1
    n=${e##*/}; h=$(sha256sum <"$e" | cut -c1-64) || return 1
    case "$n" in
      h) [ "$h" = "$HUSKY_H" ] || cmp -s -- "$e" "$W/node_modules/husky/husky" || return 1;;
      .gitignore) [ "$h" = "$HUSKY_GI" ] || return 1;;
      husky.sh) [ "$h" = "$HUSKY_SH" ] || return 1;;
      pre-commit|pre-merge-commit|prepare-commit-msg|commit-msg|post-commit|applypatch-msg|pre-applypatch|post-applypatch|\
      pre-rebase|post-rewrite|post-checkout|post-merge|pre-push|pre-auto-gc) [ "$h" = "$HUSKY_STUB" ] || return 1;;
      *) return 1;;
    esac
  done
  return 0
}
IGN_BAD=""
ignored_unexported() {  # rc 0 = every ignored untracked path is allowlisted; 1 = refuse (IGN_BAD = names); 9 = UNKNOWN
  local list p sub q HUSKY_OK=""
  IGN_BAD=""
  [ -d "$W/.git" ] || return 0
  list=$(git -C "$W" ls-files -z --others --ignored --exclude-standard --directory 2>/dev/null | tr '\0' '\n'; exit "${PIPESTATUS[0]}") || return 9
  while IFS= read -r p; do
    [ -n "$p" ] || continue
    ign_allowed "$p" && continue
    case "$p" in
      */) # folded directory: decide per file inside it (ignored files only; non-ignored untracked are snapshot by add -A)
          sub=$(git -C "$W" ls-files -z --others --ignored --exclude-standard -- "$p" 2>/dev/null | tr '\0' '\n'; exit "${PIPESTATUS[0]}") || return 9
          [ -n "$sub" ] || { [ -z "$(find "$W/$p" -mindepth 1 ! -type d -print -quit 2>/dev/null)" ] && continue; IGN_BAD="$IGN_BAD $p"; continue; }
          while IFS= read -r q; do [ -n "$q" ] || continue; ign_allowed "$q" || IGN_BAD="$IGN_BAD $q"; done <<<"$sub";;
      *) IGN_BAD="$IGN_BAD $p";;
    esac
  done <<<"$list"
  [ -z "$IGN_BAD" ]
}
ign_names() { printf '%s' "$IGN_BAD" | tr ' ' '\n' | grep -c . | tr -d '\n'; printf ' paths (names only, contents never read):'; printf '%s' "$IGN_BAD" | tr ' ' '\n' | grep . | head -10 | tr '\n' ' '; }

if [ "$MODE" = probe ]; then
  # IDLE only when the fence CAS succeeded (above), discovery fully succeeded, no lease process and nothing unaccounted.
  if [ "$NUNACC" != 0 ]; then echo "POOL_PROBE_BUSY gen=$LG unaccounted=$NUNACC"; head -5 "$R/disc.out"
  elif [ -n "${LEASE_PIDS// /}" ]; then echo "POOL_PROBE_BUSY gen=$LG lease_procs=$(echo $LEASE_PIDS | wc -w)"
  else echo "POOL_PROBE_IDLE gen=$LG"; fi
  exit 0
fi
if [ "$MODE" = rebuild ]; then
  # The fence is already R<RG> (CAS above): rtb-exec refuses every new fenced start and rtb-activate needs F*. Nothing
  # below kills, freezes or cleans anything; a refusal leaves the box fenced R<RG> (non-runnable, reconcilable by a later
  # pool-reset as R<prior>) with SSH restored for inspection.
  RB_MARK=__RTB_REBUILD_CONTROL_7c1e__
  rb_refuse() {  # $1 rc $2 reason
    if [ "$REBUILD_COMMITTED" = 1 ]; then
      # Delete may have been issued (accepted delete + lost ACK is possible): stay SEALED, no SSH restore, no admission.
      echo "POOL_REBUILD_SEALED_QUARANTINE $2 (delete may have been issued; SSH stays sealed, fence R$RG; needs authoritative deletion/non-deletion disposition)"
      exit 5
    fi
    [ "$SEAL_ATTEMPTED" = 1 ] && unseal_launchers
    echo "POOL_REBUILD_REFUSED $2 (nothing killed; fence stays R$RG non-runnable)"; head -20 "$R/disc.out" 2>/dev/null; exit "$1"
  }
  rb_bundles() {  # $1 phase. Retained custody bundles survive reset cleanup but not provider deletion: ANY entry, or an
    # unreadable/odd store (state UNKNOWN), refuses (CTO REVISE ts 1793620208.035889: retire/rebuild custody boundary).
    local ls_out
    [ -e "$PRES" ] || [ -L "$PRES" ] || return 0
    { [ -d "$PRES" ] && [ ! -L "$PRES" ]; } || rb_refuse 1 "REBUILD_CUSTODY_UNKNOWN phase=$1 $PRES is not a plain directory"
    ls_out=$(ls -A -- "$PRES") || rb_refuse 1 "REBUILD_CUSTODY_UNKNOWN phase=$1 $PRES unreadable"
    [ -z "$ls_out" ] || rb_refuse 2 "REBUILD_CUSTODY_BUNDLES phase=$1 export and verify $PRES first ($(printf '%s\n' "$ls_out" | grep -c .) entries)"
  }
  rb_check() {  # $1 phase; uses the discovery just run
    # Both pools are disposable; process and session checks still protect active work.
    [ "$NUNACC" = 0 ] || rb_refuse 2 "REBUILD_UNACCOUNTED phase=$1 items=$NUNACC"
    if [ "$RECONCILE_EXPIRED" = 1 ]; then
      [ -z "${LEASE_PIDS// /}" ] || echo "POOL_REBUILD_LEASE_SCOPE_OVERRIDE phase=$1 lease_procs=$(echo $LEASE_PIDS | wc -w) fence=R$RG (expired reconcile; wiped by in-place rebuild)"
    else
      [ -z "${LEASE_PIDS// /}" ] || rb_refuse 2 "REBUILD_BUSY phase=$1 lease_procs=$(echo $LEASE_PIDS | wc -w)"
    fi
    foreign_sessions >"$R/sess.out" || rb_refuse 1 "REBUILD_DISCOVERY_UNKNOWN phase=$1 sessions"
    if [ -s "$R/sess.out" ]; then cat "$R/sess.out" >>"$R/disc.out"; rb_refuse 2 "REBUILD_UNACCOUNTED phase=$1 foreign_ssh_sessions=$(grep -c . "$R/sess.out")"; fi
    ssh_launchers >"$R/sess.out" || rb_refuse 1 "REBUILD_DISCOVERY_UNKNOWN phase=$1 ssh_launchers"
    if [ -s "$R/sess.out" ]; then cat "$R/sess.out" >>"$R/disc.out"; rb_refuse 2 "REBUILD_UNACCOUNTED phase=$1 ssh_launchers=$(grep -c . "$R/sess.out")"; fi
  }
  rb_scan() {  # $1 phase: full fail-closed discovery + every rebuild check
    discover; DRC=$?
    if [ $DRC != 0 ] || grep -q '^discovery_error' "$R/disc.out"; then rb_refuse 1 "REBUILD_DISCOVERY_UNKNOWN phase=$1 rc=$DRC"; fi
    NUNACC=$(grep -c . "$R/disc.out")
    rb_check "$1"
  }
  # Reset custody bundles survive workspace cleanup, but not provider deletion: rb_check refuses on any (pre_seal,
  # post_seal and FINAL, right before the provider delete).
  rb_check pre_seal
  seal_launchers || rb_refuse 1 "REBUILD_SEAL_FAILED (SSH listener state unverified)"
  # Late launchers: anything started between the first discovery and the seal is caught here.
  rb_scan post_seal
  # From here until DONE (or the box is gone) hold reset.lock (fd 7, held since start) AND fence.lock: rtb-exec,
  # rtb-activate and every reset block on them, so nothing fenced can start through destruction.
  exec 9>>"$R/fence.lock" && flock -x 9 || rb_refuse 1 "REBUILD_FENCE_LOCK_FAILED"
  [ "$(cat "$R/gen" 2>/dev/null)" = "R$RG" ] || rb_refuse 4 "REBUILD_FENCE_MOVED seen=$(cat "$R/gen" 2>/dev/null)"
  echo "POOL_REBUILD_QUIESCENT lease_processes=0 unaccounted=0 foreign_sessions=0 ssh_launchers=0 sealed=1"
  echo "POOL_REBUILD_FENCED fence=R$RG (persistent; reset+fence locks held; outside launchers sealed until destruction)"
  # bash reads a piped script lazily: the rest of this script text is still on stdin. Drain it to the marker; the
  # controller's lines follow on the SAME connection (no new SSH is possible once sealed).
  while :; do IFS= read -r ctl || rb_refuse 1 "REBUILD_CONTROLLER_LOST before control marker"; [ "$ctl" = "$RB_MARK" ] && break; done
  while IFS= read -r -t "${RB_CTL_TIMEOUT_S:-1800}" ctl; do
    case "$ctl" in
      FINAL)  # right before the provider delete: every check again, under the held locks
        rb_scan final
        [ "$(cat "$R/gen" 2>/dev/null)" = "R$RG" ] || rb_refuse 4 "REBUILD_FENCE_MOVED phase=final"
        echo "POOL_REBUILD_FINAL_OK fence=R$RG"; FINAL_SEEN=1;;
      COMMIT)  # only after FINAL_OK; persisted before the ack so even a crash after the ack never unseals on restart
        [ "${FINAL_SEEN:-0}" = 1 ] || rb_refuse 1 "REBUILD_COMMIT_BEFORE_FINAL"
        printf 'R%s\n' "$RG" >"$R/rebuild.committed" || rb_refuse 1 "REBUILD_COMMIT_PERSIST_FAILED"
        REBUILD_COMMITTED=1
        echo "POOL_REBUILD_COMMITTED fence=R$RG (sealed until destruction or authoritative non-deletion)";;
      DONE) echo "POOL_REBUILD_DONE holding locks until destruction"; while IFS= read -r ctl; do :; done; exit 0;;
      ABORT) rb_refuse 2 "REBUILD_ABORTED by controller";;
      *) rb_refuse 1 "REBUILD_BAD_CONTROL";;
    esac
  done
  rb_refuse 1 "REBUILD_CONTROLLER_LOST (EOF/timeout before DONE)"
fi
# Unaccounted work -> quarantine. Discovery ran before any kill, so this is literally true here.
[ "$NUNACC" = 0 ] || { echo "POOL_RESET_QUARANTINE (pre-kill: nothing was killed)"; head -20 "$R/disc.out"; exit 2; }
# legacy (pre-fence lease): its work would have shown as unfenced_process above, so none remains.
# A dead local launcher is NOT enough: detached remote sessions may still own the
# work. Reconcile launchers again at the fenced acceptance point; unknown is busy.
if [ "$ORPHAN" = 1 ]; then
  foreign_sessions >"$R/owner-sessions.out" && ssh_launchers >>"$R/owner-sessions.out" \
    || { echo "POOL_RESET_FAIL owner_liveness_unknown (nothing killed)"; exit 1; }
  [ ! -s "$R/owner-sessions.out" ] \
    || { echo "POOL_RESET_FAIL owner_session_live (nothing killed)"; exit 1; }
  echo "POOL_OWNER_ABSENT gen=$LG (no foreign SSH sessions or launchers)"
fi

# ---- checked kill-then-thaw of FROZEN lease scopes (CTO REVISE 5, ts 1793281393.872239) ----
# ONE implementation for BOTH the preemption path (3) and the frozen retry/release path (4). A frozen scope is thawed
# ONLY after its kernel SIGKILL (cgroup.kill) was written successfully, so a writer can never resume after its preserved
# snapshot. Any failure: stop (exit 1) with this scope and every unsignalled scope still FROZEN, nothing cleaned, no free.
# Fault-injection seam (proof only): active iff root created $R/test-fail-sigkill on this box (a seam box is never freed).
kill_frozen_checked() {  # $1 context  $2.. scopes
  local ctx="$1" u sig=""; shift
  for u in "$@"; do
    if [ -f "$R/test-fail-sigkill" ] || ! echo 1 >"$CG/rtb.slice/$u/cgroup.kill" 2>/dev/null; then
      echo "POOL_RESET_FAIL sigkill_failed ctx=$ctx scope=$u signalled=[${sig# }] (this scope and all unsignalled scopes left FROZEN; nothing cleaned; not freed${PRESERVE_REF:+; snapshot at $PRESERVE_REF})"
      exit 1
    fi
    sig="$sig $u"
    echo 0 >"$CG/rtb.slice/$u/cgroup.freeze" 2>/dev/null \
      || { echo "POOL_RESET_FAIL thaw_failed ctx=$ctx scope=$u signalled=[${sig# }] (SIGKILL queued; nothing cleaned; not freed)"; exit 1; }
  done
}

# (2c ignored-untracked custody guard: defined above, before the probe/rebuild modes that use it)
# ---- 3. preserve unpushed owner work (preemption) BEFORE any kill ----
if [ "$MODE" = preempt ]; then
  # CTO REVISE 3 (ts 1793270592.049509):
  #  - QUIESCE first: freeze exactly this lease's scopes (cgroup v2 cgroup.freeze=1, verified "frozen 1") so no writer can
  #    change the tree during or after the snapshot; cleanup only follows a verified snapshot of the frozen state.
  #  - Preserve the INDEX and the WORKTREE separately: commit 1 = the real index (staged content, exactly as staged),
  #    commit 2 = worktree incl. untracked on top of commit 1. Parents: HEAD + every local branch tip.
  #  - Any failure: thaw nothing, kill nothing, clean nothing. The box stays fenced R<RG> with the lease frozen, and the
  #    caller quarantines it, so the owner's processes and files stay intact for an admin to inspect.
  pfail() { echo "POOL_RESET_FAIL preserve_failed step=$1 (nothing killed, nothing cleaned; lease scopes left FROZEN, box fenced R$RG)"; exit 1; }
  [ -d "$W/.git" ] || pfail no_repo
  for u in $LEASE_SCOPES; do
    f="$CG/rtb.slice/$u/cgroup.freeze"
    [ -w "$f" ] || pfail "freeze_unavailable $u"
    echo 1 >"$f" || pfail "freeze $u"
  done
  for u in $LEASE_SCOPES; do
    for i in $(seq 1 50); do grep -qx 'frozen 1' "$CG/rtb.slice/$u/cgroup.events" 2>/dev/null && break; sleep 0.1; done
    grep -qx 'frozen 1' "$CG/rtb.slice/$u/cgroup.events" || pfail "freeze_not_confirmed $u"
  done
  echo "POOL_LEASE_FROZEN scopes=$(echo $LEASE_SCOPES | wc -w)"
  # A writer outside the lease scopes was already caught by discovery (unaccounted -> quarantine, before this point).
  cd "$W" || pfail cd
  # Ignored files on disposable pool boxes do not gate reset.
  idx=$(git rev-parse --git-path index) || pfail index_path
  staged_tree=$(git write-tree) && [ -n "$staged_tree" ] || pfail write_staged_tree   # the real index, untouched
  tmpi=$(mktemp /dev/shm/rtb-idx.XXXXXX) || pfail mktemp
  cp "$idx" "$tmpi" || pfail copy_index                                                  # start from the INDEX, not HEAD
  GIT_INDEX_FILE=$tmpi git add -A . || pfail add_worktree
  # Exclude QA-harness overlays (PM 2026-10-29): remote-qa-modal.py records "<sha256>\t<path>" for every file it patches.
  # In the SNAPSHOT index only (the box tree is never touched), a recorded file is reset to HEAD iff its current content
  # still byte-matches the harness hash; any later real edit no longer matches and is preserved. Malformed rows, paths
  # outside the repo or unreadable files fail the preserve (nothing killed, nothing cleaned).
  HM=/root/qa/.harness-patched.tsv; hx=0
  if [ -f "$HM" ]; then
    while IFS="$(printf '\t')" read -r hh hp; do
      [ -n "$hh$hp" ] || continue
      # remote-browser-box.sh runs QA in /work/heydonna-app-300N -> heydonna-app (symlink), so the harness records
      # paths through that alias. Canonicalise the DIRECTORY (not a final-component symlink) before the in-repo check
      # (2026-10-29: 4 pool boxes quarantined as harness_manifest_malformed on aliased but valid rows).
      [[ "$hh" =~ ^[0-9a-f]{64}$ ]] || pfail "harness_manifest_malformed"
      hd=$(readlink -f -- "$(dirname -- "$hp")" 2>/dev/null) && [ -n "$hd" ] && hp="$hd/$(basename -- "$hp")"
      [[ "$hp" == "$W"/* ]] || pfail "harness_manifest_malformed"
      rel=${hp#"$W"/}
      [ -e "$hp" ] || continue
      cur=$(sha256sum "$hp" | cut -c1-64) || pfail "harness_hash $rel"
      [ "$cur" = "$hh" ] || { echo "POOL_HARNESS_KEPT $rel (edited after overlay: preserved)"; continue; }
      if git cat-file -e "HEAD:$rel" 2>/dev/null; then
        GIT_INDEX_FILE=$tmpi git reset -q HEAD -- "$rel" || pfail "harness_reset $rel"
      else
        GIT_INDEX_FILE=$tmpi git rm -q --cached --ignore-unmatch -- "$rel" || pfail "harness_rm $rel"
      fi
      hx=$((hx+1))
    done <"$HM"
    echo "POOL_HARNESS_EXCLUDED files=$hx"
  fi
  work_tree=$(GIT_INDEX_FILE=$tmpi git write-tree) && [ -n "$work_tree" ] || pfail write_worktree_tree
  rm -f "$tmpi"
  # Nothing-to-preserve short cut (2026-10-29 pool-02): index == worktree == HEAD tree and every local branch tip is
  # already on origin -> there is no unpushed owner work, so no snapshot ref is pushed. (Pushing one anyway made the
  # repo's pre-push secret-scan block on fixtures already on the PR branch, quarantining a box with nothing to save.)
  nothing=1
  [ "$staged_tree" = "$work_tree" ] && [ "$work_tree" = "$(git rev-parse 'HEAD^{tree}')" ] || nothing=0
  # Local recorded reset base, not network availability, establishes the empty-work case.
  # Any branch/HEAD not contained in that base (or a stash) requires preservation.
  base=$(git rev-parse --verify refs/remotes/origin/main 2>/dev/null) || base=""
  [ -n "$base" ] || nothing=0
  if [ $nothing = 1 ]; then
    # Every local ref (branches, stash, notes, tags, refs/rtb*, any other namespace) except origin's remote-tracking refs
    # is at risk (CTO REVISE 2026-11-02, revise3 ts 1793608835.670679): a namespace name is not proof of recoverability.
    # A commit ref is covered ONLY if its commit is contained in the recorded base or in the baked image ref
    # (refs/rtb/baked). Anything else (incl. a non-commit target) forces the bundle path. The bundle itself carries --all.
    # CTO REVISE revise4 (ts 1793609463.515459): no existing-bundle exemption (a bundle that verifies HERE can lean on
    # prerequisites only this repo has, and an older bundle holding a commit does not hold a new owner ref). An ANNOTATED
    # tag object is not covered by its peeled commit. CTO REVISE revise5 (ts 1793610072.239779): local refs/rtb are mutable
    # and are not evidence, so it skips ONLY if origin holds that exact tag object SHA under the exact same ref name.
    # Otherwise (origin absent, failing or mismatched) it is bundled.
    img=$(git rev-parse -q --verify 'refs/rtb/baked^{commit}') || img=""
    remote_refs=""; remote_read=0
    covered() {
      git merge-base --is-ancestor "$1" "$base" 2>/dev/null && return 0
      [ -n "$img" ] && git merge-base --is-ancestor "$1" "$img" 2>/dev/null && return 0
      return 1
    }
    tag_covered() {   # $1 = ref name, $2 = tag object SHA
      if [ $remote_read = 0 ]; then   # read origin once, bounded; any failure = not covered (bundle)
        remote_read=1
        to=""; command -v timeout >/dev/null 2>&1 && to="timeout 30"
        remote_refs=$(GIT_TERMINAL_PROMPT=0 $to git ls-remote origin </dev/null 2>/dev/null) || remote_refs=""
      fi
      printf '%s\n' "$remote_refs" | awk -v o="$2" -v n="$1" -F'\t' '$1 == o && $2 == n {f=1} END {exit !f}'
    }
    refs=$(git for-each-ref --format='%(refname)' | awk '$1 !~ /^refs\/remotes\// {print $1}') || pfail refs
    for r in HEAD $refs; do
      if [ "$(git cat-file -t "$r" 2>/dev/null)" = tag ]; then
        tag_covered "$r" "$(git rev-parse -q --verify "$r")" || { nothing=0; break; }
        continue
      fi
      c=$(git rev-parse -q --verify "$r^{commit}") && covered "$c" || { nothing=0; break; }
    done
    status=$(git status --porcelain=v1 --untracked-files=all) || pfail status
    [ -z "$status" ] || nothing=0
    [ -z "$(git for-each-ref refs/stash)" ] || nothing=0
  fi
fi
if [ "$MODE" = preempt ] && [ "${nothing:-0}" = 1 ]; then
  echo "POOL_PRESERVE_SKIPPED nothing_unpushed head=$(git -C "$W" rev-parse HEAD) base=$base (clean tree; all local commits contained in recorded base)"
  cd / || pfail cd_back
  kill_frozen_checked preempt $LEASE_SCOPES
elif [ "$MODE" = preempt ]; then
  cd "$W" || pfail cd
  parents="-p $(git rev-parse HEAD)" || pfail head
  for c in $(git for-each-ref --format='%(objectname)' refs/heads); do parents="$parents -p $c"; done
  gc() { git -c user.name='rtb preempt' -c user.email='remote-test-box@heydonna.law' commit-tree "$@"; }
  c_idx=$(gc "$staged_tree" $parents -m "rtb preemption 1/2: INDEX (staged content) of $PRESERVE_REF") && [ -n "$c_idx" ] || pfail commit_index
  c_wt=$(gc "$work_tree" -p "$c_idx" -m "rtb preemption 2/2: WORKTREE incl. untracked of $PRESERVE_REF (parent = index commit)") \
    && [ -n "$c_wt" ] || pfail commit_worktree
  # A local, self-contained bundle is the custody fallback; never require a deploy key
  # to save work. This directory is outside every reset cleanup path. Rebuild refuses
  # it until an operator has exported/verified custody. Include all refs (stashes too).
  # CTO REVISE 2026-11-02: the verified all-ref bundle is ALWAYS produced (push or no push) BEFORE any kill/stash clear,
  # because the push carries only HEAD + refs/heads; stash and every other local ref exist only in the bundle.
  store=/var/lib/rtb-preserved
  mkdir -p "$store" && chmod 700 "$store" || pfail bundle_dir
  ref="refs/$PRESERVE_REF-R$RG"
  git update-ref "$ref" "$c_wt" || pfail bundle_ref
  bundle="$store/${PRESERVE_REF##*/}-R$RG.bundle"
  [ ! -e "$bundle" ] || pfail bundle_exists
  git bundle create "$bundle.tmp" "$ref" --all && git bundle verify "$bundle.tmp" \
    && chmod 600 "$bundle.tmp" && mv "$bundle.tmp" "$bundle" || pfail bundle_verify
  echo "POOL_PRESERVED bundle=$bundle sha256=$(sha256sum "$bundle" | cut -c1-64) worktree=$c_wt index=$c_idx"
  if [ -n "$(git config --global core.sshCommand)" ]; then
    if git push -q origin "$c_wt:refs/heads/$PRESERVE_REF" \
       && [ "$(git ls-remote origin "refs/heads/$PRESERVE_REF" | cut -f1)" = "$c_wt" ]; then
      echo "POOL_PRESERVED ref=$PRESERVE_REF worktree=$c_wt index=$c_idx"
    fi
  fi
  cd / || pfail cd_back
  # Kill the frozen scopes (CTO REVISE 4, ts 1793272030.816229). A frozen task cannot run, so a scope is thawed ONLY after
  # its SIGKILL was submitted successfully (SIGKILL is delivered on thaw, so the writer never resumes). If any kill
  # fails: stop here; no further thaw, no cleanup, no free, no success receipt. Scopes not yet signalled stay frozen.
  # cgroup.kill, not `systemctl kill` (exits nonzero on "auxiliary processes" after killing the main process; 2026-10-29
  # pool-05 left a scope FROZEN). All lease scopes are frozen here, so all go through the checked kill-then-thaw.
  kill_frozen_checked preempt $LEASE_SCOPES
fi

# An idle observation is not permission to kill a process launched after the probe.
# The fence is already R<RG>, so no new generation-bound work can start now.
if [ "$MODE" = idle ] && [ -n "${LEASE_PIDS// /}" ]; then
  echo "POOL_RESET_IDLE_BUSY gen=$LG (work appeared after idle proof; nothing killed)"
  exit 2
fi
# Disposable pool contents do not prevent owner release.
# ---- 4. stop this lease's accounted work only ----
killed=0
if [ "$LG" -gt 0 ] && [ -n "${LEASE_SCOPES// /}" ]; then
  # Scopes left FROZEN by an earlier failed preemption (retry/release path) go through the SAME checked kill-then-thaw
  # FIRST; a failure stops here with them still frozen. Only unfrozen scopes get the TERM grace.
  frozen=""
  for u in $LEASE_SCOPES; do grep -qx 'frozen 1' "$CG/rtb.slice/$u/cgroup.events" 2>/dev/null && frozen="$frozen $u"; done
  [ -z "${frozen// /}" ] || { killed=1; kill_frozen_checked retry $frozen; }
  for u in $LEASE_SCOPES; do systemctl kill --signal=TERM "$u" 2>/dev/null; killed=1; done
  for i in 1 2 3 4 5; do discover; [ -z "${LEASE_PIDS// /}" ] && break; sleep 1; done
  for u in $LEASE_SCOPES; do systemctl kill --signal=KILL "$u" 2>/dev/null; systemctl stop "$u" 2>/dev/null; done
  sleep 1
  discover || { echo "POOL_RESET_FAIL post_kill_discovery_failed (lease scopes WERE signalled)"; exit 1; }
  [ -z "${LEASE_PIDS// /}" ] || { echo "POOL_RESET_FAIL lease_scope_survived (lease scopes WERE signalled)"; exit 1; }
fi

# ---- 4b. QA tool baseline (qaspeed D, Rajiv DM D0AMF0XE6TS ts 1793291081.433449) ----
# Pinned QA tools live in ONE tree, /opt/rtb-qa-tools, outside every path the QA lane writes (npm -g prefix, ~/.agent-browser).
# The Mac passes QA_TOOLS_PIN ("agent-browser@X proofshot@Y") and QA_TOOLS_EXPECT (this box's recorded tree sha256).
# Kept only when the stamp == pin AND the content hash == the Mac-side record (a lease that touched it cannot vouch for it);
# anything else is wiped and reinstalled here, after lease work is stopped and before the cleanup below (which wipes npm
# cache, /tmp and every per-lease link into this tree). Fail-open: an install failure leaves no tree and never fails the
# reset; the QA lane then does its normal per-run install. npm + Chrome download only, never apt (unit-manifest baseline).
QT=/opt/rtb-qa-tools
qa_tools_sha() {
  python3 -I - "$QT" <<'PY'
import hashlib, os, stat, sys
root = sys.argv[1]; h = hashlib.sha256()
for d, dirs, files in os.walk(root):
    dirs.sort()
    for n in sorted(dirs + files):
        p = os.path.join(d, n); st = os.lstat(p); rel = os.path.relpath(p, root)
        if stat.S_ISLNK(st.st_mode): h.update(b"L %s %s\n" % (rel.encode(), os.readlink(p).encode()))
        elif stat.S_ISDIR(st.st_mode): h.update(b"D %s %o\n" % (rel.encode(), st.st_mode & 0o7777))
        elif stat.S_ISREG(st.st_mode):
            f = hashlib.sha256()
            with open(p, "rb") as fh:
                for c in iter(lambda: fh.read(1 << 20), b""): f.update(c)
            h.update(b"F %s %o %s\n" % (rel.encode(), st.st_mode & 0o7777, f.hexdigest().encode()))
        else: h.update(b"S %s\n" % rel.encode())
print(h.hexdigest())
PY
}
qa_tools_install() {  # runs under timeout in a child bash; QT/QA_TOOLS_PIN exported
  set -e
  local p ab=""
  export PATH="/opt/rtb-node-20/bin:$PATH"
  mkdir -p "$QT/npm" "$QT/home"
  for p in $QA_TOOLS_PIN; do
    case "$p" in
      agent-browser@[0-9]*) ab=1; npm install -g --prefix "$QT/npm" --no-audit --no-fund "$p";;
      proofshot@[0-9]*) npm install -g --prefix "$QT/npm" --no-audit --no-fund --ignore-scripts "$p";;
      *) echo "unknown QA tool pin $p"; return 1;;
    esac
  done
  [ -z "$ab" ] || HOME="$QT/home" "$QT/npm/bin/agent-browser" --session rtb-qa-tools install
  ls -d "$QT"/home/.agent-browser/browsers/chrome-* >/dev/null
  printf '%s' "$QA_TOOLS_PIN" >"$QT/STAMP"
}
qt_state=absent
if [ -e "$QT" ] || [ -L "$QT" ]; then
  if [ -n "${QA_TOOLS_PIN:-}" ] && [ -n "${QA_TOOLS_EXPECT:-}" ] && [ -d "$QT" ] && [ ! -L "$QT" ] \
     && [ "$(cat "$QT/STAMP" 2>/dev/null)" = "$QA_TOOLS_PIN" ] && [ "$(qa_tools_sha)" = "$QA_TOOLS_EXPECT" ]; then
    qt_state=kept
  else
    rm -r -f -- "$QT"; qt_state=wiped
  fi
fi
if [ "$qt_state" != kept ] && [ -n "${QA_TOOLS_PIN:-}" ]; then
  if QT="$QT" QA_TOOLS_PIN="$QA_TOOLS_PIN" timeout 900 bash -c "$(declare -f qa_tools_install); qa_tools_install" >"$R/qa-tools.log" 2>&1; then
    qt_state=installed
  else
    qt_state=install_failed
  fi
  # Nothing started by the bake may outlive it (a stray daemon in this session scope would quarantine the box at verify).
  pkill -KILL -f "$QT/" 2>/dev/null; sleep 1
  if pgrep -f "$QT/" >/dev/null 2>&1; then qt_state=install_failed; fi
  [ "$qt_state" = installed ] || rm -r -f -- "$QT"
fi
case "$qt_state" in
  kept) echo "POOL_QA_TOOLS state=kept sha=$QA_TOOLS_EXPECT";;
  installed) echo "POOL_QA_TOOLS state=installed sha=$(qa_tools_sha)";;
  absent) [ -z "${QA_TOOLS_PIN:-}" ] || echo "POOL_QA_TOOLS state=absent sha=none";;
  *) echo "POOL_QA_TOOLS state=$qt_state sha=none (QA lane falls back to per-run install)"; tail -3 "$R/qa-tools.log" 2>/dev/null | sed 's/^/POOL_QA_TOOLS_LOG /';;
esac
rm -f "$R/qa-tools.log"

# Disposable pool contents do not prevent cleanup.
# ---- 5. workspace + secrets cleanup (files only) ----
rm -rf /dev/shm/* /dev/shm/.[!.]* /root/qa /root/synth-private.pem /root/.convex /root/.cache/convex /root/.config/convex \
  /root/.modal.toml /root/.config/modal /root/.netrc /root/.git-credentials /root/.npmrc /root/.bash_history \
  /root/.agent-browser /root/.cache/agent-browser /root/.browsers-ready /root/.rtb-branch 2>/dev/null
# QA lane (bounded pool QA, CTO ts 1793272875.383349): browser profile/daemon state, ProofShot output, npm globals the QA
# lane installs (agent-browser, proofshot), Playwright/agent-browser downloads outside the baked cache, Next caches.
for qd in /root/.config/agent-browser /root/.local/share/agent-browser /root/.proofshot /root/.config/proofshot \
          /root/.npm /root/.cache/proofshot /root/.config/chromium /root/.config/google-chrome /root/.pki /root/.rbb-* \
          /opt/rtb-node-20/lib/node_modules/agent-browser /opt/rtb-node-20/lib/node_modules/proofshot; do
  [ -e "$qd" ] || [ -L "$qd" ] || continue
  rm -r -f -- "$qd"
done
for qb in agent-browser proofshot; do [ -L "/opt/rtb-node-20/bin/$qb" ] && rm -f -- "/opt/rtb-node-20/bin/$qb"; done
# Browser warm pool (Rajiv C0ALZJHGE49 thread 1793299570.404429, ts 1793362672.793199): QA lanes copy secrets per run, so
# /root keeps ONLY the image's own top-level entries; anything a lease created there (seed dirs, env copies, keys, logs,
# ProofShot output) is removed and verified gone below. Same allowlist for the cx33 test pool.
ROOT_KEEP=' .bashrc .profile .bun .cache .config .local .ssh .gitconfig .rtb-req-sum .cloud-locale-test.skip .wget-hsts .sudo_as_admin_successful snap '
QA_SUBDIRS='/root/.config/modal /root/.config/convex /root/.config/chromium /root/.config/google-chrome /root/.config/proofshot
  /root/.config/agent-browser /root/.config/google-chrome-for-testing /root/.local/share/agent-browser /root/.cache/convex
  /root/.cache/agent-browser /root/.cache/proofshot'
for e in /root/* /root/.[!.]* /root/..?*; do
  [ -e "$e" ] || [ -L "$e" ] || continue
  case "$ROOT_KEEP" in *" ${e#/root/} "*) continue;; esac
  rm -r -f -- "$e"
done
for qd in $QA_SUBDIRS; do
  [ -e "$qd" ] || [ -L "$qd" ] || continue
  rm -r -f -- "$qd"
done
find /root -maxdepth 1 -name '*.log' -type f -delete 2>/dev/null
git config --global --unset-all core.sshCommand 2>/dev/null
git config --global --unset-all credential.helper 2>/dev/null
find /root/.ssh -mindepth 1 ! -name authorized_keys -delete 2>/dev/null
for e in /work/* /work/.[!.]*; do
  [ -e "$e" ] || [ -L "$e" ] || continue
  [ "$e" = "$W" ] && [ ! -L "$e" ] && continue
  rm -rf -- "$e"
done
[ -d "$W/.git" ] || { echo "POOL_RESET_FAIL no_repo"; exit 1; }
cd "$W" || exit 1
for op in merge rebase cherry-pick am revert; do git "$op" --abort >/dev/null 2>&1; done
git stash clear
base=$(git rev-parse -q --verify refs/remotes/origin/main || git rev-parse -q --verify refs/rtb/baked)
[ -n "$base" ] || { echo "POOL_RESET_FAIL no_base_ref"; exit 1; }
git checkout -q -f --detach "$base" || { echo "POOL_RESET_FAIL checkout"; exit 1; }
# Build outputs carry nested node_modules that `git clean -e node_modules` skips (#11888 build:cf bricked pool-02).
# Remove every ignored/untracked top-level entry except node_modules itself. Box-side only.
git ls-files -z --others --ignored --exclude-standard --directory | tr '\0' '\n' \
  | grep -v -x -E 'node_modules/?' | while IFS= read -r d; do [ -n "$d" ] && rm -r -f -- "./$d"; done
git clean -ffdxq -e node_modules || { echo "POOL_RESET_FAIL clean"; exit 1; }
git for-each-ref --format='%(refname)' refs/heads | xargs -r -n1 git update-ref -d
git config --unset-all user.name 2>/dev/null; git config --unset-all user.email 2>/dev/null
find /tmp /var/tmp -mindepth 1 -maxdepth 1 ! -name hd-python-venv ! -name 'systemd-private-*' \
  ! -name .X11-unix ! -name .ICE-unix ! -name .font-unix ! -name .XIM-unix -exec rm -rf {} + 2>/dev/null

# ---- 6. verify (discovery again, fail closed) ----
sleep 1
discover || { echo "POOL_RESET_FAIL verify_discovery_failed (lease scopes were $([ $killed = 1 ] && echo signalled || echo not touched))"; exit 1; }
if [ -s "$R/disc.out" ]; then
  echo "POOL_RESET_QUARANTINE (post-cleanup; this lease's scopes WERE $([ $killed = 1 ] && echo signalled || echo not touched); nothing else killed)"
  head -20 "$R/disc.out"; exit 2
fi
dirty=$(git status --porcelain --ignored | grep -v -E '^!! (.*/)?node_modules/$')
[ -z "$dirty" ] || { echo "POOL_RESET_FAIL tree_dirty"; printf '%s\n' "$dirty" | head; exit 1; }
[ -z "$(git for-each-ref refs/heads)" ] || { echo "POOL_RESET_FAIL branches_left"; exit 1; }
[ -z "$(ls -A /dev/shm)" ] || { echo "POOL_RESET_FAIL shm_left"; exit 1; }
rm -f "$R/disc.out" "$R/manifest.now" "$R/manifest.base"
[ ! -e /root/qa ] && [ ! -e /root/.convex ] && [ ! -e /root/synth-private.pem ] || { echo "POOL_RESET_FAIL secrets_left"; exit 1; }
for qd in /root/.agent-browser /root/.config/agent-browser /root/.proofshot /opt/rtb-node-20/lib/node_modules/agent-browser \
          /opt/rtb-node-20/lib/node_modules/proofshot /root/.modal.toml; do
  [ ! -e "$qd" ] || { echo "POOL_RESET_FAIL qa_state_left $qd"; exit 1; }
done
[ -z "$(ls /root/.rbb-* 2>/dev/null)" ] || { echo "POOL_RESET_FAIL qa_fetch_snapshot_left"; exit 1; }
for e in /root/* /root/.[!.]* /root/..?*; do
  [ -e "$e" ] || [ -L "$e" ] || continue
  case "$ROOT_KEEP" in *" ${e#/root/} "*) ;; *) echo "POOL_RESET_FAIL root_entry_left $e"; exit 1;; esac
done
for qd in $QA_SUBDIRS; do
  [ ! -e "$qd" ] && [ ! -L "$qd" ] || { echo "POOL_RESET_FAIL qa_state_left $qd"; exit 1; }
done
# No untracked env/secret file anywhere in the checkout (git clean -x above must have removed it; verify, never assume).
[ -z "$(git -C "$W" ls-files --others --ignored --exclude-standard -- '.env*' '*/.env*' '*.pem' 2>/dev/null | grep -v -E '(^|/)node_modules/')" ] \
  || { echo "POOL_RESET_FAIL env_file_left"; exit 1; }
[ -z "$(git config --global core.sshCommand)" ] || { echo "POOL_RESET_FAIL deploy_key_config_left"; exit 1; }
[ "$(ls -A /work)" = heydonna-app ] || { echo "POOL_RESET_FAIL work_extra"; ls -A /work; exit 1; }
[ "$(find /tmp /var/tmp -mindepth 1 -maxdepth 1 ! -name hd-python-venv ! -name 'systemd-private-*' ! -name '.*-unix' | wc -l)" = 0 ] \
  || { echo "POOL_RESET_FAIL tmp_left"; exit 1; }
[ ! -e "$R/test-fail-sigkill" ] || { echo "POOL_RESET_FAIL test_seam_present ($R/test-fail-sigkill); a box with a fault seam is never freed"; exit 1; }
cas "R$RG" "F$RG" || { echo "POOL_RESET_FAIL fence_changed_during_reset seen=$CAS_SEEN"; exit 1; }
# Final QA receipt is observational only: failures must not alter the reset verdict.
if receipt_head=$(git -C "$W" rev-parse HEAD 2>/dev/null) \
  && receipt_status=$(git -C "$W" status --porcelain=v1 --untracked-files=all 2>/dev/null) \
  && receipt_lines=$(printf '%s\n' "$receipt_status" | awk 'NF { n++ } END { print n+0 }') \
  && receipt_sha=$(printf '%s' "$receipt_status" | sha256sum 2>/dev/null | awk '{print $1}') \
  && [ -n "$receipt_head" ] && [ -n "$receipt_sha" ]; then
  echo "POOL_RESET_WORK_STATUS head=$receipt_head porcelain_lines=$receipt_lines porcelain_sha256=$receipt_sha"
else
  echo "POOL_RESET_WORK_STATUS unavailable reason=read_failed"
fi
echo "POOL_RESET_OK head=$(git rev-parse HEAD) reset_gen=$RG"

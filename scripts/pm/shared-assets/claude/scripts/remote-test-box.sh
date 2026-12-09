#!/usr/bin/env bash
# remote-test-box.sh - ephemeral Hetzner box for running HeyDonna tests (rule 46: no local test runs).
#
#   up   --owner <name> (--pr <n> | --branch <b>) [--ttl 60m] [--priority p0|p1|p2|p3|hotfix] [--wait SECS]
#        [--allow-ephemeral [--no-pool]] [--no-fallback]   (--no-fallback pins Linux and disables overflow from the pool)
#                                   Warm pool ONLY by default: queues for up to 20 min if full. Only explicit
#                                   --priority p0 can preempt a lower-priority lease after its grace period.
#                                   Queue timeout: exit 75 RTB_POOL_BUSY (code=POOL_FULL for contention). Priority defaults to the PR's
#                                   P-label (--pr). Ephemeral boxes need --allow-ephemeral (PM only; logged).
#                                   Commands on a preempted/released lease exit 75 RTB_PREEMPTED: rerun `up` and resume.
#   progress <STATE>                STATE is STARTED, QUEUED, PREEMPTED, LEASED or RUNNING. Appends one
#                                   "STATE run_id=… state=…" line to $RTB_WAIT_RECEIPT for $RTB_WAIT_RUN_ID.
#                                   No box and no network. up/run/run-file/typecheck/redgreen append QUEUED,
#                                   LEASED, RUNNING or PREEMPTED themselves when those two vars are set.
#                                   wait-terminal deadlines: up >= --wait (default 1200) + 600; typecheck >= 3600;
#                                   run/run-file >= 3600; a multi-leg or full suite >= 7200. QUEUED, LEASED or
#                                   RUNNING means the command is still in flight, not dead. Do not down it.
#                                   leases a free WARM POOL box (checkout of the exact head) or, only when all pool boxes
#                                   are leased, creates an ephemeral one. Max 2 concurrent boxes per owner.
#   up --owner <name> --mop-ref <40-hex-sha> --no-pool --allow-ephemeral [--ttl 60m]
#                                   clone public MoP at the exact commit into /work/master-of-panes
#   run  <box> [--mop] [--] <cmd...> stream output, exit with the command's exit code
#   run-file <box> <script> [args]  run a LOCAL script file on the box (use this instead of inline bash -c)
#   typecheck <box> [--app-only|--tests-only] [--shards N] [--app-heap MB] [--tests-heap MB]
#                                   sequential app (tsconfig.json) + tests (tsconfig.tests.json, sharded) typecheck;
#                                   matches CI sharding and heaps; reports per-shard rc, peak RSS and error lines
#   sync <box> [--reset]            fast-forward to latest remote branch head, reinstall deps if lock changed
#   revert-base <lease>             print verified merge-base of origin/main and HEAD
#   push <box>                      push box HEAD to its branch (NO force)
#   redgreen <box> --cmd '<vitest|pytest cmd>' (--revert <src paths...> | --red-ref <sha>) [--base <ref>]
#   redgreen --dry-run <box> ...    same args; prints the quoted remote script, contacts no box/lease/provider
#                                   RED with the fix reverted / at a tests-only ref, then GREEN at the fix head; prints evidence
#   down <box>                      destroy the box (pool box: reset workspace + release the lease)
#   status <box>                    fenced liveness, branch and exact head (KEY=value)
#   job-busy <pool box> <lease gen> READ-ONLY on-box probe of every rtb.slice scope: BUSY (exit 1) | IDLE (0) | UNKNOWN (3)
#   job-stop-orphan <pool box> <lease gen> stop only this lease gen scopes on an expired-orphaned lease (never releases/resets)
#   list [--provider mac|hetzner]    boxes with owner/branch/age/ttl, plus pool leases
#   reap                            destroy boxes past TTL (also run by a timer on the coordinator); pool: reset expired
#                                   leases, rebuild broken/missing pool boxes
#   pool-provision                  create any missing pool box from the latest rtb-pool-image snapshot
#   pool-force-replace <box>         admin (S141): delete/recreate one exact pool member with no live Mac owner
#   pool-create-slot <NN>            admin: recreate one verified-empty pool slot
#   pool-recover-rebuild BOX COMMITTED_GEN REFUSED_RETRY_GEN PROVIDER_ACTION_ID [--dry-run]
#                                   admin: verify and resume the fresh reset; no provider mutation
#   pool-reconcile-expired <box>     admin (CTO ts 1796352440.401339): in-place rebuild of ONE expired browser-pool lease whose owner is
#                                   gone; provider preflight (type/role/unlocked/no running action) before claim and before rebuild
#   pool-rebuild-unreachable <box> <authority_ts>   admin (S141, PM-run by skill rtb-pool-alert-processing; reap only alerts): same-ID in-place
#                                   rebuild of a dead-owner TEST-pool box whose fence is unreadable; provider quiet, gen forward, audit row, verified reset
#   pool-bake <box>                 turn a freshly `up`'d ephemeral box into the pool snapshot (destroys the box)
#   custody-inspect <lease alias>   READ-ONLY metadata of two hardcoded quarantined leases (see custody_inspect_main)
#
# WARM POOL (Rajiv C0ALZJHGE49 thread 1793248804.396899, ts 1793251100.467189 "ok"): persistent cx43 boxes (POOL_SIZE)
#   (role=remote-test-pool, delete-protected, invisible to the role=remote-test-box reapers), baked image with repo,
#   bun/node/python deps and Playwright. One lease per box via rtb-pool-lease.py (flock'd lease files).
#   Release kills every foreign process, checks out a clean origin/main, `git clean -x` (except node_modules), wipes
#   /tmp, /dev/shm, /root/qa, Convex state and the deploy key, then VERIFIES it; a failed reset quarantines the box
#   (state=broken, never leased) and the next `reap` rebuilds it from the image.
#   BORROW (Rajiv C0ALZJHGE49 thread 1793983769.601799, ts 1793984609.236429 "do it"): a TEST `up` that would queue (cx33
#   pool full) borrows a FREE cx43 browser-pool box when it heads the test queue and >= 2 browser boxes are free (>= 1 stays
#   free; RTB_BORROW_KEEP_FREE, default 1 since 2026-12-04). rtb-pool-lease.py `borrow` decides under BOTH ledger locks (fixed order: test, then
#   browser) and writes the lease into the BROWSER ledger (borrowed_by_test). The box gets the normal pool_prepare
#   bootstrap + the cx33 CI profile overlay; `down`/expiry/idle release run the browser pool's normal reset (failed reset ->
#   quarantine exactly as for browser leases). Any lock/ledger error keeps queueing. RTB_BORROW=0 disables.
#   Pool is skipped (ephemeral as before) for: owners qa-* (browser/QA lanes copy secrets), RTB_QA_HEAD, RTB_EPHEMERAL=1,
#   --no-pool, or --type other than cx43. remote-browser-box.sh therefore stays ephemeral.
#   Servers are created ONLY as cx43 (browser) or cx33 (test) (Rajiv 2026-11-30, ts 1796008288.334269 / 1796008468.827909):
#   ccx33, cpx41, cx53 and every other type are BANNED (SERVER_TYPE_BANNED, refused before any provider call). No type
#   fallback and no location fallback: a rejected placement is refused (POOL_CREATE_REFUSED / TYPE_UNAVAILABLE); requests that
#   cannot get a box wait in the pool queue and preempt strictly lower-priority leases. Legacy ccx33/cpx41/cx53 pool members
#   stay replaceable (identity validation only).
#   Ephemeral placement is one attempt: the requested type in RTB_CREATE_LOCATION (default hel1). --no-fallback is now a no-op alias.
#
# Credentials (never printed; no Mac gh token, .env.local or prod secret ever reaches a box):
#   - hcloud: the Mac's existing hcloud context ("heydonna", ~/.config/hcloud/cli.toml).
#   - SSH to boxes: ~/.ssh/hetzner-runner-warm (deploy key heydonna-ci-deploy, attached to every box at create).
#   - GitHub clone/push: repo DEPLOY KEY "remote-test-box" (read-write, Scribie/heydonna-app only, revocable with
#     `gh repo deploy-key delete`), private half in ~/.claude/secrets/rtb_deploy_ed25519 (0600). It is copied to
#     /dev/shm (RAM) on the box and dies with it. Cannot push to protected branches, cannot comment on PRs: the
#     caller (agent on the Mac) posts PR comments with its own gh. Chosen because the autoscaler's GitHub App
#     only has actions/administration/metadata (no contents), and the Mac gh token is user-wide.
# Provider: hetzner by default; Mac TEST containers are OPT-IN via --provider mac|auto (2026-11-11 until redgreen/up-contract parity).
# Mac approval: C0ALZJHGE49/1794327461.585589, Rajiv ts 1794340246.684329: 3 leases, 5 GiB each;
# Colima stays 14 GiB / 4 CPU. Browser/QA/MoP leases never select Mac.
# --provider mac|auto, optional --head <local exact commit>, and --dry-run are handled by remote-test-box-mac.sh.
# Verda dropped (Rajiv DM D0AMF0XE6TS thread 1793105971.258469, ts 1793106069.330139); fails fast.
# Hard cap: 6 concurrent boxes (raised from 3, Rajiv 2026-10-13 DM ts 1791882892.703639 "raise it"). Default type cx43 (8 vCPU/16 GB, ~EUR 0.03/h).
# Whole body is main(): bash parses it in full before running, so a mid-run edit of this file cannot corrupt a live run.
main() {
set -uo pipefail
RTB_CREATE_LOCATION="${RTB_CREATE_LOCATION:-hel1}"   # single create location; defined before any use (set -u)

# ---------------- custody-inspect (CTO C0ALZJHGE49 thread 1793638735.169419: ts 1793640053.588879, 1793640593.460809,
# 1793640809.477719, 1793641129.643699) ----------------
#   custody-inspect <lease alias>    READ-ONLY, metadata-only observation of ONE of two hardcoded quarantined leases.
# Fixed targets only (no caller path, command or box): the alias selects a hardcoded tuple
# (box, provider id, alias, lease gen, reset gen, owner, pool ledger) and a hardcoded path list. Exact identity is checked
# BEFORE and AFTER (ledger record + its sha256, provider id/name/ip); any drift or incomplete observation is UNKNOWN,
# never a retarget. Transport: the box's pinned host key only (StrictHostKeyChecking=yes, its own known_hosts, no global
# file, no mux), one fixed remote command, a fixed Python payload on stdin. Per path: open(O_RDONLY|O_NOFOLLOW) + fstat,
# lstat + realpath equality, SHA-256 over the open fd, final fstat/lstat equality; symlink/nonregular/escape REFUSED,
# replacement or change UNSTABLE. Output is path/type/mode/sha256 only, never values or process arguments. Processes:
# a complete /proc scan of status files (Name/PPid/Uid; never cmdline); kernel threads and the inspector's own SSH
# chain (walked from /proc/self through PPid) are excluded, fixed daemon allowlist, anything else BUSY, any read error
# UNKNOWN. Every remote line is validated against a strict grammar; anything else is dropped and makes the result UNKNOWN.
# It changes NOTHING: no lease/audit/fence/provider write, no reset/kill/delete/copy/export. QUIESCENT is a time-bound
# observation, never a disposal or reset permit. Exit 0 OBSERVED, 3 UNKNOWN, 2 refused usage.
custody_inspect_main() {
  local alias="${1:-}" box prov gen rgen owner pdir
  [ "$#" = 1 ] || { echo "remote-test-box: custody-inspect takes exactly one hardcoded lease alias" >&2; return 2; }
  case "$alias" in
    rtbl-a1a9dd9f6d5aa5eb-184334) box=rtb-pool-01-115933; prov=173274685; gen=358; rgen=361; owner=qa-spec-s2-174556d0-96085; pdir=pool;;
    rtbl-e074658d35cce91d-221022) box=rtb-tpool-02-163434; prov=174148193; gen=13; rgen=14; owner=pm-hotfix-12564; pdir=pool-cx33;;
    *) echo "remote-test-box: custody-inspect: '$alias' is not an approved target" >&2; return 2;;
  esac
  local st="$HOME/.cache/rtb-state" khd="$HOME/.cache/rtb-known-hosts" key="$HOME/.ssh/hetzner-runner-warm"
  local lf="$st/$pdir/$box.lease" known="$khd/$box" tmo=90 tmp pre post pv1 pv2 ip rc
  [ -n "${RTB_CI_TIMEOUT_S:-}" ] && [[ "$RTB_CI_TIMEOUT_S" =~ ^[1-9][0-9]?$ ]] && tmo="$RTB_CI_TIMEOUT_S"  # shorten only (<=99s)
  ci_unknown() { echo "CUSTODY_INSPECT target=$alias box=$box result=UNKNOWN quiescence=UNKNOWN reason=$1"; return 3; }
  # Ledger identity: exact tuple + sha256 of the lease record bytes (read with O_NOFOLLOW; never written).
  ci_ledger() {
    python3 -I - "$lf" "$box" "$alias" "$gen" "$rgen" "$owner" <<'PY'
import hashlib, json, os, stat, sys
p, box, alias, gen, rgen, owner = sys.argv[1:7]
try:
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode): sys.exit("nonregular")
        b = b""
        while len(b) <= 65536:
            c = os.read(fd, 65536)
            if not c: break
            b += c
    finally:
        os.close(fd)
    d = json.loads(b)
except SystemExit: raise
except Exception as e:
    sys.exit(type(e).__name__)
want = {"box": box, "alias": alias, "gen": int(gen), "reset_gen": int(rgen), "owner": owner,
        "id": alias.split("-")[1], "state": "broken"}
bad = [k for k, v in want.items() if d.get(k) != v]
if bad: sys.exit("ledger_drift:" + ",".join(sorted(bad)))
print(hashlib.sha256(b).hexdigest())
PY
  }
  # Provider identity: one read-only describe; exact id + name; returns "id ip".
  ci_provider() {
    hcloud server describe "$box" -o json 2>/dev/null | python3 -I -c '
import json, re, sys
try: d = json.load(sys.stdin)
except Exception: sys.exit("provider_unreadable")
ip = ((d.get("public_net") or {}).get("ipv4") or {}).get("ip") or ""
if str(d.get("id")) != sys.argv[1] or d.get("name") != sys.argv[2]: sys.exit("provider_drift")
if not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){3}", ip): sys.exit("provider_ip_unreadable")
print(d["id"], ip)' "$prov" "$box"
  }
  pre=$(ci_ledger 2>&1) || { ci_unknown "pre_${pre//[^A-Za-z0-9_:,]/_}"; return 3; }
  pv1=$(ci_provider 2>&1) || { ci_unknown "pre_${pv1//[^A-Za-z0-9_:,]/_}"; return 3; }
  ip="${pv1#* }"
  if [ -s "$st/$box.ip" ] && [ "$(cat "$st/$box.ip")" != "$ip" ]; then ci_unknown pre_ip_cache_mismatch; return 3; fi
  # Pinned host key: a regular, non-empty, non-symlink pin that parses as a key, or no connection at all.
  if [ ! -f "$known" ] || [ -L "$known" ] || [ ! -s "$known" ] || ! ssh-keygen -l -f "$known" >/dev/null 2>&1; then
    echo "remote-test-box: custody-inspect: host-key pin for $box missing/invalid ($known); refusing unverified SSH" >&2
    ci_unknown host_key_pin_unavailable; return 3
  fi
  tmp=$(mktemp -d "${TMPDIR:-/tmp}/rtb-ci.XXXXXX") || { ci_unknown tmp_unavailable; return 3; }
  { printf 'BOX = %s\n' "'$box'"; cat <<'PY'; } > "$tmp/payload.py"
import errno, hashlib, os, re, stat, time
ROOT = "/"
PATHS = {
    "rtb-pool-01-115933": ["/work/heydonna-app/.env.local"],
    "rtb-tpool-02-163434": ["/work/heydonna-app/modal/audio/audio_debug.json",
                            "/work/heydonna-app/modal/audio/openai_cleaned_output.txt",
                            "/work/heydonna-app/modal/audio/openai_output.txt",
                            "/work/heydonna-app/modal/audio/openai_raw_response.txt"],
}[BOX]
# Daemon exemption needs BOTH the fixed name/uid class AND systemd service provenance from /proc/<pid>/cgroup.
# Same names as before; nothing broadened. Lease work (rtb.slice / rtb-g<G>-*.scope) is BUSY before any exemption.
def _svc(*u): return "/system\\.slice/(%s)" % "|".join(re.escape(x) for x in u)
ALLOW = {
    "systemd": ("root", r"/init\.scope|/user\.slice/user-0\.slice/user@0\.service/init\.scope"),
    "(sd-pam)": ("root", r"/user\.slice/user-0\.slice/user@0\.service/init\.scope"),
    "systemd-journal": ("root", _svc("systemd-journald.service")),
    "systemd-udevd": ("root", _svc("systemd-udevd.service")),
    "systemd-logind": ("root", _svc("systemd-logind.service")),
    "cron": ("root", _svc("cron.service")),
    "agetty": ("root", r"/system\.slice/system-(getty|serial\\x2dgetty)\.slice/(serial-)?getty@[A-Za-z0-9]+\.service"),
    "multipathd": ("root", _svc("multipathd.service")),
    "qemu-ga": ("root", _svc("qemu-guest-agent.service")),
    "irqbalance": ("root", _svc("irqbalance.service")),
    "udisksd": ("root", _svc("udisks2.service")),
    "polkitd": ("any", _svc("polkit.service")),
    "networkd-dispat": ("root", _svc("networkd-dispatcher.service")),
    "unattended-upgr": ("root", _svc("unattended-upgrades.service")),
    "systemd-network": ("sys", _svc("systemd-networkd.service")),
    "systemd-resolve": ("sys", _svc("systemd-resolved.service")),
    "systemd-timesyn": ("sys", _svc("systemd-timesyncd.service")),
    "dbus-daemon": ("sys", _svc("dbus.service")),
    "rsyslogd": ("sys", _svc("rsyslog.service")),
    "chronyd": ("sys", _svc("chrony.service", "chronyd.service")),
}
SSHD_LISTENER = _svc("ssh.service", "sshd.service")
RTB_SCOPE = re.compile(r"(^|/)rtb\.slice(/|$)|(^|/)rtb-g[0-9]+-[^/]*\.scope(/|$)")
def uid_ok(cls, uid): return uid == 0 if cls == "root" else (0 < uid < 1000 if cls == "sys" else 0 <= uid < 1000)
SSHD = {"sshd", "sshd-session"}
MAX_FILE = 256 << 20
MAX_PIDS = 8192
DEADLINE = time.monotonic() + 30
out = []
def R(p): return os.path.join(ROOT, p.lstrip("/"))
def ename(e): return errno.errorcode.get(e.errno or 0, "EUNKNOWN") if isinstance(e, OSError) else type(e).__name__
def ident(s): return (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink)
try:
    with open(R("/etc/hostname"), "rb") as f: hn = f.read(256).strip().decode("ascii", "replace")
    out.append("RTBCI host=%s" % ("ok" if hn == BOX else "mismatch"))
except Exception as e:
    out.append("RTBCI host=unreadable")
for p in PATHS:
    rp = R(p)
    try:
        fd = os.open(rp, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        if e.errno == errno.ENOENT: out.append("RTBCI path=%s status=ABSENT" % p)
        elif e.errno == errno.ELOOP: out.append("RTBCI path=%s status=REFUSED reason=symlink" % p)
        else: out.append("RTBCI path=%s status=UNKNOWN reason=%s" % (p, ename(e)))
        continue
    try:
        s1 = os.fstat(fd)
        if not stat.S_ISREG(s1.st_mode):
            out.append("RTBCI path=%s status=REFUSED reason=nonregular" % p); continue
        l1 = os.lstat(rp)
        if stat.S_ISLNK(l1.st_mode):
            out.append("RTBCI path=%s status=UNSTABLE reason=symlink_swap" % p); continue
        if os.path.realpath(rp) != rp:
            out.append("RTBCI path=%s status=REFUSED reason=escape" % p); continue
        if ident(l1) != ident(s1):
            out.append("RTBCI path=%s status=UNSTABLE reason=replaced" % p); continue
        if s1.st_size > MAX_FILE:
            out.append("RTBCI path=%s status=UNKNOWN reason=too_large" % p); continue
        h = hashlib.sha256(); n = 0
        while True:
            if time.monotonic() > DEADLINE: raise TimeoutError()
            c = os.read(fd, 1 << 20)
            if not c: break
            n += len(c); h.update(c)
            if n > MAX_FILE: raise TimeoutError()
        del c
        s2 = os.fstat(fd)
        try: l2 = os.lstat(rp)
        except OSError: l2 = None
        if n != s1.st_size or ident(s2) != ident(s1) or l2 is None or ident(l2) != ident(s1) or os.path.realpath(rp) != rp:
            out.append("RTBCI path=%s status=UNSTABLE reason=%s" % (p, "replaced" if l2 is None or (l2.st_dev, l2.st_ino) != (s1.st_dev, s1.st_ino) else "changed"))
            continue
        out.append("RTBCI path=%s status=OK type=regular mode=%04o sha256=%s" % (p, stat.S_IMODE(s1.st_mode), h.hexdigest()))
    except Exception as e:
        out.append("RTBCI path=%s status=UNKNOWN reason=%s" % (p, ename(e)))
    finally:
        os.close(fd)
# Process discovery: /proc/<pid>/status (Name, Pid, PPid, Uid) and /proc/<pid>/cgroup (provenance); no other
# per-process file is opened.
q_reason = ""
def status(pid):
    d = {}
    with open(R("/proc/%s/status" % pid), "rb") as f: raw = f.read(65536)
    for ln in raw.decode("utf-8", "replace").splitlines():
        k, _, v = ln.partition(":")
        if k in ("Name", "Pid", "PPid", "Uid"): d[k] = v.strip()
    return d["Name"], int(d["Pid"]), int(d["PPid"]), int(d["Uid"].split()[0])
def cgroup(pid):  # -> (in_rtb_scope, unified/systemd cgroup path); unreadable/unparseable raises
    with open(R("/proc/%s/cgroup" % pid), "rb") as f: raw = f.read(65536).decode("ascii")
    paths = [ln.split(":", 2)[2] for ln in raw.splitlines() if ln.count(":") >= 2]
    if not paths: raise ValueError()
    rtb = any(RTB_SCOPE.search(x) for x in paths)
    uni = [ln[3:] for ln in raw.splitlines() if ln.startswith("0::")] or \
          [ln.split(":", 2)[2] for ln in raw.splitlines() if ln.split(":", 2)[1:2] == ["name=systemd"]]
    if len(uni) != 1: raise ValueError()
    return rtb, uni[0]
procs = {}; err = 0; perr = 0; busy = []; kern = own = allowed = 0
try:
    _, me, _, _ = status("self")
    ents = [e for e in os.listdir(R("/proc")) if e.isdigit()]
    if len(ents) > MAX_PIDS: raise OverflowError()
    for e in ents:
        if time.monotonic() > DEADLINE: raise TimeoutError()
        try: procs[int(e)] = status(e)
        except Exception: err += 1
    chain = set(); x = me; sshd_in_chain = False
    while x not in (0,) and x not in chain:
        if x not in procs: raise LookupError()
        chain.add(x); sshd_in_chain |= procs[x][0] in SSHD; x = procs[x][2]
    if not sshd_in_chain: q_reason = "own_ssh_unidentified"
    for pid, (name, _, ppid, uid) in sorted(procs.items()):
        if pid in chain: own += 1
        elif pid == 2 or ppid == 2: kern += 1
        else:
            try: in_rtb, cg = cgroup(pid)
            except Exception: perr += 1; continue
            nm = re.sub(r"[^A-Za-z0-9._()-]", "_", name)[:32]
            if in_rtb: busy.append((pid, uid, nm, "rtb_scope")); continue
            rule = ALLOW.get(name)
            if rule and uid_ok(rule[0], uid) and re.fullmatch(rule[1], cg): allowed += 1
            elif name == "sshd" and uid == 0 and ppid == 1 and re.fullmatch(SSHD_LISTENER, cg): allowed += 1
            else: busy.append((pid, uid, nm, "unproven"))
except Exception as e:
    q_reason = "scan_" + type(e).__name__
if err and not q_reason: q_reason = "status_read_errors=%d" % err
if perr and not q_reason: q_reason = "provenance_read_errors=%d" % perr
out.append("RTBCI procs total=%d kernel=%d own=%d allowed=%d busy=%d" % (len(procs), kern, own, allowed, len(busy)))
for pid, uid, name, prov in busy[:20]: out.append("RTBCI busy pid=%d uid=%d name=%s prov=%s" % (pid, uid, name, prov))
q = "UNKNOWN" if q_reason else ("BUSY" if busy else "QUIESCENT")
out.append("RTBCI quiescence=%s reason=%s" % (q, q_reason or "-"))
out.append("RTBCI end")
print("\n".join(out))
PY
  # One fixed remote command; payload on stdin; pinned host key; no mux; hard wall clock; bounded output.
  /usr/bin/perl -e 'alarm shift; exec @ARGV or exit 127' "$tmo" \
    ssh -T -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$known" \
      -o GlobalKnownHostsFile=/dev/null -o HostKeyAlgorithms=ssh-ed25519 -o UpdateHostKeys=no -o ControlMaster=no \
      -o ControlPath=none -o ForwardAgent=no -o ClearAllForwardings=yes -o LogLevel=ERROR -o ConnectTimeout=10 \
      -o ServerAliveInterval=10 -o ServerAliveCountMax=2 -i "$key" "root@$ip" 'exec /usr/bin/python3 -I -' \
      < "$tmp/payload.py" 2>"$tmp/err" | head -c 16384 > "$tmp/out"
  rc=${PIPESTATUS[0]}
  local errsz; errsz=$(wc -c < "$tmp/err" | tr -d ' '); local hk=0
  /usr/bin/grep -q 'Host key verification failed\|REMOTE HOST IDENTIFICATION HAS CHANGED' "$tmp/err" && hk=1
  # Strict grammar: every line must parse; anything else is dropped (never echoed) and forces UNKNOWN.
  local v; v=$(python3 -I - "$tmp/out" "$box" "$alias" <<'PY'
import re, sys
p, box, alias = sys.argv[1:4]
paths = {"rtb-pool-01-115933": ["/work/heydonna-app/.env.local"],
         "rtb-tpool-02-163434": ["/work/heydonna-app/modal/audio/audio_debug.json",
                                 "/work/heydonna-app/modal/audio/openai_cleaned_output.txt",
                                 "/work/heydonna-app/modal/audio/openai_output.txt",
                                 "/work/heydonna-app/modal/audio/openai_raw_response.txt"]}[box]
P = r"(/work/heydonna-app/[A-Za-z0-9._/-]+)"
G = [("host", r"RTBCI host=(ok|mismatch|unreadable)"),
     ("path", r"RTBCI path=" + P + r" status=OK type=regular mode=([0-7]{4}) sha256=([0-9a-f]{64})"),
     ("path", r"RTBCI path=" + P + r" status=ABSENT"),
     ("path", r"RTBCI path=" + P + r" status=(REFUSED|UNSTABLE|UNKNOWN) reason=([A-Za-z_]{1,32})"),
     ("procs", r"RTBCI procs total=\d+ kernel=\d+ own=\d+ allowed=\d+ busy=\d+"),
     ("busy", r"RTBCI busy pid=\d+ uid=\d+ name=[A-Za-z0-9._()-]{0,32} prov=(rtb_scope|unproven)"),
     ("q", r"RTBCI quiescence=(QUIESCENT|BUSY|UNKNOWN) reason=([A-Za-z0-9_=-]{1,48})"),
     ("end", r"RTBCI end")]
try: lines = open(p, "rb").read().decode("ascii").split("\n")
except Exception: lines = None
good, why, seen, q, host, end, pstat = [], [], [], "UNKNOWN", None, False, []
if lines is None: why.append("output_not_ascii"); lines = []
if lines and lines[-1] == "": lines.pop()
for ln in lines:
    m = None
    for kind, rx in G:
        m = re.fullmatch(rx, ln)
        if m: break
    if not m or end: why.append("grammar"); continue
    good.append(ln)
    if kind == "host": host = m.group(1)
    elif kind == "path":
        seen.append(m.group(1)); s = ln.split(" status=")[1].split()[0]; pstat.append(s)
    elif kind == "q": q = m.group(1)
    elif kind == "end": end = True
if not end: why.append("incomplete")
if q == "UNKNOWN": why.append("quiescence_unknown")
if seen != paths: why.append("path_set")
if host != "ok": why.append("host_" + str(host))
for s in sorted(set(pstat) - {"OK", "ABSENT"}): why.append("path_" + s.lower())
for ln in good: print(ln)
res = "UNKNOWN" if why else "OBSERVED"
if why: q = "UNKNOWN"
print("RESULT %s %s %s" % (res, q, ",".join(sorted(set(why))) or "-"))
PY
)
  /bin/rm -f "$tmp/payload.py" "$tmp/out" "$tmp/err"; /bin/rmdir "$tmp" 2>/dev/null
  post=$(ci_ledger 2>&1); local lrc=$?
  pv2=$(ci_provider 2>&1); local prc=$?
  local res q why
  read -r _ res q why <<<"$(printf '%s\n' "$v" | /usr/bin/grep '^RESULT ' | tail -n1)"
  printf '%s\n' "$v" | /usr/bin/grep '^RTBCI '
  [ -n "$res" ] || { res=UNKNOWN; q=UNKNOWN; why=validator_failed; }
  local extra=""
  [ "$rc" = 0 ] || extra="$extra,transport_rc=$rc"
  [ "$hk" = 1 ] && extra="$extra,host_key_refused"
  [ "$rc" = 142 ] && extra="$extra,timeout"
  [ "$errsz" -gt 0 ] && extra="$extra,remote_stderr_bytes=$errsz"
  [ "$lrc" = 0 ] && [ "$post" = "$pre" ] || extra="$extra,post_ledger_drift"
  [ "$prc" = 0 ] && [ "$pv2" = "$pv1" ] || extra="$extra,post_provider_drift"
  if [ -n "$extra" ]; then
    res=UNKNOWN; q=UNKNOWN
    if [ "$why" = - ]; then why="${extra#,}"; else why="$why$extra"; fi
  fi
  echo "CUSTODY_INSPECT target=$alias box=$box provider=$prov gen=$gen reset_gen=$rgen owner=$owner result=$res quiescence=$q reason=$why"
  [ "$res" = OBSERVED ] && return 0 || return 3
}
if [ "${1:-}" = custody-inspect ]; then shift; custody_inspect_main "$@"; exit $?; fi

REPO="Scribie/heydonna-app"
DEPLOY_KEY="$HOME/.claude/secrets/rtb_deploy_ed25519"
KEY="$HOME/.ssh/hetzner-runner-warm"
COORD="root@178.105.82.170"
ROLE="remote-test-box"
# TWO warm pools (Rajiv C0ALZJHGE49 thread 1793299570.404429, ts 1793362516.521459 "the test boxes are supposed to be cx33.
# browser boxes should be cx43"; ts 1793362672.793199 "browser testing will need warm pool. hetzner keeps running out of it"):
#   test    cx33 TEST pool  rtb-tpool-NN, role=remote-test-tpool, ledger $RTB_STATE/pool-cx33, image label rtb-tpool-image,
#           CI unit profile (/etc/rtb-box-profile: vitest maxForks=2, Node heap 6144 MB = CI's largest), no QA tools.
#   browser cx43 BROWSER pool rtb-pool-NN (the original 12 boxes), role=remote-test-pool, ledger $RTB_STATE/pool,
#           image label rtb-pool-image, QA tools pre-installed by the reset. QA/browser lanes (qa-*, RTB_QA_POOL).
# `up` picks the kind from the owner (qa-*/RTB_QA_* -> browser, everything else -> test once the test pool has members);
# alias commands find their pool from the ledger; reap/list cover both. RTB_POOL_KIND forces a kind for admin commands.
pool_kind_set() {  # $1 test|browser
  POOL_KIND="$1"
  case "$1" in
    test) POOL_DIR="$RTB_STATE/pool-cx33"; POOL_ROLE="remote-test-tpool"; POOL_TYPE="cx33"; POOL_PREFIX="rtb-tpool"
          # Rajiv cost cut: D0AMF0XE6TS ts 1794237803.821709 (2026-11-09); median 7, p95 11.
          # Restored to 8 by the CTO weekly capacity resize, C0ALZJHGE49 thread 1795406400.085149
          # ts 1795407943.550129 (2026-11-23): "test pool: keep 8". Withdraws the smaller trial
          # target only; membership is unchanged and no box is retired.
          # 8 -> 12: Rajiv D0AMF0XE6TS ts 1796408493.542169 "Add 4" (2026-12-04): +4 cx33 test boxes (queue of 6 waiting). cx33 only (S174).
          # Pre-edit backup: remote-test-box.sh.bak-20261204-tpool12.
          # 12 -> 18: Rajiv D0BPG55FG72 thread 1796480113.813239, ts 1796485778.186999 "buy cx33 now" (2026-12-05); CTO packet C0ALZJHGE49
          # ts 1796486007.275969. +6 cx33 test boxes (13..18), cx33 only (S174), no fallback. Pre-edit backup: remote-test-box.sh.bak-20261205-tpool18.
          POOL_SIZE="${RTB_TPOOL_SIZE:-16}"; POOL_IMAGE_LABEL="rtb-tpool-image"; QA_TOOLS_PIN="";;
    browser) POOL_DIR="$RTB_STATE/pool"; POOL_ROLE="${RTB_POOL_ROLE:-remote-test-pool}"; POOL_TYPE="cx43"; POOL_PREFIX="rtb-pool"
          # 8: Rajiv D0AMF0XE6TS thread 1793252228.425639, ts 1793287111.575689; 12: Rajiv D0AMF0XE6TS thread
          # 1793292928.581809, ts 1793294841.843409 "add more cx43 capacity instead"; 8 again (test 8->12, browser 12->8):
          # Rajiv D0AMF0XE6TS thread 1793614728.759459, ts 1793615144.387249 "adjust pool sizes"
          # 5: Rajiv C0ALZJHGE49 thread 1794200533.004039, ts 1794201011.607329 "reduce the warm pools".
          # 2026-11-09 3-day time-weighted lease p95 was 4, so size = max(p95+1, 3) = 5.
          # Superseded by Rajiv cost cut: D0AMF0XE6TS ts 1794237803.821709 (2026-11-09): test 8, browser 3.
          # Restored to 3 by the CTO weekly capacity resize, C0ALZJHGE49 thread 1795406400.085149
          # ts 1795407943.550129 (2026-11-23): "browser pool: keep the current 3". Replace-only;
          # no box is retired and no ccx33/cx43 swap is performed here (pending priced proposal).
          # TEMPORARY 3 -> 5 until Sun 2026-12-06 23:59 IST (2026-12-06T18:29Z), then back to 3: Rajiv
          # D0AMF0XE6TS thread 1796319677.896399, ts 1796321429.326939 (CTO endorsed option A). cx43 only (S174).
          # Revert recipe: /tmp/pm-asks/boxpool-revert.md. Pre-edit backup: remote-test-box.sh.bak-20261203-boxpool5.
          # 5 -> 8: Rajiv D0BPG55FG72 thread 1796748208.750789 ts 1796749056.077399; CTO GO ts 1796749089.367469. cx43 only.
          # 8 -> 7 (revert): 2026-12-09, provider capacity unavailable; browser pool at 7 members. Revert via /tmp/pm-asks/boxpool-revert.md mechanism.
          POOL_SIZE="${RTB_POOL_SIZE:-7}"; POOL_IMAGE_LABEL="rtb-pool-image"
          QA_TOOLS_PIN="${RTB_QA_TOOLS_PIN-agent-browser@0.26.0 proofshot@1.3.1}";;
    *) die "pool kind must be test|browser";;
  esac
  BASELINE_MANIFEST="$POOL_DIR/baseline.manifest"; export RTB_POOL_DIR="$POOL_DIR"
}
# Does the TEST pool exist yet? Until it has members, test `up` keeps using the cx43 pool (no queue on an empty pool).
# Cutover needs RTB_TPOOL_MIN (default 4) registered (reset-verified) members, so lanes never pile onto 1-2 new boxes.
tpool_ready() { [ -s "$RTB_STATE/pool-cx33/members" ] && [ "$(grep -c '^rtb-tpool-' "$RTB_STATE/pool-cx33/members")" -ge "${RTB_TPOOL_MIN:-4}" ]; }
LEASE="${RTB_LEASE_PY:-$HOME/.claude/scripts/rtb-pool-lease.py}"
RESET_SH="${RTB_RESET_SH:-$HOME/.claude/scripts/rtb-pool-reset.sh}"
PROVIDER="${PROVIDER:-hetzner}"  # 2026-12-05 PM tooling: default reverted to hetzner (S174: test boxes cx33, no Mac-first routing; lanes were routed to Mac by default). Mac stays OPT-IN: --provider mac|auto or PROVIDER=mac|auto.
CAP=20
WORKDIR="/work/heydonna-app"
KNOWN_HOSTS_DIR="$HOME/.cache/rtb-known-hosts"
# SSHO is populated ONLY by box_ssh_options; a missing pin must never become TOFU.
SSHO=()
CSSHO=(-o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$HOME/.ssh/known_hosts" -o GlobalKnownHostsFile=/dev/null -o UpdateHostKeys=no -o ConnectTimeout=10 -i "$KEY")
# Node = the checkout's .nvmrc (CI parity: .nvmrc 24.9.0 == ci.yml since #10199). RTB_NODE_MAJOR (a major or x.y.z)
# overrides. The version is installed on first use into /opt/rtb-node-<ver> (sha256-verified, flock'd, atomic mv) and
# cached there; the pool reset never touches /opt, so a box downloads each version once. No numeric .nvmrc -> 20.
RTB_NODE_MAJOR="${RTB_NODE_MAJOR:-}"
[[ "$RTB_NODE_MAJOR" =~ ^([1-9][0-9]*(\.[0-9]+\.[0-9]+)?)?$ ]] || { echo 'RTB_NODE_MAJOR must be a positive integer or x.y.z' >&2; exit 2; }
RTB_NODE_SEL='rtb_node_ensure() { rtb_d=/opt/rtb-node-$1; if [ -x "$rtb_d/bin/node" ]; then echo "rtb: Node $("$rtb_d/bin/node" -v) ready (cached)" >&2; return 0; fi; ( flock -w 900 9 || exit 1; if [ -x "$rtb_d/bin/node" ]; then echo "rtb: Node $("$rtb_d/bin/node" -v) ready (cached)" >&2; exit 0; fi; case "$1" in *.*) b=https://nodejs.org/dist/v$1;; *) b=https://nodejs.org/dist/latest-v$1.x;; esac; case $(uname -m) in x86_64) a=x64;; aarch64) a=arm64;; *) exit 2;; esac; t=$(mktemp -d /opt/.rtb-node-tmp.XXXXXXXX) || exit 1; trap "rm -rf -- $t" EXIT; curl -fsSL --retry 3 "$b/SHASUMS256.txt" -o "$t/S" && f=$(grep -o "node-v[0-9.]*-linux-$a\.tar\.xz" "$t/S" | head -n1) && [ -n "$f" ] && curl -fsSL --retry 3 "$b/$f" -o "$t/$f" && (cd "$t" && grep "  $f\$" S | sha256sum -c - >/dev/null) && mkdir "$t/n" && tar -xJf "$t/$f" -C "$t/n" --strip-components=1 && "$t/n/bin/node" -v >/dev/null && mv -T "$t/n" "$rtb_d" && echo "rtb: installed Node $("$rtb_d/bin/node" -v) at $rtb_d (cached)" >&2 ) 9>/opt/.rtb-node.lock; }; rtb_nv='"'$RTB_NODE_MAJOR'"'; [ -n "$rtb_nv" ] || rtb_nv=$(tr -d " \tv\r\n" < .nvmrc 2>/dev/null); case "$rtb_nv" in ""|*[!0-9.]*) echo "rtb: no numeric .nvmrc here; using Node 20" >&2; rtb_nv=20;; esac; rtb_node_ensure "$rtb_nv" || echo "rtb: Node $rtb_nv install FAILED" >&2'
# CI's vitest worker cap (the cx33 profile sets VITEST_MAX_FORKS=2). Vitest 4 removed poolOptions ("Unknown option
# --poolOptions", #11679): 4.x gets --maxWorkers (listed by the 4.1.12 `vitest --help` on the box), 3.x keeps
# --poolOptions.forks.maxForks. A caller-supplied maxWorkers/maxForks/--pool flag is left alone. Defined AFTER the
# profile is sourced, so it replaces the old wrapper still baked into existing boxes' /etc/rtb-box-profile.
RTB_VITEST_CAP='npx() { if [ "${1:-}" = vitest ] && [ -n "${VITEST_MAX_FORKS:-}" ]; then case " $* " in *maxForks*|*maxWorkers*|*" --pool"*) ;; *) rtb_vv=$(cat node_modules/vitest/package.json /work/heydonna-app/node_modules/vitest/package.json 2>/dev/null | grep -m1 -o "\"version\": *\"[0-9]*" | tr -dc 0-9); if [ "${rtb_vv:-0}" -ge 4 ]; then set -- "$@" "--maxWorkers=$VITEST_MAX_FORKS"; else set -- "$@" "--poolOptions.forks.maxForks=$VITEST_MAX_FORKS"; fi;; esac; fi; command npx "$@"; }'
# Test-pool heaps are capped at 4096 MiB; an explicit positive integer force override bypasses the cap.
# Browser and ephemeral boxes retain their profile/default heap. The override is forwarded from the caller.
RTB_NODE_HEAP_MB_FORCE="${RTB_NODE_HEAP_MB_FORCE:-}"
[[ -z "$RTB_NODE_HEAP_MB_FORCE" || "$RTB_NODE_HEAP_MB_FORCE" =~ ^[1-9][0-9]{0,5}$ ]] || { echo 'RTB_NODE_HEAP_MB_FORCE must be a positive integer in MiB' >&2; exit 2; }
RTB_HEAP_SEL='rtb_heap=${RTB_NODE_HEAP_MB:-12288}; case "$rtb_heap" in ""|*[!0-9]*) echo "rtb: invalid profile heap" >&2; false;; *) true;; esac && { if [ -n "$rtb_force" ]; then rtb_heap=$rtb_force; else case "$(hostname)" in rtb-tpool-*) [ "$rtb_heap" -le 4096 ] || rtb_heap=4096;; esac; fi; echo "rtb: node_heap_mb=$rtb_heap" >&2; }'
# Borrowed cx43 box running a TEST lease (Rajiv C0ALZJHGE49 thread 1793983769.601799, ts 1793984609.236429): the
# commands get the cx33 test-pool CI profile (vitest 2 workers; heap 4096 = the tpool cap applied by RTB_HEAP_SEL) as a
# per-command overlay AFTER the box's own profile. Nothing is written to the browser box's /etc.
BORROW_PROFILE='RTB_NODE_HEAP_MB=4096; export VITEST_MAX_FORKS=2; echo "rtb: borrowed browser box: cx33 test profile overlay" >&2;'
RTB_BORROW_PROFILE=""
# One group preserves callers' `cd X && $BOXPATH && cmd` chains.
boxpath_set() {
BOXPATH="{ { [ -r /etc/rtb-box-profile ] && . /etc/rtb-box-profile; true; }; ${RTB_BORROW_PROFILE} rtb_force='$RTB_NODE_HEAP_MB_FORCE'; $RTB_NODE_SEL; $RTB_VITEST_CAP; $RTB_HEAP_SEL && export PATH=\"/opt/hd-python-venv/bin:/tmp/hd-python-venv/bin:/opt/rtb-node-\$rtb_nv/bin:\${RTB_MODAL_SHIM_DIR:+\$RTB_MODAL_SHIM_DIR:}\$HOME/.bun/bin:/home/runner/.bun/bin:/usr/local/bin:\$PATH\" CI=true NODE_OPTIONS=--max-old-space-size=\$rtb_heap SETUP_BUN_UPSTREAM_DIR=/opt/rtb-bun-proof/upstream SETUP_BUN_NODE=/opt/rtb-bun-proof/node/bin/node && { rtb_node_path=\"/opt/rtb-node-\$rtb_nv/bin/node\"; if [ -x \"\$rtb_node_path\" ]; then rtb_node_rc=0; else rtb_node_rc=1; fi; echo \"rtb: node_check rc=\$rtb_node_rc path=\$rtb_node_path\" >&2; [ \"\$rtb_node_rc\" -eq 0 ]; }; }"
}
boxpath_set

die() { echo "remote-test-box: $*" >&2; exit 1; }
log() { echo "[rtb $(date +%H:%M:%S)] $*" >&2; }
rtb_provider_receipt() {  # UTC provider audit; append-only TSV, values sanitized to one line.
  local requested="$1" provider="$2" owner="$3" head="$4" fallback="$5" outcome="$6" safe
  safe() { printf '%s' "$1" | tr '\t\r\n' '___'; }
  mkdir -p "$HOME/.claude/logs" 2>/dev/null || return 1
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$provider" "$requested" "$(safe "$owner")" "$(safe "$head")" "$(safe "$fallback")" "$(safe "$outcome")" >> "$HOME/.claude/logs/rtb-provider.log"
}
command -v hcloud >/dev/null || die "hcloud not installed"

ttl_seconds() { case "$1" in *m) echo $(( ${1%m} * 60 ));; *h) echo $(( ${1%h} * 3600 ));; *s) echo "${1%s}";; *) echo "$1";; esac; }
label_safe() { printf '%s' "$1" | tr -c 'A-Za-z0-9_.-' '_' | cut -c1-60; }
# Rate-limit discipline (2026-10-28): the hcloud token (5,000 req/h) is shared with the CI autoscaler.
# - hc: every hcloud call goes through it; on 429/rate_limit_exceeded it backs off 60s -> 120s -> ... cap 600s, never tight-retries.
#   (hcloud CLI does not expose the RateLimit-Reset header, so the documented 60s floor is used.)
# - box IP resolved once (exponential backoff) and cached in $RTB_STATE/<box>.ip; readiness loops never call the API.
# - server inventory cached 60s in $RTB_STATE/inventory.json; `list` serves from it and no longer runs reap.
RTB_STATE="${RTB_STATE:-$HOME/.cache/rtb-state}"; mkdir -p "$RTB_STATE" 2>/dev/null && chmod 700 "$RTB_STATE" 2>/dev/null
INV_TTL="${RTB_INV_TTL:-60}"
pool_kind_set "${RTB_POOL_KIND:-browser}"
dbg() { [ -n "${RTB_DEBUG:-}" ] && echo "[rtb-debug $(date +%H:%M:%S)] $*" >&2; return 0; }
# ---------------- CI-RUNNER LENDING consumer + fence (CTO REVISE C0ALZJHGE49 ts 1796487814.364179; Rajiv D0BPG55FG72 ts 1796485778.186999) ----------------
# OFF by default: while ~/.claude/state/ci-rtb-lend.off exists (or no $LENT_STATE/lent/*.json record exists) lent_active fails and
# NOTHING below grants a box. The FENCE is unconditional: rtb never rebuilds, resets, quarantines, shuts down or deletes a CI runner
# (name hd-ci-*) or any box with a lent record. The lender (ci-rtb-lend.sh) alone returns a box to CI. Pre-edit backup: remote-test-box.sh.bak-20261205-lend.
# A granted box is addressed by the alias rtb-lent-<runner>-<6 digits>: it behaves like an ephemeral box for run/sync/push (FENCE_GEN=0, plain ssh,
# per-grant pinned host key), `down` ends the grant (kills /work processes, wipes the checkout and deploy key, clears /work/.busy) and never deletes.
LENT_STATE="${CI_RTB_LEND_STATE:-$HOME/.claude/state/ci-rtb-lend}"
LENT_KILL="${CI_RTB_LEND_KILL:-$HOME/.claude/state/ci-rtb-lend.off}"
LENT_MIN_LEFT="${RTB_LENT_MIN_LEFT_S:-900}"   # grant only when at least this much of the lend TTL remains
lent_active() { [ ! -e "$LENT_KILL" ] && compgen -G "$LENT_STATE/lent/*.json" >/dev/null; }
lent_base() { local n="${1:-}"; n="${n#rtb-lent-}"; printf '%s\n' "${n%-[0-9][0-9][0-9][0-9][0-9][0-9]}"; }
lent_is_alias() { [[ "${1:-}" =~ ^rtb-lent-hd-ci-[a-z0-9-]+-[0-9]{6}$ ]]; }
lent_fence_name() {  # $1 server name or lent alias; 0 = may be acted on, 1 = REFUSED (CI runner or lent record)
  local n; n=$(lent_base "${1:-}")
  if [[ "$n" =~ ^hd-ci- ]] || [ -e "$LENT_STATE/lent/$n.json" ] || [ -e "$LENT_STATE/lent/${1:-}.json" ]; then
    echo "LENT_FENCE: refusing to rebuild/reset/quarantine/delete '$1': CI runner (hd-ci-*) or lent record; only ci-rtb-lend.sh returns it" >&2; return 1
  fi
  return 0
}
lent_fence_args() {  # first positional arg of a destructive hcloud server call: a name, or a numeric id resolved to its name
  local a="${1:-}" nm; [ -n "$a" ] || return 0
  if [[ "$a" =~ ^[0-9]+$ ]]; then
    nm=$(hcloud server describe "$a" -o 'format={{.Name}}' 2>/dev/null) \
      || { compgen -G "$LENT_STATE/lent/*.json" >/dev/null && { echo "LENT_FENCE: cannot resolve server id $a while boxes are lent; refusing" >&2; return 1; }; return 0; }
    lent_fence_name "$nm"
  else lent_fence_name "$a"; fi
}
# lent_grant OWNER -> prints the alias. Claims ONE state=lent record (atomic mkdir), marks /work/.busy BEFORE the caller leaves the queue,
# so the lender's idle rule cannot release it between grant and use.
lent_grant() {
  local f n ip dl st la now alias claim hk; now=$(date +%s)
  for f in "$LENT_STATE"/lent/*.json; do
    [ -s "$f" ] || continue
    read -r n ip dl st la <<<"$(python3 -I -c 'import json,sys;d=json.load(open(sys.argv[1]));print(d.get("name","-"),d.get("ip","-"),d.get("deadline",0),d.get("state","-"),d.get("lent_at",0))' "$f" 2>/dev/null)"
    [[ "${n:-}" =~ ^hd-ci-plain-[0-9]+$ ]] && [[ "${ip:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && [ "${st:-}" = lent ] \
      && [[ "${dl:-}" =~ ^[0-9]+$ ]] && [ $((dl - now)) -ge "$LENT_MIN_LEFT" ] || continue
    claim="$LENT_STATE/grants/$n.d"; mkdir -p "$LENT_STATE/grants" || continue
    # A claim whose lend generation (lent_at) differs from the live record belongs to an earlier lend the lender already ended: drop it.
    if [ -d "$claim" ] && [ "$(cat "$claim/lent_at" 2>/dev/null)" != "$la" ]; then /bin/rm -rf "$claim"; fi
    mkdir "$claim" 2>/dev/null || continue
    printf '%s\n' "$la" >"$claim/lent_at"
    alias="rtb-lent-$n-$(printf '%06d' $(( (RANDOM * 32768 + RANDOM) % 1000000 )))"
    printf '%s\n' "$1" >"$claim/owner"; printf '%s\n' "$alias" >"$claim/alias"; printf '%s\n' "$n" >"$claim/name"
    printf '%s\n' "$ip" >"$(ip_cache "$alias")"
    hk=$(ssh-keyscan -T 10 -t ed25519 "$ip" 2>/dev/null | grep ' ssh-ed25519 ' | head -n 1)   # per-grant pin (the lender trusts the same reused-IP hosts on first contact)
    if [ -n "$hk" ] && printf '%s\n' "$hk" | write_box_pin "$alias" \
       && rssh "$alias" 'test -e /work/.lent && touch /work/.busy' >/dev/null 2>&1; then
      log "lent box $n granted to owner=$1 as $alias"; echo "$alias"; return 0
    fi
    log "lent box $n: grant verification failed; releasing the claim (box stays with the lender)"; lent_forget "$alias"; continue
  done
  return 1
}
lent_forget() {  # local state only: claim, pin, ip cache
  local n; n=$(lent_base "$1"); /bin/rm -rf "$LENT_STATE/grants/$n.d" "$(ip_cache "$1")"; cleanup_box_pin "$1" >/dev/null 2>&1 || true
}
lent_record_field() { python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2],""))' "$LENT_STATE/lent/$(lent_base "$1").json" "$2" 2>/dev/null; }
# A grant is valid only while: this alias owns the claim, the claim is for the SAME lend generation (lent_at) as the live record, and the lender still has the box state=lent.
lent_grant_ok() { local c; c="$LENT_STATE/grants/$(lent_base "$1").d"
  [ -s "$c/alias" ] && [ "$(cat "$c/alias")" = "$1" ] && [ "$(lent_record_field "$1" state)" = lent ] && [ "$(cat "$c/lent_at" 2>/dev/null)" = "$(lent_record_field "$1" lent_at)" ]; }
lent_down() {  # $1 alias. Ends the grant; wipes only what rtb put on the box; never touches the runner service or the server.
  local a="$1" ip
  if lent_grant_ok "$a" && ip=$(cat "$(ip_cache "$a")" 2>/dev/null) && [ -n "$ip" ]; then
    rssh "$a" 'for p in /proc/[0-9]*; do c=$(readlink $p/cwd 2>/dev/null); case "$c" in /work/*) kill -9 ${p#/proc/} 2>/dev/null;; esac; done; rm -rf /work/heydonna-app /work/master-of-panes /dev/shm/rtb_key; git config --global --unset core.sshCommand; rm -f /work/.busy; true' >/dev/null 2>&1 \
      || log "lent box $a: remote cleanup not confirmed (the lender wipes /work on release)"
  else log "lent box $a: lender already took it back (or no grant); nothing to clean on the box"; fi
  lent_forget "$a"; echo "RTB_DOWN_RELEASED lent=$a (runner box returned to the lender, not deleted)" >&2
}
lent_up() {  # $1 alias $2 owner $3 branch $4 head $5 exp: same bootstrap the ephemeral path runs (clone, deps, venv) under /work
  local name="$1" owner="$2" branch="$3" head="$4" exp="$5" got ip
  lent_fail() { lent_down "$name" >/dev/null 2>&1; die "$1 (lent box released)"; }
  ip=$(box_ip "$name") || lent_fail "no ip for lent box"
  log "lent box $name: bootstrap (clone, deps, venv) owner=$owner"
  mint_token_to_box "$name" || lent_fail "token delivery failed"
  local pin=""; [ -n "$head" ] && pin="git cat-file -e $head 2>/dev/null || git fetch -q origin $head; git checkout -q -B '$branch' $head;"
  rssh "$name" "set -e; rm -rf $WORKDIR; git clone -q git@github.com:$REPO.git $WORKDIR; cd $WORKDIR; git fetch -q origin '$branch'; git checkout -q -B '$branch' FETCH_HEAD; $pin \
    git config user.name 'HeyDonna Remote Test Box'; git config user.email 'remote-test-box@heydonna.law'; echo '$branch' > /root/.rtb-branch" || lent_fail "clone failed"
  lease_deps_cmd | rssh "$name" "cd $WORKDIR && bash -s" || lent_fail "dep install failed"
  py_setup_cmd | rssh "$name" "bash -s" || lent_fail "python venv setup failed"
  got=$(rssh "$name" "git -C $WORKDIR rev-parse HEAD") || got=''
  [[ "$got" =~ ^[0-9a-f]{40}$ ]] && { [ -z "$head" ] || [ "$got" = "$head" ]; } || lent_fail "exact-head checkout failed on lent box (wanted $head)"
  mux_on "$name"; rtb_wait_state LEASED
  { rtb_up_output "$name" ci-lent "$ip" "$branch" "$got" "$exp"; }   # braces: tests/test_remote_test_box_mac.py greps the FIRST line starting with rtb_up_output "$name" (the Hetzner emitter)
}
hc() {
  local out err rc wait=60 tries=0 ef
  case "${1:-} ${2:-}" in  # the fence covers EVERY destructive provider call (reap, pool reset/rebuild/replace, quarantine terminate, down)
    "server delete"|"server rebuild"|"server shutdown"|"server poweroff"|"server reset"|"server reboot"|"server create-image"|"server change-type"|"server disable-protection"|"server enable-rescue"|"server reset-password")
      lent_fence_args "${3:-}" || return 97;;
  esac
  ef=$(mktemp "${TMPDIR:-/tmp}/rtb-hc.XXXXXX")
  while :; do
    dbg "API CALL: hcloud $1 $2"
    out=$(hcloud "$@" 2>"$ef"); rc=$?
    if [ $rc -ne 0 ] && grep -qiE 'rate.?limit|429' "$ef"; then
      tries=$((tries+1)); [ $tries -gt "${RTB_RL_MAX_TRIES:-5}" ] && { cat "$ef" >&2; /bin/rm -f "$ef"; return $rc; }
      log "hcloud rate-limited; backing off ${wait}s (attempt $tries)"; sleep "$wait"
      wait=$((wait*2)); [ $wait -gt 600 ] && wait=600; continue
    fi
    [ $rc -ne 0 ] && cat "$ef" >&2; /bin/rm -f "$ef"; printf '%s' "$out"; [ -n "$out" ] && echo; return $rc
  done
}
ip_cache() { printf '%s/%s.ip\n' "$RTB_STATE" "$1"; }
inv_invalidate() { /bin/rm -f "$RTB_STATE/inventory.json"; }
# inventory: role-labelled server list JSON, served from cache when younger than INV_TTL seconds.
inventory() {
  local f="$RTB_STATE/inventory.json" age
  if [ -s "$f" ]; then age=$(( $(date +%s) - $(date -r "$f" +%s) ))
    [ "$age" -lt "$INV_TTL" ] && { dbg "inventory CACHE HIT age=${age}s (no API call)"; cat "$f"; return 0; }; fi
  local j; j=$(hc server list -l "role=$ROLE" -o json) || return 1
  printf '%s\n' "$j" > "$f.tmp" && mv "$f.tmp" "$f"; printf '%s\n' "$j"
}
# owner_inv_file OWNER -> path of a fresh file listing this owner's provider server names, or "-" when unknown.
owner_inv_file() {
  local f="$POOL_DIR/.inv-$$-$RANDOM"
  inv_invalidate
  inventory 2>/dev/null | python3 -c 'import json,sys
o=sys.argv[1]; print("\n".join(s["name"] for s in json.load(sys.stdin) if s["labels"].get("owner")==o))' "$(label_safe "$1")" >"$f" 2>/dev/null \
    && { echo "$f"; return 0; }
  /bin/rm -f "$f"; echo -
}
# Cached IP first; otherwise resolve with exponential backoff (2,4,8,16,32s) and cache it.
box_ip() {
  local c _o d=2 _i; c=$(ip_cache "$1")
  [ -s "$c" ] && { dbg "ip CACHE HIT $1"; cat "$c"; return 0; }
  for _i in 1 2 3 4 5 6; do
    _o=$(hc server ip "$1" 2>/dev/null)
    [[ "$_o" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && { printf '%s\n' "$_o" > "$c"; echo "$_o"; return 0; }
    [ $_i -lt 6 ] && sleep $d; d=$((d*2))
  done; return 1; }
box_known_hosts() {
  [[ "$1" =~ ^rtbv?-[a-z0-9-]+-[0-9]{6}$ ]] || die "invalid box name '$1'"
  printf '%s/%s\n' "$KNOWN_HOSTS_DIR" "$1"
}
RTB_MUX_DIR="$HOME/.cache/rtb-cm"
box_ssh_options() {
  local known; known=$(box_known_hosts "$1") || return 1
  [ -f "$known" ] && [ -s "$known" ] && [ ! -L "$known" ] || die "box '$1' predates host-key pinning or its pin is missing ($known); recreate the box; refusing unverified SSH"
  SSHO=(-o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$known"
    -o GlobalKnownHostsFile=/dev/null -o HostKeyAlgorithms=ssh-ed25519 -o UpdateHostKeys=no
    -o LogLevel=ERROR -o ConnectTimeout=10 -o ServerAliveInterval=30 -i "$KEY")
  # Only boxes whose `up` ran after the 2026-10-30 deploy carry the marker: in-flight boxes keep plain SSH.
  if [ "${RTB_SSH_MUX:-1}" = 1 ] && [ -f "$RTB_MUX_DIR/$1.on" ]; then
    SSHO+=(-o ControlMaster=auto -o "ControlPath=$RTB_MUX_DIR/%C" -o ControlPersist=300 -o ServerAliveCountMax=3)
  fi
}
# Close this box's SSH master (down/teardown); harmless when none exists.
mux_on() { mkdir -p "$RTB_MUX_DIR" 2>/dev/null && chmod 700 "$RTB_MUX_DIR" 2>/dev/null && : >"$RTB_MUX_DIR/$1.on"; return 0; }
mux_close() { local ip; [ -f "$RTB_MUX_DIR/$1.on" ] || return 0
  if box_ssh_options "$1" 2>/dev/null && ip=$(cat "$(ip_cache "$1")" 2>/dev/null) && [ -n "$ip" ]; then
    ssh ${SSHO[@]+"${SSHO[@]}"} -O exit "root@$ip" >/dev/null 2>&1 || true; fi
  /bin/rm -f "$RTB_MUX_DIR/$1.on"; }
write_box_pin() {
  local known; known=$(box_known_hosts "$1") || return 1
  mkdir -p "$KNOWN_HOSTS_DIR" && chmod 700 "$KNOWN_HOSTS_DIR" || return 1
  (umask 077; set -o noclobber; cat > "$known") || return 1
  ssh-keygen -l -f "$known" >/dev/null 2>&1 || die "invalid host-key pin for '$1'"
}
cleanup_box_pin() {
  local known; known=$(box_known_hosts "$1") || return 1
  # Generated pin for a provider-confirmed destroyed box; never retain it in Trash.
  [ "$KNOWN_HOSTS_DIR" = /Users/rajiv/.cache/rtb-known-hosts ] && [ ! -L "$KNOWN_HOSTS_DIR" ] && [ ! -L "$known" ] || return 1
  if [ -f "$known" ]; then /bin/rm -f -- "$known"; fi
}
rssh() { local ip; box_ssh_options "$1" || return 1; ip=$(box_ip "$1") || true; [ -n "$ip" ] || die "box '$1' not found"; shift; ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" "$@"; }
# frssh BOX CMDSTRING: one remote command string, generation-fenced on pool leases (plain on ephemeral boxes).
frssh() { local b="$1"; shift; tracked_rssh "$b" "$*"; }

# Deliver the repo deploy key to the box's RAM disk (/dev/shm, mode 600; gone on destroy/reboot).
mint_token_to_box() {
  local box="$1" ip; box_ssh_options "$box" || return 1; ip=$(box_ip "$box") || true; [ -n "$ip" ] || die "box '$box' not found"
  [ -r "$DEPLOY_KEY" ] || die "missing $DEPLOY_KEY"
  ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" "$(fence_wrap 'umask 077; cat > /dev/shm/rtb_key; git config --global core.sshCommand "ssh -i /dev/shm/rtb_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"')" < "$DEPLOY_KEY" \
    || die "deploy key delivery failed"
}


# ---------------- WARM POOL (Rajiv C0ALZJHGE49 thread 1793248804.396899, ts 1793251100.467189) ----------------
# Fencing + preemption (CTO REVISE ts 1793256903.736229; Rajiv D0AMF0XE6TS thread 1793254511.567489, ts 1793257335.683759):
# - Every pool command (run, run-file, sync, push, redgreen) carries the lease GENERATION to the box. The box-side
#   rtb-exec checks /var/lib/rtb/gen under a flock and starts the command in a transient scope rtb.slice/rtb-g<G>-*.scope
#   (accounted work). A stale/preempted/expired lease gets RTB_FENCED (exit 75) and never starts. Bare pool names are refused.
# - Expiry never resets: an expired lease is fenced (X<G>) and quarantined; it is reset only when its work has provably
#   stopped (no live rtb-g<G> scope) or its owner releases it.
# - Base priority (explicit or derived) may preempt only a strictly lower tier via fenced release.
#   Queue aging never changes that base priority or authorizes preemption/burst.
# - No ephemeral fallback unless --allow-ephemeral is passed deliberately (logged). QA lanes (qa-*, RTB_QA_HEAD) are not
#   on the pool yet (pending CTO acceptance of these fences) and keep their ephemeral path.
# Internal protocol capability: already-running pre-v2 wrappers keep their old queue results.
lease() { LC_ALL=C RTB_QUEUE_V2=1 python3 -I "$LEASE" "$@"; }   # LC_ALL=C: pgrep/ps scans must not abort on non-UTF-8 argv (20261204-browser)
# P0 preemption fence (CTO C0ALZJHGE49 thread 1795441441.525659, ts 1795441848.817099): a proxy lane that proxy-preempt.py has fenced may not START a box or
# a lease. Only proxy-fence.py's exact rc 75 refuses; a missing script or any other result passes (fail open).
# One progress line for wait-terminal.py. No-op unless the caller exported RTB_WAIT_RUN_ID and RTB_WAIT_RECEIPT.
# The receipt path is a regular file the caller owns; a symlink or an odd path is refused and nothing is written.
rtb_wait_state() { # $1 STARTED|QUEUED|PREEMPTED|LEASED|RUNNING
  local st="${1:-}"
  case "$st" in STARTED|QUEUED|PREEMPTED|LEASED|RUNNING) ;; *) return 0;; esac
  [ -n "${RTB_WAIT_RUN_ID:-}" ] && [ -n "${RTB_WAIT_RECEIPT:-}" ] || return 0
  RTB_WAIT_STATE="$st" python3 -I - <<'PY' || return 0
import os, re, sys
run_id = os.environ.get("RTB_WAIT_RUN_ID", "")
dest = os.environ.get("RTB_WAIT_RECEIPT", "")
state = os.environ.get("RTB_WAIT_STATE", "")
if state not in {"STARTED", "QUEUED", "PREEMPTED", "LEASED", "RUNNING"}:
    sys.exit(0)
if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", run_id):
    sys.exit(0)
if not re.fullmatch(r"/[A-Za-z0-9._/-]{1,400}\.receipt", dest) or ".." in dest.split("/"):
    sys.exit(0)
parent = os.path.dirname(dest)
# macOS: /tmp and /var are system symlinks into /private (#16138). Resolve only those exact parents; any other symlinked parent is still refused.
if parent in ("/tmp", "/var") and os.path.islink(parent):
    parent = os.path.realpath(parent)
    dest = os.path.join(parent, os.path.basename(dest))
if not os.path.isdir(parent) or os.path.islink(parent):
    sys.exit(0)
flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
try:
    fd = os.open(dest, flags, 0o644)
except OSError:
    sys.exit(0)
try:
    os.write(fd, f"STATE run_id={run_id} state={state}\n".encode())
finally:
    os.close(fd)
PY
}
# One BOUND line on the receipt when a fenced remote job starts. Carries the box/lease id and the remote job id so a
# waiter can classify ALIVE_REMOTE / ORPHANED / UNKNOWN with a read-only remote check. No-op without both
# RTB_WAIT_RUN_ID and RTB_WAIT_RECEIPT set.
rtb_wait_bound() { # $1 alias $2 gen $3 job
  [ -n "${RTB_WAIT_RUN_ID:-}" ] && [ -n "${RTB_WAIT_RECEIPT:-}" ] || return 0
  RTB_WAIT_ALIAS="$1" RTB_WAIT_GEN="$2" RTB_WAIT_JOB="$3" python3 -I - <<'PY' || return 0
import os, re, sys
run_id = os.environ.get("RTB_WAIT_RUN_ID", "")
dest = os.environ.get("RTB_WAIT_RECEIPT", "")
alias = os.environ.get("RTB_WAIT_ALIAS", "")
gen = os.environ.get("RTB_WAIT_GEN", "")
job = os.environ.get("RTB_WAIT_JOB", "")
if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", run_id):
    sys.exit(0)
if not re.fullmatch(r"/[A-Za-z0-9._/-]{1,400}\.receipt", dest) or ".." in dest.split("/"):
    sys.exit(0)
if not re.fullmatch(r"rtbl-[0-9a-f]{16}-[0-9]{6}", alias):
    sys.exit(0)
if not re.fullmatch(r"[1-9][0-9]*", gen):
    sys.exit(0)
if not re.fullmatch(r"[0-9a-f]{24}", job):
    sys.exit(0)
parent = os.path.dirname(dest)
if parent in ("/tmp", "/var") and os.path.islink(parent):
    parent = os.path.realpath(parent)
    dest = os.path.join(parent, os.path.basename(dest))
if not os.path.isdir(parent) or os.path.islink(parent):
    sys.exit(0)
flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
try:
    fd = os.open(dest, flags, 0o644)
except OSError:
    sys.exit(0)
try:
    os.write(fd, f"BOUND run_id={run_id} box={alias} gen={gen} job={job}\n".encode())
finally:
    os.close(fd)
PY
}
fence_gate() { local f="$HOME/.claude/scripts/proxy-fence.py" rc=0; [ -r "$f" ] || return 0; python3 -I "$f" check --effect "${1:-lease}" || rc=$?; [ "$rc" != 75 ] || { rtb_wait_state PREEMPTED; exit 75; }; return 0; }
EX_PREEMPTED=75
FENCE_GEN=0; FENCE_ALIAS=""; POOL_REAL=""
# rtbl-<leaseid>-<HHMMSS> alias -> real box + generation. Exit codes: 0 live, 2 preempted/released (notice), 3 expired.
resolve_lease() {  # $1 alias; sets POOL_REAL FENCE_GEN FENCE_ALIAS
  local out rc
  out=$(lease resolve2 "$1"); rc=$?
  case $rc in
    0) read -r POOL_REAL FENCE_GEN _ <<<"$out"; FENCE_ALIAS="$1"; return 0;;
    2) rtb_wait_state PREEMPTED
       echo "RTB_PREEMPTED ${out:-{\"alias\":\"$1\",\"event\":\"released\"}}" >&2
       echo "remote-test-box: lease $1 was preempted or released; rerun \`up\` (it queues) and resume - do not report a failure" >&2
       exit $EX_PREEMPTED;;
    3) die "lease $1 EXPIRED (quarantined; new commands refused). \`down $1\` releases it; then \`up\` again";;
    *) die "pool lease '$1' is unknown or released; run \`up\` again";;
  esac
}
# After a failed pool command: if the lease was preempted meanwhile, surface it as EX_PREEMPTED (requeue, not a failure).
post_fence_check() {  # $1 rc
  [ "$1" = 0 ] || [ -z "$FENCE_ALIAS" ] && return "$1"
  local out
  out=$(lease resolve2 "$FENCE_ALIAS"); case $? in
    0) [ "$1" = $EX_PREEMPTED ] && echo "RTB_FENCED (box generation moved; lease $FENCE_ALIAS)" >&2;;
    2) rtb_wait_state PREEMPTED; echo "RTB_PREEMPTED $out" >&2; return $EX_PREEMPTED;;
    3) echo "RTB_EXPIRED lease $FENCE_ALIAS expired during the command" >&2;;
  esac
  return "$1"
}
# Remote command wrapper: fenced leases run through rtb-exec (stdin/stdout pass through the scope).
fence_wrap() {  # $1 remote command string
  if [ "${FENCE_GEN:-0}" -gt 0 ] 2>/dev/null; then printf '/usr/local/sbin/rtb-exec %s bash -c %q' "$FENCE_GEN" "$1"
  else printf '%s' "$1"; fi
}
# Read-only, authenticated remote identity probes. Discovery failure is UNKNOWN, never zero.
job_probe_script() {
  cat <<'JOBPROBEEOF'
import fcntl, json, os, pathlib, re, sys
root = pathlib.Path('/var/lib/rtb')
cgroups = pathlib.Path('/sys/fs/cgroup')
proc = pathlib.Path('/proc')
gen, job = sys.argv[1:3]
try:
    assert re.fullmatch(r'[1-9][0-9]*', gen)
    with (root / 'fence.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        assert (root / 'gen').read_text().strip() == gen
        base = cgroups / 'rtb.slice'
        scopes = [p for p in base.iterdir() if p.name.startswith('rtb-g' + gen + '-') and p.name.endswith('.scope')]
        assert scopes, 'missing process scope'
        identities = {str(p.relative_to(cgroups)): (p / 'cgroup.procs').read_text().split() for p in scopes}
        if job == '-':
            assert all(x.isdigit() for v in identities.values() for x in v)
            print(('BUSY' if any(identities.values()) else 'IDLE') + ' ' + gen)
        else:
            assert re.fullmatch(r'[0-9a-f]{24}', job)
            saved = json.loads((root / 'jobs' / (job + '.json')).read_text())
            boot = (proc / 'sys/kernel/random/boot_id').read_text().strip()
            pid = str(saved['pid'])
            stat = (proc / pid / 'stat').read_text().rsplit(')', 1)[1].split()
            start = stat[19]
            scope = next(x.split(':', 2)[2] for x in (proc / pid / 'cgroup').read_text().splitlines() if x.startswith('0::'))
            assert saved == {'pid': int(pid), 'start': start, 'boot': boot, 'gen': gen}
            assert pid in identities.get(scope.lstrip('/'), [])
            print(json.dumps(dict(saved, job=job, scope=scope), sort_keys=True))
except Exception:
    print('UNKNOWN process identity/scope unreadable or reused')
    sys.exit(1)
JOBPROBEEOF
}

# Read-only whole-box job probe for `job-busy`: counts processes in every rtb.slice scope. Discovery failure is UNKNOWN, never zero.
job_busy_script() {
  cat <<'JOBBUSYEOF'
import json, os, pathlib, re, sys, time
try:
    root = pathlib.Path('/sys/fs/cgroup')
    base = root / 'rtb.slice'
    assert (root / 'cgroup.controllers').is_file()  # cgroup v2 is mounted; systemd drops an empty slice, so absent = no scope
    scopes = [p for p in base.iterdir() if p.name.endswith('.scope')] if base.is_dir() else []
    n = 0
    comms = set()
    oldest = 0
    for p in scopes:
        pids = (p / 'cgroup.procs').read_text().split()
        assert all(x.isdigit() for x in pids)
        n += len(pids)
        for x in pids:
            try:
                st = pathlib.Path('/proc/' + x + '/stat').read_text().rsplit(')', 1)[1].split()
                up = float(pathlib.Path('/proc/uptime').read_text().split()[0])
                oldest = max(oldest, int(up - int(st[19]) / os.sysconf('SC_CLK_TCK')))
            except (OSError, ValueError, IndexError):
                pass
            try:
                comms.add(re.sub(r'[^A-Za-z0-9_.-]', '?', pathlib.Path('/proc/' + x + '/comm').read_text().strip())[:16])
            except OSError:
                comms.add('gone')
    try:
        gen = pathlib.Path('/var/lib/rtb/gen').read_text().strip()
    except OSError:
        gen = '0'
    gen = gen if re.fullmatch(r'[A-Za-z0-9_-]{1,32}', gen) else '?'  # fence tokens look like F<n> / R<n>; context only, never a decision
    # This annotation is advisory to owner-dead only; job-busy remains BUSY to every other caller.
    orphan = False
    if n and len(sys.argv) == 2 and gen == sys.argv[1]:
        try:
            assert all(p.name.startswith('rtb-g' + gen + '-') for p in scopes)
            jobs = pathlib.Path('/var/lib/rtb/jobs')
            records = [json.loads(p.read_text()) for p in jobs.glob('*.json')]
            records = [r for r in records if str(r['gen']) == gen]
            assert records
            for r in records:
                pid = str(int(r['pid']))
                assert not pathlib.Path('/proc', pid).exists()
            def sample():
                result = {}
                for scope in scopes:
                    for pid in (scope / 'cgroup.procs').read_text().split():
                        assert pid.isdigit()
                        proc = pathlib.Path('/proc', pid)
                        argv = proc.joinpath('cmdline').read_bytes().split(b'\0')
                        args = [a.decode('utf-8') for a in argv if a]
                        assert args and (any(re.fullmatch(r'next-server(?: \(.*\))?', a) for a in args)
                                         or any(re.search(r'(?:^|/)next$', a) and i + 1 < len(args) and args[i + 1] == 'dev' for i, a in enumerate(args)))
                        stat = proc.joinpath('stat').read_text().rsplit(')', 1)[1].split()
                        result[pid] = (stat[19], int(stat[11]) + int(stat[12]))
                assert result
                return result
            first = sample()
            time.sleep(2)
            orphan = first == sample()
        except Exception:
            orphan = False
    print(('BUSY ' if n else 'IDLE ') + str(n) + ' box_gen=' + gen + ' scopes=' + str(len(scopes)) + ' comms=' + (','.join(sorted(comms)[:6]) or '-') + ' oldest_s=' + str(oldest) + (' orphan_dev_server' if orphan else ''))
except Exception as e:
    print('UNKNOWN cgroup scopes unreadable ' + type(e).__name__ + ' line=' + str(e.__traceback__.tb_lineno))
    sys.exit(1)
JOBBUSYEOF
}

cmd_keepalive() {  # ALIAS GEN OWNER JOB -- never resolve2 (which would refresh the idle clock before proof)
  local alias="${1:?alias}" g="${2:?gen}" owner="${3:?owner}" job="${4:?job}" info b actual actual_owner proof
  [[ "$job" =~ ^[0-9a-f]{24}$ ]] || return 2
  info=$(lease identity "$alias") || return 1
  read -r b actual actual_owner <<<"$info"
  [ "$actual" = "$g" ] && [ "$actual_owner" = "$owner" ] || return 1
  proof=$(job_probe_script | pssh "$b" "python3 -I - '$g' '$job'") || { log "KEEPALIVE_UNKNOWN $alias: remote identity unavailable"; return 1; }
  lease keepalive "$alias" "$g" "$owner" "$proof"
}

tracked_rssh() (  # BOX REMOTE_COMMAND [extra SSH options]; stdin/stdout remain attached to the foreground job
  local b="$1" command="$2"; shift 2
  local ip info actual owner g="${FENCE_GEN:-0}" alias="${FENCE_ALIAS:-}" job watcher="" rc body
  local transport=(ssh)
  if [ -n "${RTB_FETCH_TIMEOUT_SECONDS:-}" ]; then
    transport=(timeout --kill-after=5 "$RTB_FETCH_TIMEOUT_SECONDS" ssh)
  fi
  box_ssh_options "$b" || exit 1
  ip=$(box_ip "$b") || exit 1
  if [ "$g" -le 0 ] || [ -z "$alias" ]; then
    "${transport[@]}" ${SSHO[@]+"${SSHO[@]}"} "$@" "root@$ip" "$command"; exit $?
  fi
  info=$(lease identity "$alias") || exit 75
  read -r _ actual owner <<<"$info"
  [ "$actual" = "$g" ] || exit 75
  job=$(python3 -I -c 'import secrets; print(secrets.token_hex(12))') || exit 1
  rtb_wait_bound "$alias" "$g" "$job"
  # This PID/start/boot record is created INSIDE the fenced remote scope, before exec.
  body="umask 077; mkdir -p /var/lib/rtb/jobs || exit 97; python3 -I -c 'import json,os,pathlib; p=pathlib.Path(\"/proc\"); pid=os.getppid(); s=(p/str(pid)/\"stat\").read_text().rsplit(\")\",1)[1].split()[19]; pathlib.Path(\"/var/lib/rtb/jobs/$job.json\").write_text(json.dumps(dict(pid=pid,start=s,boot=(p/\"sys/kernel/random/boot_id\").read_text().strip(),gen=\"$g\")))' || exit 97; exec bash -c $(printf '%q' "$command")"
  # Stdio is /dev/null so an orphan cannot hold this function's stdout/stderr pipe
  # (ownership receipt and artifact tar blocked for up to 300s, 2026-11-10). Sleep is
  # a grandchild: TERM on the watcher must kill that child, not only the shell.
  (
    # ${sp:-} so this trap still runs under the caller's `set -u`.
    trap 'kill "${sp:-}" 2>/dev/null || true; exit 0' TERM
    sp=
    while true; do
      sleep 300 &
      sp=$!
      wait "$sp" || exit 0
      cmd_keepalive "$alias" "$g" "$owner" "$job" >/dev/null 2>&1 || exit 0
    done
  ) </dev/null >/dev/null 2>&1 &
  watcher=$!
  # Expand the pid now. Bash drops `local` variables before the EXIT trap, and
  # `set -u` then skips the kill, which is how the sleep used to survive.
  trap 'kill -TERM '"$watcher"' 2>/dev/null || true; wait '"$watcher"' 2>/dev/null || true' EXIT
  "${transport[@]}" ${SSHO[@]+"${SSHO[@]}"} "$@" "root@$ip" "$(fence_wrap "$body")"; rc=$?
  exit "$rc"
)

real_box() { printf '%s\n' "${POOL_REAL:-$1}"; }
pool_inventory() { hc server list -l "role=$POOL_ROLE" -o json; }
pool_image() {
  hc image list --type snapshot -l "$POOL_IMAGE_LABEL=true" -o json | python3 -c '
import json,sys
d=sorted(json.load(sys.stdin),key=lambda i:int(i["labels"].get("built_at","0")))
print(d[-1]["id"] if d else "")'
}
pssh() { local b="$1" ip; shift; box_ssh_options "$b" || return 1; ip=$(box_ip "$b") || return 1; ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" "$@"; }

# Box-side fence helpers, installed (idempotently) at every prepare and by every reset.
FENCE_HELPERS='set -e; mkdir -p /var/lib/rtb; chmod 700 /var/lib/rtb
cat > /usr/local/sbin/rtb-exec <<"EOF"
#!/bin/bash
# rtb-exec GEN CMD...: start CMD as accounted lease work iff the box fence equals GEN (checked under the fence lock,
# held until the scope exists, so a reset can never miss it).
G="$1"; shift
[[ "$G" =~ ^[1-9][0-9]*$ ]] || { echo "RTB_FENCED bad_gen" >&2; exit 75; }
exec 9>>/var/lib/rtb/fence.lock; flock -x 9
cur=$(cat /var/lib/rtb/gen 2>/dev/null)
[ "$cur" = "$G" ] || { echo "RTB_FENCED box_gen=${cur:-none} lease_gen=$G" >&2; exit 75; }
exec systemd-run --scope --quiet --collect --slice=rtb.slice --unit="rtb-g$G-$(od -An -N4 -tx4 /dev/urandom | tr -d " ")" -- /usr/local/sbin/rtb-exec-inner "$@"
EOF
cat > /usr/local/sbin/rtb-exec-inner <<"EOF"
#!/bin/bash
exec 9>&-
# No session D-Bus / GTK a11y bridge for lane work: Chromium would otherwise activate at-spi-dbus-bus.service in
# user@0.service (outside rtb.slice), which the pool fence quarantines as an unfenced process (2026-10-31, pool-01/06).
unset DBUS_SESSION_BUS_ADDRESS
export NO_AT_BRIDGE=1 GTK_A11Y=none
exec "$@"
EOF
cat > /usr/local/sbin/rtb-activate <<"EOF"
#!/bin/bash
# rtb-activate GEN: free (F*) box -> lease GEN. Anything else is not a verified-clean box.
G="$1"; [[ "$G" =~ ^[1-9][0-9]*$ ]] || exit 2
exec 9>>/var/lib/rtb/fence.lock; flock -x 9
cur=$(cat /var/lib/rtb/gen 2>/dev/null)
case "$cur" in F*) printf %s "$G" > /var/lib/rtb/gen.tmp && mv /var/lib/rtb/gen.tmp /var/lib/rtb/gen && echo ACTIVATED;; "") echo NEEDS_RESET; exit 4;; *) echo "NOT_FREE $cur"; exit 5;; esac
EOF
chmod 755 /usr/local/sbin/rtb-exec /usr/local/sbin/rtb-exec-inner /usr/local/sbin/rtb-activate; echo FENCE_HELPERS_OK'

# The ledger's last acknowledged fence, not an allocated reset counter, is the
# expected CAS value. Legacy generations are reconciled by exact point read below.
expected_fence() { lease expected-fence "$1" "$2"; }
# pool_reset BOX MODE LEASE_GEN RESET_GEN EXPECT [PRESERVE_REF] -> rc 0 OK | 1 fail | 2 quarantine | 3 busy | 4 gen mismatch
POOL_RESET_OUT=""
# qaspeed D (Rajiv DM D0AMF0XE6TS ts 1793291081.433449): pinned QA tools the reset pre-installs into /opt/rtb-qa-tools.
# Must match the pins remote-qa-capture.sh installs per run. Empty disables (reset then wipes any existing tree).
# (QA_TOOLS_PIN is set per pool kind by pool_kind_set: browser pool only.)
reset_payload() {  # $1 QA tools expected sha ('' = none)
  printf '( %s\n) >/dev/null || { echo "POOL_RESET_FAIL fence_helpers"; exit 1; }\n' "$FENCE_HELPERS"
  printf 'BASE_MANIFEST=%q\n' "$(cat "$BASELINE_MANIFEST")"
  printf 'QA_TOOLS_PIN=%q\nQA_TOOLS_EXPECT=%q\n' "$QA_TOOLS_PIN" "${1:-}"
  cat "$RESET_SH"
}
RB_MARK=__RTB_REBUILD_CONTROL_7c1e__   # must equal RB_MARK in rtb-pool-reset.sh
pool_reset() {
  # Dedicated SSH connection, never the shared ControlMaster (2026-10-30 rc75 fix): a preempted owner's `down` runs
  # mux_close (`ssh -O exit`) on that master the moment its command gets rc75, which severed this in-flight reset
  # (ssh 255 -> reset_failed quarantine). A multiplexed reset would also share the master's session scope ($mycg).
  local RTB_SSH_MUX=0
  local rc qt_rec="$POOL_DIR/$1.qatools" qt_expect="" qt_sha
  [ -s "$BASELINE_MANIFEST" ] || { POOL_RESET_OUT="no baseline content manifest ($BASELINE_MANIFEST)"; return 1; }
  # Only a tree this Mac recorded at the box's last verified reset is trusted; the record is consumed by this reset.
  [ -s "$qt_rec" ] && qt_expect=$(cat "$qt_rec")
  /bin/rm -f "$qt_rec"
  POOL_RESET_OUT=$(reset_payload "$qt_expect" | pssh "$1" "bash -s -- $2 $3 $4 $5 ${6:-}" 2>&1); rc=$?
  printf '%s\n' "$POOL_RESET_OUT" | grep -v FENCE_HELPERS_OK | tail -12 >&2
  # Keep the final work-tree receipt visible even when it falls outside the bounded tail.
  printf '%s\n' "$POOL_RESET_OUT" | grep '^POOL_RESET_WORK_STATUS ' >&2 || true
  case $rc in
    0) printf '%s' "$POOL_RESET_OUT" | grep -q '^POOL_RESET_OK' || return 1
       qt_sha=$(printf '%s\n' "$POOL_RESET_OUT" | sed -n -E 's/^POOL_QA_TOOLS state=(kept|installed) sha=([0-9a-f]{64})$/\2/p' | tail -1)
       if [ -n "$qt_sha" ]; then printf '%s\n' "$qt_sha" >"$qt_rec.tmp" && chmod 600 "$qt_rec.tmp" && mv "$qt_rec.tmp" "$qt_rec"; fi
       return 0;;
    2|3|4) return $rc;; *) return 1;;
  esac
}
# FENCE_HELPERS runs in a subshell (its set -e must not leak into the reset); the reset then reads its own args.

# Release (owner `down`, authorized preemption, or expired-and-idle). Generation-fenced at both ends: begin-release
# bumps the ledger reset generation; the box-side reset CAS-checks the expected box fence before any side effect;
# free/mark-broken only succeed for that exact lease alias + reset generation.
pool_release() {  # $1 real box  $2 lease alias  [$3 --preempt TICKET | --expired-idle]
  local b="$1" alias="$2" info lg st out rg owner mode rc prior exp pref="" custody=0
  local RTB_SSH_MUX=0   # fence read + reset on a dedicated connection: an owner's mux_close must not sever them (2026-10-30)
  # Expired-orphan destructive release is FAIL-CLOSED (CTO REVISE ts 1793607077.577799): refuse before any lookup/begin-release.
  [ "${3:-}" != --expired-orphan ] || { log "pool: ORPHAN_REFUSED $alias on $b (no exclusion held; untouched)"; return 2; }
  info=$(lease lookup "$alias") || { log "pool: $alias not found on $b; nothing to release"; return 0; }
  read -r _ lg st <<<"$info"
  # Admin retry of a box broken BEFORE the 2026-10-29 fix (mark-broken overwrote the lease gen): pool-reset passes the
  # quarantined lease's own generation so its frozen rtb-g<G> scopes are accounted, not "foreign".
  [ "$st" = broken ] && [[ "${RTB_RESET_LEASE_GEN:-}" =~ ^[1-9][0-9]*$ ]] && lg="$RTB_RESET_LEASE_GEN"
  prior=$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get("reset_gen",""))' "$POOL_DIR/$b.lease" 2>/dev/null)
  if [ "${3:-}" = --idle ]; then
    # The final remote proof runs under the ledger lock against this exact generation.
    export -f pssh job_probe_script box_ssh_options box_ip box_known_hosts hc dbg ip_cache inventory inv_invalidate log die 2>/dev/null
    export RTB_STATE KNOWN_HOSTS_DIR KEY RTB_MUX_DIR INV_TTL RTB_SSH_MUX=0
    export RTB_IDLE_PROBE_CMD='job_probe_script | pssh "$1" "python3 -I - $2 -"'
  fi
  out=$(lease begin-release "$b" "$alias" "$$" ${3:+$3} ${4:+$4}) || { log "pool: $b ($alias, state=$st) not releasable now"; return 2; }
  read -r rg owner <<<"$out"
  exp=$(expected_fence "$b" "$alias") || return 1
  # 2026-10-29 unactivated-lease fix: a box whose fence is F<n> is verified free and was never activated for this lease
  # (activation is the only F->G transition, and rtb-exec refuses any gen != fence), so nothing of this lease can run on
  # it. Expect F<n>: the reset still CAS-swaps atomically (a racing activation makes it mismatch, no side effects) and
  # still re-verifies the box, instead of quarantining a clean box on a G-vs-F mismatch.
  local bf; bf=$(pssh "$b" 'cat /var/lib/rtb/gen 2>/dev/null' 2>/dev/null)
  # A probe or interrupted reset may have changed the box without delivering a
  # completion receipt. Reconcile ONLY the exact lease/probe/prior-reset fence;
  # never adopt another lease or an arbitrary newer reset generation.
  # A rebuild whose transport was lost after dispatch leaves the bounded set {prior expected, R<rebuild_gen>}.
  local pf; pf=$(python3 -I -c 'import json,sys;print(" ".join(json.load(open(sys.argv[1])).get("rebuild_possible_fences",[])))' "$POOL_DIR/$b.lease" 2>/dev/null)
  # A verified provider rebuild can fail its fresh reset after that reset CASed NONE -> R<rebuild_gen>.
  # Admit only the exact committed in-place generation, never an uncertain/sealed provider action.
  local rebuilt_fence; rebuilt_fence=$(python3 -I -c 'import json,sys; l=json.load(open(sys.argv[1])); c=l.get("delete_custody") or {}; g=l.get("rebuild_gen"); print("R"+str(g) if sys.argv[2]=="broken" and l.get("rebuild_committed") and not l.get("rebuild_sealed_at") and c.get("action")=="rebuild" and c.get("generation")==g and c.get("provider_id")==l.get("provider_id") else "")' "$POOL_DIR/$b.lease" "$st" 2>/dev/null)
  if [[ "$bf" =~ ^F[0-9]+$ ]] || [ "$bf" = "X$lg" ] || { [ -n "$prior" ] && [ "$bf" = "R$prior" ]; } \
     || { [ -n "$rebuilt_fence" ] && [ "$bf" = "$rebuilt_fence" ]; } \
     || { [ -n "$bf" ] && case " $pf " in *" $bf "*) true;; *) false;; esac; }; then exp="$bf"; fi
  mode=release
  [ "${lg:-0}" -gt 0 ] 2>/dev/null || mode=legacy
  [ "$st" = expired ] && mode=expired
  [ "${3:-}" = --idle ] && mode=idle
  if [ "${3:-}" = --preempt ]; then mode=preempt; pref="rtb-preserved/$alias"; lease preserved "$alias" "$pref" >/dev/null 2>&1; fi
  if [ "${3:-}" = --expired-orphan ]; then mode=orphan; custody=1; pref="rtb-preserved/$alias"; fi
  # Custody retry (2026-10-29): a box quarantined because the preemption PRESERVE failed still has the owner's work
  # FROZEN. Retrying it in release mode would kill + wipe that work unpreserved, so the retry re-runs the preserve
  # (freeze is idempotent) and only then the checked kill + verified reset. A second preserve failure re-quarantines.
  # transport_unknown (preempt reset outcome UNKNOWN; CTO ts 1793355051.115959) and retry_unresolved (an earlier custody
  # retry that did not complete) take the SAME save-before-disposal path.
  # Disposable pool contents do not require a preservation retry.
  pool_reset "$b" "$mode" "${lg:-0}" "$rg" "$exp" "$pref"; rc=$?
  case $rc in
    0) lease reset-acked "$b" "$alias" "$rg" || return 1
       out=$(lease free "$b" "$alias" "$rg") || { log "pool: free refused for $b (generation moved)"; return 1; }
       log "released pool box $b (owner=$owner lease=$alias gen=$lg reset_gen=$rg mode=$mode): reset verified ${out:+; $out}"
       pool_burst_destroy "$b" || return 1;;
    2|4) if [ "$custody" = 1 ]; then   # custody retry: keep the custody label so a later pool-reset still preserves first
         lease mark-broken "$b" "$alias" "$rg" "quarantine: custody: retry_unresolved rc=$rc: $(printf '%s\n' "$POOL_RESET_OUT" | grep -m1 '^POOL_' | cut -c1-180)"
         log "pool box $b reset failed (rc=$rc); replacing the slot unless a forensic hold keeps it"
         pool_replace_box "$b" || true; return 1
       fi
       if [ "$rc" = 2 ]; then lease mark-broken "$b" "$alias" "$rg" "quarantine: $(printf '%s' "$POOL_RESET_OUT" | grep -v -E 'POOL_RESET_QUARANTINE|FENCE_HELPERS_OK' | head -5 | tr '\n' ';')"
       log "pool box $b reset quarantined on unaccounted state; replacing the slot"; pool_replace_box "$b" || true; return 1; fi
       lease mark-broken "$b" "$alias" "$rg" "quarantine: generation mismatch: $(printf '%s' "$POOL_RESET_OUT" | grep -m1 GEN_MISMATCH)"
       log "pool box $b fence mismatch; replacing the slot"; pool_replace_box "$b" || true; return 1;;
    *) # A failed reset used to leave the box quarantined and billed. Rajiv 2026-11-10: replace it in place.
       # The only box left out is a CTO forensic_hold (or the containment list / an in-flight retire).
       if printf '%s' "$POOL_RESET_OUT" | grep -qE 'preserve_failed|sigkill_failed|thaw_failed'; then
         lease mark-broken "$b" "$alias" "$rg" "quarantine: custody: $(printf '%s' "$POOL_RESET_OUT" | grep -m1 -E 'preserve_failed|sigkill_failed|thaw_failed' | cut -c1-200)"
         log "pool box $b reset failed closed; replacing the slot"; pool_replace_box "$b" || true; return 1
       fi
       if [ "$mode" = preempt ] && ! printf '%s\n' "$POOL_RESET_OUT" | grep -qE '^POOL_(PRESERVED|PRESERVE_SKIPPED|RESET_FAIL|RESET_DISCOVERY_FAILED|RESET_BUSY) '; then
         lease mark-broken "$b" "$alias" "$rg" "quarantine: custody: transport_unknown rc=$rc (no preserve receipt): $(printf '%s' "$POOL_RESET_OUT" | tail -1 | cut -c1-160)"
         log "pool box $b preempt reset UNKNOWN; replacing the slot"; pool_replace_box "$b" || true; return 1
       fi
       if [ "$custody" = 1 ]; then
         lease mark-broken "$b" "$alias" "$rg" "quarantine: custody: retry_unresolved rc=$rc: $(printf '%s\n' "$POOL_RESET_OUT" | grep -m1 '^POOL_' | cut -c1-180)"
         log "pool box $b custody retry incomplete; replacing the slot"; pool_replace_box "$b" || true; return 1
       fi
       lease mark-broken "$b" "$alias" "$rg" "reset_failed rc=$rc: $(printf '%s' "$POOL_RESET_OUT" | tail -2 | tr '\n' ';')"
       log "pool box $b reset failed (rc=$rc); replacing the slot"; pool_replace_box "$b" || true; return 1;;
  esac
}

# Lease-time prep: fence helpers, activate the box at this lease's generation (ONLY from a verified-free F* fence),
# then fenced deploy key / checkout / deps. A non-free box is never "repaired" here (CTO REVISE 2): it is quarantined.
pool_prepare() {  # $1 real box  $2 branch  $3 head  $4 gen  $5 alias
  local b="$1" branch="$2" head="$3" g="$4" pin="" need act
  pssh "$b" 'bash -s' <<<"$FENCE_HELPERS" >/dev/null || return 1
  pssh "$b" "$SSH_HARDEN" >/dev/null 2>&1 || log "pool: $b SSH_HARDEN_UNVERIFIED at lease prep (continuing)"
  act=$(pssh "$b" "/usr/local/sbin/rtb-activate $g") || {
    log "pool: $b fence is not verified-free ($act); quarantining it (no reset from prepare)"
    lease quarantine-leased "$b" "$5" "activate refused: $act" >/dev/null 2>&1
    return 5; }
  FENCE_GEN="$g"
  mint_token_to_box "$b" || return 1
  [ -n "$head" ] && pin="git cat-file -e $head 2>/dev/null || git fetch -q origin $head; git checkout -q -f -B '$branch' $head;"
  need=$(frssh "$b" "set -e; cd $WORKDIR; shallow=; [ \"\$(git rev-parse --is-shallow-repository)\" != true ] || shallow=--unshallow; git fetch -q \$shallow --prune origin '+refs/heads/main:refs/remotes/origin/main'; git fetch -q origin '$branch'; \
    git checkout -q -f -B '$branch' FETCH_HEAD; $pin \
    git config user.name 'HeyDonna Remote Test Box'; git config user.email 'remote-test-box@heydonna.law'; echo '$branch' > /root/.rtb-branch; \
    rsum=\$(cat modal/requirements.txt modal/audio/requirements.txt modal/docx/requirements.txt 2>/dev/null | sha256sum | cut -c1-16); \
    if [ \"\$(cat /root/.rtb-req-sum 2>/dev/null)\" != \"\$rsum\" ] || { [ ! -x /opt/hd-python-venv/bin/python ] && [ ! -x /tmp/hd-python-venv/bin/python ]; }; then echo NEED_PY; fi") || return 1
  local t_deps=$SECONDS deps_s py_s=0 py_mode=skip
  lease_deps_cmd | frssh "$b" "cd $WORKDIR && bash -s" >&2 || { log "pool: dependency install failed"; return 1; }
  deps_s=$((SECONDS-t_deps))
  if [ "$need" = NEED_PY ]; then
    # Baked image (/opt/hd-python-venv + .rtb-req-sum) normally makes this a no-op; a changed requirement file installs
    # only the delta into the existing venv (py_setup_cmd), and a box with no venv builds it once.
    log "pool: python requirements changed or venv missing; updating the CI-mirror venv (deltas only when one exists)"
    t_deps=$SECONDS; py_mode=update
    py_setup_cmd | frssh "$b" 'bash -s' >&2 || return 1
    frssh "$b" "cd $WORKDIR; cat modal/requirements.txt modal/audio/requirements.txt modal/docx/requirements.txt 2>/dev/null | sha256sum | cut -c1-16 > /root/.rtb-req-sum" || return 1
    py_s=$((SECONDS-t_deps))
  fi
  log "pool: prepare timings deps=${deps_s}s python=${py_s}s python_action=$py_mode"
}

# Setup step (CTO ts 1793340252.552189; REVISE v2 P2 ts 1793342712.674089): disable ONLY /etc/update-motd.d/91-release-upgrade
# (pam_motd runs it at SSH login; it spawns check-new-release). Verified chain, exactly:
#   91-release-upgrade (root, REGULAR file, never a symlink) -> /usr/lib/ubuntu-release-upgrader/release-upgrade-motd
#   (root, regular) -> check-new-release -q, where check-new-release is EITHER a root regular file OR the packaged
#   root-owned symlink whose literal target is exactly ../../bin/do-release-upgrade or /usr/bin/do-release-upgrade, and
#   /usr/bin/do-release-upgrade is a root regular file. No other link target, no symlinked parent, no path substitution.
# Records the exact-path mode+sha preimage atomically (reverse: chmod <mode> /etc/update-motd.d/91-release-upgrade).
# MOTD91_ALREADY only on readback: preimage present AND current mode has no x bit AND current bytes == preimage sha.
# A preimage left by an interrupted run (before/after chmod) is completed, never reported as success unread.
# Every other hook, PAM/SSH auth and unattended-upgrades are untouched. MOTD_ROOT is a test-only path prefix.
# Refusal (exit 3, MOTD91_REFUSED) changes nothing.
MOTD91_DISABLE='set -u; r="${MOTD_ROOT:-}"; d="$r/etc/update-motd.d"; h="$d/91-release-upgrade"
u="$r/usr/lib/ubuntu-release-upgrader"; t="$u/release-upgrade-motd"; c="$u/check-new-release"; dru="$r/usr/bin/do-release-upgrade"
pre="$r/var/lib/rtb-setup/motd-91.preimage"
ok() { [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c %u -- "$1")" = 0 ]; }
nolink() { local x="$1"; while [ "$x" != "$r" ] && [ "$x" != / ] && [ -n "$x" ]; do [ ! -L "$x" ] || return 1; x=$(dirname -- "$x"); done; }
refuse() { echo "MOTD91_REFUSED $1 (hook left as-is)"; exit 3; }
if [ ! -e "$h" ] && [ ! -L "$h" ]; then echo MOTD91_ABSENT; exit 0; fi
[ ! -L "$h" ] || refuse hook_is_symlink
nolink "$h" && nolink "$t" && nolink "$(dirname -- "$c")" || refuse symlink_in_chain
ok "$h" && ok "$t" || refuse chain_not_root_regular
if [ -L "$c" ]; then
  [ "$(stat -c %u -- "$c")" = 0 ] || refuse check_new_release_link_not_root
  case "$(readlink -- "$c")" in ../../bin/do-release-upgrade|/usr/bin/do-release-upgrade) ;; *) refuse check_new_release_link_target;; esac
  nolink "$dru" && ok "$dru" || refuse do_release_upgrade_not_root_regular
else ok "$c" || refuse chain_not_root_regular; fi
grep -qF /usr/lib/ubuntu-release-upgrader/release-upgrade-motd "$h" || refuse hook_target
grep -qE "check-new-release[[:space:]]+-q" "$t" || refuse target_command
mode=$(stat -c %a -- "$h"); cur=$(sha256sum -- "$h" | cut -c1-64)
if [ -e "$pre" ] || [ -L "$pre" ]; then
  [ -f "$pre" ] && [ ! -L "$pre" ] || refuse preimage_not_regular
  read -r pmode psha ppath <"$pre" || refuse preimage_unreadable
  [ "$ppath" = /etc/update-motd.d/91-release-upgrade ] && [[ "$pmode" =~ ^[0-7]{3,4}$ ]] || refuse preimage_malformed
  [ "$psha" = "$cur" ] || refuse preimage_bytes_differ
  if [ $((8#$mode & 0111)) = 0 ]; then echo "MOTD91_ALREADY mode=$mode sha=$cur preimage_mode=$pmode"; exit 0; fi
else
  pmode=$mode
  mkdir -p "$(dirname -- "$pre")" && printf "%s %s /etc/update-motd.d/91-release-upgrade\n" "$mode" "$cur" >"$pre.tmp" && mv -f -- "$pre.tmp" "$pre" \
    || refuse preimage_write
fi
chmod a-x -- "$h" || refuse chmod_failed
nm=$(stat -c %a -- "$h"); [ $((8#$nm & 0111)) = 0 ] && [ "$(sha256sum -- "$h" | cut -c1-64)" = "$cur" ] || refuse readback_failed
echo "MOTD91_DISABLED preimage_mode=$pmode mode=$nm sha=$cur"'

# Provider firewall is attached atomically with TEST creation, before first boot.
# Never repair a same-name policy in place: it may already protect live hosts.
test_firewall_ensure() {
  local fw=heydonna-test-box-ssh-only inventory policy
  inventory=$(hcloud firewall list -o json) || { log 'TEST_FIREWALL_UNAVAILABLE: lookup failed; no create'; return 1; }
  policy=$(printf '%s' "$inventory" | python3 -I -c 'import json,sys; print(sum(f.get("name") == sys.argv[1] for f in json.load(sys.stdin)))' "$fw") || return 1
  if [ "$policy" = 0 ]; then
    printf '%s\n' '[{"direction":"in","protocol":"tcp","port":"22","source_ips":["0.0.0.0/0","::/0"]}]' |
      hcloud firewall create --name "$fw" --rules-file - >/dev/null || { log 'TEST_FIREWALL_UNAVAILABLE: create failed; no server create'; return 1; }
  fi
  hcloud firewall describe "$fw" -o json | python3 -I -c '
import json,sys
f=json.load(sys.stdin); rules=f.get("rules", [])
assert len(rules)==1, "expected exactly one rule and unrestricted outbound"
r=rules[0]
assert r.get("direction")=="in" and r.get("protocol")=="tcp" and r.get("port")=="22", "not SSH-only"
assert set(r.get("source_ips", []))=={"0.0.0.0/0", "::/0"}, "missing dual-stack SSH sources"
assert f.get("id"), "missing firewall id"
' || { log 'TEST_FIREWALL_UNAVAILABLE: policy validation failed; no server create'; return 1; }
}

# POOL TYPES (Rajiv D0AMF0XE6TS thread 1796007037.323359, ts 1796008288.334269 / 1796008085.082029, 2026-11-30:
# "remote test boxes are supposed to be cx33 and remote browser boxes cx43"; "cpx boxes are very costly"; ccx33 pool-01 was
# created by the old type fallback on 26 Nov; correction ts 1796008468.827909: no fallback at all, preempt instead). A pool box
# is created ONLY as POOL_TYPE (browser cx43, test cx33), in ONE location. When that placement is rejected the create is refused
# (POOL_CREATE_REFUSED); a pool NEVER upsizes, switches family or tries another location. The slot stays empty and waiting
# requests use the existing preemption path against strictly lower-priority leases.
pool_create_types() { printf '%s\n' "$POOL_TYPE"; }
POOL_LOCATIONS="$RTB_CREATE_LOCATION"
# VALIDATION ONLY (never used to create): types an EXISTING member may legitimately have, so a legacy ccx33/cpx41/cx53 member
# (created by the retired type fallback) can still be identity-checked, replaced or retired. Replacements are POOL_TYPE.
pool_member_types() {
  printf '%s\n' "$POOL_TYPE"
  if [ "$POOL_KIND" = browser ]; then printf '%s\n' ccx33 cpx41 cx53; fi
}
pool_member_provider_id() {  # BOX SLOT; reads describe JSON on stdin
  python3 -I -c '
import json, sys
s = json.load(sys.stdin)
assert s["name"] == sys.argv[1] and s["server_type"]["name"] in sys.argv[4].split()
assert s["labels"]["role"] == sys.argv[2] and s["labels"]["pool_slot"] == sys.argv[3]
assert type(s["id"]) is int and s["id"] > 0
print(s["id"])' "$1" "$POOL_ROLE" "$2" "$(pool_member_types)"
}

# Create one pool server using the existing bake, reset profile and slot generation.
pool_create_one() {  # $1 slot NN, $2 optional baked image ID
  local nn="$1" image name hostkeydir hostpub loc ok=0 ip i fresh_gen create_type types="$POOL_TYPE"
  POOL_CREATED_TYPE=""
  local firewall_args=()
  # Ordinary replacement fills 01..POOL_SIZE only. Burst slots (90/91) keep their own reservation.
  if [ -z "${RTB_BURST_RESID:-}" ]; then
    case "$nn" in
      [0-9][0-9]) [ "$((10#$nn))" -ge 1 ] && [ "$((10#$nn))" -le "${POOL_SIZE:-0}" ] || {
        log "pool: slot $nn is outside target 01..${POOL_SIZE:-0}; not created"; return 1; };;
      *) log "pool: slot ${nn:-} is not an ordinary pool slot; not created"; return 1;;
    esac
    types=$(pool_create_types)
  fi
  fresh_gen=$(lease slot-generation "$nn") && [[ "$fresh_gen" =~ ^[0-9]+$ ]] || {
    log "pool: slot $nn generation UNAVAILABLE; no create"; return 1; }
  if [ "$POOL_KIND" = test ]; then
    test_firewall_ensure || return 1
    firewall_args=(--firewall heydonna-test-box-ssh-only)
  fi
  image="${2:-}"; [ -n "$image" ] || image=$(pool_image)
  [ -n "$image" ] || { log "pool: no rtb-pool-image snapshot (run pool-bake)"; return 1; }
  name="$POOL_PREFIX-$nn-$(date +%H%M%S)"
  if [ -n "${RTB_BURST_RESID:-}" ]; then
    name=$(lease burst-info "$RTB_BURST_RESID" | python3 -I -c 'import json,sys; r=json.load(sys.stdin); assert r["state"]=="booting" and r["slot"]==sys.argv[1]; print(r["name"])' "$nn") || return 1
    [[ "$name" =~ ^rtb-t?pool-[0-9]{2}-[0-9]{6}$ ]] || return 1
    case "$name" in "$POOL_PREFIX-$nn-"*) ;; *) return 1;; esac
  fi
  hostkeydir=$(mktemp -d /tmp/rtb-hostkey.XXXXXXXX) || return 1; chmod 700 "$hostkeydir"
  ssh-keygen -q -t ed25519 -N '' -C "$name" -f "$hostkeydir/ssh_host_ed25519_key" || return 1
  hostpub=$(awk '{print $2}' "$hostkeydir/ssh_host_ed25519_key.pub")
  python3 -I - "$hostkeydir" <<'HOSTKEYEOF' || return 1
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
config = {"ssh_deletekeys": True, "ssh_keys": {
    "ed25519_private": (p / "ssh_host_ed25519_key").read_text(),
    "ed25519_public": (p / "ssh_host_ed25519_key.pub").read_text().strip(),
}}
config["write_files"] = [{"path": "/etc/ssh/sshd_config.d/00-hardening.conf", "permissions": "0644", "owner": "root:root", "content": "# Managed hardening: key-only SSH; 00- loads before 50-cloud-init.conf (PM 2026-11-28).\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n# PQC-hybrid-only KEX (PM 2026-12-04, Rajiv-approved).\nKexAlgorithms sntrup761x25519-sha512@openssh.com\n"}]
(p / "cloud-init.yaml").write_text("#cloud-config\n" + json.dumps(config) + "\n")
HOSTKEYEOF
  # Pending-create custody (CTO REVISE ts 1793335296.727759 / AUTHORIZED ts 1793335404.684499): the exact identity is
  # persisted BEFORE every provider dispatch. Only an explicit placement rejection (resource_unavailable) is a definite
  # "not created" and may try the next location/type; any other outcome (timeout, transport, malformed, name conflict,
  # rate limit, unknown) STOPS with the record kept. A created-but-not-ready server also stays recorded and blocks retries.
  local attempt=0 prc
  for create_type in $types; do
    # Hard ban: only the pool's own type (cx43 browser / cx33 test) may ever be created, before any pending record or provider call.
    if [ "$create_type" != "$POOL_TYPE" ] || ! rtb_create_type_guard "$create_type"; then ok=2; log "pool: slot $nn create refused: type $create_type is not the pool type $POOL_TYPE"; break; fi
    for loc in $POOL_LOCATIONS; do
      attempt=$((attempt+1))
      lease create-pending "$nn" "$name" "$image" "$loc" "$attempt" "$hostpub" "$$" \
        || { prc=$?; ok=2; log "pool: slot $nn has an unreconciled pending create (rc=$prc); no create (run pool-pending)"; break 2; }
      if hcloud server create ${firewall_args[@]+"${firewall_args[@]}"} --name "$name" --type "$create_type" --image "$image" --location "$loc" --ssh-key heydonna-ci-deploy \
          --user-data-from-file "$hostkeydir/cloud-init.yaml" --without-ipv6 --label "role=$POOL_ROLE" --label "pool_slot=$nn" --label "pool_kind=$POOL_KIND" \
          --label "project=heydonna" --label "image=$image" --label "location=$loc" >/dev/null 2>"$hostkeydir/err"; then
        lease create-outcome "$nn" "$name" created "$create_type $loc" || log "pool: WARNING create-outcome record failed for $name (record stays dispatching)"
        ok=1; break 2; fi
      if grep -qE '\(resource_unavailable[,)]' "$hostkeydir/err"; then
        lease create-outcome "$nn" "$name" rejected "$create_type $loc resource_unavailable" || { ok=2; break 2; }
        log "pool create $create_type in $loc definitely rejected: $(head -c 200 "$hostkeydir/err")"; continue
      fi
      lease create-outcome "$nn" "$name" unknown "$create_type $(head -c 140 "$hostkeydir/err" | tr '\n' ' ')"
      log "pool create $name ($create_type) in $loc outcome UNKNOWN ($(head -c 200 "$hostkeydir/err")); STOP: pending identity kept for read-only reconciliation (pool-pending)"
      ok=2; break 2
    done
  done
  # ok=0: every location definitely rejected the (only allowed) type. Typed refusal, no upsizing, no other family.
  [ "$ok" != 0 ] || log "POOL_CREATE_REFUSED type=$types kind=$POOL_KIND slot=$nn reason=no_capacity location=$POOL_LOCATIONS policy=no_type_or_location_fallback; slot stays empty, waiting requests preempt lower-priority leases"
  if [ "$ok" != 1 ] && [ -n "${name:-}" ]; then
    pool_stuck_alert "$name" create_failed "provider create failed ($(head -c 140 "$hostkeydir/err" 2>/dev/null | tr '\n' ' '))"
  fi
  case "$hostkeydir" in /tmp/rtb-hostkey.????????) [ ! -L "$hostkeydir" ] && rm -rf -- "$hostkeydir";; esac
  [ $ok = 1 ] || return 1
  hc server enable-protection "$name" delete rebuild >/dev/null || log "pool: protection on $name failed (continuing)"
  for i in $(seq 1 8); do ip=$(box_ip "$name") && break; sleep 5; done
  [[ "${ip:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { log "pool: $name has no IPv4"; return 1; }
  printf '%s ssh-ed25519 %s\n' "$ip" "$hostpub" | write_box_pin "$name" || return 1
  box_ssh_options "$name" || return 1
  sleep 20; hc server reset-password "$name" >/dev/null 2>&1
  for i in $(seq 1 60); do ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" true 2>/dev/null && break; [ "$i" = 6 ] && hc server reset-password "$name" >/dev/null 2>&1; sleep 5; done
  pssh "$name" "set -e; timeout 180 cloud-init status --wait >/dev/null; $POOL_APT_OFF
    printf '%s\\n' 'x /tmp/hd-python-venv' > /etc/tmpfiles.d/rtb-venv.conf" || return 1
  pssh "$name" "$SSH_HARDEN" >&2 || log "pool: $name SSH_HARDEN_UNVERIFIED: key-only sshd not confirmed (cloud-init drop-in may still apply)"
  printf '%s\n' "$MOTD91_DISABLE" | pssh "$name" 'bash -s' >&2 || log "pool: $name MOTD91 REFUSED: 91 hook NOT disabled (chain not verified; see MOTD91_REFUSED line); not reported as applied"
  # First box of a NEW pool (no baseline yet): RTB_BASELINE_BOOTSTRAP=1 records the unit-file manifest of this freshly
  # booted image box (same generator the reset verifies against), BEFORE any lease work can exist on it.
  if [ ! -s "$BASELINE_MANIFEST" ] && [ "${RTB_BASELINE_BOOTSTRAP:-}" = 1 ]; then
    mkdir -p "$POOL_DIR" && chmod 700 "$POOL_DIR"
    { printf 'LG=0\n'; sed -n '/^unit_manifest() {/,/^}/p' "$RESET_SH"; echo unit_manifest; } | pssh "$name" 'bash -s' >"$BASELINE_MANIFEST.tmp" \
      && [ -s "$BASELINE_MANIFEST.tmp" ] && chmod 600 "$BASELINE_MANIFEST.tmp" && mv "$BASELINE_MANIFEST.tmp" "$BASELINE_MANIFEST" \
      || { log "pool: baseline bootstrap from $name failed"; return 1; }
    log "pool: baseline manifest bootstrapped from $name ($(wc -l < "$BASELINE_MANIFEST" | tr -d ' ') unit files)"
  fi
  pool_reset "$name" fresh 0 "$fresh_gen" NONE || { log "pool: fresh $name failed reset verification"; return 1; }
  if [ -n "${RTB_BURST_RESID:-}" ]; then
    lease burst-ready "$RTB_BURST_RESID" "$name" >/dev/null || return 1
  elif [ "$fresh_gen" = 0 ]; then
    lease add-member "$name" || return 1
  else
    lease add-member "$name" "$fresh_gen" || return 1
  fi
  lease create-done "$nn" "$name" || log "pool: WARNING pending record for $name not cleared (member registered)"
  POOL_CREATED_TYPE="$create_type"
  log "pool box $name ready (type $create_type, image $image, location $loc, generation $fresh_gen)"
}
cleanup_pool_pin() {
  [[ "$1" =~ ^rtb-t?pool-[0-9]{2}-[0-9]{6}$ ]] || return 1
  local k="$KNOWN_HOSTS_DIR/$1"; [ "$KNOWN_HOSTS_DIR" = /Users/rajiv/.cache/rtb-known-hosts ] && [ ! -L "$k" ] && /bin/rm -f -- "$k"
}

# Ensure POOL_SIZE members: drop vanished ones, rebuild long-broken (reset_failed only; never quarantined-for-unaccounted-work)
# ones, create missing slots.
cmd_pool_provision() {
  local inv live m nn lk="$POOL_DIR/provision.lock"
  mkdir -p "$POOL_DIR"
  if ! mkdir "$lk" 2>/dev/null; then
    [ $(( $(date +%s) - $(date -r "$lk" +%s) )) -gt 2700 ] && rmdir "$lk" 2>/dev/null && mkdir "$lk" 2>/dev/null \
      || { log "pool: another provision is running"; return 0; }
  fi
  trap 'rmdir "'"$lk"'" 2>/dev/null' RETURN
  inv=$(pool_inventory) || die "pool: server list failed"
  live=$(printf '%s' "$inv" | python3 -c 'import json,sys;print(" ".join(s["name"] for s in json.load(sys.stdin)))')
  for m in $(lease members); do case " $live " in *" $m "*) ;; *) log "pool: member $m vanished; unregistering"; lease remove-member "$m" >/dev/null;; esac; done
  for m in $(lease rebuild-due 1800); do
    log "pool: rebuilding long-broken $m from the image"; lease remove-member "$m" >/dev/null || continue
    hc server disable-protection "$m" delete rebuild >/dev/null; hc server delete "$m" >/dev/null && { cleanup_pool_pin "$m"; /bin/rm -f "$(ip_cache "$m")"; }
    inv=$(pool_inventory) || return 1
  done
  for nn in $(seq 1 "$POOL_SIZE" | xargs printf "%02d\n"); do
    lease members | grep -q "^$POOL_PREFIX-$nn-" && continue
    [ -z "$(lease pending-blocking "$nn")" ] || { log "pool: slot $nn has an unreconciled pending create; no create (pool-pending)"; continue; }
    if printf '%s' "$inv" | python3 -c 'import json,sys;sys.exit(0 if any(s["labels"].get("pool_slot")==sys.argv[1] for s in json.load(sys.stdin)) else 1)' "$nn"; then
      log "pool: slot $nn has an unregistered server (provision in progress or failed); leaving it"; continue; fi
    # ONE box at a time (PM 2026-10-29, pool 8 -> 12): sequential, each create verified (fresh reset) before the next.
    log "pool: creating slot $nn"; pool_create_one "$nn" || log "pool: slot $nn create failed (retried on next reap)"
  done
  lease list
}

# Recover exactly one genuinely vacant slot, serialized with provision/replacement.
cmd_pool_create_slot() (
  [ "$#" = 1 ] && [[ "$1" =~ ^[0-9]{2}$ ]] || die "pool-create-slot NN"
  local nn="$1" lk="$POOL_DIR/provision.lock" members pending inv
  mkdir "$lk" 2>/dev/null || die "pool provisioning already active; untouched"
  trap 'rmdir "'"$lk"'" 2>/dev/null' EXIT
  members=$(lease members) || die "pool membership UNAVAILABLE; no create"
  if printf '%s\n' "$members" | grep -q "^$POOL_PREFIX-$nn-"; then die "slot $nn is already registered; no create"; fi
  pending=$(lease pending-blocking "$nn") || die "slot $nn pending state UNAVAILABLE; no create"
  [ -z "$pending" ] || die "slot $nn has an unreconciled pending create (pool-pending); no create"
  inv=$(hc server list -l "role=$POOL_ROLE,pool_slot=$nn" -o json) || die "slot $nn provider inventory UNAVAILABLE; no create"
  printf '%s' "$inv" | python3 -I -c 'import json,sys; sys.exit(0 if json.load(sys.stdin) == [] else 1)' \
    || die "slot $nn is not verified empty at provider; no create"
  [ -s "$BASELINE_MANIFEST" ] || die "no baseline content manifest; no create"
  pool_create_one "$nn" || die "slot $nn replacement UNAVAILABLE; check pool-pending"
)

# Finish releases whose releaser died: ledger state=releasing, reset_pid dead, box fence == F<reset_gen>
# (the box itself attests the reset verified). After the ledger's 15-min dead-PID takeover guard,
# quarantine unknown outcomes: never retry an interrupted preemption as an owner-mode destructive reset.
pool_finish_orphans() {
  local b l alias rg pid fence out st lg released
  for b in $(lease members); do
    l="$POOL_DIR/$b.lease"; [ -f "$l" ] || continue
    read -r st alias rg pid lg released <<<"$(python3 -I -c 'import json,sys;l=json.load(open(sys.argv[1]));print(l.get("state"),l.get("alias"),l.get("reset_gen",""),l.get("reset_pid",0),l.get("gen"),l.get("release_at"))' "$l" 2>/dev/null)"
    [ "$st" = releasing ] && [ -n "$rg" ] || continue
    kill -0 "$pid" 2>/dev/null && continue
    fence=$(pssh "$b" 'cat /var/lib/rtb/gen' 2>/dev/null) || fence=""
    if [ "$fence" = "F$rg" ]; then
      lease reset-acked "$b" "$alias" "$rg" || continue
      out=$(lease free "$b" "$alias" "$rg") && log "pool: finished orphaned release of $b ($alias, reset_gen=$rg; box attests F$rg) ${out:+; $out}"
    else
      # Atomic observation CAS; preserve the interrupted reset identity, without allocating an attempt.
      if lease quarantine-orphan "$b" "$alias" "$lg" "$rg" "$pid" "$released"; then
        log "pool: orphaned release of $b QUARANTINED (unverified reset; lease=$alias reset_gen=$rg)"
      fi
    fi
  done
}
# One Alerts line when a pool box needs a human. Same box+state is silent for an hour.
# Top-level C0ALZJHGE49 via the existing alerts poster (SLACK_SEND_AS=alerts). No thread reply.
# Fixture state (RTB_STATE other than the live cache) does not post unless RTB_ALERT_POST is set.
pool_stuck_alert() {  # $1 box  $2 state  $3 reason
  local b="$1" st="$2" why="$3" dir f now last post
  [ -n "$b" ] && [ -n "$st" ] || return 0
  dir="$POOL_DIR/stuck-alerts"
  mkdir -p "$dir" 2>/dev/null && chmod 700 "$dir" 2>/dev/null || return 0
  f="$dir/${b}.${st}"
  now=$(date +%s)
  if [ -f "$f" ]; then
    last=$(cat "$f" 2>/dev/null || echo 0)
    [ "$((now - ${last:-0}))" -lt 3600 ] && return 0
  fi
  printf '%s\n' "$now" >"$f" || return 0
  if [ -n "${RTB_ALERT_POST:-}" ]; then
    post="$RTB_ALERT_POST"
  elif [ "$RTB_STATE" = "${HOME}/.cache/rtb-state" ]; then
    post="${HOME}/.claude/scripts/slack-send.sh"
  else
    return 0
  fi
  rtb_alert_send "$post" "RTB stuck: box=$b pool=$POOL_KIND state=$st reason=$why" \
    || log "pool: stuck alert for $b ($st) not delivered"
}
# launchd bash cannot read ~/Downloads (macOS TCC), where the Slack token lives: 313 "Operation not permitted" failures in
# rtb-reap.log. A Homebrew python3 parent has that access and its children inherit it, so the poster runs under it.
rtb_alert_send() {  # $1 poster  $2 text
  local py=/opt/homebrew/bin/python3
  [ -x "$py" ] || py=python3
  SLACK_SEND_AS=alerts "$py" -I -c 'import subprocess,sys;sys.exit(subprocess.run(sys.argv[1:]).returncode)' \
    "$1" -c C0ALZJHGE49 "$2"
}
# Alert-only watchdog (Rajiv ts 1796393914.828499): dead-owner leases, broken/quarantined boxes, unreachable free boxes.
# It posts one deduped alert with the PM fix command and changes nothing. PM fixes through skill rtb-pool-alert-processing.
pool_watch() {
  local post_flag="" b py=/opt/homebrew/bin/python3 unreachable=""
  [ -s "$POOL_DIR/members" ] || return 0
  [ -x "$py" ] || py=python3
  if [ -n "${RTB_ALERT_POST:-}" ] || [ "$RTB_STATE" = "${HOME}/.cache/rtb-state" ]; then post_flag=--post; fi
  # Only FREE boxes are probed: a probe session must never race a reset or rebuild, which refuse other SSH sessions.
  for b in $(lease list | awk -F'\t' '$2=="free"{print $1}'); do
    pool_ssh_alive "$b" || unreachable="${unreachable:+$unreachable,}$b"
  done
  "$py" -I "${RTB_WATCH_PY:-$HOME/.claude/scripts/rtb-pool-watch.py}" scan --dir "$POOL_DIR" --kind "$POOL_KIND" \
    ${unreachable:+--unreachable "$unreachable"} $post_flag || log "pool: watchdog scan failed"
}
pool_ssh_alive() {  # $1 box. Bounded: a banner timeout must not stall reap.
  local b="$1" pid rc t
  ( RTB_SSH_MUX=0; pssh "$b" true >/dev/null 2>&1 ) & pid=$!
  ( sleep "${RTB_WATCH_SSH_TIMEOUT:-25}"; kill "$pid" 2>/dev/null ) >/dev/null 2>&1 & t=$!
  wait "$pid" 2>/dev/null; rc=$?
  kill "$t" 2>/dev/null; wait "$t" 2>/dev/null
  return $rc
}
# Broken or rebuilding longer than 30 minutes. Forensic, retire and the containment list stay quiet.
pool_stuck_scan() {
  local b row age
  [ -s "$POOL_DIR/members" ] || return 0
  while IFS= read -r row; do
    [ -n "$row" ] || continue
    b="${row%% *}"
    age="${row##* }"
    [ "$b" = "$age" ] && continue
    pool_stuck_alert "$b" stuck "broken/rebuilding for ${age}s (>30m)"
  done <<EOF
$(python3 -I - "$POOL_DIR" "${RTB_CONTAINED:-rtb-pool-06-124705}" <<'PY'
import json, os, sys, time
pool, contained = sys.argv[1], {x for x in sys.argv[2].split(",") if x}
now = time.time()
try:
    members = open(os.path.join(pool, "members")).read().split()
except OSError:
    members = []
for b in members:
    if b in contained:
        continue
    try:
        l = json.load(open(os.path.join(pool, b + ".lease")))
    except (OSError, ValueError):
        continue
    if l.get("forensic_hold") or l.get("retire"):
        continue
    if l.get("state") not in ("broken", "rebuilding"):
        continue
    started = l.get("first_broken_at") or l.get("broken_at") or l.get("rebuild_at") or 0
    try:
        started = float(started)
    except (TypeError, ValueError):
        continue
    age = int(now - started)
    if age > 1800:
        print(b, age)
PY
)
EOF
}
# Issued-delete custody is reconciled read-only. 0 = handled (no delete). 1 = no custody.
pool_reconcile_delete() {  # $1 box
  local b="$1" meta id gen issued ef
  meta=$(python3 -I - "$POOL_DIR/$b.lease" <<'PY'
import json, sys
try:
    l = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit(1)
c = l.get("delete_custody") or {}
if not (l.get("rebuild_committed") or l.get("rebuild_sealed_at") or c):
    sys.exit(1)
pid = c.get("provider_id", l.get("provider_id"))
gen = c.get("generation", l.get("rebuild_gen"))
issued = c.get("issued_at", l.get("rebuild_committed"))
if not str(pid).isdigit() or not str(gen).isdigit():
    print("INCOMPLETE")
else:
    print("%s %s %s" % (pid, gen, issued))
PY
  ) || return 1
  if [ "$meta" = INCOMPLETE ]; then
    log "pool: $b issued-delete custody incomplete; kept, no re-delete"
    return 0
  fi
  read -r id gen issued <<<"$meta"
  ef=$(mktemp "${TMPDIR:-/tmp}/rtb-reconcile.XXXXXX")
  if hc server describe "$id" -o json >/dev/null 2>"$ef"; then
    /bin/rm -f "$ef"
    log "pool: $b delete custody id=$id gen=$gen issued=$issued still present; no re-delete"
    return 0
  fi
  if grep -qiE 'server not found|not_found' "$ef"; then
    /bin/rm -f "$ef"
    # leased/regranted remove-member refuses. Absence of the pinned id is not a new delete.
    if lease remove-member "$b" >/dev/null; then
      log "pool: $b custody id=$id gen=$gen absent; member cleared without re-delete"
    else
      log "pool: $b custody id=$id absent but member changed; kept, no re-delete"
    fi
    return 0
  fi
  log "pool: $b delete custody id=$id gen=$gen issued=$issued UNKNOWN ($(head -c 120 "$ef" | tr '\n' ' ')); no re-delete"
  /bin/rm -f "$ef"
  return 0
}
# Replace one broken member through the generation-fenced rebuild. Never deletes from replace-ok.
# Above-target slots are not recreated. Issued-delete custody is reconciled, never re-dispatched.
# Refuses a live pid, a leased/releasing state, a CTO forensic_hold, a retire, and the containment list.
pool_replace_box() {  # $1 box
  local b="${1:?}" nn slot rc=1
  [ "${RTB_IN_REPLACE:-}" = 1 ] && return 1
  [[ "$b" =~ ^rtb-t?pool-([0-9]{2})-[0-9]{6}$ ]] || return 1
  nn="${BASH_REMATCH[1]}"
  case "$b" in "$POOL_PREFIX"-*) ;; *) log "pool: replace $b is not in this pool"; return 1;; esac
  if [ "$((10#$nn))" -gt "$POOL_SIZE" ]; then
    log "pool: replace $b slot $nn is above target $POOL_SIZE; not recreated"
    return 1
  fi
  if pool_reconcile_delete "$b"; then
    return 0
  fi
  slot=$(lease replace-ok "$b") || { log "pool: replace $b refused (${slot:-})"; return 1; }
  [ "$slot" = "$nn" ] || { log "pool: replace $b slot mismatch"; return 1; }
  RTB_IN_REPLACE=1
  pool_stuck_alert "$b" rebuild "reset failed; entering in-place rebuild"
  if pool_rebuild_one "$b" --in-place; then rc=0; else rc=$?; fi
  RTB_IN_REPLACE=
  return $rc
}
# Reap-time pool maintenance. Expiry marks + fences; a reset happens only when the expired work has provably stopped.
pool_idle_sweep() {
  # Idle auto-release (PM 2026-10-29): a lease with no pool command for RTB_IDLE_RELEASE_S (15 min) is released through
  # the normal path (preserve -> verified reset) ONLY when the box shows no live process of that lease generation.
  # A lease whose work is still running (e.g. a detached test run) is never idle-released; the TTL stays the bound.
  local b alias g idle n
  lease idle-candidates | while read -r b alias g idle; do
    [ -n "$g" ] || continue
    n=$(job_probe_script | pssh "$b" "python3 -I - '$g' -" 2>/dev/null) || { log "pool: idle probe UNKNOWN for $alias; kept"; continue; }
    [ "$n" = "IDLE $g" ] || { log "pool: lease $alias on $b has live or UNKNOWN scope; kept"; continue; }
    log "pool: lease $alias on $b idle ${idle}s with no live work; auto-releasing"
    pool_release "$b" "$alias" --idle || true
  done
}

pool_maintain() {
  local b alias st out info lg
  [ -s "$POOL_DIR/members" ] || return 0
  pool_finish_orphans
  lease preempt-sweep
  pool_idle_sweep
  lease expire | while read -r b alias; do
    [ -n "$alias" ] || continue
    info=$(lease lookup "$alias") || continue; read -r _ lg st <<<"$info"
    [ "$st" = expired ] || continue
    [ "${lg:-0}" -gt 0 ] || { log "pool: expired pre-fence lease $alias on $b: owner must release it (no probe for gen 0)"; continue; }
    pool_reset "$b" probe "$lg" 0 "$lg" >/dev/null 2>&1; out="$POOL_RESET_OUT"
    case "$out" in
      *POOL_PROBE_IDLE*) log "pool: expired lease $alias on $b is idle; releasing"; pool_release "$b" "$alias" --expired-idle || true;;
      *GEN_MISMATCH*) log "pool: expired lease $alias on $b: box fence mismatch; leaving it fenced+expired (no reset): $(printf '%s' "$out" | grep -m1 GEN_MISMATCH)";;
      *"POOL_PROBE_BUSY gen=$lg lease_procs="*)
        # PID absence is only a local prerequisite. The remote reset independently
        # refuses any remaining owner SSH session, then freezes and preserves before killing.
        if python3 -I - "$POOL_DIR/$b.lease" "$alias" "$lg" <<'PY'
import json, os, sys
l = json.load(open(sys.argv[1]))
if l.get('alias') != sys.argv[2] or str(l.get('gen')) != sys.argv[3] or l.get('state') != 'expired':
    sys.exit(1)
p = int(l.get('pid', 0))
if p < 2: sys.exit(1)
try: os.kill(p, 0)
except ProcessLookupError: sys.exit(0)
except OSError: pass
sys.exit(1)
PY
        then
          # FAIL-CLOSED (CTO REVISE ts 1793607077.577799): an absent launcher + no SSH observed once is not orphan proof,
          # and no ownership/launch exclusion is held through snapshot/kill/cleanup. No automatic destructive release.
          log "pool: ORPHAN_REFUSED expired $alias on $b (launcher absent; no exclusion held through kill/cleanup); kept fenced+expired, untouched"
        else log "pool: expired $alias owner live or unknown; kept fenced"; fi;;
      *) log "pool: expired lease $alias on $b still has live work or discovery failed; quarantined (fenced, not reset): $(printf '%s' "$out" | tail -1)";;
    esac
  done
  # Retry reset_failed boxes (their lease work had already been stopped/verified absent by the failed reset), and
  # preserve_failed custody quarantines (pool_release re-runs the preserve first; nothing is wiped unpreserved).
  # Already-broken and stuck-rebuilding members are replaced in place. Holds and live pids are refused inside.
  lease list | awk -F'\t' '$2=="broken" || $2=="rebuilding" {print $1}' | while IFS= read -r b; do
    [ -n "$b" ] || continue
    # RTB_REPLACE_AUTO=1: reap must never rebuild an owner quarantine (quarantine-leased, reason "quarantine*") back to free
    # (2026-11-30 pool-03 incident; lease replace-ok returns QUARANTINED). Explicit pool-replace does not set it.
    RTB_REPLACE_AUTO=1 pool_replace_box "$b" || true
  done
  pool_stuck_scan
  pool_watch
  lease list | awk -F'\t' '$2=="broken"{print $1"\t"$5}' | while IFS="$(printf '\t')" read -r b alias; do
    python3 -I -c 'import json,sys;l=json.load(open(sys.argv[1]));r=str(l.get("reason","")).lower();sys.exit(0 if r.startswith("reset_failed") or any(x in r for x in ("preserve_failed", "ignored_untracked", "legacy_copy", "encrypt")) else 1)' \
      "$POOL_DIR/$b.lease" 2>/dev/null || continue
    log "pool: retrying reset of $b"; pool_release "$b" "$alias" || true
  done
  # A higher-index retire member must not hide a hole in slots 01..SIZE (browser slot 02).
  local missing=0 nn
  for nn in $(seq 1 "$POOL_SIZE" | xargs printf '%02d\n'); do
    lease members | grep -q "^$POOL_PREFIX-$nn-" || missing=1
  done
  if [ "$missing" = 1 ] || [ "$(lease members | wc -l | tr -d ' ')" -lt "$POOL_SIZE" ] || [ -n "$(lease rebuild-due 1800)" ]; then
    cmd_pool_provision >/dev/null || true; fi
}

# Rebuilt members use the upgraded bake; do not upgrade individual members past their unit manifest.
POOL_APT_OFF='set -e; set -- unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer
 timeout 180 systemctl disable --now "$@"
 for unit; do
   [ "$(systemctl show -p UnitFileState --value "$unit")" = disabled ]
   [ "$(systemctl show -p ActiveState --value "$unit")" = inactive ]
 done'

# Key-only SSH (PM 2026-11-28, rajiv:1795758543.955099): internet-exposed pool boxes offered root password login. Idempotent drop-in
# 00-hardening.conf (00- loads before 50-cloud-init.conf; first value wins), validated with sshd -t BEFORE the reload and reverted on
# failure; reload keeps established sessions. Prints SSH_HARDEN_OK or SSH_HARDEN_ALREADY; anything else is "not verified".
# Also written at first boot by the cloud-init write_files entry in the two host-key payloads below.
SSH_HARDEN='set -u; d=/etc/ssh/sshd_config.d; f=$d/00-hardening.conf; t=$f.new; old=
 eff() { sshd -T 2>/dev/null | grep -qx "$1"; }
 if [ -f "$f" ] && eff "passwordauthentication no" && eff "kbdinteractiveauthentication no" && eff "permitrootlogin without-password" && eff "kexalgorithms sntrup761x25519-sha512@openssh.com"; then echo SSH_HARDEN_ALREADY; exit 0; fi
 mkdir -p "$d" && printf "%s\n" "# Managed hardening: key-only SSH; 00- loads before 50-cloud-init.conf (PM 2026-11-28)." "PasswordAuthentication no" "KbdInteractiveAuthentication no" "PermitRootLogin prohibit-password" "# PQC-hybrid-only KEX (PM 2026-12-04, Rajiv-approved)." "KexAlgorithms sntrup761x25519-sha512@openssh.com" >"$t" && chmod 0644 "$t" || { echo SSH_HARDEN_WRITE_FAILED; exit 2; }
 if [ -f "$f" ]; then old=$f.prev; cp -p "$f" "$old"; fi
 mv -f "$t" "$f"
 if ! sshd -t 2>/dev/null; then if [ -n "$old" ]; then mv -f "$old" "$f"; else rm -f "$f"; fi; echo SSH_HARDEN_REFUSED_SSHD_T; exit 3; fi
 rm -f "$old"
 systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || { echo SSH_HARDEN_RELOAD_FAILED; exit 4; }
 eff "passwordauthentication no" && eff "kbdinteractiveauthentication no" && eff "permitrootlogin without-password" && eff "kexalgorithms sntrup761x25519-sha512@openssh.com" || { echo SSH_HARDEN_UNVERIFIED; exit 5; }
 echo SSH_HARDEN_OK'

# RTB_BAKE_SKIP_APT_UPGRADE=1 (explicit, logged opt-in, PM 2026-11-27): layers-only bake. The 2026-11-27 apt upgrade of the 11-20 runner
# snapshot changes exactly three unit files (open-vm-tools.service, snapd.service, vgauth.service), so an upgraded image can only be
# published together with the staged pool baseline rollout. Skipping the upgrade keeps the unit manifest equal to the baseline; the
# equality check below still runs and still refuses to publish an incompatible image.
pool_bake_packages() {
  local b="$1" candidate
  rssh "$b" "$POOL_APT_OFF" || return 1
  if [ "${RTB_BAKE_SKIP_APT_UPGRADE:-}" = 1 ]; then
    log "bake: apt upgrade SKIPPED (RTB_BAKE_SKIP_APT_UPGRADE=1); layers-only bake, unit manifest must still equal the pool baseline"
  else
  rssh "$b" 'export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
    timeout -k 30 300 apt-get -o Acquire::Retries=2 -o APT::Update::Error-Mode=any update &&
    timeout -k 30 1200 apt-get -o DPkg::Lock::Timeout=180 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold -y upgrade' || return 1
  rssh "$b" "$POOL_APT_OFF" || return 1
  fi
  # There is one active manifest per pool. Never publish an incompatible image or rebaseline from it over live members.
  candidate=$({ printf 'LG=0\n'; sed -n '/^unit_manifest() {/,/^}/p' "$RESET_SH"; printf 'unit_manifest\n'; } | rssh "$b" 'bash -s') || return 1
  [ -n "$candidate" ] || return 1
  if [ -s "$BASELINE_MANIFEST" ] && [ "$candidate" != "$(cat "$BASELINE_MANIFEST")" ]; then
    log "bake: upgraded image changes the unit manifest; staged image/baseline rollout required (nothing published)"
    return 1
  fi
}

# Layers every pool image carries so a (re)built member needs no per-run reinstall (Rajiv D0AMF0XE6TS ts 1795761393.980289):
#   /opt/rtb-node-<.nvmrc version>   /opt/hd-python-venv (main's modal requirements)   Playwright Chromium for the checkout's
#   pinned version   warm ~/.bun/install/cache (main's bun.lock).
# The bake box's ordinary `up` produces them (BOXPATH node ensure, lease_deps_cmd, py_setup_cmd); this only VERIFIES them and
# prints LAYER lines. Any missing layer fails the bake before the snapshot is published.
pool_bake_layers() {  # $1 bake box
  rssh "$1" "cd $WORKDIR && bash -s" <<'LAYERS'
set -e
nv=$(tr -d ' \t\v\r\n' < .nvmrc | tr -d 'v')
case "$nv" in [0-9]*.[0-9]*.[0-9]*) ;; *) echo "LAYER_FAIL .nvmrc=$nv is not x.y.z" >&2; exit 1;; esac
[ "$(/opt/rtb-node-$nv/bin/node -v)" = "v$nv" ] || { echo "LAYER_FAIL node v$nv missing" >&2; exit 1; }
echo "LAYER node=v$nv path=/opt/rtb-node-$nv size=$(du -sh /opt/rtb-node-$nv | cut -f1)"
V=/opt/hd-python-venv
"$V/bin/python" -c "import pytest, google.genai" 2>/dev/null || { echo "LAYER_FAIL $V lacks pytest/google.genai" >&2; exit 1; }
echo "LAYER venv=$V python=$($V/bin/python --version | cut -d' ' -f2) packages=$($V/bin/pip list 2>/dev/null | tail -n +3 | wc -l) size=$(du -sh $V | cut -f1)"
pw=$(grep -m1 '"version"' node_modules/playwright-core/package.json | sed 's/.*: *"\([0-9.]*\)".*/\1/')
revs=$(python3 -I - <<'PY'
import json, os
d = json.load(open('node_modules/playwright-core/browsers.json'))
want = {'chromium': 'chromium-%s', 'chromium-headless-shell': 'chromium_headless_shell-%s', 'ffmpeg': 'ffmpeg-%s'}
base = '/root/.cache/ms-playwright'
out = []
for b in d['browsers']:
    if b['name'] in want:
        p = os.path.join(base, want[b['name']] % b['revision'])
        if not os.path.isdir(p) or not os.listdir(p):
            raise SystemExit('LAYER_FAIL playwright browser missing: ' + p)
        out.append('%s=%s' % (b['name'], b['revision']))
print(' '.join(out))
PY
) || exit 1
echo "LAYER playwright=$pw $revs path=/root/.cache/ms-playwright size=$(du -shL /root/.cache/ms-playwright | cut -f1)"
n=$(ls /root/.bun/install/cache 2>/dev/null | wc -l)
[ "$n" -gt 0 ] || { echo "LAYER_FAIL bun cache empty" >&2; exit 1; }
echo "LAYER bun_cache=/root/.bun/install/cache entries=$n size=$(du -sh /root/.bun/install/cache | cut -f1) lock=$(sha256sum bun.lock | cut -c1-12)"
LAYERS
}

# Bake: snapshot a box that `up --owner pool-bake --branch main --no-pool --allow-ephemeral` just built as the pool image.
cmd_pool_bake() {
  local b="${1:?box}" id head
  [[ "$b" =~ ^rtb-pool-bake-[0-9]{8}-[0-9]{6}$ ]] || die "pool-bake expects an rtb-pool-bake-* box (up --owner pool-bake --branch main --no-pool --allow-ephemeral)"
  # The image label follows the box TYPE, never a default: a cx33 bake labels rtb-tpool-image, a cx43 bake rtb-pool-image.
  local btype; btype=$(hc server describe "$b" -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["server_type"]["name"])') || die "bake: type unknown"
  case "$btype" in cx33) pool_kind_set test;; cx43) pool_kind_set browser;; *) die "bake: unsupported type $btype";; esac
  log "bake: $b is $btype -> $POOL_KIND pool image (label $POOL_IMAGE_LABEL)"
  head=$(rssh "$b" "git -C $WORKDIR rev-parse HEAD") || die "bake: cannot read head"
  printf '%s\n' "$MOTD91_DISABLE" | rssh "$b" 'bash -s' >&2 || log "bake: MOTD91 REFUSED: 91 hook NOT disabled (chain not verified; see MOTD91_REFUSED line); not reported as applied"
  rssh "$b" "$SSH_HARDEN" >&2 || die "bake: key-only sshd hardening not verified; image not published"
  pool_bake_packages "$b" || die "bake: package/manifest verification UNAVAILABLE; image not published"
  local layers; layers=$(pool_bake_layers "$b") || die "bake: baked layers missing or unverifiable; image not published"
  printf '%s\n' "$layers" | sed 's/^/bake: /' >&2
  local lnode lpw
  lnode=$(printf '%s\n' "$layers" | sed -n 's/^LAYER node=v\([0-9.]*\) .*/\1/p' | head -n1)
  lpw=$(printf '%s\n' "$layers" | sed -n 's/^LAYER playwright=\([0-9.]*\) .*/\1/p' | head -n1)
  rssh "$b" "set -e; cd $WORKDIR; git update-ref refs/rtb/baked HEAD; \
    cat modal/requirements.txt modal/audio/requirements.txt modal/docx/requirements.txt 2>/dev/null | sha256sum | cut -c1-16 > /root/.rtb-req-sum; \
    mkdir -p /root/.cache; [ -e /root/.cache/ms-playwright ] || ln -s /home/runner/.cache/ms-playwright /root/.cache/ms-playwright; \
    rm -f /dev/shm/rtb_key /root/.rtb-branch; rm -rf /dev/shm/rtb-logs.* /var/lib/rtb; git config --global --unset-all core.sshCommand || true; \
    git checkout -q --detach HEAD; git for-each-ref --format='%(refname)' refs/heads | xargs -r -n1 git update-ref -d; \
    rm -f /root/.bash_history; cloud-init clean --logs --machine-id; rm -f /etc/ssh/ssh_host_*; sync; echo BAKE_PREP_OK" || die "bake prep failed"
  lent_fence_name "$b" || die "pool bake refused: $b is a CI runner or lent box"
  hc server shutdown "$b" >/dev/null || die "shutdown failed"
  local i; for i in $(seq 1 30); do [ "$(hc server describe "$b" -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["status"])')" = off ] && break; sleep 5; done
  id=$(hcloud server create-image --type snapshot --description "$POOL_PREFIX-$(date +%s)" --label "$POOL_IMAGE_LABEL=true" \
    --label "built_at=$(date +%s)" --label "repo_head=${head:0:12}" --label "layer_node=${lnode:-unknown}" --label "layer_playwright=${lpw:-unknown}" "$b" 2>&1 | sed -n 's/^Image \([0-9][0-9]*\) created.*/\1/p')
  [[ "$id" =~ ^[0-9]+$ ]] || die "create-image failed"
  log "pool image $id created from $b (repo head ${head:0:12})"; cmd_down "$b"
  echo "POOL_IMAGE=$id"
}

caller_identity() {
  # Older proxy launchers set --name on the agent process but export no identity.
  # Inspect ONLY our ancestry; never enumerate or print unrelated command lines.
  python3 -I - <<'CALLERID'
import os, pathlib, re, shlex, subprocess
p = os.getppid()
for _ in range(24):
    try:
        out = subprocess.run(['ps','-p',str(p),'-o','ppid=','-o','command='], capture_output=True,text=True,timeout=2)
        parent, command = out.stdout.strip().split(None, 1)
        args = shlex.split(command)
        executable = pathlib.Path(args[0]).name
        if executable in ('claude', 'openclaude', 'claude-code') or '/claude/versions/' in args[0]:
            for flag, prefix in (('--name',''), ('--session-id','pm-')):
                if flag in args:
                    value = args[args.index(flag)+1]
                    if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,119}', value):
                        print(prefix+value); raise SystemExit(0)
        p = int(parent)
        if p < 2: break
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        break
raise SystemExit(1)
CALLERID
}

owner_identity() {
  local requested="${1:-}" epoch="${MOP_SLOT_EPOCH:-${SLOT_EPOCH:-}}" slot="${MOP_SLOT_ID:-${SLOT_ID:-}}"
  if [ -n "${PROXY_AGENT_NAME:-}" ]; then
    # The QA runner (remote-qa-spec.sh) generates its own qa-* owner for the fenced QA pool lane (RTB_QA_POOL=1
    # requires a qa-* owner); keep it, or every proxy lane's Route B/C dies with QA_BOX_NOT_ACQUIRED (5 Dec 14986fer6).
    case "$requested" in qa-*) printf '%s\n' "$requested"; return;; esac
    if [ -n "$requested" ] && [ "$requested" != pm-agent ] && [ "$requested" != "$PROXY_AGENT_NAME" ]; then
      log "OWNER_OVERRIDDEN given=$requested using=$PROXY_AGENT_NAME"
    fi
    printf '%s\n' "$PROXY_AGENT_NAME"; return
  fi
  case "$requested" in
    *-epoch-*) printf '%s\n' "$requested"; return;;
    slot[0-9]*|slot-[0-9]*)
      if [ -n "$epoch" ]; then printf '%s-epoch-%s\n' "$requested" "$epoch"
      else log "OWNER_LEGACY $requested: epoch unavailable; preserving legacy identity"; printf '%s\n' "$requested"; fi
      return;;
    pm-agent|'') ;;
    *) printf '%s\n' "$requested"; return;;
  esac
  if [ -n "$slot" ] && [ -n "$epoch" ]; then
    printf 'slot-%s-epoch-%s\n' "$slot" "$epoch"; return
  fi
  if [ -n "${RTB_AGENT_ID:-${CLAUDE_SESSION_ID:-}}" ]; then
    printf 'pm-%s\n' "${RTB_AGENT_ID:-$CLAUDE_SESSION_ID}"; return
  fi
  local inferred
  inferred=$(caller_identity 2>/dev/null) && { printf '%s\n' "$inferred"; return; }
  # Never reject or invent a per-command identity for an unchanged caller.
  # Existing aliases retain their recorded owner; release resolves the alias directly.
  log "OWNER_LEGACY ${requested:-pm-agent}: stable caller identity unavailable; preserving legacy behavior"
  printf '%s\n' "${requested:-pm-agent}"
}

priority_for() {  # PR ISSUE -> priority source; unavailable labels stay untagged, never invented
  python3 -I - "$REPO" "${1:-}" "${2:-}" <<'PRIORITYEOF'
import json, re, subprocess, sys
repo, pr, issue = sys.argv[1:]
def view(kind, number, fields):
    try:
        r = subprocess.run(['gh', kind, 'view', str(number), '-R', repo, '--json', fields], capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
def tier(d):
    labels = [x.get('name', '').lower() for x in d.get('labels', [])]
    tiers = sorted(re.sub(r'^priority:', '', x) for x in labels if re.fullmatch(r'(priority:)?p[0-3]', x))
    if 'hotfix' in labels: tiers.append('p0'); tiers.sort()
    return tiers[0] if tiers else ''
if pr:
    d = view('pr', pr, 'labels,closingIssuesReferences')
    p = tier(d)
    if p: print(p, 'pr-label'); sys.exit(0)
    priorities = [tier(view('issue', x['number'], 'labels')) for x in d.get('closingIssuesReferences', [])]
    priorities = sorted(x for x in priorities if x)
    if priorities: print(priorities[0], 'closing-issue'); sys.exit(0)
if issue:
    p = tier(view('issue', issue, 'labels'))
    if p: print(p, 'issue-label'); sys.exit(0)
print('-', 'none')
PRIORITYEOF
}

prio_num() { case "$1" in p0|P0|hotfix) echo 3;; p1|P1) echo 2;; p2|P2) echo 1;; *) echo 0;; esac; }

# Pool path of `up`: lease, preempt (after grace) or queue. Exit 3 = ephemeral reservation granted (--allow-ephemeral only).
pool_up() {  # owner branch head pr exp ttl_s prio_n wait_s
  local owner="$1" branch="$2" head="$3" pr="$4" exp="$5" ttl_s="$6" pn="$7" wait_s="$8"
  local eph_owned out rc b lid alias g victim deadline ticket="-" t0=$SECONDS last_pos="" flags="" delay=2 remaining
  local borrowed=0 bout brc last_borrow=""
  [ -n "$ALLOW_EPH" ] && flags="--allow-ephemeral"; [ -n "$POOL_SKIP" ] && flags="$flags --no-pool"
  # Tickets are tied to the top-level script pid ($$; bash 3.2 has no BASHPID). If that script is killed, the
  # ledger drops the ticket and this (possibly orphaned) waiter exits at its next iteration instead of acquiring later.
  local me=$$
  rtb_wait_state QUEUED   # no lease yet; a waiter must not read this as a missing receipt
  trap '[ "$ticket" != - ] && lease cancel "$ticket" >/dev/null 2>&1' EXIT
  pool_wait_expired() {
    # Cancel while pool_up's local ticket is still in scope; EXIT can run after it unwinds.
    trap - EXIT
    [ "$ticket" = - ] || lease cancel "$ticket" >/dev/null 2>&1
    printf '%s\n' "$1" >&2
    return 75
  }
  while :; do
    kill -0 $$ 2>/dev/null || exit 143
    eph_owned=$(owner_inv_file "$owner")
    out=$(lease acquire2 "$owner" "$ttl_s" "$pn" "$eph_owned" "$me" "$ticket" $flags); rc=$?
    # rc 7 keeps the fresh owner inventory for the borrow attempt below (no second provider call per poll).
    [ "$eph_owned" = - ] || [ "$rc" = 7 ] || /bin/rm -f "$eph_owned"
    case "$rc" in
      0) trap - EXIT; break;;
      3) trap - EXIT; POOL_RESID=${out#FALLBACK }; return 3;;
      4) trap - EXIT; die "owner cap reached: '$owner' already holds ${out#OWNER_CAP } boxes (max 2 per owner, incl. unresolved creates); \`down\` one first";;
      5) log "provider inventory unavailable: counted as OCCUPIED (fail closed)";;
      6) read -r _ b victim deadline ticket <<<"$out"
         now=$(date +%s)
         if [ "$now" -lt "$deadline" ]; then
           remaining=$((wait_s - (SECONDS-t0)))
           [ "$remaining" -gt 0 ] || { pool_wait_expired "RTB_POOL_BUSY: preemption grace exceeded ${wait_s}s (owner=$owner code=POOL_FULL)"; return $?; }
           log "pool full: preempting lower-priority lease $victim on $b after grace ($((deadline-now))s)"
           [ "$remaining" -ge $((deadline-now)) ] && sleep $((deadline-now)) || sleep "$remaining"
           [ $((SECONDS-t0)) -lt "$wait_s" ] || { pool_wait_expired "RTB_POOL_BUSY: preemption grace exceeded ${wait_s}s (owner=$owner code=POOL_FULL)"; return $?; }
           continue
         fi
         # Collect the handoff immediately: never apply the queue-wait timeout between a release that HANDED this
         # ticket a lease and the acquire that claims it (2026-10-29: that exit 75 orphaned unactivated leases).
         pool_release "$b" "$victim" --preempt "$ticket" || true; continue;;
      7) read -r _ ticket pos qahead qlive qttl <<<"$out"
         # CI-runner lending (off by default; see lent_active): the queue HEAD takes an idle lent CI runner before any cx43 borrow.
         if [ "$POOL_KIND" = test ] && [ -z "$POOL_SKIP" ] && [ "$ticket" != - ] && [ "${pos:-}" = 1 ] && lent_active; then
           if lalias=$(lent_grant "$owner"); then
             [ "$eph_owned" = - ] || /bin/rm -f "$eph_owned"
             trap - EXIT; lease cancel "$ticket" >/dev/null 2>&1
             log "lent CI runner $lalias serves queued owner=$owner (ticket $ticket left the queue)"
             lent_up "$lalias" "$owner" "$branch" "$head" "$exp"; return $?
           fi
         fi
         # Cross-pool borrow (Rajiv C0ALZJHGE49 thread 1793983769.601799, ts 1793984609.236429 "do it"): a TEST lease that
         # would queue borrows a FREE cx43 browser box iff it heads the test queue and >= 2 browser boxes stay free. The
         # decision is made by the ledger under both locks (test then browser); anything but BORROWED keeps queueing.
         if [ "$POOL_KIND" = test ] && [ "${RTB_BORROW:-1}" != 0 ] && [ -z "$POOL_SKIP" ] && [ "$eph_owned" != - ] && [ "$ticket" != - ]; then
           bout=$(lease borrow "$owner" "$ttl_s" "$pn" "$eph_owned" "$me" "$ticket" "$RTB_STATE/pool" 2>/dev/null); brc=$?
           /bin/rm -f "$eph_owned"
           if [ "$brc" = 0 ] && [[ "$bout" =~ ^BORROWED\ rtb-pool-[0-9]{2}-[0-9]{6}\ [0-9a-f]{16}\ rtbl-[0-9a-f]{16}-[0-9]{6}\ [1-9][0-9]*$ ]]; then
             trap - EXIT; borrowed=1; out="LEASE ${bout#BORROWED }"; break
           fi
           [ "$brc" = 0 ] && log "borrow: unexpected ledger answer '$bout' (fail closed: staying queued)"
           [ "$bout" = "$last_borrow" ] || { log "borrow: ${bout:-NO_BORROW rc=$brc} (staying queued)"; last_borrow="$bout"; }
         else
           [ "$eph_owned" = - ] || /bin/rm -f "$eph_owned"
         fi
         [ "$pos" = "$last_pos" ] || { log "pool full, no lower-priority lease: queued (P-tier $pn, position $pos)"; last_pos=$pos; }
         # One machine-readable status line per poll so callers WAIT instead of re-running `up` (2026-10-29).
         echo "RTB_QUEUE position=${pos:-?} waiters_ahead=${qahead:-?} live_leases=${qlive:-?} soonest_ttl_s=${qttl:-?} ticket=$ticket (this call keeps waiting; do not rerun up)" >&2;;
      11) die "${out:-BURST_PENDING}: existing reservation is reconcile-only; do not retry with a new name";;
      12) local rid slot burst_name
          read -r _ rid slot burst_name ticket <<<"$out"
          lease burst-dispatch "$rid" || die "burst reservation dispatch refused; custody kept"
          RTB_BURST_RESID="$rid" pool_create_one "$slot" || die "burst provisioning incomplete/UNKNOWN; reservation retained (run pool-pending; no retry)"
          continue;;
      8) die "pool ledger was upgraded mid-run; rerun \`up\`";;
      10) trap - EXIT; die "owner '$owner' already ${out#DUPLICATE_QUEUE * } and the pool is contended: use that lease (BOX=) or \`down\` it first; no second queue entry";;
      *) trap - EXIT; die "pool lease ledger failed: $out";;
    esac
    remaining=$((wait_s - (SECONDS-t0)))
    if [ "$remaining" -le 0 ]; then
      if [ "$rc" = 5 ]; then
        pool_wait_expired "RTB_POOL_BUSY: UNAVAILABLE provider inventory at ${wait_s}s (owner=$owner)"
      else
        pool_wait_expired "RTB_POOL_BUSY: no pool box within ${wait_s}s (owner=$owner tier=$pn code=POOL_FULL); rerun \`up\` to requeue"
      fi
      return $?
    fi
    [ "$delay" -le "$remaining" ] && sleep "$delay" || sleep "$remaining"
    [ "$delay" -ge 20 ] || { delay=$((delay * 2)); [ "$delay" -le 20 ] || delay=20; }
  done
  read -r _ b lid alias g <<<"$out"
  if [ "$borrowed" = 1 ]; then
    # The lease lives in the BROWSER ledger: prepare/quarantine/release below (and every later alias command, `down`,
    # reap) use the browser pool's ledger, baseline, QA-tools pin and normal reset. Bootstrap = the same pool_prepare a
    # tpool box gets (fence helpers, activate, deploy key, exact checkout, bun deps, CI-mirror venv) + the cx33 profile.
    pool_kind_set browser; RTB_BORROW_PROFILE="$BORROW_PROFILE"; boxpath_set
    log "BORROWED browser pool box $b as $alias for test owner=$owner (test pool full; >=2 browser boxes stay free)"
  fi
  log "leased pool box $b as $alias (owner=$owner tier=$pn gen=$g ttl=${ttl_s}s)"
  rtb_wait_state LEASED
  pool_prepare "$b" "$branch" "$head" "$g" "$alias"; local prc=$?
  if [ $prc != 0 ]; then
    if [ $prc = 5 ]; then log "pool: $b quarantined at activation; requeueing"
    else log "pool: prepare failed on $b; releasing (fenced reset) and requeueing"; pool_release "$b" "$alias" >/dev/null 2>&1 || true; fi
    if [ "$borrowed" = 1 ]; then pool_kind_set test; RTB_BORROW_PROFILE=""; boxpath_set; FENCE_GEN=0; fi
    pool_up "$@"; return $?
  fi
  local got; got=$(rssh "$b" "git -C $WORKDIR rev-parse HEAD") || got=''
  if ! [[ "$got" =~ ^[0-9a-f]{40}$ ]] || { [ -n "$head" ] && [ "$got" != "$head" ]; }; then
    log "pool: $b checkout is $got, not the pinned head $head; releasing"; pool_release "$b" "$alias" >/dev/null 2>&1 || true
    die "exact-head checkout failed on pool box (wanted $head)"
  fi
  mux_on "$b"
  rtb_provider_receipt "${RTB_REQUESTED_PROVIDER:-$PROVIDER}" hetzner "$owner" "$got" "${RTB_FALLBACK_REASON:-}" acquired || log 'provider receipt unavailable'
  rtb_up_output "$alias" hetzner-pool "$(box_ip "$b")" "$branch" "$got" "$exp" "$b" "$g" "$borrowed"
}

# Fail closed: unknown inventory = at cap.
count_boxes() {
  inv_invalidate; inventory 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null || echo "$CAP"; }
all_box_names() { inventory 2>/dev/null | python3 -c 'import json,sys; print(" ".join(s["name"] for s in json.load(sys.stdin)))' 2>/dev/null; }

cmd_reap() {
  # Mac timer shares this entrypoint; receipts outlive the proof box and retain failed cleanup for retry.
  local qa_modal_helper="$HOME/.claude/scripts/remote-qa-modal.py"
  if [ -f "$qa_modal_helper" ]; then
    python3 -I "$qa_modal_helper" reap || log "QA Modal expiry cleanup failed; retained for retry"
  fi
  # Spend ledger (Rajiv 2026-10-27 DM thread 1793105971.258469): one row per live box per reap (every 10 min via launchd).
  # cost/remote-box-spend.py derives server-hours from created .. last-seen. Never blocks reap.
  local inv pinv; inv_invalidate; inv=$(inventory) || { log "reap: server list failed"; return 1; }
  # Pool boxes are ledgered too (never reaped by TTL): merged only into the ledger write below.
  pinv=$(pool_inventory 2>/dev/null) || pinv='[]'
  printf '%s\n\x1e\n%s\n' "$inv" "$pinv" | python3 -c '
import json,sys,time,datetime,os
p=os.path.expanduser("~/.claude/state/rtb-spend-ledger.tsv"); now=int(time.time())
rows=[]
for part in sys.stdin.read().split("\x1e"):
    part=part.strip()
    if part: rows+=json.loads(part)
with open(p,"a") as f:
    for s in rows:
        c=int(datetime.datetime.fromisoformat(s["created"].replace("Z","+00:00")).timestamp())
        # hcloud v1.58 -o json has NO top-level "location" and an EMPTY datacenter.location.name; the create-time
        # location label is authoritative, the API fields are kept as fallbacks for older CLIs.
        loc=(s.get("location") or {}).get("name") or ((s.get("datacenter") or {}).get("location") or {}).get("name") or s["labels"].get("location","")
        f.write("%d\t%s\t%s\t%d\t%s\n"%(now,s["name"],s["server_type"]["name"],c,loc))' || log "spend ledger write failed (continuing)"
  printf '%s' "$inv" | python3 -c '
import json,sys,datetime
now=int(sys.argv[1])
for s in json.load(sys.stdin):
    exp=int(s["labels"].get("expires_at","0") or 0)
    age=now-datetime.datetime.fromisoformat(s["created"].replace("Z","+00:00")).timestamp()
    if (exp and now>exp) or age>3*3600: print(s["name"])' "$(date +%s)" | while read -r n; do
    lent_fence_name "$n" || continue
    log "reaping expired $n"; hc server delete "$n" >/dev/null && { cleanup_box_pin "$n"; /bin/rm -f "$(ip_cache "$n")"; lease eph-gone "$n" >/dev/null 2>&1; }; done; inv_invalidate
  # Pool: reset expired leases / retry quarantined boxes; slot (re)creation only from the timer/explicit reap,
  # never inside `up` (it takes minutes).
  local k
  for k in browser test; do
    pool_kind_set "$k"
    if [ "${1:-}" = from-up ]; then
      [ -s "$POOL_DIR/members" ] || continue
      lease expire >/dev/null 2>&1; lease preempt-sweep >/dev/null 2>&1; pool_finish_orphans   # mark + fence; finish orphans
    else pool_maintain; fi
  done
  pool_kind_set browser   # ephemeral create records live in the original ledger
  # Ephemeral create records: reconcile against a FRESH inventory only (unknown inventory never drops a record). Only a
  # CREATED record whose box is gone is dropped; an unresolved create is kept regardless of age/PID (CTO REVISE v2 P1).
  # Both ledgers: a test-pool `up --allow-ephemeral` records its reservation in the test ledger.
  for k in browser test; do
    pool_kind_set "$k"; [ -d "$POOL_DIR" ] || continue
    printf '%s' "$inv" | python3 -c 'import json,sys;print("\n".join(s["name"] for s in json.load(sys.stdin)))' > "$POOL_DIR/.live-names" \
      && lease eph-reconcile "$POOL_DIR/.live-names" >/dev/null 2>&1
  done
  pool_kind_set browser
}

# Mirrors CI python-modal job (.github/workflows/ci.yml): per-job venv at /tmp/hd-python-venv, system python3,
# modal+audio requirements in one pip call, docx requirements in a SEPARATE call (combining all three is ResolutionImpossible).
# pytest is ensured explicitly; venv/bin is first on BOXPATH so subprocess `python`/`pytest` resolve to it.
py_setup_cmd() { cat <<'PYEOF' | sed "s/2026.10.18/${CERTIFI_PIN:-2026.10.19}/g"
set -e; cd /work/heydonna-app
export PIP_DISABLE_PIP_VERSION_CHECK=1
python3 --version
# The venv lives OUTSIDE /tmp (survives boot-time /tmp cleaning and pool resets) and is baked into the pool image at
# /opt/hd-python-venv (Rajiv D0AMF0XE6TS ts 1795761393.980289). An existing venv (/opt, else the legacy /tmp one) gets
# requirement DELTAS only (pip skips what is satisfied); a box with none builds it once. BOXPATH puts /opt first, /tmp second.
if [ -x /opt/hd-python-venv/bin/python ]; then V=/opt/hd-python-venv
elif [ -x /tmp/hd-python-venv/bin/python ]; then V=/tmp/hd-python-venv
elif [ -w /opt ]; then V=/opt/hd-python-venv
else V=/tmp/hd-python-venv; fi
# CI python-modal job parity: modal+audio requirements in one pip call, docx in a SEPARATE call (all three together is
# ResolutionImpossible). Every step returns explicitly: errexit is off for a function used in an || list.
pyenv_install() {
  $V/bin/python -c "import importlib.metadata as m; assert m.version('pip') == '26.2.2' and m.version('certifi') == '2026.10.18'" 2>/dev/null \
    || $V/bin/python -m pip install --upgrade pip==26.2.2 certifi==2026.10.18 || return 1
  $V/bin/pip install -q -r modal/requirements.txt -r modal/audio/requirements.txt || return 1
  [ ! -f modal/docx/requirements.txt ] || $V/bin/pip install -q -r modal/docx/requirements.txt || return 1
  $V/bin/python -c "import pytest, google.genai" 2>/dev/null || $V/bin/pip install -q pytest google-genai || return 1
  $V/bin/python -c "import pytest, google.genai; print('PYENV_OK pytest', pytest.__version__)" || return 1
}
py_t0=$(date +%s)
if [ -x $V/bin/python ]; then
  echo "PYENV_DELTA venv=$V (existing venv: requirement deltas only)"
  pyenv_install || { echo "PYENV_DELTA_FAILED venv=$V; rebuilding it from scratch" >&2; python3 -m venv --clear $V; pyenv_install; }
else
  echo "PYENV_BUILD venv=$V (no venv on this box yet)"
  python3 -m venv --clear $V
  pyenv_install
fi
echo "PYENV_SECONDS=$(( $(date +%s) - py_t0 )) venv=$V"
$V/bin/python -m pip --version
$V/bin/python -c "import certifi; print('certifi', certifi.__version__, 'path=', certifi.where()); assert certifi.__version__ == '2026.10.18'"
# Mirror ci.yml python-contracts "CI parallel workflow contracts": pinned Bun + setup-bun proof bundle + Node 24.
# Each piece is skipped when it is already present and verified (baked image), so a normal run downloads nothing.
BUN_PIN=$(grep -m1 -oE 'bun-version: [0-9.]+' .github/workflows/ci.yml | awk '{print $2}'); BUN_PIN=${BUN_PIN:-1.4.2}
if [ "$(bun --version 2>/dev/null)" != "$BUN_PIN" ]; then curl -fsSL https://bun.sh/install | bash -s "bun-v$BUN_PIN" >/dev/null; fi
P=/opt/rtb-bun-proof; U=$P/upstream; mkdir -p $U/dist/setup $P/node
SHA=0c5077e51419868618aeaa5fe8019c62421857d6; URL=https://raw.githubusercontent.com/oven-sh/setup-bun/$SHA
C="curl --fail -sS -L --retry 3 --retry-all-errors --max-time 60"
ACT_SHA=c8501315148e6a0c33fa44da6f119753ec683bafb8889bb917cf36029b6cb00b
IDX_SHA=d73f090f8a0ae3e2d4e874ccc1986a87530ef7861e2cb5fccd6f9d764b3a8133
if ! { echo "$ACT_SHA  $U/action.yml" | sha256sum --check --status && echo "$IDX_SHA  $U/dist/setup/index.js" | sha256sum --check --status; } 2>/dev/null; then
  $C $URL/action.yml -o $U/action.yml; $C $URL/dist/setup/index.js -o $U/dist/setup/index.js
fi
echo "$ACT_SHA  $U/action.yml" | sha256sum --check
echo "$IDX_SHA  $U/dist/setup/index.js" | sha256sum --check
echo $SHA > $U/UPSTREAM_SHA; echo $IDX_SHA > $U/DIST_SHA256
if [ "$($P/node/bin/node --version 2>/dev/null)" != v24.10.0 ]; then
  $C https://nodejs.org/dist/v24.10.0/node-v24.10.0-linux-x64.tar.xz -o /tmp/rtb-node24.tar.xz
  echo "2642f4428869aca32443660fd71b3918e2be1277a899bdcaeb64c93b54b5af17  /tmp/rtb-node24.tar.xz" | sha256sum --check
  tar -xJf /tmp/rtb-node24.tar.xz --strip-components=1 -C $P/node
fi
# Playwright Chromium for the checkout's pinned @playwright/test (a no-op when that revision is already cached).
(PATH=$V/bin:$PATH npx --no-install playwright install chromium >/dev/null 2>&1 && echo PLAYWRIGHT_CHROMIUM_OK) || echo PLAYWRIGHT_CHROMIUM_SKIPPED
echo "BUN_PROOF_OK bun=$($HOME/.bun/bin/bun --version 2>/dev/null || bun --version) node=$($P/node/bin/node --version)"
PYEOF
}

# cx33 test-box profile (8 GB RAM). Matches CI (.github/workflows/ci.yml @origin/main): tsc heaps 4096/6144, vitest
# 2 workers. The Vitest-version-aware npx wrapper lives in BOXPATH (RTB_VITEST_CAP), not in this baked file.
CX33_PROFILE='RTB_NODE_HEAP_MB=6144
export VITEST_MAX_FORKS=2'
deps_cmd() { echo "$BOXPATH; (command -v bun >/dev/null && bun install --frozen-lockfile 2>&1 | tail -5) || npm ci --no-audit --no-fund 2>&1 | tail -5"; }

# Run after checkout on either provider; never record a hash for a failed install.
lease_deps_cmd() {
  [ "${1:-}" = mac ] || printf '%s\n' "$BOXPATH"
  cat <<'RTBDEPS'
set -eo pipefail
hash=$(cat bun.lock package.json | sha256sum | cut -d' ' -f1)
old=$(cat /root/.rtb-deps-lockhash 2>/dev/null || true)
if [ "$hash" = "$old" ]; then
  printf 'rtb: deps lockhash=%s action=reuse tsc_cache=kept\n' "$hash" >&2
else
  : > /root/.rtb-deps-lockhash
  if ! bun install --frozen-lockfile; then
    printf 'rtb: dependency frozen install failed lockhash=%s\n' "$hash" >&2
    exit 1
  fi
  python3 -I -c 'import pathlib; root = pathlib.Path(".tsc-cache"); assert not root.is_symlink(), "tsc cache root is a symlink"; [p.unlink() for p in root.rglob("*.tsbuildinfo") if p.is_file() and not p.is_symlink()]'
  printf '%s\n' "$hash" > /root/.rtb-deps-lockhash
  printf 'rtb: deps lockhash=%s action=reinstall tsc_cache=cleared\n' "$hash" >&2
fi
RTBDEPS
}

# SERVER TYPE BAN (Rajiv D0AMF0XE6TS thread 1796007037.323359, ts 1796008468.827909, 2026-11-30: "Remove the ccx33/cpx41/cx53
# fallback. instead pre-empt a low priority remote box instead. ban ccx33, cpx41 and cx53 as well. we do not need fallbacks with
# preemption."). This script creates a server ONLY as cx43 (browser/QA) or cx33 (test); ccx*, cpx*, cx53 and every other type are
# BANNED and refused before any provider call. There is no type fallback and no location fallback: when the one allowed
# placement is rejected the create is refused (a request that cannot get a box waits in the pool queue and may PREEMPT a strictly
# lower-priority lease through the existing preempt path; it never upsizes or switches family).
rtb_create_type_guard() { # $1 type; rc 0 allowed, rc 1 banned (logged)
  case "${1:-}" in cx43|cx33) return 0;; esac
  log "SERVER_TYPE_BANNED type=${1:-<empty>}: only cx43 (browser) and cx33 (test) may be created; ccx33, cpx* and cx53 are banned; no create attempted"
  return 1
}
rtb_placement_rejected() { # $1 stderr file. Definite "not created".
  grep -qE '\(resource_unavailable[,)]|error during placement|unsupported location' "$1"
}
# RTB_FALLBACK_GATE_END

cmd_up() (
  umask 077
  local owner="" pr="" issue="" prio_source=explicit branch="" requested_head="" mop_ref="" ttl="${RTB_DEFAULT_TTL:-60m}" type="$POOL_TYPE" type_explicit=0 no_fallback=0 priority="" priority_explicit=0 no_pool=0
  ALLOW_EPH=""
  while [ $# -gt 0 ]; do case "$1" in
    --owner) owner="$2"; shift 2;; --pr) pr="$2"; shift 2;; --issue) issue="$2"; shift 2;; --branch) branch="$2"; shift 2;; --head) requested_head="$2"; shift 2;; --mop-ref) mop_ref="$2"; shift 2;;
    --ttl) ttl="$2"; shift 2;; --type) type="$2"; type_explicit=1; shift 2;; --provider) PROVIDER="$2"; shift 2;;
    --priority) priority="$2"; priority_explicit=1; shift 2;; --no-pool) no_pool=1; shift;;
    --allow-ephemeral) ALLOW_EPH=1; shift;;
    --no-ephemeral) shift;;   # the default now; accepted for callers that already pass it
    --wait) [[ "${2:-}" =~ ^[0-9]+$ ]] || die "--wait needs seconds"; RTB_QUEUE_WAIT_S="$2"; shift 2;;
    --no-fallback) no_fallback=1; shift;; *) die "unknown arg $1";; esac; done
  owner=$(owner_identity "$owner") || return 2
  [ -z "$requested_head" ] || [[ "$requested_head" =~ ^[0-9a-f]{40}$ ]] || die "--head requires an exact 40-hex commit"
  [ -z "$requested_head$mop_ref" ] || [ -z "$requested_head" ] || [ -z "$mop_ref" ] || die "--head and --mop-ref are incompatible"
  if [ -n "$requested_head" ] && [ -z "$branch$pr" ]; then branch=main; fi
  if [ -n "$mop_ref" ]; then
    [[ "$mop_ref" =~ ^[0-9a-f]{40}$ ]] || die "--mop-ref requires an exact 40-hex commit"
    [ -z "$pr$branch${RTB_QA_HEAD:-}${RTB_QA_POOL:-}" ] && [ "$no_pool" = 1 ] && [ -n "$ALLOW_EPH" ] || die "--mop-ref requires --no-pool --allow-ephemeral and no PR, branch or QA mode"
    branch="mop-$mop_ref"
  else
    [ -n "$pr$branch" ] || die "--pr or --branch required"
  fi
  # Pool kind (Rajiv C0ALZJHGE49 thread 1793299570.404429, ts 1793362516.521459 / 1793362672.793199): browser/QA lanes ->
  # cx43 BROWSER pool; every other (test) owner -> cx33 TEST pool once it has members (until then the cx43 pool, unchanged).
  case "$owner" in
    qa-*|pool-bake) pool_kind_set browser;;
    *) if [ -n "${RTB_QA_POOL:-}${RTB_QA_HEAD:-}" ]; then pool_kind_set browser
       elif [ -n "${RTB_POOL_KIND:-}" ]; then pool_kind_set "$RTB_POOL_KIND"
       elif tpool_ready; then pool_kind_set test
       else pool_kind_set browser; fi;;
  esac
  [ "$type_explicit" = 1 ] || type="$POOL_TYPE"
  # Keep box classification independent of the ephemeral reservation-ledger switch below.
  local box_class=browser
  if [ "$type" = cx33 ] || [ "$POOL_KIND" = test ]; then box_class=test; fi
  log "pool kind: $POOL_KIND ($POOL_TYPE, $POOL_PREFIX-NN)"
  if [ "$no_fallback" = 1 ] && [ "$PROVIDER" != hetzner ]; then
    die "no_fallback_requires_provider_hetzner"
  fi
  priority=$(printf '%s' "$priority" | tr 'A-Z' 'a-z')
  case "$priority" in ""|p0|p1|p2|p3|hotfix|test) ;; *) die "--priority must be p0|p1|p2|p3|hotfix|test";; esac
  if [ "$priority_explicit" != 1 ]; then
    read -r priority prio_source <<<"$(priority_for "$pr" "$issue")"
    [ "$priority" != - ] || priority=""
  fi
  export RTB_PRIO_SOURCE="$prio_source"
  log "priority=${priority:-untagged} prio_source=$prio_source owner=$owner"
  local up_kind="$POOL_KIND"; cmd_reap from-up; pool_kind_set "$up_kind"   # reap walks both pools
  # Pool eligibility. QA/browser lanes (owner qa-*, RTB_QA_HEAD) are NOT on the pool yet (pending CTO acceptance of the
  # lease fences; C0ALZJHGE49 thread 1793248804.396899) and keep their ephemeral path; pool-bake builds the image.
  POOL_SKIP=""; local implicit_eph=""
  # Bounded QA pool lane (CTO C0ALZJHGE49 ts 1793272875.383349): RTB_QA_POOL=1 puts a qa-* owner on the SAME fenced pool
  # lease (cap, generation, priority, preemption; no ephemeral fallback). Without it, QA keeps its ephemeral path.
  if [ "${RTB_QA_POOL:-}" = 1 ]; then
    case "$owner" in qa-*) ;; *) die "RTB_QA_POOL=1 is only for qa-* owners";; esac
    [[ "${RTB_QA_HEAD:-}" =~ ^[0-9a-f]{40}$ ]] || die "RTB_QA_POOL=1 requires RTB_QA_HEAD=<exact 40-hex head>"
  else
    case "$owner" in qa-*|pool-bake) POOL_SKIP=1; implicit_eph="$owner";; esac
    [ -n "${RTB_QA_HEAD:-}" ] && { POOL_SKIP=1; implicit_eph="RTB_QA_HEAD"; }
  fi
  { [ -n "${RTB_EPHEMERAL:-}" ] || [ "$no_pool" = 1 ] || [ "$type" != "$POOL_TYPE" ]; } && POOL_SKIP=1
  # No ephemeral fallback by default (Rajiv D0AMF0XE6TS thread 1793254511.567489, ts 1793257335.683759), P0/hotfix too.
  if [ -n "$POOL_SKIP" ] && [ -z "$ALLOW_EPH" ] && [ -z "$implicit_eph" ]; then
    die "ephemeral box requested (--no-pool / RTB_EPHEMERAL / --type $type) without --allow-ephemeral; the warm pool is the only source by default"
  fi
  [ -n "$implicit_eph" ] && ALLOW_EPH=1
  # Allowed-type policy applies to an explicit --type too (CTO REVISE ts 1793256903.736229).
  # Allowed-type policy for anything that may CREATE a box (explicit --type, or the ephemeral path). The pool type
  # itself (a lease, no create) is exempt. Explicit --type stays cx43 or cx33; every other type is banned
  # (SERVER_TYPE_BANNED) and there is no equivalent-type fallback (2026-11-30).
  [ "$type_explicit" = 1 ] || [ -n "$POOL_SKIP" ] || type=__pool__
  case "$type" in
    __pool__) type="$POOL_TYPE";;
    cx43) ;;
    cx33)  # Rajiv D0AMF0XE6TS ts 1793340851.461039: "cx33 for remote test boxes, cx43 for remote browser boxes".
      # Test-only ephemeral boxes; never pool, QA/browser (qa-*, RTB_QA_HEAD, RTB_QA_POOL) or bake owners.
      # pool-bake is allowed: it builds the cx33 TEST pool image (Rajiv C0ALZJHGE49 thread 1793299570.404429, ts 1793362516.521459).
      case "$owner" in pool-bake) ;; qa-*|pool-*) die "--type cx33 is for remote TEST boxes only; browser/QA/pool owner '$owner' stays cx43";; esac
      { [ -z "${RTB_QA_HEAD:-}" ] && [ -z "${RTB_QA_POOL:-}" ]; } || die "--type cx33 refused for QA/browser lanes (cx43 only)";;
    *) die "SERVER_TYPE_BANNED --type $type not allowed: only cx43 (browser) or cx33 (test); ccx33, cpx* and cx53 are banned; if cx43 is sold out, wait in the pool queue or preempt a lower-priority lease";;
  esac
  POOL_RESID=""
  local head=""
  [ "${RTB_QA_POOL:-}" = 1 ] && head="$RTB_QA_HEAD"   # exact head pinned on the pool checkout (verified below)
  if [ -n "$pr" ]; then
    local j; j=$(gh pr view "$pr" -R "$REPO" --json headRefName,headRefOid,isCrossRepository,labels) || die "gh pr view failed"
    [ "$(echo "$j" | python3 -c 'import json,sys;print(json.load(sys.stdin)["isCrossRepository"])')" = False ] || die "fork PRs unsupported"
    branch=$(echo "$j" | python3 -c 'import json,sys;print(json.load(sys.stdin)["headRefName"])')
    head=$(echo "$j" | python3 -c 'import json,sys;print(json.load(sys.stdin)["headRefOid"])')
    # Base priority and its source were resolved once above (including issue fallbacks).
  fi
  if [ -n "$requested_head" ]; then
    [ -z "${RTB_QA_HEAD:-}" ] || [ "$requested_head" = "$RTB_QA_HEAD" ] || die "--head conflicts with QA head"
    head="$requested_head"
  fi
  local exp=$(( $(date +%s) + $(ttl_seconds "$ttl") ))
  local pn wait_s; pn=$(prio_num "$priority")
  # Only the base priority enters the ledger. Aging never changes preemption/burst authority.
  wait_s="${RTB_QUEUE_WAIT_S:-1200}"
  [[ "$wait_s" =~ ^[0-9]+$ ]] || die "RTB_QUEUE_WAIT_S must be seconds"
  [ "$wait_s" -le 3600 ] || wait_s=3600
  if [ -z "$POOL_SKIP" ]; then
    [ "$no_fallback" != 1 ] || ALLOW_EPH=""  # No overflow; explicit non-pool Linux requests use the branch below.
    # Owner cap (max 2 boxes, pool + ephemeral, unresolved creates included) is enforced under the lease lock.
    pool_up "$owner" "$branch" "$head" "$pr" "$exp" "$(ttl_seconds "$ttl")" "$pn" "$wait_s"; local prc=$?
    [ $prc = 0 ] && return 0
    [ $prc = 3 ] || exit $prc
    log "EPHEMERAL_ALLOWED: --allow-ephemeral passed and the pool is full; creating an ephemeral box (owner=$owner)"
  else
    pool_kind_set browser; [ "$type_explicit" = 1 ] || type=cx43   # ephemeral reservations live in the original ledger
    local eo; eo=$(owner_inv_file "$owner")
    local out rc; out=$(lease acquire2 "$owner" "$(ttl_seconds "$ttl")" "$pn" "$eo" "$$" - --allow-ephemeral --no-pool); rc=$?
    [ "$eo" = - ] || /bin/rm -f "$eo"
    case $rc in 3) POOL_RESID=${out#FALLBACK };; 4) die "owner cap reached: '$owner' holds ${out#OWNER_CAP } boxes (max 2)";;
      5) die "provider inventory unavailable: counted as OCCUPIED (fail closed); retry shortly";; *) die "ledger: $out";; esac
    log "EPHEMERAL_ALLOWED (${implicit_eph:-explicit --allow-ephemeral}) owner=$owner type=$type"
  fi
  creating=0
  rtb_wait_state QUEUED
  release_resv() {  # $1 created|dropped
    [ -n "$POOL_RESID" ] || return 0
    if [ "$1" = dropped ] && [ "$creating" = 1 ]; then return 0; fi  # create may have landed: keep counting it
    lease eph-resolve "$POOL_RESID" "$1" >/dev/null 2>&1; POOL_RESID=""; }
  [ "$(count_boxes)" -lt "$CAP" ] || { release_resv dropped; die "cap reached ($CAP concurrent boxes, or inventory unknown): $(all_box_names)"; }
  local ownerslug; ownerslug="$(label_safe "$owner" | tr 'A-Z_.' 'a-z--' | cut -c1-20)"
  local name="" created=0 prov="" image="" loc err hostkeydir="" hostpub=""
  err=$(mktemp /tmp/rtb-create.XXXXXXXX) || die "cannot create provisioning log"
  cleanup_hostkey() {
    # Guarded cleanup of our generated secrets, not caller-supplied paths. Do not keep private keys in Trash.
    case "$hostkeydir" in /tmp/rtb-hostkey.????????) [ ! -L "$hostkeydir" ] && rm -rf -- "$hostkeydir";; esac
    hostkeydir=""
  }
  cleanup_create_files() {
    [ "$created" = 1 ] && release_resv created || release_resv dropped
    cleanup_hostkey
    case "$err" in /tmp/rtb-create.????????) [ ! -L "$err" ] && rm -f -- "$err";; esac
  }
  trap cleanup_create_files EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  case "$PROVIDER" in hetzner|auto|"") ;; verda) die "PROVIDER=verda is no longer supported: Verda was dropped (Rajiv 2026-10-27). Use hetzner.";; *) die "unknown provider: $PROVIDER";; esac
  # --- Hetzner (only provider) ---
  # --- Hetzner (fallback / forced) ---
  if [ "$created" != 1 ]; then
    local firewall_args=()
    if [ "$box_class" = test ]; then
      test_firewall_ensure || return 1
      firewall_args=(--firewall heydonna-test-box-ssh-only)
    fi
    image=$(hc image list --type snapshot -l heydonna-runner-image=true -o json | python3 -c '
import json,sys
d=sorted(json.load(sys.stdin),key=lambda i:int(i["labels"].get("built_at","0")))
i=d[-1]
# cx33 has an 80 GB disk: a larger snapshot cannot boot there (pool image 449443649 is 160 GB).
if sys.argv[1]=="cx33" and float(i.get("disk_size") or 1e9)>80: sys.exit("runner snapshot %s disk_size=%s > 80 GB" % (i["id"], i.get("disk_size")))
print("%s %s %s" % (i["id"], i.get("disk_size") if i.get("disk_size") is not None else "", i.get("architecture") or ""))' "$type") || die "no runner snapshot usable for $type"
    read -r image image_disk image_arch <<<"$image"
    [ -n "$image" ] || die "no runner snapshot usable for $type"
    name="rtb-$ownerslug-$(date -u +%Y%m%d)-$(date +%H%M%S)"
    hostkeydir=$(mktemp -d /tmp/rtb-hostkey.XXXXXXXX) || die "cannot create host-key directory"
    chmod 700 "$hostkeydir" || die "cannot secure host-key directory"
    ssh-keygen -q -t ed25519 -N '' -C "$name" -f "$hostkeydir/ssh_host_ed25519_key" || die "host-key generation failed"
    hostpub=$(awk '{print $2}' "$hostkeydir/ssh_host_ed25519_key.pub")
    # The TLS-authenticated provisioning API carries the key; never discover Hetzner keys over SSH.
    python3 -I - "$hostkeydir" <<'HOSTKEYEOF' || die "cloud-init payload generation failed"
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
config = {"ssh_deletekeys": True, "ssh_keys": {
    "ed25519_private": (p / "ssh_host_ed25519_key").read_text(),
    "ed25519_public": (p / "ssh_host_ed25519_key.pub").read_text().strip(),
}}
config["write_files"] = [{"path": "/etc/ssh/sshd_config.d/00-hardening.conf", "permissions": "0644", "owner": "root:root", "content": "# Managed hardening: key-only SSH; 00- loads before 50-cloud-init.conf (PM 2026-11-28).\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n# PQC-hybrid-only KEX (PM 2026-12-04, Rajiv-approved).\nKexAlgorithms sntrup761x25519-sha512@openssh.com\n"}]
(p / "cloud-init.yaml").write_text("#cloud-config\n" + json.dumps(config) + "\n")
HOSTKEYEOF
    # RTB_EPHEMERAL_PLACE_LOOP_START
    # ONE placement: the requested type in RTB_CREATE_LOCATION. No type fallback, no location fallback, no QA overflow upsize
    # (2026-11-30). A definite rejection or an unknown outcome ends the attempt; unknown keeps the reservation (creating=1).
    local requested_type="$type" t="" placements="" placement_log=""
    rtb_create_type_guard "$type" || die "SERVER_TYPE_BANNED type=$type"
    placements="$type $RTB_CREATE_LOCATION"$'\n'
    while read -r t loc placement_log; do
      [ -n "$t" ] || continue
      rtb_create_type_guard "$t" || { creating=0; break; }
      lease eph-name "$POOL_RESID" "$name" >/dev/null 2>&1; creating=1
      if hcloud server create ${firewall_args[@]+"${firewall_args[@]}"} --name "$name" --type "$t" --image "$image" --location "$loc" --ssh-key heydonna-ci-deploy \
          --user-data-from-file "$hostkeydir/cloud-init.yaml" --without-ipv6 --label "role=$ROLE" --label "owner=$(label_safe "$owner")" --label "branch=$(label_safe "$branch")" \
          --label "pr=${pr:-none}" --label "expires_at=$exp" --label "project=heydonna" --label "location=$loc" >/dev/null 2>"$err"; then created=1; creating=0; prov=hetzner; type="$t"; break; fi
      # Single-attempt rule: only a definite placement rejection is "not created". Anything else STOPS with creating=1: the
      # reservation (name recorded by eph-name before dispatch) stays consumed capacity; no recreate.
      if rtb_placement_rejected "$err"; then creating=0; log "create $t in $loc definitely rejected ($(head -c 300 "$err" | tr '\n' ' ')); no fallback type or location is tried"; break; fi
      log "create $t $name in $loc outcome UNKNOWN ($(head -c 300 "$err" | tr '\n' ' ')); STOP: reservation keeps $name counted"; break
    done <<<"$placements"
    # RTB_EPHEMERAL_PLACE_LOOP_END
  fi
  cleanup_hostkey  # Delete both private key and user-data immediately after the create API returns.
  # RTB_EPHEMERAL_PLACE_FAIL_START
  if [ "$created" != 1 ]; then
    [ "$no_fallback" = 0 ] || die "requested_type_unavailable_no_fallback type=$type"
    [ "$creating" = 0 ] || die "TYPE_UNAVAILABLE type=$type: create outcome UNKNOWN; reservation retained"
    die "TYPE_UNAVAILABLE type=$type location=$RTB_CREATE_LOCATION: provider rejected the only allowed placement; no other type or location is created (wait in the pool queue or preempt a lower-priority lease)"
  fi
  # RTB_EPHEMERAL_PLACE_FAIL_END
  fail() { cmd_down "$name" >/dev/null 2>&1; die "$1 (cleanup attempted for box $name)"; }
  inv_invalidate; local ip="" i d=3; for i in $(seq 1 8); do ip=$(box_ip "$name") && [ -n "$ip" ] && break; sleep $d; d=$((d*2)); [ $d -gt 60 ] && d=60; done
  [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "no valid IPv4 from provider"
  log "created $name provider=$prov ip=$ip type=$type ttl=$ttl"
  printf '%s ssh-ed25519 %s\n' "$ip" "$hostpub" | write_box_pin "$name" || fail "cannot persist provisioned host-key pin"
  box_ssh_options "$name" || fail "host-key pin unavailable"
  local t0=$SECONDS
    # The runner snapshot ships root with an EXPIRED password, which makes sshd refuse non-tty commands even with
    # key auth. A guest-agent password reset clears it (the new password is discarded, never used or printed).
    sleep 20; hc server reset-password "$name" >/dev/null 2>&1 || log "reset-password failed (continuing)"
    for i in $(seq 1 60); do ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" true 2>"$err" && break; [ "$i" = 6 ] && hc server reset-password "$name" >/dev/null 2>&1; sleep 5; [ "$i" = 60 ] && fail "pinned SSH never came up; snapshot may not apply cloud-init ssh_keys: $(tail -c 400 "$err")"; done
    log "ssh up with provisioned host key; waiting for cloud-init"
    rssh "$name" 'cloud-init status --wait' || fail "runner snapshot cloud-init failed; refusing unverified fallback"
    if [ "$type" = cx33 ] || [ "${requested_type:-}" = cx33 ]; then
      printf '%s\n' "$CX33_PROFILE" | rssh "$name" 'umask 022; cat > /etc/rtb-box-profile' || fail "cx33 profile write failed"
      log "cx33 profile: NODE heap 6144 MB (CI max), vitest 2 workers (CI) type=$type"
    fi
  # Keep daily package jobs off for ephemeral leases too; upgrades belong to the bake.
  rssh "$name" "$POOL_APT_OFF" || fail "APT_UNITS_UNAVAILABLE: could not verify unattended upgrade units are off"
  rssh "$name" "$SSH_HARDEN" >&2 || log "SSH_HARDEN_UNVERIFIED: key-only sshd not confirmed on $name (cloud-init drop-in may still apply)"
  log "waiting for dpkg locks (maximum 180s)"
  rssh "$name" 'bash -s' <<'DPKGEOF' || fail "dpkg lock preparation failed before browser dependency installation"
set -euo pipefail
command -v fuser >/dev/null || { echo 'DPKG_LOCK_CHECK_FAILED: fuser is unavailable' >&2; exit 1; }
deadline=$((SECONDS + 180))
while fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock >/dev/null 2>&1; do
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo 'DPKG_LOCK_TIMEOUT: dpkg locks still held after 180s; refusing dependency installation' >&2
    fuser -v /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock >&2 || true
    exit 1
  fi
  sleep 2
done
# Also cover a timer starting apt between the lock check and Playwright's apt invocation.
printf '%s\n' 'DPkg::Lock::Timeout "180";' > /etc/apt/apt.conf.d/99-rtb-lock-timeout
echo DPKG_LOCKS_READY
# The E2E snapshot caches browsers for runner; QA commands execute as root.
if [ -d /home/runner/.cache/ms-playwright ] && [ ! -e /root/.cache/ms-playwright ] && [ ! -L /root/.cache/ms-playwright ]; then
  mkdir -p /root/.cache
  ln -s /home/runner/.cache/ms-playwright /root/.cache/ms-playwright
  echo PLAYWRIGHT_CACHE_REUSED=/home/runner/.cache/ms-playwright
fi
DPKGEOF
  # Baseline Node 20 (QA tool installs use /opt/rtb-node-20); the checkout's .nvmrc version is installed by BOXPATH on
  # the first deps/run command and cached in /opt.
  local base_major="${RTB_NODE_MAJOR:-20}"; base_major="${base_major%%.*}"
  log "installing baseline Node $base_major (.nvmrc version installed on first use)"
  rssh "$name" "bash -s -- $base_major" <<'NODEEOF' || fail "Node install failed"
set -euo pipefail
major="$1"
arch=$(uname -m)
case "$arch" in x86_64) arch=x64;; aarch64) arch=arm64;; *) exit 2;; esac
base="https://nodejs.org/dist/latest-v${major}.x"
# Work only in a newly created temporary directory; verify the official archive before extraction.
tmp=$(mktemp -d /tmp/rtb-node.XXXXXXXX)
curl -fsSL "$base/SHASUMS256.txt" -o "$tmp/SHASUMS256.txt"
archive=$(awk -v suffix="-linux-$arch.tar.xz" '$2 ~ (suffix "$") { print $2 }' "$tmp/SHASUMS256.txt")
[ -n "$archive" ] && [ "$(printf '%s\n' "$archive" | wc -l)" -eq 1 ]
curl -fsSL "$base/$archive" -o "$tmp/$archive"
(cd "$tmp"; grep "  $archive\$" SHASUMS256.txt | sha256sum -c -)
mkdir -p "/opt/rtb-node-$major"
tar -xJf "$tmp/$archive" -C "/opt/rtb-node-$major" --strip-components=1
[ "$("/opt/rtb-node-$major/bin/node" -p 'process.versions.node.split(".")[0]')" = "$major" ]
"/opt/rtb-node-$major/bin/node" -v
NODEEOF
  if [ -n "$mop_ref" ]; then
    log "cloning public MoP at $mop_ref"
    rssh "$name" "set -e; test ! -e /work/master-of-panes; git clone -q https://github.com/rajivpoddar/master-of-panes.git /work/master-of-panes; cd /work/master-of-panes; git checkout -q --detach '$mop_ref'; test \"\$(git rev-parse HEAD)\" = '$mop_ref'; export PATH=/opt/rtb-node-$base_major/bin:\$PATH; if [ -f bun.lock ] && command -v bun >/dev/null 2>&1; then bun install --frozen-lockfile 2>&1 | tail -5; else npm install --package-lock-only --ignore-scripts --no-audit --no-fund; npm ci --no-audit --no-fund; fi; python3 -m venv /tmp/hd-python-venv; /tmp/hd-python-venv/bin/pip install pytest" || fail "MoP checkout or dependency install failed"
    mux_on "$name"
    echo "BOX=$name"; echo "PROVIDER=$prov"; echo "IP=$ip"; echo "HEAD=$mop_ref"; echo "EXPIRES_AT=$exp"
    return 0
  fi
  mint_token_to_box "$name" || fail "token delivery failed"
  log "cloning $REPO ${RTB_QA_HEAD:-${head:-$branch}}"
  local clone_started=$SECONDS
  if [ -n "${RTB_QA_HEAD:-}" ]; then
    # Captures need one commit; test/red-green callers retain full history.
    [[ "$RTB_QA_HEAD" =~ ^[0-9a-f]{40}$ ]] || fail "invalid QA head"
    rssh "$name" "set -e; mkdir -p /work; test ! -e $WORKDIR; git init -q $WORKDIR; cd $WORKDIR; git remote add origin git@github.com:$REPO.git; git -c protocol.version=2 fetch -q --depth=1 --filter=blob:none origin '$RTB_QA_HEAD'; git checkout -q --detach FETCH_HEAD; test \"\$(git rev-parse HEAD)\" = '$RTB_QA_HEAD'; git config user.name 'HeyDonna Remote Test Box'; git config user.email 'remote-test-box@heydonna.law'; echo '$branch' > /root/.rtb-branch; echo QA_CLONE_SHALLOW=\$(git rev-parse --is-shallow-repository)" || fail "QA shallow clone failed"
  else
  local pin=""; [ -n "$head" ] && pin="git cat-file -e $head 2>/dev/null || git fetch -q origin $head; git checkout -q -B '$branch' $head;"
  rssh "$name" "set -e; mkdir -p /work; rm -rf $WORKDIR; git clone -q git@github.com:$REPO.git $WORKDIR; cd $WORKDIR; git fetch -q origin '$branch'; git checkout -q -B '$branch' FETCH_HEAD; $pin \
    git config user.name 'HeyDonna Remote Test Box'; git config user.email 'remote-test-box@heydonna.law'; echo '$branch' > /root/.rtb-branch" || fail "clone failed"
  fi
  echo "QA_CLONE_SECONDS=$((SECONDS-clone_started))"
  log "installing deps"
  local deps_started=$SECONDS
  lease_deps_cmd | rssh "$name" "cd $WORKDIR && bash -s" || fail "dep install failed"
  echo "QA_DEPS_SECONDS=$((SECONDS-deps_started))"
  log "creating CI-mirror python venv"
  local py_started=$SECONDS
  py_setup_cmd | rssh "$name" "bash -s" || fail "python venv setup failed"
  echo "QA_PYENV_SECONDS=$((SECONDS-py_started))"
  mux_on "$name"
  local receipt_head; receipt_head=$(rssh "$name" "git -C $WORKDIR rev-parse HEAD") || fail "UNAVAILABLE reading bound HEAD"
  [[ "$receipt_head" =~ ^[0-9a-f]{40}$ ]] || fail "UNAVAILABLE invalid bound HEAD"
  [ -z "$head" ] || [ "$receipt_head" = "$head" ] || fail "UNAVAILABLE bound HEAD mismatch"
  rtb_provider_receipt "${RTB_REQUESTED_PROVIDER:-$PROVIDER}" hetzner "$owner" "$receipt_head" "${RTB_FALLBACK_REASON:-}" acquired || log 'provider receipt unavailable'
  rtb_wait_state LEASED
  rtb_up_output "$name" "$prov" "$ip" "$branch" "$receipt_head" "$exp"
)

# Per-command reverse Unix socket: only the Mac runs the credentialed Modal CLI.
# The box has no Mac SSH key, listener on TCP, or Modal credential.
logs_rssh() (
  local box="${1:?box}"; shift
  local ip relay localdir remotedir pid
  box_ssh_options "$box" || exit 1
  ip=$(box_ip "$box") || die "box not found"
  relay="$HOME/.claude/scripts/modal-logs-relay.py"
  localdir=$(mktemp -d /tmp/rtb-logs.XXXXXXXX) || exit 1
  remotedir=$(ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" "$(fence_wrap 'umask 077; mktemp -d /dev/shm/rtb-logs.XXXXXXXX')" </dev/null) || exit $?
  [[ "$remotedir" =~ ^/dev/shm/rtb-logs\.[A-Za-z0-9]{8}$ ]] || die 'invalid remote relay directory'
  # RTB_LOGS_BOX binds the relay to THIS box: a QA lease for any other box is refused.
  # Pool leases: QA Modal leases are registered under the rtbl- alias (resolve_lease already proved
  # alias -> this server + generation), not the real rtb-pool-NN name passed here as $box.
  RTB_LOGS_BOX="${FENCE_ALIAS:-$box}" RTB_MODAL_BINARY="$(command -v modal)" python3 -I "$relay" serve "$localdir/socket" &
  pid=$!
  cleanup_logs() {
    [ "${RTB_SSH_MUX:-1}" != 1 ] || ssh ${SSHO[@]+"${SSHO[@]}"} -O cancel -R "$remotedir/socket:$localdir/socket" "root@$ip" >/dev/null 2>&1 || true
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    # Exact generated directory, never a caller-provided cleanup path.
    case "$localdir" in /tmp/rtb-logs.????????) [ ! -L "$localdir" ] && /bin/rm -rf -- "$localdir";; esac
  }
  trap cleanup_logs EXIT
  python3 -I - "$localdir/socket" <<'PY' || exit 1
import os, sys, time
for _ in range(100):
    if os.path.exists(sys.argv[1]): break
    time.sleep(.02)
else: sys.exit('relay failed to start')
PY
  ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" "$(fence_wrap "cat > '$remotedir/relay.py'")" < "$relay" || exit $?
  ssh ${SSHO[@]+"${SSHO[@]}"} "root@$ip" "$(fence_wrap "cat > '$remotedir/modal'; chmod 700 '$remotedir/modal'")" \
    < "$HOME/.claude/scripts/modal-logs-shim" || exit $?
  tracked_rssh "$box" "export RTB_MODAL_SHIM_DIR='$remotedir' RTB_MODAL_LOG_SOCKET='$remotedir/socket' MODAL_LOGS_CLI='$remotedir/modal'; $*" \
    -o ExitOnForwardFailure=yes -R "$remotedir/socket:$localdir/socket"
)

# push-file BOX LOCAL REMOTE_ABS: copy a local file onto the box through the generation fence (rtb-exec on pool leases).
cmd_push_file() {
  local box="${1:?box}" src="${2:?local file}" dst="${3:?remote path}"
  [ -f "$src" ] || die "no such file: $src"
  [[ "$dst" =~ ^/[A-Za-z0-9_./-]+$ ]] || die "remote path must be absolute and plain"
  frssh "$box" "umask 077; mkdir -p \"\$(dirname '$dst')\" && cat > '$dst'" < "$src"
}
# fetch-dir BOX REMOTE_ABS: stream a remote file/dir as a tar to stdout through the fence (pool leases); caller verifies.
cmd_fetch_tar() {
  local box="${1:?box}" src="${2:?remote path}"
  [[ "$src" =~ ^/[A-Za-z0-9_./-]+$ ]] || die "remote path must be absolute and plain"
  # Artifact channels must not share a stalled multiplexed connection. The local
  # deadline also covers a live server/channel that keepalives cannot detect.
  local RTB_SSH_MUX=0 RTB_FETCH_TIMEOUT_SECONDS="${RTB_FETCH_TIMEOUT_SECONDS:-300}" rc=0
  [[ "$RTB_FETCH_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || die 'RTB_FETCH_TIMEOUT_INVALID: positive integer seconds required'
  command -v timeout >/dev/null 2>&1 || die 'RTB_FETCH_UNAVAILABLE: timeout command missing'
  tracked_rssh "$box" "tar -C \"\$(dirname '$src')\" -cf - \"\$(basename '$src')\"" \
    -o ControlMaster=no -o ControlPath=none -o ServerAliveCountMax=3 || rc=$?
  case "$rc" in
    124|137) echo "RTB_FETCH_TIMEOUT: UNAVAILABLE artifact transfer exceeded ${RTB_FETCH_TIMEOUT_SECONDS}s; lease unchanged" >&2;;
  esac
  return "$rc"
}
cmd_logs_relay() {
  [ $# -eq 1 ] || die 'logs-relay requires exactly one slot app name'
  RTB_MODAL_BINARY="$(command -v modal)" python3 -I "$HOME/.claude/scripts/modal-logs-relay.py" direct "$1"
}

sl_wrap() {  # $1 remote command string -> same command bracketed by /root/qa/sl-ext start/end (rc preserved)
  if [ -n "${RTB_SL_SKIP:-}" ]; then printf '%s' "$1"; return; fi
  local id; id=$(od -An -N4 -tx4 /dev/urandom | tr -d ' ')
  printf '{ [ -x /root/qa/sl-ext ] && /root/qa/sl-ext start %s %s; } >/dev/null 2>&1; %s; rtb_sl_rc=$?; { [ -x /root/qa/sl-ext ] && /root/qa/sl-ext end %s %s $rtb_sl_rc; } >/dev/null 2>&1; exit $rtb_sl_rc' \
    "${RTB_SL_SRC:-driver}" "$id" "$1" "${RTB_SL_SRC:-driver}" "$id"
}
# rtb_tsc_tests_decision ARGV...: print divert|refuse|none for a `run` argv. divert = exactly one plain tsc call on tsconfig.tests.json
# with only flags the sharded typecheck reproduces; refuse = mentions it but diverting would drop part of the command.
rtb_tsc_tests_decision() {
  local s="$*"
  case "$s" in *"tsc "*"tsconfig.tests.json"*) ;; *) echo none; return 0;; esac
  case "${1:-}" in bash|sh) if [ "${2:-}" = -c ] || [ "${2:-}" = -lc ]; then [ $# -eq 3 ] || { echo refuse; return 0; }; s="$3"; fi;; esac
  case "$s" in *[\;\&\|\<\>\`\(\)\{\}\"\']*|*'$'*|*$'\n'*) echo refuse; return 0;; esac
  local -a w; read -r -a w <<<"$s"
  local i=0 sawproj=0 t
  [ "${w[0]:-}" != npx ] && [ "${w[0]:-}" != bunx ] || i=1
  [ "${w[$i]:-}" = tsc ] || [ "${w[$i]:-}" = ./node_modules/.bin/tsc ] || { echo refuse; return 0; }
  i=$((i+1))
  while [ $i -lt ${#w[@]} ]; do
    t="${w[$i]}"
    case "$t" in
      --noEmit|--pretty|false) ;;
      -p|--project) i=$((i+1)); [ "${w[$i]:-}" = tsconfig.tests.json ] && sawproj=1 || { echo refuse; return 0; };;
      *) echo refuse; return 0;;
    esac
    i=$((i+1))
  done
  [ $sawproj -eq 1 ] && echo divert || echo refuse
}
cmd_run() {
  rtb_wait_state RUNNING
  local box="${1:?box}"; shift
  if [ "${1:-}" = --mop ]; then WORKDIR=/work/master-of-panes; shift; fi
  [ "${1:-}" = "--" ] && shift; [ $# -gt 0 ] || die "command required"
  if [ "$1" = "typecheck" ] || [ "$1" = "--typecheck" ]; then
    shift
    cmd_typecheck "$box" "$@"
    return $?
  fi
  # Divert ONLY a lone tsc tests typecheck (same check, sharded). Anything else that mentions it (a chain, extra flags, a wrapper)
  # would be run partially, so it is refused: a rewritten command must never report rc 0 for work it did not do (run
  # proxy-box-15766m5-20261204-f1d9a322 ran only the tests typecheck of a 4-step chain and reported rc 0).
  case "$(rtb_tsc_tests_decision "$@")" in
    divert)
      log "diverting tsconfig.tests.json to sharded typecheck (--tests-only) to avoid cx33 OOM"
      log "run requested=$(printf '%q ' "$@")executed=typecheck --tests-only (whole requested command)"
      cmd_typecheck "$box" --tests-only
      return $?
      ;;
    refuse)
      echo "RTB_RUN_REFUSED: the command mentions 'tsc ... tsconfig.tests.json' but is not a lone tsc tests typecheck; the runner would rewrite it to a sharded tests typecheck and skip the rest. Nothing was run. Send each step as its own command, or use 'typecheck --app-only|--tests-only'." >&2
      log "run refused requested=$(printf '%q ' "$@")executed=none"
      return 2
      ;;
  esac
  log "run executed=$(printf '%q ' "$@")"
  logs_rssh "$box" "$(sl_wrap "cd $WORKDIR && $BOXPATH && node -v >&2 && $(printf '%q ' "$@")")"
}

# run-file: execute a LOCAL script file on the box (cd to repo, PATH set). Lets callers write multi-step box
# work to a file instead of an inline `bash -c '...'` string, which trips Claude Code's "shell -c runs rm"
# permission prompt (auto-denies after ~2 min). Extra args are passed to the script as $1..$n.
cmd_run_file() {
  rtb_wait_state RUNNING
  local box="${1:?box}" f="${2:?script file}"; shift 2; [ -f "$f" ] || die "no such file: $f"
  { printf 'cd %s && %s && node -v >&2 || exit 97\nset -- %s\n' "$WORKDIR" "$BOXPATH" "$(printf '%q ' "$@")"; cat "$f"; } | logs_rssh "$box" "$(sl_wrap 'bash -s')"
}

cmd_sync() {
  local box="${1:?box}" reset="${2:-}"; mint_token_to_box "$box" || return $?
  frssh "$box" "set -e; cd $WORKDIR; b=\$(cat /root/.rtb-branch); old=\$(git rev-parse HEAD); shallow=; [ \"\$(git rev-parse --is-shallow-repository)\" != true ] || shallow=--unshallow; git fetch -q \$shallow origin '+refs/heads/main:refs/remotes/origin/main'; git fetch -q origin \"\$b\"; \
    if [ '$reset' = --reset ]; then git checkout -q -B \"\$b\" FETCH_HEAD; else git merge -q --ff-only FETCH_HEAD; fi; \
    if git diff --name-only \$old HEAD | grep -qE '(bun.lock|package-lock.json|package.json)'; then $(deps_cmd); fi; echo HEAD=\$(git rev-parse HEAD)"
}

# The fenced transport validates the lease; shallow history cannot prove a merge base.
cmd_revert_base() {
  local box="${1:?lease}"
  [ "$#" -eq 1 ] || die "revert-base requires one lease"
  frssh "$box" "cd $WORKDIR || { echo 'UNAVAILABLE checkout' >&2; exit 1; }; [ \"\$(git rev-parse --is-shallow-repository)\" = false ] || { echo 'UNAVAILABLE shallow history; sync lease first' >&2; exit 1; }; base=\$(git merge-base origin/main HEAD) || { echo 'UNAVAILABLE merge-base' >&2; exit 1; }; git cat-file -e \"\$base^{commit}\" || { echo 'UNAVAILABLE merge-base object' >&2; exit 1; }; printf '%s\\n' \"\$base\""
}

cmd_push() {
  local box="${1:?box}"; mint_token_to_box "$box" || return $?
  frssh "$box" "cd $WORKDIR && b=\$(cat /root/.rtb-branch) && git push origin HEAD:refs/heads/\$b && echo PUSHED HEAD=\$(git rev-parse HEAD)"
}


#
# Quoting (2026-11-29): every path/ref argument (--revert paths, --red-ref, --base) is shell-escaped with printf %q before it
# is interpolated into the remote script, so paths such as app/(pages)/dashboard/editor/[transcriptId]/page.tsx reach git
# literally instead of being parsed by the remote shell. --cmd is intentionally NOT escaped: it is remote shell text, so a
# test path inside it must be quoted by the caller (e.g. --cmd "bunx vitest run 'app/(pages)/x/[id]/page.test.tsx'").
# --dry-run (as `redgreen --dry-run <box> ...`) prints the exact remote script on stdout and contacts no box, lease or provider.
redgreen_script() {  # CMD REF BASE PATH...: print the remote bash script (stdout); no side effects
  local cmd="$1" ref="$2" base="$3"; shift 3
  local ref_q base_q paths_q="" label_q="" use_ref=0
  [ -z "$ref" ] || use_ref=1
  ref_q=$(printf %q "$ref"); base_q=$(printf %q "$base")
  if [ $# -gt 0 ]; then paths_q=$(printf '%q ' "$@"); label_q=$(printf %q "$*"); fi
  cat <<RGEOF
cd $WORKDIR || exit 97; $BOXPATH
node -v >&2 || exit 97
FIX=\$(git rev-parse HEAD); b=\$(cat /root/.rtb-branch); git fetch -q origin main 2>/dev/null
summ() { grep -E '(FAIL|✗|×|FAILED|Tests |passed|failed|Test Files)' /tmp/rg.out | sed 's/\\x1b\\[[0-9;]*m//g' | sort -u | head -40; }
if [ $use_ref = 1 ]; then git checkout -q --detach $ref_q; REDHEAD=\$(git rev-parse HEAD); else git checkout -q $base_q -- $paths_q; REDHEAD=\$(printf '%s + reverted(%s @ %s)' "\$FIX" $label_q $base_q); fi
$cmd > /tmp/rg.out 2>&1; RED_RC=\$?; echo "=== RED head=\$REDHEAD rc=\$RED_RC"; summ
if [ $use_ref = 1 ]; then git checkout -q \$b; else git checkout -q \$FIX -- $paths_q; fi
{ [ "\$(git rev-parse HEAD)" = "\$FIX" ] && [ -z "\$(git status --porcelain)" ]; } || { echo "box tree not restored to fix head"; exit 5; }
$cmd > /tmp/rg.out 2>&1; GREEN_RC=\$?; echo "=== GREEN head=\$FIX rc=\$GREEN_RC"; summ
if [ \$RED_RC -ne 0 ] && [ \$GREEN_RC -eq 0 ]; then echo "REDGREEN=OK"; else echo "REDGREEN=FAIL (RED must fail, GREEN must pass)"; exit 3; fi
RGEOF
}
# RED/GREEN: RED = the fix reverted (source paths restored to --base, default origin/main, tests stay at fix head)
# or the whole tree at --red-ref (e.g. a tests-only commit); GREEN = fix head. Exit 0 iff RED failed and GREEN passed.
cmd_redgreen() {
  local box="${1:?box}"; shift; local cmd="" ref="" base="origin/main" paths=() dry=0
  while [ $# -gt 0 ]; do case "$1" in
    --cmd) cmd="$2"; shift 2;; --red-ref) ref="$2"; shift 2;; --base) base="$2"; shift 2;; --dry-run) dry=1; shift;;
    --revert) shift; while [ $# -gt 0 ] && [[ "$1" != --* ]]; do paths+=("$1"); shift; done;;
    *) die "unknown arg $1";; esac; done
  [ -n "$cmd" ] || die "--cmd required"; [ -n "$ref${paths[*]:-}" ] || die "--revert <paths> or --red-ref <sha> required"
  if [ "$dry" = 1 ]; then redgreen_script "$cmd" "$ref" "$base" ${paths[@]+"${paths[@]}"}; return $?; fi
  rtb_wait_state RUNNING
  local script; script=$(redgreen_script "$cmd" "$ref" "$base" ${paths[@]+"${paths[@]}"}) || return $?
  frssh "$box" "bash -s" <<<"$script"
}

# A transport-fenced liveness and checkout read, identical for both providers.
cmd_status() {
  local box="${1:?box}" display="${FENCE_ALIAS:-${1:?box}}"
  frssh "$box" "cd $WORKDIR || { echo 'UNAVAILABLE checkout' >&2; exit 97; }; head=\$(git rev-parse HEAD) || { echo 'UNAVAILABLE head' >&2; exit 97; }; printf 'BOX=%s\\nSTATE=running\\nBRANCH=%s\\nHEAD=%s\\n' $(printf %q "$display") \"\$(git symbolic-ref --short -q HEAD || printf DETACHED)\" \"\$head\""
}

cmd_typecheck() {
  rtb_wait_state RUNNING
  local box="${1:?box}"; shift
  local app_only=0 tests_only=0 shards="${RTB_TYPECHECK_SHARDS:-3}" app_heap=4096 tests_heap="${RTB_TYPECHECK_TESTS_HEAP:-6144}"
  while [ $# -gt 0 ]; do case "$1" in
    --app-only) app_only=1; shift;;
    --tests-only) tests_only=1; shift;;
    --shards) shards="${2:?--shards needs value}"; shift 2;;
    --app-heap) app_heap="${2:?--app-heap needs value}"; shift 2;;
    --tests-heap) tests_heap="${2:?--tests-heap needs value}"; shift 2;;
    --project|-p)
      case "$2" in
        *tests*) tests_only=1;;
        *tsconfig.json) app_only=1;;
        *) die "unsupported project: $2 (expected tsconfig.json or tsconfig.tests.json)";;
      esac
      shift 2;;
    --) shift; break;;
    *) die "unknown typecheck argument: $1";;
  esac; done
  [ $app_only -eq 0 ] || [ $tests_only -eq 0 ] || die "cannot specify both --app-only and --tests-only"
  [[ "$shards" =~ ^[1-9][0-9]*$ ]] || die "--shards must be a positive integer"
  [[ "$app_heap" =~ ^[1-9][0-9]*$ ]] || die "--app-heap must be a positive integer"
  [[ "$tests_heap" =~ ^[1-9][0-9]*$ ]] || die "--tests-heap must be a positive integer"

  frssh "$box" "bash -s" <<TCEOF
cd $WORKDIR || exit 97
$BOXPATH
node -v >&2 || exit 97
mkdir -p .tsc-cache

overall_rc=0
app_rc=0
tests_rc=0
app_out=\$(mktemp /tmp/rtb-app-tc.XXXXXXXX)
tests_out=\$(mktemp /tmp/rtb-tests-tc.XXXXXXXX)
trap 'rm -f "\$app_out" "\$tests_out" 2>/dev/null' EXIT

# App typecheck
if [ "$tests_only" -ne 1 ]; then
  echo "=== APP TYPECHECK (tsconfig.json, heap ${app_heap}MB) ==="
  if [ -x /usr/bin/time ]; then
    NODE_OPTIONS="--max-old-space-size=${app_heap}" /usr/bin/time -f "app typecheck peak RSS: %M KB, wall %e s" npx tsc --noEmit --pretty false -p tsconfig.json 2>&1 | tee "\$app_out"
    app_rc=\${PIPESTATUS[0]}
  else
    NODE_OPTIONS="--max-old-space-size=${app_heap}" npx tsc --noEmit --pretty false -p tsconfig.json 2>&1 | tee "\$app_out"
    app_rc=\${PIPESTATUS[0]}
  fi
  if [ \$app_rc -eq 0 ]; then
    echo "app typecheck passed (rc=0)"
  else
    echo "::error::app typecheck (tsconfig.json) failed (rc=\$app_rc)" >&2
    overall_rc=1
  fi
fi

# Tests typecheck
if [ "$app_only" -ne 1 ]; then
  echo "=== TESTS TYPECHECK (tsconfig.tests.json, $shards shards, heap ${tests_heap}MB) ==="
  if [ -f scripts/ci/typecheck-tests-shards.mjs ]; then
    node scripts/ci/typecheck-tests-shards.mjs --project tsconfig.tests.json --shards "$shards" --heap "$tests_heap" --check-all 2>&1 | tee "\$tests_out"
    tests_rc=\${PIPESTATUS[0]}
    if [ \$tests_rc -eq 0 ]; then
      echo "tests typecheck passed (rc=0)"
    else
      echo "::error::tests typecheck (tsconfig.tests.json, sharded) failed (rc=\$tests_rc)" >&2
      overall_rc=1
    fi
  else
    echo "scripts/ci/typecheck-tests-shards.mjs not found; falling back to unsplit tsconfig.tests.json"
    if [ -x /usr/bin/time ]; then
      NODE_OPTIONS="--max-old-space-size=${tests_heap}" /usr/bin/time -f "tests typecheck peak RSS: %M KB, wall %e s" npx tsc --noEmit --pretty false -p tsconfig.tests.json 2>&1 | tee "\$tests_out"
      tests_rc=\${PIPESTATUS[0]}
    else
      NODE_OPTIONS="--max-old-space-size=${tests_heap}" npx tsc --noEmit --pretty false -p tsconfig.tests.json 2>&1 | tee "\$tests_out"
      tests_rc=\${PIPESTATUS[0]}
    fi
    if [ \$tests_rc -eq 0 ]; then
      echo "tests typecheck passed (rc=0)"
    else
      echo "::error::tests typecheck (tsconfig.tests.json) failed (rc=\$tests_rc)" >&2
      overall_rc=1
    fi
  fi
fi

echo "=== TYPECHECK SUMMARY ==="
if [ "$tests_only" -ne 1 ]; then
  app_rss=\$(grep -oE 'app typecheck peak RSS: [0-9]+ KB, wall [0-9.]+ s' "\$app_out" 2>/dev/null | tail -1 || true)
  echo "app: rc=\$app_rc \${app_rss:+(\$app_rss)}"
fi
if [ "$app_only" -ne 1 ]; then
  if [ -f scripts/ci/typecheck-tests-shards.mjs ]; then
    for s in \$(seq 1 "$shards"); do
      s_pass=\$(grep -c "tests typecheck shard \$s/$shards passed" "\$tests_out" 2>/dev/null || true)
      s_fail=\$(grep -c "tests typecheck shard \$s/$shards failed" "\$tests_out" 2>/dev/null || true)
      s_rss=\$(grep -oE "tests typecheck shard \$s/$shards peak RSS: [0-9]+ KB, wall [0-9.]+ s" "\$tests_out" 2>/dev/null | tail -1 || true)
      if [ "\$s_pass" -gt 0 ]; then
        echo "tests shard \$s/$shards: rc=0 \${s_rss:+(\$s_rss)}"
      elif [ "\$s_fail" -gt 0 ]; then
        echo "tests shard \$s/$shards: rc=1 (FAILED) \${s_rss:+(\$s_rss)}"
      else
        echo "tests shard \$s/$shards: rc=\$tests_rc \${s_rss:+(\$s_rss)}"
      fi
    done
  else
    tests_rss=\$(grep -oE 'tests typecheck peak RSS: [0-9]+ KB, wall [0-9.]+ s' "\$tests_out" 2>/dev/null | tail -1 || true)
    echo "tests: rc=\$tests_rc \${tests_rss:+(\$tests_rss)}"
  fi
fi
echo "overall: rc=\$overall_rc"

if [ "\$overall_rc" -ne 0 ]; then
  echo "=== TYPECHECK ERROR LINES ==="
  grep -h -E 'error TS[0-9]+:' "\$app_out" "\$tests_out" 2>/dev/null | head -50 || true
fi

exit "\$overall_rc"
TCEOF
}

cmd_job_stop_orphan() {
  local box="${1:?job-stop-orphan POOL_BOX LEASE_GEN}" gen="${2:?job-stop-orphan POOL_BOX LEASE_GEN}"
  [[ "$gen" =~ ^[1-9][0-9]*$ ]] || die "job-stop-orphan POOL_BOX LEASE_GEN"
  lease is-member "$box" || die "$box is not a pool member"
  local check
  check=$(python3 -I - "$box" "$gen" <<'PYCHECK'
import importlib.util, json, os, sys, time
box, gen = sys.argv[1], sys.argv[2]
base = os.environ.get("RTB_POOL_DIR") or os.path.join(os.environ.get("RTB_STATE") or os.path.expanduser("~/.cache/rtb-state"), "pool")
lg = os.path.join(base, box + ".lease")
try:
    l = json.load(open(lg))
except Exception:
    print("REFUSED:no_lease_record"); sys.exit(0)
if str(l.get("gen")) != gen:
    print("REFUSED:gen_mismatch"); sys.exit(0)
state = l.get("state")
if state not in ("expired", "broken"):
    print("REFUSED:lease_not_expired"); sys.exit(0)
now = int(time.time())
try:
    pid = int(l.get("pid"))
except (TypeError, ValueError):
    pid = None
def lane_live_fn():
    try:
        spec = importlib.util.spec_from_file_location("rtb_pool_watch", os.environ.get("RTB_WATCH_PY") or os.path.join(os.path.expanduser("~"), ".claude/scripts/rtb-pool-watch.py"))
        m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
        return m.load_lane_live()
    except Exception:
        return None
def pid_dead():
    if pid is None: return False
    try: os.kill(pid, 0); return False
    except OSError: return True
def owner_dead():
    if not pid_dead(): return False
    lv = lane_live_fn()
    if lv is None: return False
    try: return not lv(str(l.get("owner") or ""))
    except Exception: return False
def receipt_terminal():
    for rbase in (os.environ.get("RTB_RECEIPT_BASES") or "/private/tmp:/System/Volumes/Data/private/tmp").split(":"):
        try: dirs = sorted(os.listdir(rbase))
        except OSError: continue
        for d in dirs:
            dp = os.path.join(rbase, d)
            try:
                if not d.endswith("-runs") or not os.path.isdir(dp): continue
                sub = sorted(os.listdir(dp))
            except OSError: continue
            for s in sub:
                sp = os.path.join(dp, s)
                try:
                    if not os.path.isdir(sp): continue
                    rid = open(os.path.join(sp, "run-identity.txt"), encoding="utf-8", errors="replace").read()
                except OSError: continue
                if f"lease_gen={gen}" not in rid: continue
                if f"pool_box={box}" not in rid: continue
                try:
                    rb = open(os.path.join(sp, "run-boundary.txt"), encoding="utf-8", errors="replace").read()
                except OSError: continue
                states = [ln.strip() for ln in rb.splitlines() if ln.startswith("state=")]
                if states and states[-1] == "state=terminal": return True
    return False
if state == "expired":
    exp = l.get("expired_at") or l.get("expires_at")
    keep = l.get("last_keepalive")
    try:
        if not exp or now - int(exp) < 1800: print("REFUSED:expired_too_recently"); sys.exit(0)
        if not keep or now - int(keep) < 1800: print("REFUSED:keepalive_fresh"); sys.exit(0)
    except (TypeError, ValueError): print("REFUSED:expired_too_recently"); sys.exit(0)
    if pid is None: print("REFUSED:controller_pid_missing"); sys.exit(0)
    try: os.kill(pid, 0)
    except OSError: pass
    else: print("REFUSED:controller_alive"); sys.exit(0)
    lv = lane_live_fn()
    if lv is None: print("REFUSED:lane_live_unavailable"); sys.exit(0)
    try:
        if lv(str(l.get("owner") or "")): print("REFUSED:owner_lane_live"); sys.exit(0)
    except Exception: print("REFUSED:lane_live_unavailable"); sys.exit(0)
elif receipt_terminal():
    pass
elif owner_dead():
    pass
else:
    print("REFUSED:broken_job_active"); sys.exit(0)
print("OK")
PYCHECK
)
  case "$check" in
    OK) ;;
    REFUSED:*) echo "JOB_STOP_ORPHAN_REFUSED ${check#REFUSED:}"; return 1 ;;
    *) echo "JOB_STOP_ORPHAN_REFUSED precheck_failed"; return 1 ;;
  esac
  # Stop ONLY rtb.slice scopes of this lease generation, on the box.
  if ! pssh "$box" "python3 -I - $gen" >/dev/null 2>&1 <<'PYSTOP'
import pathlib, subprocess, sys
gen = sys.argv[1]
base = pathlib.Path("/sys/fs/cgroup/rtb.slice")
scopes = []
if base.is_dir():
    scopes = sorted(p.name for p in base.iterdir() if p.name.startswith("rtb-g" + gen + "-") and p.name.endswith(".scope"))
rc = 0
for s in scopes:
    r = subprocess.run(["systemctl", "stop", s], capture_output=True, text=True)
    if r.returncode != 0:
        print("STOP_FAILED " + s + " " + r.stderr.strip()[:120], file=sys.stderr)
        rc = 1
print("STOPPED " + str(len(scopes)) + " scope(s) gen=" + gen)
sys.exit(rc)
PYSTOP
  then
    echo "JOB_STOP_ORPHAN_REFUSED stop_failed"; return 1
  fi
  for _ in $(seq 1 "${RTB_JOB_STOP_PROBE_ATTEMPTS:-12}"); do
    jb_out=$(job_busy_script | pssh "$box" "python3 -I -" 2>/dev/null) || jb_out=""
    case "$jb_out" in
      "IDLE "*) echo "JOB_STOP_ORPHAN_OK $box gen=$gen"; return 0 ;;
      "BUSY "*) sleep "${RTB_JOB_STOP_PROBE_SLEEP:-5}" ;;
      *) echo "JOB_STOP_ORPHAN_REFUSED probe_unknown"; return 1 ;;
    esac
  done
  echo "JOB_STOP_ORPHAN_REFUSED scopes_still_busy"; return 1
}

cmd_down() {
  local b="${1:?box}" real info st rpid tk
  # Pool: owner release (fenced reset + verify) instead of destroy. Alias down is idempotent.
  # Exit (2026-10-30): 0 = released (verified by this call, or already gone from the ledger); 75 = RTB_PREEMPTED (the
  # preempting request's release is running now; not verified yet); 2 = RTB_DOWN_PENDING (release in progress/stale,
  # not verified); 1 = RTB_DOWN_QUARANTINED / RTB_DOWN_FAILED (lease still held and counted). down never resets a
  # broken or releasing lease itself (reap / admin pool-reset own that, through pool_release).
  if [[ "$b" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]]; then
    info=$(lease lookup "$b") || { log "pool lease $b already released"; echo "RTB_DOWN_RELEASED lease=$b (not in the ledger: already released)" >&2; return 0; }
    read -r real _ st <<<"$info"
    mux_close "$real"
    case "$st" in
      releasing)
        read -r rpid tk <<<"$(python3 -I -c 'import json,sys;l=json.load(open(sys.argv[1]));l=l if l.get("alias")==sys.argv[2] else {};print(l.get("reset_pid") or "-",(l.get("preempt_ticket") if not l.get("first_broken_at") else None) or "-")' "$POOL_DIR/$real.lease" "$b" 2>/dev/null)"
        if [ "${tk:--}" != - ] && [[ "${rpid:-}" =~ ^[1-9][0-9]*$ ]] && kill -0 "$rpid" 2>/dev/null; then
          echo "RTB_PREEMPTED lease=$b box=$real: the preempting request is releasing it now (reset pid $rpid); not verified yet. Rerun \`up\` and resume; \`list\` shows the outcome" >&2
          return $EX_PREEMPTED
        fi
        echo "RTB_DOWN_PENDING lease=$b box=$real: a release is in progress or stale (reset pid ${rpid:--}); NOT verified released" >&2; return 2;;
      broken) echo "RTB_DOWN_QUARANTINED lease=$b box=$real: lease is quarantined and still counted; PM/admin: \`pool-reset $real\`" >&2; return 1;;
    esac
    local rec_owner rec_head
    read -r rec_owner rec_head <<<"$(python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("owner","?"),d.get("head","?"))' "$POOL_DIR/$real.lease" 2>/dev/null)"
    pool_release "$real" "$b"; local prc=$?; mux_close "$real"
    [ "$prc" = 0 ] && rtb_provider_receipt "${RTB_REQUESTED_PROVIDER:-hetzner}" hetzner "${rec_owner:-?}" "${rec_head:-?}" "" released || true
    [ "$prc" = 0 ] || echo "RTB_DOWN_FAILED lease=$b box=$real rc=$prc: release not verified; \`list\` shows the lease state" >&2
    return $prc
  fi
  [[ "$b" =~ ^rtb-t?pool-[0-9]{2}- ]] && die "refusing bare pool server $b: use the BOX= lease alias (admin: pool-reset)"
  box_known_hosts "$b" >/dev/null || return 1
  mux_close "$b"
  local meta meta_owner='?' meta_head='?'
  meta=$(hc server describe "$b" -o json 2>/dev/null) || meta=''
  if [ -n "$meta" ]; then
    read -r meta_owner meta_head <<<"$(printf '%s' "$meta" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); l=d.get("labels") or {}; print(l.get("owner","?"),l.get("head","?"))' 2>/dev/null)"
  fi
  hc server delete "$b" >/dev/null || return 1
  rtb_provider_receipt "${RTB_REQUESTED_PROVIDER:-hetzner}" hetzner "${meta_owner:-?}" "${meta_head:-?}" "" released || true
  /bin/rm -f "$(ip_cache "$b")"; inv_invalidate; lease eph-gone "$b" >/dev/null 2>&1
  cleanup_box_pin "$b" || return 1
  log "destroyed $b (host-key pin removed)"
}

cmd_list() {
  # No fleet reap: only reconcile dead releasers (verified free or fenced custody quarantine).
  local inv
  inv=$(inventory) || return $?
  { printf '%s\n' "$inv" | python3 -c '
import json,sys,time,datetime
now=time.time()
for s in json.load(sys.stdin):
    l=s["labels"]; c=datetime.datetime.fromisoformat(s["created"].replace("Z","+00:00")).timestamp()
    print("\t".join([s["name"],s["server_type"]["name"],l.get("owner","?"),l.get("pr","?"),"%d"%((now-c)/60),"%d"%((int(l.get("expires_at","0"))-now)/60),l.get("branch","?")]))'
  } | python3 -c '
import sys
rows=[l.rstrip("\n").split("\t") for l in sys.stdin if l.strip()]
print("%-28s %-8s %-16s %-6s %-8s %-8s %s"%("BOX","TYPE","OWNER","PR","AGE_MIN","TTL_MIN","BRANCH"))
for r in rows: print("%-28s %-8s %-16s %-6s %-8s %-8s %s"%tuple(r))
print("boxes: %d/'"$CAP"'"%len(rows))'
  local k
  for k in browser test; do
    pool_kind_set "$k"
    [ -s "$POOL_DIR/members" ] || continue
    pool_finish_orphans
    echo "== $POOL_KIND pool ($POOL_TYPE, $POOL_PREFIX-NN, target $POOL_SIZE) =="
    lease list | python3 -c '
import sys
rows=[l.rstrip("\n").split("\t") for l in sys.stdin if l.strip()]
print("%-22s %-10s %-24s %-8s %-30s %s"%("POOL_BOX","STATE","OWNER","TTL_MIN","LEASE_ALIAS/TICKET","PRIO"))
for r in rows: print("%-22s %-10s %-24s %-8s %-30s %s"%tuple(r))
nb=sum(r[1]=="borrowed (test)" for r in rows)
print("pool: %d free / %d, %d queued"%(sum(r[1]=="free" for r in rows),sum(not r[0].startswith("queue:") for r in rows),sum(r[0].startswith("queue:") for r in rows))+(", %d borrowed by test leases"%nb if nb else ""))'
  done
}
# Admin: write the baked content manifest from a verified-clean FREE pool box (same generator the reset uses).
cmd_pool_baseline() {
  local b="${1:?pool box (free)}" st
  st=$(lease list | awk -F'\t' -v b="$b" '$1==b{print $2}'); [ "$st" = free ] || die "$b must be free (state=$st)"
  { printf 'LG=0\n'; sed -n '/^unit_manifest() {/,/^}/p' "$RESET_SH"; echo unit_manifest; } | pssh "$b" 'bash -s' >"$BASELINE_MANIFEST.tmp" \
    && [ -s "$BASELINE_MANIFEST.tmp" ] && chmod 600 "$BASELINE_MANIFEST.tmp" && mv "$BASELINE_MANIFEST.tmp" "$BASELINE_MANIFEST" \
    || die "baseline capture failed"
  log "baseline manifest from $b: $(wc -l < "$BASELINE_MANIFEST") unit files, sha256 $(shasum -a 256 "$BASELINE_MANIFEST" | cut -c1-12)"
}
# Explicit admin recovery of ONE broken member. No fleet reap.
# CTO REVISE ts 1793335296.727759: the work/custody discovery is the SAME fail-closed discovery as rtb-pool-reset.sh
# (unfenced user.slice jobs, escaped processes, containers, cron/at, transient units, unit-file drift) run in its
# `rebuild` mode under the reset/fence locks: fence EXPECT -> R<rebuild_gen> first (non-runnable, kept through
# destruction), refuse on anything unaccounted or any other SSH session, seal new SSH, re-discover (late launchers),
# never kill. Any refusal/unknown keeps the member quarantined with no protection-disable/delete/create.
# --retire (CTO REVISE ts 1793620208.035889): shrink one FREE member above the target size through the SAME session:
# begin-retire (under the ledger lock: free -> rebuilding retire, never grantable) instead of rebuild-target/begin-rebuild,
# box fence must be exactly the verified-free F<n>, LG=0 (any rtb scope is unaccounted), every box-side refusal incl.
# retained /var/lib/rtb-preserved custody bundles (or their state UNKNOWN) stops before disable-protection/delete, and the
# member is removed only after the provider delete of the pinned id; no replacement create.
# Admit only a completed same-id rebuild with pinned SSH and a fresh verified reset.
pool_verify_rebuild() {  # BOX ALIAS REBUILD_GEN PROVIDER_ID
  local b="$1" alias="$2" rg="$3" id="$4" i ready=0
  mux_close "$b"
  for i in $(seq 1 "${RTB_REBUILD_VERIFY_TICKS:-60}"); do
    # The old sealed installation must not be mistaken for the rebuilt image.
    if pssh "$b" 'test ! -e /var/lib/rtb/rebuild.committed && test ! -e /var/lib/rtb/gen && timeout 180 cloud-init status --wait >/dev/null' >/dev/null 2>&1; then
      ready=1; break
    fi
    sleep "${RTB_REBUILD_VERIFY_DELAY:-5}"
  done
  # Match the fresh-create preparation, only after confirming the rebuilt image booted.
  if [ "$ready" = 1 ] && pssh "$b" "$POOL_APT_OFF" && { pssh "$b" "$SSH_HARDEN" >&2 || log "pool: $b SSH_HARDEN_UNVERIFIED after rebuild"; true; } && pool_reset "$b" fresh 0 "$rg" NONE; then
    if lease rebuild-reset-result "$b" "$alias" "$rg" "$id" verified; then
      log "pool: $b rebuild reset verified; ledger free (reset_gen=$rg)"
      return 0
    fi
  fi
  lease rebuild-reset-result "$b" "$alias" "$rg" "$id" failed "pinned SSH/cloud-init or fresh reset/ledger verification failed" || true
  log "pool: $b rebuild reset UNAVAILABLE; custody retained"
  pool_stuck_alert "$b" rebuild_verify_failed "pinned SSH/cloud-init or fresh reset/ledger verification failed"
  return 1
}

# Reconcile one completed same-ID rebuild, never dispatch another rebuild or adopt an unreadable fence.
cmd_pool_recover_rebuild() (
  [ "$#" = 4 ] || { [ "$#" = 5 ] && [ "$5" = --dry-run ]; } \
    || die "pool-recover-rebuild BOX COMMITTED_GEN REFUSED_RETRY_GEN PROVIDER_ACTION_ID [--dry-run]"
  local b="$1" committed="$2" retry="$3" action="$4" dry="${5:-}" nn info id ip pending alias probe out rg
  local RTB_SSH_MUX=0 lk="$POOL_DIR/provision.lock"
  [[ "$b" =~ ^rtb-t?pool-([0-9]{2})-[0-9]{6}$ ]] || die "invalid recovery target"
  nn="${BASH_REMATCH[1]}"
  [[ "$b" = "$POOL_PREFIX"-* && "$committed" =~ ^[1-9][0-9]*$ && "$retry" =~ ^[1-9][0-9]*$ && "$action" =~ ^[1-9][0-9]*$ ]] \
    || die "invalid recovery identity"
  if [ -z "$dry" ]; then
    mkdir "$lk" 2>/dev/null || die "pool provisioning already active; untouched"
    trap "rmdir $(printf '%q' "$lk")" EXIT
  fi
  pending=$(lease pending-blocking "$nn") || die "pending create state UNAVAILABLE; untouched"
  [ -z "$pending" ] && [ -s "$BASELINE_MANIFEST" ] || die "pending create or baseline UNAVAILABLE; untouched"
  info=$(hc --context heydonna server describe "$b" -o json) || die "provider identity UNAVAILABLE; untouched"
  id=$(printf '%s' "$info" | pool_member_provider_id "$b" "$nn") || die "provider identity mismatch; untouched"
  ip=$(printf '%s' "$info" | python3 -I -c 'import json,sys;s=json.load(sys.stdin);assert s["status"]=="running" and all(s["protection"][k] is True for k in ("delete","rebuild"));print(s["public_net"]["ipv4"]["ip"])') \
    || die "provider address/protection UNAVAILABLE; untouched"
  [ -n "$ip" ] && [ "$ip" = "$(cat "$(ip_cache "$b")" 2>/dev/null)" ] || die "pinned address mismatch; untouched"
  alias=$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["alias"])' "$POOL_DIR/$b.lease") \
    || die "lease identity UNAVAILABLE; untouched"
  probe="set -e; test ! -e /var/lib/rtb/rebuild.committed; test ! -L /var/lib/rtb/rebuild.committed;
    test ! -e /var/lib/rtb-preserved; test ! -L /var/lib/rtb-preserved;
    test -f /var/lib/rtb/gen; test ! -L /var/lib/rtb/gen;
    test \"\$(cat /var/lib/rtb/gen)\" = R$committed; timeout 60 cloud-init status --wait >/dev/null"
  pssh "$b" "$probe" || die "REBUILD_RECOVERY_UNAVAILABLE pinned fence, boot or custody differs; untouched"
  out=$(lease recover-rebuild-reset "$b" "$alias" "$id" "$committed" "$retry" "$action" "$$" ${dry:+$dry}) \
    || die "REBUILD_RECOVERY_REFUSED no verified ledger claim; untouched"
  if [ -n "$dry" ]; then printf '%s box=%s provider_id=%s fence=R%s\n' "$out" "$b" "$id" "$committed"; return 0; fi
  rg="$out"
  [[ "$rg" =~ ^[1-9][0-9]*$ ]] || die "REBUILD_RECOVERY_UNAVAILABLE new reset generation"
  if ! pssh "$b" "$probe; $POOL_APT_OFF" || ! pool_reset "$b" fresh 0 "$rg" "R$committed"; then
    lease mark-broken "$b" "$alias" "$rg" "quarantine: rebuild recovery reset UNAVAILABLE; custody retained" || true
    die "REBUILD_RECOVERY_UNAVAILABLE prep or fenced reset failed; not freed"
  fi
  lease reset-acked "$b" "$alias" "$rg" && lease free "$b" "$alias" "$rg" \
    || die "REBUILD_RECOVERY_UNAVAILABLE ledger finalization; not freed by recovery"
  printf 'REBUILD_RECOVERED box=%s provider_id=%s provider_action=%s fence=F%s\n' "$b" "$id" "$action" "$rg"
)

pool_rebuild_one() (
  local b="${1:?box}" alias lg rg prior recovered info id nn image new bf exp out rc oldpid="$$" retire=0 inplace=0 orphan=0 expired=0 _rb_ok=0
  case "${2:-}" in --retire) retire=1;; --in-place) inplace=1;; --reconcile-orphan) inplace=1; orphan=1;; --reconcile-expired) inplace=1; expired=1;; "") ;; *) die "pool_rebuild_one BOX [--retire|--in-place|--reconcile-orphan|--reconcile-expired]";; esac
  trap '[ "$_rb_ok" = 1 ] || pool_stuck_alert "$b" rebuild_failed "rebuild did not finish"' EXIT
  [[ "$b" =~ ^rtb-t?pool-([0-9]{2})-[0-9]{6}$ ]] || die "invalid pool target"
  nn="${BASH_REMATCH[1]}"
  case "$b" in "$POOL_PREFIX"-*) ;; *) die "$b is not in the $POOL_KIND pool (set RTB_POOL_KIND)";; esac
  lease is-member "$b" || die "not a pool member"
  # Refuse a competing provisioning operation; retain the lock across delete/create.
  local lk="$POOL_DIR/provision.lock"
  mkdir "$lk" 2>/dev/null || die "pool provisioning already active"
  trap 'rmdir "'"$lk"'" 2>/dev/null' EXIT
  # An unreconciled pending create for this slot means a server may already exist: no delete, no second create.
  [ -z "$(lease pending-blocking "$nn")" ] || die "slot $nn has an unreconciled pending create (pool-pending); untouched"
  # Custody quarantines (owner work frozen without a preserved ref) are NEVER rebuilt: the custody-resolve audit record is
  # diagnostic only (CTO REVISE ts 1793620208.035889). Recovery = pool-reset (preserve -> verified bundle -> reset).
  if [ "$retire" = 1 ]; then
    [ "$((10#$nn))" -gt "$POOL_SIZE" ] || die "$b index $nn is within the target size $POOL_SIZE; not retired"
    lease is-free "$b" || die "$b is not free; left alone"
  elif [ "$expired" = 1 ]; then
    # Expired browser lease whose owner is gone: identity comes from the ledger; begin-expired-rebuild re-verifies it.
    # A retry of our own refused reconcile leaves the box fenced R<previous rebuild gen>: only that fence is also accepted.
    read -r alias prior recovered <<<"$(python3 -I -c 'import json,sys;l=json.load(open(sys.argv[1]));print(l["alias"],l["gen"],("R%d"%l["rebuild_gen"]) if l.get("state")=="broken" and l.get("prior_reason")=="expired" and isinstance(l.get("rebuild_gen"),int) else "")' "$POOL_DIR/$b.lease" 2>/dev/null)"
    [[ "$alias" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ && "$prior" =~ ^[0-9]+$ ]] || die "EXPIRED_UNKNOWN ledger unreadable"
  else
    read -r alias prior recovered <<<"$(lease rebuild-target "$b")"
    [[ "$alias" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]] || die "target must be broken with exact lease identity and no custody hold"
  fi
  # Provider lookup failure/partial response is UNKNOWN and cannot authorize delete.
  info=$(hc server describe "$b" -o json) || die "provider identity UNKNOWN; untouched"
  id=$(printf '%s' "$info" | pool_member_provider_id "$b" "$nn") || die "provider identity mismatch/partial; untouched"
  if [ "$retire" = 0 ]; then
    image=$(pool_image) || die "baked image lookup UNKNOWN"
    [[ "$image" =~ ^[0-9]+$ ]] || die "no baked pool image"
  fi
  [ -s "$BASELINE_MANIFEST" ] || die "no baseline content manifest; untouched"
  # CTO ts 1796352440.401339: disposable pool box + no in-flight provider action, checked before any ledger claim.
  if [ "$inplace" = 1 ]; then lease provider-preflight "$b" "$id" >/dev/null || die "provider preflight refused (type/role/lock/in-flight action); untouched"; fi
  if [ "$retire" = 1 ]; then
    read -r alias exp rg <<<"$(lease begin-retire "$b" "$id" "$oldpid")"; lg=0
    [[ "$rg" =~ ^[0-9]+$ && "$exp" =~ ^F[0-9]+$ ]] || die "$b is not free; left alone"
  else
    if [ "$expired" = 1 ]; then
      lg="$prior"
      out=$(lease begin-expired-rebuild "$b" "$alias" "$oldpid" "$id" "$lg") || die "EXPIRED_UNKNOWN claim refused; lease untouched"
      read -r lg rg <<<"$out"
    elif [ "$orphan" = 1 ]; then
      lg=$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1]))["gen"])' "$POOL_DIR/$b.lease") || die "ORPHAN_UNKNOWN ledger unreadable"
      out=$(lease begin-orphan-rebuild "$b" "$alias" "$oldpid" "$id" "$lg" "$prior") || die "ORPHAN_UNKNOWN claim refused; custody retained"
      read -r lg rg <<<"$out"
    else
      read -r lg rg <<<"$(lease begin-rebuild "$b" "$alias" "$oldpid")"
    fi
    [[ "$rg" =~ ^[0-9]+$ ]] || die "target no longer broken or custody-held"
  fi
  # CTO REVISE 2 P2: the ledger only rebinds to R<rg> on box-attested CAS evidence; a refusal before any box change
  # keeps the prior expected/observed fence; a lost transport keeps the bounded set {exp, R<rg>}.
  abort() {  # $1 evidence observed|unchanged|unknown  $2 reason
    lease rebuild-abort "$b" "$alias" "$rg" "$1" "${exp:--}" "$2" >/dev/null 2>&1
    die "$2; member re-quarantined (evidence=$1), no delete/create"; }
  # Expected fence: the quarantined lease gen, its probe X<gen>, or the prior reset R<prior> only (never adopt another).
  # No SSH multiplexing: a shared master would put another command's channels in this check's own session scope.
  mux_close "$b"; RTB_SSH_MUX=0
  bf=$(pssh "$b" 'cat /var/lib/rtb/gen' 2>/dev/null) || abort unchanged "REBUILD_DISCOVERY_UNKNOWN box fence unreadable"
  if [ "$retire" = 1 ]; then
    [ "$bf" = "$exp" ] || abort unchanged "REBUILD_FENCE_MISMATCH box=$bf expected verified-free $exp"
  else
    case "$bf" in "$lg"|"X$lg"|"R$prior"|"${recovered:-__no_recovery_fence__}") exp="$bf";; *) abort unchanged "REBUILD_FENCE_MISMATCH box=$bf";; esac
  fi
  # ONE SSH session (CTO REVISE 2 P1-2): the box-side rebuild mode CASes to R<rg>, discovers, seals the SSH listener,
  # re-discovers, then HOLDS reset.lock+fence.lock and waits on this same stdin. FINAL re-runs every check right before
  # the provider delete; DONE (after the delete) or EOF ends it. No second connection is needed (or possible) after the seal.
  local wd spid ok=0
  wd=$(mktemp -d "${TMPDIR:-/tmp}/rtb-rebuild.XXXXXXXX") && mkfifo "$wd/ctl" || abort unchanged "local control channel failed"
  trap 'exec 5>&- 2>/dev/null; [ -n "${spid:-}" ] && kill "$spid" 2>/dev/null; /bin/rm -f "$wd/ctl" "$wd/out"; rmdir "$wd" 2>/dev/null; rmdir "'"$lk"'" 2>/dev/null' EXIT
  trap '' PIPE
  pssh "$b" "bash -s -- rebuild $lg $rg $exp${expired:+ expired-reconcile}" <"$wd/ctl" >"$wd/out" 2>&1 & spid=$!
  exec 5>"$wd/ctl"
  # Control writes run in subshells: on macOS bash 3.2 a builtin printf that hits EPIPE on fd 5 keeps its stdio buffer and
  # leaks it into a later $(...) capture ("ABORT\nobserved" evidence -> rebuild-abort refused, member stuck rebuilding).
  ( { reset_payload ""; printf '%s\n' "$RB_MARK"; } >&5 ) 2>/dev/null
  rb_wait() {  # $1 ERE; 0 when seen; 1 when the session ended without it or timed out
    local i; for i in $(seq 1 "${RB_WAIT_TICKS:-3000}"); do
      grep -qE "$1" "$wd/out" && return 0
      kill -0 "$spid" 2>/dev/null || { grep -qE "$1" "$wd/out"; return $?; }
      sleep 0.2; done; return 1; }
  rb_evidence() {
    if grep -q "^POOL_REBUILD_CAS fence=R$rg observed" "$wd/out"; then echo observed
    elif grep -qE '^POOL_RESET_(GEN_MISMATCH|BUSY)|^POOL_RESET_FAIL (bad_args|bad_mode|state_dir|lock)' "$wd/out"; then echo unchanged
    else echo unknown; fi; }
  rb_stop() {  # $1 reason: ABORT the session (box restores SSH, keeps R<rg>), re-quarantine with evidence
    ( printf 'ABORT\n' >&5 ) 2>/dev/null; exec 5>&-; wait "$spid" 2>/dev/null; spid=""
    grep -E '^POOL_' "$wd/out" >&2
    abort "$(rb_evidence)" "$1 $(grep -m1 -E 'POOL_REBUILD_REFUSED|POOL_RESET_[A-Z_]+' "$wd/out" | cut -c1-200)"; }
  sealed() {  # $1 reason: the provider action may have been issued -> no unseal, no second action
    { exec 5>&-; } 2>/dev/null; RB_WAIT_TICKS=150 rb_wait '^POOL_REBUILD_SEALED_QUARANTINE' || true
    grep -E '^POOL_(REBUILD|RESET)_' "$wd/out" >&2
    lease rebuild-sealed "$b" "$alias" "$rg" "$1" >/dev/null 2>&1
    die "$1; SEALED quarantine kept (no SSH restore, no admission, no replacement create; fence R$rg) until authoritative deletion/non-deletion disposition"; }
  rb_wait "^POOL_REBUILD_FENCED fence=R$rg " || rb_stop "rebuild quiescence refused/UNKNOWN"
  lease rebuild-fenced "$b" "$alias" "$rg" || rb_stop "ledger moved during rebuild"
  ( printf 'FINAL\n' >&5 ) 2>/dev/null
  rb_wait "^POOL_REBUILD_FINAL_OK fence=R$rg" || rb_stop "final pre-delete check refused/UNKNOWN"
  # The claim is re-checked immediately before any provider mutation. A concurrent reset that
  # recovered, freed or regranted this member fails here, and neither disable nor delete runs.
  lease rebuild-fenced "$b" "$alias" "$rg" || rb_stop "generation moved before provider action; no delete"
  if [ "$inplace" = 1 ]; then
    # Same server, same id, same allocation. Custody is pinned before the rebuild action.
    # A lost response stays sealed and is not replayed; delete is not the retry.
    lease provider-preflight "$b" "$id" >/dev/null || rb_stop "provider action in flight or identity changed; no rebuild"
    lease rebuild-commit "$b" "$alias" "$rg" "$id" rebuild || rb_stop "ledger commit refused; no rebuild"
    hc server disable-protection "$id" rebuild >/dev/null || sealed "disable rebuild protection failed; no rebuild issued"
    ( printf 'COMMIT\n' >&5 ) 2>/dev/null
    rb_wait "^POOL_REBUILD_COMMITTED fence=R$rg" || sealed "commit not acknowledged; no rebuild"
    hc server rebuild "$id" --image "$image" >/dev/null || sealed "rebuild action UNKNOWN; same server kept, no delete"
    hc server enable-protection "$id" delete rebuild >/dev/null || log "pool: $b protection restore failed after in-place rebuild"
    ( printf 'DONE\n' >&5 ) 2>/dev/null; exec 5>&-
    kill "$spid" 2>/dev/null; wait "$spid" 2>/dev/null; spid=""
    log "pool: $b rebuilt in place id=$id image=$image (no delete)"
    printf 'POOL_REBUILD_IN_PLACE box=%s id=%s image=%s\n' "$b" "$id" "$image"
    pool_verify_rebuild "$b" "$alias" "$rg" "$id" || return 1
    _rb_ok=1
    return 0
  fi
  grep -E '^POOL_(REBUILD|RESET)_' "$wd/out" || true
  hc server disable-protection "$id" delete rebuild >/dev/null || rb_stop "disable protection failed; no delete"
  # COMMIT phase (CTO REVISE v2 P1, ts 1793342712.674089). Before COMMIT every refusal is pre-destructive and the box may
  # restore SSH. The box persists and acks COMMIT BEFORE the delete can be issued; from then on ABORT/EOF/timeout on the
  # box never restore SSH, and the ledger keeps the member rebuilding+committed (sealed quarantine) until an
  # authoritative deletion/non-deletion disposition. An unacked COMMIT is handled the same way by the box (it decides).
  ( printf 'COMMIT\n' >&5 ) 2>/dev/null
  rb_wait "^POOL_REBUILD_COMMITTED fence=R$rg" || rb_stop "commit not acknowledged; no delete"
  lease rebuild-commit "$b" "$alias" "$rg" "$id" delete || rb_stop "ledger commit refused; no delete"
  # Locks are still held on the box (session alive) through this delete.
  kill -0 "$spid" 2>/dev/null || sealed "rebuild session lost after commit, before delete; NO delete issued"
  hc server delete "$id" >/dev/null || sealed "delete outcome UNKNOWN (accepted delete with lost ACK possible)"
  ( printf 'DONE\n' >&5 ) 2>/dev/null; exec 5>&-
  kill "$spid" 2>/dev/null; wait "$spid" 2>/dev/null; spid=""
  if [ "$retire" = 1 ]; then
    # An acknowledged delete is not yet proof of absence. UNKNOWN retains the sealed member/reservation.
    local remaining
    remaining=$(hc server list -o json) || die "delete verification UNKNOWN; sealed custody retained"
    remaining=$(printf '%s' "$remaining" | python3 -I -c 'import json,sys; xs=json.load(sys.stdin); assert isinstance(xs,list); print(sum(str(x["id"])==sys.argv[1] or x["name"]==sys.argv[2] for x in xs))' "$id" "$b") || die "delete verification malformed; sealed custody retained"
    [ "$remaining" = 0 ] || die "delete not yet verified; sealed custody retained"
    lease remove-member "$b" >/dev/null || die "retired member removal refused (server $id deleted)"
    cleanup_pool_pin "$b"; /bin/rm -f "$(ip_cache "$b")" "$POOL_DIR/$b.gen" "$POOL_DIR/$b.qatools"
    printf 'POOL_RETIRE_OK box=%s id=%s fence=%s->R%s custody=no_retained_bundles\n' "$b" "$id" "$exp" "$rg"
    _rb_ok=1
    return 0
  fi
  if [ "$((10#$nn))" -gt "$POOL_SIZE" ]; then
    lease remove-member "$b" >/dev/null || die "above-target member removal refused (server $id deleted)"
    cleanup_pool_pin "$b" || true
    /bin/rm -f "$(ip_cache "$b")" "$POOL_DIR/$b.gen" "$POOL_DIR/$b.qatools"
    log "pool: $b slot $nn is above target $POOL_SIZE; removed, not recreated"
    _rb_ok=1
    return 0
  fi
  cleanup_pool_pin "$b" || die "pin cleanup failed"
  /bin/rm -f "$(ip_cache "$b")"
  # Reuse the existing baked-image creation/reset path, exactly one slot. Keep the
  # old member registered as rebuilding until the replacement's reset verifies.
  pool_create_one "$nn" "$image" || die "replacement failed; original rebuilding record and any pending-create record retained"
  new=$(lease members | grep "^$POOL_PREFIX-$nn-" | grep -v "^$b$")
  [ -n "$new" ] && [ "$(printf '%s\n' "$new" | wc -l | tr -d ' ')" = 1 ] || die "replacement identity ambiguous"
  lease remove-member "$b" >/dev/null || die "old rebuilding member removal refused"
  printf 'POOL_REBUILD_OK old=%s old_id=%s new=%s type=%s image=%s reset=verified\n' "$b" "$id" "$new" "$POOL_CREATED_TYPE" "$image"
  _rb_ok=1
)
# S141 admin path, run by PM from the rtb-pool-alert-processing skill; reap NEVER runs it (Rajiv ts 1796393914.828499).
# Same-ID in-place rebuild of a disposable TEST-pool box whose on-box fence cannot be read (SSH banner timeout,
# REBUILD_DISCOVERY_UNKNOWN, custody quarantine) so pool_rebuild_one cannot run. Preconditions, all fail-closed:
# owner lane provably dead (MoP lane_live), ledger lease broken|expired with no hold/custody and no live pid, provider
# server running + unlocked + zero in-flight actions, generation bumped forward, audit row citing AUTHORITY_TS, rebuild
# custody pinned in the ledger BEFORE any provider action. Then rebuild from the rtb-tpool-image snapshot and admit only
# after the existing verified fresh reset (pool_verify_rebuild -> rebuild-reset-result). Never deletes a VM.
# An uncertain provider outcome is sealed: no second action, no delete; `list` shows the member still rebuilding.
pool_rebuild_unreachable() (
  [ "$#" = 2 ] || die "pool-rebuild-unreachable BOX AUTHORITY_TS (test pool, PM admin; AUTHORITY_TS = Slack ts of the OK)"
  local b="$1" auth="$2" nn info id image alias lg rg chk lk="$POOL_DIR/provision.lock"
  [[ "$b" =~ ^rtb-tpool-([0-9]{2})-[0-9]{6}$ ]] || die "invalid test-pool box"
  nn="${BASH_REMATCH[1]}"
  [ "$POOL_KIND" = test ] && [[ "$b" = "$POOL_PREFIX"-* ]] || die "$b is not in the test pool"
  [[ "$auth" =~ ^[0-9]{10}\.[0-9]{6}$ ]] || die "AUTHORITY_TS must be a Slack ts (e.g. 1796393431.363999)"
  lease is-member "$b" || die "not a pool member"
  mkdir "$lk" 2>/dev/null || die "pool provisioning already active; untouched"
  trap 'rmdir "'"$lk"'" 2>/dev/null' EXIT
  [ -z "$(lease pending-blocking "$nn")" ] || die "slot $nn has an unreconciled pending create; untouched"
  chk=$("${RTB_PY:-python3}" -I "${RTB_WATCH_PY:-$HOME/.claude/scripts/rtb-pool-watch.py}" owner-dead --dir "$POOL_DIR" --box "$b") \
    || die "owner not provably dead (${chk:-no answer}); untouched"
  read -r alias lg <<<"$(python3 -I -c 'import json,sys;l=json.load(open(sys.argv[1]));print(l["alias"],l["gen"])' "$POOL_DIR/$b.lease" 2>/dev/null)"
  [[ "$alias" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ && "$lg" =~ ^[0-9]+$ ]] || die "lease identity unreadable (is the box free?); untouched"
  info=$(hc server describe "$b" -o json) || die "provider identity UNKNOWN; untouched"
  id=$(printf '%s' "$info" | pool_member_provider_id "$b" "$nn") || die "provider identity mismatch; untouched"
  image=$(pool_image) && [[ "$image" =~ ^[0-9]+$ ]] || die "baked pool image UNAVAILABLE; untouched"
  [ -s "$BASELINE_MANIFEST" ] || die "no baseline content manifest; untouched"
  rg=$(lease begin-unreachable-rebuild "$b" "$alias" "$$" "$id" "$lg" "$auth") \
    || die "UNREACHABLE_REFUSED ledger claim refused; untouched"
  [[ "$rg" =~ ^[1-9][0-9]*$ ]] || die "rebuild generation UNAVAILABLE; untouched"
  mux_close "$b"
  hc server disable-protection "$id" rebuild >/dev/null \
    || { lease rebuild-sealed "$b" "$alias" "$rg" "disable rebuild protection failed; no rebuild issued" >/dev/null 2>&1
         die "disable rebuild protection failed; member kept rebuilding (custody pinned), no rebuild issued"; }
  hc server rebuild "$id" --image "$image" >/dev/null \
    || { lease rebuild-sealed "$b" "$alias" "$rg" "rebuild action UNKNOWN; same server kept, no delete" >/dev/null 2>&1
         die "rebuild action UNKNOWN; sealed, no second action and no delete"; }
  hc server enable-protection "$id" delete rebuild >/dev/null || log "pool: $b protection restore failed after in-place rebuild"
  log "pool: $b rebuilt in place id=$id image=$image gen=$rg authority_ts=$auth (unreachable path, no delete)"
  printf 'POOL_UNREACHABLE_REBUILD box=%s id=%s image=%s generation=%s authority_ts=%s\n' "$b" "$id" "$image" "$rg" "$auth"
  pool_verify_rebuild "$b" "$alias" "$rg" "$id" || die "rebuilt but fresh reset not verified; member broken with custody retained"
  printf 'POOL_UNREACHABLE_REBUILD_OK box=%s fence=F%s reset=verified (free)\n' "$b" "$rg"
)
# S141 admin path; never run from reap. Old remote processes/holds are not lease owners.
pool_force_replace() (
  [ "$#" = 1 ] || die "pool-force-replace BOX"
  local b="$1" nn slot lk="$POOL_DIR/provision.lock" pending info id image rg remaining
  local RTB_ALERT_POST=/usr/bin/true RTB_BURST_RESID=
  [[ "$b" =~ ^rtb-t?pool-([0-9]{2})-[0-9]{6}$ ]] || die "invalid pool target"
  nn="${BASH_REMATCH[1]}"; slot=$((10#$nn))
  case "$b" in "$POOL_PREFIX"-*) ;; *) die "$b is not in the $POOL_KIND pool (set RTB_POOL_KIND)";; esac
  case "$nn" in 00|90|91) die "not an ordinary pool slot";; esac
  lease force-replace-check "$b" || return $?
  mkdir "$lk" 2>/dev/null || die "pool provisioning already active; untouched"
  trap 'rmdir "'"$lk"'" 2>/dev/null' EXIT
  pending=$(lease pending-blocking "$nn") || die "slot create state UNAVAILABLE; untouched"
  [ -z "$pending" ] || die "slot $nn has an unreconciled pending create (pool-pending); untouched"
  info=$(hc server describe "$b" -o json) || die "provider identity UNAVAILABLE; untouched"
  id=$(printf '%s' "$info" | pool_member_provider_id "$b" "$nn") || die "provider identity mismatch/partial; untouched"
  image=$(pool_image) && [[ "$image" =~ ^[0-9]+$ ]] || die "baked pool image UNAVAILABLE; untouched"
  [ -s "$BASELINE_MANIFEST" ] || die "no baseline content manifest; untouched"

  # Recheck the owner and reserve the slot in the same locked ledger transaction.
  rg=$(lease force-replace-commit "$b" "$id" "$$") || return $?
  [[ "$rg" =~ ^[1-9][0-9]*$ ]] || die "delete custody generation UNAVAILABLE; no delete"
  hc server disable-protection "$id" delete rebuild >/dev/null || die "disable protection UNAVAILABLE; no delete issued"
  hc server delete "$id" >/dev/null || die "delete outcome UNAVAILABLE; custody retained, no create"
  remaining=$(hc server list -l "role=$POOL_ROLE,pool_slot=$nn" -o json) || die "delete verification UNAVAILABLE; custody retained, no create"
  printf '%s' "$remaining" | python3 -I -c 'import json,sys; sys.exit(0 if json.load(sys.stdin) == [] else 1)' \
    || die "slot $nn not verified empty after delete; no create"
  lease remove-member "$b" >/dev/null || die "member removal refused (server $id deleted)"
  cleanup_pool_pin "$b" || log "pool: $b old pin cleanup failed"
  /bin/rm -f -- "$(ip_cache "$b")" "$POOL_DIR/$b.qatools"
  printf 'POOL_FORCE_REPLACE_DELETED box=%s id=%s generation=%s slot=%s; starting replacement\n' "$b" "$id" "$rg" "$nn"
  # Replacing an existing above-target member is 1-for-1; do not grow the pool.
  [ "$slot" -le "$POOL_SIZE" ] || POOL_SIZE="$slot"
  pool_create_one "$nn" "$image" || die "replacement UNAVAILABLE; slot $nn deleted, check pool-pending"
  printf 'POOL_FORCE_REPLACE_OK old=%s slot=%s generation=%s reset=verified\n' "$b" "$nn" "$rg"
)

# Pending creates (CTO REVISE 2 P1-1, ts 1793339150.780249). Listing is read-only. `clear` runs under the provision lock and
# releases a record ONLY by compare-and-set on the exact record observed before the provider reads, and ONLY for a
# definite disposition: rejected (definite non-creation) or deleted (state created = positively identified exact server,
# now absent by name AND no server of any name carries this slot label). dispatching/unknown is NEVER cleared, whatever
# its age or creator PID (CTO REVISE v2 P1, ts 1793342712.674089): absent reads do not prove the original request did not
# create. A server seen for a dispatching/unknown record is recorded as created (CAS), never adopted or deleted here.
#   pool-pending                         -> <slot> <name> <state> attempt=<n> provider=EXISTS:<id>|ABSENT|UNKNOWN
#   pool-pending clear NN NAME
cmd_pool_pending() (
  local rec slot name st att pv d img loc at absent=0 lst
  if [ "${1:-}" = clear ]; then
    slot="${2:?slot}"; name="${3:?name}"
    [ -z "${4:-}" ] || die "pool-pending clear takes no flags (no abandon path: UNKNOWN custody is kept until a definite disposition)"
    local lk="$POOL_DIR/provision.lock"
    mkdir "$lk" 2>/dev/null || die "pool provisioning active; retry later"
    trap 'rmdir "'"$lk"'" 2>/dev/null' EXIT
    rec=$(lease pending "$slot"); [ -n "$rec" ] || die "no pending record for slot $slot"
    read -r d st att img loc at <<<"$(printf '%s' "$rec" | python3 -I -c 'import json,sys;r=json.load(sys.stdin);print(r["name"],r["state"],r["attempt"],r["image"],r["location"],r["at"])')"
    [ "$d" = "$name" ] || die "name mismatch (record: $d)"
    if [ "$st" = rejected ]; then
      lease create-clear "$slot" "$name" "$img" "$loc" "$att" "$st" "$at" rejected || die "record changed; nothing cleared"
      log "pending create $slot/$name cleared (definite rejection)"; return 0
    fi
    if d=$(hcloud server describe "$name" -o json 2>&1); then
      if [ "$st" = dispatching ] || [ "$st" = unknown ]; then
        lease create-observe "$slot" "$name" "$img" "$loc" "$att" "$st" "$at" || die "record changed; nothing recorded"
        die "server $name EXISTS: recorded as created (owned); adopt or delete it deliberately"
      fi
      die "server $name EXISTS; not clearing"
    fi
    printf '%s' "$d" | grep -qiE 'server not found|not_found' || die "provider answer not a definite absence; custody kept"
    lst=$(hcloud server list -l "role=$POOL_ROLE,pool_slot=$slot" -o json 2>/dev/null) || die "slot label read UNKNOWN; custody kept"
    # Every outstanding exact-slot attempt resource (any name with this slot label), not only the recorded name.
    lst=$(printf '%s' "$lst" | python3 -I -c 'import json,sys;print(" ".join(s.get("name","?") for s in json.load(sys.stdin)))') \
      || die "slot label read malformed; custody kept"
    [ -z "$lst" ] || die "slot $slot label read shows server(s): $lst; custody kept"
    case "$st" in
      created) lease create-clear "$slot" "$name" "$img" "$loc" "$att" "$st" "$at" deleted || die "record changed or refused; custody kept";;
      dispatching|unknown) die "state=$st: custody kept as consumed capacity regardless of age/PID (no definite disposition; no abandon, no recreate)";;
      *) die "unknown state $st; custody kept";;
    esac
    log "pending create $slot/$name cleared (state=$st)"; return 0
  fi
  lease pending | while IFS= read -r rec; do
    read -r slot name st att <<<"$(printf '%s' "$rec" | python3 -I -c 'import json,sys;r=json.load(sys.stdin);print(r["slot"],r["name"],r["state"],r["attempt"])')"
    if d=$(hcloud server describe "$name" -o json 2>&1); then
      pv="EXISTS:$(printf '%s' "$d" | python3 -I -c 'import json,sys;print(json.load(sys.stdin).get("id","?"))' 2>/dev/null || echo '?')"
    elif printf '%s' "$d" | grep -qiE 'server not found|not_found'; then pv=ABSENT; else pv=UNKNOWN; fi
    printf '%s %s %s attempt=%s provider=%s\n' "$slot" "$name" "$st" "$att" "$pv"
  done
)

# Manual reset of a quarantined/expired pool box (admin): pool-reset <rtb-pool-NN-...>
# Admin: retry a quarantined/broken box (re-runs the fenced reset; unaccounted work quarantines it again, never killed).
cmd_pool_reset() {  # pool-reset BOX [LEASE_GEN]  (LEASE_GEN only for pre-fix broken records; see pool_release)
  local b="${1:?pool box}" alias
  if [ "${2:-}" = --rebuild ]; then
    [ "$#" = 2 ] || die "pool-reset BOX --rebuild takes one target"
    pool_rebuild_one "$b" --in-place; return $?
  fi
  [ -n "${2:-}" ] && export RTB_RESET_LEASE_GEN="$2"
  lease is-member "$b" || die "not a pool member"
  alias=$(python3 -I -c 'import json,sys;print(json.load(open(sys.argv[1])).get("alias","-"))' "$POOL_DIR/$b.lease" 2>/dev/null) || die "$b has no lease record (free)"
  pool_release "$b" "$alias"
}

# Audited custody note (PM 2026-11-02; Rajiv D0AMF0XE6TS thread 1793614728.759459, ts 1793615144.387249):
#   custody-resolve <lease alias> --by <who> --reason "<text>"
# Records who/when/why on a broken|expired lease (ledger + custody-audit.jsonl) and changes NOTHING else. Under the ledger
# lock it refuses while the lease's launcher pid or any local process referencing the alias is alive, and re-verifies on
# the box that no lease-generation process and no other SSH session exists. DIAGNOSTIC ONLY (CTO REVISE ts
# 1793620208.035889): it never lets `pool-reset BOX --rebuild` accept a custody quarantine, and it goes stale on any later
# change of that lease's state/reason/generations. Custody is released only by the preservation path (`pool-reset BOX`).
cmd_custody_resolve() {
  local alias="${1:-}" by="" reason="" info real
  [[ "$alias" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]] || die "custody-resolve <lease alias> --by <who> --reason <text>"
  shift
  while [ $# -gt 0 ]; do case "$1" in --by) by="${2:-}"; shift 2;; --reason) reason="${2:-}"; shift 2;; *) die "unknown arg $1";; esac; done
  [ -n "$by" ] && [ -n "$reason" ] || die "custody-resolve needs --by and --reason"
  info=$(lease lookup "$alias") || die "unknown lease $alias in the $POOL_KIND pool"
  read -r real _ _ <<<"$info"
  local lg; lg=$(python3 -I -c 'import json,sys;print(int(json.load(open(sys.argv[1])).get("gen",0)))' "$POOL_DIR/$real.lease") || die "lease record unreadable"
  # Box-side verification, run by the ledger under its lock (exported fns: pssh + its helpers are in this shell).
  export -f pssh box_ssh_options box_ip box_known_hosts hc dbg ip_cache inventory inv_invalidate log die 2>/dev/null
  export RTB_STATE KNOWN_HOSTS_DIR KEY RTB_MUX_DIR INV_TTL RTB_SSH_MUX=0 CUST_LG="$lg"
  RTB_CUSTODY_VERIFY_CMD='out=$(pssh "$1" "n=\$(cat /sys/fs/cgroup/rtb.slice/rtb-g$CUST_LG-*.scope/cgroup.procs 2>/dev/null | wc -l); s=\$(loginctl list-sessions --no-legend 2>/dev/null | grep -c .); echo lease_procs=\$n sessions=\$s") || { echo "box unreachable"; exit 1; }; echo "$out"; case "$out" in "lease_procs=0 sessions=1") exit 0;; *) exit 1;; esac' \
    lease custody-resolve "$alias" "$by" "$reason"
}
# Shrink: retire ONE free member above the target size (CTO REVISE ts 1793620208.035889). It runs the SAME single-member
# fenced/quiescent pre-delete custody boundary as rebuild (pool_rebuild_one --retire): begin-retire under the ledger lock,
# provider-ID pin, box fence CAS F<n> -> R<rg>, full discovery, retained-custody-bundle refusal (present or UNKNOWN) at
# pre_seal/post_seal/FINAL, COMMIT before delete, and an UNKNOWN delete is a sealed quarantine with no second dispatch.
# A leased/broken/expired box is refused and left alone; any refusal leaves the member quarantined (never granted).
pool_burst_destroy() {
  local b="$1" rid
  rid=$(lease burst-for-box "$b") || return 0  # normal member: no burst reservation
  lease burst-deleting "$rid" "$b" || return 1
  # Reuse the canonical provider-ID-pinned, box-sealed, fenced retirement path.
  cmd_pool_retire "$b" || { log "BURST_DELETE_UNKNOWN $b: capacity retained; reconcile-only"; return 1; }
  lease burst-gone "$rid" "$b" || return 1
  log "BURST_DELETED_VERIFIED $b"
}

cmd_pool_retire() {
  local b="${1:?pool box}"
  [ "$#" = 1 ] || die "pool-retire BOX"
  [[ "$b" =~ ^rtb-t?pool-[0-9]{2}-[0-9]{6}$ ]] || die "invalid pool target"
  case "$b" in "$POOL_PREFIX"-*) ;; *) die "$b is not in the $POOL_KIND pool (set RTB_POOL_KIND)";; esac
  pool_rebuild_one "$b" --retire || return $?
  log "pool: retired free $b (index > target $POOL_SIZE) through the fenced custody boundary"
}

sub="${1:-}"; shift || true
# Progress line only: no provider, lease or box. Used by a lane before `up` so the receipt exists while the pool queues.
if [ "$sub" = progress ]; then rtb_wait_state "${1:-}"; exit 0; fi
# redgreen --dry-run: print the quoted remote script only; before any provider, lease or box resolution.
if [ "$sub" = redgreen ] && [ "${1:-}" = --dry-run ]; then shift; [ $# -gt 0 ] || die "redgreen --dry-run <box> --cmd ... (--revert ... | --red-ref ...)"; cmd_redgreen "$1" --dry-run "${@:2}"; return $?; fi
# P0 preemption fence: gate BEFORE the Mac-first provider dispatch below (mac_up reserves Mac capacity, an effect) and before any pool lease.
[ "$sub" != up ] || fence_gate lease
# Mac provider: shared command bodies, isolated transport and atomic capacity reservation.
source "$HOME/.claude/scripts/remote-test-box-mac.sh"
if [ "$sub" = list ]; then
  list_provider="${PROVIDER:-hetzner}"
  if [ "${1:-}" = --provider ]; then list_provider="${2:-}"; shift 2; fi
  [ "$#" = 0 ] || die 'list takes only --provider mac|hetzner'
  case "$list_provider" in
    mac) mac_provider_dispatch list; return $?;;
    auto) printf '%s\n' '== Mac test boxes =='; mac_provider_dispatch list || printf '%s\n' 'UNAVAILABLE Mac inventory' >&2;;
    hetzner) ;;
    *) die "unknown provider: $list_provider";;
  esac
fi
if [[ "${1:-}" =~ ^rtb-mac- ]]; then
  mac_provider_dispatch "$sub" "$@"; return $?
fi
if [ "$sub" = up ]; then
  # RTB_PROVIDER_DISPATCH_START
  mac_selected="${PROVIDER:-hetzner}"  # Hetzner by default (2026-12-05); Mac only via --provider mac|auto or PROVIDER=mac|auto
  RTB_REQUESTED_PROVIDER="$mac_selected"
  mac_args=("$@"); mac_no_fallback=0
  for ((mac_i=0; mac_i<${#mac_args[@]}; mac_i++)); do
    case "${mac_args[$mac_i]}" in
      --provider) mac_selected="${mac_args[$((mac_i+1))]:-}";;
      --no-fallback) mac_no_fallback=1;;
    esac
  done
  # --no-fallback outranks the provider env and CLI flag. Normalize argv too: cmd_up parses --provider again.
  if [ "$mac_no_fallback" = 1 ]; then
    mac_selected=hetzner; RTB_REQUESTED_PROVIDER=hetzner; PROVIDER=hetzner
    for ((mac_i=0; mac_i<${#mac_args[@]}; mac_i++)); do
      if [ "${mac_args[$mac_i]}" = --provider ]; then mac_args[$((mac_i+1))]=hetzner; fi
    done
    set -- "${mac_args[@]}"
    log '--no-fallback: Linux-only (no Mac or pool overflow)'
  fi
  case "$mac_selected" in mac|auto|hetzner)
    if [ "$mac_selected" != hetzner ]; then
      mac_up "$@"; mac_rc=$?
      [ "$mac_rc" != 0 ] || return 0
      [ "$mac_rc" = 75 ] || return "$mac_rc"
      if [ "$mac_selected" = auto ]; then
        RTB_FALLBACK_REASON="mac_error:$mac_rc"
      fi
      log 'Mac unavailable/busy; falling back to Hetzner'
      # Normalize the provider flag for the existing Hetzner implementation.
      for ((mac_i=0; mac_i<${#mac_args[@]}; mac_i++)); do
        if [ "${mac_args[$mac_i]}" = --provider ]; then mac_args[$((mac_i+1))]=hetzner; fi
      done
      set -- "${mac_args[@]}"; PROVIDER=hetzner
    fi;;
  esac
  # RTB_PROVIDER_DISPATCH_END
fi
# Pool kind for alias / bare pool-name arguments: the ledger that knows the alias (any state) owns it.
if [ -z "${RTB_POOL_KIND:-}" ]; then
  case "${1:-}" in
    rtbl-*) [[ "$1" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]] && RTB_POOL_DIR="$RTB_STATE/pool-cx33" lease lookup "$1" >/dev/null 2>&1 && pool_kind_set test;;
    rtb-tpool-*) pool_kind_set test;;
  esac
fi
# A borrowed cx43 lease lives in the BROWSER ledger whatever pool kind the caller forced (RTB_POOL_KIND=test): route its
# alias there so `down` runs the browser pool's normal reset, never "already released" in the test ledger.
if [[ "${1:-}" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]] && [ "$POOL_KIND" = test ] && ! lease lookup "$1" >/dev/null 2>&1 \
   && RTB_POOL_DIR="$RTB_STATE/pool" lease lookup "$1" >/dev/null 2>&1; then
  pool_kind_set browser
fi
# Commands on a borrowed lease get the cx33 test profile overlay (BORROW_PROFILE).
borrow_profile_for() {  # $1 real box, $2 alias
  python3 -I -c 'import json,sys;l=json.load(open(sys.argv[1]));sys.exit(0 if l.get("borrowed_by_test") and l.get("alias")==sys.argv[2] else 1)' \
    "$POOL_DIR/$1.lease" "$2" 2>/dev/null || return 0
  RTB_BORROW_PROFILE="$BORROW_PROFILE"; boxpath_set
}
# Pool boxes: commands take the lease alias printed as BOX=; it is resolved to (server, generation) and every remote
# command is fenced on that generation. Bare pool names are refused (CTO REVISE ts 1793256903.736229).
# CI-runner fence: no rebuild/reset/replace/quarantine/retire/reap target may be a CI runner or a lent box (hc enforces it again per provider call).
case "$sub" in
  pool-reset|pool-reset-raw|pool-replace|pool-force-replace|pool-rebuild-unreachable|pool-reconcile-expired|pool-reconcile-orphan|pool-recover-rebuild|pool-retire|pool-create-slot|pool-bake|pool-quarantine)
    lent_fence_name "${1:-}" || exit 97;;
  down) if lent_is_alias "${1:-}"; then lent_down "$1"; exit $?; fi; lent_fence_name "${1:-}" || exit 97;;
esac
# A lent-box alias: usable only while the lender still has it lent AND this grant owns it; otherwise requeue exactly like a preempted lease.
case "$sub" in
  run|run-file|sync|push|redgreen|revert-base|ip|push-file|fetch-tar|lease-renew|typecheck|status)
    if lent_is_alias "${1:-}" && ! lent_grant_ok "$1"; then
      rtb_wait_state PREEMPTED; echo "RTB_PREEMPTED lent box $1 was taken back by CI (or the grant ended); rerun \`up\` (it queues) and resume - do not report a failure" >&2; lent_forget "$1"; exit $EX_PREEMPTED
    fi;;
esac
case "$sub" in
  run|run-file|sync|push|redgreen|revert-base|ip|push-file|fetch-tar|lease-renew|typecheck|status)
    if [ -n "${1:-}" ]; then
      if [[ "$1" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]]; then resolve_lease "$1"; borrow_profile_for "$POOL_REAL" "$1"; set -- "$POOL_REAL" "${@:2}"
      elif [[ "$1" =~ ^rtb-t?pool-[0-9]{2}-[0-9]{6}$ ]] && [ "$sub" != ip ]; then die "bare pool box name refused: use the BOX= lease alias from \`up\`"
      fi
    fi;;
esac
case "$sub" in
  queue) for kind in browser test; do pool_kind_set "$kind"; printf '== %s queue ==\n' "$kind"; lease queue || exit $?; done;;
  queue-metrics) for kind in browser test; do pool_kind_set "$kind"; lease metrics "$@" || exit $?; done;;
  keepalive) cmd_keepalive "$@";;
  up) fence_gate lease; cmd_up "$@";; run) cmd_run "$@"; post_fence_check $?;; run-file) cmd_run_file "$@"; post_fence_check $?;;
  status) cmd_status "$@"; post_fence_check $?;;
  typecheck) cmd_typecheck "$@"; post_fence_check $?;;
  sync) cmd_sync "$@"; post_fence_check $?;; push) cmd_push "$@"; post_fence_check $?;;
  redgreen) cmd_redgreen "$@"; post_fence_check $?;; revert-base) [ -n "$FENCE_ALIAS" ] || die "UNAVAILABLE revert-base needs a lease alias"; cmd_revert_base "$@"; post_fence_check $?;; down) cmd_down "$@";; list) cmd_list;; reap) cmd_reap;; ip) box_ip "${1:?box}";;
  job-alive) [ "$#" = 3 ] || die "job-alive POOL_BOX LEASE_GEN JOB"
    if [[ "$1" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]]; then resolve_lease "$1"; set -- "$POOL_REAL" "${@:2}"; fi
    box="$1"; gen="$2"; job="$3"
    [[ "$gen" =~ ^[1-9][0-9]*$ ]] || die "job-alive LEASE_GEN must be positive"
    [[ "$job" =~ ^[0-9a-f]{24}$ ]] || die "job-alive JOB must be 24 hex"
    # READ-ONLY (waiter liveness): job_probe_script prints the saved identity and exits 0 while the job is alive,
    # exits 1 with UNKNOWN when it is gone/unreadable; a box/transport failure gives empty output.
    out=$(job_probe_script | pssh "$box" "python3 -I - '$gen' '$job'" 2>/dev/null) && { printf '%s\n' "$out"; exit 0; }
    if [ -n "$out" ]; then printf '%s\n' "$out"; exit 1; fi
    echo "UNKNOWN box probe unavailable" >&2; exit 3;;
  job-busy) [ "$#" = 2 ] && [[ "$2" =~ ^[1-9][0-9]*$ ]] || die "job-busy POOL_BOX LEASE_GEN"; lease is-member "$1" || die "$1 is not a pool member"
    # READ-ONLY (rtb-pool-watch owner-dead): any process in ANY rtb.slice scope (every lease generation, so a moved fence cannot hide a job).
    # BUSY <n> exit 1, IDLE 0 exit 0, anything else (box/transport/cgroup unreadable) UNKNOWN exit 3. LEASE_GEN is only echoed for the audit trail.
    jb_out=$(job_busy_script | pssh "$1" "python3 -I - '$2'" 2>/dev/null) || jb_out=""
    case "$jb_out" in
      "BUSY "[0-9]*" box_gen="*) echo "$jb_out lease_gen=$2"; exit 1;;
      "IDLE 0 box_gen="*) echo "$jb_out lease_gen=$2"; exit 0;;
      *) echo "UNKNOWN box probe unavailable"; exit 3;;
    esac;;
  job-stop-orphan) cmd_job_stop_orphan "$@";;
  pool-provision) cmd_pool_provision;; pool-bake) cmd_pool_bake "$@";; pool-reset) cmd_pool_reset "$@";;
  pool-recover-rebuild) cmd_pool_recover_rebuild "$@";;
  pool-reconcile-expired) [ "$#" = 1 ] && [ "$POOL_KIND" = browser ] || die "pool-reconcile-expired BOX (browser pool only)"; pool_stuck_alert() { :; }; pool_rebuild_one "$1" --reconcile-expired;;
  pool-reconcile-orphan) [ "$#" = 1 ] && [ "$POOL_KIND" = test ] || die "pool-reconcile-orphan BOX (test pool only)"; pool_stuck_alert() { :; }; pool_rebuild_one "$1" --reconcile-orphan;;
  pool-replace) pool_replace_box "${1:?box}";;
  pool-force-replace) pool_force_replace "$@";;
  pool-rebuild-unreachable) pool_kind_set test; pool_rebuild_unreachable "$@";;
  pool-create-slot) cmd_pool_create_slot "$@";;
  pool-baseline) cmd_pool_baseline "$@";; pool-pending) cmd_pool_pending "$@";;
  logs-relay) cmd_logs_relay "$@";;
  custody-resolve) cmd_custody_resolve "$@";;
  pool-retire) cmd_pool_retire "$@";;
  pool-quarantine) [[ "${1:-}" =~ ^rtbl-[0-9a-f]{16}-[0-9]{6}$ ]] || die "pool-quarantine needs a lease alias"
    info=$(lease lookup "$1") || die "unknown lease $1"; read -r real _ _ <<<"$info"
    lease quarantine-leased "$real" "$1" "${2:-owner quarantine}" && log "pool lease $1 on $real QUARANTINED by owner: ${2:-}";;
  push-file) cmd_push_file "$@"; post_fence_check $?;; fetch-tar) cmd_fetch_tar "$@"; post_fence_check $?;;
  lease-renew) [ -n "$FENCE_ALIAS" ] || die "lease-renew needs a pool lease alias"; lease renew "$FENCE_ALIAS" "${2:?ttl seconds}";;
  pool-fn) [ -n "${RTB_POOL_FN_OK:-}" ] || die "pool-fn is an admin/test hook (set RTB_POOL_FN_OK=1)"; fn="$1"; shift; "$fn" "$@";;
  pool-reset-raw) [ -n "${RTB_POOL_FN_OK:-}" ] || die "admin/test hook"; pool_reset "$@" 2>/dev/null; r=$?; printf '%s\n' "$POOL_RESET_OUT"; exit $r;;
  *) sed -n '2,50p' "$0"; exit 2;;
esac; exit $?  # exit inside the parsed list: a mid-run redeploy must not be read as more script
}
main "$@"; exit $?



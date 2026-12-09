#!/usr/bin/env python3
"""Lease ledger for the remote-test-box warm pool (generation-fenced, priority-preemptive).

Sources:
  Rajiv C0ALZJHGE49 thread 1793248804.396899, ts 1793251100.467189 ("ok"): persistent cx43 pool, one lease per box,
    max 2 concurrent boxes per owner.
  Rajiv C0ALZJHGE49 thread 1793299570.404429, ts 1793362516.521459 ("the test boxes are supposed to be cx33. browser boxes
    should be cx43") and ts 1793362672.793199 ("browser testing will need warm pool"): two pools, one ledger dir each
    (RTB_POOL_DIR). The same fencing/lease contract applies to both.
  CTO REVISE, same thread, ts 1793256903.736229: (1) expiry QUARANTINES and refuses work, never authorizes a reset by
    itself; (2) generation fencing on every command / reset / free / mark-broken, reset takeover only with proof the
    old reset exited; (3) fail closed on owner/spend: unknown inventory or an unresolved create counts as OCCUPIED,
    reservations never expire while a create is unresolved, explicit --type obeys the allowed-type policy.
  Rajiv D0AMF0XE6TS thread 1793254511.567489, ts 1793257335.683759: no ephemeral fallback by default (explicit
    --allow-ephemeral only); every lease has a priority P0>P1>P2>untagged; a higher-priority request PREEMPTS the
    lowest-priority lease (newest first within a tier) after a bounded grace, through a generation-fenced release;
    never equal/higher priority; a request that cannot preempt waits in a priority queue.

State in $RTB_STATE/pool (default ~/.cache/rtb-state/pool, mode 700), every read-modify-write under one fcntl lock:
  members              pool box names
  <box>.gen            monotonic generation counter (survives free)
  <box>.lease          {box, owner, prio, id, alias, gen, state, leased_at, expires_at, ...}
       state: leased | preempting (grace running) | expired (TTL passed: quarantined, refuses work, no reset)
              | releasing (reset_gen, reset_pid) | broken (quarantined after a failed/unsafe reset)
  queue/<ticket>.json  waiting requests {owner, prio, at, pid, granted?, pending_box?}
  eph/<resid>.json     ephemeral creates: {owner, pid, at, name, state: creating|created}; counted until resolved
  notices/<alias>.json preemption notice for the preempted owner

Commands (stdout = one receipt line):
  acquire2 OWNER TTL_S PRIO INV_NAMES_FILE|- PID [TICKET] [--allow-ephemeral] [--no-pool]
      INV_NAMES_FILE = fresh provider names of this owner's servers; '-' = inventory unknown -> INVENTORY_UNKNOWN.
      Owner cap = |union of pool boxes, provider servers, named/unnamed create records, pending preemptions| by identity.
      -> LEASE <box> <id> <alias> <gen>            exit 0
         PREEMPT <box> <victim_alias> <deadline> <ticket>  exit 6 (wait to deadline, then preempt-begin)
         QUEUED <ticket> <position>                 exit 7 (retry with TICKET)
         FALLBACK <resid>                           exit 3 (only with --allow-ephemeral)
         OWNER_CAP <n>                              exit 4
         INVENTORY_UNKNOWN                          exit 5
         DUPLICATE_QUEUE <owner> holds <BOX>               exit 10 (pool contended; no second entry)
         OWNER_DEAD_TICKET_CANCELLED <owner>        exit 13 (a queued ticket whose proxy-* owner lane is dead is cancelled, never
                                                    granted; non-lane owners count as live. Other waiters' dead-owner tickets are
                                                    dropped by tickets() with one RTB_DEAD_OWNER_TICKET_CANCELLED stderr line each)
  cancel TICKET
  resolve ALIAS            -> "<box> <gen> <state>" for a lease that may still run work; exit 2 preempted/released
                              (notice printed), 3 expired (quarantined), 1 unknown
  begin-release BOX ALIAS PID [--preempt TICKET] [--expired-idle]
                           -> "<reset_gen> <owner>"; leased|preempting|expired -> releasing. A stale releasing record
                              (>15 min) is taken over only if its reset_pid is dead (proof the old reset exited).
  free BOX ALIAS RESET_GEN          releasing -> free (or hand-off to the pending preempting ticket)
  mark-broken BOX ALIAS RESET_GEN REASON   releasing -> broken (quarantine). ALIAS '-' only for unleased boxes.
  expire                   leased past expires_at -> expired; prints "<box> <alias>" for every expired lease
  preempt-sweep            cancels preemptions whose requester died; prints nothing
  renew ALIAS TTL_S        extend a live lease (capped at 3h from leased_at)
  eph-name RESID NAME      record the server name before create
  eph-resolve RESID created|dropped
  eph-reconcile NAMES_FILE live server names (fresh inventory): a named record seen -> created; a CREATED record whose
                           box is gone -> dropped. An unresolved (creating/dispatched) record is NEVER dropped by age or
                           creator PID (CTO REVISE v2 P1, ts 1793342712.674089): it stays consumed capacity until its exact
                           name is seen (-> created) or eph-resolve records a definite rejection (dropped).
  eph-gone NAME            the box was destroyed
  lookup ALIAS             "<box> <gen> <state>" in any state (owner release path)
  members | is-member BOX | add-member BOX | remove-member BOX | rebuild-due SECS | list | notice ALIAS
  begin-rebuild BOX ALIAS PID      broken -> rebuilding; prints "<lease_gen> <rebuild_gen>" (rebuild_gen = next_gen)
  rebuild-fenced BOX ALIAS RG      the box attests R<RG> sealed: rebuilding -> rebuilding(fenced) (destruction may follow)
  rebuild-commit BOX ALIAS RG PROVIDER_ID
                                   the box attested POOL_REBUILD_COMMITTED (delete may now be issued):
                                   rebuild_committed set and delete_custody={provider_id, generation, issued_at}
                                   is pinned before the provider delete. A later pass reconciles that record;
                                   it must not issue another delete.
                                   From then on the member stays state=rebuilding (sealed quarantine): rebuild-abort,
                                   begin-release and begin-rebuild all refuse it until an authoritative disposition
                                   (exact server gone -> remove-member) (CTO REVISE v2 P1, ts 1793342712.674089).
  provider-preflight BOX PROVIDER_ID   read-only: rc 0 iff the exact named server is a running, unlocked disposable pool
                                   box (cx33 test / cx43 browser, role+slot labels) with zero running Hetzner actions.
  begin-expired-rebuild BOX ALIAS PID PROVIDER_ID LG   browser pool only: claim one EXPIRED lease (owner pid dead, no local
                                   process/pane, provider-preflight clean, audit row) -> rebuilding; prints "LG RG".
  begin-unreachable-rebuild BOX ALIAS PID PROVIDER_ID LG AUTHORITY_TS   test pool only (S141, PM-run, never reap): dead
                                   owner pid, provider-quiet, no hold/custody; one transaction writes the audit row
                                   (authority = Slack ts of the CTO/Rajiv OK), bumps the generation forward, pins rebuild custody
                                   (action=rebuild) -> rebuilding+committed; prints RG. No on-box fence needed.
  rebuild-reset-result BOX ALIAS RG PROVIDER_ID verified|failed REASON
                                   completed same-id rebuild only: verified fresh reset -> free;
                                   verification failure -> broken, retaining provider custody.
  rebuild-sealed BOX ALIAS RG REASON   record an uncertain post-commit outcome (state unchanged, reason appended)
  rebuild-abort BOX ALIAS RG EVIDENCE EXPECT REASON   rebuilding -> broken "quarantine: rebuild refused: ..." (pre-commit only)
                   EVIDENCE observed  = the box attested the CAS to R<RG>: reset_gen/attempt_reset_gen bound to RG
                            unchanged = refused before any box change (read failed / fence mismatch / CAS refused):
                                        prior reset_gen/attempt_reset_gen/acked_fence kept exactly
                            unknown   = transport lost after dispatch: prior values kept AND rebuild_possible_fences =
                                        [EXPECT, R<RG>] (bounded: pool_release reconciles only these)
  Pending creates (CTO REVISE ts 1793335296.727759): pending/<slot>.json {slot, name, image, location, attempt, hostpub,
  pid, at, state: dispatching|rejected|created|unknown}. Persisted BEFORE every provider create; any record blocks every
  further create for that slot until read-only reconciliation (pool-pending) and an explicit clear.
  create-pending SLOT NAME IMAGE LOCATION ATTEMPT HOSTPUB PID   new record, or next attempt after a DEFINITE rejection
  create-outcome SLOT NAME rejected|created|unknown [DETAIL]
  create-done SLOT NAME            member registered after verified reset: record removed
  create-observe SLOT NAME IMAGE LOCATION ATTEMPT STATE AT        CAS: dispatching|unknown -> created (server SEEN)
  create-clear SLOT NAME IMAGE LOCATION ATTEMPT STATE AT DISPOSITION
                   CAS on the exact observed record, under the caller's provision lock. DISPOSITION:
                     rejected  (state rejected: definite non-creation)    deleted (state created, server now absent)
                   dispatching/unknown is NEVER cleared, whatever its age or creator PID (CTO REVISE v2 P1, ts
                   1793342712.674089): it is consumed capacity until the exact server is seen (create-observe ->
                   created -> deleted) or a definite rejection is recorded. There is no abandon disposition.
  pending [SLOT]                   one JSON record per line
  pending-blocking SLOT            prints the record iff it blocks creates (any state except rejected)
  custody-resolve ALIAS BY REASON  audited custody note on a broken|expired lease: DIAGNOSTIC ONLY (CTO REVISE ts
                                   1793620208.035889). It never authorizes a rebuild/retire. Bound to the lease's alias,
                                   gen, reset/attempt gens, state and reason; any later change marks it stale.
  rebuild-target BOX               "<alias> <reset_gen>" iff broken and NOT custody-held. Custody-held (a custody reason
                                   now or at any earlier point of this lease record: sticky custody_hold) is refused
                                   whatever audit record exists; only the preservation path (pool-reset -> preserve ->
                                   verified bundle -> verified reset -> free) leaves it, and the box-side boundary then
                                   still refuses any retained /var/lib/rtb-preserved bundle.
  is-free BOX                      member with no lease record
  begin-retire BOX PROVIDER_ID PID shrink: FREE member (no lease record) -> state=rebuilding retire=1 under the ledger lock
                                   (never granted again); prints "<alias> <expected F fence> <rebuild_gen>". The fenced
                                   rebuild session (rebuild-fenced/commit/sealed/abort) is then the SAME pre-delete
                                   custody boundary as rebuild. Replaces retire-free (unfenced delete).

  borrow OWNER TTL_S PRIO INV_NAMES_FILE|- PID TICKET|- BROWSER_POOL_DIR
                   Cross-pool borrow (Rajiv C0ALZJHGE49 thread 1793983769.601799, ts 1793984609.236429 "do it"): run with
                   RTB_POOL_DIR = the cx33 TEST ledger. Takes BOTH ledger locks in ONE fixed global order (test lock, held by
                   this command, THEN the browser lock, bounded non-blocking wait), re-reads both ledgers under them and grants
                   a FREE cx43 browser box into the BROWSER ledger (same lease fields + borrowed_by_test) iff: test pool has
                   members and 0 free; the request is the head of the test queue (TICKET owned by OWNER+PID, no grant/preempt,
                   nobody ahead) or, with TICKET '-', the test queue has no waiter; the owner cap (both ledgers + inventory)
                   allows it; the browser queue has no waiter; browser free >= RTB_BORROW_KEEP_FREE+1 (default 2 since 2026-12-04, so >= 1
                   stays free). The test ticket is consumed. -> BORROWED <box> <id> <alias> <gen> exit 0; any refusal or
                   lock/ledger error -> NO_BORROW <reason> exit 7 (caller keeps queueing). Release/expiry/reset of a
                   borrowed lease is the browser pool's normal path (its alias lives in the browser ledger).

history.jsonl (append-only, best-effort): {ts, box, event: acquire|release|expire|broken|queue|grant, owner, prio, queue_depth}
"""
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import time

# Two pools, one ledger dir each (Rajiv C0ALZJHGE49 thread 1793299570.404429, ts 1793362516.521459 / 1793362672.793199):
# remote-test-box.sh sets RTB_POOL_DIR to $RTB_STATE/pool (cx43 BROWSER pool, rtb-pool-NN) or $RTB_STATE/pool-cx33 (cx33
# TEST pool, rtb-tpool-NN). Unset = the original $RTB_STATE/pool.
D = os.environ.get("RTB_POOL_DIR") or os.path.join(os.environ.get("RTB_STATE") or os.path.expanduser("~/.cache/rtb-state"), "pool")
OWNER_CAP = 2
NAME_RE = re.compile(r"^rtb-t?pool-[0-9]{2}-[0-9]{6}$")  # rtb-pool-NN (cx43 browser) | rtb-tpool-NN (cx33 test)
ALIAS_RE = re.compile(r"^rtbl-[0-9a-f]{16}-[0-9]{6}$")
STALE_RELEASE_S = 15 * 60
MAX_TTL_S = 3 * 3600
GRACE_S = int(os.environ.get("RTB_PREEMPT_GRACE_S", "60"))
CX33_MIN_PREEMPT_AGE_S = 10 * 60
CX33_KEEPALIVE_FRESH_S = 10 * 60  # Two 5-minute verified job keepalive intervals.
PRIO = {"p0": 3, "hotfix": 3, "p1": 2, "p2": 1, "p3": 0, "test": 0, "": 0}


def lock_dir(d, wait_s=None):
    """Exclusive ledger lock of dir d. wait_s=None blocks (every normal command); a number = bounded non-blocking
    retries, then BlockingIOError (the borrow path's SECOND lock must never stall the test ledger)."""
    os.makedirs(d, mode=0o700, exist_ok=True)
    for sub in ("queue", "eph", "notices"):
        os.makedirs(os.path.join(d, sub), mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(d, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    if wait_s is None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd
    deadline = time.time() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.time() >= deadline:
                os.close(fd)
                raise
            time.sleep(0.1)


def lock():
    # Serialize owner-cap decisions across both pools before taking a pool lock.
    # Borrow retains its existing test -> browser lock order inside this boundary.
    global _owner_lock
    parent = os.path.dirname(os.path.abspath(D))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    _owner_lock = os.open(os.path.join(parent, '.rtb-owner.lock'), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(_owner_lock, fcntl.LOCK_EX)
    return lock_dir(D)


# Cross-pool borrow (Rajiv C0ALZJHGE49 thread 1793983769.601799, ts 1793984609.236429). Lock order is GLOBAL and fixed:
# test ledger lock, then browser ledger lock. Only `borrow` ever holds two locks; every other command holds one.
# 2 -> 1: Tier-1 tuning (PM brief for Rajiv D0AMF0XE6TS ts 1796408493.542169, 2026-12-04): keep >=1 browser box free when lending to test leases.
# Pre-edit backup: rtb-pool-lease.py.bak-20261204-keepfree1.
BORROW_KEEP_FREE = int(os.environ.get("RTB_BORROW_KEEP_FREE", "1"))
BORROW_LOCK_WAIT_S = float(os.environ.get("RTB_BORROW_LOCK_WAIT_S", "5"))
HELD_STATES = ("leased", "preempting", "expired", "releasing", "broken", "rebuilding")


def borrow_peer_dir():
    """Browser ledger that may hold this TEST ledger's owners' borrowed leases ('' when this is not the test ledger)."""
    p = os.environ.get("RTB_BORROW_PEER_DIR", "")
    if p:
        return p
    n = os.path.normpath(D)
    return os.path.join(os.path.dirname(n), "pool") if os.path.basename(n) == "pool-cx33" else ""


def peer_borrowed(owner, states=HELD_STATES):
    """Read-only view of OWNER's borrowed leases in the browser ledger (atomic files; borrows are created only under the
    test lock this caller holds, so a stale view can only over-count). Used for the owner cap / duplicate-queue guard."""
    pd, out = borrow_peer_dir(), []
    if not pd or not os.path.isdir(pd):
        return out
    try:
        names = [x.strip() for x in open(os.path.join(pd, "members")) if NAME_RE.match(x.strip())]
    except FileNotFoundError:
        return out
    for b in names:
        try:
            l = jload(os.path.join(pd, b + ".lease")) or {}
        except Exception:
            continue
        if l.get("borrowed_by_test") and l.get("owner") == owner and l.get("state") in states:
            out.append(b)
    return out


def jload(p):
    try:
        return json.load(open(p))
    except FileNotFoundError:
        return None


def jsave(p, obj):
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(p + ".tmp", p)


def rm(p):
    try:
        os.unlink(p)
    except FileNotFoundError:
        pass


def leasable(box):
    # A released burst is reserved for fenced destruction, never a free-pool grant.
    return not any(r.get('burst') and r.get('name') == box and read(box) is None for r in eph_records())


def members():
    p = os.path.join(D, "members")
    if not os.path.exists(p):
        return []
    return [l.strip() for l in open(p) if NAME_RE.match(l.strip())]


def _write_members(m):
    p = os.path.join(D, "members")
    with open(p + ".tmp", "w") as f:
        f.write("".join(b + "\n" for b in m))
    os.chmod(p + ".tmp", 0o600)
    os.replace(p + ".tmp", p)


def lp(box):
    if not NAME_RE.match(box):
        sys.exit(f"invalid pool box name {box!r}")
    return os.path.join(D, box + ".lease")


def read(box):
    return jload(lp(box))


CUSTODY_RE = re.compile(r"preserve_failed|sigkill_failed|thaw_failed|custody", re.I)
CUSTODY_BIND = ("alias", "gen", "reset_gen", "attempt_reset_gen", "state", "reason")


def write(box, obj):
    # Custody is sticky for the life of a lease record (CTO REVISE ts 1793620208.035889): a later reason overwrite
    # (e.g. rebuild-abort "rebuild refused: ...") must not launder a custody quarantine into a rebuildable one.
    if CUSTODY_RE.search(str(obj.get("reason", ""))):
        obj.setdefault("custody_hold", str(obj.get("reason", ""))[:200])
    # A custody audit record is bound to the exact lease state it was written against; any later change makes it stale.
    cr = obj.get("custody_resolution")
    if cr and any(cr.get("bind", {}).get(k) != obj.get(k) for k in CUSTODY_BIND):
        obj.setdefault("custody_resolution_stale", []).append(obj.pop("custody_resolution"))
    jsave(lp(box), obj)


def read_generation(path, default=0):
    try:
        with open(path) as f:
            return int(f.read().strip() or 0)
    except FileNotFoundError:
        return default


def write_generation(path, gen):
    with open(path + ".tmp", "w") as f:
        f.write(str(gen))
    os.replace(path + ".tmp", path)


def slot_generation_path(slot):
    return os.path.join(D, f"slot-{slot}.force-replace.gen")


def next_gen(box, floor=0):
    p = os.path.join(D, box + ".gen")
    g = read_generation(p, None)
    if g is None:
        g = int((read(box) or {}).get("gen", 0))
    g = max(floor, g) + 1
    write_generation(p, g)
    return g


def completed_rebuild_action(provider_id, action_id, issued, failed):
    """Authoritative same-server proof, bounded by the two ledger receipts."""
    import datetime
    import tomllib
    import urllib.request

    def stamp(value):
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()

    try:
        with open(os.path.expanduser("~/.config/hcloud/cli.toml"), "rb") as f:
            contexts = tomllib.load(f)["contexts"]
        token = next(c["token"] for c in contexts if c["name"] == "heydonna")
        req = urllib.request.Request(
            f"https://api.hetzner.cloud/v1/servers/{provider_id}/actions?per_page=30&sort=started:desc",
            headers={"User-Agent": "ops-client"},
        )
        req.add_unredirected_header("Authorization", "Bearer " + token)
        with urllib.request.urlopen(req, timeout=8) as res:
            actions = json.loads(res.read(131072))["actions"]
        rebuilds = [a for a in actions if a["command"] == "rebuild_server"]
        # The exact action must be the newest rebuild attempt, including failed/running attempts.
        action = max(rebuilds, key=lambda a: (stamp(a["started"]), a["id"]))
        return (action["id"] == action_id and action["status"] == "success"
                and {"id": provider_id, "type": "server"} in action["resources"]
                and issued <= stamp(action["started"]) <= stamp(action["finished"]) <= failed)
    except (OSError, ValueError, TypeError, KeyError, StopIteration):
        return False


def provider_actions(provider_id):
    """Newest Hetzner actions for one server (read-only API GET; hcloud 1.58 has no list-actions)."""
    import tomllib
    import urllib.request
    with open(os.path.expanduser("~/.config/hcloud/cli.toml"), "rb") as f:
        contexts = tomllib.load(f)["contexts"]
    token = next(c["token"] for c in contexts if c["name"] == "heydonna")
    req = urllib.request.Request(
        f"https://api.hetzner.cloud/v1/servers/{int(provider_id)}/actions?per_page=30&sort=started:desc",
        headers={"User-Agent": "ops-client"},
    )
    req.add_unredirected_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=8) as res:
        return json.loads(res.read(131072))["actions"]


def provider_quiet(box, provider_id):
    """Fail-closed disposable-pool + no-in-flight-provider-action check (CTO ts 1796352440.401339).

    Returns (True, detail) only when the exact named server is a running, unlocked pool box of the right
    type/role for this ledger and the API shows zero running Hetzner actions on it. Any read error is UNKNOWN.
    """
    kind = {"pool-cx33": ("cx33", "remote-test-tpool"), "pool": ("cx43", "remote-test-pool")}.get(os.path.basename(D))
    if not kind or not re.fullmatch(r"rtb-t?pool-[0-9]{2}-[0-9]{6}", box) or not str(provider_id).isdigit():
        return False, "ledger is not a disposable pool or box name/provider id malformed"
    try:
        desc = subprocess.run(["hcloud", "--context", "heydonna", "server", "describe", box, "-o", "json"],
                              capture_output=True, text=True, timeout=30, check=True)
        s = json.loads(desc.stdout)
        if (s["name"] != box or str(s["id"]) != str(provider_id) or s["status"] != "running"
                or s["locked"] is not False or s["server_type"]["name"] != kind[0]
                or s["labels"]["role"] != kind[1] or s["labels"]["pool_slot"] != box.split("-")[2]):
            return False, "provider identity, type, role or lock differs"
        running = [a for a in provider_actions(provider_id) if a.get("status") == "running"]
    except Exception as e:
        return False, "provider observation UNKNOWN: " + type(e).__name__
    if running:
        return False, "in-flight provider action: " + ",".join(str(a.get("id")) + ":" + str(a.get("command")) for a in running)
    return True, f"type={kind[0]} role={kind[1]} locked=False running_actions=0"


def pid_alive(pid):
    try:
        pid = int(pid)
        if pid <= 1:
            return False
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except PermissionError:
        return True


def proc_start(pid):
    """Start time of PID ('' when unknown): with the pid it identifies the requester PROCESS across PID reuse."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5)
        return " ".join(out.stdout.split()) if out.returncode == 0 else ""
    except Exception:
        return ""


def requester_state(t):
    """'live' (pid alive AND start time matches), 'gone' (pid dead, or pid now a DIFFERENT process: proven), or
    'unknown' (start time unreadable now, or never recorded). CTO REVISE 6 (ts 1793284529.939379): unknown is never
    treated as gone; it keeps custody until identity resolves."""
    if not pid_alive(t.get("pid")):
        return "gone"
    cur = proc_start(t.get("pid"))
    if not cur or not t.get("pstart"):
        return "unknown"
    return "live" if cur == t.get("pstart") else "gone"


def requester_live(t):
    return requester_state(t) == "live"


def requester_gone(t):
    return requester_state(t) == "gone"


def grant_matches(t, l):
    """Ticket t's grant is exactly lease l: alias + generation + request id, and l is still an unclaimed handoff."""
    return bool(l) and l.get("state") == "leased" and not l.get("claimed") \
        and l.get("alias") == t.get("granted_alias") and int(l.get("gen", -1)) == int(t.get("granted_gen", -2)) \
        and l.get("req") and l.get("req") == t.get("req") and l.get("owner") == t.get("owner")


IDLE_RELEASE_S = int(os.environ.get("RTB_IDLE_RELEASE_S", "900"))  # no pool command for this long -> idle candidate
STALE_TICKET_S = 180  # a waiting (ungranted, not preempting) ticket not refreshed by its waiter for this long is abandoned


def by_alias(alias):
    for b in members():
        l = read(b)
        if l and l.get("alias") == alias:
            return b, l
    return None, None


def queue_key(t, now=None):
    """Aging affects ordering only; every grant/preemption/burst keeps the base tier."""
    now = int(time.time()) if now is None else now
    base = int(t.get('prio', 0))
    effective = 3 if base == 3 else min(2, base + max(0, now - int(t['at'])) // 2700)
    return (-effective, int(t['at']), t.get('req', t.get('ticket', '')))


def last_active(l):
    return max(int(l.get('last_cmd', l.get('leased_at', 0))), int(l.get('last_keepalive', 0)))


def peer_records():
    """All capacity in the other canonical pool, read while the global owner lock is held."""
    parent = os.path.dirname(os.path.abspath(D))
    for name in ('pool', 'pool-cx33'):
        pd = os.path.join(parent, name)
        if os.path.realpath(pd) == os.path.realpath(D) or not os.path.isdir(pd):
            continue
        # Corrupt/unreadable records fail closed rather than silently freeing capacity.
        for n in os.listdir(pd):
            if n.endswith('.lease'):
                yield 'pool:' + n[:-6], jload(os.path.join(pd, n))
        ep = os.path.join(pd, 'eph')
        if os.path.isdir(ep):
            for n in os.listdir(ep):
                if n.endswith('.json'):
                    r = jload(os.path.join(ep, n))
                    yield ('pool:' if r.get('burst') else 'eph:') + r['name'] if r.get('name') else 'res:' + n[:-5], r
        qp = os.path.join(pd, 'queue')
        if os.path.isdir(qp):
            for n in os.listdir(qp):
                if n.endswith('.json'):
                    t = jload(os.path.join(qp, n))
                    if t.get('pending_box'):
                        yield 'pend:' + t['pending_box'], t


_LANE_LIVE = []   # [fn or None], loaded once per process
_OWNER_DEAD = {}  # owner -> bool, one liveness probe per owner per process


def owner_lane_dead(owner):
    """True ONLY for a proxy lane (owner `proxy-*`) that MoP's proxy_wt_reclaim.lane_live proves dead (no lane process, no
    tmux window): the same check `rtb-pool-watch.py owner-dead` uses. Fails OPEN: a non-lane owner (abl-grade, pm-agent,
    qa-spec-*), an unloadable module or any probe error is "live". own_pane='' so the caller's own window counts as live."""
    owner = str(owner or "")
    if not owner.startswith("proxy-"):
        return False
    if owner in _OWNER_DEAD:
        return _OWNER_DEAD[owner]
    if not _LANE_LIVE:
        fn = None
        try:
            import importlib.util
            path = os.environ.get("RTB_LANE_LIVE_MODULE") or os.path.join(
                os.path.expanduser("~"), ".local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2/proxy_wt_reclaim.py")
            spec = importlib.util.spec_from_file_location("proxy_wt_reclaim_for_lease", path)
            mod = importlib.util.module_from_spec(spec)
            sys.path.insert(0, os.path.dirname(path))
            try:
                spec.loader.exec_module(mod)
            finally:
                sys.path.remove(os.path.dirname(path))
            fn = mod.lane_live
        except Exception:
            fn = None
        _LANE_LIVE.append(fn)
    dead = False
    if _LANE_LIVE[0] is not None:
        try:
            try:
                why = _LANE_LIVE[0](owner, own_pane="")
            except TypeError:
                why = _LANE_LIVE[0](owner)
            dead = not why
        except Exception:
            dead = False
    _OWNER_DEAD[owner] = dead
    return dead


def log_dead_owner_ticket(ticket, t):
    print(f"RTB_DEAD_OWNER_TICKET_CANCELLED ticket={ticket} owner={t.get('owner')} prio={t.get('prio', 0)} "
          f"queued_s={max(0, int(time.time()) - int(t.get('at', 0)))} (owner lane has no process or tmux window; the run had not started)",
          file=sys.stderr)
    event("dead_owner_ticket_cancelled", ticket=ticket, owner=t.get("owner"), prio=t.get("prio", 0))


def tickets(keep=None):
    """Live queue. Also drops (a) abandoned waiting tickets and (b) a waiting ticket whose owner proxy lane is dead: its run
    has not started, so cancelling is safe and the successor lane resubmits. `keep` is the caller's own ticket, never dropped
    for (b) here (acquire2 handles its own dead-owner ticket explicitly)."""
    q = os.path.join(D, "queue")
    out = []
    for n in sorted(os.listdir(q)):
        if not n.endswith(".json"):
            continue
        t = jload(os.path.join(q, n))
        if not t:
            continue
        t["ticket"] = n[:-5]
        waiting = not t.get("granted") and not t.get("pending_box") and not t.get('burst')
        if not t.get("granted") and not t.get("pending_box") and (
                not pid_alive(t.get("pid")) or time.time() - t.get("seen", t.get("at", 0)) > STALE_TICKET_S) and not t.get('burst'):
            rm(os.path.join(q, n))
            continue
        if waiting and t["ticket"] != keep and owner_lane_dead(t.get("owner")):
            rm(os.path.join(q, n))
            log_dead_owner_ticket(t["ticket"], t)
            continue
        out.append(t)
    return out


def tpath(ticket):
    if not re.match(r"^[0-9a-f]{12}$", ticket or ""):
        sys.exit("invalid ticket")
    return os.path.join(D, "queue", ticket + ".json")


def eph_records():
    e = os.path.join(D, "eph")
    out = []
    for n in os.listdir(e):
        if n.endswith(".json"):
            r = jload(os.path.join(e, n))
            if r:
                r["resid"] = n[:-5]
                out.append(r)
    return out


def epath(resid):
    if not re.match(r"^[0-9a-f]{12}$", resid or ""):
        sys.exit("invalid reservation id")
    return os.path.join(D, "eph", resid + ".json")


def notice(alias, obj):
    jsave(os.path.join(D, "notices", alias + ".json"), obj)


def grant(box, owner, prio, ttl, pid, now, req="", claimed=True, extra=None):
    """claimed=True: direct grant, the LEASE line goes straight to the caller. claimed=False: a handoff to ticket req,
    claimable only by that exact request (alias + gen + req, requester identity). extra: additional lease fields
    (borrow: borrowed_by_test, borrow_ticket, borrow_from)."""
    lid = secrets.token_hex(8)
    alias = "rtbl-%s-%s" % (lid, time.strftime("%H%M%S"))
    gen = next_gen(box)
    l = {"box": box, "owner": owner, "prio": prio, "id": lid, "alias": alias, "gen": gen, "state": "leased",
         "leased_at": now, "expires_at": now + min(ttl, MAX_TTL_S), "pid": pid, "req": req or secrets.token_hex(8),
         "last_cmd": now, 'prio_source': os.environ.get('RTB_PRIO_SOURCE', 'none'), "ttl": min(int(ttl), MAX_TTL_S)}
    if extra:
        l.update(extra)
    if claimed:
        l["claimed"] = now
    write(box, l)
    event("grant", box=box, owner=owner, prio=prio, alias=alias, req=l["req"],
          wait_s=max(0, now - int(l.get('queue_at', now))), prio_source=l['prio_source'])
    history("acquire" if claimed else "grant", box, owner, prio)
    return lid, alias, gen


def event(kind, **kw):
    """Append one sizing event (grant/queue/release/idle) to pool/events.tsv. Never fails the ledger command."""
    try:
        kw.update(t=int(time.time()), ev=kind)
        with open(os.path.join(D, "events.jsonl"), "a") as f:
            f.write(json.dumps(kw, sort_keys=True) + "\n")
    except Exception:
        pass


def history(ev, box="-", owner="-", prio=None):
    """Append one lease-transition line to pool/history.jsonl for utilisation (PM 2026-10-30). Append-only, no fsync,
    never raises: a history failure must never fail or alter the lease operation.
    ev: acquire (caller holds the lease) | grant (handoff to a queued ticket) | queue | release (box back to free or an
    unclaimed grant returned) | expire | broken. queue_depth = waiting tickets on disk at write time."""
    try:
        try:
            depth = sum(1 for n in os.listdir(os.path.join(D, "queue")) if n.endswith(".json"))
        except Exception:
            depth = None
        rec = {"ts": int(time.time()), "box": box, "event": ev, "owner": owner,
               "prio": prio if prio is None else int(prio), "queue_depth": depth}
        with open(os.path.join(D, "history.jsonl"), "a") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
    except Exception:
        pass


def lease_line(box, l):
    return f"LEASE {box} {l['id']} {l['alias']} {l.get('gen', 0)}"


def no_borrow(reason):
    print(f"NO_BORROW {reason}")
    return 7


def borrow(pos, now):
    """`borrow` command body. The caller (main) already holds the TEST ledger lock (D = test ledger dir)."""
    global D
    if len(pos) < 7:
        return no_borrow("usage")
    owner, ttl, prio, inv_arg, pid = pos[0], min(int(pos[1]), MAX_TTL_S), int(pos[2]), pos[3], int(pos[4])
    ticket = pos[5] if pos[5] != "-" else ""
    tdir, bdir = D, pos[6]
    if os.path.basename(os.path.normpath(tdir)) != "pool-cx33" or os.path.basename(os.path.normpath(bdir)) != "pool" \
            or not os.path.isdir(bdir) or os.path.realpath(bdir) == os.path.realpath(tdir):
        return no_borrow("bad_dirs (RTB_POOL_DIR must be the pool-cx33 test ledger, arg the browser pool ledger)")
    if inv_arg == "-" or not os.path.isfile(inv_arg):
        return no_borrow("inventory_unknown")
    inv_names = {x.strip() for x in open(inv_arg) if x.strip()}
    # ---- test ledger, under the test lock (lock 1 of the fixed order) ----
    tm = members()
    if not tm:
        return no_borrow("test_pool_empty")
    tfree = [b for b in tm if leasable(b) and read(b) is None]
    if tfree:
        return no_borrow(f"test_free={len(tfree)}")
    qs = tickets()
    if ticket:
        if not re.match(r"^[0-9a-f]{12}$", ticket):
            return no_borrow("bad_ticket")
        t = jload(tpath(ticket))
        if not t or t.get("owner") != owner or int(t.get("pid", -1)) != pid:
            return no_borrow("ticket_not_owned")
        if t.get("granted") or t.get("pending_box") or t.get('burst'):
            return no_borrow("ticket_has_grant_preemption_or_burst")
        ahead = [x for x in qs if not x.get("granted") and not x.get("pending_box") and x["ticket"] != ticket
                 and queue_key(x, now) < queue_key(t, now)]
    else:
        ahead = [x for x in qs if not x.get("granted")]
    if ahead:
        return no_borrow(f"not_queue_head ahead={len(ahead)}")
    held_ids = set()
    for b in tm:
        l = read(b) or {}
        if l.get("owner") == owner and l.get("state") in HELD_STATES:
            held_ids.add("pool:" + b)
    for n in inv_names:
        held_ids.add("eph:" + n)
    for r in eph_records():
        if r.get("owner") == owner:
            held_ids.add((("pool:" if r.get('burst') else "eph:") + r["name"]) if r.get("name") else ("res:" + r["resid"]))
    for x in qs:
        if x.get("owner") == owner and x.get("pending_box") and x.get("ticket") != ticket:
            held_ids.add("pend:" + x["pending_box"])
    # ---- browser ledger, under the browser lock (lock 2 of the fixed order; bounded wait, never blocks the test lock) ----
    try:
        fd2 = lock_dir(bdir, BORROW_LOCK_WAIT_S)
    except (BlockingIOError, OSError) as e:
        return no_borrow(f"browser_lock_unavailable ({type(e).__name__})")
    try:
        D = bdir
        bm = members()
        for b in bm:
            l = read(b) or {}
            if l.get("owner") == owner and l.get("state") in HELD_STATES:
                held_ids.add("pool:" + b)
        for r in eph_records():
            if r.get("owner") == owner:
                held_ids.add((("pool:" if r.get('burst') else "eph:") + r["name"]) if r.get("name") else ("res:" + r["resid"]))
        if len(held_ids) >= OWNER_CAP:
            return no_borrow(f"owner_cap held={len(held_ids)}")
        bq = [x for x in tickets() if not x.get("granted")]
        if bq:
            return no_borrow(f"browser_queue={len(bq)}")
        bfree = [b for b in bm if leasable(b) and read(b) is None]
        if len(bfree) < BORROW_KEEP_FREE + 1:
            return no_borrow(f"browser_free={len(bfree)} need>={BORROW_KEEP_FREE + 1}")
        box = bfree[0]
        lid, alias, gen = grant(box, owner, prio, ttl, pid, now,
                                extra={"borrowed_by_test": True, "borrow_ticket": ticket or "-", "borrow_from": "pool-cx33", 'queue_at': t['at'] if ticket else now})
        event("borrow", box=box, owner=owner, prio=prio, alias=alias, free_before=len(bfree))
        try:
            D = tdir
            if ticket:
                rm(tpath(ticket))
            event("borrow", box=box, owner=owner, prio=prio, alias=alias)
            history("borrow", box, owner, prio)
        except BaseException:
            D = bdir
            rm(lp(box))  # roll back: never leave a borrowed lease the caller was not told about
            history("release", box, owner, prio)
            raise
        print(f"BORROWED {box} {lid} {alias} {gen}")
        return 0
    finally:
        D = tdir
        os.close(fd2)


def preempt_fenced():
    """True when this process belongs to a proxy lane that P0 preemption has fenced (proxy-fence.py: lane name + run id). Fails OPEN on any error."""
    try:
        import importlib.util
        path = os.path.join(os.path.expanduser("~"), ".claude/scripts/proxy-fence.py")
        if not os.path.isfile(path):
            return False
        spec = importlib.util.spec_from_file_location("proxy_fence_for_lease", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fence = mod.fenced()
        if fence is None:
            return False
        print(mod._message(fence, "effect=lease"), file=sys.stderr)
        return True
    except Exception:
        return False


def main(argv):
    if not argv:
        sys.exit(__doc__)
    cmd, a = argv[0], argv[1:]
    fd = lock()
    try:
        now = int(time.time())
        flags = {x for x in a if x.startswith("--")}
        pos = [x for x in a if not x.startswith("--")]

        # P0 preemption fence (CTO C0ALZJHGE49 thread 1795441441.525659, ts 1795441848.817099): a proxy lane that proxy-preempt.py has fenced may not START a
        # lease. Checked here, under the ledger lock the stop path's custody snapshot (list/queue/pending) also takes, so a fresh acquire2 is either visible
        # to that re-check or refused. A request already holding a ticket keeps polling (its ticket is custody the stop path already sees); borrow only
        # ever extends a ticketed request and degrades to NO_BORROW.
        if cmd == "acquire2" and (len(pos) < 6 or pos[5] == "-") and preempt_fenced():
            print("PREEMPT_FENCED: this lane is being stopped for a P0; no new lease may start")
            return 75
        if cmd == "borrow" and preempt_fenced():
            return no_borrow("preempt_fence")

        # Pre-fence callers (an old remote-test-box.sh process still running across the deploy). They may finish
        # their in-flight commands on LEGACY (gen 0) leases only; they can never start, reset or free anything.
        if cmd == "acquire":
            print("LEDGER_UPGRADED rerun remote-test-box.sh")
            return 8
        if cmd in ("expired", "unreserve"):
            return 0
        if cmd == "check":
            l = read(pos[0]) if pos and pos[0] in members() else None
            return 0 if l and l.get("state") == "leased" and not l.get("gen") else 1
        if cmd == "resolve" and len(a) == 1:
            b, l = by_alias(pos[0])
            if l and l.get("state") == "leased" and not l.get("gen"):
                print(b)
                return 0
            return 1
        if cmd == "resolve2":
            cmd = "resolve"

        if cmd == "borrow":
            # Fail closed: ANY error (bad args, unreadable ledger, lock failure) is NO_BORROW -> the caller keeps queueing.
            try:
                return borrow(pos, now)
            except Exception as e:
                return no_borrow(f"error {type(e).__name__}")

        if cmd == "acquire2":
            owner, ttl, prio, inv_arg, pid = pos[0], min(int(pos[1]), MAX_TTL_S), int(pos[2]), pos[3], int(pos[4])
            if owner == 'pm-agent':
                print('OWNER_LEGACY pm-agent: caller identity unavailable; legacy acquisition supported', file=sys.stderr)
            # inv_arg: path to a FRESH provider inventory of this owner's ephemeral server names (one per line), or "-"
            # when the inventory is unknown. Legacy integer form is refused (fail closed).
            inv_names = None
            if inv_arg != "-" and os.path.isfile(inv_arg):
                inv_names = {l.strip() for l in open(inv_arg) if l.strip()}
            ticket = pos[5] if len(pos) > 5 and pos[5] != "-" else ""
            allow_eph = "--allow-ephemeral" in flags
            if ticket:
                t = jload(tpath(ticket))
                if t and (t.get("owner") != owner or int(t.get("pid", -1)) != pid):
                    t, ticket = None, ""  # not this requester's ticket: never adopt, claim or consume it
                if t and not t.get("granted"):
                    t["seen"] = now  # waiter heartbeat (refreshed every poll)
                    if not t.get("pstart"):
                        t["pstart"] = proc_start(pid)  # identity unreadable at creation: record it once readable
                    jsave(tpath(ticket), t)
                if t and t.get("granted"):
                    b = t["granted"]
                    l = read(b) if b in members() else None
                    if not leasable(b):
                        if grant_matches(t, l):
                            rm(lp(b))
                            history("release", b, l.get("owner", "-"), l.get("prio"))
                        for key in ("granted", "granted_alias", "granted_gen"):
                            t.pop(key, None)
                        t["seen"] = now
                        jsave(tpath(ticket), t)
                        print(f"DISABLED_POOL_GRANT_REQUEUED ticket={ticket} box={b}", file=sys.stderr)
                        print(f"QUEUED {ticket} 0 0 0 0")
                        return 7
                    # CTO REVISE 5 (ts 1793281393.872239): claim only the EXACT grant (alias + gen + request id) by the
                    # EXACT requester process (pid + start time).
                    # CTO REVISE 6 (ts 1793284529.939379): the ticket is consumed ONLY after a successful claim or a safe
                    # exact-grant disposition; an UNKNOWN identity keeps ticket + grant in custody for the next poll.
                    if not grant_matches(t, l):
                        # The grant is no longer this exact unclaimed lease (claimed, released or superseded): there is
                        # nothing of this ticket's to return; consuming the ticket cannot orphan capacity.
                        rm(tpath(ticket))
                        print(f"STALE_GRANT_REJECTED ticket={ticket}", file=sys.stderr)
                        ticket = ""
                    else:
                        st = requester_state(t)
                        if st == "live":
                            l["claimed"] = now
                            write(b, l)
                            rm(tpath(ticket))
                            history("acquire", b, l.get("owner", "-"), l.get("prio"))
                            print(lease_line(b, l))
                            return 0
                        if st == "unknown":
                            t["seen"] = now
                            jsave(tpath(ticket), t)
                            print(f"GRANT_IDENTITY_UNKNOWN ticket={ticket} box={b}: custody kept; retry", file=sys.stderr)
                            print(f"QUEUED {ticket} 0 0 0 0")
                            return 7  # caller polls again with the same ticket
                        # Proven gone/reused requester: return ONLY its exact unclaimed grant to the pool (under the
                        # ledger lock held for this whole command), then consume the ticket.
                        rm(lp(b))
                        rm(tpath(ticket))
                        history("release", b, l.get("owner", "-"), l.get("prio"))
                        print(f"STALE_GRANT_RETURNED ticket={ticket} box={b} alias={l['alias']}", file=sys.stderr)
                        ticket = ""
                elif t and t.get("pending_box"):
                    vb = t["pending_box"]
                    vl = read(vb) or {}
                    if not leasable(vb) and vl.get("state") == "preempting" and vl.get("preempt_ticket") == ticket:
                        vl["state"] = vl.pop("prev_state", "leased")
                        for key in ("preempt_ticket", "preempt_deadline", "preempted_by", "preempt_at"):
                            vl.pop(key, None)
                        write(vb, vl)
                        rm(os.path.join(D, "notices", vl["alias"] + ".json"))
                        t.pop("pending_box", None)
                        jsave(tpath(ticket), t)
                        print(f"DISABLED_POOL_PREEMPT_REQUEUED ticket={ticket} box={vb}", file=sys.stderr)
                        print(f"QUEUED {ticket} 0 0 0 0")
                        return 7
                    if vl.get("state") == "preempting" and vl.get("preempt_ticket") == ticket:
                        print(f"PREEMPT {vb} {vl['alias']} {vl['preempt_deadline']} {ticket}")
                        return 6
                    t.pop("pending_box", None)
                    jsave(tpath(ticket), t)
                elif not t:
                    ticket = ""
            if inv_names is None:
                print("INVENTORY_UNKNOWN")
                return 5
            # An uncertain burst is reconcile-only, including a later invocation with no ticket.
            # Do not turn a lost create ACK into a newly named retry.
            for r in eph_records():
                if r.get('burst') and r.get('owner') == owner and r.get('state') in ('reserved', 'booting', 'unknown'):
                    print(f"BURST_PENDING {r['resid']} {r.get('name', '-')} reconcile-only")
                    return 11
            if ticket:
                current = jload(tpath(ticket))
                if current and current.get('burst'):
                    print(f"BURST_PENDING {current['burst']} reconcile-only")
                    return 11
            # CTO REVISE 2 (ts 1793267173.263609): deduplicated union by actual identity, never max() of counts.
            #   pool:<box>        this owner's leased/preempting/expired pool boxes
            #   eph:<server>      every provider server of this owner, plus every local create record that has a name
            #   res:<resid>       local create records with NO name yet (create in flight) -> occupied, counted separately
            #   pend:<box>        a preemption this owner is waiting on (box about to be handed over)
            held_ids = set()
            for b in members():
                l = read(b) or {}
                # Every box this owner still holds until its release is VERIFIED: leased, preempting, expired,
                # releasing (reset running) and broken (quarantined). CTO REVISE 3 (ts 1793270592.049509).
                if l.get("owner") == owner and l.get("state") in HELD_STATES:
                    held_ids.add("pool:" + b)
            for identity, r in peer_records():
                if r.get('owner') == owner:
                    held_ids.add(identity)
            for n in inv_names:
                held_ids.add("eph:" + n)
            for r in eph_records():
                if r.get("owner") != owner:
                    continue
                held_ids.add((("pool:" if r.get('burst') else "eph:") + r["name"]) if r.get("name") else ("res:" + r["resid"]))
            for t in tickets(keep=ticket):
                if t.get("owner") == owner and t.get("pending_box") and t.get("ticket") != ticket:
                    held_ids.add("pend:" + t["pending_box"])
            held = len(held_ids)
            if held >= OWNER_CAP:
                if ticket:
                    rm(tpath(ticket))
                print(f"OWNER_CAP {held}")
                return 4
            had_ticket = bool(ticket)
            if not ticket:
                ticket = secrets.token_hex(6)
                event("queue", owner=owner, prio=prio)
                jsave(tpath(ticket), {"owner": owner, "prio": prio, "at": now, "seen": now, "pid": pid,
                                      "pstart": proc_start(pid), "req": secrets.token_hex(8), "ttl": ttl})
                history("queue", "-", owner, prio)
            else:
                t = jload(tpath(ticket))
                t.update(seen=now)
                jsave(tpath(ticket), t)
            if "--no-pool" in flags:
                rm(tpath(ticket))
                if not allow_eph:
                    print("NO_POOL_REQUIRES_ALLOW_EPHEMERAL")
                    return 9
                rid = secrets.token_hex(6)
                fdr = os.open(epath(rid), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fdr, "w") as f:
                    json.dump({"owner": owner, "pid": pid, "at": now, "name": "", "state": "creating"}, f)
                print(f"FALLBACK {rid}")
                return 3
            # Abandoned waiting tickets (e.g. an earlier `up` attempt of a wrapper loop sharing $$, 2026-10-29 slot2
            # deadlock) are dropped by tickets() once their waiter stops refreshing "seen" (STALE_TICKET_S). That is
            # per-request, so it survives PID reuse and never touches an overlapping live waiter of the same pid.
            qs = tickets(keep=ticket)
            # Duplicate-queue guard (PM 2026-10-29, pr11939-rework held pool-03 AND queued for another box): an owner that
            # already holds a live lease may still take a FREE box with no
            # waiters ahead (the 2-box owner cap is unchanged), but never adds a second entry to a contended queue.
            free_now = [b for b in members() if leasable(b) and read(b) is None]
            if not (free_now and not [t for t in qs if not t.get("granted") and t["ticket"] != ticket
                                      and (t["prio"] > prio or t["prio"] == prio)]):
                held_live = [b for b in members() if (read(b) or {}).get("owner") == owner
                             and (read(b) or {}).get("state") in ("leased", "preempting")] \
                    + peer_borrowed(owner, ("leased", "preempting"))
                # Only a HELD live lease blocks a new entry. Overlapping waiters without a lease are left to the per-ticket
                # heartbeat expiry (CTO REVISE 5: owner/pid alone must not drop a live overlapping waiter).
                if held_live:
                    rm(tpath(ticket))
                    print(f"DUPLICATE_QUEUE {owner} holds {held_live[0]}")
                    return 10
            current = jload(tpath(ticket))
            # Refresh never changes at/req/base prio: the original FIFO identity survives.
            prio = int(current['prio'])
            ahead = [t for t in qs if not t.get("granted") and not t.get("pending_box") and not t.get('burst') and t["ticket"] != ticket
                     and queue_key(t, now) < queue_key(current, now)]
            free = [b for b in members() if leasable(b) and read(b) is None]
            if owner_lane_dead(owner) and (had_ticket or not (free and not ahead)):
                # The ticket was QUEUED (or would queue/preempt/fall back) and its owner lane is dead: the run has not started, so
                # cancel it and refuse (the orphaned waiter stops on rc 13); the successor lane resubmits. Never granted.
                rm(tpath(ticket))
                log_dead_owner_ticket(ticket, current)
                print(f"OWNER_DEAD_TICKET_CANCELLED {owner}")
                return 13
            if free and not ahead:
                lid, alias, gen = grant(free[0], owner, prio, ttl, pid, now, req=current['req'], extra={'queue_at': current['at']})
                rm(tpath(ticket))
                print(f"LEASE {free[0]} {lid} {alias} {gen}")
                return 0
            if allow_eph:
                rm(tpath(ticket))
                rid = secrets.token_hex(6)
                fdr = os.open(epath(rid), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fdr, "w") as f:
                    json.dump({"owner": owner, "pid": pid, "at": now, "name": "", "state": "creating"}, f)
                print(f"FALLBACK {rid}")
                return 3
            if not ahead:
                # Victims must be strictly lower tier, even if expired. Lowest tier first, newest within a tier.
                protect_cx33 = prio < PRIO['p0'] and os.path.basename(os.path.normpath(D)) == 'pool-cx33'
                cands = []
                for b in members():
                    if not leasable(b) or b.startswith("rtb-pool-"):
                        continue  # Never interrupt an active browser QA job.
                    l = read(b)
                    if not l or l.get("state") not in ("leased", "expired"):
                        continue
                    if not l.get("gen"):
                        continue  # pre-fence (legacy) leases cannot be fenced, so they are never preempted; they drain
                    tier = int(l.get("prio", 0))
                    if tier >= prio:
                        continue
                    leased_at = int(l.get('leased_at', 0))
                    if protect_cx33:
                        # A fenced keepalive proves a job was running; last_cmd is only a lease lookup.
                        keepalive = l.get('last_keepalive')
                        if now - leased_at < CX33_MIN_PREEMPT_AGE_S or (
                            keepalive and now - int(keepalive) < CX33_KEEPALIVE_FRESH_S
                        ):
                            continue
                    cands.append((tier, -leased_at, b, l))
                if cands:
                    cands.sort()
                    _, _, vb, vl = cands[0]
                    deadline = now + GRACE_S
                    vl.update(state="preempting", prev_state=vl["state"], preempt_ticket=ticket,
                              preempt_deadline=deadline, preempted_by={"owner": owner, "prio": prio, "ticket": ticket},
                              preempt_at=now)
                    write(vb, vl)
                    t = jload(tpath(ticket))
                    t["pending_box"] = vb
                    jsave(tpath(ticket), t)
                    notice(vl["alias"], {"event": "preempted", "lease_id": vl["id"], "alias": vl["alias"], "box": vb,
                                         "owner": vl["owner"], "prio": vl.get("prio", 0),
                                         "preempted_by": vl["preempted_by"], "at": now, "grace_deadline": deadline,
                                         "requeue_hint": "finish/push WIP now; then rerun `remote-test-box.sh up` "
                                                         "(it queues until a box frees); do not report a failure"})
                    print(f"PREEMPT {vb} {vl['alias']} {deadline} {ticket}")
                    return 6
            # Only BASE P0 may reserve paid burst capacity. Aging never reaches this path.
            # This is after free/grant/preemption decisions, so a ticket cannot have both.
            bursts = [r for r in eph_records() if r.get('burst')]
            if os.environ.get('RTB_QUEUE_V2') == '1' and prio == 3 and not ahead and not free and now - int(current['at']) > 300 and len(bursts) < 2:
                used = {str(r.get('slot')) for r in bursts}
                slots = [s for s in ('90', '91') if s not in used
                         and not any(b.split('-')[-2] == s for b in members())
                         and not jload(os.path.join(D, 'pending', s + '.json'))]
                if slots:
                    rid = secrets.token_hex(6)
                    slot = slots[0]
                    prefix = 'rtb-tpool' if os.path.basename(D) == 'pool-cx33' else 'rtb-pool'
                    name = f"{prefix}-{slot}-{time.strftime('%H%M%S')}"
                    jsave(epath(rid), {'burst': True, 'owner': owner, 'pid': pid, 'at': now,
                                      'name': name, 'slot': slot, 'state': 'reserved', 'ticket': ticket,
                                      'req': current['req'], 'prio': prio})
                    current['burst'] = rid
                    jsave(tpath(ticket), current)
                    event('burst_reserve', owner=owner, prio=prio, ticket=ticket, resid=rid, box=name)
                    print(f'BURST {rid} {slot} {name} {ticket}')
                    return 12
            position = 1 + len(ahead)
            live = [read(b) for b in members()]
            live = [l for l in live if l and l.get("state") in ("leased", "preempting", "releasing")]
            nxt = min([int(l.get("expires_at", now)) - now for l in live if l.get("state") in ("leased", "preempting")] or [0])
            # QUEUED <ticket> <position> <waiters_ahead> <live_leases> <soonest_ttl_s>  (fields 1-2 unchanged)
            print(f"QUEUED {ticket} {position} {len(ahead)} {len(live)} {max(nxt, 0)}")
            return 7

        if cmd == "reconcile-orphan-ticket":
            # Legacy records lack bound controller and provider-project identities.
            # Never clear a ticket until a reviewed, authoritative reconciliation exists.
            print('KEPT reconciliation_disabled_pending_identity_and_inventory_review')
            return 1
            # Reconcile only: no VM mutation, grant release, or inferred absence.
            if len(pos) != 1 or flags - {'--apply'}:
                return 2
            ticket = pos[0]
            if not re.fullmatch(r'[0-9a-f]{12}', ticket):
                return 2
            apply = '--apply' in flags
            t = jload(tpath(ticket))
            if not t or t.get('granted') or t.get('pending_box') or not t.get('burst'):
                print('KEPT ticket_missing_or_has_handoff')
                return 1
            r = jload(epath(t['burst']))
            if not r or not r.get('burst') or r.get('ticket') != ticket or r.get('req') != t.get('req') or r.get('owner') != t.get('owner'):
                print('KEPT reservation_identity_unknown')
                return 1
            try:
                controller = int(t['owner'].rsplit('-', 1)[1])
                waiter = int(t['pid'])
                assert controller > 1 and waiter > 1
            except (KeyError, ValueError, TypeError, AssertionError):
                print('KEPT process_identity_unknown')
                return 1
            def absent(pid):
                # Even a reused live PID refuses this narrowly scoped cleanup.
                if pid_alive(pid):
                    return False
                try:
                    p = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, timeout=5)
                    return p.returncode == 1 and not p.stdout.strip()
                except Exception:
                    return False
            if not all(absent(p) for p in (waiter, controller)):
                print('KEPT waiter_or_controller_live_or_unknown')
                return 1
            name = r.get('name', '')
            if not NAME_RE.fullmatch(name):
                print('KEPT provider_identity_unknown')
                return 1
            try:
                # A successful complete inventory alone proves absence; 429,
                # timeouts, malformed/partial responses all keep custody.
                p = subprocess.run(['hcloud', 'server', 'list', '-o', 'json'], capture_output=True, text=True, timeout=30)
                servers = json.loads(p.stdout) if p.returncode == 0 else None
                complete = isinstance(servers, list) and all(isinstance(s, dict) and isinstance(s.get('id'), int) and isinstance(s.get('name'), str) for s in servers)
                if not complete or any(s['name'] == name for s in servers):
                    print('KEPT provider_present_or_unknown')
                    return 1
            except Exception:
                print('KEPT provider_unknown')
                return 1
            # The existing owner + ledger locks cover validation and removal.
            if not all(absent(p) for p in (waiter, controller)):
                print('KEPT process_changed')
                return 1
            if apply:
                rm(tpath(ticket))
            print(('CLEARED' if apply else 'WOULD_CLEAR') + ' ' + ticket + ' reservation_retained=' + t['burst'])
            return 0

        if cmd == "cancel":
            t = jload(tpath(pos[0]))
            if t and t.get('burst'):
                print('BURST_CUSTODY_KEPT reconcile-only')
                return 1
            if t and t.get("granted"):
                # 2026-10-29 unactivated-handoff fix: the requester exited before collecting its LEASE, so pool_prepare
                # never ran and the box is still fenced F<reset_gen> (verified free). Return it to the pool instead of
                # leaving an orphan lease whose later release CAS-mismatches and quarantines the box.
                gb = t["granted"]
                gl = read(gb) if gb in members() else None
                if grant_matches(t, gl):  # exact grant only (alias + gen + req); a newer lease is never touched
                    rm(lp(gb))
                    history("release", gb, gl.get("owner", "-"), gl.get("prio"))
            if t and t.get("pending_box"):
                vb = t["pending_box"]
                vl = read(vb)
                if vl and vl.get("state") == "preempting" and vl.get("preempt_ticket") == pos[0]:
                    vl["state"] = vl.pop("prev_state", "leased")
                    for k in ("preempt_ticket", "preempt_deadline", "preempted_by", "preempt_at"):
                        vl.pop(k, None)
                    write(vb, vl)
                    rm(os.path.join(D, "notices", vl["alias"] + ".json"))
            rm(tpath(pos[0]))
            return 0

        if cmd == 'burst-for-box':
            for r in eph_records():
                if r.get('burst') and r.get('name') == pos[0]:
                    print(r['resid'])
                    return 0
            return 1

        if cmd in ('burst-info', 'burst-dispatch', 'burst-ready', 'burst-deleting', 'burst-gone'):
            rid = pos[0]
            r = jload(epath(rid))
            if not r or not r.get('burst'):
                return 1
            if cmd == 'burst-info':
                print(json.dumps(r, sort_keys=True))
                return 0
            if cmd == 'burst-dispatch':
                t = jload(tpath(r['ticket']))
                if r['state'] != 'reserved' or not t or t.get('burst') != rid or not requester_live(t):
                    return 1
                r['state'] = 'booting'
                jsave(epath(rid), r)
                return 0
            if len(pos) < 2 or r['name'] != pos[1]:
                return 1
            box = r['name']
            if cmd == 'burst-ready':
                t = jload(tpath(r['ticket']))
                if r['state'] != 'booting' or not t or t.get('burst') != rid or t.get('granted') or t.get('pending_box'):
                    return 1
                # A verified fresh reset is the only admission path; no transient FREE member.
                if box in members() or read(box):
                    return 1
                _write_members(members() + [box])
                lid, alias, gen = grant(box, r['owner'], int(t['prio']), t.get('ttl', 3600), t['pid'], now,
                                        req=t['req'], claimed=False, extra={'burst': rid, 'queue_at': t['at']})
                t.update(granted=box, granted_alias=alias, granted_gen=gen)
                jsave(tpath(r['ticket']), t)
                r.update(state='created', alias=alias, gen=gen)
                jsave(epath(rid), r)
                print(lease_line(box, read(box)))
                return 0
            if cmd == 'burst-deleting':
                if r['state'] != 'created' or read(box) is not None:
                    return 1
                r['state'] = 'deleting'
                jsave(epath(rid), r)
                return 0
            # Called only after canonical fenced retirement AND authoritative absence verification.
            if r['state'] != 'deleting' or box in members() or read(box) is not None:
                return 1
            rm(epath(rid))
            event('burst_deleted', box=box, owner=r['owner'], resid=rid)
            return 0

        if cmd == 'identity':
            b, l = by_alias(pos[0])
            if not l:
                return 1
            print(f"{b} {l['gen']} {l['owner']}")
            return 0

        if cmd == 'keepalive':
            alias, gen, owner = pos[:3]
            b, l = by_alias(alias)
            if not l or str(l.get('gen')) != gen or l.get('owner') != owner or l.get('state') != 'leased' or now >= l.get('expires_at', 0):
                print('KEEPALIVE_REFUSED fence/owner/state/ttl')
                return 1
            try:
                proof = json.loads(pos[3])
                assert re.fullmatch(r'[0-9a-f]{24}', proof['job'])
                assert re.fullmatch(r'[0-9a-f-]{36}', proof['boot'])
                assert int(proof['pid']) > 1 and int(proof['start']) > 0
                assert str(proof['gen']) == gen
                assert proof['scope'].startswith(f'/rtb.slice/rtb-g{gen}-')
                assert proof['scope'].endswith('.scope')
                jobs = l.setdefault('jobs', {})
                assert proof['job'] not in jobs or jobs[proof['job']] == proof
            except (ValueError, KeyError, TypeError, AssertionError, IndexError):
                print('KEEPALIVE_UNKNOWN job identity')
                return 1
            jobs[proof['job']] = proof
            l['last_keepalive'] = now
            # A verified fenced command may outlive its original TTL. Extend by the original lease TTL,
            # capped at the existing max-lease-age (MAX_TTL_S from leased_at). A proven-dead owner lane gets NO
            # extension (owner_lane_dead fails open, so only a proxy lane with no process and no window is refused):
            # its lease expires on its own clock and the pool reclaims the box.
            if owner_lane_dead(owner):
                write(b, l)
                print(f'KEEPALIVE_NO_EXTEND owner_lane_dead {alias} {gen} {owner} job={proof["job"]}')
                return 0
            ttl = int(l.get('ttl') or 3600)
            l['expires_at'] = min(max(l['expires_at'], now + min(ttl, MAX_TTL_S)), int(l.get('leased_at', now)) + MAX_TTL_S)
            write(b, l)
            print(f'KEEPALIVE {alias} {gen} {owner} job={proof["job"]}')
            return 0

        if cmd == 'metrics':
            qs = tickets()
            states = {}
            for b in members():
                l = read(b)
                state = l.get('state') if l else ('free' if leasable(b) else 'reserved')
                states[state] = states.get(state, 0) + 1
            waits = {str(p): [] for p in range(4)}
            try:
                with open(os.path.join(D, 'events.jsonl')) as events:
                    for line in events:
                        r = json.loads(line)
                        if r.get('ev') == 'grant' and r.get('t', 0) >= now - 3600 and 'wait_s' in r:
                            waits[str(r['prio'])].append(r['wait_s'])
            except FileNotFoundError:
                pass
            def percentile(xs, fraction):
                if not xs:
                    return None  # no samples is UNAVAILABLE, not zero wait
                import math
                return sorted(xs)[max(0, math.ceil(len(xs) * fraction) - 1)]
            broken_n = 0
            broken_s = 0
            for b in members():
                bl = read(b)
                if bl and bl.get('state') in ('broken', 'rebuilding'):
                    broken_n += 1
                    t0 = bl.get('first_broken_at') or bl.get('broken_at') or bl.get('rebuild_at') or now
                    broken_s += max(0, now - t0)
            record = {'ts': now, 'pool': os.path.basename(D), 'states': states, 'queued': len(qs),
                      'reserved': len([r for r in eph_records() if r.get('burst')]),
                      'broken_n': broken_n, 'broken_box_hours': round(broken_s / 3600, 2),
                      'wait_s': {p: {'n': len(xs), 'p50': percentile(xs, .5), 'p95': percentile(xs, .95)} for p, xs in waits.items()},
                      'alerts': [{'ticket': t['ticket'], 'base': t['prio'], 'age_s': now - t['at']} for t in qs
                                 if now - t['at'] > (600 if t['prio'] == 3 else 3600)]}
            if 'snapshot' in pos:
                with open(os.path.join(D, 'queue-hourly.jsonl'), 'a') as out:
                    out.write(json.dumps(record, sort_keys=True) + '\n')
            print('RTB_QUEUE_METRICS ' + json.dumps(record, sort_keys=True))
            return 0

        if cmd == 'queue':
            for t in sorted(tickets(), key=lambda x: queue_key(x, now)):
                print(json.dumps({'ticket': t['ticket'], 'owner': t['owner'], 'base': t['prio'],
                                  'effective': -queue_key(t, now)[0], 'age_s': now - int(t['at']),
                                  'at': t['at'], 'burst': t.get('burst'), 'pending_box': t.get('pending_box')}))
            return 0

        if cmd == "resolve":
            b, l = by_alias(pos[0])
            if not l:
                n = jload(os.path.join(D, "notices", pos[0] + ".json"))
                if n:
                    print(json.dumps(n))
                    return 2
                return 1
            st = l.get("state")
            if st == "leased" or (st == "preempting" and now <= l.get("preempt_deadline", 0)):
                l["last_cmd"] = now  # idle clock: every fenced pool command resolves its lease here
                write(b, l)
                if st == "preempting":
                    print(f"RTB_PREEMPT_NOTICE lease={l['alias']} preempted_by={l['preempted_by']['owner']} "
                          f"prio={l['preempted_by']['prio']}; {l['preempt_deadline'] - now}s grace left: finish and push WIP",
                          file=sys.stderr)
                print(f"{b} {l.get('gen', 0)} {st}")
                return 0
            if st == "expired":
                return 3
            n = jload(os.path.join(D, "notices", pos[0] + ".json"))
            if n:
                print(json.dumps(n))
            return 2

        if cmd == "lookup":
            b, l = by_alias(pos[0])
            if not l:
                return 1
            print(f"{b} {l.get('gen', 0)} {l.get('state')}")
            return 0

        if cmd == "preserved":
            # record the safe ref holding a preempted lease's unpushed work on its notice
            np_ = os.path.join(D, "notices", pos[0] + ".json")
            n = jload(np_) or {"alias": pos[0], "event": "preempted"}
            n["preserved_ref"] = pos[1]
            n["requeue_hint"] = ("before cleanup your unpushed work (all local branches, index, worktree incl. untracked) is "
                                 f"pushed to refs/heads/{pos[1]} (if the push fails the box is quarantined, never wiped); "
                                 "rerun `remote-test-box.sh up` (it queues), then fetch that ref")
            jsave(np_, n)
            return 0

        if cmd == "quarantine-leased":
            # A just-granted lease whose box was not verified free at activation: quarantine (never reset from prepare).
            box, alias = pos[0], pos[1]
            l = read(box) if box in members() else None
            if not l or l.get("alias") != alias or l.get("state") != "leased":
                return 1
            l.setdefault("first_broken_at", now)
            l.update(state="broken", broken_at=now, reason="quarantine: " + " ".join(pos[2:])[:280], broken_gen=next_gen(box))
            write(box, l)
            history("broken", box, l.get("owner", "-"), l.get("prio"))
            return 0

        if cmd == "custody-resolve":
            # Audited human custody note (Rajiv D0AMF0XE6TS thread 1793614728.759459, ts 1793615144.387249; PM
            # 2026-11-02). Writes ONLY an audit record (who/when/why) on a broken|expired lease; state, reason, fences and
            # gens are unchanged. DIAGNOSTIC ONLY (CTO REVISE ts 1793620208.035889): it never authorizes a rebuild of a
            # custody quarantine, and it is bound to the exact lease state (stale on any change). Refused (exit 3) while the
            # lease's launcher pid is alive or any other local process references the alias; exit 5 when the optional
            # verification command (RTB_CUSTODY_VERIFY_CMD, run under this ledger lock) fails.
            alias, by, reason = pos[0], (pos[1] if len(pos) > 1 else ""), " ".join(pos[2:]).strip()
            if not ALIAS_RE.match(alias) or not re.match(r"^[a-z][a-z0-9_-]{1,31}$", by) or not reason:
                print("CUSTODY_RESOLVE_USAGE custody-resolve ALIAS BY REASON", file=sys.stderr)
                return 2
            box, l = by_alias(alias)
            if not l or l.get("state") not in ("broken", "expired"):
                print(f"CUSTODY_RESOLVE_REFUSED state={(l or {}).get('state', 'unknown')} (only broken|expired)", file=sys.stderr)
                return 1
            if pid_alive(l.get("pid")):
                print(f"CUSTODY_LIVE launcher pid {l.get('pid')} is alive; not resolved", file=sys.stderr)
                return 3
            mine, p = set(), os.getpid()
            while p > 1 and p not in mine:
                mine.add(p)
                try:
                    p = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(p)], capture_output=True, text=True,
                                           timeout=5, env=dict(os.environ, LC_ALL="C")).stdout.strip() or 0)
                except Exception:
                    break
            try:
                pr = subprocess.run(["pgrep", "-f", alias], capture_output=True, text=True, timeout=10,
                                    env=dict(os.environ, LC_ALL="C"))   # non-UTF-8 argv must not fail the scan
            except Exception:
                print("CUSTODY_UNKNOWN local process scan failed", file=sys.stderr)
                return 3
            if pr.returncode not in (0, 1):
                print("CUSTODY_UNKNOWN local process scan failed", file=sys.stderr)
                return 3
            others = [x for x in pr.stdout.split() if x.isdigit() and int(x) not in mine]
            if others:
                print(f"CUSTODY_LIVE local processes reference {alias}: {' '.join(others)}", file=sys.stderr)
                return 3
            verify = "not_run"
            vc = os.environ.get("RTB_CUSTODY_VERIFY_CMD", "")
            if vc:
                vr = subprocess.run(["bash", "-c", vc, "custody-verify", box], capture_output=True, text=True, timeout=120)
                sys.stderr.write(vr.stdout[-600:] + vr.stderr[-600:])
                if vr.returncode != 0:
                    print(f"CUSTODY_VERIFY_FAILED rc={vr.returncode}; not resolved", file=sys.stderr)
                    return 5
                verify = "box_clean"
            rec = dict(alias=alias, box=box, by=by, at=now, reason=reason[:300], state=l.get("state"),
                       prior_reason=str(l.get("reason", ""))[:300], launcher_pid=l.get("pid"), verify=verify,
                       diagnostic_only=True, bind={k: l.get(k) for k in CUSTODY_BIND})
            l["custody_resolution"] = rec
            write(box, l)
            try:
                with open(os.path.join(D, "custody-audit.jsonl"), "a") as f:
                    f.write(json.dumps(rec, sort_keys=True) + "\n")
            except Exception:
                pass
            event("custody_resolve", box=box, alias=alias, owner=l.get("owner"), by=by)
            print(f"CUSTODY_RESOLVED {box} {alias} by={by} at={now} verify={verify} (diagnostic only; does not authorize rebuild)")
            return 0

        if cmd == "rebuild-target":
            # "<alias> <reset_gen>" iff BOX is broken and NOT custody-held (CTO REVISE ts 1793620208.035889). A custody
            # quarantine (now, in prior_reason, or sticky custody_hold) is refused whatever audit record exists: the
            # audit record is diagnostic only. Custody leaves only through the preservation path (pool-reset).
            box = pos[0]
            l = read(box) if box in members() else None
            if not l or l.get("state") != "broken" or not ALIAS_RE.match(str(l.get("alias", ""))):
                return 1
            recovered = l.get("retirement_recovery_fence", "")
            print(f"{l['alias']} {l.get('reset_gen', 0)} {recovered}")
            return 0

        if cmd == "recover-retire":
            # Recovery is a CAS on a dead, uncommitted retirement, with a fresh pinned box read.
            # SSH failures or ambiguous box state cannot authorize a transition.
            if len(pos) != 5:
                return 2
            box, prov, rg, fence, citation = pos
            l = read(box) if box in members() else None
            if not l or not prov.isdigit() or not rg.isdigit() or not re.fullmatch(r"F[0-9]+", fence) or not citation.strip():
                return 1
            if (l.get("state") != "rebuilding" or l.get("owner") != "retire" or l.get("retire") is not True
                    or str(l.get("provider_id")) != prov or str(l.get("rebuild_gen")) != rg
                    or l.get("expected_free_fence") != fence or l.get("gen") != 0
                    or l.get("rebuild_committed") or l.get("delete_custody") or l.get("rebuild_sealed_at")
                    or l.get("custody_hold") or l.get("forensic_hold") or pid_alive(l.get("rebuild_pid"))):
                return 1
            try:
                if open(os.path.join(D, box + ".gen")).read().strip() != rg:
                    return 1
                state = os.environ.get("RTB_STATE") or os.path.expanduser("~/.cache/rtb-state")
                ip = open(os.path.join(state, box + ".ip")).read().strip()
                import ipaddress
                ipaddress.ip_address(ip)
                home = os.path.expanduser("~")
                pin = os.path.join(home, ".cache/rtb-known-hosts", box)
                if not os.path.isfile(pin) or os.path.islink(pin) or not os.path.getsize(pin):
                    return 1
                cmd = ["ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                       "-o", "UserKnownHostsFile=" + pin, "-o", "GlobalKnownHostsFile=/dev/null",
                       "-o", "ConnectTimeout=10", "-i", os.path.join(home, ".ssh/hetzner-runner-warm"),
                       "root@" + ip, "test ! -e /var/lib/rtb/rebuild.committed && cat /var/lib/rtb/gen"]
                probe = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                if probe.returncode != 0 or probe.stdout.strip() != fence:
                    return 1
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return 1
            new_gen = next_gen(box)
            l.update(state="broken", broken_at=now, reset_gen=int(fence[1:]),
                     retirement_recovery_fence=fence, retirement_recovery_generation=new_gen,
                     retirement_recovery_old_generation=int(rg), retirement_recovery_citation=citation[:200],
                     reason="interrupted uncommitted retirement recovered: " + citation[:200])
            l.pop("retire", None)
            write(box, l)
            history("broken", box, l.get("owner", "-"), l.get("prio"))
            print(f"RETIRE_RECOVERED {box} old={fence}/R{rg} generation={new_gen}")
            return 0

        if cmd == "begin-retire":
            # Shrink (CTO REVISE ts 1793620208.035889): a FREE member (no lease record) enters the SAME fenced rebuild
            # boundary as an admin rebuild, under this ledger lock, so no grant can race it. The member is removed only
            # after the fenced session's provider delete succeeds (remove-member); any refusal leaves it quarantined.
            box, pid_ = pos[0], pos[2] if len(pos) > 2 else ""
            prov = pos[1] if len(pos) > 1 else ""
            lp(box)
            if box not in members() or read(box) is not None:
                print("RETIRE_REFUSED not a free member", file=sys.stderr)
                return 1
            if not prov.isdigit() or not pid_.isdigit():
                return 2
            # Verified-free fence of the last reset: the box gen counter is not bumped between a verified free and the
            # next grant/quarantine, so the box must read exactly F<counter> (fresh box: F0).
            gp = os.path.join(D, box + ".gen")
            try:
                cur = int(open(gp).read().strip() or 0)
            except FileNotFoundError:
                cur = 0
            rg = next_gen(box)
            alias = "rtbl-%s-%s" % (secrets.token_hex(8), time.strftime("%H%M%S"))
            write(box, {"box": box, "owner": "retire", "alias": alias, "gen": 0, "state": "rebuilding", "retire": True,
                        "provider_id": int(prov), "rebuild_pid": int(pid_), "rebuild_at": now, "rebuild_gen": rg,
                        "expected_free_fence": f"F{cur}", "first_broken_at": now})
            history("retire", box)
            print(f"{alias} F{cur} {rg}")
            return 0

        if cmd == "notice":
            n = jload(os.path.join(D, "notices", pos[0] + ".json"))
            if n:
                print(json.dumps(n))
                return 0
            return 1

        if cmd == "renew":
            b, l = by_alias(pos[0])
            if not l or l.get("state") != "leased":
                return 1
            l["expires_at"] = min(max(l["expires_at"], now + int(pos[1])), l["leased_at"] + MAX_TTL_S)
            write(b, l)
            print(l["expires_at"])
            return 0

        if cmd == "is-member":
            return 0 if pos[0] in members() else 1
        if cmd == "is-free":
            return 0 if pos[0] in members() and read(pos[0]) is None else 1

        if cmd == "expected-fence":
            box, alias = pos[:2]
            l = read(box) if box in members() else None
            if not l or l.get("alias") != alias:
                return 1
            # An attempted CAS is not an acknowledgement. Legacy records start at the
            # lease generation; the caller reconciles only exact known transitions.
            print(l.get("acked_fence", str(l.get("gen", 0)) if l.get("gen") else "NONE"))
            return 0

        if cmd == "rebuild-reset-result":
            # Controller reports a completed provider rebuild, then a fresh reset result.
            # Never applies to deletion custody or an uncertain provider outcome.
            box, alias, rg, prov, result = pos[:5]
            l = read(box) if box in members() else None
            custody = (l or {}).get("delete_custody", {})
            if result not in ("verified", "failed") or not l or l.get("state") != "rebuilding" \
                    or l.get("alias") != alias or str(l.get("rebuild_gen")) != rg \
                    or not l.get("rebuild_committed") or l.get("rebuild_sealed_at") \
                    or custody.get("action") != "rebuild" \
                    or str(custody.get("generation")) != rg \
                    or str(custody.get("provider_id")) != prov:
                return 1
            event("rebuild_reset_" + result, box=box, alias=alias, generation=int(rg),
                  provider_id=int(prov), reason=" ".join(pos[5:])[:300])
            if result == "verified":
                rm(lp(box))
                history("release", box, l.get("owner", "-"), l.get("prio"))
                print("POOL_REBUILD_FREE " + box)
            else:
                l.update(state="broken", broken_at=now,
                         reason="rebuild reset UNAVAILABLE: " + " ".join(pos[5:])[:250])
                l.setdefault("first_broken_at", now)
                write(box, l)  # Retain committed custody; never automatically reissue.
                history("broken", box, l.get("owner", "-"), l.get("prio"))
            return 0

        if cmd == "reset-acked":
            box, alias, rg = pos[0], pos[1], int(pos[2])
            l = read(box) if box in members() else None
            if not l or l.get("alias") != alias or l.get("state") != "releasing" \
                    or int(l.get("attempt_reset_gen", l.get("reset_gen", -1))) != rg:
                return 1
            l["acked_fence"] = f"F{rg}"
            write(box, l)
            return 0

        if cmd == "slot-generation":
            if len(pos) != 1 or not re.fullmatch(r"[0-9]{2}", pos[0]):
                return 2
            print(read_generation(slot_generation_path(pos[0])))
            return 0

        if cmd in ("force-replace-check", "force-replace-commit"):
            if len(pos) != (1 if cmd == "force-replace-check" else 3):
                return 2
            box = pos[0]
            if box not in members():
                print("POOL_FORCE_REPLACE_REFUSED not a pool member", file=sys.stderr)
                return 1
            l = read(box) or {"box": box, "owner": "-", "alias": "-"}
            if pid_alive(l.get("pid")):
                print(f"POOL_FORCE_REPLACE_REFUSED live_owner_pid={l['pid']}", file=sys.stderr)
                return 3
            if cmd == "force-replace-check":
                return 0
            prov, pid = pos[1:]
            if not prov.isdigit() or int(prov) <= 0 or not pid.isdigit():
                return 2
            prov = int(prov)
            custody = l.get("delete_custody") or {}
            if any(v is not None and str(v) != str(prov)
                   for v in (l.get("provider_id"), custody.get("provider_id"))):
                print("POOL_FORCE_REPLACE_REFUSED provider identity changed", file=sys.stderr)
                return 1
            # S141: reserve the member against new grants under this lock. This
            # commits by provider ID, not by a remote process/SSH attestation.
            gp = slot_generation_path(box.split("-")[2])
            floor = max(read_generation(gp), *(int(l.get(k) or 0) for k in (
                "gen", "reset_gen", "attempt_reset_gen", "broken_gen", "rebuild_gen")))
            rg = next_gen(box, floor)
            write_generation(gp, rg)  # Carries across a new name or interrupted create.
            l.pop("rebuild_fenced", None)
            l.update(state="rebuilding", rebuild_pid=int(pid), rebuild_at=now, rebuild_gen=rg,
                     rebuild_committed=now, provider_id=prov,
                     delete_custody={"provider_id": prov, "generation": rg, "issued_at": now,
                                     "action": "delete"})
            write(box, l)
            event("force_replace_commit", box=box, provider_id=prov, generation=rg)
            print(rg)
            return 0

        if cmd == "recover-rebuild-reset":
            # Resume only a failed fresh reset whose committed rebuild was followed by exactly one no-op retry.
            # Keep both generations and custody intact; no free/grant until a new fenced reset verifies.
            if len(pos) != 7 or flags - {"--dry-run"}:
                return 2
            box, alias, prov_s, committed_s, retry_s, action_s, pid_s = pos
            if not NAME_RE.fullmatch(box) or not ALIAS_RE.fullmatch(alias) or not all(
                    v.isascii() and v.isdecimal() and 0 < int(v) for v in pos[2:]):
                return 2
            prov, committed, retry, action, pid = map(int, pos[2:])
            l = read(box) if box in members() else None
            c = (l or {}).get("delete_custody") or {}
            failed = (l or {}).get("broken_at", 0)
            issued = c.get("issued_at", 0)
            if (not l or l.get("alias") != alias or l.get("state") != "rebuilding"
                    or l.get("rebuild_gen") != retry or retry != committed + 1
                    or l.get("provider_id") != prov or c.get("provider_id") != prov
                    or c.get("generation") != committed or c.get("action") != "rebuild"
                    or not 0 < issued < failed < l.get("rebuild_at", 0) or l.get("rebuild_committed") != issued
                    or not str(l.get("reason", "")).startswith("rebuild reset UNAVAILABLE:")
                    or l.get("prior_reason") != l.get("reason")
                    or any(l.get(k) for k in ("rebuild_fenced", "rebuild_sealed_at", "retire", "burst",
                                               "forensic_hold", "custody_hold", "preserved_ref", "reset_gen",
                                               "attempt_reset_gen", "rebuild_possible_fences", "rebuild_recovery"))
                    or any(pid_alive(l.get(k)) for k in ("pid", "reset_pid", "rebuild_pid"))):
                print("REBUILD_RECOVERY_REFUSED ledger custody or identity mismatch", file=sys.stderr)
                return 1
            try:
                if read_generation(os.path.join(D, box + ".gen")) != retry:
                    return 1
                with open(os.path.join(D, "events.jsonl")) as f:
                    if not any(all(e.get(k) == v for k, v in dict(ev="rebuild_reset_failed", box=box,
                            alias=alias, provider_id=prov, generation=committed, t=failed).items()) for e in map(json.loads, f)):
                        return 1
            except (OSError, ValueError):
                print("REBUILD_RECOVERY_UNAVAILABLE generation or reset audit", file=sys.stderr)
                return 1
            if not completed_rebuild_action(prov, action, issued, failed):
                print("REBUILD_RECOVERY_UNAVAILABLE provider completion not verified", file=sys.stderr)
                return 1
            if "--dry-run" in flags:
                print(f"REBUILD_RECOVERY_READY committed={committed} retry={retry} provider_action={action}")
                return 0
            rec = dict(event="rebuild_reset_recovery_claim", box=box, alias=alias, provider_id=prov,
                       committed_gen=committed, refused_retry_gen=retry, reset_gen=retry + 1,
                       expected_fence=f"R{committed}", provider_action=action, at=now, pid=pid)
            try:
                with open(os.path.join(D, "custody-audit.jsonl"), "a") as f:
                    f.write(json.dumps(rec, sort_keys=True) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                print("REBUILD_RECOVERY_UNAVAILABLE durable audit write", file=sys.stderr)
                return 1
            rg = next_gen(box)
            l.update(state="releasing", release_at=now, reset_gen=rg, attempt_reset_gen=rg, reset_pid=pid,
                     rebuild_recovery=rec)
            write(box, l)
            print(rg)
            return 0

        if cmd == "begin-unreachable-rebuild":
            # S141 admin path (PM runs it; reap never does): a disposable TEST-pool box whose on-box fence is unreadable
            # (SSH banner timeout / REBUILD_DISCOVERY_UNKNOWN / custody quarantine) gets a same-ID in-place rebuild.
            # One ledger transaction: dead owner, quiet provider (running, unlocked, zero actions), forward-only gen,
            # audit row naming the authority, rebuild custody pinned BEFORE any provider action. Never deletes a VM.
            if len(pos) != 6:
                return 2
            box, alias, pid, provider, lg, authority = pos
            l = read(box) if box in members() else None
            if (not re.fullmatch(r"rtb-tpool-[0-9]{2}-[0-9]{6}", box) or os.path.basename(D) != "pool-cx33"
                    or not re.fullmatch(r"[0-9]{10}\.[0-9]{6}", authority) or not pid.isdigit()
                    or not provider.isdigit() or not lg.isdigit() or not l):
                print("UNREACHABLE_REFUSED target, authority or ledger identity malformed", file=sys.stderr)
                return 2
            if (l.get("alias") != alias or str(l.get("gen")) != lg or l.get("state") not in ("broken", "expired")
                    or l.get("forensic_hold") or l.get("retire") or l.get("rebuild_committed")
                    or l.get("delete_custody") or l.get("rebuild_sealed_at")):
                print("UNREACHABLE_REFUSED lease identity/state differs (need broken|expired, no hold/custody)", file=sys.stderr)
                return 1
            for k in ("pid", "reset_pid"):
                if l.get(k) is not None and pid_alive(l.get(k)):
                    print(f"UNREACHABLE_REFUSED live {k}={l.get(k)}", file=sys.stderr)
                    return 3
            ok, detail = provider_quiet(box, provider)
            if not ok:
                print("UNREACHABLE_REFUSED provider " + detail, file=sys.stderr)
                return 1
            gp = slot_generation_path(box.split("-")[2])
            floor = max(read_generation(gp), *(int(l.get(k) or 0) for k in (
                "gen", "reset_gen", "attempt_reset_gen", "broken_gen", "rebuild_gen")))
            audit = {"at": now, "event": "unreachable_rebuild", "box": box, "alias": alias, "lease_gen": int(lg),
                     "provider_id": int(provider), "prior_state": l.get("state"), "prior_reason": str(l.get("reason"))[:200],
                     "authority_ts": authority, "provider": detail,
                     "reason": "no retained work: disposable test box, dead owner (S141)"}
            try:
                with open(os.path.join(D, "custody-audit.jsonl"), "a") as f:
                    f.write(json.dumps(audit, sort_keys=True) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                print("UNREACHABLE_REFUSED custody audit unavailable", file=sys.stderr)
                return 1
            rg = next_gen(box, floor)
            write_generation(gp, rg)
            l.pop("rebuild_fenced", None)
            l.update(state="rebuilding", rebuild_pid=int(pid), rebuild_at=now, rebuild_gen=rg, rebuild_committed=now,
                     provider_id=int(provider), prior_reason=l.get("reason"),
                     delete_custody={"provider_id": int(provider), "generation": rg, "issued_at": now,
                                     "action": "rebuild"},
                     unreachable_rebuild={"at": now, "authority_ts": authority})
            write(box, l)
            event("unreachable_rebuild_commit", box=box, provider_id=int(provider), generation=rg)
            history("unreachable_rebuild", box, l.get("owner", "-"), l.get("prio"))
            print(rg)
            return 0

        if cmd == "begin-orphan-rebuild":
            # S141: claim only the exact orphaned test lease, under the ledger lock.
            if len(pos) != 6:
                return 2
            box, alias, pid, provider, lg, prior = pos
            l = read(box) if box in members() else None
            reason = "quarantine: custody: transport_unknown orphaned reset (no verified free receipt)"
            if (not re.fullmatch(r"rtb-tpool-[0-9]{2}-[0-9]{6}", box)
                    or os.path.basename(D) != "pool-cx33" or not l or l.get("state") != "broken"
                    or l.get("alias") != alias or str(l.get("gen")) != lg
                    or str(l.get("reset_gen")) != prior or str(l.get("attempt_reset_gen")) != prior
                    or l.get("reason") != reason or str(l.get("custody_hold", "")) != reason
                    or l.get("rebuild_committed") or l.get("delete_custody") or l.get("rebuild_sealed_at")
                    or l.get("forensic_hold") or not provider.isdigit() or not lg.isdigit() or not prior.isdigit()
                    or int(prior) <= int(lg)):
                print("ORPHAN_UNKNOWN ledger identity or generation differs", file=sys.stderr)
                return 1
            if (not str(l.get("pid", "")).isdigit() or int(l["pid"]) <= 1
                    or not str(l.get("reset_pid", "")).isdigit() or int(l["reset_pid"]) <= 1
                    or pid_alive(l.get("pid")) or pid_alive(l.get("reset_pid"))):
                print("ORPHAN_UNKNOWN lease or reset process is alive or unknown", file=sys.stderr)
                return 1
            ancestors, p = set(), os.getpid()
            while p > 1 and p not in ancestors:
                ancestors.add(p)
                try:
                    p = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(p)], capture_output=True, text=True, timeout=5, env=dict(os.environ, LC_ALL="C")).stdout.strip() or 0)
                except Exception:
                    print("ORPHAN_UNKNOWN process ancestry", file=sys.stderr); return 1
            try:
                for term in (alias, box):
                    scan = subprocess.run(["pgrep", "-f", term], capture_output=True, text=True, timeout=10, env=dict(os.environ, LC_ALL="C"))
                    if scan.returncode not in (0, 1) or any(x.isdigit() and int(x) not in ancestors for x in scan.stdout.split()):
                        print("ORPHAN_UNKNOWN live process or process scan unavailable", file=sys.stderr); return 1
                panes = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_id} #{pane_current_command} #{pane_title}"], capture_output=True, text=True, timeout=10)
                if panes.returncode != 0 or alias in panes.stdout or box in panes.stdout:
                    print("ORPHAN_UNKNOWN live pane or pane scan unavailable", file=sys.stderr); return 1
                desc = subprocess.run(["hcloud", "--context", "heydonna", "server", "describe", box, "-o", "json"], capture_output=True, text=True, timeout=30, check=True)
                s = json.loads(desc.stdout)
                if (s["name"] != box or str(s["id"]) != provider or s["status"] != "running" or s["locked"] is not False
                        or s["labels"]["role"] != "remote-test-tpool" or s["labels"]["pool_slot"] != box.split("-")[2]):
                    raise ValueError("provider identity or quiescence")
            except Exception:
                print("ORPHAN_UNKNOWN provider or ownership observation unavailable", file=sys.stderr); return 1
            audit = {"at": now, "box": box, "alias": alias, "lease_gen": int(lg), "reset_gen": int(prior),
                     "provider_id": int(provider), "reason": "no retained work: disposable test box (S141)"}
            try:
                with open(os.path.join(D, "custody-audit.jsonl"), "a") as f:
                    f.write(json.dumps(audit, sort_keys=True) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                print("ORPHAN_UNKNOWN custody audit unavailable", file=sys.stderr); return 1
            rg = next_gen(box)
            l.update(state="rebuilding", rebuild_pid=int(pid), rebuild_at=now, rebuild_gen=rg,
                     prior_reason=l.get("reason"), orphan_reconciliation={"at": now, "lease_gen": int(lg),
                     "reset_gen": int(prior), "provider_id": int(provider),
                     "reason": "no retained work: disposable test box (S141)"})
            l.pop("rebuild_fenced", None)
            write(box, l)
            history("orphan_reconcile", box, l.get("owner", "-"), l.get("prio"))
            print(f"{lg} {rg}")
            return 0

        if cmd == "provider-preflight":
            # Read-only: BOX PROVIDER_ID -> rc 0 iff disposable pool box, right type/role, unlocked, no running provider action.
            if len(pos) != 2:
                return 2
            ok, detail = provider_quiet(pos[0], pos[1])
            print(("PROVIDER_QUIET " if ok else "PROVIDER_NOT_QUIET ") + detail, file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1

        if cmd == "begin-expired-rebuild":
            # Browser pool only: claim exactly one EXPIRED lease whose owner is gone, under the ledger lock, so the
            # canonical in-place rebuild (fence CAS, box-side refusal checks, verified reset before free) can run.
            # Mirrors begin-orphan-rebuild (S141); fenced by a fresh next_gen, no provider mutation here.
            if len(pos) != 5:
                return 2
            box, alias, pid, provider, lg = pos

            def retry_ok(rec, gen, prov):
                # Retry of OUR OWN earlier refused expired reconcile (20261204-browser): the lease went broken via
                # rebuild-abort with prior_reason=expired and the expired_reconciliation marker for this exact gen/provider id.
                # A custody/forensic hold, a committed/sealed rebuild or a live rebuild controller never qualifies.
                er = rec.get("expired_reconciliation") or {}
                return (rec.get("state") == "broken" and rec.get("prior_reason") == "expired"
                        and str(er.get("lease_gen")) == gen and str(er.get("provider_id")) == prov
                        and not rec.get("custody_hold") and not pid_alive(rec.get("rebuild_pid")))
            l = read(box) if box in members() else None
            if (not re.fullmatch(r"rtb-pool-[0-9]{2}-[0-9]{6}", box) or os.path.basename(D) != "pool"
                    or not l or l.get("alias") != alias or str(l.get("gen")) != lg
                    or not (l.get("state") == "expired" or retry_ok(l, lg, provider))
                    or l.get("rebuild_committed") or l.get("delete_custody") or l.get("rebuild_sealed_at")
                    or l.get("forensic_hold") or not provider.isdigit() or not lg.isdigit() or not pid.isdigit()):
                print("EXPIRED_UNKNOWN ledger identity, state or generation differs", file=sys.stderr)
                return 1
            if not str(l.get("pid", "")).isdigit() or int(l["pid"]) <= 1 or pid_alive(l.get("pid")):
                print("EXPIRED_UNKNOWN lease process is alive or unknown", file=sys.stderr)
                return 1
            ancestors, p = set(), os.getpid()
            while p > 1 and p not in ancestors:
                ancestors.add(p)
                try:
                    p = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(p)], capture_output=True, text=True, timeout=5, env=dict(os.environ, LC_ALL="C")).stdout.strip() or 0)
                except Exception:
                    print("EXPIRED_UNKNOWN process ancestry", file=sys.stderr); return 1
            try:
                for term in (alias, box):
                    scan = subprocess.run(["pgrep", "-f", term], capture_output=True, text=True, timeout=10, env=dict(os.environ, LC_ALL="C"))
                    if scan.returncode not in (0, 1) or any(x.isdigit() and int(x) not in ancestors for x in scan.stdout.split()):
                        print("EXPIRED_UNKNOWN live process or process scan unavailable", file=sys.stderr); return 1
                panes = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_id} #{pane_current_command} #{pane_title}"], capture_output=True, text=True, timeout=10)
                if panes.returncode != 0 or alias in panes.stdout or box in panes.stdout:
                    print("EXPIRED_UNKNOWN live pane or pane scan unavailable", file=sys.stderr); return 1
            except Exception:
                print("EXPIRED_UNKNOWN process or pane observation unavailable", file=sys.stderr); return 1
            ok, detail = provider_quiet(box, provider)
            if not ok:
                print("EXPIRED_UNKNOWN " + detail, file=sys.stderr); return 1
            audit = {"at": now, "box": box, "alias": alias, "lease_gen": int(lg), "provider_id": int(provider),
                     "prior_owner": l.get("owner"), "reason": "expired lease, owner gone, disposable browser box (CTO ts 1796352440.401339)"}
            try:
                with open(os.path.join(D, "custody-audit.jsonl"), "a") as f:
                    f.write(json.dumps(audit, sort_keys=True) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                print("EXPIRED_UNKNOWN custody audit unavailable", file=sys.stderr); return 1
            rg = next_gen(box)
            for k in ("broken_at", "rebuild_evidence", "reason"):
                l.pop(k, None)   # stale record of an earlier refused attempt
            l.update(state="rebuilding", rebuild_pid=int(pid), rebuild_at=now, rebuild_gen=rg,
                     prior_reason="expired", expired_reconciliation={"at": now, "lease_gen": int(lg), "provider_id": int(provider)})
            l.pop("rebuild_fenced", None)
            write(box, l)
            history("expired_reconcile", box, l.get("owner", "-"), l.get("prio"))
            print(f"{lg} {rg}")
            return 0

        if cmd == "begin-rebuild":
            box, alias, pid = pos[0], pos[1], int(pos[2])
            l = read(box) if box in members() else None
            if not l or l.get("alias") != alias or l.get("state") != "broken" \
                    or l.get("rebuild_committed") or l.get("delete_custody") or l.get("rebuild_sealed_at"):
                return 1
            # Box-side process and fence checks still guard the rebuild.
            # Only an explicit admin rebuild can enter this state. Reap cannot reset
            # or allocate this member while the remote quiescence check runs.
            # rebuild_gen is a fresh monotonic box generation: the box fence goes R<rebuild_gen> and stays there.
            rg = next_gen(box)
            l.update(state="rebuilding", rebuild_pid=pid, rebuild_at=now, rebuild_gen=rg, prior_reason=l.get("reason", ""))
            l.pop("rebuild_fenced", None)
            write(box, l)
            print(f"{l.get('gen', 0)} {rg}")
            return 0

        if cmd in ("rebuild-fenced", "rebuild-abort", "rebuild-commit", "rebuild-sealed"):
            box, alias, rg = pos[0], pos[1], int(pos[2])
            l = read(box) if box in members() else None
            if not l or l.get("alias") != alias or l.get("state") != "rebuilding" or int(l.get("rebuild_gen", -1)) != rg:
                return 1
            if l.get("rebuild_committed") and cmd in ("rebuild-fenced", "rebuild-abort"):
                print("REBUILD_COMMITTED_SEALED: no return to quarantine-with-SSH; authoritative disposition required", file=sys.stderr)
                return 6
            if cmd == "rebuild-commit":
                if not l.get("rebuild_fenced"):
                    return 1
                prov = pos[3] if len(pos) > 3 else ""
                if not str(prov).isdigit():
                    print("DELETE_CUSTODY_REQUIRES_PROVIDER_ID", file=sys.stderr)
                    return 2
                action = pos[4] if len(pos) > 4 else "delete"
                if action not in ("delete", "rebuild"):
                    return 2
                l.update(rebuild_committed=now, provider_id=int(prov),
                         delete_custody={"provider_id": int(prov), "generation": rg, "issued_at": now,
                                         "action": action})
            elif cmd == "rebuild-sealed":
                l.update(rebuild_sealed_at=now, rebuild_sealed_reason=" ".join(pos[3:])[:300])
            elif cmd == "rebuild-fenced":
                l.update(rebuild_fenced=now)
            else:
                # Back to quarantine (CTO REVISE 2 P2, ts 1793339150.780249). The prior expected/observed fence
                # (reset_gen, attempt_reset_gen, acked_fence) is only rebound to R<rg> on box-attested CAS evidence.
                ev = pos[3] if len(pos) > 3 else "unknown"
                if ev not in ("observed", "unchanged", "unknown"):
                    return 2
                exp = pos[4] if len(pos) > 4 else "-"
                # unchanged: every prior value incl. earlier bounded possibilities is kept as-is.
                if ev == "observed":
                    l.update(reset_gen=rg, attempt_reset_gen=rg)
                    l.pop("retirement_recovery_fence", None)
                    l.pop("rebuild_possible_fences", None)
                elif ev == "unknown":
                    pf = list(l.get("rebuild_possible_fences", []))
                    for f in (exp, f"R{rg}"):
                        if f and f != "-" and f not in pf:
                            pf.append(f)
                    l["rebuild_possible_fences"] = pf
                l.update(state="broken", broken_at=now, rebuild_evidence=ev,
                         reason=("quarantine: rebuild refused: " + " ".join(pos[5:]))[:300])
                history("broken", box, l.get("owner", "-"), l.get("prio"))
            write(box, l)
            return 0

        if cmd in ("create-pending", "create-outcome", "create-done", "create-clear", "create-observe", "pending",
                   "pending-blocking"):
            pdir = os.path.join(D, "pending")
            os.makedirs(pdir, mode=0o700, exist_ok=True)
            if cmd == "pending":
                for f in sorted(os.listdir(pdir)):
                    if f.endswith(".json") and (not pos or f == pos[0] + ".json"):
                        print(json.dumps(jload(os.path.join(pdir, f))))
                return 0
            slot = pos[0]
            if not re.match(r"^[0-9]{2}$", slot):
                return 2
            pp = os.path.join(pdir, slot + ".json")
            r = jload(pp)
            if cmd == "pending-blocking":
                if r and r.get("state") != "rejected":
                    print(json.dumps(r))
                return 0
            name = pos[1]
            if cmd == "create-pending":
                if not NAME_RE.match(name):
                    return 2
                # Only a DEFINITE rejection of the same name may be retried (next attempt / location). Any other existing
                # record (dispatching, unknown, created) means a server may exist: no further create.
                # A fully rejected earlier name is definite too (no server exists), so a new name may follow it.
                if r and r.get("state") != "rejected":
                    print("PENDING_CREATE_EXISTS " + json.dumps(r), file=sys.stderr)
                    return 3
                rec = dict(slot=slot, name=name, image=pos[2], location=pos[3], attempt=int(pos[4]), hostpub=pos[5],
                           pid=int(pos[6]), at=now, state="dispatching", history=(r or {}).get("history", []))
                jsave(pp, rec)
                return 0
            if not r or r.get("name") != name:
                return 1
            if cmd == "create-outcome":
                st = pos[2]
                if st not in ("rejected", "created", "unknown") or r.get("state") != "dispatching":
                    return 1
                r["history"] = r.get("history", []) + [dict(attempt=r.get("attempt"), location=r.get("location"),
                                                            outcome=st, at=now, detail=" ".join(pos[3:])[:200])]
                r.update(state=st, outcome_at=now)
                jsave(pp, r)
                return 0
            if cmd == "create-done":
                if r.get("state") != "created":
                    return 1
                rm(pp)
                return 0
            # create-observe / create-clear: compare-and-set on the EXACT record the caller observed before its provider
            # reads (CTO REVISE 2 P1, ts 1793339150.780249). A newer attempt/state written meanwhile -> refused.
            if len(pos) < 7:
                return 2
            want = dict(name=name, image=pos[2], location=pos[3], attempt=int(pos[4]), state=pos[5], at=int(pos[6]))
            if any(str(r.get(k)) != str(v) for k, v in want.items()):
                print("PENDING_CAS_MISMATCH " + json.dumps(r), file=sys.stderr)
                return 4
            st = r.get("state")
            if cmd == "create-observe":
                if st not in ("dispatching", "unknown"):
                    return 1
                r["history"] = r.get("history", []) + [dict(attempt=r.get("attempt"), location=r.get("location"),
                                                            outcome="observed_exists", at=now)]
                r.update(state="created", outcome_at=now)
                jsave(pp, r)
                return 0
            disp = pos[7] if len(pos) > 7 else ""
            if disp == "rejected" and st == "rejected":
                pass
            elif disp == "deleted" and st == "created":
                pass
            else:
                # dispatching/unknown: no age/PID/absence heuristic releases it (CTO REVISE v2 P1).
                print(f"PENDING_CUSTODY_KEPT state={st} disposition={disp or '-'}", file=sys.stderr)
                return 5
            rm(pp)
            return 0

        if cmd == "quarantine-orphan":
            # Observation CAS under the ledger lock. Quarantine is NOT a reset attempt:
            # retain reset_gen/attempt_reset_gen/acked_fence for later fenced recovery.
            if len(pos) != 6:
                return 1
            box, alias, gen, rg, pid, released = pos
            l = read(box) if box in members() else None
            if not l or l.get("state") != "releasing" or l.get("alias") != alias:
                return 1
            if any(str(l.get(k)) != v for k, v in (
                    ("gen", gen), ("reset_gen", rg), ("reset_pid", pid), ("release_at", released))):
                return 1
            if now - l.get("release_at", now) <= STALE_RELEASE_S or pid_alive(l.get("reset_pid")):
                return 1
            l.setdefault("first_broken_at", now)
            l.update(state="broken", broken_at=now,
                     reason="quarantine: custody: transport_unknown orphaned reset (no verified free receipt)")
            write(box, l)
            history("broken", box, l.get("owner", "-"), l.get("prio"))
            return 0

        if cmd == "begin-release":
            if len(pos) < 3:
                return 1  # pre-fence caller: no release without alias + pid
            box, alias, rpid = pos[0], pos[1], int(pos[2])
            l = read(box) if box in members() else None
            if not l or l.get("alias") != alias:
                return 1
            st = l.get("state")
            if st == "releasing":
                if now - l.get("release_at", 0) <= STALE_RELEASE_S or pid_alive(l.get("reset_pid")):
                    return 1  # a reset is (or may be) still running: no takeover without proof it exited
            elif "--preempt" in flags:
                tk = pos[3] if len(pos) > 3 else ""
                if st != "preempting" or l.get("preempt_ticket") != tk or now < l.get("preempt_deadline", 0):
                    return 1
            elif "--expired-idle" in flags:
                if st != "expired":
                    return 1
            elif "--idle" in flags:
                # Clock and remote scope proof are checked under the SAME ledger lock.
                if st != "leased" or now - last_active(l) < IDLE_RELEASE_S:
                    return 1
                probe = os.environ.get('RTB_IDLE_PROBE_CMD', '')
                if not probe:
                    print('IDLE_UNKNOWN missing locked probe', file=sys.stderr)
                    return 1
                try:
                    proof = subprocess.run(['bash', '-c', probe, 'rtb-idle-proof', box, str(l['gen']), alias, l['owner']],
                                           capture_output=True, text=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired):
                    return 1
                if proof.returncode or proof.stdout.strip() != f"IDLE {l['gen']}":
                    print('IDLE_UNKNOWN busy/unreadable scope; kept', file=sys.stderr)
                    return 1
            elif st not in ("leased", "preempting", "expired", "broken"):
                return 1
            rg = next_gen(box)
            event("release", box=box, alias=alias, owner=l.get("owner"), held_s=now - int(l.get("leased_at", now)),
                  idle_s=now - last_active(l),
                  why=("idle" if "--idle" in flags else "preempt" if "--preempt" in flags else "expired" if st == "expired" else "owner"))
            l.setdefault("acked_fence", str(l.get("gen", 0)) if l.get("gen") else "NONE")
            l.update(state="releasing", release_at=now, reset_gen=rg, attempt_reset_gen=rg, reset_pid=rpid)
            write(box, l)
            print(f"{rg} {l.get('owner', '?')}")
            return 0

        if cmd in ("free", "mark-broken"):
            if len(pos) < 3 or not pos[2].isdigit():
                print("GEN_REQUIRED", file=sys.stderr)
                return 1
            box, alias, rg = pos[0], pos[1], int(pos[2])
            l = read(box) if box in members() else None
            if alias == "-":
                if l is not None and l.get("state") != "broken":
                    return 1
            elif not l or l.get("alias") != alias or l.get("state") != "releasing" or int(l.get("reset_gen", -1)) != rg:
                print("GEN_MISMATCH", file=sys.stderr)
                return 1
            if cmd == "mark-broken":
                nl = dict(l or {"box": box, "owner": "-", "id": "-", "alias": "-"})
                nl.setdefault("first_broken_at", now)
                # Keep nl["gen"] = the lease generation: a retried reset must account that lease's scopes as its own
                # (overwriting it made a preempted lease's frozen rtb-g<G> scope look foreign -> permanent quarantine).
                nl.update(state="broken", broken_at=now, reason=" ".join(pos[3:])[:300], broken_gen=next_gen(box))
                for key in ("preempt_ticket", "preempt_deadline", "preempted_by", "preempt_at"):
                    nl.pop(key, None)
                write(box, nl)
                history("broken", box, nl.get("owner", "-"), nl.get("prio"))
                tk = (l or {}).get("preempt_ticket")
                if tk and jload(tpath(tk)):
                    t = jload(tpath(tk))
                    if t.get("pending_box") == box:
                        t.pop("pending_box", None)
                        jsave(tpath(tk), t)
                return 0
            tk = (l or {}).get("preempt_ticket")
            rm(lp(box))
            history("release", box, (l or {}).get("owner", "-"), (l or {}).get("prio"))
            if tk:
                t = jload(tpath(tk))
                # Revalidate the exact handoff under the shared owner lock. A stale
                # link must never replace an issued/UNKNOWN burst or another grant.
                held_ids = set()
                if t:
                    owner = t.get("owner")
                    for b in members():
                        record = read(b) or {}
                        if record.get("owner") == owner and record.get("state") in HELD_STATES:
                            held_ids.add("pool:" + b)
                    for identity, record in peer_records():
                        if record.get("owner") == owner:
                            held_ids.add(identity)
                    for record in eph_records():
                        if record.get("owner") == owner:
                            held_ids.add((("pool:" if record.get("burst") else "eph:") + record["name"])
                                         if record.get("name") else "res:" + record["resid"])
                    for other in tickets():
                        if other.get("owner") == owner and other.get("pending_box") and other.get("ticket") != tk:
                            held_ids.add("pend:" + other["pending_box"])
                if (t and t.get("pending_box") == box and not t.get("burst") and not t.get("granted")
                        and len(held_ids) < OWNER_CAP and t.get("req") and requester_live(t) and leasable(box)):
                    lid, nalias, gen = grant(box, t["owner"], t["prio"], t.get("ttl", 3600), t["pid"], now,
                                             req=t["req"], claimed=False, extra={'queue_at': t['at']})
                    t.update(granted=box, granted_alias=nalias, granted_gen=gen)
                    t.pop("pending_box", None)
                    jsave(tpath(tk), t)
                    print(f"HANDOFF {box} {nalias} {t['owner']}")
                elif t:
                    if t.get("pending_box") == box:
                        t.pop("pending_box", None)
                    # Retain reservation/grant custody even when the requester died.
                    # Reconciliation, not an obsolete victim release, owns retirement.
                    jsave(tpath(tk), t)
            return 0

        if cmd == "idle-candidates":
            # "<box> <alias> <gen> <idle_s>" for fenced leased leases with no pool command for IDLE_RELEASE_S.
            for b in members():
                l = read(b)
                if l and l.get("state") == "leased" and int(l.get("gen", 0)) > 0:
                    idle = now - last_active(l)
                    if idle >= IDLE_RELEASE_S:
                        print(f"{b} {l['alias']} {l['gen']} {idle}")
            return 0

        if cmd == "expire":
            for b in members():
                l = read(b)
                if not l:
                    continue
                if l.get("state") == "leased" and now > l.get("expires_at", 0):
                    l.update(state="expired", expired_at=now)
                    write(b, l)
                    history("expire", b, l.get("owner", "-"), l.get("prio"))
                if l.get("state") == "expired":
                    print(f"{b} {l['alias']}")
            return 0

        if cmd == "preempt-sweep":
            for b in members():
                l = read(b)
                if l and l.get("state") == "preempting":
                    t = jload(tpath(l["preempt_ticket"])) if re.match(r"^[0-9a-f]{12}$", l.get("preempt_ticket", "")) else None
                    if not t or not pid_alive(t.get("pid")):
                        l["state"] = l.pop("prev_state", "leased")
                        for k in ("preempt_ticket", "preempt_deadline", "preempted_by", "preempt_at"):
                            l.pop(k, None)
                        write(b, l)
                        rm(os.path.join(D, "notices", l["alias"] + ".json"))
                        if t:
                            rm(tpath(l.get("preempt_ticket")))
            for n in os.listdir(os.path.join(D, "queue")):
                if not n.endswith(".json"):
                    continue
                t = jload(os.path.join(D, "queue", n)) or {}
                if t.get("granted") and requester_gone(t):
                    gb = t["granted"]
                    gl = read(gb) if gb in members() else None
                    if grant_matches(t, gl):  # exact grant only; a newer same-owner lease is never deleted
                        rm(lp(gb))
                        history("release", gb, gl.get("owner", "-"), gl.get("prio"))
                    rm(os.path.join(D, "queue", n))
            tickets()
            return 0

        if cmd == "eph-name":
            r = jload(epath(pos[0]))
            if not r:
                return 1
            r["name"] = pos[1]
            jsave(epath(pos[0]), r)
            return 0
        if cmd == "eph-resolve":
            r = jload(epath(pos[0]))
            if not r:
                return 0
            if r.get('burst'):
                return 1  # only the verified fenced burst deletion path may release this capacity
            if pos[1] == "dropped":
                rm(epath(pos[0]))
            else:
                r.update(state="created", pid=0)
                jsave(epath(pos[0]), r)
            return 0
        if cmd == "eph-no-effect":
            # Booting burst whose create never produced a server. The caller must already have a
            # definite provider absence; a live creator or any later state is kept.
            r = jload(epath(pos[0])) if len(pos) > 1 else None
            if not r or not r.get("burst") or r.get("state") != "booting" or r.get("name") != pos[1]:
                return 1
            if pid_alive(r.get("pid")):
                print("EPH_CREATOR_LIVE", file=sys.stderr)
                return 3
            rm(epath(pos[0]))
            print("EPH_NO_EFFECT " + pos[1])
            return 0
        if cmd == "eph-gone":
            for r in eph_records():
                if r.get("name") == pos[0] and not r.get('burst'):
                    rm(epath(r["resid"]))
            return 0
        if cmd == "eph-reconcile":
            live = set(open(pos[0]).read().split())
            for r in eph_records():
                if r.get('burst'):
                    continue  # canonical pending-create reconciliation owns its state, never inventory-only adoption
                if r.get("name") in live:
                    if r.get("state") != "created":
                        r.update(state="created", pid=0)
                        jsave(epath(r["resid"]), {k: v for k, v in r.items() if k != "resid"})
                    continue
                # Not in a FRESH inventory: only a CREATED (positively identified) box is now gone -> dropped. An
                # unresolved create stays consumed capacity regardless of age or creator PID (CTO REVISE v2 P1).
                if r.get("state") == "created":
                    rm(epath(r["resid"]))
            return 0

        if cmd == "add-member":
            box = pos[0]
            lp(box)
            m = members()
            if box not in m:
                if len(pos) > 1:
                    if not pos[1].isdigit():
                        return 2
                    gen = int(pos[1])
                    if gen != read_generation(slot_generation_path(box.split("-")[2])):
                        return 1
                    write_generation(os.path.join(D, box + ".gen"), gen)
                m.append(box)
            _write_members(m)
            return 0
        if cmd == "remove-member":
            l = read(pos[0])
            if l and l.get("state") in ("leased", "preempting", "expired", "releasing"):
                print("REFUSED: " + l["state"])
                return 1
            _write_members([b for b in members() if b != pos[0]])
            rm(lp(pos[0]))
            return 0
        if cmd == "replace-ok":
            # Broken or stuck-rebuilding member may be destroyed and recreated in the same slot.
            # A CTO forensic_hold, a retire, or the containment list stays out. Live pids stay out.
            box = pos[0]
            contained = {x for x in os.environ.get("RTB_CONTAINED", "rtb-pool-06-124705").split(",") if x}
            l = read(box) if box in members() else None
            if not l:
                print("NOT_MEMBER")
                return 1
            if box in contained or l.get("retire") or l.get("forensic_hold"):
                print("KEEP")
                return 2
            # A committed or sealed delete is custody, not a fresh destroy authority.
            if l.get("rebuild_committed") or l.get("delete_custody") or l.get("rebuild_sealed_at"):
                print("SEALED")
                return 4
            if l.get("state") not in ("broken", "rebuilding"):
                print("STATE")
                return 1
            # Owner quarantine (quarantine-leased: state=broken, reason "quarantine: ...") is a deliberate fence. The automatic
            # reap replace loop (RTB_REPLACE_AUTO=1) must not rebuild it back to free once the owner's sessions end
            # (2026-11-30 pool-03 incident); same rule as rebuild-due. Explicit admin pool-replace does not set the env var.
            if os.environ.get("RTB_REPLACE_AUTO") == "1" and l.get("state") == "broken" \
                    and str(l.get("reason", "")).startswith("quarantine"):
                print("QUARANTINED")
                return 2
            for key in ("pid", "reset_pid", "rebuild_pid"):
                if pid_alive(l.get(key)):
                    print("LIVE")
                    return 3
            m = re.search(r"-(\d{2})-", box)
            if not m:
                return 1
            print(m.group(1))
            return 0
        if cmd == "rebuild-due":
            for b in members():
                l = read(b)
                # Quarantined for UNACCOUNTED work (processes/units/containers we cannot attribute) is never auto-rebuilt:
                # rebuilding would destroy that work. Admin inspects and runs pool-reset --rebuild.
                if l and not any(r.get('burst') and r.get('name') == b for r in eph_records()) \
                        and l.get("state") == "broken" and now - l.get("first_broken_at", now) > int(pos[0]) \
                        and not str(l.get("reason", "")).startswith("quarantine"):
                    print(b)
            return 0
        if cmd == "members":
            print("\n".join(members()))
            return 0
        if cmd == "list":
            for b in members():
                l = read(b)
                if not l:
                    state = 'free' if leasable(b) else 'reserved'
                    print(f"{b}\t{state}\t-\t-\t-\t-")
                else:
                    left = (l.get("expires_at", now) - now) // 60 if l.get("state") in ("leased", "preempting") else "-"
                    # A live cx43 box lent to a test lease shows as "borrowed (test)"; any other state keeps its exact
                    # name (reap/maintain parse "broken"/"free" from this column).
                    st = "borrowed (test)" if l.get("borrowed_by_test") and l.get("state") == "leased" else l.get("state")
                    print(f"{b}\t{st}\t{l.get('owner')}\t{left}\t{l.get('alias', '-')}\tP{3 - int(l.get('prio', 0)) if l.get('prio') else '-'}")
            for t in tickets():
                print(f"queue:{t['ticket']}\twaiting\t{t['owner']}\t-\t{t.get('pending_box') or '-'}\tP{3 - t['prio'] if t['prio'] else '-'}")
            return 0
        sys.exit(f"unknown command {cmd}")
    finally:
        os.close(fd)
        os.close(_owner_lock)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


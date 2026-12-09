#!/usr/bin/env python3
"""rtb-pool-watch: DETECT and ALERT only (Rajiv D0AMF0XE6TS ts 1796393914.828499). Never releases or rebuilds.

reap calls this once per pool every 10 minutes. It posts ONE deduped alert per box/episode to C0ALZJHGE49 for:
  (a) a pool lease whose owner lane is dead (MoP proxy_wt_reclaim.lane_live is falsy) and whose keepalive is stale;
  (b) a box that is broken / quarantined / custody-held, or a FREE box that does not answer over SSH;
  (c) ONE aggregated queue-wait alert per pool while any lane has waited longer than RTB_WATCH_QUEUE_S (1200s = 20 min) for a
      box, or longer than RTB_WATCH_QUEUE_BLOCKED_S (300s) while a holder is dead/broken (Rajiv C0ALZJHGE49 ts 1796398462.600199;
      storm fix thread 1796714951.598329): count, longest waits, and who holds the boxes (owner live/dead, keepalive age).
      A busy-but-live pool is expected to queue; a short wait never alerts. The queue-wait dedup survives short dips: the
      episode is forgotten only after RTB_WATCH_QUEUE_CLEAR_S (1800s) with no queue-wait finding.
The alert carries the exact PM fix command; PM runs it through the rtb-pool-alert-processing skill.
Same box+kind+state stays silent for 60 minutes; a changed state re-alerts at once; a cleared episode is forgotten.

  rtb-pool-watch.py scan  --dir POOL_DIR --kind test|browser [--unreachable BOX,BOX] [--post]
  rtb-pool-watch.py owner-dead --dir POOL_DIR --box BOX      exit 0 iff the lease owner lane is dead
owner-dead also decides `qa-spec-*` runner-ticket owners (not proxy lanes): DEAD only when no local process carries the
ticket/alias/lease id in argv AND the keepalive is older than RTB_WATCH_KEEPALIVE_S AND a read-only on-box probe says IDLE.
Env: RTB_LANE_LIVE_MODULE (path to proxy_wt_reclaim.py), RTB_PGREP (pgrep stub), RTB_BOX_PROBE (probe stub: `PROBE BOX GEN` prints
     BUSY|IDLE <gen>, exit 1|0), RTB_ALERT_POST (poster; default ~/.claude/scripts/slack-send.sh),
     RTB_WATCH_KEEPALIVE_S (600), RTB_WATCH_QUEUE_S (1200), RTB_WATCH_QUEUE_BLOCKED_S (300), RTB_WATCH_QUEUE_CLEAR_S (1800), RTB_WATCH_REPEAT_S (3600), RTB_WATCH_AUTHORITY_TS (standing authority cited in fix commands).
"""
import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
LANE_LIVE_MODULE = os.environ.get("RTB_LANE_LIVE_MODULE") or os.path.join(
    HOME, ".local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2/proxy_wt_reclaim.py")
SCRIPT = os.path.join(HOME, ".claude/scripts/remote-test-box.sh")
CHANNEL = "C0ALZJHGE49"
# Rajiv: "the watchdog should just post alerts to the dev channel. pm should process it with a skill and fix it."
STANDING_AUTHORITY = os.environ.get("RTB_WATCH_AUTHORITY_TS", "1796393914.828499")
UNREACHABLE_HINTS = ("unreachable", "banner", "rebuild_discovery_unknown", "transport_unknown", "orphaned reset",
                     "fence unreadable", "ssh")


def load_lane_live():
    """Return MoP's lane_live, or None when it cannot be loaded (then dead-owner detection stays silent)."""
    try:
        spec = importlib.util.spec_from_file_location("proxy_wt_reclaim", LANE_LIVE_MODULE)
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, os.path.dirname(LANE_LIVE_MODULE))
        spec.loader.exec_module(mod)
        return mod.lane_live
    except Exception as e:  # never alert on a liveness check we could not run
        print(f"rtb-pool-watch: lane_live unavailable ({type(e).__name__}); dead-owner scan skipped", file=sys.stderr)
        return None


def read_leases(pool_dir):
    try:
        members = open(os.path.join(pool_dir, "members")).read().split()
    except OSError:
        return []
    out = []
    for b in members:
        try:
            out.append((b, json.load(open(os.path.join(pool_dir, b + ".lease")))))
        except (OSError, ValueError):
            out.append((b, None))
    return out


def keepalive_age(l, now):
    stamps = [float(l[k]) for k in ("last_keepalive", "last_cmd", "leased_at") if l.get(k)]
    return int(now - max(stamps)) if stamps else None


def orphan_busy_finding(b, l, now, lane_live):
    """Expired lease + dead controller pid + stale keepalive + busy box: PM must stop the job before `down`."""
    try:
        gen_i = int(l.get("gen"))
    except (TypeError, ValueError):
        return None
    try:
        pid_i = int(l.get("pid"))
    except (TypeError, ValueError):
        return None
    try:
        os.kill(pid_i, 0)
        return None
    except OSError:
        pass
    exp = l.get("expired_at") or l.get("expires_at")
    keep = l.get("last_keepalive")
    try:
        if not exp or not keep:
            return None
        if now - int(exp) < 1800:
            return None
        if now - int(keep) < 1800:
            return None
        age = now - int(keep)
    except (TypeError, ValueError):
        return None
    owner = str(l.get("owner", ""))
    if lane_live and lane_live(owner):
        return None
    if box_probe(b, gen_i) != "BUSY":
        return None
    return dict(key=f"{b}.orphan_busy", box=b, state="expired", kind="orphan_busy", alias=str(l.get("alias", "-")),
                owner=owner, age=f"{age // 60}m",
                reason="expired lease, dead controller, stale keepalive, box BUSY with an on-box job",
                fix=f"{SCRIPT} job-stop-orphan {b} {gen_i}; then {SCRIPT} down {l.get('alias', '-')}")


def findings(pool_dir, kind, unreachable, now, lane_live):
    keep_s = int(os.environ.get("RTB_WATCH_KEEPALIVE_S", "600"))
    out = []
    for b, l in read_leases(pool_dir):
        if l is None:
            if b in unreachable:
                out.append(dict(key=f"{b}.free_unreachable", box=b, state="free", kind="free_unreachable", alias="-",
                                owner="-", age="-", reason="free box does not answer over SSH",
                                fix=f"diagnose only: hcloud server describe {b}; the next failed grant quarantines it and re-alerts with a rebuild command"))
            continue
        st, alias, owner = l.get("state"), l.get("alias", "-"), str(l.get("owner", "-"))
        reason = str(l.get("custody_hold") or l.get("reason") or "")[:160]
        if l.get("forensic_hold") or l.get("retire"):
            continue
        if st == "expired" and lane_live:
            orphan = orphan_busy_finding(b, l, now, lane_live)
            if orphan:
                out.append(orphan)
                continue
        if st in ("leased", "expired") and lane_live and owner.startswith("proxy-"):
            age = keepalive_age(l, now)
            if age is not None and age > keep_s and not lane_live(owner):
                out.append(dict(key=f"{b}.dead_owner", box=b, state=st, kind="dead_owner", alias=alias, owner=owner,
                                age=f"{age // 60}m", reason="owner lane has no process or tmux window and keepalive is stale",
                                fix=f"{SCRIPT} down {alias}"))
        elif st == "broken" or (st == "rebuilding" and l.get("rebuild_sealed_at")):
            since = l.get("first_broken_at") or l.get("broken_at") or l.get("rebuild_sealed_at") or l.get("rebuild_at")
            age = f"{int((now - float(since)) // 60)}m" if since else "?"
            hint = any(h in reason.lower() for h in UNREACHABLE_HINTS)
            if l.get("delete_custody") or l.get("rebuild_committed"):
                # A provider action may have been issued: never a second one. Only the reconcile path applies.
                fix = (f"{SCRIPT} pool-recover-rebuild {b} {l.get('rebuild_gen')} <REFUSED_RETRY_GEN> <PROVIDER_ACTION_ID> --dry-run"
                       f" (custody retained; skill rtb-pool-alert-processing, never a second rebuild)")
            elif kind == "test" and hint:
                fix = (f"{SCRIPT} pool-rebuild-unreachable {b} {STANDING_AUTHORITY}"
                       f" (refuses a live owner, a busy provider or a held box)")
            else:
                fix = f"{SCRIPT} pool-reset {b}"
            out.append(dict(key=f"{b}.broken", box=b, state=st, kind="broken", alias=alias, owner=owner, age=age,
                            reason=reason or "broken without reason", fix=fix))
    return out


def read_queue(pool_dir, now):
    """Waiting tickets (ungranted, still refreshed within the lease script's 180s staleness window), oldest first.
    Read-only: the lease script, not the watchdog, removes dead tickets."""
    qdir = os.path.join(pool_dir, "queue")
    out = []
    try:
        names = sorted(os.listdir(qdir))
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            t = json.load(open(os.path.join(qdir, n)))
            at = int(t["at"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if t.get("granted") or now - int(t.get("seen", at)) > 180:
            continue
        out.append(dict(owner=str(t.get("owner", "?")), prio=int(t.get("prio", 0) or 0), waited=max(0, now - at)))
    return sorted(out, key=lambda x: -x["waited"])


def queue_finding(pool_dir, kind, now, lane_live):
    """One finding for the whole pool, or None. A lane waiting longer than RTB_WATCH_QUEUE_S (20 min) always alerts; a wait
    longer than RTB_WATCH_QUEUE_BLOCKED_S (5 min) alerts only while a holder is dead or a box is broken: a live, busy pool
    is expected to queue (alert storm 2026-12-08, Rajiv C0ALZJHGE49 thread 1796714951.598329)."""
    limit = int(os.environ.get("RTB_WATCH_QUEUE_S", "1200"))
    blocked_limit = min(limit, int(os.environ.get("RTB_WATCH_QUEUE_BLOCKED_S", "300")))
    keep_s = int(os.environ.get("RTB_WATCH_KEEPALIVE_S", "600"))
    queue = read_queue(pool_dir, now)
    if not any(t["waited"] > blocked_limit for t in queue):
        return None
    holders, blocked = [], False
    for b, l in read_leases(pool_dir):
        if not l or l.get("state") not in ("leased", "expired", "releasing", "broken", "rebuilding"):
            continue
        owner = str(l.get("owner", "-"))
        age = keepalive_age(l, now)
        if l.get("state") == "leased" and lane_live and owner.startswith("proxy-"):
            alive = bool(lane_live(owner))
            who = "owner live" if alive else "owner DEAD"
            # A dead lane whose keepalive is still fresh has a real detached run: that is not a blocked pool.
            blocked = blocked or (not alive and (age is None or age > keep_s))
        else:
            who = l.get("state")
            blocked = blocked or who in ("broken", "rebuilding")
        holders.append(f"{owner} ({who}, active {'?' if age is None else str(age // 60) + 'm'} ago)")
    eff = blocked_limit if blocked else limit
    waiting = [t for t in queue if t["waited"] > eff]
    if not waiting:
        return None
    longest = ", ".join(f"{t['owner']} {t['waited'] // 60}m" for t in waiting[:5])
    more = f" +{len(waiting) - 5} more" if len(waiting) > 5 else ""
    why = "a holder is dead/broken" if blocked else "no dead/broken holder"
    reason = (f"{len(waiting)} lane(s) waiting >{eff // 60}m ({why}), longest: {longest}{more}; "
              f"holders: {'; '.join(holders[:8]) or 'none (no box free for another reason)'}")
    return dict(key=f"{os.path.basename(os.path.normpath(pool_dir))}.queue_wait", box="-", state="queued", kind="queue_wait",
                alias="-", owner="-", age=f"{waiting[0]['waited'] // 60}m", reason=reason,
                fix="read only: a dead-owner holder with a live run is a real run (see its keepalive and on-box job), release only after "
                    f"`rtb-pool-watch.py owner-dead` and the box probe show no live run; `{SCRIPT} queue` lists the tickets")


def text_for(f, kind):
    head = {"dead_owner": "dead-owner lease", "broken": "broken/quarantined box",
            "free_unreachable": "free box unreachable", "queue_wait": "queue wait",
            "orphan_busy": "expired lease with live on-box job"}[f["kind"]]
    return (f"RTB watchdog: {head} box={f['box']} pool={kind} state={f['state']} alias={f['alias']} owner={f['owner']} "
            f"age={f['age']} reason={f['reason']}\nPM fix: {f['fix']}\nSkill: rtb-pool-alert-processing (reap only alerts; it never fixes)")


def post(text, poster):
    env = dict(os.environ, SLACK_SEND_AS="alerts")
    r = subprocess.run([poster, "-c", CHANNEL, text], env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print(f"rtb-pool-watch: alert not delivered rc={r.returncode} {r.stderr.strip()[:160]}", file=sys.stderr)
    return r.returncode == 0


def write_state(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def scan(args):
    now = int(os.environ.get("RTB_WATCH_NOW") or time.time())
    repeat = int(os.environ.get("RTB_WATCH_REPEAT_S", "3600"))
    state_dir = os.path.join(args.dir, "watch-alerts")
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    poster = os.environ.get("RTB_ALERT_POST") or os.path.join(HOME, ".claude/scripts/slack-send.sh")
    unreachable = {x for x in (args.unreachable or "").split(",") if x}
    lane_live = load_lane_live()
    fs = findings(args.dir, args.kind, unreachable, now, lane_live)
    qf = queue_finding(args.dir, args.kind, now, lane_live)
    if qf:
        fs.append(qf)
    live_keys = set()
    for f in fs:
        live_keys.add(f["key"])
        path = os.path.join(state_dir, f["key"] + ".json")
        sig = f"{f['state']}|{f['alias']}"
        try:
            prev = json.load(open(path))
        except (OSError, ValueError):
            prev = {}
        if prev.pop("gone_at", None):  # a queue-wait episode that dipped and came back is the same episode
            write_state(path, prev)
        if prev.get("sig") == sig and now - int(prev.get("at", 0)) < repeat:
            continue
        print(f"ALERT {f['key']} {sig}")
        if args.post and post(text_for(f, args.kind), poster):
            write_state(path, {"sig": sig, "at": now})
    # An episode that ended is forgotten, so a recurrence alerts again. A queue-wait episode that only dipped below its
    # threshold is kept for RTB_WATCH_QUEUE_CLEAR_S, so every short dip no longer resets the dedup (storm 2026-12-08).
    clear_s = int(os.environ.get("RTB_WATCH_QUEUE_CLEAR_S", "1800"))
    for name in os.listdir(state_dir):
        if not name.endswith(".json") or name[:-5] in live_keys:
            continue
        path = os.path.join(state_dir, name)
        if name.endswith(".queue_wait.json"):
            try:
                prev = json.load(open(path))
            except (OSError, ValueError):
                prev = {}
            if not prev.get("gone_at"):
                write_state(path, dict(prev, gone_at=now))
                continue
            if now - int(prev["gone_at"]) < clear_s:
                continue
        os.unlink(path)
    return 0


def local_ticket_procs(l, owner):
    """pgrep -f for the owner ticket, lease alias and lease id (the runtime/run-file processes carry them in argv).
    Returns (count, None) or (None, why) when the check could not run: an unrunnable check is never 'no process'."""
    pgrep = os.environ.get("RTB_PGREP") or "pgrep"
    found = set()
    for tok in {owner, str(l.get("alias") or ""), str(l.get("id") or "")} - {""}:
        try:
            r = subprocess.run([pgrep, "-f", "--", re.escape(tok)], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            return None, f"pgrep unavailable ({type(e).__name__})"
        if r.returncode == 0:
            found.update(x for x in r.stdout.split() if x.isdigit() and int(x) != os.getpid())
        elif r.returncode != 1:
            return None, f"pgrep rc={r.returncode}"
    return len(found), None


def box_probe(box, gen):
    """Read-only on-box job probe (remote-test-box.sh job-busy): 'IDLE' | 'BUSY' | 'UNKNOWN'."""
    probe = shlex.split(os.environ.get("RTB_BOX_PROBE") or f"{SCRIPT} job-busy")
    try:
        r = subprocess.run(probe + [box, str(gen)], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN"
    first = (r.stdout.split() or [""])[0]
    if r.returncode == 0 and first == "IDLE":
        return "IDLE"
    if r.returncode == 1 and first == "BUSY":
        tokens = r.stdout.split()
        box_gens = [t for t in tokens if t.startswith("box_gen=")]
        lease_gens = [t for t in tokens if t.startswith("lease_gen=")]
        if (tokens.count("orphan_dev_server") == 1 and box_gens == [f"box_gen={gen}"]
                and lease_gens == [f"lease_gen={gen}"]):
            return "ORPHAN_DEV_SERVER"
        return "BUSY"
    return "UNKNOWN"


def qa_spec_owner_dead(l, owner, box):
    """qa-spec-* runner tickets are not proxy lanes, so lane_live cannot judge them. DEAD needs all three proofs."""
    n, why = local_ticket_procs(l, owner)
    if n is None:
        print(f"UNKNOWN {owner} {why}")
        return 2
    if n:
        print(f"LIVE {owner} {n} local process(es) carry the ticket or lease id")
        return 1
    age = keepalive_age(l, int(os.environ.get("RTB_WATCH_NOW") or time.time()))
    keep_s = int(os.environ.get("RTB_WATCH_KEEPALIVE_S", "600"))
    if age is None:
        print(f"UNKNOWN {owner} no keepalive timestamp")
        return 2
    if age <= keep_s:
        print(f"LIVE {owner} keepalive_age_s={age} fresh (<= {keep_s}s)")
        return 1
    gen = l.get("gen")
    if not str(gen).isdigit():
        print(f"UNKNOWN {owner} lease has no numeric gen for the box probe")
        return 2
    seen = box_probe(box, gen)
    if seen == "BUSY":
        print(f"LIVE {owner} on-box job still running (box probe BUSY)")
        return 1
    if seen == "ORPHAN_DEV_SERVER":
        if age <= 600:
            print(f"LIVE {owner} keepalive_age_s={age} is not older than 10 minutes")
            return 1
        print(f"DEAD {owner} local_procs=0 keepalive_age_s={age} orphan_dev_server")
        return 0
    if seen != "IDLE":
        print(f"UNKNOWN {owner} box probe unavailable")
        return 2
    print(f"DEAD {owner} local_procs=0 keepalive_age_s={age} box_probe=IDLE no_live_run_keepalive_stale")
    return 0


def owner_dead(args):
    l = dict(read_leases(args.dir)).get(args.box)
    if not l:
        print("UNKNOWN no lease record")
        return 2
    owner = str(l.get("owner", ""))
    if owner.startswith("qa-spec-"):
        return qa_spec_owner_dead(l, owner, args.box)
    lane_live = load_lane_live()
    if lane_live is None:
        print("UNKNOWN lane_live unavailable")
        return 2
    if not owner.startswith("proxy-"):
        print(f"UNKNOWN owner {owner} is not a proxy lane")
        return 2
    why = lane_live(owner)
    if why:
        print(f"LIVE {owner} {why}")
        return 1
    # A dead lane's detached run keeps the lease keepalive fresh (the keepalive needs an on-box job proof), so a fresh
    # keepalive means a REAL run is executing: do not `down` it. Exit 0 stays "owner dead" for existing callers.
    age = keepalive_age(l, int(os.environ.get("RTB_WATCH_NOW") or time.time()))
    keep_s = int(os.environ.get("RTB_WATCH_KEEPALIVE_S", "600"))
    run = "unknown" if age is None else ("LIVE_RUN_keepalive_fresh_do_not_down" if age <= keep_s else "no_live_run_keepalive_stale")
    print(f"DEAD {owner} keepalive_age_s={age} {run}")
    return 0


def main(argv):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--dir", required=True)
    s.add_argument("--kind", required=True, choices=("test", "browser"))
    s.add_argument("--unreachable", default="")
    s.add_argument("--post", action="store_true")
    o = sub.add_parser("owner-dead")
    o.add_argument("--dir", required=True)
    o.add_argument("--box", required=True)
    a = ap.parse_args(argv)
    return scan(a) if a.cmd == "scan" else owner_dead(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

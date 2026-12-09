#!/usr/bin/env python3
"""rtb-pool-watch (alert-only watchdog) and begin-unreachable-rebuild (PM-run admin path), stubbed provider/ssh/lane_live.

Rajiv D0AMF0XE6TS ts 1796393914.828499: reap only ALERTS; PM fixes. Nothing here may mutate a lease from the watcher.
Run from a temp copy:  d=$(mktemp -d); cp ~/.claude/scripts/{rtb-pool-watch.py,rtb-pool-lease.py} $d; cp ...test $d/tests/
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPTS = Path(os.environ.get("RTB_TEST_SCRIPTS") or Path(__file__).resolve().parents[1])
NOW = 1_800_000_000
AUTH = "1796393431.363999"
TBOX = "rtb-tpool-03-043721"
ALIAS = "rtbl-4d4917ae6e326f9b-182607"

LANE_STUB = """
LIVE = {"proxy-live-lane"}
def lane_live(lane, own_pane=None):
    return "tmux window" if lane in LIVE else ""
"""
POSTER = """#!/bin/bash
printf '\\036%s' "$*" >> "$RTB_POST_LOG"
"""


def lease_rec(**kw):
    rec = {"state": "leased", "owner": "proxy-dead-lane", "alias": ALIAS, "gen": 1941,
           "leased_at": NOW - 7200, "last_keepalive": NOW - 3600, "expires_at": NOW + 3600}
    rec.update(kw)
    return rec


class Pool:
    def __init__(self, root, boxes):
        self.dir = Path(root) / "pool-cx33"
        self.dir.mkdir()
        (self.dir / "members").write_text("\n".join(boxes) + "\n")
        (Path(root) / "lane_stub").mkdir()
        (Path(root) / "lane_stub" / "proxy_wt_reclaim.py").write_text(LANE_STUB)
        poster = Path(root) / "poster.sh"
        poster.write_text(POSTER)
        poster.chmod(0o755)
        self.log = Path(root) / "posts.log"
        self.env = dict(os.environ, RTB_LANE_LIVE_MODULE=str(Path(root) / "lane_stub/proxy_wt_reclaim.py"),
                        RTB_ALERT_POST=str(poster), RTB_POST_LOG=str(self.log), RTB_WATCH_NOW=str(NOW))

    def put(self, box, rec):
        (self.dir / (box + ".lease")).write_text(json.dumps(rec))

    def scan(self, kind="test", unreachable="", now=NOW):
        env = dict(self.env, RTB_WATCH_NOW=str(now))
        cmd = [sys.executable, "-I", str(SCRIPTS / "rtb-pool-watch.py"), "scan", "--dir", str(self.dir),
               "--kind", kind, "--post"] + (["--unreachable", unreachable] if unreachable else [])
        r = subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=60)
        self.last = r
        return r

    def posts(self):
        return [x for x in self.log.read_text().split("\x1e") if x] if self.log.exists() else []

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.dir.iterdir() if p.is_file() and p.name.endswith(".lease")}


class Watch(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def pool(self, rec, box=TBOX):
        p = Pool(self.td.name, [box])
        if rec is not None:
            p.put(box, rec)
        return p

    def test_dead_owner_stale_keepalive_alerts_once_with_down_command_and_changes_nothing(self):
        p = self.pool(lease_rec())
        before = p.snapshot()
        p.scan()
        self.assertEqual(len(p.posts()), 1)
        post = p.posts()[0]
        for needle in (TBOX, ALIAS, "proxy-dead-lane", "dead-owner", f"remote-test-box.sh down {ALIAS}", "-c C0ALZJHGE49"):
            self.assertIn(needle, post)
        self.assertEqual(p.snapshot(), before, "alert-only: the lease must be untouched")

    def test_live_owner_and_fresh_keepalive_stay_silent(self):
        p = self.pool(lease_rec(owner="proxy-live-lane"))
        p.scan()
        self.assertEqual(p.posts(), [], "live owner lane must never alert")
        p2 = Pool(tempfile.mkdtemp(dir=self.td.name), [TBOX])
        p2.put(TBOX, lease_rec(last_keepalive=NOW - 120))
        p2.scan()
        self.assertEqual(p2.posts(), [], "keepalive under 10 min must never alert")

    def test_dedupe_60_minutes_then_realert_and_state_change_realerts(self):
        p = self.pool(lease_rec())
        p.scan()
        p.scan(now=NOW + 600)
        p.scan(now=NOW + 3500)
        self.assertEqual(len(p.posts()), 1)
        p.scan(now=NOW + 3700)
        self.assertEqual(len(p.posts()), 2, "unchanged state re-alerts after 60 minutes")
        p.put(TBOX, lease_rec(state="expired"))
        p.scan(now=NOW + 3800)
        self.assertEqual(len(p.posts()), 3, "a changed state alerts at once")

    def test_cleared_episode_is_forgotten_so_a_recurrence_alerts(self):
        p = self.pool(lease_rec())
        p.scan()
        p.put(TBOX, lease_rec(owner="proxy-live-lane"))
        p.scan(now=NOW + 60)
        p.put(TBOX, lease_rec())
        p.scan(now=NOW + 120)
        self.assertEqual(len(p.posts()), 2)

    def test_failed_delivery_is_retried_next_run(self):
        p = self.pool(lease_rec())
        p.env["RTB_ALERT_POST"] = "/usr/bin/false"
        p.scan()
        p.env["RTB_ALERT_POST"] = str(Path(self.td.name) / "poster.sh")
        p.scan(now=NOW + 60)
        self.assertEqual(len(p.posts()), 1, "an undelivered alert is not marked as sent")

    def test_broken_unreachable_box_alerts_with_rebuild_command_for_test_pool_only(self):
        rec = {"state": "broken", "owner": "proxy-dead-lane", "alias": ALIAS, "gen": 1941,
               "reason": "REBUILD_DISCOVERY_UNKNOWN ssh banner timeout", "broken_at": NOW - 5400}
        p = self.pool(rec)
        p.scan()
        self.assertEqual(len(p.posts()), 1)
        self.assertIn(f"pool-rebuild-unreachable {TBOX} 1796393914.828499", p.posts()[0])
        self.assertIn("age=90m", p.posts()[0])
        b = Pool(tempfile.mkdtemp(dir=self.td.name), ["rtb-pool-01-010101"])
        b.put("rtb-pool-01-010101", rec)
        b.scan(kind="browser")
        self.assertIn("pool-reset rtb-pool-01-010101", b.posts()[0])
        self.assertNotIn("pool-rebuild-unreachable", b.posts()[0])

    def test_free_box_unreachable_over_ssh_alerts_and_reachable_free_box_does_not(self):
        p = self.pool(None)
        p.scan(unreachable=TBOX)
        self.assertEqual(len(p.posts()), 1)
        self.assertIn("free box unreachable", p.posts()[0])
        q = Pool(tempfile.mkdtemp(dir=self.td.name), [TBOX])
        q.scan()
        self.assertEqual(q.posts(), [])

    def test_missing_lane_live_module_never_alerts_dead_owner(self):
        p = self.pool(lease_rec())
        p.env["RTB_LANE_LIVE_MODULE"] = "/nonexistent/proxy_wt_reclaim.py"
        p.scan()
        self.assertEqual(p.posts(), [], "an unrunnable liveness check must not read as 'dead'")

    def test_held_boxes_are_not_alerted_for_release(self):
        p = self.pool(lease_rec(forensic_hold=True))
        p.scan()
        self.assertEqual(p.posts(), [])

    def test_owner_dead_gate_used_by_the_admin_rebuild(self):
        p = self.pool(lease_rec(state="broken"))
        run = lambda: subprocess.run([sys.executable, "-I", str(SCRIPTS / "rtb-pool-watch.py"), "owner-dead", "--dir",
                                      str(p.dir), "--box", TBOX], env=p.env, text=True, capture_output=True)
        self.assertEqual(run().returncode, 0)
        p.put(TBOX, lease_rec(state="broken", owner="proxy-live-lane"))
        r = run()
        self.assertEqual((r.returncode, r.stdout.split()[0]), (1, "LIVE"))
        p.put(TBOX, lease_rec(state="broken", owner="qa-someone"))
        self.assertEqual(run().returncode, 2, "a non-proxy owner is UNKNOWN, never dead")


QA_OWNER = "qa-spec-s5-7b186b4a-39527"
QA_ID = "4dbd8fa6bbb6c629"
QA_ALIAS = "rtbl-4dbd8fa6bbb6c629-114653"
BBOX = "rtb-pool-03-102017"
PGREP_STUB = """#!/bin/bash
# stub pgrep -f -- <regex>: tokens in $STUB_ALIVE (space separated) are "running"; $STUB_PGREP_RC forces an error rc.
[ -n "${STUB_PGREP_RC:-}" ] && exit "$STUB_PGREP_RC"
pat="${3//\\\\/}"
for t in $STUB_ALIVE; do [ "$t" = "$pat" ] && { echo 424242; exit 0; }; done
exit 1
"""
PROBE_STUB = """#!/bin/bash
echo "$*" >> "$STUB_PROBE_LOG"
[ -n "${STUB_PROBE_OUT:-}" ] && echo "$STUB_PROBE_OUT"
exit "${STUB_PROBE_RC:-0}"
"""


class QaSpecOwnerDead(unittest.TestCase):
    """owner-dead for qa-spec-* runner tickets: no local argv carrier AND stale keepalive AND on-box probe IDLE."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.p = Pool(self.td.name, [BBOX])
        self.pgrep = Path(self.td.name) / "pgrep"
        self.pgrep.write_text(PGREP_STUB)
        self.pgrep.chmod(0o755)
        self.probe = Path(self.td.name) / "probe"
        self.probe.write_text(PROBE_STUB)
        self.probe.chmod(0o755)
        self.plog = Path(self.td.name) / "probe.log"
        self.p.env.update(RTB_PGREP=str(self.pgrep), RTB_BOX_PROBE=str(self.probe), STUB_PROBE_LOG=str(self.plog),
                          STUB_ALIVE="", STUB_PROBE_OUT="IDLE 1246", STUB_PROBE_RC="0")
        self.put()

    def put(self, **kw):
        rec = dict(state="expired", owner=QA_OWNER, id=QA_ID, alias=QA_ALIAS, gen=1246, leased_at=NOW - 25000,
                   last_cmd=NOW - 23000, last_keepalive=NOW - 23289)
        rec.update(kw)
        self.p.put(BBOX, rec)

    def run_od(self):
        before = self.p.snapshot()
        r = subprocess.run([sys.executable, "-I", str(SCRIPTS / "rtb-pool-watch.py"), "owner-dead", "--dir", str(self.p.dir),
                            "--box", BBOX], env=self.p.env, text=True, capture_output=True)
        self.assertEqual(self.p.snapshot(), before, "owner-dead never writes the lease")
        return r

    def probes(self):
        return self.plog.read_text().splitlines() if self.plog.exists() else []

    def test_dead_ticket_stale_keepalive_idle_box_is_dead_rc0_without_do_not_down_tokens(self):
        r = self.run_od()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("DEAD "))
        self.assertNotIn("do_not_down", r.stdout)
        self.assertNotIn("LIVE_RUN", r.stdout)
        self.assertEqual(self.probes(), [f"{BBOX} 1246"], "probe called once with the box and its lease gen")

    def test_live_argv_carrying_ticket_or_lease_id_is_live_rc1_and_never_probes(self):
        for tok in (QA_OWNER, QA_ALIAS, QA_ID):
            with self.subTest(token=tok):
                self.p.env["STUB_ALIVE"] = tok
                r = self.run_od()
                self.assertEqual((r.returncode, r.stdout.split()[0]), (1, "LIVE"), r.stdout)
        self.assertEqual(self.probes(), [])

    def test_fresh_keepalive_is_live_even_with_no_process(self):
        self.put(last_keepalive=NOW - 120, last_cmd=NOW - 60)
        r = self.run_od()
        self.assertEqual((r.returncode, r.stdout.split()[0]), (1, "LIVE"))
        self.assertEqual(self.probes(), [])

    def test_busy_box_is_live(self):
        self.p.env.update(STUB_PROBE_OUT="BUSY 1246", STUB_PROBE_RC="1")
        r = self.run_od()
        self.assertEqual((r.returncode, r.stdout.split()[0]), (1, "LIVE"), r.stdout)

    def test_stale_dead_ticket_with_proven_orphan_dev_server_is_dead(self):
        self.p.env.update(STUB_PROBE_OUT="BUSY 1 box_gen=1246 orphan_dev_server lease_gen=1246", STUB_PROBE_RC="1")
        r = self.run_od()
        self.assertEqual((r.returncode, r.stdout.split()[0]), (0, "DEAD"), r.stdout)
        self.assertIn("orphan_dev_server", r.stdout)
        self.put(last_keepalive=NOW - 120, last_cmd=NOW - 60)
        self.assertEqual(self.run_od().returncode, 1)
        self.p.env['RTB_WATCH_KEEPALIVE_S'] = '10'
        self.put(last_keepalive=NOW - 600, last_cmd=NOW - 601)
        self.assertEqual(self.run_od().returncode, 1)

    def test_unusable_probe_or_pgrep_is_unknown_never_dead(self):
        for env in (dict(STUB_PROBE_OUT="", STUB_PROBE_RC="3"), dict(STUB_PROBE_OUT="IDLE 1246", STUB_PROBE_RC="1"),
                    dict(STUB_PROBE_OUT="garbage", STUB_PROBE_RC="0"), dict(RTB_BOX_PROBE="/nonexistent/probe"),
                    dict(STUB_PGREP_RC="2"), dict(RTB_PGREP="/nonexistent/pgrep")):
            with self.subTest(env=env):
                self.p.env.update(env)
                r = self.run_od()
                self.assertEqual((r.returncode, r.stdout.split()[0]), (2, "UNKNOWN"), r.stdout)
                self.p.env.update(STUB_PROBE_OUT="IDLE 1246", STUB_PROBE_RC="0", STUB_PGREP_RC="", RTB_PGREP=str(self.pgrep),
                                  RTB_BOX_PROBE=str(self.probe))

    def test_lease_without_gen_or_keepalive_stamp_is_unknown(self):
        self.put(gen=None)
        self.assertEqual(self.run_od().returncode, 2)
        self.p.put(BBOX, {"state": "expired", "owner": QA_OWNER, "id": QA_ID, "alias": QA_ALIAS, "gen": 1})
        self.assertEqual(self.run_od().returncode, 2)

    def test_other_non_proxy_owner_stays_unknown(self):
        self.put(owner="pm-someone-1")
        r = self.run_od()
        self.assertEqual((r.returncode, r.stdout.split()[0]), (2, "UNKNOWN"))


def load_lease(pool_dir, state):
    os.environ["RTB_POOL_DIR"] = str(pool_dir)
    os.environ["RTB_STATE"] = str(state)
    spec = importlib.util.spec_from_file_location("rtb_pool_lease_under_test", SCRIPTS / "rtb-pool-lease.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class UnreachableRebuild(unittest.TestCase):
    """The ledger claim that precedes any provider action for an unreachable disposable box."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.pool = Pool(self.td.name, [TBOX])
        (self.pool.dir / "slot-03.force-replace.gen").write_text("1965")
        self.mod = load_lease(self.pool.dir, self.td.name)
        self.mod.provider_quiet = lambda box, pid: (True, "type=cx33 role=remote-test-tpool locked=False running_actions=0")
        self.pool.put(TBOX, lease_rec(state="broken", reason="REBUILD_DISCOVERY_UNKNOWN ssh banner timeout"))

    def claim(self, auth=AUTH, pid="4242", lg="1941", alias=ALIAS):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = self.mod.main(["begin-unreachable-rebuild", TBOX, alias, pid, "987654", lg, auth])
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue().strip(), err.getvalue()

    def lease(self):
        return json.loads((self.pool.dir / (TBOX + ".lease")).read_text())

    def test_claim_bumps_generation_forward_pins_custody_and_writes_audit_row(self):
        rc, out, err = self.claim()
        self.assertEqual(rc, 0, err)
        rg = int(out)
        self.assertGreater(rg, 1965, "generation only moves forward")
        l = self.lease()
        self.assertEqual((l["state"], l["rebuild_gen"], l["delete_custody"]["action"]), ("rebuilding", rg, "rebuild"))
        self.assertEqual(l["delete_custody"]["provider_id"], 987654)
        audit = [json.loads(x) for x in (self.pool.dir / "custody-audit.jsonl").read_text().splitlines()]
        self.assertEqual((audit[-1]["event"], audit[-1]["authority_ts"], audit[-1]["box"]), ("unreachable_rebuild", AUTH, TBOX))
        self.assertGreaterEqual(self.mod.read_generation(self.mod.slot_generation_path("03")), rg)

    def test_refuses_in_flight_provider_action_and_leaves_lease_untouched(self):
        self.mod.provider_quiet = lambda box, pid: (False, "in-flight provider action: 77:rebuild_server")
        before = (self.pool.dir / (TBOX + ".lease")).read_bytes()
        rc, _, err = self.claim()
        self.assertNotEqual(rc, 0)
        self.assertIn("in-flight provider action", err)
        self.assertEqual((self.pool.dir / (TBOX + ".lease")).read_bytes(), before)

    def test_refuses_live_pid_wrong_state_hold_custody_bad_authority_and_wrong_identity(self):
        before = (self.pool.dir / (TBOX + ".lease")).read_bytes()
        self.assertNotEqual(self.claim(auth="not-a-ts")[0], 0)
        self.assertNotEqual(self.claim(alias="rtbl-0000000000000000-000000")[0], 0)
        self.assertNotEqual(self.claim(lg="1")[0], 0)
        for patch in ({"state": "leased"}, {"state": "free"}, {"forensic_hold": True}, {"retire": True},
                      {"delete_custody": {"action": "delete"}}, {"rebuild_committed": 1}):
            with self.subTest(patch=patch):
                self.pool.put(TBOX, lease_rec(**{"state": "broken", **patch}))
                self.assertNotEqual(self.claim()[0], 0)
        self.pool.put(TBOX, lease_rec(state="broken", pid=os.getpid()))
        rc, _, err = self.claim()
        self.assertNotEqual(rc, 0)
        self.assertIn("live pid", err)
        (self.pool.dir / (TBOX + ".lease")).write_bytes(before)
        self.assertEqual(self.claim()[0], 0, "the untouched broken lease is claimable")

    def test_refuses_the_browser_ledger(self):
        browser = Path(self.td.name) / "pool"
        browser.mkdir()
        (browser / "members").write_text("rtb-pool-01-010101\n")
        (browser / "rtb-pool-01-010101.lease").write_text(json.dumps(lease_rec(state="broken")))
        mod = load_lease(browser, self.td.name)
        mod.provider_quiet = lambda box, pid: (True, "ok")
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            try:
                rc = mod.main(["begin-unreachable-rebuild", "rtb-pool-01-010101", ALIAS, "1", "9", "1941", AUTH])
            except SystemExit as e:
                rc = e.code
        self.assertNotEqual(rc, 0)

    def test_second_claim_is_refused_once_custody_is_pinned(self):
        self.assertEqual(self.claim()[0], 0)
        self.assertNotEqual(self.claim()[0], 0, "no second rebuild action on a pinned custody")


WRAPPER = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("real_lease", os.environ["RTB_REAL_LEASE"])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
q = os.environ.get("RTB_TEST_QUIET", "ok")
m.provider_quiet = (lambda box, pid: (True, "type=cx33 locked=False running_actions=0")) if q == "ok" else (lambda box, pid: (False, "in-flight provider action: 77:rebuild_server"))
sys.exit(m.main(sys.argv[1:]))
"""

HARNESS = r"""
source "$RTB_STATE/functions.sh"
hc() {
  printf 'hc %s\n' "$*" >>"$RTB_STATE/calls"
  case "$1 $2" in
    'server describe') printf '{"id":987654,"name":"%s","server_type":{"name":"cx33"},"labels":{"role":"remote-test-tpool","pool_slot":"03"}}\n' "$BOX";;
    'server rebuild') [ "${RTB_TEST_REBUILD_FAIL:-0}" = 0 ];;
    'server disable-protection'|'server enable-protection') :;;
    *) return 97;;
  esac
}
pool_image() { printf '123\n'; }
mux_close() { :; }
pool_verify_rebuild() { printf 'verify %s %s %s %s\n' "$@" >>"$RTB_STATE/calls"; }
sleep() { :; }
BASELINE_MANIFEST="$POOL_DIR/baseline.manifest"
POOL_KIND=test; POOL_PREFIX=rtb-tpool
pool_rebuild_unreachable "$BOX" "$AUTH"
"""


class ShellPath(unittest.TestCase):
    def run_cmd(self, rec, quiet="ok", rebuild_fail="0"):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        pool = Pool(td.name, [TBOX])
        pool.put(TBOX, rec)
        (pool.dir / "baseline.manifest").write_text("fixture\n")
        (Path(td.name) / "wrapper.py").write_text(WRAPPER)
        source = (SCRIPTS / "remote-test-box.sh").read_text().split('sub="${1:-}"; shift || true')[0]
        source = source.replace("\nmain() {\n", "\n", 1)
        (Path(td.name) / "functions.sh").write_text(source)
        env = dict(pool.env, HOME=td.name, RTB_STATE=td.name, BOX=TBOX, AUTH=AUTH, RTB_POOL_KIND="test",
                   RTB_POOL_DIR=str(pool.dir), POOL_DIR=str(pool.dir), RTB_POOL_SIZE="3",
                   RTB_LEASE_PY=str(Path(td.name) / "wrapper.py"), RTB_REAL_LEASE=str(SCRIPTS / "rtb-pool-lease.py"),
                   RTB_WATCH_PY=str(SCRIPTS / "rtb-pool-watch.py"), RTB_TEST_QUIET=quiet, RTB_TEST_REBUILD_FAIL=rebuild_fail)
        r = subprocess.run(["bash", "-c", HARNESS], env=env, text=True, capture_output=True, timeout=60)
        calls = (Path(td.name) / "calls").read_text() if (Path(td.name) / "calls").exists() else ""
        return r, calls, pool

    def broken(self, **kw):
        return lease_rec(state="broken", reason="REBUILD_DISCOVERY_UNKNOWN banner timeout", **kw)

    def test_happy_path_rebuilds_same_id_in_place_verifies_and_never_deletes(self):
        r, calls, _ = self.run_cmd(self.broken())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("hc server rebuild 987654 --image 123", calls)
        self.assertIn("verify " + TBOX + " " + ALIAS, calls)
        self.assertNotIn("server delete", calls)
        self.assertLess(calls.index("disable-protection"), calls.index("server rebuild"))

    def test_live_owner_in_flight_provider_action_and_held_box_make_no_provider_mutation(self):
        for name, rec, quiet in (("live owner", self.broken(owner="proxy-live-lane"), "ok"),
                                 ("in-flight action", self.broken(), "busy"),
                                 ("forensic hold", self.broken(forensic_hold=True), "ok"),
                                 ("leased state", lease_rec(state="leased"), "ok")):
            with self.subTest(name):
                r, calls, pool = self.run_cmd(rec, quiet=quiet)
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertNotIn("server rebuild", calls)
                self.assertNotIn("server disable-protection", calls)
                self.assertNotIn("server delete", calls)
                self.assertNotEqual(json.loads((pool.dir / (TBOX + ".lease")).read_text()).get("state"), "rebuilding")

    def test_rebuild_action_failure_seals_without_a_second_action_or_delete(self):
        r, calls, pool = self.run_cmd(self.broken(), rebuild_fail="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(calls.count("server rebuild"), 1)
        self.assertNotIn("server delete", calls)
        self.assertNotIn("verify ", calls)
        l = json.loads((pool.dir / (TBOX + ".lease")).read_text())
        self.assertEqual(l["state"], "rebuilding")
        self.assertTrue(l.get("rebuild_sealed_at"), "uncertain outcome is sealed")

    def test_reap_wires_the_watcher_and_it_never_calls_release_or_rebuild(self):
        src = (SCRIPTS / "remote-test-box.sh").read_text()
        maintain = src.split("pool_maintain() {")[1].split("\n}\n")[0]
        self.assertIn("pool_watch", maintain)
        watch = src.split("pool_watch() {")[1].split("\n}\n")[0]
        for forbidden in ("pool_rebuild", "pool_reset", "cmd_down", "force_replace", "server delete", "lease release"):
            self.assertNotIn(forbidden, watch, "reap's watcher is alert-only")


if __name__ == "__main__":
    unittest.main()

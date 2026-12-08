"""Focused tests for the aggregated queue-wait alert in rtb-pool-watch.py (Rajiv C0ALZJHGE49 ts 1796398462.600199)."""
import importlib.util, json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WATCH = os.path.join(HERE, "rtb-pool-watch.py")
NOW = 1_800_000_000


def load():
    spec = importlib.util.spec_from_file_location("rtb_pool_watch", WATCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def pool(tickets, leases=()):
    d = tempfile.mkdtemp(prefix="rtbw-")
    os.makedirs(os.path.join(d, "queue"))
    names = []
    for box, lease in leases:
        names.append(box)
        json.dump(lease, open(os.path.join(d, box + ".lease"), "w"))
    open(os.path.join(d, "members"), "w").write("\n".join(names))
    for i, t in enumerate(tickets):
        json.dump(t, open(os.path.join(d, "queue", f"t{i}.json"), "w"))
    return d


def ticket(owner, waited, seen_ago=10, **kw):
    return dict(owner=owner, prio=0, at=NOW - waited, seen=NOW - seen_ago, **kw)


def live(owner):
    return True


def dead(owner):
    return False


def holder(state="leased", owner="proxy-x", keepalive_ago=120, alias="rtbl-1"):
    return ("box1", dict(state=state, owner=owner, alias=alias, last_keepalive=NOW - keepalive_ago))


class QueueWait(unittest.TestCase):
    """Alert storm fix (Rajiv C0ALZJHGE49 thread 1796714951.598329): 20 min threshold, or 5 min only behind a dead/broken holder."""

    def setUp(self):
        self.w = load()

    def test_no_alert_under_threshold(self):
        d = pool([ticket("a", 1199), ticket("b", 10)])
        self.assertIsNone(self.w.queue_finding(d, "test", NOW, None))

    def test_busy_live_pool_does_not_alert_at_five_to_nineteen_minutes(self):
        # The storm: every box held by a live run, lanes queue 5-19 min. That is a busy pool, not a fault.
        d = pool([ticket("a", 301), ticket("b", 900), ticket("c", 1190)], [holder(owner="proxy-x", keepalive_ago=60)])
        self.assertIsNone(self.w.queue_finding(d, "test", NOW, live))
        d = pool([ticket("a", 1100)], [holder(owner="qa-spec-1", keepalive_ago=60)])
        self.assertIsNone(self.w.queue_finding(d, "browser", NOW, live))

    def test_one_aggregated_alert_over_twenty_minutes(self):
        d = pool([ticket("a", 1201), ticket("b", 2400), ticket("c", 60)],
                 [holder(owner="proxy-x", keepalive_ago=120)])
        f = self.w.queue_finding(d, "test", NOW, dead)  # dead owner but a FRESH keepalive: a real detached run
        self.assertEqual(f["kind"], "queue_wait")
        self.assertTrue(f["key"].endswith(".queue_wait"))
        self.assertIn("2 lane(s) waiting >20m", f["reason"])
        self.assertLess(f["reason"].index("b 40m"), f["reason"].index("a 20m"))  # longest first
        self.assertIn("proxy-x (owner DEAD, active 2m ago)", f["reason"])
        self.assertNotIn("c 1m", f["reason"])

    def test_dead_holder_with_stale_keepalive_alerts_at_five_minutes(self):
        d = pool([ticket("a", 301)], [holder(owner="proxy-x", keepalive_ago=1800)])
        f = self.w.queue_finding(d, "test", NOW, dead)
        self.assertIsNotNone(f)
        self.assertIn("waiting >5m (a holder is dead/broken)", f["reason"])
        self.assertIsNone(self.w.queue_finding(d, "test", NOW, live))  # same lease, owner live: busy pool

    def test_dead_holder_with_fresh_keepalive_is_not_blocked(self):
        d = pool([ticket("a", 400)], [holder(owner="proxy-x", keepalive_ago=60)])
        self.assertIsNone(self.w.queue_finding(d, "test", NOW, dead))

    def test_broken_box_alerts_at_five_minutes(self):
        d = pool([ticket("a", 400)], [holder(state="broken", owner="proxy-x", keepalive_ago=60)])
        f = self.w.queue_finding(d, "test", NOW, live)
        self.assertIsNotNone(f)
        self.assertIn("a holder is dead/broken", f["reason"])

    def test_stale_and_granted_tickets_ignored(self):
        d = pool([ticket("gone", 4000, seen_ago=181), ticket("done", 4000, granted="box1")])
        self.assertIsNone(self.w.queue_finding(d, "test", NOW, None))

    def test_missing_queue_dir_is_quiet(self):
        self.assertIsNone(self.w.queue_finding("/nonexistent-rtb-pool", "test", NOW, None))

    def test_threshold_env(self):
        d = pool([ticket("a", 100)])
        os.environ["RTB_WATCH_QUEUE_S"] = "60"
        try:
            self.assertIsNotNone(self.w.queue_finding(d, "test", NOW, None))
        finally:
            del os.environ["RTB_WATCH_QUEUE_S"]


class QueueDedup(unittest.TestCase):
    """The dedup survives short dips below the threshold; it resets only after RTB_WATCH_QUEUE_CLEAR_S of quiet."""

    def scan(self, d, now, waited):
        qdir = os.path.join(d, "queue")
        for n in os.listdir(qdir):
            os.rename(os.path.join(qdir, n), os.path.join(d, "parked-" + n))
        if waited is not None:
            json.dump(dict(owner="a", prio=0, at=now - waited, seen=now - 1), open(os.path.join(qdir, "t0.json"), "w"))
        env = dict(os.environ, RTB_ALERT_POST="/bin/echo", RTB_WATCH_NOW=str(now),
                   RTB_LANE_LIVE_MODULE="/nonexistent/proxy_wt_reclaim.py")
        return subprocess.run([sys.executable, "-I", WATCH, "scan", "--dir", d, "--kind", "browser", "--post"],
                              env=env, capture_output=True, text=True).stdout.count("ALERT ")

    def test_dips_do_not_reset_the_dedup(self):
        d = pool([])
        self.assertEqual(self.scan(d, NOW, 1500), 1)            # >20m: alert once
        self.assertEqual(self.scan(d, NOW + 60, None), 0)       # lane got a box: queue empty (dip)
        self.assertEqual(self.scan(d, NOW + 120, 1300), 0)      # new long wait inside the window: same episode, silent
        self.assertEqual(self.scan(d, NOW + 180, None), 0)
        self.assertEqual(self.scan(d, NOW + 600, 1300), 0)      # still silent; the old rule alerted on every recurrence

    def test_repeat_after_the_repeat_window_and_after_a_long_quiet(self):
        d = pool([])
        self.assertEqual(self.scan(d, NOW, 1500), 1)
        self.assertEqual(self.scan(d, NOW + 3601, 1500), 1)     # still queued an hour later: one reminder
        self.assertEqual(self.scan(d, NOW + 3700, None), 0)     # quiet starts
        self.assertEqual(self.scan(d, NOW + 3700 + 1801, None), 0)  # quiet for >30 min: episode forgotten
        self.assertEqual(os.listdir(os.path.join(d, "watch-alerts")), [])
        self.assertEqual(self.scan(d, NOW + 3700 + 1900, 1500), 1)  # a new episode alerts at once

    def test_other_alert_kinds_are_still_forgotten_immediately(self):
        d = pool([], [("box1", dict(state="broken", owner="o", alias="rtbl-1", reason="x"))])
        self.assertEqual(self.scan(d, NOW, None), 1)
        os.replace(os.path.join(d, "box1.lease"), os.path.join(d, "gone.json"))
        self.scan(d, NOW + 10, None)
        self.assertEqual(os.listdir(os.path.join(d, "watch-alerts")), [])


class OwnerDead(unittest.TestCase):
    def run_cli(self, keepalive_ago):
        d = pool([], [("box1", dict(state="leased", owner="proxy-x", alias="rtbl-1", leased_at=NOW - 7200, last_keepalive=NOW - keepalive_ago))])
        mod = os.path.join(d, "reclaim.py")
        open(mod, "w").write("def lane_live(owner):\n    return None\n")
        env = dict(os.environ, RTB_WATCH_NOW=str(NOW), RTB_LANE_LIVE_MODULE=mod)
        r = subprocess.run([sys.executable, "-I", WATCH, "owner-dead", "--dir", d, "--box", "box1"], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout

    def test_dead_owner_with_fresh_keepalive_is_flagged_live_run(self):
        rc, out = self.run_cli(120)
        self.assertEqual(rc, 0)  # unchanged contract: owner is dead
        self.assertIn("LIVE_RUN_keepalive_fresh_do_not_down", out)

    def test_dead_owner_with_stale_keepalive_has_no_run(self):
        rc, out = self.run_cli(1800)
        self.assertEqual(rc, 0)
        self.assertIn("no_live_run_keepalive_stale", out)


if __name__ == "__main__":
    unittest.main()

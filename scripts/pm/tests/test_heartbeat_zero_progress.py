"""Hourly zero-progress watchdog in the heartbeat composer (ACTIONS (PM)).

Rajiv C0ALZJHGE49 thread 1796064272.166239, ts 1796149516.867269 item 1: a running builder/rework lane (name
proxy-bld-/proxy-rw- or type hd-builder) 45m+ old with 0 commits pushed since launch is STALLED_ZERO_PROGRESS.
Unknown inputs print UNKNOWN, never 0. qa/inv/plan/proof lanes are skipped.

CTO REVISE (C0ALZJHGE49 ts 1796150537.417349): an unverified liveness or lane-specific progress yields the ADVISORY
VERIFY_ZERO_PROGRESS line (no steer/stop/ban); only a verified live lane with verified zero lane-own pushes emits
STALLED_ZERO_PROGRESS. Progress counts the lane's own pushes by push time (tracking-ref reflog), not PR-wide commit dates.
Unit tests are pure; CommitCounterRealGit uses throwaway local git repos (no network, no gh).
"""
import importlib.util
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

COMPOSER = Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts/pm/heartbeat/heartbeat-compose.py"


def _composer():
    spec = importlib.util.spec_from_file_location("heartbeat_compose_zero_progress", COMPOSER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def row(name, minutes, lane_type="hd-builder", pr="15444", issue=None, state="running", model="inkling-2-mini"):
    started = NOW - timedelta(minutes=minutes)
    return {"name": name, "state": state, "model": model, "runtime_minutes": minutes, "lane_type": lane_type,
            "pr_ref": pr, "issue_ref": issue, "cwd": None, "started_at": started.isoformat(), "display_refs": []}


def lines_for(rows, counts):
    """Run enrich with a stub commit counter (name -> int|None) then render the ACTIONS lines."""
    mod = _composer()
    doc = {"rows": rows}
    mod.zero_progress_enrich(doc, NOW, count=lambda r, started: counts[r["name"]])
    return mod.zero_progress_actions(doc)


class ZeroProgressWatchdog(unittest.TestCase):
    def test_50m_zero_commit_builder_is_flagged(self):
        out = lines_for([row("proxy-fix-15444b", 50)], {"proxy-fix-15444b": 0})
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("STALLED_ZERO_PROGRESS proxy-fix-15444b inkling-2-mini PR#15444 elapsed=50m commits=0"))
        self.assertIn("steer push WIP 10-15m, then stop + per-issue model ban + hand off one tier up", out[0])

    def test_name_prefix_lanes_are_flagged_and_issue_ref_used(self):
        rows = [row("proxy-bld-15133p", 61, lane_type="", pr=None, issue="15133"),
                row("proxy-rw-15200", 46, lane_type="", pr="15200")]
        out = lines_for(rows, {"proxy-bld-15133p": 0, "proxy-rw-15200": 0})
        self.assertEqual(len(out), 2)
        self.assertIn("proxy-bld-15133p inkling-2-mini #15133 elapsed=61m commits=0", out[0])
        self.assertIn("proxy-rw-15200 inkling-2-mini PR#15200 elapsed=46m commits=0", out[1])

    def test_50m_lane_with_one_commit_is_not_flagged(self):
        self.assertEqual(lines_for([row("proxy-fix-15444b", 50)], {"proxy-fix-15444b": 1}), [])

    def test_30m_zero_commit_lane_is_not_flagged_and_not_probed(self):
        mod = _composer()
        probed = []
        doc = {"rows": [row("proxy-fix-15444b", 30)]}
        mod.zero_progress_enrich(doc, NOW, count=lambda r, s: probed.append(r["name"]) or 0)
        self.assertEqual(probed, [])
        self.assertEqual(mod.zero_progress_actions(doc), [])

    def test_exactly_45m_is_flagged(self):
        self.assertEqual(len(lines_for([row("proxy-fix-1", 45)], {"proxy-fix-1": 0})), 1)

    def test_qa_inv_plan_proof_lanes_are_skipped(self):
        rows = [row("proxy-15513-box", 90, lane_type="hd-proof-qa"), row("proxy-inv-15522", 90, lane_type="hd-investigator"),
                row("proxy-plan-1", 90, lane_type="hd-planner"), row("proxy-bld-qa", 90, lane_type="hd-proof-qa")]
        counts = {r["name"]: 0 for r in rows}
        self.assertEqual(lines_for(rows, counts), [])

    def test_terminal_states_are_skipped(self):
        for st in ("dead", "finished", "stale"):
            self.assertEqual(lines_for([row("proxy-fix-1", 90, state=st)], {"proxy-fix-1": 0}), [])

    def test_uncertain_liveness_lane_is_advisory_verify_never_stalled(self):
        for commits in (0, None):
            out = lines_for([row("proxy-fix-1", 90, state="uncertain")], {"proxy-fix-1": commits})
            self.assertEqual(len(out), 1)
            self.assertTrue(out[0].startswith("VERIFY_ZERO_PROGRESS proxy-fix-1"))
            self.assertIn("liveness=UNVERIFIED", out[0])
            self.assertIn("PM: read the live run/worktree + remote branch before any steer/stop/ban", out[0])
            self.assertNotIn("STALLED_ZERO_PROGRESS", out[0])
        self.assertIn("progress=UNVERIFIED", lines_for([row("proxy-fix-1", 90, state="uncertain")], {"proxy-fix-1": None})[0])
        self.assertNotIn("progress=UNVERIFIED", lines_for([row("proxy-fix-1", 90, state="uncertain")], {"proxy-fix-1": 0})[0])
        self.assertEqual(lines_for([row("proxy-fix-1", 90, state="uncertain")], {"proxy-fix-1": 2}), [])

    def test_verified_live_zero_progress_gets_normal_stop_ban_action(self):
        out = lines_for([row("proxy-fix-1", 90, state="running")], {"proxy-fix-1": 0})
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("STALLED_ZERO_PROGRESS proxy-fix-1"))
        self.assertNotIn("UNVERIFIED", out[0])
        self.assertIn("steer push WIP 10-15m, then stop + per-issue model ban", out[0])

    def test_unknown_progress_on_live_lane_is_advisory_verify(self):
        out = lines_for([row("proxy-fix-15444b", 80)], {"proxy-fix-15444b": None})
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("VERIFY_ZERO_PROGRESS proxy-fix-15444b"))
        self.assertIn("progress=UNVERIFIED", out[0])
        self.assertNotIn("liveness=UNVERIFIED", out[0])
        self.assertNotIn("commits=0", out[0])
        self.assertNotIn("STALLED_ZERO_PROGRESS", out[0])

    def test_probe_exception_is_unverified(self):
        mod = _composer()
        doc = {"rows": [row("proxy-fix-1", 80)]}
        mod.zero_progress_enrich(doc, NOW, count=lambda r, s: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertIn("progress=UNVERIFIED", mod.zero_progress_actions(doc)[0])

    def test_missing_refs_print_unknown_ref(self):
        out = lines_for([row("proxy-bld-x", 70, lane_type="hd-builder", pr=None, issue=None)], {"proxy-bld-x": 0})
        self.assertIn("issue/PR UNKNOWN", out[0])

    def test_unavailable_doc_yields_no_lines(self):
        mod = _composer()
        self.assertEqual(mod.zero_progress_actions(None), [])
        self.assertEqual(mod.zero_progress_actions({"budget_exhausted": True}), [])
        self.assertIsNone(mod.zero_progress_enrich(None, NOW))


def git(cwd, *args, env=None):
    e = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
             GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    e.update(env or {})
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=e).stdout


class CommitCounterRealGit(unittest.TestCase):
    """Real throwaway repos: bare origin, the lane's clone, and another writer's clone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.origin, self.lane, self.other = t / "origin.git", t / "lane", t / "other"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.lane)], check=True, capture_output=True)
        git(self.lane, "checkout", "-q", "-b", "main")
        (self.lane / "f").write_text("base\n")
        git(self.lane, "add", "f")
        git(self.lane, "commit", "-q", "-m", "base")
        git(self.lane, "push", "-q", "origin", "main")
        git(self.lane, "checkout", "-q", "-b", "lane/x")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.other)], check=True, capture_output=True)

    def tearDown(self):
        self.tmp.cleanup()

    def count(self, started):
        mod = _composer()
        return mod.pushed_commits_since({"cwd": str(self.lane)}, started)

    def test_unpushed_branch_is_zero(self):
        self.assertEqual(self.count(NOW), 0)

    def test_wip_commit_authored_before_launch_but_pushed_after_counts(self):
        launch = datetime.now(timezone.utc)
        (self.lane / "f").write_text("wip\n")
        git(self.lane, "commit", "-aq", "-m", "wip", env={"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z"})
        git(self.lane, "push", "-q", "origin", "lane/x")
        self.assertEqual(self.count(launch - timedelta(seconds=5)), 1)

    def test_push_before_launch_is_not_progress(self):
        (self.lane / "f").write_text("wip\n")
        git(self.lane, "commit", "-aq", "-m", "wip")
        git(self.lane, "push", "-q", "origin", "lane/x")
        self.assertEqual(self.count(datetime.now(timezone.utc) + timedelta(minutes=10)), 0)

    def test_another_writers_push_does_not_hide_a_stalled_lane(self):
        (self.lane / "f").write_text("wip\n")
        git(self.lane, "commit", "-aq", "-m", "wip")
        git(self.lane, "push", "-q", "origin", "lane/x")
        launch = datetime.now(timezone.utc) + timedelta(minutes=1)  # lane's own push predates launch
        git(self.other, "fetch", "-q", "origin")
        git(self.other, "checkout", "-q", "-b", "lane/x", "origin/lane/x")
        (self.other / "g").write_text("other\n")
        git(self.other, "add", "g")
        git(self.other, "commit", "-q", "-m", "other writer")
        git(self.other, "push", "-q", "origin", "lane/x")
        self.assertEqual(self.count(launch), 0)

    def test_pushed_branch_without_readable_lane_history_is_unverified_not_zero(self):
        git(self.other, "checkout", "-q", "-b", "lane/x")
        (self.other / "g").write_text("other\n")
        git(self.other, "add", "g")
        git(self.other, "commit", "-q", "-m", "other writer")
        git(self.other, "push", "-q", "origin", "lane/x")  # branch exists on origin; lane clone has no tracking ref
        self.assertIsNone(self.count(NOW))

    def test_no_worktree_or_main_branch_is_unverified(self):
        mod = _composer()
        self.assertIsNone(mod.pushed_commits_since({"pr_ref": "15444"}, NOW))
        self.assertIsNone(mod.pushed_commits_since({}, NOW))
        git(self.lane, "checkout", "-q", "main")
        self.assertIsNone(self.count(NOW))

    def test_probe_failure_is_none(self):
        mod = _composer()
        self.assertIsNone(mod.pushed_commits_since({"cwd": "/w"}, NOW, text=lambda cmd, timeout=20: None))


class LinkedWorktreeSharedMirror(unittest.TestCase):
    """V2 shape: ONE mirror clone, lanes are linked worktrees. The shared origin/<branch> reflog has no lane identity
    (CTO REVISE ts 1796150928.932169), so a second worktree's push on the same branch must give VERIFY, never STALLED."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.origin, self.mirror = t / "origin.git", t / "mirror"
        self.lane, self.other = t / "lane", t / "other"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.mirror)], check=True, capture_output=True)
        git(self.mirror, "checkout", "-q", "-b", "main")
        (self.mirror / "f").write_text("base\n")
        git(self.mirror, "add", "f")
        git(self.mirror, "commit", "-q", "-m", "base")
        git(self.mirror, "push", "-q", "origin", "main")
        git(self.mirror, "push", "-q", "origin", "main:lane/x")  # branch already on origin at launch
        git(self.mirror, "fetch", "-q", "origin")
        git(self.mirror, "worktree", "add", "-q", "-b", "lane/x", str(self.lane), "origin/lane/x")
        git(self.mirror, "worktree", "add", "-q", "-b", "other/y", str(self.other), "origin/main")
        self.launch = datetime.now(timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def count(self):
        return _composer().pushed_commits_since({"cwd": str(self.lane)}, self.launch - timedelta(seconds=5))

    def verdict(self, state="running"):
        mod = _composer()
        doc = {"rows": [row("proxy-bld-x", 60, state=state)]}
        mod.zero_progress_enrich(doc, NOW, count=lambda r, s: self.count())
        return mod.zero_progress_actions(doc)

    def test_second_worktree_push_on_same_branch_is_verify_not_hidden_stall_or_stalled(self):
        (self.other / "g").write_text("other\n")
        git(self.other, "add", "g")
        git(self.other, "commit", "-q", "-m", "other writer")
        git(self.other, "push", "-q", "origin", "other/y:lane/x")
        # the shared tracking reflog now holds an "update by push" newer than launch, which the lane did not make
        self.assertIn("update by push", git(self.mirror, "reflog", "show", "--format=%gs", "refs/remotes/origin/lane/x"))
        self.assertIsNone(self.count())
        out = self.verdict()
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("VERIFY_ZERO_PROGRESS"))
        self.assertIn("progress=UNVERIFIED", out[0])
        self.assertNotIn("STALLED_ZERO_PROGRESS", out[0])

    def test_lane_with_no_new_work_and_untouched_remote_is_a_verified_zero_stall(self):
        self.assertEqual(self.count(), 0)
        out = self.verdict()
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("STALLED_ZERO_PROGRESS"))

    def test_lane_committed_but_never_pushed_is_zero(self):
        (self.lane / "f").write_text("wip\n")
        git(self.lane, "commit", "-aq", "-m", "wip")
        self.assertEqual(self.count(), 0)

    def test_lane_own_push_is_progress(self):
        (self.lane / "f").write_text("wip\n")
        git(self.lane, "commit", "-aq", "-m", "wip")
        git(self.lane, "push", "-q", "origin", "lane/x")
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.verdict(), [])

    def test_other_worktree_pushing_after_lane_push_is_unverified(self):
        (self.lane / "f").write_text("wip\n")
        git(self.lane, "commit", "-aq", "-m", "wip")
        git(self.lane, "push", "-q", "origin", "lane/x")
        git(self.other, "fetch", "-q", "origin")
        git(self.other, "reset", "-q", "--hard", "origin/lane/x")
        (self.other / "g").write_text("other\n")
        git(self.other, "add", "g")
        git(self.other, "commit", "-q", "-m", "other writer")
        git(self.other, "push", "-q", "origin", "other/y:lane/x")
        self.assertIsNone(self.count())


class RenderWiring(unittest.TestCase):
    def test_actions_line_lists_stalled_lane_only_in_1h(self):
        mod = _composer()
        doc = {"rows": [row("proxy-fix-15444b", 50)]}
        mod.zero_progress_enrich(doc, NOW, count=lambda r, s: 0)
        text1 = mod.compose("1h", NOW, None, {}, [], decisions={"items": [], "stale": 0}, proxies=doc)
        self.assertIn("*ACTIONS (PM):*", text1)
        self.assertIn("STALLED_ZERO_PROGRESS proxy-fix-15444b inkling-2-mini PR#15444 elapsed=50m commits=0", text1)
        text3 = mod.compose("3h", NOW, None, {}, [], decisions={"items": [], "stale": 0}, proxies=doc)
        self.assertNotIn("STALLED_ZERO_PROGRESS", text3)

    def test_healthy_lanes_add_no_actions_line(self):
        mod = _composer()
        doc = {"rows": [row("proxy-fix-15444b", 50), row("proxy-qa-1", 80, lane_type="hd-proof-qa")]}
        mod.zero_progress_enrich(doc, NOW, count=lambda r, s: 2)
        text = mod.compose("1h", NOW, None, {}, [], decisions={"items": [], "stale": 0}, proxies=doc)
        self.assertNotIn("ZERO_PROGRESS", text)


if __name__ == "__main__":
    unittest.main()

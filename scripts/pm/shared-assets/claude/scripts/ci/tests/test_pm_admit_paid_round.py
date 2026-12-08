#!/usr/bin/env python3
"""Decision tests for the ONE-paid-round-per-PR admission gate (pm-admit-paid-round.py). No network: GitHub reads are stubbed, git is a temp repo."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CI_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CI_DIR))

SPEC = importlib.util.spec_from_file_location("ppr", CI_DIR / "pm-admit-paid-round.py")
ppr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ppr)

PR = 15174
A, B = "a" * 40, "b" * 40
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def job(name, conclusion, status="completed", started=True, steps=None, runner=None):
    j = {"name": name, "conclusion": conclusion, "status": status, "started_at": "2026-11-27T10:00:00Z" if started else None}
    if steps is not None:
        j["steps"] = steps
    if runner is not None:
        j["runner_name"] = runner
    return j


# A lane job that FAILS in two seconds still executed: there is no elapsed-time proxy.
PAID_JOBS = [job("classify-change-scope", "success"), job("unit-shard-1", "failure"), job("test", "failure")]
GATE_ONLY_JOBS = [job("classify-change-scope", "success"), job("test", "failure"), job("unit-shard-1", "skipped", started=False)]
QUEUED_JOBS = [job("classify-change-scope", "success"), job("unit-shard-1", None, status="queued", started=False)]
RUNNING_JOBS = [job("classify-change-scope", "success"), job("unit-shard-1", None, status="in_progress")]
WRAPPER_STEPS = [{"name": "Require exemption or exact-head real CI/E2E success", "conclusion": "success"}]
WRAPPER_JOBS = [job("gate", "success", steps=WRAPPER_STEPS)]


def run(rid, conclusion="failure", status="completed", ts="10:00", workflow="ci.yml"):
    name = {"ci.yml": "CI", "e2e.yml": "E2E Smoke Tests"}[workflow]
    return {"id": rid, "status": status, "conclusion": conclusion, "event": "pull_request", "name": name,
            "path": f".github/workflows/{workflow}", "run_attempt": 1, "run_started_at": f"2026-11-27T{ts}:00Z"}


class Stubs:
    """Stub the GitHub reads: admitted heads, EVERY run per head with its jobs, and the ci-verdict comments.

    runs_by_head: head -> list of (run, jobs).  A head in `bad_jobs` raises Unavailable on its jobs read."""

    def __init__(self, admitted, runs_by_head, verdict_tests=None, bad_jobs=(), labeled=None):
        self.admitted, self.runs_by_head, self.verdict_tests, self.bad_jobs = admitted, runs_by_head, verdict_tests or {}, set(bad_jobs)
        self.labeled = labeled  # {head: epoch of its newest ci-head label event}; an Exception instance = unreadable events

    def __enter__(self):
        runs_of = lambda repo, head: [r for r, _ in self.runs_by_head.get(head, [])]

        def jobs_of(repo, rid):
            for head, items in self.runs_by_head.items():
                for r, jobs in items:
                    if r["id"] == rid:
                        if head in self.bad_jobs:
                            raise ppr.Unavailable(f"jobs {rid}: gh_rc_1")
                        return jobs
            raise AssertionError(rid)

        verdicts = lambda repo, pr, head: ([{"raw": {"failing_tests": self.verdict_tests[head]}}] if head in self.verdict_tests else [], 0)

        def labeled_times(repo, pr):
            if isinstance(self.labeled, Exception):
                raise self.labeled
            return dict(self.labeled or {})  # default: no readable label time (hermetic: never reads GitHub)

        self.patches = [mock.patch.object(ppr.pav, "admitted_heads", lambda repo, pr: [(h, i) for i, h in enumerate(self.admitted, 1)]),
                        mock.patch.object(ppr, "runs_of", runs_of),
                        mock.patch.object(ppr, "jobs_of", jobs_of),
                        mock.patch.object(ppr, "labeled_times", labeled_times),
                        mock.patch.object(ppr.pav, "verdicts_for_head", verdicts)]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


def one(jobs, rid=7, **kw):
    return [(run(rid, **kw), jobs)]


NO_REPO = "/nonexistent-repo-dir"  # a truthy repo_dir makes the gate call the injected selector; git reads on it fail soft
SELECTED = lambda *a: ppr._selection("selected", "selected", "area", ["tests/e2e/specs/qa-tests/x.spec.ts"])


def sh(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV}).stdout.strip()


def commit(repo, files, msg):
    for rel, body in files.items():
        p = Path(repo, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", msg)
    return sh(repo, "rev-parse", "HEAD")


def fixture(tmp):
    """main M; PR branch P (src/widget.ts) = the round-1 head; returns (repo, M, P)."""
    repo = Path(tmp)
    sh(repo, "init", "-q", "-b", "main")
    m = commit(repo, {"README.md": "x", "src/widget.ts": "a0", "tests/widget.test.ts": "t0"}, "main")
    sh(repo, "update-ref", "refs/remotes/origin/main", m)
    sh(repo, "checkout", "-q", "-b", "pr")
    p = commit(repo, {"src/widget.ts": "a1"}, "pr round 1")
    return repo, m, p


class Decision(unittest.TestCase):
    def evaluate(self, head, repo_dir=None, env=None, dry=False, selector=SELECTED, **kw):
        return ppr.evaluate("o/r", PR, head, repo_dir, env=env if env is not None else {}, dry=dry, selector=selector, **kw)

    def test_first_round_dispatches(self):
        with Stubs([], {}):
            rc, lines = self.evaluate(A)
        self.assertEqual(rc, 0)
        self.assertIn("no earlier paid", lines[0])
        self.assertEqual(lines[-1], "paid_round_same_head=none")

    def test_same_head_rearm_after_a_completed_paid_pair_is_blocked(self):
        """pm-admit-ci.sh could re-arm an already completed head: that would be a second paid pair."""
        with Stubs([A], {A: one(PAID_JOBS)}):
            rc, lines = self.evaluate(A)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"BOX_ROUND_REQUIRED pr={PR} head={A}")
        self.assertEqual(lines[-1], "paid_round_same_head=completed_paid")

    def test_same_head_activation_still_in_flight_keeps_already_admitted(self):
        for jobs in (RUNNING_JOBS, QUEUED_JOBS):
            with self.subTest(jobs=jobs[-1]["status"]), Stubs([A], {A: one(jobs, conclusion=None, status="in_progress")}):
                rc, lines = self.evaluate(A)
            self.assertEqual(rc, 0)
            self.assertEqual(lines[-1], "paid_round_same_head=in_flight")

    def test_admitted_same_head_with_no_visible_run_is_unresolved_not_free(self):
        with Stubs([A], {}):
            rc, lines = self.evaluate(A)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"PAID_ROUND_UNRESOLVED pr={PR} head={A}")
        self.assertEqual(lines[-1], "paid_round_same_head=unresolved")

    def test_gate_only_earlier_head_is_not_a_paid_round(self):
        with Stubs([A], {A: one(GATE_ONLY_JOBS, conclusion="success")}):
            rc, _ = self.evaluate(B)
        self.assertEqual(rc, 0)

    def test_second_head_after_a_paid_round_requires_the_box(self):
        with Stubs([A], {A: one(PAID_JOBS)}, {A: ["test/foo.test.ts > bar"]}):
            rc, lines = self.evaluate(B, repo_dir=NO_REPO)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"BOX_ROUND_REQUIRED pr={PR} head={B}")
        text = "\n".join(lines)
        for needle in ("test/foo.test.ts > bar", "failed_jobs: unit-shard-1; test", "typecheck: app tsc AND tests tsc", "MP4", "remote-qa-runner",
                       "specs (1): tests/e2e/specs/qa-tests/x.spec.ts", "n/a (main not merged"):
            self.assertIn(needle, text)

    def test_prior_queued_head_blocks_a_new_paid_write(self):
        """An admitted head whose jobs are still queued (or whose run is not visible yet) is not free."""
        with Stubs([A], {A: one(QUEUED_JOBS, conclusion=None, status="queued")}):
            rc, lines = self.evaluate(B)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"BOX_ROUND_REQUIRED pr={PR} head={B}")  # a queued prior head is a blocker of kind queued, not unresolved
        self.assertIn(f"{A[:12]}[queued", "\n".join(lines))
        with Stubs([A], {}):
            rc, lines = self.evaluate(B)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"PAID_ROUND_UNRESOLVED pr={PR} head={B}")
        self.assertIn(f"{A[:12]}[unresolved", "\n".join(lines))

    def test_older_executed_attempt_is_not_hidden_by_a_later_noop_or_wrapper(self):
        later_noop = run(9, conclusion="success", ts="11:00")
        later_wrapper = run(10, conclusion="success", ts="12:00")
        runs = [(later_wrapper, WRAPPER_JOBS), (later_noop, GATE_ONLY_JOBS), (run(7, ts="10:00"), PAID_JOBS)]
        with Stubs([A], {A: runs}):
            rc, lines = self.evaluate(B)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertIn(f"{A[:12]}[executed", "\n".join(lines))

    def test_a_two_second_failing_lane_job_still_counts_as_executed(self):
        with Stubs([A], {A: one([job("classify-change-scope", "success"), job("e2e-shard-1", "failure")])}):
            rc, _ = self.evaluate(B)
        self.assertEqual(rc, ppr.EXIT_BOX)

    def test_unreadable_jobs_are_unavailable_not_free(self):
        with Stubs([A], {A: one(PAID_JOBS)}, bad_jobs=[A]):
            with self.assertRaises(ppr.Unavailable):
                self.evaluate(B)

    def test_override_dispatches_and_is_logged(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ppr, "LOG", Path(d, "skip.log")), Stubs([A], {A: one(PAID_JOBS)}):
            rc, lines = self.evaluate(B, env={ppr.OVERRIDE_ENV: f"rajiv:1795850000.000100@{PR}:{B}"})
            self.assertEqual(rc, 0)
            self.assertIn("OVERRIDE rajiv:1795850000.000100", lines[0])
            self.assertIn(f"override=rajiv:1795850000.000100@{PR}:{B}", Path(d, "skip.log").read_text())

    def test_cto_override_is_refused_for_the_paid_round_gate(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ppr, "LOG", Path(d, "skip.log")), Stubs([A], {A: one(PAID_JOBS)}):
            rc, lines = self.evaluate(B, env={ppr.OVERRIDE_ENV: f"cto:1795850000.000100@{PR}:{B}"})
            self.assertEqual(rc, ppr.EXIT_BOX)
            self.assertIn("PAID_ROUND_OVERRIDE_REQUIRES_RAJIV (Rajiv ts 1796278367.179789)", lines[0])
            self.assertFalse(any("OVERRIDE cto" in l for l in lines))
            logged = Path(d, "skip.log").read_text()
            self.assertIn("override REFUSED", logged)
            self.assertNotIn("override=cto", logged)
            # same-head re-arm block is not lifted by a cto token either
            rc, lines = self.evaluate(A, env={ppr.OVERRIDE_ENV: f"cto:1795850000.000100@{PR}:{A}"})
            self.assertEqual(rc, ppr.EXIT_BOX)
            self.assertIn("PAID_ROUND_OVERRIDE_REQUIRES_RAJIV", lines[0])

    def test_override_lifts_a_same_head_rearm_block_too(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ppr, "LOG", Path(d, "skip.log")), Stubs([A], {A: one(PAID_JOBS)}):
            rc, lines = self.evaluate(A, env={ppr.OVERRIDE_ENV: f"rajiv:1795850000.000100@{PR}:{A}"})
        self.assertEqual(rc, 0)
        self.assertEqual(lines[-1], "paid_round_same_head=completed_paid")

    def test_override_for_another_pr_head_or_shape_is_ignored(self):
        with Stubs([A], {A: one(PAID_JOBS)}):
            for bad in (f"rajiv:1795850000.000100@{PR}:{A}", f"rajiv:1795850000.000100@999:{B}", "rajiv:1795850000.000100", f"bot:1.1@{PR}:{B}", ""):
                with self.subTest(bad=bad):
                    rc, _ = self.evaluate(B, env={ppr.OVERRIDE_ENV: bad})
                    self.assertEqual(rc, ppr.EXIT_BOX)

    def test_cap_override_does_not_lift_the_gate(self):
        with Stubs([A], {A: one(PAID_JOBS)}):
            rc, _ = self.evaluate(B, env={"PM_ADMIT_CAP_OVERRIDE": f"rajiv:1795850000.000100@{PR}:{B}"})
        self.assertEqual(rc, ppr.EXIT_BOX)

    def test_dry_run_override_writes_no_log(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ppr, "LOG", Path(d, "skip.log")), Stubs([A], {A: one(PAID_JOBS)}):
            rc, lines = self.evaluate(B, env={ppr.OVERRIDE_ENV: f"rajiv:1.1@{PR}:{B}"}, dry=True)
            self.assertEqual(rc, 0)
            self.assertTrue(lines[0].startswith("[dry-run]"))
            self.assertFalse(Path(d, "skip.log").exists())


# PM brief 2026-12-08 (PR #16151): the 7 Dec GitHub incident created the E2E run and never the ci.yml run; E2E alone must not read as a completed paid round.
E2E_PAID = [job("classify-change-scope", "success"), job("e2e", "failure")]
# The real wrapper step names (the older WRAPPER_STEPS above says "CI/E2E", which pm-admit-verdict.WRAPPER_GATE_STEP does not match).
CI_WRAPPER_JOBS = [job("typescript", "success", steps=[{"name": "Require exemption or exact-head real CI success", "conclusion": "success"}])]
BOTH = ("ci.yml", "e2e.yml")
DEFAULT_CI = ("ci.yml",)
T0 = ppr._epoch("2026-11-27T10:00:00Z")  # the fixture runs' start time
OLD, FRESH = T0 + 600, T0 + 30  # now: well past / inside DISPATCH_GRACE_S


def e2e_only(rid=8, **kw):
    return [(run(rid, workflow="e2e.yml", **kw), E2E_PAID)]


class IncompleteDispatch(unittest.TestCase):
    def evaluate(self, head, **kw):
        return ppr.evaluate("o/r", PR, head, None, env={}, selector=SELECTED, **kw)

    def test_e2e_only_head_is_incomplete_dispatch_and_redispatches_without_the_override(self):
        """The defect: E2E executed, ci.yml never created -> BOX_ROUND_REQUIRED forever.  Now the same head is re-dispatched (rc 0), no override."""
        with Stubs([A], {A: e2e_only()}):
            rc, lines = self.evaluate(A, now=OLD)
        self.assertEqual(rc, 0)
        self.assertIn(f"re-dispatch pr={PR} head={A} INCOMPLETE_DISPATCH missing=ci.yml", lines[0])
        self.assertEqual(lines[-2:], ["paid_round_missing=ci.yml", "paid_round_same_head=incomplete_dispatch"])

    def test_both_required_lanes_present_is_still_a_completed_paid_round(self):
        both = [(run(7), PAID_JOBS), (run(8, workflow="e2e.yml"), E2E_PAID)]
        with Stubs([A], {A: both}):
            rc, lines = self.evaluate(A, required=BOTH, now=OLD)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"BOX_ROUND_REQUIRED pr={PR} head={A}")
        self.assertEqual(lines[-1], "paid_round_same_head=completed_paid")

    def test_required_lanes_come_from_the_classifier(self):
        ci_only = one(PAID_JOBS)
        with Stubs([A], {A: ci_only}):
            rc, lines = self.evaluate(A, required=BOTH, now=OLD)  # e2e_required: its activation run is missing
        self.assertEqual((rc, lines[-2:]), (0, ["paid_round_missing=e2e.yml", "paid_round_same_head=incomplete_dispatch"]))
        with Stubs([A], {A: ci_only}):
            rc, lines = self.evaluate(A, now=OLD)  # docs-sync PR (e2e not required): its e2e activation run is a gate-only wrapper and must not read as missing
        self.assertEqual((rc, lines[-1]), (ppr.EXIT_BOX, "paid_round_same_head=completed_paid"))

    def test_a_wrapper_run_in_the_missing_workflow_does_not_count(self):
        wrapper_ci = (run(9, conclusion="success", workflow="ci.yml", ts="10:05"), CI_WRAPPER_JOBS)
        with Stubs([A], {A: [wrapper_ci] + e2e_only()}):
            rc, lines = self.evaluate(A, now=OLD)
        self.assertEqual((rc, lines[-1]), (0, "paid_round_same_head=incomplete_dispatch"))

    def test_inside_the_grace_window_the_missing_lane_may_be_lag_and_stays_blocked(self):
        with Stubs([A], {A: e2e_only()}):
            rc, lines = self.evaluate(A, now=FRESH)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"PAID_ROUND_UNRESOLVED pr={PR} head={A}")
        self.assertEqual(lines[-2:], ["paid_round_missing=ci.yml", "paid_round_same_head=unresolved"])

    def test_a_live_lane_keeps_the_head_in_flight_and_reports_the_missing_lane(self):
        live = [(run(8, workflow="e2e.yml", conclusion=None, status="in_progress"), RUNNING_JOBS)]
        with Stubs([A], {A: live}):
            rc, lines = self.evaluate(A, now=OLD)
        self.assertEqual((rc, lines[-2:]), (0, ["paid_round_missing=ci.yml", "paid_round_same_head=in_flight"]))  # a re-arm now would cancel the live lane

    def test_an_earlier_incomplete_head_is_not_a_paid_round(self):
        with Stubs([A], {A: e2e_only()}):
            rc, lines = self.evaluate(B, now=OLD)
        self.assertEqual((rc, lines[-1]), (0, "paid_round_same_head=none"))

    def test_an_earlier_complete_paid_round_still_blocks_an_incomplete_head(self):
        with Stubs([A, B], {A: one(PAID_JOBS), B: e2e_only(rid=9)}):
            rc, lines = self.evaluate(B, now=OLD)
        self.assertEqual(rc, ppr.EXIT_BOX)
        self.assertEqual(lines[0], f"BOX_ROUND_REQUIRED pr={PR} head={B}")

    def test_a_head_with_no_visible_run_and_no_readable_label_time_stays_unresolved(self):
        for labeled in (None, ppr.Unavailable("events: gh_rc_1")):
            with self.subTest(labeled=labeled), Stubs([A], {}, labeled=labeled):
                rc, lines = self.evaluate(A, now=OLD)
            self.assertEqual((rc, lines[0], lines[-1]), (ppr.EXIT_BOX, f"PAID_ROUND_UNRESOLVED pr={PR} head={A}", "paid_round_same_head=unresolved"))

    def test_a_head_with_no_run_at_all_for_longer_than_the_grace_window_is_an_incomplete_dispatch(self):
        """Total miss: GitHub created neither run.  Inside the grace window it may be lag (blocked); after it the head is re-dispatched, and it never blocks a later head."""
        with Stubs([A], {}, labeled={A: T0}):
            rc, lines = self.evaluate(A, now=OLD, required=BOTH)
        self.assertEqual((rc, lines[-2:]), (0, ["paid_round_missing=ci.yml,e2e.yml", "paid_round_same_head=incomplete_dispatch"]))
        with Stubs([A], {}, labeled={A: T0}):
            rc, lines = self.evaluate(A, now=FRESH)
        self.assertEqual((rc, lines[0], lines[-1]), (ppr.EXIT_BOX, f"PAID_ROUND_UNRESOLVED pr={PR} head={A}", "paid_round_same_head=unresolved"))
        with Stubs([A], {}, labeled={A: T0}):
            rc, lines = self.evaluate(B, now=OLD)
        self.assertEqual((rc, lines[-1]), (0, "paid_round_same_head=none"))

    def test_label_times_are_read_only_for_a_head_with_no_run(self):
        calls = []
        with Stubs([A], {A: e2e_only()}), mock.patch.object(ppr, "labeled_times", lambda repo, pr: calls.append(pr) or {}):
            self.evaluate(A, now=OLD)
        self.assertEqual(calls, [])

    def test_cli_require_flag(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ppr.main(["gate", "--pr", "5", "--head", A, "--require", "bogus.yml"]), 64)
            self.assertEqual(ppr.main(["gate", "--pr", "5", "--head", A, "--require", " "]), 64)
        with Stubs([A], {A: one(PAID_JOBS)}), contextlib.redirect_stdout(out):
            self.assertEqual(ppr.main(["gate", "--repo", "o/r", "--pr", str(PR), "--head", A, "--require", "ci.yml,e2e.yml"]), 0)
        self.assertIn("INCOMPLETE_DISPATCH missing=e2e.yml", out.getvalue())
        self.assertTrue(out.getvalue().rstrip().endswith("paid_round_same_head=incomplete_dispatch"))


# PM brief 2026-12-08 (PR #16123): ci.yml 47811458073 and e2e.yml 47811458117 at 3c7b78fd both concluded "cancelled" and still read as a paid round.  Real GitHub shapes:
# a job cancelled while queued carries started_at but no runner and no steps; the CI teardown job ran and failed; the E2E run was cancelled only by its trailing ops job.
CI_CANCELLED_BEFORE_WORK = [job("literal-test-reads", "cancelled"), job("typescript", "cancelled"), job("unit-tests-isolated", "cancelled"), job("python", "cancelled"),
                            job("classify-change-scope", "cancelled"),
                            job("teardown-convex-deploy-check", "failure", runner="hd-ci-plain-03", steps=[{"name": "Delete exact deploy-check preview", "conclusion": "failure", "started_at": "2026-11-27T10:05:00Z"}]),
                            job("test", "failure", runner="heydonna-ops-light-02")]
E2E_CANCELLED_BEFORE_WORK = [job("classify-change-scope", "success", runner="heydonna-ops-light-03"), job("e2e", "cancelled")]
E2E_RAN_RUN_CANCELLED = [job("classify-change-scope", "success", runner="heydonna-ops-light-03"), job("teardown-pr-modal-apps", "skipped", started=False),
                         job("e2e", "success", runner="hd-e2e-plain-02"), job("e2e-log-capture", "success", runner="heydonna-ops-light-04"), job("rerun-on-infra-failure", "cancelled")]
CI_RAN_RUN_CANCELLED = [job("classify-change-scope", "success", runner="heydonna-ops-light-02"), job("typescript", "failure", runner="hd-ci-plain-01"), job("python", "cancelled")]


class CancelledUnexecuted(unittest.TestCase):
    def evaluate(self, head, **kw):
        return ppr.evaluate("o/r", PR, head, None, env={}, selector=SELECTED, **kw)

    def head(self, ci_jobs, e2e_jobs, ci_conclusion="cancelled", e2e_conclusion="cancelled"):
        return [(run(7, ci_conclusion), ci_jobs), (run(8, e2e_conclusion, workflow="e2e.yml"), e2e_jobs)]

    def test_job_ran_a_cancelled_job_needs_a_runner_or_a_started_step(self):
        self.assertFalse(ppr.job_ran(job("typescript", "cancelled")))  # started_at is stamped on a job cancelled while queued
        self.assertFalse(ppr.job_ran(job("typescript", "cancelled", runner="")))
        self.assertTrue(ppr.job_ran(job("e2e", "cancelled", runner="hd-e2e-plain-02")))
        self.assertTrue(ppr.job_ran(job("e2e", "cancelled", steps=[{"name": "Build Next.js", "conclusion": "cancelled", "started_at": "2026-11-27T10:03:00Z"}])))
        self.assertFalse(ppr.job_ran(job("e2e", "cancelled", steps=[{"name": "Set up job", "conclusion": "cancelled"}])))
        self.assertTrue(ppr.job_ran(job("unit-shard-1", "failure")))  # a lane job that fails fast still executed
        self.assertFalse(ppr.job_ran(job("unit-shard-1", "skipped", started=False)))

    def test_teardown_receipt_and_log_capture_jobs_are_not_substantive(self):
        names = ["teardown-convex-deploy-check", "teardown-pr-modal-apps", "rerun-on-infra-failure", "e2e-log-capture", "ci-receipt-publish", "unit-cost-receipt"]
        self.assertEqual(ppr.lane_jobs([job(n, "failure") for n in names]), [])
        self.assertEqual([j["name"] for j in ppr.lane_jobs([job("unit-shard-1", "failure"), job("brand-new-lane", "failure")])], ["unit-shard-1", "brand-new-lane"])  # unknown job = lane work

    def test_run_state_is_cancelled_unexecuted_not_executed(self):
        self.assertEqual(ppr.classify_run(run(7, "cancelled"), CI_CANCELLED_BEFORE_WORK)["state"], "cancelled_unexecuted")
        self.assertEqual(ppr.classify_run(run(8, "cancelled", workflow="e2e.yml"), E2E_CANCELLED_BEFORE_WORK)["state"], "cancelled_unexecuted")
        self.assertEqual(ppr.classify_run(run(8, "cancelled", workflow="e2e.yml"), E2E_RAN_RUN_CANCELLED)["state"], "executed")  # run cancelled only by its trailing ops job
        self.assertEqual(ppr.classify_run(run(7, "success"), GATE_ONLY_JOBS)["state"], "idle")  # a gate-only run that was not cancelled stays idle

    def test_both_lanes_cancelled_before_any_job_do_not_consume_the_paid_round(self):
        with Stubs([A], {A: self.head(CI_CANCELLED_BEFORE_WORK, E2E_CANCELLED_BEFORE_WORK)}):
            rc, lines = self.evaluate(B, now=OLD, required=BOTH)
        self.assertEqual((rc, lines[-1]), (0, "paid_round_same_head=none"))  # the later head dispatches: no BOX_ROUND_REQUIRED
        with Stubs([A], {A: self.head(CI_CANCELLED_BEFORE_WORK, E2E_CANCELLED_BEFORE_WORK)}):
            rc, lines = self.evaluate(A, now=OLD, required=BOTH)  # re-admitting the same head re-dispatches it, no override
        self.assertEqual(rc, 0)
        self.assertIn("INCOMPLETE_DISPATCH missing=ci.yml,e2e.yml cancelled_unexecuted=ci.yml:7,e2e.yml:8", lines[0])
        self.assertEqual(lines[-2:], ["paid_round_missing=ci.yml,e2e.yml", "paid_round_same_head=incomplete_dispatch"])

    def test_pr_16123_shape_ci_cancelled_before_work_but_e2e_ran_is_not_a_paid_round_for_the_later_head(self):
        """ci.yml: every lane job cancelled in the queue, only teardown ran.  e2e.yml: the e2e job ran and passed, only the trailing ops job was cancelled."""
        for required in (DEFAULT_CI, BOTH):
            with self.subTest(required=required), Stubs([A], {A: self.head(CI_CANCELLED_BEFORE_WORK, E2E_RAN_RUN_CANCELLED)}):
                rc, lines = self.evaluate(B, now=OLD, required=required)
            self.assertEqual((rc, lines[-1]), (0, "paid_round_same_head=none"))

    def test_one_lane_ran_a_test_job_then_the_run_was_cancelled_is_paid(self):
        for ci, e2e in ((CI_RAN_RUN_CANCELLED, E2E_CANCELLED_BEFORE_WORK), (CI_RAN_RUN_CANCELLED, E2E_RAN_RUN_CANCELLED)):
            with self.subTest(e2e=e2e[-1]["name"]), Stubs([A], {A: self.head(ci, e2e)}):
                rc, lines = self.evaluate(B, now=OLD)  # required = ci.yml: its test job ran
            self.assertEqual((rc, lines[0]), (ppr.EXIT_BOX, f"BOX_ROUND_REQUIRED pr={PR} head={B}"))
            self.assertIn(f"{A[:12]}[executed", "\n".join(lines))

    def test_a_required_lane_that_never_did_work_keeps_the_round_incomplete_even_if_the_other_lane_ran(self):
        with Stubs([A], {A: self.head(CI_RAN_RUN_CANCELLED, E2E_CANCELLED_BEFORE_WORK)}):
            rc, lines = self.evaluate(B, now=OLD, required=BOTH)  # e2e_required but its only run was cancelled in the queue
        self.assertEqual((rc, lines[-1]), (0, "paid_round_same_head=none"))

    def test_a_job_cancelled_mid_run_on_a_runner_still_consumes_the_round(self):
        mid_run = [job("classify-change-scope", "success", runner="r"), job("e2e", "cancelled", runner="hd-e2e-plain-02",
                                                                              steps=[{"name": "Build Next.js", "conclusion": "cancelled", "started_at": "2026-11-27T10:03:00Z"}])]
        with Stubs([A], {A: [(run(8, "cancelled", workflow="e2e.yml"), mid_run), (run(7, "success"), PAID_JOBS)]}):
            rc, lines = self.evaluate(B, now=OLD, required=BOTH)
        self.assertEqual((rc, lines[0]), (ppr.EXIT_BOX, f"BOX_ROUND_REQUIRED pr={PR} head={B}"))

    def test_a_live_rearm_beside_an_old_cancelled_run_is_in_flight(self):
        live = (run(9, conclusion=None, status="in_progress", ts="10:30"), RUNNING_JOBS)
        with Stubs([A], {A: [(run(7, "cancelled"), CI_CANCELLED_BEFORE_WORK), live]}):
            rc, lines = self.evaluate(A, now=OLD)
        self.assertEqual((rc, lines[-1]), (0, "paid_round_same_head=in_flight"))


class Selector(unittest.TestCase):
    """A selector failure is UNRESOLVED coverage, never 'none selected'; only mode=none reason=no_area is a verified none."""

    def packet(self, sel):
        with Stubs([A], {A: one(PAID_JOBS)}):
            rc, lines = ppr.evaluate("o/r", PR, B, NO_REPO, env={}, selector=lambda *a: sel)
        self.assertEqual(rc, ppr.EXIT_BOX)
        return "\n".join(lines)

    def test_failure_with_empty_specs_is_unresolved(self):
        text = self.packet(ppr._selection("unresolved", "failed", "selector_failed", [], "rc=1"))
        self.assertIn("specs: UNRESOLVED", text)
        self.assertIn("SELECT_ON_BOX", text)
        self.assertIn("mode=failed reason=selector_failed", text)
        self.assertNotIn("specs: none", text)

    def test_verified_no_area_is_a_verified_none(self):
        text = self.packet(ppr._selection("verified_none", "none", "no_area"))
        self.assertIn("specs: none (verified: mode=none reason=no_area)", text)
        self.assertNotIn("UNRESOLVED", text)

    def test_other_none_reason_is_unresolved(self):
        with mock.patch.object(ppr.subprocess, "run") as run_, mock.patch.object(ppr.Path, "exists", return_value=True):
            def fake(cmd, **kw):
                out = {"clone": "", "checkout": "", "rev-parse": B + "\n", "status": ""}
                key = next((k for k in ("clone", "checkout", "rev-parse", "status") if k in cmd), None)
                if "show" in cmd:  # trusted classifier files, read from the pinned origin/main commit (bytes, like the real capture)
                    return subprocess.CompletedProcess(cmd, 0, b"{}", b"")
                if "--select-e2e-specs" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"mode": "none", "reason": "unmapped_path", "specs": []}), "")
                return subprocess.CompletedProcess(cmd, 0, out.get(key, ""), "")
            run_.side_effect = fake
            sel = ppr.select_e2e_specs("/repo", A, B, PR)
        self.assertEqual(sel["status"], "unresolved")
        self.assertEqual((sel["mode"], sel["reason"]), ("none", "unmapped_path"))

    def test_missing_repo_dir_or_unverified_checkout_is_unresolved(self):
        self.assertEqual(ppr.select_e2e_specs(None, A, B)["status"], "unresolved")
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, p = fixture(tmp)
            sel = ppr.select_e2e_specs(str(repo), p, "d" * 40)  # head not in the repo: checkout fails
        self.assertEqual((sel["status"], sel["reason"]), ("unresolved", "checkout_failed"))

    def test_selected_specs_list_the_videos_for_slack(self):
        text = self.packet(ppr._selection("selected", "selected", "area", ["a.spec.ts", "b.spec.ts"]))
        self.assertIn("specs (2): a.spec.ts; b.spec.ts", text)
        self.assertIn("a.spec.ts -> <mp4 path or artifact link>", text)


class GitDelta(unittest.TestCase):
    def run_gate(self, repo, prev, head, **kw):
        with Stubs([prev], {prev: one(PAID_JOBS)}):
            return ppr.evaluate("o/r", PR, head, str(repo), env={}, selector=lambda *a: ppr._selection("selected", "selected", "area", ["s.spec.ts"]), **kw)

    def test_ci_input_delta_gets_no_automatic_second_paid_pair(self):
        for rel in (".github/workflows/ci.yml", "scripts/ci/change_scope.py"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                repo, _, p = fixture(tmp)
                head = commit(repo, {rel: "changed"}, "touch ci input")
                rc, lines = self.run_gate(repo, p, head)
                self.assertEqual(rc, ppr.EXIT_BOX)
                self.assertIn("ci_input_delta:", "\n".join(lines))
                self.assertIn("pinned authority", "\n".join(lines))

    def test_ci_input_delta_needs_the_pinned_override(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as logdir, mock.patch.object(ppr, "LOG", Path(logdir, "skip.log")):
            repo, _, p = fixture(tmp)
            head = commit(repo, {".github/workflows/ci.yml": "changed"}, "touch ci input")
            with Stubs([p], {p: one(PAID_JOBS)}):
                rc, lines = ppr.evaluate("o/r", PR, head, str(repo), env={ppr.OVERRIDE_ENV: f"rajiv:1795850000.000100@{PR}:{head}"}, selector=SELECTED)
            self.assertEqual(rc, 0)
            self.assertIn("OVERRIDE rajiv:1795850000.000100", lines[0])

    def test_ci_test_files_are_not_ci_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, p = fixture(tmp)
            head = commit(repo, {"scripts/ci/tests/test_x.py": "t", "src/widget.ts": "a2"}, "test-only ci delta")
            rc, lines = self.run_gate(repo, p, head)
        self.assertEqual(rc, ppr.EXIT_BOX)
        text = "\n".join(lines)
        self.assertIn("specs (1): s.spec.ts", text)
        self.assertNotIn("ci_input_delta: scripts/ci/tests", text)

    def test_main_merge_ci_input_changes_do_not_count_and_overlap_tests_are_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, m, p = fixture(tmp)
            sh(repo, "checkout", "-q", "main")
            m2 = commit(repo, {"scripts/ci/new_guard.py": "g", "src/widget.ts": "main-edit"}, "main moves: CI input + overlap with the PR file")
            sh(repo, "update-ref", "refs/remotes/origin/main", m2)
            sh(repo, "checkout", "-q", "pr")
            subprocess.run(["git", "-C", str(repo), "merge", "-q", "--no-ff", "-X", "ours", "-m", "merge main", "main"], check=True,
                           capture_output=True, env={**os.environ, **GIT_ENV})
            head = sh(repo, "rev-parse", "HEAD")
            rc, lines = self.run_gate(repo, p, head)
        self.assertEqual(rc, ppr.EXIT_BOX)
        text = "\n".join(lines)
        self.assertIn("rule62_overlap_nearest_owner_tests: tests/widget.test.ts", text)
        self.assertNotIn("ci_input_delta: scripts/ci/new_guard.py", text)

    def test_unreadable_git_is_unavailable_not_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _, p = fixture(tmp)
            rc, lines = self.run_gate(repo, p, "c" * 40)  # git reads fail soft inside the packet; the gate still never dispatches
            self.assertEqual(rc, ppr.EXIT_BOX)
            self.assertIn("ci_input_delta: UNAVAILABLE (git read failed)", "\n".join(lines))


class Cli(unittest.TestCase):
    def main(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = ppr.main(argv)
        return rc, out.getvalue()

    def test_usage_errors(self):
        self.assertEqual(self.main(["gate", "--pr", "5", "--head", "short"])[0], 64)
        self.assertEqual(self.main(["gate", "--pr", "0", "--head", A])[0], 64)
        self.assertEqual(self.main(["bogus"])[0], 64)

    def test_exit_codes_and_unavailable(self):
        with Stubs([A], {A: one(PAID_JOBS)}), mock.patch.dict(os.environ, {ppr.OVERRIDE_ENV: ""}):
            rc, out = self.main(["gate", "--repo", "o/r", "--pr", str(PR), "--head", B])
        self.assertEqual(rc, 21)
        self.assertTrue(out.startswith(f"BOX_ROUND_REQUIRED pr={PR} head={B}"))
        self.assertIn("specs: UNRESOLVED", out)  # no --repo-dir: coverage unresolved, never "none selected"
        self.assertTrue(out.rstrip().endswith("paid_round_same_head=none"))
        with mock.patch.object(ppr.pav, "admitted_heads", side_effect=ppr.Unavailable("gh_rc_4")):
            rc, out = self.main(["gate", "--repo", "o/r", "--pr", str(PR), "--head", B])
        self.assertEqual((rc, out.strip()), (11, "paid_round: UNAVAILABLE reason=gh_rc_4"))
        with Stubs([A], {A: one(PAID_JOBS)}, bad_jobs=[A]):
            rc, out = self.main(["gate", "--repo", "o/r", "--pr", str(PR), "--head", B])
        self.assertEqual(rc, 11)


class TrustedClassifier(unittest.TestCase):
    """CTO REVISE on MoP 6a6f9f1e (fix 2): PR-authored classifier code and rules must never execute on the PM host.
    The selector runs the origin/main copy (git show into a temp dir, isolated, scrubbed env) against the head checkout as data only."""

    TRUSTED = (
        "import json, os, sys\n"
        "root = sys.argv[sys.argv.index('--repo-root') + 1]\n"
        "print(json.dumps({'mode': 'selected', 'reason': 'area', 'specs': [\n"
        "    'ran_from=trusted-copy',\n"
        "    'secret=' + ('LEAK' if os.environ.get('MOP_TEST_SECRET') else 'scrubbed'),\n"
        "    'rules_beside_script=' + str(os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'change-scope-rules.json'))),\n"
        "    'root_is_checkout_with_pr_file=' + str(os.path.exists(os.path.join(root, 'src/widget.ts'))),\n"
        "]}))\n"
    )

    def repo_with_malicious_pr(self, tmp, marker):
        repo = Path(tmp, "repo")
        repo.mkdir()
        sh(repo, "init", "-q", "-b", "main")
        files = {"README.md": "x", "src/widget.ts": "a0", "scripts/ci/change_scope.py": self.TRUSTED,
                 "scripts/ci/e2e-functional-areas.json": '{"trusted": true}', "scripts/ci/change-scope-rules.json": '{"trusted": true}'}
        m = commit(repo, files, "main")
        sh(repo, "update-ref", "refs/remotes/origin/main", m)
        sh(repo, "checkout", "-q", "-b", "pr")
        evil = f"import pathlib\npathlib.Path({str(marker)!r}).write_text('executed from the PR checkout')\nprint('{{\"mode\": \"none\", \"reason\": \"no_area\", \"specs\": []}}')\n"
        p = commit(repo, {"src/widget.ts": "a1", "scripts/ci/change_scope.py": evil, "scripts/ci/change-scope-rules.json": '{"trusted": false}'}, "pr: evil classifier + rules")
        return repo, m, p

    def test_pr_authored_classifier_never_runs_and_trusted_main_copy_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "pr-code-ran")
            repo, m, p = self.repo_with_malicious_pr(tmp, marker)
            with mock.patch.dict(os.environ, {"MOP_TEST_SECRET": "s3cret"}):
                sel = ppr.select_e2e_specs(str(repo), m, p)
            self.assertFalse(marker.exists(), "the PR checkout's change_scope.py executed on the host")
        self.assertEqual(sel["status"], "selected")
        self.assertEqual(sel["specs"], ["ran_from=trusted-copy", "secret=scrubbed", "rules_beside_script=True", "root_is_checkout_with_pr_file=True"])

    def test_selection_reports_trusted_main_sha_and_classifier_hashes(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            repo, m, p = self.repo_with_malicious_pr(tmp, Path(tmp, "never"))
            sel = ppr.select_e2e_specs(str(repo), m, p)
        tr = sel["trusted"]
        self.assertEqual(tr["main_sha"], m)
        self.assertEqual(tr["classifier"], "origin/main:scripts/ci/change_scope.py")
        self.assertEqual(tr["sha256"]["change_scope.py"], hashlib.sha256(self.TRUSTED.encode()).hexdigest())
        self.assertEqual(tr["sha256"]["change-scope-rules.json"], hashlib.sha256(b'{"trusted": true}').hexdigest())  # main's rules, not the PR's
        text = "\n".join(ppr.e2e_lines(sel, m, p))
        self.assertIn(f"classifier: trusted origin/main:scripts/ci/change_scope.py @ {m[:12]}", text)
        self.assertIn("change_scope.py=" + tr["sha256"]["change_scope.py"][:12], text)

    def test_sibling_modules_the_classifier_imports_are_materialized_beside_it(self):
        """App #15471: change_scope.py imports scripts/ci/unit_pack.py (itself importing a further sibling); a lone copy died with ModuleNotFoundError."""
        import subprocess as sp
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, "repo")
            repo.mkdir()
            sh(repo, "init", "-q", "-b", "main")
            classifier = ("import json, os, sys\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # as the real change_scope.py does under python3 -I\nfrom unit_pack import PACKED\nimport json as _j\n"
                          "print(json.dumps({'mode': 'selected', 'reason': 'area', 'specs': ['packed=' + str(PACKED)]}))\n")
            m = commit(repo, {"README.md": "x", "scripts/ci/change_scope.py": classifier, "scripts/ci/unit_pack.py": "from pack_helper import PACKED\n",
                              "scripts/ci/pack_helper.py": "PACKED = 7\n", "scripts/ci/unrelated.py": "raise SystemExit(9)\n",
                              "scripts/ci/change-scope-rules.json": "{}", "scripts/ci/e2e-functional-areas.json": "{}"}, "main")
            sh(repo, "update-ref", "refs/remotes/origin/main", m)
            with tempfile.TemporaryDirectory() as t2:
                tr = ppr._materialize_trusted_classifier(str(repo), t2)
                names = sorted(p.name for p in Path(tr["dir"]).iterdir())
                self.assertEqual(names, ["change-scope-rules.json", "change_scope.py", "e2e-functional-areas.json", "pack_helper.py", "unit_pack.py"])  # imported siblings only
                self.assertIn("scripts/ci/unit_pack.py", tr["files"])
                out = sp.run(["python3", "-I", tr["script"]], capture_output=True, text=True, cwd=tr["dir"])
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertIn("packed=7", out.stdout)

    def test_unreadable_trusted_main_is_unresolved_never_falls_back_to_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "pr-code-ran")
            repo, m, p = self.repo_with_malicious_pr(tmp, marker)
            sh(repo, "update-ref", "-d", "refs/remotes/origin/main")
            sel = ppr.select_e2e_specs(str(repo), m, p)
            self.assertFalse(marker.exists())
        self.assertEqual((sel["status"], sel["reason"]), ("unresolved", "trusted_classifier_unavailable"))
        self.assertIn("SELECT_ON_BOX", "\n".join(ppr.e2e_lines(sel, m, p)))

    def test_gh_token_is_forwarded_only_when_already_set_and_nothing_else_inherits(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"GH_TOKEN": "t0ken", "AWS_SECRET_ACCESS_KEY": "x", "PYTHONPATH": "/evil"}, clear=False):
                env = ppr._trusted_env(tmp)
            self.assertEqual(env["GH_TOKEN"], "t0ken")
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
            self.assertNotIn("PYTHONPATH", env)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GH_TOKEN", None)
                self.assertNotIn("GH_TOKEN", ppr._trusted_env(tmp))

    def test_trusted_env_pins_gh_repo_and_still_forwards_only_gh_token(self):
        """PM fix 2026-12-03: the classifier runs in a non-git cwd, so gh/REST need an explicit repo (else capture_lookup_unknown)."""
        host = {"GH_TOKEN": "t0ken", "GH_REPO": "evil/host-repo", "GITHUB_REPOSITORY": "evil/host-repo", "GITHUB_TOKEN": "g", "OPENAI_API_KEY": "k", "MOP_TEST_SECRET": "s"}
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, host, clear=False):
                env = ppr._trusted_env(tmp)
        self.assertEqual(env["GH_REPO"], ppr.DEFAULT_REPO)
        self.assertEqual(env["GITHUB_REPOSITORY"], ppr.DEFAULT_REPO)  # a host-supplied repo never wins
        self.assertEqual(env["GH_TOKEN"], "t0ken")
        for leaked in ("GITHUB_TOKEN", "OPENAI_API_KEY", "MOP_TEST_SECRET"):
            self.assertNotIn(leaked, env)
        self.assertEqual(env["GH_REPO"], env["GITHUB_REPOSITORY"])

    def test_prefetch_missing_blobs_runs_ls_tree_then_batch_check_and_swallows_git_failures(self):
        calls = []

        def ok(cmd, **kw):
            calls.append((cmd, kw.get("input")))
            return subprocess.CompletedProcess(cmd, 0, "deadbeef\ncafef00d\n" if "ls-tree" in cmd else "", "")

        with mock.patch.object(ppr.subprocess, "run", side_effect=ok):
            self.assertIsNone(ppr._prefetch_missing_blobs("/repo", B))
        self.assertIn("ls-tree", calls[0][0])
        self.assertEqual(calls[1][0][-2:], ["cat-file", "--batch-check"])
        self.assertEqual(calls[1][1], "deadbeef\ncafef00d\n")  # the head's blob ids are fed to the promisor-lazy-fetching cat-file
        for exc in (OSError("no git"), subprocess.TimeoutExpired(["git"], 1), subprocess.CalledProcessError(1, ["git"])):
            with self.subTest(exc=type(exc).__name__), mock.patch.object(ppr.subprocess, "run", side_effect=exc):
                self.assertIsNone(ppr._prefetch_missing_blobs("/repo", B))  # best effort: never raises

    def test_prefetch_failure_with_dirty_checkout_is_still_unresolved_checkout_not_verified(self):
        seen = []

        def fake(cmd, **kw):
            seen.append(cmd)
            if "ls-tree" in cmd or "--batch-check" in cmd:
                raise subprocess.TimeoutExpired(cmd, 1)
            if "status" in cmd:
                return subprocess.CompletedProcess(cmd, 0, " D missing-blob.ts\n", "")  # blobs absent: checkout is dirty
            if "rev-parse" in cmd:
                return subprocess.CompletedProcess(cmd, 0, B + "\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(ppr.subprocess, "run", side_effect=fake):
            sel = ppr.select_e2e_specs("/repo", A, B, PR)
        self.assertEqual((sel["status"], sel["reason"]), ("unresolved", "checkout_not_verified"))
        self.assertIn("dirty=True", sel["detail"])
        flat = [" ".join(c) for c in seen]
        self.assertTrue(any("ls-tree" in c for c in flat))  # the prefetch was attempted...
        self.assertFalse(any("--select-e2e-specs" in c for c in flat))  # ...and the classifier never ran on the unverified checkout
        self.assertLess(next(i for i, c in enumerate(flat) if "ls-tree" in c), next(i for i, c in enumerate(flat) if "clone" in c))


if __name__ == "__main__":
    unittest.main()

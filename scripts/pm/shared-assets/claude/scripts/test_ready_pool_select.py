#!/usr/bin/env python3
"""Unit tests for ready_pool_select.py (Rajiv C0ALZJHGE49 ts 1793202340.562609).

Run: python3 -m unittest ~/.claude/scripts/test_ready_pool_select.py  (stdlib only)
"""

from contextlib import closing
import http.client
import os
import importlib.util
import pathlib
import unittest
import json
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

CLAUDE_BINARY = "/home/sutra/.npm-global/bin/claude" if sys.platform.startswith("linux") else "/opt/homebrew/bin/claude"

# The live selector reads ~/.claude/state/gh-graphql-cache. main() stores whatever issues it
# ranked there, fixtures included (issue 21: t100..t104 poisoned the live cache on 4 Dec).
# Resolve the real dir BEFORE isolation so a test can prove it stayed untouched.
REAL_CACHE_DIR = pathlib.Path.home() / ".claude" / "state" / "gh-graphql-cache"

_spec = importlib.util.spec_from_file_location(
    "ready_pool_select", pathlib.Path(__file__).with_name("ready_pool_select.py"))
rps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rps)
_DEFAULT_LEDGER_RELATIVE = rps.PM_OPS_DB.relative_to(pathlib.Path.home())


def _create_empty_ledger(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE obligations (id INTEGER, kind TEXT, target_type TEXT, "
                     "target_id TEXT, pr INTEGER, issue INTEGER, title TEXT, status TEXT, owner TEXT)")


def setUpModule():
    # This unittest module is outside the scripts/pm/tests cache isolation conftest.
    tmp = tempfile.TemporaryDirectory(prefix="rps-test-")
    unittest.addModuleCleanup(tmp.cleanup)
    root = pathlib.Path(tmp.name)
    ledger = root / "pm-ops.db"
    _create_empty_ledger(ledger)
    for patcher in (patch.dict(os.environ, {"GH_BUDGET_CACHE": str(root / "gh-graphql-cache")}),
                    patch.object(rps, "PM_OPS_DB", ledger)):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


def issue(n, labels, created="2026-10-01T00:00:00Z", body=""):
    # Ranking fixtures are valid contracts; individual tests override fields
    # to exercise the actual exclusion/priority behavior.
    import re
    priority = next((p for p in labels if p in rps.PRIORITY_RANK), "P1")
    fields = {"priority": priority, "lane": "editor", "branch_slug": "bounded-repair",
              "ac_summary": "Preserve current work through the owning boundary.",
              "claimable_slot_type": "dev", "work_type": "app-code",
              "blockers": "#999999" if "pm-blocked:dependency" in labels else "none"}
    match = rps.READY_POOL_RE.search(body)
    if match:
        fields.update(dict(re.findall(r"(?m)^\s*([a-z_]+):\s*(.*?)\s*$", match.group(1))))
        body = body[:match.start()] + body[match.end():]
    body = "<!-- ready-pool:\n" + "\n".join(f"{k}: {v}" for k, v in fields.items()) + "\n-->\n" + body + """
<!-- qa-proof-schema: 1 -->
## Acceptance criteria
1. AC-1: Preserve current work through the owning boundary.
   - Surface: nonvisual
   - QA reachability: deterministic
   - Required proof: integration
## Issue Contract Ledger
| Contract row | Requirement |
| --- | --- |
| Positive AC | Preserve current work through the owning boundary. |
| Negative AC | Never lose valid edits or newer bytes. |
| Forbidden implementation | Never weaken the save admission guard. |
| Determinism | Fixed identity and controlled boundary ordering. |
| Required proof | Owning integration covers accepted and refused saves. |
"""
    return {"number": n, "title": f"t{n}", "labels": [{"name": l} for l in labels],
            "createdAt": created, "body": body}


class HoldCompatibilityTests(unittest.TestCase):
    def test_transitive_header_and_native_discovery_for_all_hold_forms(self):
        forms = (
            (["pm-blocked:dependency"], ""),
            (["sub:waiting-on-issue"], ""),
            ([], "holds: waiting-on-issue\n"),
            (["pm-blocked:dependency", "sub:waiting-on-issue"], "holds: dependency\n"),
        )
        for labels, header in forms:
            with self.subTest(labels=labels, header=header):
                node = {"number": 902, "is_pr": False, "state": "OPEN", "merged_at": None,
                        "labels": labels, "body": f"<!-- ready-pool:\n{header}blockers: #903\n-->\n#902 blocks #999"}
                with patch.object(rps, 'node_satisfied', return_value=False):
                    self.assertEqual(rps.declared_deps(node), [(903, "default")])
                leaf = {"number": 903, "is_pr": False, "state": "OPEN", "merged_at": None,
                        "labels": [], "body": ""}
                root = {"number": 901, "is_pr": False, "state": "OPEN", "merged_at": None,
                        "labels": [], "body": ""}
                all_nodes = {901: root, 902: node, 903: leaf}
                with (patch.object(rps, "graphql_details", side_effect=lambda nums: ({n: all_nodes[n] for n in nums}, 0)),
                      patch.object(rps, '_prefetch_native_batch', side_effect=lambda nums: {n: ([(904, 'default')] if n == 902 else []) for n in nums}),
                      patch.object(rps, 'node_satisfied', return_value=False)):
                    all_nodes[904] = {**leaf, 'number': 904}
                    graph, failures = rps.fetch_dependency_graph([{"issue": 901, "open_dependencies": [{"number": 902, "kind": "default"}]}])
                self.assertEqual(failures, 0)
                self.assertIn(903, graph)
                self.assertIn(904, graph)

    def test_native_lookup_failure_does_not_clear_resolved_header(self):
        for native in (None, []):
            with self.subTest(native=native):
                row = issue(901, ["P1", "status:todo", "sub:waiting-on-issue"], body=(
                    "<!-- ready-pool:\nblockers: #902\nholds: waiting-on-issue\n-->"))
                candidate = rps.candidate(row, "new_issue")
                rps.evaluate_dependency(candidate, {('native', 901): native, (902, 'default'): (True, 'CLOSED')})
                self.assertEqual(candidate.get('dependency_unblocked', False), native == [])
                if native is None:
                    self.assertEqual(candidate['dependency_reason'], 'LOOKUP_FAILED')
                    self.assertTrue(rps.is_gated(candidate))

    def test_old_new_and_mixed_holds_across_dependency_states(self):
        forms = (
            (["pm-blocked:dependency"], "dependency"),
            (["sub:waiting-on-issue"], "waiting-on-issue"),
            (["pm-blocked:dependency", "sub:waiting-on-issue"], "sub:waiting-on-issue"),
        )
        for labels, hold in forms:
            for state in ("open", "cleared_other_hold", "incomplete_contract"):
                with self.subTest(labels=labels, state=state):
                    extra = "; external" if state == "cleared_other_hold" else ""
                    row = issue(901, ["P1", "status:todo", *labels], body=(
                        f"<!-- ready-pool:\nblockers: #902\nholds: {hold}{extra}\n-->"))
                    if state == "incomplete_contract":
                        row["body"] = "<!-- ready-pool:\nclaimable_slot_type: dev\n-->"
                    if state == "incomplete_contract":
                        self.assertTrue(rps.contract_reasons(row))
                        continue
                    candidate = rps.candidate(row, "new_issue")
                    resolved = state == "cleared_other_hold"
                    rps.evaluate_dependency(candidate, {('native', 901): [], (902, "default"): (resolved, "CLOSED" if resolved else "OPEN")}, offline=False)
                    self.assertFalse(candidate.get("dependency_unblocked", False))
                    if resolved:
                        self.assertIn("pm-blocked:external", candidate["blocking_labels"])
                        self.assertEqual(candidate.get("dependency_reason"), "other_blocking_labels")
                        self.assertIsNone(rps.classify(row))
                    else:
                        self.assertEqual(rps.classify(row), "new_issue")
                        self.assertTrue(candidate.get("open_dependencies"))


class DispatchContentTests(unittest.TestCase):
    def test_pm_owned_incidents_and_non_dev_need_investigation(self):
        for header in (
            "claimable_slot_type: pm-hotfix\nowner: PM\ndisposition: PM_OWNED BLOCKED_INVESTIGATION",
            "claimable_slot_type: dev\nlane: PM\ndisposition: READY",
            "claimable_slot_type: dev\ndisposition: PARKED_NO_CAUSAL_CHAIN",
            "claimable_slot_type: dev\ndisposition: DEFERRED_FOR_DECISION",
            "claimable_slot_type: none\ndisposition: NEEDS_INVESTIGATION",
        ):
            with self.subTest(header=header):
                row = issue(11310, ["P1", "status:todo"], body=f"<!-- ready-pool:\n{header}\n-->")
                self.assertIsNone(rps.classify(row))

    def test_dev_with_pm_routing_owner_remains_eligible(self):
        row = issue(12944, ["P1", "status:todo"], body="<!-- ready-pool:\nowner: Dhruva PM\ndisposition: READY\n-->")
        self.assertEqual(rps.classify(row), "new_issue")

    def test_dev_no_product_code_change_is_eligible(self):
        row = issue(11890, ["P1", "status:todo"])
        row["body"] = row["body"].replace("AC-1: Preserve current work through the owning boundary.", "AC-1: No product code change in this slice.")
        self.assertEqual(rps.classify(row), "new_issue")

    def test_quoted_and_aliased_dev_is_eligible(self):
        row = issue(11891, ["P1", "status:todo"])
        row["body"] = row["body"].replace("claimable_slot_type: dev", 'slot_type: "dev"')
        self.assertEqual(rps.classify(row), "new_issue")

    def test_last_header_controls_dispatch(self):
        row = issue(11892, ["P1", "status:todo"])
        row["body"] = '<!-- ready-pool:\nclaimable_slot_type: pm\ndisposition: PARKED\n-->\n' + row["body"]
        self.assertEqual(rps.classify(row), "new_issue")
        row["body"] += '\n<!-- ready-pool:\nclaimable_slot_type: pm\ndisposition: PARKED\n-->'
        self.assertIsNone(rps.classify(row))

    def test_ready_header_not_blocked_by_stale_or_negated_comments(self):
        row = issue(12063, ["P1", "status:todo"])
        row["comments"] = [{"body": "PM parked this previously"}, {"body": "not blocked"}]
        self.assertEqual(rps.dispatch_content_refusals(row), [])
        self.assertEqual(rps.classify(row), "new_issue")

    def test_clean_dev_and_light_candidate_remain_eligible(self):
        row = issue(12052, ["P1", "status:todo"])
        self.assertEqual(rps.classify(row), "new_issue")
        for body in (None, "", "   "):
            row["body"] = body
            self.assertIsNone(rps.classify(row))
        del row["body"]
        self.assertIsNone(rps.classify(row))
        self.assertEqual(rps.classify(row, light=True), "new_issue")


class RankTests(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(rps, 'prefetch_dependencies'),
                  patch.object(rps, 'native_dependencies', return_value=[])):
            p.start()
            self.addCleanup(p.stop)

    def test_priority_beats_class_and_age(self):
        issues = [
            issue(1, ["P2", "status:qa-rework"], "2026-01-01T00:00:00Z"),  # old P2 rework
            issue(2, ["P1", "status:todo"], "2026-10-20T00:00:00Z"),      # newer P1 new_issue
            issue(3, ["P0", "status:todo"], "2026-10-27T00:00:00Z"),      # newest P0
        ]
        self.assertEqual([c["issue"] for c in rps.rank_candidates(issues)], [3, 2, 1])

    def test_tie_rework_before_new_then_age(self):
        issues = [
            issue(10, ["P1", "status:todo"], "2026-09-01T00:00:00Z"),
            issue(11, ["P1", "status:todo", "pm-state:qa-failed-rework"], "2026-10-25T00:00:00Z"),
            issue(12, ["P1", "status:todo"], "2026-08-01T00:00:00Z"),
        ]
        self.assertEqual([c["issue"] for c in rps.rank_candidates(issues)], [11, 12, 10])

    def test_exclusions(self):
        issues = [
            issue(20, ["P0", "status:todo", "pm-blocked:product"]),
            issue(21, ["P0", "status:todo", "slot:3"]),
            issue(22, ["P0", "status:in-progress"]),
            issue(23, ["P0", "status:todo", "pm-nonclaimable:tracking"]),
            issue(24, ["P0", "status:backlog"]),
            issue(25, ["P0", "status:todo"], body="<!-- ready-pool:\nclaimable_slot_type: pm-direct\n-->"),
            issue(26, ["P2", "status:todo"]),
        ]
        self.assertEqual([c["issue"] for c in rps.rank_candidates(issues)], [26])

    def test_unlabelled_priority_falls_back_to_ready_pool_then_last(self):
        issues = [
            issue(30, ["status:todo"]),
            issue(31, ["status:todo"], body="<!-- ready-pool:\npriority: P1\n-->"),
            issue(32, ["P2", "status:todo"]),
        ]
        self.assertEqual([c["issue"] for c in rps.rank_candidates(issues)], [32])

    def test_label_wins_over_stale_ready_pool_priority(self):
        issues = [issue(40, ["P2", "status:todo"], body="<!-- ready-pool:\npriority: P1\n-->"),
                  issue(41, ["P1", "status:todo"], "2026-10-28T00:00:00Z")]
        self.assertEqual([c["issue"] for c in rps.rank_candidates(issues)], [41])

    def test_rework_only_and_extra_rows(self):
        issues = [issue(50, ["P0", "status:todo"]), issue(51, ["P2", "status:qa-rework"]),
                  issue(52, ["P1", "status:todo"])]  # eligible source for the explicit rework lane
        extra = [{"issue": 52, "class": "rework", "priority": "P1", "pr": 900}]
        ranked = rps.rank_candidates(issues, extra, rework_only=True)
        self.assertEqual([c["issue"] for c in ranked], [52, 51])
        self.assertEqual(ranked[0]["pr"], 900)


class CheckAndReasonTests(unittest.TestCase):
    def test_check_refuses_p2_new_issue_while_p1_ready(self):
        ranked = rps.rank_candidates([issue(60, ["P2", "status:todo"]), issue(61, ["P1", "status:todo"])], offline=True)
        res = rps.check_pick(60, ranked)
        self.assertEqual(res["status"], "PRIORITY_INVERSION")
        self.assertEqual(res["should_take"]["issue"], 61)

    def test_check_allows_p2_when_no_p0_p1_and_logs_reason(self):
        ranked = rps.rank_candidates([issue(70, ["P2", "status:todo"]), issue(71, ["P3", "status:todo"])], offline=True)
        res = rps.check_pick(70, ranked)
        self.assertEqual(res["status"], "ok")
        self.assertIn("no ready P0/P1", res["priority_reason"])

    def test_check_allows_same_tier_older_skip_and_p1_has_no_reason(self):
        ranked = rps.rank_candidates([issue(80, ["P1", "status:todo"], "2026-01-01T00:00:00Z"),
                                      issue(81, ["P1", "status:todo"], "2026-10-01T00:00:00Z")], offline=True)
        res = rps.check_pick(81, ranked)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["priority_reason"], "")

    def test_check_not_eligible(self):
        self.assertEqual(rps.check_pick(999, [])["status"], "not_eligible")


GATED_BODY = ("<!-- ready-pool:\npriority: P0\ngate: dependency:#12000\n"
              "wake_condition: #12000 merged\ndisposition: READY_GATED\n-->")


class GatedDependencyTests(unittest.TestCase):
    def setUp(self):
        real_run = subprocess.run
        def lookup(cmd, **kwargs):
            if any(str(part).endswith("validate-issue-contract-ledger.py") for part in cmd):
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess([], 0, json.dumps({"state": "open"}), "")
        for p in (patch.object(rps, "load_open_prs", return_value=[]),
                  patch.object(rps, 'prefetch_dependencies'),
                  patch.object(rps, 'native_dependencies', return_value=[]),
                  patch.object(rps, 'graphql_nodes', side_effect=lambda nums, **kw: {n: {'state': 'OPEN'} for n in nums}),
                  patch.object(rps.subprocess, "run", side_effect=lookup)):
            p.start()
            self.addCleanup(p.stop)
        self.issues = [
            issue(100, ["P0", "status:todo", "pm-blocked:dependency"], body=GATED_BODY),
            issue(101, ["P1", "status:todo", "pm-blocked:dependency"]),   # non-P0 dependency wait: visible, not assignable
            issue(102, ["P0", "status:todo", "pm-blocked:pm-gate", "slot:2"]),  # on a slot: dropped
            issue(103, ["P0", "status:backlog", "pm-blocked:dependency"]),      # EXCLUDE_LABELS: dropped
            issue(104, ["P2", "status:todo"]),
        ]

    def test_gated_p0_listed_not_picked(self):
        ranked = rps.rank_candidates(self.issues)
        gated = rps.gated_p0_candidates(self.issues)
        self.assertEqual([c["issue"] for c in ranked], [104])
        self.assertEqual([c["issue"] for c in gated], [100, 101])
        self.assertEqual(gated[0]["gate"], "dependency:#12000")
        self.assertEqual(gated[0]["wake_condition"], "#12000 merged")
        self.assertEqual(gated[0]["blocking_labels"], ["pm-blocked:dependency"])

    def test_check_gated_p0_returns_gated(self):
        res = rps.check_pick(100, rps.rank_candidates(self.issues), rps.gated_p0_candidates(self.issues))
        self.assertEqual(res["status"], "DEPENDENCY_OPEN")
        self.assertEqual(res["gate"], "dependency:#12000")

    def test_lower_pick_with_only_gated_p0_is_not_inversion(self):
        ranked = rps.rank_candidates(self.issues)
        res = rps.check_pick(104, ranked, rps.gated_p0_candidates(self.issues))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(rps.priority_inversions([{"slot": 1, "occupied": True, "issue": 104}],
                                                 {104: 2}, ranked), [])

    def test_extra_row_cannot_ungate(self):
        ranked = rps.rank_candidates(self.issues, [{"issue": 100, "class": "rework", "priority": "P0"}])
        self.assertNotIn(100, [c["issue"] for c in ranked])

    def test_main_exit_codes(self):
        import io, contextlib
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            fixture = root / "issues.json"
            fixture.write_text(json.dumps(self.issues))
            args = ["--issues-json", str(fixture)]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(rps.main([*args, "--check", "100"]), 4)
                self.assertEqual(rps.main([*args, "--check", "104"]), 0)
                self.assertEqual(rps.main(args), 0)
            last = json.loads(out.getvalue().split("\n", 2)[2])
            self.assertEqual(last["pick"]["issue"], 104)
            self.assertEqual([g["issue"] for g in last["gated_p0"]], [100])

            unreadable = root / "not-sqlite.db"
            unreadable.write_text("not a database")
            for ledger in (root / "missing.db", unreadable):
                with self.subTest(ledger=ledger.name), patch.object(rps, "PM_OPS_DB", ledger), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(rps.main([*args, "--check", "104"]), 4)
                    verdict = json.loads(out.getvalue())
                    self.assertEqual(verdict["status"], "UNAVAILABLE")
                    self.assertIsNone(verdict["pick"])
            self.assertFalse((root / "missing.db").exists())


class InversionTests(unittest.TestCase):
    def test_flags_p2_slot_while_p0_ready(self):
        ranked = rps.rank_candidates([issue(90, ["P0", "status:todo"])], offline=True)
        slots = [{"slot": 1, "occupied": True, "issue": 11462},
                 {"slot": 2, "occupied": True, "issue": 500},
                 {"slot": 3, "occupied": False}]
        out = rps.priority_inversions(slots, {11462: 2, 500: 1}, ranked)
        self.assertEqual(len(out), 1)
        self.assertIn("PRIORITY_INVERSION S1 on #11462 (P2)", out[0])
        self.assertIn("P0 #90", out[0])

    def test_no_flag_when_p0_already_on_a_slot_or_none_ready(self):
        ranked = rps.rank_candidates([issue(90, ["P0", "status:todo"])], offline=True)
        slots = [{"slot": 1, "occupied": True, "issue": 90}, {"slot": 2, "occupied": True, "issue": 11462}]
        self.assertEqual(rps.priority_inversions(slots, {11462: 2, 90: 0}, ranked), [])
        self.assertEqual(rps.priority_inversions(slots, {11462: 2}, []), [])

    def test_unknown_priority_lane_not_flagged(self):
        ranked = rps.rank_candidates([issue(90, ["P0", "status:todo"])], offline=True)
        slots = [{"slot": 4, "occupied": True, "issue": 777}]
        self.assertEqual(rps.priority_inversions(slots, {}, ranked), [])


class AuthoritativeDependencyTests(unittest.TestCase):
    def test_self_reference_excluded_from_header_and_native(self):
        c = {'issue': 15700, 'blockers': '#15700, #15685',
             'blocking_labels': ['pm-blocked:dependency'],
             'comment_text': '#15456 is now linked as blocked by #15700'}
        cache = {('native', 15700): [(15700, 'default'), (15685, 'default')],
                 (15685, 'default'): (True, 'CLOSED'), ('state', 15685): 'CLOSED'}
        rps.evaluate_dependency(c, cache)
        self.assertEqual(c['dependencies'], [{'number': 15685, 'kind': 'default'}])
        self.assertTrue(c['dependency_unblocked'])

    def test_comment_a_blocked_by_b_is_not_authoritative(self):
        c = {'issue': 101, 'blockers': 'none', 'blocking_labels': ['pm-blocked:dependency'],
             'comment_text': '#101 blocked by #102'}
        rps.evaluate_dependency(c, {('native', 101): []})
        self.assertEqual(c['dependency_reason'], 'no_dependency_declared')
        self.assertNotIn('dependencies', c)
        self.assertTrue(rps.is_gated(c))

    def test_transitive_parse_failure_marks_graph_incomplete(self):
        nodes = {101: {'number': 101, 'is_pr': False, 'state': 'OPEN', 'body': '', 'labels': []},
                 102: {'number': 102, 'is_pr': False, 'state': 'OPEN', 'body': '<!-- ready-pool:\\nblockers: unknown\\n-->'.replace('\\n', '\n'), 'labels': []}}
        with (patch.object(rps, 'graphql_details', side_effect=lambda nums: ({n: nodes[n] for n in nums}, 0)),
              patch.object(rps, '_prefetch_native_batch', side_effect=lambda nums: {n: [] for n in nums}),
              patch.object(rps, 'node_satisfied', return_value=False)):
            graph, failures = rps.fetch_dependency_graph([{'issue': 101, 'open_dependencies': [{'number': 102, 'kind': 'default'}]}])
        self.assertEqual(failures, 1)
        self.assertTrue(graph[102]['_dependency_error'])


class ParseDependenciesTests(unittest.TestCase):
    """Regression tests for the two defects that gated 27 issues as `unparsed_wake_condition`.

    Defect 1: `fullmatch` was applied to `blockers` AND `wake_condition`, but `wake_condition`
              is prose, so it always returned None and hid a well-formed blockers list.
    Defect 2: a prose blocker naming a real issue (`#11785 slice A merged; ...`) was treated as
              unparseable instead of yielding that issue.
    """

    def test_prose_wake_does_not_hide_structured_blockers(self):
        self.assertEqual(rps.parse_dependencies("#12773", "Merge of #12773"), [(12773, "default")])

    def test_prose_blocker_yields_its_references(self):
        text = "#11785 slice A merged; #11891 billing design (CTO review)"
        refs = rps.parse_dependencies(text, "")
        self.assertEqual(refs, [(11785, "merge"), (11891, "default")])
        self.assertEqual(rps.header_dependencies(text), refs)
        self.assertIsNone(rps.header_dependencies('#101 blocked by #102'))
        self.assertIsNone(rps.header_dependencies('#101 blocks #102'))

    def test_parent_umbrella_ref_is_context_not_dependency(self):
        refs = rps.parse_dependencies(
            "PR #12507 (Part of #12504) merge; PM split ruling 2026-11-02", "")
        self.assertEqual(refs, [(12507, "merge")])

    def test_wake_prose_without_refs_parses_empty(self):
        self.assertEqual(rps.parse_dependencies("", "none"), [])

    def test_blocker_prose_naming_no_ref_stays_unparseable(self):
        # A real dependency we cannot see must not silently become assignable.
        self.assertIsNone(rps.parse_dependencies(
            "CTO product decision ts 1793358878.091759 unanswered", ""))

    def test_blocked_label_with_no_declared_dependency_is_not_assignable(self):
        for blockers, wake in (("", ""), ("none", "none")):
            c = {"blockers": blockers, "wake_condition": wake, "blocking_labels": ["pm-blocked:dependency"]}
            rps.evaluate_dependency(c, {}, offline=True)
            self.assertEqual(c["dependency_reason"], "no_dependency_declared")
            self.assertNotIn("dependency_unblocked", c)


class ShippedProseWakeCaseTests(unittest.TestCase):
    """The exact blocker text from issue #12362 and #12791 that gated them before the fix."""

    def setUp(self):
        for p in (patch.object(rps, "load_open_prs", return_value=[]),
                  patch.object(rps.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, json.dumps({"state": "open"}), ""))):
            p.start()
            self.addCleanup(p.stop)

    def test_shipped_header_remains_parseable(self):
        c = {"issue": 12362, "blockers": "PR #12507 (Part of #12504) merge; PM split ruling 2026-11-02",
             "wake_condition": "#12507 server-fencing gate ACTIVATED",
             "blocking_labels": ["pm-blocked:dependency"]}
        rps.evaluate_dependency(c, {('native', 12362): [], (12507, 'merge'): (False, 'OPEN')})
        self.assertEqual([d['number'] for d in c['dependencies']], [12507])

    def test_unparseable_header_fails_closed(self):
        c = {"issue": 12362, "blockers": "#12507; unknown blocker",
             "blocking_labels": ["pm-blocked:dependency"]}
        rps.evaluate_dependency(c, {('native', 12362): []})
        self.assertEqual(c.get("dependency_reason"), "dependency_parse_error")
        self.assertTrue(rps.is_gated(c))


class IssueLabelCompatibilityTests(unittest.TestCase):
    def test_dependency_only_old_and_new_representations_match(self):
        old = issue(300, ["P0", "status:todo", "pm-blocked:dependency"])
        new = issue(300, ["P0", "status:todo", "sub:waiting-on-issue"],
                    body="<!-- ready-pool:\nblockers: #999999\nholds: dependency\n-->")
        self.assertEqual(rps.classify(old), rps.classify(new))
        self.assertEqual(rps.blocking_labels(rps._labels(old), old),
                         rps.blocking_labels(rps._labels(new), new))

    def test_dependency_cleared_but_another_hold_remains(self):
        item = issue(301, ["P0", "status:blocked", "sub:external", "pm-blocked:dependency"],
                     body="<!-- ready-pool:\nholds: dependency, external\n-->")
        self.assertIsNone(rps.classify(item))
        self.assertEqual(rps.blocking_labels(rps._labels(item), item),
                         ["pm-blocked:dependency", "pm-blocked:external"])

    def test_dependency_cleared_pm_gate_still_blocks(self):
        before = issue(304, ["P0", "status:blocked", "sub:pm-gate", "pm-blocked:dependency",
                             "pm-blocked:pm-gate"],
                       body="<!-- ready-pool:\nholds: dependency, pm-gate\n-->")
        after = issue(304, ["P0", "status:blocked", "sub:pm-gate", "pm-blocked:pm-gate"],
                      body="<!-- ready-pool:\nholds: pm-gate\n-->")
        self.assertIsNone(rps.classify(before))
        self.assertIsNone(rps.classify(after))
        self.assertEqual(rps.blocking_labels(rps._labels(after), after), ["pm-blocked:pm-gate"])

    def test_incomplete_contract_stays_unassignable(self):
        item = issue(302, ["P1", "status:todo", "sub:waiting-on-issue"], body="")
        self.assertEqual(rps.rank_candidates([item]), [])

    def test_dependency_only_hold_must_be_todo_not_blocked(self):
        item = issue(303, ["P0", "status:blocked", "sub:waiting-on-issue"],
                     body="<!-- ready-pool:\nholds: dependency\n-->")
        self.assertIsNone(rps.classify(item))


class GraphQLTransportRetryTests(unittest.TestCase):
    """A truncated TLS read must retry, not abort the whole selection.

    Regression for the 2026-11-11 21:08 IST host restart: graphql_http raised
    http.client.IncompleteRead (a HTTPException, not an OSError) straight out of
    _paginate_issues, so every slot assignment failed with a traceback.
    """

    def setUp(self):
        # These tests stub the transport; never let them write fixture issues into the
        # shared GitHub cache that live selection reads.
        patcher = patch.dict(os.environ, {"GH_BUDGET_DISABLE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _query(self, page_size=100):
        return ("query($cursor:String){repository(owner:\"Scribie\",name:\"heydonna-app\"){"
                f"issues(first:{page_size},after:$cursor,states:OPEN){{"
                "totalCount nodes{number} pageInfo{hasNextPage endCursor}}}}}")

    def _resp(self, payload):
        body = json.dumps(payload).encode()

        class R:
            def read(self_inner):
                return body

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False
        return R()

    def test_incomplete_read_is_retried_and_succeeds(self):
        calls = []

        def flaky(req, timeout=None):
            calls.append(req.data)
            if len(calls) == 1:
                raise http.client.IncompleteRead(b'{"data"', 12)
            return self._resp({"data": {"ok": True}})

        with patch.object(rps.urllib.request, "urlopen", side_effect=flaky), \
             patch.object(rps, "_github_token", return_value="x"), \
             patch.object(rps, "sleep", lambda s: None):
            out = rps.graphql_http(self._query(), timeout=5)
        self.assertEqual(out, {"data": {"ok": True}})
        self.assertEqual(len(calls), 2, "first short read must be retried once")

    def test_connection_reset_and_urlerror_are_retried(self):
        for exc in (ConnectionResetError("reset"), rps.urllib.error.URLError("boom")):
            calls = []

            def flaky(req, timeout=None, _exc=exc):
                calls.append(req.data)
                if len(calls) == 1:
                    raise _exc
                return self._resp({"data": {"ok": True}})

            with patch.object(rps.urllib.request, "urlopen", side_effect=flaky), \
                 patch.object(rps, "_github_token", return_value="x"), \
                 patch.object(rps, "sleep", lambda s: None):
                self.assertEqual(rps.graphql_http(self._query(), timeout=5), {"data": {"ok": True}})
            self.assertEqual(len(calls), 2)

    def test_retry_shrinks_page_size(self):
        seen = []

        def flaky(req, timeout=None):
            seen.append(req.data.decode())
            if len(seen) == 1:
                raise http.client.IncompleteRead(b'{"data"', 12)
            return self._resp({"data": {"ok": True}})

        with patch.object(rps.urllib.request, "urlopen", side_effect=flaky), \
             patch.object(rps, "_github_token", return_value="x"), \
             patch.object(rps, "sleep", lambda s: None):
            rps.graphql_http(self._query(100), timeout=5)
        self.assertIn("first:100", seen[0])
        self.assertIn("first:50", seen[1], "retry must ask for a smaller page")
        self.assertEqual(len(seen), 2)

    def test_page_size_shrinks_to_floor_and_stops(self):
        sizes = []
        current = 100
        while True:
            nxt = rps._shrink_page_size("first:%d" % current, current)
            if nxt is None:
                break
            sizes.append(nxt)
            current = nxt
        self.assertEqual(sizes, [50, 25, 12, 10])
        self.assertIsNone(rps._shrink_page_size("first:10", 10))

    def test_exhausted_retries_fall_back_to_gh(self):
        def always_short(req, timeout=None):
            raise http.client.IncompleteRead(b'{"data"', 12)

        gh_calls = []

        def fake_run(cmd, **kw):
            gh_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"ok": 1}}), "")

        with patch.object(rps.urllib.request, "urlopen", side_effect=always_short), \
             patch.object(rps, "_github_token", return_value="x"), \
             patch.object(rps, "sleep", lambda s: None), \
             patch.object(rps, "run_lookup", side_effect=fake_run):
            out = rps.graphql_http(self._query(), timeout=5)
        self.assertEqual(out, {"data": {"ok": 1}})
        self.assertEqual(len(gh_calls), 1, "gh fallback runs once after retries are exhausted")

    def test_budget_caps_attempts_at_three(self):
        attempts = []

        def always_short(req, timeout=None):
            attempts.append(req.data)
            raise http.client.IncompleteRead(b'{"data"', 12)

        with patch.object(rps.urllib.request, "urlopen", side_effect=always_short), \
             patch.object(rps, "_github_token", return_value="x"), \
             patch.object(rps, "sleep", lambda s: None), \
             patch.object(rps, "run_lookup", side_effect=OSError("gh unavailable")):
            with self.assertRaises(OSError):
                rps.graphql_http(self._query(), timeout=5)
        self.assertEqual(len(attempts), rps._HTTP_RETRIES)
        self.assertEqual(len(attempts), 3)

    def test_deadline_still_bounds_retries(self):
        def always_short(req, timeout=None):
            raise http.client.IncompleteRead(b'{"data"', 12)

        with patch.object(rps.urllib.request, "urlopen", side_effect=always_short), \
             patch.object(rps, "_github_token", return_value="x"), \
             patch.object(rps, "run_lookup", side_effect=OSError("gh unavailable")):
            with self.assertRaises(TimeoutError):
                rps.graphql_http(self._query(), timeout=5, deadline=rps.monotonic() - 1)

def _listing(directory):
    """Names + mtime_ns of every entry under directory ({} when it does not exist).

    rate-limit.json is skipped: every gh_budget caller on the host (live selector, other
    agents) refreshes that probe, and the selector's snapshot store never writes it.
    """
    d = pathlib.Path(directory)
    if not d.is_dir():
        return {}
    return {e.name: e.stat().st_mtime_ns for e in d.iterdir() if e.name != "rate-limit.json"}


_WRITER_CHILD = (
    "import contextlib, importlib.util, io, pathlib, sys\n"
    "scripts = pathlib.Path(sys.argv[1])\n"
    "spec = importlib.util.spec_from_file_location('rps_child', scripts / 'ready_pool_select.py')\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "with contextlib.redirect_stdout(io.StringIO()):\n"
    "    m.load_open_prs = lambda *a, **k: []  # no live gh call; the store still runs\n"
    "    m.main(['--issues-json', sys.argv[2], '--no-dependency-check'])\n"
)


def cache_isolation_violations(run_writer, isolated_dir, real_dir):
    """Run the selector's writer path and return every way the cache isolation failed.

    Structural over directories (no list of tests or call sites): the snapshot main() stores
    must land under isolated_dir, and real_dir (names + mtime_ns) must be unchanged.
    """
    before = _listing(real_dir)
    run_writer()
    problems = []
    if not any(n.startswith("ready-pool-open-issues") for n in _listing(isolated_dir)):
        problems.append(f"snapshot did not land under {isolated_dir}")
    if _listing(real_dir) != before:
        problems.append(f"{real_dir} changed")
    return problems


class CacheIsolationTests(unittest.TestCase):
    """Issue 21: the writer path (main with --issues-json) must never reach the live cache."""

    def setUp(self):
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        with f:
            json.dump([issue(7001, ["P1", "status:todo"])], f)
        self.fixture = f.name
        self.addCleanup(os.unlink, f.name)
        # A stray GH_BUDGET_DISABLE=1 would skip the store and hide the very write we test.
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GH_BUDGET_DISABLE", None)

    def test_writer_path_lands_in_isolated_dir_and_leaves_real_cache_untouched(self):
        import io, contextlib
        isolated = os.environ.get("GH_BUDGET_CACHE")
        self.assertTrue(isolated, "GH_BUDGET_CACHE unset: module cache isolation is off")
        self.assertNotEqual(pathlib.Path(isolated).resolve(), REAL_CACHE_DIR.resolve())

        def run():
            # Stub only the live `gh pr list`; the issues snapshot store is the code under test.
            with contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(rps, "load_open_prs", return_value=[]):
                rps.main(["--issues-json", self.fixture, "--no-dependency-check"])

        self.assertEqual(cache_isolation_violations(run, isolated, REAL_CACHE_DIR), [])

    def test_check_fails_when_isolation_is_off(self):
        # Negative fixture, run in a subprocess whose HOME and cache are sentinel temp dirs,
        # so the real cache is never touched. Without GH_BUDGET_CACHE the selector writes
        # under HOME, which is exactly the poisoning path the check must catch.
        with tempfile.TemporaryDirectory(prefix="rps-sentinel-") as home, \
                tempfile.TemporaryDirectory(prefix="rps-unused-isolated-") as isolated:
            sentinel_real = pathlib.Path(home) / ".claude" / "state" / "gh-graphql-cache"
            env = {k: v for k, v in os.environ.items()
                   if k not in ("GH_BUDGET_CACHE", "GH_BUDGET_DISABLE")}
            env["HOME"] = home
            # The child imports fresh under sentinel HOME and uses the unpatched default.
            _create_empty_ledger(pathlib.Path(home) / _DEFAULT_LEDGER_RELATIVE)

            def run():
                subprocess.run(
                    [sys.executable, "-c", _WRITER_CHILD,
                     str(pathlib.Path(__file__).resolve().parent), self.fixture],
                    env=env, check=True, capture_output=True, timeout=120)

            problems = cache_isolation_violations(run, isolated, sentinel_real)
            self.assertEqual(len(problems), 2, problems)
            self.assertTrue(any(n.startswith("ready-pool-open-issues")
                                for n in _listing(sentinel_real)))


class LiveProxyBriefCustodyTests(unittest.TestCase):
    """_live_proxy_briefs custody for V2 (`proxy-*`, proxy_worker.py job dir) and legacy (`px-*`, run.sh) lanes.

    Fixtures are real temp files; only /bin/ps and tmux output are faked. Timestamps are pushed an hour into
    the past so the files predate the fake 10-minute-old claude process.
    """
    BRIEF = "MODE: IMPLEMENT\nISSUE: #13361\nPROPERTIES: x\n\nbody mentions #4242 and PR #999999.\n"

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.old = __import__("time").time() - 3600

    def _stamp(self, *paths):
        for path in paths:
            os.utime(path, (self.old, self.old))

    def v2(self, name="proxy-build-13361", brief=None, edit_brief_after=None, prompt_brief=None,
           job_name=None, settings_in_job=True, window=None, rewrite_prompt=False):
        import tempfile
        base = pathlib.Path(tempfile.mkdtemp(dir=self.root))
        job = base / "proxy-agent-job.abc123"
        job.mkdir()
        briefp = base / "brief.md"
        briefp.write_text(brief if brief is not None else self.BRIEF)
        (job / "prompt.md").write_text("STEER\n\n" + (prompt_brief if prompt_brief is not None else briefp.read_text()) + "\n\nCONTRACT\n")
        (job / "settings.json").write_text("{}")
        (job / "job.json").write_text(json.dumps({"name": job_name or name, "dir": str(job), "brief": str(briefp)}))
        self._stamp(job / "prompt.md", job / "settings.json", job / "job.json", briefp)
        if edit_brief_after is not None:
            briefp.write_text(edit_brief_after)  # mtime = now
        if rewrite_prompt:
            (job / "prompt.md").write_text("STEER\n\n" + self.BRIEF + "\n\nCONTRACT\n")
        settings = job / "settings.json" if settings_in_job else base / "other.json"
        ps = (f"50 1 99:00 python -I /m/proxy_worker.py {job}/job.json\n"
              f"100 50 10:00 {CLAUDE_BINARY} -p --name {name} --model m --settings {settings} --x y\n")
        return self.run_scan(ps, window if window is not None else f"px-build-13361\t0\t{name}\n")

    def run_scan(self, ps, tmux_rows):
        def run(cmd, **kw):
            return type("R", (), {"stdout": ps if cmd[0] == "/bin/ps" else tmux_rows})()
        rps._live_proxy_briefs.cache_clear()
        try:
            with patch.object(rps.subprocess, "run", side_effect=run):
                return rps._live_proxy_briefs()
        finally:
            rps._live_proxy_briefs.cache_clear()

    def legacy(self, brief_newer=False, name="px-foo"):
        import tempfile
        base = pathlib.Path(tempfile.mkdtemp(dir=self.root))
        run_sh = base / "run.sh"
        briefp = base / "lbrief.md"
        briefp.write_text(self.BRIEF)
        run_sh.write_text(f"claude -p --name {name} < '{briefp}' 2>/dev/null\n")
        self._stamp(briefp)
        os.utime(run_sh, (self.old + (-10 if brief_newer else 10),) * 2)
        ps = (f"50 1 99:00 /bin/bash {run_sh}\n"
              f"100 50 10:00 {CLAUDE_BINARY} -p --name {name} --model m\n")
        return self.run_scan(ps, f"px-px-foo\t0\t\n" if name == "px-foo" else "")

    def test_v2_lane_counts_and_binds_exactly_one_issue(self):
        self.assertEqual(self.v2(), {"proxy-build-13361": {13361}})

    def test_v2_lane_needs_a_live_window_bound_by_proxy_name(self):
        self.assertEqual(self.v2(window="px-build-13361\t0\tproxy-other\n"), {})  # bound to another lane
        self.assertEqual(self.v2(window="px-build-13361\t1\tproxy-build-13361\n"), {})  # dead pane
        self.assertEqual(self.v2(window="proxy-build-13361\t0\t\n"), {})        # run name as window name is no binding

    def test_v2_unbound_stale_or_foreign_brief_does_not_count(self):
        empty = {"proxy-build-13361": set()}
        self.assertEqual(self.v2(edit_brief_after=self.BRIEF + "ISSUE: #7777\n"), empty)   # brief edited after launch
        self.assertEqual(self.v2(prompt_brief="MODE: IMPLEMENT\nISSUE: #7777\n"), empty)  # job copy differs from brief file
        self.assertEqual(self.v2(job_name="proxy-someone-else"), empty)                     # job.json names another lane
        self.assertEqual(self.v2(settings_in_job=False), empty)                             # claude not run from this job dir
        self.assertEqual(self.v2(rewrite_prompt=True), empty)                               # prompt.md rewritten after start
        self.assertEqual(self.v2(brief="MODE: IMPLEMENT\nISSUE: #1111\nPR: 2222\n"), empty)  # names two tasks

    def test_v2_parent_that_is_not_proxy_worker_is_unverified(self):
        ps = f"50 1 99:00 /bin/zsh -c whatever\n100 50 10:00 {CLAUDE_BINARY} -p --name proxy-build-1 --settings /x\n"
        self.assertEqual(self.run_scan(ps, "px-build-1\t0\tproxy-build-1\n"), {"proxy-build-1": set()})

    def test_v2_duplicate_process_is_not_custody(self):
        ps = (f"100 50 10:00 {CLAUDE_BINARY} -p --name proxy-build-1 --settings /x\n"
              f"101 50 10:00 {CLAUDE_BINARY} -p --name proxy-build-1 --settings /x\n")
        self.assertEqual(self.run_scan(ps, "px-build-1\t0\tproxy-build-1\n"), {})

    def test_legacy_px_lane_still_counts_and_a_rewritten_brief_does_not(self):
        self.assertEqual(self.legacy(), {"px-foo": {13361}})
        self.assertEqual(self.legacy(brief_newer=True), {"px-foo": set()})

    def test_agy_lane_counts_as_custody_and_unrelated_python3_claude_does_not(self):
        shim = self.root / "agy-shim-claude"
        shim.write_text("#!/usr/bin/env python3\n")
        old_shim = rps._agy_shim
        rps._agy_shim = lambda: shim.resolve()
        try:
            import tempfile
            base = pathlib.Path(tempfile.mkdtemp(dir=self.root))
            job = base / "proxy-agent-job.abc123"
            job.mkdir()
            briefp = base / "brief.md"
            briefp.write_text(self.BRIEF)
            (job / "prompt.md").write_text("STEER\n\n" + briefp.read_text() + "\n\nCONTRACT\n")
            (job / "settings.json").write_text("{}")
            (job / "job.json").write_text(json.dumps({"name": "proxy-agy-1", "dir": str(job), "brief": str(briefp)}))
            self._stamp(job / "prompt.md", job / "settings.json", job / "job.json", briefp)
            ps = (f"50 1 99:00 python3 -I /m/proxy_worker.py {job}/job.json\n"
                  f"100 50 10:00 python3 -I {shim} -p --name proxy-agy-1 --model agy/x --settings {job / 'settings.json'} --x y\n")
            self.assertEqual(self.run_scan(ps, "px-agy-1\t0\tproxy-agy-1\n"), {"proxy-agy-1": {13361}})
            ps = (f"50 1 99:00 python3 -I /m/proxy_worker.py {job}/job.json\n"
                  "100 50 10:00 python3 claude -p --name proxy-agy-1 --settings /m/x\n")
            self.assertEqual(self.run_scan(ps, "px-agy-1\t0\tproxy-agy-1\n"), {})
        finally:
            rps._agy_shim = old_shim


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Code-review 2-round cap at the companion's real dispatch (runReviewBudget).

CTO C0ALZJHGE49 thread 1796017482.003389, ts 1796017585.455999: the cap lives
at the real code-review dispatch, reuses the durable review-budget history,
counts COMPLETED code rounds across heads per PR (APPROVE counts), reserves the
last slot atomically, refuses round 3 after a head change and after a restart,
leaves other reviewers/PRs alone and keeps the S159 adjudication path.

Every scenario runs the companion's real reviewBudgetPreflight /
publishReviewHistory / reviewCapTerminal in a fresh node process, so state that
survives is only what the durable history directory holds (= restart proof).
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).parents[3]
SRC = (
    ROOT
    / "scripts" / "pm" / "shared-assets" / "claude" / "skills"
    / "codex-review-companion" / "codex-review-companion.mjs"
)

PROBE = r"""
import fs from "node:fs";
import path from "node:path";
const [src, histDir, stateDir, op, payload] = process.argv.slice(2);
process.env.CODEX_REVIEW_HISTORY_DIR = histDir;
process.env.CODEX_REVIEW_LEGACY_DIR = path.join(histDir, "no-legacy-default");
process.env.HEYDONNA_PM_STATE_DIR = stateDir;
const c = await import(src);
const p = JSON.parse(payload);
const runner = (cmd, args) => {
  if (args[0] === "rev-parse" && args[1] === "HEAD") return { code: 0, stdout: `${p.head}\n`, stderr: "" };
  if (args[0] === "rev-parse") return { code: 0, stdout: "/repo\n", stderr: "" };
  return { code: 0, stdout: "git@github.com:o/r.git\n", stderr: "" };
};
const args = {
  reviewType: p.reviewType || "code", issue: p.issue ?? 77, pr: p.pr ?? 9001, repoRoot: "/repo",
  _currentHead: p.head, markerFile: p.markerFile,
};
if (p.legacyDir) process.env.CODEX_REVIEW_LEGACY_DIR = p.legacyDir;
function markerText(verdict, carry) {
  return [
    `VERDICT: ${verdict}`, "MARKER_PROVENANCE: codex-review-companion", "TYPE: code-review",
    "TIMESTAMP: 1796000000", `ISSUE: #${args.issue}`, `PR: #${args.pr}`, `HEAD_SHA: ${p.head}`,
    carry ? "REVIEW_PROVENANCE_MODE: carry-forward" : "", `NONCE: ${Math.random()}`,
  ].join("\n");
}
if (op === "pre") {
  const a = c.reviewBudgetPreflight(args, runner);
  console.log(JSON.stringify({ allowed: a.allowed, decision: a.budget?.decision, reasons: a.budget?.cap_reasons, rounds: a.budget?.blocking_round_counts_48h?.code, message: a.message || null, override: Boolean(a.overrideAdmission), reserved: Boolean(args._planReviewReservation) }));
} else if (op === "round") {
  const a = c.reviewBudgetPreflight(args, runner);
  if (!a.allowed) { console.log(JSON.stringify({ allowed: false, decision: a.budget?.decision, message: a.message })); process.exit(0); }
  if (p.fail) { c.releasePlanReviewReservation(args); console.log(JSON.stringify({ allowed: true, released: true })); process.exit(0); }
  const marker = path.join(stateDir, `m-${Math.random().toString(16).slice(2)}.md`);
  fs.writeFileSync(marker, markerText(p.verdict || "REQUEST_CHANGES", p.carry));
  args._canonicalMarkerPath = marker;
  const pub = c.publishReviewHistory(args, runner);
  console.log(JSON.stringify({ allowed: true, publishOk: pub.ok, count: pub.budget?.blocking_round_counts_48h?.code }));
} else if (op === "terminal") {
  const a = c.reviewBudgetPreflight(args, runner);
  if (a.allowed) { console.log(JSON.stringify({ allowed: true })); process.exit(0); }
  c.reviewCapTerminal(args, a);
}
"""


def node(hist, state, op, **payload):
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", PROBE, "probe", str(SRC), hist, state, op, json.dumps(payload)],
        capture_output=True, text=True, timeout=60,
    )
    return proc


def call(hist, state, op, **payload):
    proc = node(hist, state, op, **payload)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


H = ["a" * 40, "b" * 40, "c" * 40]


class CodeRoundCap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hist = os.path.join(self.tmp.name, "hist")
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_three_refused_after_head_change_and_restart(self):
        r1 = call(self.hist, self.state, "round", head=H[0], verdict="REQUEST_CHANGES")
        self.assertTrue(r1["publishOk"])
        self.assertEqual(r1["count"], 1)
        # Round 2 on a NEW head, APPROVE: still counts as a completed round.
        r2 = call(self.hist, self.state, "round", head=H[1], verdict="APPROVE")
        self.assertTrue(r2["publishOk"])
        self.assertEqual(r2["count"], 2)
        # Fresh node process (restart), another new head: round 3 is refused.
        r3 = call(self.hist, self.state, "round", head=H[2])
        self.assertFalse(r3["allowed"])
        self.assertEqual(r3["decision"], "rescue_required")
        self.assertIn("CODE_REVIEW_CAP_REACHED", r3["message"])
        self.assertIn("negative_code_rounds=2", r3["message"])
        self.assertIn("supported_route=cto_review_adjudication", r3["message"])

    def test_terminal_exit_42_with_packet(self):
        for head in H[:2]:
            call(self.hist, self.state, "round", head=head)
        proc = node(self.hist, self.state, "terminal", head=H[2])
        self.assertEqual(proc.returncode, 42, proc.stderr)
        self.assertIn("REVIEW_CAP_TERMINAL", proc.stderr)
        packet = pathlib.Path(self.state) / "code-review-cap-9001.txt"
        self.assertIn("CODE_REVIEW_CAP_REACHED", packet.read_text())
        self.assertIn("reviewer_invoked=false", packet.read_text())

    def test_last_slot_reserved_atomically(self):
        call(self.hist, self.state, "round", head=H[0])
        procs = [
            subprocess.Popen(
                ["node", "--input-type=module", "-e", PROBE, "probe", str(SRC), self.hist, self.state, "pre",
                 json.dumps({"head": h})],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for h in (H[1], H[2])
        ]
        outs = []
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            outs.append(json.loads(out.strip().splitlines()[-1]))
        self.assertEqual(sorted(o["allowed"] for o in outs), [False, True], outs)

    def test_failed_review_does_not_burn_a_round(self):
        call(self.hist, self.state, "round", head=H[0])
        failed = call(self.hist, self.state, "round", head=H[1], fail=True)
        self.assertTrue(failed["released"])
        again = call(self.hist, self.state, "round", head=H[1])
        self.assertTrue(again["publishOk"])
        self.assertEqual(again["count"], 2)

    def test_carry_forward_is_not_a_round(self):
        call(self.hist, self.state, "round", head=H[0])
        carry = call(self.hist, self.state, "round", head=H[1], carry=True)
        self.assertTrue(carry["publishOk"])
        self.assertEqual(carry["count"], 1)
        real = call(self.hist, self.state, "round", head=H[2])
        self.assertTrue(real["publishOk"])
        self.assertEqual(real["count"], 2)

    def test_other_prs_and_other_review_types_unaffected(self):
        for head in H[:2]:
            call(self.hist, self.state, "round", head=head)
        other_pr = call(self.hist, self.state, "pre", head=H[2], pr=9002)
        self.assertTrue(other_pr["allowed"])
        qa = call(self.hist, self.state, "pre", head=H[2], reviewType="qa")
        self.assertTrue(qa["allowed"])
        plan = call(self.hist, self.state, "pre", head=H[2], reviewType="plan")
        self.assertTrue(plan["allowed"])

    def test_retained_legacy_markers_count(self):
        legacy = os.path.join(self.tmp.name, "legacy")
        os.makedirs(legacy)
        for i, head in enumerate(H[:2]):
            text = "\n".join([
                "VERDICT: REQUEST_CHANGES", "MARKER_PROVENANCE: codex-review-companion",
                "TYPE: code-review", f"TIMESTAMP: {1796000000 + i}", "ISSUE: #77", "PR: #9001",
                f"HEAD_SHA: {head}",
            ])
            (pathlib.Path(legacy) / f"code-pr-9001-issue-77-{head[:12]}-{1796000000 + i}.md").write_text(text)
        got = call(self.hist, self.state, "pre", head=H[2], legacyDir=legacy)
        self.assertFalse(got["allowed"])
        self.assertEqual(got["rounds"], 2)

    def test_s159_exact_head_override_path_intact(self):
        for head in H[:2]:
            call(self.hist, self.state, "round", head=head)
        head = H[2]
        proof = pathlib.Path(self.state) / "proof.txt"
        proof.write_text("cto adjudication")
        expected = pathlib.Path(self.state) / "expected-marker.txt"
        (pathlib.Path(self.state) / "pm-rescope-pr-9001.json").write_text(json.dumps({
            "status": "resolved", "terminal_decision": "override_with_evidence", "pr": 9001,
            "headRefOid": head, "terminal_decision_proof": str(proof),
        }))
        (pathlib.Path(self.state) / "pm-review-pending-9001.json").write_text(json.dumps({
            "status": "pending", "scope": "phase-a", "pr": 9001, "headRefOid": head,
            "expected_marker": str(expected),
        }))
        got = call(self.hist, self.state, "pre", head=head, markerFile=str(expected))
        self.assertTrue(got["allowed"], got)
        self.assertTrue(got["override"])
        self.assertTrue(got["reserved"])
        # Without the exact-head override files, the same head stays refused.
        (pathlib.Path(self.state) / "pm-rescope-pr-9001.json").unlink()
        denied = call(self.hist, self.state, "pre", head=head, markerFile=str(expected))
        self.assertFalse(denied["allowed"])


if __name__ == "__main__":
    unittest.main()

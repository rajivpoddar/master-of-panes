#!/usr/bin/env python3
"""proxy-review-cap.py: a verdict whose findings are all tagged `other` counts as PASS and takes no round.

Rajiv C0ALZJHGE49 thread 1795930587.095219 (29 Nov retro). A `behavior-regression`, `data-loss/security` or
`product` finding, or an untagged bullet finding, still consumes its round.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).parents[3]
HELPER = ROOT / "scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py"
CALLER_ENV = "PROXY_REVIEW_CAP_CALLER"

ALL_OTHER = "PM 12b: REVISE at abcdef1\n- [other] naming nit in a comment\n- other: wording of a log line"
BEHAVIOR = "PM 12b: REVISE at abcdef1\n- [behavior-regression] save path drops a pending edit"
MIXED = "PM 12b: REVISE at abcdef1\n- [other] naming nit\n- [data-loss/security] token written to a log"
UNTAGGED = "PM 12b: REVISE at abcdef1\n- [other] naming nit\n- the retry loop never ends"
QA_ALL_OTHER = "QA: REVISE at abcdef1\n1. `other`: screenshot cropped\n2. (other) caption typo"
QA_PRODUCT = "QA: REVISE at abcdef1\n1. [product] one-click recovery needs two clicks"


class OtherFindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.home = base / "home"
        (self.home / ".claude/state").mkdir(parents=True)
        self.bin = base / "bin"
        self.bin.mkdir()
        self.comments = base / "comments.json"
        gh = self.bin / "gh"
        gh.write_text(f"#!/bin/sh\nexec /bin/cat '{self.comments}'\n")
        gh.chmod(0o755)
        self.brief = base / "brief"
        self.brief.write_text("PR: 321\n")
        self.db = self.home / ".claude/state/proxy-review-cap.sqlite3"

    def post(self, *bodies):
        self.comments.write_text(json.dumps([[{"id": i + 1, "body": body} for i, body in enumerate(bodies)]]))

    def run_helper(self, mode, agent="pm-admission-reviewer", **extra):
        env = {k: v for k, v in os.environ.items() if k != CALLER_ENV}
        env.update(HOME=str(self.home), PATH=f"{self.bin}:{env.get('PATH', '')}", **extra)
        return subprocess.run([sys.executable, "-I", str(HELPER), mode, agent, str(self.brief)],
                              env=env, capture_output=True, text=True, timeout=30)

    def test_all_other_verdicts_consume_zero_rounds(self):
        self.post(ALL_OTHER, ALL_OTHER, ALL_OTHER)
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REVIEW_CAP_OK stage=12b pr=321 revise_rounds=0 receipts=0", result.stderr)

    def test_behavior_finding_consumes_one_round(self):
        self.post(BEHAVIOR)
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REVIEW_CAP_OK stage=12b pr=321 revise_rounds=1 receipts=1", result.stderr)

    def test_two_behavior_findings_hit_the_cap(self):
        self.post(BEHAVIOR, BEHAVIOR)
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("REVIEW_CAP_2 stage=12b pr=321 revise_rounds=2", result.stderr)

    def test_other_verdicts_do_not_push_a_real_finding_over_the_cap(self):
        self.post(ALL_OTHER, BEHAVIOR, ALL_OTHER)
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("revise_rounds=1 receipts=1", result.stderr)

    def test_mixed_and_untagged_findings_still_consume_a_round(self):
        for body in (MIXED, UNTAGGED):
            self.post(body)
            result = self.run_helper("check")
            self.assertIn("revise_rounds=1 receipts=1", result.stderr, body)

    def test_all_other_verdict_releases_its_reservation(self):
        self.post()
        reserved = self.run_helper("reserve", **{CALLER_ENV: "proxy-agent"})
        self.assertEqual(reserved.returncode, 0, reserved.stderr)
        token = reserved.stdout.strip()
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        checked = self.run_helper("check")
        self.assertIn("revise_rounds=1 receipts=0 reservations=1", checked.stderr)
        self.post(f"{ALL_OTHER}\nREVIEW_ROUND_RECEIPT: {token}")
        checked = self.run_helper("check")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("revise_rounds=0 receipts=0 reservations=0", checked.stderr)

    def test_behavior_verdict_with_a_reservation_counts_once(self):
        self.post()
        token = self.run_helper("reserve", **{CALLER_ENV: "proxy-agent"}).stdout.strip()
        self.post(f"{BEHAVIOR}\nREVIEW_ROUND_RECEIPT: {token}")
        checked = self.run_helper("check")
        self.assertIn("revise_rounds=1 receipts=1 reservations=1", checked.stderr)

    def test_qa_stage_follows_the_same_rule(self):
        self.post(QA_ALL_OTHER, QA_ALL_OTHER, QA_ALL_OTHER)
        result = self.run_helper("check", agent="hd-proof-qa")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REVIEW_CAP_OK stage=qa pr=321 revise_rounds=0 receipts=0", result.stderr)
        self.post(QA_PRODUCT, QA_PRODUCT)
        result = self.run_helper("check", agent="hd-proof-qa")
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("REVIEW_CAP_2 stage=qa pr=321 revise_rounds=2", result.stderr)


if __name__ == "__main__":
    unittest.main()

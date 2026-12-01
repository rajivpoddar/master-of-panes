#!/usr/bin/env python3
"""proxy-review-cap.py: a PM S153 disposition posted as a plain "PM 12b: PASS at <sha>" attests round two, not a third round.

CTO REVISE on #15485 at 2c33d16a (C0ALZJHGE49 thread 1796109360.879769): comment 7303738852 is the S153 disposition for the
two restored rounds, but its first line parses as a fresh review so the counter reported three. The fixture is that comment's
real body. The PASS and both historical verdicts stay as posted and counted (two REVISE rounds, never three).
"""

from __future__ import annotations

import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).parents[3]
HELPER = ROOT / "scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py"
FIXTURE = pathlib.Path(__file__).parent / "fixtures/pr15485-comment-7303738852-s153-disposition.txt"
SHA = "d" * 40


def load_helper():
    spec = importlib.util.spec_from_file_location("proxy_review_cap_s153_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def comment(cid, body):
    return {"id": cid, "body": body, "author_association": "OWNER"}


def revise(cid):
    return comment(cid, f"PM 12b: REVISE at {SHA}\n\nFindings:\n1. [product] a real defect\n")


class S153AttestationTests(unittest.TestCase):
    def setUp(self):
        self.cap = load_helper()
        self.real = FIXTURE.read_text(encoding="utf-8")

    def counts(self, comments, stage="12b"):
        receipts = self.cap.read_receipts(stage, [comments])
        return receipts, self.cap.round_counts(stage, receipts, [])

    def test_real_disposition_is_an_attestation_not_a_third_round(self):
        self.assertTrue(self.real.startswith("PM 12b: PASS at d9a61aa1420c9c9de23149c2c21edd7e7ea268bc"))
        receipts, (occupied, receipt_count, reserved) = self.counts(
            [revise(1), revise(2), comment(7303738852, self.real)])
        self.assertEqual((occupied, receipt_count, reserved), (2, 2, 0))
        self.assertEqual({"1", "2"}, {key for key in receipts if key != self.cap.S153_ROUND_TWO})
        self.assertIn(self.cap.S153_ROUND_TWO, receipts)

    def test_disposition_alone_still_attests_round_two(self):
        self.assertEqual(2, self.counts([comment(7303738852, self.real)])[1][0])

    def test_plain_pass_without_the_disposition_line_still_counts(self):
        _, (occupied, receipt_count, _) = self.counts([revise(1), comment(3, f"PM 12b: PASS at {SHA}\n\nLooks good.")])
        self.assertEqual((occupied, receipt_count), (2, 2))

    def test_pass_that_only_mentions_the_phrase_mid_line_is_not_an_attestation(self):
        body = f"PM 12b: PASS at {SHA}\n\nsee earlier S153 disposition at REVIEW_CAP_2 for context"
        _, (occupied, receipt_count, _) = self.counts([comment(3, body)])
        self.assertEqual((occupied, receipt_count), (1, 1))

    def test_revise_carrying_the_phrase_is_not_an_attestation(self):
        body = f"PM 12b: REVISE at {SHA}\n\nS153 disposition at REVIEW_CAP_2 requested\n"
        self.assertEqual(1, self.counts([comment(3, body)])[1][0])

    def test_qa_stage_ignores_the_disposition(self):
        self.assertEqual((0, 0, 0), self.counts([comment(7303738852, self.real)], stage="qa")[1])


if __name__ == "__main__":
    unittest.main()

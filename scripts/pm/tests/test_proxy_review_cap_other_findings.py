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

ALL_OTHER = "PM 12b: REVISE at abcdef1\n\n**Findings:**\n- [other] naming nit in a comment\n- other: wording of a log line"
BEHAVIOR = "PM 12b: REVISE at abcdef1\n\n**Findings:**\n- [behavior-regression] save path drops a pending edit"
MIXED = "PM 12b: REVISE at abcdef1\n\n**Findings:**\n- [other] naming nit\n- [data-loss/security] token written to a log"
UNTAGGED = "PM 12b: REVISE at abcdef1\n\n**Findings:**\n- [other] naming nit\n- the retry loop never ends"
NO_SECTION = "PM 12b: REVISE at abcdef1\n- [other] naming nit"
QA_ALL_OTHER = "QA: REVISE at abcdef1\n\n**Findings:**\n1. `other`: screenshot cropped\n2. (other) caption typo"
QA_PRODUCT = "QA: REVISE at abcdef1\n\n**Findings:**\n1. [product] one-click recovery needs two clicks"
# Shape of the #15265 QA receipt (comment 7248309313): three `other` findings under a bold heading, then
# ordinary untagged proof bullets under their own heading. The proof bullets are not findings.
SHA40 = "586116e8927c9e017e051d29d34e7b025183ba52"
QA_15265 = f"""hd-proof-qa: REVISE at {SHA40}

**REVIEW_CAP_2 stage=qa head={SHA40} marker=/tmp/codex-app-qa-review-15265.txt**

The proof passes at this head. All three open findings are tagged `other`, so they fall under S153.

**Open findings (Codex QA round 2):**
1. `other`: the catastrophic case is not shown through to what the customer finally sees.
2. `other`: the P4 unpositioned-timing case asserts `toContain(unresolvedText)` only.
3. `other`: P5 applies the second layout in the same editor rather than remounting the saved JSON first.

**Proof at {SHA40[:8]} (REMOTE_BOX_RUN; host NOT_RUN per rule 46):**
- **Proof matrix:** 8/8 mutations went GREEN -> RED -> GREEN.
- **Affected tests:**
  - A1 pytest: 79 passed
- Remote typecheck: app rc=0.

REVIEW_ROUND_RECEIPT: 661c17f2b5eb4ba7b5cb6e5588559942"""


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
        self.head = base / "head.json"
        self.posted = base / "posted.log"
        self.set_head(SHA40)
        # gh stub: POSTs are logged, pulls/<n> serves the live head, anything else serves the comment pages.
        gh = self.bin / "gh"
        gh.write_text("#!/bin/sh\n"
                      'case "$*" in\n'
                      f"  *POST*) echo \"$*\" >> '{self.posted}'; echo '{{}}';;\n"
                      f"  *pulls/*) /bin/cat '{self.head}';;\n"
                      f"  *) /bin/cat '{self.comments}';;\n"
                      "esac\n")
        gh.chmod(0o755)
        self.brief = base / "brief"
        self.brief.write_text("PR: 321\n")
        self.db = self.home / ".claude/state/proxy-review-cap.sqlite3"

    def post(self, *bodies, association="MEMBER"):
        self.comments.write_text(json.dumps(
            [[{"id": i + 1, "body": body, "author_association": association} for i, body in enumerate(bodies)]]))

    def set_head(self, sha):
        self.head.write_text(json.dumps({"head": {"sha": sha}}))

    def posts(self):
        return self.posted.read_text().count("POST") if self.posted.exists() else 0

    def run_helper(self, mode, agent="pm-admission-reviewer", flags=(), **extra):
        env = {k: v for k, v in os.environ.items() if k != CALLER_ENV}
        env.update(HOME=str(self.home), PATH=f"{self.bin}:{env.get('PATH', '')}", **extra)
        return subprocess.run([sys.executable, "-I", str(HELPER), mode, agent, str(self.brief), *flags],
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

    def test_15265_qa_receipt_counts_zero_rounds_despite_proof_bullets(self):
        self.post(QA_15265)
        result = self.run_helper("check", agent="hd-proof-qa")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REVIEW_CAP_OK stage=qa pr=321 revise_rounds=0 receipts=0", result.stderr)

    def test_15265_shape_with_one_product_or_untagged_finding_counts_one_round(self):
        for body in (QA_15265.replace("3. `other`:", "3. `product`:"), QA_15265.replace("3. `other`:", "3.")):
            self.post(body)
            result = self.run_helper("check", agent="hd-proof-qa")
            self.assertIn("REVIEW_CAP_OK stage=qa pr=321 revise_rounds=1 receipts=1", result.stderr, body)

    def test_bullets_without_a_findings_section_are_not_waived(self):
        self.post(NO_SECTION)
        result = self.run_helper("check")
        self.assertIn("revise_rounds=1 receipts=1", result.stderr)

    def test_disposition_publishes_same_head_pass_once_per_waived_verdict(self):
        self.post(QA_15265)
        shown = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn(f"PM QA: PASS at {SHA40} (S153 disposition)", shown.stdout)
        self.assertIn("S153_WAIVED_COMMENT: 1", shown.stdout)
        self.assertIn("pending=1 posted=0", shown.stderr)
        self.post(QA_15265, shown.stdout.strip())
        again = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertIn("pending=0", again.stderr)
        self.assertEqual(again.stdout.strip(), "")
        # The disposition itself is never a verdict or a 12b round-two attestation.
        counted = self.run_helper("check", agent="hd-proof-qa")
        self.assertIn("revise_rounds=0 receipts=0", counted.stderr)

    def test_disposition_post_is_permanently_refused(self):
        self.post(QA_15265)
        refused = self.run_helper("disposition", agent="hd-proof-qa", flags=("--post",))
        self.assertEqual(refused.returncode, 76, refused.stderr)
        self.assertIn("DISPOSITION_POST_REFUSED", refused.stderr)
        self.assertEqual(refused.stdout.strip(), "")
        self.assertEqual(self.posts(), 0)

    def test_disposition_renders_the_latest_all_other_verdict_at_the_live_full_head(self):
        self.post(QA_15265)
        shown = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn(f"PM QA: PASS at {SHA40} (S153 disposition)", shown.stdout)
        self.assertIn(f"head={SHA40} pending=1 posted=0", shown.stderr)
        self.assertEqual(self.posts(), 0)

    def test_disposition_rejects_a_prefix_sha(self):
        short = QA_15265.replace(f"REVISE at {SHA40}", f"REVISE at {SHA40[:7]}", 1)
        self.post(short)  # the live head still starts with that prefix
        shown = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertIn("pending=0", shown.stderr)
        self.assertEqual(shown.stdout.strip(), "")
        self.post(QA_15265.replace(f"REVISE at {SHA40}", f"REVISE at {SHA40[:39]}", 1))
        self.assertIn("pending=0", self.run_helper("disposition", agent="hd-proof-qa").stderr)

    def test_disposition_only_waives_the_newest_of_two_all_other_verdicts(self):
        self.post(QA_15265, QA_15265.replace("the P4", "the P4 case,"))
        shown = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertIn("S153_WAIVED_COMMENT: 2", shown.stdout)
        self.assertNotIn("S153_WAIVED_COMMENT: 1", shown.stdout)

    def test_disposition_never_posts_for_a_stale_head_verdict(self):
        self.post(QA_15265)
        self.set_head("1" * 40)
        stale = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertEqual(stale.returncode, 0, stale.stderr)
        self.assertIn("pending=0 posted=0", stale.stderr)
        self.assertEqual(stale.stdout.strip(), "")

    def test_disposition_never_posts_when_a_newer_blocker_sits_at_the_same_head(self):
        blocker = (f"hd-proof-qa: REVISE at {SHA40}\n\n**Findings:**\n"
                   "1. [product] one-click recovery needs two clicks")
        self.post(QA_15265, blocker)
        superseded = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertIn("pending=0 posted=0", superseded.stderr)
        self.assertEqual(superseded.stdout.strip(), "")
        # A newer PASS also supersedes the all-other REVISE.
        self.post(QA_15265, f"hd-proof-qa: PASS at {SHA40}")
        self.assertIn("pending=0", self.run_helper("disposition", agent="hd-proof-qa").stderr)

    def test_disposition_needs_a_trusted_author_and_readable_github_state(self):
        self.post(QA_15265, association="NONE")
        self.assertIn("pending=0", self.run_helper("disposition", agent="hd-proof-qa").stderr)
        self.post(QA_15265)
        self.head.write_text("not json")
        unknown = self.run_helper("disposition", agent="hd-proof-qa")
        self.assertEqual(unknown.returncode, 76, unknown.stderr)
        self.assertIn("DISPOSITION_UNKNOWN", unknown.stderr)
        self.assertEqual(unknown.stdout.strip(), "")

    def test_disposition_skips_verdicts_that_count_a_round(self):
        self.post(MIXED, UNTAGGED, BEHAVIOR)
        shown = self.run_helper("disposition")
        self.assertIn("pending=0", shown.stderr)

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

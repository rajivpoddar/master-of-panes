#!/usr/bin/env python3
"""The actual 12b launcher gate grants one scoped round, not one per rework head."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
from threading import Barrier
import tempfile
import unittest
from unittest import mock

HELPER = Path(__file__).parents[1] / "shared-assets/claude/scripts/proxy-review-cap.py"
spec = importlib.util.spec_from_file_location("review_cap", HELPER)
assert spec is not None and spec.loader is not None
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)

PR = 321
URL = f"https://github.com/Scribie/heydonna-app/pull/{PR}#issuecomment-2"
HEAD = "a" * 40
MUST_FIX = "**Must fix**\n1. **Behavior — rule 55:** Keep the recovery button enabled after Retry."


def verdict(id, outcome="REVISE", details=MUST_FIX, association="MEMBER"):
    return {"id": id, "author_association": association, "body": f"PM 12b: {outcome} at {HEAD}\n\n{details}"}


class ScopedDeltaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.brief = self.home / "brief"
        self.pages = [[verdict(1, details=""), verdict(2)]]
        for patcher in (
            mock.patch.object(cap.Path, "home", return_value=self.home),
            mock.patch.dict(os.environ, {"PROXY_REVIEW_CAP_CALLER": "proxy-agent"}, clear=True),
            mock.patch.object(cap.subprocess, "run", side_effect=lambda *_a, **_kw: mock.Mock(stdout=json.dumps(self.pages))),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def gate(self, url: str | None = URL, mode="reserve", agent="pm-admission-reviewer"):
        self.brief.write_text(f"PR: {PR}\n" + (f"SCOPED_DELTA_OF: {url}\n" if url else ""))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cap.main(mode, agent, str(self.brief))
        return rc, out.getvalue().strip(), err.getvalue()

    def test_check_does_not_consume_and_reserve_spends_once(self):
        self.assertEqual(self.gate(mode="check")[:2], (0, ""))
        rc, token, note = self.gate()
        self.assertEqual(rc, 0, note)
        self.assertRegex(token, r"^[a-f0-9]{32}$")
        with contextlib.closing(sqlite3.connect(self.home / ".claude/state/proxy-review-cap.sqlite3")) as db:
            row = json.loads(db.execute("SELECT reservations FROM rounds WHERE pr=? AND stage='12b'", (PR,)).fetchone()[0])
        self.assertEqual(row[0]["scoped_delta_of"], "2")
        self.assertIn("REVIEW_CAP_2", self.gate()[2])
        self.pages[0].append(verdict(3, details=f"{MUST_FIX}\nREVIEW_ROUND_RECEIPT: {token}"))
        self.assertEqual(self.gate(URL.replace("-2", "-3"))[:2], (76, ""))

    def test_two_simultaneous_reservations_admit_only_one(self):
        self.brief.write_text(f"PR: {PR}\nSCOPED_DELTA_OF: {URL}\n")
        ready = Barrier(2, timeout=5)

        def reserve():
            ready.wait()
            return cap.main("reserve", "pm-admission-reviewer", str(self.brief))

        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out, \
             ThreadPoolExecutor(max_workers=2) as pool:
            runs = [pool.submit(reserve) for _ in range(2)]
            self.assertEqual(sorted(run.result(timeout=10) for run in runs), [0, 76], err.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 1)

    def test_cto_grant_still_allows_a_later_round(self):
        self.assertEqual(self.gate()[0], 0)
        ts = "1796641321.231059"
        self.brief.write_text(f"PR: {PR}\nCTO_GRANT: pr={PR} head={HEAD} ts={ts}\n")
        grant = {"ts": ts, "user": cap.GRANT_AUTHOR, "channel": {"id": cap.GRANT_CHANNEL},
                 "text": f"GO for #{PR} at {HEAD} 12b"}
        with mock.patch.object(cap, "slack_grant_message", return_value=grant), \
             mock.patch.object(cap, "live_head", return_value=HEAD), contextlib.redirect_stderr(io.StringIO()) as err, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cap.main("reserve", "pm-admission-reviewer", str(self.brief)), 0)
        self.assertIn("CTO_GRANT_OK", err.getvalue())

    def test_missing_stale_or_wrong_pr_scope_refused(self):
        for url in (None, URL.replace("-2", "-1"), URL.replace("/321#", "/322#")):
            with self.subTest(url=url):
                rc, token, note = self.gate(url)
                self.assertEqual((rc, token), (76, ""))
                self.assertIn("REVIEW_CAP_2", note)

    def test_only_latest_trusted_revise_with_must_fix_can_open_scope(self):
        for later in (
            verdict(3, "PASS"), verdict(3, "BLOCK"), verdict(3, association="NONE"),
            verdict(3, details="**Must fix**\n- None.\n\n**Follow-up:**\n- Clean up naming."),
            verdict(3, details="**Follow-up only:**\n- Clean up naming."),
            verdict(3, "PASS", "S153 disposition at REVIEW_CAP_2\nVerified."),
            {**verdict(3), "body": f"PM 12b: PASS at {HEAD} (S153 disposition)\nVerified."},
        ):
            with self.subTest(body=later["body"], association=later["author_association"]):
                self.pages[0] = [verdict(1), verdict(2), later]
                self.assertEqual(self.gate()[:2], (76, ""))
                self.assertEqual(self.gate(URL.replace("-2", "-3"))[:2], (76, ""))

    def test_inline_must_fix_from_failed_gate_qualifies(self):
        self.pages[0][-1] = verdict(2, details="- **QA / AC-1: FAIL — one must-fix (behavior).** "
                                     "The inherited skip hides the banner assertion. Run the retained-reservation "
                                     "case and show the Recover sync click from the visible bar.")
        self.assertEqual(self.gate()[0], 0)

    def test_classified_finding_qualifies(self):
        self.pages[0][-1] = verdict(2, details="## Findings\n- [other] Clean up naming.\n- [behavior] Keep Retry enabled.")
        self.assertEqual(self.gate()[0], 0)

    def test_all_other_stays_waived_and_qa_does_not_get_exception(self):
        self.pages[0] = [verdict(1), verdict(4), verdict(2, details="## Findings\n- [other] Clean up naming.")]
        self.assertEqual(self.gate()[:2], (76, ""))
        self.pages[0] = [{"id": n, "body": "QA: REVISE"} for n in (1, 2)] + [verdict(2)]
        self.assertEqual(self.gate(agent="hd-proof-qa")[:2], (76, ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""CTO grants bind a single extra reservation to PR, stage and Slack message."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).parents[3]
HELPER = ROOT / "scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py"
spec = importlib.util.spec_from_file_location("review_cap", HELPER)
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)

HEAD = "a" * 40
TS = "1796641321.231059"


class GrantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.brief = self.home / "brief"
        self.brief.write_text(f"PR: 321\nCTO_GRANT: pr=321 head={HEAD} ts={TS}\n")
        self.message = {"ts": TS, "user": cap.GRANT_AUTHOR, "channel": {"id": cap.GRANT_CHANNEL},
                        "text": f"GO: grant one extra review round for #321 at {HEAD}"}
        for patcher in (mock.patch.object(cap.Path, "home", return_value=self.home),
                        mock.patch.dict(os.environ, {"PROXY_REVIEW_CAP_CALLER": "proxy-agent"}, clear=True),
                        mock.patch.object(cap, "fetch_receipts", return_value={"1": None, "2": None}),
                        mock.patch.object(cap, "live_head", return_value=HEAD),
                        mock.patch.object(cap, "slack_grant_message", side_effect=lambda pr, ts: self.message)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_reserve(self, agent="pm-admission-reviewer"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cap.main("reserve", agent, str(self.brief))
        return rc, out.getvalue().strip(), err.getvalue()

    def test_valid_grant_is_one_extra_round_and_replay_refused(self):
        rc, token, note = self.run_reserve()
        self.assertEqual(rc, 0, note)
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertIn("CTO_GRANT_OK", note)
        rc, token, note = self.run_reserve()
        self.assertEqual((rc, token), (76, ""))
        self.assertIn("already_consumed", note)

    def test_qa_grant_is_one_extra_round_and_replay_refused(self):
        self.message["text"] = f"GO: grant QA round for #321 at {HEAD}"
        self.assertEqual(self.run_reserve("hd-proof-qa")[0], 0)
        rc, token, note = self.run_reserve("hd-proof-qa")
        self.assertEqual((rc, token), (76, ""))
        self.assertIn("already_consumed", note)

    def test_code_grant_does_not_authorize_another_stage(self):
        self.message["text"] = f"GO #321 {HEAD} code"
        for agent in ("pm-admission-reviewer", "hd-proof-qa"):
            rc, _, note = self.run_reserve(agent)
            self.assertEqual(rc, 76)
            self.assertIn("stage_mismatch", note)

    def test_non_cto_author_refused(self):
        self.message["user"] = "UOTHER"
        rc, _, note = self.run_reserve()
        self.assertEqual(rc, 76)
        self.assertIn("wrong_author", note)

    def test_wrong_pr_in_message_refused(self):
        self.message["text"] = "GO: grant one extra round for #3210"
        rc, _, note = self.run_reserve()
        self.assertEqual(rc, 76)
        self.assertIn("wrong_pr", note)

    def test_wrong_pr_in_structured_line_refused(self):
        self.brief.write_text(f"PR: 321\nCTO_GRANT: pr=322 head={HEAD} ts={TS}\n")
        self.assertEqual(self.run_reserve()[0], 76)

    def test_live_head_mismatch_refused(self):
        cap.live_head.return_value = "b" * 40
        rc, _, note = self.run_reserve()
        self.assertEqual(rc, 76)
        self.assertIn("head_mismatch", note)

    def test_slack_error_fail_closed(self):
        cap.slack_grant_message.side_effect = OSError("API unavailable")
        rc, token, note = self.run_reserve()
        self.assertEqual((rc, token), (76, ""))
        self.assertIn("verification_unavailable", note)

    def test_hold_wording_refused(self):
        self.message["text"] = f"HOLD: no GO to grant a round for #321 at {HEAD}"
        rc, _, note = self.run_reserve()
        self.assertEqual(rc, 76)
        self.assertIn("not_a_grant", note)

    def test_grant_and_binding_in_separate_sentences_refused(self):
        self.message["text"] = f"Grant one extra round. Discussion for #321 at {HEAD}"
        rc, _, note = self.run_reserve()
        self.assertEqual(rc, 76)
        self.assertIn("not_a_grant", note)

    def test_wrong_channel_and_non_grant_refused(self):
        self.message["channel"]["id"] = "COTHER"
        self.assertEqual(self.run_reserve()[0], 76)
        self.message["channel"]["id"] = cap.GRANT_CHANNEL
        self.message["text"] = "Round for #321 is under discussion"
        self.assertEqual(self.run_reserve()[0], 76)

    def test_stage_and_head_binding(self):
        self.assertEqual(self.run_reserve("hd-proof-qa")[0], 76)
        self.message["text"] = f"GO: grant QA round for #321 at {HEAD[:7]}"
        self.assertEqual(self.run_reserve()[0], 76)
        self.message["text"] = "GO: grant round for #321"
        rc, _, note = self.run_reserve()
        self.assertEqual(rc, 76)
        self.assertIn("head_missing", note)

    def test_replay_across_stages_and_unstarted_release(self):
        rc, token, _ = self.run_reserve()
        self.assertEqual(rc, 0)
        self.message["text"] = f"GO: grant QA round for #321 at {HEAD}"
        self.assertEqual(self.run_reserve("hd-proof-qa")[0], 76)
        self.message["text"] = f"GO: grant 12b round for #321 at {HEAD}"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cap.main("release", "pm-admission-reviewer", str(self.brief), token), 0)
        self.assertEqual(self.run_reserve()[0], 0)

    def test_started_reservation_remains_consumed(self):
        rc, _, _ = self.run_reserve()
        self.assertEqual(rc, 0)
        self.assertEqual(self.run_reserve()[0], 76)

    def test_no_grant_still_caps_both_stages(self):
        self.brief.write_text("PR: 321\n")
        for agent in ("pm-admission-reviewer", "hd-proof-qa"):
            self.assertEqual(self.run_reserve(agent)[0], 76)

    def test_check_does_not_consume(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cap.main("check", "pm-admission-reviewer", str(self.brief)), 0)
        self.assertEqual(self.run_reserve()[0], 0)


class SlackLookupTests(unittest.TestCase):
    def test_search_reply_and_api_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = home / "Downloads/projects/heydonna-app/.env.local"
            env.parent.mkdir(parents=True)
            env.write_text("SLACK_USER_TOKEN=example\n")
            msg = {"ts": TS, "text": "GO round #321"}
            class Response:
                def __init__(self, data): self.data = json.dumps(data).encode()
                def __enter__(self): return self
                def __exit__(self, *args): pass
                def read(self, *args): return self.data
            with mock.patch.object(cap.Path, "home", return_value=home), mock.patch.object(cap, "urlopen") as url:
                url.return_value = Response({"ok": True, "messages": {"matches": [msg], "paging": {"pages": 1}}})
                self.assertEqual(cap.slack_grant_message(321, TS), msg)
                url.return_value = Response({"ok": False, "error": "unavailable"})
                with self.assertRaises(ValueError):
                    cap.slack_grant_message(321, TS)


if __name__ == "__main__":
    unittest.main(verbosity=2)

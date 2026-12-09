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
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).parents[3]
HELPER = ROOT / "scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py"
spec = importlib.util.spec_from_file_location("review_cap", HELPER)
assert spec is not None and spec.loader is not None
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)

HEAD = "a" * 40
TS = "1796641321.231059"
THREAD = "1796641010.121234"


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
                        mock.patch.object(cap, "fetch_comment_pages", return_value=[[
                            {"id": i, "body": f"PM 12b: REVISE at {HEAD}\n\nQA: REVISE"} for i in (1, 2)
                        ]]),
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

    def test_optional_thread_is_forwarded_from_brief(self):
        self.brief.write_text(self.brief.read_text().rstrip() + f" thread={THREAD}\n")
        cap.slack_grant_message.side_effect = None
        cap.slack_grant_message.return_value = self.message
        self.assertEqual(self.run_reserve()[0], 0)
        cap.slack_grant_message.assert_called_once_with(321, TS, THREAD)

    def test_bad_thread_is_rejected_before_lookup(self):
        self.brief.write_text(self.brief.read_text().rstrip() + " thread=not-a-timestamp\n")
        self.assertEqual(self.run_reserve()[0], 76)
        cap.slack_grant_message.assert_not_called()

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
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        env = home / "Downloads/projects/heydonna-app/.env.local"
        env.parent.mkdir(parents=True)
        env.write_text("SLACK_USER_TOKEN=example\n")
        self.message = {"ts": TS, "user": cap.GRANT_AUTHOR, "text": f"GO for #321 at {HEAD} 12b"}
        self.search_result = {"ok": True, "messages": {"matches": [self.message], "paging": {"pages": 1}}}
        for patcher in (mock.patch.object(cap.Path, "home", return_value=home), mock.patch.object(cap, "urlopen")):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def response(payload):
        return contextlib.nullcontext(io.BytesIO(json.dumps(payload).encode()))

    def test_thread_hit_matches_exact_timestamp_and_preserves_grant_checks(self):
        cap.urlopen.return_value = self.response({"ok": True, "messages": [{"ts": THREAD}, self.message]})
        with mock.patch.object(cap, "live_head", return_value=HEAD):
            cap.verify_grant(321, "12b", (HEAD, TS, THREAD))
        cap.urlopen.assert_called_once()
        request = cap.urlopen.call_args.args[0]
        endpoint = urlsplit(request.full_url)
        self.assertEqual(endpoint.path, "/api/conversations.replies")
        self.assertEqual(parse_qs(endpoint.query)["channel"], [cap.GRANT_CHANNEL])
        self.assertEqual(parse_qs(endpoint.query)["ts"], [THREAD])
        self.assertEqual(request.get_header("Authorization"), "Bearer example")

    def test_exact_thread_reply_from_wrong_author_is_not_a_grant(self):
        cap.urlopen.return_value = self.response({"ok": True, "messages": [{**self.message, "user": "UOTHER"}]})
        with mock.patch.object(cap, "live_head", return_value=HEAD), self.assertRaisesRegex(ValueError, "wrong_author"):
            cap.verify_grant(321, "12b", (HEAD, TS, THREAD))
        cap.urlopen.assert_called_once()

    def test_thread_miss_or_failure_falls_back_to_search(self):
        for thread_result in ({"ok": True, "messages": [{**self.message, "ts": THREAD}]},
                              {"ok": False, "error": "thread_not_found"}, URLError("unavailable")):
            with self.subTest(thread_result=thread_result):
                cap.urlopen.reset_mock()
                first = thread_result if isinstance(thread_result, URLError) else self.response(thread_result)
                cap.urlopen.side_effect = [first, self.response(self.search_result)]
                self.assertEqual(cap.slack_grant_message(321, TS, THREAD), self.message)
                self.assertEqual([urlsplit(call.args[0].full_url).path for call in cap.urlopen.call_args_list],
                                 ["/api/conversations.replies", "/api/search.messages"])

    def test_search_reply_and_api_error(self):
        cap.urlopen.return_value = self.response(self.search_result)
        self.assertEqual(cap.slack_grant_message(321, TS), self.message)
        cap.urlopen.return_value = self.response({"ok": False, "error": "unavailable"})
        with self.assertRaises(ValueError):
            cap.slack_grant_message(321, TS)


if __name__ == "__main__":
    unittest.main(verbosity=2)

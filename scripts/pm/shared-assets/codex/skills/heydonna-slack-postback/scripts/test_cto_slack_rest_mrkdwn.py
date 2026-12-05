#!/usr/bin/env python3
"""Tests for the Markdown -> Slack mrkdwn conversion, the readback normalization
and the fail-open bridge-DB recording in cto_slack_rest.py. No network, no real Slack,
no real bridge DB: every Slack call is mocked and BRIDGE_DB points at a temp file."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# main() pre-records verified posts in the tmux-slack-bridge DB (fail-open). Tests must
# never touch the real one: point BRIDGE_DB at a path that cannot exist.
os.environ["BRIDGE_DB"] = "/nonexistent/cto-slack-rest-tests/bridge.db"

import cto_slack_rest as rest
from cto_slack_rest import markdown_to_slack_mrkdwn as convert
from cto_slack_rest import slack_normalize_stored_text as normalize

EXPECTED = rest.EXPECTED_USER_ID

# The real bridge schema (tmux-slack-bridge/bridge.db), including the CHECKs and the two
# unique indexes the INSERT OR IGNORE has to live with.
BRIDGE_SCHEMA = """
CREATE TABLE messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  thread_ts TEXT,
  channel_id TEXT NOT NULL,
  channel_type TEXT NOT NULL CHECK(channel_type IN ('dm', 'channel', 'mention')),
  user_id TEXT NOT NULL,
  user_name TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT 'inbound' CHECK(direction IN ('inbound', 'outbound')),
  body TEXT NOT NULL,
  has_images INTEGER NOT NULL DEFAULT 0,
  has_snippets INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX uq_messages_channel_ts ON messages(channel_id, ts);
CREATE UNIQUE INDEX uq_messages_outbound_delivery_key
  ON messages(channel_id, COALESCE(thread_ts, ''), body) WHERE direction = 'outbound';
"""


class ConvertTest(unittest.TestCase):
    def test_bold_is_converted_every_time_on_a_line(self) -> None:
        self.assertEqual(convert("**a** and **b** end"), "*a* and *b* end")

    def test_headings_become_bold_lines_at_any_level(self) -> None:
        self.assertEqual(convert("# One\n## Two\n### Three  \nbody"), "*One*\n*Two*\n*Three*\nbody")

    def test_heading_that_is_already_bold_is_not_double_wrapped(self) -> None:
        self.assertEqual(convert("## **Status**"), "*Status*")

    def test_hash_without_space_and_mid_line_hash_are_not_headings(self) -> None:
        self.assertEqual(convert("#123 and a # b\n####### seven"), "#123 and a # b\n####### seven")

    def test_links_become_slack_links(self) -> None:
        self.assertEqual(
            convert("see [PR 1](https://github.com/o/r/pull/1) and [mail](mailto:a@b.com)"),
            "see <https://github.com/o/r/pull/1|PR 1> and <mailto:a@b.com|mail>",
        )

    def test_link_url_with_balanced_parens_is_kept_whole(self) -> None:
        self.assertEqual(
            convert("[w](https://en.wikipedia.org/wiki/A_(b))"),
            "<https://en.wikipedia.org/wiki/A_(b)|w>",
        )

    def test_non_http_link_targets_are_left_alone(self) -> None:
        self.assertEqual(convert("[x](#anchor) [y](./rel.md)"), "[x](#anchor) [y](./rel.md)")

    def test_spaced_double_stars_are_not_bold(self) -> None:
        self.assertEqual(convert("2 ** 3 and 4 ** 5"), "2 ** 3 and 4 ** 5")

    def test_inline_code_is_preserved(self) -> None:
        text = "`**no** # not [a](https://b)` but **yes** and [l](https://u)"
        self.assertEqual(
            convert(text), "`**no** # not [a](https://b)` but *yes* and <https://u|l>"
        )

    def test_fenced_block_is_preserved_including_heading_like_lines(self) -> None:
        fenced = "```\n# comment **x** [a](https://b)\n__init__\n```"
        self.assertEqual(convert(fenced + "\n**after**\n# Head"), fenced + "\n*after*\n*Head*")

    def test_fence_with_language_tag_is_preserved(self) -> None:
        fenced = "```python\n# **keep**\n```"
        self.assertEqual(convert(fenced), fenced)

    def test_code_span_at_line_start_does_not_make_a_mid_line_heading(self) -> None:
        self.assertEqual(convert("`x` # tail"), "`x` # tail")

    def test_code_span_inside_link_label_and_heading(self) -> None:
        self.assertEqual(
            convert("# Use `**x**`\n[`a`](https://u)"),
            "*Use `**x**`*\n<https://u|`a`>",
        )

    def test_pipe_table_rows_are_left_untouched(self) -> None:
        table = "| **Blockers** | [a](https://b) |\n|---|---|\n| x | y |"
        self.assertEqual(convert(table), table)
        self.assertEqual(convert(table + "\n**after**"), table + "\n*after*")

    def test_legacy_flavour_converts_underscores_and_table_bold_but_not_in_code(self) -> None:
        self.assertEqual(convert("__it__ `__init__`", legacy=True), "_it_ `__init__`")
        self.assertEqual(convert("| **a** | __b__ |", legacy=True), "| *a* | _b_ |")
        self.assertEqual(convert("__it__"), "__it__")  # default flavour leaves it alone

    def test_is_idempotent(self) -> None:
        samples = [
            "**a** [l](https://u)\n# H\n`**c**`",
            "plain *already bold* and <https://u|l>",
            "| **a** | b |\n|---|---|\n| 1 | 2 |",
        ]
        for text in samples:
            once = convert(text)
            self.assertEqual(convert(once), once, text)

    def test_text_with_a_nul_byte_is_returned_unchanged(self) -> None:
        self.assertEqual(convert("**a**\x00"), "**a**\x00")


class NormalizeTest(unittest.TestCase):
    def test_unwraps_slack_autolinks(self) -> None:
        self.assertEqual(normalize("go <https://example.com/a?x=1&amp;y=2> now"), "go https://example.com/a?x=1&y=2 now")
        self.assertEqual(normalize("<https://example.com|https://example.com>"), "https://example.com")
        self.assertEqual(normalize("<http://www.example.org|www.example.org>"), "www.example.org")
        self.assertEqual(normalize("<mailto:a@b.com|a@b.com> <mailto:c@d.com>"), "a@b.com c@d.com")

    def test_keeps_real_labelled_links(self) -> None:
        self.assertEqual(normalize("<https://u.example/p|PR 1>"), "<https://u.example/p|PR 1>")

    def test_unescapes_entities_in_the_right_order(self) -> None:
        self.assertEqual(normalize("1 &lt; 2 &gt; 0 &amp; done"), "1 < 2 > 0 & done")
        self.assertEqual(normalize("&amp;lt; stays a literal entity"), "&lt; stays a literal entity")

    def test_both_sides_normalize_to_the_same_form(self) -> None:
        sent = "see https://example.com/a?x=1&y=2 and a@b.com, 1 < 2 & [PR](https://u.example/p)"
        sent = convert(sent)
        stored = (
            "see <https://example.com/a?x=1&amp;y=2> and <mailto:a@b.com|a@b.com>, "
            "1 &lt; 2 &amp; <https://u.example/p|PR>"
        )
        self.assertEqual(normalize(stored), normalize(sent))

    def test_real_differences_still_differ(self) -> None:
        self.assertNotEqual(normalize("<https://a.example>"), normalize("https://b.example"))
        self.assertNotEqual(normalize("one &amp; two"), normalize("one and two"))


class _Reply:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> "_Reply":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def run_main(argv_extra, *, text, stored_text=None, stored_user=EXPECTED, stored_thread=None,
             posted_extra=None, env=None, patches=None):
    """Run cto_slack_rest.main() with every Slack call mocked. Returns a dict."""
    sent: dict = {}

    def fake_slack_call(method, token, payload=None):
        if method == "auth.test":
            return {"ok": True, "user_id": EXPECTED}
        sent.update(payload or {})
        return {"ok": True, "ts": "123.456", **(posted_extra or {})}

    def fake_urlopen(request, timeout=None):
        message = {
            "ts": "123.456",
            "user": stored_user,
            "text": stored_text(sent["text"]) if stored_text else sent["text"],
        }
        if stored_thread:
            message["thread_ts"] = stored_thread
        return _Reply(json.dumps({"ok": True, "messages": [message]}).encode())

    stdout, stderr = io.StringIO(), io.StringIO()
    error = None
    rc = None
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, {"SLACK_CTO_BOT_TOKEN": "token", **(env or {})}))
        stack.enter_context(mock.patch.object(sys, "argv", ["cto_slack_rest.py", "--channel", "C123", "--text", text, *argv_extra]))
        stack.enter_context(mock.patch.object(rest, "slack_call", side_effect=fake_slack_call))
        stack.enter_context(mock.patch.object(rest.urllib.request, "urlopen", side_effect=fake_urlopen))
        for target, name, value in patches or []:
            stack.enter_context(mock.patch.object(target, name, value))
        stack.enter_context(contextlib.redirect_stdout(stdout))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        try:
            rc = rest.main()
        except SystemExit as exc:
            error = exc
    return {"rc": rc, "error": error, "stdout": stdout.getvalue(), "stderr": stderr.getvalue(), "sent": sent}


class SenderMrkdwnTest(unittest.TestCase):
    def test_payload_receipt_and_readback_use_the_converted_text(self) -> None:
        raw = "**Done**: see [PR](https://github.com/o/r/pull/1) & `**x**`\n## Next\nstep"
        converted = "*Done*: see <https://github.com/o/r/pull/1|PR> & `**x**`\n*Next*\nstep"
        result = run_main(
            [], text=raw,
            # Slack stores & as &amp; and keeps the labelled link as sent.
            stored_text=lambda sent: sent.replace("&", "&amp;"),
        )
        self.assertIsNone(result["error"])
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["sent"]["text"], converted)
        self.assertEqual(
            json.loads(result["stdout"])["text_sha256"], hashlib.sha256(converted.encode()).hexdigest()
        )

    def test_readback_accepts_slack_autolinks_and_entity_escaping(self) -> None:
        raw = "visit https://example.com/a?x=1&y=2 mail a@b.com and www.example.org then 1 < 2 > 0 & done"

        def slackify(sent: str) -> str:
            return (
                "visit <https://example.com/a?x=1&amp;y=2> mail <mailto:a@b.com|a@b.com> and "
                "<http://www.example.org|www.example.org> then 1 &lt; 2 &gt; 0 &amp; done"
            )

        result = run_main([], text=raw, stored_text=slackify)
        self.assertIsNone(result["error"])
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["sent"]["text"], raw)

    def test_readback_checks_stay_strict(self) -> None:
        mismatch = run_main([], text="hello **world**", stored_text=lambda sent: sent + " tampered")
        self.assertEqual(str(mismatch["error"]), "stored_text_mismatch")
        author = run_main([], text="hello", stored_user="U0SOMEONEELSE")
        self.assertIn("stored_author_mismatch", str(author["error"]))
        thread = run_main(["--thread-ts", "999.001"], text="hello", stored_thread="111.222")
        self.assertIn("stored_thread_mismatch", str(thread["error"]))
        other_url = run_main([], text="see https://a.example/x", stored_text=lambda s: "see <https://b.example/x>")
        self.assertEqual(str(other_url["error"]), "stored_text_mismatch")


class BridgeRecordTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = str(Path(self._tmp.name) / "bridge.db")
        # No grace wait by default (immediate INSERT, the literal slack-send.sh pattern);
        # the grace tests below set their own.
        patcher = mock.patch.object(rest, "BRIDGE_CLAIM_GRACE_SECONDS", 0.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_db(self) -> None:
        con = sqlite3.connect(self.db)
        con.executescript(BRIDGE_SCHEMA)
        con.commit()
        con.close()

    def _rows(self) -> list[tuple]:
        con = sqlite3.connect(self.db)
        try:
            return con.execute(
                "SELECT ts, thread_ts, channel_id, channel_type, user_id, user_name, direction, body FROM messages"
            ).fetchall()
        finally:
            con.close()

    def test_verified_post_is_recorded_exactly_like_slack_send(self) -> None:
        self._make_db()
        result = run_main(
            ["--thread-ts", "999.001"], text="hello **there**", stored_thread="999.001",
            posted_extra={"channel": "D0TEST", "message": {"text": "hello *there*"}},
            env={"BRIDGE_DB": self.db},
        )
        self.assertEqual(result["rc"], 0, result["stderr"])
        self.assertEqual(result["stderr"], "")
        self.assertEqual(
            self._rows(),
            [("123.456", "999.001", "D0TEST", "dm", EXPECTED, "cto_slack_rest.py", "outbound", "hello *there*")],
        )

    def test_channel_post_without_thread_and_without_response_message(self) -> None:
        self._make_db()
        result = run_main([], text="hello", env={"BRIDGE_DB": self.db})
        self.assertEqual(result["rc"], 0, result["stderr"])
        self.assertEqual(
            self._rows(),
            [("123.456", None, "C123", "channel", EXPECTED, "cto_slack_rest.py", "outbound", "hello")],
        )

    def test_duplicate_record_is_ignored_not_an_error(self) -> None:
        self._make_db()
        for _ in range(2):
            result = run_main([], text="hello", env={"BRIDGE_DB": self.db})
            self.assertEqual(result["rc"], 0)
            self.assertEqual(result["stderr"], "")
        self.assertEqual(len(self._rows()), 1)

    def test_failures_are_fail_open_and_leave_the_delivery_result_unchanged(self) -> None:
        baseline = run_main([], text="hello", env={"BRIDGE_DB": str(Path(self._tmp.name) / "absent.db")})
        self.assertEqual(baseline["rc"], 0)
        self.assertFalse((Path(self._tmp.name) / "absent.db").exists())  # a missing DB is never created
        self.assertEqual(baseline["stderr"].count("\n"), 1)
        self.assertIn("bridge-db record skipped", baseline["stderr"])

        # missing table: a real SQLite file that has no messages table
        empty = Path(self._tmp.name) / "empty.db"
        sqlite3.connect(empty).close()
        no_table = run_main([], text="hello", env={"BRIDGE_DB": str(empty)})

        # locked DB: another connection holds an exclusive lock for the whole call
        self._make_db()
        locker = sqlite3.connect(self.db, isolation_level=None)
        locker.execute("BEGIN EXCLUSIVE")
        self.addCleanup(locker.close)
        locked = run_main(
            [], text="hello", env={"BRIDGE_DB": self.db},
            patches=[(rest, "BRIDGE_DB_TIMEOUT_SECONDS", 0.05)],
        )
        locker.execute("ROLLBACK")

        # a directory where the DB file should be
        directory = run_main([], text="hello", env={"BRIDGE_DB": self._tmp.name})

        for label, result in (("missing table", no_table), ("locked", locked), ("directory", directory)):
            with self.subTest(label):
                self.assertIsNone(result["error"])
                self.assertEqual(result["rc"], 0)
                self.assertEqual(result["stdout"], baseline["stdout"])  # identical delivery receipt
                self.assertEqual(result["stderr"].count("\n"), 1, result["stderr"])
                self.assertIn("bridge-db record skipped", result["stderr"])
        self.assertEqual(self._rows(), [])  # nothing slipped in while locked

    def test_nothing_is_recorded_when_verification_fails(self) -> None:
        self._make_db()
        result = run_main(
            [], text="hello", stored_text=lambda sent: sent + " tampered", env={"BRIDGE_DB": self.db}
        )
        self.assertEqual(str(result["error"]), "stored_text_mismatch")
        self.assertEqual(self._rows(), [])

    def _insert_inbound_claim(self) -> None:
        con = sqlite3.connect(self.db)
        con.execute(
            "INSERT INTO messages (ts, thread_ts, channel_id, channel_type, user_id, user_name, direction, body) "
            "VALUES ('123.456', NULL, 'C123', 'channel', ?, 'Abhijit CTO', 'inbound', 'bridge copy')",
            (EXPECTED,),
        )
        con.commit()
        con.close()

    def test_bridge_claim_is_never_pre_empted(self) -> None:
        # The bridge forwards CTO posts to PM and drops any message that already has a row,
        # so a row the bridge already claimed must be left exactly as it is.
        self._make_db()
        self._insert_inbound_claim()
        result = run_main([], text="hello", env={"BRIDGE_DB": self.db})
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["stderr"], "")
        self.assertEqual(
            self._rows(),
            [("123.456", None, "C123", "channel", EXPECTED, "Abhijit CTO", "inbound", "bridge copy")],
        )

    def test_waits_for_a_late_bridge_claim_then_skips(self) -> None:
        self._make_db()
        threading.Timer(0.3, self._insert_inbound_claim).start()
        started = time.monotonic()
        with mock.patch.object(rest, "BRIDGE_CLAIM_GRACE_SECONDS", 5.0), mock.patch.object(
            rest, "BRIDGE_CLAIM_POLL_SECONDS", 0.05
        ):
            result = run_main([], text="hello", env={"BRIDGE_DB": self.db})
        self.assertEqual(result["rc"], 0)
        self.assertLess(time.monotonic() - started, 4.0)  # returned on the claim, not the deadline
        self.assertEqual([row[5:7] for row in self._rows()], [("Abhijit CTO", "inbound")])

    def test_records_after_the_grace_when_the_bridge_never_claims(self) -> None:
        self._make_db()
        started = time.monotonic()
        with mock.patch.object(rest, "BRIDGE_CLAIM_GRACE_SECONDS", 0.3), mock.patch.object(
            rest, "BRIDGE_CLAIM_POLL_SECONDS", 0.05
        ):
            result = run_main([], text="hello", env={"BRIDGE_DB": self.db})
        self.assertEqual(result["rc"], 0)
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertEqual([row[5:7] for row in self._rows()], [("cto_slack_rest.py", "outbound")])


if __name__ == "__main__":
    unittest.main()

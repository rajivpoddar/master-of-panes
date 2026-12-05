#!/usr/bin/env python3
"""Shell-level tests of slack-send.sh Markdown -> Slack mrkdwn conversion.

slack-send.sh is run for real, but curl is a stub first on PATH that records the
chat.postMessage payload and returns a canned ok:true. No network, no Slack, and the
bridge DB is pointed at a path that cannot exist. Also asserts parity with the
faithful copy of the converter in the CTO REST guard (cto_slack_rest.py)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SEND = Path(__file__).resolve().parent / "slack-send.sh"
CODEX_SCRIPTS = Path("/Users/rajiv/.codex/skills/heydonna-slack-postback/scripts")

STUB_CURL = """#!/bin/bash
out="${STUB_CURL_OUT:?}"
while [ $# -gt 0 ]; do
  case "$1" in
    -d) printf '%s' "$2" > "$out"; shift 2 ;;
    *) shift ;;
  esac
done
printf '{"ok":true,"ts":"1700000000.000100","channel":"C0TEST"}'
"""

LANE_VARS = ("PROXY_AGENT_RUN_TOKEN", "PROXY_AGENT_TYPE", "PROXY_AGENT_NAME", "SLACK_SEND_AS", "SLACK_SEND_SELFTEST")


def send(message: str) -> tuple[subprocess.CompletedProcess, dict | None]:
    with tempfile.TemporaryDirectory() as tmp:
        stub_dir = Path(tmp) / "bin"
        stub_dir.mkdir()
        stub = stub_dir / "curl"
        stub.write_text(STUB_CURL)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        (Path(tmp) / ".env.local").write_text("SLACK_BOT_TOKEN=xoxb-test\n")
        payload_file = Path(tmp) / "payload.json"
        env = {k: v for k, v in os.environ.items() if k not in LANE_VARS}
        env.update(
            PATH=f"{stub_dir}:{env['PATH']}",
            STUB_CURL_OUT=str(payload_file),
            BRIDGE_DB="/nonexistent/slack-send-tests/bridge.db",
        )
        done = subprocess.run(
            ["bash", str(SEND), "-c", "C0TEST", "-f"],
            input=message, text=True, capture_output=True, cwd=tmp, env=env, timeout=60,
        )
        payload = json.loads(payload_file.read_text()) if payload_file.exists() else None
    return done, payload


def sent_text(message: str) -> str:
    done, payload = send(message)
    assert done.returncode == 0, done.stderr
    assert payload is not None
    return payload["text"]


class SlackSendMrkdwnTest(unittest.TestCase):
    def test_bold_heading_and_link_are_converted(self) -> None:
        text = sent_text("# Title\n**Done**: see [PR](https://github.com/o/r/pull/1)\n### **Already**")
        self.assertEqual(text, "*Title*\n*Done*: see <https://github.com/o/r/pull/1|PR>\n*Already*")

    def test_blocks_carry_the_converted_text_too(self) -> None:
        done, payload = send("**x** [l](https://u.example)")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(payload["blocks"][0]["text"]["text"], "*x* <https://u.example|l>")

    def test_inline_code_is_preserved(self) -> None:
        self.assertEqual(
            sent_text("`**no** # not [a](https://b)` but **yes**"),
            "`**no** # not [a](https://b)` but *yes*",
        )

    def test_fenced_block_is_preserved_and_language_tag_is_still_dropped(self) -> None:
        text = sent_text("```python\n# comment **x** [a](https://b)\n__init__\n```\n**after**")
        self.assertEqual(text, "```\n# comment **x** [a](https://b)\n__init__\n```\n*after*")

    def test_legacy_underscore_italic_and_table_bold_still_work_outside_code(self) -> None:
        self.assertEqual(sent_text("__it__ `__init__`"), "_it_ `__init__`")
        table = sent_text("| A | B |\n|---|---|\n| **x** | __y__ |")
        self.assertEqual(table, "| A | B |\n|---|---|\n| *x* | _y_ |")

    def test_plain_text_and_success_receipt_are_unchanged(self) -> None:
        done, payload = send("plain message, no markdown")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "OK ts=1700000000.000100 channel=C0TEST\n")
        self.assertEqual(payload["text"], "plain message, no markdown")
        self.assertEqual(payload["channel"], "C0TEST")

    def test_builtin_selftest_still_passes(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in LANE_VARS}
        env["SLACK_SEND_SELFTEST"] = "1"
        done = subprocess.run(["bash", str(SEND)], capture_output=True, text=True, env=env, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("SELFTEST: all assertions passed", done.stdout)


@unittest.skipUnless(CODEX_SCRIPTS.is_dir(), "CTO REST guard not installed")
class ParityWithCtoRestTest(unittest.TestCase):
    def test_inline_copy_matches_markdown_to_slack_mrkdwn_legacy(self) -> None:
        sys.path.insert(0, str(CODEX_SCRIPTS))
        try:
            import cto_slack_rest
        finally:
            sys.path.remove(str(CODEX_SCRIPTS))
        corpus = [
            "plain",
            "**a** and **b**",
            "# H1\n## H2\n### **bold head**\n#123 not a heading\nx # y",
            "[a](https://u.example/p) [b](mailto:a@b.com) [c](#anchor) [d](https://en.wikipedia.org/wiki/A_(b))",
            "`**c** # [a](https://b)` **d** [e](https://f)",
            "```\n# c **x** [a](https://b)\n__i__\n```\n**after**\n# Head",
            "# Use `**x**`\n[`a`](https://u)",
            "| **a** | [b](https://u) |\n|---|---|\n| __x__ | y |\n**after**",
            "2 ** 3 and 4 ** 5 and __it__ and `__init__`",
            "## **Status**  \ntext",
        ]
        for message in corpus:
            with self.subTest(message=message):
                self.assertEqual(
                    sent_text(message), cto_slack_rest.markdown_to_slack_mrkdwn(message, legacy=True)
                )


if __name__ == "__main__":
    unittest.main()

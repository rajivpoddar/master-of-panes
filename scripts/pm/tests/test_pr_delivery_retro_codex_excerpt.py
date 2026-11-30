"""Focused test: retro persists a bounded body excerpt for Codex-bot comments.

Runs under pytest or plain `python3 -m unittest`.
"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ASSETS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retro = load("pr-delivery-retro")


def mentions(comments):
    pr = {"number": 99999, "headRefName": "fixture-branch", "createdAt": "", "comments": comments, "reviews": []}
    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(retro, "fetch_mop_events", return_value=([], None)), \
            patch.object(retro, "COMPANION_MARKER_DIR", Path(tmp) / "missing"), \
            patch.object(retro, "PM_REVIEW_MARKER_GLOBS", []):
        summary, _ = retro.companion_review_summary(pr, None)
    return summary["github_mentions"]


class CodexExcerptTest(unittest.TestCase):
    def test_codex_comment_gets_bounded_excerpt(self):
        body = "Codex review:   P1  " + ("word " * 200)
        out = mentions([{"body": body, "author": {"login": "chatgpt-codex-connector"}}])
        self.assertEqual(len(out), 1)
        excerpt = out[0]["body_excerpt"]
        self.assertLessEqual(len(excerpt), 400)
        self.assertTrue(excerpt.startswith("Codex review: P1 word"))
        self.assertNotIn("\n", excerpt)

    def test_bot_suffix_login_also_matches(self):
        out = mentions([{"body": "Codex found an issue", "author": {"login": "chatgpt-codex-connector[bot]"}}])
        self.assertEqual(out[0]["body_excerpt"], "Codex found an issue")

    def test_other_authors_get_no_excerpt(self):
        out = mentions([{"body": "Codex review by a human", "author": {"login": "someone"}}])
        self.assertEqual(len(out), 1)
        self.assertNotIn("body_excerpt", out[0])


if __name__ == "__main__":
    unittest.main()

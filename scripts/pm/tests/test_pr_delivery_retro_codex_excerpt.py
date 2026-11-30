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


def summary_for(pr):
    pr = {"number": 99999, "headRefName": "fixture-branch", "createdAt": "", "comments": [], "reviews": [], **pr}
    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(retro, "fetch_mop_events", return_value=([], None)), \
            patch.object(retro, "COMPANION_MARKER_DIR", Path(tmp) / "missing"), \
            patch.object(retro, "PM_REVIEW_MARKER_GLOBS", []):
        summary, _ = retro.companion_review_summary(pr, None)
    return summary


INLINE = {
    "id": 4732546096,
    "user": {"login": "chatgpt-codex-connector[bot]"},
    "html_url": "https://github.com/Scribie/heydonna-app/pull/15289#discussion_r4732546096",
    "path": "scripts/ci/change_scope.py",
    "line": 42,
    "commit_id": "abc123",
    # No "Codex"/"code review" wording: the generic mention filter would drop it.
    "body": "**P1** Selection narrows for changed files\n\nThe related-test map skips tests main selects.",
}


class CodexInlineFindingTest(unittest.TestCase):
    def test_inline_codex_comment_kept_with_text_and_permalink(self):
        out = summary_for({"inlineReviewComments": [INLINE]})
        self.assertEqual(out["codex_findings_count"], 1)
        finding = out["codex_findings"][0]
        self.assertEqual(finding["source"], "inline")
        self.assertEqual(finding["permalink"], INLINE["html_url"])
        self.assertEqual(finding["text"], INLINE["body"].strip())
        self.assertEqual(finding["path"], "scripts/ci/change_scope.py")
        # It never reached the generic review-text filter, so it is not a mention.
        self.assertEqual(out["github_mentions"], [])

    def test_findings_survive_the_25_mention_limit(self):
        noise = [{"body": f"Codex review note {i}", "author": {"login": "someone"}} for i in range(30)]
        out = summary_for({"comments": noise, "inlineReviewComments": [INLINE]})
        self.assertEqual(len(out["github_mentions"]), 25)
        self.assertEqual([f["permalink"] for f in out["codex_findings"]], [INLINE["html_url"]])

    def test_comment_and_review_authored_by_codex_are_kept_without_keyword(self):
        out = summary_for({
            "comments": [{"body": "P2 missing guard", "author": {"login": "chatgpt-codex-connector"}, "url": "https://x/c1"}],
            "reviews": [{"body": "P1 race", "author": {"login": "chatgpt-codex-connector"}, "state": "COMMENTED"}],
            "url": "https://x/pr",
        })
        self.assertEqual([f["source"] for f in out["codex_findings"]], ["comment", "review"])
        self.assertEqual(out["codex_findings"][0]["permalink"], "https://x/c1")
        self.assertEqual(out["codex_findings"][1]["permalink"], "https://x/pr")

    def test_other_authors_and_empty_bodies_are_not_findings(self):
        out = summary_for({"inlineReviewComments": [
            {**INLINE, "user": {"login": "someone"}},
            {**INLINE, "body": "  "},
        ]})
        self.assertEqual(out["codex_findings_count"], 0)

    def test_fetch_inline_comments_flattens_paginated_slurp(self):
        pages = '[[{"id": 1}, {"id": 2}], [{"id": 3}]]'
        with patch.object(retro, "sh", return_value=pages) as mocked:
            items, warning = retro.fetch_inline_review_comments(15289)
        self.assertEqual([i["id"] for i in items], [1, 2, 3])
        self.assertIsNone(warning)
        self.assertIn("repos/Scribie/heydonna-app/pulls/15289/comments?per_page=100", mocked.call_args[0][0][-1])


if __name__ == "__main__":
    unittest.main()

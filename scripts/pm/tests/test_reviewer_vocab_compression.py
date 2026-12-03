#!/usr/bin/env python3
"""Focused proof for the 2026-12-04 reviewer-compression + hd-builder vocabulary change.

Checks only the shared-asset files that change touched: the verbatim UI rule pins
survive in the compressed PM reviewers, every touched asset matches its manifest
digest/mode, hd-builder owns QA by default, and the PROPERTIES brief slot is
documented in the proxy-agent skill.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import stat
import unittest

ROOT = pathlib.Path(__file__).parents[3]
SHARED = ROOT / "scripts" / "pm" / "shared-assets"
ROWS = {e["source_path"]: e for e in json.loads((SHARED / "manifest.json").read_text())["entries"]}

RULE = (
    "UI RULE (Rajiv 2026-09-26): Do not gate actions with disabled buttons. Buttons stay "
    "enabled; on click, validate and render an error state on the offending control "
    "(checkbox/field error styling + inline message) and do not proceed. The only allowed "
    "disabled state is the action's own in-flight/double-submit guard. Plans and reviews must "
    "call out any new `disabled=` on a button that encodes a precondition and require the "
    "error-state pattern instead."
)
TOUCHED = [
    "claude/agents/hd-builder.md",
    "claude/project-agents/pm-code-reviewer.md",
    "claude/project-agents/pm-plan-reviewer.md",
    "claude/skills/proxy-agent/SKILL.md",
]
REVIEWERS = TOUCHED[1:3]


def read(src: str) -> str:
    return (SHARED / src).read_text(encoding="utf-8")


class ReviewerPins(unittest.TestCase):
    def test_pm_reviewers_keep_ui_rule_and_verdict_words(self):
        for src in REVIEWERS:
            with self.subTest(src=src):
                body = read(src)
                for pin in (RULE, "No-disabled-button gate", "33-heydonna-ui-product-rules.md",
                            "BLOCKED", "REQUEST_CHANGES"):
                    self.assertIn(pin, body)

    def test_pm_reviewers_keep_every_cited_product_rule(self):
        for src in REVIEWERS:
            with self.subTest(src=src):
                body = read(src)
                for n in (34, 36, 40, 48, 51, 52, 55, 57, 58, 59, 60, 62, 67, 68, 70):
                    self.assertRegex(body, rf"(?i)rules?[^\n]{{0,40}}\b{n}\b|\b{n}-heydonna", f"rule {n}")
                for s in ("S151", "S155"):
                    self.assertIn(s, body)


class ManifestParity(unittest.TestCase):
    def test_touched_assets_match_manifest(self):
        for src in TOUCHED:
            with self.subTest(src=src):
                data = (SHARED / src).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), ROWS[src]["sha256"])
                self.assertEqual(stat.S_IMODE((SHARED / src).stat().st_mode), ROWS[src]["mode"])


class BuilderBrief(unittest.TestCase):
    def test_builder_owns_qa_and_reads_properties(self):
        body = read("claude/agents/hd-builder.md")
        self.assertIn("PROPERTIES:", body)
        self.assertIn("rework QA failures in-lane by default", body)
        self.assertNotIn("run Route A only.", body.replace("(then run Route A only)", ""))

    def test_proxy_agent_documents_properties_slot(self):
        self.assertIn("PROPERTIES: <2-4 precise engineering terms", read("claude/skills/proxy-agent/SKILL.md"))


class StaleClauseCorrections(unittest.TestCase):
    """S1-S4 (CTO ask C0ALZJHGE49 thread 1796323790.788349): reviewers match current rules 56, 40, 42, 43."""

    def test_rule_56_main_ci_cancels_in_progress(self):
        for src in REVIEWERS:
            body = read(src)
            self.assertNotIn("`cancel-in-progress: false`, and a workflow contract test", body, src)
            self.assertIn("`cancel-in-progress: true` for push-to-main `ci.yml`", body, src)

    def test_rule_40_metering_v2_admission(self):
        for src in REVIEWERS:
            body = read(src)
            self.assertIn("O(1) account admission check", body, src)
            self.assertIn("Metering v2", body, src)

    def test_rule_42_snapshots_are_gitignored_not_committed(self):
        for src in REVIEWERS:
            body = read(src)
            self.assertNotIn("and regenerate `app/api/chat/support/docs-context.generated.ts`", body, src)
            self.assertIn("gitignored and regenerated at build (#9302)", body, src)

    def test_rule_43_is_the_24_item_list_without_44px(self):
        for src in REVIEWERS:
            body = read(src)
            self.assertNotIn("17 UX rules", body, src)
            self.assertNotIn("17 rules", body, src)
            self.assertNotIn("targets under 44px)", body, src)
            self.assertIn("24-item rule 43 list", body, src) if "code" in src else self.assertIn("24 items", body, src)
            self.assertIn("item 8 is RETIRED", body, src)


if __name__ == "__main__":
    unittest.main()

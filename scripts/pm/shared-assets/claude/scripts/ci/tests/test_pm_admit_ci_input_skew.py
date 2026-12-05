#!/usr/bin/env python3
"""Regression: admission CI-input skew (PM brief 2026-12-05, PR #15819 head ce01bbe9, CI run 47454820938).

Incident: main ADDED scripts/ci/integration-gated-files.mjs (and the ci.yml step that runs it) after the PR's merge-base. Admission printed
ci_inputs_changed=0 and skipped the main merge; CI ran main's workflow (merge ref) against the PR head's scripts and died with MODULE_NOT_FOUND.
Root cause: pm-admit-ci.sh asked the helper about merge-ref-main-parent..main (lagging path only), never PR merge-base..main.

These tests build temp git repos (rule 60: assert the property over discovered inputs, no hand-kept file list) and ask the helper the SAME question
pm-admit-ci.sh now asks: --base <merge-base(PR head, main)> --main <main>.
Run: python3 -I scripts/ci/tests/test_pm_admit_ci_input_skew.py
"""
import importlib.util
import os
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("inputs_fixture", os.path.join(_HERE, "test_pm_admit_ci_inputs.py"))
assert _spec is not None and _spec.loader is not None
fx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fx)

# main's CI after the added script: ci.yml gains a step that executes a NEW scripts/ci file
CI_YML_WITH_NEW_STEP = fx.CI_YML + "      - run: node scripts/ci/integration-gated-files.mjs\n"
NEW_SCRIPT = "export const gated = [];\n"


class AdmissionSkewTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = fx.Repo(self._tmp.name)
        self.base = self.repo.commit(fx.BASE_FILES, "base")
        # the PR branches here and never touches scripts/ci
        self.repo.git("checkout", "-q", "-b", "pr")
        self.pr_head = self.repo.commit({"app/pr-only.tsx": "export const x = 1\n"}, "pr work")
        self.repo.git("checkout", "-q", "main")

    def ask(self, main):
        """What pm-admit-ci.sh asks: helper over PR merge-base..main."""
        mb = self.repo.git("merge-base", self.pr_head, main)
        rc, lines, err = self.repo.helper(mb, main)
        self.assertEqual(rc, 0, err)
        return lines

    def test_main_adds_ci_input_after_merge_base_forces_merge(self):
        main = self.repo.commit({
            "scripts/ci/integration-gated-files.mjs": NEW_SCRIPT,
            ".github/workflows/ci.yml": CI_YML_WITH_NEW_STEP,
        }, "main adds a CI input")
        self.assertIn("scripts/ci/integration-gated-files.mjs", self.ask(main))

    def test_added_input_is_flagged_even_when_a_later_main_commit_hides_it_from_lagp_range(self):
        # The incident shape: the merge ref's main parent already contains the addition, so parent..main shows nothing,
        # while the PR head (branched earlier) lacks the file. Only merge-base..main exposes the skew.
        lagp = self.repo.commit({
            "scripts/ci/integration-gated-files.mjs": NEW_SCRIPT,
            ".github/workflows/ci.yml": CI_YML_WITH_NEW_STEP,
        }, "main adds a CI input")
        main = self.repo.commit({"app/unrelated.tsx": "export const y = 2\n"}, "later unrelated main move")
        rc, lines, err = self.repo.helper(lagp, main)
        self.assertEqual((rc, lines), (0, []), "old range (merge-ref parent..main) saw no CI input change: " + err)
        self.assertIn("scripts/ci/integration-gated-files.mjs", self.ask(main))

    def test_modified_and_deleted_ci_inputs_also_force_merge(self):
        modified = self.repo.commit({"scripts/ci/change_scope.py": "print('scope v2')\n"}, "main edits an input")
        self.assertIn("scripts/ci/change_scope.py", self.ask(modified))
        self.repo.git("rm", "-q", "scripts/ci/run-e2e.sh")
        self.repo.git("commit", "-q", "-m", "main deletes an input")
        deleted = self.repo.git("rev-parse", "HEAD")
        self.assertIn("scripts/ci/run-e2e.sh", self.ask(deleted))

    def test_main_without_ci_input_change_skips(self):
        main = self.repo.commit({"app/other.tsx": "export const z = 3\n"}, "main app-only move")
        self.assertEqual(self.ask(main), [])

    def test_pr_only_ci_change_skips(self):
        # a CI input changed on the PR branch only: nothing on main moved, so no merge is required
        self.repo.git("checkout", "-q", "pr")
        self.pr_head = self.repo.commit({"scripts/ci/change_scope.py": "print('pr edit')\n"}, "pr edits an input")
        self.repo.git("checkout", "-q", "main")
        main = self.repo.commit({"app/other.tsx": "export const z = 3\n"}, "main app-only move")
        self.assertEqual(self.ask(main), [])


if __name__ == "__main__":
    unittest.main()

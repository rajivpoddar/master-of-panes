#!/usr/bin/env python3
"""Tests for pm-admit-ci-inputs.py (PM brief 2026-11-27, Rajiv OK C0ALZJHGE49 thread 1795754821.658339, ts 1795761962.862319).

Trusted CI inputs are limited to what ci.yml and e2e.yml execute for a PR run. Each case builds a temp git repo (rule 60: the
property is checked on discovered files, no hand-kept list of the real repo) and asks the helper which paths main changed.
Run: python3 -I ~/.claude/scripts/ci/tests/test_pm_admit_ci_inputs.py
"""
import os
import subprocess
import tempfile
import unittest

HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pm-admit-ci-inputs.py")

CI_YML = """name: CI
on:
  pull_request:
jobs:
  scope:
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/setup
      - run: python3 scripts/ci/change_scope.py --rules scripts/ci/scope_rules.json
      - run: bash scripts/ci/tests/test-gate.sh
"""
E2E_YML = """name: E2E
on:
  pull_request:
    types: [labeled]
jobs:
  e2e:
    uses: ./.github/workflows/e2e-reusable.yml
"""
REUSABLE_YML = """on:
  workflow_call:
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - run: bash scripts/ci/run-e2e.sh
"""
# perf.yml HAS a pull_request trigger and runs a script: before the 2026-11-27 narrowing it counted as a trusted input
PERF_YML = """name: Perf
on:
  pull_request:
jobs:
  perf:
    runs-on: ubuntu-latest
    steps:
      - run: python3 scripts/perf/bench.py
"""
DEPLOY_YML = """name: Deploy
on:
  push:
    branches: [main]
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: bash scripts/deploy/ship.sh
"""

BASE_FILES = {
    ".github/workflows/ci.yml": CI_YML,
    ".github/workflows/e2e.yml": E2E_YML,
    ".github/workflows/e2e-reusable.yml": REUSABLE_YML,
    ".github/workflows/perf.yml": PERF_YML,
    ".github/workflows/deploy-site.yml": DEPLOY_YML,
    ".github/actions/setup/action.yml": "name: setup\nruns:\n  using: composite\n  steps: []\n",
    "scripts/ci/change_scope.py": "import json\nprint('scope')\n",
    "scripts/ci/scope_rules.json": "{}\n",
    "scripts/ci/run-e2e.sh": "#!/usr/bin/env bash\necho e2e\n",
    "scripts/ci/tests/test_change_scope.py": "def test_x():\n    pass\n",
    # executed by ci.yml, yet a test of the CI scripts, not an input to what a PR run selects (old helper counted it)
    "scripts/ci/tests/test-gate.sh": "#!/usr/bin/env bash\necho gate\n",
    "scripts/perf/bench.py": "print('bench')\n",
    "scripts/deploy/ship.sh": "#!/usr/bin/env bash\necho ship\n",
    "app/page.tsx": "export default function P() { return null }\n",
}


class Repo:
    def __init__(self, root):
        self.root = root
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
        return subprocess.run(
            ["git", "-C", self.root, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.strip()

    def commit(self, files, msg="c", executable=()):
        for rel, body in files.items():
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(body)
            if rel in executable or rel.endswith(".sh"):
                os.chmod(path, 0o755)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def helper(self, base, main):
        r = subprocess.run(["python3", "-I", HELPER, "--repo", self.root, "--base", base, "--main", main],
                           capture_output=True, text=True)
        return r.returncode, [ln for ln in r.stdout.splitlines() if ln], r.stderr


class CiInputScopeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Repo(self._tmp.name)
        self.base = self.repo.commit(BASE_FILES, "base")

    def changed(self, files, **kw):
        main = self.repo.commit(files, "main move", **kw)
        rc, out, err = self.repo.helper(self.base, main)
        self.assertEqual(rc, 0, err)
        return out

    # --- not inputs: the 2026-11-27 deadlock cases -------------------------------------------------------------------------
    def test_perf_yml_only_delta_is_no_input_change(self):
        self.assertEqual(self.changed({".github/workflows/perf.yml": PERF_YML + "# tweak\n"}), [])

    def test_deploy_workflow_only_delta_is_no_input_change(self):
        self.assertEqual(self.changed({".github/workflows/deploy-site.yml": DEPLOY_YML + "# tweak\n"}), [])

    def test_script_run_only_by_unrelated_workflow_is_no_input(self):
        self.assertEqual(self.changed({"scripts/perf/bench.py": "print('bench v2')\n", "scripts/deploy/ship.sh": "#!/bin/sh\necho 2\n"}), [])

    def test_scripts_ci_tests_only_delta_is_no_input_change(self):
        self.assertEqual(self.changed({"scripts/ci/tests/test_change_scope.py": "def test_x():\n    assert True\n",
                                       "scripts/ci/tests/test-gate.sh": "#!/usr/bin/env bash\necho gate v2\n"}), [])

    def test_app_file_only_delta_is_no_input_change(self):
        self.assertEqual(self.changed({"app/page.tsx": "export default function P() { return 1 }\n"}), [])

    def test_mixed_noninput_delta_stays_clean(self):
        self.assertEqual(self.changed({
            ".github/workflows/perf.yml": PERF_YML + "# a\n",
            "scripts/ci/tests/test_change_scope.py": "def test_y():\n    pass\n",
            "app/page.tsx": "export default function P() { return 2 }\n",
        }), [])

    # --- inputs: a change that must still force a main merge ---------------------------------------------------------------
    def test_ci_yml_change_is_an_input_change(self):
        self.assertEqual(self.changed({".github/workflows/ci.yml": CI_YML + "# tweak\n"}), [".github/workflows/ci.yml"])

    def test_e2e_yml_change_is_an_input_change(self):
        self.assertEqual(self.changed({".github/workflows/e2e.yml": E2E_YML + "# tweak\n"}), [".github/workflows/e2e.yml"])

    def test_reusable_workflow_used_by_e2e_is_an_input(self):
        self.assertEqual(self.changed({".github/workflows/e2e-reusable.yml": REUSABLE_YML + "# tweak\n"}),
                         [".github/workflows/e2e-reusable.yml"])

    def test_composite_action_used_by_ci_is_an_input(self):
        self.assertEqual(self.changed({".github/actions/setup/action.yml": "name: setup2\nruns:\n  using: composite\n  steps: []\n"}),
                         [".github/actions/setup/action.yml"])

    def test_entrypoint_script_executed_by_ci_is_an_input(self):
        self.assertEqual(self.changed({"scripts/ci/change_scope.py": "import json\nprint('scope v2')\n"}), ["scripts/ci/change_scope.py"])

    def test_script_executed_through_reusable_workflow_is_an_input(self):
        self.assertEqual(self.changed({"scripts/ci/run-e2e.sh": "#!/usr/bin/env bash\necho e2e v2\n"}), ["scripts/ci/run-e2e.sh"])

    def test_config_beside_entrypoint_is_an_input(self):
        self.assertEqual(self.changed({"scripts/ci/scope_rules.json": '{"v": 2}\n'}), ["scripts/ci/scope_rules.json"])

    def test_input_and_noninput_together_report_only_the_input(self):
        self.assertEqual(self.changed({
            ".github/workflows/perf.yml": PERF_YML + "# a\n",
            ".github/workflows/ci.yml": CI_YML + "# b\n",
            "scripts/ci/tests/test_change_scope.py": "def test_z():\n    pass\n",
        }), [".github/workflows/ci.yml"])

    def test_workflow_added_at_main_is_caught_when_it_is_a_pr_run_workflow(self):
        # base has no e2e.yml: adding it on main is an input change (discovery runs at both commits)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Repo(tmp.name)
        files = {k: v for k, v in BASE_FILES.items() if k != ".github/workflows/e2e.yml"}
        base = repo.commit(files, "base")
        main = repo.commit({".github/workflows/e2e.yml": E2E_YML}, "add e2e")
        rc, out, err = repo.helper(base, main)
        self.assertEqual((rc, out), (0, [".github/workflows/e2e.yml"]), err)

    # --- fail closed stays ------------------------------------------------------------------------------------------------
    def test_unresolved_trusted_read_outside_github_still_fails_closed(self):
        bad_ci = CI_YML + '      - run: git show "$WORKFLOW_SHA:scripts/ci/$NAME"\n'
        base = self.repo.commit({".github/workflows/ci.yml": bad_ci}, "ci reads a variable path")
        main = self.repo.commit({"app/page.tsx": "export default function P() { return 3 }\n"}, "main move")
        rc, out, err = self.repo.helper(base, main)
        self.assertEqual((rc, out), (1, []), err)
        self.assertIn("unresolved trusted read", err)

    def test_variable_read_under_github_widens_to_that_prefix_instead_of_failing(self):
        # ci.yml reads .github/workflows/<variable> from a revision: only .github files are reachable, so every file under the
        # literal prefix is an input (conservative superset), and the run is NOT unknown.
        wide_ci = CI_YML + '      - run: git show "$WORKFLOW_SHA:.github/workflows/$NAME"\n'
        base = self.repo.commit({".github/workflows/ci.yml": wide_ci}, "ci reads a workflow by variable")
        main = self.repo.commit({".github/workflows/perf.yml": PERF_YML + "# wide\n"}, "perf move")
        rc, out, err = self.repo.helper(base, main)
        self.assertEqual((rc, out), (0, [".github/workflows/perf.yml"]), err)

    def test_not_a_full_sha_is_refused(self):
        rc, out, _ = self.repo.helper("abc", self.base)
        self.assertEqual((rc, out), (1, []))

    def test_no_changed_files_prints_nothing(self):
        rc, out, _ = self.repo.helper(self.base, self.base)
        self.assertEqual((rc, out), (0, []))


if __name__ == "__main__":
    unittest.main(verbosity=1)

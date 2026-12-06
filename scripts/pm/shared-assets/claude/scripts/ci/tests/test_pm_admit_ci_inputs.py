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


# --- a bash array indexed in a trusted read (lane proxy-tool-admit62) ------------------------------------------------------
# e2e.yml at main 96a791a5 (#15993) reads its analyzer closure as `CLOSURE_PATHS=(a b c d)` then `--path "${CLOSURE_PATHS[n]}"`. The
# helper could not resolve `${NAME[n]}`, so every admission whose merge-base was older than #15993 was refused as UNKNOWN. A reference
# to an array assigned from a LITERAL list in the same step now resolves; anything else still fails closed.
# The step below is the real "Classify paid E2E scope" step of e2e.yml at 96a791a5 (lines 151-252), verbatim.
E2E_CLOSURE_STEP = r"""on:
  pull_request:
jobs:
  paid-scope:
    runs-on: ubuntu-latest
    steps:
      - name: Classify paid E2E scope
        id: classify
        env:
          GH_TOKEN: ${{ github.token }}
          BASE_SHA: ${{ github.event_name == 'pull_request' && github.event.pull_request.base.sha || github.event.before }}
          HEAD_SHA: ${{ github.event_name == 'pull_request' && github.event.pull_request.head.sha || github.sha }}
          EVENT_NAME: ${{ github.event_name }}
          BASE_REF: ${{ github.event.pull_request.base.ref }}
          WORKFLOW_SHA: ${{ github.workflow_sha }}
          EXACT_ACTIVATION: ${{ github.event_name == 'pull_request' && github.event.action == 'labeled' && github.event.label.name == format('ci-head:{0}', github.event.pull_request.head.sha) && github.event.pull_request.head.repo.full_name == github.repository }}
          OPS_SCOPE_SHA256: d4dfd851e4cdd725d7ebcbe4e18c4efa358c6e9f57b5845aa7a11ed9a4f7b79d
        run: |
          set -euo pipefail
          # Checkout-free trusted materialization (Rajiv, C0ALZJHGE49 thread
          # 1792303256.178939): the reviewed, hash-pinned ops tool fetches
          # change_scope.py and its rules from the EXACT workflow commit through the
          # GitHub API, verified against their git blob ids (never the PR head), and
          # the changed files through the compare API. Full-history checkouts had
          # filled the ops runners with 5-8 GB of .git each. Any API error or
          # truncated/partial result fails full: every gate runs, nothing is exempt.
          emit_fail_full() {
            printf '%s\n' scope=fail_full test_only=false control_plane_only=false site_scoped=false paid_ci_exempt=false product_changed=true ci_required=true e2e_required=true maintenance_admin_only=false ci_infra_scoped=false lfc_required=true editor_changed=true ui_changed=true convex_runtime_changed=true convex_path_changed=unknown nysd_migration_required=true python_changed=true ts_changed=true rules_sha256=fail_full copy_only=false copy_only_reason=fail_full >> "$GITHUB_OUTPUT"
          }
          TOOL="/opt/heydonna-ops-tools/sha256/${OPS_SCOPE_SHA256}/ops_change_scope.py"
          if ! echo "${OPS_SCOPE_SHA256}  ${TOOL}" | sha256sum -c --quiet - 2>/dev/null; then
            echo "::warning::paid-scope FAIL_FULL: pinned ops tool ${OPS_SCOPE_SHA256} missing or drifted"
            emit_fail_full
            exit 0
          fi
          # Trusted base authentication (#13870). On pull_request, github.workflow_sha is
          # the merge-ref commit, so the analyzer closure fetched below at WORKFLOW_SHA
          # would be PR-controlled code that this runner then executes. A PR must not
          # choose its own analyzer: authenticate BASE_SHA as an ancestor-or-equal of
          # main through the GitHub API (no PR code runs), then read and execute the
          # analyzer closure at that base. Forged, diverged, malformed or unverifiable
          # bases and analyzer-changing PRs fail full; trusted_sha stays empty only for an
          # unauthenticated base.
          TRUST_SHA="$WORKFLOW_SHA"
          if [ "$EVENT_NAME" = "pull_request" ]; then
            TRUST_SHA=""
            base_info=""
            if [ "${BASE_REF:-}" = "main" ] && [[ "$BASE_SHA" =~ ^[0-9a-f]{40}$ ]]; then
              base_info="$(gh api "repos/${GITHUB_REPOSITORY}/compare/${BASE_SHA}...main?per_page=1" \
                --jq '.status + " " + .merge_base_commit.sha' 2>/dev/null)" || base_info=""
            fi
            if [ "$base_info" = "identical ${BASE_SHA}" ] || [ "$base_info" = "ahead ${BASE_SHA}" ]; then
              TRUST_SHA="$BASE_SHA"
            fi
          fi
          # Single source for what the analyzer closure is: these paths are fetched at
          # TRUST_SHA below, and a PR touching any of them (or the workflow and merge
          # guards that consume the decision) is classified FULL.
          CLOSURE_PATHS=(scripts/ci/change_scope.py scripts/ci/unit_pack.py scripts/ci/change-scope-rules.json scripts/ci/e2e-functional-areas.json)
          ANALYZER_CHANGED=false
          if [ "$EVENT_NAME" = "pull_request" ] && [ -n "$TRUST_SHA" ]; then
            changed="$RUNNER_TEMP/pr-changed-files.txt"
            guarded="$RUNNER_TEMP/analyzer-closure-paths.txt"
            printf '%s\n' "${CLOSURE_PATHS[@]}" .github/workflows/e2e.yml \
              scripts/ci/pre-merge-current-head-ci-guard.sh scripts/ci/promotion-current-head-ci-guard.sh > "$guarded"
            if ! gh api --paginate "repos/${GITHUB_REPOSITORY}/compare/${BASE_SHA}...${HEAD_SHA}?per_page=100" \
                --jq '.files[] | .filename, (.previous_filename // empty)' > "$changed" 2>/dev/null ||
              [ "$(wc -l < "$changed")" -ge 3000 ] ||
              grep -Fxq -f "$guarded" "$changed"; then
              ANALYZER_CHANGED=true
            fi
          fi
          printf 'trusted_sha=%s\n' "$TRUST_SHA" >> "$GITHUB_OUTPUT"
          if [ -z "$TRUST_SHA" ] || [ "$ANALYZER_CHANGED" = "true" ]; then
            echo "::warning::paid-scope FAIL_FULL: base not authenticated as main, or the PR changes the analyzer closure (unverifiable change list included)"
            emit_fail_full
            exit 0
          fi
          MAIN_SCOPE_ARGS=()
          if [ "$EVENT_NAME" = "push" ] && [ "$GITHUB_REF" = "refs/heads/main" ]; then
            MAIN_SCOPE_ARGS+=(--main-push)
          fi
          RULES_PATH="$RUNNER_TEMP/change-scope-rules.json"
          CLASSIFY_ARGS=(--base "$BASE_SHA" --head "$HEAD_SHA")
          if [ "$EVENT_NAME" = "workflow_dispatch" ] || [ "$EVENT_NAME" = "schedule" ]; then
            CLASSIFY_ARGS=(--path app/manual-e2e-dispatch)
          fi
          PREFLIGHT_ARGS=()
          if [ "${EXACT_ACTIVATION:-false}" = "true" ]; then
            AREAS_PATH="$RUNNER_TEMP/e2e-functional-areas.json"
            python3 -I "$TOOL" fetch --repo "$GITHUB_REPOSITORY" --ref "$TRUST_SHA" \
              --path "${CLOSURE_PATHS[3]}" --out "$AREAS_PATH" || AREAS_PATH=/dev/null
            PREFLIGHT_ARGS=(--e2e-preflight-areas "$AREAS_PATH")
          fi
          if ! python3 -I "$TOOL" classify "${MAIN_SCOPE_ARGS[@]}" \
            --repo "$GITHUB_REPOSITORY" --workflow-sha "$TRUST_SHA" \
            "${CLASSIFY_ARGS[@]}" --github-output "$RUNNER_TEMP/scope-output.txt" > "$RUNNER_TEMP/scope.json" ||
            ! python3 -I "$TOOL" fetch --repo "$GITHUB_REPOSITORY" --ref "$TRUST_SHA" \
              --path "${CLOSURE_PATHS[0]}" --out "$RUNNER_TEMP/change_scope.py" ||
            ! python3 -I "$TOOL" fetch --repo "$GITHUB_REPOSITORY" --ref "$TRUST_SHA" \
              --path "${CLOSURE_PATHS[1]}" --out "$RUNNER_TEMP/unit_pack.py" ||
            ! { python3 -I "$TOOL" fetch --repo "$GITHUB_REPOSITORY" --ref "$TRUST_SHA" \
              --path "${CLOSURE_PATHS[2]}" --out "$RULES_PATH" || RULES_PATH=/dev/null; } ||
            ! python3 -I "$RUNNER_TEMP/change_scope.py" --apply-copy-only --ops-tool "$TOOL" \
              --repo "$GITHUB_REPOSITORY" --base "$BASE_SHA" --head "$HEAD_SHA" \
              --rules "$RULES_PATH" --classifier-json "$RUNNER_TEMP/scope.json" \
              --tool-output "$RUNNER_TEMP/scope-output.txt" --github-output "$GITHUB_OUTPUT" "${MAIN_SCOPE_ARGS[@]}" "${PREFLIGHT_ARGS[@]}"; then
              emit_fail_full
"""
CLOSURE_PATHS = ["scripts/ci/change_scope.py", "scripts/ci/unit_pack.py", "scripts/ci/change-scope-rules.json",
                 "scripts/ci/e2e-functional-areas.json"]
E2E_REAL = "on:\n  pull_request:\njobs:\n  paid-scope:\n    runs-on: ubuntu-latest\n    steps:\n" + E2E_CLOSURE_STEP
ARRAY_FILES = {"scripts/ci/a.json": "{}\n", "scripts/ci/b.json": "{}\n", "data/a.json": "{}\n", "data/b.json": "{}\n", **{p: "x = 1\n" for p in CLOSURE_PATHS}}


def ci_with(snippet):
    """CI_YML plus one more step running snippet."""
    return CI_YML + "      - run: |\n" + "".join("          " + line + "\n" for line in snippet.splitlines())


class ArrayReadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Repo(self._tmp.name)

    def run_helper(self, workflow_files, change):
        """(rc, stdout lines, stderr) of the helper after main changes `change`, on a repo whose workflows are workflow_files."""
        base = self.repo.commit({**BASE_FILES, **ARRAY_FILES, **workflow_files}, "base")
        main = self.repo.commit(change, "main move")
        return self.repo.helper(base, main)

    def test_the_real_e2e_closure_step_resolves_all_four_array_reads(self):
        for path in CLOSURE_PATHS:
            with self.subTest(path=path):
                self.setUp()
                rc, out, err = self.run_helper({".github/workflows/e2e.yml": E2E_REAL}, {path: "x = 2\n"})
                self.assertEqual((rc, out), (0, [path]), err)

    def test_the_real_e2e_closure_step_with_unrelated_drift_is_not_unknown(self):
        rc, out, err = self.run_helper({".github/workflows/e2e.yml": E2E_REAL}, {"app/page.tsx": "export default function P() { return 9 }\n"})
        self.assertEqual((rc, out), (0, []), err)

    def test_every_real_array_read_was_unresolved_before_the_fix(self):
        # guard on the fixture itself: it must keep holding the four indexed reads this fix exists for
        for n in range(4):
            self.assertIn('--path "${CLOSURE_PATHS[%d]}"' % n, E2E_CLOSURE_STEP)

    POSITIVE = {
        "an indexed element read as a revision path": ('ARR=(scripts/ci/a.json scripts/ci/b.json)\ngit show "$WORKFLOW_SHA:${ARR[1]}" > out',
                                                        "scripts/ci/b.json"),
        "the first element, as the --path of a --ref statement": (
            'ARR=(scripts/ci/a.json scripts/ci/b.json)\ntool fetch --ref "$WORKFLOW_SHA" --path "${ARR[0]}" --out x', "scripts/ci/a.json"),
        "every element through [@] in a for loop": (
            'FILES=(scripts/ci/a.json scripts/ci/b.json)\nfor f in "${FILES[@]}"; do\n  git show "$WORKFLOW_SHA:$f" > out\ndone', "scripts/ci/b.json"),
        "every element through [*]": ('FILES=(scripts/ci/a.json scripts/ci/b.json)\nfor f in ${FILES[*]}; do\n  git show "$WORKFLOW_SHA:$f" > o\ndone',
                                      "scripts/ci/a.json"),
        "elements built from a literal variable and quotes": (
            'D=scripts/ci\nARR=("$D/a.json" \'scripts/ci/b.json\')\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out', "scripts/ci/a.json"),
        "a list spread over several lines": ('ARR=(\n  scripts/ci/a.json\n  scripts/ci/b.json\n)\ngit show "$WORKFLOW_SHA:${ARR[1]}" > out',
                                             "scripts/ci/b.json"),
    }

    def test_a_literal_array_is_indexed_to_the_file_it_names(self):
        for why, (snippet, target) in self.POSITIVE.items():
            with self.subTest(why):
                self.setUp()
                rc, out, err = self.run_helper({".github/workflows/ci.yml": ci_with(snippet)}, {target: "{\"v\": 2}\n"})
                self.assertEqual((rc, out), (0, [target]), err)

    def test_the_element_not_read_is_not_an_input(self):
        # negative fixture: only the indexed element is read, so a change to the other element is not an input change (data/ holds no
        # executed script, so the same-directory rule does not pull data/b.json in)
        snippet = 'ARR=(data/a.json data/b.json)\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out'
        rc, out, err = self.run_helper({".github/workflows/ci.yml": ci_with(snippet)}, {"data/b.json": "{\"v\": 2}\n"})
        self.assertEqual((rc, out), (0, []), err)
        rc, out, err = self.run_helper({".github/workflows/ci.yml": ci_with(snippet)}, {"data/a.json": "{\"v\": 3}\n"})
        self.assertEqual((rc, out), (0, ["data/a.json"]), err)

    UNRESOLVED = {  # each reads ${ARR[n]} but ARR is not a literal list the helper can index: UNKNOWN, never a guess
        "a list built from a command substitution": 'ARR=($(ls scripts/ci))\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "an element from a command substitution": 'ARR=(scripts/ci/a.json "$(pick)")\ngit show "$WORKFLOW_SHA:${ARR[1]}" > out',
        "an element from a backtick": 'ARR=(scripts/ci/a.json `pick`)\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "an element from an unquoted variable": 'ARR=(scripts/ci/a.json $EXTRA)\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "an element that is a glob": 'ARR=(scripts/ci/*.json)\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "an element with brace expansion": 'ARR=(scripts/ci/{a,b}.json)\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "a list with an [i]=word entry": 'ARR=([1]=scripts/ci/a.json)\ngit show "$WORKFLOW_SHA:${ARR[1]}" > out',
        "a list extended with +=": 'ARR=(scripts/ci/a.json)\nARR+=("$(pick)")\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "an element assigned afterwards": 'ARR=(scripts/ci/a.json)\nARR[0]="$(pick)"\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "a list refilled by mapfile": 'ARR=(scripts/ci/a.json)\nmapfile -t ARR < list.txt\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "a list refilled by read -a": 'ARR=(scripts/ci/a.json)\nread -ra ARR < list.txt\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "a list overwritten by a scalar": 'ARR=(scripts/ci/a.json)\nARR="$(pick)"\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "a list unset afterwards": 'ARR=(scripts/ci/a.json)\nunset ARR\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "an index past the end": 'ARR=(scripts/ci/a.json)\ngit show "$WORKFLOW_SHA:${ARR[3]}" > out',
        "an empty list": 'ARR=()\ngit show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "a list never set in this step": 'git show "$WORKFLOW_SHA:${ARR[0]}" > out',
        "a computed index": 'ARR=(scripts/ci/a.json)\ngit show "$WORKFLOW_SHA:${ARR[$i]}" > out',
        "the whole list read as a bare scalar": 'ARR=(scripts/ci/a.json)\ngit show "$WORKFLOW_SHA:$ARR" > out',
    }

    def test_an_array_that_is_not_a_literal_list_still_fails_closed(self):
        for why, snippet in self.UNRESOLVED.items():
            with self.subTest(why):
                self.setUp()
                rc, out, err = self.run_helper({".github/workflows/ci.yml": ci_with(snippet)}, {"app/page.tsx": "export default function P() { return 4 }\n"})
                self.assertEqual((rc, out), (1, []), err)
                self.assertIn("unresolved trusted read", err)

    def test_a_list_set_in_an_earlier_step_is_not_resolved_in_a_later_one(self):
        wf = ci_with("ARR=(scripts/ci/a.json)\necho ok") + '      - run: |\n          git show "$WORKFLOW_SHA:${ARR[0]}" > out\n'
        rc, out, err = self.run_helper({".github/workflows/ci.yml": wf}, {"app/page.tsx": "export default function P() { return 5 }\n"})
        self.assertEqual((rc, out), (1, []), err)


if __name__ == "__main__":
    unittest.main(verbosity=1)

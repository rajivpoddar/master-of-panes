"""Exercise the PM admission CLI and the CTO main-integration helper against a local Git remote, with no GitHub writes.

CI/E2E admission is PM-owned (Rajiv ts 1795848120.047269): admit.py must refuse to dispatch and only integrates main."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ASSETS = Path(__file__).resolve().parents[1] / "shared-assets"
PM = ASSETS / "claude/scripts/ci/pm-admit-ci.sh"
CTO = ASSETS / "codex/skills/heydonna-cto-label-gated-ci/scripts/admit.py"
PR = "11173"
PR_REF = f"refs/pull/{PR}/head"
REPO = "Scribie/heydonna-app"


def git(*args):
    return subprocess.check_output([os.environ["REAL_GIT"], *args], text=True).strip()


def record(*args):
    with open(os.environ["WRITES"], "a") as log:
        log.write(json.dumps(args) + "\n")


def stub_git(args):
    if args[:2] == ["-C", "/Users/rajiv/Downloads/projects/heydonna-app"]:
        args[1] = os.environ["FIXTURE_CLONE"]
    if args[:3] == ["remote", "add", "origin"]:
        args[3] = os.environ["FIXTURE_ORIGIN"]
    if "merge-tree" in args and os.environ["SCENARIO"] == "probe_error":
        sys.exit(128)
    if args[:1] == ["push"]:
        record("integration", git("rev-parse", "HEAD"))
    real = os.environ["REAL_GIT"]
    os.execv(real, [real, *args])


def stub_gh(args):
    origin, scenario = os.environ["FIXTURE_ORIGIN"], os.environ["SCENARIO"]
    head = git("-C", origin, "rev-parse", PR_REF if os.environ["LANE"] == "pm" else "topic")
    main = git("-C", origin, "rev-parse", "main")
    reported_conflict = scenario == "reported_conflict"
    if args[:2] == ["pr", "view"]:
        field = args[args.index("--json") + 1]
        values = {
            "state": "OPEN", "headRefOid": head, "baseRefName": "main",
            "headRefOid,mergeable": f"{head} {'CONFLICTING' if reported_conflict else 'MERGEABLE'}",
            "closingIssuesReferences": "1",
            # Malformed label is deliberate: on refusal even cleanup must not write.
            "labels": '{"labels":[{"name":"ci-head:"}]}',
            "labels,closingIssuesReferences": '{"labels":[{"name":"P2"}],"closingIssuesReferences":[]}',
        }
        print(values[field])
    elif args[:3] == ["api", "-X", "PUT"]:
        record("update-branch", args[-1])
        if scenario == "conflict" or reported_conflict or args[-1] != f"expected_head_sha={head}":
            sys.exit(1)
        if scenario != "unconfirmed":
            git("-C", origin, "switch", "--quiet", "topic")
            git("-C", origin, "merge", "--quiet", "--no-edit", main)
            new_head = git("-C", origin, "rev-parse", "HEAD")
            git("-C", origin, "update-ref", PR_REF, new_head, head)
            record("integration", new_head)
    elif args[:2] in (["pr", "edit"], ["label", "create"]):
        audit = Path.home() / ".codex" / "admission-cap-overrides.jsonl"
        if args[:2] == ["label", "create"] and audit.is_file():
            record("audit-before-label", json.loads(audit.read_text()))
        record(*args)
    elif args[0] == "api":
        path = next(arg for arg in args if arg.startswith("repos/"))
        if path.endswith(f"/pulls/{PR}"):
            print(json.dumps({"number": int(PR), "state": "open", "draft": False,
                              "mergeable": not reported_conflict, "base": {"ref": "main"},
                              "head": {"sha": head, "ref": "topic", "repo": {"full_name": REPO}},
                              "labels": []}))
        elif path.endswith("/git/ref/heads/main"):
            print(json.dumps({"object": {"sha": main}}))
        elif "/compare/" in path:
            base = git("-C", origin, "merge-base", main, head)
            print(json.dumps({"merge_base_commit": {"sha": base}}))
        elif "/actions/workflows/" in path or "/actions/runs?" in path:
            print('[{"workflow_runs":[]}]')
        elif path.endswith(f"/issues/{PR}/events?per_page=100"):
            rounds = int(os.environ["ADMISSION_ROUNDS"])
            if rounds < 0:
                sys.exit(1)
            label = {"name": f"ci-head:{head}"}
            print(json.dumps([[
                {"id": index * 2 + i + 1, "event": event, "label": label}
                for index in range(rounds) for i, event in enumerate(("labeled", "unlabeled"))
            ]]))
        elif path.endswith(f"/issues/{PR}/labels"):
            labels = json.load(sys.stdin)["labels"]
            record("add-ci-label", *labels)
            print(json.dumps([{"name": label} for label in labels]))
        else:
            sys.exit(1)
    else:
        sys.exit(1)


class AdmissionMainIntegrationTests(unittest.TestCase):
    def run_cli(self, lane, scenario, no_update, *, rounds=0, override=None, wrong_head=False,
                audit_available=True, apply=True, integrate_only=False, merge_only_dry=False):
        with tempfile.TemporaryDirectory(prefix="mop-admission-fixture-") as directory:
            root = Path(directory)
            origin, checkout, bin_dir = (root / name for name in ("origin", "checkout", "bin"))
            bin_dir.mkdir()
            (root / ".claude/logs").mkdir(parents=True)
            if audit_available:
                (root / ".codex").mkdir()
            writes = root / "writes"
            writes.touch()
            env = dict(os.environ, HOME=directory, TMPDIR=directory,
                       REAL_GIT=shutil.which("git"), FIXTURE_ORIGIN=str(origin),
                       FIXTURE_CLONE=str(checkout), WRITES=str(writes), SCENARIO=scenario,
                       LANE=lane, GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_NAME="Fixture",
                       GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_NAME="Fixture",
                       GIT_COMMITTER_EMAIL="fixture@example.invalid", PM_ADMIT_RETRY_SLEEP="0",
                       ADMISSION_ROUNDS=str(rounds))

            def local_git(*args):
                return subprocess.check_output([env["REAL_GIT"], *args], env=env, text=True).strip()

            local_git("init", "--quiet", "-b", "main", str(origin))
            shared = origin / "shared.txt"
            middle = "\n".join(f"unchanged {n}" for n in range(12)) + "\n"
            shared.write_text("first\n" + middle + "last\n")
            editor = origin / "editor.ts"
            source = ['export function editorConfig() {', '  const version = 1;', '  const help = `'] + [
                f'Line of help copy {i}' for i in range(1, 40)
            ] + ['`;', '  // Display copy to the editor.', '  return { version, help };', '}',
                 'export const other = 1;']

            if scenario == "unknown_ownership":
                source = ['import { x } from "./x";'] + [f'// filler {i}' for i in range(47)] + ['export const other = 1;']

            def write_editor(line=None, replacement=None):
                lines = list(source)
                if line is not None:
                    lines[line - 1] = replacement
                editor.write_text('\n'.join(lines) + '\n')

            write_editor()
            local_git("-C", str(origin), "add", ".")
            local_git("-C", str(origin), "commit", "-qm", "base")
            local_git("-C", str(origin), "switch", "-qc", "topic")
            if scenario in ("overlap", "unconfirmed"):
                shared.write_text("first\n" + middle + "topic last\n")
            elif scenario == "conflict":
                shared.write_text("topic first\n" + middle + "last\n")
            elif scenario in ("template", "far"):
                write_editor(2, '  const version = 2;')
            elif scenario == "unknown_ownership":
                write_editor(1, 'import { x } from "./y";')
            else:
                (origin / "topic.txt").write_text("disjoint\n")
            local_git("-C", str(origin), "add", ".")
            local_git("-C", str(origin), "commit", "-qm", "topic")
            old = local_git("-C", str(origin), "rev-parse", "HEAD")
            local_git("-C", str(origin), "update-ref", PR_REF, old)
            local_git("-C", str(origin), "switch", "-q", "main")
            if scenario == "template":
                write_editor(45, '  return { help, version };')
            elif scenario == "far":
                write_editor(47, 'export const other = 2;')
            elif scenario == "unknown_ownership":
                write_editor(49, 'export const other = 2;')
            else:
                shared.write_text("main first\n" + middle + "last\n")
            local_git("-C", str(origin), "commit", "-qam", "main moved")
            main = local_git("-C", str(origin), "rev-parse", "HEAD")
            local_git("clone", "-q", str(origin), str(checkout))
            for name in ("git", "gh", "sleep"):
                shim = bin_dir / name
                target = (f'exec {shlex.quote(sys.executable)} -I {shlex.quote(__file__)} {name} "$@"'
                          if name != "sleep" else "exit 0")
                shim.write_text(f"#!/bin/sh\n{target}\n")
                shim.chmod(0o700)
            env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
            if lane == "pm" and merge_only_dry:
                # This is also the exact production command used by the final-merge skill.
                cmd = ["bash", str(PM), "--merge-only", PR, "--dry-run"]
            elif lane == "pm":
                # Stub only the independent 12b check; execute the unmodified admission CLI bytes.
                shutil.copyfile(PM, root / PM.name)
                for helper in ("pm-admit-cap.py", "pm-admit-paid-round.py", "pm-admit-verdict.py"):
                    shutil.copyfile(PM.with_name(helper), root / helper)
                (root / "pm-admit-12b.py").write_text("print('12B_GATE: PASS fixture')\n")
                cmd = ["bash", str(root / PM.name), PR]
            else:
                cmd = [sys.executable, "-I", str(CTO), "--pr", PR, "--head", old]
                if integrate_only:
                    cmd += ["--integrate-only"]
                if apply:
                    cmd += ["--apply"]
                if override is not None:
                    cmd += ["--cap-override", override, "--cap-override-head", main if wrong_head else old]
            if no_update:
                cmd += ["--no-update"]
            result = subprocess.run(cmd, env=env, cwd=root, text=True, capture_output=True, timeout=30)
            final = local_git("-C", str(origin), "rev-parse", PR_REF if lane == "pm" else "topic")
            effects = [json.loads(line) for line in writes.read_text().splitlines()]
            if final != old:
                local_git("-C", str(origin), "merge-base", "--is-ancestor", old, final)
                local_git("-C", str(origin), "merge-base", "--is-ancestor", main, final)
            return result, old, final, effects

    def test_cto_helper_refuses_to_dispatch_ci(self):
        """admit.py never labels or caps: every non-integrate-only invocation is refused before any read or write."""
        approval = "cto:1700000000.000001"
        cases = [
            ("disjoint", {}),
            ("overlap", {}),
            ("disjoint", {"apply": False}),
            ("overlap", {"apply": False}),
            ("disjoint", {"rounds": 2}),
            ("disjoint", {"override": approval}),
            ("disjoint", {"override": approval, "wrong_head": True}),
            ("disjoint", {"rounds": -1}),
        ]
        for scenario, kwargs in cases:
            for no_update in (False, True):
                with self.subTest(scenario=scenario, options=kwargs, no_update=no_update):
                    result, old, final, effects = self.run_cli("cto", scenario, no_update, **kwargs)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    receipt = json.loads(result.stdout)
                    self.assertEqual(receipt["status"], "REFUSED")
                    self.assertIn("CI_ADMISSION_OWNED_BY_PM", receipt["reason"])
                    self.assertIn("pm-admit-ci.sh", receipt["reason"])
                    self.assertEqual(final, old)
                    self.assertEqual(effects, [])

    def test_cto_integrate_only_never_writes_a_label(self):
        """Merge-only functions stay intact: integrate-only integrates an overlapping head and labels nothing."""
        result, old, final, effects = self.run_cli("cto", "overlap", False, integrate_only=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "MAIN_INTEGRATED")
        self.assertNotEqual(final, old)
        self.assertEqual(effects, [["integration", final]])
        result, old, final, effects = self.run_cli("cto", "disjoint", False, integrate_only=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "MAIN_INTEGRATION_NOT_REQUIRED")
        self.assertEqual(final, old)
        self.assertEqual(effects, [])
        result, old, final, effects = self.run_cli("cto", "disjoint", False, integrate_only=True, apply=False)
        self.assertEqual(json.loads(result.stdout)["status"], "READY_TO_ADMIT")
        self.assertEqual(effects, [])

    def test_rule62_integration_and_final_merge_agree(self):
        for scenario, decision, reason in (("template", "merge", "symbol"), ("far", "skip", "none"),
                                            ("conflict", "merge", "conflict"),
                                            ("reported_conflict", "merge", "conflict")):
            with self.subTest(scenario=scenario):
                pm, old, final, effects = self.run_cli("pm", scenario, False, merge_only_dry=True)
                self.assertEqual(pm.returncode, 0, pm.stdout + pm.stderr)
                self.assertIn(f"MAIN_MERGE_REASON: decision={decision} reason={reason} rule=62 head={old}", pm.stdout)
                self.assertEqual((final, effects), (old, []))

                cto, old, final, effects = self.run_cli("cto", scenario, False, integrate_only=True)
                receipt = json.loads(cto.stdout)
                if scenario == "template":
                    self.assertEqual(cto.returncode, 0, cto.stderr)
                    self.assertEqual(receipt["status"], "MAIN_INTEGRATED")
                    self.assertNotEqual(final, old)
                    self.assertEqual(effects, [["integration", final]])
                elif scenario == "far":
                    self.assertEqual(cto.returncode, 0, cto.stderr)
                    self.assertEqual(receipt["status"], "MAIN_INTEGRATION_NOT_REQUIRED")
                    self.assertEqual((receipt["head"], final, effects), (old, old, []))
                else:
                    self.assertEqual(cto.returncode, 2, cto.stderr)
                    self.assertIn("CONFLICT_WITH_MAIN", receipt["reason"])
                    self.assertEqual((final, effects), (old, []))

    def test_cto_apply_refuses_unknown_ownership_before_push(self):
        result, old, final, effects = self.run_cli("cto", "unknown_ownership", False, integrate_only=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "REFUSED")
        self.assertIn("RULE62_OWNERSHIP_UNKNOWN: unknown 0 ownership editor.ts:48", receipt["reason"])
        self.assertEqual((final, effects), (old, []))

    def test_pm_admission_only_labels_a_head_with_a_clean_or_confirmed_plan(self):
        for scenario in ("disjoint", "overlap", "conflict", "reported_conflict", "probe_error", "unconfirmed"):
            for no_update in (False, True):
                with self.subTest(scenario=scenario, no_update=no_update):
                    result, old, final, effects = self.run_cli("pm", scenario, no_update)
                    output = result.stdout + result.stderr
                    labels = [e for e in effects if e[:2] in (["label", "create"], ["pr", "edit"])
                              or e[0] == "add-ci-label"]
                    if scenario == "disjoint" or (scenario == "overlap" and not no_update):
                        self.assertEqual(result.returncode, 0, output)
                        added = [e[-1] if e[0] == "add-ci-label" else e[e.index("--add-label") + 1]
                                 for e in labels if e[0] == "add-ci-label" or "--add-label" in e]
                        self.assertEqual(added, [f"ci-head:{final}"], effects)
                        if scenario == "disjoint":
                            self.assertEqual(final, old, effects)
                            self.assertEqual(effects, labels)  # No integration attempt.
                        else:
                            self.assertNotEqual(final, old, effects)
                            self.assertIn(["integration", final], effects)
                            self.assertLess(effects.index(["integration", final]), effects.index(labels[0]))
                    else:
                        self.assertEqual(result.returncode, 2, output)
                        self.assertRegex(output, {
                            "overlap": "--no-update",
                            "conflict": "conflict|CONFLICT",
                            "reported_conflict": "conflict|CONFLICT",
                            "probe_error": "probe failed|MAIN_MERGE_PROBE_FAILED",
                            "unconfirmed": "merge not confirmed|--no-update",
                        }[scenario])
                        self.assertEqual(final, old, effects)
                        self.assertEqual(labels, [], effects)
                        if no_update:
                            self.assertEqual(effects, [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["git"]:
        stub_git(sys.argv[2:])
    elif sys.argv[1:2] == ["gh"]:
        stub_gh(sys.argv[2:])
    else:
        unittest.main()

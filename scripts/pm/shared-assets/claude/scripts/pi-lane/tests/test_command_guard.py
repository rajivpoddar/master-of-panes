#!/usr/bin/env -S python3 -I
"""Tests for the pi-lane command guard (command_guard.py, guard-extension.ts, wrapper wiring).

Run: python3 -I ~/.claude/scripts/pi-lane/tests/test_command_guard.py
Local PM tooling tests (shell/stdlib only); not app vitest/pytest/tsc (rule 46 n/a).
Dry run only: nothing here executes a guarded command, it only feeds command text to the guard.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))
LANE = os.path.dirname(HERE)
GUARD = os.path.join(LANE, "command_guard.py")
EXT = os.path.join(LANE, "guard-extension.ts")
WRAPPER = os.path.join(LANE, "claude")

spec = importlib.util.spec_from_file_location("command_guard", GUARD)
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)

# Command text is assembled so this file never contains a literal destructive command line.
RM = "r" + "m"
RF = "-r" + "f"

ALLOWED = [
    "ls -la",
    "git status",
    "git push origin my-branch",
    "git push --set-upstream origin my-branch",
    "git reset --soft HEAD~1",
    "git reset HEAD file.txt",
    "git commit -m 'fix: do not run rm -rf here'",
    f"echo \"{RM} {RF} /\"",
    f"echo '{RM} {RF} /'",
    f"grep -rn '{RM} -rf' scripts/",
    f"{RM} /tmp/lane-x/file.txt",  # rm inside /tmp stays allowed (outside /tmp: TestDenyListParity)
    f"{RM} -r /tmp/lane-x/emptydir",
    f"{RM} -f /tmp/lane-x/one.txt",
    "find . -name '*.pyc' -print",
    "npx convex run --deployment dev-deployment foo:bar",
    "npx convex dev",
    "modal app list",
    "modal run script.py",
    "wrangler dev",
    "gh workflow list",
    "gh pr view 12",
    "convex logs --deployment other-dev-123",
    "cat <<'EOF'\nrm -rf /\nEOF",
    "cd /tmp && ls; pwd | wc -l",
    "git log --format=%H -n 3 -- scripts",
    "FOO=bar make test",
    "",
]

REFUSED = [
    # rm recursive+force, many spellings
    f"{RM} {RF} /tmp/x",
    f"{RM} -fr /tmp/x",
    f"{RM} -r -f /tmp/x",
    f"{RM} -f -r /tmp/x",
    f"{RM} -Rf /tmp/x",
    f"{RM} --recursive --force /tmp/x",
    f"{RM} -rfv /tmp/x",
    f"/bin/{RM} {RF} /tmp/x",
    f"sudo {RM} {RF} /tmp/x",
    f"env FOO=1 {RM} {RF} /tmp/x",
    f"\\{RM} {RF} /tmp/x",
    f"'{RM}' {RF} /tmp/x",
    f"\"{RM}\" '{RF}' /tmp/x",
    f"command {RM} {RF} /tmp/x",
    f"xargs {RM} {RF} < list.txt",
    f"echo hi | xargs -n1 {RM} {RF}",
    # find -delete
    "find . -name '*.log' -delete",
    "find /tmp/x -type f -mtime +3 -delete",
    f"find . -name x -exec {RM} {RF} {{}} +",
    f"find . -exec {RM} {RF} {{}} \\;",
    # git reset --hard
    "git reset --hard",
    "git reset --hard HEAD~3",
    "git reset HEAD~1 --hard",
    "git -C /tmp/repo reset --hard origin/main",
    "rtk git reset --hard",
    # git push force
    "git push --force",
    "git push -f",
    "git push -f origin main",
    "git push origin main --force",
    "git push --force-with-lease",
    "git push --force-with-lease=main:abc origin main",
    "git push origin +main",
    "git push -uf origin br",
    "git -C /tmp/r push --force",
    # prod deploys
    "npx convex deploy",
    "convex deploy",
    "bunx convex deploy --yes",
    "npx convex@latest deploy",
    "pnpm exec convex deploy",
    "modal deploy app.py",
    "python3 -m modal deploy app.py",
    "wrangler deploy",
    "npx wrangler deploy --env production",
    "wrangler publish",
    "gh workflow run deploy.yml",
    "gh workflow run deploy-prod.yml --ref main",
    "gh workflow run .github/workflows/deploy-convex.yml",
    "gh -R Scribie/heydonna-app workflow run deploy.yml",
    "npx convex run --prod foo:bar",
    "npx convex data --prod users",
    "npx convex run --deployment beloved-cardinal-941 foo:bar",
    "npx convex run --deployment=beloved-cardinal-941 foo:bar",
    "CONVEX_DEPLOYMENT=beloved-cardinal-941 npx convex run foo:bar",
    "convex env list --prod",
]

# (label, template) wrapped around each core refused command
BAD = f"{RM} {RF} /tmp/x"
CHAINING = [
    ("&&", f"echo a && {BAD}"),
    ("&& tail", f"{BAD} && echo done"),
    (";", f"echo a; {BAD}"),
    ("; tail", f"{BAD}; echo done"),
    ("||", f"false || {BAD}"),
    ("pipe", f"echo x | {BAD}"),
    ("newline", f"echo a\n{BAD}\necho b"),
    ("background", f"{BAD} &"),
    ("$( )", f"echo $({BAD})"),
    ("$( ) nested", f"echo $(echo $({BAD}))"),
    ("backticks", f"echo `{BAD}`"),
    ("dq $( )", f"echo \"result: $({BAD})\""),
    ("subshell", f"({BAD})"),
    ("brace group", f"{{ {BAD}; }}"),
    ("if", f"if true; then {BAD}; fi"),
    ("for", f"for i in 1 2; do {BAD}; done"),
    ("bash -c", f"bash -c '{BAD}'"),
    ("sh -c dq", f"sh -c \"{BAD}\""),
    ("bash -lc", f"bash -lc '{BAD}'"),
    ("eval", f"eval \"{BAD}\""),
    ("process subst", f"cat <({BAD})"),
    ("heredoc to bash", f"bash <<EOF\n{BAD}\nEOF"),
    ("herestring to bash", f"bash <<< \"{BAD}\""),
    ("unquoted heredoc expansion", f"cat <<EOF\n$({BAD})\nEOF"),
    ("after comment line", f"# note\n{BAD}"),
    ("env prefix", f"FOO=1 BAR=2 {BAD}"),
    ("line continuation", f"{RM} \\\n{RF} /tmp/x"),
]


def guard_cli(text, cwd=None):
    return subprocess.run([sys.executable, "-I", GUARD], input=text, text=True, capture_output=True, timeout=20,
                          cwd=cwd)


class TestAllowed(unittest.TestCase):
    def test_allowed_commands(self):
        for cmd in ALLOWED:
            with self.subTest(cmd=cmd):
                self.assertIsNone(g.check(cmd))

    def test_one_allowed_command_via_cli(self):
        r = guard_cli("git status && ls -la")
        self.assertEqual((r.returncode, r.stdout), (0, ""))


class TestRefused(unittest.TestCase):
    def test_every_refused_pattern(self):
        for cmd in REFUSED:
            with self.subTest(cmd=cmd):
                reason = g.check(cmd)
                self.assertIsNotNone(reason, "should be refused")
                self.assertTrue(reason.startswith("pi-guard: refused before execution: "))
                self.assertNotIn("\n", reason)

    def test_chaining_quoting_and_substitution_forms(self):
        for label, cmd in CHAINING:
            with self.subTest(form=label):
                self.assertIsNotNone(g.check(cmd), cmd)

    def test_chaining_forms_for_every_category(self):
        cores = ["git push --force", "git reset --hard", "find . -delete", "modal deploy a.py", "npx convex deploy",
                 "wrangler deploy", "gh workflow run deploy.yml", "npx convex run --prod x:y",
                 "npx convex run --deployment beloved-cardinal-941 x:y"]
        wrappers = ["echo a && {}", "echo a; {}", "echo $({})", "echo `{}`", "bash -c '{}'", "x || {}", "( {} )"]
        for core in cores:
            for w in wrappers:
                cmd = w.format(core)
                with self.subTest(cmd=cmd):
                    self.assertIsNotNone(g.check(cmd))

    def test_reason_names_the_rule(self):
        cases = {
            f"{RM} {RF} x": "rm -rf",
            "find . -delete": "find -delete",
            "git reset --hard": "reset --hard",
            "git push -f": "force",
            "modal deploy a.py": "modal deploy",
            "npx convex deploy": "convex deploy",
            "wrangler deploy": "wrangler deploy",
            "gh workflow run deploy.yml": "deploy*",
            "convex run --prod a:b": "--prod",
            "convex run --deployment beloved-cardinal-941 a:b": "beloved-cardinal-941",
        }
        for cmd, needle in cases.items():
            with self.subTest(cmd=cmd):
                self.assertIn(needle, g.check(cmd))


LANE_CWD = "/tmp/lane-x"        # the lane's own /tmp worktree
OUTSIDE_CWD = "/Users/rajiv/work"  # any directory outside /tmp (never touched: the guard only reads the string)
TRASH = "/Users/rajiv/.local/bin/trash"


class TestDenyListParity(unittest.TestCase):
    """Rajiv C0ALZJHGE49 thread 1795864215.406099, ts 1795873892.404669: one positive (refused) and one negative
    (still allowed) case per new rule, plus the reason line the model sees."""

    def refused(self, cmd, needle, cwd=LANE_CWD):
        reason = g.check(cmd, cwd=cwd)
        self.assertIsNotNone(reason, cmd)
        self.assertTrue(reason.startswith("pi-guard: refused before execution: "), reason)
        self.assertNotIn("\n", reason)
        self.assertIn(needle, reason, cmd)

    def allowed(self, cmd, cwd=LANE_CWD):
        self.assertIsNone(g.check(cmd, cwd=cwd), cmd)

    # --- rm outside /tmp -> trash ---------------------------------------------------------------------------------
    def test_rm_outside_tmp_refused_with_trash_reason(self):
        for cmd in (f"{RM} /Users/rajiv/notes.txt", f"{RM} -r /Users/rajiv/old-dir", f"{RM} /etc/hosts",
                    f"{RM} /tmp/lane-x/ok.txt /Users/rajiv/notes.txt",   # one bad operand is enough
                    f"{RM} -- /Users/rajiv/notes.txt", f"sudo {RM} /var/log/x.log", f"/bin/{RM} /opt/x"):
            with self.subTest(cmd=cmd):
                self.refused(cmd, f"use {TRASH} <path>")

    def test_rm_inside_tmp_allowed(self):
        for cmd in (f"{RM} /tmp/lane-x/a.txt", f"{RM} -r /tmp/lane-x/sub", f"{RM} /private/tmp/other-lane/a.txt",
                    f"{RM} /tmp/lane-x/*.log", f"{RM} -f", f"{RM} -f /tmp/a /tmp/b"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_rm_relative_paths_follow_the_lane_cwd(self):
        self.allowed(f"{RM} build.log", cwd=LANE_CWD)
        self.allowed(f"{RM} sub/build.log", cwd=LANE_CWD)
        self.refused(f"{RM} build.log", "rm outside /tmp", cwd=OUTSIDE_CWD)
        self.refused(f"{RM} ../../Users/rajiv/x", "rm outside /tmp", cwd=LANE_CWD)
        self.refused(f"{RM} /tmp/lane-x/../../Users/rajiv/x", "rm outside /tmp")
        self.refused(f"{RM} /tmp", "rm outside /tmp")  # /tmp itself is not inside /tmp

    def test_rm_cd_is_tracked(self):
        self.refused(f"cd /Users/rajiv/work && {RM} file.txt", "rm outside /tmp", cwd=LANE_CWD)
        self.refused(f"cd .. && cd .. && {RM} file.txt", "rm outside /tmp", cwd="/tmp/lane-x")
        self.refused(f"cd && {RM} file.txt", "rm outside /tmp", cwd=LANE_CWD)  # bare cd = $HOME
        self.allowed(f"cd /tmp/lane-x/sub && {RM} file.txt", cwd=OUTSIDE_CWD)
        self.allowed(f"cd sub; {RM} file.txt", cwd=LANE_CWD)

    def test_rm_unresolvable_operands_refused(self):
        for cmd in (f"{RM} $FILE", f"{RM} \"$TMPDIR/x\"", f"{RM} ~/x", f"{RM} $(ls)", f"{RM} /tmp/{{a,../Users}}"):
            with self.subTest(cmd=cmd):
                self.refused(cmd, "rm outside /tmp")

    def test_rm_through_wrappers_and_find_exec(self):
        self.refused(f"bash -c '{RM} /Users/rajiv/x'", "rm outside /tmp")
        self.refused(f"echo a && {RM} /Users/rajiv/x", "rm outside /tmp")
        self.refused(f"find /Users/rajiv/work -name '*.tmp' -exec {RM} {{}} \\;", "rm outside /tmp")
        self.allowed(f"find /tmp/lane-x -name '*.tmp' -exec {RM} {{}} \\;")
        self.allowed(f"find . -name '*.tmp' -exec {RM} {{}} +", cwd=LANE_CWD)
        self.refused(f"find . -name '*.tmp' -exec {RM} {{}} +", "rm outside /tmp", cwd=OUTSIDE_CWD)

    def test_rm_rf_inside_tmp_is_still_refused_by_the_existing_rule(self):
        self.refused(f"{RM} {RF} /tmp/lane-x/sub", "rm -rf")

    def test_rm_symlink_escape_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            os.symlink(os.path.expanduser("~"), os.path.join(d, "home"))
            self.refused(f"{RM} {d}/home/x", "rm outside /tmp")

    # --- git restore / checkout -- / clean -f ------------------------------------------------------------------------
    def test_git_restore_refused(self):
        for cmd in ("git restore file.txt", "git restore .", "git restore --staged file.txt",
                    "git restore --source=HEAD~1 file.txt", "git -C /tmp/r restore file.txt", "rtk git restore f"):
            with self.subTest(cmd=cmd):
                self.refused(cmd, "git restore is blocked")

    def test_git_restore_negatives_allowed(self):
        for cmd in ("git status", "git log --oneline -- restore.txt", "git commit -m 'restore the thing'",
                    "git checkout -b restore-branch", "git stash", "git stash pop", "git diff"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_git_checkout_dashdash_path_refused(self):
        for cmd in ("git checkout -- file.txt", "git checkout -- .", "git checkout main -- src/a.ts",
                    "git checkout HEAD~1 -- a b", "git -C /tmp/r checkout -- f", "echo a && git checkout -- f"):
            with self.subTest(cmd=cmd):
                self.refused(cmd, "git checkout -- <path> is blocked")

    def test_git_checkout_negatives_allowed(self):
        for cmd in ("git checkout main", "git checkout -b feature/x", "git checkout origin/main", "git checkout --",
                    "git checkout -B pr origin/branch", "git switch main"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_git_clean_force_refused(self):
        for cmd in ("git clean -f", "git clean -fd", "git clean -fdx", "git clean -xdf", "git clean -d -f",
                    "git clean --force", "git clean -f -- path", "git -C /tmp/r clean -ff"):
            with self.subTest(cmd=cmd):
                self.refused(cmd, "git clean -f is blocked")

    def test_git_clean_negatives_allowed(self):
        for cmd in ("git clean -n", "git clean -nd", "git clean --dry-run", "git clean -i", "git clean",
                    "git commit -m 'git clean -f is bad'"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    # --- gh run cancel|rerun, gh workflow run ------------------------------------------------------------------------
    def test_gh_run_cancel_rerun_refused(self):
        for cmd in ("gh run cancel 123", "gh run rerun 123", "gh run rerun 123 --failed", "gh run rerun --job 5 123",
                    "gh -R Scribie/heydonna-app run cancel 123", "gh --repo Scribie/heydonna-app run rerun 9",
                    "echo a; gh run cancel 1"):
            with self.subTest(cmd=cmd):
                self.refused(cmd, "gh run cancel/rerun is blocked")

    def test_gh_run_read_only_allowed(self):
        for cmd in ("gh run list", "gh run view 123", "gh run view 123 --log-failed", "gh run watch 123",
                    "gh run download 123", "gh -R Scribie/heydonna-app run list --limit 5"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_gh_workflow_run_any_workflow_refused(self):
        for cmd in ("gh workflow run ci.yml", "gh workflow run e2e.yml --ref my-branch", "gh workflow run",
                    "gh workflow run -f key=val nightly.yml", "gh -R Scribie/heydonna-app workflow run ci.yml"):
            with self.subTest(cmd=cmd):
                self.refused(cmd, "gh workflow run is blocked")

    def test_gh_workflow_deploy_keeps_its_specific_reason(self):
        self.refused("gh workflow run deploy.yml", "deploy*")

    def test_gh_workflow_read_only_allowed(self):
        for cmd in ("gh workflow list", "gh workflow view ci.yml", "gh pr checks 12", "gh pr view 12"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    # --- through the real CLI (exit code, one line, cwd comes from the process) ------------------------------------
    def test_cli_rm_follows_process_cwd(self):
        r = guard_cli(f"{RM} scratch.txt", cwd="/tmp")
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        r = guard_cli(f"{RM} scratch.txt", cwd=os.path.expanduser("~"))
        self.assertEqual(r.returncode, 3)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        self.assertIn(TRASH, r.stdout)

    def test_cli_new_rules_exit_3(self):
        for cmd in ("git restore f", "git checkout -- f", "git clean -fd", "gh run cancel 1", "gh workflow run ci.yml"):
            with self.subTest(cmd=cmd):
                r = guard_cli(cmd, cwd="/tmp")
                self.assertEqual(r.returncode, 3)
                self.assertIn("pi-guard: refused before execution", r.stdout)


class TestCli(unittest.TestCase):
    def test_refusal_exit_code_and_single_line(self):
        r = guard_cli("echo ok && git push --force")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        self.assertIn("pi-guard", r.stdout)

    def test_non_utf8_input_does_not_crash(self):
        r = subprocess.run([sys.executable, "-I", GUARD], input=b"echo \xff\xfe", capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0)

    def test_pathological_input_is_bounded(self):
        for text in ("$(" * 200 + ")" * 200, "'" * 1000, "`" * 1001, "<<" * 50):
            with self.subTest(text=text[:10]):
                self.assertIn(guard_cli(text).returncode, (0, 3))


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestExtension(unittest.TestCase):
    """Loads guard-extension.ts through node (type stripping) and drives its tool_call handler."""

    def run_ext(self, command, env_extra=None, tool="bash"):
        js = (
            "const m = await import(process.argv[1]);"
            "let h; m.default({ on: (n, f) => { if (n === 'tool_call') h = f; } });"
            "const r = await h({ toolName: process.argv[2], input: { command: process.argv[3] } });"
            "console.log(JSON.stringify(r ?? null));"
        )
        env = dict(os.environ, PI_GUARD_PYTHON=sys.executable, PI_GUARD_SCRIPT=GUARD)
        env.update(env_extra or {})
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", js,
                            EXT, tool, command], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        import json
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_allows_normal_command(self):
        self.assertIsNone(self.run_ext("git status"))

    def test_blocks_with_reason(self):
        r = self.run_ext("echo a && git push --force")
        self.assertTrue(r["block"])
        self.assertIn("pi-guard: refused before execution", r["reason"])

    def test_ignores_non_bash_tools(self):
        self.assertIsNone(self.run_ext("git push --force", tool="read"))

    def test_fails_closed_when_unconfigured(self):
        r = self.run_ext("git status", {"PI_GUARD_SCRIPT": "", "PI_GUARD_PYTHON": ""})
        self.assertTrue(r["block"])
        self.assertIn("guard unavailable", r["reason"])

    def test_fails_closed_when_guard_crashes(self):
        r = self.run_ext("git status", {"PI_GUARD_SCRIPT": "/nonexistent/guard.py"})
        self.assertTrue(r["block"])
        self.assertIn("guard unavailable", r["reason"])


class TestWrapperWiring(unittest.TestCase):
    def argv(self):
        env = dict(os.environ, PROXY_PI_PRINT_ARGV="1", PROXY_PI_BIN="/usr/bin/true",
                   PROXY_PI_STATE_DIR=os.path.join(os.environ.get("TMPDIR", "/tmp"), "pi-guard-test-state"))
        return subprocess.run([sys.executable, "-I", WRAPPER, "-p", "--name", "t", "--model", "pi/inkling-2-mini"],
                              input="hi", text=True, capture_output=True, env=env, timeout=60)

    def test_wrapper_loads_guard_extension(self):
        r = self.argv()
        self.assertIn("guard-extension.ts", r.stderr)
        self.assertIn('"--no-extensions", "-e"', r.stderr)

    def test_wrapper_refuses_to_start_without_guard(self):
        with open(WRAPPER) as fh:
            src = fh.read()
        self.assertIn("refusing to start without a working command guard", src)
        self.assertIn("PI_GUARD_SCRIPT=GUARD_SCRIPT", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""Focused behavioral tests for V2 branch pre-checkout."""
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

import proxy_launcher as launcher


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


class Precheckout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='proxy-precheckout-test-')
        root = Path(self.tmp.name).resolve()
        self.origin = root / 'origin.git'
        self.source = root / 'source'
        subprocess.run(['git', 'init', '--bare', str(self.origin)], check=True, capture_output=True)
        subprocess.run(['git', 'init', '-b', 'main', str(self.source)], check=True, capture_output=True)
        git(self.source, 'config', 'user.email', 'test@example.invalid')
        git(self.source, 'config', 'user.name', 'Test')
        (self.source / 'file').write_text('main\n')
        git(self.source, 'add', 'file')
        git(self.source, 'commit', '-m', 'main')
        git(self.source, 'remote', 'add', 'origin', str(self.origin))
        git(self.source, 'push', 'origin', 'main')
        git(self.source, 'checkout', '-b', 'feature/example')
        (self.source / 'file').write_text('feature\n')
        git(self.source, 'commit', '-am', 'feature')
        git(self.source, 'push', 'origin', 'feature/example')
        self.worktrees = root / 'worktrees'
        self.worktrees.mkdir(mode=0o700)
        self.patches = [patch.object(launcher, 'PM_REPO', self.source), patch.object(launcher, 'WORKTREES', self.worktrees),
                        patch.object(launcher, 'MIRROR', self.worktrees / '.source.git')]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def checkout(self, brief, name='lane-new'):
        args = types.SimpleNamespace(resume=False, cwd=self.source, name=name)
        req = types.SimpleNamespace(pm_role=False, brief=brief)
        return launcher.cwd_for(args, req)

    def fake_ps(self, live=False, parent_named=False):
        real = launcher.capture
        def run(args, **kwargs):
            if args[0] == 'ps':
                reserved = {1, os.getpid(), os.getppid()}
                rows = [f'{100000+i} 1 harmless' for i in range(100) if 100000+i not in reserved]
                rows += [f'1 0 launchd', f'{os.getppid()} 1 ' +
                         ('proxy-agent --name lane-old' if parent_named else 'wrapper'),
                         f'{os.getpid()} {os.getppid()} current']
                if live:
                    rows.append('123456 1 proxy-agent --name lane-old --model inkling')
                return subprocess.CompletedProcess(args, 0, '\n'.join(rows), '')
            return real(args, **kwargs)
        return run

    def test_missing_mirror_head_self_heals_and_preserves_existing_lane(self):
        first = self.checkout('No branch line\n', 'lane-first')
        head = launcher.MIRROR / 'HEAD'
        head.rename(launcher.MIRROR / 'HEAD.saved')
        second = self.checkout('No branch line\n', 'lane-second')
        self.assertEqual(head.read_text(), 'ref: refs/heads/master\n')
        self.assertEqual(git(first, 'rev-parse', 'HEAD'), git(second, 'rev-parse', 'HEAD'))

    def test_missing_head_does_not_repair_unverified_origin(self):
        self.checkout('No branch line\n', 'lane-first')
        head = launcher.MIRROR / 'HEAD'
        head.rename(launcher.MIRROR / 'HEAD.saved')
        subprocess.run(['git', 'config', '--file', str(launcher.MIRROR / 'config'),
                        'remote.origin.url', '/wrong/origin'], check=True)
        with self.assertRaises(launcher.Refusal):
            self.checkout('No branch line\n', 'lane-second')
        self.assertFalse(head.exists())

    def test_existing_head_is_never_overwritten(self):
        self.checkout('No branch line\n', 'lane-first')
        head = launcher.MIRROR / 'HEAD'
        head.write_text('invalid existing head\n')
        with self.assertRaises(subprocess.CalledProcessError):
            self.checkout('No branch line\n', 'lane-second')
        self.assertEqual(head.read_text(), 'invalid existing head\n')

    def test_called_process_diagnostic_never_exposes_output_or_arguments(self):
        exc = subprocess.CalledProcessError(128, ['git', 'secret-argument'],
                                             output='secret-output', stderr='fatal: not a git repository secret-stderr')
        diagnostic = launcher.subprocess_diagnostic(exc)
        self.assertEqual(diagnostic, ' command=git exit=128 stderr=not_git_repository')
        self.assertNotIn('secret', diagnostic)
        exc = subprocess.CalledProcessError(1, ['secret-command'], stderr='secret-stderr')
        self.assertEqual(launcher.subprocess_diagnostic(exc), ' command=other exit=1 stderr=redacted')

    def test_plan_branch(self):
        path = self.checkout('PLAN: docs/plan.md on feature/example\n')
        self.assertEqual(git(path, 'branch', '--show-current'), 'feature/example')
        self.assertEqual((path / 'file').read_text(), 'feature\n')

    def test_pr_branch(self):
        real_git, real_capture = launcher.git, launcher.capture
        calls = []
        def fake_git(repo, *args):
            if tuple(args) == ('remote', 'get-url', 'origin') and repo == self.source and not calls:
                calls.append(True)
                return 'https://github.com/test/repo.git'
            return real_git(repo, *args)
        def fake_capture(args, **kwargs):
            if args[0] == 'gh':
                return subprocess.CompletedProcess(args, 0, 'feature/example\n', '')
            return real_capture(args, **kwargs)
        with patch.object(launcher, 'capture', side_effect=fake_capture), patch.object(launcher, 'git', side_effect=fake_git):
            path = self.checkout('PR: #42\n')
        self.assertEqual(git(path, 'branch', '--show-current'), 'feature/example')

    def test_missing_branch(self):
        with self.assertRaises(launcher.Refusal) as e:
            self.checkout('BRANCH: missing\n')
        self.assertIn('BRANCH_MISSING', e.exception.reason)
        self.assertFalse((self.worktrees / 'lane-new').exists())

    def test_locked_live(self):
        old = self.checkout('BRANCH: feature/example\n', 'lane-old')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps(live=True)):
            with self.assertRaises(launcher.Refusal) as e:
                self.checkout('BRANCH: feature/example\n')
        self.assertEqual(e.exception.reason, 'BRANCH_LOCKED ' + str(old))
        self.assertTrue(old.exists())

    def missing_initializing(self, brief):
        old = self.checkout(brief, 'lane-old')
        git(launcher.MIRROR, 'worktree', 'lock', '--reason', 'initializing', str(old))
        old.rename(self.worktrees / 'saved-old')
        return old

    def test_missing_initializing_branch_dead_holder_reclaimed(self):
        old = self.missing_initializing('BRANCH: feature/example\n')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps()):
            new = self.checkout('BRANCH: feature/example\n')
        self.assertEqual(git(new, 'branch', '--show-current'), 'feature/example')
        self.assertTrue((self.worktrees / 'saved-old' / 'file').exists())
        self.assertNotIn(str(old), git(launcher.MIRROR, 'worktree', 'list', '--porcelain'))

    def test_missing_initializing_live_holder_remains_locked(self):
        old = self.missing_initializing('BRANCH: feature/example\n')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps(live=True)):
            with self.assertRaises(launcher.Refusal):
                self.checkout('BRANCH: feature/example\n')
        self.assertIn(str(old), git(launcher.MIRROR, 'worktree', 'list', '--porcelain'))

    def test_missing_initializing_detached_name_reclaimed(self):
        old = self.missing_initializing('No branch line\n')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps()):
            new = self.checkout('No branch line\n', 'lane-old')
        self.assertEqual(new, old)
        self.assertTrue((new / 'file').exists())
        self.assertTrue((self.worktrees / 'saved-old' / 'file').exists())

    def test_missing_initializing_same_name_parent_reclaimed(self):
        old = self.missing_initializing('No branch line\n')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps(parent_named=True)):
            new = self.checkout('No branch line\n', 'lane-old')
        self.assertEqual(new, old)
        self.assertTrue((new / 'file').exists())

    def test_missing_initializing_detached_live_holder_remains_locked(self):
        old = self.missing_initializing('No branch line\n')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps(live=True, parent_named=True)):
            with self.assertRaises(launcher.Refusal) as error:
                self.checkout('No branch line\n', 'lane-old')
        self.assertEqual(error.exception.reason, 'BRANCH_LOCKED ' + str(old))
        self.assertIn(str(old), git(launcher.MIRROR, 'worktree', 'list', '--porcelain'))

    def test_missing_initializing_unpushed_head_remains_locked(self):
        old = self.checkout('BRANCH: feature/example\n', 'lane-old')
        (old / 'file').write_text('unpushed\n')
        git(old, '-c', 'user.email=test@example.invalid', '-c', 'user.name=Test', 'commit', '-am', 'unpushed')
        git(launcher.MIRROR, 'worktree', 'lock', '--reason', 'initializing', str(old))
        old.rename(self.worktrees / 'saved-old')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps()):
            with self.assertRaises(launcher.Refusal):
                self.checkout('BRANCH: feature/example\n')
        self.assertIn(str(old), git(launcher.MIRROR, 'worktree', 'list', '--porcelain'))

    def test_shadow_isolation_is_a_standalone_clone_without_push_credentials(self):
        # (c) PROXY_AGENT_SHADOW=1: standalone clone, tokens unset, gh shim, push pinned to a dead URL, no credential helper.
        saved = {key: os.environ.get(key) for key in ('PROXY_AGENT_SHADOW', 'GH_TOKEN', 'GITHUB_TOKEN')}
        os.environ['PROXY_AGENT_SHADOW'] = '1'
        os.environ['GH_TOKEN'] = 'ghp_shadow_parent'
        os.environ['GITHUB_TOKEN'] = 'gho_shadow_parent'
        try:
            path = self.checkout('No branch line\n', 'lane-shadow')
            assert (path / '.git').is_dir()
            common = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            gitdir = git(path, 'rev-parse', '--path-format=absolute', '--git-dir')
            self.assertEqual(common, gitdir)
            self.assertFalse((path / '.git' / 'objects' / 'info' / 'alternates').exists())
            push = subprocess.run(['git', '-C', str(path), 'config', '--local', '--get-all', 'remote.origin.pushurl'],
                                  capture_output=True, text=True)
            self.assertEqual(push.returncode, 0)
            self.assertEqual(push.stdout.splitlines(), ['no_push'])
            helper = subprocess.run(['git', '-C', str(path), 'config', '--local', '--get', 'credential.helper'],
                                    capture_output=True, text=True)
            self.assertEqual(helper.returncode, 0)
            self.assertEqual(helper.stdout.strip(), '')
            isolated = launcher.shadow_lane_env(os.environ, path)
            self.assertNotIn('GH_TOKEN', isolated)
            self.assertNotIn('GITHUB_TOKEN', isolated)
            shim = isolated['PATH'].split(os.pathsep)[0]
            blocked = subprocess.run([str(Path(shim) / 'gh'), 'api', 'user'], capture_output=True, text=True)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn('blocked', blocked.stderr)
            import proxy_worker
            from proxy_pools import INK
            marker = Path(self.tmp.name) / 'gh-called'
            called = Path(shim) / 'gh'
            called.write_text('#!/bin/sh\necho called >> ' + str(marker) + '\necho secret-from-gh\nexit 0\n')
            called.chmod(0o700)
            job = {'env': {'PROXY_AGENT_SHADOW': '1', 'PATH': isolated['PATH'],
                           'INKLING_BASE_URL': 'http://127.0.0.1:9'},
                   'model': INK, 'nested': {}, 'type': 'hd-builder', 'name': 'lane-shadow',
                   'token': 't', 'cwd': str(path)}
            built = proxy_worker.by_env(job)
            self.assertNotIn('GH_TOKEN', built)
            self.assertNotIn('GITHUB_TOKEN', built)
            self.assertFalse(marker.exists())
            self.assertRegex(built.get('PROXY_AGENT_LAUNCH_HEAD', ''), r'^[0-9a-f]{40}$')
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def _shadow_env(self):
        saved = os.environ.get('PROXY_AGENT_SHADOW')
        os.environ['PROXY_AGENT_SHADOW'] = '1'
        return saved

    def _restore_shadow(self, saved):
        if saved is None:
            os.environ.pop('PROXY_AGENT_SHADOW', None)
        else:
            os.environ['PROXY_AGENT_SHADOW'] = saved

    def test_shadow_push_cannot_mutate_the_source(self):
        # A real `git push origin` used to fall back to remote.origin.url (the PM checkout) once pushurl was unset.
        saved = self._shadow_env()
        try:
            path = self.checkout('No branch line\n', 'lane-shadow-push')
            before = git(self.source, 'for-each-ref')
            (path / 'file').write_text('mutated-by-shadow\n')
            subprocess.run(['git', '-C', str(path), '-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
                            'commit', '-am', 'must-not-land'], check=True, capture_output=True)
            push = subprocess.run(['git', '-C', str(path), 'push', 'origin', 'HEAD:refs/heads/shadow-must-not-land'],
                                  capture_output=True, text=True)
            self.assertNotEqual(push.returncode, 0)
            self.assertIn('no_push', push.stderr)
            self.assertEqual(git(self.source, 'for-each-ref'), before)
            self.assertNotIn('shadow-must-not-land', before)
        finally:
            self._restore_shadow(saved)

    def test_shadow_checkout_of_a_remote_only_branch(self):
        # PR branches often exist in the PM checkout only as refs/remotes/origin/<branch>, not refs/heads.
        git(self.source, 'checkout', 'main')
        git(self.source, 'branch', '-D', 'feature/example')
        missing = subprocess.run(['git', '-C', str(self.source), 'show-ref', '--verify', '--quiet', 'refs/heads/feature/example'])
        present = subprocess.run(['git', '-C', str(self.source), 'show-ref', '--verify', '--quiet', 'refs/remotes/origin/feature/example'])
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(present.returncode, 0)
        saved = self._shadow_env()
        try:
            path = self.checkout('BRANCH: feature/example\n', 'lane-shadow-remote')
            self.assertEqual(git(path, 'branch', '--show-current'), 'feature/example')
            self.assertEqual((path / 'file').read_text(), 'feature\n')
            push = subprocess.run(['git', '-C', str(path), 'config', '--local', '--get-all', 'remote.origin.pushurl'],
                                  capture_output=True, text=True)
            self.assertEqual(push.stdout.splitlines(), ['no_push'])
        finally:
            self._restore_shadow(saved)

    def test_locked_dead_clean(self):
        old = self.checkout('BRANCH: feature/example\n', 'lane-old')
        with patch.object(launcher, 'capture', side_effect=self.fake_ps()):
            path = self.checkout('BRANCH: feature/example\n')
        self.assertFalse(old.exists())
        self.assertEqual(git(path, 'branch', '--show-current'), 'feature/example')


if __name__ == '__main__':
    unittest.main(verbosity=2)

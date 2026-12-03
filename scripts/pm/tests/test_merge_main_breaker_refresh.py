#!/usr/bin/env python3
"""merge-main-breaker --refresh-mirror: a mirror that lags the PR heads is fetched first, a failed refresh is never read as clean.

PM 3 Dec: the 05:14 hourly read ~/.cache/heydonna-mirror.git last fetched 04:06 and returned UNAVAILABLE for 7 PRs, because
only a lane launch refreshed the mirror and the breaker never fetches.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[3]
BREAKER = ROOT / 'scripts/pm/shared-assets/claude/scripts/pm/heartbeat/merge-main-breaker.py'
REAL_LANE_CLONE = Path.home() / '.claude/scripts/lane-clone.sh'
GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@x', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@x',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null'}


def git(cwd, *args):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_')}, **GIT_ENV}
    return subprocess.run(['git', '-C', str(cwd), *args], env=env, capture_output=True, text=True, check=True).stdout.strip()


class RefreshMirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin, self.work, self.mirror = root / 'origin.git', root / 'work', root / 'mirror.git'
        git(root, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        git(root, 'clone', '-q', str(self.origin), str(self.work))
        (self.work / 'a').write_text('1')
        git(self.work, 'add', 'a')
        git(self.work, 'commit', '-q', '-m', 'one')
        git(self.work, 'push', '-q', 'origin', 'main')
        git(root, 'clone', '-q', '--mirror', str(self.origin), str(self.mirror))
        # A PR branch and a newer main land AFTER the mirror was cloned: the mirror lags.
        git(self.work, 'checkout', '-q', '-b', 'pr')
        (self.work / 'b').write_text('2')
        git(self.work, 'add', 'b')
        git(self.work, 'commit', '-q', '-m', 'pr')
        git(self.work, 'push', '-q', 'origin', 'pr')
        self.head = git(self.work, 'rev-parse', 'HEAD')
        git(self.work, 'checkout', '-q', 'main')
        (self.work / 'c').write_text('3')
        git(self.work, 'add', 'c')
        git(self.work, 'commit', '-q', '-m', 'main moves')
        git(self.work, 'push', '-q', 'origin', 'main')
        self.main = git(self.work, 'rev-parse', 'HEAD')
        self.seen = root / 'helper-env.txt'
        self.fake = root / 'lane-clone.sh'
        self.write_fake(f'git -C "$LANE_MIRROR_DIR" fetch -q "{self.origin}" "+refs/heads/*:refs/heads/*" || exit 1')

    def write_fake(self, body):
        self.fake.write_text(f'#!/bin/bash\nset -e\necho "$1 ttl=$LANE_MIRROR_TTL_S dir=$LANE_MIRROR_DIR" > "{self.seen}"\n{body}\n')
        self.fake.chmod(0o755)

    def run_breaker(self, *flags, helper=None):
        env = {**os.environ, 'MERGE_MAIN_BREAKER_LANE_CLONE': str(helper or self.fake)}
        result = subprocess.run([sys.executable, '-I', str(BREAKER), '--repo-dir', str(self.mirror), '--main', self.main, *flags],
                                input=json.dumps([{'number': 7, 'headRefOid': self.head}]), env=env,
                                capture_output=True, text=True, timeout=120)
        return result, json.loads(result.stdout)

    def test_without_the_flag_a_lagging_mirror_is_unavailable_and_nothing_is_fetched(self):
        result, rows = self.run_breaker()
        self.assertEqual((result.returncode, rows[0]['status']), (2, 'UNAVAILABLE'))
        self.assertFalse(self.seen.exists())
        self.assertNotIn('MIRROR_REFRESH', result.stderr)

    def test_flag_fetches_first_with_ttl_zero_then_evaluates(self):
        result, rows = self.run_breaker('--refresh-mirror')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((rows[0]['status'], rows[0]['merge_main_count']), ('OK', 0))
        self.assertIn('MIRROR_REFRESH: ok', result.stderr)
        self.assertEqual(self.seen.read_text().strip(), f'mirror ttl=0 dir={self.mirror}')

    def test_failed_refresh_is_reported_and_the_row_stays_unavailable(self):
        self.write_fake('echo "lane-clone: FAILED action=mirror detail=mirror fetch failed" >&2; exit 1')
        result, rows = self.run_breaker('--refresh-mirror')
        self.assertEqual((result.returncode, rows[0]['status']), (2, 'UNAVAILABLE'))
        self.assertIn('mirror refresh failed (rc=1 lane-clone: FAILED action=mirror', rows[0]['reason'])
        self.assertIn('MIRROR_REFRESH: failed', result.stderr)

    def test_failed_refresh_still_reads_rows_the_mirror_already_holds(self):
        git(self.mirror, 'fetch', '-q', str(self.origin), '+refs/heads/*:refs/heads/*')
        self.write_fake('exit 3')
        result, rows = self.run_breaker('--refresh-mirror')
        self.assertEqual((result.returncode, rows[0]['status']), (0, 'OK'))
        self.assertIn('MIRROR_REFRESH: failed (rc=3', result.stderr)

    def test_missing_helper_is_a_reported_failure_not_a_crash(self):
        result, rows = self.run_breaker('--refresh-mirror', helper=Path(self.tmp.name) / 'absent.sh')
        self.assertEqual((result.returncode, rows[0]['status']), (2, 'UNAVAILABLE'))
        self.assertIn('mirror refresh failed', rows[0]['reason'])

    @unittest.skipUnless(REAL_LANE_CLONE.exists(), 'deployed lane-clone.sh not on this host')
    def test_the_deployed_lane_clone_helper_refreshes_the_mirror(self):
        env = {**os.environ, 'LANE_MIRROR_LOCK': str(Path(self.tmp.name) / 'mirror.lock'), 'MERGE_MAIN_BREAKER_LANE_CLONE': str(REAL_LANE_CLONE)}
        result = subprocess.run([sys.executable, '-I', str(BREAKER), '--repo-dir', str(self.mirror), '--main', self.main, '--refresh-mirror'],
                                input=json.dumps([{'number': 7, 'headRefOid': self.head}]), env=env, capture_output=True, text=True, timeout=120)
        rows = json.loads(result.stdout)
        self.assertEqual((result.returncode, rows[0]['status']), (0, 'OK'), result.stderr)
        self.assertEqual(git(self.mirror, 'rev-parse', 'refs/heads/pr'), self.head)
        self.assertEqual(git(self.mirror, 'config', '--get', 'remote.origin.url'), str(self.origin))  # remote config untouched


if __name__ == '__main__':
    unittest.main()

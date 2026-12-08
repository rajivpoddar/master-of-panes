"""Fenced live job keepalive extends only the matching lease, in an isolated ledger."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'rtb-pool-lease.py'
BOX = 'rtb-tpool-01-123456'
ALIAS = 'rtbl-1234567890abcdef-123456'


class KeepaliveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool = Path(self.tmp.name) / 'pool-cx33'
        self.pool.mkdir()
        (self.pool / 'members').write_text(BOX + '\n')
        self.lease = self.pool / (BOX + '.lease')
        self.now = int(time.time())
        self.owner = f'proxy-keepalive-test-{os.getpid()}'
        self.dead_owner = f'proxy-keepalive-dead-{os.getpid()}'
        # Exercise the actual lane liveness probe against an isolated, real process.
        self.process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)',
                                         '--name', self.owner, '--output-format', 'json'])
        self.addCleanup(self.process.wait, timeout=5)
        self.addCleanup(self.process.terminate)
        self.data = dict(box=BOX, alias=ALIAS, owner=self.owner, gen=7,
                         state='leased', leased_at=self.now - 3500, ttl=3600,
                         expires_at=self.now + 30, last_cmd=self.now - 3500)
        self.lease.write_text(json.dumps(self.data))
        self.lane_module = SCRIPT.parents[3] / 'proxy-launcher-v2' / 'proxy_wt_reclaim.py'
        self.proof = dict(job='a' * 24, boot='12345678-1234-1234-1234-123456789abc',
                          pid=123, start='444', gen='7', scope='/rtb.slice/rtb-g7-aa.scope')

    def call(self, *args):
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *map(str, args)],
                              env={**os.environ, 'RTB_POOL_DIR': str(self.pool), 'RTB_LANE_LIVE_MODULE': str(self.lane_module)},
                              text=True, capture_output=True, timeout=10)

    def test_verified_live_job_extends_expiring_lease(self):
        result = self.call('keepalive', ALIAS, 7, self.owner, json.dumps(self.proof))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(self.lease.read_text())
        self.assertEqual(record['expires_at'], record['last_keepalive'] + 3600)
        self.assertEqual(record['jobs'][self.proof['job']], self.proof)
        self.assertEqual(self.call('expire').stdout, '')

    def test_dead_owner_lane_gets_no_extension(self):
        dead = dict(self.data, owner=self.dead_owner)
        self.lease.write_text(json.dumps(dead))
        before_expiry = dead['expires_at']
        result = self.call('keepalive', ALIAS, 7, self.dead_owner, json.dumps(self.proof))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('KEEPALIVE_NO_EXTEND owner_lane_dead', result.stdout)
        record = json.loads(self.lease.read_text())
        self.assertEqual(record['expires_at'], before_expiry)
        self.assertEqual(record['jobs'][self.proof['job']], self.proof)

    def test_non_lane_owner_still_extends(self):
        # Fail open: an owner that is not a proxy lane (pm-agent, qa-spec-*) is never treated as dead.
        self.lease.write_text(json.dumps(dict(self.data, owner='pm-agent')))
        result = self.call('keepalive', ALIAS, 7, 'pm-agent', json.dumps(self.proof))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(self.lease.read_text())
        self.assertEqual(record['expires_at'], record['last_keepalive'] + 3600)

    def test_lease_expires_once_keepalives_stop(self):
        # An active run with verified keepalives holds custody...
        result = self.call('keepalive', ALIAS, 7, self.owner, json.dumps(self.proof))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(self.lease.read_text())
        self.assertGreater(record['expires_at'], self.now + 30)
        # ...but once keepalives stop, the lease's own TTL machinery marks it expired.
        record['expires_at'] = self.now - 1
        self.lease.write_text(json.dumps(record))
        self.call('expire')
        self.assertEqual(json.loads(self.lease.read_text())['state'], 'expired')

    def test_bad_identity_and_expired_lease_never_extend(self):
        before = self.lease.read_bytes()
        for generation, owner in ((8, self.owner), (7, 'other')):
            self.assertNotEqual(self.call('keepalive', ALIAS, generation, owner, json.dumps(self.proof)).returncode, 0)
            self.assertEqual(self.lease.read_bytes(), before)
        self.data['expires_at'] = self.now - 1
        self.lease.write_text(json.dumps(self.data))
        before = self.lease.read_bytes()
        self.assertNotEqual(self.call('keepalive', ALIAS, 7, self.owner, json.dumps(self.proof)).returncode, 0)
        self.assertEqual(self.lease.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()

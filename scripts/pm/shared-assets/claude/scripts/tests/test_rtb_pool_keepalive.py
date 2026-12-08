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
        self.data = dict(box=BOX, alias=ALIAS, owner='proxy-test', gen=7,
                         state='leased', leased_at=self.now - 3500, ttl=3600,
                         expires_at=self.now + 30, last_cmd=self.now - 3500)
        self.lease.write_text(json.dumps(self.data))
        self.proof = dict(job='a' * 24, boot='12345678-1234-1234-1234-123456789abc',
                          pid=123, start='444', gen='7', scope='/rtb.slice/rtb-g7-aa.scope')

    def call(self, *args):
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *map(str, args)],
                              env={**os.environ, 'RTB_POOL_DIR': str(self.pool)},
                              text=True, capture_output=True, timeout=10)

    def test_verified_live_job_extends_expiring_lease(self):
        result = self.call('keepalive', ALIAS, 7, 'proxy-test', json.dumps(self.proof))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(self.lease.read_text())
        self.assertEqual(record['expires_at'], self.now + 3600)
        self.assertEqual(record['jobs'][self.proof['job']], self.proof)
        self.assertEqual(self.call('expire').stdout, '')

    def test_lease_expires_once_keepalives_stop(self):
        # An active run with verified keepalives holds custody...
        result = self.call('keepalive', ALIAS, 7, 'proxy-test', json.dumps(self.proof))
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
        for generation, owner in ((8, 'proxy-test'), (7, 'other')):
            self.assertNotEqual(self.call('keepalive', ALIAS, generation, owner, json.dumps(self.proof)).returncode, 0)
            self.assertEqual(self.lease.read_bytes(), before)
        self.data['expires_at'] = self.now - 1
        self.lease.write_text(json.dumps(self.data))
        before = self.lease.read_bytes()
        self.assertNotEqual(self.call('keepalive', ALIAS, 7, 'proxy-test', json.dumps(self.proof)).returncode, 0)
        self.assertEqual(self.lease.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()

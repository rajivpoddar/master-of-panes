"""Bridge proof for the deployed lease baseline, before guarded extension is activated."""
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


class KeepaliveBaselineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pool = Path(self.tmp.name) / 'pool-cx33'
        self.pool.mkdir()
        (self.pool / 'members').write_text(BOX + '\n')
        self.lease = self.pool / (BOX + '.lease')
        now = int(time.time())
        self.data = dict(box=BOX, alias=ALIAS, owner='proxy-test', gen=7,
                         state='leased', leased_at=now - 30, expires_at=now + 300, last_cmd=now - 30)
        self.lease.write_text(json.dumps(self.data))
        self.proof = dict(job='a' * 24, boot='12345678-1234-1234-1234-123456789abc',
                          pid=123, start='444', gen='7', scope='/rtb.slice/rtb-g7-aa.scope')

    def call(self, gen, owner, proof):
        return subprocess.run([sys.executable, '-I', str(SCRIPT), 'keepalive', ALIAS, str(gen), owner, json.dumps(proof)],
                              env={**os.environ, 'RTB_POOL_DIR': str(self.pool)},
                              text=True, capture_output=True, timeout=10)

    def test_valid_keepalive_records_job_without_changing_expiry(self):
        result = self.call(7, 'proxy-test', self.proof)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = json.loads(self.lease.read_text())
        self.assertEqual(record['expires_at'], self.data['expires_at'])
        self.assertEqual(record['jobs'][self.proof['job']], self.proof)
        self.assertGreaterEqual(record['last_keepalive'], self.data['leased_at'])

    def test_wrong_owner_or_generation_never_changes_lease(self):
        before = self.lease.read_bytes()
        for gen, owner in ((8, 'proxy-test'), (7, 'other')):
            self.assertNotEqual(self.call(gen, owner, self.proof).returncode, 0)
            self.assertEqual(self.lease.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()

"""Exercise cx33 victim selection through the real CLI without touching a live ledger."""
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


class PreemptionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.pool = self.home / 'pool-cx33'
        self.pool.mkdir()
        (self.pool / 'members').write_text(BOX + '\n')
        self.lease = self.pool / (BOX + '.lease')
        self.inventory = self.home / 'inventory'
        self.inventory.touch()
        self.now = int(time.time())

    def write_lease(self, age, keepalive_age=None):
        record = dict(box=BOX, alias=ALIAS, owner='victim', prio=0, id='1234567890abcdef', gen=7,
                      state='leased', leased_at=self.now - age, expires_at=self.now + 1800,
                      last_cmd=self.now)
        if keepalive_age is not None:
            record['last_keepalive'] = self.now - keepalive_age
        self.lease.write_text(json.dumps(record))

    def acquire(self, priority, ticket='-'):
        return subprocess.run([sys.executable, '-I', str(SCRIPT), 'acquire2', 'requester', '3600',
                               str(priority), str(self.inventory), str(os.getpid()), ticket],
                              env={'PATH': os.environ['PATH'], 'HOME': str(self.home),
                                   'RTB_POOL_DIR': str(self.pool)},
                              text=True, capture_output=True, timeout=10)

    def assert_queued(self, priority):
        before = self.lease.read_bytes()
        result = self.acquire(priority)
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        status, ticket, *_ = result.stdout.split()
        self.assertEqual(status, 'QUEUED')
        queued = json.loads((self.pool / 'queue' / (ticket + '.json')).read_text())
        self.assertFalse(queued.get('pending_box'))
        self.assertEqual(self.lease.read_bytes(), before)
        self.assertFalse(list((self.pool / 'notices').iterdir()))
        return ticket

    def assert_preempted(self, priority, ticket='-'):
        result = self.acquire(priority, ticket)
        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        status, box, alias, _, granted_ticket = result.stdout.split()
        self.assertEqual((status, box, alias), ('PREEMPT', BOX, ALIAS))
        record = json.loads(self.lease.read_text())
        self.assertEqual((record['state'], record['preempt_ticket']), ('preempting', granted_ticket))
        if ticket != '-':
            self.assertEqual(granted_ticket, ticket)

    def test_young_victim_queues_then_same_ticket_can_preempt_when_old(self):
        self.write_lease(age=540)
        ticket = self.assert_queued(priority=2)
        self.write_lease(age=660)
        self.assert_preempted(priority=2, ticket=ticket)

    def test_old_idle_victim_preempts_despite_recent_lease_lookup(self):
        self.write_lease(age=900, keepalive_age=660)
        self.assert_preempted(priority=1)

    def test_old_victim_with_fresh_job_keepalive_queues(self):
        self.write_lease(age=900, keepalive_age=30)
        self.assert_queued(priority=2)

    def test_p0_can_still_preempt_young_victim_with_fresh_job_keepalive(self):
        self.write_lease(age=60, keepalive_age=30)
        self.assert_preempted(priority=3)


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python3
"""Review-cap regression: completed refusals and PM copies of an existing review."""
import importlib.util
import os
import subprocess
from pathlib import Path
import tempfile
import time
import unittest

ROOT = Path(__file__).parents[3]
HELPER = ROOT / 'scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py'
spec = importlib.util.spec_from_file_location('review_cap_copy_test', HELPER)
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)


class ReviewCapCopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = time.time()
        self.token = 'a' * 32
        self.head = 'f' * 40
        self.first = f'PM 12b: REVISE at {self.head}.'
        self.body = self.first + '\n\n' + ('substantive finding and evidence. ' * 60)
        self.out = self.root / 'review.md'
        self.out.write_text(self.body + f'\nREVIEW_ROUND_RECEIPT: {self.token}\n')
        os.utime(self.out, (self.now - 30, self.now - 30))
        self.completion = self.root / 'rc'
        self.completion.write_text('0\n')
        self.record = {'token': self.token, 'created_at': self.now - 60,
                       'out_file': str(self.out), 'completion_file': str(self.completion)}
        self.comment = {'id': 10, 'body': self.body[:1000] + '\n\n(PM note)',
                        'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.now))}

    def receipts(self, records=None, comment=None):
        return cap.read_receipts('12b', [[comment or self.comment]], records or [self.record])

    def test_posted_truncated_copy_pairs_with_completed_review(self):
        receipts = self.receipts()
        self.assertEqual(receipts, {'10': self.token})
        self.assertEqual(cap.round_counts('12b', receipts, [self.record], self.now), (1, 1, 1))

    def test_no_pair_on_mismatch_missing_completion_or_ambiguous_identity(self):
        for comment in (
            {**self.comment, 'body': self.comment['body'].replace(self.head, 'e' * 40)},
            {**self.comment, 'body': self.first + '\nshort copy'},
            {**self.comment, 'created_at': '2000-01-01T00:00:00Z'},
            {**self.comment, 'created_at': 'invalid'},
        ):
            self.assertIsNone(self.receipts(comment=comment)['10'])
        missing = {**self.record, 'completion_file': str(self.root / 'missing')}
        self.assertIsNone(self.receipts(records=[missing])['10'])
        duplicate = {**self.record, 'token': 'b' * 32}
        self.out.write_text(self.body)
        os.utime(self.out, (self.now - 30, self.now - 30))
        self.assertIsNone(self.receipts(records=[self.record, duplicate])['10'])

    def test_each_completed_refusal_releases_only_its_own_no_verdict_run(self):
        other = {**self.record, 'token': 'b' * 32, 'completion_file': str(self.root / 'other-rc')}
        self.out.write_text('capacity refused\n')
        os.utime(self.out, (self.now, self.now))
        for rc in (73, 74, 75):
            self.completion.write_text(f'{rc}\n')
            self.assertEqual(cap.split_reservations('12b', {}, [self.record, other], self.now),
                             ({'b' * 32}, {self.token}))
        self.out.write_text(f'PM 12b: REVISE at {self.head}\n')
        self.assertEqual(cap.split_reservations('12b', {}, [self.record], self.now), ({self.token}, set()))
        self.out.write_text('capacity refused\n')
        self.assertEqual(cap.split_reservations('12b', {'10': self.token}, [self.record], self.now),
                         ({self.token}, set()))

    def test_launcher_records_only_pre_spawn_exit_for_its_own_reservation(self):
        launcher = (HELPER.parent / 'proxy-agent.sh').read_text()
        trap = next(line.strip() for line in launcher.splitlines() if line.strip().startswith("trap 'pa_exit_rc=$?;"))
        for attempted in ('0', '1'):
            self.completion.unlink(missing_ok=True)
            env = {**os.environ, 'JOB_DIR': str(self.root), 'REVIEW_ROUND_TOKEN': self.token,
                   'RUN_LOCK_PARENT': '0', 'PA_RUNNER_ATTEMPTED': attempted}
            result = subprocess.run(['bash', '-c', trap + '\nexit 75'], env=env, capture_output=True)
            self.assertEqual(result.returncode, 75)
            if attempted == '0':
                self.assertEqual(self.completion.read_text(), '75\n')
            else:
                self.assertFalse(self.completion.exists())

    def test_qa_and_tagged_receipts_keep_existing_semantics(self):
        tagged = {**self.comment, 'body': self.body + f'\nREVIEW_ROUND_RECEIPT: {"c" * 32}'}
        self.assertEqual(self.receipts(comment=tagged), {'10': 'c' * 32})
        qa = {'id': 11, 'body': 'QA: REVISE', 'created_at': self.comment['created_at']}
        self.assertEqual(cap.read_receipts('qa', [[qa]], [self.record]), {'11': None})


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python3
"""Review-cap regression: original receipt tokens only, completed refusals and pre-spawn release.

A PM-posted copy of a review pairs with its launch only through the original REVIEW_ROUND_RECEIPT line. Text, prefix,
head or timestamp similarity never pairs (CTO ruling on #15492, 1 Dec).
"""
import importlib.util
import os
import subprocess
from pathlib import Path
import tempfile
import time
import unittest

ROOT = Path(__file__).parents[3]
HELPER = ROOT / 'scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py'
spec = importlib.util.spec_from_file_location('review_cap_original_receipts_test', HELPER)
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)


class OriginalReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = time.time()
        self.token = 'a' * 32
        self.head = 'f' * 40
        self.first = f'PM 12b: REVISE at {self.head}.'
        self.body = self.first + '\n\n' + ('substantive finding and evidence. ' * 60)
        self.receipt_line = f'REVIEW_ROUND_RECEIPT: {self.token}'
        self.out = self.root / 'review.md'
        self.out.write_text(self.body + '\n' + self.receipt_line + '\n')
        os.utime(self.out, (self.now - 30, self.now - 30))
        self.completion = self.root / 'rc'
        self.completion.write_text('0\n')
        self.record = {'token': self.token, 'created_at': self.now - 60,
                       'out_file': str(self.out), 'completion_file': str(self.completion)}
        self.posted = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(self.now))

    def comment(self, body):
        return {'id': 10, 'body': body, 'created_at': self.posted}

    def test_untagged_pm_copy_is_its_own_round_even_when_text_matches(self):
        for body in (self.body, self.body[:1000] + '\n\n(PM note)'):
            receipts = cap.read_receipts('12b', [[self.comment(body)]])
            self.assertEqual(receipts, {'10': None})
            # The completed review keeps its reservation and the untagged copy is a second round.
            self.assertEqual(cap.round_counts('12b', receipts, [self.record], self.now), (2, 1, 1))

    def test_original_receipt_line_from_the_out_file_pairs_the_copy(self):
        lines = self.out.read_text().splitlines()
        self.assertEqual(cap.TOKEN.findall(self.out.read_text()), [self.token])
        self.assertIn(self.receipt_line, lines)
        copy = self.comment(self.body[:1000] + '\n\n' + self.receipt_line)
        receipts = cap.read_receipts('12b', [[copy]])
        self.assertEqual(receipts, {'10': self.token})
        self.assertEqual(cap.round_counts('12b', receipts, [self.record], self.now), (1, 1, 1))

    def test_receipts_pair_mid_line(self):
        line = f'REVIEW_ROUND_RECEIPT: {self.token}'
        first = f'PM 12b: PASS at {self.head}.'
        cases = [
            (first + '\n' + line, {'10': self.token}),  # whole-line receipt pairs
            (first + ' ' + line, {'10': self.token}),  # mid-line receipt pairs
            (first + ' ' + line + ' trailing text', {'10': self.token}),  # trailing text pairs
            (first + '\n' + line + f'\nREVIEW_ROUND_RECEIPT: {"b" * 32}', {'10': None}),  # two tokens unpaired
            ('note quoting REVIEW_ROUND_RECEIPT: ' + self.token + '\nbody', {}),  # non-verdict adds no round
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(cap.read_receipts('12b', [[self.comment(body)]]), expected)
        self.assertEqual(cap.round_counts('12b', cap.read_receipts('12b', [[self.comment(first + ' ' + line)]]), [self.record], self.now), (1, 1, 1))

    def test_two_different_receipt_lines_pair_nothing(self):
        both = self.comment(self.body + f'\n{self.receipt_line}\nREVIEW_ROUND_RECEIPT: {"b" * 32}')
        self.assertEqual(cap.read_receipts('12b', [[both]]), {'10': None})

    def test_fresh_history_replaces_a_cached_text_pairing(self):
        cached = {'10': self.token}  # a ledger row written before text pairing was removed
        fresh = cap.read_receipts('12b', [[self.comment(self.body)]])
        self.assertEqual(cap.merge_receipts(cached, fresh), {'10': None})

    def test_each_completed_refusal_releases_only_its_own_no_verdict_run(self):
        other = {**self.record, 'token': 'b' * 32, 'completion_file': str(self.root / 'other-rc')}
        self.out.write_text('capacity refused\n')
        os.utime(self.out, (self.now, self.now))
        for rc in (73, 74, 75):
            self.completion.write_text(f'{rc}\n')
            self.assertEqual(cap.split_reservations('12b', {}, [self.record, other], self.now),
                             ({'b' * 32}, {self.token}))
        self.completion.write_text('1\n')  # a recent out file with any other exit may still belong to a live lane
        self.assertEqual(cap.split_reservations('12b', {}, [self.record], self.now), ({self.token}, set()))
        self.completion.write_text('75\n')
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
        tagged = self.comment(self.body + f'\nREVIEW_ROUND_RECEIPT: {"c" * 32}')
        self.assertEqual(cap.read_receipts('12b', [[tagged]]), {'10': 'c' * 32})
        qa = {'id': 11, 'body': 'QA: REVISE', 'created_at': self.posted}
        self.assertEqual(cap.read_receipts('qa', [[qa]]), {'11': None})


if __name__ == '__main__':
    unittest.main()

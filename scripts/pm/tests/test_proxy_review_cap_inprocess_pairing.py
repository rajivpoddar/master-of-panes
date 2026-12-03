#!/usr/bin/env python3
"""Review-cap regression: an in-process 12b review counts once, and a one-line carry-forward is not a review.

PM 3 Dec: #15662 counted 2 rounds for one REVISE and #15653 counted 4 for two reviews. An in-process `reserve` stored a
reservation whose token the PM's verdict never carried, and a one-line "PASS at <sha> (carries ...)" counted as a third
review. Pairing stays explicit: token line, or a validated `pair` naming both ids (CTO ruling on #15492).
"""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[3]
HELPER = ROOT / 'scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py'
spec = importlib.util.spec_from_file_location('review_cap_inprocess_pairing_test', HELPER)
cap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cap)

HEAD = '5f3126a94d4a7ac28dec3bbd8774af247b005e64'
TOKEN_A = 'a' * 32
TOKEN_B = 'b' * 32


def comment(cid, body, assoc='MEMBER'):
    return {'id': cid, 'body': body, 'author_association': assoc}


class InProcessReservationTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute('CREATE TABLE rounds (pr INTEGER, stage TEXT, receipts TEXT, reservations TEXT, PRIMARY KEY(pr, stage))')

    def seed(self, reservations, receipts=None, pr=1, stage='12b'):
        self.conn.execute('INSERT OR REPLACE INTO rounds VALUES (?, ?, ?, ?)',
                          (pr, stage, json.dumps(receipts or {}), json.dumps(reservations)))

    def pair(self, token, cid, pages, pr=1):
        return cap.pair_in_ledger(self.conn, '12b', pr, token, cid, pages, self.now)

    def stored(self, pr=1):
        row = self.conn.execute('SELECT receipts, reservations FROM rounds WHERE pr=? AND stage=?', (pr, '12b')).fetchone()
        return json.loads(row[0]), json.loads(row[1])

    def test_reserve_marks_only_the_in_process_path(self):
        inproc = cap.new_reservation(TOKEN_A, {'PROXY_REVIEW_CAP_INPROCESS': '1'}, self.now)
        self.assertTrue(inproc['inprocess'])
        launcher = cap.new_reservation(TOKEN_A, {'PROXY_REVIEW_CAP_INPROCESS': '1', 'PROXY_REVIEW_CAP_CALLER': 'proxy-agent',
                                                 'PROXY_REVIEW_CAP_PID': '42'}, self.now)
        self.assertNotIn('inprocess', launcher)
        self.assertNotIn('inprocess', cap.new_reservation(TOKEN_A, {}, self.now))

    def test_unpaired_in_process_verdict_is_two_rounds_as_before(self):
        receipts = cap.read_receipts('12b', [[comment(7, f'PM 12b: REVISE at {HEAD}\n\nbody')]])
        self.assertEqual(cap.round_counts('12b', receipts, [{'token': TOKEN_A, 'created_at': self.now}], self.now), (2, 1, 1))

    def test_pair_makes_the_reservation_and_its_verdict_one_round(self):
        pages = [[comment(7, f'PM 12b: REVISE at {HEAD}\n\nbody')]]
        self.seed([{'token': TOKEN_A, 'created_at': self.now, 'inprocess': True}])
        rc, note = self.pair(TOKEN_A, '7', pages)
        self.assertEqual(rc, 0, note)
        self.assertIn('revise_rounds=1', note)
        receipts, reservations = self.stored()
        self.assertEqual(reservations[0]['paired_comment'], '7')
        # The stored receipts stay the plain GitHub view: pairing is applied at counting time.
        self.assertEqual(receipts, {'7': None})
        self.assertEqual(cap.round_counts('12b', receipts, reservations, self.now), (1, 1, 1))

    def test_pair_converts_a_legacy_bare_token_and_never_pairs_by_similarity(self):
        pages = [[comment(7, f'PM 12b: REVISE at {HEAD}\n\nbody'), comment(8, f'PM 12b: REVISE at {HEAD}\n\nbody')]]
        self.seed([TOKEN_A])
        self.assertEqual(self.pair(TOKEN_A, '7', pages)[0], 0)
        _, reservations = self.stored()
        receipts = cap.read_receipts('12b', pages)
        # Comment 8 has identical text and head but is not the named comment: it is its own round.
        self.assertEqual(cap.round_counts('12b', receipts, reservations, self.now), (2, 2, 1))

    def test_a_two_review_pr_counts_two_and_a_third_review_is_refused(self):
        pages = [[comment(7, f'PM 12b: REQUEST_CHANGES at {HEAD}\n\nbody\nREVIEW_ROUND_RECEIPT: {TOKEN_A}'),
                  comment(8, f'PM 12b: PASS at {HEAD}\n\nbody'),
                  comment(9, f'PM 12b: PASS at {"c" * 40} (carries round-2 PASS at {HEAD[:8]}; delta = main merge)')]]
        self.seed([{'token': TOKEN_A, 'created_at': self.now}, {'token': TOKEN_B, 'created_at': self.now, 'inprocess': True}])
        receipts = cap.read_receipts('12b', pages)
        self.assertEqual(sorted(receipts), ['8'])  # the carry line is not a verdict; REQUEST_CHANGES keeps counting via its reservation
        self.assertEqual(self.pair(TOKEN_B, '8', pages)[0], 0)
        _, reservations = self.stored()
        self.assertEqual(cap.round_counts('12b', receipts, reservations, self.now)[0], 2)

    def test_refusals(self):
        verdict = comment(7, f'PM 12b: REVISE at {HEAD}\n\nbody')
        pages = [[verdict, comment(8, f'PM 12b: REVISE at {HEAD}\nREVIEW_ROUND_RECEIPT: {TOKEN_B}'),
                  comment(9, 'just a note'), comment(10, f'PM 12b: REVISE at {HEAD}', assoc='NONE'),
                  comment(11, f'PM 12b: PASS at {HEAD} (carries round 1)')]]
        self.seed([{'token': TOKEN_A, 'created_at': self.now}])
        cases = [('12b_only', ('qa',), None), ('token_or_comment_id_malformed', (TOKEN_A[:5], '7'), None),
                 ('comment_not_found', (TOKEN_A, '99'), None), ('comment_is_not_a_12b_verdict', (TOKEN_A, '9'), None),
                 ('comment_is_not_a_12b_verdict', (TOKEN_A, '11'), None),
                 ('comment_carries_its_own_receipt', (TOKEN_A, '8'), None),
                 ('comment_author_not_trusted', (TOKEN_A, '10'), None), ('reservation_not_found', (TOKEN_B, '7'), None)]
        for reason, args, _ in cases:
            if args[0] == 'qa':
                rc, note = cap.pair_in_ledger(self.conn, 'qa', 1, TOKEN_A, '7', pages, self.now)
            else:
                rc, note = self.pair(*args, pages)
            self.assertEqual((rc, f'reason={reason}' in note), (76, True), note)
        self.assertEqual(self.stored()[1], [{'token': TOKEN_A, 'created_at': self.now}])  # nothing was written
        self.assertEqual(self.pair(TOKEN_A, '7', pages)[0], 0)
        self.assertIn('already_paired', self.pair(TOKEN_A, '7', pages)[1])
        self.seed([{'token': TOKEN_A, 'created_at': self.now, 'paired_comment': '7'}, {'token': TOKEN_B, 'created_at': self.now}])
        self.assertIn('already_paired', self.pair(TOKEN_B, '7', pages)[1])

    def test_a_posted_token_cannot_be_paired_again(self):
        pages = [[comment(7, f'PM 12b: REVISE at {HEAD}\nREVIEW_ROUND_RECEIPT: {TOKEN_A}'), comment(8, f'PM 12b: PASS at {HEAD}')]]
        self.seed([{'token': TOKEN_A, 'created_at': self.now}])
        self.assertIn('reservation_already_posted', self.pair(TOKEN_A, '8', pages)[1])

    def test_deleting_the_paired_comment_keeps_the_round_counted(self):
        pages = [[comment(7, f'PM 12b: REVISE at {HEAD}\n\nbody')]]
        self.seed([{'token': TOKEN_A, 'created_at': self.now}])
        self.assertEqual(self.pair(TOKEN_A, '7', pages)[0], 0)
        _, reservations = self.stored()
        self.assertEqual(cap.round_counts('12b', {}, reservations, self.now), (1, 0, 1))

    def test_a_paired_all_other_verdict_frees_its_reservation(self):
        body = f'PM 12b: REVISE at {HEAD}\n\nFindings:\n- [other] nit'
        pages = [[comment(7, body)]]
        self.seed([{'token': TOKEN_A, 'created_at': self.now}])
        self.assertEqual(self.pair(TOKEN_A, '7', pages)[0], 0)
        receipts = cap.read_receipts('12b', pages)
        self.assertEqual(list(receipts), ['other:7'])
        self.assertEqual(cap.round_counts('12b', receipts, self.stored()[1], self.now)[0], 0)

    def test_carry_line_needs_pass_and_no_receipt(self):
        carry = f'PM 12b: PASS at {HEAD} (carries round-2 PASS at 239d2b28)'
        self.assertEqual(cap.read_receipts('12b', [[comment(1, carry)]]), {})
        self.assertEqual(cap.read_receipts('12b', [[comment(1, carry + f'\nREVIEW_ROUND_RECEIPT: {TOKEN_A}')]]), {'1': TOKEN_A})
        self.assertEqual(cap.read_receipts('12b', [[comment(1, f'PM 12b: REVISE at {HEAD} (carries round-2 PASS)')]]), {'1': None})
        self.assertEqual(cap.read_receipts('12b', [[comment(1, f'PM 12b: PASS at {HEAD}\n\nreal review')]]), {'1': None})


class CliTests(unittest.TestCase):
    """End to end through the helper's CLI with a fake gh: reserve (in-process) -> double count -> pair -> counted once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / 'home'
        (self.home / '.claude/state').mkdir(parents=True)
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.comments = root / 'comments.json'
        gh = self.bin / 'gh'
        gh.write_text(f"#!/bin/sh\nexec /bin/cat '{self.comments}'\n")
        gh.chmod(0o755)
        self.brief = root / 'brief'
        self.brief.write_text('PR: 321\n')
        self.set_comments([[]])

    def set_comments(self, pages):
        self.comments.write_text(json.dumps(pages))

    def run_helper(self, mode, *flags, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith('PROXY_REVIEW_CAP_')}
        env.update(HOME=str(self.home), PATH=f"{self.bin}:{env.get('PATH', '')}", **extra)
        return subprocess.run([sys.executable, '-I', str(HELPER), mode, 'pm-admission-reviewer', str(self.brief), *flags],
                              env=env, capture_output=True, text=True, timeout=30)

    def test_in_process_reserve_prints_the_receipt_line_and_pair_makes_it_one_round(self):
        reserved = self.run_helper('reserve', PROXY_REVIEW_CAP_INPROCESS='1')
        self.assertEqual(reserved.returncode, 0, reserved.stderr)
        token = reserved.stdout.strip()
        self.assertRegex(token, r'^[0-9a-f]{32}$')
        self.assertIn(f'REVIEW_ROUND_RECEIPT: {token}', reserved.stderr)
        self.assertIn('IN_PROCESS_RECEIPT', reserved.stderr)

        self.set_comments([[comment(77, f'PM 12b: REVISE at {HEAD}\n\nfinding')]])
        before = self.run_helper('check')
        self.assertIn('revise_rounds=2 receipts=1 reservations=1', before.stderr)
        paired = self.run_helper('pair', token, '77')
        self.assertEqual(paired.returncode, 0, paired.stderr)
        self.assertIn('PAIRED stage=12b pr=321', paired.stderr)
        after = self.run_helper('check')
        self.assertIn('revise_rounds=1 receipts=1 reservations=1', after.stderr)
        self.assertEqual(self.run_helper('pair', token, '77').returncode, 76)  # not twice

    def test_launcher_reserve_prints_no_receipt_hint_and_has_no_in_process_mark(self):
        reserved = self.run_helper('reserve', PROXY_REVIEW_CAP_CALLER='proxy-agent')
        self.assertEqual(reserved.returncode, 0, reserved.stderr)
        self.assertNotIn('IN_PROCESS_RECEIPT', reserved.stderr)
        with sqlite3.connect(self.home / '.claude/state/proxy-review-cap.sqlite3') as conn:
            row = conn.execute("SELECT reservations FROM rounds WHERE pr=321 AND stage='12b'").fetchone()
        self.assertNotIn('inprocess', json.loads(row[0])[0])

    def test_pair_without_both_ids_is_refused_and_writes_nothing(self):
        result = self.run_helper('pair', 'a' * 32)
        self.assertEqual(result.returncode, 76)
        self.assertIn('PAIR_REFUSED', result.stderr)
        self.assertFalse((self.home / '.claude/state/proxy-review-cap.sqlite3').exists())


if __name__ == '__main__':
    unittest.main()

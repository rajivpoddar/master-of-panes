#!/usr/bin/env python3
"""proxy-review-cap.py: a 12b launch that died before any verdict stops counting as a review round.

Phantom rounds on #15486 and #15389 (1 Dec): two reviewer lanes were killed before posting anything, and the PRs hit
REVIEW_CAP_2 with zero reviews. Only a new-format reservation proven abandoned is released; a legacy bare-uuid row has no
age, pid or out file and always keeps counting; a reservation any receipt carries is a posted review and always counts.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).parents[3]
HELPER = ROOT / "scripts/pm/shared-assets/claude/scripts/proxy-review-cap.py"
CALLER_ENV = "PROXY_REVIEW_CAP_CALLER"
TOKEN_A = "a" * 32
TOKEN_B = "b" * 32
HOUR = 3600


def load_helper():
    spec = importlib.util.spec_from_file_location("proxy_review_cap_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


class AbandonedReservationTests(unittest.TestCase):
    def setUp(self):
        self.cap = load_helper()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.now = 1_800_000_000.0  # injected clock: file mtimes below are set relative to it
        self.dead = dead_pid()

    def out_file(self, name, text, age_s):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        stamp = self.now - age_s
        os.utime(path, (stamp, stamp))
        return str(path)

    def record(self, token, age_s, pid=None, out_file=None):
        entry = {"token": token, "created_at": self.now - age_s}
        if pid is not None:
            entry["pid"] = pid
        if out_file is not None:
            entry["out_file"] = out_file
        if pid == self.dead and out_file is not None:
            completion = self.dir / f"{token}.rc"
            completion.write_text("1\n")
            entry["completion_file"] = str(completion)
        return entry

    def split(self, reservations, receipts=None, stage="12b"):
        counted, released = self.cap.split_reservations(stage, receipts or {}, reservations, self.now)
        return sorted(counted), sorted(released)

    def test_legacy_bare_uuid_rows_always_keep_counting(self):
        self.assertEqual(self.split([TOKEN_A, TOKEN_B]), ([TOKEN_A, TOKEN_B], []))
        self.assertEqual(self.cap.round_counts("12b", {}, [TOKEN_A, TOKEN_B], self.now), (2, 0, 2))

    def test_dead_launcher_with_no_out_file_is_abandoned(self):
        missing = str(self.dir / "never-written.md")
        entry = self.record(TOKEN_A, 120, pid=self.dead, out_file=missing)
        self.assertEqual(self.split([entry]), ([], [TOKEN_A]))

    def test_two_dead_launches_and_no_receipts_leave_the_cap_open(self):
        entries = [self.record(token, 600, pid=self.dead, out_file=str(self.dir / f"{token}.md"))
                   for token in (TOKEN_A, TOKEN_B)]
        self.assertEqual(self.cap.round_counts("12b", {}, entries, self.now), (0, 0, 0))

    def test_dead_launcher_with_a_quiet_out_file_and_no_verdict_is_abandoned(self):
        out = self.out_file("lane.md", "starting\nSpark unreachable\n", age_s=HOUR)
        self.assertEqual(self.split([self.record(TOKEN_A, 2 * HOUR, pid=self.dead, out_file=out)]), ([], [TOKEN_A]))

    def test_live_launcher_keeps_counting_so_no_parallel_duplicate_starts(self):
        out = self.out_file("lane.md", "working\n", age_s=HOUR)
        entry = self.record(TOKEN_A, 2 * HOUR, pid=os.getpid(), out_file=out)
        self.assertEqual(self.split([entry]), ([TOKEN_A], []))

    def test_live_or_unconfirmed_runner_remains_counted_past_six_hours(self):
        out = self.out_file("lane.md", "working\n", age_s=HOUR)
        for pid in (None, self.dead, os.getpid()):
            entry = {"token": TOKEN_A, "created_at": self.now - 7 * HOUR, "pid": pid, "out_file": out}
            self.assertEqual(self.split([entry]), ([TOKEN_A], []))

    def test_a_verdict_in_the_out_file_keeps_the_round_even_with_the_lane_gone(self):
        for marker in ("PM 12b: REVISE at abcdef1\nbehavior: finding\n", "PM 12b delta: PASS at abcdef1\n",
                       f"REVIEW_ROUND_RECEIPT: {TOKEN_A}\n"):
            out = self.out_file("lane.md", f"review done\n{marker}", age_s=HOUR)
            entry = self.record(TOKEN_A, 2 * HOUR, pid=self.dead, out_file=out)
            self.assertEqual(self.split([entry]), ([TOKEN_A], []), marker)

    def test_the_token_itself_in_the_out_file_keeps_the_round(self):
        out = self.out_file("lane.md", f"receipt {TOKEN_A} noted\n", age_s=HOUR)
        entry = self.record(TOKEN_A, 2 * HOUR, pid=self.dead, out_file=out)
        self.assertEqual(self.split([entry]), ([TOKEN_A], []))

    def test_a_verdict_keeps_the_round_past_the_age_limit_too(self):
        out = self.out_file("lane.md", "PM 12b: PASS at abcdef1\n", age_s=8 * HOUR)
        entry = self.record(TOKEN_A, 8 * HOUR, pid=self.dead, out_file=out)
        self.assertEqual(self.split([entry]), ([TOKEN_A], []))

    def test_an_out_file_written_in_the_last_fifteen_minutes_keeps_the_round(self):
        out = self.out_file("lane.md", "still writing\n", age_s=60)
        self.assertEqual(self.split([self.record(TOKEN_A, 2 * HOUR, pid=self.dead, out_file=out)]), ([TOKEN_A], []))

    def test_an_unreadable_out_file_keeps_the_round(self):
        unreadable = self.dir / "a-directory"
        unreadable.mkdir()
        os.utime(unreadable, (self.now - HOUR, self.now - HOUR))
        entry = self.record(TOKEN_A, 2 * HOUR, pid=self.dead, out_file=str(unreadable))
        self.assertEqual(self.split([entry]), ([TOKEN_A], []))

    def test_an_oversized_out_file_is_not_scanned_and_keeps_the_round(self):
        out = self.out_file("lane.md", "x\n", age_s=HOUR)
        self.cap.OUT_SCAN_MAX_BYTES = 1
        entry = self.record(TOKEN_A, 2 * HOUR, pid=self.dead, out_file=out)
        self.assertEqual(self.split([entry]), ([TOKEN_A], []))

    def test_in_process_record_with_no_out_file_is_not_released_by_age(self):
        self.assertEqual(self.split([self.record(TOKEN_A, 5 * HOUR)]), ([TOKEN_A], []))
        self.assertEqual(self.split([self.record(TOKEN_A, 7 * HOUR)]), ([TOKEN_A], []))

    def test_a_reservation_with_a_posted_receipt_always_counts_once(self):
        entry = self.record(TOKEN_A, 9 * HOUR, pid=self.dead, out_file=str(self.dir / "gone.md"))
        receipts = {"101": TOKEN_A}
        self.assertEqual(self.split([entry], receipts), ([TOKEN_A], []))
        self.assertEqual(self.cap.round_counts("12b", receipts, [entry], self.now), (1, 1, 1))

    def test_a_receipt_for_a_released_token_still_counts_as_its_own_round(self):
        entry = self.record(TOKEN_A, 9 * HOUR, pid=self.dead, out_file=str(self.dir / "gone.md"))
        self.assertEqual(self.cap.round_counts("12b", {}, [entry], self.now)[0], 0)
        # The verdict is posted later: the stored reservation row is still there, and the receipt now pairs with it.
        self.assertEqual(self.cap.round_counts("12b", {"101": TOKEN_A}, [entry], self.now)[0], 1)

    def test_two_receipts_still_cap_and_a_dead_launch_adds_nothing(self):
        entry = self.record(TOKEN_B, 600, pid=self.dead, out_file=str(self.dir / "gone.md"))
        receipts = {"101": None, "102": None}
        self.assertEqual(self.cap.round_counts("12b", receipts, [entry], self.now), (2, 2, 0))

    def test_waived_verdict_still_frees_its_reservation(self):
        entry = self.record(TOKEN_A, 60, pid=os.getpid())
        receipts = {self.cap.WAIVED + "101": TOKEN_A}
        self.assertEqual(self.split([entry], receipts), ([], []))

    def test_qa_stage_counts_are_unchanged(self):
        entry = self.record(TOKEN_A, 600, pid=self.dead, out_file=str(self.dir / "gone.md"))
        self.assertEqual(self.cap.round_counts("qa", {}, [entry], self.now), (0, 0, 1))
        self.assertEqual(self.split([entry], stage="qa"), ([TOKEN_A], []))

    def test_malformed_reservation_row_fails_closed(self):
        for bad in ({"created_at": 1}, 7, None, ["x"]):
            with self.assertRaises(ValueError):
                self.cap.reservation_token(bad)

    def test_new_reservation_reads_the_launcher_environment(self):
        entry = self.cap.new_reservation(TOKEN_A, {"PROXY_REVIEW_CAP_PID": "4242", "PROXY_REVIEW_CAP_OUT": "/tmp/x.md"}, 5.0)
        self.assertEqual(entry, {"token": TOKEN_A, "created_at": 5.0, "pid": 4242, "out_file": "/tmp/x.md"})
        self.assertEqual(self.cap.new_reservation(TOKEN_A, {}, 5.0), {"token": TOKEN_A, "created_at": 5.0})
        ignored = self.cap.new_reservation(TOKEN_A, {"PROXY_REVIEW_CAP_PID": "-1", "PROXY_REVIEW_CAP_OUT": "relative.md"}, 5.0)
        self.assertEqual(ignored, {"token": TOKEN_A, "created_at": 5.0})

    def test_pid_alive(self):
        self.assertIs(self.cap.pid_alive(os.getpid()), True)
        self.assertIs(self.cap.pid_alive(self.dead), False)
        for unknown in (None, 0, -3, "12"):
            self.assertIsNone(self.cap.pid_alive(unknown))


class AbandonedReservationCliTests(unittest.TestCase):
    """The real helper against a seeded ledger: what the launcher and PM see on stderr."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.home = base / "home"
        (self.home / ".claude/state").mkdir(parents=True)
        self.bin = base / "bin"
        self.bin.mkdir()
        self.comments = base / "comments.json"
        self.set_comments([[]])
        gh = self.bin / "gh"
        gh.write_text(f"#!/bin/sh\nexec /bin/cat '{self.comments}'\n")
        gh.chmod(0o755)
        self.brief = base / "brief"
        self.brief.write_text("PR: 15486\n")
        self.db = self.home / ".claude/state/proxy-review-cap.sqlite3"
        self.dead = dead_pid()

    def set_comments(self, pages):
        self.comments.write_text(json.dumps(pages))

    def seed(self, reservations):
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS rounds (pr INTEGER, stage TEXT, receipts TEXT, reservations TEXT, "
                         "PRIMARY KEY(pr, stage))")
            conn.execute("INSERT OR REPLACE INTO rounds VALUES (15486, '12b', '{}', ?)", (json.dumps(reservations),))

    def dead_record(self, token):
        completion = self.home / f"{token}.rc"
        completion.write_text("1\n")
        return {"token": token, "created_at": time.time() - HOUR, "pid": self.dead,
                "out_file": str(self.home / f"{token}.md"), "completion_file": str(completion)}

    def run_helper(self, mode, **extra):
        env = {k: v for k, v in os.environ.items() if k != CALLER_ENV}
        env.update(HOME=str(self.home), PATH=f"{self.bin}:{env.get('PATH', '')}", **extra)
        return subprocess.run([sys.executable, "-I", str(HELPER), mode, "pm-admission-reviewer", str(self.brief)],
                              env=env, capture_output=True, text=True, timeout=30)

    def test_check_prints_cap_ok_when_both_reservations_are_dead_launches(self):
        self.seed([self.dead_record(TOKEN_A), self.dead_record(TOKEN_B)])
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REVIEW_CAP_OK stage=12b pr=15486 revise_rounds=0 receipts=0 reservations=0 released=2 round=1",
                      result.stderr)

    def test_reserve_after_release_stores_the_new_record_and_keeps_the_released_rows(self):
        self.seed([self.dead_record(TOKEN_A), self.dead_record(TOKEN_B)])
        result = self.run_helper("reserve", **{CALLER_ENV: "proxy-agent", "PROXY_REVIEW_CAP_PID": str(os.getpid()),
                                               "PROXY_REVIEW_CAP_OUT": str(self.home / "new.md")})
        self.assertEqual(result.returncode, 0, result.stderr)
        with sqlite3.connect(self.db) as conn:
            stored = json.loads(conn.execute("SELECT reservations FROM rounds WHERE pr=15486 AND stage='12b'").fetchone()[0])
        self.assertEqual([row["token"] for row in stored], [TOKEN_A, TOKEN_B, result.stdout.strip()])
        self.assertEqual(stored[2]["pid"], os.getpid())

    def test_older_head_receipt_pairs_once_with_its_scratch_ledger_reservation(self):
        self.seed([TOKEN_A])
        self.set_comments([[{"id": 1, "body": f"PM 12b: REVISE at abcdef1\nREVIEW_ROUND_RECEIPT: {TOKEN_A}"}]])
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("revise_rounds=1 receipts=1 reservations=1", result.stderr)

    def test_legacy_bare_rows_still_cap_the_pr(self):
        self.seed([TOKEN_A, TOKEN_B])
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("REVIEW_CAP_2 stage=12b pr=15486 revise_rounds=2 receipts=0 reservations=2", result.stderr)
        self.assertNotIn("released=", result.stderr)

    def test_live_launcher_blocks_a_duplicate_and_two_posted_receipts_cap(self):
        live = {"token": TOKEN_A, "created_at": time.time() - HOUR, "pid": os.getpid(), "out_file": str(self.home / "a.md")}
        self.seed([live, {**live, "token": TOKEN_B, "out_file": str(self.home / "b.md")}])
        self.assertEqual(self.run_helper("check").returncode, 76)
        self.seed([self.dead_record(TOKEN_A)])
        verdict = "PM 12b: REVISE at abcdef1\nbehavior: finding"
        self.set_comments([[{"id": 1, "body": verdict}, {"id": 2, "body": verdict}]])
        result = self.run_helper("check")
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("REVIEW_CAP_2 stage=12b pr=15486 revise_rounds=2 receipts=2 reservations=0 released=1", result.stderr)


if __name__ == "__main__":
    unittest.main()

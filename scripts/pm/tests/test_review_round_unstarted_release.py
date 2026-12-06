"""A 12b launch refused before its reviewer ran must not count as a review round (proxy-12b-15991, receipt 7a5802cf...).

Chain under test: segment admission refused -> the worker leaves no runtime-handoff -> the launcher releases the exact
reservation through proxy-review-cap.py's own `release` path -> the next launch no longer counts it. A round that really
forked a segment keeps its runtime-handoff, so it keeps counting.
"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
V2 = PM / 'proxy-launcher-v2'
CAP = PM / 'shared-assets/claude/scripts/proxy-review-cap.py'
sys.path.insert(0, str(V2))
import proxy_worker  # noqa: E402


def make_lane(tmp_path, monkeypatch):
    jobdir = tmp_path / 'job'
    jobdir.mkdir()
    (tmp_path / 'brief.md').write_text('PR: 15991\n')
    job = {'out': str(tmp_path / 'o.md'), 'jsonl': str(tmp_path / 'o.jsonl'), 'log': str(tmp_path / 'o.log'), 'env': {},
           'original_brief': str(tmp_path / 'brief.md'), 'name': 'proxy-12b-15991', 'token': 'tok', 'model': 'inkling-2-mini',
           'type': 'pm-admission-reviewer', 'dir': str(jobdir), 'cwd': str(tmp_path)}
    lane = proxy_worker.Lane(job, jobdir / 'job.json')
    monkeypatch.setattr(lane, 'record_usage', lambda *a, **k: None)
    lane.survivors = [(1, 'x')]  # finish() stops right after the runtime-handoff step; no stop helper, no drain
    return lane, jobdir


def test_refused_segment_leaves_no_runtime_handoff(tmp_path, monkeypatch):
    lane, jobdir = make_lane(tmp_path, monkeypatch)
    monkeypatch.setattr(proxy_worker.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=75))
    assert lane.segment(['claude'], tmp_path / 'p', tmp_path / 't', tmp_path / 'e', subprocess.DEVNULL) == (75, 0)
    assert lane.stop_reason == 'capacity-stop'
    lane.finish(75)  # the fake survivor makes finish() stop at custody; only the handoff step matters here
    assert not (jobdir / 'runtime-handoff').exists()


def test_forked_segment_keeps_runtime_handoff_so_the_round_counts(tmp_path, monkeypatch):
    lane, jobdir = make_lane(tmp_path, monkeypatch)
    (tmp_path / 'p').write_text('prompt')

    class Proc:
        pid = 4242
        stdout = SimpleNamespace(close=lambda: None)
        stdin = None

        def __init__(self, *a, **k):
            pass

        def wait(self):
            return 0

    monkeypatch.setattr(proxy_worker.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=0, stdout=''))
    monkeypatch.setattr(proxy_worker.subprocess, 'Popen', Proc)
    lane.segment(['claude'], tmp_path / 'p', tmp_path / 't', tmp_path / 'e', subprocess.DEVNULL)
    assert (jobdir / 'runtime-handoff').exists()
    assert lane._segment_forked is True
    lane.finish(0)
    assert (jobdir / 'runtime-handoff').exists()


@pytest.fixture
def ledger(tmp_path):
    home = tmp_path / 'home'
    (home / '.claude/state').mkdir(parents=True)
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    gh = bindir / 'gh'
    gh.write_text('#!/bin/sh\necho "[[]]"\n')
    gh.chmod(0o755)
    brief = tmp_path / 'brief.md'
    brief.write_text('PR: 15991\n')
    env = {**os.environ, 'HOME': str(home), 'PATH': f'{bindir}:{os.environ["PATH"]}', 'PROXY_REVIEW_CAP_CALLER': 'proxy-agent'}
    env.pop('PROXY_AGENT_REVIEW_CAP_OVERRIDE', None)

    def cap(mode, *flags):
        done = subprocess.run([sys.executable, '-I', str(CAP), mode, 'pm-admission-reviewer', str(brief), *flags],
                              env=env, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout.strip(), done.stderr

    return cap, home / '.claude/state/proxy-review-cap.sqlite3'


def test_released_reservation_no_longer_counts_but_other_launches_do(ledger):
    cap, db = ledger
    rc, refused, _ = cap('reserve')
    assert rc == 0 and len(refused) == 32
    rc, _out, err = cap('check')
    assert rc == 0 and 'reservations=1 round=2' in err  # the phantom the next launch used to read
    live = cap('reserve')[1]
    assert cap('release', refused)[0] == 0  # the launcher's release for the refused launch only
    rc, _out, err = cap('check')
    assert rc == 0 and 'revise_rounds=1 receipts=0 reservations=1 round=2' in err
    with sqlite3.connect(db) as conn:
        tokens = [r['token'] for r in json.loads(conn.execute('SELECT reservations FROM rounds').fetchone()[0])]
    assert tokens == [live]  # the live round's reservation is untouched
    assert cap('release', refused)[0] == 0  # a repeat release is a no-op, never an error
    assert cap('reserve')[0] == 0  # a second real round fits: 1 live + this one = cap 2
    assert cap('check')[0] == 76  # a completed round (live reservation kept) still counts against the cap


def test_release_refuses_a_malformed_token(ledger):
    cap, _db = ledger
    cap('reserve')
    assert cap('release', 'not-a-token')[0] == 76
    assert cap('release', '7a5802cf9dac4261a6a63a85c9f575e5')[0] == 0  # unknown but well-formed: nothing removed
    assert 'reservations=1' in cap('check')[2]

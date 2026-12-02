"""A host process with a non-UTF-8 command line must not break the V2 launcher's process-table reads (3 Dec 2026).

A lane's remote-test-box.sh ssh carried byte 0xc3 in its argv. `capture()` decoded `ps` output as strict UTF-8, so every
launch failed with PROXY_AGENT_FAILED reason=UnicodeDecodeError. These tests put a stub `ps` on PATH that prints such a row.
"""
import locale
import os
import sys
from collections import Counter
from pathlib import Path

import pytest

SCRIPT_DIR = Path(__file__).resolve().parents[1] / 'proxy-launcher-v2'
sys.path.insert(0, str(SCRIPT_DIR))
import proxy_launcher as launcher
import proxy_worker as worker
from proxy_pools import pool_of

LANE_MODEL = 'gpt-6.1-terra'
STRICT_UTF8 = locale.getpreferredencoding(False).lower().replace('-', '') == 'utf8'


def stub_ps(tmp_path, monkeypatch, script):
    stubs = tmp_path / 'bin'
    stubs.mkdir()
    ps = stubs / 'ps'
    ps.write_text('#!/bin/bash\n' + script + '\n')
    ps.chmod(0o700)
    monkeypatch.setenv('PATH', f'{stubs}:{os.environ["PATH"]}')


def test_live_pools_reads_a_process_table_holding_invalid_utf8(tmp_path, monkeypatch):
    stub_ps(tmp_path, monkeypatch, "printf '101 /sbin/launchd\\n"
            "202 ssh -o Foo=\\303( box remote-test-box.sh\\n"
            f"303 claude -p --name proxy-lane-a --model {LANE_MODEL}\\n'")
    counts = launcher.live_pools({'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs')})
    assert pool_of(LANE_MODEL) and counts == Counter([pool_of(LANE_MODEL)])


@pytest.mark.skipif(not STRICT_UTF8, reason='needs a UTF-8 locale to prove the default stays strict')
def test_capture_stays_strict_unless_the_caller_opts_in():
    emit = [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"\\xc3(")']
    with pytest.raises(UnicodeDecodeError):
        launcher.capture(emit)  # JSON/git/gh readers keep strict decoding
    assert launcher.capture(emit, errors='replace').stdout == '\ufffd('


def test_worker_group_members_reads_a_process_table_holding_invalid_utf8(tmp_path, monkeypatch):
    stub_ps(tmp_path, monkeypatch, "printf '4242 4242 S ssh -o Foo=\\303( box\\n4243 4242 S sleep 60\\n9 9 S other\\n'")
    lane = worker.Lane({'out': tmp_path / 'out', 'jsonl': tmp_path / 'j', 'log': tmp_path / 'l', 'env': {}}, tmp_path / 'job.json')
    members = lane._group_members({4242})
    assert [(pid, pgid) for pid, pgid, _cmd in members] == [(4242, 4242), (4243, 4242)]

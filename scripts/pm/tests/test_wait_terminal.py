"""Exercise wait-terminal.py, the bounded run-bound remote wait the proxy preamble points lanes at (CTO REVISE C0ALZJHGE49 thread 1796064277.101769,
ts 1796066624.241149). Every test runs the REAL helper as a subprocess against a receipt file; nothing is mocked.

  intermediate lines   an intermediate "rc=" / DONE / FAIL line, another run's TERMINAL line and a half-written receipt keep the wait going
  terminal receipt     the run's own complete TERMINAL line returns success and carries the run's rc (also for the wrapper the preamble prints)
  deadline             no terminal receipt in time exits non-zero (124) printing the run id and the last observed state
Run: uv run --with pytest python -m pytest -q -p no:cacheprovider scripts/pm/tests/test_wait_terminal.py
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / 'shared-assets'
HELPER = ASSETS / 'claude/scripts/wait-terminal.py'
LAUNCHER = ASSETS / 'claude/scripts/proxy-agent.sh'


def start(receipt, run_id='run-a', deadline='30', *extra):
    return subprocess.Popen([sys.executable, '-I', str(HELPER), run_id, str(receipt), '--deadline', deadline, '--poll', '0.05', *extra],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finish(proc, timeout=15):
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    return proc.returncode, out, err


def test_intermediate_rc_lines_other_runs_and_a_half_written_receipt_keep_the_wait_going(tmp_path):
    receipt = tmp_path / 'run.log'
    receipt.write_text('build step rc=0\nDONE: build\nFAIL: retrying shard 2\nTERMINAL run_id=run-b rc=0\nTERMINAL run_id=run-ab rc=0\n'
                       'TERMINAL run_id=run-a rc=0')  # the last line is still being written: no newline yet
    proc = start(receipt)
    time.sleep(0.6)
    assert proc.poll() is None  # nothing so far is a complete terminal line for run-a
    with receipt.open('a') as f:
        f.write('\n')
    rc, out, _ = finish(proc)
    assert rc == 0 and out == 'TERMINAL run_id=run-a rc=0\n'


def test_the_runs_own_terminal_receipt_returns_success_and_carries_the_run_rc(tmp_path):
    receipt = tmp_path / 'run.log'  # does not exist yet when the wait starts
    proc = start(receipt)
    time.sleep(0.3)
    assert proc.poll() is None
    receipt.write_text('remote output rc=0\nTERMINAL run_id=run-a rc=137\n')
    rc, out, _ = finish(proc)
    assert rc == 0 and out == 'TERMINAL run_id=run-a rc=137\n'


@pytest.mark.parametrize('written, state', [('shard 1 passed rc=0\nshard 2 running\n', 'shard 2 running'), (None, 'no output observed (receipt unreadable: No such file or directory)')])
def test_no_terminal_receipt_before_the_deadline_exits_nonzero_with_the_run_id_and_the_last_state(tmp_path, written, state):
    receipt = tmp_path / 'run.log'
    if written is not None:
        receipt.write_text(written)
    t0 = time.monotonic()
    rc, out, err = finish(start(receipt, 'run-a', '0.6'))
    assert rc == 124 and out == '' and 0.5 < time.monotonic() - t0 < 8
    assert 'run_id=run-a' in err and state in err and 'do NOT resubmit' in err


def test_the_wrapper_the_preamble_prints_writes_a_terminal_receipt_even_when_the_command_fails_or_is_killed(tmp_path):
    launcher = LAUNCHER.read_text()
    wrapper = '( <remote cmd> ; printf "TERMINAL run_id=%s rc=%s\\n" "$RUN_ID" "$?" ) > <log> 2>&1 &'
    assert wrapper in launcher  # the exact snippet lanes are told to run
    for command, expected_rc in (("sh -c 'echo rc=0; exit 5'", 5), ("sh -c 'kill -9 $$'", 137)):
        log = tmp_path / f'run-{expected_rc}.log'
        snippet = wrapper.replace('<remote cmd>', command).replace('<log>', '"$LOG"')
        subprocess.run(['bash', '-c', snippet], env={**os.environ, 'RUN_ID': 'run-w', 'LOG': str(log)}, check=True)
        rc, out, _ = finish(start(log, 'run-w'))
        assert rc == 0 and out == f'TERMINAL run_id=run-w rc={expected_rc}\n'


@pytest.mark.parametrize('args', [
    ['run-a', 'x.log'],  # no deadline: the wait must be bounded
    ['run-a', 'x.log', '--deadline', '0'],
    ['run-a', 'x.log', '--deadline', 'inf'],
    ['run-a', 'x.log', '--deadline', 'nan'],
    ['run-a', 'x.log', '--deadline', '999999'],
    ['run a', 'x.log', '--deadline', '5'],
])
def test_an_unbounded_or_malformed_wait_is_refused(args):
    done = subprocess.run([sys.executable, '-I', str(HELPER), *args], capture_output=True, text=True, timeout=15)
    assert done.returncode == 2 and done.stdout == ''

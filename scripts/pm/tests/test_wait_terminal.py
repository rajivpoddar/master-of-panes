"""Exercise wait-terminal.py, the bounded run-bound remote wait the proxy preamble points lanes at (CTO REVISE C0ALZJHGE49 thread 1796064277.101769,
ts 1796066624.241149, then ts 1796067796.857499). Every test runs the REAL helper as a subprocess against a receipt file; nothing is mocked. The wrapper and
the wait command are NOT retyped here: they are cut out of the preamble the REAL proxy-agent.sh hands a lane (a real launch with a fake claude that records
its stdin, via the harness in test_proxy_lane_launch_states.py), so the lane's exact text is what runs.

  receipt file         the run's receipt is its own fresh file, never the command log: a command that ends without a trailing newline still yields a clean
                       receipt line (success, with the run's rc), and an intermediate rc= / TERMINAL line the command prints into the log never ends the wait
  terminal receipt     only the run's own complete TERMINAL line returns success and carries the run's rc (also when the command fails or is killed)
  deadline             no terminal receipt in time exits 124 printing ONLY the run id and the receipt state (missing, incomplete or unreadable), never log or
                       receipt text (a dummy secret in the last log line, or in the receipt itself, must not reach the output)
Run: uv run --with pytest python -m pytest -q -p no:cacheprovider scripts/pm/tests/test_wait_terminal.py
"""
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / 'shared-assets'
HELPER = ASSETS / 'claude/scripts/wait-terminal.py'
sys.path.insert(0, str(ASSETS / 'claude/scripts/tests'))
from test_proxy_lane_launch_states import lab, launch  # noqa: E402,F401  the real-launcher harness; `lab` is its fixture

SECRET = 'AKIA_DUMMY_SECRET_123'
_RENDERED = {}


@pytest.fixture
def rendered(lab):
    """The wrapper and the wait command exactly as the real launcher renders them into a lane's preamble (one real launch, reused)."""
    if 'prompt' not in _RENDERED:
        done = launch(lab, 'proxy-test-wait-render', '--model', 'gpt-6.1-terra')
        assert done.returncode == 0, done.stderr
        _RENDERED['prompt'] = (lab[1] / 'prompt-seen.txt').read_text()
    prompt = _RENDERED['prompt']
    wrapper = re.search(r'\( \( <remote cmd> \) .*? \) &(?=  then wait with: )', prompt, re.S)
    wait = re.search(r'then wait with: (python3 ~/\.claude/scripts/wait-terminal\.py "\$RUN_ID" <dir>/\$RUN_ID\.receipt --deadline <seconds>) \(', prompt)
    assert wrapper and wait, prompt
    return prompt, wrapper.group(0), wait.group(1)


def run_wrapper(rendered, tmp_path, run_id, command):
    """Start the rendered wrapper around COMMAND in the background; return (log, receipt) paths."""
    _prompt, wrapper, _wait = rendered
    log, receipt = tmp_path / f'{run_id}.log', tmp_path / f'{run_id}.receipt'
    snippet = wrapper.replace('<remote cmd>', command).replace('<log>', '"$LOG"').replace('<dir>', '"$DIR"')
    subprocess.run(['bash', '-c', snippet], env={**os.environ, 'RUN_ID': run_id, 'LOG': str(log), 'DIR': str(tmp_path)}, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return log, receipt


def wait_rendered(rendered, tmp_path, run_id, deadline='30', timeout=20):
    """Run the rendered wait command (the real helper, a fast poll) and return (rc, stdout, stderr)."""
    _prompt, _wrapper, wait = rendered
    command = wait.replace('python3 ~/.claude/scripts/wait-terminal.py', f'python3 -I {shlex.quote(str(HELPER))}').replace('<dir>', '"$DIR"')
    command = command.replace('<seconds>', deadline) + ' --poll 0.05'
    done = subprocess.run(['bash', '-c', command], env={**os.environ, 'RUN_ID': run_id, 'DIR': str(tmp_path)}, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout, done.stderr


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


def test_the_preamble_tells_a_lane_to_report_only_the_run_id_and_receipt_state_never_log_text(rendered):
    prompt, wrapper, wait = rendered
    assert 'report ONLY the run id and the receipt state it printed (missing, incomplete, unreadable, STARTED, QUEUED, PREEMPTED, LEASED or RUNNING) to PM, never log text' in prompt
    assert 'do NOT resubmit the run' in prompt and 'last observed state' not in prompt and 'last state' not in prompt
    assert '> <dir>/$RUN_ID.receipt )' in wrapper and '> <log> 2>&1' in wrapper and 'a separate fresh file <dir>/$RUN_ID.receipt' in prompt
    assert 'until grep' not in prompt and '<log> --deadline' not in prompt  # the helper is pointed at the receipt file, never at the command log


@pytest.mark.parametrize('command, expected_rc, log_text', [
    ("printf progress", 0, 'progress'),  # no trailing newline: appended to the log this was "progressTERMINAL ...", which the parser rejected
    ("printf progress; exit 3", 3, 'progress'),
    ("sh -c 'printf partial; exit 5'", 5, 'partial'),
    ("sh -c 'printf killed; kill -9 $$'", 137, 'killed'),
])
def test_a_command_that_ends_without_a_trailing_newline_still_yields_a_clean_receipt_with_its_rc(rendered, tmp_path, command, expected_rc, log_text):
    log, receipt = run_wrapper(rendered, tmp_path, 'demo', command)
    rc, out, err = wait_rendered(rendered, tmp_path, 'demo')
    assert (rc, out) == (0, f'TERMINAL run_id=demo rc={expected_rc}\n'), err
    assert log.read_text() == log_text and receipt.read_text() == f'TERMINAL run_id=demo rc={expected_rc}\n'  # two files: the receipt never entered the log


def test_an_intermediate_rc_or_a_spoofed_terminal_line_in_the_command_output_never_ends_the_wait(rendered, tmp_path):
    t0 = time.monotonic()
    log, _receipt = run_wrapper(rendered, tmp_path, 'demo', "printf 'shard 1 rc=0\\nDONE: build\\nTERMINAL run_id=demo rc=0\\n'; sleep 1.2; exit 7")
    rc, out, _err = wait_rendered(rendered, tmp_path, 'demo')
    assert 'TERMINAL run_id=demo rc=0' in log.read_text()  # the command printed one itself ...
    assert (rc, out) == (0, 'TERMINAL run_id=demo rc=7\n') and time.monotonic() - t0 > 1.0  # ... but only the real receipt, after the command ended, counts


@pytest.mark.parametrize('prepare, state', [
    (lambda r: None, 'missing'),
    (lambda r: r.write_text(''), 'incomplete'),
    (lambda r: r.write_text('TERMINAL run_id=demo rc=0'), 'incomplete'),  # half-written: no newline yet
    (lambda r: r.write_text(f'build rc=0\nTERMINAL run_id=other rc=0\nkey={SECRET}\n'), 'incomplete'),  # other run's line, intermediate rc=, secret in the file
    (lambda r: r.mkdir(), 'unreadable'),
])
def test_a_timeout_prints_only_the_run_id_and_the_receipt_state_never_log_or_receipt_text(rendered, tmp_path, prepare, state):
    log = tmp_path / 'demo.log'
    log.write_text(f'step 1 ok\nrunning with access key {SECRET}')  # the run is still going: its last log line holds a dummy secret
    prepare(tmp_path / 'demo.receipt')
    t0 = time.monotonic()
    rc, out, err = wait_rendered(rendered, tmp_path, 'demo', '0.6')
    assert rc == 124 and out == '' and 0.5 < time.monotonic() - t0 < 8
    assert f'WAIT_DEADLINE run_id=demo deadline_s=0.6 receipt_state={state} class=UNKNOWN' in err.splitlines()
    assert 'do NOT resubmit the run' in err and 'no log text' in err
    assert SECRET not in out + err and 'access key' not in out + err and 'step 1' not in out + err and 'build rc=0' not in out + err


def test_another_runs_receipt_file_is_ignored(rendered, tmp_path):
    (tmp_path / 'run-b.receipt').write_text('TERMINAL run_id=run-b rc=0\n')
    rc, out, err = wait_rendered(rendered, tmp_path, 'run-a', '0.5')
    assert (rc, out) == (124, '') and 'run_id=run-a' in err and 'receipt_state=missing' in err and 'run-b' not in err


def test_other_runs_terminal_lines_intermediate_rc_and_a_half_written_receipt_keep_the_wait_going(tmp_path):
    receipt = tmp_path / 'run.receipt'
    receipt.write_text('build step rc=0\nDONE: build\nFAIL: retrying shard 2\nTERMINAL run_id=run-b rc=0\nTERMINAL run_id=run-ab rc=0\n'
                       'TERMINAL run_id=run-a rc=0')  # the last line is still being written: no newline yet
    proc = start(receipt)
    time.sleep(0.6)
    assert proc.poll() is None  # nothing so far is a complete terminal line for run-a
    with receipt.open('a') as f:
        f.write('\n')
    rc, out, _ = finish(proc)
    assert rc == 0 and out == 'TERMINAL run_id=run-a rc=0\n'


def test_a_receipt_that_appears_after_the_wait_started_returns_success_with_the_run_rc(tmp_path):
    receipt = tmp_path / 'run.receipt'  # does not exist yet when the wait starts
    proc = start(receipt)
    time.sleep(0.3)
    assert proc.poll() is None
    receipt.write_text('TERMINAL run_id=run-a rc=137\n')
    rc, out, _ = finish(proc)
    assert rc == 0 and out == 'TERMINAL run_id=run-a rc=137\n'


@pytest.mark.parametrize('args', [
    ['run-a', 'x.receipt'],  # no deadline: the wait must be bounded
    ['run-a', 'x.receipt', '--deadline', '0'],
    ['run-a', 'x.receipt', '--deadline', 'inf'],
    ['run-a', 'x.receipt', '--deadline', 'nan'],
    ['run-a', 'x.receipt', '--deadline', '999999'],
    ['run a', 'x.receipt', '--deadline', '5'],
])
def test_an_unbounded_or_malformed_wait_is_refused(args):
    done = subprocess.run([sys.executable, '-I', str(HELPER), *args], capture_output=True, text=True, timeout=15)
    assert done.returncode == 2 and done.stdout == ''


def test_live_controller_continues_across_successive_bound_jobs(tmp_path):
    receipt = tmp_path / 'run.receipt'
    receipt.write_text('BOUND run_id=run-a box=box gen=1 job=aaaaaaaaaaaaaaaaaaaaaaaa\n')
    start_time = subprocess.check_output(['ps', '-p', str(os.getpid()), '-o', 'lstart='], text=True).strip()
    proc = start(receipt, 'run-a', '3', '--pid', str(os.getpid()), '--start-time', start_time, '--probe-cmd', 'exit 1')
    time.sleep(0.3)
    assert proc.poll() is None, finish(proc)
    with receipt.open('a') as f:
        f.write('BOUND run_id=run-a box=box gen=1 job=bbbbbbbbbbbbbbbbbbbbbbbb\n')
    time.sleep(0.3)
    assert proc.poll() is None, finish(proc)
    with receipt.open('a') as f:
        f.write('TERMINAL run_id=run-a rc=0\n')
    rc, out, err = finish(proc)
    assert (rc, out) == (0, 'TERMINAL run_id=run-a rc=0\n')
    assert 'class=ORPHANED' not in err


def test_gone_job_with_dead_controller_is_orphaned(tmp_path):
    receipt = tmp_path / 'run.receipt'
    receipt.write_text('BOUND run_id=run-a box=box gen=1 job=aaaaaaaaaaaaaaaaaaaaaaaa\n')
    controller = subprocess.Popen(['sleep', '10'])
    start_time = subprocess.check_output(['ps', '-p', str(controller.pid), '-o', 'lstart='], text=True).strip()
    controller.terminate()
    controller.wait()
    rc, out, err = finish(start(receipt, 'run-a', '2', '--pid', str(controller.pid), '--start-time', start_time, '--probe-cmd', 'exit 1'))
    assert rc == 3 and out == '' and 'class=ORPHANED' in err


def test_gone_job_without_controller_identity_retains_legacy_output(tmp_path):
    receipt = tmp_path / 'run.receipt'
    receipt.write_text('BOUND run_id=run-a box=box gen=1 job=aaaaaaaaaaaaaaaaaaaaaaaa\n')
    rc, out, err = finish(start(receipt, 'run-a', '0.3', '--probe-cmd', 'exit 1'))
    assert (rc, out, err) == (3, '', 'CLASSIFY run_id=run-a class=ORPHANED reason=remote job gone box=box gen=1 job=aaaaaaaaaaaaaaaaaaaaaaaa\n')

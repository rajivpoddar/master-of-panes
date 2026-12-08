"""remote-box-run.sh releases its lease on EXIT, INT and TERM (Rajiv ts 1796226949.863809).

The real remote-test-box.sh is never called. A stub records up/run/down.
"""
import os
import signal
import subprocess
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'remote-box-run.sh'


def stub(path: Path, log: Path, *, run_rc=0, sleep_s=0):
    path.write_text(
        "#!/bin/bash\n"
        f"printf '%s\\n' \"$*\" >> {log}\n"
        "if [[ \"$1\" == up ]]; then echo BOX=rtb-test-1; exit 0; fi\n"
        "if [[ \"$1\" == run ]]; then\n"
        f"  sleep {sleep_s}\n"
        "  echo \"remote command done\"\n"
        f"  exit {run_rc}\n"
        "fi\n"
        f"if [[ \"$1\" == down ]]; then echo DOWN >> {log}; exit 0; fi\n"
        "exit 9\n"
    )
    path.chmod(0o700)


def env(stub_path: Path, agent_name=None):
    base = {k: v for k, v in os.environ.items() if k != 'PROXY_AGENT_NAME'}
    if agent_name:
        base['PROXY_AGENT_NAME'] = agent_name
    return {**base, 'REMOTE_TEST_BOX': str(stub_path), 'REMOTE_BOX_RUN_POLL_S': '0.1',
            'REMOTE_BOX_PROOF_ROOT': str(stub_path.parent / 'proof-runs')}


def test_exit_releases_the_lease_and_prints_the_result(tmp_path):
    log = tmp_path / 'stub.log'
    bin = tmp_path / 'rtb'
    stub(bin, log, run_rc=0)
    done = subprocess.run(['bash', str(SCRIPT), '--owner', 'proof', '--', 'echo', 'hi'],
                          capture_output=True, text=True, env=env(bin))
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] == 'exit=0'
    assert lines[-1] == 'RESULT: exit=0 box=rtb-test-1'
    assert 'remote command done' in done.stdout
    assert log.read_text().count('DOWN') == 1
    assert 'up --owner proof' in log.read_text()


def test_running_log_and_terminal_receipt_live_outside_worktree(tmp_path):
    log = tmp_path / 'stub.log'
    binary = tmp_path / 'rtb'
    stub(binary, log, run_rc=7, sleep_s=1)
    proc = subprocess.Popen(['bash', str(SCRIPT), '--owner', 'proof', '--pr', '123', '--', 'false'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env(binary))
    for _ in range(80):
        dirs = list((tmp_path / 'proof-runs' / '123').glob('run.*'))
        if dirs and (dirs[0] / 'output.log').exists():
            break
        time.sleep(0.05)
    else:
        proc.kill()
        raise AssertionError('durable log not created')
    assert (dirs[0] / 'output.log').stat().st_size > 0
    assert not (dirs[0] / 'receipt').exists()
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 7, (out, err)
    assert 'remote command done' in (dirs[0] / 'output.log').read_text()
    assert 'TERMINAL run_id=unknown rc=7 box=rtb-test-1' in (dirs[0] / 'receipt').read_text()


def test_expired_lease_terminates_wrapper_with_receipt_without_down(tmp_path):
    alias = 'rtbl-1234567890abcdef-123456'
    binary = tmp_path / 'rtb'
    calls = tmp_path / 'calls'
    binary.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CALLS"\n'
                      f'if [ "$1" = up ]; then echo BOX={alias}; exit 0; fi\n'
                      'if [ "$1" = run ]; then exec sleep 30; fi\nexit 0\n')
    binary.chmod(0o700)
    pool = tmp_path / 'state' / 'pool-cx33'
    pool.mkdir(parents=True)
    (pool / 'rtb-tpool-01-123456.lease').write_text(
        '{"alias":"' + alias + '","state":"expired","expires_at":1}')
    e = {**env(binary), 'RTB_STATE': str(tmp_path / 'state'), 'CALLS': str(calls)}
    done = subprocess.run(['bash', str(SCRIPT), '--owner', 'proof', '--pr', '123', '--', 'true'],
                          capture_output=True, text=True, env=e, timeout=10)
    assert done.returncode == 75, (done.stdout, done.stderr)
    directory = next((tmp_path / 'proof-runs' / '123').glob('run.*'))
    assert 'RTB_LEASE_LOST lease=' + alias in (directory / 'output.log').read_text()
    assert 'rc=75 box=' + alias in (directory / 'receipt').read_text()
    assert 'down ' not in calls.read_text()


def test_a_failing_command_still_releases_exactly_once(tmp_path):
    log = tmp_path / 'stub.log'
    bin = tmp_path / 'rtb'
    stub(bin, log, run_rc=7)
    done = subprocess.run(['bash', str(SCRIPT), '--owner', 'proof', '--', 'false'],
                          capture_output=True, text=True, env=env(bin))
    assert done.returncode == 7
    assert done.stdout.splitlines()[0] == 'exit=7'
    assert done.stdout.splitlines()[-1] == 'RESULT: exit=7 box=rtb-test-1'
    assert log.read_text().count('DOWN') == 1


def test_term_and_int_release_the_lease(tmp_path):
    for sig, rc in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
        log = tmp_path / f'stub-{sig.name}.log'
        bin = tmp_path / f'rtb-{sig.name}'
        stub(bin, log, sleep_s=30)
        proc = subprocess.Popen(['bash', str(SCRIPT), '--owner', 'proof', '--', 'sleep', '30'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env(bin))
        for _ in range(50):
            if log.exists() and 'run ' in log.read_text():
                break
            time.sleep(0.05)
        else:
            proc.kill()
            raise AssertionError('wrapper never reached run')
        proc.send_signal(sig)
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == rc, (proc.returncode, out, err)
        assert log.read_text().count('DOWN') == 1


def test_lane_env_overrides_a_mismatched_owner(tmp_path):
    log = tmp_path / 'stub.log'
    bin = tmp_path / 'rtb'
    stub(bin, log)
    done = subprocess.run(['bash', str(SCRIPT), '--owner', 'proxy-dead-predecessor', '--pr', '5', '--', 'echo', 'hi'],
                          capture_output=True, text=True, env=env(bin, 'proxy-live-lane'))
    assert done.returncode == 0, done.stderr
    assert 'OWNER_OVERRIDDEN given=proxy-dead-predecessor using=proxy-live-lane' in done.stderr
    text = log.read_text()
    assert 'up --owner proxy-live-lane --pr 5' in text
    assert 'proxy-dead-predecessor' not in text


def test_lane_env_with_matching_owner_logs_nothing(tmp_path):
    log = tmp_path / 'stub.log'
    bin = tmp_path / 'rtb'
    stub(bin, log)
    done = subprocess.run(['bash', str(SCRIPT), '--owner', 'proxy-live-lane', '--', 'echo', 'hi'],
                          capture_output=True, text=True, env=env(bin, 'proxy-live-lane'))
    assert done.returncode == 0, done.stderr
    assert 'OWNER_OVERRIDDEN' not in done.stderr
    assert 'up --owner proxy-live-lane' in log.read_text()


def test_no_lane_env_keeps_the_given_owner(tmp_path):
    log = tmp_path / 'stub.log'
    bin = tmp_path / 'rtb'
    stub(bin, log)
    done = subprocess.run(['bash', str(SCRIPT), '--owner', 'pm-given', '--', 'echo', 'hi'],
                          capture_output=True, text=True, env=env(bin))
    assert done.returncode == 0, done.stderr
    assert 'OWNER_OVERRIDDEN' not in done.stderr
    assert 'up --owner pm-given' in log.read_text()


def _remote_test_box() -> Path:
    """remote-test-box.sh is not a MoP shared asset: use the sibling copy, else the deployed one.

    The deployed path comes from the account database, not $HOME, so a throwaway test HOME still finds it.
    """
    import pwd
    sibling = SCRIPT.parent / 'remote-test-box.sh'
    deployed = Path(pwd.getpwuid(os.getuid()).pw_dir) / '.claude' / 'scripts' / 'remote-test-box.sh'
    return sibling if sibling.is_file() else deployed


def _owner_identity(tmp_path, requested, agent_name):
    """Run the real owner_identity() from remote-test-box.sh in isolation."""
    src = _remote_test_box().read_text().splitlines()
    start = next(i for i, l in enumerate(src) if l.startswith('owner_identity() {'))
    end = next(i for i in range(start + 1, len(src)) if src[i] == '}')
    harness = tmp_path / 'h.sh'
    harness.write_text('log() { echo "[rtb] $*" >&2; }\ncaller_identity() { return 1; }\n'
                       + '\n'.join(src[start:end + 1]) + f'\nowner_identity "{requested}"\n')
    e = {k: v for k, v in os.environ.items() if k != 'PROXY_AGENT_NAME'}
    if agent_name:
        e['PROXY_AGENT_NAME'] = agent_name
    return subprocess.run(['bash', str(harness)], capture_output=True, text=True, env=e)


def test_owner_identity_override_and_passthrough(tmp_path):
    r = _owner_identity(tmp_path, 'proxy-dead', 'proxy-live')
    assert r.stdout.strip() == 'proxy-live'
    assert 'OWNER_OVERRIDDEN given=proxy-dead using=proxy-live' in r.stderr
    r = _owner_identity(tmp_path, 'pm-agent', 'proxy-live')
    assert r.stdout.strip() == 'proxy-live' and 'OWNER_OVERRIDDEN' not in r.stderr
    r = _owner_identity(tmp_path, 'pool-bake', None)
    assert r.stdout.strip() == 'pool-bake' and 'OWNER_OVERRIDDEN' not in r.stderr


def _slow_down_stub(path: Path, log: Path, down_s: float):
    """`down` takes down_s seconds (the pool reset) and only then writes RESET_DONE."""
    path.write_text(
        "#!/bin/bash\n"
        "if [[ \"$1\" == up ]]; then echo BOX=rtb-test-1; exit 0; fi\n"
        "if [[ \"$1\" == run ]]; then exec sleep 60; fi\n"
        f"if [[ \"$1\" == down ]]; then echo DOWN_START >> {log}; sleep {down_s}; echo RESET_DONE >> {log}; exit 0; fi\n"
        "exit 9\n"
    )
    path.chmod(0o700)


def _wait_for(log: Path, needle: str, secs: float) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if log.exists() and needle in log.read_text():
            return True
        time.sleep(0.05)
    return False


def test_reset_survives_sigkill_of_the_whole_process_group(tmp_path):
    """RED-on-revert (rajiv C0ALZJHGE49 ts 1796714951.598329): lane stop = SIGTERM, then SIGKILL of the group while
    `down` is mid-reset. The reset must still finish; an in-group `down` is killed and never reaches RESET_DONE."""
    log = tmp_path / 'stub.log'
    binary = tmp_path / 'rtb'
    _slow_down_stub(binary, log, 2)
    (tmp_path / 'stub.log').write_text('')
    proc = subprocess.Popen(['bash', str(SCRIPT), '--owner', 'proof', '--', 'sleep', '60'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env(binary),
                            start_new_session=True)
    time.sleep(1.0)  # the wrapper is polling the running command
    proc.send_signal(signal.SIGTERM)
    assert _wait_for(log, 'DOWN_START', 5), 'TERM trap never started down'
    os.killpg(proc.pid, signal.SIGKILL)  # the proxy / Bash-timeout hard stop
    proc.communicate(timeout=10)
    assert _wait_for(log, 'RESET_DONE', 6), 'down was killed mid-reset with the lane: box would be quarantined'
    assert log.read_text().count('DOWN_START') == 1


def test_down_runs_outside_the_wrapper_process_group(tmp_path):
    log = tmp_path / 'stub.log'
    binary = tmp_path / 'rtb'
    binary.write_text(
        "#!/bin/bash\n"
        "if [[ \"$1\" == up ]]; then echo BOX=rtb-test-1; exit 0; fi\n"
        "if [[ \"$1\" == run ]]; then exit 0; fi\n"
        f"if [[ \"$1\" == down ]]; then echo \"DOWN_PGID=$(ps -o pgid= -p $$ | tr -d ' ') SID=$(ps -o sess= -p $$ | tr -d ' ')\" >> {log}; exit 0; fi\n"
        "exit 9\n")
    binary.chmod(0o700)
    proc = subprocess.Popen(['bash', str(SCRIPT), '--owner', 'proof', '--', 'true'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env(binary),
                            start_new_session=True)
    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 0, (out, err)
    line = log.read_text().strip()
    assert f'DOWN_PGID={proc.pid} ' not in line, line  # not in the wrapper's group (wrapper is its own group leader)


def test_exit_waits_for_the_detached_down_and_keeps_its_output(tmp_path):
    log = tmp_path / 'stub.log'
    binary = tmp_path / 'rtb'
    _slow_down_stub(binary, log, 1)
    binary.write_text(binary.read_text().replace('exec sleep 60', 'echo remote command done; exit 0'))
    done = subprocess.run(['bash', str(SCRIPT), '--owner', 'proof', '--', 'true'],
                          capture_output=True, text=True, env=env(binary), timeout=15)
    assert done.returncode == 0, done.stderr
    assert 'RESET_DONE' in log.read_text()  # finished before the wrapper returned
    assert done.stdout.splitlines()[-1] == 'RESULT: exit=0 box=rtb-test-1'

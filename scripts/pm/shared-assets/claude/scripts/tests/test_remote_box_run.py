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


def env(stub_path: Path):
    return {**os.environ, 'REMOTE_TEST_BOX': str(stub_path), 'REMOTE_BOX_RUN_POLL_S': '0.1'}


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

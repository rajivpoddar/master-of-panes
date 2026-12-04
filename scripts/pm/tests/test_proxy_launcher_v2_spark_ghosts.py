"""Spark ghost reservations and the Spark cap ceiling (4 Dec 2026, Inkling drive step 11); offline, host-safe."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PM / 'proxy-launcher-v2'))
import proxy_launcher as launcher
from proxy_pools import INK, Request

DEAD_PID = 2 ** 22 + 12345  # beyond pid_max on macOS (99998) and the Linux default (4194304 - 1 is the cap)


def make_env(tmp_path, monkeypatch):
    root = tmp_path / 'runs'
    (root / '.v2-admission').mkdir(parents=True)
    cli = tmp_path / 'pm-ops.py'
    cli.write_text('import sys\nsys.exit(0)\n')
    monkeypatch.setenv('PROXY_AGENT_PM_OPS_CLI', str(cli))
    monkeypatch.setattr(launcher, 'HOME', tmp_path)
    return {'PROXY_AGENT_RUN_STATE_DIR': str(root), 'PROXY_AGENT_PM_OPS_CLI': str(cli)}, root


def reserve(root, tmp_path, name, *, launcher_pid=DEAD_PID, worker_pid=DEAD_PID, pool='spark', job=True, receipt=None):
    token = 't-' + name
    job_dir = tmp_path / ('job-' + name)
    job_dir.mkdir()
    if receipt is not None:
        (job_dir / 'receipt.json').write_text(json.dumps(receipt))
    record = {'token': token, 'pool': pool, 'launcher_pid': launcher_pid, 'worker_pid': worker_pid, 'worker_unconfirmed': True}
    if job:
        record['job_dir'] = str(job_dir)
    (root / '.v2-admission' / (name + '.json')).write_text(json.dumps(record))
    (root / name / 'active').mkdir(parents=True)
    (root / name / 'active' / 'token').write_text(token)
    (root / name / 'manifest.json').write_text(json.dumps({'name': name, 'token': token, 'out': '/tmp/out', 'state': 'running',
                                                           'suppress_until': '2099-01-01T00:00:00+00:00'}))
    return token, job_dir


def no_windows(monkeypatch, listing=''):
    monkeypatch.setattr(launcher, 'capture', lambda *a, **k: SimpleNamespace(stdout=listing))


def pools(env, **kw):
    return launcher.live_pools(env, ps_text='1 init\n', **kw)


def test_ghost_with_dead_pids_no_window_unheld_lock_is_not_counted_and_is_released(tmp_path, monkeypatch):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    token, _ = reserve(root, tmp_path, 'proxy-rw-1')
    ghosts = []
    assert pools(env, ghosts=ghosts).get('spark', 0) == 0
    assert ghosts == [('proxy-rw-1', token, root / '.v2-admission' / 'proxy-rw-1.json')]
    launcher.release_ghosts(ghosts, env)
    assert json.loads((root / '.v2-admission' / 'proxy-rw-1.json').read_text()) == {}
    assert not (root / 'proxy-rw-1' / 'active').exists()  # finish moved it to history
    manifest = json.loads((root / 'proxy-rw-1' / 'manifest.json').read_text())
    assert (manifest['state'], manifest['rc'], manifest['reason']) == ('failed', '143', 'failed')  # finish, not abandon: no relaunch row
    assert pools(env).get('spark', 0) == 0


@pytest.mark.parametrize('field', ['launcher_pid', 'worker_pid'])
def test_a_live_pid_still_counts(tmp_path, monkeypatch, field):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    reserve(root, tmp_path, 'proxy-rw-2', **{field: os.getpid()})
    ghosts = []
    assert pools(env, ghosts=ghosts)['spark'] == 1 and ghosts == []


def test_a_tmux_window_for_the_lane_still_counts(tmp_path, monkeypatch):
    env, root = make_env(tmp_path, monkeypatch)
    reserve(root, tmp_path, 'proxy-rw-3')
    for listing in ('0:5 %9 0 proxy-rw-3|zsh', '0:5 %9 0 |px-rw-3'):
        no_windows(monkeypatch, listing)
        ghosts = []
        assert pools(env, ghosts=ghosts)['spark'] == 1 and ghosts == []
    no_windows(monkeypatch, '0:5 %9 1 proxy-rw-3|zsh')  # a dead pane is not a worker
    assert pools(env).get('spark', 0) == 0


def test_an_unreadable_tmux_keeps_the_lane_counted(tmp_path, monkeypatch):
    env, root = make_env(tmp_path, monkeypatch)
    reserve(root, tmp_path, 'proxy-rw-4')

    def boom(*a, **k):
        raise OSError('no tmux')
    monkeypatch.setattr(launcher, 'capture', boom)
    ghosts = []
    assert pools(env, ghosts=ghosts)['spark'] == 1 and ghosts == []


def test_a_held_worker_lock_still_counts(tmp_path, monkeypatch):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    _, job_dir = reserve(root, tmp_path, 'proxy-rw-5')
    with (job_dir / 'worker.lock').open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ghosts = []
        assert pools(env, ghosts=ghosts)['spark'] == 1 and ghosts == []
    assert pools(env).get('spark', 0) == 0  # the holder exited: the kernel dropped the lock


@pytest.mark.parametrize('case', ['no_job_dir_key', 'missing_job_dir', 'receipt_present', 'unreadable_receipt'])
def test_custody_that_cannot_be_disproved_keeps_the_lane_counted(tmp_path, monkeypatch, case):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    _, job_dir = reserve(root, tmp_path, 'proxy-rw-6', job=case != 'no_job_dir_key',
                         receipt={'rc': 0} if case == 'receipt_present' else None)
    if case == 'missing_job_dir':
        job_dir.rmdir()
    if case == 'unreadable_receipt':
        (job_dir / 'receipt.json').write_text('{not json')
    ghosts = []
    assert pools(env, ghosts=ghosts)['spark'] == 1 and ghosts == []


def test_a_lane_visible_in_ps_is_never_a_ghost(tmp_path, monkeypatch):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    reserve(root, tmp_path, 'proxy-rw-7')
    ps = f'4242 claude -p --name proxy-rw-7 --model {INK}\n'
    ghosts = []
    assert launcher.live_pools(env, ps_text=ps, ghosts=ghosts)['spark'] == 1 and ghosts == []


def test_a_grok_reservation_is_left_alone_for_its_spend_receipt(tmp_path, monkeypatch):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    reserve(root, tmp_path, 'proxy-rw-8', pool='grok')
    ghosts = []
    assert pools(env, ghosts=ghosts)['grok'] == 1 and ghosts == []


def test_a_failed_finish_is_reported_and_leaves_the_reservation_for_the_next_pass(tmp_path, monkeypatch, capsys):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    token, _ = reserve(root, tmp_path, 'proxy-rw-9')
    (root / 'proxy-rw-9' / 'manifest.json').write_text(json.dumps({'token': 'someone-else'}))
    launcher.release_ghosts([('proxy-rw-9', token, root / '.v2-admission' / 'proxy-rw-9.json')], env)
    assert json.loads((root / '.v2-admission' / 'proxy-rw-9.json').read_text())['token'] == token
    assert 'ghost_release_failed' in capsys.readouterr().err


def test_dry_run_evaluate_does_not_release_but_a_launch_does(tmp_path, monkeypatch):
    env, root = make_env(tmp_path, monkeypatch)
    no_windows(monkeypatch)
    reserve(root, tmp_path, 'proxy-rw-10')
    released = []
    monkeypatch.setattr(launcher, 'release_ghosts', lambda ghosts, e: released.extend(ghosts))
    monkeypatch.setattr(launcher, 'decide', lambda req, meter, live, *a, **k: live)
    monkeypatch.setattr(launcher, 'Burn', lambda *a, **k: SimpleNamespace(rotate_team=None))
    monkeypatch.setattr(launcher, 'spark_health', lambda e: {})
    monkeypatch.setattr(launcher, 'spark_throughput', lambda *a, **k: None)
    req = Request('pm-triage-agent', None, 1, 'brief', env, False, None, '')
    assert launcher.evaluate(req, env=env, ps_text='1 init\n') .get('spark', 0) == 0 and released == []
    assert launcher.evaluate(req, env=env, ps_text='1 init\n', release=True).get('spark', 0) == 0
    assert [g[0] for g in released] == ['proxy-rw-10']


@pytest.mark.parametrize('live, admitted', [(0, True), (1, False)])
def test_idle_engine_with_zero_live_admits_spark_idle(live, admitted):
    sample = {'observed_at': 1000, 'active_requests': 0, 'queued_requests': 0, 'per_request_tps': None, 'warming_up': False}
    result = launcher._spark_gate({}, sample, 1000)(live)
    assert result == ((True, 'spark_idle') if admitted else (False, 'spark_warming'))


@pytest.mark.parametrize('value, expected', [('14', 14), ('20', 14), ('12', 12), ('0', 0), ('10', 10), ('garbage', 10), ('-3', 10), ('nan', 10)])
def test_spark_limit_clamps_to_the_ceiling_zero_disables_and_garbage_falls_back(tmp_path, monkeypatch, value, expected):
    monkeypatch.setattr(launcher, 'HOME', tmp_path)
    assert launcher.spark_limit({'SPARK_PROXY_CAP': value}) == expected


def test_spark_limit_reads_the_caps_file_and_clamps_it_too(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, 'HOME', tmp_path)
    (tmp_path / '.claude/state').mkdir(parents=True)
    caps = tmp_path / '.claude/state/proxy-caps.env'
    for text, expected in (('SPARK_PROXY_CAP=14\n', 14), ('export SPARK_PROXY_CAP=20  # too high\n', 14), ('SPARK_PROXY_CAP=0\n', 0), ('\n', 10)):
        caps.write_text(text)
        assert launcher.spark_limit({}) == expected


def test_number_still_defaults_on_overflow_for_other_callers():
    assert launcher.number({'K': '20'}, 'K', 10, hi=12) == 10

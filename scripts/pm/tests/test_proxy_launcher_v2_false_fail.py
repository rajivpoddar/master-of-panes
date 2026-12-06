"""Focused tests: STARTED needs positive evidence from this job's worker; a terminal receipt wins; unknown custody exits 76 and blocks replay; a duplicate lane name is refused."""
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
from proxy_launcher import parse
from proxy_pools import TERRA, Request

PANE = '%77'


class Harness:
    """Drives launcher.start() with a stubbed tmux; `panes` is what `tmux list-panes` reports (None = tmux errors)."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.panes = tmp_path, []
        self.jobdir = tmp_path / 'job'
        self.jobdir.mkdir()
        brief = tmp_path / 'brief.md'
        brief.write_text('ISSUE: none\n')
        env = {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs'), 'PROXY_AGENT_WORKER_WAIT_S': '1'}
        (tmp_path / 'runs/.v2-admission').mkdir(parents=True)
        self.env = env
        self.req = Request('claude', TERRA, 1, brief.read_text(), env)
        self.args = parse(['claude', str(brief), '--out', str(tmp_path / 'result.md')], {'PROXY_AGENT_NAME': 'proxy-lane-a'})
        self.states = []
        d = SimpleNamespace(refused=False, offer=None, model=TERRA, preempt=None, reasons=[])
        for name, value in {'host_gate': lambda _e: None, 'state': self.state, 'choose': lambda *_a, **_k: d,
                            'cwd_for': lambda *_a: tmp_path, 'agent_doc': lambda *_a: brief, 'review': lambda *_a: '',
                            'cleanup': lambda *_a: None, 'capture': self.capture}.items():
            monkeypatch.setattr(launcher, name, value)
        monkeypatch.setattr(launcher.tempfile, 'mkdtemp', lambda **_k: str(self.jobdir))
        monkeypatch.setattr(launcher.time, 'sleep', lambda _s: None)

    def state(self, args, action, *_a, **_k):
        self.states.append(action)
        return SimpleNamespace(returncode=0)

    def capture(self, command, **_kw):
        if command[:2] == ['tmux', 'new-window']:
            return SimpleNamespace(stdout=PANE)
        if command[:2] == ['tmux', 'list-panes']:
            if self.panes is None:
                raise subprocess.TimeoutExpired(command, 3)
            return SimpleNamespace(stdout='\n'.join(self.panes))
        return SimpleNamespace(stdout='')

    def reservation(self):
        return self.tmp / 'runs/.v2-admission/proxy-lane-a.json'


def hold_worker_lock(jobdir):
    """A separate process holding worker.lock, exactly as proxy_worker.main does for its lifetime."""
    code = 'import fcntl,sys,time\nf=open(sys.argv[1],"a");fcntl.flock(f,fcntl.LOCK_EX);print("held",flush=True);time.sleep(60)'
    proc = subprocess.Popen([sys.executable, '-c', code, str(jobdir / 'worker.lock')], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == 'held'
    return proc


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


@pytest.fixture
def worker(h):
    proc = hold_worker_lock(h.jobdir)
    yield proc
    proc.kill()
    proc.wait()


def test_alive_but_pane_unconfirmed_is_started_not_failed(h, worker, capsys):
    h.panes = None  # tmux cannot answer (timeout) while the worker holds its lock
    h.reservation().write_text(json.dumps({'token': h.args.token}))
    handoff = []
    assert launcher.start(h.args, h.req, [], handoff) == 0
    out = capsys.readouterr()
    assert handoff == [h.jobdir]
    assert 'PROXY_AGENT_STARTED lane=proxy-lane-a pane_confirmation=late reason=worker_pane_unconfirmed evidence=worker_lock_held' in out.out
    assert 'worker_pane_unconfirmed lane=' not in out.err and 'PROXY_AGENT_FAILED' not in out.err
    assert 'abandon' not in h.states  # the live lane's custody is retained, never abandoned
    assert json.loads(h.reservation().read_text())['worker_unconfirmed'] is True


def test_dead_worker_with_fresh_stream_is_unknown_custody_not_started(h, capsys):
    """CTO REVISE: a worker that already exited leaves a fresh stream file; that alone must never report STARTED rc 0."""
    h.panes = None  # tmux blind, worker.lock unheld (dead), no receipt
    (h.tmp / 'result.jsonl').write_text('{}\n')  # stage_job records out.with_suffix('.jsonl') as the lane's stream
    h.reservation().write_text(json.dumps({'token': h.args.token}))
    rc = launcher.start(h.args, h.req, [], [])
    out = capsys.readouterr()
    assert rc == launcher.UNKNOWN_CUSTODY_RC == 76
    assert 'PROXY_AGENT_STARTED' not in out.out and 'PROXY_AGENT_UNKNOWN_CUSTODY lane=proxy-lane-a' in out.err
    assert 'abandon' not in h.states  # custody retained, not released
    res = json.loads(h.reservation().read_text())
    assert res['worker_unconfirmed'] is True and res['job_dir'] == str(h.jobdir)


def test_unknown_custody_keeps_the_name_occupied_until_receipt(h, monkeypatch):
    """No replay: the same-name guard treats an unproven worker as running until its receipt lands."""
    _custody(h.tmp, token='t5')
    h.reservation().write_text(json.dumps({'token': 't5', 'worker_unconfirmed': True, 'job_dir': str(h.jobdir)}))
    monkeypatch.setattr(launcher, 'capture', lambda c, **k: SimpleNamespace(stdout=''))
    assert launcher.lane_running('proxy-lane-a', h.env) == f'unknown_custody job={h.jobdir}'
    (h.jobdir / 'receipt.json').write_text(json.dumps({'rc': 0, 'marker': 'DONE'}))
    assert launcher.lane_running('proxy-lane-a', h.env) == ''  # resolved by the terminal receipt


def test_unknown_custody_name_shows_live_lock_as_worker_lock_held(h, worker, monkeypatch):
    _custody(h.tmp, token='t6')
    h.reservation().write_text(json.dumps({'token': 't6', 'worker_unconfirmed': True, 'job_dir': str(h.jobdir)}))
    monkeypatch.setattr(launcher, 'capture', lambda c, **k: SimpleNamespace(stdout=''))
    assert launcher.lane_running('proxy-lane-a', h.env) == 'worker_lock_held'


def _late(h, monkeypatch, receipt):
    monkeypatch.setattr(launcher, 'await_worker', lambda *_a: ({}, 'worker_pane_unconfirmed'))
    h.panes = None
    (h.jobdir / 'receipt.json').write_text(json.dumps(receipt))


def test_late_outcome_with_terminal_receipt_returns_that_outcome(h, monkeypatch, capsys):
    _late(h, monkeypatch, {'rc': 0, 'marker': 'DONE'})
    assert launcher.start(h.args, h.req, [], []) == 0
    out = capsys.readouterr().out
    assert 'PROXY_AGENT_DONE rc=0' in out and 'PROXY_AGENT_STARTED' not in out


def test_late_outcome_with_failing_receipt_returns_its_rc(h, monkeypatch, capsys):
    _late(h, monkeypatch, {'rc': 3, 'marker': 'BLOCKED'})
    assert launcher.start(h.args, h.req, [], []) == 3
    out = capsys.readouterr().out
    assert 'PROXY_AGENT_DONE rc=3' in out and 'PROXY_AGENT_STARTED' not in out


def test_exception_after_handoff_with_receipt_returns_receipt_rc(h, capsys, monkeypatch):
    (h.jobdir / 'receipt.json').write_text(json.dumps({'rc': 0, 'marker': 'DONE'}))
    assert _main_with_failure_after_handoff(h, monkeypatch) == 0
    out = capsys.readouterr()
    assert 'PROXY_AGENT_TERMINAL rc=0' in out.err and 'PROXY_AGENT_STARTED' not in out.out


def test_truly_dead_worker_still_exits_2(h, capsys):
    h.panes = []  # pane gone, no lock holder, no receipt: definitive pre-receipt exit
    rc = launcher.start(h.args, h.req, [], [])
    out = capsys.readouterr()
    assert rc == 2 and 'PROXY_AGENT_STARTED' not in out.out and 'worker_exited_before_receipt' in out.err
    assert 'abandon' in h.states


def test_alive_pane_with_free_lock_and_no_receipt_is_unknown_custody_not_started(h, monkeypatch, capsys):
    """CTO REVISE on 35187b95: a pane can be up before the worker reaches its lock; a live pane alone is never STARTED."""
    monkeypatch.setattr(launcher, 'await_worker', lambda *_a: ({}, 'worker_pane_unconfirmed'))
    h.panes = [PANE + ' 0']  # tmux says the pane is alive; worker.lock is unheld; no receipt
    h.reservation().write_text(json.dumps({'token': h.args.token}))
    rc = launcher.start(h.args, h.req, [], [])
    out = capsys.readouterr()
    assert rc == launcher.UNKNOWN_CUSTODY_RC == 76
    assert 'PROXY_AGENT_STARTED' not in out.out and 'evidence=pane=' not in out.out + out.err
    assert 'PROXY_AGENT_UNKNOWN_CUSTODY lane=proxy-lane-a' in out.err and 'custody=retained' in out.err
    assert 'abandon' not in h.states
    res = json.loads(h.reservation().read_text())
    assert res['worker_unconfirmed'] is True and res['job_dir'] == str(h.jobdir)
    assert launcher.worker_alive(h.jobdir, PANE, h.env) == ''  # the pane argument alone never yields evidence


def test_alive_pane_with_free_lock_but_terminal_receipt_returns_receipt(h, monkeypatch, capsys):
    _late(h, monkeypatch, {'rc': 0, 'marker': 'DONE'})
    h.panes = [PANE + ' 0']
    assert launcher.start(h.args, h.req, [], []) == 0
    out = capsys.readouterr().out
    assert 'PROXY_AGENT_DONE rc=0' in out and 'PROXY_AGENT_STARTED' not in out


def test_unconfirmed_and_nothing_alive_is_unknown_custody(h, capsys):
    h.panes = None  # tmux blind AND no lock holder AND no fresh stream
    rc = launcher.start(h.args, h.req, [], [])
    out = capsys.readouterr()
    assert rc == 76 and 'PROXY_AGENT_STARTED' not in out.out
    assert 'worker_pane_unconfirmed' in out.err and 'custody=retained' in out.err


def test_busy_admission_lock_is_ridden_out(h, worker, monkeypatch, capsys):
    h.panes = None
    h.reservation().write_text(json.dumps({'token': h.args.token}))
    real, busy = launcher.lock, []

    def flaky(path, **kw):
        if path.name == 'admission.lock' and len(busy) < 3:
            busy.append(1)
            raise BlockingIOError
        return real(path, **kw)
    monkeypatch.setattr(launcher, 'lock', flaky)
    assert launcher.start(h.args, h.req, [], []) == 0
    assert len(busy) == 3 and 'worker_reconcile_incomplete' not in capsys.readouterr().err
    assert json.loads(h.reservation().read_text())['worker_unconfirmed'] is True


def _main_with_failure_after_handoff(h, monkeypatch):
    def start(args, req, argv, handoff):
        handoff.append(h.jobdir)
        raise subprocess.TimeoutExpired('tmux', 5)
    monkeypatch.setattr(launcher, 'start', start)
    monkeypatch.setattr(launcher, 'parse', lambda *_a: h.args)
    monkeypatch.setattr(launcher, 'hydrate', lambda *_a: h.req)
    monkeypatch.setattr(launcher, 'lane_running', lambda *_a: '')
    h.args.dry_run = False
    return launcher.main(['claude', 'x'])


def test_exception_after_handoff_with_live_worker_is_started(h, worker, capsys, monkeypatch):
    rc = _main_with_failure_after_handoff(h, monkeypatch)
    out = capsys.readouterr()
    assert rc == 0 and 'PROXY_AGENT_STARTED' in out.out and 'PROXY_AGENT_FAILED' not in out.err
    assert 'abandon' not in h.states


def test_exception_after_handoff_with_dead_worker_is_unknown_custody(h, capsys, monkeypatch):
    assert _main_with_failure_after_handoff(h, monkeypatch) == 76
    err = capsys.readouterr().err
    assert 'PROXY_AGENT_UNKNOWN_CUSTODY' in err and 'reason=TimeoutExpired' in err


def _custody(tmp_path, token='t1', **manifest):
    base = tmp_path / 'runs/proxy-lane-a'
    (base / 'active').mkdir(parents=True)
    (base / 'active/token').write_text(token)
    (base / 'manifest.json').write_text(json.dumps({'name': 'proxy-lane-a', 'token': token, **manifest}))


def test_duplicate_name_refused_while_tmux_window_alive(h, monkeypatch, capsys):
    monkeypatch.setattr(launcher, 'parse', lambda *_a: h.args)
    h.args.dry_run = False

    def capture(command, **_kw):
        assert command[:2] == ['tmux', 'list-windows']
        return SimpleNamespace(stdout='0:13 %3329 0 proxy-lane-a|px-lane-a\n0:14 %3330 1 other|px-other\n')
    monkeypatch.setattr(launcher, 'capture', capture)
    rc = launcher.main(['claude', 'x'])
    assert rc == 75 and 'ALREADY_RUNNING window=0:13 pane=%3329 lane=proxy-lane-a' in capsys.readouterr().err
    assert h.states == []  # never acquired, never abandoned: the live lane's custody is untouched


def test_duplicate_name_refused_by_live_pid_when_tmux_is_blind(h, monkeypatch):
    _custody(h.tmp, pid=os.getpid())

    def capture(command, **_kw):
        if command[0] == 'tmux':
            raise subprocess.TimeoutExpired(command, 5)
        return SimpleNamespace(stdout='claude -p --name proxy-lane-a')
    monkeypatch.setattr(launcher, 'capture', capture)
    assert launcher.lane_running('proxy-lane-a', h.env) == f'pid={os.getpid()}'


def test_launcher_pid_in_reservation_counts_as_running(h, monkeypatch):
    _custody(h.tmp, token='t9')
    h.reservation().write_text(json.dumps({'token': 't9', 'launcher_pid': os.getpid()}))
    monkeypatch.setattr(launcher, 'capture', lambda c, **k: SimpleNamespace(stdout=''))
    assert launcher.lane_running('proxy-lane-a', h.env) == f'launcher_pid={os.getpid()}'


def test_dead_or_unknown_lane_name_is_not_refused(h, monkeypatch):
    monkeypatch.setattr(launcher, 'capture', lambda c, **k: SimpleNamespace(stdout='0:1 %1 1 proxy-lane-a|px-lane-a\n'))  # dead pane
    assert launcher.lane_running('proxy-lane-a', h.env) == ''
    _custody(h.tmp, pid=2 ** 22 + 12345)
    assert launcher.lane_running('proxy-lane-a', h.env) == ''


def _review_calls(h, monkeypatch):
    """Records review-cap calls; `reserve` hands back a token so start() holds a real reservation to keep or release."""
    calls = []

    def review(_args, action, *extra):
        if action != 'check':  # the pre-launch cap check is not a reservation event
            calls.append((action, *extra))
        return 'rcpt' if action == 'reserve' else ''
    monkeypatch.setattr(launcher, 'review', review)
    return calls


def test_unknown_custody_keeps_the_review_reservation(h, monkeypatch, capsys):
    """No receipt and no proof the worker is dead (custody retained, rc 76): the review round must stay counted."""
    calls = _review_calls(h, monkeypatch)
    h.panes = None  # tmux blind, worker.lock unheld, no receipt
    assert launcher.start(h.args, h.req, [], []) == launcher.UNKNOWN_CUSTODY_RC == 76
    assert 'custody=retained' in capsys.readouterr().err
    assert calls == [('reserve',)] and 'abandon' not in h.states


def test_live_worker_keeps_the_review_reservation(h, worker, monkeypatch):
    calls = _review_calls(h, monkeypatch)
    h.panes = None
    assert launcher.start(h.args, h.req, [], []) == 0  # STARTED on lock evidence: a started lane keeps its round
    assert calls == [('reserve',)]


def test_proven_dead_worker_releases_the_review_reservation(h, monkeypatch):
    calls = _review_calls(h, monkeypatch)
    h.panes = []  # pane gone, no lock, no receipt, abandon succeeds: definitive pre-receipt exit
    assert launcher.start(h.args, h.req, [], []) == 2
    assert calls == [('reserve',), ('release', 'rcpt')] and 'abandon' in h.states


def test_capacity_stop_receipt_releases_the_review_reservation(h, monkeypatch):
    calls = _review_calls(h, monkeypatch)
    monkeypatch.setattr(launcher, 'await_worker', lambda *_a: ({'rc': 75, 'reason': 'capacity-stop'}, ''))
    assert launcher.start(h.args, h.req, [], []) == 75  # refused before the first segment: no runtime-handoff
    assert calls == [('reserve',), ('release', 'rcpt')]


def test_capacity_stop_after_a_forked_segment_keeps_the_review_reservation(h, monkeypatch):
    calls = _review_calls(h, monkeypatch)
    (h.jobdir / 'runtime-handoff').write_text('')
    monkeypatch.setattr(launcher, 'await_worker', lambda *_a: ({'rc': 75, 'reason': 'capacity-stop'}, ''))
    assert launcher.start(h.args, h.req, [], []) == 75
    assert calls == [('reserve',)]

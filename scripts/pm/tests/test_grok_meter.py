"""Offline Grok proof: real receipt reader, launch decisions, and queue preview."""
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
V2 = PM / 'proxy-launcher-v2'
sys.path.insert(0, str(V2))
import grok_meter as meter
import proxy_launcher as launcher
from proxy_pools import Request

ANCHOR = meter.timestamp(meter.WINDOW_START)
H = meter.HOUR


def stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def launch(ts, lane, issue='UNKNOWN', model='grok-4.7'):
    return f'[{stamp(ts)}] LAUNCH name={lane} ISSUE:{issue} model_alias={model} model_id={model}\n'


def usage(ts, body):
    return f'[{stamp(ts)}] PROXY_AGENT_USAGE model=grok-4.7 {body}\n'


def write_log(root, name, body, ts):
    root.mkdir(exist_ok=True, parents=True)
    path = root / (name + '.log')
    path.write_text(body)
    os.utime(path, (ts, ts))
    return path


@pytest.fixture
def env(tmp_path):
    path = tmp_path / '.claude/state/proxy-caps.env'
    path.parent.mkdir(parents=True)
    path.write_text('GROK_PROXY_CAP=1\n')
    return {'HOME': str(tmp_path), 'GROK_LOG_DIR': str(tmp_path / 'logs'),
            'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs'),
            'PROXY_BURN_V2_CACHE': str(tmp_path / 'cache.json'), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}


def test_receipts_sum_tokens_and_default_missing_once_per_session(env):
    start, root = ANCHOR, meter.log_dir(env)
    write_log(root, 'metered', launch(start, 'metered') +
              usage(start + 1, 'segment=1 input_tokens=10 output_tokens=20 cache_read_input_tokens=30 cache_creation_input_tokens=999') +
              usage(start + 2, 'segment=2 input_tokens=40 output_tokens=50 cache_read_tokens=60'), start + 2)
    write_log(root, 'missing', launch(start + 1, 'missing') + usage(start + 2, 'segment=1 unavailable') +
              usage(start + 3, 'segment=2 unavailable'), start + 3)
    write_log(root, 'no-receipt', launch(start + 1, 'no-receipt'), start + 1)
    write_log(root, 'not-grok', launch(start + 1, 'not-grok', model='gpt-6.2-sol'), start + 1)
    write_log(root, 'old', launch(start - 1, 'old') + usage(start + 1, 'input_tokens=99'), start + 1)
    m = meter.snapshot(env, start + 10)
    assert (m.tokens, m.sessions) == (12_000_210, 3)


@pytest.mark.parametrize('plan,multiplier', [('premium', 1), ('super', 3.75), ('ultra', 12.5)])
def test_plan_pace_eta_and_week_rollover(env, plan, multiplier):
    start, root = ANCHOR, meter.log_dir(env)
    write_log(root, 'paid', launch(start + 1, 'paid') + usage(start + 2, 'input_tokens=50000000'), start + 2)
    settings = {**env, 'GROK_PLAN': plan, 'GROK_WEEK_ALLOWANCE_TOKENS': '100000000'}
    m = meter.snapshot(settings, start + 10 * H)
    assert m.used == pytest.approx(50 / multiplier)
    assert m.linear == pytest.approx(100 * 10 / 168)
    assert m.burn == pytest.approx(5 / multiplier)
    assert m.budget == pytest.approx(100 / 168)
    assert 'ETA ' in m.line() and f'Grok: used {50 / multiplier:.1f}% (1 sessions)' in m.line()
    reset = meter.snapshot(settings, start + meter.WEEK)
    assert (reset.start, reset.sessions, reset.used, reset.burn) == (start + meter.WEEK, 0, 0, 0)


def test_weekly_gate_has_strict_ten_point_slack(env):
    now = ANCHOR + 84 * H  # exactly 50% of the week
    env = {**env, 'GROK_WEEK_ALLOWANCE_TOKENS': '1000'}
    root = meter.log_dir(env)
    for tokens, expected in ((600, ''), (601, 'grok_pace weekly')):
        write_log(root, 'one', launch(now - 60, 'one') + usage(now - 1, f'input_tokens={tokens}'), now - 1)
        assert meter.refusal(env, 'new', now=now) == expected


def test_daily_gate_counts_only_today_ist_and_charges_relaunch_twice(env):
    midnight = meter.timestamp('2026-12-03T00:00:00+05:30')
    now, root = midnight + H, meter.log_dir(env)
    write_log(root, 'yesterday', launch(midnight - 1, 'yesterday', '23456'), midnight - 1)
    write_log(root, 'retry', launch(midnight + 1, 'different-lane', '23456'), midnight + 1)
    for n in range(9):
        ts = midnight + 3 + n
        write_log(root, f'fresh-{n}', launch(ts, f'fresh-{n}') + usage(ts, 'input_tokens=1'), ts)
    m = meter.snapshot(env, now)
    assert m.today == 11
    assert m.cost('fresh-0', '') == m.cost('new-lane', '23456') == 2
    assert m.cost('new-lane', '') == 1
    assert m.refusal('new-lane', '') == ''
    assert m.refusal('fresh-0', '') == 'grok_pace daily'
    assert meter.refusal({**env, 'GROK_DAY_SESSION_CAP': '11'}, 'new-lane', now=now) == 'grok_pace daily'


def test_pending_admission_counts_once_before_and_after_worker_receipt(env):
    now, root = ANCHOR + H, meter.log_dir(env)
    log = root / 'first.log'
    pending = [(now - 2, 'first', '', log)]
    assert meter.snapshot(env, now, pending).today == 1
    write_log(root, 'first', launch(now - 1, 'first'), now - 1)
    assert meter.snapshot(env, now, pending).today == 1


def fresh_cache(env):
    now = time.time()
    Path(env['PROXY_BURN_V2_CACHE']).write_text(json.dumps({
        'version': 1, 'generated_at': now, 'max_age_seconds': 600,
        'pools': {'grok': {'observed_at': now, 'mode': 'cooldown_only', 'soft_live_ceiling': 8}}}))


def evaluate(env, ps='', brief='', continuation=False):
    return launcher.evaluate(Request('pm-ops-tooling', 'grok', 1, brief, env), env=env, name='new',
                             ps_text=ps, continuation=continuation)


def test_v2_direct_applies_dialed_cap_to_exempt_roles_even_with_override(env):
    fresh_cache(env)
    ps = '314 /usr/bin/claude -p --name other --model grok-4.7(high)\n'
    assert evaluate(env).model == 'grok-4.7'
    for override in ('', 'P0:1', 'rajiv:123.456'):
        d = evaluate({**env, 'PROXY_AGENT_CAP_OVERRIDE': override}, ps)
        assert d.reasons == (('grok-4.7', 'grok_pool_cap live=1 cap=1'),)
    assert evaluate({**env, 'GROK_PROXY_CAP': '0'}).model is None
    assert evaluate({**env, 'GROK_PROXY_CAP': 'unreadable'}).model is None


def test_v2_day_gate_and_overrides_and_continuation(env):
    fresh_cache(env)
    stop = {**env, 'GROK_DAY_SESSION_CAP': '0'}
    assert evaluate(stop).reasons == (('grok-4.7', 'grok_pace daily'),)
    assert evaluate(stop, brief='PRIORITY: P0\n').model == 'grok-4.7'
    assert evaluate({**stop, 'PROXY_AGENT_CAP_OVERRIDE': 'P0:123'}).model == 'grok-4.7'
    assert evaluate({**stop, 'PROXY_AGENT_CAP_OVERRIDE': 'rajiv:123.456'}).model == 'grok-4.7'
    assert evaluate({**stop, 'PROXY_AGENT_CAP_OVERRIDE': 'rajiv:invalid'}).model is None
    assert evaluate(stop, continuation=True).model == 'grok-4.7'


def test_v2_unreadable_live_count_refuses_admission(env, monkeypatch):
    fresh_cache(env)
    def fail(*_, **__):
        raise subprocess.CalledProcessError(1, 'ps')
    monkeypatch.setattr(launcher, 'capture', fail)
    with pytest.raises(subprocess.CalledProcessError):
        evaluate(env, None)


def test_v2_pending_reservation_enforces_daily_cap_under_admission_lock(env, tmp_path):
    fresh_cache(env)
    env = {**env, 'GROK_PROXY_CAP': '8', 'GROK_DAY_SESSION_CAP': '1'}
    root = Path(env['PROXY_AGENT_RUN_STATE_DIR'])
    first = root / 'first/active/token'
    first.parent.mkdir(parents=True)
    first.write_text('firsttoken')
    state = root / '.v2-admission'
    req = Request('pm-ops-tooling', 'grok', 1, '', env)
    def choose(name):
        args = SimpleNamespace(dry_run=False, name=name, token=f'{name}token', out=tmp_path / f'{name}.md')
        return launcher.choose(args, req, env, state / f'{name}.json', allow_preempt=False)
    assert choose('first').model == 'grok-4.7'
    assert choose('second').reasons == (('grok-4.7', 'grok_pace daily'),)


def load(name, path, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_drain_applies_same_concurrency_and_pace_to_v2_and_legacy_resumes(env, monkeypatch, tmp_path):
    fresh_cache(env)
    drain = load('grok_test_drain', V2 / 'proxy-queue-drain.py', monkeypatch)
    monkeypatch.setitem(drain._MODS, 'v2', launcher)
    root = Path(env['PROXY_AGENT_RUN_STATE_DIR'])
    run = root / 'queued/manifest.json'
    run.parent.mkdir(parents=True)
    entry = {'name': 'queued', 'model': 'grok-4.7', 'type': 'pm-ops-tooling', 'cwd': str(tmp_path),
             'cmd': 'env PROXY_AGENT_NAME=queued /proxy-agent.sh --resume queued --model grok-4.7', 'priority': 'P2'}
    ps = '314 1 /usr/bin/claude -p --name other --model grok-4.7(high)\n'
    for owner in ({}, {'launcher_v2': 'shim', 'model_arg': 'grok-4.7'}):
        run.write_text(json.dumps({'name': 'queued', 'model': 'grok-4.7', **owner}))
        ok, reason = drain.Capacity(ps, env).headroom(entry)
        assert not ok and ('pool_full:grok' in reason or 'grok_pool_cap' in reason), reason
        assert drain.Capacity('', env).headroom(entry)[0]
        daily = {**env, 'GROK_DAY_SESSION_CAP': '0'}
        ok, reason = drain.Capacity('', daily).headroom(entry)
        assert not ok and 'grok_pace daily' in reason, reason
        assert drain.Capacity('', daily).headroom({**entry, 'priority': 'P0', 'issue': 42})[0]
    assert drain.Capacity(None, env).headroom(entry) == (False, 'ps_unavailable')


def test_worker_meter_keeps_usage_on_quota_and_mirrors_custom_output(env, monkeypatch, tmp_path):
    import proxy_worker as worker
    monkeypatch.chdir(tmp_path)
    cfg = {**env, 'PROXY_AGENT_DISK_WATCH': '0', 'PROXY_LAUNCHER_QUEUE_REPLAY': '1'}
    monkeypatch.setattr(worker, 'by_env', lambda _: cfg)
    monkeypatch.setattr(worker, 'worker_cmd', lambda *_: [])
    monkeypatch.setattr(worker, 'make_prompt', lambda *_: '')
    monkeypatch.setattr(worker.harness_guard, 'make_guard', lambda *_, **__: None)
    monkeypatch.setattr(worker.harness_guard, 'lane_age_s', lambda *_: 0)
    brief = tmp_path / 'brief'
    brief.write_text('ISSUE: #12345\n')
    job = {'name': 'quota', 'type': 'claude', 'token': 'abc', 'model': 'grok-4.7', 'cwd': str(tmp_path),
           'dir': str(tmp_path), 'env': cfg, 'pm_role': False, 'original_brief': str(brief),
           'out': str(tmp_path / 'out.md'), 'log': str(tmp_path / 'out.log'), 'jsonl': str(tmp_path / 'out.jsonl')}
    run = worker.Lane(job, tmp_path / 'job.json')
    def segment(_, _prompt, _out, events, _log):
        events.write_text(json.dumps({'type': 'error', 'status': 402, 'usage': {'cache_read_input_tokens': 125}}) + '\n')
        return 1, 1
    monkeypatch.setattr(run, 'segment', segment)
    cooldown = []
    monkeypatch.setattr(run, 'rotate_or_cool', lambda status, *_: cooldown.append(status))
    assert run.run() == 1 and cooldown == [402]
    assert meter.snapshot(env).tokens == 125
    assert 'route=queue' in (tmp_path / 'out.log').read_text()


def test_hourly_burn_includes_same_local_receipt_estimate(env, monkeypatch, tmp_path):
    helper_dir = tmp_path / '.local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2'
    helper_dir.mkdir(parents=True)
    shutil.copy2(V2 / 'grok_meter.py', helper_dir)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    hourly = load('grok_test_hourly', PM / 'shared-assets/claude/scripts/pm/heartbeat/heartbeat-compose.py', monkeypatch)
    monkeypatch.setattr(hourly, 'burn_status', lambda _: ('*Burn:* existing', {'Claude': 'enforce'}))
    now = datetime.fromtimestamp(ANCHOR + H, timezone.utc)
    assert hourly.hourly_burn(now) == ('*Burn:* existing\nGrok: used 0.0% (0 sessions), burn 0.00 %/h '
                                       'vs budget 0.60 %/h, ETA n/a', {'Claude': 'enforce'})

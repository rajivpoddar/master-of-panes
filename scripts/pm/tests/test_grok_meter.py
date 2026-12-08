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
    assert (m.tokens, m.sessions) == (12_000_309, 3)  # includes post-reset receipt from an older session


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


def test_empirical_projection_uses_live_receipts_and_linear_budget(env):
    now, root = ANCHOR + 84 * H, meter.log_dir(env)
    env = {**env, 'GROK_WEEK_ALLOWANCE_TOKENS': '1000000000'}
    write_log(root, 'one', launch(now - 2 * H, 'one') +
              usage(now - H, 'input_tokens=1000000 output_tokens=0 cache_read_input_tokens=0'), now - H)
    sample = meter.snapshot(env, now, live_names={'one'})
    assert sample.used == pytest.approx(.1)
    assert sample.burn == pytest.approx(.1 / 84)
    assert sample.per_lane_rate == pytest.approx(.05)
    assert sample.refusal(1) == ''
    assert 'over_budget' in sample.refusal(12)


def test_fallback_uses_observed_session_duration_not_a_fixed_hour(env):
    now, root = ANCHOR + 12 * H, meter.log_dir(env)
    write_log(root, 'done', launch(now - 3 * H, 'done') +
              usage(now - H, 'input_tokens=1') +
              f'[{stamp(now - H)}] PROXY_STOP name=done rc=0\n', now - H)
    sample = meter.snapshot(env, now)
    assert sample.per_lane_rate == pytest.approx(100 * 3_000_000 / sample.allowance)
    assert meter.snapshot({**env, 'GROK_DAY_SESSION_CAP': '0'}, now).per_lane_rate == sample.per_lane_rate
    empty = {**env, 'GROK_LOG_DIR': str(root / 'empty')}
    Path(empty['GROK_LOG_DIR']).mkdir()
    assert 'duration missing' in meter.refusal(empty, now=now)


def test_first_launch_after_weekly_reset_uses_prior_session_duration_only_for_rate(env):
    reset = ANCHOR + meter.WEEK
    root = meter.log_dir(env)
    write_log(root, 'previous-week', launch(reset - 3 * H, 'previous-week') +
              usage(reset - H, 'input_tokens=12345'), reset - H)
    env = {**env, 'GROK_WEEK_ALLOWANCE_TOKENS': '1000000000000'}
    sample = meter.snapshot(env, reset + 60)
    assert (sample.sessions, sample.tokens, sample.used) == (0, 0, 0)
    assert sample.per_lane_rate == pytest.approx(100 * 3_000_000 / sample.allowance)
    assert sample.refusal(0) == ''
    # A lane launched before reset can issue another receipt after reset.
    write_log(root, 'cross-reset', launch(reset - 2 * H, 'cross-reset') +
              usage(reset - H, 'input_tokens=100') + usage(reset + 30, 'input_tokens=200'), reset + 30)
    sample = meter.snapshot(env, reset + 60)
    assert sample.tokens == 200


def test_pending_admission_counts_once_before_and_after_worker_receipt(env):
    now, root = ANCHOR + H, meter.log_dir(env)
    log = root / 'first.log'
    pending = [(now - 2, 'first', '', log)]
    assert meter.snapshot(env, now, pending).sessions == 1
    write_log(root, 'first', launch(now - 1, 'first'), now - 1)
    assert meter.snapshot(env, now, pending).sessions == 1


def fresh_cache(env):
    now = time.time()
    env['GROK_WEEK_ALLOWANCE_TOKENS'] = '1000000000000'
    write_log(meter.log_dir(env), 'historical', launch(now - 2 * H, 'historical') +
              usage(now - H, 'input_tokens=1'), now - H)
    Path(env['PROXY_BURN_V2_CACHE']).write_text(json.dumps({
        'version': 1, 'generated_at': now, 'max_age_seconds': 600,
        'pools': {'grok': {'observed_at': now, 'mode': 'receipt_meter'}}}))


def evaluate(env, ps='', brief='', continuation=False):
    return launcher.evaluate(Request('pm-ops-tooling', 'grok', 1, brief, env), env=env, name='new',
                             ps_text=ps, continuation=continuation)


def test_daily_cap_rolling_window_and_pending(env):
    now, root = ANCHOR + 48 * H, meter.log_dir(env)
    for n in range(11):
        write_log(root, str(n), launch(now - n * H, str(n)), now)
    assert meter.daily_refusal(env, now) == ''
    pending = [(now - 1, 'pending', '', root / 'pending.log')]
    assert meter.daily_refusal(env, now, pending) == 'grok_daily_cap launched=12/12'
    write_log(root, 'pending', launch(now, 'pending'), now)
    assert meter.daily_refusal(env, now, pending) == 'grok_daily_cap launched=12/12'
    assert meter.daily_refusal(env, now + 24 * H + 1) == ''
    assert meter.daily_refusal({**env, 'GROK_DAILY_LAUNCH_CAP': '10'}, now) == 'grok_daily_cap launched=12/10'


def test_daily_cap_fail_closed_and_p0_admission(env, monkeypatch):
    fresh_cache(env)
    now = time.time()
    for n in range(11):
        write_log(meter.log_dir(env), str(n), launch(now - n - 1, str(n)), now)
    result = evaluate(env, brief='PRIORITY: P0\n')
    assert result.model is None and result.reasons[0][1] == 'grok_daily_cap launched=12/12'
    assert meter.daily_refusal({**env, 'GROK_LOG_DIR': str(meter.log_dir(env) / 'missing')}) == 'grok_daily_cap unavailable'
    original = Path.open
    def unreadable(path, *args, **kwargs):
        if path.name == '0.log':
            raise PermissionError('unreadable ledger')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', unreadable)
    assert evaluate(env, brief='PRIORITY: P0\n').reasons[0][1] == 'grok_daily_cap unavailable'


def test_v2_grok_ignores_static_caps_for_direct_admission(env):
    fresh_cache(env)
    ps = '314 /usr/bin/claude -p --name other --model grok-4.7(high)\n'
    for cap in ('0', '1', 'unreadable'):
        assert evaluate({**env, 'GROK_PROXY_CAP': cap, 'GROK_DAY_SESSION_CAP': '0',
                         'PROXY_AGENT_TOTAL_CAP': '0'}, ps).model == 'grok-4.7'


def test_v2_direct_and_continuation_both_obey_burn_and_cooldown(env):
    fresh_cache(env)
    stop = {**env, 'GROK_WEEK_ALLOWANCE_TOKENS': '1000'}
    for continuation in (False, True):
        result = evaluate(stop, brief='PRIORITY: P0\n', continuation=continuation)
        assert result.model is None and 'over_budget' in result.reasons[0][1]
    burn = launcher.Burn(env)
    burn.record_cooldown('*', 'grok', 30)
    for continuation in (False, True):
        assert evaluate(env, continuation=continuation).model is None


def test_v2_unreadable_live_count_refuses_admission(env, monkeypatch):
    fresh_cache(env)
    def fail(*_, **__):
        raise subprocess.CalledProcessError(1, 'ps')
    monkeypatch.setattr(launcher, 'capture', fail)
    with pytest.raises(subprocess.CalledProcessError):
        evaluate(env, None)


def test_v2_pending_reservation_projects_in_flight_burn(env, tmp_path):
    fresh_cache(env)
    env = {**env, 'GROK_WEEK_ALLOWANCE_TOKENS': '1500000000', 'GROK_PROXY_CAP': '0'}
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
    assert 'over_budget' in choose('second').reasons[0][1]


def load(name, path, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_drain_applies_pace_to_v2_and_refuses_retired_legacy_resumes(env, monkeypatch, tmp_path):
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
        caps_zero = {**env, 'GROK_PROXY_CAP': '0', 'PROXY_AGENT_TOTAL_CAP': '0'}
        if not owner:
            assert drain.Capacity(ps, caps_zero).headroom(entry) == (False, 'launcher_route_refused:V1 retired; relaunch fresh')
            continue
        assert drain.Capacity(ps, caps_zero).headroom(entry)[0]
        assert drain.Capacity('', caps_zero).headroom(entry)[0]
        over = {**caps_zero, 'GROK_WEEK_ALLOWANCE_TOKENS': '1000'}
        ok, reason = drain.Capacity('', over).headroom(entry)
        assert not ok and 'grok_pace over_budget' in reason, reason
        assert not drain.Capacity('', over).headroom({**entry, 'priority': 'P0', 'issue': 42})[0]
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

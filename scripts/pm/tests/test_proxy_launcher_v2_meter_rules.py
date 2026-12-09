"""Focused provider-meter contracts; fixtures and stubs only, no live switches or inference."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PM / 'proxy-launcher-v2'))
import proxy_burn as meter
import proxy_worker as worker
from proxy_pools import GROK, KIMI, OC, SONNET, Request, decide

NOW = 1_800_000_000
SARVAM = PM / 'shared-assets/claude/scripts/cost/sarvam-usage.py'


def fixture_burn(tmp_path, **pools):
    cache = tmp_path / 'meters.json'
    meter._atomic(cache, {'version': 1, 'generated_at': NOW, 'max_age_seconds': 600, 'pools': pools})
    return meter.Burn({'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}, now=NOW)


def weekly_pace(decision='allow', burn=.1, budget=1.0, pct=50):
    """pool_status stand-in for the dial's per-account weekly/horizon pace; the real one is exercised in
    test_proxy_burn_team_weekly.py. Here the weekly pace is within budget, so these cases still test the 5h meter."""
    return dict(load_horizons=lambda: {}, pool_status=lambda pool, accounts, rows, now, horizons=None: {
        'accounts': [(accounts[0], {'decision': decision, 'burn': burn, 'budget': budget, 'pct': pct,
                                    'reset': NOW + 3600})]})


def route(burn, pin):
    return decide(Request('claude', pin, 1, '', {}), burn, {}, lambda _: False, 0,
                  spark_throughput=lambda _: (False, 'disabled'))


def test_refresh_uses_receipt_meter_and_direct_gate_obeys_pace_and_cooldown(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import grok_meter
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(meter.time, 'time', lambda: NOW)
    logdir = tmp_path / 'logs'
    logdir.mkdir()
    stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    receipt = logdir / 'one.log'
    receipt.write_text(f'[{stamp(NOW-7200)}] LAUNCH name=one model_id=grok-4.7\n'
                       f'[{stamp(NOW-3600)}] PROXY_AGENT_USAGE model=grok-4.7 input_tokens=1\n')
    os.utime(receipt, (NOW, NOW))
    config = tmp_path / 'policy.json'
    config.write_text(json.dumps({'pools': {'grok': {}}}))
    burn = fixture_burn(tmp_path)
    burn.env.update({'HOME': str(tmp_path), 'GROK_LOG_DIR': str(logdir),
                     'GROK_WEEK_ALLOWANCE_TOKENS': '1000000000000'})
    snapshotter = tmp_path / 'snapshot.py'
    snapshotter.write_text('raise SystemExit(0)\n')
    meter.refresh({**burn.env, 'PROXY_BURN_V2_CONFIG': str(config),
                   'PM_BURN_SNAPSHOTTER': str(snapshotter), 'PROXY_BURN_DIAL': str(tmp_path / 'none')})
    assert json.loads(burn.cache.read_text())['pools']['grok']['mode'] == 'receipt_meter'
    assert route(burn, GROK).model == GROK
    assert burn.check('grok', 8)[0]  # no static ceiling
    burn.env['GROK_WEEK_ALLOWANCE_TOKENS'] = '1000'
    assert 'over_budget' in burn.check('grok', 0)[1]
    burn.record_cooldown('*', 'grok', 30)
    assert burn.check('grok', 0) == (False, 'grok_cooldown')


def test_grok_missing_duration_is_unavailable(tmp_path):
    burn = fixture_burn(tmp_path)
    burn.env.update({'HOME': str(tmp_path), 'GROK_LOG_DIR': str(tmp_path / 'empty')})
    assert 'duration missing' in burn.check('grok', 0)[1]


def test_zero_cloud_caps_do_not_gate_any_v2_pool_but_cooldowns_and_spark_do(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(meter, '_team_pin', lambda: 'fixture')
    monkeypatch.setattr(meter.Burn, '_team_exhausted', lambda *_: set())
    sample = {'observed_at': NOW, 'valid_until': NOW + 600, 'budget': 10, 'burn': .1}
    simple = {**sample, 'per_lane_rate': .1}
    windows = {key: sample for key in meter.OC_WINDOWS}
    team = {**simple, 'team_accounts': {meter._team_key('fixture'): {**sample, 'weekly_burn': .1, 'weekly_budget': 10}}}
    burn = fixture_burn(tmp_path, codex=simple, ultra=simple, claude=team,
                        opencode={**simple, 'windows': windows},
                        sarvam={'observed_at': NOW, 'seeded_at': NOW - 1, 'remaining_inr': 100,
                                'est_lane_cost_inr': 1, 'reserve_inr': 0})
    logdir = tmp_path / 'grok'; logdir.mkdir()
    stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    receipt = logdir / 'one.log'
    receipt.write_text(f'[{stamp(NOW-7200)}] LAUNCH name=one model_id=grok-4.7\n'
                       f'[{stamp(NOW-3600)}] PROXY_AGENT_USAGE model=grok-4.7 input_tokens=1\n')
    os.utime(receipt, (NOW, NOW))
    burn.env.update({'HOME': str(tmp_path), 'GROK_LOG_DIR': str(logdir),
                     'GROK_WEEK_ALLOWANCE_TOKENS': '1000000000000',
                     **{k: '0' for k in ('CODEX_PROXY_CAP', 'CLAUDE_PROXY_CAP', 'OPENCODE_PROXY_CAP',
                                         'GROK_PROXY_CAP', 'SARVAM_PROXY_CAP', 'ULTRA_PROXY_CAP',
                                         'PROXY_AGENT_TOTAL_CAP')}})
    models = {'codex': 'gpt-6.1-terra', 'claude': SONNET, 'opencode': OC[0],
              'grok': GROK, 'sarvam': 'sarvam-glm-5.3', 'ultra': 'ultra/claude-sonnet-5-5'}
    for pool, model in models.items():
        assert route(burn, model).model == model, pool
        burn.record_cooldown('*', pool, 30)
        assert route(burn, model).model is None, pool
    spark = Request('claude', 'inkling-2-mini', 1, '', {})
    decision = decide(spark, burn, {'spark': 1}, lambda _: True, 1,
                      spark_throughput=lambda _: (True, 'ok'))
    assert decision.model is None and decision.reasons[0][1] == 'spark_full'


def test_refresh_unseeded_sarvam_is_disabled_not_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(meter, 'POOLS', ('sarvam',))
    monkeypatch.setattr(meter.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1))
    config = tmp_path / 'policy.json'
    cache = tmp_path / 'cache.json'
    env = {'PROXY_BURN_V2_CONFIG': str(config), 'PROXY_BURN_V2_CACHE': str(cache)}
    config.write_text(json.dumps({'pools': {'sarvam': {'credit_seed': None}}}))
    assert meter.refresh(env) == 0
    assert json.loads(cache.read_text())['pools']['sarvam'] == {'error': 'sarvam_credit_seed_unset'}
    assert meter.Burn(env).check('sarvam', 0)[0] is False
    config.write_text(json.dumps({'pools': {'sarvam': {'credit_seed': 'invalid'}}}))
    assert meter.refresh(env) == 1
    assert json.loads(cache.read_text())['pools']['sarvam'] == {'error': 'sarvam_credit_seed_invalid'}


def test_refresh_keeps_subscription_pacing_with_unverified_sarvam_gaps(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(meter.time, 'time', lambda: NOW)
    pin = tmp_path / '.claude/state/proxy-claude-account-pin'
    pin.parent.mkdir(parents=True)
    pin.write_text('fixture')
    ledger = pin.with_name('sarvam-usage-ledger.jsonl')
    ledger.write_text(''.join(json.dumps({'v': 3, 'gap': {'lane': lane, 'seen': seen,
        'kinds': {'unverified': {'sarvam-glm-5.3': None}}}}) + '\n' for lane, seen in (
            ('gap-b', '2027-01-15T08:00:00Z'), ('pre-seed', '2027-01-14T08:00:00Z'),
            ('gap-a', '2027-01-15T08:00:00Z'))))
    transcripts = tmp_path / 'transcripts'
    transcripts.mkdir()  # persisted gaps, no transcripts available to reconcile them
    end = NOW + 7200
    rows = {'claude:fixture:weekly': {'ts': NOW, 'pct': 12, 'reset': end},
            'claude:fixture:session': {'ts': NOW, 'pct': 8, 'reset': end}}
    monkeypatch.setattr(meter, '_switcher', lambda _: SimpleNamespace(
        claude_files=lambda **_: [{'email': 'fixture', 'disabled': False}],
        reserved=lambda: set(), readback_account=lambda _: True))
    def pool_status(pool, accounts, *_):
        return {'accounts': [(accounts[0], {'decision': 'allow', 'ts': NOW, 'pct': 50,
                                           'reset': end, 'burn': .2, 'budget': 1.0})]}
    shared = SimpleNamespace(LOG=str(tmp_path / 'history'), read_latest=lambda _: rows,
                             model_pool=lambda model: 'codex' if model.startswith('gpt') else 'claude',
                             read_config=lambda _: {}, bindings=lambda model, _: (
                                 ('codex', ['codex-fixture']) if model.startswith('gpt') else ('claude', ['fixture'])),
                             load_horizons=dict, active_horizon=lambda *_: None, pool_status=pool_status)
    dial = SimpleNamespace(load_shared=lambda: shared, CONFIG='unused')
    load_module = meter._module
    monkeypatch.setattr(meter, '_module', lambda path, name: dial if name == 'v2_dial' else load_module(path, name))
    monkeypatch.setattr(meter.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0))
    sample = {'observed_at': NOW, 'valid_until': end, 'burn': .3, 'budget': 1}
    subscription = meter._subscription
    monkeypatch.setattr(meter, '_subscription', lambda pool, *args: (
        subscription(pool, *args) if pool == 'codex' else dict(sample)))
    monkeypatch.setattr(meter, '_opencode', lambda *_: {
        'observed_at': NOW, 'windows': {k: sample for k in meter.OC_WINDOWS}})
    cfg = tmp_path / 'config.json'
    cfg.write_text(json.dumps({'pools': {
        **{pool: {'per_lane_rate': .1} for pool in meter.POOLS},
        'claude': {'model': SONNET, 'per_lane_rate': .1},
        'codex': {'model': 'gpt-6.1-terra', 'per_lane_rate': .1},
        'sarvam': {'credit_seed': {'inr': 100, 'observed_at': NOW - 60}},
    }}))
    burn = fixture_burn(tmp_path, sarvam={'observed_at': NOW, 'seeded_at': NOW - 60, 'remaining_inr': 100})
    burn.env.update(PROXY_BURN_V2_CONFIG=str(cfg), PROXY_SARVAM_USAGE=str(SARVAM),
                    SARVAM_USAGE_TRANSCRIPTS=str(transcripts))
    rc = meter.refresh(burn.env)
    pools = json.loads(burn.cache.read_text())['pools']
    assert pools['claude']['team_accounts'][meter._team_key('fixture')]['burn'] == pytest.approx(8 / 3)
    assert pools['codex']['burn'] == .2
    assert all('error' not in data for pool, data in pools.items() if pool != 'sarvam')
    assert route(burn, SONNET).model == SONNET
    assert route(burn, 'gpt-6.1-terra').model == 'gpt-6.1-terra'
    assert rc == 0
    reason = 'sarvam_usage_unverified: gap-a, gap-b'
    assert pools['sarvam'] == {'error': reason}  # no previous balance or estimated zero survives
    sarvam = route(burn, 'sarvam-glm-5.3')
    assert sarvam.model is None and sarvam.preempt is None
    assert sarvam.reasons == (('sarvam-glm-5.3', reason),)


def test_idle_session_window_is_not_a_missing_meter():
    # The usage endpoint emits no 5h row while no window is open; a fresh weekly row proves the account is idle.
    weekly = {'ts': NOW, 'pct': 61, 'reset': NOW + 86400}
    rows = {'claude:ultra-x:weekly': weekly}
    assert meter._session(rows, 'claude:ultra-x:session', NOW, 600) == (NOW, NOW + 86400)
    # An older session row at 100% from a closed window does not block an idle account.
    old = {'ts': NOW - 7200, 'pct': 100, 'reset': NOW - 60}
    assert meter._session({**rows, 'claude:ultra-x:session': old}, 'claude:ultra-x:session', NOW, 600)[0] == NOW
    # A current session row at 90% still blocks, and a stale weekly row proves nothing.
    busy = {'ts': NOW, 'pct': 95, 'reset': NOW + 3600}
    with pytest.raises(meter.MeterUnavailable, match='session_unavailable_or_at_90'):
        meter._session({**rows, 'claude:ultra-x:session': busy}, 'claude:ultra-x:session', NOW, 600)
    with pytest.raises(meter.MeterUnavailable, match='session_missing'):
        meter._session({'claude:ultra-x:weekly': {**weekly, 'ts': NOW - 7200}}, 'claude:ultra-x:session', NOW, 600)


def test_opencode_requires_all_three_and_uses_tightest_measured_window(tmp_path):
    samples = [dict(window=name, ts=NOW, pct=pct, reset=None if hrs is None else NOW + hrs * 3600,
                    status='ok', decision='idle' if pct == 0 else 'allow', burn=burn)
               for name, pct, hrs, burn in [('rolling', 0, None, None), ('weekly', 20, 100, .10),
                                            ('monthly', 60, 400, .05)]]
    dial = SimpleNamespace(opencode_status=lambda *_: {'windows': samples})
    data = meter._opencode(dial, None, NOW, 600)
    assert data['windows']['rolling']['budget'] == 20
    burn = fixture_burn(tmp_path, opencode={**data, 'per_lane_rate': .03})
    assert route(burn, OC[0]).model == OC[0]
    assert burn.check('opencode', 1) == (False, 'over_budget window=monthly burn=0.1100 ceiling=0.1000')
    burn.record_cooldown('*', 'opencode', 30)
    assert route(burn, 'opencode-go').model is None
    samples.pop()
    with pytest.raises(meter.MeterUnavailable, match='opencode_windows_missing'):
        meter._opencode(dial, None, NOW, 600)


def test_team_measures_5h_not_weekly_then_switches_to_max_verified_headroom(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    pin_file = tmp_path / '.claude/state/proxy-claude-account-pin'
    pin_file.parent.mkdir(parents=True)
    pin_file.write_text('over')
    pcts = {'over': (60, 80), 'fits': (15, 20), 'best': (10, 10), 'reserve': (0, 0), 'unknown': (20, 20)}
    calls = []

    def inventory(**_):
        return [{'email': email, 'disabled': email != pin_file.read_text()} for email in pcts]

    def switch(best, current, rows, dry):
        assert (current, dry) == ('over', False)
        calls.append(best)
        pin_file.write_text(best)
        return 0

    fake = SimpleNamespace(claude_files=inventory, reserved=lambda: {'reserve'}, read_exhausted=lambda _: {},
                           readback_account=lambda pin: pin == pin_file.read_text(), switch=switch, PIN=str(pin_file))
    monkeypatch.setattr(meter, '_switcher', lambda _: fake)
    rows = {}
    history = []
    for email, (then, pct) in pcts.items():
        key = f'claude:{email}:session'
        rows[key] = {'key': key, 'pct': pct, 'ts': NOW, 'reset': NOW + 1800}
        # A large weekly PERCENTAGE is not a veto on a replacement; only its weekly PACE is (weekly_pace() is within budget).
        rows[f'claude:{email}:weekly'] = {'pct': 98, 'ts': NOW, 'reset': NOW + 3600}
        if email != 'unknown':
            history.append({**rows[key], 'pct': then, 'ts': NOW - 1800})
    logfile = tmp_path / 'history.jsonl'
    logfile.write_text(''.join(json.dumps(r) + '\n' for r in history))
    mod = SimpleNamespace(LOG=str(logfile), model_pool=lambda _: 'claude', read_config=lambda _: {},
                          bindings=lambda *_: ('claude', ['over']), **weekly_pace())
    data = meter._team({'model': 'sonnet'}, mod, SimpleNamespace(CONFIG='unused'), rows, NOW, 600, NOW, {})
    burn = fixture_burn(tmp_path, claude={**data, 'per_lane_rate': 1})
    assert not burn.check('claude', 0)[0]  # measured 40, +1 lane exceeds the 40pp/h ceiling
    assert burn.team_rotation_preview(0) == (True, 'team_rotation_available')
    assert route(burn, SONNET).model is None and not calls and pin_file.read_text() == 'over'
    real = decide(Request('claude', SONNET, 1, '', {}), burn, {}, lambda _: False, 0,
                  spark_throughput=lambda _: (False, 'disabled'), rotate_team=burn.rotate_team)
    assert real.model == SONNET and calls == ['best']
    assert burn.check('claude', 0) == (True, 'burn=1.0000 ceiling=180.0000')
    for pin in ('best', 'fits'):
        burn.record_team_cooldown(pin, 60)
    assert burn.check('claude', 0) == (False, 'team_account_exhausted')
    assert burn.team_rotation_preview(0) == (True, 'team_rotation_available')  # recent window estimate
    burn.record_team_cooldown('unknown', 60)
    assert burn.team_rotation_preview(0) == (False, 'no_team_account_with_measured_headroom')


def test_team_uses_session_average_and_idle_weekly_sample_without_history(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    pin = tmp_path / '.claude/state/proxy-claude-account-pin'
    pin.parent.mkdir(parents=True)
    pin.write_text('fixture')
    helper = SimpleNamespace(claude_files=lambda **_: [{'email': 'fixture', 'disabled': False}],
                             reserved=lambda: set(), readback_account=lambda _: True)
    monkeypatch.setattr(meter, '_switcher', lambda _: helper)
    mod = SimpleNamespace(LOG=str(tmp_path / 'no-history'), model_pool=lambda _: 'claude',
                          read_config=lambda _: {}, bindings=lambda *_: ('claude', ['fixture']), **weekly_pace())
    rows = {'claude:fixture:weekly': {'ts': NOW, 'pct': 12, 'reset': NOW + 3 * 86400},
            'claude:fixture:session': {'ts': NOW, 'pct': 8, 'reset': NOW + 2 * 3600}}
    def sample():
        return meter._team({'model': 'sonnet'}, mod, SimpleNamespace(CONFIG='unused'), rows, NOW, 600, NOW, {})
    data = sample()['team_accounts'][meter._team_key('fixture')]
    assert data['burn'] == pytest.approx(8 / 3)
    burn = fixture_burn(tmp_path, claude={'per_lane_rate': .1, **sample()})
    assert burn.check('claude', 0)[0]
    session = rows.pop('claude:fixture:session')
    assert sample()['team_accounts'][meter._team_key('fixture')]['burn'] == 0
    rows['claude:fixture:session'] = session
    session['reset'] = NOW + 4 * 3600 + 55 * 60
    assert sample()['team_accounts'][meter._team_key('fixture')]['burn'] == pytest.approx(8 / .25)
    early = fixture_burn(tmp_path, claude={'per_lane_rate': .1, **sample()})
    assert early.check('claude', 0)[1].startswith('over_budget ')
    session['reset'] = NOW + 2 * 3600
    Path(mod.LOG).write_text(json.dumps({'key': 'claude:fixture:session', 'ts': NOW - 300,
                                         'pct': 7, 'reset': session['reset']}) + '\n')
    older = fixture_burn(tmp_path, claude={'per_lane_rate': .1, **sample()})
    assert older.check('claude', 0)[0]  # five minutes of history in an older window
    rows['claude:fixture:weekly']['pct'] = 100
    assert sample()['team_accounts'][meter._team_key('fixture')]['error'] == 'team_weekly_exhausted'
    rows['claude:fixture:weekly'].update(pct=12, ts=NOW - 601)
    assert sample()['team_accounts'][meter._team_key('fixture')]['error'] == 'team_weekly_sample_unknown'
    rows['claude:fixture:weekly'].update(ts=NOW, reset=NOW + 3 * 86400)
    rows['claude:fixture:session']['reset'] = NOW + 6 * 3600
    assert sample()['team_accounts'][meter._team_key('fixture')]['error'] == 'pace_history_unavailable'
    rows['claude:fixture:session']['reset'] = NOW + 2 * 3600
    rows['claude:fixture:session']['pct'] = 100
    assert sample()['team_accounts'][meter._team_key('fixture')]['error'] == 'window_exhausted'
    rows['claude:fixture:session']['pct'] = 8
    Path(mod.LOG).write_text(json.dumps({'key': 'claude:fixture:session', 'ts': NOW - 1800,
                                         'pct': 9, 'reset': NOW + 2 * 3600}) + '\n')
    assert sample()['team_accounts'][meter._team_key('fixture')]['error'] == 'pace_history_unavailable'


def test_team_treats_stale_historical_5h_row_as_idle(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    pin = tmp_path / '.claude/state/proxy-claude-account-pin'
    pin.parent.mkdir(parents=True)
    pin.write_text('fixture')
    helper = SimpleNamespace(claude_files=lambda **_: [{'email': 'fixture', 'disabled': False}],
                             reserved=lambda: set(), readback_account=lambda _: True)
    monkeypatch.setattr(meter, '_switcher', lambda _: helper)
    mod = SimpleNamespace(LOG=str(tmp_path / 'no-history'), model_pool=lambda _: 'claude',
                          read_config=lambda _: {}, bindings=lambda *_: ('claude', ['fixture']), **weekly_pace())
    key = meter._team_key('fixture')
    rows = {'claude:fixture:weekly': {'ts': NOW, 'pct': 0, 'reset': NOW + 7 * 86400},
            'claude:fixture:session': {'ts': NOW - 4 * 86400, 'pct': 63, 'reset': NOW - 4 * 86400 + 3600}}
    def sample():
        return meter._team({'model': 'sonnet'}, mod, SimpleNamespace(CONFIG='unused'), rows, NOW, 600, NOW, {})
    # Freshly reset idle account: the provider omits the 5h row but the log keeps a 4-day-old one.
    assert sample()['team_accounts'][key]['burn'] == 0
    # A session row with no numeric timestamp is also idle, not unknown.
    rows['claude:fixture:session'] = {'pct': 63, 'reset': NOW - 3600}
    assert sample()['team_accounts'][key]['burn'] == 0
    # A fresh weekly row does not hide a stale-by-refresh session that is NOT older than it.
    rows['claude:fixture:session'] = {'ts': NOW - 601, 'pct': 8, 'reset': NOW + 2 * 3600}
    rows['claude:fixture:weekly']['ts'] = NOW - 601
    assert sample()['team_accounts'][key]['error'] == 'team_weekly_sample_unknown'
    rows['claude:fixture:weekly']['ts'] = NOW
    rows['claude:fixture:session'] = {'ts': NOW, 'pct': 8, 'reset': NOW + 2 * 3600}
    assert sample()['team_accounts'][key]['burn'] == pytest.approx(8 / 3)  # a current row still measures


def test_sarvam_deducts_published_per_token_usage_from_seed_and_402_zeroes(tmp_path, monkeypatch):
    collector = meter._module(SARVAM, 'sarvam_test')
    transcripts = tmp_path / 'logs'
    transcripts.mkdir()
    ledger = tmp_path / 'ledger.jsonl'
    path = transcripts / 'lane.jsonl'
    path.with_suffix('.log').write_text('LAUNCH name=fixture model_alias=sarvam-glm-5.3\n')
    path.write_text(json.dumps({'type': 'result', 'timestamp': '2027-01-15T08:00:00Z', 'session_id': 's',
                                'uuid': 'once', 'model_usage_since_last_result': {'glm5.3': {
                                    'inputTokens': 500_000, 'cacheCreationInputTokens': 500_000,
                                    'cacheReadInputTokens': 1_000_000, 'outputTokens': 1_000_000}}},
                               separators=(',', ':')) + '\n')  # ₹126 input + ₹20 cached + ₹390 output
    os.utime(path, (NOW, NOW))
    monkeypatch.setattr(meter, '_module', lambda *_: SimpleNamespace(
        seed_spend=lambda start, stop, **kw: collector.seed_spend(start, stop, ledger=ledger, **kw)))
    env = {'SARVAM_USAGE_TRANSCRIPTS': str(transcripts), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}
    seed = {'credit_seed': {'inr': 600, 'observed_at': NOW - 5}}
    with pytest.raises(meter.MeterUnavailable, match='sarvam_credit_seed_unset'):
        meter._sarvam({}, env, NOW)
    data = meter._sarvam(seed, env, NOW)
    assert data['remaining_inr'] == 64
    burn = fixture_burn(tmp_path, sarvam=data)
    assert burn.check('sarvam', 0) == (True, 'estimated_remaining_inr=64.0000')
    assert route(burn, KIMI).reasons == ((KIMI, 'provisioned_throughput_unpriced'),)
    assert not burn.check('sarvam', 1)[0]
    burn.record_sarvam_usage()
    assert burn.check('sarvam', 0) == (False, 'sarvam_awaiting_usage_settlement')
    lane = worker.Lane.__new__(worker.Lane)
    lane.job, lane.env = {'model': 'sarvam-glm-5.3'}, burn.env
    monkeypatch.setattr(worker, 'Burn', lambda _: burn)
    with (tmp_path / 'worker.log').open('w') as log:
        lane.rotate_or_cool(402, 20, '', log)
    assert burn.check('sarvam', 0) == (False, 'sarvam_balance_zero')
    assert burn.cooldown('sarvam-105b', 'sarvam') == f'cooldown_until={NOW + 20}'
    after_cooldown = meter.Burn(burn.env, now=NOW + 21)
    assert not after_cooldown.cooldown('sarvam-105b', 'sarvam')
    assert after_cooldown.check('sarvam', 0) == (False, 'sarvam_balance_zero')
    assert meter._sarvam(seed, env, NOW + 21)['remaining_inr'] == 0
    new_seed = {'credit_seed': {'inr': 20, 'observed_at': NOW + 21}}
    assert meter._sarvam(new_seed, env, NOW + 22)['remaining_inr'] == 20
    assert route(burn, KIMI).reasons == ((KIMI, 'provisioned_throughput_unpriced'),)


SIZED = {'seeded_at': NOW - 5, 'remaining_inr': 300.0, 'est_lane_cost_inr': 50, 'reserve_inr': 100}


def sized_burn(tmp_path, *, sample_at=NOW, now=NOW, **over):
    cache = tmp_path / 'meters.json'
    data = {**SIZED, 'observed_at': sample_at, **over}
    meter._atomic(cache, {'version': 1, 'generated_at': now, 'max_age_seconds': 600, 'pools': {'sarvam': data}})
    return meter.Burn({'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}, now=now)


def test_sarvam_sized_finished_lane_no_longer_blocks_while_headroom_remains(tmp_path):
    burn = sized_burn(tmp_path)
    burn.record_sarvam_usage()  # one lane finished since the NOW sample
    # 300 - (0 live + 1 finished + 1 new) * 50 - 100 reserve = 100 > 0: admitted, finished lane charged.
    assert burn.check('sarvam', 0) == (True, 'estimated_remaining_inr=300.0000 spare_inr=100.0000 finished_since_sample=1')
    assert burn.check('sarvam', 1) == (True, 'estimated_remaining_inr=300.0000 spare_inr=50.0000 finished_since_sample=1')
    assert route(burn, KIMI).reasons == ((KIMI, 'provisioned_throughput_unpriced'),)  # Kimi K3 stays off


def test_sarvam_sized_finished_lanes_still_charged_and_refuse_at_zero_headroom(tmp_path):
    burn = sized_burn(tmp_path)
    for _ in range(2):
        burn.record_sarvam_usage()
    assert burn.check('sarvam', 0)[0] is True  # 300 - 3*50 - 100 = 50
    # live + finished + 1 = 4 lanes -> 300 - 200 - 100 = 0 <= 0: refuse.
    assert burn.check('sarvam', 1) == (False, 'sarvam_credit_reserved credit_inr=300.0000 lanes=4 cost=50 reserve=100')
    burn.record_sarvam_usage()
    assert burn.check('sarvam', 0) == (False, 'sarvam_credit_reserved credit_inr=300.0000 lanes=4 cost=50 reserve=100')
    assert route(burn, KIMI).reasons == ((KIMI, 'provisioned_throughput_unpriced'),)


def test_sarvam_sized_new_balance_sample_absorbs_finished_lanes(tmp_path):
    burn = sized_burn(tmp_path)
    for _ in range(3):
        burn.record_sarvam_usage()
    assert burn.check('sarvam', 0)[0] is False
    later = sized_burn(tmp_path, sample_at=NOW + 10, now=NOW + 10)  # refresh ran after those lanes finished
    assert later.check('sarvam', 0) == (True, 'estimated_remaining_inr=300.0000 spare_inr=150.0000 finished_since_sample=0')
    later.record_sarvam_usage()  # a lane finishing after the new sample is charged again
    assert later.check('sarvam', 0) == (True, 'estimated_remaining_inr=300.0000 spare_inr=100.0000 finished_since_sample=1')
    state = json.loads(later.cooldowns.read_text())
    assert state['sarvam_finished'] == [NOW, NOW, NOW, NOW + 10] and state['sarvam']['usage_changed_at'] == NOW + 10


def test_sarvam_sized_zero_balance_and_bad_state_still_fail_closed_and_stamps_are_pruned(tmp_path):
    burn = sized_burn(tmp_path)
    burn.record_sarvam_usage(exhausted=True, seconds=20)
    assert burn.check('sarvam', 0) == (False, 'sarvam_balance_zero')
    old = meter.Burn(burn.env, now=NOW + 3 * 86400)
    old.record_sarvam_usage()
    assert json.loads(old.cooldowns.read_text())['sarvam_finished'] == [NOW + 3 * 86400]
    old.cooldowns.write_text(json.dumps({'sarvam': {}, 'sarvam_finished': ['x']}))
    assert sized_burn(tmp_path).check('sarvam', 0) == (False, 'cache_unavailable')


def test_sarvam_unsized_keeps_serial_settlement_guard(tmp_path):
    burn = sized_burn(tmp_path, est_lane_cost_inr=None)
    assert burn.check('sarvam', 0)[0] is True
    burn.record_sarvam_usage()
    assert burn.check('sarvam', 0) == (False, 'sarvam_awaiting_usage_settlement')


def _weekly_entry(weekly_burn=7.7, weekly_budget=.28, observed_at=NOW, valid_until=NOW + 600, drop=()):
    entry = {'observed_at': observed_at, 'valid_until': valid_until, 'burn': .1, 'budget': 10,
             'weekly_burn': weekly_burn, 'weekly_budget': weekly_budget}
    for key in drop:
        entry.pop(key)
    return entry


def _weekly_burn(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(meter, '_team_pin', lambda: 'fixture')
    team = {'observed_at': NOW, 'valid_until': NOW + 600, 'per_lane_rate': .1,
            'team_accounts': {meter._team_key('fixture'): _weekly_entry(**kw)}}
    return fixture_burn(tmp_path, claude=team)


def test_team_weekly_over_reads_the_published_weekly_pace(tmp_path, monkeypatch):
    assert _weekly_burn(tmp_path, monkeypatch).team_weekly_over() is True
    assert _weekly_burn(tmp_path, monkeypatch, weekly_burn=0.1).team_weekly_over() is False
    assert _weekly_burn(tmp_path, monkeypatch, weekly_burn=0.28, weekly_budget=0.28).team_weekly_over() is False  # equal is not over
    burn = _weekly_burn(tmp_path, monkeypatch, weekly_burn=0.1)
    assert burn.check('claude', 0)[0]  # the ordering hint publishes nothing that gates admission
    assert _weekly_burn(tmp_path, monkeypatch).check('claude', 0)[0] is False  # weekly-over admission refuses, as main does


def test_team_weekly_over_is_false_for_stale_expired_or_missing_meters(tmp_path, monkeypatch):
    assert _weekly_burn(tmp_path, monkeypatch, observed_at=NOW - 601).team_weekly_over() is False
    assert _weekly_burn(tmp_path, monkeypatch, valid_until=NOW).team_weekly_over() is False
    assert _weekly_burn(tmp_path, monkeypatch, weekly_budget=0).team_weekly_over() is False
    assert _weekly_burn(tmp_path, monkeypatch, drop=('weekly_burn',)).team_weekly_over() is False
    assert fixture_burn(tmp_path, ultra={'per_lane_rate': 1}).team_weekly_over() is False  # no claude meter at all


def test_team_publishes_weekly_pace_from_pool_status(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    pin = tmp_path / '.claude/state/proxy-claude-account-pin'
    pin.parent.mkdir(parents=True)
    pin.write_text('fixture')
    monkeypatch.setattr(meter, '_switcher', lambda _: SimpleNamespace(
        claude_files=lambda **_: [{'email': 'fixture', 'disabled': False}], reserved=lambda: set(), readback_account=lambda _: True))
    mod = SimpleNamespace(LOG=str(tmp_path / 'no-history'), model_pool=lambda _: 'claude', read_config=lambda _: {},
                          bindings=lambda *_: ('claude', ['fixture']), **weekly_pace())
    rows = {'claude:fixture:weekly': {'ts': NOW, 'pct': 12, 'reset': NOW + 3 * 86400},
            'claude:fixture:session': {'ts': NOW, 'pct': 8, 'reset': NOW + 2 * 3600}}
    data = meter._team({'model': 'sonnet'}, mod, SimpleNamespace(CONFIG='unused'), rows, NOW, 600, NOW, {})
    key = meter._team_key('fixture')
    entry = data['team_accounts'][key]
    assert entry['weekly_burn'] == 0.1 and entry['weekly_budget'] == 1.0
    burn = fixture_burn(tmp_path, claude={'per_lane_rate': .1, **data})
    assert burn.team_weekly_over() is False


def test_old_lanes_inside_anchor_window_do_not_add_per_lane_rate():
    """9 old live lanes (started before the measured-burn anchor, already counted by the measurement) + new lane admits;
    9 lanes launched inside the anchor window means every one is unreflected: refuse. (Incident: ultra weekly 23%->39% over
    12h; 1.9646 measured + 10*0.08 = 2.7646 > 2.7598 ceiling.)"""
    d = {'observed_at': NOW, 'burn': 1.9646, 'budget': 2.7598, 'per_lane_rate': 0.08, 'valid_until': NOW + 3600}
    anchor = NOW - 3600
    old_lanes = [anchor - 3600] * 9
    effective, budget = meter.Burn._pressure(d, 0.08, 9, NOW, 600, lane_starts=old_lanes, anchor_ts=anchor)
    assert effective == pytest.approx(1.9646 + 0.08) and effective <= budget
    in_window = [anchor + 60] * 9
    effective, budget = meter.Burn._pressure(d, 0.08, 9, NOW, 600, lane_starts=in_window, anchor_ts=anchor)
    assert effective == pytest.approx(1.9646 + 10 * 0.08) and effective > budget
    unknown = [None] * 9  # unprovable start counts as in-window (conservative)
    effective, _ = meter.Burn._pressure(d, 0.08, 9, NOW, 600, lane_starts=unknown, anchor_ts=anchor)
    assert effective == pytest.approx(1.9646 + 10 * 0.08)
    # no anchor known: conservative fallback, everyone counts
    effective, _ = meter.Burn._pressure(d, 0.08, 9, NOW, 600, lane_starts=old_lanes, anchor_ts=None)
    assert effective == pytest.approx(1.9646 + 10 * 0.08)

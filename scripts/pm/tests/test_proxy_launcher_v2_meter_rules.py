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


def route(burn, pin):
    return decide(Request('claude', pin, 1, '', {}), burn, {}, lambda _: False, 0,
                  spark_throughput=lambda _: (False, 'disabled'))


def test_refresh_does_not_run_installed_grok_tui_and_cooldown_still_wins(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(meter.time, 'time', lambda: NOW)
    log = tmp_path / 'usage.jsonl'
    log.touch()
    probe = tmp_path / '.claude/scripts/grok-weekly-usage.sh'
    probe.parent.mkdir(parents=True)
    probe.write_text('#!/bin/bash\nprintf called > "$HOME/grok-tui-started"\n')
    probe.chmod(0o755)
    snapshotter = tmp_path / 'snapshot.py'
    snapshotter.write_text('raise SystemExit(0)\n')
    config = tmp_path / 'policy.json'
    config.write_text(json.dumps({'pools': {'grok': {'per_lane_rate': .02}}}))
    # An otherwise admissible reading from the retired TUI may still be fresh.
    burn = fixture_burn(tmp_path, grok={'observed_at': NOW, 'valid_until': NOW + 3600,
                                       'pct': 42, 'burn': .5, 'budget': 58, 'per_lane_rate': .02})
    unavailable = ((GROK, 'grok_weekly_usage_unavailable'),)
    assert route(burn, GROK).reasons == unavailable
    meter.refresh({**burn.env, 'HOME': str(tmp_path), 'PROXY_BURN_V2_CONFIG': str(config),
                   'PM_BURN_SNAPSHOTTER': str(snapshotter), 'PROXY_BURN_DIAL': str(tmp_path / 'no-dial.py'),
                   'PROXY_BURN_SNAPSHOT': str(log)})
    assert not (tmp_path / 'grok-tui-started').exists()
    assert log.read_text() == ''
    # Without a usable meter Grok is admitted on cooldown plus a soft concurrency ceiling (default 8).
    assert json.loads(burn.cache.read_text())['pools']['grok'] == {
        'observed_at': NOW, 'mode': 'cooldown_only', 'soft_live_ceiling': 8}
    assert route(burn, GROK).model == GROK
    assert burn.check('grok', 7) == (True, 'grok_cooldown_only live=7 ceiling=8')
    assert burn.check('grok', 8) == (False, 'grok_pool_cap live=8 cap=8')
    assert meter.Burn({**burn.env, 'GROK_PROXY_CAP': '9'}, now=NOW).check('grok', 8) == (
        False, 'grok_soft_ceiling live=8 ceiling=8')
    burn.record_cooldown('*', 'grok', 30)
    assert route(burn, GROK).reasons == ((GROK, f'cooldown_until={NOW + 30}'),)
    assert burn.check('grok', 0) == (False, 'grok_cooldown')


def test_grok_ceiling_must_be_a_positive_int(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(meter.time, 'time', lambda: NOW)
    log = tmp_path / 'usage.jsonl'
    log.touch()
    snapshotter = tmp_path / 'snapshot.py'
    snapshotter.write_text('raise SystemExit(0)\n')
    config = tmp_path / 'policy.json'
    config.write_text(json.dumps({'pools': {'grok': {'soft_live_ceiling': 0}}}))
    burn = fixture_burn(tmp_path)
    meter.refresh({**burn.env, 'HOME': str(tmp_path), 'PROXY_BURN_V2_CONFIG': str(config),
                   'PM_BURN_SNAPSHOTTER': str(snapshotter), 'PROXY_BURN_DIAL': str(tmp_path / 'no-dial.py'),
                   'PROXY_BURN_SNAPSHOT': str(log)})
    assert json.loads(burn.cache.read_text())['pools']['grok'] == {'error': 'grok_weekly_usage_unavailable'}
    assert burn.check('grok', 0) == (False, 'grok_weekly_usage_unavailable')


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
        # A large weekly percentage is not a weekly pace veto on a replacement.
        rows[f'claude:{email}:weekly'] = {'pct': 98, 'ts': NOW, 'reset': NOW + 3600}
        if email != 'unknown':
            history.append({**rows[key], 'pct': then, 'ts': NOW - 1800})
    logfile = tmp_path / 'history.jsonl'
    logfile.write_text(''.join(json.dumps(r) + '\n' for r in history))
    mod = SimpleNamespace(LOG=str(logfile), model_pool=lambda _: 'claude', read_config=lambda _: {},
                          bindings=lambda *_: ('claude', ['over']))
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
    assert burn.team_rotation_preview(0) == (False, 'no_team_account_with_measured_headroom')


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
        seed_spend=lambda start, stop, *, root: collector.seed_spend(start, stop, root=root, ledger=ledger)))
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

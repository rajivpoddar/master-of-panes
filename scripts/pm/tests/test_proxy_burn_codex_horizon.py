"""Codex launcher budget uses burn-horizons.json the same way the dial does.

No provider calls. The horizon file is a temp fixture; load_horizons and
active_horizon are the real proxy-burn-shadow functions.
"""
import datetime as dt
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

PM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PM / 'proxy-launcher-v2'))
from proxy_burn import Burn, _subscription

SHADOW = PM / 'shared-assets/claude/scripts/proxy-burn-shadow.py'
NOW = 1_000_000
RESET = NOW + 100 * 3600  # weekly reset is 100h out
PCT = 62.0  # 38 points left; 38h horizon => 1.0 %/h


def _iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _shadow():
    spec = importlib.util.spec_from_file_location('codex_horizon_shadow', SHADOW)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _weekly_budget():
    return (100 - PCT) / ((RESET - NOW) / 3600)


def _run(tmp_path, monkeypatch, stamp):
    path = tmp_path / 'burn-horizons.json'
    path.write_text(json.dumps({
        '_comment': 'ignored, same as the dial',
        'codex': stamp,
        'claude': _iso(NOW + 10 * 3600),
    }))
    monkeypatch.setenv('PROXY_BURN_HORIZONS', str(path))
    shared = _shadow()
    rows = {'codex:account:weekly': {'ts': NOW, 'reset': RESET, 'pct': PCT}}
    account = {**rows['codex:account:weekly'], 'decision': 'allow', 'burn': 0.2}

    def weekly_only(pool, accounts, observed, now, horizons):
        assert (pool, accounts, now, horizons) == ('codex', ['account'], NOW, {})
        assert observed is rows
        return {'accounts': [('account', account)]}

    mod = SimpleNamespace(
        model_pool=lambda _: 'codex', read_config=lambda _: {},
        bindings=lambda *_: ('codex', ['account']), pool_status=weekly_only,
        load_horizons=shared.load_horizons, active_horizon=shared.active_horizon,
    )
    return _subscription('codex', {'model': 'codex-model'}, mod,
                         SimpleNamespace(CONFIG='unused'), rows, NOW, 600)


def test_horizon_earlier_than_weekly_reset_raises_the_budget(tmp_path, monkeypatch):
    horizon = NOW + 38 * 3600
    result = _run(tmp_path, monkeypatch, _iso(horizon))
    expected = (100 - PCT) / ((horizon - NOW) / 3600)
    assert expected == 1.0
    assert result['budget'] == expected
    assert result['budget'] > _weekly_budget()
    assert result['burn'] == 0.2
    assert result['valid_until'] == horizon


def test_past_horizon_keeps_the_weekly_reset_budget(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, _iso(NOW - 3600))
    assert result['budget'] == _weekly_budget()
    assert result['valid_until'] == RESET


def test_horizon_after_the_weekly_reset_does_not_shrink_the_budget(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, _iso(RESET + 10 * 3600))
    assert result['budget'] == _weekly_budget()
    assert result['valid_until'] == RESET


def test_same_fresh_cache_drops_the_horizon_ceiling_once_it_passes(tmp_path, monkeypatch):
    """One cache, still inside max_age, admits on the horizon ceiling and then refuses.

    The refusal is budget_period_expired, not another pass against that ceiling.
    """
    horizon = NOW + 200  # inside the 600s cache freshness window
    published = _run(tmp_path, monkeypatch, _iso(horizon))
    high = (100 - PCT) / ((horizon - NOW) / 3600)
    assert published['budget'] == high > _weekly_budget()
    assert published['valid_until'] == horizon
    assert published['burn'] + 0.1 < high  # the old ceiling would still admit

    cache = tmp_path / 'cache.json'
    cache.write_text(json.dumps({
        'version': 1, 'generated_at': NOW, 'max_age_seconds': 600,
        'pools': {'codex': {
            'observed_at': published['observed_at'], 'burn': published['burn'],
            'budget': published['budget'], 'valid_until': published['valid_until'],
            'per_lane_rate': 0.1,
        }},
    }))
    env = {'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}
    before = Burn(env, now=NOW).check('codex', 0)
    assert before == (True, f'burn=0.3000 ceiling={high:.4f}')
    after = Burn(env, now=horizon + 1).check('codex', 0)
    assert after == (False, 'budget_period_expired')

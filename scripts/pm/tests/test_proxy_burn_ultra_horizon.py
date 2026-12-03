"""Ultra launcher budget paces to the 'ultra' burn-horizons.json entry.

No provider calls. load_horizons/active_horizon/account_detail are the real
proxy-burn-shadow functions; the horizon file is a temp fixture.
"""
import datetime as dt
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PM / 'proxy-launcher-v2'))
from proxy_burn import _subscription, refresh

SHADOW = PM / 'shared-assets/claude/scripts/proxy-burn-shadow.py'
NOW = 1_000_000
RESET = NOW + 100 * 3600
PCT = 81.0
KEY = 'claude:ultra@x:weekly'


def _iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _shadow():
    spec = importlib.util.spec_from_file_location('ultra_horizon_shadow', SHADOW)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(tmp_path, monkeypatch, horizons):
    path = tmp_path / 'burn-horizons.json'
    path.write_text(json.dumps({'_comment': 'ignored', **horizons}))
    monkeypatch.setenv('PROXY_BURN_HORIZONS', str(path))
    shared = _shadow()
    shared.burn_for = lambda key, pct, reset: 0.4  # measured burn, %/h
    rows = {KEY: {'ts': NOW, 'reset': RESET, 'pct': PCT},
            'claude:ultra@x:session': {'ts': NOW, 'reset': NOW + 4 * 3600, 'pct': 10}}
    return _subscription('ultra', {'weekly_key': KEY, 'session_key': 'claude:ultra@x:session'},
                         shared, SimpleNamespace(), rows, NOW, 600)


def _weekly_budget():
    return (100 - PCT) / ((RESET - NOW) / 3600)


def test_ultra_horizon_sets_budget_and_expires_the_cache_there(tmp_path, monkeypatch):
    horizon = NOW + 3600  # 1h out: 19 points left => 19 %/h
    result = _run(tmp_path, monkeypatch, {'ultra': _iso(horizon), 'claude': _iso(NOW - 3600)})
    assert result['budget'] == pytest.approx(19.0)
    assert result['budget'] > _weekly_budget()
    assert result['burn'] == 0.4
    assert result['valid_until'] == horizon


def test_ultra_horizon_wins_over_a_future_claude_horizon(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, {'ultra': _iso(NOW + 3600), 'claude': _iso(NOW + 50 * 3600)})
    assert result['budget'] == pytest.approx(19.0)


def test_without_an_ultra_horizon_the_claude_horizon_applies(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, {'claude': _iso(NOW + 10 * 3600)})
    assert result['budget'] == pytest.approx((100 - PCT) / 10)
    assert result['valid_until'] == NOW + 4 * 3600  # session reset, no horizon expiry


def test_past_ultra_horizon_falls_back_to_the_weekly_reset(tmp_path, monkeypatch):
    result = _run(tmp_path, monkeypatch, {'ultra': _iso(NOW - 3600)})
    assert result['budget'] == pytest.approx(_weekly_budget())


def test_read_config_timeout_reuses_the_last_good_parse(monkeypatch, tmp_path):
    shared = _shadow()
    conf = tmp_path / 'conf.yaml'
    conf.write_text('a: 1\n')
    assert shared.read_config(str(conf)) == {'a': 1}

    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 5)

    monkeypatch.setattr(shared.subprocess, 'run', slow)
    assert shared.read_config(str(conf)) == {'a': 1}
    with pytest.raises(subprocess.TimeoutExpired):
        shared.read_config(str(tmp_path / 'never-parsed.yaml'))


def test_pool_subprocess_timeout_does_not_abort_the_refresh(tmp_path, monkeypatch):
    """A TimeoutExpired in one pool (ruby parse) is recorded for that pool; the cache is still written."""
    import proxy_burn

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired('ruby', 5)

    monkeypatch.setattr(proxy_burn, '_subscription', boom)
    monkeypatch.setattr(proxy_burn.subprocess, 'run',
                        lambda *a, **k: SimpleNamespace(returncode=0))
    shared = SimpleNamespace(LOG=str(tmp_path / 'log'), read_latest=lambda _: {})
    dial = SimpleNamespace(load_shared=lambda: shared, CONFIG='unused')
    monkeypatch.setattr(proxy_burn, '_module', lambda *a, **k: dial)
    cfg = tmp_path / 'cfg.json'
    cfg.write_text(json.dumps({'max_age_seconds': 600, 'pools': {'ultra': {
        'weekly_key': KEY, 'session_key': 's', 'per_lane_rate': 1}}}))
    cache = tmp_path / 'cache.json'
    env = {'PROXY_BURN_V2_CONFIG': str(cfg), 'PROXY_BURN_V2_CACHE': str(cache)}
    assert refresh(env) == 1
    pools = json.loads(cache.read_text())['pools']
    assert pools['ultra'] == {'error': 'usage_unavailable'}

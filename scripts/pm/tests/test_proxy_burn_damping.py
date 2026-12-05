"""End-to-end admission and anchor regressions for subscription damping."""
import datetime as dt
import json
from pathlib import Path
import sys

import pytest

PM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PM / 'proxy-launcher-v2'))
import proxy_burn as meter
import proxy_launcher as launcher
from proxy_pools import Request, ULTRA


@pytest.mark.parametrize('new,admitted', [(False, True), (True, False)])
def test_ultra_admission_counts_only_new_lanes(tmp_path, monkeypatch, new, admitted):
    now, anchor = 1800000000, 1799996400
    root = tmp_path / 'runs'
    cache = tmp_path / 'cache.json'
    env = {'PROXY_AGENT_RUN_STATE_DIR': str(root), 'PROXY_AGENT_STATE_DIR': str(tmp_path),
           'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_LANE_STARTED_AT': '2000-01-01T00:00:00Z'}
    cache.write_text(json.dumps({'version': 1, 'generated_at': now, 'max_age_seconds': 600,
        'pools': {'ultra': {'observed_at': now, 'valid_until': now + 3600, 'anchor_ts': anchor,
                            'burn': 1.9646, 'budget': 2.7598, 'per_lane_rate': .08}}}))
    lines = []
    for i in range(9):
        name = f'lane-{i}'
        path = root / name
        (path / 'active').mkdir(parents=True)
        start = anchor + 10 if new else anchor - 3600
        (path / 'manifest.json').write_text(json.dumps({'started_at': dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat()}))
        (path / 'active/token').write_text('token')
        reservation = root / '.v2-admission' / f'{name}.json'
        reservation.parent.mkdir(exist_ok=True)
        reservation.write_text(json.dumps({'pool': 'ultra', 'token': 'token', 'worker_pid': 123}))
        lines.append(f'123 worker --name {name} --model {ULTRA[0]}')
    monkeypatch.setattr(launcher, 'pid_live', lambda _: True)
    monkeypatch.setattr(launcher, 'Burn', lambda env, **kw: meter.Burn(env, now=now, **kw))
    monkeypatch.setattr(launcher, 'spark_health', lambda _: lambda _: False)
    monkeypatch.setattr(launcher, 'spark_limit', lambda _: 0)
    req = Request('hd-builder', ULTRA[0], 1, 'WORK_SHAPE: small-rework', env)
    decision = launcher.evaluate(req, env=env, ps_text='\n'.join(lines))
    assert bool(decision.model) is admitted
    if not admitted:
        assert 'over_budget' in decision.reasons[0][1]


def test_unproven_start_does_not_borrow_callers_timestamp(tmp_path):
    assert launcher.lane_start_epoch(tmp_path, 'missing', {'PROXY_LANE_STARTED_AT': '2000-01-01T00:00:00Z'}) is None
    d = {'observed_at': 1000, 'valid_until': 2000, 'burn': 1.96, 'budget': 2.76}
    effective, _ = meter.Burn._pressure(d, .08, 9, 1000, 600, lane_starts=[], anchor_ts=500)
    assert effective >= d['budget']


def test_existing_exact_budget_boundary_is_admitted(tmp_path):
    cache = tmp_path / 'cache.json'
    cache.write_text(json.dumps({'version': 1, 'generated_at': 1000, 'max_age_seconds': 600,
        'pools': {'ultra': {'observed_at': 1000, 'valid_until': 2000, 'anchor_ts': 500,
                            'burn': 1.96, 'budget': 2.76, 'per_lane_rate': .08}}}))
    burn = meter.Burn({'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}, now=1000)
    assert burn.check('ultra', 9, [600] * 9)[0]  # equality has historically been admitted


def test_weekly_anchor_uses_exact_sample_cutoff_and_measured_rate(tmp_path):
    path = tmp_path / 'snapshots'
    rows = [{'key': 'ultra', 'ts': ts, 'pct': pct, 'reset': 20000} for ts, pct in [(1000, 23), (6500, 28), (9000, 39)]]
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    mod = type('Mod', (), {'LOG': str(path)})()
    detail = {'ts': 9000, 'pct': 39, 'reset': 20000, 'burn': 16 * 3600 / 8000}
    assert meter._weekly_anchor(mod, 'ultra', detail) == 1000
    detail['burn'] = 42
    assert meter._weekly_anchor(mod, 'ultra', detail) is None

"""Claude team admission also paces to the weekly/horizon budget, not the 5h window alone.

Rajiv DM D0AMF0XE6TS thread 1796385912.511379: the launcher admitted team accounts that were far over their
weekly pace because the 5h window was nearly idle. No provider calls: the real proxy-burn-shadow pool_status runs over
fixture snapshot rows, and every 5h pace below is generous, so only the weekly/horizon pace can refuse.
"""
import datetime as dt
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PM / 'proxy-launcher-v2'))
import proxy_burn as meter
from proxy_pools import SONNET, Request, decide

SHADOW = PM / 'shared-assets/claude/scripts/proxy-burn-shadow.py'
NOW = 1_800_000_000
WEEK_RESET = NOW + 100 * 3600      # 64% used: own-reset budget (100 - 64) / 100h = 0.36 %/h
SESSION_RESET = NOW + 4 * 3600     # 5h window average: pct %/h against (100 - pct) / 4 %/h, so ~22 %/h of room at 10%
OVER = (64, 58, 10)                # weekly burn (64 - 58) / 2h = 3 %/h, far over 0.36, with a 5h burn of only 10 %/h
UNDER = (64, 64, 10)               # weekly burn 0 %/h
HOT_BUT_OVER = (64, 58, 0)         # best 5h headroom of all, still over its weekly pace


def _iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Team:
    """accounts: email -> (weekly pct now, weekly pct two hours ago or None, 5h pct)."""

    def __init__(self, tmp_path, monkeypatch, accounts, pin, horizons=None):
        spec = importlib.util.spec_from_file_location('team_weekly_shadow', SHADOW)
        self.shared = shared = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(shared)
        tmp_path.mkdir(parents=True, exist_ok=True)
        shared.LOG = str(tmp_path / 'snapshots.jsonl')
        horizon_file = tmp_path / 'burn-horizons.json'
        horizon_file.write_text(json.dumps(horizons or {}))
        monkeypatch.setenv('HOME', str(tmp_path))
        monkeypatch.setenv('PROXY_BURN_HORIZONS', str(horizon_file))
        monkeypatch.setenv('HOURLY_PACE_CONFIG', str(tmp_path / 'no-pace.json'))
        self.pin_file = tmp_path / '.claude/state/proxy-claude-account-pin'
        self.pin_file.parent.mkdir(parents=True)
        self.pin_file.write_text(pin)
        self.rows, history = {}, []
        for email, (pct, before, session) in accounts.items():
            weekly, five = f'claude:{email}:weekly', f'claude:{email}:session'
            self.rows[weekly] = {'key': weekly, 'ts': NOW, 'pct': pct, 'reset': WEEK_RESET}
            self.rows[five] = {'key': five, 'ts': NOW, 'pct': session, 'reset': SESSION_RESET}
            if before is not None:
                history.append({**self.rows[weekly], 'ts': NOW - 7200, 'pct': before})
        Path(shared.LOG).write_text(''.join(json.dumps(r) + '\n' for r in history))
        self.switches = []
        self.accounts = list(accounts)
        self.helper = SimpleNamespace(
            claude_files=lambda **_: [{'email': e, 'disabled': e != self.pin_file.read_text()} for e in self.accounts],
            reserved=lambda: set(), read_exhausted=lambda _: {}, PIN=str(self.pin_file),
            readback_account=lambda pin: pin == self.pin_file.read_text(), switch=self._switch)
        monkeypatch.setattr(meter, '_switcher', lambda _env: self.helper)
        self.mod = SimpleNamespace(
            LOG=shared.LOG, model_pool=lambda _: 'claude', read_config=lambda _: {},
            bindings=lambda *_: ('claude', [self.pin_file.read_text()]), load_horizons=shared.load_horizons,
            pool_status=shared.pool_status, active_horizon=shared.active_horizon, pace_budget=shared.pace_budget)
        self.state = tmp_path

    def _switch(self, best, current, rows, dry):
        self.switches.append(best)
        self.pin_file.write_text(best)
        return 0

    def sample(self):
        return meter._team({'model': 'sonnet'}, self.mod, SimpleNamespace(CONFIG='unused'), self.rows, NOW, 600, NOW, {})

    def burn(self, data=None):
        cache = self.state / 'meters.json'
        meter._atomic(cache, {'version': 1, 'generated_at': NOW, 'max_age_seconds': 600,
                              'pools': {'claude': {**(self.sample() if data is None else data), 'per_lane_rate': .1}}})
        return meter.Burn({'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_AGENT_STATE_DIR': str(self.state)}, now=NOW)

    def entry(self, email):
        return self.sample()['team_accounts'][meter._team_key(email)]


def route(burn, **kwargs):
    return decide(Request('claude', SONNET, 1, '', {}), burn, {}, lambda _: False, 0,
                  spark_throughput=lambda _: (False, 'disabled'), **kwargs)


def test_account_under_its_5h_pace_but_over_its_weekly_pace_is_refused_and_one_under_both_is_admitted(tmp_path, monkeypatch):
    over = Team(tmp_path / 'over', monkeypatch, {'a@x': OVER}, 'a@x')
    entry = over.entry('a@x')
    assert entry['burn'] + .1 <= entry['budget']  # the 5h window alone would admit it
    assert entry['weekly_burn'] == pytest.approx(3.0) and entry['weekly_budget'] == pytest.approx(0.36)
    assert over.burn().check('claude', 0) == (False, 'over_weekly_pace weekly_burn=3.0000 weekly_ceiling=0.3600')
    under = Team(tmp_path / 'under', monkeypatch, {'a@x': UNDER}, 'a@x')
    ok, detail = under.burn().check('claude', 0)
    assert ok and detail.startswith('burn=')


def test_over_weekly_pace_is_a_refusal_not_a_preempt_request(tmp_path, monkeypatch):
    """The segment-boundary recheck (check_segment) goes through this same decide(): a live lane stops there, and
    stopping a lower lane would not lower a measured weekly burn, so the refusal must not ask for a preempt."""
    decision = route(Team(tmp_path, monkeypatch, {'a@x': OVER}, 'a@x').burn())
    assert decision.model is None and decision.preempt is None and not decision.preempt_pools
    assert decision.reasons[0][1].startswith('over_weekly_pace ')


def test_rotation_only_picks_an_account_that_passes_both_paces(tmp_path, monkeypatch):
    team = Team(tmp_path, monkeypatch, {'pin@x': OVER, 'hot@x': HOT_BUT_OVER, 'ok@x': UNDER}, 'pin@x')
    burn = team.burn()
    assert not burn.check('claude', 0)[0]
    assert burn.team_rotation_preview(0) == (True, 'team_rotation_available')
    ok, _ = burn.rotate_team(0)
    # hot@x has the most 5h headroom, but it is over its weekly pace; ok@x passes both.
    assert ok and team.switches == ['ok@x'] and team.pin_file.read_text() == 'ok@x'


def test_no_rotation_when_every_other_account_is_over_its_weekly_pace(tmp_path, monkeypatch):
    team = Team(tmp_path, monkeypatch, {'pin@x': OVER, 'hot@x': HOT_BUT_OVER}, 'pin@x')
    burn = team.burn()
    assert burn.team_rotation_preview(0) == (False, 'no_team_account_with_measured_headroom')
    result = route(burn, rotate_team=burn.rotate_team)
    assert result.model is None and not team.switches
    assert 'over_weekly_pace' in result.reasons[0][1] and 'rotation=no_team_account_with_measured_headroom' in result.reasons[0][1]


def test_a_future_claude_horizon_sets_the_weekly_ceiling(tmp_path, monkeypatch):
    # 10h to the horizon: (100 - 64) / 10 = 3.6 %/h, so a 3 %/h weekly burn is within pace (it is over the 0.36 own-reset pace).
    paced = Team(tmp_path / 'h', monkeypatch, {'a@x': OVER}, 'a@x', horizons={'claude': _iso(NOW + 10 * 3600)})
    assert paced.entry('a@x')['weekly_budget'] == pytest.approx(3.6)
    assert paced.burn().check('claude', 0)[0]
    past = Team(tmp_path / 'p', monkeypatch, {'a@x': OVER}, 'a@x', horizons={'claude': _iso(NOW - 3600)})
    assert past.entry('a@x')['weekly_budget'] == pytest.approx(0.36)
    assert not past.burn().check('claude', 0)[0]


def test_unknown_weekly_burn_fails_closed_but_a_window_with_nothing_used_is_admitted(tmp_path, monkeypatch):
    unmeasured = Team(tmp_path / 'u', monkeypatch, {'a@x': (64, None, 10)}, 'a@x')
    assert unmeasured.entry('a@x') == {'error': 'team_weekly_pace_unknown'}
    assert unmeasured.burn().check('claude', 0) == (False, 'team_weekly_pace_unknown')
    fresh = Team(tmp_path / 'f', monkeypatch, {'a@x': (0, None, 0)}, 'a@x')
    entry = fresh.entry('a@x')
    assert entry['weekly_burn'] == 0.0 and entry['weekly_budget'] == pytest.approx(1.0)  # 100% over 100h
    assert fresh.burn().check('claude', 0)[0]


def test_a_cache_entry_published_before_the_weekly_gate_fails_closed_until_the_next_refresh(tmp_path, monkeypatch):
    team = Team(tmp_path, monkeypatch, {'a@x': UNDER}, 'a@x')
    entry = team.entry('a@x')
    old = {k: v for k, v in entry.items() if not k.startswith('weekly_')}
    stale = team.burn({'team_accounts': {meter._team_key('a@x'): old}})
    assert stale.check('claude', 0) == (False, 'team_weekly_pace_missing')

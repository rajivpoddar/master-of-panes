"""agy (Antigravity CLI) as an explicit-pin proxy runner: pool, runner selection, command construction, burn admission.

Rajiv C0ALZJHGE49 thread 1796391905.282169, ts 1796396279.673499: "add support for agy harness in proxy launcher with pm subagent".
Opt-in only: no tier lists agy, so routing for an unpinned launch is unchanged.

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_agy_runner.py -q
"""
import json
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_guard
import proxy_burn as burn_mod
import proxy_pools as pools
import proxy_worker as pw
from proxy_burn import POOLS, Burn
from proxy_pools import AGY, TIERS, Request, candidates, decide, model_arg, nested_models, policy_reason, pool_of, resolve_pin, runner_of, sizing

PIN = 'agy/gemini-4-neon-low'
T = 1_800_000_000.0
H = 3600.0


def req(role='hd-builder', model='auto', rung=1):
    return Request(role, model, rung, '', {}, False)


def test_agy_is_a_pin_only_pool_with_its_own_runner():
    assert pool_of(PIN) == 'agy' and runner_of(PIN) == 'agy' and runner_of(PIN + '(high)') == 'agy'
    assert all(pool_of(m) == 'agy' and runner_of(m) == 'agy' for m in AGY)
    assert runner_of('claude-sonnet-5-5') == 'claude' and runner_of('pi/inkling-2-mini') == 'pi'
    assert PIN in AGY and 'agy/gemini-4-carbon-high' in AGY and 'agy/gemini-4-hydrogen-xhigh' in AGY


@pytest.mark.parametrize('role', ('hd-builder', 'hd-planner', 'hd-proof-qa', 'cleanup-pr-runner', 'mop-main-repair', 'pm-admission-reviewer'))
@pytest.mark.parametrize('rung', (1, 2, 3))
def test_no_automatic_candidate_is_ever_agy(role, rung):
    assert not any(pool_of(m) == 'agy' for m in candidates(req(role, rung=rung)))
    assert not any(pool_of(m) == 'agy' for tier in TIERS for m in tier)


def test_the_pin_resolves_to_itself_and_only_vetted_ids_are_accepted():
    assert candidates(req(model=PIN)) == (PIN,) and resolve_pin(PIN) == PIN
    assert policy_reason(req(model=PIN), PIN) == ''
    for bad in ('agy/gemini-9-neon-low', 'agy/', 'agy/claude-opus-5-5-high', 'agy'):
        assert policy_reason(req(model=bad), bad) == ('unsupported_model')


def test_model_arg_sizing_and_nested_models_accept_an_agy_pin():
    assert model_arg(PIN) == PIN
    assert sizing(PIN) == (200_000, 32_000)
    assert nested_models(req(model=PIN), PIN) == {'HAIKU': '', 'SONNET': '', 'OPUS': ''}


class StubBurn:
    def __init__(self, check=(True, 'burn=0.1 ceiling=1.0'), cooldown=''):
        self._check, self._cooldown, self.calls = check, cooldown, []

    def cooldown(self, model, pool):
        self.calls.append(('cooldown', model, pool))
        return self._cooldown

    def check(self, pool, live):
        self.calls.append(('check', pool, live))
        return self._check


def run_decide(burn, live=None):
    return decide(req(model=PIN), burn, live or {}, lambda m: True, 1, spark_throughput=lambda n: (True, ''), offer=False)


def test_a_pinned_agy_launch_is_admitted_on_its_own_pool_meter():
    burn = StubBurn()
    d = run_decide(burn, {'agy': 2, 'claude': 5})
    assert d.model == PIN and not d.refused and ('check', 'agy', 2) in burn.calls


def test_an_agy_pin_queues_on_cooldown_or_pace_and_never_falls_to_another_model():
    cooled = run_decide(StubBurn(cooldown='cooldown_until=1'))
    assert cooled.model is None and cooled.reasons == ((PIN, 'cooldown_until=1'),) and not cooled.refused
    over = run_decide(StubBurn(check=(False, 'over_budget window=session burn=9.0000 ceiling=5.0000')))
    assert over.model is None and over.preempt == (PIN, 'agy') and over.reasons[0][0] == PIN


def _argv(tmp_path, monkeypatch, model, model_arg_=None):
    monkeypatch.setattr(pw.subprocess, 'run', lambda *a, **k: None)
    doc = tmp_path / 'agent.md'
    doc.write_text('---\nname: claude\ntools: Bash, Read\n---\nbody\n')
    monkeypatch.setattr(pw, 'settings', lambda job, env, brief, log: (tmp_path / 's.json', None, []))
    fake_claude, fake_agy = tmp_path / 'claude-cli', tmp_path / 'agy-lane-claude'
    for f in (fake_claude, fake_agy):
        f.write_text('#!/bin/sh\n')
        f.chmod(0o755)
    monkeypatch.setattr(pw.shutil, 'which', lambda *_a, **_k: str(fake_claude))
    monkeypatch.setattr(pw, 'helper', lambda name: str(fake_agy) if name == 'agy-lane/claude' else '/nonexistent/' + name)
    job = {'name': 'lane-1', 'type': 'claude', 'agent_doc': str(doc), 'model': model, 'model_arg': model_arg_ or model,
           'max_turns': 5, 'pm_role': False, 'dir': str(tmp_path)}
    return pw.worker_cmd(job, {'PATH': '/bin'}, 'brief', None), fake_claude, fake_agy


def test_an_agy_lane_command_runs_the_agy_wrapper_with_the_claude_shaped_argv(tmp_path, monkeypatch):
    argv, claude_cli, wrapper = _argv(tmp_path, monkeypatch, PIN)
    assert argv[0] == str(wrapper) and argv[0] != str(claude_cli)
    assert argv[1:6] == ['-p', '--name', 'lane-1', '--model', PIN]
    assert '--settings' in argv and '--append-system-prompt' in argv and '--max-turns' in argv
    assert '--effort' not in argv and '--strict-mcp-config' not in argv and '--proxy-filesystem-fence' not in argv


@pytest.mark.parametrize('model', ('claude-sonnet-5-5', 'gpt-6.1-terra', 'inkling-2-mini'))
def test_every_other_model_still_runs_the_claude_cli(tmp_path, monkeypatch, model):
    argv, claude_cli, _ = _argv(tmp_path, monkeypatch, model, pools.model_arg(model))
    assert argv[0] == str(claude_cli)


def test_the_builder_nudge_is_not_applied_to_agy_and_never_probes_the_spark(monkeypatch):
    monkeypatch.setattr(harness_guard, 'served_models', lambda url: (_ for _ in ()).throw(AssertionError('probed ' + url)))
    assert harness_guard.nudge_model(PIN, {}) is False


def snapshot(tmp_path, rows):
    path = tmp_path / 'usage-snapshots.jsonl'
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return path


def agy_rows(weekly, session=None):
    rows = [{'ts': ts, 'key': 'agy:gemini:weekly', 'pct': pct, 'reset': T + 90 * H} for ts, pct in weekly]
    rows += [{'ts': ts, 'key': 'agy:gemini:session', 'pct': pct, 'reset': T + 4 * H} for ts, pct in session or ()]
    rows.append({'ts': T - 30, 'key': 'agy:3p:weekly', 'pct': 99, 'reset': T + 90 * H})  # another group never counts
    return rows


def meter(tmp_path, rows):
    env = {'PROXY_BURN_SNAPSHOT': str(snapshot(tmp_path, rows)), 'PROXY_AGENT_STATE_DIR': str(tmp_path / 'state')}
    return Burn(env, now=T)


def test_agy_is_not_a_refresh_pool_so_the_cache_and_other_pools_are_untouched():
    assert 'agy' not in POOLS
    assert Burn({}, now=T).check('bogus', 0) == (False, 'invalid_pool_or_live')


def test_agy_admits_when_both_windows_are_inside_pace(tmp_path):
    rows = agy_rows([(T - 5 * H, 30.0), (T - 60, 30.4)], [(T - H, 5.0), (T - 60, 6.0)])
    ok, detail = meter(tmp_path, rows).check('agy', 1)
    assert ok and detail.startswith('window=') and 'burn=' in detail


def test_agy_refuses_when_the_five_hour_window_burns_over_its_budget(tmp_path):
    rows = agy_rows([(T - 5 * H, 30.0), (T - 60, 30.4)], [(T - H, 5.0), (T - 60, 60.0)])
    ok, detail = meter(tmp_path, rows).check('agy', 0)
    assert not ok and detail.startswith('over_budget window=session')


def test_agy_refuses_a_stale_or_missing_sample_with_a_fixed_reason(tmp_path):
    stale = agy_rows([(T - 5 * H, 30.0), (T - 2000, 30.4)], [(T - 2000, 6.0)])
    assert meter(tmp_path, stale).check('agy', 0) == (False, 'window_unavailable')
    assert meter(tmp_path, agy_rows([])).check('agy', 0) == (False, 'agy_usage_missing')
    env = {'PROXY_BURN_SNAPSHOT': str(tmp_path / 'absent.jsonl'), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}
    assert Burn(env, now=T).check('agy', 0) == (False, 'agy_usage_unavailable')


def test_an_unopened_five_hour_window_is_idle_not_a_refusal(tmp_path):
    # agy usage omits a 5h window that is not open: the newest session row predates the fresh weekly row
    rows = agy_rows([(T - 5 * H, 30.0), (T - 60, 30.4)], [(T - 8 * H, 90.0)])
    ok, detail = meter(tmp_path, rows).check('agy', 0)
    assert ok, detail
    no_session = agy_rows([(T - 5 * H, 30.0), (T - 60, 30.4)])
    assert meter(tmp_path, no_session).check('agy', 0)[0]


def test_agy_cooldowns_are_recorded_for_the_whole_pool(tmp_path):
    b = meter(tmp_path, agy_rows([(T - 60, 30.0)]))
    assert b.cooldown('*', 'agy') == ''
    b.record_cooldown('*', 'agy', 600)
    assert b.cooldown(PIN, 'agy').startswith('cooldown_until=')


def test_the_worker_cools_the_whole_agy_pool_not_one_model_on_a_quota_stop():
    src = Path(pw.__file__).read_text()
    assert "{'claude', 'ultra', 'grok', 'opencode', 'sarvam', 'agy'}" in src

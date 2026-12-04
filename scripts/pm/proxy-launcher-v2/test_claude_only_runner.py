"""Claude Code CLI is the only runner for new launches; Spark lanes never send a low/none effort.

Rajiv C0ALZJHGE49 thread 1795941578.477919, ts 1796350022.624479: "we should not be using pi at all. use claude code so that
SendMessage works."

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_claude_only_runner.py -q
"""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import proxy_pools as pools
import proxy_worker as pw
from proxy_pools import INK, TIERS, Request, candidates, runner_of

PI = 'pi/' + INK


def req(role='hd-builder', model='auto', env=None, resume=False):
    return Request(role, model, 1, '', env or {}, resume)


@pytest.mark.parametrize('role', ('hd-builder', 'hd-proof-qa', 'hd-planner', 'mop-main-repair'))
@pytest.mark.parametrize('flag', ('0', '1', 'true'))
def test_pi_default_env_no_longer_turns_any_tier_candidate_into_pi(role, flag):
    got = candidates(req(role, env={'PROXY_AGENT_PI_DEFAULT': flag}))
    assert PI not in got and got == candidates(req(role))
    assert {runner_of(m) for m in got} == {'claude'}


def test_a_new_pi_pin_runs_on_the_claude_cli_and_a_resume_keeps_its_live_pi_runner():
    assert candidates(req(model=PI)) == (INK,)
    assert candidates(req(model=PI + '(high)')) == (INK,)
    assert candidates(req(model=INK)) == (INK,)
    assert candidates(req(model=PI, resume=True)) == (PI,)


def test_every_tier_model_has_the_claude_runner_and_only_a_pi_prefix_means_pi():
    assert {runner_of(m) for tier in TIERS for m in tier} == {'claude'}
    assert runner_of(INK) == 'claude' and runner_of(PI) == 'pi'
    assert runner_of('claude-sonnet-5-5') == 'claude' and runner_of('gpt-6-luna') == 'claude'


def _argv(tmp_path, monkeypatch, model, model_arg=None):
    monkeypatch.setattr(pw.subprocess, 'run', lambda *a, **k: None)
    doc = tmp_path / 'agent.md'
    doc.write_text('---\nname: claude\ntools: Bash, Read\n---\nbody\n')
    monkeypatch.setattr(pw, 'settings', lambda job, env, brief, log: (tmp_path / 's.json', None, []))
    monkeypatch.setattr(pw.shutil, 'which', lambda *_a, **_k: '/bin/echo')
    job = {'name': 'lane-1', 'type': 'claude', 'agent_doc': str(doc), 'model': model, 'model_arg': model_arg or model,
           'max_turns': 5, 'pm_role': False, 'dir': str(tmp_path)}
    return pw.worker_cmd(job, {'PATH': '/bin'}, 'brief', None)


@pytest.mark.parametrize('model, arg, effort', (
    (INK, INK, 'high'),
    ('claude-sonnet-5-5', 'claude-sonnet-5-5', 'high'),
    ('ultra/claude-sonnet-5-5', 'ultra/claude-sonnet-5-5', 'high'),
))
def test_each_pool_passes_its_own_effort_so_settings_cannot_set_medium(tmp_path, monkeypatch, model, arg, effort):
    # Spark must send high (Rajiv ts 1796398693.674389, was max): a request-level effort overrides the Spark server default (reasoning_effort max).
    argv = _argv(tmp_path, monkeypatch, model, arg)
    assert argv[0] == '/bin/echo'
    i = argv.index('--effort')
    assert argv[i + 1] == effort and argv.count('--effort') == 1


def test_pool_effort_table_is_high_for_spark_claude_and_ultra():
    assert pw.POOL_EFFORT == {'claude': 'high', 'ultra': 'high', 'spark': 'high'}
    assert pw.pool_of(INK) == 'spark' and pw.pool_of('claude-sonnet-5-5') == 'claude'
    assert pw.pool_of('ultra/claude-sonnet-5-5') == 'ultra'


def test_codex_lanes_keep_their_own_effort_suffix_and_get_no_claude_flag(tmp_path, monkeypatch):
    assert '--effort' not in _argv(tmp_path, monkeypatch, 'gpt-6-luna', 'gpt-6-luna(high)')


def test_a_live_pi_lane_keeps_its_pi_shim_argv_without_a_new_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(pw, 'helper', lambda name: '/bin/echo')
    argv = _argv(tmp_path, monkeypatch, PI, PI)
    assert '--effort' not in argv and '--proxy-filesystem-fence' in argv


def test_claude_inkling_lane_env_is_not_pi(monkeypatch, tmp_path):
    env = pw.by_env({'env': {'INKLING_BASE_URL': 'http://127.0.0.1:1'}, 'model': INK, 'type': 'hd-builder', 'name': 'l', 'token': 't',
                     'nested': {}, 'cwd': '', })
    assert env['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:1' and env['ANTHROPIC_AUTH_TOKEN'] == 'local-only'
    assert env['PROXY_AGENT_NOTICE_MODEL'] == INK
"""Focused, offline contract tests for the V2 candidate; no provider calls."""
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
SCRIPT_DIR = PM / 'proxy-launcher-v2'
LEGACY = PM / 'shared-assets/claude/scripts'
sys.path.insert(0, str(SCRIPT_DIR))
import proxy_launcher as launcher
from proxy_burn import Burn
from proxy_launcher import parse
from proxy_pools import GROK, INK, OC, OPUS, SOL, SONNET, TERRA, ULTRA, Request, decide, model_arg, pool_of, policy_reason, resolved_type


def test_default_shim_resume_ownership_and_queue_parity(tmp_path, monkeypatch):
    scripts = tmp_path / '.local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2'
    scripts.mkdir(parents=True)
    installed = tmp_path / '.claude/scripts'
    installed.mkdir(parents=True)
    default = installed / 'proxy-agent.sh'
    shutil.copy2(LEGACY / 'phase-d/proxy-agent.sh', default)
    for name in ('proxy-agent-v2.sh', 'proxy_dispatch.py'):
        shutil.copy2(SCRIPT_DIR / name, scripts / name)
    shim = scripts / 'proxy-agent-v2.sh'
    legacy = installed / 'proxy-agent.sh.v1'
    legacy.write_text('#!/bin/sh\nprintf "v1:%s\\n" "$*"\n')
    legacy.chmod(0o700)
    (scripts / 'proxy_launcher.py').write_text('import sys\nprint("v2:" + " ".join(sys.argv[1:]))\n')
    runs = tmp_path / 'runs'
    env = {**os.environ, 'HOME': str(tmp_path), 'PROXY_AGENT_RUN_STATE_DIR': str(runs)}
    env.pop('PROXY_LAUNCHER_V2', None)
    def manifest(name, **values):
        path = runs / name / 'manifest.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'name': name, **values}))
    def invoke(*args):
        return subprocess.run([str(default), *args], env=env, text=True, capture_output=True, timeout=5)
    assert invoke('builder', 'brief').stdout.strip() == 'v2:builder brief'
    manifest('legacy-auto', model='auto')
    manifest('legacy-worktree', cwd='/tmp/legacy-worktree', model='old-model')
    assert invoke('--resume', 'legacy-auto').stdout.strip() == 'v1:--resume legacy-auto'
    assert invoke('builder', 'brief', '--resume', 'legacy-worktree', '--model', 'old-model').stdout.strip() == (
        'v1:builder brief --resume legacy-worktree --model old-model')
    manifest('modern', launcher_v2='/tmp/proxy-agent-v2.sh', model_arg='exact-model')
    assert invoke('--resume', 'modern').stdout.strip() == 'v2:--resume modern --model exact-model'
    result = invoke('--resume', 'missing')
    assert result.returncode == 2 and 'unreadable_or_invalid_resume_manifest' in result.stderr
    result = invoke('--resume', 'modern', '--model', 'other')
    assert result.returncode == 2 and 'resume_model_mismatch' in result.stderr

    spec = importlib.util.spec_from_file_location('phase_d_drain', SCRIPT_DIR / 'proxy-queue-drain.py')
    drain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drain)
    monkeypatch.setattr(drain, 'LAUNCHER', str(default))
    monkeypatch.setattr(drain, 'V2_SHIM', shim)
    monkeypatch.setattr(drain, 'STATE_DIR', tmp_path / 'drain')
    monkeypatch.setattr(drain, 'lane_running', lambda _: None)
    monkeypatch.setitem(drain._MODS, 'pre', SimpleNamespace(live_lanes=lambda _: []))
    monkeypatch.setitem(drain._MODS, 'v2', SimpleNamespace(evaluate=lambda req, **_: (
        SimpleNamespace(model='v2-pick') if req.model == 'auto' else None)))
    entry = {'cmd': f'env PROXY_AGENT_NAME=queued {default} builder brief', 'name': 'queued',
             'cwd': str(tmp_path), 'priority': 'P2', 'model': '', 'type': 'builder'}
    assert drain.validate(entry) is None
    assert drain.Capacity('', env).headroom(entry) == (True, 'burn_headroom:v2-pick')
    def popen(args, **kwargs):
        result = subprocess.run(args, env=kwargs['env'], capture_output=True, text=True, timeout=5)
        assert result.stdout.strip() == 'v2:builder brief'
        assert kwargs['env']['PROXY_LAUNCHER_QUEUE_REPLAY'] == '1'
        return SimpleNamespace(pid=123, poll=lambda: 75)
    assert drain.launch(entry, env, popen=popen)[0] == 'refused'

    drain_entry = installed / 'proxy-queue-drain.py'
    shutil.copy2(LEGACY / 'phase-d/drain/proxy-queue-drain.py', drain_entry)
    (scripts / 'proxy-queue-drain.py').write_text('print("v2 drain")\n')
    (installed / 'proxy-queue-drain.py.v1').write_text('print("v1 drain")\n')
    def drain_version():
        return subprocess.check_output([sys.executable, '-I', str(drain_entry)], env=env, text=True, timeout=5).strip()
    assert drain_version() == 'v2 drain'
    replacement = default.with_suffix('.next')
    shutil.copy2(legacy, replacement)
    replacement.replace(default)
    assert invoke('builder', 'brief').stdout.strip() == 'v1:builder brief'
    assert drain_version() == 'v1 drain'


def fast_spark(_live):
    return True, 'spark_throughput_ok'


class Meter:
    def __init__(self, **details):
        self.details = details

    def check(self, pool, live):
        return self.details.get(pool, (False, 'over_budget'))

    def cooldown(self, model, pool):
        return self.details.get('cooldown', {}).get(model, '')


def pick(role, pin='auto', brief='', env=None, *, meter=None, live=None, spark=True, throughput=fast_spark):
    r = Request(role, pin, 1, brief, env or {})
    return decide(r, meter or Meter(), live or {}, lambda m: spark, 10, spark_throughput=throughput)


@pytest.mark.parametrize('pin', ['AUTO', 'auto(high)', 'hy4-flash-free(high)', 'opencode-go-muse-spark-1.3-contributor[1m]',
                                 'gemini-4-hydrogen-xhigh', 'claude-opus-5-5-high'])
def test_deny_router_equivalent_identity_even_with_eligibility_override(pin):
    req = Request('hd-builder', pin, 1, 'WORK_SHAPE: small-rework', {'PROXY_AGENT_INKLING_TYPE_OK': 'rajiv:1234.5678'})
    d = decide(req, Meter(claude=(True, 'ok'), opencode=(True, 'ok')), {}, lambda m: True, 10, spark_throughput=fast_spark)
    assert d.refused and not d.model and not d.preempt


def test_strict_p0_pin_in_cooldown_neither_falls_through_nor_preempts():
    d = pick('hd-builder', 'sol', 'PRIORITY: P0', meter=Meter(claude=(True, 'ok'), cooldown={SOL: 'cooldown_until=9999'}))
    assert not d.model and not d.offer and not d.preempt
    assert d.reasons == ((SOL, 'cooldown_until=9999'),)


def test_local_first_for_small_rework_but_not_unspecified_or_discovery():
    assert pick('hd-builder', brief='WORK_SHAPE: small-rework').model == INK
    # Builders and proof-QA are Inkling-eligible by default so Spark is not starved...
    assert pick('hd-builder').model == INK
    assert pick('hd-proof-qa').model == INK
    # ...except P0, judgment work, and the save/sync lockout / M88 stream (both header spellings).
    assert pick('hd-builder', brief='PRIORITY: P0').model != INK
    assert pick('hd-builder', brief='WORK_SHAPE: judgment').model != INK
    for header in ('WORKSTREAM: lockout', 'WORK_FLAVOR: save-lockout', 'WORKSTREAM: m88', 'WORK_FLAVOR: sync-lockout'):
        assert pick('hd-builder', brief=header).model != INK, header
    assert pick('hd-investigator', brief='WORK_SHAPE: small-rework').model is None
    assert pick('hd-investigator', env={'PROXY_AGENT_INKLING_TYPE_OK': 'rajiv:1234.5678'}).model == INK


@pytest.mark.parametrize('role, brief', [
    ('hd-builder', 'MODE: REWORK\nSPECIALIST: sync-manager-specialist\nWORK_SHAPE: small-rework'),
    ('hd-builder', 'WORK_SHAPE: test-only'),
    ('hd-proof-qa', ''), ('ci-repair-agent', ''), ('e2e-failure-investigator', ''),
    ('ci-status-investigator', ''), ('qa-tester', ''), ('remote-qa-runner', ''), ('remote-test-runner', ''),
])
def test_eligible_rework_ci_and_qa_route_to_inkling_first(role, brief):
    meter = Meter(codex=(True, 'ok'), grok=(True, 'ok'), claude=(True, 'ok'), opencode=(True, 'ok'))
    assert pick(role, brief=brief, meter=meter).model == INK


@pytest.mark.parametrize('brief', [
    'MODE: IMPLEMENT\nSPECIALIST: sync-manager-specialist',
    'MODE: IMPLEMENT\nSPECIALIST: security-reviewer',
    'MODE: REWORK\nPRIORITY: P0\nWORKSTREAM: save-lockout',
])
def test_protected_builder_routes_to_codex_then_claude(brief):
    assert pick('hd-builder', brief=brief, meter=Meter(codex=(True, 'ok'), opencode=(True, 'ok'),
                                                      claude=(True, 'ok'))).model == TERRA
    assert pick('hd-builder', brief=brief, meter=Meter(opencode=(True, 'ok'), claude=(True, 'ok'))).model == SONNET


@pytest.mark.parametrize('specialist', ['sync-manager-specialist', 'security-reviewer'])
@pytest.mark.parametrize('first', ['MODE: REWORK', 'PR: #123'])
@pytest.mark.parametrize('shape', ['', '\nWORK_SHAPE: large'])
def test_specialist_rework_untyped_or_large_stays_protected(specialist, first, shape):
    brief = f'{first}\nSPECIALIST: {specialist}{shape}'
    assert pick('hd-builder', brief=brief, meter=Meter(codex=(True, 'ok'), claude=(True, 'ok'))).model == TERRA
    assert pick('hd-builder', brief=brief, meter=Meter(claude=(True, 'ok'))).model == SONNET


@pytest.mark.parametrize('specialist', ['sync-manager-specialist', 'security-reviewer'])
@pytest.mark.parametrize('shape', ['small-rework', 'test-only', 'spec-only', 'run-commands'])
def test_specialist_rework_explicit_small_can_use_inkling(specialist, shape):
    brief = f'MODE: REWORK\nSPECIALIST: {specialist}\nWORK_SHAPE: {shape}'
    assert pick('hd-builder', brief=brief, meter=Meter(codex=(True, 'ok'), claude=(True, 'ok'))).model == INK


def test_p0_lockout_stays_protected_even_if_small():
    brief = 'PRIORITY: P0\nWORKSTREAM: save-lockout\nSPECIALIST: sync-manager-specialist\nWORK_SHAPE: small-rework'
    assert pick('hd-builder', brief=brief, meter=Meter(codex=(True, 'ok'), claude=(True, 'ok'))).model == TERRA
    assert pick('hd-builder', brief=brief, meter=Meter(claude=(True, 'ok'))).model == SONNET


@pytest.mark.parametrize('spark, live, reason', [(True, 10, 'spark_full'), (False, 0, 'spark_unavailable')])
def test_ci_repair_falls_through_to_existing_tier_order(spark, live, reason):
    d = pick('ci-repair-agent', spark=spark, live={'spark': live},
             meter=Meter(opencode=(True, 'ok'), codex=(True, 'ok')))
    assert (d.model, d.reasons) == (OC[0], ((INK, reason),))


def test_mid_walk_order_from_eligible_local_through_paid_spillover():
    models = {
        'opencode': OC[0], 'claude': SONNET, 'ultra': ULTRA[1],
        'codex': TERRA, 'grok': GROK, 'sarvam': 'sarvam-glm-5.3',
    }
    usable = dict.fromkeys(models, (True, 'burn=1 ceiling=2'))
    brief = 'WORK_SHAPE: small-rework'
    assert pick('hd-builder', brief=brief, meter=Meter(**usable)).model == INK
    for pool, model in models.items():
        assert pick('hd-builder', brief=brief, meter=Meter(**usable), spark=False).model == model
        usable.pop(pool)


@pytest.mark.parametrize('pin', ['opencode-go', 'opencode-go-deepseek-v4.1-flash', 'opencode-go(high)'])
def test_legacy_opencode_raw_pin_preserves_argv_and_cannot_bypass_meter(pin):
    ok = Meter(opencode=(True, 'burn=1 ceiling=2'), claude=(True, 'ok'))
    selected = pick('hd-planner', pin, meter=ok)
    assert selected.model == pin and model_arg(selected.model) == pin
    for reason in ('over_budget burn=3 ceiling=2', 'cache_unavailable'):
        blocked = pick('hd-planner', pin, meter=Meter(opencode=(False, reason), claude=(True, 'ok')))
        assert (blocked.model, blocked.offer, blocked.reasons) == (None, '', ((pin, reason),))
    auto = pick('hd-planner', meter=ok)
    assert auto.model != pin


def test_unknown_is_not_pressure_that_authorizes_preemption():
    assert not pick('hd-builder', 'sol', 'PRIORITY: P0', meter=Meter(codex=(False, 'cache_missing_or_stale'))).preempt
    assert pick('hd-builder', 'sol', 'PRIORITY: P0', meter=Meter(codex=(False, 'over_budget burn=3 ceiling=2'))).preempt == (SOL, 'codex')


def test_pm_offer_never_for_proof_qa_queue_replay_pins_or_p0():
    m = Meter(pm=(True, 'burn=0.5 ceiling=1'))
    assert pick('claude', brief='MODE: hourly', meter=m).offer
    assert not pick('hd-proof-qa', meter=m).offer
    assert not pick('claude', 'terra', 'MODE: hourly', meter=m).offer
    assert not pick('claude', brief='PRIORITY: P0\nMODE: heartbeat', meter=m).offer
    request = Request('claude', 'auto', 1, 'MODE: hourly', {})
    assert not decide(request, m, {}, lambda _: False, 10, offer=False, spark_throughput=fast_spark).offer


URGENT_OFFER_ROLES = ('hd-investigator', 'customer-artifact-investigator', 'e2e-failure-investigator',
                      'ci-repair-agent', 'pm-admission-reviewer')
PM_HEADROOM = Meter(pm=(True, 'burn=0.5 ceiling=1'))


@pytest.mark.parametrize('role', URGENT_OFFER_ROLES)
def test_urgent_roles_get_pm_offer_when_pools_full_and_pm_has_headroom(role):
    d = pick(role, meter=PM_HEADROOM, spark=False)
    assert (d.model, d.offer, d.refused, d.preempt) == (None, 'burn=0.5 ceiling=1', False, None)


@pytest.mark.parametrize('role', URGENT_OFFER_ROLES)
def test_urgent_roles_stay_queued_when_pm_burn_is_over(role):
    over = Meter(pm=(False, 'over_budget burn=3 ceiling=2'))
    for meter in (over, Meter()):  # over budget, or no PM meter reading at all
        d = pick(role, meter=meter, spark=False)
        assert (d.model, d.offer, d.refused) == (None, '', False)


@pytest.mark.parametrize('role', URGENT_OFFER_ROLES)
def test_urgent_roles_launch_normally_when_a_pool_has_headroom(role):
    usable = dict.fromkeys(('claude', 'ultra', 'codex', 'grok', 'opencode', 'sarvam'), (True, 'burn=1 ceiling=2'))
    d = pick(role, meter=Meter(pm=(True, 'burn=0.5 ceiling=1'), **usable))
    assert d.model and not d.offer


@pytest.mark.parametrize('role', URGENT_OFFER_ROLES)
def test_urgent_role_offer_is_still_denied_for_pins_p0_destructive_and_queue_replay(role):
    assert not pick(role, 'terra', meter=PM_HEADROOM, spark=False).offer
    assert not pick(role, brief='PRIORITY: P0', meter=PM_HEADROOM, spark=False).offer
    assert not pick(role, brief='MODE: cleanup', meter=PM_HEADROOM, spark=False).offer
    assert not decide(Request(role, 'auto', 1, '', {}), PM_HEADROOM, {}, lambda _: False, 10, offer=False,
                      spark_throughput=fast_spark).offer


@pytest.mark.parametrize('role', ['hd-builder', 'hd-planner', 'hd-proof-qa', 'remote-qa-runner', 'remote-test-runner', 'qa-tester'])
def test_builders_planners_and_qa_never_get_pm_offer(role):
    d = pick(role, meter=PM_HEADROOM, spark=False)
    assert (d.model, d.offer, d.refused) == (None, '', False)


def test_pm_offer_damping_counts_live_pm_offers_not_a_static_cap(tmp_path):
    cache = tmp_path / 'meters.json'
    cache.write_text(json.dumps({'version': 1, 'generated_at': 1000, 'max_age_seconds': 600, 'pools': {
        'pm': {'observed_at': 1000, 'pct': 50, 'burn': 1.0, 'budget': 1.3, 'per_lane_rate': 0.1, 'valid_until': 3000}}}))
    burn = Burn({'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}, now=1000)
    for role in URGENT_OFFER_ROLES:
        offered = [bool(decide(Request(role, 'auto', 1, '', {}), burn, {'pm': live}, lambda _: False, 10,
                               spark_throughput=fast_spark).offer) for live in range(5)]
        assert offered == [True, True, True, False, False], role  # burn + (live + 1) * 0.1 <= budget; no fixed lane count


def test_damping_includes_pending_candidate_and_rejects_stale(tmp_path):
    cache = tmp_path / 'meters.json'
    cache.write_text(json.dumps({'version': 1, 'generated_at': 1000, 'max_age_seconds': 600, 'pools': {
        'codex': {'observed_at': 1000, 'pct': 90, 'burn': 2.0, 'budget': 3.0, 'per_lane_rate': 0.5, 'valid_until': 3000}}}))
    env = {'PROXY_BURN_V2_CACHE': str(cache), 'PROXY_AGENT_STATE_DIR': str(tmp_path)}
    burn = Burn(env, now=1000)
    assert burn.check('codex', 0) == (True, 'burn=2.5000 ceiling=3.0000')
    assert burn.check('codex', 1) == (True, 'burn=3.0000 ceiling=3.0000')
    assert burn.check('codex', 2) == (False, 'over_budget burn=3.5000 ceiling=3.0000')
    assert Burn(env, now=1601).check('codex', 0) == (False, 'cache_missing_or_stale')
    cache.write_text('{malformed')
    assert burn.check('codex', 0) == (False, 'cache_unavailable')


@pytest.mark.parametrize('pct', [89.99, 90, 100])
def test_subscription_session_cap_at_refresh(pct):
    from proxy_burn import _session
    rows = {'5h': {'ts': 1000, 'pct': pct, 'reset': 1400}}
    if pct < 90:
        assert _session(rows, '5h', 1000, 600) == (1000, 1400)
    else:
        with pytest.raises(ValueError, match='session_unavailable_or_at_90'):
            _session(rows, '5h', 1000, 600)


def test_codex_weekly_does_not_require_a_5h_sample():
    from proxy_burn import _subscription
    rows = {'codex:account:weekly': {'ts': 1000, 'reset': 4600, 'pct': 75}}
    account = {**rows['codex:account:weekly'], 'decision': 'allow', 'burn': 0.2}

    def weekly_only(pool, accounts, observed, now, horizons):
        assert (pool, accounts, observed, now, horizons) == ('codex', ['account'], rows, 1000, {})
        return {'accounts': [('account', account)]}

    mod = SimpleNamespace(model_pool=lambda _: 'codex', read_config=lambda _: {},
                          bindings=lambda *_: ('codex', ['account']), pool_status=weekly_only,
                          load_horizons=lambda: {}, active_horizon=lambda *_: None)
    result = _subscription('codex', {'model': 'codex-model'}, mod, SimpleNamespace(CONFIG='unused'), rows, 1000, 600)
    assert (result['burn'], result['budget'], result['valid_until']) == (0.2, 25, 4600)


def test_continuation_idle_sample_does_not_trigger_new_launch_burst_guard(tmp_path, monkeypatch):
    now = time.time()
    cache = tmp_path / 'spark.json'
    cache.write_text(json.dumps(dict(observed_at=now, active_requests=0, queued_requests=0,
                                     per_request_tps=None, warming_up=False)))
    env = {'PROXY_SPARK_THROUGHPUT_CACHE': str(cache), 'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs')}
    monkeypatch.setattr(launcher, 'host_gate', lambda _: None)
    monkeypatch.setattr(launcher, 'Burn', lambda _: Meter())
    monkeypatch.setattr(launcher, 'live_pools', lambda *a, **k: {'spark': 1})
    monkeypatch.setattr(launcher, 'spark_health', lambda _: lambda _model: True)
    monkeypatch.setattr(launcher, 'spark_limit', lambda _: 10)
    brief = tmp_path / 'brief'
    brief.write_text('WORK_SHAPE: small-rework')
    req = Request('hd-builder', INK, 1, brief.read_text(), env)
    decision = launcher.evaluate(req, env=env, name='new')
    assert (decision.model, decision.reasons) == (None, ((INK, 'spark_warming'),))
    reservation = tmp_path / 'runs/.v2-admission/lane.json'
    reservation.parent.mkdir(parents=True)
    reservation.write_text(json.dumps({'token': 'test-token', 'pool': 'spark'}))
    active = tmp_path / 'runs/lane/active/token'
    active.parent.mkdir(parents=True)
    active.write_text('test-token')
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'env': env, 'original_brief': str(brief), 'type': 'hd-builder',
                               'model_arg': INK, 'name': 'lane', 'token': 'test-token'}))
    assert launcher.check_segment(job) == 0


@pytest.mark.parametrize('overrides, live, reason', [
    ({}, 0, 'spark_throughput_ok'),
    ({'per_request_tps': 4.2}, 0, 'spark_throughput_low_or_unavailable'),
    ({'per_request_tps': 8}, 0, 'spark_throughput_low_or_unavailable'),
    ({'queued_requests': 2}, 0, 'spark_queue_backlog'),
    ({'observed_at': 969}, 0, 'spark_throughput_unavailable'),
    ({'observed_at': 1001}, 0, 'spark_throughput_unavailable'),
    ({'active_requests': 0, 'per_request_tps': None}, 0, 'spark_idle'),
    ({'active_requests': 0, 'per_request_tps': None}, 1, 'spark_warming'),
    ({}, 10, 'spark_full'),
])
def test_spark_gate_drives_fallthrough_without_overriding_physical_limit(tmp_path, overrides, live, reason):
    path = tmp_path / 'spark.json'
    path.write_text(json.dumps({**dict(observed_at=1000, active_requests=4, queued_requests=0, per_request_tps=9), **overrides}))
    throughput = launcher.spark_throughput({'PROXY_SPARK_THROUGHPUT_CACHE': str(path), 'PROXY_SPARK_DASHBOARD_WS': ''}, now=1000)
    decision = pick('hd-builder', brief='WORK_SHAPE: small-rework', live={'spark': live},
                    throughput=throughput, meter=Meter(opencode=(True, 'ok')))
    if reason in ('spark_idle', 'spark_throughput_ok'):
        assert decision.model == INK
        assert throughput(live) == (True, reason)
    else:
        assert decision.model == OC[0]
        assert decision.reasons == ((INK, reason),)


def test_stale_spark_cache_falls_back_to_a_direct_dashboard_read(tmp_path, monkeypatch):
    # proxy_burn refreshes every 300s, so the 30s cache is normally stale; read Spark directly instead of failing closed.
    path = tmp_path / 'spark.json'
    path.write_text(json.dumps(dict(observed_at=500, active_requests=4, queued_requests=0, per_request_tps=1)))
    env = {'PROXY_SPARK_THROUGHPUT_CACHE': str(path)}
    live_sample = dict(observed_at=1000, active_requests=4, queued_requests=0, per_request_tps=9)
    monkeypatch.setattr(launcher, 'spark_dashboard', lambda *_a, **_k: live_sample)
    assert launcher.spark_throughput(env, now=1000)({}) == (True, 'spark_throughput_ok')
    monkeypatch.setattr(launcher, 'spark_dashboard', lambda *_a, **_k: {})
    assert launcher.spark_throughput(env, now=1000)({}) == (False, 'spark_throughput_unavailable')


@pytest.mark.parametrize('overrides, live, reason', [
    ({}, 0, 'spark_idle'),
    ({}, 1, 'spark_warming'),
    ({'warming_up': True}, 0, 'spark_warming'),
    ({'active_requests': None}, 0, 'spark_throughput_unavailable'),
    ({'queued_requests': 3}, 0, 'spark_queue_backlog'),
    ({'active_requests': 2, 'per_request_tps': 4.2}, 0, 'spark_throughput_low_or_unavailable'),
])
def test_pinned_inkling_reads_delayed_dashboard_frame(tmp_path, monkeypatch, overrides, live, reason):
    cache = tmp_path / 'spark.json'
    cache.write_text(json.dumps(dict(observed_at=969, active_requests=4, queued_requests=0, per_request_tps=9)))
    metrics = dict(tokens_per_sec=0, per_request_tps=None, active_requests=0, queued_requests=0, warming_up=False)
    payload = json.dumps({'timestamp_ms': 1000000, 'engines': [
        {'status': {'type': 'Running'}, 'metrics': {**metrics, **overrides}},
    ]}).encode()
    handshake = b'HTTP/1.1 101 Switching Protocols\r\n\r\n'
    wire = io.BytesIO(handshake + b'\x81\x7e' + len(payload).to_bytes(2, 'big') + payload)

    class DashboardSocket:
        def sendall(self, request):
            assert request.startswith(b'GET /ws HTTP/1.1\r\n')

        def settimeout(self, timeout):
            self.timeout = timeout

        def recv(self, size):
            # The handshake is immediate; the first metrics frame arrives on the next tick.
            if wire.tell() == len(handshake) and self.timeout < 4:
                raise TimeoutError
            return wire.read(size)

    from contextlib import nullcontext
    monkeypatch.setattr(launcher.socket, 'create_connection', lambda *_a, **_kw: nullcontext(DashboardSocket()))
    env = {'PROXY_SPARK_THROUGHPUT_CACHE': str(cache), 'PROXY_SPARK_DASHBOARD_WS': launcher.SPARK_DASHBOARD_WS}
    throughput = launcher.spark_throughput(env, now=1000)
    d = pick('hd-builder', INK, 'MODE: REWORK', live={'spark': live}, throughput=throughput)
    if reason == 'spark_idle':
        assert (d.model, d.reasons, throughput(0)) == (INK, (), (True, 'spark_idle'))
    else:
        assert (d.model, d.reasons) == (None, ((INK, reason),))


def test_opus_lockout_scope_accepts_both_header_spellings():
    meter = Meter(claude=(True, 'ok'), ultra=(True, 'ok'))
    for header in ('WORKSTREAM: lockout', 'WORK_FLAVOR: save-lockout'):
        d = pick('hd-builder', 'opus', f'PRIORITY: P1\n{header}', meter=meter)
        assert d.model == OPUS and not d.reasons, header
    assert pick('hd-builder', 'opus', 'PRIORITY: P1', meter=meter).reasons[0][1] == 'opus_priority_scope'


def test_compat_alias_and_resume_argv_preserve_requested_model():
    assert resolved_type('pm-hotfix', 'MODE - PLAN\n') == 'hd-planner'
    assert resolved_type('pm-proof-qa', '') == 'hd-proof-qa'
    a = parse(['--resume', 'proxy-123', '--model', 'gpt-6.2-sol(xhigh)'], {})
    b = parse(['hd-builder', '/tmp/archive', '--resume', 'proxy-123', '--model', 'gpt-6.2-sol(xhigh)'], {})
    assert (a.resume, a.model) == (b.resume, b.model)


@pytest.mark.parametrize('model, pm_ok, queue_rc, expected_rc, label', [
    ('auto', True, 0, 73, 'IN_PROCESS_AVAILABLE'),
    ('opencode-go', True, 0, 74, 'NO_CAPACITY'),
    ('auto', False, 1, 75, 'NO_CAPACITY'),
    ('hy4-flash', True, 0, 75, 'REFUSED'),
])
def test_return_codes_keep_offer_queue_and_refusal_distinct(tmp_path, monkeypatch, capsys, model, pm_ok, queue_rc,
                                                           expected_rc, label):
    brief = tmp_path / 'brief.md'
    brief.write_text('MODE: hourly\n')
    meter = tmp_path / 'burn.json'
    now = time.time()
    meter.write_text(json.dumps({'version': 1, 'generated_at': now, 'max_age_seconds': 600, 'pools': {
        'pm': {'observed_at': now, 'burn': 1 if pm_ok else 12, 'budget': 10, 'per_lane_rate': 0.1},
    }}))
    for key, value in {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs'), 'PROXY_AGENT_STATE_DIR': str(tmp_path),
                       'PROXY_BURN_V2_CACHE': str(meter), 'SPARK_PROXY_CAP': '0', 'PROXY_AGENT_DRY_RUN': '0',
                       'PROXY_LAUNCHER_QUEUE_REPLAY': '0', 'PROXY_AGENT_PREEMPT': '0'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(launcher, 'HOME', tmp_path)
    monkeypatch.setattr(launcher, 'host_gate', lambda _: None)
    monkeypatch.setattr(launcher, 'live_pools', lambda *_a, **_kw: {})
    monkeypatch.delenv('PROXY_AGENT_NAME', raising=False)  # a lane's own name would trip the duplicate-name guard
    monkeypatch.setattr(launcher, 'lane_running', lambda *_a: '')  # hermetic: never read the host's tmux
    actions = []

    def state(args, action, extra=(), **_kw):
        actions.append((action, extra))
        return SimpleNamespace(returncode=queue_rc if action == 'capacity-wait' else 0)

    monkeypatch.setattr(launcher, 'state', state)
    assert launcher.main(['claude', str(brief), '--model', model]) == expected_rc
    out, err = capsys.readouterr()
    assert label in out + err
    assert [a for a, _ in actions] == ['acquire', 'queue', *(
        ['capacity-wait'] if label == 'NO_CAPACITY' else []), 'abandon']
    if label == 'NO_CAPACITY':
        assert f'--orig-arg={model}' in actions[-2][1]


@pytest.mark.parametrize('role, pm_ok, expected_rc, label', [
    *[(role, True, 73, 'IN_PROCESS_AVAILABLE') for role in URGENT_OFFER_ROLES],
    *[(role, False, 74, 'NO_CAPACITY') for role in (*URGENT_OFFER_ROLES, 'hd-builder', 'hd-planner')],
    *[(role, True, 74, 'NO_CAPACITY') for role in ('hd-builder', 'hd-planner', 'hd-proof-qa')],
])
def test_launcher_rc_73_for_urgent_roles_only_while_pm_burn_has_headroom(tmp_path, monkeypatch, capsys, role, pm_ok,
                                                                        expected_rc, label):
    brief = tmp_path / 'brief.md'
    brief.write_text('MODE: investigate\n')
    meter = tmp_path / 'burn.json'
    now = time.time()
    meter.write_text(json.dumps({'version': 1, 'generated_at': now, 'max_age_seconds': 600, 'pools': {
        'pm': {'observed_at': now, 'burn': 1 if pm_ok else 12, 'budget': 10, 'per_lane_rate': 0.1},
    }}))
    for key, value in {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs'), 'PROXY_AGENT_STATE_DIR': str(tmp_path),
                       'PROXY_BURN_V2_CACHE': str(meter), 'SPARK_PROXY_CAP': '0', 'PROXY_AGENT_DRY_RUN': '0',
                       'PROXY_LAUNCHER_QUEUE_REPLAY': '0', 'PROXY_AGENT_PREEMPT': '0'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(launcher, 'HOME', tmp_path)
    monkeypatch.setattr(launcher, 'host_gate', lambda _: None)
    monkeypatch.setattr(launcher, 'live_pools', lambda *_a, **_kw: {})
    monkeypatch.setattr(launcher, 'review', lambda *_a: '')  # round-cap helper is its own contract; keep this hermetic
    monkeypatch.delenv('PROXY_AGENT_NAME', raising=False)
    monkeypatch.setattr(launcher, 'lane_running', lambda *_a: '')
    monkeypatch.setattr(launcher, 'state', lambda *_a, **_kw: SimpleNamespace(returncode=0))
    assert launcher.main([role, str(brief), '--model', 'auto']) == expected_rc
    out, err = capsys.readouterr()
    assert label in out + err
    assert ('IN_PROCESS_AVAILABLE' in out + err) == (expected_rc == 73)


@pytest.mark.parametrize('missing_monthly', [False, True])
def test_drain_loads_shared_policy_and_replays_a_strict_request(tmp_path, monkeypatch, missing_monthly):
    spec = importlib.util.spec_from_file_location('proxy_v2_test_drain', SCRIPT_DIR / 'proxy-queue-drain.py')
    drain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drain)
    monkeypatch.setitem(sys.modules, 'proxy_launcher', launcher)  # restore identity after drain's real load
    brief = tmp_path / 'brief.md'
    brief.write_text('MODE: PLAN\n')
    args = ['pm-hotfix', str(brief), '--rung', '2', '--model', 'opencode-go']
    req = drain.v2_request({'type': 'pm-hotfix', 'brief': str(brief)}, {}, args)
    shared = drain._MODS['v2']
    assert type(req) is Request and shared.Request is Request and shared.Burn is Burn and shared.decide is decide
    assert (req.role, req.model, req.rung) == ('hd-planner', 'opencode-go', 2)
    meter = tmp_path / 'burn.json'
    now = time.time()
    # A strict pin still needs OpenCode's own measured windows, not an aggregate quota.
    windows = {name: {'observed_at': now, 'pct': pct, 'valid_until': now + hours * 3600,
                      'burn': 0.1, 'budget': (100 - pct) / hours}
               for name, pct, hours in [('rolling', 30, 3), ('weekly', 40, 120), ('monthly', 50, 200)]}
    if missing_monthly:
        del windows['monthly']
    meter.write_text(json.dumps({'version': 1, 'generated_at': now, 'max_age_seconds': 600, 'pools': {
        'opencode': {'windows': windows, 'per_lane_rate': 0.1},
    }}))
    decision = shared.evaluate(req, env={'PROXY_BURN_V2_CACHE': str(meter), 'PROXY_AGENT_STATE_DIR': str(tmp_path),
                                       'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)}, ps_text='', offer=False)
    if missing_monthly:
        assert decision.model is None
        assert decision.reasons == (('opencode-go', 'opencode_windows_missing'),)
    else:
        assert decision.model == 'opencode-go'


@pytest.mark.parametrize('change', ['clean', 'dirty', 'unpushed'])
def test_detached_worktree_created_at_fresh_main_and_retained_if_unsafe(tmp_path, monkeypatch, change):
    repo, remote, root = (tmp_path / p for p in ('source', 'origin.git', 'lanes'))
    repo.mkdir()
    git = launcher.git
    git(tmp_path, 'init', '--bare', str(remote))
    git(repo, 'init', '-b', 'main')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '--allow-empty', '-m', 'fixture')
    git(repo, 'remote', 'add', 'origin', str(remote))
    git(repo, 'push', 'origin', 'HEAD:refs/heads/main')
    expected = git(repo, 'rev-parse', 'HEAD')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '--allow-empty', '-m', 'local only')
    repo_tip = git(repo, 'rev-parse', 'HEAD')
    for key, value in {'PM_REPO': repo, 'WORKTREES': root, 'MIRROR': root / '.source.git'}.items():
        monkeypatch.setattr(launcher, key, value)
    args = parse(['hd-builder', str(tmp_path / 'brief.md')], {'PROXY_AGENT_NAME': 'fixture-lane'})
    lane = launcher.cwd_for(args, Request('hd-builder', 'auto', 1, '', {}))
    assert lane == root / args.name and git(lane, 'rev-parse', 'HEAD') == expected
    assert git(lane, 'branch', '--show-current') == ''
    with pytest.raises(launcher.Refusal, match='worktree_exists_use_resume'):
        launcher.cwd_for(args, Request('hd-builder', 'auto', 1, '', {}))
    if change == 'dirty':
        (lane / 'pending.txt').write_text('untracked work')
    elif change == 'unpushed':
        git(lane, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '--allow-empty', '-m', 'private lane commit')
    launcher.cleanup(lane, args.name)
    assert lane.exists() == (change != 'clean')
    assert git(repo, 'rev-parse', 'HEAD') == repo_tip


@pytest.mark.parametrize('helper_rc', [0, 76])
def test_review_cap_checks_before_reservation_and_passes_receipt_to_worker(tmp_path, monkeypatch, helper_rc):
    brief = tmp_path / 'brief.md'
    brief.write_text('PR: #101\n')
    req = Request('hd-proof-qa', 'terra', 1, brief.read_text(), {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)})
    args = parse(['hd-proof-qa', str(brief), '--out', str(tmp_path / 'result.md')], {'PROXY_AGENT_NAME': 'review-lane'})
    fake_helper = tmp_path / 'proxy-review-cap.py'
    fake_helper.write_text(f'''import os, pathlib, sys
assert os.environ['PROXY_REVIEW_CAP_CALLER'] == 'proxy-agent'
action, role, brief = sys.argv[1:]
assert role == 'hd-proof-qa' and pathlib.Path(brief).read_text() == 'PR: #101\\n'
with pathlib.Path(brief).with_name('actions').open('a') as f: f.write(action + '\\n')
if action == 'reserve': print('fixture-review-receipt')
sys.exit({helper_rc})
''')
    monkeypatch.setattr(launcher, 'helper', lambda _: str(fake_helper))
    monkeypatch.setattr(launcher, 'host_gate', lambda _: None)
    monkeypatch.setattr(launcher, 'state', lambda *_a, **_kw: None)
    monkeypatch.setattr(launcher, 'choose', lambda *_: pick('hd-proof-qa', 'terra', meter=Meter(codex=(True, 'ok'))))
    monkeypatch.setattr(launcher, 'cwd_for', lambda *_: tmp_path)
    monkeypatch.setattr(launcher, 'agent_doc', lambda *_: brief)
    jobdir = tmp_path / 'worker-envelope'
    jobdir.mkdir()
    monkeypatch.setattr(launcher.tempfile, 'mkdtemp', lambda **_: str(jobdir))

    def capture(command, **_kw):
        if command[:2] == ['tmux', 'new-window']:
            assert json.loads((jobdir / 'job.json').read_text())['review_receipt'] == 'fixture-review-receipt'
            return SimpleNamespace(stdout='%7')
        assert command[:2] == ['tmux', 'set-option']
        return SimpleNamespace(stdout='')

    original_run = subprocess.run
    monkeypatch.setattr(launcher, 'capture', capture)
    monkeypatch.setattr(launcher.subprocess, 'run', lambda command, **kw: None if command[0] == 'tmux' else original_run(command, **kw))
    monkeypatch.setattr(launcher, 'cleanup', lambda *_: None)
    (jobdir / 'receipt.json').write_text('{"rc": 0, "marker": "DONE"}')
    if helper_rc:
        with pytest.raises(launcher.Refusal) as exc:
            launcher.start(args, req, [], [])
        assert exc.value.rc == 76 and not (jobdir / 'job.json').exists()
    else:
        assert launcher.start(args, req, [], []) == 0
    assert (tmp_path / 'actions').read_text().splitlines() == (['check'] if helper_rc else ['check', 'reserve'])


INTENTS = json.loads(Path(__file__).with_name('proxy-v2-recorded-intents.json').read_text())


@pytest.fixture
def replay(tmp_path):
    calls = {1: [], 2: []}
    state = {'version': 1}

    class Models(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            calls[state['version']].append(('GET', self.path))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data": []}')

        def do_POST(self):
            calls[state['version']].append(('POST', self.path))
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *_):
            pass

    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Models) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        home, stubs, scripts = (tmp_path / s for s in ('home', 'bin', 'scripts'))
        for d in (home, stubs, scripts):
            d.mkdir()
        for name, text in {'memory_pressure': 'printf "System-wide memory free percentage: 70%%\\n"',
                           'sysctl': 'printf "used = 0M\\n"', 'ps': 'exit 0',
                           'git': 'exit 91', 'tmux': 'exit 91', 'claude': 'exit 91', 'gh': 'exit 91'}.items():
            p = stubs / name
            p.write_text('#!/bin/bash\n' + text + '\n')
            p.chmod(0o700)
        for name in ('proxy-agent.sh', 'proxy-agent-v2.sh', 'proxy_dispatch.py', 'proxy_launcher.py', 'proxy_pools.py', 'proxy_burn.py',
                     'proxy-run-state.py', 'proxy-burn-shadow.py'):
            source = SCRIPT_DIR / name if (SCRIPT_DIR / name).is_file() else LEGACY / name
            shutil.copy2(source, scripts / name)
        (scripts / 'proxy-review-cap.py').write_text('import sys\nassert sys.argv[1] in {"preview", "check"}\n')
        # Be explicit about controlled conditions; these are not recovered historic meters.
        observed = time.time()
        pools = {p: {'observed_at': observed, 'valid_until': observed + 600, 'budget': 10, 'burn': 1, 'per_lane_rate': .1}
                 for p in ('codex', 'ultra', 'pm')}
        pools['grok'] = {'observed_at': observed, 'mode': 'cooldown_only', 'soft_live_ceiling': 8}
        pools['opencode'] = {**pools['codex'], 'windows': {
            k: {**pools['codex'], 'pct': 10} for k in ('rolling', 'weekly', 'monthly')}}
        cache = tmp_path / 'meter.json'
        cache.write_text(json.dumps({'version': 1, 'generated_at': observed, 'max_age_seconds': 600, 'pools': pools}))
        env = dict(HOME=str(home), PATH=f'{stubs}:{os.environ["PATH"]}', PROXY_AGENT_DRY_RUN='1',
                   PROXY_AGENT_OUT_DIR=str(tmp_path / 'out'), PROXY_AGENT_RUN_STATE_DIR=str(tmp_path / 'runs'),
                   PROXY_AGENT_STATE_DIR=str(tmp_path / 'quota'), PROXY_AGENT_DISK_MIN_FREE_KIB='0', PROXY_AGENT_PREEMPT='0',
                   PROXY_BURN_GATE='shadow', PROXY_AGENT_STUB_POOL_LIVE='0', CLIPROXY_API_KEY='fixture-only',
                   PROXY_AGENT_GROK_BASE=base, CLIPROXY_BASE_URL=base, INKLING_HEALTH_URL=base + '/v1/models',
                   SPARK_MODELS_URL=base + '/v1/models', PROXY_BURN_V2_CACHE=str(cache))

        def run(version, argv, extra):
            state['version'] = version
            result = subprocess.run([str(scripts / ('proxy-agent.sh' if version == 1 else 'proxy-agent-v2.sh')), *argv], cwd=tmp_path,
                                    env={**env, **extra, 'PROXY_LAUNCHER_V2': str(version - 1)},
                                    capture_output=True, text=True, timeout=40)
            assert not (tmp_path / 'runs').exists()
            assert not any((tmp_path / 'out').glob('*'))  # V1 may create the empty output directory
            assert not any(method == 'POST' for method, _ in calls[2])
            if result.returncode == 0:
                assert result.stdout.startswith('PROXY_AGENT_PATHS out=')
            chosen = re.search(r'\btier=(?:RAW|LOW|MID|TOP)\s+model=(\S+)', result.stderr)
            return result.returncode, chosen[1] if chosen else None, result.stderr

        yield run
        server.shutdown()
        thread.join()


@pytest.mark.parametrize('record', INTENTS)
def test_recorded_launch_shapes_with_controlled_availability(record, replay, tmp_path):
    if record['resume']:
        # V1 cannot simulate a resume. Test the recorded argv without touching custody.
        a = parse(['--resume', 'proxy-fixture', '--model', record['model']], {})
        assert a.resume and a.model == record['model']
        return
    brief = tmp_path / 'brief.md'
    first = f"MODE: {record['mode']}" if record['mode'] else f"PRIORITY: {record['priority'] or 'P2'}"
    brief.write_text(first + '\nPR: #101\n')
    argv = [record['role'], str(brief), '--model', record['model'], '--rung', str(record['rung'])]
    extra = {'PROXY_AGENT_INKLING_TYPE_OK': 'rajiv:1234.5678'} if record['inkling_override_present'] else {}
    v1_rc, v1_model, _ = replay(1, argv, extra)
    v2_rc, v2_model, v2_err = replay(2, argv, extra)
    assert v1_rc in {0, 73, 74, 75, 76}
    assert v2_rc in {0, 73, 74, 75, 76}
    req = Request(resolved_type(record['role'], first), record['model'], record['rung'], first, extra)
    if record['model'] != 'auto':
        from proxy_pools import resolve_pin
        pin = resolve_pin(record['model'])
        if v2_model is not None:
            assert v2_rc == 0 and v2_model == pin
            if v1_model is not None:
                assert v1_model == pin
        else:
            assert v2_rc in {74, 75} and ('NO_CAPACITY' in v2_err or 'REFUSED' in v2_err)
    elif v2_model is not None:
        assert not policy_reason(req, v2_model)
        if v2_model != v1_model:
            # Controlled fixture deliberately excludes an unbound team meter and local availability.
            assert pool_of(v2_model) in {'codex', 'ultra', 'opencode', 'sarvam'}
    else:
        assert v2_rc in {73, 74, 75, 76}


def test_tmux_session_target_never_names_window_index():
    assert launcher.tmux_session({}) == '0:'
    assert launcher.tmux_session({'PROXY_AGENT_TMUX_SESSION': 'main'}) == 'main:'
    assert launcher.tmux_session({'PROXY_AGENT_TMUX_SESSION': '0:3'}) == '0:3'

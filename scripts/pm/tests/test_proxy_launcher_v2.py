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
    for args in (('--resume', 'legacy-auto'), ('builder', 'brief', '--resume', 'legacy-worktree', '--model', 'old-model')):
        result = invoke(*args)
        assert result.returncode == 2 and 'V1 retired; relaunch fresh' in result.stderr
    manifest('modern', launcher_v2='/tmp/proxy-agent-v2.sh', model_arg='exact-model')
    assert invoke('--resume', 'modern').stdout.strip() == 'v2:--resume modern --model exact-model'
    result = invoke('--resume', 'missing')
    assert result.returncode == 2 and 'unreadable_or_invalid_resume_manifest' in result.stderr
    result = invoke('--resume', 'modern', '--model', 'other')
    assert result.returncode == 2 and 'resume_model_mismatch' in result.stderr
    manifest('pinned', launcher_v2='/tmp/proxy-agent-v2.sh', model_arg='exact-model', requested_model='exact-model', reason='capacity-stop')
    assert invoke('--resume', 'pinned', '--model', 'auto').returncode == 2
    assert invoke('--resume', 'pinned', '--model', 'exact-model').returncode == 0
    manifest('unpinned', launcher_v2='/tmp/proxy-agent-v2.sh', model_arg=INK, requested_model='auto', reason='capacity-stop')
    assert invoke('--resume', 'unpinned', '--model', 'auto').returncode == 0
    manifest('unpinned', launcher_v2='/tmp/proxy-agent-v2.sh', model_arg=INK, requested_model='auto', reason='quota')
    assert invoke('--resume', 'unpinned', '--model', 'auto').returncode == 2

    spec = importlib.util.spec_from_file_location('phase_d_drain', SCRIPT_DIR / 'proxy-queue-drain.py')
    drain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drain)
    monkeypatch.setattr(drain, 'LAUNCHER', str(default))
    monkeypatch.setattr(drain, 'V2_SHIM', shim)
    monkeypatch.setattr(drain, 'STATE_DIR', tmp_path / 'drain')
    monkeypatch.setattr(drain, 'lane_running', lambda _: None)
    monkeypatch.setitem(drain._MODS, 'pre', SimpleNamespace(live_lanes=lambda _: []))
    monkeypatch.setitem(drain._MODS, 'v2', SimpleNamespace(evaluate=lambda req, **_: (
        SimpleNamespace(model='v2-pick') if req.model == 'auto' else None),
        parse_launch=launcher.parse_launch, shape_error=launcher.shape_error))  # the drain parses queued argv with the launcher's own parser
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
    def drain_version():
        return subprocess.check_output([sys.executable, '-I', str(drain_entry)], env=env, text=True, timeout=5).strip()
    assert drain_version() == 'v2 drain'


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
def test_deny_router_equivalent_identity(pin):
    req = Request('hd-builder', pin, 1, 'WORK_SHAPE: small-rework', {})
    d = decide(req, Meter(claude=(True, 'ok'), opencode=(True, 'ok')), {}, lambda m: True, 10, spark_throughput=fast_spark)
    assert d.refused and not d.model and not d.preempt


def test_capacity_replay_command_preserves_pin_and_auto_intent(monkeypatch):
    spec = importlib.util.spec_from_file_location('run_state_capacity', LEGACY / 'proxy-run-state.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    data = {'launcher_v2': '/tmp/launcher', 'original_brief': '/tmp/brief', 'model': INK,
            'model_arg': INK, 'reason': 'capacity-stop', 'type': 'hd-builder'}
    import shlex
    for requested, expected in [('auto', 'auto'), (INK, INK)]:
        cmd = mod.resume_command('lane', {}, {**data, 'requested_model': requested})
        assert shlex.split(cmd)[-2:] == ['--model', expected]
    assert shlex.split(mod.resume_command('lane', {}, data))[-2:] == ['--model', INK]


def test_auto_skips_cooled_codex_and_uses_claude():
    meter = Meter(codex=(True, 'ok'), claude=(True, 'ok'), cooldown={TERRA: 'cooldown_until=9999'})
    d = pick('hd-builder', meter=meter, spark=False)
    assert d.model == SONNET
    assert (TERRA, 'cooldown_until=9999') in d.reasons


def test_strict_p0_pin_in_cooldown_neither_falls_through_nor_preempts():
    d = pick('hd-builder', 'sol', 'PRIORITY: P0', meter=Meter(claude=(True, 'ok'), cooldown={SOL: 'cooldown_until=9999'}))
    assert not d.model and not d.offer and not d.preempt
    assert d.reasons == ((SOL, 'cooldown_until=9999'),)


ANY_AUTO_BRIEFS = [
    ('hd-builder', ''), ('hd-builder', 'PRIORITY: P0'), ('hd-builder', 'WORK_SHAPE: judgment'), ('hd-builder', 'WORK_SHAPE: large'),
    ('hd-builder', 'MODE: REWORK\nPR: #123'), ('hd-investigator', ''), ('hd-planner', 'PRIORITY: P1'), ('hd-proof-qa', ''),
    ('pm-ops-tooling', ''), ('customer-artifact-investigator', 'PRIORITY: P0'),
    *[('hd-builder', header) for header in ('WORKSTREAM: lockout', 'WORK_FLAVOR: save-lockout', 'WORKSTREAM: m88')],
    *[('hd-builder', f'MODE: IMPLEMENT\nSPECIALIST: {s}') for s in ('sync-manager-specialist', 'security-reviewer')],
    ('hd-builder', 'PRIORITY: P0\nWORKSTREAM: save-lockout\nSPECIALIST: sync-manager-specialist'),
]


@pytest.mark.parametrize('role, brief', ANY_AUTO_BRIEFS)
def test_inkling_is_the_first_pool_for_every_auto_launch(role, brief):
    # No workstream, work shape, specialist, priority or dated override removes Spark from the walk (Rajiv ts 1796217634.005349).
    assert pick(role, brief=brief).model == INK


@pytest.mark.parametrize('role, brief', ANY_AUTO_BRIEFS)
def test_cloud_walk_after_spark_is_the_tier_order_for_every_auto_launch(role, brief):
    # A full Spark uses the tier walk, with Codex ahead of Claude.
    ok = dict.fromkeys(('opencode', 'claude', 'ultra', 'codex', 'grok', 'sarvam'), (True, 'ok'))
    expected = SOL if Request(role, 'auto', 1, brief, {}).tier == 2 else TERRA
    d = pick(role, brief=brief, meter=Meter(**ok), spark=False)
    assert d.model == expected and not d.offer and not d.preempt


@pytest.mark.parametrize('role, brief', [
    ('hd-builder', 'MODE: REWORK\nSPECIALIST: sync-manager-specialist\nWORK_SHAPE: small-rework'),
    ('hd-builder', 'WORK_SHAPE: test-only'),
    ('hd-proof-qa', ''), ('ci-repair-agent', ''), ('e2e-failure-investigator', ''),
    ('ci-status-investigator', ''), ('qa-tester', ''), ('remote-qa-runner', ''), ('remote-test-runner', ''),
])
def test_eligible_rework_ci_and_qa_route_to_inkling_first(role, brief):
    meter = Meter(codex=(True, 'ok'), grok=(True, 'ok'), claude=(True, 'ok'), opencode=(True, 'ok'))
    assert pick(role, brief=brief, meter=meter).model == INK




@pytest.mark.parametrize('spark, live, reason', [(True, 10, 'spark_full'), (False, 0, 'spark_unavailable')])
def test_ci_repair_falls_through_to_existing_tier_order(spark, live, reason):
    d = pick('ci-repair-agent', spark=spark, live={'spark': live},
             meter=Meter(claude=(True, 'ok'), codex=(True, 'ok')))
    assert (d.model, d.reasons) == (TERRA, ((INK, reason),))


def test_mid_walk_order_from_eligible_local_through_paid_spillover():
    models = {
        'codex': TERRA, 'claude': SONNET, 'ultra': ULTRA[1],
        'grok': GROK, 'opencode': OC[0], 'sarvam': 'sarvam-glm-5.3',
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


URGENT_OFFER_ROLES = ('hd-investigator', 'customer-artifact-investigator', 'e2e-failure-investigator',
                      'ci-repair-agent', 'pm-admission-reviewer')
# PM in-process is the last pool for EVERY auto launch (Rajiv ts 1796217634.005349), not a role allow-list.
OFFER_ROLES = (*URGENT_OFFER_ROLES, 'hd-builder', 'hd-planner', 'hd-proof-qa', 'remote-qa-runner', 'remote-test-runner',
               'qa-tester', 'cleanup-pr-runner', 'claude')
PM_HEADROOM = Meter(pm=(True, 'burn=0.5 ceiling=1'))


@pytest.mark.parametrize('role', OFFER_ROLES)
@pytest.mark.parametrize('brief', ['', 'PRIORITY: P0', 'PRIORITY: P1\nWORKSTREAM: save-lockout'])
def test_pm_in_process_is_the_last_pool_for_every_auto_role_when_pm_has_headroom(role, brief):
    d = pick(role, brief=brief, meter=PM_HEADROOM, spark=False)
    assert (d.model, d.offer, d.refused, d.preempt) == (None, 'burn=0.5 ceiling=1', False, None)


@pytest.mark.parametrize('role', OFFER_ROLES)
def test_roles_queue_when_pm_burn_is_over(role):
    over = Meter(pm=(False, 'over_budget burn=3 ceiling=2'))
    for meter in (over, Meter()):  # over budget, or no PM meter reading at all
        d = pick(role, meter=meter, spark=False)
        assert (d.model, d.offer, d.refused) == (None, '', False)


@pytest.mark.parametrize('role', OFFER_ROLES)
def test_roles_launch_normally_when_a_pool_has_headroom(role):
    usable = dict.fromkeys(('claude', 'ultra', 'codex', 'grok', 'opencode', 'sarvam'), (True, 'burn=1 ceiling=2'))
    d = pick(role, meter=Meter(pm=(True, 'burn=0.5 ceiling=1'), **usable))
    assert d.model and not d.offer


@pytest.mark.parametrize('role', OFFER_ROLES)
def test_pm_offer_is_denied_only_for_pins_destructive_briefs_and_queue_replay(role):
    assert not pick(role, 'terra', meter=PM_HEADROOM, spark=False).offer
    assert not pick(role, brief='MODE: cleanup', meter=PM_HEADROOM, spark=False).offer
    assert not decide(Request(role, 'auto', 1, '', {}), PM_HEADROOM, {}, lambda _: False, 10, offer=False,
                      spark_throughput=fast_spark).offer


def test_priority_comes_from_the_header_then_the_p0_identity_then_the_default():
    prio = lambda brief, role='hd-builder', env=None: Request(role, 'auto', 1, brief, env or {}).priority
    assert prio('PRIORITY: P1') == 'P1' and prio('MODE: REWORK\nPR: #1\npriority: p0\n') == 'P0'
    assert prio('') == 'P2' and prio('PRIORITY: P9') == 'P2'  # unknown is P2, never guessed higher
    assert prio('PRIORITY: P3', env={'PROXY_AGENT_CAP_OVERRIDE': 'P0:14600'}) == 'P0'
    assert prio('', 'cleanup-pr-runner') == 'P3' and prio('MODE: heartbeat', 'claude') == 'P3'  # housekeeping


def test_all_pools_full_a_p0_p1_or_p2_launch_asks_to_preempt_a_strictly_lower_lane_p3_never():
    full = Meter(pm=(False, 'over_budget burn=3 ceiling=2'))  # every pool, PM included, is at capacity
    for brief in ('PRIORITY: P0', 'PRIORITY: P1', 'PRIORITY: P2', ''):
        d = pick('hd-builder', brief=brief, meter=full, live={'spark': 10})
        assert (d.model, d.offer, d.preempt) == (None, '', (INK, 'spark')), brief
        assert d.preempt_pools[0] == 'spark' and set(d.preempt_pools) >= {'claude', 'codex'}
    # P3/housekeeping has nothing strictly lower, so it queues instead of asking.
    assert pick('hd-builder', brief='PRIORITY: P3', meter=full, live={'spark': 10}).preempt is None
    assert pick('cleanup-pr-runner', brief='MODE: sweep', meter=full, live={'spark': 10}).preempt is None


def test_only_a_full_pool_can_be_freed_unknown_cooldown_and_health_failures_do_not_authorize_it():
    unknown = Meter(**dict.fromkeys(('claude', 'ultra', 'codex', 'grok', 'opencode', 'sarvam', 'pm'), (False, 'cache_missing_or_stale')))
    assert not pick('hd-builder', brief='PRIORITY: P1', meter=unknown, spark=False).preempt
    d = pick('hd-builder', brief='PRIORITY: P1', meter=unknown, live={'spark': 10})  # Spark itself is full: free that pool only
    assert (d.preempt, d.preempt_pools) == ((INK, 'spark'), ('spark',))


def test_pm_in_process_is_offered_before_any_lane_is_preempted():
    d = pick('hd-builder', brief='PRIORITY: P1', meter=PM_HEADROOM, live={'spark': 10})
    assert d.offer and not d.preempt
    replay = decide(Request('hd-builder', 'auto', 1, 'PRIORITY: P1', {}), PM_HEADROOM, {'spark': 10}, lambda _: True, 10, offer=False,
                    spark_throughput=fast_spark)
    assert replay.preempt == (INK, 'spark') and not replay.offer  # a queue replay cannot take an offer, so it may preempt


def test_launcher_asks_the_helper_to_stop_a_strictly_lower_lane_in_every_full_pool(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(launcher.subprocess, 'run', lambda command, **kw: seen.append((command, kw)) or SimpleNamespace(returncode=3))
    args = parse(['hd-builder', str(tmp_path / 'brief.md')], {'PROXY_AGENT_NAME': 'incoming'})
    args.original = tmp_path / 'brief.md'
    req = Request('hd-builder', 'auto', 1, 'PRIORITY: P1', {})
    decision = SimpleNamespace(preempt=(INK, 'spark'), preempt_pools=('spark', 'claude'))
    assert launcher.preempt(args, req, {'PROXY_PREEMPT_WAIT_S': '7'}, decision) is False  # rc 3: nothing lower, the launch queues
    command, kw = seen[0]
    assert command[command.index('--for-priority') + 1] == 'P1' and command[command.index('--pool-full') + 1] == 'spark,claude'
    assert command[command.index('--wait') + 1] == '7' and '--override' not in command and kw['env']['PROXY_AGENT_PREEMPT'] == '1'
    req = Request('hd-builder', 'auto', 1, 'PRIORITY: P1', {'PROXY_AGENT_CAP_OVERRIDE': 'P0:14600'})
    seen.clear()
    launcher.preempt(args, req, {'PROXY_AGENT_CAP_OVERRIDE': 'P0:14600'}, decision)
    command = seen[0][0]
    assert command[command.index('--for-priority') + 1] == 'P0' and command[command.index('--override') + 1] == 'P0:14600'


def test_choose_preempts_once_then_readmits(tmp_path, monkeypatch):
    args = parse(['hd-builder', str(tmp_path / 'brief.md')], {'PROXY_AGENT_NAME': 'incoming'})
    args.original = tmp_path / 'brief.md'
    req = Request('hd-builder', 'auto', 1, 'PRIORITY: P1', {})
    full = SimpleNamespace(model=None, offer='', refused=False, preempt=(INK, 'spark'), preempt_pools=('spark',), reasons=())
    free = SimpleNamespace(model=INK, offer='', refused=False, preempt=None, preempt_pools=(), reasons=())
    decisions, asked = [full, full, free], []
    monkeypatch.setattr(launcher, 'evaluate', lambda *_a, **_k: decisions.pop(0))
    monkeypatch.setattr(launcher, 'spark_health', lambda _e: lambda _m: True)
    monkeypatch.setattr(launcher, 'preempt', lambda *a: asked.append(a[3]) or True)
    d = launcher.choose(args, req, {}, tmp_path / 'runs/.v2-admission/incoming.json')
    assert d.model == INK and asked == [full]
    decisions[:] = [full, full, full]
    asked.clear()
    monkeypatch.setattr(launcher, 'preempt', lambda *a: asked.append(a[3]) or False)  # nothing strictly lower: stays queued
    d = launcher.choose(args, req, {}, tmp_path / 'runs/.v2-admission/incoming.json')
    assert d.model is None and d.preempt and len(asked) == 1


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
    (tmp_path / 'runs').mkdir()
    (tmp_path / 'runs/spark-last-admit.json').write_text(json.dumps({'at': now}))
    monkeypatch.setattr(launcher, 'host_gate', lambda _: None)
    monkeypatch.setattr(launcher, 'Burn', lambda _, **kw: Meter())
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
    (tmp_path / 'spark-last-admit.json').write_text(json.dumps({'at': 990}))
    throughput = launcher.spark_throughput({'PROXY_SPARK_THROUGHPUT_CACHE': str(path), 'PROXY_SPARK_DASHBOARD_WS': '',
                                           'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)}, now=1000)
    decision = pick('hd-builder', brief='WORK_SHAPE: small-rework', live={'spark': live},
                    throughput=throughput, meter=Meter(claude=(True, 'ok')))
    if reason in ('spark_idle', 'spark_throughput_ok'):
        assert decision.model == INK
        assert throughput(live) == (True, reason)
    else:
        assert decision.model == SONNET
        assert decision.reasons == ((INK, reason), (TERRA, 'over_budget'))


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
    (tmp_path / 'spark-last-admit.json').write_text(json.dumps({'at': 990}))
    env = {'PROXY_SPARK_THROUGHPUT_CACHE': str(cache), 'PROXY_SPARK_DASHBOARD_WS': launcher.SPARK_DASHBOARD_WS,
           'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)}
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
    *[(role, True, 73, 'IN_PROCESS_AVAILABLE') for role in OFFER_ROLES],
    *[(role, False, 74, 'NO_CAPACITY') for role in OFFER_ROLES],
])
def test_launcher_rc_73_for_every_auto_role_while_pm_burn_has_headroom_else_74(tmp_path, monkeypatch, capsys, role, pm_ok,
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
@pytest.mark.parametrize('role', ['hd-proof-qa', 'pm-admission-reviewer'])
def test_review_cap_checks_before_reservation_and_passes_receipt_to_worker(tmp_path, monkeypatch, helper_rc, role):
    brief = tmp_path / 'brief.md'
    brief.write_text('PR: #101\n')
    req = Request(role, 'terra', 1, brief.read_text(), {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)})
    args = parse([role, str(brief), '--out', str(tmp_path / 'result.md')], {'PROXY_AGENT_NAME': 'review-lane'})
    fake_helper = tmp_path / 'proxy-review-cap.py'
    fake_helper.write_text(f'''import os, pathlib, sys
assert os.environ['PROXY_REVIEW_CAP_CALLER'] == 'proxy-agent'
action, role, brief = sys.argv[1:]
assert role == {role!r} and pathlib.Path(brief).read_text() == 'PR: #101\\n'
if action == 'reserve':
    assert os.environ['PROXY_REVIEW_CAP_COMPLETION'] == str(pathlib.Path(brief).parent / 'worker-envelope' / 'receipt.json')
    assert os.environ['PROXY_REVIEW_CAP_OUT'] == str(pathlib.Path(brief).parent / 'result.md')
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


TOKEN = 'ab' * 16


def release_fixture(tmp_path, monkeypatch, *, receipt, started=False, stage_fails=False):
    """start() with a real review-cap helper stub: records each action and its extra args; returns (start, jobdir, actions)."""
    brief = tmp_path / 'brief.md'
    brief.write_text('PR: #101\n')
    req = Request('hd-proof-qa', 'terra', 1, brief.read_text(), {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)})
    args = parse(['hd-proof-qa', str(brief), '--out', str(tmp_path / 'result.md')], {'PROXY_AGENT_NAME': 'review-lane'})
    helper = tmp_path / 'proxy-review-cap.py'
    helper.write_text(f'''import pathlib, sys
action, role, brief, *extra = sys.argv[1:]
with pathlib.Path(brief).with_name('actions').open('a') as f: f.write(" ".join([action, *extra]) + "\\n")
if action == 'reserve': print({TOKEN!r})
''')
    monkeypatch.setattr(launcher, 'helper', lambda _: str(helper))
    monkeypatch.setattr(launcher, 'host_gate', lambda _: None)
    monkeypatch.setattr(launcher, 'choose', lambda *_: pick('hd-proof-qa', 'terra', meter=Meter(codex=(True, 'ok'))))
    monkeypatch.setattr(launcher, 'cwd_for', lambda *_: tmp_path)
    monkeypatch.setattr(launcher, 'agent_doc', lambda *_: brief)
    monkeypatch.setattr(launcher, 'cleanup', lambda *_: None)
    jobdir = tmp_path / 'worker-envelope'
    jobdir.mkdir()
    monkeypatch.setattr(launcher.tempfile, 'mkdtemp', lambda **_: str(jobdir))

    def fake_state(_args, action, *_a, **_kw):
        if stage_fails and action == 'start':
            raise subprocess.CalledProcessError(1, 'run-state start')
        return SimpleNamespace(returncode=0, stdout='')

    monkeypatch.setattr(launcher, 'state', fake_state)
    monkeypatch.setattr(launcher, 'capture', lambda command, **_kw: SimpleNamespace(stdout='%7' if command[1] == 'new-window' else ''))
    original_run = subprocess.run
    monkeypatch.setattr(launcher.subprocess, 'run', lambda command, **kw: None if command[0] == 'tmux' else original_run(command, **kw))
    if started:
        (jobdir / 'runtime-handoff').touch()  # the worker forks its first segment only after touching this
    (jobdir / 'receipt.json').write_text(json.dumps(receipt))
    return lambda: launcher.start(args, req, [], []), jobdir, lambda: (tmp_path / 'actions').read_text().splitlines()


def test_capacity_refusal_before_any_segment_releases_the_exact_review_reservation(tmp_path, monkeypatch):
    run, _jobdir, actions = release_fixture(tmp_path, monkeypatch, receipt={'rc': 75, 'marker': '', 'reason': 'capacity-stop'})
    assert run() == 75
    assert actions() == ['check', 'reserve', f'release {TOKEN}']


def test_capacity_stop_after_a_segment_started_keeps_the_review_reservation(tmp_path, monkeypatch):
    run, _jobdir, actions = release_fixture(tmp_path, monkeypatch, receipt={'rc': 75, 'marker': '', 'reason': 'capacity-stop'}, started=True)
    assert run() == 75
    assert actions() == ['check', 'reserve']


@pytest.mark.parametrize('receipt', [{'rc': 0, 'marker': 'DONE', 'reason': ''}, {'rc': 143, 'marker': '', 'reason': 'wall'}])
def test_non_capacity_terminals_never_release_the_review_reservation(tmp_path, monkeypatch, receipt):
    run, _jobdir, actions = release_fixture(tmp_path, monkeypatch, receipt=receipt)
    run()
    assert actions() == ['check', 'reserve']


def test_failure_staging_the_worker_releases_the_review_reservation(tmp_path, monkeypatch):
    run, _jobdir, actions = release_fixture(tmp_path, monkeypatch, receipt={'rc': 0}, stage_fails=True)
    with pytest.raises(subprocess.CalledProcessError):
        run()
    assert actions() == ['check', 'reserve', f'release {TOKEN}']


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
                           'sysctl': 'printf "used = 0M\\n"', 'ps': 'printf "1 /sbin/launchd\\n"',
                           'git': 'exit 91', 'tmux': 'exit 91', 'claude': 'exit 91', 'gh': '''printf '%s\\n' '{"closingIssuesReferences":[]}' '''}.items():
            p = stubs / name
            p.write_text('#!/bin/bash\n' + text + '\n')
            p.chmod(0o700)
        for name in ('proxy-agent.sh', 'proxy-agent-v2.sh', 'proxy_dispatch.py', 'proxy_launcher.py', 'proxy_pools.py', 'proxy_burn.py',
                     'proxy-run-state.py', 'proxy-burn-shadow.py', 'proxy_bans.py', 'grok_meter.py'):
            source = SCRIPT_DIR / name if (SCRIPT_DIR / name).is_file() else LEGACY / name
            shutil.copy2(source, scripts / name)
        helper_dir = home / '.local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2'
        helper_dir.parent.mkdir(parents=True)
        helper_dir.symlink_to(scripts, target_is_directory=True)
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
                   SPARK_MODELS_URL=base + '/v1/models', PROXY_BURN_V2_CACHE=str(cache), GROK_LOG_DIR=str(tmp_path / 'grok-logs'))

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


def lane_fixture(tmp_path, monkeypatch):
    """A real PM checkout (with an origin) and a lane worktree root; returns (repo, root, git)."""
    repo, remote, root = (tmp_path / p for p in ('pm-checkout', 'origin.git', 'lanes'))
    repo.mkdir()
    git = launcher.git
    git(tmp_path, 'init', '--bare', str(remote))
    git(repo, 'init', '-b', 'main')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '--allow-empty', '-m', 'fixture')
    git(repo, 'remote', 'add', 'origin', str(remote))
    git(repo, 'push', 'origin', 'HEAD:refs/heads/main')
    for key, value in {'PM_REPO': repo, 'WORKTREES': root, 'MIRROR': root / '.source.git'}.items():
        monkeypatch.setattr(launcher, key, value)
    return repo, root, git


def test_durable_mirror_survives_new_worktree_root(tmp_path, monkeypatch):
    repo, root, git = lane_fixture(tmp_path, monkeypatch)
    durable = tmp_path / 'cache' / 'source.git'
    monkeypatch.setattr(launcher, 'MIRROR', durable)
    monkeypatch.setattr(launcher, 'requested_branch', lambda _: None)
    args = parse(['hd-builder', str(tmp_path / 'brief.md')], {'PROXY_AGENT_NAME': 'first'})
    req = Request('hd-builder', 'auto', 1, '', {})
    launcher.cwd_for(args, req)
    first = git(durable, 'rev-parse', 'refs/remotes/origin/main')
    monkeypatch.setattr(launcher, 'WORKTREES', tmp_path / 'fresh-lanes')
    args.name = 'second'
    lane = launcher.cwd_for(args, req)
    assert git(lane, 'rev-parse', 'HEAD') == first
    assert git(lane, 'rev-parse', '--git-common-dir') == str(durable)


def test_durable_mirror_seeds_without_disturbing_legacy_lane(tmp_path, monkeypatch):
    repo, root, git = lane_fixture(tmp_path, monkeypatch)
    root.mkdir(mode=0o700)
    legacy = root / '.source.git'
    git(root, 'clone', '--bare', str(repo), str(legacy))
    git(legacy, 'remote', 'set-url', 'origin', git(repo, 'remote', 'get-url', 'origin'))
    git(repo, 'push', 'origin', 'HEAD:refs/heads/occupied')
    git(legacy, 'branch', 'occupied', 'main')
    old_lane = root / 'old-lane'
    git(legacy, 'worktree', 'add', str(old_lane), 'occupied')
    (old_lane / 'unsaved').write_text('keep')
    durable = tmp_path / 'cache' / 'source.git'
    monkeypatch.setattr(launcher, 'MIRROR', durable)
    args = parse(['hd-builder', str(tmp_path / 'brief.md')], {'PROXY_AGENT_NAME': 'new-lane'})
    req = Request('hd-builder', 'auto', 1, '', {})
    monkeypatch.setattr(launcher, 'requested_branch', lambda _: None)
    lane = launcher.cwd_for(args, req)
    assert git(lane, 'rev-parse', '--git-common-dir') == str(durable)
    assert git(durable, 'rev-parse', 'refs/heads/occupied') == git(old_lane, 'rev-parse', 'HEAD')
    assert (old_lane / 'unsaved').read_text() == 'keep'
    args.name = 'other-lane'
    monkeypatch.setattr(launcher, 'requested_branch', lambda _: 'occupied')
    with pytest.raises(launcher.Refusal, match='BRANCH_LOCKED'):
        launcher.cwd_for(args, req)
    assert (old_lane / 'unsaved').read_text() == 'keep'


PM_LANE_ROLES = ('customer-artifact-investigator', 'mop-main-repair', 'pm-ops-tooling', 'pm-admission-reviewer', 'growth')
DEV_LANE_ROLES = ('hd-builder', 'hd-planner', 'hd-proof-qa', 'hd-investigator', 'remote-qa-runner')


@pytest.mark.parametrize('role', (*PM_LANE_ROLES, *DEV_LANE_ROLES))
def test_every_lane_type_gets_its_own_worktree_and_the_pm_checkout_is_never_touched(tmp_path, monkeypatch, role):
    repo, root, git = lane_fixture(tmp_path, monkeypatch)
    brief = 'PR: #5\nBRANCH: docs/13979-lcs-receipt\n'  # a PM role must not resolve or check out a branch in the PM checkout
    args = parse([role, str(tmp_path / 'brief.md'), '--cwd', str(repo)], {'PROXY_AGENT_NAME': 'lane-' + role[:12]})
    req = Request(role, 'auto', 1, brief, {})
    assert req.pm_role == (role in PM_LANE_ROLES)
    if not req.pm_role:
        monkeypatch.setattr(launcher, 'requested_branch', lambda _b: None)  # the dev branch lookup needs GitHub; not under test
    lane = launcher.cwd_for(args, req)
    launcher.refuse_pm_checkout(lane)
    assert lane == root / args.name and lane != repo.resolve() and repo.resolve() not in lane.resolve().parents
    assert git(lane, 'rev-parse', '--show-toplevel') == str(lane.resolve()) != str(repo.resolve())
    assert git(repo, 'branch', '--show-current') == 'main'


def test_refuse_pm_checkout_covers_the_checkout_its_subdirectories_and_symlinks(tmp_path, monkeypatch):
    repo, root, _git = lane_fixture(tmp_path, monkeypatch)
    (repo / 'sub').mkdir()
    (tmp_path / 'alias').symlink_to(repo)
    for cwd in (repo, repo / 'sub', tmp_path / 'alias', tmp_path / 'alias/sub', repo / '..' / repo.name):
        with pytest.raises(launcher.Refusal, match='LANE_CWD_IS_PM_CHECKOUT') as exc:
            launcher.refuse_pm_checkout(cwd)
        assert exc.value.rc == 2
    launcher.refuse_pm_checkout(root / 'proxy-lane')  # a lane worktree is fine


@pytest.mark.parametrize('dry_run', [False, True])
def test_start_refuses_to_run_a_lane_in_the_pm_checkout(tmp_path, monkeypatch, capsys, dry_run):
    repo, root, _git = lane_fixture(tmp_path, monkeypatch)
    brief = tmp_path / 'brief.md'
    brief.write_text('ISSUE: none\n')
    env = {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs')}
    args = parse(['customer-artifact-investigator', str(brief), '--out', str(tmp_path / 'result.md'), *(['--dry-run'] if dry_run else [])],
                 {'PROXY_AGENT_NAME': 'proxy-lane-a'})
    req = Request('customer-artifact-investigator', 'auto', 1, brief.read_text(), env)
    reserved = []
    for name, value in {'host_gate': lambda _e: None, 'state': lambda *_a, **_k: SimpleNamespace(returncode=0),
                        'choose': lambda *_a, **_k: SimpleNamespace(refused=False, offer='', model=TERRA, preempt=None, reasons=()),
                        'cwd_for': lambda *_a: repo, 'agent_doc': lambda *_a: brief,
                        'review': lambda _a, action: reserved.append(action) or ''}.items():
        monkeypatch.setattr(launcher, name, value)
    if dry_run:  # a dry run reports the lane's own worktree, never the PM checkout
        assert launcher.start(args, req, [], []) == 0
        assert f'"cwd": "{root / args.name}"' in capsys.readouterr().err
        return
    with pytest.raises(launcher.Refusal, match='LANE_CWD_IS_PM_CHECKOUT') as exc:
        launcher.start(args, req, [], [])
    assert exc.value.rc == 2 and 'reserve' not in reserved  # nothing was reserved or staged for it


def test_start_logs_why_earlier_candidates_were_skipped_when_a_later_model_is_chosen(tmp_path, monkeypatch, capsys):
    repo, root, _git = lane_fixture(tmp_path, monkeypatch)
    brief = tmp_path / 'brief.md'
    brief.write_text('ISSUE: none\n')
    args = parse(['customer-artifact-investigator', str(brief), '--out', str(tmp_path / 'result.md'), '--dry-run'],
                 {'PROXY_AGENT_NAME': 'proxy-lane-a'})
    req = Request('customer-artifact-investigator', 'auto', 1, brief.read_text(), {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs')})
    skipped = []
    for name, value in {'host_gate': lambda _e: None, 'state': lambda *_a, **_k: SimpleNamespace(returncode=0),
                        'choose': lambda *_a, **_k: SimpleNamespace(refused=False, offer='', model=TERRA, preempt=None, reasons=tuple(skipped)),
                        'cwd_for': lambda *_a: root / args.name, 'agent_doc': lambda *_a: brief,
                        'review': lambda _a, action: ''}.items():
        monkeypatch.setattr(launcher, name, value)
    assert launcher.start(args, req, [], []) == 0
    assert 'REJECTED_CANDIDATES' not in capsys.readouterr().err  # nothing was skipped: no extra line
    skipped += [('claude-sonnet-5-5', 'over_weekly_pace weekly_burn=2.9300 weekly_ceiling=0.4200 rotation=no_team_account_with_measured_headroom'),
                ('ultra/claude-sonnet-5-5', 'cooldown_until=1800000000')]
    assert launcher.start(args, req, [], []) == 0
    err = capsys.readouterr().err
    assert ('proxy-agent: REJECTED_CANDIDATES claude-sonnet-5-5:over_weekly_pace weekly_burn=2.9300 weekly_ceiling=0.4200 '
            'rotation=no_team_account_with_measured_headroom | ultra/claude-sonnet-5-5:cooldown_until=1800000000') in err
    assert f'model={TERRA} ' in err  # the selection line is unchanged


def test_resuming_a_lane_whose_stored_cwd_is_the_pm_checkout_is_refused(tmp_path, monkeypatch):
    import proxy_dispatch
    repo, root, _git = lane_fixture(tmp_path, monkeypatch)
    brief = tmp_path / 'brief.md'
    brief.write_text('ISSUE: none\n')
    monkeypatch.setattr(proxy_dispatch, 'route', lambda argv, _env: ('v2', argv))
    stored = {'cwd': str(repo)}
    monkeypatch.setattr(launcher, 'state', lambda *_a, **_k: SimpleNamespace(stdout=launcher.shlex.join([
        'TYPE=customer-artifact-investigator', f"CWD={stored['cwd']}", f'PROMPT_FILE={brief}', f'PROXY_RESUME_ORIGINAL={brief}', 'PM_ROLE=1'])))
    args = parse(['--resume', 'proxy-old-pm-lane', '--model', TERRA], {})
    with pytest.raises(launcher.Refusal, match='LANE_CWD_IS_PM_CHECKOUT'):
        launcher.hydrate(args, {})
    stored['cwd'] = str(root / 'proxy-old-pm-lane')  # a lane that already lives in its own worktree resumes as before
    assert launcher.hydrate(parse(['--resume', 'proxy-old-pm-lane', '--model', TERRA], {}), {}).role == 'customer-artifact-investigator'


@pytest.mark.parametrize('check_rc', [0, 76])
def test_review_cap_check_still_runs_before_an_offer_and_an_offer_reserves_nothing(tmp_path, monkeypatch, capsys, check_rc):
    monkeypatch.setattr(launcher, 'restrictions', lambda *_: (None, ''))
    brief = tmp_path / 'brief.md'
    brief.write_text('PR: #101\n')
    meter, now = tmp_path / 'burn.json', time.time()
    meter.write_text(json.dumps({'version': 1, 'generated_at': now, 'max_age_seconds': 600, 'pools': {
        'pm': {'observed_at': now, 'burn': 1, 'budget': 10, 'per_lane_rate': 0.1}}}))
    for key, value in {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs'), 'PROXY_AGENT_STATE_DIR': str(tmp_path),
                       'PROXY_BURN_V2_CACHE': str(meter), 'SPARK_PROXY_CAP': '0', 'PROXY_AGENT_DRY_RUN': '0',
                       'PROXY_LAUNCHER_QUEUE_REPLAY': '0', 'PROXY_AGENT_PREEMPT': '0'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(launcher, 'HOME', tmp_path)
    monkeypatch.setattr(launcher, 'host_gate', lambda _: None)
    monkeypatch.setattr(launcher, 'live_pools', lambda *_a, **_kw: {})
    monkeypatch.delenv('PROXY_AGENT_NAME', raising=False)
    monkeypatch.setattr(launcher, 'lane_running', lambda *_a: '')
    monkeypatch.setattr(launcher, 'state', lambda *_a, **_kw: SimpleNamespace(returncode=0))
    actions = []

    def cap(_args, action):
        actions.append(action)
        if check_rc:
            raise launcher.Refusal(76, 'REVIEW_CAP_REFUSED_OR_UNAVAILABLE')
        return ''

    monkeypatch.setattr(launcher, 'review', cap)
    rc = launcher.main(['pm-admission-reviewer', str(brief), '--model', 'auto'])
    out, err = capsys.readouterr()
    assert actions == ['check'] and (rc, 'IN_PROCESS_AVAILABLE' in out + err) == ((76, False) if check_rc else (73, True))


def test_tmux_session_target_never_names_window_index():
    assert launcher.tmux_session({}) == '0:'
    assert launcher.tmux_session({'PROXY_AGENT_TMUX_SESSION': 'main'}) == 'main:'
    assert launcher.tmux_session({'PROXY_AGENT_TMUX_SESSION': '0:3'}) == '0:3'

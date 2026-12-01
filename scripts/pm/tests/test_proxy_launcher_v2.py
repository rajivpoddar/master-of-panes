"""Focused, offline contract tests for the V2 candidate; no provider calls."""
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

import pytest

PM = Path(__file__).resolve().parents[1]
SCRIPT_DIR = PM / 'proxy-launcher-v2'
LEGACY = PM / 'shared-assets/claude/scripts'
sys.path.insert(0, str(SCRIPT_DIR))
from proxy_burn import Burn
from proxy_launcher import parse
from proxy_pools import INK, SOL, Request, decide, pool_of, policy_reason, resolved_type


class Meter:
    def __init__(self, **details):
        self.details = details

    def check(self, pool, live):
        return self.details.get(pool, (False, 'over_budget'))

    def cooldown(self, model, pool):
        return self.details.get('cooldown', {}).get(model, '')


def pick(role, pin='auto', brief='', env=None, *, meter=None, live=None, spark=True):
    r = Request(role, pin, 1, brief, env or {})
    return decide(r, meter or Meter(), live or {}, lambda m: spark, 10)


@pytest.mark.parametrize('pin', ['AUTO', 'auto(high)', 'hy4-flash-free(high)', 'opencode-go-muse-spark-1.3-contributor[1m]',
                                 'gemini-4-hydrogen-xhigh', 'claude-opus-5-5-high'])
def test_deny_router_equivalent_identity_even_with_eligibility_override(pin):
    req = Request('hd-builder', pin, 1, 'WORK_SHAPE: small-rework', {'PROXY_AGENT_INKLING_TYPE_OK': 'rajiv:1234.5678'})
    d = decide(req, Meter(claude=(True, 'ok'), opencode=(True, 'ok')), {}, lambda m: True, 10)
    assert d.refused and not d.model and not d.preempt


def test_strict_p0_pin_in_cooldown_neither_falls_through_nor_preempts():
    d = pick('hd-builder', 'sol', 'PRIORITY: P0', meter=Meter(claude=(True, 'ok'), cooldown={SOL: 'cooldown_until=9999'}))
    assert not d.model and not d.offer and not d.preempt
    assert d.reasons == ((SOL, 'cooldown_until=9999'),)


def test_local_first_for_small_rework_but_not_unspecified_or_discovery():
    assert pick('hd-builder', brief='WORK_SHAPE: small-rework').model == INK
    assert pick('hd-builder').model is None
    assert pick('hd-investigator', brief='WORK_SHAPE: small-rework').model is None
    assert pick('hd-investigator', env={'PROXY_AGENT_INKLING_TYPE_OK': 'rajiv:1234.5678'}).model == INK


@pytest.mark.parametrize('pool', ['opencode', 'grok', 'sarvam'])
def test_middle_tier_walk_reaches_new_paid_pools(pool):
    assert pool_of(pick('hd-builder', meter=Meter(**{pool: (True, 'burn=1 ceiling=2')})).model) == pool


def test_unknown_is_not_pressure_that_authorizes_preemption():
    assert not pick('hd-builder', 'sol', 'PRIORITY: P0', meter=Meter(codex=(False, 'cache_missing_or_stale'))).preempt
    assert pick('hd-builder', 'sol', 'PRIORITY: P0', meter=Meter(codex=(False, 'over_budget burn=3 ceiling=2'))).preempt == (SOL, 'codex')


def test_pm_offer_never_for_reviews_queue_replay_pins_or_p0():
    m = Meter(pm=(True, 'burn=0.5 ceiling=1'))
    assert pick('claude', brief='MODE: hourly', meter=m).offer
    for role in ('pm-admission-reviewer', 'hd-proof-qa'):
        assert not pick(role, meter=m).offer
    assert not pick('claude', 'terra', 'MODE: hourly', meter=m).offer
    assert not pick('claude', brief='PRIORITY: P0\nMODE: heartbeat', meter=m).offer
    request = Request('claude', 'auto', 1, 'MODE: hourly', {})
    assert not decide(request, m, {}, lambda _: False, 10, offer=False).offer


def test_damping_includes_pending_candidate_and_rejects_stale(tmp_path):
    cache = tmp_path / 'meters.json'
    cache.write_text(json.dumps({'version': 1, 'generated_at': 1000, 'max_age_seconds': 600, 'pools': {
        'grok': {'observed_at': 1000, 'burn': 2.0, 'budget': 3.0, 'per_lane_rate': 0.5, 'valid_until': 3000}}}))
    env = {'PROXY_BURN_V2_CACHE': str(cache)}
    burn = Burn(env, now=1000)
    assert burn.check('grok', 1)[0]
    assert burn.check('grok', 2)[1].startswith('over_budget')
    assert not Burn(env, now=1601).check('grok', 0)[0]


def test_compat_alias_and_resume_argv_preserve_requested_model():
    assert resolved_type('pm-hotfix', 'MODE - PLAN\n') == 'hd-planner'
    assert resolved_type('pm-proof-qa', '') == 'hd-proof-qa'
    a = parse(['--resume', 'proxy-123', '--model', 'gpt-6.2-sol(xhigh)'], {})
    b = parse(['hd-builder', '/tmp/archive', '--resume', 'proxy-123', '--model', 'gpt-6.2-sol(xhigh)'], {})
    assert (a.resume, a.model) == (b.resume, b.model)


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
        for name in ('proxy-agent.sh', 'proxy-agent-v2.sh', 'proxy_launcher.py', 'proxy_pools.py', 'proxy_burn.py',
                     'proxy-run-state.py', 'proxy-burn-shadow.py'):
            source = SCRIPT_DIR / name if (SCRIPT_DIR / name).is_file() else LEGACY / name
            shutil.copy2(source, scripts / name)
        (scripts / 'proxy-review-cap.py').write_text('import sys\nassert sys.argv[1] in {"preview", "check"}\n')
        # Be explicit about controlled conditions; these are not recovered historic meters.
        observed = time.time()
        pools = {p: {'observed_at': observed, 'valid_until': observed + 600, 'budget': 10, 'burn': 1, 'per_lane_rate': .1}
                 for p in ('codex', 'ultra', 'opencode', 'sarvam', 'grok', 'pm')}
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
            result = subprocess.run([str(scripts / 'proxy-agent-v2.sh'), *argv], cwd=tmp_path,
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
            assert pool_of(v2_model) in {'codex', 'ultra', 'opencode', 'sarvam', 'grok'}
    else:
        assert v2_rc in {73, 74, 75, 76}

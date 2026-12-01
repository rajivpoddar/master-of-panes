"""Launcher contract with a disposable home, loopback model probe and mock PM/Slack CLIs.

Rajiv D0AMF0XE6TS thread 1795921348.786679, ts 1795921496.807969 ("ok"): an exact explicit --model is a PIN that queues at capacity or cooldown and never
falls through to another model (trigger: pools full, so `--model gpt-6.1-terra` ran three lanes on hy4-flash-free).
Written for the repo; not run on the host (MoP policy).
"""
import contextlib
import http.server
import json
import os
import re
from pathlib import Path
import subprocess
import threading
import time

import pytest

SCRIPTS = Path(__file__).parents[1] / 'shared-assets/claude/scripts'


def executable(path, body):
    path.write_text(body)
    path.chmod(0o700)


@contextlib.contextmanager
def model_probe():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *_args):
            pass

    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def launch(tmp_path):
    scripts = tmp_path / '.claude/scripts'
    scripts.mkdir(parents=True)
    state = scripts.parent / 'state'
    state.mkdir()
    (scripts / 'proxy-run-state.py').symlink_to(SCRIPTS / 'proxy-run-state.py')
    (scripts / 'pm-ops.py').write_text('''import json, os, sys
from pathlib import Path
with (Path(os.environ['HOME']) / 'ledger.jsonl').open('a') as f:
    print(json.dumps(sys.argv[1:]), file=f)
if '--print-id' in sys.argv:
    print(47123)
''')
    executable(scripts / 'slack-send.sh', '''#!/bin/bash
[[ "$*" == '-c D0AMF0XE6TS -f' ]] || exit 2
printf 'DM_MOCK\\n' >> "$HOME/dm.log"
/bin/cat >> "$HOME/dm.log"
printf "OK ts=123.456 channel=D0AMF0XE6TS\\n"
''')
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    executable(bindir / 'memory_pressure', '#!/bin/bash\nprintf "System-wide memory free percentage: 60%%\\n"\n')
    executable(bindir / 'sysctl', '#!/bin/bash\nprintf "used = 0M\\n"\n')
    executable(bindir / 'df', '#!/bin/bash\nprintf "Filesystem 1024-blocks Used Available Capacity Mounted\\nfixture 100000000 1 99999999 1%% /\\n"\n')
    brief = tmp_path / 'echo brief.md'
    brief.write_text('ISSUE: #15001 — echo ECHO.\n')

    def run(model, *, dry=False, pm_live=1, typ='hd-builder', brief_text=None, brief_name='echo brief.md', **overrides):
        (state / 'pm-subagents.json').write_text(json.dumps({'agents': [{'status': 'running'}] * pm_live}))
        brief_file = brief
        if brief_text is not None:
            brief_file = tmp_path / brief_name
            brief_file.write_text(brief_text)
        with model_probe() as base:
            env = dict(HOME=str(tmp_path), PATH=f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                       PROXY_AGENT_SANDBOX='0', PROXY_AGENT_NAME='proxy-fixture', PROXY_AGENT_STUB_POOL_LIVE='1',
                       PROXY_AGENT_OUT_DIR=str(tmp_path / 'out'), PROXY_BURN_GATE='shadow', PM_SUBAGENT_CAP='0',
                       CLAUDE_PROXY_CAP='1', ULTRA_PROXY_CAP='1', HY4_PROXY_CAP='1', CODEX_PROXY_CAP='1',
                       CLIPROXY_API_KEY='fixture-only', PROXY_AGENT_GROK_BASE=base,
                       INKLING_HEALTH_URL='http://127.0.0.1:9/v1/models')  # closed port: the tier walk never meets the real LAN Spark relay
            if dry:
                env['PROXY_AGENT_DRY_RUN'] = '1'
            env.update(overrides)
            return subprocess.run(['bash', str(SCRIPTS / 'proxy-agent.sh'), typ, str(brief_file), '--model', model],
                                  cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    return run


def test_capped_exact_pin_queues_without_falling_to_another_model(launch):
    # Claude is full (1/1) while ultra has room: the exact id is a pin, so the launch queues instead of landing on ultra (or, in the incident, on hy4).
    run = launch('claude-sonnet-5-5', dry=True, ULTRA_PROXY_CAP='2')
    assert run.returncode == 74, run.stderr
    assert 'PIN_QUEUE model=claude-sonnet-5-5' in run.stderr
    assert 'POOL_FALLTHROUGH' not in run.stderr
    assert 'ultra/claude-sonnet-5-5' not in run.stderr and 'hy4-flash-free' not in run.stderr
    assert 'obligation=preview dm=mocked' in run.stderr


@pytest.mark.parametrize('alias,pool_env,pool', (('sonnet', 'CLAUDE_PROXY_CAP', 'claude'), ('terra', 'CODEX_PROXY_CAP', 'codex'),
                                                  ('opus', 'CLAUDE_PROXY_CAP', 'claude'), ('luna', 'CODEX_PROXY_CAP', 'codex'), ('haiku', 'CLAUDE_PROXY_CAP', 'claude')))
def test_an_explicit_alias_is_an_exact_pin_that_queues(launch, alias, pool_env, pool):
    # `--model terra` is gpt-6.1-terra (the incident's alias): with its pool full the launch queues, it never walks the MID level (and never lands on ultra or hy4).
    run = launch(alias, dry=True, ULTRA_PROXY_CAP='2', **{pool_env: '1'})
    assert run.returncode == 74, run.stderr
    assert f'PIN_QUEUE model={alias}' in run.stderr
    assert f'({pool} pool_cap)' in run.stderr
    assert 'POOL_FALLTHROUGH' not in run.stderr and 'ultra/claude' not in run.stderr and 'hy4-flash-free' not in run.stderr
    assert 'obligation=preview dm=mocked' in run.stderr


def test_auto_alone_keeps_the_tier_walk(launch):
    run = launch('auto', dry=True, ULTRA_PROXY_CAP='2')
    assert run.returncode == 0, run.stderr
    assert 'PIN_QUEUE' not in run.stderr and 'POOL_FALLTHROUGH' not in run.stderr
    assert 'tier=MID model=ultra/claude-sonnet-5-5' in run.stderr


def test_pinned_model_in_recorded_cooldown_queues(launch, tmp_path):
    state = tmp_path / '.cache/proxy-agent'
    state.mkdir(parents=True)
    until = int(time.time()) + 3600
    (state / 'quota.json').write_text(json.dumps({'claude-sonnet-5-5_exhausted_until': until}))
    run = launch('claude-sonnet-5-5', dry=True, CLAUDE_PROXY_CAP='9', ULTRA_PROXY_CAP='9')
    assert run.returncode == 74, run.stderr
    assert f'REFUSED primary claude-sonnet-5-5 (cooldown until={until})' in run.stderr
    assert 'PIN_QUEUE model=claude-sonnet-5-5' in run.stderr and 'POOL_FALLTHROUGH' not in run.stderr
    assert re.search(r'claude=1/\d+ cooldown=claude-sonnet-5-5', run.stderr), run.stderr  # capped roles are clamped to PROXY_AGENT_CLAUDE_CAP, so the cap is not CLAUDE_PROXY_CAP
    assert 'ultra/claude-sonnet-5-5' not in run.stderr


def test_pin_with_room_and_no_cooldown_is_not_queued(launch, tmp_path):
    state = tmp_path / '.cache/proxy-agent'
    state.mkdir(parents=True)
    (state / 'quota.json').write_text(json.dumps({'claude-sonnet-5-5_exhausted_until': int(time.time()) - 60}))  # expired window
    run = launch('claude-sonnet-5-5', dry=True, CLAUDE_PROXY_CAP='9')
    assert 'PIN_QUEUE' not in run.stderr and 'cooldown until' not in run.stderr and 'POOL_FALLTHROUGH' not in run.stderr


def _burn_helper(tmp_path, line):
    helper = tmp_path / 'burn-helper.py'
    helper.write_text(f'print({line!r})\n')
    return dict(PROXY_PM_BURN_HELPER=str(helper))


def _no_queue_row(tmp_path):
    ledger = tmp_path / 'ledger.jsonl'
    text = ledger.read_text() if ledger.exists() else ''
    return 'agent_launch_queued' not in text and 'proxy_relaunch' not in text and not (tmp_path / 'dm.log').exists()


# Rajiv D0AMF0XE6TS thread 1795929741.230159, ts 1795930538.777379 ("ok. also check burn rate before returning"), then thread 1796094207.884389, ts 1796094323.538239
# ("drop the cap. suggestion should be based on pm burn rate rather than cap."): a short housekeeping launch that would queue returns rc 73 (IN_PROCESS_AVAILABLE,
# no queue row) whenever the live PM burn is at or below its ceiling. The fixture sets PM_SUBAGENT_CAP=0 (the former "never in-process"), which must not matter.
@pytest.mark.parametrize('typ,brief', (('growth', None), ('pm-triage-agent', None), ('cleanup-pr-runner', None),
                                       ('claude', 'MODE: hourly heartbeat\nPost the hourly report.\n'),
                                       ('claude', '\nMODE: pm-escalation-ladder\nDecide.\n')))
def test_housekeeping_with_room_and_burn_ok_returns_in_process_without_queuing(launch, tmp_path, typ, brief):
    run = launch('auto', pm_live=0, typ=typ, brief_text=brief, **_burn_helper(tmp_path, 'status=ok burn=0.31 ceiling=0.59'))
    assert run.returncode == 73, run.stderr
    assert f'IN_PROCESS_AVAILABLE type={typ} burn=0.31 ceiling=0.59' in run.stdout
    assert 'cap=' not in run.stdout and 'live=' not in run.stdout
    assert 'QUEUED_AWAITING_OVERRIDE' not in run.stderr
    assert _no_queue_row(tmp_path)


@pytest.mark.parametrize('helper_line,reason', (('status=over burn=1.02 ceiling=0.59', 'burn'), ('status=unreadable reason=burn_or_ceiling_missing', 'unreadable'),
                                                ('', 'unreadable')))
def test_housekeeping_over_burn_or_unreadable_still_queues(launch, tmp_path, helper_line, reason):
    run = launch('auto', pm_live=0, typ='growth', **_burn_helper(tmp_path, helper_line))
    assert run.returncode == 74, run.stderr
    assert f'IN_PROCESS_REFUSED reason={reason}' in run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stdout + run.stderr.replace('IN_PROCESS_REFUSED', '')
    assert 'QUEUED_AWAITING_OVERRIDE' in run.stderr


# CTO REVISE C0ALZJHGE49 thread 1795922902.074579, ts 1795931186.348889: the REAL proxy-pm-burn.py runs here (no PROXY_PM_BURN_HELPER stub) against a fake
# dial module and a fake snapshotter. status=ok needs refresh rc 0 AND a PM weekly sample stamped by that refresh or later; P0 is never offered rc 73.
def _live_burn(tmp_path, *, refresh_rc, sample_age):
    dial = tmp_path / 'fake-dial.py'
    dial.write_text(f'''import time
class _Mod:
    LOG = "unused"
def load_shared():
    return _Mod()
def pm_snapshot(mod, now):
    return {{"burn": 0.20, "budget": 0.59, "ts": time.time() - {sample_age!r}, "decision": "below"}}
def pm_burn_untrusted(pm):
    return False
''')
    snap = tmp_path / 'fake-snapshotter.py'
    snap.write_text(f'import sys\nsys.exit({refresh_rc!r})\n')
    return dict(PROXY_BURN_DIAL=str(dial), PM_BURN_SNAPSHOTTER=str(snap))


@pytest.mark.parametrize('refresh_rc,sample_age,why', ((1, 3600, 'failed refresh, older low-burn sample'),
                                                       (0, 3600, 'empty refresh (rc 0, no new row), older low-burn sample')))
def test_housekeeping_with_unfresh_burn_sample_queues(launch, tmp_path, refresh_rc, sample_age, why):
    brief = 'MODE: hourly heartbeat\nPost the hourly report.\n'
    run = launch('auto', pm_live=0, typ='claude', brief_text=brief, **_live_burn(tmp_path, refresh_rc=refresh_rc, sample_age=sample_age))
    assert run.returncode == 74, f'{why}: {run.stderr}'
    assert 'IN_PROCESS_REFUSED reason=unreadable' in run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stdout + run.stderr.replace('IN_PROCESS_REFUSED', '')
    assert 'QUEUED_AWAITING_OVERRIDE' in run.stderr


def test_pm_burn_no_refresh_env_no_longer_bypasses_the_refresh_check(launch, tmp_path):
    # CTO REVISE ts 1795931659.978889: the old harness-only bypass skipped the refresh and read the older low-burn sample as ok (rc 73). Now it is an ordinary env var.
    brief = 'MODE: hourly heartbeat\nPost the hourly report.\n'
    run = launch('auto', pm_live=0, typ='claude', brief_text=brief, PM_BURN_NO_REFRESH='1', **_live_burn(tmp_path, refresh_rc=1, sample_age=3600))
    assert run.returncode == 74, run.stderr
    assert 'IN_PROCESS_REFUSED reason=unreadable' in run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stdout + run.stderr.replace('IN_PROCESS_REFUSED', '')
    assert 'QUEUED_AWAITING_OVERRIDE' in run.stderr


def test_housekeeping_with_fresh_sample_below_ceiling_exits_73_without_a_queue_row(launch, tmp_path):
    brief = 'MODE: hourly heartbeat\nPost the hourly report.\n'
    run = launch('auto', pm_live=0, typ='claude', brief_text=brief, **_live_burn(tmp_path, refresh_rc=0, sample_age=0))
    assert run.returncode == 73, run.stderr
    assert 'IN_PROCESS_AVAILABLE type=claude burn=0.20 ceiling=0.59' in run.stdout
    assert 'QUEUED_AWAITING_OVERRIDE' not in run.stderr
    assert _no_queue_row(tmp_path)


def test_same_housekeeping_brief_tagged_p0_queues_and_is_never_offered(launch, tmp_path):
    brief = 'MODE: hourly heartbeat\nPost the hourly report.\n'
    run = launch('auto', pm_live=0, typ='claude', brief_text=brief, PROXY_AGENT_CAP_OVERRIDE='P0:15001',
                 **_live_burn(tmp_path, refresh_rc=0, sample_age=0))
    assert run.returncode == 74, run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stdout + run.stderr and 'IN_PROCESS_REFUSED' not in run.stderr
    assert 'QUEUED_AWAITING_OVERRIDE' in run.stderr


@pytest.mark.parametrize('cap', ('0', '1', 'garbage', ''))
def test_busy_pm_pool_and_any_cap_still_offers_in_process_when_burn_is_ok(launch, tmp_path, cap):
    # Used to queue: pm_live=1 at PM_SUBAGENT_CAP=1 (no free PM slot) and cap 0 both skipped the offer. Burn is the only gate now.
    run = launch('auto', pm_live=3, typ='claude', brief_text='MODE: hourly heartbeat\nPost the hourly report.\n', PM_SUBAGENT_CAP=cap,
                 **_burn_helper(tmp_path, 'status=ok burn=0.10 ceiling=0.59'))
    assert run.returncode == 73, run.stderr
    assert 'IN_PROCESS_AVAILABLE type=claude burn=0.10 ceiling=0.59' in run.stdout
    assert _no_queue_row(tmp_path)


def test_busy_pm_pool_with_burn_over_still_queues(launch, tmp_path):
    run = launch('auto', pm_live=0, typ='claude', brief_text='MODE: hourly heartbeat\nPost the hourly report.\n', **_burn_helper(tmp_path, 'status=over burn=1.02 ceiling=0.59'))
    assert run.returncode == 74, run.stderr
    assert 'IN_PROCESS_REFUSED reason=burn' in run.stderr and 'QUEUED_AWAITING_OVERRIDE' in run.stderr


@pytest.mark.parametrize('typ', ['hd-builder', 'hd-planner', 'pm-admission-reviewer', 'hd-investigator'])
def test_builders_planners_and_reviewers_queue_even_with_room_and_burn_ok(launch, tmp_path, typ):
    run = launch('auto', pm_live=0, typ=typ, **_burn_helper(tmp_path, 'status=ok burn=0.10 ceiling=0.59'))
    assert run.returncode == 74, run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stdout + run.stderr
    assert 'QUEUED_AWAITING_OVERRIDE' in run.stderr


def test_claude_brief_that_is_not_housekeeping_queues(launch, tmp_path):
    run = launch('auto', pm_live=0, typ='claude', brief_text='MODE: implement\nBuild the thing.\n', **_burn_helper(tmp_path, 'status=ok burn=0.10 ceiling=0.59'))
    assert run.returncode == 74, run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stdout + run.stderr


def test_cleanup_pr_runner_brief_that_deletes_files_stays_proxy_only(launch, tmp_path):
    run = launch('auto', pm_live=0, typ='cleanup-pr-runner', brief_text='MODE: cleanup\nPrune worktrees.\n', **_burn_helper(tmp_path, 'status=ok burn=0.10 ceiling=0.59'))
    assert run.returncode == 74, run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stdout + run.stderr


def test_all_full_queues_exact_launch_and_dedupes_dm(launch, tmp_path):
    for status in ('sent', 'deduped'):
        run = launch('claude-sonnet-5-5')
        assert run.returncode == 74, run.stderr
        assert f'QUEUED_AWAITING_OVERRIDE lane=proxy-fixture obligation=47123 dm={status}' in run.stderr
    rows = [json.loads(row) for row in (tmp_path / 'ledger.jsonl').read_text().splitlines()]
    queued = [row for row in rows if 'agent_launch_queued' in row]
    assert len(queued) == 2
    assert queued[0][queued[0].index('--target-id') + 1] == '15001'
    action = queued[0][queued[0].index('--action') + 1]
    assert 'echo brief.md\'' in action and '--model claude-sonnet-5-5' in action
    dm = (tmp_path / 'dm.log').read_text()
    assert dm.count('DM_MOCK') == 1
    assert 'proxy-fixture (hd-builder), ISSUE #15001' in dm
    assert 'reply rajiv-override proxy-fixture' in dm
    # A pin checks only its own pool: it never walks ultra/codex/hy4 looking for another model.
    assert 'claude=1/1' in dm and 'ultra=1/1' not in dm and 'codex=1/1' not in dm


@pytest.mark.parametrize('typ', ['hd-proof-qa', 'pm-proof-qa', 'disk-cleanup'])
def test_proxy_only_never_offered_pm_even_with_free_slots(launch, typ):
    run = launch('claude-sonnet-5-5', pm_live=0, typ=typ)
    assert run.returncode == 74, run.stderr
    assert 'IN_PROCESS_AVAILABLE' not in run.stderr
    assert 'QUEUED_AWAITING_OVERRIDE' in run.stderr


def test_strict_pin_does_not_switch_to_available_alternative(launch):
    run = launch('claude-sonnet-5-5', dry=True, ULTRA_PROXY_CAP='2', PROXY_AGENT_PIN_STRICT='1')
    assert run.returncode == 74, run.stderr
    assert 'POOL_FALLTHROUGH' not in run.stderr
    assert 'obligation=preview dm=mocked' in run.stderr


# ---- cooldown is read BEFORE any P0 preemption (CTO REVISE of 7aec4e24, C0ALZJHGE49 thread 1795922902.074579, ts 1795922982.463589) ------------------------------------

def _preempt_helper(tmp_path):
    calls = tmp_path / 'preempt-calls.log'
    helper = tmp_path / 'preempt-helper.py'
    helper.write_text('import pathlib, sys\n'
                      f'pathlib.Path({str(calls)!r}).open("a").write(" ".join(sys.argv[1:]) + "\\n")\n'
                      'sys.exit(1)\n')  # nothing preemptable: the launch queues
    return calls, dict(PROXY_AGENT_PREEMPT='1', PROXY_AGENT_PREEMPT_HELPER=str(helper), PROXY_AGENT_CAP_OVERRIDE='P0:15301')


def _cool(tmp_path, model, until):
    state = tmp_path / '.cache/proxy-agent'
    state.mkdir(parents=True, exist_ok=True)
    (state / 'quota.json').write_text(json.dumps({f'{model}_exhausted_until': until}))


def test_a_cooled_pinned_p0_with_a_full_pool_queues_without_any_preemption_call(launch, tmp_path):
    calls, env = _preempt_helper(tmp_path)
    until = int(time.time()) + 3600
    _cool(tmp_path, 'claude-sonnet-5-5', until)
    run = launch('claude-sonnet-5-5', dry=True, **env)  # the fixture's Claude pool is full (1/1)
    assert run.returncode == 74, run.stderr
    assert f'REFUSED primary claude-sonnet-5-5 (cooldown until={until})' in run.stderr and 'PIN_QUEUE' in run.stderr
    assert not calls.exists(), calls.read_text()
    # control: the same full pool WITHOUT a cooldown does reach the preemption helper (so the zero above is the ordering, not a dead hook)
    _cool(tmp_path, 'claude-sonnet-5-5', int(time.time()) - 60)
    control = launch('claude-sonnet-5-5', dry=True, **env)
    assert control.returncode == 74, control.stderr
    assert calls.read_text().count('--model claude-sonnet-5-5 --pool-full claude') == 1


def test_a_cooled_id_in_the_tier_walk_never_preempts_for_a_p0(launch, tmp_path):
    calls, env = _preempt_helper(tmp_path)
    _cool(tmp_path, 'claude-sonnet-5-5', int(time.time()) + 3600)
    launch('auto', dry=True, **env)
    assert ' --model claude-sonnet-5-5 ' not in (calls.read_text() if calls.exists() else '')


# ---- the tier walk never hands a cooled id to a nested alias (CTO REVISE of 38ddb083, ts 1795923971.585069) -------------------------------------------------------

def test_a_cooled_last_candidate_leaves_the_nested_alias_unset(launch, tmp_path):
    # Claude has room, Codex is full: the nested LOW walk is [gpt-6-luna (pool full), claude-haiku-5-5 (recorded cooldown)]. `last` used to be set before the cooldown test, so
    # the fallback re-checked the pool only and returned the cooled haiku to the alias, which has no primary guard.
    _cool(tmp_path, 'claude-haiku-5-5', int(time.time()) + 3600)
    run = launch('claude-opus-5-5', dry=True, CLAUDE_PROXY_CAP='99', CODEX_PROXY_CAP='1')
    assert 'nested haiku=<unset>' in run.stderr, run.stderr


def test_without_a_cooldown_the_same_nested_walk_picks_haiku(launch, tmp_path):
    run = launch('claude-opus-5-5', dry=True, CLAUDE_PROXY_CAP='99', CODEX_PROXY_CAP='1')
    assert 'nested haiku=claude-haiku-5-5' in run.stderr, run.stderr


def test_the_fallback_excludes_a_cooldown_recorded_during_the_walk():
    walk = SRC[SRC.index('proxy_agent_pick_tier() {'):SRC.index('# Ordinary burn gate for capped roles')]
    assert walk.index('proxy_agent_in_cooldown "$id"') < walk.index('last="$id"')  # excluded before `last` is set
    assert walk.index('proxy_agent_in_cooldown "$id"') < walk.index('proxy_agent_pool_blocked "$id" || _blk=0')  # and before the P0-armed pool check
    assert 'elif proxy_agent_in_cooldown "$last"; then _fb_why=cooldown' in walk  # a probe 429/402 records the cooldown after `last` was set


SRC = (SCRIPTS / 'proxy-agent.sh').read_text()


@pytest.mark.parametrize('typ', ['hd-builder', 'hd-proof-qa'])
@pytest.mark.parametrize('brief', ['MODE: PLAN\nM88 save/sync lease work', 'unclassified work without an issue'])
def test_hy4_builder_prover_eligibility_does_not_depend_on_lane(launch, typ, brief):
    run = launch('hy4-flash-free', dry=True, typ=typ, brief_text=brief, HY4_PROXY_CAP='9')
    assert 'REFUSED free-model guard' not in run.stderr
    assert 'lane_class=' not in run.stderr

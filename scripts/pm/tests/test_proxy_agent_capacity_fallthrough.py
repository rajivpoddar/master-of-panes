"""Launcher contract with a disposable home, loopback model probe and mock PM/Slack CLIs.

Rajiv D0AMF0XE6TS thread 1795921348.786679, ts 1795921496.807969 ("ok"): an exact explicit --model is a PIN that queues at capacity or cooldown and never
falls through to another model (trigger: pools full, so `--model gpt-6.1-terra` ran three lanes on hy4-flash-free), and save/sync lanes never take hy4 or muse.
Written for the repo; not run on the host (MoP policy).
"""
import contextlib
import http.server
import json
import os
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
    # The lane classifier asks for the work item's ready-pool lane before a builder/prover may take hy4 (unclassified lanes refuse). The fixture answers offline: lane `general`, no milestone.
    executable(bindir / 'issue-lane-general', '#!/bin/bash\nprintf "%s\\tgeneral\\t\\n" "$1"\n')

    def run(model, *, dry=False, pm_live=1, typ='hd-builder', brief_text=None, brief_name='echo brief.md', **overrides):
        (state / 'pm-subagents.json').write_text(json.dumps({'agents': [{'status': 'running'}] * pm_live}))
        brief_file = brief
        if brief_text is not None:
            brief_file = tmp_path / brief_name
            brief_file.write_text(brief_text)
        with model_probe() as base:
            env = dict(HOME=str(tmp_path), PATH=f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                       PROXY_AGENT_SANDBOX='0', PROXY_AGENT_NAME='proxy-fixture', PROXY_AGENT_STUB_POOL_LIVE='1',
                       PROXY_AGENT_OUT_DIR=str(tmp_path / 'out'), PROXY_BURN_GATE='shadow', PM_SUBAGENT_CAP='1',
                       CLAUDE_PROXY_CAP='1', ULTRA_PROXY_CAP='1', HY4_PROXY_CAP='1', CODEX_PROXY_CAP='1',
                       CLIPROXY_API_KEY='fixture-only', PROXY_AGENT_GROK_BASE=base,
                       PROXY_AGENT_ISSUE_LANE_CMD=str(bindir / 'issue-lane-general'),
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
    assert 'claude=1/9 cooldown=claude-sonnet-5-5' in run.stderr
    assert 'ultra/claude-sonnet-5-5' not in run.stderr


def test_pin_with_room_and_no_cooldown_is_not_queued(launch, tmp_path):
    state = tmp_path / '.cache/proxy-agent'
    state.mkdir(parents=True)
    (state / 'quota.json').write_text(json.dumps({'claude-sonnet-5-5_exhausted_until': int(time.time()) - 60}))  # expired window
    run = launch('claude-sonnet-5-5', dry=True, CLAUDE_PROXY_CAP='9')
    assert 'PIN_QUEUE' not in run.stderr and 'cooldown until' not in run.stderr and 'POOL_FALLTHROUGH' not in run.stderr


def test_all_full_offers_pm_without_queuing(launch, tmp_path):
    # `auto` (the tier walk) still offers an in-process slot; an exact pin never does (it would run a different model).
    run = launch('auto', pm_live=0)
    assert run.returncode == 75, run.stderr
    assert 'IN_PROCESS_AVAILABLE live=0 cap=1' in run.stderr
    assert 'agent_launch_queued' not in (tmp_path / 'ledger.jsonl').read_text()
    assert 'proxy_relaunch' not in (tmp_path / 'ledger.jsonl').read_text()
    assert not (tmp_path / 'dm.log').exists()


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


# ---- lane classification: save/sync, other, unclassified (Rajiv D0AMF0XE6TS thread 1795921348.786679, ts 1795921496.807969 "ok"; CTO REVISE ts 1795922982.463589) --------

SRC = (SCRIPTS / 'proxy-agent.sh').read_text()
FAMILY = 'hy4*|*/hy4*|muse*|*/muse*|opencode-go-hy4*|opencode-go-muse*)'
FILLER = 'filler line\n' * 120  # the old classifier read only the first 60 lines


def lane_stub(path, table, failing=()):
    """Executable answering `number<TAB>lane<TAB>milestone` rows like the GitHub lookup: table = {number: (lane, milestone)}."""
    cases = ''.join(f'{n}) printf "{n}\\t{lane}\\t{milestone}\\n";; ' for n, (lane, milestone) in table.items())
    fails = ''.join(f'{n}) exit 1;; ' for n in failing)
    executable(path, f'#!/bin/bash\ncase "$1" in {cases}{fails}*) ;; esac\n')
    return str(path)


SAVE_SYNC_BRIEFS = (
    ('header.md', 'ISSUE: #15302\nM88 lane (do not preempt). Freeze: no new save flag or reason code.\n'),
    ('brief-m88-planner.md', 'ISSUE: #15302\nplain brief\n'),
    ('plain.md', 'ISSUE: #15302\nMilestone 88 (Save/sync simplification) Phase 1.\n'),
    ('deep-storage.md', 'ISSUE: #15302\n' + FILLER + 'Touches lib/storage/sync-state-store.ts.\n'),
    ('deep-lease.md', 'ISSUE: #15302\n' + FILLER + 'The writer lease is released on tab close.\n'),
    ('deep-forgiving.md', 'ISSUE: #15302\n' + FILLER + 'Part of the Forgiving editor recovery work.\n'),
)


@pytest.mark.parametrize('brief_name,brief_text', SAVE_SYNC_BRIEFS)
def test_every_save_sync_signal_in_the_whole_brief_refuses_a_pinned_hy4(launch, brief_name, brief_text):
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text=brief_text, brief_name=brief_name)  # the fixture lane stub answers `general`
    assert run.returncode == 75, run.stderr
    assert 'REFUSED free-model guard primary hy4-flash-free' in run.stderr and 'lane_class=save_sync' in run.stderr


@pytest.mark.parametrize('brief_name,brief_text', SAVE_SYNC_BRIEFS)
def test_save_sync_lanes_never_take_muse_and_the_tier_walk_skips_hy4(launch, brief_name, brief_text):
    run = launch('muse-spark-1.3-contributor', dry=True, brief_text=brief_text, brief_name=brief_name)
    assert run.returncode == 75, run.stderr
    assert 'REFUSED free-model guard primary muse-spark-1.3-contributor' in run.stderr
    walk = launch('auto', dry=True, HY4_PROXY_CAP='3', brief_text=brief_text, brief_name=brief_name)
    assert 'REFUSED free-model guard model=hy4-flash-free type=hd-builder lane_class=save_sync' in walk.stderr
    assert 'model=hy4-flash-free reason' not in walk.stderr


def test_the_ready_pool_lane_of_the_issue_decides(launch, tmp_path):
    # #15301 in production: header `lane: sync`, no milestone. It must refuse.
    sync = lane_stub(tmp_path / 'lane-sync', {'15301': ('sync', '')})
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15301\nplain brief\n', brief_name='plain.md', PROXY_AGENT_ISSUE_LANE_CMD=sync)
    assert run.returncode == 75, run.stderr
    assert 'lane_class=save_sync why=lane="sync" issue=15301' in run.stderr
    for lane in ('editor-session', 'sync-manager', 'lease', 'editor-recovery', 'editor-open'):
        stub = lane_stub(tmp_path / f'lane-{lane}', {'15301': (lane, '')})
        run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15301\nplain brief\n', brief_name='plain.md', PROXY_AGENT_ISSUE_LANE_CMD=stub)
        assert run.returncode == 75 and 'lane_class=save_sync' in run.stderr, lane


@pytest.mark.parametrize('milestone', ('Save/sync simplification', 'Forgiving editor recovery', 'Single-writer sync manager', 'Lock auto-release activation'))
def test_both_named_milestone_titles_refuse_even_with_a_neutral_lane(launch, tmp_path, milestone):
    stub = lane_stub(tmp_path / 'lane-ms', {'15302': ('general', milestone)})
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15302\nplain brief\n', brief_name='plain.md', PROXY_AGENT_ISSUE_LANE_CMD=stub)
    assert run.returncode == 75, run.stderr
    assert f'why=milestone="{milestone}" issue=15302' in run.stderr


def test_issue_references_beyond_the_first_three_are_all_checked(launch, tmp_path):
    table = {str(n): ('general', '') for n in range(15101, 15105)}
    table['15105'] = ('sync', '')
    stub = lane_stub(tmp_path / 'lane-many', table)
    brief = 'ISSUE: #15101\nPR: #15102\nPart of #15103\nCloses #15104\n' + FILLER + 'Closes #15105\n'
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text=brief, brief_name='plain.md', PROXY_AGENT_ISSUE_LANE_CMD=stub)
    assert run.returncode == 75, run.stderr
    assert 'lane_class=save_sync why=lane="sync" issue=15105' in run.stderr


@pytest.mark.parametrize('brief_text,why,stub_rows,failing', (
    ('Fix the sidebar spacing.\n', 'no_issue_reference', {}, ()),                       # nothing names a work item
    ('ISSUE: #15302\nplain brief\n', 'no_lane_header', {'15302': ('', 'CI cost cut')}, ()),   # the issue has no ready-pool lane (a milestone alone does not classify)
    ('ISSUE: #15302\nplain brief\n', 'lookup_failed issue=15302', {}, ('15302',)),      # the lookup cannot be answered
))
def test_an_unclassified_launch_gets_no_hy4_or_muse_exception(launch, tmp_path, brief_text, why, stub_rows, failing):
    stub = lane_stub(tmp_path / 'lane-x', stub_rows, failing)
    for model in ('hy4-flash-free', 'muse-spark-1.3-contributor'):
        run = launch(model, dry=True, HY4_PROXY_CAP='3', brief_text=brief_text, brief_name='plain.md', PROXY_AGENT_ISSUE_LANE_CMD=stub)
        assert run.returncode == 75, run.stderr
        assert f'REFUSED free-model guard primary {model}' in run.stderr
    pin = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text=brief_text, brief_name='plain.md', PROXY_AGENT_ISSUE_LANE_CMD=stub)
    assert f'lane_class=unclassified why={why}' in pin.stderr


def test_a_classified_non_save_sync_builder_keeps_the_hy4_exception(launch, tmp_path):
    stub = lane_stub(tmp_path / 'lane-ci', {'15302': ('ci', 'CI cost cut')})
    kwargs = dict(dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15302\nFix the sidebar spacing.\n', brief_name='plain.md', PROXY_AGENT_ISSUE_LANE_CMD=stub)
    pin = launch('hy4-flash-free', **kwargs)
    assert 'REFUSED free-model guard' not in pin.stderr
    walk = launch('auto', **kwargs)
    assert 'REFUSED free-model guard' not in walk.stderr and 'tier=MID model=hy4-flash-free' in walk.stderr


def test_a_box_lease_mention_is_not_the_writer_lease(launch, tmp_path):
    stub = lane_stub(tmp_path / 'lane-ci', {'15302': ('ci', '')})
    pin = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15302\nRun on the remote box lease; release it after.\n', brief_name='plain.md',
                 PROXY_AGENT_ISSUE_LANE_CMD=stub)
    assert 'REFUSED free-model guard' not in pin.stderr


@pytest.mark.parametrize('prior,brief_text', (
    ('save_sync', 'ISSUE: #15302\nFix the sidebar spacing.\n'),        # the first launch was save/sync; a re-read that says `general` never relaxes it
    ('unclassified', 'ISSUE: #15302\nFix the sidebar spacing.\n'),
    ('other', 'Fix the sidebar spacing.\n'),                           # a stored `other` never grants by itself: the original brief is re-read and is unclassified
))
def test_the_stored_class_is_carried_into_resume(launch, prior, brief_text):
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text=brief_text, brief_name='plain.md', PROXY_LANE_CLASS_PRIOR=prior)
    assert run.returncode == 75, run.stderr
    assert 'REFUSED free-model guard primary hy4-flash-free' in run.stderr
    if prior != 'other':
        assert f'lane_class={prior} why=carried_from_launch' in run.stderr


# ---- the classifier itself (function-level; real gh path through a fake `gh`) ---------------------------------------------------------------------------------------

def _fn(name):
    lines = SRC.split('\n')
    start = next(i for i, line in enumerate(lines) if line.startswith(name + '() {'))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == '}')
    return '\n'.join(lines[start:end + 1])


def _classify(tmp_path, agent_type='hd-builder', brief_name='brief.md', brief_text='plain\n', fixtures=None, prior='', mode='class'):
    """Run the real proxy_agent_lane_class (or proxy_agent_lane_record) against a fake `gh` serving `fixtures` = {number: issue dict | 'FAIL'}."""
    bindir = tmp_path / 'fakebin'
    bindir.mkdir(exist_ok=True)
    data = tmp_path / 'gh-data'
    data.mkdir(exist_ok=True)
    for number, issue in (fixtures or {}).items():
        (data / f'{number}.json').write_text('FAIL' if issue == 'FAIL' else json.dumps(issue))
    executable(bindir / 'gh', '#!/bin/bash\nn="${2##*/}"\nf="$GH_DATA/$n.json"\n'
               '[[ -f "$f" ]] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }\n'
               '[[ "$(cat "$f")" == FAIL ]] && { echo "gh: HTTP 500" >&2; exit 1; }\ncat "$f"\n')
    brief = tmp_path / brief_name
    brief.write_text(brief_text)
    call = 'proxy_agent_lane_class; echo "$PA_LANE_CLASS|$PA_LANE_WHY"' if mode == 'class' else 'proxy_agent_lane_record'
    script = '\n'.join([_fn('proxy_agent_lane_class'), _fn('proxy_agent_lane_record'), _fn('proxy_agent_lane_classify'),
                        f'TYPE={agent_type}; ROLE_BRIEF="{brief}"; PROMPT_FILE="{brief}"; PROXY_LANE_CLASS_PRIOR="{prior}"', call])
    done = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=60,
                          env={'PATH': f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}", 'HOME': str(tmp_path), 'GH_DATA': str(data)})
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _issue(lane=None, milestone=None, labels=(), body_tail=''):
    header = f'<!-- ready-pool:\npriority: P0\nlane: {lane}\nwork_type: app-code\n-->\n' if lane is not None else ''
    return {'body': header + body_tail, 'milestone': {'title': milestone} if milestone else None, 'labels': [{'name': name} for name in labels]}


def test_the_real_lookup_reads_the_ready_pool_lane_and_the_milestone(tmp_path):
    assert _classify(tmp_path, brief_text='ISSUE: #15301\n', fixtures={'15301': _issue('sync')}) == 'save_sync|lane="sync" issue=15301'
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue('general', 'Forgiving editor recovery')}) == \
        'save_sync|milestone="Forgiving editor recovery" issue=15302'
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue('ci', 'CI cost cut')}) == 'other|lane_classified'


def test_a_lane_label_is_the_fallback_when_the_header_has_no_lane(tmp_path):
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue(None, labels=('lane:sync-manager',))}) == 'save_sync|lane="sync-manager" issue=15302'
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue(None, labels=('lane:billing',))}) == 'other|lane_classified'


def test_a_pr_brief_resolves_its_closing_issue(tmp_path):
    fixtures = {'15305': _issue(None, body_tail='Closes #15301\n'), '15301': _issue('sync')}
    assert _classify(tmp_path, brief_text='PR: #15305\n', fixtures=fixtures) == 'save_sync|lane="sync" issue=15301'
    fixtures['15301'] = _issue('ci')
    assert _classify(tmp_path, brief_text='PR: #15305\n', fixtures=fixtures) == 'other|lane_classified'


def test_not_found_is_unclassified_and_an_api_error_is_a_failed_lookup(tmp_path):
    assert _classify(tmp_path, brief_text='ISSUE: #15999\n') == 'unclassified|no_lane_header'
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': 'FAIL'}) == 'unclassified|lookup_failed issue=15302'


def test_at_most_twelve_references_are_looked_up_and_duplicates_once(tmp_path):
    fixtures = {str(n): _issue('ci') for n in range(15200, 15220)}
    fixtures['15219'] = _issue('sync')  # the 20th reference is beyond the cap of 12
    brief = ''.join(f'Part of #{n}\n' for n in range(15200, 15220)) + 'Part of #15200\n'
    assert _classify(tmp_path, brief_text=brief, fixtures=fixtures) == 'other|lane_classified'


def test_offline_signals_decide_without_any_lookup(tmp_path):
    assert _classify(tmp_path, agent_type='sync-manager-specialist') == 'save_sync|type=sync-manager-specialist'
    for name in ('brief-m88-x.md', 'save-sync-brief.md', 'sync_manager.md', 'save-path-audit.md', 'single-writer.md'):
        assert _classify(tmp_path, brief_name=name) == f'save_sync|brief_name={name}'
    assert _classify(tmp_path, brief_text=FILLER + 'See lib/storage/sync-manager.ts\n') == 'save_sync|brief_content=lib/storage'
    assert _classify(tmp_path, brief_text=FILLER + 'the writer lease\n') == 'save_sync|brief_content=lease'
    for name in ('brief-bld-15050.md', 'async-uploads.md', 'm880-x.md', 'savepoint.md', 'release-notes.md'):
        assert _classify(tmp_path, brief_name=name).startswith('unclassified|'), name


def test_the_stored_class_is_sticky_and_recorded_from_offline_signals(tmp_path):
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue('ci')}, prior='save_sync') == 'save_sync|carried_from_launch'
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue('ci')}, prior='unclassified') == 'unclassified|carried_from_launch'
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue('ci')}, prior='other') == 'other|lane_classified'
    # recorded at start without any network: save_sync from an offline signal, else empty
    assert _classify(tmp_path, brief_name='brief-m88-x.md', mode='record') == 'save_sync'
    assert _classify(tmp_path, brief_text='ISSUE: #15302\n', fixtures={'15302': _issue('sync')}, mode='record') == ''


def test_the_run_state_stores_the_class_and_the_runner_carries_it():
    state = (SCRIPTS / 'proxy-run-state.py').read_text()
    assert "p.add_argument('--lane-class', default='')" in state
    assert "next((c for c in ('save_sync', 'unclassified', 'other') if c in (a.lane_class, previous.get('lane_class'))), '')" in state
    assert "('PROXY_LANE_CLASS_PRIOR', str(data.get('lane_class') or ''))" in state
    assert '--lane-class "$(proxy_agent_lane_record)"' in SRC
    assert SRC.count(FAMILY) == 2  # proxy_agent_free_guard_refuses + the generated run.sh
    assert "printf 'PA_LANE_CLASS=%q\\n' \"${PA_LANE_CLASS:-unclassified}\"" in SRC
    assert "printf '[[ \"$PA_LANE_CLASS\" == other ]] || PROXY_AGENT_NO_CONTINUE=1\\n'" in SRC
    assert 'PROXY_AGENT_FREE_TRIAL_IDS="hy4-flash-free hy4-flash muse-spark-1.3-contributor opencode-go-muse-spark-1.3-contributor"' in SRC

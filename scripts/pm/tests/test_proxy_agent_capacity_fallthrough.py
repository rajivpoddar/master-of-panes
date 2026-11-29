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
    # The save/sync lane check asks GitHub for an `ISSUE: #N` milestone before a builder/prover may take hy4; the fixture answers "no milestone" offline.
    executable(bindir / 'issue-milestone-none', '#!/bin/bash\nexit 0\n')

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
                       PROXY_AGENT_ISSUE_MILESTONE_CMD=str(bindir / 'issue-milestone-none'),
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


def test_alias_stays_a_tier_lever_and_auto_keeps_the_tier_walk(launch):
    # `sonnet` is the MID level, not an exact id: the walk may still land on the next eligible MID model.
    run = launch('sonnet', dry=True, ULTRA_PROXY_CAP='2')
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


# ---- save/sync lanes never take hy4 or muse (Rajiv D0AMF0XE6TS thread 1795921348.786679, ts 1795921496.807969 "ok") ----------------------------------------

SRC = (SCRIPTS / 'proxy-agent.sh').read_text()
FAMILY = 'hy4*|*/hy4*|muse*|*/muse*|opencode-go-hy4*|opencode-go-muse*)'
SAVE_SYNC_BRIEFS = (
    ('header-marker.md', 'ISSUE: #15301\nM88 lane (do not preempt). Freeze: no new save flag or reason code.\n'),
    ('brief-m88-planner.md', 'ISSUE: #15301\nplain brief\n'),
    ('plain.md', 'ISSUE: #15301\nMilestone 88 (Save/sync simplification) Phase 1.\n'),
)


@pytest.mark.parametrize('brief_name,brief_text', SAVE_SYNC_BRIEFS)
def test_save_sync_lane_never_takes_a_pinned_hy4(launch, brief_name, brief_text):
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text=brief_text, brief_name=brief_name)
    assert run.returncode == 75, run.stderr
    assert 'REFUSED free-model guard primary hy4-flash-free' in run.stderr and 'save_sync=' in run.stderr


@pytest.mark.parametrize('brief_name,brief_text', SAVE_SYNC_BRIEFS)
def test_save_sync_lane_never_takes_muse_and_the_tier_walk_skips_hy4(launch, brief_name, brief_text):
    run = launch('muse-spark-1.3-contributor', dry=True, brief_text=brief_text, brief_name=brief_name)
    assert run.returncode == 75, run.stderr
    assert 'REFUSED free-model guard primary muse-spark-1.3-contributor' in run.stderr
    walk = launch('auto', dry=True, HY4_PROXY_CAP='3', brief_text=brief_text, brief_name=brief_name)
    assert 'REFUSED free-model guard model=hy4-flash-free type=hd-builder save_sync=' in walk.stderr
    assert 'model=hy4-flash-free reason' not in walk.stderr


def test_a_non_save_sync_builder_keeps_the_hy4_exception(launch):
    pin = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15302\nFix the sidebar spacing.\n', brief_name='plain.md')
    assert 'REFUSED free-model guard' not in pin.stderr
    walk = launch('auto', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15302\nFix the sidebar spacing.\n', brief_name='plain.md')
    assert 'REFUSED free-model guard' not in walk.stderr
    assert 'tier=MID model=hy4-flash-free' in walk.stderr


def test_the_github_milestone_of_the_brief_issue_decides(launch, tmp_path):
    save_sync = tmp_path / 'milestone-save-sync'
    executable(save_sync, '#!/bin/bash\n[[ "$1" == 15301 ]] && echo "Save/sync simplification"\n')
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15301\nplain brief\n', brief_name='plain.md',
                 PROXY_AGENT_ISSUE_MILESTONE_CMD=str(save_sync))
    assert run.returncode == 75, run.stderr
    assert 'save_sync=milestone="Save/sync simplification" issue=15301' in run.stderr
    other = tmp_path / 'milestone-other'
    executable(other, '#!/bin/bash\necho "Async uploads"\n')
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15302\nplain brief\n', brief_name='plain.md',
                 PROXY_AGENT_ISSUE_MILESTONE_CMD=str(other))
    assert 'REFUSED free-model guard' not in run.stderr


def test_an_unanswerable_milestone_lookup_counts_as_save_sync(launch, tmp_path):
    down = tmp_path / 'milestone-down'
    executable(down, '#!/bin/bash\nexit 1\n')
    run = launch('hy4-flash-free', dry=True, HY4_PROXY_CAP='3', brief_text='ISSUE: #15302\nplain brief\n', brief_name='plain.md',
                 PROXY_AGENT_ISSUE_MILESTONE_CMD=str(down))
    assert run.returncode == 75, run.stderr
    assert 'save_sync=milestone_lookup_failed issue=15302' in run.stderr


def _fn(name):
    lines = SRC.split('\n')
    start = next(i for i, line in enumerate(lines) if line.startswith(name + '() {'))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == '}')
    return '\n'.join(lines[start:end + 1])


def _lane(tmp_path, agent_type, brief_name='brief.md', brief_text='plain\n'):
    brief = tmp_path / brief_name
    brief.write_text(brief_text)
    none = tmp_path / 'milestone-none'
    executable(none, '#!/bin/bash\nexit 0\n')
    script = '\n'.join([_fn('proxy_agent_is_save_sync_lane'), _fn('proxy_agent_issue_milestone'),
                        f'TYPE={agent_type}; ROLE_BRIEF="{brief}"; PROMPT_FILE="{brief}"; PROXY_AGENT_ISSUE_MILESTONE_CMD="{none}"',
                        'if proxy_agent_is_save_sync_lane; then echo "yes ${PA_SAVE_SYNC_WHY}"; else echo no; fi'])
    done = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env={'PATH': os.environ.get('PATH', '/usr/bin:/bin')}, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_the_sync_manager_specialist_type_is_a_save_sync_lane(tmp_path):
    assert _lane(tmp_path, 'sync-manager-specialist') == 'yes type=sync-manager-specialist'
    assert _lane(tmp_path, 'hd-builder') == 'no'


@pytest.mark.parametrize('name', ('brief-m88-x.md', 'save-sync-brief.md', 'sync_manager.md', 'save-path-audit.md'))
def test_brief_file_names_naming_save_sync_are_save_sync_lanes(tmp_path, name):
    assert _lane(tmp_path, 'hd-builder', brief_name=name) == f'yes brief_name={name}'


@pytest.mark.parametrize('name', ('brief-bld-15050.md', 'async-uploads.md', 'm880-x.md', 'savepoint.md'))
def test_other_brief_file_names_are_not(tmp_path, name):
    assert _lane(tmp_path, 'hd-builder', brief_name=name) == 'no'


def test_brief_header_markers_are_read_from_the_first_60_lines_only(tmp_path):
    assert _lane(tmp_path, 'hd-builder', brief_text='MODE: IMPLEMENT\nM88 lane.\n') == 'yes brief_header'
    assert _lane(tmp_path, 'hd-builder', brief_text='MODE: IMPLEMENT\n' + 'filler\n' * 70 + 'M88 lane.\n') == 'no'


def test_the_continuation_denial_uses_the_same_family_pattern_as_the_guard():
    assert SRC.count(FAMILY) == 2  # proxy_agent_free_guard_refuses + the generated run.sh
    assert "if proxy_agent_is_save_sync_lane; then printf 'PROXY_AGENT_NO_CONTINUE=1\\n'; fi" in SRC
    # the original two-id denial for every lane is untouched
    assert 'PROXY_AGENT_FREE_TRIAL_IDS="hy4-flash-free hy4-flash muse-spark-1.3-contributor opencode-go-muse-spark-1.3-contributor"' in SRC

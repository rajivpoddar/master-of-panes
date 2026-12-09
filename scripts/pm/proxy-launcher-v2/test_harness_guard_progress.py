"""hd-builder zero-edit guard: box runs and pushes are progress, read-only Bash is a read, steer at 12 and 18, block at 25.

Rajiv C0ALZJHGE49 ts 1796398693.674389 (PM amendment). Three proof/CI-triage lanes (13361d, 15785f, 15787d) were killed
zero-edit while they ran remote boxes and read logs.

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_harness_guard_progress.py -q
"""
import json
import subprocess
import threading

import pytest

import harness_guard as hg
import proxy_settings
import proxy_worker


def call(turn, tool, command=None, result='ok', is_error=False):
    tid = f't{turn}'
    block = {'type': 'tool_use', 'id': tid, 'name': tool, 'input': {}}
    if command is not None:
        block['input']['command'] = command
    return [
        {'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [{'type': 'thinking'}]}},
        {'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [block]}},
        {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': tid, 'content': result,
                                                 'is_error': is_error}]}},
    ]


def reads(start, stop, tool='Read', command=None):
    events = []
    for n in range(start, stop):
        events += call(n, tool, command)
    return events


def builder(**kw):
    kw.setdefault('model', 'inkling-2-mini')
    return hg.make_guard('proxy-build-1', 'hd-builder', {}, started=0, **kw)


def feed(guard, events):
    for event in events:
        guard.feed(event, 0)
    return guard


BOX_RUNS = (
    '~/.claude/scripts/remote-box-run.sh --owner x -- npm test',
    '/Users/rajiv/.claude/scripts/remote-browser-box.sh spec --slot 5 --head abc',
    'cd /tmp/wt && bash scripts/ci/remote-box-run.sh -- npm test',
    '~/.claude/scripts/remote-test-box.sh run BOX --mop -- npm run test:all',
    '~/.claude/scripts/remote-test-box.sh redgreen BOX --base abc',
    'RTB_NODE_MAJOR=22 "$RTB" run BOX --mop -- env MOP_NODE=x npm run test:all',
    '$RTB redgreen BOX --base abc',
)
NOT_BOX_RUNS = (
    'cat ~/.claude/scripts/remote-box-run.sh',
    'grep -n remote-test-box.sh run notes.md',
    '~/.claude/scripts/remote-test-box.sh up --owner x',
    '~/.claude/scripts/remote-test-box.sh down BOX',
    '~/.claude/scripts/remote-test-box.sh list',
    'echo remote-browser-box.sh',
    'git status',
)


@pytest.mark.parametrize('command', BOX_RUNS)
def test_box_run_commands_are_progress_and_stop_the_zero_edit_kill(command):
    assert hg.box_run(command)
    guard = builder(model='')  # unknown model: the 25-turn cap
    feed(guard, call(1, 'Bash', command, result='started') + reads(2, 40))
    assert guard.edited and guard.reason == ''


@pytest.mark.parametrize('command', NOT_BOX_RUNS)
def test_reading_or_managing_a_box_is_not_a_box_run(command):
    assert not hg.box_run(command)
    guard = feed(builder(model=''), call(1, 'Bash', command) + reads(2, 40))
    assert not guard.edited and guard.reason == 'zero-edit'


def test_a_box_run_that_exited_nonzero_still_counts_but_a_refused_call_does_not():
    failing = feed(builder(), call(1, 'Bash', BOX_RUNS[3], result='Exit code 1\nFAIL test/a.test.ts', is_error=True))
    assert failing.edited  # a triage lane runs boxes to find failures
    refused = feed(builder(), call(1, 'Bash', BOX_RUNS[3], result='PreToolUse:Bash hook blocking error: refused', is_error=True))
    assert not refused.edited
    errored = feed(builder(), call(1, 'Bash', BOX_RUNS[3], result='Error: tool failed', is_error=True))
    assert not errored.edited


def test_git_push_is_progress_on_success_only():
    assert hg.git_push('git push origin HEAD:main') and hg.git_push('cd /tmp/wt && git -C /tmp/wt push -u origin x')
    assert not hg.git_push('git push --dry-run origin x') and not hg.git_push('git push -n')
    assert not hg.git_push('echo git push') and not hg.git_push('git status')
    ok = feed(builder(), call(1, 'Bash', 'git push origin HEAD'))
    assert ok.edited
    failed = feed(builder(), call(1, 'Bash', 'git push origin HEAD', result='error: failed to push some refs', is_error=True))
    assert not failed.edited
    dry = feed(builder(), call(1, 'Bash', 'git push --dry-run origin HEAD'))
    assert not dry.edited


@pytest.mark.parametrize('command', (
    'sed -n 1,40p a.py', 'grep -rn foo src | head -20', 'cat a b', 'rg -n x', 'head -5 f', 'tail -n 20 f', 'ls -la',
    'git log --oneline -5', 'git -C /tmp/wt show HEAD~1', 'git diff origin/main', 'cd /tmp/wt && grep -n x f 2>&1',
    'grep -n x f 2>/dev/null', 'grep -E "a|b" f', 'wc -l f', 'find . -name "*.py"', 'FOO=1 cat f', '/usr/bin/grep x f',
    'cd /tmp/wt; ls; git status', 'git --no-pager log -3 && echo done',
))
def test_read_only_bash(command):
    assert hg.read_only_command(command), command


@pytest.mark.parametrize('command', (
    'sed -i s/a/b/ f', 'sed -i.bak s/a/b/ f', "sed -Ei 's/a/b/' f", 'cat > f', 'cat f > g', 'echo x >> f',
    'grep x f | tee out', 'python3 patch.py', 'git commit -m x', 'git push', 'git checkout x', 'git stash',
    'find . -delete', 'find . -name x -exec rm {} \\;', 'ls $(pwd)', 'ls `pwd`', 'cat <<EOF', 'cat f &', 'rm f',
    'grep x f\nrm f', 'git log --output=out', 'cd /tmp && python3 x.py', 'cat f | sh', '', None, 'cat "unterminated',
    '~/.claude/scripts/remote-box-run.sh -- npm test',
))
def test_commands_that_can_write_or_run_are_not_read_only(command):
    assert not hg.read_only_command(command), command


def test_read_tools_and_names():
    assert all(hg.read_only_tool(n, {}) for n in ('Read', 'Grep', 'Glob', 'read', 'grep'))
    assert hg.read_only_tool('Bash', {'command': 'rg x'}) and not hg.read_only_tool('Bash', {'command': 'python3 a.py'})
    assert not any(hg.read_only_tool(n, {'command': 'ls'}) for n in ('Edit', 'Write', 'Task', '', None))
    assert not hg.read_only_tool('Bash', None)


def test_turn_12_steer_counts_grep_glob_and_read_only_bash_as_reads():
    seen = []
    guard = builder(nudge_fn=seen.append)
    events = []
    plan = (('Read', None), ('Grep', None), ('Glob', None), ('Bash', 'sed -n 1,5p f'), ('Bash', 'git log -3'),
            ('Bash', 'python3 x.py'), ('Edit-not-yet', None), ('Bash', 'rg -n x | head'), ('Read', None), ('Bash', 'ls'),
            ('Bash', 'npm run build'), ('Bash', 'cat a'))
    for n, (tool, command) in enumerate(plan, start=1):
        events += call(n, tool, command)
    feed(guard, events)
    assert seen == [9] and guard.reads == 9  # 12 turns; python3, the unknown tool and npm run build are not reads


def test_hd_builder_steers_at_12_and_18_and_blocks_at_25_then_lifts_on_progress():
    nudges, warns, blocks = [], [], []
    guard = builder(nudge_fn=nudges.append, warn_fn=warns.append, block_fn=blocks.append)
    feed(guard, reads(1, 12))
    assert nudges == [] and warns == [] and blocks == []
    feed(guard, reads(12, 13))
    assert nudges == [12]
    feed(guard, reads(13, 18))
    assert warns == []
    feed(guard, reads(18, 19))
    assert len(warns) == 1 and 'no Edit/Write or box run' in warns[0] and 'RESULT: BLOCKED' in warns[0]
    feed(guard, reads(19, 25))
    assert blocks == [] and not guard.blocked
    feed(guard, reads(25, 26))
    assert blocks == [True] and guard.blocked
    feed(guard, reads(26, 40))
    assert blocks == [True] and nudges == [12] and len(warns) == 1 and guard.reason == ''
    feed(guard, call(40, 'Edit'))
    assert blocks == [True, False] and not guard.blocked and guard.edited


@pytest.mark.parametrize('progress', (
    call(3, 'Edit'), call(3, 'Write'), call(3, 'Bash', BOX_RUNS[0]), call(3, 'Bash', 'git push origin HEAD')))
def test_early_progress_means_no_second_steer_and_no_block(progress):
    nudges, warns, blocks = [], [], []
    guard = builder(nudge_fn=nudges.append, warn_fn=warns.append, block_fn=blocks.append)
    feed(guard, reads(1, 3) + progress + reads(4, 45))
    assert nudges == [] and warns == [] and blocks == [] and guard.reason == ''


def test_only_hd_builder_lanes_get_the_second_steer_and_the_block():
    nudges, warns, blocks = [], [], []
    other = hg.make_guard('proxy-rw-1', 'claude', {}, started=0, model='inkling-2-mini', nudge_fn=nudges.append,
                          warn_fn=warns.append, block_fn=blocks.append)
    feed(other, reads(1, 30))
    assert nudges == [12] and warns == [] and blocks == []  # the turn-12 steer is unchanged for builder scope
    watched = hg.make_guard('proxy-plan-1', 'hd-planner', {}, started=0, model='inkling-2-mini', nudge_fn=nudges.append,
                            warn_fn=warns.append, block_fn=blocks.append)
    feed(watched, reads(1, 30))
    assert warns == [] and blocks == [] and watched.zero_turns == 0


def test_a_hosted_model_has_no_stream_steer_but_still_gets_the_block():
    warns, blocks = [], []
    guard = builder(model='claude-sonnet-5-5', warn_fn=warns.append, block_fn=blocks.append)
    feed(guard, reads(1, 30))
    assert guard.nudge is None and warns == [] and blocks == [True]


def test_a_marker_that_cannot_be_written_never_stops_the_lane():
    def broken(on):
        raise OSError('read-only filesystem')
    guard = builder(block_fn=broken)
    feed(guard, reads(1, 30))
    assert guard.blocked and guard.reason == ''  # the 60-turn zero-edit stop is still the only kill


def test_the_zero_edit_stop_is_unchanged_at_the_model_default():
    guard = feed(builder(), reads(1, 61))
    assert guard.reason == 'zero-edit' and guard.closed == 60


def test_lane_marker_follows_the_guard(tmp_path):
    lane = proxy_worker.Lane.__new__(proxy_worker.Lane)
    lane.job = {'dir': str(tmp_path)}
    lane.input_lock = threading.Lock()
    lane.set_read_block(False)  # nothing to remove is fine
    marker = hg.block_marker(tmp_path)
    guard = builder(block_fn=lane.set_read_block)
    feed(guard, reads(1, 25))
    assert not marker.exists()
    feed(guard, reads(25, 27))
    assert marker.read_text() == hg.BLOCK_MESSAGE + '\n'
    feed(guard, call(27, 'Bash', BOX_RUNS[3], result='Exit code 2\nFAIL', is_error=True))
    assert not marker.exists()


def _run_hook(command, payload, raw=None):
    text = raw if raw is not None else json.dumps(payload)
    return subprocess.run(command, shell=True, input=text, capture_output=True, text=True, timeout=20)


def test_the_lane_hook_denies_read_only_tools_only_while_the_marker_exists(tmp_path):
    hooks = proxy_settings.read_block_hooks({'dir': str(tmp_path)})
    assert [h['matcher'] for h in hooks] == ['Read', 'Grep', 'Glob', 'Bash']
    command = hooks[0]['hooks'][0]['command']
    assert all(h['hooks'][0]['command'] == command for h in hooks) and 'read_block_hook.py' in command
    reading = {'tool_name': 'Read', 'tool_input': {'file_path': '/tmp/a'}}
    assert _run_hook(command, reading).returncode == 0  # no marker, no python start, no block
    hg.block_marker(tmp_path).write_text('x\n')
    for tool in ('Read', 'Grep', 'Glob'):
        done = _run_hook(command, {'tool_name': tool, 'tool_input': {}})
        assert done.returncode == 2 and 'make your first Edit/Write or exit RESULT: BLOCKED' in done.stderr, tool
    done = _run_hook(command, {'tool_name': 'Bash', 'tool_input': {'command': 'grep -n x f | head'}})
    assert done.returncode == 2 and 'RESULT: BLOCKED' in done.stderr
    for allowed in ({'tool_name': 'Edit', 'tool_input': {'file_path': '/tmp/a'}},
                    {'tool_name': 'Write', 'tool_input': {'file_path': '/tmp/a'}},
                    {'tool_name': 'Bash', 'tool_input': {'command': "python3 - <<'PY'\nprint(1)\nPY"}},
                    {'tool_name': 'Bash', 'tool_input': {'command': 'sed -i s/a/b/ f'}},
                    {'tool_name': 'Bash', 'tool_input': {'command': 'git push origin HEAD'}},
                    {'tool_name': 'Bash', 'tool_input': {'command': BOX_RUNS[0]}}):
        assert _run_hook(command, allowed).returncode == 0, allowed
    assert _run_hook(command, None, raw='not json').returncode == 0  # a hook error allows the call
    hg.block_marker(tmp_path).unlink()
    assert _run_hook(command, reading).returncode == 0


@pytest.mark.parametrize('lane_type, expected', (('hd-builder', True), ('hd-planner', False), ('hd-proof-qa', False),
                                                  ('codex-code-reviewer', False)))
def test_settings_install_the_read_block_hook_for_hd_builder_only(tmp_path, monkeypatch, lane_type, expected):
    monkeypatch.setattr(proxy_settings, 'shared_hooks', lambda: [])
    job = {'dir': str(tmp_path), 'model': 'claude-sonnet-5-5', 'name': 'proxy-build-1', 'type': lane_type, 'pm_role': False,
           'agent_doc': str(tmp_path / 'agent.md'), 'original_brief': str(tmp_path / 'brief.md'), 'cwd': str(tmp_path)}
    proxy_settings.settings(job, {'PROXY_AGENT_SKILL_ALLOWLIST': '0'}, 'brief', None)
    pretool = json.loads((tmp_path / 'settings.json').read_text())['hooks']['PreToolUse']
    has = any(group.get('matcher') == 'Read' and 'read_block_hook.py' in h['command'] for group in pretool for h in group['hooks'])
    assert has is expected

@pytest.mark.parametrize('pm_role', (False, True))
def test_settings_disable_typescript_lsp_but_not_pyright(tmp_path, monkeypatch, pm_role):
    monkeypatch.setattr(proxy_settings, 'shared_hooks', lambda: [])
    job = {'dir': str(tmp_path), 'model': 'claude-sonnet-5-5', 'name': 'proxy-build-1', 'type': 'hd-builder', 'pm_role': pm_role,
           'agent_doc': str(tmp_path / 'agent.md'), 'original_brief': str(tmp_path / 'brief.md'), 'cwd': str(tmp_path)}
    proxy_settings.settings(job, {'PROXY_AGENT_SKILL_ALLOWLIST': '0'}, 'brief', None)
    plugins = json.loads((tmp_path / 'settings.json').read_text())['enabledPlugins']
    assert plugins['typescript-lsp@claude-plugins-official'] is False
    assert 'pyright-lsp@claude-plugins-official' not in plugins

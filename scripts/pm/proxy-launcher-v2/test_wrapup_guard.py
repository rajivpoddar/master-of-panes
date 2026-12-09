import json
import subprocess

import harness_guard as hg
import proxy_settings
import proxy_worker


def invoke(command, name, args):
    return subprocess.run(command, shell=True, input=json.dumps({'tool_name': name, 'tool_input': args}),
                          capture_output=True, text=True, timeout=20)


def test_wall_markers_and_steer(tmp_path):
    lane = proxy_worker.Lane.__new__(proxy_worker.Lane)
    lane.job = {'dir': str(tmp_path)}
    calls = []
    guard = hg.make_guard('proxy-review', 'hd-planner', {'PROXY_SILENT_TIMEOUT_S': '99999'}, started=0,
                          wrapup_steer_fn=lambda text: calls.append(text), wrapup_block_fn=lane.set_wrapup_block)
    marker = tmp_path / 'wrapup-block'
    guard.poll(2999)
    assert not marker.exists() and not calls
    guard.poll(3000)
    assert marker.read_text().strip() == '1' and calls == [hg.WRAP_UP_TEXT]
    guard.poll(3419)
    assert marker.read_text().strip() == '1'
    guard.poll(3420)
    assert marker.read_text().strip() == '2'


def test_hook_command_matrix(tmp_path):
    brief = tmp_path / 'brief'
    brief.write_text('ISSUE: 12345\n')
    handoffs = tmp_path / 'handoffs'
    job = {'dir': str(tmp_path), 'original_brief': str(brief)}
    cmd = proxy_settings.wrapup_hooks(job, {'PROXY_HANDOFF_DIR': str(handoffs)})[0]['hooks'][0]['command']
    marker = tmp_path / 'wrapup-block'
    marker.write_text('1')
    for command in ('~/.claude/scripts/remote-box-run.sh -- x',
                    '~/.claude/scripts/remote-browser-box.sh spec --x',
                    '~/.claude/scripts/remote-test-box.sh run test',
                    '"$HOME/.claude/scripts/remote-test-box.sh" run test',
                    '"$RTB" run test',
                    '~/.claude/scripts/remote-test-box.sh lease'):
        assert invoke(cmd, 'Bash', {'command': command}).returncode == 2, command
    for command in ('~/.claude/scripts/remote-test-box.sh down box',
                    '~/.claude/scripts/remote-test-box.sh status box',
                    '~/.claude/scripts/remote-browser-box.sh down box',
                    'git status', 'gh pr view', 'cat x'):
        assert invoke(cmd, 'Bash', {'command': command}).returncode == 0, command
    assert invoke(cmd, 'Read', {'file_path': '/tmp/x'}).returncode == 0
    marker.write_text('2')
    for command in ('git push origin HEAD', 'git -C /tmp/repo push origin HEAD', 'gh pr comment 123 --body done'):
        assert invoke(cmd, 'Bash', {'command': command}).returncode == 0, command
    for command in ('git status', 'git push origin HEAD; touch x', 'gh pr view', 'echo x'):
        assert invoke(cmd, 'Bash', {'command': command}).returncode == 2, command
    assert invoke(cmd, 'Write', {'file_path': str(handoffs / 'issue-12345.md'), 'content': 'x'}).returncode == 0
    assert invoke(cmd, 'Write', {'file_path': str(tmp_path / 'other'), 'content': 'x'}).returncode == 2
    assert invoke(cmd, 'Read', {'file_path': '/tmp/x'}).returncode == 2


def test_wrapup_hook_is_installed_only_on_watched_claude_runners(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_settings, 'shared_hooks', lambda: [])
    brief = tmp_path / 'brief'
    brief.write_text('ISSUE: 12345\n')
    for model, expected in (('claude-sonnet-5-5', True), ('pi/inkling-2-mini', False), ('agy/gemini-3-pro-preview', False)):
        job = {'dir': str(tmp_path), 'name': 'proxy-review', 'type': 'hd-planner', 'model': model,
               'pm_role': False, 'original_brief': str(brief), 'agent_doc': 'unused', 'cwd': str(tmp_path)}
        proxy_settings.settings(job, {'PROXY_AGENT_SKILL_ALLOWLIST': '0'}, '', None)
        hooks = json.loads((tmp_path / 'settings.json').read_text())['hooks']['PreToolUse']
        assert any(group['matcher'] == '' for group in hooks) is expected


def test_resume_floor_and_escalation(tmp_path):
    root = tmp_path / 'runs'
    lane = root / 'proxy-review'
    lane.mkdir(parents=True)
    manifest = lane / 'manifest.json'
    env = {'PROXY_AGENT_RUN_STATE_DIR': str(root)}
    manifest.write_text(json.dumps({'predecessor': '', 'escalations': 0}))
    assert hg.resume_floor('proxy-review', env, 3540, 3600, True) == (2700, 3600)
    assert hg.resume_floor('proxy-review', env, 299, 300, True) == (0, 900)
    assert hg.resume_floor('proxy-review', env, 3540, 3600, False) == (3540, 3600)
    manifest.write_text(json.dumps({'predecessor': 'proxy-old', 'escalations': 1}))
    assert hg.resume_floor('proxy-review', env, 3540, 3600, True) == (3540, 3600)

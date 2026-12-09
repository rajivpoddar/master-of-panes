"""Fixture proof for harness_guard. A fake lane jsonl, no live lane.

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_harness_guard.py -q
"""
import json
import os
import subprocess
import threading
import time

import pytest
import harness_guard as hg


def assistant(turn, tool=None, command=None):
    block = {'type': 'thinking'}
    events = [{'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [block]}}]
    if tool:
        call = {'type': 'tool_use', 'name': tool, 'input': {}}
        if command is not None:
            call['input']['command'] = command
        events.append({'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [call]}})
        events.append({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'ok'}]}})
    else:
        events.append({'type': 'user', 'message': {'content': [{'type': 'text', 'text': 'go on'}]}})
    return events


def play(events, zero=25, silent=10**9, started=0.0, head_fn=None):
    guard = hg.Guard(silent_s=silent, zero_turns=zero, started=started, head_fn=head_fn)
    reason = ''
    for event in events:
        reason = guard.feed(event, started)
        if reason:
            break
    return guard, reason


def test_defaults_and_lane_scope():
    assert hg.limits({}) == (720.0, 25)
    assert hg.limits({'PROXY_SILENT_TIMEOUT_S': '90', 'PROXY_ZERO_EDIT_TURNS': '4'}) == (90.0, 4)
    assert hg.limits({'PROXY_SILENT_TIMEOUT_S': '0', 'PROXY_ZERO_EDIT_TURNS': 'nope'}) == (720.0, 25)
    assert hg.builder_lane('proxy-build-15572e') and hg.builder_lane('proxy-rw-13176')
    for name in ('proxy-plan-15572', 'proxy-qa-15572', 'proxy-12b-15572', 'pm-admission-reviewer', 'proxy-build'):
        assert not hg.builder_lane(name)
    # Scopes: builder = silent + zero-edit; watched = silent + wall; long-running types are left alone.
    assert hg.lane_scope('proxy-build-1', 'hd-builder') == 'builder'
    assert hg.lane_scope('proxy-rw-1', None) == 'builder'
    assert hg.lane_scope('anything', 'hd-builder') == 'builder'
    for name, kind in (('proxy-plan-14858', 'hd-planner'), ('proxy-rqa-15194', 'remote-qa-runner'), ('proxy-qa-1', 'hd-proof-qa'),
                       ('admit-15575b', 'claude'), ('tc-15579d', 'pm-triage-agent'), ('inv-err1202', 'hd-investigator'),
                       ('perpr-1', 'claude'), ('proxy-agy-setup2', 'claude')):
        assert hg.lane_scope(name, kind) == 'watched', name
    assert hg.lane_scope('lab-1', 'spark-lab') is None and hg.lane_scope('sp-1', 'superproofer') is None
    assert hg.wall_limit({}) == 3600
    assert hg.wall_limit({'PROXY_GUARD_WALL_MIN': '5'}) == 300
    assert hg.wall_limit({'PROXY_GUARD_WALL_MIN': '0'}) == 3600 and hg.wall_limit({'PROXY_GUARD_WALL_MIN': 'x'}) == 3600
    # Remote browser QA lane types default to 120 min; light lanes stay 60; an explicit env still wins.
    for kind in ('remote-qa-runner', 'hd-proof-qa'):
        assert hg.wall_limit({}, kind) == 7200
        assert hg.wall_limit({'PROXY_GUARD_WALL_MIN': '5'}, kind) == 300
        assert hg.make_guard('proxy-q', kind, {}, started=0).wall_s == 7200
    for kind in ('hd-planner', 'claude', 'pm-admission-reviewer', 'pm-triage-agent', None):
        assert hg.wall_limit({}, kind) == 3600
        assert hg.make_guard('proxy-plan-1', kind, {}, started=0).wall_s == 3600


def test_builder_wall_default_and_override_preserve_lane_age():
    for env, seconds in (({}, 7200), ({'PROXY_GUARD_WALL_MIN': '5'}, 300)):
        guard = hg.make_guard('proxy-build-1', 'hd-builder', env, started=1000, lane_age=100)
        assert guard.wall_s == seconds
        assert guard.zero_turns == 25
        assert not guard.wall_expired(1000 + seconds - 101)
        assert guard.wall_expired(1000 + seconds - 100)


def test_pi_turn_12_nudges_once_and_preserves_cap(tmp_path):
    guard = hg.make_guard('proxy-build-1', 'hd-builder', {'PROXY_PI_STATE_DIR': str(tmp_path)},
                          started=0, model='pi/inkling-2-mini')
    for n in range(1, 61):
        guard.feed({'type': 'message_end', 'message': {'role': 'assistant'}}, 0)
        guard.feed({'type': 'tool_execution_start', 'toolName': 'read', 'toolCallId': str(n), 'args': {}}, 0)
        guard.feed({'type': 'tool_execution_end', 'toolName': 'read', 'toolCallId': str(n), 'isError': False,
                    'result': {'content': []}}, 0)
        guard.feed({'type': 'turn_end'}, 0)
        if n == 11:
            assert not (tmp_path / 'inbox').exists()
        if n == 12:
            row = json.loads((tmp_path / 'inbox/proxy-build-1.jsonl').read_text())
            assert row['text'] == ('You have read 12 files. Make the first edit now with an old_string copied verbatim '
                                   'from your latest Read (or a python/sed patch), or state the blocker and stop.')
    assert guard.reason == 'zero-edit' and guard.closed == 60
    assert len((tmp_path / 'inbox/proxy-build-1.jsonl').read_text().splitlines()) == 1


def test_inkling_and_configured_served_models_nudge(tmp_path, monkeypatch):
    monkeypatch.setattr(hg, 'served_models', lambda url: {'health-spark', 'health-swift'})
    env = {'PROXY_PI_STATE_DIR': str(tmp_path), 'PROXY_PI_SERVED_MODEL': 'served-spark',
           'SWIFT_QWEN38_SPARK_MODEL': 'served-swift'}
    for i, model in enumerate(('inkling-2-mini', 'inkling-2-mini-v2', 'served-spark', 'served-swift', 'health-spark', 'health-swift')):
        seen = []
        guard = hg.make_guard(f'proxy-build-{i}', 'hd-builder', env, started=0, model=model, nudge_fn=seen.append)
        for event in _reads(1, 13):
            guard.feed(event, 0)
        assert seen == [12]
    assert hg.nudge_model('pi/other', env)
    assert not hg.nudge_model('claude-sonnet-5-5', env)
    assert not hg.nudge_model('', env)


def test_served_model_health_payload_and_failure(monkeypatch):
    import io
    import urllib.request
    monkeypatch.setattr(urllib.request, 'urlopen', lambda url, timeout: io.BytesIO(
        b'{"data":[{"id":"Spark-Custom"},{"id":"swift-model"}]}'))
    assert hg.served_models('http://local/v1/models') == {'spark-custom', 'swift-model'}
    def unavailable(url, timeout):
        raise OSError('unavailable')
    monkeypatch.setattr(urllib.request, 'urlopen', unavailable)
    assert hg.served_models('http://local/v1/models') == set()


def test_non_pi_nudge_is_delivered_to_stream_input():
    import io
    import proxy_worker
    lane = proxy_worker.Lane.__new__(proxy_worker.Lane)
    lane.input_lock = threading.Lock()
    lane.stream_input = io.BytesIO()
    guard = hg.make_guard('proxy-build-1', 'hd-builder', {}, started=0,
                          model='inkling-2-mini', nudge_fn=lane.steer)
    for event in _reads(1, 13):
        guard.feed(event, 0)
    row = json.loads(lane.stream_input.getvalue())
    assert row['type'] == 'user'
    assert row['message']['role'] == 'user'
    assert row['message']['content'].startswith('You have read 12 files. Make the first edit now')


def test_hosted_builder_ids_skip_the_served_models_probe(monkeypatch):
    calls = []
    monkeypatch.setattr(hg, 'served_models', lambda url: calls.append(url) or {'claude-x', 'gpt-x', 'local-x'})
    for model in ('claude-sonnet-5-5', 'gpt-6-luna', 'CLAUDE-opus-5-5'):
        assert not hg.nudge_model(model, {})
    assert calls == []  # no 1s probe for hosted ids, even when a server claims to serve them
    assert hg.nudge_model('local-x', {}) and calls  # other ids still consult the health endpoints
    assert hg.nudge_model('gpt-x', {'SPARK_MODEL': 'gpt-x'})  # an explicitly configured id still nudges


def test_close_stream_input_tolerates_a_closed_pipe_and_always_clears():
    import io
    import proxy_worker

    class Broken(io.BytesIO):
        def close(self):
            raise BrokenPipeError('child already closed stdin')

    for stream in (Broken(), io.BytesIO(), None):
        lane = proxy_worker.Lane.__new__(proxy_worker.Lane)
        lane.input_lock = threading.Lock()
        lane.stream_input = stream
        lane.close_stream_input({'type': 'result'})  # must not raise
        assert lane.stream_input is None
    keep = proxy_worker.Lane.__new__(proxy_worker.Lane)
    keep.input_lock = threading.Lock()
    keep.stream_input = io.BytesIO()
    keep.close_stream_input({'type': 'assistant'})  # only a result event closes the stream
    assert keep.stream_input is not None


def test_pi_bash_credit_requires_success_and_tracked_diff(tmp_path):
    for failed, diff, expected in ((False, True, True), (True, True, False), (False, False, False)):
        guard = hg.make_guard('proxy-build-1', 'hd-builder', {'PROXY_PI_STATE_DIR': str(tmp_path)}, started=0,
                              model='pi/inkling-2-mini', diff_fn=lambda: diff)
        guard.feed({'type': 'message_end', 'message': {'role': 'assistant'}}, 0)
        guard.feed({'type': 'tool_execution_start', 'toolName': 'bash', 'toolCallId': '1', 'args': {'command': 'python patch.py'}}, 0)
        guard.feed({'type': 'tool_execution_end', 'toolCallId': '1', 'isError': failed, 'result': {'content': []}}, 0)
        guard.feed({'type': 'turn_end'}, 0)
        assert guard.edited is expected
    guard = hg.make_guard('proxy-build-2', 'hd-builder', {'PROXY_PI_STATE_DIR': str(tmp_path)}, started=0,
                          model='pi/inkling-2-mini', diff_fn=lambda: True)
    guard.edited = True
    for n in range(12):
        guard.feed({'type': 'message_end', 'message': {'role': 'assistant'}}, 0)
        guard.feed({'type': 'turn_end'}, 0)
    assert not (tmp_path / 'inbox/proxy-build-2.jsonl').exists()


def test_pi_write_result_still_counts_and_unrelated_model_never_nudges(tmp_path):
    for failed in (False, True):
        guard = hg.make_guard('proxy-build-3', 'hd-builder', {'PROXY_PI_STATE_DIR': str(tmp_path)}, started=0,
                              model='pi/inkling-2-mini')
        guard.feed({'type': 'message_end', 'message': {'role': 'assistant'}}, 0)
        guard.feed({'type': 'tool_execution_start', 'toolName': 'write', 'toolCallId': 'x', 'args': {}}, 0)
        guard.feed({'type': 'tool_execution_end', 'toolCallId': 'x', 'isError': failed, 'result': {'content': []}}, 0)
        guard.feed({'type': 'turn_end'}, 0)
        assert guard.edited is not failed
    other = hg.make_guard('proxy-build-other', 'hd-builder', {'PROXY_PI_STATE_DIR': str(tmp_path)}, started=0,
                          model='claude-sonnet-5-5')
    for event in _reads(1, 13):
        other.feed(event, 0)
    assert not (tmp_path / 'inbox').exists()


def test_worker_tracked_diff_excludes_untracked_and_detects_staged_and_unstaged(tmp_path):
    import proxy_worker
    repo = tmp_path / 'repo'
    repo.mkdir()
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_SYSTEM': os.devnull}
    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], env=env, capture_output=True, check=True)
    git('init', '-q')
    (repo / 'tracked').write_text('first')
    git('add', 'tracked')
    git('commit', '-qm', 'initial')
    lane = proxy_worker.Lane.__new__(proxy_worker.Lane)
    lane.job = {'cwd': str(repo)}
    (repo / 'untracked').write_text('ignored')
    assert not lane.lane_tracked_diff()
    (repo / 'tracked').write_text('second')
    assert lane.lane_tracked_diff()
    git('add', 'tracked')
    assert lane.lane_tracked_diff()
    git('checkout', 'HEAD', '--', 'tracked')
    assert not lane.lane_tracked_diff()


def test_split_turn_lines_count_as_one_turn():
    # thinking, text and tool_use for one message id are one turn, not three.
    events = assistant(1, 'Read')
    events.insert(1, {'type': 'assistant', 'message': {'id': 'm1', 'content': [{'type': 'text', 'text': 'looking'}]}})
    guard, reason = play(events)
    assert reason == '' and guard.turns == 1 and guard.closed == 1


def test_zero_edit_fires_at_25_read_turns_and_not_before():
    events = []
    for n in range(1, 26):
        events += assistant(n, 'Read')
    guard, reason = play(events[: 3 * 24])  # 24 turns, each is thinking + tool + result
    assert reason == '' and guard.closed == 24
    guard, reason = play(events)
    assert reason == 'zero-edit' and guard.turns == 25 and guard.closed == 25
    assert guard.handoff_line('/tmp/wt') == 'HANDOFF: harness stop zero-edit after 25 turns, WIP at /tmp/wt\n'


def heads(*values):
    """A head_fn that returns each value in turn, then the last one forever."""
    queue = list(values)
    return lambda: queue.pop(0) if len(queue) > 1 else queue[0]


def test_edit_write_or_head_moving_commit_disarms_the_cap():
    reads = []
    for n in range(1, 26):
        reads += assistant(n, 'Read')
    for tool, command in (('Edit', None), ('Write', None)):
        guard, reason = play(assistant(0, tool, command) + reads)
        assert reason == '' and guard.edited, tool
    # A commit counts only when the worktree HEAD moved (the first call is the launch HEAD).
    for command in ('git commit -m wip', 'cd /tmp/wt && git -C /tmp/wt commit -m wip'):
        guard, reason = play(assistant(0, 'Bash', command) + reads, head_fn=heads('aaa', 'bbb'))
        assert reason == '' and guard.edited, command
    # A status command is not a commit, so the cap still fires.
    assert play(assistant(0, 'Bash', 'git status') + reads, head_fn=heads('aaa', 'bbb'))[1] == 'zero-edit'
    # With no way to read HEAD, a commit command proves nothing.
    assert play(assistant(0, 'Bash', 'git commit -m wip') + reads)[1] == 'zero-edit'
    assert hg.git_commit('echo git commit') is False
    assert hg.git_commit('FOO=1 git commit -m x') is True


def test_dry_run_commit_output_is_not_progress_but_a_real_commit_is(tmp_path):
    """CTO REVISE on 5cd6b0fb: a real `git commit --dry-run` in a repo with no HEAD printed
    text and was counted as an edit, so the lane ran past 25 turns. Progress is the HEAD move."""
    repo = tmp_path / 'wt'
    repo.mkdir()
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_SYSTEM': os.devnull}

    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, env=env)

    assert git('init', '-q').returncode == 0
    (repo / 'a.txt').write_text('a\n')
    assert git('add', 'a.txt').returncode == 0

    def head():
        done = git('rev-parse', 'HEAD')
        return done.stdout.strip() if done.returncode == 0 else ''

    dry = git('commit', '--dry-run', '-m', 'wip')
    assert dry.stdout.strip() and head() == ''  # nonempty output, and still no commit
    dry_result = {'type': 'tool_result', 'tool_use_id': 'toolu_dry', 'content': dry.stdout}

    def commit_stream(result, command):
        call = {'type': 'tool_use', 'id': result['tool_use_id'], 'name': 'Bash', 'input': {'command': command}}
        return [
            {'type': 'assistant', 'message': {'id': 'm0', 'content': [{'type': 'thinking'}]}},
            {'type': 'assistant', 'message': {'id': 'm0', 'content': [call]}},
            {'type': 'user', 'message': {'content': [result]}},
        ]

    dry_events = commit_stream(dry_result, 'git commit --dry-run -m wip') + _reads(1, 26)
    guard, reason = play(dry_events, head_fn=head)
    # The dry-run turn plus 24 reads is turn 25: HANDOFF there, not a lane that runs on.
    assert reason == 'zero-edit' and guard.turns == 25 and guard.edited is False
    assert guard.handoff_line('/tmp/wt') == 'HANDOFF: harness stop zero-edit after 25 turns, WIP at /tmp/wt\n'

    # Same dry run inside a repo that already has a HEAD: output text, HEAD unchanged.
    assert git('commit', '-q', '-m', 'first').returncode == 0
    (repo / 'a.txt').write_text('b\n')
    assert git('add', 'a.txt').returncode == 0
    guard, reason = play(dry_events, head_fn=head)
    assert reason == 'zero-edit' and guard.edited is False

    # A real commit moves HEAD, so it counts and the cap stays disarmed.
    guard = hg.Guard(silent_s=10**9, zero_turns=25, started=0, head_fn=head)
    real = git('commit', '-m', 'second')
    assert real.returncode == 0 and head()
    real_result = {'type': 'tool_result', 'tool_use_id': 'toolu_real', 'content': real.stdout}
    reason = ''
    for event in commit_stream(real_result, 'git commit -m second') + _reads(1, 40):
        reason = guard.feed(event, 0) or reason
    assert reason == '' and guard.edited is True


def test_write_on_the_25th_turn_is_seen_before_the_cap():
    events = []
    for n in range(1, 25):
        events += assistant(n, 'Read')
    events += assistant(25, 'Write')
    assert play(events)[1] == ''


def test_silent_and_no_tool_call_and_inflight():
    guard = hg.Guard(silent_s=720, zero_turns=25, started=0)
    assert guard.poll(719) == ''
    assert guard.poll(720) == 'silent'
    busy = hg.Guard(silent_s=720, zero_turns=25, started=0)
    busy.feed(assistant(1, 'Bash', 'sleep 1000')[1], 0)  # the tool_use line, no result yet
    assert busy.inflight == 1 and busy.poll(5000) == ''
    chatting = hg.Guard(silent_s=720, zero_turns=25, started=0)
    chatting.feed({'type': 'assistant', 'message': {'id': 'm1', 'content': [{'type': 'text', 'text': 'still reading'}]}}, 700)
    assert chatting.poll(720) == 'no-tool-call'
    # A Bash that runs longer than the window must not fire the moment it returns.
    long = hg.Guard(silent_s=720, zero_turns=25, started=0)
    long.feed(assistant(1, 'Bash', 'sleep 1000')[1], 0)
    long.feed({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'ok'}]}}, 5000)
    assert long.inflight == 0 and long.poll(5000) == ''
    assert long.poll(5719) == ''
    assert long.poll(5720) == 'silent'


def test_watch_tails_a_fake_lane_jsonl(tmp_path):
    path = tmp_path / 'lane.jsonl'
    path.write_text('')
    guard = hg.Guard(silent_s=10**9, zero_turns=3, started=0)
    found = []
    deadline = time.monotonic() + 3

    def stop():
        return bool(found) or time.monotonic() > deadline

    thread = threading.Thread(
        target=hg.watch, args=(path, guard, stop, found.append),
        kwargs={'now': lambda: 0.0, 'sleep': time.sleep, 'interval': 0.02}, daemon=True)
    thread.start()
    with path.open('a') as handle:
        for n in range(1, 4):
            for event in assistant(n, 'Grep'):
                handle.write(json.dumps(event) + '\n')
            handle.flush()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert found == ['zero-edit']
    out = tmp_path / 'out.md'
    out.write_text(guard.handoff_line('/private/tmp/proxy-worktrees/proxy-build-15572'))
    assert out.read_text() == 'HANDOFF: harness stop zero-edit after 3 turns, WIP at /private/tmp/proxy-worktrees/proxy-build-15572\n'


def test_watch_silent_on_an_idle_jsonl(tmp_path):
    path = tmp_path / 'idle.jsonl'
    path.write_text('')
    clock = {'t': 0.0}

    def now():
        return clock['t']

    def sleep(_interval):
        clock['t'] += 400

    guard = hg.Guard(silent_s=720, zero_turns=25, started=0)
    found = []
    reason = hg.watch(path, guard, lambda: bool(found), found.append, now=now, sleep=sleep, interval=1)
    assert reason == 'silent' and found == ['silent']
    assert 'after 0 turns' in guard.handoff_line('/tmp/proxy-build-x')


def _edit_stream(turn, tool_id, result):
    """One assistant turn: an Edit tool_use and the tool_result that answers it."""
    return [
        {'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [{'type': 'thinking'}]}},
        {'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [{
            'type': 'tool_use', 'id': tool_id, 'name': 'Edit',
            'input': {'file_path': 'a.py', 'old_string': 'a', 'new_string': 'b'},
        }]}},
        {'type': 'user', 'message': {'content': [result]}},
    ]


def _reads(start, stop):
    events = []
    for n in range(start, stop):
        events += assistant(n, 'Read')
    return events


def test_failed_edit_still_hands_off_at_25_and_a_success_prevents_it(tmp_path):
    """A failed Edit must not disarm the cap. A successful Edit result does.

    The failed call is a real stream (jsonl tail): is_error plus error text, then
    Reads, and the guard emits HANDOFF on turn 25. Error text alone does the same.
    A successful Edit result keeps the lane going past 25.
    """
    failed = {
        'type': 'tool_result', 'tool_use_id': 'toolu_fail', 'is_error': True,
        'content': 'Error: The string to replace was not found in the file.',
    }
    events = _edit_stream(1, 'toolu_fail', failed) + _reads(2, 26)
    path = tmp_path / 'failed.jsonl'
    path.write_text('')
    guard = hg.Guard(silent_s=10**9, zero_turns=25, started=0)
    found = []
    deadline = time.monotonic() + 3

    def stop():
        return bool(found) or time.monotonic() > deadline

    thread = threading.Thread(
        target=hg.watch, args=(path, guard, stop, found.append),
        kwargs={'now': lambda: 0.0, 'sleep': time.sleep, 'interval': 0.01}, daemon=True)
    thread.start()
    with path.open('a') as handle:
        for event in events:
            handle.write(json.dumps(event) + '\n')
        handle.flush()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert found == ['zero-edit']
    assert guard.turns == 25 and guard.closed == 25 and guard.edited is False
    assert guard.handoff_line('/tmp/wt') == 'HANDOFF: harness stop zero-edit after 25 turns, WIP at /tmp/wt\n'

    # Error text with no is_error flag is still a failed edit.
    text_only = {
        'type': 'tool_result', 'tool_use_id': 'toolu_text',
        'content': [{'type': 'text', 'text': 'Error: old_string not found'}],
    }
    guard, reason = play(_edit_stream(1, 'toolu_text', text_only) + _reads(2, 26))
    assert reason == 'zero-edit' and guard.turns == 25 and guard.edited is False
    assert guard.handoff_line('/tmp/wt').startswith('HANDOFF: harness stop zero-edit after 25 turns')

    saved = {
        'type': 'tool_result', 'tool_use_id': 'toolu_ok',
        'content': 'The file a.py has been updated.',
    }
    guard, reason = play(_edit_stream(1, 'toolu_ok', saved) + _reads(2, 31))
    assert reason == '' and guard.edited is True and guard.closed >= 25


# ---- Guard 3: watched lanes (planner, QA, light, admission, triage) get silent + wall cap ----

def _write_events(path, events):
    with path.open('a') as handle:
        for event in events:
            handle.write(json.dumps(event) + '\n')


def _run_watch(path, guard, step):
    """watch() on a fake clock that advances `step` seconds per poll. Returns (reason, clock)."""
    clock = {'t': 0.0}
    found = []

    def sleep(_interval):
        clock['t'] += step

    reason = hg.watch(path, guard, lambda: bool(found), found.append, now=lambda: clock['t'], sleep=sleep, interval=1)
    assert found == ([reason] if reason else [])
    return reason, clock['t']


def test_planner_silent_12_minutes_hands_off(tmp_path):
    """proxy-plan-14858 sat 3h20m: a hd-planner lane now gets the 12-min silent cap and a HANDOFF line."""
    guard = hg.make_guard('proxy-plan-14858', 'hd-planner', {}, started=0)
    assert guard.scope == 'watched' and guard.zero_turns == 0
    path = tmp_path / 'plan.jsonl'
    path.write_text('')
    _write_events(path, assistant(1, 'Read'))
    reason, at = _run_watch(path, guard, step=60)
    assert reason == 'silent' and 720 <= at <= 780
    out = tmp_path / 'out.md'
    out.write_text(guard.handoff_line('/private/tmp/proxy-worktrees/proxy-plan-14858'))
    line = out.read_text()
    assert line.startswith('HANDOFF: harness stop silent after 1 turns, WIP at ') and line.endswith('\n')


def test_qa_lane_past_the_wall_cap_hands_off_even_with_a_tool_in_flight(tmp_path):
    """proxy-rqa-15194 ran 3h58m. A tool that never returns keeps the silence clock off, so only the wall cap stops it."""
    path = tmp_path / 'qa.jsonl'
    path.write_text('')
    # A Bash call with no result yet: in flight for the whole run.
    _write_events(path, [assistant(1, 'Bash', 'sleep 99999')[1]])
    guard = hg.make_guard('proxy-rqa-15194', 'hd-proof-qa', {}, started=0)
    reason, at = _run_watch(path, guard, step=300)
    assert guard.inflight == 1 and reason == 'wall-clock' and 7200 <= at < 7200 + 300
    line = guard.handoff_line('/private/tmp/wt')
    assert line == ('HANDOFF: harness stop wall-clock after 1 turns, lane wall cap 120 min '
                    '(PROXY_GUARD_WALL_MIN) reached, WIP at /private/tmp/wt\n')

    # PROXY_GUARD_WALL_MIN tunes it.
    tuned = hg.make_guard('proxy-rqa-15194', 'hd-proof-qa', {'PROXY_GUARD_WALL_MIN': '5'}, started=0)
    assert _run_watch(path, tuned, step=60)[0] == 'wall-clock' and tuned.wall_s == 300

    # A resume shares the lane clock: 58 min already spent leaves 2 min.
    resumed = hg.make_guard('proxy-rqa-15194', 'hd-proof-qa', {}, started=0, lane_age=118 * 60)
    reason, at = _run_watch(path, resumed, step=30)
    assert reason == 'wall-clock' and 120 <= at <= 150
    expired = hg.make_guard('proxy-rqa-15194', 'hd-proof-qa', {}, started=0, lane_age=3 * 3600)
    assert expired.check_wall(0) == 'wall-clock'


def test_builder_keeps_the_zero_edit_cap_and_named_rework_has_no_wall_cap(tmp_path):
    builder = hg.make_guard('proxy-build-15572e', 'hd-builder', {}, started=0, head_fn=lambda: '')
    assert builder.scope == 'builder' and builder.wall_s == 7200 and builder.zero_turns == 25
    guard, reason = play(_reads(1, 26), head_fn=lambda: '')
    assert reason == 'zero-edit' and guard.turns == 25
    # Same stream through a make_guard builder fires the same way.
    reason = ''
    for event in _reads(1, 26):
        reason = builder.feed(event, 0) or reason
    assert reason == 'zero-edit'
    # No wall cap: a tool in flight for 10 hours is left alone.
    long = hg.make_guard('proxy-rw-13176', None, {}, started=0, lane_age=10 * 3600)
    long.feed(assistant(1, 'Bash', 'sleep 99999')[1], 0)
    assert long.poll(10**6) == ''


def test_watched_lane_has_no_zero_edit_cap_and_runs_on_under_both_limits():
    guard = hg.make_guard('admit-15575b', 'claude', {}, started=0)
    reason, now = '', 0.0
    for n in range(1, 41):  # 40 read-only turns, one a minute: 40 min, never silent for 12
        now += 60
        for event in assistant(n, 'Read'):
            reason = guard.feed(event, now) or reason
        reason = guard.poll(now) or reason
    assert reason == '' and guard.turns == 40 and guard.edited is False
    assert guard.poll(40 * 60 + 719) == ''  # still under the silence window
    assert guard.poll(40 * 60 + 720) == 'silent'
    assert hg.make_guard('lab-1', 'spark-lab', {}) is None and hg.make_guard('sp-1', 'superproofer', {}) is None


def test_lane_age_comes_from_the_manifest_and_survives_resume(tmp_path):
    import datetime as dt
    root = tmp_path / 'runs'
    (root / 'proxy-rqa-1').mkdir(parents=True)
    started = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    (root / 'proxy-rqa-1' / 'manifest.json').write_text(json.dumps({'lane_started_at': started.isoformat()}))
    env = {'PROXY_AGENT_RUN_STATE_DIR': str(root)}
    assert 7190 <= hg.lane_age_s('proxy-rqa-1', env) <= 7260
    assert hg.lane_age_s('proxy-none', env) == 0.0
    env['PROXY_LANE_STARTED_AT'] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)).isoformat()
    assert 590 <= hg.lane_age_s('proxy-none', env) <= 660


@pytest.mark.parametrize('background_wait', [False, True])
def test_active_builder_receives_wrapup_as_stream_json(tmp_path, monkeypatch, background_wait):
    import proxy_worker as pw
    import sys
    from types import SimpleNamespace
    prompt = tmp_path / 'prompt.txt'
    prompt.write_text('do work')
    cli = tmp_path / 'cli.py'
    cli.write_text("import json,sys,select,os\n"
                   "def line():\n"
                   " b=b''\n"
                   " while not b.endswith(b'\\n'):\n"
                   "  assert select.select([0],[],[],3)[0], 'no steer'\n"
                   "  c=os.read(0,1)\n"
                   "  assert c, 'closed stdin'\n"
                   "  b+=c\n"
                   " return json.loads(b)\n"
                   "first=line()\n"
                   "second=line()\n"
                   "assert first['message']['content']=='do work'\n"
                   "assert '10 minutes left' in second['message']['content']\n"
                   "print('{}',flush=True)\n")
    renderer = tmp_path / 'renderer.py'
    renderer.write_text('import sys\nsys.stdin.read()\n')
    jobfile = tmp_path / 'job.json'
    jobfile.write_text('{}')
    (tmp_path / 'runtime-handoff').touch()
    job = {'out': str(tmp_path / 'out'), 'jsonl': str(tmp_path / 'events'), 'log': str(tmp_path / 'log'),
           'env': {}, 'original_brief': str(prompt), 'name': 'proxy-test', 'model': 'gpt-6-luna'}
    lane = pw.Lane(job, jobfile)
    started = time.monotonic()
    lane.harness = hg.make_guard('proxy-test', 'hd-builder', {}, started=started, model='gpt-6-luna',
                                 wrapup_steer_fn=lane.send_stream_input)
    if background_wait:
        lane.harness.live_tasks.add('background-task')
    monkeypatch.setattr(pw.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(pw, 'helper', lambda name: str(renderer))
    monkeypatch.setattr(lane, '_group_members', lambda pgids: [])
    monkeypatch.setattr(lane, '_watch_harness', lambda events, done: lane.harness.poll(started + 6600))
    with (tmp_path / 'log').open('w') as log:
        assert lane.segment([sys.executable, str(cli)], prompt, tmp_path / 'out', tmp_path / 'events', log) == (0, 0)


def test_escalated_successor_uses_its_own_wall_origin_across_resume(tmp_path):
    root = tmp_path / 'runs'
    lane = root / 'proxy-successor'
    lane.mkdir(parents=True)
    manifest = {'lane_started_at': '2026-12-08T00:00:00+00:00',
                'wall_started_at': '2026-12-08T01:50:00+00:00',
                'started_at': '2026-12-08T01:58:00+00:00', 'predecessor': 'proxy-old'}
    (lane / 'manifest.json').write_text(json.dumps(manifest))
    import datetime as dt
    now = dt.datetime.fromisoformat('2026-12-08T02:00:00+00:00').timestamp()
    age = hg.lane_age_s('proxy-successor', {'PROXY_AGENT_RUN_STATE_DIR': str(root)}, now_epoch=now)
    assert age == 600
    guard = hg.make_guard('proxy-successor', 'hd-builder', {}, started=1000, lane_age=age)
    assert guard.check_wall(1000) == ''


# ---- footer: RESULT/HANDOFF contract is the last thing in the effective agent definition ----

def test_result_footer_is_the_final_lines_of_light_admission_and_triage_definitions():
    body = 'Read the role guide.\n\nTrailing role text.\n\n'
    for name, kind in (('admit-15575b', 'claude'), ('tc-15579d', 'pm-triage-agent'), ('inv-err1202', 'hd-investigator'),
                       ('perpr-15577', 'claude'), ('proxy-12b-1', 'pm-admission-reviewer'), ('proxy-plan-1', 'hd-planner')):
        out = hg.with_result_footer(body, name, kind)
        lines = out.rstrip('\n').split('\n')
        assert out.startswith(body.rstrip()), name
        assert lines[-1].startswith('Then print exactly one final line starting with DONE:, BLOCKED: or HANDOFF:'), name
        assert lines[-2] == 'RESULT_END' and lines[-4] == 'RESULT_BEGIN', name
        assert f'"lane": "{name}", "type": "{kind}"' in lines[-3], name
    # Builders and long-running types keep their definition untouched.
    assert hg.with_result_footer(body, 'proxy-build-1', 'hd-builder') == body
    assert hg.with_result_footer(body, 'lab-1', 'spark-lab') == body


def test_worker_cmd_appends_the_footer_to_the_loaded_agent_definition(tmp_path, monkeypatch):
    import proxy_worker as pw
    doc = tmp_path / 'agent.md'
    doc.write_text('---\nname: claude\ntools: Bash, Read\n---\nRead heydonna-app CLAUDE.md and its linked role guide.\n')
    monkeypatch.setattr(pw, 'settings', lambda job, env, brief, log: (tmp_path / 's.json', None, []))
    monkeypatch.setattr(pw.shutil, 'which', lambda *_a, **_k: '/bin/echo')

    def body(name, kind):
        job = {'name': name, 'type': kind, 'agent_doc': str(doc), 'model': 'claude-sonnet-5-5', 'model_arg': 'sonnet',
               'max_turns': 5, 'pm_role': False}
        argv = pw.worker_cmd(job, {'PATH': '/bin'}, 'brief', None)
        return argv[argv.index('--append-system-prompt') + 1]

    light = body('admit-15575b', 'claude')
    assert light.startswith('Read heydonna-app CLAUDE.md')
    assert light.rstrip().split('\n')[-1].endswith('Write nothing after that line.')
    assert 'RESULT_BEGIN' in light and light.rstrip().split('\n')[-2] == 'RESULT_END'
    assert body('proxy-build-1', 'hd-builder') == 'Read heydonna-app CLAUDE.md and its linked role guide.'


# ---- worker wiring: whole-lane wall clock, in-flight tool, HANDOFF line ----

def _lane(tmp_path, guard):
    import proxy_worker as pw
    job = {'out': str(tmp_path / 'out.md'), 'jsonl': str(tmp_path / 'events.jsonl'), 'log': str(tmp_path / 'lane.log'),
           'cwd': '/private/tmp/wt', 'name': 'proxy-rqa-15194', 'type': 'hd-proof-qa', 'env': {},
           'original_brief': str(tmp_path / 'brief.md')}  # Lane.__init__ snapshots the brief (stale fixture, failing on main since the last-run snapshot landed)
    lane = pw.Lane(job, tmp_path / 'job.json')
    lane.harness = guard
    return pw, lane


def test_expired_wall_clock_stops_a_continuation_or_resume_before_it_spends_a_segment(tmp_path):
    guard = hg.make_guard('proxy-rqa-15194', 'hd-proof-qa', {}, lane_age=3 * 3600)
    pw, lane = _lane(tmp_path, guard)
    assert lane.segment(['never-run'], tmp_path / 'p.md', tmp_path / 'o.md', tmp_path / 'e.jsonl', None) == (143, 0)
    assert lane.stop_reason == 'wall-clock' and lane.stopping.is_set()
    with (tmp_path / 'lane.log').open('a') as log:
        lane._record_harness(log)
    text = (tmp_path / 'out.md').read_text()
    assert text.startswith('HANDOFF: harness stop wall-clock after 0 turns, lane wall cap 120 min') and text.endswith('/private/tmp/wt\n')
    assert 'HARNESS_STOP HANDOFF: harness stop wall-clock' in (tmp_path / 'lane.log').read_text()
    # The terminal marker the stop path reads is this last line.
    assert pw.terminal_marker(tmp_path / 'out.md') == 'HANDOFF'


def test_wall_deadline_kills_a_tool_that_ignores_sigterm_and_writes_the_handoff(tmp_path):
    guard = hg.Guard(silent_s=10**9, zero_turns=0, started=time.monotonic(), wall_s=0.2, wall_origin=time.monotonic(), scope='watched')
    pw, lane = _lane(tmp_path, guard)
    pw.Lane.KILL_WAIT_S = 0.3
    events = tmp_path / 'events.jsonl'
    events.write_text('')
    _write_events(events, [assistant(1, 'Bash', 'sleep 9999')[1]])  # in flight, never returns
    child = subprocess.Popen(['/bin/bash', '-c', 'trap "" TERM; echo ready; while :; do sleep 0.1; done'],
                             stdout=subprocess.PIPE, start_new_session=True)
    assert child.stdout.readline().strip() == b'ready'  # the trap is installed
    lane.children = [child]
    done = threading.Event()
    try:
        lane._watch_harness(events, done)
        assert guard.inflight == 1 and guard.reason == 'wall-clock' and lane.stop_reason == 'wall-clock'
        assert child.wait(timeout=10) == -9  # TERM ignored, so the escalation SIGKILLed it
    finally:
        if child.poll() is None:
            child.kill()
        child.stdout.close()


def test_launcher_exiting_first_on_sigterm_does_not_hide_a_tool_in_its_group(tmp_path):
    """CTO REVISE ts 1796198646.053969: the stop path waited on the launcher pid only. A launcher that exits on
    SIGTERM left a SIGTERM-ignoring tool in its process group alive, yet the lane recorded clean custody."""
    guard = hg.Guard(silent_s=10**9, zero_turns=0, started=time.monotonic(), wall_s=0.2, wall_origin=time.monotonic(), scope='watched')
    pw, lane = _lane(tmp_path, guard)
    lane.KILL_WAIT_S = 0.5
    events = tmp_path / 'events.jsonl'
    events.write_text('')
    _write_events(events, [assistant(1, 'Bash', 'sleep 9999')[1]])  # in flight, never returns
    script = ('trap "exit 0" TERM; bash -c \'trap "" TERM; echo tool $$; while :; do sleep 0.1; done\' & echo ready; wait')
    launcher = subprocess.Popen(['/bin/bash', '-c', script], stdout=subprocess.PIPE, start_new_session=True)
    lines = [launcher.stdout.readline().split() for _ in range(2)]  # either order; the tool line means its trap is installed
    assert [b'ready'] in lines
    tool_pid = int(next(line[1] for line in lines if line[0] == b'tool'))
    lane.children = [launcher]
    try:
        lane._watch_harness(events, threading.Event())
        assert guard.reason == 'wall-clock' and launcher.wait(timeout=5) == 0  # the launcher did exit on SIGTERM first
        # Clean custody is only reported after the whole group is gone: the tool was SIGKILLed within the grace.
        assert lane.survivors == [] and lane._group_members({launcher.pid}) == []
        try:
            os.kill(tool_pid, 0)
            raise AssertionError('tool survived the stop path')
        except ProcessLookupError:
            pass
        with (tmp_path / 'lane.log').open('a') as log:
            lane._record_harness(log)
        assert (tmp_path / 'out.md').read_text().startswith('HANDOFF: harness stop wall-clock')
        # A process that cannot be drained is reported (pid, cmd) as UNKNOWN custody, never as a clean handoff.
        lane.harness_noted = False
        lane.survivors = [(4242, 'ssh box tail -f log')]
        (tmp_path / 'out.md').write_text('')
        with (tmp_path / 'lane.log').open('a') as log:
            lane._record_harness(log)
        text = (tmp_path / 'out.md').read_text()
        assert text.startswith('BLOCKED: harness stop wall-clock; UNKNOWN custody') and 'pid=4242 cmd=ssh box tail -f log' in text
        assert pw.terminal_marker(tmp_path / 'out.md') == 'BLOCKED'
        job = {**lane.job, 'token': 't', 'original_brief': str(tmp_path / 'b.md'), 'model': 'm', 'dir': str(tmp_path)}
        lane.job = job
        lane.jobfile = tmp_path / 'job.json'
        assert lane.finish(143) == 2 and not lane.stop_settled and not (tmp_path / 'receipt.json').exists()
    finally:
        try:
            os.killpg(launcher.pid, 9)
        except ProcessLookupError:
            pass
        launcher.stdout.close()


# ---- zero-edit cap by model class + launcher env pass-through (Rajiv ts 1796195464.840379) ----

def test_zero_edit_cap_is_60_for_inkling_and_claude_codex_grok_builders():
    for model in ('inkling-2-mini', 'pi/inkling-2-mini', 'Inkling-3'):
        assert hg.limits({}, model) == (720.0, 60), model
        assert hg.make_guard('proxy-build-1', 'hd-builder', {}, started=0, model=model).zero_turns == 60
    for model in ('claude-sonnet-5-5', 'claude-opus-5-5', 'gpt-6-luna', 'grok-5-fast'):
        assert hg.limits({}, model) == (720.0, 60), model
        assert hg.make_guard('proxy-rw-1', 'hd-builder', {}, started=0, model=model).zero_turns == 60
    assert hg.limits({}) == (720.0, 25)  # unknown model keeps the conservative cap
    # PROXY_ZERO_EDIT_TURNS overrides either class, per lane.
    assert hg.limits({'PROXY_ZERO_EDIT_TURNS': '40'}, 'inkling-2-mini')[1] == 40
    assert hg.limits({'PROXY_ZERO_EDIT_TURNS': '40'}, 'claude-sonnet-5-5')[1] == 40
    # Behaviour: a Claude builder runs past turn 25 and stops at 60; an Inkling builder also stops at 60.
    claude = hg.make_guard('proxy-rw-15492h', 'hd-builder', {}, started=0, head_fn=lambda: '', model='claude-sonnet-5-5')
    ink = hg.make_guard('proxy-rw-15492h', 'hd-builder', {}, started=0, head_fn=lambda: '', model='inkling-2-mini')
    got = {}
    for label, guard in (('claude', claude), ('ink', ink)):
        for event in _reads(1, 70):
            reason = guard.feed(event, 0)
            if reason:
                got[label] = (reason, guard.turns)
                break
    assert got == {'claude': ('zero-edit', 60), 'ink': ('zero-edit', 60)}


def test_launcher_job_env_carries_the_guard_tunables_to_the_worker(tmp_path, monkeypatch):
    """proxy-rw-15492h set PROXY_ZERO_EDIT_TURNS=60 on the launch env and still stopped at 25:
    stage_job only copies whitelisted env into job.json, so the guard never saw it."""
    import types
    import proxy_launcher as pl
    monkeypatch.setattr(pl, 'identity', lambda m: m)
    monkeypatch.setattr(pl, 'model_arg', lambda m: m)
    monkeypatch.setattr(pl, 'nested_models', lambda req, m: {})
    monkeypatch.setattr(pl, 'agent_doc', lambda role, cwd: tmp_path / 'agent.md')
    env = {'PATH': '/bin', 'PROXY_ZERO_EDIT_TURNS': '60', 'PROXY_SILENT_TIMEOUT_S': '900', 'PROXY_GUARD_WALL_MIN': '90',
           'UNRELATED_SECRET': 'x'}
    args = types.SimpleNamespace(name='proxy-rw-15492h', role='hd-builder', brief='b', original='o', max_turns=50, token='t', resume=False)
    job = pl.stage_job(args, types.SimpleNamespace(env=env, pm_role=False), 'claude-sonnet-5-5', tmp_path, tmp_path / 'out.md', None)
    assert job['env']['PROXY_ZERO_EDIT_TURNS'] == '60' and job['env']['PROXY_SILENT_TIMEOUT_S'] == '900'
    assert job['env']['PROXY_GUARD_WALL_MIN'] == '90' and 'UNRELATED_SECRET' not in job['env']
    # The worker merges job env over its own, so the guard reads the lane's value.
    merged = {**os.environ, **job['env']}
    assert hg.limits(merged, job['model']) == (900.0, 60) and hg.wall_limit(merged) == 5400


def _text_turn(guard, n, now):
    guard.feed({'type': 'assistant', 'message': {'id': f'w{n}', 'content': [{'type': 'text', 'text': 'waiting'}]}}, now)


def test_patient_no_tool_call_after_edit_or_background_call():
    assert hg.patient_limit({}, 720) == 2400.0
    assert hg.patient_limit({'PROXY_PATIENT_NO_TOOL_S': '100'}, 720) == 720.0  # never below silent
    # Control: no edit and no background call keeps the 720s no-tool-call stop.
    plain = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    _text_turn(plain, 1, 700)
    assert plain.poll(720) == 'no-tool-call'
    # Verified edit, then text-only waiting turns: tolerated past 720s, stopped at 2400s.
    edited = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    edited.feed(assistant(1, 'Edit')[1], 0)
    edited.feed(assistant(1, 'Edit')[2], 0)
    assert edited.edited
    for n, t in enumerate(range(100, 2400, 300), start=2):
        _text_turn(edited, n, t)
        assert edited.poll(t + 1) == '', t
    _text_turn(edited, 99, 2399)
    assert edited.poll(2399) == ''
    assert edited.poll(2400) == 'no-tool-call'
    # run_in_background Bash returns at once; later waiting turns are tolerated the same way. (Not a box-run command: a box
    # run is progress and sets edited, which this case must not.)
    bg = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    bg.feed({'type': 'assistant', 'message': {'id': 'b1', 'content': [{'type': 'tool_use', 'name': 'Bash',
             'input': {'command': 'npm run build', 'run_in_background': True}}]}}, 0)
    bg.feed({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'started'}]}}, 1)
    assert bg.background and not bg.edited
    _text_turn(bg, 2, 1500)
    assert bg.poll(1501) == ''
    _text_turn(bg, 3, 2400)
    assert bg.poll(2401) == 'no-tool-call'
    # Monitor counts as background work too.
    mon = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    mon.feed({'type': 'assistant', 'message': {'id': 'm1', 'content': [{'type': 'tool_use', 'name': 'Monitor', 'input': {}}]}}, 0)
    mon.feed({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'ok'}]}}, 1)
    _text_turn(mon, 2, 1000)
    assert mon.background and mon.poll(1001) == ''
    # A foreground Bash with run_in_background false does not arm patience.
    fg = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    fg.feed({'type': 'assistant', 'message': {'id': 'f1', 'content': [{'type': 'tool_use', 'name': 'Bash',
             'input': {'command': 'ls', 'run_in_background': False}}]}}, 0)
    assert not fg.background


def test_patient_lane_still_stops_silent_at_720_and_on_wall():
    # Dead stream (no events at all) after an edit is still 'silent' at the short timeout.
    dead = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    dead.edited = True
    assert dead.poll(719) == '' and dead.poll(720) == 'silent'
    dead_bg = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    dead_bg.background = True
    assert dead_bg.poll(720) == 'silent'
    # Wall clock still bounds a patient lane that keeps chatting.
    walled = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400, wall_s=7200)
    walled.edited = True
    _text_turn(walled, 1, 7199)
    assert walled.poll(7200) == 'wall-clock'


def test_make_guard_wires_patient_limit():
    guard = hg.make_guard('proxy-rw-1', 'hd-builder', {}, started=0)
    assert guard.silent_s == 720 and guard.patient_s == 2400
    watched = hg.make_guard('admit-1', 'claude', {'PROXY_PATIENT_NO_TOOL_S': '3000'}, started=0)
    assert watched.patient_s == 3000


# --- live background tasks and Inkling patience (Rajiv ts 1796432323.233969; /tmp/pm-asks/inkling-stall-rootcause-1205.md) ---

def _bg_changed(*ids):
    return {'type': 'system', 'subtype': 'background_tasks_changed',
            'tasks': [{'task_id': i, 'task_type': 'local_bash', 'description': 'box run'} for i in ids]}


def _bg_tool_turn(guard, turn, now):
    """A background Bash call that returns at once, then the model ends the turn with plain text."""
    guard.feed({'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [
        {'type': 'tool_use', 'id': f't{turn}', 'name': 'Bash',
         'input': {'command': 'remote-box-run.sh ...', 'run_in_background': True}}]}}, now)
    guard.feed({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': f't{turn}', 'content': 'started'}]}}, now)


def test_live_background_task_pauses_silent_clock():
    # The 15848b shape: background box run, text-only end_turn, result event, then no events at all.
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    _bg_tool_turn(guard, 1, 10)
    guard.feed(_bg_changed('b21'), 10)
    guard.feed({'type': 'result', 'subtype': 'success'}, 20)
    assert guard.live_tasks == {'b21'}
    for t in (740, 1500, 2500, 5000):
        assert guard.poll(t) == '', t          # old guard: 'silent' at 740
    assert guard.reason == ''


def test_live_background_task_pauses_no_tool_call_clock():
    # Events keep arriving (text/thinking), no tool call: a live task holds the no-tool-call clock too.
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    guard.feed(_bg_changed('b1'), 1)
    for t in range(100, 6000, 100):
        guard.feed({'type': 'system', 'subtype': 'thinking_tokens'}, t)
        assert guard.poll(t) == '', t


def test_background_task_end_restarts_clocks_then_normal_limits_apply():
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    guard.feed(_bg_changed('a', 'b'), 5)
    guard.feed(_bg_changed('b'), 3000)         # 'a' ended: clocks restart at 3000
    assert guard.live_tasks == {'b'} and guard.poll(5000) == ''
    guard.feed(_bg_changed(), 4000)            # 'b' ended too
    assert guard.live_tasks == set()
    assert guard.poll(4000 + 719) == ''
    assert guard.poll(4000 + 721) == 'silent'  # dead stream after the tasks ended is still silent


def test_task_started_and_notification_track_tasks():
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    # A foreground local_bash task_started is an ordinary tool call, not a background task.
    guard.feed({'type': 'system', 'subtype': 'task_started', 'task_id': 'fg', 'is_backgrounded': False}, 1)
    assert guard.live_tasks == set()
    guard.feed({'type': 'system', 'subtype': 'task_started', 'task_id': 'bg', 'is_backgrounded': True}, 2)
    assert guard.live_tasks == {'bg'} and guard.poll(5000) == ''
    guard.feed({'type': 'system', 'subtype': 'task_notification', 'task_id': 'bg', 'status': 'completed'}, 6000)
    assert guard.live_tasks == set()
    assert guard.poll(6000 + 721) == 'silent'


def test_new_cli_session_clears_stale_tasks():
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    guard.feed({'type': 'system', 'subtype': 'init', 'session_id': 's1', 'messaging_socket_path': '/tmp/cc-socks/1.sock'}, 0)
    guard.feed(_bg_changed('old'), 1)
    guard.feed({'type': 'system', 'subtype': 'init', 'session_id': 's2', 'messaging_socket_path': '/tmp/cc-socks/2.sock'}, 100)
    assert guard.live_tasks == set()           # resumed segment: different CLI process
    assert guard.poll(100 + 721) == 'silent'
    # No earlier init seen (first init of a guard, or a fixture without ids) still clears.
    fresh = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    fresh.feed(_bg_changed('old'), 1)
    fresh.feed({'type': 'system', 'subtype': 'init', 'session_id': 's2'}, 100)
    assert fresh.live_tasks == set()


def test_repeat_init_from_same_cli_keeps_live_tasks_lane_13233e_shape():
    # proxy-build-13233e: a background control run and a Monitor were live, the turn ended (result), a queued wake-up
    # started a new command in the SAME CLI process (second init, same session_id and socket) and the model ended that
    # turn with text. The old guard cleared live_tasks on that init and killed the lane 'silent' 12 min later.
    ident = {'session_id': '19d9a83b', 'messaging_socket_path': '/tmp/cc-socks/87529.sock'}
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400, wall_s=7200)
    guard.feed({'type': 'system', 'subtype': 'init', **ident}, 0)
    _bg_tool_turn(guard, 1, 10)
    guard.feed(_bg_changed('bk4rha2do'), 10)
    guard.feed(_bg_changed('bk4rha2do', 'blfo51dyy'), 20)
    guard.feed({'type': 'result', 'subtype': 'success'}, 30)
    guard.feed({'type': 'system', 'subtype': 'init', **ident}, 3000)       # queued wake-up turn, same process
    assert guard.live_tasks == {'bk4rha2do', 'blfo51dyy'}
    guard.feed({'type': 'assistant', 'message': {'id': 'm9', 'content': [{'type': 'text', 'text': 'Monitor armed.'}]}}, 3010)
    guard.feed({'type': 'result', 'subtype': 'success'}, 3020)
    for t in (3020 + 721, 3020 + 2500, 6000):
        assert guard.poll(t) == '', t
    guard.feed({'type': 'system', 'subtype': 'task_notification', 'task_id': 'bk4rha2do'}, 6100)
    guard.feed({'type': 'system', 'subtype': 'task_notification', 'task_id': 'blfo51dyy'}, 6100)
    assert guard.live_tasks == set()
    assert guard.poll(6100 + 721) == 'silent'  # tasks really ended and the stream is dead: still stopped


def test_live_task_never_outlives_the_wall_clock():
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400, wall_s=3600)
    guard.feed(_bg_changed('forever'), 1)
    assert guard.poll(3599) == ''
    assert guard.poll(3600) == 'wall-clock'


def test_malformed_system_events_are_ignored():
    guard = hg.Guard(silent_s=720, zero_turns=0, started=0, patient_s=2400)
    for event in ({'type': 'system'}, {'type': 'system', 'subtype': 'background_tasks_changed'},
                  {'type': 'system', 'subtype': 'background_tasks_changed', 'tasks': 'x'},
                  {'type': 'system', 'subtype': 'background_tasks_changed', 'tasks': [None, {'no_id': 1}]},
                  {'type': 'system', 'subtype': 'task_notification'}):
        guard.feed(event, 1)
    assert guard.live_tasks == set()
    assert guard.poll(721) == 'silent'


def test_inkling_model_detection():
    for yes in ('inkling-2-mini', 'INKLING-2-MINI', 'inkling-2-mini(high)', 'pi/inkling-2-mini', ' inkling-3 '):
        assert hg.inkling_model(yes), yes
    for no in ('', None, 'gpt-6.1-terra', 'claude-sonnet-5-5', 'grok-4.7', 'swift-qwen3.8-27b-nvfp4', 'x-inkling-2'):
        assert not hg.inkling_model(no), no


def test_inkling_lane_gets_patient_no_tool_limit_from_start():
    # 15848c / mop-v1-retire shape: events keep arriving, no tool call, no edit, no background seen.
    for kind, name in (('hd-builder', 'proxy-build-1'), ('claude', 'admit-1')):
        ink = hg.make_guard(name, kind, {}, started=0, model='inkling-2-mini')
        assert ink.patient_always and not ink.edited and not ink.background
        ink.feed({'type': 'system', 'subtype': 'thinking_tokens'}, 1500)
        assert ink.poll(1500) == '', name            # old guard: no-tool-call at 720
        ink.feed({'type': 'system', 'subtype': 'thinking_tokens'}, 2399)
        assert ink.poll(2399) == ''
        ink.feed({'type': 'system', 'subtype': 'thinking_tokens'}, 2401)
        assert ink.poll(2401) == 'no-tool-call'      # patient limit still bounds a chatty lane
    # A dead Inkling stream is still silent at the short timeout.
    dead = hg.make_guard('proxy-build-2', 'hd-builder', {}, started=0, model='inkling-2-mini')
    assert dead.poll(721) == 'silent'


def test_non_inkling_lane_keeps_short_no_tool_limit():
    for model in ('gpt-6.1-terra', 'claude-sonnet-5-5', None):
        guard = hg.make_guard('proxy-build-3', 'hd-builder', {}, started=0, model=model)
        assert not guard.patient_always
        guard.feed({'type': 'system', 'subtype': 'thinking_tokens'}, 721)
        assert guard.poll(721) == 'no-tool-call', model


def test_replayed_stalled_lane_stream_survives_with_the_fix():
    """The real 15848b stream shape (result event while tasks are live) is not stopped in a long quiet window."""
    guard = hg.make_guard('proxy-build-15848b', 'hd-builder', {}, started=0, model='inkling-2-mini')
    for event in (_bg_changed('bwid'), {'type': 'result', 'subtype': 'success'}):
        guard.feed(event, 0.0)
    for now in (800.0, 1600.0, 2300.0):
        assert guard.poll(now) == ''


# ---- RTB queue wait is not counted toward the wall cap (PM 5 Dec 2026), hard ceiling 2x the cap ----

def test_rtb_queue_wait_is_excluded_from_the_wall_cap_up_to_a_hard_ceiling():
    def guard(credit, lane_type='hd-proof-qa', age=0.0):
        return hg.make_guard('proxy-rqa-15194', lane_type, {}, started=0.0, lane_age=age, queue_wait_fn=lambda now, full=False: credit)

    g = guard(3000)  # hd-proof-qa cap is 7200
    assert not g.wall_expired(7200) and not g.wall_expired(10199) and g.wall_expired(10200)
    g = guard(10 ** 6)  # a huge credit is capped at one cap: dies at 2x the cap
    assert not g.wall_expired(14399) and g.wall_expired(14400)
    b = guard(600, 'hd-builder')
    assert not b.wall_expired(7799) and b.wall_expired(7800)
    plain = hg.make_guard('proxy-rqa-15194', 'hd-proof-qa', {}, started=0.0)
    assert not plain.wall_expired(7199) and plain.wall_expired(7200)  # no credit fn: unchanged
    g = guard(3000)
    g.wall_expired(10200)
    g.reason = 'wall-clock'
    assert '50 min of RTB queue wait not counted' in g.handoff_line('/wt')


def test_a_broken_queue_credit_never_extends_or_stops_a_lane():
    def boom(now, full=False):
        raise OSError('ledger gone')

    g = hg.make_guard('proxy-rqa-15194', 'hd-proof-qa', {}, started=0.0, queue_wait_fn=boom)
    assert not g.wall_expired(7199) and g.wall_expired(7200)


def _ticket(root, pool, name, **fields):
    queue = root / pool / 'queue'
    queue.mkdir(parents=True, exist_ok=True)
    (queue / (name + '.json')).write_text(json.dumps(fields))


def test_queue_wait_credit_reads_tickets_and_grants_for_this_lane_only(tmp_path):
    lane, now = 'proxy-rqa-15194', time.time()
    _ticket(tmp_path, 'pool-cx33', 'a', owner=lane, at=now - 900, seen=now - 600, req='r1')  # waited 300 s, then it vanished from the queue
    _ticket(tmp_path, 'pool-cx33', 'b', owner='someone-else', at=now - 900, seen=now, req='r2')
    _ticket(tmp_path, 'pool', 'c', owner=lane, at=now - 100, seen=now, req='r3')  # still waiting: ~100 s so far
    credit = hg.rtb_queue_wait_fn(lane, 3600.0, {}, root=tmp_path)
    assert 395 <= credit() <= 405
    (tmp_path / 'pool-cx33' / 'queue' / 'a.json').unlink()  # granted or cancelled: the observed wait stays counted
    assert 395 <= credit() <= 405
    events = [{'ev': 'grant', 'owner': lane, 'req': 'r9', 't': now - 50, 'wait_s': 1200},  # earlier wait, clipped to the lane's life: 1200 stays under 3550
              {'ev': 'grant', 'owner': 'someone-else', 'req': 'r8', 't': now - 50, 'wait_s': 999},
              {'ev': 'grant', 'owner': lane, 'req': 'r1', 't': now - 590, 'wait_s': 310}]  # same request as ticket a: deduped (max, not sum)
    (tmp_path / 'pool-cx33' / 'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\nnot json\n')
    assert 1595 <= credit(full=True) <= 1625  # 1200 + max(300, 310) + ~100
    assert hg.rtb_queue_wait_fn(lane, 3600.0, {}, root=tmp_path / 'missing')() == 0


def test_guard_with_a_real_ledger_excludes_a_lanes_queue_wait(tmp_path):
    lane, now = 'proxy-rqa-15194', time.time()
    _ticket(tmp_path, 'pool-cx33', 'a', owner=lane, at=now - 3000, seen=now, req='r1')  # 3000 s in the queue
    fn = hg.rtb_queue_wait_fn(lane, 7300.0, {}, root=tmp_path)
    g = hg.make_guard(lane, 'hd-proof-qa', {}, started=0.0, lane_age=7300.0, queue_wait_fn=fn)
    assert not g.wall_expired(0.0)  # 7300 s old, 3000 s of it queue wait: 4300 s of work against a 7200 s cap
    assert g.credited_s >= 2990


# ---- wrap-up steer + box-execution credit (Rajiv ts 1796613311.763009) ----

def _quiet_guard(**kwargs):
    return hg.make_guard('admit-15194', 'claude',
                         {'PROXY_SILENT_TIMEOUT_S': '1000000'}, started=0.0, **kwargs)


def _box_turn(guard, turn, tid, command, start=None):
    guard.feed({'type': 'assistant', 'message': {'id': f'm{turn}', 'content': [
        {'type': 'tool_use', 'id': tid, 'name': 'Bash',
         'input': {'command': command}}]}}, 0.0 if start is None else start)


def test_wrapup_steer_fires_once_at_600_s_remaining():
    calls = []
    g = _quiet_guard(wrapup_steer_fn=lambda text: calls.append(text))
    g.poll(2999.9)                      # remaining 600.1: no steer
    assert calls == []
    g.poll(3000.0)                      # remaining exactly 600: steer
    assert len(calls) == 1 and calls[0] == hg.WRAP_UP_TEXT
    g.poll(3000.1)                      # once only
    assert len(calls) == 1


def test_wrapup_retries_until_stream_available():
    calls = []
    def send(text):
        calls.append(text)
        return len(calls) > 1
    g = _quiet_guard(wrapup_steer_fn=send)
    g.poll(3000)
    g.poll(3001)
    g.poll(3002)
    assert calls == [hg.WRAP_UP_TEXT, hg.WRAP_UP_TEXT]


def test_wrapup_steer_skips_short_lanes_and_zero_wall():
    calls = []
    g = hg.make_guard('admit-15194', 'claude',
                      {'PROXY_GUARD_WALL_MIN': '10', 'PROXY_SILENT_TIMEOUT_S': '1000000'},
                      started=0.0, wrapup_steer_fn=lambda text: calls.append(text))
    assert g.wall_s == 600
    g.poll(599)                         # wall_s < 20 min: no steer
    assert calls == []
    plain = _quiet_guard(wrapup_steer_fn=lambda text: calls.append(text))
    plain.wall_s = 0.0
    plain.poll(1)
    assert calls == []


def test_box_execution_credit_accrues_and_is_capped_at_60_min():
    g = _quiet_guard()
    _box_turn(g, 1, 't1', 'remote-box-run.sh run x', 0.0)
    assert g.poll(100.0) == ''          # in flight; interval accrues
    g.feed({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]}}, 100.0)
    g._refresh_credit(100.0, True)
    assert g.credited_s == 100.0
    _box_turn(g, 2, 't2', 'remote-box-run.sh run y', 100.0)
    g.feed({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 't2', 'content': 'ok'}]}}, 7200.0)
    g._refresh_credit(7200.0, True)
    assert g.credited_s == 3600.0       # 100 + 7100, capped at +60 min


def test_box_execution_credit_dedupes_overlapping_intervals():
    g = _quiet_guard()
    _box_turn(g, 1, 't1', 'remote-box-run.sh run z', 0.0)
    _box_turn(g, 2, 't2', 'remote-box-run.sh run z', 50.0)
    g.feed({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]}}, 100.0)
    g.feed({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 't2', 'content': 'ok'}]}}, 150.0)
    g._refresh_credit(150.0, True)
    assert g.credited_s == 150.0          # merged [0,150], not 100+100


def test_wrapup_steer_uses_effective_wall_after_box_credit():
    calls = []
    g = _quiet_guard(wrapup_steer_fn=lambda text: calls.append(text))
    _box_turn(g, 1, 't1', 'remote-box-run.sh run x', 0.0)
    g.feed({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]}}, 1000.0)
    g._refresh_credit(3000.0, True)
    # effective remaining = 3600 - (3000 - 1000) = 1600: no steer
    g.poll(3000.0)
    assert calls == []
    g.poll(4000.0)                       # remaining 600: fires once
    assert len(calls) == 1


def test_box_credit_excludes_overlapping_queue_and_wait_terminal(monkeypatch):
    monkeypatch.setattr(hg.time, 'time', lambda: 1000.0)
    monkeypatch.setattr(hg.time, 'monotonic', lambda: 1000.0)
    def credit(now, full):
        return 60.0
    credit.intervals = lambda: [(20.0, 80.0)]
    g = _quiet_guard(queue_wait_fn=credit)
    _box_turn(g, 1, 't1', 'python3 /tmp/wait-terminal.py run receipt --deadline 100', 0.0)
    g._refresh_credit(100.0, True)
    assert g.credited_s == 100.0
    g.feed({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]}}, 100.0)
    g._refresh_credit(200.0, True)
    assert g.credited_s == 100.0

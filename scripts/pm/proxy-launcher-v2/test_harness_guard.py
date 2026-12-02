"""Fixture proof for harness_guard. A fake lane jsonl, no live lane.

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_harness_guard.py -q
"""
import json
import threading
import time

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


def play(events, zero=25, silent=10**9, started=0.0):
    guard = hg.Guard(silent_s=silent, zero_turns=zero, started=started)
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


def test_edit_write_or_git_commit_disarms_the_cap():
    reads = []
    for n in range(1, 26):
        reads += assistant(n, 'Read')
    for tool, command in (('Edit', None), ('Write', None), ('Bash', 'git commit -m wip'), ('Bash', 'cd /tmp/wt && git -C /tmp/wt commit -m wip')):
        events = assistant(0, tool, command) + reads
        guard, reason = play(events)
        assert reason == '' and guard.edited, tool
    # A status command is not a commit, so the cap still fires.
    events = assistant(0, 'Bash', 'git status') + reads
    assert play(events)[1] == 'zero-edit'
    assert hg.git_commit('echo git commit') is False
    assert hg.git_commit('FOO=1 git commit -m x') is True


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

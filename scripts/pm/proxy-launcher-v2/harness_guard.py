#!/usr/bin/env python3
"""Harness stops for hd-builder proxy lanes, decided from the lane jsonl stream.

Only lane names proxy-build-* and proxy-rw-* are in scope. Planner, QA and 12b
lanes never match. The worker tails the stream and SIGTERMs; this module only
decides.

PROXY_SILENT_TIMEOUT_S  default 720 (12 minutes). Fires when no tool call is in
flight and no tool call has been seen for that long. A quiet stream is
"silent"; a stream that keeps emitting text is "no-tool-call".
PROXY_ZERO_EDIT_TURNS   default 25. Fires when that many turns have closed with
no Edit, no Write, and no `git commit`. One turn is one assistant message id:
the CLI splits thinking, text and tool_use for the same turn across lines.
"""
import json
import re
import time

EDIT_TOOLS = frozenset({'edit', 'write'})
_GIT_COMMIT = re.compile(
    r'(?:^|&&|\|\||[;&|`(])\s*(?:[\w.]+=\S*\s+)*git\b'
    r'(?:\s+-C\s+\S+|\s+--git-dir=\S+|\s+-[A-Za-z](?:\s+\S+)?)*\s+commit\b'
)


def builder_lane(name):
    """True only for hd-builder lane names. Everyone else is left alone."""
    return isinstance(name, str) and (name.startswith('proxy-build-') or name.startswith('proxy-rw-'))


def limits(env):
    """(silent_seconds, zero_edit_turns). Unset or below 1 keeps the default."""
    def num(key, default):
        raw = env.get(key, '')
        if raw is None or raw == '':
            return float(default)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return float(default)
        return value if value >= 1 else float(default)

    return num('PROXY_SILENT_TIMEOUT_S', 720), int(num('PROXY_ZERO_EDIT_TURNS', 25))


def git_commit(command):
    return bool(_GIT_COMMIT.search(command or ''))


class Guard:
    def __init__(self, silent_s, zero_turns, started=None):
        self.silent_s = float(silent_s)
        self.zero_turns = int(zero_turns)
        # Default to the worker clock. Tests pass an explicit zero so they don't depend on it.
        if started is None:
            started = time.monotonic()
        self.last_tool_at = float(started)
        self.last_event_at = float(started)
        self.inflight = 0
        self.edited = False
        self.turns = 0
        self.closed = 0
        self.turn_open = False
        self.open_id = None
        self.reason = ''

    def feed(self, event, now):
        if self.reason or not isinstance(event, dict):
            return self.reason
        self.last_event_at = float(now)
        kind = event.get('type')
        if kind == 'assistant':
            self._assistant(event, float(now))
        elif kind in ('user', 'result'):
            if kind == 'user':
                self._release_results(event, float(now))
            self._close()
        return self.reason

    def poll(self, now):
        """Time-based stop. Not called on a tool that has not returned."""
        if self.reason or self.inflight:
            return self.reason
        now = float(now)
        if now - self.last_tool_at >= self.silent_s:
            quiet = now - self.last_event_at >= self.silent_s
            self.reason = 'silent' if quiet else 'no-tool-call'
        return self.reason

    def handoff_line(self, worktree):
        return f'HANDOFF: harness stop {self.reason} after {self.turns} turns, WIP at {worktree}\n'

    def _assistant(self, event, now):
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        mid = message.get('id')
        if not isinstance(mid, str) or not mid:
            self._begin(None)
        elif mid != self.open_id:
            # A new model turn means the previous tool calls have returned.
            self.inflight = 0
            self._begin(mid)
        if self.reason:
            return
        content = message.get('content')
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get('type') == 'tool_use':
                    self._tool(block, now)
        if not isinstance(mid, str) or not mid:
            self._close()

    def _begin(self, mid):
        if self.turn_open:
            self._close()
        if self.reason:
            return
        self.turn_open = True
        self.open_id = mid
        self.turns += 1

    def _close(self):
        if not self.turn_open:
            return
        self.turn_open = False
        self.open_id = None
        self.closed += 1
        if not self.edited and self.closed >= self.zero_turns and not self.reason:
            self.reason = 'zero-edit'

    def _tool(self, block, now):
        name = str(block.get('name') or '')
        self.last_tool_at = now
        self.inflight += 1
        if name.lower() in EDIT_TOOLS:
            self.edited = True
        args = block.get('input') if isinstance(block.get('input'), dict) else {}
        command = args.get('command') if isinstance(args.get('command'), str) else args.get('cmd')
        if isinstance(command, str) and git_commit(command):
            self.edited = True

    def _release_results(self, event, now):
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        content = message.get('content')
        if not isinstance(content, list):
            return
        returned = sum(1 for block in content if isinstance(block, dict) and block.get('type') == 'tool_result')
        if returned:
            self.inflight = max(0, self.inflight - returned)
            # An in-flight call does not count as silence. The clock starts
            # again when the tool returns, not when it was called.
            self.last_tool_at = now


def watch(path, guard, stop, on_fire, now=None, sleep=None, interval=1.0):
    """Tail a jsonl file until stop() or a guard reason. Returns the reason or ''."""
    now = now or time.monotonic
    sleep = sleep or time.sleep
    position, partial = 0, b''
    while not stop():
        data = b''
        try:
            with open(path, 'rb') as handle:
                handle.seek(position)
                data = handle.read()
                position = handle.tell()
        except OSError:
            data = b''
        partial += data
        lines = partial.split(b'\n')
        partial = lines[-1]
        for raw in lines[:-1]:
            if not raw.strip():
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if guard.feed(event, now()):
                on_fire(guard.reason)
                return guard.reason
        if guard.poll(now()):
            on_fire(guard.reason)
            return guard.reason
        if stop():
            return ''
        sleep(interval)
    return ''

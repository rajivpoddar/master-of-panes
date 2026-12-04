#!/usr/bin/env python3
"""Harness stops for proxy lanes, decided from the lane jsonl stream.

Scopes (lane_scope): `builder` is hd-builder and rework (type hd-builder, or lane
names proxy-build-* / proxy-rw-*). Every other lane is `watched`, except the
long-running spark-lab and superproofer types, which are left alone. The worker
tails the stream and SIGTERMs; this module only decides.

PROXY_SILENT_TIMEOUT_S  default 720 (12 minutes), builder and watched lanes. Fires
when no tool call is in flight and no tool call has been seen for that long. A
quiet stream is "silent"; a stream that keeps emitting text is "no-tool-call".
PROXY_PATIENT_NO_TOOL_S default 2400 (40 minutes). Once the lane has a verified edit or commit
(`edited`) or has issued a run_in_background=true Bash or a Monitor call, text-only "waiting"
turns are expected (the background call returns at once), so the no-tool-call tolerance rises
from the silent timeout to this value. A dead stream is still "silent" at PROXY_SILENT_TIMEOUT_S,
and the lane wall clock still bounds everything.
PROXY_ZERO_EDIT_TURNS   default 60 for any named-model lanes, 25 for unknown lanes, BUILDER lanes only. Fires when that many turns
have closed with no successful Edit or Write result and no git commit that moved
the lane worktree HEAD. A failed Edit, a commit command whose result is an error,
or a commit that did not move HEAD (for example --dry-run) does not count. One
turn is one assistant message id: the CLI splits thinking, text and tool_use for
the same turn across lines.
PROXY_GUARD_WALL_MIN    default 60 minutes (120 for hd-builder and remote browser QA lane types
remote-qa-runner and hd-proof-qa). An explicit value always wins. Wall clock for the
whole lane, counted from the manifest lane_started_at, so continuations and
resumes share one clock. It fires even while a tool is still running.
"""
import json
import os
import re
import time
from pathlib import Path

EDIT_TOOLS = frozenset({'edit', 'write'})
_GIT_COMMIT = re.compile(
    r'(?:^|&&|\|\||[;&|`(])\s*(?:[\w.]+=\S*\s+)*git\b'
    r'(?:\s+-C\s+\S+|\s+--git-dir=\S+|\s+-[A-Za-z](?:\s+\S+)?)*\s+commit\b'
)
# A result counts only when the tool did not flag it and the text is not an error.
_ERROR_TEXT = re.compile(
    r'(?i)(?:\A\s*(?:error\b|fatal:|exception\b)|<tool_use_error>|inputvalidationerror)'
)


# Long-running work that a wall cap would break; they get no guard at all.
UNGUARDED_TYPES = frozenset({'spark-lab', 'superproofer'})


def builder_lane(name):
    """True for rework/builder lane names (proxy-build-*, proxy-rw-*)."""
    return isinstance(name, str) and (name.startswith('proxy-build-') or name.startswith('proxy-rw-'))


def lane_scope(name, lane_type=None):
    """'builder' (silent + zero-edit + wall), 'watched' (silent + wall) or None (unguarded)."""
    if lane_type == 'hd-builder' or builder_lane(name):
        return 'builder'
    if lane_type in UNGUARDED_TYPES:
        return None
    return 'watched'


def _num(env, key, default):
    raw = env.get(key, '')
    if raw is None or raw == '':
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return value if value >= 1 else float(default)


def zero_edit_default(model=None):
    """Zero-edit turn cap by model class (Rajiv ts 1796195464.840379): Inkling/Claude/Codex/grok
    lanes 60. An unknown model keeps the conservative 25."""
    return 60 if str(model or '').strip() else 25


def patient_limit(env, silent_s):
    """No-tool-call tolerance for a lane that edited or went to background/Monitor work.
    Never below the silent timeout."""
    return max(float(silent_s), _num(env, 'PROXY_PATIENT_NO_TOOL_S', 2400))


def limits(env, model=None):
    """(silent_seconds, zero_edit_turns). Unset or below 1 keeps the default;
    PROXY_ZERO_EDIT_TURNS overrides the model-class default."""
    return _num(env, 'PROXY_SILENT_TIMEOUT_S', 720), int(_num(env, 'PROXY_ZERO_EDIT_TURNS', zero_edit_default(model)))


LONG_WALL_TYPES = frozenset({'remote-qa-runner', 'hd-proof-qa', 'hd-builder'})


def wall_limit(env, lane_type=None):
    """Lane wall clock in seconds; 120 minutes for builders and remote browser QA, 60 otherwise."""
    return _num(env, 'PROXY_GUARD_WALL_MIN', 120 if lane_type in LONG_WALL_TYPES else 60) * 60


def lane_age_s(name, env, now_epoch=None):
    """Seconds since the lane first started, from the run-state manifest lane_started_at
    (kept across resumes), else PROXY_LANE_STARTED_AT, else 0 (a fresh lane)."""
    import datetime as dt
    import os
    from pathlib import Path
    root = Path(env.get('PROXY_AGENT_RUN_STATE_DIR') or os.environ.get('PROXY_AGENT_RUN_STATE_DIR')
                or Path.home() / '.local/state/proxy-agent-runs')
    candidates = []
    try:
        candidates.append(json.loads((root / str(name) / 'manifest.json').read_text()).get('lane_started_at'))
    except (OSError, ValueError, AttributeError):
        pass
    candidates.append(env.get('PROXY_LANE_STARTED_AT'))
    now_epoch = time.time() if now_epoch is None else now_epoch
    for value in candidates:
        try:
            stamp = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except (TypeError, ValueError):
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=dt.timezone.utc)
        return max(0.0, now_epoch - stamp.timestamp())
    return 0.0


def served_models(url):
    """Read only model IDs from the configured local health endpoint."""
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            data = json.loads(response.read(256 * 1024)).get('data', [])
        return {str(row.get('id', '')).strip().lower() for row in data if isinstance(row, dict)}
    except (OSError, ValueError, TypeError, AttributeError):
        return set()


def nudge_model(model, env):
    """Apply the builder nudge to Inkling and explicitly configured local served IDs."""
    name = str(model or '').strip().lower()
    configured = {str(env.get(key) or '').strip().lower() for key in
                  ('PROXY_PI_SERVED_MODEL', 'SPARK_MODEL', 'SPARK_EXPECTED_MODEL',
                   'SWIFT_QWEN38_SPARK_MODEL')}
    configured.add(str(env.get('SWIFT_QWEN38_SPARK_MODEL') or 'swift-qwen3.8-27b-nvfp4').strip().lower())
    if not name:
        return False
    if name.startswith(('pi/', 'inkling-2-mini')) or name in configured:
        return True
    if name.startswith(('claude-', 'gpt-', 'agy/')):
        return False  # hosted builder ids are never served by the Spark; skip the 1s /v1/models probe
    urls = {env.get('SPARK_MODELS_URL') or 'http://192.168.68.114:18120/v1/models',
            env.get('INKLING_HEALTH_URL') or 'http://192.168.68.114:18120/v1/models'}
    swift = env.get('SWIFT_QWEN38_SPARK_BASE_URL')
    if swift:
        urls.add(swift.rstrip('/') + '/v1/models')
    return any(name in served_models(url) for url in urls)


def make_guard(name, lane_type, env, started=None, lane_age=0.0, head_fn=None, model=None, diff_fn=None, nudge_fn=None):
    """The Guard for this lane, or None when the lane is unguarded.

    `started` is the guard clock now (time.monotonic by default); `lane_age` is how
    long the lane already ran, so the wall deadline is lane_started + wall.
    `head_fn` returns the lane worktree HEAD sha, or '' when unknown."""
    scope = lane_scope(name, lane_type)
    if scope is None:
        return None
    started = time.monotonic() if started is None else float(started)
    silent_s, zero_turns = limits(env, model)
    patient_s = patient_limit(env, silent_s)
    if scope == 'builder':
        return Guard(silent_s=silent_s, zero_turns=zero_turns, patient_s=patient_s, started=started, head_fn=head_fn, scope=scope,
                     wall_s=wall_limit(env, lane_type) if lane_type == 'hd-builder' else None,
                     wall_origin=started - max(0.0, float(lane_age)), diff_fn=diff_fn,
                     nudge=((lambda reads: nudge_pi(name, env, reads)) if str(model or '').startswith('pi/') else nudge_fn)
                     if nudge_model(model, env) else None)
    return Guard(silent_s=silent_s, zero_turns=0, started=started, scope=scope, patient_s=patient_s,
                 wall_s=wall_limit(env, lane_type), wall_origin=started - max(0.0, float(lane_age)))


def git_commit(command):
    return bool(_GIT_COMMIT.search(command or ''))


def _result_text(block):
    content = block.get('content') if isinstance(block, dict) else None
    parts = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
    elif isinstance(content, dict):
        for key in ('error', 'text', 'message'):
            value = content.get(key)
            if isinstance(value, str):
                parts.append(value)
    return '\n'.join(parts)


def _result_failed(block):
    """True when the tool_result is an error flag or error text, not a success."""
    if not isinstance(block, dict):
        return True
    flag = block.get('is_error')
    if flag is True or (isinstance(flag, str) and flag.lower() == 'true'):
        return True
    return bool(_ERROR_TEXT.search(_result_text(block)))


def _result_counts(kind, block):
    """An edit counts on success. A commit result must also not be an error; the
    caller then confirms it against the worktree HEAD, never against output text."""
    return not _result_failed(block) and kind in ('edit', 'commit')


# Last lines of the effective agent definition for every watched (light, admission,
# triage, planner, QA, investigator) lane. Four lanes ended without a RESULT block
# in Tick 2 because the role guide the stub points to ends with other text.
RESULT_FOOTER = (
    'FINAL OUTPUT CONTRACT. These are the very last lines of your final reply, with nothing after them.\n'
    'Print this RESULT block once, as valid JSON, with no secrets or raw customer data:\n'
    'RESULT_BEGIN\n'
    '{"lane": %(lane)s, "type": %(type)s, "issue": <number or null>, "pr": <number or null>, '
    '"head": "<pushed 40-character lowercase SHA>", "verdict": "<DONE|BLOCKED|FAILED|HANDOFF>", '
    '"proof_links": ["<HTTPS report or CI URL>"], "next_stage": "<next stage or null>", '
    '"notes": "<one or two plain sentences>"}\n'
    'RESULT_END\n'
    'Then print exactly one final line starting with DONE:, BLOCKED: or HANDOFF: (a FAILED verdict ends with BLOCKED:). '
    'Write nothing after that line.'
)


def with_result_footer(body, name, lane_type):
    """The agent definition body with RESULT_FOOTER as its final lines, for watched lanes only."""
    if lane_scope(name, lane_type) != 'watched':
        return body
    footer = RESULT_FOOTER % {'lane': json.dumps(str(name)), 'type': json.dumps(str(lane_type))}
    return body.rstrip() + '\n\n' + footer


def nudge_pi(name, env, reads):
    """Append the pm-steer inbox format; the pi shim handles delivery."""
    slug = re.sub(r'[^A-Za-z0-9._-]', '_', name or 'pi-lane')
    if slug.startswith('.'):
        slug = '_' + slug
    root = Path(env.get('PROXY_PI_STATE_DIR') or Path.home() / '.claude/state/pi-lane')
    inbox = root / 'inbox'
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = (f'You have read {reads} files. Make the first edit now with an old_string copied verbatim '
            'from your latest Read (or a python/sed patch), or state the blocker and stop.')
    record = {'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'from': 'harness', 'text': text}
    line = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    fd = os.open(inbox / (slug + '.jsonl'), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


class Guard:
    def __init__(self, silent_s, zero_turns, started=None, wall_s=None, wall_origin=None, head_fn=None, scope='builder',
                 diff_fn=None, nudge=None, patient_s=None):
        self.silent_s = float(silent_s)
        # No-tool-call tolerance once edited or backgrounded; None keeps the old behaviour.
        self.patient_s = max(self.silent_s, float(patient_s)) if patient_s else self.silent_s
        self.background = False
        # 0 or None disables the zero-edit cap (watched lanes).
        self.zero_turns = int(zero_turns or 0)
        self.scope = scope
        # Default to the worker clock. Tests pass an explicit zero so they don't depend on it.
        if started is None:
            started = time.monotonic()
        self.last_tool_at = float(started)
        self.last_event_at = float(started)
        # Whole-lane wall clock: the deadline is wall_origin + wall_s, in the same clock as `now`.
        self.wall_s = float(wall_s) if wall_s else 0.0
        self.wall_origin = float(started if wall_origin is None else wall_origin)
        # A commit counts as progress only when the lane worktree HEAD moved. The
        # command text and its output are never evidence.
        self.head_fn = head_fn
        self.diff_fn = diff_fn
        self.nudge = nudge
        self.reads = 0
        self.last_head = self._head()
        self.inflight = 0
        self.edited = False
        # Edit/Write/commit calls waiting for their own tool_result. A call counts
        # only when that result succeeds. `n` is the tool_use ordinal so a result
        # with no id pairs only with the single still-open anonymous call.
        self.pending = []
        self.call_n = 0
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
        if kind in ('message_end', 'tool_execution_start', 'tool_execution_end', 'turn_end'):
            self._pi_event(event, float(now))
            return self.reason
        if kind == 'assistant':
            self._assistant(event, float(now))
        elif kind in ('user', 'result'):
            if kind == 'user':
                self._release_results(event, float(now))
            self._close()
        return self.reason

    def _pi_event(self, event, now):
        kind = event.get('type')
        message = event.get('message') or {}
        if kind == 'message_end' and isinstance(message, dict) and message.get('role') == 'assistant':
            self._begin(None)
        elif kind == 'tool_execution_start':
            self._tool({'name': event.get('toolName'), 'id': event.get('toolCallId'),
                        'input': event.get('args')}, now)
        elif kind == 'tool_execution_end':
            result = event.get('result') or {}
            self._release_results({'message': {'content': [{'type': 'tool_result',
                'tool_use_id': event.get('toolCallId'), 'is_error': event.get('isError', False),
                'content': result.get('content') if isinstance(result, dict) else result}]}}, now)
        elif kind == 'turn_end':
            self._close()

    def _head(self):
        if not self.head_fn:
            return ''
        try:
            return str(self.head_fn() or '').strip()
        except Exception:
            return ''

    def _commit_moved_head(self):
        head = self._head()
        if not head or head == self.last_head:
            return False
        self.last_head = head
        return True

    def wall_expired(self, now):
        return bool(self.wall_s) and float(now) - self.wall_origin >= self.wall_s

    def check_wall(self, now):
        """Set the wall-clock reason if the lane deadline passed. Used before a segment starts."""
        if not self.reason and self.wall_expired(now):
            self.reason = 'wall-clock'
        return self.reason

    def poll(self, now):
        """Time-based stop. The wall deadline holds even while a tool is still running;
        the silence clock does not run while a tool is in flight."""
        if self.reason:
            return self.reason
        if self.check_wall(now) or self.inflight:
            return self.reason
        now = float(now)
        idle = now - self.last_tool_at
        if idle >= self.silent_s:
            if now - self.last_event_at >= self.silent_s:
                # A dead stream is silent at the short timeout, edited or not.
                self.reason = 'silent'
            elif idle >= (self.patient_s if (self.edited or self.background) else self.silent_s):
                self.reason = 'no-tool-call'
        return self.reason

    def handoff_line(self, worktree):
        if self.reason == 'wall-clock':
            minutes = self.wall_s / 60
            return (f'HANDOFF: harness stop wall-clock after {self.turns} turns, lane wall cap {minutes:g} min '
                    f'(PROXY_GUARD_WALL_MIN) reached, WIP at {worktree}\n')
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
        # The result for this turn already arrived (feed applies it before close).
        # Anything still pending was not confirmed, so it must not arm a later turn.
        self.pending.clear()
        if self.closed == 12 and not self.edited and self.nudge:
            try:
                self.nudge(self.reads)
            except OSError:
                pass  # A failed nudge never changes the existing stop policy.
        if self.zero_turns and not self.edited and self.closed >= self.zero_turns and not self.reason:
            self.reason = 'zero-edit'

    def _tool(self, block, now):
        name = str(block.get('name') or '')
        if name.lower() == 'read':
            self.reads += 1
        self.last_tool_at = now
        self.inflight += 1
        self.call_n += 1
        args = block.get('input') if isinstance(block.get('input'), dict) else {}
        command = args.get('command') if isinstance(args.get('command'), str) else args.get('cmd')
        if name.lower() == 'monitor' or str(args.get('run_in_background')).lower() == 'true':
            self.background = True
        if name.lower() in EDIT_TOOLS:
            kind = 'edit'
        elif isinstance(command, str) and git_commit(command):
            kind = 'commit'
        elif name.lower() == 'bash' and self.diff_fn:
            kind = 'bash'
        else:
            return
        tool_id = block.get('id')
        if not isinstance(tool_id, str) or not tool_id:
            tool_id = None
        self.pending.append({'id': tool_id, 'kind': kind, 'n': self.call_n})

    def _take_pending(self, block, solo):
        """The tool_use this result belongs to, or None when it is not one we track."""
        tool_id = block.get('tool_use_id')
        if isinstance(tool_id, str) and tool_id:
            for index, spec in enumerate(self.pending):
                if spec['id'] == tool_id:
                    return self.pending.pop(index)
            return None
        # Fixtures omit ids. Pair only when this result is the only one and the
        # only unmatched call is the latest tool_use, so a Read result cannot
        # confirm an earlier Edit.
        if (
            solo
            and len(self.pending) == 1
            and self.pending[0]['id'] is None
            and self.pending[0]['n'] == self.call_n
        ):
            return self.pending.pop()
        return None

    def _release_results(self, event, now):
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        content = message.get('content')
        if not isinstance(content, list):
            return
        results = [block for block in content if isinstance(block, dict) and block.get('type') == 'tool_result']
        solo = len(results) == 1
        for block in results:
            spec = self._take_pending(block, solo)
            if spec and not _result_failed(block):
                if spec['kind'] == 'edit' or (spec['kind'] == 'commit' and self._commit_moved_head()):
                    self.edited = True
                elif spec['kind'] == 'bash':
                    try:
                        self.edited = bool(self.diff_fn()) or self.edited
                    except Exception:
                        pass
        if results:
            self.inflight = max(0, self.inflight - len(results))
            # An in-flight call does not count as silence. The clock starts
            # again when the tool returns, not when it was called.
            self.last_tool_at = now


def watch(path, guard, stop, on_fire, now=None, sleep=None, interval=1.0, on_event=None):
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
            if on_event:
                on_event(event)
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

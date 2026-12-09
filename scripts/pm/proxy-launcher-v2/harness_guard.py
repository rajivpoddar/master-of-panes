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
Live background tasks (Rajiv ts 1796432323.233969 "Why did they stall?"; root cause /tmp/pm-asks/inkling-stall-rootcause-1205.md):
a background Bash or Monitor that is still running counts as a tool in flight, so neither the silent nor the no-tool-call clock
runs while one is live. The stream says so itself: system `background_tasks_changed` carries the live list, `task_started`
(is_backgrounded) adds one and `task_notification` ends one; an `init` from a different CLI process (new session id or socket) clears the set; a repeat `init` from the same process, which
the CLI emits for every queued wake-up turn, does not (lane 13233e, 5 Dec). When a task ends the
clocks restart from that moment, and the CLI wakes the session with the task notification. The lane wall clock still bounds a
task that never ends.
Inkling lanes (model inkling-*) use the patient no-tool-call limit from the start: at 7-9 tok/s on an uncached 100k+ prompt one
legitimate turn can run past 720 s.
PROXY_ZERO_EDIT_TURNS   default 60 for any named-model lanes, 25 for unknown lanes, BUILDER lanes only. Fires when that many turns
have closed with no progress. Progress is a successful Edit or Write result, a git commit that moved the lane
worktree HEAD, a successful git push, or a remote box run (remote-box-run.sh, remote-browser-box.sh,
remote-test-box.sh run or redgreen) that executed, even when the run itself exited non-zero (a proof or CI-triage
lane runs boxes to find failures). A failed Edit, a commit command whose result is an error, a commit that did not
move HEAD (for example --dry-run), a push --dry-run, or a box call the tool or a hook refused does not count.
One turn is one assistant message id: the CLI splits thinking, text and tool_use for the same turn across lines.
Reads for the turn-12 steer are Read, Grep, Glob and read-only Bash (sed without -i, grep, cat, rg, head, tail, ls,
git log/show/diff and the like, no redirect, no command substitution): read_only_command().
hd-builder lanes only (Rajiv C0ALZJHGE49 ts 1796398693.674389): with no progress the guard steers at turn 12 (existing
nudge) and at turn 18 (warn), and at turn 25 writes the read-block marker (block_marker(job dir)). The lane PreToolUse hook
read_block_hook.py then denies Read, Grep, Glob and read-only Bash with "make your first Edit/Write or exit RESULT:
BLOCKED" until the first progress removes the marker. Edit, Write and any other Bash stay allowed. The zero-edit stop
above is unchanged.
PROXY_GUARD_WALL_MIN    default 60 minutes (120 for hd-builder and remote browser QA lane types
remote-qa-runner and hd-proof-qa). An explicit value always wins. Wall clock for the
whole lane, counted from the manifest lane_started_at, so continuations and
resumes share one clock. It fires even while a tool is still running.
Time the lane spends waiting in an RTB pool queue (ticket enqueue to grant or cancel) is not counted toward the wall cap (PM 5 Dec 2026:
lanes died waiting for a cx33 box and their successors re-queued). The credit is capped at one wall cap, so a lane can never live past
2x PROXY_GUARD_WALL_MIN. Unreadable ledgers credit nothing (the old behaviour).
"""
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

EDIT_TOOLS = frozenset({'edit', 'write'})
_GIT_COMMIT = re.compile(
    r'(?:^|&&|\|\||[;&|`(])\s*(?:[\w.]+=\S*\s+)*git\b'
    r'(?:\s+-C\s+\S+|\s+--git-dir=\S+|\s+-[A-Za-z](?:\s+\S+)?)*\s+commit\b'
)
_GIT_PUSH = re.compile(
    r'(?:^|&&|\|\||[;&|`(])\s*(?:[\w.]+=\S*\s+)*git\b'
    r'(?:\s+-C\s+\S+|\s+--git-dir=\S+|\s+-[A-Za-z](?:\s+\S+)?)*\s+push\b'
)
# A remote box run: the script is the command (after a path and an optional shell), or the documented $RTB variable.
_BOX_RUN = re.compile(
    r'(?:^|&&|\|\||[;&|`(])\s*(?:[\w.]+=\S*\s+)*(?:(?:bash|sh|zsh)\s+)?(?:'
    r'"?(?:\S*/)?"?(?:remote-box-run\.sh|remote-browser-box\.sh)\b'
    r'|"?(?:\S*/)?remote-test-box\.sh"?\s+(?:run|redgreen)\b'
    r'|"?\$\{?RTB\}?"?\s+(?:run|redgreen)\b)'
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


def inkling_model(model):
    """True for an Inkling-pool model id (inkling-*), also behind a pi/ prefix or a (effort) suffix."""
    name = re.split(r'[(\[]', str(model or '').strip().lower(), maxsplit=1)[0].strip()
    if name.startswith('pi/'):
        name = name[3:]
    return name.startswith('inkling-')


def limits(env, model=None):
    """(silent_seconds, zero_edit_turns). Unset or below 1 keeps the default;
    PROXY_ZERO_EDIT_TURNS overrides the model-class default."""
    return _num(env, 'PROXY_SILENT_TIMEOUT_S', 720), int(_num(env, 'PROXY_ZERO_EDIT_TURNS', zero_edit_default(model)))


LONG_WALL_TYPES = frozenset({'remote-qa-runner', 'hd-proof-qa', 'hd-builder'})


def wall_limit(env, lane_type=None):
    """Lane wall clock in seconds; 120 minutes for builders and remote browser QA, 60 otherwise."""
    return _num(env, 'PROXY_GUARD_WALL_MIN', 120 if lane_type in LONG_WALL_TYPES else 60) * 60


def lane_age_s(name, env, now_epoch=None):
    """Seconds since the wall budget started, retained across resumes and reset for escalated successors."""
    import datetime as dt
    import os
    from pathlib import Path
    root = Path(env.get('PROXY_AGENT_RUN_STATE_DIR') or os.environ.get('PROXY_AGENT_RUN_STATE_DIR')
                or Path.home() / '.local/state/proxy-agent-runs')
    candidates = []
    try:
        manifest = json.loads((root / str(name) / 'manifest.json').read_text())
        candidates.append(manifest.get('wall_started_at') or
                          (manifest.get('started_at') if manifest.get('predecessor') else None) or
                          manifest.get('lane_started_at'))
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


def resume_floor(name, env, age, wall, resumed):
    """Return effective (age, wall) with 15 minutes for a non-escalated resume."""
    if not resumed:
        return age, wall
    root = Path(env.get('PROXY_AGENT_RUN_STATE_DIR') or os.environ.get('PROXY_AGENT_RUN_STATE_DIR')
                or Path.home() / '.local/state/proxy-agent-runs')
    try:
        manifest = json.loads((root / str(name) / 'manifest.json').read_text())
        if manifest.get('predecessor') or int(manifest.get('escalations') or 0):
            return age, wall
    except (OSError, ValueError, AttributeError, TypeError):
        return age, wall
    wall = max(wall, 900.0)
    return min(age, wall - 900.0), wall


RTB_QUEUE_POOLS = ('pool-cx33', 'pool')
RTB_EVENT_TAIL_BYTES = 4 << 20
WALL_CREDIT_REFRESH_S = 15
# Wrap-up steer + box-execution credit (Rajiv ts 1796613311.763009).
WRAP_UP_LEAD_S = 600
WRAP_UP_FINAL_S = 180
WRAP_UP_MIN_WALL_S = 20 * 60
MAX_BOX_EXEC_CREDIT_S = 3600
WRAP_UP_TEXT = ('10 minutes left before wall-clock stop. Do NOT start a new remote box run. '
                'Push your current WIP, record any running box/job ID, and emit your structured '
                'RESULT_BEGIN ... RESULT_END + HANDOFF: now.')


def rtb_queue_wait_fn(lane, lane_age, env=None, root=None):
    """credit(now, full=False) -> seconds this lane spent waiting in the RTB pool queues since it started.

    A waiting lane owns a ticket in <pool>/queue/*.json (`at` = enqueue, `seen` = requester heartbeat). Tickets are read on every call and
    remembered per request id, so a ticket that later vanishes (cancelled or granted) keeps its observed wait. With full=True the tail of
    <pool>/events.jsonl is also read: each `grant` of this lane carries `wait_s`, which covers waits seen before this process started.
    Any unreadable file adds nothing."""
    env = os.environ if env is None else env
    base = Path(root or env.get('RTB_STATE') or Path.home() / '.cache/rtb-state')
    since = time.time() - max(0.0, float(lane_age))
    waits = {}
    intervals = {}

    def note(key, start, end):
        seconds = max(0.0, end - start)
        if seconds > waits.get(key, 0.0):
            waits[key] = seconds
            intervals[key] = (start, end)

    def credit(_now=None, full=False):
        now = time.time()
        for pool in RTB_QUEUE_POOLS:
            try:
                tickets = list((base / pool / 'queue').glob('*.json'))
            except OSError:
                tickets = []
            for path in tickets:
                try:
                    ticket = json.loads(path.read_text())
                    if ticket.get('owner') != lane:
                        continue
                    at = float(ticket['at'])
                    note(str(ticket.get('req') or f'{pool}:{path.stem}'), max(at, since), min(now, float(ticket.get('seen') or at)))
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
            if not full:
                continue
            try:
                with (base / pool / 'events.jsonl').open('rb') as handle:
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    handle.seek(max(0, size - RTB_EVENT_TAIL_BYTES))
                    lines = handle.read().splitlines()
            except OSError:
                continue
            for raw in lines:
                try:
                    event = json.loads(raw)
                    if event.get('ev') == 'grant' and event.get('owner') == lane and float(event['t']) >= since:
                        end = float(event['t'])
                        note(str(event.get('req') or f"{pool}:{event['t']}"), max(since, end - float(event['wait_s'])), end)
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
        return sum(max(0.0, seconds) for seconds in waits.values())

    credit.intervals = lambda: list(intervals.values())
    return credit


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
    default = 'http://127.0.0.1:18122/v1/models' if sys.platform.startswith('linux') else 'http://192.168.68.114:18120/v1/models'
    urls = {env.get('SPARK_MODELS_URL') or default, env.get('INKLING_HEALTH_URL') or default}
    swift = env.get('SWIFT_QWEN38_SPARK_BASE_URL')
    if swift:
        urls.add(swift.rstrip('/') + '/v1/models')
    return any(name in served_models(url) for url in urls)


def make_guard(name, lane_type, env, started=None, lane_age=0.0, head_fn=None, model=None, diff_fn=None, nudge_fn=None,
               warn_fn=None, block_fn=None, queue_wait_fn=None, wrapup_steer_fn=None, wrapup_block_fn=None):
    """The Guard for this lane, or None when the lane is unguarded.

    hd-builder lanes also get `warn_fn(text)` (the turn-18 steer, only where the turn-12 nudge exists) and
    `block_fn(on)` (write or remove the read-block marker at turn 25 with no progress).

    `started` is the guard clock now (time.monotonic by default); `lane_age` is how
    long the lane already ran, so the wall deadline is lane_started + wall.
    `head_fn` returns the lane worktree HEAD sha, or '' when unknown.
    `queue_wait_fn(now, full)` returns seconds spent waiting in the RTB queue; it is not counted toward the wall cap (see rtb_queue_wait_fn).
    `wrapup_steer_fn(text)` injects one stream-json steer at 10 min of remaining effective wall time (lanes with wall_s >= 20 min)."""
    scope = lane_scope(name, lane_type)
    if scope is None:
        return None
    started = time.monotonic() if started is None else float(started)
    silent_s, zero_turns = limits(env, model)
    patient_s = patient_limit(env, silent_s)
    patient_always = inkling_model(model)
    if scope == 'builder':
        nudging = nudge_model(model, env)
        strict = lane_type == 'hd-builder'
        return Guard(silent_s=silent_s, zero_turns=zero_turns, patient_s=patient_s, started=started, head_fn=head_fn, scope=scope,
                     wall_s=wall_limit(env, lane_type) if strict else None,
                     wall_origin=started - max(0.0, float(lane_age)), wall_credit_fn=queue_wait_fn, diff_fn=diff_fn,
                     nudge=((lambda reads: nudge_pi(name, env, reads)) if str(model or '').startswith('pi/') else nudge_fn)
                     if nudging else None,
                     strict=strict, warn=warn_fn if strict and nudging else None, block_fn=block_fn if strict else None,
                     patient_always=patient_always, wrapup_steer_fn=wrapup_steer_fn, wrapup_block_fn=wrapup_block_fn)
    return Guard(silent_s=silent_s, zero_turns=0, started=started, scope=scope, patient_s=patient_s,
                 wall_s=wall_limit(env, lane_type), wall_origin=started - max(0.0, float(lane_age)), wall_credit_fn=queue_wait_fn,
                 patient_always=patient_always, wrapup_steer_fn=wrapup_steer_fn, wrapup_block_fn=wrapup_block_fn)


def git_commit(command):
    return bool(_GIT_COMMIT.search(command or ''))


def git_push(command):
    """A git push that can publish work. A --dry-run publishes nothing."""
    command = command or ''
    return bool(_GIT_PUSH.search(command)) and not re.search(r'(?:^|\s)(?:--dry-run|-n)(?:\s|$)', command)


def box_run(command):
    return bool(_BOX_RUN.search(command or ''))


# Programs whose every use is a read. sed is read-only without -i (a sed w or e command is not detected); find
# is read-only without the actions below; git only for the subcommands in _GIT_READ.
_READ_PROGRAMS = frozenset({'cat', 'head', 'tail', 'ls', 'grep', 'egrep', 'fgrep', 'rg', 'wc', 'jq', 'echo', 'pwd', 'cd',
                            'true', 'sed', 'find', 'git'})
_GIT_READ = frozenset({'log', 'show', 'diff', 'status', 'blame', 'ls-files', 'ls-tree', 'grep', 'rev-parse', 'cat-file',
                       'merge-base', 'show-ref'})
_FIND_ACTIONS = frozenset({'-delete', '-exec', '-execdir', '-ok', '-okdir', '-fprint', '-fprint0', '-fls', '-fprintf'})
_GIT_GLOBAL_WITH_VALUE = frozenset({'-C', '-c', '--git-dir', '--work-tree', '--namespace'})


def _read_only_segment(tokens):
    while tokens and re.fullmatch(r'[A-Za-z_]\w*=.*', tokens[0]):
        tokens = tokens[1:]
    if not tokens:
        return False
    program, args = os.path.basename(tokens[0]), tokens[1:]
    if program not in _READ_PROGRAMS:
        return False
    if program == 'sed':
        return not any(re.fullmatch(r'-[A-Za-z]*i.*|--in-place.*', a) for a in args)
    if program == 'find':
        return not any(a in _FIND_ACTIONS for a in args)
    if program == 'git':
        while args and args[0].startswith('-'):
            args = args[2:] if args[0] in _GIT_GLOBAL_WITH_VALUE else args[1:]
        return bool(args) and args[0] in _GIT_READ and not any(a.startswith('--output') for a in args)
    return True


def read_only_command(command):
    """True only when every part of a Bash command is a read: sed (no -i), grep, rg, cat, head, tail, ls, wc, find,
    git log/show/diff/status and similar, joined by && || ; |. Any redirect other than 2>&1 or >/dev/null, a
    heredoc, a newline, a background &, a subshell or a command substitution makes it not read-only. A false answer
    is the safe one: it never blocks or counts a call."""
    if not isinstance(command, str) or not command.strip() or '\n' in command or '`' in command:
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    segments, current, i = [], [], 0
    while i < len(tokens):
        token = tokens[i]
        following = tokens[i + 1] if i + 1 < len(tokens) else ''
        if token in ('&&', '||', ';', '|'):
            segments.append(current)
            current = []
        elif token in ('>', '>>', '>&'):
            if not ((token == '>&' and (following.isdigit() or following == '-'))
                    or (token in ('>', '>>') and following == '/dev/null')):
                return False
            if current and current[-1].isdigit():
                current.pop()  # the 2 of 2>&1
            i += 1
        elif token and all(c in '();<>|&' for c in token):
            return False
        else:
            current.append(token)
        i += 1
    segments.append(current)
    return all(_read_only_segment(segment) for segment in segments)


def read_only_tool(name, args):
    """True for a read-only tool call: Read, Grep, Glob, or a Bash call that read_only_command accepts."""
    lowered = str(name or '').lower()
    if lowered in ('read', 'grep', 'glob'):
        return True
    return lowered == 'bash' and isinstance(args, dict) and read_only_command(args.get('command'))


# hd-builder lanes (Rajiv C0ALZJHGE49 ts 1796398693.674389): steer at turn 12 and 18, block reads at turn 25 with no progress.
WARN_TURN = 18
BLOCK_TURN = 25
BLOCK_MESSAGE = 'make your first Edit/Write or exit RESULT: BLOCKED'
BLOCK_MARKER = 'read-block'


def block_marker(job_dir):
    """The file whose presence makes the lane PreToolUse hook (read_block_hook.py) deny read-only tools."""
    return Path(job_dir) / BLOCK_MARKER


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


def _result_executed(block):
    """A remote box call counts as work done unless it never ran: a tool or hook refusal. A run that exited non-zero
    (the CLI prefixes "Exit code N") still counts, since failing tests are what a triage lane runs boxes to find."""
    return not _result_failed(block) or bool(re.match(r'\s*Exit code \d+', _result_text(block)))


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
    text = (f'You have read {reads} files. Make the first edit now with an old_string copied verbatim '
            'from your latest Read (or a python/sed patch), or state the blocker and stop.')
    steer_pi(name, env, text)


def steer_pi(name, env, text):
    """Append the pm-steer inbox format; the pi shim handles delivery."""
    slug = re.sub(r'[^A-Za-z0-9._-]', '_', name or 'pi-lane')
    if slug.startswith('.'):
        slug = '_' + slug
    root = Path(env.get('PROXY_PI_STATE_DIR') or Path.home() / '.claude/state/pi-lane')
    inbox = root / 'inbox'
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'from': 'harness', 'text': text}
    line = (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    fd = os.open(inbox / (slug + '.jsonl'), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


class Guard:
    def __init__(self, silent_s, zero_turns, started=None, wall_s=None, wall_origin=None, head_fn=None, scope='builder',
                 diff_fn=None, nudge=None, patient_s=None, strict=False, warn=None, block_fn=None, patient_always=False,
                 wall_credit_fn=None, wrapup_steer_fn=None, wrapup_block_fn=None):
        self.silent_s = float(silent_s)
        # No-tool-call tolerance once edited or backgrounded; None keeps the old behaviour.
        self.patient_s = max(self.silent_s, float(patient_s)) if patient_s else self.silent_s
        self.background = False
        # Inkling lanes take the patient no-tool-call limit from the first turn (slow uncached generation).
        self.patient_always = bool(patient_always)
        # Ids of background tasks the CLI reports as still running. A live one is a tool in flight.
        self.live_tasks = set()
        self.cli_ident = None  # (session_id, socket) of the CLI process whose init was last seen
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
        # RTB queue wait is not lane work: wall_credit_fn(now, full) -> seconds to leave out of the wall clock, capped at one wall cap.
        self.wall_credit_fn = wall_credit_fn
        self.credited_s = 0.0
        self._credit_at = None
        # Wrap-up steer: fires once, at WRAP_UP_LEAD_S of remaining effective wall time.
        self.wrapup_steer_fn = wrapup_steer_fn
        self._wrapup_fired = False
        self.wrapup_block_fn = wrapup_block_fn
        self._wrapup_level = 0
        # Box-execution credit: intervals of remote-box runs, deduped/merged below.
        self._box_starts = {}
        self._box_intervals = []
        # A commit counts as progress only when the lane worktree HEAD moved. The
        # command text and its output are never evidence.
        self.head_fn = head_fn
        self.diff_fn = diff_fn
        self.nudge = nudge
        # hd-builder only: a second steer at WARN_TURN and a read block at BLOCK_TURN while there is no progress.
        self.strict = bool(strict)
        self.warn = warn
        self.block_fn = block_fn
        self.blocked = False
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
        if kind == 'system':
            self._system(event, float(now))
            return self.reason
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

    def _system(self, event, now):
        """Track live background tasks from the CLI's own system events."""
        sub = event.get('subtype')
        if sub == 'init':
            # The CLI emits `init` at every command it starts, including the turn a queued task notification wakes in the
            # same process (lane 13233e: second init, same session_id and socket, two tasks still live). Only a different
            # CLI process (resumed segment) starts with no background tasks; the same one keeps its set.
            ident = (event.get('session_id'), event.get('messaging_socket_path'))
            if self.cli_ident is None or ident != self.cli_ident:
                self.live_tasks.clear()
            self.cli_ident = ident
        elif sub == 'background_tasks_changed':
            tasks = event.get('tasks')
            ids = {str(t.get('task_id')) for t in tasks if isinstance(t, dict) and t.get('task_id')} \
                if isinstance(tasks, list) else set()
            if self.live_tasks - ids:
                self.last_tool_at = now  # a task ended: restart the clocks, the CLI wakes the session
            self.live_tasks = ids
            if ids:
                self.background = True
        elif sub == 'task_started' and event.get('is_backgrounded') and event.get('task_id'):
            self.live_tasks.add(str(event['task_id']))
            self.background = True
        elif sub == 'task_notification' and event.get('task_id'):
            if str(event['task_id']) in self.live_tasks:
                self.live_tasks.discard(str(event['task_id']))
                self.last_tool_at = now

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

    def _box_execution_s(self, now, queue_intervals):
        """Credit box-call intervals less queue intervals, merging overlaps first."""
        intervals = [(start, end) for start, end in self._box_intervals]
        intervals.extend((start, now) for start in self._box_starts.values())
        merged = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        queue = []
        for start, end in sorted(queue_intervals):
            if queue and start <= queue[-1][1]:
                queue[-1][1] = max(queue[-1][1], end)
            else:
                queue.append([start, end])
        total = sum(max(0.0, end - start) for start, end in merged)
        overlap = sum(max(0.0, min(end, qe) - max(start, qs))
                      for start, end in merged for qs, qe in queue)
        return min(max(0.0, total - overlap), MAX_BOX_EXEC_CREDIT_S)

    def _refresh_credit(self, now, full):
        """Queue wait + active box execution to leave out of the wall clock, capped at one wall cap (hard ceiling: 2x the cap). Never raises."""
        if full or self._credit_at is None or not 0 <= now - self._credit_at < WALL_CREDIT_REFRESH_S:
            try:
                base = max(0.0, float(self.wall_credit_fn(now, full))) if self.wall_credit_fn else 0.0
                interval_fn = getattr(self.wall_credit_fn, 'intervals', None)
                if interval_fn:
                    offset = time.time() - time.monotonic()
                    queue = [(start - offset, end - offset) for start, end in interval_fn()]
                    box = self._box_execution_s(now, queue)
                else:
                    # An opaque credit source cannot establish non-overlap.
                    box = max(0.0, self._box_execution_s(now, []) - base)
                self.credited_s = min(base, self.wall_s) + box
                self._credit_at = now
            except Exception:
                pass  # preserve the last known credit
        return self.credited_s

    def wall_expired(self, now):
        if not self.wall_s:
            return False
        now = float(now)
        self._refresh_credit(now, False)  # watch tickets while they exist so a cancelled wait is still counted
        age = now - self.wall_origin
        if age < self.wall_s:
            return False
        return age - self._refresh_credit(now, True) >= self.wall_s

    def check_wall(self, now):
        """Set the wall-clock reason if the lane deadline passed. Used before a segment starts."""
        if not self.reason and self.wall_expired(now):
            self.reason = 'wall-clock'
        return self.reason

    def _maybe_wrapup_steer(self, now):
        """One wrap-up steer at WRAP_UP_LEAD_S of remaining effective wall time (after credits). Never raises."""
        fn = self.wrapup_steer_fn
        if not self.wall_s:
            return
        now = float(now)
        self._refresh_credit(now, False)
        remaining = self.wall_s - ((now - self.wall_origin) - self.credited_s)
        if remaining <= WRAP_UP_LEAD_S:
            self._refresh_credit(now, True)
            remaining = self.wall_s - ((now - self.wall_origin) - self.credited_s)
            if remaining <= WRAP_UP_LEAD_S:
                level = 2 if remaining <= WRAP_UP_FINAL_S else 1
                if self.wrapup_block_fn and level > self._wrapup_level:
                    try:
                        self.wrapup_block_fn(level)
                        self._wrapup_level = level
                    except OSError:
                        pass
                if fn is not None and not self._wrapup_fired and self.wall_s >= WRAP_UP_MIN_WALL_S:
                    try:
                        self._wrapup_fired = fn(WRAP_UP_TEXT) is not False
                    except Exception:
                        pass  # retry on the next poll; a missing stream must not stop the lane

    def poll(self, now):
        """Time-based stop. The wall deadline holds even while a tool is still running;
        the silence clock does not run while a tool or a background task is in flight."""
        if self.reason:
            return self.reason
        if self.check_wall(now):
            return self.reason
        self._maybe_wrapup_steer(now)
        if self.inflight or self.live_tasks:
            return self.reason
        now = float(now)
        idle = now - self.last_tool_at
        if idle >= self.silent_s:
            if now - self.last_event_at >= self.silent_s:
                # A dead stream is silent at the short timeout, edited or not.
                self.reason = 'silent'
            elif idle >= (self.patient_s if (self.edited or self.background or self.patient_always) else self.silent_s):
                self.reason = 'no-tool-call'
        return self.reason

    def handoff_line(self, worktree):
        if self.reason == 'wall-clock':
            minutes = self.wall_s / 60
            queue = f', {self.credited_s / 60:.0f} min of RTB queue wait not counted' if self.credited_s >= 60 else ''
            return (f'HANDOFF: harness stop wall-clock after {self.turns} turns, lane wall cap {minutes:g} min{queue} '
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
        if self.strict and not self.edited and not self.reason:
            if self.closed == WARN_TURN and self.warn:
                try:
                    self.warn(f'You have read {self.reads} files in {self.closed} turns with no Edit/Write or box run. At turn '
                              f'{BLOCK_TURN} read-only tools are blocked. Make your first Edit/Write now, or exit with RESULT: BLOCKED.')
                except OSError:
                    pass
            if self.closed >= BLOCK_TURN and not self.blocked:
                self._set_block(True)
        if self.zero_turns and not self.edited and self.closed >= self.zero_turns and not self.reason:
            self.reason = 'zero-edit'

    def _tool(self, block, now):
        name = str(block.get('name') or '')
        self.last_tool_at = now
        self.inflight += 1
        self.call_n += 1
        args = block.get('input') if isinstance(block.get('input'), dict) else {}
        command = args.get('command') if isinstance(args.get('command'), str) else args.get('cmd')
        if read_only_tool(name, {'command': command}):
            self.reads += 1
        if name.lower() == 'monitor' or str(args.get('run_in_background')).lower() == 'true':
            self.background = True
        # A remote box run spans the tool call and its result: track the interval for the wall-clock credit.
        is_box = isinstance(command, str) and box_run(command)
        is_box_wait = isinstance(command, str) and bool(re.search(r'(?:^|\s)(?:\S*/)?wait-terminal\.py(?:\s|$)', command))
        if is_box or is_box_wait:
            self._box_starts[self.call_n] = float(now)
        if name.lower() in EDIT_TOOLS:
            kind = 'edit'
        elif isinstance(command, str) and git_commit(command):
            kind = 'commit'
        elif isinstance(command, str) and git_push(command):
            kind = 'push'
        elif is_box:
            kind = 'boxrun'
        elif is_box_wait:
            kind = 'boxwait'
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

    def _progress(self):
        """Real work: disarms the zero-edit stop and lifts the read block."""
        self.edited = True
        if self.blocked:
            self._set_block(False)

    def _set_block(self, on):
        self.blocked = on
        if self.block_fn:
            try:
                self.block_fn(on)
            except OSError:
                pass  # A marker that cannot be written leaves reads allowed; the zero-edit stop still applies.

    def _release_results(self, event, now):
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        content = message.get('content')
        if not isinstance(content, list):
            return
        results = [block for block in content if isinstance(block, dict) and block.get('type') == 'tool_result']
        solo = len(results) == 1
        for block in results:
            spec = self._take_pending(block, solo)
            if not spec:
                continue
            if spec['kind'] in ('boxrun', 'boxwait'):
                if _result_executed(block):
                    start = self._box_starts.pop(spec['n'], None)
                    if start is not None:
                        self._box_intervals.append((start, float(now)))
                    if spec['kind'] == 'boxrun':
                        self._progress()
                else:
                    self._box_starts.pop(spec['n'], None)
            elif not _result_failed(block):
                if spec['kind'] in ('edit', 'push') or (spec['kind'] == 'commit' and self._commit_moved_head()):
                    self._progress()
                elif spec['kind'] == 'bash':
                    try:
                        if self.diff_fn():
                            self._progress()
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
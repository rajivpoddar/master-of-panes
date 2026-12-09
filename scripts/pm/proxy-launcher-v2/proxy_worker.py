#!/usr/bin/env python3
"""Static tmux worker. The job envelope carries data, not executable shell or credentials."""
from contextlib import ExitStack
import datetime as dt
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
from proxy_burn import Burn
from proxy_launcher import HOME, MIRROR, PM_REPO, PY, WORKTREES, atomic, helper, lock, number, steering_line
from proxy_pools import INK, pool_of, sizing
from proxy_settings import settings
import grok_meter
import harness_guard
import proxy_lane_leases
import proxy_last_run
import proxy_wt_reclaim

NO_CONTINUE = ('pm-lock-release', 'prod-', 'manual-lease-release', 'customer-artifact-investigator',
               'remote-qa-runner', 'pm-admission-reviewer', 'codex-', 'main-red-skip')
TERMINAL = re.compile(r'^\s*\**\s*(DONE|BLOCKED|HANDOFF)\s*:', re.I)
QUOTA = re.compile(r'(?im)(?:^\s*(?:api error:|error:|http(?: status)?[: ]|status(?:_code)?[=: ]|retrying[^\n]*?\b)\s*(402|429)\b|"status"\s*:\s*(402|429)\b)')
CONVEYOR = {'hd-planner', 'hd-builder', 'hd-proof-qa', 'hd-investigator'}
# Claude CLI --effort per pool (Rajiv C0ALZJHGE49 ts 1796365866.212129, 1796366135.656559: Spark max; lowered to high by Rajiv C0ALZJHGE49
# ts 1796398693.674389 via the PM): every pool sends high. Running lanes keep the effort they started with.
POOL_EFFORT = {'claude': 'high', 'ultra': 'high', 'spark': 'high'}
CONTRACT = SCRIPTS / 'proxy-worker-contract.txt'


def tail(path, size=65536, since=0):
    try:
        with Path(path).open('rb') as f:
            end = f.seek(0, os.SEEK_END)
            f.seek(min(end, max(since, end - size)))
            return f.read(size).decode(errors='replace')
    except OSError:
        return ''


def terminal_event(path):
    for line in reversed(tail(path).splitlines()):
        try:
            evt = json.loads(line)
        except ValueError:
            continue
        if isinstance(evt, dict) and evt.get('type') in ('result', 'error'):
            return evt
    return {}


def terminal_marker(out):
    lines = [line for line in tail(out).splitlines() if line.strip()]
    marker = TERMINAL.match(lines[-1]) if lines else None
    return marker[1].upper() if marker else ''


def builder_handoff(out, job, brief):
    """Only continue an explicit, unblocked builder handoff with no branch PR."""
    if job['type'] != 'hd-builder' or terminal_marker(out) != 'HANDOFF':
        return False
    text = tail(out)
    blocks = re.findall(r'(?ms)^RESULT_BEGIN\s*\n(.*?)\nRESULT_END\s*$', text)
    if len(blocks) != 1:
        return False
    try:
        result = json.loads(blocks[0])
    except (TypeError, ValueError):
        return False
    if not isinstance(result, dict) or result.get('verdict') != 'HANDOFF' or result.get('next_stage') not in {
            'implementation', 'rework', 'remote-proof', 'pm-code-review-not-yet-PR'}:
        return False
    if result.get('pr') not in (None, '', 0) or result.get('blocker'):
        return False
    # Be conservative: prose naming a blocker or PR is not an automatic retry.
    prose = text.replace(blocks[0], '') + ' ' + str(result.get('notes', ''))
    # Only exempt this exact negative phrase; affirmative blocker mentions still stop.
    prose = re.sub(r'(?i)\bno external blocker (?:was )?identified\b', '', prose)
    if re.search(r'(?i)\b(block(?:ed|er)|pull request|PR\s*#?\s*\d+)\b|/pull/\d+', prose):
        return False
    if not re.search(r'(?im)^\s*ISSUE\s*:\s*#?\d+\b', brief):
        return False
    try:
        branch = subprocess.run(['git', '-C', str(job['cwd']), 'branch', '--show-current'], capture_output=True,
                                text=True, timeout=10, check=True).stdout.strip()
        if not branch:
            return False
        prs = subprocess.run(['gh', 'pr', 'list', '--head', branch, '--state', 'all', '--json', 'number', '--limit', '100'],
                             cwd=job['cwd'], capture_output=True, text=True, timeout=30, check=True)
        return json.loads(prs.stdout) == []
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def quota_status(events, log, offset, cli_rc):
    event = terminal_event(events)
    if event.get('type') == 'result' and not event.get('is_error') and not str(event.get('subtype', '')).startswith('error') and not cli_rc:
        return 0, 0  # a successful terminal event supersedes earlier retried errors
    text = tail(log, since=offset)
    if event.get('type') == 'error' or event.get('is_error') or str(event.get('subtype', '')).startswith('error'):
        text += '\n' + json.dumps({key: event.get(key) for key in ('result', 'errors', 'message', 'error', 'status')})
        if re.search(r'"(?:type|code)"\s*:\s*"rate_limit_error"', text, re.I) and not QUOTA.search(text):
            return 429, 3600
    found = list(QUOTA.finditer(text))
    if not found:
        return 0, 0
    match = found[-1]
    reset = re.search(r'resets in\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?', text[match.end():], re.I)
    seconds = sum(int(n or 0) * scale for n, scale in zip(reset.groups(), (3600, 60, 1))) if reset else 0
    return int(match[1] or match[2]), min(seconds, 7 * 86400) or 3600


def client_env():
    """Read only the static client assignments, never execute a shell sourced in tmux."""
    result = {}
    for line in (HOME / '.config/cliproxyapi/client.env').read_text().splitlines():
        m = re.fullmatch(r'\s*(?:export\s+)?(CLIPROXY_BASE_URL|CLIPROXY_API_KEY)\s*=\s*(.*)', line)
        if m:
            values = shlex.split(m[2], comments=True)
            if len(values) == 1:
                result[m[1]] = values[0]
    if not result.get('CLIPROXY_API_KEY'):
        raise ValueError('cliproxy_key_unavailable')
    base = result.get('CLIPROXY_BASE_URL', 'http://127.0.0.1:8317')
    if not re.fullmatch(r'https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/?', base):
        raise ValueError('cliproxy_base_not_local')
    return base, result['CLIPROXY_API_KEY']


def by_env(job):
    env = {**os.environ, **job['env']}
    for key in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'CLAUDECODE'):
        env.pop(key, None)
    model = job['model']
    window, out = sizing(model)
    ink = model in (INK, 'pi/' + INK)
    spark_base = 'http://127.0.0.1:18122' if sys.platform.startswith('linux') else 'http://192.168.68.114:18120'
    base, key = (env.get('INKLING_BASE_URL', spark_base), 'local-only') if ink else client_env()
    env.update(ANTHROPIC_BASE_URL=base, ANTHROPIC_AUTH_TOKEN=key, PROXY_AGENT='1', PROXY_AGENT_RUN='1',
               PROXY_AGENT_TYPE=job['type'], PROXY_AGENT_NAME=job['name'], PROXY_AGENT_RUN_NAME=job['name'],
               PROXY_AGENT_RUN_TOKEN=job['token'], PROXY_LAUNCHER_V2='1', PROXY_AGENT_NOTICE_MODEL=model,
               CLAUDE_CODE_ATTRIBUTION_HEADER='0', CLAUDE_CODE_MAX_CONTEXT_TOKENS=str(window),
               CLAUDE_CODE_AUTO_COMPACT_WINDOW=str(min(window, 200000 if ink else 1000000)),
               CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(out))
    for role, nested in job['nested'].items():
        env['ANTHROPIC_DEFAULT_' + role + '_MODEL'] = model if ink else nested or 'burn-refused-' + role.lower()
    env.setdefault('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS', '0')
    if ink:
        env.update(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS='1', DISABLE_AUTOUPDATER='1',
                   PROXY_PI_BASE_URL=base)
    if job['type'].endswith('-reviewer') or job['type'] in {'hd-planner', 'hd-investigator', 'customer-artifact-investigator'}:
        env['BULK_READ_EXEMPT'] = '1'
    # Fetch credentials outside the optional write fence; never serialize them.
    # Shadow lanes never receive a token and never call gh (Rajiv ts 1796226949.863809).
    if env.get('PROXY_AGENT_SHADOW') == '1':
        for key in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN'):
            env.pop(key, None)
    elif not env.get('GH_TOKEN'):
        try:
            gh = subprocess.run(['gh', 'auth', 'token'], capture_output=True, text=True, timeout=10, env=env)
            if gh.returncode == 0:
                env['GH_TOKEN'] = gh.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    cwd = job.get('cwd') or ''
    if cwd:
        try:
            head = subprocess.run(['git', '-C', cwd, 'rev-parse', 'HEAD'], capture_output=True, text=True, timeout=10)
            sha = head.stdout.strip()
            if head.returncode == 0 and re.fullmatch(r'[0-9a-f]{40}', sha):
                env['PROXY_AGENT_LAUNCH_HEAD'] = sha
        except (OSError, subprocess.SubprocessError):
            pass
    if env.get('PROXY_AGENT_SHADOW') == '1':
        for key in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN'):
            env.pop(key, None)
    return env


def make_prompt(job, env, original, log):
    prompt = Path(job['dir']) / 'prompt.md'
    values = {'lane': job['name'], 'type': job['type']}
    contract = CONTRACT.read_text().replace('LANE_AND_TYPE', json.dumps(values)[:-1])
    with prompt.open('w', encoding='utf-8') as p:
        p.write(steering_line(job.get('pm_session', '')) + '\n\n' + Path(job['brief']).read_text() + '\n\n' + contract)
        if job['review_receipt']:
            if job['type'] == 'hd-proof-qa':
                p.write('\nFor a completed QA verdict, post exactly one PR comment starting with hd-proof-qa: <PASS|REVISE|BLOCK|FAIL> at <reviewed SHA>.')
            p.write('\nInclude the following line verbatim in the completed verdict receipt, not in carry-forwards, S153 dispositions, or setup errors:\n')
            p.write('REVIEW_ROUND_RECEIPT: ' + job['review_receipt'] + '\n')
        p.flush()
        subprocess.run([*PY, helper('proxy-handoff.py'), 'inject', '--brief', str(original), '--type', job['type'],
                        '--name', job['name']], stdout=p, stderr=log, stdin=subprocess.DEVNULL, env=env, timeout=15)
    return prompt


BWRAP = '/usr/bin/bwrap'


def check_bwrap_userns():
    """Probe as the launching user; AppArmor may deny user namespaces despite bwrap existing."""
    try:
        result = subprocess.run([BWRAP, '--ro-bind', '/', '/', '--', '/bin/true'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('native_write_fence_userns_unavailable') from None
    if result.returncode:
        raise ValueError('native_write_fence_userns_unavailable')


def bwrap_prefix(profile, binpath):
    """Linux twin of the sandbox-exec write fence: the same sandbox.sb subpaths stay writable, everything else is read-only.
    Fail closed: a profile with no writable subpath, or one naming '/', is refused rather than fenced to nothing."""
    roots = re.findall(r'\(allow file-write\* \(subpath ("(?:[^"\\]|\\.)*")\)\)', Path(profile).read_text())
    roots = sorted({json.loads(r) for r in roots})
    if not roots or '/' in roots:
        raise ValueError('unbounded_write_fence')
    out = [BWRAP, '--ro-bind', '/', '/', '--dev', '/dev', '--proc', '/proc', '--die-with-parent']
    for r in roots:
        if os.path.isdir(r):
            out += ['--bind', r, r]
    return [*out, '--', '/usr/bin/env', 'TMPDIR=/tmp', binpath]


def worker_cmd(job, env, brief, log):
    path, profile, skill_args = settings(job, env, brief, log)
    doc = Path(job['agent_doc']).read_text()
    parts = doc.split('---', 2) if doc.startswith('---\n') else []
    body = parts[2].strip() if len(parts) == 3 else doc
    # The effective definition, as loaded: light, admission and triage lanes end on the RESULT contract.
    body = harness_guard.with_result_footer(body, job['name'], job['type'])
    tools = re.search(r'^tools:[ \t]*(.+)$', parts[1], re.M) if len(parts) == 3 else None
    allowed = tools[1].strip('[]\" ') if tools else ''
    model = job['model']
    binpath = shutil.which('claude', path=env.get('PATH'))
    if model == 'pi/' + INK:
        binpath = helper('pi-lane/claude')
    elif pool_of(model) == 'agy':  # explicit agy/<id> pins only; the shim speaks claude's argv and stream-json (agy-lane/claude)
        binpath = helper('agy-lane/claude')
    if not binpath or not os.access(binpath, os.X_OK):
        raise ValueError('lane_runtime_missing')
    prefix = [binpath]
    if profile:
        if os.access('/usr/bin/sandbox-exec', os.X_OK):
            prefix = ['/usr/bin/sandbox-exec', '-f', str(profile), '/usr/bin/env', 'TMPDIR=/private/tmp', binpath]
        elif sys.platform.startswith('linux') and os.access(BWRAP, os.X_OK):
            check_bwrap_userns()
            prefix = bwrap_prefix(profile, binpath)
        else:
            raise ValueError('native_write_fence_unavailable')
    # No model id is derived from the brief. The same exact argv is reused for continuations.
    args = [*prefix, '-p', '--name', job['name'], '--model', job['model_arg'], '--max-turns', str(job['max_turns']),
            '--output-format', 'stream-json', '--verbose', '--dangerously-skip-permissions', '--setting-sources',
            'user' if job['pm_role'] else 'user,project', '--settings', str(path), '--append-system-prompt', body]
    if allowed.lower() not in ('', '*', 'all tools'):
        args += ['--allowedTools', allowed]
    # With no flag the CLI sends output_config.effort from the user's settings effortLevel (medium). A request-level value also
    # overrides the Spark server default (reasoning_effort max), so each pool names its own: spark, claude and ultra all high.
    effort = POOL_EFFORT.get(pool_of(model))
    if effort and model != 'pi/' + INK:
        args += ['--effort', effort]
    if model in (INK, 'pi/' + INK):
        args += ['--strict-mcp-config']
    plugin = HOME / '.claude/pm-skills-plugin'
    if job['pm_role'] and (plugin / 'skills').is_dir():
        args += ['--plugin-dir', str(plugin)]
    if model == 'pi/' + INK:
        args += ['--proxy-filesystem-fence', str(path)]
        if job['pm_role']:
            args2 = ['--repo-skills', str(PM_REPO / '.claude/skills')]
        else:
            args2 = []
        skill_path = Path(job['dir']) / 'skills.json'
        with skill_path.open('w') as f:
            subprocess.run([*PY, helper('proxy-skill-overrides.py'), '--skill-paths', *skill_args, *args2], check=True,
                           stdout=f, stderr=log, env=env, timeout=15)
        args += ['--proxy-skill-paths', str(skill_path)]
    return args


class Lane:
    KILL_WAIT_S = 8  # SIGTERM grace before a harness stop escalates to SIGKILL
    POLL_S = 0.1
    KILL_SETTLE_S = 2  # after SIGKILL, how long a group may take to disappear before a survivor is reported

    def __init__(self, job, jobfile):
        self.job, self.jobfile = job, jobfile
        self.out, self.jsonl, self.log = (Path(job[k]) for k in ('out', 'jsonl', 'log'))
        self.stopping = threading.Event()
        self._segment_forked = False
        self.stop_reason = ''
        self.stop_settled = False
        self.children = []
        self.owned_pgids = set()  # each child is its own session leader, so its pid is its process group id
        self.drain_lock = threading.Lock()
        self.survivors = []  # (pid, command) still alive in an owned group after the stop grace
        self.env = {**os.environ, **job['env']}
        self.harness = None
        self.harness_noted = False
        self.input_lock = threading.Lock()
        self.stream_input = None
        try:
            self.handoff_snapshot = proxy_last_run.snapshot(job['original_brief'], self.env)
        except (OSError, ValueError):
            self.handoff_snapshot = None  # footer must never prevent launch

    def steer(self, reads):
        text = (f'You have read {reads} files. Make the first edit now with an old_string copied verbatim '
                'from your latest Read (or a python/sed patch), or state the blocker and stop.')
        self.send_stream_input(text)

    def set_read_block(self, on):
        """Write or remove the hd-builder read-block marker that the lane's read_block_hook.py checks."""
        marker = harness_guard.block_marker(self.job['dir'])
        if on:
            marker.write_text(harness_guard.BLOCK_MESSAGE + '\n')
        else:
            marker.unlink(missing_ok=True)

    def set_wrapup_block(self, level):
        marker = Path(self.job['dir']) / 'wrapup-block'
        if level:
            marker.write_text(str(level) + '\n')
        else:
            marker.unlink(missing_ok=True)

    def send_stream_input(self, text):
        data = (json.dumps({'type': 'user', 'message': {'role': 'user', 'content': text}}) + '\n').encode()
        with self.input_lock:
            if self.stream_input is not None:
                self.stream_input.write(data)
                self.stream_input.flush()
                return True
            return False

    def close_stream_input(self, event):
        if event.get('type') == 'result':
            with self.input_lock:
                try:
                    if self.stream_input is not None:
                        self.stream_input.close()
                except OSError:
                    pass  # the child already closed its end; the lane must still finish
                finally:
                    self.stream_input = None

    def _owned(self):
        return self.owned_pgids | {child.pid for child in self.children}

    def _group_members(self, pgids):
        """(pid, pgid, command) of every live, non-zombie process in the given process groups."""
        if not pgids:
            return []
        try:
            done = subprocess.run(['ps', '-axo', 'pid=,pgid=,stat=,command='], capture_output=True, text=True, errors='replace', timeout=10,
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return [(pg, pg, '(process table unreadable)') for pg in sorted(pgids)]  # unproven means not clean
        found = []
        for row in done.stdout.splitlines():
            parts = row.split(None, 3)
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1]) in pgids and not parts[2].startswith('Z'):
                found.append((int(parts[0]), int(parts[1]), parts[3] if len(parts) > 3 else ''))
        return found

    def abort(self, why, sig):
        self.stop_reason = why
        self.stopping.set()
        # Only the process groups created by this worker belong to it. A group outlives its leader while
        # any tool in it runs, so signal every owned group, not just children that are still running.
        for pgid in tuple(self._owned()):
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                pass

    def drain_groups(self):
        """After abort's SIGTERM, wait for every owned group to empty, SIGKILL what is left, and record any survivor.
        A launcher that exits first on SIGTERM must not hide a tool in its group that still holds the box or worktree."""
        with self.drain_lock:
            owned = self._owned()
            deadline = time.monotonic() + self.KILL_WAIT_S
            members = self._group_members(owned)
            while members and time.monotonic() < deadline:
                time.sleep(self.POLL_S)
                members = self._group_members(owned)
            if members:
                for pgid in owned:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                settle = time.monotonic() + self.KILL_SETTLE_S
                while members and time.monotonic() < settle:
                    time.sleep(self.POLL_S)
                    members = self._group_members(owned)
            self.survivors = [(pid, cmd) for pid, _pgid, cmd in members]
            # An emptied group's id may be reused by an unrelated process: keep only groups that still have members.
            self.owned_pgids = {pgid for _pid, pgid, _cmd in members}
            self.children = [child for child in self.children if child.pid in self.owned_pgids]
            return self.survivors

    def disk_watch(self):
        every = number(self.env, 'PROXY_AGENT_DISK_WATCH_S', 60, lo=1)
        limit = number(self.env, 'PROXY_AGENT_DISK_LOW_KIB', 10 * 1024**2)
        while not self.stopping.wait(every):
            try:
                free = shutil.disk_usage('/').free // 1024
            except OSError:
                continue
            if free < limit:
                self.log.with_suffix(self.log.suffix + '.disk_low').write_text(f'disk_low free_kib={free} low_kib={limit:g}\n')
                self.abort('disk_low', signal.SIGTERM)
                self.drain_groups()
                return

    def log_line(self, log, text, mirror=None):
        line = f'[{dt.datetime.now(dt.timezone.utc).isoformat()}] {text}\n'
        for stream in (log,) if mirror is None else (log, mirror):
            stream.write(line)
            stream.flush()

    def log_usage(self, log, result, segment, mirror):
        usage = result.get('usage')
        fields = (*grok_meter.KEYS, 'cache_creation_input_tokens')
        observed = (isinstance(usage, dict) and any(key in usage for key in grok_meter.KEYS) and
                    all(type(usage.get(key, 0)) is int and usage.get(key, 0) >= 0 for key in fields))
        detail = ' '.join(f'{key}={usage.get(key, 0)}' for key in fields) if observed else 'unavailable'
        self.log_line(log, f'PROXY_AGENT_USAGE model={self.job["model"]} segment={segment} {detail}', mirror)

    def _watch_harness(self, events, done):
        def stop():
            return done.is_set() or self.stopping.is_set()

        def fire(_reason):
            # Empty stop_reason means this watcher is the one ending the lane.
            # finish() still emits the normal PROXY_STOP through proxy-agent-stop.sh.
            if not self.stop_reason:
                self.abort(self.harness.reason, signal.SIGTERM)
                # A tool in an owned group must not outlive the SIGTERM, even when the launcher exits first.
                self.drain_groups()

        harness_guard.watch(events, self.harness, stop, fire, on_event=self.close_stream_input)

    def _record_harness(self, log):
        guard = self.harness
        if guard is None or not guard.reason or self.harness_noted:
            return
        self.harness_noted = True
        line = guard.handoff_line(str(self.job.get('cwd', '')))
        if self.survivors:
            # Not a clean handoff: an owned process can still use the box or worktree.
            line = (f'BLOCKED: harness stop {guard.reason}; UNKNOWN custody, owned process still running: '
                    + self._survivor_text() + '\n')
        with self.out.open('a', encoding='utf-8') as handle:
            handle.write(line)
        self.log_line(log, 'HARNESS_STOP ' + line.strip())

    def _survivor_text(self):
        return '; '.join(f'pid={pid} cmd={cmd[:200]}' for pid, cmd in self.survivors)

    def lane_head(self):
        """HEAD of the lane worktree, or '' when it cannot be read (no repo, no commits yet)."""
        try:
            done = subprocess.run(['git', '-C', str(self.job.get('cwd', '')), 'rev-parse', 'HEAD'], capture_output=True,
                                  text=True, timeout=5, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return ''
        return done.stdout.strip() if done.returncode == 0 else ''

    def lane_tracked_diff(self):
        """Only tracked staged or unstaged differences in this lane's checkout count."""
        try:
            done = subprocess.run(['git', '-C', str(self.job.get('cwd', '')), 'diff', '--quiet', 'HEAD', '--'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 1

    def segment(self, argv, prompt, target, events, log):
        if self.stopping.is_set():
            return 143, 0
        # The lane wall clock spans every continuation and resume: stop before spending another segment.
        if self.harness is not None and self.harness.check_wall(time.monotonic()):
            self.stop_reason = self.harness.reason
            self.stopping.set()
            return 143, 0
        admitted = subprocess.run([*PY, str(SCRIPTS / 'proxy_launcher.py'), '--check-segment', str(self.jobfile)],
                                  env=self.env, stderr=log, stdin=subprocess.DEVNULL, timeout=20)
        if admitted.returncode or self.stopping.is_set():
            self.stop_reason = 'capacity-stop' if not self.stopping.is_set() else self.stop_reason
            return (75 if self.stop_reason == 'capacity-stop' else 143), 0
        # A killed worker can leave its detached children alive. Mark the fork
        # boundary before Popen, so the launcher never assumes their absence.
        handoff = self.jobfile.with_name('runtime-handoff')
        if not handoff.exists():
            handoff.touch()
            j = self.job
            subprocess.Popen([*PY, helper('proxy-run-state.py'), 'running', '--name', j['name'], '--token', j['token'],
                              '--wait-s', self.env.get('PROXY_AGENT_RUNNING_WAIT_S', '180')], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=log, env=self.env, start_new_session=True)
        self._segment_forked = True  # the fork boundary: runtime-handoff must exist iff a segment began
        done = threading.Event() if self.harness is not None else None
        try:
            with prompt.open('rb') as inputf:
                stream = bool(self.harness and (self.harness.nudge or self.harness.wrapup_steer_fn)
                              and not str(self.job['model']).startswith('pi/'))
                args = [*argv, '--input-format', 'stream-json'] if stream else argv
                first = subprocess.Popen(args, stdin=subprocess.PIPE if stream else inputf, stdout=subprocess.PIPE,
                                         stderr=log, env=self.env, start_new_session=True)
                self.children = [first]
                if stream:
                    with self.input_lock:
                        self.stream_input = first.stdin
                    self.send_stream_input(inputf.read().decode('utf-8'))
                if done is not None:
                    threading.Thread(target=self._watch_harness, args=(events, done), daemon=True).start()
                self.owned_pgids.add(first.pid)
                try:
                    snd = subprocess.Popen([*PY, '-u', helper('proxy-agent-stream.py'), str(target), str(events)],
                                           stdin=first.stdout, stderr=log, env=self.env, start_new_session=True)
                    self.children.append(snd)
                    self.owned_pgids.add(snd.pid)
                    if self.stopping.is_set():
                        self.abort(self.stop_reason, signal.SIGTERM)
                finally:
                    first.stdout.close()
                cli_rc, render_rc = first.wait(), snd.wait()
                if self.stopping.is_set():
                    self.drain_groups()  # launcher exit is not group exit; also waits out a watcher drain in progress
                else:
                    self.children.clear()
                    self.owned_pgids = {pgid for _pid, pgid, _cmd in self._group_members(self.owned_pgids)}
            return cli_rc or render_rc, cli_rc
        finally:
            if done is not None:
                done.set()
            self.close_stream_input({'type': 'result'})

    def rotate_or_cool(self, status, seconds, prior, log):
        j = self.job
        pool = pool_of(j['model'])
        meter = Burn(self.env)
        if status == 402 and pool == 'sarvam':
            meter.record_sarvam_usage(exhausted=True, seconds=seconds)
        elif status == 429 and pool == 'claude' and prior:
            # Attribute the 429 to the pin used by this segment, not a new
            # account another lane may already have selected. The next launch
            # uses the 5h-ranked switch path, not the legacy weekly-ranked one.
            meter.record_team_cooldown(prior, seconds)
        else:
            meter.record_cooldown('*' if pool in {'claude', 'ultra', 'grok', 'opencode', 'sarvam', 'agy'} else j['model'], pool, seconds)
        self.log_line(log, f'PROXY_AGENT_MODEL_EXHAUSTED model={j["model"]} status={status} seconds={seconds}')

    def run(self):
        j = self.job
        os.chdir(j['cwd'])
        self.env = by_env(j)
        if self.env.get('PROXY_AGENT_DISK_WATCH', '1') != '0':
            threading.Thread(target=self.disk_watch, daemon=True).start()
        with ExitStack() as stack:
            log = stack.enter_context(self.log.open('a', encoding='utf-8'))
            pool, mirror = pool_of(j['model']), None
            if pool == 'grok':
                meter_log = grok_meter.receipt_path(self.log, self.env, j['token'][:10])
                if meter_log != self.log:
                    meter_log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    mirror = stack.enter_context(meter_log.open('a', encoding='utf-8'))
            original = Path(j['original_brief'])
            refs = [re.search(r'^\s*' + k + r'\s*:\s*#?(\d+)\b', original.read_text(), re.I | re.M) for k in ('ISSUE', 'PR')]
            route = 'queue' if self.env.get('PROXY_LAUNCHER_QUEUE_REPLAY') == '1' else 'direct'
            self.log_line(log, f'LAUNCH name={j["name"]} ISSUE:{refs[0][1] if refs[0] else "UNKNOWN"} '
                          f'PR:{refs[1][1] if refs[1] else "UNKNOWN"} model_id={j["model"]} model_alias={j["model"]} '
                          f'MODE:{"pm" if j["pm_role"] else "dev"} route={route}', mirror)
            self.record_usage('launch')
            argv = worker_cmd(j, self.env, original.read_text(), log)
            prompt = make_prompt(j, self.env, original, log)
            started, sid = time.monotonic(), ''
            limit = int(number(self.env, 'PROXY_AGENT_MAX_CONTINUE', 6, hi=100))
            wall = number(self.env, 'PROXY_AGENT_MAX_WALL_S', 10800)
            continuation = Path(j['dir']) / 'continue.md'
            continuation.write_text('Continue the existing task. End with the required RESULT block and DONE:, BLOCKED:, or HANDOFF:.\n')
            # Builders: silent + zero-edit. Every other lane: silent + whole-lane wall clock (lane_started_at spans resumes).
            try:
                self.set_read_block(False)  # a resumed lane counts turns again from zero; a stale marker must not block it
                self.set_wrapup_block(0)
            except OSError:
                pass
            lane_age = harness_guard.lane_age_s(j['name'], self.env)
            lane_age, resume_wall = harness_guard.resume_floor(j['name'], self.env, lane_age,
                                                               harness_guard.wall_limit(self.env, j['type']), j.get('resume', False))
            self.harness = harness_guard.make_guard(j['name'], j['type'], self.env, lane_age=lane_age,
                                                    head_fn=self.lane_head, model=j['model'], diff_fn=self.lane_tracked_diff,
                                                    nudge_fn=self.steer, warn_fn=self.send_stream_input, block_fn=self.set_read_block,
                                                    queue_wait_fn=harness_guard.rtb_queue_wait_fn(j['name'], lane_age, self.env),
                                                    wrapup_block_fn=self.set_wrapup_block,
                                                    wrapup_steer_fn=(lambda text: harness_guard.steer_pi(j['name'], self.env, text))
                                                    if str(j['model']).startswith('pi/') else self.send_stream_input)
            if self.harness and self.harness.wall_s:
                self.harness.wall_s = resume_wall
            for idx in range(min(limit + 1, 6) if j['type'] == 'hd-builder' else limit + 1):
                segment_dir = Path(j['dir'])
                out, events = (self.out, self.jsonl) if not idx else (segment_dir / f'result-{idx}.md', segment_dir / f'events-{idx}.jsonl')
                extra = ['--resume', sid] if idx else []
                prior = tail(HOME / '.claude/state/proxy-claude-account-pin', 256) if pool == 'claude' else ''
                offset = self.log.stat().st_size
                rc, cli_rc = self.segment(argv + extra, continuation if idx else prompt, out, events, log)
                if rc == 75 and self.stop_reason == 'capacity-stop':
                    return rc
                status, seconds = quota_status(events, self.log, offset, cli_rc)
                if idx:
                    if out.is_file():
                        shutil.copyfile(out, self.out)
                    if events.is_file():
                        with events.open('rb') as src, self.jsonl.open('ab') as dst:
                            shutil.copyfileobj(src, dst)
                # After the continuation copy, so a later segment cannot overwrite the line.
                self._record_harness(log)
                if pool == 'sarvam' and status != 402:
                    # Fresh estimated credit must include this segment's flushed
                    # usage before spending again (including a continuation).
                    Burn(self.env).record_sarvam_usage()
                if pool == 'grok':
                    result = terminal_event(events)
                    self.log_usage(log, result, idx + 1, mirror)
                if status:
                    self.rotate_or_cool(status, seconds, prior, log)
                    return rc or 1
                if rc == 75 or self.stopping.is_set():
                    return 143 if self.stopping.is_set() else 75
                if pool != 'grok':
                    result = terminal_event(events)
                    self.log_usage(log, result, idx + 1, None)
                if ((rc and result.get('subtype') != 'error_max_turns') or j['type'].startswith(NO_CONTINUE) or
                        self.env.get('PROXY_AGENT_NO_CONTINUE') == '1' or time.monotonic() - started >= wall):
                    return rc
                handoff = False
                if terminal_marker(out):
                    if idx >= 5 or not builder_handoff(out, j, original.read_text()):
                        return rc
                    # Preserve the existing helper's deliberate safety stops even for structured handoffs.
                    try:
                        safety = runpy.run_path(helper('proxy-agent-result.py'))['SAFETY']
                        if safety.search(str(result.get('result', ''))):
                            return rc
                    except (OSError, KeyError):
                        return rc
                    handoff = True
                reply = subprocess.run([*PY, helper('proxy-agent-result.py'), str(events)], capture_output=True, text=True,
                                       env=self.env, timeout=10)
                sid, _, terminal = reply.stdout.strip().partition('\t')
                if (terminal != '0' and not handoff) or not sid:
                    return rc
                if handoff:
                    continuation.write_text('Continue to the PR; you are not done until a PR exists or you hit a named blocker. '
                                            'End with the required RESULT block and final marker.\n')
                self.log_line(log, f'PROXY_AGENT_CONTINUE n={idx + 1}')
            return rc

    def reclaim_plan(self):
        """The lane's own worktree, decided before the stop relay (which still reads it). Never raises, never blocks the stop."""
        j = self.job
        # A capacity stop is replayed with --resume on this same tree; PROXY_AGENT_KEEP_WORKTREE=1 is the manual escape hatch.
        if self.stop_reason == 'capacity-stop' or self.env.get('PROXY_AGENT_KEEP_WORKTREE') == '1':
            return None
        try:
            cwd = j.get('cwd') or ''
            common = proxy_wt_reclaim._git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            legacy = WORKTREES / '.source.git'
            mirror = legacy if common.returncode == 0 and common.stdout.strip() == str(legacy) else MIRROR
            return proxy_wt_reclaim.prepare(j['name'], cwd, root=WORKTREES, mirror=mirror)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print('PROXY_AGENT_WARN reason=worktree_reclaim_' + type(exc).__name__, file=sys.stderr)
            return None

    def reclaim_execute(self, plan):
        if plan is None:
            return
        try:
            line = plan.execute()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            line = 'WORKTREE_RETAINED reason=error_' + type(exc).__name__
        if line:
            with self.log.open('a', encoding='utf-8') as log:
                self.log_line(log, line)

    def release_leases(self):
        """Remote test-box leases this lane still owns, released before the stop relay; returns the PROXY_STOP note text."""
        if self.env.get('PROXY_AGENT_KEEP_LEASES') == '1':
            return ''
        try:
            return proxy_lane_leases.release(self.job['name'], rtb=self.env.get('PROXY_AGENT_RTB'), env=self.env,
                                             wait_s=number(self.env, 'PROXY_AGENT_LEASE_DOWN_WAIT_S', 150, lo=1),
                                             lane_live=lambda: proxy_wt_reclaim.lane_live(self.job['name'])).note()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print('PROXY_AGENT_WARN reason=lease_release_' + type(exc).__name__, file=sys.stderr)
            return ''

    def record_usage(self, event, rc=None):
        """Append this run's launch/exit row to the usage ledger (proxy-lane-usage.py: tokens, verdict, heads, predecessor).

        Observability only: a missing helper, an unwritable ledger or a slow scan is swallowed here and by the helper, so it can never
        change rc, the receipt or the stop relay. The helper gets a scrubbed env (no provider or GitHub tokens)."""
        try:
            command = [*PY, helper('proxy-lane-usage.py'), 'record', '--event', event, '--job', str(self.jobfile)]
            if rc is not None:
                command += ['--rc', str(rc), '--stop-reason', self.stop_reason]
            keep = ('HOME', 'PATH', 'LANG', 'PROXY_AGENT_RUN_STATE_DIR', 'PROXY_AGENT_LAUNCH_HEAD', 'PROXY_PREDECESSOR',
                    'PROXY_LANE_USAGE_LEDGER')
            subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env={k: v for k, v in self.env.items() if k in keep}, timeout=number(self.env, 'PROXY_LANE_USAGE_TIMEOUT_S', 20, lo=1, hi=60))
        except Exception:  # noqa: BLE001 - never let ledger trouble reach the lane
            pass

    def finish(self, rc):
        j = self.job
        env = {**self.env, 'PROXY_AGENT_RUN_TOKEN': j['token'], 'PROXY_AGENT_RUN_NAME': j['name'],
               'PROXY_AGENT_STOP_MODEL': j['model'], 'PROXY_AGENT_STOP_LOG': str(self.log), 'PROXY_AGENT_STOP_JSONL': str(self.jsonl),
               'PROXY_AGENT_STOP_TYPE': j['type'], 'PROXY_AGENT_STOP_BRIEF': j['original_brief'], 'PROXY_AGENT_STOP_REASON': self.stop_reason,
               'PROXY_AGENT_STOP_CWD': j.get('cwd') or ''}
        # A single opt-in worker's exit must not opt in the entire Ready Pool;
        # queued candidate rows carry their own launcher version in their intent.
        env.pop('PROXY_LAUNCHER_V2', None)
        if self._segment_forked:
            self.jobfile.with_name('runtime-handoff').touch()  # stop custody may also outlive the worker
        if self.survivors:
            # Clean custody only when no owned process remains. No stop settlement and no receipt: the launcher keeps
            # the name occupied as unknown custody and never removes the worktree under a live tool.
            text = self._survivor_text()
            print('PROXY_AGENT_UNKNOWN_CUSTODY lane=' + j['name'] + ' survivors=' + text, file=sys.stderr)
            with self.log.open('a', encoding='utf-8') as log:
                self.log_line(log, 'PROXY_AGENT_UNKNOWN_CUSTODY survivors=' + text)
            self.record_usage('exit', rc)
            return 2
        plan = self.reclaim_plan()
        try:
            proxy_last_run.write(self.handoff_snapshot, j, rc, self.stop_reason, plan)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print('PROXY_AGENT_WARN reason=last_run_' + type(exc).__name__, file=sys.stderr)
        note = ' '.join(n for n in (plan.note() if plan is not None else '', self.release_leases()) if n)
        if note:
            env['PROXY_AGENT_STOP_WT'] = note  # proxy-agent-stop.sh appends it to the PROXY_STOP line: worktree=..., lease_released=..., lease_left=...
        cmd = ['/bin/bash', helper('proxy-agent-stop.sh'), j['name'], str(rc), str(self.out), str(self.out) + '.delivery',
               helper('proxy-run-state.py')]
        try:
            subprocess.run(cmd, stdin=subprocess.DEVNULL, env=env, timeout=120, check=True)
            self.stop_settled = True
        except (OSError, subprocess.SubprocessError) as exc:
            print('PROXY_AGENT_WARN reason=stop_settlement_' + type(exc).__name__, file=sys.stderr)
            self.record_usage('exit', rc)
            return 2  # no receipt; ownership is uncertain and must not be replayed
        try:
            if j['type'] in CONVEYOR:
                subprocess.run([*PY, helper('proxy-agent-notify.py'), 'stop', '--type', j['type'], '--brief', j['original_brief'],
                                '--name', j['name'], '--model', j['model'], '--out', str(self.out), '--jsonl', str(self.jsonl), '--rc', str(rc)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, env=env, timeout=45)
            if env.get('PROXY_QUEUE_DRAIN', '1') != '0':
                scope = ['--v2-lane', j['name']] if self.stop_reason == 'capacity-stop' else ['--v2-only']
                # cwd=HOME: the detached drain must not keep the lane worktree (removed below) as its working directory.
                subprocess.Popen([*PY, str(SCRIPTS / 'proxy-queue-drain.py'), 'drain', '--trigger', 'stop', '--name', j['name'], *scope],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, start_new_session=True,
                                 cwd=str(HOME))
        except (OSError, subprocess.SubprocessError) as exc:
            print('PROXY_AGENT_WARN reason=stop_delivery_' + type(exc).__name__, file=sys.stderr)
        self.record_usage('exit', rc)  # worktree still present: the helper reads its upstream head
        self.reclaim_execute(plan)  # before the receipt: the launcher's own cleanup then finds nothing left to race
        atomic(Path(j['dir']) / 'receipt.json', {'rc': rc, 'marker': terminal_marker(self.out), 'reason': self.stop_reason})
        return rc


def close_dead_window_on_exit(env):
    """Ask tmux to close only this pane's unlinked, otherwise empty window after exit."""
    pane = env.get('TMUX_PANE', '')
    if not env.get('TMUX') or not re.fullmatch(r'%\d+', pane):
        return
    try:
        result = subprocess.run(['tmux', 'display-message', '-p', '-t', pane, '#{window_id}'],
                                capture_output=True, text=True, env=env, timeout=3, check=True)
        window = result.stdout.strip()
        if not re.fullmatch(r'@\d+', window):
            return
        # tmux evaluates this on its command queue after the pane has died. A
        # split, linked window, or index-zero window is deliberately left alone.
        condition = ('#{&&:#{==:#{window_id},' + window + '},'
                     '#{&&:#{pane_dead},#{&&:#{==:#{window_panes},1},#{&&:#{==:#{window_linked},0},#{!=:#{window_index},0}}}}}')
        command = f'if-shell -F -t {pane} {shlex.quote(condition)} {shlex.quote("kill-window -t " + window)}'
        subprocess.run(['tmux', 'set-hook', '-a', '-w', '-t', pane, 'pane-died', command],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=env, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        pass  # Hourly dead-window cleanup remains the backstop.


def main(jobfile):
    meta = jobfile.lstat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        return 2
    with lock(jobfile.with_name('worker.lock')):
        if jobfile.with_name('cancelled').exists():
            return 2
        lane = Lane(json.loads(jobfile.read_text()), jobfile)
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, lambda _sig, _frame: lane.abort('signal', signal.SIGTERM))
        rc = 2
        try:
            rc = lane.run()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print('PROXY_AGENT_FAILED reason=' + type(exc).__name__, file=sys.stderr)
            lane.abort('worker_failed', signal.SIGTERM)
        finally:
            lane.stopping.set()
        result = lane.finish(rc)
        if lane.stop_settled:
            close_dead_window_on_exit(lane.env)
        return result


if __name__ == '__main__':
    sys.exit(main(Path(sys.argv[1])))

#!/usr/bin/env python3
"""V2 entrypoint: admission, worktree ownership, and durable worker handoff."""
import argparse
import base64
from collections import Counter
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))  # -I excludes the script directory; add this trusted directory only.
from proxy_burn import Burn, sarvam_transcripts
from proxy_bans import restrictions
import grok_meter
from proxy_pools import INK, REVIEW_TYPES, Request, decide, identity, model_arg, nested_models, pool_of, resolve_pin, resolved_type, runner_of, sizing

HOME = Path.home()
INSTALLED = HOME / '.claude/scripts'
PM_REPO = HOME / 'Downloads/projects/heydonna-app'
WORKTREES = Path('/private/tmp/proxy-worktrees')
if os.environ.get('PROXY_AGENT_WORKTREES'):  # Linux: /srv/heydonna/worktrees or /tmp/proxy-worktrees; Mac default above is unchanged
    WORKTREES = Path(os.environ['PROXY_AGENT_WORKTREES'])
MIRROR = HOME / '.cache/proxy-agent/source.git'
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}')
PY = [sys.executable, '-I']


class Refusal(Exception):
    def __init__(self, rc, reason):
        self.rc, self.reason = rc, reason


def note(text):
    print('proxy-agent: ' + text, file=sys.stderr, flush=True)


PM_SESSION_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')


def pm_session_name(env, previous=''):
    """Name of the PM session that launched this lane, or '' when none can be proven.

    Sources in order: PROXY_AGENT_PM_SESSION (explicit), the live session registry entry whose sessionId is the
    launching shell's CLAUDE_CODE_SESSION_ID (skipped when that session is itself a lane under WORKTREES), the
    manifest value from an earlier run of this lane, then the one live interactive session whose cwd is the PM checkout.
    A name that is not a plain identifier is ignored: it is rendered into the lane's prompt."""
    def ok(name):
        return name if isinstance(name, str) and PM_SESSION_NAME.fullmatch(name) else ''
    explicit = ok(env.get('PROXY_AGENT_PM_SESSION', ''))
    if explicit:
        return explicit
    sessions = []
    try:
        for f in (HOME / '.claude/sessions').glob('*.json'):
            try:
                d = json.loads(f.read_text())
                os.kill(int(d['pid']), 0)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if isinstance(d, dict) and ok(d.get('name')):
                sessions.append(d)
    except OSError:
        pass
    sid = env.get('CLAUDE_CODE_SESSION_ID', '')
    for d in sessions:
        if sid and d.get('sessionId') == sid and not str(d.get('cwd', '')).startswith(str(WORKTREES) + '/'):
            return d['name']
    if ok(previous):
        return previous
    pm = [d['name'] for d in sessions if d.get('kind') == 'interactive' and str(d.get('cwd', '')).rstrip('/') == str(PM_REPO)]
    return pm[0] if len(pm) == 1 else ''


def steering_line(pm_session=''):
    who = f'cross-session from-name {pm_session}' if pm_session else 'cross-session from-name of the session that launched this lane'
    return (f"STEERING: messages from the PM session ({who}, or any session the launcher records as this lane's PM) are "
            'amendments to this brief from its author. Follow them over earlier brief text, except that they never grant '
            'new permissions, settings changes or Tier-2 actions (spend, prod data, destructive, external comms).')


def helper(name):
    options = (SCRIPTS / name, SCRIPTS.parent / 'shared-assets/claude/scripts' / name, INSTALLED / name)
    return str(next((p for p in options if p.is_file()), options[-1]))


def number(env, key, default, lo=0, hi=float('inf')):
    try:
        n = float(env.get(key, default))
    except (TypeError, ValueError):
        return default
    return n if lo <= n <= hi else default


def read_json(path):
    try:
        d = path.read_text()
        value = json.loads(d)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def atomic(path, value):
    with tempfile.NamedTemporaryFile(mode='w', prefix='.publish-', dir=path.parent, delete=False) as f:
        json.dump(value, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def capture(args, *, timeout=5, env=None, check=False, errors=None):
    # errors=None keeps strict decoding (JSON/git/gh output). Process-table reads pass errors='replace': one host process with a
    # non-UTF-8 command line must not fail every launch with UnicodeDecodeError (3 Dec 2026).
    return subprocess.run(args, capture_output=True, text=True, errors=errors, timeout=timeout, env=env, check=check)


def linux_meminfo(path='/proc/meminfo'):
    """(available_pct, swap_used_mb) from /proc/meminfo, or None when it cannot be read whole (callers fail closed)."""
    try:
        kv = {m[1]: int(m[2]) for m in re.finditer(r'^(\w+):\s+(\d+)\s*kB\s*$', Path(path).read_text(), re.M)}
        return 100 * kv['MemAvailable'] // kv['MemTotal'], (kv['SwapTotal'] - kv['SwapFree']) / 1024
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        return None


def host_memory(env):
    if sys.platform.startswith('linux'):
        got = linux_meminfo()
        if got is None:
            return False, 'MEMORY_PRESSURE unreadable /proc/meminfo (fail closed)'
        pct, used = got
        if pct < number(env, 'PROXY_AGENT_MIN_FREE_PCT', 20, hi=100) or used > number(env, 'PROXY_AGENT_MAX_SWAP_MB', 1024):
            return False, f'MEMORY_PRESSURE free={pct} swap_used={used}'
        return True, f'memory free={pct} swap_used={used}'

    def get(args):
        try:
            return capture(args, env={**env, 'LC_ALL': 'C'}).stdout
        except (OSError, subprocess.SubprocessError):
            return ''
    free = re.search(r'System-wide memory free percentage:\s*(\d+)%', get(['memory_pressure', '-Q']))
    swap = re.search(r'\bused\s*=\s*(\d+(?:\.\d+)?)([BKMGT])\b', get(['sysctl', '-n', 'vm.swapusage']))
    pct = int(free[1]) if free and int(free[1]) <= 100 else None
    used = float(swap[1]) * 1024 ** ('BKMGT'.index(swap[2]) - 2) if swap else None
    if pct is not None and pct < number(env, 'PROXY_AGENT_MIN_FREE_PCT', 20, hi=100) or (
            used is not None and used > number(env, 'PROXY_AGENT_MAX_SWAP_MB', 1024)):
        return False, f'MEMORY_PRESSURE free={pct} swap_used={used}'
    return True, f'memory free={pct} swap_used={used}'


def github_rate(env):
    """GitHub core-quota preflight (7 Dec 2026: the shared 5000/h token hit 0 and every gh lane stalled as a generic BLOCKED).
    `gh api rate_limit` is free (not counted). Below PROXY_AGENT_GH_MIN_REMAINING (default 300; 0 disables) the launch is refused rc 75
    like MEMORY_PRESSURE, so it queues instead of starting a lane that cannot call gh. Fail open: any probe problem allows the launch."""
    floor = number(env, 'PROXY_AGENT_GH_MIN_REMAINING', 300)
    if floor <= 0:
        return True, ''
    try:
        remaining, reset = capture(['gh', 'api', 'rate_limit', '--jq', r'.resources.core | "\(.remaining) \(.reset)"'], env=env, timeout=10).stdout.split()
        remaining, reset = int(remaining), int(reset)
    except (OSError, subprocess.SubprocessError, ValueError):
        return True, ''
    if remaining < floor:
        return False, f'GITHUB_RATE_LIMITED remaining={remaining} reset={reset}'
    return True, ''


def host_gate(env):
    try:
        kib = shutil.disk_usage('/').free // 1024
    except OSError:
        note('WARN reason=disk_free_unavailable')
    else:
        limit = number(env, 'PROXY_AGENT_DISK_MIN_FREE_KIB', 20 * 1024**2)
        if kib < limit:
            raise Refusal(75, f'disk_low free_kib={kib} min_kib={limit:g}')
    ok, detail = host_memory(env)
    if not ok:
        raise Refusal(75, detail)
    ok, detail = github_rate(env)
    if not ok:
        raise Refusal(75, detail)


SPARK_CAP_CEILING = 14


def spark_limit(env):
    env = dict(env)
    if not env.get('SPARK_PROXY_CAP'):
        try:
            for line in (HOME / '.claude/state/proxy-caps.env').read_text().splitlines():
                m = re.fullmatch(r'\s*(?:export\s+)?SPARK_PROXY_CAP\s*=\s*([0-9]+)\s*(?:#.*)?', line)
                if m:
                    env['SPARK_PROXY_CAP'] = m[1]
                    break
        except OSError:
            pass
    # Clamp, never default-on-overflow: number() answers the default for an out-of-range value, which silently turned the
    # operator's 14 into 10 (Rajiv C0ALZJHGE49 ts 1796366135.656559). 0 still disables Spark; unparsable still means 10.
    return int(min(number(env, 'SPARK_PROXY_CAP', 10), SPARK_CAP_CEILING))


def spark_health(env):
    checks = {}

    def served(model):
        ink = identity(model) in (INK, 'pi/' + INK)
        default = 'http://127.0.0.1:18122/v1/models' if sys.platform.startswith('linux') else 'http://192.168.68.114:18120/v1/models'
        url = (env.get('INKLING_HEALTH_URL') or default) if ink else (env.get('SPARK_MODELS_URL') or default)
        if url not in checks:
            try:
                with urllib.request.urlopen(url, timeout=1) as r:
                    checks[url] = {x['id'] for x in json.loads(r.read(256 * 1024))['data'] if isinstance(x, dict)}
            except (OSError, ValueError, KeyError, TypeError):
                checks[url] = set()
        want = env.get('PROXY_PI_SERVED_MODEL', INK) if model == 'pi/' + INK else model
        return want in checks[url]
    return served


# The Linux 18122 tunnel serves the model API, not the dashboard. An operator can
# supply a dashboard tunnel explicitly; do not guess its endpoint or probe the Mac LAN.
SPARK_DASHBOARD_WS = os.environ.get('SPARK_DASHBOARD_WS') or ('' if sys.platform.startswith('linux') else 'ws://192.168.68.114:3000/ws')


def spark_dashboard_url(env):
    return env.get('PROXY_SPARK_DASHBOARD_WS', env.get('SPARK_DASHBOARD_WS', SPARK_DASHBOARD_WS))


def spark_dashboard(env, now, *, timeout=7.0):
    """One dashboard frame, normalized like the cache; {} on any failure.

    The dashboard publishes on a polling interval (a live first frame took
    four seconds), so the read must allow a full tick plus connection overhead.
    Set PROXY_SPARK_DASHBOARD_WS to an empty string to disable the fallback.
    """
    url = spark_dashboard_url(env)
    m = re.fullmatch(r'ws://([^/:]+)(?::(\d+))?(/\S*)?', url or '')
    if not m:
        return {}
    host, port, path = m[1], int(m[2] or 80), m[3] or '/'
    deadline = time.monotonic() + timeout

    def left():
        n = deadline - time.monotonic()
        if n <= 0:
            raise TimeoutError
        return n
    try:
        with socket.create_connection((host, port), timeout=left()) as s:
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall((f'GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n'
                       f'Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n').encode())

            def take(n):
                buf = b''
                while len(buf) < n:
                    s.settimeout(left())
                    chunk = s.recv(n - len(buf))
                    if not chunk:
                        raise EOFError
                    buf += chunk
                return buf
            head = b''
            while b'\r\n\r\n' not in head:
                head += take(1)
                if len(head) > 8192:
                    return {}
            if not head.startswith(b'HTTP/1.1 101'):
                return {}
            message = b''
            while True:
                b0, b1 = take(2)
                size = b1 & 0x7f
                if size == 126:
                    size = int.from_bytes(take(2), 'big')
                elif size == 127:
                    size = int.from_bytes(take(8), 'big')
                if size > 1024 * 1024:
                    return {}
                data = take(size)  # servers never mask
                if b0 & 0xf in (0, 1, 2):
                    message += data
                    if b0 & 0x80:
                        break
            engine = json.loads(message)['engines'][0]
            metrics = engine['metrics']
            if engine['status']['type'] != 'Running' or type(metrics['warming_up']) is not bool:
                return {}
    except (OSError, EOFError, ValueError, KeyError, IndexError, TypeError):
        return {}
    return {'observed_at': now, **{key: metrics.get(key) for key in
            ('active_requests', 'queued_requests', 'per_request_tps', 'warming_up')}}


def _fresh_spark_counts(sample, now):
    observed = sample.get('observed_at')
    return (type(observed) in (int, float) and now - 30 <= observed <= now and
            all(type(sample.get(k)) is int and sample[k] >= 0 for k in ('active_requests', 'queued_requests')))


def spark_admit_stamp(env):
    return run_root(env) / 'spark-last-admit.json'


def _spark_gate(env, sample, now, *, continuation=False, last_admit=None):
    if not _fresh_spark_counts(sample, now):
        return lambda _: (False, 'spark_throughput_unavailable')
    if sample.get('warming_up') is True:
        return lambda _: (False, 'spark_warming')
    active, queued, tps = sample['active_requests'], sample['queued_requests'], sample.get('per_request_tps')
    if queued > 1:
        return lambda _: (False, 'spark_queue_backlog')
    if active == queued == 0:
        # A genuinely idle engine has no rate. Allow cold start but avoid admitting a burst against the same idle sample:
        # refuse only while the last Spark admission is younger than the window. An idle live lane (e.g. one waiting on a
        # box run) makes the engine read 0/0 indefinitely, so an unbounded refusal blocked every launch (5 Dec 2026).
        window = number(env, 'PROXY_SPARK_ADMIT_WINDOW_S', 60, lo=0, hi=3600)
        recent = type(last_admit) in (int, float) and 0 <= now - last_admit < window
        return lambda live: (False, 'spark_warming') if live and recent and not continuation else (True, 'spark_idle')
    floor = number(env, 'PROXY_SPARK_MIN_TPS', 8, lo=0.01)
    if type(tps) not in (int, float) or not floor < tps < float('inf'):
        return lambda _: (False, 'spark_throughput_low_or_unavailable')
    return lambda _: (True, 'spark_throughput_ok')


def spark_throughput(env, *, now=None, continuation=False):
    """Lazy Spark gate: a fresh (<=30s) cache snapshot, else one direct read.

    Nothing is read until a Spark candidate is actually considered, so a
    paused Spark (SPARK_PROXY_CAP=0) costs no network call.
    """
    gate = []

    def check(live):
        if not gate:
            t = time.time() if now is None else now
            path = Path(env.get('PROXY_SPARK_THROUGHPUT_CACHE') or HOME / '.claude/state/spark-throughput-v2.json')
            sample = read_json(path)
            if not _fresh_spark_counts(sample, t):
                if sys.platform.startswith('linux') and not spark_dashboard_url(env):
                    gate.append(lambda _: (False, 'spark_throughput_unavailable dashboard_endpoint_unset'))
                    return gate[0](live)
                sample = spark_dashboard(env, t)
            gate.append(_spark_gate(env, sample, t, continuation=continuation,
                                    last_admit=read_json(spark_admit_stamp(env)).get('at')))
        return gate[0](live)
    return check


def run_root(env):
    return Path(env.get('PROXY_AGENT_RUN_STATE_DIR') or HOME / '.local/state/proxy-agent-runs')


@contextmanager
def lock(path, *, nonblocking=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield


def pid_live(pid):
    try:
        if type(pid) is not int or pid < 2:
            return False
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def lane_window(name, env):
    """'window=.. pane=..' for a live tmux window of this lane, '' when there is none, None when tmux cannot be read."""
    try:
        windows = capture(['tmux', 'list-windows', '-a', '-F', '#{session_name}:#{window_index} #{pane_id} #{pane_dead} #{@proxy_name}|#{window_name}'],
                          timeout=5, env=env, check=True).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    label = 'px-' + name.removeprefix('proxy-')
    for line in windows:
        head, _, tail = line.partition('|')
        fields = head.split(' ', 3)
        if len(fields) < 3 or fields[2] != '0':
            continue
        tagged = fields[3] if len(fields) > 3 else ''
        if tagged == name or (not tagged and tail == label):
            return f'window={fields[0]} pane={fields[1]}'
    return ''


def worker_lock_held(job_dir):
    """True when this job's worker.lock is held, False when it is provably free, None when it cannot be probed.

    Never creates anything: a missing job dir or lock path proves nothing here, so only an existing dir with no lock file or a
    free lock is 'free'."""
    try:
        fd = os.open(job_dir / 'worker.lock', os.O_RDONLY)
    except FileNotFoundError:
        return False if job_dir.is_dir() else None
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)


def custody_disproved(name, value, env):
    """True only when an unconfirmed reservation provably has no worker: both pids dead, no tmux window, free worker.lock, no receipt.

    Anything unreadable, missing or unprobeable keeps the lane counted (never release what cannot be disproved)."""
    job_dir = value.get('job_dir')
    if type(job_dir) is not str or not job_dir.startswith('/'):
        return False
    job_dir = Path(job_dir)
    if any(pid_live(value.get(key)) for key in ('launcher_pid', 'worker_pid')):
        return False
    if lane_window(name, env) != '':  # a window, or tmux that could not be read
        return False
    if worker_lock_held(job_dir) is not False:
        return False
    try:
        if type(json.loads((job_dir / 'receipt.json').read_text()).get('rc')) is int:
            return False  # a finished worker: its own stop path owns the close-out
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        return False
    return True


def release_ghosts(ghosts, env):
    """Close each ghost through proxy-run-state.py finish (rc 143: the worker ran and died; NOT abandon, which is for a launcher
    that exited before its child started), then clear its reservation. The caller holds admission.lock."""
    root = run_root(env)
    for name, token, reservation in ghosts:
        try:
            result = subprocess.run([*PY, helper('proxy-run-state.py'), 'finish', '--name', name, '--token', token, '--rc', '143',
                                     '--reason', 'failed', '--result', 'RESULT UNAVAILABLE reason=ghost_reservation_released'],
                                    env={**os.environ, 'PROXY_AGENT_RUN_STATE_DIR': str(root)}, stdout=subprocess.DEVNULL, timeout=55)
            if result.returncode:
                note(f'WARN reason=ghost_release_failed lane={name} rc={result.returncode}')
                continue
            if read_json(reservation).get('token') == token:
                atomic(reservation, {})
            note(f'GHOST_RESERVATION_RELEASED lane={name} (no pid, tmux window or held worker.lock; finish rc=143)')
        except (OSError, subprocess.SubprocessError):
            note(f'WARN reason=ghost_release_failed lane={name}')


def lane_start_epoch(root, name, env):
    """Read this lane's own manifest; unknown starts count as in-window."""
    import datetime as dt
    candidates = []
    try:
        # started_at resets on resume; lane_started_at can predate a pool/model change.
        candidates.append(json.loads((root / str(name) / 'manifest.json').read_text()).get('started_at'))
    except (OSError, ValueError, AttributeError):
        pass
    for value in candidates:
        try:
            stamp = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except (TypeError, ValueError):
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=dt.timezone.utc)
        return stamp.timestamp()
    return None


def live_pools(env, *, exclude='', ps_text=None, grok_pending=None, grok_names=None, ghosts=None, starts=None):
    """Use the same ownership view for drain previews, launch and continuation.

    An unconfirmed reservation counts only while custody is provable; one whose custody is disproved is not counted and, when
    `ghosts` is a list, is appended there as (name, token, reservation path) for release_ghosts."""
    if ps_text is None:
        ps_text = capture(['ps', '-axww', '-o', 'pid=,command='], check=True, errors='replace').stdout
        if not ps_text.strip():
            raise OSError('empty process snapshot')
    lanes = {}
    pm = 0
    for line in ps_text.splitlines():
        if ' --name ' not in line or ' --model ' not in line:
            continue
        fields = dict(re.findall(r' --(name|model) (\S+)', line))
        if fields.get('name') and fields['name'] != exclude and fields.get('model'):
            pool = pool_of(fields['model'])
            if pool:
                lanes[fields['name']] = pool
    root = run_root(env) / '.v2-admission'
    unreadable = False
    try:
        reservations = list(root.iterdir())
    except FileNotFoundError:
        reservations = []
    except OSError:
        reservations, unreadable = [], True
    for path in reservations:
        name = path.stem
        if path.suffix != '.json' or name == exclude:
            continue
        try:
            value = json.loads(path.read_text())
            if not isinstance(value, dict):
                raise ValueError('invalid admission reservation')
            if name not in lanes and value.get('offer_until', 0) > time.time():
                pm += 1  # a bounded PM offer also consumes the burst estimate
            if value.get('pool') and (value.get('worker_unconfirmed') or any(
                    pid_live(value.get(key)) for key in ('launcher_pid', 'worker_pid'))):
                active = root.parent / name / 'active/token'
                if active.read_text().strip() == value.get('token'):
                    if (name not in lanes and value['pool'] != 'grok' and value.get('worker_unconfirmed')  # grok keeps its spend receipt
                            and custody_disproved(name, value, env)):
                        if ghosts is not None:
                            ghosts.append((name, value['token'], path))
                        continue
                    lanes.setdefault(name, value['pool'])
                    if grok_pending is not None and value['pool'] == 'grok' and value.get('grok_receipt'):
                        start, issue, log = value['grok_receipt']
                        grok_pending.append((start, name, issue, log))
        except FileNotFoundError:
            continue  # a completed or abandoned reservation can disappear during a preview
        except (OSError, ValueError, TypeError):
            unreadable = True
    if grok_names is not None:
        grok_names.update(name for name, pool in lanes.items() if pool == 'grok')
    if starts is not None:
        starts.extend((pool, lane_start_epoch(root.parent, name, env)) for name, pool in lanes.items())
        starts.extend(('pm', None) for _ in range(pm))  # offers have no proven start
    counts = Counter([*lanes.values(), *(['pm'] * pm)])
    if unreadable:
        counts['grok'] = -1  # an unknown reservation may own a Grok slot; other pools keep their prior behavior
    return counts


def evaluate(req, *, env, name='', ps_text=None, offer=True, health=None, rotate=False, continuation=False, release=False):
    pending, live_names, ghosts = [], set(), []
    starts = []
    live = live_pools(env, exclude=name, ps_text=ps_text, grok_pending=pending, grok_names=live_names, ghosts=ghosts, starts=starts)
    if release and ghosts:  # only a launch holding admission.lock releases; previews just stop counting the ghosts
        release_ghosts(ghosts, env)
    meter = Burn(env, grok_pending=pending, grok_names=live_names)
    lane_starts = {}
    for pool, ts in starts:
        lane_starts.setdefault(pool, []).append(ts)
    return decide(req, meter, live, health or spark_health(env), spark_limit(env),
                  (HOME / '.claude/state/proxy-no-codex').is_file(), offer=offer,
                  spark_throughput=spark_throughput(env, continuation=continuation), rotate_team=meter.rotate_team if rotate else None,
                  lane_starts=lane_starts)


def team_rotation_preview(env, *, name='', ps_text=None):
    live = live_pools(env, exclude=name, ps_text=ps_text)
    return Burn(env).team_rotation_preview(live.get('claude', 0))


def preempt(args, req, env, decision):
    """Free one slot for this launch by stopping the lowest-priority live lane STRICTLY lower than it (any priority may ask).

    The helper owns the choice and every safety step (custody, fence, relaunch obligation, WIP push, then SIGTERM). rc 0 = a
    slot is free; anything else (nothing strictly lower, custody held) leaves the launch queued, so equal priorities never thrash.
    """
    model, pool = decision.preempt
    command = [*PY, helper('proxy_preempt_adapter.py'), '--launch-name', args.name, '--model', model,
               '--pool-full', ','.join(decision.preempt_pools or (pool,)), '--for-priority', req.priority,
               '--wait', env.get('PROXY_PREEMPT_WAIT_S', '120')]
    override = env.get('PROXY_AGENT_CAP_OVERRIDE', '')
    if re.fullmatch(r'P0:\d+', override):
        command += ['--override', override]
    return subprocess.run(command, env={**env, 'PROXY_AGENT_PREEMPT': '1'}, timeout=200).returncode == 0


def review(args, action, *extra, completion=None, out=None):
    if args.role not in REVIEW_TYPES:
        return ''
    metadata = {'PROXY_REVIEW_CAP_COMPLETION': str(completion), 'PROXY_REVIEW_CAP_OUT': str(out)} if completion and out else {}
    result = subprocess.run([*PY, helper('proxy-review-cap.py'), action, args.role, str(args.original), *extra],
                            stdout=subprocess.PIPE, text=True, timeout=35,
                            env={**os.environ, **metadata, 'PROXY_REVIEW_CAP_CALLER': 'proxy-agent'})
    if result.stderr is not None:
        sys.stderr.write(result.stderr)
    if result.returncode or action == 'reserve' and not result.stdout.strip():
        raise Refusal(76, 'REVIEW_CAP_REFUSED_OR_UNAVAILABLE')
    return result.stdout.strip()


def release_unstarted_review(args, receipt, job_dir=None):
    """Give back the review round reserved at launch when the lane was refused before any segment started.

    A capacity refusal is not a used round. The worker touches `runtime-handoff` before it forks its first segment, so
    that file is the proof a segment began; once it exists (or the proof is unreadable) the round stays counted.
    Releases only this launch's exact token; best effort, never raises."""
    if not receipt:
        return
    try:
        if job_dir is not None and (Path(job_dir) / 'runtime-handoff').exists():
            return
        review(args, 'release', receipt)
        note(f'REVIEW_RESERVATION_RELEASED lane={args.name} reason=refused_before_segment')
    except (Refusal, OSError, subprocess.SubprocessError):
        note('WARN reason=review_release_failed')


def state(args, action, extra=(), *, check=True, capture_out=False):
    env = {**os.environ, 'PROXY_AGENT_NAME': args.name, 'PROXY_LAUNCHER_V2': '1',
           'PROXY_AGENT_LAUNCHER': str(SCRIPTS / 'proxy-agent-v2.sh')}
    if args.resume:
        env['PROXY_RESUME_ORIGINAL'] = str(args.original)
    else:
        env.pop('PROXY_RESUME_ORIGINAL', None)
    return subprocess.run([*PY, helper('proxy-run-state.py'), action, '--name', args.name, '--token', args.token, *extra],
                          env=env, stdout=subprocess.PIPE if capture_out else None, text=True, check=check, timeout=55)


def git(repo, *argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    return capture(['git', '-C', str(repo), *argv], timeout=120, env=env, check=True).stdout.strip()


def tmux_session(env):
    """new-window -t needs "<session>:" so a bare "0" is not read as window index 0 (in use)."""
    session = env.get('PROXY_AGENT_TMUX_SESSION', '0')
    return session if ':' in session else session + ':'


def requested_branch(brief):
    branches = re.findall(r'^BRANCH:\s*(\S+)\s*$', brief, re.MULTILINE)
    branches += re.findall(r'^PLAN:\s*\S+\s+on\s+(\S+)\s*$', brief, re.MULTILINE)
    prs = re.findall(r'^PR:\s*#(\d+)\s*$', brief, re.MULTILINE)
    for pr in prs:
        try:
            origin = git(PM_REPO, 'remote', 'get-url', 'origin')
            match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:)([^/]+/[^/]+?)(?:\.git)?', origin)
            if not match:
                raise Refusal(2, 'PR_RESOLUTION_FAILED #' + pr)
            result = capture(['gh', 'pr', 'view', pr, '--repo', match[1], '--json', 'headRefName', '--jq', '.headRefName'],
                             timeout=30, check=True)
            branches.append(result.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            raise Refusal(2, 'PR_RESOLUTION_FAILED #' + pr)
    if not branches:
        return None
    if len(set(branches)) != 1 or not branches[0]:
        raise Refusal(2, 'BRANCH_CONFLICT')
    return branches[0]


def branch_holder(branch, mirror=None):
    records = git(mirror or MIRROR, 'worktree', 'list', '--porcelain').split('\n\n')
    for record in records:
        lines = record.splitlines()
        if 'branch refs/heads/' + branch in lines:
            return Path(next(line[9:] for line in lines if line.startswith('worktree ')))
    return None


def release_missing_registration(path, branch, mirror=None):
    mirror = mirror or MIRROR
    records = git(mirror, 'worktree', 'list', '--porcelain').split('\n\n')
    if any('worktree ' + str(path) in record.splitlines() for record in records):
        release_dead_holder(path, branch, mirror, missing_only=True)


def release_dead_holder(holder, branch, mirror=None, *, missing_only=False):
    # Only our own named lane worktrees can be reclaimed. An ambiguous process
    # view, dirty checkout or unpushed commit is a lock, never a deletion.
    if holder.parent != WORKTREES or not NAME.fullmatch(holder.name) or holder.is_symlink():
        raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
    mirror = mirror or MIRROR
    try:
        processes = capture(['ps', '-axo', 'pid=,ppid=,command='], timeout=10, check=True, errors='replace').stdout
        rows = [line.split(None, 2) for line in processes.splitlines() if line.strip()]
        if len(rows) < 80 or any(len(row) != 3 or not row[0].isdigit() or not row[1].isdigit() for row in rows):
            raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
        parents = {int(pid): int(ppid) for pid, ppid, _ in rows}
        ancestors = set()
        pid = os.getpid()
        while pid != 1:
            if pid in ancestors or pid not in parents:
                raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
            ancestors.add(pid)
            pid = parents[pid]
        ancestors.add(1)
        if any(holder.name in command for pid, _, command in rows if int(pid) not in ancestors):
            raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
        if not os.path.lexists(holder):
            records = git(mirror, 'worktree', 'list', '--porcelain').split('\n\n')
            matches = [r.splitlines() for r in records if 'worktree ' + str(holder) in r.splitlines()]
            if len(matches) != 1 or 'locked initializing' not in matches[0]:
                raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
            heads = [line[5:] for line in matches[0] if line.startswith('HEAD ')]
            if len(heads) != 1:
                raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
            git(mirror, 'merge-base', '--is-ancestor', heads[0], 'refs/remotes/origin/' + branch)
            if os.path.lexists(holder):
                raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
            git(mirror, 'worktree', 'remove', '--force', '--force', str(holder))
        elif missing_only:
            raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
        else:
            if git(holder, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching'):
                raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))
            git(holder, 'merge-base', '--is-ancestor', 'HEAD', 'refs/remotes/origin/' + branch)
            git(mirror, 'worktree', 'remove', str(holder))
    except (OSError, subprocess.SubprocessError):
        raise Refusal(2, 'BRANCH_LOCKED ' + str(holder))


def refuse_pm_checkout(cwd):
    """No lane of any type runs inside the PM checkout: a lane there can switch the PM's branch under it (Rajiv D0AMF0XE6TS ts 1796218017.064269)."""
    try:
        path, pm = Path(cwd).resolve(), PM_REPO.resolve()
    except (OSError, RuntimeError):
        raise Refusal(2, 'LANE_CWD_UNVERIFIED ' + str(cwd))
    if path == pm or pm in path.parents:
        raise Refusal(2, f'LANE_CWD_IS_PM_CHECKOUT cwd={cwd}')


SHADOW_TOKEN_KEYS = ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN')
# An unset pushurl falls back to remote.origin.url. For a shadow clone that URL is the
# PM checkout, so a push would mutate it. This sentinel cannot resolve as a repository.
SHADOW_PUSHURL = 'no_push'


def write_gh_shim(directory):
    """A gh that refuses every call. Shadow lanes cannot reach GitHub through the real client."""
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o022:
        raise Refusal(2, 'untrusted_shadow_shim')
    shim = directory / 'gh'
    shim.write_text('#!/bin/sh\necho "gh blocked by PROXY_AGENT_SHADOW" >&2\nexit 99\n')
    shim.chmod(0o700)
    return directory


def shadow_disable_push(path):
    """Pin push at an unresolvable sentinel. Unset would fall back to the PM checkout URL."""
    set_url = capture(['git', '-C', str(path), 'config', '--local', '--replace-all', 'remote.origin.pushurl', SHADOW_PUSHURL], timeout=20)
    if set_url.returncode != 0:
        raise Refusal(2, 'shadow_push_url')
    got = capture(['git', '-C', str(path), 'config', '--local', '--get-all', 'remote.origin.pushurl'], timeout=20)
    values = [line.strip() for line in got.stdout.splitlines() if line.strip()]
    if got.returncode != 0 or values != [SHADOW_PUSHURL]:
        raise Refusal(2, 'shadow_push_url_remains')


def shadow_checkout_branch(src, path, branch):
    """Check the branch out while origin still fetches from src.

    git clone copies src's refs/heads only. A PR branch that exists in the PM checkout
    only as refs/remotes/origin/<branch> is fetched from that ref before push is disabled.
    """
    if capture(['git', 'check-ref-format', '--branch', branch], timeout=20).returncode != 0:
        raise Refusal(2, 'BRANCH_MISSING ' + branch)
    origin = capture(['git', '-C', str(path), 'remote', 'get-url', 'origin'], timeout=20)
    try:
        still_src = origin.returncode == 0 and Path(origin.stdout.strip()).resolve() == Path(src).resolve()
    except (OSError, RuntimeError):
        still_src = False
    if not still_src:
        raise Refusal(2, 'BRANCH_MISSING ' + branch)
    remote_ref = 'refs/remotes/origin/' + branch
    have = capture(['git', '-C', str(path), 'rev-parse', '--verify', '--quiet', remote_ref], timeout=20)
    if have.returncode != 0:
        fetched = capture(['git', '-C', str(path), 'fetch', '--no-tags', 'origin', remote_ref + ':' + remote_ref], timeout=120)
        if fetched.returncode != 0:
            raise Refusal(2, 'BRANCH_MISSING ' + branch)
    checked = capture(['git', '-C', str(path), 'checkout', '-B', branch, 'origin/' + branch], timeout=60)
    if checked.returncode != 0:
        raise Refusal(2, 'BRANCH_MISSING ' + branch)


def shadow_checkout(src, path, branch):
    """Standalone clone: not a linked worktree, no alternates, push pinned to a dead URL, no credential helper.

    Rajiv ts 1796226949.863809, CTO ts 1796225897.699429. PROXY_AGENT_SHADOW=1 must not be able to push.
    """
    cloned = capture(['git', 'clone', '--no-hardlinks', str(src), str(path)], timeout=180)
    if cloned.returncode != 0 or not (path / '.git').is_dir():
        raise Refusal(2, 'shadow_clone_failed')
    common = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    gitdir = git(path, 'rev-parse', '--path-format=absolute', '--git-dir')
    if common != gitdir or (path / '.git' / 'objects' / 'info' / 'alternates').exists():
        raise Refusal(2, 'shadow_not_standalone')
    # Resolve the branch first. Disabling push does not change the fetch URL, but the
    # remote-tracking ref has to be taken from src before anything else rewrites origin.
    if branch:
        shadow_checkout_branch(src, path, branch)
    shadow_disable_push(path)
    # An empty local helper disables inherited helpers. Unset would let the global helper run.
    if capture(['git', '-C', str(path), 'config', '--local', 'credential.helper', ''], timeout=20).returncode != 0:
        raise Refusal(2, 'shadow_credential_helper')
    shim = write_gh_shim(path.parent / ('.shadow-bin-' + path.name))
    (path.parent / (path.name + '.shadow-shim')).write_text(str(shim) + '\n')
    return path


def shadow_lane_env(env, cwd):
    """Env for a shadow lane: tokens removed, gh shim first on PATH."""
    sidecar = Path(cwd).parent / (Path(cwd).name + '.shadow-shim')
    try:
        shim = Path(sidecar.read_text().strip())
    except OSError:
        shim = write_gh_shim(Path(cwd).parent / ('.shadow-bin-' + Path(cwd).name))
    if not (shim / 'gh').is_file():
        shim = write_gh_shim(shim)
    clean = {k: v for k, v in env.items() if k not in SHADOW_TOKEN_KEYS}
    clean['PROXY_AGENT_SHADOW'] = '1'
    clean['PATH'] = str(shim) + os.pathsep + clean.get('PATH', '')
    return clean


def repair_missing_mirror_head():
    """Restore only a missing HEAD in an otherwise verified bare mirror, under .source.lock."""
    head = MIRROR / 'HEAD'
    if os.path.lexists(head):
        return
    config = MIRROR / 'config'
    if (MIRROR.is_symlink() or not MIRROR.is_dir() or MIRROR.stat().st_uid != os.getuid()
            or config.is_symlink() or not config.is_file()
            or any((MIRROR / d).is_symlink() or not (MIRROR / d).is_dir() for d in ('objects', 'refs'))):
        raise Refusal(2, 'unverified_worktree_mirror')
    bare = capture(['git', 'config', '--file', str(config), '--get', 'core.bare'], timeout=20)
    origin = capture(['git', 'config', '--file', str(config), '--get', 'remote.origin.url'], timeout=20)
    if (bare.returncode or bare.stdout.strip().lower() != 'true' or origin.returncode
            or origin.stdout.strip() != git(PM_REPO, 'remote', 'get-url', 'origin')):
        raise Refusal(2, 'unverified_worktree_mirror')
    try:
        fd = os.open(head, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return
    with os.fdopen(fd, 'w') as out:
        out.write('ref: refs/heads/master\n')
    note('MIRROR_HEAD_RESTORED')


def subprocess_diagnostic(exc):
    """Never log argv or output: either may contain credentials or private content."""
    command = exc.cmd if isinstance(exc.cmd, (list, tuple)) else []
    executable = os.path.basename(str(command[0])) if command else ''
    executable = executable if executable in ('git', 'gh', 'tmux') else 'other'
    stderr = exc.stderr if isinstance(exc.stderr, str) else ''
    category = 'not_git_repository' if 'not a git repository' in stderr.lower() else 'redacted'
    return f' command={executable} exit={exc.returncode} stderr={category}'


def cwd_for(args, req, env=None):
    if env is None:
        env = os.environ
    if args.resume:
        return args.cwd
    # Every lane, PM roles included, gets its own worktree; none is ever handed the PM checkout. A PM role keeps ignoring --cwd.
    src = (PM_REPO if req.pm_role else args.cwd or PM_REPO).resolve(strict=True)
    # An explicit cwd can refer to a registered worktree in the app repo, not
    # another checkout whose origin/main and settings we haven't vouched for.
    if not req.pm_role and git(src, 'rev-parse', '--path-format=absolute', '--git-common-dir') != git(PM_REPO, 'rev-parse', '--path-format=absolute', '--git-common-dir'):
        # V1 callers also pass the dedicated clone; use the canonical repo only
        # for that exact legacy path, never execute inside the mutable clone.
        legacy = {str((PM_REPO.parent / name).resolve()) for name in ('heydonna-app-proxy', 'heydonna-app-proxy2')}
        if str(src) not in legacy:
            raise Refusal(2, 'unverified_checkout_source')
        src = PM_REPO
    WORKTREES.mkdir(mode=0o700, exist_ok=True)
    if WORKTREES.is_symlink() or WORKTREES.stat().st_uid != os.getuid() or WORKTREES.stat().st_mode & 0o077:
        raise Refusal(2, 'untrusted_worktree_root')
    path = WORKTREES / args.name
    if path.exists() or path.is_symlink():
        raise Refusal(2, 'worktree_exists_use_resume')
    branch = None if req.pm_role else requested_branch(req.brief)  # a PM role starts detached at origin/main and fetches what it needs
    if env.get('PROXY_AGENT_SHADOW') == '1':
        return shadow_checkout(src, path, branch)
    # Share the old lock during migration; legacy lanes keep their existing Git state.
    with lock(WORKTREES / '.source.lock'):
        legacy = WORKTREES / '.source.git'
        origin = git(PM_REPO, 'remote', 'get-url', 'origin')
        if not os.path.lexists(MIRROR):
            MIRROR.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Build away from the destination, so interruption cannot publish a partial mirror.
            with tempfile.TemporaryDirectory(prefix='.source-migration-', dir=MIRROR.parent) as temp:
                candidate = Path(temp) / 'source.git'
                if legacy != MIRROR and os.path.lexists(legacy):
                    if legacy.is_symlink() or legacy.stat().st_uid != os.getuid() or git(legacy, 'remote', 'get-url', 'origin') != origin:
                        raise Refusal(2, 'unverified_worktree_mirror')
                    git(WORKTREES, 'clone', '--bare', '--no-hardlinks', str(legacy), str(candidate))
                    git(candidate, 'remote', 'set-url', 'origin', origin)
                else:
                    git(WORKTREES, 'init', '--bare', str(candidate))
                    git(candidate, 'remote', 'add', 'origin', origin)
                os.rename(candidate, MIRROR)
        repair_missing_mirror_head()
        if MIRROR.is_symlink() or MIRROR.stat().st_uid != os.getuid() or git(MIRROR, 'remote', 'get-url', 'origin') != git(PM_REPO, 'remote', 'get-url', 'origin'):
            raise Refusal(2, 'unverified_worktree_mirror')
        if branch:
            try:
                git(MIRROR, 'check-ref-format', '--branch', branch)
            except subprocess.SubprocessError:
                raise Refusal(2, 'BRANCH_MISSING ' + branch)
            remote_ref = 'refs/heads/' + branch
            remote = capture(['git', '-C', str(MIRROR), 'ls-remote', '--exit-code', '--heads', 'origin', remote_ref], timeout=120)
            if remote.returncode == 2:
                raise Refusal(2, 'BRANCH_MISSING ' + branch)
            if remote.returncode:
                raise Refusal(2, 'BRANCH_FETCH_FAILED ' + branch)
            try:
                git(MIRROR, 'fetch', '--no-tags', 'origin', '+' + remote_ref + ':refs/remotes/origin/' + branch)
            except subprocess.SubprocessError:
                raise Refusal(2, 'BRANCH_FETCH_FAILED ' + branch)
            # Legacy lanes retain branch custody; reclaim only under the existing
            # clean, pushed, no-live-process checks.
            if legacy != MIRROR and legacy.exists():
                if legacy.is_symlink() or legacy.stat().st_uid != os.getuid() or git(legacy, 'remote', 'get-url', 'origin') != origin:
                    raise Refusal(2, 'unverified_worktree_mirror')
                holder = branch_holder(branch, legacy)
                if holder:
                    release_dead_holder(holder, branch, legacy)
                old_ref = capture(['git', '-C', str(legacy), 'rev-parse', '--verify', '--quiet', remote_ref])
                if old_ref.returncode == 0:
                    try:
                        git(MIRROR, 'merge-base', '--is-ancestor', old_ref.stdout.strip(), 'refs/remotes/origin/' + branch)
                    except subprocess.SubprocessError:
                        raise Refusal(2, 'BRANCH_UNPUSHED ' + branch)
                elif old_ref.returncode != 1:
                    raise Refusal(2, 'BRANCH_FETCH_FAILED ' + branch)
            holder = branch_holder(branch)
            if holder:
                release_dead_holder(holder, branch)
            existing = capture(['git', '-C', str(MIRROR), 'show-ref', '--verify', '--quiet', remote_ref])
            if existing.returncode == 0:
                try:
                    git(MIRROR, 'merge-base', '--is-ancestor', remote_ref, 'refs/remotes/origin/' + branch)
                except subprocess.SubprocessError:
                    raise Refusal(2, 'BRANCH_UNPUSHED ' + branch)
            elif existing.returncode != 1:
                raise Refusal(2, 'BRANCH_FETCH_FAILED ' + branch)
            release_missing_registration(path, branch)
            git(MIRROR, 'branch', '-f', branch, 'refs/remotes/origin/' + branch)
            git(MIRROR, 'worktree', 'add', str(path), branch)
        else:
            git(MIRROR, 'fetch', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
            release_missing_registration(path, 'main')
            sha = git(MIRROR, 'rev-parse', '--verify', 'refs/remotes/origin/main^{commit}')
            git(MIRROR, 'worktree', 'add', '--detach', str(path), sha)
    return path


def cleanup(cwd, name):
    # An exited V2 worker already reclaimed its own tree (proxy_wt_reclaim); a missing tree is not a retained one.
    if cwd != WORKTREES / name or cwd.resolve() != cwd or not cwd.exists():
        return
    try:
        if git(cwd, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching'):
            return
        branch = git(cwd, 'branch', '--show-current')
        ref = 'refs/heads/' + (branch or 'main')
        remote = git(cwd, 'ls-remote', '--exit-code', 'origin', ref).split('\t', 1)[0]
        if remote != git(cwd, 'rev-parse', 'HEAD'):
            # A detached checkout is also eligible if main still contains it.
            if branch:
                return
            git(cwd, 'fetch', '--no-tags', 'origin', 'refs/heads/main:refs/remotes/origin/main')
            git(cwd, 'merge-base', '--is-ancestor', 'HEAD', 'refs/remotes/origin/main')
        if git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir') == str(MIRROR):
            git(MIRROR, 'worktree', 'remove', str(cwd))
    except (OSError, subprocess.SubprocessError):
        note(f'WORKTREE_RETAINED cwd={cwd}')


class ArgvError(ValueError):
    """Malformed launch argv, raised by the strict parser the queue drain uses."""


class LaunchParser(argparse.ArgumentParser):
    def __init__(self, *a, strict=False, **kw):
        super().__init__(*a, **kw)
        self.strict = strict

    def error(self, message):
        if self.strict:
            raise ArgvError(message)
        super().error(message)


PIN_REASONS = ('per_issue_ban', 'save_sync_continuation', 'spark_infra', 'explicit_rajiv_pin')
PIN_REFUSED_RC = 78


def pin_guard(args, req, env, health):
    """Refuse an explicit paid --model while Spark is healthy with free seats.

    Spark unhealthy or full keeps today's behavior; unpinned (auto) is unchanged.
    12b/qa reviewer launches whose model is fixed by policy are exempt (automatic, no refusal).
    """
    if args.model == 'auto':
        return
    model = resolve_pin(args.model)
    if not model:
        return  # malformed pin: behave as today (refused downstream by policy_reason)
    if pool_of(model) == 'spark':
        return  # Spark/Inkling pin is not paid
    if not health(INK):
        return  # Spark unhealthy: behave as today
    free = spark_limit(env) - live_pools(env, exclude=args.name).get('spark', 0)
    if free <= 0:
        return  # Spark full: behave as today
    reason = args.pin_reason
    if reason in PIN_REASONS and (reason != 'explicit_rajiv_pin' or args.pin_ts):
        args.pin_reason = reason
        return
    if req.role in REVIEW_TYPES:
        args.pin_reason = 'policy_reviewer_pin'  # automatic exemption, not a refusal
        return
    raise Refusal(PIN_REFUSED_RC,
                  f'PIN_REFUSED spark_free={free} model={model} need --pin-reason '
                  '{per_issue_ban|save_sync_continuation|spark_infra|explicit_rajiv_pin}')


def log_pin_reason(args, env):
    """Record the pin exemption into the queued launch.json (best effort)."""
    if not args.pin_reason:
        return
    path = run_root(env) / args.name / 'active' / 'launch.json'
    try:
        spec = read_json(path)
    except Exception:
        return
    if not isinstance(spec, dict):
        return
    spec['pin_reason'] = args.pin_reason
    if args.pin_reason == 'explicit_rajiv_pin' and args.pin_ts:
        spec['pin_ts'] = args.pin_ts
    try:
        atomic(path, spec)
    except OSError:
        pass


def launch_parser(strict=False):
    """The ONE launch grammar. allow_abbrev is off so it agrees with proxy_dispatch.option, which matches exact option names only."""
    p = LaunchParser(strict=strict, allow_abbrev=False)
    p.add_argument('role', nargs='?')
    p.add_argument('brief', nargs='?', type=Path)
    p.add_argument('--model', default='auto')
    p.add_argument('--rung', choices=[1, 2, 3], type=int, default=1)
    p.add_argument('--cwd', type=Path)
    p.add_argument('--out', type=Path)
    p.add_argument('--max-turns', type=int, default=100000)
    p.add_argument('--pm-role', action='store_true')
    p.add_argument('--resume')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--pin-reason', default='')
    p.add_argument('--pin-ts', default='')
    p.add_argument('--data-scope', help=argparse.SUPPRESS)
    p.add_argument('--qa-mode', help=argparse.SUPPRESS)
    p.add_argument('--check-segment', type=Path, help=argparse.SUPPRESS)
    return p


def parse_launch(argv):
    """Raw parse of launch argv (options may lead, trail or sit between role and brief). Raises ArgvError, never exits."""
    return launch_parser(strict=True).parse_intermixed_args(list(argv))


def shape_error(args):
    """Why a parsed launch is not a runnable request, else None. Shared by the launcher and the queue drain."""
    if args.check_segment:
        return None
    if args.resume and (args.cwd or args.pm_role or args.dry_run):
        return 'resume requires the original cwd; use the stored brief'
    if not args.resume and not (args.role and args.brief):
        return 'expected a role and brief, or --resume NAME --model MODEL'
    return None


def parse(argv, env):
    p = launch_parser()
    args = p.parse_intermixed_args(argv)
    args.dry_run |= env.get('PROXY_AGENT_DRY_RUN') == '1'
    if args.check_segment:
        return args
    args.name = args.resume or env.get('PROXY_AGENT_NAME') or f'proxy-{args.role}-{int(time.time())}-{os.getpid()}'
    if not NAME.fullmatch(args.name) or args.role and not NAME.fullmatch(args.role):
        p.error('invalid lane or role name')
    why = shape_error(args)
    if why:
        p.error(why)
    args.token = uuid.uuid4().hex
    args.original = args.brief
    return args


def hydrate(args, env):
    if args.resume:
        # Recheck ownership and pin after acquiring the lane lock; the shim's
        # earlier decision alone cannot protect against a changed manifest.
        from proxy_dispatch import route
        owner, _ = route(['--resume', args.name, '--model', args.model], env)
        if owner != 'v2':
            raise Refusal(2, 'resume_owned_by_v1')
        # Parse the legacy helper's quoted assignments without shell evaluation.
        data = dict(word.split('=', 1) for word in shlex.split(state(args, 'resume', capture_out=True).stdout))
        args.role, args.cwd, args.brief, args.original = data['TYPE'], Path(data['CWD']), Path(data['PROMPT_FILE']), Path(data['PROXY_RESUME_ORIGINAL'])
        args.pm_role = data['PM_ROLE'] == '1'
        refuse_pm_checkout(args.cwd)
        if args.cwd != WORKTREES / args.name:
            raise Refusal(2, 'legacy_resume_requires_v1')
    args.brief = args.brief.resolve(strict=True)
    args.original = args.original.resolve(strict=True)
    brief = args.original.read_text()
    args.role = resolved_type(args.role, brief)
    if args.pm_role:
        env['PROXY_AGENT_PM_ROLE'] = '1'
    try:
        issue, source = restrictions(brief, env) if args.model == 'auto' else (None, '')
    except ValueError as exc:
        raise Refusal(75, str(exc)) from exc
    if source:
        note(f'BAN_SKIP_SPARK issue={issue if issue is not None else "unknown"} source={source}')
    return Request(args.role, args.model, args.rung, brief, env, bool(args.resume), issue, source)


def agent_doc(role, cwd):
    options = [HOME / '.claude/agents' / f'{role}.md', cwd / '.claude/agents' / f'{role}.md', PM_REPO / '.claude/agents' / f'{role}.md']
    path = next((p for p in options if p.is_file()), None)
    if path is None:
        raise Refusal(2, 'agent_definition_missing')
    return path


def output_path(args, env):
    outdir = Path(env.get('PROXY_AGENT_OUT_DIR') or env.get('LUNA_OUT_DIR') or '/tmp/proxy-agent')
    return (args.out or outdir / f'{args.name}-{args.token[:10]}.md').absolute()


def choose(args, req, env, reservation, *, allow_preempt=True):
    health = spark_health(env)

    def admit(allow_offer):
        with nullcontext() if args.dry_run else lock(reservation.parent / 'admission.lock'):
            d = evaluate(req, env=env, name=args.name, offer=allow_offer, health=health, rotate=not args.dry_run, release=not args.dry_run)
            if not args.dry_run:
                if d.model:
                    pool = pool_of(d.model)
                    record = {'token': args.token, 'pool': pool, 'launcher_pid': os.getpid()}
                    if pool == 'grok':
                        log = grok_meter.receipt_path(output_path(args, env).with_suffix('.log'), env, args.token[:10])
                        record['grok_receipt'] = [time.time(), grok_meter.issue_of(req.brief), str(log.resolve())]
                    atomic(reservation, record)
                    if pool == 'spark':
                        atomic(spark_admit_stamp(env), {'at': time.time(), 'token': args.token})
                elif d.offer:
                    atomic(reservation, {'token': args.token, 'offer_until': time.time() + 300})
            return d
    d = admit(env.get('PROXY_LAUNCHER_QUEUE_REPLAY') != '1')
    if allow_preempt and d.preempt and not args.dry_run and env.get('PROXY_AGENT_PREEMPT', '1') != '0':
        with lock(reservation.parent / 'preempt.lock'):
            d = admit(False)
            if d.preempt and preempt(args, req, env, d):
                d = admit(False)
    return d


def stage_job(args, req, model, cwd, out, receipt, launch_env=None, job_dir=None):
    # Shadow launches pass the scrubbed env (shim PATH, no tokens). Every other launch keeps req.env.
    source = launch_env if launch_env is not None and launch_env.get('PROXY_AGENT_SHADOW') == '1' else req.env
    context = {k: v for k, v in source.items() if k in {'PATH', 'HOME', 'LANG', 'PROXY_AGENT_CAP_OVERRIDE',
               'PROXY_AGENT_RUN_STATE_DIR', 'PROXY_AGENT_STATE_DIR', 'PROXY_AGENT_DISK_WATCH', 'PROXY_AGENT_DISK_LOW_KIB',
               'PROXY_AGENT_DISK_WATCH_S', 'PROXY_AGENT_INKLING_FENCE', 'PROXY_AGENT_NO_CONTINUE', 'PROXY_AGENT_MAX_CONTINUE',
               'PROXY_AGENT_MAX_WALL_S', 'PROXY_ZERO_EDIT_TURNS', 'PROXY_SILENT_TIMEOUT_S', 'PROXY_PATIENT_NO_TOOL_S', 'PROXY_GUARD_WALL_MIN',
               'PROXY_AGENT_RUNNING_WAIT_S', 'INKLING_BASE_URL',
               'INKLING_HEALTH_URL', 'SPARK_MODELS_URL', 'SPARK_PROXY_CAP', 'PROXY_PI_BIN', 'PROXY_PI_SERVED_MODEL',
               'PROXY_SPARK_THROUGHPUT_CACHE', 'PROXY_SPARK_MIN_TPS', 'PROXY_BURN_V2_CACHE', 'PROXY_BURN_V2_COOLDOWNS',
               'GROK_LOG_DIR', 'GROK_WINDOW_START', 'GROK_WEEK_ALLOWANCE_TOKENS', 'GROK_PLAN', 'PROXY_LAUNCHER_QUEUE_REPLAY',
               'PROXY_LANE_STARTED_AT', 'PROXY_PREDECESSOR', 'PROXY_PREDECESSOR_OUT', 'PROXY_INHERITED_HEAD', 'PROXY_ESCALATIONS',
               'PROXY_AGENT_SHADOW'}}
    job_dir = job_dir or Path(tempfile.mkdtemp(prefix='proxy-agent-job.'))
    pm_session = pm_session_name(req.env, str(read_json(run_root(req.env) / args.name / 'manifest.json').get('pm_session') or ''))
    job = {'dir': str(job_dir), 'scripts': str(INSTALLED), 'name': args.name, 'type': args.role, 'cwd': str(cwd), 'pm_session': pm_session,
           'brief': str(args.brief), 'original_brief': str(args.original), 'out': str(out), 'log': str(out.with_suffix('.log')),
           'jsonl': str(out.with_suffix('.jsonl')), 'model': identity(model), 'model_arg': model_arg(model),
           'nested': nested_models(req, model), 'pm_role': req.pm_role, 'resume': bool(args.resume), 'max_turns': args.max_turns, 'token': args.token,
           'review_receipt': receipt, 'agent_doc': str(agent_doc(args.role, cwd)), 'env': context}
    atomic(job_dir / 'job.json', job)
    return job


def check_segment(path):
    job = read_json(path)
    env = {**os.environ, **job['env']}
    host_gate(env)
    brief = Path(job['original_brief']).read_text()
    req = Request(job['type'], job['model_arg'], 1, brief, env, True)
    reservation = run_root(env) / '.v2-admission' / (job['name'] + '.json')
    with lock(reservation.parent / 'admission.lock'):
        current = read_json(reservation)
        active = reservation.parent.parent / job['name'] / 'active/token'
        if current.get('token') != job['token'] or not active.is_file() or active.read_text().strip() != job['token']:
            raise Refusal(75, 'lost_reservation')
        d = evaluate(req, env=env, name=job['name'], offer=False, continuation=True)
        if not d.model:
            raise Refusal(75, 'continuation_capacity ' + str(d.reasons))
        atomic(reservation, {**current, 'worker_pid': os.getppid()})
    return 0


def await_worker(pane, job_dir, env):
    """Return a receipt, definitive pre-runtime exit, or uncertainty. Never kill a lane."""
    deadline = time.monotonic() + number(env, 'PROXY_AGENT_WORKER_WAIT_S', 11100, lo=0.1, hi=86400)
    while True:
        terminal = read_json(job_dir / 'receipt.json')
        if type(terminal.get('rc')) is int:
            return terminal, 'receipt'
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {}, 'worker_wait_deadline'
        try:
            listing = capture(['tmux', 'list-panes', '-a', '-F', '#{pane_id} #{pane_dead}'],
                              timeout=min(remaining, 3), env=env, check=True).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            return {}, 'worker_pane_unconfirmed'
        if pane + ' 0' not in listing:
            try:
                with lock(job_dir / 'worker.lock', nonblocking=True):
                    terminal = read_json(job_dir / 'receipt.json')
                    if type(terminal.get('rc')) is int:
                        return terminal, 'receipt'
                    if (job_dir / 'runtime-handoff').exists():
                        return {}, 'worker_runtime_unconfirmed'
                    # Fence a late start before the caller retires the run token.
                    (job_dir / 'cancelled').touch()
                    return {}, 'worker_exited_before_receipt'
            except BlockingIOError:
                return {}, 'worker_still_owns_job'
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))


LATE_OUTCOMES = {'worker_pane_unconfirmed', 'worker_wait_deadline', 'worker_still_owns_job',
                 'worker_runtime_unconfirmed', 'worker_handoff_unconfirmed'}


UNKNOWN_CUSTODY_RC = 76  # worker started but neither its receipt nor a live worker could be proven: do not replay


def worker_alive(job_dir, pane, env):
    """Evidence string only from THIS job's own worker, else ''. Never touches the lane.

    worker.lock lives in this job's private dir and the kernel drops the flock when its holder exits, so a held lock is a live
    worker of this job. A live pane alone is NOT evidence (the pane can be up before the worker reaches its lock), and neither is
    a recently-modified stream file (a worker that already exited leaves one behind): without the held lock the caller re-reads
    the terminal receipt and otherwise exits 76 with custody kept. `pane` is accepted for call-site compatibility only."""
    try:
        with lock(job_dir / 'worker.lock', nonblocking=True):
            pass  # nobody holds it: the worker is not running (or has not started yet)
    except BlockingIOError:
        return 'worker_lock_held'
    except OSError:
        pass
    return ''


def late_verdict(job_dir, pane, env):
    """('receipt', terminal) | ('alive', evidence) | ('unknown', '') for a worker whose outcome the wait could not settle.

    The worker writes receipt.json inside its worker.lock, so an unheld lock means any receipt is already on disk: reading the
    receipt after the lock probe closes the exit-between-reads race."""
    terminal = read_json(job_dir / 'receipt.json')
    if type(terminal.get('rc')) is int:
        return 'receipt', terminal
    evidence = worker_alive(job_dir, pane, env)
    if evidence:
        return 'alive', evidence
    terminal = read_json(job_dir / 'receipt.json')
    if type(terminal.get('rc')) is int:
        return 'receipt', terminal
    return 'unknown', ''


def lane_running(name, env):
    """Evidence string when a worker for this lane name is alive (tmux window, manifest pid or launcher/worker pid), else ''."""
    root = run_root(env)
    window = lane_window(name, env)
    if window:
        return window
    try:
        token = (root / name / 'active/token').read_text().strip()
    except OSError:
        return ''  # no live custody for this name: nothing to protect
    manifest = read_json(root / name / 'manifest.json')
    pid = manifest.get('pid')
    if manifest.get('token') == token and not manifest.get('finished_at') and pid_live(pid):
        try:
            if name in capture(['ps', '-p', str(pid), '-o', 'command='], timeout=5, env=env, errors='replace').stdout:
                return f'pid={pid}'
        except (OSError, subprocess.SubprocessError):
            pass
    admission = read_json(root / '.v2-admission' / (name + '.json'))
    if admission.get('token') == token:
        for key in ('worker_pid', 'launcher_pid'):
            if pid_live(admission.get(key)):
                return f'{key}={admission[key]}'
        # A worker we left behind with unproven custody keeps the name occupied until its receipt lands (or the run is abandoned).
        if admission.get('worker_unconfirmed') and admission.get('job_dir'):
            job_dir = Path(admission['job_dir'])
            if type(read_json(job_dir / 'receipt.json').get('rc')) is not int:
                return worker_alive(job_dir, '', env) or f'unknown_custody job={job_dir}'
    return ''


def reconcile_reservation(reservation, token, released, job_dir=None):
    """Record custody for a worker we are leaving behind; ride out a busy admission lock instead of giving up on it."""
    for attempt in range(20):
        try:
            with lock(reservation.parent / 'admission.lock', nonblocking=True):
                current = read_json(reservation)
                if current.get('token') == token:
                    atomic(reservation, {} if released else {**current, 'worker_unconfirmed': True,
                                                             **({'job_dir': str(job_dir)} if job_dir else {})})
            return True
        except BlockingIOError:
            time.sleep(0.25)
        except (OSError, subprocess.SubprocessError):
            break
    return False


def report_started(args, job_dir, evidence, why, **fields):
    note(f'PROXY_AGENT_STARTED lane={args.name} (pane confirmation late: {why}) evidence={evidence} job={job_dir} custody=retained')
    detail = ' '.join(f'{k}={v}' for k, v in fields.items())
    print(f'PROXY_AGENT_STARTED lane={args.name} pane_confirmation=late reason={why} evidence={evidence} job={job_dir} {detail}'.strip(), flush=True)


def start(args, req, argv, handoff):
    env = req.env
    reservation = run_root(env) / '.v2-admission' / (args.name + '.json')
    original = [f'--orig-arg={a}' for a in argv]
    pin_guard(args, req, env, spark_health(env))
    if not args.dry_run:
        state(args, 'queue', ['--type', req.role, '--brief', str(args.original), *original], check=False)
        log_pin_reason(args, env)
    host_gate(env)
    review(args, 'check')
    d = choose(args, req, env, reservation)
    if d.refused:
        raise Refusal(75, f'REFUSED model={req.model} reason={d.reasons[0][1]}')
    if d.offer:
        print(f'IN_PROCESS_AVAILABLE type={req.role} {d.offer}')
        return 73
    if not d.model:
        reasons = ' '.join(f'{m}:{r}' for m, r in d.reasons)
        prefix = 'grok_pace ' if any(r.startswith('grok_pace ') for _, r in d.reasons) else ''
        note('NO_CAPACITY ' + prefix + reasons)
        if d.preempt:
            note(f'PREEMPT_ELIGIBLE priority={req.priority} pools={",".join(d.preempt_pools)} (queued: no live lane strictly lower, or its custody is held)')
        if args.dry_run:
            print(f'QUEUED_AWAITING_OVERRIDE lane={args.name} obligation=preview')
            return 74
        queued = state(args, 'capacity-wait', ['--type', req.role, '--brief', str(args.original),
                       '--pools', ' '.join(dict.fromkeys(pool_of(m) for m, _ in d.reasons)), *original], check=False)
        return 74 if queued.returncode == 0 else 75
    model = d.model
    out = output_path(args, env)
    tier = ('LOW', 'MID', 'TOP')[req.tier] if req.model == 'auto' else 'RAW'
    note(f'tier={tier} model={model} runner={runner_of(model)} reason={getattr(d, "note", "") or "first_usable"} launch_model={model_arg(model)}')
    if d.reasons:  # why each earlier candidate was skipped, so "why this model" has evidence after a successful pick
        note('REJECTED_CANDIDATES ' + ' | '.join(f'{m}:{r}' for m, r in d.reasons))
    if pool_of(model) == 'sarvam' and out.resolve().parent != sarvam_transcripts(env):
        raise Refusal(75, 'sarvam_output_outside_metered_transcripts')
    if args.dry_run:
        note('DRY_RUN ' + json.dumps({'out': str(out), 'type': req.role, 'tier': tier, 'model': model, 'runner': runner_of(model),
             'nested': nested_models(req, model), 'pm_role': req.pm_role, 'cwd': str(WORKTREES / args.name),
             'steering': steering_line(pm_session_name(env, str(read_json(run_root(env) / args.name / 'manifest.json').get('pm_session') or '')))}))
        print(f'PROXY_AGENT_PATHS out={out} delivery={out}.delivery jsonl={out.with_suffix(".jsonl")}')
        return 0
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cwd = cwd_for(args, req, env)
    refuse_pm_checkout(cwd)
    if env.get('PROXY_AGENT_SHADOW') == '1':
        env = shadow_lane_env(env, cwd)
    # Reserve a real review round only after worktree/settings prerequisites can be found.
    agent_doc(args.role, cwd)
    host_gate(env)
    job_dir = Path(tempfile.mkdtemp(prefix='proxy-agent-job.'))
    receipt = review(args, 'reserve', completion=job_dir / 'receipt.json', out=out)
    try:
        job = stage_job(args, req, model, cwd, out, receipt, launch_env=env, job_dir=job_dir)
        rung = (3 if req.role == 'hd-builder' else 2) if req.tier == 2 else 1
        state(args, 'start', ['--type', req.role, '--brief', str(args.brief), '--cwd', str(cwd), '--out', str(out),
                              '--model', job['model'], '--model-arg', job['model_arg'], '--requested-model', req.model,
                              '--pm-role', str(int(req.pm_role)), '--rung', str(rung),
                              '--lane-started-at', env.get('PROXY_LANE_STARTED_AT', ''), '--predecessor', env.get('PROXY_PREDECESSOR', ''),
                              '--predecessor-out', env.get('PROXY_PREDECESSOR_OUT', ''), '--inherited-head', env.get('PROXY_INHERITED_HEAD', ''),
                              '--escalations', env.get('PROXY_ESCALATIONS', ''), '--pm-session', job['pm_session']])
    except Exception:
        release_unstarted_review(args, receipt)  # no worker pane exists yet, so no segment can have started
        raise
    if pool_of(model) == 'spark':
        note(f'metering model={model} pool=spark cost_usd=0.00')
    command = shlex.join([*PY, str(SCRIPTS / 'proxy_worker.py'), str(Path(job['dir']) / 'job.json')])
    label = 'px-' + args.name.removeprefix('proxy-')
    job_dir = Path(job['dir'])
    handoff.append(job_dir)  # tmux may create the pane even if its reply is lost
    pane = ''
    try:
        pane = capture(['tmux', 'new-window', '-d', '-P', '-F', '#{pane_id}', '-t', tmux_session(env),
                        '-n', label, '-c', str(cwd), command], env=env, check=True).stdout.strip()
        if not re.fullmatch(r'%\d+', pane):
            raise ValueError('pane_unavailable')
    except (OSError, ValueError, subprocess.SubprocessError):
        terminal, outcome = {}, 'worker_handoff_unconfirmed'
    else:
        try:
            capture(['tmux', 'set-option', '-w', '-t', pane, '@proxy_name', args.name], timeout=3, env=env)
        except (OSError, subprocess.SubprocessError):
            pass  # the label is observability only; the pane ID owns the wait
        terminal, outcome = await_worker(pane, job_dir, env)
    evidence = ''
    if not terminal and outcome in LATE_OUTCOMES:
        # Re-read the receipt before reporting any late outcome; STARTED needs positive evidence from this job's worker.
        kind, found = late_verdict(job_dir, pane, env)
        if kind == 'receipt':
            terminal = found
        elif kind == 'alive':
            evidence = found
    if not terminal:
        released = False
        if not evidence:
            try:
                if outcome == 'worker_exited_before_receipt':
                    released = state(args, 'abandon', ['--rc', '2'], check=False).returncode == 0
            except (OSError, subprocess.SubprocessError):
                note('WARN reason=worker_reconcile_incomplete')
        if not reconcile_reservation(reservation, args.token, released, None if released else job_dir):
            note('WARN reason=worker_reconcile_incomplete')
        if released:
            release_unstarted_review(args, receipt, job_dir)  # worker proven dead; kept if a segment ever started
        if evidence:
            # A worker that is running is a started lane, not a failed launch; a false failure invites a duplicate relaunch.
            report_started(args, job_dir, evidence, outcome, type=req.role, model=identity(model), out=out, log=job['log'])
            return 0
        note(f'{outcome} lane={args.name} job={job_dir} custody={"released" if released else "retained"}')
        if released:
            return 2
        note(f'PROXY_AGENT_UNKNOWN_CUSTODY lane={args.name} job={job_dir} (no receipt, no live worker proven; the name stays '
             'occupied until the receipt lands or the run is abandoned; do not relaunch)')
        return UNKNOWN_CUSTODY_RC
    rc = terminal['rc']
    if rc == 75 and terminal.get('reason') == 'capacity-stop':
        release_unstarted_review(args, receipt, job_dir)  # refused before the first segment: not a used review round
    if rc == 0 and terminal.get('marker') in {'DONE', 'HANDOFF'}:
        cleanup(cwd, args.name)
    print(f'PROXY_AGENT_DONE rc={rc} type={req.role} model={identity(model)} window={sizing(model)[0]} out={out} log={job["log"]}', flush=True)
    return rc


def main(argv=None):
    argv, env = list(sys.argv[1:] if argv is None else argv), dict(os.environ)
    args = parse(argv, env)
    owned, handoff, rc, reason = False, [], 2, ''
    try:
        if args.check_segment:
            return check_segment(args.check_segment)
        if not args.dry_run:
            running = lane_running(args.name, env)
            if running:  # refuse before touching custody: the live lane's state must stay untouched
                raise Refusal(75, f'ALREADY_RUNNING {running} lane={args.name}')
            state(args, 'acquire')
            owned = True
        req = hydrate(args, env)
        rc = start(args, req, argv, handoff)
    except Refusal as exc:
        rc, reason = exc.rc, exc.reason
        note(reason)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        kind, found = late_verdict(handoff[0], '', env) if handoff else ('none', '')
        if kind == 'receipt':
            rc = found['rc']
            note(f'PROXY_AGENT_TERMINAL rc={rc} lane={args.name} job={handoff[0]} (receipt found after {type(exc).__name__})')
        elif kind == 'alive':
            rc = 0
            report_started(args, handoff[0], found, type(exc).__name__)
        elif kind == 'unknown':
            rc = UNKNOWN_CUSTODY_RC
            reconcile_reservation(run_root(env) / '.v2-admission' / (args.name + '.json'), args.token, False, handoff[0])
            note(f'PROXY_AGENT_UNKNOWN_CUSTODY lane={args.name} job={handoff[0]} reason={type(exc).__name__} (no receipt, no live worker '
                 'proven; the name stays occupied until the receipt lands or the run is abandoned; do not relaunch)')
        else:
            detail = subprocess_diagnostic(exc) if isinstance(exc, subprocess.CalledProcessError) else ''
            note(f'PROXY_AGENT_FAILED reason={type(exc).__name__}{detail}')
    finally:
        if owned and not handoff:
            try:
                state(args, 'abandon', ['--rc', str(rc), '--disk-low', str(int(reason.startswith('disk_low'))),
                                        '--in-process', str(int(rc == 73))], check=False)
            except (OSError, subprocess.SubprocessError):
                note('WARN reason=run_state_abandon_failed')
    return rc


if __name__ == '__main__':
    sys.exit(main())

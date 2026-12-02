#!/usr/bin/env python3
"""P0 preemption for proxy-agent.sh: free ONE proxy slot for a P0 launch by stopping the lowest-priority live lane.

STATUS: the helper itself defaults ON (Rajiv C0ALZJHGE49 thread 1795437841.011459, ts 1795439359.022079: "drop the P0 override rule. preempt the
lowest priority agent and use that instead."); PROXY_AGENT_PREEMPT=0 switches it off. The LAUNCHER decides whether it calls the helper at all
(PROXY_AGENT_PREEMPT, see proxy-agent.sh; CTO ts 1795441848.817099 kept it default OFF until the stop path fenced new effects: this file).
A P0 no longer bypasses a pool cap or burn gate: when the
launcher finds the P0's pool at cap it calls this helper with --pool-full <pool>. rc 0 = a slot is free for the P0 (a victim exited, a dry
run found one, or the pool already had room); rc 3 = nothing preemptable; rc 4 = the victim did not exit. Any rc but 0 means the P0
is refused rc 75 and queued as a proxy_relaunch CAPACITY_WAIT row: it never falls to another pool or tier. The CTO's earlier custody
requirement (C0ALZJHGE49 thread 1795385404.941879, ts 1795385573.907659) is unchanged: custody is persisted and re-read before any signal.

Policy (Rajiv C0ALZJHGE49 thread 1795369444.132999, ts 1795372352.279289, 23 Nov: "for P0's, preempt the lowest priority proxy
agent"). Behaviour:

  * Not a P0 launch (no PROXY_AGENT_CAP_OVERRIDE=P0:<issue> and no brief first line `PRIORITY: P0`)  -> rc 0, `PREEMPT not_p0`.
  * The launch's pool is under its cap and the total cap is not reached                              -> rc 0, `PREEMPT not_needed`.
  * Otherwise rank the live registered lanes (the launch's pool when the pool is full, any pool when only the total cap is full).
    Priority comes from the brief's `PRIORITY: Pn` header, else the GitHub P0..P3 label of the issue/PR the run registry row
    carries. The numerically HIGHEST rank is preempted first, ties go to the youngest lane. Never preemptible: another P0, an
    unknown priority, pm-admission-reviewer / 12b lanes, the launcher itself, a lane already being stopped, a lane with no pid.
  * CUSTODY (this is the gate; log heuristics are not consulted). Before any signal the target's CURRENT custody is read from the
    real lease tooling (rtb-pool-lease.py `list`, `queue`, `pending` over every pool ledger, plus its eph records) and from the
    live process table. A victim is refused when any non-free box lease, queue ticket, unresolved create or eph record binds to it
    (by lane name, its issue/PR number, or its pid / a descendant's pid), or when a live descendant process is a remote-box tool or
    a push. If the lease tooling or process table cannot be read, nothing is preempted (PREEMPT_REFUSED reason=lease_unverifiable).
  * ORDER for the chosen victim (CTO ts 1795441848.817099: "fences new lease and external-effect acquisition, then rechecks custody under that
    fence before signaling. Keep the durable relaunch obligation ahead of SIGTERM."): (1) persist the pm-ops `proxy_relaunch` obligation
    (--print-id) and require its id, (2) set the per-lane FENCE (proxy-fence.py, keyed by lane name + run id): the lane can no longer START a
    box lease, a box action or a push, (3) re-read custody UNDER the fence (lease ledgers, then the process table: an acquisition, push or box
    action that started first is seen and aborts), (4) write ~/.claude/state/proxy-stop-requests/<name>, SIGTERM, wait up to --wait seconds,
    (5) clear the fence on EVERY path (refuse, abort, signal failure, exited, still alive) and log. A failure at (1)-(3) signals nothing,
    withdraws any obligation it created and leaves the P0 queued; a failed SIGTERM withdraws it too. A lane with no run id is not preemptible.
  * Nothing preemptible -> log `PREEMPT_REFUSED`, rc 3. The P0 is NOT launched over the cap: it is queued (CAPACITY_WAIT).
  * Also never preemptible: a lane inside the last ~5 minutes of its EXPECTED_MIN window (when the registry row carries one).
  * After the victim exits, its WIP is preserved: a worktree that is clean with unpushed commits is pushed NON-force to its own branch;
    anything else (dirty, nothing unpushed, protected/detached branch, no worktree found) is left exactly as it is. The relaunch row is
    CAPACITY_WAIT with the victim's brief, type, env and model args (its launch spec), and a PREEMPTED line goes to proxy-cap-overrides.log.

V2 mode (`--for-priority P0..P3`, passed only by proxy-launcher-v2 through proxy_preempt_adapter.py; Rajiv C0ALZJHGE49 thread 1795941578.477919,
ts 1796217634.005349, launcher simplification): the P0-only gate above is replaced by "any launch may preempt a STRICTLY lower one". A victim must rank
below the incoming priority (P1 stops P2/P3, P2 stops P3, P3 stops nothing; an equal or higher lane is never touched, so lanes cannot thrash),
unknown-priority lanes stay protected except housekeeping roles (P3), ties among victims go to the OLDEST lane, and `--pool-full` may name several
comma-separated pools. Custody, fence, relaunch obligation, WIP push and SIGTERM are the same steps as for a P0. Without the flag nothing changes.

Never signals anything but the one chosen `claude -p --name <victim>` process. --dry-run selects and prints: it sends no signal and
writes no stop file, log line or obligation (its lease-CLI reads are the tool's own list/queue/pending reads). The pm-ops CLI is
PROXY_AGENT_PM_OPS_CLI (same contract as proxy-run-state.py) and the lease CLI is PROXY_PREEMPT_LEASE_CLI, so tests stub both.
"""
import argparse
import datetime
import importlib.util
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
RUNS = Path(os.environ.get('PROXY_AGENT_RUN_STATE_DIR', str(HOME / '.local/state/proxy-agent-runs')))
STATE = HOME / '.claude/state'
CAPS_ENV = Path(os.environ.get('PROXY_PREEMPT_CAPS_ENV', str(STATE / 'proxy-caps.env')))
STOP_DIR = Path(os.environ.get('PROXY_PREEMPT_STOP_DIR', str(STATE / 'proxy-stop-requests')))
LOG = Path(os.environ.get('PROXY_PREEMPT_LOG', str(STATE / 'proxy-preemptions.log')))
OVERRIDES_LOG = Path(os.environ.get('PROXY_PREEMPT_OVERRIDES_LOG', str(STATE / 'proxy-cap-overrides.log')))
FENCE_DIR = Path(os.environ.get('PROXY_FENCE_DIR', str(STATE / 'proxy-fences')))
FENCE_TTL_S = 600  # outlives the custody re-check + SIGTERM wait (--wait, default 120s); expires by itself if this process dies
NEAR_END_S = 300  # a lane this close to the end of its EXPECTED_MIN window is not preempted
PROTECTED_BRANCHES = ('main', 'master', 'HEAD', '')
PM_OPS_CLI = os.environ.get('PROXY_AGENT_PM_OPS_CLI', str(HOME / '.claude/scripts/pm-ops.py'))
LEASE_CLI = os.environ.get('PROXY_PREEMPT_LEASE_CLI', str(HOME / '.claude/scripts/rtb-pool-lease.py'))
RTB_ROOT = Path(os.environ.get('RTB_STATE') or str(HOME / '.cache/rtb-state'))
POOL_DIRS = ('pool', 'pool-cx33', 'pool-cx43')  # the browser (cx43), test (cx33) and original ledgers rtb-pool-lease.py serves

# Same roles proxy-cap-count.py counts toward the total cap.
CAPPED = frozenset({'hd-planner', 'hd-builder', 'hd-proof-qa', 'pm-hotfix', 'pm-proof-qa', 'hd-investigator', 'superproofer'})
RANK = {'P0': 0, 'P1': 1, 'P2': 2, 'P3': 3}  # same order as ready_pool_select.PRIORITY_RANK; anything else is unknown
# Pool -> (env vars in precedence order, default). The defaults are proxy-agent.sh's `${VAR:-default}` fallbacks.
POOL_CAPS = {'claude': (('CLAUDE_PROXY_CAP', 'PROXY_AGENT_CLAUDE_CAP'), 5), 'codex': (('CODEX_PROXY_CAP',), 8),
             'grok': (('GROK_PROXY_CAP',), 8), 'opencode': (('OPENCODE_PROXY_CAP',), 2), 'hy4': (('HY4_PROXY_CAP',), 3), 'sarvam': (('SARVAM_PROXY_CAP',), 4),
             'spark': (('SPARK_PROXY_CAP', 'QWEN_PROXY_CAP'), 6),  # inkling shares this pool (no INKLING_PROXY_CAP), as proxy-agent.sh
             'ultra': (('ULTRA_PROXY_CAP',), 4)}  # dev@scribie ULTRA route (`ultra/claude-*`), own pool and cap, as proxy-agent.sh proxy_agent_pool_blocked
CAPS_ENV_KEYS = {k for names, _ in POOL_CAPS.values() for k in names}

# The same lane-process shape proxy_agent_pool_live and proxy-cap-count.py match.
LANE = re.compile(r'(?:^|\s)\S*/claude\s+-p\s+--name\s+([A-Za-z0-9._-]+)\s+--model\s+(\S+)')
PS_ROW = re.compile(r'\s*(\d+)\s+(\d+)\s+(\S.*)')  # pid ppid command, as `ps -axo pid=,ppid=,command=` prints it
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')
OVERRIDE_P0 = re.compile(r'^P0:[0-9]+$')
BRIEF_P0 = re.compile(r'^\s*(?:PRIORITY|priority)\s*:\s*P0(?:$|\s)')
BRIEF_PRIO = re.compile(r'^\s*priority\s*:\s*(P[0-3])\b', re.I | re.M)
ADMISSION = re.compile(r'12b|admission', re.I)
HOUSEKEEPING = frozenset({'cleanup-pr-runner', 'pm-triage-agent', 'pm-backlog-promoter'})  # no header/label: P3 under --for-priority
# A LIVE descendant process of the target that is a remote-box tool or a push means the lane is inside that effect right now.
# These are matched against process command lines (the process table), never against a lane's log or transcript.
PROC_BOX = re.compile(r'remote-(?:test|browser|qa)-box|remote-qa-runner|remote-test-runner|rtb-pool-lease|hcloud\s+server', re.I)
PROC_PUSH = re.compile(r'\bgit\s+(?:-C\s+\S+\s+)?(?:push|ls-remote)\b|\bgh\s+pr\s+(?:create|merge|edit|ready)\b|pm-admit-ci\.sh', re.I)
TAIL_BYTES = 262144
LEASE_TIMEOUT_S = 30


class LeaseUnverifiable(Exception):
    """The target's lease/pending custody could not be read, so no preemption may proceed."""


def pool_of(model):
    """Pool of a launch/lane model id (the same cut proxy_agent_pool_live uses: lowercase, drop the first '(' or '[' suffix)."""
    m = re.split(r'[(\[]', str(model).lower(), maxsplit=1)[0].strip()
    if m.startswith('claude-'):
        return 'claude'
    if m.startswith('ultra/claude-'):
        return 'ultra'
    if m.startswith('gpt-'):
        return 'codex'
    if m.startswith('grok'):
        return 'grok'
    if m in ('ornith-1.5-35b-a3b', 'qwen3.8-flash-next', 'inkling-2-mini', 'pi/inkling-2-mini'):
        return 'spark'  # inkling has no pool of its own: it counts against SPARK_PROXY_CAP (Rajiv ts 1795917198.039099)
    if m == 'hy4-flash-free':
        return 'hy4'  # its own cap, outside the OpenCode Go cap (launcher proxy_agent_pool_blocked)
    if m in ('deepseek-v4.1-flash', 'glm-5.3', 'muse-spark-1.3-contributor'):
        return 'opencode'
    if m in ('sarvam-glm-5.3', 'sarvam-deepseek-v4.1-flash', 'sarvam-105b', 'sarvam-gemma4', 'sarvam-kimi-k3'):
        return 'sarvam'
    return ''


def pool_cap(pool, env):
    """Cap as proxy-agent.sh resolves it: explicit env wins, then proxy-caps.env, then the shell default. None = unreadable."""
    names, default = POOL_CAPS.get(pool, ((), None))
    if default is None:
        return None
    for name in names:
        if re.fullmatch(r'[0-9]+', env.get(name, '')):
            return int(env[name])
    try:
        file_caps = {}
        for line in CAPS_ENV.read_text().splitlines():
            k, _, v = line.partition('=')
            if k in CAPS_ENV_KEYS and re.fullmatch(r'[0-9]+', v.strip()):
                file_caps[k] = int(v.strip())
        for name in names:
            if name in file_caps:
                return file_caps[name]
    except OSError:
        pass
    return default


def read_text(path, limit=TAIL_BYTES):
    try:
        with open(path, 'rb') as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode('utf-8', 'replace')
    except (OSError, TypeError, ValueError):
        return ''


def live_lanes(ps_text):
    """[{name, model, pool, pid}] for every `claude -p --name N --model M` process line (one per line, like the shell count)."""
    lanes = []
    for line in ps_text.splitlines():
        m = LANE.search(line)
        if not m or not NAME.fullmatch(m.group(1)):
            continue
        pid = re.match(r'\s*(\d+)\s', line)
        lanes.append({'name': m.group(1), 'model': m.group(2), 'pool': pool_of(m.group(2)), 'pid': int(pid.group(1)) if pid else None})
    return lanes


def process_tree(ps_text):
    """{pid: (ppid, command)} from `pid ppid command` rows. Rows without a ppid are ignored (so a victim missing here is unverifiable)."""
    tree = {}
    for line in ps_text.splitlines():
        m = PS_ROW.match(line)
        if m:
            tree[int(m.group(1))] = (int(m.group(2)), m.group(3))
    return tree


def descendants(tree, pid):
    """Every live descendant pid of `pid` (children, grandchildren, ...), excluding `pid` itself."""
    kids = {}
    for p, (pp, _cmd) in tree.items():
        kids.setdefault(pp, []).append(p)
    out, todo = [], list(kids.get(pid, []))
    while todo:
        p = todo.pop()
        if p in out or p == pid:
            continue
        out.append(p)
        todo.extend(kids.get(p, []))
    return out


def manifest_of(name):
    try:
        data = json.loads((RUNS / name / 'manifest.json').read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def brief_text(manifest):
    for key in ('brief', 'original_brief'):
        text = read_text(manifest.get(key), 16384) if manifest.get(key) else ''
        if text:
            return text
    return ''


def label_priority(kind, number, labels_cmd):
    """Best (lowest-rank) P0..P3 label of an issue (kind 'issue') or PR (kind 'pr'), or None when unreadable.
    labels_cmd: a command that is run as `<cmd> <kind> <number>` and prints the labels (tests; default is gh in the cwd's repo)."""
    try:
        if labels_cmd:
            out = subprocess.run([*labels_cmd.split(), kind, str(number)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 text=True, timeout=20)
        else:
            out = subprocess.run(['gh', 'pr' if kind == 'pr' else 'issue', 'view', str(number), '--json', 'labels', '--jq',
                                  '.labels|map(.name)|join(",")'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 text=True, timeout=20)
        if out.returncode:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    found = [p for p in re.split(r'[\s,]+', out.stdout.strip()) if p in RANK]
    return min(found, key=RANK.get) if found else None


def lane_priority(manifest, labels_cmd):
    """(priority or None, source). The brief header wins; then the registry row's issue, then its PR."""
    m = BRIEF_PRIO.search(brief_text(manifest)[:4096])
    if m:
        return m.group(1).upper(), 'brief'
    for key in ('issue', 'pr'):
        if str(manifest.get(key) or '').isdigit():
            p = label_priority(key, manifest[key], labels_cmd)
            if p:
                return p, f'{key}#{manifest[key]}'
    return None, 'none'


# ---- custody: the real lease tooling, never log heuristics ------------------------------------------------------------------

def run_lease_cli(argv, pool_dir):
    """(rc, stdout) of `rtb-pool-lease.py <argv>` against ONE ledger dir (RTB_POOL_DIR). Spawn failure / timeout -> unverifiable."""
    child_env = {**os.environ, 'RTB_POOL_DIR': str(pool_dir)}
    try:
        done = subprocess.run([sys.executable, LEASE_CLI, *argv], env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=LEASE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LeaseUnverifiable(f'lease_cli_{type(exc).__name__}')
    return done.returncode, done.stdout


def _pid_of(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _json_file(path):
    """dict, or None when the file is missing / unreadable / not an object."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _json_lines(text, what):
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise LeaseUnverifiable(f'{what}_unparsable')
        if not isinstance(row, dict):
            raise LeaseUnverifiable(f'{what}_not_an_object')
        rows.append(row)
    return rows


def custody_snapshot(root, runner):
    """Every non-free custody row across the lease ledgers: [{kind, id, owner, state, pids}].
    kinds: box (a lease in any state but free), ticket (queue ticket), pending (unresolved create), eph (ephemeral/burst record).
    Raises LeaseUnverifiable when any ledger or any CLI call cannot be read, so the caller fails closed."""
    dirs = [Path(root) / name for name in POOL_DIRS if (Path(root) / name).is_dir()]
    if not dirs:
        raise LeaseUnverifiable('no_lease_ledger')
    rows = []
    for d in dirs:
        rc, out = runner(['list'], d)
        if rc != 0:
            raise LeaseUnverifiable(f'list_rc{rc}:{d.name}')
        for line in out.splitlines():
            if not line.strip():
                continue
            fields = line.split('\t')
            if len(fields) < 3:
                raise LeaseUnverifiable(f'list_unparsable:{d.name}')
            if fields[0].startswith('queue:') or fields[1] == 'free':
                continue  # tickets come from `queue` below; a free box has no custody
            lease = _json_file(d / f'{fields[0]}.lease') or {}
            rows.append({'kind': 'box', 'id': fields[0], 'owner': fields[2], 'state': fields[1], 'pids': [p for p in [_pid_of(lease.get('pid'))] if p]})
        rc, out = runner(['queue'], d)
        if rc != 0:
            raise LeaseUnverifiable(f'queue_rc{rc}:{d.name}')
        for t in _json_lines(out, 'queue'):
            ticket = str(t.get('ticket') or '')
            file = _json_file(d / 'queue' / f'{ticket}.json') or {}
            rows.append({'kind': 'ticket', 'id': ticket, 'owner': str(t.get('owner') or ''), 'state': 'pending_box' if t.get('pending_box') else 'waiting',
                         'pids': [p for p in [_pid_of(file.get('pid'))] if p]})
        rc, out = runner(['pending'], d)
        if rc != 0:
            raise LeaseUnverifiable(f'pending_rc{rc}:{d.name}')
        for r in _json_lines(out, 'pending'):
            if str(r.get('state') or '') == 'rejected':
                continue  # the lease tool's own rule: only a rejected create does not block
            rows.append({'kind': 'pending', 'id': str(r.get('slot') or r.get('name') or '?'), 'owner': '', 'state': str(r.get('state') or 'unresolved'),
                         'pids': [p for p in [_pid_of(r.get('pid'))] if p]})
        eph = d / 'eph'
        if eph.is_dir():
            try:
                names = sorted(n for n in os.listdir(eph) if n.endswith('.json'))
            except OSError:
                raise LeaseUnverifiable(f'eph_unreadable:{d.name}')
            for n in names:
                rec = _json_file(eph / n)
                if rec is None:
                    raise LeaseUnverifiable(f'eph_unreadable:{d.name}/{n}')
                rows.append({'kind': 'eph', 'id': str(rec.get('name') or n[:-5]), 'owner': str(rec.get('owner') or ''), 'state': str(rec.get('state') or 'recorded'),
                             'pids': [p for p in [_pid_of(rec.get('pid'))] if p]})
    return rows


def holds_for(victim, rows, tree):
    """Why the victim may NOT be signalled: custody rows bound to it plus live remote-box / push descendants. [] = free to stop.
    Binding is by lane name, the registry row's issue/PR number (owner tokens like `hd-14487-rework`), or pid ancestry (the victim's
    pid, a descendant's pid, or the pid an owner string ends with). Owners are free-form, so this fails toward refusing."""
    pid = victim['pid']
    if pid not in tree:
        raise LeaseUnverifiable('victim_not_in_process_table')
    family = {pid, *descendants(tree, pid)}
    manifest = victim.get('manifest') or {}
    tokens = [re.compile(r'(?<![A-Za-z0-9])' + re.escape(victim['name']) + r'(?![A-Za-z0-9])', re.I)]
    for key in ('issue', 'pr'):
        number = str(manifest.get(key) or '')
        if number.isdigit() and len(number) >= 3:
            tokens.append(re.compile(r'(?<![A-Za-z0-9])' + number + r'(?![A-Za-z0-9])'))
    holds = []
    for row in rows:
        owner_pid = re.search(r'-(\d{2,})$', row['owner'])
        pids = set(row['pids']) | ({int(owner_pid.group(1))} if owner_pid else set())
        if any(t.search(row['owner']) for t in tokens) or (pids & family):
            holds.append(f"{row['kind']}:{row['id']}:{row['state']}")
    for p in sorted(family - {pid}):
        cmd = tree[p][1]
        if PROC_BOX.search(cmd):
            holds.append(f'process:{p}:remote_box')
        elif PROC_PUSH.search(cmd):
            holds.append(f'process:{p}:push')
    return holds


def near_completion(manifest, now):
    """True when the lane is inside the last NEAR_END_S seconds of its EXPECTED_MIN window. Not detectable (no window) = False."""
    try:
        started = datetime.datetime.fromisoformat(str(manifest['started_at']).replace('Z', '+00:00')).timestamp()
        expected = float(manifest.get('expected_minutes') or 0) * 60
    except (KeyError, ValueError, TypeError):
        return False
    if expected <= 0:
        return False
    return 0 <= started + expected - now <= NEAR_END_S


def candidates(lanes, launch_name, scope_pool, labels_cmd, now, capped_only=False, below=None):
    """(ordered victim candidates, skipped). skipped = [(name, reason)]. Candidates are registered, live, in scope, de-duplicated
    by name, ordered worst priority first then youngest first. capped_only: only the total cap is full, so a victim must be a
    capped role (stopping any other lane frees no total slot). below: V2 mode, the incoming launch's rank; only a STRICTLY lower lane is a
    candidate, scope_pool may list several pools, and ties go to the oldest lane. Custody is NOT decided here: see holds_for."""
    skipped, cands, seen = [], [], set()
    for lane in lanes:
        name = lane['name']
        if name in seen:
            continue
        seen.add(name)
        if name == launch_name:
            skipped.append((name, 'launcher'))
            continue
        if scope_pool and lane['pool'] not in scope_pool.split(','):
            continue
        manifest = manifest_of(name)
        if manifest is None:
            skipped.append((name, 'unregistered'))
            continue
        rtype = str(manifest.get('type') or '')
        if capped_only and rtype not in CAPPED:
            skipped.append((name, 'not_capped_role'))
            continue
        head = brief_text(manifest)[:600]
        if rtype == 'pm-admission-reviewer' or ADMISSION.search(name) or re.search(r'12b|pm-admission', head, re.I):
            skipped.append((name, 'admission_review'))
            continue
        prio, source = lane_priority(manifest, labels_cmd)
        if prio is None and below is not None and rtype in HOUSEKEEPING:
            prio, source = 'P3', 'housekeeping'
        if prio is None:
            skipped.append((name, 'unknown_priority'))
            continue
        if prio == 'P0':
            skipped.append((name, 'p0'))
            continue
        if below is not None and RANK[prio] <= below:
            skipped.append((name, 'not_lower'))
            continue
        if lane['pid'] is None:
            skipped.append((name, 'no_pid'))
            continue
        if near_completion(manifest, now):
            skipped.append((name, 'last_5_min'))
            continue
        try:
            fresh = now - (STOP_DIR / name).stat().st_mtime < 300
        except OSError:
            fresh = False
        if fresh:
            skipped.append((name, 'already_stopping'))
            continue
        token = str(manifest.get('token') or '')
        if not token:
            skipped.append((name, 'no_run_id'))  # the fence is keyed by lane name + run id: without one it cannot be set, so the lane is no victim
            continue
        fence = _fence_mod()
        if fence is not None and fence.read_fence(FENCE_DIR, name, token, now) is not None:
            skipped.append((name, 'already_fenced'))  # another preemption is stopping it right now
            continue
        cands.append({**lane, 'type': rtype, 'priority': prio, 'source': source, 'manifest': manifest,
                      'started': str(manifest.get('started_at') or '')})
    if below is None:
        cands.sort(key=lambda c: (RANK[c['priority']], c['started'], c['name']), reverse=True)
    else:  # lowest priority first, oldest first among equals (a lane with no start time is not treated as old)
        cands.sort(key=lambda c: (-RANK[c['priority']], c['started'] == '', c['started'], c['name']))
    return cands, skipped


def select(cands, skipped, rows, tree):
    """First candidate with no custody holds; every held candidate is added to skipped as `custody:<holds>`."""
    for cand in cands:
        holds = holds_for(cand, rows, tree)
        if not holds:
            return cand
        skipped.append((cand['name'], 'custody:' + '+'.join(holds)))
    return None


def iso(now):
    return datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def append_line(path, text):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as fh:
            fh.write(text + '\n')
    except OSError:
        pass  # an audit line that cannot be written never stops the preemption it describes


def log_line(text):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, 'a') as fh:
        fh.write(text + '\n')


def relaunch_spec(victim):
    """Everything needed to re-queue the victim: its launch spec (proxy-run-state.py queue stores it in the run's active/launch.json),
    else a spec rebuilt from the registry row (brief, type, model). Env overrides and model args travel in it."""
    mf = victim['manifest']
    name = victim['name']
    spec = _json_file(RUNS / name / 'active' / 'launch.json') or {}
    launcher = os.environ.get('PROXY_AGENT_LAUNCHER') or str(Path.home() / '.claude/scripts/proxy-agent.sh')
    if not spec.get('cmd'):
        brief = str(mf.get('original_brief') or mf.get('brief') or '')
        spec = {'type': victim['type'], 'brief': brief, 'argv': [victim['type'], brief, '--model', victim['model']], 'env': {},
                'model_args': ['--model', victim['model']], 'cwd': str(mf.get('cwd') or ''),
                'cmd': 'env PROXY_AGENT_NAME=' + shlex.quote(name) + ' ' + shlex.quote(launcher) + ' ' + ' '.join(
                    shlex.quote(x) for x in (victim['type'], brief, '--model', victim['model']))}
    spec = dict(spec)
    spec['resume_cmd'] = 'env PROXY_AGENT_NAME=' + shlex.quote(name) + ' ' + shlex.quote(launcher) + ' --resume ' + shlex.quote(name) + \
        ' --model ' + shlex.quote(victim['model'])
    spec['state'] = 'CAPACITY_WAIT'
    return spec


def record_obligation(victim, launcher, p0, now, prio='P0'):
    """Persist the pm-ops `proxy_relaunch` CAPACITY_WAIT obligation BEFORE any signal. Returns its integer id, or None when it was not persisted."""
    mf = victim['manifest']
    extra = []
    if str(mf.get('issue') or '').isdigit():
        extra += ['--issue', str(mf['issue'])]
    if str(mf.get('pr') or '').isdigit():
        extra += ['--pr', str(mf['pr'])]
    evidence = {'preempted': victim['name'], 'type': victim['type'], 'model': victim['model'], 'priority': victim['priority'],
                'brief': mf.get('brief') or mf.get('original_brief'), 'out': mf.get('out'), 'cwd': mf.get('cwd'),
                'for_launch': launcher, 'p0': p0, 'at': iso(now), 'relaunch': relaunch_spec(victim)}
    if prio != 'P0':
        evidence['for_priority'] = prio
    args = ['obligation-upsert', '--kind', 'proxy_relaunch', '--severity', 'high', '--target-type', 'proxy',
            '--target-id', victim['name'], '--owner', 'pm', '--horizon', 'hourly',
            '--title', 'Relaunch preempted proxy ' + victim['name'],
            '--blocker', f'CAPACITY_WAIT: preempted for {prio} {p0}; relaunch when its pool has a free slot',
            '--action', f"Relaunch {victim['name']} ({victim['type']}, {victim['priority']}) from its brief after {prio} {p0} "
                        f'is running: it was stopped for {prio} preemption', *extra, '--evidence-json', json.dumps(evidence), '--print-id']
    try:
        done = subprocess.run([sys.executable, PM_OPS_CLI, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    for line in reversed(done.stdout.splitlines()):
        if line.strip().isdigit():
            return int(line.strip())
    return None


def record_wip(victim, wip):
    """Add the pushed-WIP facts to the victim's relaunch row (only when something was pushed; other outcomes are in the logs)."""
    mf = victim['manifest']
    extra = []
    if str(mf.get('issue') or '').isdigit():
        extra += ['--issue', str(mf['issue'])]
    if str(mf.get('pr') or '').isdigit():
        extra += ['--pr', str(mf['pr'])]
    try:
        subprocess.run([sys.executable, PM_OPS_CLI, 'obligation-upsert', '--kind', 'proxy_relaunch', '--target-type', 'proxy',
                        '--target-id', victim['name'], *extra, '--evidence-json', json.dumps({'wip': wip})],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass


def _lease_mod():
    try:
        spec = importlib.util.spec_from_file_location('proxy_lease_check_for_preempt', Path(__file__).with_name('proxy-lease-check.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # fail open: WIP preservation is best effort and never blocks the P0
        return None


def _fence_mod():
    """proxy-fence.py beside this file, or None when it cannot be loaded (the preemption then refuses: no fence, no signal)."""
    try:
        spec = importlib.util.spec_from_file_location('proxy_fence_for_preempt', Path(__file__).with_name('proxy-fence.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def preserve_wip(victim):
    """After the victim has exited: push its clean, unpushed commits NON-force to its own branch; otherwise leave the worktree exactly as is.
    Never adds, commits, stashes, resets or force-pushes. Returns {status: pushed|left_intact, reason, worktree, branch, head, dirty, unpushed}."""
    mod = _lease_mod()
    if mod is None:
        return {'status': 'left_intact', 'reason': 'wip_helper_unavailable'}
    worktree = mod.find_worktree(victim['manifest'])
    if not worktree:
        return {'status': 'left_intact', 'reason': 'no_worktree_found'}
    state = mod.git_state(worktree)
    info = {k: state.get(k) for k in ('worktree', 'branch', 'head', 'dirty', 'unpushed')}
    if state['branch'] in PROTECTED_BRANCHES:
        return {**info, 'status': 'left_intact', 'reason': 'protected_or_detached_branch'}
    if state['dirty'] is None or state['dirty'] > 0:
        return {**info, 'status': 'left_intact', 'reason': 'dirty_worktree' if state['dirty'] else 'dirty_unknown'}
    if not state['unpushed']:
        return {**info, 'status': 'left_intact', 'reason': 'nothing_unpushed' if state['unpushed'] == 0 else 'unpushed_unknown'}
    try:
        done = subprocess.run([mod.GIT, '-C', worktree, 'push', 'origin', f"HEAD:refs/heads/{state['branch']}"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, timeout=90, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {**info, 'status': 'left_intact', 'reason': f'push_failed:{type(exc).__name__}'}
    if done.returncode != 0:
        return {**info, 'status': 'left_intact', 'reason': f'push_failed:rc{done.returncode}'}
    return {**info, 'status': 'pushed', 'reason': 'unpushed_clean_commits_pushed_non_force', 'unpushed': 0}


def withdraw_obligation(oid, reason):
    """Best effort: close an obligation that was persisted for a stop that never happened."""
    try:
        done = subprocess.run([sys.executable, PM_OPS_CLI, 'obligation-resolve', '--kind', 'proxy_relaunch', '--id', str(oid),
                               '--reason', reason], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def stop_victim(victim, launcher, p0, wait_s, now, killer, alive, sleep):
    """Write the stop request, SIGTERM the lane, wait. Returns (outcome, waited_seconds); outcome is exited / still_alive / signal_failed."""
    STOP_DIR.mkdir(parents=True, exist_ok=True)
    note = (f"PREEMPT_STOP name={victim['name']} by={launcher} p0={p0} at={iso(now)}\n"
            'Checkpoint now: commit and push nothing new, state your resume point in your final line, and end the turn.\n'
            'PM records a relaunch obligation; your brief and out file stay as they are.\n')
    tmp = STOP_DIR / f".{victim['name']}.tmp"
    tmp.write_text(note)
    os.replace(tmp, STOP_DIR / victim['name'])
    waited = 0
    try:
        killer(victim['pid'], signal.SIGTERM)
    except ProcessLookupError:
        return 'exited', waited
    except OSError:
        try:
            (STOP_DIR / victim['name']).unlink()
        except OSError:
            pass
        return 'signal_failed', waited
    while waited < wait_s:
        if not alive(victim['pid']):
            return 'exited', waited
        sleep(1)
        waited += 1
    return ('exited' if not alive(victim['pid']) else 'still_alive'), waited


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _read_ps():
    try:
        # utf-8 + errors=replace: lane command lines carry non-ASCII brief text (a decode error here would crash the preemption)
        return subprocess.check_output(['/bin/ps', '-axo', 'pid=,ppid=,command='], encoding='utf-8', errors='replace', timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None


def main(argv=None, env=None, ps_text=None, killer=os.kill, alive=_alive, sleep=time.sleep, now=None, lease_runner=None):
    env = os.environ if env is None else env
    lease_runner = lease_runner or run_lease_cli
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--launch-name', default='')
    ap.add_argument('--model', required=True, help='model id of the lane about to launch')
    ap.add_argument('--override', default='', help='PROXY_AGENT_CAP_OVERRIDE of the launch')
    ap.add_argument('--brief', default='', help='ROLE_BRIEF of the launch (a first line `PRIORITY: P0` also marks a P0)')
    ap.add_argument('--total-cap', default='', help='PROXY_AGENT_TOTAL_CAP in force for the launch')
    ap.add_argument('--pool-full', default='', help='launcher authority: this pool is at its cap (skips the own cap check; rc 0 = a slot is free, 3/4 = none)')
    ap.add_argument('--for-priority', default='', choices=['', 'P0', 'P1', 'P2', 'P3'],
                    help='launcher authority (V2): priority of the launch; replaces the P0-only gate, victims must rank STRICTLY lower, oldest first')
    ap.add_argument('--wait', type=int, default=int(env.get('PROXY_PREEMPT_WAIT_S', '120') or 120))
    ap.add_argument('--dry-run', '--dry', action='store_true')
    args = ap.parse_args(argv)
    now = time.time() if now is None else now

    # --pool-full: the launcher already decided the pool is at cap and a P0 has NO bypass, so every "nothing to do" outcome below is rc 3 (no slot)
    # instead of rc 0. Without it the helper keeps its original contract (rc 0 = nothing to preempt, the caller carries on).
    no_slot = 3 if args.pool_full else 0
    if not args.dry_run and str(env.get('PROXY_AGENT_PREEMPT', '1')).strip() in ('', '0'):
        print('PREEMPT disabled (PROXY_AGENT_PREEMPT=0)')
        return no_slot

    first = ''
    if args.brief:
        try:
            with open(args.brief) as fh:
                first = fh.readline()
        except OSError:
            first = ''
    p0_issue = args.override.split(':', 1)[1] if OVERRIDE_P0.match(args.override) else ''
    incoming = args.for_priority
    if incoming:
        below = RANK[incoming]
        p0 = p0_issue or args.launch_name or incoming  # the launch's identity in logs and the relaunch row
        p0_label = args.override if p0_issue else f'{incoming}:{args.launch_name or "?"}'
    else:
        below = None
        if not (p0_issue or BRIEF_P0.match(first)):
            print('PREEMPT not_p0')
            return no_slot
        p0 = p0_issue or 'brief'
        p0_label = args.override if p0_issue else f'launch:{args.launch_name or "?"}'

    def get_ps():  # ps_text: a fixed string, or a callable re-read before each custody check (tests); None = the real ps
        if callable(ps_text):
            return ps_text()
        return ps_text if ps_text is not None else _read_ps()

    table = get_ps()
    if table is None:
        print('PREEMPT UNAVAILABLE reason=ps_failed')
        return no_slot  # legacy mode: the old cap exemption let the P0 through; --pool-full: no bypass, the P0 queues
    lanes = live_lanes(table)
    pool = args.pool_full or pool_of(args.model)
    cap = pool_cap(pool, env) if pool else None
    live_pool = sum(1 for lane in lanes if lane['pool'] == pool) if pool else 0
    pool_full = cap is not None and live_pool > 0 and live_pool >= cap
    if args.pool_full:
        if cap is not None and live_pool < cap:
            print(f'PREEMPT not_needed pool={pool} live={live_pool} cap={cap} (the pool has room now)')
            return 0  # a lane exited since the launcher counted: the slot is already free
        pool_full = True
    total_cap = int(args.total_cap) if args.total_cap.isdigit() else None
    names = {lane['name'] for lane in lanes}
    live_total = sum(1 for n in names if (manifest_of(n) or {}).get('type') in CAPPED)
    total_full = total_cap is not None and live_total >= total_cap
    if not (pool_full or total_full):
        print(f'PREEMPT not_needed pool={pool or "unknown"} live={live_pool} cap={cap} total_live={live_total} total_cap={total_cap}')
        return no_slot

    labels_cmd = env.get('PROXY_PREEMPT_LABELS_CMD', '')
    launcher = args.launch_name or '?'
    why = f'pool={pool}:{live_pool}/{cap}' if pool_full else f'total={live_total}/{total_cap}'

    def refuse(reason, skipped=()):
        skips = ','.join(f'{n}:{r}' for n, r in skipped) or 'none'
        line = f'{iso(now)} PREEMPT_REFUSED reason={reason} for={launcher} p0={p0} {why} skipped={skips}'
        if not args.dry_run:
            log_line(line)
        print(line.split(' ', 1)[1])
        return 3

    cands, skipped = candidates(lanes, args.launch_name, pool if pool_full else '', labels_cmd, now, capped_only=not pool_full, below=below)
    if not cands:
        return refuse('nothing_preemptible', skipped)
    try:
        rows = custody_snapshot(RTB_ROOT, lease_runner)
        victim = select(cands, skipped, rows, process_tree(table))
    except LeaseUnverifiable as exc:
        return refuse(f'lease_unverifiable detail={exc}', skipped)
    if victim is None:
        return refuse('nothing_preemptible', skipped)
    desc = (f"victim={victim['name']} type={victim['type']} model={victim['model']} priority={victim['priority']} "
            f"source={victim['source']} for={launcher} p0={p0} {why}" + (f' for_priority={incoming}' if incoming else ''))
    if args.dry_run:
        print(f'PREEMPT_PLAN {desc}')
        return 0

    # (1) custody first: nothing is signalled unless the relaunch obligation is persisted and has an id.
    oid = record_obligation(victim, launcher, p0, now, incoming or 'P0')
    if oid is None:
        return refuse(f"custody_not_persisted victim={victim['name']}", skipped)
    # (2) FENCE the lane (name + run id), CTO ts 1795441848.817099: from here it cannot START a box lease, a box action or a push (proxy-fence.py is
    # checked by remote-test-box.sh up, remote-browser-box.sh up/once, rtb-pool-lease.py acquire2/borrow and the lanes' Bash hook). It is cleared on
    # every path below (finally), and it expires by itself if this process dies.
    fence = _fence_mod()
    token = str(victim['manifest'].get('token') or '')
    ok, detail = fence.set_fence(FENCE_DIR, victim['name'], token, launcher, FENCE_TTL_S, now, p0) if fence is not None else (False, 'fence_helper_unavailable')
    if not ok:
        withdraw_obligation(oid, f'preempt withdrawn before any signal: fence not set ({detail})')
        return refuse(f"fence_not_set detail={detail} victim={victim['name']}", skipped)
    try:
        # (3) re-read custody and the process table UNDER the fence; anything that started before the fence went up wins and aborts the stop.
        try:
            # Lease ledgers first, process table LAST: a box tool or push that starts while the ledgers are being read is still seen before the signal.
            rows_now = custody_snapshot(RTB_ROOT, lease_runner)
            fresh_table = get_ps()
            if fresh_table is None:
                raise LeaseUnverifiable('ps_failed')
            holds = holds_for(victim, rows_now, process_tree(fresh_table))
        except LeaseUnverifiable as exc:
            withdraw_obligation(oid, f'preempt withdrawn before any signal: lease_unverifiable {exc}')
            return refuse(f"lease_unverifiable detail={exc} victim={victim['name']}", skipped)
        if holds:
            withdraw_obligation(oid, 'preempt withdrawn before any signal: custody appeared ' + '+'.join(holds))
            return refuse(f"custody_changed victim={victim['name']} holds={'+'.join(holds)}", skipped)
        # (4) stop request, SIGTERM, wait. The fence stays up for the whole wait: a lane that has been told to stop starts nothing new.
        outcome, waited = stop_victim(victim, launcher, p0, max(0, args.wait), now, killer, alive, sleep)
    finally:
        fence.clear_fence(FENCE_DIR, victim['name'], token, launcher)  # EVERY path: refuse, abort, signal failure, exited, still alive
    if outcome == 'signal_failed':
        withdraw_obligation(oid, 'preempt withdrawn: SIGTERM could not be delivered, the lane was not stopped')
    # (5) WIP: only after the lane has really exited (so its worktree is quiet); never a reason to keep the P0 waiting or to fail.
    wip = {'status': 'not_attempted', 'reason': 'lane_not_stopped'}
    if outcome == 'exited':
        try:
            wip = preserve_wip(victim)
        except Exception as exc:  # best effort by design
            wip = {'status': 'left_intact', 'reason': f'wip_error:{type(exc).__name__}'}
        if wip['status'] == 'pushed':
            record_wip(victim, wip)
    wip_note = f"wip={wip['status']}:{wip.get('reason', '')} worktree={wip.get('worktree', 'UNKNOWN')}"
    line = f'{iso(now)} PREEMPT {desc} outcome={outcome} waited={waited}s obligation={oid} {wip_note}'
    log_line(line)
    if outcome == 'exited':  # the audit trail Rajiv asked for: proxy-cap-overrides.log carries every preemption
        append_line(OVERRIDES_LOG, f"{iso(now)} PREEMPTED {victim['name']} for {p0_label} pool={pool or 'unknown'} model={victim['model']} "
                                   f"launcher={launcher} {wip_note}")
    print(line.split(' ', 1)[1])
    return 0 if outcome == 'exited' else 4


if __name__ == '__main__':
    sys.exit(main())



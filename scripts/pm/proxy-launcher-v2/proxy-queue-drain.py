#!/usr/bin/env python3
"""One proxy launch queue: order, drain and prune the open pm-ops `proxy_relaunch` + `agent_launch_queued` rows.

Rajiv D0AMF0XE6TS thread 1795760160.752879, ts 1795760654.811569: "for P0's, the lowest priority proxy should be pre-empted. the queue
should be drained on proxy stops as well."

  drain   launch the top row(s) whose pool has headroom, with the row's exact command, then resolve the row (trigger: stop | hourly | p0)
  prune   dry-run list (default) / --apply of rows already done or superseded, each with a reason (rows without proof stay open)

No new row kind and no second eligibility or ordering implementation: the order is ready_pool_select.sort_key (P0..P3, rework/repro before
new, oldest created_at); pool caps, live lanes and P0 victim choice come from proxy-preempt.py. The launcher (proxy-agent.sh) stays the final
gate for caps, memory and disk, so a refused launch re-queues itself; this script only decides WHEN to try.
Fails open: any error ends the pass with rc 0 and one `PROXY_QUEUE_DRAIN UNAVAILABLE reason=...` line; nothing is guessed.
"""
import argparse
import datetime
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parent
HOME = Path.home()
RUNS = Path(os.environ.get('PROXY_AGENT_RUN_STATE_DIR', str(HOME / '.local/state/proxy-agent-runs')))
STATE_DIR = Path(os.environ.get('PROXY_QUEUE_STATE_DIR', str(HOME / '.local/state/proxy-queue-drain')))
PROJECT_STATE = HOME / '.claude/projects/-Users-rajiv-Downloads-projects-heydonna-app/state'
DB = Path(os.environ.get('PM_OPS_DB', str(PROJECT_STATE / 'pm-ops.db')))
LEGACY_SCRIPTS = HOME / '.claude/scripts'
PM_OPS_CLI = os.environ.get('PROXY_AGENT_PM_OPS_CLI', str(LEGACY_SCRIPTS / 'pm-ops.py'))
LAUNCHER = os.environ.get('PROXY_QUEUE_LAUNCHER') or str(LEGACY_SCRIPTS / 'proxy-agent.sh')
V2_SHIM = SCRIPTS / 'proxy-agent-v2.sh'


def helper_path(name):
    candidates = [SCRIPTS / name, SCRIPTS.parent / 'shared-assets/claude/scripts' / name, LEGACY_SCRIPTS / name]
    return next((p for p in candidates if p.is_file()), candidates[-1])
KINDS = ('proxy_relaunch', 'agent_launch_queued')
REPO = 'Scribie/heydonna-app'
COOLDOWN_S = int(os.environ.get('PROXY_QUEUE_COOLDOWN_S', '300'))  # one launch attempt per row per 5 min; the launcher re-queues on refusal
MAX_TRIES = int(os.environ.get('PROXY_QUEUE_MAX_TRIES', '3'))  # consecutive launches of one lane that never came up (refused/pending) before it is parked as needs_pm
STALE_S = int(os.environ.get('PROXY_QUEUE_STALE_H', '48')) * 3600  # a row older than this is relaunched only after a live issue/PR check
CONFIRM_S = float(os.environ.get('PROXY_QUEUE_CONFIRM_S', '25'))  # how long to watch a detached launch before leaving it `pending`
MAX_LAUNCH = int(os.environ.get('PROXY_QUEUE_MAX_LAUNCH', '3'))  # launch attempts per pass
PR_CAP = 25  # open PRs, drafts included (Rajiv 21 Nov "Count drafts"); gates NEW dev work only, never P0 or resumes
DEV_TYPES = frozenset({'hd-planner', 'hd-builder', 'pm-hotfix'})
CAPPED = frozenset({'hd-planner', 'hd-builder', 'hd-proof-qa', 'pm-hotfix', 'pm-proof-qa', 'hd-investigator', 'superproofer'})  # proxy-cap-count.py
ENV_OK = re.compile(r'^(?:PROXY_|[A-Z0-9]+_PROXY_CAP$|LUNA_)')  # proxy-run-state.py ENV_KEEP
ENV_SCRUB = re.compile(r'^PROXY_AGENT_(?:RUN_(?!STATE_DIR$)[A-Z_]*|STOP_[A-Z_]*|TYPE_FOR_SANDBOX|NAME)$')  # retain the registry location, not the caller's identity
ENV_BAD = re.compile(r'(?i)token|secret|password|api.?key|credential')
ENV_KEY = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')
BRIEF_PRIO = re.compile(r'^\s*priority\s*:\s*(P[0-3])\b', re.I | re.M)
BRIEF_P0_FIRST = re.compile(r'\A\s*priority\s*:\s*P0(?:\s|\Z)', re.I)  # what proxy-preempt.py accepts on a brief's first line
REWORK_HEAD = re.compile(r'^\s*mode\s*:\s*(?:rework|implement\s*/\s*rework)\b', re.I | re.M)
RANK = {'P0': 0, 'P1': 1, 'P2': 2, 'P3': 3}
DEFAULT_PRIORITY = 'P2'  # unknown is P2, never guessed higher
SELECTOR = os.environ.get('PROXY_QUEUE_SELECTOR') or str(helper_path('ready_pool_select.py'))  # the one Ready Pool eligibility authority (rule 54)
SELECT_TIMEOUT_S = int(os.environ.get('PROXY_QUEUE_SELECT_TIMEOUT_S', '240'))  # a full selector pass takes ~70 s, `--check` ~25 s
FEED_TYPE = 'hd-builder'
FEED_CWD = os.environ.get('PROXY_QUEUE_FEED_CWD', str(HOME / 'Downloads/projects/heydonna-app-proxy'))
FEED_PER_PASS = int(os.environ.get('PROXY_QUEUE_FEED_PER_PASS', '3'))  # new planner lanes per drain pass
FEED_CONSIDER = int(os.environ.get('PROXY_QUEUE_FEED_CONSIDER', '30'))  # selector candidates looked at per pass
FEED_REFEED_S = int(os.environ.get('PROXY_QUEUE_FEED_REFEED_H', '24')) * 3600  # a planner lane for an issue blocks another for this long


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


_MODS = {}


def rps():
    """ready_pool_select: the ONE ordering authority (rule 54)."""
    if 'rps' not in _MODS:
        path = helper_path('ready_pool_select.py')
        sys.path.insert(0, str(path.parent))
        _MODS['rps'] = load(path, 'ready_pool_select')
    return _MODS['rps']


def pre():
    """proxy-preempt.py: pool caps, live lanes, P0 victim choice."""
    if 'pre' not in _MODS:
        _MODS['pre'] = load(helper_path('proxy-preempt.py'), 'proxy_preempt')
    return _MODS['pre']


def dispatch():
    if 'dispatch' not in _MODS:
        _MODS['dispatch'] = load(SCRIPTS / 'proxy_dispatch.py', 'proxy_dispatch')
    return _MODS['dispatch']


def v2_argv(entry, env):
    routed = dict(env)
    routed.pop('PROXY_LAUNCHER_V2', None)
    argv = []
    if entry.get('cmd'):
        saved, _, argv = parse_cmd(entry['cmd'])
        routed.update(saved)
    owner, argv = dispatch().route(argv, routed)
    routed['PROXY_LAUNCHER_V2'] = '1' if owner == 'v2' else '0'
    # Queue ordering verified the priority through the existing ready-pool policy.
    if entry.get('priority') == 'P0' and not re.fullmatch(r'rajiv:[0-9]+\.[0-9]+', routed.get('PROXY_AGENT_CAP_OVERRIDE', '')):
        ref = next((str(n) for n in (entry.get('issue'), entry.get('pr')) if str(n or '').isdigit()), '')
        if ref:
            routed['PROXY_AGENT_CAP_OVERRIDE'] = 'P0:' + ref
    routed['PROXY_AGENT_NAME'] = entry['name']
    return routed, argv


def launcher_v2():
    if 'v2' not in _MODS:
        _MODS['v2'] = load(SCRIPTS / 'proxy_launcher.py', 'proxy_launcher')
    return _MODS['v2']


def legacy_launch(argv):
    """The v1 launcher's positional grammar (`proxy-agent.sh.v1`): `--resume NAME ...` or `<type> <brief> [--resume NAME] ...`. Rejects anything else."""
    model = model_of(argv) or 'auto'
    if argv and argv[0] == '--resume':
        if len(argv) < 2 or argv[1].startswith('--'):
            raise ValueError('malformed_resume')
        return SimpleNamespace(role=None, brief=None, resume=argv[1], model=model, rung=1)
    if len(argv) < 2 or argv[0].startswith('--') or argv[1].startswith('--'):
        raise ValueError('expected <type> <brief> as the first two words')
    resume = None
    if len(argv) > 2 and argv[2] == '--resume':
        if len(argv) < 4 or argv[3].startswith('--'):
            raise ValueError('malformed_resume')
        resume = argv[3]
    return SimpleNamespace(role=argv[0], brief=Path(argv[1]), resume=resume, model=model, rung=1)


def parse_launch(argv, v2=True):
    """The ONE parse of a queued row's launch argv, used for brief validation, v2_request and resume validation. v2 shares the launcher's own
    parser (options may lead, trail or sit between role and brief); v1 keeps its positional grammar. Raises ValueError for malformed argv."""
    return launcher_v2().parse_launch(argv) if v2 else legacy_launch(argv)


def launch_of(entry, env=None):
    """(owner, parsed launch) for a queued row: routed exactly as the launch will be, then parsed once. A route that cannot be resolved here is
    parsed with the v2 grammar and refused later by the launch itself, as before. Raises ValueError for an unparseable command or malformed argv."""
    argv = parse_cmd(entry['cmd'])[2]
    owner = 'v2'
    try:
        routed, argv = v2_argv(entry, os.environ if env is None else env)
        owner = 'v2' if routed['PROXY_LAUNCHER_V2'] == '1' else 'v1'
    except (OSError, ValueError):
        pass
    ns = parse_launch(argv, owner == 'v2')
    if owner == 'v2':
        why = launcher_v2().shape_error(ns)
        if why:
            raise ValueError(why)
    return owner, ns


def row_brief(entry, ns):
    """The brief the launch reads. The command's own brief always wins; the stored brief is only for a launch whose argv names none (a pure `--resume`)."""
    return str(ns.brief) if ns.brief else str(entry.get('brief') or '')


def v2_request(entry, env, argv):
    launcher_v2()
    from proxy_pools import Request, resolved_type
    ns = parse_launch(argv)
    brief_pathname = row_brief(entry, ns)
    brief = brief_head(str(Path(entry.get('cwd') or '.') / brief_pathname), 65536) if brief_pathname else ''
    role = resolved_type(ns.role or entry.get('type', ''), brief)
    rung = str(ns.rung)
    model = ns.model
    from proxy_bans import restrictions
    issue, source = restrictions(brief, env, entry.get('issue')) if model == 'auto' else (None, '')
    return Request(role, model, int(rung), brief, env, bool(ns.resume), issue, source)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def say(line):
    print(line, flush=True)


# ---- rows ----------------------------------------------------------------------------------------------------------------------------

def open_rows(db=None):
    """Open proxy_relaunch + agent_launch_queued rows (read-only). The sqlite3 CLI cannot open this DB read-only; python's URI mode can."""
    path = Path(db or DB)
    con = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        cur = con.execute(
            "SELECT id, kind, created_at, updated_at, target_type, target_id, pr, issue, title, required_action, evidence_json, dedupe_group "
            "FROM obligations WHERE status='open' AND kind IN (?,?) ORDER BY id", KINDS)
        rows = []
        for r in cur.fetchall():
            row = dict(r)
            try:
                ev = json.loads(row.pop('evidence_json') or '{}')
            except ValueError:
                ev = {}
            row['evidence'] = ev if isinstance(ev, dict) else {}
            rows.append(row)
        return rows
    finally:
        con.close()


def parse_cmd(cmd):
    """(env dict, launcher path, argv list) from `env K=V... <launcher> argv...`, else raises ValueError. Never uses a shell."""
    tokens = shlex.split(cmd or '')
    if not tokens or tokens[0] != 'env':
        raise ValueError('cmd_not_env_form')
    env, i = {}, 1
    while i < len(tokens) and '=' in tokens[i] and ENV_KEY.match(tokens[i].split('=', 1)[0]):
        k, v = tokens[i].split('=', 1)
        env[k] = v
        i += 1
    if i >= len(tokens):
        raise ValueError('cmd_has_no_launcher')
    return env, tokens[i], tokens[i + 1:]


def split_action(action):
    """(cwd, cmd) from a capacity_wait `cd <cwd> && <cmd>` action, else ('', '')."""
    try:
        tokens = shlex.split(action or '')
    except ValueError:
        return '', ''
    if len(tokens) > 4 and tokens[0] == 'cd' and tokens[2] == '&&':
        return tokens[1], ' '.join(shlex.quote(t) for t in tokens[3:])
    return '', ''


def validate(entry):
    """None when the row's command may be run unattended, else a reason. The command is DB text: only the deployed launcher with a PROXY_* env runs."""
    if not entry['cmd']:
        return 'needs_command'
    try:
        env, launcher, argv = parse_cmd(entry['cmd'])
    except ValueError as exc:
        return str(exc) or 'cmd_unparseable'
    known = {os.path.realpath(LAUNCHER), os.path.realpath(V2_SHIM)}
    release_root = HOME / '.local/share/master-of-panes/releases'
    path = Path(launcher)
    parts = path.relative_to(release_root).parts if path.is_relative_to(release_root) else ()
    old_v2 = (len(parts) == 5 and re.fullmatch(r'[0-9a-f]{40}', parts[0])
              and parts[1:] == ('scripts', 'pm', 'proxy-launcher-v2', V2_SHIM.name))
    if os.path.realpath(launcher) not in known and not old_v2:
        return 'launcher_mismatch'
    for k, v in env.items():
        if not ENV_OK.match(k) or ENV_BAD.search(k):
            return 'env_not_allowed:' + k
    name = env.get('PROXY_AGENT_NAME', '')
    if not NAME.fullmatch(name) or name in ('.', '..'):
        return 'bad_name'
    if name != entry['name']:
        return 'name_mismatch'
    if not entry['cwd'] or not Path(entry['cwd']).is_dir():
        return 'bad_cwd'
    if not argv:
        return 'no_argv'
    return None


def model_of(argv):
    model = ''
    for i, tok in enumerate(argv):
        if tok == '--model' and i + 1 < len(argv):
            model = argv[i + 1]
    return model


def brief_head(path, limit=4096):
    try:
        with open(path, 'rb') as fh:
            return fh.read(limit).decode('utf-8', 'replace')
    except (OSError, TypeError, ValueError):
        return ''


def entry_of(row):
    """Normalise a row into a queue entry. Hand-written rows with no command are kept (class `needs_command`) but never launched."""
    ev = row['evidence']
    relaunch = ev.get('relaunch') if isinstance(ev.get('relaunch'), dict) else {}
    cwd = str(relaunch.get('cwd') or '')
    cmd = str(relaunch.get('cmd') or '')
    if not cmd:
        a_cwd, a_cmd = split_action(row.get('required_action'))
        cwd, cmd = cwd or a_cwd, a_cmd
    name = str(relaunch.get('name') or ev.get('lane') or ev.get('preempted') or row.get('dedupe_group') or row.get('target_id') or '')
    typ = str(relaunch.get('type') or ev.get('type') or '')
    brief = str(relaunch.get('brief') or ev.get('brief') or '')
    argv, model = [], ''
    if cmd:
        try:
            argv = parse_cmd(cmd)[2]
        except ValueError:
            argv = []
    model = model_of(argv) or str(ev.get('model') or '')
    return {'id': row['id'], 'kind': row['kind'], 'name': name, 'type': typ, 'brief': brief, 'cwd': cwd, 'cmd': cmd, 'model': model,
            'issue': row.get('issue'), 'pr': row.get('pr'), 'created_at': row.get('created_at') or '', 'updated_at': row.get('updated_at') or '',
            'ev_priority': str(ev.get('priority') or ''), 'resume': '--resume' in argv, 'row': row}


# ---- priority and class ---------------------------------------------------------------------------------------------------------------

def gh_label_maps(runner=subprocess.run):
    """({issue: labels}, {pr: labels}) from two bulk gh calls (rate-limit friendly). None for a map that could not be read (UNAVAILABLE)."""
    def one(kind):
        try:
            done = runner(['gh', kind, 'list', '--repo', REPO, '--state', 'open', '--limit', '1000', '--json', 'number,labels'],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=60)
            if done.returncode:
                return None
            return {int(x['number']): {l['name'] for l in x.get('labels', [])} for x in json.loads(done.stdout)}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            return None
    labels_cmd = os.environ.get('PROXY_QUEUE_LABELS_CMD', '')
    if labels_cmd:  # tests: `<cmd> issue|pr` prints JSON [{number, labels:[names]}]
        def stub(kind):
            try:
                done = runner([*labels_cmd.split(), kind], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30)
                if done.returncode:
                    return None
                return {int(x['number']): set(x.get('labels', [])) for x in json.loads(done.stdout)}
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                return None
        return stub('issue'), stub('pr')
    return one('issue'), one('pr')


def classify(entry, issue_labels, pr_labels):
    """(priority name, source, class) from the brief header, then issue/PR labels, then the stored hint; unknown is P2 (never higher)."""
    r = rps()
    head = brief_head(entry['brief'])
    labels = set()
    for number, table in ((entry['issue'], issue_labels), (entry['pr'], pr_labels)):
        if str(number or '').isdigit() and table:
            labels |= table.get(int(number), set())
    m = BRIEF_PRIO.search(head)
    if m:
        prio, source = m.group(1).upper(), 'brief'
    else:
        rank = r.priority_rank(labels, '')
        if rank in RANK.values():
            prio, source = f'P{rank}', 'label'
        elif entry['ev_priority'] in RANK:
            prio, source = entry['ev_priority'], 'row'
        else:
            prio, source = DEFAULT_PRIORITY, 'default'
    if labels & r.REWORK_LABELS or REWORK_HEAD.search(head) or entry['resume']:
        cls = 'rework'  # resumes and preempted victims are work in flight: ready_pool_select puts rework first
    elif entry['type'] == 'hd-investigator':
        cls = 'repro'
    else:
        cls = 'new_issue'
    return prio, source, cls


def order(entries, issue_labels, pr_labels):
    """Entries with priority/class, sorted by ready_pool_select.sort_key (P0..P3, rework < repro < new, oldest first)."""
    r = rps()
    out = []
    for e in entries:
        prio, source, cls = classify(e, issue_labels, pr_labels)
        e = dict(e, priority=prio, priority_source=source, cls=cls)
        e['_key'] = r.sort_key({'priority_rank': RANK[prio], 'class': cls, 'created_at': e['created_at'],
                                'issue': int(e['issue']) if str(e['issue'] or '').isdigit() else e['id']})
        out.append(e)
    out.sort(key=lambda e: (e['_key'], e['id']))
    return out


def group_key(e):
    """Same role on the same PR/issue: two such rows are two requests for one piece of work (e.g. proxy-rw-14950 and proxy-rw-14950b)."""
    return (e['type'], str(e['pr'] or ''), str(e['issue'] or '')) if e['type'] and (e['pr'] or e['issue']) else None


def dedupe(entries):
    """(kept, dup_of). One entry per lane name, then one per role+target; the row with a command wins, then the most recently updated.
    dup_of maps a dropped row id to (kept row id, 'name'|'target'); chains are followed to the final kept row."""
    def rank(e):
        return (bool(e['cmd']), e['updated_at'], e['id'])
    dup_of, by_name = {}, {}
    for e in entries:
        cur = by_name.setdefault(e['name'] or f"row-{e['id']}", e)
        if cur is not e:
            keep, drop = (e, cur) if rank(e) > rank(cur) else (cur, e)
            by_name[e['name'] or f"row-{e['id']}"] = keep
            dup_of[drop['id']] = (keep['id'], 'name')
    kept, by_target = [], {}
    for e in by_name.values():
        g = group_key(e)
        if g is None:
            kept.append(e)
            continue
        cur = by_target.setdefault(g, e)
        if cur is not e:
            keep, drop = (e, cur) if rank(e) > rank(cur) else (cur, e)
            by_target[g] = keep
            dup_of[drop['id']] = (keep['id'], 'target')
    kept += list(by_target.values())
    for rid in list(dup_of):  # follow chains: A dropped for B by name, B dropped for C by target -> A follows C
        target, kind = dup_of[rid]
        while target in dup_of:
            target = dup_of[target][0]
        dup_of[rid] = (target, kind)
    return kept, dup_of


# ---- capacity ------------------------------------------------------------------------------------------------------------------------

def read_ps():
    try:
        return subprocess.check_output(['/bin/ps', '-axww', '-o', 'pid=,ppid=,command='], encoding='utf-8', errors='replace', timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None


def memory_probe():
    """(free_pct, swap_mb) as proxy-agent.sh proxy_agent_memory_gate reads them; a value is None when unreadable."""
    free = swap = None
    try:
        out = subprocess.run(['memory_pressure', '-Q'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
                             env={**os.environ, 'LC_ALL': 'C'}).stdout
        m = re.search(r'^System-wide memory free percentage:\s*([0-9]+)%\s*$', out, re.M)
        free = int(m.group(1)) if m else None
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        out = subprocess.run(['sysctl', '-n', 'vm.swapusage'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10,
                             env={**os.environ, 'LC_ALL': 'C'}).stdout
        m = re.search(r'\bused\s*=\s*([0-9]+(?:\.[0-9]+)?)([BKMGT])', out)
        if m:
            swap = float(m.group(1)) * (1024 ** ('BKMGT'.index(m.group(2)) - 2))
    except (OSError, subprocess.SubprocessError):
        pass
    return free, swap


def memory_gate(env, probe=memory_probe):
    """(ok, detail). Same thresholds as the launcher (free >= PROXY_AGENT_MIN_FREE_PCT 20, swap <= PROXY_AGENT_MAX_SWAP_MB 1024).
    An unreadable probe is reported UNAVAILABLE and does not hold the queue (the launcher makes the same call and stays the final gate)."""
    min_free = float(env.get('PROXY_AGENT_MIN_FREE_PCT') or 20)
    max_swap = float(env.get('PROXY_AGENT_MAX_SWAP_MB') or 1024)
    free, swap = probe()
    detail = f"free={'UNAVAILABLE' if free is None else free} swap_mb={'UNAVAILABLE' if swap is None else int(swap)}"
    if (free is not None and free < min_free) or (swap is not None and swap > max_swap):
        return False, detail
    return True, detail


def distinct_lanes(lanes):
    """One record per lane name.

    A spark or claude launch is two process lines: the spawn supervisor
    (`python -I -c ... /claude -p --name <lane> --model ...`, which waits on the child)
    and the lane process itself. proxy-preempt.live_lanes matches both, because the
    pattern is unanchored. proxy-agent.sh's own cap check (proxy_agent_process_policy)
    matches only a command that starts with the lane, so direct launches count each
    lane once. Counting process lines reports pool_full at twice the live lanes
    (spark 16/10, total 17/16). The lane name is the same unit the launcher admits.
    """
    seen = {}
    for lane in lanes:
        seen.setdefault(lane['name'], lane)
    return list(seen.values())


class Capacity:
    """Live-lane view for pacing and physical capacity; launcher decides at launch."""

    def __init__(self, ps_text, env, exclude=''):
        self.env, self.ps_text, self.exclude = env, ps_text, exclude
        self.lanes = pre().live_lanes(ps_text) if ps_text is not None else None
        if self.lanes is not None and exclude:  # the lane whose stop triggered this pass may still be in ps for a moment: it is already gone
            self.lanes = [l for l in self.lanes if l['name'] != exclude]
        if self.lanes is not None:
            self.lanes = distinct_lanes(self.lanes)
        self.names = {l['name'] for l in self.lanes} if self.lanes is not None else set()
        self.pool_live, self.total_live = {}, 0
        for l in self.lanes or []:
            self.pool_live[l['pool']] = self.pool_live.get(l['pool'], 0) + 1
            m = pre().manifest_of(l['name'])
            if m and m.get('type') in CAPPED:
                self.total_live += 1

    def headroom(self, entry):
        """(ok, why). ok is True/False; why names the full pool or `unknown_pool` (launcher decides)."""
        if self.lanes is None:
            return False, 'ps_unavailable'
        try:
            env, argv = v2_argv(entry, self.env)
            req = v2_request(entry, env, argv) if env['PROXY_LAUNCHER_V2'] == '1' else None
        except (OSError, ValueError) as exc:
            return False, 'launcher_route_refused:' + str(exc)
        if req is not None:
            v2 = launcher_v2()
            try:
                decision = v2.evaluate(req, env=env, name=self.exclude, ps_text=self.ps_text, offer=False)
            except (OSError, ValueError, subprocess.SubprocessError):
                return False, 'live_count_unavailable'
            if decision.model:
                return True, 'burn_headroom:' + decision.model
            if not decision.refused and any(v2.pool_of(model) == 'claude' and not reason.startswith('cooldown_until=')
                                            for model, reason in decision.reasons):
                possible, reason = v2.team_rotation_preview(env, name=self.exclude, ps_text=self.ps_text)
                if possible:
                    return True, reason
            if decision.preempt:
                return True, 'v2_launcher_preemption:' + decision.preempt[1]
            return False, 'v2_hold:' + ','.join(f'{model}:{reason}' for model, reason in decision.reasons)
        # Legacy resumes normally carry an exact pin; fall back to their manifest when omitted.
        pin = dispatch().option(argv, '--model') or entry['model']
        if not pin or pin == 'auto':
            resume = dispatch().option(argv, '--resume')
            if resume:
                pin = (pre().manifest_of(resume) or {}).get('model', '')
        pool = pre().pool_of(pin) if pin else ''
        if pool == 'grok':
            v2 = launcher_v2()
            pending, live_names = [], set()
            try:
                live = v2.live_pools(env, exclude=self.exclude, ps_text=self.ps_text,
                                     grok_pending=pending, grok_names=live_names).get('grok', 0)
            except (OSError, ValueError, subprocess.SubprocessError):
                return False, 'grok_live_unavailable'
            if live < 0:
                return False, 'grok_live_unavailable'
            issue = str(entry.get('issue') or '')
            reason = v2.grok_meter.refusal(env, entry['name'], issue, p0=entry.get('priority') == 'P0',
                                           pending=pending, live=live, live_names=live_names)
            if reason:
                return False, reason
        elif pool == 'spark':
            cap = launcher_v2().spark_limit(env)
            if self.pool_live.get(pool, 0) >= cap:
                return False, f"pool_full:{pool}:{self.pool_live.get(pool, 0)}/{cap}"
        return True, ('pool:' + pool) if pool else 'unknown_pool'

    def took(self, entry):
        pool = pre().pool_of(entry['model']) if entry['model'] else ''
        self.pool_live[pool] = self.pool_live.get(pool, 0) + 1
        if entry['type'] in CAPPED:
            self.total_live += 1


def open_pr_count():
    try:
        done = subprocess.run(['gh', 'pr', 'list', '--repo', REPO, '--state', 'open', '--limit', '1000', '--json', 'number'],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=60)
        if done.returncode:
            return None
        return len(json.loads(done.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


# ---- state: lock, cooldown -----------------------------------------------------------------------------------------------------------

class Busy(Exception):
    pass


def take_lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    fh = open(STATE_DIR / 'drain.lock', 'w')
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise Busy()
    return fh


def read_attempts():
    try:
        data = json.loads((STATE_DIR / 'attempts.json').read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_attempts(data, now):
    keep = {k: v for k, v in data.items() if isinstance(v, dict) and (v.get('needs_pm') or now - float(v.get('at', 0)) < 86400)}
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = STATE_DIR / '.attempts.tmp'
    tmp.write_text(json.dumps(keep))
    os.replace(tmp, STATE_DIR / 'attempts.json')


def lane_key(name):
    """Retry state is keyed by LANE NAME: a refused launch makes the launcher write a brand-new row id for the same lane, so a row-id key never repeats."""
    return f'lane:{name}'


def cmd_fp(entry):
    """Fingerprint of what would run. A changed command (PM fixed the row) is a new request and clears the lane's retry state."""
    return hashlib.sha256(f"{entry['cwd']}\0{entry['cmd']}".encode()).hexdigest()[:16]


def backoff_s(n):
    """Wait before the next launch of a lane that never came up n times in a row: COOLDOWN_S, x2 per miss, capped at 1 h."""
    return min(COOLDOWN_S * (2 ** max(0, min(int(n), 6))), 3600)


def attempt_gate(attempts, entry, now):
    """(state, why) when this lane must not be launched now (`needs_pm` parked, or `skipped` inside its backoff), else None."""
    a = attempts.get(lane_key(entry['name']))
    if not isinstance(a, dict) or a.get('fp') != cmd_fp(entry):
        return None
    if a.get('needs_pm'):
        return 'needs_pm', str(a.get('reason') or 'parked after repeated launch failures')
    wait, age = backoff_s(a.get('n', 0)), now - float(a.get('at', 0))
    if age < wait:
        return 'skipped', f"cooldown {int(wait - age)}s (attempt {int(a.get('n', 0))}, last={a.get('last', '?')})"
    return None


def brief_path(entry, env=None, parsed=None):
    """The prompt file the launcher reads, resolved against the launch cwd (see row_brief). '' when the command names none or is malformed."""
    try:
        ns = parsed or launch_of(entry, env)[1]
    except ValueError:
        return ''
    path = row_brief(entry, ns)
    return path if not path or os.path.isabs(path) else os.path.join(entry['cwd'], path)


def brief_problem(entry, env=None):
    """None when the command is well-formed and the prompt file exists, is readable and non-empty (the launcher exits rc 2 `prompt_file_missing_or_empty`
    otherwise), else a reason."""
    try:
        parse_cmd(entry['cmd'])
    except ValueError:
        return 'brief_path_missing_in_command'
    try:
        ns = launch_of(entry, env)[1]
    except ValueError as exc:
        return 'argv_malformed:' + str(exc)[:120]
    if ns.resume is not None and ns.resume != entry.get('name'):
        return 'resume_lane_mismatch'
    path = brief_path(entry, env, ns)
    if not path:
        return 'brief_path_missing_in_command'
    try:
        if os.path.isfile(path) and os.access(path, os.R_OK) and os.path.getsize(path) > 0:
            return None
    except OSError:
        pass
    return f'brief_unreadable:{path}'


def age_seconds(created_at, now):
    try:
        t = datetime.datetime.fromisoformat(str(created_at).replace('Z', '+00:00'))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    return now - t.timestamp()


def stale_check(entry, first_seen, now, state_of):
    """None when a launch may go ahead; else (state, why). A row whose lane has been waiting longer than STALE_S is relaunched only when its
    PR (else issue) is verifiably still open: closed/merged -> skipped (prune resolves it), no target or gh unreadable -> not launched."""
    age = age_seconds(first_seen, now)
    if age is None:
        return 'held', 'stale_check_unavailable: created_at unreadable'
    if age < STALE_S:
        return None
    hours = int(age // 3600)
    for kind, number in (('pr', entry['pr']), ('issue', entry['issue'])):
        if str(number or '').isdigit():
            st, merged = state_of(kind, int(number))
            if st is None:
                return 'held', f'stale_{hours}h: gh {kind} #{number} state UNAVAILABLE'
            if st == 'OPEN':
                return None
            return 'skipped', f"stale_{hours}h: {kind.upper()} #{number} is {'MERGED' if merged else st}; not relaunched (prune resolves the row)"
    return 'needs_pm', f'stale_{hours}h: no issue/PR number to check; PM decides'


# ---- ledger writes (the CLI only, never raw SQL) -------------------------------------------------------------------------------------

def ledger(args):
    try:
        done = subprocess.run([sys.executable, PM_OPS_CLI, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
        return done.returncode, (done.stdout + done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, type(exc).__name__


def resolve_row(entry, reason):
    """Compare-and-set resolve: skipped when the row changed since it was read (e.g. the launcher re-queued it after a refusal)."""
    rc, out = ledger(['obligation-resolve', '--kind', entry['kind'], '--id', str(entry['id']), '--if-unclaimed',
                      '--expect-updated-at', entry['updated_at'], '--reason', reason])
    return rc == 0, out


# ---- launch ----------------------------------------------------------------------------------------------------------------------------

def lane_running(name):
    """(pid, running_at) when the lane registry or ps shows `name` running, else None."""
    try:
        data = json.loads((RUNS / name / 'manifest.json').read_text())
    except (OSError, ValueError):
        data = {}
    if data.get('state') == 'running' and not data.get('finished_at'):
        return data.get('pid'), data.get('running_at')
    return None


def all_pools_full(log):
    """Only exempt a refusal when this launch proves every eligible model hit a numeric pool cap."""
    summaries = re.findall(r'proxy-agent: REFUSED no usable tier model \(([^\n]*)\)', log)
    if len(summaries) != 1:
        return False
    items = [item.rsplit(':', 1) for item in summaries[0].split(',')]
    if any(len(item) != 2 or item[1] not in ('pool_cap', 'unfenced_ineligible') for item in items):
        return False
    capped = [item[0] for item in items if item[1] == 'pool_cap']
    checks = re.findall(r'proxy-agent: pool_checked model=(\S+) pool=\S+ live=(\d+) cap=(\d+)', log)
    return bool(capped) and all(any(model == m and int(live) >= int(cap) for model, live, cap in checks) for m in capped)


def launch(entry, env, popen=subprocess.Popen, sleep=time.sleep, clock=time.time):
    """Replay the row through the current dispatcher; return (state, detail)."""
    try:
        routed, argv = v2_argv(entry, env)
    except (OSError, ValueError) as exc:
        return 'failed', 'launcher_route_refused:' + str(exc)
    # Stored launcher paths are custody metadata, not the executable. Always use
    # this release's shim, even for rows created by an older release.
    launcher = str(V2_SHIM)
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = STATE_DIR / f"launch-{entry['name']}.log"
    logf = open(log_path, 'ab')
    log_start = logf.tell()
    base = {k: v for k, v in routed.items() if not ENV_SCRUB.match(k)}
    base['PROXY_AGENT_NAME'] = entry['name']
    if base.get('PROXY_LAUNCHER_V2') == '1':
        base['PROXY_LAUNCHER_QUEUE_REPLAY'] = '1'  # queue cannot accept an in-process offer
    before = lane_running(entry['name'])  # a stale `running` manifest from an earlier killed run is not proof that THIS launch came up
    try:
        proc = popen([launcher, *argv], env=base, cwd=entry['cwd'], stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                     start_new_session=True)
    except OSError as exc:
        return 'failed', type(exc).__name__
    finally:
        logf.close()
    deadline = clock() + CONFIRM_S
    while True:
        up = lane_running(entry['name'])
        if up and up != before:
            return 'running', f'pid={up[0]}'
        rc = proc.poll()
        if rc is not None:
            up = lane_running(entry['name'])
            if up and up != before:
                return 'running', f'pid={up[0]}'
            detail = f'rc={rc}'
            if rc == 74:
                try:
                    with log_path.open('rb') as log:
                        log.seek(log_start)
                        output = log.read(256 * 1024).decode('utf-8', 'replace')
                        if all_pools_full(output) or ('proxy-agent: NO_CAPACITY' in output and base.get('PROXY_LAUNCHER_V2') == '1'):
                            detail += ' all_pools_full'
                except OSError:
                    pass  # missing evidence is not proof of capacity
            return ('refused' if rc in (74, 75) else 'failed'), detail
        if clock() >= deadline:
            return 'pending', f'launcher pid={proc.pid} not yet confirmed running'
        sleep(0.5)


def p0_marker_brief(entry):
    """Path of a drainer-owned one-line brief `PRIORITY: P0` (proxy-preempt.py reads only the FIRST line of --brief), or '' when unwritable."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = STATE_DIR / f"p0-marker-{re.sub(r'[^A-Za-z0-9._-]', '_', entry['name'])[:80]}.md"
        path.write_text(f"PRIORITY: P0\nQueue row {entry['id']} lane {entry['name']}; priority taken from the pm-ops row hint (no issue/PR number).\n")
        return str(path)
    except OSError:
        return ''


def preempt_for(entry, env, runner=subprocess.run):
    """P0 whose pool is at cap: ask proxy-preempt.py to stop the lowest-priority live lane in that pool (P3 before P2 before P1, never a P0,
    newest-started among equals, custody checks, WIP preserved, victim re-queued as proxy_relaunch). rc 0 = a slot is free."""
    pool = pre().pool_of(entry['model']) if entry['model'] else ''
    if not pool:
        return False, 'unknown_pool'
    ref = next((str(n) for n in (entry['issue'], entry['pr']) if str(n or '').isdigit()), '')
    override = f'P0:{ref}' if ref else ''  # the helper's P0 identity is `P0:<number>` (issue, else PR) or a brief first line `PRIORITY: P0`
    brief = entry['brief']
    if not override and not BRIEF_P0_FIRST.match(brief_head(brief, 256)):
        brief = p0_marker_brief(entry)  # a number-less P0 (priority from a row hint): hand the helper a one-line marker brief it can read
    args = [sys.executable, '-I', str(helper_path('proxy-preempt.py')), '--launch-name', entry['name'], '--model', entry['model'],
            '--pool-full', pool, '--wait', env.get('PROXY_PREEMPT_WAIT_S', '120')]
    if override:
        args += ['--override', override]
    if brief:
        args += ['--brief', brief]
    try:
        done = runner(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=240, env={**env, 'PROXY_AGENT_PREEMPT': '1'})
    except (OSError, subprocess.SubprocessError) as exc:
        return False, type(exc).__name__
    tail = (done.stdout or '').strip().splitlines()[-1:] or ['']
    return done.returncode == 0, 'rc=%s %s' % (done.returncode, tail[0][:160])


def drain_launch_rows(trigger, only_name='', dry=False, env=None, ps_text=None, rows=None, labels=None, probe=memory_probe, launcher=launch,
                      preempter=preempt_for, resolver=resolve_row, pr_count=open_pr_count, now=None, state_of=None,
                      *, v2_only=False, v2_lane=''):
    """One pass over the proxy_relaunch + agent_launch_queued rows. Returns a list of result dicts (one per considered entry)."""
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    results = []

    def note(e, state, why='', quiet=False):
        results.append({'id': e['id'], 'name': e['name'], 'priority': e.get('priority'), 'state': state, 'why': why,
                        'issue': e.get('issue'), 'pr': e.get('pr')})
        if not quiet:
            say(f"  row={e['id']} kind={e['kind']} lane={e['name'] or '?'} {e.get('priority', '?')}/{e.get('cls', '?')} -> {state}" + (f' ({why})' if why else ''))

    rows = open_rows() if rows is None else rows
    all_entries = [entry_of(r) for r in rows]
    first_seen = {}  # oldest row per lane: the launcher re-writes a refused lane as a NEW row, so the newest row's age says nothing about the wait
    for e in all_entries:
        if e['name'] and e['created_at'] and e['created_at'] < first_seen.get(e['name'], '~'):
            first_seen[e['name']] = e['created_at']
    eligible = all_entries
    if v2_only or v2_lane:
        def opted_in(e):
            try:
                return parse_cmd(e['cmd'])[0].get('PROXY_LAUNCHER_V2') == '1'
            except ValueError:
                return False
        eligible = [e for e in all_entries if (not v2_lane or e['name'] == v2_lane) and opted_in(e)]
    entries, dups = dedupe(eligible)  # --name excludes the stopped lane from the live count, not the queue
    state_of = state_of or gh_state
    if labels is None:
        labels = gh_label_maps()
    ordered = order(entries, *labels)
    say(f"PROXY_QUEUE_DRAIN trigger={trigger} rows={len(rows)} lanes_queued={len(ordered)} duplicates={len(dups)} "
        f"labels={'UNAVAILABLE' if labels[0] is None or labels[1] is None else 'ok'}{' DRY' if dry else ''}")
    if not ordered:
        return results
    fixed_ps = ps_text is not None  # tests inject a fixed table; otherwise re-read ps after a preemption
    ps_text = ps_text if fixed_ps else read_ps()
    cap = Capacity(ps_text, env, exclude=only_name if trigger == 'stop' else '')
    if cap.lanes is None:
        say('PROXY_QUEUE_DRAIN UNAVAILABLE reason=ps_unreadable')
        return results
    mem_ok, mem_detail = memory_gate(env, probe)
    say(f"  memory: {'ok' if mem_ok else 'HOLD'} {mem_detail}")
    attempts = read_attempts()
    open_names = {e['name'] for e in all_entries}
    gone = [k for k, v in attempts.items() if k.startswith(('lane:', 'brief:')) and k.split(':', 1)[1] not in open_names
            and isinstance(v, dict) and v.get('needs_pm')]
    for k in gone:  # the row was resolved or removed (PM acted): drop its parked state
        del attempts[k]
    if gone and not dry:
        write_attempts(attempts, now)
    launched = 0
    prs = None
    for e in ordered:
        why = validate(e)
        if why:
            note(e, 'skipped', why)
            continue
        if e['name'] in cap.names:
            up = lane_running(e['name'])
            if up and not dry:
                if attempts.pop(lane_key(e['name']), None) is not None:
                    write_attempts(attempts, now)
                ok, out = resolver(e, f"proxy-queue-drain: lane {e['name']} is running (pid={up[0]}); relaunch confirmed")
                note(e, 'resolved' if ok else 'running', 'lane already running' + ('' if ok else f'; resolve skipped: {out[:80]}'))
            else:
                note(e, 'running', 'lane already running')
            continue
        if (RUNS / e['name'] / 'active').exists():
            note(e, 'skipped', 'launch_in_flight')
            continue
        bad = brief_problem(e, env)
        bkey = f"brief:{e['name']}"
        if bad:
            prev = attempts.get(bkey)
            if isinstance(prev, dict) and prev.get('needs_pm') and prev.get('reason') == bad:
                note(e, 'parked', bad, quiet=True)  # already reported to PM: stays in needs-pm.json until the file returns or the row is resolved
            else:
                if not dry:
                    attempts[bkey] = {'at': now, 'needs_pm': True, 'reason': bad}
                    write_attempts(attempts, now)
                note(e, 'needs_pm', bad)
            continue
        if attempts.pop(bkey, None) is not None and not dry:  # the file is back: un-park
            write_attempts(attempts, now)
        gate = attempt_gate(attempts, e, now)
        if gate:
            note(e, *gate)
            continue
        if launched >= MAX_LAUNCH:
            note(e, 'skipped', 'pass_limit')
            continue
        stale = stale_check(e, first_seen.get(e['name'], e['created_at']), now, state_of)
        if stale:
            note(e, *stale)
            continue
        p0 = e['priority'] == 'P0'
        if e['cls'] == 'new_issue' and e['type'] in DEV_TYPES and not p0:
            if prs is None:
                prs = pr_count()
            if prs is None or prs >= PR_CAP:
                note(e, 'held', 'pr_cap_unavailable' if prs is None else f'pr_cap {prs}/{PR_CAP}')
                continue
        if not mem_ok:
            note(e, 'held', 'memory_pressure')
            continue
        ok, room = cap.headroom(e)
        if not ok and p0 and room.startswith('pool_full') and os.environ.get('PROXY_QUEUE_P0_PREEMPT', '1') != '0':
            if dry:
                note(e, 'would_preempt', room)
                continue
            freed, detail = preempter(e, env)
            say(f"  preempt for P0 row={e['id']} lane={e['name']}: {'slot freed' if freed else 'no slot'} ({detail})")
            if not freed:
                note(e, 'held', f'{room}; preempt: {detail}')
                continue
            if not fixed_ps:
                cap = Capacity(read_ps(), env)  # the victim is gone: recount so later rows see the real pool
            ok, room = True, 'preempted'
        if not ok:
            note(e, 'held', room)
            continue
        if dry:
            note(e, 'would_launch', room)
            launched += 1
            cap.took(e)
            continue
        key, fp = lane_key(e['name']), cmd_fp(e)
        prev = attempts.get(key) if isinstance(attempts.get(key), dict) and attempts[key].get('fp') == fp else {}
        rec = {'at': now, 'n': int(prev.get('n', 0)) + 1, 'last': 'launching', 'fp': fp}  # counted BEFORE the launch: a crash mid-launch still costs a try
        attempts[key] = rec
        write_attempts(attempts, now)
        state, detail = launcher(e, env)
        launched += 1
        if state == 'running':
            cap.took(e)
            attempts[key] = {'at': now, 'n': 0, 'last': 'launched', 'fp': fp}  # success: n resets, the base cooldown still stops an instant relaunch
            write_attempts(attempts, now)
            ok, out = resolver(e, f"proxy-queue-drain ({trigger}): relaunched {e['name']} with the row's command; {detail}")
            note(e, 'launched', detail + ('' if ok else f'; resolve skipped: {out[:80]}'))
            continue
        rec.update(last=state, detail=detail[:160])
        if state == 'refused' and detail == 'rc=74 all_pools_full':
            rec['n'] = int(prev.get('n', 0))  # capacity pressure is not a failed attempt; retain cooldown
        if state == 'failed':  # rc != 0/74/75 (e.g. rc 2: brief, checkout, dirty tree): deterministic, waiting does not fix it
            rec.update(needs_pm=True, reason=f'launch_failed {detail}')
        elif rec['n'] >= MAX_TRIES:  # refused/pending over and over: the drainer's headroom view and the launcher's disagree
            rec.update(needs_pm=True, reason=f"no_launch_after_{rec['n']}_attempts last={state} {detail}")
        write_attempts(attempts, now)
        note(e, 'needs_pm' if rec.get('needs_pm') else state, rec.get('reason') or detail)
    return results


# ---- cleanup_pr rows ---------------------------------------------------------------------------------------------------------------------
# Teammate request (session heydonna-app-1b, claiming the same Rajiv approval; provenance NOT verified by this lane): nothing launched a cleanup
# lane for open `cleanup_pr` rows. Gated by PROXY_QUEUE_CLEANUP (default on, `0` = off). One cap-exempt cleanup-pr-runner lane per MERGED PR,
# oldest first, idempotent per PR. The row is never resolved here: the lane resolves it with the pm-cleanup-pr caller's evidence.

CLEANUP_TYPE = 'cleanup-pr-runner'
CLEANUP_CWD = os.environ.get('PROXY_QUEUE_CLEANUP_CWD', str(HOME / 'Downloads/projects/heydonna-app'))
CLEANUP_COOLDOWN_S = int(os.environ.get('PROXY_QUEUE_CLEANUP_COOLDOWN_S', '3600'))  # per PR: a lane runs up to ~1h before it may be retried
CLEANUP_PER_DAY = int(os.environ.get('PROXY_QUEUE_CLEANUP_PER_DAY', '3'))  # launches per PR per 24h, so a failing lane cannot loop
CLEANUP_PER_PASS = int(os.environ.get('PROXY_QUEUE_CLEANUP_PER_PASS', '2'))
CLEANUP_LIVE_MAX = int(os.environ.get('PROXY_QUEUE_CLEANUP_LIVE_MAX', '3'))  # live cleanup lanes at once (they are cap-exempt, so bound them here)


def open_cleanup_rows(db=None):
    """Open `cleanup_pr` rows that carry a PR number (read-only), oldest first."""
    con = sqlite3.connect(f'file:{Path(db or DB)}?mode=ro', uri=True, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        cur = con.execute("SELECT id, created_at, updated_at, pr, evidence_json FROM obligations "
                          "WHERE status='open' AND kind='cleanup_pr' AND pr IS NOT NULL ORDER BY created_at, pr, id")
        out = []
        for r in cur.fetchall():
            row = dict(r)
            try:
                ev = json.loads(row.pop('evidence_json') or '{}')
            except ValueError:
                ev = {}
            row['evidence'] = ev if isinstance(ev, dict) else {}
            out.append(row)
        return out
    finally:
        con.close()


def cleanup_merged(ev):
    """True when the row's own evidence says the PR is MERGED (merge is permanent, so a stale snapshot is still proof)."""
    live = ev.get('live_pr') if isinstance(ev.get('live_pr'), dict) else {}
    return str(ev.get('state') or live.get('state') or '').upper() == 'MERGED' or bool(ev.get('mergedAt') or live.get('mergedAt'))


def live_cleanup_lanes(ps_text):
    """[{name, text}] for each live cleanup-pr-runner lane (ps + run registry); text = lane name + its brief, searched for PR numbers."""
    out = []
    for lane in distinct_lanes(pre().live_lanes(ps_text or '')):
        m = pre().manifest_of(lane['name'])
        if not m or CLEANUP_TYPE not in (m.get('type'), m.get('role')):
            continue
        text = ''
        for key in ('brief', 'original_brief'):
            text = brief_head(m.get(key), 65536) if m.get(key) else ''
            if text:
                break
        out.append({'name': lane['name'], 'text': f"{lane['name']}\n{text}"})
    return out


def cleanup_covered(pr, lanes):
    """Name of a live cleanup lane that already names PR `pr` (e.g. a batch lane), else None."""
    pat = re.compile(rf'(?<![0-9]){int(pr)}(?![0-9])')
    return next((l['name'] for l in lanes if pat.search(l['text'])), None)


def cleanup_entry(pr, write=True):
    """Queue entry for one cleanup lane. Built here from the integer PR number: nothing from the DB row reaches the command or the brief."""
    pr = int(pr)
    name = f'proxy-cleanup-{pr}'
    brief = STATE_DIR / 'cleanup-briefs' / f'cleanup-{pr}.md'
    if write:
        brief.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        brief.write_text(
            f"Post-merge cleanup for PR #{pr} in {REPO}, queued by proxy-queue-drain because a pm-ops cleanup_pr row is open for it.\n"
            f"Run Skill(pm-cleanup-pr) (the post-cutover journaled caller; it overrides legacy cleanup-pr helper instructions). Read the live PR and its\n"
            f"linked issue from GitHub for the exact head, merge commit and linked closing issue (none -> cleanup_mode=merged_pr_issue_less).\n"
            f"If the PR is not MERGED, stop and report that. Success = verified `pm-state:closed-clean` on the PR through the caller; resolve the\n"
            f"cleanup_pr row only through pm-ops.py with that evidence. Never fabricate a transition-thread mapping; no customer messages; never read env files.\n")
    cmd = ' '.join(shlex.quote(t) for t in ['env', f'PROXY_AGENT_NAME={name}', 'PROXY_AGENT_SANDBOX=0', LAUNCHER, CLEANUP_TYPE, str(brief)])
    return {'id': f'cleanup:{pr}', 'kind': 'cleanup_pr', 'name': name, 'type': CLEANUP_TYPE, 'brief': str(brief), 'cwd': CLEANUP_CWD, 'cmd': cmd,
            'model': '', 'pr': pr}


def drain_cleanup(trigger, dry=False, env=None, ps_text=None, rows=None, probe=memory_probe, launcher=launch, now=None, queued_names=()):
    """Launch cleanup lanes for open cleanup_pr rows (oldest first). Cap-exempt, so only the memory gate, a live-lane bound and per-PR limits apply."""
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    results = []
    if env.get('PROXY_QUEUE_CLEANUP', '1') == '0':
        say('PROXY_QUEUE_CLEANUP off (PROXY_QUEUE_CLEANUP=0)')
        return results
    rows = open_cleanup_rows() if rows is None else rows
    if not rows:
        return results
    ps_text = read_ps() if ps_text is None else ps_text
    if ps_text is None:
        say('PROXY_QUEUE_CLEANUP UNAVAILABLE reason=ps_unreadable')
        return results
    lanes = live_cleanup_lanes(ps_text)
    say(f"PROXY_QUEUE_CLEANUP trigger={trigger} rows={len(rows)} live_cleanup_lanes={len(lanes)}{' DRY' if dry else ''}")
    attempts = read_attempts()
    launched, live_n, seen = 0, len(lanes), set()

    def note(row, state, why=''):
        results.append({'id': row['id'], 'pr': row['pr'], 'state': state, 'why': why})
        say(f"  cleanup row={row['id']} pr=#{row['pr']} -> {state}" + (f' ({why})' if why else ''))

    for row in sorted(rows, key=lambda r: (str(r.get('created_at') or ''), int(r['pr']), r['id'])):
        pr = int(row['pr'])
        entry = cleanup_entry(pr, write=False)
        key = f'cleanup:{pr}'
        prev = attempts.get(key, {}) if isinstance(attempts.get(key), dict) else {}
        age = now - float(prev.get('at', 0))
        covered = cleanup_covered(pr, lanes)
        if pr in seen:
            note(row, 'skipped', 'duplicate_row_for_pr')
        elif not cleanup_merged(row['evidence']):
            note(row, 'skipped', 'not_merged')
        elif covered:
            note(row, 'skipped', f'covered_by_live_lane:{covered}')
        elif entry['name'] in queued_names:
            note(row, 'skipped', 'queued_as_proxy_relaunch_row')
        elif lane_running(entry['name']) or (RUNS / entry['name'] / 'active').exists():
            note(row, 'skipped', 'lane_running_or_launching')
        elif age < CLEANUP_COOLDOWN_S:
            note(row, 'skipped', f'cooldown {int(CLEANUP_COOLDOWN_S - age)}s')
        elif int(prev.get('n', 0)) >= CLEANUP_PER_DAY and age < 86400:
            note(row, 'skipped', f'daily_limit {CLEANUP_PER_DAY}')
        elif launched >= CLEANUP_PER_PASS:
            note(row, 'skipped', 'pass_limit')
        elif live_n >= CLEANUP_LIVE_MAX:
            note(row, 'held', f'live_cleanup_cap {live_n}/{CLEANUP_LIVE_MAX}')
        else:
            ok, detail = memory_gate(env, probe)
            if not ok:
                note(row, 'held', f'memory_pressure {detail}')
            elif dry:
                note(row, 'would_launch', entry['name'])
                launched += 1
                live_n += 1
            else:
                try:
                    entry = cleanup_entry(pr, write=True)
                    bad = validate(entry)
                    if bad:
                        note(row, 'skipped', bad)
                        seen.add(pr)
                        continue
                    attempts[key] = {'at': now, 'n': (int(prev.get('n', 0)) + 1) if age < 86400 else 1, 'name': entry['name']}
                    write_attempts(attempts, now)
                    state, detail = launcher(entry, env)
                except OSError as exc:  # unwritable brief/state dir: this PR waits for the next pass
                    note(row, 'failed', type(exc).__name__)
                    seen.add(pr)
                    continue
                launched += 1
                live_n += 1 if state in ('running', 'pending') else 0
                note(row, 'launched' if state == 'running' else state, detail)
        seen.add(pr)
    return results


# ---- feed: pull NEW work when capacity is free ----------------------------------------------------------------------------------------
# Rajiv D0AMF0XE6TS thread 1795763208.280539, ts 1795775555.833399 ("it's supposed launch the proxies whenever slot frees up"; queue approval
# ts 1795760654.811569; S172 ts 1795704360.880439). After the queued rows, free capacity is filled from the Ready Pool: ONE ready_pool_select.py
# pass for the ranking, `--check <issue>` per candidate (the selector stays the only eligibility logic), one hd-builder lane per issue.
# Only `new_issue` picks are fed; rework/repro stay with PM. Off with PROXY_QUEUE_FEED=0 (the PROXY_QUEUE_DRAIN=0 kill switch is the triggers').

def run_selector(args, env, runner=subprocess.run):
    """(payload dict | None, reason). Runs the Ready Pool selector; a timeout or unreadable output is a reason, never a guess."""
    base = {k: v for k, v in env.items() if not ENV_SCRUB.match(k)}
    try:
        done = runner([sys.executable, SELECTOR, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=SELECT_TIMEOUT_S,
                      env=base, cwd=str(SCRIPTS))
    except subprocess.TimeoutExpired:
        return None, f'selector_timeout_{SELECT_TIMEOUT_S}s'
    except (OSError, subprocess.SubprocessError) as exc:
        return None, type(exc).__name__
    out = (done.stdout or '').strip()
    for text in (out, out.splitlines()[-1] if out else ''):
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data, ''
    return None, f'selector_unreadable rc={done.returncode}'


def feed_entry(issue, priority, write=True):
    """Queue one builder using only the integer issue number and validated priority."""
    issue = int(issue)
    priority = priority if priority in RANK else DEFAULT_PRIORITY
    name = f'proxy-build-{issue}'
    brief = STATE_DIR / 'feed-briefs' / f'build-{issue}.md'
    if write:
        brief.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        brief.write_text(
            f"MODE: IMPLEMENT\n"
            f"ISSUE: #{issue}\n"
            f"Priority: {priority}\n"
            f"Plan (docs/plans/issue-{issue}-*.md + Parity Inventory when changing an existing user-facing flow) → codex-plan-reviewer, "
            f"implement → codex-code-reviewer, remote-box self-QA (Route A/B/C) → codex-qa-reviewer, each capped at 2 rounds; "
            f"then DRAFT PR (Closes #{issue}) and hand off once.\n"
            f"Do not post to Slack. Commit/push every 30 min. On exit remove your /tmp worktree if clean and pushed.\n")
    cmd = ' '.join(shlex.quote(t) for t in ['env', f'PROXY_AGENT_NAME={name}', 'PROXY_AGENT_SANDBOX=0', LAUNCHER, FEED_TYPE, str(brief)])
    return {'id': f'feed:{issue}', 'kind': 'feed', 'name': name, 'type': FEED_TYPE, 'brief': str(brief), 'cwd': FEED_CWD, 'cmd': cmd, 'model': '',
            'issue': issue, 'priority': priority, 'cls': 'new_issue'}


def feed_owner(issue, name, lane_issues, queued_issues, now):
    """Why this issue must not get another builder lane (live lane, queued row, or recent builder/legacy planner run), else None.
    An open PR that owns the issue is the selector's own exclusion; `--check` refuses such a pick."""
    if issue in queued_issues:
        return 'queued_row_for_issue'
    pat = re.compile(rf'(?<![0-9]){issue}(?![0-9])')
    for lane, lane_issue in lane_issues:
        if lane == name or str(lane_issue or '') == str(issue) or pat.search(lane):
            return f'live_lane:{lane}'
    for owner_name in (name, f'proxy-plan-{issue}'):
        if lane_running(owner_name) or (RUNS / owner_name / 'active').exists():
            return f'live_lane:{owner_name}'
        try:
            age = now - os.path.getmtime(RUNS / owner_name / 'manifest.json')
        except OSError:
            continue
        if age < FEED_REFEED_S:
            return f'planned_recently:{owner_name} {int(max(age, 0) // 60)}m ago'
    return None


def drain_feed(trigger, only_name='', dry=False, env=None, ps_text=None, probe=memory_probe, launcher=launch, pr_count=open_pr_count, now=None,
               queued_issues=(), launched_rows=0, runner=subprocess.run):
    """Fill free capacity with up to FEED_PER_PASS builder lanes from the Ready Pool. Cheap gates run first so a full pool never pays for the selector."""
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    results = []

    def note(issue, state, why='', priority=None):
        results.append({'id': f'feed:{issue}' if issue else 'feed', 'name': f'proxy-build-{issue}' if issue else '', 'priority': priority, 'state': state,
                        'why': why, 'issue': issue})
        if state != 'parked':
            say(f"  feed {('#' + str(issue)) if issue else 'pass'} -> {state}" + (f' ({why})' if why else ''))

    if env.get('PROXY_QUEUE_FEED', '1') == '0':
        say('PROXY_QUEUE_FEED off (PROXY_QUEUE_FEED=0)')
        return results
    fixed_ps = ps_text is not None  # tests inject a fixed table; a live read already sees the lanes the queue rows just started
    cap = Capacity(ps_text if fixed_ps else read_ps(), env, exclude=only_name if trigger == 'stop' else '')
    if cap.lanes is None:
        note(0, 'unavailable', 'ps_unreadable')
        return results
    if fixed_ps:
        cap.total_live += int(launched_rows)
    stub = {'type': FEED_TYPE, 'model': ''}
    ok, room = cap.headroom(stub)
    if not ok:
        note(0, 'held', room)
        return results
    mem_ok, mem_detail = memory_gate(env, probe)
    if not mem_ok:
        note(0, 'held', f'memory_pressure {mem_detail}')
        return results
    prs = pr_count()
    if prs is None or prs >= PR_CAP:
        note(0, 'held', 'pr_cap_unavailable' if prs is None else f'pr_cap {prs}/{PR_CAP}')
        return results
    say(f"PROXY_QUEUE_FEED trigger={trigger} live={cap.total_live} prs={prs}/{PR_CAP} memory: {mem_detail}{' DRY' if dry else ''}")
    data, why = run_selector(['--limit', str(FEED_CONSIDER)], env, runner)
    if data is None or data.get('status') == 'UNAVAILABLE':
        note(0, 'unavailable', why or str(data.get('reason') or 'selector UNAVAILABLE')[:160])
        return results
    ranked = [c for c in (data.get('ranked') or []) if isinstance(c, dict) and str(c.get('issue') or '').isdigit()]
    pick = data.get('pick') if isinstance(data.get('pick'), dict) else None
    if pick and not any(c['issue'] == pick.get('issue') for c in ranked):
        ranked.insert(0, pick)
    if not ranked:
        note(0, 'skipped', 'selector_no_candidate')
        return results
    lane_issues = [(l['name'], (pre().manifest_of(l['name']) or {}).get('issue')) for l in cap.lanes]
    attempts = read_attempts()
    launched = 0
    for c in ranked[:FEED_CONSIDER]:
        if launched >= FEED_PER_PASS:
            break
        n, prio = int(c['issue']), c.get('priority')
        if c.get('class') != 'new_issue':
            note(n, 'skipped', f"class_{c.get('class')}: rework/repro stays with PM", prio)
            continue
        entry = feed_entry(n, prio, write=False)
        owner = feed_owner(n, entry['name'], lane_issues, set(queued_issues), now)
        if owner:
            note(n, 'skipped', owner, prio)
            continue
        bad = validate(entry)
        if bad:
            note(n, 'skipped', bad, prio)
            continue
        key = f"feed:{entry['name']}"
        old_attempt = attempts.get(f'feed:proxy-plan-{n}')
        prev = attempts.get(key) if isinstance(attempts.get(key), dict) else old_attempt if isinstance(old_attempt, dict) else {}
        if prev.get('needs_pm'):
            note(n, 'parked', str(prev.get('reason') or 'parked after launch failures'), prio)
            continue
        wait, age = backoff_s(prev.get('n', 0)), now - float(prev.get('at', 0))
        if prev and age < wait:
            note(n, 'skipped', f"cooldown {int(wait - age)}s (last={prev.get('last', '?')})", prio)
            continue
        verdict, why = run_selector(['--check', str(n)], env, runner)
        status = (verdict or {}).get('status') or 'UNAVAILABLE'
        if status != 'ok':
            reason = why or str((verdict or {}).get('reason') or '')[:120]
            note(n, 'skipped', f'check:{status}' + (f' {reason}' if reason else ''), prio)
            if status in ('PRIORITY_INVERSION', 'UNAVAILABLE', 'PR_CAP'):  # a better pick exists / the selector cannot answer: stop, never skip past it
                break
            continue
        ok, room = cap.headroom(entry)
        if not ok:
            note(n, 'held', room, prio)
            break
        mem_ok, mem_detail = memory_gate(env, probe)
        if not mem_ok:
            note(n, 'held', f'memory_pressure {mem_detail}', prio)
            break
        if dry:
            note(n, 'would_launch', entry['name'], prio)
            launched += 1
            cap.took(entry)
            continue
        try:
            entry = feed_entry(n, prio, write=True)
        except OSError as exc:  # unwritable state dir: this issue waits for the next pass
            note(n, 'failed', type(exc).__name__, prio)
            continue
        rec = {'at': now, 'n': int(prev.get('n', 0)) + 1, 'last': 'launching'}  # counted BEFORE the launch: a crash mid-launch still costs a try
        attempts[key] = rec
        write_attempts(attempts, now)
        state, detail = launcher(entry, env)
        launched += 1
        if state == 'running':
            cap.took(entry)
            attempts[key] = {'at': now, 'n': 0, 'last': 'launched'}
            write_attempts(attempts, now)
            note(n, 'launched', f"{entry['name']} {detail}", prio)
            continue
        rec.update(last=state, detail=detail[:160])
        if state == 'refused' and detail == 'rc=74 all_pools_full':
            rec['n'] = int(prev.get('n', 0))
        if state == 'failed' or rec['n'] >= MAX_TRIES:
            rec.update(needs_pm=True, reason=f"{'launch_failed' if state == 'failed' else 'no_launch_after_%d_attempts' % rec['n']} last={state} {detail}")
        write_attempts(attempts, now)
        note(n, 'needs_pm' if rec.get('needs_pm') else state, rec.get('reason') or detail, prio)
        if state == 'refused':  # the launcher's capacity view disagrees with ours (and re-queued the lane itself): stop feeding this pass
            break
    return results


def drain(trigger, only_name='', dry=False, env=None, ps_text=None, rows=None, labels=None, probe=memory_probe, launcher=launch,
          preempter=preempt_for, resolver=resolve_row, pr_count=open_pr_count, now=None, cleanup_rows=None, cleanup_launcher=launch, state_of=None,
          feed_runner=subprocess.run, *, v2_only=False, v2_lane=''):
    """Drain existing rows, then (except for scoped V2 wakes) cleanup and Ready Pool."""
    env = dict(os.environ if env is None else env)
    now = time.time() if now is None else now
    results = drain_launch_rows(trigger, only_name, dry, env, ps_text, rows, labels, probe, launcher, preempter, resolver, pr_count, now,
                                state_of, v2_only=v2_only, v2_lane=v2_lane)
    if v2_only or v2_lane:
        return results
    queued_issues = {int(r['issue']) for r in results if str(r.get('issue') or '').isdigit()}
    started = sum(1 for r in results if r.get('state') == 'launched')
    try:
        results += drain_cleanup(trigger, dry, env, ps_text, cleanup_rows, probe, cleanup_launcher, now, {r['name'] for r in results if r.get('name')})
    except Exception as exc:  # the cleanup branch must never fail the queue pass (rule 50: fail open)
        say(f'PROXY_QUEUE_CLEANUP UNAVAILABLE reason={type(exc).__name__}: {str(exc)[:160]}')
    try:
        results += drain_feed(trigger, only_name, dry, env, ps_text, probe, launcher, pr_count, now, queued_issues, started, feed_runner)
    except Exception as exc:  # nor the feed (rule 50: fail open)
        say(f'PROXY_QUEUE_FEED UNAVAILABLE reason={type(exc).__name__}: {str(exc)[:160]}')
    return results


# ---- prune ------------------------------------------------------------------------------------------------------------------------------

def gh_state(kind, number, runner=subprocess.run):
    """(state, merged) of an issue/PR via gh, or (None, None) when UNAVAILABLE."""
    try:
        done = runner(['gh', kind, 'view', str(number), '--repo', REPO, '--json', 'state' + (',mergedAt' if kind == 'pr' else '')],
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30)
        if done.returncode:
            return None, None
        data = json.loads(done.stdout)
        return str(data.get('state') or '').upper(), bool(data.get('mergedAt'))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, None


def classify_prune(entry, dup_of, issue_open, pr_open, state_of, running):
    """(class, reason). Only `done` and `superseded` carry proof; `still_wanted`, `needs_command` and `unavailable` stay open.
    dup_of is (kept row id, 'name'|'target') or None: only a same-LANE-NAME duplicate is proof (the same request written twice); a same
    role+target duplicate is a heuristic, so it is reported and stays open."""
    if running:
        return 'done', f"lane {entry['name']} is running (pid={running[0]})"
    note = ''
    if dup_of and dup_of[1] == 'name':
        return 'superseded', f"duplicate of row {dup_of[0]} for the same lane {entry['name']} (the row with a command, newest, is kept)"
    if dup_of:
        note = f' (possible duplicate of row {dup_of[0]}: same role and target, different lane name; PM decides)'
    pr, issue = entry['pr'], entry['issue']
    # A PR that is still open keeps the row wanted whatever its issue says; the issue decides only a row with no PR.
    for kind, number, open_set in (('pr', pr, pr_open),) if str(pr or '').isdigit() else (('issue', issue, issue_open),):
        if not str(number or '').isdigit():
            continue
        n = int(number)
        if open_set is not None and n in open_set:
            continue
        st, merged = state_of(kind, n)
        if st is None:
            return 'unavailable', f'gh {kind} #{n} state UNAVAILABLE'
        if kind == 'pr' and (merged or st == 'MERGED'):
            return 'done', f'PR #{n} is merged'
        if st == 'CLOSED':
            return 'superseded', f'{kind.upper()} #{n} is closed'
        if st == 'MERGED':
            return 'done', f'{kind.upper()} #{n} is merged'
    if not entry['cmd']:
        return 'needs_command', 'hand-written row with no relaunch command; PM decides'
    return 'still_wanted', 'linked issue/PR still open (or none) and no live lane' + note


def prune(apply=False, env=None, rows=None, ps_text=None, state_of=gh_state, resolver=None, maps=None):
    env = dict(os.environ if env is None else env)
    rows = open_rows() if rows is None else rows
    entries = [entry_of(r) for r in rows]
    _kept, dup_of = dedupe(entries)  # {dropped row id: (kept row id, 'name'|'target')}
    ps_text = read_ps() if ps_text is None else ps_text
    live = {l['name'] for l in (pre().live_lanes(ps_text) if ps_text else [])}
    issue_open, pr_open = gh_label_maps() if maps is None else maps
    issue_open = set(issue_open) if issue_open is not None else None
    pr_open = set(pr_open) if pr_open is not None else None
    table, counts = [], {}
    for e in entries:
        running = lane_running(e['name']) if e['name'] in live else None
        cls, reason = classify_prune(e, dup_of.get(e['id']), issue_open, pr_open, state_of, running)
        counts[(e['kind'], cls)] = counts.get((e['kind'], cls), 0) + 1
        table.append((e, cls, reason))
    say(f"PROXY_QUEUE_PRUNE {'APPLY' if apply else 'DRY-RUN'} rows={len(entries)}")
    for (kind, cls), n in sorted(counts.items()):
        say(f'  {kind:20} {cls:14} {n}')
    resolved = 0
    for e, cls, reason in table:
        if cls not in ('done', 'superseded'):
            continue
        say(f"  {'resolve' if apply else 'would resolve'} row={e['id']} kind={e['kind']} lane={e['name'] or '?'} [{cls}] {reason}")
        if apply:
            ok, out = (resolver or resolve_row)(e, f'proxy-queue-prune: {cls}: {reason}')
            resolved += 1 if ok else 0
            if not ok:
                say(f'    skipped: {out[:100]}')
    if apply:
        say(f'PROXY_QUEUE_PRUNE resolved={resolved}')
    return table


def record_pass(trigger, name, results):
    """STATE_DIR/last-run.json: the receipt that a trigger actually ran (when, who stopped, counts per outcome, and every launch/skip with its
    reason); STATE_DIR/needs-pm.json: the lanes parked for PM (new this pass, or parked earlier and still unresolved). Best effort."""
    counts, parked, log = {}, [], []
    for r in results or []:
        state = r.get('state', '?')
        counts[state] = counts.get(state, 0) + 1
        if state in ('needs_pm', 'parked') and r.get('name'):
            parked.append({'row': r.get('id'), 'lane': r.get('name'), 'priority': r.get('priority'), 'why': str(r.get('why') or '')[:300]})
        if state != 'parked':
            log.append({'id': r.get('id'), 'lane': r.get('name') or '', 'state': state, 'why': str(r.get('why') or '')[:200]})
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        at = now_iso()
        for fname, body in (('last-run.json', {'at': at, 'trigger': trigger, 'name': name, 'counts': counts, 'needs_pm': counts.get('needs_pm', 0),
                                               'parked': counts.get('parked', 0), 'actions': log[:100]}),
                            ('needs-pm.json', {'at': at, 'lanes': parked})):
            tmp = STATE_DIR / f'.{fname}.tmp'
            tmp.write_text(json.dumps(body) + '\n')
            os.replace(tmp, STATE_DIR / fname)
    except OSError:
        pass


def live_summary(ps_text, env):
    """Read-only pool counts. UNAVAILABLE when ps cannot be read; never a guessed number."""
    cap = Capacity(ps_text, env)
    if cap.lanes is None:
        return 'UNAVAILABLE reason=ps_unreadable'
    parts = []
    for pool in sorted(set(cap.pool_live) | {'spark'}):
        n = cap.pool_live.get(pool, 0)
        c = launcher_v2().spark_limit(env) if pool == 'spark' else None
        parts.append(f"{pool}={n}/{c}" if c is not None else f"{pool}={n}")
    parts.append(f"total={cap.total_live}")
    return ' '.join(parts)


def status():
    """Print the last pass receipt, the parked lanes, the live pool counts and the PAUSE switch (read-only)."""
    say(f"PROXY_QUEUE_STATUS paused={'yes' if (STATE_DIR / 'PAUSE').exists() else 'no'} state_dir={STATE_DIR}")
    say('PROXY_QUEUE_STATUS live ' + live_summary(read_ps(), os.environ))
    for fname in ('last-run.json', 'needs-pm.json'):
        try:
            say(f'  {fname}: ' + (STATE_DIR / fname).read_text().strip())
        except OSError:
            say(f'  {fname}: UNAVAILABLE (no pass recorded yet)')


def retry(lane):
    """Clear one lane's retry/parked state (PM fixed the cause). Under the drain lock; returns True when an entry was removed."""
    if not NAME.fullmatch(lane or ''):
        say('PROXY_QUEUE_RETRY refused: bad lane name')
        return False
    lock = take_lock()
    try:
        attempts = read_attempts()
        gone = False
        for key in (lane_key(lane), f'brief:{lane}', f'feed:{lane}'):
            gone = attempts.pop(key, None) is not None or gone
        if gone:
            write_attempts(attempts, time.time())
        say(f"PROXY_QUEUE_RETRY lane={lane} {'cleared' if gone else 'had no retry state'}")
        return gone
    finally:
        lock.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    d = sub.add_parser('drain')
    d.add_argument('--trigger', default='manual', choices=['stop', 'hourly', 'p0', 'manual'])
    d.add_argument('--name', default='', help='the lane that just stopped (excluded from the live count on a stop trigger)')
    d.add_argument('--dry-run', '--dry', action='store_true')
    scope = d.add_mutually_exclusive_group()
    scope.add_argument('--v2-only', action='store_true', help='drain opted-in rows; do not feed or clean up')
    scope.add_argument('--v2-lane', default='', help='drain only this opted-in lane')
    p = sub.add_parser('prune')
    p.add_argument('--apply', action='store_true')
    sub.add_parser('status')
    r = sub.add_parser('retry', help='clear a lane\'s retry/needs_pm state after fixing the cause')
    r.add_argument('--name', required=True)
    args = ap.parse_args(argv)
    try:
        if args.cmd == 'prune':
            prune(apply=args.apply)
            return 0
        if args.cmd == 'status':
            status()
            return 0
        if args.cmd == 'retry':
            retry(args.name)
            return 0
        if (STATE_DIR / 'PAUSE').exists() and not args.dry_run:  # operator switch: `touch STATE_DIR/PAUSE` stops launches, a dry run still works
            say(f'PROXY_QUEUE_DRAIN paused ({STATE_DIR / "PAUSE"} exists)')
            return 0
        try:
            lock = take_lock()
        except Busy:
            say('PROXY_QUEUE_DRAIN busy (another pass holds the lock)')
            return 0
        try:
            results = drain(args.trigger, args.name, dry=args.dry_run, v2_only=args.v2_only, v2_lane=args.v2_lane)
            if not args.dry_run:
                record_pass(args.trigger, args.name, results)
        finally:
            lock.close()
    except Exception as exc:  # fail open: a stop or heartbeat must never be held by the queue
        say(f'PROXY_QUEUE_DRAIN UNAVAILABLE reason={type(exc).__name__}: {str(exc)[:160]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

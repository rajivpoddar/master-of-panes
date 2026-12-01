#!/usr/bin/env python3
"""Read-only Phase C replay. All new files go in a fresh, private scratch directory."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

PM = Path(__file__).resolve().parents[1]
V2 = PM / 'proxy-launcher-v2'
HOME = Path.home()
SCRIPTS = HOME / '.claude/scripts'
STATE = HOME / '.claude/state'
sys.dont_write_bytecode = True
sys.path.insert(0, str(V2))
import proxy_burn as meters
import proxy_launcher as launcher
from proxy_pools import Request, pool_of

# Fetch one dashboard frame; never send a model request.
SPARK_PROBE = '''
const ws = new WebSocket('ws://192.168.68.114:3000/ws');
setTimeout(() => process.exit(2), 7000);
ws.onerror = () => process.exit(3);
ws.onmessage = ({data}) => {
  const m = JSON.parse(data).engines?.[0]?.metrics;
  if (!m || ![m.active_requests, m.queued_requests].every(n => Number.isInteger(n) && n >= 0)) return;
  const sample = {observed_at: Date.now()/1000, active_requests: m.active_requests,
                  queued_requests: m.queued_requests, per_request_tps: m.per_request_tps ?? null};
  process.stdout.write(JSON.stringify(sample), () => process.exit(0));
};
'''


def prepare(out):
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ('PROXY_', 'INKLING_', 'SPARK_', 'PM_BURN_', 'GROK_', 'SARVAM_', 'LUNA_'))}
    env.update(PROXY_LAUNCHER_V2='1', PROXY_AGENT_PREEMPT='0',
               PROXY_BURN_V2_CACHE=str(out / 'burn.json'), PROXY_BURN_SNAPSHOT=str(out / 'usage.jsonl'),
               PROXY_BURN_V2_CONFIG=str(out / 'policy.json'), PROXY_SPARK_THROUGHPUT_CACHE=str(out / 'spark.json'),
               PROXY_AGENT_OUT_DIR=str(out / 'previews'))
    shutil.copyfile(STATE / 'usage-snapshots.jsonl', env['PROXY_BURN_SNAPSHOT'])
    dial = meters._module(SCRIPTS / 'cost/proxy-burn-dial.py', 'phase_c_dial')
    mod = dial.load_shared()
    rows = mod.read_latest(env['PROXY_BURN_SNAPSHOT'])
    pm = dial._pm_keychain_email()
    ultras = [k for k in rows if k.startswith('claude:ultra-') and k.endswith(':weekly')
              and 0 <= time.time() - rows[k]['ts'] < 7200]
    pools = {'codex': {'model': 'gpt-6.1-terra', 'per_lane_rate': .025},
             'claude': {'model': 'claude-sonnet-5-5', 'per_lane_rate': .08},
             'ultra': {'per_lane_rate': .08}, 'pm': {'per_lane_rate': .05},
             'opencode': {'per_lane_rate': .025}, 'grok': {},  # No noninteractive weekly meter.
             'sarvam': {'credit_seed': None, 'kimi_k3_capacity_cost': None}}
    if pm:
        pools['pm']['session_key'] = f'claude:keychain-{pm}:session'
    if len(ultras) == 1:
        pools['ultra'].update(weekly_key=ultras[0], session_key=ultras[0].removesuffix(':weekly') + ':session')
    meters._atomic(Path(env['PROXY_BURN_V2_CONFIG']), {'max_age_seconds': 600, 'pools': pools})
    rc = subprocess.run([sys.executable, '-IB', str(V2 / 'proxy_burn.py'), 'refresh'],
                        env=env, cwd=out, timeout=170).returncode
    return env, rc


def archive_cases(out, env):
    for i, row in enumerate(json.loads((PM / 'tests/proxy-v2-recorded-intents.json').read_text()), 1):
        brief = out / f'archive-{i:02d}.md'
        brief.write_text(('MODE: ' + row['mode'] + '\n' if row['mode'] else '') +
                         ('PRIORITY: ' + row['priority'] + '\n' if row['priority'] else '') + 'Sanitized intent.\n')
        e = {**env, 'PROXY_AGENT_NAME': f'phase-c-archive-{i:02d}'}
        if row['inkling_override_present']:
            e['PROXY_AGENT_INKLING_TYPE_OK'] = 'rajiv:0.0'  # fixture shape only; no actual authorization
        yield dict(source='archive', id=i, requested=row['model'], resume=bool(row['resume'])), brief, row['role'], row['rung'], e


def old_rows(queue, ids):
    if not ids:
        return []
    with sqlite3.connect(Path(queue.DB).resolve().as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        where = ','.join('?' for _ in ids)
        rows = db.execute('SELECT * FROM obligations WHERE id IN (' + where + ') ORDER BY id', ids).fetchall()
    result = []
    for source in rows:
        row = dict(source)
        try:
            data = json.loads(row.pop('evidence_json') or '{}')
        except ValueError:
            data = {}
        row['evidence'] = data if isinstance(data, dict) else {}
        result.append(row)
    return result


def flag(argv, name, default):
    for i, arg in enumerate(argv):
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(name + '='):
            return arg.split('=', 1)[1]
    return default


def queue_cases(queue, source, raw, env, ps, skipped):
    caps = queue.Capacity(ps, env)
    attempts = queue.read_attempts()
    rows, dup = queue.dedupe([queue.entry_of(r) for r in raw])
    for row_id, (_, reason) in dup.items():
        skipped.append(dict(source=source, id=row_id, queue_hold='duplicate_' + reason))
    for row in rows:
        meta = dict(source=source, id=row['id'], requested=row['model'] or 'auto', resume=bool(row['resume']))
        why = queue.validate(row) or queue.brief_problem(row)
        if why:
            skipped.append({**meta, 'queue_hold': why.split(':', 1)[0]})
            continue
        name = row['name']
        if name in caps.names:
            meta['queue_hold'] = 'already_running'
        elif (queue.RUNS / name / 'active').exists():
            meta['queue_hold'] = 'launch_in_flight'
        else:
            gate = queue.attempt_gate(attempts, row, time.time())
            if gate:
                meta['queue_hold'] = 'parked_needs_pm' if gate[0] == 'needs_pm' else 'queue_backoff'
        saved, _, argv = queue.parse_cmd(row['cmd'])
        if any(a.split('=', 1)[0] == '--check-segment' for a in argv):
            skipped.append({**meta, 'queue_hold': 'non_launch_action'})
            continue
        allowed = {'PROXY_AGENT_CAP_OVERRIDE', 'PROXY_AGENT_INKLING_TYPE_OK', 'PROXY_AGENT_PI_DEFAULT', 'PROXY_AGENT_PM_ROLE'}
        e = {**env, **{k: v for k, v in saved.items() if k in allowed},
             'PROXY_AGENT_NAME': name, 'PROXY_LAUNCHER_QUEUE_REPLAY': '1'}
        role = row['type'] or (argv[0] if argv and not argv[0].startswith('-') else 'claude')
        flags = argv if meta['resume'] else argv[2:]
        meta['requested'] = flag(flags, '--model', meta['requested'])
        yield meta, Path(queue.brief_path(row)), role, int(flag(flags, '--rung', 1)), e


def replay(case, out, ps):
    meta, brief, role, rung, env = case
    # Never execute a saved argv. Only copy the model, role, brief and rung;
    # in particular nothing can masquerade as the internal --check-segment.
    argv = (['--resume', env['PROXY_AGENT_NAME']] if meta['resume'] else [role, str(brief), '--rung', str(rung)])
    argv += ['--model=' + meta['requested'], '--dry-run']
    try:
        run = subprocess.run(['/bin/bash', str(V2 / 'proxy-agent-v2.sh'), *argv], cwd=out, env=env,
                             capture_output=True, text=True, timeout=38)
        got = re.search(r'(?m)^proxy-agent: DRY_RUN (.+)$', run.stderr)
        model = json.loads(got[1])['model'] if got else None
        rc = run.returncode
        cli = {0: 'admit', 73: 'in_process', 74: 'queue', 75: 'refused', 76: 'review_gate'}.get(rc, 'cli_unavailable')
        text = brief.read_text()
        req = Request(launcher.resolved_type(role, text), meta['requested'], rung, text, env, meta['resume'])
        d = launcher.evaluate(req, env=env, name=env['PROXY_AGENT_NAME'], ps_text=ps,
                              offer=meta['source'] == 'archive')
        policy = 'admit' if d.model else 'in_process' if d.offer else 'refused' if d.refused else 'queue'
        return {**meta, 'cli_rc': rc, 'cli_decision': cli, 'pool': pool_of(model) if model else 'pm' if rc == 73 else None,
                'policy': policy, 'policy_pool': pool_of(d.model) if d.model else 'pm' if d.offer else None,
                'rejected': sorted({pool_of(m) for m, _ in d.reasons if pool_of(m)}), 'reasons': d.reasons}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {**meta, 'cli_decision': 'unavailable'}


def summary(rows):
    return {'total': len(rows), 'cli': dict(Counter(r.get('cli_decision', 'not_previewed') for r in rows)),
            'policy': dict(Counter(r.get('policy', 'not_previewed') for r in rows)),
            'admits_by_pool': dict(Counter(r['pool'] for r in rows if r.get('pool'))),
            'policy_admits_by_pool': dict(Counter(r['policy_pool'] for r in rows if r.get('policy_pool'))),
            'blocked_by_pool': dict(Counter(p for r in rows for p in r.get('rejected', []))),
            'holds': dict(Counter(r['queue_hold'] for r in rows if r.get('queue_hold')))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prior-results', type=Path, help='Phase C replay-results.json carrying the exact historical queue IDs')
    args = parser.parse_args()
    os.umask(0o077)
    out = Path(tempfile.mkdtemp(prefix='mop-v2-phase-c-'))
    print(f'output={out}', flush=True)
    env, refresh_rc = prepare(out)
    queue = meters._module(SCRIPTS / 'proxy-queue-drain.py', 'v1_queue_readonly')
    ps = launcher.capture(['ps', '-axo', 'pid=,command='], check=True).stdout
    skipped = []
    cases = list(archive_cases(out, env))
    cases.extend(queue_cases(queue, 'queue_live', queue.open_rows(), env, ps, skipped))
    if args.prior_results:
        ids = sorted({r['id'] for r in json.loads(args.prior_results.read_text())['results'] if r['source'] == 'queue'})
        rows = old_rows(queue, ids)
        cases.extend(queue_cases(queue, 'queue_phase_c', rows, env, ps, skipped))
        skipped.extend(dict(source='queue_phase_c', id=i, queue_hold='row_no_longer_in_ledger')
                       for i in set(ids) - {r['id'] for r in rows})
    try:
        spark = json.loads(subprocess.check_output(['node', '-e', SPARK_PROBE], cwd=out, timeout=10))
        meters._atomic(Path(env['PROXY_SPARK_THROUGHPUT_CACHE']), spark)
    except (OSError, ValueError, subprocess.SubprocessError):
        spark = {}
    start = time.time()
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda case: replay(case, out, ps), cases)) + skipped
    end = time.time()
    live = launcher.live_pools(env, ps_text=ps)
    burn = meters.Burn(env)
    status = {'time_utc': dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(),
              'refresh_rc': refresh_rc, 'live_counts': live, 'spark': spark,
              'spark_age_at_end_s': round(end - spark['observed_at'], 2) if spark else None,
              'spark_limit': launcher.spark_limit(env), 'spark_served': launcher.spark_health(env)(launcher.INK),
              'pools': {p: burn.check(p, live.get(p, 0)) for p in meters.POOLS},
              'team_rotation_preview': burn.team_rotation_preview(live.get('claude', 0)),
              'cohorts': {cohort: summary([r for r in results if r['source'] == cohort])
                          for cohort in sorted({r['source'] for r in results})}}
    meters._atomic(out / 'replay-results.json', {**status, 'results': results})
    print(json.dumps(status, indent=2))


if __name__ == '__main__':
    main()

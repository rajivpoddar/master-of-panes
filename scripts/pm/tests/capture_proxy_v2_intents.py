#!/usr/bin/env python3
"""Extract 20 redacted launch-intent shapes. Never runs any recorded command.

Keep full archive/brief/host/provider data local. Historical availability is not
recorded here; the replay runner must supply explicitly controlled inputs.
"""
from collections import Counter
import json
from pathlib import Path
import re
import sys


SAFE = re.compile(r'[a-z0-9][a-z0-9./-]*(?:\([a-z0-9_-]+\)|\[[a-z0-9_-]+\])?\Z')
MODE = re.compile(r'^\s*MODE\s*[:\-]\s*(heartbeat|hourly|growth|digest|plan|rework|implement)(?![a-z-])', re.I)


def option(argv, key, default):
    try:
        return argv[argv.index(key) + 1]
    except (ValueError, IndexError):
        return default


def select(root):
    paths = sorted(root.glob('*/history/lock-*/launch.json'), key=lambda p: (p.stat().st_mtime_ns, p), reverse=True)
    out, seen, roles = [], set(), Counter()
    for path in paths:
        try:
            spec = json.loads(path.read_text())
            argv = spec['argv']
            role, model = spec['type'], option(argv, '--model', 'auto')
            rung, resume = option(argv, '--rung', '1'), '--resume' in argv
            brief = path.with_name('original-brief.txt')
            with brief.open(errors='replace') as f:
                first = f.readline(1024)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not SAFE.fullmatch(role) or '/' in role or not SAFE.fullmatch(model) or rung not in ('1', '2', '3'):
            continue
        m = MODE.match(first)
        mode = m[1].lower() if m else ''
        priority = 'P0' if re.match(r'^PRIORITY:\s*P0\b', first, re.I) else ''
        exposure = bool(re.fullmatch(r'rajiv:[0-9]+\.[0-9]+', spec.get('env', {}).get('PROXY_AGENT_INKLING_TYPE_OK', '')))
        row = (role, model, int(rung), mode, priority, resume, exposure)
        if row in seen or roles[role] >= 3:
            continue
        seen.add(row)
        roles[role] += 1
        out.append(dict(zip(('role', 'model', 'rung', 'mode', 'priority', 'resume', 'inkling_override_present'), row)))
    # Ensure a genuine archived resume, if available, stays in the comparison set.
    sample = out[:19]
    if not any(x['resume'] for x in sample):
        resume = next((x for x in out[19:] if x['resume']), None)
        if resume is not None:
            sample.append(resume)
    if len(sample) < 20:
        sample += out[19:20]
    if len(sample) != 20:
        raise ValueError('not enough redacted launch intents')
    return sample


if __name__ == '__main__':
    print(json.dumps(select(Path(sys.argv[1])), indent=2))

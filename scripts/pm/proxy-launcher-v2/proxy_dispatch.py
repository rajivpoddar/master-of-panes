#!/usr/bin/env python3
"""Select the manifest-owning launcher before considering resume model flags."""
import json
import os
from pathlib import Path
import re
import sys

NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z')


def option(argv, name):
    values = []
    for i, arg in enumerate(argv):
        if arg == name:
            if i + 1 >= len(argv):
                raise ValueError('missing_' + name[2:])
            values.append(argv[i + 1])
        elif arg.startswith(name + '='):
            values.append(arg.split('=', 1)[1])
    if len(values) > 1:
        raise ValueError('duplicate_' + name[2:])
    return values[0] if values else None


def route(argv, env):
    resume = option(argv, '--resume')
    if resume is None:
        return 'v2', list(argv)
    if not NAME.fullmatch(resume) or resume in ('.', '..'):
        raise ValueError('invalid_resume_name')
    root = Path(env.get('PROXY_AGENT_RUN_STATE_DIR', str(Path.home() / '.local/state/proxy-agent-runs')))
    try:
        data = json.loads((root / resume / 'manifest.json').read_text())
        if not isinstance(data, dict) or data.get('name') != resume:
            raise ValueError('invalid_manifest')
        owner = data.get('launcher_v2')
        if owner is None:
            return 'v1', list(argv)
        if not isinstance(owner, str) or not owner:
            raise ValueError('invalid_manifest_owner')
        pin = data.get('model_arg')
        if not isinstance(pin, str) or not pin or pin == 'auto':
            raise ValueError('invalid_manifest_model')
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise ValueError('unreadable_or_invalid_resume_manifest') from exc
    model = option(argv, '--model')
    if model is not None and model != pin:
        raise ValueError('resume_model_mismatch')
    return 'v2', list(argv) if model is not None else [*argv, '--model', pin]


def main():
    try:
        owner, argv = route(sys.argv[1:], os.environ)
    except ValueError as exc:
        print('proxy-agent: ' + str(exc), file=sys.stderr)
        return 2
    scripts = Path(__file__).resolve().parent
    if owner == 'v1':
        # Run the release-owned V1 implementation for legacy resumes. Leave the byte-exact .v1 rollback backup alone.
        legacy = scripts.parent / 'shared-assets/claude/scripts/proxy-agent.sh'
        os.execv(str(legacy), [str(legacy), *argv])
    os.execv(sys.executable, [sys.executable, '-IB', str(scripts / 'proxy_launcher.py'), *argv])


if __name__ == '__main__':
    sys.exit(main())

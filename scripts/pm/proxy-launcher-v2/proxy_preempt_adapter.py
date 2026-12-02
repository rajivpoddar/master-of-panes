#!/usr/bin/env python3
"""Adapt the existing custody/fence helper to an explicitly saturated V2 pool.

This is a fresh subprocess. Suppress its fallback consultation of V1 static
caps, not its priority, live-incumbent, preemption-fence or lease checks.

The launcher passes `--pool-full a,b,..` (every full pool the launch can use) and `--for-priority Pn`; the helper then stops the
lowest-priority live lane STRICTLY lower than Pn (oldest first among equals) after pushing its WIP, or exits 3 and the launch queues.
"""
import importlib.util
from pathlib import Path
import sys


def legacy_helper():
    here = Path(__file__).resolve().parent
    source = here.parent / 'shared-assets/claude/scripts/proxy-preempt.py'
    return source if source.is_file() else here / 'proxy-preempt.py'


def main(args):
    if '--pool-full' not in args:
        return 2
    spec = importlib.util.spec_from_file_location('legacy_proxy_preempt', legacy_helper())
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.pool_cap = lambda pool, env: None  # V2 admission is the only source of saturation.
    return module.main(args)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Select the drain that matches the atomically installed default launcher."""
import filecmp
import os
from pathlib import Path
import sys

scripts = Path(__file__).resolve().parent
v1 = scripts / 'proxy-agent.sh.v1'
if filecmp.cmp(scripts / 'proxy-agent.sh', v1, shallow=False):
    drain = scripts / 'proxy-queue-drain.py.v1'
else:
    drain = Path.home() / '.local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2/proxy-queue-drain.py'
os.execv(sys.executable, [sys.executable, '-I', str(drain), *sys.argv[1:]])

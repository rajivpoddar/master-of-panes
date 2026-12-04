#!/usr/bin/env python3
"""Run the release-owned V2 queue drain."""
import os
from pathlib import Path
import sys

drain = Path.home() / '.local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2/proxy-queue-drain.py'
os.execv(sys.executable, [sys.executable, '-I', str(drain), *sys.argv[1:]])

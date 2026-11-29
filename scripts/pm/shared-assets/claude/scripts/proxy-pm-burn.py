#!/usr/bin/env python3
"""Live PM-pane Claude burn check for the proxy-agent.sh in-process offer.

Rajiv D0AMF0XE6TS thread 1795929741.230159, ts 1795930538.777379: "ok. also check burn rate before returning".
Before proxy-agent.sh tells PM to run a short housekeeping brief in-process, it must know the PM pane has headroom
RIGHT NOW. This reads the same source proxy-burn-dial.py uses (the keychain Claude account the PM pane is logged into:
usage-snapshot.py refresh, proxy-burn-shadow.py account_detail, the dial's pm_snapshot / pm_burn_untrusted), so the
number matches the dial's PM_SUBAGENT_CAP decision.

One line on stdout, always exit 0:
  status=ok burn=<%/h> ceiling=<%/h>          burn <= ceiling
  status=over burn=<%/h> ceiling=<%/h>        burn > ceiling
  status=unreadable reason=<why>              anything missing, stale, untrusted or failing; the caller queues as before
"""
import importlib.util
import math
import os
import subprocess
import sys
import time

DIAL = os.environ.get("PROXY_BURN_DIAL") or os.path.expanduser("~/.claude/scripts/cost/proxy-burn-dial.py")
SNAPSHOTTER = os.environ.get("PM_BURN_SNAPSHOTTER") or os.path.expanduser("~/.claude/scripts/usage-snapshot.py")
REFRESH_TIMEOUT = 45


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def read(now=None):
    """Returns (status, burn, ceiling, reason)."""
    if os.environ.get("PM_BURN_NO_REFRESH") != "1":
        try:  # fresh samples into the log the shared module reads (the dial's own first step)
            subprocess.run([sys.executable, "-I", SNAPSHOTTER], capture_output=True, text=True, timeout=REFRESH_TIMEOUT)
        except Exception as exc:
            return "unreadable", None, None, f"refresh_failed:{type(exc).__name__}"
    now = time.time() if now is None else now  # AFTER the refresh: a sample newer than `now` reads as unmeasured
    try:
        spec = importlib.util.spec_from_file_location("proxy_burn_dial", DIAL)
        dial = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dial)
        mod = dial.load_shared()
        mod.LOG = os.environ.get("PROXY_BURN_SNAPSHOT") or mod.LOG
        pm = dial.pm_snapshot(mod, now)
    except Exception as exc:
        return "unreadable", None, None, f"dial_failed:{type(exc).__name__}"
    if not isinstance(pm, dict):
        return "unreadable", None, None, "no_pm_row"
    burn, ceiling = pm.get("burn"), pm.get("budget")
    if not (_num(burn) and _num(ceiling)):
        return "unreadable", None, None, "burn_or_ceiling_missing"
    if dial.pm_burn_untrusted(pm):  # a ~0 read on a heavily used, climbing account is a broken measurement, not headroom
        return "unreadable", burn, ceiling, "zero_burn_untrusted"
    if pm.get("decision") == "exhausted":
        return "over", burn, ceiling, "exhausted"
    return ("ok" if burn <= ceiling else "over"), burn, ceiling, ""


def main():
    status, burn, ceiling, reason = read()
    parts = [f"status={status}"]
    if _num(burn):
        parts.append(f"burn={burn:.2f}")
    if _num(ceiling):
        parts.append(f"ceiling={ceiling:.2f}")
    if reason:
        parts.append(f"reason={reason}")
    print(" ".join(parts))
    return 0


if __name__ == "__main__":
    sys.exit(main())

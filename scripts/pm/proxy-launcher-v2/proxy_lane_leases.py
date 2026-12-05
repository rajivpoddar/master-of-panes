#!/usr/bin/env python3
"""Release a lane's remote test-box leases when the lane exits (PM follow-up to Rajiv D0AMF0XE6TS thread 1796385656.188549).

On 4 Dec 2026 six of eight cx33 pool boxes were held by dead (wall-capped) lanes while 19 runs queued; the pool's own idle sweep needs
15 idle minutes plus a reap tick. The worker calls release() after the lane's process groups are gone and before the PROXY_STOP relay,
so the outcome rides the PROXY_STOP line (via PROXY_AGENT_STOP_WT):
- exact-owner active pool leases (leased, running, expired) are read under their ledger locks; QA leases are excluded. EVERY lease the
  lane owns is released or reported (lease_released= / lease_left=): a lease in releasing, broken or preempting is noted as state_<state>;
- remote-test-box.sh down <lease alias | Mac or ephemeral box>; a non-zero exit (preempted, pending, quarantined, failed) or a
  call still running after the wait is left as it is and noted. down is never retried and never killed.
A lane name still held by another live process (same-name relaunch) releases nothing.
Fails open: no remote-test-box.sh, an unreadable list or any error adds no more than a note.
"""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time

RTB = Path.home() / '.claude/scripts/remote-test-box.sh'
STATE = Path.home() / '.cache/rtb-state'
ALIAS = re.compile(r'rtbl-[0-9a-f]{16}-[0-9]{6}')
BOX = re.compile(r'rtb-(?!t?pool-)[A-Za-z0-9][A-Za-z0-9._-]{0,80}')  # Mac / ephemeral name; a bare pool server is never a down target
POOL = re.compile(r'rtb-t?pool-[0-9]{2}-[0-9]{6}')
FRESH_KEEPALIVE_S = 600
RELEASABLE = ('leased', 'running', 'expired')  # states `down` can finish; releasing/broken/preempting belong to reap or pool-reset


def owned(list_text, lane):
    """[(target, pool_box)] for every held box whose OWNER column is exactly lane; pool_box is '' for a Mac or ephemeral box."""
    found = []
    for row in list_text.splitlines():
        cols = row.split()
        if len(cols) < 3 or cols[0] in ('BOX', 'POOL_BOX'):
            continue
        if POOL.fullmatch(cols[0]):
            # POOL_BOX STATE OWNER TTL ALIAS PRIO; a borrowed lease reads "borrowed (test)"
            state, rest = ('leased', cols[2:]) if cols[1] == 'leased' else ('borrowed', cols[3:]) if cols[1:3] == ['borrowed', '(test)'] else ('', [])
            alias = next((c for c in rest if ALIAS.fullmatch(c)), '')
            if state and rest and rest[0] == lane and alias:
                found.append((alias, cols[0]))
        elif BOX.fullmatch(cols[0]) and cols[2] == lane:
            found.append((cols[0], ''))
    return found


def pool_owned(state_root, lane, now=None):
    """Snapshot exact-owner leases under the canonical pool locks; never mutate the ledger."""
    found, errors = [], []
    now = time.time() if now is None else now
    if not lane or lane.startswith('qa-'):
        return found, errors
    for pool in ('pool-cx33', 'pool'):
        directory = Path(state_root) / pool
        try:
            with (directory / '.lock').open('r') as lock:
                deadline = time.monotonic() + 1.5
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
                for path in directory.glob('*.lease'):
                    try:
                        record = json.loads(path.read_text())
                    except (OSError, ValueError):
                        errors.append((pool, 'unreadable'))
                        continue
                    if not isinstance(record, dict):
                        errors.append((pool, 'unreadable'))
                        continue
                    if record.get('owner') != lane:
                        continue
                    alias, state = record.get('alias'), record.get('state')
                    if not (isinstance(alias, str) and ALIAS.fullmatch(alias)):
                        errors.append((path.stem, 'bad_alias'))  # still reported: every lease the lane owns shows on the PROXY_STOP line
                    elif state not in RELEASABLE:
                        errors.append((alias, 'state_' + re.sub(r'[^a-z_]', '', str(state))[:16]))
                    else:
                        kept = record.get('last_keepalive')
                        if kept is not None and type(kept) not in (int, float):
                            errors.append((alias, 'unverified'))
                        elif kept and now - kept < FRESH_KEEPALIVE_S:
                            errors.append((alias, 'run_active_keepalive_fresh'))
                        else:
                            found.append((alias, pool))
        except (OSError, BlockingIOError):
            errors.append((pool, 'unavailable'))
    return found, errors


class Result:
    def __init__(self, released=(), left=()):
        self.released, self.left = list(released), list(left)

    def note(self):
        parts = []
        if self.released:
            parts.append('lease_released=' + ','.join(self.released))
        if self.left:
            parts.append('lease_left=' + ','.join(f'{target}:{why}' for target, why in self.left))
        return ' '.join(parts)


def release(lane, *, rtb=None, env=None, state_root=None, wait_s=150, now=None, lane_live=None):
    rtb = Path(rtb) if rtb else RTB
    if not os.access(rtb, os.X_OK):
        return Result()  # no test-box tooling on this host
    env = dict(os.environ if env is None else env)
    if not lane or lane.startswith('qa-'):
        return Result()
    listing_text, list_errors = '', []
    try:
        listing = subprocess.run([str(rtb), 'list'], capture_output=True, text=True, errors='replace', timeout=90, env=env,
                                 stdin=subprocess.DEVNULL)
        if listing.returncode:
            list_errors.append(('list', 'unavailable'))
        else:
            listing_text = listing.stdout
    except (OSError, subprocess.SubprocessError):
        list_errors.append(('list', 'unavailable'))
    pools, left = pool_owned(state_root or env.get('RTB_STATE') or STATE, lane, now=now)
    left = list_errors + left
    # Keep the existing Mac/ephemeral behavior; pool ownership comes only from locked ledgers.
    held = [(target, '') for target, box in owned(listing_text, lane) if not box] + pools
    why = lane_live() if held and lane_live else ''
    if why:  # another process already runs a lane with this name
        return Result(left=left + [(target, why) for target, _ in held])
    started = []
    for target, pool in held:
        try:
            # Explicit kind avoids a false idempotent success in the wrong ledger.
            down_env = dict(env)
            if pool:
                down_env['RTB_POOL_KIND'] = 'test' if pool == 'pool-cx33' else 'browser'
            started.append((target, subprocess.Popen([str(rtb), 'down', target], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                      stderr=subprocess.DEVNULL, env=down_env, start_new_session=True)))
        except OSError:
            left.append((target, 'down_unavailable'))
    deadline = time.monotonic() + wait_s
    released = []
    for target, proc in started:
        try:
            code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            left.append((target, 'down_pending'))
            continue
        (released.append(target) if code == 0 else left.append((target, f'down_rc_{code}')))
    return Result(released, left)

#!/usr/bin/env python3
"""Bounded wait for ONE run's own terminal receipt (CTO REVISE C0ALZJHGE49 thread 1796064277.101769, ts 1796067796.857499).

  wait-terminal.py <run-id> <receipt-file> --deadline <seconds> [--poll <seconds>] [--pid <wrapper-pid> --start-time <launch-start-time>]
                   [--log <log-path>] [--probe-cmd <cmd>] [--probe-timeout <seconds>]

The receipt is its OWN fresh file per run (e.g. <dir>/<run-id>.receipt), never the command's output log. The run's wrapper writes it once, when
the command ends, whatever its exit status; the command's output goes to a separate log that this helper never opens:
  ( ( <remote command> ) > <log> 2>&1 ; printf 'TERMINAL run_id=%s rc=%s\\n' "$RUN_ID" "$?" > <dir>/$RUN_ID.receipt ) &
Only a COMPLETE line "TERMINAL run_id=<run-id> rc=<int>" for this exact run id ends the wait. A partly written line or another run's
TERMINAL line never does.

  exit 0    the terminal receipt was seen; the line is printed on stdout (its rc= is the run's own result).
  exit 3    the run is BOUND and the remote job is gone without a matching live controller or terminal receipt
            (ORPHANED). CLASSIFY is printed on stderr; the run is NOT cancelled and the caller
            resubmits once in the foreground, never more than once.
  exit 124  the deadline passed first. The legacy output names only the run id and receipt state, never receipt or log text.
            With --pid and --start-time, output also includes the receipt path; pending means the original wrapper is alive and not a zombie.
            The run is NOT cancelled; a V2 caller may re-wait on the same receipt without resubmitting it.
            Other states: missing (the file was never created), incomplete (file exists, no STATE or TERMINAL for this run), unreadable,
            or the last progress line "STATE run_id=<id> state=<STARTED|QUEUED|PREEMPTED|LEASED|RUNNING>". QUEUED, LEASED, RUNNING and
            STARTED mean the command is still in flight, not dead. PREEMPTED means the lease was taken or the lane was fenced.
  exit 2    usage error.

Runs bound to a box job are classified continuously (every poll, not only at the deadline):
  ALIVE_REMOTE  receipt bound, box reachable, remote job alive -> keep waiting.
  ORPHANED      remote job gone, no matching live controller or terminal receipt -> print CLASSIFY and exit 3.
  RUNNING       remote job gone but identified controller alive -> wait for its next job or terminal receipt.
  UNKNOWN       unbound or box unreachable -> report UNKNOWN with the age of the last log growth (--log); keep waiting to the deadline.
"""
import argparse
import math
import os
import re
import subprocess
import sys
import time

MAX_DEADLINE_S = 14400
DEFAULT_PROBE = f'{os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote-test-box.sh")} job-alive {{box}} {{gen}} {{job}}'


def controller_alive(args):
    """Return True, False, or None when controller liveness cannot be established."""
    if args.pid is None:
        return None
    try:
        result = subprocess.run(['ps', '-p', str(args.pid), '-o', 'stat=', '-o', 'lstart='],
                                capture_output=True, text=True)
    except OSError:
        return None
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return False
    if result.returncode != 0:
        return None
    fields = result.stdout.split()
    if len(fields) < 2:
        return None
    return not fields[0].startswith('Z') and ' '.join(fields[1:]) == ' '.join(args.start_time.split())


def classify(bound, args):
    """Return (class, reason, extra). bound is the tuple (box, gen, job) or None."""
    if bound is None:
        return 'UNKNOWN', 'unbound', ''
    box, gen, job = bound
    if args.probe_cmd:
        cmd = args.probe_cmd.format(box=box, gen=gen, job=job)
    else:
        cmd = DEFAULT_PROBE.format(box=box, gen=gen, job=job)
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True, timeout=args.probe_timeout)
        rc = result.returncode
    except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired):
        rc = None
    if rc == 0:
        return 'ALIVE_REMOTE', 'job alive', f'box={box} gen={gen} job={job}'
    if rc == 1:
        alive = controller_alive(args)
        if alive is True:
            return 'RUNNING', 'remote job gone but controller alive', f'box={box} gen={gen} job={job}'
        return 'ORPHANED', 'remote job gone', f'box={box} gen={gen} job={job}'
    return 'UNKNOWN', 'box unreachable or probe failed', f'box={box} gen={gen} job={job}'


def log_growth_age(log):
    try:
        return max(0.0, time.time() - os.path.getmtime(log))
    except (OSError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('run_id')
    parser.add_argument('receipt')
    parser.add_argument('--deadline', type=float, required=True, help=f'seconds to wait, 0 < n <= {MAX_DEADLINE_S}')
    parser.add_argument('--poll', type=float, default=5.0, help='seconds between reads, 0 < n <= 60')
    parser.add_argument('--pid', type=int, help='PID of the background run wrapper, for deadline liveness')
    parser.add_argument('--start-time', help='wrapper start time recorded at launch using ps -o lstart=')
    parser.add_argument('--log', help='run log path; age of last growth is reported with the UNKNOWN classification')
    parser.add_argument('--probe-cmd', default=None, help='read-only probe command, run with box/gen/job substituted into {box}/{gen}/{job}; exit 0 alive, exit 1 gone, else unknown (default: remote-test-box.sh job-alive)')
    parser.add_argument('--probe-timeout', type=float, default=45.0, help='seconds to allow one remote probe (default 45)')
    args = parser.parse_args(argv)
    if args.pid is not None and args.pid <= 0:
        parser.error('--pid must be a positive process ID')
    if (args.pid is None) != (args.start_time is None):
        parser.error('--pid and --start-time must be supplied together')
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,128}', args.run_id):
        parser.error('run id must be 1-128 characters of [A-Za-z0-9._-]')
    if not (math.isfinite(args.deadline) and 0 < args.deadline <= MAX_DEADLINE_S and math.isfinite(args.poll) and 0 < args.poll <= 60):
        parser.error(f'--deadline must be 0 < n <= {MAX_DEADLINE_S} and --poll 0 < n <= 60')
    run_id = re.escape(args.run_id.encode())
    bound_rx = re.compile(rb'BOUND run_id=' + run_id + rb' box=([A-Za-z0-9._-]{1,128}) gen=([0-9]+) job=([0-9a-f]{24})')
    terminal = re.compile(rb'TERMINAL run_id=' + run_id + rb' rc=-?[0-9]+')
    # Progress is written while the command is still running, so a deadline can tell queued from dead.
    progress = re.compile(rb'STATE run_id=' + run_id + rb' state=(STARTED|QUEUED|PREEMPTED|LEASED|RUNNING)')
    end = time.monotonic() + args.deadline
    offset, partial, state, seen, bound_info, printed_class = 0, b'', 'missing', None, None, None
    while True:
        try:
            with open(args.receipt, 'rb') as f:
                if os.fstat(f.fileno()).st_size < offset:  # truncated or replaced: read again from the top
                    offset, partial = 0, b''
                f.seek(offset)
                chunk = f.read()
                offset += len(chunk)
            state = seen or 'incomplete'  # file exists; keep the last progress state until a TERMINAL line
            *lines, partial = (partial + chunk).split(b'\n')
            for line in lines:
                line = line.rstrip(b'\r')
                if terminal.fullmatch(line):
                    print(line.decode('ascii'))
                    return 0
                match = progress.fullmatch(line)
                if match:
                    seen = match.group(1).decode('ascii')
                    state = seen
                bmatch = bound_rx.fullmatch(line)
                if bmatch:
                    bound_info = (bmatch.group(1).decode(), bmatch.group(2).decode(), bmatch.group(3).decode())
        except FileNotFoundError:
            state = seen or 'missing'
            offset, partial = 0, b''
        except OSError:
            state = 'unreadable'
        # Classify continuously (the deadline is never the only classification).
        cls, reason, extra = classify(bound_info, args)
        if cls != printed_class:
            printed_class = cls
            rc_line = f'CLASSIFY run_id={args.run_id} class={cls} reason={reason}'
            if extra:
                rc_line += ' ' + extra
            if cls == 'UNKNOWN':
                age = log_growth_age(args.log) if args.log else None
                rc_line += f' age_last_log_growth_s={"unknown" if age is None else f"{age:.0f}"}'
            print(rc_line, file=sys.stderr, flush=True)
        if cls == 'ORPHANED':
            return 3
        remaining = end - time.monotonic()
        if remaining <= 0:
            if args.pid is not None:
                try:
                    result = subprocess.run(['ps', '-p', str(args.pid), '-o', 'stat=', '-o', 'lstart='],
                                            capture_output=True, text=True, check=True)
                    fields = result.stdout.split()
                    alive = bool(fields) and not fields[0].startswith('Z') and ' '.join(fields[1:]) == ' '.join(args.start_time.split())
                except (OSError, subprocess.SubprocessError):
                    alive = False
                if state == 'missing' and alive:
                    state = 'pending'
                print(f'WAIT_DEADLINE run_id={args.run_id} deadline_s={args.deadline:g} receipt_state={state} class={cls} receipt_path={args.receipt}\n'
                      'The run was not cancelled; re-wait for its receipt without resubmitting it.', file=sys.stderr)
            else:
                print(f'WAIT_DEADLINE run_id={args.run_id} deadline_s={args.deadline:g} receipt_state={state} class={cls}\n'
                      'Report ONLY the run id and the receipt state to PM (no log text); do NOT resubmit the run.', file=sys.stderr)
            return 124
        time.sleep(min(args.poll, remaining))


if __name__ == '__main__':
    sys.exit(main())

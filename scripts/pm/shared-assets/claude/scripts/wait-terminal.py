#!/usr/bin/env python3
"""Bounded wait for ONE run's own terminal receipt (CTO REVISE C0ALZJHGE49 thread 1796064277.101769, ts 1796067796.857499).

  wait-terminal.py <run-id> <receipt-file> --deadline <seconds> [--poll <seconds>]

The receipt is its OWN fresh file per run (e.g. <dir>/<run-id>.receipt), never the command's output log. The run's wrapper writes it once, when
the command ends, whatever its exit status; the command's output goes to a separate log that this helper never opens:
  ( ( <remote command> ) > <log> 2>&1 ; printf 'TERMINAL run_id=%s rc=%s\\n' "$RUN_ID" "$?" > <dir>/$RUN_ID.receipt ) &
Only a COMPLETE line "TERMINAL run_id=<run-id> rc=<int>" for this exact run id ends the wait. A partly written line or another run's
TERMINAL line never does.

  exit 0    the terminal receipt was seen; the line is printed on stdout (its rc= is the run's own result).
  exit 124  the deadline passed first. stderr names ONLY the run id and the receipt state; it never prints receipt or log text, which can
            carry credentials or customer text. The run is NOT cancelled: report the run id and the state to PM and never resubmit it.
            States: missing (the file was never created), incomplete (file exists, no STATE or TERMINAL for this run), unreadable,
            or the last progress line "STATE run_id=<id> state=<STARTED|QUEUED|PREEMPTED|LEASED|RUNNING>". QUEUED, LEASED, RUNNING and
            STARTED mean the command is still in flight, not dead. PREEMPTED means the lease was taken or the lane was fenced.
  exit 2    usage error.
"""
import argparse
import math
import os
import re
import sys
import time

MAX_DEADLINE_S = 14400


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('run_id')
    parser.add_argument('receipt')
    parser.add_argument('--deadline', type=float, required=True, help=f'seconds to wait, 0 < n <= {MAX_DEADLINE_S}')
    parser.add_argument('--poll', type=float, default=5.0, help='seconds between reads, 0 < n <= 60')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,128}', args.run_id):
        parser.error('run id must be 1-128 characters of [A-Za-z0-9._-]')
    if not (math.isfinite(args.deadline) and 0 < args.deadline <= MAX_DEADLINE_S and math.isfinite(args.poll) and 0 < args.poll <= 60):
        parser.error(f'--deadline must be 0 < n <= {MAX_DEADLINE_S} and --poll 0 < n <= 60')
    run_id = re.escape(args.run_id.encode())
    terminal = re.compile(rb'TERMINAL run_id=' + run_id + rb' rc=-?[0-9]+')
    # Progress is written while the command is still running, so a deadline can tell queued from dead.
    progress = re.compile(rb'STATE run_id=' + run_id + rb' state=(STARTED|QUEUED|PREEMPTED|LEASED|RUNNING)')
    end = time.monotonic() + args.deadline
    offset, partial, state, seen = 0, b'', 'missing', None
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
        except FileNotFoundError:
            state = seen or 'missing'
            offset, partial = 0, b''
        except OSError:
            state = 'unreadable'
        remaining = end - time.monotonic()
        if remaining <= 0:
            print(f'WAIT_DEADLINE run_id={args.run_id} deadline_s={args.deadline:g} receipt_state={state}\n'
                  'Report ONLY the run id and the receipt state to PM (no log text); do NOT resubmit the run.', file=sys.stderr)
            return 124
        time.sleep(min(args.poll, remaining))


if __name__ == '__main__':
    sys.exit(main())

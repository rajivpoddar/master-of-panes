#!/usr/bin/env python3
"""Read-only hourly check. stdin: [{"number": PR, "headRefOid": "<full SHA>"}, ...].

Pass the full main SHA from the same hourly read. Required Git objects must
already exist locally; this script never fetches or changes refs or worktrees.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SHA = re.compile(r'[0-9a-f]{40}')
LIMIT = 3
BUDGET_SECONDS = 20


class Unavailable(Exception):
    pass


def git_reader(repo, deadline):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_REPLACE_OBJECTS': '1',
           'GIT_NO_LAZY_FETCH': '1', 'GIT_ALLOW_PROTOCOL': ''}

    def git(step, *args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unavailable('history budget exhausted')
        try:
            result = subprocess.run(['git', '-C', str(repo), *args], env=env,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise Unavailable(f'{step}: timeout') from exc
        except OSError as exc:
            raise Unavailable(f'{step}: git not runnable') from exc
        if result.returncode != 0:
            raise Unavailable(f'{step}: unavailable Git history (rc={result.returncode})')
        return result.stdout.strip()
    return git


def evaluate(prs, main_sha, git):
    def miss(reason):
        return {'status': 'UNAVAILABLE', 'reason': str(reason)}

    try:
        if git('repository check', 'rev-parse', '--is-shallow-repository') != 'false':
            raise Unavailable('shallow Git history')
        mainline = set(git('main first-parent history', 'rev-list', '--first-parent', main_sha).splitlines())
    except Unavailable as exc:
        return [{**pr, **miss(exc)} for pr in prs]

    rows = []
    for pr in prs:
        head = pr['headRefOid']
        try:
            bases = git('merge-base', 'merge-base', '--all', main_sha, head).splitlines()
            # Exclude all history common with main, not the first-parent PR chain before
            # its newest merge from main. %P supplies the original (unpruned) parent IDs.
            merges = git('PR first-parent merges', '-c', 'log.showSignature=false', 'log', '--no-color',
                         '--first-parent', '--merges', '--format=%P', f'{main_sha}..{head}').splitlines()
            count = sum(any(parent in mainline for parent in parents.split()[1:]) for parents in merges)
            rows.append({**pr, 'status': 'OK', 'merge_bases': sorted(bases), 'merge_main_count': count,
                         'flag': 'slice/freeze due' if count >= LIMIT else None})
        except Unavailable as exc:
            rows.append({**pr, **miss(exc)})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-dir', required=True, type=Path)
    parser.add_argument('--main', required=True, help='full SHA of the observed main tip')
    args = parser.parse_args(argv)
    if not SHA.fullmatch(args.main):
        parser.error('--main must be a full lowercase Git SHA')
    try:
        prs = json.load(sys.stdin)
        if not isinstance(prs, list):
            raise ValueError
        prs = [{'number': row['number'], 'headRefOid': row['headRefOid']} for row in prs]
        if (any(type(row['number']) is not int or row['number'] <= 0 or not SHA.fullmatch(row['headRefOid']) for row in prs)
                or len({row['number'] for row in prs}) != len(prs)):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        print('UNAVAILABLE: expected unique positive PR numbers with full head SHAs', file=sys.stderr)
        return 2
    rows = evaluate(prs, args.main, git_reader(args.repo_dir, time.monotonic() + BUDGET_SECONDS)) if prs else []
    print(json.dumps(rows, indent=2))
    return 2 if any(row['status'] == 'UNAVAILABLE' for row in rows) else 0


if __name__ == '__main__':
    sys.exit(main())

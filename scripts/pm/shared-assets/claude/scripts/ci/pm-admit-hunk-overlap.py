#!/usr/bin/env python3
"""Rule 62 hunk/symbol overlap decision for pm-admit-ci.sh (merge main into a PR only on conflict or overlap).

Amendment: Rajiv D0AMF0XE6TS thread 1795963638.537719, ts 1795964694.861379 ("Yes"): overlap is counted by changed HUNKS,
not files. For a file both sides changed since the merge-base, main is merged only when
  * hunk:   a main hunk (git diff -U0 BASE..MAIN) lies within WINDOW (default 20) lines of a PR hunk (git diff -U0 BASE..PR),
            both measured in BASE's line coordinates; or
  * symbol: both sides change the same top-level symbol (function/const/class/interface/type/enum/def/shell function).
File-only overlap with disjoint hunks and no shared symbol is NOT overlap. Conflicts and changed CI inputs are decided by the caller.

Symbols are identified from top-level declarations in changed lines and in Git's hunk context headers.
A declaration must name the same symbol on both sides of the shared path.

A hunk `@@ -a,b` covers old lines [a, a+b-1]. For a pure insertion (b == 0), use the base anchor `a`
(the line immediately before the insertion, or 0 at the start). The distance is 0 for overlapping ranges,
20 for a hunk at line 10 and a hunk at line 30.

stdout, ONE line: `<overlap|no_overlap|unknown> <n> <basis> <nearest>`
  n       = number of shared files with a confirmed hunk or symbol match
  basis   = hunk | symbol | none (hunk wins when both apply)
  nearest = comma list of `path:distance` for every shared file (`path:?` when unknown), `@sym=a|b` appended on a symbol match,
            `-` when nothing is shared. Paths have whitespace and commas replaced with `_` (log field only).
`unknown` means some diff evidence was unavailable and no match was confirmed; it is not itself a reason to merge.
Exit 2 for usage errors.
"""
import argparse
import os
import re
import subprocess
import sys

DEFAULT_WINDOW = 20
MAX_COMMON = 200
HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$')
REGULAR = {'100644', '100755'}
JS_EXT = ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.mts', '.cts')
PY_EXT = ('.py',)
SH_EXT = ('.sh', '.bash')
JS_DECL = re.compile(r'^(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:async\s+)?'
                     r'(?:function\s*\*?|abstract\s+class|class|const|let|var|interface|type|enum|namespace)\s+([A-Za-z_$][\w$]*)')
PY_DECL = re.compile(r'^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)|^([A-Z][A-Z0-9_]*)\s*(?::[^=]*)?=(?!=)')
SH_DECL = re.compile(r'^(?:function\s+)?([A-Za-z_][\w:-]*)\s*\(\)\s*\{?|^function\s+([A-Za-z_][\w:-]*)')


class Unreadable(Exception):
    pass


def git(repo, *args):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1'}
    try:
        r = subprocess.run(['git', '-C', repo, '-c', 'core.quotePath=false', *args], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unreadable('git not runnable: %s' % type(exc).__name__)
    if r.returncode != 0:
        raise Unreadable('git %s rc=%d' % (args[0], r.returncode))
    return r.stdout.decode('utf-8', 'surrogateescape')


def raw_changes(repo, base, new):
    """path -> (status, old_mode, new_mode) from `git diff --raw -z --no-renames`; renames show up as a delete plus an add."""
    out = git(repo, 'diff', '--raw', '-z', '--no-renames', '--no-abbrev', '--no-ext-diff', base, new, '--')
    parts = out.split('\0')
    if parts and parts[-1] == '':
        parts.pop()
    if len(parts) % 2:
        raise Unreadable('unparsable raw diff')
    rows = {}
    for meta, path in zip(parts[0::2], parts[1::2]):
        fields = meta.lstrip(':').split(' ')
        if len(fields) < 5:
            raise Unreadable('unparsable raw diff entry')
        rows[path] = (fields[4][:1], fields[0], fields[1])
    return rows


def decl_regex(path):
    low = path.lower()
    if low.endswith(JS_EXT):
        return JS_DECL
    if low.endswith(PY_EXT):
        return PY_DECL
    if low.endswith(SH_EXT):
        return SH_DECL
    return None


def decl_name(rx, text):
    if rx is None or not text or text[0] in ' \t':
        return None
    m = rx.match(text)
    if not m:
        return None
    return next((g for g in m.groups() if g), None)


def parse_diff(out, path):
    """(intervals, decl, hdr) for one path's -U0 diff text."""
    if re.search(r'^(Binary files .* differ|GIT binary patch)$', out, re.M):
        raise Unreadable('binary')
    rx = decl_regex(path)
    ivs, decl, hdr = [], set(), set()
    in_hunk = False
    for line in out.splitlines():
        m = HUNK.match(line)
        if m:
            in_hunk = True
            a = int(m.group(1))
            b = 1 if m.group(2) is None else int(m.group(2))
            ivs.append((a, a + max(0, b - 1)))
            name = decl_name(rx, m.group(5))
            if name:
                hdr.add(name)
            continue
        if in_hunk and line[:1] in '+-' and not line.startswith(('+++ ', '--- ')):
            name = decl_name(rx, line[1:])
            if name:
                decl.add(name)
    if not ivs:
        raise Unreadable('no hunks')
    return ivs, decl, hdr


def file_diff(repo, base, new, path):
    out = git(repo, 'diff', '-U0', '--no-renames', '--no-color', '--no-ext-diff', '--no-textconv', base, new, '--', ':(literal)' + path)
    return parse_diff(out, path)


def distance(x, y):
    """0 when the intervals touch or intersect, else the line distance between their nearest edges."""
    return max(0, max(x[0], y[0]) - min(x[1], y[1]))


def nearest(pr_ivs, main_ivs):
    return min(distance(x, y) for x in pr_ivs for y in main_ivs)


def shared_symbols(p, m):
    _, decl_p, hdr_p = p
    _, decl_m, hdr_m = m
    return (decl_p | hdr_p) & (decl_m | hdr_m)


def decide_file(p, m, window):
    """(basis, distance, symbols) for one shared path with parsed PR side p and main side m."""
    dist = nearest(p[0], m[0])
    if dist <= window:
        return 'hunk', dist, set()
    syms = shared_symbols(p, m)
    if syms:
        return 'symbol', dist, syms
    return 'none', dist, set()


def evaluate(repo, base, pr, main, window):
    """[(path, basis, distance|None, symbols)] for every path both sides changed."""
    pr_rows = raw_changes(repo, base, pr)
    main_rows = raw_changes(repo, base, main)
    common = sorted(set(pr_rows) & set(main_rows))
    if len(common) > MAX_COMMON:
        return [(path, 'unknown', None, set()) for path in common]
    rows = []
    for path in common:
        ps, pm_old, pm_new = pr_rows[path]
        ms, mm_old, mm_new = main_rows[path]
        if ps != 'M' or ms != 'M' or not ({pm_old, pm_new, mm_old, mm_new} <= REGULAR) or pm_old != pm_new or mm_old != mm_new:
            rows.append((path, 'unknown', None, set()))
            continue
        try:
            rows.append((path, *decide_file(file_diff(repo, base, pr, path), file_diff(repo, base, main, path), window)))
        except Unreadable:
            rows.append((path, 'unknown', None, set()))
    return rows


def clean(s):
    return re.sub(r'[\s,]', '_', s) or '_'


def render(rows):
    hits = [r for r in rows if r[1] in ('hunk', 'symbol')]
    basis = next((b for b in ('hunk', 'symbol') if any(r[1] == b for r in hits)), 'none')
    decision = 'overlap' if hits else 'unknown' if any(r[1] == 'unknown' for r in rows) else 'no_overlap'
    parts = []
    for path, b, dist, syms in rows:
        item = '%s:%s' % (clean(path), '?' if dist is None else dist)
        if b == 'symbol':
            item += '@sym=' + '|'.join(sorted(clean(s) for s in syms))
        parts.append(item)
    return '%s %d %s %s' % (decision, len(hits), basis, ','.join(parts) or '-')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--repo', required=True)
    ap.add_argument('--base', required=True, help='merge-base of PR head and main (shared old side of both diffs)')
    ap.add_argument('--pr', required=True, help='PR head commit')
    ap.add_argument('--main', required=True, help='main commit')
    ap.add_argument('--window', type=int, default=DEFAULT_WINDOW)
    args = ap.parse_args(argv)
    if args.window < 0:
        ap.error('--window must be >= 0')
    try:
        rows = evaluate(args.repo, args.base, args.pr, args.main, args.window)
    except Unreadable:
        rows = [('<unreadable>', 'unknown', None, set())]
    print(render(rows))
    return 0


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
"""Rule 62 hunk-level overlap decision tests (Rajiv D0AMF0XE6TS thread 1795963638.537719, ts 1795964694.861379 "Yes").

Every case builds a temp git repo with real history. The helper cases call pm-admit-hunk-overlap.py directly; the decision cases run
`pm-admit-ci.sh --merge-only 123 --dry-run` end to end against the same history (git redirected to the fixture clone, gh stubbed
read-only), so the MAIN_MERGE_REASON line is the one PM sees:
  (a) shared file, hunks > 20 lines apart, no shared symbol -> skip
  (b) shared file, hunks within 20 lines                    -> merge (basis=hunk)
  (c) shared top-level symbol, hunks far apart              -> merge (basis=symbol)
  (d) GitHub reports a conflict                             -> merge (basis=conflict)
Test-file ownership (CTO C0ALZJHGE49 thread 1796004681.388549, ts 1796005163.898179, #15390): changed lines resolve to their innermost
describe/it/test from committed source. Different it in one describe -> skip; same it -> merge; describe header/own lines on both
sides -> merge; unparseable file -> OWNERSHIP_UNKNOWN refusal.
Run: python3 -I ~/.claude/scripts/ci/tests/test_pm_admit_hunk_overlap.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CI_DIR = os.path.dirname(HERE)
HELPER = os.path.join(CI_DIR, 'pm-admit-hunk-overlap.py')
SCRIPT = os.path.join(CI_DIR, 'pm-admit-ci.sh')
REAL_GIT = shutil.which('git')


def base_lines():
    """Two 100-line top-level functions with indented bodies: alpha on lines 1-100, beta on lines 101-200."""
    out = []
    for name in ('alpha', 'beta'):
        out.append('export function %s() {' % name)
        out += ['  const v%d = %d;' % (i, i) for i in range(98)]
        out.append('}')
    return out


def template_lines():
    return ['export function editorConfig() {', '  const version = 1;', '  const help = `'] + [
        'Line of help copy %d' % i for i in range(1, 40)
    ] + ['`;', '  // Display copy to the editor.', '  return { version, help };', '}']


def spec_file(its, describe='describe', header="describe('Alpha', () => {"):
    """A vitest file: an import, a blank line, then one describe holding the given (title, body_lines) `it` blocks separated by blank lines.

    Returns (lines, where) with where['header'], where['close'] and where[title] = line number of the FIRST body line of that it.
    """
    out = ["import { describe, it } from 'vitest';", '', header]
    where = {'header': len(out)}
    for n, (title, body) in enumerate(its):
        if n:
            out.append('')
        out.append("  it('%s', () => {" % title)
        where[title] = len(out) + 1
        out += ['    expect(%d).toBe(%d);' % (i, i) for i in range(body)]
        out.append('  });')
    out.append('});')
    where['close'] = len(out)
    return out, where


def edit(lines, lineno, text):
    new = list(lines)
    new[lineno - 1] = text
    return new


class Fixture:
    """origin repo: base commit, a `topic` PR commit (refs/pull/123/head) and a main commit."""

    def __init__(self, root, pr_lines, main_lines, path='lib/editor.ts', extra_main=None, base=None):
        self.root = root
        self.origin = os.path.join(root, 'origin')
        os.makedirs(os.path.join(self.origin, os.path.dirname(path)))
        self.git('init', '-q', '-b', 'main')
        for k, v in (('user.name', 'Fixture'), ('user.email', 'fixture@example.invalid'), ('commit.gpgsign', 'false')):
            self.git('config', k, v)
        self.path = path
        self.write(base if base is not None else base_lines())
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('switch', '-qc', 'topic')
        self.write(pr_lines)
        self.git('commit', '-qam', 'pr')
        self.head = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/pull/123/head', self.head)
        self.git('switch', '-q', 'main')
        self.write(main_lines)
        for p, body in (extra_main or {}).items():
            with open(os.path.join(self.origin, p), 'w') as fh:
                fh.write(body)
        self.git('add', '.')
        self.git('commit', '-qm', 'main')
        self.main = self.git('rev-parse', 'HEAD')

    def git(self, *args):
        return subprocess.check_output([REAL_GIT, '-C', self.origin, *args], text=True).strip()

    def write(self, lines):
        with open(os.path.join(self.origin, self.path), 'w') as fh:
            fh.write('\n'.join(lines) + '\n')

    def helper(self, window=20, expected_rc=0):
        r = subprocess.run([sys.executable, '-I', HELPER, '--repo', self.origin, '--base', self.base, '--pr', self.head,
                            '--main', self.main, '--window', str(window)], capture_output=True, text=True, timeout=60)
        assert r.returncode == expected_rc, r.stdout + r.stderr
        return r.stdout.strip()

    def merge_only(self, mergeable='MERGEABLE', *, dry_run=True):
        """Use a fixture donor and real disposable Git storage; gh is read-only."""
        checkout = os.path.join(self.root, 'checkout')
        subprocess.check_call([REAL_GIT, 'clone', '-q', self.origin, checkout])
        bin_dir = os.path.join(self.root, 'bin')
        os.makedirs(bin_dir)
        stubs = {
            'git': ('#!/bin/bash\nif [ "$1" = -C ] && [ "$2" = /Users/rajiv/Downloads/projects/heydonna-app ]; '
                    'then shift 2; set -- -C "$CHECKOUT" "$@"; fi\nexec "$REAL_GIT" "$@"\n'),
            'sleep': '#!/bin/sh\nexit 0\n',
            'gh': ('#!/bin/bash\nprintf "%s\\n" "$*" >> "$CALLS"\n'
                   'case "$*" in\n'
                   '  *"--json headRefOid,mergeable"*) echo "$FX_HEAD $FX_MERGEABLE" ;;\n'
                   '  *"--json baseRefName"*) echo main ;;\n'
                   '  *"--json state"*) echo OPEN ;;\n'
                   '  *) exit 1 ;;\n'
                   'esac\n'),
        }
        for name, body in stubs.items():
            p = os.path.join(bin_dir, name)
            with open(p, 'w') as fh:
                fh.write(body)
            os.chmod(p, 0o755)
        home = os.path.join(self.root, 'home')
        os.makedirs(os.path.join(home, '.claude', 'logs'))
        self.calls = os.path.join(self.root, 'calls')
        open(self.calls, 'w').close()
        env = dict(os.environ, PATH='%s:%s' % (bin_dir, os.environ['PATH']), HOME=home, TMPDIR=self.root, REAL_GIT=REAL_GIT,
                   CHECKOUT=checkout, CALLS=self.calls, FX_HEAD=self.head, FX_MERGEABLE=mergeable, PM_ADMIT_RETRY_SLEEP='0')
        cmd = ['bash', SCRIPT, '--merge-only', '123'] + (['--dry-run'] if dry_run else [])
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        return r


def reason_line(out):
    lines = [l for l in out.splitlines() if l.startswith('MAIN_MERGE_REASON: ')]
    assert len(lines) == 1, out
    return lines[0]


class HelperDecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='hunk-overlap-')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fx(self, pr, main, **kw):
        return Fixture(self.tmp, pr, main, **kw)

    def test_a_far_hunks_different_functions_no_overlap(self):
        b = base_lines()
        f = self.fx(edit(b, 10, '  const v8 = 800;'), edit(b, 150, '  const v48 = 4800;'))
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:140')

    def test_template_literal_does_not_hide_enclosing_symbol(self):
        b = template_lines()
        f = self.fx(edit(b, 2, '  const version = 2;'), edit(b, 45, '  return { help, version };'), base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:43@sym=editorConfig')

    def test_indeterminate_typescript_ownership_is_unknown(self):
        b = ['// filler %d' % i for i in range(100)]
        f = self.fx(edit(b, 10, '// PR'), edit(b, 31, '// main'), base=b)
        self.assertEqual(f.helper(expected_rc=3), 'unknown 0 ownership lib/editor.ts:21')

    def test_c_far_hunks_share_symbol_from_source_ranges(self):
        b = base_lines()
        f = self.fx(edit(b, 10, '  const v8 = 800;'), edit(b, 90, '  const v88 = 8800;'))
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:80@sym=alpha')

    def test_b_hunks_within_window_overlap(self):
        b = base_lines()
        f = self.fx(edit(b, 10, '  const v8 = 800;'), edit(b, 30, '  const v28 = 2800;'))
        self.assertEqual(f.helper(), 'overlap 1 hunk lib/editor.ts:20')

    def test_b_window_boundary_21_lines_is_not_overlap(self):
        b = ['// filler %d' % i for i in range(100)]
        f = self.fx(edit(b, 10, '// PR'), edit(b, 31, '// main'), path='lib/editor.txt', base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.txt:21')

    def test_b_pure_insertion_next_to_edit_overlaps(self):
        b = base_lines()
        f = self.fx(edit(b, 10, '  const v8 = 800;'), b[:12] + ['  const added = 1;'] + b[12:])
        self.assertEqual(f.helper(), 'overlap 1 hunk lib/editor.ts:2')

    def test_b_insertions_use_merge_base_anchors(self):
        b = ['// filler %d' % i for i in range(100)]
        f = self.fx(b[:10] + ['// PR'] + b[10:], b[:30] + ['// main'] + b[30:], base=b)
        self.assertEqual(f.helper(), 'overlap 1 hunk lib/editor.ts:20')

    def test_c_shared_top_level_symbol_far_apart_overlaps(self):
        # main changes alpha's declaration line; the PR edits deep inside alpha (89 lines away).
        b = base_lines()
        f = self.fx(edit(b, 90, '  const v88 = 8800;'), edit(b, 1, 'export function alpha(opts) {'))
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:89@sym=alpha')

    def test_different_declaration_names_far_apart_are_not_shared(self):
        b = base_lines() + ['', 'export const LIMIT = 1;'] + ['  // pad %d' % i for i in range(60)] + ['export const OTHER = 2;']
        f = self.fx(edit(b, 202, 'export const LIMIT = 5;'), b + ['export const LIMIT_ALIAS = 3;'], base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:62')

    def test_main_only_file_is_not_shared(self):
        b = base_lines()
        f = self.fx(edit(b, 10, '  const v8 = 800;'), edit(b, 150, '  const v48 = 4800;'), extra_main={'new.txt': 'main\n'})
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:140')   # new.txt is main-only, not shared

    SPEC = 'lib/spec.test.ts'
    ITS = [('first', 12), ('second', 30), ('third', 12)]

    def test_spec_different_it_in_same_describe_is_not_shared(self):
        b, at = spec_file(self.ITS)
        f = self.fx(edit(b, at['first'], '    expect(1).toBe(100);'), edit(b, at['third'], '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/spec.test.ts:%d' % (at['third'] - at['first']))

    def test_spec_same_it_far_apart_is_shared(self):
        b, at = spec_file(self.ITS)
        f = self.fx(edit(b, at['second'], '    expect(1).toBe(100);'), edit(b, at['second'] + 29, '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/spec.test.ts:29@sym=describe:Alpha_>_it:second')

    def test_spec_describe_header_and_own_lines_are_shared(self):
        # The PR edits the describe header line, main edits its closing line: both are the describe's own lines.
        b, at = spec_file(self.ITS)
        f = self.fx(edit(b, at['header'], "describe('Alpha', { retry: 1 }, () => {"), edit(b, at['close'], '}); // end Alpha'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/spec.test.ts:%d@sym=describe:Alpha' % (at['close'] - at['header']))

    def test_spec_header_edit_does_not_share_with_an_it_inside(self):
        b, at = spec_file(self.ITS)
        f = self.fx(edit(b, at['header'], "describe('Alpha', { retry: 1 }, () => {"), edit(b, at['third'], '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/spec.test.ts:%d' % (at['third'] - at['header']))

    def test_spec_different_describes_are_not_shared(self):
        a, at_a = spec_file(self.ITS)
        c, at_c = spec_file(self.ITS, header="describe('Beta', () => {")
        b = a + [''] + c[2:]   # second describe reuses the same it titles under a different describe
        off = len(a) + 1 - 2
        f = self.fx(edit(b, at_a['second'], '    expect(1).toBe(100);'), edit(b, at_c['second'] + off, '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertTrue(f.helper().startswith('no_overlap 0 none lib/spec.test.ts:'), f.helper())

    def test_spec_modifiers_and_tables_resolve_like_plain_calls(self):
        its = [('first', 12), ('second', 30), ('third', 12)]
        b, at = spec_file(its, header="describe.skip('Alpha', () => {")
        b = [l.replace("it('first'", "it.only('first'").replace("it('third'", "it.each([1, 2])('third %s'") for l in b]
        # table form: it.each([1, 2])('third %s', ...) is one it; the callee call itself is not a second scope
        f = self.fx(edit(b, at['first'], '    expect(1).toBe(100);'), edit(b, at['third'], '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/spec.test.ts:%d' % (at['third'] - at['first']))

    def test_spec_unparseable_tip_is_ownership_unknown(self):
        b, at = spec_file(self.ITS)
        f = self.fx(edit(b, at['first'], '    expect(1).toBe(;'), edit(b, at['third'], '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(expected_rc=3), 'unknown 0 ownership lib/spec.test.ts:%d' % (at['third'] - at['first']))

    def test_unreadable_repo_fails_safe(self):
        r = subprocess.run([sys.executable, '-I', HELPER, '--repo', os.path.join(self.tmp, 'missing'), '--base', 'a' * 40,
                            '--pr', 'b' * 40, '--main', 'c' * 40], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout.strip(), 'unknown 0 none <unreadable>:?')


class MergeOnlyDecisionTest(unittest.TestCase):
    """(a)-(d) through the real pm-admit-ci.sh --merge-only --dry-run (read-only: no update-branch, no push)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='hunk-merge-only-')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_case(self, pr, main, mergeable='MERGEABLE', *, base=None, path='lib/editor.ts'):
        f = Fixture(self.tmp, pr, main, base=base, path=path)
        r = f.merge_only(mergeable)
        with open(f.calls) as fh:
            calls = fh.read()
        self.assertNotIn('update-branch', calls)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return f, r.stdout

    def test_a_shared_file_disjoint_hunks_skips(self):
        b = base_lines()
        f, out = self.run_case(edit(b, 10, '  const v8 = 800;'), edit(b, 150, '  const v48 = 4800;'))
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=skip reason=none rule=62 head=%s main=%s '
                         'files=0 shared=lib/editor.ts nearest=lib/editor.ts:140' % (f.head, f.main))
        self.assertIn('MAIN_MERGE: skipped head=%s reason=no_conflict_no_overlap' % f.head, out.splitlines())

    def test_b_hunks_within_20_merges(self):
        b = base_lines()
        f, out = self.run_case(edit(b, 10, '  const v8 = 800;'), edit(b, 25, '  const v23 = 2300;'))
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=merge reason=hunk rule=62 head=%s main=%s '
                         'files=1 shared=lib/editor.ts nearest=lib/editor.ts:15' % (f.head, f.main))
        self.assertIn('MAIN_MERGE: dry-run would attempt update-branch head=%s reason=overlap files=1 main=%s (nothing was changed)'
                      % (f.head, f.main), out.splitlines())

    def test_c_shared_symbol_far_apart_merges(self):
        b = template_lines()
        f, out = self.run_case(edit(b, 2, '  const version = 2;'), edit(b, 45, '  return { help, version };'), base=b)
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=merge reason=symbol rule=62 head=%s main=%s '
                         'files=1 shared=lib/editor.ts nearest=lib/editor.ts:43@sym=editorConfig' % (f.head, f.main))
        self.assertIn('MAIN_MERGE: dry-run would attempt update-branch head=%s reason=overlap files=1 main=%s (nothing was changed)'
                      % (f.head, f.main), out.splitlines())

    def test_indeterminate_ownership_refuses_before_update_branch(self):
        b = ['import { x } from "./x";'] + [f'// filler {i}' for i in range(47)] + ['export const other = 1;']
        f = Fixture(self.tmp, edit(b, 1, 'import { x } from "./y";'), edit(b, 49, 'export const other = 2;'), base=b)
        r = f.merge_only(dry_run=False)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(reason_line(r.stdout), 'MAIN_MERGE_REASON: decision=refuse reason=ownership rule=62 head=%s main=%s '
                         'files=0 shared=lib/editor.ts nearest=lib/editor.ts:48' % (f.head, f.main))
        with open(f.calls) as fh:
            self.assertNotIn('update-branch', fh.read())

    def test_spec_different_it_in_same_describe_skips(self):
        b, at = spec_file(HelperDecisionTest.ITS)
        f, out = self.run_case(edit(b, at['first'], '    expect(1).toBe(100);'), edit(b, at['third'], '    expect(1).toBe(300);'),
                               base=b, path='lib/spec.test.ts')
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=skip reason=none rule=62 head=%s main=%s files=0 '
                         'shared=lib/spec.test.ts nearest=lib/spec.test.ts:%d' % (f.head, f.main, at['third'] - at['first']))
        self.assertIn('MAIN_MERGE: skipped head=%s reason=no_conflict_no_overlap' % f.head, out.splitlines())

    def test_d_github_conflict_merges(self):
        b = base_lines()
        f, out = self.run_case(edit(b, 10, '  const v8 = 800;'), edit(b, 150, '  const v48 = 4800;'), mergeable='CONFLICTING')
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=merge reason=conflict rule=62 head=%s main=%s '
                         'files=1 shared=lib/editor.ts nearest=lib/editor.ts:140' % (f.head, f.main))


if __name__ == '__main__':
    unittest.main(verbosity=2)

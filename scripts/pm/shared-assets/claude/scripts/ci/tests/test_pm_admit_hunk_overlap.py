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


def jsdoc_lines():
    """Two exported functions, each with a 3-line JSDoc block directly above it and an 802-line function.

    alpha: JSDoc lines 1-3, function lines 4-805. beta: JSDoc lines 806-808, function lines 809-1610. A JSDoc line is NOT part of the
    declaration's getStart() range, so it used to be ownerless (live case: PR #15943, convex/editorSessions.ts).
    """
    out = []
    for name in ('alpha', 'beta'):
        out += ['/**', ' * Docs for %s.' % name, ' */', 'export function %s() {' % name]
        out += ['  const v%d = %d;' % (i, i) for i in range(800)]
        out.append('}')
    return out


def template_lines():
    return ['export function editorConfig() {', '  const version = 1;', '  const help = `'] + [
        'Line of help copy %d' % i for i in range(1, 40)
    ] + ['`;', '  // Display copy to the editor.', '  return { version, help };', '}']


def spec_file(its, describe='describe', header="describe('Alpha', () => {", setup=None):
    """A vitest file: an import, a blank line, then one describe holding the given (title, body_lines) `it` blocks separated by blank lines.

    `setup` is an optional list of describe-scope lines (a beforeEach, a helper) placed before the first it, then a blank line.
    Returns (lines, where) with where['header'], where['close'], where['setup'] (first setup line) and where[title] = line number of
    the FIRST body line of that it.
    """
    out = ["import { describe, it } from 'vitest';", '', header]
    where = {'header': len(out)}
    if setup:
        where['setup'] = len(out) + 1
        out += setup + ['']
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


def schema_lines(tables=('alpha', 'beta', 'gamma')):
    """A convex/schema.ts shape: one unnamed `export default defineSchema({...})` holding 42-line table entries separated by blanks.

    Table T starts at line 4 + 43 * index; its field N sits on line start + 1 + N.
    """
    out = ["import { defineSchema, defineTable } from 'convex/server';", '', 'export default defineSchema({']
    for t in tables:
        out.append('  %s: defineTable({' % t)
        out += ['    f%d: v.number(),' % i for i in range(40)]
        out.append('  }).index("by_f0", ["f0"]),')
        out.append('')
    out.append('});')
    return out


def import_lines():
    """A TS module: three imports on lines 1-3, a blank line, then a 61-line function (lines 5-65)."""
    return (["import { a } from './a';", "import { b } from './b';", "import type { C } from './c';", '', 'export function f() {']
            + ['  const v%d = %d;' % (i, i) for i in range(59)] + ['}'])


def far_imports():
    """TS: an import on line 1, 50 comment lines, an import on line 52 (51 lines apart)."""
    return ["import { a } from './a';"] + ['// pad %d' % i for i in range(50)] + ["import { b } from './b';"]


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

    def run_helper(self, window=20):
        return subprocess.run([sys.executable, '-I', HELPER, '--repo', self.origin, '--base', self.base, '--pr', self.head,
                               '--main', self.main, '--window', str(window)], capture_output=True, text=True, timeout=60)

    def helper(self, window=20, expected_rc=0):
        r = self.run_helper(window)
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

    def test_jsdoc_hunk_far_from_pr_hunk_is_no_overlap(self):
        """Main edits beta's JSDoc, PR edits alpha's body 797 lines away: different symbols, outside the window -> NO_OVERLAP."""
        b = jsdoc_lines()
        f = self.fx(edit(b, 10, '  const v6 = 600;'), edit(b, 807, ' * Docs for beta, reworded.'), base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:797')

    def test_jsdoc_hunk_on_symbol_pr_also_changes_is_overlap(self):
        """Main edits alpha's JSDoc, PR edits alpha's body 698 lines away: the JSDoc belongs to alpha -> shared symbol."""
        b = jsdoc_lines()
        f = self.fx(edit(b, 700, '  const v695 = 1;'), edit(b, 2, ' * Docs for alpha, reworded.'), base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:698@sym=alpha')

    def test_jsdoc_hunk_on_both_sides_of_one_symbol_is_overlap(self):
        b = jsdoc_lines()
        f = self.fx(edit(b, 2, ' * Docs for alpha, PR.'), edit(b, 3, ' */ '), base=b)
        self.assertEqual(f.helper().split(' ')[:3], ['overlap', '1', 'hunk'])

    def test_line_comment_block_above_declaration_stays_ownerless(self):
        """Scope boundary (pinned with the stray-comment tests): only block comments (JSDoc) lead a declaration, `//` blocks refuse."""
        b = ['export const a = 1;'] + ['// pad %d' % i for i in range(40)] + ['// beta note', 'export function beta() {', '}']
        f = self.fx(edit(b, 1, 'export const a = 2;'), edit(b, 42, '// beta note, reworded'), base=b)
        self.assertEqual(f.helper(expected_rc=3).split(' ')[:3], ['unknown', '0', 'ownership'])

    def test_jsdoc_separated_by_blank_line_stays_ownerless(self):
        b = ['export const a = 1;'] + ['// pad %d' % i for i in range(40)] + ['/** detached */', '', 'export const z = 1;']
        f = self.fx(edit(b, 1, 'export const a = 2;'), edit(b, 42, '/** detached, reworded */'), base=b)
        self.assertEqual(f.helper(expected_rc=3).split(' ')[:3], ['unknown', '0', 'ownership'])

    def test_comment_with_no_following_statement_stays_unknown(self):
        """Fail closed: a trailing comment block that precedes no declaration still has no owner."""
        b = ['export const a = 1;'] + ['// pad %d' % i for i in range(60)]
        f = self.fx(edit(b, 1, 'export const a = 2;'), edit(b, 61, '// pad changed'), base=b)
        self.assertEqual(f.helper(expected_rc=3).split(' ')[:3], ['unknown', '0', 'ownership'])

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
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:61')   # was 62: pre-existing off-by-one (append anchor 263 - edit 202)

    def test_deletion_hunk_spanning_blank_lines_is_neutral(self):
        """Real case convex/creditsLedger.ts (PR #15824): a deletion hunk covering blank lines between two
        top-level declarations must not report ownership unknown."""
        b = (['export function alpha() {'] + ['  return %d;' % i for i in range(18)] + ['}']     # 1-20
             + ['']                                                                            # 21
             + ['export function beta() {'] + ['  return %d;' % i for i in range(18)] + ['}']   # 22-41
             + ['export function gamma() {'] + ['  return %d;' % i for i in range(56)] + ['}'])  # 42-99
        f = self.fx(edit(b, 80, '  return 800;'), b[41:], base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:39')

    def test_export_without_module_specifier_is_owned(self):
        """Real case convex/creditsLedger.ts (PR #15824): an `export { a, b };` line is owned by the exported names."""
        b = ['import { a } from "./a";', 'import { b } from "./b";', 'export { a, b };'] + [''] + \
            ['export function f() {'] + ['  return %d;' % i for i in range(20)] + ['}']
        f = self.fx(edit(b, 3, 'export { a };'), edit(b, 25, '  return 9999;'), base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:22')

    def test_aliased_local_export_uses_local_owner(self):
        b = ['function alpha() {'] + ['  const v%d = %d;' % (i, i) for i in range(60)] + ['}', '',
             'export { alpha as publicAlpha };', '', 'function beta() {'] + ['  const b%d = %d;' % (i, i) for i in range(60)] + ['}']
        shared = self.fx(edit(b, 65, 'export { alpha as renamedAlpha };'), edit(b, 10, '  const changed = 1;'), base=b)
        self.assertIn('symbol', shared.helper())
        with tempfile.TemporaryDirectory(prefix='hunk-alias-negative-') as root:
            separate = Fixture(root, edit(b, 65, 'export { alpha as renamedAlpha };'), edit(b, 100, '  const changed = 2;'), base=b)
            self.assertTrue(separate.helper().startswith('no_overlap '))

    def test_main_only_file_is_not_shared(self):
        b = base_lines()
        f = self.fx(edit(b, 10, '  const v8 = 800;'), edit(b, 150, '  const v48 = 4800;'), extra_main={'new.txt': 'main\n'})
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:140')   # new.txt is main-only, not shared

    SCHEMA = 'lib/schema.ts'   # alpha 4-45, beta 47-88, gamma 90-131 (see schema_lines)

    def test_schema_disjoint_table_keys_far_apart_do_not_overlap(self):
        b = schema_lines()
        f = self.fx(edit(b, 10, '    f5: v.string(),'), edit(b, 100, '    f9: v.string(),'), path=self.SCHEMA, base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/schema.ts:90')

    def test_schema_same_table_key_far_apart_overlaps(self):
        b = schema_lines()
        f = self.fx(edit(b, 50, '    f2: v.string(),'), edit(b, 85, '    f37: v.string(),'), path=self.SCHEMA, base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/schema.ts:35@sym=defineSchema_>_beta')

    def test_schema_call_own_lines_share_with_every_table(self):
        b = schema_lines()
        f = self.fx(edit(b, 3, 'export default defineSchema({ /* opts */'), edit(b, 100, '    f9: v.string(),'), path=self.SCHEMA, base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/schema.ts:97@sym=defineSchema|defineSchema_>_gamma')

    def test_schema_parse_failure_prints_diagnostic_and_stays_unknown(self):
        b = schema_lines()
        f = self.fx(edit(b, 10, '    f5: v.number(,'), edit(b, 100, '    f9: v.string(),'), path=self.SCHEMA, base=b)
        r = f.run_helper()
        self.assertEqual((r.returncode, r.stdout.strip()), (3, 'unknown 0 ownership lib/schema.ts:90'), r.stdout + r.stderr)
        self.assertIn('pm-admit-hunk-overlap: parse failure file=lib/schema.ts rev=%s error=' % f.head[:12], r.stderr)

    # CTO C0ALZJHGE49 ts 1796280332.697909 (follow-up to PR #15689): imports are owned by `import:<module>` plus their local names.
    def test_import_only_insertion_far_from_main_hunks_is_no_overlap(self):
        b = import_lines()
        f = self.fx(b[:3] + ["import { z } from './z';"] + b[3:], edit(b, 50, '  const v45 = 4500;'), base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:47')

    def test_import_changes_both_sides_within_window_overlap(self):
        b = import_lines()
        f = self.fx(edit(b, 1, "import { a, a2 } from './a';"), edit(b, 2, "import { b, b2 } from './b';"), base=b)
        self.assertEqual(f.helper(), 'overlap 1 hunk lib/editor.ts:1')

    def test_import_same_local_name_from_two_modules_far_apart_overlaps(self):
        b = far_imports()
        f = self.fx(edit(b, 1, "import { x } from './a2';"), edit(b, 52, "import { x } from './b2';"), base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:51@sym=x')

    def test_import_same_module_far_apart_overlaps(self):
        b = far_imports()
        f = self.fx(edit(b, 1, "import { a, q } from './a';"), edit(b, 52, "import { b } from './a';"), base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:51@sym=import:./a')

    def test_import_disjoint_modules_and_names_far_apart_do_not_overlap(self):
        b = far_imports()
        f = self.fx(edit(b, 1, "import { a, q } from './a';"), edit(b, 52, "import { b, r } from './b';"), base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:51')

    def test_export_from_is_owned_like_an_import(self):
        b = far_imports()
        f = self.fx(edit(b, 1, "export { a } from './a';"), edit(b, 52, "export * as ns from './b';"), base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:51')

    def test_blank_line_between_imports_is_neutral(self):
        b = far_imports()
        f = self.fx(b[:1] + [''] + b[1:], edit(b, 52, "import { b, r } from './b';"), base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:51')

    def test_python_imports_are_owned_by_module_and_bound_names(self):
        b = ['import os', 'from a import q'] + ['# pad %d' % i for i in range(50)] + ['import sys', 'x = 1']
        disjoint = self.fx(edit(b, 1, 'import os, re'), edit(b, 53, 'import sys, json'), path='lib/m.py', base=b)
        self.assertEqual(disjoint.helper(), 'no_overlap 0 none lib/m.py:52')

    def test_python_same_bound_name_far_apart_overlaps(self):
        b = ['import os', 'from a import q'] + ['# pad %d' % i for i in range(50)] + ['import sys', 'x = 1']
        f = self.fx(edit(b, 2, 'from a import q as same'), edit(b, 53, 'from c import z as same'), path='lib/m.py', base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/m.py:51@sym=same')

    def test_schema_blank_line_between_tables_is_neutral(self):
        b = schema_lines()
        f = self.fx(b[:46] + [''] + b[46:], edit(b, 100, '    f9: v.string(),'), path=self.SCHEMA, base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/schema.ts:54')

    def test_top_level_calls_without_an_object_argument_own_nothing(self):
        b = ["register('a');"] + ['// pad %d' % i for i in range(50)] + ["register('b');"]
        f = self.fx(edit(b, 1, "register('a2');"), edit(b, 52, "register('b2');"), base=b)
        self.assertEqual(f.helper(expected_rc=3), 'unknown 0 ownership lib/editor.ts:51')

    # Rule 62 tooling fix (PR #15894 refusal RULE62_OWNERSHIP_UNKNOWN): a top-level vi.mock('<module>', factory) added between other mocks,
    # with its comment and blank line, owned nothing, so a PR hunk 287 lines from main's was "unknown" instead of no_overlap.
    @staticmethod
    def mock_lines():
        return (["import { a } from './a';", "vi.mock('./m1', () => ({ m1: 1 }));"] + ['// pad %d' % i for i in range(50)]
                + ["vi.mock('./m2', () => ({ m2: 1 }));"])

    def test_new_module_mock_with_comment_and_blank_is_independent_of_far_main_edit(self):
        b = self.mock_lines()
        pr = b[:2] + ['', '// stub the reviewer', "vi.mock('./m3', () => ({ m3: 1 }));"] + b[2:]
        f = self.fx(pr, edit(b, 52, "vi.mock('./m2', () => ({ m2: 2 }));"), base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/editor.ts:50')

    def test_same_module_mocked_on_both_sides_far_apart_overlaps(self):
        b = self.mock_lines()
        f = self.fx(edit(b, 2, "vi.mock('./m1', () => ({ m1: 9 }));"), edit(b, 52, "vi.mock('./m1', () => ({ m1: 2 }));"), base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:50@sym=import:./m1')

    def test_module_mock_shares_with_an_import_of_the_same_module(self):
        b = ["import { a } from './a';", "import { m } from './m1';"] + ['// pad %d' % i for i in range(50)] + ["vi.mock('./m1', () => ({}));"]
        f = self.fx(edit(b, 2, "import { m, n } from './m1';"), edit(b, 53, "vi.mock('./m1', () => ({ n: 1 }));"), base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/editor.ts:51@sym=import:./m1')

    def test_stray_top_level_comment_beside_a_non_mock_statement_still_owns_nothing(self):
        b = ["import { a } from './a';", "vi.mock('./m1', () => ({}));", 'export const x = 1;', '// note'] + ['// pad %d' % i for i in range(50)] + ["export const y = 1;"]
        f = self.fx(edit(b, 4, '// note v2'), edit(b, 55, 'export const y = 2;'), base=b)
        self.assertEqual(f.helper(expected_rc=3), 'unknown 0 ownership lib/editor.ts:51')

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

    # CTO REVISE on 699dba63 (C0ALZJHGE49 thread 1796004681.388549, ts 1796006348.087439): a describe's header or suite-level setup
    # governs every child, so it shares with each it/test beneath it (either direction); sibling it bodies stay independent.
    SETUP = ['  beforeEach(() => {', '    reset();', '  });']

    def test_a_main_describe_skip_with_pr_child_edit_33_lines_away_overlaps(self):
        b, at = spec_file(self.ITS)
        self.assertEqual(at['second'] + 16 - at['header'], 33)   # the PR edit lands 33 lines below the describe header
        f = self.fx(edit(b, at['second'] + 16, '    expect(1).toBe(100);'), edit(b, at['header'], "describe.skip('Alpha', () => {"),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/spec.test.ts:33@sym=describe:Alpha|describe:Alpha_>_it:second')

    def test_a_pr_describe_header_edit_with_main_child_edit_overlaps(self):
        b, at = spec_file(self.ITS)
        f = self.fx(edit(b, at['header'], "describe.only('Alpha', () => {"), edit(b, at['third'], '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/spec.test.ts:%d@sym=describe:Alpha|describe:Alpha_>_it:third'
                         % (at['third'] - at['header']))

    def test_b_main_before_each_edit_with_pr_child_edit_overlaps(self):
        b, at = spec_file(self.ITS, setup=self.SETUP)
        f = self.fx(edit(b, at['third'], '    expect(1).toBe(300);'), edit(b, at['setup'] + 1, '    reset({ all: true });'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'overlap 1 symbol lib/spec.test.ts:%d@sym=describe:Alpha|describe:Alpha_>_it:third'
                         % (at['third'] - at['setup'] - 1))

    def test_suite_setup_edit_reaches_a_child_of_a_nested_describe(self):
        inner, at = spec_file(self.ITS, header="  describe('Inner', () => {")
        b = ["import { describe, it } from 'vitest';", '', "describe('Outer', () => {"] + self.SETUP + [''] + inner[2:] + ['});']
        hook = 5   # reset() inside Outer's beforeEach (b lines 4-6); inner line L now sits at b line L + 5
        child = at['third'] + 5
        self.assertIn('reset', b[hook - 1])
        f = self.fx(edit(b, child, '    expect(1).toBe(300);'), edit(b, hook, '    reset({ all: true });'), path=self.SPEC, base=b)
        out = f.helper()
        self.assertTrue(out.startswith('overlap 1 symbol lib/spec.test.ts:'), out)
        self.assertIn('describe:Outer|describe:Outer_>_describe:Inner_>_it:third', out)

    def test_c_sibling_it_bodies_stay_independent_with_setup_present(self):
        b, at = spec_file(self.ITS, setup=self.SETUP)
        f = self.fx(edit(b, at['first'], '    expect(1).toBe(100);'), edit(b, at['third'], '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertEqual(f.helper(), 'no_overlap 0 none lib/spec.test.ts:%d' % (at['third'] - at['first']))

    def test_sibling_describes_header_edit_does_not_reach_the_other_describe(self):
        a, at_a = spec_file(self.ITS)
        c, at_c = spec_file(self.ITS, header="describe('Beta', () => {")
        b = a + [''] + c[2:]
        off = len(a) + 1 - 2
        f = self.fx(edit(b, at_a['header'], "describe.skip('Alpha', () => {"), edit(b, at_c['third'] + off, '    expect(1).toBe(300);'),
                    path=self.SPEC, base=b)
        self.assertTrue(f.helper().startswith('no_overlap 0 none lib/spec.test.ts:'), f.helper())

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
        b = ['// header note'] + [f'// filler {i}' for i in range(47)] + ['export const other = 1;']
        f = Fixture(self.tmp, edit(b, 1, '// header note v2'), edit(b, 49, 'export const other = 2;'), base=b)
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

    def test_a_main_describe_skip_with_pr_child_edit_merges(self):
        b, at = spec_file(HelperDecisionTest.ITS)
        f, out = self.run_case(edit(b, at['second'] + 16, '    expect(1).toBe(100);'),
                               edit(b, at['header'], "describe.skip('Alpha', () => {"), base=b, path='lib/spec.test.ts')
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=merge reason=symbol rule=62 head=%s main=%s files=1 '
                         'shared=lib/spec.test.ts nearest=lib/spec.test.ts:33@sym=describe:Alpha|describe:Alpha_>_it:second'
                         % (f.head, f.main))
        self.assertIn('MAIN_MERGE: dry-run would attempt update-branch head=%s reason=overlap files=1 main=%s (nothing was changed)'
                      % (f.head, f.main), out.splitlines())

    def test_b_main_before_each_edit_with_pr_child_edit_merges(self):
        b, at = spec_file(HelperDecisionTest.ITS, setup=HelperDecisionTest.SETUP)
        f, out = self.run_case(edit(b, at['third'], '    expect(1).toBe(300);'),
                               edit(b, at['setup'] + 1, '    reset({ all: true });'), base=b, path='lib/spec.test.ts')
        self.assertEqual(reason_line(out).split(' nearest=')[0],
                         'MAIN_MERGE_REASON: decision=merge reason=symbol rule=62 head=%s main=%s files=1 shared=lib/spec.test.ts'
                         % (f.head, f.main))

    def test_d_unparseable_spec_refuses_with_ownership_unknown(self):
        b, at = spec_file(HelperDecisionTest.ITS)
        f = Fixture(self.tmp, edit(b, at['first'], '    expect(1).toBe(;'), edit(b, at['third'], '    expect(1).toBe(300);'),
                    base=b, path='lib/spec.test.ts')
        r = f.merge_only(dry_run=False)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('decision=refuse reason=ownership', reason_line(r.stdout))
        self.assertIn('RULE62_OWNERSHIP_UNKNOWN', r.stdout)
        # The helper's stderr diagnostic reaches the admission log on its rc 3 refusal (CTO ts 1796280332.697909).
        self.assertIn('RULE62_HELPER_STDERR: pm-admit-hunk-overlap: parse failure file=lib/spec.test.ts', r.stderr)
        with open(f.calls) as fh:
            self.assertNotIn('update-branch', fh.read())

    def test_jsdoc_main_hunk_far_from_pr_hunk_skips(self):
        """Live case PR #15943: main's hunk sits in a declaration's JSDoc 797 lines from the PR hunk -> skip, never refuse."""
        b = jsdoc_lines()
        f, out = self.run_case(edit(b, 10, '  const v6 = 600;'), edit(b, 807, ' * Docs for beta, reworded.'), base=b)
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=skip reason=none rule=62 head=%s main=%s '
                         'files=0 shared=lib/editor.ts nearest=lib/editor.ts:797' % (f.head, f.main))
        self.assertNotIn('RULE62_OWNERSHIP_UNKNOWN', out)
        self.assertIn('MAIN_MERGE: skipped head=%s reason=no_conflict_no_overlap' % f.head, out.splitlines())

    def test_d_github_conflict_merges(self):
        b = base_lines()
        f, out = self.run_case(edit(b, 10, '  const v8 = 800;'), edit(b, 150, '  const v48 = 4800;'), mergeable='CONFLICTING')
        self.assertEqual(reason_line(out), 'MAIN_MERGE_REASON: decision=merge reason=conflict rule=62 head=%s main=%s '
                         'files=1 shared=lib/editor.ts nearest=lib/editor.ts:140' % (f.head, f.main))


if __name__ == '__main__':
    unittest.main(verbosity=2)

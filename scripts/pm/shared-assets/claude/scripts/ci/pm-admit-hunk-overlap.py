#!/usr/bin/env python3
"""Rule 62 hunk/symbol overlap decision for pm-admit-ci.sh (merge main into a PR only on conflict or overlap).

Amendment: Rajiv D0AMF0XE6TS thread 1795963638.537719, ts 1795964694.861379 ("Yes"): overlap is counted by changed HUNKS,
not files. For a file both sides changed since the merge-base, main is merged only when
  * hunk:   a main hunk (git diff -U0 BASE..MAIN) lies within WINDOW (default 20) lines of a PR hunk (git diff -U0 BASE..PR),
            both measured in BASE's line coordinates; or
  * symbol: both sides change the same top-level symbol (function/const/class/interface/type/enum/def/shell function).
File-only overlap with disjoint hunks and no shared symbol is NOT overlap. Conflicts and changed CI inputs are decided by the caller.

Resolve changed base lines against parsed top-level declaration ranges in the merge-base source; resolve changed
new lines in each tip as well, so new and renamed declarations participate. Git hunk headings are never evidence.
JavaScript/TypeScript use MoP's installed TypeScript parser, Python uses ast, and shell ownership is unknown
(no trusted shell parser). Unsupported file types use hunk proximity only.

Test-file ownership (CTO C0ALZJHGE49 thread 1796004681.388549, ts 1796005163.898179, from #15390): in JS/TS a top-level
describe(...) is not a declaration, so every line of a test file used to be ownerless. Each changed line is now also resolved,
from the COMMITTED blob of that revision (never the working tree), to its INNERMOST enclosing describe/it/test call and named by
the title chain, e.g. `describe:A > it:B`. Calls with modifiers or tables (describe.skip, it.only, test.each(t)(title, fn),
it.each`t`(title, fn), suite) count the same way. Two hunks share ownership only when they change
  * the same innermost it/test (same chain), or
  * the same describe's own lines: its header, its closing line, or a non-test statement in its body (beforeEach, a helper), or
  * the same top-level declaration, as before.
A different it/test inside the same describe is NOT shared. A describe's own lines (header: describe -> describe.skip/only/each, title or
modifier; closing line; beforeAll/beforeEach/afterAll/afterEach; describe-scope statements outside any it/test) govern how EVERY child
runs (CTO C0ALZJHGE49 thread 1796004681.388549, ts 1796006348.087439, REVISE on 699dba63), so they DO share with every it/test and
nested describe beneath that describe, in either direction. Sibling it/test bodies stay independent. Blank and comment-only lines between a describe's children are neutral
(they own nothing). If the file does not parse, ownership stays unknown and the receipt stays `unknown 0 ownership` (exit 3); one stderr line
`pm-admit-hunk-overlap: parse failure file=<path> rev=<sha12> error=<why>` names the file and revision that failed.

Unnamed top-level call (rule 70 simplest fix for convex/schema.ts, PR #15689): `export default defineSchema({ transcripts: defineTable(..), .. })`
declares no name, so every changed line used to be ownerless and the decision fell to `unknown`. Its object-literal argument is now
owned by property key: `defineSchema > transcripts` (leading comments included). The same table on both sides is a shared symbol; different
tables more than the window apart are not; the call's own lines (header, closing line) share with every table, like a describe's own lines.

Leading JSDoc (PR #15943, convex/editorSessions.ts): a declaration's JSDoc sits before node.getStart(), so it used to be ownerless and a hunk
inside one refused with `unknown 0 ownership`. A declaration (and a module mock or unnamed top-level call) now owns a block comment that
touches it, from that comment's first line. `//` line-comment blocks, comments separated from the declaration by a blank line and comments
that precede no statement still own nothing.

Import declarations (CTO C0ALZJHGE49 ts 1796280332.697909, follow-up to PR #15689): a TS `import` / `import type` / `export ... from` or a Python
`import` / `from ... import` is owned by `import:<module>` plus the local names it binds, never left ownerless. Same module, or the same bound name
from two modules, is a shared symbol (a duplicate identifier); disjoint modules and names are independent and are judged by the +-20 line hunk rule
alone. Blank and comment-only lines between two consecutive imports are neutral.

A hunk `@@ -a,b` covers old lines [a, a+b-1]. For a pure insertion (b == 0), use the base anchor `a`
(the line immediately before the insertion, or 0 at the start). The distance is 0 for overlapping ranges,
20 for a hunk at line 10 and a hunk at line 30.

stdout, ONE line: `<overlap|no_overlap|unknown> <n> <basis> <nearest>`
  n       = number of shared files with a confirmed hunk or symbol match
  basis   = hunk | symbol | ownership | none (hunk wins when both apply)
  nearest = comma list of `path:distance` for every shared file (`path:?` when the diff is unreadable), `@sym=a|b` on a symbol match,
            `-` when nothing is shared. Paths have whitespace and commas replaced with `_` (log field only).
Exit 0 for a decision and 2 for usage errors. Exit 3 is a typed refusal:
`unknown 0 ownership <nearest>` means declaration ownership is indeterminate;
`unknown 0 none <nearest>` means the diff evidence is unavailable. Neither authorizes a write or a skip.
"""
import argparse
import ast
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys

DEFAULT_WINDOW = 20
MAX_COMMON = 200
HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: |$)')
REGULAR = {'100644', '100755'}
JS_EXT = ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs', '.mts', '.cts')
SUPPORTED = JS_EXT + ('.py', '.sh', '.bash')

# Parse committed bytes from stdin. Never load a tsconfig, module or parser from the target checkout.
TS_RANGES = r'''
const ts = require(process.argv[1]);
const source = ts.createSourceFile(process.argv[2], require('node:fs').readFileSync(0, 'utf8'),
                                   ts.ScriptTarget.Latest, true);
if (source.parseDiagnostics.length) process.exit(2);
function names(node) {
  if (ts.isIdentifier(node)) return [node.text];
  if (ts.isObjectBindingPattern(node) || ts.isArrayBindingPattern(node)) {
    return node.elements.filter(ts.isBindingElement).flatMap(e => names(e.name));
  }
  return [];
}
const line = pos => source.getLineAndCharacterOfPosition(pos).line + 1;
const startLine = node => line(node.getStart(source));
const endLine = node => line(node.getEnd() - 1);
// getStart() skips leading trivia, so a declaration's JSDoc sits on lines no range covers (ownerless -> ownership unknown). A block comment
// (/** JSDoc */ or /* */) that touches the declaration, directly or through an unbroken run of comments, belongs to it: its range begins at
// that block. A blank line ends the run, and `//` line-comment blocks and comments before a blank line stay ownerless (a stray comment
// still refuses rather than guessing; the tests pin that). A comment on the previous statement's own last line is that statement's trailing
// comment and is never a leading one.
const ownStart = node => {
  const lead = ts.getLeadingCommentRanges(source.text, node.getFullStart()) || [];
  let start = startLine(node), next = start;
  for (let i = lead.length - 1; i >= 0; i--) {
    const r = lead[i];
    if (next - line(r.end - 1) > 1) break;
    next = line(r.pos);
    if (r.kind === ts.SyntaxKind.MultiLineCommentTrivia) start = next;
  }
  return start;
};
// line -> {n: owner names, z: neutral (owns nothing), top: painted by a top-level declaration}
const grid = new Array(line(source.getEnd()) + 2).fill(null);
function paint(lo, hi, cell) { for (let l = lo; l <= hi; l++) grid[l] = cell; }
const KIND = { describe: 'describe', suite: 'describe', it: 'it', test: 'it' };
// A describe/it/test call, including modifiers (describe.skip, it.only) and tables (it.each(t)(title, fn), it.each`t`(title, fn)).
function testCall(node) {
  if (!ts.isCallExpression(node)) return null;
  let callee = node.expression;
  if (ts.isCallExpression(callee)) callee = callee.expression;
  else if (ts.isTaggedTemplateExpression(callee)) callee = callee.tag;
  while (ts.isPropertyAccessExpression(callee)) callee = callee.expression;
  if (!ts.isIdentifier(callee) || !Object.prototype.hasOwnProperty.call(KIND, callee.text)) return null;
  const arg = node.arguments[0];
  const title = !arg ? '?' : ts.isStringLiteralLike(arg) ? arg.text : arg.getText(source);
  return { kind: KIND[callee.text], title: title.replace(/\s+/g, ' ') };
}
function walk(node, chain) {
  const t = testCall(node);
  if (!t) { ts.forEachChild(node, c => walk(c, chain)); return; }
  const next = [...chain, t.kind + ':' + t.title];
  paint(startLine(node), endLine(node), { n: [next.join(' > ')] });
  if (t.kind === 'it') return;
  // Lines of a describe body outside every statement are blank or comment-only: neutral.
  for (const fn of node.arguments) {
    if (!(ts.isArrowFunction(fn) || ts.isFunctionExpression(fn)) || !ts.isBlock(fn.body)) continue;
    const inside = new Set();
    for (const st of fn.body.statements) for (let l = startLine(st); l <= endLine(st); l++) inside.add(l);
    const neutral = { n: [], z: 1 };
    for (let l = startLine(fn.body) + 1; l < endLine(fn.body); l++) if (!inside.has(l)) grid[l] = neutral;
  }
  for (const arg of node.arguments) walk(arg, next);
}
// A top-level call with no declared name, e.g. `export default defineSchema({ transcripts: defineTable(...), ... })` (convex/schema.ts),
// owns its object-literal argument by property key: the call's own lines (header, closing line) are `callee`, and each property
// (a table) with its leading comments is `callee > key`. Two tables are independent; the same table is shared; the call's own
// lines share with every table through the same ancestor rule as a describe. Blank lines between properties are neutral.
function topCall(stmt) {
  let expr = ts.isExportAssignment(stmt) || ts.isExpressionStatement(stmt) ? stmt.expression : null;
  while (expr && (ts.isParenthesizedExpression(expr) || ts.isAsExpression(expr) ||
                  (ts.isSatisfiesExpression && ts.isSatisfiesExpression(expr)))) expr = expr.expression;
  return expr && ts.isCallExpression(expr) ? expr : null;
}
function propName(p) {
  if (ts.isSpreadAssignment(p)) return '...' + p.expression.getText(source).replace(/\s+/g, ' ');
  const n = p.name;
  if (!n) return '?';
  return ts.isIdentifier(n) || ts.isStringLiteralLike(n) || ts.isNumericLiteral(n) ? n.text : n.getText(source).replace(/\s+/g, ' ');
}
function paintCallObjects(stmt) {
  const call = topCall(stmt);
  if (!call || !call.arguments.some(ts.isObjectLiteralExpression)) return;
  const callee = call.expression.getText(source).replace(/\s+/g, ' ');
  paint(ownStart(stmt), endLine(stmt), { n: [callee], top: 1 });
  const text = source.text.split('\n');
  for (const arg of call.arguments) {
    if (!ts.isObjectLiteralExpression(arg)) continue;
    let floor = startLine(arg);
    for (const prop of arg.properties) {
      const lead = ts.getLeadingCommentRanges(source.text, prop.getFullStart()) || [];
      const lo = Math.max(floor + 1, lead.length ? line(lead[0].pos) : startLine(prop));
      const hi = endLine(prop);
      paint(lo, hi, { n: [callee + ' > ' + propName(prop)] });
      floor = hi;
    }
    for (let l = startLine(arg) + 1; l < endLine(arg); l++) if (grid[l] && grid[l].top && text[l - 1].trim() === '') grid[l] = { n: [], z: 1 };
  }
}
// An import / export-from declaration is owned by `import:<module specifier>` plus every local binding it introduces (default, namespace,
// named; for export-from the exported names). The same module on both sides, or two modules binding the same local identifier (a TS
// duplicate-identifier), share ownership; disjoint modules and names are independent and fall back to the +-20 line hunk rule. Blank and
// comment-only lines between two consecutive such declarations are neutral.
function importOwners(stmt) {
  if (ts.isImportEqualsDeclaration(stmt)) {
    const r = stmt.moduleReference;
    return ['import:' + (ts.isExternalModuleReference(r) && ts.isStringLiteralLike(r.expression) ? r.expression.text : r.getText(source)),
            stmt.name.text];
  }
  let spec, bound = [];
  if (ts.isImportDeclaration(stmt)) {
    spec = stmt.moduleSpecifier;
    const c = stmt.importClause;
    if (c) {
      if (c.name) bound.push(c.name.text);
      if (c.namedBindings) {
        if (ts.isNamespaceImport(c.namedBindings)) bound.push(c.namedBindings.name.text);
        else for (const e of c.namedBindings.elements) bound.push(e.name.text);
      }
    }
    return ['import:' + (ts.isStringLiteralLike(spec) ? spec.text : spec.getText(source)), ...bound];
  }
  if (ts.isExportDeclaration(stmt)) {
    const c = stmt.exportClause;
    if (c) {
      if (ts.isNamespaceExport(c)) bound.push(c.name.text);
      else for (const e of c.elements) bound.push((stmt.moduleSpecifier ? e.name : (e.propertyName ?? e.name)).text);
    }
    // `export { a, b };` (no module specifier) binds the local names; `export ... from './x'` owns the module and the exported names.
    if (!stmt.moduleSpecifier) return bound.length ? bound : null;
    spec = stmt.moduleSpecifier;
    return ['import:' + (ts.isStringLiteralLike(spec) ? spec.text : spec.getText(source)), ...bound];
  }
  return null;
}
// A top-level module mock `vi.mock('<module>', factory)` (also doMock / unmock / doUnmock, and jest.*) is owned like an import of that module:
// `import:<module>`. The same module mocked or imported on both sides is a shared symbol; mocks of different modules are independent and
// are judged by the +-20 line hunk rule alone. Any other top-level call with no declared name still owns nothing (ownership unknown).
function moduleMock(stmt) {
  const call = topCall(stmt);
  if (!call || !/^(vi|jest)\.(mock|doMock|unmock|doUnmock)$/.test(call.expression.getText(source))) return null;
  const spec = call.arguments[0];
  return spec && ts.isStringLiteralLike(spec) ? 'import:' + spec.text : null;
}
let prevImportEnd = 0;
for (const stmt of source.statements) {
  let ids = [];
  const imp = importOwners(stmt);
  if (imp) {
    paint(startLine(stmt), endLine(stmt), { n: imp, top: 1 });
    if (prevImportEnd) for (let l = prevImportEnd + 1; l < startLine(stmt); l++) if (!grid[l]) grid[l] = { n: [], z: 1 };
    prevImportEnd = endLine(stmt);
    continue;
  }
  prevImportEnd = 0;
  if (ts.isVariableStatement(stmt)) {
    ids = stmt.declarationList.declarations.flatMap(d => names(d.name));
  } else if (ts.isFunctionDeclaration(stmt) || ts.isClassDeclaration(stmt) ||
             ts.isInterfaceDeclaration(stmt) || ts.isTypeAliasDeclaration(stmt) ||
             ts.isEnumDeclaration(stmt) || ts.isModuleDeclaration(stmt)) {
    if (stmt.name) ids = names(stmt.name);
  }
  if (stmt.modifiers?.some(m => m.kind === ts.SyntaxKind.DefaultKeyword)) ids.push('default');
  if (ids.length) {
    for (let l = ownStart(stmt); l <= endLine(stmt); l++) {
      grid[l] = grid[l] && grid[l].top ? { n: [...grid[l].n, ...ids], top: 1 } : { n: ids, top: 1 };
    }
  } else if (moduleMock(stmt)) {
    paint(ownStart(stmt), endLine(stmt), { n: [moduleMock(stmt)], top: 1 });
  } else paintCallObjects(stmt);
  walk(stmt, []);
}
// The blank and comment-only lines that border a module mock (between it and the previous or next top-level statement) belong to it:
// they are neutral. Stray comment lines elsewhere at top level still own nothing (ownership unknown).
const inStatement = new Array(grid.length).fill(false);
for (const stmt of source.statements) for (let l = startLine(stmt); l <= endLine(stmt); l++) inStatement[l] = true;
for (const stmt of source.statements) {
  if (!moduleMock(stmt)) continue;
  for (let l = startLine(stmt) - 1; l >= 1 && !inStatement[l]; l--) if (!grid[l]) grid[l] = { n: [], z: 1 };
  for (let l = endLine(stmt) + 1; l < grid.length - 1 && !inStatement[l]; l++) if (!grid[l]) grid[l] = { n: [], z: 1 };
}
// Blank lines between top-level statements own nothing: neutral, like the import/describe gap rule.
// Comment-only lines stay ownerless (a stray comment refuses rather than guesses).
const tlLines = source.text.split('\n');
for (let l = 1; l < grid.length - 1; l++) {
  if (!grid[l] && l <= tlLines.length && (tlLines[l - 1] || '').trim() === '') grid[l] = { n: [], z: 1 };
}
const owners = [];
for (let l = 1; l < grid.length; l++) {
  const cell = grid[l];
  if (!cell) continue;
  const last = owners[owners.length - 1];
  const sameRun = last && last[1] === l - 1 && JSON.stringify(last[2]) === JSON.stringify(cell.n) && !!last[3] === !!cell.z;
  if (sameRun) last[1] = l; else owners.push(cell.z ? [l, l, [], 1] : [l, l, cell.n]);
}
process.stdout.write(JSON.stringify(owners));
'''


def typescript_parser():
    source = Path(__file__).resolve()
    if source.parts[-7:-1] == ('scripts', 'pm', 'shared-assets', 'claude', 'scripts', 'ci'):
        # Source or staged release. The installed helper uses the immutable active release below.
        parser = source.parents[6] / 'node_modules/typescript/lib/typescript.js'
        if parser.is_file():
            return parser.resolve()
    root = Path(pwd.getpwuid(os.getuid()).pw_dir) / '.local/share/master-of-panes'
    for parser in (root / 'current/node_modules/typescript/lib/typescript.js',
                   root / 'tools/rule62/typescript.js'):
        if parser.is_file():
            return parser.resolve()
    raise FileNotFoundError('MoP TypeScript parser is not installed')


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


def python_import_owners(node):
    """`import:<module>` plus every local name an import binds (`import a.b` binds `a`; `from m import x as y` binds `y`)."""
    if isinstance(node, ast.Import):
        return ['import:' + a.name for a in node.names] + [a.asname or a.name.split('.')[0] for a in node.names]
    return ['import:' + '.' * node.level + (node.module or '')] + [a.asname or a.name for a in node.names if a.name != '*']


def python_ranges(source):
    prev_import_end = 0
    for node in ast.parse(source).body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if prev_import_end and node.lineno > prev_import_end + 1:
                yield prev_import_end + 1, node.lineno - 1, [], 1  # blank or comment-only lines between two imports are neutral
            yield node.lineno, node.end_lineno, python_import_owners(node)
            prev_import_end = node.end_lineno
            continue
        prev_import_end = 0
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield min([node.lineno, *(d.lineno for d in node.decorator_list)]), node.end_lineno, [node.name]
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            yield node.lineno, node.end_lineno, [t.id for t in targets if isinstance(t, ast.Name)]


def diagnose(path, sha, error):
    """One stderr line naming the file, revision and error when ownership cannot be parsed. The stdout receipt is unchanged."""
    print('pm-admit-hunk-overlap: parse failure file=%s rev=%s error=%s' % (clean(path), sha[:12], clean(str(error))[:200]),
          file=sys.stderr)


def source_ranges(repo, sha, path):
    """None if a trusted parse cannot supply ranges on Git's LF line grid."""
    try:
        source = git(repo, 'cat-file', 'blob', f'{sha}:{path}').replace('\r\n', '\n')
        if '\r' in source or ' ' in source or ' ' in source:
            diagnose(path, sha, 'carriage return or line separator in source')
            return None
        if path.lower().endswith('.py'):
            return list(python_ranges(source))
        if path.lower().endswith(JS_EXT):
            env = {k: v for k, v in os.environ.items() if k not in ('NODE_OPTIONS', 'NODE_PATH')}
            env['PATH'] = env.get('PATH', os.defpath) + ':/opt/homebrew/bin'
            parsed = subprocess.run(['node', '-e', TS_RANGES, str(typescript_parser()),
                                     Path(path).name.lower()], input=source.encode('utf-8'), env=env,
                                    cwd=Path(__file__).resolve().parent, capture_output=True, timeout=5)
            if parsed.returncode == 0:
                return json.loads(parsed.stdout)
            diagnose(path, sha, 'typescript parse rc=%d %s' % (parsed.returncode, parsed.stderr.decode('utf-8', 'replace')[-120:]))
            return None
    except (SyntaxError, ValueError, OSError, Unreadable, subprocess.SubprocessError) as exc:
        diagnose(path, sha, '%s: %s' % (type(exc).__name__, exc))
        return None
    diagnose(path, sha, 'no trusted parser for this file type')
    return None


def file_diff(repo, base, new, path):
    """(old start/length, new start/length) for each hunk; ignore heading text."""
    out = git(repo, 'diff', '-U0', '--inter-hunk-context=0', '--no-renames', '--no-color', '--no-ext-diff',
              '--no-textconv', base, new, '--', ':(literal)' + path)
    hunks = []
    for line in out.split('\n'):
        m = HUNK.match(line)
        if m:
            hunks.append(tuple(int(x) if x is not None else 1 for x in m.groups()))
    if not hunks:
        raise Unreadable('no hunks')
    return hunks


def owners(hunks, old_ranges, new_ranges):
    """Return known names plus a flag for any changed line without a known owner."""
    found, unknown = set(), False
    for old, old_len, new, new_len in hunks:
        for start, length, ranges in ((old, old_len, old_ranges), (new, new_len, new_ranges)):
            if not length:
                continue
            end = start + length - 1
            covered_until = start - 1
            for lo, hi, names, *neutral in ranges or ():
                if (names or neutral) and lo <= end and start <= hi:
                    unknown |= lo > covered_until + 1
                    covered_until = max(covered_until, hi)
                    found.update(names)
            unknown |= covered_until < end
    return found, unknown


def shared_owners(pr_names, main_names):
    """Names both sides own, plus suite-level owners that reach a child of the other side.

    An owner `describe:A` is a describe's own lines (header, closing line, beforeEach/afterEach, any describe-scope statement),
    which govern EVERY child of that suite: describe -> describe.skip/only/each, or a changed hook, changes how each child runs.
    So `describe:A` on one side meets `describe:A > it:B` (or any deeper chain) on the other. Two sibling chains
    (`describe:A > it:B`, `describe:A > it:C`) have no ancestor relation and stay independent.
    """
    shared = set(pr_names & main_names)
    for mine, theirs in ((pr_names, main_names), (main_names, pr_names)):
        for name in theirs:
            parts = name.split(' > ')
            for end in range(1, len(parts)):
                ancestor = ' > '.join(parts[:end])
                if ancestor in mine:
                    shared.update((ancestor, name))
    return shared


def distance(x, y):
    """0 when the intervals touch or intersect, else the line distance between their nearest edges."""
    return max(0, max(x[0], y[0]) - min(x[1], y[1]))


def intervals(hunks):
    return [(start, start + max(0, length - 1)) for start, length, _, _ in hunks]


def decide_file(repo, base, pr, main, path, window):
    """(basis, distance, symbols) for one shared path."""
    p, m = file_diff(repo, base, pr, path), file_diff(repo, base, main, path)
    pr_intervals, main_intervals = intervals(p), intervals(m)
    dist = min(distance(x, y) for x in pr_intervals for y in main_intervals)
    if dist <= window:
        return 'hunk', dist, set()
    if path.lower().endswith(SUPPORTED):
        old = source_ranges(repo, base, path)
        pr_names, pr_unknown = owners(p, old, source_ranges(repo, pr, path))
        main_names, main_unknown = owners(m, old, source_ranges(repo, main, path))
        syms = shared_owners(pr_names, main_names)
        if syms:
            return 'symbol', dist, syms
        if pr_unknown or main_unknown:
            return 'ownership', dist, set()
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
            rows.append((path, *decide_file(repo, base, pr, main, path, window)))
        except Unreadable:
            rows.append((path, 'unknown', None, set()))
    return rows


def clean(s):
    return re.sub(r'[\s,]', '_', s) or '_'


def render(rows):
    hits = [r for r in rows if r[1] in ('hunk', 'symbol')]
    basis = next((b for b in ('hunk', 'symbol') if any(r[1] == b for r in hits)), 'none')
    if hits:
        decision = 'overlap'
    elif any(r[1] == 'unknown' for r in rows):
        decision = 'unknown'
    elif any(r[1] == 'ownership' for r in rows):
        decision, basis = 'unknown', 'ownership'
    else:
        decision = 'no_overlap'
    parts = []
    for path, b, dist, syms in rows:
        item = '%s:%s' % (clean(path), '?' if dist is None else dist)
        if b == 'symbol':
            item += '@sym=' + '|'.join(sorted(clean(s)[:120] for s in syms))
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
    receipt = render(rows)
    print(receipt)
    return 3 if receipt.startswith('unknown ') else 0


if __name__ == '__main__':
    sys.exit(main())

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { automaticDeltaReview } from './codex-review-companion.mjs';

test('incremental review excludes main changes after a merge and a later PR commit', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'review-git-fixture-'));
  const git = (...args) => { const r = spawnSync('git', args, { cwd: dir, encoding: 'utf8' }); assert.equal(r.status, 0, r.stderr); return r.stdout.trim(); };
  const commit = (name, text) => { fs.writeFileSync(path.join(dir, name), text); git('add', name); git('commit', '-qm', name); };
  git('init', '-q', '-b', 'main');
  git('config', 'user.email', 'fixture@example.invalid'); git('config', 'user.name', 'Fixture');
  commit('base.txt', 'base\n');
  git('checkout', '-qb', 'feature'); commit('pr.txt', 'first PR change\n');
  const previous = git('rev-parse', 'HEAD');
  git('checkout', '-q', 'main'); commit('main-only.txt', 'main-only sentinel\n');
  git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'));
  git('checkout', '-q', 'feature'); git('merge', '--no-ff', '-qm', 'merge main', 'main');
  commit('later.txt', 'later PR sentinel\n');
  const current = git('rev-parse', 'HEAD');
  const runner = (command, args, opts) => { if (command !== 'git') return { code: 1, stdout: '', stderr: 'classifier unavailable in fixture' }; const r = spawnSync(command, args, { ...opts, encoding: 'utf8' }); return { code: r.status, stdout: r.stdout, stderr: r.stderr }; };
  const args = { reviewType: 'code', repoRoot: dir, _currentHead: current, _prData: { baseRefName: 'main' }, exclude: [], scope: [] };
  const budget = { events: [{ review_type: 'code', layer: 'slot_codex', completed: true, headRefOid: previous }] };
  const result = automaticDeltaReview(args, { headRef: current, diff: '' }, budget, runner);
  assert.match(result.source.diff, /later PR sentinel/);
  assert.doesNotMatch(result.source.diff, /main-only sentinel|main-only\.txt/);
});

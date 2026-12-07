"""Focused proof for lane-exit worktree reclaim (proxy_wt_reclaim + the worker's finish()). Real git, no provider, no network."""
import json
import os
from pathlib import Path
import subprocess
import uuid

import pytest
import proxy_wt_reclaim as wtr
import proxy_worker as worker


def git(repo, *argv, check=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    done = subprocess.run(['git', '-C', str(repo), *argv], capture_output=True, text=True, env=env)
    assert not check or done.returncode == 0, done.stderr
    return done.stdout.strip()


class Repo:
    """A bare origin, a seed clone, and a lane mirror (<root>/.source.git) exactly as the launcher builds it."""

    def __init__(self, base):
        self.base = base.resolve()
        self.origin, self.root = self.base / 'origin.git', self.base / 'proxy-worktrees'
        self.mirror, self.patches = self.root / '.source.git', self.base / 'patches'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.origin)], check=True)
        seed = self.base / 'seed'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], check=True)
        git(seed, 'config', 'user.email', 't@example.com')
        git(seed, 'config', 'user.name', 't')
        (seed / 'a.txt').write_text('base\n')
        (seed / '.gitignore').write_text('ignored.bin\n')
        git(seed, 'add', '-A')
        git(seed, 'commit', '-q', '-m', 'base')
        git(seed, 'push', '-q', str(self.origin), 'HEAD:refs/heads/main')
        self.root.mkdir()
        subprocess.run(['git', 'init', '-q', '--bare', str(self.mirror)], check=True)
        git(self.mirror, 'remote', 'add', 'origin', str(self.origin))
        git(self.mirror, 'config', 'user.email', 't@example.com')
        git(self.mirror, 'config', 'user.name', 't')
        git(self.mirror, 'fetch', '-q', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')

    def lane(self, name):
        path = self.root / name
        git(self.mirror, 'worktree', 'add', '-q', '--detach', str(path), 'refs/remotes/origin/main')
        return path

    def prepare(self, name, cwd=None, **kw):
        kw.setdefault('ps_text', '')
        kw.setdefault('panes_text', '')
        return wtr.prepare(name, str(cwd or self.root / name), root=self.root, mirror=self.mirror, patch_root=self.patches, **kw)

    def registered(self):
        return git(self.mirror, 'worktree', 'list', '--porcelain')


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # execute() chdirs out of the removed tree
    return Repo(tmp_path)


def test_clean_pushed_tree_is_removed(repo):
    path = repo.lane('proxy-clean')
    (path / 'ignored.bin').write_text('x' * 1000)  # ignored build output goes with the tree
    plan = repo.prepare('proxy-clean')
    assert plan.action == 'remove' and plan.note() == 'worktree=remove' and not plan.patch
    assert plan.execute().startswith('WORKTREE_REMOVED')
    assert not path.exists() and str(path) not in repo.registered()
    assert not repo.patches.exists()


def test_pushed_branch_commit_is_clean(repo):
    path = repo.lane('proxy-pushed')
    (path / 'b.txt').write_text('b\n')
    git(path, 'add', 'b.txt')
    git(path, 'commit', '-q', '-m', 'feature')
    git(path, 'push', '-q', 'origin', 'HEAD:refs/heads/feat')
    plan = repo.prepare('proxy-pushed')
    assert plan.action == 'remove' and not plan.patch
    plan.execute()
    assert not path.exists()


def test_dirty_and_unpushed_work_is_patched_then_removed(repo):
    path = repo.lane('proxy-wip')
    (path / 'b.txt').write_text('unpushed-commit-content\n')
    git(path, 'add', 'b.txt')
    git(path, 'commit', '-q', '-m', 'unpushed subject line')
    (path / 'a.txt').write_text('base\ntracked-edit\n')
    (path / 'new.txt').write_text('untracked-content\n')
    plan = repo.prepare('proxy-wip')
    assert plan.action == 'remove' and plan.force
    note = plan.note()
    assert note.startswith('worktree=remove wip_patch=' + str(repo.patches / 'proxy-wip.patch'))
    assert 'wip_commits=' + str(repo.patches / 'proxy-wip.commits.patch') in note
    patch = (repo.patches / 'proxy-wip.patch').read_text()
    assert all(s in patch for s in ('unpushed-commit-content', 'tracked-edit', 'untracked-content'))
    assert 'unpushed subject line' in (repo.patches / 'proxy-wip.commits.patch').read_text()
    assert plan.execute().startswith('WORKTREE_REMOVED')
    assert not path.exists() and str(path) not in repo.registered()
    # The saved patch restores the lane's work on a fresh checkout.
    fresh = repo.lane('proxy-fresh')
    git(fresh, 'apply', '--check', str(repo.patches / 'proxy-wip.patch'))
    git(fresh, 'apply', str(repo.patches / 'proxy-wip.patch'))
    assert (fresh / 'new.txt').read_text() == 'untracked-content\n'


def test_dirty_only_work_has_no_commits_patch(repo):
    path = repo.lane('proxy-dirty')
    (path / 'a.txt').write_text('changed\n')
    plan = repo.prepare('proxy-dirty')
    assert plan.patch and not plan.commits and 'wip_commits' not in plan.note()
    plan.execute()
    assert not path.exists() and (repo.patches / 'proxy-dirty.patch').stat().st_size


LANE_CLI = 'claude -p --name proxy-live --model m --output-format stream-json --verbose'


@pytest.mark.parametrize('ps_text,panes,kept', [
    ('1 ' + LANE_CLI, '', 'live_lane_process'),
    ('1 /usr/bin/sandbox-exec -f p /usr/bin/env TMUX=1 ' + LANE_CLI, '', 'live_lane_process'),
    ('1 python3 proxy_launcher.py hd-builder brief --name proxy-live', '', ''),  # the launcher waiting for this lane is not a lane
    ('1 ' + LANE_CLI.replace('proxy-live', 'proxy-other'), '', ''),
    ('1 ' + LANE_CLI.replace('proxy-live', 'proxy-live-2'), '', ''),
    ('', '%9 0 px-live', 'live_tmux_window'),
    ('', '%9 1 px-live', ''),  # dead pane
    ('', '%9 0 px-other', ''),
])
def test_a_live_lane_keeps_its_tree(repo, ps_text, panes, kept):
    path = repo.lane('proxy-live')
    plan = repo.prepare('proxy-live', ps_text=ps_text, panes_text=panes, own_pane='%1')
    if kept:
        assert plan.action == 'retain' and plan.reason == kept and plan.note() == 'worktree=retain reason=' + kept
        assert plan.execute() == '' and path.exists()
    else:
        assert plan.action == 'remove'


def test_own_pane_is_not_another_lane(repo):
    repo.lane('proxy-live')
    assert repo.prepare('proxy-live', panes_text='%9 0 px-live', own_pane='%9').action == 'remove'


def test_unproven_process_table_keeps_the_tree(repo, tmp_path, monkeypatch):
    path = repo.lane('proxy-live')
    shim = tmp_path / 'bin'
    shim.mkdir()
    (shim / 'ps').write_text('#!/bin/sh\necho "1 /sbin/launchd"\n')  # our own pid is absent: the table cannot be trusted
    (shim / 'ps').chmod(0o755)
    monkeypatch.setenv('PATH', f'{shim}:' + os.environ['PATH'])
    plan = wtr.prepare('proxy-live', str(path), root=repo.root, mirror=repo.mirror, patch_root=repo.patches, panes_text='')
    assert plan.action == 'retain' and plan.reason == 'process_table_unproven' and path.exists()
    (shim / 'ps').write_text('#!/bin/sh\nexit 1\n')
    assert wtr.prepare('proxy-live', str(path), root=repo.root, mirror=repo.mirror, patch_root=repo.patches, panes_text='').action == 'retain'


def test_paths_outside_the_allowlist_are_refused(repo, tmp_path):
    lane = repo.lane('proxy-a')
    other = repo.lane('proxy-b')
    elsewhere = repo.base / 'elsewhere'
    git(repo.mirror, 'worktree', 'add', '-q', '--detach', str(elsewhere), 'refs/remotes/origin/main')
    (repo.root / 'proxy-link').symlink_to(elsewhere)
    standalone = repo.root / 'proxy-shadow'
    subprocess.run(['git', 'clone', '-q', str(repo.origin), str(standalone)], check=True)
    cases = [('proxy-a', other), ('proxy-a', elsewhere), ('proxy-link', repo.root / 'proxy-link'), ('proxy-a', repo.root),
             ('proxy-a', repo.root / 'proxy-a' / '..' / 'proxy-b'), ('', lane), ('../proxy-a', repo.root / '../proxy-a'),
             ('proxy-shadow', standalone), ('proxy-a', '')]
    for name, cwd in cases:
        plan = repo.prepare(name, cwd=cwd or '.')
        assert plan.action == 'retain', (name, cwd)
        assert plan.execute() == ''
    assert all(p.exists() for p in (lane, other, elsewhere, standalone, repo.root, repo.root / 'proxy-link'))
    # Even a hand-built remove plan refuses a path that is not <root>/<lane>.
    assert wtr.Plan('proxy-a', other, repo.root, repo.mirror, 'remove').execute() == 'WORKTREE_RETAINED reason=outside_allowlist'
    assert other.exists()


def test_a_tree_already_gone_is_a_noop(repo):
    plan = repo.prepare('proxy-gone')
    assert plan.action == 'none' and plan.note() == '' and plan.execute() == ''


def test_wip_too_large_to_save_keeps_the_tree(repo, monkeypatch):
    path = repo.lane('proxy-big')
    (path / 'junk.bin').write_bytes(b'x' * 4096)
    monkeypatch.setattr(wtr, 'MAX_WIP_BYTES', 1024)
    plan = repo.prepare('proxy-big')
    assert plan.action == 'retain' and plan.reason == 'wip_too_large' and path.exists()
    assert not list(repo.patches.glob('*')) if repo.patches.exists() else True
    # A tracked diff over the bound is also kept, and leaves no partial patch behind.
    (path / 'junk.bin').unlink()
    (path / 'a.txt').write_text('y' * 4096)
    plan = repo.prepare('proxy-big')
    assert plan.action == 'retain' and plan.reason == 'wip_patch_failed' and path.exists()
    assert not list(repo.patches.glob('*'))


# --- the worker's finish(): decision before the PROXY_STOP relay, removal after it, never on a capacity stop ---

def make_lane(repo, tmp_path, monkeypatch, stop_exit=0):
    name = 'proxy-wtx-' + uuid.uuid4().hex[:8]
    path = repo.lane(name)
    jobdir = tmp_path / 'job'
    jobdir.mkdir()
    seen = tmp_path / 'stop-wt'
    stop = tmp_path / 'stop.sh'
    stop.write_text(f'#!/bin/bash\nprintf %s "${{PROXY_AGENT_STOP_WT-UNSET}}" > {seen}\n[ -d "$PROXY_AGENT_STOP_CWD" ] && echo present > {seen}.cwd\nexit {stop_exit}\n')
    stop.chmod(0o700)
    monkeypatch.setattr(worker, 'helper', lambda n: str(stop) if n == 'proxy-agent-stop.sh' else '/nonexistent/' + n)
    monkeypatch.setattr(worker, 'WORKTREES', repo.root)
    monkeypatch.setattr(worker, 'MIRROR', repo.mirror)
    monkeypatch.setattr(wtr.Path, 'home', classmethod(lambda cls: repo.base))
    job = {'name': name, 'type': 'claude', 'model': 'm', 'token': 't', 'dir': str(jobdir), 'cwd': str(path),
           'out': str(jobdir / 'out.md'), 'jsonl': str(jobdir / 'e.jsonl'), 'log': str(jobdir / 'log'), 'original_brief': str(jobdir / 'b'),
           'env': {'PROXY_QUEUE_DRAIN': '0', 'PROXY_AGENT_RTB': '/nonexistent/remote-test-box.sh'}}
    lane = worker.Lane(job, jobdir / 'job.json')
    lane.log.write_text('')
    return lane, path, seen, jobdir


def test_finish_passes_the_patch_to_the_stop_line_then_removes_the_tree(repo, tmp_path, monkeypatch):
    lane, path, seen, jobdir = make_lane(repo, tmp_path, monkeypatch)
    (path / 'a.txt').write_text('lane work\n')
    assert lane.finish(1) == 1
    day_dir = repo.base / '.heydonna/wip-patches'
    patch = next(day_dir.glob('*-lane-exit/' + lane.job['name'] + '.patch'))
    assert seen.read_text() == f'worktree=remove wip_patch={patch}'
    assert Path(str(seen) + '.cwd').exists()  # the relay ran while the tree still existed
    assert not path.exists()
    assert json.loads((jobdir / 'receipt.json').read_text())['rc'] == 1
    assert 'WORKTREE_REMOVED' in lane.log.read_text()


def test_resumed_legacy_lane_reclaims_from_legacy_mirror(repo, tmp_path, monkeypatch):
    lane, path, seen, _ = make_lane(repo, tmp_path, monkeypatch)
    monkeypatch.setattr(worker, 'MIRROR', tmp_path / 'durable' / 'source.git')
    assert lane.finish(0) == 0
    assert seen.read_text() == 'worktree=remove' and not path.exists()


def test_finish_clean_tree_is_removed_with_no_patch(repo, tmp_path, monkeypatch):
    lane, path, seen, _ = make_lane(repo, tmp_path, monkeypatch)
    assert lane.finish(143) == 143
    assert seen.read_text() == 'worktree=remove' and not path.exists()


def test_capacity_stop_keeps_the_tree_for_resume(repo, tmp_path, monkeypatch):
    lane, path, seen, _ = make_lane(repo, tmp_path, monkeypatch)
    lane.stop_reason = 'capacity-stop'
    assert lane.finish(75) == 75
    assert seen.read_text() == 'UNSET' and path.exists()


def test_keep_worktree_switch(repo, tmp_path, monkeypatch):
    lane, path, seen, _ = make_lane(repo, tmp_path, monkeypatch)
    lane.env['PROXY_AGENT_KEEP_WORKTREE'] = '1'
    assert lane.finish(0) == 0
    assert seen.read_text() == 'UNSET' and path.exists()


def test_failed_stop_relay_or_unknown_custody_keeps_the_tree(repo, tmp_path, monkeypatch):
    lane, path, _, _ = make_lane(repo, tmp_path, monkeypatch, stop_exit=1)
    assert lane.finish(0) == 2 and path.exists()
    lane2, path2, seen2, _ = make_lane(repo, tmp_path / 'b' if (tmp_path / 'b').mkdir() is None else tmp_path, monkeypatch)
    lane2.survivors = [(1, 'sleep')]
    assert lane2.finish(0) == 2 and path2.exists() and not seen2.exists()

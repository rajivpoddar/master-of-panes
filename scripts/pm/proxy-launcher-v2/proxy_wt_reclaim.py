#!/usr/bin/env python3
"""Reclaim a proxy lane's own worktree when the lane exits (Rajiv DM D0AMF0XE6TS thread 1796385656.188549, ts 1796390098.313659).

A lane that died on a wall cap (rc 143), a quota stop (rc 1) or a kill never removed its ~1.4 GB worktree: 90 trees (112 GB)
piled up under /private/tmp/proxy-worktrees on 4 Dec 2026 and the disk hit 95%. The worker calls prepare() before the PROXY_STOP
relay (which still reads the tree) and execute() after it. Rules:
- only <root>/<lane> is ever touched: that exact path, not a symlink, a linked worktree of the shared mirror;
- clean and every commit reachable from a pushed remote ref -> remove;
- dirty or unpushed -> save the WIP first (<lane>.patch against the pushed base, plus <lane>.commits.patch when commits exist),
  then remove; if the WIP cannot be saved the tree stays;
- another live lane process or tmux window for the same lane, or any state that cannot be read, keeps the tree.
No cron, no service: the tree goes away when its own lane stops.
"""
import datetime as dt
import os
from pathlib import Path
import re
import subprocess
import tempfile

NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}')
MAX_WIP_BYTES = 200 * 1024 * 1024  # a larger WIP (generated junk) stays on disk instead of filling it a second time


def _env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(extra or {})
    return env


def _git(repo, *argv, env=None, timeout=60):
    return subprocess.run(['git', '-C', str(repo), *argv], capture_output=True, text=True, errors='replace', timeout=timeout,
                          env=_env(env), stdin=subprocess.DEVNULL)


def _safe(text):
    return re.sub(r'[^A-Za-z0-9_.:/~-]', '_', str(text))[:400]  # a path is never cut: lane name <= 128 plus a fixed prefix


class Plan:
    """What to do with one lane worktree. action: remove | retain | none."""

    def __init__(self, lane, path, root, mirror, action, reason='', patch='', commits='', force=False):
        self.lane, self.path, self.root, self.mirror = lane, Path(path), Path(root), Path(mirror)
        self.action, self.reason, self.patch, self.commits, self.force = action, reason, patch, commits, force

    def note(self):
        """One space-free-key line for the PROXY_STOP message ('' when nothing happens to the tree)."""
        if self.action == 'retain':
            return 'worktree=retain reason=' + _safe(self.reason)
        if self.action != 'remove':
            return ''
        text = 'worktree=remove'
        if self.patch:
            text += ' wip_patch=' + _safe(self.patch)
        if self.commits:
            text += ' wip_commits=' + _safe(self.commits)
        return text

    def execute(self):
        """Remove the tree. Returns a lane-log line ('' when nothing was due)."""
        if self.action != 'remove':
            return ''
        if self.path != self.root / self.lane or self.path.is_symlink():
            return 'WORKTREE_RETAINED reason=outside_allowlist'
        try:
            os.chdir(self.root)  # never leave this process standing inside the tree it removes
        except OSError:
            pass
        argv = ['worktree', 'remove', *(['--force'] if self.force else []), str(self.path)]
        done = _git(self.mirror, *argv, timeout=300)
        _git(self.mirror, 'worktree', 'prune')
        if self.path.exists():
            last = (done.stderr or '').strip().splitlines()[-1:]
            return 'WORKTREE_RETAINED reason=remove_failed ' + _safe(last[0] if last else '')
        return f'WORKTREE_REMOVED lane={self.lane}' + (f' wip_patch={self.patch}' if self.patch else '')


def _live(lane, ps_text, panes_text, own_pane):
    """'' when no other lane owns this name, else why the tree must stay."""
    if ps_text is None:
        try:
            ps_text = subprocess.run(['ps', '-axo', 'pid=,command='], capture_output=True, text=True, errors='replace', timeout=10,
                                     stdin=subprocess.DEVNULL).stdout
        except (OSError, subprocess.SubprocessError):
            return 'process_table_unreadable'
        if not any(row.split(None, 1)[:1] == [str(os.getpid())] for row in ps_text.splitlines()):
            return 'process_table_unproven'
    # A lane's CLI runs with --name <lane> --output-format ...; the launcher that waits for it carries --name too and is not a lane.
    pattern = re.compile(r'(?:^|\s)--name\s+' + re.escape(lane) + r'(?:\s|$)')
    if any(pattern.search(row) and '--output-format' in row for row in ps_text.splitlines()):
        return 'live_lane_process'
    if panes_text is None:
        try:
            panes_text = subprocess.run(['tmux', 'list-panes', '-a', '-F', '#{pane_id} #{pane_dead} #{window_name}'],
                                        capture_output=True, text=True, errors='replace', timeout=5, stdin=subprocess.DEVNULL).stdout
        except (OSError, subprocess.SubprocessError):
            panes_text = ''  # no tmux, no window
    label = 'px-' + lane.removeprefix('proxy-')
    for row in panes_text.splitlines():
        parts = row.split(None, 2)
        if len(parts) == 3 and parts[2] == label and parts[1] == '0' and parts[0] != own_pane:
            return 'live_tmux_window'
    return ''


def lane_live(lane, own_pane=None):
    """'' when no other lane owns this name, else why (the shared rule for worktree and lease release)."""
    return _live(lane, None, None, os.environ.get('TMUX_PANE', '') if own_pane is None else own_pane)


def _stream(repo, argv, dest, env=None):
    """Write a git command's stdout to dest, bounded. False (and no file) on failure, empty output or over the bound."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    size, ok = 0, True
    with os.fdopen(fd, 'wb') as out:
        proc = subprocess.Popen(['git', '-C', str(repo), *argv], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=_env(env),
                                stdin=subprocess.DEVNULL)
        for chunk in iter(lambda: proc.stdout.read(1 << 20), b''):
            size += len(chunk)
            if size > MAX_WIP_BYTES:
                proc.kill()
                ok = False
                break
            out.write(chunk)
        proc.stdout.close()
        ok = proc.wait() == 0 and ok
    if not ok or not size:
        Path(dest).unlink(missing_ok=True)
        return False
    return True


def _untracked_bytes(path):
    done = _git(path, 'ls-files', '--others', '--exclude-standard', '-z')
    if done.returncode:
        return None
    total = 0
    for rel in filter(None, done.stdout.split('\0')):
        try:
            total += os.lstat(path / rel).st_size
        except OSError:
            pass
    return total


def prepare(lane, cwd, *, root, mirror, patch_root=None, ps_text=None, panes_text=None, own_pane=None, now=None):
    """Decide, and save any WIP patch. Never removes anything; Plan.execute() does."""
    root, mirror = Path(root), Path(mirror)

    def keep(reason):
        return Plan(lane, cwd, root, mirror, 'retain', reason)

    try:
        path = Path(cwd or '')
        if not NAME.fullmatch(lane or '') or path != root / lane:
            return keep('outside_allowlist')
        if not path.exists() and not path.is_symlink():
            return Plan(lane, path, root, mirror, 'none')  # already gone (a successor lane released it)
        if path.is_symlink() or path.resolve() != path or not (path / '.git').is_file():
            return keep('outside_allowlist')
        common = _git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        if common.returncode or Path(common.stdout.strip()).resolve() != mirror.resolve():
            return keep('not_mirror_worktree')
        live = _live(lane, ps_text, panes_text, os.environ.get('TMUX_PANE', '') if own_pane is None else own_pane)
        if live:
            return keep(live)
        status = _git(path, 'status', '--porcelain', '--untracked-files=all')
        ahead = _git(path, 'rev-list', 'HEAD', '--not', '--remotes')
        if status.returncode or ahead.returncode:
            return keep('git_unreadable')
        dirty, unpushed = bool(status.stdout.strip()), bool(ahead.stdout.strip())
        if not dirty and not unpushed:
            return Plan(lane, path, root, mirror, 'remove')
        # WIP: patch against the pushed base (upstream, else origin/main), staged through a throwaway index.
        base = ''
        for ref in ('@{u}', 'refs/remotes/origin/main'):
            found = _git(path, 'merge-base', 'HEAD', ref)
            if found.returncode == 0 and found.stdout.strip():
                base = found.stdout.strip()
                break
        if not base:
            return keep('no_pushed_base')
        loose = _untracked_bytes(path)
        if loose is None or loose > MAX_WIP_BYTES:
            return keep('wip_too_large' if loose else 'git_unreadable')
        day = (now or dt.datetime.now()).strftime('%Y-%m-%d')
        out_dir = Path(patch_root) if patch_root else Path.home() / '.heydonna/wip-patches' / f'{day}-lane-exit'
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        patch, commits = out_dir / f'{lane}.patch', out_dir / f'{lane}.commits.patch'
        with tempfile.TemporaryDirectory(prefix='lane-exit-index-') as tmp:
            index = {'GIT_INDEX_FILE': str(Path(tmp) / 'index')}
            if any(_git(path, *argv, env=index, timeout=300).returncode for argv in (('read-tree', 'HEAD'), ('add', '-A'))):
                return keep('wip_snapshot_failed')
            have_patch = _stream(path, ['diff', '--cached', '--binary', base], patch, index)
        count = _git(path, 'rev-list', '--count', f'{base}..HEAD')
        if count.returncode:
            return keep('git_unreadable')
        have_commits = int(count.stdout.strip() or 0) > 0 and _stream(path, ['format-patch', '--stdout', '--binary', f'{base}..HEAD'], commits)
        if (not have_patch and dirty) or (unpushed and not have_commits):
            # Could not save everything that is not on the remote: the tree is the only copy.
            for kept in (patch, commits):
                kept.unlink(missing_ok=True)
            return keep('wip_patch_failed')
        return Plan(lane, path, root, mirror, 'remove', patch=str(patch) if have_patch else '',
                    commits=str(commits) if have_commits else '', force=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return keep('error_' + type(exc).__name__)

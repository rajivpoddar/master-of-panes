#!/usr/bin/env python3
"""Guarded periodic LRU cleanup of git worktrees (HeyDonna host).

Dry run by default; --apply deletes guarded disposable targets directly;
registered git worktrees are removed via git worktree remove.
The default entry point uses approved_cleanup (2026-10-20); the historical
phase 1/2 implementation below is retained for reference, not invoked by main.
--self-test runs against temp repos.
Phase 1 (worktrees): only paths discovered as worktrees (git worktree list,
~/.codex/worktrees, /tmp/wt-* orphans with a .git file) are ever considered,
and only when clean, fully pushed, not in use, and idle > 6h.
Phase 2 (tmp sweep, added 2026-10-18): when free space is still under target,
sweeps /private/tmp/*, /private/tmp/claude-501/* and
/private/tmp/claude-501/*/*/scratchpad/* for (a) standalone git clones that are
valid, clean, fully pushed, no stash, idle >= 24h and (b) non-git dirs idle
>= 24h and > 200 MB. Never touches: cwd/open-file of any process, live Claude
session scratchpads, dirs containing pm-ops*/pmops* databases or RT-bench
files, dirty/unpushed/unverifiable clones (incl. nested repos). These are the
script's own validated temp artifacts, so they are deleted directly (Trash on
the same volume would free nothing) and every deletion is logged with size.
"""
import argparse, fnmatch, glob, json, os, re, shutil, subprocess, sys, time, tempfile
from pathlib import Path

HOME = os.path.realpath(os.path.expanduser("~"))
PROJECTS = os.path.join(HOME, "Downloads", "projects")
LOG = os.path.join(HOME, ".claude", "logs", "worktree-lru.log")
ALERT_STATE = os.path.join(HOME, ".claude", "state", "worktree-lru-alert.ts")
SLACK = os.path.join(HOME, ".claude", "scripts", "slack-send.sh")
ALERT_CHANNEL = "C0ALZJHGE49"
MIN_AGE_S = 3600  # 2026-10-27 (Rajiv C0ALZJHGE49 1793105606.659309/1793108034.275899): clean+pushed tmp worktrees/clones go once
# no process holds them (lsof cwd/open-file) and they have been idle 1h (safety buffer for agents between commands). Was 24h.
PR_HEADS_NS = 'refs/pr-heads'  # GitHub refs/pull/*/head mirrored into the main repo: squash-merged PR heads whose branch was deleted still count as pushed
PR_HEADS_STAMP_S = 3600
TARGET_FREE = 0.15
ALERT_USED = 0.90  # 2026-10-22: alert only under 10% free (was 15%)
CACHE_CAPS = {  # name -> (path, cap bytes, argv); pruned with the tool's own command
    'npm': ('~/.npm', 1 * 2**30, ['npm', 'cache', 'clean', '--force']),
    'bun': ('~/.bun/install/cache', 2 * 2**30, ['bun', 'pm', 'cache', 'rm']),
    'pip': ('~/Library/Caches/pip', 1 * 2**30, ['pip3', 'cache', 'purge']),
    'uv': ('~/.cache/uv', 1 * 2**30, ['uv', 'cache', 'clean']),
    'homebrew': ('~/Library/Caches/Homebrew', 2 * 2**30, ['brew', 'cleanup', '--prune=7']),
}
GH_CACHE_MAX_AGE_S = 2 * 86400  # gh run-log/http cache is regenerable; it churns fast (3.8 GiB all <7d on 2026-10-22)
os.environ['PATH'] = os.pathsep.join([os.path.join(HOME, '.bun/bin'), '/opt/homebrew/bin', os.environ.get('PATH', '')])  # launchd PATH lacks bun
ALERT_FORCE_FREE = 0.10  # below this, cache pruning ignores its 12h guard
LOW_FREE_BYTES = 40 * 2**30  # 2026-10-24: below 40 GiB free the aggressive tier runs, well before the alert (Rajiv D0AMF0XE6TS 1792833036.547439)
LOW_CLONE_AGE_S = 2 * 3600  # aggressive tier: clean + pushed git worktrees/clones age out after 2h instead of 24h
DEAD_SESSION_IDLE_S = 60 * 60  # a session is dead when nothing references its id and its transcript is idle > 60 min
SCRATCH_DEADLINE_S = 8 * 60
NEXT_MAX_AGE_S = 24 * 3600
# Cleanup-agent scratch copies of the live pm-ops ledger are NEVER auto-deleted (safety rule); they are reported instead.
PMOPS_COPY = re.compile(r'\.(db|sqlite)(-wal|-shm)?$', re.I)  # any flat SQLite file in /tmp may be a pm-ops ledger copy
FLAT_KEEP_EXT = re.compile(r'\.(db|sqlite|bundle)(-wal|-shm)?$', re.I)  # DB copies and git bundles (may hold the only copy of unpushed work) are never aged out
LOW_MODE = False  # set by main() when free space < LOW_FREE_BYTES
REPORT = {'reclaimed': {}, 'skips': []}  # filled during a run; consumed by the alert
ALERT_EVERY_S = 6 * 3600
CODEX_DIR = os.path.join(HOME, ".codex", "worktrees")
TMP_WORKTREE_PATTERNS = ("heydonna-*", "pr*-*", "wt-*", "*-main-merge.*")
ORPHAN_GLOBS = ['/private/tmp/*']  # 2026-10-27: every direct child
# --- phase 2: tmp sweep (2026-10-18) ---
SWEEP_ROOT = "/private/tmp"
SWEEP_GLOBS = [
    "/private/tmp/*",
    "/private/tmp/claude-501/*",
    # Per-session agent dirs (<project>/<session-uuid>, incl. tasks/ transcripts). These were never
    # swept: 26 dirs / 17 GB accumulated and pushed the host into swap exhaustion (Rajiv DM
    # D0AMF0XE6TS thread 1792559482.994239, 2026-10-21). Live sessions stay protected by
    # live_session_ids()/under_live_session() plus the cwd/open-file checks.
    "/private/tmp/claude-501/-*/*-*-*-*-*",
    "/private/tmp/claude-501/*/*/scratchpad/*",
]
SWEEP_MIN_AGE_S = 24 * 3600
SWEEP_NONGIT_MIN_BYTES = 200 * 1024 * 1024
SWEEP_DEADLINE_S = 15 * 60
SWEEP_SKIP_NAMES = re.compile(r"^(claude-\d+|cc-socks|com\.apple\..*|launchd.*|powerlog|\..*|wt-.*)$")
# Evidence-like dirs are never auto-swept (Rajiv 2026-10-18: evidence dirs not approved for cleanup).
SWEEP_KEEP_NAMES = re.compile(r"evidence|(^|[-_])qa[-_]?\d|repro-|diag\d", re.I)
# SWEEP_KEEP_NAMES minus its qa<digits> clause (PM 2026-11-20, Rajiv: all clones not linked to an active issue/PR are removed): git clones
# directly under /private/tmp/claude-501 are judged by this regex plus an open-link check in sweep_check instead of by qa<digits>.
SWEEP_KEEP_NAMES_NOQA = re.compile(r"evidence|repro-|diag\d", re.I)
# 2026-11-23 (PM brief, Rajiv C0ALZJHGE49 thread 1795401953.736979: "the free space was 100gb+. where did it all go?"): the qa<digits> clause no
# longer EXCLUDES a dir from the sweep (it hid 304 aged non-git run dirs + 41 clones, ~66 GiB of qa-* under /private/tmp). A qa-named dir is
# swept like any other aged dir (same 24h/in-use/guard/clean+pushed checks) plus an open-link veto (sweep_check): a dir naming an OPEN PR/issue,
# or whose link lookup fails, stays. evidence/repro-/diag stay protected (Rajiv 2026-10-18).
SWEEP_QA_NAME = re.compile(r"(^|[-_])qa[-_]?\d", re.I)
SWEEP_PMOPS = re.compile(r"^pm-?ops.*\.db", re.I)
SWEEP_RT = re.compile(r"(^rt[_-])|(rt-v\d)|(rt[_-]bench)", re.I)
SWEEP_WALK_PRUNE = {"node_modules", ".venv", "venv", "__pycache__", ".next"}
SESSIONS_DIR = os.path.join(HOME, ".claude", "sessions")
PROJ_TRANSCRIPTS = os.path.join(HOME, ".claude", "projects")


def rp(p):
    return os.path.realpath(p)


RUN_ERRORS = []  # self-check: any ' failed: ' / ERROR line in a run pages PM


def log(msg, echo=True):
    if re.search(r' failed: |\bERROR\b|Traceback', msg):
        RUN_ERRORS.append(msg[:200])
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
    if echo:
        print(line)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def git(path, *args, timeout=120):
    # 2026-10-27: heydonna-app is a partial clone; an unknown sha made cat-file lazy-fetch and time out,
    # which aborted all of phase 1. No lazy fetch, and a timeout is a non-zero rc (unproven -> never deleted).
    try:
        r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, errors="replace", timeout=timeout,
                           env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    except subprocess.TimeoutExpired:
        log(f"GIT-TIMEOUT {path} {' '.join(args)[:80]}", echo=False)
        return 124, ""
    return r.returncode, r.stdout


def known_repos(extra_roots=()):
    repos = [os.path.join(PROJECTS, n) for n in ("heydonna-app", "hetzner-autoscaler", "superproofer")]
    repos += sorted(glob.glob(os.path.join(PROJECTS, "heydonna-app-300*")))
    repos += list(extra_roots)
    return [rp(r) for r in repos if os.path.isdir(os.path.join(r, ".git"))]


def list_worktrees(repo):
    """Return (main_path, [worktree paths excluding main])."""
    rc, out = git(repo, "worktree", "list", "--porcelain")
    if rc != 0:
        return None, []
    paths = [rp(l[9:]) for l in out.splitlines()
             if l.startswith("worktree ") and not os.path.islink(l[9:])]
    if not paths:
        return None, []
    return paths[0], paths[1:]


def discover(repos, scan_global=True):
    """Return dict path -> (repo or None, registered)."""
    mains = set(repos)
    found = {}
    for repo in repos:
        main, wts = list_worktrees(repo)
        if main:
            mains.add(main)
        for w in wts:
            found[w] = (repo, True)
    # Worktrees under codex dir / orphans: map to owning repo via .git file
    cands = []
    if scan_global and os.path.isdir(CODEX_DIR):
        cands += glob.glob(os.path.join(CODEX_DIR, "*", "*"))
    for g in (ORPHAN_GLOBS if scan_global else []):
        cands += glob.glob(g)
    for c in cands:
        if os.path.islink(c):
            continue
        c = rp(c)
        if c in found or c in mains or not os.path.isfile(os.path.join(c, ".git")):
            continue
        found[c] = (None, False)
    for m in mains:
        found.pop(m, None)
    return found, mains


def unsafe(path, mains):
    if not path or path in ("/", HOME) or path in mains:
        return True
    if not tmp_worktree_path(path):  # 2026-10-27: ~/.codex is never touched (Rajiv); only direct /private/tmp children
        return True
    if os.path.isdir(os.path.join(path, ".git")):  # a repo root / slot clone, not a worktree
        return True
    return not os.path.isfile(os.path.join(path, ".git")) or len(path.split(os.sep)) < 4


def cwd_paths():
    r = subprocess.run(["lsof", "-w", "-d", "cwd", "-Fn"], capture_output=True, text=True, errors="replace", timeout=120)
    paths = [rp(l[1:]) for l in r.stdout.splitlines() if l.startswith("n/")]
    if r.returncode != 0 or r.stderr.strip() or not paths:
        raise RuntimeError('Cannot establish process cwd protections')
    return paths


def in_use(path, cwds):
    pre = path + os.sep
    return any(c == path or c.startswith(pre) for c in cwds)


def tmux_worktree_paths():
    """Current paths for panes in the live PM/proxy sessions only."""
    try:
        r = subprocess.run(['tmux', 'list-panes', '-a', '-F', '#{session_name}\t#{pane_current_path}'],
                           capture_output=True, text=True, errors='replace', timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f'Cannot establish live tmux pane protections: {type(exc).__name__}')
    if r.returncode != 0:
        # No tmux server is a normal state; a missing executable/other failure is not.
        if 'no server running' in r.stderr.lower() or 'no sessions' in r.stderr.lower():
            return set()
        raise RuntimeError('Cannot establish live tmux pane protections')
    return {rp(path) for line in r.stdout.splitlines()
            for session, sep, path in [line.partition('\t')]
            if sep and session in ('0', 'proxies') and path}


def has_live_reference(path, cwds, argv_text='', pane_paths=()):
    """Whether a process cwd/argv or an owned live tmux pane refers into path."""
    if in_use(path, cwds) or path in argv_text or live_proxy_reference(path):
        return True
    return in_use(path, pane_paths)


def last_used(path):
    ts = []
    for p in (path, os.path.join(path, ".git")):
        try:
            ts.append(os.stat(p).st_mtime)
        except OSError:
            pass
    try:
        with open(os.path.join(path, ".git")) as f:
            gd = f.read().strip().replace("gitdir:", "").strip()
        for n in ("HEAD", "index"):
            try:
                ts.append(os.stat(os.path.join(gd, n)).st_mtime)
            except OSError:
                pass
    except OSError:
        pass
    return max(ts) if ts else time.time()


def check(path, mains, cwds, now, lu_override=None, argv_text='', pane_paths=()):
    """Return (eligible, reason, last_used)."""
    if unsafe(path, mains):
        return False, "unsafe-path", 0
    if path in LANE_HOLDS:  # 2026-11-20: open-linked worktree that failed cleanup_unlinked_clones' full safety check
        return False, LANE_HOLDS[path], 0
    if has_live_reference(path, cwds, argv_text, pane_paths):
        return False, "in-use(live-process)", 0
    lu = lu_override if lu_override is not None else last_used(path)
    if now - lu < MIN_AGE_S:
        return False, f"recent({(now-lu)/3600:.1f}h)", lu
    r = subprocess.run(["git", "--no-optional-locks", "-C", path, "status", "--porcelain"], capture_output=True, text=True, errors="replace", timeout=120)
    rc, out = r.returncode, r.stdout
    if rc != 0:
        return False, "status-failed", lu
    if out.strip():
        return False, "dirty", lu
    rc, out = git(path, "rev-list", "-n1", "HEAD", "--not", "--remotes", f"--glob={PR_HEADS_NS}/*")
    if rc != 0:
        return False, "revlist-failed", lu
    if out.strip() and not tips_pushed([out.strip()], path):
        return False, "unpushed-commits", lu
    return True, "clean+pushed+idle", lu


def refresh_pr_heads():
    """Mirror GitHub refs/pull/*/head into MAIN_REPO (hourly). Squash merges delete the branch, so a PR head is
    only reachable on GitHub through refs/pull; without this every merged PR worktree looked 'unpushed'."""
    stamp = os.path.join(STATE, 'pr-heads-fetch.stamp')
    if os.path.exists(stamp) and time.time() - os.stat(stamp).st_mtime < PR_HEADS_STAMP_S:
        return
    rc, _ = git(MAIN_REPO, 'fetch', '-q', '--no-tags', 'origin', f'+refs/pull/*/head:{PR_HEADS_NS}/*', timeout=600)
    log(f'PR-HEADS fetch rc={rc}')
    if rc == 0:
        os.makedirs(STATE, exist_ok=True); open(stamp, 'w').write(str(time.time()))


def tips_pushed(shas, repo=None):
    """True when every sha exists in MAIN_REPO and is reachable from a remote branch or a GitHub PR head.
    2026-11-02: with repo= (the worktree/clone itself), a sha reachable from that repo's own remote-tracking
    refs also counts; non-heydonna worktrees (master-of-panes) were always 'repository-changed' because
    their shas never exist in MAIN_REPO (Rajiv C0ALZJHGE49 thread 1793594278.220399)."""
    for sha in shas:
        if repo:
            rc, out = git(repo, 'rev-list', '-n1', sha, '--not', '--remotes')
            if rc == 0 and not out.strip() and git(repo, 'branch', '-r', '--contains', sha)[1].strip():
                continue
        if git(MAIN_REPO, 'cat-file', '-e', sha + '^{commit}')[0] != 0:
            return False
        rc, out = git(MAIN_REPO, 'rev-list', '-n1', sha, '--not', '--remotes', f'--glob={PR_HEADS_NS}/*')
        if rc != 0 or out.strip():
            return False
    return True


def du_bytes(path):
    r = subprocess.run(["du", "-sk", path], capture_output=True, text=True, errors="replace")
    try:
        return int(r.stdout.split()[0]) * 1024
    except (ValueError, IndexError):
        return 0


def free_frac(path="/"):
    u = shutil.disk_usage(path)
    return u.free / u.total


def tmp_worktree_path(path):
    """Only an allowlisted direct child of the macOS temporary directory."""
    # 2026-10-22: every direct child of /private/tmp qualifies (agents name worktrees blog-*, donna-*, sindhu-*, ...),
    # so phase 1 deletes them for real instead of moving them to Trash, which freed nothing on the same volume.
    return bool(path and os.path.dirname(path) in ('/tmp', '/private/tmp')
                and os.path.basename(path) not in ('claude-501',)  # 2026-10-27: name patterns dropped (67 'unsafe-path' skips: blogfix-wt, hotfix-*, rev-*, ...)
                and not re.fullmatch(r'heydonna-app-30\d+', os.path.basename(path)))


def remove(path, repo=None, registered=False):
    """Delete guarded disposable targets directly; registered worktrees use git worktree remove."""
    if (not path or path in ('/', HOME, PROJECTS) or os.path.islink(path)
            or re.fullmatch(r'heydonna-app-30\d+', os.path.basename(path))):
        raise ValueError('unsafe cleanup target')
    if not tmp_worktree_path(path):
        if rp(path) != path:
            raise ValueError('unsafe Trash target')
        # 2026-10-24 (Rajiv DM ts 1792857068.046079): clean+pushed registered git worktrees are removed directly.
        # Caller (run) has already passed check(): idle, clean, no unpushed commits, not in use, not a main/slot clone.
        if os.path.isfile(os.path.join(path, '.git')) and not os.path.isdir(os.path.join(path, '.git')):
            main, _ = list_worktrees(path)
            if not main or main == path or not os.path.isdir(os.path.join(main, '.git')):
                log(f'SKIP {path} reason=unverifiable-worktree'); return False
            size = du_bytes(path)
            rc, out = git(main, 'worktree', 'remove', path)
            if rc:
                log(f'SKIP {path} reason=git-worktree-remove-failed rc={rc} {out.strip()[:120]}'); return False
            git(main, 'worktree', 'prune')
            gone = not os.path.lexists(path)
            if gone:
                log(f'RM category=worktree bytes={size} path={path}')
            return gone
        # 2026-11-02 (Rajiv C0ALZJHGE49 thread 1793594278.220399, ts 1793598278.775219: "directly rm the worktrees in
        # the script, don't trash them"): a validated standalone clone is removed directly; anything else is skipped.
        if os.path.isdir(os.path.join(path, '.git')) and clone_state(path) is None and path not in known_repos() \
                and not re.fullmatch(r'heydonna-app(-30\d+)?', os.path.basename(path)) and len(path.split(os.sep)) >= 5:
            size = du_bytes(path)
            shutil.rmtree(path)
            if not os.path.lexists(path):
                log(f'RM category=clone bytes={size} path={path}')
            return not os.path.lexists(path)
        log(f'SKIP {path} reason=not-a-verified-worktree-or-clone'); return False
    p = rp(path)
    if (os.path.dirname(p) != '/private/tmp' or not tmp_worktree_path(p)
            or not os.path.isdir(p) or os.path.isdir(os.path.join(p, '.git'))):
        log(f'SKIP {path} reason=unsafe-tmp-worktree'); return False
    repos = known_repos()
    mains, owner = set(repos), None
    for r in repos:
        main, wts = list_worktrees(r)
        if not main:
            log(f'SKIP {p} reason=worktree-inventory-unavailable repo={r}'); return False
        mains.add(main)
        if p in wts:
            owner = r
    if registered and owner is None:
        log(f'SKIP {p} reason=registered-worktree-owner-changed'); return False
    if os.path.isfile(os.path.join(p, '.git')):
        main, _ = list_worktrees(p)
        if main:
            mains.add(main)
        else:
            log(f'SKIP {p} reason=unverifiable-worktree'); return False
    if p in mains or os.lstat(p).st_uid != os.getuid():
        log(f'SKIP {p} reason=repo-root-or-foreign-owner'); return False
    # 2026-10-27: linked worktrees share the main repo's branches, so clone_state(--branches) always failed here
    # (94/94 'repository-changed'). Worktrees re-check their own state (clean + HEAD pushed); clones keep clone_state.
    wt_bad = None
    if os.path.isfile(os.path.join(p, '.git')):
        r_ = subprocess.run(['git', '--no-optional-locks', '-C', p, 'status', '--porcelain'], capture_output=True, text=True, errors="replace", timeout=120)
        rc_, h_ = git(p, 'rev-parse', 'HEAD')
        wt_bad = r_.returncode != 0 or r_.stdout.strip() or rc_ != 0 or not tips_pushed([h_.strip()], p)
    elif os.path.lexists(os.path.join(p, '.git')):
        wt_bad = bool(clone_state(p))
    if wt_bad:
        log(f'SKIP {p} reason=repository-changed'); return False
    # Recheck age, identity and live cwd immediately before the destructive command.
    before = os.lstat(p)
    size = du_bytes(p)
    recent, _ = tree_scan(p, time.time() - MIN_AGE_S)
    if (recent or time.time() - last_used(p) < MIN_AGE_S
            or has_live_reference(p, list(cwd_paths()) + list(open_file_paths()), process_refs_text())
            or live_proxy_reference(p)):
        log(f'SKIP {p} reason=recent-or-in-use'); return False
    current = os.lstat(p)
    if (os.path.islink(p) or rp(p) != p
            or (before.st_dev, before.st_ino, before.st_mtime_ns)
            != (current.st_dev, current.st_ino, current.st_mtime_ns)):
        log(f'SKIP {p} reason=path-changed'); return False
    if owner:
        rc, out = git(owner, 'worktree', 'remove', p)
        if rc:
            log(f'SKIP {p} reason=git-worktree-remove-failed rc={rc} {out.strip()}'); return False
    else:
        subprocess.run(['/bin/rm', '-rf', '--', p], check=True)
    gone = not os.path.lexists(p)
    if gone:
        log(f'RM category=tmp-worktree bytes={size} path={p}')
    if owner:
        rc, _ = git(owner, 'worktree', 'prune')
        if rc:
            log(f'PRUNE-FAILED repo={owner} rc={rc}')
    return gone


def note_reclaimed(cat, nbytes):
    REPORT['reclaimed'][cat] = REPORT['reclaimed'].get(cat, 0) + nbytes


def note_skip(path, reason):
    REPORT['skips'].append((path, re.split(r"[(:]", reason)[0]))


def remove_sweep(path, root='/private/tmp'):
    """Delete one sweep-validated generated temp artifact (clone, scratch dir) directly: Trash on the same
    volume frees nothing. Caller has already run sweep_check; re-assert path shape here."""
    p = rp(path)
    ok_root = p.startswith(root + os.sep) and len(p.split(os.sep)) >= 4
    if (p != path or not ok_root or os.path.islink(path) or not os.path.isdir(p)
            or p == '/private/tmp/claude-501' or re.fullmatch(r'heydonna-app-30\d+', os.path.basename(p))
            or os.lstat(p).st_uid != os.getuid()):
        log(f'SKIP {path} reason=unsafe-sweep-target'); return False
    if os.path.isfile(os.path.join(p, '.git')):
        log(f'SKIP {p} reason=worktree-belongs-to-phase1'); return False
    r = subprocess.run(['/bin/rm', '-rf', '--', p], capture_output=True, text=True, errors="replace")
    if r.returncode and os.path.exists(p):
        log(f'SKIP {p} reason=rm-failed {r.stderr.strip()[:120]}'); return False
    return not os.path.lexists(p)


def prune_caches(apply, force=False):
    """Prune regenerable package caches over their cap with each tool's own command (12h stamp unless force)."""
    stamp = os.path.join(STATE, 'cleanup-cache-prune.stamp')
    if not force and os.path.exists(stamp) and time.time() - os.stat(stamp).st_mtime < 12 * 3600:
        log('Caches: 12h guard skipped'); return
    ghc = os.path.join(HOME, '.cache', 'gh')
    if os.path.isdir(ghc) and not os.path.islink(ghc):
        cutoff, freed = time.time() - GH_CACHE_MAX_AGE_S, 0
        for root, dirs, files in os.walk(ghc, followlinks=False):
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    st = os.lstat(fp)
                    if st.st_mtime < cutoff and os.path.dirname(rp(fp)).startswith(ghc):
                        if apply:
                            os.unlink(fp)
                        freed += st.st_blocks * 512
                except OSError:
                    pass
        log(f'Caches: gh files older than {GH_CACHE_MAX_AGE_S//86400}d {"removed" if apply else "would remove"} {freed/2**30:.2f} GiB')
        if apply:
            note_reclaimed('cache:gh', freed)
    for name, (path, cap, argv) in CACHE_CAPS.items():
        path = os.path.expanduser(path)
        if not os.path.isdir(path) or not shutil.which(argv[0]):
            continue
        if LOW_MODE:
            cap //= 2
        before = du_bytes(path)
        if before <= cap:
            log(f'Caches: {name} {before/2**30:.2f} GiB <= cap {cap/2**30:.0f} GiB'); continue
        log(f'Caches: {name} {before/2**30:.2f} GiB > cap {cap/2**30:.0f} GiB -> {" ".join(argv)}')
        if not apply:
            continue
        try:
            r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=600, cwd=MAIN_REPO if name == 'bun' else HOME)  # bun needs a package.json
            log(f'Caches: {name} rc={r.returncode} {r.stderr.strip()[:120]}')
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f'Caches: {name} failed {type(e).__name__}'); continue
        note_reclaimed(f'cache:{name}', max(0, before - du_bytes(path)))
    if apply:
        os.makedirs(STATE, exist_ok=True)
        open(stamp, 'w').write(str(time.time()))


def tmp_group_sizes():
    """Size (bytes) of each depth-1 entry of /private/tmp and of each claude-501 session dir, via two du calls."""
    sizes = {}
    for root in ('/private/tmp', '/private/tmp/claude-501/-Users-rajiv-Downloads-projects-heydonna-app'):
        try:
            r = subprocess.run(['du', '-d', '1', '-k', root], capture_output=True, text=True, errors="replace", timeout=240)
        except subprocess.TimeoutExpired:
            continue
        for line in r.stdout.splitlines():
            k, _, pth = line.partition('\t')
            if k.isdigit() and pth != root:
                sizes[pth] = int(k) * 1024
    # flat files directly in /private/tmp (du -d1 omits them)
    try:
        for e in os.scandir('/private/tmp'):
            if e.is_file(follow_symlinks=False):
                pth = e.path
                sizes[pth] = e.stat(follow_symlinks=False).st_size
    except OSError:
        pass
    return sizes


def top_unreclaimable(n=6):
    """Group skip records + protected flat files by depth-1 /tmp entry (or claude-501 session) with a reason."""
    import collections
    groups = collections.defaultdict(collections.Counter)

    def key(pth):
        m = re.match(r'(/private/tmp/claude-501/-[^/]+/[^/]+)', pth) or re.match(r'(/private/tmp/[^/]+)', pth)
        return m.group(1) if m else None
    for pth, why in REPORT['skips']:
        k = key(pth)
        if k and k != '/private/tmp/claude-501':
            groups[k][why] += 1
    sizes = tmp_group_sizes()
    # pm-ops ledger copies: protected flat files and dirs
    pm = [(pth, s) for pth, s in sizes.items() if os.path.isfile(pth) and PMOPS_COPY.search(os.path.basename(pth))]
    bundles = sum(s for pth, s in sizes.items() if os.path.isfile(pth) and pth.endswith('.bundle'))
    out = []
    if pm:
        out.append((sum(s for _, s in pm), f'{len(pm)} SQLite/pm-ops ledger copies in /tmp (cleanup-pr scratch)', 'protected: pm-ops DB, never auto-deleted'))
    if bundles:
        out.append((bundles, 'git bundles in /tmp', 'protected: may hold the only copy of unpushed work'))
    for k, reasons in groups.items():
        sz = sizes.get(k, 0)
        if sz:
            out.append((sz, k.replace('/private/tmp/', '/tmp/'), ', '.join(f'{w}x{c}' for w, c in reasons.most_common(2))))
    out.sort(reverse=True)
    return out[:n]


def alert_if_needed(apply):
    u = shutil.disk_usage("/")
    used = 1 - u.free / u.total
    if used < ALERT_USED:
        return
    line = f"DISK ALERT: / is {used*100:.0f}% used ({u.free/2**30:.0f} GiB free)"
    print(line)
    log(line, echo=False)
    if not apply:
        return
    try:
        last = float(open(ALERT_STATE).read().strip())
    except (OSError, ValueError):
        last = 0
    if time.time() - last < ALERT_EVERY_S:
        return
    rec = REPORT['reclaimed']
    rec_s = ', '.join(f'{k} {v/2**30:.1f} GiB' for k, v in sorted(rec.items(), key=lambda x: -x[1]) if v >= 2**26) or 'nothing'
    tops = ''
    try:
        tops = '\n'.join(f'- {s/2**30:.1f} GiB {n}: {w}' for s, n, w in top_unreclaimable())
    except Exception as e:
        tops = f'- (breakdown failed: {type(e).__name__})'
    msg = (f":warning: {line}. This run reclaimed {sum(rec.values())/2**30:.1f} GiB ({rec_s}).\n"
           f"Top items it cannot reclaim:\n{tops}\nLog: ~/.claude/logs/worktree-lru.log")
    r = subprocess.run([SLACK, "-c", ALERT_CHANNEL, msg],
                       capture_output=True, text=True, errors="replace",
                       env={**os.environ, "SLACK_SEND_AS": "alerts"})  # Rajiv 10-13: alerts come from the HeyDonna Alerts bot
    if r.returncode == 0:
        os.makedirs(os.path.dirname(ALERT_STATE), exist_ok=True)
        open(ALERT_STATE, "w").write(str(time.time()))


# ---------------------------------------------------------------- self-check (2026-10-27)
# Pages PM (C0ALZJHGE49, Alerts bot, no Rajiv mention) when the cleaner silently stops working:
# (a) a run logged an error, or no cleanup progress for 30 min; (b) >20 GiB of clean+pushed /tmp
# worktrees idle >1h survived an apply run; (c) / at or over 92% used. Runs at the end of every apply run
# and from the com.heydonna.worktree-lru-selfcheck launchd job (--self-check) so (a) fires even if
# this job stops. Each condition re-pages at most hourly, except (c): at most once per 6 h for the same
# disk band, sooner only when usage rises a band.
# 2026-11-24 (pm-ops row 41245, 3+ false pages): (a) "stale" now counts per-entry progress (the newest
# log line the job itself wrote), not only completed phases, because one phase can run ~1 h while it logs
# a line every few seconds. (c) was hourly at 88%; the 95% line is the PM's Trash-empty trigger.
STATUS = os.path.join(HOME, '.claude', 'state', 'worktree-lru-status.json')
SELFCHECK_STATE = os.path.join(HOME, '.claude', 'state', 'worktree-lru-selfcheck.json')
STALE_S, LEFTOVER_MAX, SELFCHECK_EVERY_S = 30 * 60, 20 * 2**30, 3600
SELFCHECK_USED_PCT = 92   # page at >= this % used
DISK_BAND_STEP_PCT = 3    # bands: 92-94, 95-97, 98-100 (95 = the PM's Trash-empty line)
DISK_REPAGE_S = 6 * 3600  # same band re-pages no sooner than this
FUTURE_SLACK_S = 300      # a log stamp further ahead than this is garbage and must not mask a dead job


COMPLETION_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}) (?:APPLY done |SCRATCH APPLY done |SWEEP APPLY done |Cleanup: \d+ targets)')
LOG_LINE_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}) (.*)')
# Lines in the log that are NOT the running job making progress: this check's own SELFCHECK lines, and the
# line an overlapping launchd run (every 10 min) writes after it loses the cleanup.lock flock.
NOT_PROGRESS_RE = re.compile(r'^(?:SELFCHECK\b|Cleanup already running)')


def last_progress_from_log(lines, now=None):
    """Epoch of the newest timestamped log line written by the cleanup job itself, None if there is none.

    Skips SELFCHECK and 'Cleanup already running' lines, unparseable stamps and stamps more than
    FUTURE_SLACK_S in the future (all of which could otherwise hide a dead or hung job)."""
    now = time.time() if now is None else now
    for line in reversed(lines):
        m = LOG_LINE_RE.match(line)
        if not m or NOT_PROGRESS_RE.match(m.group(2)):
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), '%Y-%m-%dT%H:%M:%S'))
        except (ValueError, OverflowError):
            continue
        if ts > now + FUTURE_SLACK_S:
            continue
        return ts
    return None


def disk_band(used):
    """Band index for a used fraction: -1 below the page line, else 0 for 92-94 %, 1 for 95-97 %, 2 for 98-100 %."""
    pct = int(used * 100 + 1e-9)
    return -1 if pct < SELFCHECK_USED_PCT else (pct - SELFCHECK_USED_PCT) // DISK_BAND_STEP_PCT


def disk_page_due(used, sent, now):
    """True when the disk problem should page: first time, usage rose a band since the last page, or the
    same band was last paged DISK_REPAGE_S ago. `sent` is the self-check state dict (read-only here)."""
    band = disk_band(used)
    if band < 0:
        return False
    last_band = sent.get('disk_band')
    if isinstance(last_band, int) and band > last_band:  # no recorded band (pre-2026-11-24 state): 6 h rule only
        return True
    return now - sent.get('disk', 0) >= DISK_REPAGE_S


def last_completion_from_log(lines):
    """Epoch of the newest phase-completion line, None if no such line, 'parse-error' if one is unparseable."""
    for line in reversed(lines):
        m = COMPLETION_RE.match(line)
        if m:
            try:
                return time.mktime(time.strptime(m.group(1), '%Y-%m-%dT%H:%M:%S'))
            except (ValueError, OverflowError):
                return 'parse-error'
        elif re.search(r' (APPLY done|Cleanup: )', line):
            return 'parse-error'
    return None


def log_tail(n=20000):
    try:
        with open(LOG, 'rb') as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 4 * 2**20))
            return f.read().decode('utf-8', 'replace').splitlines()[-n:]
    except OSError:
        return []


def self_check(status=None, lines=None, now=None, used=None, dry_run=False):
    """Evaluate the cleaner's health and page PM for each due problem. Returns the problems dict.

    now/used are injectable for tests. dry_run=True posts nothing, writes no state and no log line, and
    prints what it would page (the `--self-check --no-post` mode)."""
    if status is None:
        try:
            status = json.load(open(STATUS))
        except (OSError, ValueError):
            status = {}
    now = time.time() if now is None else now
    problems = {}
    lines = log_tail() if lines is None else lines
    last = last_completion_from_log(lines)
    if last == 'parse-error':
        problems['parse'] = "self-check parse error: cannot read the last completion timestamp in the log"
    else:
        # newest sign of life: a completed phase, any line the job itself logged (per-entry progress), or the status file
        last = max(last or 0, last_progress_from_log(lines, now) or 0, status.get('finished_at') or 0)
        if not last:
            problems['parse'] = "self-check parse error: no completion line in the log and no status file"
        elif now - last > STALE_S:
            problems['stale'] = (f"no cleanup progress (no log line, no completed phase) for {(now-last)/60:.0f} min, last at "
                                 f"{time.strftime('%H:%M', time.localtime(last))}; job dead or hung (launchd com.heydonna.worktree-lru)")
    if status.get('errors'):
        problems['errors'] = f"last run logged {len(status['errors'])} error(s): {status['errors'][0]}"
    left = status.get('leftover_idle_bytes', 0)
    if left > LEFTOVER_MAX:
        problems['leftover'] = f"{left/2**30:.1f} GiB of clean+pushed /tmp worktrees idle >1h survived the run"
    if used is None:
        u = shutil.disk_usage('/')
        used, free_gib = 1 - u.free / u.total, u.free / 2**30
    else:
        free_gib = None
    band = disk_band(used)
    if band >= 0:
        problems['disk'] = (f"/ is {used*100:.0f}% used" + (f" ({free_gib:.0f} GiB free)" if free_gib is not None else "")
                            + f"; paged at most once per {DISK_REPAGE_S // 3600} h per band (92-94, 95-97, 98+ %)")
    try:
        sent = json.load(open(SELFCHECK_STATE))
    except (OSError, ValueError):
        sent = {}
    due = {k: v for k, v in problems.items()
           if (disk_page_due(used, sent, now) if k == 'disk' else now - sent.get(k, 0) >= SELFCHECK_EVERY_S)}
    if dry_run:
        print(f"SELFCHECK dry-run (no Slack post, no state/log write): problems={sorted(problems)} would_page={sorted(due)} "
              f"last_activity={time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(last)) if isinstance(last, (int, float)) and last else None} "
              f"disk_used_pct={used*100:.1f} disk_band={band}")
        for k, v in sorted(problems.items()):
            print(f"  {'PAGE' if k in due else 'quiet'} {k}: {v}")
        return problems
    log(f"SELFCHECK problems={sorted(problems)} paging={sorted(due)}", echo=False)
    if not due:
        return problems
    msg = (":rotating_light: worktree-lru self-check (PM to handle): " + "; ".join(due.values())
           + ". Log: ~/.claude/logs/worktree-lru.log")
    r = subprocess.run([SLACK, "-c", ALERT_CHANNEL, msg], capture_output=True, text=True, errors="replace",
                       env={**os.environ, "SLACK_SEND_AS": "alerts"})
    if r.returncode == 0:
        sent.update({k: now for k in due})
        if 'disk' in due:
            sent['disk_band'] = band
        os.makedirs(os.path.dirname(SELFCHECK_STATE), exist_ok=True)
        with open(SELFCHECK_STATE, 'w') as f:
            json.dump(sent, f)
    else:
        log(f"SELFCHECK slack-send rc={r.returncode} {r.stderr.strip()[:120]}", echo=False)
    return problems


def run(apply, repos, free_target=TARGET_FREE, min_age=None, do_alert=True, scan_global=True, do_sweep=True):
    global MIN_AGE_S
    if min_age is not None:
        MIN_AGE_S = min_age
    now = time.time()
    found, mains = discover(repos, scan_global)
    cwds = cwd_paths()
    opens = open_file_paths()
    argv_text = process_refs_text()
    pane_paths = tmux_worktree_paths()
    live_ids = live_session_ids(cwds, opens)
    elig, skipped = [], {}
    for p, (repo, reg) in found.items():
        if under_live_session(p, live_ids):
            ok, why, lu = False, 'live-session-scratchpad', 0
        else:
            ok, why, lu = check(p, mains, list(cwds) + list(opens), now, argv_text=argv_text, pane_paths=pane_paths)
        if ok:
            elig.append((lu, p, repo, reg))
        else:
            skipped[why.split("(")[0]] = skipped.get(why.split("(")[0], 0) + 1
            log(f"SKIP {p} reason={why}", echo=False)
            note_skip(p, why)
    elig.sort()
    mode = "APPLY" if apply else "DRY-RUN"
    log(f"{mode} discovered={len(found)} eligible={len(elig)} skipped={skipped} free={free_frac()*100:.1f}% target={free_target*100:.0f}%")
    freed_total, moved_total, deleted = 0, 0, []
    sim_free = shutil.disk_usage("/").free
    total = shutil.disk_usage("/").total
    for lu, p, repo, reg in elig:
        cur = free_frac() if apply else sim_free / total
        # Idle (>=24h), clean+pushed tmp worktrees are always aged out; the target only gates non-tmp (Trash) targets.
        if cur >= free_target and not tmp_worktree_path(p):
            continue
        size = du_bytes(p)
        age_h = (now - lu) / 3600
        if apply:
            c2, o2 = cwd_paths(), open_file_paths()
            if not check(p, mains, list(c2) + list(o2), time.time(), lu,
                         process_refs_text(), tmux_worktree_paths())[0]:  # re-validate right before delete
                log(f"SKIP {p} reason=revalidation-failed")
                continue
            ok = remove(p, repo, reg)
            log(f"DELETE {p} size={size/2**20:.0f}MiB idle={age_h:.1f}h ok={ok}")
            if ok:
                if tmp_worktree_path(p):
                    freed_total += size; note_reclaimed('tmp-worktrees', size)
                elif not os.path.lexists(p):
                    freed_total += size; note_reclaimed('worktrees', size)
                else:
                    moved_total += size
                deleted.append(p)
        else:
            sim_free += size
            freed_total += size; deleted.append(p)
            log(f"WOULD-DELETE {p} size={size/2**20:.0f}MiB idle={age_h:.1f}h")
    REPORT['leftover_idle_bytes'] = sum(du_bytes(p) for _, p, _, _ in elig if os.path.lexists(p)) if apply else 0
    if apply:
        for r in set(list(mains) + list(repos)):
            if os.path.isdir(r):
                git(r, "worktree", "prune")
    log(f"{mode} done {'freed' if apply else 'would free/move'} {freed_total/2**30:.2f} GiB across {len(deleted)} worktrees; moved to Trash {moved_total/2**30:.2f} GiB; free now {free_frac()*100:.1f}%")
    if scan_global and do_sweep:
        try:
            sweep(apply, free_target=free_target)
        except Exception as e:  # the sweep must never break phase 1 or alerting
            log(f"SWEEP ERROR {type(e).__name__}: {e}")
    if do_alert:
        alert_if_needed(apply)
    return deleted


# ---------------------------------------------------------------- phase 2 sweep
def live_session_ids(cwds=(), opens=()):
    """8-char ids of running Claude sessions (alive pid), sessions with a transcript touched < 3h,
    and any session whose tmp dir holds a process cwd or open file."""
    ids = set()
    for pth in list(cwds) + list(opens):
        m = re.match(r"/private/tmp/claude-501/[^/]+/([0-9a-f]{8})-[0-9a-f-]{27}(/|$)", pth)
        if m:
            ids.add(m.group(1))
    for f in glob.glob(os.path.join(SESSIONS_DIR, "*.json")):
        try:
            d = json.load(open(f))
            os.kill(int(d["pid"]), 0)
            ids.add(str(d["sessionId"])[:8])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    now = time.time()
    for f in glob.glob(os.path.join(PROJ_TRANSCRIPTS, "*", "*.jsonl")):
        try:
            if now - os.stat(f).st_mtime < 3 * 3600:
                ids.add(os.path.basename(f)[:8])
        except OSError:
            pass
    return ids


def open_file_paths():
    """Every path any process has open. An unavailable lsof result is not proof of safety."""
    r = subprocess.run(['lsof', '-w', '-Fn'], capture_output=True, text=True, errors="replace", timeout=180)
    if r.returncode:
        raise RuntimeError('Cannot establish process open-file protections')
    return {line[1:] for line in r.stdout.splitlines() if line.startswith('n/')}


def under_live_session(path, live_ids):
    m = re.match(r"/private/tmp/claude-501/[^/]+/([0-9a-f]{8})-[0-9a-f-]{27}(/|$)", path)
    return m.group(1) in live_ids if m else False


def tree_scan(path, cutoff):
    """Walk once. Returns (recent, size_bytes). recent=True as soon as any entry mtime > cutoff (early exit)."""
    size = 0
    stack = [path]
    try:
        if os.lstat(path).st_mtime > cutoff:
            return True, 0
    except OSError:
        return True, 0
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            return True, size  # An unreadable subtree cannot be proven safe to move.
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_mtime > cutoff:
                    return True, size
                size += st.st_blocks * 512
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
    return False, size


def committed_copy(fpath):
    """2026-11-02: True when fpath is a regular file byte-identical to a blob already in MAIN_REPO (e.g. the
    public website/leaderboard/downloads/rt-v1-*.json). Such a copy is not unique RT-bench data, so it no longer
    pins 1 GiB website/repo copies in /tmp forever. Unknown/unhashable files stay protected."""
    # Directories (e.g. leaderboard/downloads/<model>/rt_dean/) qualify only when EVERY file inside is a committed blob.
    try:
        if os.path.islink(fpath):
            return False
        if os.path.isdir(fpath):
            files = []
            for r_, ds, fs in os.walk(fpath):
                for n in fs:
                    p_ = os.path.join(r_, n)
                    if os.path.islink(p_) or not os.path.isfile(p_):
                        return False
                    files.append(p_)
            if not files or len(files) > 5000:
                return False
        elif os.path.isfile(fpath):
            files = [fpath]
        else:
            return False
        r = subprocess.run(['git', 'hash-object', '--stdin-paths'], input='\n'.join(files) + '\n',
                           capture_output=True, text=True, timeout=300)
        shas = r.stdout.split()
        if r.returncode or len(shas) != len(files):
            return False
        b = subprocess.run(['git', '-C', MAIN_REPO, 'cat-file', '--batch-check'], input='\n'.join(shas) + '\n',
                           capture_output=True, text=True, timeout=300, env={**os.environ, 'GIT_NO_LAZY_FETCH': '1'})
        return b.returncode == 0 and 'missing' not in b.stdout and b.stdout.count(' blob ') == len(shas)
    except (OSError, subprocess.TimeoutExpired):
        return False


def guard_scan(path, maxdepth=4, own_git=False):
    """Return (reason_or_None, nested_repo_dirs). Walks depth<=maxdepth, pruning heavy dirs.
    own_git=True (unlinked-clone cleanup): path IS the repo/worktree, so its own root .git entry is not 'nested'."""
    nested = []
    base = path.count(os.sep)
    for root, dirs, files in os.walk(path):
        depth = root.count(os.sep) - base
        names = list(dirs) + list(files)
        for n in names:
            if SWEEP_PMOPS.match(n):
                return f"contains-pm-ops-db:{n}", nested
            if SWEEP_RT.search(n) and not committed_copy(os.path.join(root, n)):
                return f"contains-RT-bench:{n}", nested
        if ".git" in names and not (own_git and root == path):
            nested.append(root)
            if ".git" in files:  # worktree/submodule pointer file, not ours to judge
                return f"nested-worktree-file:{root}", nested
        elif {"HEAD", "objects", "refs"} <= set(names):  # bare repo layout
            nested.append(root)
        dirs[:] = [d for d in dirs if d not in SWEEP_WALK_PRUNE and d != ".git" and depth < maxdepth]
    return None, nested


def clone_state(path):
    """None if a valid, clean, fully pushed clone with no stash; else a reason string."""
    r = subprocess.run(["git", "--no-optional-locks", "-C", path, "rev-parse", "--git-dir"], capture_output=True, text=True, errors="replace", timeout=60)
    if r.returncode != 0:
        return "git-invalid(hollow/corrupt .git)"
    r = subprocess.run(["git", "--no-optional-locks", "-C", path, "status", "--porcelain"], capture_output=True, text=True, errors="replace", timeout=120)
    if r.returncode != 0:
        return "status-failed"
    if r.stdout.strip():
        return "dirty"
    rc, out = git(path, "stash", "list")
    if rc != 0 or out.strip():
        return "has-stash"
    rc, out = git(path, "rev-list", "-n1", "--branches", "HEAD", "--not", "--remotes")
    if rc != 0:
        return "revlist-failed"
    rc2, rb = git(path, "branch", "-r", "--contains", "HEAD")
    if not out.strip() and rc2 == 0 and rb.strip():
        return None
    # 2026-10-27: fall back to GitHub truth (branch tips + HEAD present in MAIN_REPO and reachable from origin or refs/pull)
    rc, tips = git(path, "for-each-ref", "--format=%(objectname)", "refs/heads")
    rc3, head = git(path, "rev-parse", "HEAD")
    shas = set(tips.split()) | ({head.strip()} if rc3 == 0 else set())
    if rc == 0 and shas and tips_pushed(sorted(shas), path):
        return None
    return "unpushed-commits" if out.strip() else "HEAD-not-in-remote-branch"



MAIN_REPO = os.path.join(PROJECTS, "heydonna-app")


def bare_state(path):
    """Bare repos (ci-repair *.git etc.) have no remotes, so verify every ref tip against the main
    repo's remote-tracking refs. None if all tips are present and pushed; else a reason."""
    r = subprocess.run(["git", "--git-dir=" + path, "for-each-ref", "--format=%(objectname)"], capture_output=True, text=True, errors="replace", timeout=60)
    if r.returncode != 0:
        return "bare-git-invalid"
    shas = set(r.stdout.split())
    r = subprocess.run(["git", "--git-dir=" + path, "rev-parse", "--verify", "-q", "HEAD"], capture_output=True, text=True, errors="replace", timeout=60)
    if r.returncode == 0:
        shas.add(r.stdout.strip())
    for sha in shas:
        rc, _ = git(MAIN_REPO, "cat-file", "-e", sha + "^{commit}")
        if rc != 0:
            return f"bare-ref-not-in-main-repo:{sha[:8]}"
        rc, out = git(MAIN_REPO, "rev-list", "-n1", sha, "--not", "--remotes")
        if rc != 0 or out.strip():
            return f"bare-ref-unpushed:{sha[:8]}"
    return None


def sweep_candidates(globs, root, uid):
    """Depth-limited candidate dirs (real, non-symlink, owned by us, under root), OLDEST top-level mtime first.
    2026-11-23: the order is only a schedule, never eligibility. It was alphabetical, and with ~3000 candidates at ~1 s per tree walk
    the 15-minute deadline always expired inside the s-* names, so the aged tail (qa-*, sindhu-*, ...) was never evaluated."""
    seen, out = set(), []
    for g in globs:
        for c in glob.glob(g):
            try:
                st = os.lstat(c)
            except OSError:
                continue
            if c in seen or os.path.islink(c) or not os.path.isdir(c) or st.st_uid != uid:
                continue
            seen.add(c)
            name = os.path.basename(c)
            # evidence/repro-/diag stay protected; a qa<digits> name is no longer excluded (SWEEP_QA_NAME: sweep_check adds its open-link veto)
            if SWEEP_SKIP_NAMES.match(name) or SWEEP_KEEP_NAMES_NOQA.search(name) or rp(c) != c:
                continue
            # claude-501/<project> container dirs (leading '-') are not candidates themselves
            if os.path.dirname(c) == os.path.join(root, "claude-501") and name.startswith("-"):
                continue
            if not (c + os.sep).startswith(root + os.sep) or len(c.split(os.sep)) < 4:
                continue
            if os.path.isfile(os.path.join(c, ".git")):  # registered worktrees belong to phase 1
                continue
            out.append((st.st_mtime, c))
    out.sort()
    return [c for _, c in out]


LANE_DIR_NAME = re.compile(r'^(?:lane|plan|qa|proxy|wt|mop)-')  # 2026-11-30 (Rajiv C0ALZJHGE49 ts 1796056639.061799): lane clone / QA output families


def lane_name_live(name, ps_text=None):
    """A proxy lane still running under this dir's name (ps names it: --name plan-15035c, a path ending in it) keeps the dir.
    An unreadable ps result is not proof of safety."""
    try:
        text = process_refs_text() if ps_text is None else ps_text
    except (OSError, subprocess.SubprocessError):
        return True
    return re.search(r'(?<![A-Za-z0-9_.-])' + re.escape(name) + r'(?![A-Za-z0-9_.-])', text) is not None


def qa_name_link(path):
    """('open'|'unavailable'|'closed'|'none', refs) for a NON-git qa dir: the PR/issue numbers named in the directory (date stamps
    stripped) in GH_REPO. There is no repo to read, so the name is the only link; a failed lookup is 'unavailable' and keeps the dir."""
    refs, err = [], None
    for n in sorted({int(x) for x in LINK_NUMBER.findall(LINK_DATE.sub(' ', os.path.basename(path)))}):
        k, s = gh_item_state(n)
        if k == 'UNAVAILABLE':
            err = err or s
        elif k != 'NONE':
            refs.append(f'{k}#{n}:{s}')
            if s == 'OPEN':
                return 'open', refs
    return ('unavailable' if err else ('closed' if refs else 'none')), refs


def sweep_check(path, cwds, opens, live_ids, now, min_age=None, min_bytes=None, root=None):
    """Return (eligible, reason, size_bytes, kind)."""
    root = SWEEP_ROOT if root is None else root
    min_age = SWEEP_MIN_AGE_S if min_age is None else min_age
    min_bytes = SWEEP_NONGIT_MIN_BYTES if min_bytes is None else min_bytes
    if REMOTE_ARTIFACT.fullmatch(os.path.basename(path)):
        return False, "remote-artifact-dedicated-3d-retention", 0, "?"
    if in_use(path, cwds):
        return False, "in-use(cwd)", 0, "?"
    pre = path + os.sep
    if any(o == path or o.startswith(pre) for o in opens):
        return False, "in-use(open-file)", 0, "?"
    if under_live_session(path, live_ids):
        return False, "live-session-scratchpad", 0, "?"
    if live_proxy_reference(path, now):
        return False, "live-proxy-reference", 0, "?"
    if path in process_refs_text():
        return False, "in-use(argv)", 0, "?"
    is_clone = os.path.isdir(os.path.join(path, ".git"))
    # 2026-11-20 (PM, Rajiv): git clones directly under <root>/claude-501 (the proxy-lane sandbox TMPDIR) follow the same clean+pushed
    # rules as /private/tmp children; the per-session dirs claude-501/-*/ and everything nested deeper stay outside the allowlist.
    claude_clone = is_clone and not os.path.islink(os.path.join(path, ".git")) and claude_tmp_child(path, root)
    if is_clone and not tmp_worktree_path(path) and not claude_clone:
        return False, "clone-outside-allowlist", 0, "clone"
    # 2026-11-23: any qa<digits> dir (clone or not, /private/tmp or claude-501) is swept like the rest but also needs the open-link veto below.
    qa_named = bool(SWEEP_QA_NAME.search(os.path.basename(path)))
    if SWEEP_KEEP_NAMES_NOQA.search(os.path.basename(path)):  # defence in depth: revalidation and direct callers skip sweep_candidates' filter
        return False, "evidence-name", 0, "clone" if is_clone else "non-git"
    kind = "clone" if is_clone else "non-git"
    # 2026-10-24: in the aggressive (<40 GiB free) tier clean+pushed clones only need 2h idle; non-git dirs keep 24h.
    eff_age = min(min_age, MIN_AGE_S) if is_clone else min_age  # 2026-10-27: clean+pushed clones age out like worktrees
    recent, size = tree_scan(path, now - eff_age)
    if recent:
        return False, "recent", 0, kind
    # 2026-10-22: small idle non-git dirs are no longer skipped one by one (1079 of them hid ~6 GiB);
    # they are aggregated as kind "small-agg" and deleted together, still subject to every guard below.
    if not is_clone and size < min_bytes:
        # Only direct children of the sweep root aggregate; small dirs inside other sessions' scratchpads stay.
        if "/claude-501/" in path:
            return False, "small", size, kind
        kind = "small-agg"
    why, nested = guard_scan(path)
    if why:
        return False, why, size, kind
    repos = [path] if is_clone else []
    repos += nested
    for rdir in dict.fromkeys(repos):
        bare = not os.path.isdir(os.path.join(rdir, ".git"))
        st = bare_state(rdir) if bare else clone_state(rdir)
        if st:
            return False, (st if rdir == path else f"nested-repo:{st}:{rdir}"), size, kind
    if qa_named:  # a qa<digits> dir is removable only when idle+safe (above) AND not linked to an open issue/PR; a failed lookup keeps it
        if is_clone:
            state, lrefs, detail = lane_link(path, False)
        else:
            (state, lrefs), detail = qa_name_link(path), 'name-lookup-failed'
        if state == 'open':
            return False, f'open-linked:{",".join(lrefs)}', size, kind
        if state == 'unavailable':
            return False, f'link-unresolvable:{detail}', size, kind
    if LANE_DIR_NAME.match(os.path.basename(path)) and lane_name_live(os.path.basename(path)):
        return False, "in-use(proxy-lane-name)", size, kind
    return True, "idle+safe", size, kind


def sweep_flat_files(apply, root, opens, min_age=None):
    """Age out agent temp FILES (logs, json, md, txt ...) directly under the sweep root after 24h.
    DB/sqlite copies and git bundles are protected; open files, symlinks and foreign-owned files are skipped."""
    min_age = SWEEP_MIN_AGE_S if min_age is None else min_age
    cutoff, total, n, kept = time.time() - min_age, 0, 0, 0
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for e in entries:
        try:
            if not e.is_file(follow_symlinks=False):
                continue
            st = e.stat(follow_symlinks=False)
            name = e.name
            if (st.st_mtime >= cutoff or st.st_uid != os.getuid() or e.path in opens or FLAT_KEEP_EXT.search(name)
                    or SWEEP_KEEP_NAMES.search(name) or SWEEP_RT.search(name) or SWEEP_PMOPS.match(name) or name.startswith('.')):
                kept += 1
                continue
            total += st.st_blocks * 512; n += 1
            if apply:
                os.unlink(e.path)
        except OSError:
            continue
    log(f"SWEEP-FILES {'APPLY' if apply else 'DRY-RUN'} {'removed' if apply else 'would remove'} {n} files / {total/2**30:.2f} GiB (kept {kept})")
    if apply:
        note_reclaimed('tmp-files', total)


def sweep(apply, globs=None, root=None, free_target=TARGET_FREE, min_age=None, min_bytes=None, deadline_s=SWEEP_DEADLINE_S):
    globs = SWEEP_GLOBS if globs is None else globs
    root = SWEEP_ROOT if root is None else root
    mode = "APPLY" if apply else "DRY-RUN"
    t0 = time.time()
    du0 = shutil.disk_usage("/")
    sim_free, total = du0.free, du0.total
    cwds, opens = cwd_paths(), open_file_paths()
    sweep_flat_files(apply, root, opens, min_age)
    cands = sweep_candidates(globs, root, os.getuid())
    live_ids = live_session_ids(cwds, opens)
    elig, skipped, skipped_bytes, timed_out, evaluated = [], {}, {}, False, 0
    for c in cands:
        if time.time() - t0 > deadline_s:
            timed_out = True
            break
        evaluated += 1
        ok, why, size, kind = sweep_check(c, cwds, opens, live_ids, time.time(), min_age, min_bytes, root=root)
        if ok:
            try:
                age = max(0.0, time.time() - os.lstat(c).st_mtime)
            except OSError:
                age = 0.0
            elig.append((age, c, size, kind))
        else:
            k = re.split(r"[(:]", why)[0]
            skipped[k] = skipped.get(k, 0) + 1
            skipped_bytes[k] = skipped_bytes.get(k, 0) + size  # measured only: in-use/guard skips return 0 before any walk
            log(f"SWEEP-SKIP {c} reason={why}", echo=False)
            note_skip(c, why)
    elig.sort(key=lambda x: -x[0])  # least recently touched first (LRU)
    log(f"SWEEP {mode} candidates={len(cands)} evaluated={evaluated} eligible={len(elig)} skipped={skipped}{' TIMED-OUT' if timed_out else ''} free={sim_free/total*100:.1f}% target={free_target*100:.0f}%")
    log(f"SWEEP {mode} skipped GiB measured per reason: {json.dumps({k: round(v/2**30, 2) for k, v in sorted(skipped_bytes.items()) if v}, sort_keys=True)}")
    freed, moved, deleted, would = 0, 0, [], []
    for age, c, size, kind in elig:
        cur = free_frac() if apply else sim_free / total
        if cur >= free_target and kind != 'clone':  # 2026-10-27: clean+pushed clones always go
            continue
        if apply:
            cw2, op2 = cwd_paths(), open_file_paths()
            ok, why, size, _k = sweep_check(c, cw2, op2, live_session_ids(cw2, op2), time.time(), min_age, min_bytes, root=root)
            if not ok:
                log(f"SWEEP-SKIP {c} reason=revalidation-failed({why})")
                continue
            gone = remove_sweep(c, root)
            log(f"SWEEP-DELETE {c} kind={kind} size={size/2**20:.0f}MiB dir_age={age/3600:.1f}h ok={gone}")
            if gone:
                freed += size; note_reclaimed(f'sweep:{"small-agg" if kind == "small-agg" else kind}', size)
                deleted.append(c)
        else:
            sim_free += size
            freed += size; deleted.append(c)
            would.append((size, c, kind))
            log(f"SWEEP-WOULD-DELETE {c} kind={kind} size={size/2**20:.0f}MiB dir_age={age/3600:.1f}h")
    if not apply and would:  # 2026-11-23: per-kind counts/GiB and the 20 biggest, for the PM to review before --apply
        by_kind = {}
        for size, _c, kind in would:
            n_, b_ = by_kind.get(kind, (0, 0))
            by_kind[kind] = (n_ + 1, b_ + size)
        log(f"SWEEP DRY-RUN would-remove by kind: {json.dumps({k: [n, round(b/2**30, 2)] for k, (n, b) in sorted(by_kind.items())}, sort_keys=True)}")
        for size, c, kind in sorted(would, reverse=True)[:20]:
            log(f"SWEEP-TOP20 {size/2**30:6.2f} GiB {kind:9s} {c}")
    log(f"SWEEP {mode} done {'freed' if apply else 'would free/move'} {freed/2**30:.2f} GiB across {len(deleted)} dirs; moved to Trash {moved/2**30:.2f} GiB; free now {free_frac()*100:.1f}%")
    return deleted


# --- ledger-copy safety net (2026-10-22) ---
# Cleanup agents left 110 copies of the PM ledger (~355 MB each, 25 GiB) in /tmp, and every .db was protected.
# Narrow, purpose-built exception: validated generated copies are deleted directly (Trash is on the same volume
# and would free nothing). Every other .db stays protected.
LEDGER_COPY_GLOBS = tuple(f'*{k}*{e}' for k in ('ledger', 'pmops', 'pm-ops') for e in ('.db', '.sqlite', '.sqlite3', '.db.bak'))  # 2026-10-22: sqlite/sqlite3/db.bak added
LEDGER_COPY_MIN_AGE_S = 6 * 3600
LEDGER_COPY_MAX_DEPTH = 3
LIVE_LEDGER = os.path.join(HOME, '.claude/projects/-Users-rajiv-Downloads-projects-heydonna-app/state/pm-ops.db')


def ledger_copy_scan_roots(root):
    roots = [root]
    roots += sorted(glob.glob(os.path.join(root, 'claude-501', '*', '*', 'scratchpad')))
    return roots


def purge_ledger_copies(apply, root='/private/tmp', protected_dirs=None, live_ledger=None, opens=None, min_age=None):
    """Delete old, closed, non-live copies of the PM ledger under root (depth<=3, plus session scratchpads)."""
    protected_dirs = [rp(os.path.join(HOME, '.claude'))] if protected_dirs is None else [rp(d) for d in protected_dirs]
    live = rp(LIVE_LEDGER if live_ledger is None else live_ledger)
    min_age = LEDGER_COPY_MIN_AGE_S if min_age is None else min_age
    opens = open_file_paths() if opens is None else opens
    cutoff, uid = time.time() - min_age, os.getuid()
    seen, freed, n = set(), 0, 0
    for base in ledger_copy_scan_roots(root):
        if not os.path.isdir(base):
            continue
        for r_, dirs, files in os.walk(base):
            depth = r_[len(base):].count(os.sep)  # base itself = 0; files in base/a/b are depth 3
            if depth >= LEDGER_COPY_MAX_DEPTH:
                dirs[:] = []
            for name in files:
                if not any(fnmatch.fnmatch(name, g) for g in LEDGER_COPY_GLOBS):
                    continue
                path = os.path.join(r_, name)
                if path in seen:
                    continue
                seen.add(path)
                try:
                    st = os.lstat(path)
                    real = rp(path)
                    if not __import__('stat').S_ISREG(st.st_mode) or st.st_uid != uid:
                        continue  # symlinks / foreign files are never touched
                    if real != path or real == live or any(real == d or real.startswith(d + os.sep) for d in protected_dirs):
                        log(f'LEDGER-COPY-SKIP {path} reason=live-or-protected-path'); continue
                    if st.st_mtime >= cutoff:
                        log(f'LEDGER-COPY-SKIP {path} reason=fresh', echo=False); continue
                    group = [path] + [path + s for s in ('-wal', '-shm') if os.path.lexists(path + s)]
                    if any(g in opens for g in group):
                        log(f'LEDGER-COPY-SKIP {path} reason=open'); continue
                    if any(os.path.islink(g) or not os.path.isfile(g) for g in group):
                        continue
                    size = sum(os.lstat(g).st_blocks * 512 for g in group)
                    log(f'{"LEDGER-COPY-DELETE" if apply else "LEDGER-COPY-WOULD-DELETE"} {path} files={len(group)} size={size/2**20:.0f}MiB age={(time.time()-st.st_mtime)/3600:.1f}h')
                    if apply:
                        for g in group:
                            os.unlink(g)
                        note_reclaimed('ledger-copies', size)
                    freed += size; n += 1
                except OSError as exc:
                    log(f'LEDGER-COPY-SKIP {path} reason=error:{exc}')
    log(f'LEDGER-COPIES {"APPLY freed" if apply else "DRY-RUN would free"} {freed} bytes ({freed/2**30:.2f} GiB) across {n} copies')
    return freed, n


def self_test_ledger_copies():
    d = rp(tempfile.mkdtemp(prefix='wtlru-ledger-'))
    try:
        sub = os.path.join(d, 'a', 'b'); os.makedirs(sub)
        deep = os.path.join(d, 'a', 'b', 'c', 'e'); os.makedirs(deep)
        old = time.time() - 12 * 3600
        def mk(path, age=old, mb=1):
            with open(path, 'wb') as f: f.write(b'\0' * mb * 1024 * 1024)
            os.utime(path, (age, age))
            return path
        live = mk(os.path.join(d, 'live-pm-ops.db'))              # named like a copy, but IS the live ledger
        prot = os.path.join(d, 'home'); os.makedirs(prot)
        under_home = mk(os.path.join(prot, 'x-ledger.db'))        # under a protected (~/.claude-like) dir
        fresh = mk(os.path.join(d, 'fresh-ledger.db'), age=time.time() - 60)
        opened = mk(os.path.join(d, 'open-pmops.db'))
        stale = mk(os.path.join(sub, 'old-ledger.db'))            # depth 3: deleted
        mk(stale + '-wal'); mk(stale + '-shm')
        stale2 = mk(os.path.join(d, 'old-pm-ops-copy.db'))
        ext = [mk(os.path.join(d, n), mb=1) for n in ('x-ledger.sqlite', 'x-pmops.sqlite3', 'x-pm-ops.db.bak')]  # extended extensions: deleted
        ext_keep = [mk(os.path.join(d, n)) for n in ('plain.sqlite', 'plain.db.bak')]  # no ledger/pmops name: kept
        fresh_ext = mk(os.path.join(d, 'fresh-ledger.sqlite'), age=time.time() - 60)  # fresh: kept
        other_db = mk(os.path.join(d, 'other.db'))                # unrelated .db stays protected
        too_deep = mk(os.path.join(deep, 'deep-ledger.db'))       # beyond depth 3
        link = os.path.join(d, 'link-ledger.db'); os.symlink(live, link)
        holder = subprocess.Popen(['sleep', '60'], stdin=open(opened, 'rb')); time.sleep(0.5)
        try:
            opens = open_file_paths()
            assert opened in opens, 'lsof did not report the open file'
            kw = dict(root=d, protected_dirs=[prot], live_ledger=live, opens=opens)
            freed, n = purge_ledger_copies(False, **kw)
            assert n == 5 and os.path.exists(stale) and os.path.exists(stale2), (freed, n)
            freed, n = purge_ledger_copies(True, **kw)
            assert n == 5 and freed >= 7 * 1024 * 1024, (freed, n)
            for gone in (stale, stale + '-wal', stale + '-shm', stale2, *ext):
                assert not os.path.lexists(gone), gone
            for kept in (live, under_home, fresh, opened, other_db, too_deep, link, fresh_ext, *ext_keep):
                assert os.path.lexists(kept), f'wrongly removed {kept}'
        finally:
            holder.kill()
        print('SELF-TEST ledger-copies PASS (live refused, protected dir refused, open refused, fresh refused, old+wal/shm deleted, other .db kept)')
    finally:
        shutil.rmtree(d, ignore_errors=True)


def self_test_self_check():
    real = ["2026-10-27T19:53:23 APPLY done freed 68.84 GiB across 89 worktrees; moved to Trash 0.00 GiB; free now 17.2%",
            "2026-10-27T19:53:54 SWEEP APPLY done freed 0.00 GiB across 0 dirs; moved to Trash 0.00 GiB; free now 17.1%",
            "2026-10-27T20:03:21 SCRATCH APPLY done freed 0.00 GiB across 0 repos; live_sessions_skipped=15 kept=2 free now 16.9%",
            "2026-10-27T20:10:23 Cleanup: 0 targets; 0.00 GiB deleted directly",
            "2026-10-27T20:14:42 SELFCHECK problems=['stale'] paging=['stale']"]
    want = time.mktime(time.strptime('2026-10-27T20:10:23', '%Y-%m-%dT%H:%M:%S'))
    assert last_completion_from_log(real) == want, last_completion_from_log(real)
    assert last_completion_from_log(real[:3]) == time.mktime(time.strptime('2026-10-27T20:03:21', '%Y-%m-%dT%H:%M:%S'))
    assert last_completion_from_log(["garbage APPLY done freed 1 GiB"]) == 'parse-error'
    assert last_completion_from_log(["2026-10-27T20:14:42 SELFCHECK x"]) is None
    global SLACK
    saved, SLACK = SLACK, '/usr/bin/false'  # never post from the test
    try:
        assert 'stale' not in self_check({}, real) or time.time() - want > STALE_S
        assert 'parse' in self_check({}, ["bad APPLY done"]) and 'stale' not in self_check({}, ["bad APPLY done"])
        assert 'parse' in self_check({}, [])
        assert 'stale' not in self_check({'finished_at': time.time()}, [])
        assert 'stale' in self_check({'finished_at': time.time() - 3600}, [])
    finally:
        SLACK = saved
    print('self-check tests OK')


def self_test_proxy_liveness():
    """Manifest-less run dirs: live (tmux window or process) keeps its scope, dead is ignored, unknown fails closed."""
    global process_refs_text, tmux_window_names, LOG
    saved = process_refs_text, tmux_window_names, LOG
    state = rp(tempfile.mkdtemp(prefix='wtlru-live-'))
    LOG = os.path.join(state, 'test.log')  # the SKIP lines these cases provoke are not run history
    prev_env = os.environ.get('PROXY_AGENT_RUN_STATE_DIR')
    os.environ['PROXY_AGENT_RUN_STATE_DIR'] = state
    import uuid
    tag = uuid.uuid4().hex[:12]  # random per run: the transcript scan must not find these paths in any recorded text
    cand, other = f'/private/tmp/wtlru-live-{tag}-cand', f'/private/tmp/wtlru-live-{tag}-other'
    later = time.time() + 3600  # run dirs cannot be back-dated (birth time), so age the clock instead: past PROXY_RUN_MANIFEST_GRACE_S

    def mk(name, cwd=None, launch=True):
        d = Path(state) / name
        (d / 'active').mkdir(parents=True)
        (d / 'active' / 'token').write_text('t')
        if launch:
            (d / 'active' / 'launch.json').write_text(json.dumps({'name': name, 'cwd': cwd}))

    def drop(name):
        shutil.rmtree(Path(state) / name)

    def probe(windows=(), ps='', ps_error=False, tmux_error=False):
        def fake_tmux(max_age_s=30):
            if tmux_error:
                raise OSError('tmux unavailable')
            return set(windows)
        def fake_ps():
            if ps_error:
                raise subprocess.SubprocessError('ps failed')
            return ps
        globals()['tmux_window_names'], globals()['process_refs_text'] = fake_tmux, fake_ps
        _PS_CACHE['at'] = 0.0  # recent_process_refs_text must re-read the fake

    def ref(path=cand):
        _GRACE_LOGGED.clear()
        return live_proxy_reference(path, later)

    try:
        # dead: no pane, no process (another run's name in ps is only a prefix of ours and must not count)
        mk('proxy-t-1', other)
        probe(ps='claude --name proxy-t-10 --model x')
        assert ref() is False, 'dead manifest-less run must not veto'
        drop('proxy-t-1')
        # live via tmux window: its launch scope decides
        mk('proxy-t-2', other)
        probe(windows={'px-t-2'})
        assert ref() is False, 'live run scoped elsewhere must not veto this candidate'
        drop('proxy-t-2')
        mk('proxy-t-3', cand + '/sub')
        probe(windows={'px-t-3'})
        assert ref() is True, 'live run whose launch cwd is inside the candidate must veto'
        drop('proxy-t-3')
        # live via a process argv
        mk('proxy-t-4', cand)
        probe(ps='/bin/bash -c PROXY_AGENT_NAME=proxy-t-4 proxy-agent.sh')
        assert ref() is True, 'process-live run scoped to the candidate must veto'
        drop('proxy-t-4')
        # live but no launch record: scope unknown, keep the candidate
        mk('proxy-t-5', launch=False)
        probe(windows={'px-t-5'})
        assert ref() is True, 'live run without launch record must veto'
        drop('proxy-t-5')
        # live with a corrupt launch record: fail closed
        mk('proxy-t-6', None)
        probe(windows={'px-t-6'})
        assert ref() is True, 'live run with unreadable scope must fail closed'
        drop('proxy-t-6')
        # unknown: tmux or ps cannot be read -> fail closed even for a run that would be dead
        mk('proxy-t-7', other)
        probe(tmux_error=True)
        assert ref() is True, 'tmux failure must fail closed'
        probe(ps_error=True)
        assert ref() is True, 'ps failure must fail closed'
        probe()
        assert ref() is False, 'once readable and nothing lives, the run is dead'
        drop('proxy-t-7')
        # a run WITH a manifest is unchanged: cwd decides
        mk('proxy-t-8', other)
        (Path(state) / 'proxy-t-8' / 'manifest.json').write_text(json.dumps({'cwd': cand}))
        probe()
        assert ref() is True, 'manifested run scoped to the candidate must veto'
        print('SELF-TEST proxy-liveness PASS (dead ignored, live tmux/process scoped by launch cwd, no/invalid launch record kept, tmux/ps failure fail-closed, manifest path unchanged)')
    finally:
        process_refs_text, tmux_window_names, LOG = saved
        _PS_CACHE['at'] = 0.0
        if prev_env is None:
            os.environ.pop('PROXY_AGENT_RUN_STATE_DIR', None)
        else:
            os.environ['PROXY_AGENT_RUN_STATE_DIR'] = prev_env
        shutil.rmtree(state, ignore_errors=True)


def self_test():
    global LOG, PROJECTS
    tmp = rp(tempfile.mkdtemp(prefix="wtlru-test-", dir="/private/tmp"))  # allowed root: worktrees must be direct /private/tmp children
    LOG = os.path.join(tmp, "test.log")
    # Fixture isolation: proxy run-state must not see this host's real runs.
    os.environ["PROXY_AGENT_RUN_STATE_DIR"] = os.path.join(tmp, "proxy-state"); os.makedirs(os.environ["PROXY_AGENT_RUN_STATE_DIR"])
    wt_dirs = []
    def sh(*a, cwd=None):
        subprocess.run(a, cwd=cwd, check=True, capture_output=True)
    remote = os.path.join(tmp, "remote.git"); sh("git", "init", "--bare", "-b", "main", remote)
    # The fixture repo lives where known_repos() looks (PROJECTS/heydonna-app), so remove() recognizes it as the registered worktrees' owner.
    PROJECTS = os.path.join(tmp, "projects"); os.makedirs(PROJECTS)
    repo = os.path.join(PROJECTS, "heydonna-app"); sh("git", "clone", remote, repo)
    env = ["-c", "user.email=t@t", "-c", "user.name=t"]
    open(os.path.join(repo, "a"), "w").write("1")
    sh("git", "add", "a", cwd=repo); sh("git", *env, "commit", "-m", "init", cwd=repo); sh("git", "push", "origin", "main", cwd=repo)
    names = {}
    for n in ("clean", "dirty", "unpushed", "inuse", "recent"):
        p = f"{tmp}-wt-{n}"  # sibling of tmp: a direct child of /private/tmp
        wt_dirs.append(p)
        sh("git", "worktree", "add", "-b", f"b-{n}", p, cwd=repo)
        names[n] = rp(p)
    open(os.path.join(names["dirty"], "x"), "w").write("x")
    open(os.path.join(names["unpushed"], "u"), "w").write("u")
    sh("git", "add", "u", cwd=names["unpushed"]); sh("git", *env, "commit", "-m", "u", cwd=names["unpushed"])
    old = time.time() - 30 * 3600
    def age(p):
        for q in (p, os.path.join(p, ".git")):
            os.utime(q, (old, old))
        for r_, ds, fs in os.walk(p):  # remove() re-scans the whole tree (tree_scan); checked-out files must be old too
            for x in ds + fs:
                os.utime(os.path.join(r_, x), (old, old), follow_symlinks=False)
        gd = open(os.path.join(p, ".git")).read().split(":", 1)[1].strip()
        for n in ("HEAD", "index"):
            if os.path.exists(os.path.join(gd, n)):
                os.utime(os.path.join(gd, n), (old, old))
    for n in ("clean", "dirty", "unpushed", "inuse"):
        age(names[n])
    # git status ops may touch index; re-age after checks is unnecessary since we age last
    holder = subprocess.Popen(["sleep", "900"], cwd=names["inuse"])
    time.sleep(0.5)
    try:
        found, mains = discover([rp(repo)], False)
        cwds = cwd_paths()
        res = {n: check(names[n], mains, cwds, time.time())[:2] for n in names}
        exp = {"clean": True, "dirty": False, "unpushed": False, "inuse": False, "recent": False}
        for n, e in exp.items():
            assert res[n][0] == e, f"{n}: expected {e}, got {res[n]}"
        assert unsafe(rp(repo), mains) and unsafe("/", mains) and unsafe(HOME, mains) and unsafe("", mains)
        deleted = run(True, [rp(repo)], free_target=2.0, do_alert=False, scan_global=False)
        assert deleted == [names["clean"]], deleted
        assert not os.path.exists(names["clean"])
        for n in ("dirty", "unpushed", "inuse", "recent"):
            assert os.path.exists(names[n]), n
        # ---- phase 2 sweep ----
        sw = os.path.join(tmp, "sw"); os.makedirs(sw)
        swc = os.path.join(tmp, CLAUDE_TMP_NAME); os.makedirs(swc)  # clones are only swept as direct children of <root>/claude-501
        def mk_clone(n):
            d = os.path.join(swc, n); sh("git", "clone", remote, d); return d
        def big(d, name="blob.bin", mb=2):
            open(os.path.join(d, name), "wb").write(b"\0" * mb * 1024 * 1024)
        cases = {}
        cases["clone-clean"] = mk_clone("clone-clean")
        cases["clone-dirty"] = mk_clone("clone-dirty"); open(os.path.join(cases["clone-dirty"], "x"), "w").write("x")
        d = cases["clone-unpushed"] = mk_clone("clone-unpushed")
        open(os.path.join(d, "u"), "w").write("u"); sh("git", "add", "u", cwd=d); sh("git", *env, "commit", "-m", "u", cwd=d)
        d = cases["clone-hollow"] = mk_clone("clone-hollow"); os.remove(os.path.join(d, ".git", "HEAD"))
        d = cases["clone-stash"] = mk_clone("clone-stash")
        open(os.path.join(d, "a"), "w").write("changed"); sh("git", *env, "stash", cwd=d)
        for n in ("ng-big", "ng-small", "ng-pmops", "ng-rt", "ng-inuse", "ng-recent", "ng-nested-dirty", "ng-nested-clean", "ng-evidence", "ng-bare"):
            cases[n] = os.path.join(sw, n); os.makedirs(cases[n])
        big(cases["ng-big"]); big(cases["ng-recent"]); big(cases["ng-inuse"])
        open(os.path.join(cases["ng-small"], "f"), "w").write("tiny")
        big(cases["ng-pmops"], "pm-ops.db"); big(cases["ng-rt"], "rt_rizzo.output.txt")
        nd = os.path.join(cases["ng-nested-dirty"], "repo"); sh("git", "clone", remote, nd); open(os.path.join(nd, "x"), "w").write("x"); big(cases["ng-nested-dirty"])
        nc = os.path.join(cases["ng-nested-clean"], "repo"); sh("git", "clone", remote, nc); big(cases["ng-nested-clean"])
        big(cases["ng-evidence"])
        sh("git", "clone", "--bare", remote, os.path.join(cases["ng-bare"], "r.git")); big(cases["ng-bare"])
        old3 = time.time() - 3 * 86400
        for n, d in cases.items():
            if n == "ng-recent":
                continue
            for r_, ds, fs in os.walk(d):
                for x in ds + fs:
                    try: os.utime(os.path.join(r_, x), (old3, old3), follow_symlinks=False)
                    except OSError: pass
            os.utime(d, (old3, old3))
        holder2 = subprocess.Popen(["sleep", "900"], cwd=cases["ng-inuse"]); time.sleep(0.5)
        try:
            dry = sweep(False, [sw + "/*", swc + "/*"], root=tmp, free_target=2.0, min_bytes=1024 * 1024)
            assert sorted(dry) == sorted([cases["clone-clean"], cases["ng-big"], cases["ng-nested-clean"], cases["ng-small"]]), dry
            assert all(os.path.exists(c) for c in cases.values()), "dry-run must not delete"
            done = sweep(True, [sw + "/*", swc + "/*"], root=tmp, free_target=2.0, min_bytes=1024 * 1024)
            assert sorted(done) == sorted(dry), done
            for n, d in cases.items():
                assert os.path.exists(d) == (d not in done), f"{n}: exists={os.path.exists(d)}"
        finally:
            holder2.kill()
        print("SELF-TEST PASS", res, "sweep-ok")
        self_test_ledger_copies()
    finally:
        holder.kill()
        shutil.rmtree(tmp, ignore_errors=True)
        for p in wt_dirs: shutil.rmtree(p, ignore_errors=True)


# Rajiv C0ALZJHGE49 ts 1793009490.807589: generated remote artifacts never go to Trash.
REMOTE_ARTIFACT = re.compile(r'^(rtb-logs[.\-][A-Za-z0-9_. -]+|rtb-(?:qa-capture|pm-agent|slot[0-9]+|qa-spec)-[A-Za-z0-9_. -]+)$')


def active_pr_protections(include_comments=False):
    """Fetch a complete open-PR set and its existing linked-evidence protections."""
    def query(args):
        for attempt in range(3):
            try:
                result = subprocess.run(args, capture_output=True, text=True, errors='replace', timeout=60)
                if result.returncode == 0:
                    return json.loads(result.stdout)
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
            if attempt < 2:
                time.sleep(2 ** attempt)
        raise RuntimeError('Cannot establish active PR protections')

    repo = 'heydonna-app/heydonna-app'
    prs = query(['gh', 'pr', 'list', '--repo', repo, '--state', 'open', '--limit', '200',
                 '--json', 'number,headRefName,headRefOid'])
    if not isinstance(prs, list) or len(prs) >= 200 or any(
        not isinstance(pr, dict) or type(pr.get('number')) is not int for pr in prs
    ):
        raise RuntimeError('Cannot establish active PR protections: incomplete PR list')
    for pr in prs:
        fields = 'number,body,comments' if include_comments else 'number,body'
        details = query(['gh', 'pr', 'view', str(pr['number']), '--repo', repo, '--json', fields])
        if (not isinstance(details, dict) or details.get('number') != pr['number']
                or not isinstance(details.get('body'), str)
                or (include_comments and (not isinstance(details.get('comments'), list)
                    or any(not isinstance(c, dict) or not isinstance(c.get('body'), str)
                           for c in details['comments'])))):
            raise RuntimeError('Cannot establish active PR protections: invalid PR details')
        pr.update(details)
    return prs


def cleanup_remote_artifacts(apply=False, include_trash=False):
    """Exact direct children only; retain 3 days plus latest evidence for every open PR."""
    prs = active_pr_protections()
    # 2026-10-27: remote-box artifacts are deleted directly (CLAUDE.md exception); ~/.Trash is never listed here
    # (launchd has no Full Disk Access to it, which failed this step every run). include_trash is ignored.
    roots = ['/private/tmp']
    cwds, opens = cwd_paths(), open_file_paths()
    ps_text = process_refs_text()
    candidates, keep = [], set()
    for root in roots:
        if rp(root) != root or os.path.islink(root):
            raise ValueError('unsafe artifact root')
        try:
            entries = list(os.scandir(root))
        except PermissionError:  # launchd lacks Full Disk Access to ~/.Trash (TCC); skip it, keep /tmp
            if root == '/private/tmp':
                raise
            log(f'REMOTE-SKIP-ROOT {root} reason=not-readable-by-launchd'); continue
        for e in entries:
            if not REMOTE_ARTIFACT.fullmatch(e.name) or not e.is_dir(follow_symlinks=False):
                continue
            candidates.append(e.path)
    for pr in prs:
        number, body = str(pr['number']), pr.get('body', '')
        related = [p for p in candidates if number in re.findall(r'\d+', os.path.basename(p))
                   or p in body or ('/tmp/' + os.path.basename(p)) in body]
        if related:
            keep.add(max(related, key=lambda p: os.lstat(p).st_mtime))
        keep.update(p for p in candidates if p in body or ('/tmp/' + os.path.basename(p)) in body)
    freed, count = 0, 0
    for p in sorted(candidates):
        try:
            st = os.lstat(p)
            reason = None
            if rp(p) != p or os.path.islink(p) or st.st_uid != os.getuid():
                reason = 'unsafe-path-or-owner'
            elif p in keep:
                reason = 'active-PR-latest-or-linked-evidence'
            elif in_use(p, cwds) or any(o == p or o.startswith(p + '/') for o in opens) or p in ps_text:
                reason = 'live-process'
            elif any('.git' in ds or '.git' in fs or {'HEAD', 'objects', 'refs'} <= set(ds + fs)
                     or any(SWEEP_PMOPS.match(n) for n in ds + fs)
                     for _, ds, fs in os.walk(p, followlinks=False)):
                reason = 'contains-repository-or-protected-ledger'
            elif tree_scan(p, time.time() - 3 * 86400)[0]:
                reason = 'retention<3d'
            if reason:
                log(f'REMOTE-SKIP {p} reason={reason}'); continue
            size = du_bytes(p)
            log(f'REMOTE-{"DELETE" if apply else "WOULD-DELETE"} {p} bytes={size}')
            if apply:
                current = os.lstat(p)
                if (current.st_dev, current.st_ino, current.st_mtime_ns) != (st.st_dev, st.st_ino, st.st_mtime_ns):
                    log(f'REMOTE-SKIP {p} reason=identity-changed'); continue
                subprocess.run(['/bin/rm', '-rf', '--', p], check=True)
                if os.path.lexists(p):
                    continue
                note_reclaimed('remote-artifacts', size)
            freed += size; count += 1
        except FileNotFoundError:
            log(f'REMOTE-SKIP {p} reason=already-removed')
    log(f'REMOTE {"APPLY" if apply else "DRY-RUN"} bytes={freed} targets={count}')
    return freed, count


# 2026-11-02 (Rajiv C0ALZJHGE49 thread 1793594278.220399, ts 1793596167.457639: "cleanup ~/heydonna as well"):
# remote-box QA/repro output dirs in ~/.heydonna are generated remote artifacts (CLAUDE.md exception): exact direct
# children only, name allowlist, 3-day retention, keep anything an open PR body/comment references plus the newest
# per open PR, never anything in use, holding a repo/bundle/patch/DB, or a lease/config/recovery/state dir.
HEYDONNA_DIR = os.path.join(HOME, '.heydonna')
HEYDONNA_QA_NAME = re.compile(r'^(?:qa|repro|receiver-repro|evidence|ev|ctl|diag|retention|readiness|core-e2e-repro|'
                              r'artifacts|pr\d+|issue-?\d+|qa\d+|\d{3,5})(?:[-_.][A-Za-z0-9_.-]*)?$')
HEYDONNA_KEEP_NAME = re.compile(r'^(?:qa|ctl|qa-(?:modal|convex|deployment)-leases|qa-config-(?:snapshots|recovery-.*)|'
                                r'qa-env|qa-evidence|qa-inputs|qa-logs|qa-private|private-qa)$|salvage|preserv|parked|backup', re.I)
HEYDONNA_KEEP_FILE = re.compile(r'(^\.git$|\.bundle$|\.patch$|\.diff$|\.(db|sqlite3?)(-wal|-shm)?$)', re.I)
HEYDONNA_RETENTION_S = 3 * 86400

# The category-only CLI supports a dry-run preview and a separately selected apply.
REMOTE_BOX_TOP = re.compile(r'^(?:qa|meas|resume)-[A-Za-z0-9][A-Za-z0-9_.-]*$')
REMOTE_BOX_CHILD = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
REMOTE_BOX_PARENTS = ('qa', 'triage', 'tmp-cleanup-archive')
REMOTE_BOX_KEEP = re.compile(r'(?:^|[-_.])(?:salvage|preserv|parked|backup|manifest|untracked|config|secrets?|scripts?|recovery|inputs?|lease|private|evidence|credentials?|auth|state)(?:[-_.]|$)', re.I)
REMOTE_BOX_KEEP_FILE = re.compile(r'(^\.git$|\.bundle$|\.patch$|\.diff$|\.(?:db|sqlite3?)(?:-wal|-shm)?$|\.(?:md|py|sh|bash|zsh|js|jsx|ts|tsx|yaml|yml|toml)$)', re.I)


def remote_box_artifacts_dry_run(root=None, apply=False):
    """Classify/remove only aged generated-output dirs under exact ~/.heydonna roots."""
    root = HEYDONNA_DIR if root is None else root
    if rp(root) != root or os.path.islink(root) or root in ('/', HOME):
        raise RuntimeError('unsafe artifact root')
    try:
        result = subprocess.run(['gh', 'pr', 'list', '--repo', 'heydonna-app/heydonna-app',
                                 '--state', 'open', '--limit', '1000', '--json', 'number'],
                                capture_output=True, text=True, errors='replace', timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('UNAVAILABLE: open PR lookup failed') from exc
    if result.returncode:
        raise RuntimeError('UNAVAILABLE: open PR lookup failed')
    try:
        prs = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError('UNAVAILABLE: invalid open PR response') from exc
    if not isinstance(prs, list) or len(prs) >= 1000 or any(
        not isinstance(pr, dict) or not isinstance(pr.get('number'), int) for pr in prs
    ):
        raise RuntimeError('UNAVAILABLE: incomplete open PR list')
    numbers = {str(pr['number']) for pr in prs}
    cwds = cwd_paths()
    opened = subprocess.run(['lsof', '-w', '-Fn'], capture_output=True, text=True, errors='replace', timeout=180)
    processes = subprocess.run(['ps', '-axo', 'command='], capture_output=True, text=True, errors='replace', timeout=60)
    if opened.returncode or processes.returncode:
        raise RuntimeError('UNAVAILABLE: live process references')
    opens = [line[1:] for line in opened.stdout.splitlines() if line.startswith('n/')]
    refs = processes.stdout
    entries = []
    def add(e):
        if e.is_dir(follow_symlinks=False):
            entries.append((e.path, e.stat(follow_symlinks=False)))
    for e in os.scandir(root):
        if REMOTE_BOX_TOP.fullmatch(e.name):
            add(e)
        elif e.name in REMOTE_BOX_PARENTS and e.is_dir(follow_symlinks=False):
            if rp(e.path) != e.path or e.stat(follow_symlinks=False).st_uid != os.getuid():
                raise RuntimeError('UNAVAILABLE: unsafe artifact parent')
            for child in os.scandir(e.path):
                if REMOTE_BOX_CHILD.fullmatch(child.name):
                    add(child)
    keep = set()
    for number in numbers:
        related = [(p, st) for p, st in entries if number in re.findall(r'(?<!\d)\d+(?!\d)', os.path.basename(p))]
        if related:
            newest = max(st.st_mtime_ns for _, st in related)
            keep.update(p for p, st in related if st.st_mtime_ns == newest)
    cutoff = time.time() - HEYDONNA_RETENTION_S
    candidates, skipped = [], {}
    for path, st in sorted(entries):
        name = os.path.basename(path)
        reason = None
        if (name == 'salvage' or HEYDONNA_KEEP_NAME.search(name)
                or REMOTE_BOX_KEEP.search(name) or REMOTE_BOX_KEEP_FILE.search(name)):
            reason = 'protected-name'
        elif path in keep:
            reason = 'newest-for-open-PR'
        elif in_use(path, cwds) or any(o == path or o.startswith(path + os.sep) for o in opens) or path in refs or name in refs:
            reason = 'live-process'
        size, safe = 0, True
        if not reason:
            def onerror(exc):
                raise exc
            try:
                for base, dirs, files in os.walk(path, followlinks=False, onerror=onerror):
                    if {'HEAD', 'objects', 'refs'} <= set(dirs + files):
                        safe = False
                        break
                    for item in [base] + [os.path.join(base, n) for n in dirs + files]:
                        bn = os.path.basename(item)
                        info = os.lstat(item)
                        if (os.path.islink(item) or info.st_mtime >= cutoff or REMOTE_BOX_KEEP.search(bn)
                                or REMOTE_BOX_KEEP_FILE.search(bn) or SWEEP_PMOPS.match(bn)):
                            safe = False
                            break
                        size += info.st_blocks * 512
                    if not safe:
                        break
            except OSError:
                safe = False
            if not safe:
                reason = 'recent-protected-or-unreadable-content'
        if not reason and (rp(path) != path or st.st_uid != os.getuid()):
            reason = 'unsafe-path-or-owner'
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            log(f'REMOTE-BOX-SKIP {path} reason={reason}')
            continue
        candidates.append((path, size, st))
    freed, count = 0, 0
    for path, size, original in candidates:
        if apply:
            try:
                now = os.lstat(path)
                if ((now.st_dev, now.st_ino, now.st_mtime_ns) != (original.st_dev, original.st_ino, original.st_mtime_ns)
                        or tree_scan(path, time.time() - HEYDONNA_RETENTION_S)[0]
                        or in_use(path, cwd_paths())):
                    log(f'REMOTE-BOX-SKIP {path} reason=revalidation-failed')
                    continue
                opened_now = subprocess.run(['lsof', '-w', '-Fn'], capture_output=True, text=True, errors='replace', timeout=180)
                if opened_now.returncode or any(line[1:] == path or line[1:].startswith(path + os.sep)
                                                for line in opened_now.stdout.splitlines() if line.startswith('n/')):
                    log(f'REMOTE-BOX-SKIP {path} reason=open-file-or-unavailable')
                    continue
                subprocess.run(['/bin/rm', '-rf', '--', path], check=True)
                if os.path.lexists(path):
                    log(f'REMOTE-BOX-SKIP {path} reason=remove-incomplete')
                    continue
                note_reclaimed('remote-box-artifacts', size)
            except (OSError, subprocess.SubprocessError):
                log(f'REMOTE-BOX-SKIP {path} reason=apply-failed')
                continue
        else:
            log(f'WOULD-DELETE category=remote-box-artifacts bytes={size} path={path}')
        freed += size
        count += 1
    mode = 'APPLY' if apply else 'DRY-RUN'
    log(f'REMOTE-BOX {mode} targets={count} bytes={freed} skipped={skipped}')
    return candidates if not apply else (freed, count)


def cleanup_heydonna_qa(apply=False, prs=None):
    root = HEYDONNA_DIR
    if rp(root) != root or os.path.islink(root) or root in ('/', HOME):
        raise ValueError('unsafe ~/.heydonna root')
    if prs is None:
        prs = active_pr_protections(include_comments=True)
    cwds, opens = cwd_paths(), open_file_paths()
    ps_text = process_refs_text()
    cands = []
    for e in os.scandir(root):
        if e.is_dir(follow_symlinks=False) and HEYDONNA_QA_NAME.fullmatch(e.name) and re.search(r'\d', e.name) \
                and not REMOTE_BOX_TOP.fullmatch(e.name) and not HEYDONNA_KEEP_NAME.search(e.name):
            cands.append(e.path)
    texts = [(str(p['number']), '\n'.join([p.get('body') or ''] + [c.get('body') or '' for c in p.get('comments') or []]))
             for p in prs]
    keep = {}
    for number, text in texts:
        related = [c for c in cands if number in re.findall(r'\d+', os.path.basename(c))]
        if related:
            keep.setdefault(max(related, key=lambda c: os.lstat(c).st_mtime), f'newest-for-open-PR-{number}')
        for c in cands:
            if os.path.basename(c) in text:
                keep.setdefault(c, f'referenced-by-open-PR-{number}')
    freed, count, skipped = 0, 0, {}
    cutoff = time.time() - HEYDONNA_RETENTION_S
    for c in sorted(cands):
        try:
            st = os.lstat(c)
            reason = None
            if rp(c) != c or os.path.dirname(c) != root or os.path.islink(c) or st.st_uid != os.getuid():
                reason = 'unsafe-path-or-owner'
            elif c in keep:
                reason = keep[c]
            elif in_use(c, cwds) or any(o == c or o.startswith(c + os.sep) for o in opens) or c in ps_text \
                    or os.path.basename(c) in ps_text:
                reason = 'live-process'
            elif tree_scan(c, cutoff)[0]:
                reason = 'retention<3d'
            elif any(HEYDONNA_KEEP_FILE.search(n) or SWEEP_PMOPS.match(n) for _, ds, fs in os.walk(c) for n in ds + fs):
                reason = 'contains-repo-bundle-patch-or-db'
            if reason:
                k = re.sub(r'-\d+$', '', reason); skipped[k] = skipped.get(k, 0) + 1
                log(f'HEYDONNA-SKIP {c} reason={reason}', echo=False); continue
            size = du_bytes(c)
            if apply:
                cur = os.lstat(c)
                if (cur.st_dev, cur.st_ino, cur.st_mtime_ns) != (st.st_dev, st.st_ino, st.st_mtime_ns) \
                        or in_use(c, cwd_paths()):
                    log(f'HEYDONNA-SKIP {c} reason=identity-changed-or-in-use'); continue
                subprocess.run(['/bin/rm', '-rf', '--', c], check=False)
                if os.path.lexists(c):
                    log(f'HEYDONNA-SKIP {c} reason=rm-incomplete'); continue
                note_reclaimed('heydonna-qa', size)
            log(f'HEYDONNA-{"DELETE" if apply else "WOULD-DELETE"} {c} bytes={size}', echo=False)
            freed += size; count += 1
        except FileNotFoundError:
            continue
    log(f'HEYDONNA {"APPLY" if apply else "DRY-RUN"} candidates={len(cands)} {"freed" if apply else "would free"} '
        f'{freed/2**30:.2f} GiB across {count} dirs; skipped={skipped}')
    return freed, count


# (History: the 2026-11-02 rule "remove the skipped worktrees if they are not linked to an open issue/PR", Rajiv C0ALZJHGE49
# thread 1793594278.220399 ts 1793598278.775219, first shipped as salvage_stale_unlinked with a 24h dirty-file age gate.)
# --- 2026-11-20 (Rajiv D0AMF0XE6TS thread 1795128801.756659, ts 1795140358.917619: "all clones not linked to an active
# issue/pr has to be removed, even if they're dirty"; ts 1795140616.003939: "the clone patches have to lru cleaned up as well").
# Replaces salvage_stale_unlinked (24h dirty-file age, 5-digit name/branch numbers only, patches under ~/.heydonna/salvage).
# Every git clone/worktree directly under /private/tmp that holds local-only state (dirty tree, stash, or any unpushed local
# branch/HEAD) has its GitHub link resolved. Linked to an OPEN issue/PR: kept and reported (an open-linked worktree is also held
# out of phase 1). Linked only to closed/merged items, or to nothing: a patch is saved to CLONE_PATCH_DIR, then the clone is
# deleted directly (registered worktrees: git worktree remove --force). A failed GitHub lookup keeps the clone. Clean+pushed
# clones/worktrees are left to the existing phases (run() / sweep()) while free space is at/above TARGET_FREE (policy unchanged).
# 2026-11-23: BELOW TARGET_FREE (or LOW_MODE) they are reclaimed here too, oldest first, through the same vetoes (no patch needed): the
# existing phases cannot reach most of them (name filters, 'recent', the sweep's 15-minute deadline) and 140 sat at 5% free.
# 2026-11-20 10:15 IST gap (PM brief): proxy lanes clone into their sandbox TMPDIR /private/tmp/claude-501/<name>/ (qa14296, qa14287,
# qa14237-clone, qa-14297: ~1.2 GiB each, ~19 GiB total), which only ever scanned direct children of /private/tmp. The direct
# children of <root>/claude-501 now go through the SAME policy (and the same vetoes: 2h idle, live process/pane/proxy-lane,
# open-linked kept, clean+pushed deferred). NEVER evaluated: the per-session dirs claude-501/-Users-*/ (live session scratchpads),
# dot dirs, and anything inside a candidate's parent other than its direct children.
CLAUDE_TMP_NAME = 'claude-501'
CLAUDE_SESSION_DIR = re.compile(r'^-')  # claude-501/-Users-*/: per-session scratchpads of live sessions
UNLINKED_MIN_IDLE_S = 2 * 3600  # nothing in the tree (incl. .git) modified for 2h; live process/proxy-run/pane refs veto first
CLONE_PATCH_DIR = os.path.join(HOME, '.claude', 'state', 'clone-patches')
CLONE_PATCH_MAX_AGE_S = 7 * 86400  # LRU: older patches go
CLONE_PATCH_MAX_BYTES = 2 * 2**30  # LRU: then oldest-first until the directory is under this
CLONE_PATCH_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.patch(?:\.partial)?')
PATCH_SECTION_CAP = 32 * 2**20
PATCH_UNTRACKED_FILE_CAP = 1 * 2**20
PATCH_UNTRACKED_TOTAL_CAP = 16 * 2**20
PATCH_UNTRACKED_MAX_FILES = 2000
PATCH_SECRET_NAME = re.compile(r'(^|/)(\.env[^/]*|id_(rsa|ed25519|ecdsa)[^/]*|[^/]*\.(pem|key|p12|pfx)|(secrets?|credentials?)[^/]*\.(json|ya?ml|toml|txt|env))$', re.I)
UNLINKED_KEEP_NAMES = re.compile(r'evidence|repro-|diag\d', re.I)  # evidence dirs are never auto-removed (Rajiv 2026-10-18)
LINK_NUMBER = re.compile(r'(?<!\d)(\d{3,6})(?!\d)')
LINK_DATE = re.compile(r'(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{8})(?!\d)')
GITHUB_REMOTE = re.compile(r'github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$')
LANE_HOLDS = {}  # path -> reason: open-linked worktrees that failed the full safety check; check() refuses them this run


def origin_repo_slug(path):
    """('github', 'owner/repo') | ('none', why) | ('unavailable', why). A local-path origin (a clone of a local checkout) is
    followed up to 3 hops. The URL is never returned or logged: it can carry credentials."""
    cur = path
    for _ in range(3):
        rc, url = git(cur, 'remote', 'get-url', 'origin')
        url = url.strip()
        if rc == 2:
            return 'none', 'no-origin-remote'
        if rc or not url:
            return 'unavailable', 'origin-unreadable'
        m = GITHUB_REMOTE.search(url)
        if m:
            owner, repo = m.group(1), m.group(2)
            return 'github', (GH_REPO if repo == 'heydonna-app' and owner.lower() in ('scribie', 'heydonna-app') else f'{owner}/{repo}')
        local = url[len('file://'):] if url.startswith('file://') else url
        if os.path.isabs(local):
            if not os.path.isdir(local):
                return 'unavailable', 'origin-path-missing'
            cur = local
            continue
        return 'none', 'non-github-origin'
    return 'unavailable', 'origin-chain-too-long'


def gh_prs_by_head(slug, branch):
    """([(number, STATE)], error_or_None): PRs of any state whose head branch is named branch."""
    try:
        r = subprocess.run(['gh', 'pr', 'list', '--repo', slug, '--head', branch, '--state', 'all', '--limit', '50',
                            '--json', 'number,state'], capture_output=True, text=True, errors='replace', timeout=60)
        if r.returncode:
            return [], f'gh pr list --head: rc={r.returncode}'
        return [(int(d['number']), str(d['state']).upper()) for d in json.loads(r.stdout)], None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f'gh pr list --head: {type(exc).__name__}'
    except (ValueError, KeyError, TypeError):
        return [], 'gh pr list --head: unparsable'


def gh_prs_by_commit(slug, sha):
    """([(number, STATE)], error_or_None): PRs GitHub associates with commit sha. A commit GitHub does not have (404/422)
    can belong to no PR, so that is a clean empty answer, not an error."""
    try:
        r = subprocess.run(['gh', 'api', f'repos/{slug}/commits/{sha}/pulls', '--jq', '[.[] | {number, state}]'],
                           capture_output=True, text=True, errors='replace', timeout=60)
        if r.returncode:
            if re.search(r'HTTP (404|422)', r.stderr):
                return [], None
            return [], f'gh api commits/pulls: rc={r.returncode}'
        return [(int(d['number']), str(d['state']).upper()) for d in json.loads(r.stdout)], None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f'gh api commits/pulls: {type(exc).__name__}'
    except (ValueError, KeyError, TypeError):
        return [], 'gh api commits/pulls: unparsable'


def lane_link(path, is_wt=False):
    """(state, refs, detail). state: 'open' when any linked issue/PR is OPEN; else 'unavailable' when any lookup failed (never
    guess); else 'closed' (linked, all closed/merged) or 'none' (nothing links). Link sources: numbers in the directory name
    and in every local branch name (looked up as PR, then issue), PRs whose head branch is a local branch, and PRs GitHub
    associates with HEAD. A number in the wrong place can only add a link (keeps the clone), never hide one. A worktree shares
    its repo's branch list (every branch of the main checkout), so only the branch it has checked out counts as its own."""
    kind, slug = origin_repo_slug(path)
    if kind != 'github':
        return ('unavailable' if kind == 'unavailable' else 'none'), [], slug
    rc1, cur = git(path, 'branch', '--show-current')
    rc2, heads = git(path, 'for-each-ref', '--format=%(refname:short)', 'refs/heads')
    rc3, head = git(path, 'rev-parse', '--verify', 'HEAD')
    if rc1 or rc2 or rc3:
        return 'unavailable', [], 'refs-unreadable'
    branches = sorted(({cur.strip()} - {''}) if is_wt else (set(heads.split()) | ({cur.strip()} - {''})))
    numbers = sorted({int(n) for t in [os.path.basename(path)] + branches for n in LINK_NUMBER.findall(LINK_DATE.sub(' ', t))})
    items, errors = {}, []
    for n in numbers:
        k, s = gh_item_state(n) if slug == GH_REPO else gh_item_state(n, repo=slug)
        if k == 'UNAVAILABLE':
            errors.append(s)
        elif k != 'NONE':
            items[(k, n)] = s
    def refs_of():
        return sorted(f'{k}#{n}:{s}' for (k, n), s in items.items())

    if any(s == 'OPEN' for s in items.values()):  # an open item decides it: skip the costlier lookups below
        return 'open', refs_of(), ''
    for look in [lambda b=b: gh_prs_by_head(slug, b) for b in branches if b not in ('main', 'master')] + [lambda: gh_prs_by_commit(slug, head.strip())]:
        prs, err = look()
        if err:
            errors.append(err)
        for n, s in prs:
            items[('PR', n)] = s
        if any(s == 'OPEN' for s in items.values()):
            return 'open', refs_of(), ''
    refs = refs_of()
    if errors:
        return 'unavailable', refs, errors[0][:120]
    return ('closed' if items else 'none'), refs, ''


def lane_local_state(path):
    """(facts, error). facts: dirty, stash, unpushed (local branch names whose tip GitHub lacks), head_unpushed, why, risky.
    risky = removing the clone could lose something: dirty tree, any stash, any unpushed local branch or HEAD."""
    rc, st = git(path, '--no-optional-locks', 'status', '--porcelain')
    if rc:
        return None, 'status-failed'
    rc, stash = git(path, '--no-optional-locks', 'stash', 'list')
    if rc:
        return None, 'stash-unreadable'
    rc, out = git(path, '--no-optional-locks', 'rev-list', '-n1', '--branches', 'HEAD', '--not', '--remotes')
    if rc:
        return None, 'revlist-failed'
    unpushed, head_unpushed = [], False
    if out.strip():
        rc, tips = git(path, 'for-each-ref', '--format=%(refname:short) %(objectname)', 'refs/heads')
        rc2, head = git(path, 'rev-parse', '--verify', 'HEAD')
        if rc or rc2:
            return None, 'refs-unreadable'
        # Remote-tracking refs only, on purpose: tips_pushed()'s GitHub-truth fallback misses cost ~40s each in the partial-clone
        # main repo. A squash-merged branch just counts as unpushed here and is decided by its (closed) link instead.
        def local_only(sha):
            rc_, o_ = git(path, '--no-optional-locks', 'rev-list', '-n1', sha, '--not', '--remotes')
            return bool(rc_ or o_.strip())

        pairs = [l.rpartition(' ') for l in tips.splitlines()]
        unpushed = [name for name, _, sha in pairs if name and sha and local_only(sha)]
        head = head.strip()
        head_unpushed = head not in {sha for _, _, sha in pairs} and local_only(head)
    why = [w for w, on in (('dirty', bool(st.strip())), ('stash', bool(stash.strip())),
                           ('unpushed-branches', bool(unpushed)), ('unpushed-HEAD', head_unpushed)) if on]
    return {'dirty': bool(st.strip()), 'stash': bool(stash.strip()), 'unpushed': unpushed, 'head_unpushed': head_unpushed,
            'why': why, 'risky': bool(why)}, None


def lane_fingerprint(path):
    return tuple(git(path, '--no-optional-locks', *a) for a in (
        ('status', '--porcelain'), ('stash', 'list'), ('for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads'), ('rev-parse', 'HEAD')))


class GitUnreadable(RuntimeError):
    """A git read on the directory exited 128 (corrupt/partial repo, missing object with lazy fetch off). The directory cannot be
    proven safe or saved, so it is kept and recorded as unreadable; never a run error (2026-12-02, qa15085e-work paged every run)."""


def _git_into(fh, args, cap, cwd=None, ok_rcs=(0,)):
    """Stream "git <args>" into fh, at most cap bytes. Returns (bytes_written, truncated); raises on an unexpected rc."""
    import threading
    p = subprocess.Popen(['git', *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         env={**os.environ, 'GIT_NO_LAZY_FETCH': '1'})
    watchdog = threading.Timer(600, p.kill)
    watchdog.start()
    n, truncated = 0, False
    try:
        while True:
            chunk = p.stdout.read(1 << 20)
            if not chunk:
                break
            if len(chunk) > cap - n:
                fh.write(chunk[:cap - n]); n = cap; truncated = True
                p.kill()
                break
            fh.write(chunk); n += len(chunk)
    finally:
        watchdog.cancel()
        p.stdout.close()
        rc = p.wait()
    if not truncated and rc not in ok_rcs:
        if rc == 128:
            raise GitUnreadable(f'git {args[0]} rc={rc}')
        raise RuntimeError(f'git {args[0]} rc={rc}')
    return n, truncated


def save_clone_patch(path, is_wt, link, facts, now=None):
    """Write CLONE_PATCH_DIR/<name>-<YYYYMMDD>.patch (0600): git diff HEAD, untracked text files, git stash list -p (clones; a
    worktree shares its repo's stash, which survives removal), and the unpushed commits as a patch. Atomic and re-read before
    returning; raises on any failure so the caller keeps the clone. Returns (patch_path, bytes)."""
    now = time.time() if now is None else now
    name = re.sub(r'[^A-Za-z0-9_.-]', '_', os.path.basename(path)).lstrip('._-') or 'clone'
    os.makedirs(CLONE_PATCH_DIR, mode=0o700, exist_ok=True)
    stamp = time.strftime('%Y%m%d', time.localtime(now))
    dest, n = os.path.join(CLONE_PATCH_DIR, f'{name}-{stamp}.patch'), 1
    while os.path.lexists(dest):
        n += 1
        dest = os.path.join(CLONE_PATCH_DIR, f'{name}-{stamp}-{n}.patch')
    part = dest + '.partial'
    rc, head = git(path, 'rev-parse', '--verify', 'HEAD')
    rc2, branch = git(path, 'branch', '--show-current')
    if rc or rc2:
        raise RuntimeError('HEAD unreadable')
    slug = origin_repo_slug(path)[1]
    notes = []

    def section(fh, title):
        fh.write(f'\n# ===== {title}\n'.encode())

    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write((f'# clone-patch v1\n# name: {os.path.basename(path)}\n# path: {path}\n# kind: {"worktree" if is_wt else "clone"}\n'
                      f'# saved: {time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))}\n# head: {head.strip()}  branch: {branch.strip() or "(detached)"}\n'
                      f'# repo: {slug}\n# link: {link[0]} {" ".join(link[1]) or "-"}\n# found: {", ".join(facts["why"]) or "nothing at risk"}'
                      f'{" unpushed=" + ",".join(facts["unpushed"]) if facts["unpushed"] else ""}\n'
                      '# sections: status, git diff HEAD --binary, untracked files, git stash list -p, unpushed commits (git log -p)\n').encode())
            section(fh, 'git status --porcelain (first 5000 lines)')
            rc, st = git(path, '--no-optional-locks', 'status', '--porcelain', '--untracked-files=all')
            if rc:
                raise RuntimeError('status failed')
            fh.write(('\n'.join(('# ' + l) for l in st.splitlines()[:5000]) + '\n').encode(errors='replace'))
            section(fh, 'git diff HEAD --binary (run as diff-index: identical output, never rewrites the index)')
            _, trunc = _git_into(fh, ['-C', path, 'diff-index', '-p', '--binary', 'HEAD'], PATCH_SECTION_CAP)
            if trunc:
                notes.append('diff truncated'); fh.write(b'\n# [TRUNCATED at section cap]\n')
            section(fh, 'untracked files (text/binary up to %d bytes each, %d total)' % (PATCH_UNTRACKED_FILE_CAP, PATCH_UNTRACKED_TOTAL_CAP))
            rc, unt = git(path, 'ls-files', '--others', '--exclude-standard', '-z')
            if rc:
                raise RuntimeError('ls-files failed')
            total, skipped = 0, []
            for i, rel in enumerate(x for x in unt.split('\0') if x):
                full = os.path.join(path, rel)
                try:
                    st_ = os.lstat(full)
                except OSError:
                    continue
                if i >= PATCH_UNTRACKED_MAX_FILES:
                    skipped.append(f'{rel} (file-count cap)'); continue
                if not os.path.isfile(full) or os.path.islink(full):
                    skipped.append(f'{rel} (not a regular file)'); continue
                if PATCH_SECRET_NAME.search(rel):
                    skipped.append(f'{rel} (secret-like name)'); continue
                if st_.st_size > PATCH_UNTRACKED_FILE_CAP or total + st_.st_size > PATCH_UNTRACKED_TOTAL_CAP:
                    skipped.append(f'{rel} ({st_.st_size} bytes, over cap)'); continue
                _git_into(fh, ['diff', '--no-index', '--binary', '--', '/dev/null', rel], PATCH_UNTRACKED_FILE_CAP * 2, cwd=path, ok_rcs=(0, 1))
                total += st_.st_size
            if skipped:
                notes.append(f'{len(skipped)} untracked not saved')
                fh.write(('\n'.join('# NOT SAVED: ' + s for s in skipped[:500]) + '\n').encode(errors='replace'))
            section(fh, 'git stash list -p' + ('' if not is_wt else ' (worktree: shared repo stash survives removal, not copied)'))
            if not is_wt:
                _, trunc = _git_into(fh, ['-C', path, 'stash', 'list', '-p'], PATCH_SECTION_CAP)
                if trunc:
                    notes.append('stash truncated'); fh.write(b'\n# [TRUNCATED at section cap]\n')
            revs = ['HEAD'] if is_wt else ['--branches', 'HEAD']
            section(fh, 'unpushed commits: list')
            rc, lst = git(path, 'log', '--format=# %H %s', *revs, '--not', '--remotes')
            if rc:
                raise RuntimeError('unpushed list failed')
            fh.write(lst.encode(errors='replace'))
            section(fh, 'unpushed commits: git log -p --binary --reverse')
            _, trunc = _git_into(fh, ['-C', path, 'log', '-p', '--binary', '--reverse', '--format=fuller', *revs, '--not', '--remotes'], PATCH_SECTION_CAP)
            if trunc:
                notes.append('commits truncated'); fh.write(b'\n# [TRUNCATED at section cap]\n')
            fh.write(b'\n# END clone-patch\n')
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part, dest)
    except BaseException:
        try:
            os.unlink(part)
        except OSError:
            pass
        raise
    with open(dest, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - 32))
        if not f.read().endswith(b'# END clone-patch\n'):
            raise RuntimeError('patch readback failed')
    if notes:
        log(f'UNLINKED-PATCH-NOTE {dest} {"; ".join(notes)}', echo=False)
    return dest, size


def unlinked_live_reason(p, cwds, opens, argv_text, pane_paths):
    """Why a live process/lane still owns p, or None: a process cwd/open file/argv inside it, a live PM/proxy tmux pane, or a
    proxy lane (active run-state, or a transcript from the last 3h naming it; unreadable state fails closed)."""
    if in_use(p, cwds):
        return 'cwd'
    if any(o == p or o.startswith(p + os.sep) for o in opens):
        return 'open-file'
    if p in argv_text:
        return 'argv'
    if in_use(p, pane_paths):
        return 'tmux-pane'
    if live_proxy_reference(p):
        return 'proxy-lane'
    return None


def claude_tmp_child(path, root='/private/tmp'):
    """True for a direct child of <root>/claude-501 (the proxy-lane sandbox TMPDIR) that policy may ever touch: never a '-'-prefixed
    per-session scratchpad dir (claude-501/-Users-*/), never a dot dir, and the container must be a real directory (not a symlink)."""
    box = os.path.join(root, CLAUDE_TMP_NAME)
    name = os.path.basename(path)
    return bool(os.path.dirname(path) == box and not os.path.islink(box) and rp(box) == box
                and not CLAUDE_SESSION_DIR.match(name) and not name.startswith('.'))


def unlinked_target_ok(path, scan_root, root):
    """True for a direct child of scan_root that the unlinked-clone policy may ever touch. scan_root is root itself (what
    tmp_worktree_path allows) or <root>/claude-501, the proxy-lane sandbox TMPDIR (2026-11-20): there never a '-'-prefixed
    per-session scratchpad dir (claude-501/-Users-*/) or a dot dir, and the container itself must be a real directory."""
    if os.path.dirname(path) != scan_root:
        return False
    if scan_root == root:
        return bool(tmp_worktree_path(path))
    return scan_root == os.path.join(root, CLAUDE_TMP_NAME) and claude_tmp_child(path, root)


def _remove_unlinked(p, is_wt, root, scan_root=None):
    """Direct delete of one validated clone/worktree (guarded-cleanup exception); registered worktrees: git worktree remove."""
    scan_root = root if scan_root is None else scan_root
    if (rp(p) != p or os.path.islink(p) or not unlinked_target_ok(p, scan_root, root)
            or os.lstat(p).st_uid != os.getuid() or p in known_repos()):
        log(f'SKIP {p} reason=unsafe-unlinked-target'); return False
    if is_wt:
        main, _ = list_worktrees(p)
        if not main or main == p or not os.path.isdir(os.path.join(main, '.git')):
            log(f'SKIP {p} reason=unverifiable-worktree'); return False
        rc, out = git(main, 'worktree', 'remove', '--force', p)
        if rc:
            log(f'SKIP {p} reason=git-worktree-remove-failed rc={rc} {out.strip()[:120]}'); return False
        git(main, 'worktree', 'prune')
    else:
        r = subprocess.run(['/bin/rm', '-rf', '--', p], capture_output=True, text=True, errors='replace', timeout=900)
        if r.returncode and os.path.lexists(p):
            log(f'SKIP {p} reason=rm-failed {r.stderr.strip()[:120]}'); return False
    return not os.path.lexists(p)


def cleanup_unlinked_clones(apply=False, root='/private/tmp', now=None, reclaim_clean=None):
    """Evaluate every git clone/worktree directly under root and directly under root/claude-501 (never its per-session
    '-*' dirs); see the 2026-11-20 block comment for the policy.
    2026-11-23 (Rajiv C0ALZJHGE49 thread 1795401953.736979: "the free space was 100gb+. where did it all go?"): a CLEAN+PUSHED clone used to be
    deferred unconditionally to the sweep/phase 1, which cannot reach most of them (name filters, 'recent', the 15-minute deadline), so
    ~140 clones sat in /private/tmp while free space was 5%. reclaim_clean=None resolves to "free space below TARGET_FREE (or LOW_MODE)",
    re-read per clone (dry-run: simulated from the bytes already counted); True/False force it. A reclaimed clean clone still passes every
    veto of the risky path: linked worktrees, guard_scan nested repos, open/unresolvable PR-issue link, fingerprint + liveness revalidation.
    Returns {'removed': [(path, bytes, link, patch)], 'kept': [(path, reason)], 'deferred': [path], 'freed': bytes,
    'sizes': {path: measured bytes}}.
    Raises RuntimeError (UNAVAILABLE) when process liveness cannot be established; nothing is deleted then."""
    now = time.time() if now is None else now
    mode = 'APPLY' if apply else 'DRY-RUN'
    LANE_HOLDS.clear()
    root = rp(root)
    cwds, opens, argv_text, pane_paths = cwd_paths(), open_file_paths(), process_refs_text(), tmux_worktree_paths()
    mains = set(known_repos())
    res = {'removed': [], 'kept': [], 'deferred': [], 'freed': 0, 'sizes': {}, 'found': {}}
    disk_total = shutil.disk_usage('/').total

    def reclaiming():
        if reclaim_clean is not None:
            return bool(reclaim_clean)
        return LOW_MODE or (free_frac() + (0 if apply else res['freed'] / disk_total)) < TARGET_FREE

    def keep(p, reason):
        res['kept'].append((p, reason)); note_skip(p, reason)
        log(f'UNLINKED-KEEP {p} reason={reason}', echo=False)

    cands = []
    claude_root = os.path.join(root, CLAUDE_TMP_NAME)
    scan_roots = [root]
    if os.path.isdir(claude_root) and not os.path.islink(claude_root) and rp(claude_root) == claude_root:
        scan_roots.append(claude_root)
    for scan_root in scan_roots:
        try:
            entries = sorted(os.scandir(scan_root), key=lambda x: x.name)
        except OSError as exc:
            if scan_root == root:
                raise
            log(f'UNLINKED claude-root scan unavailable: {type(exc).__name__}'); continue  # the /private/tmp scan still runs
        for e in entries:
            if scan_root != root and (CLAUDE_SESSION_DIR.match(e.name) or e.name.startswith('.')):
                continue  # live session scratchpads / dot dirs: never evaluated, not even for a .git entry
            try:
                if not e.is_dir(follow_symlinks=False) or e.stat(follow_symlinks=False).st_uid != os.getuid():
                    continue
            except OSError:
                continue
            dotgit = os.path.join(e.path, '.git')
            if (rp(e.path) != e.path or not unlinked_target_ok(e.path, scan_root, root) or e.path in mains or os.path.islink(dotgit)
                    or not os.path.lexists(dotgit) or (SWEEP_SKIP_NAMES.match(e.name) and not e.name.startswith('wt-'))):
                continue
            cands.append((e.path, os.path.isfile(dotgit), scan_root))

    def idle_key(c):  # least recently touched first, so a below-target reclaim stops on the freshest clones (ordering only)
        try:
            return (os.lstat(c[0]).st_mtime, c[0])
        except OSError:
            return (0.0, c[0])
    cands.sort(key=idle_key)
    for p, is_wt, scan_root in cands:
        if UNLINKED_KEEP_NAMES.search(os.path.basename(p)):
            keep(p, 'evidence-name'); continue
        why_live = unlinked_live_reason(p, cwds, opens, argv_text, pane_paths)
        if why_live:
            keep(p, f'in-use({why_live})'); continue
        recent, size = tree_scan(p, now - UNLINKED_MIN_IDLE_S)
        if recent:
            keep(p, 'young(<2h)'); continue
        res['sizes'][p] = size  # full walk finished (not recent): a measured size
        facts, err = lane_local_state(p)
        if err:
            keep(p, err); continue
        found = '+'.join(facts['why']) or 'clean+pushed'
        if not facts['risky'] and not reclaiming():
            res['deferred'].append(p)
            log(f'UNLINKED-DEFER {p} reason=clean+pushed(free space at/above target; existing LRU policy)', echo=False); continue
        if not is_wt:
            main_, others = list_worktrees(p)
            if main_ != p or others:
                keep(p, 'has-linked-worktrees' if main_ == p else 'unverifiable-clone'); continue
        why, nested = guard_scan(p, own_git=True)
        if why or nested:
            keep(p, why or 'nested-repo'); continue
        state, refs, detail = lane_link(p, is_wt)
        if state == 'unavailable':
            keep(p, f'link-unresolvable:{detail}'); continue
        if state == 'open':
            keep(p, f'open-linked:{",".join(refs)} ({found})')
            if is_wt:
                LANE_HOLDS[p] = 'open-linked-unsafe'
            continue
        link = (state, refs)
        label = f'{state}{":" + ",".join(refs) if refs else ""}'
        needs_patch = facts['dirty'] or facts['head_unpushed'] or (not is_wt and (facts['stash'] or facts['unpushed']))
        res['found'][p] = found
        if not apply:
            res['removed'].append((p, size, label, 'would-save' if needs_patch else None)); res['freed'] += size
            log(f'UNLINKED-WOULD-REMOVE {p} bytes={size} link={label} found={found} patch={"yes" if needs_patch else "no"}')
            continue
        patch = None
        before = lane_fingerprint(p)
        if needs_patch:
            try:
                patch, _psize = save_clone_patch(p, is_wt, link, facts, now)
            except GitUnreadable as exc:
                # Recorded once as unreadable and skipped. The wording avoids ' failed: ' so the self-check does not page every run.
                keep(p, 'unreadable(git-rc=128)'); log(f'UNLINKED-UNREADABLE {p} {exc}; kept, not removed'); continue
            except Exception as exc:
                keep(p, f'patch-failed:{type(exc).__name__}'); log(f'UNLINKED patch failed: {p} {type(exc).__name__}: {exc}'); continue
        cw2, op2, ar2, pn2 = cwd_paths(), open_file_paths(), process_refs_text(), tmux_worktree_paths()
        if unlinked_live_reason(p, cw2, op2, ar2, pn2):
            keep(p, 'in-use(revalidation)'); continue
        recent2, _ = tree_scan(p, time.time() - UNLINKED_MIN_IDLE_S)
        if recent2 or lane_fingerprint(p) != before:
            keep(p, 'changed-during-patch'); continue
        if _remove_unlinked(p, is_wt, root, scan_root):
            res['removed'].append((p, size, label, patch)); res['freed'] += size
            note_reclaimed('unlinked-clones', size)
            log(f'UNLINKED-REMOVED {p} kind={"worktree" if is_wt else "clone"} bytes={size} link={label} patch={patch or "none"}')
        else:
            keep(p, 'remove-failed')
    tally = {}
    for _, reason in res['kept']:
        k = re.split(r'[(:]', reason)[0]
        tally[k] = tally.get(k, 0) + 1
    log(f'UNLINKED {mode} roots={len(scan_roots)} candidates={len(cands)} {"removed" if apply else "would-remove"}={len(res["removed"])} '
        f'{"freed" if apply else "would-free"}={res["freed"]/2**30:.2f}GiB kept={len(res["kept"])} deferred={len(res["deferred"])} {json.dumps(tally, sort_keys=True)}')
    return res


def prune_clone_patches(apply=False, now=None, patch_dir=None, max_age_s=None, max_bytes=None):
    """LRU for CLONE_PATCH_DIR (Rajiv ts 1795140616.003939): delete patches older than max_age_s (7 days), then oldest-first
    until the directory is within max_bytes (2 GiB). Only regular files named *.patch / *.patch.partial directly in the
    directory are touched. Returns {'before': bytes, 'after': bytes, 'removed': [(path, bytes, why)]}."""
    now = time.time() if now is None else now
    d = CLONE_PATCH_DIR if patch_dir is None else patch_dir
    max_age_s = CLONE_PATCH_MAX_AGE_S if max_age_s is None else max_age_s
    max_bytes = CLONE_PATCH_MAX_BYTES if max_bytes is None else max_bytes
    res = {'before': 0, 'after': 0, 'removed': []}
    if os.path.islink(d) or not os.path.isdir(d):
        log(f'PATCH-LRU {"APPLY" if apply else "DRY-RUN"} before=0.0MiB after=0.0MiB dir={d} (absent: nothing to prune)')
        return res
    files = []
    for e in os.scandir(d):
        try:
            if e.is_file(follow_symlinks=False) and CLONE_PATCH_NAME.fullmatch(e.name):
                st = e.stat(follow_symlinks=False)
                files.append((st.st_mtime, st.st_size, e.path))
        except OSError:
            continue
    files.sort()
    total = res['before'] = sum(s for _, s, _ in files)
    doomed = []
    for mtime, size, path in files:
        if now - mtime > max_age_s:
            doomed.append((path, size, f'older-than-{max_age_s // 86400}d')); total -= size
    gone = {p for p, _, _ in doomed}
    for mtime, size, path in files:
        if total <= max_bytes:
            break
        if path not in gone:
            doomed.append((path, size, 'over-size-cap')); total -= size
    for path, size, why in doomed:
        if apply:
            if rp(os.path.dirname(path)) != rp(d) or os.path.islink(path):
                continue
            try:
                os.unlink(path)
            except OSError as exc:
                log(f'PATCH-LRU unlink failed: {path} {type(exc).__name__}'); total += size; continue
        res['removed'].append((path, size, why))
    res['after'] = total
    log(f'PATCH-LRU {"APPLY" if apply else "DRY-RUN"} {"removed" if apply else "would-remove"}={len(res["removed"])} '
        f'before={res["before"]/2**20:.1f}MiB after={res["after"]/2**20:.1f}MiB dir={d}')
    return res


def print_unlinked_report(res):
    """Human-readable table for --unlinked-clones-only (removed/kept with reason, GiB)."""
    def short(p):  # claude-501 children keep their container so two roots' same-named dirs stay distinguishable
        return os.path.basename(p) if os.path.basename(os.path.dirname(p)) != CLAUDE_TMP_NAME else f'{CLAUDE_TMP_NAME}/{os.path.basename(p)}'
    for p, size, label, patch in res['removed']:
        print(f'REMOVE  {short(p):44s} {size/2**30:6.2f} GiB  link={label}  patch={os.path.basename(patch) if patch else "-"}')
    for p, reason in res['kept']:
        print(f'KEEP    {short(p):44s}   -        {reason}')
    for p in res['deferred']:  # tmp_worktree_path is the allowlist both LRU phases (run/sweep) check before deleting
        owner = ('clean+pushed: kept while free space is at/above target (below it the clone is reclaimed)'
                 if (tmp_worktree_path(p) or claude_tmp_child(p, os.path.dirname(os.path.dirname(p))))
                 else 'clean+pushed: kept; outside the existing LRU allowlist (tmp_worktree_path), nothing removes it')
        print(f'DEFER   {short(p):44s}   -        {owner}')
    print(f'TOTAL removed/would-remove={len(res["removed"])} {res["freed"]/2**30:.2f} GiB kept={len(res["kept"])} deferred={len(res["deferred"])}')
    # 2026-11-23: per-reason counts and GiB (GiB only where a full tree walk measured it; young/in-use clones are never walked) + top 20.
    sizes, found = res.get('sizes', {}), res.get('found', {})
    groups = {}
    def add(key, p, size=None):
        n_, b_, m_ = groups.get(key, (0, 0, 0))
        groups[key] = (n_ + 1, b_ + (size or 0), m_ + (1 if size is not None else 0))
    for p, size, label, patch in res['removed']:
        add(f'REMOVE {found.get(p, "?")} link={label.split(":")[0]}', p, size)
    for p, reason in res['kept']:
        add(f'KEEP   {re.split(r"[(:]", reason)[0]}', p, sizes.get(p))
    for p in res['deferred']:
        add('DEFER  clean+pushed', p, sizes.get(p))
    print('BY-REASON  count  GiB(measured n)')
    for key, (n, b, m) in sorted(groups.items()):
        print(f'  {key:58s} {n:4d}  {b/2**30:7.2f} ({m}/{n} measured)')
    print('TOP20 would-remove / removed (GiB):')
    for p, size, label, patch in sorted(res['removed'], key=lambda r: -r[1])[:20]:
        print(f'  {size/2**30:6.2f}  {short(p)}')


def cleanup_disposable_trash(apply=False):
    """Only allowlisted disposable repositories; unverifiable moved worktrees stay intact."""
    root = os.path.join(HOME, '.Trash')
    if rp(root) != root or os.path.islink(root):
        raise ValueError('unsafe Trash root')
    cwds, opens = cwd_paths(), open_file_paths()
    freed, count = 0, 0
    try:
        trash_entries = list(os.scandir(root))
    except PermissionError:  # launchd lacks Full Disk Access to ~/.Trash (TCC)
        log(f'TRASH-SKIP-ROOT {root} reason=not-readable-by-launchd'); return []
    for e in trash_entries:
        if not re.fullmatch(r'(?:pr[0-9]+-|wt-|heydonna-|tmp[-.]clone[-.])[A-Za-z0-9_. -]+', e.name):
            continue
        p = e.path
        try:
            st = os.lstat(p)
            reason = None
            if rp(p) != p or os.path.islink(p) or not e.is_dir(follow_symlinks=False) or st.st_uid != os.getuid():
                reason = 'unsafe-path-or-owner'
            elif in_use(p, cwds) or any(o == p or o.startswith(p + '/') for o in opens):
                reason = 'in-use'
            elif not os.path.isdir(os.path.join(p, '.git')):
                reason = 'moved-worktree-or-not-verifiable-clone'
            else:
                rc, top = git(p, 'rev-parse', '--show-toplevel')
                reason = 'git-root-mismatch' if rc or rp(top.strip()) != p else clone_state(p)
            if reason:
                log(f'TRASH-REPO-SKIP {p} reason={reason}'); continue
            size = du_bytes(p)
            log(f'TRASH-REPO-{"DELETE" if apply else "WOULD-DELETE"} {p} bytes={size}')
            if apply:
                now = os.lstat(p)
                if (st.st_dev, st.st_ino) != (now.st_dev, now.st_ino) or clone_state(p):
                    log(f'TRASH-REPO-SKIP {p} reason=revalidation-failed'); continue
                subprocess.run(['/bin/rm', '-rf', '--', p], check=True)
                if os.path.lexists(p):
                    continue
            freed += size; count += 1
        except FileNotFoundError:
            continue
    log(f'TRASH-REPO {"APPLY" if apply else "DRY-RUN"} bytes={freed} targets={count}')
    return freed, count


def approved_open_prs():
    """Read every page; any missing or malformed page makes cleanup unavailable."""
    prs, seen = [], set()
    for page in range(1, 101):
        url = f'repos/heydonna-app/heydonna-app/pulls?state=open&per_page=100&page={page}'
        reason = 'unknown failure'
        for attempt in range(3):
            try:
                result = subprocess.run(['gh', 'api', url], capture_output=True, text=True,
                                        errors='replace', timeout=90)
                if result.returncode:
                    reason = f'gh rc={result.returncode}'
                else:
                    data = json.loads(result.stdout)
                    if not isinstance(data, list) or len(data) > 100:
                        raise ValueError('invalid page shape')
                    break
            except subprocess.TimeoutExpired:
                reason = 'timeout'
            except OSError as exc:
                reason = type(exc).__name__
            except ValueError:
                reason = 'invalid JSON or page shape'
            if attempt < 2:
                time.sleep(2 ** attempt)
        else:
            raise RuntimeError(f'Cannot establish open-PR protections: page {page}: {reason}')
        for pr in data:
            if (not isinstance(pr, dict) or type(pr.get('number')) is not int
                    or pr['number'] <= 0 or pr['number'] in seen
                    or not isinstance(pr.get('head'), dict)
                    or not isinstance(pr['head'].get('ref'), str) or not pr['head']['ref']
                    or 'body' not in pr or not isinstance(pr['body'], (str, type(None)))
                    or pr.get('state') != 'open'):
                raise RuntimeError(f'Cannot establish open-PR protections: invalid page {page} entry')
            seen.add(pr['number'])
            prs.append({'number': pr['number'], 'headRefName': pr['head']['ref'],
                        'body': pr['body'] or ''})
        if len(data) < 100:
            return prs
    raise RuntimeError('Cannot establish open-PR protections: page limit reached')


def approved_cleanup(apply=False, pr_file=None):
    """2026-10-20: conservative Trash-only LRU, preserving rescoring and PR evidence.

    Deliberately replaces the broad temporary-directory sweep. A live scratchpad
    alone is not a veto for a clean idle clone; cwd/open files still are.
    """
    if pr_file:
        if apply:
            raise RuntimeError('Cannot establish open-PR protections: snapshot is not live')
        with open(pr_file) as f:
            prs = json.load(f)
    else:
        prs = approved_open_prs()
    numbers = {str(p['number']) for p in prs} | {'10354', '10518'}
    bodies = '\n'.join(p.get('body', '') for p in prs)
    cwds, opens = cwd_paths(), open_file_paths()
    branches = {p.get('headRefName') for p in prs}
    protected = re.compile(r'bench|report|output|rescor|customer|transcript|evidence|final-|\.(docx?|pdf|mp3|mp4|wav|m4a|webm|flac|jsonl)$', re.I)
    candidates = []
    for p in glob.glob(os.path.join(CODEX_DIR, '*', '*')):
        if os.path.isfile(os.path.join(p, '.git')):
            candidates.append((p, 3 * 86400, 'codex-worktree'))
    # Temporary clones and customer scratchpads are outside this cleanup scope.
    for slot in glob.glob(os.path.join(PROJECTS, 'heydonna-app-30[0-9][0-9]')):
        # Never modify any content of a dirty/unpushed slot, even ignored logs.
        if clone_state(slot):
            log(f'SKIP {slot} reason=dirty-or-unpushed-slot')
            continue
        for pattern in ('.qa-*', 'logs', 'bench-scratch*'):
            candidates.extend((p, 3 * 86400, 'slot-scratch') for p in glob.glob(os.path.join(slot, pattern)))
    candidates.extend((p, GH_CACHE_MAX_AGE_S, 'gh-cache') for p in glob.glob(os.path.join(HOME, '.cache/gh/*')))
    moved = []
    for raw, age, category in candidates:
        p = rp(raw)
        if p != raw or os.path.islink(raw) or not os.path.exists(p):
            continue
        if p in ('/', HOME, PROJECTS) or p in known_repos():
            continue
        if any(n in re.findall(r'\d+', p) for n in numbers) or p in bodies:
            log(f'SKIP {p} reason=open-PR-evidence'); continue
        if in_use(p, cwds) or any(o == p or o.startswith(p + '/') for o in opens):
            continue
        if os.path.isdir(p):
            recent, size = tree_scan(p, time.time() - age)
        else:
            st = os.stat(p); recent, size = st.st_mtime > time.time() - age, st.st_blocks * 512
        if recent:
            continue
        # Inspect every name, not just a shallow prefix; output/report trees are never removed.
        keep = protected.search(os.path.basename(p))
        for root, dirs, files in os.walk(p):
            if any(protected.search(n) or SWEEP_PMOPS.match(n) for n in dirs + files):
                keep = True; break
            dirs[:] = [d for d in dirs if d not in {'.git', 'node_modules', '.next', '.venv'}]
        if keep:
            log(f'SKIP {p} reason=protected-content'); continue
        is_repo = os.path.lexists(os.path.join(p, '.git'))
        if category in ('scratch-clone', 'codex-worktree'):
            rc, branch = git(p, 'branch', '--show-current')
            if rc or branch.strip() in branches:
                log(f'SKIP {p} reason=open-PR-branch'); continue
            if not is_repo or clone_state(p):
                log(f'SKIP {p} reason=dirty-or-unpushed-worktree'); continue
        elif is_repo or any('.git' in ds or '.git' in fs for _, ds, fs in os.walk(p)):
            continue
        if category == 'gh-cache':
            # Regenerable gh cache (run-log zips): delete directly; Trash would keep the bytes on disk forever.
            log(f'{"RM" if apply else "WOULD-RM"} category=gh-cache bytes={size} path={p}')
            if apply and p.startswith(os.path.join(HOME, '.cache/gh/')):
                subprocess.run(['/bin/rm', '-rf', '--', p], check=False)
                if not os.path.lexists(p):
                    note_reclaimed('gh-cache', size)
            continue
        log(f'{"DELETE" if apply else "WOULD-DELETE"} category={category} bytes={size} path={p}')
        if apply:
            # Recheck repository state immediately before deleting the exact target.
            if is_repo and clone_state(p):
                continue
        moved.append({'path': p, 'category': category, 'bytes': size})
    if apply:
        for item in moved:
            p = item['path']
            if not os.path.exists(p):
                continue
            if os.path.lexists(os.path.join(p, '.git')) and clone_state(p):
                log(f'SKIP {p} reason=repository-changed'); continue
            # Validated temp worktrees are deleted directly; Trash kept the bytes on disk
            # (Rajiv 2026-10-24, C0ALZJHGE49 thread 1792810196.518629, ts 1792810325.790539).
            # 2026-10-24 (Rajiv DM ts 1792857068.046079): clean+pushed registered worktrees (codex/tmp) go via
            # `git worktree remove --force` + prune; standalone /tmp clones are removed directly. clone_state() above
            # already vetoed dirty/unpushed; cwd/open-file, PR-branch and protected-content vetoes ran at selection.
            if os.path.isfile(os.path.join(p, '.git')) and rp(p) == p and not os.path.islink(p):
                wmain, _ = list_worktrees(p)
                if wmain and wmain != p and os.path.isdir(os.path.join(wmain, '.git')):
                    rc, out = git(wmain, 'worktree', 'remove', p)
                    if rc and os.path.lexists(p):
                        log(f'SKIP {p} reason=git-worktree-remove-failed rc={rc} {out.strip()[:120]}'); continue
                    git(wmain, 'worktree', 'prune')
                    if not os.path.lexists(p):
                        note_reclaimed(item['category'], item['bytes'])
                        log(f'RM category={item["category"]} bytes={item["bytes"]} path={p} via=git-worktree-remove')
                        continue
                log(f'SKIP {p} reason=unverifiable-worktree-owner'); continue
            if direct_rm_ok(p):
                subprocess.run(['/bin/rm', '-rf', '--', p], check=False)
                if not os.path.lexists(p):
                    note_reclaimed(item['category'], item['bytes'])
                    log(f'RM category={item["category"]} bytes={item["bytes"]} path={p}')
                continue
            if rp(p) != p or not approved_cleanup_target(p):
                log(f'SKIP {p} reason=unsafe-delete-target'); continue
            delete_direct(p)
    log(f'Cleanup: {len(moved)} targets; {sum(x["bytes"] for x in moved)/2**30:.2f} GiB deleted directly')
    return moved


# The manifest is private, append-only ownership evidence; unrecorded Trash is never purged.
STATE = os.path.join(HOME, '.claude/state')
MANIFEST = os.path.join(STATE, 'cleanup-trash-manifest.jsonl')


def direct_rm_ok(path):
    """Only exact validated temp-tree targets (never HOME, projects or a temp root itself)."""
    r = rp(path)
    if r != path or os.path.islink(path):
        return False
    if os.path.dirname(r) == '/private/tmp' and tmp_worktree_path(r):
        return os.path.lexists(os.path.join(r, '.git')) and clone_state(r) is None
    return False


def approved_cleanup_target(path):
    """Exact eligible target roots used by approved_cleanup/archive_sessions."""
    roots = [CODEX_DIR, os.path.join(HOME, '.cache/gh'), os.path.join(HOME, '.claude/projects'),
             os.path.join(HOME, '.codex/sessions')]
    roots += [os.path.join(PROJECTS, f'heydonna-app-300{i}') for i in range(1, 9)]
    return any(path.startswith(root + os.sep) for root in roots)


def delete_direct(path):
    """Directly delete a previously eligibility-checked target after a fresh path-boundary check."""
    real = rp(path)
    if (real != path or not approved_cleanup_target(real) or real in ('/', HOME, PROJECTS)
            or os.path.islink(path)):
        raise ValueError(f'unsafe direct-delete target: {path}')
    if os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)
    log(f'DELETED-DIRECTLY {path}')


def purge_owned_trash(apply, retention=86400):
    trash = '/Users/rajiv/.Trash'
    assert HOME == '/Users/rajiv' and rp(trash) == trash and not os.path.islink(trash)
    if not os.path.exists(MANIFEST):
        log('Owned Trash retention: 0 manifest entries'); return
    count = 0
    for line in open(MANIFEST):
        try:
            row = json.loads(line); p = row['path']; st = os.lstat(p)
            # Dedicated guards own remote retention and disposable repository verification.
            if REMOTE_ARTIFACT.fullmatch(os.path.basename(p)) or os.path.lexists(os.path.join(p, '.git')):
                continue
            if os.path.dirname(p) != trash or rp(p) != p or os.path.islink(p): continue
            if (st.st_dev, st.st_ino) != (row['dev'], row['ino']): continue
            if time.time() - row['trashed_at'] <= retention: continue
            if tree_scan(p, time.time() - retention)[0] if os.path.isdir(p) else st.st_mtime > time.time() - retention: continue
            log(f'{"PURGE" if apply else "WOULD-PURGE"} owned-trash={p}')
            if apply:
                # Only this exact, manifest-owned direct child of Trash is authorized.
                r = subprocess.run(['/bin/rm', '-rf', '--', p], capture_output=True, text=True, errors="replace")
                if r.returncode != 0:
                    # launchd python lacks Full Disk Access to ~/.Trash (TCC): log, never abort the run.
                    log(f'PURGE-FAILED owned-trash={p}: {r.stderr.strip()[:200]}'); continue
            count += 1
        except (OSError, ValueError, KeyError, TypeError):
            continue
    log(f'Owned Trash retention: eligible={count}')


def archive_sessions(apply):
    import hashlib, tarfile
    stamp = os.path.join(STATE, 'cleanup-archive-daily.stamp')
    if os.path.exists(stamp) and time.time() - os.stat(stamp).st_mtime < 86400:
        log('Archive: daily guard skipped'); return
    cutoff = time.time() - 7 * 86400
    opens = open_file_paths()
    live = live_session_ids()
    rows = {}
    for base, pattern in ((os.path.join(HOME, '.claude/projects'), '*.jsonl'),
                          (os.path.join(HOME, '.codex/sessions'), '*')):
        for root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
            for name in files:
                import fnmatch
                p = os.path.join(root, name)
                if not fnmatch.fnmatch(name, pattern) or name.startswith('pm-ops.db'): continue
                if rp(p) != p or p in opens or name[:8] in live: continue
                st = os.lstat(p)
                if not __import__('stat').S_ISREG(st.st_mode) or st.st_mtime >= cutoff: continue
                rows[p] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    log(f'Archive: eligible={len(rows)} files; older than 7d; recent/live/open files excluded')
    if not apply: return
    os.makedirs(STATE, exist_ok=True)
    if rows:
        dest = os.path.join(HOME, 'claude-archives', 'sessions-' + time.strftime('%Y%m%d-%H%M%S') + '-' + str(os.getpid()) + '.tar.zst')
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        hashes = {}
        with open(dest, 'xb') as output:
            os.chmod(dest, 0o600)
            z = subprocess.Popen(['/opt/homebrew/bin/zstd', '-T1', '-q', '-c'], stdin=subprocess.PIPE, stdout=output)
            try:
                with tarfile.open(fileobj=z.stdin, mode='w|') as tar:
                    for p in rows:
                        with open(p, 'rb') as f:
                            hashes[p] = hashlib.file_digest(f, 'sha256').hexdigest()
                            f.seek(0); tar.addfile(tar.gettarinfo(p, arcname=os.path.relpath(p, HOME)), f)
            finally:
                z.stdin.close()
            if z.wait(): raise RuntimeError('Archive compression failed; originals retained')
            output.flush(); os.fsync(output.fileno())
        verified = {}
        z = subprocess.Popen(['/opt/homebrew/bin/zstd', '-q', '-d', '-c', dest], stdout=subprocess.PIPE)
        with tarfile.open(fileobj=z.stdout, mode='r|') as tar:
            for member in tar:
                if not member.isfile(): raise RuntimeError('Unexpected archive member')
                f = tar.extractfile(member)
                verified[os.path.join(HOME, member.name)] = hashlib.file_digest(f, 'sha256').hexdigest()
        z.stdout.close()
        if z.wait() or verified != hashes: raise RuntimeError('Archive verification failed; originals retained')
        log(f'Archive verified: {dest} files={len(verified)} sha256 matched')
        # Recheck identity, time, open handles and bytes immediately before each move.
        opens = open_file_paths()
        for p, original in rows.items():
            st = os.lstat(p)
            if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != original or p in opens: continue
            if st.st_mtime >= time.time() - 86400: continue
            with open(p, 'rb') as f:
                if hashlib.file_digest(f, 'sha256').hexdigest() != hashes[p]: continue
            delete_direct(p)
    with open(stamp, 'w') as f: f.write(str(time.time()))


def daily_docker(apply):
    stamp = os.path.join(STATE, 'cleanup-docker-daily.stamp')
    if os.path.exists(stamp) and time.time() - os.stat(stamp).st_mtime < 86400:
        log('Docker: daily guard skipped'); return
    log('Docker: daily dangling-image prune only; no containers, volumes or build evidence')
    if not apply or not shutil.which('docker'): return
    r = subprocess.run(['docker', 'image', 'prune', '-f', '--filter', 'until=168h'], capture_output=True, text=True, errors="replace", timeout=120)
    log(f'Docker prune rc={r.returncode} {r.stdout.strip()} {r.stderr.strip()}')
    # Stamp attempts too: a stopped daemon must not get hammered every ten minutes.
    with open(stamp, 'w') as f: f.write(str(time.time()))


# --- 2026-10-24: dead/idle session scratchpad worktrees, Next caches, low-free tier ---
SESSION_UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
CLAUDE_TMP = '/private/tmp/claude-501'


def process_refs_text():
    r = subprocess.run(['ps', '-axo', 'command='], capture_output=True, text=True, errors="replace", timeout=60)
    return r.stdout


PROXY_RUN_MANIFEST_GRACE_S = 120  # PM 2026-11-20 (Rajiv: clones not linked to an active issue/PR are removed): a lane launched < 2 min ago has
# its active/ dir before its manifest.json, and that window (a minute or more) vetoed every candidate whenever a lane was launching.
_GRACE_LOGGED = set()
PROXY_RUN_STALE_LOCK_S = 6 * 3600  # 2026-11-30 (Rajiv C0ALZJHGE49 ts 1796056690.441219 "update the cleanup script"): a manifest-less launch lock this old is not a live lane
_PS_CACHE = {'at': 0.0, 'text': ''}


def recent_process_refs_text(max_age_s=60):
    """process_refs_text(), reused for up to max_age_s: one ps per scan instead of one per candidate."""
    now = time.time()
    if now - _PS_CACHE['at'] > max_age_s:
        _PS_CACHE['text'], _PS_CACHE['at'] = process_refs_text(), now
    return _PS_CACHE['text']


def stale_launch_lock(run_dir, youngest_age_s):
    """True only for a manifest-less run dir that is a leaked launch lock: EVERY timestamp older than PROXY_RUN_STALE_LOCK_S (a
    future-dated one never qualifies), active/ holds nothing but its token (a queued launch also has launch.json, a started one has
    a manifest.json) and no live process names the run. One such dir (proxy-claude-test-20261130T041152Z-43383, 13h old) made
    live_proxy_reference fail closed for every candidate, so the sweep skipped all 3313 of them. Any doubt keeps the fail-closed answer."""
    if youngest_age_s < PROXY_RUN_STALE_LOCK_S:
        return False
    try:
        if {e.name for e in os.scandir(run_dir / 'active')} != {'token'}:
            return False
        return run_dir.name not in recent_process_refs_text()
    except (OSError, subprocess.SubprocessError):
        return False


def proxy_run_dir_age_s(run_dir, now):
    """(youngest, oldest) age in seconds over the birth/modification times of the dir and its active/ marker. Callers treat the dir as
    fresh only when ALL of them are inside the grace window, so any sign of age or of an unexplained (future) time counts against it.
    A stat failure raises OSError, which the caller turns into fail-closed."""
    ages = []
    for p in (run_dir, run_dir / 'active'):
        st = p.stat()
        ages += [now - t for t in (getattr(st, 'st_birthtime', None), st.st_mtime) if t is not None]
    return min(ages), max(ages)


_TMUX_CACHE = {'at': 0.0, 'names': set()}


def tmux_window_names(max_age_s=30):
    """Names of every tmux window (cached briefly: one tmux call per scan, not per candidate). No tmux server is a normal state (empty
    set); a missing/failed/timed-out tmux is not, and raises OSError so the caller fails closed."""
    now = time.time()
    if now - _TMUX_CACHE['at'] <= max_age_s:
        return _TMUX_CACHE['names']
    try:
        r = subprocess.run(['tmux', 'list-windows', '-a', '-F', '#{window_name}'],
                           capture_output=True, text=True, errors='replace', timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise OSError('tmux list-windows timed out') from exc
    if r.returncode != 0:
        if 'no server running' not in r.stderr.lower() and 'no sessions' not in r.stderr.lower():
            raise OSError(f'tmux list-windows rc={r.returncode}')
        names = set()
    else:
        names = set(r.stdout.splitlines())
    _TMUX_CACHE['names'], _TMUX_CACHE['at'] = names, now
    return names


def manifestless_run_liveness(name):
    """'live' when a tmux window (launcher names it px-<name without proxy->) or a process argv names the run, else 'dead'. 2026-12-06
    (PM): a queued launch has active/launch.json but no manifest.json, and one such dir (proxy-pm-15407abi3, queued two days earlier,
    never started) failed live_proxy_reference closed for all 3630 candidates. Cannot tell (tmux or ps failed) raises OSError: fail closed."""
    window = 'px-' + (name[len('proxy-'):] if name.startswith('proxy-') else name)
    if window in tmux_window_names():
        return 'live'
    try:
        ps_text = recent_process_refs_text()
    except subprocess.SubprocessError as exc:
        raise OSError('ps failed') from exc
    if re.search(r'(?<![\w.-])' + re.escape(name) + r'(?![\w.-])', ps_text):
        return 'live'
    return 'dead'


def launch_scope_cwd(run_dir):
    """cwd named by a live manifest-less run's active/launch.json, or None when there is no launch record. An unreadable or invalid
    record raises ValueError (fail closed)."""
    try:
        raw = (run_dir / 'active' / 'launch.json').read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    spec = json.loads(raw)
    if (not isinstance(spec, dict) or spec.get('name') != run_dir.name
            or not isinstance(spec.get('cwd'), str) or not os.path.isabs(spec['cwd'])):
        raise ValueError('launch scope unavailable')
    return spec['cwd']


def live_proxy_reference(path, now=None):
    """Fail closed when recent proxy transcripts or active run-state name this worktree. One exception (PM 2026-11-20): an active run
    dir with NO manifest.json yet is ignored while it is under PROXY_RUN_MANIFEST_GRACE_S old, and only after the transcript scan
    above found no transcript naming this path. An older manifest-less dir, an unreadable/partial manifest or any other error still
    keeps the candidate."""
    now = time.time() if now is None else now
    cutoff = now - 3 * 3600
    source = 'proxy-transcript-scan'
    try:
        for transcript in glob.glob('/tmp/proxy-agent/*.jsonl'):
            if os.stat(transcript).st_mtime < cutoff:
                continue
            with open(transcript, 'r', encoding='utf-8', errors='replace') as stream:
                if path in stream.read():
                    return True
        source = 'proxy-run-state'
        state_root = Path(os.environ.get('PROXY_AGENT_RUN_STATE_DIR', os.path.expanduser('~/.local/state/proxy-agent-runs')))
        if not state_root.exists():
            return False
        for run_dir in state_root.iterdir():
            active = run_dir / 'active'
            if not active.is_dir():
                continue
            try:
                raw = (run_dir / 'manifest.json').read_text(encoding='utf-8')
            except FileNotFoundError:
                youngest, oldest = proxy_run_dir_age_s(run_dir, now)
                if youngest >= -2.0 and oldest < PROXY_RUN_MANIFEST_GRACE_S:  # 2s of slack: a dir created while this scan runs is also "just launched"
                    if str(run_dir) not in _GRACE_LOGGED:
                        _GRACE_LOGGED.add(str(run_dir))
                        log(f'PROXY-RUN-STATE ignoring manifest-less run dir {run_dir.name} age={max(oldest, 0):.0f}s (<{PROXY_RUN_MANIFEST_GRACE_S}s, no transcript names the candidate)', echo=False)
                    continue
                if stale_launch_lock(run_dir, youngest):
                    if str(run_dir) not in _GRACE_LOGGED:
                        _GRACE_LOGGED.add(str(run_dir))
                        log(f'PROXY-RUN-STATE ignoring stale launch lock {run_dir.name} age={youngest/3600:.1f}h (no manifest, active/ holds only its token, no live process names it)', echo=False)
                    continue
                if manifestless_run_liveness(run_dir.name) == 'dead':
                    if str(run_dir) not in _GRACE_LOGGED:
                        _GRACE_LOGGED.add(str(run_dir))
                        log(f'PROXY-RUN-STATE ignoring dead manifest-less run dir {run_dir.name} (no tmux window, no process names it)', echo=False)
                    continue
                # Live but not yet manifested: its launch record is the only scope. No readable record = scope unknown = keep the candidate.
                cwd = launch_scope_cwd(run_dir)
                if cwd is None or cwd == path or cwd.startswith(path + os.sep):
                    return True
                continue
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError('manifest is not an object')
            cwd = data.get('cwd')
            if not isinstance(cwd, str) or not cwd:
                raise ValueError('manifest cwd unavailable')
            if cwd == path or cwd.startswith(path + os.sep):
                return True
    except (OSError, ValueError, TypeError) as exc:
        # An unreadable source can name any candidate. Retain this candidate,
        # but let the caller continue checking other candidates and cleanup tiers.
        log(f'SKIP {path} reason=proxy-liveness-unknown source={source} error={type(exc).__name__}')
        return True
    return False


def session_dead(sid, path, cwds, opens, ps_text, now):
    """Dead = no process references the id (cwd, open file, argv, live ~/.claude/sessions pid) AND the
    transcript has had no write for > DEAD_SESSION_IDLE_S AND nothing under the session dir is newer."""
    if sid in ps_text:
        return False, 'process-argv-references-id'
    pre = path + os.sep
    if any(c == path or c.startswith(pre) for c in cwds):
        return False, 'process-cwd-in-session'
    if any(o == path or o.startswith(pre) for o in opens):
        return False, 'process-open-file-in-session'
    for f in glob.glob(os.path.join(SESSIONS_DIR, '*.json')):
        try:
            d = json.load(open(f))
            if str(d.get('sessionId', '')) == sid:
                os.kill(int(d['pid']), 0)
                return False, 'live-session-pid'
        except (OSError, ValueError, KeyError, TypeError):
            pass
    newest = 0
    for t in glob.glob(os.path.join(PROJ_TRANSCRIPTS, '*', sid + '.jsonl')):
        try:
            newest = max(newest, os.stat(t).st_mtime)
        except OSError:
            pass
    if newest and now - newest <= DEAD_SESSION_IDLE_S:
        return False, f'transcript-written-{(now-newest)/60:.0f}min-ago'
    recent, _ = tree_scan(path, now - DEAD_SESSION_IDLE_S)
    if recent:
        return False, 'session-dir-modified-recently'
    return True, 'dead' if newest else 'dead(no-transcript)'


def find_repo_roots(base, maxdepth=6):
    """Repo roots (dir containing .git file or dir) under base; never descends into a repo."""
    out, b = [], base.count(os.sep)
    for root, dirs, files in os.walk(base, followlinks=False):
        if root.count(os.sep) - b > maxdepth:
            dirs[:] = []; continue
        if '.git' in dirs or '.git' in files:
            out.append(root); dirs[:] = []; continue
        dirs[:] = [d for d in dirs if d not in SWEEP_WALK_PRUNE and not os.path.islink(os.path.join(root, d))]
    return out


def scratch_repo_state(path):
    """None when clean with HEAD reachable from a remote; else a reason. Linked worktrees judge HEAD only
    (the shared repo's other branches are not theirs); standalone clones use the strict clone_state."""
    if os.path.isdir(os.path.join(path, '.git')):
        return clone_state(path)
    r = subprocess.run(['git', '--no-optional-locks', '-C', path, 'status', '--porcelain'], capture_output=True, text=True, errors="replace", timeout=120)
    if r.returncode != 0:
        return 'status-failed'
    if r.stdout.strip():
        return 'dirty'
    rc, out = git(path, 'branch', '-r', '--contains', 'HEAD')
    if rc != 0:
        return 'git-invalid'
    if not out.strip():
        return 'HEAD-not-in-remote'
    return None


def remove_scratch_repo(path, session_dir):
    p = rp(path)
    if (p != path or os.path.islink(path) or not p.startswith(session_dir + os.sep)
            or not p.startswith(CLAUDE_TMP + os.sep) or os.lstat(p).st_uid != os.getuid()):
        log(f'SKIP {path} reason=unsafe-scratch-target'); return False
    common = None
    if os.path.isfile(os.path.join(p, '.git')):
        rc, out = git(p, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        if rc == 0 and out.strip():
            common = os.path.dirname(out.strip().rstrip('/')) if out.strip().endswith('/.git') else None
        if not common or not os.path.isdir(common):
            log(f'SKIP {p} reason=unverifiable-worktree-owner'); return False
        rc, _ = git(common, 'worktree', 'remove', p)
        if rc:
            log(f'SKIP {p} reason=git-worktree-remove-failed'); return False
    if os.path.lexists(p):
        r = subprocess.run(['/bin/rm', '-rf', '--', p], capture_output=True, text=True, errors="replace")
        if r.returncode and os.path.exists(p):
            log(f'SKIP {p} reason=rm-failed {r.stderr.strip()[:120]}'); return False
    if common and os.path.isdir(common):
        git(common, 'worktree', 'prune')
    return not os.path.lexists(p)


def reclaim_dead_scratchpads(apply):
    """Remove clean, remote-reachable worktrees/clones inside dead sessions' dirs under /tmp/claude-501;
    report everything else (dirty/unpushed/live)."""
    t0, now = time.time(), time.time()
    cwds, opens = cwd_paths(), open_file_paths()
    ps_text = process_refs_text()
    mode = 'APPLY' if apply else 'DRY-RUN'
    freed, n, kept, live = 0, 0, [], 0
    for sd in sorted(glob.glob(os.path.join(CLAUDE_TMP, '-*', '*'))):
        sid = os.path.basename(sd)
        if not SESSION_UUID.match(sid) or os.path.islink(sd) or not os.path.isdir(sd) or rp(sd) != sd:
            continue
        if time.time() - t0 > SCRATCH_DEADLINE_S:
            log('SCRATCH TIMED-OUT'); break
        dead, why = session_dead(sid, sd, cwds, opens, ps_text, now)
        if not dead:
            live += 1
            log(f'SCRATCH-LIVE {sd} reason={why}; live session scratchpad protected', echo=False)
            continue
        for repo in find_repo_roots(sd):
            if in_use(repo, cwds) or any(o == repo or o.startswith(repo + os.sep) for o in opens):
                kept.append((repo, 'in-use')); continue
            if not dead:  # idle repo inside a live session: nothing in it written for > 60 min
                if tree_scan(repo, now - DEAD_SESSION_IDLE_S)[0] or last_used(repo) > now - DEAD_SESSION_IDLE_S:
                    kept.append((repo, 'recent')); continue
                why = 'idle>60min-in-live-session'
            st = scratch_repo_state(repo)
            if st:
                kept.append((repo, st)); log(f'SCRATCH-KEEP {repo} reason={st}'); note_skip(repo, st); continue
            size = du_bytes(repo)
            if not apply:
                log(f'SCRATCH-WOULD-DELETE {repo} size={size/2**20:.0f}MiB session={sid[:8]} {why}')
                freed += size; n += 1; continue
            # revalidate right before deleting
            c2, o2 = cwd_paths(), open_file_paths()
            if in_use(repo, c2) or any(o == repo or o.startswith(repo + os.sep) for o in o2) or scratch_repo_state(repo):
                log(f'SCRATCH-SKIP {repo} reason=revalidation-failed'); continue
            ok = remove_scratch_repo(repo, sd)
            log(f'SCRATCH-DELETE {repo} size={size/2**20:.0f}MiB session={sid[:8]} {why} ok={ok}')
            if ok:
                freed += size; n += 1; note_reclaimed('dead-scratchpad-worktrees', size)
    log(f'SCRATCH {mode} done {"freed" if apply else "would free"} {freed/2**30:.2f} GiB across {n} repos; live_sessions_skipped={live} kept={len(kept)} free now {free_frac()*100:.1f}%')
    return kept


# --- 2026-11-16: extra LRU tiers (Rajiv OK'd the LRU extension 16 Nov after a 95%-full / 0.0 GiB-reclaimed alert) ---
#   1 ~/.claude/projects/**/*.jsonl idle > 14d      2 ~/.claude/scratchpad idle > 24h (was 7d, 2026-11-30)
#   3 ~/.heydonna QA evidence idle > 7d             4 top /tmp items: diagnosis, plus ended-session claude-501 scratchpad residue
#   5 ~/claude-archives top-level entries idle > 7d (added 2026-11-16, Rajiv "Ok lru 7d"; Trash only, .git* kept)
#   6 ~/.claude/file-history session dirs idle > 7d (added 2026-11-30, Rajiv "ok" C0ALZJHGE49 thread 1796055757.510789, ts 1796056639.061799; Trash only)
# 2026-11-30 (Rajiv ts 1796056690.441219 "update the cleanup script"): tier 2 now ages at 24h and detaches clean+pushed worktrees itself
# (git worktree remove, never rm); tier 6 is new. Tier 1 (session transcripts) stays report-only forever.
# Deletion only runs under --apply AND when ~/.claude/state/lru-extra-tiers-approved exists (PM creates it after Rajiv
# has seen the dry-run table); otherwise every tier only reports. `--tiers-report` prints the table and never deletes.
TIER1_AGE_S = 14 * 86400
TIER2_AGE_S = 24 * 3600  # 2026-11-30 Rajiv (ts 1796056639.061799): scratchpad dirs of ended sessions go after 24h (was 7d)
TIER3_AGE_S = 7 * 86400
TIER6_AGE_S = 7 * 86400  # 2026-11-30 Rajiv (ts 1796056639.061799): ~/.claude/file-history older than 7 days
TIER6_APPLY_DEADLINE_S = 120  # per run; the remainder goes on the next 30-min tier cycle
FILE_HISTORY_DIR = os.path.join(HOME, '.claude', 'file-history')
TIER5_AGE_S = 7 * 86400  # 2026-11-16 Rajiv "Ok lru 7d" (DM D0AMF0XE6TS thread 1794842299.117969, ts 1794842918.582489)
ARCHIVES_DIR = os.path.join(HOME, 'claude-archives')
ARCHIVE_KEEP_NAME = re.compile(r'^(\.git(ignore|attributes|modules)?|chats|sessions-[0-9]{8}-[0-9]{6}-[0-9]+\.tar\.zst)$')  # sessions-*.tar.zst: archived full session histories (archive_sessions output); kept pending Rajiv (PM 2026-11-16 16:25Z)  # .git*: repo metadata of ~/claude-archives itself; chats: read by the recall skill (recall.py EXPORT_DIR, PM stop-change 2026-11-16). Never trashed
TIER_DEADLINE_S = 90  # per tier; the launchd cycle is 600s and the run holds the cleanup flock
TIER_INTERVAL_S = 1800
TIER_APPROVAL = os.path.join(STATE, 'lru-extra-tiers-approved')
TIER_STAMP = os.path.join(STATE, 'lru-extra-tiers.stamp')
SCRATCHPAD_DIR = os.path.join(HOME, '.claude', 'scratchpad')
TRASH_BIN = os.path.join(HOME, '.local', 'bin', 'trash')
GH_REPO = 'heydonna-app/heydonna-app'
UUID_ANY = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
# The running PM session is never touched; add more with LRU_PROTECT_SESSIONS=<uuid>,<uuid>.
PROTECTED_SESSION_IDS = {'3bf6a187-8aed-4e4e-86df-b5ad112a0c42'} | {
    s.strip() for s in os.environ.get('LRU_PROTECT_SESSIONS', '').split(',') if s.strip()}
TIER_RECLAIM = {'TRASH', 'DELETE', 'DELETE-DIR', 'PRUNE-BULK'}
TIER_ROWS = []  # (path, tier, bytes, reason, action)
_GH_STATE = {}


def tier_row(path, tier, nbytes, reason, action):
    TIER_ROWS.append((path, tier, int(nbytes), reason, action))


def _gib(n):
    return n / 2**30


def _short(path):
    return '~' + path[len(HOME):] if path.startswith(HOME + os.sep) else path


def _age_days(ts, now):
    return (now - ts) / 86400


def gh_item_state(number, timeout=45, repo=None):
    """('PR'|'ISSUE', 'OPEN'|'MERGED'|'CLOSED'), ('NONE', ...) when neither exists, or ('UNAVAILABLE', reason).
    Never guesses: any lookup failure is UNAVAILABLE and callers keep the item.
    repo=None is GH_REPO; 2026-11-20: cleanup_unlinked_clones resolves clones of other GitHub repos with repo='owner/name'."""
    key = number if repo in (None, GH_REPO) else (repo, number)
    if key in _GH_STATE:
        return _GH_STATE[key]
    res = None
    for kind in ('pr', 'issue'):
        try:
            r = subprocess.run(['gh', kind, 'view', str(number), '--repo', repo or GH_REPO, '--json', 'state'],
                               capture_output=True, text=True, errors='replace', timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            res = ('UNAVAILABLE', f'gh {kind} view {number}: {type(exc).__name__}'); break
        if r.returncode == 0:
            try:
                res = (kind.upper() if kind == 'pr' else 'ISSUE', str(json.loads(r.stdout).get('state', '')).upper() or 'UNKNOWN')
            except (ValueError, AttributeError):
                res = ('UNAVAILABLE', f'gh {kind} view {number}: unparsable')
            break
        if 'Could not resolve' not in r.stderr:
            res = ('UNAVAILABLE', f'gh {kind} view {number}: rc={r.returncode} {r.stderr.strip()[:80]}'); break
    _GH_STATE[key] = res or ('NONE', 'not a PR or issue')
    return _GH_STATE[key]


def trash_owned(path, roots):
    """Move ONE exact user/workspace path to Trash (never rm) and record ownership so purge_owned_trash can age it
    out after 24h. Refuses anything that is not strictly inside one of `roots`. Same-volume Trash frees no space
    until that purge; if launchd cannot read ~/.Trash (TCC) the move is logged as ownership-unrecorded."""
    p = rp(path)
    if (p != path or not os.path.isabs(path) or os.path.islink(path) or p in ('/', HOME, PROJECTS)
            or p in known_repos() or not any(p.startswith(r + os.sep) for r in roots)):
        log(f'TIER-SKIP {path} reason=unsafe-trash-target'); return False
    st = os.lstat(p)
    r = subprocess.run([TRASH_BIN, p], capture_output=True, text=True, errors='replace', timeout=120)
    if r.returncode:
        log(f'TIER-TRASH-FAILED {p}: {r.stderr.strip()[:160]}'); return False
    row = {'path': None, 'source': p, 'trashed_at': time.time(), 'dev': st.st_dev, 'ino': st.st_ino}
    trash = os.path.join(HOME, '.Trash')
    try:
        for e in os.scandir(trash):
            s = e.stat(follow_symlinks=False)
            if (s.st_dev, s.st_ino) == (st.st_dev, st.st_ino):
                row['path'] = e.path
                break
    except OSError as exc:
        log(f'TIER-TRASH-OWNERSHIP-UNRECORDED {p} reason={type(exc).__name__}; stays in Trash until purged by hand')
        return True
    if row['path']:
        os.makedirs(STATE, exist_ok=True)
        with open(MANIFEST, 'a') as f:
            f.write(json.dumps(row) + '\n')
    else:
        log(f'TIER-TRASH-OWNERSHIP-UNRECORDED {p} reason=trash-entry-not-found')
    log(f'TIER-TRASHED {p} bytes_dev_ino={st.st_dev}:{st.st_ino}')
    return True


def trash_owned_many(paths, roots, deadline=None, chunk=40):
    """trash_owned for many exact paths: the same guards per path, but one Trash scan per chunk (trash takes several paths).
    Ownership rows go to MANIFEST so purge_owned_trash ages them out. Returns the sources that left their place."""
    ok_paths = []
    for path in paths:
        p = rp(path)
        if (p != path or not os.path.isabs(path) or os.path.islink(path) or p in ('/', HOME, PROJECTS)
                or p in known_repos() or not any(p.startswith(r + os.sep) for r in roots)):
            log(f'TIER-SKIP {path} reason=unsafe-trash-target'); continue
        ok_paths.append(p)
    moved, trash = [], os.path.join(HOME, '.Trash')
    for i in range(0, len(ok_paths), chunk):
        if deadline is not None and time.time() > deadline:
            log(f'TIER-TRASH-DEADLINE {len(ok_paths) - i} entries left for the next cycle'); break
        by_id = {}
        for p in ok_paths[i:i + chunk]:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            by_id[(st.st_dev, st.st_ino)] = p
        if not by_id:
            continue
        srcs = list(by_id.values())
        r = subprocess.run([TRASH_BIN, *srcs], capture_output=True, text=True, errors='replace', timeout=300)
        if r.returncode:
            log(f'TIER-TRASH-FAILED chunk of {len(srcs)}: {r.stderr.strip()[:160]}')
        rows, left = [], dict(by_id)
        try:
            for e in os.scandir(trash):
                s = e.stat(follow_symlinks=False)
                src = left.pop((s.st_dev, s.st_ino), None)
                if src:
                    rows.append({'path': e.path, 'source': src, 'trashed_at': time.time(), 'dev': s.st_dev, 'ino': s.st_ino})
        except OSError as exc:
            log(f'TIER-TRASH-OWNERSHIP-UNRECORDED {len(srcs)} entries reason={type(exc).__name__}; they stay in Trash until purged by hand')
        if rows:
            os.makedirs(STATE, exist_ok=True)
            with open(MANIFEST, 'a') as f:
                for row in rows:
                    f.write(json.dumps(row) + '\n')
        moved += [src for src in srcs if not os.path.lexists(src)]
    log(f'TIER-TRASHED-MANY {len(moved)} of {len(ok_paths)} entries')
    return moved


def _session_ids_in(path):
    return set(UUID_ANY.findall(path))


def session_protected(path, live):
    ids = _session_ids_in(path)
    return bool(ids & PROTECTED_SESSION_IDS) or any(i[:8] in live for i in ids)


def tier1_old_transcripts(apply, now=None, live=None, opens=None):
    """Session transcripts idle > 14d. Never memory/ or state/, pm-ops.db*, the current/protected sessions,
    live sessions or open files. Moves to Trash (user files), never rm."""
    import stat as _st
    now = time.time() if now is None else now
    base = os.path.join(HOME, '.claude', 'projects')
    live = live_session_ids() if live is None else live
    opens = open_file_paths() if opens is None else opens
    cutoff, t0, picked = now - TIER1_AGE_S, time.time(), []
    for root, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = [d for d in dirs if d not in ('memory', 'state') and not os.path.islink(os.path.join(root, d))]
        if time.time() - t0 > TIER_DEADLINE_S:
            tier_row(base, 1, 0, 'UNAVAILABLE: tier deadline reached before the walk finished', 'SKIP'); break
        for name in files:
            if not name.endswith('.jsonl') or name.startswith('pm-ops.db'):
                continue
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not _st.S_ISREG(st.st_mode) or st.st_mtime >= cutoff or rp(p) != p:
                continue
            size, age = st.st_blocks * 512, _age_days(st.st_mtime, now)
            if session_protected(p, live):
                tier_row(p, 1, size, f'idle {age:.0f}d but current/protected/live session', 'KEEP')
            elif p in opens:
                tier_row(p, 1, size, f'idle {age:.0f}d but open by a process', 'KEEP')
            else:
                tier_row(p, 1, size, f'transcript idle {age:.0f}d > 14d', 'TRASH')
                picked.append((p, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)))
    if apply and picked:
        opens2, live2 = open_file_paths(), live_session_ids()
        for p, ident in picked:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if ((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) != ident or p in opens2
                    or session_protected(p, live2) or st.st_mtime >= cutoff):
                log(f'TIER-SKIP {p} reason=revalidation-failed'); continue
            if trash_owned(p, [base]):
                note_reclaimed('tier1-transcripts', st.st_blocks * 512)


def _tree_files(path):
    """(repos, dbs) found under path; repos = repo roots (a .git entry), dbs = pm-ops-style SQLite copies."""
    dbs = []
    for root, dirs, files in os.walk(path, followlinks=False):
        if any(PMOPS_COPY.search(n) for n in files):
            dbs.extend(os.path.join(root, n) for n in files if PMOPS_COPY.search(n))
        dirs[:] = [d for d in dirs if d not in SWEEP_WALK_PRUNE and not os.path.islink(os.path.join(root, d))]
    return find_repo_roots(path), dbs


def real_db_copies(dbs):
    """Drop SQLite debris that holds nothing worth keeping: a -wal/-shm sidecar whose main DB file is gone, and miniflare/wrangler
    local-dev state under .wrangler/. Real .db/.sqlite files (a possible pm-ops ledger copy) stay protected."""
    keep = []
    for d in dbs:
        if f'{os.sep}.wrangler{os.sep}' in d:
            continue
        m = re.match(r'(.*\.(?:db|sqlite))-(?:wal|shm)$', d)
        if m and not os.path.exists(m.group(1)):
            continue
        keep.append(d)
    return keep


def scratch_repo_pushed_state(repo):
    """scratch_repo_state plus GitHub truth (tips_pushed, as phase 1 uses): a clean worktree whose HEAD is a squash-merged PR head
    (branch deleted) is pushed. None when clean and pushed; else the reason."""
    st = scratch_repo_state(repo)
    if st != 'HEAD-not-in-remote':
        return st
    rc, head = git(repo, 'rev-parse', 'HEAD')
    return None if rc == 0 and head.strip() and tips_pushed([head.strip()], repo) else st


def remove_scratchpad_repos(p):
    """Detach every repo inside scratchpad entry p after a fresh clean+pushed check: a registered worktree via git worktree remove
    (no --force, never rm), a standalone clone needs nothing. False when any step is not provably safe, so the entry stays."""
    for r in find_repo_roots(p):
        st = scratch_repo_pushed_state(r)
        if st:
            log(f'SKIP {r} reason=scratchpad-repo-{st}'); return False
        if os.path.isfile(os.path.join(r, '.git')):
            main, _ = list_worktrees(r)
            if not main or main == r or not os.path.isdir(os.path.join(main, '.git')):
                log(f'SKIP {r} reason=unverifiable-worktree'); return False
            rc, out = git(main, 'worktree', 'remove', r)
            if rc:
                log(f'SKIP {r} reason=git-worktree-remove-failed rc={rc} {out.strip()[:120]}'); return False
            git(main, 'worktree', 'prune')
    return True


def tier2_old_scratchpad(apply, now=None, cwds=None, opens=None, ps_text=None):
    """Top-level entries of ~/.claude/scratchpad with nothing modified for > 24h (Rajiv ts 1796056639.061799; was 7d). Skips live
    holders (cwd / open file / argv), real pm-ops/SQLite DB files (orphan -wal/-shm sidecars and .wrangler dev state are debris) and
    any dirty or unpushed repo. A clean+pushed worktree inside is detached with git worktree remove (never rm), then the entry
    goes to Trash with an ownership row."""
    now = time.time() if now is None else now
    base = SCRATCHPAD_DIR
    if not os.path.isdir(base) or os.path.islink(base):
        tier_row(base, 2, 0, 'UNAVAILABLE: scratchpad dir missing or a symlink', 'SKIP'); return
    cwds = cwd_paths() if cwds is None else cwds
    opens = open_file_paths() if opens is None else opens
    ps_text = process_refs_text() if ps_text is None else ps_text
    cutoff, t0, picked = now - TIER2_AGE_S, time.time(), []
    import stat as _st
    for e in sorted(os.scandir(base), key=lambda x: x.name):
        p = e.path
        if time.time() - t0 > TIER_DEADLINE_S:
            tier_row(p, 2, 0, 'UNAVAILABLE: tier deadline reached', 'SKIP'); break
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if _st.S_ISLNK(st.st_mode) or rp(p) != p or st.st_uid != os.getuid():
            tier_row(p, 2, 0, 'symlink, unresolved or foreign-owned', 'SKIP'); continue
        isdir = _st.S_ISDIR(st.st_mode)
        recent, size = tree_scan(p, cutoff) if isdir else (st.st_mtime > cutoff, st.st_blocks * 512)
        if recent:
            continue
        age = _age_days(st.st_mtime, now)
        if in_use(p, cwds) or any(o == p or o.startswith(p + os.sep) for o in opens) or p in ps_text:
            tier_row(p, 2, size, 'live process cwd/open-file/argv', 'KEEP'); continue
        repos, dbs = _tree_files(p) if isdir else ([], [])
        dbs = real_db_copies(dbs)
        if dbs:
            tier_row(p, 2, size, f'holds {len(dbs)} SQLite/pm-ops DB copy: protected', 'KEEP'); continue
        bad = [(r, s) for r in repos for s in [scratch_repo_pushed_state(r)] if s]
        if bad:
            tier_row(p, 2, size, f'dirty/unpushed repo {_short(bad[0][0])}: {bad[0][1]}', 'KEEP'); continue
        why = f'{len(repos)} clean+pushed repo/worktree detached first, ' if repos else 'no holder, no repo/DB, '
        tier_row(p, 2, size, f'idle {age*24:.0f}h > 24h, {why}then Trash', 'TRASH')
        picked.append((p, (st.st_dev, st.st_ino), size))
    if apply and picked:
        c2, o2 = cwd_paths(), open_file_paths()
        for p, ident, size in picked:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            isdir = _st.S_ISDIR(st.st_mode)
            if ((st.st_dev, st.st_ino) != ident or in_use(p, c2) or any(o == p or o.startswith(p + os.sep) for o in o2)
                    or (tree_scan(p, cutoff)[0] if isdir else st.st_mtime > cutoff)):
                log(f'TIER-SKIP {p} reason=revalidation-failed'); continue
            if isdir and not remove_scratchpad_repos(p):
                log(f'TIER-SKIP {p} reason=repo-detach-failed'); continue
            if not os.path.lexists(p) or trash_owned(p, [base]):
                note_reclaimed('tier2-scratchpad', size)


def tier5_old_claude_archives(apply, now=None, cwds=None, opens=None, ps_text=None, base=None):
    """Top-level entries of ~/claude-archives with nothing modified for > 7d (Rajiv "Ok lru 7d", DM D0AMF0XE6TS thread
    1794842299.117969, ts 1794842918.582489). Each entry is ONE exact resolved path moved to Trash: never the archive dir
    itself, never a glob. Kept: repo metadata (.git*), symlinks / foreign-owned entries, live holders (cwd / open file /
    argv), SQLite / pm-ops DB copies, git bundles and any dirty or unpushed repo; a clean repo inside needs a PM decision."""
    import stat as _st
    now = time.time() if now is None else now
    base = ARCHIVES_DIR if base is None else base
    if (not os.path.isdir(base) or os.path.islink(base) or rp(base) != base or base in ('/', HOME, PROJECTS)
            or not base.startswith(HOME + os.sep)):
        tier_row(base, 5, 0, 'UNAVAILABLE: archive dir missing, a symlink or not a resolved path under HOME', 'SKIP'); return
    cwds = cwd_paths() if cwds is None else cwds
    opens = open_file_paths() if opens is None else opens
    ps_text = process_refs_text() if ps_text is None else ps_text
    cutoff, t0, picked = now - TIER5_AGE_S, time.time(), []
    for e in sorted(os.scandir(base), key=lambda x: x.name):
        p = e.path
        if time.time() - t0 > TIER_DEADLINE_S:
            tier_row(p, 5, 0, 'UNAVAILABLE: tier deadline reached', 'SKIP'); break
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if _st.S_ISLNK(st.st_mode) or rp(p) != p or st.st_uid != os.getuid():
            tier_row(p, 5, 0, 'symlink, unresolved or foreign-owned', 'SKIP'); continue
        if ARCHIVE_KEEP_NAME.match(e.name):
            tier_row(p, 5, 0, 'protected: archive repo metadata or chats (recall skill reads it)', 'KEEP'); continue
        isdir = _st.S_ISDIR(st.st_mode)
        recent, size = tree_scan(p, cutoff) if isdir else (st.st_mtime > cutoff, st.st_blocks * 512)
        if recent:
            continue
        age = _age_days(st.st_mtime, now)
        if in_use(p, cwds) or any(o == p or o.startswith(p + os.sep) for o in opens) or p in ps_text:
            tier_row(p, 5, size, 'live process cwd/open-file/argv', 'KEEP'); continue
        if not isdir and FLAT_KEEP_EXT.search(e.name):
            tier_row(p, 5, size, 'SQLite/pm-ops DB copy or git bundle: protected', 'KEEP'); continue
        repos, dbs = _tree_files(p) if isdir else ([], [])
        if dbs:
            tier_row(p, 5, size, f'holds {len(dbs)} SQLite/pm-ops DB copy: protected', 'KEEP'); continue
        bad = [(r, s) for r in repos for s in [scratch_repo_state(r)] if s]
        if bad:
            tier_row(p, 5, size, f'dirty/unpushed repo {_short(bad[0][0])}: {bad[0][1]}', 'KEEP'); continue
        if repos:
            tier_row(p, 5, size, f'{len(repos)} clean+pushed repo/worktree inside: removal needs a PM decision', 'HOLD-PM'); continue
        tier_row(p, 5, size, f'idle {age:.0f}d > 7d, no holder, no repo/DB', 'TRASH')
        picked.append((p, (st.st_dev, st.st_ino), size))
    if apply and picked:
        c2, o2 = cwd_paths(), open_file_paths()
        for p, ident, size in picked:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            isdir = _st.S_ISDIR(st.st_mode)
            if ((st.st_dev, st.st_ino) != ident or in_use(p, c2) or any(o == p or o.startswith(p + os.sep) for o in o2)
                    or (tree_scan(p, cutoff)[0] if isdir else st.st_mtime > cutoff)):
                log(f'TIER-SKIP {p} reason=revalidation-failed'); continue
            if trash_owned(p, [base]):
                note_reclaimed('tier5-claude-archives', size)


def tier6_old_file_history(apply, now=None, live=None, opens=None, cwds=None, ps_text=None, base=None):
    """~/.claude/file-history session dirs with nothing modified for > 7d (Rajiv "ok", C0ALZJHGE49 thread 1796055757.510789, ts
    1796056639.061799). Each is ONE exact UUID-named entry moved to Trash with an ownership row: never the directory itself, never a
    glob, never a session transcript (tier 1 stays report-only). Kept: current/protected/live sessions, a session whose transcript
    was written within 7d (it may be resumed and rewound), a live holder (cwd / open file / argv), symlinks, foreign-owned and
    non-UUID names. The table carries one total row, not one row per session."""
    import stat as _st
    now = time.time() if now is None else now
    base = FILE_HISTORY_DIR if base is None else base
    if (not os.path.isdir(base) or os.path.islink(base) or rp(base) != base or base in ('/', HOME, PROJECTS)
            or not base.startswith(HOME + os.sep)):
        tier_row(base, 6, 0, 'UNAVAILABLE: file-history dir missing, a symlink or not a resolved path under HOME', 'SKIP'); return
    live = live_session_ids() if live is None else live
    opens = open_file_paths() if opens is None else opens
    cwds = cwd_paths() if cwds is None else cwds
    ps_text = process_refs_text() if ps_text is None else ps_text
    cutoff, t0, picked, total = now - TIER6_AGE_S, time.time(), [], 0
    transcript_at = {}
    for t in glob.glob(os.path.join(PROJ_TRANSCRIPTS, '*', '*.jsonl')):
        try:
            sid = os.path.basename(t)[:-len('.jsonl')]
            transcript_at[sid] = max(transcript_at.get(sid, 0), os.stat(t).st_mtime)
        except OSError:
            pass
    for e in sorted(os.scandir(base), key=lambda x: x.name):
        p = e.path
        if time.time() - t0 > TIER_DEADLINE_S:
            tier_row(p, 6, 0, 'UNAVAILABLE: tier deadline reached', 'SKIP'); break
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if (_st.S_ISLNK(st.st_mode) or not _st.S_ISDIR(st.st_mode) or rp(p) != p or st.st_uid != os.getuid()
                or not SESSION_UUID.match(e.name)):
            tier_row(p, 6, 0, 'symlink, file, unresolved, foreign-owned or not a session id', 'SKIP'); continue
        recent, size = tree_scan(p, cutoff)
        if recent:
            continue
        if session_protected(p, live):
            tier_row(p, 6, size, 'current/protected/live session', 'KEEP'); continue
        if transcript_at.get(e.name, 0) > cutoff:
            tier_row(p, 6, size, 'session transcript written within 7d', 'KEEP'); continue
        if in_use(p, cwds) or any(o == p or o.startswith(p + os.sep) for o in opens) or e.name in ps_text:
            tier_row(p, 6, size, 'live process cwd/open-file/argv', 'KEEP'); continue
        picked.append((p, (st.st_dev, st.st_ino), size)); total += size
    if picked:
        tier_row(base, 6, total, f'{len(picked)} session dirs idle > 7d, no holder, transcript idle > 7d', 'TRASH')
    if apply and picked:
        c2, o2, l2 = cwd_paths(), open_file_paths(), live_session_ids()
        ok, sizes = [], {}
        for p, ident, size in picked:
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if ((st.st_dev, st.st_ino) != ident or in_use(p, c2) or any(o == p or o.startswith(p + os.sep) for o in o2)
                    or session_protected(p, l2) or tree_scan(p, cutoff)[0]):
                log(f'TIER-SKIP {p} reason=revalidation-failed'); continue
            ok.append(p); sizes[p] = size
        moved = trash_owned_many(ok, [base], deadline=time.time() + TIER6_APPLY_DEADLINE_S)
        note_reclaimed('tier6-file-history', sum(sizes.get(p, 0) for p in moved))


def _evidence_candidates(root):
    """Depth-1 evidence dirs under ~/.heydonna plus the children of the remote-box parent dirs. Second item:
    True when the exact name is on the remote-box allowlist (generated artifacts: direct delete is permitted)."""
    out = []
    for e in sorted(os.scandir(root), key=lambda x: x.name):
        if not e.is_dir(follow_symlinks=False):
            continue
        if e.name in REMOTE_BOX_PARENTS:
            for c in sorted(os.scandir(e.path), key=lambda x: x.name):
                if c.is_dir(follow_symlinks=False) and REMOTE_BOX_CHILD.fullmatch(c.name):
                    out.append((c.path, True))
        elif REMOTE_BOX_TOP.fullmatch(e.name):
            out.append((e.path, True))
        elif HEYDONNA_QA_NAME.match(e.name) or re.match(r'repro', e.name):
            out.append((e.path, False))
    return out


def _keep_file(name):
    return bool(REMOTE_BOX_KEEP_FILE.search(name) or REMOTE_BOX_KEEP.search(name) or PMOPS_COPY.search(name))


def tier3_qa_evidence(apply, now=None, cwds=None, opens=None, ps_text=None, root=None):
    """QA/measurement evidence dirs idle > 7d under ~/.heydonna. Policy (supersedes the all-or-nothing keep rule
    for these dirs only): held when its PR/issue number is OPEN or unknown, a process uses it, its name is
    protected, or it is a git repo. Otherwise bulk files (not patch/diff/bundle/db/doc/script/config) are pruned
    and keep-files stay in place; a dir with no keep-file goes whole."""
    now = time.time() if now is None else now
    root = HEYDONNA_DIR if root is None else root
    cwds = cwd_paths() if cwds is None else cwds
    opens = open_file_paths() if opens is None else opens
    ps_text = process_refs_text() if ps_text is None else ps_text
    cutoff, t0, picked = now - TIER3_AGE_S, time.time(), []
    for path, allow in _evidence_candidates(root):
        if time.time() - t0 > TIER_DEADLINE_S:
            tier_row(path, 3, 0, 'UNAVAILABLE: tier deadline reached', 'SKIP'); break
        name = os.path.basename(path)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if rp(path) != path or st.st_uid != os.getuid():
            tier_row(path, 3, 0, 'unsafe path or owner', 'SKIP'); continue
        recent, _ = tree_scan(path, cutoff)
        if recent:
            continue  # something changed within 7d
        size = du_bytes(path)
        if name == 'salvage' or HEYDONNA_KEEP_NAME.search(name) or REMOTE_BOX_KEEP.search(name):
            tier_row(path, 3, size, 'protected name (salvage/preserve/config/evidence-root)', 'KEEP'); continue
        holders = []
        if in_use(path, cwds): holders.append('cwd')
        if any(o == path or o.startswith(path + os.sep) for o in opens): holders.append('open-file')
        if path in ps_text or name in ps_text: holders.append('argv')
        if holders:
            tier_row(path, 3, size, 'live process: ' + ','.join(holders), 'KEEP'); continue
        held = None
        for num in dict.fromkeys(re.findall(r'(?<!\d)\d{4,6}(?!\d)', name)):
            kind, state = gh_item_state(num)
            if kind == 'UNAVAILABLE':
                held = f'UNAVAILABLE: {state}'; break
            if state == 'OPEN':
                held = f'{kind} #{num} is OPEN'; break
        if held:
            tier_row(path, 3, size, held, 'HOLD-PM' if held.startswith(('PR', 'ISSUE')) else 'SKIP'); continue
        bulk, kept, bulkfiles, isrepo = 0, 0, [], False
        for base, dirs, files in os.walk(path, followlinks=False):
            if {'HEAD', 'objects', 'refs'} <= set(dirs + files) or '.git' in dirs or '.git' in files:
                isrepo = True; break
            for n in files:
                fp = os.path.join(base, n)
                try:
                    fst = os.lstat(fp)
                except OSError:
                    continue
                if os.path.islink(fp) or _keep_file(n):
                    kept += fst.st_blocks * 512
                else:
                    bulk += fst.st_blocks * 512; bulkfiles.append((fp, fst.st_mtime_ns))
        if isrepo:
            tier_row(path, 3, size, 'contains a git repo/bare repo: may hold unpushed work', 'KEEP'); continue
        why = 'no open PR/issue number' if not re.search(r'\d{4,6}', name) else 'its PR/issue is closed or merged'
        if not kept and allow:
            tier_row(path, 3, bulk, f'idle >7d, {why}, no keep-files, no holder', 'DELETE-DIR')
            picked.append(('dir', path, (st.st_dev, st.st_ino), [], bulk))
        elif not kept:
            tier_row(path, 3, bulk, f'idle >7d, {why}, no keep-files; not on remote-box allowlist -> Trash', 'TRASH')
            picked.append(('trash', path, (st.st_dev, st.st_ino), [], bulk))
        elif allow and bulk:
            tier_row(path, 3, bulk, f'idle >7d, {why}; keeps {_gib(kept):.2f} GiB of patch/diff/bundle/db/doc files, prunes bulk', 'PRUNE-BULK')
            picked.append(('prune', path, (st.st_dev, st.st_ino), bulkfiles, bulk))
        else:
            tier_row(path, 3, bulk, f'idle >7d, {why}; keep-files present, name not on allowlist: left whole', 'HOLD-PM')
    if not (apply and picked):
        return
    c2, o2 = cwd_paths(), open_file_paths()
    for mode, path, ident, files, planned in picked:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if ((st.st_dev, st.st_ino) != ident or in_use(path, c2) or tree_scan(path, cutoff)[0]
                or any(o == path or o.startswith(path + os.sep) for o in o2)
                or not path.startswith(root + os.sep) or rp(path) != path):
            log(f'TIER-SKIP {path} reason=revalidation-failed'); continue
        if mode == 'trash':
            if trash_owned(path, [root]):
                note_reclaimed('tier3-qa-evidence', planned)
            continue
        freed = 0
        if mode == 'dir':
            freed = du_bytes(path)
            subprocess.run(['/bin/rm', '-rf', '--', path], capture_output=True, text=True, errors='replace')
            freed = 0 if os.path.lexists(path) else freed
        else:
            for fp, mt in files:
                try:
                    fst = os.lstat(fp)
                    if fst.st_mtime_ns != mt or os.path.islink(fp) or fp in o2:
                        continue
                    freed += fst.st_blocks * 512
                    os.unlink(fp)
                except OSError:
                    continue
        log(f'TIER-{"DELETED-DIR" if mode == "dir" else "PRUNED-BULK"} {path} bytes={freed}')
        note_reclaimed('tier3-qa-evidence', freed)


def idle_bucket(path, now):
    """Smallest of <1h/<6h/<24h/<72h/<7d in which anything under path changed, else '>7d'."""
    for h in (1, 6, 24, 72, 168):
        if tree_scan(path, now - h * 3600)[0]:
            return f'<{h}h' if h < 168 else '<7d'
    return '>7d'


def tier4_tmp_diagnosis(apply, now=None, cwds=None, opens=None, ps_text=None, sizes=None):
    """Why the biggest /tmp items are unreclaimable (PR/issue state, live holder, recency, nested worktree) and,
    for claude-501 scratchpads of ENDED sessions with no repo left, a guarded delete of the non-repo residue.
    /tmp dirs are report-only here: deleting them is a PM decision."""
    now = time.time() if now is None else now
    cwds = cwd_paths() if cwds is None else cwds
    opens = open_file_paths() if opens is None else opens
    ps_text = process_refs_text() if ps_text is None else ps_text
    sizes = tmp_group_sizes() if sizes is None else sizes
    live = live_session_ids(cwds, opens)
    sess_re = re.compile('^' + re.escape(CLAUDE_TMP) + r'/-[^/]+/(' + UUID_ANY.pattern + r')$')
    # Cap session scratchpads and /tmp sweep dirs separately: otherwise twelve big /tmp dirs crowd out every
    # ended-session scratchpad and the only Tier 4 delete path is never reached.
    def _top(pred):
        return sorted(((s, p) for p, s in sizes.items() if os.path.isdir(p) and p != CLAUDE_TMP and pred(p, s)), reverse=True)[:12]
    items = sorted(_top(lambda p, s: sess_re.match(p) and s >= 50 * 2**20)
                   + _top(lambda p, s: not sess_re.match(p) and os.path.dirname(p) == SWEEP_ROOT and s >= 2**30), reverse=True)
    t0, picked = time.time(), []
    for size, p in items:
        if time.time() - t0 > TIER_DEADLINE_S:
            tier_row(p, 4, size, 'UNAVAILABLE: tier deadline reached', 'SKIP'); break
        m = sess_re.match(p)
        if m:
            sid = m.group(1)
            if sid in PROTECTED_SESSION_IDS:
                tier_row(p, 4, size, 'current/protected session scratchpad', 'KEEP'); note_skip(p, 'current-session-scratchpad'); continue
            if sid[:8] in live:
                tier_row(p, 4, size, 'session treated as live: running pid, transcript written <3h ago, or process holds its dir', 'KEEP')
                note_skip(p, 'live-session-scratchpad (3h-transcript-heuristic)'); continue
            dead, why = session_dead(sid, p, cwds, opens, ps_text, now)
            if not dead:
                tier_row(p, 4, size, f'session not ended: {why}', 'KEEP'); note_skip(p, f'live-session-scratchpad ({why})'); continue
            repos = find_repo_roots(p)
            if repos:
                tier_row(p, 4, size, f'ended session but {len(repos)} repo/worktree left (phase reclaim_dead_scratchpads owns those)', 'KEEP')
                note_skip(p, 'ended-session-repo-left'); continue
            tier_row(p, 4, size, f'session ended ({why}); no process holds it; no repo inside', 'DELETE')
            picked.append((p, sid))
            continue
        name = os.path.basename(p)
        holders = []
        if in_use(p, cwds): holders.append('cwd')
        if any(o == p or o.startswith(p + os.sep) for o in opens): holders.append('open-file')
        if p in ps_text or name in ps_text: holders.append('argv')
        if live_proxy_reference(p): holders.append('proxy-run/transcript<3h')
        nums = re.findall(r'(?<!\d)\d{4,6}(?!\d)', name)
        state = ('NONE', 'no number in name')
        if nums:
            state = gh_item_state(nums[0])
        label = f'{state[0]} #{nums[0]} {state[1]}' if nums and state[0] in ('PR', 'ISSUE') else (
            f'#{nums[0]} {state[0]}: {state[1]}' if nums else 'no PR/issue number in name')
        idle = idle_bucket(p, now)
        nested = bool(find_repo_roots(p, maxdepth=3))
        facts = f'{label}; changed {idle}; holders=' + (','.join(holders) or 'none') + ('; nested git worktree' if nested else '')
        if holders:
            tier_row(p, 4, size, 'KEEP live: ' + facts, 'KEEP'); note_skip(p, 'live-process-holds-it')
        elif state[0] == 'UNAVAILABLE':
            tier_row(p, 4, size, 'UNAVAILABLE: ' + facts, 'HOLD-PM'); note_skip(p, 'issue-pr-state-unavailable')
        elif state[1] == 'OPEN':
            tier_row(p, 4, size, 'held by open item: ' + facts, 'HOLD-PM'); note_skip(p, f'{state[0].lower()}-{nums[0]}-open')
        elif idle in ('<1h', '<6h'):
            tier_row(p, 4, size, 'recent: ' + facts, 'KEEP'); note_skip(p, f'recent-{idle}')
        else:
            tier_row(p, 4, size, 'no holder, item closed/none, idle: reclaimable on PM OK: ' + facts, 'HOLD-PM'); note_skip(p, 'idle-needs-pm-ok')
    if not (apply and picked):
        return
    c2, o2, ps2 = cwd_paths(), open_file_paths(), process_refs_text()
    for p, sid in picked:
        dead, why = session_dead(sid, p, c2, o2, ps2, time.time())
        if (not dead or sid in PROTECTED_SESSION_IDS or not sess_re.match(p) or find_repo_roots(p)):
            log(f'TIER-SKIP {p} reason=revalidation-failed ({why})'); continue
        size = du_bytes(p)
        if remove_sweep(p, root=SWEEP_ROOT):
            log(f'TIER-DELETED-SCRATCHPAD {p} bytes={size} session={sid[:8]}')
            note_reclaimed('tier4-ended-session-scratchpads', size)


def print_tier_table(rows=None):
    rows = TIER_ROWS if rows is None else rows
    lines = ['path | tier | size | reason | action']
    for path, tier, nbytes, reason, action in sorted(rows, key=lambda r: (r[1], -r[2], r[0])):
        lines.append(f'{_short(path)} | {tier} | {_gib(nbytes):.2f} GiB | {reason} | {action}')
    lines.append('')
    total = 0
    for t in (1, 2, 3, 4, 5, 6):
        rec = sum(r[2] for r in rows if r[1] == t and r[4] in TIER_RECLAIM)
        pm = sum(r[2] for r in rows if r[1] == t and r[4] == 'HOLD-PM')
        kept = sum(r[2] for r in rows if r[1] == t and r[4] == 'KEEP')
        total += rec
        lines.append(f'TOTAL tier {t}: reclaimable {_gib(rec):.2f} GiB | needs PM decision {_gib(pm):.2f} GiB | kept {_gib(kept):.2f} GiB')
    lines.append(f'TOTAL reclaimable (all tiers): {_gib(total):.2f} GiB')
    return '\n'.join(lines)


def run_extra_tiers(apply, force=False):
    """Run the six tiers. Each is isolated; a failure becomes an UNAVAILABLE row, never a silent zero."""
    if not force and os.path.exists(TIER_STAMP) and time.time() - os.stat(TIER_STAMP).st_mtime < TIER_INTERVAL_S:
        log('Extra tiers: 30min guard skipped'); return
    approved = apply and os.path.exists(TIER_APPROVAL)
    mode = 'APPLY' if approved else ('REPORT-ONLY (approval file absent)' if apply else 'DRY-RUN')
    TIER_ROWS.clear()
    for n, fn in ((1, tier1_old_transcripts), (2, tier2_old_scratchpad), (3, tier3_qa_evidence), (4, tier4_tmp_diagnosis),
                  (5, tier5_old_claude_archives), (6, tier6_old_file_history)):
        try:
            # Tier 1 (session transcripts) is report-only forever: Rajiv DM D0AMF0XE6TS ts 1794846941.806989
            # "the chat history has to be preserved for recall" (2026-11-16).
            fn(approved and n != 1)
        except Exception as exc:
            tier_row(f'tier{n}', n, 0, f'UNAVAILABLE: {type(exc).__name__}: {exc}', 'SKIP')
            log(f'tier{n} failed: {type(exc).__name__}: {exc}')
    for t in (1, 2, 3, 4, 5, 6):
        rec = sum(r[2] for r in TIER_ROWS if r[1] == t and r[4] in TIER_RECLAIM)
        pm = sum(r[2] for r in TIER_ROWS if r[1] == t and r[4] == 'HOLD-PM')
        log(f'TIER{t} {mode} reclaimable={_gib(rec):.2f}GiB pending-pm={_gib(pm):.2f}GiB rows={sum(1 for r in TIER_ROWS if r[1] == t)}', echo=False)
    if apply:
        os.makedirs(STATE, exist_ok=True)
        open(TIER_STAMP, 'w').write(str(time.time()))


def next_running_dirs():
    """Project dirs that host a running Next/bun/turbo process (cwd under the dir)."""
    r = subprocess.run(['lsof', '-w', '-d', 'cwd', '-Fpn'], capture_output=True, text=True, errors="replace", timeout=120)
    pid, cwd_by_pid = None, {}
    for l in r.stdout.splitlines():
        if l.startswith('p'): pid = l[1:]
        elif l.startswith('n/') and pid: cwd_by_pid[pid] = rp(l[1:])
    ps = subprocess.run(['ps', '-axo', 'pid=,command='], capture_output=True, text=True, errors="replace", timeout=60).stdout
    out = set()
    for line in ps.splitlines():
        pid_, _, cmd = line.strip().partition(' ')
        if pid_ in cwd_by_pid and re.search(r'next[ -](dev|start|server)|\bnext\b.*(dev|start)|bun (run )?dev|turbo', cmd):
            out.add(cwd_by_pid[pid_])
    return out


def prune_next_caches(apply):
    """Regenerable .next dirs older than 24h in slot clones with no running server, via the sanctioned
    clean-next-cache.sh (CLAUDE.md: never raw-delete)."""
    script = os.path.join(HOME, '.claude/scripts/clean-next-cache.sh')
    running = next_running_dirs()
    now, freed = time.time(), 0
    cands = [(0, MAIN_REPO)] + [(i, f'{MAIN_REPO}-300{i}') for i in range(1, 9)]
    for slot, d in cands:
        nd = os.path.join(d, '.next')
        if not os.path.isdir(nd) or os.path.islink(nd):
            continue
        if any(r == d or r.startswith(d + os.sep) for r in running):
            log(f'NEXT-SKIP {nd} reason=server-running'); continue
        recent, size = tree_scan(nd, now - NEXT_MAX_AGE_S)
        if recent:
            log(f'NEXT-SKIP {nd} reason=modified<24h'); continue
        log(f'NEXT-{"CLEAN" if apply else "WOULD-CLEAN"} {nd} size={size/2**20:.0f}MiB')
        if apply:
            r = subprocess.run([script, '--slot', str(slot)], capture_output=True, text=True, errors="replace", timeout=300)
            if r.returncode == 0:
                freed += size; note_reclaimed('next-cache', size)
            else:
                log(f'NEXT-FAILED slot={slot} rc={r.returncode} {r.stderr.strip()[:120]}')
    log(f'NEXT caches {"freed" if apply else "would free"} {freed/2**30:.2f} GiB' if apply else 'NEXT caches dry-run done')


def low_free_extras(apply):
    """<40 GiB tier: docker builder/image prune (no volumes), tighter cache caps are applied by prune_caches."""
    if shutil.which('docker') and apply:
        for argv in (['docker', 'image', 'prune', '-f', '--filter', 'until=72h'], ['docker', 'builder', 'prune', '-f', '--filter', 'until=72h']):
            try:
                r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=180)
                log(f'LOW-FREE {" ".join(argv[:3])} rc={r.returncode} {r.stdout.strip()[-120:]}')
            except (OSError, subprocess.TimeoutExpired) as e:
                log(f'LOW-FREE docker failed {type(e).__name__}')


def cleanup_proxy_generated(apply):
    """Remove only aged proxy test fixtures and JSONL logs, never live references."""
    cwds = cwd_paths()
    opened = subprocess.run(['lsof', '-w', '-Fn'], capture_output=True, text=True, errors='replace', timeout=180)
    processes = subprocess.run(['ps', '-axo', 'command='], capture_output=True, text=True, errors='replace', timeout=60)
    panes = subprocess.run(['tmux', 'list-panes', '-a', '-F', '#{pane_current_path}'], capture_output=True, text=True, errors='replace', timeout=30)
    if opened.returncode or processes.returncode or (panes.returncode and not any(x in panes.stderr.lower() for x in ('no server running', 'no sessions'))):
        raise RuntimeError('UNAVAILABLE: cannot establish live process/open-file/tmux protections')
    refs = [rp(x[1:]) for x in opened.stdout.splitlines() if x.startswith('n/')]
    refs += [rp(x) for x in panes.stdout.splitlines() if x.startswith('/')]
    refs += cwds
    now = time.time()
    freed = 0
    for path in glob.glob('/private/tmp/proxy-agent-test.*') + glob.glob('/private/tmp/proxy-agent/*.jsonl'):
        fixture = re.fullmatch(r'/private/tmp/proxy-agent-test\.[^/]+', path) is not None
        transcript = re.fullmatch(r'/private/tmp/proxy-agent/[^/]+\.jsonl', path) is not None
        try:
            st = os.lstat(path)
            if (not (fixture or transcript) or os.path.islink(path) or rp(path) != path
                    or st.st_uid != os.getuid() or (fixture and not os.path.isdir(path))
                    or (transcript and not os.path.isfile(path))
                    or now - st.st_mtime <= (7200 if fixture else 3 * 86400)
                    or in_use(path, refs) or path in processes.stdout):
                continue
            if fixture:
                unreadable, size = tree_scan(path, now + 1)
                if unreadable:
                    continue
            else:
                size = st.st_blocks * 512
            log(f'PROXY-GENERATED {"DELETE" if apply else "WOULD-DELETE"} {path} bytes={size}')
            if apply:
                if fixture:
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
            freed += size
        except OSError as exc:
            log(f'PROXY-GENERATED skipped {path}: {type(exc).__name__}')
    log(f'PROXY-GENERATED {"freed" if apply else "would free"} {freed / 2**30:.2f} GiB')
    return freed


# Rajiv D0AMF0XE6TS thread 1796191080.944309 ts 1796198355.584199: remove every
# proxy-lane worktree that is not a live lane and has no open issue/PR. No age gate.
# Unpushed commits are pushed to origin refs/heads/pm-park/<lane>-<date> first;
# a dirty tree is patched under ~/.claude/state/worktree-patches/ first.
# Only a direct child of /private/tmp/proxy-worktrees that is a linked worktree
# can be removed, and only via `git worktree remove --force`. The shared bare
# git dir (.source.git) and the parent directory are never removed.
PROXY_LANE_ROOT = "/private/tmp/proxy-worktrees"
WORKTREE_PATCH_DIR = os.path.join(HOME, ".claude", "state", "worktree-patches")
PROXY_LANE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
MOP_RELEASE_GRACE_S = 30 * 60


def proxy_lane_root_ok(root):
    """The container itself: a real directory named proxy-worktrees, not a symlink.
    A symlink parent (/var → /private/var, /tmp → /private/tmp) is allowed; the leaf is not."""
    if not root or os.path.islink(root) or not os.path.isdir(root):
        return False
    real = os.path.realpath(root)
    return os.path.basename(real) == "proxy-worktrees" and not os.path.islink(real)


def proxy_lane_child(root, name):
    """Absolute path of one direct child, or None when the name must never be deleted."""
    if not name or name in (".", "..") or name.startswith(".") or not PROXY_LANE_NAME.fullmatch(name):
        return None
    if os.sep in name or name.endswith(".git"):
        return None
    real_root = os.path.realpath(root)
    path = os.path.join(real_root, name)
    if os.path.dirname(path) != real_root or os.path.islink(os.path.join(root, name)) or not os.path.isdir(path):
        return None
    if os.path.realpath(path) != path:
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat_isdir(st) or st.st_uid != os.getuid():
        return None
    return path


def stat_isdir(st):
    return (st.st_mode & 0o170000) == 0o040000


def lane_ps_text():
    """Process table, or None when it cannot be read (callers then delete nothing)."""
    try:
        r = subprocess.run(["/bin/ps", "-axo", "command="], capture_output=True, text=True,
                           errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    return r.stdout


def lane_name_running(lane, ps_text):
    """True when a live process was started as `name <lane> ` (trailing space, so a
    shorter name does not match a longer lane). None means the table was unreadable."""
    if ps_text is None:
        return None
    return ("name " + lane + " ") in ps_text


def head_unpushed(path):
    """True/False, or None when git cannot answer. Only this HEAD, not sibling branches."""
    rc, out = git(path, "rev-list", "-n", "1", "HEAD", "--not", "--remotes")
    if rc:
        return None
    return bool(out.strip())


def worktree_dirty(path):
    rc, out = git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all")
    if rc:
        return None
    return bool(out.strip())


def park_ref_for(lane, now):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", lane).strip("._")
    if not safe or safe in ("main", "master") or ".." in safe:
        return None
    day = time.strftime("%Y%m%d", time.localtime(now))
    return "pm-park/" + safe + "-" + day


def push_park_ref(path, ref):
    """Push this HEAD to origin under refs/heads/pm-park/ only. Never a force push."""
    if not ref or not ref.startswith("pm-park/") or ".." in ref or ref.startswith("-"):
        raise RuntimeError("refused park ref")
    leaf = ref.split("/", 1)[1]
    if not leaf or leaf in ("main", "master"):
        raise RuntimeError("refused park ref")
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    r = subprocess.run(["git", "-C", path, "push", "origin", "HEAD:refs/heads/" + ref],
                       capture_output=True, text=True, errors="replace", timeout=180, env=env)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "push failed").strip()[:200])
    return ref


def save_lane_patch(path, lane, patch_dir, now):
    """Dirty worktree → one 0600 patch. Raises on failure so the caller keeps the tree."""
    root = os.path.dirname(path)
    if proxy_lane_child(root, os.path.basename(path)) != path:
        raise RuntimeError("refusing to patch a path outside proxy-worktrees")
    os.makedirs(patch_dir, mode=0o700, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", lane).strip("._") or "lane"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    dest, n = os.path.join(patch_dir, f"{safe}-{stamp}.patch"), 1
    while os.path.lexists(dest):
        n += 1
        dest = os.path.join(patch_dir, f"{safe}-{stamp}-{n}.patch")
    part = dest + ".partial"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(f"# worktree-patch lane={lane} path={path}\n")
            _rc, status = git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all")
            if _rc:
                raise RuntimeError("status failed")
            fh.write("### status\n" + status + "\n")
            diff = subprocess.run(["git", "--no-optional-locks", "-C", path, "diff", "HEAD"],
                                  capture_output=True, text=True, errors="replace", timeout=120,
                                  env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
            if diff.returncode not in (0,):
                raise RuntimeError("diff failed")
            fh.write("### diff HEAD\n" + (diff.stdout or ""))
            _rc, others = git(path, "ls-files", "--others", "--exclude-standard")
            if _rc:
                raise RuntimeError("ls-files failed")
            for rel in others.splitlines():
                if not rel or rel.startswith("../") or os.path.isabs(rel) or PATCH_SECRET_NAME.search(rel):
                    fh.write(f"### untracked-skipped {rel}\n")
                    continue
                full = os.path.join(path, rel)
                if os.path.islink(full) or not os.path.isfile(full):
                    fh.write(f"### untracked-skipped {rel}\n")
                    continue
                shown = subprocess.run(["git", "--no-optional-locks", "diff", "--no-index", "--", "/dev/null", full],
                                       capture_output=True, text=True, errors="replace", timeout=60)
                fh.write(shown.stdout or "")
            fh.write("# END worktree-patch\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(part, dest)
    except BaseException:
        try:
            os.unlink(part)
        except OSError:
            pass
        raise
    return dest


def _git_dir_cmd(common, *args, timeout=120):
    try:
        r = subprocess.run(["git", "--git-dir", common, *args], capture_output=True, text=True,
                           errors="replace", timeout=timeout, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    except subprocess.TimeoutExpired:
        return 124, ""
    return r.returncode, r.stdout


def remove_linked_lane(path, root):
    """git worktree remove --force + prune. Never rmtree, never the parent, never .source.git."""
    name = os.path.basename(path)
    if proxy_lane_child(root, name) != path or os.path.islink(path):
        return False, "outside"
    git_file = os.path.join(path, ".git")
    if os.path.islink(git_file) or not os.path.isfile(git_file):
        return False, "not-linked-worktree"
    rc, common_raw = git(path, "rev-parse", "--git-common-dir")
    if rc or not common_raw.strip():
        return False, "no-common-dir"
    raw = common_raw.strip()
    common = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(path, raw))
    if not os.path.isdir(common) or os.path.islink(common):
        return False, "no-common-dir"
    if common == path or common.startswith(path + os.sep) or path == root or common == root:
        return False, "refusing-common-dir"
    rc, listing = _git_dir_cmd(common, "worktree", "list", "--porcelain")
    if rc:
        return False, "worktree-list-failed"
    registered = {os.path.realpath(line[9:]) for line in listing.splitlines() if line.startswith("worktree ")}
    if path not in registered:
        return False, "not-registered"
    rc, out = _git_dir_cmd(common, "worktree", "remove", "--force", path)
    _git_dir_cmd(common, "worktree", "prune")
    if rc or os.path.lexists(path):
        return False, "remove-failed:" + (out or "").strip()[:80]
    return True, "removed"


def _row_bytes(path):
    try:
        r = subprocess.run(["/usr/bin/du", "-sk", path], capture_output=True, text=True, timeout=600)
        if r.returncode == 0 and r.stdout.split():
            return int(r.stdout.split()[0]) * 1024
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return 0


def cleanup_proxy_lane_worktrees(apply=False, root=None, now=None, ps_text=None,
                                 link_fn=None, push_fn=None, patch_dir=None, measure=True, read_ps=True):
    """Drop the 24h gate. Keep a direct child only when its lane process is live
    (`name <lane> `) or its branch/issue is an open PR or issue. Anything GitHub
    or the process table cannot answer is kept. Returns removed/kept rows."""
    # ps_text=None means "read it"; pass "" to mean an empty table (nothing live).
    now = time.time() if now is None else now
    root = PROXY_LANE_ROOT if root is None else root
    patch_dir = WORKTREE_PATCH_DIR if patch_dir is None else patch_dir
    push_fn = push_park_ref if push_fn is None else push_fn
    use_default_link = link_fn is None
    link_fn = lane_link if link_fn is None else link_fn
    report = {"root": root, "apply": bool(apply), "removed": [], "kept": [], "skipped": [], "error": None}
    if not proxy_lane_root_ok(root):
        report["error"] = "bad-root"
        log(f"PROXY-LANE REFUSE bad-root {root}")
        return report
    root = os.path.realpath(root)
    report["root"] = root
    if ps_text is None and read_ps:
        ps_text = lane_ps_text()
    if ps_text is None:
        report["error"] = "ps-unavailable"
        log("PROXY-LANE REFUSE process table unreadable; nothing removed")
        return report
    global gh_prs_by_commit
    orig_commit = gh_prs_by_commit
    if use_default_link:
        cache = {}

        def _cached(slug, sha, _orig=orig_commit):
            key = (slug, sha)
            if key not in cache:
                cache[key] = _orig(slug, sha)
            return cache[key]

        gh_prs_by_commit = _cached
    try:
        try:
            names = sorted(os.listdir(root))
        except OSError as exc:
            report["error"] = type(exc).__name__
            return report
        for name in names:
            raw = os.path.join(root, name)
            path = proxy_lane_child(root, name)
            if path is None:
                report["skipped"].append({"name": name, "reason": "not-a-lane-child"})
                continue
            if not os.path.isfile(os.path.join(path, ".git")):
                report["kept"].append({"path": path, "bytes": 0, "reason": "not-linked-worktree"})
                continue
            live = lane_name_running(name, ps_text)
            if live is None:
                report["kept"].append({"path": path, "bytes": 0, "reason": "ps-unavailable"})
                continue
            if live:
                report["kept"].append({"path": path, "bytes": _row_bytes(path) if measure else 0, "reason": "live-lane"})
                continue
            try:
                state, refs, detail = link_fn(path, True)
            except Exception as exc:
                report["kept"].append({"path": path, "bytes": 0, "reason": "link-error:" + type(exc).__name__})
                continue
            if state == "open":
                report["kept"].append({"path": path, "bytes": _row_bytes(path) if measure else 0,
                                       "reason": "open-pr-or-issue:" + ",".join(refs)})
                continue
            if state != "closed" and state != "none":
                report["kept"].append({"path": path, "bytes": 0, "reason": "link-unavailable:" + str(detail)[:80]})
                continue
            dirty = worktree_dirty(path)
            unpushed = head_unpushed(path)
            if dirty is None or unpushed is None:
                report["kept"].append({"path": path, "bytes": 0, "reason": "git-state-unknown"})
                continue
            nbytes = _row_bytes(path) if measure else 0
            why = "closed-or-unlinked"
            if state == "closed":
                why = "closed:" + ",".join(refs)
            row = {"path": path, "bytes": nbytes, "reason": why, "dirty": dirty, "unpushed": unpushed,
                   "park": None, "patch": None}
            if not apply:
                report["removed"].append(row)
                log(f"PROXY-LANE WOULD-REMOVE {path} bytes={nbytes} dirty={dirty} unpushed={unpushed} {why}")
                continue
            if read_ps:
                # A lane that started while we were classifying, or a table we can no longer read, stays.
                fresh = lane_ps_text()
                if fresh is None or lane_name_running(name, fresh):
                    report["kept"].append({"path": path, "bytes": nbytes,
                                           "reason": "ps-unavailable" if fresh is None else "live-lane-recheck"})
                    continue
            if unpushed:
                ref = park_ref_for(name, now)
                if not ref:
                    report["kept"].append({"path": path, "bytes": nbytes, "reason": "bad-lane-name"})
                    continue
                try:
                    row["park"] = push_fn(path, ref)
                except Exception as exc:
                    alt = ref + "-" + time.strftime("%H%M%S", time.localtime(now))
                    try:
                        row["park"] = push_fn(path, alt)
                    except Exception as exc2:
                        report["kept"].append({"path": path, "bytes": nbytes,
                                               "reason": "push-failed:" + type(exc2).__name__})
                        log(f"PROXY-LANE KEEP push-failed {path} {type(exc2).__name__}: {exc2}")
                        continue
            if dirty:
                before = git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all")
                try:
                    row["patch"] = save_lane_patch(path, name, patch_dir, now)
                except Exception as exc:
                    report["kept"].append({"path": path, "bytes": nbytes, "reason": "patch-failed:" + type(exc).__name__})
                    log(f"PROXY-LANE KEEP patch-failed {path} {type(exc).__name__}: {exc}")
                    continue
                if git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all") != before:
                    report["kept"].append({"path": path, "bytes": nbytes, "reason": "changed-during-patch"})
                    continue
            if proxy_lane_child(root, name) != path:
                report["kept"].append({"path": path, "bytes": nbytes, "reason": "path-changed"})
                continue
            ok, detail = remove_linked_lane(path, root)
            if ok:
                report["removed"].append(row)
                note_reclaimed("proxy-lane-worktrees", nbytes)
                log(f"PROXY-LANE REMOVED {path} bytes={nbytes} park={row['park'] or '-'} patch={row['patch'] or '-'}")
            else:
                report["kept"].append({"path": path, "bytes": nbytes, "reason": detail})
                log(f"PROXY-LANE KEEP {detail} {path}")
    finally:
        if use_default_link:
            gh_prs_by_commit = orig_commit
    freed = sum(r["bytes"] for r in report["removed"])
    log(f"PROXY-LANE {'APPLY' if apply else 'DRY'} remove={len(report['removed'])} "
        f"keep={len(report['kept'])} skip={len(report['skipped'])} bytes={freed}")
    return report


def cleanup_mop_releases(apply=False, installer=None, release_root=None, current=None, hold_file=None):
    """Keep only the active MoP release, via install-release.py prune-releases.
    An installer that does not have the mode yet is a skip, not a delete."""
    home = os.path.expanduser("~/.local/share/master-of-panes")
    installer = installer or os.path.join(os.path.realpath(os.path.join(home, "current")), "scripts", "install-release.py")
    release_root = release_root or os.path.join(home, "releases")
    current = current or os.path.join(home, "current")
    if hold_file is None:
        default_hold = os.path.join(home, "prune-hold.json")
        if os.path.isfile(default_hold) and not os.path.islink(default_hold):
            hold_file = default_hold
    if not os.path.isfile(installer) or os.path.islink(installer):
        log(f"MOP-RELEASES skip installer-missing {installer}")
        return {"status": "SKIP", "reason": "installer-missing"}
    cmd = [sys.executable, installer, "prune-releases", "--release-root", release_root, "--current", current]
    if hold_file:
        cmd += ["--hold-file", hold_file]
    if apply:
        cmd.append("--prune-apply")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"MOP-RELEASES skip {type(exc).__name__}")
        return {"status": "SKIP", "reason": type(exc).__name__}
    if r.returncode != 0:
        log(f"MOP-RELEASES skip rc={r.returncode} {(r.stderr or '')[:180]}")
        return {"status": "SKIP", "reason": "installer-rc", "rc": r.returncode, "stderr": (r.stderr or "")[:300]}
    try:
        data = json.loads(r.stdout)
    except ValueError:
        log("MOP-RELEASES skip unparsable")
        return {"status": "SKIP", "reason": "unparsable"}
    log(f"MOP-RELEASES {'APPLY' if apply else 'DRY'} removed={len(data.get('removed', []))} kept={len(data.get('kept', []))}")
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--pr-file', help='Previously fetched open PR JSON snapshot')
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="explicit dry run (the default); conflicts with --apply")
    ap.add_argument("--no-sweep", action="store_true", help="skip phase 2 (/private/tmp sweep)")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--self-check", action="store_true", help="only evaluate the last run status and page PM")
    ap.add_argument("--no-post", action="store_true", help="with --self-check: print what would page; post nothing, write no state or log")
    ap.add_argument("--proxy-generated-only", action="store_true", help="only sweep aged proxy fixtures and transcripts; never post")
    ap.add_argument("--remote-box-artifacts-only", action="store_true", help="clean only allowlisted ~/.heydonna remote-box artifacts")
    ap.add_argument("--tiers-report", action="store_true",
                    help="read-only: run only the extra LRU tiers (transcripts>14d, scratchpad>24h, QA evidence>7d, /tmp diagnosis, claude-archives>7d, file-history>7d), print the table, never delete or post")
    ap.add_argument("--unlinked-clones-only", action="store_true",
                    help="only the unlinked-clone phase (clones/worktrees directly under /private/tmp and /private/tmp/claude-501 not linked to an open issue/PR) and the "
                         "clone-patch LRU prune; dry run by default, --apply deletes; never posts")
    ap.add_argument("--proxy-lanes-only", action="store_true",
                    help="only proxy-lane worktrees under /private/tmp/proxy-worktrees and inactive MoP releases; dry run unless --apply")
    ap.add_argument("--report", help="with --proxy-lanes-only: write the JSON report to this path")
    ap.add_argument("--releases-installer", help="install-release.py used for prune-releases")
    ap.add_argument("--hold-file", help="prune-releases hold file (rollback window)")
    a = ap.parse_args()
    if a.no_post and not a.self_check:
        ap.error('--no-post only applies to --self-check')
    if a.unlinked_clones_only:
        if a.self_test or a.self_check or a.proxy_generated_only or a.remote_box_artifacts_only or a.tiers_report or a.pr_file or a.no_sweep or a.proxy_lanes_only:
            ap.error('--unlinked-clones-only cannot be combined with other modes')
        if a.apply and a.dry_run:
            ap.error('--apply and --dry-run are mutually exclusive')
        import fcntl
        os.makedirs(STATE, exist_ok=True)
        apply = a.apply and not a.dry_run
        with open(os.path.join(STATE, 'cleanup.lock'), 'a') as lock:
            if apply:  # a dry run deletes nothing, so it does not have to wait for the 10-minute job's lock
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    log('Cleanup already running; skipped'); sys.exit(75)
            failed = False
            try:
                print_unlinked_report(cleanup_unlinked_clones(apply))
            except Exception as exc:
                log(f'cleanup_unlinked_clones failed: {type(exc).__name__}: {exc}'); failed = True
            try:
                prune_clone_patches(apply)
            except Exception as exc:
                log(f'prune_clone_patches failed: {type(exc).__name__}: {exc}'); failed = True
        sys.exit(1 if failed else 0)
    if a.proxy_lanes_only:
        if a.self_test or a.self_check or a.proxy_generated_only or a.remote_box_artifacts_only or a.tiers_report or a.pr_file or a.no_sweep:
            ap.error('--proxy-lanes-only cannot be combined with other modes')
        if a.apply and a.dry_run:
            ap.error('--apply and --dry-run are mutually exclusive')
        import fcntl
        os.makedirs(STATE, exist_ok=True)
        apply = a.apply and not a.dry_run
        with open(os.path.join(STATE, 'cleanup.lock'), 'a') as lock:
            if apply:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    log('Cleanup already running; skipped'); sys.exit(75)
            lanes = cleanup_proxy_lane_worktrees(apply)
            releases = cleanup_mop_releases(apply, installer=a.releases_installer, hold_file=a.hold_file)
        report = {"lanes": lanes, "releases": releases}
        if a.report:
            fd = os.open(a.report, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(report, fh)
        else:
            print(json.dumps(report))
        return
    if a.tiers_report:
        if a.apply or a.self_test or a.self_check or a.proxy_generated_only or a.remote_box_artifacts_only or a.pr_file or a.no_sweep:
            ap.error('--tiers-report is read-only and cannot be combined with other modes')
        run_extra_tiers(False, force=True)
        print(print_tier_table())
        return
    if a.remote_box_artifacts_only:
        if a.self_test or a.self_check or a.proxy_generated_only or a.pr_file or a.no_sweep:
            ap.error('--remote-box-artifacts-only cannot be combined with other modes')
        if a.apply and a.dry_run:
            ap.error('--apply and --dry-run are mutually exclusive')
        remote_box_artifacts_dry_run(apply=a.apply and not a.dry_run)
        return
    if a.apply and a.dry_run:
        ap.error("--apply and --dry-run are mutually exclusive")
    if a.self_test:
        self_test_self_check(); self_test_proxy_liveness(); self_test(); return
    if a.self_check:
        self_check(dry_run=a.no_post); return
    import fcntl
    os.makedirs(STATE, exist_ok=True)
    with open(os.path.join(STATE, 'cleanup.lock'), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log('Cleanup already running; skipped'); return
        apply = a.apply and not a.dry_run
        if a.proxy_generated_only:
            cleanup_proxy_generated(apply)
            return
        try:
            cleanup_proxy_generated(apply)
        except Exception as exc:
            log(f'cleanup_proxy_generated failed: {type(exc).__name__}: {exc}')
        global LOW_MODE, MIN_AGE_S
        free0 = shutil.disk_usage('/').free
        LOW_MODE = free0 < LOW_FREE_BYTES
        if LOW_MODE:
            MIN_AGE_S = min(MIN_AGE_S, LOW_CLONE_AGE_S)  # phase 1: clean+pushed worktrees age out after 2h
            log(f'LOW-FREE tier: {free0/2**30:.1f} GiB free < {LOW_FREE_BYTES/2**30:.0f} GiB; aggressive cleanup ({"apply" if apply else "dry-run"})')
        try:
            cleanup_remote_artifacts(apply)
        except Exception as exc:
            log(f'cleanup_remote_artifacts failed: {type(exc).__name__}: {exc}')
        try:
            cleanup_heydonna_qa(apply)
        except Exception as exc:
            log(f'cleanup_heydonna_qa failed: {type(exc).__name__}: {exc}')
        try:
            cleanup_unlinked_clones(apply)
        except Exception as exc:
            log(f'cleanup_unlinked_clones failed: {type(exc).__name__}: {exc}')
        try:
            cleanup_proxy_lane_worktrees(apply)
        except Exception as exc:
            log(f'cleanup_proxy_lane_worktrees failed: {type(exc).__name__}: {exc}')
        try:
            cleanup_mop_releases(apply)
        except Exception as exc:
            log(f'cleanup_mop_releases failed: {type(exc).__name__}: {exc}')
        try:
            prune_clone_patches(apply)
        except Exception as exc:
            log(f'prune_clone_patches failed: {type(exc).__name__}: {exc}')
        try:
            cleanup_disposable_trash(apply)
        except Exception as exc:
            log(f'cleanup_disposable_trash failed: {type(exc).__name__}: {exc}')
        try:
            reclaim_dead_scratchpads(apply)
        except Exception as exc:
            log(f'reclaim_dead_scratchpads failed: {type(exc).__name__}: {exc}')
        try:
            prune_next_caches(apply)
        except Exception as exc:
            log(f'prune_next_caches failed: {type(exc).__name__}: {exc}')
        # Phase 1 worktree LRU + phase 2 /private/tmp sweep. The 2026-10-20 refactor dropped this
        # call, so neither ran; 17 GB of agent tmp accumulated and the host hit swap exhaustion
        # (Rajiv DM D0AMF0XE6TS thread 1792559482.994239, 2026-10-21). Isolated so a failure in
        # one phase never skips the others.
        try:
            refresh_pr_heads()
        except Exception as exc:
            log(f'refresh_pr_heads failed: {type(exc).__name__}: {exc}')
        try:
            run(apply, known_repos(), do_sweep=not a.no_sweep, do_alert=False)
        except Exception as exc:
            log(f'PHASE1/2 run() failed: {type(exc).__name__}: {exc}')
        try:
            purge_owned_trash(apply, 3600 if LOW_MODE else 86400)
        except Exception as exc:
            log(f'purge_owned_trash failed: {type(exc).__name__}: {exc}')
        try:
            purge_ledger_copies(apply)
        except Exception as exc:
            log(f'purge_ledger_copies failed: {type(exc).__name__}: {exc}')
        try:
            archive_sessions(apply)
        except Exception as exc:
            log(f'archive_sessions failed: {type(exc).__name__}: {exc}')
        try:
            approved_cleanup(apply, a.pr_file)
        except Exception as exc:
            log(f'approved_cleanup failed: {type(exc).__name__}: {exc}')
        try:
            daily_docker(apply)
        except Exception as exc:
            log(f'daily_docker failed: {type(exc).__name__}: {exc}')
        if LOW_MODE:
            low_free_extras(apply)
        prune_caches(apply, force=LOW_MODE or free_frac() < ALERT_FORCE_FREE)
        for r_ in known_repos():
            git(r_, 'worktree', 'prune')
        try:
            run_extra_tiers(apply)
        except Exception as exc:
            log(f'run_extra_tiers failed: {type(exc).__name__}: {exc}')
        alert_if_needed(apply)
        if apply:
            st = {'finished_at': time.time(), 'errors': RUN_ERRORS,
                  'leftover_idle_bytes': REPORT.get('leftover_idle_bytes', 0)}
            os.makedirs(STATE, exist_ok=True)
            json.dump(st, open(STATUS, 'w'))
            self_check(st)


if __name__ == "__main__":
    main()

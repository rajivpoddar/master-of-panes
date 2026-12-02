#!/usr/bin/env python3
"""Guarded cleanup of disposable proxy worktrees/clones in /private/tmp.

Rajiv C0ALZJHGE49 thread 1794326490.278999 ts 1794326749.077259:
"remove the proxy worktrees in the cleanup script".

A candidate must be ALL of:
  - a direct child of /private/tmp (not under claude-*/ scratchpads),
  - a git checkout whose origin is heydonna-app or master-of-panes,
  - untouched for >= MIN_AGE_H hours (newest mtime of dir + the per-worktree
    gitdir HEAD/index/logs). Age applies to EVERY tree, tied to a PR or not,
  - not owned by a live process or run (see "Live owner" below),
  - clean (no porcelain status, incl. untracked) and fully pushed
    (no local commits, detached HEAD included, outside remotes; no stash),
  - not tied to an open PR/issue.
Registered worktrees -> `git worktree remove` (no --force) from their main
repo. Standalone clones -> deleted directly (CLAUDE.md exception for verified
clean, fully pushed disposable clones). Default is dry run; --apply deletes.

Live owner (CTO C0ALZJHGE49 thread 1794620812.281589: --apply removed the live
px-mop-permit-chain2 worktree because only process cwds were checked, and a
proxy run edits /private/tmp trees by absolute path while its own cwd stays in
a fixed checkout). A tree is kept when ANY of these names it:
  1. cwd of any live process, or any open file / mapped binary under it
     (one bounded `lsof` listing of every open file);
  2. the argv of any live process;
  3. the WHOLE transcript of every live `claude -p --name px-*` run: its stream
     JSONL, the `.jsonl.c` continuation and the base file, from byte 0 to the
     end (CTO ts 1794628413.942469: a live proxy keeps a fixed cwd and opens no
     worktree files, so an older reference in its transcript is the only
     ownership evidence; a tail window loses it). Files are read in bounded
     chunks (SCAN_CHUNK_BYTES). Coverage that cannot be completed (unreadable,
     shrank mid-read, over the time budget) is Unavailable, never "no owner";
  4. the transcript of every run-state-`active` proxy run
     (~/.local/state/proxy-agent-runs/*/active), an independent route that does
     not depend on the process table.
Any input that is missing, unreadable, timed out or ambiguous raises
Unavailable: the run reports UNAVAILABLE with the reason and removes NOTHING.
That includes a process table that looks restricted (sandbox), an lsof listing
that does not contain this process, a live px run with no locatable transcript,
and a live px pid that lsof cannot see. Before each removal a fresh snapshot is
taken and the tree is re-classified (ps/lsof/argv/run-state fresh). Transcript
results are NOT blindly reused there: ScanCache re-checks every file against its
last scan, scans only the bytes appended since (or the whole file again if it was
replaced, truncated or rewritten), and reuses the memo only for a file that has
not changed. That narrows but cannot close the race: a process can start using a
tree, or a run can name it, after the final check.

--proxy-worktrees is a separate pass over /private/tmp/proxy-worktrees/ only.
A direct child is eligible only when it is a linked git worktree of heydonna-app
or master-of-panes, not live, and older than 24h (newest mtime). Clean and fully
pushed -> `git worktree remove` (no --force). Dirty, unpushed or stashed -> write
a patch under ~/.claude/state/worktree-patches and leave the tree in place.
Default is dry-run. This pass is NOT part of the default /private/tmp sweep and
is not scheduled; a periodic run waits for an explicit PM OK.
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

ROOT = "/private/tmp"
# Opt-in (--proxy-worktrees). Not scanned by the default /private/tmp sweep.
PROXY_WORKTREES = "/private/tmp/proxy-worktrees"
PROXY_WT_MIN_AGE_H = 24.0
PATCH_DIR = os.path.expanduser("~/.claude/state/worktree-patches")
NEVER_PREFIX = ("claude-", "cc-socks", "proxy-agent", "agent-progress")
ORIGINS = ("heydonna-app", "master-of-panes")
MIN_AGE_H = 6.0

PS_BIN = "/bin/ps"
LSOF_BIN = "/usr/sbin/lsof"
PS_TIMEOUT_S = 30
LSOF_TIMEOUT_S = 60
# A real macOS host shows hundreds of processes; a sandboxed/namespaced view
# shows a few dozen. Below this the table cannot be trusted for liveness.
MIN_VISIBLE_PROCS = 100
# A live run's transcript is scanned from byte 0 to its end, SCAN_CHUNK_BYTES at a
# time so memory stays bounded (a stream JSONL reaches ~200 MB). ScanCache re-reads
# only what changed since a file's last scan, so the cost is one full pass per
# transcript plus the appended bytes at each removal recheck, not a pass per tree.
SCAN_CHUNK_BYTES = 8 << 20
# Last bytes of the already-scanned region, compared on refresh: if they differ the
# file was rewritten or truncated-and-regrown (same inode, larger size) and is
# scanned in full again instead of trusted as append-only.
FINGERPRINT_BYTES = 4096
STD_OUT_DIR = "/tmp/proxy-agent"
# A live run's continuation file (`.jsonl.c`) is appended to its base file and
# deleted between phases, so one snapshot can race it. Retry with a FRESH
# snapshot (never reuse a partial one); still UNAVAILABLE if every attempt fails.
SCAN_BUDGET_S = 600.0
LIVE_ATTEMPTS = 3
LIVE_RETRY_DELAY_S = 2.0

EXIT_ERRORS = 2
EXIT_UNAVAILABLE = 3


class Unavailable(Exception):
    """A live-owner input is missing, unreadable or ambiguous: remove nothing."""


def git(path, *args):
    # --no-optional-locks: a plain `git status` rewrites a stat-dirty index, which
    # would reset the very mtime the age gate reads and postpone every inspected tree.
    r = subprocess.run(["git", "--no-optional-locks", "-C", path, *args],
                       capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout.strip()


# ---------------------------------------------------------------- live owners

_PS_LINE = re.compile(r"\s*(\d+)\s+(\d+)\s+(.*)$")


def check_table_visibility(table, self_pid):
    if len(table) < MIN_VISIBLE_PROCS:
        raise Unavailable("process table looks restricted: %d processes visible (< %d)"
                          % (len(table), MIN_VISIBLE_PROCS))
    if self_pid not in table:
        raise Unavailable("own pid %d missing from ps output" % self_pid)
    pid, seen = self_pid, set()
    while pid > 1:
        if pid in seen or pid not in table:
            raise Unavailable("ancestor pid %d of this process is not visible in ps" % pid)
        seen.add(pid)
        pid = table[pid][0]


def process_table(self_pid):
    """{pid: (ppid, command)} from one ps call; Unavailable if it cannot be trusted."""
    try:
        r = subprocess.run([PS_BIN, "-axww", "-o", "pid=,ppid=,command="], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=PS_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise Unavailable("ps failed: %s" % type(e).__name__)
    if r.returncode != 0:
        raise Unavailable("ps rc=%d" % r.returncode)
    table = {}
    for line in r.stdout.splitlines():
        m = _PS_LINE.match(line)
        if m:
            table[int(m.group(1))] = (int(m.group(2)), m.group(3))
    check_table_visibility(table, self_pid)
    return table


def open_file_table(self_pid, self_cwd=None):
    """(pids, cwd paths, other open paths) from ONE bounded lsof listing."""
    try:
        r = subprocess.run([LSOF_BIN, "-nP", "-w", "-Fpfn"], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=LSOF_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise Unavailable("lsof failed: %s" % type(e).__name__)
    if r.returncode not in (0, 1):
        raise Unavailable("lsof rc=%d" % r.returncode)
    pids, cwds, opens, fd = set(), set(), set(), None
    for line in r.stdout.splitlines():
        tag, val = line[:1], line[1:]
        if tag == "p" and val.isdigit():
            pids.add(int(val))
            fd = None
        elif tag == "f":
            fd = val
        elif tag == "n" and val.startswith("/"):
            (cwds if fd == "cwd" else opens).add(val)
    try:
        mine = os.path.realpath(self_cwd if self_cwd is not None else os.getcwd())
    except OSError as e:
        raise Unavailable("own cwd unreadable: %s" % type(e).__name__)
    if self_pid not in pids:
        raise Unavailable("own pid %d missing from lsof output" % self_pid)
    if mine not in cwds:
        raise Unavailable("own cwd %s missing from lsof output" % mine)
    return pids, cwds, opens


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _flag_value(toks, flag):
    for i, t in enumerate(toks):
        if t == flag and i + 1 < len(toks):
            return toks[i + 1]
        if t.startswith(flag + "="):
            return t[len(flag) + 1:]
    return None


def find_px_runs(table, self_pid):
    """Live `claude ... --name px-*` processes, matched on argv TOKENS.

    ps joins argv with spaces and escapes newlines as \\012, so the command is
    split on single spaces; argv[0] must be `claude` (or node/bun running it) and
    the name flag is the first one after it.
    """
    runs = []
    for pid, (ppid, cmd) in sorted(table.items()):
        if pid == self_pid:
            continue
        toks = cmd.split(" ")
        if os.path.basename(toks[0]) == "claude":
            idx = 0
        elif os.path.basename(toks[0]) in ("node", "bun"):
            idx = next((i for i, t in enumerate(toks[1:3], 1) if os.path.basename(t) == "claude"), None)
        else:
            idx = None
        if idx is None:
            continue
        rest = toks[idx + 1:]
        name = _flag_value(rest, "--name") or _flag_value(rest, "-n")
        if name and name.startswith("px-"):
            runs.append({"pid": pid, "ppid": ppid, "name": name})
    return runs


def run_transcripts(run, table):
    """Transcript files of one live run; Unavailable if none can be located."""
    found = []
    for pid, (ppid, cmd) in table.items():
        if ppid != run["ppid"] or pid == run["pid"]:
            continue
        toks = cmd.split(" ")
        if not any(os.path.basename(t) == "proxy-agent-stream.py" for t in toks[:4]):
            continue
        found.extend(t for t in toks[1:] if t.endswith(".jsonl") or t.endswith(".jsonl.c"))
    if not found:
        # The launcher honours PROXY_AGENT_OUT_DIR / LUNA_OUT_DIR / --out, so the
        # standard names are only a fallback when the stream writer is not visible.
        safe = re.sub(r"[^A-Za-z0-9._-]", "-", run["name"])
        dirs = {STD_OUT_DIR, os.environ.get("PROXY_AGENT_OUT_DIR"), os.environ.get("LUNA_OUT_DIR")}
        for d in sorted(x for x in dirs if x):
            found.extend(glob.glob(os.path.join(glob.escape(d), "*-%s-*.jsonl*" % glob.escape(safe))))
    if not found:
        raise Unavailable("no transcript located for live run %s (pid %d)" % (run["name"], run["pid"]))
    out = []
    for f in found:
        if not os.path.isfile(f):
            raise Unavailable("transcript %s of live run %s does not exist" % (f, run["name"]))
        out.append(f)
        if f.endswith(".jsonl.c") and os.path.isfile(f[:-2]):
            out.append(f[:-2])
    return out


def run_state_sources():
    """(cwds, optional transcript paths) of run-state-active proxy runs."""
    root = os.environ.get("PROXY_AGENT_RUN_STATE_DIR") or os.path.expanduser("~/.local/state/proxy-agent-runs")
    cwds, jsonls = set(), []
    if not os.path.isdir(root):
        return cwds, jsonls
    try:
        entries = sorted(os.listdir(root))
    except OSError as e:
        raise Unavailable("run-state dir unreadable: %s" % type(e).__name__)
    for d in entries:
        run_dir = os.path.join(root, d)
        if not os.path.isdir(os.path.join(run_dir, "active")):
            continue
        try:
            with open(os.path.join(run_dir, "manifest.json"), encoding="utf-8") as fh:
                m = json.load(fh)
            if not isinstance(m, dict):
                raise ValueError("manifest is not an object")
        except (OSError, ValueError) as e:
            raise Unavailable("active run-state %s manifest unreadable: %s" % (d, type(e).__name__))
        if isinstance(m.get("cwd"), str) and m["cwd"]:
            cwds.add(os.path.realpath(m["cwd"]))
        out = m.get("out")
        if isinstance(out, str) and out.endswith(".md"):
            jsonls.extend([out[:-3] + ".jsonl", out[:-3] + ".jsonl.c"])
    return cwds, jsonls


# Characters that make a neighbour part of a DIFFERENT name (`foo` is not a
# reference to `foo-bar`). `.`, `/`, quotes, spaces etc. end a name, so `/tmp/foo/x`,
# `cd foo` and "see foo." all count as references to `foo`. Over-matching only
# keeps a tree longer; it never removes one.
_NAME_CHARS = frozenset(b"abcdefghijklmnopqrstuvwxyz0123456789_@+-")


def _find_names(buf, names):
    """Subset of `names` (lowercase bytes) present in lowercase `buf` as whole tokens."""
    found = set()
    for n in names:
        i = buf.find(n)
        while i != -1:
            j = i + len(n)
            # A buffer edge is unknown context: count it as a boundary (conservative).
            if (i == 0 or buf[i - 1] not in _NAME_CHARS) and (j == len(buf) or buf[j] not in _NAME_CHARS):
                found.add(n)
                break
            i = buf.find(n, i + 1)
    return found


def _key(name):
    return os.fsencode(name).lower()


def _overlap(names):
    """Bytes shared by consecutive scan windows: the longest name plus one byte, so
    a name cut by a window edge is seen whole, with its left neighbour visible in
    the first window that holds it. Re-checking it in the next window's carry may
    lose that neighbour; a window edge counts as a boundary, so that can only
    over-match (keep a tree), never miss a reference."""
    return max(len(n) for n in names) + 1


def _scan_span(fh, path, names, start, end, deadline=None):
    """Names (lowercase bytes) referenced in bytes [start, end) of the open file `fh`.

    Read SCAN_CHUNK_BYTES at a time (bounded memory); each chunk is searched with
    the last _overlap(names) bytes of what came before it. Case-insensitive because
    the macOS filesystem is. A window edge counts as a name boundary (see
    _find_names), so a cut fragment can only match falsely, which keeps a tree
    longer. Coverage must be COMPLETE: an exhausted time budget, or a file that
    ends before `end`, raises Unavailable (fail closed; never "no reference").
    """
    names = set(names)
    if not names or end <= start:
        return set()
    overlap = _overlap(names)
    found, carry, pos = set(), b"", start
    fh.seek(start)
    while pos < end:
        if deadline is not None and time.monotonic() > deadline:
            raise Unavailable("transcript scan exceeded its time budget at %s (byte %d of %d)" % (path, pos, end))
        raw = fh.read(min(SCAN_CHUNK_BYTES, end - pos))
        if not raw:
            raise Unavailable("transcript %s ended at byte %d, before the %d being scanned" % (path, pos, end))
        pos += len(raw)
        found |= _find_names((carry + raw).lower(), names - found)
        carry = (carry + raw)[-overlap:]
    return found


def scan_file(path, names, deadline=None):
    """Names (lowercase bytes) referenced anywhere in one file, byte 0 to its end.

    Any read error raises Unavailable (fail closed).
    """
    if not names:
        return set()
    try:
        with open(path, "rb") as fh:
            return _scan_span(fh, path, names, 0, os.fstat(fh.fileno()).st_size, deadline)
    except OSError as e:
        raise Unavailable("transcript %s unreadable: %s" % (path, type(e).__name__))


def _tail_of(fh, size):
    """The last FINGERPRINT_BYTES of the first `size` bytes of the open file."""
    n = min(size, FINGERPRINT_BYTES)
    fh.seek(size - n)
    return fh.read(n)


class ScanCache:
    """Per-run memo of whole-transcript scans, re-validated against the file on EVERY lookup.

    A transcript is read in full the first time. On a later lookup (the pre-removal
    recheck) the file is checked against what was scanned: if it is the same inode,
    no shorter, and the last FINGERPRINT_BYTES of the scanned region are unchanged,
    it only grew, so just the appended bytes are scanned (starting one overlap early,
    so a name cut by the old end is seen whole); an unchanged file is answered from
    memory; anything else (replaced, truncated, rewritten) is scanned in full again.
    A name the file was never scanned for is scanned over the whole file. A hit is
    never forgotten within a run: over-matching only keeps a tree longer. A failed
    scan raises and stores nothing, so a failure never caches as "no reference".
    """

    def __init__(self):
        # path -> (inode id, size scanned, tail bytes, names scanned, names found)
        self.entries = {}

    def hits(self, path, keys, deadline=None):
        keys = set(keys)
        try:
            with open(path, "rb") as fh:
                st = os.fstat(fh.fileno())
                ident, size = (st.st_dev, st.st_ino), st.st_size
                tail = _tail_of(fh, size)  # taken now, so it describes exactly the bytes scanned below
                prev = self.entries.get(path)
                if prev and prev[0] == ident and size >= prev[1] and _tail_of(fh, prev[1]) == prev[2]:
                    _, old_size, _, names, found = prev
                    found = set(found)
                    if size > old_size and names:  # appended bytes, for names already scanned
                        found |= _scan_span(fh, path, names, max(0, old_size - _overlap(names)), size, deadline)
                    new = keys - names
                    if new:  # names this file was never scanned for: the whole file
                        found |= _scan_span(fh, path, new, 0, size, deadline)
                    names = names | new
                else:  # first sight, or the file was replaced/truncated/rewritten: read all of it again
                    names = keys
                    found = set(prev[4]) if prev else set()
                    found |= _scan_span(fh, path, names, 0, size, deadline)
                self.entries[path] = (ident, size, tail, frozenset(names), frozenset(found))
        except OSError as e:
            raise Unavailable("transcript %s unreadable: %s" % (path, type(e).__name__))
        return found & keys


class Live:
    """One snapshot of every live-owner signal, queried per candidate tree.

    `scanned` is the set of candidate names the transcript/argv scans covered; a
    tree outside it has NOT been checked and is reported as owned (fail closed).
    """

    def __init__(self, scanned, cwds=(), opens=(), argv_hits=(), transcript_hits=(), runs=()):
        self.scanned = {_key(n) for n in scanned}
        self.cwds = set(cwds)
        self.opens = set(opens)
        self.argv_hits = set(argv_hits)
        self.transcript_hits = set(transcript_hits)
        self.runs = list(runs)

    def owner(self, real):
        """Reason a live process/run owns this tree, or None."""
        pre = real + "/"
        if any(c == real or c.startswith(pre) for c in self.cwds):
            return "cwd"
        if any(o == real or o.startswith(pre) for o in self.opens):
            return "open_file"
        key = _key(os.path.basename(real))
        if key not in self.scanned:
            return "unscanned"
        if key in self.argv_hits:
            return "argv"
        if key in self.transcript_hits:
            return "transcript"
        return None


def capture_live(names, self_pid=None, self_cwd=None, cache=None):
    """Snapshot live owners for the candidate `names`; Unavailable if incomplete.

    ps, lsof, argv and run-state are read fresh on every call; transcripts go through
    `cache`, which re-validates each file on every call: an unchanged file is not read
    again, an appended one is read only from where it was last scanned.
    """
    cache = ScanCache() if cache is None else cache
    self_pid = os.getpid() if self_pid is None else self_pid
    table = process_table(self_pid)
    pids, cwds, opens = open_file_table(self_pid, self_cwd)
    runs = find_px_runs(table, self_pid)
    for run in runs:
        # ps and lsof must agree: a live run lsof cannot see is an unverified owner.
        if run["pid"] not in pids and pid_alive(run["pid"]):
            raise Unavailable("lsof does not list live run %s (pid %d)" % (run["name"], run["pid"]))
    sources = []
    for run in runs:
        sources.extend(run_transcripts(run, table))
    rs_cwds, rs_jsonls = run_state_sources()
    cwds = cwds | rs_cwds
    sources.extend(p for p in rs_jsonls if os.path.isfile(p))
    keys = {_key(n) for n in names}
    argv_hits, transcript_hits = set(), set()
    deadline = time.monotonic() + SCAN_BUDGET_S
    for pid, (_ppid, cmd) in table.items():
        if pid != self_pid:
            argv_hits |= _find_names(os.fsencode(cmd).lower(), keys)
    for src in dict.fromkeys(sources):
        transcript_hits |= cache.hits(src, keys, deadline)
    return Live(names, cwds, opens, argv_hits, transcript_hits, runs)


def snapshot(names, cache=None):
    """capture_live with bounded fresh retries; raises the last Unavailable.

    Retries share `cache`, so a retry never re-reads a transcript that already
    scanned cleanly.
    """
    cache = ScanCache() if cache is None else cache
    last = None
    for i in range(LIVE_ATTEMPTS):
        try:
            return capture_live(names, cache=cache)
        except Unavailable as e:
            last = e
            if i + 1 < LIVE_ATTEMPTS:
                time.sleep(LIVE_RETRY_DELAY_S)
    raise last


# --------------------------------------------------------------------- trees

def newest_mtime(path):
    """Newest mtime of the dir and of the per-worktree gitdir HEAD/index/logs.

    In a linked worktree `.git` is a FILE, so `.git/index` does not exist; the
    real index/HEAD live in the gitdir it points at. Raises when that cannot be
    resolved, so the caller fails closed.
    """
    ts = [os.path.getmtime(path)]
    gitp = os.path.join(path, ".git")
    if os.path.exists(gitp):
        ts.append(os.path.getmtime(gitp))
    rc, gitdir = git(path, "rev-parse", "--absolute-git-dir")
    if rc != 0 or not gitdir:
        raise RuntimeError("cannot resolve gitdir")
    for p in ("HEAD", "index", "logs/HEAD"):
        fp = os.path.join(gitdir, p)
        if os.path.exists(fp):
            ts.append(os.path.getmtime(fp))
    return max(ts)


def du_bytes(path):
    r = subprocess.run(["du", "-sk", path], capture_output=True, text=True, timeout=300)
    try:
        return int(r.stdout.split()[0]) * 1024
    except Exception:
        return 0


def open_pr_refs():
    """Branches and PR/issue numbers with an OPEN PR (active work).

    Rajiv ts 1794327017.318029: "remove the ones which are not associated with
    an active issue/pr". Fails closed: if GitHub can't be read, every tree is
    treated as active (nothing is removed by the inactive rule).
    """
    try:
        r = subprocess.run(
            ["gh", "pr", "list", "--repo", "Scribie/heydonna-app", "--state", "open", "--limit", "300",
             "--json", "number,headRefName,body", "-q",
             '.[]|"\\(.number)\\t\\(.headRefName)\\t\\(.body|capture("(?i)closes #(?<n>[0-9]+)")?.n // "")"'],
            capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return None
        branches, nums = set(), set()
        for line in r.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                nums.add(parts[0])
                branches.add(parts[1])
                if len(parts) > 2 and parts[2]:
                    nums.add(parts[2])
        ri = subprocess.run(
            ["gh", "issue", "list", "--repo", "Scribie/heydonna-app", "--state", "open", "--limit", "2000",
             "--json", "number", "-q", ".[].number"], capture_output=True, text=True, timeout=120)
        if ri.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    nums.update(x.strip() for x in ri.stdout.splitlines() if x.strip())
    return branches, nums


def is_active(path, refs):
    if refs is None:
        return True
    branches, nums = refs
    rc, br = git(path, "rev-parse", "--abbrev-ref", "HEAD")
    if rc == 0 and br in branches:
        return True
    digits = set(re.findall(r"\d{4,6}", os.path.basename(path) + " " + (br if rc == 0 else "")))
    return bool(digits & nums)


def classify(path, live, now, refs=None):
    """(action, reason). action is "remove", "keep" or None (silently skipped).

    "remove" requires EVERY gate: aged, no live owner, clean, fully pushed, no
    stash, not tied to an open PR/issue. There is no bypass for inactive trees.
    """
    name = os.path.basename(path)
    if name.startswith(NEVER_PREFIX) or os.path.islink(path) or not os.path.isdir(path):
        return None, "excluded"
    gitp = os.path.join(path, ".git")
    if not os.path.exists(gitp):
        return None, "not_git"
    rc, origin = git(path, "remote", "get-url", "origin")
    if rc != 0 or not any(o in origin for o in ORIGINS):
        return None, "origin"
    if (now - newest_mtime(path)) / 3600 < MIN_AGE_H:
        return None, "too_recent"
    owner = live.owner(os.path.realpath(path))
    if owner:
        return "keep", "live_owner:" + owner
    rc, st = git(path, "status", "--porcelain", "--untracked-files=all")
    if rc != 0:
        return "keep", "status_error"
    if st:
        return "keep", "dirty"
    rc, unpushed = git(path, "log", "HEAD", "--branches", "--not", "--remotes", "--oneline")
    if rc != 0 or unpushed:
        return "keep", "unpushed"
    rc, stash = git(path, "stash", "list")
    if rc != 0 or stash:
        return "keep", "stash"
    if is_active(path, refs):
        return "keep", "active_pr"
    return "remove", ("worktree" if os.path.isfile(gitp) else "clone")


def remove(path, kind):
    real = os.path.realpath(path)
    if os.path.dirname(real) != ROOT or real in ("/", ROOT):
        return False
    if kind == "worktree":
        rc, common = git(real, "rev-parse", "--git-common-dir")
        main_repo = os.path.dirname(os.path.realpath(os.path.join(real, common))) if rc == 0 else None
        if not main_repo:
            return False
        # No --force: git itself refuses a dirty tree, a last guard behind classify().
        r = subprocess.run(["git", "-C", main_repo, "worktree", "remove", real],
                           capture_output=True, text=True, timeout=120)
        return r.returncode == 0
    shutil.rmtree(real)
    return True


def candidate_names(entries):
    """Direct children that could ever be removed: real dirs with a .git whose
    origin matches. Only these are scanned (ROOT also holds thousands of logs).
    A git error keeps the name in, so an error can never hide a tree from the scan.
    """
    out = []
    for n in entries:
        p = os.path.join(ROOT, n)
        if n.startswith(NEVER_PREFIX) or os.path.islink(p) or not os.path.isdir(p):
            continue
        if not os.path.exists(os.path.join(p, ".git")):
            continue
        try:
            rc, origin = git(p, "remote", "get-url", "origin")
        except Exception:
            out.append(n)
            continue
        if rc == 0 and any(o in origin for o in ORIGINS):
            out.append(n)
    return out


def run(apply, min_age_h):
    global MIN_AGE_H
    MIN_AGE_H = min_age_h
    mode = "apply" if apply else "dry"
    now = time.time()
    entries = sorted(os.listdir(ROOT))
    names = candidate_names(entries)
    cache = ScanCache()  # one per run: each transcript is read in full once, then only what is appended
    try:
        live = snapshot(names, cache)
    except Unavailable as e:
        print("UNAVAILABLE live-owner check: %s" % e, file=sys.stderr)
        print("SUMMARY mode=%s remove=0 keep=0 bytes=0 gib=0.0 unavailable=1" % mode)
        return EXIT_UNAVAILABLE
    refs = open_pr_refs()
    if refs is None:
        print("WARN open-PR lookup failed; inactive rule disabled (fail closed)", file=sys.stderr)
    removed = kept = errors = freed = 0
    for name in entries:
        p = os.path.join(ROOT, name)
        try:
            action, why = classify(p, live, now, refs)
        except Exception as e:  # fail closed: never delete on error
            print(f"ERROR {p} {type(e).__name__}: {e}", file=sys.stderr)
            errors += 1
            continue
        if action == "keep":
            kept += 1
            print(f"KEEP {why} {p}")
        elif action == "remove":
            size = du_bytes(p)
            if apply:
                # Fresh snapshot right before deleting; any doubt keeps the tree.
                try:
                    fresh = snapshot([name], cache)
                    action, why = classify(p, fresh, time.time(), refs)
                except Exception as e:
                    print(f"KEEP recheck_failed {type(e).__name__}: {e} {p}")
                    kept += 1
                    continue
                if action != "remove":
                    print(f"KEEP changed:{why} {p}")
                    kept += 1
                    continue
                try:
                    ok = remove(p, why)
                except Exception as e:
                    print(f"ERROR {p} remove {type(e).__name__}: {e}", file=sys.stderr)
                    ok = False
                print(f"{'REMOVED' if ok else 'FAILED'} {why} {size>>20}MiB {p}")
                if ok:
                    removed += 1
                    freed += size
                else:
                    errors += 1
            else:
                removed += 1
                freed += size
                print(f"WOULD_REMOVE {why} {size>>20}MiB {p}")
    print(f"SUMMARY mode={mode} remove={removed} keep={kept} bytes={freed} gib={freed/2**30:.1f}"
          + (f" errors={errors}" if errors else ""))
    return EXIT_ERRORS if errors else 0


def _proxy_child(path):
    """Real path of a direct child of PROXY_WORKTREES, else None."""
    real = os.path.realpath(path)
    root = os.path.realpath(PROXY_WORKTREES)
    if os.path.dirname(real) != root or real in ("/", root):
        return None
    return real


def classify_proxy_worktree(path, live, now):
    """(action, reason) for one /private/tmp/proxy-worktrees child.

    action is "remove" (clean, pushed, linked worktree), "patch" (dirty,
    unpushed or stashed: never delete), "keep", or None (not a candidate).
    Age is 24h on the newest mtime. Live owners are kept. A non-linked checkout
    is kept: this pass only `git worktree remove`s, it never rmtrees a clone.
    """
    name = os.path.basename(path)
    if name.startswith(NEVER_PREFIX) or os.path.islink(path) or not os.path.isdir(path):
        return None, "excluded"
    if _proxy_child(path) is None:
        return None, "outside"
    gitp = os.path.join(path, ".git")
    if not os.path.exists(gitp):
        return None, "not_git"
    rc, origin = git(path, "remote", "get-url", "origin")
    if rc != 0 or not any(o in origin for o in ORIGINS):
        return "keep", "origin"
    try:
        age_h = (now - newest_mtime(path)) / 3600
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return "keep", "age_unknown"
    if age_h < PROXY_WT_MIN_AGE_H:
        return "keep", "too_recent"
    if not os.path.isfile(gitp):
        return "keep", "not_linked_worktree"
    owner = live.owner(os.path.realpath(path))
    if owner:
        return "keep", "live_owner:" + owner
    rc, st = git(path, "status", "--porcelain", "--untracked-files=all")
    if rc != 0:
        return "keep", "status_error"
    # This HEAD only. Linked worktrees share one repo, so --branches would treat a
    # sibling's unpushed commit as this tree's and refuse every clean checkout.
    rc, unpushed = git(path, "log", "HEAD", "--not", "--remotes", "--oneline")
    if rc != 0:
        return "keep", "unpushed_unknown"
    rc, stash = git(path, "stash", "list")
    if rc != 0:
        return "keep", "stash_unknown"
    if st or unpushed or stash:
        why = "dirty" if st else ("unpushed" if unpushed else "stash")
        return "patch", why
    return "remove", "worktree"


def save_worktree_patch(path):
    """Write status, HEAD diff, untracked diffs and unpushed commits. Never deletes.

    Returns the patch path. A write failure raises; the caller keeps the tree.
    """
    real = _proxy_child(path)
    if real is None:
        raise RuntimeError("refusing to patch a path outside proxy-worktrees")
    os.makedirs(PATCH_DIR, mode=0o700, exist_ok=True)
    base = os.path.basename(real)
    if base in ("", ".", "..") or os.sep in base:
        raise RuntimeError("refusing patch name %r" % base)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest = os.path.join(PATCH_DIR, "%s-%s.patch" % (stamp, base))
    if os.path.exists(dest):
        dest = os.path.join(PATCH_DIR, "%s-%s-%d.patch" % (stamp, base, os.getpid()))
    chunks = []
    _rc, status = git(real, "status", "--porcelain", "--untracked-files=all")
    chunks.append("### status\n%s\n" % status)
    diff = subprocess.run(["git", "--no-optional-locks", "-C", real, "diff", "HEAD"],
                          capture_output=True, text=True, timeout=120)
    chunks.append("### diff HEAD\n%s" % (diff.stdout or ""))
    _rc, others = git(real, "ls-files", "--others", "--exclude-standard")
    for rel in others.splitlines():
        if not rel or rel.startswith("../") or os.path.isabs(rel):
            continue
        full = os.path.join(real, rel)
        if not os.path.isfile(full) or os.path.islink(full):
            chunks.append("### untracked-skipped %s\n" % rel)
            continue
        shown = subprocess.run(
            ["git", "--no-optional-locks", "diff", "--no-index", "--", "/dev/null", full],
            capture_output=True, text=True, timeout=60)
        chunks.append(shown.stdout or "")
    _rc, unpushed = git(real, "log", "HEAD", "--not", "--remotes", "--pretty=%H")
    if unpushed:
        oldest = unpushed.splitlines()[-1]
        packed = subprocess.run(
            ["git", "--no-optional-locks", "-C", real, "format-patch", "--stdout", "%s^..HEAD" % oldest],
            capture_output=True, text=True, timeout=120)
        chunks.append("### unpushed commits\n%s" % ((packed.stdout or packed.stderr or "")))
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("".join(chunks))
    return dest


def remove_proxy_worktree(path):
    """git worktree remove (no --force) for one linked child. Never rmtree."""
    real = _proxy_child(path)
    if real is None or not os.path.isfile(os.path.join(real, ".git")):
        return False
    rc, common = git(real, "rev-parse", "--git-common-dir")
    main_repo = os.path.dirname(os.path.realpath(os.path.join(real, common))) if rc == 0 else None
    if not main_repo:
        return False
    r = subprocess.run(["git", "-C", main_repo, "worktree", "remove", real],
                       capture_output=True, text=True, timeout=120)
    return r.returncode == 0


def _proxy_names(root):
    names = []
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return names
    for name in entries:
        path = os.path.join(root, name)
        if name.startswith(NEVER_PREFIX) or os.path.islink(path) or not os.path.isdir(path):
            continue
        if os.path.exists(os.path.join(path, ".git")):
            names.append(name)
    return names


def run_proxy_worktrees(apply):
    """Retired 24h dry-run. Rajiv ts 1796198355.584199: no age gate; a direct child
    stays only for a live `name <lane>` process or an open issue/PR. The scheduled
    implementation is worktree-lru-cleanup.cleanup_proxy_lane_worktrees.
    """
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worktree-lru-cleanup.py")
    if not os.path.isfile(here):
        print("UNAVAILABLE worktree-lru-cleanup.py is not beside this script", file=sys.stderr)
        return 75
    import importlib.util
    spec = importlib.util.spec_from_file_location("worktree_lru_cleanup_prune", here)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    report = mod.cleanup_proxy_lane_worktrees(apply=apply)
    removed = report.get("removed") or []
    kept = report.get("kept") or []
    mode = "apply" if apply else "dry"
    print("SUMMARY mode=%s root=%s remove=%d keep=%d error=%s"
          % (mode, report.get("root"), len(removed), len(kept), report.get("error") or "-"))
    return 1 if report.get("error") else 0


def _run_proxy_worktrees_retired_24h(apply):
    """Unreachable historical 24h pass. Not called. Kept out of the scheduled path."""
    mode = "apply" if apply else "dry"
    root = PROXY_WORKTREES
    if not os.path.isdir(root):
        print("SUMMARY mode=%s root=%s scanned=0 remove=0 patch=0 keep=0 missing=1" % (mode, root))
        return 0
    now = time.time()
    names = _proxy_names(root)
    aged = []
    for name in names:
        path = os.path.join(root, name)
        try:
            if (now - newest_mtime(path)) / 3600 >= PROXY_WT_MIN_AGE_H:
                aged.append(name)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            aged.append(name)  # fail closed: an unknown age is checked, never skipped as young
    cache = ScanCache()
    live = None
    if aged:
        try:
            live = snapshot(aged, cache)
        except Unavailable as e:
            print("UNAVAILABLE live-owner check: %s" % e, file=sys.stderr)
            print("SUMMARY mode=%s root=%s scanned=%d remove=0 patch=0 keep=0 unavailable=1"
                  % (mode, root, len(names)))
            return EXIT_UNAVAILABLE
    removed = patched = kept = errors = 0
    for name in names:
        path = os.path.join(root, name)
        try:
            action, why = classify_proxy_worktree(path, live if live is not None else Live([]), now)
        except Exception as e:
            print("ERROR %s %s: %s" % (path, type(e).__name__, e), file=sys.stderr)
            errors += 1
            continue
        if action is None:
            continue
        if action == "keep":
            kept += 1
            print("KEEP %s %s" % (why, path))
        elif action == "patch":
            if not apply:
                patched += 1
                print("WOULD_PATCH %s %s" % (why, path))
                continue
            try:
                dest = save_worktree_patch(path)
            except Exception as e:
                print("KEEP patch_failed %s: %s %s" % (type(e).__name__, e, path))
                kept += 1
                errors += 1
                continue
            patched += 1
            print("PATCHED %s %s %s" % (why, dest, path))
        elif action == "remove":
            if not apply:
                removed += 1
                print("WOULD_REMOVE %s %s" % (why, path))
                continue
            try:
                fresh = snapshot([name], cache)
                action, why = classify_proxy_worktree(path, fresh, time.time())
            except Exception as e:
                print("KEEP recheck_failed %s: %s %s" % (type(e).__name__, e, path))
                kept += 1
                continue
            if action != "remove":
                print("KEEP changed:%s %s" % (why, path))
                kept += 1
                continue
            try:
                ok = remove_proxy_worktree(path)
            except Exception as e:
                print("ERROR %s remove %s: %s" % (path, type(e).__name__, e), file=sys.stderr)
                ok = False
            print("%s %s %s" % ("REMOVED" if ok else "FAILED", why, path))
            if ok:
                removed += 1
            else:
                errors += 1
    print("SUMMARY mode=%s root=%s scanned=%d remove=%d patch=%d keep=%d%s"
          % (mode, root, len(names), removed, patched, kept, (" errors=%d" % errors) if errors else ""))
    return EXIT_ERRORS if errors else 0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min-age-h", type=float, default=6.0)
    ap.add_argument("--proxy-worktrees", action="store_true",
                    help="proxy-lane worktrees only: keep a live name <lane> process or an open issue/PR; "
                         "no 24h gate. Delegates to worktree-lru-cleanup.py.")
    a = ap.parse_args(argv)
    if a.proxy_worktrees:
        return run_proxy_worktrees(a.apply)
    # --apply was SUSPENDED 2026-11-14 (CTO C0ALZJHGE49 thread 1794620812.281589, ts 1794622323.826599) after it removed
    # the live px-mop-permit-chain2 worktree: the old check saw only process cwds, not paths a live run edits by
    # absolute path. Resumed once the live-owner check (lsof, argv, live-run transcript tails, run-state) had tests.
    # Re-suspension (CTO ts 1794628413.942469) lifted 2026-11-14 after full-transcript coverage + pre-delete refresh
    # (CTO APPROVE ts 1794629442.913879, reviewed sha 333b56dc…).
    return run(a.apply, a.min_age_h)


if __name__ == "__main__":
    sys.exit(main())

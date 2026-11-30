"""Slow-origin control for the Rule 62 merge probe on a partial-clone donor (CTO REVISE of 9a4b0432,
C0ALZJHGE49 thread 1796002300.139049, ts 1796003031.713559).

Two DIVERGED branches change the same file (disjoint hunks) and the donor is a blob:none clone, so the
required blobs are absent from every local object store. A git trace (GIT_TRACE2_EVENT) records every git
process the admission script and its children start:

* slow origin: every upload-pack after the first (the ref fetch) stalls. The ONE batched hydration fetch
  must time out, admission must refuse with the typed reason, and NO merge-tree and NO second fetch may
  start after the hydration deadline.
* cold probe: the origin is fast. The single bounded hydration fetch succeeds, the hunk decision is made,
  and merge-tree runs without fetching anything.

Set PM_ADMIT_SCRIPT_UNDER_TEST to run the same control against another copy of the script.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

SCRIPT = Path(os.environ.get("PM_ADMIT_SCRIPT_UNDER_TEST") or
              Path(__file__).parents[1] / "shared-assets/claude/scripts/ci/pm-admit-ci.sh")
GIT = subprocess.check_output(["bash", "-c", "command -v git"], text=True).strip()
SLOW_SECONDS = 6


def _git(cwd, *args):
    return subprocess.check_output([GIT, "-C", str(cwd), *args], text=True).strip()


def _fixture(tmp_path, slow):
    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    subprocess.check_call([GIT, "init", "-q", "-b", "main", str(origin)])
    for key, value in [("user.name", "Fixture"), ("user.email", "fixture@example.invalid"),
                       ("commit.gpgsign", "false"), ("uploadpack.allowFilter", "true"),
                       ("uploadpack.allowAnySHA1InWant", "true")]:
        _git(origin, "config", key, value)
    shared = origin / "shared.txt"
    lines = [f"line {i}\n" for i in range(1, 401)]
    shared.write_text("".join(lines))
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "switch", "-qc", "topic")
    shared.write_text("topic edit\n" + "".join(lines[1:]))
    _git(origin, "commit", "-qam", "topic")
    head = _git(origin, "rev-parse", "HEAD")
    _git(origin, "update-ref", "refs/pull/123/head", head)
    _git(origin, "switch", "-q", "main")
    shared.write_text("".join(lines[:389]) + "main edit\n" + "".join(lines[390:]))
    _git(origin, "commit", "-qam", "main")
    subprocess.check_call([GIT, "clone", "-q", "--filter=blob:none", "--no-checkout",
                           f"file://{origin}", str(checkout)])
    assert _git(checkout, "config", "--get", "remote.origin.promisor") == "true"

    # Every upload-pack after the first (the probe's ref fetch) is slow when `slow`; all are logged.
    uploadpack = tmp_path / "uploadpack.sh"
    uploadpack.write_text(
        f'#!/bin/bash\nn=$(($(cat "{tmp_path}/n" 2>/dev/null || echo 0) + 1)); echo $n > "{tmp_path}/n"\n'
        f'echo "upload-pack $n" >> "{tmp_path}/uploadpack.log"\n'
        + (f'[ "$n" -lt 2 ] || sleep {SLOW_SECONDS}\n' if slow else "")
        + f'exec "{GIT}" upload-pack "$@"\n')
    uploadpack.chmod(0o755)
    (tmp_path / ".gitconfig").write_text(f"[remote \"origin\"]\n\tuploadpack = {uploadpack}\n")
    (tmp_path / ".claude/logs").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n" + f'''
import sys
args = sys.argv[1:]
if args[:2] == ["pr", "view"]:
    field = args[args.index("--json") + 1]
    print({{"headRefOid,mergeable": "{head} MERGEABLE", "headRefOid": "{head}", "state": "OPEN",
           "baseRefName": "main"}}[field])
else:
    sys.exit(1)
''')
    gh.chmod(0o755)
    return checkout, bin_dir, head


def _run(tmp_path, slow):
    checkout, bin_dir, head = _fixture(tmp_path, slow)
    trace = tmp_path / "trace.jsonl"
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", HOME=str(tmp_path),
               GIT_CONFIG_GLOBAL=str(tmp_path / ".gitconfig"), TMPDIR="/tmp", PM_ADMIT_RETRY_SLEEP="0",
               PM_ADMIT_DRY_REPO=str(checkout), PM_ADMIT_HYDRATE_TIMEOUT="1",
               GIT_TRACE2_EVENT=str(trace))
    # Repo-less git calls in the prelude resolve against the donor checkout.
    started = time.monotonic()
    result = subprocess.run(["bash", str(SCRIPT), "--merge-only", "123", "--dry-run"], env=env, cwd=checkout,
                            capture_output=True, text=True, timeout=60)
    elapsed = time.monotonic() - started
    argvs = []
    for line in trace.read_text().splitlines():
        event = json.loads(line)
        if event.get("event") == "start":
            argvs.append(event["argv"])
    return result, elapsed, argvs, (tmp_path / "uploadpack.log").read_text().splitlines()


def _fetches(argvs):
    return [a for a in argvs if "fetch" in a[:4] and "upload-pack" not in a]


def _starts(argvs, command):
    return [a for a in argvs if command in a[:6]]


def test_slow_origin_hydration_timeout_refuses_before_merge_tree(tmp_path):
    result, elapsed, argvs, uploads = _run(tmp_path, slow=True)
    out = result.stdout + result.stderr
    assert result.returncode == 2, out
    assert "MAIN_MERGE_REASON: decision=refuse reason=none rule=62" in out, out
    assert "REFUSE: Rule 62 hunk/symbol overlap could not be verified; retry admission" in out, out
    # The ONE hydration fetch (the second upload-pack) was the last network call: no lazy or second fetch after it.
    assert uploads == ["upload-pack 1", "upload-pack 2"], (uploads, out)
    assert len(_fetches(argvs)) == 2, _fetches(argvs)
    assert _starts(argvs, "merge-tree") == [], _starts(argvs, "merge-tree")
    assert elapsed < SLOW_SECONDS + 10, elapsed


def test_cold_probe_bounded_single_fetch_succeeds_and_merge_tree_does_not_fetch(tmp_path):
    result, elapsed, argvs, uploads = _run(tmp_path, slow=False)
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "MAIN_MERGE: skipped" in out, out
    assert uploads == ["upload-pack 1", "upload-pack 2"], (uploads, out)  # ref fetch + ONE batched hydration
    assert len(_fetches(argvs)) == 2, _fetches(argvs)
    assert len(_starts(argvs, "merge-tree")) == 1, argvs
    assert not [a for a in _fetches(argvs) if "--stdin" in a], "merge-tree lazily fetched"

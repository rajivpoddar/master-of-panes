#!/usr/bin/env python3
"""ONE paid CI/E2E round per PR (paid-round gate for pm-admit-ci.sh, the ONLY path that dispatches CI/E2E).

Directive (Rajiv C0ALZJHGE49 thread 1795841629.732639, ts 1795845160.422969 + ts 1795845739.605399):
"yes, admin merge after testing with remote box. the qa videos should be posted to slack for review".
Each PR gets ONE paid CI/E2E round.  Every later head is proved on remote boxes scoped to the failing tests and then
merged by a head-pinned S167 admin merge; no further paid round is dispatched.
CI admission is PM-owned (Rajiv ts 1795848120.047269: "cto is not supposed to admit ci at all, only do merges"): admit.py refuses to dispatch.

ACTIVATION = an exact `ci-head:<sha>` labeled event (the same source pm-admit-cap.py counts).  Its workflow runs are every ci.yml / e2e.yml
`pull_request` run on that head that is NOT a label-wrapper (a wrapper is a gate-only run whose "Require exemption or exact-head real CI/E2E
success" step ran; a non-wrapper run is the activation run by construction).  ALL such runs are read (not just the latest per workflow), so a later
no-op rerun can never hide an earlier executed attempt.  Per run, from its jobs (all attempts):
  executed    a LANE job started and did not end skipped (lane = every job except the gate jobs classify-change-scope, literal-test-reads, test)
  queued      the run or a job is still queued / in progress and no lane job has started: an activation in flight
  idle        completed and no lane job executed (gate-only / classifier-skipped): NOT a paid round
  unresolved  no job rows to judge by
No elapsed-time proxy is used: a lane job that fails in two seconds still executed.  A jobs read that fails is UNAVAILABLE (rc 11), never "free".
Per ADMITTED head: executed > queued > unresolved > idle; an admitted head with no visible activation run is unresolved.
Executed, queued and unresolved heads all BLOCK a new paid write: an unresolved prior activation is never treated as free.

CANCELLED_UNEXECUTED (PM brief 2026-12-08, PR #16123: ci.yml 47811458073 concluded cancelled with all 17 lane jobs cancelled before a runner took them; only a teardown job ran):
a run that concluded cancelled and whose substantive jobs never did work (cancelled before a runner/step, skipped) is cancelled_unexecuted, not executed.  GitHub stamps
started_at on a job it cancels while queued, so a cancelled job counts as work only when a runner took it or a step began; teardown/receipt bookkeeping jobs are not
substantive.  A lane whose only runs are cancelled_unexecuted is NOT covered (same as a lane with no run, below).

INCOMPLETE DISPATCH (PM brief 2026-12-08, PR #16151: the GitHub Actions incident of 7 Dec 19:29-20:09Z created the E2E run and never the ci.yml run for a head):
a head counts as a completed/executed round for ITS OWN re-admission only when every REQUIRED lane has an activation run that did work.  Required lanes come from the
caller (--require, the trusted classifier's ci_required / e2e_required); the default is ci.yml, which every admitted (non-exempt) PR requires.  e2e.yml is
required only when the classifier says so, because a docs-sync PR's e2e activation run is a gate-only wrapper (excluded above) and must not read as missing.
A head with at least one activation run, no run in a required workflow, nothing live, and its newest run older than DISPATCH_GRACE_S is
`incomplete_dispatch`: the round never completed, so re-admission dispatches again WITHOUT the override (rc 0; the caller's same-head re-arm fires the label
event, which starts both workflows because no per-workflow dispatch exists); an earlier incomplete head is NOT a paid round and never blocks a later head.  Inside the grace window
the missing lane may only be GitHub lag: that stays `unresolved` (blocked, no write).  A live lane always wins (in_flight): a re-arm would cancel it.
A head with NO visible run at all is the same case for every required lane: unresolved until its newest ci-head label event is older than the grace window
(read from the PR events only then, once per gate; unreadable -> stays unresolved), then incomplete_dispatch.

gate --repo R --pr N --head SHA [--repo-dir DIR] [--dry-run]
  rc 0   dispatch: no earlier activation blocks, OR this head's own activation is still in flight (the caller keeps ALREADY_ADMITTED), OR a logged override
  rc 21  BOX_ROUND_REQUIRED / PAID_ROUND_UNRESOLVED: nothing is dispatched; prints the box test list
         (an earlier head's paid/queued/unresolved activation, or this head's own COMPLETED activation: re-arming it would be a second paid pair)
  rc 11  UNAVAILABLE (GitHub/git unreadable): the caller refuses, never assumes round 0
  rc 64  usage
The last line is `paid_round_same_head=<none|idle|in_flight|completed_paid|unresolved|incomplete_dispatch>` for the caller's re-arm block; when a required lane has no activation
run it is preceded by `paid_round_missing=<workflow,...>`.  --require <ci.yml,e2e.yml> names the required lanes (default ci.yml).

Override (logged), the ONLY way past a block: PM_ADMIT_PAID_ROUND_OVERRIDE=rajiv:<ts>@<pr>:<sha>  (exact pr and head).
Only Rajiv may override this gate (Rajiv C0ALZJHGE49 thread 1796273800.656419, ts 1796278367.179789: "overrides should come to me instead of the cto"):
a cto:<ts>@<pr>:<sha> token is REFUSED with PAID_ROUND_OVERRIDE_REQUIRES_RAJIV and the gate stays closed (rc 21).  PM_ADMIT_CAP_OVERRIDE is a different gate and is unchanged.
A PR-authored CI-input change (`.github/workflows/**`, non-test `scripts/ci/**`) is NOT an automatic exception: a second paid pair for it needs that pinned
authority.  Rule 62's CI-input merge of main (a remote-box step) is decided by the admission integration check, not here.

E2E coverage in the box packet comes from change_scope --select-e2e-specs, run with the TRUSTED classifier (change_scope.py + e2e-functional-areas.json +
change-scope-rules.json read with `git show` from the pinned app-repo origin/main commit into a fresh temp dir, run isolated with a scrubbed env) against a VERIFIED
detached checkout of the exact head.  The PR checkout is DATA ONLY: PR-authored classifier code or rules never execute on the PM host (CTO REVISE on MoP 6a6f9f1e).
The packet names the trusted main sha and the sha256 of the classifier and its rules.
Only mode=none reason=no_area is a verified "none"; a failure, mode=failed, any other none reason, or an unverified checkout leaves coverage UNRESOLVED
(SELECT_ON_BOX), never "none selected".  For selected specs the receipt lists each spec's MP4 for Slack review.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load_verdict():
    spec = importlib.util.spec_from_file_location("pm_admit_verdict", HERE / "pm-admit-verdict.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pav = _load_verdict()
Unavailable = pav.Unavailable
DEFAULT_REPO = pav.DEFAULT_REPO
SHA_RE = pav.SHA_RE
EXIT_BOX, EXIT_UNAVAILABLE, EXIT_USAGE = 21, 11, 64
OVERRIDE_ENV = "PM_ADMIT_PAID_ROUND_OVERRIDE"
OVERRIDE_RE = re.compile(r"(cto|rajiv):(\d+\.\d+)@(\d+):([0-9a-f]{40})")
REFUSE_CTO = "PAID_ROUND_OVERRIDE_REQUIRES_RAJIV (Rajiv ts 1796278367.179789)"
LOG = Path(os.environ.get("PM_ADMIT_PAID_ROUND_LOG") or Path.home() / ".claude/logs/pm-admit-skip.log")
MAX_LIST = 25
RED_JOB = {"failure", "timed_out", "startup_failure"}
CI_INPUT_PREFIXES = (".github/workflows/",)
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|test_[^/]*|[^/]*[._-]tests?\.[^/]+|[^/]*\.(test|spec)\.[^/]+)($|/)")
# Gate / bookkeeping jobs of ci.yml and e2e.yml: scope/gate jobs, plus cleanup and receipt jobs that can run (and even fail) when every test job was cancelled
# (#16123: teardown-convex-deploy-check failed in 7 s while all 17 CI lane jobs were cancelled before a runner took them).  Every OTHER job is a lane job, so an
# unknown or renamed job counts as lane work (blocks, never leaks a paid round).
GATE_JOB = re.compile(r"classify-change-scope|literal-test-reads|test|teardown-[a-z0-9-]+|rerun-on-infra-failure|e2e-log-capture|ci-receipt-publish|unit-cost-receipt")
LIVE_STATUS = {"queued", "in_progress", "waiting", "pending", "requested"}
BLOCKING = ("executed", "queued", "unresolved")
VERIFIED_NONE_REASON = "no_area"
LANE_WORKFLOWS = ("ci.yml", "e2e.yml")
DEFAULT_REQUIRED = ("ci.yml",)  # every admitted (non-exempt) PR requires CI; e2e.yml only when the caller's classifier says e2e_required
DISPATCH_GRACE_S = 120  # a lane with no run younger than this may be GitHub lag, not a miss (the admission-time poll already waited ~90 s)


def log(line: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%S%z") + " " + line + "\n")
    except OSError:
        pass


def runs_of(repo: str, head: str):
    """Every ci.yml / e2e.yml `pull_request` run on this head (all of them, newest first)."""
    runs = []
    for page in pav.gh_pages(f"repos/{repo}/actions/runs?head_sha={head}&per_page=100"):
        got = page.get("workflow_runs") if isinstance(page, dict) else None
        if not isinstance(got, list):
            raise Unavailable("runs: bad_page")
        for run in got:
            if not isinstance(run, dict):
                raise Unavailable("runs: bad_run")
            if pav.workflow_key(run) is None or run.get("head_sha") not in (None, head):
                continue
            event = run.get("event")
            if not isinstance(event, str) or not event:
                raise Unavailable("runs: bad_run_event")
            if event != "pull_request":
                continue
            if type(run.get("id")) is not int:
                raise Unavailable("runs: bad_run_id")
            if not isinstance(run.get("status"), str):
                raise Unavailable("runs: bad_run_status")
            runs.append(run)
    return sorted(runs, key=lambda r: (str(r.get("run_started_at") or r.get("created_at") or ""), r["id"]), reverse=True)


def jobs_of(repo: str, run_id: int):
    """Jobs of EVERY attempt of the run (steps included)."""
    jobs = []
    for page in pav.gh_pages(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=all"):
        got = page.get("jobs") if isinstance(page, dict) else None
        if not isinstance(got, list):
            raise Unavailable(f"jobs {run_id}: bad_page")
        for j in got:
            if not isinstance(j, dict):
                raise Unavailable(f"jobs {run_id}: bad_job")
            jobs.append(j)
    return jobs


def is_wrapper_jobs(jobs) -> bool:
    """The label-wrapper gate step ran in this run's jobs (same definition as pm-admit-verdict.is_wrapper)."""
    for job in jobs:
        steps = job.get("steps")
        if steps is None:
            continue
        if not isinstance(steps, list):
            raise Unavailable("jobs: bad_steps")
        for step in steps:
            if (isinstance(step, dict) and isinstance(step.get("name"), str) and pav.WRAPPER_GATE_STEP.search(step["name"])
                    and step.get("conclusion") in pav.WRAPPER_GATE_RAN):
                return True
    return False


def lane_jobs(jobs):
    return [j for j in jobs if not GATE_JOB.fullmatch(str(j.get("name") or "").strip())]


def job_ran(job) -> bool:
    """A lane job that did work: it was not skipped, and it was not cancelled before it started.

    GitHub stamps started_at on a job it cancels while still queued (runner_name null/empty, steps []), so started_at proves nothing for a cancelled job
    (#16123: 17 CI lane jobs "started" and "completed" in the same second).  A cancelled job did work only when a runner took it or a step began."""
    if job.get("status") == "in_progress":
        return True
    conclusion = str(job.get("conclusion") or "")
    if conclusion in ("", "skipped"):
        return False
    if conclusion == "cancelled":
        steps = job.get("steps")
        return bool(job.get("runner_name") or job.get("runner_id") or (isinstance(steps, list) and any(isinstance(s, dict) and s.get("started_at") for s in steps)))
    return True


def classify_run(run, jobs) -> dict:
    live = str(run.get("status")) in LIVE_STATUS or any(str(j.get("status") or "completed") in LIVE_STATUS for j in jobs)
    if any(job_ran(j) for j in lane_jobs(jobs)):
        state = "executed"
    elif live:
        state = "queued"
    elif not jobs:
        state = "unresolved"
    elif str(run.get("conclusion")) == "cancelled":
        state = "cancelled_unexecuted"  # cancelled before any substantive job did work: no paid round consumed, and the lane never executed
    else:
        state = "idle"
    return {"run": run, "jobs": jobs, "state": state, "live": live}


def _epoch(value):
    """ISO-8601 GitHub timestamp -> epoch seconds, None when absent or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _newest_run_age(records, now: float):
    """Seconds since the newest created/started time over the head's activation runs; None when no time is readable (never treated as old)."""
    stamps = [t for r in records for t in (_epoch(r["run"].get("created_at")), _epoch(r["run"].get("run_started_at"))) if t is not None]
    return (now - max(stamps)) if stamps else None


def labeled_times(repo: str, pr: int) -> dict:
    """{head: epoch of its newest `ci-head:<head>` labeled event} (the events pav.admitted_heads reads); heads with no readable time are absent."""
    out = {}
    for page in pav.gh_pages(f"repos/{repo}/issues/{pr}/events?per_page=100"):
        if not isinstance(page, list):
            raise Unavailable("events: bad_page")
        for ev in page:
            if not isinstance(ev, dict) or ev.get("event") != "labeled":
                continue
            label = ev.get("label")
            name = label.get("name") if isinstance(label, dict) else None
            m = pav.HEAD_LABEL.fullmatch(name) if isinstance(name, str) else None
            t = _epoch(ev.get("created_at"))
            if m and t is not None:
                out[m.group(1)] = max(out.get(m.group(1), 0.0), t)
    return out


def head_state(repo: str, head: str, required=DEFAULT_REQUIRED, now=None, labeled_at=None) -> dict:
    """State of one ADMITTED head from all of its non-wrapper runs -> {kind, live, runs:[(run, jobs)], records, missing}.

    missing: required workflows with NO activation run that did work (wrapper runs and runs cancelled_unexecuted never count).  With a required workflow missing and nothing live, the head did not complete its
    dispatch: kind = incomplete_dispatch once its newest run (or, with no run at all, its newest ci-head label event, via labeled_at()) is older than DISPATCH_GRACE_S
    (GitHub never created the run; NOT a paid round, never blocks), else unresolved (maybe GitHub lag, or no readable time; blocks, never free).
    A live lane keeps the kind it has (in_flight)."""
    records = []
    for run in runs_of(repo, head):
        jobs = jobs_of(repo, run["id"])
        if is_wrapper_jobs(jobs):
            continue
        records.append(classify_run(run, jobs))
    states = {r["state"] for r in records}
    now_ts = time.time() if now is None else now
    if not records:
        kind = "unresolved"  # admitted, but no activation run is visible: a pending activation, never free (until the label is older than the grace window)
    else:
        kind = next((k for k in ("executed", "queued", "unresolved") if k in states), "idle")
    live = any(r["live"] for r in records)
    executed = [(r["run"], r["jobs"]) for r in records if r["state"] == "executed"]
    present = {pav.workflow_key(r["run"]) for r in records if r["state"] != "cancelled_unexecuted"}  # a lane whose only runs were cancelled before any work is not covered
    unexecuted = [f"{pav.workflow_key(r['run'])}:{r['run']['id']}" for r in records if r["state"] == "cancelled_unexecuted"]
    missing = [w for w in required if w not in present]
    age = None
    if missing and not live:
        if records:
            age = _newest_run_age(records, now_ts)
        else:
            labeled = labeled_at() if labeled_at else None
            age = (now_ts - labeled) if labeled is not None else None
        kind = "incomplete_dispatch" if age is not None and age > DISPATCH_GRACE_S else "unresolved"
    return {"head": head, "kind": kind, "live": live, "runs": executed, "records": records, "missing": missing, "unexecuted": unexecuted}


def paid_state(repo: str, pr: int, head: str, required=DEFAULT_REQUIRED, now=None):
    """-> (blockers, same) for the admitted heads of this PR.

    blockers: earlier admitted heads (newest first) whose activation executed, is queued, or is unresolved.  same: this head's own state or None
    when this head was never admitted."""
    admitted = [h for h, _ in pav.admitted_heads(repo, pr)]
    blockers, same = [], None
    times = {}
    read = []

    def labeled_at(h):
        def get():  # the label events are read only when a head shows no run at all, once per gate; unreadable -> no time -> stays unresolved
            if not read:
                read.append(True)
                try:
                    times.update(labeled_times(repo, pr))
                except Unavailable:
                    pass
            return times.get(h)
        return get

    for h in admitted:
        st = head_state(repo, h, required, now, labeled_at(h))
        if h == head:
            same = st
        elif st["kind"] in BLOCKING:
            blockers.append(st)
    return blockers, same


def same_head_label(same) -> str:
    if same is None:
        return "none"
    if same["kind"] in ("executed", "queued") and same["live"]:
        return "in_flight"
    if same["kind"] == "incomplete_dispatch":
        return "incomplete_dispatch"
    if same["kind"] == "executed":
        return "completed_paid"
    if same["kind"] == "unresolved":
        return "unresolved"
    return "idle"


def parse_override(value: str, pr: int, head: str):
    """Only a rajiv:<ts>@<pr>:<head> token pinned to this exact pr and head is a valid paid-round override (cto tokens are refused)."""
    m = OVERRIDE_RE.fullmatch((value or "").strip())
    if m and m.group(1) == "rajiv" and int(m.group(3)) == pr and m.group(4) == head:
        return f"{m.group(1)}:{m.group(2)}@{pr}:{head}"
    return None


def is_cto_override(value: str) -> bool:
    m = OVERRIDE_RE.fullmatch((value or "").strip())
    return bool(m and m.group(1) == "cto")


def is_ci_input(path: str) -> bool:
    if path.startswith(CI_INPUT_PREFIXES):
        return True
    return path.startswith("scripts/ci/") and not TEST_PATH.search(path)


def ci_input_delta(repo_dir: str, prev: str, head: str, main_ref: str = "origin/main"):
    """PR-authored files changed prev..head that are CI inputs (main-merge changes excluded by intersecting with the PR's own files)."""
    delta = {f for f in pav.git(repo_dir, "diff", "--no-renames", "--name-only", "-z", prev, head, "--").split("\0") if f}
    mine = pav.pr_files(repo_dir, main_ref, head)
    return sorted(f for f in delta & mine if is_ci_input(f))


def merged_main(repo_dir: str, prev: str, head: str) -> bool:
    chain = pav.git(repo_dir, "rev-list", "--first-parent", "--parents", f"{prev}..{head}").splitlines()
    return any(len(line.split()) >= 3 for line in chain)


def nearest_tests(repo_dir: str, head: str, files):
    """Nearest-owner tests for the overlapping files: tracked test files sharing the file's stem (rule 62 overlap tests)."""
    tracked = [p for p in pav.git(repo_dir, "ls-tree", "-r", "--name-only", head).splitlines() if p]
    tests = [p for p in tracked if TEST_PATH.search(p)]
    found = []
    for f in sorted(files):
        if TEST_PATH.search(f):
            if f not in found:
                found.append(f)
            continue
        stem = re.sub(r"\.[^./]+$", "", os.path.basename(f))
        if len(stem) < 3:
            continue
        for t in tests:
            base = os.path.basename(t)
            if (stem in base) and t not in found:
                found.append(t)
    return found


def overlap_files(repo_dir: str, prev: str, head: str, main_ref: str = "origin/main"):
    """Files the PR changes (at `head`) that main changed since the PAID head's merge-base (what rule 62 overlap meant for the earlier head)."""
    base = pav.git(repo_dir, "merge-base", main_ref, prev).strip()
    main_changed = {f for f in pav.git(repo_dir, "diff", "--no-renames", "--name-only", "-z", base, main_ref, "--").split("\0") if f}
    return sorted(pav.pr_files(repo_dir, main_ref, head) & main_changed)


def failing_tests(repo: str, pr: int, paid):
    """Failing test ids from the round-1 ci-verdict comments; failed job names as the fallback."""
    tests, jobs_failed = [], []
    for item in paid:
        for _run, jobs in item["runs"]:
            for j in jobs:
                if j.get("conclusion") in RED_JOB and j.get("name") and j["name"] not in jobs_failed:
                    jobs_failed.append(j["name"])
        try:
            verdicts, _ = pav.verdicts_for_head(repo, pr, item["head"])
        except Unavailable:
            verdicts = []
        for v in verdicts:
            found = pav.first(v["raw"], pav.TEST_KEYS)
            for t in (found if isinstance(found, list) else [found]):
                if t and str(t) not in tests:
                    tests.append(str(t))
    return tests, jobs_failed


def _selection(status: str, mode=None, reason=None, specs=None, detail: str = "", trusted=None) -> dict:
    return {"status": status, "mode": mode, "reason": reason, "specs": list(specs or []), "detail": detail, "trusted": trusted}


# The classifier files read from the pinned origin/main commit (all SCRIPT_DIR-relative inside change_scope.py's --select-e2e-specs path).
TRUSTED_CLASSIFIER_FILES = ("scripts/ci/change_scope.py", "scripts/ci/e2e-functional-areas.json", "scripts/ci/change-scope-rules.json")


def _trusted_env(tmp: str) -> dict:
    """Scrubbed env for the classifier: no inherited secrets or PYTHON*/GIT_* overrides. GH_TOKEN is forwarded ONLY if already set (the selector's read-only capture lookup)."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "LANG": "C.UTF-8",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    if os.environ.get("GH_TOKEN"):
        env["GH_TOKEN"] = os.environ["GH_TOKEN"]
    # The classifier runs in a non-git cwd, so gh/REST need an explicit repo for the capture-run lookup (else capture_lookup_unknown; PM fix 2026-12-03).
    env["GH_REPO"] = env["GITHUB_REPOSITORY"] = DEFAULT_REPO
    return env


def _materialize_trusted_classifier(repo_dir: str, tmp: str) -> dict:
    """git show the classifier + rules from the pinned origin/main commit into tmp/trusted. -> {sha, dir, script, files: {path: sha256}}. Raises OSError/SubprocessError on any failure."""
    import hashlib
    sha = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "--verify", "origin/main^{commit}"], capture_output=True, text=True, timeout=60)
    sha_out = sha.stdout.strip()
    if sha.returncode or not re.fullmatch(r"[0-9a-f]{40}", sha_out):
        raise OSError("trusted origin/main unresolved")
    tdir = Path(tmp, "trusted")
    tdir.mkdir()
    files = {}
    for rel in TRUSTED_CLASSIFIER_FILES:
        shown = subprocess.run(["git", "-C", str(repo_dir), "show", f"{sha_out}:{rel}"], capture_output=True, timeout=60)
        if shown.returncode or not shown.stdout:
            raise OSError(f"trusted file unreadable at origin/main {sha_out[:12]}: {rel}")
        Path(tdir, Path(rel).name).write_bytes(shown.stdout)
        files[rel] = hashlib.sha256(shown.stdout).hexdigest()
    # change_scope.py imports sibling scripts/ci modules (unit_pack.py since app #15471); materialize every one it imports, transitively, from the same pinned sha.
    pending, seen = ["change_scope.py"], {"change_scope.py"}
    while pending:
        text = Path(tdir, pending.pop()).read_text(errors="replace")
        for mod in re.findall(r"^[ \t]*(?:from|import)[ \t]+([A-Za-z_]\w*)", text, re.M):
            name = mod + ".py"
            rel = f"scripts/ci/{name}"
            if name in seen or rel in files:
                continue
            shown = subprocess.run(["git", "-C", str(repo_dir), "show", f"{sha_out}:{rel}"], capture_output=True, timeout=60)
            if shown.returncode or not shown.stdout:
                continue  # stdlib / third-party, not a scripts/ci sibling
            seen.add(name)
            Path(tdir, name).write_bytes(shown.stdout)
            files[rel] = hashlib.sha256(shown.stdout).hexdigest()
            pending.append(name)
    return {"sha": sha_out, "dir": str(tdir), "script": str(Path(tdir, "change_scope.py")), "files": files}


def _prefetch_missing_blobs(repo_dir: str, head: str) -> None:
    """Best-effort: lazy-fetch (via repo_dir's promisor remote) the blobs of head that are missing locally. Failures fall through to the existing dirty/unverified check (fail closed)."""
    try:
        tree = subprocess.run(["git", "-C", repo_dir, "ls-tree", "-r", "--object-only", head], capture_output=True, text=True, timeout=120)
        if tree.returncode == 0 and tree.stdout:
            subprocess.run(["git", "-C", repo_dir, "cat-file", "--batch-check"], input=tree.stdout, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        pass


def select_e2e_specs(repo_dir: str | None, prev: str, head: str, pr: int | None = None) -> dict:
    """Run the TRUSTED (pinned origin/main) change_scope --select-e2e-specs against a VERIFIED detached checkout of exactly `head` (data only, never executed).

    -> {status: selected | verified_none | unresolved, mode, reason, specs, detail}.  Only mode=none reason=no_area is a verified none.
    Any failure (checkout not verified, selector error, mode=failed, any other mode/reason) is `unresolved`, never "none selected"."""
    if not repo_dir:
        return _selection("unresolved", reason="no_repo_dir", detail="no --repo-dir")
    try:
        with tempfile.TemporaryDirectory(prefix="paid-round-") as tmp:
            co = str(Path(tmp, "checkout"))
            # repo_dir may be a blobless partial clone: a --shared clone cannot lazy-fetch, so prefetch the head's missing blobs in repo_dir first (PM fix 2026-12-03; else checkout_not_verified dirty=True).
            _prefetch_missing_blobs(str(repo_dir), head)
            for cmd in (["git", "clone", "-q", "--no-checkout", "--shared", str(repo_dir), co], ["git", "-C", co, "checkout", "-q", "--detach", head]):
                step = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
                if step.returncode:
                    return _selection("unresolved", reason="checkout_failed", detail=(step.stderr or "").strip()[:200])
            got = subprocess.run(["git", "-C", co, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30).stdout.strip()
            dirty = subprocess.run(["git", "-C", co, "status", "--porcelain"], capture_output=True, text=True, timeout=60).stdout.strip()
            if got != head or dirty:
                return _selection("unresolved", reason="checkout_not_verified", detail=f"head={got[:12]} dirty={bool(dirty)}")
            try:
                trusted = _materialize_trusted_classifier(str(repo_dir), tmp)
            except (OSError, subprocess.SubprocessError) as exc:
                return _selection("unresolved", reason="trusted_classifier_unavailable", detail=str(exc)[:200])
            proof = {"main_sha": trusted["sha"], "classifier": "origin/main:scripts/ci/change_scope.py",
                     "sha256": {Path(k).name: v for k, v in trusted["files"].items()}}
            cmd = [sys.executable, "-I", trusted["script"], "--select-e2e-specs", "--event", "push", "--base", prev, "--head", head,
                   "--unit-execution-sha", head, "--unit-workflow-sha", head, "--unit-expected-workflow-sha", head, "--repo-root", co]
            if pr:
                cmd += ["--pr", str(pr)]
            # cwd = the trusted dir, never the PR checkout: the checkout is only read as data via --repo-root.
            proc = subprocess.run(cmd, cwd=trusted["dir"], env=_trusted_env(tmp), capture_output=True, text=True, timeout=180)
            if proc.returncode:
                return _selection("unresolved", reason="selector_failed", detail=f"rc={proc.returncode} {(proc.stderr or '').strip()[:200]}", trusted=proof)
            data = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _selection("unresolved", reason="selector_error", detail=f"{type(exc).__name__}: {exc}"[:200])
    mode, reason, specs = data.get("mode"), data.get("reason"), data.get("specs")
    if mode == "selected" and isinstance(specs, list) and specs:
        return _selection("selected", mode, reason, [str(s) for s in specs], trusted=proof)
    if mode == "none" and reason == VERIFIED_NONE_REASON:
        return _selection("verified_none", mode, reason, trusted=proof)
    return _selection("unresolved", mode, reason, [str(s) for s in specs] if isinstance(specs, list) else [], str(data.get("detail") or ""), trusted=proof)


def e2e_lines(sel: dict, prev: str, head: str):
    cmd = (f"scripts/ci/change_scope.py --select-e2e-specs --event push --base {prev} --head {head} "
           "(run the TRUSTED origin/main copy of the classifier against the head checkout on the box, never the PR's own copy)")
    status = sel.get("status")
    tr = sel.get("trusted")
    proof = []
    if tr:
        hashes = " ".join(f"{k}={v[:12]}" for k, v in sorted((tr.get("sha256") or {}).items()))
        proof = [f"    classifier: trusted {tr.get('classifier')} @ {str(tr.get('main_sha'))[:12]} (PR checkout read as data only; scrubbed env) sha256 {hashes}"]
    if status == "selected":
        out = [f"    specs ({len(sel['specs'])}): " + "; ".join(sel["specs"][:MAX_LIST]) + (f" (+{len(sel['specs']) - MAX_LIST} more)" if len(sel["specs"]) > MAX_LIST else ""),
               "    videos for Slack (one MP4 per spec; the receipt links or lists each path):"]
        out += [f"      {s} -> <mp4 path or artifact link>" for s in sel["specs"][:MAX_LIST]]
        return out + proof
    if status == "verified_none":
        return [f"    specs: none (verified: mode={sel.get('mode')} reason={sel.get('reason')})"] + proof
    return [f"    specs: UNRESOLVED (mode={sel.get('mode')} reason={sel.get('reason')}"
            + (f" detail={sel['detail']}" if sel.get("detail") else "") + "): coverage is NOT 'none selected'; "
            + "SELECT_ON_BOX: " + cmd] + proof


def box_packet(pr: int, head: str, blockers, same, repo: str, repo_dir: str | None, selector=select_e2e_specs):
    paid = [b for b in blockers if b["kind"] == "executed"] + [b for b in blockers if b["kind"] != "executed"]
    if same is not None and same["kind"] != "idle" and same_head_label(same) in ("completed_paid", "unresolved"):
        paid.append(same)
    prev = paid[0]["head"] if paid else head
    if prev == head and repo_dir:
        try:
            prev = pav.git(repo_dir, "merge-base", "origin/main", head).strip() or head
        except (Unavailable, OSError, subprocess.SubprocessError):
            prev = "origin/main"
    tests, jobs_failed = failing_tests(repo, pr, paid)
    overlap_tests, merged = [], False
    ci_input = None
    if repo_dir and paid and paid[0]["head"] != head:
        try:
            if merged_main(repo_dir, paid[0]["head"], head):
                merged = True
                overlap_tests = nearest_tests(repo_dir, head, overlap_files(repo_dir, paid[0]["head"], head))
        except (Unavailable, OSError, subprocess.SubprocessError):
            overlap_tests = []
        try:
            ci_input = ci_input_delta(repo_dir, paid[0]["head"], head)
        except (Unavailable, OSError, subprocess.SubprocessError):
            ci_input = None
    sel = selector(repo_dir, prev, head) if repo_dir else _selection("unresolved", reason="no_repo_dir", detail="no --repo-dir")
    if isinstance(sel, list):  # defensive: a bare spec list from an older selector is never a verified none
        sel = _selection("selected", "selected", None, sel) if sel else _selection("unresolved", reason="legacy_selector_empty")
    unresolved_only = all(b["kind"] == "unresolved" for b in paid) if paid else True
    header = "PAID_ROUND_UNRESOLVED" if unresolved_only else "BOX_ROUND_REQUIRED"
    why = ("an earlier activation for this PR is unresolved (queued, or no readable run/jobs), so a new paid write is blocked until it resolves"
           if unresolved_only else
           "ONE paid CI/E2E round per PR already ran or is in flight; this head is proved on remote boxes, then a head-pinned S167 admin merge")
    lines = [f"{header} pr={pr} head={head}",
             f"  why: {why}. Nothing was dispatched, labelled or written.",
             "  activations: " + ", ".join(
                 f"{i['head'][:12]}[{i['kind']}" + ("".join("," + pav.run_ref({'workflow': pav.workflow_key(r) or '?', 'id': r['id'], 'attempt': r.get('run_attempt', 1)}) + ":" + str(r.get("conclusion") or r.get("status") or "none")
                                                         for r, _ in i["runs"])) + "]" for i in paid),
             "  box tests (remote-test-runner, scoped, red-green not required):",
             "    failing_tests: " + ("; ".join(tests[:MAX_LIST]) if tests else "UNAVAILABLE (not in a ci-verdict comment; read the round-1 run logs)")
             + (f" (+{len(tests) - MAX_LIST} more)" if len(tests) > MAX_LIST else ""),
             "    failed_jobs: " + ("; ".join(jobs_failed[:MAX_LIST]) if jobs_failed else "none recorded"),
             "    rule62_overlap_nearest_owner_tests: " + (("; ".join(overlap_tests[:MAX_LIST]) if overlap_tests else "none found") if merged else "n/a (main not merged since the paid head)"),
             "    typecheck: app tsc AND tests tsc on the box at this head (both required)"]
    if ci_input:
        lines.append(f"    ci_input_delta: {','.join(ci_input[:5])}{'...' if len(ci_input) > 5 else ''} (PR-authored CI input changed; a second paid pair for it needs pinned authority, no automatic exception)")
    elif ci_input is None and repo_dir and paid and paid[0]["head"] != head:
        lines.append("    ci_input_delta: UNAVAILABLE (git read failed)")
    lines.append("  e2e (remote-qa-runner, named Playwright specs, video ON; the receipt MUST link the MP4s for Slack review):")
    lines += e2e_lines(sel, prev, head)
    lines.append("  next: post the MP4s to Slack, then the CTO head-pinned admin-merge ask (S167). To dispatch a paid round anyway set "
                 f"{OVERRIDE_ENV}=rajiv:<ts>@{pr}:{head} (Rajiv only; cto tokens are refused); it is logged.")
    return lines


def evaluate(repo: str, pr: int, head: str, repo_dir: str | None, env=None, dry: bool = False, selector=select_e2e_specs,
             required=DEFAULT_REQUIRED, now=None):
    env = os.environ if env is None else env
    tag = "[dry-run] " if dry else ""
    blockers, same = paid_state(repo, pr, head, required, now)
    label = same_head_label(same)
    tail = f"paid_round_same_head={label}"
    missing = list(same["missing"]) if same else []
    miss_line = [f"paid_round_missing={','.join(missing)}"] if missing else []  # the caller warns on it (in_flight) or re-arms (incomplete_dispatch)
    if label == "in_flight":
        return 0, [f"{tag}paid_round: same head {head} activation in flight; no new paid write (caller keeps ALREADY_ADMITTED)"] + miss_line + [tail]
    if not blockers and label == "incomplete_dispatch":
        unexec = f" cancelled_unexecuted={','.join(same['unexecuted'])}" if same.get("unexecuted") else ""
        return 0, [f"{tag}paid_round: re-dispatch pr={pr} head={head} INCOMPLETE_DISPATCH missing={','.join(missing)}{unexec} (required lane(s) have no activation run that did work, "
                   "so this head's paid round never completed: not a second paid round, no override needed; no earlier paid round blocks)"] + miss_line + [tail]
    if not blockers and label not in ("completed_paid", "unresolved"):
        return 0, [f"{tag}paid_round: dispatch pr={pr} head={head} (no earlier paid, queued or unresolved activation)", tail]
    blocked_by = ",".join(f"{b['head'][:12]}:{b['kind']}" for b in blockers) or f"{head[:12]}:{label}"
    ov = parse_override(env.get(OVERRIDE_ENV, ""), pr, head)
    if ov:
        if not dry:
            log(f"paid_round override pr={pr} head={head} override={ov} blocked_by={blocked_by}")
        return 0, [f"{tag}paid_round: dispatch pr={pr} head={head} OVERRIDE {ov} (logged; blocked by {blocked_by})", tail]
    refusal = []
    if is_cto_override(env.get(OVERRIDE_ENV, "")):
        refusal = [f"{tag}paid_round: {REFUSE_CTO}: a cto: token cannot lift the one-paid-round gate; only rajiv:<ts>@{pr}:{head}"]
        if not dry:
            log(f"paid_round override REFUSED pr={pr} head={head} reason=PAID_ROUND_OVERRIDE_REQUIRES_RAJIV blocked_by={blocked_by}")
    return EXIT_BOX, refusal + box_packet(pr, head, blockers, same, repo, repo_dir, selector) + miss_line + [tail]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate")
    g.add_argument("--repo", default=DEFAULT_REPO)
    g.add_argument("--pr", type=int, required=True)
    g.add_argument("--head", required=True)
    g.add_argument("--repo-dir")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--require", default=",".join(DEFAULT_REQUIRED),
                   help="comma/space separated lane workflows the head must have an activation run in (ci.yml, e2e.yml); the caller derives them from the classifier's ci_required/e2e_required")
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        return EXIT_USAGE
    if not SHA_RE.fullmatch(args.head) or args.pr <= 0:
        print("paid_round: usage error (full 40-hex sha and a positive PR number required)")
        return EXIT_USAGE
    required = tuple(w for w in re.split(r"[,\s]+", args.require.strip()) if w)
    if not required or any(w not in LANE_WORKFLOWS for w in required):
        print(f"paid_round: usage error (--require takes {' and/or '.join(LANE_WORKFLOWS)})")
        return EXIT_USAGE
    try:
        rc, lines = evaluate(args.repo, args.pr, args.head, args.repo_dir, dry=args.dry_run, required=required)
    except (Unavailable, OSError, subprocess.SubprocessError) as exc:
        print(f"paid_round: UNAVAILABLE reason={exc}")
        return EXIT_UNAVAILABLE
    print("\n".join(lines))
    return rc


if __name__ == "__main__":
    sys.exit(main())

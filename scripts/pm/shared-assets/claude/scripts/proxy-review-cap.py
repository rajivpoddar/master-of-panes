#!/usr/bin/env python3
"""Reserve proxy review rounds per PR and stage, independent of head SHA.

Stage 12b: a reservation is a round (the verdict reaches GitHub only via PM), so receipts + reservations count.
Stage qa (Rajiv C0ALZJHGE49 thread 1795010709.991409, ts 1795138738.993769): only POSTED QA verdict receipts
occupy rounds. A launch still gets a receipt token (so a posted verdict pairs with its launch) but a launch that
ends without a verdict consumes nothing, so proof/debug runs can never lock QA debugging out. When the qa verdict
cap is reached, a brief whose first non-empty line is exactly `MODE: DEBUG` is still allowed (no reservation, no token).
Outcome first (Rajiv C0ALZJHGE49 thread 1795930587.095219, 29 Nov retro): a posted verdict whose findings are ALL
tagged `other` (no `data-loss/security`, `behavior-regression` or `product` finding) counts as PASS and consumes no
round, in either stage; its reservation token is released too. Only the verdict's findings section is read (a
heading line naming "findings" up to the next heading); proof bullets elsewhere in the comment never matter. Every
finding in that section needs an explicit class tag: an untagged finding, a missing section or any other tag keeps
the round. A posted REVISE cannot be edited, so `disposition` RENDERS (never posts; `--post` is permanently refused,
CTO REVISE on 4065b11a, C0ALZJHGE49 thread 1795930587.095219) a candidate same-head PASS in the S153 disposition
format, but ONLY for the latest verdict of the stage, when it is trusted (author OWNER/MEMBER/COLLABORATOR),
all-`other`, bound to the FULL 40-hex head sha (a prefix is rejected) that is the PR's live head, and has none yet.
An older verdict, an older head, or a verdict superseded by any newer one (blocker, PASS, another REVISE) renders
nothing; unreadable GitHub state renders nothing. PM publishes the candidate through the existing review path.
Abandoned 12b launches (PM, 1 Dec; phantom rounds on #15486 and #15389: two reviewer lanes killed before any verdict
left REVIEW_CAP_2 with zero reviews). A 12b reservation made by the launcher is stored as a record
{token, created_at, pid, out_file, completion_file}; a bare uuid string is a legacy row. Release only after the exact
runner writes its completion file, no receipt carries the token, and its output is readable-or-absent, has no verdict
marker and has not been written in the last 15 minutes. For completed rc 73/74/75 refusals, scan immediately instead.
Launcher death does not prove a detached runner ended; age is never proof of termination. Missing or unreadable evidence
and legacy reservations remain counted. A receipt carrying a released token still counts as its own round. An untagged PM
copy pairs only when its exact review text, full head, completion, timestamps and unique output identity agree.
A PM cap disposition posted as a plain `PM 12b: PASS at <sha>` whose own line starts `S153 disposition at REVIEW_CAP_2`
(or S159) attests the existing round two; it is not a new review (#15485, CTO REVISE at 2c33d16a).
"""
import json
from datetime import datetime
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid

STAGES = {"pm-admission-reviewer": "12b", "hd-proof-qa": "qa"}
OUT_ACTIVE_S = 15 * 60  # an out file written this recently may still belong to a running lane
OUT_SCAN_MAX_BYTES = 16 * 1024 * 1024  # a larger out file is not scanned, so its reservation keeps counting
OUT_VERDICT = re.compile(r"PM 12b(?: delta)?: (?:PASS|REVISE|BLOCK|FAIL)|REVIEW_ROUND_RECEIPT: [0-9a-f]{32}")
SHA = r"[0-9a-fA-F]{7,40}"
FULL_SHA = r"[0-9a-fA-F]{40}"  # a disposition binds the full head sha, never a prefix
PM = re.compile(rf"^#{{0,6}} ?PM 12b( delta)?: (PASS|REVISE|BLOCK|FAIL) at {SHA}(?=$|[\s.,;)])")
PM_RECEIPT_FIELD = re.compile(r"^(?:PR|HEAD_SHA|VERDICT|REVIEWER|TIMESTAMP):")
QA = re.compile(
    rf"^#{{0,6}} ?(?:QA(?: verdict)?|hd-proof-qa(?: QA)?)(?::[ \t]*|[ \t]+)"
    rf"(?:PASS|REVISE|BLOCK|FAIL|NEEDS_REVISION)(?: (?:at |head=){SHA})?$"
)
QA_PASS = re.compile(rf"^DONE: proof complete at {SHA} - .*\bCodex QA (?:PASS|APPROVE), ready for PM 12b$")
TOKEN = re.compile(r"^REVIEW_ROUND_RECEIPT: ([0-9a-f]{32})$", re.M)
S153_ROUND_TWO = "s153:round-2"  # Cached history evidence, not a receipt ID.
S153_DISPOSITION = re.compile(rf"^PM 12b: PASS at {SHA} \(S153 disposition\)$")
S153_REVISE = "Reviewer verdict at this head was REVISE with REVIEW_CAP_2 (round 2)"
# A PM cap disposition posted as a plain "PM 12b: PASS at <sha>" first line (CTO REVISE on #15485 at 2c33d16a, C0ALZJHGE49
# thread 1796109360.879769): its own line says it dispositions REVIEW_CAP_2, so it attests round two instead of being a new review.
S153_ATTESTATION = re.compile(r"^S1(?:53|59) disposition at REVIEW_CAP_2\b", re.M)
WAIVED = "other:"  # Receipt key prefix for an all-`other` verdict; the rest of the key is the comment id.
_TAGS = "data-loss/security|data-loss|security|behavior-regression|behavior|product|other"
FINDING_TAG = re.compile(
    rf"^(?:[-*\u2022]\s+|\d+[.)]\s+)?(?:\*\*)?(?:\[({_TAGS})\]|\(({_TAGS})\)|`({_TAGS})`|({_TAGS})\s*:)", re.I)
FINDING_BULLET = re.compile(r"^(?:[-*\u2022]|\d+[.)])\s+\S")
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}  # GitHub author_association of a verdict author


_EMPHASIS = re.compile(r"^(?:#{1,6}\s*)?(?:\*\*|__)?|(?:\*\*|__)?:?(?:\*\*|__)?\s*$")
FINDINGS_HEADING = re.compile(r"\bfindings?\b", re.I)


def _heading(line):
    """Heading text for a non-list line styled as a heading (# / bold-only / trailing colon), else None."""
    if FINDING_BULLET.match(line) or len(line) > 100:
        return None
    styled = line.startswith("#") or line.startswith(("**", "__")) and line.endswith(("**", "__", "**:", "__:")) \
        or line.endswith(":")
    return _EMPHASIS.sub("", line).strip() if styled else None


def findings_section(lines):
    """Finding lines from every findings section: a heading naming "findings", up to the next heading.

    Prose between items is a wrapped continuation and ignored; a bullet or numbered item is one finding.
    """
    found, inside = [], False
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        heading = _heading(line)
        if heading is not None:
            inside = bool(FINDINGS_HEADING.search(heading))
            continue
        if inside and FINDING_BULLET.match(line):
            found.append(line)
    return found


def findings_all_other(lines):
    """True when the findings section lists at least one finding and every one is tagged `other`.

    Proof bullets outside the section are not findings. An untagged finding is unclassified, so it keeps the round.
    """
    findings = findings_section(lines)
    for line in findings:
        tag = FINDING_TAG.match(line)
        if not tag or next(group for group in tag.groups() if group).lower() != "other":
            return False
    return bool(findings)


def is_verdict(stage, lines, tokens):
    """True when the comment is a review verdict of this stage (the shape the counter counts)."""
    first, last = lines[0], lines[-1]
    if stage == "12b":
        verdict = PM.match(first)
        if not verdict:
            return False
        # Only evidence-only PASS markers are carry-forwards. A negative
        # verdict can cite carried proof without ceasing to be a review.
        details = [line.strip() for line in lines[1:]
                   if line.strip() and not PM_RECEIPT_FIELD.match(line)]
        return not (verdict[2] == "PASS" and not tokens and (
            verdict[1] or (details and all(line.startswith("CARRY_FORWARD:") for line in details))
        ))
    # Codex companion comments and REVIEW_CAP_2 summaries are not QA verdicts.
    return bool(QA.fullmatch(first) or QA.fullmatch(last) or QA_PASS.fullmatch(last))


def copied_review_token(comment, reservations):
    """Pair only an unambiguous, substantial exact copy of a completed review at the same full head."""
    body = comment["body"]
    first = body.splitlines()[0]
    if not re.match(rf"^#{{0,6}} ?PM 12b(?: delta)?: (?:PASS|REVISE|BLOCK|FAIL) at {FULL_SHA}(?=$|[\s.,;)])", first):
        return None
    try:
        posted = datetime.fromisoformat(comment.get("created_at", "").replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError, OverflowError):
        return None
    matches = []
    for entry in reservations:
        if not isinstance(entry, dict):
            continue
        try:
            token = reservation_token(entry)
            path = Path(entry["out_file"])
            completion = Path(entry["completion_file"])
            created = entry["created_at"]
            info = path.stat()
            if (not path.is_absolute() or not completion.is_absolute() or type(created) not in (int, float)
                    or created > posted or info.st_mtime > posted + 1 or info.st_size > OUT_SCAN_MAX_BYTES
                    or not re.fullmatch(r"[0-9]{1,3}\n", completion.read_text(encoding="utf-8"))):
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, KeyError, TypeError, ValueError):
            continue
        if not text or text.splitlines()[0] != first:
            continue
        # GitHub copies may be truncated or followed by a PM note, but a short shared header is not identity.
        common = os.path.commonprefix([body, text])
        source_tokens = set(TOKEN.findall(text))
        if len(common) >= 512 and (not source_tokens or source_tokens == {token}):
            matches.append(token)
    return matches[0] if len(matches) == 1 else None


def read_receipts(stage, pages, reservations=()):
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise ValueError("unexpected comment pages")
    receipts = {}
    for page in pages:
        for comment in page:
            if not isinstance(comment, dict) or not isinstance(comment.get("body"), str) or type(comment.get("id")) is not int:
                raise ValueError("unexpected comment record")
            body = comment["body"].rstrip()
            lines = body.splitlines()
            if not lines:
                continue
            first = lines[0]
            if "(S153 disposition)" in first:
                if (stage == "12b" and S153_DISPOSITION.fullmatch(first)
                        and len(lines) > 1 and lines[1].startswith(S153_REVISE)):
                    receipts[S153_ROUND_TWO] = None
                continue
            tokens = set(TOKEN.findall(body))
            if stage == "12b" and PM.match(first) and PM.match(first)[2] == "PASS" and not tokens and S153_ATTESTATION.search(body):
                receipts[S153_ROUND_TWO] = None  # attests the existing round two; the PASS and earlier verdicts stay as posted
                continue
            if not is_verdict(stage, lines, tokens):
                continue
            key = str(comment["id"])
            if findings_all_other(lines):
                key = WAIVED + key
            receipts[key] = (tokens.pop() if len(tokens) == 1 else
                             copied_review_token(comment, reservations) if stage == "12b" and not tokens else None)
    return receipts


def disposition_body(stage, comment_id, first):
    """The same-head PASS for an all-`other` verdict, in the S153 disposition format.

    Line two deliberately does not start with S153_REVISE: this waiver is zero rounds, not an attested round two.
    """
    sha = re.search(rf"\b(?:at |head=)({FULL_SHA})\b", first)
    if not sha:
        return None
    label = "12b" if stage == "12b" else "QA"
    return (f"PM {label}: PASS at {sha.group(1)} (S153 disposition)\n"
            f"Reviewer verdict at this head (comment {comment_id}) was REVISE with every finding tagged other, "
            "so it counted 0 rounds. Auto-waived per S153; the PR moves to the next stage.\n"
            f"S153_WAIVED_COMMENT: {comment_id}")


def latest_verdict(stage, pages):
    """The newest verdict-shaped comment of this stage, whoever wrote it, as (comment, lines); else None.

    Comments arrive oldest first. A disposition is never a verdict. An untrusted newer verdict still counts as newer,
    so it can only stop a disposition, never allow one.
    """
    latest = None
    for page in pages:
        for comment in page:
            lines = comment["body"].rstrip().splitlines()
            if (lines and "(S153 disposition)" not in lines[0]
                    and is_verdict(stage, lines, set(TOKEN.findall(comment["body"])))):
                latest = (comment, lines)
    return latest


def pending_dispositions(stage, pages, live_head):
    """The candidate disposition to render: only for the LATEST verdict, only when it is trusted, all-`other`, bound to
    the full 40-hex sha of the PR's live head and has no disposition yet. An older verdict, an older head, a prefix
    sha, or a verdict superseded by any newer verdict (a blocker, a PASS, another REVISE) renders nothing.
    """
    read_receipts(stage, pages)  # validates the record shape
    latest = latest_verdict(stage, pages)
    if latest is None or not re.fullmatch(r"[0-9a-fA-F]{40}", live_head or ""):
        return []
    comment, lines = latest
    sha = re.search(rf"\b(?:at |head=)({FULL_SHA})\b", lines[0])
    if (comment.get("author_association") not in TRUSTED_ASSOCIATIONS or not findings_all_other(lines)
            or not sha or sha.group(1).lower() != live_head.lower()):
        return []
    done = {m for page in pages for c in page for m in re.findall(r"^S153_WAIVED_COMMENT: (\d+)$", c["body"], re.M)
            if "(S153 disposition)" in (c["body"].splitlines() or [""])[0]}
    if str(comment["id"]) in done:
        return []
    body = disposition_body(stage, comment["id"], lines[0])
    return [body] if body else []


def merge_receipts(saved, current):
    """Fresh history wins; an edited comment replaces its earlier plain or waived entry."""
    for key in current:
        saved.pop(key[len(WAIVED):] if key.startswith(WAIVED) else WAIVED + key, None)
    saved.update(current)
    return saved


def fetch_receipts(stage, pr, reservations=()):
    response = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--paginate", "--slurp",
         f"repos/Scribie/heydonna-app/issues/{pr}/comments?per_page=100"],
        check=True, capture_output=True, timeout=12,
    )
    return read_receipts(stage, json.loads(response.stdout), reservations)


def is_debug_brief(brief):
    """True when the brief's first non-empty line is exactly `MODE: DEBUG` (trailing blanks only are tolerated)."""
    for line in brief.splitlines():
        if line.strip():
            return line.rstrip() == "MODE: DEBUG"
    return False


def reservation_token(entry):
    """The receipt token of a reservation row: a legacy bare uuid string, or a record {token, created_at, pid, out_file}."""
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("token"), str):
        return entry["token"]
    raise ValueError("unexpected reservation record")  # fails closed: the caller reports REVIEW_CAP_UNKNOWN


def new_reservation(token, environ, now):
    """The record stored for a launch. The launcher passes its pid and out file; the in-process path passes neither."""
    entry = {"token": token, "created_at": now}
    pid = environ.get("PROXY_REVIEW_CAP_PID", "")
    if re.fullmatch(r"[0-9]{1,10}", pid) and int(pid) > 0:
        entry["pid"] = int(pid)
    out_file = environ.get("PROXY_REVIEW_CAP_OUT", "")
    if out_file.startswith("/"):
        entry["out_file"] = out_file
    completion_file = environ.get("PROXY_REVIEW_CAP_COMPLETION", "")
    if completion_file.startswith("/"):
        entry["completion_file"] = completion_file
    return entry


def pid_alive(pid):
    """True / False, or None when the pid is unknown or cannot be probed (that keeps the reservation)."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def out_state(path, token, now, completed_refusal=False):
    """What a lane's out file proves: `verdict` (a marker or the token is in it), `active` (written in the last
    OUT_ACTIVE_S), `unknown` (unreadable or too large to scan) or `none` (absent, or readable with no marker)."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return "none"
    except OSError:
        return "unknown"
    if not completed_refusal and now - info.st_mtime < OUT_ACTIVE_S:
        return "active"
    if info.st_size > OUT_SCAN_MAX_BYTES:
        return "unknown"
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "unknown"
    return "verdict" if token in text or OUT_VERDICT.search(text) else "none"


def reservation_abandoned(entry, posted, now):
    """True only when a new-format 12b reservation is proven abandoned (see the module docstring); every doubt keeps it.

    `posted` is every receipt token on GitHub or in the ledger: a reservation any receipt carries is a posted review.
    """
    if not isinstance(entry, dict):
        return False  # legacy bare uuid: no age, pid or out file to prove anything
    token = reservation_token(entry)
    created = entry.get("created_at")
    if token in posted or type(created) not in (int, float):
        return False
    completion = entry.get("completion_file")
    out_file = entry.get("out_file")
    if not isinstance(completion, str) or not completion.startswith("/") or not isinstance(out_file, str) or not out_file.startswith("/"):
        return False
    try:
        # The runner writes this only after its stop handler has finished; its launcher can die earlier.
        rc = Path(completion).read_text(encoding="utf-8")
        if not re.fullmatch(r"[0-9]{1,3}\n", rc):
            return False
    except (OSError, UnicodeError):
        return False
    return out_state(out_file, token, now, completed_refusal=int(rc) in (73, 74, 75)) == "none"


def split_reservations(stage, receipts, reservations, now=None):
    """(counted tokens, released tokens) of the stored reservations. Only 12b releases abandoned launches."""
    now = time.time() if now is None else now
    waived = {token for key, token in receipts.items() if key.startswith(WAIVED) and token}
    posted = {token for token in receipts.values() if token}
    counted, released = set(), set()
    for entry in reservations:
        token = reservation_token(entry)
        if token in waived:
            continue
        (released if stage == "12b" and reservation_abandoned(entry, posted, now) else counted).add(token)
    return counted, released


def round_counts(stage, receipts, reservations, now=None):
    """Shared by launch admission and the read-only hourly report."""
    # A matching receipt and reservation are one review, including reposts of
    # that receipt. An untagged receipt cannot silently free a reserved slot.
    # An all-`other` verdict is a PASS: it takes no round and frees its reservation. A 12b launch proven abandoned
    # (reservation_abandoned) is freed too; its token is on no receipt, so no posted verdict can be lost by that.
    reserved = split_reservations(stage, receipts, reservations, now)[0]
    tokens = [token for key, token in receipts.items() if key != S153_ROUND_TWO and not key.startswith(WAIVED)]
    if stage == "qa":
        # Only posted, distinct verdicts occupy a QA round.
        occupied = tokens.count(None) + len({token for token in tokens if token is not None})
    else:
        receipt_count = tokens.count(None) + len({token for token in tokens if token is not None} - reserved)
        # A disposition attests to round two without double-counting it.
        occupied = max(receipt_count + len(reserved), 2 if S153_ROUND_TWO in receipts else 0)
    return occupied, len(tokens), len(reserved)


def check(conn, stage, pr, reserve, debug=False, environ=None):
    now = time.time()
    key = (pr, stage)
    label = f"stage={stage} pr={pr}"
    saved = conn.execute("SELECT receipts, reservations FROM rounds WHERE pr=? AND stage=?", key).fetchone() if conn else None
    receipts, reservations = (json.loads(saved[0]), json.loads(saved[1])) if saved else ({}, [])
    try:
        # The transaction spans lookup, decision and reservation: another launcher
        # cannot reuse this snapshot while we're claiming a slot.
        current = fetch_receipts(stage, pr, reservations)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 76, f"REVIEW_CAP_UNKNOWN {label} reason=github_history_unavailable", ""
    receipts = merge_receipts(receipts, current)
    occupied, receipt_count, reservation_count = round_counts(stage, receipts, reservations, now)
    summary = f"{label} revise_rounds={occupied} receipts={receipt_count} reservations={reservation_count}"
    released = len(split_reservations(stage, receipts, reservations, now)[1])
    if released:
        summary += f" released={released}"  # abandoned 12b launches that no longer count; their rows stay in the ledger
    token = ""
    if occupied >= 2 and stage == "qa" and debug:
        # MODE: DEBUG never posts a verdict, so it takes no reservation and gets no receipt token.
        rc, note = 0, f"REVIEW_CAP_DEBUG_ALLOWED {label} revise_rounds={occupied}"
    elif occupied >= 2:
        rc, note = 76, f"REVIEW_CAP_2 {summary}"
    else:
        rc = 0
        note = f"REVIEW_CAP_OK {summary} round={occupied + 1}"
        if reserve:
            token = uuid.uuid4().hex
            reservations.append(new_reservation(token, os.environ if environ is None else environ, now))
    if reserve:
        conn.execute("INSERT OR REPLACE INTO rounds VALUES (?, ?, ?, ?)",
                     (*key, json.dumps(receipts), json.dumps(reservations)))
        conn.commit()
    if token:
        note += f" receipt={token}"
    return rc, note, token


def reserve_allowed(environ):
    """A reservation is made only by a launch path: proxy-agent.sh's own launch, or the in-process 12b path.

    A bare manual `reserve` before a proxy launch double-counts the round (phantom round on #15208, 28 Nov).
    """
    return environ.get("PROXY_REVIEW_CAP_CALLER") == "proxy-agent" or environ.get("PROXY_REVIEW_CAP_INPROCESS") == "1"


def _gh_json(path, *extra):
    response = subprocess.run(["gh", "api", "--hostname", "github.com", *extra, path],
                              check=True, capture_output=True, timeout=30)
    return json.loads(response.stdout)


def live_head(pr):
    """The PR's current full head sha; anything unreadable raises ValueError (so the caller fails closed)."""
    pull = _gh_json(f"repos/Scribie/heydonna-app/pulls/{pr}")
    sha = pull.get("head", {}).get("sha") if isinstance(pull, dict) and isinstance(pull.get("head"), dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("unexpected head sha")
    return sha


def disposition(stage, pr, post):
    """Render-only. `--post` never publishes: PM publishes a rendered candidate through the existing review path."""
    if post:
        print(f"proxy-agent: DISPOSITION_POST_REFUSED stage={stage} pr={pr}; disposition only renders a candidate, "
              "PM publishes it through the existing review path; nothing was posted", file=sys.stderr)
        return 76
    try:
        pages = _gh_json(f"repos/Scribie/heydonna-app/issues/{pr}/comments?per_page=100", "--paginate", "--slurp")
        head = live_head(pr)
        bodies = pending_dispositions(stage, pages, head)
    except (OSError, ValueError, subprocess.SubprocessError):
        print(f"proxy-agent: DISPOSITION_UNKNOWN stage={stage} pr={pr} reason=github_state_unavailable; nothing rendered",
              file=sys.stderr)
        return 76
    for body in bodies:
        print(body + "\n")
    print(f"proxy-agent: S153_DISPOSITIONS stage={stage} pr={pr} head={head} pending={len(bodies)} posted=0",
          file=sys.stderr)
    return 0


def main(mode, agent_type, brief_path, *flags):
    stage = STAGES[agent_type]
    if mode == "reserve" and not reserve_allowed(os.environ):
        print(f"proxy-agent: MANUAL_RESERVE_FOR_PROXY_LAUNCH stage={stage}; refusing a bare reserve "
              "(proxy-agent.sh reserves itself at launch; the in-process 12b path sets PROXY_REVIEW_CAP_INPROCESS=1)",
              file=sys.stderr)
        return 76
    if "PROXY_AGENT_REVIEW_CAP_OVERRIDE" in os.environ:
        print(f"proxy-agent: REVIEW_CAP_OVERRIDE_DISABLED stage={stage}; "
              "independent approval custody is not available; unset PROXY_AGENT_REVIEW_CAP_OVERRIDE",
              file=sys.stderr)
        return 76
    root = Path.home() / ".claude/state"
    conn = None
    try:
        brief = Path(brief_path).read_text(encoding="utf-8")
        candidates = re.findall(r"^[ \t]*PR:[ \t]*#?([1-9][0-9]*)\b", brief, re.M)
        candidates = candidates or re.findall(r"\bPR(?:[ \t]+#|:[ \t]*#?)([1-9][0-9]*)\b", brief)
        if len(set(candidates)) != 1:
            print(f"proxy-agent: REVIEW_CAP_UNKNOWN stage={stage} reason=missing_or_ambiguous_pr", file=sys.stderr)
            return 76
        pr = int(candidates[0])
        if mode == "disposition":
            return disposition(stage, pr, "--post" in flags)
        database = root / "proxy-review-cap.sqlite3"
        reserve = mode == "reserve"
        if reserve:
            os.umask(0o077)
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            conn = sqlite3.connect(database, timeout=20)
            conn.execute("CREATE TABLE IF NOT EXISTS rounds (pr INTEGER, stage TEXT, receipts TEXT, reservations TEXT, PRIMARY KEY(pr, stage))")
            conn.execute("BEGIN IMMEDIATE")
        elif database.exists():
            conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        rc, note, token = check(conn, stage, pr, reserve, is_debug_brief(brief))
        print(f"proxy-agent: {note}", file=sys.stderr)
        if token:
            print(token)
        return rc
    except (OSError, ValueError, sqlite3.Error, TypeError, OverflowError, subprocess.SubprocessError):
        print(f"proxy-agent: REVIEW_CAP_UNKNOWN stage={stage} reason=state_or_brief_unavailable", file=sys.stderr)
        return 76
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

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
and legacy reservations remain counted. A receipt carrying a released token still counts as its own round.
A posted verdict pairs with its launch ONLY through the original `REVIEW_ROUND_RECEIPT: <token>` line it carries.
Text, prefix, head or timestamp similarity never pairs: a PM copy without that line is its own round, and PM adds the
original line from the completed review's output file (CTO ruling on #15492, 1 Dec).
A launcher that exits non-zero before it ever starts the runner records its own completion file, so only that launch
is released (pre-spawn release, proxy-agent.sh trap).
A PM cap disposition posted as a plain `PM 12b: PASS at <sha>` whose own line starts `S153 disposition at REVIEW_CAP_2`
(or S159) attests the existing round two; it is not a new review (#15485, CTO REVISE at 2c33d16a).
In-process 12b (PM, 3 Dec: rows #15662 and #15653 counted 2 and 4 rounds for 1 and 2 real reviews): an in-process
`reserve` stores a reservation whose token the PM's own verdict comment usually never carries, so strict token pairing
counted the reservation and the posted verdict as two rounds. `reserve` now marks such a record `inprocess` and prints the
exact receipt line to put in the verdict. A verdict already posted without it is bound with an explicit, validated
`pair <agent> <brief> <token> <comment id>`: both ids are named by the caller and checked against the ledger and GitHub
history (a 12b verdict by a trusted author, no receipt line of its own, not paired before). Nothing is ever inferred from
text, head or time. The bond lives on the reservation record, so a deleted comment leaves the reservation counting.
A one-line carry-forward (`PM 12b: PASS at <sha> (carries ...`) with no receipt line is evidence, not a review.
At the 12b cap, `SCOPED_DELTA_OF` can authorize one no-grant round per PR, bound to the latest trusted REVISE comment
with must-fixes (Rajiv ts 1796803487.907039). The reservation records the source comment; a later REVISE from that
round cannot start another no-grant round. QA and S153 are unchanged.
"""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from urllib.parse import urlencode
from urllib.request import Request, urlopen

STAGES = {"pm-admission-reviewer": "12b", "hd-proof-qa": "qa"}
STAGE_CAPS = {"12b": 2, "qa": 2}  # Rajiv ts 1796232818.684269: "change all to 2 rounds"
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
TOKEN = re.compile(r"\bREVIEW_ROUND_RECEIPT: ([0-9a-f]{32})\b")
S153_ROUND_TWO = "s153:round-2"  # Cached history evidence, not a receipt ID.
S153_DISPOSITION = re.compile(rf"^PM 12b: PASS at {SHA} \(S153 disposition\)$")
S153_REVISE = "Reviewer verdict at this head was REVISE with REVIEW_CAP_2 (round 2)"
# A PM cap disposition posted as a plain "PM 12b: PASS at <sha>" first line (CTO REVISE on #15485 at 2c33d16a, C0ALZJHGE49
# thread 1796109360.879769): its own line says it dispositions REVIEW_CAP_2, so it attests round two instead of being a new review.
S153_ATTESTATION = re.compile(r"^S1(?:53|59) disposition at REVIEW_CAP_2\b", re.M)
CARRY_LINE = re.compile(rf"^#{{0,6}} ?PM 12b: PASS at {SHA} \((?:carries|carry-forward)\b", re.I)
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
        if verdict[2] == "PASS" and not tokens and CARRY_LINE.match(first):
            return False  # the PM's own one-line carry-forward names the PASS it carries; it is not a new review
        # Only evidence-only PASS markers are carry-forwards. A negative
        # verdict can cite carried proof without ceasing to be a review.
        details = [line.strip() for line in lines[1:]
                   if line.strip() and not PM_RECEIPT_FIELD.match(line)]
        return not (verdict[2] == "PASS" and not tokens and (
            verdict[1] or (details and all(line.startswith("CARRY_FORWARD:") for line in details))
        ))
    # Codex companion comments and REVIEW_CAP_2 summaries are not QA verdicts.
    return bool(QA.fullmatch(first) or QA.fullmatch(last) or QA_PASS.fullmatch(last))


def read_receipts(stage, pages):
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
            receipts[key] = tokens.pop() if len(tokens) == 1 else None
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


def latest_verdict(stage, pages, include_dispositions=False):
    """The newest verdict-shaped comment of this stage, whoever wrote it, as (comment, lines); else None.

    Comments arrive oldest first. A disposition isn't a review, but it can close the scope for rework.
    An untrusted newer verdict still counts as newer, so it can veto but never authorize a round.
    """
    latest = None
    for page in pages:
        for comment in page:
            lines = comment["body"].rstrip().splitlines()
            if (lines and (include_dispositions or "(S153 disposition)" not in lines[0])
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


SCOPED_DELTA_LINE = re.compile(
    r"^SCOPED_DELTA_OF:[ \t]+https://github\.com/Scribie/heydonna-app/pull/([1-9][0-9]*)#issuecomment-([1-9][0-9]*)[ \t]*$",
    re.I,
)
MUST_FIX = r"must[ _-]fix(?:es)?"
INLINE_MUST_FIX = re.compile(
    rf"^(?:(?:[-*]|\d+[.)])\s+)?(?:\*\*)?(?:{MUST_FIX}[ \t]*:|"
    rf"[^*]*\bFAIL\s*[—–-]\s*(?:(?:one|[1-9][0-9]*)\s+)?{MUST_FIX}\b[^*]*\*\*)\s*(?:\*\*)?\s*(.*)$",
    re.I,
)


def scoped_delta_comment(brief, pr):
    lines = [line for line in brief.splitlines() if line.lstrip().startswith("SCOPED_DELTA_OF:")]
    scope = SCOPED_DELTA_LINE.fullmatch(lines[0]) if len(lines) == 1 else None
    return scope[2] if scope and scope[1] == str(pr) else None


def has_fix_detail(text):
    return not re.fullmatch(r"(?:none|no(?: must[ -]fixes)?|n/a|tbd|pending)?[.\-–—]*", text.strip(" *_`"), re.I)


def has_must_fixes(lines):
    """Use explicit must-fixes, not generic gate failures, proof, or follow-ups."""
    for finding in findings_section(lines):
        tag = FINDING_TAG.match(finding)
        if (tag and next(group for group in tag.groups() if group).lower() != "other"
                and has_fix_detail(finding[tag.end():])):
            return True
    in_section = False
    for raw in lines[1:]:
        line = raw.strip()
        heading = _heading(line)
        if heading is not None:
            in_section = bool(re.fullmatch(MUST_FIX, heading, re.I))
        inline = INLINE_MUST_FIX.match(line)
        if inline:
            detail = inline[1]
        elif in_section and FINDING_BULLET.match(line):
            detail = line.split(maxsplit=1)[1]
        else:
            continue
        if has_fix_detail(detail):
            return True
    return False


def eligible_scoped_delta(pages, reservations, comment_id):
    if not comment_id or any(isinstance(entry, dict) and "scoped_delta_of" in entry for entry in reservations):
        return False  # Once a round has started, a different comment cannot reset the cap.
    latest = latest_verdict("12b", pages, include_dispositions=True)
    if not latest:
        return False
    comment, lines = latest
    return (str(comment["id"]) == comment_id
            and comment.get("author_association") in TRUSTED_ASSOCIATIONS
            and re.match(rf"^#{{0,6}} ?PM 12b(?: delta)?: REVISE at {FULL_SHA}(?=$|[\s.,;)])", lines[0]) is not None
            and not findings_all_other(lines)
            and has_must_fixes(lines))


def fetch_comment_pages(pr):
    response = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--paginate", "--slurp",
         f"repos/Scribie/heydonna-app/issues/{pr}/comments?per_page=100"],
        check=True, capture_output=True, timeout=12,
    )
    return json.loads(response.stdout)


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
    if inprocess_reserve(environ):
        entry["inprocess"] = True  # the PM's own Agent run: no out file, no completion file, no launcher receipt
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
        # Only the runner's settled completion is evidence; a launcher may exit first.
        raw = Path(completion).read_text(encoding="utf-8")
        if completion.endswith('/receipt.json'):
            receipt = json.loads(raw)
            if not isinstance(receipt, dict) or type(receipt.get('rc')) is not int:
                return False
            rc = receipt['rc']
        elif re.fullmatch(r"[0-9]{1,3}\n", raw):
            rc = int(raw)
        else:
            return False
    except (OSError, UnicodeError, ValueError):
        return False
    return out_state(out_file, token, now, completed_refusal=rc in (73, 74, 75)) == "none"


def inprocess_reserve(environ):
    """True for the PM's in-process 12b reserve (PROXY_REVIEW_CAP_INPROCESS=1), never for a proxy-agent launch."""
    return environ.get("PROXY_REVIEW_CAP_INPROCESS") == "1" and environ.get("PROXY_REVIEW_CAP_CALLER") != "proxy-agent"


def paired_receipts(receipts, reservations):
    """The receipts with each explicitly paired verdict carrying its reservation's token (see `pair`).

    Only the `paired_comment` a validated `pair` stored on a reservation counts. A paired verdict is then one round with
    its reservation, and a waived (all-`other`) one frees it like any other waived verdict. Fresh GitHub history never
    erases a pairing, because it lives on the reservation record and is applied here, at counting time.
    """
    paired = {}
    for entry in reservations:
        comment = entry.get("paired_comment") if isinstance(entry, dict) else None
        if isinstance(comment, str) and comment.isdigit():
            paired[comment] = reservation_token(entry)
    if not paired:
        return receipts
    return {key: (paired.get(key[len(WAIVED):] if key.startswith(WAIVED) else key) if token is None else token)
            for key, token in receipts.items()}


def split_reservations(stage, receipts, reservations, now=None):
    """(counted tokens, released tokens) of the stored reservations. Only 12b releases abandoned launches."""
    now = time.time() if now is None else now
    receipts = paired_receipts(receipts, reservations)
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
    receipts = paired_receipts(receipts, reservations)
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


SLACK_TS = r"[0-9]{10}\.[0-9]{6}"
GRANT_LINE = re.compile(rf"^CTO_GRANT: pr=([1-9][0-9]*) head=([0-9a-f]{{40}}) ts=({SLACK_TS})(?: thread=({SLACK_TS}))?$")
CODE_GO_LINE = re.compile(rf"GO #([1-9][0-9]*) ({SHA}) code")
GRANT_CHANNEL = "C0ALZJHGE49"
GRANT_AUTHOR = "U0BNFGX2UAX"


def parse_grant(brief, pr):
    lines = [line for line in brief.splitlines() if line.lstrip().startswith("CTO_GRANT:")]
    if not lines:
        return None
    match = GRANT_LINE.fullmatch(lines[0]) if len(lines) == 1 else None
    if not match or int(match[1]) != pr:
        raise ValueError("grant_malformed_or_wrong_pr")
    return match.groups()[1:] if match[4] else (match[2], match[3])


def thread_grant_message(token, ts, thread):
    # Slack returns replies in ascending order; start at the desired reply (inclusive).
    query = urlencode({"channel": GRANT_CHANNEL, "ts": thread, "oldest": ts, "inclusive": "true"})
    request = Request("https://slack.com/api/conversations.replies?" + query,
                      headers={"Authorization": "Bearer " + token})
    try:
        with urlopen(request, timeout=5) as response:
            result = json.load(response)
    except (OSError, ValueError):
        return None  # A bad/missing hint or unavailable replies API must not disable the old lookup.
    messages = result.get("messages") if isinstance(result, dict) and result.get("ok") is True else None
    for message in messages if isinstance(messages, list) else ():
        if isinstance(message, dict) and message.get("ts") == ts:
            # replies was restricted to GRANT_CHANNEL; unlike search, it doesn't attach channel metadata.
            return {**message, "channel": {"id": GRANT_CHANNEL}}
    return None


def slack_grant_message(pr, ts, thread=None):
    # Use the same user token for both lookups; unindexed replies are visible in their thread.
    env_path = Path.home() / "Downloads/projects/heydonna-app/.env.local"
    token = None
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("SLACK_USER_TOKEN="):
            token = line.split("=", 1)[1].strip().strip('"').strip("'")
            break
    if not token:
        raise ValueError("slack_token_unavailable")
    if thread:
        message = thread_grant_message(token, ts, thread)
        if message is not None:
            return message
    for page in range(1, 21):
        query = urlencode({"query": f'in:heydonna-dev "#{pr}"', "count": 100, "page": page})
        request = Request("https://slack.com/api/search.messages?" + query,
                          headers={"Authorization": "Bearer " + token})
        with urlopen(request, timeout=30) as response:
            result = json.load(response)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ValueError("slack_unavailable")
        messages = result.get("messages")
        if not isinstance(messages, dict) or not isinstance(messages.get("matches"), list):
            raise ValueError("slack_malformed")
        for message in messages["matches"]:
            if isinstance(message, dict) and message.get("ts") == ts:
                return message
        paging = messages.get("paging")
        if not isinstance(paging, dict) or type(paging.get("pages")) is not int:
            raise ValueError("slack_malformed_paging")
        if page >= paging["pages"]:
            break
    raise ValueError("slack_message_not_found")


def verify_grant(pr, stage, grant):
    head, ts, *thread = grant
    if stage != "code" and live_head(pr) != head:
        raise ValueError("head_mismatch")
    message = slack_grant_message(pr, ts, *thread)
    channel = message.get("channel")
    text = message.get("text")
    if not isinstance(channel, dict) or channel.get("id") != GRANT_CHANNEL:
        raise ValueError("wrong_channel")
    if message.get("user") != GRANT_AUTHOR:
        raise ValueError("wrong_author")
    if not isinstance(text, str) or not re.search(rf"(?<![0-9])#{pr}(?![0-9])", text):
        raise ValueError("wrong_pr")
    code_go = CODE_GO_LINE.fullmatch(text.strip())
    if stage == "code":
        if not code_go or int(code_go[1]) != pr:
            raise ValueError("not_a_grant")
        if not head.startswith(code_go[2].lower()) or live_head(pr) != head:
            raise ValueError("head_mismatch")
        return
    if code_go:
        raise ValueError("stage_mismatch")
    prefixes = re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{7,40}(?![0-9a-fA-F])", text)
    if not any(head.startswith(prefix.lower()) for prefix in prefixes):
        raise ValueError("head_missing")
    named = set(re.findall(r"\b(?:12b|qa)\b", text, re.I))
    named = {name.lower() for name in named}
    if (named and named != {stage}) or (not named and stage != "12b"):
        raise ValueError("stage_mismatch")
    if re.search(r"\b(?:hold|block(?:ed)?|revise|reject(?:ed)?|den(?:y|ied)|not|no|without)\b|\bdon['’]t\b", text, re.I):
        raise ValueError("not_a_grant")
    clauses = re.split(r"[.!?;\n]+", text)
    if not any(
        re.search(r"\b(?:GO|grant(?:s|ed)?|approve(?:d)?)\b", clause, re.I)
        and re.search(rf"(?<![0-9])#{pr}(?![0-9])", clause)
        and any(head.startswith(prefix.lower()) for prefix in re.findall(
            r"(?<![0-9a-fA-F])[0-9a-fA-F]{7,40}(?![0-9a-fA-F])", clause))
        and not re.search(r"\b(?:hold|block(?:ed)?|revise|reject(?:ed)?|den(?:y|ied)|not|no|without)\b|\bdon['’]t\b", clause, re.I)
        for clause in clauses
    ):
        raise ValueError("not_a_grant")


def grant_consumed(conn, pr, ts):
    if conn is None:
        return False
    for stage, receipt_json, reservation_json in conn.execute(
            "SELECT stage, receipts, reservations FROM rounds WHERE pr=?", (pr,)):
        receipts, reservations = json.loads(receipt_json), json.loads(reservation_json)
        released = split_reservations(stage, receipts, reservations)[1]
        for entry in reservations:
            if (isinstance(entry, dict) and entry.get("cto_ts") == ts
                    and reservation_token(entry) not in released):
                return True
    return False


def check(conn, stage, pr, reserve, debug=False, environ=None, grant=None, scope=None):
    now = time.time()
    key = (pr, stage)
    label = f"stage={stage} pr={pr}"
    saved = conn.execute("SELECT receipts, reservations FROM rounds WHERE pr=? AND stage=?", key).fetchone() if conn else None
    receipts, reservations = (json.loads(saved[0]), json.loads(saved[1])) if saved else ({}, [])
    if grant:
        try:
            verify_grant(pr, stage, grant)
            if grant_consumed(conn, pr, grant[1]):
                return 76, f"CTO_GRANT_REFUSED {label} reason=already_consumed", ""
        except ValueError as exc:
            allowed = {"head_mismatch", "head_missing", "stage_mismatch", "wrong_channel", "wrong_author", "wrong_pr", "not_a_grant",
                       "slack_unavailable", "slack_token_unavailable", "slack_message_not_found",
                       "slack_malformed", "slack_malformed_paging"}
            reason = str(exc) if str(exc) in allowed else "verification_failed"
            return 76, f"CTO_GRANT_REFUSED {label} reason={reason}", ""
        except (OSError, subprocess.SubprocessError, TypeError, KeyError):
            return 76, f"CTO_GRANT_REFUSED {label} reason=verification_unavailable", ""
    try:
        # The transaction spans lookup, decision and reservation: another launcher
        # cannot reuse this snapshot while we're claiming a slot.
        pages = fetch_comment_pages(pr)
        current = read_receipts(stage, pages)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 76, f"REVIEW_CAP_UNKNOWN {label} reason=github_history_unavailable", ""
    receipts = merge_receipts(receipts, current)
    occupied, receipt_count, reservation_count = round_counts(stage, receipts, reservations, now)
    summary = f"{label} revise_rounds={occupied} receipts={receipt_count} reservations={reservation_count}"
    released = len(split_reservations(stage, receipts, reservations, now)[1])
    if released:
        summary += f" released={released}"  # abandoned 12b launches that no longer count; their rows stay in the ledger
    token = ""
    # Per-stage caps: all stages 2 rounds (Rajiv C0ALZJHGE49 thread 1796064272.166239, ts 1796232818.684269).
    cap = STAGE_CAPS.get(stage, 2)
    custody = {}
    if occupied < cap:
        rc, note = 0, f"REVIEW_CAP_OK {summary} round={occupied + 1}"
    elif stage == "qa" and debug:
        # MODE: DEBUG never posts a verdict, so it takes no reservation and gets no receipt token.
        rc, note = 0, f"REVIEW_CAP_DEBUG_ALLOWED {label} revise_rounds={occupied}"
    elif grant:
        rc, note = 0, f"CTO_GRANT_OK {summary} round={occupied + 1}"
        custody["cto_ts"] = grant[1]
    elif stage == "12b" and scope and eligible_scoped_delta(pages, reservations, scope):
        rc, note = 0, f"REVIEW_CAP_SCOPED_DELTA_OK {summary} round={occupied + 1} revise_comment={scope}"
        custody["scoped_delta_of"] = scope
    else:
        rc, note = 76, f"REVIEW_CAP_{cap} {summary}"
    if reserve and rc == 0 and (occupied < cap or custody):
        token = uuid.uuid4().hex
        reservations.append({**new_reservation(token, os.environ if environ is None else environ, now), **custody})
    if reserve:
        conn.execute("INSERT OR REPLACE INTO rounds VALUES (?, ?, ?, ?)",
                     (*key, json.dumps(receipts), json.dumps(reservations)))
        conn.commit()
    if token:
        note += f" receipt={token}"
    return rc, note, token


def pair_in_ledger(conn, stage, pr, token, comment_id, pages, now=None):
    """Bind the posted 12b verdict `comment_id` to the reservation `token`: (rc, note). Commits only on success.

    An explicit PM attestation, never an inference: the caller names both ids and every check below must hold (CTO ruling
    on #15492: text, head or time similarity never pairs). The verdict must be a 12b verdict by a trusted author that has
    no receipt line of its own, and neither side may already be paired or posted.
    """
    now = time.time() if now is None else now
    label = f"stage={stage} pr={pr}"

    def refuse(reason):
        return 76, f"PAIR_REFUSED {label} reason={reason}"

    if stage != "12b":
        return refuse("12b_only")
    if not re.fullmatch(r"[0-9a-f]{32}", token or "") or not re.fullmatch(r"[0-9]+", comment_id or ""):
        return refuse("token_or_comment_id_malformed")
    comment = next((c for page in pages for c in page if str(c.get("id")) == comment_id), None)
    if comment is None:
        return refuse("comment_not_found")
    body = comment["body"].rstrip()
    lines = body.splitlines()
    if not lines or not is_verdict(stage, lines, set(TOKEN.findall(body))):
        return refuse("comment_is_not_a_12b_verdict")
    if TOKEN.search(body):
        return refuse("comment_carries_its_own_receipt")
    if comment.get("author_association") not in TRUSTED_ASSOCIATIONS:
        return refuse("comment_author_not_trusted")
    saved = conn.execute("SELECT receipts, reservations FROM rounds WHERE pr=? AND stage=?", (pr, stage)).fetchone()
    receipts, reservations = (json.loads(saved[0]), json.loads(saved[1])) if saved else ({}, [])
    receipts = merge_receipts(receipts, read_receipts(stage, pages))
    index = next((i for i, entry in enumerate(reservations) if reservation_token(entry) == token), None)
    if index is None:
        return refuse("reservation_not_found")
    for entry in reservations:
        bond = entry.get("paired_comment") if isinstance(entry, dict) else None
        if bond and (reservation_token(entry) == token or bond == comment_id):
            return refuse("reservation_or_comment_already_paired")
    if token in {value for value in receipts.values() if value}:
        return refuse("reservation_already_posted")
    entry = reservations[index] if isinstance(reservations[index], dict) else {"token": token}
    reservations[index] = {**entry, "paired_comment": comment_id, "paired_at": now}
    conn.execute("INSERT OR REPLACE INTO rounds VALUES (?, ?, ?, ?)",
                 (pr, stage, json.dumps(receipts), json.dumps(reservations)))
    conn.commit()
    occupied, receipt_count, reservation_count = round_counts(stage, receipts, reservations, now)
    return 0, (f"PAIRED {label} token={token} comment={comment_id} "
               f"revise_rounds={occupied} receipts={receipt_count} reservations={reservation_count}")


def pair_mode(stage, pr, flags, database):
    """`pair <agent> <brief> <token> <comment id>`: the only writer of a pairing (see the module docstring)."""
    if len(flags) != 2:
        print(f"proxy-agent: PAIR_REFUSED stage={stage} pr={pr} reason=usage; pair <agent> <brief> <token> <comment id>",
              file=sys.stderr)
        return 76
    conn = None
    try:
        pages = _gh_json(f"repos/Scribie/heydonna-app/issues/{pr}/comments?per_page=100", "--paginate", "--slurp")
        if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
            raise ValueError("unexpected comment pages")
        os.umask(0o077)
        database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(database, timeout=20)
        conn.execute("CREATE TABLE IF NOT EXISTS rounds (pr INTEGER, stage TEXT, receipts TEXT, reservations TEXT, PRIMARY KEY(pr, stage))")
        conn.execute("BEGIN IMMEDIATE")
        rc, note = pair_in_ledger(conn, stage, pr, flags[0], flags[1], pages)
    except (OSError, ValueError, sqlite3.Error, TypeError, KeyError, subprocess.SubprocessError):
        print(f"proxy-agent: PAIR_UNKNOWN stage={stage} pr={pr} reason=state_or_github_unavailable", file=sys.stderr)
        return 76
    finally:
        if conn is not None:
            conn.close()
    print(f"proxy-agent: {note}", file=sys.stderr)
    return rc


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


def release_reservation(conn, stage, pr, token):
    """Remove only the exact reservation for a launch proven not to have started."""
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("invalid reservation token")
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT reservations FROM rounds WHERE pr=? AND stage=?", (pr, stage)).fetchone()
    if row:
        reservations = json.loads(row[0])
        reservations = [entry for entry in reservations if reservation_token(entry) != token]
        conn.execute("UPDATE rounds SET reservations=? WHERE pr=? AND stage=?", (json.dumps(reservations), pr, stage))
    conn.commit()


def consume_code_grant(pr, head, ts):
    """Claim at Codex dispatch, without consulting or changing another stage's cap."""
    if not GRANT_LINE.fullmatch(f"CTO_GRANT: pr={pr} head={head} ts={ts}"):
        print("CTO_GRANT_REFUSED stage=code reason=malformed", file=sys.stderr)
        return 76
    pr = int(pr)
    try:
        verify_grant(pr, "code", (head, ts))
        database = Path.home() / ".claude/state/proxy-review-cap.sqlite3"
        os.umask(0o077)
        database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with sqlite3.connect(database, timeout=20) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS rounds (pr INTEGER, stage TEXT, receipts TEXT, reservations TEXT, PRIMARY KEY(pr, stage))")
            conn.execute("BEGIN IMMEDIATE")
            if grant_consumed(conn, pr, ts):
                print(f"CTO_GRANT_REFUSED stage=code pr={pr} reason=already_consumed", file=sys.stderr)
                return 76
            row = conn.execute("SELECT reservations FROM rounds WHERE pr=? AND stage='code'", (pr,)).fetchone()
            reservations = json.loads(row[0]) if row else []
            reservations.append({"token": uuid.uuid4().hex, "cto_ts": ts, "head": head})
            conn.execute("INSERT OR REPLACE INTO rounds VALUES (?, 'code', '{}', ?)",
                         (pr, json.dumps(reservations)))
    except (OSError, ValueError, sqlite3.Error, TypeError, KeyError, OverflowError, subprocess.SubprocessError):
        print(f"CTO_GRANT_REFUSED stage=code pr={pr} reason=verification_or_state_unavailable", file=sys.stderr)
        return 76
    print(f"CTO_GRANT_OK stage=code pr={pr} head={head}", file=sys.stderr)
    return 0


def main(mode, agent_type, brief_path, *flags):
    if mode == "consume-code-grant":
        return consume_code_grant(agent_type, brief_path, flags[0]) if len(flags) == 1 else 76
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
        if mode == "pair":
            return pair_mode(stage, pr, flags, root / "proxy-review-cap.sqlite3")
        database = root / "proxy-review-cap.sqlite3"
        if mode == "release":
            if len(flags) != 1 or not database.exists():
                raise ValueError("release requires an existing ledger and token")
            conn = sqlite3.connect(database, timeout=20)
            release_reservation(conn, stage, pr, flags[0])
            return 0
        grant = parse_grant(brief, pr)
        reserve = mode == "reserve"
        if reserve:
            os.umask(0o077)
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            conn = sqlite3.connect(database, timeout=20)
            conn.execute("CREATE TABLE IF NOT EXISTS rounds (pr INTEGER, stage TEXT, receipts TEXT, reservations TEXT, PRIMARY KEY(pr, stage))")
            conn.execute("BEGIN IMMEDIATE")
        elif database.exists():
            conn = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        scope = scoped_delta_comment(brief, pr) if stage == "12b" else None
        rc, note, token = check(conn, stage, pr, reserve, is_debug_brief(brief), grant=grant, scope=scope)
        print(f"proxy-agent: {note}", file=sys.stderr)
        if token and inprocess_reserve(os.environ):
            print(f"proxy-agent: IN_PROCESS_RECEIPT stage={stage} pr={pr} end the posted verdict with this exact line so it pairs "
                  f"with its reservation: REVIEW_ROUND_RECEIPT: {token}", file=sys.stderr)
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

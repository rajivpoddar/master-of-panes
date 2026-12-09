#!/usr/bin/env python3
"""Compose the 3h heartbeat and the 1h hourly post (docs/pm/heartbeat-redesign-2026-09-29.md).

3h (--mode 3h): Axiom errors + support inbox + usage. Do not mention the CTO.

1h (--mode 1h): "Hourly — HH:MM IST", Axiom errors + open PRs. Mentions CTO
ONLY when the post carries a merge ask, an admission ask or a ladder
escalation (Rajiv 11:02 IST same thread).

Both: compact blocks, no tables, "quiet" for empty operational blocks, housekeeping
collapsed to one `_Ops:_` footer line only when something failed. Decisions pending
on Rajiv use the read-only ledger (up to 6 recent rows plus overflow/stale counts),
with one blank spacer before the section. The 1h post also reports inactive agents.

The composer never posts to Slack. It prints the message; the calling skill posts.
Inputs are either collected live (default) or given as JSON files (--*-json)
for dry runs and tests.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import json
import importlib.util
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
from itertools import islice
from time import monotonic
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

CTO = "<@U0BNFGX2UAX>"
IST = timezone(timedelta(hours=5, minutes=30))
SCRIPTS = Path(__file__).resolve().parent
AXIOM_REPORT = SCRIPTS / "heartbeat-axiom.py"  # MoP-side helper (moved from heydonna-app)
# Priority inversion and pending GitHub checks complete paginated, live reads; allow one
# bounded 45s extension for those legitimately necessary probes.
COLLECTOR_TIMEOUTS = {
    "axiom": 45, "active-users": 45, "error-map": 90, "support": 120,
    "pr-open-snapshot": 210, "priority-inversion": 90,
    "pending-github": 90, "remote-boxes": 30,
    "usage": 30, "email": 30, "proxies": 5, "ci-selection": 60, "reminders": 5,
    "sarvam": 25,
}
# Independent hourly checks share one deadline, not the sum of their limits.
COMPOSE_COLLECTOR_BUDGET = 210
HOURLY_CACHE = Path.home() / ".claude/state/hourly-cache"
CACHE_MAX_AGE = 6 * 3600
MAX_CODES = 5
MAX_SUPPORT = 5
MAX_PRS = 8
# Slack rejects a block whose text exceeds 3,000 chars (invalid_blocks); a 3,141-char superseded-saves
# line did exactly that. No output line may exceed MAX_LINE_CHARS. compose() caps lines earlier by
# MAX_LINE_CHARS - LINE_NOTE_RESERVE so that main() can still append a stale-evidence note, then
# main() applies the full cap as the final backstop.
MAX_LINE_CHARS = 2900
LINE_NOTE_RESERVE = 300
MAX_SUPERSEDED_REFS = 12


def cap_line(line: str, limit: int = MAX_LINE_CHARS) -> str:
    """Bound one physical line to `limit` chars: first N items plus "+K more".

    Cuts at a ", " or "; " item boundary (whichever keeps more) so no item is split. A line with no
    usable boundary is hard-truncated with an ellipsis. Never raises; lines within the limit are
    returned unchanged.
    """
    if not isinstance(line, str) or len(line) <= limit:
        return line
    best = None
    for sep in ("; ", ", "):
        items = line.split(sep)
        total = len(items)
        joined = 0  # length of sep.join(items[:kept])
        fit = 0
        for kept in range(1, total):  # at least one item is dropped, so "+K more" is always honest
            joined += len(items[kept - 1]) + (len(sep) if kept > 1 else 0)
            if joined > limit:
                break
            if joined + len(sep) + len(f"+{total - kept} more") <= limit:
                fit = kept
        if fit:
            candidate = f"{sep.join(items[:fit])}{sep}+{total - fit} more"
            if best is None or len(candidate) > len(best):
                best = candidate
    if best is not None:
        return best
    head = line[: max(limit - 1, 0)]
    if head.rfind("<") > head.rfind(">"):  # never leave half a <@U…> mention
        head = head[: head.rfind("<")]
    return head.rstrip() + "…"


def cap_lines(text: str, limit: int = MAX_LINE_CHARS) -> str:
    """cap_line over every physical line of a report; line count and order are unchanged."""
    return "\n".join(cap_line(line, limit) for line in text.split("\n"))


def _num(value) -> str:
    if value is None:
        return "?"
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


def three_hour_map_args(axiom: dict) -> list[str]:
    codes = dict.fromkeys(row['code'] for row in axiom.get('top', []) + axiom.get('all_codes', []))
    return [arg for code in codes for arg in ('--code', code)]


def error_block(axiom: dict | None, mapping: dict, window_label: str) -> tuple[list[str], str, int]:
    """Return (lines, tldr_fragment, new_code_count)."""
    if axiom is None:
        return [f"*Axiom errors ({window_label}):* unavailable"], "Axiom unavailable", 0
    head = f"*Axiom errors ({window_label}):* {axiom.get('events', 0)} errors / {axiom.get('users', 0)} users"
    compare = []
    if "prior_events" in axiom:
        compare.append(f"prior {axiom['prior_events']}")
    if axiom.get("same_slot_median_events") is not None:
        compare.append(f"7-day same-slot median {_num(axiom['same_slot_median_events'])}")
    if compare:
        head += f" ({', '.join(compare)})"
    sup = axiom.get("superseded_saves")
    sup_line = []
    if sup is not None:
        refs = axiom.get('superseded_save_refs')
        if isinstance(refs, list) and len(refs) == sup:
            if window_label == '3h':
                from collections import Counter
                users = Counter(r['user_hash'] for r in refs if r.get('identity_kind') == 'userIdSha256')
                fallback = Counter((r.get('identity_kind') or 'missing-kind', r.get('user_hash', 'unknown'))
                                   for r in refs if r.get('identity_kind') != 'userIdSha256')
                top_users = sorted(users.items(), key=lambda item: (-item[1], item[0]))[:3]
                details = [f'{user}: {count}' for user, count in top_users]
                details.extend(f'{kind} {identity}: {count}' for (kind, identity), count in
                               sorted(fallback.items(), key=lambda item: (-item[1], item[0]))[:3])
                groups = []
                if users:
                    groups.append(f'{len(users)} distinct users')
                if fallback:
                    counts = Counter()
                    for (kind, _identity), count in fallback.items():
                        counts[kind] += count
                    groups.extend(f'{kind} fallback: {count}' for kind, count in sorted(counts.items()))
                sup_line = [f"superseded saves: {sup} — {', '.join(groups) or 'no identified observations'}; "
                            f"top: {', '.join(details) or 'none'}"]
            else:
                shown = [f"{r['time']} {r.get('identity_kind', 'userSha256')}:{r['user_hash']}"
                         for r in refs[:MAX_SUPERSEDED_REFS]]
                if len(refs) > MAX_SUPERSEDED_REFS:
                    shown.append(f"+{len(refs) - MAX_SUPERSEDED_REFS} more")
                details = ', '.join(shown)
                sup_line = [f"superseded saves: {sup}" + (f" — {details}" if details else '')]
        else:
            sup_line = [f"superseded saves: {sup} — references unavailable"]
    if not axiom.get("events"):
        return [head + " — quiet"] + sup_line, "errors quiet", 0
    lines = [head]
    new = 0
    new_codes = []
    for row in axiom.get("top", [])[:MAX_CODES]:
        m = mapping.get(row["code"], {})
        if row['code'] == 'uncaught_error':
            signatures = axiom.get('uncaught_signatures')
            if isinstance(signatures, dict) and sum(signatures.get(k, 0) for k in ('resize_observer', 'unmapped')) == row['events']:
                parts = []
                if signatures.get('resize_observer'):
                    parts.append(f"#13670 ({signatures['resize_observer']} ev)")
                if signatures.get('unmapped'):
                    parts.append(f"unmapped (new signature): {signatures['unmapped']} ev")
                    new += 1
                    new_codes.append(row['code'])
                target = '→ ' + '; '.join(parts) if parts else ''
            else:
                target = '→ unmapped (signature unavailable)'
        elif m.get("status") == "NEW":
            new += 1
            new_codes.append(row['code'])
            target = "NEW → launch customer-artifact-investigator"
        elif m.get("refs"):
            target = "→ " + ", ".join(m["refs"][:2])
        else:
            target = ""
        lines.append(f"• {row['code']} — {row['events']} ev / {row['users']} users {target}".rstrip())
    # The named off-top NEW/unmapped detail belongs only to the 3h cadence.
    # Keep the 1h branch byte-for-byte compatible with the prior renderer:
    # its top-five mapper contract intentionally does not expose off-top rows.
    shown = {row["code"] for row in axiom.get("top", [])[:MAX_CODES]}
    other_codes = axiom.get("other_codes", 0)
    other_events = axiom.get("other_events", 0)
    for row in axiom.get("all_codes", []):
        code = row["code"]
        m = mapping.get(code, {})
        if code == 'uncaught_error' or code in shown:
            continue
        if window_label != "3h":
            if m.get("status") != "mapped" or not m.get("refs"):
                continue
            shown.add(code)
            lines.append(f"+ {code}: {row['events']} ev / {row['users']} user{'s' if row['users'] != 1 else ''} → {', '.join(m['refs'][:2])}")
            other_codes -= 1
            other_events -= row["events"]
            continue
        status = m.get("status")
        refs = m.get("refs") or []
        if status == "mapped" and refs:
            target = "→ " + ", ".join(refs[:2])
            prefix = "+"
        elif status == "NEW":
            new += 1
            new_codes.append(code)
            target = "NEW → launch customer-artifact-investigator"
            prefix = "•"
        elif status in {"unmapped", None} or not refs:
            target = "unmapped → classify and route for investigation"
            prefix = "•"
        else:
            continue
        shown.add(code)
        lines.append(f"{prefix} {code} — {row['events']} ev / {row['users']} users {target}")
        other_codes -= 1
        other_events -= row["events"]
    if other_codes > 0:
        lines.append(f"• +{other_codes} other codes, {other_events} events")
    tldr = f"{axiom['events']} errors / {axiom['users']} users"
    if new:
        suffix = f": {', '.join(new_codes)}" if window_label == '3h' else ''
        tldr += f" ({new} NEW code{'s' if new > 1 else ''}{suffix})"
    return lines + sup_line, tldr, new


# Support items render WITHOUT customer text (27 Nov: the 3h post quoted a customer message and a full
# email, so the posting lane refused it). A line shows only the masked sender (#3212 maskEmail, the same
# masking as the active-users line), a closed-set topic label, state/age, linked issue and the thread or
# ticket link. Anything outside the closed topic set renders as the default label, never as free text.
SUPPORT_TOPICS = frozenset({
    "editor locked / read-only", "saving or sync issue", "export / download issue", "audio or upload issue",
    "AI proofread / format", "login or account access", "billing or credits", "template or jobsheet",
    "Practice mode", "editor error or slowness", "general question",
})
SUPPORT_DEFAULT_TOPIC = "general question"
SUPPORT_NO_SENDER = "(no email)"
_SAFE_URL = re.compile(r"^https://[\w.-]+/[\w./?=&%-]*$")


def _support_mask_email(addr: str) -> str:
    """The app's #3212 maskEmail: keep the 1st char, then mask-2 / keep-2. A local part of 2 chars or
    fewer is masked whole, as the collector does (CTO REVISE 27 Nov: 'a@x.com' stayed unmasked)."""
    local, _, domain = addr.partition("@")
    if len(local) <= 2:
        return f"***@{domain}"
    return "".join(c if i == 0 or (i - 1) % 4 >= 2 else "*" for i, c in enumerate(local)) + f"@{domain}"


def _support_sender(item: dict) -> str:
    value = item.get("sender_masked")
    if not isinstance(value, str) or not _EMAIL_ADDR.fullmatch(value.replace("*", "x")):
        return SUPPORT_NO_SENDER
    # Defense in depth: an unmasked address from an older collector is masked here.
    return value if "*" in value.partition("@")[0] else _support_mask_email(value)


def _support_topic(item: dict) -> str:
    topic = item.get("topic")
    return topic if topic in SUPPORT_TOPICS else SUPPORT_DEFAULT_TOPIC


def _support_link(url, label: str) -> str:
    return f" — <{url}|{label}>" if isinstance(url, str) and _SAFE_URL.match(url) else ""


# CTO REVISE of 6c135e49 (C0ALZJHGE49 thread 1795719214.341069): the support collector's failures carried
# raw Convex CLI stderr, which could hold a clipped email or customer excerpt that the final masker misses.
# Only the collector's fixed shape "<source>: fetch failed (<status>)" is printed; anything else is
# replaced by fixed text (the raw detail stays in the collector's 0600 diagnostics file).
_SUPPORT_FAILURE = re.compile(r"^[A-Za-z0-9_ #.-]{1,40}: fetch failed \([A-Za-z0-9_ #.,;:=/-]{0,160}\)$")
SUPPORT_FAILURE_WITHHELD = "support: fetch failed (detail withheld)"
SUPPORT_DIAG_LOG = Path(os.environ.get("SUPPORT_DIAG_LOG") or Path.home() / (".claude/projects/-home-sutra-Downloads-projects-heydonna-app/state/support-inbox-diagnostics.log" if sys.platform.startswith("linux") else ".claude/projects/-Users-rajiv-Downloads-projects-heydonna-app/state/support-inbox-diagnostics.log"))


def support_failures(support: dict | None) -> list[str]:
    """Fixed-text support failures, safe for Slack."""
    raw = (support or {}).get("failures") or []
    if not isinstance(raw, list):
        raw = [raw]
    return [f if isinstance(f, str) and _SUPPORT_FAILURE.fullmatch(f) else SUPPORT_FAILURE_WITHHELD for f in raw]


def _support_diagnostic(status: str, detail: str) -> None:
    """Raw collector stderr goes to the 0600 diagnostics file only. Best effort."""
    try:
        SUPPORT_DIAG_LOG.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(SUPPORT_DIAG_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            line = json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "source": "support collector", "status": status, "detail": (detail or "")[-4000:]})
            os.write(fd, (line + "\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except OSError:
        pass


def support_block(support: dict | None, window_label: str) -> tuple[list[str], str]:
    if support is None:
        return [f"*Support ({window_label}):* unavailable"], "support unavailable"
    failures = support_failures(support)
    threshold = support.get("threshold_min", 60)
    slack = support.get("slack", [])
    in_app = support.get("in_app", [])
    if failures:
        return [f"*Support ({window_label}):* UNAVAILABLE ({'; '.join(failures)})"], "support unavailable"
    if not slack and not in_app:
        return [f"*Support ({window_label}):* quiet"], "support quiet"
    needs = [t for t in slack if t["state"] == "needs_reply"]
    answered = [t for t in slack if t["state"] == "answered"]
    requester_resolved = any(t.get("answered_by") is None for t in answered)
    lines = [f"*Support ({window_label}):* {len(slack)} Slack thread(s), {len(in_app)} in-app"]
    for t in sorted(needs, key=lambda t: -t["age_min"])[:MAX_SUPPORT]:
        flag = " ⚠" if t["age_min"] >= threshold else ""
        linked = f" — linked #{t['links'][0]}" if t.get("links") else ""
        state = "OVERDUE" if t.get("overdue") else "NEEDS REPLY"
        lines.append(f"• {_support_sender(t)} — {_support_topic(t)} — {state} ({t['age_min']}m){flag}{linked}"
                     f"{_support_link(t.get('permalink'), 'thread')}")
    if len(needs) > MAX_SUPPORT:
        lines.append(f"• +{len(needs) - MAX_SUPPORT} more needing a reply")
    if len(answered) > 3:
        lines.append(f"• {len(answered)} {'answered/resolved' if requester_resolved else 'answered'}")
    else:
        for t in answered:
            at = datetime.fromtimestamp(t["answered_at"], IST).strftime("%H:%M") if t.get("answered_at") else ""
            linked = f" — linked #{t['links'][0]}" if t.get("links") else ""
            attribution = f"answered by {t['answered_by']}" if t.get("answered_by") else "resolved by requester"
            lines.append(f"• {_support_sender(t)} — {_support_topic(t)} ({t.get('age_min', 0)}m) — {attribution} {at}"
                         f"{linked}{_support_link(t.get('permalink'), 'thread')}")
    for f in in_app[:3]:
        state = f"linked #{f['links'][0]}" if f.get("links") else str(f.get("state") or "").replace("_", " ")
        auto = " (auto)" if f.get("auto") else ""
        lines.append(f"• In-app {f.get('type')}{auto} — {_support_sender(f)} — {_support_topic(f)} — {state}"
                     f"{_support_link(f.get('link'), 'ticket')}")
    if len(in_app) > 3:
        lines.append(f"• +{len(in_app) - 3} more in-app")
    overdue = [t for t in needs if t["age_min"] >= threshold]
    tldr = f"{len(needs)} support thread(s) need a reply" if needs else "support answered"
    if not needs and requester_resolved:
        tldr = "support answered/resolved" if any(t.get("answered_by") for t in answered) else "support resolved"
    if overdue:
        tldr += f" ({len(overdue)} overdue, oldest {max(t['age_min'] for t in overdue)}m)"
    return lines, tldr


MAX_USERS = 6


def active_users_block(active: dict | None, window_label: str) -> tuple[list[str], str]:
    """One header line + up to MAX_USERS compact user lines (keeps the post <= ~22 lines)."""
    if active is None:
        return [f"*Active users ({window_label}):* unavailable"], "active users unavailable"
    if active.get("unavailable_reason"):
        return [f"*Active users ({window_label}):* UNAVAILABLE ({active['unavailable_reason']})"], "active users unavailable"
    users = active.get('users', [])
    def excluded_domain(row):
        email = str(row.get('user') or '').strip().lower()
        domain = email.rpartition('@')[2] if '@' in email else ''
        return domain == 'scribie.com' or domain.endswith('.scribie.com')
    users = [u for u in users if not excluded_domain(u)]
    removed = len(active.get('users', [])) - len(users)
    count = max(0, active.get("count", 0) - removed)
    non_scribie_count = active.get("non_scribie_count")
    if non_scribie_count is not None:
        non_scribie_count = max(0, non_scribie_count - removed)
    if non_scribie_count is None:
        head = f"*Active users ({window_label}):* {count}"
    else:
        head = f"*Active users ({window_label}):* {non_scribie_count} non-Scribie"
        head += f" ({count} external +{active.get('internal', 0)} internal)"
    if active.get("prior_non_scribie_count") is not None:
        head += f" (prior {active['prior_non_scribie_count']})"
    elif active.get("prior_count") is not None:
        head += f" (prior {active['prior_count']})"
    if non_scribie_count is None and active.get("internal"):
        head += f" +{active['internal']} internal"
    if "excluded_scribie" in active or removed:
        head += f"; {active.get('excluded_scribie', 0) + removed} Scribie excluded"
        head += f" — {active.get('method', '')}"
    if active.get("unclassified"):
        head += f"; unclassified {active['unclassified']} ({', '.join(active.get('unclassified_users', []))})"
    if not users:
        total = non_scribie_count if non_scribie_count is not None else count
        suffix = " — quiet" if total == 0 and not active.get("unclassified") else ""
        label = "non-Scribie active users" if non_scribie_count is not None else "active users"
        return [head + suffix], f"{total} {label}"
    shown = [f"{u['user']} ({u['files']}f)" for u in users[:MAX_USERS * 2]]
    lines = [head]
    for i in range(0, min(len(shown), MAX_USERS * 2), 3):
        lines.append("• " + ", ".join(shown[i:i + 3]))
    if len(users) > MAX_USERS * 2:
        lines.append(f"• +{len(users) - MAX_USERS * 2} more")
    total = non_scribie_count if non_scribie_count is not None else count
    label = "non-Scribie active users" if non_scribie_count is not None else "active users"
    return lines, f"{total} {label}"


IDLE_SLOT_MIN = 20  # slots must not stay idle > 20 min (20-buddhi-pm.md rule 23)
MOP_SLOTS_URL = "http://127.0.0.1:3100/slots"
MOP_REMINDERS_URL = "http://127.0.0.1:3100/alert-reminders?expired_since=48h"  # MoP 3f4be39: expired, no stop obligation
LANE_SPLIT_MIN = 240  # lanes over 4h get a split check (20-buddhi-pm.md 17 "Thin slices")


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # MoP naive stamps are UTC


SLOT_STATE = Path(os.environ.get(
    "HEARTBEAT_SLOT_STATE",
    str(Path.home() / (".claude/projects/-home-sutra-Downloads-projects-heydonna-app/state/heartbeat-slot-epochs.json" if sys.platform.startswith("linux") else ".claude/projects/-Users-rajiv-Downloads-projects-heydonna-app/state/heartbeat-slot-epochs.json")),
))


def _fmt_dur(minutes: int) -> str:
    return f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"


def lane_started(s: dict) -> datetime | None:
    """When the slot took its current issue/PR lane: MoP assigned_at, else the
    events-history fallback stamped by _fetch_slots (lane_started_at)."""
    return _parse_ts(s.get("assigned_at")) or _parse_ts(s.get("lane_started_at"))


def lane_start_from_events(events: list[dict], issue) -> str | None:
    """Earliest assign-projection timestamp of the newest contiguous run on `issue`
    (events newest-first). Fallback for rows assigned before MoP stamped assigned_at."""
    start = None
    for e in events:
        try:
            got = json.loads(e.get("payload") or "{}").get("issue_projection", {}).get("issue")
        except (ValueError, AttributeError):
            continue
        if got != issue:
            break
        start = e.get("timestamp")
    return start


def slot_transitions(slots_doc: dict | None, now: datetime, prev: dict | None) -> tuple[dict, dict]:
    """Pure: return (change_time_by_slot, new_state). A slot's change time is when its
    (assignment_epoch, occupied) pair was first seen different from the previous run;
    this is the release time used for free-slot idle."""
    prev = prev or {}
    state: dict = {}
    changed: dict = {}
    slots = (slots_doc or {}).get("slots", []) if isinstance(slots_doc, dict) else (slots_doc or [])
    for s in slots:
        key = str(s.get("slot"))
        sig = [s.get("assignment_epoch"), bool(s.get("occupied"))]
        old = prev.get(key) or {}
        since = old.get("since") if old.get("sig") == sig else now.isoformat()
        state[key] = {"sig": sig, "since": since}
        changed[key] = since
    return changed, state


def slot_provisioned(n) -> bool:
    """A dev slot is provisioned once its checkout exists (S7/S8 come later)."""
    try:
        home_root = "/home/sutra" if sys.platform.startswith("linux") else "/Users/rajiv"
        return os.path.isdir(f"{home_root}/Downloads/projects/heydonna-app-300{int(n)}")
    except (TypeError, ValueError):
        return True


def active_slot_max() -> int:
    """Highest active dev slot (Rajiv C0ALZJHGE49 thread 1793753137.367399, ts
    1793753271.871029: "Remove S5-S8 from the report. They have been decommissioned.")."""
    try:
        return int(os.environ.get("PM_ACTIVE_SLOT_MAX", "4"))
    except ValueError:
        return 4


def slot_block(slots_doc: dict | None, now: datetime, release_seen: dict | None = None) -> tuple[list[str], str, list[str]]:
    """Return (lines, tldr, pm_actions). Rajiv 2026-09-29 13:23 IST:
    "add the slot status to this hourly report as well. idle slots have to be checked."
    Free slots above PM_ACTIVE_SLOT_MAX (decommissioned) are omitted from the
    line, the idle count and idle-slot actions; occupied ones still show.
    """
    if slots_doc is None:
        return ["*Slots:* MoP unreachable"], "slots unknown", []
    slots = slots_doc.get("slots", []) if isinstance(slots_doc, dict) else slots_doc
    cells, actions = [], []
    max_slot = active_slot_max()
    for s in sorted(slots, key=lambda s: s.get("slot", 0)):
        n = s.get("slot")
        if s.get("decommissioned") or s.get("status") == "decommissioned":
            cells.append(f"S{n} {s.get('name') or '?'}: decommissioned")
            continue
        try:
            above_max = int(n) > max_slot
        except (TypeError, ValueError):
            above_max = False
        if above_max and not s.get("occupied"):
            continue
        label = f"S{n} {s.get('name') or '?'}"
        if not s.get("occupied") and not slot_provisioned(n):
            # Configured but not provisioned yet (no checkout): never an idle action.
            cells.append(f"{label}: not provisioned")
            continue
        work = ""
        if s.get("occupied"):
            work = f"#{s['issue']}" if s.get("issue") else "#?"
            if s.get("pr"):
                work += f"/PR#{s['pr']}"
            started = lane_started(s)
            if started:
                lane_min = max(0, int((now - started).total_seconds() // 60))
                work = f"on {work} for {_fmt_dur(lane_min)}"
                if lane_min >= LANE_SPLIT_MIN:
                    work += " ⏱"
                    actions.append(f"split-check S{n} {work}")
        working = s.get("occupied") and s.get("active_turn_state") == "active" and not s.get("idle")
        if s.get("occupied"):
            last = _parse_ts(s.get("last_meaningful_work_at")) or _parse_ts(s.get("last_activity"))
        else:
            # Free slot: idle since it was released, never since pre-release work.
            marks = [_parse_ts(s.get("last_activity")),
                     _parse_ts((release_seen or {}).get(str(s.get("slot"))))]
            marks = [m for m in marks if m]
            last = max(marks) if marks else None
        idle_min = int((now - last).total_seconds() // 60) if last else None
        if working:
            state = "working"
        elif not s.get("occupied"):
            state = f"free {idle_min}m" if idle_min is not None else "free"
        else:
            state = f"idle {idle_min}m" if idle_min is not None else "idle"
        flagged = not working and idle_min is not None and idle_min >= IDLE_SLOT_MIN
        if flagged:
            state += " ⚠"
            actions.append(f"idle-slot S{n} {('#' + str(s['issue'])) if s.get('occupied') and s.get('issue') else 'free'} idle {idle_min}m")
        cells.append(f"{label}: {work + ' ' if work else ''}{state}")
    lines = [f"*Slots ({len(cells)}):*"]
    for i in range(0, len(cells), 2):
        lines.append("• " + " | ".join(cells[i:i + 2]))
    idle_n = sum(a.startswith("idle-slot") for a in actions)
    all_decommissioned = bool(slots) and all(s.get("decommissioned") or s.get("status") == "decommissioned" for s in slots)
    tldr = "dev slots decommissioned" if all_decommissioned else (f"{idle_n} idle slot(s) ≥{IDLE_SLOT_MIN}m" if idle_n else "slots busy")
    split_n = len(actions) - idle_n
    if split_n:
        tldr += f", {split_n} lane(s) ≥{LANE_SPLIT_MIN // 60}h"
    return lines, tldr, actions


def pr_block(prs: list[dict] | None, max_prs: int = MAX_PRS) -> tuple[list[str], str, list[str]]:
    """Return (lines, tldr, merge_asks)."""
    if prs is None:
        return ["*Open PRs:* unavailable"], "PRs unavailable", []
    if not prs:
        return ["*Open PRs (0):* quiet"], "no open PRs", []
    non_drafts = sum(not r.get("isDraft", r.get("draft", False)) for r in prs)
    drafts = len(prs) - non_drafts
    summary = f"{non_drafts} open non-draft PRs (+{drafts} drafts)"
    # S76 cap counts ALL open PRs, drafts included: the same count ready_pool_select.rework_mode uses
    # (Rajiv D0AMF0XE6TS ts 1795235284.771699 "Count drafts"), so the report never hides the pause.
    cap_count = len(prs)
    cap = " — new work paused (rework/repro only)" if cap_count > 25 else ""
    lines = [f"*{summary} — cap {cap_count}/25{cap}:*"]
    order = {"red": 0, "CI+E2E green": 1}
    ranked = sorted(prs, key=lambda r: (order.get(r["state"].split(":")[0], 2), -int(r["number"])))
    for r in ranked[:max_prs]:
        lines.append(f"• #{r['number']} {r['head']} — {r['state']} — {r['owner']} — {r['next']}")
    if len(prs) > max_prs:
        lines.append(f"• +{len(prs) - max_prs} more (pr-open-snapshot.py --text)")
    red = [r for r in prs if r["state"].startswith("red")]
    unowned_red = [r for r in red if "unowned" in r["state"]]
    merge = [f"#{r['number']}@{r['head']}" for r in prs if r["next"] == "CTO merge ask"]
    tldr = summary
    if red:
        tldr += f", {len(red)} red" + (f" ({len(unowned_red)} unowned)" if unowned_red else "")
    if merge:
        tldr += f", {len(merge)} merge-ready"
    return lines, tldr, merge


EMAIL_UNKNOWN_SENDER = "(unknown sender)"
_EMAIL_ADDR = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Match the whole local part of an ingest-masked address, but not a leading
# Slack formatting asterisk (which would make a raw address look masked).
_POST_EMAIL_ADDR = re.compile(r"(?<![\w.+%'-])[\w.+%'-][\w.+%'*-]*@[\w-]+(?:\.[\w-]+)+")


def _mask_post_emails(text: str) -> str:
    if not _POST_EMAIL_ADDR.search(text):
        return text
    spec = importlib.util.spec_from_file_location("heartbeat_axiom", AXIOM_REPORT)
    if spec is None or spec.loader is None:
        raise ImportError("heartbeat Axiom email masker unavailable")
    axiom = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(axiom)
    return _POST_EMAIL_ADDR.sub(lambda match: axiom.mask_email(match[0]), text)


def _email_field(value, limit: int) -> str:
    text = re.sub(r"\s+", " ", value if isinstance(value, str) else "").strip()
    text = _EMAIL_ADDR.sub("[address]", text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def email_block(doc: dict | None, limit: int = 8) -> list[str]:
    """Shared-channel email block (CTO REVISE, C0ALZJHGE49 1791527549.296399).
    Consumes ONLY the producer's structured name/subject fields; never parses free text,
    so no snippet or raw address can reach the channel. Absent/malformed input fails open."""
    if not isinstance(doc, dict) or doc.get("status") != "ok" or not isinstance(doc.get("items"), list):
        return ["*Email digest (last 3h):* unavailable"]
    rows = []
    for item in doc["items"][:limit]:
        if not isinstance(item, dict):
            continue
        name = item.get("name") if isinstance(item.get("name"), str) else ""
        name = EMAIL_UNKNOWN_SENDER if (not name.strip() or "@" in name) else _email_field(name, 28)
        rows.append(f"• {name} — {_email_field(item.get('subject'), 70) or '(no subject)'}")
    total = doc.get("total") if isinstance(doc.get("total"), int) else len(rows)
    if not rows:
        return ["*Email digest (last 3h):* nothing unread needs your attention."]
    return [f"*Email digest (last 3h):* {total} unread need your attention", *rows]


PM_PROJECT = Path.home() / (".claude/projects/-home-sutra-Downloads-projects-heydonna-app" if sys.platform.startswith("linux") else ".claude/projects/-Users-rajiv-Downloads-projects-heydonna-app")
PM_OPS_DB = PM_PROJECT / "state/pm-ops.db"
MAX_DECISIONS = 6
MAX_INACTIVE_AGENTS = 4
PM_SESSION_FRESH_S = 15 * 60
# Rajiv 2026-10-23 (C0ALZJHGE49 ts 1792770807.935489): count every subagent of the PM pane's sessions in the last 24h.
# Pane drops TaskStopped/cleared agents without marking them finished: anything unwritten for 3h is assumed gone
# (PM correction 2026-10-23: ListAgents showed 11 vs 32). Completed agents stay listed only 60m.
AGENT_RECENT_S = 3 * 3600
AGENT_COMPLETED_S = 3600
# Rajiv 2026-10-25 (ts 1792914885.859829): unfinished agents the pane still lists but that went quiet >3h (up to 24h) are
# reported as STALE instead of silently dropped, so the hourly count reconciles with the pane.
AGENT_STALE_MAX_S = 24 * 3600


def _compact(value, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = text if len(text) <= limit else text[:limit - 1].rstrip() + "…"
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


INVENTORY_KINDS = ('ready_pool', 'triage_retained_scope')


def pending_obligations(path: Path, now: datetime) -> dict:
    """Read PM-owned open obligations without creating or modifying the ledger."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM obligations WHERE status='open' AND lower(trim(coalesce(owner,''))) IN ('pm','') "
                                "AND kind NOT IN ('ready_pool','triage_retained_scope') ORDER BY created_at, id").fetchall()
            # Inventory rows are counted separately, never listed as PM actions.
            inventory = {k: 0 for k in INVENTORY_KINDS}
            for kind, count in conn.execute("SELECT kind, COUNT(*) FROM obligations WHERE status='open' "
                                            "AND kind IN ('ready_pool','triage_retained_scope') GROUP BY kind"):
                inventory[kind] = int(count)
        active = []
        for row in rows:
            row = dict(row)
            until = _parse_ts(row.get('suppress_until'))
            if row.get('suppress_until') and until is None:
                return {'error': 'invalid suppression timestamp'}
            if until and until > now:
                continue
            active.append(row)
        return {'items': [r for r in active if r['kind'] != 'backlog'],
                'backlog': sum(r['kind'] == 'backlog' for r in active),
                'inventory': inventory}
    except (OSError, sqlite3.Error) as exc:
        return {'error': type(exc).__name__}


_NEXT_ACTION = re.compile(r'(?im)^\s*(?:[-*]\s*)?(?:\*\*)?next_action(?:\*\*)?\s*:\s*(.+)$')
_MERGE_CONDITION = re.compile(r'\b(?:when|after)\s+(?:PR\s+)?#(\d+)\s+merges\b', re.I)


def pending_github(run=subprocess.run, timeout: int = COLLECTOR_TIMEOUTS["pending-github"]) -> dict:
    """Paginate all open issues and PRs under one overall wall-clock deadline."""
    deadline = monotonic() + timeout

    def api(endpoint):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired('gh api', timeout)
        result = run(['gh', 'api', '--cache', '5m', endpoint], capture_output=True,
                     text=True, errors='replace', timeout=min(45, remaining))
        if result.returncode:
            raise RuntimeError('GitHub API unavailable')
        return json.loads(result.stdout)
    try:
        items, page = [], 1
        while True:
            batch = api(f'repos/Scribie/heydonna-app/issues?state=open&per_page=100&page={page}')
            if not isinstance(batch, list):
                raise ValueError('invalid issue response')
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
            if page > 100:
                raise ValueError('issue pagination limit')
        cache, found = {}, []
        for item in items:
            for match in _NEXT_ACTION.finditer(item.get('body') or ''):
                text = match.group(1)
                condition = _MERGE_CONDITION.search(text)
                if not condition or not re.search(r'\bPM\b', text, re.I):
                    continue
                number = int(condition.group(1))
                if number not in cache:
                    dep = api(f'repos/Scribie/heydonna-app/issues/{number}')
                    if not isinstance(dep, dict) or 'state' not in dep:
                        raise ValueError('invalid dependency response')
                    pr = dep.get('pull_request')
                    if pr is not None and (not isinstance(pr, dict) or 'merged_at' not in pr):
                        raise ValueError('invalid PR response')
                    cache[number] = pr['merged_at'] if pr is not None else None
                if cache[number]:
                    if _parse_ts(cache[number]) is None:
                        raise ValueError('invalid merge timestamp')
                    found.append({'number': item['number'], 'text': text, 'dependency': number, 'merged_at': cache[number]})
        return {'items': found}
    except subprocess.TimeoutExpired:
        return {'error': f'UNAVAILABLE (timeout {timeout}s)'}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return {'error': str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__}


def pending_actions_block(obligations: dict, github: dict, now: datetime) -> list[str]:
    head = '*Pending PM actions:*'
    lines, ledger, issues = [head], [], []
    def age(value):
        started = _parse_ts(value)
        return _fmt_dur(max(0, int((now - started).total_seconds() // 60))) if started else 'unknown'
    if 'error' in obligations:
        lines.append('• obligations: UNAVAILABLE (' + _compact(obligations['error'], 70) + ')')
    else:
        lines[0] += f" backlog rows: {obligations['backlog']} (not shown)"
        held = []
        for row in obligations['items']:
            target = f"#{row['issue']}" if row.get('issue') else f"PR#{row['pr']}" if row.get('pr') else f"obligation #{row['id']}"
            owner = _compact(row.get('owner') or 'PM triage (unowned)', 40)
            blocker = (row.get('blocker') or '').strip()
            review = row.get('next_review_at')
            review_time = _parse_ts(review)
            state = (row.get('external_state') or '').strip()
            is_held = bool(blocker or (review and (review_time is None or review_time > now)) or re.search(r'(?<![a-z0-9])(?:consumed|uncertain|unknown)(?![a-z0-9])', state, re.I))
            if is_held:
                details = []
                if blocker:
                    details.append('hold: ' + _compact(blocker, 180))
                if state:
                    details.append('state: ' + _compact(state, 80))
                if review:
                    details.append('review: ' + _compact(review, 50))
                held.append(f"• {_compact(target, 35)} | HELD | {'; '.join(details)} | {age(row.get('created_at'))} | {owner}")
            else:
                timing = f" | review: {_compact(review, 50)}" if review else ''
                ledger.append(f"• {_compact(target, 35)} | {_compact(row.get('required_action') or row.get('title') or row['kind'], 90)}{timing} | {age(row.get('created_at'))} | {owner}")
        ledger.extend(held)
    inventory_line = None
    if 'error' not in obligations and sum((obligations.get('inventory') or {}).values()):
        inv = obligations['inventory']
        inventory_line = (f"• Inventory: {inv.get('ready_pool', 0)} ready-pool, "
                          f"{inv.get('triage_retained_scope', 0)} triage (not actions)")
    if 'error' in github:
        lines.append('• GitHub: UNAVAILABLE (' + _compact(github['error'], 70) + ')')
    else:
        for item in sorted(github['items'], key=lambda r: (r['merged_at'], r['number'])):
            text = re.sub(r'\s+', ' ', item['text']).strip()
            excerpt = text if len(text) <= 140 else text[:55].rstrip() + ' … ' + text[-80:].lstrip()
            issues.append(f"• #{item['number']} | PM step {_compact(excerpt, 140)} — precondition #{item['dependency']} merged {age(item['merged_at'])} ago | {age(item['merged_at'])} | PM")
    # Reserve room for both sources so a large ledger cannot hide awakened issue steps.
    slots = max(0, 8 - (len(lines) - 1))
    issue_count = min(len(issues), slots // 2) if ledger else min(len(issues), slots)
    ledger_count = min(len(ledger), slots - issue_count)
    issue_count = min(len(issues), slots - ledger_count)
    lines.extend(ledger[:ledger_count]); lines.extend(issues[:issue_count])
    remaining = len(ledger) + len(issues) - ledger_count - issue_count
    if remaining:
        lines.append(f'• +{remaining} more')
    if len(lines) == 1:
        lines.append('• none')
    if inventory_line:
        lines.append(inventory_line)
    return lines


# Rajiv C0ALZJHGE49/1792637124.844719, ts 1792637256.052779.
def read_decisions(path: Path = PM_OPS_DB, now: datetime | None = None) -> dict | None:
    """Read only open decision-kind / Rajiv-owned rows; never create or repair the ledger."""
    now = now or datetime.now(timezone.utc)
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, kind, target_type, target_id, pr, issue, owner, title, required_action, created_at, updated_at "
                "FROM obligations WHERE status='open' AND "
                "(kind IN ('rajiv_decision','rajiv_decision_pending','decision_pending','product_decision') "
                "OR owner='rajiv') ORDER BY updated_at DESC, id DESC"
            ).fetchall()
    except (OSError, sqlite3.Error):
        return None
    items, stale = [], 0
    for row in rows:
        updated = _parse_ts(row["updated_at"])
        if updated is not None and updated >= now - timedelta(days=7):
            items.append(dict(row))
        else:
            stale += 1  # unknown freshness needs ledger triage too, never a current decision claim
    return {"items": items, "stale": stale}


def decision_block(doc: dict | None, now: datetime) -> list[str]:
    head = "*Decisions pending on Rajiv:*"
    if doc is None:
        return [head + " unavailable"]
    items = doc.get("items", [])
    lines = [head] if items else [head + " None."]
    for row in items[:MAX_DECISIONS]:
        target = (f"PR#{row['pr']}" if row.get("pr") else f"#{row['issue']}" if row.get("issue")
                  else f"{row.get('target_type') or 'row'}:{row.get('target_id') or row['id']}")
        phrase = row.get("title") or row.get("required_action") or row.get("kind") or "Decision needed"
        started = _parse_ts(row.get("created_at")) or _parse_ts(row.get("updated_at"))
        minutes = max(0, int((now - started).total_seconds() // 60)) if started else None
        age = (f"{minutes // 1440}d {minutes % 1440 // 60}h" if minutes is not None and minutes >= 1440
               else _fmt_dur(minutes) if minutes is not None else "unknown")
        route = "held by Rajiv" if row.get("owner") == "rajiv" else "via CTO"
        lines.append(f"• {_compact(target, 60)} — {_compact(phrase, 92)} — age {age} — {route}")
    if len(items) > MAX_DECISIONS:
        lines.append(f"• +{len(items) - MAX_DECISIONS} more")
    if doc.get("stale"):
        lines.append(f"• +{doc['stale']} stale (ledger triage)")
    return lines


# Rajiv DM D0AMF0XE6TS/1792637361.212159, ts 1792638231.158209.
# Record types that mean the agent is mid-work or waiting on its OWN background shell/tool result
# (Rajiv 2026-10-24, C0ALZJHGE49 ts 1792828089.120229: pane showed 8, heartbeat said 4). Such agents
# write nothing for long stretches but stay listed as running in the pane.
WAITING_TYPES = {"attachment", "queue-operation", "api-request", "api-request-blob", "progress", "system"}


def _is_waiting_record(last_record: dict) -> bool:
    kind = last_record.get("type")
    if kind in WAITING_TYPES or kind == "user":
        return True
    if kind == "assistant":
        content = (last_record.get("message") or {}).get("content")
        return isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_use" for c in content)
    return False


def classify_agent(last_record: dict | None, modified_at: float, now: datetime) -> str:
    """Pure transcript classifier, not a process-liveness or TaskStop decision."""
    if not isinstance(last_record, dict) or not last_record.get("type"):
        return "unknown"
    if last_record.get("type") == "assistant" and (last_record.get("message") or {}).get("stop_reason") == "end_turn":
        return "done"
    idle_s = max(0, now.timestamp() - modified_at)
    if idle_s > AGENT_RECENT_S:
        return "expired"
    if idle_s < 3600 or _is_waiting_record(last_record):
        return "active"  # waiting on its own background work still counts as running
    return "inactive"


def _last_agent_record(path: Path) -> dict:
    """Read only the final JSONL record, even when it is larger than a read chunk."""
    with path.open("rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        data = b""
        while position:
            size = min(position, 8192)
            position -= size
            handle.seek(position)
            data = (handle.read(size) + data).rstrip(b"\r\n")
            boundary = data.rfind(b"\n")
            if boundary >= 0:
                return json.loads(data[boundary + 1:])
        return json.loads(data)


def _agent_row(path: Path, now: datetime, modified_at: float) -> dict:
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_text())
    except (OSError, ValueError):
        meta = {}
    description = (meta.get("description") or meta.get("agentType") or path.stem) if isinstance(meta, dict) else path.stem
    return {"description": str(description), "idle_min": int((now.timestamp() - modified_at) // 60)}


def _is_listed_agent(path: Path, include_nested: bool = True) -> bool:
    """The pane lists only DIRECT agents (nested sub-subagents share the dir with spawnDepth > 1) that
    are not yet collected: meta.finished == true means the result was delivered and the pane dropped it."""
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_text())
    except (OSError, ValueError):
        return True
    if not isinstance(meta, dict):
        return True
    depth = meta.get("spawnDepth", 1)
    if isinstance(depth, (int, float)) and depth > 1 and not include_nested:
        return False
    return meta.get("finished") is not True


def pm_process_start(pane: str = "0:0.0") -> float | None:
    """Start time (epoch) of the claude process attached to the PM pane's tty; None when unknown."""
    try:
        tty = subprocess.run(["tmux", "display", "-p", "-t", pane, "#{pane_tty}"],
                             capture_output=True, text=True, errors="replace", timeout=5).stdout.strip()
        if not tty:
            return None
        out = subprocess.run(["ps", "-t", tty.replace("/dev/", ""), "-o", "lstart=,command="],
                             capture_output=True, text=True, errors="replace", timeout=5).stdout
        for row in out.splitlines():
            if "claude" in row.split(maxsplit=5)[-1][:60] and "--model" in row:
                return datetime.strptime(row[:24].strip(), "%a %b %d %H:%M:%S %Y").timestamp()
    except Exception:
        return None
    return None


def _session_started(path: Path) -> float | None:
    """Epoch of a session JSONL's first timestamped record (birthtime fallback)."""
    try:
        with path.open("rb") as handle:
            for _ in range(20):
                line = handle.readline()
                if not line:
                    break
                try:
                    stamp = json.loads(line).get("timestamp")
                except (ValueError, AttributeError):
                    continue
                if isinstance(stamp, str):
                    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        return getattr(path.stat(), "st_birthtime", None)
    except OSError:
        return None


def read_agents(root: Path = PM_PROJECT, now: datetime | None = None, process_start: float | None = None) -> dict | None:
    """Count agents only from the newest top-level PM session transcript.
    A /clear ends the previous session's agents even without finish records.
    Keep the current session's existing running/completed/inactive classification.
    """
    now = now or datetime.now(timezone.utc)
    if not root.is_dir():
        return None
    if process_start is None:
        process_start = pm_process_start()
    if process_start is None:
        return None
    current_session = None
    newest = 0.0
    for session in root.glob("*.jsonl"):
        try:
            modified = session.stat().st_mtime
            if modified > newest:
                newest = modified
                current_session = session
        except OSError:
            continue
    if current_session is None:
        return None
    if now.timestamp() - newest > PM_SESSION_FRESH_S:
        return None  # fresh children cannot revive a dead PM pane
    running, completed, inactive, stale, unreadable = 0, [], [], [], 0
    for path in (root / current_session.stem / "subagents").glob("agent-*.jsonl"):
        try:
            modified_at = path.stat().st_mtime
            age_s = now.timestamp() - modified_at
            if age_s > AGENT_STALE_MAX_S or not _is_listed_agent(path):
                continue
            started = _session_started(path)
            if started is not None and started < process_start:
                continue  # prior claude process / restart
            state = classify_agent(_last_agent_record(path), modified_at, now)
            if state == "expired" or (state == "done" and age_s > AGENT_COMPLETED_S):
                stale.append(_agent_row(path, now, modified_at))  # listed by the pane, quiet or uncollected
                continue
            if state == "unknown":
                unreadable += 1
            elif state == "active":
                running += 1
            elif state == "done":
                if modified_at >= process_start and now.timestamp() - modified_at <= AGENT_COMPLETED_S:
                    completed.append(_agent_row(path, now, modified_at))
            elif state == "inactive":
                inactive.append(_agent_row(path, now, modified_at))
        except FileNotFoundError:
            continue  # transcript retired during collection
        except (OSError, ValueError, TypeError, AttributeError):
            unreadable += 1
    for rows in (completed, inactive, stale):
        rows.sort(key=lambda row: (-row["idle_min"], row["description"]))
    return {"running": running, "completed": completed, "inactive": inactive, "stale": stale, "unreadable": unreadable}


def agents_line(doc: dict | None) -> str:
    if doc is None:
        return "*Agents:* unavailable"
    completed = doc.get("completed", [])
    inactive = doc.get("inactive", [])
    running = doc["running"]
    stale = doc.get("stale", [])
    listed = running + len(completed) + len(inactive) + len(stale)
    # Proxy-era work runs in px-* tmux windows, not these transcripts. "0 listed"
    # used to read as "no agents" (Rajiv C0ALZJHGE49 thread 1794204953.859999).
    line = (f"*Agents:* {listed} listed · {running} running · {len(completed)} completed · "
            f"{len(inactive)} inactive")
    if stale:
        line += f" · {len(stale)} stale (quiet >3h or uncollected, oldest {stale[0]['idle_min'] // 60}h)"
    line += f" — PM stops {len(completed) + len(inactive)} in Step 3c"
    names = [f"{_compact(r['description'], 64)} (completed, last write {r['idle_min']}m ago)" for r in completed]
    names += [f"{_compact(r['description'], 64)} (inactive {r['idle_min']}m)" for r in inactive]
    if names:
        shown = names[:MAX_INACTIVE_AGENTS]
        if len(names) > MAX_INACTIVE_AGENTS:
            shown.append(f"+{len(names) - MAX_INACTIVE_AGENTS} more")
        line += ": " + ", ".join(shown)
    if doc.get("unreadable"):
        line += f" · {doc['unreadable']} unreadable"
    return line


LANGSMITH_RECONCILE = Path.home() / ".claude/scripts/langsmith-axiom-reconcile.py"
LANGSMITH_UNKNOWN = "LangSmith ingest: UNKNOWN (check failed)"


def langsmith_line(rc: int | None, out: str) -> str:
    """Pure strict renderer. Health is never inferred from a missing match: the producer's
    own status token must agree with the exit code, else UNKNOWN. WARN only for measured
    positive ingest errors; UNCOMPARABLE is an explicit non-healthy observation."""
    import re
    first = (out or "").strip().splitlines()[0] if (out or "").strip() else ""
    m = re.match(r"^LangSmith ingest: (OK|HEALTHY|FAILING|UNCOMPARABLE) \((.*)\)\s*$", first)
    if rc not in (0, 1, 2) or not m:
        return LANGSMITH_UNKNOWN
    status, detail = m.group(1), m.group(2)
    t = re.search(r"PROD [\d.]+h traces (\d+) vs calls (\d+)", detail)
    tc = f"traces {t.group(1)} / calls {t.group(2)}" if t else None
    errs = [(a, int(n)) for a, n in re.findall(r"([\w.\-]+/[\w.\-]+) (\d+) errors", detail)]
    k = sum(n for _, n in errs)
    if rc == 1 and status == "FAILING":
        if k > 0:
            return f"*LangSmith ingest (1h):* WARN — {k} ingest errors (statuses {', '.join(f'{a} {n}' for a, n in errs[:4])})"
        return LANGSMITH_UNKNOWN  # query/auth/partial failure without measured errors
    if k > 0 or tc is None or (t.group(1) == "0" and t.group(2) == "0"):
        return LANGSMITH_UNKNOWN  # conflicting or absent observations
    if rc == 2 and status == "UNCOMPARABLE" and "0 observed prod ingest errors" in detail:
        return (f"*LangSmith ingest (1h):* UNVERIFIED (not healthy) — 0 observed errors; coverage partial/"
                f"emitter rollout unverified; counts incomparable ({tc})")
    if rc == 0 and status in ("OK", "HEALTHY") and "0 observed prod ingest errors" in detail:
        return f"*LangSmith ingest (1h):* OK — 0 observed ingest errors ({tc})"
    return LANGSMITH_UNKNOWN


def collect_langsmith(py: str, timeout: int = 60) -> str:
    """Bounded (60s) reconcile call; any failure => UNKNOWN, never raises."""
    try:
        p = subprocess.run([py, str(LANGSMITH_RECONCILE), "--hours", "1"], capture_output=True, text=True, errors="replace", timeout=timeout)
        return langsmith_line(p.returncode, p.stdout)
    except Exception:
        return LANGSMITH_UNKNOWN


# ---------------------------------------------------------------------------
# Spark training line (Rajiv 2026-10-23, C0ALZJHGE49 thread 1792694694.833149):
# ALWAYS present in the hourly post; probes the Spark directly, read-only.
# ---------------------------------------------------------------------------
_SPARK_REMOTE = (
    'nvidia-smi --query-gpu=utilization.gpu,memory.used --format=csv,noheader && '
    'printf "\\n__CONTAINERS__\\n" && docker ps --no-trunc --format "{{.Names}} {{.Status}}|{{.ID}}" && '
    'printf "__PROCESSES__\\n" && ps -eo args= && printf "__END__\\n" && '
    'printf "__IDENTITIES__\\n" && docker ps -q --no-trunc | xargs -r docker inspect -f "{{.Id}}:{{.State.StartedAt}}"'
)


def parse_training_output(stdout: str, expected_container: str | None = None) -> dict | None:
    """GPU activity is telemetry, not proof of trainer liveness."""
    try:
        gpu_text, rest = stdout.split("__CONTAINERS__\n", 1)
        container_text, rest = rest.split("__PROCESSES__\n", 1)
        process_text, tail = rest.split("__END__\n", 1)
        gpu = [float(m.group(1)) for m in re.finditer(r"^\s*([\d.]+)\s*%?\s*,", gpu_text, re.M)]
        identities = []
        if tail.strip():
            if not tail.startswith('__IDENTITIES__\n'):
                return None
            identities = [line for line in tail.splitlines()[1:] if re.fullmatch(r'[0-9a-f]{64}:.+', line)]
        if not gpu or not container_text.strip() or not process_text.strip():
            return None
        containers = [line.split(None, 1)[0] for line in container_text.splitlines()
                      if re.match(r"^\S+\s+Up\b", line)]
        # Match executable trainer argv, never an arbitrary busy container or monitor.
        trainers = [line for line in process_text.splitlines()
                    if re.search(r"(?:^|\s)(?:\S*/)?(?:python[\d.]*|torchrun)\s+(?:-u\s+)?(?:\S*/)?(?:train(?:_[\w-]+)?\.py|-[m]\s+\S*train\S*)", line)]
        owned = expected_container if expected_container in containers else None
        return {"running": bool(owned or trainers), "gpu": max(gpu), 'container_ids': identities,
                "run": owned or ("trainer process" if trainers else "none")}
    except (ValueError, TypeError):
        return None


def spark_probe(timeout: int = 30) -> tuple[dict | None, str]:
    """Return (doc|None, reason). doc is {} when no trainer is running."""
    import re as _re
    try:
        r = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "dgx-spark", _SPARK_REMOTE],
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, f"UNAVAILABLE (timeout {timeout}s)"
    except Exception as exc:
        return None, type(exc).__name__
    if r.returncode != 0:
        return None, f"ssh rc={r.returncode}"
    return parse_training_output(r.stdout), "incomplete probe"



def monitor_up(container: str | None = None) -> bool:
    """Liveness from live processes. The monitor may run as `bash spark-run-monitor.sh ...`
    or as a python process fed the script on stdin (argv lacks the script name), so match
    on its argv shape (--run-name + --container) and, when known, the active container."""
    try:
        r = subprocess.run(["ps", "-ww", "-ax", "-o", "pid=,command="], capture_output=True, text=True, errors="replace", timeout=5)
        own = os.getpid()
        for line in r.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) < 2 or not parts[0].isdigit() or int(parts[0]) == own:
                continue
            c = parts[1]
            if "grep" in c.split(None, 1)[0] or "pgrep" in c:
                continue
            argv = c.split()
            is_monitor = "spark-run-monitor" in c or ("--run-name" in argv and "--container" in argv and "--memory-config" in argv)
            if not is_monitor:
                continue
            if container and "--container" in argv:
                i = argv.index("--container")
                if i + 1 < len(argv) and argv[i + 1] != container:
                    continue
            return True
        return False
    except Exception:
        return False


import datetime as spark_datetime
import tempfile
import time

SPARK_PROGRESS_STATE_DIR = Path.home() / '.claude/state/spark-monitor/progress'


def spark_progress_state_path(run, host, log):
    import hashlib
    key = hashlib.sha256((host + '\0' + log).encode()).hexdigest()[:12]
    return SPARK_PROGRESS_STATE_DIR / (re.sub(r'[^\w.-]', '_', run) + '-' + key + '.json')


def spark_progress_update(run, host, log, step, total, now=None, *, identity):
    now = time.time() if now is None else now
    path = spark_progress_state_path(run, host, log)
    try:
        data = json.loads(path.read_text())
        samples = data['samples']
        old = data['identity']
        if (data['total'] != total or not isinstance(samples, list)
                or old['log_id'] != identity['log_id'] or old['container'] != identity['container']
                or old['size'] > identity['size']):
            samples = []
    except (OSError, ValueError, KeyError, TypeError):
        samples = []
    samples = [[t, s] for t, s in samples if isinstance(t, (int, float)) and isinstance(s, int) and now - 14400 <= t <= now]
    if samples and (step < samples[-1][1] or now < samples[-1][0]):
        samples = []
    samples.append([now, step])
    samples = samples[-256:]
    data = {'run': run, 'host': host, 'log': log, 'total': total, 'identity': identity, 'samples': samples, 'updated': now}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.progress-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return spark_progress_render(data, now)


def spark_progress_render(data, now=None):
    now = time.time() if now is None else now
    samples = data.get('samples') or []
    if not samples:
        return 'ETA n/a | sec/step n/a | steps last hour n/a'
    t, step = samples[-1]
    recent = [(a, b) for a, b in samples[:-1] if 0 < t-a <= 10800 and b < step]
    preferred = [(a, b) for a, b in recent if t-a >= 3600]
    base = (preferred or recent)
    stalled = len(samples) > 1 and samples[-2][1] == step
    sec = (t - base[0][0]) / (step - base[0][1]) if base and not stalled else None
    hour = [(a, b) for a, b in samples[:-1] if 0 < t-a <= 3600]
    if hour:
        elapsed = t - hour[0][0]
        window = 'hour' if elapsed == 3600 else ('%gm' % (elapsed / 60))
        steps = 'steps in last %s: %s' % (window, step - hour[0][1])
    else:
        steps = 'steps in last hour: n/a'
    eta = 'n/a'
    if sec is not None and data.get('total') is not None:
        remaining = max(0, data['total'] - step) * sec
        minutes = int(remaining // 60)
        duration = '%dh%02dm' % (minutes // 60, minutes % 60) if minutes >= 60 else '%dm' % minutes
        date = spark_datetime.datetime.fromtimestamp(t + remaining, spark_datetime.timezone(spark_datetime.timedelta(hours=5, minutes=30))).strftime('%Y-%m-%d %H:%M IST')
        eta = duration + ' (' + date + ')'
    result = 'ETA %s | sec/step %s | %s' % (eta, ('%.1f' % sec) if sec is not None else 'n/a', steps)
    if stalled:
        interval = max(0, int(t - samples[-2][0]))
        result += ' | NO STEP PROGRESS in %ds' % interval
    return result


def spark_progress_latest(max_age=3600, now=None, container_ids=()):
    now = time.time() if now is None else now
    found = []
    for path in SPARK_PROGRESS_STATE_DIR.glob('*.json'):
        try:
            data = json.loads(path.read_text())
            identity = data.get('identity') or {}
            if (identity.get('container', '') in container_ids
                    and data.get('samples') and 0 <= now - data['updated'] <= max_age):
                found.append(data)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not found:
        return None
    data = max(found, key=lambda d: d['updated'])
    return data['run'] + ' · step %s/%s · ' % (data['samples'][-1][1], data['total']) + spark_progress_render(data, now)


def training_line(probe=None, mon_up=None) -> tuple[str, list[str]]:
    """Never omitted. Returns (line, actions)."""
    doc, reason = probe if probe is not None else spark_probe()
    if doc is None:
        return f"*Training:* UNKNOWN ({reason or 'probe failed'})", []
    status = "RUNNING" if doc.get("running") else "NOT RUNNING"
    line = f"*Training:* {status} · GPU {doc.get('gpu', 0):g}% · container {doc.get('run', 'none')}"
    if doc.get("running"):
        try:
            line += " · " + (spark_progress_latest(container_ids=doc.get('container_ids', ())) or "ETA n/a | sec/step n/a | steps last hour n/a")
        except Exception:
            line += " · ETA n/a | sec/step n/a | steps last hour n/a"
    return line, []



REMOTE_BOX_SCRIPT = Path.home() / ".claude/scripts/remote-test-box.sh"


# remote-test-box.sh cmd_list prints the configured target from pool_kind_set.
# The summary's second number is the live member count, not that target
# (`pool: N free / members, queued`). Browser target changed 8 → 5 on 2026-11-09
# (Rajiv C0ALZJHGE49 thread 1794200533.004039, ts 1794201011.607329).
_POOL_HEADER = re.compile(
    r"^== (browser|test) pool \((cx33|cx43), (rtb-tpool|rtb-pool)-NN, target (\d+)\) ==$"
)
_POOL_SHAPE = {"browser": ("cx43", "rtb-pool"), "test": ("cx33", "rtb-tpool")}
_POOL_STATES = {"free", "leased", "releasing", "expired", "broken", "preempting", "rebuilding", "borrowed", "reserved"}


def parse_remote_pools(stdout: str) -> str:
    """Pure parser for `remote-test-box.sh list`. Raises ValueError when unhealthy."""
    pools = {}
    current = None
    for line in stdout.splitlines():
        header = _POOL_HEADER.match(line.strip())
        if header:
            current, typ, prefix, target_s = header.groups()
            target = int(target_s)
            if current in pools or _POOL_SHAPE[current] != (typ, prefix) or not 1 <= target <= 64:
                raise ValueError("unexpected pool header")
            pools[current] = {"rows": [], "summary": None, "target": target}
            continue
        if current is None:
            continue
        row = re.match(r"^(rtb-(?:tpool|pool)-\S+)\s+(\S+(?: \(test\))?)(?:\s|$)", line.strip())
        if row:
            name, state = row.groups()
            if state == "borrowed (test)":
                state = "borrowed"
            if not name.startswith("rtb-tpool-" if current == "test" else "rtb-pool-"):
                raise ValueError("box in wrong pool")
            if state not in _POOL_STATES:
                raise ValueError("unknown box state")
            pools[current]["rows"].append((name, state))
            continue
        summary = re.match(r"^pool:\s*(\d+) free / (\d+),", line.strip())
        if summary:
            pools[current]["summary"] = tuple(map(int, summary.groups()))
    if set(pools) != {"test", "browser"}:
        raise ValueError("missing pool")
    pieces = []
    for name in ("test", "browser"):
        pool = pools[name]
        rows = pool["rows"]
        names = [box for box, _ in rows]
        count = lambda state, rows=rows: sum(s == state for _, s in rows)
        # Summary denominator is live members (cmd_list), not the configured target.
        if pool["summary"] is None or len(names) != len(set(names)) or pool["summary"] != (count("free"), len(rows)):
            raise ValueError(f"invalid {name} pool summary")
        details = [f"{count('leased')} leased", f"{count('releasing')} releasing"]
        if count("preempting"):
            details.append(f"{count('preempting')} preempting")
        if count("rebuilding"):
            details.append(f"{count('rebuilding')} rebuilding")
        if count("reserved"):
            details.append(f"{count('reserved')} reserved")
        if count("borrowed"):
            details.append(f"{count('borrowed')} borrowed")
        for state in ("expired", "broken"):
            affected = [box for box, s in rows if s == state]
            details.append(f"{len(affected)} {state}" + (f": {', '.join(affected)}" if affected else ""))
        pieces.append(f"{name} pool {count('free')} free / {pool['target']} (" + "; ".join(details) + ")")
    return "*Remote boxes:* " + " · ".join(pieces)


def remote_queue_lines(timeout: int = 5) -> str:
    """Existing hourly invocation only; append local sizing snapshots for the 48h rollout."""
    try:
        result = subprocess.run(["bash", str(REMOTE_BOX_SCRIPT), "queue-metrics", "snapshot"],
                                capture_output=True, text=True, errors="replace", timeout=timeout)
        if result.returncode:
            raise ValueError(f"collector rc={result.returncode}")
        records = [json.loads(line.split(" ", 1)[1]) for line in result.stdout.splitlines()
                   if line.startswith("RTB_QUEUE_METRICS ")]
        if len(records) != 2 or {r["pool"] for r in records} != {"pool", "pool-cx33"}:
            raise ValueError("missing/duplicate pool metrics")
        lines = []
        for r in records:
            name = "test" if r["pool"] == "pool-cx33" else "browser"
            states = r["states"]
            waits = []
            for tier, key in (("P0", "3"), ("P1", "2"), ("P2", "1"), ("untagged", "0")):
                sample = r["wait_s"][key]
                p50, p95 = sample["p50"], sample["p95"]
                value = "no samples" if not sample["n"] else f"{p50}/{p95}s"
                waits.append(f"{tier} {value}")
            broken = ""
            if "broken_box_hours" in r:
                broken = f"; broken {r.get('broken_n', 0)} ({r['broken_box_hours']} box-h)"
            lines.append(f"• RTB {name}: {states.get('free', 0)} free / {states.get('leased', 0)} leased / "
                         f"{r['queued']} queued / {r['reserved']} reserved; wait p50/p95: " + "; ".join(waits) + broken)
            for alert in r["alerts"]:
                lines.append(f"  ALERT: {name} ticket {alert['ticket']} waiting {alert['age_s']}s "
                             f"(base {'P' + str(3-alert['base']) if alert['base'] else 'untagged'})")
        return "\n".join(lines)
    except subprocess.TimeoutExpired:
        return f"*RTB queue:* UNAVAILABLE (timeout {timeout}s)"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"*RTB queue:* UNAVAILABLE ({type(exc).__name__})"


def remote_boxes_line(timeout: int = 20) -> str:
    """Collect both pools; malformed or incomplete output is never reported as healthy."""
    try:
        result = subprocess.run(["bash", str(REMOTE_BOX_SCRIPT), "list"], capture_output=True,
                                text=True, errors="replace", timeout=timeout)
        if result.returncode:
            raise ValueError(f"collector rc={result.returncode}")
        return parse_remote_pools(result.stdout) + "\n" + remote_queue_lines(timeout=timeout)
    except subprocess.TimeoutExpired:
        reason = f"UNAVAILABLE (timeout {timeout}s)"
    except (OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    return f"*Remote boxes:* unavailable ({reason})"


# ---------------------------------------------------------------------------
# CI selection (regret-ledger control point, docs/pm/regret-ledger.md 2026-11-18, PR #14018): any PM
# "live" / "saving" claim must cite this line. Source: the newest COMPLETED pull_request runs of
# .github/workflows/ci.yml, ignoring conclusion "skipped" duplicates. CTO REVISE 2026-11-18
# (C0ALZJHGE49 thread 1794296562.075779, ts 1794968959.921749):
#   1. Coverage is bound to ONE run id + run_attempt + head_sha. Jobs come from
#      /actions/runs/{id}/attempts/{n}/jobs and every unit-tests job must carry exactly that run id,
#      attempt and head. The expected shard set is the unit-tests matrix of the workflow at that head,
#      cross-checked with the "of" of the shards' own executed-unit receipt. Expected vs ok vs
#      cancelled vs skipped vs missing vs unreadable shards are counted. No expected set, attempt or head
#      means "coverage UNKNOWN", never a guess.
#   2. No borrowed baseline. Counts come only from the shard's own "functional selection report" row
#      (workflow step "Report functional selection": effective mode, FULL reason, selected/configured
#      inventory, executed files from that shard's own Vitest JSON report). The human "Test Files" summary
#      is never read (shard 1 prints a second, NYSD, summary). A missing or mismatched row makes the shard
#      unreadable; a selected count is shown only when the run's own rows supply it.
#   3. Compaction keeps a per-run PARTIAL / coverage-UNKNOWN marker: reasons, then branch names, then the
#      detail go first; only COMPLETE entries are ever omitted ("+N omitted").
# Read-only GETs under one wall-clock deadline. Fail-open: any list/read error renders
# "unavailable (<reason>)" or a per-run marker, never an empty or "none" line, and the result is never
# served from a last-good cache (see parallel_collect).
# ---------------------------------------------------------------------------
CI_SELECTION_REPO = "Scribie/heydonna-app"
CI_SELECTION_RUNS = 3
# Rajiv C0ALZJHGE49 ts 1795323839.696369 / PM brief 2026-11-22: ci.yml fires on every `labeled` event but only the
# `ci-head:<sha>` label admits a run. A run triggered by any other label is a noop: classify-change-scope still runs, but every
# lane (unit-tests, typescript, ...) is skipped on the label mismatch and so is the `test` job's "Require all CI phases" step.
# Those used to be quoted as "PARTIAL 0/5 shards", which read as a CI problem. Only admitted runs are shown as shard
# coverage; noop runs are counted as "noop (not admitted)", never as shards. Verified on 12 live runs 2026-11-22: the gate
# step was skipped on all 9 noop runs and success/failure on all 3 admitted ones.
CI_SELECTION_SCAN = 100  # completed pull_request runs listed to find CI_SELECTION_RUNS admitted ones
CI_SELECTION_CANDIDATES = 30  # non-skipped runs whose jobs are read, newest first, while looking for admitted ones
CI_GATE_JOB = "test"
CI_GATE_STEP = "Require all CI phases"
CI_SELECTION_MAX_CHARS = 299  # the whole line stays under 300 chars
CI_LOG_WINDOW = 256 * 1024
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
CI_MAX_SHARDS = 64
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SELECTION_ROW = re.compile(r"functional selection report (\{[^\n]*\})")
_SHARD_RECEIPT = re.compile(r'\{"head":"[0-9a-f]{40}","shard":(\d+),"of":(\d+),')
_UNIT_SHARD_JOB = re.compile(r"^unit-tests \((\d+)\)$")
_CONTENT_RANGE = re.compile(r"(?im)^content-range:\s*bytes\s+\d+-\d+/(\d+)\s*$")
_SHA = re.compile(r"[0-9a-f]{40}")
# (branch width, keep reasons, keep detail): tried in order until the line fits.
CI_COMPACTION = ((24, True, True), (24, False, True), (12, False, True), (0, False, True), (0, False, False))


class CiSelectionError(Exception):
    """A CI selection read failed; str(exc) is the reason shown after "unavailable"."""


def split_http(raw: str) -> tuple[int, str, str]:
    """Split "gh api -i" output into (status, header block, body)."""
    head, sep, body = raw.replace("\r\n", "\n").partition("\n\n")
    first = head.split("\n", 1)[0].split()
    if not sep or len(first) < 2 or not first[1].isdigit():
        raise CiSelectionError("malformed log response")
    return int(first[1]), head, body


def ci_log_tail(job_id: int, gh, window: int = CI_LOG_WINDOW) -> str:
    """Tail window of one job log. A one-byte ranged read reports the total size first."""
    def read(span: str) -> tuple[int, str, str]:
        return split_http(gh(["api", "-i", "-H", f"Range: bytes={span}",
                              f"repos/{CI_SELECTION_REPO}/actions/jobs/{job_id}/logs"]))
    status, headers, first = read("0-0")
    if status == 200:  # Range ignored: the body is the whole log
        return first
    total = _CONTENT_RANGE.search(headers)
    if status != 206 or not total or int(total.group(1)) <= 0:
        raise CiSelectionError(f"log http {status}")
    size = int(total.group(1))
    return read(f"{max(0, size - window)}-{size - 1}")[2]


def parse_selection_row(text: str) -> dict | None:
    """The shard's own "functional selection report {...}" row (scripts/ci/functional_selection_receipts.py
    selection-report), or None when the window has none. Two different rows are ambiguous, never merged."""
    rows = {found.group(1).strip() for found in _SELECTION_ROW.finditer(_ANSI.sub("", text))}
    if not rows:
        return None
    if len(rows) > 1:
        raise CiSelectionError("ambiguous selection rows")
    try:
        row = json.loads(rows.pop())
    except ValueError:
        raise CiSelectionError("invalid selection row") from None
    if not isinstance(row, dict) or row.get("effective_mode") not in ("full", "selected") \
            or not str(row.get("shard", "")).isdigit():
        raise CiSelectionError("invalid selection row")

    def count(value):
        return value if type(value) is int and value >= 0 else None  # "UNKNOWN" and null stay unknown
    reason = row.get("full_reason")
    return {"shard": int(row["shard"]), "mode": row["effective_mode"],
            "reason": reason if isinstance(reason, str) else None,
            "files": count(row.get("executed_files")), "tests": count(row.get("executed_tests")),
            "selected": count(row.get("selected_inventory_count")),
            "configured": count(row.get("configured_inventory_count"))}


def parse_shard_receipt(text: str) -> tuple[int, int] | None:
    """(shard, of) from the shard's executed-unit receipt line, or None when the window lacks it."""
    found = {(int(a), int(b)) for a, b in _SHARD_RECEIPT.findall(_ANSI.sub("", text))}
    if len(found) > 1:
        raise CiSelectionError("ambiguous shard receipts")
    receipt = next(iter(found), None)
    if receipt and not 1 <= receipt[1] <= CI_MAX_SHARDS:
        raise CiSelectionError("invalid shard receipt")
    return receipt


def ci_unit_shard(job_id: int, shard: int, gh) -> dict:
    """One shard's bound evidence: its selection row plus the "of" of its receipt (None when not in the window)."""
    tail = ci_log_tail(job_id, gh)
    row = parse_selection_row(tail)
    if row is None:
        raise CiSelectionError("selection row missing")
    if row["shard"] != shard:
        raise CiSelectionError("selection row names another shard")
    receipt = parse_shard_receipt(tail)
    if receipt and receipt[0] != shard:
        raise CiSelectionError("shard receipt names another shard")
    row["of"] = receipt[1] if receipt else None
    return row


def parse_unit_matrix(text: str) -> set[int] | None:
    """The unit-tests job's matrix shard set from a ci.yml text, or None when it cannot be established."""
    block = re.search(r"(?ms)^  unit-tests:[ \t]*\n(.*?)(?=^  [A-Za-z0-9_-]+:[ \t]*\n|\Z)", text)
    found = re.findall(r"(?m)^[ \t]+shard:[ \t]*\[([0-9, \t]+)\][ \t]*$", block.group(1)) if block else []
    if len(found) != 1:
        return None
    shards = {int(n) for n in re.findall(r"\d+", found[0])}
    return shards if shards and all(1 <= n <= CI_MAX_SHARDS for n in shards) else None


def ci_expected_shards(matrix: set[int] | None, receipts_of: set[int]) -> tuple[set[int] | None, str]:
    """(expected shard set, why-not). The matrix and the receipts' "of" must agree when both exist."""
    if len(receipts_of) > 1:
        return None, "shard receipts disagree"
    declared = set(range(1, next(iter(receipts_of)) + 1)) if receipts_of else None
    if matrix and declared and matrix != declared:
        return None, "matrix and receipt shard sets differ"
    expected = matrix or declared
    return (expected, "") if expected else (None, "expected shards unknown")


def ci_job_is_bound(job: dict, entry: dict) -> bool:
    return (type(job.get("id")) is int and job["id"] > 0 and str(job.get("run_id")) == str(entry["id"])
            and str(job.get("run_attempt")) == str(entry["attempt"]) and job.get("head_sha") == entry["head"])


def ci_is_noop(entry: dict, jobs: list) -> bool:
    """Only positive evidence of a successful verifier-only attempt may hide a run."""
    if entry.get("conclusion") != "success":
        return False
    by_name = {}
    for job in jobs:  # attempt_jobs() has already checked the page is complete
        if not isinstance(job, dict) or not ci_job_is_bound(job, entry) or job.get("status") != "completed":
            return False
        name = job.get("name")
        if not isinstance(name, str) or not name or name in by_name:
            return False
        by_name[name] = job
    verifiers = {CI_GATE_JOB, "classify-change-scope"}
    # A missing matrix is not evidence of a skip. GitHub emits an unexpanded
    # unit-tests record for this shape; all other non-verifier jobs must agree.
    if not (verifiers | {"unit-tests"}) <= by_name.keys():
        return False
    if any(job.get("conclusion") != ("success" if name in verifiers else "skipped") for name, job in by_name.items()):
        return False
    steps = by_name[CI_GATE_JOB].get("steps")
    gate = [s for s in steps if isinstance(s, dict) and s.get("name") == CI_GATE_STEP] if isinstance(steps, list) else []
    return len(gate) == 1 and gate[0].get("status") == "completed" and gate[0].get("conclusion") == "skipped"


def ci_classify_jobs(entry: dict, jobs: list) -> list[tuple[int, int, bool]]:
    """Fill entry["shards"] / entry["group_skipped"] from ONE attempt's jobs.

    Returns the (shard, job id, failed) logs still to read. Raises CiSelectionError when a verifier
    or unit-tests job is not bound to this attempt, so foreign records never count as coverage.
    """
    if ci_is_noop(entry, jobs):
        entry["noop"] = True
        return []
    by_shard: dict[int, list[dict]] = {}
    for job in jobs:
        if not isinstance(job, dict):
            raise CiSelectionError("invalid jobs page")
        name = str(job.get("name"))
        match = _UNIT_SHARD_JOB.match(name)
        if not match and name not in {"unit-tests", CI_GATE_JOB, "classify-change-scope"}:
            continue
        if not ci_job_is_bound(job, entry):
            raise CiSelectionError("job is not of this run attempt and head")
        if name in {CI_GATE_JOB, "classify-change-scope"}:
            continue
        if match:
            by_shard.setdefault(int(match.group(1)), []).append(job)
        elif job.get("status") == "completed" and job.get("conclusion") == "skipped":
            entry["group_skipped"] = True  # GitHub records a skipped matrix job as ONE unexpanded record
        else:
            raise CiSelectionError("unexpected unit-tests record")
    if entry.get("group_skipped") and by_shard:
        raise CiSelectionError("unit-tests records disagree")
    to_read = []
    for shard, found in sorted(by_shard.items()):
        job = found[0]
        if len(found) > 1 or job.get("status") != "completed":
            entry["shards"][shard] = {"state": "unreadable"}
        elif job.get("conclusion") == "cancelled":
            entry["shards"][shard] = {"state": "cancelled"}
        elif job.get("conclusion") == "skipped":
            entry["shards"][shard] = {"state": "skipped"}
        elif job.get("conclusion") in ("success", "failure"):
            failed = job["conclusion"] == "failure"
            entry["shards"][shard] = {"state": "unreadable", "failed": failed}  # log not read yet
            to_read.append((shard, job["id"], failed))
        else:
            entry["shards"][shard] = {"state": "unreadable"}
    return to_read


def ci_coverage(run: dict) -> dict:
    """Pure: one run attempt's coverage from its collected evidence.

    status is COMPLETE (every expected shard has its own row), PARTIAL (some are cancelled, skipped, missing or
    unreadable) or UNKNOWN (the attempt/head binding failed, or no expected shard set can be established).
    Counts are never compared with, or completed from, another run.
    """
    ident = {key: run.get(key) for key in ("id", "attempt", "head", "branch")}
    if run.get("error"):
        return {**ident, "status": "UNKNOWN", "reason": str(run["error"])}
    shards = run.get("shards", {})
    receipts = {s["row"]["of"] for s in shards.values() if s.get("row") and s["row"].get("of") is not None}
    expected, why = ci_expected_shards(run.get("matrix"), receipts)
    if expected is None:
        return {**ident, "status": "UNKNOWN", "reason": why}
    if not set(shards) <= expected:
        return {**ident, "status": "UNKNOWN", "reason": "shard job outside the expected set"}
    states = [s["state"] for s in shards.values()]
    rows = [s["row"] for s in shards.values() if s["state"] == "ok"]
    grouped = bool(run.get("group_skipped"))
    cov = {**ident, "expected": len(expected), "ok": len(rows),
           "failed": sum(1 for s in shards.values() if s.get("failed")),
           "cancelled": states.count("cancelled"),
           "skipped": len(expected) if grouped else states.count("skipped"),
           "missing": 0 if grouped else len(expected - set(shards)),
           "unreadable": states.count("unreadable")}
    cov["status"] = "COMPLETE" if cov["ok"] == cov["expected"] else "PARTIAL"
    cov["files"] = sum(r["files"] for r in rows) if rows and all(r["files"] is not None for r in rows) else None
    groups: dict[tuple[str, str], int] = {}
    for r in rows:
        key = (r["mode"], _ci_clean(r["reason"] or "UNKNOWN")[:40] if r["mode"] == "full" else "")
        groups[key] = groups.get(key, 0) + 1
    cov["groups"] = sorted(((mode, reason, n) for (mode, reason), n in groups.items()),
                           key=lambda g: (-g[2], g[0], g[1]))
    pairs = {(r["selected"], r["configured"]) for r in rows if r["mode"] == "selected"}
    only = next(iter(pairs)) if len(pairs) == 1 else None
    cov["selected"] = only if only and None not in only else ("UNKNOWN" if pairs else None)
    return cov


def _ci_clean(text: str) -> str:
    """Branch names and log text are not trusted: nothing Slack could render as a mention or link."""
    return re.sub(r"[^A-Za-z0-9._/#=+-]", "?", str(text))


def _ci_short(branch: str, width: int) -> str:
    branch = _ci_clean(branch)
    if width <= 0:
        return ""
    return branch if len(branch) <= width else branch[:max(1, width - 1)] + "…"


def _ci_notes(cov: dict) -> str:
    parts = [f"{cov[key]} {key}" for key in ("failed", "cancelled", "skipped", "missing", "unreadable") if cov.get(key)]
    return f" ({', '.join(parts)})" if parts else ""


def _ci_modes(cov: dict, reasons: bool) -> str:
    """Mode groups. Mixed modes are listed side by side and flagged, never folded into one mode."""
    groups = cov["groups"]
    if not reasons:
        by_mode: dict[str, int] = {}
        for mode, _, n in groups:
            by_mode[mode] = by_mode.get(mode, 0) + n
        groups = [(mode, "", n) for mode, n in sorted(by_mode.items(), key=lambda kv: (-kv[1], kv[0]))]
    text = ", ".join(f"{mode}{':' + reason if reasons and reason else ''} ×{n}" for mode, reason, n in groups)
    return ("mixed " if len({mode for mode, _, _ in cov["groups"]}) > 1 else "") + text if text else ""


def _ci_segment(cov: dict, width: int, reasons: bool, detail: bool, head: bool = True) -> str:
    """<run>#<attempt>/<head8> [branch]: coverage. A PARTIAL or UNKNOWN marker is part of every level."""
    ident = f"{cov.get('id') or '?'}#{cov.get('attempt') or '?'}"
    if head and cov.get("head"):
        ident += "/" + str(cov["head"])[:8]
    branch = _ci_short(cov.get("branch") or "", width)
    name = f"{ident} {branch}" if branch else ident
    if cov["status"] == "UNKNOWN":
        why = f" ({_ci_clean(cov['reason'])[:40]})" if reasons and detail else ""
        return f"{name}: coverage UNKNOWN{why}"
    body = ("PARTIAL " if cov["status"] == "PARTIAL" else "") + f"{cov['ok']}/{cov['expected']} shards"
    if not detail:
        return f"{name}: {body}" + (f" ({cov['failed']} failed)" if cov.get("failed") else "")
    body += _ci_notes(cov)
    if cov["ok"]:
        if cov["files"] is None:
            body += " files UNKNOWN"
        else:
            body += f" ran {cov['files']} files" + (" in them" if cov["status"] == "PARTIAL" else "")
    modes = _ci_modes(cov, reasons)
    if modes:
        body += "; " + modes
    if isinstance(cov["selected"], tuple):
        body += f"; selected {cov['selected'][0]} of {cov['selected'][1]} files"
    elif cov["selected"] == "UNKNOWN":
        body += "; selected counts UNKNOWN"
    return f"{name}: {body}"


def render_ci_selection(runs: list[dict]) -> str:
    """One "*CI selection:*" line, under 300 chars. Pure: runs are the evidence dicts ci_selection_line() collects.

    Compaction order: verbose reasons, then branch names, then the per-run detail go first. A PARTIAL or
    coverage-UNKNOWN marker is never dropped; only COMPLETE entries can be omitted ("+N omitted").
    """
    prefix = "*CI selection:* "
    if not runs:
        return f"{prefix}unavailable (no completed non-skipped pull_request runs)"
    # A noop run (label was not ci-head:<sha>, so the run was never admitted) is no coverage evidence at all: it is counted
    # in its own segment and never quoted as shards.
    noop = sum(1 for run in runs if run.get("noop"))
    runs = [run for run in runs if not run.get("noop")]
    tail = [f"noop (not admitted) ×{noop}"] if noop else []
    if not runs:
        return f"{prefix}no admitted ci-head run found; {tail[0]}"
    covs = [ci_coverage(run) for run in runs]
    for width, reasons, detail in CI_COMPACTION:
        line = prefix + " | ".join([*(_ci_segment(cov, width, reasons, detail) for cov in covs), *tail])
        if len(line) <= CI_SELECTION_MAX_CHARS:
            return line
    kept = [cov for cov in covs if cov["status"] != "COMPLETE" or cov.get("failed")]
    omitted = len(covs) - len(kept)
    for head in (True, False):
        parts = [_ci_segment(cov, 0, False, False, head) for cov in kept]
        if omitted:
            parts.append(f"+{omitted} omitted")
        line = prefix + " | ".join([*parts, *tail])
        if len(line) <= CI_SELECTION_MAX_CHARS:
            return line
    return line[:CI_SELECTION_MAX_CHARS - 1] + "…"


def ci_selection_line(run=subprocess.run, timeout: int = COLLECTOR_TIMEOUTS["ci-selection"]) -> str:
    """Collect and render the CI selection line. Never raises; every failure is "unavailable (<reason>)" or a per-run marker."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
    deadline = monotonic() + timeout

    def gh(args: list[str]) -> str:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise CiSelectionError(f"timeout {timeout}s")
        try:
            proc = run(["gh", *args], capture_output=True, text=True, errors="replace", timeout=min(25, remaining))
        except subprocess.TimeoutExpired:
            raise CiSelectionError(f"timeout {timeout}s") from None
        except OSError as exc:
            raise CiSelectionError(type(exc).__name__) from None
        if proc.returncode:
            raise CiSelectionError(f"gh rc={proc.returncode}")
        return proc.stdout

    def attempt_jobs(entry: dict) -> list:
        doc = json.loads(gh(["api", f"repos/{CI_SELECTION_REPO}/actions/runs/{entry['id']}/attempts/{entry['attempt']}/jobs?per_page=100"]))
        jobs, total = doc["jobs"], doc["total_count"]
        if type(total) is not int or not isinstance(jobs, list) or len(jobs) != total:
            raise CiSelectionError("incomplete jobs page")
        return jobs

    def workflow_matrix(head: str) -> set[int] | None:
        try:
            return parse_unit_matrix(gh(["api", "-H", "Accept: application/vnd.github.raw",
                                         f"repos/{CI_SELECTION_REPO}/contents/{CI_WORKFLOW_PATH}?ref={head}"]))
        except CiSelectionError:
            return None  # the shards' receipts may still establish the expected set

    def wait(future):
        try:
            return future.result(timeout=max(0.1, deadline - monotonic() + 2))
        except CiSelectionError:
            raise
        except FutureTimeout:
            raise CiSelectionError(f"timeout {timeout}s") from None
        except (ValueError, KeyError, TypeError):
            raise CiSelectionError("invalid GitHub response") from None

    pool = ThreadPoolExecutor(max_workers=16)
    try:
        listing = json.loads(gh(["run", "list", "--repo", CI_SELECTION_REPO, "--workflow", "ci.yml",
                                 "--event", "pull_request", "--status", "completed",
                                 "--limit", str(CI_SELECTION_SCAN), "--json", "databaseId,headBranch,headSha,attempt,conclusion"]))
        candidates = [r for r in listing if r.get("conclusion") != "skipped"][:CI_SELECTION_CANDIDATES]
        if not candidates:
            raise CiSelectionError(f"no completed non-skipped pull_request runs in the last {CI_SELECTION_SCAN}")
        entries = []
        for r in candidates:
            entry = {"id": int(r["databaseId"]), "branch": str(r.get("headBranch") or "?"),
                     "head": r.get("headSha"), "attempt": r.get("attempt"), "conclusion": r.get("conclusion"), "shards": {}}
            if not (isinstance(entry["head"], str) and _SHA.fullmatch(entry["head"])
                    and type(entry["attempt"]) is int and entry["attempt"] > 0):
                entry["error"] = "run attempt or head unknown"
            entries.append(entry)
        # A proven verifier-only noop does not use one of the CI_SELECTION_RUNS slots; read the next candidate instead.
        runs, pending, admitted, cursor = [], [], 0, 0
        while admitted < CI_SELECTION_RUNS and cursor < len(entries):
            wave = entries[cursor:cursor + CI_SELECTION_RUNS - admitted]
            cursor += len(wave)
            first = [(e, None if e.get("error") else pool.submit(attempt_jobs, e)) for e in wave]
            for entry, jobs_future in first:
                to_read = None
                if jobs_future is not None:
                    try:
                        to_read = ci_classify_jobs(entry, wait(jobs_future))
                    except CiSelectionError as exc:
                        entry["error"] = str(exc)
                runs.append(entry)
                if entry.get("noop"):
                    continue
                admitted += 1
                if to_read is not None:
                    pending.append((entry, pool.submit(workflow_matrix, entry["head"]),
                                    [(n, failed, pool.submit(ci_unit_shard, job_id, n, gh)) for n, job_id, failed in to_read]))
        for entry, matrix_future, reads in pending:
            try:
                entry["matrix"] = wait(matrix_future)
            except CiSelectionError:
                entry["matrix"] = None
            for n, failed, future in reads:
                try:
                    entry["shards"][n] = {"state": "ok", "failed": failed, "row": wait(future)}
                except CiSelectionError:
                    entry["shards"][n] = {"state": "unreadable", "failed": failed}
        return render_ci_selection(runs)
    except CiSelectionError as exc:
        return f"*CI selection:* unavailable ({exc})"
    except (ValueError, KeyError, TypeError):
        return "*CI selection:* unavailable (invalid GitHub response)"
    except Exception as exc:  # fail-open backstop: the hourly must still post
        return f"*CI selection:* unavailable ({type(exc).__name__})"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def parse_mac_list(text: str) -> str:
    match = re.search(r'^boxes:\s*(\d+)/(\d+)\s*$', text, re.MULTILINE)
    if not match or int(match[1]) > int(match[2]) or int(match[2]) != 3:
        raise ValueError('invalid list')
    return f'containers {match[1]}/{match[2]}'


def parse_mac_receipts(text: str, now: datetime) -> str:
    counts = {'mac': 0, 'hetzner': 0, 'fallback': 0}
    for line in text.splitlines():
        fields = line.split('\t')
        if len(fields) != 7:
            raise ValueError('invalid TSV')
        timestamp, provider, requested, _, _, fallback, outcome = fields
        when = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        if when.tzinfo is None:
            raise ValueError('missing timezone')
        if now - timedelta(hours=1) <= when <= now and outcome == 'acquired':
            if provider not in ('mac', 'hetzner'):
                raise ValueError('unknown provider')
            counts[provider] += 1
            if fallback and fallback not in ('-', 'none'):
                counts['fallback'] += 1
    return f"provider log 60m acquired mac {counts['mac']}, hetzner {counts['hetzner']}, fallback {counts['fallback']}"


def parse_mac_load(text: str) -> str:
    load = re.search(r'load averages?:\s*([\d.]+)[, ]+([\d.]+)[, ]+([\d.]+)', text)
    cpu = re.search(r'CPU usage:\s*([\d.]+)% user,\s*([\d.]+)% sys,\s*([\d.]+)% idle', text)
    if not load or not cpu:
        raise ValueError('invalid top/uptime')
    return f'load {load[1]}/{load[2]}/{load[3]}, CPU idle {cpu[3]}%'


def mac_box_stats() -> dict:
    """Three independently cached, read-only probes; never treat missing data as zero."""
    cache = HOURLY_CACHE / 'mac-box-v2'
    now = time.time()
    py = sys.executable
    sources = (
        ('list', ['bash', str(REMOTE_BOX_SCRIPT), 'list', '--provider', 'mac'], parse_mac_list),
        ('provider-log', [py, '-I', '-c', 'import pathlib,sys; sys.stdout.write(pathlib.Path(sys.argv[1]).read_text())',
                          str(Path.home() / '.claude/logs/rtb-provider.log')],
         lambda text: parse_mac_receipts(text, datetime.now(timezone.utc))),
        ('top/uptime', ['ssh', '-i', str(Path.home() / '.ssh/id_ed25519_mac_runner'),
                        '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8',
                        'runner@192.168.68.108', 'uptime; top -l 1 -n 0'], parse_mac_load),
    )
    parts = []
    for name, command, parse in sources:
        path = cache / (name.replace('/', '-') + '.json')
        try:
            cached = json.loads(path.read_text())
            if 0 <= now - cached['at'] < 60 and isinstance(cached['value'], str):
                parts.append(cached['value'] + ' (cached)')
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            result = subprocess.run(command, capture_output=True, text=True, errors='replace', timeout=10)
            if result.returncode:
                parts.append(f'{name} UNAVAILABLE (rc={result.returncode})')
                continue
            value = parse(result.stdout)
            parts.append(value)
            try:
                store_observation(path, value, time.time())
            except OSError:
                pass
        except subprocess.TimeoutExpired:
            parts.append(f'{name} UNAVAILABLE (rc=timeout, 10s)')
        except OSError:
            parts.append(f'{name} UNAVAILABLE (rc=unavailable, launch failed)')
        except (ValueError, TypeError, OverflowError):
            parts.append(f'{name} UNKNOWN (rc=0, invalid output)')
    return {'line': '• Mac test box: ' + ' · '.join(parts)}


def _elapsed_minutes(value: str) -> int:
    days, sep, rest = value.partition('-')
    if not sep:
        rest, days = days, '0'
    parts = [int(x) for x in rest.split(':')]
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return int(days) * 1440 + seconds // 60


def proxy_snapshot(tmux_text: str, ps_text: str, now: datetime, completions: list[dict]) -> dict:
    """Read-only best-effort view; never inspect environment or runner files."""
    processes = {}
    ps_lines = ps_text.splitlines()
    truncated = len(ps_lines) > 2000
    for line in islice(ps_lines, 2000):
        match = re.match(r'^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$', line)
        if match:
            pid, ppid, age, command = match.groups()
            processes[int(pid)] = (int(ppid), age, command)
    windows = []
    for line in tmux_text.splitlines():
        parts = line.split('\t')
        if len(parts) != 4:
            continue
        session, name, pid, dead = parts
        if not ((session == '0' and name.startswith('px-')) or session == 'proxies'):
            continue
        try:
            windows.append((session, name, int(pid), dead == '1'))
        except ValueError:
            continue

    def descendants(root):
        found = {root}
        while True:
            more = {pid for pid, (parent, _, _) in processes.items() if parent in found}
            if more <= found:
                return found
            found |= more

    rows, used = [], set()
    for session, window, root, dead in windows + [('', '', 0, False)]:
        family = descendants(root) if root else set(processes) - used
        claudes = []
        for pid in family:
            if pid not in processes:
                continue
            _, age, command = processes[pid]
            if not re.search(r'(?:^|/)claude\s', command) or not re.search(r'(?:^|\s)-p(?:\s|$)', command):
                continue
            name = re.search(r'(?:^|\s)--name(?:=|\s+)(proxy-[\w.-]+)', command)
            if name:
                claudes.append((pid, age, command, name.group(1)))
        if window and not claudes:
            rows.append({'name': f'{session}:{window}', 'state': 'dead window' if dead else 'left-over window'})
        for pid, age, command, name in claudes:
            if pid in used:
                continue
            used.add(pid)
            model = re.search(r'(?:^|\s)--model(?:=|\s+)([^\s]+)', command)
            turns = re.search(r'(?:^|\s)--max-turns(?:=|\s+)(\d+)', command)
            age_min = _elapsed_minutes(age)
            output = None
            agent = 'unknown'
            out = None
            parent = processes[pid][0]
            for other, (ppid, _, cmd) in processes.items():
                if ppid != parent or 'proxy-agent-stream.py ' not in cmd:
                    continue
                try:
                    argv = shlex.split(cmd)
                    index = next(i for i, v in enumerate(argv) if v.endswith('/proxy-agent-stream.py'))
                    out = Path(argv[index + 1])
                    live = Path(argv[index + 2])
                    output = next((p for p in (live, out.with_suffix('.log'), out) if p.is_file()), None)
                except (ValueError, IndexError, StopIteration):
                    pass
                break
            if out is not None:
                for _, (_, _, cmd) in processes.items():
                    try:
                        argv = shlex.split(cmd)
                        index = next(i for i, v in enumerate(argv) if v.endswith('/proxy-agent.sh'))
                        if '--out' in argv and Path(argv[argv.index('--out') + 1]) == out:
                            agent = argv[index + 1]
                            break
                    except (ValueError, IndexError, StopIteration):
                        continue
            idle = None
            if output:
                try:
                    idle = max(0, int((now.timestamp() - output.stat().st_mtime) // 60))
                except OSError:
                    pass
            # Conservative budget estimate: two minutes per max-turn, stale after twice that.
            stale = (idle is not None and idle >= 20) or (turns is not None and age_min > 4 * int(turns.group(1)))
            rows.append({'name': name, 'agent': agent, 'model': model.group(1) if model else 'unknown',
                         'age': age_min, 'idle': idle, 'state': 'STALE' if stale else 'running'})
    return {'rows': rows, 'completions': completions, 'truncated': truncated}


# One list-windows call. A single batched ps fills model and process age; there is
# no per-pane ps. Last-activity age comes from tmux window_activity. A failed read
# reuses the last good snapshot for up to 10 minutes, labelled stale.
PROXY_CACHE = Path.home() / ".cache" / "pm-heartbeat" / "proxies-last-good.json"
PROXY_CACHE_MAX_S = 600
PROXY_STALE_ACTIVITY_MIN = 20
PROXY_ROW_CAP = 24
_PROXY_TMUX_FMT = "#{session_name}\t#{window_name}\t#{window_activity}\t#{pane_dead}\t#{pane_pid}\t#{pane_start_command}"


def _proxy_runner_metadata(start: str, now: datetime, exited: bool) -> dict:
    """Read only launcher arguments, never expose its secret-bearing exports."""
    try:
        argv = shlex.split(start)
        if len(argv) == 1:
            argv = shlex.split(argv[0])
        if len(argv) != 2 or Path(argv[0]).name != 'bash':
            return {}
        runner = Path(argv[1])
        if runner.name != 'run.sh' or not runner.parent.name.startswith('proxy-agent-job.'):
            return {}
        text = runner.read_text()
        model = re.search(r'(?:^|\s)--model\s+([^\s]+)', text)
        peer = re.search(r'(?:^|\s)--name\s+([^\s]+)', text)
        pipeline = re.search(r'<\s+(\S+)\s+2>\s+\S+\s+\|\s+python3\s+-I\s+-u\s+\S*proxy-agent-stream\.py\s+(\S+)\s+(\S+)', text)
        result = {'model': model.group(1)} if model else {}
        if peer:
            result['launch_peer'] = shlex.split(peer.group(1))[0]
        # Identity fence only, never a source for work/stage elapsed time.
        born = getattr(runner.parent.stat(), 'st_birthtime', None)
        if born is not None and 0 < born <= now.timestamp():
            result['launch_birth'] = born
        if not pipeline:
            return result
        brief, out, jsonl = (Path(shlex.split(value)[0]) for value in pipeline.groups())
        try:
            with brief.open('rb') as handle:
                raw = handle.read(200001)
            if len(raw) > 200000:
                return result  # No partial-content digest may certify a receipt.
            result['brief_sha256'] = hashlib.sha256(raw).hexdigest()
            content = raw.decode('utf-8', 'replace')
            refs = [f'{kind.lower()}:{number}' for kind, number in re.findall(r'(?im)^\s*(PR|ISSUE):\s*#?(\d+)\s*$', content)]
            if refs:
                result['brief_refs'] = list(dict.fromkeys(refs))
        except (OSError, UnicodeError):
            pass
        try:
            mtime = jsonl.stat().st_mtime
            if math.isfinite(mtime) and 0 <= mtime <= now.timestamp():
                result['output_age'] = int((now.timestamp() - mtime) // 60)
        except (OSError, TypeError, ValueError, OverflowError):
            pass
        if exited:
            try:
                lines = out.read_text()[-200000:].splitlines()
                line = next((line.strip() for line in reversed(lines) if re.match(r'^RESULT\b', line.strip(), re.I)), None)
                if line:
                    result['result_available'] = True
            except (OSError, UnicodeError):
                pass
        return result
    except (OSError, UnicodeError, ValueError, IndexError):
        return {}


PROXY_LOG_ROOT = Path('/tmp/proxy-agent')


def _bound_proxy_stream(pid: int, processes: dict) -> Path | None:
    streams = []
    for parent, _, command in processes.values():
        if parent != pid:
            continue
        try:
            argv = shlex.split(command)
            index = next(i for i, arg in enumerate(argv) if arg.endswith('/proxy-agent-stream.py'))
            path = Path(argv[index + 2])
            if path.resolve().parent == PROXY_LOG_ROOT.resolve() and path.suffix == '.jsonl':
                streams.append(path)
        except (ValueError, IndexError, StopIteration, OSError):
            continue
    return streams[0] if len(streams) == 1 else None


def _proxy_display_metadata(name: str, start: str, pid: int, processes: dict, now: datetime) -> dict:
    name = name.removeprefix('px-') if name.startswith('px-px-') else name
    result = {}
    stream = _bound_proxy_stream(pid, processes)
    if stream:
        match = re.fullmatch(r'.+-' + re.escape(name) + r'-\d+-(\d{8}T\d{6}Z)\.jsonl', stream.name)
        if match:
            try:
                started = datetime.strptime(match.group(1), '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
                seconds = (now - started).total_seconds()
                if seconds >= 0:
                    result['runtime_minutes'] = int(seconds // 60)
            except ValueError:
                pass
    try:
        argv = shlex.split(start)
        if len(argv) == 1:
            argv = shlex.split(argv[0])
        runner = Path(argv[1]) if len(argv) == 2 and Path(argv[0]).name == 'bash' else None
        if runner and runner.name == 'run.sh' and runner.parent.name.startswith('proxy-agent-job.'):
            with (runner.parent / 'prompt0.md').open(encoding='utf-8') as source:
                content = source.read(200000)
            refs = re.findall(r'(?im)^\s*(?:ISSUE|PR):\s*#?(\d+)\s*$', content)
            if refs:
                result['display_refs'] = list(dict.fromkeys(refs))
    except (OSError, UnicodeError, ValueError):
        pass
    if not result.get('display_refs') and stream:
        try:
            with stream.open(encoding='utf-8') as source:
                for _ in range(50):
                    line = source.readline(1048577)
                    if not line or len(line) > 1048576:
                        break
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or record.get('type') != 'user' or record.get('parent_tool_use_id'):
                        continue
                    message = record.get('message') or {}
                    content = message.get('content') if isinstance(message, dict) else None
                    if isinstance(content, list):
                        content = '\n'.join(item.get('text', '') for item in content if isinstance(item, dict) and item.get('type') == 'text' and isinstance(item.get('text'), str))
                    if isinstance(content, str):
                        refs = re.findall(r'(?im)^\s*(?:ISSUE|PR):\s*#?(\d+)\s*$', content)
                        if refs:
                            result['display_refs'] = list(dict.fromkeys(refs))
                        break
        except (OSError, UnicodeError):
            pass
    return result


def _live_proxy_model(name: str, pid: int, age: int | None, processes: dict, now: datetime) -> tuple[str, str]:
    """Use an exact, recent launch record or this pane's own stream init only."""
    name = name.removeprefix('px-') if name.startswith('px-px-') else name
    if not re.fullmatch(r'px-[\w.-]+', name):
        return 'UNAVAILABLE', 'invalid proxy identity'
    root = PROXY_LOG_ROOT
    if age is not None:
        try:
            exact = re.compile(r'.+-' + re.escape(name) + r'-\d+-\d{8}T\d{6}Z\.launch\.log\Z')
            candidates = [path for path in root.glob('*.launch.log')
                          if path.name == name + '.launch.log' or exact.fullmatch(path.name)]
            candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
            for launch in candidates:
                # etime is minute-granular. Reject a log from a previous incarnation.
                if abs((now.timestamp() - launch.stat().st_mtime) / 60 - age) <= 2:
                    with launch.open(encoding='utf-8', errors='replace') as source:
                        text = source.read(65536)
                    ids = re.findall(r'\bmodel=([^\s]+)\s+id=([\w.:-]+)', text)
                    if ids:
                        return ids[-1][1], 'launch log'
        except OSError:
            pass
    children = [command for parent, _, command in processes.values() if parent == pid]
    streams = []
    for command in children:
        try:
            argv = shlex.split(command)
            index = next(i for i, arg in enumerate(argv) if arg.endswith('/proxy-agent-stream.py'))
            path = Path(argv[index + 2])
            if path.resolve().parent == root.resolve() and path.suffix == '.jsonl':
                streams.append(path)
        except (ValueError, IndexError, StopIteration, OSError):
            continue
    if len(streams) == 1:
        try:
            with streams[0].open(encoding='utf-8') as source:
                for _ in range(50):
                    line = source.readline(1048577)
                    if not line or len(line) > 1048576:
                        break
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict) and record.get('type') == 'system' and record.get('subtype') == 'init':
                        model = record.get('model')
                        if isinstance(model, str) and re.fullmatch(r'[\w.:-]+', model):
                            return model, 'live stream init'
                        break
        except (OSError, UnicodeError):
            pass
    return 'UNAVAILABLE', 'no matching launch record or stream model'


def build_proxy_snapshot(tmux_text: str, ps_text: str, now: datetime, completions: list[dict]) -> dict:
    """px-* windows only. ps_text is one process table, optional; commands are not kept."""
    windows = []
    for line in tmux_text.splitlines():
        parts = line.split("\t", 5)
        if len(parts) not in (5, 6):
            continue
        session, name, activity, dead, pid = parts[:5]
        start = parts[5] if len(parts) == 6 else ''
        if not name.startswith("px-") or session not in {"0", "proxies"}:
            continue
        try:
            windows.append((name, int(activity), dead == "1", int(pid), start))
        except ValueError:
            continue
    processes = {}
    for line in ps_text.splitlines():
        match = re.match(r"^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$", line)
        if not match:
            continue
        pid_s, ppid_s, age, command = match.groups()
        pid, ppid = int(pid_s), int(ppid_s)
        processes[pid] = (ppid, age, command)
    # A proxy's named Claude can be reparented outside the tmux pane. Match the
    # launch identity across the complete process table, never by pane ancestry.
    named_processes: dict[str, list[str]] = {}
    for _ppid, _age, command in processes.values():
        if not re.search(r"(?:^|/)claude(?:\s|$)", command):
            continue
        try:
            argv = shlex.split(command)
            if '--name' in argv:
                peer = argv[argv.index('--name') + 1]
                named_processes.setdefault(peer, []).append(command)
        except (ValueError, IndexError):
            continue
    rows = []
    for name, activity, dead, pid, start in windows:
        try:
            age_min = _elapsed_minutes(processes[pid][1]) if pid in processes else None
        except ValueError:
            age_min = None
        metadata = _proxy_runner_metadata(start, now, dead)
        model = metadata.get('model', 'unknown')
        peer = metadata.get('launch_peer')
        matches = named_processes.get(peer, [])
        if not dead and peer and len(matches) == 1:
            metadata['current_peer'] = peer
            found = re.search(r"(?:^|\s)--model(?:=|\s+)(\S+)", matches[0])
            if found:
                model = found.group(1)
        if not dead:
            model, model_source = _live_proxy_model(name, pid, age_min, processes, now)
            metadata['model_source'] = model_source
            metadata.update(_proxy_display_metadata(name, start, pid, processes, now))
        last = max(0, int((now.timestamp() - activity) // 60))
        stale = (not dead) and last >= PROXY_STALE_ACTIVITY_MIN
        rows.append({
            **metadata, "name": name, "model": model, "age": age_min, "last_activity": last,
            "dead": dead, "stale": stale, "state": "dead" if dead else "stale" if stale else "running",
        })
    rows.sort(key=lambda row: (row["dead"], row["age"] is None, -(row["age"] or 0), row["name"]))
    return {"rows": rows, "completions": completions, "truncated": False}


def _proxy_cache_load(path: Path, now: datetime) -> dict | None:
    try:
        doc = json.loads(path.read_text())
        age = now.timestamp() - float(doc["collected_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not 0 <= age <= PROXY_CACHE_MAX_S or not isinstance(doc.get("rows"), list):
        return None
    return {
        "rows": doc["rows"],
        "completions": doc.get("completions") if isinstance(doc.get("completions"), list) else [],
        "truncated": bool(doc.get("truncated")),
        "cache_age_min": int(age // 60),
    }


def _proxy_cache_save(path: Path, snapshot: dict, now: datetime) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "collected_at": now.timestamp(),
            "rows": snapshot.get("rows") or [],
            "completions": snapshot.get("completions") or [],
            "truncated": bool(snapshot.get("truncated")),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        return


def _proxy_completions(now: datetime) -> tuple[list[dict], bool]:
    db = Path.home() / ".local/share/master-of-panes/data/mop.db"
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)) as conn:
        entries = conn.execute(
            "SELECT payload FROM events WHERE event_type='send_command' AND timestamp >= ? AND payload LIKE '%PROXY_STOP%' ORDER BY id DESC LIMIT 200",
            ((now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S"),),
        ).fetchall()
    completed = []
    for (payload,) in entries:
        command = json.loads(payload).get("command", "")
        match = re.match(r"PROXY_STOP name=([A-Za-z0-9_.-]+) rc=([0-9]+)\s+out=\S+\s+(RESULT\b[^\n]*)", command)
        if match:
            completed.append({"name": match.group(1), "rc": match.group(2), "result_available": True})
        else:
            match = re.match(r"PROXY_STOP name=([A-Za-z0-9_.-]+) rc=([0-9]+)\s", command)
            if match:
                completed.append({"name": match.group(1), "rc": match.group(2), "result": "unknown"})
    return completed, len(entries) == 200


def proxy_work_history(rows: list[dict], now: datetime, path: Path = PM_OPS_DB) -> None:
    """Existing custody records only; process uptime never establishes work age."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            records = conn.execute(
                "SELECT issue, payload_json, ts FROM events WHERE source='proxy-agent' "
                "AND target_type='proxy_assignment' ORDER BY id DESC LIMIT 1001"
            ).fetchall()
        # A truncated history cannot certify a complete original work clock.
        complete = len(records) <= 1000
        by_name = {}
        for issue, raw, timestamp in records[:1000]:
            payload = json.loads(raw)
            name = payload.get('proxy')
            if isinstance(name, str) and name not in by_name:
                by_name[name] = (issue, payload, timestamp)
        for row in rows:
            # Never guess the native peer from its lossy tmux display label.
            peer = row.get('current_peer')
            digest = row.get('brief_sha256')
            born = row.get('launch_birth')
            if not peer or not digest or not isinstance(born, (int, float)):
                continue
            record = by_name.get(peer)
            if not record:
                continue
            issue, payload, timestamp = record
            recorded = _parse_ts(timestamp)
            # Native receipt timestamps have second precision. Same-second or
            # older records cannot prove correspondence to this launch.
            if not recorded or not born < recorded.timestamp() <= now.timestamp():
                continue
            if payload.get('brief_sha256') != digest:
                continue
            ref = payload.get('ref', '')
            if not isinstance(ref, str) or not re.fullmatch(r'(issue|pr):[1-9][0-9]*', ref):
                continue
            if ref not in row.get('brief_refs', []):
                continue
            row['work_ref'] = ref
            row['work_issue'] = issue
            head = payload.get('head_sha')
            if isinstance(head, str) and re.fullmatch(r'[0-9a-fA-F]{40}', head):
                row['work_head'] = head
            for field in ('stage_started_at', 'work_started_at', 'last_progress_at'):
                start = _parse_ts(payload.get(field))
                if start and start <= now and (field != 'work_started_at' or complete):
                    row[field + '_minutes'] = int((now - start).total_seconds() // 60)
            for field in ('boundary', 'next_checkpoint'):
                if isinstance(payload.get(field), str):
                    row[field] = _compact(payload[field], 100)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        return  # Unavailable metadata stays UNKNOWN; never substitute process age.


def _proxy_live_processes() -> dict[str, list[tuple[int, int]]] | None:
    """Cross-check named Claude processes against live PID sockets, without reading logs."""
    try:
        result = subprocess.run(['ps', '-ww', '-axo', 'pid,etime,command'],
                                capture_output=True, text=True, errors='replace', timeout=3, check=True)
        live = {}
        for line in result.stdout.splitlines():
            match = re.match(r'^\s*(\d+)\s+(\S+)\s+(.*)$', line)
            if not match:
                continue
            pid, elapsed, command = match.groups()
            try:
                executable = command.split(maxsplit=1)[0]
                names = re.findall(r'(?:^|\s)--name(?:=|\s+)([\w.-]+)(?=\s|$)', command)
                if Path(executable).name != 'claude' or len(names) != 1 or not (Path('/tmp/cc-socks') / (pid + '.sock')).is_socket():
                    continue
                age = _elapsed_minutes(elapsed)
                live.setdefault(names[0], []).append((int(pid), age))
            except (ValueError, IndexError, OSError):
                continue
        return live
    except (OSError, subprocess.SubprocessError):
        return None


def _proxy_live_panes(*, v2: bool = False) -> dict[str, set[int]] | None:
    """Return pane roots for each live proxy window, keyed by the proxy RUN name.

    The run name is the window's @proxy_name binding (proxy-agent.sh names windows with a short
    px-<type>-<n> label). Without a binding, derive the run name from the launcher label:
    V2 strips 'proxy-' from the lane name and V1 uses px-<run-name>."""
    try:
        result = subprocess.run(['tmux', 'list-panes', '-a', '-F',
                                 '#{session_name}\t#{window_name}\t#{pane_dead}\t#{pane_pid}\t#{@proxy_name}'],
                                capture_output=True, text=True, errors='replace', timeout=3, check=True)
        names = {}
        for line in result.stdout.splitlines():
            parts = line.split('\t')
            if len(parts) == 4:
                parts.append('')  # legacy 4-column rows carry no binding
            if len(parts) != 5:
                return None
            session, window, dead, pid, bound = parts
            if dead not in {'0', '1'} or not pid.isdigit():
                return None
            if dead == '0' and window.startswith('px-'):
                unbound = ('proxy-' if v2 else '') + window[3:]
                names.setdefault(bound or unbound, set()).add(int(pid))
        return names
    except (OSError, subprocess.SubprocessError):
        return None


def _proxy_ancestry() -> dict[int, int] | None:
    try:
        result = subprocess.run(['ps', '-axo', 'pid,ppid'], capture_output=True, text=True, errors='replace', timeout=3, check=True)
        parents = {}
        for line in result.stdout.splitlines()[1:]:
            fields = line.split()
            if len(fields) != 2 or not all(field.isdigit() for field in fields):
                return None
            parents[int(fields[0])] = int(fields[1])
        return parents
    except (OSError, subprocess.SubprocessError):
        return None


def _pane_owns_pid(pid: int, roots: set[int], parents: dict[int, int]) -> bool:
    seen = set()
    while pid not in seen and pid in parents:
        if pid in roots:
            return True
        seen.add(pid)
        pid = parents[pid]
    return False


def _proxy_pid_token_matches(pid: int, token: object) -> bool:
    if not isinstance(token, str) or not re.fullmatch(r'[\w.-]+', token):
        return False
    try:
        result = subprocess.run(['ps', '-Eww', '-p', str(pid), '-o', 'command='],
                                capture_output=True, text=True, errors='replace', timeout=3, check=True)
        tokens = re.findall(r'(?:^|\s)PROXY_AGENT_RUN_TOKEN=([^\s]+)', result.stdout)
        return tokens == [token]
    except (OSError, subprocess.SubprocessError):
        return False


def _proxy_run_binding(name: str, token: object, started: datetime | None) -> bool:
    """Require the ledger run to own the matching active lock and manifest."""
    if not re.fullmatch(r'px-[\w.-]+', name) or not isinstance(token, str) or not token or started is None:
        return False
    base = Path.home() / '.local/state/proxy-agent-runs' / name
    try:
        lock_token = (base / 'active' / 'token').read_text()
        manifest = json.loads((base / 'manifest.json').read_text())
        return (isinstance(manifest, dict) and lock_token == token and manifest.get('token') == token
                and manifest.get('name') == name and _parse_ts(manifest.get('started_at')) == started
                and 'finished_at' not in manifest and 'rc' not in manifest)
    except (OSError, ValueError, TypeError):
        return False


def _read_proxies(now: datetime, path: Path | None = None, liveness: dict | None = None, binding=None, panes: dict | None = None, ancestry: dict | None = None, pid_binding=None) -> dict | None:
    """Read proxy runs from the PM ledger; socket/process data is only a cross-check."""
    path = path or PM_OPS_DB
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            records = conn.execute("SELECT target_id, issue, pr, evidence_json "
                                   "FROM obligations WHERE kind='proxy_run' AND status='open'").fetchall()
    except (OSError, sqlite3.Error):
        return {"unavailable_reason": "PM ledger read failed"}
    rows = []
    candidates_by_row = []
    liveness = _proxy_live_processes() if liveness is None else liveness
    panes = _proxy_live_panes() if panes is None else panes
    ancestry = _proxy_ancestry() if ancestry is None else ancestry
    if liveness is None or panes is None or ancestry is None:
        # Failed collection is unavailable, not evidence of termination. Name the failing source(s).
        failed = [n for n, v in (("ps", liveness), ("tmux", panes), ("ps ancestry", ancestry)) if v is None]
        return {"unavailable_reason": " + ".join(failed) + " read failed"}
    binding = binding or _proxy_run_binding
    pid_binding = pid_binding or _proxy_pid_token_matches
    for record in records:
        try:
            evidence = json.loads(record['evidence_json'] or '{}')
        except (TypeError, ValueError):
            evidence = {}
        if not isinstance(evidence, dict):
            evidence = {}
        if 'finished_at' in evidence or 'rc' in evidence:
            continue  # Terminal evidence overrides stale OPEN status, even for rc=0.
        name = str(record['target_id'] or '')
        model = evidence.get('model')
        if not isinstance(model, str) or not re.fullmatch(r'[\w.:-]+', model):
            model = '?'
        started = _parse_ts(evidence.get('started_at')) if isinstance(evidence.get('started_at'), str) else None
        minutes = int((now - started).total_seconds() // 60) if started and started <= now else None
        refs = [str(value) for value in (record['issue'], record['pr']) if value is not None and str(value).isdigit()]
        candidates = []
        if minutes is not None and binding(name, evidence.get('token'), started):
            candidates = [pid for pid, age in liveness.get(name, [])
                          if -1 <= minutes - age <= 3 and _pane_owns_pid(pid, panes.get(name, set()), ancestry)
                          and pid_binding(pid, evidence.get('token'))]
        candidates_by_row.append(candidates)
        rows.append({'name': name, 'state': 'uncertain', 'model': model,
                     'runtime_minutes': minutes, 'model_source': 'model missing in PM ledger',
                     'display_refs': list(dict.fromkeys(refs)),
                     'lane_type': str(evidence.get('type') or evidence.get('role') or ''),
                     'issue_ref': str(record['issue']) if str(record['issue'] or '').isdigit() else None,
                     'pr_ref': str(record['pr']) if str(record['pr'] or '').isdigit() else None,
                     'cwd': evidence.get('cwd') if isinstance(evidence.get('cwd'), str) else None,
                     'started_at': started.isoformat() if started else None})
    # A PID may certify one and only one row; duplicate tokens/rows and shared
    # candidate processes are ambiguous, even when each row has one candidate.
    claims = {}
    for candidates in candidates_by_row:
        for pid in set(candidates):
            claims[pid] = claims.get(pid, 0) + 1
    for row, candidates in zip(rows, candidates_by_row):
        if len(candidates) == 1 and claims[candidates[0]] == 1:
            row['state'] = 'running'
    return {'rows': rows, 'completions': [], 'truncated': False}


def _v2_runner_live(pid: object, name: str) -> bool:
    # The run registry records the named Claude child. Check identity as well as
    # kill -0 so a recycled PID (or a zombie with no argv) cannot resurrect a lane.
    if type(pid) is not int or pid < 2:
        return False
    try:
        os.kill(pid, 0)
        argv = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    except (OSError, OverflowError):
        return False
    return os.path.basename(argv[0]) == b'claude' and any(
        flag == b'--name' and value == os.fsencode(name) for flag, value in zip(argv, argv[1:]))


def _v2_result_time(out: object, started: datetime | None) -> datetime | None:
    # Output files exist while the runner is active. Only a terminal footer from
    # this launch is completion evidence; never include transcript bytes in the report.
    if not isinstance(out, str) or not started:
        return None
    path = Path(out)
    if not path.is_absolute() or path.suffix != '.md' or not path.is_file():
        return None
    try:
        with path.open('rb') as source:
            st = os.fstat(source.fileno())
            if st.st_mtime < started.timestamp():
                return None
            source.seek(max(0, st.st_size - 8192))
            lines = source.read(8192).strip().splitlines()
    except OSError:
        return None
    if lines and re.match(rb'(?i)^(?:RESULT(?:\s|_END$|$)|DONE:|HANDOFF:|BLOCKED:)', lines[-1]):
        return datetime.fromtimestamp(st.st_mtime, timezone.utc)
    return None


def _read_linux_v2_proxies(now: datetime) -> dict:
    panes = _proxy_live_panes(v2=True)
    if panes is None:
        return {'unavailable_reason': 'tmux read failed'}
    root = Path(os.environ.get('PROXY_AGENT_RUN_STATE_DIR') or Path.home() / '.local/state/proxy-agent-runs')
    try:
        lanes = list(root.iterdir())
    except OSError:
        return {'unavailable_reason': 'V2 manifest registry read failed'}
    rows, completions = [], []
    for lane in lanes:
        name = lane.name
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}', name):
            continue
        try:
            manifest = json.loads((lane / 'manifest.json').read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or manifest.get('name') != name or not manifest.get('launcher_v2'):
            continue
        started = _parse_ts(manifest.get('started_at'))
        if name not in panes:
            ended = _parse_ts(manifest.get('finished_at')) or _v2_result_time(manifest.get('out'), started)
            if ended is not None and 0 <= (now - ended).total_seconds() <= 3600:
                completions.append({'name': name, 'finished_at': ended.isoformat()})
            if ended or 'rc' in manifest or not _v2_runner_live(manifest.get('pid'), name):
                continue
        model = manifest.get('model')
        refs = {key: str(manifest[key]) for key in ('issue', 'pr') if str(manifest.get(key, '')).isdigit()}
        rows.append({'name': name, 'state': 'running',
                     'model': model if isinstance(model, str) and re.fullmatch(r'[\w./:-]+', model) else 'UNAVAILABLE',
                     'model_source': 'model missing in V2 manifest',
                     'runtime_minutes': int((now - started).total_seconds() // 60) if started and started <= now else None,
                     'display_refs': list(dict.fromkeys(refs.values())), 'issue_ref': refs.get('issue'), 'pr_ref': refs.get('pr'),
                     'lane_type': str(manifest.get('type') or manifest.get('role') or ''),
                     'cwd': manifest.get('cwd') if isinstance(manifest.get('cwd'), str) else None,
                     'started_at': started.isoformat() if started else None})
    return {'rows': rows, 'completions': completions, 'truncated': False, 'source': 'linux-v2'}


def read_proxies(now: datetime, cache_path: Path | None = None, collect=None, budget: float | None = None) -> dict | None:
    # Collect from the live source; never reuse the legacy process/log cache.
    limit = COLLECTOR_TIMEOUTS["proxies"] if budget is None else budget
    result: list = []
    collector = collect or (_read_linux_v2_proxies if sys.platform.startswith('linux') else _read_proxies)

    def run():
        try:
            result.append(collector(now))
        except Exception as exc:  # name the failing source (issue 16208); never a bare "unavailable"
            result.append({"unavailable_reason": type(exc).__name__})

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(limit)
    if not worker.is_alive() and result and result[0] is not None:
        return result[0]
    if worker.is_alive():
        return {"budget_exhausted": True}
    return result[0] if result else None


# Hourly zero-progress watchdog (Rajiv C0ALZJHGE49 thread 1796064272.166239, ts 1796149516.867269 item 1): a running
# builder/rework lane 45m+ old with no commit pushed since launch is flagged in ACTIONS (PM). Lives in the composer,
# not a daemon. Unknown inputs print UNKNOWN, never 0.
ZERO_PROGRESS_MINUTES = 45
ZERO_PROGRESS_NAME_PREFIXES = ("proxy-bld-", "proxy-rw-")
ZERO_PROGRESS_SKIP_TYPES = ("hd-proof-qa", "hd-investigator", "hd-planner", "qa-tester", "remote-qa-runner",
                            "pm-proof-qa", "codex-qa-reviewer", "plan-agent")
ZERO_PROGRESS_ENRICH_BUDGET = 60  # seconds for all gh/git probes together


def zero_progress_in_scope(row: dict) -> bool:
    # Legacy ledger rows may have unverified liveness. Keep those rows in scope and label that uncertainty.
    if row.get("state") not in ("running", "uncertain"):
        return False
    lane_type = row.get("lane_type") or ""
    if lane_type == "hd-builder":
        return True
    return str(row.get("name", "")).startswith(ZERO_PROGRESS_NAME_PREFIXES) and lane_type not in ZERO_PROGRESS_SKIP_TYPES


def _zp_text(cmd: list[str], timeout: int = 20) -> str | None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _zp_is_linked_worktree(cwd: str, text=_zp_text) -> bool | None:
    """True for a linked worktree (V2 launches lanes from one bare mirror), where refs/remotes/origin/* and its reflog are
    SHARED by every lane and carry no lane identity. None when git cannot say."""
    out = text(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"])
    parts = (out or "").split("\n")
    if out is None or len(parts) < 2 or not parts[0].strip() or not parts[1].strip():
        return None
    return os.path.realpath(parts[0].strip()) != os.path.realpath(parts[1].strip())


def _zp_linked_worktree_pushes(cwd: str, started: datetime, remote_ls: str, text=_zp_text) -> int | None:
    """Lane-owned evidence only (CTO REVISE ts 1796150928.932169): the lane worktree's OWN HEAD (its HEAD reflog is
    per-worktree) vs its launch HEAD, matched against the remote branch tip. The shared origin/<branch> reflog is never used.
    Remote tip == lane HEAD != launch HEAD -> the lane's own commits are on the remote (1). Remote tip == launch HEAD ->
    nobody pushed since launch, so zero (0). Any other remote tip is a push the lane cannot be tied to -> None (VERIFY)."""
    head = (text(["git", "-C", cwd, "rev-parse", "HEAD"]) or "").strip()
    log = text(["git", "-C", cwd, "reflog", "show", "--date=unix", "--format=%H|%gd", "HEAD"])
    remote_sha = remote_ls.split()[0] if remote_ls.split() else ""
    if not head or not remote_sha or not log or not log.strip():
        return None
    entries = []
    for line in log.splitlines():
        m = re.match(r"([0-9a-f]{40})\|HEAD@\{(\d+)\}$", line.strip())
        if not m:
            return None
        entries.append((m.group(1), int(m.group(2))))
    launch_head = next((sha for sha, ts in entries if ts <= int(started.timestamp())), entries[-1][0])
    if remote_sha == launch_head:
        return 0
    if remote_sha == head and head != launch_head:
        return 1
    return None


def pushed_commits_since(row: dict, started: datetime, text=_zp_text) -> int | None:
    """Pushes the LANE ITSELF made to its own branch at/after launch, by push time (CTO REVISE ts 1796150537.417349).

    Source: the lane worktree's remote-tracking reflog (refs/remotes/origin/<branch>, "update by push" entries carry the
    push time and are written only by pushes from that clone, so another writer's commit or a WIP commit authored before
    launch but pushed after it is judged correctly). Branch never pushed (ls-remote empty) -> 0. Anything unreadable, or
    no lane worktree, or no tracking reflog -> None (UNVERIFIED, never 0). Not PR-wide committer dates.
    LINKED worktrees (shared bare mirror) share that reflog across lanes, so it is NOT used there: see
    _zp_linked_worktree_pushes (lane-owned worktree HEAD vs launch HEAD vs remote tip)."""
    cwd = row.get("cwd")
    if not cwd:
        return None
    branch = (text(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"]) or "").strip()
    if not branch or branch in ("HEAD", "main"):
        return None
    remote = text(["git", "-C", cwd, "ls-remote", "--heads", "origin", branch])
    if remote is None:
        return None
    if not remote.strip():
        return 0  # branch never pushed: nothing pushed since launch
    linked = _zp_is_linked_worktree(cwd, text)
    if linked is None:
        return None
    if linked:
        return _zp_linked_worktree_pushes(cwd, started, remote, text)
    log = text(["git", "-C", cwd, "reflog", "show", "--date=unix", "--format=%gd|%gs", f"refs/remotes/origin/{branch}"])
    if log is None or not log.strip():
        return None  # pushed by someone, but this lane's own push history is not readable
    pushes = 0
    for line in log.splitlines():
        m = re.search(r"@\{(\d+)\}\|(.*)$", line)
        if not m:
            return None
        if m.group(2).strip().startswith("update by push") and int(m.group(1)) >= int(started.timestamp()):
            pushes += 1
    return pushes


def zero_progress_enrich(doc: dict | None, now: datetime, count=pushed_commits_since, budget: float = ZERO_PROGRESS_ENRICH_BUDGET) -> dict | None:
    """Annotate in-scope running rows 45m+ old with commits_since_launch (int or None). Mutates and returns doc."""
    if not isinstance(doc, dict) or not doc.get("rows"):
        return doc
    deadline = monotonic() + budget
    for row in doc["rows"]:
        minutes = row.get("runtime_minutes")
        if not zero_progress_in_scope(row) or not isinstance(minutes, int) or minutes < ZERO_PROGRESS_MINUTES:
            continue
        started = _parse_ts(row.get("started_at"))
        if started is None or monotonic() > deadline:
            row["commits_since_launch"] = None
            continue
        try:
            row["commits_since_launch"] = count(row, started)
        except Exception:
            row["commits_since_launch"] = None
    return doc


def zero_progress_actions(doc: dict | None) -> list[str]:
    """ACTIONS (PM) lines for stalled builder/rework lanes. Pure: reads only what zero_progress_enrich annotated."""
    if not isinstance(doc, dict):
        return []
    out = []
    for row in doc.get("rows") or []:
        if not zero_progress_in_scope(row):
            continue
        minutes = row.get("runtime_minutes")
        elapsed = minutes if isinstance(minutes, int) and minutes >= 0 else None
        if elapsed is not None and elapsed < ZERO_PROGRESS_MINUTES:
            continue
        if "commits_since_launch" not in row and elapsed is not None:
            continue  # not enriched: a young lane or the probe was not run
        commits = row.get("commits_since_launch")
        ref = f"PR#{row['pr_ref']}" if row.get("pr_ref") else f"#{row['issue_ref']}" if row.get("issue_ref") else "issue/PR UNKNOWN"
        name = row["name"].removeprefix("px-") if row["name"].startswith("px-px-") else row["name"]
        head = f"{name} {row.get('model') or 'UNKNOWN'} {ref} elapsed={elapsed if elapsed is not None else 'UNKNOWN'}{'m' if elapsed is not None else ''}"
        if isinstance(commits, int) and elapsed is not None and commits > 0:
            continue  # verified lane-own pushes since launch: progressing, whatever the liveness evidence says
        unverified = []
        if row.get("state") != "running":
            unverified.append("liveness=UNVERIFIED")
        if commits is None or elapsed is None:
            unverified.append("progress=UNVERIFIED")
        if unverified:
            # CTO REVISE ts 1796150537.417349: advisory only; no steer/stop/ban until the PM has read the live run + branch.
            out.append(f"VERIFY_ZERO_PROGRESS {head} {' '.join(unverified)} -> PM: read the live run/worktree + remote branch before any steer/stop/ban")
        elif commits == 0:
            out.append(f"STALLED_ZERO_PROGRESS {head} commits=0 (lane-own pushes since launch) -> steer push WIP 10-15m, then stop + per-issue model ban + hand off one tier up")
    return out


def proxies_block(doc: dict | None) -> list[str]:
    if doc is None:
        return ["*Proxies:* unavailable"]
    if doc.get("budget_exhausted"):
        return ["*Proxies:* unavailable (collector budget)"]
    if doc.get("unavailable_reason"):
        return [f"*Proxies:* unavailable ({doc['unavailable_reason']})"]
    # The report contains live proxy obligations only.
    visible = [r for r in doc["rows"] if r.get("state") not in {'finished', 'dead', 'dead window', 'left-over window'} and not r.get('dead')]

    def _dead(row: dict) -> bool:
        return bool(row.get("dead") or row.get("state") in {"dead", "dead window"})

    live = [r for r in visible if r.get('state') != 'uncertain']
    uncertain = sum(r.get('state') == 'uncertain' for r in visible)
    stale_note = f" (stale, {doc['cache_age_min']}m old)" if doc.get("cache_age_min") is not None else ""
    model_counts = {}
    for row in live:
        model = row.get('model') or 'unknown'
        model_counts[model] = model_counts.get(model, 0) + 1
    counts = ', '.join(f'{model}: {count}' for model, count in sorted(model_counts.items())) or 'none'
    uncertain_note = f' · {uncertain} liveness ?' if uncertain else ''
    ended = len(doc.get('completions') or []) if doc.get('source') == 'linux-v2' else 0
    ended_note = f' · {ended} ended in last hour' if ended else ''
    lines = [f"*Proxies:* {len(live)} live ({counts}){uncertain_note}{stale_note}{ended_note}"]
    rendered = []
    def runtime(row):
        return row.get('runtime_minutes') if row.get('runtime_minutes') is not None else row.get('age')
    visible.sort(key=lambda row: (_dead(row), runtime(row) is None, -(runtime(row) or 0), row.get('name', '')))
    for row in visible:
        if not _dead(row) and row.get('state') != 'left-over window':
            name = row['name'].removeprefix('px-') if row['name'].startswith('px-px-') else row['name']
            model = row.get('model') or 'UNAVAILABLE'
            if model == 'UNAVAILABLE':
                model += f" ({row.get('model_source', 'no model evidence')})"
            minutes = runtime(row)
            duration = f'{minutes // 60}h{minutes % 60:02d}m' if isinstance(minutes, int) and minutes >= 0 else '?'
            refs = row.get('display_refs') or [ref.split(':', 1)[1] for ref in (row.get('brief_refs') or []) if re.fullmatch(r'(?:issue|pr):\d+', ref)]
            details = ' · ' + (', '.join('#' + str(ref) for ref in refs) if refs else '?')
            state = f'running {duration}' if row.get('state') != 'uncertain' else f'? · elapsed {duration}'
            rendered.append(f'• {name} · {model} · {state}{details}')
            continue
        if row.get("state") in {"dead window", "left-over window"} or "age" not in row and "last_activity" not in row:
            rendered.append(f"• {row['name']} — {row.get('state')}")
            continue
        age = f"{row['age']}m" if row.get("age") is not None else "unknown"
        last = row.get("last_activity", row.get("idle"))
        last_s = f"{last}m" if last is not None else "unknown"
        flags = []
        if row.get("dead") or row.get("state") == "dead":
            flags.append("dead")
        elif row.get("stale") or row.get("state") == "STALE":
            flags.append("stale")
        flag = f" · {' · '.join(flags)}" if flags else ""
        def elapsed(field):
            value = row.get(field + '_minutes')
            return f'{value // 60}h{value % 60:02d}m' if isinstance(value, int) and value >= 0 else 'UNKNOWN'
        refs = row.get('brief_refs') or ([row['work_ref']] if row.get('work_ref') else [])
        ref = ', '.join(refs) if refs else 'issue/PR UNKNOWN'
        output = row.get('output_age')
        output_s = f'{output}m' if output is not None else 'UNKNOWN'
        name = row['name'].removeprefix('px-') if row['name'].startswith('px-px-') else row['name']
        model = row.get('model', 'UNAVAILABLE')
        if model == 'UNAVAILABLE':
            model += f" ({row.get('model_source', 'no model evidence')})"
        result = f" · RESULT {'AVAILABLE' if row.get('result_available') is True else 'UNKNOWN'}" if _dead(row) else ''
        rendered.append(f"• {ref} @{row.get('work_head', 'UNKNOWN')} · {model} {name} · this stage {elapsed('stage_started_at')} · total {elapsed('work_started_at')} · last progress {elapsed('last_progress_at')} ago · boundary {row.get('boundary', 'UNKNOWN')} · next {row.get('next_checkpoint', 'UNKNOWN')} · process age {age} · output age {output_s} · activity {last_s}{flag}{result}")
    # Parent compaction may abbreviate this block; saved input/full block retains
    # every row for the existing hourly inspector rather than dropping row 25+.
    lines.extend(rendered)
    return lines


def _proxies_cell(value: str | None) -> str:
    """One Slack table cell: no newlines, no pipe, no trailing space."""
    return (value or "").replace("\n", " ").replace("|", "\\|").strip()


def _proxies_duration(value) -> str:
    if isinstance(value, int) and value >= 0:
        return f"{value // 60}h{value % 60:02d}m"
    return "?"


def proxies_table(doc: dict | None) -> list[str]:
    """Render the Proxies section as a markdown pipe table.

    Columns: Lane | Model | Liveness | Elapsed | Issue/PR, one row per visible
    proxy, same data as proxies_block(). slack-send.sh's convert_text_to_blocks
    turns this into a native Block Kit 'table' block; the text block below is the
    fallback for clients without table support. A missing/empty doc yields no
    table rows (the caller keeps the plain text fallback).
    """
    if not doc or not doc.get("rows"):
        return []
    if doc.get("budget_exhausted"):
        return []

    def _dead(row: dict) -> bool:
        return bool(row.get("dead") or row.get("state") in {"dead", "dead window"})

    visible = [r for r in doc["rows"]
               if r.get("state") not in {'finished', 'dead', 'dead window', 'left-over window'}
               and not r.get('dead')]
    def runtime(row):
        return row.get('runtime_minutes') if row.get('runtime_minutes') is not None else row.get('age')
    visible.sort(key=lambda row: (_dead(row), runtime(row) is None, -(runtime(row) or 0), row.get('name', '')))
    if not visible:
        return []

    def _name(row: dict) -> str:
        return row['name'].removeprefix('px-px-') if row['name'].startswith('px-px-') else row['name']

    def _model(row: dict) -> str:
        model = row.get('model') or 'UNAVAILABLE'
        if model == 'UNAVAILABLE':
            model += f" ({row.get('model_source', 'no model evidence')})"
        return model

    def _refs(row: dict) -> str:
        refs = row.get('display_refs') or []
        if not refs:
            refs = [ref.split(':', 1)[1] for ref in (row.get('brief_refs') or [])
                    if re.fullmatch(r'(?:issue|pr):\d+', str(ref))]
        return ', '.join('#' + str(ref) for ref in refs) if refs else ''

    def _liveness(row: dict) -> str:
        if not _dead(row) and row.get('state') != 'left-over window':
            return '? ' if row.get('state') == 'uncertain' else str(row.get('state') or 'running')
        return str(row.get('state') or 'unknown')

    lines = ["| Lane | Model | Liveness | Elapsed | Issue/PR |",
             "| --- | --- | --- | --- | --- |"]
    for row in visible[:99]:
        cells = [
            _proxies_cell(_name(row)),
            _proxies_cell(_model(row)),
            _proxies_cell(_liveness(row)),
            _proxies_cell(_proxies_duration(runtime(row))),
            _proxies_cell(_refs(row)),
        ]
        if _dead(row):
            cells.append("dead " + _proxies_cell(row.get("state", "")))
        lines.append("| " + " | ".join(cells) + " |")
    return lines


# Rajiv C0ALZJHGE49 thread 1794184422.765479, ts 1794186319.204389: the heartbeat
# tracks these four accounts only (account_usage_lines / _usage_tldr). Grok stays in the proxy
# quota cache. Antigravity (agy) is NOT here: the 1h pace table carries its own rows since Rajiv
# C0ALZJHGE49 thread 1796366797.228739, ts 1796367019.074819 (see AGY_ROWS).
USAGE_ACCOUNTS = (
    ("Claude", "dev@scribie.com"),
    ("Claude", "rajiv@scribie.com"),
    ("Codex", "rajiv@scribie.com"),
    ("Codex", "rpoddar@gmail.com"),
)


def account_usage_lines(raw: list[str] | None, missing_reason: str = "not reported") -> list[str]:
    """Exactly one line per Claude/Codex account. Keeps a real weekly reading, else that account's UNAVAILABLE line."""
    lines = [u.strip() for u in (raw or []) if u and u.strip()]
    out = []
    for kind, email in USAGE_ACCOUNTS:
        prefix = re.compile(rf"^(WARN\s+)?{re.escape(kind)}\s+{re.escape(email)}\b")
        matched = [ln for ln in lines if prefix.match(ln) and "fable" not in ln.lower()]
        good = [ln for ln in matched if "unavailable" not in ln.lower()]
        weekly = [ln for ln in good if re.search(r"\bweekly:", ln)]
        if weekly or good:
            out.append((weekly or good)[0])
            continue
        bad = [ln for ln in matched if "unavailable" in ln.lower()]
        out.append(bad[0] if bad else f"{kind} {email}: UNAVAILABLE ({missing_reason})")
    return out


def _usage_tldr(lines: list[str]) -> str:
    """ok only when all four account lines are real readings. WARN stays the low-quota prefix."""
    bad = []
    for line in lines:
        if "unavailable" in line.lower():
            bad.append(re.sub(r"^WARN\s+", "", line).split(":", 1)[0].strip())
    if bad:
        return "usage UNAVAILABLE: " + ", ".join(bad)
    warns = [line for line in lines if line.startswith("WARN")]
    if warns:
        def _used(line: str) -> float:
            match = re.search(r"(\d+(?:\.\d+)?)% used", line)
            return float(match.group(1)) if match else -1.0
        head = max(warns, key=_used)
        acct = re.sub(r"^WARN\s+", "", head).split(":", 1)[0]
        eta = re.search(r"ETA 100% in (\S+(?: \S+)?) \(BEFORE reset\)", head)
        if eta:
            return f"usage WARN: {acct} projects 100% in {eta.group(1)} before reset"
        return f"usage WARN: {acct} at or above 80% used"
    return "usage ok"


# The 3h skill's line limit (~24 incl. the release footer). compact_report never folds 3h bullets, so
# without this the 27 Nov post reached 30 lines and the posting lane refused it.
HEARTBEAT_3H_MAX_LINES = 24
_MORE_ROW = re.compile(r"^• \+(\d+) more$")


def cap_3h_physical_lines(report: str, limit: int) -> str:
    """Trim body rows until the report has <= limit physical lines, keeping a '• +N more' row per
    trimmed section. Never drops the TL;DR line, a section header or an _Ops:_ line. Trims the
    largest section first (Axiom loses ties: its rows carry routing); blank spacers go last of all."""
    rows = report.split("\n")

    def sections():
        out, cur = [], []
        for i, row in enumerate(rows):
            if row == "":
                if cur:
                    out.append(cur)
                cur = []
            else:
                cur.append(i)
        if cur:
            out.append(cur)
        return out

    def trimmable(i: int) -> bool:
        row = rows[i]
        return (i > 0 and row != "" and not row.startswith("*") and not row.startswith("_Ops:_")
                and not row.startswith("↳ ") and not row.lstrip().startswith("• +"))

    while len(rows) > limit:
        best = None
        for sec in sections():
            cands = [i for i in sec if trimmable(i)]
            if not cands:
                continue
            axiom = rows[sec[0]].startswith("*Axiom errors")
            key = (len(cands), not axiom)
            if best is None or key > best[0]:
                best = (key, sec, cands)
        if best is None:
            # Only headers left: drop blank spacers from the bottom up.
            blanks = [i for i, row in enumerate(rows) if row == ""]
            if not blanks:
                break
            del rows[blanks[-1]]
            continue
        _, sec, cands = best
        victim = cands[-1]
        # A wrapped row's '↳ ' continuations go with it.
        stop = victim + 1
        while stop < len(rows) and rows[stop].startswith("↳ "):
            stop += 1
        trimmed = stop - victim
        del rows[victim:stop]
        sec = [i if i < victim else i - trimmed for i in sec if not victim <= i < stop]
        marker = next((i for i in sec if _MORE_ROW.match(rows[i])), None)
        if marker is not None:
            rows[marker] = f"• +{int(_MORE_ROW.match(rows[marker])[1]) + 1} more"
        else:
            rows.insert(sec[-1] + 1 if sec else victim, "• +1 more")
    return "\n".join(rows)


def compact_report(lines: list[str], limit: int, cadence: str | None = None) -> str:
    """Bound physical lines without discarding sections or unavailable evidence.

    The named-action overflow behavior belongs only to the 3h report; 1h keeps
    its historical compaction contract.
    """
    rows = [row for line in lines for row in line.splitlines() if row.strip()]
    # Fold item runs into their section, retaining counts and overflow evidence.
    while len(rows) > limit:
        runs = []
        in_proxies = False
        for i, row in enumerate(rows):
            if row.startswith('*Proxies:'):
                in_proxies = True
            elif row.startswith('*') or row.startswith('_Ops:_'):
                in_proxies = False
            # 3h keeps every bullet on its own line. Joining them with "; " is what
            # made the heartbeat unreadable (Rajiv ts 1794919016.184639). 1h still folds.
            if cadence == "3h" and row.lstrip().startswith(("•", "- ", "  ")):
                continue
            if not in_proxies and row.lstrip().startswith(("•", "- ", "  ")) and i:
                start = i
                while start > 0 and rows[start - 1].lstrip().startswith(("•", "- ")):
                    start -= 1
                # A pipe-table row is never a fold anchor: appending to it would add a cell to the table.
                if rows[start - 1].lstrip().startswith("|"):
                    continue
                runs.append((i - start + 1, start, i + 1))
        if not runs:
            # Never merge named sections; retain all evidence if sections alone
            # exceed the content-line budget.
            break
        _, start, end = max(runs)
        items = rows[start:end]
        unavailable = [item for item in items if "UNAVAILABLE" in item]
        # Error-code rows carry routing instructions. Fold them together without
        # replacing named actions with a generic "+N more" that loses ownership.
        actionable = [item for item in items if re.search(r"• [A-Za-z0-9_]+ — \d+ ev", item)]
        top = items if cadence == "3h" else (unavailable or items[:1])
        more = len(items) - len(top)
        summary = f" ({len(items)} items): " + "; ".join(top)
        if more:
            summary += f"; +{more} more"
        rows[start - 1:end] = [rows[start - 1] + summary]
    # The cap counts content lines, not the restored section separators.
    spaced = []
    for row in rows:
        if spaced and (row.startswith("*") or row.startswith("_Ops:_")):
            spaced.append("")
        spaced.append(row)
    if cadence == '3h':
        # Keep every named folded route visible in Slack. Prefer extra physical
        # lines over cap_line's lossy '+K more' when a folded section is long.
        expanded = []
        for row in spaced:
            while len(row) > MAX_LINE_CHARS - LINE_NOTE_RESERVE:
                boundary = row.rfind('; ', 0, MAX_LINE_CHARS - LINE_NOTE_RESERVE)
                if boundary < 1:
                    boundary = MAX_LINE_CHARS - LINE_NOTE_RESERVE - 20
                expanded.append(row[:boundary])
                row = '↳ ' + row[boundary:].lstrip('; ')
            expanded.append(row)
        spaced = expanded
    return "\n".join(spaced)


def composer_release_sha(current: Path | None = None, source: Path | None = None) -> str:
    """Bind the executing composer bytes to the current release's shared manifest."""
    current = current or Path.home() / '.local/share/master-of-panes/current'
    source = source or Path(__file__)
    try:
        release = current.resolve(strict=True)
        manifest = json.loads((release / 'RELEASE_MANIFEST.json').read_text())
        sha = manifest.get('commit')
        if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{40}', sha) or release.name != sha:
            return 'UNVERIFIED'
        shared_path = release / 'scripts/pm/shared-assets/manifest.json'
        shared_bytes = shared_path.read_bytes()
        if hashlib.sha256(shared_bytes).hexdigest() != manifest.get('shared_assets', {}).get('sha256'):
            return 'UNVERIFIED'
        shared = json.loads(shared_bytes)
        entries = [entry for entry in shared.get('entries', [])
                   if entry.get('source_path') == 'claude/scripts/pm/heartbeat/heartbeat-compose.py']
        if len(entries) != 1:
            return 'UNVERIFIED'
        expected = entries[0].get('sha256')
        deployed_sha = hashlib.sha256(source.read_bytes()).hexdigest()
        payload = release / 'scripts/pm/shared-assets/claude/scripts/pm/heartbeat/heartbeat-compose.py'
        if deployed_sha != expected or hashlib.sha256(payload.read_bytes()).hexdigest() != expected:
            return 'UNVERIFIED'
        return sha if current.resolve(strict=True) == release else 'UNVERIFIED'
    except (OSError, ValueError, TypeError, AttributeError):
        return 'UNVERIFIED'


# Burn section (Rajiv C0ALZJHGE49 thread 1794746097.575959, 2026-11-15; reworked 1794851199.275299, 2026-11-16):
# the hourly shows per-account Claude and Codex burn, budget and signed headroom against a per-pool pacing
# horizon, then one pool decision. Same snapshot file, horizon config and formulas as the launcher burn gate
# and the burn dial (proxy-burn-shadow.py). Read-only: no paid calls.
BURN_SCOPE_NOTE = "Claude and Codex snapshots; Grok estimated from receipts"


def _burn_mode(pool: str, allowed: bool) -> str:
    """Legacy shadow report mode; V2 independently evaluates live launch pacing."""
    if pool == "claude":
        return "NORMAL"
    return "NORMAL" if allowed else "P0-ONLY"


def burn_action(denied: list[str]) -> str:
    """ACTIONS text naming only the denied route families (P0, scoped rajiv:<ts> overrides, CI/admin exemptions continue)."""
    routes = " and ".join(denied)
    return (f"burn P0-only for {routes} routes: queue non-P0 launches that need {routes} routes; "
            "P0 and scoped rajiv:<ts> overrides and CI/admin exemptions continue")


USAGE_SNAPSHOTS = Path.home() / ".claude/state/usage-snapshots.jsonl"
PROXY_BURN_SHADOW = Path.home() / ".claude/scripts/proxy-burn-shadow.py"
PROXY_CONFIG = Path("/opt/homebrew/etc/cliproxyapi.conf")
BURN_MODELS = (("Claude", "claude", "claude-opus-5-5"), ("Codex", "codex", "gpt-6.1-terra"))
USAGE_SNAPSHOT_SCRIPT = Path.home() / ".claude/scripts/usage-snapshot.py"
# Same freshness bound as proxy-burn-shadow's per-sample check; the 3h reader enforces it too.
USAGE_SAMPLE_MAX_AGE = 7200
UNKNOWN_DENY = "UNKNOWN (deny)"
NO_USABLE_DENY = "NO USABLE ACCOUNT (deny)"
BURN_STATE = {"allow": "OK", "over_budget": "OVER", "exhausted": "EXHAUSTED", "unknown": UNKNOWN_DENY,
              "unavailable": NO_USABLE_DENY}


def _burn_module(path: Path = PROXY_BURN_SHADOW):
    spec = importlib.util.spec_from_file_location("proxy_burn_shadow", path)
    if spec is None or spec.loader is None:
        raise ImportError("proxy-burn-shadow unavailable")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pct(value) -> str:
    return f"{value:g}%" if isinstance(value, (int, float)) and not isinstance(value, bool) else "UNKNOWN"


def _rate(value, signed: bool = False) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.2f}" if signed else f"{value:.2f}"


def _ist(epoch: float, fmt: str = "%a %H:%M") -> str:
    return datetime.fromtimestamp(epoch, IST).strftime(fmt) + " IST"


def _session_cell(rows: dict, pool: str, acct: str, ts_now: float) -> str:
    """Claude 5h session-cap cell from the latest session sample: "54% (resets 14:00 IST)", "CAPPED (resets ...)", "stale"
    or "n/a" (no usable sample). Codex has no session meter: always "n/a"."""
    if pool != "claude":
        return "n/a"
    row = rows.get(f"{pool}:{acct}:session") or {}
    pct, reset, sampled = row.get("pct"), row.get("reset"), row.get("ts")
    nums = [v for v in (pct, reset, sampled)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)]
    if len(nums) != 3 or not 0 <= pct <= 100:
        return "n/a"
    # Same reading as proxy-burn-shadow.session_state(): an old, future-dated or reset-passed sample is not current.
    if not 0 <= ts_now - sampled <= USAGE_SAMPLE_MAX_AGE or reset <= ts_now:
        return "stale"
    state = "CAPPED" if pct >= 100 else f"{pct:g}%"
    return f"{state} (resets {_ist(reset, '%H:%M')})"


def _session_state(rows: dict, pool: str, acct: str, ts_now: float) -> str:
    """Claude 5h session-cap state as a row tail (" · session ..."); Codex has no session meter, so it adds nothing."""
    if pool != "claude":
        return ""
    return f" · session {_session_cell(rows, pool, acct, ts_now)}"


# Burn table (Rajiv C0ALZJHGE49 ts 1795323839.696369, 2026-11-22: "change the claude team and opencode burn section to
# tables"). One Markdown pipe table for both pools: a summary row per pool (verdict and route mode), then one row per
# account. A cell that cannot be measured reads n/a or UNKNOWN, never 0.
BURN_TABLE_HEADER = ["Pool / account", "State", "Weekly used", "Burn %/h", "Budget %/h", "Headroom %/h", "Session",
                     "Weekly resets", "Note"]
# The switch script (cliproxy-claude-switch.py) owns both files: the pin is the one account the proxy routes Claude to, the
# reserve file lists accounts --auto never picks (one e-mail per line). Both are read here, never written.
CLAUDE_PIN_FILE = Path.home() / ".claude/state/proxy-claude-account-pin"
CLAUDE_RESERVE_FILE = Path.home() / ".claude/state/proxy-claude-account-reserve"


def _read_email_set(path: Path) -> set[str] | None:
    """Lower-cased e-mails, one per line (blank lines and # comments skipped), read the way the switch script reads its pin
    and reserve files. A missing file is the empty set (the switch script writes it only when something is pinned or
    reserved); any other failure is None = UNKNOWN, never a guessed empty set."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    return {line.lower() for line in map(str.strip, text.splitlines()) if line and not line.startswith("#")}


def claude_account_roster(conf: dict) -> dict[str, bool] | None:
    """{lower-cased e-mail: enabled} for every Claude team account file in the CLIProxyAPI auth-dir, or None when the
    auth-dir cannot be listed. Only the type, e-mail and disabled flag are kept: the files also hold tokens, which are
    never read into the report. Skips dot files and .bak copies, like the switch script's claude_files()."""
    auth = conf.get("auth-dir") if isinstance(conf, dict) else None
    if not isinstance(auth, str) or not auth:
        return None
    root = Path(os.path.expanduser(auth))
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return None
    roster: dict[str, bool] = {}
    for name in names:
        if name.startswith(".") or not name.endswith(".json") or ".bak" in name:
            continue
        try:
            data = json.loads((root / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        email = data.get("email") if isinstance(data, dict) else None
        if isinstance(data, dict) and data.get("type") == "claude" and isinstance(email, str) and "@" in email:
            roster[email.lower()] = data.get("disabled") is not True
    return roster


def _claude_state(email: str, enabled: bool, pin: set[str] | None, reserve: set[str] | None) -> str:
    """State cell of a Claude account row: enabled or disabled, plus pinned and/or reserve when the files say so."""
    parts = ["enabled" if enabled else "disabled"]
    key = email.lower()
    if pin and key in pin:
        parts.append("pinned")
    if reserve and key in reserve:
        parts.append("reserve")
    return " · ".join(parts)


def _burn_account_cells(name: str, state: str, d: dict, session: str, ts_now: float, horizon) -> list[str]:
    """One BURN_TABLE_HEADER row for an account in the pool."""
    used = _pct(d.get("pct"))
    reset = d.get("reset")
    resets = _ist(reset) if isinstance(reset, (int, float)) and not isinstance(reset, bool) and math.isfinite(reset) else "n/a"
    decision = d.get("decision")
    if decision == "exhausted":
        if d.get("target") == "reset" and d.get("after") is not None:
            tail = f"budget 0 until reset {_ist(reset)}, then {_rate(d['after'])}%/h"
        elif horizon is not None and reset is not None and abs(reset - horizon) <= 1800:
            tail = f"budget 0, resets {_ist(reset)} (at the horizon)"
        elif horizon is not None and reset is not None and reset > horizon:
            tail = f"budget 0, resets {_ist(reset)} (after the {_ist(horizon)} horizon)"
        else:
            tail = f"budget 0, resets {_ist(reset)}" if reset else "budget 0"
        return [name, state, used, "n/a", "0", "n/a", session, resets, f"EXHAUSTED · {tail}"]
    if decision in ("allow", "over_budget"):
        notes = []
        if d.get("target") == "reset" and d.get("after") is not None:
            notes.append(f"then {_rate(d['after'])}%/h after reset")
        # Weekly figures stay theoretical; a capped/stale/unknown session means this budget is not usable now.
        if d.get("usable") is False:
            notes.append("not usable now")
        return [name, state, used, _rate(d["burn"]), _rate(d["budget"]), _rate(d["headroom"], signed=True), session,
                resets, " · ".join(notes)]
    sampled = d.get("ts")
    age = f"sampled {max(0, round((ts_now - sampled) / 60))}m ago" if isinstance(sampled, (int, float)) else "sample missing"
    return [name, state, used, "n/a", "n/a", "n/a", session, resets, f"{age} · {UNKNOWN_DENY}"]


def claude_team_weekly_alerts(now: float, roster: dict, rows: dict, cache_path: Path) -> list[str]:
    """Report named team accounts with a recent, recorded V2 sample failure."""
    try:
        cache = json.loads(cache_path.read_text())
        generated = cache['generated_at']
        if cache['version'] != 1 or not 0 <= now - generated <= 3600:
            return []
        accounts = cache['pools']['claude']['team_accounts']
        if not isinstance(accounts, dict):
            return []
    except (OSError, ValueError, KeyError, TypeError):
        return []

    alerts = []
    for email in sorted(roster):
        key = hashlib.sha256(email.encode()).hexdigest()
        error = accounts.get(key)
        if not isinstance(error, dict) or error.get('error') != 'team_weekly_sample_unknown':
            continue
        row = rows.get(f'claude:{email}:weekly') or {}
        pct, reset, ts = row.get('pct'), row.get('reset'), row.get('ts')
        if isinstance(pct, (int, float)) and pct >= 100 and isinstance(reset, (int, float)) and reset > now:
            continue  # the account has a known active exhaustion window, not unexplained lost headroom
        age = (f'{max(0, round((now - ts) / 60))} min old'
               if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts) else 'missing')
        alerts.append(f'Claude team pace alert: {email} — team_weekly_sample_unknown (weekly sample {age}).')
    return alerts


def burn_status(now: datetime, snapshot: Path = USAGE_SNAPSHOTS, config: Path = PROXY_CONFIG, shadow=None) -> tuple[str, dict[str, str]]:
    """Return (section, modes). section is multi-line; modes maps each route family label to 'NORMAL' or 'P0-ONLY'.

    Rajiv C0ALZJHGE49 thread 1794851199.275299 (2026-11-16): per-account used%, burn, budget and signed
    headroom against a per-pool pacing horizon, then ONE pool decision. A family is P0-ONLY only when its
    POOL burn exceeds its USABLE POOL budget (or the pool is exhausted/unmeasurable/has no usable account);
    an exhausted account contributes neither burn nor budget, and a Claude account whose session is capped, stale
    or unknown keeps its theoretical weekly row but adds nothing to the usable budget. Route modes here
    describe the shadow report; V2 applies its own current launch pacing.
    """
    fail_modes = {label: _burn_mode(pool, False) for label, pool, _ in BURN_MODELS}
    try:
        shadow = shadow or _burn_module()
        shadow.LOG = str(snapshot)
        ts_now = now.timestamp()
        try:
            rows = shadow.read_latest(str(snapshot))
        except (OSError, ValueError, json.JSONDecodeError):
            rows = {}
        horizons = shadow.load_horizons()
        try:
            conf = shadow.read_config(str(config))
        except Exception:
            conf = {}
        pace: list[str] = []
        table: list[list[str]] = []
        modes: dict[str, str] = {}
        # Claude team roster, pin and reserve: read-only state the switch script owns. None = unreadable = "n/a" in the cell.
        roster = claude_account_roster(conf)
        pin = _read_email_set(CLAUDE_PIN_FILE)
        reserve = _read_email_set(CLAUDE_RESERVE_FILE)
        for label, pool, model in BURN_MODELS:
            horizon = shadow.active_horizon(pool, horizons, ts_now)
            pace.append(f"{label} " + (f"{_ist(horizon)} ({(horizon - ts_now) / 3600:.1f}h)" if horizon else "own weekly reset"))
            try:
                _, accounts = shadow.bindings(model, conf)
            except Exception:
                accounts = None
            if not accounts:
                modes[label] = _burn_mode(pool, False)
                table.append([f"{label} pool", f"{UNKNOWN_DENY} · routes {modes[label]}", "—", "n/a", "n/a", "n/a", "—", "—",
                              "accounts UNKNOWN"])
                continue
            status = shadow.pool_status(pool, accounts, rows, ts_now, horizons)
            names = shadow.account_labels(pool, conf)
            verdict = BURN_STATE.get(status["decision"], UNKNOWN_DENY)
            modes[label] = _burn_mode(pool, status["decision"] == "allow")
            weekly = status.get("weekly_budget")
            if isinstance(weekly, (int, float)) and abs(weekly - status["budget"]) > 1e-9:
                skipped = sum(1 for _, d in status["accounts"]
                              if d.get("decision") in ("allow", "over_budget") and d.get("usable") is False)
                budget_note = f"usable budget; weekly budget {_rate(weekly)}, {skipped} account(s) not usable now"
            else:
                budget_note = ""
            live = [d for _, d in status["accounts"] if d.get("decision") in ("allow", "over_budget")]
            unmeasured = sum(1 for _, d in status["accounts"] if d.get("decision") not in ("allow", "over_budget", "exhausted"))
            if status["decision"] == "unknown" and not live:
                # No account was measured, so the pool totals are an empty sum, not a 0 burn and a 0 budget.
                totals = ["n/a", "n/a", "n/a"]
            else:
                totals = [_rate(status["burn"]), _rate(status["budget"]), _rate(status["headroom"], signed=True)]
                if unmeasured:
                    budget_note = " · ".join(n for n in (budget_note, f"totals exclude {unmeasured} unmeasured account(s)") if n)
            table.append([f"{label} pool", f"{verdict} · routes {modes[label]}", "—", *totals, "—", "—", budget_note])
            shown: set[str] = set()
            for acct, detail in status["accounts"]:
                name = names.get(acct, acct)
                shown.add(str(name).lower())
                # Pin and reserve are the Claude switch script's; a pool account is enabled by construction (bindings()
                # skips disabled auth files). Codex has no pin or reserve.
                state = _claude_state(str(name), True, pin, reserve) if pool == "claude" else "enabled"
                table.append(_burn_account_cells(f"{label} {name}", state, detail,
                                                 _session_cell(rows, pool, acct, ts_now), ts_now, horizon))
            if pool == "claude" and roster:
                # Team accounts outside the pool (disabled, or enabled but not bound to this model) still get a row, so a
                # missing account is visible rather than silent.
                for email, enabled in sorted(roster.items()):
                    if email not in shown:
                        table.append([f"{label} {email}", _claude_state(email, enabled, pin, reserve), "n/a", "n/a", "n/a",
                                      "n/a", "n/a", "n/a", "not in the pool" if not enabled else "enabled, not bound to the pool"])
        head = (f"*Burn:* pace to {' · '.join(pace)}; headroom = budget - burn, %/h; "
                f"mode is per pool ({BURN_SCOPE_NOTE})")
        cache_path = Path(os.environ.get('PROXY_BURN_V2_CACHE') or Path.home() / '.claude/state/proxy-burn-v2-cache.json').expanduser()
        alerts = claude_team_weekly_alerts(ts_now, roster or {}, rows, cache_path)
        return "\n".join([head, *_pipe_table(BURN_TABLE_HEADER, table), *alerts]), modes
    except Exception as exc:
        routes = " | ".join(f"{label} routes: {fail_modes[label]}" for label, _, _ in BURN_MODELS)
        return f"*Burn:* {UNKNOWN_DENY} ({type(exc).__name__}) → {routes} ({BURN_SCOPE_NOTE})", fail_modes


def hourly_burn(now: datetime) -> tuple[str, dict[str, str]]:
    text, modes = burn_status(now)
    helper = Path.home() / '.local/share/master-of-panes/current/scripts/pm/proxy-launcher-v2/grok_meter.py'
    try:
        grok = subprocess.run([sys.executable, '-IB', str(helper), 'line', '--at', now.isoformat()],
                              capture_output=True, text=True, check=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        grok = ''
    return text + '\n' + (grok or 'Grok: usage estimate unavailable'), modes


# ---------------------------------------------------------------------------
# Pace line (Rajiv DM D0AMF0XE6TS thread 1794876281.724039, ts 1794877877.202879, 2026-11-17):
# "every hourly report first state if we are above or below this rate and ETA for these two accounts."
# PM correction (same day, heydonna-app-65): R is a ROLLING average since a persisted baseline sample,
# (used_now - used_base) / hours_since_base, never the last-hour delta, because "% used" is whole-percent and
# 1h deltas read 0 or 1 and flip ABOVE/BELOW. The hours of data behind the rate are shown. The baseline is
# re-pointed by editing baseline_from in the pace config, together with the horizon.
# Read-only against usage-snapshots.jsonl; it never samples. The only write is the baseline cache, and only
# from the claimed normal hourly producer.
# ---------------------------------------------------------------------------
PACE_CONFIG = Path(os.environ.get("HOURLY_PACE_CONFIG") or Path.home() / ".claude/state/hourly-pace.json")
PACE_STATE = Path(os.environ.get("HOURLY_PACE_STATE") or Path.home() / ".claude/state/hourly-pace-baselines.json")
# Used only when the config file does not exist. A config file that exists replaces these entirely.
# Horizons: Wed 11-18 09:30 IST and Fri 11-20 12:34 IST (Rajiv). baseline_from: 2026-11-17 06:15 IST.
PACE_DEFAULT_ACCOUNTS = (
    {"label": "Claude", "name": "rajiv@scribie", "key": "claude:rajiv@scribie.com:weekly",
     "horizon": "2026-11-18T04:00:00Z", "baseline_from": "2026-11-17T00:45:00Z",
     "display": "Claude: PM pane (keychain)"},
    {"label": "Codex", "name": "rajiv@scribie", "key": "codex:89aba566-ed7d-45a8-a2c4-619674a86e0c:weekly",
     "horizon": "2026-11-20T07:04:00Z", "baseline_from": "2026-11-17T00:45:00Z",
     "display": "Codex: rajiv-scribie CLI"},
)
# Alias key (Rajiv 2026-11-18): an account whose key is claude:keychain:weekly follows the PM pane keychain across account
# switches. It reads the newest weekly keychain row (claude:keychain-<identity>:weekly, or the old literal key) and
# restarts the baseline at the first sample of a new identity or a new weekly reset stamp (_pace_keychain_segment).
# CTO REVISE (C0ALZJHGE49 thread 1794988176.080829, ts 1794988503.096489): the cached baseline is bound to the sampled
# identity (an opaque tag, never the login) and the weekly window, so trimming the log cannot reuse another account's
# baseline; a usage run that took no keychain sample leaves the previous login's sample ineligible; the alias and a
# configured concrete key each get the same observation with their own baseline; the switch note is neutral.
PACE_KEYCHAIN_KEY = "claude:keychain:weekly"
_PACE_KEYCHAIN_ROW = re.compile(r"^claude:keychain(?:-(?P<identity>[^\s:]+))?:weekly$")
PACE_RUN_TOL = 60              # every row one usage run writes carries the same ts; a keychain row this far behind the newest Claude row missed that run
PACE_MIN_WINDOW_HOURS = 0.25   # a baseline this young carries no rate at all
PACE_THIN_HOURS = 2.0          # under this the rate is shown but flagged, whole-percent steps still dominate
PACE_MAX_ETA_HOURS = 24 * 365
PACE_WINDOW_TOL = 60           # reset stamps jitter by fractions of a second; a new weekly window is days away
# Help text: the Pace horizon is Rajiv's 12:34 IST Codex reset (07:04Z). burn-horizons.json keeps 13:06 IST
# (07:36Z) for the Burn line; the two are deliberately different and Burn's authority is unchanged.
# Pace basis: rate, remaining quota, ceiling and ETA all run from the last observation (the sample) and each
# clause shows the sample age. A baseline is bound to its weekly window by reset stamp; a passed horizon is UNKNOWN.


def _pace_epoch(value) -> float:
    """ISO-8601 stamp with an explicit offset -> epoch seconds. Offset-less or malformed stamps are rejected."""
    if not isinstance(value, str):
        raise ValueError("pace stamp must be a string")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("pace stamp needs a UTC offset")
    return parsed.timestamp()


def _pace_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _pace_accounts(config: Path) -> list[dict]:
    """The accounts to report. No config file means the defaults; a file that exists must be valid, so a bad
    edit shows as UNKNOWN instead of silently reverting to stale horizons."""
    try:
        doc = json.loads(config.read_text())
    except FileNotFoundError:
        return [dict(a) for a in PACE_DEFAULT_ACCOUNTS]
    rows = doc.get("accounts") if isinstance(doc, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("pace config has no accounts")
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(f), str) and row[f].strip()
                                                for f in ("label", "name", "key")):
            raise ValueError("pace config account needs label, name and key")
        if row.get("horizon") is not None:  # optional: a missing horizon falls back to the measured weekly reset
            if not (isinstance(row["horizon"], str) and row["horizon"].strip()):
                raise ValueError("pace config horizon must be a non-empty string")
            _pace_epoch(row["horizon"])
        if row.get("baseline_from") is not None:
            _pace_epoch(row["baseline_from"])
        if row.get("display") is not None and not (isinstance(row["display"], str) and row["display"].strip()):
            raise ValueError("pace config display must be a non-empty string")
    return rows


def _pace_display(acct: dict) -> str:
    """Slack-safe account name for the table. Never shows the login e-mail: Slack turns '@x' into a mention."""
    shown = acct.get("display") or f"{acct['label']}: {acct['name']}"
    return shown.replace("@", "-")


def _pace_scan(snapshot: Path, wanted: dict[str, float | None]) -> dict[str, dict]:
    """One pass over the usage log. Per wanted key: the newest valid row, and every valid row at or after that key's
    baseline instant, across all weekly windows (the clause binds them to one window by reset stamp).

    The alias key PACE_KEYCHAIN_KEY reads every weekly keychain row, whichever account the keychain held when the
    sampler ran (claude:keychain-<identity>:weekly, or the old literal claude:keychain:weekly). Those rows also go to
    slot["keychain"] as (ts, pct, reset, identity) so _pace_keychain_segment can find the current segment. A keychain
    row feeds the alias slot AND, when its raw key is configured too, that concrete slot, each with its own baseline.
    slot["run"] is the newest ts of any claude: row: one usage run writes all its rows with one ts."""
    found: dict[str, dict] = {key: {"latest": None, "rows": []} for key in wanted}
    if PACE_KEYCHAIN_KEY in found:
        found[PACE_KEYCHAIN_KEY].update(keychain=[], run=None)
    with open(snapshot) as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            key = row.get("key") if isinstance(row, dict) else None
            if not isinstance(key, str):
                continue
            ts, pct = row.get("ts"), row.get("pct")
            if PACE_KEYCHAIN_KEY in found and key.startswith("claude:") and _pace_number(ts):
                run = found[PACE_KEYCHAIN_KEY]["run"]
                found[PACE_KEYCHAIN_KEY]["run"] = float(ts) if run is None or ts > run else run
            targets = {key: None} if key in found else {}
            keychain = _PACE_KEYCHAIN_ROW.match(key) if PACE_KEYCHAIN_KEY in found else None
            if keychain:
                targets[PACE_KEYCHAIN_KEY] = keychain.group("identity") or ""
            if not targets or not _pace_number(ts) or not _pace_number(pct) or not 0 <= pct <= 100:
                continue
            reset = float(row["reset"]) if _pace_number(row.get("reset")) else None
            sample = (float(ts), float(pct), reset)
            for target, identity in targets.items():
                slot = found[target]
                if slot["latest"] is None or ts >= slot["latest"][0]:
                    slot["latest"] = sample
                start = wanted[target]
                if start is not None and ts >= start:
                    slot["rows"].append(sample)
                    if identity is not None:
                        slot["keychain"].append(sample + (identity,))
    return found


def _pace_ident(identity: str) -> str:
    """Opaque tag of a sampled keychain identity. Only the tag is compared or cached; the identity itself never
    reaches the report, the note or the state file."""
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def _pace_cached_segment(stored, floor):
    """The cached alias baseline, or None unless it is complete and inside the configured window (>= floor)."""
    ok = (isinstance(stored, dict) and isinstance(stored.get("identity"), str)
          and all(_pace_number(stored.get(f)) for f in ("ts", "pct", "reset", "seen"))
          and (floor is None or stored["ts"] >= floor))
    return stored if ok else None


def _pace_keychain_segment(entry: dict, stamp, stored=None, sampled: bool = True) -> tuple[dict, str | None, str | None]:
    """(entry, baseline stamp, IST note) for the claude:keychain:weekly alias account.

    The newest weekly keychain row is the sample, and it is eligible only if the newest usage run that sampled Claude
    also took a keychain sample: a run whose keychain read failed leaves the previous login's row behind, and that row
    must not stand for the PM pane (UNKNOWN, the cached baseline untouched). sampled=False is the claimed producer
    saying its own usage run failed outright (no rows at all), which the log alone cannot show. The baseline is the latest of: the
    configured baseline_from (rows before it are never read), the first sample of the current keychain identity, and
    the first sample after the weekly reset stamp changed. So a keychain account switch (also A -> B -> A) or a weekly
    roll restarts the measurement at its first sample instead of averaging across two accounts. The configured horizon
    is never touched.

    The note is neutral ("PM keychain account changed (HH:MM IST)", never a login or suffix) and names the restart.
    When trimming removed the boundary rows, the cached baseline (identity tag, weekly reset, baseline ts, last sample
    seen) decides: same identity and window, covering the rows still held and seen contiguously -> keep it (and its
    note); a different identity or window, or rows trimmed past what the cache saw -> start a new baseline at the
    first remaining sample of the current segment, with the note. A cache that cannot be tied to this account and
    segment is never reused. The returned stamp is the configured one without a restart and the restart instant
    otherwise."""
    out = {**entry, "rows": [], "ident": None, "seen": None, "why": None}
    sequence = sorted(entry.get("keychain") or (), key=lambda r: r[0])
    run, latest = entry.get("run"), entry.get("latest")
    if not sampled or (latest is not None and run is not None and latest[0] + PACE_RUN_TOL < run):
        out["unverified"] = "the latest usage run took no PM keychain sample, the previous sample is not used"
        return out, stamp, None
    segment: list[tuple] = []
    why = restart = last_reset = None
    for row in sequence:
        change = ("account changed" if segment and row[3] != segment[-1][3] else
                  "weekly window changed" if segment and last_reset is not None and row[2] is not None
                  and not _pace_same_window(row[2], last_reset) else None)
        if change:
            why, restart, segment, last_reset = change, row[0], [], None
        segment.append(row)
        if row[2] is not None:
            last_reset = row[2]
    if not segment:
        return out, stamp, None
    first, newest = segment[0], segment[-1]
    base_rows = [r[:3] for r in segment]
    cached = None
    if why is None and newest[2] is not None:      # no boundary visible: the cache is the only evidence left
        cached = _pace_cached_segment(stored, _pace_epoch(stamp) if stamp else None)
        if cached is not None and cached["ts"] <= first[0]:
            if cached["identity"] != _pace_ident(newest[3]):
                why, restart = "account changed", first[0]
            elif not _pace_same_window(cached["reset"], newest[2]):
                why, restart = "weekly window changed", first[0]
            elif cached["seen"] + PACE_RUN_TOL < first[0]:
                why, restart = "baseline restarted", first[0]   # rows trimmed past what the cache saw: not contiguous
            else:
                why, restart = cached.get("why"), cached["ts"]
                base_rows = [(cached["ts"], cached["pct"], cached["reset"])] + base_rows
    out.update(rows=base_rows, ident=_pace_ident(newest[3]), seen=newest[0], why=why)
    if not why:
        return out, stamp, None
    return (out, datetime.fromtimestamp(restart, timezone.utc).isoformat(),
            f"PM keychain {why} ({_ist(restart, '%H:%M')})")


def _pace_same_window(a, b) -> bool:
    """Two weekly reset stamps name the same window. Stamps jitter by fractions of a second; a new week is 7 days away."""
    return _pace_number(a) and _pace_number(b) and abs(a - b) <= PACE_WINDOW_TOL


def _pace_stored_base(stored, stamp):
    """A persisted baseline is used only for the same baseline instant and only with its reset identity recorded."""
    if isinstance(stored, dict) and stored.get("from") == stamp and all(
            _pace_number(stored.get(f)) for f in ("ts", "pct", "reset")):
        return (float(stored["ts"]), float(stored["pct"]), float(stored["reset"]))
    return None


def _pace_cache(stamp, row) -> dict | None:
    return {"from": stamp, "ts": row[0], "pct": row[1], "reset": row[2]} if row else None


def _pace_clause(acct: dict, found: dict, stored, ts_now: float) -> tuple[str, dict | None, dict]:
    """(clause, baseline to cache, table cells) for one account. Every missing input reads UNKNOWN, never 0.

    Basis: rate, remaining quota, ceiling and ETA all run from the last observation (the sample), not from report
    time, so an aged sample is judged against the time it was taken. A baseline is bound to its weekly window by the
    reset stamp: a window change or an expired sample window is UNKNOWN and re-baselines; nothing is averaged across
    windows and no zero is invented at a reset. A missing or passed horizon falls back to the measured weekly reset (horizon_source=measured_reset); with neither it is UNKNOWN.
    The cells feed the table renderer only; the clause text is unchanged and still drives pace_status.
    """
    name = f"{acct['label']} {acct['name']}"
    latest = found["latest"]
    if found.get("unverified"):
        return f"{name} UNKNOWN ({found['unverified']})", None, {"used": None}
    if latest is None or not 0 <= ts_now - latest[0] <= USAGE_SAMPLE_MAX_AGE:
        return f"{name} UNKNOWN (no usage sample in the last {USAGE_SAMPLE_MAX_AGE // 3600}h)", None, {"used": None}
    sampled, used, reset = latest
    head = f"{name} {used:g}% used at {_ist(sampled, '%H:%M')} (sample {(ts_now - sampled) / 3600:.1f}h old)"
    unknown_cells = {"used": used}
    stamp = acct.get("baseline_from")
    if not stamp:
        return (f"{head}, measured UNKNOWN (no baseline_from in the pace config) → UNKNOWN, ETA UNKNOWN", None,
                unknown_cells)
    if reset is None or reset <= sampled:
        return (f"{head}, measured UNKNOWN (the sample has no live weekly reset, re-baseline) "
                "→ UNKNOWN, ETA UNKNOWN"), None, unknown_cells

    rows = found["rows"]
    window = [r for r in rows if _pace_same_window(r[2], reset) and r[0] <= sampled]
    base = _pace_stored_base(stored, stamp) or (min(rows, key=lambda r: r[0]) if rows else None)
    if base is not None and not _pace_same_window(base[2], reset):
        fresh = min(window, key=lambda r: r[0]) if window else None
        note = (f"re-baselined at {_ist(fresh[0], '%H:%M')}" if fresh
                else "waiting for the first sample of the new window")
        return (f"{head}, measured UNKNOWN (weekly window changed since the baseline, {note}) "
                "→ UNKNOWN, ETA UNKNOWN"), _pace_cache(stamp, fresh), unknown_cells
    if base is None:
        return (f"{head}, measured UNKNOWN (no usage sample at or after the baseline yet) → UNKNOWN, ETA UNKNOWN",
                None, unknown_cells)
    cache = _pace_cache(stamp, base)

    # Rajiv D0AMF0XE6TS thread 1796488757.219949 ("can't we use the eta horizon?"): a configured horizon that is missing or
    # not in the future falls back to the account's MEASURED weekly reset (the sample's resets_at), so the budget never
    # goes UNKNOWN just because the config was not rolled forward. A future configured horizon always wins.
    configured_horizon = _pace_epoch(acct["horizon"]) if acct.get("horizon") else None
    if configured_horizon is not None and configured_horizon > ts_now:
        horizon, horizon_source = configured_horizon, "configured"
    elif reset > ts_now:
        horizon, horizon_source = reset, "measured_reset"
    else:
        why = (f"horizon {_ist(configured_horizon, '%a %m-%d %H:%M')} has passed" if configured_horizon is not None
               else "no horizon configured")
        return (f"{head}, UNKNOWN ({why} and the measured weekly reset is not in the future, "
                "update the pace config with the next horizon)"), cache, unknown_cells

    hours = (sampled - base[0]) / 3600
    rate = None
    if hours < PACE_MIN_WINDOW_HOURS:
        measured = f"UNKNOWN (baseline is only {hours:.1f}h old)"
    elif used < base[1]:
        measured = "UNKNOWN (usage fell since the baseline, re-baseline in the pace config)"
    else:
        rate = (used - base[1]) / hours
        measured = f"{rate:.2f} %/h over {hours:.1f}h" + (", thin data" if hours < PACE_THIN_HOURS else "")
    ceiling = (100 - used) / ((horizon - sampled) / 3600)   # observation-time basis, same as the rate
    to = _ist(horizon, "%a %m-%d %H:%M") + (", measured reset" if horizon_source == "measured_reset" else "")
    if rate is None:
        verdict, eta, runs_out = "UNKNOWN", "ETA UNKNOWN", "UNKNOWN"
    elif used >= 100:
        verdict, eta, runs_out = "ABOVE", "ETA 100% reached", "reached"
    else:
        verdict = "ABOVE" if rate > ceiling else "BELOW"
        eta_hours = (100 - used) / rate if rate > 0 else math.inf
        eta = ("ETA 100% not at this rate" if eta_hours > PACE_MAX_ETA_HOURS
               else f"ETA 100% {_ist(sampled + eta_hours * 3600, '%a %m-%d %H:%M')}")
        runs_out = ("not at this rate" if eta_hours > PACE_MAX_ETA_HOURS
                    else _ist(sampled + eta_hours * 3600, "%a %d %b %H:%M"))
    cells = {"used": used, "rate": rate, "hours": hours, "verdict": verdict, "runs_out": runs_out,
             "ceiling": ceiling, "to": _ist(horizon, "%a %d %b %H:%M"), "horizon_source": horizon_source}
    return f"{head}, measured {measured} vs ceiling {ceiling:.2f} %/h (to {to}) → {verdict}, {eta}", cache, cells


def _pace_write_state(state: Path, baselines: dict) -> None:
    state.parent.mkdir(parents=True, exist_ok=True)
    tmp = state.with_name(f".{state.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"version": 1, "baselines": baselines}, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, state)


def _pace_keep(acct: dict, stored) -> bool:
    """A cached baseline that still belongs to this account's configured window survives an hour whose clause is
    UNKNOWN (no or stale sample, no live reset, failed keychain sample): a transient gap must not drop it."""
    if acct["key"] == PACE_KEYCHAIN_KEY:
        return _pace_cached_segment(stored, _pace_epoch(acct["baseline_from"]) if acct.get("baseline_from") else None) is not None
    return _pace_stored_base(stored, acct.get("baseline_from")) is not None


def _pace_resolve(now: datetime, snapshot: Path, config: Path, state: Path, persist: bool,
                  sampled: bool = True) -> list[tuple]:
    """Single calculation behind both renderings: [(account, clause, cells)] per account. May raise."""
    ts_now = now.timestamp()
    accounts = _pace_accounts(config)
    wanted = {a["key"]: (_pace_epoch(a["baseline_from"]) if a.get("baseline_from") else None) for a in accounts}
    found = _pace_scan(snapshot, wanted)
    try:
        stored = json.loads(state.read_text()).get("baselines")
    except (OSError, ValueError, AttributeError):
        stored = None
    stored = stored if isinstance(stored, dict) else {}
    resolved, keep = [], {}
    for configured in accounts:
        acct, entry, note, cached = configured, found[configured["key"]], None, stored.get(configured["key"])
        if acct["key"] == PACE_KEYCHAIN_KEY:
            # The segment applies the identity-bound cache itself, so _pace_clause gets no stamp-keyed one.
            entry, stamp, note = _pace_keychain_segment(entry, acct.get("baseline_from"), cached, sampled)
            acct, cached = {**acct, "baseline_from": stamp}, None
        clause, cache, cells = _pace_clause(acct, entry, cached, ts_now)
        if cache and configured["key"] == PACE_KEYCHAIN_KEY and entry.get("ident"):
            cache = {**cache, "identity": entry["ident"], "seen": entry["seen"], "why": entry.get("why")}
        if note and cells.get("used") is not None:
            cells = {**cells, "note": note}
        resolved.append((acct, clause, cells))
        if cache:
            keep[configured["key"]] = cache
        elif _pace_keep(configured, stored.get(configured["key"])):
            keep[configured["key"]] = stored[configured["key"]]
    if persist and keep != stored:
        try:
            _pace_write_state(state, keep)
        except OSError:
            pass  # the cache is an optimisation; the log still holds the baseline
    return resolved


def pace_status(now: datetime, snapshot: Path = USAGE_SNAPSHOTS, config: Path = PACE_CONFIG,
                state: Path = PACE_STATE, persist: bool = False, sampled: bool = True) -> str:
    """The one-line account pace statement. Never raises: a failed check reads UNKNOWN.

    persist=True (claimed normal hourly producer only) caches the resolved baseline samples so the rate keeps
    its window if the usage log is ever trimmed. It never writes anything else and never samples usage.
    """
    try:
        return "*Pace:* " + " · ".join(f"{clause}; {cells['note']}" if cells.get("note") else clause
                                        for _, clause, cells in _pace_resolve(now, snapshot, config, state, persist, sampled))
    except Exception as exc:
        return f"*Pace:* UNKNOWN ({type(exc).__name__}, pace check failed)"


def _pace_cell(text: str) -> str:
    """A pipe-table cell: slack-send.sh splits rows on '|', so a literal pipe or a newline would shift the columns."""
    return " ".join(str(text).replace("|", "/").split())


def _pipe_table(header: list[str], rows: list[list[str]]) -> list[str]:
    """Unfenced Markdown pipe table in the Pace table's exact shape: header row, "|---|" separator, one row per entry.
    slack-send.sh turns it into a native Slack table (header bold, separator skipped, empty cell a space). A row shorter
    than the header is padded with n/a and a longer one is cut, so a bad row can never shift the columns."""
    def row(cols: list[str]) -> str:
        return "| " + " | ".join(_pace_cell(c) for c in cols) + " |"

    width = len(header)
    body = [row((list(r) + ["n/a"] * width)[:width]) for r in rows]
    return [row(header), "|" + "|".join("---" for _ in header) + "|", *body]


PACE_NOTE_PREFIX ="Pace note: "  # not a fold prefix: no bullet, no "- ", no leading spaces, no leading * or _


def _pace_table_lines(resolved: list[tuple], extra_rows: list | tuple = (), extra_notes: list | tuple = ()) -> list[str]:
    """Unfenced Markdown pipe table: Account | Used | Burn %/h | Target %/h | Runs out at, then a |---| separator row and
    one row per account. slack-send.sh converts a pipe table to a native Slack table block, but only outside a code
    fence (Rajiv 2026-11-17, C0ALZJHGE49 1794890771.399469: "remove the codefence from the burn report so that it shows
    up as a proper slack table"). Rows with UNKNOWN inputs get one note line each below the table, with the reason from
    the clause (login e-mail replaced by display name).

    extra_rows (the 1h report's Ultra route row, 25 Nov) join the table after the account rows and extra_notes follow the
    account notes, so every row stays in the one contiguous pipe table that hourly_table_split keeps in the parent post."""
    header = ["Account", "Used", "Burn %/h", "Target %/h", "Runs out at"]
    rows, notes = [], []
    for acct, clause, cells in resolved:
        display = _pace_display(acct)
        used = cells.get("used")
        rate = cells.get("rate")
        used_cell = f"{used:g}%" if used is not None else "UNKNOWN"
        if rate is None:
            burn_cell = target_cell = runs_cell = "UNKNOWN"
            # Plain prose, never a bullet: compact_report folds "•"/"- "/two-space rows onto the row above, and
            # the row above an UNKNOWN note is an account's pipe row (a 6th cell). CTO REVISE on fd5876ee.
            notes.append(PACE_NOTE_PREFIX + clause.replace(f"{acct['label']} {acct['name']}", display, 1))
        else:
            marker = "✅" if cells["verdict"] == "BELOW" else "⚠️"
            # Rajiv 2026-11-17 (C0ALZJHGE49 1794897995.293229, ts 1794898350.080809: "drop the window stats form the burn
            # % column"): the burn cell is the rate and the status mark only. Window length, sample time and sample age
            # stay out of the table. A sample too old to trust (over USAGE_SAMPLE_MAX_AGE) or any missing input already
            # reads UNKNOWN with its one "Pace note: " line below the table; that is the only place such facts appear.
            burn_cell = f"{rate:.2f} {marker}"
            target_cell = f"≤{cells['ceiling']:.2f} to {cells['to']}"
            runs_cell = cells["runs_out"]
        if cells.get("note"):   # keychain switch / weekly roll (claude:keychain:weekly alias): its own neutral IST line
            notes.append(f"{PACE_NOTE_PREFIX}{cells['note']}")
        rows.append([display, used_cell, burn_cell, target_cell, runs_cell])
    rows.extend(extra_rows)
    notes.extend(extra_notes)

    def row(cols: list[str]) -> str:
        return "| " + " | ".join(_pace_cell(c) for c in cols) + " |"

    block = [row(header), "|" + "|".join("---" for _ in header) + "|", *(row(r) for r in rows)]
    return "\n".join([*block, *notes]).replace("@", "-").splitlines()


# dev@scribie ULTRA Claude credential (own CLIProxyAPI `ultra` prefix route, its own pool and cap; Rajiv D0AMF0XE6TS thread
# 1795576437.379619, ts 1795590119.110289, 25 Nov: "set the cap to 4 initially and measure the burn rate in hourlies").
# usage-snapshot.py logs it as claude:ultra-<login>:session|weekly, so its numbers never mix into the team pool rows.
# The line is plain prose under the pace table (not a fold prefix: no bullet, no leading space, * or _) and never shows the login.
# One display label for the Ultra route. Rajiv C0ALZJHGE49 thread 1796701502.153399, ts 1796704515.595849 (8 Dec): "Drop rpoddar account
# tracking completely. Only track dev@scribie in ultra pool." The Ultra pool is the dev@scribie PERSONAL-org CLIProxyAPI file (prefix ultra).
# Display name only (dev-scribie, no @); the login e-mail never reaches the report.
ULTRA_ROUTE_HEAD = "Ultra route (dev-scribie)"
ULTRA_PACE_ROW = re.compile(r"^claude:ultra-[^\s:]+:(?P<window>session|weekly)$")
# Antigravity (agy) rows of the 1h pace table (Rajiv C0ALZJHGE49 thread 1796366797.228739, ts 1796367019.074819: "how to add the agy
# usage stats in the first table?"). usage-snapshot.py logs agy:gemini:session|weekly and agy:3p:session|weekly (the "Claude and GPT
# models" group; no row while that window has not started). Same reader as the Ultra route, own key regex and head.
AGY_GEMINI_HEAD = "Antigravity: Gemini (agy)"
AGY_3P_HEAD = "Antigravity: Claude/GPT (agy)"
AGY_GEMINI_ROW = re.compile(r"^agy:gemini:(?P<window>session|weekly)$")
AGY_3P_ROW = re.compile(r"^agy:3p:(?P<window>session|weekly)$")
# 25 Nov (Rajiv D0AMF0XE6TS thread 1795576437.379619, ts 1795596913.805979): the Ultra line reports burn AND target/ETA. The target
# and ETA use the Pace rows' method (observation-time basis, weekly reset as the horizon). Whole-percent steps dominate a short
# baseline, so the Ultra line flags the rate "thin data" under 3h (the team Pace rows keep PACE_THIN_HOURS).
ULTRA_THIN_HOURS = 3.0
# The Ultra burn (and the runs-out time derived from it) is measured over this trailing window, not since the weekly start.
ULTRA_RECENT_HOURS = 3.0


def _ultra_target(used: float, rate: float | None, sampled: float, reset: float | None, weekly_reset: float | None = None) -> dict:
    """Target %/h, burn-vs-target verdict and runs-out time for the Ultra route. Same basis as _pace_clause: the horizon is the
    pace reset and every figure runs from the sample time. Missing input reads UNKNOWN, never a number.

    The runs-out cell ALWAYS carries the projected time sampled + (100 - used) / rate (Rajiv C0ALZJHGE49 ts 1796403573.313299: "they
    should show the estimated time like claude and codex"), in the same "%a %d %b %H:%M IST" shape as the Claude/Codex rows. It gets
    " (after reset)" when that time lies past the account's weekly reset (weekly_reset, else reset), and reads "n/a (no burn)"
    when the burn is zero or unknown (no rate to project). The verdict (ABOVE/BELOW) still comes from the one rate-vs-target
    comparison, so the check mark and the cell cannot disagree. The prose line (_ultra_target_clause) and the table row
    (_ultra_pace_row) both render from this dict.
    Keys: ceiling (None without a live reset), verdict (ABOVE|BELOW|UNKNOWN), runs_out (the table cell), detail (the
    clause text after the arrow)."""
    if reset is None or reset <= sampled:
        return {"ceiling": None, "verdict": "UNKNOWN", "runs_out": "UNKNOWN", "detail": None}
    ceiling = (100 - used) / ((reset - sampled) / 3600)
    if rate is None:
        return {"ceiling": ceiling, "verdict": "UNKNOWN", "runs_out": "n/a (no burn)", "detail": "UNKNOWN, runs out n/a (no burn)"}
    if used >= 100:
        return {"ceiling": ceiling, "verdict": "ABOVE", "runs_out": "limit reached", "detail": "ABOVE, limit reached"}
    verdict = "BELOW" if rate <= ceiling else "ABOVE"
    if rate <= 0:
        return {"ceiling": ceiling, "verdict": verdict, "runs_out": "n/a (no burn)", "detail": f"{verdict}, runs out n/a (no burn)"}
    eta = sampled + (100 - used) / rate * 3600
    runs_out = _ist(eta, "%a %d %b %H:%M") + (" (after reset)" if eta > (weekly_reset if weekly_reset is not None else reset) else "")
    return {"ceiling": ceiling, "verdict": verdict, "runs_out": runs_out, "detail": f"{verdict}, runs out {runs_out} at this burn"}


def _ultra_target_clause(used: float, rate: float | None, sampled: float, reset: float | None, weekly_reset: float | None = None) -> str:
    """The Ultra prose line's target clause, rendered from _ultra_target."""
    target = _ultra_target(used, rate, sampled, reset, weekly_reset)
    if target["ceiling"] is None:
        return "target UNKNOWN (no live weekly reset), runs out UNKNOWN"
    return f"target {target['ceiling']:.2f} %/h → {target['detail']}"


def _ultra_pace_horizon(reset: float | None, sampled: float, key: str = "ultra") -> float | None:
    """Pace reset for the Ultra row: the "ultra" entry (or `key`; agy has none, so it reads no override) of burn-horizons.json (Rajiv C0ALZJHGE49 thread 1796321235.734069, ts
    1796321820.737489: pace the Ultra account to Sun 6 Dec 10:30 IST) when it lies after the sample and before the weekly reset,
    else the weekly reset. Never raises; a missing or bad file leaves the weekly reset."""
    try:
        path = os.environ.get("PROXY_BURN_HORIZONS") or os.path.join(os.path.expanduser("~"), ".claude/state/burn-horizons.json")
        with open(path) as handle:
            stamp = json.load(handle).get(key)
        horizon = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00")).timestamp()
        if reset is not None and sampled < horizon < reset:
            return horizon
    except Exception:
        pass
    return reset


def _ultra_pace_read(now: datetime, snapshot: Path = USAGE_SNAPSHOTS, caps_file: Path | None = None, *,
                     row_re: re.Pattern = ULTRA_PACE_ROW, head: str = ULTRA_ROUTE_HEAD, horizon_key: str = "ultra",
                     label: str = "Ultra", whole: bool = False) -> dict:
    """Everything the Ultra route shows, read once from the usage log. Never raises. Both renderers (ultra_pace_line, the
    1h report's table row + note) work from this dict, so they cannot disagree.

    Keys: head; unavailable (None, or the reason: no fresh weekly sample / the read failed); else five_hour, weekly_part,
    burn (the prose burn clause), target (the prose target clause), age_hours, used, rate (None = UNKNOWN), hours (baseline
    age), thin, sampled, reset, plus the _ultra_target keys under t. whole=True (the Antigravity rows) shows the 5h used figure
    as a whole percent."""
    try:
        ts_now = now.timestamp()
        latest: dict[str, tuple] = {}
        weekly_rows: list[tuple] = []
        with open(snapshot) as handle:
            for raw in handle:
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                match = row_re.match(row.get("key", "")) if isinstance(row, dict) and isinstance(row.get("key"), str) else None
                ts, pct = row.get("ts") if match else None, row.get("pct") if match else None
                if not match or not _pace_number(ts) or not _pace_number(pct) or not 0 <= pct <= 100:
                    continue
                reset = float(row["reset"]) if _pace_number(row.get("reset")) else None
                sample = (float(ts), float(pct), reset)
                window = match.group("window")
                if window not in latest or ts >= latest[window][0]:
                    latest[window] = sample
                    if window == "weekly":
                        weekly_key = row["key"]
                if window == "weekly":
                    weekly_rows.append(sample + (row["key"],))
        weekly = latest.get("weekly")
        if weekly is None or not 0 <= ts_now - weekly[0] <= USAGE_SAMPLE_MAX_AGE:
            return {"head": head, "unavailable": f"no {label} usage sample in the last {USAGE_SAMPLE_MAX_AGE // 3600}h"}
        sampled, used, reset = weekly
        session = latest.get("session")
        if session is None or not 0 <= ts_now - session[0] <= USAGE_SAMPLE_MAX_AGE or (session[2] is not None and session[2] <= ts_now):
            five_hour = "5h n/a (no current 5h window from the usage endpoint)"
        else:
            five_hour = f"5h {_used_cell(session[1], whole)} used" + (f" (resets {_ist(session[2], '%H:%M')})" if session[2] is not None else "")
        weekly_part = f"weekly {_used_cell(used, whole)} used" + (f" (resets {_ist(reset, '%a %d %b %H:%M')})" if reset is not None and reset > sampled else "")
        # Recent window (PM addendum, 28 Nov): the burn behind "Runs out at" is the trailing ULTRA_RECENT_HOURS rate, not the
        # average since the start of the week (a 71h average hid a burst). Same-account baseline rule: only rows of the SAME
        # credential key as the sample and the SAME weekly window count, so an account swap or a weekly roll never mixes in.
        # The baseline is the newest such row at or before sampled - ULTRA_RECENT_HOURS; with less history than that it is the
        # oldest row (the existing thin-data flag then applies).
        same = [r for r in weekly_rows if reset is not None and r[3] == weekly_key and _pace_same_window(r[2], reset)
                and r[0] <= sampled]
        aged = [r for r in same if r[0] <= sampled - ULTRA_RECENT_HOURS * 3600]
        base = (max(aged, key=lambda r: r[0]) if aged else min(same, key=lambda r: r[0])) if same else None
        hours = (sampled - base[0]) / 3600 if base else 0.0
        rate = None
        if base is None:
            burn = "burn UNKNOWN (no weekly window to baseline against)"
        elif hours < PACE_MIN_WINDOW_HOURS:
            burn = f"burn UNKNOWN (baseline only {hours:.1f}h old)"
        elif used < base[1]:
            burn = "burn UNKNOWN (usage fell since the baseline)"
        else:
            rate = (used - base[1]) / hours
            burn = f"burn {rate:.2f} %/h over {hours:.1f}h" + (", thin data" if hours < ULTRA_THIN_HOURS else "")
        return {"head": head, "unavailable": None, "five_hour": five_hour, "weekly_part": weekly_part, "burn": burn,
                "target": _ultra_target_clause(used, rate, sampled, _ultra_pace_horizon(reset, sampled, horizon_key), reset),
                "t": _ultra_target(used, rate, sampled, _ultra_pace_horizon(reset, sampled, horizon_key), reset),
                "age_hours": (ts_now - sampled) / 3600, "used": used, "rate": rate, "hours": hours,
                "thin": rate is not None and hours < ULTRA_THIN_HOURS, "sampled": sampled, "reset": reset,
                "horizon_key": horizon_key}
    except Exception as exc:
        return {"head": head, "unavailable": f"{type(exc).__name__}, {label} usage read failed"}


def ultra_pace_line(now: datetime, snapshot: Path = USAGE_SNAPSHOTS, caps_file: Path | None = None) -> str:
    """One line for the Ultra route: 5h and weekly used %, weekly burn %/h, target %/h with ABOVE/BELOW, the runs-out time (or
    "lasts to reset"), sample age. Never raises. The 1h report renders the same read as a table row plus a short note
    (_ultra_pace_row, _ultra_pace_note); this full line stays as the single-line form.

    Burn is the rate over the trailing ULTRA_RECENT_HOURS (same credential key and weekly window only; 28 Nov, replacing the
    average since the weekly start; whole-percent steps still make last-hour deltas flip), UNKNOWN until the baseline is PACE_MIN_WINDOW_HOURS old, flagged "thin data" under
    ULTRA_THIN_HOURS, and never zero-filled. Target/ABOVE/BELOW/runs-out derive from that burn (see _ultra_target).
    A missing or stale sample, or a missing 5h window (the Ultra usage endpoint can omit it), reads n/a/UNAVAILABLE with the
    reason, never a number."""
    data = _ultra_pace_read(now, snapshot, caps_file)
    if data["unavailable"]:
        return f"{data['head']}: UNAVAILABLE ({data['unavailable']})"
    return (f"{data['head']}: {data['five_hour']} · {data['weekly_part']} · {data['burn']} · {data['target']}"
            f" · sample {data['age_hours']:.1f}h old")


ULTRA_ROW_ACCOUNT = f"Claude: {ULTRA_ROUTE_HEAD}"


def _used_cell(used: float, whole: bool = False) -> str:
    """A used percent: today's shortest form (33.32 -> "33.32%"), or with whole=True a whole percent (33.32 -> "33%", .5 rounds up)."""
    return f"{int(used + 0.5)}%" if whole else f"{used:g}%"


def _ultra_pace_row(data: dict, account: str = ULTRA_ROW_ACCOUNT, whole: bool = False) -> list[str]:
    """The Ultra route's pace-table row: Account | Used | Burn %/h | Target %/h | Runs out at, the same cell shapes as the
    account rows (burn = rate + ✅/⚠️, target = "≤ceiling to <weekly reset>"). No fresh sample reads UNAVAILABLE in every
    cell, the reason is in the note below the table; an unknown burn or target reads UNKNOWN, never a number. whole=True (the
    Antigravity rows, Rajiv C0ALZJHGE49 ts 1796371855.972769) renders the Used cell as a whole percent; Burn and Target keep 2 decimals."""
    if data["unavailable"]:
        return [account, *["UNAVAILABLE"] * 4]
    target, rate = data["t"], data["rate"]
    marker = {"BELOW": " ✅", "ABOVE": " ⚠️"}.get(target["verdict"], "")
    burn_cell = f"{rate:.2f}{marker}" if rate is not None else "UNKNOWN"
    target_cell = (f"≤{target['ceiling']:.2f} to {_ist(_ultra_pace_horizon(data['reset'], data['sampled'], data.get('horizon_key', 'ultra')), '%a %d %b %H:%M')}" if target["ceiling"] is not None else "UNKNOWN")
    return [account, _used_cell(data["used"], whole), burn_cell, target_cell, target["runs_out"]]


def _ultra_pace_note(data: dict) -> str:
    """The short "Pace note: " line under the table: what the row cannot carry. Route and cap, the 5h window, how long the burn
    was measured and whether that is thin data (or why burn/target are UNKNOWN), the sample age. Plain prose, never the login."""
    head = f"{PACE_NOTE_PREFIX}{data['head']}"
    if data["unavailable"]:
        return f"{head}: UNAVAILABLE ({data['unavailable']})"
    if data["rate"] is not None:
        measured = f"burn measured over {data['hours']:.1f}h" + (", thin data" if data["thin"] else "")
    else:
        measured = data["burn"]
    parts = [data["five_hour"], measured]
    if data["t"]["ceiling"] is None:
        parts.append("target UNKNOWN (no live weekly reset)")
    return f"{head}: {' · '.join(parts)} · sample {data['age_hours']:.1f}h old"


def pace_table(now: datetime, snapshot: Path = USAGE_SNAPSHOTS, config: Path = PACE_CONFIG,
               state: Path = PACE_STATE, persist: bool = False, sampled: bool = True, ultra: bool = False) -> str:
    """The Pace block that sits directly under the *Hourly line of every 1h report. Same calculation as pace_status.
    Never raises: a failed check reads one UNKNOWN line. ultra=True (the 1h report) adds the Ultra route as its own row in
    the table (Rajiv C0ALZJHGE49 thread 1795599850.941529, ts 1795602113.842579: "why is the claude ultra account burn rate
    missing from this report?") plus one short Pace note below it; the row is there even when the Ultra read is UNAVAILABLE."""
    ultra_rows, ultra_notes = [], []
    if ultra:
        try:
            data = _ultra_pace_read(now, snapshot)
            ultra_rows, ultra_notes = [_ultra_pace_row(data)], [_ultra_pace_note(data)]
        except Exception as exc:
            data = {"head": ULTRA_ROUTE_HEAD, "unavailable": f"{type(exc).__name__}, Ultra pace row failed"}
            ultra_rows, ultra_notes = [_ultra_pace_row(data)], [_ultra_pace_note(data)]
        # Antigravity rows follow the Ultra row (1h report only). Gemini is always present; Claude/GPT only with a fresh weekly
        # sample (that group is idle most days, so no permanent UNAVAILABLE row). Each is isolated: a failure cannot drop Ultra.
        for head, row_re, always in ((AGY_GEMINI_HEAD, AGY_GEMINI_ROW, True), (AGY_3P_HEAD, AGY_3P_ROW, False)):
            try:
                agy = _ultra_pace_read(now, snapshot, row_re=row_re, head=head, horizon_key="agy", label="Antigravity", whole=True)
            except Exception as exc:
                agy = {"head": head, "unavailable": f"{type(exc).__name__}, Antigravity pace row failed"}
            if agy["unavailable"] and not always:
                continue
            ultra_rows.append(_ultra_pace_row(agy, head, whole=True))
            ultra_notes.append(_ultra_pace_note(agy))
    try:
        return "\n".join(_pace_table_lines(_pace_resolve(now, snapshot, config, state, persist, sampled), ultra_rows, ultra_notes))
    except Exception as exc:
        failed = f"Pace: UNKNOWN ({type(exc).__name__}, pace check failed)"
        # The Ultra row survives a failed account check: a one-row table, then the failure line.
        return "\n".join([*_pace_table_lines([], ultra_rows, ultra_notes), failed]) if ultra_rows else failed


def claude_memory_line(arm: bool, now: datetime) -> str:
    """RSS line from pm-claude-memory.py. Fail open. arm is true only for the claimed hourly."""
    path = Path(__file__).with_name("pm-claude-memory.py")
    spec = importlib.util.spec_from_file_location("pm_claude_memory", path)
    if spec is None or spec.loader is None:
        return "*Claude RSS:* UNAVAILABLE"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.hourly_line(arm=arm, now=now)


# OpenCode Go line (OpenCode Go pool, Rajiv D0AMF0XE6TS thread 1794926930.078169; revised per CTO re-review, C0ALZJHGE49 thread
# 1794932691.512539, ts 1794933244.444789): one hourly line, COUNTS ONLY (no cost, no rate, no quota). Every field is labelled
# with what its source can and cannot prove:
#   - cap: the value the launcher would enforce, plus WHICH source supplied it (inherited env, cap file, default, fallback).
#   - live: running PRIMARY-model `claude -p` processes. Nested OpenCode requests (alias model slots) are not processes here.
#   - registrations: the run-state writer keeps ONE manifest per run name (model + started_at written before the tmux launch,
#     replaced by a later start/resume of the same name, kept with reason=launch_failed if the launch fails). That is
#     latest-per-name registration evidence, never a complete count of successful launches.
#   - Muse: the launcher's selection log (primary and nested alias selections). Selection records only: not issued or successful
#     use, and zero records does not prove zero use.
# Read-only. A source that cannot be read renders UNAVAILABLE, or PARTIAL with the observed minimum, for its own field only;
# it is never rendered as 0. Invalid UTF-8 is never an exception and never a silent repair: a manifest or a Muse log line that
# does not decode strictly could be (or hide) a record, so it counts toward PARTIAL (C0ALZJHGE49 thread 1794932691.512539).
# The launcher's pool (proxy-agent.sh proxy_agent_is_opencode_model): glm-5.3 is explicit --model only, but an explicit GLM run
# takes a pool slot and shares the cap, so it is counted here (CTO C0ALZJHGE49 thread 1794941233.245629, ts 1794949061.287419).
OPENCODE_MODELS = ("hy4-flash-free", "deepseek-v4.1-flash", "glm-5.3", "muse-spark-1.3-contributor")
OPENCODE_WINDOW_S = 3600
OPENCODE_FUTURE_SKEW_S = 60  # a stamp this far past "now" is malformed, not a record inside the reporting window
PROXY_CAPS_FILE = Path.home() / ".claude/state/proxy-caps.env"
PROXY_RUN_STATE = Path(os.environ.get("PROXY_AGENT_RUN_STATE_DIR") or Path.home() / ".local/state/proxy-agent-runs")
MUSE_EMERGENCY_LOG = Path.home() / ".claude/state/proxy-emergency-muse.log"
# Same process shape the launcher's per-pool live count uses (proxy-agent.sh proxy_agent_pool_live).
_OPENCODE_PS = re.compile(r"(?:^|\s)\S*/claude\s+-p\s+--name\s+\S+\s+--model\s+(\S+)")
# proxy-agent.sh proxy_agent_log_emergency_muse: "<UTC stamp> EMERGENCY_MUSE role=.. name=.. type=.. tier=.. model=.. reason=..".
_MUSE_LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) EMERGENCY_MUSE\b")
_MUSE_LOG_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")
_MUSE_LOG_ROLE = re.compile(r"\srole=(\S+)")
# An invalid UTF-8 byte read with errors="surrogateescape" survives as a lone surrogate U+DC80..U+DCFF, so it can be detected.
_UNDECODABLE = re.compile(r"[\udc80-\udcff]")
_MUSE_ALIAS_ROLES = ("haiku", "sonnet", "opus")


def _caps_file_value(key: str, path: Path) -> str:
    """First VALID `<key>=<digits>` line of the caps file, or "". Same parse as proxy-agent.sh proxy_agent_load_caps_env:
    `while IFS== read -r k v` over `[[ $v =~ ^[0-9]+$ ]]`. Only newline-terminated lines count (an unterminated last line is skipped), a
    CR is NOT stripped (so a CRLF value is invalid), and invalid values are skipped rather than ending the search."""
    try:
        # Bytes, not read_text(): text mode translates CRLF and lone CR to LF, which turned an invalid `10\r` into a valid 10.
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""
    for raw in text.split("\n")[:-1]:
        k, sep, value = raw.partition("=")
        if sep and k == key and re.fullmatch(r"[0-9]+", value):
            return value
    return ""


def spark_cap_line(environ: dict | None = None, caps: Path = PROXY_CAPS_FILE) -> str:
    # Same precedence as proxy-agent.sh: explicit env SPARK_PROXY_CAP, then proxy-caps.env, then legacy QWEN_PROXY_CAP, then 6.
    # The composer runs without the caps file in its env, so reading only env printed the default 6 while the file said 10.
    env = os.environ if environ is None else environ
    raw = env.get("SPARK_PROXY_CAP") or _caps_file_value("SPARK_PROXY_CAP", caps) or env.get("QWEN_PROXY_CAP") or "6"
    cap = raw if re.fullmatch(r"[0-9]+", raw) else "UNKNOWN (invalid setting)"
    return f"*Spark proxy cap:* {cap} (Ornith and legacy Qwen alias share one pool)"


SARVAM_USAGE_SCRIPT = SCRIPTS.parent.parent / "cost" / "sarvam-usage.py"


def sarvam_line(record: bool = False, py: str = sys.executable or "python3",
                script: Path | None = None, timeout: int | None = None,
                env: dict | None = None) -> str:
    """One Sarvam Token Factory burn line under Burn (Rajiv D0AMF0XE6TS 2026-11-22 23:5x IST:
    "Track the burn rate in hourlies." + 00:19 "Configure and start using sarvam proxies"). Never raises.

    Runs cost/sarvam-usage.py read-only, or with --record only when the caller holds the live
    hourly bucket claim (same single-writer gate as the usage sampler). The script itself prints
    "Sarvam TF: UNAVAILABLE (<reason>)" with rc 0 on any failure, so an unraised wrap here is
    enough: a timeout or missing script still renders one UNAVAILABLE line, never a traceback
    and never a missing section.
    """
    timeout = COLLECTOR_TIMEOUTS["sarvam"] if timeout is None else timeout
    cmd = [py, "-I", str(script if script is not None else SARVAM_USAGE_SCRIPT)]
    if record:
        cmd.append("--record")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                              timeout=timeout, env=(os.environ if env is None else env))
        out = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    except subprocess.TimeoutExpired:
        return f"*Sarvam TF:* UNAVAILABLE (timeout {timeout}s)"
    except Exception as exc:
        return f"*Sarvam TF:* UNAVAILABLE ({type(exc).__name__})"
    if proc.returncode != 0 or not out:
        reason = f"rc={proc.returncode}, no line" if not out else f"rc={proc.returncode}"
        return f"*Sarvam TF:* UNAVAILABLE ({reason})"
    line = out[0].strip()
    if not line.startswith("Sarvam TF:"):
        return f"*Sarvam TF:* UNAVAILABLE (unexpected output)"
    body = line[len("Sarvam TF:"):].strip()
    return f"*Sarvam TF:* {body if body else 'UNAVAILABLE (empty line)'}"


def opencode_live(ps_text: str | None = None) -> dict[str, int]:
    """Running PRIMARY-model `claude -p --name X --model <id>` processes per OpenCode model id (the launcher's own pool count).
    Nested OpenCode requests made through alias model slots are not processes of their own and are not counted here.
    Raises OSError/SubprocessError if ps fails. A process command line may hold invalid UTF-8: it is decoded with replacement
    (the matched structure and model ids are ASCII) instead of letting UnicodeDecodeError escape."""
    if ps_text is None:
        ps_text = subprocess.run(["/bin/ps", "-axo", "command="], capture_output=True,
                                 timeout=5, check=True).stdout.decode("utf-8", errors="replace")
    counts = dict.fromkeys(OPENCODE_MODELS, 0)
    for line in ps_text.splitlines():
        match = _OPENCODE_PS.search(line)
        if match and match.group(1) in counts:
            counts[match.group(1)] += 1
    return counts


def opencode_registrations(now: datetime, root: Path = PROXY_RUN_STATE,
                           window_s: int = OPENCODE_WINDOW_S) -> tuple[dict[str, int], int]:
    """(registrations per OpenCode model id, partial count). Counts run manifests whose model is an OpenCode id and whose
    started_at lies inside the reporting window [now - window, now + skew]. The writer (proxy-run-state.py `start`) keeps ONE
    manifest per run name and replaces it on a later start/resume, so this is latest-per-name registration evidence: it can
    miss an earlier launch of a re-registered name, and it includes a registration whose launch then failed. It is not a count
    of successful launches.
    `partial` counts manifests that could hide a registration: unreadable, undecodable (invalid UTF-8) or malformed JSON, no
    usable started_at, a started_at stamped past now, or an in-window record with no model. Those are never read as "no activity"; the caller renders PARTIAL
    with the observed minimum. Raises OSError when the run registry itself cannot be listed."""
    ts_now = now.timestamp()
    cutoff = ts_now - window_s
    latest = ts_now + OPENCODE_FUTURE_SKEW_S
    counts = dict.fromkeys(OPENCODE_MODELS, 0)
    partial = 0
    for entry in root.iterdir():
        manifest = entry / "manifest.json"
        try:
            # The writer stamps started_at at write time, so a manifest last modified long before the window cannot hold a
            # registration inside it. Anything modified since is read in full and checked strictly below.
            if manifest.stat().st_mtime < cutoff - 300:
                continue
            # Strict UTF-8, never the locale default: invalid bytes raise UnicodeDecodeError (a ValueError), so an undecodable
            # manifest is PARTIAL below, exactly like malformed JSON.
            data = json.loads(manifest.read_bytes().decode("utf-8"))
        except (FileNotFoundError, NotADirectoryError):
            continue  # not a run directory, or removed while scanning
        except (OSError, ValueError):
            partial += 1
            continue
        if not isinstance(data, dict):
            partial += 1
            continue
        model = data.get("model")
        if isinstance(model, str) and model and model not in counts:
            continue  # a different, named model: not an OpenCode registration whatever its timestamp
        started = _parse_ts(data.get("started_at"))
        if started is None:
            partial += 1  # cannot tell whether it falls inside the window
            continue
        ts = started.timestamp()
        if ts < cutoff:
            continue  # registered before the window
        if ts > latest:
            partial += 1  # stamped after the report: outside the reporting window, so malformed rather than counted
            continue
        if not (isinstance(model, str) and model in counts):
            partial += 1  # in-window record with missing or non-string model metadata
            continue
        counts[model] += 1
    return counts, partial


def _muse_stamp(text: str) -> float | None:
    """Epoch seconds of a launcher log stamp (`YYYY-MM-DDTHH:MM:SSZ`, UTC), or None when it does not parse."""
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def muse_selection_records(now: datetime, path: Path = MUSE_EMERGENCY_LOG,
                           window_s: int = OPENCODE_WINDOW_S) -> tuple[dict[str, int], int, bool]:
    """(records by role {primary, alias, other}, malformed count, log_absent). Counts the launcher's EMERGENCY_MUSE selection
    records whose stamp is inside [now - window, now + skew], one per logged line: the primary selection and each nested
    haiku/sonnet/opus alias selection are separate records, and there is NO dedupe or time-based launch grouping. A record
    shows a model was SELECTED; it does not show a request was issued or succeeded, and zero records does not prove zero use.
    A line carrying EMERGENCY_MUSE with an unparsable or future stamp is `malformed` (the caller renders PARTIAL). A line with
    invalid UTF-8 cannot be trusted for its marker or role, so it is `malformed` too unless its ASCII stamp proves it predates
    the window (it then cannot hide an in-window record); it is never repaired into a normal-looking record. A missing
    log is zero records with log_absent set (the launcher creates it on the first selection); any other failure raises OSError."""
    try:
        text = path.read_text(encoding="utf-8", errors="surrogateescape")
    except FileNotFoundError:
        return {"primary": 0, "alias": 0, "other": 0}, 0, True
    ts_now = now.timestamp()
    counts = {"primary": 0, "alias": 0, "other": 0}
    malformed = 0
    for line in text.splitlines():
        if _UNDECODABLE.search(line):
            stamp = _MUSE_LOG_STAMP.match(line)
            stamped = _muse_stamp(stamp.group(1)) if stamp else None
            if stamped is None or stamped >= ts_now - window_s:
                malformed += 1
            continue
        if "EMERGENCY_MUSE" not in line:
            continue
        match = _MUSE_LOG_LINE.match(line)
        if not match:
            malformed += 1
            continue
        ts = _muse_stamp(match.group(1))
        if ts is None:
            malformed += 1
            continue
        if ts < ts_now - window_s:
            continue
        if ts > ts_now + OPENCODE_FUTURE_SKEW_S:
            malformed += 1
            continue
        role = _MUSE_LOG_ROLE.search(line)
        role_name = role.group(1) if role else ""
        counts["primary" if role_name == "primary" else "alias" if role_name in _MUSE_ALIAS_ROLES else "other"] += 1
    return counts, malformed, False


# OpenCode Go table (Rajiv C0ALZJHGE49 ts 1795323839.696369, 2026-11-22: "change the claude team and opencode burn section to
# tables"): the same sources as the old one-line form, one row per OpenCode model, plus a pool row carrying the cap, its
# source and the plan usage windows. The usage windows come from the usage sampler's opencode:go:* rows
# (usage-snapshot.py parse_opencode_usage); a window with no fresh sample reads stale / n/a, never 0.
OPENCODE_TABLE_HEADER = ["Item", "Live now", "Registered last 1h", "Used", "Note"]
OPENCODE_MUSE_MODEL = "muse-spark-1.3-contributor"
OPENCODE_USAGE_WINDOWS = (("monthly", "opencode:go:monthly", "%d %b %H:%M"), ("weekly", "opencode:go:weekly", "%a %H:%M"),
                          ("rolling", "opencode:go:rolling", "%H:%M"))


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def opencode_usage(now: datetime, snapshot: Path = USAGE_SNAPSHOTS) -> str:
    """Plan usage windows of the OpenCode Go account: "monthly 17% (resets 21 Dec 06:09) · weekly 34% (resets Mon 05:30) ·
    rolling 23% (resets 15:12)". Newest sample per window. A sample older than USAGE_SAMPLE_MAX_AGE, future-dated, or whose
    reset already passed reads stale; a sample with no usable percentage reads n/a; no opencode:go:* row at all, or an
    unreadable file, reads UNAVAILABLE. Never a 0 that was not measured."""
    wanted = {key for _, key, _ in OPENCODE_USAGE_WINDOWS}
    latest: dict[str, dict] = {}
    try:
        with snapshot.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "opencode:go:" not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("key") not in wanted:
                    continue
                prior = latest.get(row["key"])
                if prior is None or not _finite(prior.get("ts")) or (_finite(row.get("ts")) and row["ts"] >= prior["ts"]):
                    latest[row["key"]] = row
    except OSError:
        return "UNAVAILABLE"
    if not latest:
        return "UNAVAILABLE"
    ts_now = now.timestamp()
    parts = []
    for name, key, fmt in OPENCODE_USAGE_WINDOWS:
        row = latest.get(key) or {}
        pct, sampled, reset = row.get("pct"), row.get("ts"), row.get("reset")
        if row.get("status") != "ok" or not _finite(pct) or not 0 <= pct <= 100 or not _finite(sampled):
            parts.append(f"{name} n/a")
        elif not 0 <= ts_now - sampled <= USAGE_SAMPLE_MAX_AGE or (_finite(reset) and reset <= ts_now):
            parts.append(f"{name} stale")
        else:
            parts.append(f"{name} {pct:g}%" + (f" (resets {_ist(reset, fmt)})" if _finite(reset) else ""))
    return " · ".join(parts)


def opencode_line(now: datetime, caps: Path = PROXY_CAPS_FILE, root: Path = PROXY_RUN_STATE,
                  log: Path = MUSE_EMERGENCY_LOG, ps_text: str | None = None, environ: dict | None = None,
                  snapshot: Path = USAGE_SNAPSHOTS) -> str:
    """The hourly *OpenCode Go:* section: one legend line, then a pipe table (OPENCODE_TABLE_HEADER) with a pool row and one
    row per OpenCode model. Never raises: each source (live, registrations, Muse log, usage windows) fails independently
    and reads UNAVAILABLE / UNVERIFIED / PARTIAL for its own cell only, never a confirmed-looking 0."""
    try:
        live = opencode_live(ps_text)
    except (OSError, subprocess.SubprocessError):
        live = None
    partial = 0
    try:
        registered, partial = opencode_registrations(now, root)
    except OSError:
        registered = None
    try:
        muse = muse_selection_records(now, log)
    except OSError:
        muse = None

    try:
        used = opencode_usage(now, snapshot)
    except Exception:
        used = "UNAVAILABLE"

    def live_cell(model: str | None) -> str:
        if live is None:
            return "UNAVAILABLE"
        return str(live[model] if model else sum(live.values()))

    def registered_cell(model: str | None) -> str:
        if registered is None:
            return "UNAVAILABLE"
        count = registered[model] if model else sum(registered.values())
        # A manifest that could hide a registration makes every count a lower bound, never a confirmed figure.
        return f"≥{count}" if partial else str(count)

    pool_note = []
    if registered is not None and partial:
        pool_note.append(f"registrations PARTIAL, observed minimum ({partial} manifest{'' if partial == 1 else 's'} "
                         "unreadable, undecodable, malformed or missing model/start time)")
    if muse is None:
        muse_note = "Muse selection records logged last 1h: UNAVAILABLE"
    else:
        by_role, malformed, absent = muse
        total = sum(by_role.values())
        detail = [f"primary {by_role['primary']}", f"alias {by_role['alias']}"]
        if by_role["other"]:
            detail.append(f"other {by_role['other']}")
        if absent:
            detail.append("log file absent")
        if malformed:
            detail.append(f"{malformed} malformed or undecodable log line{'' if malformed == 1 else 's'}")
        prefix = f"PARTIAL, observed minimum {total}" if malformed else str(total)
        muse_note = (f"Muse selection records logged last 1h: {prefix} ({' · '.join(detail)}; "
                     "selection log only, not proof of use or of no use)")
    table = [["OpenCode Go pool", live_cell(None), registered_cell(None), used, "; ".join(pool_note) or "—"]]
    for model in OPENCODE_MODELS:
        table.append([model, live_cell(model), registered_cell(model), "—",
                      muse_note if model == OPENCODE_MUSE_MODEL else "—"])
    head = ("*OpenCode Go:* live = running primary-model procs now (nested alias requests not counted); registered = latest "
            "manifest per run name in the last 1h (may include failed launches); used = plan windows from the usage sampler")
    return "\n".join([head, *_pipe_table(OPENCODE_TABLE_HEADER, table)])


EXPIRED_REMINDERS_LABEL = "*Expired reminders (48h):*"
MAX_EXPIRED_REMINDERS = 6
# Same grammar as alertReminders KEY_RE (max 80). A displayed key is copied into a renewal, so it is the full
# validated key or it is not shown. Never a sanitised or truncated prefix (CTO REVISE ts 1794992303.632879).
REMINDER_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")


def render_expired_reminders(doc) -> str:
    """One line for MoP's expired-without-stop-obligation reminders (CTO ask C0ALZJHGE49 thread 1794990919.983979).

    Pure. Each row is the full validated key as inline code, then "marked expired <IST>" (`updated_at`; a delayed
    tick makes this later than the scheduled cutoff). An empty successful list is "none". Anything that is not a
    well-formed success document is "listing unavailable": a failed read is never rendered as "none", a row that
    already carries a stop obligation is never labelled as having none, and a key outside the reminder grammar
    (including anything longer than 80 characters) is never rewritten into a shorter lookalike key.
    """
    rows = doc.get("reminders") if isinstance(doc, dict) and doc.get("success") is True else None
    if not isinstance(rows, list) or any(
            not isinstance(r, dict) or not isinstance(r.get("key"), str) or REMINDER_KEY_RE.fullmatch(r["key"]) is None
            or r.get("stop_obligation_id") is not None for r in rows):
        return f"{EXPIRED_REMINDERS_LABEL} listing unavailable"
    if not rows:
        return f"{EXPIRED_REMINDERS_LABEL} none"
    shown = []
    for row in rows[:MAX_EXPIRED_REMINDERS]:
        key = row["key"]
        try:
            at = _ist(datetime.fromisoformat(str(row.get("updated_at")).replace("Z", "+00:00")).timestamp())
        except (TypeError, ValueError):
            at = "at an unknown time"
        shown.append(f"`{key}` marked expired {at}")
    more = len(rows) - len(shown)
    return f"{EXPIRED_REMINDERS_LABEL} " + "; ".join(shown) + (f"; +{more} more" if more else "")


def expired_reminders_line(url: str = MOP_REMINDERS_URL, timeout: int = COLLECTOR_TIMEOUTS["reminders"]) -> str:
    """Read-only GET of MoP's expired-reminder list. Never raises; any failure is "listing unavailable"."""
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # GET only
            doc = json.loads(resp.read())
    except Exception:
        doc = None
    return render_expired_reminders(doc)


def compose(
    mode: str,
    now: datetime,
    axiom: dict | None,
    mapping: dict,
    prs: list[dict] | None,
    support: dict | None = None,
    failures: list[str] | None = None,
    escalations: list[str] | None = None,
    active: dict | None = None,
    include_active: bool = False,
    slots: dict | None = None,
    include_slots: bool = False,
    release_seen: dict | None = None,
    usage_lines: list[str] | None = None,
    cleanup_alert: str | None = None,
    email_doc: dict | None = None,
    decisions: dict | None = None,
    agents: dict | None = None,
    training: tuple | None = None,
    langsmith: str | None = None,
    unblockable: list[str] | None = None,
    tracked: list[str] | None = None,
    priority_flags: list[str] | None = None,
    priority_unavailable: str | None = None,
    remote_boxes: str | None = None,
    pending_actions: tuple[dict, dict] | None = None,
    proxies: dict | None = None,
    usage_error: str | None = None,
    slots_authoritative: bool = True,
    burn: tuple[str, str] | None = None,
    pace: str | None = None,  # pace_table() block, rendered directly under the *Hourly line
    memory: str | None = None,  # PM Claude RSS line; 1h only
    opencode: str | None = None,  # opencode_line(): OpenCode Go counts, rendered under the Burn block; 1h only
    ci_selection: str | None = None,  # ci_selection_line(): "*CI selection:*" under Remote boxes; 1h only
    expired_reminders: str | None = None,  # expired_reminders_line(): "*Expired reminders (48h):*" under CI selection; 1h only
    spark: str | None = None,  # spark_cap_line(); 1h only
    sarvam: str | None = None,  # sarvam_line(): "*Sarvam TF:*" under Burn, before the Spark line; 1h only
) -> str:
    """Pure: build the Slack mrkdwn message."""
    window = "3h" if mode == "3h" else "1h"
    stamp = now.astimezone(IST).strftime("%H:%M IST")
    err_lines, err_tldr, _ = error_block(axiom, mapping or {}, window)
    pr_lines, pr_tldr, merge_asks = pr_block(prs, MAX_PRS)
    parts = []
    body: list[str] = []
    if include_active:
        au_lines, au_tldr = active_users_block(active, window)
        parts.append(au_tldr)
        body += ["", *au_lines]
    parts.append(err_tldr)
    body += ["", *err_lines]
    if mode == "3h":
        sup_lines, sup_tldr = support_block(support, window)
        parts.append(sup_tldr)
        body += ["", *sup_lines]
    # 3h heartbeat: no open-PR or slots report (Rajiv 2026-10-07 12:25 IST,
    # C0ALZJHGE49 thread 1791355967.794539) and no Claude/Codex usage block
    # (Rajiv 2026-11-17, C0ALZJHGE49 thread 1794918927.001059, ts 1794919016.184639).
    # The 1h Pace table and burn rows are not rendered on this path.
    if mode == "3h":
        include_slots = False
        merge_asks = []
        # Email digest lives only in the 3h heartbeat; the DM is removed (Rajiv 2026-10-09 12:06 IST,
        # DM D0AMF0XE6TS 1791527801.053979). Shared channel: sender + subject only, previews stripped.
        body += ["", *email_block(email_doc)]
    else:
        parts.append(pr_tldr)
        body += ["", *pr_lines]
    if mode == "1h":
        body += ["", remote_boxes or "*Remote boxes:* unavailable (collector not run)"]
        body += ["", ci_selection or "*CI selection:* unavailable (collector not run)"]
        body += ["", expired_reminders or f"{EXPIRED_REMINDERS_LABEL} listing unavailable (no result)"]
    if tracked:
        # Rajiv 2026-10-27 DM D0AMF0XE6TS thread 1793097714.304129: tracked features right after Slots.
        body += ["", *tracked]
    if mode == "1h":
        # Training has its own thread and is not part of the hourly report.
        if unblockable:
            body += ["", *unblockable]
        body += ["", agents_line(agents)]
    # Exactly one empty spacer before this shared 1h/3h section.
    body += ["", *decision_block(decisions, now)]
    if mode == "1h":
        body += ["", *proxies_block(proxies)]
        # Native Block Kit table (slack-send.sh converts the pipe table); the
        # text block above is the fallback for clients without table support.
        body += ["", *proxies_table(proxies)]
        ledger, github = pending_actions if pending_actions is not None else ({'error': 'collector not run'}, {'error': 'collector not run'})
        body += ["", *pending_actions_block(ledger, github, now)]

    asks = []
    if merge_asks:
        asks.append("merge ask: " + ", ".join(merge_asks))
    for esc in escalations or []:
        asks.append(f"escalation: {esc}")
    tldr = "; ".join(parts) + "."
    if mode == "3h":
        first = f"*Heartbeat {stamp}* — TL;DR: {tldr}"
    else:
        mention = f"{CTO} " if asks else ""
        # The line must still open with "*Hourly": pm-hourly-post.sh and slack-send.sh's parent-thread detection both
        # match on it. The pace table sits directly under it (Rajiv ts 1794880759.943659), not inline.
        first = f"{mention}*Hourly — {stamp}*" + f" — TL;DR: {tldr}"
    burn_line, burn_modes = burn if (burn and mode == "1h") else (None, None)
    pace_lines = pace.splitlines() if (pace and mode == "1h") else []
    memory_lines = [memory] if (memory and mode == "1h") else []
    opencode_lines = opencode.splitlines() if (opencode and mode == "1h") else []
    spark_lines = [spark] if (spark and mode == "1h") else []
    # The Sarvam burn line renders directly under Burn, before the Spark line, 1h only.
    sarvam_lines = [sarvam] if (sarvam and mode == "1h") else []
    lines = [first, *pace_lines, *memory_lines, *(burn_line.splitlines() if burn_line else []),
             *sarvam_lines, *opencode_lines, *spark_lines, *body]
    # Keep the pipe tables intact for slack-send.sh: native Pace first, then monospace Burn and OpenCode Go.
    if asks:
        lines += ["", "*Asks:* " + " | ".join(asks)]
    pm_actions = [] if mode == "3h" else [a for r in (prs or []) for a in r.get("actions") or []]
    denied = [label for label, _, _ in BURN_MODELS if (burn_modes or {}).get(label) == "P0-ONLY"]
    if denied:
        pm_actions = [burn_action(denied), *pm_actions]
    if mode == "1h":
        pm_actions += zero_progress_actions(proxies)
    if pm_actions:
        lines += ["", "*ACTIONS (PM):* " + "; ".join(pm_actions)]
    if cleanup_alert:
        lines.append(f"*ALERT:* {cleanup_alert}")
    if failures:
        timed_out = [f for f in failures if "UNAVAILABLE (timeout " in f]
        shown = timed_out + [f for f in failures if f not in timed_out]
        lines.append(f"_Ops:_ {len(failures)} failed — " + "; ".join(f[:100] for f in shown[:4]))
    # The burn section is one row per account (Rajiv 2026-11-16); widen the 1h budget by its extra rows
    # so the other sections are not folded to make room for it.
    burn_extra = max(0, len(burn_line.splitlines()) - 1) if burn_line else 0
    # The pace table is the same kind of multi-line block and gets the same allowance.
    pace_extra = len(pace_lines)
    memory_extra = len(memory_lines)
    # The Sarvam line shares the opencode/spark allowance: one line, same class of always-on 1h extra.
    opencode_extra = len(opencode_lines) + len(spark_lines) + len(sarvam_lines)
    ci_extra = 1 if mode == "1h" else 0  # the CI selection line must never be folded away
    reminders_extra = 1 if mode == "1h" else 0  # nor the expired-reminders line
    if mode == "3h":
        # Mask complete addresses before compact_report can wrap inside a username.
        lines = _mask_post_emails("\n".join(lines)).splitlines()
    report = compact_report(lines, 23 if mode == "3h" else 20 + burn_extra + pace_extra + memory_extra + opencode_extra + ci_extra + reminders_extra,
                            cadence=mode)
    if mode == "3h":
        report = report.replace(CTO, '')
    report = cap_lines(report, MAX_LINE_CHARS - LINE_NOTE_RESERVE)
    if mode == "3h":
        # The release footer below is the last physical line.
        report = cap_3h_physical_lines(report, HEARTBEAT_3H_MAX_LINES - 1)
    separator = "\n" if mode == "3h" else "\n\n"
    return report + f"{separator}_MoP composer release: {composer_release_sha()}_"



# ---------------------------------------------------------------------------
# Unblockable now (Rajiv 2026-10-25, C0ALZJHGE49 ts 1792910836.320109):
# "we need to unblock the dependencies, not fix the labels."
# ---------------------------------------------------------------------------
UNBLOCK_REPO = "Scribie/heydonna-app"
UNBLOCK_CAP = 10
_BLOCKER_LINE = re.compile(r"(?im)^[^\n]*?(?:\bblockers?\s*:|\bblocked on\b|\bunblock_condition\b)[^\n]*$")
# Rajiv 2026-10-25 (C0ALZJHGE49 ts 1792914885.859829): tighten. Only a strict `blockers:` line counts.
_STRICT_BLOCKERS = re.compile(r"(?im)^[ \t>*\-]*\**blockers?\**\s*:(?P<rest>[^\n]*)$")
_WAKE_LINE = re.compile(r"(?im)^[ \t>*\-]*\**(?:wake(?:[ _]condition)?|unblock[_ ]condition)\**\s*[:=](?P<rest>[^\n]*)$")
_CLAIM_TYPE = re.compile(r"claimable_slot_type\s*[:=]\s*`?([\w-]+)")
_FILLER = {"pr", "prs", "issue", "issues", "and", "or", "merged", "closed", "resolved", "to", "main", "the", "is", "are", "on", "child", "parent"}
UNBLOCK_FRESH_DAYS = 14


def _pure_issue_refs(text: str) -> bool:
    """True when text is only #N refs plus filler words (no Rajiv/CTO/recurrence/bench/deploy etc.)."""
    rest = re.sub(r"#\d+", " ", text or "")
    words = re.findall(r"[A-Za-z_]+", rest)
    return all(w.lower() in _FILLER for w in words)


def _blocker_refs(body: str) -> list[int] | None:
    """Refs from the strict `blockers:` line; None when absent or the line carries anything but issue refs."""
    refs: list[int] = []
    seen = False
    for m in _STRICT_BLOCKERS.finditer(body or ""):
        seen = True
        if not _pure_issue_refs(m.group("rest")):
            return None
        for n in re.findall(r"#(\d+)", m.group("rest")):
            if int(n) not in refs:
                refs.append(int(n))
    return refs if seen and refs else None


def _has_event_wake(body: str) -> bool:
    return any(not _pure_issue_refs(m.group("rest")) for m in _WAKE_LINE.finditer(body or ""))


def _issue_priority(labels: list[str], body: str) -> int:
    for lab in labels:
        m = re.fullmatch(r"(?:priority:\s*)?[Pp](\d)", lab.strip())
        if m:
            return int(m.group(1))
    m = re.search(r"(?m)^priority:\s*P(\d)", body or "")
    return int(m.group(1)) if m else 9


def unblockable_items(issues: list[dict], resolve, today: datetime | None = None) -> list[dict]:
    """Pure: open backlog/blocked issues that are claimable, whose strict `blockers:` line cites ONLY
    issues/PRs that are ALL closed/merged, with no non-issue wake condition, and resolved <=14d ago (or P0/P1).
    resolve(n) -> {"resolved": bool, "date": "YYYY-MM-DD"} | None."""
    today = today or datetime.now(timezone.utc)
    out = []
    for it in issues:
        labs = [l["name"] if isinstance(l, dict) else l for l in it.get("labels", [])]
        if not any(l in ("status:backlog", "status:blocked") or l.startswith("pm-blocked:") for l in labs):
            continue
        if any(l.startswith("pm-nonclaimable") or "tracking" in l.lower() for l in labs):
            continue
        body = it.get("body") or ""
        types = _CLAIM_TYPE.findall(body)
        if types and types[-1].lower() == "none":
            continue
        if re.search(r"TRACKING_ONLY", body):
            continue
        refs = [r for r in (_blocker_refs(body) or []) if r != it["number"]]
        if not refs or _has_event_wake(body):
            continue
        res = [resolve(r) for r in refs]
        if not all(r and r.get("resolved") for r in res):
            continue
        date = max(r.get("date", "?") for r in res)
        prio = _issue_priority(labs, body)
        try:
            age = (today - datetime.fromisoformat(date).replace(tzinfo=timezone.utc)).days
        except ValueError:
            age = 0
        if age > UNBLOCK_FRESH_DAYS and prio > 1:
            continue
        out.append({"issue": it["number"], "prio": prio, "blocker": refs[-1] if len(refs) == 1 else ",".join(f"#{r}" for r in refs).lstrip("#"), "date": date})
    out.sort(key=lambda x: (x["prio"], -x["issue"]))
    return out


def unblockable_block(failures: list[str], issues: list[dict] | None = None, resolve=None) -> list[str]:
    try:
        if issues is None:
            r = subprocess.run(["gh", "issue", "list", "--repo", UNBLOCK_REPO, "--state", "open", "--limit", "500",
                                "--json", "number,labels,body"], capture_output=True, text=True, errors="replace", timeout=120)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.strip()[:80] or f"rc={r.returncode}")
            issues = json.loads(r.stdout)
        cache: dict[int, dict | None] = {}

        def _resolve(n: int):
            if n not in cache:
                try:
                    q = subprocess.run(["gh", "api", f"repos/{UNBLOCK_REPO}/issues/{n}"], capture_output=True, text=True, errors="replace", timeout=30)
                    d = json.loads(q.stdout) if q.returncode == 0 else {}
                except Exception:
                    d = {}
                if d.get("state") != "closed":
                    cache[n] = None
                else:
                    pr = d.get("pull_request")
                    if pr is not None and not pr.get("merged_at"):
                        cache[n] = None  # closed unmerged PR covers nothing
                    else:
                        cache[n] = {"resolved": True, "date": ((pr or {}).get("merged_at") or d.get("closed_at") or "?")[:10]}
            return cache[n]

        items = unblockable_items(issues, resolve or _resolve)
    except Exception as exc:
        failures.append(f"unblockable: {type(exc).__name__}")
        return ["*Unblockable now:*", "• unavailable"]
    lines = ["*Unblockable now:*"]
    if not items:
        return lines + ["• None."]
    for it in items[:UNBLOCK_CAP]:
        lines.append(f"• #{it['issue']} P{it['prio'] if it['prio'] != 9 else '?'}, blocker #{it['blocker']} resolved {it['date']}")
    if len(items) > UNBLOCK_CAP:
        lines.append(f"• +{len(items) - UNBLOCK_CAP} more")
    return lines

# ---------------------------------------------------------------------------
# Live collection
# ---------------------------------------------------------------------------


def _child_failure_reason(proc) -> str:
    """Why a collector child exited non-zero. heartbeat-axiom.py prints {"ops_error": ...} on STDOUT, not
    stderr, so stderr alone loses the real reason (#16207)."""
    try:
        doc = json.loads(proc.stdout)
        if isinstance(doc, dict) and doc.get("ops_error"):
            return str(doc["ops_error"]).strip()[:120]
    except (ValueError, TypeError):
        pass
    return proc.stderr.strip()[-120:]


def _run_json(cmd: list[str], failures: list[str], label: str, timeout: int = 20, redact_stderr: bool = False):
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        failures.append(f"{label}: UNAVAILABLE (timeout {timeout}s)")
        return None
    if proc.returncode != 0:
        if redact_stderr:
            # Support collector stderr can carry customer text: fixed text here, raw in diagnostics.
            _support_diagnostic(f"exit {proc.returncode}", proc.stderr)
            failures.append(f"{label}: fetch failed (exit {proc.returncode})")
        else:
            failures.append(f"{label}: rc={proc.returncode} {_child_failure_reason(proc)}")
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        failures.append(f"{label}: invalid JSON")
        return None


def lane_event_actions(slots_doc, authoritative=True):
    if not authoritative or not isinstance(slots_doc, dict):
        return []
    return [f"{'HIGH ' if e.get('severity') == 'high' else ''}{e.get('threshold')} slot {e.get('slot')} issue #{e.get('issue')} PR {e.get('pr') or 'none'} age {e.get('age_minutes')}m commits {e.get('commit_count') if e.get('commit_count') is not None else 'unknown'}"
            for e in slots_doc.get('lane_events', []) if isinstance(e, dict)]


def structured_pm_actions(prs, slot_actions, slots, mode, slots_authoritative):
    return [a for r in (prs or []) for a in r.get("actions") or []] if mode == "1h" else []


def _fetch_slots(url: str = MOP_SLOTS_URL, timeout: int = 5):
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # GET only
            doc = json.loads(resp.read())
    except Exception:
        return None
    slots = doc.get("slots", []) if isinstance(doc, dict) else doc
    base = url.rsplit("/slots", 1)[0]
    for s in slots:
        if not s.get("occupied") or s.get("assigned_at") or not s.get("issue"):
            continue
        try:
            q = f"{base}/events?slot={s['slot']}&type=assignment_effect_projection_completed&limit=50"
            with urllib.request.urlopen(q, timeout=timeout) as resp:
                s["lane_started_at"] = lane_start_from_events(json.loads(resp.read()).get("events", []), s["issue"])
        except Exception:
            pass
    return doc


CLEANUP_STATUS = Path("/tmp/stale-process-cleanup-status.json")


def _priority_inversion_worker(selector_path: str, slots_doc: dict | list | None, timeout: int) -> list[str]:
    spec = importlib.util.spec_from_file_location("ready_pool_select", selector_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("priority selector unavailable")
    rps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rps)
    slots = slots_doc.get("slots", []) if isinstance(slots_doc, dict) else (slots_doc or [])
    # Bound each dependency read as well as the worker's outer deadline.
    graphql_http = rps.graphql_http

    def bounded_graphql(*args, **kwargs):
        kwargs['timeout'] = min(kwargs.get('timeout', 20), 20)
        return graphql_http(*args, **kwargs)

    rps.graphql_http = bounded_graphql
    issues = rps.load_open_issues(timeout=min(timeout, 60))
    prio = {int(i["number"]): rps.priority_rank({l["name"] for l in i.get("labels") or []}, i.get("body") or "")
            for i in issues}
    # Match the selector's batched native-dependency path; without this shared
    # cache ranking falls back to one REST subprocess per candidate.
    cache = {}
    rps.prefetch_native(rps.native_candidates(issues, []), cache, persist=False)
    return rps.priority_inversions(slots, prio, rps.rank_candidates(issues, cache=cache))


def priority_inversion_flags(slots_doc, failures: list[str], timeout: int = COLLECTOR_TIMEOUTS["priority-inversion"],
                             selector_path: Path | None = None) -> list[str] | None:
    """Run load and dependency ranking in a killable process under one wall-clock deadline."""
    import signal

    selector_path = selector_path or Path.home() / ".claude/scripts/ready_pool_select.py"
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--priority-inversion-worker", str(selector_path), str(timeout)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    slots = slots_doc.get("slots", []) if isinstance(slots_doc, dict) else (slots_doc or [])
    try:
        stdout, _ = proc.communicate(input=json.dumps(slots), timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError("priority worker failed")
        result = json.loads(stdout)
        if not isinstance(result, list) or any(not isinstance(flag, str) for flag in result):
            raise ValueError("invalid priority worker response")
        return result
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        failures.append(f"priority-inversion: UNAVAILABLE (timeout {timeout}s; ready_pool_select.load_open_issues/rank_candidates GraphQL candidate and dependency lookups)")
        return None
    except Exception as exc:  # noqa: BLE001 - heartbeat must still post
        failures.append(f"priority-inversion: {type(exc).__name__}")
        return None


def cleanup_status_alert(path: Path = CLEANUP_STATUS) -> str | None:
    """'stale-process-cleanup REFUSED: <reason>' when the last run refused or errored."""
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or not (doc.get("refused") or doc.get("error")):
        return None
    return f"stale-process-cleanup REFUSED: {doc.get('reason') or 'unknown'}"


def _load(path: str | None):
    return json.loads(Path(path).read_text()) if path else None


def collector_success(value) -> bool:
    """Never refresh last-good timestamps with a sentinel or a partial failure."""
    if value is None:
        return False
    if isinstance(value, dict):
        return (not value.get("error") and not value.get("failures")
                and not value.get("cached") and not value.get("incomplete")
                and value.get("cache_age_min") is None)
    if isinstance(value, str):
        return not any(token in value.lower() for token in ("unavailable", "unknown", "(as of ", "(stale,"))
    return True


def store_observation(path, value, at):
    """Serialize compare-and-replace so older invocations cannot overwrite newer data."""
    import fcntl
    import tempfile
    if not collector_success(value):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            current = json.loads(path.read_text())
            if current["at"] >= at:
                return
        except (OSError, ValueError, KeyError, TypeError):
            pass
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
            json.dump({"at": at, "value": value}, f)
            tmp = f.name
        os.replace(tmp, path)


class CollectorUnavailable(RuntimeError):
    """A collector failed with a named reason that parallel_collect should report verbatim."""


def parallel_collect(jobs, wall_cap=COMPOSE_COLLECTOR_BUDGET, cache_dir=HOURLY_CACHE):
    """Daemon workers cannot extend the report deadline; only the coordinator caches.

    Jobs must bound their own subprocess calls. Late results are never cached or
    rendered, and a cached value's timestamp is never advanced on a failed probe.
    """
    import queue
    import tempfile
    import time
    inbox = queue.Queue()
    deadline = monotonic() + wall_cap
    results, stale = {}, {}
    observed = {}

    def work(name, collect):
        try:
            value = collect()
            inbox.put((name, value, None, time.time()))
        except Exception as exc:
            if isinstance(exc, CollectorUnavailable):
                inbox.put((name, None, str(exc)[:160], time.time()))
                return
            inbox.put((name, None, "timed out" if isinstance(exc, subprocess.TimeoutExpired) or "timeout" in str(exc).lower() or "timed out" in str(exc).lower() else type(exc).__name__, time.time()))

    for name, collect in jobs.items():
        threading.Thread(target=work, args=(name, collect), daemon=True).start()
    pending = set(jobs)
    while pending:
        try:
            name, value, error, at = inbox.get(timeout=max(0, deadline - monotonic()))
        except queue.Empty:
            break
        pending.remove(name)
        results[name] = (value, error)
        observed[name] = at
    for name in jobs:
        value, error = results.get(name, (None, "timed out"))
        # Do not fall back to a rendered PR list derived from the retired, contaminated raw cache.
        path = cache_dir / ("prs-v2.json" if name == "prs" else name + ".json")
        if name == "active":
            # A user count is a point-in-time reading: a failed live check never falls back to an older
            # sample shown as current (#16207). The row renders UNAVAILABLE (<reason>) instead.
            if collector_success(value):
                try:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    store_observation(path, value, observed[name])
                except OSError:
                    pass
                results[name] = value
            else:
                results[name] = {"unavailable_reason": error or "failed"}
            continue
        if name in {'mac-box', 'proxies', 'ci-selection', 'reminders'}:
            # Proxy observations must never fall back to legacy MoP/log caches.
            # Individual mac-box sources own their own caches. A CI selection line is rendered live or as
            # "unavailable (<reason>)": a last-good line would let a stale selection stand behind a live claim.
            # The expired-reminders line is the same: a cached "none" must never stand in for a failed read.
            results[name] = value
            continue
        if collector_success(value):
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                store_observation(path, value, observed[name])
            except OSError:
                pass  # A cache-write failure must not hide a good live result.
            results[name] = value
            continue
        reason = error or ("timed out" if "timeout" in str(value).lower() else "failed")
        try:
            cached = json.loads(path.read_text())
            age = time.time() - cached["at"]
            if not 0 <= age < CACHE_MAX_AGE or not collector_success(cached["value"]):
                raise ValueError("expired/invalid cache")
            value = cached["value"]
            at = datetime.fromtimestamp(cached["at"], IST).strftime("%H:%M")
            stale[name] = f" (as of {at}, live check {reason}; age {int(age // 60)}m)"
        except (OSError, ValueError, KeyError, TypeError):
            value = None
        results[name] = value
    return results, stale


HOURLY_CLAIM_ROOT = Path.home() / ".claude/hourly-heartbeat-posts"
_HOURLY_BUCKET_RE = re.compile(r"^\d{4}-\d{2}-\d{2}:\d{2}$")


def usage_sample_claim_ok(claim: str | None) -> bool:
    """True only for a live, unsent bucket claim made by the normal hourly wrapper (pm-hourly-post.sh).

    The wrapper creates <HOURLY_CLAIM_ROOT>/<YYYY-MM-DD:HH> with an atomic mkdir BEFORE it composes, and passes
    the path as --sample-usage-claim. A posted or uncertain bucket never reaches compose (the wrapper returns
    HOURLY_ALREADY_POSTED / HOURLY_POST_UNCERTAIN first), and a claim that already holds a receipt or errors file
    means the Slack send started, so it never authorizes another sample. No claim, a path outside the claim root,
    a non-bucket name, or a sent claim all mean: do not sample (renderers then consume the cache only).
    """
    if not claim:
        return False
    path = Path(claim)
    if path.parent != HOURLY_CLAIM_ROOT or not _HOURLY_BUCKET_RE.match(path.name):
        return False
    try:
        return path.is_dir() and not (path / "receipt").exists() and not (path / "errors").exists()
    except OSError:
        return False


def hourly_usage_job(py, failures: list[str], claim: str | None):
    """The one usage sampler. Appends usage-snapshots.jsonl and returns the account lines.

    Reachable only from the claimed normal 1h producer: collect_hourly registers this job only when
    usage_sample_claim_ok(claim), and run() re-checks the claim immediately before the single Popen below.
    Timed-out or empty output raises, so parallel_collect never caches a partial reading
    and a failed hour keeps the previous successful sample with its original timestamp.
    """
    def run():
        if not usage_sample_claim_ok(claim):
            failures.append("usage: sampling refused, no live hourly bucket claim")
            raise RuntimeError("usage sampling requires the claimed hourly producer")
        try:
            proc = subprocess.Popen([py, str(USAGE_SNAPSHOT_SCRIPT)], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, errors="replace")
            try:
                out, _err = proc.communicate(timeout=COLLECTOR_TIMEOUTS["usage"])
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise RuntimeError(f"usage-snapshot timed out after {COLLECTOR_TIMEOUTS['usage']}s")
        except RuntimeError as exc:
            failures.append(f"usage: {exc}")
            raise
        except Exception as exc:
            failures.append(f"usage: usage-snapshot {type(exc).__name__}")
            raise
        lines = [ln for ln in (out or "").splitlines() if ln.strip()]
        if not lines:
            failures.append(f"usage: usage-snapshot rc={proc.returncode}, no account lines")
            raise RuntimeError("usage-snapshot produced no lines")
        return lines
    return run


def read_hourly_usage(now_ts: float | None = None) -> tuple[list[str] | None, str | None]:
    """3h reader: the 1h producer's last successful usage sample, if it is within the freshness bound."""
    now_ts = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
    try:
        cached = json.loads((HOURLY_CACHE / "1h" / "usage.json").read_text())
        sampled_at = float(cached["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, "no hourly usage sample"
    age = now_ts - sampled_at
    if age >= USAGE_SAMPLE_MAX_AGE or age < 0:
        return None, f"last usage sample {max(0, int(age // 60))}m old"
    lines = cached.get("value")
    if not isinstance(lines, list) or not lines:
        return None, "hourly usage sample empty"
    return [str(ln) for ln in lines], None


def collect_hourly(args, py, hours, now, failures):
    """Independent network probes start together; dependencies remain in their worker."""
    def json_job(name, cmd):
        def run():
            errors = []
            value = _run_json(cmd, errors, name, COLLECTOR_TIMEOUTS[name])
            if errors:
                failures.extend(errors)
                raise CollectorUnavailable("; ".join(errors))
            return value
        return run

    def slots_job():
        return _load(args.slots_json) if args.slots_json else _fetch_slots()

    def priority_job():
        slots = slots_job()
        return priority_inversion_flags(slots, [], timeout=COLLECTOR_TIMEOUTS["priority-inversion"]) if slots is not None else None

    jobs = {
        "axiom": json_job("axiom", [py, str(AXIOM_REPORT), "--hours", hours, "--errors-by-code", "--compare"]),
        "prs": json_job("pr-open-snapshot", [py, str(SCRIPTS / "pr-open-snapshot.py")]),
        "decisions": lambda: _load(args.decisions_json) if args.decisions_json else read_decisions(PM_OPS_DB, now),
        "agents": lambda: _load(args.agents_json) if args.agents_json else read_agents(PM_PROJECT, now),
        "remote-boxes": lambda: remote_boxes_line(timeout=COLLECTOR_TIMEOUTS["remote-boxes"]),
        "mac-box": mac_box_stats,
        "pending-github": lambda: pending_github(timeout=COLLECTOR_TIMEOUTS["pending-github"]),
        "proxies": lambda: zero_progress_enrich(read_proxies(now), now),
        "ci-selection": lambda: ci_selection_line(timeout=COLLECTOR_TIMEOUTS["ci-selection"]),
        "reminders": lambda: expired_reminders_line(timeout=COLLECTOR_TIMEOUTS["reminders"]),
    }
    # Hourly producer for usage/quota (appends usage-snapshots.jsonl before the 1h burn read). Registered ONLY for the
    # claimed normal producer (pm-hourly-post.sh passes --sample-usage-claim after its atomic bucket mkdir). Bare CLI
    # runs, saved-input renders, posted/uncertain buckets and the 3h path leave it out and read the cache only
    # (CTO REVISE C0ALZJHGE49 thread 1794753780.694859, ts 1794756599.261169).
    if usage_sample_claim_ok(getattr(args, "sample_usage_claim", None)):
        jobs["usage"] = hourly_usage_job(py, failures, args.sample_usage_claim)
    for key, path in (("axiom", args.axiom_json), ("prs", args.prs_json)):
        if path:
            jobs[key] = lambda path=path: _load(path)
    if not args.no_active_users:
        jobs["active"] = (lambda: _load(args.active_json)) if args.active_json else json_job("active-users", [py, str(AXIOM_REPORT), "--hours", hours, "--active-users"])
    # Error mapping depends only on Axiom, not on any of the slow GitHub probes.
    axiom_job = jobs["axiom"]
    ready = threading.Event()
    axiom_result = [None]
    def axiom_with_signal():
        try:
            axiom_result[0] = axiom_job()
            return axiom_result[0]
        finally:
            ready.set()
    jobs["axiom"] = axiom_with_signal
    def mapping_job():
        if args.map_json:
            return _load(args.map_json)
        if not ready.wait(COLLECTOR_TIMEOUTS["axiom"]):
            return None
        if axiom_result[0] is None:
            return None
        rows = axiom_result[0].get("top", [])
        codes = [a for row in rows for a in ("--code", row["code"])]
        if any(r.get("code") == "save_failed_client_exception" for r in axiom_result[0].get("all_codes", [])) and "save_failed_client_exception" not in codes:
            codes += ["--code", "save_failed_client_exception"]
        return json_job("error-map", [py, str(SCRIPTS / "heartbeat-error-map.py"), *codes])() if codes else {}
    jobs["map"] = mapping_job
    return parallel_collect(jobs, cache_dir=HOURLY_CACHE / args.mode)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compose the 3h/1h heartbeat post (prints, never posts)")
    parser.add_argument("--mode", choices=("3h", "1h"), default="3h")
    parser.add_argument("--axiom-json")
    parser.add_argument("--map-json")
    parser.add_argument("--support-json")
    parser.add_argument("--prs-json")
    parser.add_argument("--active-json")
    parser.add_argument("--no-active-users", action="store_true")
    parser.add_argument("--slots-json")
    parser.add_argument("--decisions-json")
    parser.add_argument("--agents-json")
    parser.add_argument("--no-slots", action="store_true")
    parser.add_argument("--escalation", action="append", default=[], help="ladder-approved escalation line")
    parser.add_argument("--no-in-app", action="store_true")
    parser.add_argument("--save-inputs", help="directory to write collected inputs to")
    parser.add_argument("--sample-usage-claim", help="live hourly bucket claim dir; set only by pm-hourly-post.sh after its atomic mkdir. "
                        "Without it the 1h composer never runs the usage sampler")
    args = parser.parse_args()

    failures: list[str] = []
    now = datetime.now(timezone.utc)
    hourly, stale = collect_hourly(args, sys.executable, "1", now, failures) if args.mode == "1h" else ({}, {})
    decisions = hourly.get("decisions") if args.mode == "1h" else (_load(args.decisions_json) if args.decisions_json else read_decisions(PM_OPS_DB, now))
    agents = None
    if args.mode == "1h":
        agents = hourly.get("agents")
        if agents is None:
            failures.append("agents: transcripts unavailable")
    if decisions is None:
        failures.append("decisions: ledger unavailable")
    hours = "3" if args.mode == "3h" else "1"
    py = sys.executable
    axiom = hourly.get("axiom") if args.mode == "1h" else _load(args.axiom_json)
    if args.mode != "1h" and axiom is None and not args.axiom_json:
        axiom = _run_json(
            [py, str(AXIOM_REPORT), "--hours", hours, "--errors-by-code", "--compare"],
            failures, "axiom", COLLECTOR_TIMEOUTS["axiom"],
        )
    active = None
    if not args.no_active_users:
        active = hourly.get("active") if args.mode == "1h" else _load(args.active_json)
        if args.mode != "1h" and active is None and not args.active_json:
            active = _run_json([py, str(AXIOM_REPORT), "--hours", hours, "--active-users"], failures, "active-users", COLLECTOR_TIMEOUTS["active-users"])
    slots = None
    release_seen = None
    mapping_doc = hourly.get("map") if args.mode == "1h" else _load(args.map_json)
    if args.mode != "1h" and mapping_doc is None and axiom:
        codes = three_hour_map_args(axiom)
        if any(r.get("code") == "save_failed_client_exception" for r in axiom.get("all_codes", [])) and "save_failed_client_exception" not in codes:
            codes += ["--code", "save_failed_client_exception"]
        mapping_doc = _run_json([py, str(SCRIPTS / "heartbeat-error-map.py"), *codes], failures, "error-map", COLLECTOR_TIMEOUTS["error-map"]) if codes else {}
    mapping_doc = mapping_doc or {}
    failures += mapping_doc.get("failures", [])
    support = None
    if args.mode == "3h":
        support = _load(args.support_json)
        if support is None and not args.support_json:
            cmd = [py, str(SCRIPTS / "support-inbox-snapshot.py"), "--hours", hours]
            if args.no_in_app:
                cmd.append("--no-in-app")
            support = _run_json(cmd, failures, "support", COLLECTOR_TIMEOUTS["support"], redact_stderr=True)
        if support:
            failures += support_failures(support)
    prs = hourly.get("prs") if args.mode == "1h" else _load(args.prs_json)
    if args.mode != "1h" and prs is None and not args.prs_json:
        prs = _run_json([py, str(SCRIPTS / "pr-open-snapshot.py")], failures, "pr-open-snapshot", COLLECTOR_TIMEOUTS["pr-open-snapshot"])
        # The snapshot already supplies direct PR actions. Routine PR progress
        # does not create a second queue in the obligations ledger.

    priority_flags = []
    # Historical status is useful; historical authorization is not.
    if "prs" in stale:
        prs = [dict(r, actions=[], next="live head recheck required") for r in prs]
    pm_actions = structured_pm_actions(prs, [], None, args.mode, False)

    if args.save_inputs:
        out = Path(args.save_inputs)
        out.mkdir(parents=True, exist_ok=True)
        for name, value in (("axiom", axiom), ("map", mapping_doc), ("support", support), ("prs", prs), ("active", active), ("slots", slots), ("actions", pm_actions), ("decisions", decisions), ("agents", agents)):
            (out / f"{name}.json").write_text(json.dumps(value, indent=2))

    # Usage is sampled once per hour, only by the claimed normal 1h producer (collect_hourly with a live
    # --sample-usage-claim). Unclaimed 1h renders read that cache and never run the collector.
    # 3h no longer renders Claude/Codex usage, so it must not sample it or
    # append a usage failure to _Ops:_ (Rajiv ts 1794919016.184639).
    usage_lines = None
    usage_error = None
    email_doc = None
    if args.mode == "3h":
        try:
            ep = subprocess.run([py, str(Path(__file__).with_name("email-digest.py")), "--hours", "3", "--json"], capture_output=True, text=True, errors="replace", timeout=COLLECTOR_TIMEOUTS["email"])
            email_doc = json.loads(ep.stdout)
        except Exception as exc:
            failures.append(f"email: {type(exc).__name__}")
    # Tracked features and issue lifecycle moved to their own thread replies
    # (tracked-features-report.py / issue-lifecycle-report.py, invoked by slack-send.sh
    # after the Hourly parent, like pr-status-report.py). Rajiv C0ALZJHGE49
    # thread 1793116023.781399, ts 1793118979.539329.
    unblockable = None
    tracked = None
    langsmith = None  # LangSmith ingest dropped from the hourly (Rajiv ts 1792806414.519859)
    burn = hourly_burn(datetime.now(timezone.utc)) if args.mode == "1h" else None
    pace = (pace_table(datetime.now(timezone.utc), persist=usage_sample_claim_ok(args.sample_usage_claim),
                       sampled=not any(f.startswith("usage:") for f in failures), ultra=True)
            if args.mode == "1h" else None)
    memory_line = None
    if args.mode == "1h":
        # Arm only on the claimed hourly producer. A bare compose, a saved-input
        # render and the 3h path stay dry-run and never POST /exit-pending.
        try:
            memory_line = claude_memory_line(
                arm=usage_sample_claim_ok(getattr(args, "sample_usage_claim", None))
                and os.environ.get("MOP_PM_RSS_EXIT_ARM", "1") != "0",
                now=datetime.now(timezone.utc),
            )
        except Exception as exc:
            failures.append(f"claude-rss: {type(exc).__name__}")
            memory_line = "*Claude RSS:* UNAVAILABLE"
    opencode = None
    if args.mode == "1h":
        # Read-only counts; opencode_line never raises, this is only the last backstop.
        try:
            opencode = opencode_line(datetime.now(timezone.utc))
        except Exception as exc:
            failures.append(f"opencode-go: {type(exc).__name__}")
            opencode = "*OpenCode Go:* UNAVAILABLE"
    sarvam = None
    if args.mode == "1h":
        # sarvam_line never raises; --record only from the claimed normal hourly producer (same
        # single-writer gate as the usage sampler: unclaimed/dry renders stay read-only).
        try:
            sarvam = sarvam_line(record=usage_sample_claim_ok(getattr(args, "sample_usage_claim", None)))
        except Exception as exc:
            failures.append(f"sarvam-tf: {type(exc).__name__}")
            sarvam = "*Sarvam TF:* UNAVAILABLE"
    report = compose(
        args.mode, datetime.now(timezone.utc), axiom, mapping_doc.get("mapping", {}), prs,
        support=support, failures=failures, escalations=args.escalation,
        active=active, include_active=not args.no_active_users,
        slots=slots, include_slots=not args.no_slots, release_seen=release_seen,
        slots_authoritative=not ({"slots", "priority"} & stale.keys()),
        usage_lines=usage_lines, usage_error=usage_error, cleanup_alert=cleanup_status_alert(),
        email_doc=email_doc, decisions=decisions, agents=agents, langsmith=langsmith, unblockable=unblockable, tracked=tracked,
        priority_flags=priority_flags,
        priority_unavailable=(f"UNAVAILABLE (timeout {COLLECTOR_TIMEOUTS['priority-inversion']}s)" if priority_flags is None else None),
        remote_boxes=((hourly.get("remote-boxes") or "*Remote boxes:* UNAVAILABLE (no recent successful probe)")
                      + "\n" + (hourly.get("mac-box") or {}).get("line", "• Mac test box: UNKNOWN (collector deadline)")) if args.mode == "1h" else None,
        pending_actions=(pending_obligations(PM_OPS_DB, now), hourly.get("pending-github") or {"error": "UNAVAILABLE (no recent successful probe)"}) if args.mode == "1h" else None,
        proxies=hourly.get("proxies") if args.mode == "1h" else None,
        burn=burn, pace=pace, memory=memory_line, opencode=opencode,
        spark=spark_cap_line() if args.mode == "1h" else None,
        sarvam=sarvam,
        ci_selection=hourly.get("ci-selection") if args.mode == "1h" else None,
        expired_reminders=hourly.get("reminders") if args.mode == "1h" else None,
    )
    labels = {"axiom": "*Axiom errors", "active": "*Active users", "prs": "open non-draft PRs",
              "slots": "*Slots", "priority": "*Slots",
              "remote-boxes": "*Remote boxes:", "pending-github": "*Pending PM actions:",
              "agents": "*Agents", "decisions": "*Decisions pending", "proxies": "*Proxies",
              "map": "*Axiom errors"}
    lines = report.splitlines()
    for name, note in stale.items():
        for i, line in enumerate(lines):
            if labels.get(name, "\0") in line and not line.startswith("*Hourly"):
                lines[i] += note
                break
    print(cap_lines("\n".join(lines)))
    if pm_actions:
        print("ACTIONS:" + json.dumps(pm_actions), file=sys.stderr)
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--priority-inversion-worker":
        try:
            worker_slots = json.load(sys.stdin)
            result = _priority_inversion_worker(sys.argv[2], worker_slots, float(sys.argv[3]))
            print(json.dumps(result))
            raise SystemExit(0)
        except Exception as exc:
            print(f"priority worker failed: {type(exc).__name__}", file=sys.stderr)
            raise SystemExit(1)
    sys.exit(main())


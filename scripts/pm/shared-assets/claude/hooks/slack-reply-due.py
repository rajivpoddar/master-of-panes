#!/usr/bin/env python3
"""PM stop check: block while recent Slack threads still need a PM reply.

Rajiv 2026-10-24, DM D0AMF0XE6TS thread 1792823495.471589 ("add a pm stop hook that
checks all recent slack threads that need an update and blocks till replies are
posted"; ts 1792823741.932929 "do it. we don't have to do anythign for new signups").

A thread is due when an inbound message in the window has no later PM (outbound)
message in the same thread, nor in any thread mentioning the same #PR/#issue.
Skips: PM's own posts, pure acks, signup bot, CTO FYI/terminal receipts that do
not address PM, alert replies inside threads, and reasoned entries in the skip
file. A skip matches on "key" ("channel:thread_ts") OR on channel plus
thread_ts/thread (the shape PM actually appends). This check is advisory:
it never blocks Stop (rule 50; 2026-12-01 self-clear wedge).
Usage: slack-reply-due.py [--dry-run] [--hours N]
"""
import json, os, re, sqlite3, sys, time

DB = os.environ.get("SLACK_BRIDGE_DB", "/Users/rajiv/Downloads/projects/tmux-slack-bridge/bridge.db")
SKIP = os.path.expanduser(os.environ.get(
    "SLACK_REPLY_SKIP", "~/.claude/projects/-Users-rajiv-Downloads-projects-heydonna-app/state/slack-reply-skip.jsonl"))
PM_ID = "U0ALEAYCAUT"
GRACE_S = 180
ACK = re.compile(r"^\s*(ok(ay)?|k|thanks?|thank you|ty|will do\.?|done\.?|cool|great|nice|got it|noted|👍|lgtm)\s*[.!]*\s*$", re.I)
CTO_RECEIPT = re.compile(r"(COMPLETE|MERGED|APPROVE|PARTIAL_EVIDENCE|TL;DR: .{0,80}merged|Read-only result)", re.I)
REF = re.compile(r"#(\d{4,6})\b")


SLACK_TS = re.compile(r"\d{10}\.\d{6}")


def skip_identities(row):
    """Reasoned skip only. Accept key, or channel plus a Slack thread id."""
    if not isinstance(row, dict) or not str(row.get("reason") or "").strip():
        return set()
    found = set()
    key = str(row.get("key") or "").strip()
    if key:
        found.add(key)
    channel = str(row.get("channel") or "").strip()
    if not channel:
        return found
    for field in ("thread_ts", "thread", "ts"):
        thread = str(row.get(field) or "").strip()
        if SLACK_TS.fullmatch(thread):
            found.add(f"{channel}:{thread}")
    return found


def load_skips():
    keys = set()
    try:
        with open(SKIP) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                keys.update(skip_identities(row))
    except OSError:
        pass
    return keys


def needs_reply(user, body, is_root):
    text = (body or "").strip()
    if not text or user == "slack-send.sh":
        return False
    if ACK.match(text):
        return False
    if user.startswith("bot:") and "New signup" in text:
        return False
    if user == "HeyDonna Alerts":
        return is_root and "New signup" not in text
    if user == "Abhijit CTO":
        addressed = f"<@{PM_ID}>" in text or "PM next" in text or "Next PM action" in text
        if CTO_RECEIPT.search(text[:200]) and not addressed:
            return False
        return addressed or "?" in text[-300:]
    return True


def due_threads(hours=6.0, now=None):
    now = now or time.time()
    since = now - hours * 3600
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = db.execute(
        "select channel_id, ts, thread_ts, user_name, direction, body from messages where cast(ts as real) > ?",
        (since - 3600,)).fetchall()
    last_out, ref_out = {}, {}
    for ch, ts, th, user, direction, body in rows:
        if direction != "outbound":
            continue
        t = float(ts)
        key = (ch, th or ts)
        last_out[key] = max(last_out.get(key, 0.0), t)
        for ref in REF.findall(body or ""):
            ref_out[ref] = max(ref_out.get(ref, 0.0), t)
    skips = load_skips()
    due = {}
    for ch, ts, th, user, direction, body in rows:
        t = float(ts)
        if direction != "inbound" or t < since or now - t < GRACE_S:
            continue
        key = (ch, th or ts)
        idents = {f"{ch}:{key[1]}", f"{ch}:{ts}"}
        if th:
            idents.add(f"{ch}:{th}")
        if idents & skips or last_out.get(key, 0.0) > t:
            continue
        if not needs_reply(user or "", body, is_root=(not th or th == ts)):
            continue
        refs = REF.findall(body or "")
        if refs and all(ref_out.get(r, 0.0) > t for r in refs):
            continue
        prev = due.get(key)
        if prev is None or t > prev[0]:
            due[key] = (t, user, (body or "").strip().replace("\n", " ")[:80])
    return sorted(((v[0], k[0], k[1], v[1], v[2]) for k, v in due.items()))


def main():
    dry = "--dry-run" in sys.argv
    hours = 6.0
    if "--hours" in sys.argv:
        hours = float(sys.argv[sys.argv.index("--hours") + 1])
    try:
        items = due_threads(hours)
    except Exception as e:  # never wedge the PM on a bridge read error
        print(json.dumps({"reason": f"slack-reply-due: bridge read failed ({type(e).__name__})"}))
        return 0
    now = time.time()
    lines = [f"{ch}:{thr} {user} {int((now - t) / 60)}m ago: {text}" for t, ch, thr, user, text in items]
    if dry:
        print("\n".join(lines) + f"\nTOTAL {len(items)}")
        return 0
    if items:
        top = "; ".join(lines[:5])
        # Advisory only. A due thread must not refuse Stop; PM records a skip or replies when it can.
        print(json.dumps({"continue": True, "reason":
            f"[SLACK_REPLY_DUE] {len(items)} Slack thread(s) still need a PM reply (advisory; Stop is not blocked). "
            f"Post with slack-send.sh -c <ch> -t <thread> -f < file, or record a reasoned skip "
            f"(key or channel+thread_ts) in state/slack-reply-skip.jsonl: {top}"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

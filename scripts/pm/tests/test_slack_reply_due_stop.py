"""SLACK_REPLY_DUE honours reasoned skips and never blocks Stop.

Skip records are the live shapes: {"key", "reason"} and
{"channel", "thread_ts", "reason"} with no key (2026-12-01).
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
HOOK = ROOT / "scripts/pm/shared-assets/claude/hooks/slack-reply-due.py"


def build_db(path: Path, *, channel: str, thread: str, body: str) -> None:
    now = time.time() - 1000
    with sqlite3.connect(path) as con:
        con.execute(
            "CREATE TABLE messages (channel_id TEXT, ts TEXT, thread_ts TEXT, "
            "user_name TEXT, direction TEXT, body TEXT)"
        )
        con.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?)",
            (channel, f"{thread}", thread, "Abi", "inbound", body),
        )
        # Keep the row inside the window even if the thread id is not 'now'.
        con.execute("UPDATE messages SET ts=?", (f"{now:.6f}",))


def run(tmp_path: Path, db: Path, skip: Path, hours: str = "6") -> dict:
    result = subprocess.run(
        [sys.executable, str(HOOK), "--hours", hours],
        env={
            "SLACK_BRIDGE_DB": str(db),
            "SLACK_REPLY_SKIP": str(skip),
            "PATH": "/usr/bin:/bin",
        },
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return {}
    return json.loads(lines[-1])


def test_channel_thread_skip_without_key_is_honoured_and_stop_is_not_blocked(tmp_path):
    channel, thread = "C0ALZJHGE49", "1796116818.130409"
    db = tmp_path / "bridge.db"
    build_db(db, channel=channel, thread=thread, body="please reply on the merge ask")
    skip = tmp_path / "slack-reply-skip.jsonl"
    skip.write_text(json.dumps({
        "channel": channel,
        "thread_ts": thread,
        "reason": "Alerts notice handled in its own flow; no thread reply needed",
        "at": "2026-12-01T13:06:30.171Z",
        "by": "pm",
    }) + "\n")
    decision = run(tmp_path, db, skip)
    assert decision.get("decision") != "block"
    assert "SLACK_REPLY_DUE" not in json.dumps(decision)


def test_key_skip_still_matches_and_unskipped_thread_is_advisory(tmp_path):
    channel, thread = "C0ALZJHGE49", "1796116818.130409"
    db = tmp_path / "bridge.db"
    build_db(db, channel=channel, thread=thread, body="please reply on the merge ask")
    skip = tmp_path / "slack-reply-skip.jsonl"
    skip.write_text("")
    due = run(tmp_path, db, skip)
    assert due.get("decision") != "block"
    assert due.get("continue") is True and "[SLACK_REPLY_DUE]" in due.get("reason", "")
    skip.write_text(json.dumps({
        "key": f"{channel}:{thread}",
        "reason": "already handled",
    }) + "\n")
    cleared = run(tmp_path, db, skip)
    assert cleared.get("decision") != "block"
    assert "SLACK_REPLY_DUE" not in json.dumps(cleared)


def test_skip_without_reason_does_not_suppress(tmp_path):
    channel, thread = "C0ALZJHGE49", "1796116818.130409"
    db = tmp_path / "bridge.db"
    build_db(db, channel=channel, thread=thread, body="please reply on the merge ask")
    skip = tmp_path / "slack-reply-skip.jsonl"
    skip.write_text(json.dumps({"channel": channel, "thread_ts": thread}) + "\n")
    due = run(tmp_path, db, skip)
    assert due.get("decision") != "block"
    assert due.get("continue") is True and channel in due.get("reason", "")


def test_iso_timestamp_field_is_not_a_thread_id(tmp_path):
    channel, thread = "C0ALZJHGE49", "1796116818.130409"
    db = tmp_path / "bridge.db"
    build_db(db, channel=channel, thread=thread, body="please reply on the merge ask")
    skip = tmp_path / "slack-reply-skip.jsonl"
    skip.write_text(json.dumps({
        "channel": channel,
        "ts": "2026-11-08T10:40:16Z",
        "reason": "not this thread",
    }) + "\n")
    due = run(tmp_path, db, skip)
    assert due.get("continue") is True and "[SLACK_REPLY_DUE]" in due.get("reason", "")

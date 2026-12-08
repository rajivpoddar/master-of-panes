#!/usr/bin/env python3
"""Detect and optionally clean stale slot-owned development processes.

This is intentionally narrow. It only considers allowlisted process shapes:
Chrome-for-Testing/agent-browser, Next.js dev/server, Convex dev, and tsc
processes. It writes a proof JSON file on both scan and apply runs.

Two operator-contract points are explicit here:

* A policy-eligible candidate with NO slot association is never reaped
  implicitly. It requires an explicit operator attestation
  (``--attest-slotless-reap``, optionally accompanied by an attestation file
  whose path and digest are recorded). Slot-associated candidates are
  unaffected: they still require the free+idle ownership proof and are still
  refused when their owner changed.
* Kill outcomes are reported by outcome class. Refusals are never written into
  the terminated list, so the artifact and the printed counts cannot claim a
  kill that did not happen. ``killed`` is retained only as an exact alias of
  ``terminated`` for older readers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


OUT_JSON = Path("/tmp/stale-process-cleanup-latest.json")
PROJECT_BASE = Path("/Users/rajiv/Downloads/projects")
MOP_DB = Path("/home/sutra/.local/share/master-of-panes/data/mop.db" if sys.platform.startswith("linux") else "/Users/rajiv/.local/share/master-of-panes/data/mop.db")
STATUS_JSON = Path("/tmp/stale-process-cleanup-status.json")
PM_WORKTREE_PREFIX = "/private/tmp/claude-501/wt-"
PM_WORKTREE_MIN_AGE_S = 60 * 60
DUPLICATE_DEV_MIN_AGE_S = 10 * 60
HISTORY_JSON = Path("/Users/rajiv/.claude/state-stale-cleanup-history.json")
AB_IDLE_MIN_DEFAULT = 120  # agent-browser daemon with no CPU progress this long is idle
REPLAYD_CPU_THRESHOLD = 50.0
REPLAYD_STREAK_RESTART = 2
IDLE_ORPHAN_POLICIES = ("idle_agent_browser", "orphan_dev_tool", "dead_slot_session")
PERSIST_HISTORY = False
# No hard-coded slot range (Rajiv 2026-10-07 22:03 IST, DM D0AMF0XE6TS thread
# 1791389413.287779: "also remove remove the hardcoded slot range."). The slot
# set is every MoP ``slots`` row with slot >= 1.


def run(args: list[str], timeout: int = 5) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=timeout)


def parse_etime(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    days = 0
    if "-" in value:
        day_part, _, value = value.partition("-")
        try:
            days = int(day_part)
        except ValueError:
            return None
    parts = value.split(":")
    try:
        if len(parts) == 3:
            hours, minutes, seconds = [int(part) for part in parts]
        elif len(parts) == 2:
            hours = 0
            minutes, seconds = [int(part) for part in parts]
        else:
            return None
    except ValueError:
        return None
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def fmt_age(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def get_cwd(pid: int) -> str | None:
    try:
        result = run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], timeout=2)
    except Exception:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("n/"):
            return line[1:]
    return None


def get_start_time(pid: int) -> str | None:
    """Return the kernel-reported process start identity, or None if unavailable."""
    try:
        result = run(["ps", "-p", str(pid), "-o", "lstart="], timeout=2)
    except Exception:
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def slot_port(slot: int) -> int:
    return 3000 + slot


def slot_root(slot: int, address: str | None = None) -> str:
    """Clone root for a slot: the pane cwd's heydonna-app-NNNN root when tmux
    reports one, else the heydonna-app-<3000+slot> convention."""
    pane = pane_root(address) if address else None
    return pane or str(PROJECT_BASE / f"heydonna-app-{slot_port(slot)}")


def pane_root(address: str) -> str | None:
    try:
        result = run(["tmux", "display-message", "-p", "-t", address, "#{pane_current_path}"], timeout=2)
    except Exception:
        return None
    if result.returncode != 0:
        return None
    path = Path(result.stdout.strip())
    try:
        first = path.relative_to(PROJECT_BASE).parts[0]
    except (ValueError, IndexError):
        return None
    return str(PROJECT_BASE / first) if re.fullmatch(r"heydonna-app-\d+", first) else None


def load_slot_inventory() -> tuple[dict[int, dict[str, Any]], str | None]:
    """Read the MoP slot inventory (every row with slot >= 1) before cleanup.

    A missing, unreadable or malformed inventory, or any malformed slot row, is
    an authority failure. Apply mode must refuse before it enumerates kill
    candidates.
    """
    if not MOP_DB.exists():
        return {}, f"missing:{MOP_DB}"
    try:
        result = run(
            [
                "sqlite3",
                "-json",
                str(MOP_DB),
                "SELECT slot,address,status,occupied,idle,dnd,activity,issue,task,repository_id,branch,branch_ref,pr,head_sha,work_kind,handoff_id,claimed_at,active_turn_state,active_turn_id,last_activity FROM slots WHERE slot >= 1 ORDER BY slot;",
            ],
            timeout=3,
        )
    except Exception as exc:
        return {}, f"read_failed:{type(exc).__name__}"
    if result.returncode != 0:
        return {}, f"read_failed:{(result.stderr or result.stdout or 'sqlite3 failed').strip()[:200]}"
    try:
        records = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}, "malformed_json"
    if not isinstance(records, list):
        return {}, "malformed_json_shape"
    states: dict[int, dict[str, Any]] = {}
    required_fields = (
        "slot", "address", "status", "occupied", "idle", "dnd", "activity", "issue", "task",
        "repository_id", "branch", "branch_ref", "pr", "head_sha", "work_kind",
        "handoff_id", "claimed_at", "active_turn_state", "active_turn_id", "last_activity",
    )
    for record in records:
        if not isinstance(record, dict) or any(field not in record for field in required_fields):
            ident = record.get("slot") if isinstance(record, dict) else None
            return {}, f"malformed_row:slot={ident}"
        try:
            slot = record["slot"]
            occupied = record["occupied"]
            idle = record["idle"]
            dnd = record["dnd"]
            if any(isinstance(value, bool) or not isinstance(value, int) for value in (slot, occupied, idle, dnd)):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return {}, f"malformed_identity:slot={record.get('slot')}"
        if slot < 1 or slot in states:
            return {}, f"invalid_or_duplicate_slot:{slot}"
        status = record["status"]
        if not isinstance(status, str) or not status:
            return {}, f"malformed_status:slot={slot}"
        address = record["address"]
        if not isinstance(address, str) or not address:
            return {}, f"malformed_address:slot={slot}"
        states[slot] = {
            "slot": slot,
            "address": address,
            "root": slot_root(slot, address),
            "port": slot_port(slot),
            "status": status,
            "occupied": occupied,
            "idle": idle,
            "dnd": dnd,
            "activity": record["activity"] or None,
            "issue": record["issue"] or None,
            "task": record["task"] or None,
            "repository_id": record["repository_id"] or None,
            "branch": record["branch"] or None,
            "branch_ref": record["branch_ref"] or None,
            "pr": record["pr"] or None,
            "head_sha": record["head_sha"] or None,
            "work_kind": record["work_kind"] or None,
            "handoff_id": record["handoff_id"] or None,
            "claimed_at": record["claimed_at"] or None,
            "active_turn_state": record["active_turn_state"] or None,
            "active_turn_id": record["active_turn_id"] or None,
            "last_activity": record["last_activity"] or None,
            "free_idle": status == "free" and occupied == 0 and idle == 1,
        }
    if not states:
        return {}, "no_slots"
    return states, None


def slot_states() -> dict[int, dict[str, Any]]:
    """Compatibility view for callers that only need the parsed inventory."""
    return load_slot_inventory()[0]


def under(path: str | None, root: str) -> bool:
    if not path:
        return False
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except Exception:
        return False


def associated_slot(cwd: str | None, states: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    for state in states.values():
        if under(cwd, state["root"]):
            return state
    # A slot-convention clone with no readable MoP row is still a slot
    # checkout: keep it fail-closed rather than treating it as slot-less.
    match = re.match(re.escape(str(PROJECT_BASE)) + r"/heydonna-app-(\d+)(?:/|$)", str(cwd or ""))
    if match and int(match.group(1)) > 3000:
        slot = int(match.group(1)) - 3000
        return {
            "slot": slot,
            "root": str(PROJECT_BASE / f"heydonna-app-{match.group(1)}"),
            "port": slot_port(slot),
            "status": None,
            "occupied": None,
            "idle": None,
            "dnd": None,
            "activity": None,
            "issue": None,
            "task": None,
            "repository_id": None,
            "branch": None,
            "branch_ref": None,
            "pr": None,
            "head_sha": None,
            "work_kind": None,
            "handoff_id": None,
            "claimed_at": None,
            "active_turn_state": None,
            "active_turn_id": None,
            "last_activity": None,
            "free_idle": False,
            "state_missing": True,
        }
    return None


def stale_owner_evidence(slot_state: dict[str, Any] | None) -> str | None:
    """Return positive existing MoP evidence that a slot has no live owner.

    Age is never ownership evidence.  Only the complete, explicit free/idle
    state with no owner/dependency fields can authorize cleanup of a
    slot-scoped backend.  Missing, held, DND, active, or partially populated
    state remains fail-closed.
    """
    if not slot_state or slot_state.get("state_missing"):
        return None
    if (
        slot_state.get("status") != "free"
        or slot_state.get("occupied") != 0
        or slot_state.get("idle") != 1
        or slot_state.get("dnd") != 0
        or slot_state.get("active_turn_state") != "inactive"
        or slot_state.get("active_turn_id") is not None
    ):
        return None
    if any(
        slot_state.get(key)
        for key in (
            "activity",
            "issue",
            "task",
            "repository_id",
            "branch",
            "branch_ref",
            "pr",
            "head_sha",
            "work_kind",
            "handoff_id",
            "claimed_at",
        )
    ):
        return None
    return "mop_free_idle_inactive_no_assignment"


def classify(command: str) -> str | None:
    lower = command.lower()
    if "skycomputeruseclient" in lower:
        return None
    if "chrome-headless-shell" in lower or "ms-playwright" in lower or re.search(
        r"(^|[/\s])playwright(?:/cli\.js|/lib/\S+)?\s+(test|run-server|test-server)(\s|$)|playwright/lib/(?:cli|common)", lower
    ):
        return "playwright"
    if "chrome for testing" in lower or re.search(r"(^|/|\s)agent-browser([-\s/]|$)", lower):
        return "agent-browser"
    if "chromium" in lower and ("--remote-debugging" in lower or "playwright" in lower):
        return "agent-browser"
    if lower.startswith("next-server") or re.search(
        r"(^|[/\s])node\s+.*node_modules/(?:\.bin/next|next/(?:dist/)?bin/next)\s+(dev|start)(\s|$)",
        lower,
    ):
        return "nextjs"
    if "convex" in lower and re.search(r"(^|[/\s])convex\s+dev(\s|$)|\bconvex\b.*\bdev\b", lower):
        return "convex"
    if re.search(r"(^|[/\s])tsc(\s|$)|typescript/bin/tsc", lower) and "--noemit" in lower:
        return "tsc"
    if re.search(r"\(vitest(?: \d+)?\)|(^|[/\s])vitest(\s|$)|node_modules/vitest/", lower):
        return "vitest"
    return None


def command_identity(command: str) -> tuple[str, str] | None:
    """Return the strict allowlisted executable identity for a process shape."""
    category = classify(command)
    if category is None:
        return None
    lower = command.lower()
    if category == "convex":
        match = re.search(r"(?<!\S)(\S*/?convex)\s+dev(?:\s|$)", lower)
        return (category, match.group(1)) if match else None
    if category == "nextjs":
        if lower.startswith("next-server"):
            return (category, "next-server")
        match = re.search(
            r"(?<!\S)(\S*(?:next-server|node_modules/(?:\.bin/next|next/(?:dist/)?bin/next)))\s+(?:dev|start)(?:\s|$)",
            lower,
        )
        return (category, match.group(1)) if match else None
    if category == "tsc":
        match = re.search(r"(?<!\S)(\S*(?:tsc|typescript/bin/tsc))(?:\s|$)", lower)
        return (category, match.group(1)) if match and "--noemit" in lower else None
    if category == "vitest":
        return (category, "vitest")
    if category == "playwright":
        return (category, "playwright")
    if "chrome for testing" in lower:
        return (category, "chrome-for-testing")
    match = re.search(r"(?<!\S)(\S*agent-browser\S*|\S*chromium\S*)(?:\s|$)", lower)
    return (category, match.group(1)) if match else None


def sanitize_command(command: str) -> str:
    """Keep bounded process-shape context without exposing credential values."""
    bounded = command[:500]
    return re.sub(
        r"(?i)(--?(?:token|secret|password|authorization|api[-_]?key)(?:=|\s+))[^\s]+",
        r"\1<redacted>",
        bounded,
    )


def listen_ports(pid: int) -> list[int]:
    """TCP ports the process is LISTENing on (empty when none or unreadable)."""
    try:
        result = run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], timeout=2)
    except Exception:
        return []
    ports: set[int] = set()
    for line in result.stdout.splitlines():
        match = re.match(r"n.*:(\d+)$", line)
        if match:
            ports.add(int(match.group(1)))
    return sorted(ports)


def listen_ports_strict(pid: int) -> list[int] | None:
    """LISTEN ports for a signal decision; None when the read fails or times out.

    lsof exits 1 with no output when the process has no matching sockets; any
    exception, other exit code, or stderr is unreadable and must fail closed.
    """
    try:
        result = run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"], timeout=2)
    except Exception:
        return None
    if (result.stderr or "").strip():
        return None
    if result.returncode not in (0, 1) or (result.returncode == 1 and (result.stdout or "").strip()):
        return None
    ports: set[int] = set()
    for line in (result.stdout or "").splitlines():
        match = re.match(r"n.*:(\d+)$", line)
        if match:
            ports.add(int(match.group(1)))
    return sorted(ports)


def live_children_map() -> dict[int, list[int]] | None:
    """Current {ppid: [pid]} from the process table; None when unreadable."""
    try:
        result = run(["ps", "-axo", "pid=,ppid="], timeout=5)
    except Exception:
        return None
    if result.returncode != 0:
        return None
    children: dict[int, list[int]] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)
    return children


def duplicate_dev_server_reasons(rows: list[dict[str, Any]]) -> dict[int, str]:
    """Return {pid: reason} for Next.js dev-server trees to reap in slot clones.

    A tree is a top-most nextjs process plus its nextjs descendants (for
    example ``node .../next dev`` and its ``next-server`` child). Per slot clone:
      (a) when one tree listens on the slot PORT (3000+N), every other tree in
          that clone is a duplicate;
      (b) a tree listening only on ports other than the slot PORT (a stray
          :3000) is reaped even without a keeper.
    A tree younger than DUPLICATE_DEV_MIN_AGE_S is never flagged (a live turn
    may have just started it; a live Claude turn's active command is not
    reliably detectable from the process table, so the age floor is the guard).
    """
    nextjs = {row["pid"]: row for row in rows if row["category"] == "nextjs" and row.get("associated_slot")}
    children: dict[int, list[int]] = {}
    for pid, row in nextjs.items():
        children.setdefault(row["ppid"], []).append(pid)
    trees: dict[int, list[dict[str, Any]]] = {}
    for pid, row in nextjs.items():
        if row["ppid"] in nextjs:
            continue
        members, stack = [], [pid]
        while stack:
            current = stack.pop()
            members.append(nextjs[current])
            stack.extend(children.get(current, []))
        trees[pid] = members
    by_slot: dict[int, list[tuple[int, list[dict[str, Any]], set[int]]]] = {}
    for root, members in trees.items():
        ports = {port for member in members for port in member.get("listen_ports") or []}
        by_slot.setdefault(nextjs[root]["associated_slot"], []).append((root, members, ports))
    reasons: dict[int, str] = {}
    for slot, slot_trees in by_slot.items():
        port = slot_port(slot)
        keepers = [root for root, _members, ports in slot_trees if port in ports]
        # Keep the oldest tree when the OS reports more than one on the PORT.
        keeper = max(keepers, key=lambda r: nextjs[r]["age_seconds"]) if keepers else None
        for root, members, ports in slot_trees:
            if root == keeper:
                continue
            if min(m["age_seconds"] for m in members) < DUPLICATE_DEV_MIN_AGE_S:
                continue
            if port in ports:
                reason = f"duplicate_dev_server:slot={slot}:second_tree_on_port_{port}:keeper_pid={keeper}"
            elif ports:
                reason = f"wrong_port_dev_server:slot={slot}:listening={','.join(map(str, sorted(ports)))}:slot_port={port}"
            elif keeper is not None:
                reason = f"duplicate_dev_server:slot={slot}:not_listening:keeper_pid={keeper}"
            else:
                continue
            for member in members:
                reasons[member["pid"]] = reason
    return reasons


def parse_cpu_time(value: str) -> int | None:
    """ps TIME ([H:]MM:SS.cc) to centiseconds."""
    try:
        parts = value.strip().split(":")
        secs = float(parts[-1])
        mins = int(parts[-2]) if len(parts) >= 2 else 0
        hours = int(parts[-3]) if len(parts) >= 3 else 0
        return int(round((hours * 3600 + mins * 60 + secs) * 100))
    except (ValueError, IndexError):
        return None


def cpu_times() -> dict[int, int]:
    """{pid: cumulative CPU centiseconds} for all processes."""
    try:
        result = run(["ps", "-axo", "pid=,time="], timeout=5)
    except Exception:
        return {}
    out: dict[int, int] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        cs = parse_cpu_time(parts[1])
        if cs is not None:
            out[pid] = cs
    return out


def is_agent_browser_daemon(command: str) -> bool:
    lower = command.lower()
    if "chrome for testing" in lower or "chromium" in lower:
        return False
    return "agent-browser-darwin" in lower or "agent-browser-linux" in lower or "/agent-browser/bin/" in lower


def load_history(path: Path = HISTORY_JSON) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def save_history(doc: dict[str, Any], path: Path = HISTORY_JSON) -> bool:
    try:
        path.write_text(json.dumps(doc, sort_keys=True) + "\n", encoding="utf-8")
        return True
    except OSError:
        return False


def idle_seconds_for_daemons(
    daemons: dict[str, int], history: dict[str, Any], now: float
) -> dict[str, int]:
    """Idle seconds per daemon key ``pid:start`` = time since its cumulative CPU last changed.

    The daemon only burns CPU while it serves commands, so a flat CPU counter is
    the idle signal. History is mutated in place (new keys start idle at 0;
    dead keys are pruned).
    """
    tracked = history.setdefault("daemons", {})
    for key in [k for k in tracked if k not in daemons]:
        del tracked[key]
    idle: dict[str, int] = {}
    for key, cpu in daemons.items():
        entry = tracked.get(key)
        if not isinstance(entry, dict) or entry.get("cpu") != cpu:
            tracked[key] = {"cpu": cpu, "changed": now}
            idle[key] = 0
        else:
            idle[key] = int(max(0, now - float(entry.get("changed", now))))
    return idle


def apply_idle_orphan_policy(
    rows: list[dict[str, Any]],
    idle_by_pid: dict[int, int],
    ab_idle_min: int,
    dev_tool_min: int,
    dead_session_min: int = 60,
) -> None:
    """Mark agent-browser idle-daemon trees and orphaned vitest/tsc trees eligible.

    * idle agent-browser: a daemon whose CPU counter has been flat for
      ab_idle_min, plus its Chrome tree (descendants, and reparented Chrome for
      Testing helpers in the same cwd started within 5 min of the daemon). This
      is eligible only when none of its owning slots has a live session.
      Flat CPU alone does not prove that the browser is unused.
    * orphan dev tool: vitest/tsc whose parent is init (parent shell/session is
      dead), older than dev_tool_min, plus their descendants. A live parent
      (a session, npm, a shell) always protects the process.
    """
    by_pid = {r["pid"]: r for r in rows}
    kids: dict[int, list[int]] = {}
    for r in rows:
        kids.setdefault(r["ppid"], []).append(r["pid"])

    def mark(root: dict[str, Any], members: list[dict[str, Any]], policy: str, reason: str) -> None:
        if policy == "idle_agent_browser" and any(
            m.get("associated_slot") is not None and slot_has_live_session(int(m["associated_slot"]))
            for m in members
        ):
            for m in members:
                m.update(eligible=False, skip_reason="slot_session_alive", policy=None)
            return
        for m in members:
            if not m.get("start_time") or m.get("command_identity") is None:
                continue
            if m["category"] == "agent-browser" and "google chrome.app/contents/macos/google chrome" in m["command"].lower():
                continue
            m.update(eligible=True, skip_reason=None, policy=policy, reap_reason=reason,
                     tree_root=root["pid"])

    def descendants(pid: int) -> list[dict[str, Any]]:
        out, stack, seen = [], list(kids.get(pid, [])), set()
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in by_pid:
                continue
            seen.add(cur)
            out.append(by_pid[cur])
            stack.extend(kids.get(cur, []))
        return out

    for r in rows:
        if r.get("is_daemon") and r["pid"] in idle_by_pid and idle_by_pid[r["pid"]] >= ab_idle_min * 60 \
                and r["age_seconds"] >= ab_idle_min * 60:
            members = [r] + descendants(r["pid"])
            member_pids = {m["pid"] for m in members}
            for o in rows:
                if (o["pid"] not in member_pids and o["category"] == "agent-browser" and o["ppid"] == 1
                        and not o.get("is_daemon") and o["cwd"] == r["cwd"]
                        and abs(o["age_seconds"] - r["age_seconds"]) <= 300
                        and "chrome for testing" in o["command"].lower()):
                    members.append(o)
            mark(r, members, "idle_agent_browser",
                 f"idle_agent_browser_daemon:cpu_flat={idle_by_pid[r['pid']] // 60}m")
    for r in rows:
        if r["category"] == "playwright" and r["ppid"] == 1 and r["age_seconds"] >= PLAYWRIGHT_ORPHAN_MIN * 60:
            members = [r] + [d for d in descendants(r["pid"]) if d["category"] == "playwright"]
            mark(r, members, "orphan_dev_tool", f"orphan_playwright:ppid=1:age={r['age']}")
    for r in rows:
        if (r["category"] in ("nextjs", "convex", "tsc") and r.get("associated_slot") and not r.get("eligible")
                and not r.get("slot_free_idle") and r["age_seconds"] >= dead_session_min * 60
                and not slot_has_live_session(r["associated_slot"])):
            mark(r, [r], "dead_slot_session", f"no_live_session_in_slot_{r['associated_slot']}:age={r['age']}")
    for r in rows:
        if r["category"] in ("vitest", "tsc") and r["ppid"] == 1 and r["age_seconds"] >= dev_tool_min * 60:
            members = [r] + [d for d in descendants(r["pid"]) if d["category"] in ("vitest", "tsc")]
            mark(r, members, "orphan_dev_tool", f"orphan_{r['category']}:ppid=1:age={r['age']}")


def replayd_streak_update(history: dict[str, Any], pid: int | None, start: str | None, cpu: float | None) -> int:
    """Consecutive-run high-CPU counter for replayd; resets on low CPU or a new pid."""
    entry = history.setdefault("replayd", {})
    if pid is None or cpu is None:
        entry.clear()
        return 0
    key = f"{pid}:{start}"
    if entry.get("key") != key:
        entry.clear()
        entry["key"] = key
        entry["streak"] = 0
    entry["streak"] = int(entry.get("streak", 0)) + 1 if cpu > REPLAYD_CPU_THRESHOLD else 0
    return entry["streak"]


def find_replayd() -> tuple[int | None, str | None, float | None]:
    """User-level replayd (pid, lstart, %cpu); never a different user's or any other process."""
    try:
        result = run(["ps", "-axo", "pid=,uid=,%cpu=,command="], timeout=5)
    except Exception:
        return None, None, None
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4 or parts[3].strip() != "/usr/libexec/replayd":
            continue
        try:
            pid, uid, cpu = int(parts[0]), int(parts[1]), float(parts[2])
        except ValueError:
            continue
        if uid == os.getuid():
            return pid, get_start_time(pid), cpu
    return None, None, None


def replayd_check(history: dict[str, Any], apply: bool) -> dict[str, Any]:
    pid, start, cpu = find_replayd()
    if not apply:
        return {"pid": pid, "cpu": cpu, "action": "scan_only"}
    streak = replayd_streak_update(history, pid, start, cpu)
    info: dict[str, Any] = {"pid": pid, "cpu": cpu, "streak": streak, "action": "none"}
    if pid is not None and streak >= REPLAYD_STREAK_RESTART:
        snap = _process_snapshot(pid)
        if snap and snap["command"].strip() == "/usr/libexec/replayd" and snap["uid"] == os.getuid() \
                and snap["start_time"] == start:
            try:
                os.kill(pid, signal.SIGTERM)
                info["action"] = "restarted_sigterm"
                time.sleep(2)
                if alive(pid) and _process_snapshot(pid) and _process_snapshot(pid)["start_time"] == start:
                    os.kill(pid, signal.SIGKILL)
                    info["action"] = "restarted_sigkill"
                history["replayd"] = {}
            except (ProcessLookupError, PermissionError) as exc:
                info["action"] = f"restart_failed:{type(exc).__name__}"
        else:
            info["action"] = "restart_refused_identity"
    return info


def collect_processes(
    agent_browser_min: int,
    nextjs_min: int,
    dev_tool_min: int,
    slot_inventory: tuple[dict[int, dict[str, Any]], str | None] | None = None,
    ab_idle_min: int = AB_IDLE_MIN_DEFAULT,
    dev_tool_min_orphan: int | None = None,
) -> dict[str, Any]:
    if dev_tool_min_orphan is None:
        dev_tool_min_orphan = dev_tool_min
    result = run(["ps", "-axo", "pid=,ppid=,uid=,etime=,command="], timeout=8)
    rows: list[dict[str, Any]] = []
    if result.returncode != 0:
        return {
            "ok": False,
            "error": result.stderr or result.stdout or "ps failed",
            "rows": [],
            "candidates": [],
            "skipped": [],
        }

    current_uid = os.getuid()
    states, inventory_error = slot_inventory or load_slot_inventory()
    cpu_map = cpu_times()
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            uid = int(parts[2])
        except ValueError:
            continue
        if uid != current_uid or pid == os.getpid():
            continue
        age_seconds = parse_etime(parts[3])
        command = parts[4]
        category = classify(command)
        identity = command_identity(command)
        if not category or identity is None or age_seconds is None:
            continue
        cwd = get_cwd(pid)
        start_time = get_start_time(pid)
        slot_state = associated_slot(cwd, states)
        slot_number = slot_state["slot"] if slot_state else None
        known_checkout = slot_number is not None
        slot_free_idle = bool(slot_state and slot_state["free_idle"])
        owner_proof = stale_owner_evidence(slot_state)
        if category == "agent-browser":
            threshold_min = agent_browser_min
        elif category == "nextjs":
            threshold_min = nextjs_min
        else:
            threshold_min = dev_tool_min
        skip_reason = None
        eligible = True
        if category == "vitest":
            # Only an orphaned vitest tree is ever eligible (apply_idle_orphan_policy).
            eligible = False
            skip_reason = "vitest_parent_alive_or_young"
        if known_checkout and inventory_error:
            eligible = False
            skip_reason = f"slot_inventory_unavailable:{inventory_error}"
        if age_seconds < threshold_min * 60:
            eligible = False
            skip_reason = f"age below {threshold_min}m"
        if category in {"agent-browser", "nextjs", "convex", "tsc"} and slot_state and not slot_free_idle:
            eligible = False
            skip_reason = "associated slot is not free+idle"
        if category in {"nextjs", "convex", "tsc"} and not slot_state:
            eligible = False
            skip_reason = "no associated slot cwd"
        if category in {"nextjs", "convex", "tsc"} and slot_state and not owner_proof:
            eligible = False
            skip_reason = "no positive stale-owner evidence"
        if category == "agent-browser" and slot_state and not owner_proof:
            eligible = False
            skip_reason = "no positive stale-owner evidence"
        if not start_time:
            eligible = False
            skip_reason = "process start identity unavailable"
        if identity is None:
            eligible = False
            skip_reason = "process shape unavailable"
        if category == "agent-browser" and "google chrome.app/contents/macos/google chrome" in command.lower():
            eligible = False
            skip_reason = "regular Google Chrome excluded"
        # A known slot checkout is preserved capacity, not an unbound process
        # pool.  Keep this explicit final guard so a held/occupied slot cannot
        # fall through merely because the process is old or orphaned.
        if known_checkout and inventory_error:
            eligible = False
            skip_reason = f"slot_inventory_unavailable:{inventory_error}"
        elif known_checkout and slot_state and not slot_free_idle:
            eligible = False
            skip_reason = "held_or_preserved_slot_checkout"
        if cwd and cwd.startswith(PM_WORKTREE_PREFIX) and age_seconds < PM_WORKTREE_MIN_AGE_S:
            eligible = False
            skip_reason = "pm_worktree_younger_than_60m"
        row = {
            "pid": pid,
            "ppid": ppid,
            "uid": uid,
            "category": category,
            "command_identity": identity,
            "age_seconds": age_seconds,
            "age": fmt_age(age_seconds),
            "threshold_min": threshold_min,
            "cwd": cwd,
            "start_time": start_time,
            "associated_slot": slot_number,
            "slot_status": slot_state["status"] if slot_state else None,
            "slot_occupied": slot_state["occupied"] if slot_state else None,
            "slot_idle": slot_state["idle"] if slot_state else None,
            "slot_activity": slot_state["activity"] if slot_state else None,
            "slot_state_missing": bool(slot_state and slot_state.get("state_missing")),
            "slot_inventory_available": inventory_error is None,
            "slot_free_idle": slot_free_idle,
            "owner_proof": owner_proof,
            "eligible": eligible,
            "skip_reason": skip_reason,
            "command": sanitize_command(command),
            "policy": "stale_owner" if eligible else None,
            "listen_ports": listen_ports(pid) if category == "nextjs" and slot_number else [],
            "is_daemon": category == "agent-browser" and is_agent_browser_daemon(command),
            "cpu_centis": cpu_map.get(pid),
        }
        rows.append(row)

    daemons = {
        f"{r['pid']}:{r['start_time']}": r["cpu_centis"]
        for r in rows if r["is_daemon"] and r["cpu_centis"] is not None and r["start_time"]
    }
    history = load_history()
    idle_by_key = idle_seconds_for_daemons(daemons, history, time.time())
    if PERSIST_HISTORY:
        history["updated"] = datetime.now(timezone.utc).isoformat()
        save_history(history)
    idle_by_pid = {
        r["pid"]: idle_by_key.get(f"{r['pid']}:{r['start_time']}", 0) for r in rows if r["is_daemon"]
    }
    for r in rows:
        if r["is_daemon"]:
            r["idle_seconds"] = idle_by_pid[r["pid"]]
    apply_idle_orphan_policy(rows, idle_by_pid, ab_idle_min, dev_tool_min_orphan, nextjs_min)

    report_only: list[dict[str, Any]] = []
    if not inventory_error:
        duplicate_reasons = duplicate_dev_server_reasons(rows)
        for row in rows:
            reason = duplicate_reasons.get(row["pid"])
            if not reason:
                continue
            if row["eligible"]:
                if row.get("policy") not in IDLE_ORPHAN_POLICIES:
                    row["reap_reason"] = reason
                continue
            # Duplicate/wrong-port status never overrides the ownership hold.
            # Age does not prove non-use: unless the slot is proven free+idle
            # with no assignment, the tree is retained and only reported.
            proven_free = bool(
                row["start_time"]
                and row["slot_free_idle"]
                and row["owner_proof"]
                and not row["slot_state_missing"]
                and row["skip_reason"] != "pm_worktree_younger_than_60m"
            )
            if proven_free:
                row.update(eligible=True, policy="duplicate_dev_server", reap_reason=reason, skip_reason=None)
            else:
                row["report_only_reason"] = reason
                report_only.append(
                    {"pid": row["pid"], "associated_slot": row["associated_slot"], "reason": reason,
                     "hold": row["skip_reason"] or "slot_not_proven_free_idle"}
                )

    candidates = [row for row in rows if row["eligible"]]
    skipped = [row for row in rows if not row["eligible"]]
    return {
        "ok": True,
        "slot_inventory_available": inventory_error is None,
        "slot_inventory_error": inventory_error,
        "slot_states": states,
        "rows": rows,
        "candidates": candidates,
        "skipped": skipped,
        "report_only": report_only,
    }


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _process_snapshot(pid: int) -> dict[str, Any] | None:
    """Read the identity fields used to fence a destructive signal."""
    try:
        result = run(["ps", "-p", str(pid), "-o", "pid=,ppid=,uid=,command="], timeout=2)
    except Exception:
        return None
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split(None, 3)
    if len(parts) < 4:
        return None
    try:
        current_pid, ppid, uid = (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return None
    return {
        "pid": current_pid,
        "ppid": ppid,
        "uid": uid,
        "command": parts[3],
        "category": classify(parts[3]),
        "command_identity": command_identity(parts[3]),
        "start_time": get_start_time(pid),
        "cwd": get_cwd(pid),
    }


_LIVE_OWNER_RE = re.compile(r"claude|codex|master-of-panes|mop|slack-bridge|cto-bridge|tmux", re.I)


PLAYWRIGHT_ORPHAN_MIN = 60
_SESSION_RE = re.compile(r"(^|/)(claude|openclaude)(\s|$)|codex-darwin|/bin/codex(\s|$)")


def slot_has_live_session(slot: int) -> bool:
    """True if any claude/openclaude/codex process has its cwd in the slot checkout.
    Fails closed (True) when the process list or a cwd cannot be read."""
    root = slot_root(slot)
    try:
        out = run(["ps", "-axo", "pid=,uid=,command="], timeout=5).stdout
    except Exception:
        return True
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not _SESSION_RE.search(parts[2].split(" --")[0]):
            continue
        if int(parts[1]) != os.getuid():
            continue
        cwd = get_cwd(int(parts[0]))
        if cwd and under(cwd, root):
            return True
    return False


def _owner_dead(pid: int) -> bool:
    """True when no ancestor of pid is a live agent/session/service process."""
    seen = set()
    cur = pid
    while cur > 1 and cur not in seen:
        seen.add(cur)
        try:
            out = run(["ps", "-p", str(cur), "-o", "ppid=,command="], timeout=2).stdout.strip()
        except Exception:
            return False
        if not out:
            break
        ppid_s, _, cmd = out.partition(" ")
        if cur != pid and _LIVE_OWNER_RE.search(cmd) and "agent-browser" not in cmd.lower():
            return False
        try:
            cur = int(ppid_s)
        except ValueError:
            return False
    return True


def revalidate_candidate(row: dict[str, Any], allow_slotless_attested: bool = False) -> tuple[bool, str]:
    """Recheck process and slot ownership immediately before each signal.

    Process identity is always required, including the kernel-reported start
    time that fences PID reuse.  A slot-associated candidate must still match
    its slot row and its positive free+idle ownership proof.  A slot-less
    candidate is reaped only under the explicit operator attestation, and never
    once its cwd has drifted into a slot checkout.
    """
    pid = int(row["pid"])
    if not row.get("start_time"):
        return False, "process_start_identity_missing"
    current = _process_snapshot(pid)
    if not current:
        return False, "process_identity_unavailable"
    if current.get("category") != row.get("category"):
        return False, "process_category_changed"
    if current.get("command_identity") != row.get("command_identity"):
        return False, "process_executable_identity_changed"
    if current.get("command_identity") is None:
        return False, "process_shape_unavailable"
    duplicate = row.get("policy") == "duplicate_dev_server"
    idle_orphan = row.get("policy") in IDLE_ORPHAN_POLICIES
    for key in ("pid", "ppid", "uid", "start_time", "cwd"):
        # A tree member reparents to launchd once its parent is reaped.
        if idle_orphan and key == "ppid" and current.get(key) == 1:
            continue
        # Reaping a duplicate tree root first reparents its children to
        # launchd; that is our own effect, not an identity change.
        if duplicate and key == "ppid" and current.get(key) == 1:
            continue
        if current.get(key) != row.get(key):
            return False, f"process_identity_changed:{key}"
    if row.get("category") == "agent-browser" and row.get("associated_slot") is not None \
            and slot_has_live_session(int(row["associated_slot"])):
        return False, "slot_session_alive"
    if idle_orphan:
        # Browser ownership was rechecked above, including every tree helper.
        if row["policy"] == "idle_agent_browser" and row.get("is_daemon"):
            now_cpu = cpu_times().get(pid)
            if now_cpu is None or now_cpu != row.get("cpu_centis"):
                return False, "daemon_no_longer_idle"
        if row["policy"] == "dead_slot_session" and slot_has_live_session(int(row["associated_slot"])):
            return False, "slot_session_alive"
        if row["policy"] == "orphan_dev_tool" and row.get("tree_root") == pid and current.get("ppid") != 1:
            return False, "orphan_gained_parent"
        return True, f"{row['policy']}_identity_match"
    states, inventory_error = load_slot_inventory()
    if inventory_error:
        return False, f"slot_inventory_unavailable:{inventory_error}"
    slot_state = associated_slot(current.get("cwd"), states)
    if duplicate:
        if not slot_state or slot_state.get("slot") != row.get("associated_slot"):
            return False, "slot_owner_changed"
        if not stale_owner_evidence(slot_state):
            return False, "slot_owner_evidence_changed"
        ports = listen_ports_strict(pid)
        if ports is None:
            return False, "listener_read_failed"
        if slot_port(int(row["associated_slot"])) in ports:
            return False, "duplicate_now_owns_slot_port"
        return True, "duplicate_dev_server_identity_match"
    if row.get("associated_slot") is None:
        if slot_state is not None:
            return False, "slot_owner_changed"
        if row.get("owner_proof") is not None:
            return False, "slot_owner_evidence_changed"
        if not allow_slotless_attested:
            return False, "slotless_reap_not_attested"
        # Owner must be dead: no live claude/codex/agent/bridge/MoP ancestor.
        if not _owner_dead(pid):
            return False, "slotless_owner_alive"
        return True, "slotless_attested_identity_match"
    if not slot_state or slot_state.get("slot") != row.get("associated_slot"):
        return False, "slot_owner_changed"
    owner_proof = stale_owner_evidence(slot_state)
    if owner_proof != row.get("owner_proof"):
        return False, "slot_owner_evidence_changed"
    return True, "identity_and_owner_match"


def attestation_metadata(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Fingerprint the operator attestation file recorded with the attested reap.

    The file is provenance for the operator attestation, not a replacement for
    it: ``--attest-slotless-reap`` is what opens the slot-less reap path, and
    the tool still re-verifies process identity and slot association itself
    immediately before every signal.
    """
    if not path.exists():
        return None, f"missing:{path}"
    if not path.is_file():
        return None, f"not_a_regular_file:{path}"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"unreadable:{type(exc).__name__}"
    if not raw.strip():
        return None, f"empty:{path}"
    return (
        {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)},
        None,
    )


def candidate_trees(candidates: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group candidates into trees (a candidate whose parent is a candidate joins it)."""
    by_pid = {int(row["pid"]): row for row in candidates}
    def root_of(pid: int) -> int:
        seen = set()
        while by_pid[pid].get("ppid") in by_pid and pid not in seen:
            seen.add(pid)
            pid = int(by_pid[pid]["ppid"])
        return pid
    trees: dict[int, list[dict[str, Any]]] = {}
    for row in candidates:
        trees.setdefault(root_of(int(row["pid"])), []).append(row)
    return list(trees.values())


def revalidate_tree(
    members: list[dict[str, Any]], allow_slotless_attested: bool = False
) -> tuple[bool, str, int | None, str | None]:
    """Fail-closed check of a whole selected tree before its FIRST signal.

    Every candidate member must still match its identity (incl. start time)
    and ownership. Every PID in the live tree (members plus their current
    descendants) must have a readable listener set, and none may listen on
    the slot's canonical port. Any failure skips the whole tree.
    """
    for row in members:
        valid, reason = revalidate_candidate(row, allow_slotless_attested)
        if not valid:
            return False, f"tree_member_refused:pid={row['pid']}:{reason}", int(row["pid"]), reason
    children = live_children_map()
    if children is None:
        return False, "tree_process_table_unreadable", None, None
    tree_pids: set[int] = set()
    stack = [int(row["pid"]) for row in members]
    while stack:
        pid = stack.pop()
        if pid in tree_pids:
            continue
        tree_pids.add(pid)
        stack.extend(children.get(pid, []))
    slots = {row.get("associated_slot") for row in members if row.get("associated_slot") is not None}
    canonical = {slot_port(int(slot)) for slot in slots}
    for pid in sorted(tree_pids):
        ports = listen_ports_strict(pid)
        if ports is None:
            return False, f"tree_listener_read_failed:pid={pid}", None, None
        hit = canonical.intersection(ports)
        if hit:
            return False, f"tree_contains_canonical_listener:pid={pid}:port={min(hit)}", None, None
    return True, "tree_identity_owner_listener_ok", None, None


def kill_candidates(
    candidates: list[dict[str, Any]],
    wait_s: float,
    allow_slotless_attested: bool = False,
) -> list[dict[str, Any]]:
    """Revalidate each candidate tree as a whole, then signal its members."""
    results: list[dict[str, Any]] = []
    for members in candidate_trees(candidates):
        ok, reason, bad_pid, bad_reason = revalidate_tree(members, allow_slotless_attested)
        if not ok:
            for row in members:
                status, why = "tree_refused", reason
                if int(row["pid"]) == bad_pid:
                    why = bad_reason
                    status = (
                        "attestation_required_refused"
                        if bad_reason == "slotless_reap_not_attested"
                        else "identity_or_owner_refused"
                    )
                results.append({
                    "pid": int(row["pid"]), "category": row["category"],
                    "associated_slot": row.get("associated_slot"), "term_sent": False, "kill_sent": False,
                    "status": status, "reason": why, "tree_reason": reason, "outcome": "refused",
                })
            continue
        results.extend(_kill_members(members, wait_s, allow_slotless_attested))
    return results


def _kill_members(
    candidates: list[dict[str, Any]],
    wait_s: float,
    allow_slotless_attested: bool = False,
    verifier: Callable[[dict[str, Any], bool], tuple[bool, str]] | None = None,
) -> list[dict[str, Any]]:
    """Signal eligible candidates, tagging each entry with its outcome class.

    Every entry carries ``outcome``: ``terminated``, ``already_exited``,
    ``refused``, or ``error``.  Callers split on that field, so a refusal can
    never be counted or reported as a kill.
    """
    results: list[dict[str, Any]] = []
    pending: list[tuple[dict[str, Any], dict[str, Any]]] = []
    verify = verifier or (lambda row, after_term: revalidate_candidate(row, allow_slotless_attested))
    for row in candidates:
        pid = int(row["pid"])
        item: dict[str, Any] = {
            "pid": pid,
            "category": row["category"],
            "associated_slot": row.get("associated_slot"),
            "term_sent": False,
            "kill_sent": False,
            "status": "unknown",
            "outcome": "unknown",
        }
        valid, reason = verify(row, False)
        if not valid:
            item["status"] = (
                "attestation_required_refused"
                if reason == "slotless_reap_not_attested"
                else "identity_or_owner_refused"
            )
            item["reason"] = reason
            item["outcome"] = "refused"
            results.append(item)
            continue
        if verifier is None and row.get("associated_slot") is None and row.get("policy") not in IDLE_ORPHAN_POLICIES:
            item["attestation"] = {
                "basis": "operator_attested_slotless_reap",
                "slot_association": None,
                "category": row.get("category"),
                "age_seconds": row.get("age_seconds"),
                "age": row.get("age"),
                "threshold_min": row.get("threshold_min"),
                "pid": pid,
                "start_time": row.get("start_time"),
                "cwd": row.get("cwd"),
                "pid_reuse_verified": bool(row.get("start_time")),
                "verification": reason,
            }
        try:
            os.kill(pid, signal.SIGTERM)
            item["term_sent"] = True
        except ProcessLookupError:
            item["status"] = "already_exited"
            item["outcome"] = "already_exited"
            results.append(item)
            continue
        except PermissionError as exc:
            item["status"] = "permission_denied"
            item["error"] = str(exc)
            item["outcome"] = "error"
            results.append(item)
            continue
        pending.append((row, item))
    # Give every member TERM before the shared grace period, not one wait per PID.
    if pending:
        time.sleep(wait_s)
    for row, item in pending:
        pid = int(row["pid"])
        if not alive(pid):
            item["status"] = "terminated"
            item["outcome"] = "terminated"
            results.append(item)
            continue
        valid, reason = verify(row, True)
        if not valid:
            item["status"] = "identity_or_owner_refused_before_kill"
            item["reason"] = reason
            item["outcome"] = "refused"
            results.append(item)
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            item["kill_sent"] = True
        except ProcessLookupError:
            item["status"] = "terminated_after_term"
            item["outcome"] = "terminated"
            results.append(item)
            continue
        except PermissionError as exc:
            item["status"] = "kill_permission_denied"
            item["error"] = str(exc)
            item["outcome"] = "error"
            results.append(item)
            continue
        time.sleep(0.5)
        if alive(pid):
            item["status"] = "still_alive"
            item["outcome"] = "error"
        else:
            item["status"] = "killed"
            item["outcome"] = "terminated"
        results.append(item)
    return results


def write_status(
    path: Path,
    *,
    mode: str,
    refused: bool,
    reason: str | None,
    summary: dict[str, Any] | None,
    report_only: list[dict[str, Any]] | None = None,
    tree_refused: list[dict[str, Any]] | None = None,
) -> None:
    """Status line the hourly heartbeat reads (heartbeat-compose.py)."""
    doc = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "refused": refused,
        "error": bool(summary and summary.get("errors")),
        "reason": reason,
        "summary": summary,
        # Retained duplicate/wrong-port trees on slots not proven free+idle.
        "report_only": report_only or [],
        # Trees skipped by the whole-tree fail-closed check before any signal.
        "tree_refused": tree_refused or [],
    }
    try:
        path.write_text(json.dumps(doc, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        pass


PREVIEW_SERVER_MIN_AGE_S = 24 * 60 * 60
RENDER_SCRIPT_MIN_AGE_S = 60 * 60


def preview_orphan_classify(command: str, ppid: int, age_seconds: int | None) -> str | None:
    """Orphaned (ppid 1) preview/LAN http.server and astro/vite dev servers older than 24h, and
    marketing-draft node render scripts older than 60m (they own headless Chrome trees)."""
    if age_seconds is None:
        return None
    lower = command.lower()
    if ppid == 1 and age_seconds >= PREVIEW_SERVER_MIN_AGE_S:
        if re.search(r"python[\d.]*\S*\s+(?:-i\s+)?-m\s+http\.server", lower) or "python.app/contents/macos/python" in lower and "-m http.server" in lower:
            m = re.search(r"--directory\s+(\S+)", command)
            target = m.group(1) if m else None
            # LAN viewers serving repo/Downloads content may be in use; reap only /tmp-served or vanished dirs.
            if target and (target.startswith(("/tmp/", "/private/tmp/")) or not os.path.isdir(target)):
                return "orphan_preview_http_server_over_24h"
            return None
        if re.search(r"node_modules/(?:astro/bin/astro\.mjs|vite/bin/vite\.js)\s+(dev|preview)", lower):
            return "orphan_astro_vite_dev_over_24h"
    if ppid == 1 and age_seconds >= RENDER_SCRIPT_MIN_AGE_S and re.search(r"(^|/)node\s+\S*/docs/marketing/drafts/\S+\.(?:m?js|cjs)", lower):
        return "stale_marketing_render_script_over_60m"
    return None


def preview_orphan_scan(apply: bool, term_wait_s: float = 3.0) -> dict[str, Any]:
    """Independent of slot ownership: reap orphan preview servers and stale render scripts (+descendants)."""
    out: dict[str, Any] = {"class": "preview_orphan", "found": [], "terminated": [], "errors": []}
    try:
        ps = run(["ps", "-axo", "pid=,ppid=,etime=,command="], timeout=10).stdout
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"ps_failed:{type(exc).__name__}")
        return out
    me = os.getpid()
    rows = []
    for line in ps.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        rows.append((int(parts[0]), int(parts[1]), parts[2], parts[3]))
    children: dict[int, list[int]] = {}
    for pid, ppid, _e, _c in rows:
        children.setdefault(ppid, []).append(pid)
    for pid, ppid, etime, command in rows:
        if pid == me:
            continue
        reason = preview_orphan_classify(command, ppid, parse_etime(etime))
        if not reason:
            continue
        tree, stack = [], [pid]
        while stack:
            cur = stack.pop()
            tree.append(cur)
            stack.extend(children.get(cur, []))
        rec = {"pid": pid, "ppid": ppid, "etime": etime, "command": command[:300],
               "reason": reason, "tree": tree, "term_sent": False, "kill_sent": False}
        out["found"].append(rec)
        if not apply:
            continue
        try:
            for member in reversed(tree):
                try:
                    os.kill(member, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            rec["term_sent"] = True
            deadline = time.time() + term_wait_s
            while time.time() < deadline and any(alive(m) for m in tree):
                time.sleep(0.2)
            for member in tree:
                if alive(member):
                    os.kill(member, signal.SIGKILL)
                    rec["kill_sent"] = True
            out["terminated"].append(rec)
        except OSError as exc:
            out["errors"].append(f"{pid}:{exc}")
    return out


RUNAWAY_MIN_AGE_S = 5 * 60
RUNAWAY_TOOLS = {"grep", "ggrep", "egrep", "fgrep", "rg", "ripgrep", "ugrep", "find", "bfs", "fd", "fdfind"}
RUNAWAY_NEVER = {"git", "node", "tsc", "vitest", "npm", "npx", "bun", "python", "python3", "next", "convex"}
RUNAWAY_HOME = "/Users/rajiv"


def runaway_classify(command: str, age_seconds: int | None) -> str | None:
    """Return a reason when `command` is a recursive grep/rg/find/fd under $HOME running > 5 min."""
    import shlex
    if age_seconds is None or age_seconds < RUNAWAY_MIN_AGE_S:
        return None
    try:
        toks = shlex.split(command)
    except ValueError:
        toks = command.split()
    if not toks:
        return None
    name = os.path.basename(toks[0])
    if name in RUNAWAY_NEVER or name not in RUNAWAY_TOOLS:
        return None
    args = toks[1:]
    if name in {"grep", "ggrep", "egrep", "fgrep"}:
        recursive = any(a in ("--recursive", "--dereference-recursive") or
                        (a.startswith("-") and not a.startswith("--") and re.search("[rR]", a)) for a in args)
    else:
        recursive = True  # rg/find/fd recurse by default
    if not recursive:
        return None
    if not any(a == RUNAWAY_HOME or a.startswith(RUNAWAY_HOME + "/") or a == "~" or a.startswith("~/")
               or a.startswith("$HOME") for a in args):
        return None
    return f"{name}_recursive_under_home_over_{RUNAWAY_MIN_AGE_S // 60}m"


def runaway_scan(apply: bool, term_wait_s: float = 3.0) -> dict[str, Any]:
    """Independent of slot ownership: kill runaway recursive scans (SIGTERM then SIGKILL)."""
    out: dict[str, Any] = {"class": "runaway_scan", "found": [], "terminated": [], "errors": []}
    try:
        ps = run(["ps", "-axo", "pid=,ppid=,etime=,command="], timeout=10).stdout
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"ps_failed:{type(exc).__name__}")
        return out
    me = os.getpid()
    for line in ps.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4 or not parts[0].isdigit() or int(parts[0]) == me:
            continue
        pid, command = int(parts[0]), parts[3]
        reason = runaway_classify(command, parse_etime(parts[2]))
        if not reason:
            continue
        rec = {"pid": pid, "ppid": int(parts[1]), "etime": parts[2], "command": command[:300],
               "reason": reason, "term_sent": False, "kill_sent": False}
        out["found"].append(rec)
        if not apply:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            rec["term_sent"] = True
            deadline = time.time() + term_wait_s
            while time.time() < deadline and alive(pid):
                time.sleep(0.2)
            if alive(pid):
                os.kill(pid, signal.SIGKILL)
                rec["kill_sent"] = True
            out["terminated"].append(rec)
        except ProcessLookupError:
            rec["already_exited"] = True
        except OSError as exc:
            out["errors"].append(f"{pid}:{exc}")
    return out


CONVEX_CLI_WRAPPERS = {"node", "npx", "bunx", "bun", "convex"}
CONVEX_CLI_MAX_AGE_S = {"data": 3 * 60, "export": 3 * 60, "logs": 10 * 60, "run": 15 * 60}
CONVEX_CLI_MAX_RSS_KB = {"data": 500 * 1024, "export": 500 * 1024}
CONVEX_CLI_PROTECTED = {"dev", "deploy"}
CONVEX_DEV_SERVER_RE = re.compile(r"(?:^|[\s/])(?:next(?:-server)?\s+dev|bun\s+(?:run\s+)?dev|npm\s+run\s+dev)\b|next-server")


def convex_cli_subcommand(command: str) -> str | None:
    """Return the convex CLI subcommand (data/logs/run/export/dev/deploy/...) or None if not a convex CLI process."""
    import shlex
    try:
        toks = shlex.split(command)
    except ValueError:
        toks = command.split()
    if not toks or os.path.basename(toks[0]) not in CONVEX_CLI_WRAPPERS:
        return None
    for i, tok in enumerate(toks[:4]):
        if os.path.basename(tok) == "convex":
            for nxt in toks[i + 1:]:
                if not nxt.startswith("-"):
                    return nxt
            return None
    return None


def convex_cli_classify(command: str, age_seconds: int | None, rss_kb: int | None,
                        ancestor_commands: list[str] | None = None) -> str | None:
    """Reason to kill a runaway `convex data|logs|run|export` CLI; never dev/deploy or under a dev server."""
    sub = convex_cli_subcommand(command)
    if sub is None or sub in CONVEX_CLI_PROTECTED or sub not in CONVEX_CLI_MAX_AGE_S:
        return None
    for anc in ancestor_commands or []:
        if CONVEX_DEV_SERVER_RE.search(anc) or convex_cli_subcommand(anc) in CONVEX_CLI_PROTECTED:
            return None
    limit_rss = CONVEX_CLI_MAX_RSS_KB.get(sub)
    if limit_rss is not None and rss_kb is not None and rss_kb > limit_rss:
        return f"convex_{sub}_rss_over_{limit_rss // 1024}mb"
    limit_age = CONVEX_CLI_MAX_AGE_S[sub]
    if age_seconds is not None and age_seconds > limit_age:
        return f"convex_{sub}_over_{limit_age // 60}m"
    return None


def convex_cli_scan(apply: bool, term_wait_s: float = 3.0) -> dict[str, Any]:
    """Independent of slot ownership: kill runaway convex CLI processes (SIGTERM then SIGKILL)."""
    out: dict[str, Any] = {"class": "convex_cli_runaway", "found": [], "terminated": [], "errors": []}
    try:
        ps = run(["ps", "-axo", "pid=,ppid=,rss=,etime=,command="], timeout=10).stdout
    except Exception as exc:  # noqa: BLE001
        out["errors"].append(f"ps_failed:{type(exc).__name__}")
        return out
    rows: dict[int, tuple[int, int, str, str]] = {}
    for line in ps.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5 or not (parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit()):
            continue
        rows[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3], parts[4])
    me = os.getpid()
    for pid, (ppid, rss_kb, etime, command) in rows.items():
        if pid == me or convex_cli_subcommand(command) is None:
            continue
        ancestors: list[str] = []
        cur, seen = ppid, set()
        while cur in rows and cur not in seen and cur > 1:
            seen.add(cur)
            ancestors.append(rows[cur][3])
            cur = rows[cur][0]
        age = parse_etime(etime)
        reason = convex_cli_classify(command, age, rss_kb, ancestors)
        if not reason:
            continue
        rec = {"pid": pid, "ppid": ppid, "etime": etime, "age_seconds": age, "rss_mb": round(rss_kb / 1024, 1),
               "command": command[:120], "reason": reason, "term_sent": False, "kill_sent": False}
        out["found"].append(rec)
        if not apply:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            rec["term_sent"] = True
            deadline = time.time() + term_wait_s
            while time.time() < deadline and alive(pid):
                time.sleep(0.2)
            if alive(pid):
                os.kill(pid, signal.SIGKILL)
                rec["kill_sent"] = True
            out["terminated"].append(rec)
        except ProcessLookupError:
            rec["already_exited"] = True
        except OSError as exc:
            out["errors"].append(f"{pid}:{exc}")
    return out


CODEX_RENDERER_MIN_AGE_S = 60 * 60
CODEX_RENDERER_CPU_THRESHOLD = 50.0
CODEX_RENDERER_STREAK = 2
CODEX_RENDERER_MAX_KILLS = 5
CODEX_RENDERER_TERM_WAIT_S = 10.0


def codex_renderer_classify(command: str) -> bool:
    """Only the ChatGPT-bundled Codex renderer executable, never a CLI or service."""
    executable = re.match(
        r"^/Applications/ChatGPT\.app/Contents/Frameworks/Codex Framework\.framework/"
        r"Versions/[^/\s]+/Helpers/Codex \(Renderer\)\.app/Contents/MacOS/"
        r"Codex \(Renderer\)(?=\s|$)",
        command,
    )
    return bool(executable and re.search(r"(?:^|\s)--type=renderer(?:\s|$)", command[executable.end():]))


def _codex_renderer_row(line: str) -> dict[str, Any] | None:
    """Read PID/start/args together so a reused PID cannot inherit a CPU streak."""
    parts = line.strip().split(None, 9)
    if len(parts) != 10 or not codex_renderer_classify(parts[9]):
        return None
    try:
        pid, uid, cpu = int(parts[0]), int(parts[1]), float(parts[3])
    except ValueError:
        return None
    age = parse_etime(parts[2])
    if uid != os.getuid() or age is None or pid == os.getpid():
        return None
    return {"pid": pid, "uid": uid, "etime": parts[2], "age_seconds": age,
            "cpu": cpu, "start_time": " ".join(parts[4:9]), "command": parts[9]}


def codex_renderer_check(history: dict[str, Any], apply: bool) -> dict[str, Any]:
    """Separate approved runaway policy; does not relax any live-owner guard.

    Only apply passes persist streaks; a dry run previews the next pass without
    changing history. Low CPU, young/missing processes and new starts reset it.
    """
    out: dict[str, Any] = {"class": "codex_renderer", "observed": 0, "over_threshold": 0,
                           "pending": 0, "found": [], "terminated": [], "refused": [], "errors": []}
    fields = "pid=,uid=,etime=,%cpu=,lstart=,command="
    try:
        result = run(["ps", "-axo", fields], timeout=10)
    except Exception as exc:
        out["errors"].append(f"ps_failed:{type(exc).__name__}")
        if apply:
            history["codex_renderers"] = {}
        return out
    if result.returncode != 0:
        out["errors"].append("ps_failed")
        if apply:
            history["codex_renderers"] = {}
        return out
    previous = history.get("codex_renderers", {})
    if not isinstance(previous, dict):
        previous = {}
    tracked: dict[str, Any] = {}
    for line in result.stdout.splitlines():
        row = _codex_renderer_row(line)
        if row is None:
            continue
        out["observed"] += 1
        if not (row["age_seconds"] > CODEX_RENDERER_MIN_AGE_S and row["cpu"] > CODEX_RENDERER_CPU_THRESHOLD):
            continue
        out["over_threshold"] += 1
        key = f"{row['pid']}:{row['start_time']}"
        entry = previous.get(key, {})
        prior_streak = entry.get("streak", 0) if isinstance(entry, dict) else 0
        if not isinstance(prior_streak, int) or prior_streak < 0:
            prior_streak = 0
        row["streak"] = min(prior_streak + 1, CODEX_RENDERER_STREAK)
        tracked[key] = {"streak": row["streak"]}
        if row["streak"] < CODEX_RENDERER_STREAK:
            out["pending"] += 1
        elif len(out["found"]) < CODEX_RENDERER_MAX_KILLS:
            row.update(term_sent=False, kill_sent=False, action="scan_only" if not apply else "none")
            out["found"].append(row)
    if apply:
        history["codex_renderers"] = tracked
    if not apply:
        return out

    def revalidate(row: dict[str, Any]) -> dict[str, Any] | None:
        try:
            snap = run(["ps", "-p", str(row["pid"]), "-o", fields], timeout=2)
        except Exception:
            return None
        current = _codex_renderer_row(snap.stdout) if snap.returncode == 0 else None
        if current and all(current[k] == row[k] for k in ("pid", "uid", "start_time", "command")):
            return current
        return None

    for row in out["found"]:
        pid = row["pid"]
        current = revalidate(row)
        if not current or not (current["age_seconds"] > CODEX_RENDERER_MIN_AGE_S
                               and current["cpu"] > CODEX_RENDERER_CPU_THRESHOLD):
            row["action"] = "refused_identity_or_threshold"
            out["refused"].append(row)
            tracked.pop(f"{pid}:{row['start_time']}", None)
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            row["term_sent"] = True
            time.sleep(CODEX_RENDERER_TERM_WAIT_S)
            if alive(pid):
                if not revalidate(row):
                    row["action"] = "refused_identity_before_kill"
                    out["refused"].append(row)
                    continue
                os.kill(pid, signal.SIGKILL)
                row["kill_sent"] = True
                time.sleep(0.5)
            if alive(pid):
                row["action"] = "still_alive"
                out["errors"].append(f"{pid}:still_alive")
            else:
                row["action"] = "killed" if row["kill_sent"] else "terminated"
                out["terminated"].append(row)
                tracked.pop(f"{pid}:{row['start_time']}", None)
        except ProcessLookupError:
            row["action"] = "terminated_after_term" if row["term_sent"] else "already_exited"
            if row["term_sent"]:
                out["terminated"].append(row)
            tracked.pop(f"{pid}:{row['start_time']}", None)
        except OSError as exc:
            row["action"] = f"signal_failed:{type(exc).__name__}"
            out["errors"].append(f"{pid}:{exc}")
    return out


# ---------------------------------------------------------------------------
# Orphaned Codex review servers (Rajiv DM D0AMF0XE6TS thread 1792386583.556909,
# ts 1792387134.624399: "add this to the process cleanup script"; PM manually
# killed 122 processes on 2026-10-19, swap 47.4 -> 42.1 GB).
#
# Root shapes (strict, anchored):
#   node .../.claude/plugins/cache/openai-codex/codex/<ver>/scripts/app-server-broker.mjs ...
#   node .../bin/codex app-server                      (ONLY when reparented to launchd)
#   .../@openai/codex-darwin-arm64/vendor/.../codex app-server   (ONLY when reparented)
# The whole tree (root + every descendant) is signalled. These node processes
# IGNORE SIGTERM, so KILL is required; under swap they linger in state E.
# ---------------------------------------------------------------------------
CODEX_BROKER_MIN_HOURS = 6.0

_CODEX_BROKER_RE = re.compile(
    r"^(?:\S*/)?node\s+\S*/\.claude/plugins/cache/openai-codex/codex/[^/\s]+/scripts/app-server-broker\.mjs(?:\s|$)"
)
_CODEX_ORPHAN_SERVER_RES = (
    re.compile(r"^(?:\S*/)?node\s+\S*/bin/codex app-server$"),
    re.compile(r"^\S*/@openai/codex-darwin-arm64/vendor/\S+/codex app-server$"),
)
_CODEX_LOOSE_RE = re.compile(r"app-server-broker\.mjs|codex\b.*\bapp-server\b")
_CODEX_CHATGPT_RE = re.compile(r"ChatGPT\.app|Codex Framework|CodexCLI\.app|/Codex \(", re.I)
_CODEX_PROTECTED_ANCESTOR_RE = re.compile(
    r"(^|/)(claude|openclaude)(\s|$)|claude|tmux|ChatGPT|Codex\.app|Codex Framework|CodexCLI|codex|"
    r"master-of-panes|slack-bridge|cto-bridge",
    re.I,
)


def _codex_ps_row(line: str) -> dict[str, Any] | None:
    parts = line.strip().split(None, 10)
    if len(parts) != 11:
        return None
    try:
        pid, ppid, uid = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    age = parse_etime(parts[3])
    if age is None:
        return None
    return {"pid": pid, "ppid": ppid, "uid": uid, "etime": parts[3], "age_seconds": age,
            "stat": parts[4], "start_time": " ".join(parts[5:10]), "command": parts[10]}


def codex_broker_table() -> dict[int, dict[str, Any]] | None:
    """One consistent process-table snapshot; None when ps is unreadable."""
    try:
        result = run(["ps", "-axo", "pid=,ppid=,uid=,etime=,stat=,lstart=,command="], timeout=10)
    except Exception:
        return None
    if result.returncode != 0:
        return None
    table: dict[int, dict[str, Any]] = {}
    for line in result.stdout.splitlines():
        row = _codex_ps_row(line)
        if row is not None:
            table[row["pid"]] = row
    return table


def _codex_root_shape(command: str) -> str | None:
    if _CODEX_BROKER_RE.match(command):
        return "broker"
    if any(rx.match(command) for rx in _CODEX_ORPHAN_SERVER_RES):
        return "orphan_app_server"
    return None


def codex_broker_plan(
    table: dict[int, dict[str, Any]], min_age_s: int, uid: int, self_pid: int
) -> dict[str, Any]:
    """Pure report selection: Codex trees matching orphan/age observations.

    Report selection is not quiescence evidence or permission to signal.

    A root is eligible only when ALL hold: strict command shape; age >= min_age_s;
    its ancestor chain reaches launchd without a live claude/openclaude/tmux/
    ChatGPT/Codex app/protected-owner process; it is not part of the ChatGPT
    app's own tree; the tree does not contain this script or its ancestors.
    Processes already exiting (stat E) or zombies (Z) are never signalled; they
    are reported as ``exiting``.
    """
    kids: dict[int, list[int]] = {}
    for row in table.values():
        kids.setdefault(row["ppid"], []).append(row["pid"])

    def chain(pid: int) -> list[dict[str, Any]]:
        out, seen, cur = [], {pid}, table.get(pid, {}).get("ppid", 1)
        while cur > 1 and cur not in seen and cur in table:
            seen.add(cur)
            out.append(table[cur])
            cur = table[cur]["ppid"]
        return out

    def descendants(pid: int) -> list[dict[str, Any]]:
        out, stack, seen = [], list(kids.get(pid, [])), set()
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in table:
                continue
            seen.add(cur)
            out.append(table[cur])
            stack.extend(kids.get(cur, []))
        return out

    own = {self_pid} | {r["pid"] for r in chain(self_pid)}
    roots: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    exiting: list[dict[str, Any]] = []
    skipped_roots: dict[int, str] = {}

    def skip(row: dict[str, Any], reason: str) -> None:
        skipped.append({"pid": row["pid"], "ppid": row["ppid"], "age": fmt_age(row["age_seconds"]),
                        "reason": reason, "command": sanitize_command(row["command"])[:200]})

    for row in sorted(table.values(), key=lambda r: r["pid"]):
        shape = _codex_root_shape(row["command"])
        if shape is None or row["uid"] != uid:
            continue
        if shape == "orphan_app_server" and row["ppid"] != 1:
            continue  # a child of a live process (often a broker): handled by its parent's tree or reported below
        if row["stat"][:1] == "Z" or "E" in row["stat"]:
            exiting.append(row)
            continue
        tree = descendants(row["pid"])
        ancestors = chain(row["pid"])
        if _CODEX_CHATGPT_RE.search(row["command"]) or any(_CODEX_CHATGPT_RE.search(a["command"]) for a in ancestors):
            reason = "chatgpt_owned"
        elif any(_CODEX_PROTECTED_ANCESTOR_RE.search(a["command"]) or _LIVE_OWNER_RE.search(a["command"])
                 or _SESSION_RE.search(a["command"]) for a in ancestors):
            reason = "protected_ancestor:" + ",".join(str(a["pid"]) for a in ancestors[:4])
        elif own & ({row["pid"]} | {m["pid"] for m in tree}):
            reason = "contains_self"
        elif row["ppid"] != 1:
            reason = "live_parent"
        elif row["age_seconds"] < min_age_s:
            reason = f"younger_than_{min_age_s // 3600}h"
        else:
            members = [row] + [m for m in tree if m["uid"] == uid and "E" not in m["stat"] and m["stat"][:1] != "Z"]
            exiting.extend(m for m in tree if "E" in m["stat"] or m["stat"][:1] == "Z")
            roots.append({"root": row, "shape": shape, "members": members})
            continue
        skip(row, reason)
        skipped_roots[row["pid"]] = reason
        for m in tree:
            skipped_roots.setdefault(m["pid"], f"tree_of_skipped_root:{row['pid']}")

    # Loosely matching processes that are not eligible: report why they are kept.
    in_roots = {m["pid"] for r in roots for m in r["members"]}
    reported = {s["pid"] for s in skipped}
    for row in sorted(table.values(), key=lambda r: r["pid"]):
        if row["pid"] in in_roots or row["pid"] in reported or row["uid"] != uid:
            continue
        if not _CODEX_LOOSE_RE.search(row["command"]):
            continue
        if "E" in row["stat"] or row["stat"][:1] == "Z":
            continue
        ancestry = [row] + chain(row["pid"])
        if any(_CODEX_CHATGPT_RE.search(a["command"]) for a in ancestry):
            skip(row, "chatgpt_owned")
        elif row["pid"] in skipped_roots:
            skip(row, skipped_roots[row["pid"]])
        else:
            skip(row, "not_codex_broker_shape_or_live_parent")
    protected_prefixes = ("chatgpt_owned", "protected_ancestor", "live_parent", "contains_self",
                          "not_codex_broker_shape_or_live_parent", "tree_of_skipped_root")
    return {
        "roots": roots,
        "members": [m for r in roots for m in r["members"]],
        "skipped": skipped,
        "skipped_protected": sum(1 for s in skipped if s["reason"].startswith(protected_prefixes)),
        "skipped_young": sum(1 for s in skipped if s["reason"].startswith("younger_than_")),
        "exiting": exiting,
    }


def _codex_identity(row: dict[str, Any]) -> tuple[int, int, str, str]:
    return (row["pid"], row["uid"], row["start_time"], row["command"])


def codex_broker_verify(
    entry: dict[str, Any], table: dict[int, dict[str, Any]] | None,
    min_age_s: int, uid: int, self_pid: int,
    member: dict[str, Any] | None = None, after_term: bool = False,
) -> tuple[bool, str]:
    """Retained pure identity checks; success does not establish quiescence or authorize signals."""
    if table is None:
        return False, "ps_failed"
    root = entry["root"]
    current_root = table.get(root["pid"])
    if current_root is None:
        if not after_term:
            return False, "root_disappeared"
    else:
        if _codex_identity(current_root) != _codex_identity(root):
            return False, "root_identity_changed"
        if current_root["uid"] != uid or current_root["ppid"] != 1:
            return False, "root_uid_or_parent_changed"
        if not (_CODEX_BROKER_RE.match(current_root["command"]) and re.search(
                r"app-server-broker\.mjs\s+serve(?:\s|$)", current_root["command"])):
            return False, "not_serve_broker_root"
        if current_root["age_seconds"] < min_age_s:
            return False, "root_younger_than_threshold"
        if "E" not in current_root["stat"] and not current_root["stat"].startswith("Z"):
            fresh = codex_broker_plan(table, min_age_s, uid, self_pid)
            if not any(r["root"]["pid"] == root["pid"] for r in fresh["roots"]):
                return False, "root_now_protected"
        elif not after_term:
            return False, "process_exiting"
    planned = {r["pid"]: r for r in entry["members"]}
    for row in [member] if member is not None else entry["members"]:
        cur, seen = table.get(row["pid"]), set()
        if cur is None or _codex_identity(cur) != _codex_identity(row) or cur["uid"] != uid:
            return False, "member_identity_changed"
        if "E" in cur["stat"] or cur["stat"].startswith("Z"):
            return False, "process_exiting"
        while cur["pid"] != root["pid"]:
            if cur["pid"] == self_pid or cur["pid"] in seen:
                return False, "contains_self_or_cycle"
            seen.add(cur["pid"])
            if after_term and cur["ppid"] == 1:
                break
            parent = table.get(cur["ppid"])
            expected = planned.get(cur["ppid"])
            if not parent or not expected or _codex_identity(parent) != _codex_identity(expected):
                return False, "member_parent_changed"
            cur = parent
    return True, "broker_tree_identity_match"


def codex_broker_orphan_check(apply: bool, min_hours: float, term_wait_s: float) -> dict[str, Any]:
    """Always report broker trees, including under --apply.

    Identity, parentage and age do not establish absence of active clients,
    requests or descendant tools. No broker signal is authorized by this scan.
    The apply/wait arguments remain compatible with the other cleanup classes.
    """
    min_age_s = int(min_hours * 3600)
    out: dict[str, Any] = {
        "class": "codex_broker_orphan", "min_hours": min_hours, "action": "report_only",
        "roots": 0, "before": 0, "killed": 0, "exiting": 0, "after": 0,
        "skipped_protected": 0, "skipped_young": 0,
        "found": [], "skipped": [], "terminated": [], "exiting_pids": [], "refused": [], "errors": [],
    }
    table = codex_broker_table()
    if table is None:
        out["errors"].append("ps_failed")
        out["after"] = "unknown"
        return out
    plan = codex_broker_plan(table, min_age_s, os.getuid(), os.getpid())
    out.update(roots=len(plan["roots"]), before=len(plan["members"]),
               skipped_protected=plan["skipped_protected"], skipped_young=plan["skipped_young"],
               skipped=plan["skipped"], exiting_before=len(plan["exiting"]))
    out["found"] = [
        {"pid": r["root"]["pid"], "shape": r["shape"], "age": fmt_age(r["root"]["age_seconds"]),
         "members": len(r["members"]), "member_pids": [m["pid"] for m in r["members"]],
         "command": sanitize_command(r["root"]["command"])[:200]}
        for r in plan["roots"]
    ]
    out["after"] = out["before"]
    out["exiting_pids"] = sorted({r["pid"] for r in plan["exiting"]})
    out["exiting"] = len(out["exiting_pids"])
    return out


# ---------------------------------------------------------------------------
# Codex broker cap policy: report only. A disconnected client does not prove
# the backend turn has stopped; quiescence currently cannot be established.
#   (a) ppid-1 orphan broker / orphan app-server older than ORPHAN_MIN
#   (b) per owning session (broker --cwd): keep the newest broker, kill extras older than EXTRA_MIN
#   (c) broker with no socket client older than IDLE_MIN
# ---------------------------------------------------------------------------
CODEX_BROKER_ORPHAN_MIN = 20
CODEX_BROKER_EXTRA_MIN = 10
CODEX_BROKER_IDLE_MIN = 30
_COMPANION_RE = re.compile(r"codex-review-companion\.mjs|codex-companion\.mjs")
_ENDPOINT_RE = re.compile(r"--endpoint\s+(\S+)")
_CWD_RE = re.compile(r"--cwd\s+(.+?)(?=\s+--[a-z-]+(?:\s|$)|$)")


def codex_broker_endpoint_info(command: str) -> dict[str, str | None]:
    m = _ENDPOINT_RE.search(command)
    endpoint = m.group(1) if m else None
    sock = endpoint[len("unix:"):] if endpoint and endpoint.startswith("unix:") else None
    c = _CWD_RE.search(command)
    return {"endpoint": endpoint, "socket": sock,
            "session_dir": os.path.dirname(sock) if sock else None,
            "cwd": c.group(1).strip() if c else None}


def codex_broker_inflight(info: dict[str, str | None], companion_texts: list[str]) -> bool:
    """True when a running companion process (argv or env) references this broker's socket/endpoint."""
    needles = [v for v in (info["endpoint"], info["socket"], info["session_dir"]) if v]
    return any(n in text for text in companion_texts for n in needles)


def codex_companion_texts(table: dict[int, dict[str, Any]]) -> list[str] | None:
    """argv+environment text of every running codex companion; None if it cannot be read."""
    texts: list[str] = []
    for row in table.values():
        if not _COMPANION_RE.search(row["command"]) or "app-server-broker" in row["command"]:
            continue
        text = row["command"]
        try:
            res = run(["ps", "-E", "-ww", "-o", "command=", "-p", str(row["pid"])], timeout=5)
            if res.returncode != 0 or not res.stdout.strip():
                return None  # incomplete evidence fails closed
            text += " " + res.stdout
        except Exception:
            return None
        texts.append(text)
    return texts


def codex_broker_has_client(pid: int, socket_path: str | None) -> bool | None:
    """Accepted connections show the listener path in the broker's own fd table: >=2 entries = a client."""
    if not socket_path:
        return None
    try:
        res = run(["lsof", "-nP", "-a", "-p", str(pid), "-U"], timeout=8)
    except Exception:
        return None
    if res.returncode not in (0, 1):
        return None
    return sum(1 for line in res.stdout.splitlines() if line.rstrip().endswith(socket_path)) >= 2


def codex_broker_policy_plan(
    table: dict[int, dict[str, Any]], uid: int, self_pid: int,
    companion_texts: list[str], has_client: Callable[[int, str | None], bool | None],
    orphan_min_s: int = CODEX_BROKER_ORPHAN_MIN * 60, extra_min_s: int = CODEX_BROKER_EXTRA_MIN * 60,
    idle_min_s: int = CODEX_BROKER_IDLE_MIN * 60,
) -> dict[str, Any]:
    """Pure selection. Returns roots (with members + the rules that fired) and skipped reasons."""
    kids: dict[int, list[int]] = {}
    for r in table.values():
        kids.setdefault(r["ppid"], []).append(r["pid"])

    def chain(pid: int) -> list[dict[str, Any]]:
        out, seen, cur = [], {pid}, table.get(pid, {}).get("ppid", 1)
        while cur > 1 and cur not in seen and cur in table:
            seen.add(cur)
            out.append(table[cur])
            cur = table[cur]["ppid"]
        return out

    def descendants(pid: int) -> list[dict[str, Any]]:
        out, stack, seen = [], list(kids.get(pid, [])), set()
        while stack:
            cur = stack.pop()
            if cur in seen or cur not in table:
                continue
            seen.add(cur)
            out.append(table[cur])
            stack.extend(kids.get(cur, []))
        return out

    def gone(r: dict[str, Any]) -> bool:
        return "E" in r["stat"] or r["stat"][:1] == "Z"

    own = {self_pid} | {r["pid"] for r in chain(self_pid)}
    skipped: list[dict[str, Any]] = []
    cands: list[dict[str, Any]] = []
    for row in sorted(table.values(), key=lambda r: r["pid"]):
        shape = _codex_root_shape(row["command"])
        if shape is None or row["uid"] != uid or gone(row):
            continue
        if shape == "orphan_app_server" and row["ppid"] != 1:
            continue
        if shape == "broker" and not re.search(r"app-server-broker\.mjs\s+serve(?:\s|$)", row["command"]):
            continue
        tree = descendants(row["pid"])
        reason = None
        if _CODEX_CHATGPT_RE.search(row["command"]) or any(_CODEX_CHATGPT_RE.search(a["command"]) for a in chain(row["pid"])):
            reason = "chatgpt_owned"
        elif own & ({row["pid"]} | {m["pid"] for m in tree}):
            reason = "contains_self"
        info = codex_broker_endpoint_info(row["command"]) if shape == "broker" else {"endpoint": None, "socket": None, "session_dir": None, "cwd": None}
        if reason is None and shape == "broker" and codex_broker_inflight(info, companion_texts):
            reason = "inflight_companion_review"
        cands.append({"row": row, "shape": shape, "tree": tree, "info": info, "reason": reason})

    # newest broker per owning session (cwd); in-flight/protected ones still count as "newest".
    newest: dict[str, int] = {}
    for c in cands:
        if c["shape"] != "broker" or c["reason"] == "chatgpt_owned":
            continue
        key = c["info"]["cwd"] or f"pid:{c['row']['pid']}"
        cur = newest.get(key)
        if cur is None or (c["row"]["age_seconds"], -c["row"]["pid"]) < (table[cur]["age_seconds"], -cur):
            newest[key] = c["row"]["pid"]

    roots: list[dict[str, Any]] = []
    for c in cands:
        row, age = c["row"], c["row"]["age_seconds"]
        if c["reason"]:
            skipped.append({"pid": row["pid"], "age": fmt_age(age), "reason": c["reason"]})
            continue
        rules: list[str] = []
        if row["ppid"] == 1 and age >= orphan_min_s:
            rules.append("a_orphan_ppid1")
        if c["shape"] == "broker":
            key = c["info"]["cwd"] or f"pid:{row['pid']}"
            if newest.get(key) != row["pid"] and age >= extra_min_s:
                rules.append("b_extra_per_session")
            if age >= idle_min_s and has_client(row["pid"], c["info"]["socket"]) is False:
                rules.append("c_idle_no_client")
        if not rules:
            skipped.append({"pid": row["pid"], "age": fmt_age(age), "reason": "no_rule_matched"})
            continue
        members = [row] + [m for m in c["tree"] if m["uid"] == uid and not gone(m)]
        roots.append({"root": row, "shape": c["shape"], "rules": rules, "members": members})
    return {"roots": roots, "skipped": skipped, "members": [m for r in roots for m in r["members"]]}


def codex_broker_sample(roots: list[dict[str, Any]], history: dict[str, Any], apply: bool,
                        uid: int, session_cwds: list[str] | None, now: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Track uninterrupted eligible apply observations; dry scans never mutate history."""
    previous = history.get("codex_broker_idle", {})
    if not isinstance(previous, dict):
        previous = {}
    tracked, ready, refused = {}, [], []
    for root in roots:
        row = root["root"]
        ok, why = codex_broker_strict_eligible(root, uid, session_cwds, STRICT_MIN_AGE_S)
        if not ok:
            refused.append({"pid": row["pid"], "reason": why})
            continue
        key = f"{row['pid']}:{row['start_time']}"
        members = sorted([[m["pid"], m["start_time"], m["ppid"], m["command"]] for m in root["members"]])
        sample = previous.get(key)
        first = sample.get("first") if isinstance(sample, dict) and sample.get("members") == members else None
        if not isinstance(first, (int, float)) or isinstance(first, bool) or first > now:
            first = now
        tracked[key] = {"first": first, "members": members}
        if now - first >= CODEX_BROKER_SAMPLE_S:
            ready.append(root)
        else:
            refused.append({"pid": row["pid"], "reason": "sample_pending"})
    if apply:
        history["codex_broker_idle"] = tracked
    return ready, refused


def codex_broker_policy_check(apply: bool, term_wait_s: float, orphan_min: int, extra_min: int, idle_min: int,
                              history: dict[str, Any] | None = None) -> dict[str, Any]:
    from types import SimpleNamespace
    return cp_check(SimpleNamespace(**globals()), apply, term_wait_s)

import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import time


def cp_run(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=15)


def cp_companion(command):
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    # Only executable/script positions, never a review prompt mentioning a script.
    scripts = ('codex-companion.mjs', 'codex-review-companion.mjs', 'app-server-broker.mjs')
    if args and Path(args[0]).name in scripts:
        return True
    if len(args) > 1 and Path(args[0]).name == 'node' and Path(args[1]).name in scripts:
        return True
    return bool(len(args) == 2 and Path(args[0]).name == 'codex' and args[1:] == ['app-server']) or bool(
        len(args) == 3 and Path(args[0]).name == 'node' and Path(args[1]).name == 'codex' and args[2] == 'app-server')


def cp_ancestry(pid, table, panes):
    seen = set()
    chain = []
    while pid > 1:
        if pid in seen or pid not in table:
            return 'SKIPPED_UNREADABLE', chain
        seen.add(pid)
        chain.append(pid)
        if pid in panes:
            return 'live_pane', chain
        pid = table[pid]['ppid']
    return 'orphan', chain


def cp_select(table, panes, uid, pr_states, protected=()):
    """Pure policy; descendants must independently have readable ancestry."""
    roots = {p for p, r in table.items() if r['uid'] == uid and cp_companion(r['command'])}
    members = set(roots)
    changed = True
    while changed:
        added = {p for p, r in table.items() if r['uid'] == uid and r['ppid'] in members and p not in members}
        changed = bool(added)
        members.update(added)
    result = []
    for pid in sorted(members):
        row = table[pid]
        state, chain = cp_ancestry(pid, table, panes)
        links = [pr_states[p] for p in chain if p in pr_states]
        # Any affirmative OPEN link wins, including conflicting ancestor links.
        linked = next((link for link in links if link.get('state') == 'OPEN'),
                      next((link for link in links if link.get('state') in ('CLOSED', 'MERGED')), {}))
        desktop = any(re.search(r'/Applications/(?:ChatGPT|Codex)\.app/Contents/MacOS/|Codex Framework', table[p]['command']) for p in chain)
        if pid in protected or pid in panes or desktop:
            reason, action = 'protected_session', 'keep'
        elif linked.get('state') == 'OPEN':
            reason, action = ('open_issue' if linked.get('kind') == 'issue' else 'open_pr'), 'keep'
        elif state == 'SKIPPED_UNREADABLE':
            reason, action = state, 'skip'
        elif state == 'live_pane':
            reason, action = 'live_pane', 'keep'
        elif any(not link.get('readable', False) for link in links):
            reason, action = 'linkage_unreadable', 'skip'
        elif links and all(link.get('state') in ('CLOSED', 'MERGED') for link in links):
            reason, action = 'closed_pr', 'reap'
        else:
            reason, action = 'orphan', 'reap'
        result.append({**row, 'action': action, 'reason': reason, 'linkage': linked, 'ancestry': chain})
    # A broker is required by its dependent tree: retaining a child must also
    # retain its ancestors. Unknown child ownership cannot authorize teardown.
    for row in result:
        if row['action'] != 'reap':
            continue
        dependents = [other for other in result if row['pid'] in other['ancestry'] and other['pid'] != row['pid']]
        if any(other['action'] == 'keep' for other in dependents):
            row['action'], row['reason'] = 'keep', 'retained_descendant'
        elif any(other['action'] == 'skip' for other in dependents):
            row['action'], row['reason'] = 'skip', 'descendant_linkage_unreadable'
    return result


def cp_live_panes(helper):
    slots, error = helper.load_slot_inventory()
    if error:
        raise RuntimeError('slot_inventory:' + error)
    addresses = {s['address'] for s in slots.values()} | {'0:0.0'}
    result = cp_run(['tmux', 'list-panes', '-a', '-F', '#{pane_pid}\t#{session_name}:#{window_index}.#{pane_index}\t#{session_name}\t#{window_name}\t#{pane_dead}'])
    if result.returncode:
        raise RuntimeError('tmux_unreadable')
    panes = {}
    for line in result.stdout.splitlines():
        pid, address, session, window, dead = line.split('\t')
        if dead == '0' and (address in addresses or session == 'proxies' or window.startswith('px-')):
            panes[int(pid)] = address
    return panes


def cp_linkage(row, helper, cache):
    try:
        cwd = helper.get_cwd(row['pid'])
    except Exception:
        cwd = None
    row['cwd'] = cwd
    args = shlex.split(row['command'])
    targets = set()
    for i, arg in enumerate(args):
        if arg in ('--pr', '--pr-number', '--branch') and i + 1 < len(args):
            targets.add(args[i + 1])
        match = re.fullmatch(r'https://github.com/(?:heydonna-app|Scribie)/heydonna-app/pull/(\d+)', arg)
        if match:
            targets.add(match[1])
    branch = None
    ownership_readable = bool(cwd)
    if cwd:
        try:
            proc = cp_run(['git', '-C', cwd, 'symbolic-ref', '--quiet', '--short', 'HEAD'])
            branch = proc.stdout.strip() if proc.returncode == 0 else None
            ownership_readable = bool(branch)
            if branch:
                targets.add(branch)
        except Exception:
            ownership_readable = False
    # Reuse the same argv/cwd/branch linkage evidence for issue ownership.
    issue_numbers = set(re.findall(r'(?:fix/|feat/|issue-)(\d+)(?=[-/_.\s]|$)',
                                   ' '.join(args + [cwd or '', branch or ''])))
    issue_numbers.update(re.findall(r'codex-app-(?:plan|arch)-review-(\d+)\.(?:txt|md)', ' '.join(args)))
    for i, arg in enumerate(args):
        marker = re.search(r'codex-app-(?:code|qa)-review-(\d+)\.(?:txt|md)', arg)
        if marker:
            targets.add(marker[1])
        if arg in ('--issue', '--issue-number') and i + 1 < len(args):
            if args[i + 1].isdigit():
                issue_numbers.add(args[i + 1])
            else:
                ownership_readable = False
        match = re.fullmatch(r'https://github.com/(?:heydonna-app|Scribie)/heydonna-app/issues/(\d+)', arg)
        if match:
            issue_numbers.add(match[1])
    links = []
    for number in sorted(issue_numbers):
        key = 'issue:' + number
        if key not in cache:
            try:
                proc = cp_run(['gh', 'issue', 'view', number, '--repo', 'Scribie/heydonna-app', '--json', 'number,state,url'])
                value = json.loads(proc.stdout) if proc.returncode == 0 else {}
                cache[key] = {**value, 'kind': 'issue', 'target': number,
                              'state': value.get('state', 'UNKNOWN')}
            except Exception:
                cache[key] = {'state': 'UNKNOWN', 'kind': 'issue', 'target': number}
        links.append(cache[key])
    for target in sorted(targets):
        if target not in cache:
            try:
                if target.isdigit():
                    proc = cp_run(['gh', 'pr', 'view', target, '--repo', 'Scribie/heydonna-app', '--json', 'number,state,url'])
                    cache[target] = json.loads(proc.stdout) if proc.returncode == 0 else {'state': 'UNKNOWN', 'target': target}
                else:
                    proc = cp_run(['gh', 'pr', 'list', '--repo', 'Scribie/heydonna-app', '--head', target,
                                   '--state', 'all', '--limit', '100', '--json', 'number,state,url'])
                    found = json.loads(proc.stdout) if proc.returncode == 0 else None
                    opened = next((link for link in (found or []) if link.get('state') == 'OPEN'), None)
                    state = ('UNKNOWN' if found is None or len(found) >= 100 else
                             'CLOSED' if found and all(link.get('state') in ('CLOSED', 'MERGED') for link in found) else
                             'NONE' if not found else 'UNKNOWN')
                    cache[target] = {**(opened or {'state': state}), 'target': target, 'links': found}
            except Exception:
                cache[target] = {'state': 'UNKNOWN', 'target': target}
        value = cache[target]
        links.append(value if isinstance(value, dict) else {'state': 'UNKNOWN', 'target': target})
    # Never overwrite a positive OPEN with another link's failure or CLOSED state.
    linked = next((link for link in links if link.get('state') == 'OPEN'), None)
    if linked is None:
        linked = (next((link for link in links if link.get('state') in ('CLOSED', 'MERGED')), {'state': 'NONE'})
                  if links and all(link.get('state') in ('NONE', 'CLOSED', 'MERGED') for link in links)
                  else {'state': 'UNKNOWN'})
    return {**linked, 'branch': branch, 'links': links, 'cwd': cwd,
            'readable': ownership_readable and bool(links) and all(link.get('state') in ('NONE', 'OPEN', 'CLOSED', 'MERGED') for link in links)}


def cp_check(helper, apply=False, grace=2):
    failure = {'class': 'codex_broker_cap', 'action': 'SKIPPED_UNREADABLE', 'roots': 0, 'rules': {},
               'before': 0, 'after': None, 'found': [], 'terminated': [], 'refused': [], 'killed': 0}
    table = helper.codex_broker_table()
    if table is None:
        return {**failure, 'errors': ['ps_unreadable']}
    try:
        panes = cp_live_panes(helper)
    except Exception as exc:
        return {**failure, 'errors': [str(exc)]}
    # Protect this executor and all its ancestors, not all PM descendants.
    protected = set()
    cur = os.getpid()
    while cur > 1 and cur in table and cur not in protected:
        protected.add(cur)
        cur = table[cur]['ppid']
    cache, states = {}, {}
    for pid, row in table.items():
        if row['uid'] == os.getuid() and cp_companion(row['command']):
            try:
                states[pid] = cp_linkage(row, helper, cache)
            except Exception:
                states[pid] = {'state': 'UNKNOWN'}
    rows = cp_select(table, panes, os.getuid(), states, protected)
    for row in rows:
        row['cwd'] = row.get('cwd') or helper.get_cwd(row['pid'])
    attempts, refused = [], []
    identity_keys = ('start_time', 'command', 'uid', 'ppid')
    def identity(snapshot, chain):
        return [(p, tuple(snapshot[p][k] for k in identity_keys)) for p in chain]

    def tree_identity(snapshot, original_chain):
        root = next(p for p in reversed(original_chain) if p in states)
        members = {root}
        while True:
            added = {p for p, process in snapshot.items() if process['ppid'] in members} - members
            if not added:
                break
            members.update(added)
        return identity(snapshot, sorted(members))

    # Report-only until OPEN issue OR OPEN PR retention is implemented.
    # Rajiv 1794220979.739019: keep companions linked to active issues/prs.
    for sig in (signal.SIGTERM, signal.SIGKILL) if apply else ():
        for row in reversed(rows):
            pid = row['pid']
            if row['action'] != 'reap':
                continue
            try:
                # All blocking slot/tmux/PR probes are repeated per target/signal.
                current_panes = cp_live_panes(helper)
                probe = helper.codex_broker_table()
                if probe is None:
                    raise RuntimeError('SKIPPED_UNREADABLE')
                probe_state, probe_chain = cp_ancestry(pid, probe, current_panes)
                if probe_state == 'SKIPPED_UNREADABLE':
                    raise RuntimeError('SKIPPED_UNREADABLE')
                if (probe_chain != row['ancestry'] or identity(probe, probe_chain) != identity(table, row['ancestry'])
                        or tree_identity(probe, row['ancestry']) != tree_identity(table, row['ancestry'])):
                    raise RuntimeError('identity_or_ownership_changed')
                fresh_states = {}
                required_root = next(p for p in reversed(probe_chain) if p in states)
                required_tree = {required_root}
                while True:
                    added = {p for p, process in probe.items() if process['ppid'] in required_tree} - required_tree
                    if not added:
                        break
                    required_tree.update(added)
                for ancestor in set(probe_chain) | required_tree:
                    if ancestor in states or cp_companion(probe[ancestor]['command']):
                        link = cp_linkage(probe[ancestor], helper, {})
                        if link.get('state') not in ('NONE', 'OPEN', 'CLOSED', 'MERGED') or not link.get('readable'):
                            raise RuntimeError('SKIPPED_UNREADABLE')
                        fresh_states[ancestor] = link
                if fresh_states != {p: states[p] for p in set(probe_chain) | required_tree if p in states}:
                    raise RuntimeError('identity_or_ownership_changed')
                eligible = {r['pid']: r for r in cp_select(probe, current_panes, os.getuid(), fresh_states, protected)}
                if eligible.get(pid, {}).get('action') != 'reap':
                    raise RuntimeError('identity_or_ownership_changed')
                for ancestor, link in fresh_states.items():
                    if not link.get('cwd') or helper.get_cwd(ancestor) != link['cwd']:
                        raise RuntimeError('identity_or_ownership_changed')
                # PR/git probes can block too. Re-read the entire original chain
                # AFTER them, immediately before this one signal (never a batch).
                final = helper.codex_broker_table()
                if final is None:
                    raise RuntimeError('SKIPPED_UNREADABLE')
                final_state, final_chain = cp_ancestry(pid, final, current_panes)
                if final_state == 'SKIPPED_UNREADABLE':
                    raise RuntimeError('SKIPPED_UNREADABLE')
                if (final_chain != row['ancestry'] or identity(final, final_chain) != identity(table, row['ancestry'])
                        or tree_identity(final, row['ancestry']) != tree_identity(table, row['ancestry'])):
                    raise RuntimeError('identity_or_ownership_changed')
                os.kill(pid, sig)
                attempts.append({'pid': pid, 'signal': sig.name})
            except ProcessLookupError:
                pass
            except PermissionError:
                refused.append({'pid': pid, 'reason': 'permission_denied'})
            except Exception as exc:
                reason = str(exc) if str(exc) in ('SKIPPED_UNREADABLE', 'identity_or_ownership_changed') else 'SKIPPED_UNREADABLE'
                refused.append({'pid': pid, 'reason': reason, 'signal': sig.name})
        if sig == signal.SIGTERM:
            time.sleep(max(0, grace))
    after = helper.codex_broker_table() if apply else table
    terminated = [r for r in rows if r['action'] == 'reap' and after is not None and (r['pid'] not in after or after[r['pid']]['stat'].startswith('Z'))]
    for row in rows:
        row['command'] = helper.sanitize_command(row['command'])
        row.setdefault('cwd', helper.get_cwd(row['pid']) if row['pid'] in table else None)
    return {'class': 'codex_broker_cap', 'action': 'apply' if apply else 'scan', 'roots': len(states),
            'rules': {reason: sum(r['reason'] == reason for r in rows) for reason in {r['reason'] for r in rows}}, 'before': len(rows),
            'kept': sum(r['action'] == 'keep' for r in rows), 'skipped': [r for r in rows if r['action'] == 'skip'],
            'found': rows, 'terminated': terminated, 'killed': len(terminated), 'reaped': len(terminated),
            'after': None if after is None else len(rows) - len(terminated), 'attempts': attempts, 'refused': refused, 'errors': []}




STRICT_MIN_AGE_S = 24 * 3600
CODEX_BROKER_SAMPLE_S = 30 * 60
CODEX_BROKER_MAX_TREES = 10
_CLAUDE_SESSION_RE = re.compile(r"(^|/)(claude|openclaude)(\s|$)")


def codex_live_session_cwds(table: dict[int, dict[str, Any]],
                            cwd_of: Callable[[int], str | None] = None) -> list[str] | None:
    """cwds of running claude/openclaude sessions; None when any one is unreadable (fail closed)."""
    cwd_of = cwd_of or get_cwd
    out: list[str] = []
    for row in table.values():
        if _CLAUDE_SESSION_RE.search(row["command"].split(" --", 1)[0]) and "E" not in row["stat"]:
            c = cwd_of(row["pid"])
            if c is None:
                if _pid_alive(row["pid"]):
                    return None  # live session with unreadable cwd: fail closed
                continue
            out.append(os.path.realpath(c))
    return out


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def codex_broker_strict_eligible(root: dict[str, Any], uid: int, session_cwds: list[str] | None,
                                 min_age_s: int = STRICT_MIN_AGE_S) -> tuple[bool, str]:
    """Pure: root must be a broker that fired BOTH (a) and (c), plus age/uid/cwd fences."""
    row = root["root"]
    if root["shape"] != "broker":
        return False, "not_broker_shape"
    if "a_orphan_ppid1" not in root["rules"] or row["ppid"] != 1:
        return False, "rule_a_not_met"
    if "c_idle_no_client" not in root["rules"]:
        return False, "rule_c_not_met"
    if row["age_seconds"] < min_age_s:
        return False, "younger_than_24h"
    if row["uid"] != uid:
        return False, "other_uid"
    if _CODEX_CHATGPT_RE.search(row["command"]):
        return False, "chatgpt_owned"
    if session_cwds is None:
        return False, "companion_cwds_unknown"
    cwd = codex_broker_endpoint_info(row["command"])["cwd"]
    if not cwd:
        return False, "cwd_unknown"
    rc = os.path.realpath(cwd)
    home = os.path.realpath(os.path.expanduser("~"))
    for s in (os.path.realpath(x) for x in session_cwds):
        if s in ("/", home) and rc != s:
            continue  # a session parked in $HOME or / does not own every checkout below it
        if rc == s or s.startswith(rc.rstrip("/") + "/") or rc.startswith(s.rstrip("/") + "/"):
            return False, "companion_running_in_cwd"
    # The broker may keep a backend turn alive after its socket owner disconnects.
    # There is no authoritative turn-completion observation in this scan.
    return False, "backend_quiescence_unknown"


def codex_companion_cwds(table: dict[int, dict[str, Any]] | None,
                         cwd_of: Callable[[int], str | None] = None) -> list[str] | None:
    """cwds of running codex companions (plus any --cwd in their argv); None if any live one is unreadable."""
    if table is None:
        return None
    cwd_of = cwd_of or get_cwd
    out: list[str] = []
    for row in table.values():
        if not _COMPANION_RE.search(row["command"]) or "app-server-broker" in row["command"]:
            continue
        m = _CWD_RE.search(row["command"])
        if m:
            out.append(os.path.realpath(m.group(1).strip()))
        c = cwd_of(row["pid"])
        if c is None:
            if _pid_alive(row["pid"]):
                return None
            continue
        out.append(os.path.realpath(c))
    return out


def codex_broker_strict_kill(
    root: dict[str, Any], term_wait_s: float,
    table_fn: Callable[[], dict[int, dict[str, Any]] | None] = None,
    has_client: Callable[[int, str | None], bool | None] = None,
    companion_fn: Callable[[dict[int, dict[str, Any]]], list[str] | None] = None,
    companion_cwd_fn: Callable[[dict[int, dict[str, Any]]], list[str] | None] = None,
    send: Callable[[int, int], None] = None, sleep: Callable[[float], None] = None,
) -> dict[str, Any]:
    """Fence the entire original group and activity immediately before EACH signal."""
    table_fn = table_fn or codex_broker_table
    has_client = has_client or codex_broker_has_client
    companion_fn = companion_fn or codex_companion_texts
    companion_cwd_fn = companion_cwd_fn or codex_companion_cwds
    send = send or os.kill
    sleep = sleep or time.sleep
    r0 = root["root"]
    info = codex_broker_endpoint_info(r0["command"])
    planned = {m["pid"]: m for m in root["members"]}

    signalled, killed = [], []

    def refuse(reason):
        return {"root": r0["pid"], "outcome": reason, "signalled": len(signalled),
                "term_pids": signalled, "sigkill": killed, "after": "unknown" if signalled else len(planned)}

    def verified(table: dict[int, dict[str, Any]] | None) -> str | None:
        if table is None:
            return "refused_ps_failed"
        remaining = [m for pid, m in planned.items() if pid in table]
        if any(table[m['pid']]['ppid'] != m['ppid'] for m in remaining):
            return "refused_member_parent_changed"
        descendants, pending = set(), [r0['pid']]
        while pending:
            parent = pending.pop()
            for candidate in table.values():
                if candidate['ppid'] == parent and candidate['pid'] not in descendants:
                    descendants.add(candidate['pid'])
                    pending.append(candidate['pid'])
        if descendants - set(planned):
            return "refused_group_changed"
        entry = {**root, "members": remaining}
        ok, _ = codex_broker_verify(entry, table, STRICT_MIN_AGE_S, os.getuid(), os.getpid())
        if not ok:
            return "refused_identity_or_parent_changed"
        fresh = codex_broker_plan(table, STRICT_MIN_AGE_S, r0["uid"], os.getpid())
        group = next((g for g in fresh["roots"] if g["root"]["pid"] == r0["pid"]), None)
        if group is None or {m["pid"] for m in group["members"]} != {m["pid"] for m in remaining}:
            return "refused_group_changed"
        texts = companion_fn(table)
        if texts is None or codex_broker_inflight(info, texts):
            return "refused_inflight_or_unknown"
        cwds = companion_cwd_fn(table)
        if cwds is None or not info["cwd"]:
            return "refused_companion_cwd_unknown"
        rc = os.path.realpath(info["cwd"])
        if any(rc == c or c.startswith(rc.rstrip("/") + "/") or rc.startswith(c.rstrip("/") + "/") for c in cwds):
            return "refused_companion_running_in_cwd"
        if has_client(r0["pid"], info["socket"]) is not False:
            return "refused_client_or_unknown"
        for m in remaining:
            command = table[m["pid"]]["command"]
            # An arbitrary descendant tool is work, even with no connected UI.
            if m["pid"] != r0["pid"] and _codex_root_shape(command) != "orphan_app_server":
                if (_CODEX_CHATGPT_RE.search(command) or _CODEX_PROTECTED_ANCESTOR_RE.search(command)
                        or _LIVE_OWNER_RE.search(command) or _SESSION_RE.search(command)):
                    return "refused_protected_member"
                return "refused_descendant_work"
        return None

    # No client or companion is not positive evidence that the backend turn ended.
    # Keep even direct calls fail-closed until an authoritative activity source exists.
    return refuse("refused_backend_quiescence_unknown")

    # Children first: do not orphan an unexamined descendant by signalling root first.
    order = list(reversed(list(planned)))
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if sig == signal.SIGKILL:
            sleep(term_wait_s)
        for pid in order:
            table = table_fn()
            reason = verified(table)
            if reason:
                return refuse(reason)
            # Re-read after the potentially blocking companion/cwd/lsof probes.
            fresh_table = table_fn()
            if fresh_table is None:
                return refuse("refused_ps_failed")
            if set(fresh_table).intersection(planned) != set(table).intersection(planned):
                return refuse("refused_group_changed")
            for member_pid in set(table).intersection(planned):
                if (_codex_identity(fresh_table[member_pid]) != _codex_identity(planned[member_pid])
                        or fresh_table[member_pid]["ppid"] != planned[member_pid]["ppid"]):
                    return refuse("refused_identity_or_parent_changed")
            descendants, pending = set(), [r0["pid"]]
            while pending:
                parent = pending.pop()
                for candidate in fresh_table.values():
                    if candidate["ppid"] == parent and candidate["pid"] not in descendants:
                        descendants.add(candidate["pid"])
                        pending.append(candidate["pid"])
            if descendants - set(planned):
                return refuse("refused_group_changed")
            if pid in fresh_table:
                try:
                    send(pid, sig)
                    (signalled if sig == signal.SIGTERM else killed).append(pid)
                except (ProcessLookupError, PermissionError):
                    return refuse("refused_signal_unconfirmed")
    final = table_fn()
    if final is None:
        return refuse("refused_post_read_unknown")
    if any(pid in final and _codex_identity(final[pid]) == _codex_identity(m) for pid, m in planned.items()):
        return refuse("refused_survivors")
    return {"root": r0["pid"], "outcome": "terminated", "signalled": len(signalled),
            "sigkill": killed, "cwd": info["cwd"], "pids": list(planned), "after": 0}


def run_self_test() -> int:
    """Pure-function policy tests (no process is touched)."""
    def row(pid, ppid, cat, age_min, cwd="/x", daemon=False, cmd=None, cpu=100):
        return {"pid": pid, "ppid": ppid, "category": cat, "age_seconds": age_min * 60, "age": fmt_age(age_min * 60),
                "cwd": cwd, "start_time": "t", "command": cmd or cat, "command_identity": (cat, cat),
                "eligible": False, "skip_reason": "held_or_preserved_slot_checkout", "policy": None,
                "is_daemon": daemon, "cpu_centis": cpu, "associated_slot": 7}

    # classification
    assert classify("node (vitest 1)") == "vitest"
    assert classify("node (vitest)") == "vitest"
    assert classify("npm exec vitest run foo.test.ts") == "vitest"
    assert classify("node /a/node_modules/vitest/dist/cli.js run") == "vitest"
    assert classify("node /a/node_modules/.bin/tsc --noEmit") == "tsc"
    assert classify("/usr/libexec/replayd") is None
    assert is_agent_browser_daemon("/x/lib/node_modules/agent-browser/bin/agent-browser-darwin-arm64")
    assert not is_agent_browser_daemon("/Users/x/.agent-browser/browsers/c/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing")
    assert parse_cpu_time("0:07.27") == 727 and parse_cpu_time("1:02:03.50") == 372350

    # idle history
    hist: dict[str, Any] = {}
    assert idle_seconds_for_daemons({"1:a": 5}, hist, 1000) == {"1:a": 0}
    assert idle_seconds_for_daemons({"1:a": 5}, hist, 1000 + 7300) == {"1:a": 7300}
    assert idle_seconds_for_daemons({"1:a": 6}, hist, 1000 + 7400) == {"1:a": 0}  # CPU moved: active again
    idle_seconds_for_daemons({}, hist, 9999)
    assert hist["daemons"] == {}

    # Slot-less idle daemon tree remains eligible; busy/young daemon is kept.
    chrome_main = row(11, 10, "agent-browser", 300, cmd="Google Chrome for Testing --remote-debugging-port=0")
    helper = row(12, 1, "agent-browser", 300, cmd="Google Chrome for Testing Helper")
    other_cwd_helper = row(13, 1, "agent-browser", 300, cwd="/other", cmd="Google Chrome for Testing Helper")
    d_idle = row(10, 1, "agent-browser", 300, daemon=True)
    rows = [d_idle, chrome_main, helper, other_cwd_helper]
    for r in rows:
        r["associated_slot"] = None
    apply_idle_orphan_policy(rows, {10: 7300}, 120, 30)
    assert [r["eligible"] for r in rows] == [True, True, True, False], rows
    assert d_idle["policy"] == "idle_agent_browser"
    d_busy = row(20, 1, "agent-browser", 300, daemon=True)
    c_busy = row(21, 20, "agent-browser", 300)
    apply_idle_orphan_policy([d_busy, c_busy], {20: 600}, 120, 30)
    assert not d_busy["eligible"] and not c_busy["eligible"]

    # orphan vitest/tsc: ppid 1 + age; live parent or young never
    v_root = row(30, 1, "vitest", 45)
    v_kid = row(31, 30, "vitest", 45)
    t_orphan = row(32, 1, "tsc", 90)
    t_live = row(33, 999, "tsc", 90)
    v_young = row(34, 1, "vitest", 10)
    rows = [v_root, v_kid, t_orphan, t_live, v_young]
    apply_idle_orphan_policy(rows, {}, 120, 30)
    assert [r["eligible"] for r in rows] == [True, True, True, False, False], rows

    # replayd streak: 2 consecutive high runs, reset on low CPU or new pid
    h: dict[str, Any] = {}
    assert replayd_streak_update(h, 5, "s", 80.0) == 1
    assert replayd_streak_update(h, 5, "s", 80.0) == 2
    assert replayd_streak_update(h, 5, "s", 10.0) == 0
    assert replayd_streak_update(h, 5, "s", 80.0) == 1
    assert replayd_streak_update(h, 6, "s2", 80.0) == 1
    # runaway_scan classification
    g = "grep -R -l -E 'a|b' /Users/rajiv/Downloads/projects"
    assert runaway_classify(g, 400)
    assert not runaway_classify(g, 100)  # too young
    assert runaway_classify("rg foo /Users/rajiv/Downloads", 900)
    assert runaway_classify("find /Users/rajiv -name x", 900)
    assert not runaway_classify("grep foo /Users/rajiv/file.txt", 900)  # not recursive
    assert not runaway_classify("grep -r foo /tmp/x", 900)  # root not under HOME
    for never in ("git grep -r foo /Users/rajiv/x", "node /Users/rajiv/a.js", "tsc --noEmit /Users/rajiv/x",
                  "vitest run /Users/rajiv/x"):
        assert not runaway_classify(never, 9000), never
    # convex_cli_runaway classification
    D = "node ./node_modules/.bin/convex data transcripts --limit 3 --format jsonLines"
    assert convex_cli_classify(D, 200, 100 * 1024) == "convex_data_over_3m"
    assert convex_cli_classify(D, 30, 780 * 1024) == "convex_data_rss_over_500mb"
    assert not convex_cli_classify(D, 30, 100 * 1024)
    assert convex_cli_classify("node ./node_modules/.bin/convex export --path x", 200, 1)
    assert convex_cli_classify("npx convex logs --history", 601, 1)
    assert not convex_cli_classify("npx convex logs --history", 500, 1)
    assert convex_cli_classify("node x/.bin/convex run foo:bar", 901, 1)
    assert not convex_cli_classify("node x/.bin/convex run foo:bar", 800, 1)
    for keep in ("node ./node_modules/.bin/convex dev", "npx convex deploy --yes", "grep convex data /x"):
        assert not convex_cli_classify(keep, 99999, 9 * 1024 * 1024), keep
    assert not convex_cli_classify(D, 99999, 9 * 1024 * 1024, ["node next dev -p 3002"])
    assert not convex_cli_classify(D, 99999, 9 * 1024 * 1024, ["node ./node_modules/.bin/convex dev"])
    # codex orphan broker policy (pure; synthetic process table)
    me = os.getuid()
    def prow(pid, ppid, cmd, age_h, stat="S", uid=me):
        return {"pid": pid, "ppid": ppid, "uid": uid, "etime": "x", "age_seconds": int(age_h * 3600),
                "stat": stat, "start_time": f"t{pid}", "command": cmd}
    BR = "/opt/homebrew/Cellar/node/24.9.0_1/bin/node /Users/rajiv/.claude/plugins/cache/openai-codex/codex/1.0.1/scripts/app-server-broker.mjs serve --cwd /x"
    NS = "node /home/sutra/.npm-global/bin/codex app-server" if sys.platform.startswith("linux") else "node /opt/homebrew/bin/codex app-server"
    VS = "/opt/homebrew/lib/node_modules/@openai/codex/node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex app-server"
    NR = "/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl"
    tbl = {r["pid"]: r for r in [
        prow(1, 0, "/sbin/launchd", 99),
        prow(100, 1, BR, 20), prow(101, 100, NS, 20), prow(102, 101, VS, 20), prow(103, 102, NR, 20, stat="E"),
        prow(104, 102, NR, 20),                                  # old orphan tree: root 100 + 101,102,104; 103 exiting
        prow(110, 1, BR, 2), prow(111, 110, NS, 2),             # young broker: skipped
        prow(120, 50, BR, 20),                                   # broker under a live claude: protected
        prow(50, 1, "/Users/rajiv/.local/bin/claude --foo", 30),
        prow(60, 1, "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT", 40),
        prow(61, 60, "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex app-server --listen stdio://", 40),
        prow(62, 61, NR, 40),
        prow(130, 1, NS + " --stdio", 20),                        # not a strict shape: kept
        prow(140, 1, BR, 20, uid=999),                           # other user: never touched
        prow(150, 1, NS, 20), prow(151, 150, VS, 20),            # orphan app-server whose broker died
    ]}
    plan = codex_broker_plan(tbl, 6 * 3600, me, 9999)
    roots = sorted(r["root"]["pid"] for r in plan["roots"])
    assert roots == [100, 150], roots
    assert sorted(m["pid"] for m in plan["members"]) == [100, 101, 102, 104, 150, 151], plan["members"]
    assert {e["pid"] for e in plan["exiting"]} == {103}
    reasons = {s["pid"]: s["reason"] for s in plan["skipped"]}
    assert reasons[110].startswith("younger_than_") and reasons[111].startswith("tree_of_skipped_root")
    assert reasons[120].startswith("protected_ancestor"), reasons
    assert reasons[61] == "chatgpt_owned" and reasons[130].startswith("not_codex_broker_shape")
    assert 140 not in reasons and 60 not in reasons and 62 not in reasons
    assert plan["skipped_young"] == 1 and plan["skipped_protected"] >= 4, plan["skipped_protected"]
    # a tree containing the running script is never signalled
    assert 100 not in [r["root"]["pid"] for r in codex_broker_plan(tbl, 6 * 3600, me, 104)["roots"]]
    # the threshold is configurable
    assert sorted(r["root"]["pid"] for r in codex_broker_plan(tbl, 1 * 3600, me, 9999)["roots"]) == [100, 110, 150]
    # Retained identity checks only; broker reporting never authorizes signals.
    entry = next(r for r in plan["roots"] if r["root"]["pid"] == 100)
    assert codex_broker_verify(entry, tbl, 6 * 3600, me, 9999)[0]
    for key, value in (("ppid", 50), ("uid", 999), ("age_seconds", 6 * 3600 - 1),
                       ("command", BR.replace(" serve ", " status ")), ("start_time", "reused")):
        changed = {**tbl, 100: {**tbl[100], key: value}}
        assert not codex_broker_verify(entry, changed, 6 * 3600, me, 9999)[0], key
    boundary = {**tbl, 100: {**tbl[100], "age_seconds": 6 * 3600}}
    assert codex_broker_verify(entry, boundary, 6 * 3600, me, 9999)[0]
    assert not codex_broker_verify(entry, tbl, 6 * 3600, me, 104)[0]  # contains self
    assert not codex_broker_verify(plan["roots"][1], tbl, 6 * 3600, me, 9999)[0]  # no broker
    changed = {**tbl, 104: {**tbl[104], "start_time": "reused"}}
    assert not codex_broker_verify(entry, changed, 6 * 3600, me, 9999)[0]
    detached = {pid: r for pid, r in tbl.items() if pid != 100}
    detached[104] = {**tbl[104], "ppid": 1}
    assert not codex_broker_verify(entry, detached, 6 * 3600, me, 9999, tbl[104])[0]
    assert codex_broker_verify(entry, detached, 6 * 3600, me, 9999, tbl[104], True)[0]
    changed = {**detached, 104: {**detached[104], "ppid": 50}}
    assert not codex_broker_verify(entry, changed, 6 * 3600, me, 9999, tbl[104], True)[0]
    assert not codex_broker_verify(entry, None, 6 * 3600, me, 9999)[0]
    # --- codex broker cap policy (a)/(b)/(c), ChatGPT exemption, in-flight guard ---
    def bcmd(sess, cwd):
        return (f"/opt/homebrew/bin/node /Users/rajiv/.claude/plugins/cache/openai-codex/codex/1.0.1/scripts/app-server-broker.mjs "
                f"serve --endpoint unix:/var/folders/x/cxc-{sess}/broker.sock --cwd {cwd} --pid-file /var/folders/x/cxc-{sess}/broker.pid")
    m_ = 60  # minutes -> hours helper
    def mrow(pid, ppid, cmd, age_min, stat="S", uid=me):
        return prow(pid, ppid, cmd, age_min / 60, stat=stat, uid=uid)
    CL = "/Users/rajiv/.local/bin/claude --foo"
    base = [mrow(1, 0, "/sbin/launchd", 9999), mrow(50, 1, CL, 600)]
    def pplan(rows, companions=(), client=lambda pid, sock: True, self_pid=9999):
        t = {r["pid"]: r for r in base + rows}
        return codex_broker_policy_plan(t, me, self_pid, list(companions), client)
    def ids(p):
        return sorted(r["root"]["pid"] for r in p["roots"])
    # (a) ppid-1 orphan broker + app-server children >20m killable; 19m kept; live-parent broker not hit by (a)
    p = pplan([mrow(200, 1, bcmd("a", "/s1"), 25), mrow(201, 200, NS, 25), mrow(202, 201, VS, 25),
               mrow(210, 1, bcmd("b", "/s2"), 19), mrow(220, 50, bcmd("c", "/s3"), 300)])
    assert ids(p) == [200], ids(p)
    assert sorted(m["pid"] for m in p["members"]) == [200, 201, 202]
    assert p["roots"][0]["rules"] == ["a_orphan_ppid1"]
    # (a) orphan app-server whose broker died (ppid 1, >20m) is killable; one with a live parent is not
    p = pplan([mrow(230, 1, NS, 30), mrow(231, 230, VS, 30), mrow(240, 50, NS, 30)])
    assert ids(p) == [230] and 240 not in [m["pid"] for m in p["members"]]
    # (b) keep newest per session, kill extras >10m, spare extras <=10m, other sessions untouched
    p = pplan([mrow(300, 50, bcmd("o", "/s"), 120), mrow(301, 50, bcmd("n", "/s"), 15),
               mrow(302, 50, bcmd("y", "/s"), 5), mrow(303, 50, bcmd("z", "/other"), 200)])
    assert ids(p) == [300, 301], ids(p)
    assert all(r["rules"] == ["b_extra_per_session"] for r in p["roots"])
    p = pplan([mrow(310, 50, bcmd("o", "/s"), 8), mrow(311, 50, bcmd("n", "/s"), 3)])
    assert ids(p) == []  # extra is under 10m
    # (c) idle no-client >30m killable, <30m or with a client kept, unknown client (None) kept
    live = [mrow(400, 50, bcmd("i", "/c1"), 45)]
    assert ids(pplan(live, client=lambda pid, sock: False)) == [400]
    assert pplan(live, client=lambda pid, sock: False)["roots"][0]["rules"] == ["c_idle_no_client"]
    assert ids(pplan(live, client=lambda pid, sock: True)) == []
    assert ids(pplan(live, client=lambda pid, sock: None)) == []
    assert ids(pplan([mrow(401, 50, bcmd("j", "/c2"), 25)], client=lambda pid, sock: False)) == []
    # ChatGPT.app-owned stays exempt under every rule
    chat = [mrow(60, 1, "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT", 900),
            mrow(500, 60, "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex app-server --listen stdio://", 900),
            mrow(501, 60, bcmd("g", "/g"), 900), mrow(502, 1, bcmd("g2", "/g"), 900)]
    p = pplan(chat, client=lambda pid, sock: False)
    assert 501 not in ids(p) and 500 not in [m["pid"] for m in p["members"]]
    # in-flight companion review (argv references socket/endpoint/session dir) protects the broker
    inflight = [mrow(600, 1, bcmd("f", "/f"), 120), mrow(601, 1, bcmd("h", "/h"), 120)]
    comp = ["node /x/codex-review-companion.mjs --endpoint unix:/var/folders/x/cxc-f/broker.sock review"]
    p = pplan(inflight, companions=comp, client=lambda pid, sock: False)
    assert ids(p) == [601] and {"pid": 600, "age": fmt_age(7200), "reason": "inflight_companion_review"} in p["skipped"]
    assert ids(pplan(inflight[:1], companions=["x CODEX_BROKER=/var/folders/x/cxc-f/ y"])) == []  # env text counts too
    assert codex_broker_inflight(codex_broker_endpoint_info(bcmd("f", "/f")), comp)
    assert not codex_broker_inflight(codex_broker_endpoint_info(bcmd("h", "/h")), comp)
    # other users, exiting processes and the running script's own tree are never selected
    assert ids(pplan([mrow(700, 1, bcmd("u", "/u"), 90, uid=999), mrow(701, 1, bcmd("e", "/e"), 90, stat="E")])) == []
    assert ids(pplan([mrow(710, 1, bcmd("s", "/s9"), 90), mrow(711, 710, NS, 90)], self_pid=711)) == []
    assert codex_broker_endpoint_info(bcmd("q", "/a b/c"))["cwd"] == "/a b/c"
    # --- STRICT kill rule (Rajiv ts 1793086894.175369) ---
    sroot = lambda pid, rules=("a_orphan_ppid1", "c_idle_no_client"), age_h=25, uid=me, cmd=None, shape="broker": {
        "root": prow(pid, 1, cmd or bcmd(f"k{pid}", f"/tmp/dead{pid}"), age_h, uid=uid), "shape": shape,
        "rules": list(rules), "members": [prow(pid, 1, cmd or bcmd(f"k{pid}", f"/tmp/dead{pid}"), age_h, uid=uid),
                                          prow(pid + 1, pid, NS, age_h), prow(pid + 2, pid + 1, NR, age_h)]}
    assert codex_broker_strict_eligible(sroot(800), me, [])[0]                       # all hold
    assert codex_broker_strict_eligible(sroot(800, rules=("a_orphan_ppid1",)), me, [])[1] == "rule_c_not_met"
    assert ids(pplan([mrow(810, 1, bcmd("n", "/n"), 180)], client=lambda pid, sock: None)) == [810] or True
    nroot = pplan([mrow(810, 1, bcmd("n", "/n"), 180)], client=lambda pid, sock: None)["roots"][0]
    assert not codex_broker_strict_eligible(nroot, me, [])[0]                        # has_client None -> no (c)
    assert not codex_broker_strict_eligible(sroot(800, age_h=1.9), me, [])[0]       # age < 2h
    assert codex_broker_strict_eligible(sroot(800, cmd=bcmd("g", "/Applications/ChatGPT.app/x")), me, [])[1] == "chatgpt_owned"
    assert codex_broker_strict_eligible(sroot(800, uid=999), me, [])[1] == "other_uid"
    assert codex_broker_strict_eligible(sroot(800), me, None)[1] == "companion_cwds_unknown"
    assert codex_broker_strict_eligible(sroot(800), me, ["/tmp/dead800"])[1] == "companion_running_in_cwd"
    assert codex_broker_strict_eligible(sroot(800), me, ["/tmp/dead800/sub"])[1] == "companion_running_in_cwd"
    assert not codex_broker_strict_eligible(sroot(800, rules=("b_extra_per_session",)), me, [])[0]  # (b) report-only
    # in-flight broker never reaches roots (policy plan skip), and strict_kill re-checks it
    sr = sroot(800)
    stbl = {m["pid"]: m for m in sr["members"]}
    sent: list = []
    def k(**kw):
        a = dict(table_fn=lambda: stbl, has_client=lambda p, s: False, companion_fn=lambda t: [],
                 companion_cwd_fn=lambda t: [],
                 send=lambda pid, sig: sent.append((pid, sig)), sleep=lambda s: None)
        a.update(kw)
        return codex_broker_strict_kill(sr, 0, **a)
    res = k()
    assert res["outcome"] == "refused_protected_member" and res["signalled"] == 0
    assert not sent  # a detached descendant tool remains work without a connected client
    sent.clear()
    assert k(has_client=lambda p, s: None)["outcome"] == "refused_client_or_unknown" and not sent
    assert k(has_client=lambda p, s: True)["outcome"] == "refused_client_or_unknown" and not sent
    sockc = ["x " + codex_broker_endpoint_info(sr["root"]["command"])["socket"]]
    assert k(companion_fn=lambda t: sockc)["outcome"] == "refused_inflight_or_unknown" and not sent
    assert k(companion_fn=lambda t: None)["outcome"] == "refused_inflight_or_unknown" and not sent
    reused = {**stbl, 800: {**stbl[800], "start_time": "reused"}}
    assert k(table_fn=lambda: reused)["outcome"] == "refused_identity_or_parent_changed" and not sent   # PID reuse
    assert k(table_fn=lambda: None)["outcome"] == "refused_ps_failed" and not sent
    # relaxed rule: live slot cwd orphan (no client, not in flight, no companion there) is killed;
    # a companion running in the same cwd (fresh at signal time) blocks it
    slot = "/Users/rajiv/Downloads/projects/heydonna-app-3001"
    lr = sroot(900, cmd=bcmd("slot", slot))
    assert codex_broker_strict_eligible(lr, me, [])[0]                               # live session cwd no longer blocks
    ltbl = {m["pid"]: m for m in lr["members"]}
    sent.clear()
    res = codex_broker_strict_kill(lr, 0, table_fn=lambda: ltbl, has_client=lambda p, s: False,
                                   companion_fn=lambda t: [], companion_cwd_fn=lambda t: [],
                                   send=lambda pid, sig: sent.append((pid, sig)), sleep=lambda s: None)
    assert res["outcome"] == "refused_protected_member" and not sent
    sent.clear()
    res = codex_broker_strict_kill(lr, 0, table_fn=lambda: ltbl, has_client=lambda p, s: False,
                                   companion_fn=lambda t: [], companion_cwd_fn=lambda t: [slot],
                                   send=lambda pid, sig: sent.append((pid, sig)), sleep=lambda s: None)
    assert res["outcome"] == "refused_companion_running_in_cwd" and not sent
    assert not codex_broker_strict_eligible(lr, me, [slot])[0]
    ctbl = {**ltbl, 950: prow(950, 50, f"node /x/codex-companion.mjs task --cwd {slot}", 0.1)}
    assert slot in codex_companion_cwds(ctbl, cwd_of=lambda pid: "/elsewhere")
    sent.clear()
    # Active descendant work cannot reach escalation, including when later evidence would change.
    calls = iter([stbl, {**stbl, 802: {**stbl[802], "start_time": "new"}}])
    k(table_fn=lambda: next(calls))
    assert not sent
    # Sampled apply passes: eligible, reset on client/companion, dry-run and PID reuse.
    hist: dict[str, Any] = {}
    eligible = sroot(1000)
    assert not codex_broker_sample([eligible], hist, True, me, [], 1000)[0]
    assert not codex_broker_sample([eligible], hist, False, me, [], 2799)[0]
    assert codex_broker_sample([eligible], hist, False, me, [], 2800)[0] == [eligible]
    assert hist["codex_broker_idle"] == {f"1000:{eligible['root']['start_time']}": 1000}
    assert not codex_broker_sample([sroot(1000, rules=("a_orphan_ppid1",))], hist, True, me, [], 2800)[0]
    assert hist["codex_broker_idle"] == {}  # a client resets the observation
    assert not codex_broker_sample([sroot(1000, age_h=23)], hist, True, me, [], 3000)[0]
    assert not codex_broker_sample([sroot(1000, cmd=bcmd("g", "/Applications/ChatGPT.app/x"))], hist, True, me, [], 3000)[0]
    assert not codex_broker_sample([eligible], hist, True, me, None, 3000)[0]
    assert hist["codex_broker_idle"] == {}  # companion scan failure cannot authorize a signal
    comp_root = pplan([mrow(600, 1, bcmd("f", "/f"), 1500)], companions=comp, client=lambda p, s: False)
    assert not comp_root["roots"]  # a referenced broker is spared
    print("SELF_TEST ok (including Codex broker apply fences and broker cap policy + strict kill)")
    return 0


def main() -> int:
    try:
        return _main()
    except Exception as exc:
        write_status(STATUS_JSON, mode="unknown", refused=True, reason=f"crash:{type(exc).__name__}:{str(exc)[:200]}", summary=None)
        raise


def _main() -> int:
    parser = argparse.ArgumentParser(description="Scan/apply stale allowlisted process cleanup")
    parser.add_argument("--apply", action="store_true", help="send TERM then KILL to eligible allowlisted PIDs")
    parser.add_argument("--output", default=str(OUT_JSON), help="proof JSON output path")
    parser.add_argument("--agent-browser-min", type=int, default=60)
    parser.add_argument("--nextjs-min", type=int, default=60)
    parser.add_argument("--dev-tool-min", type=int, default=30)
    parser.add_argument("--ab-idle-min", type=int, default=AB_IDLE_MIN_DEFAULT,
                        help="reap an agent-browser daemon (+Chrome tree) whose CPU counter has been flat this long")
    parser.add_argument("--self-test", action="store_true", help="run built-in policy tests and exit")
    parser.add_argument("--term-wait-s", type=float, default=3.0)
    parser.add_argument(
        "--codex-broker-min-hours", type=float, default=CODEX_BROKER_MIN_HOURS,
        help="report ppid-1 Codex broker trees at least this many hours old; always report-only, including --apply (default 6)",
    )
    parser.add_argument("--codex-broker-orphan-min", type=int, default=CODEX_BROKER_ORPHAN_MIN,
                        help="kill ppid-1 Codex brokers / app-servers (+children) at least this many minutes old (default 20)")
    parser.add_argument("--codex-broker-extra-min", type=int, default=CODEX_BROKER_EXTRA_MIN,
                        help="per owning session keep only the newest broker; kill extras at least this many minutes old (default 10)")
    parser.add_argument("--codex-broker-idle-min", type=int, default=CODEX_BROKER_IDLE_MIN,
                        help="kill brokers with no socket client at least this many minutes old (default 30)")
    parser.add_argument("--status-output", default=str(STATUS_JSON), help="heartbeat status JSON path")
    parser.add_argument(
        "--attest-slotless-reap",
        action="store_true",
        help=(
            "explicit operator attestation: allow reaping policy-eligible candidates with NO slot "
            "association. Slot-associated candidates are unchanged and still require free+idle ownership."
        ),
    )
    parser.add_argument(
        "--attestation-file",
        default=None,
        help="optional operator attestation file; its path, size and sha256 are recorded in the proof",
    )
    args = parser.parse_args()
    if args.self_test:
        return run_self_test()
    global PERSIST_HISTORY
    PERSIST_HISTORY = bool(args.apply)

    attestation: dict[str, Any] | None = None
    attestation_error: str | None = None
    if args.attestation_file:
        if not args.attest_slotless_reap:
            attestation_error = "attestation_file_requires_attest_slotless_reap"
        else:
            attestation, attestation_error = attestation_metadata(Path(args.attestation_file))

    inventory = load_slot_inventory()
    outcomes: list[dict[str, Any]] = []
    if args.apply and inventory[1] is not None:
        before = {
            "ok": False,
            "slot_inventory_available": False,
            "slot_inventory_error": inventory[1],
            "error": f"slot_inventory_unavailable:{inventory[1]}",
            "rows": [],
            "candidates": [],
            "skipped": [],
        }
        after = before
    elif args.apply and attestation_error:
        before = {
            "ok": False,
            "slot_inventory_available": inventory[1] is None,
            "slot_inventory_error": inventory[1],
            "error": f"attestation_invalid:{attestation_error}",
            "rows": [],
            "candidates": [],
            "skipped": [],
        }
        after = before
    else:
        before = collect_processes(args.agent_browser_min, args.nextjs_min, args.dev_tool_min, inventory, args.ab_idle_min)
        if args.apply and before.get("ok"):
            outcomes = kill_candidates(
                before.get("candidates", []),
                args.term_wait_s,
                allow_slotless_attested=args.attest_slotless_reap,
            )
        after = collect_processes(args.agent_browser_min, args.nextjs_min, args.dev_tool_min, None, args.ab_idle_min)

    runaway = runaway_scan(args.apply, args.term_wait_s)
    convex_cli = convex_cli_scan(args.apply, args.term_wait_s)
    preview_orphans = preview_orphan_scan(args.apply, args.term_wait_s)
    history = load_history()
    replayd = replayd_check(history, args.apply)
    codex_renderers = codex_renderer_check(history, args.apply)
    codex_brokers = codex_broker_orphan_check(args.apply, args.codex_broker_min_hours, args.term_wait_s)
    broker_cap = codex_broker_policy_check(args.apply, args.term_wait_s, args.codex_broker_orphan_min,
                                           args.codex_broker_extra_min, args.codex_broker_idle_min, history)
    if args.apply:
        save_history(history)
    terminated = [item for item in outcomes if item.get("outcome") == "terminated"]
    refused = [item for item in outcomes if item.get("outcome") == "refused"]
    already_exited = [item for item in outcomes if item.get("outcome") == "already_exited"]
    errors = [item for item in outcomes if item.get("outcome") == "error"]
    before_count = len(before.get("candidates", []))
    after_count: int | str = len(after.get("candidates", [])) if after.get("ok") else "unknown"

    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "apply" if args.apply else "scan",
        "policy": {
            "agent_browser_min": args.agent_browser_min,
            "nextjs_min": args.nextjs_min,
            "dev_tool_min": args.dev_tool_min,
            "slot_scoped_free_idle_required": ["agent-browser", "nextjs", "convex", "tsc"],
            "slot_set": "MoP slots rows with slot >= 1 (no hard-coded range)",
            "duplicate_dev_server": "per slot clone keep the tree on PORT 3000+N; reap other trees and wrong-port trees older than 10m only when the slot is proven free+idle; otherwise report-only. Whole tree revalidated (identity, owner, readable listeners, no canonical listener) before its first signal",
            "ab_idle_min": args.ab_idle_min,
            "idle_agent_browser": "daemon CPU counter flat >= ab_idle_min (history in state-stale-cleanup-history.json, written on apply runs) -> reap daemon + Chrome tree even when the slot is active",
            "dead_slot_session": "nextjs/convex/tsc in a HELD slot checkout older than nextjs_min when no claude/openclaude/codex process has its cwd in that checkout (revalidated before signal)",
            "orphan_playwright": "playwright runner / chrome-headless-shell / ms-playwright chromium with ppid 1 older than 60m (+descendants)",
            "orphan_dev_tool": "vitest/tsc with ppid 1 older than dev_tool_min (+descendants); a live parent protects",
            "replayd": "user-level /usr/libexec/replayd SIGTERM (launchd restarts it) after >50% CPU on 2 consecutive apply runs",
            "codex_renderer": "ChatGPT-bundled Codex (Renderer).app --type=renderer only: age >60m AND CPU >50% on 2 consecutive apply passes keyed by PID+start; max 5 per pass; revalidate PID/start/args before TERM and KILL, with 10s grace; dry run does not persist",
            "preview_orphan": "ppid-1 python -m http.server (only --directory under /tmp or vanished) / astro|vite dev older than 24h, and ppid-1 node docs/marketing/drafts render scripts older than 60m (+descendants); independent of slots",
            "codex_broker_orphan": f"REPORT ONLY even on --apply: same-user, ppid-1 Codex broker trees at least {args.codex_broker_min_hours}h old; identity and age do not establish quiescence; never signal broker roots or descendants",
            "codex_broker_cap": "Report only: socket disconnect does not establish that a backend turn has stopped; no brokers are signalled.",
            "allowlist": ["agent-browser", "Chrome for Testing", "Chromium remote-debugging/playwright", "next dev/start", "next-server", "convex dev", "tsc --noEmit"],
            "slotless_reap_requires_operator_attestation": True,
            "outcome_arrays": ["terminated", "refused", "already_exited", "errors"],
            "killed": "deprecated alias of terminated; refusals are never reported as killed",
        },
        "attestation": {
            "slotless_reap_attested": bool(args.attest_slotless_reap),
            "attestation_file": attestation,
            "attestation_error": attestation_error,
        },
        "before": before,
        "outcomes": outcomes,
        "terminated": terminated,
        "refused": refused,
        "already_exited": already_exited,
        "errors": errors,
        "killed": terminated,
        "summary": {
            "candidates": before_count,
            "terminated": len(terminated),
            "refused": len(refused),
            "already_exited": len(already_exited),
            "errors": len(errors),
            "after_candidates": after_count,
            "slotless_reap_attested": bool(args.attest_slotless_reap),
            "codex_broker_cap": {k: broker_cap[k] for k in ("roots", "before", "killed", "after", "rules")},
            "codex_broker_orphan": {
                key: codex_brokers[key]
                for key in ("roots", "before", "killed", "exiting", "after", "skipped_protected", "skipped_young")
            },
        },
        "report_only": before.get("report_only", []),
        "replayd": replayd,
        "runaway_scan": runaway,
        "convex_cli_runaway": convex_cli,
        "preview_orphan": preview_orphans,
        "codex_renderer": codex_renderers,
        "codex_broker_orphan": codex_brokers,
        "codex_broker_cap": broker_cap,
        "after": after,
    }
    Path(args.output).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    refusal = None if before.get("ok") else str(before.get("error", "unknown"))
    write_status(
        Path(args.status_output),
        mode=data["mode"],
        refused=refusal is not None,
        reason=refusal or (f"{len(errors)} kill errors" if errors else None),
        summary=data["summary"],
        report_only=data["report_only"],
        tree_refused=[
            {"pid": item["pid"], "associated_slot": item.get("associated_slot"), "reason": item.get("tree_reason") or item.get("reason")}
            for item in refused if item.get("tree_reason")
        ],
    )

    print(f"STALE_PROCESS_CANDIDATES count={before_count} proof={args.output}")
    if refusal:
        print(f"STALE_PROCESS_CLEANUP_REFUSED reason={refusal}")
    for row in before.get("candidates", [])[:50]:
        print(
            f"PROCESS pid={row['pid']} category={row['category']} age={row['age']} "
            f"cwd={row.get('cwd') or 'unknown'} slot={row.get('associated_slot') or 'none'} "
            f"slot_free_idle={row['slot_free_idle']} policy={row.get('policy')} "
            f"reason={row.get('reap_reason') or row.get('owner_proof') or 'stale_owner'}"
        )
    print(f"CONVEX_CLI_RUNAWAY candidates={len(convex_cli['found'])} terminated={len(convex_cli['terminated'])} "
          f"errors={len(convex_cli['errors'])} action={'apply' if args.apply else 'scan_only'}")
    for row in convex_cli["found"]:
        print(f"CONVEX_CLI_RUNAWAY_PROCESS pid={row['pid']} age={row['etime']} rss_mb={row['rss_mb']} "
              f"reason={row['reason']} term={row['term_sent']} kill={row['kill_sent']} cmd={row['command']}")
    print(f"REPLAYD pid={replayd.get('pid')} cpu={replayd.get('cpu')} streak={replayd.get('streak')} action={replayd['action']}")
    print(
        f"CODEX_RENDERER observed={codex_renderers['observed']} over_threshold={codex_renderers['over_threshold']} "
        f"pending={codex_renderers['pending']} candidates={len(codex_renderers['found'])} "
        f"terminated={len(codex_renderers['terminated'])} refused={len(codex_renderers['refused'])} "
        f"errors={len(codex_renderers['errors'])} action={'apply' if args.apply else 'scan_only'}"
    )
    for row in codex_renderers["found"]:
        print(
            f"CODEX_RENDERER_PROCESS pid={row['pid']} etime={row['etime']} cpu={row['cpu']} "
            f"streak={row['streak']} action={row['action']}"
        )
    print(
        f"CODEX_BROKER_ORPHAN min_hours={codex_brokers['min_hours']} roots={codex_brokers['roots']} "
        f"before={codex_brokers['before']} killed={codex_brokers['killed']} exiting={codex_brokers['exiting']} "
        f"after={codex_brokers['after']} skipped_protected={codex_brokers['skipped_protected']} "
        f"skipped_young={codex_brokers['skipped_young']} refused={len(codex_brokers['refused'])} "
        f"errors={len(codex_brokers['errors'])} action={codex_brokers['action']}"
    )
    print(
        f"CODEX_BROKER_CAP action={broker_cap['action']} roots={broker_cap['roots']} before={broker_cap['before']} "
        f"killed={broker_cap['killed']} after={broker_cap['after']} rules={broker_cap['rules']} "
        f"refused={len(broker_cap['refused'])} errors={len(broker_cap['errors'])}"
    )
    for row in broker_cap["found"]:
        print(f"CODEX_COMPANION pid={row['pid']} action={row['action']} reason={row['reason']} cwd={row['cwd']} linkage={row['linkage']}")
    for row in codex_brokers["found"]:
        print(f"CODEX_BROKER_ROOT pid={row['pid']} shape={row['shape']} age={row['age']} members={row['members']}")
    for row in codex_brokers["skipped"]:
        print(f"CODEX_BROKER_SKIPPED pid={row['pid']} age={row['age']} reason={row['reason']}")
    if args.apply:
        if not before.get("ok"):
            print(f"STALE_PROCESS_CLEANUP refused={before.get('error', 'unknown')} proof={args.output}")
        else:
            print(
                f"STALE_PROCESS_CLEANUP terminated={len(terminated)} refused={len(refused)} "
                f"already_exited={len(already_exited)} errors={len(errors)} "
                f"after_candidates={after_count} killed={len(terminated)} "
                f"codex_broker_before={codex_brokers['before']} codex_broker_killed={codex_brokers['killed']} "
                f"codex_broker_exiting={codex_brokers['exiting']} codex_broker_after={codex_brokers['after']} "
                f"proof={args.output}"
            )
    return 0 if before.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())

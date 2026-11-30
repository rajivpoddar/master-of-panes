#!/usr/bin/env -S python3 -I
"""Bounded pi loop detection over completed calls and assistant reasoning hashes.

The live-only legacy loop_detector.py stays untouched for pre-release rollback.
Replay: python3 -I stall_detector.py --replay LANE.jsonl
"""
import hashlib
import json
import os
import re
import sys
import time
from collections import deque

MAX_PERIOD, CYCLE_REPEATS = 4, 2
DEFAULT_THRESHOLD, DEFAULT_WINDOW, DEFAULT_HISTORY = 3, 600, 20
REDACT = [
    (r"\b(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-)[A-Za-z0-9_-]{10,}|\bAKIA[0-9A-Z]{16}", "[redacted]"),
    (r"(?i)(\b(?:bearer|token|basic)\s+)\S+", r"\1[redacted]"),
    (r"(?i)(\b[\w-]*(?:token|secret|password|passwd|api[_-]?key|auth)[\w-]*[\"']?\s*[:=]\s*)[^\s,;]+",
     r"\1[redacted]"),
]


def redact(text):
    for key, value in os.environ.items():
        if len(value) >= 6 and re.search(r"token|secret|password|api.?key", key, re.I):
            text = text.replace(value, "[redacted]")
    for pattern, replacement in REDACT:
        text = re.sub(pattern, replacement, text)
    return text


def norm(text):
    return " ".join(text.split())


def digest(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def env_num(key, default, low, high):
    try:
        value = int(os.environ.get(key) or default)
    except ValueError:
        value = default
    return min(high, max(low, value))


def enabled():
    return (os.environ.get("PROXY_PI_LOOP_DETECT") or "1").strip().lower() not in ("0", "false", "off", "no")


def call_signature(event):
    tool = event.get("toolName") or "tool"
    args = event.get("args") or {}
    command = args.get("command") if isinstance(args, dict) else None
    if isinstance(command, str):
        return digest(f"{tool}\0{command.strip()}"), redact(norm(command))[:200]
    return digest(f"{tool}\0{json.dumps(args, sort_keys=True)}"), tool


def result_text(event):
    result = event.get("result")
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return "\n".join(b["text"] for b in result.get("content") or []
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


class LoopDetector:
    def __init__(self):
        self.threshold = env_num("PROXY_PI_LOOP_THRESHOLD", DEFAULT_THRESHOLD, 2, 10)
        self.window = env_num("PROXY_PI_LOOP_WINDOW", DEFAULT_WINDOW, 1, 86400)
        size = env_num("PROXY_PI_LOOP_HISTORY", DEFAULT_HISTORY, max(self.threshold, CYCLE_REPEATS * MAX_PERIOD), 100)
        self.calls, self.thoughts = deque(maxlen=size), deque(maxlen=size)
        self.starts, self.seen = {}, set()
        self.paused = False

    def reset_for_steer(self):
        # A detection is a separate episode, not the other signal from the same turn.
        self.calls.clear()
        self.thoughts.clear()
        self.starts.clear()
        self.paused = True

    def observe(self, event, now=None):
        ty, cid = event.get("type"), event.get("toolCallId")
        now = time.monotonic() if now is None else now
        msg = event.get("message") or {}
        if ty == "message_start" and msg.get("role") == "assistant":
            self.paused = False
        if self.paused:
            return None
        if ty == "message_end" and msg.get("role") == "assistant" and msg.get("stopReason") in ("toolUse", "length"):
            return self.observe_thought(msg, now)
        if ty == "tool_execution_start" and cid and cid not in self.seen:
            self.starts[cid] = call_signature(event)
        if ty != "tool_execution_end" or not cid or cid in self.seen:
            return None
        sig = self.starts.pop(cid, None)
        if not sig:
            return None
        self.seen.add(cid)
        key, display = sig
        output = result_text(event)
        signature = (key, digest(f"{bool(event.get('isError'))}\0{output}"))
        self.calls.append((signature, display, now))
        recent = list(self.calls)
        for period in range(1, MAX_PERIOD + 1):
            repeats = self.threshold if period == 1 else CYCLE_REPEATS
            size = period * repeats
            if len(recent) < size or now - recent[-size][2] > self.window:
                continue
            cycle = recent[-size:]
            signatures = [record[0] for record in cycle]
            # No shorter period or same-command/alternating-output pattern masquerading as a command cycle.
            if period > 1 and (len({sig[0] for sig in signatures[:period]}) < 2
                               or any(period % p == 0 and signatures[:period] == signatures[:p] * (period // p)
                                      for p in range(1, period))):
                continue
            if signatures == signatures[:period] * repeats:
                commands = [record[1] for record in cycle[:period]]
                return {"trigger": "consecutive_same_result" if period == 1 else "repeated_tool_cycle",
                        "period": period, "count": repeats, "command": " → ".join(commands),
                        "result_hashes": [record[0][1] for record in cycle[:period]]}
        return None

    def observe_thought(self, message, now):
        text = norm("\n".join(b["thinking"] for b in message.get("content") or []
                              if isinstance(b, dict) and b.get("type") == "thinking" and isinstance(b.get("thinking"), str)))
        if not text:
            return None
        sha = digest(text)
        self.thoughts.append((sha, now))
        if sum(key == sha and now - ts <= self.window for key, ts in self.thoughts) >= self.threshold:
            return {"trigger": "repeated_reasoning", "count": self.threshold, "reasoning_sha": sha}
        return None


def describe(hit):
    if hit["trigger"] == "repeated_reasoning":
        return f"the same reasoning recurred {hit['count']} times (hash {hit['reasoning_sha']})"
    return (f"a {hit['period']}-call cycle repeated {hit['count']} times with the same results: "
            f"{hit['command']} (result hashes {', '.join(hit['result_hashes'])})")


def inject_text(hit):
    return (f"Loop detected: {describe(hit)}. Stop retrying. Change approach, use a different bounded check, "
            "or report BLOCKED with the exact missing evidence. A second loop stops this lane.")


def notify_text(lane, hit):
    return f"Loop detected in pi lane {lane}: {describe(hit)}. The lane was told to stop retrying and change approach."


def replay(path):
    detector = LoopDetector()
    clock = 0
    with open(path, errors="replace") as fh:
        for line in fh:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            ts = (event.get("message") or {}).get("timestamp")
            if isinstance(ts, (int, float)):
                clock = ts / 1000
            hit = detector.observe(event, now=clock)
            if hit:
                print(json.dumps(hit, ensure_ascii=False))
                detector.reset_for_steer()


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--replay":
        sys.exit("usage: stall_detector.py --replay LANE.jsonl")
    replay(sys.argv[2])

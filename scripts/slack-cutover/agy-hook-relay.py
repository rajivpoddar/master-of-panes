#!/usr/bin/env python3
"""Forward only the pinned CTO pane's launcher hooks.

Return before reading stdin or the hook token unless this process has both
the pinned CTO pane id and the launcher context written before agy exec.
Any other agy session, including another tmux pane, emits nothing.
"""
import http.client
import json
import os
from pathlib import Path
import re
import sys


PANE_RE = re.compile(r"%\d+\Z")
PID_RE = re.compile(r"\d+\Z")


def read_key(path, key):
    try:
        text = path.read_text()
    except OSError:
        return ""
    export_prefix = f"export {key}="
    prefix = f"{key}="
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(export_prefix):
            value = line[len(export_prefix):]
        elif line.startswith(prefix):
            value = line[len(prefix):]
        else:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value
    return ""


def identity_ok():
    """True only for the pinned pane started by launch-cto-agy.sh.

    Uses the environment, the pane pin, and the launcher context file.
    Does not read stdin or the hook token.
    """
    pane = os.environ.get("TMUX_PANE", "")
    pid = os.environ.get("MOP_CTO_AGY_PID", "")
    home = os.environ.get("AGY_HOME", "")
    if PANE_RE.fullmatch(pane) is None or PID_RE.fullmatch(pid) is None:
        return False
    if not home.startswith("/") or "\n" in home or "\x00" in home:
        return False
    pin = Path.home() / ".config" / "heydonna" / "cto-tmux-pane.env"
    context = Path(home) / ".mop" / "launcher-context"
    return (
        read_key(pin, "CTO_TMUX_PANE") == pane
        and read_key(context, "CTO_TMUX_PANE") == pane
        and read_key(context, "MOP_CTO_AGY_PID") == pid
        and read_key(context, "AGY_HOME") == home
    )


def relay_authorized():
    payload = json.load(sys.stdin)
    if not isinstance(payload, dict) or payload.get("hookEventName") not in {"PreInvocation", "PostInvocation", "Stop"}:
        return
    payload["paneId"] = os.environ["TMUX_PANE"]
    payload["agentPid"] = os.environ["MOP_CTO_AGY_PID"]
    token = Path(os.environ["AGY_HOME"], ".mop", "hook-token").read_text().strip()
    fields = {"hookEventName", "conversationId", "cwd", "lastUserInput", "invocationNum", "fullyIdle", "terminationReason", "paneId", "agentPid"}
    if payload["hookEventName"] != "PreInvocation":
        fields.remove("lastUserInput")
    body = {k: v for k, v in payload.items() if k in fields}
    conn = http.client.HTTPConnection("127.0.0.1", int(os.environ.get("MOP_PORT", "3100")), timeout=1.5)
    try:
        conn.request("POST", "/hooks/cto", json.dumps(body), {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        conn.getresponse().close()
    finally:
        conn.close()


def main():
    try:
        if not identity_ok():
            return
        relay_authorized()
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        pass  # Fail open, and never log prompt text or tokens.


if __name__ == "__main__":
    main()
    print("{}", flush=True)

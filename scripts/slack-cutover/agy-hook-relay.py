#!/usr/bin/env python3
"""Forward only the launcher's agy lifecycle hooks; never influence an agy turn."""
import http.client
import json
import os
from pathlib import Path
import sys


def relay():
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


if __name__ == "__main__":
    try:
        relay()
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        pass  # Fail open, and never log prompt text or tokens.
    print("{}")

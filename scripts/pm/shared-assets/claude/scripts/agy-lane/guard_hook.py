#!/usr/bin/env python3
"""PreToolUse hook for an agy proxy lane: applies the lane's own settings.json guards to run_command.

agy has no Claude settings loader, so agy-lane/claude writes <workspace>/.agents/hooks.json (an --add-dir workspace, never the global
~/.gemini config) that runs this script before every run_command. It enforces, for the shell command about to run, the SAME two things the
launcher wrote into the lane's settings file for a Claude lane (proxy_settings.settings):
  * permissions.deny entries of the form Bash(<glob>): the command, and each of its && / || / ; / | / newline segments, is matched
    with fnmatch, so "git reset --hard*" also blocks "cd x && git reset --hard";
  * hooks.PreToolUse command hooks whose matcher selects Bash: each gets the Claude-shaped payload on stdin; exit 2 or a JSON
    permissionDecision/decision of deny|block refuses the command and relays the reason, as Claude does. Any other hook outcome (including
    a crash or timeout) allows, as Claude's hooks do.
agy treats an empty {} answer as DENY (CTO-pane lesson), so every path ends in an explicit {"decision": "allow"|"deny"}. An unreadable
settings file or payload denies (fail closed). Read-only tools (view_file and friends) are not hooked: the bulk-read guard that Claude
runs on Read is not applied to agy's file viewer.
"""
import fnmatch
import json
import os
import re
import subprocess
import sys

SEGMENT = re.compile(r"&&|\|\||;|\||\n")


def answer(decision, reason=""):
    out = {"decision": decision}
    if reason:
        out["reason"] = reason
    print(json.dumps(out))
    sys.exit(0)


def deny_patterns(settings):
    perms = settings.get("permissions") if isinstance(settings, dict) else None
    entries = perms.get("deny") if isinstance(perms, dict) else None
    found = []
    for entry in entries or []:
        m = re.fullmatch(r"Bash\((.*)\)", entry, re.S) if isinstance(entry, str) else None
        if m:
            found.append(m.group(1))
    return found


def matches_bash(matcher):
    if matcher in (None, "", "*"):
        return True
    try:
        return re.fullmatch(matcher, "Bash") is not None
    except re.error:
        return False


def hook_verdict(entry, claude_payload, cwd):
    """(deny?, reason) for one settings hook entry; never raises."""
    command = entry.get("command") if isinstance(entry, dict) else None
    if not isinstance(command, str) or not command.strip() or entry.get("type", "command") != "command":
        return False, ""
    timeout = entry.get("timeout") if isinstance(entry.get("timeout"), (int, float)) else 8
    env = {**os.environ, "CLAUDE_PROJECT_DIR": cwd or os.getcwd()}
    try:
        run = subprocess.run(["bash", "-c", command], input=claude_payload, capture_output=True, text=True, env=env,
                             cwd=cwd or None, timeout=max(1, min(float(timeout), 30)))
    except (OSError, subprocess.SubprocessError, ValueError):
        return False, ""
    if run.returncode == 2:
        return True, (run.stderr.strip() or run.stdout.strip() or "blocked by a lane guard hook")[:1500]
    try:
        out = json.loads(run.stdout) if run.stdout.strip().startswith("{") else {}
    except ValueError:
        out = {}
    spec = out.get("hookSpecificOutput") if isinstance(out, dict) else None
    if isinstance(spec, dict) and spec.get("permissionDecision") == "deny":
        return True, str(spec.get("permissionDecisionReason") or "blocked by a lane guard hook")[:1500]
    if isinstance(out, dict) and out.get("decision") in ("deny", "block"):
        return True, str(out.get("reason") or "blocked by a lane guard hook")[:1500]
    return False, ""


def main(argv):
    path = argv[argv.index("--settings") + 1] if "--settings" in argv and argv.index("--settings") + 1 < len(argv) else ""
    try:
        with open(path, encoding="utf-8") as fh:
            settings = json.load(fh)
        payload = json.load(sys.stdin)
    except (OSError, ValueError):
        answer("deny", "agy lane guard: the lane settings or the tool payload could not be read (fail closed)")
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    params = call.get("args") if isinstance(call, dict) else None
    command = params.get("CommandLine") if isinstance(params, dict) else None
    if not isinstance(command, str) or not command.strip():
        answer("deny", "agy lane guard: no shell command in the tool call (fail closed)")
    parts = [command, *(p.strip() for p in SEGMENT.split(command))]
    for pattern in deny_patterns(settings):
        if any(p and fnmatch.fnmatchcase(p, pattern) for p in parts):
            answer("deny", "Blocked by the proxy lane's permission rules (Bash(" + pattern + ")).")
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    claude_payload = json.dumps({"session_id": payload.get("conversationId") or "", "cwd": cwd, "hook_event_name": "PreToolUse",
                                 "tool_name": "Bash", "tool_input": {"command": command}})
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    groups = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    for group in groups or []:
        if not isinstance(group, dict) or not matches_bash(group.get("matcher")):
            continue
        for entry in group.get("hooks") or []:
            denied, reason = hook_verdict(entry, claude_payload, cwd)
            if denied:
                answer("deny", reason)
    answer("allow")


if __name__ == "__main__":
    main(sys.argv[1:])

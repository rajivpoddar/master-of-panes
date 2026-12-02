#!/usr/bin/env python3
"""Forward only the pinned CTO pane's launcher hooks and gate its shell commands.

Return before reading stdin or the hook token unless this process has both
the pinned CTO pane id and the launcher context written before agy exec.
Any other agy session, including another tmux pane, emits nothing.

PreToolUse (matcher run_command) answers deny for destructive commands and
allow for everything else, so the pinned pane never waits on a permission
prompt. Rajiv D0AMF0XE6TS thread 1796105846.951199, ts 1796196789.241999.
"""
import http.client
import json
import os
from pathlib import Path
import re
import shlex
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


WRAPPERS = {"sudo", "env", "command", "nohup", "time", "xargs", "exec", "nice", "builtin", "stdbuf", "timeout"}
SEGMENT_SPLIT = re.compile(r"\$\(|[;&|\n`()]+")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
SHELLS = {"bash", "sh", "zsh", "dash", "eval"}
MAX_DEPTH = 4


def short_flags(arg, letters):
    return re.fullmatch(r"-[A-Za-z]+", arg) is not None and any(c in arg[1:] for c in letters)


def git_subcommand(args):
    """Return (subcommand, its arguments), skipping git's global options."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in GIT_GLOBAL_WITH_VALUE:
            i += 2
        elif arg.startswith("-"):
            i += 1
        else:
            return arg, args[i + 1:]
    return "", []


def strip_wrappers(tokens):
    """Drop leading env assignments and wrapper commands (sudo, env, timeout 5, ...)."""
    while tokens:
        head = os.path.basename(tokens[0])
        if ASSIGNMENT.match(tokens[0]) or head in WRAPPERS:
            tokens = tokens[1:]
            while tokens and (tokens[0].startswith("-") or (head == "timeout" and re.fullmatch(r"[0-9.]+[smhd]?", tokens[0]))):
                tokens = tokens[1:]
        else:
            break
    return tokens


def destructive_reason(tokens):
    """Reason for one command's tokens, or None. tokens[0] is the command word."""
    if not tokens:
        return None
    name, args = os.path.basename(tokens[0]), tokens[1:]
    if name == "rm" and any(a == "--recursive" or short_flags(a, "rR") for a in args):
        return "recursive remove"
    if name != "git":
        return None
    sub, rest = git_subcommand(args)
    if sub == "reset" and any(a.startswith("--hard") for a in rest):
        return "git reset --hard"
    if sub == "restore":
        return "git restore"
    if sub == "clean" and any(a == "--force" or short_flags(a, "f") for a in rest):
        return "git clean -f"
    if sub == "push" and any(
        a in ("--force", "--force-if-includes") or a.startswith("--force-with-lease") or short_flags(a, "f") or re.match(r"\+\S", a)
        for a in rest
    ):
        return "git push --force"
    return None


def command_reason(command, depth=0):
    """Scan every shell segment, and any quoted string that is itself a command line (bash -c '...')."""
    for segment in SEGMENT_SPLIT.split(command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        tokens = strip_wrappers(tokens)
        reason = destructive_reason(tokens)
        if reason:
            return reason
        if depth < MAX_DEPTH and tokens and os.path.basename(tokens[0]) in SHELLS:
            for token in tokens[1:]:
                if " " in token:
                    reason = command_reason(token, depth + 1)
                    if reason:
                        return reason
    return None


def pretool_decision(payload):
    """allow, or deny for a destructive run_command.

    A missing, blank, or non-string CommandLine is refused before the command
    policy. An empty command used to become "" and then allow. Any other parse
    failure denies rather than letting a command through.
    """
    try:
        call = payload.get("toolCall") or {}
        if not isinstance(call, dict) or call.get("name") != "run_command":
            return {}
        args = call.get("args")
        if not isinstance(args, dict) or "CommandLine" not in args:
            return {"decision": "deny", "reason": "Blocked: run_command is missing a command."}
        command = args.get("CommandLine")
        if not isinstance(command, str) or command.strip() == "":
            return {"decision": "deny", "reason": "Blocked: run_command is missing a command."}
        reason = command_reason(command)
    except Exception:
        return {"decision": "deny", "reason": "Blocked: the CTO command guard could not parse this command."}
    if reason:
        return {"decision": "deny", "reason": f"Blocked destructive command ({reason}). Use a non-destructive alternative or ask Rajiv."}
    return {"decision": "allow"}


def relay_authorized(payload):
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
    out = {}
    try:
        if identity_ok():
            payload = json.load(sys.stdin)
            if isinstance(payload, dict) and payload.get("hookEventName") == "PreToolUse":
                out = pretool_decision(payload)
            else:
                relay_authorized(payload)
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        pass  # Lifecycle relay fails open, and never logs prompt text or tokens.
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    main()

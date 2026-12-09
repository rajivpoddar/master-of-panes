#!/usr/bin/env python3
"""PreToolUse hook for hd-builder lanes: deny read-only tools while the harness read-block marker exists.

    read_block_hook.py <marker>     (the tool call payload is on stdin)

harness_guard.Guard writes the marker (block_marker(job dir)) when an hd-builder lane reaches turn 25 with no Edit,
Write, commit, push or box run, and removes it at the first progress. While it exists, Read, Grep, Glob and read-only
Bash (harness_guard.read_only_tool) exit 2 with BLOCK_MESSAGE on stderr, which the CLI returns to the model. Everything
else, including Edit, Write and any Bash that is not read-only, is allowed. Any error here allows the call: this hook
must never be the reason a lane cannot work. Rajiv C0ALZJHGE49 ts 1796398693.674389 (PM amendment).
"""
import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # python -I does not add the script directory


def remote_launch(command):
    # Detect the script invocation, not a read of the script. Status and teardown remain available.
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()\n')
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    segments = [[]]
    for token in tokens:
        if token and all(c in ';&|()' for c in token):
            segments.append([])
        else:
            segments[-1].append(token)
    for segment in segments:
        while segment and re.fullmatch(r'[A-Za-z_]\w*=.*', segment[0]):
            segment.pop(0)
        if segment and os.path.basename(segment[0]) in ('bash', 'sh', 'zsh'):
            segment.pop(0)
        if not segment:
            continue
        script = os.path.basename(segment[0])
        if script in ('$RTB', '${RTB}'):
            script = 'remote-test-box.sh'
        if script not in ('remote-box-run.sh', 'remote-browser-box.sh', 'remote-test-box.sh'):
            continue
        action = segment[1] if len(segment) > 1 else ''
        if script == 'remote-box-run.sh' or action not in ('status', 'down', 'release', 'wait-ready', 'ip', 'fetch'):
            return True
    return False


def final_allowed(name, args, handoff):
    args = args if isinstance(args, dict) else {}
    if name.lower() in ('write', 'edit'):
        path = args.get('file_path') or args.get('path')
        return bool(handoff and isinstance(path, str) and Path(path).resolve() == Path(handoff).resolve())
    if name.lower() != 'bash':
        return False
    command = args.get('command') or ''
    # Only a single literal command, never shell composition or command substitution.
    if not isinstance(command, str) or re.search(r'[;&|<>`$\n\r]', command):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words:
        return False
    if words[0] == 'git':
        i = 1
        while i < len(words) and words[i] in ('-C', '--git-dir', '--work-tree'):
            i += 2
        return i < len(words) and words[i] == 'push'
    return len(words) >= 3 and words[:3] == ['gh', 'pr', 'comment']


def main(argv):
    if len(argv) < 2:
        return 0
    try:
        import harness_guard
        marker = Path(argv[1])
        wrap = marker.parent / 'wrapup-block'
        if not marker.is_file() and not wrap.is_file():
            return 0
        payload = json.load(sys.stdin)
        name, args = payload.get('tool_name') or '', payload.get('tool_input') or {}
        level = int(wrap.read_text().strip()) if wrap.is_file() else 0
        if level >= 2 and not final_allowed(name, args, argv[2] if len(argv) > 2 else ''):
            sys.stderr.write('Three minutes remain: only git push, gh pr comment and writes to your handoff file are allowed. Emit RESULT_BEGIN ... RESULT_END and HANDOFF: now.\n')
            return 2
        if level == 1 and name.lower() == 'bash' and remote_launch(args.get('command') or ''):
            sys.stderr.write('Ten minutes remain: do not launch new remote-box work; push and emit RESULT_BEGIN ... RESULT_END and HANDOFF: now.\n')
            return 2
        if marker.is_file() and harness_guard.read_only_tool(name, args):
            sys.stderr.write(harness_guard.BLOCK_MESSAGE + '\n')
            return 2
    except Exception:
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))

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
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # python -I does not add the script directory


def main(argv):
    if len(argv) < 2 or not Path(argv[1]).is_file():
        return 0
    try:
        import harness_guard
        payload = json.load(sys.stdin)
        name, args = payload.get('tool_name'), payload.get('tool_input')
        if harness_guard.read_only_tool(name, args):
            sys.stderr.write(harness_guard.BLOCK_MESSAGE + '\n')
            return 2
    except Exception:
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))

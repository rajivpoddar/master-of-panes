#!/usr/bin/env python3
"""Fake `pi` for pi-lane shim tests (test fixture, not a product script).

Speaks BOTH protocols the shim has used, so the old and new shim can be compared on identical output:
  * `--mode json` (old shim): prompt comes from the trailing `@file` argument; prints a session header, then events.
  * `--mode rpc`  (new shim): reads JSONL commands on stdin (`prompt`, `steer`), answers each with a `response`,
    keeps stdin open until the shim closes it (EOF => exit 0), like real pi.
Both run FAKE_PI_TURNS turns of FAKE_PI_WAIT seconds each and emit the same turn/message events. In rpc mode any `steer`
received during a turn is echoed into that turn's assistant text so tests can see it arrived mid-run.
Every command and argv is appended to the file in FAKE_PI_LOG (one JSON object per line).
"""
import json
import os
import queue
import sys
import threading
import time

ARGS = sys.argv[1:]
LOG = os.environ.get("FAKE_PI_LOG") or os.devnull
TURNS = int(os.environ.get("FAKE_PI_TURNS") or 3)
WAIT = float(os.environ.get("FAKE_PI_WAIT") or 0.2)
MODE = ARGS[ARGS.index("--mode") + 1] if "--mode" in ARGS else "text"


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def rec(obj):
    with open(LOG, "a") as fh:
        fh.write(json.dumps(obj) + "\n")


def assistant(text):
    return {"role": "assistant", "model": "fake", "content": [{"type": "text", "text": text}],
            "usage": {"input": 3, "output": 2}, "stopReason": "stop"}


def run_turns(steer_q):
    out({"type": "agent_start"})
    text = ""
    for i in range(TURNS):
        out({"type": "turn_start"})
        steered = []
        deadline = time.time() + WAIT
        while time.time() < deadline:
            if steer_q is not None:
                try:
                    cmd = steer_q.get(timeout=0.02)
                    rec({"steer_seen_in_turn": i + 1, "message": cmd["message"]})
                    out({"id": cmd.get("id"), "type": "response", "command": "steer", "success": True})
                    steered.append(cmd["message"])
                except queue.Empty:
                    pass
            else:
                time.sleep(0.02)
        text = f"turn {i + 1}" + "".join(f" | steer:{s}" for s in steered)
        out({"type": "message_update", "message": assistant(text), "assistantMessageEvent": {"type": "text_delta"}})
        out({"type": "message_end", "message": assistant(text)})
        out({"type": "turn_end", "message": assistant(text), "toolResults": []})
    out({"type": "agent_end", "messages": []})


def main():
    rec({"argv": ARGS, "mode": MODE})
    if MODE == "json":
        prompt_file = [a for a in ARGS if a.startswith("@")][-1][1:]
        with open(prompt_file) as fh:
            rec({"prompt": fh.read()})
        out({"type": "session", "id": ARGS[ARGS.index("--session-id") + 1]})  # real pi echoes --session-id
        run_turns(None)
        return 0
    cmds = queue.Queue()
    steer_q = queue.Queue()

    def reader():
        for line in sys.stdin:
            if line.strip():
                cmds.put(json.loads(line))
        cmds.put(None)  # EOF

    threading.Thread(target=reader, daemon=True).start()
    while True:
        cmd = cmds.get()
        if cmd is None:
            rec({"stdin_eof": True})
            return 0
        rec({"cmd": cmd})
        if cmd.get("type") == "prompt":
            out({"id": cmd.get("id"), "type": "response", "command": "prompt", "success": True})

            def pump():  # forward later steer commands to the running turn loop
                while True:
                    c = cmds.get()
                    if c is None:
                        rec({"stdin_eof": True})
                        os._exit(0)
                    rec({"cmd": c})
                    if c.get("type") == "steer":
                        steer_q.put(c)

            threading.Thread(target=pump, daemon=True).start()
            run_turns(steer_q)
            while True:  # real rpc pi stays alive until stdin closes
                time.sleep(0.05)


if __name__ == "__main__":
    sys.exit(main())

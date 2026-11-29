#!/usr/bin/env python3
"""Fake rpc `pi` for the context-budget and RESULT_END tests (test fixture, not a product script).

Scenario via FAKE_PI_SCENARIO:
  compact  : first prompt runs tool turns whose usage grows past 70% of the window (stopReason toolUse). A `compact` command
             aborts the run (aborted message_end + agent_end), emits compaction_start/end and the `response`; the next
             `prompt` runs one short final turn ("DONE after compaction") and ends. Usage after compaction is small.
  resultend: one turn (stopReason "stop", tool-free) whose text holds a fully valid RESULT block (40-hex head, known verdict,
             no DONE: line), then the process keeps running (real pi would idle on stdin) so the test proves the shim ends
             the lane itself.
  bad_head / bad_verdict / length / error / tool_call: the same RESULT text but invalid or on a non-terminal message (head
             "abc"; verdict "MAYBE"; stopReason length; stopReason error; a toolUse turn carrying a tool call). Then a normal
             agent_end, so the shim must NOT use the RESULT_END shortcut (the log then ends with stdin_eof, not a kill).
  placeholder: one turn quoting the brief's RESULT template (not JSON), then a normal finish.
Every command is appended to FAKE_PI_LOG as JSON.
"""
import json
import os
import queue
import sys
import threading
import time

SCENARIO = os.environ.get("FAKE_PI_SCENARIO") or "compact"
LOG = os.environ.get("FAKE_PI_LOG") or os.devnull
WINDOW = 262144


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def rec(obj):
    with open(LOG, "a") as fh:
        fh.write(json.dumps(obj) + "\n")


def msg(text, ctx, stop, tool=False, error=None):
    content = [{"type": "text", "text": text}] if text else []
    if tool:
        content.append({"type": "toolCall", "id": "t1", "name": "bash", "arguments": {"command": "true"}})
    m = {"role": "assistant", "model": "fake", "content": content, "stopReason": stop,
         "usage": {"input": ctx - 10, "output": 10, "cacheRead": 0, "cacheWrite": 0, "totalTokens": ctx}}
    if error:
        m["errorMessage"] = error
    return m


def turn(m):
    out({"type": "turn_start"})
    out({"type": "message_end", "message": m})
    out({"type": "turn_end", "message": m, "toolResults": []})


HEAD40 = "0123456789abcdef0123456789abcdef01234567"


def result_text(head=HEAD40, verdict="DONE"):
    return ('All done.\nRESULT_BEGIN\n{"lane": "proxy-x", "type": "t", "issue": null, "pr": null, "head": "%s", '
            '"verdict": "%s", "proof_links": [], "next_stage": null, "notes": "short lane ok"}\nRESULT_END\n' % (head, verdict))


RESULT_TEXT = result_text()
TEMPLATE_TEXT = ('Format:\nRESULT_BEGIN\n{"lane": "x", "head": "<40-hex sha>", "verdict": "<DONE|BLOCKED>", '
                 '"proof_links": [...]}\nRESULT_END\nDONE: template only')


def main():
    cmds = queue.Queue()

    def reader():
        for line in sys.stdin:
            if line.strip():
                cmds.put(json.loads(line))
        cmds.put(None)

    threading.Thread(target=reader, daemon=True).start()
    aborted = threading.Event()
    prompts = 0
    while True:
        cmd = cmds.get()
        if cmd is None:
            rec({"stdin_eof": True})
            return 0
        rec({"cmd": cmd})
        t = cmd.get("type")
        if t == "prompt":
            prompts += 1
            out({"id": cmd.get("id"), "type": "response", "command": "prompt", "success": True})
            out({"type": "agent_start"})
            if SCENARIO == "resultend":
                turn(msg(RESULT_TEXT, 5000, "stop"))
                time.sleep(3600)  # pi idles until killed; the shim must not wait for agent_end
            elif SCENARIO in ("bad_head", "bad_verdict", "length", "error", "tool_call"):
                if SCENARIO == "bad_head":
                    m = msg(result_text(head="abc"), 5000, "stop")
                elif SCENARIO == "bad_verdict":
                    m = msg(result_text(verdict="MAYBE"), 5000, "stop")
                elif SCENARIO == "length":
                    m = msg(RESULT_TEXT, 5000, "length")
                elif SCENARIO == "error":
                    m = msg(RESULT_TEXT, 5000, "error", error="provider error")
                else:
                    m = msg(RESULT_TEXT, 5000, "toolUse", tool=True)
                turn(m)
                out({"type": "agent_end", "messages": []})
            elif SCENARIO == "placeholder":
                turn(msg(TEMPLATE_TEXT, 5000, "stop"))
                out({"type": "agent_end", "messages": []})
            elif prompts == 1:  # compact scenario, first run: grow past 70% (183500) while tools are used
                for ctx in (60000, 120000, 190000):
                    turn(msg("", ctx, "toolUse", tool=True))
                    time.sleep(0.15)
                # the shim sent compact at turn_end(190000): pi aborts the next request, then compacts
                deadline = time.time() + 5
                while time.time() < deadline:
                    try:
                        c = cmds.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if c is None:
                        return 0
                    rec({"cmd": c})
                    if c.get("type") == "compact":
                        out({"type": "turn_start"})
                        am = msg("", 190000, "aborted", error="Request was aborted")
                        out({"type": "message_end", "message": am})
                        out({"type": "turn_end", "message": am, "toolResults": []})
                        out({"type": "agent_end", "messages": []})
                        out({"type": "compaction_start", "reason": "manual"})
                        out({"type": "compaction_end", "reason": "manual", "aborted": False, "willRetry": False})
                        out({"id": c.get("id"), "type": "response", "command": "compact", "success": True,
                             "data": {"summary": "s", "tokensBefore": 190000}})
                        break
                else:
                    out({"type": "agent_end", "messages": []})  # shim never compacted: finishes as before
            else:  # the continue prompt after compaction
                turn(msg("DONE after compaction", 9000, "stop"))
                out({"type": "agent_end", "messages": []})


if __name__ == "__main__":
    sys.exit(main())

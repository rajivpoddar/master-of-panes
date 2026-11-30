"""Pi stall regressions; fake RPC peer, no Spark, box, Slack or PM delivery."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts"
PI = SCRIPTS / "pi-lane"
LOOP = importlib.util.spec_from_file_location("pi_stall_detector", PI / "stall_detector.py")
detector_module = importlib.util.module_from_spec(LOOP)
LOOP.loader.exec_module(detector_module)


def bash_events(i, command, output):
    event = {"toolCallId": str(i), "toolName": "bash"}
    return ({"type": "tool_execution_start", "args": {"command": command}, **event},
            {"type": "tool_execution_end", "result": {"content": [{"type": "text", "text": output}]}, **event})


@pytest.mark.parametrize("period,repeats", [(1, 3), (2, 2), (3, 2), (4, 2)])
def test_detects_minimal_same_result_cycle(period, repeats):
    detector = detector_module.LoopDetector()
    for i in range(period * repeats):
        start, end = bash_events(i, f"rg term-{i % period}", f"result-{i % period}")
        assert detector.observe(start, i) is None
        hit = detector.observe(end, i)
        if i + 1 < period * repeats:
            assert hit is None
        assert detector.observe(end, i) is None  # duplicated log line is not another call
    assert (hit["period"], hit["count"]) == (period, repeats)
    assert len(hit["result_hashes"]) == period


@pytest.mark.parametrize("period,elapsed,changing", [(2, 1, True), (2, 601, False), (5, 1, False)])
def test_not_a_same_result_bounded_cycle(period, elapsed, changing):
    detector = detector_module.LoopDetector()
    for i in range(2 * period):
        for event in bash_events(i, f"rg term-{i % period}", f"result-{i if changing else i % period}"):
            assert detector.observe(event, i * elapsed) is None


def thought_event(text):
    return {"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse",
            "content": [{"type": "thinking", "thinking": text}]}}


def test_reasoning_hash_and_distinct_episode():
    detector = detector_module.LoopDetector()
    for i, text in enumerate(["Private thought", "Something else", "Private   thought", "Private thought"]):
        hit = detector.observe(thought_event(text), i)
        assert bool(hit) == (i == 3)
    assert hit["trigger"] == "repeated_reasoning"
    assert "Private" not in json.dumps(hit)
    detector.reset_for_steer()
    for i in range(6):
        assert detector.observe(thought_event("Private thought"), i) is None
    detector.observe({"type": "message_start", "message": {"role": "assistant"}}, 7)
    assert detector.observe(thought_event("Private thought"), 8) is None


def run_loop_rpc(tmp_path, scenario="accepted"):
    mock = tmp_path / "pi-fake"
    mock.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys

scenario = os.environ["STEER_SCENARIO"]

def emit(**event):
    print(json.dumps(event), flush=True)

def loop(offset):
    for i in range(4):
        emit(type="message_start", message={"role": "assistant"})
        args = {"command": f"rg term-{i % 2}"}
        emit(type="tool_execution_start", toolName="bash", toolCallId=str(offset + i), args=args)
        emit(type="tool_execution_end", toolName="bash", toolCallId=str(offset + i),
             result={"content": [{"type": "text", "text": f"result-{i % 2}"}]})

for line in sys.stdin:
    cmd = json.loads(line)
    if cmd["type"] == "prompt":
        emit(type="response", id=cmd["id"], success=True)
        emit(type="agent_start")
        loop(0)
    elif cmd["type"] == "steer":
        if scenario != "delayed":
            emit(type="response", id=cmd["id"], success=scenario != "rejected")
        if scenario == "accepted":
            emit(type="message_start", message={"role": "user", "content": [{"type": "text", "text": cmd["message"]}]})
        loop(4)
        if scenario != "accepted":
            if scenario == "delayed":
                emit(type="response", id=cmd["id"], success=True)
            emit(type="message_end", message={"role": "assistant", "stopReason": "stop",
                 "content": [{"type": "text", "text": "Continued without abort"}]})
            emit(type="agent_end")
    elif cmd["type"] == "abort":
        emit(type="response", id=cmd["id"], success=True)
        emit(type="agent_end")
        continue  # the shim must close stdin
''')
    mock.chmod(0o700)
    pm = tmp_path / "message-pm"
    pm.write_text(f"#!{sys.executable}\n" + "from pathlib import Path\nimport os, sys\n"
                  "Path(os.environ['PM_RECEIPT']).write_text(Path(sys.argv[2]).read_text())\n")
    pm.chmod(0o700)
    env = dict(os.environ, HOME=str(tmp_path), PROXY_PI_BIN=str(mock), PROXY_PI_STATE_DIR=str(tmp_path / "state"),
               PROXY_PI_MESSAGE_PM_SCRIPT=str(pm), PM_RECEIPT=str(tmp_path / "pm-receipt"), STEER_SCENARIO=scenario,
               PROXY_PI_LOOP_DETECT="1", PROXY_NOTIFY_OBSERVE="/nonexistent")
    proc = subprocess.run([sys.executable, "-I", str(PI / "claude"), "-p", "--name", "proxy-test-loop",
                           "--model", "pi/inkling-2-mini"], input="do the task", capture_output=True,
                          text=True, env=env, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return proc, env, [json.loads(line) for line in proc.stdout.splitlines()]


@pytest.mark.parametrize("scenario, expected", [("rejected", "Pi rejected"), ("delayed", "not confirmed"),
                                                ("queued-only", "not confirmed")])
def test_unconfirmed_steer_routes_recurrence_to_pm_without_aborting(tmp_path, scenario, expected):
    _, _, events = run_loop_rpc(tmp_path, scenario)
    hits = [e for e in events if e["type"] == "loop_detected"]
    assert len(hits) == 2 and [e["injected"] for e in hits] == [True, False]
    assert events[-1]["result"] == "Continued without abort"
    assert "stop_reason" not in events[-1]
    pm = (tmp_path / "pm-receipt").read_text()
    assert expected in pm and "the lane was not aborted" in pm and "PM: please review" in pm


def test_rpc_steers_once_then_emits_trusted_blocked_stop(tmp_path):
    proc, env, events = run_loop_rpc(tmp_path)
    hits = [e for e in events if e["type"] == "loop_detected"]
    assert [(e["occurrence"], e["injected"], e["period"]) for e in hits] == [(1, True, 2), (2, False, 2)]
    stop = events[-1]
    assert stop["type"] == "result" and stop["stop_reason"] == "pi_loop_recurred"
    assert stop["result"].startswith("BLOCKED: S131:") and "First:" in stop["result"] and "Second:" in stop["result"]
    config = json.loads((tmp_path / "state/agent/models.json").read_text())
    assert config["providers"]["local"]["models"][0]["maxTokens"] == 8192

    brief = tmp_path / "brief"
    brief.write_text("ISSUE: #12345\n")
    jsonl = tmp_path / "test.jsonl"

    def parse(stream):
        jsonl.write_text(stream)
        result = subprocess.run([sys.executable, "-I", str(SCRIPTS / "proxy-agent-notify.py"), "result",
                                 "--name", "proxy-test-loop", "--type", "hd-builder", "--brief", str(brief),
                                 "--format", "json", "--jsonl", str(jsonl)], env=env, capture_output=True,
                                check=True, text=True, timeout=10)
        return json.loads(result.stdout)

    receipt = parse(proc.stdout)
    assert (receipt["status"], receipt["verdict"]) == ("STRUCTURED", "BLOCKED")
    assert receipt["block"]["issue"] == 12345 and receipt["block"]["head"] is None
    # Prose using the same prefix without the shim's provenance must not bypass the regular validator.
    assert parse(json.dumps({"type": "result", "result": stop["result"]}))["status"] == "UNSTRUCTURED"


def test_length_stop_ignores_partial_result_and_keeps_session(tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), PROXY_PI_BIN=str(PI / "tests/fake_pi_compact.py"),
               PROXY_PI_STATE_DIR=str(tmp_path / "state"), FAKE_PI_SCENARIO="length")
    proc = subprocess.run([sys.executable, "-I", str(PI / "claude"), "-p", "--name", "proxy-test-length",
                           "--model", "pi/inkling-2-mini", "--resume", "existing-session"], input="do the task",
                          capture_output=True, text=True, env=env, check=True, timeout=20)
    stop = json.loads(proc.stdout.splitlines()[-1])
    assert stop["session_id"] == "existing-session" and stop["subtype"] == "success"
    assert "8,192-token output cap" in stop["result"] and "RESULT_BEGIN" not in stop["result"]


def test_bash_guard_caps_native_timeout_and_returns_wait_guidance():
    script = f"""
        import assert from 'node:assert/strict';
        import guard from {json.dumps((PI / 'guard-extension.ts').as_uri())};
        const hooks = {{}};
        guard({{on: (name, cb) => hooks[name] = cb}});
        for (const [timeout, expected] of [[undefined, 1200], [3600, 1200], [30, 30], [0, 1200]]) {{
            const input = {{ command: 'git status', timeout }};
            assert.equal(await hooks.tool_call({{toolName: 'bash', input}}), undefined);
            assert.equal(input.timeout, expected);
        }}
        const refused = await hooks.tool_call({{toolName: 'bash', input: {{command: 'git push --force'}}}});
        assert.equal(refused.block, true);
        const content = [{{type: 'text', text: 'Command timed out after 1200 seconds'}}];
        const result = hooks.tool_result({{toolName: 'bash', isError: true, content}});
        assert.ok(result.content[1].text.includes('own status/wait command'));
    """
    env = dict(os.environ, PI_GUARD_PYTHON=sys.executable, PI_GUARD_SCRIPT=str(PI / "command_guard.py"))
    subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", script], check=True, env=env, timeout=15)

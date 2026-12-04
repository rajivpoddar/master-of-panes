"""agy-lane/claude (claude-shaped wrapper over the Antigravity CLI), its guard hook and proxy-agent-steer.sh, against a stub agy.

Rajiv C0ALZJHGE49 thread 1796391905.282169, ts 1796396279.673499: "add support for agy harness in proxy launcher with pm subagent".
Hermetic: a stub agy that speaks the stream-json protocol, a tmp state dir, no network, no real agy.

    python3 -m pytest scripts/pm/tests/test_agy_lane.py -q
"""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

ASSETS = Path(__file__).parents[1] / "shared-assets/claude/scripts"
SHIM = ASSETS / "agy-lane/claude"
GUARD = ASSETS / "agy-lane/guard_hook.py"
STEER = ASSETS / "proxy-agent-steer.sh"
MODEL = "agy/gemini-4-neon-low"

FAKE_AGY = r'''#!@@PY@@
import json, os, sys, time
d = os.environ["FAKE_AGY_DIR"]
argv = sys.argv[1:]
json.dump(argv, open(d + "/argv.json", "w"))
json.dump(sorted(os.environ), open(d + "/env.json", "w"))
ws = argv[argv.index("--add-dir") + 1] if "--add-dir" in argv else ""
hooks = os.path.join(ws, ".agents", "hooks.json")
if os.path.isfile(hooks):
    open(d + "/hooks.json", "w").write(open(hooks).read())
mode = os.environ.get("FAKE_AGY_MODE", "")
conv = "conv-1234abcd"


def out(o):
    sys.stdout.write(json.dumps(o) + "\n")
    sys.stdout.flush()


def step(idx, state, typ, **kw):
    out({"event": "step_update", "step_update": {"conversation_id": conv, "step_index": idx, "state": state, "step_type": typ, **kw}})


out({"event": "init", "init": {"conversation_id": conv, "tools": ["run_command", "view_file"]}})
n = idx = 0
for line in sys.stdin:
    text = json.loads(line)["message"]["content"]
    n += 1
    open(d + "/msg%d.txt" % n, "w").write(text)
    step(idx, "DONE", "user_input")
    idx += 1
    if n == 1:
        open(d + "/started", "w").write("1")
        if "WAIT" in text:
            time.sleep(1.5)
        info = {"name": "run_command", "parameters": {"CommandLine": "echo hi"}}
        step(idx, "ACTIVE", "tool", tool_name="run_command", tool_info=info)
        if mode == "toolerr":
            step(idx, "ERROR", "tool", tool_name="run_command", tool_info={**info, "error": {"type": "TOOL_ERROR", "message": "denied by hook"}})
        else:
            step(idx, "DONE", "tool", tool_name="run_command", tool_info={**info, "output": "hi\n"})
        idx += 1
        if mode == "quota":
            out({"event": "result", "result": {"conversation_id": conv, "status": "ERROR", "error": "RESOURCE_EXHAUSTED: quota exceeded", "usage": {}}})
            sys.exit(1)
        responses = ["working\n"] * 3 if mode == "multi" else []
        final = 'RESULT {"v":1}\nDONE: ok\n'
        for body in responses + [final]:
            step(idx, "ACTIVE", "agent_response", text_delta=body[:5])
            step(idx, "DONE", "agent_response", text_delta=body[5:], usage={"input_tokens": 1})
            idx += 1
        out({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": final, "num_turns": 1,
                                           "usage": {"input_tokens": 10, "output_tokens": 5, "thinking_tokens": 2, "cache_read_tokens": 3}}})
    else:
        body = "ECHO:" + text
        step(idx, "DONE", "agent_response", text_delta=body)
        idx += 1
        out({"event": "result", "result": {"conversation_id": conv, "status": "SUCCESS", "response": body, "usage": {}}})
'''.replace("@@PY@@", sys.executable)


def load_shim():
    loader = importlib.machinery.SourceFileLoader("agy_lane_under_test", str(SHIM))
    spec = importlib.util.spec_from_loader("agy_lane_under_test", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


shim = load_shim()


@pytest.fixture
def lane(tmp_path):
    (tmp_path / "state" / "inbox").mkdir(parents=True)
    fake = tmp_path / "fake_agy.py"
    fake.write_text(FAKE_AGY)
    fake.chmod(0o755)
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hooks": {"PreToolUse": []}, "permissions": {"deny": []}}))
    env = {**os.environ, "PROXY_AGY_BIN": str(fake), "PROXY_AGY_STATE_DIR": str(tmp_path / "state"), "FAKE_AGY_DIR": str(tmp_path),
           "PROXY_AGY_INBOX_POLL": "0.05", "ANTHROPIC_API_KEY": "leak", "ANTHROPIC_BASE_URL": "http://leak", "CLIPROXY_API_KEY": "leak"}

    class Lane:
        pass
    ln = Lane()
    ln.dir, ln.env, ln.settings, ln.inbox = tmp_path, env, settings, tmp_path / "state" / "inbox" / "lane-a.jsonl"

    def argv(*extra, model=MODEL, name="lane-a", settings_path=None):
        return [sys.executable, "-I", str(SHIM), "-p", "--name", name, "--model", model, "--max-turns", "50", "--output-format", "stream-json",
                "--verbose", "--dangerously-skip-permissions", "--setting-sources", "user,project", "--settings",
                str(settings_path or settings), "--append-system-prompt", "ROLE BODY", "--effort", "high", *extra]
    ln.argv = argv
    ln.run = lambda prompt="do the work", extra=(), env_extra=None, **kw: subprocess.run(
        ln.argv(*extra, **kw), input=prompt, capture_output=True, text=True, env={**env, **(env_extra or {})}, timeout=60)
    return ln


def events(stdout):
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def of_type(evs, kind):
    return [e for e in evs if e.get("type") == kind]


def test_a_lane_run_emits_claude_shaped_stream_json_and_a_final_result(lane):
    done = lane.run()
    assert done.returncode == 0, done.stderr
    evs = events(done.stdout)
    init = of_type(evs, "system")[0]
    assert init["subtype"] == "init" and init["session_id"] == "conv-1234abcd" and init["harness"] == "agy"
    use = [c for e in of_type(evs, "assistant") for c in e["message"]["content"] if c["type"] == "tool_use"]
    assert use and use[0]["name"] == "Bash" and use[0]["input"]["command"] == "echo hi"
    res = [c for e in of_type(evs, "user") for c in e["message"]["content"]]
    assert res[0]["tool_use_id"] == use[0]["id"] and res[0]["is_error"] is False and res[0]["content"] == "hi\n"
    final = of_type(evs, "result")[-1]
    assert final["subtype"] == "success" and final["is_error"] is False and final["session_id"] == "conv-1234abcd"
    assert final["result"].splitlines()[-1] == "DONE: ok" and final["result"].startswith("RESULT")
    assert final["usage"]["input_tokens"] == 10 and final["usage"]["output_tokens"] == 7 and final["usage"]["cache_read_input_tokens"] == 3


def test_agy_is_started_headless_in_stream_json_with_the_lane_workspace_and_no_claude_credentials(lane):
    assert lane.run().returncode == 0
    argv = json.loads((lane.dir / "argv.json").read_text())
    assert argv[:4] == ["--input-format", "stream-json", "--output-format", "stream-json"]
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-low" and "--dangerously-skip-permissions" in argv and argv[-1] == "-p="
    assert "--agent" not in argv and "--conversation" not in argv  # --agent drops agy's shell tool (CTO-pane lesson)
    names = json.loads((lane.dir / "env.json").read_text())
    assert "ANTHROPIC_API_KEY" not in names and "ANTHROPIC_BASE_URL" not in names and "CLIPROXY_API_KEY" not in names


def test_the_lane_workspace_carries_the_guard_hook_and_never_global_config(lane):
    assert lane.run().returncode == 0
    hooks = json.loads((lane.dir / "hooks.json").read_text())["proxy-lane-guard"]["PreToolUse"][0]
    assert hooks["matcher"] == "run_command"
    command = hooks["hooks"][0]["command"]
    assert str(GUARD) in command and "--settings " + str(lane.settings) in command and " -I " in command
    argv = json.loads((lane.dir / "argv.json").read_text())
    assert ".gemini" not in " ".join(argv)


def test_non_ascii_text_survives_a_c_locale(lane):
    done = lane.run(prompt="héllo — ✓", env_extra={"LC_ALL": "C", "LANG": "C"})
    assert done.returncode == 0, done.stderr
    assert "héllo — ✓" in (lane.dir / "msg1.txt").read_text(encoding="utf-8")


def test_the_first_message_carries_the_harness_note_the_role_definition_and_the_brief(lane):
    assert lane.run(prompt="THE BRIEF").returncode == 0
    first = (lane.dir / "msg1.txt").read_text()
    assert first.index("HARNESS") < first.index("ROLE BODY") < first.index("THE BRIEF")
    assert "no Skill, Agent, Task or SendMessage tool" in first and "STEERING from PM" in first


def test_a_resume_maps_to_the_agy_conversation_and_sends_the_prompt_as_given(lane):
    assert lane.run(prompt="Continue the task.", extra=("--resume", "conv-old")).returncode == 0
    argv = json.loads((lane.dir / "argv.json").read_text())
    assert argv[argv.index("--conversation") + 1] == "conv-old"
    assert (lane.dir / "msg1.txt").read_text() == "Continue the task."


def test_steering_is_delivered_mid_lane_and_the_marked_result_survives(lane):
    lane.inbox.write_text(json.dumps({"ts": "t0", "from": "pm", "text": "STALE: never replayed"}) + "\n")  # older than the lane
    proc = subprocess.Popen(lane.argv(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=lane.env)
    proc.stdin.write("WAIT please")
    proc.stdin.close()
    for _ in range(100):
        if (lane.dir / "started").exists():
            break
        time.sleep(0.05)
    with open(lane.inbox, "a") as fh:
        fh.write(json.dumps({"ts": "t1", "from": "pm", "text": "say STEER-ECHO-9"}) + "\n")
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    evs = events(out)
    sent, delivered = of_type(evs, "pm_message_sent"), of_type(evs, "pm_message_delivered")
    assert [e["text"] for e in sent] == ["say STEER-ECHO-9"] and [e["text"] for e in delivered] == ["say STEER-ECHO-9"]
    assert (lane.dir / "msg2.txt").read_text() == "STEERING from PM (authorized amendment): say STEER-ECHO-9"
    assert not (lane.dir / "msg3.txt").exists() and not of_type(evs, "pm_message_undelivered")
    echoed = [c["text"] for e in of_type(evs, "assistant") for c in e["message"]["content"] if c["type"] == "text"]
    assert any("ECHO:STEERING from PM" in t and "STEER-ECHO-9" in t for t in echoed)
    final = of_type(evs, "result")[-1]
    assert final["subtype"] == "success" and final["result"].splitlines()[-1] == "DONE: ok"  # the unmarked ack does not hide DONE


def test_without_steering_the_lane_closes_stdin_after_its_turn(lane):
    done = lane.run()
    assert done.returncode == 0 and not of_type(events(done.stdout), "pm_message_sent")
    assert not (lane.dir / "msg2.txt").exists()


def test_a_tool_error_is_a_tool_result_with_is_error_and_the_run_continues(lane):
    evs = events(lane.run(env_extra={"FAKE_AGY_MODE": "toolerr"}).stdout)
    res = [c for e in of_type(evs, "user") for c in e["message"]["content"]]
    assert res[0]["is_error"] is True and res[0]["content"] == "denied by hook"
    assert of_type(evs, "result")[-1]["subtype"] == "success"


def test_max_turns_stops_agy_and_reports_error_max_turns(lane):
    done = subprocess.run([a if a != "50" else "2" for a in lane.argv()], input="go", capture_output=True, text=True,
                          env={**lane.env, "FAKE_AGY_MODE": "multi"}, timeout=60)
    final = of_type(events(done.stdout), "result")[-1]
    assert done.returncode == 1 and final["subtype"] == "error_max_turns" and final["is_error"] is True


def test_a_quota_error_is_reported_as_a_429_so_the_worker_cools_the_pool(lane):
    done = lane.run(env_extra={"FAKE_AGY_MODE": "quota"})
    final = of_type(events(done.stdout), "result")[-1]
    assert done.returncode != 0 and final["is_error"] is True and final["status"] == 429 and "RESOURCE_EXHAUSTED" in final["error"]


@pytest.mark.parametrize("kind", ("model", "settings", "flag", "prompt"))
def test_the_wrapper_fails_closed(lane, kind):
    kw, prompt, extra = {}, "go", ()
    if kind == "model":
        kw["model"] = "claude-sonnet-5-5"
    elif kind == "settings":
        kw["settings_path"] = lane.dir / "missing.json"
    elif kind == "flag":
        extra = ("--agent", "x")
    else:
        prompt = "  \n"
    done = lane.run(prompt=prompt, extra=extra, **kw)
    assert done.returncode == 2 and done.stdout == "" and done.stderr.strip()
    assert not (lane.dir / "argv.json").exists()  # agy was never started


def test_the_slug_rule_is_shared_by_the_wrapper_and_the_steer_script():
    for name in ("proxy-hd-builder-1", ".hidden", "a b/c", "x" * 5):
        out = subprocess.run(["bash", "-c", f"slug=$(printf '%s' \"$1\" | sed 's/[^A-Za-z0-9._-]/_/g'); case \"$slug\" in .*) slug=\"_$slug\";; esac; printf '%s' \"$slug\"", "_", name],
                             capture_output=True, text=True).stdout
        assert out == shim.lane_slug(name)


def test_the_translator_maps_a_tool_step_seen_only_at_its_end_and_ignores_unknown_events():
    tr = shim.Translator("agy/x")
    out = tr.feed({"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 3, "state": "DONE", "step_type": "tool",
                   "tool_name": "write_to_file", "tool_info": {"parameters": {"TargetFile": "/tmp/f"}, "output": "ok"}}})
    assert out[0]["message"]["content"][0]["name"] == "Write" and out[0]["message"]["content"][0]["input"]["file_path"] == "/tmp/f"
    assert out[1]["message"]["content"][0]["content"] == "ok"
    assert tr.feed({"event": "unknown"}) == [] and tr.feed({"event": "step_update", "step_update": {"step_type": "thinking"}}) == []


def test_repeated_terminal_tool_step_updates_emit_exactly_one_tool_result():
    tr = shim.Translator("agy/x")
    ev = {"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 3, "state": "DONE", "step_type": "tool",
          "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "ls"}, "output": "ok"}}}
    out1 = tr.feed(ev)
    assert len([e for e in out1 if e["type"] == "user"]) == 1
    assert tr.feed(ev) == []
    ev2 = {"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 3, "state": "ERROR", "step_type": "tool",
           "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "ls"}, "error": "x"}}}
    assert tr.feed(ev2) == []


def test_the_final_text_is_the_last_response_that_ends_on_a_marker():
    tr = shim.Translator("agy/x")
    for text in ("RESULT {}\nDONE: first\n", "acknowledged steering\n"):
        tr.feed({"event": "result", "result": {"conversation_id": "c", "status": "SUCCESS", "response": text}})
    assert tr.final_text.endswith("DONE: first\n")
    tr.feed({"event": "result", "result": {"conversation_id": "c", "status": "SUCCESS", "response": "redo\nBLOCKED: need PM\n"}})
    assert tr.final_text.endswith("BLOCKED: need PM\n")
    fresh = shim.Translator("agy/x")
    fresh.feed({"event": "result", "result": {"conversation_id": "c", "status": "SUCCESS", "response": "no marker"}})
    assert fresh.final_text == "no marker"


# ---- guard_hook.py ---------------------------------------------------------------------------------------------------------------------

def guard(tmp_path, settings, command, raw=None, settings_path=None):
    path = tmp_path / "guard-settings.json"
    if settings is not None:
        path.write_text(json.dumps(settings))
    payload = raw if raw is not None else json.dumps({"hookEventName": "PreToolUse", "conversationId": "c", "cwd": str(tmp_path),
                                                       "toolCall": {"args": {"CommandLine": command}}})
    done = subprocess.run([sys.executable, "-I", str(GUARD), "--settings", str(settings_path or path)], input=payload, capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 0 and done.stdout.strip(), done.stderr
    return json.loads(done.stdout)


DENY = {"permissions": {"deny": ["Bash(git reset --hard*)", "Bash(git push --force*)", "Bash(*pm-admit-ci.sh*)"]}}


def test_the_guard_answers_an_explicit_allow_never_an_empty_object(tmp_path):
    assert guard(tmp_path, DENY, "ls -la") == {"decision": "allow"}  # agy treats {} as DENY


@pytest.mark.parametrize("command", ("git reset --hard HEAD", "cd /x && git reset --hard HEAD~1", "git push --force origin main",
                                     "echo hi; git push --force", "bash ~/.claude/scripts/pm-admit-ci.sh 5"))
def test_the_guard_applies_the_lane_permission_deny_patterns_to_every_command_segment(tmp_path, command):
    out = guard(tmp_path, DENY, command)
    assert out["decision"] == "deny" and "permission rules" in out["reason"]


def hook_settings(tmp_path, body, matcher="Bash", timeout=8):
    script = tmp_path / "hook.py"
    script.write_text(body)
    return {"hooks": {"PreToolUse": [{"matcher": matcher, "hooks": [{"type": "command", "command": f"{sys.executable} {script}", "timeout": timeout}]}]}}


def test_a_settings_hook_that_exits_2_denies_with_its_reason_as_claude_does(tmp_path):
    s = hook_settings(tmp_path, "import sys, json\nd = json.load(sys.stdin)\nsys.stderr.write('no ' + d['tool_input']['command'])\nsys.exit(2 if 'bad' in d['tool_input']['command'] else 0)\n")
    assert guard(tmp_path, s, "echo bad") == {"decision": "deny", "reason": "no echo bad"}
    assert guard(tmp_path, s, "echo good") == {"decision": "allow"}


def test_a_settings_hook_json_deny_is_honoured_and_its_payload_is_claude_shaped(tmp_path):
    s = hook_settings(tmp_path, "import sys, json\nd = json.load(sys.stdin)\nassert d['tool_name'] == 'Bash' and d['hook_event_name'] == 'PreToolUse'\nprint(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny', 'permissionDecisionReason': 'ladder first'}}))\n")
    assert guard(tmp_path, s, "x") == {"decision": "deny", "reason": "ladder first"}


def test_hooks_for_other_tools_do_not_run_and_a_crashing_hook_allows_like_claude(tmp_path):
    marker = tmp_path / "ran"
    s = hook_settings(tmp_path, f"open({str(marker)!r}, 'w').write('1')\nimport sys\nsys.exit(2)\n", matcher="Read")
    assert guard(tmp_path, s, "ls") == {"decision": "allow"} and not marker.exists()
    crash = hook_settings(tmp_path, "raise SystemExit('boom')\n")
    assert guard(tmp_path, crash, "ls") == {"decision": "allow"}
    slow = hook_settings(tmp_path, "import time\ntime.sleep(5)\n", timeout=1)
    assert guard(tmp_path, slow, "ls") == {"decision": "allow"}


def test_the_guard_fails_closed_on_unreadable_settings_or_payloads(tmp_path):
    assert guard(tmp_path, None, "ls", settings_path=tmp_path / "absent.json")["decision"] == "deny"
    assert guard(tmp_path, DENY, "ls", raw="not json")["decision"] == "deny"
    assert guard(tmp_path, DENY, "ls", raw=json.dumps({"toolCall": {"args": {}}}))["decision"] == "deny"


# ---- proxy-agent-steer.sh --------------------------------------------------------------------------------------------------------------

def steer(tmp_path, args, ps):
    env = {**os.environ, "PROXY_AGY_STATE_DIR": str(tmp_path / "state"), "PM_STEER_PS_CMD": f"printf '%s\\n' {ps!r}", "PM_STEER_FROM": "pm-test"}
    return subprocess.run(["bash", str(STEER), *args], capture_output=True, text=True, env=env, timeout=30)


LIVE = "python3 -I /r/agy-lane/claude -p --name lane-a --model agy/gemini-4-neon-low --max-turns 5"


def test_steering_a_live_agy_lane_appends_one_json_line_and_never_echoes_the_text(tmp_path):
    msg = tmp_path / "m.txt"
    msg.write_text("go to the second repo\n")
    done = steer(tmp_path, ["lane-a", str(msg)], LIVE)
    inbox = tmp_path / "state/inbox/lane-a.jsonl"
    assert done.returncode == 0 and done.stdout.startswith("STEERED lane=lane-a") and "second repo" not in done.stdout + done.stderr
    rec = json.loads(inbox.read_text())
    assert rec["text"] == "go to the second repo" and rec["from"] == "pm-test" and rec["ts"].endswith("Z")
    assert steer(tmp_path, ["lane-a", "--text", 'a "quoted" $HOME \\ line'], LIVE).returncode == 0
    assert [json.loads(x)["text"] for x in inbox.read_text().splitlines()][1] == 'a "quoted" $HOME \\ line'


@pytest.mark.parametrize("ps", ("python3 -I /r/pi-lane/claude -p --name lane-a --model pi/inkling-2-mini",
                                "/usr/bin/claude -p --name lane-a --model claude-sonnet-5-5",
                                "python3 -I /r/agy-lane/claude -p --name lane-ab --model agy/gemini-4-neon-low", ""))
def test_a_lane_that_is_not_a_live_agy_lane_gets_use_sendmessage_and_writes_nothing(tmp_path, ps):
    done = steer(tmp_path, ["lane-a", "--text", "hello"], ps)
    assert done.returncode == 0 and done.stdout.strip() == "USE_SENDMESSAGE" and not (tmp_path / "state").exists()


def test_steer_usage_errors_exit_2(tmp_path):
    assert steer(tmp_path, [], LIVE).returncode == 2
    assert steer(tmp_path, ["lane-a", str(tmp_path / "absent.txt")], LIVE).returncode == 2
    assert steer(tmp_path, ["lane-a", "--text", "   "], LIVE).returncode == 2
    empty = tmp_path / "e.txt"
    empty.write_text("")
    assert steer(tmp_path, ["lane-a", str(empty)], LIVE).returncode == 2

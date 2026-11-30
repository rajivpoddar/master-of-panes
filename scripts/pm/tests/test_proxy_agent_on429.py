"""Drive the real generated proxy runner; all model, account and tmux IO is stubbed."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


LAUNCHER = Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts/proxy-agent.sh"


@pytest.mark.parametrize(
    "case,model,rc,attempts,switches,cooldown",
    [
        ("switched", "claude-sonnet-5-5", 0, 2, 1, False),
        ("after_tool", "claude-sonnet-5-5", 7, 1, 0, True),
        ("single_shot", "claude-sonnet-5-5", 7, 1, 0, True),
        ("single_shot_role", "claude-sonnet-5-5", 7, 1, 0, True),
        ("changed_pin_failed_restart", "claude-sonnet-5-5", 7, 1, 0, True),
        ("switch_failed", "claude-sonnet-5-5", 7, 1, 1, True),
        ("invalid_stream", "claude-sonnet-5-5", 7, 1, 0, True),
        ("already_verified", "claude-sonnet-5-5", 0, 2, 0, False),
        ("second_429", "claude-sonnet-5-5", 7, 2, 1, True),
        ("usage_limit", "claude-sonnet-5-5", 0, 2, 1, False),
        ("old_switcher", "claude-sonnet-5-5", 7, 1, 0, True),
        ("no_headroom", "claude-sonnet-5-5", 7, 1, 1, True),
        ("other_pool", "gpt-6.2-sol", 7, 1, 0, True),
        ("success_mentions_429", "claude-sonnet-5-5", 0, 1, 0, False),
        ("unrelated_failure", "claude-sonnet-5-5", 7, 1, 0, False),
        ("pool_saturated_at_spawn", "claude-sonnet-5-5", 75, 0, 0, False),
        ("opus_last_slot", "claude-opus-5-5", 0, 1, 0, False),
        ("opus_last_slot_team_full", "claude-opus-5-5", 75, 0, 0, False),
        ("opus_provider_75", "claude-opus-5-5", 75, 1, 0, False),
        ("visibility_stuck", "claude-sonnet-5-5", 0, 1, 0, False),
        ("visibility_unreadable", "claude-sonnet-5-5", 0, 1, 0, False),
        ("visibility_lifetime", "claude-sonnet-5-5", 0, 1, 0, False),
    ],
)
def test_terminal_quota_replay(tmp_path, case, model, rc, attempts, switches, cooldown):
    home, bin_dir, checkout = (tmp_path / name for name in ("home", "bin", "checkout"))
    scripts, state, agents = (home / ".claude" / name for name in ("scripts", "state", "agents"))
    config = home / ".config/cliproxyapi"
    for directory in (bin_dir, checkout, scripts, state, agents, config):
        directory.mkdir(parents=True)
    (config / "client.env").write_text("CLIPROXY_API_KEY=fixture\n")
    (state / "proxy-caps.env").write_text("PROXY_AGENT_TOTAL_CAP=8\n")
    (state / "proxy-claude-account-pin").write_text("first@example.test\n")
    role = "hd-builder" if case.startswith("opus_") else "remote-qa-runner" if case == "single_shot_role" else "claude"
    (agents / f"{role}.md").write_text("Fixture agent.\n")
    brief, out = tmp_path / "brief.md", tmp_path / "lane.md"
    brief.write_text("PRIORITY: P1\nWORKSTREAM: lockout\nA byte-identical brief.\n")

    def executable(path, body, interpreter=sys.executable):
        path.write_text(f"#!{interpreter}\n{body}\n")
        path.chmod(0o700)

    executable(bin_dir / "git", '''case "$3" in
      rev-parse) printf '%s\\n' "$2";; branch) printf 'fixture\\n';; status) :;; *) exit 98;; esac''', "/bin/bash")
    executable(bin_dir / "tmux", '''import shlex, subprocess, sys
cmd = sys.argv[1]
if cmd in ('has-session', 'list-windows'):
    sys.exit(1)
if cmd == 'new-session':
    subprocess.run(shlex.split(sys.argv[-1]), stdout=subprocess.DEVNULL)
    print('@fixture')''')
    executable(bin_dir / "curl", "raise SystemExit('network is disabled in this fixture')")
    # Preflight uses PROXY_AGENT_STUB_POOL_LIVE below. Drive the real spawn gate
    # against a private process table too; don't inherit the developer's live lanes
    # or add a bypass to production admission.
    ps = bin_dir / "fixture-process-table"
    executable(ps, '''import os, pathlib, sys
case = os.environ['PROXY_AGENT_FIXTURE_CASE']
root = pathlib.Path(os.environ['TMPDIR'])
seen = root / 'ps-seen'
if case == 'visibility_lifetime' and (root / 'visible-child').exists():
    pid = (root / 'visible-child').read_text()
    print(f'{pid} /fixture/claude -p --name incumbent --model claude-sonnet-5-5')
if case == 'visibility_unreadable':
    if seen.exists():
        sys.exit(1)
    seen.touch()
if case == 'pool_saturated_at_spawn':
    for pid in range(1, 5):
        print(f'{pid} /fixture/claude -p --name other-{pid} --model claude-sonnet-5-5')
if case in ('opus_last_slot', 'opus_last_slot_team_full'):
    for pid in range(1, 3):
        print(f'{pid} /fixture/claude -p --name other-{pid} --model claude-opus-5-5')
    if case == 'opus_last_slot_team_full':
        for pid in range(3, 5):
            print(f'{pid} /fixture/claude -p --name other-{pid} --model claude-sonnet-5-5')''')
    source = LAUNCHER.read_text()
    ps_call = '["/bin/ps", "-axww", "-o", "pid=,command="]'
    assert source.count(ps_call) == 1
    launcher = tmp_path / LAUNCHER.name
    launcher.write_text(source.replace(ps_call, f'[{json.dumps(str(ps))}, "-axww", "-o", "pid=,command="]'))
    patched = launcher.read_text()
    start = patched.index("\nproxy_agent_process_policy() {") + 1
    end = patched.index("\n}\n", start) + 2
    gate = tmp_path / "second-gate.sh"
    gate.write_text(patched[start:end] + '\nproxy_agent_process_policy spawn claude-sonnet-5-5 "$1" /usr/bin/touch "$2"\n')
    executable(bin_dir / "claude", '''import fcntl, json, os, pathlib, subprocess, sys
root = pathlib.Path(os.environ['TMPDIR'])
calls = root / 'calls'
first = not calls.exists()
with calls.open('a') as f:
    print(json.dumps([sys.argv[1:], sys.stdin.read()]), file=f)
case = os.environ['PROXY_AGENT_FIXTURE_CASE']
if case.startswith('visibility_'):
    if case == 'visibility_lifetime':
        (root / 'visible-child').write_text(str(os.getpid()))
    # Start the next gate only after the first launcher releases observation.
    with (pathlib.Path.home() / '.claude/state/proxy-claude-spawn.lock').open('r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
    for cap in ((2, 1) if case == 'visibility_lifetime' else (1, 2)):
        if case == 'visibility_lifetime' and cap == 1:
            (root / 'visible-child').unlink()  # Omit this still-running provider from the bulk scan.
        second = subprocess.run(['/bin/bash', str(root / 'second-gate.sh'), str(cap), str(root / f'started-{cap}')],
                                capture_output=True, text=True)
        (root / f'gate-result-{cap}').write_text(str(second.returncode) + '\\n' + second.stderr)
print(json.dumps(dict(type='system', subtype='init')))
if case == 'opus_provider_75':
    print(json.dumps(dict(type='result', is_error=True, result='provider failure')))
    sys.exit(75)
if case in ('success_mentions_429', 'opus_last_slot') or case.startswith('visibility_') or not first and case != 'second_429':
    print(json.dumps(dict(type='result', subtype='success', result='DONE: 429 fixture verified')))
    sys.exit(0)
if case in ('changed_pin_failed_restart', 'already_verified'):
    (pathlib.Path.home() / '.claude/state/proxy-claude-account-pin').write_text('second@example.test\\n')
    if case == 'already_verified':
        (root / 'verified_restart').touch()
if case == 'after_tool':
    print(json.dumps(dict(type='assistant', message={'content': [{'type': 'tool_use', 'id': 'fixture-tool', 'name': 'Write'}]})))
if case == 'invalid_stream':
    print('{truncated record')
msg = {'usage_limit': "You've hit your limit · resets in 3m", 'unrelated_failure': 'Could not open issue 429'}
print(json.dumps(dict(type='result', is_error=True, result=msg.get(case, 'API Error: 429 quota reached. Resets in 3m'))))
sys.exit(7)''')
    executable(scripts / "cliproxy-claude-switch.py", '''import os, pathlib, sys
root = pathlib.Path(os.environ['TMPDIR'])
case = os.environ['PROXY_AGENT_FIXTURE_CASE']
if sys.argv[1:] == ['--help']:
    print('usage: switcher --auto' if case == 'old_switcher' else 'usage: switcher --on-429 --verify-pinned')
elif sys.argv[1:] == ['--verify-pinned=second@example.test']:
    (root / 'readbacks').touch()
    if not (root / 'verified_restart').is_file():
        sys.exit(1)
    print('VERIFIED claude pin')
else:
    assert sys.argv[1:] == ['--on-429']
    with (root / 'switches').open('a') as f:
        print('switch', file=f)
    if case == 'no_headroom':
        print('NO_ACCOUNT_WITH_HEADROOM')
    else:
        (pathlib.Path.home() / '.claude/state/proxy-claude-account-pin').write_text('second@example.test\\n')
        if case == 'switch_failed':
            sys.exit(1)
        (root / 'verified_restart').touch()
        print('SWITCHED claude account=second@example.test reload=yes')''')
    executable(scripts / "proxy-agent-stream.py", '''import json, pathlib, sys
raw = sys.stdin.read()
pathlib.Path(sys.argv[2]).write_text(raw)
pathlib.Path(sys.argv[1]).write_text(json.loads(raw.splitlines()[-1])['result'] if raw else '')''')
    executable(scripts / "proxy-agent-stop.sh", 'printf "%s\\n" "$2" >> "$TMPDIR/stops"; printf "%s\\n" "$PROXY_AGENT_STOP_MODEL" > "$TMPDIR/stop-model"', "/bin/bash")
    for helper in ("proxy-run-state", "proxy-assignment-notice"):
        (scripts / f"{helper}.py").write_text("raise SystemExit(0)\n")

    env = {"HOME": str(home), "PATH": f"{bin_dir}:{Path(sys.executable).parent}:{os.defpath}",
           "TMPDIR": str(tmp_path), "GH_TOKEN": "fixture", "PROXY_AGENT_NAME": "proxy-fixture",
           "PROXY_AGENT_FIXTURE_CASE": case, "PROXY_AGENT_NO_CONTINUE": "1" if case == "single_shot" else "0",
           "PROXY_AGENT_NO_SUBSCRIPTION": "1", "PROXY_AGENT_STUB_POOL_LIVE": "0",
           "PROXY_AGENT_STATE_DIR": str(tmp_path / "quota"), "PROXY_AGENT_OUT_DIR": str(tmp_path),
           "PROXY_BURN_GATE": "shadow"}
    # Keep $0 rooted in the real asset directory so the normal helper paths work.
    run = subprocess.run(["bash", "-c", 'source "$1" "${@:2}"', str(LAUNCHER), str(launcher),
                          role, str(brief), "--cwd", str(checkout), "--model", model,
                          "--max-turns", "17", "--out", str(out)],
                         env=env, capture_output=True, text=True, timeout=30)
    log = out.with_suffix(".log").read_text()
    assert run.returncode == rc, run.stderr + log
    calls_path = tmp_path / "calls"
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.exists() else []
    assert len(calls) == attempts
    if calls:
        assert calls == [calls[0]] * attempts  # byte-identical replay of every CLI arg and the actual stdin brief
    if case == "opus_last_slot":
        assert calls[0][0][calls[0][0].index("--model") + 1] == "claude-sonnet-5-5"
        assert "PROXY_AGENT_OPUS_CAP_FALLBACK model=claude-sonnet-5-5" in log
        assert "PROXY_AGENT_ACTUAL_MODEL model=claude-sonnet-5-5" in log
        assert (tmp_path / "stop-model").read_text().strip() == "claude-sonnet-5-5"
    if case == "opus_provider_75":
        assert calls[0][0][calls[0][0].index("--model") + 1] == model
        assert "PROXY_AGENT_OPUS_CAP_FALLBACK" not in log
    if case.startswith("visibility_"):
        assert ("PROXY_AGENT_VISIBILITY_PENDING" in log) == (case != "visibility_lifetime")
        full = (tmp_path / "gate-result-1").read_text()
        spare = (tmp_path / "gate-result-2").read_text()
        assert full.startswith("75\n"), full
        assert not (tmp_path / "started-1").exists()
        if case != "visibility_unreadable":
            assert "reason=claude_pool_cap" in full
            assert spare == "0\n"
            assert (tmp_path / "started-2").exists()
        else:
            for result in (full, spare):
                assert result.startswith("75\n")
                assert "reason=claude_spawn_unavailable" in result
            assert not (tmp_path / "started-2").exists()
        assert not (state / "proxy-claude-spawn.lock").read_text().strip()
        if case == "visibility_lifetime":
            # The same cap that refused while the omitted child lived now admits.
            after_exit = tmp_path / "started-after-exit"
            run_after_exit = subprocess.run(["/bin/bash", str(gate), "1", str(after_exit)],
                                            env=env, capture_output=True, text=True, timeout=15)
            assert run_after_exit.returncode == 0, run_after_exit.stderr
            assert after_exit.exists()
    if not attempts:
        assert f"PROXY_AGENT_CAPACITY_STOP rc=75 model={model} reason=claude_pool_cap" in log
    assert (tmp_path / "stops").read_text().splitlines() == [str(rc)]
    switch_log = tmp_path / "switches"
    assert (len(switch_log.read_text().splitlines()) if switch_log.exists() else 0) == switches
    assert log.count("PROXY_AGENT_429_RELAUNCH ") == max(0, attempts - 1)
    assert (tmp_path / "readbacks").exists() == (attempts == 2 or case == "changed_pin_failed_restart")
    reasons = {"old_switcher": "on_429_flag_unavailable", "second_429": "retry_already_used",
               "after_tool": "prework_not_proven", "invalid_stream": "prework_not_proven",
               "single_shot": "single_shot", "single_shot_role": "single_shot",
               "changed_pin_failed_restart": "switch_readback_unverified", "switch_failed": "switch_failed"}
    if case in reasons:
        assert f"reason={reasons[case]}" in log
    if case == "after_tool":
        assert '"fixture-tool"' in out.with_suffix(".jsonl").read_text()
    path = tmp_path / "quota/quota.json"
    assert (model in json.loads(path.read_text())["exhausted_until"] if path.exists() else False) == cooldown


@pytest.mark.parametrize("case", ["alive", "headroom", "gone", "pid_reused", "unreadable", "expired"])
def test_dead_owner_fence_reconciles_without_a_provider(tmp_path, case):
    home = tmp_path / "home"
    state = home / ".claude/state"
    state.mkdir(parents=True)
    child = subprocess.Popen(["/bin/sleep", "30"])
    owner = subprocess.Popen(["/usr/bin/true"])
    owner.wait()

    def process_start(pid):
        return subprocess.check_output(["/bin/ps", "-p", str(pid), "-o", "lstart="], text=True).strip()

    try:
        entry = {"owner": owner.pid, "model": "claude-sonnet-5-5", "child": child.pid,
                 "child_start": process_start(child.pid)}
        if case in ("gone", "pid_reused"):
            entry.update(owner=os.getpid(), owner_start=process_start(os.getpid()))
        if case == "gone":
            child.terminate()
            child.wait()
        if case == "pid_reused":
            entry["child_start"] = "Wed Jan  1 00:00:00 2020"
        fence = state / "proxy-claude-spawn.lock"
        fence.write_text(json.dumps([entry]))
        table = tmp_path / "process-table"
        table.write_text('''#!/bin/sh
case "$1" in
    -axww) [ "$FIXTURE_PS_OUTAGE" != bulk ]; exit $?;;
    -p) if [ "$FIXTURE_PS_OUTAGE" = child ] && [ "$2" = "$FIXTURE_CHILD" ]; then exit 1; fi;;
esac
exec /bin/ps "$@"
''')
        table.chmod(0o700)
        source = LAUNCHER.read_text()
        begin = source.index("\nproxy_agent_process_policy() {") + 1
        end = source.index("\n}\n", begin) + 2
        policy = source[begin:end].replace('"/bin/ps"', json.dumps(str(table))).replace(
            'now = time.time()', 'now = float(os.environ["FIXTURE_TIME"])')
        gate = tmp_path / "gate.sh"
        gate.write_text(policy + '\nproxy_agent_process_policy spawn claude-sonnet-5-5 "$1" /usr/bin/touch "$HOME/started"\n')

        def spawn(cap=1, now=1000, outage="", reason=None):
            result = subprocess.run(["/bin/bash", str(gate), str(cap)],
                                    env={"HOME": str(home), "PATH": os.defpath, "FIXTURE_TIME": str(now),
                                         "FIXTURE_PS_OUTAGE": outage, "FIXTURE_CHILD": str(child.pid)},
                                    capture_output=True, text=True, timeout=15)
            assert result.returncode == (75 if reason else 0), result.stderr
            if reason:
                assert f"reason={reason}" in result.stderr
            assert (home / "started").exists() == (reason is None)
            return result.stderr

        def fences():
            return json.loads(fence.read_text() or "[]")

        if case == "unreadable":
            for now in (1000, 1601):
                spawn(now=now, outage="bulk", reason="claude_spawn_unavailable")
                assert fences() == [entry]  # Readable child identity never enters the expiry window.
            spawn(now=1602, reason="claude_pool_cap")  # Bulk scan is back but still misses the child.
            assert fences() == [entry]
        elif case == "expired":
            for now in (1000, 1599):
                spawn(now=now, outage="child", reason="claude_pool_cap")
                assert fences() == [dict(entry, unknown_since=1000)]
            assert "PROXY_AGENT_VISIBILITY_EXPIRED" in spawn(now=1600, outage="child")
            assert fences() == []
        elif case == "alive":
            spawn(reason="claude_pool_cap")
            assert fences() == [entry]
        elif case == "headroom":
            spawn(cap=2)
            assert fences() == [entry]
        else:
            spawn()
            assert fences() == []
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait()

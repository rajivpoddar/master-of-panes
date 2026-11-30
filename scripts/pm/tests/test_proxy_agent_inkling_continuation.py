"""Contract tests: inkling counts against SPARK_PROXY_CAP, and the continuation runner reads the same proxy-caps.env caps as the launcher.

Trigger (PM brief, 2026-11-29): 4+ pi/inkling QA lanes stopped mid-work with
`PROXY_AGENT_CONTINUE_REFUSED model=pi/inkling-2-mini cap=2 reason=opencode_pool_cap`. The generated runner is a fresh bash process that never
loaded ~/.claude/state/proxy-caps.env, so proxy_agent_pool_blocked fell back to a hard-coded inkling cap of 2, and the refusal named the wrong pool.
Rajiv (D0AMF0XE6TS thread 1795867385.172389, ts 1795917198.039099): "drop inkling. just use spark proxy cap." There is no inkling pool: inkling-2-mini and
pi/inkling-2-mini share SPARK_PROXY_CAP with ornith/qwen, and the refusal reason is spark_pool_cap.

MoP changes carry no local proof requirement; these are repo tests, not run by the repair agent.
"""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / 'shared-assets/claude/scripts/proxy-agent.sh'
SRC = SCRIPT.read_text()

INKLING = 'pi/inkling-2-mini'
INKLING_NATIVE = 'inkling-2-mini'
ORNITH = 'ornith-1.5-35b-a3b'
OPENCODE = 'deepseek-v4.1-flash'


def _slice(start, end):
    first = SRC.index(start)
    return SRC[first:SRC.index(end, first)]


# Keep the separator before the next function when composing a bash -c body.
LOADER = _slice('proxy_agent_load_caps_env() {', '\nproxy_agent_load_caps_env\n') + '\n'
CAPS = (_slice('proxy_agent_router_identity() {', '# The two restricted upstreams')
        + _slice('proxy_agent_cap_exempt() {', '# Final-primary OpenCode guard'))


def _run(tmp_path, caps_env, model, live, env=None, load=True):
    """Source the real loader + pool_blocked, stub only the live process count, and print the decision plus the recorded pool/cap."""
    state = tmp_path / '.claude' / 'state'
    state.mkdir(parents=True, exist_ok=True)
    (state / 'proxy-caps.env').write_text(caps_env)
    body = (
        'set -uo pipefail\nTYPE=hd-proof-qa\nROLE_BRIEF=\nPROXY_AGENT_CAP_OVERRIDE=\n'
        + LOADER + CAPS
        + f'proxy_agent_pool_live() {{ printf "%s\\n" {live}; }}\n'
        + ('proxy_agent_load_caps_env\n' if load else '')
        + f'if proxy_agent_pool_blocked {model}; then echo "blocked pool=$PA_LAST_POOL cap=$PA_LAST_CAP"; else echo "free pool=$PA_LAST_POOL cap=$PA_LAST_CAP"; fi\n'
    )
    full = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(tmp_path)}
    full.update(env or {})
    result = subprocess.run(['bash', '-c', body], capture_output=True, text=True, env=full)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_pi_inkling_continuation_counts_against_spark_cap_from_the_env_file(tmp_path):
    # File says 3: 2 live lanes admitted, 3 refused, and the recorded pool is spark with the file's cap (the bug used a hard-coded inkling 2).
    assert _run(tmp_path, 'SPARK_PROXY_CAP=3\n', INKLING, 2) == 'free pool=spark cap=3'
    assert _run(tmp_path, 'SPARK_PROXY_CAP=3\n', INKLING, 3) == 'blocked pool=spark cap=3'
    assert _run(tmp_path, 'SPARK_PROXY_CAP=3\n', INKLING_NATIVE, 3) == 'blocked pool=spark cap=3'


def test_inkling_and_ornith_share_one_pool_and_cap(tmp_path):
    assert _run(tmp_path, 'SPARK_PROXY_CAP=6\n', INKLING, 5) == 'free pool=spark cap=6'
    assert _run(tmp_path, 'SPARK_PROXY_CAP=6\n', ORNITH, 6) == 'blocked pool=spark cap=6'
    assert _run(tmp_path, 'SPARK_PROXY_CAP=6\n', INKLING, 6) == 'blocked pool=spark cap=6'


def test_inkling_proxy_cap_is_ignored_it_no_longer_exists(tmp_path):
    # A stale INKLING_PROXY_CAP in the file or env must not widen or narrow anything.
    assert _run(tmp_path, 'SPARK_PROXY_CAP=2\nINKLING_PROXY_CAP=9\n', INKLING, 2) == 'blocked pool=spark cap=2'
    assert _run(tmp_path, 'SPARK_PROXY_CAP=2\n', INKLING, 2, env={'INKLING_PROXY_CAP': '9'}) == 'blocked pool=spark cap=2'


def test_spark_cap_zero_switches_inkling_off(tmp_path):
    assert _run(tmp_path, 'SPARK_PROXY_CAP=0\n', INKLING, 0) == 'blocked pool=spark cap=0'


def test_explicit_env_cap_still_wins_over_the_file(tmp_path):
    assert _run(tmp_path, 'SPARK_PROXY_CAP=6\n', INKLING, 2, env={'SPARK_PROXY_CAP': '2'}) == 'blocked pool=spark cap=2'


def test_without_the_loader_the_runner_would_use_the_hardcoded_default(tmp_path):
    # The pre-fix runner never loaded the file, so a file cap of 2 is invisible and the default (6) applies.
    assert _run(tmp_path, 'SPARK_PROXY_CAP=2\n', INKLING, 2, load=False) == 'free pool=spark cap=6'
    assert _run(tmp_path, 'SPARK_PROXY_CAP=2\n', INKLING, 2) == 'blocked pool=spark cap=2'


def test_opencode_model_still_counts_against_opencode_cap_not_spark(tmp_path):
    # Negative fixture: a large SPARK_PROXY_CAP must not widen the OpenCode Go pool.
    caps = 'OPENCODE_PROXY_CAP=2\nSPARK_PROXY_CAP=6\n'
    assert _run(tmp_path, caps, OPENCODE, 2) == 'blocked pool=opencode cap=2'
    assert _run(tmp_path, caps, OPENCODE, 1) == 'free pool=opencode cap=2'


def test_runner_emission_loads_caps_and_names_the_real_pool():
    gate = SRC.index('if proxy_agent_is_opencode_id "$MODEL_ID"')
    spawn = SRC.index("printf '  PA_ALLOW_OPUS_FALLBACK=0 proxy_agent_run_segment", gate)
    between = SRC[gate:spawn]
    assert 'proxy_agent_load_caps_env' in between
    assert between.index('proxy_agent_load_caps_env') < between.index('proxy_agent_pool_blocked "$MODEL_ID"')
    assert 'PA_LAST_POOL' in between and 'reason=%%s_pool_cap' in between
    assert 'reason=opencode_pool_cap' not in SRC
    assert 'declare -f proxy_agent_load_caps_env' in SRC


def _emitted_cap_reset(tmp_path, env=None):
    # Execute the launcher's actual snapshot and runner-emission statements, not a hand-written reset.
    snapshot = _slice("_PA_CAP_KEYS=", '\n# One loader for the launcher')
    emission = _slice("  printf '    unset %s\\n'", "  if [[ -n \"$_OPENCODE_CAP_EXPLICIT\" ]]")
    full = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(tmp_path)}
    full.update(env or {})
    generated = subprocess.run(['bash', '-c', snapshot + '\n' + emission],
                               capture_output=True, text=True, env=full)
    assert generated.returncode == 0, generated.stderr
    return generated.stdout


def test_emitted_runner_reloads_dial_each_admission(tmp_path):
    state = tmp_path / '.claude' / 'state'
    state.mkdir(parents=True)
    caps_file = state / 'proxy-caps.env'
    caps_file.write_text('SPARK_PROXY_CAP=6\n')
    reset = _emitted_cap_reset(tmp_path)
    body = (LOADER + '\n' + reset + 'printf "%s\\n" "$SPARK_PROXY_CAP"\n'
            + f'printf "SPARK_PROXY_CAP=0\\n" > "{caps_file}"\n'
            + reset + 'printf "%s\\n" "$SPARK_PROXY_CAP"\n')
    result = subprocess.run(['bash', '-c', body], capture_output=True, text=True,
                            env={'HOME': str(tmp_path), 'PATH': os.environ['PATH']})
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['6', '0']


def test_emitted_runner_preserves_explicit_zero_across_tmux(tmp_path):
    state = tmp_path / '.claude' / 'state'
    state.mkdir(parents=True)
    (state / 'proxy-caps.env').write_text('SPARK_PROXY_CAP=6\n')
    reset = _emitted_cap_reset(tmp_path, {'SPARK_PROXY_CAP': '0'})
    result = subprocess.run(['bash', '-c', LOADER + '\n' + reset + 'printf "%s" "$SPARK_PROXY_CAP"'],
                            capture_output=True, text=True, env={'HOME': str(tmp_path), 'PATH': os.environ['PATH']})
    assert result.returncode == 0, result.stderr
    assert result.stdout == '0'
    assert 'PROXY_*|SPARK_PROXY_CAP|' in SRC


def test_runner_emits_spark_role_policy_outside_claude_only_branch():
    emission = _slice("  printf 'pa_claude_429=0; pa_retry=0", '  # Lane state machine:')
    branch = emission.index('if proxy_agent_uses_claude_account')
    assert emission.index('TYPE=%q; ROLE_BRIEF=%q') < branch
    assert emission.index('declare -f proxy_agent_cap_exempt') < branch
    assert _run_role_exempt_example()  # even exempt roles must respect Spark capacity


def _run_role_exempt_example():
    result = subprocess.run(['bash', '-c', 'TYPE=growth; ROLE_BRIEF=; PROXY_AGENT_CAP_OVERRIDE=\n'
                             + CAPS + f'proxy_agent_pool_live() {{ echo 1; }}\nSPARK_PROXY_CAP=1\n'
                             + f'proxy_agent_pool_blocked {INKLING} && exit 0 || exit 1\n'],
                            capture_output=True, text=True)
    return result.returncode == 0


def test_launcher_and_runner_share_one_caps_loader_without_an_inkling_key():
    # The launcher's top-level read goes through the same function the runner declares (no second inline copy to drift).
    assert SRC.count('PROXY_AGENT_TOTAL_CAP|PROXY_AGENT_CLAUDE_CAP|PM_SUBAGENT_CAP|CODEX_PROXY_CAP') == 1
    assert '\nproxy_agent_load_caps_env\n' in SRC
    assert 'INKLING_PROXY_CAP' not in LOADER
    assert 'INKLING_PROXY_CAP' not in CAPS


def _spark_policy(tmp_path, process_lines):
    state = tmp_path / '.claude/state'
    state.mkdir(parents=True, exist_ok=True)
    table = tmp_path / 'process-table'
    table.write_text(process_lines)
    ps = tmp_path / 'ps-fixture'
    ps.write_text('#!/bin/sh\n/bin/cat "$HOME/process-table"\n')
    ps.chmod(0o700)
    policy = _slice('proxy_agent_process_policy() {', '\nproxy_agent_claude_cap() {')
    # Keep the fixture path out of the shell's single-quoted Python program.
    # Stub the bulk scan only: PID identity checks still use the real ps.
    scan = '["/bin/ps", "-axww", "-o", "pid=,command="]'
    assert scan in policy, 'bulk process scan fixture no longer matches the launcher'
    policy = policy.replace(scan, '[os.environ["PA_TEST_PS"], "-axww", "-o", "pid=,command="]', 1)
    return policy, {'HOME': str(tmp_path), 'PATH': os.environ['PATH'], 'PA_TEST_PS': str(ps)}


def test_process_scan_counts_interpreter_shim_once_and_ignores_pi_child(tmp_path):
    policy, env = _spark_policy(tmp_path, '\n'.join([
        '101 /opt/homebrew/bin/python3 -I /home/u/.claude/scripts/pi-lane/claude -p --name lane --model pi/inkling-2-mini',
        '102 /opt/homebrew/bin/node /opt/homebrew/bin/pi --model inkling-2-mini',
        '103 /usr/bin/claude -p --name native --model ornith-1.5-35b-a3b',
        '104 /usr/bin/python3 -I /other/claude -p --name unrelated --model pi/inkling-2-mini',
    ]))
    result = subprocess.run(['bash', '-c', policy + '\nproxy_agent_process_policy count spark'],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '2'


def test_atomic_spark_reservation_refuses_racing_start_and_sets_queue_marker(tmp_path):
    policy, env = _spark_policy(tmp_path, '')
    marker = tmp_path / 'capacity-stop'
    env['PA_CAPACITY_STOP_FILE'] = str(marker)
    ps = tmp_path / 'ps-fixture'
    ps.write_text('''#!/usr/bin/env python3
import json, os
from pathlib import Path
home = Path(os.environ["HOME"])
fence = home / ".claude/state/proxy-claude-spawn.lock"
seen = home / "seen-child"
try:
    entries = json.loads(fence.read_text())
    if entries and entries[0].get("child") and not seen.exists():
        seen.touch()
        print(f'{entries[0]["child"]} /x/claude -p --name first --model pi/inkling-2-mini')
except (OSError, ValueError):
    pass
''')
    first = subprocess.Popen(['bash', '-c', policy + '\nproxy_agent_process_policy spawn pi/inkling-2-mini 1 /bin/sleep 3'],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        fence = tmp_path / '.claude/state/proxy-claude-spawn.lock'
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if fence.exists() and 'child_start' in fence.read_text():
                break
            time.sleep(0.01)
        else:
            raise AssertionError('first launch did not reserve Spark capacity')
        second = subprocess.run(['bash', '-c', policy + '\nproxy_agent_process_policy spawn inkling-2-mini 1 /usr/bin/true'],
                                env=env, capture_output=True, text=True, timeout=10)
        assert second.returncode == 75
        assert 'reason=spark_pool_cap' in second.stderr
        assert marker.read_text().strip() == 'spark_pool_cap'
    finally:
        first.communicate(timeout=10)
    assert first.returncode == 0


def test_spark_cap_reads_current_dial_and_explicit_override(tmp_path):
    state = tmp_path / '.claude/state'
    state.mkdir(parents=True)
    caps = state / 'proxy-caps.env'
    caps.write_text('SPARK_PROXY_CAP=2\n')
    cap_fn = _slice('proxy_agent_spark_cap() {', '\nproxy_agent_run_segment() {')
    body = (cap_fn + '\n_PA_SPARK_ENV_CAP=; _PA_QWEN_ENV_CAP=\nproxy_agent_spark_cap\n'
            + f'printf "SPARK_PROXY_CAP=0\\n" > "{caps}"\nproxy_agent_spark_cap\n'
            + '_PA_SPARK_ENV_CAP=3; proxy_agent_spark_cap\n')
    result = subprocess.run(['bash', '-c', body], env={'HOME': str(tmp_path), 'PATH': os.environ['PATH']},
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['2', '0', '3']


def test_capacity_stop_is_finished_before_output_inspection():
    complete = _slice("  printf 'complete()", "  # Issue-thread result line")
    assert '--reason capacity-stop' in complete
    assert complete.index('--reason capacity-stop') < complete.index('proxy-agent-stop.sh')
    assert 'PROXY_AGENT_RUN_TOKEN="$pa_stop_token"' in complete


def test_raced_capacity_stop_overrides_stale_done_for_state_pm_and_issue_thread(tmp_path):
    name = 'px-capacity-test'
    state = tmp_path / 'state' / name
    active = state / 'active'
    active.mkdir(parents=True)
    (active / 'token').write_text('test-token')
    manifest = state / 'manifest.json'
    manifest.write_text(json.dumps({'token': 'test-token', 'type': 'hd-builder', 'state': 'running'}))
    job = tmp_path / 'job'
    job.mkdir()
    # This is the marker + exit code produced by the raced spawn test above.
    (job / 'capacity-stop').write_text('spark_pool_cap\n')
    out, jsonl = tmp_path / 'out', tmp_path / 'stream.jsonl'
    out.write_text('DONE: prior segment\n')
    jsonl.write_text(json.dumps({'type': 'result', 'result': 'DONE: prior segment'}) + '\n')
    brief = tmp_path / 'brief'
    brief.write_text('ISSUE: #12345\n')
    scripts = tmp_path / '.claude/scripts'
    scripts.mkdir(parents=True)
    for script in ('proxy-agent-stop.sh', 'proxy-agent-notify.py', 'proxy-run-state.py'):
        shutil.copy2(SCRIPT.with_name(script), scripts / script)
    pm_stub = scripts / 'message-pm.sh'
    pm_stub.write_text('#!/bin/bash\nprintf "%s\\n" "$2"\n')
    pm_stub.chmod(0o700)
    thread_stub = tmp_path / 'thread.py'
    thread_stub.write_text('print("C0ALZJHGE49\\t1796046299.209449\\tissue-body")\n')
    ledger_stub = tmp_path / 'ledger.py'
    ledger_stub.write_text('# no external writes\n')
    env = dict(os.environ, HOME=str(tmp_path), PROXY_AGENT_RUN_NAME=name, PROXY_AGENT_RUN_TOKEN='test-token',
               PROXY_AGENT_RUN_STATE_DIR=str(state.parent), PROXY_AGENT_PM_OPS_CLI=str(ledger_stub),
               PROXY_NOTIFY_PM_OPS=str(thread_stub), PROXY_QUEUE_DRAIN='0',
               PROXY_AGENT_COMBINED_LOG=str(job / 'combined.log'))
    env.update(NAME=name, MODEL_ID=INKLING, TYPE='hd-builder', PROMPT_FILE=str(brief), JOB_DIR=str(job),
               OUT=str(out), JSONL=str(jsonl), LOG=str(job / 'log'), DELIVERY=str(job / 'delivery'),
               STATE_HELPER=str(scripts / 'proxy-run-state.py'), CHANNEL='test-channel')
    env.pop('PROXY_RESUME_ORIGINAL', None)
    emitter = _slice("  printf 'PA_ACTUAL_MODEL=", '  printf "trap complete EXIT')
    shell = subprocess.run(['bash', '-c', emitter], env=env, text=True, capture_output=True, check=True).stdout
    stop = subprocess.run(['bash', '-c', 'tmux() { :; }\n' + shell + '\ntrap complete EXIT\nexit 75'],
                          env=env, text=True, capture_output=True, timeout=20)
    assert stop.returncode == 75, stop.stderr
    row = json.loads(manifest.read_text())
    assert (row['state'], row['reason'], row['rc'], row['result']) == (
        'refused', 'capacity-stop', '75', 'CAPACITY: Spark capacity admission refused')
    assert 'result_block' not in row
    pm = (job / 'delivery').read_text()
    assert 'CAPACITY: Spark capacity admission refused' in pm and 'reason=capacity-stop' in pm
    assert 'DONE' not in pm and 'RESULT_JSON' not in pm
    assert json.loads(pm.split('ISSUE_THREAD_FOR_PM ', 1)[1]) == {
        'channel': 'C0ALZJHGE49', 'thread_ts': '1796046299.209449',
        'body': 'hd-builder CAPACITY on #12345: Spark capacity admission refused; lane is resumable.',
    }
    assert out.read_text() == 'DONE: prior segment\n'

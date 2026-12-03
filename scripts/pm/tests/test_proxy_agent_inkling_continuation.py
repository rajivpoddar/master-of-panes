"""Physical Spark admission and the continuation runner’s capacity-stop receipt."""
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


CAPS = (_slice('proxy_agent_router_identity() {', '# The two restricted upstreams')
        + _slice('proxy_agent_spark_cap() {', 'proxy_agent_run_segment() {')
        + _slice('proxy_agent_pool_blocked() {', '# Is this launch a P0?'))


def _run(tmp_path, caps_env, model, live, env=None):
    """Source the real Spark reader and selector, stub only the live process count, and print the decision plus the recorded pool/cap."""
    state = tmp_path / '.claude' / 'state'
    state.mkdir(parents=True, exist_ok=True)
    (state / 'proxy-caps.env').write_text(caps_env)
    body = (
        'set -uo pipefail\nTYPE=hd-proof-qa\nROLE_BRIEF=\nPROXY_AGENT_CAP_OVERRIDE=\n'
        + CAPS
        + f'proxy_agent_pool_live() {{ printf "%s\\n" {live}; }}\n'
        + '_PA_SPARK_ENV_CAP=${SPARK_PROXY_CAP:-}\n'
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


def test_cloud_count_keys_do_not_gate_legacy_selection(tmp_path):
    caps = 'OPENCODE_PROXY_CAP=0\nSPARK_PROXY_CAP=0\nGROK_PROXY_CAP=0\nPROXY_AGENT_TOTAL_CAP=0\n'
    for model in (OPENCODE, 'gpt-6.2-sol', 'grok-4.7', 'claude-opus-5-5', 'sarvam-kimi-k3'):
        assert _run(tmp_path, caps, model, 99) == 'free pool= cap='


def _spark_policy(tmp_path, process_lines):
    state = tmp_path / '.claude/state'
    state.mkdir(parents=True, exist_ok=True)
    table = tmp_path / 'process-table'
    table.write_text(process_lines)
    ps = tmp_path / 'ps-fixture'
    ps.write_text('#!/bin/sh\n/bin/cat "$HOME/process-table"\n')
    ps.chmod(0o700)
    policy = _slice('proxy_agent_process_policy() {', '\nproxy_agent_spark_cap() {')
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

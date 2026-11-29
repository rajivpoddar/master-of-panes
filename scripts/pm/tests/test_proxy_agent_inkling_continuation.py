"""Contract tests: inkling counts against SPARK_PROXY_CAP, and the continuation runner reads the same proxy-caps.env caps as the launcher.

Trigger (PM brief, 2026-11-29): 4+ pi/inkling QA lanes stopped mid-work with
`PROXY_AGENT_CONTINUE_REFUSED model=pi/inkling-2-mini cap=2 reason=opencode_pool_cap`. The generated runner is a fresh bash process that never
loaded ~/.claude/state/proxy-caps.env, so proxy_agent_pool_blocked fell back to a hard-coded inkling cap of 2, and the refusal named the wrong pool.
Rajiv (D0AMF0XE6TS thread 1795867385.172389, ts 1795917198.039099): "drop inkling. just use spark proxy cap." There is no inkling pool: inkling-2-mini and
pi/inkling-2-mini share SPARK_PROXY_CAP with ornith/qwen, and the refusal reason is spark_pool_cap.

MoP changes carry no local proof requirement; these are repo tests, not run by the repair agent.
"""
import os
import subprocess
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


LOADER = _slice('proxy_agent_load_caps_env() {', '\nproxy_agent_load_caps_env\n')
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
    spawn = SRC.index("printf '  %q ' \"$CLAUDE_BIN\" \"${ARGS[@]}\"", gate)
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
    assert _run_role_exempt_example()  # the same policy used by launcher is available to Spark


def _run_role_exempt_example():
    result = subprocess.run(['bash', '-c', 'TYPE=growth; ROLE_BRIEF=; PROXY_AGENT_CAP_OVERRIDE=\n'
                             + CAPS + f'proxy_agent_pool_live() {{ echo 1; }}\nSPARK_PROXY_CAP=1\n'
                             + f'proxy_agent_pool_blocked {INKLING} && exit 1 || exit 0\n'],
                            capture_output=True, text=True)
    return result.returncode == 0


def test_launcher_and_runner_share_one_caps_loader_without_an_inkling_key():
    # The launcher's top-level read goes through the same function the runner declares (no second inline copy to drift).
    assert SRC.count('PROXY_AGENT_TOTAL_CAP|PROXY_AGENT_CLAUDE_CAP|PM_SUBAGENT_CAP|CODEX_PROXY_CAP') == 1
    assert '\nproxy_agent_load_caps_env\n' in SRC
    assert 'INKLING_PROXY_CAP' not in LOADER
    assert 'INKLING_PROXY_CAP' not in CAPS

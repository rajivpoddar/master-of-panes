"""Pi stays fenced; native Inkling can opt into the same write-only policy."""
import json
import os
import re
import runpy
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "shared-assets/claude/scripts"
SRC = (SCRIPTS / "proxy-agent.sh").read_text()


def policy_for(tmp_path, fence, model="pi/inkling-2-mini"):
    start = SRC.index('HELPER_READONLY="$_HELPER_READONLY" PROXY_AGENT_TYPE_FOR_SANDBOX')
    code = SRC[start:].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    dest = tmp_path / "settings.json"
    result = subprocess.run([sys.executable, "-I", "-", str(tmp_path / "no-project-settings"), str(dest), str(fence), model, "claude"],
                            input=code, text=True, check=True, capture_output=True,
                            env={**os.environ, "HELPER_READONLY": "0", "PROXY_AGENT_TYPE_FOR_SANDBOX": "claude"})
    return dest, result.stdout.strip()


def settings_for(tmp_path, fence):
    return policy_for(tmp_path, fence)[0]


FENCE_POLICY = re.search(r"^FENCE_ON=0\n.*?(?=^# Direct DeepSeek emergency gate,)", SRC, re.M | re.S).group()
NATIVE_COMMAND = re.search(r'^CLAUDE_CMD=\("\$CLAUDE_BIN"\)\n.*?^fi$', SRC, re.M | re.S).group()


def choose_fence(model, opt_in):
    env = {k: v for k, v in os.environ.items() if k != "PROXY_AGENT_INKLING_FENCE"}
    if opt_in is not None:
        env["PROXY_AGENT_INKLING_FENCE"] = opt_in
    result = subprocess.run(["bash", "-c", 'MODEL_ID="$1"\n' + FENCE_POLICY + '\nprintf "%s" "$FENCE_ON"',
                             "test", model], capture_output=True, text=True, check=True, env=env)
    return int(result.stdout)


@pytest.mark.parametrize("opt_in", [None, "0", "1"])
@pytest.mark.parametrize("model", [
    "gpt-6.2-sol(high)", "gpt-6-luna", "gpt-6.1-terra", "claude-sonnet-5-5", "ultra/claude-sonnet-5-5", "grok-4.7",
    "pi/inkling-2-mini", "inkling-2-mini", "pi/other", "ornith-1.5-35b-a3b", "qwen3.8-flash-next",
])
def test_fence_follows_routed_model_with_no_network_policy(tmp_path, model, opt_in):
    fence = choose_fence(model, opt_in)
    assert fence == int(model == "pi/inkling-2-mini" or (model == "inkling-2-mini" and opt_in == "1"))
    settings, profile = policy_for(tmp_path, fence, model)
    sandbox = json.loads(settings.read_text())["sandbox"]
    assert bool(profile) is (model == "inkling-2-mini" and opt_in == "1")
    assert sandbox["enabled"] is (model == "pi/inkling-2-mini")
    assert sandbox["failIfUnavailable"] is sandbox["enabled"]
    assert sandbox["autoAllowBashIfSandboxed"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert "network" not in sandbox


def native_command(fence, profile):
    script = 'MODEL_ID=inkling-2-mini\nFENCE_ON="$1"\nWRITE_FENCE_PROFILE="$2"\nCLAUDE_BIN=/mock/claude\n'
    return subprocess.run(["bash", "-c", script + NATIVE_COMMAND + '\nprintf "%s\\n" "${CLAUDE_CMD[@]}"',
                           "test", str(fence), profile], capture_output=True, text=True)


def test_native_default_launch_does_not_wrap_or_refuse_when_profile_is_missing():
    result = native_command(choose_fence("inkling-2-mini", None), "")
    assert (result.returncode, result.stdout.splitlines(), result.stderr) == (0, ["/mock/claude"], "")


def test_native_opt_in_refuses_missing_profile_and_restores_macos_wrapper(tmp_path):
    fence = choose_fence("inkling-2-mini", "1")
    result = native_command(fence, "")
    assert result.returncode == 2
    assert "reason=native_inkling_write_fence_unavailable" in result.stderr
    if os.access("/usr/bin/sandbox-exec", os.X_OK):
        _, profile = policy_for(tmp_path, fence, "inkling-2-mini")
        result = native_command(fence, profile)
        assert result.returncode == 0, result.stderr
        assert result.stdout == (
            f"/usr/bin/sandbox-exec\n-p\n{profile}\n/usr/bin/env\nTMPDIR=/private/tmp\n/mock/claude\n"
        )


def test_only_the_named_paths_are_writable(tmp_path):
    sandbox = json.loads(settings_for(tmp_path, 1).read_text())["sandbox"]
    assert set(sandbox["filesystem"]["allowWrite"]) == {
        "/tmp", "/private/tmp", "/Users/rajiv/.heydonna/qa-convex-leases", "/Users/rajiv/.npm",
        "/Users/rajiv/.bun", "/Users/rajiv/.cache", "/Users/rajiv/.claude/state",
        "/Users/rajiv/.claude/projects", "/tmp/proxy-agent", "/tmp/agent-progress",
    }
    for command in sandbox["excludedCommands"]:
        assert command.split()[0] not in ("ssh", "gh", "python", "python3", "node", "npm", "npx",
                                         "bash", "sh", "bun", "git", "rtk")


def test_pi_applies_the_same_write_allowlist_without_a_network_profile(tmp_path):
    path = settings_for(tmp_path, 1)
    fence = runpy.run_path(str(SCRIPTS / "pi-lane/claude"))["fenced_pi_argv"]
    cmd, flag, profile, *rest = fence(["pi", "--mode", "rpc"], path)
    assert (cmd, flag, rest) == ("/usr/bin/sandbox-exec", "-p", ["pi", "--mode", "rpc"])
    assert "(allow default)" in profile and "(deny file-write*)" in profile
    roots = json.loads(path.read_text())["sandbox"]["filesystem"]["allowWrite"]
    assert all(f"(subpath {json.dumps(os.path.realpath(p))})" in profile for p in roots)
    assert "network" not in profile
    with pytest.raises(ValueError, match="did not enable"):
        fence(["pi"], settings_for(tmp_path, 0))


@pytest.mark.skipif(sys.platform != "darwin", reason="MoP's write-only profile runs on macOS")
def test_native_write_fence_denies_home_writes_but_allows_scratch_and_tcp(tmp_path):
    _, profile = policy_for(tmp_path, 1, "inkling-2-mini")
    pi_fence = runpy.run_path(str(SCRIPTS / "pi-lane/claude"))["fenced_pi_argv"]
    assert profile == pi_fence(["pi"], settings_for(tmp_path, 1))[2]
    probe = '''
import pathlib, socket, sys
protected, scratch, port = sys.argv[1:]
try:
    pathlib.Path(protected).write_text("unexpected")
except PermissionError:
    pass
else:
    raise AssertionError("write fence did not protect the home directory")
pathlib.Path(scratch).write_text("scratch works")
with socket.create_connection(("127.0.0.1", int(port)), timeout=2) as conn:
    conn.sendall(b"network open")
'''
    with (tempfile.NamedTemporaryFile(dir=Path.home()) as protected,
          tempfile.NamedTemporaryFile(dir="/private/tmp") as scratch,
          socket.socket() as listener):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, sys.executable, "-I", "-c", probe,
                        protected.name, scratch.name, str(listener.getsockname()[1])], check=True, timeout=5)
        with listener.accept()[0] as client:
            assert client.recv(32) == b"network open"
        assert Path(scratch.name).read_text() == "scratch works"
        assert Path(protected.name).read_bytes() == b""


def test_ssh_fence_installed_without_loopback_globs(tmp_path):
    settings = json.loads(settings_for(tmp_path, 1).read_text())
    assert not any("ssh " in rule for rule in settings["permissions"]["deny"])
    assert any("scripts/ssh_fence.py" in hook["command"]
               for group in settings["hooks"]["PreToolUse"] for hook in group["hooks"])


def test_runner_resolves_gh_token_at_run_time_and_never_writes_it():
    assert 'GH_TOKEN="$(gh auth token 2>/dev/null || true)"' in SRC
    assert "export GH_TOKEN=%q" not in SRC
    assert "printf 'export %s=%q\\n' \"$key\" \"${!key}\"" in SRC
    assert "GH_*" not in SRC.split("while IFS= read -r key; do", 1)[1].split("done < <(compgen -e)", 1)[0]

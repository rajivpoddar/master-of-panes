"""Both Inkling routes get a write fence, not an egress filter."""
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
    result = subprocess.run([sys.executable, "-I", "-", str(tmp_path / "no-project-settings"), str(dest), str(fence), model],
                            input=code, text=True, check=True, capture_output=True,
                            env={**os.environ, "HELPER_READONLY": "0", "PROXY_AGENT_TYPE_FOR_SANDBOX": "claude"})
    return dest, result.stdout.strip()


def settings_for(tmp_path, fence):
    return policy_for(tmp_path, fence)[0]


@pytest.mark.parametrize("model,fence", [
    ("gpt-6.2-sol(high)", 0), ("gpt-6-luna", 0), ("gpt-6.1-terra", 0),
    ("claude-sonnet-5-5", 0), ("ultra/claude-sonnet-5-5", 0), ("grok-4.7", 0),
    ("pi/inkling-2-mini", 1), ("inkling-2-mini", 1), ("pi/other", 0),
    ("ornith-1.5-35b-a3b", 0), ("qwen3.8-flash-next", 0),
])
def test_fence_follows_routed_model_with_no_network_policy(tmp_path, model, fence):
    functions = "\n".join(re.search(rf"^{name}\(\) \{{\n.*?^\}}", SRC, re.M | re.S).group()
                          for name in ("proxy_agent_router_identity", "proxy_agent_is_local_model"))
    policy = re.search(r"^FENCE_ON=0\n[^\n]+", SRC, re.M).group()
    for override in ("", "0", "1"):
        result = subprocess.run(["bash", "-c", functions + '\nMODEL_ID="$1"\n' + policy + '\nprintf "%s" "$FENCE_ON"',
                                 "test", model], capture_output=True, text=True, check=True,
                                env={**os.environ, "PROXY_AGENT_SANDBOX": override})
        assert result.stdout == str(fence)
    settings, profile = policy_for(tmp_path, fence, model)
    sandbox = json.loads(settings.read_text())["sandbox"]
    assert bool(profile) is (model == "inkling-2-mini")
    assert sandbox["enabled"] is (model == "pi/inkling-2-mini")
    assert sandbox["failIfUnavailable"] is sandbox["enabled"]
    assert sandbox["autoAllowBashIfSandboxed"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert "network" not in sandbox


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


def test_ssh_back_to_this_mac_is_denied(tmp_path):
    deny = json.loads(settings_for(tmp_path, 1).read_text())["permissions"]["deny"]
    for target in ("localhost", "127.0.0.1", "heydonna.local", "192.168.68.111"):
        assert f"Bash(ssh *{target}*)" in deny


def test_runner_resolves_gh_token_at_run_time_and_never_writes_it():
    assert 'GH_TOKEN="$(gh auth token 2>/dev/null || true)"' in SRC
    assert "export GH_TOKEN=%q" not in SRC
    assert "printf 'export %s=%q\\n' \"$key\" \"${!key}\"" in SRC
    assert "GH_*" not in SRC.split("while IFS= read -r key; do", 1)[1].split("done < <(compgen -e)", 1)[0]

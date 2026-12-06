import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'ssh_fence.py'
spec = importlib.util.spec_from_file_location('ssh_fence', SCRIPT)
fence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fence)


@pytest.mark.parametrize('command', [
    'ssh localhost', 'ssh user@127.0.0.1', 'ssh 127.2.3.4', 'ssh [::1]',
    'ssh ssh://user@[::1]:22', 'ssh 0.0.0.0', 'ssh 192.168.68.111',
    'ssh heydonna', 'ssh heydonna.local', 'ssh -p 22 user@localhost',
    'ssh -i identity -J user@localhost remote', 'ssh -o Hostname=127.0.0.1 remote',
    'ssh -o ProxyJump=remote,localhost remote', 'ssh -o ProxyCommand=none remote',
    'ssh -o LocalCommand=none remote', 'ssh -o PermitLocalCommand=no remote',
    'scp user@localhost:/tmp/a /tmp/b', 'sftp [::1]', 'true && ssh localhost',
    'ssh remote true\nssh localhost', "bash -c 'ssh localhost'",
    'ssh -Z localhost', "ssh 'localhost",
    'ssh -o ProxyCommand=x host',
    'ssh 127.0.0.1',
])
def test_refused(command):
    assert fence.blocked(command)


@pytest.mark.parametrize('command', [
    'ssh remote docker run -p 127.0.0.1:3000:3000 image',
    "ssh remote 'curl http://localhost:3000 && docker ps'",
    'ssh -L 127.0.0.1:3000:localhost:3000 remote',
    'ssh -R 127.0.0.1:3000:localhost:3000 remote',
    'ssh -o BatchMode=yes -p 22 remote echo localhost',
    'scp remote:/tmp/a /tmp/b', 'sftp remote',
])
def test_allowed(command):
    assert not fence.blocked(command)


@pytest.mark.parametrize('command', [
    '/private/tmp/x/tools/shadow-install.sh --host 78.46.17.59 --key /Users/rajiv/.ssh/id_ed25519_mac_runner --phase secrets --dry-run --secrets-map /tmp/m.txt',
    "/Users/rajiv/.claude/scripts/message-pm.sh 'BLOCKED: SSH fence refused'",
    'git -C /private/tmp/x/.ssh/y status',
])
def test_allowed_dot_ssh_path_arguments(command):
    assert not fence.blocked(command)


def test_v2_installs_hook_without_loopback_globs(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'proxy-launcher-v2'))
    import proxy_settings
    monkeypatch.setattr(proxy_settings, 'HOME', tmp_path)
    monkeypatch.setattr(proxy_settings, 'PM_REPO', tmp_path)
    guards = tmp_path / '.claude/hooks'
    guards.mkdir(parents=True)
    for name in ('block-raw-tmux-slot.sh', 'pretooluse-reason-wrapper.sh'):
        (guards / name).touch()
    settings = tmp_path / '.claude/settings.json'
    settings.write_text(json.dumps({'hooks': {'PreToolUse': [{'hooks': [
        {'command': name} for name in proxy_settings.PM_PRETOOL
    ]}]}}))
    hooks = proxy_settings.shared_hooks()
    assert any('scripts/ssh_fence.py' in h['command'] for g in hooks for h in g['hooks'])


def test_hook_exit_status():
    for command, expected in [('ssh localhost', 2), ('ssh remote curl localhost', 0)]:
        result = subprocess.run([sys.executable, '-I', str(SCRIPT)], input=json.dumps({'tool_input': {'command': command}}),
                                text=True, capture_output=True, check=False)
        assert result.returncode == expected

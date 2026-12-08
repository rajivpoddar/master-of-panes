"""Host-only Phase B proof: real shim, tmux, worker, ledger and drain; $0 provider."""
import datetime as dt
import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

import pytest

PM = Path(__file__).resolve().parents[1]
V2 = PM / 'proxy-launcher-v2'
SHARED = PM / 'shared-assets/claude/scripts'
PIN = 'gpt-6.2-sol(xhigh)'


def executable(path, text):
    path.write_text(text)
    path.chmod(0o700)


def eventually(read, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if value := read():
                return value
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        time.sleep(0.05)
    pytest.fail('timed out waiting for controlled lane state')


@pytest.fixture
def host(tmp_path, monkeypatch):
    operator = Path.home()
    live_pm = operator / 'Downloads/projects/heydonna-app/.claude/settings.json'
    live_hooks = operator / '.claude/hooks'
    live_scripts = operator / '.claude/scripts'
    helpers = [live_scripts / n for n in ('proxy-agent-result.py', 'gh_budget.py')]
    tmux = shutil.which('tmux')
    if not tmux or not all(p.is_file() for p in (live_pm, *helpers, live_hooks / 'block-raw-tmux-slot.sh',
                                                  live_hooks / 'pretooluse-reason-wrapper.sh')):
        pytest.skip('requires the installed PM settings, slot guard, result helper and tmux')
    home = tmp_path / 'home'
    pm_repo = home / 'Downloads/projects/heydonna-app'
    bin_dir = tmp_path / 'bin'
    for path in (pm_repo / '.claude', bin_dir, home / '.claude/agents', home / '.claude/hooks', home / '.claude/scripts',
                 home / '.config/cliproxyapi', tmp_path / 'jobs'):
        path.mkdir(parents=True)
    (pm_repo / '.claude/settings.json').symlink_to(live_pm)
    for name in ('block-raw-tmux-slot.sh', 'pretooluse-reason-wrapper.sh'):
        (home / '.claude/hooks' / name).symlink_to(live_hooks / name)
    for helper in helpers:
        (home / '.claude/scripts' / helper.name).symlink_to(helper)
    (home / '.claude/agents/claude.md').write_text('Synthetic lane.\n')
    (tmp_path / 'brief.md').write_text('Synthetic Phase B lifecycle proof.\n')
    executable(home / '.claude/scripts/proxy-agent.sh', '#!/bin/sh\nprintf BAD_V1_LAUNCH > "$FIXTURE/bad-v1"\nexit 99\n')
    executable(bin_dir / 'tmux', f'#!/bin/sh\nexec {shlex.quote(tmux)} -f /dev/null -L v2-proof-{uuid.uuid4().hex} "$@"\n')
    executable(bin_dir / 'gh', f'#!{sys.executable}\n' + '''import os, signal, subprocess, sys
if sys.argv[1:] == ['auth', 'token'] and os.getenv('PROXY_AGENT_NAME', '').endswith('-crash'):
    parent = os.getppid()
    cmd = subprocess.check_output(['/bin/ps', '-p', str(parent), '-o', 'command='], text=True)
    assert '/proxy_worker.py ' in cmd and '/jobs/proxy-agent-job.' in cmd
    os.kill(parent, signal.SIGKILL)
else:
    print('[]')
''')
    executable(bin_dir / 'memory_pressure', '#!/bin/sh\nprintf "System-wide memory free percentage: 99%%\\n"\n')
    executable(bin_dir / 'sysctl', '#!/bin/sh\nprintf "used = 0M\\n"\n')
    executable(bin_dir / 'claude', f'#!{sys.executable}\n' + '''import json, os, pathlib, subprocess, sys, urllib.request
args = sys.argv
settings = json.loads(pathlib.Path(args[args.index('--settings') + 1]).read_text())
cmd, = [h['command'] for group in settings['hooks']['PreToolUse'] if group['matcher'] == 'Bash'
        for h in group['hooks'] if 'block-raw-tmux-slot.sh' in h['command']]
for tool, decision in [('tmux capture-pane -p', False), ('tmux paste-buffer', True)]:
    r = subprocess.run(cmd, shell=True, text=True, capture_output=True, check=True,
                       input=json.dumps({'tool_input': {'command': tool}}))
    assert (json.loads(r.stdout)['hookSpecificOutput']['permissionDecision'] == 'deny') if decision else not r.stdout
name = args[args.index('--name') + 1]
model = args[args.index('--model') + 1]
assert os.environ['PROXY_LAUNCHER_V2'] == '1'
url = os.environ['ANTHROPIC_BASE_URL']
assert url.startswith('http://127.0.0.1:')
payload = json.dumps({'name': name, 'model': model, 'guard': 'allowed_read_denied_write'}).encode()
with urllib.request.urlopen(url + '/controlled', data=payload, timeout=25) as response:
    text = response.read().decode()
print(json.dumps({'type': 'result', 'session_id': 'fixture-session', 'result': text, 'usage': {'input_tokens': 1}}))
''')
    calls = []

    class Provider(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            assert self.path == '/controlled'
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            lane = payload['name']
            calls.append(payload)
            seq = sum(call['name'] == lane for call in calls)
            text = eventually(lambda: (tmp_path / f'reply-{lane}-{seq}').read_text(), timeout=22).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(text)

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Provider)
    provider = threading.Thread(target=server.serve_forever, daemon=True)
    provider.start()
    (home / '.config/cliproxyapi/client.env').write_text(
        f'CLIPROXY_BASE_URL=http://127.0.0.1:{server.server_port}\nCLIPROXY_API_KEY=synthetic-key\n')
    env = {'HOME': str(home), 'PATH': f'{bin_dir}:{Path(sys.executable).parent}:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin',
           'SHELL': '/bin/sh', 'TERM': 'xterm', 'TMPDIR': str(tmp_path / 'jobs'), 'FIXTURE': str(tmp_path),
           'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs'), 'PROXY_QUEUE_STATE_DIR': str(tmp_path / 'queue'),
           'PROXY_AGENT_PM_OPS_CLI': str(SHARED / 'pm-ops-legacy.py'), 'PM_OPS_DB': str(tmp_path / 'ledger.db'),
           'PROXY_AGENT_OUT_DIR': str(tmp_path / 'out'), 'PROXY_AGENT_COMBINED_LOG': str(tmp_path / 'combined.log'),
           'PROXY_BURN_V2_CACHE': str(tmp_path / 'meters.json'), 'PROXY_AGENT_RUNNING_WAIT_S': '4',
           'PROXY_AGENT_DISK_WATCH': '0', 'PROXY_QUEUE_DRAIN': '0', 'PROXY_AGENT_TMUX_SESSION': 'proof',
           'PROXY_AGENT_PRIORITY_LOOKUP': '0', 'GIT_CONFIG_NOSYSTEM': '1',
           'INKLING_HEALTH_URL': 'http://127.0.0.1:9/v1/models'}  # fixture must not depend on live Spark
    worker = [sys.executable, '-I']
    ledger = [*worker, env['PROXY_AGENT_PM_OPS_CLI']]

    def run(args, **opts):
        return subprocess.run(args, env=env, cwd=pm_repo, capture_output=True, text=True, timeout=25, **opts)

    # cb1c5e28: every lane, PM roles included, gets a worktree cut from a mirror of the PM checkout's origin. The PM checkout
    # therefore needs a real origin with a main branch, and the mirror and worktree root must be fixture-local: the launcher
    # hard-codes /private/tmp/proxy-worktrees, whose live mirror points at GitHub and must never see fixture refs.
    def git(cwd, *args):
        subprocess.run(['git', '-C', str(cwd), '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', *args],
                       env=env, check=True, capture_output=True, text=True, timeout=25)

    origin, seed = tmp_path / 'origin.git', tmp_path / 'seed'
    git(tmp_path, 'init', '--bare', '-b', 'main', str(origin))
    git(tmp_path, 'init', '-b', 'main', str(seed))
    git(seed, 'commit', '--allow-empty', '-m', 'fixture main')
    git(seed, 'push', str(origin), 'main')
    run(['git', 'init'], check=True)
    git(pm_repo, 'remote', 'add', 'origin', str(origin))
    pm_copy = tmp_path / 'pm'
    v2 = pm_copy / 'proxy-launcher-v2'
    shutil.copytree(V2, v2, ignore=shutil.ignore_patterns('__pycache__', 'test_*'))
    (pm_copy / 'shared-assets').symlink_to(PM / 'shared-assets')
    launcher = v2 / 'proxy_launcher.py'
    live_root = "WORKTREES = Path('/private/tmp/proxy-worktrees')"
    source = launcher.read_text()
    assert live_root in source, 'launcher no longer hard-codes the lane worktree root; update this fixture'
    launcher.write_text(source.replace(live_root, f"WORKTREES = Path({str(tmp_path / 'worktrees')!r})"))
    monkeypatch.setattr(sys.modules[__name__], 'V2', v2)
    run([*ledger, 'init'], check=True)
    run(['tmux', 'new-session', '-d', '-s', 'proof'], check=True)
    try:
        yield env, run, calls
    finally:
        run(['tmux', 'kill-server'])
        server.shutdown()
        server.server_close()
        provider.join(timeout=2)


def test_opt_in_worker_lifecycle_and_scoped_exact_pin_resume(tmp_path, host):
    env, run, calls = host
    worker = [sys.executable, '-I']
    prefix = f'v2-proof-{os.getpid()}'

    def row(lane, kind='proxy_run'):
        with sqlite3.connect(env['PM_OPS_DB']) as db:
            result = db.execute('SELECT status,evidence_json FROM obligations WHERE target_id=? AND kind=? ORDER BY id DESC LIMIT 1',
                                (lane, kind)).fetchone()
        return (result[0], json.loads(result[1])) if result else None

    def registry(lane):
        return Path(env['PROXY_AGENT_RUN_STATE_DIR']) / lane

    def state(lane):
        return json.loads((registry(lane) / 'manifest.json').read_text())

    def meter(burn):
        # This is the real V2 admission input, in a fresh scratch root. No live meter is written.
        now = time.time()
        path = Path(env['PROXY_BURN_V2_CACHE'])
        update = path.with_suffix('.new')
        update.write_text(json.dumps({'version': 1, 'generated_at': now, 'max_age_seconds': 600, 'pools': {
            'codex': {'observed_at': now, 'burn': burn, 'budget': 10, 'per_lane_rate': 0.25, 'valid_until': now + 600}}}))
        update.replace(path)

    def launch(lane, **extra):
        command = [str(V2 / 'proxy-agent-v2.sh'), 'claude', str(tmp_path / 'brief.md'), '--pm-role', '--model', PIN]
        return subprocess.Popen(command, env={**env, 'PROXY_LAUNCHER_V2': '1', 'PROXY_AGENT_NAME': lane, **extra},
                                cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def complete(process, rc):
        _, err = process.communicate(timeout=20)
        assert process.returncode == rc, err
        return err

    def wait_running(lane):
        eventually(lambda: row(lane)[1]['state'] == 'running' if row(lane) else False)
        eventually(lambda: any(call['name'] == lane for call in calls))
        return state(lane)

    def reply(lane, text, seq=1):
        (tmp_path / f'reply-{lane}-{seq}').write_text(text)

    run(['tmux', 'set-option', '-g', 'remain-on-exit', 'on'], check=True)
    primary = run(['tmux', 'display-message', '-p', '-t', 'proof:0', '#{window_id}'], check=True).stdout.strip()
    sibling = run(['tmux', 'new-window', '-d', '-P', '-F', '#{window_id}', '-t', 'proof'], check=True).stdout.strip()
    before = set(run(['tmux', 'list-windows', '-t', 'proof', '-F', '#{window_id}'], check=True).stdout.split())
    meter(1)
    lane = prefix + '-done'
    proc = launch(lane)
    wait_running(lane)
    windows = set(run(['tmux', 'list-windows', '-t', 'proof', '-F', '#{window_id}'], check=True).stdout.split())
    own, = windows - before
    reply(lane, 'DONE: fixture complete')
    complete(proc, 0)
    eventually(lambda: own not in run(['tmux', 'list-windows', '-t', 'proof', '-F', '#{window_id}'], check=True).stdout.split())
    after = set(run(['tmux', 'list-windows', '-t', 'proof', '-F', '#{window_id}'], check=True).stdout.split())
    assert {primary, sibling} <= after
    assert state(lane)['state'] == 'done' and row(lane)[0] != 'open' and not (registry(lane) / 'active').exists()

    lane = prefix + '-capacity'
    proc = launch(lane)
    first = wait_running(lane)
    meter(15)
    reply(lane, 'Fixture checkpoint for continuation')
    complete(proc, 75)
    assert state(lane)['reason'] == 'capacity-stop' and not (registry(lane) / 'active').exists()
    status, evidence = row(lane, 'proxy_relaunch')
    queued = evidence['relaunch']
    words = shlex.split(queued['cmd'])
    assert status == 'open' and queued['env']['PROXY_LAUNCHER_V2'] == '1'
    assert words[-4:] == ['--resume', lane, '--model', PIN] and queued['model_args'] == ['--model', PIN]
    assert str(V2 / 'proxy-agent-v2.sh') in words and 'PROXY_LAUNCHER_V2=1' in words
    assert len([c for c in calls if c['name'] == lane]) == 1

    unrelated = prefix + '-legacy'
    legacy = Path(env['HOME']) / '.claude/scripts/proxy-agent.sh'
    command = shlex.join(['env', f'PROXY_AGENT_NAME={unrelated}', str(legacy), 'claude', str(tmp_path / 'brief.md')])
    record = {'relaunch': {'name': unrelated, 'type': 'claude', 'cmd': command, 'cwd': str(tmp_path), 'brief': str(tmp_path / 'brief.md')}}
    run([*worker, env['PROXY_AGENT_PM_OPS_CLI'], 'obligation-upsert', '--kind', 'proxy_relaunch', '--target-type', 'proxy',
         '--target-id', unrelated, '--title', 'Unrelated V1 lane', '--action', command, '--evidence-json', json.dumps(record)], check=True)
    meter(1)
    env['PROXY_LAUNCHER_V2'] = '0'  # ambient state must not de-select the recorded opt-in
    drained = run([*worker, str(V2 / 'proxy-queue-drain.py'), 'drain', '--v2-lane', lane], check=True)
    assert f'lane={lane}' in drained.stdout and ' -> launched' in drained.stdout, drained.stdout
    assert unrelated not in drained.stdout and row(unrelated, 'proxy_relaunch')[0] == 'open' and not (tmp_path / 'bad-v1').exists()
    second = state(lane)
    assert second['token'] != first['token'] and second['cwd_identity'] == first['cwd_identity'] and second['model_arg'] == PIN
    reply(lane, 'DONE: exact-pin resume complete', seq=2)
    eventually(lambda: state(lane)['state'] == 'done' and not (registry(lane) / 'active').exists())
    assert row(lane, 'proxy_relaunch')[0] != 'open'
    assert [c['model'] for c in calls if c['name'] == lane] == [PIN, PIN]

    lane = prefix + '-crash'
    err = complete(launch(lane), 2)
    assert 'worker_exited_before_receipt' in err and 'custody=released' in err
    assert not (registry(lane) / 'active').exists() and state(lane)['state'] == 'failed' and row(lane, 'proxy_relaunch') is None
    assert not any(call['name'] == lane for call in calls)

    lane = prefix + '-live'
    proc = launch(lane, PROXY_AGENT_WORKER_WAIT_S='3')
    running = wait_running(lane)
    err = complete(proc, 0)  # live worker, late receipt: started, never a false exit 2
    assert 'PROXY_AGENT_STARTED' in err and 'worker_wait_deadline' in err and 'custody=retained' in err
    assert (registry(lane) / 'active/token').read_text() == running['token'] and row(lane, 'proxy_relaunch') is None
    assert 'ALREADY_RUNNING' in complete(launch(lane), 75)  # still owned: refused, no second runtime or queue row
    reply(lane, 'DONE: original worker remains in custody')
    eventually(lambda: state(lane)['state'] == 'done' and not (registry(lane) / 'active').exists())
    assert [c['model'] for c in calls if c['name'] == lane] == [PIN]
    assert all(call['guard'] == 'allowed_read_denied_write' for call in calls)

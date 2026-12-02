"""Exercise the pane move race on an isolated tmux server."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid

import pytest


def test_moved_worker_does_not_close_original_window(tmp_path, monkeypatch):
    tmux = shutil.which('tmux')
    if not tmux:
        pytest.skip('tmux unavailable')
    socket = 'mop-window-race-' + uuid.uuid4().hex
    def run(*args):
        return subprocess.run([tmux, '-f', '/dev/null', '-L', socket, *args],
                              check=True, capture_output=True, text=True)
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    wrapper = bindir / 'tmux'
    wrapper.write_text(f'#!/bin/sh\nexec {tmux} -f /dev/null -L {socket} "$@"\n')
    wrapper.chmod(0o700)
    run('new-session', '-d', '-s', 'proof')
    try:
        run('set-option', '-g', 'remain-on-exit', 'on')
        old = run('new-window', '-d', '-P', '-F', '#{window_id}', '-t', 'proof').stdout.strip()
        pane = run('split-window', '-d', '-P', '-F', '#{pane_id}', '-t', old).stdout.strip()
        live = run('list-panes', '-t', old, '-F', '#{pane_id}').stdout.split()
        live.remove(pane)
        socket_path = run('display-message', '-p', '-t', pane, '#{socket_path}').stdout.strip()
        env = {**os.environ, 'PATH': str(bindir) + ':' + os.environ['PATH'],
               'TMUX': socket_path + ',0,0', 'TMUX_PANE': pane}
        worker_path = Path(__file__).resolve().parents[1] / 'proxy-launcher-v2/proxy_worker.py'
        spec = importlib.util.spec_from_file_location('race_proxy_worker', worker_path)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        original_run = subprocess.run
        def move_after_lookup(args, *a, **kw):
            result = original_run(args, *a, **kw)
            if args[:3] == ['tmux', 'display-message', '-p']:
                run('break-pane', '-d', '-s', pane)
            return result
        with monkeypatch.context() as patch:
            patch.setattr(worker.subprocess, 'run', move_after_lookup)
            worker.close_dead_window_on_exit(env)
        run('send-keys', '-t', pane, 'exit', 'Enter')
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if run('display-message', '-p', '-t', pane, '#{pane_dead}').stdout.strip() == '1':
                break
            time.sleep(.05)
        else:
            pytest.fail('worker pane did not exit')
        time.sleep(.3)  # let the pane-died hook finish on tmux's command queue
        assert live[0] in run('list-panes', '-t', old, '-F', '#{pane_id}').stdout.split()
        assert run('display-message', '-p', '-t', live[0], '#{pane_dead}').stdout.strip() == '0'
    finally:
        run('kill-server')

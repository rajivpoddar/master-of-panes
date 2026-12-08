"""Linux twin of the Mac-only launcher paths (Sutradhar pre-flip, Rajiv C0ALZJHGE49 ts 1796711993.159859).

Covers the bwrap write fence, the fail-closed /proc/meminfo gate (launcher and queue drain), the env-configurable worktree root and
Spark dashboard URL. Mac behaviour (sandbox-exec argv, memory_pressure path, default worktree root) must not change.

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_linux_port.py -q
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import proxy_launcher as pl
import proxy_worker as pw

MEMINFO = 'MemTotal:       16000000 kB\nMemAvailable:    {avail} kB\nSwapTotal:       2097152 kB\nSwapFree:        {swapfree} kB\n'


@pytest.mark.parametrize('role', ['sutra-main-repair', 'mop-main-repair'])
def test_control_plane_repair_launches_in_pm_checkout_without_override(role):
    assert pl.Request(role, 'auto', 1, '', {}).pm_role


def load_drain():
    spec = importlib.util.spec_from_file_location('drain_linux_port', HERE / 'proxy-queue-drain.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def profile(tmp_path, roots):
    p = tmp_path / 'sandbox.sb'
    p.write_text('\n'.join(['(version 1)', '(allow default)', '(deny file-write*)', '(allow file-write-data (literal "/dev/null"))'] +
                           [f'(allow file-write* (subpath {json.dumps(r)}))' for r in roots]))
    return p


# ---- bwrap fence ------------------------------------------------------------------------------------------------------------------

def test_bwrap_prefix_binds_only_existing_roots_read_only_elsewhere(tmp_path):
    w = tmp_path / 'w'
    w.mkdir()
    argv = pw.bwrap_prefix(profile(tmp_path, [str(w), str(tmp_path / 'absent')]), '/bin/claude')
    assert argv[:7] == [pw.BWRAP, '--ro-bind', '/', '/', '--dev', '/dev', '--proc']
    assert ['--bind', str(w), str(w)] == argv[argv.index('--bind'):argv.index('--bind') + 3]
    assert str(tmp_path / 'absent') not in argv and argv.count('--bind') == 1
    assert argv[-4:] == ['--', '/usr/bin/env', 'TMPDIR=/tmp', '/bin/claude']


@pytest.mark.parametrize('roots', [[], ['/']])
def test_bwrap_prefix_refuses_unbounded_fence(tmp_path, roots):
    with pytest.raises(ValueError, match='unbounded_write_fence'):
        pw.bwrap_prefix(profile(tmp_path, roots), '/bin/claude')


@pytest.mark.skipif(not sys.platform.startswith('linux') or not os.access(pw.BWRAP, os.X_OK), reason='needs Linux bubblewrap')
def test_bwrap_fence_really_allows_only_the_declared_root(tmp_path):
    w, other = tmp_path / 'w', tmp_path / 'other'
    w.mkdir(); other.mkdir()
    argv = pw.bwrap_prefix(profile(tmp_path, [str(w)]), '/bin/sh')
    ok = subprocess.run([*argv, '-c', f'touch {w}/in'], capture_output=True)
    no = subprocess.run([*argv, '-c', f'touch {other}/out'], capture_output=True)
    assert ok.returncode == 0 and (w / 'in').exists()
    assert no.returncode != 0 and not (other / 'out').exists()


def worker_prefix(monkeypatch, tmp_path, *, sandbox, bwrap, linux, probe=lambda: None):
    real = os.access
    monkeypatch.setattr(pw.os, 'access', lambda p, m: sandbox if p == '/usr/bin/sandbox-exec' else bwrap if p == pw.BWRAP else real(p, m))
    monkeypatch.setattr(pw.sys, 'platform', 'linux' if linux else 'darwin')
    monkeypatch.setattr(pw, 'settings', lambda job, env, brief, log: (tmp_path / 's.json', profile(tmp_path, [str(tmp_path)]), []))
    monkeypatch.setattr(pw.shutil, 'which', lambda *a, **k: sys.executable)
    monkeypatch.setattr(pw, 'check_bwrap_userns', probe)
    agent = tmp_path / 'agent.md'
    agent.write_text('body')
    job = {'agent_doc': str(agent), 'name': 'n', 'type': 'claude', 'model': 'm', 'model_arg': 'm', 'max_turns': 1, 'pm_role': False}
    return pw.worker_cmd(job, {'PATH': ''}, tmp_path / 'b', None)


def test_mac_keeps_sandbox_exec_argv_even_when_bwrap_exists(monkeypatch, tmp_path):
    args = worker_prefix(monkeypatch, tmp_path, sandbox=True, bwrap=True, linux=False)
    assert args[:5] == ['/usr/bin/sandbox-exec', '-f', str(tmp_path / 'sandbox.sb'), '/usr/bin/env', 'TMPDIR=/private/tmp']


def test_linux_uses_bwrap_and_refuses_when_neither_fence_exists(monkeypatch, tmp_path):
    assert worker_prefix(monkeypatch, tmp_path, sandbox=False, bwrap=True, linux=True)[0] == pw.BWRAP
    with pytest.raises(ValueError, match='native_write_fence_unavailable'):
        worker_prefix(monkeypatch, tmp_path, sandbox=False, bwrap=False, linux=True)
    with pytest.raises(ValueError, match='native_write_fence_unavailable'):
        worker_prefix(monkeypatch, tmp_path, sandbox=False, bwrap=True, linux=False)


def test_linux_worker_refuses_when_userns_probe_fails(monkeypatch, tmp_path):
    def denied():
        raise ValueError('native_write_fence_userns_unavailable')
    with pytest.raises(ValueError, match='native_write_fence_userns_unavailable'):
        worker_prefix(monkeypatch, tmp_path, sandbox=False, bwrap=True, linux=True, probe=denied)


def test_bwrap_userns_probe_fails_closed_on_denial_and_timeout(monkeypatch):
    from types import SimpleNamespace
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(pw.subprocess, 'run', run)
    pw.check_bwrap_userns()
    assert calls == [[pw.BWRAP, '--ro-bind', '/', '/', '--', '/bin/true']]
    monkeypatch.setattr(pw.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1))
    with pytest.raises(ValueError, match='native_write_fence_userns_unavailable'):
        pw.check_bwrap_userns()
    def timeout(*a, **kw):
        raise subprocess.TimeoutExpired('bwrap', 5)
    monkeypatch.setattr(pw.subprocess, 'run', timeout)
    with pytest.raises(ValueError, match='native_write_fence_userns_unavailable'):
        pw.check_bwrap_userns()


# ---- /proc/meminfo gate (fail closed) ---------------------------------------------------------------------------------------------

def meminfo(tmp_path, avail, swapfree=2097152):
    p = tmp_path / 'meminfo'
    p.write_text(MEMINFO.format(avail=avail, swapfree=swapfree))
    return p


def test_linux_meminfo_parses_available_share_and_swap_mb(tmp_path):
    assert pl.linux_meminfo(meminfo(tmp_path, 8000000, 2097152 - 2048)) == (50, 2.0)
    assert pl.linux_meminfo(tmp_path / 'missing') is None
    (tmp_path / 'bad').write_text('MemTotal: 1 kB\n')
    assert pl.linux_meminfo(tmp_path / 'bad') is None


def test_launcher_gate_on_linux_thresholds_and_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(pl.sys, 'platform', 'linux')
    got = [(50, 0.0)]
    monkeypatch.setattr(pl, 'linux_meminfo', lambda: got[0])
    assert pl.host_memory({})[0] is True
    got[0] = (19, 0.0)
    assert pl.host_memory({})[0] is False
    got[0] = (50, 2048.0)
    assert pl.host_memory({})[0] is False
    got[0] = None
    ok, why = pl.host_memory({})
    assert ok is False and 'fail closed' in why


def test_launcher_gate_on_mac_still_fails_open_on_unreadable_probe(monkeypatch):
    monkeypatch.setattr(pl.sys, 'platform', 'darwin')
    monkeypatch.setattr(pl, 'capture', lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert pl.host_memory({})[0] is True


def test_drain_probe_and_gate_on_linux(monkeypatch, tmp_path):
    d = load_drain()
    monkeypatch.setattr(d.sys, 'platform', 'linux')
    real_open = open
    path = [meminfo(tmp_path, 8000000)]
    monkeypatch.setattr('builtins.open', lambda f, *a, **k: real_open(path[0] if f == '/proc/meminfo' else f, *a, **k))
    assert d.memory_probe() == (50, 0.0) and d.memory_gate({})[0] is True
    path[0] = meminfo(tmp_path, 1000000)
    assert d.memory_gate({})[0] is False
    path[0] = tmp_path / 'missing'
    assert d.memory_probe() == (None, None)
    ok, why = d.memory_gate({})
    assert ok is False and 'fail closed' in why


def test_drain_gate_on_mac_still_does_not_hold_on_unreadable_probe(monkeypatch):
    d = load_drain()
    monkeypatch.setattr(d.sys, 'platform', 'darwin')
    assert d.memory_gate({}, probe=lambda: (None, None))[0] is True


# ---- env-configurable roots and URLs --------------------------------------------------------------------------------------------

def run_py(code, **env):
    e = {k: v for k, v in os.environ.items() if k not in ('PROXY_AGENT_WORKTREES', 'SPARK_DASHBOARD_WS')}
    e.update(env)
    return subprocess.run([sys.executable, '-I', '-c', f'import sys; sys.path.insert(0, {str(HERE)!r})\n{code}'], capture_output=True,
                          text=True, env=e, check=True).stdout.strip()


def test_worktree_root_default_is_the_mac_path_and_env_overrides():
    assert run_py('import proxy_launcher as p; print(p.WORKTREES)') == '/private/tmp/proxy-worktrees'
    assert run_py('import proxy_launcher as p; print(p.WORKTREES)', PROXY_AGENT_WORKTREES='/srv/heydonna/worktrees') == '/srv/heydonna/worktrees'


def test_settings_fence_gains_the_worktree_root_only_when_env_is_set():
    code = ('import json, os, proxy_launcher as p, proxy_settings as s, tempfile\n'
            'from pathlib import Path\n'
            't = Path(tempfile.mkdtemp()); ag = t / "a.md"; ag.write_text("x")\n'
            'job = {"dir": str(t), "model": "x", "name": "n", "type": "claude", "pm_role": False, "agent_doc": str(ag), '
            '"original_brief": str(ag), "cwd": str(t)}\n'
            's.shared_hooks = lambda: []\n'
            'path, prof, _ = s.settings(job, {"PROXY_AGENT_SKILL_ALLOWLIST": "0"}, "b", None)\n'
            'print(json.dumps(json.loads(path.read_text())["sandbox"]["filesystem"]["allowWrite"]))')
    assert '/srv/heydonna/worktrees' not in run_py(code)
    assert '/srv/heydonna/worktrees' in run_py(code, PROXY_AGENT_WORKTREES='/srv/heydonna/worktrees')


def test_spark_dashboard_default_and_env_override():
    code = 'import proxy_launcher as p; print(p.SPARK_DASHBOARD_WS)'
    assert run_py('import sys; sys.platform = "darwin"; ' + code) == 'ws://192.168.68.114:3000/ws'
    assert run_py('import sys; sys.platform = "linux"; ' + code) == ''
    assert run_py('import sys; sys.platform = "linux"; ' + code, SPARK_DASHBOARD_WS='ws://127.0.0.1:18123/ws') == 'ws://127.0.0.1:18123/ws'


def test_linux_unset_dashboard_reports_unavailable_not_idle(monkeypatch, tmp_path):
    monkeypatch.setattr(pl.sys, 'platform', 'linux')
    monkeypatch.setattr(pl, 'SPARK_DASHBOARD_WS', '')
    monkeypatch.setattr(pl, 'spark_dashboard', lambda *_a, **_kw: pytest.fail('unset dashboard must not be contacted'))
    env = {'PROXY_SPARK_THROUGHPUT_CACHE': str(tmp_path / 'missing'), 'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)}
    assert pl.spark_throughput(env, now=1000)(0) == (False, 'spark_throughput_unavailable dashboard_endpoint_unset')
    Path(env['PROXY_SPARK_THROUGHPUT_CACHE']).write_text(json.dumps(
        {'observed_at': 999, 'active_requests': 0, 'queued_requests': 0, 'warming_up': False}))
    assert pl.spark_throughput(env, now=1000)(0) == (True, 'spark_idle')


def test_spark_dashboard_url_uses_environment_and_explicit_override(monkeypatch):
    monkeypatch.setattr(pl, 'SPARK_DASHBOARD_WS', '')
    assert pl.spark_dashboard_url({}) == ''
    assert pl.spark_dashboard_url({'SPARK_DASHBOARD_WS': 'ws://localhost:3456/ws'}) == 'ws://localhost:3456/ws'
    assert pl.spark_dashboard_url({'SPARK_DASHBOARD_WS': 'ws://localhost:3456/ws', 'PROXY_SPARK_DASHBOARD_WS': ''}) == ''
    assert pl.spark_dashboard_url({'PROXY_SPARK_DASHBOARD_WS': 'ws://localhost:4567/ws'}) == 'ws://localhost:4567/ws'


def test_linux_inkling_worker_uses_tunnel_and_respects_override(monkeypatch):
    monkeypatch.setattr(pw.sys, 'platform', 'linux')
    monkeypatch.delenv('INKLING_BASE_URL', raising=False)
    job = {'env': {}, 'model': pl.INK, 'type': 'hd-builder', 'name': 'l', 'token': 't', 'nested': {}, 'cwd': ''}
    assert pw.by_env(job)['ANTHROPIC_BASE_URL'] == 'http://127.0.0.1:18122'
    job['env']['INKLING_BASE_URL'] = 'http://localhost:9999'
    assert pw.by_env(job)['ANTHROPIC_BASE_URL'] == 'http://localhost:9999'


def test_linux_spark_probes_use_tunnel_and_respect_overrides(monkeypatch):
    import io
    import harness_guard as hg
    monkeypatch.setattr(pl.sys, 'platform', 'linux')
    urls = []
    def open_url(url, timeout):
        urls.append(url)
        return io.BytesIO(b'{"data":[{"id":"inkling-2-mini"}]}')
    monkeypatch.setattr(pl.urllib.request, 'urlopen', open_url)
    assert pl.spark_health({})(pl.INK)
    assert urls.pop() == 'http://127.0.0.1:18122/v1/models'
    assert pl.spark_health({'INKLING_HEALTH_URL': 'http://localhost:9999/v1/models'})(pl.INK)
    assert urls.pop() == 'http://localhost:9999/v1/models'
    monkeypatch.setattr(hg, 'served_models', lambda url: urls.append(url) or {'custom-local'})
    assert hg.nudge_model('custom-local', {})
    assert urls == ['http://127.0.0.1:18122/v1/models']

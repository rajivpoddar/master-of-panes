"""Focused regressions for the Linux hourly proxy input."""
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'shared-assets/claude/scripts'


def load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location('asset', SCRIPTS / name)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LinuxProxyCountTest(unittest.TestCase):
    def test_windows_pids_and_recent_results_in_hourly_render(self):
        m = load('pm/heartbeat/heartbeat-compose.py')
        now = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def manifest(name, **fields):
                lane = root / name
                lane.mkdir()
                data = {'name': name, 'launcher_v2': '/launcher-v2', 'model': 'gpt-test',
                        'started_at': '2026-12-09T22:00:00Z', 'type': 'hd-builder', **fields}
                (lane / 'manifest.json').write_text(json.dumps(data))

            # Bound panes de-duplicate; an unbound V2 window still has its launcher label.
            tmux = ('0\tpx-window\t0\t101\tproxy-window\n0\tpx-window\t0\t102\tproxy-window\n'
                    '0\tpx-unbound\t0\t103\t\n0\tpx-dead\t1\t104\tproxy-dead\n'
                    '0\tpx-lx2-old\t0\t105\tproxy-lx2-old\n')
            manifest('proxy-window', issue='321')
            manifest('proxy-unbound')
            manifest('proxy-pid', pid=201, model='agy/test')
            manifest('proxy-dead', pid=202)
            manifest('proxy-reused', pid=203)
            manifest('proxy-lx2-old', launcher_v2=None, pid=205)
            manifest('proxy-expired', pid=206, finished_at='2026-12-09T22:59:59Z', rc='0')
            manifest('proxy-ended', pid=207, finished_at='2026-12-09T23:00:00Z', rc='0')
            result_file = root / 'result.md'
            result_file.write_text('Private output must not become report content.\nRESULT completed\n')
            result_time = now.timestamp() - 1800
            os.utime(result_file, (result_time, result_time))
            manifest('proxy-result', pid=208, out=str(result_file))

            def kill(pid, signal):
                self.assertEqual(signal, 0)
                if pid == 202:
                    raise ProcessLookupError

            original_read = Path.read_bytes

            def proc_bytes(path):
                if path == Path('/proc/201/cmdline'):
                    return b'/bin/claude\0-p\0--name\0proxy-pid\0'
                if path == Path('/proc/203/cmdline'):
                    return b'/bin/claude\0-p\0--name\0proxy-other\0'
                return original_read(path)

            with patch.object(m.sys, 'platform', 'linux'), patch.dict(m.os.environ, {'PROXY_AGENT_RUN_STATE_DIR': temp}), \
                    patch.object(m, 'PM_OPS_DB', root / 'missing.db'), \
                    patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout=tmux)), \
                    patch.object(m.os, 'kill', side_effect=kill) as signal, patch.object(Path, 'read_bytes', proc_bytes):
                doc = m.read_proxies(now)
            self.assertIn('rows', doc)
            self.assertEqual({row['name'] for row in doc['rows']}, {'proxy-window', 'proxy-unbound', 'proxy-pid'})
            self.assertEqual({row['name'] for row in doc['completions']}, {'proxy-ended', 'proxy-result'})
            self.assertEqual({item.args for item in signal.call_args_list}, {(201, 0), (202, 0), (203, 0)})
            report = m.compose('1h', now, None, {}, [], proxies=doc)
            self.assertIn('*Proxies:* 3 live (agy/test: 1, gpt-test: 2) · 2 ended in last hour', report)
            self.assertIn('2h00m', report)
            self.assertNotIn('Private output', report)
            self.assertNotIn('liveness ?', report)

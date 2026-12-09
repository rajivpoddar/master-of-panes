#!/usr/bin/env python3
"""Focused host-safe tests of the candidate RTB orphan probe and runner wiring."""
import contextlib
import io
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / 'shared-assets/claude/scripts'

class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.cg = self.root / 'cgroup'
        self.proc = self.root / 'proc'
        self.jobs = self.root / 'jobs'
        self.scope = self.cg / 'rtb.slice/rtb-g42-test.scope'
        self.scope.mkdir(parents=True)
        self.jobs.mkdir()
        (self.cg / 'cgroup.controllers').write_text('cpu')
        (self.scope / 'cgroup.procs').write_text('10')
        (self.proc / '10').mkdir(parents=True)
        (self.proc / 'uptime').write_text('10000 0')
        (self.proc / '10/comm').write_text('next-server')
        (self.proc / '10/cmdline').write_bytes(b'next-server (v15)\0')
        self.stat(1)
        (self.jobs / 'a.json').write_text(json.dumps(dict(pid=9, gen='42')))
        self.gen = self.root / 'gen'
        self.gen.write_text('42')
        s = (SCRIPTS / 'remote-test-box.sh').read_text()
        self.code = s.split("cat <<'JOBBUSYEOF'", 1)[1].split('\nJOBBUSYEOF', 1)[0]
        self.code = self.code.replace("'/sys/fs/cgroup'", repr(str(self.cg))).replace("'/proc/' + x", repr(str(self.proc) + '/') + ' + x').replace("'/proc/uptime'", repr(str(self.proc / 'uptime'))).replace("'/var/lib/rtb/gen'", repr(str(self.gen))).replace("'/var/lib/rtb/jobs'", repr(str(self.jobs))).replace("'/proc', pid", repr(str(self.proc)) + ', pid')

    def stat(self, cpu):
        fields = ['S'] + ['0'] * 19
        fields[11] = str(cpu)
        fields[12] = '0'
        fields[19] = '100'
        (self.proc / '10/stat').write_text('10 (next-server) ' + ' '.join(fields))

    def probe(self, during=lambda _: None):
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['probe', '42']), mock.patch('time.sleep', side_effect=during), contextlib.redirect_stdout(out):
            exec(compile(self.code, 'job_busy_script', 'exec'), {})
        return out.getvalue()

    def test_proven_idle_next_orphan_remains_busy_with_annotation(self):
        self.assertIn('orphan_dev_server', self.probe())

    def test_live_registered_pid_not_orphan(self):
        (self.proc / '9').mkdir()
        self.assertNotIn('orphan_dev_server', self.probe())

    def test_active_cpu_not_orphan(self):
        self.assertNotIn('orphan_dev_server', self.probe(lambda _: self.stat(2)))

    def test_other_process_and_missing_record_not_orphan(self):
        (self.proc / '10/cmdline').write_bytes(b'node\0worker.js\0')
        self.assertNotIn('orphan_dev_server', self.probe())
        (self.jobs / 'a.json').write_text('{}')
        self.assertNotIn('orphan_dev_server', self.probe())

class FormatterSeamTests(unittest.TestCase):
    def test_real_job_busy_formatter_reaches_watchdog_with_matching_generation_only(self):
        shell = (SCRIPTS / 'remote-test-box.sh').read_text()
        case = shell.split('  job-busy) [ "$#" = 2 ]', 1)[1].split('    case "$jb_out" in\n', 1)[1].split('\n    esac;;', 1)[0]
        spec = importlib.util.spec_from_file_location('watch', SCRIPTS / 'rtb-pool-watch.py')
        watch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watch)
        raw = 'BUSY 1 box_gen=42 scopes=1 comms=next-server oldest_s=99 orphan_dev_server'
        for actual_gen, expected in [('42', 'ORPHAN_DEV_SERVER'), ('43', 'BUSY')]:
            with self.subTest(actual_gen=actual_gen):
                result = subprocess.run(['bash', '-c', 'jb_out=$1; set -- box "$2"; case "$jb_out" in\n' + case + '\nesac',
                                         'formatter', raw.replace('box_gen=42', 'box_gen=' + actual_gen), '42'],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                with mock.patch.object(watch.subprocess, 'run', return_value=result):
                    self.assertEqual(watch.box_probe('box', 42), expected)


class RunnerTests(unittest.TestCase):
    def test_exit_cleanup_stops_preflight_group(self):
        s = (SCRIPTS / 'remote-qa-spec-runtime.sh').read_text()
        func = s[s.index('stop_preflight_group() {'):s.index('\ncleanup() {')]
        command = func + '\npreflight_pgid=12345; kill() { printf "%s\\n" "$*"; }; stop_preflight_group; printf "remaining=%s\\n" "$preflight_pgid"'
        r = subprocess.run(['bash', '-c', command], capture_output=True, text=True, check=True)
        self.assertIn('-TERM -- -12345', r.stdout)
        self.assertIn('remaining=', r.stdout)
        self.assertIn('  stop_preflight_group', s[s.index('cleanup() {'):s.index('trap cleanup EXIT')])
        self.assertIn('setsid env -u CONVEX_DEPLOY_KEY', s)

if __name__ == '__main__':
    unittest.main()

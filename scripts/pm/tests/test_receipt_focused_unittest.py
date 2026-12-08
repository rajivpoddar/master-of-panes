"""Focused host-safe checks for the box receipt contract; run with python3 -m unittest."""
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PM = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = PM / 'shared-assets/claude/scripts'
sys.path.insert(0, str(PM / 'proxy-launcher-v2'))
import proxy_worker


class ReceiptTest(unittest.TestCase):
    def test_v2_worker_renders_receipt_launch_and_rewait_contract(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            brief = root / 'brief'
            brief.write_text('bounded test brief')
            job = dict(dir=d, brief=str(brief), name='test-lane', type='test', review_receipt='')
            with mock.patch.object(proxy_worker.subprocess, 'run'):
                with (root / 'log').open('w') as log:
                    prompt = proxy_worker.make_prompt(job, {}, brief, log).read_text()
            for required in ('export RTB_WAIT_RUN_ID="$RUN_ID" RTB_WAIT_RECEIPT=',
                             '"$RUN_DIR/$RUN_ID.pid"', '--pid "$(< "$RUN_DIR/$RUN_ID.pid")"',
                             '--start-time "$(< "$RUN_DIR/$RUN_ID.start")"',
                             'may re-wait on the same receipt and PID'):
                self.assertIn(required, prompt)
            stub = root / 'rtb'
            stub.write_text('#!/bin/bash\nprintf "%s %s\\n" "$RTB_WAIT_RUN_ID" "$RTB_WAIT_RECEIPT" >> "$CAPTURE"\ncase "$1" in up) echo BOX=demo;; run) sleep 1;; esac\n')
            stub.chmod(0o755)
            snippet = prompt.split('then launch: ', 1)[1].split('. Wait with ', 1)[0]
            remote = f'bash {shlex.quote(str(SCRIPTS / "remote-box-run.sh"))} --owner test -- true'
            snippet = snippet.replace('<remote command>', remote)
            env = dict(os.environ, RUN_ID='v2-run', RUN_DIR=d, REMOTE_TEST_BOX=str(stub),
                       REMOTE_BOX_RUN_POLL_S='0.01', CAPTURE=str(root / 'capture'))
            subprocess.run(['bash', '-c', 'export RTB_WAIT_RUN_ID="$RUN_ID" RTB_WAIT_RECEIPT="$RUN_DIR/$RUN_ID.receipt"; ' + snippet],
                           env=env, check=True, timeout=5)
            pid = (root / 'v2-run.pid').read_text().strip()
            wait = [sys.executable, '-I', str(SCRIPTS / 'wait-terminal.py'), 'v2-run', str(root / 'v2-run.receipt'),
                    '--poll', '0.02', '--pid', pid, '--start-time', (root / 'v2-run.start').read_text().strip(), '--deadline']
            first = subprocess.run(wait + ['0.1'], capture_output=True, text=True, timeout=5)
            self.assertEqual(first.returncode, 124)
            self.assertIn('receipt_state=pending', first.stderr)
            second = subprocess.run(wait + ['4'], capture_output=True, text=True, timeout=5)
            self.assertEqual((second.returncode, second.stdout), (0, 'TERMINAL run_id=v2-run rc=0\n'))
            self.assertTrue(all(line == f'v2-run {root}/v2-run.receipt' for line in (root / 'capture').read_text().splitlines()))

    def test_wrapper_exports_progress_variables_to_launched_process(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            stub = d / 'rtb'
            capture = d / 'env'
            stub.write_text('#!/bin/bash\nprintf "%s %s\\n" "$RTB_WAIT_RUN_ID" "$RTB_WAIT_RECEIPT" >> "$CAPTURE"\ncase "$1" in up) echo BOX=demo;; esac\n')
            stub.chmod(0o755)
            env = dict(os.environ, REMOTE_TEST_BOX=str(stub), REMOTE_BOX_RUN_POLL_S='0.01',
                       RTB_WAIT_RUN_ID='test-run', RTB_WAIT_RECEIPT=str(d / 'test-run.receipt'), CAPTURE=str(capture))
            subprocess.run(['bash', str(SCRIPTS / 'remote-box-run.sh'), '--owner', 'test', '--', 'true'], env=env, check=True, capture_output=True, timeout=10)
            lines = capture.read_text().splitlines()
            self.assertGreaterEqual(len(lines), 2)
            self.assertTrue(all(line == f'test-run {d}/test-run.receipt' for line in lines))

    def test_pid_start_time_mismatch_is_missing(self):
        with tempfile.TemporaryDirectory() as d:
            command = [sys.executable, '-I', str(SCRIPTS / 'wait-terminal.py'), 'reuse', str(pathlib.Path(d) / 'receipt'),
                       '--deadline', '0.05', '--pid', str(os.getpid()), '--start-time', 'different start time']
            result = subprocess.run(command, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 124)
            self.assertIn('receipt_state=missing', result.stderr)
            self.assertNotIn('receipt_state=pending', result.stderr)

    def test_v1_timeout_output_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as d:
            command = [sys.executable, '-I', str(SCRIPTS / 'wait-terminal.py'), 'v1', str(pathlib.Path(d) / 'receipt'), '--deadline', '0.05']
            result = subprocess.run(command, capture_output=True, timeout=5)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (124, b'',
                b'CLASSIFY run_id=v1 class=UNKNOWN reason=unbound age_last_log_growth_s=unknown\n'
                b'WAIT_DEADLINE run_id=v1 deadline_s=0.05 receipt_state=missing class=UNKNOWN\n'
                b'Report ONLY the run id and the receipt state to PM (no log text); do NOT resubmit the run.\n'))

    def test_live_deadline_pending_and_late_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            receipt = pathlib.Path(d) / 'test-run.receipt'
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])
            try:
                start = subprocess.check_output(['ps', '-p', str(process.pid), '-o', 'lstart='], text=True).strip()
                command = [sys.executable, '-I', str(SCRIPTS / 'wait-terminal.py'), 'test-run', str(receipt), '--deadline', '0.1', '--poll', '0.02', '--pid', str(process.pid), '--start-time', start]
                first = subprocess.run(command, capture_output=True, text=True, timeout=5)
                self.assertEqual(first.returncode, 124)
                self.assertIn('receipt_state=pending', first.stderr)
                self.assertIn('receipt_path=' + str(receipt), first.stderr)
                receipt.write_text('TERMINAL run_id=test-run rc=0\n')
                second = subprocess.run(command, capture_output=True, text=True, timeout=5)
                self.assertEqual(second.returncode, 0)
                self.assertEqual(second.stdout, 'TERMINAL run_id=test-run rc=0\n')
            finally:
                process.terminate()
                process.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()

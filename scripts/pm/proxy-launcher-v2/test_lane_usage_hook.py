"""Focused proof for the lane usage ledger hook in the worker: the helper is called at launch and at every exit path, with a scrubbed
env, and nothing the helper does (fail, hang, vanish) can change finish()'s rc, the receipt or the stop relay."""
import json
import os
import sys
from pathlib import Path

import pytest
import proxy_wt_reclaim
import proxy_worker as worker

LANE = 'proxy-build-99002'
REAL_HELPER = Path.home() / '.claude/scripts/proxy-lane-usage.py'
SECRET = 'ghp_do_not_leak_0123456789'


def make_lane(tmp_path, monkeypatch, usage_body, usage_path=None, stop_ok=True, **job_env):
    """A Lane whose stop relay and usage helper are stubs. usage_body is the helper's python source, None for a missing helper; usage_path
    names a real helper instead; stop_ok=False makes the stop relay unrunnable."""
    root = tmp_path / 'proxy-worktrees'
    root.mkdir()
    jobdir = tmp_path / 'job'
    jobdir.mkdir()
    stop = tmp_path / 'stop.sh'
    stop.write_text('#!/bin/bash\nexit 0\n')
    stop.chmod(0o700)
    usage = tmp_path / 'usage_stub.py'
    if usage_body is not None:
        usage.write_text(usage_body)
    names = {'proxy-agent-stop.sh': str(stop) if stop_ok else '/nonexistent/stop',
             'proxy-lane-usage.py': str(usage_path or (usage if usage_body is not None else tmp_path / 'absent.py'))}
    monkeypatch.setattr(worker, 'helper', lambda n: names.get(n, '/nonexistent/' + n))
    monkeypatch.setattr(worker, 'WORKTREES', root)
    monkeypatch.setattr(proxy_wt_reclaim, 'lane_live', lambda lane: '')
    job = {'name': LANE, 'type': 'claude', 'model': 'inkling-2-mini', 'token': 'tok1', 'dir': str(jobdir), 'cwd': str(root / LANE),
           'out': str(jobdir / 'out.md'), 'jsonl': str(jobdir / 'e.jsonl'), 'log': str(jobdir / 'log'), 'original_brief': str(jobdir / 'b'),
           'env': {'PROXY_QUEUE_DRAIN': '0', 'PROXY_AGENT_KEEP_LEASES': '1', 'PROXY_LANE_USAGE_LEDGER': str(tmp_path / 'calls.jsonl'), **job_env}}
    lane = worker.Lane(job, jobdir / 'job.json')
    lane.log.write_text('')
    return lane, jobdir


RECORDING = '''import json, os, sys
with open(os.environ["PROXY_LANE_USAGE_LEDGER"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ)}) + "\\n")
'''


def calls(tmp_path):
    path = tmp_path / 'calls.jsonl'
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_exit_calls_the_helper_with_job_rc_and_reason_and_a_scrubbed_env(tmp_path, monkeypatch):
    lane, jobdir = make_lane(tmp_path, monkeypatch, RECORDING, GH_TOKEN=SECRET, PROXY_PREDECESSOR='proxy-build-99001',
                             PROXY_AGENT_LAUNCH_HEAD='a' * 40)
    lane.env['ANTHROPIC_AUTH_TOKEN'] = SECRET
    lane.stop_reason = 'signal'
    assert lane.finish(143) == 143
    (call,) = calls(tmp_path)
    assert call['argv'] == ['record', '--event', 'exit', '--job', str(jobdir / 'job.json'), '--rc', '143', '--stop-reason', 'signal']
    assert {'PROXY_PREDECESSOR', 'PROXY_AGENT_LAUNCH_HEAD', 'PROXY_LANE_USAGE_LEDGER'} <= set(call['env'])
    assert not {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY'} & set(call['env'])
    assert json.loads((jobdir / 'receipt.json').read_text())['rc'] == 143


def test_launch_call_has_no_rc(tmp_path, monkeypatch):
    lane, jobdir = make_lane(tmp_path, monkeypatch, RECORDING)
    lane.record_usage('launch')
    (call,) = calls(tmp_path)
    assert call['argv'] == ['record', '--event', 'launch', '--job', str(jobdir / 'job.json')]


@pytest.mark.parametrize('body', [
    'import sys; sys.exit(1)',
    'raise RuntimeError("boom")',
    'import os, signal; os.kill(os.getpid(), signal.SIGKILL)',
    None,  # helper file missing
])
def test_a_failing_or_missing_helper_never_changes_rc_or_the_receipt(tmp_path, monkeypatch, body):
    lane, jobdir = make_lane(tmp_path, monkeypatch, body)
    assert lane.finish(7) == 7
    assert json.loads((jobdir / 'receipt.json').read_text())['rc'] == 7


def test_a_hanging_helper_is_cut_at_the_timeout_and_changes_nothing(tmp_path, monkeypatch):
    import time
    lane, jobdir = make_lane(tmp_path, monkeypatch, 'import time; time.sleep(30)', PROXY_LANE_USAGE_TIMEOUT_S='1')
    started = time.monotonic()
    assert lane.finish(0) == 0
    assert time.monotonic() - started < 8
    assert json.loads((jobdir / 'receipt.json').read_text())['rc'] == 0


def test_unknown_custody_still_records_and_still_returns_2(tmp_path, monkeypatch):
    lane, _ = make_lane(tmp_path, monkeypatch, RECORDING)
    lane.survivors = [(1, 'ssh')]
    assert lane.finish(0) == 2
    assert [c['argv'][:3] for c in calls(tmp_path)] == [['record', '--event', 'exit']]


def test_a_failed_stop_settlement_still_records_and_still_returns_2(tmp_path, monkeypatch):
    lane, jobdir = make_lane(tmp_path, monkeypatch, RECORDING, stop_ok=False)
    assert lane.finish(0) == 2  # the stop relay could not run: no receipt, rc 2, ledger still told
    assert [c['argv'][:3] for c in calls(tmp_path)] == [['record', '--event', 'exit']]
    assert not (jobdir / 'receipt.json').exists()


@pytest.mark.skipif(not REAL_HELPER.is_file(), reason='deployed helper not installed on this host')
def test_the_real_helper_writes_a_row_through_finish(tmp_path, monkeypatch):
    """End to end: finish() -> proxy-lane-usage.py -> ledger row with verdict, tokens, heads and predecessor from the lane's own files."""
    lane, jobdir = make_lane(tmp_path, monkeypatch, None, usage_path=REAL_HELPER, PROXY_AGENT_RUN_STATE_DIR=str(tmp_path / 'runs'),
                             PROXY_AGENT_LAUNCH_HEAD='b' * 40, PROXY_PREDECESSOR='proxy-build-99001')
    (jobdir / 'job.json').write_text(json.dumps(lane.job))
    block = {'lane': LANE, 'type': 'claude', 'issue': 99002, 'pr': None, 'head': 'c' * 40, 'verdict': 'DONE'}
    Path(lane.job['out']).write_text('RESULT_BEGIN\n' + json.dumps(block) + '\nRESULT_END\nDONE: ok\n')
    Path(lane.job['jsonl']).write_text(json.dumps({'type': 'result', 'session_id': 's', 'modelUsage': {'inkling-2-mini': {
        'inputTokens': 1000, 'outputTokens': 10, 'cacheReadInputTokens': 0, 'cacheCreationInputTokens': 0}}}) + '\n')
    assert lane.finish(0) == 0
    rows = [json.loads(line) for line in (tmp_path / 'calls.jsonl').read_text().splitlines()]
    (row,) = rows
    assert (row['event'], row['lane'], row['pool'], row['verdict'], row['rc']) == ('exit', LANE, 'spark', 'DONE', 0)
    assert row['tokens'] == {'input_tokens': 1000, 'output_tokens': 10, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}
    assert (row['started_from_head'], row['last_pushed_head'], row['predecessor']) == ('b' * 40, 'c' * 40, 'proxy-build-99001')
    assert row['pushed_new'] is True

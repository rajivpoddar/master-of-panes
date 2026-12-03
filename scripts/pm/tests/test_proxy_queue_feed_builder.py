"""Focused tests for ready-pool builder feeding and duplicate ownership."""
import importlib.util
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'proxy-launcher-v2' / 'proxy-queue-drain.py'
spec = importlib.util.spec_from_file_location('feed_builder_drain', SCRIPT)
drain = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drain)


def test_builder_feed_launch_and_brief(tmp_path):
    class Capacity:
        lanes = []
        total_live = 0

        def __init__(self, *args, **kwargs):
            pass

        def headroom(self, entry):
            return True, ''

        def took(self, entry):
            pass

    calls = []
    checks = []

    def selector(args, env, runner):
        checks.append(args)
        if args[0] == '--check':
            return {'status': 'ok'}, ''
        return {'ranked': [{'issue': 123, 'priority': 'P1', 'class': 'new_issue'}]}, ''

    def launcher(entry, env):
        calls.append(entry)
        return 'running', 'ok'

    with patch.object(drain, 'STATE_DIR', tmp_path), patch.object(drain, 'RUNS', tmp_path / 'runs'), \
         patch.object(drain, 'Capacity', Capacity), patch.object(drain, 'run_selector', selector), \
         patch.object(drain, 'memory_gate', return_value=(True, 'ok')), \
         patch.object(drain, 'lane_running', return_value=False), patch.object(drain, 'validate', return_value=None), \
         patch.object(drain, 'read_attempts', return_value={}), patch.object(drain, 'write_attempts'), \
         patch.object(drain, 'pre', return_value=SimpleNamespace(manifest_of=lambda name: {})):
        results = drain.drain_feed('hourly', env={}, ps_text='', launcher=launcher, pr_count=lambda: 0)
    assert checks[-1] == ['--check', '123']
    assert results[0]['state'] == 'launched'
    entry = calls[0]
    assert (entry['name'], entry['type']) == ('proxy-build-123', 'hd-builder')
    assert shlex.split(entry['cmd'])[-2:] == ['hd-builder', entry['brief']]
    brief = Path(entry['brief']).read_text()
    for text in ('MODE: IMPLEMENT', 'ISSUE: #123', 'docs/plans/issue-123-*.md', 'Parity Inventory',
                 'codex-plan-reviewer', 'codex-code-reviewer', 'Route A/B/C', 'codex-qa-reviewer',
                 '2 rounds', 'DRAFT PR (Closes #123)', 'hand off once', 'Do not post to Slack',
                 'Commit/push every 30 min', '/tmp worktree'):
        assert text in brief


def test_existing_builder_and_legacy_planner_suppress_duplicates(tmp_path):
    with patch.object(drain, 'RUNS', tmp_path), patch.object(drain, 'lane_running', return_value=False):
        assert drain.feed_owner(123, 'proxy-build-123', [('proxy-build-123', None)], set(), 100) == 'live_lane:proxy-build-123'
        assert drain.feed_owner(123, 'proxy-build-123', [], {123}, 100) == 'queued_row_for_issue'
        path = tmp_path / 'proxy-plan-123'
        path.mkdir()
        (path / 'active').touch()
        assert drain.feed_owner(123, 'proxy-build-123', [], set(), 100) == 'live_lane:proxy-plan-123'


def test_legacy_parked_attempt_still_blocks_feed(tmp_path):
    class Capacity:
        lanes = []
        total_live = 0

        def __init__(self, *args, **kwargs):
            pass

        def headroom(self, entry):
            return True, ''

    selector = lambda args, env, runner: ({'ranked': [{'issue': 123, 'priority': 'P1', 'class': 'new_issue'}]}, '')
    with patch.object(drain, 'RUNS', tmp_path), patch.object(drain, 'Capacity', Capacity), \
         patch.object(drain, 'run_selector', selector), patch.object(drain, 'memory_gate', return_value=(True, 'ok')), \
         patch.object(drain, 'lane_running', return_value=False), patch.object(drain, 'validate', return_value=None), \
         patch.object(drain, 'read_attempts', return_value={'feed:proxy-plan-123': {'needs_pm': True}}), \
         patch.object(drain, 'pre', return_value=SimpleNamespace(manifest_of=lambda name: {})):
        results = drain.drain_feed('hourly', env={}, ps_text='', pr_count=lambda: 0)
    assert results[0]['state'] == 'parked'

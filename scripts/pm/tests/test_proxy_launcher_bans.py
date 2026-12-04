"""Focused tests for issue-scoped auto routing bans."""
import importlib.util
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'proxy-launcher-v2'))
import proxy_bans
from proxy_pools import FABLE, INK, SOL, TERRA, Request, candidates, pool_of


@pytest.fixture
def sources(tmp_path):
    drive = tmp_path / 'Downloads/projects/heydonna-app/.claude/drives/save-v2/DRIVE.md'
    drive.parent.mkdir(parents=True)
    drive.write_text('# Drive\n## Slices\n| Slice | Issue |\n| A | #123 |\n## Status\n#456\n')
    handoffs = tmp_path / '.claude/state/handoffs'
    handoffs.mkdir(parents=True)
    return {'HOME': str(tmp_path)}, handoffs


def request(brief, env, model='auto'):
    issue, source = proxy_bans.restrictions(brief, env) if model == 'auto' else (None, '')
    return Request('hd-builder', model, 1, brief, env, False, issue, source)


def test_handoff_ban_and_reset(sources):
    env, handoffs = sources
    handoff = handoffs / 'issue-456.md'
    handoff.write_text("## DON'T\n- Inkling banned\n")
    req = request('ISSUE: #456\n', env)
    assert (req.ban_issue, req.ban_source) == (456, 'handoff')
    assert all(pool_of(m) != 'spark' for m in candidates(req))
    handoff.write_text("## DON'T\n- ftB ban — RESET\n")
    assert INK in candidates(request('ISSUE: #456\n', env))
    handoff.write_text("## DON'T\n- ftB ban\n")
    assert request('ISSUE: #456\n', env).ban_source == 'handoff'


def test_save_issue_and_workstream(sources):
    env, _ = sources
    for brief in ('ISSUE: #123\n', 'WORKSTREAM: save-v2\n'):
        req = request(brief, env)
        assert req.ban_source == 'save-v2'
        # A save-v2 builder is Tier 2: Inkling first (Rajiv ts 1796379047.500769), then Claude/Ultra/Codex only, Sol still reachable.
        assert req.tier == 2
        assert candidates(req)[0] == INK
        assert all(pool_of(m) in {'spark', 'claude', 'ultra', 'codex'} for m in candidates(req))
        assert SOL in candidates(req)


def test_pr_without_issue_does_not_call_gh(sources, monkeypatch, capsys):
    import subprocess
    import proxy_launcher as launcher
    env, _ = sources
    def fail(*args, **kwargs):
        raise AssertionError('admission must not invoke gh')
    monkeypatch.setattr(subprocess, 'run', fail)
    brief = Path(env['HOME']) / 'brief.md'
    brief.write_text('PR: #789\n')
    args = launcher.parse(['hd-builder', str(brief)], env)
    req = launcher.hydrate(args, env)
    assert (req.ban_issue, req.ban_source) == (None, '')
    assert 'issue unknown' in capsys.readouterr().err


def test_exact_pin_overrides_both_bans(sources):
    env, handoffs = sources
    (handoffs / 'issue-456.md').write_text("## DON'T\n- Inkling banned\n")
    for brief in ('ISSUE: #456\n', 'ISSUE: #123\n', 'WORKSTREAM: save-v2\n'):
        assert candidates(request(brief, env, INK)) == (INK,)


def test_launcher_and_queue_apply_same_ban(sources, tmp_path, capsys):
    import proxy_launcher as launcher
    env, handoffs = sources
    (handoffs / 'issue-456.md').write_text("## DON'T\n- Inkling banned\n")
    brief = tmp_path / 'brief.md'
    brief.write_text('ISSUE: #456\n')
    args = launcher.parse(['hd-builder', str(brief)], env)
    launch_req = launcher.hydrate(args, env)
    assert 'BAN_SKIP_SPARK issue=456 source=handoff' in capsys.readouterr().err
    path = Path(launcher.__file__).parent / 'proxy-queue-drain.py'
    spec = importlib.util.spec_from_file_location('ban_test_drain', path)
    drain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drain)
    queued = drain.v2_request({'brief': str(brief), 'cwd': str(tmp_path), 'type': 'hd-builder'}, env, [])
    assert candidates(launch_req) == candidates(queued)
    assert all(pool_of(m) != 'spark' for m in candidates(queued))
    brief.write_text('PR: #789\n')
    queued = drain.v2_request({'brief': str(brief), 'cwd': str(tmp_path), 'type': 'hd-builder', 'issue': 456}, env, [])
    assert (queued.ban_issue, queued.ban_source) == (456, 'handoff')
    queued = drain.v2_request({'brief': str(brief), 'cwd': str(tmp_path), 'type': 'hd-builder'}, env, [])
    assert (queued.ban_issue, queued.ban_source) == (None, '')
    assert 'issue unknown' in capsys.readouterr().err


def test_missing_drive_does_not_refuse(sources):
    env, _ = sources
    missing = {'HOME': str(Path(env['HOME']) / 'missing')}
    assert proxy_bans.restrictions('ISSUE: #42', missing) == (None, '')


def test_drive_prose_issue_does_not_match(sources):
    env, _ = sources
    assert proxy_bans.restrictions('ISSUE: #456', env) == (None, '')
    assert proxy_bans.restrictions('ISSUE: #123', env) == (123, 'save-v2')


def test_top_tier_save_v2_keeps_codex(sources):
    env, _ = sources
    req = Request('hd-planner', 'auto', 1, 'WORKSTREAM: save-v2', env, ban_source='save-v2')
    assert candidates(req)[0] == INK
    assert FABLE in candidates(req)
    assert SOL in candidates(req)
    assert all(pool_of(m) in {'spark', 'claude', 'ultra', 'codex'} for m in candidates(req))

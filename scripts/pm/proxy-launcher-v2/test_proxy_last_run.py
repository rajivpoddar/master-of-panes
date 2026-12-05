import importlib.util
import os
from pathlib import Path
import subprocess

import proxy_last_run as last
import proxy_worker as worker


def test_abnormal_footer_replaces_only_system_block_and_preserves_dont(tmp_path):
    brief = tmp_path / 'brief'
    brief.write_text('ISSUE: #12345\n')
    env = {'PROXY_HANDOFF_DIR': str(tmp_path / 'handoffs')}
    snap = last.snapshot(brief, env)
    job = {'name': 'lane', 'model': 'model', 'cwd': str(tmp_path)}
    assert last.write(snap, job, 1, 'quota', None)
    path = snap[0]
    handoff_script = Path(__file__).resolve().parents[1] / 'shared-assets/claude/scripts/proxy-handoff.py'
    spec = importlib.util.spec_from_file_location('handoff', handoff_script)
    handoff = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handoff)
    assert handoff.validate_text(path.read_text()) == []
    assert handoff.dont_items(path.read_text()) == []
    text = path.read_text().replace('- none yet\n\n<!-- SYSTEM', '- Never drop me.\n\n<!-- SYSTEM')
    path.write_text(text)
    assert last.write(last.snapshot(brief, env), job, 143, 'signal', None)
    text = path.read_text()
    assert text.count(last.BEGIN) == 1
    assert '143 / signal' in text and 'Never drop me.' in text
    assert handoff.dont_items(text) == ['Never drop me.']


def test_no_issue_or_handoff_update_or_success_skips(tmp_path):
    brief = tmp_path / 'brief'
    brief.write_text('no issue\nPR: #12345\n')
    env = {'PROXY_HANDOFF_DIR': str(tmp_path / 'handoffs')}
    assert last.snapshot(brief, env) is None
    brief.write_text('ISSUE: #12345\n')
    snap = last.snapshot(brief, env)
    snap[0].parent.mkdir()
    snap[0].write_text('lane update')
    job = {'name': 'lane', 'model': 'model', 'cwd': str(tmp_path)}
    assert not last.write(snap, job, 1, 'failed', None)
    assert snap[0].read_text() == 'lane update'
    assert not last.write(last.snapshot(brief, env), job, 0, '', None)


def test_linked_pr_and_pushed_head(tmp_path):
    brief = tmp_path / 'brief'
    brief.write_text('PR: #45678\n')
    handoffs = tmp_path / 'handoffs'
    handoffs.mkdir()
    (handoffs / 'pr-45678.issue').write_text('12345\n')
    assert last.snapshot(brief, {'PROXY_HANDOFF_DIR': str(handoffs)})[0].name == 'issue-12345.md'
    repo = tmp_path / 'repo'
    repo.mkdir()
    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()
    git('init', '-b', 'main')
    git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-m', 'base')
    sha = git('rev-parse', 'HEAD')
    git('remote', 'add', 'origin', str(tmp_path / 'origin.git'))
    git('update-ref', 'refs/remotes/origin/main', sha)
    git('config', 'branch.main.remote', 'origin')
    git('config', 'branch.main.merge', 'refs/heads/main')
    assert last.pushed_head(repo) == sha


def test_footer_redacts_secret_like_fields(tmp_path):
    brief = tmp_path / 'brief'
    brief.write_text('ISSUE: #12345\n')
    snap = last.snapshot(brief, {'PROXY_HANDOFF_DIR': str(tmp_path / 'handoffs')})
    token = 'ghp_' + 'a' * 20
    assert last.write(snap, {'name': token, 'model': 'model', 'cwd': str(tmp_path)}, 1, token, None)
    assert token not in snap[0].read_text()
    assert '[redacted]' in snap[0].read_text()


def test_worker_fake_abnormal_exit_writes_footer(tmp_path, monkeypatch):
    brief = tmp_path / 'brief'
    brief.write_text('ISSUE: #12345\n')
    job = {'name': 'fake-lane', 'type': 'test', 'model': 'fake-model', 'token': 't',
           'dir': str(tmp_path), 'cwd': str(tmp_path), 'original_brief': str(brief),
           'out': str(tmp_path / 'out'), 'jsonl': str(tmp_path / 'events'),
           'log': str(tmp_path / 'log'), 'env': {'PROXY_HANDOFF_DIR': str(tmp_path / 'handoffs'),
                                                  'PROXY_QUEUE_DRAIN': '0'}}
    lane = worker.Lane(job, tmp_path / 'job.json')
    lane.stop_reason = 'wall-clock'
    monkeypatch.setattr(lane, 'reclaim_plan', lambda: None)
    monkeypatch.setattr(lane, 'release_leases', lambda: '')
    run = subprocess.run
    monkeypatch.setattr(worker.subprocess, 'run', lambda args, **kwargs: None if args[0] == '/bin/bash' else run(args, **kwargs))
    assert lane.finish(143) == 143
    text = (tmp_path / 'handoffs/issue-12345.md').read_text()
    assert 'fake-lane / fake-model' in text
    assert '143 / wall-clock' in text
    assert text.count(last.BEGIN) == 1

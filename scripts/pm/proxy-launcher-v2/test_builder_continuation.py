"""Focused V2 builder continuation tests; no provider or GitHub calls."""
import json
from types import SimpleNamespace

import pytest
import proxy_worker as worker


def result(**changes):
    value = {'verdict': 'HANDOFF', 'next_stage': 'implementation', 'pr': None, 'notes': 'Work remains.'}
    value.update(changes)
    return 'RESULT_BEGIN\n' + json.dumps(value) + '\nRESULT_END\nHANDOFF: continue\n'


@pytest.mark.parametrize('stage', ['implementation', 'rework', 'remote-proof', 'pm-code-review-not-yet-PR'])
def test_valid_handoff_checks_branch_pr(tmp_path, monkeypatch, stage):
    out = tmp_path / 'out'; out.write_text(result(next_stage=stage))
    calls = []
    def run(args, **kw):
        calls.append(args)
        return SimpleNamespace(stdout='feature\n' if args[0] == 'git' else '[]')
    monkeypatch.setattr(worker.subprocess, 'run', run)
    assert worker.builder_handoff(out, {'type': 'hd-builder', 'cwd': str(tmp_path)}, 'ISSUE: #123')
    assert calls[1][:4] == ['gh', 'pr', 'list', '--head']


def test_real_13219_handoff_without_external_blocker(tmp_path, monkeypatch):
    out = tmp_path / 'out'
    out.write_text('''Implementation remains incomplete: neither recovery path is wired, and no integration tests, typecheck, Codex review, or PR were completed. No external blocker was identified. The checkout is clean at the existing pushed head; the temporary test-box lease was released, and the handoff was updated.

RESULT_BEGIN
{"lane":"proxy-build-13219c","type":"hd-builder","issue":13219,"pr":null,"head":"f1b96467af1a9933b98b4822173dd646efab7819","verdict":"HANDOFF","proof_links":[],"next_stage":"implementation","notes":"Recovery paths and required proof remain incomplete; no external blocker was identified.","handoff":"/Users/rajiv/.claude/state/handoffs/issue-13219.md"}
RESULT_END
RESULT: HANDOFF implementation incomplete; no PR opened
HANDOFF: next_stage=implementation
''')
    monkeypatch.setattr(worker.subprocess, 'run', lambda args, **kw: SimpleNamespace(stdout='feature' if args[0] == 'git' else '[]'))
    assert worker.builder_handoff(out, {'type': 'hd-builder', 'cwd': str(tmp_path)}, 'ISSUE:13219')


@pytest.mark.parametrize('text,role,brief,prs', [
    (result(verdict='DONE'), 'hd-builder', 'ISSUE: 123', '[]'),
    (result(next_stage='pm-review'), 'hd-builder', 'ISSUE: 123', '[]'),
    (result(pr=123), 'hd-builder', 'ISSUE: 123', '[]'),
    (result(blocker='missing decision'), 'hd-builder', 'ISSUE: 123', '[]'),
    (result(notes='Blocked on access'), 'hd-builder', 'ISSUE: 123', '[]'),
    (result().replace('HANDOFF: continue', 'HANDOFF: PR #456 opened'), 'hd-builder', 'ISSUE: 123', '[]'),
    (result().replace('HANDOFF: continue', 'HANDOFF: blocker requires access'), 'hd-builder', 'ISSUE: 123', '[]'),
    (result(), 'hd-planner', 'ISSUE: 123', '[]'),
    (result(), 'hd-builder', 'no issue', '[]'),
    (result(), 'hd-builder', 'ISSUE: 123', '[{"number":123}]'),
    (result().replace('HANDOFF: continue', 'BLOCKED: denied'), 'hd-builder', 'ISSUE: 123', '[]'),
    ('HANDOFF: no structured result', 'hd-builder', 'ISSUE: 123', '[]'),
])
def test_stop_cases(tmp_path, monkeypatch, text, role, brief, prs):
    out = tmp_path / 'out'; out.write_text(text)
    monkeypatch.setattr(worker.subprocess, 'run', lambda args, **kw: SimpleNamespace(stdout='feature' if args[0] == 'git' else prs))
    assert not worker.builder_handoff(out, {'type': role, 'cwd': str(tmp_path)}, brief)


def test_worker_resumes_handoff_in_same_worktree_and_caps_at_six(tmp_path, monkeypatch):
    brief = tmp_path / 'brief'; brief.write_text('ISSUE: 123')
    job = dict(type='hd-builder', cwd=str(tmp_path), name='lane', model='test', dir=str(tmp_path),
               original_brief=str(brief), out=str(tmp_path / 'out'), jsonl=str(tmp_path / 'events'),
               log=str(tmp_path / 'log'), env={}, pm_role=False)
    lane = worker.Lane(job, tmp_path / 'job')
    monkeypatch.setattr(worker, 'by_env', lambda _: {'PROXY_AGENT_DISK_WATCH': '0'})
    monkeypatch.setattr(worker, 'worker_cmd', lambda *a: ['fake'])
    monkeypatch.setattr(worker, 'make_prompt', lambda *a: brief)
    monkeypatch.setattr(worker.harness_guard, 'make_guard', lambda *a, **kw: None)
    monkeypatch.setattr(worker.harness_guard, 'lane_age_s', lambda *a: 0)
    monkeypatch.setattr(worker, 'builder_handoff', lambda *a: True)
    monkeypatch.setattr(worker.runpy, 'run_path', lambda *a: {'SAFETY': worker.re.compile('NEVERMATCH')})
    monkeypatch.setattr(worker.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout='session\t1\n'))
    calls = []
    def segment(argv, prompt, out, events, log):
        calls.append((argv, prompt.read_text(), job['cwd']))
        out.write_text(result())
        events.write_text(json.dumps({'type': 'result', 'result': result(), 'session_id': 'session'}) + '\n')
        return 0, 0
    monkeypatch.setattr(lane, 'segment', segment)
    assert lane.run() == 0
    assert len(calls) == 6
    assert all(c[0][-2:] == ['--resume', 'session'] for c in calls[1:])
    assert all(c[2] == str(tmp_path) for c in calls)
    assert 'Continue to the PR' in calls[1][1]

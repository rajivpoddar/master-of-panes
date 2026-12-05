"""Drafts stay listed separately, but the S76 cap figure counts ready + drafts (same count as ready_pool_select)."""
import importlib.util
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / 'shared-assets/claude/scripts/pm/heartbeat/heartbeat-compose.py'
spec = importlib.util.spec_from_file_location('heartbeat_pr_drafts', PATH)
compose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compose)


def rows(non_drafts, drafts):
    return [dict(number=i, head='abc1234', state='draft' if i >= non_drafts else 'CI running',
                 owner='PM', next='wait', draft=i >= non_drafts)
            for i in range(non_drafts + drafts)]


def test_cap_counts_drafts_and_under_cap_is_not_paused():
    lines, summary, asks = compose.pr_block(rows(11, 4))
    assert '11 open non-draft PRs (+4 drafts)' in summary
    text = '\n'.join(lines)
    assert 'cap 15/25' in text
    assert 'paused' not in text
    assert not asks


def test_negative_fixture_11_ready_23_drafts_renders_34_of_25_paused():
    lines, summary, _ = compose.pr_block(rows(11, 23))
    assert '11 open non-draft PRs (+23 drafts)' in summary
    assert lines[0] == '*11 open non-draft PRs (+23 drafts) \u2014 cap 34/25 \u2014 new work paused (rework/repro only):*'


def test_cap_boundary_25_total_not_paused_26_paused():
    assert 'paused' not in compose.pr_block(rows(20, 5))[0][0]
    assert 'cap 26/25 \u2014 new work paused (rework/repro only)' in compose.pr_block(rows(20, 6))[0][0]
    _, summary, _ = compose.pr_block(rows(0, 3))
    assert summary == '0 open non-draft PRs (+3 drafts)'


def test_live_fetch_preserves_github_isdraft_for_mixed_inventory(monkeypatch):
    import json
    producer_path = PATH.with_name('pr-open-snapshot.py')
    spec = importlib.util.spec_from_file_location('draft_snapshot', producer_path)
    producer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(producer)
    raw = [dict(number=i + 1, headRefOid='a' * 40, title='Mixed fixture',
                isDraft=i >= 19, labels=[], statusCheckRollup=[], body='', comments=[])
           for i in range(26)]
    def run(argv, **kwargs):
        if argv[:3] == ['gh', 'api', 'user']:  # reviewer-login lookup, not the PR list call
            return type('Proc', (), dict(returncode=0, stdout='reviewer\n', stderr=''))()
        assert 'isDraft' in argv[-1]
        return type('Proc', (), dict(returncode=0, stdout=json.dumps(raw), stderr=''))()
    monkeypatch.setattr(producer.subprocess, 'run', run)
    monkeypatch.setattr(producer, '_read_ci_reconciliation', lambda pr: None)
    fetched = producer.fetch_open_prs(with_threads=False)
    classified = [producer.classify_pr(pr) for pr in fetched]
    assert [r['isDraft'] for r in classified] == [r['isDraft'] for r in raw]
    # GitHub's field wins even when a legacy alias or operational state disagrees.
    for r in classified:
        r['draft'] = False
        r['state'] = 'CI running'
    lines, summary, _ = compose.pr_block(classified)
    assert summary == '19 open non-draft PRs (+7 drafts)'
    assert 'cap 26/25' in lines[0] and 'new work paused' in lines[0]

"""GitHub core-quota preflight in the launch host gate (7 Dec 2026: the shared token hit 0 and every gh-based lane stalled).

remaining < floor -> Refusal(75, 'GITHUB_RATE_LIMITED ...') so the launch queues like MEMORY_PRESSURE; a failing check fails open.

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_github_rate.py -q
"""
import os
from pathlib import Path
import stat
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import proxy_launcher as pl


def fake_gh(tmp_path, body):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / 'gh'
    gh.write_text('#!/bin/bash\n' + body + '\n')
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    return {'PATH': f'{bin_dir}:{os.environ["PATH"]}'}


def test_remaining_zero_refuses_with_rc_75_and_the_reset_epoch(tmp_path):
    env = fake_gh(tmp_path, 'echo "0 1796622693"')
    ok, detail = pl.github_rate(env)
    assert not ok and detail == 'GITHUB_RATE_LIMITED remaining=0 reset=1796622693'


def test_just_under_the_floor_refuses_and_the_floor_itself_proceeds(tmp_path):
    assert pl.github_rate(fake_gh(tmp_path, 'echo "299 1"'))[0] is False
    assert pl.github_rate(fake_gh(tmp_path, 'echo "300 1"')) == (True, '')


def test_remaining_5000_proceeds(tmp_path):
    assert pl.github_rate(fake_gh(tmp_path, 'echo "5000 1796622693"')) == (True, '')


@pytest.mark.parametrize('body', ['exit 1', 'echo garbage', 'echo', 'echo "x y"'])
def test_a_failing_or_unparsable_check_fails_open(tmp_path, body):
    assert pl.github_rate(fake_gh(tmp_path, body)) == (True, '')


def test_a_missing_gh_binary_fails_open(tmp_path):
    (tmp_path / 'empty').mkdir()
    assert pl.github_rate({'PATH': str(tmp_path / 'empty')}) == (True, '')


def test_floor_zero_disables_the_check_without_calling_gh(tmp_path):
    env = {**fake_gh(tmp_path, 'echo CALLED > "$0.called"; echo "0 1"'), 'PROXY_AGENT_GH_MIN_REMAINING': '0'}
    assert pl.github_rate(env) == (True, '')
    assert not (tmp_path / 'bin' / 'gh.called').exists()


def test_host_gate_raises_refusal_75_when_rate_limited(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, 'host_memory', lambda env: (True, ''))
    monkeypatch.setattr(pl.shutil, 'disk_usage', lambda p: type('U', (), {'free': 10**12})())
    env = fake_gh(tmp_path, 'echo "0 1796622693"')
    with pytest.raises(pl.Refusal) as exc:
        pl.host_gate(env)
    assert exc.value.rc == 75 and exc.value.reason == 'GITHUB_RATE_LIMITED remaining=0 reset=1796622693'


def test_host_gate_proceeds_with_quota_and_when_the_check_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, 'host_memory', lambda env: (True, ''))
    monkeypatch.setattr(pl.shutil, 'disk_usage', lambda p: type('U', (), {'free': 10**12})())
    pl.host_gate(fake_gh(tmp_path, 'echo "5000 1"'))
    pl.host_gate(fake_gh(tmp_path, 'exit 1'))

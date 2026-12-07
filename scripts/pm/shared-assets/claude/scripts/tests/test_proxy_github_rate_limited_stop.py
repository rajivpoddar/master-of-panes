"""A lane whose last output says "API rate limit exceeded" is stopped as reason=github_rate_limited, not a stall/ban (7 Dec 2026).

The tag also skips rung escalation (a higher rung hits the same exhausted token). Hermetic: temp HOME, stub message-pm.sh and escalator.

    python3 -m pytest scripts/pm/shared-assets/claude/scripts/tests/test_proxy_github_rate_limited_stop.py -q
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
NAME = 'lane-ghrate'


@pytest.fixture
def world(tmp_path):
    home = tmp_path / 'home'
    scripts = home / '.claude' / 'scripts'
    scripts.mkdir(parents=True)
    for name in ('proxy-agent-notify.py', 'proxy-run-state.py', 'proxy-agent-stop.sh'):
        shutil.copy(SCRIPTS / name, scripts / name)
    (scripts / 'message-pm.sh').write_text('#!/bin/bash\nprintf "%s\\n" "$2" >> "$HOME/messages"\nprintf "MESSAGE_PM_SENT verified=true\\n"\n')
    (scripts / 'message-pm.sh').chmod(0o755)
    (scripts / 'proxy-escalate.py').write_text('import os\nopen(os.path.expanduser("~/escalate-called"), "w").write("1")\n')
    (tmp_path / 'brief.md').write_text('ISSUE: 1\n')
    env = {**os.environ, 'HOME': str(home), 'PROXY_AGENT_COMBINED_LOG': str(tmp_path / 'all.log'), 'PROXY_AGENT_STOP_JSONL': str(tmp_path / 'x.jsonl'),
           'PROXY_AGENT_STOP_BRIEF': str(tmp_path / 'brief.md'), 'PROXY_AGENT_STOP_TYPE': 'hd-builder', 'PROXY_AGENT_STOP_MODEL': 'claude-sonnet-5-5',
           'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs')}
    for k in ('PROXY_AGENT_RUN_NAME', 'PROXY_AGENT_RUN_TOKEN', 'PROXY_AGENT_STOP_LOG'):
        env.pop(k, None)
    return tmp_path, home, env


def stop(world, text, rc='1'):
    tmp, home, env = world
    out = tmp / 'out.md'
    out.write_text(text)
    subprocess.run(['bash', str(SCRIPTS / 'proxy-agent-stop.sh'), NAME, rc, str(out), str(tmp / 'receipt')], env=env, check=True, cwd=str(tmp))
    return (home / 'messages').read_text().splitlines()[-1], (home / 'escalate-called').exists()


def test_rate_limit_text_tags_the_stop_and_skips_escalation(world):
    msg, escalated = stop(world, 'gh: API rate limit exceeded for user ID 123. (HTTP 403)\nBLOCKED: could not read the PR\n')
    assert ' reason=github_rate_limited model=claude-sonnet-5-5' in msg
    assert not escalated


def test_match_is_case_insensitive(world):
    msg, _ = stop(world, 'error: api RATE LIMIT EXCEEDED\n')
    assert 'reason=github_rate_limited' in msg


def test_only_the_tail_of_a_large_output_is_considered(world):
    msg, _ = stop(world, 'API rate limit exceeded\n' + 'x' * 70000 + '\nBLOCKED: other\n')
    assert 'reason=github_rate_limited' not in msg


def test_other_stops_are_untouched_and_still_escalate(world):
    msg, escalated = stop(world, 'BLOCKED: tests failed\n')
    assert ' model=claude-sonnet-5-5' not in msg and 'github_rate_limited' not in msg
    assert escalated

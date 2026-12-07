"""Focused contract tests for the paid --model pin guard (Ryo 7 Dec 2026)."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PM = Path(__file__).resolve().parents[1]
SCRIPT_DIR = PM / 'proxy-launcher-v2'
sys.path.insert(0, str(SCRIPT_DIR))
import proxy_launcher as launcher
from proxy_pools import INK, Request


def make(model, name='proxy-qa-pin', pin_reason='', pin_ts=''):
    args = SimpleNamespace(model=model, name=name, pin_reason=pin_reason, pin_ts=pin_ts, resume=False)
    req = Request('hd-proof-qa' if model == 'claude-opus-5-5' and 'qa' in name else 'hd-builder',
                  model, 1, 'MODE: plain brief', {})
    return args, req


def patch_spark(monkeypatch, *, free=8, limit=10, live=2, healthy=True):
    monkeypatch.setattr(launcher, 'spark_limit', lambda env: limit)
    monkeypatch.setattr(launcher, 'live_pools', lambda env, exclude='': {'spark': live})
    monkeypatch.setattr(launcher, 'spark_health', lambda env: (lambda m: healthy))


def brief_env(tmp_path):
    return {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path)}


def run_guard(args, req, env, monkeypatch):
    launcher.pin_guard(args, req, env, lambda m: True)


def test_paid_pin_no_reason_refused(monkeypatch, tmp_path):
    patch_spark(monkeypatch)
    env = brief_env(tmp_path)
    args = SimpleNamespace(model='claude-opus-5-5', name='proxy-qa-pin', pin_reason='', pin_ts='', resume=False)
    req = Request('hd-builder', 'claude-opus-5-5', 1, 'MODE: plain brief', {})
    with pytest.raises(launcher.Refusal) as exc:
        launcher.pin_guard(args, req, env, lambda m: True)
    assert exc.value.rc == 78
    assert exc.value.reason == (
        'PIN_REFUSED spark_free=8 model=claude-opus-5-5 need --pin-reason '
        '{per_issue_ban|save_sync_continuation|spark_infra|explicit_rajiv_pin}')


def test_paid_pin_with_valid_reason_allowed_and_logged(monkeypatch, tmp_path):
    patch_spark(monkeypatch)
    env = brief_env(tmp_path)
    active = tmp_path / 'active'
    active.mkdir(parents=True)
    launcher.run_root(env)  # noqa: save root helper contract
    args = SimpleNamespace(model='claude-opus-5-5', name='proxy-qa-pin', pin_reason='per_issue_ban', pin_ts='', resume=False)
    req = Request('hd-builder', 'claude-opus-5-5', 1, 'MODE: plain brief', {})
    launcher.pin_guard(args, req, env, lambda m: True)
    assert args.pin_reason == 'per_issue_ban'
    # log to launch.json after the queued launch writes it
    spec_path = tmp_path / 'proxy-qa-pin' / 'active' / 'launch.json'
    spec_path.parent.mkdir(parents=True)
    spec_path.write_text(json.dumps({'name': 'proxy-qa-pin', 'type': 'hd-builder'}))
    launcher.log_pin_reason(args, env)
    spec = json.loads(spec_path.read_text())
    assert spec['pin_reason'] == 'per_issue_ban'


def test_explicit_rajiv_pin_requires_ts(monkeypatch, tmp_path):
    patch_spark(monkeypatch)
    env = brief_env(tmp_path)
    args = SimpleNamespace(model='claude-opus-5-5', name='proxy-qa-pin', pin_reason='explicit_rajiv_pin', pin_ts='', resume=False)
    req = Request('hd-builder', 'claude-opus-5-5', 1, 'MODE: plain brief', {})
    with pytest.raises(launcher.Refusal) as exc:
        launcher.pin_guard(args, req, env, lambda m: True)
    assert exc.value.rc == 78
    args.pin_ts = '1796646124.149809'
    launcher.pin_guard(args, req, env, lambda m: True)
    assert args.pin_reason == 'explicit_rajiv_pin'


def test_spark_full_allows_todays_behavior(monkeypatch, tmp_path):
    patch_spark(monkeypatch, live=10)  # free = 0
    env = brief_env(tmp_path)
    args = SimpleNamespace(model='claude-opus-5-5', name='proxy-qa-pin', pin_reason='', pin_ts='', resume=False)
    req = Request('hd-builder', 'claude-opus-5-5', 1, 'MODE: plain brief', {})
    launcher.pin_guard(args, req, env, lambda m: True)
    assert args.pin_reason == ''


def test_spark_unhealthy_allows_todays_behavior(monkeypatch, tmp_path):
    patch_spark(monkeypatch, healthy=False)
    env = brief_env(tmp_path)
    args = SimpleNamespace(model='claude-opus-5-5', name='proxy-qa-pin', pin_reason='', pin_ts='', resume=False)
    req = Request('hd-builder', 'claude-opus-5-5', 1, 'MODE: plain brief', {})
    launcher.pin_guard(args, req, env, lambda m: False)
    assert args.pin_reason == ''


def test_unpinned_auto_unchanged(monkeypatch, tmp_path):
    patch_spark(monkeypatch)
    env = brief_env(tmp_path)
    args = SimpleNamespace(model='auto', name='proxy-qa-pin', pin_reason='', pin_ts='', resume=False)
    req = Request('hd-builder', 'auto', 1, 'MODE: plain brief', {})
    launcher.pin_guard(args, req, env, lambda m: True)
    assert args.pin_reason == ''


def test_spark_pin_not_paid(monkeypatch, tmp_path):
    patch_spark(monkeypatch)
    env = brief_env(tmp_path)
    args = SimpleNamespace(model='inkling-2-mini', name='proxy-qa-pin', pin_reason='', pin_ts='', resume=False)
    req = Request('hd-builder', 'inkling-2-mini', 1, 'MODE: plain brief', {})
    launcher.pin_guard(args, req, env, lambda m: True)
    assert args.pin_reason == ''


def test_policy_reviewer_pin_exempt_automatically(monkeypatch, tmp_path):
    patch_spark(monkeypatch)
    env = brief_env(tmp_path)
    args = SimpleNamespace(model='gpt-6.2-sol', name='proxy-qa-pin', pin_reason='', pin_ts='', resume=False)
    req = Request('hd-proof-qa', 'gpt-6.2-sol', 1, 'MODE: plain brief', {})
    launcher.pin_guard(args, req, env, lambda m: True)
    assert args.pin_reason == 'policy_reviewer_pin'

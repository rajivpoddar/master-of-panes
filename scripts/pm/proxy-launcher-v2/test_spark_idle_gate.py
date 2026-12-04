"""Spark idle-sample gate: an idle live Inkling lane must not refuse every launch (5 Dec 2026, 02:44-03:52 IST).

An idle engine (active == queued == 0) with live Spark lanes used to refuse EVERY launch as spark_warming. Now it admits one
and refuses further launches only while the last Spark admission is younger than PROXY_SPARK_ADMIT_WINDOW_S (default 60 s).

    python3 -m pytest scripts/pm/proxy-launcher-v2/test_spark_idle_gate.py -q
"""
import argparse
import json
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import proxy_launcher as pl
from proxy_pools import Decision

T = 1_800_000_000.0
IDLE = {'active_requests': 0, 'queued_requests': 0, 'per_request_tps': None, 'warming_up': False}


def gate(tmp_path, *, last_admit=None, env=None, now=T, continuation=False, sample=None):
    cache = tmp_path / 'cache.json'
    cache.write_text(json.dumps({**(sample or IDLE), 'observed_at': now - 1}))
    env = {'PROXY_SPARK_THROUGHPUT_CACHE': str(cache), 'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs'), **(env or {})}
    if last_admit is not None:
        pl.run_root(env).mkdir(parents=True, exist_ok=True)
        pl.spark_admit_stamp(env).write_text(json.dumps({'at': last_admit}))
    return pl.spark_throughput(env, now=now, continuation=continuation)


def test_idle_sample_with_live_lanes_and_no_recent_admission_is_admitted(tmp_path):
    assert gate(tmp_path)(3) == (True, 'spark_idle')


def test_second_launch_within_the_window_is_refused_spark_warming(tmp_path):
    assert gate(tmp_path, last_admit=T - 10)(3) == (False, 'spark_warming')


def test_launch_after_the_window_is_admitted_again(tmp_path):
    assert gate(tmp_path, last_admit=T - 61)(3) == (True, 'spark_idle')


def test_window_is_env_tunable(tmp_path):
    assert gate(tmp_path, last_admit=T - 61, env={'PROXY_SPARK_ADMIT_WINDOW_S': '120'})(3) == (False, 'spark_warming')
    assert gate(tmp_path, last_admit=T - 10, env={'PROXY_SPARK_ADMIT_WINDOW_S': '5'})(3) == (True, 'spark_idle')


def test_continuation_and_empty_engine_are_never_refused_by_the_window(tmp_path):
    assert gate(tmp_path, last_admit=T - 1, continuation=True)(3) == (True, 'spark_idle')
    assert gate(tmp_path, last_admit=T - 1)(0) == (True, 'spark_idle')


def test_other_branches_are_unchanged(tmp_path):
    assert gate(tmp_path, sample={**IDLE, 'warming_up': True})(3) == (False, 'spark_warming')
    assert gate(tmp_path, sample={**IDLE, 'queued_requests': 2})(0) == (False, 'spark_queue_backlog')
    busy = {**IDLE, 'active_requests': 2, 'per_request_tps': 20.0}
    assert gate(tmp_path, sample=busy, last_admit=T - 1)(3) == (True, 'spark_throughput_ok')


def test_a_spark_admission_stamps_the_time_and_a_dry_run_does_not(tmp_path, monkeypatch):
    env = {'PROXY_AGENT_RUN_STATE_DIR': str(tmp_path / 'runs')}
    reservation = pl.run_root(env) / '.v2-admission' / 'lane.json'
    reservation.parent.mkdir(parents=True)
    spark = Decision('pi/inkling-2-mini', ())
    monkeypatch.setattr(pl, 'evaluate', lambda *a, **k: spark)
    monkeypatch.setattr(pl, 'spark_health', lambda env: (lambda m: True))
    req = pl.Request('hd-builder', 'auto', 1, '', {}, False)
    args = argparse.Namespace(name='lane', token='t' * 12, dry_run=True)
    pl.choose(args, req, env, reservation, allow_preempt=False)
    assert not pl.spark_admit_stamp(env).exists()
    args.dry_run = False
    pl.choose(args, req, env, reservation, allow_preempt=False)
    assert json.loads(pl.spark_admit_stamp(env).read_text())['at'] == pytest.approx(time.time(), abs=60)

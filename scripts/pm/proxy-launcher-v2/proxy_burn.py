#!/usr/bin/env python3
"""Candidate V2 burn gate; no network or subprocesses in the launch path.

Run `python3 -I /absolute/path/proxy_burn.py refresh` every 300 seconds from
launchd (StartInterval=300), with the same HOME and environment as the launcher.
Do not register the timer until the staged helper paths and config are reviewed.
The snapshotter is run only by refresh. Cache and cooldown files are private.

PROXY_BURN_V2_CONFIG names a private JSON file, default
~/.claude/state/proxy-burn-v2.json. All numbers are operator supplied; no
prices or ceilings are assumed. Example shape (values intentionally omitted):
  {"pools": {
    "codex": {"model": "<bound model>", "per_lane_rate": 0.1},
    "claude": {"model": "<bound model>", "per_lane_rate": 0.1},
    "ultra": {"weekly_key": "<snapshot key>", "session_key": "<snapshot key>", "per_lane_rate": 0.1},
    "pm": {"session_key": "<snapshot key>", "per_lane_rate": 0.1},
    "grok": {"source": "/private/path", "per_lane_rate": 0.1},
    "sarvam": {"source": "/private/path", "per_lane_rate": 0.1},
    "opencode": {"source": "/private/path", "per_lane_rate": 0.1}}}
Rates above are illustrative, not configured defaults. Weekly rates are %/h;
paid rates and the source's values must use the same currency and unit per hour.
Paid source JSON must have observed_at, burn_per_hour and either budget_per_hour
or all of remaining, period_end (epoch seconds). Sources must be independently
updated by a trusted usage collector, not derived from prompts or brief content.
A daily limit can be represented by remaining and the end of its daily window.
A source with gaps or unpriced consumption must not publish usable numbers.
The optional max_age_seconds is bounded to 600 seconds (default 600).

Damping projects measured burn + (live + 1) * per_lane_rate.
This requires an operator estimate even when measured burn is zero. It does not
reserve concurrent admissions: the caller must serialize count/check/admit.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

POOLS = ("codex", "claude", "ultra", "pm", "grok", "sarvam", "opencode")
LEGACY_SLOTS = {"grok-4.7": "grok", "gpt-6-luna": "luna",
                "gpt-6.1-terra": "terra", "gpt-6.1-sol": "sol",
                "gpt-6-astra": "astra"}


def _number(v):
    return isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v)


def _load(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("expected object")
    return data


def _path(env, key, default):
    return Path(os.path.expanduser(env.get(key) or default))


def _atomic(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".burn-", dir=str(path.parent))
    # Failed writes can leave a private temp file; never delete workspace files.
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(data, f, allow_nan=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(name, path)


def _module(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ValueError("helper unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fresh(ts, now, age):
    return _number(ts) and 0 <= now - ts <= age


def _session(rows, key, now, age):
    if not isinstance(key, str) or not key:
        raise ValueError("session_key_missing")
    row = rows.get(key)
    if not isinstance(row, dict):
        raise ValueError("session_missing")
    ts, pct, reset = (row.get(k) for k in ("ts", "pct", "reset"))
    if not _fresh(ts, now, age) or not _number(pct) or not 0 <= pct < 90 or not _number(reset) or reset <= now:
        raise ValueError("session_unavailable_or_at_90")
    return ts, reset


def _rate(config):
    value = config.get("per_lane_rate")
    if not _number(value) or value <= 0:
        raise ValueError("per_lane_rate_missing")
    return value


def _paid(config, now, age):
    source = config.get("source")
    if not isinstance(source, str) or not os.path.isabs(source):
        raise ValueError("paid_source_missing")
    data = _load(source)
    ts, burn = data.get("observed_at"), data.get("burn_per_hour")
    if not _fresh(ts, now, age) or not _number(burn) or burn < 0:
        raise ValueError("paid_usage_missing_or_stale")
    budget = data.get("budget_per_hour")
    end = data.get("period_end")
    if budget is None:
        remaining = data.get("remaining")
        if not _number(remaining) or remaining < 0 or not _number(end) or end <= now:
            raise ValueError("paid_budget_missing")
        budget = remaining / ((end - now) / 3600)
    if not _number(budget) or budget <= 0:
        raise ValueError("paid_budget_exhausted_or_invalid")
    if end is not None and (not _number(end) or end <= now):
        raise ValueError("paid_period_expired")
    return {"observed_at": ts, "burn": burn, "budget": budget, "valid_until": end}


def _opencode(dial, mod, now, age):
    # OpenCode reports percent-used windows, not a dollar balance.  Preserve
    # each window's pace so the launch check can apply the tightest one.
    windows = dial.opencode_status(mod, now).get('windows') or []
    if {w.get('window') for w in windows} != {'rolling', 'weekly', 'monthly'}:
        raise ValueError('opencode_windows_missing')
    result = []
    for w in windows:
        ts, reset, pct = w.get('ts'), w.get('reset'), w.get('pct')
        if (not _fresh(ts, now, age) or not _number(reset) or reset <= now
                or not _number(pct) or not 0 <= pct < 100
                or w.get('decision') not in ('idle', 'allow', 'over_budget')):
            raise ValueError('opencode_window_unavailable')
        burn = 0 if w['decision'] == 'idle' else w.get('burn')
        if not _number(burn) or burn < 0:
            raise ValueError('opencode_pace_unavailable')
        result.append({'burn': burn, 'budget': (100 - pct) / ((reset - now) / 3600)})
    return {'observed_at': min(w['ts'] for w in windows),
            'valid_until': min(w['reset'] for w in windows), 'windows': result}


def _team_pin():
    value = (Path.home() / '.claude/state/proxy-claude-account-pin').read_text().strip().lower()
    if not value:
        raise ValueError('team_pin_missing')
    return value


def _subscription(pool, config, mod, dial, rows, now, age):
    session_ts = session_reset = None
    binding = {}
    if pool in ("pm", "ultra"):
        session_ts, session_reset = _session(rows, config.get("session_key"), now, age)
    if pool == "pm":
        d = dial.pm_snapshot(mod, now)
        if dial.pm_burn_untrusted(d) or d.get("decision") not in ("allow", "over_budget"):
            raise ValueError("pm_pace_unavailable")
        ts = d.get("ts")
        burn, budget = d.get("burn"), d.get("budget")
        # An in-process offer is not a process we can count for the entire
        # turn, so retain an extra 15% of pace as well as short offer holds.
        if _number(budget):
            budget *= 0.85
        valid_until = session_reset
    elif pool == "ultra":
        key = config.get("weekly_key")
        if not isinstance(key, str) or not key:
            raise ValueError("weekly_key_missing")
        d = mod.account_detail(key, rows, "claude", now, mod.load_horizons())
        ts, burn, budget = d.get("ts"), d.get("burn"), d.get("budget")
        valid_until = min(session_reset, d.get("reset") or 0)
        if d.get("decision") not in ("allow", "over_budget"):
            raise ValueError("weekly_pace_unavailable")
    else:
        model = config.get("model")
        if not isinstance(model, str) or mod.model_pool(model) != pool:
            raise ValueError("bound_model_missing")
        bound_pool, accounts = mod.bindings(model, mod.read_config(dial.CONFIG))
        if bound_pool != pool:
            raise ValueError("wrong_bound_pool")
        # V2's 90% threshold is stricter than the legacy shared helper's 100%.
        if pool == 'claude':
            pin = _team_pin()
            if [a.lower() for a in accounts] != [pin]:
                raise ValueError('team_binding_unverified')
            binding['team_pin'] = hashlib.sha256(pin.encode()).hexdigest()
        # Codex publishes a weekly window, not a 5h window. Its absence must
        # not make an otherwise measured weekly subscription unavailable.
        if pool == 'claude':
            sessions = [_session(rows, f'claude:{a}:session', now, age) for a in accounts]
            session_ts = min(s[0] for s in sessions)
            session_reset = min(s[1] for s in sessions)
        d = mod.pool_status(pool, accounts, rows, now, mod.load_horizons())
        if d.get("decision") not in ("allow", "over_budget") or not d.get("accounts"):
            raise ValueError("weekly_pace_unavailable")
        ts = min(item[1].get("ts") or 0 for item in d["accounts"])
        resets = [item[1].get("reset") or 0 for item in d["accounts"]]
        valid_until = min(resets + ([session_reset] if session_reset else []))
        burn, budget = d.get("burn"), d.get("budget")
    if not _fresh(ts, now, age) or not _number(burn) or burn < 0 or not _number(budget) or budget <= 0:
        raise ValueError("weekly_usage_missing_or_stale")
    if session_ts is not None:
        ts = min(ts, session_ts)
    if not _number(valid_until) or valid_until <= now:
        raise ValueError("reset_expired")
    return {"observed_at": ts, "burn": burn, "budget": budget, "valid_until": valid_until, **binding}


def refresh(env=None):
    env = dict(os.environ if env is None else env)
    now = time.time()
    cache_path = _path(env, "PROXY_BURN_V2_CACHE", "~/.claude/state/proxy-burn-v2-cache.json")
    cache = {"version": 1, "generated_at": now, "pools": {}}
    try:
        config = _load(_path(env, "PROXY_BURN_V2_CONFIG", "~/.claude/state/proxy-burn-v2.json"))
        age = config.get("max_age_seconds", 600)
        if not _number(age) or not 0 < age <= 600:
            raise ValueError("invalid_max_age")
        configs = config.get("pools")
        if not isinstance(configs, dict):
            raise ValueError("pools_missing")
    except (OSError, ValueError, TypeError):
        _atomic(cache_path, cache)
        return 1
    cache["max_age_seconds"] = age
    # A failed refresh must not recertify an older sample, even if its timestamp
    # remains within max_age. Paid sources have their own independent freshness.
    refreshed = time.time()
    try:
        snapshotter = _path(env, "PM_BURN_SNAPSHOTTER", "~/.claude/scripts/usage-snapshot.py")
        result = subprocess.run([sys.executable, "-I", str(snapshotter)], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        if result.returncode:
            raise ValueError("snapshot_refresh_failed")
        dial = _module(_path(env, "PROXY_BURN_DIAL", "~/.claude/scripts/cost/proxy-burn-dial.py"), "v2_dial")
        mod = dial.load_shared()
        mod.LOG = env.get("PROXY_BURN_SNAPSHOT") or mod.LOG
        rows = mod.read_latest(mod.LOG)
        snapshot_ok = True
    except Exception:
        snapshot_ok = False
    now = time.time()
    cache["generated_at"] = now
    for pool in POOLS:
        try:
            item = configs.get(pool)
            if not isinstance(item, dict):
                raise ValueError("pool_config_missing")
            per_lane = _rate(item)
            if pool in ("grok", "sarvam"):
                data = _paid(item, now, age)
            elif pool == 'opencode':
                if not snapshot_ok:
                    raise ValueError('snapshot_refresh_failed')
                data = _opencode(dial, mod, now, age)
                if data['observed_at'] < refreshed:
                    raise ValueError('snapshot_not_refreshed')
            else:
                if not snapshot_ok:
                    raise ValueError("snapshot_refresh_failed")
                data = _subscription(pool, item, mod, dial, rows, now, age)
                if data["observed_at"] < refreshed:
                    raise ValueError("snapshot_not_refreshed")
            data["per_lane_rate"] = per_lane
            cache["pools"][pool] = data
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            cache["pools"][pool] = {"error": "unavailable"}
    _atomic(cache_path, cache)
    return 0 if all("error" not in cache["pools"][p] for p in POOLS) else 1


class Burn:
    def __init__(self, env, *, now=None):
        self.env = dict(env)
        self.now = now
        self.cache = _path(self.env, "PROXY_BURN_V2_CACHE", "~/.claude/state/proxy-burn-v2-cache.json")
        self.state = _path(self.env, "PROXY_AGENT_STATE_DIR", "~/.cache/proxy-agent")
        self.cooldowns = _path(self.env, "PROXY_BURN_V2_COOLDOWNS", str(self.state / "burn-v2-cooldowns.json"))

    def _now(self):
        return time.time() if self.now is None else self.now

    def check(self, pool: str, live: int) -> tuple[bool, str]:
        if pool not in POOLS or isinstance(live, bool) or not isinstance(live, int) or live < 0:
            return False, "invalid_pool_or_live"
        try:
            cache = _load(self.cache)
            now = self._now()
            age = cache.get("max_age_seconds")
            if cache.get("version") != 1 or not _number(age) or not 0 < age <= 600 or not _fresh(cache.get("generated_at"), now, age):
                return False, "cache_missing_or_stale"
            d = cache["pools"][pool]
            if not isinstance(d, dict) or not _fresh(d.get("observed_at"), now, age):
                return False, "usage_missing_or_stale"
            if pool == 'claude' and d.get('team_pin') != hashlib.sha256(_team_pin().encode()).hexdigest():
                return False, 'awaiting_new_team_account_snapshot'
            if pool == 'opencode' and isinstance(d.get('windows'), list):
                rate, end = d.get('per_lane_rate'), d.get('valid_until')
                if not _number(rate) or rate <= 0 or not _number(end) or end <= now or len(d['windows']) != 3:
                    return False, 'budget_unavailable'
                for window in d['windows']:
                    burn, budget = window.get('burn'), window.get('budget')
                    if not _number(burn) or burn < 0 or not _number(budget) or budget <= 0:
                        return False, 'budget_unavailable'
                    effective = burn + (live + 1) * rate
                    if effective > budget:
                        return False, f'over_budget burn={effective:.4f} ceiling={budget:.4f}'
                return True, 'all_windows_within_pace'
            burn, budget, rate, end = (d.get(k) for k in ("burn", "budget", "per_lane_rate", "valid_until"))
            if not all(_number(v) for v in (burn, budget, rate)) or burn < 0 or budget <= 0 or rate <= 0:
                return False, "budget_unavailable"
            if end is not None and (not _number(end) or end <= now):
                return False, "budget_period_expired"
            effective = burn + (live + 1) * rate
            detail = f"burn={effective:.4f} ceiling={budget:.4f}"
            if effective > budget:
                return False, "over_budget " + detail
            return True, detail
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            return False, "cache_unavailable"

    def cooldown(self, model: str, pool: str) -> str:
        if pool not in (*POOLS, 'spark') or not isinstance(model, str) or not model:
            return "invalid_cooldown_key"
        model = model.split("(", 1)[0]
        now = self._now()
        until = 0
        try:
            state = _load(self.cooldowns)
            for key in (model, '*'):
                value = state.get(pool, {}).get(key, 0)
                if _number(value):
                    until = max(until, value)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        try:
            legacy = _load(self.state / "quota.json")
            nested = legacy.get("exhausted_until")
            nested = nested if isinstance(nested, dict) else {}
            slot = LEGACY_SLOTS.get(model, model)
            for value in (legacy.get(slot + "_exhausted_until"), legacy.get(model + "_exhausted_until"), nested.get(model), nested.get(slot)):
                if isinstance(value, str) and value.isdigit():
                    value = int(value)
                if _number(value):
                    until = max(until, value)
        except (OSError, ValueError, TypeError):
            pass
        return "cooldown_until=" + str(int(until)) if until > now else ""

    def record_cooldown(self, model: str, pool: str, seconds: int) -> None:
        if pool not in (*POOLS, 'spark') or not isinstance(model, str) or not model or isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
            raise ValueError("invalid cooldown")
        model = model.split("(", 1)[0]
        self.cooldowns.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.cooldowns.with_name(self.cooldowns.name + ".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    state = _load(self.cooldowns)
                except FileNotFoundError:
                    state = {}
                entries = state.setdefault(pool, {})
                if not isinstance(entries, dict):
                    raise ValueError("invalid cooldown state")
                old = entries.get(model, 0)
                if not _number(old):
                    raise ValueError("invalid cooldown deadline")
                entries[model] = max(old, self._now() + seconds)
                _atomic(self.cooldowns, state)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    if sys.argv[1:] != ["refresh"]:
        sys.exit("usage: proxy_burn.py refresh")
    sys.exit(refresh())

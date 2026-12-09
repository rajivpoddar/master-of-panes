#!/usr/bin/env python3
"""V2 provider admission meters; preview never switches accounts or writes state.

Run `python3 -I /absolute/path/proxy_burn.py refresh` every 300 seconds from
launchd after approval. Only refresh probes providers. A real admission can
rotate Claude through the existing switcher, under the admission lock.

PROXY_BURN_V2_CONFIG defaults to ~/.claude/state/proxy-burn-v2.json. Example
policy (per_lane_rate is illustrative, not a default, in percentage points/h):
  {"pools": {
    "codex": {"model": "<bound model>", "per_lane_rate": 0.1},
    "claude": {"model": "<bound model>", "per_lane_rate": 0.1},
    "ultra": {"weekly_key": "<snapshot key>", "session_key": "<snapshot key>", "per_lane_rate": 0.1},
    "pm": {"session_key": "<snapshot key>", "per_lane_rate": 0.1},
    "grok": {},
    "opencode": {"per_lane_rate": 0.1},
    "sarvam": {"credit_seed": null, "est_lane_cost_inr": null, "reserve_inr": 0,
               "kimi_k3_capacity_cost": null}}}
Sarvam's seed, when set by PM, is the estimated available credit at that time:
{"inr": positive amount, "observed_at": epoch seconds}. After a 402, only a
new seed with a later timestamp can restore credit. With est_lane_cost_inr set,
Sarvam admits concurrently while remaining - (live+1)*cost > reserve_inr; unset
keeps it serial. Kimi's slot is reserved;
setting it has no effect until a separate capacity-cost rule is implemented.

Grok uses the receipt-based empirical weekly meter in grok_meter, plus provider
cooldowns; it does not use the retired TUI or a static concurrency ceiling.
Ultra and PM session meters treat a missing 5h row as an idle window when the weekly row is fresh, because
the usage endpoint omits windows that are not open.

A Claude team account must pass BOTH its 5h pace and the burn dial's own weekly/horizon pace (per-account
proxy-burn-shadow pool_status: weekly burn vs (100 - weekly used%) / hours to the horizon). The 5h window alone
admitted accounts far over their weekly budget (Rajiv DM D0AMF0XE6TS ts 1796389113.220999). Both gates run at
launch admission and at every segment-boundary recheck; rotation only picks an account that passes both.

Damping adds one prospective lane and live lanes started since the measurement anchor;
unknown starts or anchors remain counted. The caller serializes count/check/admit.
The optional max_age_seconds is bounded to 600 seconds (default 600).
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

SARVAM_FINISHED = "sarvam_finished"  # top-level cooldowns key: finish times of lanes/segments since the last balance sample
SARVAM_USAGE_UNVERIFIED = 'sarvam_usage_unverified'
POOLS = ("codex", "claude", "ultra", "pm", "grok", "sarvam", "opencode")
GROK_UNAVAILABLE = 'grok_weekly_usage_unavailable'
# Opt-in agy lanes (explicit agy/<id> pins; never in a tier). Not in POOLS, so refresh() and its cache stay as they are: admission reads the
# Gemini-group rows that usage-snapshot.py already appends from `agy usage --json` (pct = USED percent) every refresh, and applies the same
# pace test as the other subscription pools to both windows.
AGY_KEYS = {'weekly': 'agy:gemini:weekly', 'session': 'agy:gemini:session'}
AGY_SPAN_HOURS = {'weekly': 7 * 24, 'session': 5}
AGY_BURN_ANCHOR_S = {'weekly': 4 * 3600, 'session': 900}
AGY_PER_LANE_RATE = 0.05  # percentage points/h one more agy lane is assumed to add (the PM pool's figure)
AGY_MAX_AGE_S = 600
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
        raise MeterUnavailable("session_key_missing")
    row = rows.get(key)
    # The usage endpoint omits the 5h window while an account has none open (ultra and
    # the PM keychain login are often idle), so no row is emitted. A fresh weekly row for
    # the same account, newer than any older session row, proves the window is idle (0%).
    weekly = rows.get(key.removesuffix(':session') + ':weekly') if key.endswith(':session') else None
    if isinstance(weekly, dict) and _fresh(weekly.get('ts'), now, age) and _number(weekly.get('reset')) \
            and weekly['reset'] > now and (not isinstance(row, dict) or not _number(row.get('ts'))
                                           or row['ts'] < weekly['ts'] - 1):
        return weekly['ts'], weekly['reset']
    if not isinstance(row, dict):
        raise MeterUnavailable("session_missing")
    ts, pct, reset = (row.get(k) for k in ("ts", "pct", "reset"))
    if not _fresh(ts, now, age) or not _number(pct) or not 0 <= pct < 90 or not _number(reset) or reset <= now:
        raise MeterUnavailable("session_unavailable_or_at_90")
    return ts, reset


def _rate(config):
    value = config.get("per_lane_rate")
    if not _number(value) or value <= 0:
        raise MeterUnavailable("per_lane_rate_missing")
    return value


class MeterUnavailable(ValueError):
    """A fixed, safe reason code suitable for the cache and routing trace."""


def _pace(ts, pct, reset, burn, now, age):
    if (not _fresh(ts, now, age) or not _number(reset) or reset <= now
            or not _number(pct) or not 0 <= pct <= 100):
        raise MeterUnavailable('window_unavailable')
    if pct == 100:
        raise MeterUnavailable('window_exhausted')
    if not _number(burn) or burn < 0:
        raise MeterUnavailable('pace_history_unavailable')
    return {'observed_at': ts, 'valid_until': reset, 'pct': pct, 'burn': burn,
            'budget': (100 - pct) / ((reset - now) / 3600)}


def _codex_horizon(mod, now):
    """Future Codex pacing horizon, or None. Same file and parser as the dial
    (proxy-burn-shadow load_horizons / active_horizon): a missing, malformed or
    past burn-horizons.json entry paces to the weekly reset."""
    return mod.active_horizon('codex', mod.load_horizons(), now)


def _history(path, keys):
    rows = {key: [] for key in keys}
    with open(path, encoding='utf-8') as handle:
        for line in handle:
            try:
                r = json.loads(line)
                if r['key'] in rows and all(_number(r.get(k)) for k in ('ts', 'pct', 'reset')) and 0 <= r['pct'] <= 100:
                    rows[r['key']].append(r)
            except (ValueError, KeyError, TypeError):
                continue
    return rows


def _weekly_anchor(mod, key, detail):
    """Reconstruct the precise anchor only when it reproduces the reported burn."""
    ts, pct, reset, burn = (detail.get(k) for k in ('ts', 'pct', 'reset', 'burn'))
    if not all(_number(v) for v in (ts, pct, reset, burn)):
        return None
    try:
        rows = _history(mod.LOG, [key])[key]
        if detail.get('burn_measure') == 'rolling':
            baseline = mod.pace_baseline_from(key)
            candidates = [r for r in rows if _number(baseline) and r['ts'] >= baseline
                          and r['ts'] < ts and abs(r['reset'] - reset) < 60]
            anchor = min(candidates, key=lambda r: r['ts'], default=None)
        else:
            # prev() uses the last log entry more than one hour before the sample.
            candidates = [r for r in rows if ts - r['ts'] > 3600]
            anchor = candidates[-1] if candidates else None
        if (anchor and abs(anchor['reset'] - reset) < 60 and pct >= anchor['pct']
                and math.isclose((pct - anchor['pct']) * 3600 / (ts - anchor['ts']), burn,
                                 rel_tol=1e-9, abs_tol=1e-9)):
            return anchor['ts']
    except (OSError, AttributeError, ValueError, ZeroDivisionError):
        pass
    return None  # unknown or reset-derived measurement: conservatively count every live lane


def _measured(rows, latest, min_seconds):
    """(%/h burn rate over the anchor window, anchor ts). (0.0, None) is a known zero; None marks no anchor."""
    if latest['pct'] == 0:
        return 0.0, None
    # No averaging across resets, or treating an unmeasured nonzero window as idle.
    anchor = max((r for r in rows if abs(r['reset'] - latest['reset']) < 60
                  and min_seconds <= latest['ts'] - r['ts']), key=lambda r: r['ts'], default=None)
    if anchor is None or anchor['pct'] > latest['pct']:
        return None, None
    return (latest['pct'] - anchor['pct']) * 3600 / (latest['ts'] - anchor['ts']), anchor['ts']


OC_WINDOWS = {'rolling': 5, 'weekly': 7 * 24, 'monthly': 31 * 24}


def _opencode(dial, mod, now, age):
    windows = dial.opencode_status(mod, now).get('windows') or []
    if len(windows) != len(OC_WINDOWS) or {w.get('window') for w in windows} != OC_WINDOWS.keys():
        raise MeterUnavailable('opencode_windows_missing')
    try:
        history = _history(mod.LOG, {f'opencode:go:{name}' for name in OC_WINDOWS}) if mod is not None else None
    except OSError:
        history = None
    result = {}
    for w in windows:
        name = w['window']
        ts, reset, pct = w.get('ts'), w.get('reset'), w.get('pct')
        if w.get('status') != 'ok' or w.get('decision') == 'exhausted':
            raise MeterUnavailable('opencode_window_unavailable')
        idle = w.get('decision') == 'idle' and pct == 0
        # An idle /usage window can have no reset yet. Use the full period as
        # a conservative ceiling until the provider reports its actual reset.
        if idle and reset is None and _number(ts):
            reset = ts + OC_WINDOWS[name] * 3600
        result[name] = _pace(ts, pct, reset, 0 if idle else w.get('burn'), now, age)
        anchor = None
        rows = (history or {}).get(f'opencode:go:{name}') or []
        if rows and not idle and _number(ts) and _number(reset):
            same = [r for r in rows if abs(r['reset'] - reset) < 60 and r['ts'] < ts]
            first = min(same, key=lambda r: r['ts']) if same else None
            if first and math.isclose((pct - first['pct']) * 3600 / (ts - first['ts']), w['burn'],
                                      rel_tol=1e-9, abs_tol=1e-9):
                anchor = first['ts']
        result[name]['anchor_ts'] = anchor
    return {'observed_at': min(w['observed_at'] for w in result.values()),
            'valid_until': min(w['valid_until'] for w in result.values()), 'windows': result}


def _agy_windows(env, now):
    """{window: pace} for the agy Gemini group from the usage snapshot log; raises MeterUnavailable with a fixed reason."""
    path = _path(env, 'PROXY_BURN_SNAPSHOT', '~/.claude/state/usage-snapshots.jsonl')
    try:
        history = _history(path, AGY_KEYS.values())
    except OSError:
        raise MeterUnavailable('agy_usage_unavailable')
    windows, weekly = {}, None
    for name, key in AGY_KEYS.items():
        rows = history[key]
        if name == 'weekly' and not rows:
            raise MeterUnavailable('agy_usage_missing')
        if name == 'session' and (not rows or rows[-1]['ts'] < weekly['ts'] - 1):
            # `agy usage` omits a 5h window that is not open, so no fresh row exists: a fresh weekly row proves it idle (0% used),
            # as for the ultra and pm pools. Without this the first lane of a new 5h window could never be admitted.
            windows[name] = _pace(weekly['ts'], 0, min(weekly['reset'], now + AGY_SPAN_HOURS[name] * 3600), 0.0, now, AGY_MAX_AGE_S)
            windows[name]['anchor_ts'] = weekly['ts']
            continue
        latest = rows[-1]
        ts, pct, reset = latest['ts'], latest['pct'], latest['reset']
        burn, anchor_ts = _measured(rows, latest, AGY_BURN_ANCHOR_S[name])
        if burn is None:  # no same-window anchor yet: the window's average since it opened, floored at 15 minutes
            elapsed = ts - (reset - AGY_SPAN_HOURS[name] * 3600)
            if not 0 <= elapsed <= AGY_SPAN_HOURS[name] * 3600:
                raise MeterUnavailable('agy_burn_unknown')
            burn = pct * 3600 / max(elapsed, 900)
            anchor_ts = reset - AGY_SPAN_HOURS[name] * 3600
        windows[name] = _pace(ts, pct, reset, burn, now, AGY_MAX_AGE_S)
        windows[name]['anchor_ts'] = anchor_ts
        if name == 'weekly':
            weekly = latest
    return windows


def _team_key(pin):
    return hashlib.sha256(pin.encode()).hexdigest()


def _team_pin():
    value = (Path.home() / '.claude/state/proxy-claude-account-pin').read_text().strip().lower()
    if not value:
        raise MeterUnavailable('team_pin_missing')
    return value


def _switcher(env):
    helper = _module(_path(env, 'PROXY_CLAUDE_SWITCHER', '~/.claude/scripts/cliproxy-claude-switch.py'), 'v2_team_switcher')
    helper.CONFIG = env.get('PROXY_BURN_CONFIG') or helper.CONFIG
    return helper


def _team_weekly(mod, email, rows, now):
    """(burn, budget) in %/h of one team account's weekly window paced to its horizon.

    Same per-account numbers the burn dial and the hourly table use (pool_status), so admission refuses an
    account the dial already calls over pace. A window with nothing used is a known zero burn: the one-hour
    anchor has no same-window history right after a reset, and an unknown there must not stop live lanes."""
    horizons = mod.load_horizons()
    d = mod.pool_status('claude', [email], rows, now, horizons)['accounts'][0][1]
    if d.get('decision') == 'unknown' and d.get('pct') == 0 and _number(d.get('reset')):
        return 0.0, mod.pace_budget(0, d['reset'], now, mod.active_horizon('claude', horizons, now))[0]
    if d.get('decision') not in ('allow', 'over_budget') or not all(_number(d.get(k)) for k in ('burn', 'budget')):
        raise MeterUnavailable('team_weekly_pace_unknown')
    return d['burn'], d['budget']


def _team(config, mod, dial, rows, now, age, refreshed, env):
    model = config.get('model')
    if not isinstance(model, str) or mod.model_pool(model) != 'claude':
        raise MeterUnavailable('bound_model_missing')
    helper = _switcher(env)
    pin = _team_pin()
    pool, bound = mod.bindings(model, mod.read_config(env.get('PROXY_BURN_CONFIG') or dial.CONFIG))
    if pool != 'claude' or [a.lower() for a in bound] != [pin] or not helper.readback_account(pin):
        raise MeterUnavailable('team_binding_unverified')
    inventory = helper.claude_files(strict=True)
    accounts = {a['email'] for a in inventory if a['email']}
    reserves = helper.reserved()
    keys = {a: f'claude:{a}:session' for a in accounts if a not in reserves}
    try:
        history = _history(mod.LOG, keys.values())
    except FileNotFoundError:
        history = {key: [] for key in keys.values()}
    meters = {}
    for email, key in keys.items():
        try:
            if sum(r['email'] == email for r in inventory) != 1:
                raise MeterUnavailable('team_account_ambiguous')
            weekly, session = rows.get(key.removesuffix(':session') + ':weekly'), rows.get(key)
            if not weekly or not _fresh(weekly.get('ts'), now, age) or weekly['ts'] < refreshed:
                raise MeterUnavailable('team_weekly_sample_unknown')
            if (not _number(weekly.get('pct')) or not 0 <= weekly['pct'] <= 100
                    or not _number(weekly.get('reset')) or weekly['reset'] <= now):
                raise MeterUnavailable('team_weekly_sample_unknown')
            if weekly['pct'] >= 100:
                raise MeterUnavailable('team_weekly_exhausted')
            if (session is None or not _number(session.get('ts'))
                    or session['ts'] < weekly['ts'] - 1):
                # Provider omits a 5h row for an idle account (the log keeps older rows, so a
                # session older than the fresh weekly row is stale, as in _session()). A freshly
                # observed weekly row proves a current zero-use session.
                session = {'ts': weekly['ts'], 'pct': 0,
                           'reset': min(weekly['reset'], now + 5 * 3600)}
            elif not _fresh(session.get('ts'), now, age) or session['ts'] < refreshed:
                raise MeterUnavailable('team_5h_sample_unknown')
            ts, pct, reset = (session.get(k) for k in ('ts', 'pct', 'reset'))
            burn, anchor_ts = _measured(history[key], session, 900) if all(_number(v) for v in (ts, pct, reset)) else (None, None)
            comparable_history = (all(_number(v) for v in (ts, pct, reset)) and
                                  any(abs(row['reset'] - reset) < 60 and ts - row['ts'] >= 900
                                      for row in history[key]))
            if burn is None and not comparable_history and all(_number(v) for v in (ts, pct, reset)):
                # With less than 15 minutes of same-reset history, use the
                # observed 5h window average, floored at 15 minutes elapsed.
                elapsed = ts - (reset - 5 * 3600)
                if 0 <= elapsed <= 5 * 3600:
                    burn = pct * 3600 / max(elapsed, 900)
                    anchor_ts = reset - 5 * 3600
            pace = _pace(ts, pct, reset, burn, now, age)
            pace['anchor_ts'] = anchor_ts
            weekly_burn, weekly_budget = _team_weekly(mod, email, rows, now)
            pace.update(observed_at=min(ts, weekly['ts']), valid_until=min(reset, weekly['reset']),
                        weekly_burn=weekly_burn, weekly_budget=weekly_budget)
            meters[_team_key(email)] = pace
        except MeterUnavailable as exc:
            meters[_team_key(email)] = {'error': str(exc)}
    return {'team_accounts': meters}


def _subscription(pool, config, mod, dial, rows, now, age):
    session_ts = session_reset = None
    if pool in ('pm', 'ultra'):
        session_ts, session_reset = _session(rows, config.get('session_key'), now, age)
    if pool == 'pm':
        d = dial.pm_snapshot(mod, now)
        if dial.pm_burn_untrusted(d) or d.get('decision') not in ('allow', 'over_budget'):
            raise MeterUnavailable('pm_pace_unavailable')
        ts, burn, budget = d.get('ts'), d.get('burn'), d.get('budget')
        data_anchor = None
        # The dial's hours is measured from the composer's actual (possibly cached) baseline.
        # Verify against same-key, same-reset snapshots before trusting it.
        hours = d.get('hours')
        if all(_number(v) for v in (ts, burn, hours)) and hours > 0:
            email = dial._pm_keychain_email() if hasattr(dial, '_pm_keychain_email') else None
            keys = ['claude:keychain:weekly'] + ([f'claude:keychain-{email}:weekly'] if email else [])
            try:
                histories = _history(mod.LOG, keys)
                for rows_for_key in histories.values():
                    latest = next((r for r in rows_for_key if r['ts'] == ts and r['pct'] == d.get('pct')), None)
                    first = next((r for r in rows_for_key if abs(r['ts'] - (ts - hours * 3600)) < 0.001), None)
                    if (latest and first and abs(latest['reset'] - first['reset']) < 60
                            and math.isclose((latest['pct'] - first['pct']) / hours, burn,
                                             rel_tol=1e-9, abs_tol=1e-9)):
                        data_anchor = first['ts']
                        break
            except (OSError, AttributeError):
                pass
        if _number(budget):
            budget *= 0.85  # additional reserve for short PM offers
        valid_until = session_reset
    elif pool == 'ultra':
        key = config.get('weekly_key')
        if not isinstance(key, str) or not key:
            raise MeterUnavailable('weekly_key_missing')
        # Ultra paces to its own 'ultra' horizon when one is still future (Rajiv
        # C0ALZJHGE49 1796275424.301819); otherwise it keeps the 'claude' horizon.
        horizons = mod.load_horizons()
        ultra_horizon = mod.active_horizon('ultra', horizons, now)
        d = mod.account_detail(key, rows, 'claude' if ultra_horizon is None else 'ultra', now, horizons)
        ts, burn, budget = d.get('ts'), d.get('burn'), d.get('budget')
        data_anchor = _weekly_anchor(mod, key, d)
        valid_until = min(session_reset, d.get('reset') or 0)
        if ultra_horizon is not None:
            # Expire the cache entry at the horizon, like the codex branch, so the
            # next refresh publishes the ordinary weekly budget after it.
            valid_until = min(valid_until, ultra_horizon)
        if d.get('decision') not in ('allow', 'over_budget'):
            raise MeterUnavailable('weekly_pace_unavailable')
    else:
        model = config.get('model')
        if not isinstance(model, str) or mod.model_pool(model) != 'codex':
            raise MeterUnavailable('bound_model_missing')
        bound_pool, accounts = mod.bindings(model, mod.read_config(dial.CONFIG))
        if bound_pool != 'codex' or not accounts:
            raise MeterUnavailable('codex_binding_unverified')
        # No 5h meter exists. Only the bound accounts' weekly windows count.
        details = mod.pool_status('codex', accounts, rows, now, {})['accounts']
        if not details or any(d['decision'] == 'unknown' for _, d in details):
            raise MeterUnavailable('weekly_pace_unavailable')
        ts = min(d['ts'] for _, d in details)
        weekly_reset = min(d['reset'] for _, d in details)
        # Budget hours run to the earlier of the weekly reset and a still-future
        # horizon. When that horizon shortens the window, expire the cache entry
        # there too, so Burn.check's existing budget_period_expired check refuses
        # after it and the next refresh publishes the ordinary weekly budget.
        # No horizon means today's weekly-reset budget and valid_until.
        horizon = _codex_horizon(mod, now)
        valid_until = weekly_reset if horizon is None else min(weekly_reset, horizon)
        open_windows = [_pace(d['ts'], d['pct'],
                              d['reset'] if horizon is None else min(d['reset'], horizon),
                              d['burn'], now, age)
                        for _, d in details if d['decision'] in ('allow', 'over_budget')]
        burn = sum(d['burn'] for d in open_windows)
        budget = sum(d['budget'] for d in open_windows)
        anchors = [_weekly_anchor(mod, f'codex:{account}:weekly', detail)
                   for account, detail in details if detail['decision'] in ('allow', 'over_budget')]
        # Any unknown account makes the combined measurement's anchor unknown.
        data_anchor = max(anchors) if anchors and all(_number(a) for a in anchors) else None
    if not _fresh(ts, now, age) or not _number(burn) or burn < 0 or not _number(budget) or budget <= 0:
        raise MeterUnavailable('weekly_usage_missing_stale_or_exhausted')
    if session_ts is not None:
        ts = min(ts, session_ts)
    if not _number(valid_until) or valid_until <= now:
        raise MeterUnavailable('reset_expired')
    return {'observed_at': ts, 'burn': burn, 'budget': budget, 'valid_until': valid_until,
            'anchor_ts': data_anchor}


def sarvam_transcripts(env):
    return _path(env, 'SARVAM_USAGE_TRANSCRIPTS', '/tmp/proxy-agent').resolve()


def _sarvam(config, env, now):
    seed = config.get('credit_seed')
    if seed is None:
        raise MeterUnavailable('sarvam_credit_seed_unset')
    if not isinstance(seed, dict):
        raise MeterUnavailable('sarvam_credit_seed_invalid')
    amount, seeded_at = seed.get('inr'), seed.get('observed_at')
    if not _number(amount) or amount <= 0 or not _number(seeded_at) or not 0 < seeded_at <= now:
        raise MeterUnavailable('sarvam_credit_seed_invalid')
    meter = Burn(env)
    state = meter._marks('sarvam')
    # Optional concurrency sizing: admit while remaining - (live+1)*cost > reserve.
    sizing = {}
    cost, reserve = config.get('est_lane_cost_inr'), config.get('reserve_inr', 0)
    if cost is not None:
        if not _number(cost) or cost <= 0 or not _number(reserve) or reserve < 0:
            raise MeterUnavailable('sarvam_lane_cost_invalid')
        sizing = {'est_lane_cost_inr': cost, 'reserve_inr': reserve}
    if state.get('balance_zero_at', 0) >= seeded_at:
        return {'observed_at': now, 'seeded_at': seeded_at, 'remaining_inr': 0.0, **sizing}
    helper = _module(_path(env, 'PROXY_SARVAM_USAGE', '~/.claude/scripts/cost/sarvam-usage.py'), 'v2_sarvam_usage')
    gap_ids = []
    used = helper.seed_spend(seeded_at, now, root=sarvam_transcripts(env), gap_ids=gap_ids)
    if not _number(used) or used < 0:
        detail = f": {', '.join(gap_ids)}" if gap_ids else ''
        raise MeterUnavailable(SARVAM_USAGE_UNVERIFIED + detail)
    return {'observed_at': now, 'seeded_at': seeded_at, 'remaining_inr': max(0., amount - used), **sizing}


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
            if pool == 'grok':
                # Admission computes the current receipt estimate under its lock.
                cache['pools'][pool] = {'observed_at': time.time(), 'mode': 'receipt_meter'}
                continue
            item = configs.get(pool)
            if not isinstance(item, dict):
                raise MeterUnavailable('pool_config_missing')
            if pool == 'sarvam':
                data = _sarvam(item, env, time.time())
            else:
                per_lane = _rate(item)
                if not snapshot_ok:
                    raise MeterUnavailable('snapshot_refresh_failed')
                if pool == 'claude':
                    data = _team(item, mod, dial, rows, now, age, refreshed, env)
                else:
                    data = (_opencode(dial, mod, now, age) if pool == 'opencode'
                            else _subscription(pool, item, mod, dial, rows, now, age))
                    if data['observed_at'] < refreshed:
                        raise MeterUnavailable('snapshot_not_refreshed')
                data['per_lane_rate'] = per_lane
            cache['pools'][pool] = data
        except MeterUnavailable as exc:
            cache['pools'][pool] = {'error': str(exc)}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RuntimeError,
                subprocess.SubprocessError):
            cache['pools'][pool] = {'error': 'usage_unavailable'}
    cache['generated_at'] = time.time()
    _atomic(cache_path, cache)
    # Missing Sarvam evidence closes that pool through Burn._cached(), not the
    # refresh. Keep other refresh failures (including invalid configuration) visible.
    return 0 if all(
        'error' not in data or (pool == 'sarvam' and data['error'].partition(':')[0] in (
            'sarvam_credit_seed_unset', SARVAM_USAGE_UNVERIFIED))
        for pool, data in cache['pools'].items()
    ) else 1


class Burn:
    def __init__(self, env, *, now=None, grok_pending=(), grok_names=()):
        self.env = dict(env)
        self.now = now
        self.grok_pending = grok_pending
        self.grok_names = grok_names
        self.cache = _path(self.env, "PROXY_BURN_V2_CACHE", "~/.claude/state/proxy-burn-v2-cache.json")
        self.state = _path(self.env, "PROXY_AGENT_STATE_DIR", "~/.cache/proxy-agent")
        self.cooldowns = _path(self.env, "PROXY_BURN_V2_COOLDOWNS", str(self.state / "burn-v2-cooldowns.json"))

    def _now(self):
        return time.time() if self.now is None else self.now

    def _cached(self, pool, now):
        cache = _load(self.cache)
        age = cache.get('max_age_seconds')
        if cache.get('version') != 1 or not _number(age) or not 0 < age <= 600 or not _fresh(cache.get('generated_at'), now, age):
            raise MeterUnavailable('cache_missing_or_stale')
        data = cache['pools'][pool]
        if data.get('error'):
            raise MeterUnavailable(data['error'])
        return data, age

    def _marks(self, pool):
        try:
            marks = _load(self.cooldowns).get(pool, {})
        except FileNotFoundError:
            return {}
        if not isinstance(marks, dict) or any(not _number(v) or v < 0 for v in marks.values()):
            raise ValueError('invalid cooldown state')
        return marks

    @staticmethod
    def _pressure(d, rate, live, now, age, lane_starts=None, anchor_ts=None):
        if d.get('error'):
            raise MeterUnavailable(d['error'])
        if not _fresh(d.get('observed_at'), now, age):
            raise MeterUnavailable('usage_missing_or_stale')
        burn, budget, end = (d.get(k) for k in ('burn', 'budget', 'valid_until'))
        if not all(_number(v) for v in (burn, budget, rate)) or burn < 0 or budget <= 0 or rate <= 0:
            raise MeterUnavailable('budget_unavailable')
        if end is not None and (not _number(end) or end <= now):
            raise MeterUnavailable('budget_period_expired')
        # Measured burn already includes lanes older than the measured-burn anchor; only the new lane and
        # lanes started inside the anchor window need the per-lane rate added.
        if lane_starts is not None and _number(anchor_ts):
            lanes = 1 + max(0, live - len(lane_starts)) + sum(
                1 for start in lane_starts if not _number(start) or start >= anchor_ts)
        else:
            lanes = live + 1
        return burn + lanes * rate, budget

    def _sarvam_finished_since(self, observed):
        """Lanes recorded as finished at or after the balance sample (not yet absorbed by it)."""
        try:
            stamps = _load(self.cooldowns).get(SARVAM_FINISHED, [])
        except FileNotFoundError:
            return 0
        if not isinstance(stamps, list) or any(not _number(v) or v < 0 for v in stamps):
            raise ValueError('invalid finished-lane state')
        return sum(v >= observed for v in stamps)

    def _team_pressure(self, d, pin, live, now, age, exhausted, lane_starts=None):
        key = _team_key(pin)
        if pin in exhausted or self._marks('claude').get(key, 0) > now:
            raise MeterUnavailable('team_account_exhausted')
        pace = d.get('team_accounts', {}).get(key, {})
        effective, budget = self._pressure(pace, d.get('per_lane_rate'), live, now, age, lane_starts, pace.get('anchor_ts'))
        # The 5h pressure above is not enough: an account can be far under its 5h pace and far over its weekly/horizon
        # pace. A cache entry without the weekly numbers predates this gate and fails closed until the next refresh.
        weekly_burn, weekly_ceiling = pace.get('weekly_burn'), pace.get('weekly_budget')
        if not _number(weekly_burn) or not _number(weekly_ceiling) or weekly_burn < 0 or weekly_ceiling < 0:
            raise MeterUnavailable('team_weekly_pace_missing')
        if weekly_burn > weekly_ceiling:
            # Not 'over_budget': decide() would treat that as a full pool worth preempting a lower lane for.
            raise MeterUnavailable(f'over_weekly_pace weekly_burn={weekly_burn:.4f} weekly_ceiling={weekly_ceiling:.4f}')
        return effective, budget

    def _team_exhausted(self, now):
        path = Path.home() / '.claude/state/proxy-claude-exhausted.json'
        try:
            marks = _load(path)
        except FileNotFoundError:
            return set()
        if any(not _number(v) for v in marks.values()):
            raise ValueError('invalid Claude exhaustion state')
        return {pin for pin, end in marks.items() if end > now}

    def _check_agy(self, live, now, lane_starts=None):
        windows = _agy_windows(self.env, now)
        pressures = {name: self._pressure(window, AGY_PER_LANE_RATE, live, now, AGY_MAX_AGE_S,
                                          lane_starts, window.get('anchor_ts')) for name, window in windows.items()}
        name = min(pressures, key=lambda w: pressures[w][1] - pressures[w][0])
        effective, budget = pressures[name]
        detail = f'window={name} burn={effective:.4f} ceiling={budget:.4f}'
        return (False, 'over_budget ' + detail) if effective > budget else (True, detail)

    def check(self, pool: str, live: int, lane_starts=None) -> tuple[bool, str]:
        if pool not in (*POOLS, 'agy') or isinstance(live, bool) or not isinstance(live, int) or live < 0:
            return False, 'grok_live_unavailable' if pool == 'grok' else 'invalid_pool_or_live'
        try:
            now = self._now()
            if pool == 'grok':
                import grok_meter
                if any(v > now for v in self._marks(pool).values()):
                    return False, 'grok_cooldown'
                reason = grok_meter.daily_refusal(self.env, now, self.grok_pending)
                if reason:
                    return False, reason
                sample = grok_meter.snapshot(self.env, now, self.grok_pending, self.grok_names)
                reason = sample.refusal(live)
                if reason:
                    return False, reason
                return True, (f'grok_pace projected={sample.burn + (live + 1) * sample.per_lane_rate:.4f} '
                              f'budget={sample.budget:.4f}')
            if pool == 'agy':
                return self._check_agy(live, now, lane_starts)
            d, age = self._cached(pool, now)
            if pool == 'sarvam':
                marks = self._marks(pool)
                seeded, credit, observed = (d.get(k) for k in ('seeded_at', 'remaining_inr', 'observed_at'))
                if not _fresh(observed, now, age) or not _number(seeded) or not _number(credit):
                    return False, 'sarvam_balance_unknown'
                if credit <= 0 or marks.get('balance_zero_at', 0) >= seeded:
                    return False, 'sarvam_balance_zero'
                cost, reserve = d.get('est_lane_cost_inr'), d.get('reserve_inr', 0)
                sized = _number(cost) and cost > 0 and _number(reserve) and reserve >= 0
                if not sized and marks.get('usage_changed_at', 0) >= observed:
                    return False, 'sarvam_awaiting_usage_settlement'
                if sized:
                    # Concurrent admission: each live lane is assumed to still owe one lane's
                    # cost, and each lane that finished since this balance sample is still
                    # charged one lane's cost until the next sample absorbs its spend.
                    done = self._sarvam_finished_since(observed)
                    lanes = live + done + 1
                    spare = credit - lanes * cost - reserve
                    if spare <= 0:
                        return False, f'sarvam_credit_reserved credit_inr={credit:.4f} lanes={lanes} cost={cost:g} reserve={reserve:g}'
                    return True, f'estimated_remaining_inr={credit:.4f} spare_inr={spare:.4f} finished_since_sample={done}'
                if live:  # no lane-cost sizing configured: stay serial
                    return False, 'sarvam_awaiting_usage_settlement'
                return True, f'estimated_remaining_inr={credit:.4f}'
            if pool == 'claude':
                receipt = Path.home() / '.claude/state/proxy-claude-account-pin.verified.json'
                if receipt.is_file() and not _load(receipt):
                    return False, 'team_binding_unverified'
                effective, budget = self._team_pressure(d, _team_pin(), live, now, age, self._team_exhausted(now), lane_starts)
            elif pool == 'opencode':
                windows = d.get('windows', {})
                if windows.keys() != OC_WINDOWS.keys():
                    return False, 'opencode_windows_missing'
                pressures = {name: self._pressure(window, d.get('per_lane_rate'), live, now, age,
                                                  lane_starts, window.get('anchor_ts'))
                             for name, window in windows.items()}
                name = min(pressures, key=lambda w: pressures[w][1] - pressures[w][0])
                effective, budget = pressures[name]
                detail = f'window={name} burn={effective:.4f} ceiling={budget:.4f}'
                return (False, 'over_budget ' + detail) if effective > budget else (True, detail)
            else:
                effective, budget = self._pressure(d, d.get('per_lane_rate'), live, now, age, lane_starts, d.get('anchor_ts'))
            detail = f'burn={effective:.4f} ceiling={budget:.4f}'
            return (False, 'over_budget ' + detail) if effective > budget else (True, detail)
        except MeterUnavailable as exc:
            return False, str(exc)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return False, 'cache_unavailable'

    def _team_candidate(self, helper, pin, live):
        now = self._now()
        d, age = self._cached('claude', now)
        rows = helper.claude_files(strict=True)
        if [r['email'] for r in rows if not r['disabled']] != [pin]:
            raise MeterUnavailable('team_binding_unverified')
        reserves = helper.reserved()
        exhausted = helper.read_exhausted(now)
        choices = {}
        for email in sorted({r['email'] for r in rows if r['email']} - {pin} - reserves):
            if sum(r['email'] == email for r in rows) != 1:
                continue
            try:
                effective, budget = self._team_pressure(d, email, live, now, age, exhausted)
            except MeterUnavailable:
                continue
            if budget >= effective:
                pace = d['team_accounts'][_team_key(email)]
                choices[email] = (budget - effective, 100 - pace['pct'])
        if not choices:
            raise MeterUnavailable('no_team_account_with_measured_headroom')
        return max(choices, key=choices.get), rows

    def team_weekly_over(self):
        """Read-only ordering hint: the pinned team account's published WEEKLY pace is over budget (the dial's Claude pool DOWN).

        Used only by decide() to try Ultra first. Never gates admission or rotates; a missing, stale or errored meter reads False.
        """
        try:
            now = self._now()
            d, age = self._cached('claude', now)
            entry = d['team_accounts'][_team_key(_team_pin())]
            burn, budget, end = entry.get('weekly_burn'), entry.get('weekly_budget'), entry.get('valid_until')
            if not _fresh(entry.get('observed_at'), now, age) or not _number(end) or end <= now:
                return False
            if not _number(burn) or not _number(budget) or budget <= 0:
                return False
            return burn > budget
        except (MeterUnavailable, OSError, ValueError, TypeError, KeyError, AttributeError):
            return False

    def team_rotation_preview(self, live):
        """Allow a queue row to reach the real, locked launcher; never switch here."""
        try:
            self._team_candidate(_switcher(self.env), _team_pin(), live)
            return True, 'team_rotation_available'
        except MeterUnavailable as exc:
            return False, str(exc)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            return False, 'team_switch_unavailable'

    def rotate_team(self, live):
        """Only real admission calls this. Share the installed switcher's lock and readback."""
        try:
            helper = _switcher(self.env)
            with open(helper.PIN + '.lock', 'a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Recheck after taking the shared lock: a V1 rotation may have won.
                result = self.check('claude', live)
                if result[0]:
                    return result
                pin = _team_pin()
                best, rows = self._team_candidate(helper, pin, live)
                # The existing switcher owns auth changes + restart + readback.
                # Its diagnostic output includes account identities; keep it private.
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    rc = helper.switch(best, pin, rows, False)
                if rc or _team_pin() != best or not helper.readback_account(best):
                    return False, 'team_switch_unverified'
                return self.check('claude', live)
        except MeterUnavailable as exc:
            return False, str(exc)
        except BlockingIOError:
            return False, 'team_switch_in_progress'
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
            return False, 'team_switch_unavailable'

    def cooldown(self, model: str, pool: str) -> str:
        if pool not in (*POOLS, 'spark', 'agy') or not isinstance(model, str) or not model:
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

    def record_sarvam_usage(self, *, exhausted=False, seconds=0):
        now = self._now()
        updates = {'usage_changed_at': now}
        if exhausted:
            if type(seconds) is not int or seconds <= 0:
                raise ValueError('invalid cooldown')
            updates.update(balance_zero_at=now, **{'*': now + seconds})
        self._record_marks('sarvam', updates, finished=now)

    def record_team_cooldown(self, pin, seconds):
        if not pin:
            raise ValueError('missing Claude account for cooldown')
        self.record_cooldown(_team_key(pin.strip().lower()), 'claude', seconds)

    def record_cooldown(self, model: str, pool: str, seconds: int) -> None:
        if pool not in (*POOLS, 'spark', 'agy') or not isinstance(model, str) or not model or isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
            raise ValueError("invalid cooldown")
        model = model.split('(', 1)[0]
        self._record_marks(pool, {model: self._now() + seconds})

    def _record_marks(self, pool, updates, finished=None):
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
                for key, value in updates.items():
                    old = entries.get(key, 0)
                    if not _number(old):
                        raise ValueError('invalid cooldown deadline')
                    entries[key] = max(old, value)
                if finished is not None:
                    stamps = state.get(SARVAM_FINISHED, [])
                    if not isinstance(stamps, list) or any(not _number(v) for v in stamps):
                        raise ValueError('invalid finished-lane state')
                    # Entries only matter until the next balance sample; keep a day, bounded.
                    state[SARVAM_FINISHED] = [v for v in stamps if v > finished - 86400][-999:] + [finished]
                _atomic(self.cooldowns, state)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__":
    if sys.argv[1:] != ["refresh"]:
        sys.exit("usage: proxy_burn.py refresh")
    sys.exit(refresh())

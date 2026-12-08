#!/usr/bin/env python3
"""Estimate Grok usage from retained launcher receipts, not the retired TUI."""
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import time

HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
IST = timezone(timedelta(hours=5, minutes=30), 'IST')
WINDOW_START = '2026-12-02T08:46:00Z'
DEFAULT_TOKENS = 6_000_000
PLAN = {'premium': 1, 'super': 3.75, 'ultra': 12.5}
KEYS = ('input_tokens', 'output_tokens', 'cache_read_input_tokens')
RECEIPT = re.compile(r'^\[([^\]]+)\] (LAUNCH|PROXY_AGENT_USAGE|PROXY_STOP) (.+)$')
ISSUE = re.compile(r'^\s*ISSUE\s*:\s*#?(\d+)\b', re.I | re.M)
OVERRIDE = re.compile(r'(?:P0:[0-9]+|rajiv:[0-9]+\.[0-9]+)')


def timestamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timezone required')
    return dt.timestamp()


def config(env):
    """Explicit env wins; first file assignment wins. Never source operator data."""
    keys = {'GROK_WINDOW_START', 'GROK_WEEK_ALLOWANCE_TOKENS', 'GROK_PLAN', 'GROK_DAILY_LAUNCH_CAP'}
    values = {}
    try:
        path = Path(env.get('HOME') or Path.home()) / '.claude/state/proxy-caps.env'
        for line in path.read_text().splitlines():
            m = re.fullmatch(r'\s*(?:export\s+)?(GROK_\w+)\s*=\s*([^\s#]+)\s*(?:#.*)?', line)
            if m and m[1] in keys:
                values.setdefault(m[1], m[2])
    except FileNotFoundError:
        pass
    return {**values, **{key: env[key] for key in keys if env.get(key)}}


def integer(values, key, default, minimum=0):
    value = str(values.get(key, default))
    if not re.fullmatch(r'[0-9]+', value) or int(value) < minimum:
        raise ValueError(key)
    return int(value)


def log_dir(env):
    return Path(env.get('GROK_LOG_DIR') or '/tmp/proxy-agent').resolve()


def receipt_path(log, env, attempt):
    """Custom output stays supported: mirror only meter receipts, not lane content."""
    root = log_dir(env)
    return log if log.parent.resolve() == root else root / f'grok-meter-{attempt}.log'


def issue_of(brief):
    match = ISSUE.search(brief)
    return match[1] if match else ''


@dataclass
class Session:
    start: float
    lane: str
    issue: str = ''
    measured: int = 0
    valid: int = 0
    missing: bool = False
    last_receipt: float = 0
    stopped: float = 0
    events: list = field(default_factory=list)

    def tokens_since(self, since):
        if self.start >= since:
            return self.tokens
        later = [value for ts, value in self.events if ts >= since]
        measured = sum(value for value in later if value is not None)
        return max(measured, DEFAULT_TOKENS if None in later else 0)

    @property
    def tokens(self):
        # Segment receipts are additive; a partially missing session gets at least one session estimate.
        return max(self.measured, DEFAULT_TOKENS if self.missing or not self.valid else 0)


def sessions(root, since, now, pending, *, strict=False):
    result = []
    latest = {}
    try:
        paths = list(root.iterdir())
    except FileNotFoundError:
        if strict:
            raise
        paths = []
    for path in paths:
        if path.suffix != '.log' or path.is_symlink():
            continue
        try:
            if path.stat().st_mtime < since or not path.is_file():
                continue
            with path.open(encoding='utf-8', errors='replace') as log:
                active = None
                for line in log:
                    match = RECEIPT.match(line)
                    if not match:
                        continue
                    raw_ts, kind, body = match.groups()
                    if kind == 'LAUNCH':
                        active = None
                    if kind == 'PROXY_STOP':
                        if active is not None and re.search(r'(?:^|\s)name=' + re.escape(active.lane) + r'(?:\s|$)', body):
                            try:
                                ts = timestamp(raw_ts)
                                if active.start < ts <= now:
                                    active.stopped = ts
                            except ValueError:
                                pass
                        continue
                    if 'grok' not in body:
                        continue
                    fields = dict(item.split('=', 1) for item in body.split() if '=' in item)
                    if fields.get('model_id' if kind == 'LAUNCH' else 'model') not in {'grok-4.7', 'grok'}:
                        continue
                    try:
                        ts = timestamp(raw_ts)
                    except ValueError:
                        if strict and kind == 'LAUNCH':
                            raise
                        continue
                    if ts < since or ts > now:
                        continue
                    if kind == 'LAUNCH' and fields.get('name'):
                        issue = re.search(r'(?:^|\s)ISSUE:#?(\d+)\b', body)
                        active = Session(ts, fields['name'], issue[1] if issue else '')
                        result.append(active)
                        latest[path] = ts
                    elif kind == 'PROXY_AGENT_USAGE' and active is not None:
                        keys = (*KEYS, 'cache_read_tokens') if 'cache_read_tokens' in fields else KEYS
                        if 'unavailable' in body or not any(k in fields for k in keys):
                            active.missing = True
                            active.events.append((ts, None))
                            continue
                        try:
                            # The V1 and V2 receipts spell cache-read differently. Cache creation is not counted.
                            cache = 'cache_read_input_tokens' if KEYS[2] in fields else 'cache_read_tokens'
                            value = sum(integer(fields, key, 0) for key in (*KEYS[:2], cache))
                            active.measured += value
                            active.events.append((ts, value))
                            active.valid += 1
                            active.last_receipt = max(active.last_receipt, ts)
                        except ValueError:
                            active.missing = True
                            active.events.append((ts, None))
        except FileNotFoundError:
            if strict:
                raise
            continue  # a retained log was rotated during enumeration
    for start, lane, issue, path in pending:
        if since <= start <= now and latest.get(Path(path), -1) < start:
            result.append(Session(start, lane, issue))
    return sorted(result, key=lambda item: item.start)


@dataclass(frozen=True)
class Meter:
    now: float
    start: float
    allowance: float
    tokens: int
    sessions: int
    per_lane_rate: float | None

    @property
    def used(self):
        return 100 * self.tokens / self.allowance

    @property
    def linear(self):
        return 100 * max(0, self.now - self.start) / WEEK

    @property
    def burn(self):
        elapsed = self.now - self.start
        return self.used * HOUR / elapsed if elapsed > 0 else 0

    @property
    def budget(self):
        return 100 * HOUR / WEEK

    def refusal(self, live):
        if self.per_lane_rate is None or self.now <= self.start:
            return 'grok_pace unavailable: empirical duration missing'
        projected = self.burn + (live + 1) * self.per_lane_rate
        return (f'grok_pace over_budget burn={self.burn:.4f} projected={projected:.4f} budget={self.budget:.4f}'
                if projected > self.budget else '')

    def line(self):
        if self.used >= 100:
            eta = 'exhausted'
        elif self.burn <= 0:
            eta = 'n/a'
        else:
            hours = (100 - self.used) / self.burn
            eta = ('after reset' if self.now + hours * HOUR >= self.start + WEEK else
                   datetime.fromtimestamp(self.now + hours * HOUR, IST).strftime('%a %H:%M IST'))
        return (f'Grok: used {self.used:.1f}% ({self.sessions} sessions), burn {self.burn:.2f} %/h '
                f'vs budget {self.budget:.2f} %/h, ETA {eta}')


def snapshot(env, now=None, pending=(), live_names=()):
    now = time.time() if now is None else now
    values = config(env)
    start = timestamp(values.get('GROK_WINDOW_START', WINDOW_START))
    if now < start:
        raise ValueError('Grok window has not started')
    start += int((now - start) // WEEK) * WEEK
    allowance = integer(values, 'GROK_WEEK_ALLOWANCE_TOKENS', 520_000_000, 1) * PLAN[values.get('GROK_PLAN', 'premium')]
    # Retain the previous week so a long-running session crossing reset keeps
    # its post-reset receipts, and prior durations seed the first launch.
    rows = sessions(log_dir(env), start - WEEK, now, pending)
    week = [row for row in rows if row.start >= start]
    # Recent live sessions provide the primary observed per-lane rate. If no
    # live lane has usable receipts, convert the 6M/session default using the
    # mean observed recent session duration (stop or last receipt). Without any
    # observed duration there is no defensible hourly projection: refuse as
    # unavailable instead of silently inventing a one-hour session.
    live_names = set(live_names)
    recent = [row for row in rows if now - row.start <= DAY]
    rates = [row.tokens * HOUR / (now - row.start) for row in recent
             if row.lane in live_names and row.valid and not row.missing and now > row.start]
    durations = [max(row.stopped, row.last_receipt) - row.start for row in recent
                 if max(row.stopped, row.last_receipt) > row.start]
    if not durations:
        durations = [max(row.stopped, row.last_receipt) - row.start for row in rows
                     if max(row.stopped, row.last_receipt) > row.start]
    if rates:
        tokens_per_hour = sum(rates) / len(rates)
    elif durations:
        tokens_per_hour = DEFAULT_TOKENS * HOUR / (sum(durations) / len(durations))
    else:
        tokens_per_hour = None
    return Meter(now, start, allowance, sum(row.tokens_since(start) for row in rows), len(week),
                 100 * tokens_per_hour / allowance if tokens_per_hour is not None else None)


def daily_refusal(env, now=None, pending=()):
    try:
        now = time.time() if now is None else now
        cap = integer(config(env), 'GROK_DAILY_LAUNCH_CAP', 12)
        count = len(sessions(log_dir(env), now - DAY, now, pending, strict=True))
        return f'grok_daily_cap launched={count}/{cap}' if count >= cap else ''
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return 'grok_daily_cap unavailable'


def refusal(env, lane='', issue='', *, p0=False, now=None, pending=(), live=0, live_names=()):
    daily = daily_refusal(env, now, pending)
    if daily:
        return daily
    try:
        if live < 0:
            raise ValueError('unknown live count')
        return snapshot(env, now, pending, live_names).refusal(live)
    except (OSError, ValueError, KeyError, OverflowError):
        return 'grok_pace unavailable'


def pace_line(env, now=None):
    try:
        return snapshot(env, now).line()
    except (OSError, ValueError, KeyError, OverflowError):
        return 'Grok: usage estimate unavailable'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('line', 'check', 'live'))
    parser.add_argument('--lane', default='')
    parser.add_argument('--brief', default='')
    parser.add_argument('--p0', action='store_true')
    parser.add_argument('--at', type=timestamp)
    args = parser.parse_args()
    if args.command == 'line':
        print(pace_line(os.environ, args.at))
    else:
        import subprocess
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from proxy_launcher import live_pools
        try:
            pending, live_names = [], set()
            live = live_pools(os.environ, grok_pending=pending, grok_names=live_names).get('grok', 0)
            if live < 0:
                raise ValueError('unknown Grok reservations')
            if args.command == 'live':
                print(live)
                return 0
            brief = Path(args.brief).read_text(errors='replace') if args.brief else ''
            reason = refusal(os.environ, args.lane, issue_of(brief), pending=pending, live=live, live_names=live_names)
        except (OSError, ValueError, subprocess.SubprocessError):
            reason = 'grok_pace unavailable'
        if reason:
            if args.command == 'check':
                print('proxy-agent: NO_CAPACITY ' + reason)
            return 75
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

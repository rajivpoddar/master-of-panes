#!/usr/bin/env python3
"""Estimate Grok usage from retained launcher receipts, not the retired TUI."""
import argparse
from dataclasses import dataclass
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
RECEIPT = re.compile(r'^\[([^\]]+)\] (LAUNCH|PROXY_AGENT_USAGE) (.+)$')
ISSUE = re.compile(r'^\s*ISSUE\s*:\s*#?(\d+)\b', re.I | re.M)
OVERRIDE = re.compile(r'(?:P0:[0-9]+|rajiv:[0-9]+\.[0-9]+)')


def timestamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timezone required')
    return dt.timestamp()


def config(env):
    """Explicit env wins; first file assignment wins. Never source operator data."""
    keys = {'GROK_PROXY_CAP', 'GROK_WINDOW_START', 'GROK_WEEK_ALLOWANCE_TOKENS', 'GROK_PLAN', 'GROK_DAY_SESSION_CAP'}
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


def pool_cap(env):
    return integer(config(env), 'GROK_PROXY_CAP', 8)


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

    @property
    def tokens(self):
        # Segment receipts are additive; a partially missing session gets at least one session estimate.
        return max(self.measured, DEFAULT_TOKENS if self.missing or not self.valid else 0)


def sessions(root, since, now, pending):
    result = []
    latest = {}
    try:
        paths = list(root.iterdir())
    except FileNotFoundError:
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
                    if 'grok' not in body:
                        continue
                    fields = dict(item.split('=', 1) for item in body.split() if '=' in item)
                    if fields.get('model_id' if kind == 'LAUNCH' else 'model') not in {'grok-4.7', 'grok'}:
                        continue
                    try:
                        ts = timestamp(raw_ts)
                    except ValueError:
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
                            continue
                        try:
                            # The V1 and V2 receipts spell cache-read differently. Cache creation is not counted.
                            cache = 'cache_read_input_tokens' if KEYS[2] in fields else 'cache_read_tokens'
                            active.measured += sum(integer(fields, key, 0) for key in (*KEYS[:2], cache))
                            active.valid += 1
                        except ValueError:
                            active.missing = True
        except FileNotFoundError:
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
    today: int
    day_cap: int
    recent: tuple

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

    def cost(self, lane, issue):
        return 2 if any((lane and lane == old.lane) or (issue and issue == old.issue) for old in self.recent) else 1

    def refusal(self, lane, issue):
        if self.used > self.linear + 10:
            return 'grok_pace weekly'
        if self.today >= self.day_cap or self.today + self.cost(lane, issue) > self.day_cap:
            return 'grok_pace daily'
        return ''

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


def snapshot(env, now=None, pending=()):
    now = time.time() if now is None else now
    values = config(env)
    start = timestamp(values.get('GROK_WINDOW_START', WINDOW_START))
    if now >= start:
        start += int((now - start) // WEEK) * WEEK
    midnight = datetime.fromtimestamp(now, IST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    allowance = integer(values, 'GROK_WEEK_ALLOWANCE_TOKENS', 520_000_000, 1) * PLAN[values.get('GROK_PLAN', 'premium')]
    rows = sessions(log_dir(env), min(start, midnight - DAY), now, pending)
    week = [row for row in rows if row.start >= start]
    last_lane, last_issue, today = {}, {}, 0
    for row in rows:
        previous = max(last_lane.get(row.lane, -float('inf')), last_issue.get(row.issue, -float('inf')))
        if row.start >= midnight:
            today += 2 if row.start - previous < DAY else 1
        last_lane[row.lane] = row.start
        if row.issue:
            last_issue[row.issue] = row.start
    return Meter(now, start, allowance, sum(row.tokens for row in week), len(week), today,
                 integer(values, 'GROK_DAY_SESSION_CAP', 12), tuple(row for row in rows if now - row.start < DAY))


def refusal(env, lane='', issue='', *, p0=False, now=None, pending=()):
    if p0 or OVERRIDE.fullmatch(env.get('PROXY_AGENT_CAP_OVERRIDE', '')):
        return ''
    try:
        return snapshot(env, now, pending).refusal(lane, issue)
    except (OSError, ValueError, KeyError, OverflowError):
        return 'grok_pace unavailable'


def pace_line(env, now=None):
    try:
        return snapshot(env, now).line()
    except (OSError, ValueError, KeyError, OverflowError):
        return 'Grok: usage estimate unavailable'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('line', 'check', 'live', 'cap'))
    parser.add_argument('--lane', default='')
    parser.add_argument('--brief', default='')
    parser.add_argument('--p0', action='store_true')
    parser.add_argument('--at', type=timestamp)
    args = parser.parse_args()
    if args.command == 'line':
        print(pace_line(os.environ, args.at))
    elif args.command == 'cap':
        try:
            print(pool_cap(os.environ))
        except (OSError, ValueError):
            return 75
    else:
        import subprocess
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from proxy_launcher import live_pools
        if args.command == 'check' and (args.p0 or OVERRIDE.fullmatch(os.environ.get('PROXY_AGENT_CAP_OVERRIDE', ''))):
            return 0  # the caller still checks hard capacity and cooldown
        try:
            pending = []
            live = live_pools(os.environ, grok_pending=pending).get('grok', 0)
            if live < 0:
                raise ValueError('unknown Grok reservations')
            if args.command == 'live':
                print(live)
                return 0
            brief = Path(args.brief).read_text(errors='replace') if args.brief else ''
            reason = refusal(os.environ, args.lane, issue_of(brief), pending=pending)
        except (OSError, ValueError, subprocess.SubprocessError):
            reason = 'grok_pace unavailable'
        if reason:
            if args.command == 'check':
                print('proxy-agent: NO_CAPACITY ' + reason)
            return 75
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

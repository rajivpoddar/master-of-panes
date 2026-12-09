#!/usr/bin/env python3
"""Shared GitHub GraphQL budget and response cache for PM ops scripts.

The GraphQL quota is 5000 points/hour for the whole account. `gh pr` and
`gh issue` spend it too. REST (`gh api repos/...`) uses the separate core
quota. Callers keep their old behaviour and only skip the network when a
shared cache is fresh (300s) or, once remaining < 500, when any cached
payload exists. A miss below the floor raises LookupError("UNAVAILABLE: ...")
and never invents a payload.

GH_BUDGET_REMAINING, GH_BUDGET_CACHE, GH_BUDGET_NOW and GH_BUDGET_DISABLE
are test/selftest controls. Unset in production.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

LOW_WATER = 500
DEFAULT_TTL = 300
RATE_TTL = 60

_stale_reason = ""
_rate_mem: tuple[float, int | None] | None = None


def reset_stale() -> None:
    global _stale_reason
    _stale_reason = ""


def note_stale(reason: str) -> None:
    global _stale_reason
    if reason:
        _stale_reason = reason


def stale_info() -> str:
    return _stale_reason


def cache_dir() -> Path:
    return Path(os.environ.get(
        "GH_BUDGET_CACHE",
        str(Path.home() / ".claude" / "state" / "gh-graphql-cache"),
    ))


def _now() -> float:
    forced = os.environ.get("GH_BUDGET_NOW")
    if forced:
        return float(forced)
    return time.time()


def graphql_remaining() -> int | None:
    """Points left, or None if the probe failed. Never raises."""
    global _rate_mem
    if os.environ.get("GH_BUDGET_DISABLE") == "1":
        return None
    forced = os.environ.get("GH_BUDGET_REMAINING")
    if forced is not None:
        if forced == "":
            return None
        try:
            return int(forced)
        except ValueError:
            return None
    now = _now()
    if _rate_mem is not None and now - _rate_mem[0] <= RATE_TTL:
        return _rate_mem[1]
    path = cache_dir() / "rate-limit.json"
    try:
        doc = json.loads(path.read_text())
        age = now - float(doc["fetched_at"])
        if age <= RATE_TTL and isinstance(doc.get("remaining"), int):
            _rate_mem = (float(doc["fetched_at"]), doc["remaining"])
            return doc["remaining"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        proc = subprocess.run(
            ["gh", "api", "rate_limit", "--jq", ".resources.graphql.remaining"],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode != 0:
            return None
        remaining = int(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    _rate_mem = (now, remaining)
    try:
        cache_dir().mkdir(parents=True, exist_ok=True)
        _atomic(path, {"fetched_at": now, "remaining": remaining})
    except OSError:
        pass
    return remaining


def graphql_low(remaining: int | None = None) -> bool:
    if remaining is None and os.environ.get("GH_BUDGET_REMAINING") is None:
        remaining = graphql_remaining()
    elif remaining is None:
        remaining = graphql_remaining()
    return remaining is not None and remaining < LOW_WATER


def _path(name: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in name)[:180]
    return cache_dir() / f"{safe}.json"


def _atomic(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, path)


def store(name: str, payload) -> None:
    _atomic(_path(name), {"fetched_at": _now(), "payload": payload})


def peek(name: str):
    """Return (payload, age_seconds) or (None, None). Does not mark stale."""
    try:
        doc = json.loads(_path(name).read_text())
        payload = doc["payload"]
        age = _now() - float(doc["fetched_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    return payload, age


def serve(name: str, ttl: int, fetch):
    """Return (payload, fetched_live).

    Fresh cache skips fetch. Below the GraphQL floor, an older cache is
    returned and marked stale. No cache below the floor raises LookupError
    and does not call fetch.
    """
    if os.environ.get("GH_BUDGET_DISABLE") == "1":
        return fetch(), True
    payload, age = peek(name)
    if payload is not None and age is not None and age <= ttl:
        return payload, False
    if graphql_low():
        if payload is None:
            rem = graphql_remaining()
            raise LookupError(
                f"UNAVAILABLE: graphql remaining {rem} < {LOW_WATER} and no {name} cache"
            )
        rem = graphql_remaining()
        note_stale(
            f"graphql remaining {rem} < {LOW_WATER}; serving stale {name} "
            f"(age {int(age or 0)}s)"
        )
        return payload, False
    payload = fetch()
    try:
        store(name, payload)
    except OSError:
        pass
    return payload, True

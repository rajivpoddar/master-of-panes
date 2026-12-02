#!/usr/bin/env python3
"""POST a JSON-RPC body from stdin to the Sprinto MCP endpoint.

The credential comes from sprinto-mcp-headers.py and is never printed.
Override SPRINTO_HEADER_HELPER or SPRINTO_MCP_URL only in tests.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path


def authorization():
    helper = Path(os.environ.get(
        "SPRINTO_HEADER_HELPER",
        str(Path.home() / ".claude" / "scripts" / "sprinto-mcp-headers.py"),
    ))
    proc = subprocess.run([sys.executable, "-I", str(helper)], capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write("sprinto-query: header helper failed\n")
        return None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        sys.stderr.write("sprinto-query: header helper returned invalid JSON\n")
        return None
    auth = parsed.get("Authorization") if isinstance(parsed, dict) else None
    if not isinstance(auth, str) or not auth:
        sys.stderr.write("sprinto-query: header helper returned no Authorization\n")
        return None
    return auth


def main():
    auth = authorization()
    if auth is None:
        return 1
    body = sys.stdin.buffer.read()
    if not body.strip():
        sys.stderr.write("sprinto-query: expected a JSON-RPC body on stdin\n")
        return 1
    url = os.environ.get("SPRINTO_MCP_URL", "https://mcp.sprinto.com/mcp")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": auth,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            sys.stdout.buffer.write(response.read())
    except urllib.error.HTTPError as exc:
        sys.stdout.buffer.write(exc.read())
        sys.stderr.write(f"sprinto-query: HTTP {exc.code}\n")
        return 1
    except urllib.error.URLError:
        sys.stderr.write("sprinto-query: request failed\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

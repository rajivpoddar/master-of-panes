#!/usr/bin/env python3
"""POST a JSON-RPC body from stdin to the pinned Sprinto MCP endpoint.

The destination is https://mcp.sprinto.com/mcp. Redirects are refused.
The credential comes from ~/.claude/scripts/sprinto-mcp-headers.py and is
never printed. There is no URL or header-helper override.
"""
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


PINNED_URL = "https://mcp.sprinto.com/mcp"
HEADER_HELPER = Path.home() / ".claude" / "scripts" / "sprinto-mcp-headers.py"
REDIRECTS = {301, 302, 303, 307, 308}


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow any redirect, including a same-host or HTTPS downgrade."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def opener():
    return urllib.request.build_opener(RefuseRedirect)


def authorization():
    proc = subprocess.run([sys.executable, "-I", str(HEADER_HELPER)], capture_output=True, text=True)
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


def pinned_request(body, auth):
    parts = urllib.parse.urlsplit(PINNED_URL)
    if parts.scheme != "https" or parts.hostname != "mcp.sprinto.com" or parts.path != "/mcp":
        raise RuntimeError("sprinto destination is not the approved endpoint")
    return urllib.request.Request(
        PINNED_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": auth,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )


def exchange(client, request, timeout=30):
    """Return (status, body). Status 2 means a redirect was refused and not followed."""
    try:
        with client.open(request, timeout=timeout) as response:
            return 0, response.read()
    except urllib.error.HTTPError as exc:
        try:
            if exc.code in REDIRECTS:
                return 2, b""
            return 1, exc.read()
        finally:
            exc.close()
    except urllib.error.URLError:
        return 1, b""


def main():
    auth = authorization()
    if auth is None:
        return 1
    body = sys.stdin.buffer.read()
    if not body.strip():
        sys.stderr.write("sprinto-query: expected a JSON-RPC body on stdin\n")
        return 1
    status, payload = exchange(opener(), pinned_request(body, auth))
    if status == 0:
        sys.stdout.buffer.write(payload)
        return 0
    if status == 2:
        sys.stderr.write("sprinto-query: redirect refused\n")
        return 1
    if payload:
        sys.stdout.buffer.write(payload)
        sys.stderr.write("sprinto-query: HTTP error\n")
        return 1
    sys.stderr.write("sprinto-query: request failed\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

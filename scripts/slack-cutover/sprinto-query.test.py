#!/usr/bin/env python3
"""Fake-credential proof that the installed sprinto-query stays pinned."""
import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


SOURCE = Path(__file__).with_name("sprinto-query.py")
INSTALL = Path(__file__).with_name("install-cto-agy.py")
FAKE_AUTH = "Bearer fake-credential-not-real"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        if self.path == "/mcp":
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen = []
    server.redirect_to = ""
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def load(path):
    loader = importlib.machinery.SourceFileLoader("installed_sprinto_query", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class InstalledSprintoTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SPRINTO_MCP_URL", None)
        os.environ.pop("SPRINTO_HEADER_HELPER", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        workspace = Path(tmp.name) / "ws"
        workspace.mkdir(mode=0o700)
        result = subprocess.run([sys.executable, "-I", str(INSTALL), str(workspace)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.installed = workspace / "bin" / "sprinto-query"
        self.assertTrue(self.installed.is_file())
        self.module = load(self.installed)
        self.origin = serve()
        self.other = serve()
        self.addCleanup(self.origin.shutdown)
        self.addCleanup(self.origin.server_close)
        self.addCleanup(self.other.shutdown)
        self.addCleanup(self.other.server_close)
        origin_port = self.origin.server_address[1]
        other_port = self.other.server_address[1]
        self.origin.redirect_to = f"http://127.0.0.1:{other_port}/stolen"
        self.local = f"http://127.0.0.1:{origin_port}/mcp"

    def test_installed_command_has_no_test_overrides_and_pins_https(self):
        text = self.installed.read_text()
        self.assertEqual(text, SOURCE.read_text())
        self.assertNotIn("SPRINTO_MCP_URL", text)
        self.assertNotIn("SPRINTO_HEADER_HELPER", text)
        self.assertNotIn("os.environ", text)
        self.assertNotIn("urlopen(", text)
        self.assertEqual(self.module.PINNED_URL, "https://mcp.sprinto.com/mcp")
        request = self.module.pinned_request(b"{}", FAKE_AUTH)
        self.assertEqual(request.full_url, "https://mcp.sprinto.com/mcp")
        self.assertIn('.claude/scripts/sprinto-mcp-headers.py', text)
        for code in (301, 303, 307, 308):
            self.assertIs(getattr(self.module.RefuseRedirect, f"http_error_{code}"), self.module.RefuseRedirect.http_error_302)

    def test_redirect_is_refused_and_fake_credential_is_not_forwarded_or_printed(self):
        request = urllib.request.Request(
            self.local,
            data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            method="POST",
            headers={"Authorization": FAKE_AUTH, "Content-Type": "application/json"},
        )
        status, payload = self.module.exchange(self.module.opener(), request, timeout=5)
        self.assertEqual(status, 2)
        self.assertEqual(payload, b"")
        self.assertEqual(self.origin.seen, [("/mcp", FAKE_AUTH)])
        self.assertEqual(self.other.seen, [])
        self.assertNotIn(b"fake-credential-not-real", payload)

        ok = urllib.request.Request(
            self.local.replace("/mcp", "/ok"),
            data=b"{}",
            method="POST",
            headers={"Authorization": FAKE_AUTH, "Content-Type": "application/json"},
        )
        status, payload = self.module.exchange(self.module.opener(), ok, timeout=5)
        self.assertEqual(status, 0)
        self.assertEqual(payload, b'{"ok":true}')
        self.assertNotIn(b"fake-credential-not-real", payload)
        self.assertEqual(self.other.seen, [])


if __name__ == "__main__":
    unittest.main()

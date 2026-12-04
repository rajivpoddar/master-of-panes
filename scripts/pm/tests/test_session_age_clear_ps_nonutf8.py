from __future__ import annotations

import importlib.util
import os
import stat
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).parents[3]
SCRIPT = REPO_ROOT / "scripts" / "pm" / "shared-assets" / "claude" / "scripts" / "heartbeat-session-age-clear.py"


def load_module():
    spec = importlib.util.spec_from_file_location("heartbeat_session_age_clear", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NonUtf8SubprocessOutputTest(unittest.TestCase):
    """03:00 IST heartbeat crashed with UnicodeDecodeError on a non-UTF-8 byte in `ps -ax` output."""

    def _fake_bin(self, tmp: str, name: str, body: str) -> None:
        path = Path(tmp) / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def test_ps_output_with_invalid_utf8_byte_is_counted_not_crashed(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            self._fake_bin(
                tmp, "ps",
                "printf '/bin/node /x/master-of-panes/dist/mcp.js\\n'\n"
                "printf 'weird \\377\\376 proc\\n'\n"
                "printf '/bin/node /y/master-of-panes/dist/mcp.js\\n'\n",
            )
            old_path = os.environ["PATH"]
            os.environ["PATH"] = tmp + os.pathsep + old_path
            try:
                self.assertEqual(module._mcp_children_running(), 2)
            finally:
                os.environ["PATH"] = old_path

    def test_alert_sender_output_with_invalid_utf8_byte_does_not_crash(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            self._fake_bin(tmp, "send", "cat >/dev/null\nprintf 'noise \\377\\n'\nexit 1\n")
            old = os.environ.get("PM_ALERT_SLACK_SEND")
            os.environ["PM_ALERT_SLACK_SEND"] = str(Path(tmp) / "send")
            try:
                self.assertFalse(module._post_alert("hello"))
            finally:
                if old is None:
                    os.environ.pop("PM_ALERT_SLACK_SEND", None)
                else:
                    os.environ["PM_ALERT_SLACK_SEND"] = old


if __name__ == "__main__":
    unittest.main()

"""Focused proof that the remote-QA --requires-modal lane list covers the account_archive Modal app (#15294, PR #15483).

Loads the tracked shared asset directly (no Modal, no network): ownership names, endpoint publication, reap compatibility
with receipts written before this app existed, and the deploy/overlay wiring."""

import importlib.util
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts/remote-qa-modal.py"
BOX = "rtb-abc-123456"


def load():
    spec = importlib.util.spec_from_file_location("remote_qa_modal_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AccountArchiveLane(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_lane_list_owns_the_account_archive_app_and_tears_it_down(self):
        names = self.m.all_names(BOX)
        self.assertEqual(self.m.account_archive_name(BOX), "heydonna-account-archive-qa-" + self.m.identity(BOX))
        self.assertIn(self.m.account_archive_name(BOX), names)
        self.assertEqual(names[-1], self.m.account_archive_name(BOX))  # reap compat relies on it being appended last
        self.assertEqual(len(names), len(set(names)))

    def test_entry_file_is_the_app_processor(self):
        self.assertEqual(self.m.ACCOUNT_ARCHIVE_ENTRY, "modal/account_archive/processor.py")

    def test_endpoint_is_published_as_the_convex_env_name_only_when_deployed(self):
        app = self.m.account_archive_name(BOX)
        host = "workspace--" + app + "-endpoint.modal.run"
        looked_up = []

        class Fn:
            def __init__(self, name, function):
                looked_up.append((name, function))

            def hydrate(self):
                pass

            def get_web_url(self):
                return "https://" + host.replace("workspace--" + app, "workspace--" + looked_up[-1][0])

        fake = types.SimpleNamespace(Function=types.SimpleNamespace(from_name=lambda name, function, environment_name=None: Fn(name, function)))
        saved = sys.modules.get("modal")
        sys.modules["modal"] = fake
        self.m.modal_env = lambda remote=False: {"MODAL_TOKEN_ID": "x", "MODAL_TOKEN_SECRET": "y"}
        try:
            without = self.m.deployed_urls(BOX)
            with_archive = self.m.deployed_urls(BOX, account_archive=True)
        finally:
            if saved is None:
                sys.modules.pop("modal", None)
            else:
                sys.modules["modal"] = saved
        self.assertNotIn("MODAL_ACCOUNT_ARCHIVE_ENDPOINT_URL", without)
        url = with_archive["MODAL_ACCOUNT_ARCHIVE_ENDPOINT_URL"]
        self.assertTrue(url.startswith("https://") and app in url and not url.endswith("/"))
        self.assertIn((app, "endpoint"), looked_up)

    def test_reap_accepts_receipts_from_before_this_app_and_current_receipts(self):
        for apps_for in (lambda m: m.all_names(BOX)[:-1], lambda m: m.all_names(BOX)):
            with tempfile.TemporaryDirectory() as tmp:
                m = load()
                m.ROOT = Path(tmp)
                receipt = m.lease_path(BOX)
                receipt.write_text(json.dumps({"box": BOX, "apps": apps_for(m), "state": "registered", "expires_at": time.time() - 5}))
                stopped = []
                m.stop = lambda box, remote=False: stopped.append(("stop", box))
                m.finish = lambda box: stopped.append(("finish", box))
                m.reap()
                self.assertEqual(stopped, [("stop", BOX), ("finish", BOX)])

    def test_overlay_and_prepare_wiring_is_present_in_the_helper_source(self):
        text = HELPER.read_text()
        self.assertIn("deploy_and_log \"' + ACCOUNT_ARCHIVE_ENTRY", text)
        self.assertIn("updates['MODAL_ACCOUNT_ARCHIVE_ENDPOINT_URL']", text)
        self.assertIn("(root/ACCOUNT_ARCHIVE_ENTRY).is_file()", text)


if __name__ == "__main__":
    unittest.main()

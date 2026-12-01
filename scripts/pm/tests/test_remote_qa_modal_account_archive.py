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


# Trimmed stand-in for modal/account_archive/processor.py (PR #15483, 5fb0dbdae9): the app's real validators verbatim, plus a
# create_app whose routes validate every key field BEFORE touching S3, like the app does (validators run before get_s3()).
FIXTURE_PROCESSOR = '''
import os
from fastapi import HTTPException
ARCHIVE_PREFIX = "account-archives/"

def _bad(detail):
    return HTTPException(status_code=400, detail=detail)

def _valid_source_key(key):
    if not isinstance(key, str) or not key or len(key) > 1024 or ".." in key or key.startswith("/"):
        raise _bad("invalid_source_key")
    if key.startswith(ARCHIVE_PREFIX):
        raise _bad("invalid_source_key")
    return key

def _valid_archive_key(key):
    if (not isinstance(key, str) or not key.startswith(ARCHIVE_PREFIX) or len(key) > 1024 or ".." in key or "//" in key):
        raise _bad("invalid_archive_key")
    return key

def create_app(s3_factory=None):
    def call(route, data):
        s3 = s3_factory()
        if route == "copy":
            src, dst = _valid_source_key(data.get("sourceKey")), _valid_archive_key(data.get("archiveKey"))
            return s3.copy(src, dst)
        if route == "bundle":
            dst = _valid_archive_key(data.get("archiveKey"))
            keys = [_valid_archive_key(e.get("archiveKey")) for e in data.get("entries", [])]
            return s3.bundle(dst, keys)
        if route == "grant":
            return s3.put(_valid_archive_key(data.get("custodyKey")))
        if route in ("presign", "head"):
            return s3.read(_valid_archive_key(data.get("archiveKey")))
        if route == "delete":
            return s3.delete([_valid_archive_key(k) for k in data.get("archiveKeys", [])])
        raise _bad("unknown_route")
    return call
'''


class AccountArchiveLeaseScope(unittest.TestCase):
    """CTO REVISE C0ALZJHGE49 thread 1796094741.956759, ts 1796094852.824609: every R2 input key is bound to a lease-owned synthetic
    prefix before any R2 access; same bucket and credential (rule 65)."""

    def setUp(self):
        self.m = load()
        self.scope = self.m.identity(BOX)
        self.neighbor = self.m.identity("rtb-other-654321")
        self.assertNotEqual(self.scope, self.neighbor)
        saved = sys.modules.get("fastapi")
        fake = types.ModuleType("fastapi")

        class HTTPException(Exception):
            def __init__(self, status_code, detail):
                super().__init__(detail)
                self.status_code, self.detail = status_code, detail

        fake.HTTPException = HTTPException
        sys.modules["fastapi"] = fake
        self.addCleanup(lambda: sys.modules.pop("fastapi") if saved is None else sys.modules.__setitem__("fastapi", saved))
        self.calls = []
        calls = self.calls

        class S3:
            def __getattr__(self, op):
                return lambda *args: calls.append((op,) + args) or "ok"

        overlaid = self.m.account_archive_scope_overlay(FIXTURE_PROCESSOR, BOX)
        ns = {}
        exec(compile(overlaid, "processor_overlaid.py", "exec"), ns)
        self.http_exception = HTTPException
        self.app = ns["create_app"](lambda: S3())

    def own_source(self, name="a.pdf"):
        return "qa-archive/" + self.scope + "/" + name

    def own_archive(self, kind="doc", n="1"):
        return "account-archives/userdoc1/qa-" + self.scope + "/" + kind + "/" + n

    def rejected(self, route, data):
        with self.assertRaises(self.http_exception) as ctx:
            self.app(route, data)
        self.assertEqual((ctx.exception.status_code, ctx.exception.detail), (400, "qa_scope_violation"))
        self.assertEqual(self.calls, [], "R2 must not be reached for a key outside the lease scope")

    def test_owned_round_trip_reaches_r2_on_every_route(self):
        src, dst = self.own_source(), self.own_archive()
        for route, data in (("copy", {"sourceKey": src, "archiveKey": dst}),
                            ("bundle", {"archiveKey": self.own_archive("bundle"), "entries": [{"archiveKey": dst}]}),
                            ("grant", {"custodyKey": self.own_archive("custody")}),
                            ("presign", {"archiveKey": dst}), ("head", {"archiveKey": dst}),
                            ("delete", {"archiveKeys": [dst, self.own_archive("doc", "2")]})):
            self.assertEqual(self.app(route, data), "ok", route)
        self.assertEqual(len(self.calls), 6)

    def test_neighbor_lease_keys_are_rejected_before_r2(self):
        n_src = "qa-archive/" + self.neighbor + "/a.pdf"
        n_dst = "account-archives/userdoc1/qa-" + self.neighbor + "/doc/1"
        self.rejected("copy", {"sourceKey": n_src, "archiveKey": self.own_archive()})   # neighbor SOURCE
        self.rejected("copy", {"sourceKey": self.own_source(), "archiveKey": n_dst})    # neighbor ARCHIVE dest
        self.rejected("delete", {"archiveKeys": [self.own_archive(), n_dst]})           # one foreign key poisons the batch
        self.rejected("bundle", {"archiveKey": self.own_archive("bundle"), "entries": [{"archiveKey": self.own_archive()}, {"archiveKey": n_dst}]})
        self.rejected("grant", {"custodyKey": n_dst})
        self.rejected("presign", {"archiveKey": n_dst})
        self.rejected("head", {"archiveKey": n_dst})

    def test_production_shaped_and_unscoped_keys_are_rejected_before_r2(self):
        self.rejected("copy", {"sourceKey": "uploads/user_1/audio.mp3", "archiveKey": self.own_archive()})
        self.rejected("copy", {"sourceKey": "qa-archive/" + self.scope, "archiveKey": self.own_archive()})  # no object under the scope
        self.rejected("copy", {"sourceKey": self.own_source(), "archiveKey": "account-archives/userdoc1/qa-gen-1/doc/1"})
        self.rejected("delete", {"archiveKeys": ["account-archives/userdoc1/prod-gen/doc/1"]})
        self.rejected("head", {"archiveKey": "account-archives/userdoc1/qa-" + self.scope})  # scope segment with no kind

    def test_app_validators_still_run_first(self):
        with self.assertRaises(self.http_exception) as ctx:
            self.app("copy", {"sourceKey": "../" + self.own_source(), "archiveKey": self.own_archive()})
        self.assertEqual(ctx.exception.detail, "invalid_source_key")
        self.assertEqual(self.calls, [])

    def test_missing_scope_fails_closed(self):
        overlaid = self.m.account_archive_scope_overlay(FIXTURE_PROCESSOR, None)
        ns = {}
        exec(compile(overlaid, "processor_noscope.py", "exec"), ns)
        calls = []

        class S3:
            def __getattr__(self, op):
                return lambda *args: calls.append((op,) + args)

        with self.assertRaises(self.http_exception) as ctx:
            ns["create_app"](lambda: S3())("head", {"archiveKey": self.own_archive()})
        self.assertEqual(ctx.exception.detail, "qa_scope_violation")
        self.assertEqual(calls, [])

    def test_overlay_refuses_when_an_anchor_drifted(self):
        for broken in (FIXTURE_PROCESSOR.replace("def _valid_archive_key(", "def _check_archive_key("),
                       FIXTURE_PROCESSOR.replace("def create_app(s3_factory=None):", "def create_app():")):
            with self.assertRaisesRegex(RuntimeError, "anchor drifted"):
                self.m.account_archive_scope_overlay(broken, BOX)

    def test_overlay_and_prepare_wire_the_guard_and_export_the_scope(self):
        text = HELPER.read_text()
        self.assertIn("text = account_archive_scope_overlay(text, box)", text)
        self.assertIn("updates['QA_ARCHIVE_KEY_SCOPE'] = box_id", text)
        self.assertNotIn("R2_SECRET", self.m.QA_ARCHIVE_SCOPE_GUARD)  # rule 65: the shared credential mount is untouched


if __name__ == "__main__":
    unittest.main()

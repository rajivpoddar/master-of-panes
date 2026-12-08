"""Hourly collector regressions; no live SSH/GitHub/production calls."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import io
from contextlib import redirect_stdout, redirect_stderr
import threading
from unittest.mock import patch
from datetime import datetime, timezone

SOURCE = Path(__file__).resolve().parents[1] / "pm/heartbeat/heartbeat-compose.py"
spec = importlib.util.spec_from_file_location("hourly_compose", SOURCE)
compose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compose)


class HourlyCollectors(unittest.TestCase):
    def test_timeout_uses_cached_value_and_original_age(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            at = time.time() - 125
            (root / "training.json").write_text(json.dumps({"at": at, "value": "RUNNING GPU 40%"}))
            def timeout():
                raise subprocess.TimeoutExpired("ssh", 30)
            values, stale = compose.parallel_collect({"training": timeout}, cache_dir=root)
            self.assertEqual(values["training"], "RUNNING GPU 40%")
            self.assertIn("as of", stale["training"])
            self.assertIn("live check timed out", stale["training"])
            self.assertIn("age 2m", stale["training"])
            self.assertEqual(json.loads((root / "training.json").read_text())["at"], at)

    def test_expired_cache_is_not_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.json").write_text(json.dumps({"at": time.time() - 21601, "value": "old"}))
            values, stale = compose.parallel_collect({"a": lambda: None}, cache_dir=root)
            self.assertIsNone(values["a"])
            self.assertFalse(stale)

    def test_parallel_jobs_finish_inside_wall_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            def slow():
                time.sleep(.15)
                return "ok"
            start = time.monotonic()
            values, _ = compose.parallel_collect({str(i): slow for i in range(5)}, wall_cap=.5, cache_dir=Path(tmp))
            self.assertLess(time.monotonic() - start, .5)
            self.assertEqual(list(values.values()), ["ok"] * 5)

    def test_stuck_worker_cannot_extend_wall_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            def stuck():
                time.sleep(1)
                return "late"
            start = time.monotonic()
            values, _ = compose.parallel_collect({"stuck": stuck}, wall_cap=.05, cache_dir=Path(tmp))
            self.assertLess(time.monotonic() - start, .3)
            self.assertIsNone(values["stuck"])
            self.assertFalse((Path(tmp) / "stuck.json").exists())

    @staticmethod
    def probe_output(gpu="72 %, 29123 MiB", containers="sindhu-train Up 3 hours", processes="python -u /work/train.py"):
        return f"{gpu}\n__CONTAINERS__\n{containers}\n__PROCESSES__\n{processes}\n__END__\n"

    def test_running_idle_between_steps(self):
        for gpu in ("72 %, 29123 MiB", "0 %, 1000 MiB"):
            doc = compose.parse_training_output(self.probe_output(gpu=gpu))
            line, actions = compose.training_line(probe=(doc, ""))
            self.assertIn("Training:* RUNNING", line)
            self.assertEqual(actions, [])

    def test_expected_recorded_container_is_live_without_gpu_activity(self):
        doc = compose.parse_training_output(self.probe_output(gpu="0 %, 1000 MiB", containers="run-123 Up 1 hour", processes="/sbin/init"), "run-123")
        self.assertTrue(doc["running"])

    def test_foreign_container_and_busy_gpu_are_not_training(self):
        doc = compose.parse_training_output(self.probe_output(containers="foreign Up 3 hours", processes="/sbin/init"))
        self.assertFalse(doc["running"])

    def test_empty_or_incomplete_probe_is_unknown(self):
        for output in ("", "0 %, 123 MiB\n", self.probe_output(gpu=""), self.probe_output(processes="")):
            line, _ = compose.training_line(probe=(compose.parse_training_output(output), "incomplete"))
            self.assertIn("UNKNOWN", line)
            self.assertNotIn("NOT RUNNING", line)

    def test_nvidia_smi_failure_is_unknown(self):
        with patch.object(compose.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "nvidia-smi failed")):
            line, _ = compose.training_line()
        self.assertIn("UNKNOWN", line)
        self.assertNotIn("NOT RUNNING", line)
        self.assertIn(" && ", compose._SPARK_REMOTE)
        self.assertNotIn(";", compose._SPARK_REMOTE)

    def test_cached_slots_cannot_regenerate_posted_actions(self):
        with patch.object(compose, "slot_block", return_value=(["historical idle slot"], "idle", ["SPLIT cached idle slot"])), patch.object(compose, "compact_report", side_effect=lambda lines, limit: "\n".join(lines)):
            report = compose.compose("1h", datetime.now(timezone.utc), None, {}, [],
                include_slots=True, slots={}, priority_flags=["cached priority"],
                slots_authoritative=False, training=("training unavailable", []))
        self.assertIn("historical idle slot", report)
        self.assertIn("cached priority", report)
        self.assertNotIn("*ACTIONS (PM):*", report)
        self.assertNotIn("SPLIT cached idle slot", report)

    def test_cached_slot_actions_suppressed_in_stderr_and_post(self):
        for stale_source in ("slots", "priority"):
            with self.subTest(source=stale_source), tempfile.TemporaryDirectory() as tmp:
                stdout, stderr = io.StringIO(), io.StringIO()
                data = {"slots": {}, "priority": ["cached priority"], "prs": [], "decisions": {}, "agents": {}}
                with patch.object(compose.sys, "argv", ["heartbeat-compose.py", "--mode", "1h", "--no-active-users"]), patch.object(compose, "collect_hourly", return_value=(data, {stale_source: " (as of yesterday)"})), patch.object(compose, "slot_transitions", return_value=({}, {})), patch.object(compose, "SLOT_STATE", Path(tmp) / "slots.json"), patch.object(compose, "slot_block", return_value=(["historical idle slot"], "idle", ["SPLIT cached idle slot"])), patch.object(compose, "pending_obligations", return_value={}), patch.object(compose, "cleanup_status_alert", return_value=None), patch.object(compose, "compact_report", side_effect=lambda lines, limit: "\n".join(lines)), redirect_stdout(stdout), redirect_stderr(stderr):
                    self.assertEqual(compose.main(), 0)
                self.assertNotIn("ACTIONS:", stderr.getvalue())
                self.assertNotIn("*ACTIONS (PM):*", stdout.getvalue())
                self.assertIn("historical idle slot", stdout.getvalue())

    def test_overlapping_invocations_older_finishes_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_observed = threading.Event()
            release_old = threading.Event()
            def old_source():
                old_observed.set()
                return "old"
            def blocker():
                release_old.wait(2)
                return "done"
            thread = threading.Thread(target=lambda: compose.parallel_collect(
                {"source": old_source, "blocker": blocker}, cache_dir=root))
            thread.start()
            self.assertTrue(old_observed.wait(1))
            # Ensure the newer source has a strictly newer observation timestamp.
            time.sleep(.02)
            compose.parallel_collect({"source": lambda: "new"}, cache_dir=root)
            newer = json.loads((root / "source.json").read_text())
            release_old.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(json.loads((root / "source.json").read_text()), newer)
            self.assertEqual(newer["value"], "new")

    def test_cached_or_incomplete_results_never_refresh_last_good(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.json"
            original = {"at": time.time() - 10, "value": "good"}
            path.write_text(json.dumps(original))
            for value in ({"cached": True}, {"cache_age_min": 2}, {"incomplete": True}, "UNKNOWN"):
                compose.store_observation(path, value, time.time())
                self.assertEqual(json.loads(path.read_text()), original)


class UsageSamplerClaimGate(unittest.TestCase):
    """CTO REVISE C0ALZJHGE49 thread 1794753780.694859: the quota sampler runs only for the claimed normal 1h producer.

    Offline: Popen and parallel_collect are replaced, so no collector, provider or network call is possible.
    """

    BUCKET = "2026-11-15:16"

    def make_root(self, tmp):
        root = Path(tmp) / "hourly-heartbeat-posts"
        root.mkdir()
        return root

    def collected_job_names(self, claim, root):
        seen = {}
        args = compose.argparse.Namespace(
            mode="1h", axiom_json=None, map_json=None, prs_json=None, active_json=None, no_active_users=True,
            slots_json=None, decisions_json=None, agents_json=None, sample_usage_claim=claim)
        def capture(jobs, **_kw):
            seen["names"] = set(jobs)
            return {}, {}
        with patch.object(compose, "HOURLY_CLAIM_ROOT", root), patch.object(compose, "parallel_collect", side_effect=capture), \
                patch.object(compose.subprocess, "Popen") as popen:
            compose.collect_hourly(args, "python3", "1", datetime.now(timezone.utc), [])
        popen.assert_not_called()
        return seen["names"]

    def test_no_claim_flag_registers_no_sampler(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertNotIn("usage", self.collected_job_names(None, self.make_root(tmp)))

    def test_live_unsent_claim_registers_the_sampler(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_root(tmp)
            (root / self.BUCKET).mkdir()
            self.assertIn("usage", self.collected_job_names(str(root / self.BUCKET), root))

    def test_posted_uncertain_missing_or_foreign_claims_never_register_the_sampler(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_root(tmp)
            posted = root / "2026-11-15:15"
            posted.mkdir()
            (posted / "receipt").write_text("OK ts=1.2 channel=C0ALZJHGE49\n")
            sent = root / "2026-11-15:14"
            sent.mkdir()
            (sent / "errors").write_text("")
            foreign = Path(tmp) / self.BUCKET
            foreign.mkdir()
            badname = root / "not-a-bucket"
            badname.mkdir()
            for claim in (posted, sent, root / "2026-11-15:13", foreign, badname):
                with self.subTest(claim=claim.name):
                    with patch.object(compose, "HOURLY_CLAIM_ROOT", root):
                        self.assertFalse(compose.usage_sample_claim_ok(str(claim)))
                    self.assertNotIn("usage", self.collected_job_names(str(claim), root))

    def test_job_itself_refuses_to_sample_without_a_live_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.make_root(tmp)
            failures = []
            with patch.object(compose, "HOURLY_CLAIM_ROOT", root), patch.object(compose.subprocess, "Popen") as popen:
                with self.assertRaises(RuntimeError):
                    compose.hourly_usage_job("python3", failures, str(root / self.BUCKET))()
                with self.assertRaises(RuntimeError):
                    compose.hourly_usage_job("python3", failures, None)()
            popen.assert_not_called()
            self.assertEqual(len(failures), 2)

    def test_sampler_is_the_only_popen_site_and_is_claim_guarded(self):
        text = SOURCE.read_text()
        self.assertEqual(text.count("USAGE_SNAPSHOT_SCRIPT)"), 1)
        self.assertEqual(text.count("hourly_usage_job("), 2)  # definition + the one guarded registration
        body = text.split("def hourly_usage_job", 1)[1].split("def read_hourly_usage", 1)[0]
        self.assertLess(body.index("usage_sample_claim_ok(claim)"), body.index("subprocess.Popen"))


MEMORY_SOURCE = Path(__file__).resolve().parents[1] / "pm/heartbeat/pm-claude-memory.py"
_mspec = importlib.util.spec_from_file_location("hourly_pm_claude_memory", MEMORY_SOURCE)
pm_memory = importlib.util.module_from_spec(_mspec)
_mspec.loader.exec_module(pm_memory)


class ActiveUsersFailureIsNamed(unittest.TestCase):
    """#16207: a failed live check names its reason and never shows an old count as current."""

    def test_child_failure_reason_table(self):
        cases = [  # (stdout, stderr, expected reason fragment)
            ('{"ops_error": "RuntimeError"}', "", "RuntimeError"),
            ('{"ops_error": "convex users export timed out"}', "warn", "convex users export timed out"),
            ("not json", "boom on stderr", "boom on stderr"),
            ("", "", ""),
        ]
        for stdout, stderr, want in cases:
            with self.subTest(stdout=stdout):
                proc = subprocess.CompletedProcess(["x"], 1, stdout=stdout, stderr=stderr)
                self.assertEqual(compose._child_failure_reason(proc), want)

    def test_transport_stdout_ops_error_reaches_failures(self):
        # The real child prints ops_error on STDOUT and exits 1, exactly like heartbeat-axiom.py.
        cmd = ["python3", "-c", "import sys; print('{\"ops_error\": \"convex export failed\"}'); sys.exit(1)"]
        failures = []
        self.assertIsNone(compose._run_json(cmd, failures, "active-users", 10))
        self.assertEqual(failures, ["active-users: rc=1 convex export failed"])

    def test_failed_active_job_never_falls_back_to_cache_and_row_names_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = {"count": 61, "non_scribie_count": 61, "users": []}
            (root / "active.json").write_text(json.dumps({"at": time.time() - 3600, "value": old}))
            def failing():
                raise compose.CollectorUnavailable("active-users: rc=1 convex export failed")
            values, stale = compose.parallel_collect({"active": failing}, cache_dir=root)
            self.assertEqual(values["active"], {"unavailable_reason": "active-users: rc=1 convex export failed"})
            self.assertNotIn("active", stale)
            lines, tldr = compose.active_users_block(values["active"], "1h")
            self.assertEqual(lines, ["*Active users (1h):* UNAVAILABLE (active-users: rc=1 convex export failed)"])
            self.assertNotIn("61", lines[0])
            self.assertEqual(tldr, "active users unavailable")

    def test_wall_cap_timeout_also_renders_unavailable_not_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "active.json").write_text(json.dumps({"at": time.time() - 60, "value": {"count": 9, "users": []}}))
            values, _ = compose.parallel_collect({"active": lambda: time.sleep(1)}, wall_cap=.05, cache_dir=root)
            self.assertEqual(values["active"], {"unavailable_reason": "timed out"})

    def test_good_active_job_still_passes_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = {"count": 3, "non_scribie_count": 3, "users": []}
            values, _ = compose.parallel_collect({"active": lambda: doc}, cache_dir=Path(tmp))
            self.assertEqual(values["active"], doc)


class ProxyAndRssSourcesSurvivePsBytes(unittest.TestCase):
    """#16208: ps output with a non-UTF-8 byte in another process's argv must not blank the lines."""

    def _shim_path(self, tmp):
        for name, body in (("ps", "printf '  PID ELAPSED COMMAND\\n  1 0 100 /sbin/launchd\\n  2 1 2048 odd-arg \\342\\n'"),
                           ("tmux", "exit 1")):
            f = Path(tmp) / name
            f.write_text("#!/bin/sh\n" + body + "\n")
            f.chmod(0o755)
        return tmp

    def test_proxy_helpers_decode_invalid_bytes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"PATH": self._shim_path(tmp) + ":/usr/bin:/bin"}):
            self.assertEqual(compose._proxy_live_processes(), {})  # decoded: no live px, but not None

    def test_rss_snapshot_reads_ps_with_invalid_bytes_and_names_failing_source(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"PATH": self._shim_path(tmp) + ":/usr/bin:/bin"}):
            snap = pm_memory.live_snapshot()
        self.assertEqual(snap["px"], [])  # ps decoded: px readable, none over the limit
        self.assertEqual(snap["why"].split(":")[0], "tmux")  # the PM pane read is what failed, and it is named

    def test_format_line_names_reason_never_bare_unavailable(self):
        cases = [  # (pm, px, why, must contain, must not equal)
            (None, None, "ps: ValueError", "unavailable (ps: ValueError)"),
            (None, [], "tmux: CalledProcessError", "PM unknown (tmux: CalledProcessError)"),
        ]
        for pm, px, why, want in cases:
            with self.subTest(why=why):
                self.assertIn(want, pm_memory.format_line(pm, px, "unknown", why))

    def test_proxies_block_names_failed_source(self):
        doc = {"unavailable_reason": "ps read failed"}
        self.assertEqual(compose.proxies_block(doc)[0], "*Proxies:* unavailable (ps read failed)")

    def test_read_proxies_collector_exception_names_its_type(self):
        def boom(_now):
            raise UnicodeDecodeError("utf-8", b"\\xe2", 0, 1, "invalid")
        doc = compose.read_proxies(datetime.now(timezone.utc), collect=boom)
        self.assertEqual(doc, {"unavailable_reason": "UnicodeDecodeError"})


if __name__ == "__main__":
    unittest.main()

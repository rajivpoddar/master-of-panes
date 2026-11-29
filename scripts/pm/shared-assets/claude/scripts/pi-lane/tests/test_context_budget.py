#!/usr/bin/env -S python3 -I
"""Tests for the pi-lane context budget (auto-compaction at ~70%) and the RESULT_END exit.

Run: python3 -I ~/.claude/scripts/pi-lane/tests/test_context_budget.py
Local PM tooling tests (stdlib only, fake pi fixture, no model relay, no Slack); not app vitest/pytest/tsc (rule 46 n/a).
Source: Rajiv C0ALZJHGE49 thread 1795918382.120129, ts 1795930813.639079.
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))
LANE = os.path.dirname(HERE)
SHIM = os.path.join(LANE, "claude")
FAKE = os.path.join(HERE, "fake_pi_compact.py")
MODEL = "pi/inkling-2-mini"
HEAD40 = "0123456789abcdef0123456789abcdef01234567"

_loader = importlib.machinery.SourceFileLoader("pi_lane_shim_cb", SHIM)
shim = importlib.util.module_from_spec(importlib.util.spec_from_loader("pi_lane_shim_cb", _loader))
_loader.exec_module(shim)


def run_lane(tc, scenario, extra_env=None, timeout=40):
    tmp = tempfile.mkdtemp(prefix="pi-budget-test.")
    tc.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    state, log = os.path.join(tmp, "state"), os.path.join(tmp, "fake.log")
    env = dict(os.environ, PROXY_PI_BIN=FAKE, PROXY_PI_STATE_DIR=state, FAKE_PI_LOG=log, FAKE_PI_SCENARIO=scenario)
    env.update(extra_env or {})
    p = subprocess.run([sys.executable, "-I", SHIM, "-p", "--name", "lane-budget", "--model", MODEL, "--resume", "sid"],
                       input="do the task", capture_output=True, text=True, env=env, timeout=timeout)
    events = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip()]
    cmds = []
    if os.path.exists(log):
        with open(log) as fh:
            cmds = [json.loads(ln) for ln in fh if ln.strip()]
    return p, events, cmds, state


class Helpers(unittest.TestCase):
    def test_settings_put_pi_check_at_70_percent_of_window(self):
        threshold, cfg = shim.compaction_settings(262144, 70)
        self.assertEqual(threshold, 183500)
        c = cfg["compaction"]
        self.assertTrue(c["enabled"])
        # pi compacts when context > window - reserveTokens
        self.assertEqual(262144 - c["reserveTokens"], threshold)

    def test_window_read_back_from_models_json(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with open(os.path.join(tmp, "models.json"), "w") as fh:
            json.dump(shim.models_json("http://x", "inkling-2-mini"), fh)
        self.assertEqual(shim.context_window_from_models(tmp, "inkling-2-mini"), 262144)
        self.assertEqual(shim.context_window_from_models(tmp, "other-model"), shim.DEFAULT_CONTEXT_WINDOW)

    def test_context_tokens_matches_pi_arithmetic(self):
        self.assertEqual(shim.context_tokens({"totalTokens": 99}), 99)
        self.assertEqual(shim.context_tokens({"input": 5, "output": 3, "cacheRead": 2, "cacheWrite": 1}), 11)
        self.assertEqual(shim.context_tokens(None), 0)

    def block_text(self, head=HEAD40, verdict="DONE", **over):
        data = {"lane": "lane-budget", "type": "t", "issue": None, "pr": None, "head": head, "verdict": verdict,
                "proof_links": [], "next_stage": None, "notes": "n"}
        data.update(over)
        return "x\nRESULT_BEGIN\n" + json.dumps(data) + "\nRESULT_END\n"

    def msg(self, text, stop="stop", tool=False, error=None):
        content = [{"type": "text", "text": text}]
        if tool:
            content.append({"type": "toolCall", "id": "t", "name": "bash", "arguments": {}})
        m = {"role": "assistant", "content": content, "stopReason": stop}
        if error:
            m["errorMessage"] = error
        return m

    def test_terminal_result_accepts_only_a_full_valid_terminal(self):
        got = shim.terminal_result(self.msg(self.block_text()), "lane-budget")
        self.assertEqual((got["verdict"], got["head"]), ("DONE", HEAD40))
        self.assertEqual(shim.terminal_result(self.msg(self.block_text(verdict="failed")), "lane-budget")["verdict"], "FAILED")

    def test_terminal_result_rejects_everything_else(self):
        bad = {
            "short head": self.msg(self.block_text(head="abc")),
            "non-hex 40-char head": self.msg(self.block_text(head="g" * 40)),
            "unknown verdict": self.msg(self.block_text(verdict="MAYBE")),
            "missing verdict": self.msg(self.block_text().replace('"verdict"', '"verdikt"')),
            "missing schema key": self.msg(self.block_text().replace('"notes"', '"notez"')),
            "template placeholder": self.msg('RESULT_BEGIN\n{"verdict": "<DONE|BLOCKED>", "p": [...]}\nRESULT_END'),
            "no block": self.msg("no block here"),
            "length stop": self.msg(self.block_text(), stop="length"),
            "error stop": self.msg(self.block_text(), stop="error", error="boom"),
            "aborted stop": self.msg(self.block_text(), stop="aborted"),
            "toolUse stop": self.msg(self.block_text(), stop="toolUse"),
            "tool call with stop": self.msg(self.block_text(), stop="stop", tool=True),
            "stop with errorMessage": self.msg(self.block_text(), stop="stop", error="late error"),
            "no stop reason": {"role": "assistant", "content": [{"type": "text", "text": self.block_text()}]},
        }
        for label, message in bad.items():
            with self.subTest(label):
                self.assertIsNone(shim.terminal_result(message, "lane-budget"))

    def test_terminal_result_off_when_validator_unavailable(self):
        saved = list(shim._NOTIFY)
        shim._NOTIFY[:] = [None]
        try:
            self.assertIsNone(shim.terminal_result(self.msg(self.block_text()), "lane-budget"))
        finally:
            shim._NOTIFY[:] = saved

    def test_terminal_marker_only_added_when_missing(self):
        blk = {"verdict": "HANDOFF", "notes": "next: qa"}
        text = 'RESULT_BEGIN\n{"verdict": "HANDOFF"}\nRESULT_END'
        out = shim.with_terminal_marker(text, blk)
        self.assertTrue(out.rstrip().splitlines()[-1].startswith("HANDOFF: next: qa"))
        done = text + "\nDONE: already"
        self.assertEqual(shim.with_terminal_marker(done, {"verdict": "DONE"}), done)
        self.assertTrue(shim.with_terminal_marker(text, {"verdict": "FAILED"}).rstrip().splitlines()[-1].startswith("BLOCKED:"))


class Lanes(unittest.TestCase):
    def test_settings_json_written_for_pi(self):
        p, _, _, state = run_lane(self, "placeholder")
        with open(os.path.join(state, "agent", "settings.json")) as fh:
            cfg = json.load(fh)["compaction"]
        self.assertTrue(cfg["enabled"])
        self.assertEqual(262144 - cfg["reserveTokens"], 183500)

    def test_compacts_mid_run_at_70_percent_then_continues(self):
        p, events, cmds, _ = run_lane(self, "compact")
        self.assertEqual(p.returncode, 0, p.stderr)
        kinds = [c["cmd"]["type"] for c in cmds if "cmd" in c]
        self.assertEqual(kinds, ["prompt", "compact", "prompt"])
        compact = [c["cmd"] for c in cmds if c.get("cmd", {}).get("type") == "compact"][0]
        self.assertIn("pushed commit", compact["customInstructions"])
        start = [e for e in events if e.get("type") == "pi_lane_compaction_start"]
        self.assertEqual(len(start), 1)
        self.assertEqual((start[0]["context_tokens"], start[0]["threshold"]), (190000, 183500))
        cont = [c["cmd"] for c in cmds if c.get("cmd", {}).get("type") == "prompt"][1]
        self.assertIn("auto-compacted", cont["message"])
        result = events[-1]
        self.assertEqual(result["type"], "result")
        self.assertFalse(result["is_error"])
        self.assertEqual(result["subtype"], "success")
        self.assertEqual(result["result"], "DONE after compaction")  # aborted message / early agent_end did not end the lane

    def test_no_compaction_below_threshold(self):
        # a 95% line (249k) is above every context the scenario reaches (max 190k)
        p, events, cmds, _ = run_lane(self, "compact", {"PROXY_PI_COMPACT_PCT": "95"})
        self.assertEqual(p.returncode, 0, p.stderr)
        kinds = [c["cmd"]["type"] for c in cmds if "cmd" in c]
        self.assertNotIn("compact", kinds)
        self.assertFalse([e for e in events if e.get("type") == "pi_lane_compaction_start"])

    def test_result_end_exits_rc0_with_full_text_and_marker(self):
        p, events, cmds, _ = run_lane(self, "resultend", timeout=20)  # the fake idles for an hour: only the shim can end it
        self.assertEqual(p.returncode, 0, p.stderr)
        result = events[-1]
        self.assertEqual(result["subtype"], "success")
        self.assertFalse(result["is_error"])
        self.assertIn('"verdict": "DONE"', result["result"])
        self.assertIn(HEAD40, result["result"])
        self.assertIn("RESULT_END", result["result"])
        self.assertTrue(result["result"].rstrip().splitlines()[-1].startswith("DONE: short lane ok"))
        # stopped exactly once: one shortcut event, one final result event, and the fake was killed (never saw stdin close)
        self.assertEqual(len([e for e in events if e.get("type") == "pi_lane_result_end"]), 1)
        self.assertEqual(len([e for e in events if e.get("type") == "result"]), 1)
        self.assertNotIn({"stdin_eof": True}, cmds)

    def test_invalid_or_nonterminal_results_never_trigger_the_shortcut(self):
        for scenario in ("bad_head", "bad_verdict", "length", "error", "tool_call"):
            with self.subTest(scenario):
                p, events, cmds, _ = run_lane(self, scenario, timeout=20)
                self.assertFalse([e for e in events if e.get("type") == "pi_lane_result_end"])
                self.assertIn({"stdin_eof": True}, cmds)  # the lane ended the normal way (agent_end), not by the shortcut kill
                self.assertEqual(len([e for e in events if e.get("type") == "result"]), 1)

    def test_placeholder_template_does_not_trigger_result_exit(self):
        p, events, _, _ = run_lane(self, "placeholder")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse([e for e in events if e.get("type") == "pi_lane_result_end"])
        self.assertTrue(events[-1]["result"].rstrip().endswith("DONE: template only"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

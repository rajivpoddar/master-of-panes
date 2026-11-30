"""Drive selection and the final primary guard without calling the router or tmux."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


LAUNCHER = (Path(__file__).resolve().parents[1] / "shared-assets/claude/scripts/proxy-agent.sh").read_text()


def function(name):
    start = LAUNCHER.index(f"\n{name}() {{") + 1
    end = LAUNCHER.index("\n}\n", start) + 2
    return LAUNCHER[start:end]


PRELUDE = "\n".join(map(function, (
    "proxy_agent_type_level", "proxy_agent_tier_models", "proxy_agent_is_judgment_lane",
    "proxy_agent_is_opus_id", "proxy_agent_opus_eligible", "proxy_agent_opus_room", "proxy_agent_pick_tier",
    "proxy_agent_claude_cap", "proxy_agent_pool_blocked", "proxy_agent_cap_exempt", "proxy_agent_router_identity",
    "proxy_agent_primary_pool_guard", "proxy_agent_select",
))) + "\n" + r'''
proxy_agent_pool_live() { case "$1" in opus) printf '%s\n' "$OPUS_LIVE";; claude) printf '%s\n' "$CLAUDE_LIVE";; *) echo 0;; esac; }
proxy_agent_inkling_eligible() { return 1; }
proxy_agent_unfenced_eligible() { return 0; }
proxy_agent_free_guard_refuses() { return 1; }
proxy_agent_codex_p0_only() { return 1; }
proxy_agent_is_unresolved_auto() { return 1; }
proxy_agent_is_deepseek_direct_id() { return 1; }
proxy_agent_is_emergency_muse() { [[ "$1" == muse-spark-1.3-contributor ]]; }
proxy_agent_emergency_open() { return 1; }
proxy_agent_sarvam_kimi_gated() { return 1; }
proxy_agent_is_opencode_id() { [[ "$1" == hy4-flash-free ]]; }
proxy_agent_is_sarvam_id() { [[ "$1" == sarvam-* ]]; }
proxy_agent_sub_usable() { return 0; }
proxy_agent_in_cooldown() { return 1; }
proxy_agent_burn_refused() { return 1; }
proxy_agent_burn_enforced() { return 1; }
proxy_agent_primary_burn_check() { return 0; }
proxy_agent_opencode_rotate() { printf '%s\n' "$1"; }
proxy_agent_sarvam_rotate() { printf '%s\n' "$1"; }
proxy_agent_opencode_record() { :; }
proxy_agent_sarvam_record() { :; }
resolve_model() { if [[ "$1" == opus ]]; then echo claude-opus-5-5; else printf '%s\n' "$1"; fi; }
TYPE="$1" ROLE_BRIEF="$2" MODEL="$3" MODEL_EXPLICIT=1 RUNG="$4" RESUME_NAME=""
rc=0; proxy_agent_select || rc=$?
printf '%s|%s|%s\n' "$rc" "$MODEL" "${OPUS_MODEL:-}"
'''


class SessionRouting(unittest.TestCase):
    def select(self, role, brief, model="auto", rung="", opus_live=0, claude_live=0, cap=4):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = home / ".claude/state"
            state.mkdir(parents=True)
            (state / "proxy-caps.env").write_text(f"CLAUDE_PROXY_CAP={cap}\n")
            path = home / "brief.md"
            path.write_text(brief)
            env = {"HOME": str(home), "PATH": os.environ["PATH"], "PROXY_AGENT_DRY_RUN": "1",
                   "CLAUDE_PROXY_CAP": "4", "ULTRA_PROXY_CAP": "0", "HY4_PROXY_CAP": "0",
                   "OPUS_LIVE": str(opus_live), "CLAUDE_LIVE": str(claude_live)}
            result = subprocess.run(["/bin/bash", "-c", PRELUDE, "test", role, str(path), model, rung],
                                    env=env, text=True, capture_output=True, check=True)
            return result.stdout.strip().split("|"), result.stderr

    def test_only_p0_p1_lockout_builders_get_opus(self):
        for priority, stream in (("P0", "lockout"), ("P1", "lockout")):
            with self.subTest(priority=priority, stream=stream):
                got, _ = self.select("hd-builder", f"PRIORITY: {priority}\nWORKSTREAM: {stream}\n")
                self.assertEqual(got, ["0", "claude-opus-5-5", "claude-sonnet-5-5"])
        for role, brief in (("hd-builder", "PRIORITY: P1\nWORKSTREAM: save-path\n"),
                            ("hd-builder", "PRIORITY: P1\nUnrelated text about save-path."),
                            ("hd-builder", "PRIORITY: P2\nWORKSTREAM: lockout\n"),
                            ("hd-planner", "PRIORITY: P0\nWORKSTREAM: lockout\n"),
                            ("hd-proof-qa", "PRIORITY: P1\nWORKSTREAM: save-path\n")):
            with self.subTest(role=role, brief=brief):
                got, err = self.select(role, brief, "opus")
                self.assertEqual(got[0], "2")
                self.assertIn("opus_reserved", err)

    def test_two_live_opus_choose_sonnet_for_auto_and_an_opus_pin(self):
        for model in ("auto", "opus"):
            got, _ = self.select("hd-builder", "PRIORITY: P1\nWORKSTREAM: lockout\n", model=model,
                                 opus_live=2, claude_live=2)
            self.assertEqual(got[:2], ["0", "claude-sonnet-5-5"])

    def test_proof_and_admission_use_sonnet_then_codex(self):
        for role, rung, codex in (("hd-proof-qa", "", "gpt-6.1-terra"),
                                  ("hd-proof-qa", "2", "gpt-6.2-sol"),
                                  ("pm-admission-reviewer", "", "gpt-6.2-sol")):
            with self.subTest(role=role, rung=rung):
                self.assertEqual(self.select(role, "", rung=rung)[0][1], "claude-sonnet-5-5")
                self.assertEqual(self.select(role, "", rung=rung, cap=2, claude_live=2)[0][1], codex)

    def test_planner_keeps_fable_first_without_opus(self):
        got, _ = self.select("hd-planner", "")
        self.assertEqual(got[:2], ["0", "claude-fable-5-2"])

    def test_hourly_hold_wins_over_stale_environment_for_explicit_sonnet(self):
        for role in ("hd-builder", "pm-admission-reviewer"):
            got, err = self.select(role, "", model="claude-sonnet-5-5", cap=0)
            self.assertEqual(got[0], "77")
            self.assertIn("claude pool_cap", err)

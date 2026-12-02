"""Sarvam TF measured estimate: attribution by REGISTERED ROUTE ONLY (bare upstream ids from foreign-provider lanes
never count), per-completion usage summed once across continuations (cumulative snapshots counted once per session),
each completion placed by its OWN timestamp (never the transcript mtime), verified lane usage x published rates
(separate cached rate), UNAVAILABLE with a reason instead of an invented zero (empty/malformed usage, unknown
invocation boundary, unrecoverable time), balance kept separate.

Structural, not inventory-pinned (rule 60): route tables are discovered from `su.ROUTES` and the launcher, never copied.

Run by path (the launcher tests do the same): python3 -I ~/.claude/scripts/cost/tests/test_sarvam_usage.py
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("sarvam_usage", HERE.parent / "sarvam-usage.py")
su = importlib.util.module_from_spec(spec)
spec.loader.exec_module(su)

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)  # 17:30 IST, month 2026-11
GLM = "sarvam-glm-5.3"
BANNED_WORDING = ("lower bound", "upper bound", "≤", "floor")


def fmt(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ts(minutes_ago: float) -> str:
    return fmt(NOW - timedelta(minutes=minutes_ago))


def init(model):
    return json.dumps({"type": "system", "subtype": "init", "model": model, "session_id": "s-1"}, separators=(",", ":"))


def asst(msg_id, model, minutes_ago=5, inp=0, out=0, kind="assistant", text=None, when=None, session_id="s-1"):
    """An assistant event. Real Sarvam lanes print the UPSTREAM id here and a placeholder usage (output_tokens 0).

    `when` (a datetime) overrides `minutes_ago`; `session_id` is the lane's session (the key a result is bound by)."""
    message = {"id": msg_id, "model": model, "usage": {"input_tokens": inp, "output_tokens": out}}
    if text:
        message["content"] = [{"type": "text", "text": text}]
    event = {"type": kind, "message": message, "timestamp": fmt(when) if when is not None else ts(minutes_ago)}
    if session_id is not None:
        event["session_id"] = session_id
    return json.dumps(event, separators=(",", ":"))


def counters(tokens):
    tokens = tuple(tokens) + (0,) * (4 - len(tokens))
    return {"inputTokens": tokens[0], "cacheReadInputTokens": tokens[1], "outputTokens": tokens[2],
            "cacheCreationInputTokens": tokens[3]}


def result(uuid=None, since_last=None, session_id="s-1", **by_model):
    """A result event. by_model: model-key -> (inputTokens, cacheRead, outputTokens[, cacheCreation]).

    `since_last` (dict of the same shape) writes `model_usage_since_last_result`, the per-completion delta the real
    harness emits; without it the event carries only the cumulative `modelUsage` (the older shape). `session_id` is
    the invocation key the real harness stamps on every result of a session (None omits it).
    """
    usage = {}
    for key, tokens in by_model.items():
        tokens = tuple(tokens) + (0,) * (4 - len(tokens))
        usage[key.replace("_", "-") if key.startswith("sarvam") else key] = {
            "inputTokens": tokens[0], "cacheReadInputTokens": tokens[1], "outputTokens": tokens[2],
            "cacheCreationInputTokens": tokens[3]}
    event = {"type": "result", "subtype": "success", "modelUsage": usage}
    if session_id is not None:
        event["session_id"] = session_id
    if uuid is not None:
        event["uuid"] = uuid
        event["result_index"] = 0
    if since_last is not None:
        deltas = {}
        for key, tokens in since_last.items():
            tokens = tuple(tokens) + (0,) * (4 - len(tokens))
            deltas[key.replace("_", "-") if key.startswith("sarvam") else key] = {
                "inputTokens": tokens[0], "cacheReadInputTokens": tokens[1], "outputTokens": tokens[2],
                "cacheCreationInputTokens": tokens[3]}
        event["model_usage_since_last_result"] = deltas
    return json.dumps(event, separators=(",", ":"))


def raw_result(uuid, usage, session_id="s-1", **extra):
    """A result event with a hand-built usage object (empty, partial or malformed), as the harness could write one."""
    event = {"type": "result", "subtype": "success", "session_id": session_id, "uuid": uuid, "result_index": 0,
             "modelUsage": usage, "model_usage_since_last_result": usage, **extra}
    return json.dumps(event, separators=(",", ":"))


def priced(alias, in_tok=0, cached=0, out_tok=0):
    rate_in, rate_cached, rate_out = su.ROUTES[alias]["price"]
    return (in_tok * rate_in + cached * rate_cached + out_tok * rate_out) / 1e6


class Sandbox(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "lanes"
        self.root.mkdir()
        self.ledger = Path(self._tmp.name) / "state" / "ledger.jsonl"
        self.caps = Path(self._tmp.name) / "proxy-caps.env"

    def lane(self, stem, *events, launch_alias=None, minutes_ago=5, mtime=None):
        """A lane transcript (+ optional LAUNCH manifest) whose mtime is the lane's last write (`mtime` overrides)."""
        path = self.root / f"{stem}.jsonl"
        path.write_text("\n".join(events) + "\n")
        stamp = mtime.timestamp() if mtime is not None else NOW.timestamp() - minutes_ago * 60
        os.utime(path, (stamp, stamp))
        if launch_alias is not None:
            (self.root / f"{stem}.log").write_text(
                f"[2026-11-23T11:00:00Z] LAUNCH name=proxy-{stem} ISSUE:1 PR:2 model_alias={launch_alias} "
                f"model_id={launch_alias} MODE:dev\nother noise\n")
        return path

    def sarvam_lane(self, stem, alias=GLM, usage=(1_000_000, 0, 0), minutes_ago=5, with_result=True,
                    completions=None):
        """A lane shaped like the real ones: init prints the alias, messages print the upstream id.

        `completions` (list of (uuid, delta[, minutes_ago]) tuples) shapes a multi-completion continuation lane; each
        completion is preceded by its own stamped message and carries `modelUsage` = the running cumulative and
        `model_usage_since_last_result` = its own delta, exactly as the launcher appends them.
        """
        upstream = su.ROUTES[alias]["upstream"]
        events = [init(alias), asst(f"{stem}-1", upstream, minutes_ago, inp=123456), asst(f"{stem}-2", upstream, minutes_ago)]
        if with_result:
            if completions is None:
                events.append(result(uuid=f"{stem}-r0", since_last={alias.replace("-", "_"): usage},
                                     **{alias.replace("-", "_"): usage}))
            else:
                cumulative = [0, 0, 0]
                for uuid, delta, *when in completions:
                    cumulative = [c + d for c, d in zip(cumulative, tuple(delta) + (0,) * (3 - len(delta)))]
                    key = alias.replace("-", "_")
                    events.append(asst(f"{stem}-c{uuid}", upstream, when[0] if when else minutes_ago))
                    events.append(result(uuid=uuid, since_last={key: delta}, **{key: tuple(cumulative)}))
        return self.lane(stem, *events, launch_alias=alias, minutes_ago=minutes_ago)

    def run_collect(self, environ=None, record=False, now=NOW, **kw):
        return su.collect(now, self.root, self.ledger, self.caps, environ if environ is not None else {},
                          record=record, **kw)


class Attribution(Sandbox):
    def test_upstream_id_lane_is_attributed_through_its_registered_route(self):
        # A REGISTERED Sarvam lane whose events print the upstream id: attributed through the manifest route.
        self.sarvam_lane("a", GLM, usage=(1_000_000, 0, 0))
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 1)
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 1_000_000), places=9)

    def test_foreign_provider_glm_lane_counts_zero_for_sarvam(self):
        # The CTO's control: a GLM lane routed via OpenCode. Its manifest alias is `glm-5.3` (NOT the registered
        # alias), its events print `glm-5.3`, and even a result whose modelUsage key is Sarvam's own upstream id
        # must count ZERO for Sarvam: no registered route, no attribution.
        upstream = su.ROUTES[GLM]["upstream"]  # "glm5.3": the id Sarvam's route maps, which must not help OpenCode
        foreign = upstream.replace("glm", "glm-")  # "glm-5.3": a lookalike foreign alias
        self.assertNotIn(foreign, su.ROUTES)
        events = [init(foreign), asst("m1", foreign, inp=9_000_000),
                  result(**{foreign: (9_000_000, 0, 9_000_000)}),
                  result(**{upstream: (9_000_000, 0, 9_000_000)})]  # bare upstream id in usage: still refused
        self.lane("a", *events, launch_alias=foreign)
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertEqual(out["summary"]["used_inr"], 0.0)
        self.assertEqual(out["foreign_usage_lanes"], 1)
        self.assertIn("no registered Sarvam route", out["line"])

    def test_foreign_lane_manifest_glmm53_style_bare_upstream_id_is_not_a_route(self):
        # The CTO's named failure: a lane manifest that logs the BARE upstream id (`glm5.3`) is a lane routed to
        # another provider as far as attribution can prove; its usage must not be counted as Sarvam.
        upstream = su.ROUTES[GLM]["upstream"]
        self.lane("a", init(upstream), asst("m1", upstream, inp=5_000_000),
                  result(**{upstream: (5_000_000, 0, 5_000_000)}), launch_alias=upstream)
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertEqual(out["summary"]["used_inr"], 0.0)
        self.assertEqual(out["unattributed_lanes"], 0)
        self.assertEqual(out["foreign_usage_lanes"], 1)  # loudly refused, never a silent zero

    def test_manifest_route_attributes_even_when_the_init_alias_is_missing(self):
        upstream = su.ROUTES[GLM]["upstream"]
        self.lane("a", asst("m1", upstream), result(**{upstream: (2_000_000, 0, 0)}), launch_alias=GLM)
        self.assertAlmostEqual(self.run_collect()["summary"]["used_inr"], priced(GLM, 2_000_000), places=9)

    def test_alias_lookalike_that_is_not_a_registered_route_is_not_counted(self):
        # `glm-5.3` (a different, non-Sarvam gateway alias) must never match upstream `glm5.3`.
        lookalike = su.ROUTES[GLM]["upstream"].replace("glm", "glm-")
        self.assertNotIn(lookalike, su.ROUTES)
        self.assertNotIn(lookalike, su.UPSTREAM_ALIAS)
        self.lane("a", init(lookalike), asst("m1", lookalike, inp=9_000_000), result(**{lookalike: (9_000_000, 0, 9_000_000)}),
                  launch_alias=lookalike)
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertEqual(out["unattributed_lanes"], 0)  # not a Sarvam lane at all, so nothing to flag either

    def test_other_models_and_text_mentions_are_not_counted(self):
        self.lane("a", init("claude-sonnet-5-5"),
                  asst("m1", "claude-sonnet-5-5", text=f'the "model":"{GLM}" alias', inp=9_000_000),
                  asst("m2", su.ROUTES[GLM]["upstream"], kind="user"),
                  result(**{"claude-sonnet-5-5": (9_000_000, 0, 9_000_000)}), launch_alias="claude-sonnet-5-5")
        self.assertEqual(self.run_collect()["summary"]["priced_lanes"], 0)

    def test_every_registered_route_resolves_by_alias_and_by_upstream_id(self):
        for alias, route in su.ROUTES.items():
            self.assertEqual(su.resolve_route(alias), alias)
            self.assertEqual(su.resolve_route(route["upstream"]), alias)
        self.assertIsNone(su.resolve_route("claude-sonnet-5-5"))
        self.assertIsNone(su.resolve_route(None))

    def test_router_suffix_on_model_usage_key_is_priced_and_unknown_key_stays_unverified(self):
        # V2 --model 'sarvam-glm-5.3(high)' keeps the suffix on the result modelUsage key.
        # Stripping it (proxy_pools.identity) prices the lane; an unknown key still does not.
        suffixed = GLM + "(high)"
        bracketed = GLM + "[1m]"
        self.assertEqual(su.resolve_route(suffixed), GLM)
        self.assertEqual(su.resolve_route(bracketed), GLM)
        self.assertIsNone(su.resolve_route("not-a-model(high)"))
        upstream = su.ROUTES[GLM]["upstream"]
        usage = counters((1_000_000, 0, 0))
        self.lane("priced", init(suffixed), asst("p1", upstream),
                  raw_result("priced-r0", {suffixed: usage}), launch_alias=suffixed)
        out = self.run_collect()
        self.assertEqual(out["unattributed_lanes"], 0)
        self.assertEqual(out["unverified_lanes"], 0)
        self.assertEqual(out["summary"]["priced_lanes"], 1)
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 1_000_000), places=9)
        seed = (NOW - timedelta(hours=2)).timestamp()
        spent = su.seed_spend(seed, NOW.timestamp(), root=self.root, ledger=self.ledger)
        self.assertAlmostEqual(spent, priced(GLM, 1_000_000), places=9)
        # Unknown after the same strip: the lane was requested, usage does not price, spend stays unverified.
        self.lane("unknown", init(GLM), asst("u1", upstream),
                  raw_result("unknown-r0", {"not-a-model(high)": usage}), launch_alias=GLM)
        unknown = self.run_collect()
        self.assertEqual(unknown["summary"]["priced_lanes"], 1)  # only the suffixed lane
        self.assertEqual(unknown["unverified_lanes"], 1)
        self.assertIsNone(su.seed_spend(seed, NOW.timestamp(), root=self.root, ledger=self.ledger))

    def test_scan_lane_route_comes_from_registered_aliases_only(self):
        # Structural: upstream ids never make a lane Sarvam; only a registered alias in the manifest or init does.
        # A self-named upstream (sarvam-105b) is the one legal overlap: it is itself a registered alias.
        for alias, route in su.ROUTES.items():
            self.assertEqual(su.scan_lane(alias, b"")["route"], alias)
            if route["upstream"] == alias:
                continue
            self.assertIsNone(su.scan_lane(route["upstream"], b"")["route"])

    def test_unregistered_sarvam_alias_is_flagged_unattributed_never_zero(self):
        self.lane("a", init("sarvam-newmodel-9"), asst("m1", "newmodel9", inp=1000),
                  result(**{"sarvam-newmodel-9": (5_000_000, 0, 5_000_000)}), launch_alias="sarvam-newmodel-9")
        out = self.run_collect()
        self.assertEqual(out["unattributed_lanes"], 1)
        self.assertTrue(out["line"].startswith("Sarvam TF: measured estimate UNAVAILABLE"), out["line"])
        self.assertIn("sarvam-newmodel-9", out["line"])
        self.assertNotIn("₹0.00", out["line"])


class Continuations(Sandbox):
    """The launcher appends continuation results to the same lane transcript; each result is one completion."""

    def test_three_completions_are_summed_not_maxed(self):
        # The CTO's live case: one lane, three result records. modelUsage is the running cumulative; the deltas are
        # each completion's own usage and must SUM to the final cumulative (per-field maxima would drop two of them).
        deltas = [(321395, 6850560, 19381), (2892, 415744, 375), (13098, 1404928, 949)]
        self.sarvam_lane("lane", completions=[(f"r{i}", d) for i, d in enumerate(deltas)])
        out = self.run_collect()
        want_in = sum(d[0] for d in deltas)
        want_cached = sum(d[1] for d in deltas)
        want_out = sum(d[2] for d in deltas)
        self.assertEqual(out["summary"]["priced_lanes"], 3)
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, want_in, want_cached, want_out), places=6)

    def test_a_reinvoked_lane_whose_counter_resets_is_never_dropped_by_a_max(self):
        # A re-invocation RESETS the cumulative counter; per-field maxima would silently drop the second run's
        # smaller numbers. Per-completion deltas keep both invocations.
        first = (3_000_000, 0, 0)
        second = (1_000_000, 0, 0)  # smaller than first: a max-based merge would lose it
        events = [init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]),
                  result(uuid="r0", since_last={GLM.replace("-", "_"): first}, **{GLM.replace("-", "_"): first}),
                  asst("m2", su.ROUTES[GLM]["upstream"]),
                  result(uuid="r1", since_last={GLM.replace("-", "_"): second}, **{GLM.replace("-", "_"): second})]
        self.lane("a", *events, launch_alias=GLM)
        self.assertAlmostEqual(self.run_collect()["summary"]["used_inr"], priced(GLM, 4_000_000), places=6)

    def test_duplicate_result_uuid_across_rescans_is_counted_once(self):
        # The same result uuid seen again (a re-scan past the watermark, or a repeated event) is the same row id:
        # merged by max, never summed twice.
        deltas = [(1_000_000, 0, 0), (2_000_000, 0, 0)]
        self.sarvam_lane("a", completions=[(f"r{i}", d) for i, d in enumerate(deltas)])
        first = self.run_collect(record=True)
        self.assertAlmostEqual(first["summary"]["used_inr"], priced(GLM, 3_000_000), places=6)
        again = self.run_collect()  # unchanged file, still inside the overlap window: re-read, same uuids
        self.assertAlmostEqual(again["summary"]["used_inr"], priced(GLM, 3_000_000), places=6)
        self.assertEqual(again["summary"]["priced_lanes"], 2)

    def test_two_lanes_with_the_same_result_uuid_stay_separate_rows(self):
        # Row ids are lane-stem + route + result uuid, so a uuid colliding across lanes does not merge them.
        for stem in ("laneA", "laneB"):
            self.sarvam_lane(stem, completions=[("same-uuid", (1_000_000, 0, 0))])
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 2)
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 2_000_000), places=6)

    def test_cumulative_snapshots_with_distinct_uuids_count_once_per_invocation(self):
        # The CTO's case at 58a2c73: results that carry ONLY cumulative modelUsage, each with its own result uuid and
        # its own assistant id. Snapshots 1M then 2M are ONE invocation whose true cumulative is 2M: counting each
        # snapshot (or each uuid/assistant-id basis) as a separate row billed 3M.
        key = GLM.replace("-", "_")
        self.lane("a", init(GLM),
                  asst("base-1", su.ROUTES[GLM]["upstream"]),
                  result(uuid="u1", **{key: (1_000_000, 0, 0)}),
                  asst("base-2", su.ROUTES[GLM]["upstream"]),
                  result(uuid="u2", **{key: (2_000_000, 0, 0)}),
                  launch_alias=GLM)
        out = self.run_collect()
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 2_000_000), places=6)
        self.assertEqual(out["summary"]["tokens"]["in"], 2_000_000)

    def test_repeated_cumulative_snapshot_adds_nothing(self):
        key = GLM.replace("-", "_")
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]),
                  result(uuid="u1", **{key: (1_000_000, 0, 0)}), asst("m2", su.ROUTES[GLM]["upstream"]),
                  result(uuid="u2", **{key: (1_000_000, 0, 0)}), launch_alias=GLM)
        self.assertAlmostEqual(self.run_collect()["summary"]["used_inr"], priced(GLM, 1_000_000), places=6)

    def test_cumulative_snapshot_after_per_completion_deltas_counts_only_the_growth(self):
        # since_last results already counted 1M; a later snapshot-only result at cumulative 3M adds just the 2M growth.
        key = GLM.replace("-", "_")
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]),
                  result(uuid="r0", since_last={key: (1_000_000, 0, 0)}, **{key: (1_000_000, 0, 0)}),
                  asst("m2", su.ROUTES[GLM]["upstream"]), result(uuid="r1", **{key: (3_000_000, 0, 0)}),
                  launch_alias=GLM)
        self.assertAlmostEqual(self.run_collect()["summary"]["used_inr"], priced(GLM, 3_000_000), places=6)

    def test_cumulative_counter_going_backwards_is_unknown_boundary_and_never_summed(self):
        # 2M then 500k: a reset or a foreign counter. The boundary is unknown, so the 500k is UNAVAILABLE and
        # reported, never added (the old reading billed 2.5M) and never guessed to be a fresh invocation.
        key = GLM.replace("-", "_")
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]),
                  result(uuid="u1", **{key: (2_000_000, 0, 0)}), asst("m2", su.ROUTES[GLM]["upstream"]),
                  result(uuid="u2", **{key: (500_000, 0, 0)}), launch_alias=GLM)
        out = self.run_collect()
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 2_000_000), places=6)
        self.assertEqual(out["unbounded_lanes"], 1)
        self.assertIn("unknown invocation boundary", out["line"])
        self.assertIn("never summed", out["line"])

    def test_cumulative_only_result_with_no_session_id_is_unavailable_never_counted(self):
        key = GLM.replace("-", "_")
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]),
                  result(uuid="u1", session_id=None, **{key: (4_000_000, 0, 0)}), launch_alias=GLM)
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertEqual(out["unbounded_lanes"], 1)
        self.assertFalse(out["available"])
        self.assertTrue(out["line"].startswith("Sarvam TF: measured estimate UNAVAILABLE"), out["line"])
        self.assertNotIn("₹0.00", out["line"])

    def test_two_sessions_in_one_lane_are_separate_invocations(self):
        key = GLM.replace("-", "_")
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"], session_id="s-1"),
                  result(uuid="u1", session_id="s-1", **{key: (1_000_000, 0, 0)}),
                  asst("m2", su.ROUTES[GLM]["upstream"], session_id="s-2"),
                  result(uuid="u2", session_id="s-2", **{key: (500_000, 0, 0)}), launch_alias=GLM)
        self.assertAlmostEqual(self.run_collect()["summary"]["used_inr"], priced(GLM, 1_500_000), places=6)

    def test_result_usage_from_a_foreign_lane_without_since_last_is_refused_too(self):
        upstream = su.ROUTES[GLM]["upstream"]
        foreign = upstream.replace("glm", "glm-")
        self.lane("a", init(foreign), asst("m1", foreign), result(**{upstream: (1_000_000, 0, 0)}),
                  launch_alias=foreign)
        out = self.run_collect()
        self.assertEqual(out["summary"]["used_inr"], 0.0)
        self.assertEqual(out["foreign_usage_lanes"], 1)


class CostMath(Sandbox):
    def test_separate_cached_input_rate_and_cache_writes_billed_as_input(self):
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]),
                  result(**{GLM.replace("-", "_"): (1_000_000, 2_000_000, 100_000, 500_000)}), launch_alias=GLM)
        got = self.run_collect()["summary"]["used_inr"]
        rate_in, rate_cached, rate_out = su.ROUTES[GLM]["price"]
        self.assertLess(rate_cached, rate_in)  # cached input really is priced separately
        want = (1_500_000 * rate_in + 2_000_000 * rate_cached + 100_000 * rate_out) / 1e6
        self.assertAlmostEqual(got, want, places=9)

    def test_every_priced_route_uses_its_own_row_and_unpriced_routes_are_never_costed(self):
        for i, alias in enumerate(sorted(su.ROUTES)):
            self.sarvam_lane(f"lane{i}", alias, usage=(1_000_000, 1_000_000, 1_000_000))
        out = self.run_collect()
        want = sum(sum(route["price"]) for route in su.ROUTES.values() if route["price"])
        self.assertAlmostEqual(out["summary"]["used_inr"], want, places=6)
        self.assertEqual(set(out["summary"]["unpriced"]), {a for a, r in su.ROUTES.items() if r["price"] is None})

    def test_assistant_message_usage_is_never_priced(self):
        # Per-message usage on Sarvam routes is a placeholder (prompt size, output 0): only result usage is trusted.
        self.sarvam_lane("a", with_result=False)
        out = self.run_collect()
        self.assertEqual(out["summary"]["used_inr"], 0.0)
        self.assertEqual(out["summary"]["priced_lanes"], 0)

    def test_result_usage_dedupes_on_result_uuid_not_summed_across_repeats(self):
        # The same completion (same result uuid, same delta) written twice in one file is one row: max merge.
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]),
                  result(uuid="dup", since_last={GLM.replace("-", "_"): (1_000_000, 0, 0)},
                         **{GLM.replace("-", "_"): (1_000_000, 0, 0)}),
                  result(uuid="dup", since_last={GLM.replace("-", "_"): (1_000_000, 0, 0)},
                         **{GLM.replace("-", "_"): (1_000_000, 0, 0)}),
                  launch_alias=GLM)
        self.assertAlmostEqual(self.run_collect()["summary"]["used_inr"], priced(GLM, 1_000_000), places=9)

    def test_previous_month_excluded(self):
        self.sarvam_lane("old", usage=(1_000_000, 0, 0), minutes_ago=60 * 24 * 30)  # 30 days back: October
        self.sarvam_lane("new", usage=(1_000_000, 0, 0), minutes_ago=10)
        self.assertAlmostEqual(self.run_collect()["summary"]["used_inr"], priced(GLM, 1_000_000), places=6)

    def test_a_recently_written_lane_does_not_pull_its_old_completions_into_this_month(self):
        # The transcript was written to a minute ago, but its only completion happened in October: the completion's
        # own time places it, never the file mtime (the 58a2c73 reading billed it to this month).
        self.sarvam_lane("a", completions=[("r0", (1_000_000, 0, 0), 60 * 24 * 30)])
        os.utime(self.root / "a.jsonl", (NOW.timestamp() - 60, NOW.timestamp() - 60))
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertEqual(out["summary"]["used_inr"], 0.0)

    def test_one_continued_lane_spans_the_burn_window_and_the_ist_month_boundary(self):
        # ONE lane (one session, the transcript's mtime = now) holds four completions across both boundaries. Placed by
        # mtime (the 58a2c73 reading) all four would land at "now". Each must land in its own window and month instead.
        now = datetime(2026, 12, 1, 5, 30, tzinfo=timezone.utc)  # 11:00 IST Dec 1: IST month 2026-12, window cutoff 02:30Z
        key = GLM.replace("-", "_")
        upstream = su.ROUTES[GLM]["upstream"]
        marks = [("c0", datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)),   # 23:30 IST Nov 30: LAST month
                 ("c1", datetime(2026, 11, 30, 18, 45, tzinfo=timezone.utc)),  # 00:15 IST Dec 1: this month, outside 3h
                 ("c2", datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)),     # inside the 3h window
                 ("c3", datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc))]     # inside the 3h window
        events = [init(GLM)]
        for count, (uuid, when) in enumerate(marks, 1):
            events.append(asst(f"m-{uuid}", upstream, when=when))
            events.append(result(uuid=uuid, since_last={key: (1_000_000, 0, 0)}, **{key: (count * 1_000_000, 0, 0)}))
        self.lane("a", *events, launch_alias=GLM, mtime=now)
        out = self.run_collect(now=now)
        self.assertEqual(out["summary"]["month"], "2026-12")
        self.assertEqual(out["summary"]["priced_lanes"], 3)  # c0 belongs to November
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 3_000_000), places=6)
        self.assertAlmostEqual(out["summary"]["window_inr"], priced(GLM, 2_000_000), places=6)  # c2 and c3 only
        self.assertEqual(out["summary"]["untimed"], {})
        self.assertIn(f"burn {su._inr(priced(GLM, 2_000_000) / 3)}/h (3h avg)", out["line"])

    def test_the_result_records_own_timestamp_wins_over_the_preceding_message(self):
        usage = {GLM: {"inputTokens": 1_000_000, "cacheReadInputTokens": 0, "outputTokens": 0,
                       "cacheCreationInputTokens": 0}}
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"], minutes_ago=5),
                  raw_result("r0", usage, timestamp=ts(60 * 4)), launch_alias=GLM)
        out = self.run_collect()
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 1_000_000), places=6)
        self.assertEqual(out["summary"]["window_inr"], 0.0)  # 4h ago: this month, outside the 3h window

    def test_burn_is_trailing_window_average(self):
        cheap = "sarvam-105b"
        self.sarvam_lane("in", cheap, usage=(3_000_000, 0, 0), minutes_ago=60)       # inside 3h
        self.sarvam_lane("out", cheap, usage=(9_000_000, 0, 0), minutes_ago=60 * 5)  # 5h ago: month only
        out = self.run_collect()
        self.assertAlmostEqual(out["summary"]["window_inr"], priced(cheap, 3_000_000), places=6)
        self.assertIn(f"burn {su._inr(priced(cheap, 3_000_000) / 3)}/h (3h avg)", out["line"])


class Unavailable(Sandbox):
    def test_pending_lane_only_is_unavailable_not_zero(self):
        self.sarvam_lane("a", with_result=False)  # in flight, or killed before it wrote a result
        out = self.run_collect()
        self.assertFalse(out["available"])
        self.assertTrue(out["line"].startswith("Sarvam TF: measured estimate UNAVAILABLE"), out["line"])
        self.assertIn("without verified usage yet", out["line"])
        self.assertNotRegex(out["line"], r"₹\d+\.\d\d this month")

    def test_pending_lane_beside_a_verified_one_is_noted_and_never_costed(self):
        self.sarvam_lane("done", usage=(1_000_000, 0, 0))
        self.sarvam_lane("running", with_result=False)
        out = self.run_collect()
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 1_000_000), places=6)
        self.assertIn("1 lane on " + GLM + " without verified usage yet", out["line"])
        self.assertIn("burn n/a (in-flight lanes report usage when they end)", out["line"])

    def test_unpriced_route_alone_is_unavailable_and_named(self):
        unpriced = next(a for a, r in su.ROUTES.items() if r["price"] is None)
        self.sarvam_lane("k", unpriced, usage=(5_000_000, 0, 5_000_000))
        out = self.run_collect()
        self.assertFalse(out["available"])
        self.assertIn("measured estimate UNAVAILABLE", out["line"])
        self.assertIn(f"{unpriced} x1 lane", out["line"])
        self.assertEqual(out["summary"]["used_inr"], 0.0)

    def test_zero_sarvam_lanes_is_an_explicit_measured_zero_not_a_silent_one(self):
        self.lane("c", init("claude-sonnet-5-5"), asst("m1", "claude-sonnet-5-5"),
                  result(**{"claude-sonnet-5-5": (1000, 0, 100)}), launch_alias="claude-sonnet-5-5")
        out = self.run_collect()
        self.assertIn("₹0.00 this month (ex-GST; no Sarvam lane usage found in 1 transcripts scanned)", out["line"])

    def test_no_transcripts_and_no_ledger_is_unavailable_with_reason(self):
        self.root = self.root / "missing"
        out = self.run_collect()
        self.assertFalse(out["available"])
        self.assertTrue(out["line"].startswith("Sarvam TF: UNAVAILABLE (lane transcripts unreadable"))
        self.assertNotRegex(out["line"], r"₹\d")

    def test_empty_transcript_dir_and_no_ledger_is_unavailable_not_zero(self):
        out = self.run_collect()
        self.assertIn("measured estimate UNAVAILABLE (no lane transcripts in range and no ledger", out["line"])

    def test_failed_scan_on_stale_ledger_keeps_month_total_but_burn_is_unavailable(self):
        self.ledger.parent.mkdir(parents=True)
        old = NOW - timedelta(hours=10)
        row = {"v": su.SCHEMA, "id": "a:" + GLM, "ts": ts(60 * 11), "route": GLM, "in": 1_000_000, "cin": 0, "out": 0}
        self.ledger.write_text(json.dumps(row) + "\n" + json.dumps({"v": su.SCHEMA, "scan_at": old.timestamp()}) + "\n")
        self.root = self.root / "missing"
        out = self.run_collect()
        self.assertTrue(out["available"])
        self.assertIn("burn n/a (no lane-transcript scan in the last 3h)", out["line"])
        self.assertIn(f"₹{priced(GLM, 1_000_000):,.2f} this month", out["line"])

    def test_deadline_hit_marks_partial_and_burn_unavailable(self):
        self.sarvam_lane("a")
        out = self.run_collect(deadline_s=-1.0)
        self.assertIn("partial scan (deadline)", out["line"])

    def test_no_output_ever_claims_a_bound_or_floor(self):
        outputs = []
        self.sarvam_lane("a", usage=(1_000_000, 500_000, 1000))
        outputs.append(self.run_collect({su.ALLOWANCE_KEY: "500"})["line"])
        outputs.append(self.run_collect()["line"])
        self.sarvam_lane("p", with_result=False)
        outputs.append(self.run_collect({su.ALLOWANCE_KEY: "500"})["line"])
        for line in outputs:
            self.assertTrue(line.startswith("Sarvam TF: measured estimate"), line)
            for word in BANNED_WORDING:
                self.assertNotIn(word, line.lower(), line)
        self.assertNotIn("lower bound", su.__doc__.lower())

    def test_line_keeps_the_prefix_the_heartbeat_consumer_requires(self):
        consumer = HERE.parents[1] / "pm" / "heartbeat" / "heartbeat-compose.py"
        if not consumer.exists():
            self.skipTest("consumer not deployed beside the collector")
        self.assertIn('startswith("Sarvam TF:")', consumer.read_text())
        self.sarvam_lane("a")
        for line in (self.run_collect()["line"], self.run_collect(deadline_s=-1.0)["line"]):
            self.assertTrue(line.startswith("Sarvam TF:"), line)
            self.assertNotIn("\n", line)


class Allowance(Sandbox):
    """The provider balance is a separate figure: UNAVAILABLE until the operator sets an allowance."""

    def test_unset_allowance_leaves_provider_balance_unavailable_and_separate(self):
        self.sarvam_lane("a", usage=(1_000_000, 0, 0))
        line = self.run_collect()["line"]
        self.assertIn("provider balance UNAVAILABLE (no operator allowance set)", line)
        self.assertNotIn("₹500", line)
        self.assertIn(f"₹{priced(GLM, 1_000_000):,.2f} this month", line)  # the estimate itself is unaffected

    def test_env_allowance_is_labelled_an_allowance_not_a_provider_reading(self):
        self.sarvam_lane("a", usage=(1_000_000, 0, 0))
        line = self.run_collect({su.ALLOWANCE_KEY: "500"})["line"]
        left = 500 - priced(GLM, 1_000_000)
        self.assertIn(f"balance vs operator allowance ₹{left:,.2f} of ₹500.00", line)
        self.assertIn("not a provider reading", line)
        self.assertNotIn("provider balance UNAVAILABLE", line)

    def test_allowance_balance_is_unavailable_when_the_estimate_is(self):
        self.sarvam_lane("a", with_result=False)
        line = self.run_collect({su.ALLOWANCE_KEY: "500"})["line"]
        self.assertIn("balance vs operator allowance ₹500.00 UNAVAILABLE (measured estimate unavailable)", line)

    def test_caps_file_value_used_and_unterminated_last_line_ignored(self):
        self.sarvam_lane("a")  # the allowance balance is only computed against an available estimate
        self.caps.write_text(f"OTHER=1\n{su.ALLOWANCE_KEY}=250\n")
        self.assertIn("of ₹250.00", self.run_collect()["line"])
        self.caps.write_text(f"{su.ALLOWANCE_KEY}=250")  # no trailing newline: the launcher's read loop skips it too
        self.assertIn("provider balance UNAVAILABLE (no operator allowance set)", self.run_collect()["line"])

    def test_env_wins_over_caps_file(self):
        self.sarvam_lane("a")
        self.caps.write_text(f"{su.ALLOWANCE_KEY}=250\n")
        self.assertIn("of ₹900.00", self.run_collect({su.ALLOWANCE_KEY: "900"})["line"])

    def test_invalid_allowance_is_unavailable_with_reason(self):
        for bad in ("abc", "0", "-5", "1e3"):
            line = self.run_collect({su.ALLOWANCE_KEY: bad})["line"]
            self.assertIn("provider balance UNAVAILABLE (allowance invalid in env SARVAM_TF_ALLOWANCE_INR)", line, bad)

    def test_overspend_clamps_allowance_balance_at_zero(self):
        self.sarvam_lane("a", usage=(1_000_000, 0, 0))
        self.assertIn("balance vs operator allowance ₹0.00 of ₹100.00", self.run_collect({su.ALLOWANCE_KEY: "100"})["line"])


class Ledger(Sandbox):
    def ledger_rows(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines() if line.strip()]

    def test_read_only_run_writes_nothing(self):
        self.sarvam_lane("a")
        self.run_collect()
        self.assertFalse(self.ledger.exists())

    def test_record_makes_month_total_survive_transcript_loss_without_double_count(self):
        self.sarvam_lane("a", usage=(1_000_000, 0, 0))
        first = self.run_collect(record=True)
        self.assertEqual(first["recorded"], 1)
        for path in self.root.iterdir():
            path.unlink()
        gone = self.run_collect()
        self.assertAlmostEqual(gone["summary"]["used_inr"], priced(GLM, 1_000_000), places=6)
        # The same lane reappearing, recent enough to be re-read past the watermark, is the same row id.
        self.sarvam_lane("a", usage=(1_000_000, 0, 0), minutes_ago=1)
        again = self.run_collect(record=True)
        self.assertAlmostEqual(again["summary"]["used_inr"], priced(GLM, 1_000_000), places=6)

    def test_rows_and_watermark_carry_the_current_schema(self):
        self.sarvam_lane("a")
        self.run_collect(record=True)
        rows = self.ledger_rows()
        self.assertTrue(rows and all(row["v"] == su.SCHEMA for row in rows))
        self.assertTrue(any("scan_at" in row for row in rows))
        usage_rows = [row for row in rows if "id" in row]
        self.assertEqual({row["route"] for row in usage_rows}, {GLM})
        self.assertTrue(all({"in", "cin", "out", "ts"} <= set(row) for row in usage_rows))

    def test_pending_lane_is_never_recorded(self):
        self.sarvam_lane("running", with_result=False)
        out = self.run_collect(record=True)
        self.assertEqual(out["recorded"], 0)
        self.assertEqual([row for row in self.ledger_rows() if "id" in row], [])

    def test_a_lane_that_gains_a_new_completion_between_scans_adds_only_the_new_row(self):
        # Scan 1 sees one completion; scan 2 re-reads the grown file: the first row dedupes by its result uuid and
        # only the second completion's row is new usage.
        self.sarvam_lane("a", completions=[("r0", (1_000_000, 0, 0))])
        self.run_collect(record=True)  # watermark = NOW; later scans only re-read files changed within its overlap
        self.sarvam_lane("a", completions=[("r0", (1_000_000, 0, 0)), ("r1", (2_000_000, 0, 0))], minutes_ago=1)
        out = self.run_collect(record=True)
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 3_000_000), places=6)
        self.assertEqual(out["new_rows"], 1)

    def test_unversioned_torn_or_foreign_ledger_lines_are_ignored(self):
        self.ledger.parent.mkdir(parents=True)
        legacy = {"id": "gw-1", "ts": ts(5), "model": GLM, "in": 1_000_000, "out": 0}  # old per-message row, no "v"
        inflated = {"v": su.SCHEMA - 1, "id": "a:" + GLM + ":r0", "ts": ts(5), "route": GLM, "in": 30_000_000,
                    "cin": 0, "out": 0}  # a mtime-stamped, double-counted row from the previous schema: never reused
        self.ledger.write_text(json.dumps(legacy) + "\n" + json.dumps(inflated) + '\n{"id":"gw-2","ts"\n[1]\n')
        out = self.run_collect()
        self.assertEqual(out["summary"]["used_inr"], 0.0)
        self.assertEqual(out["summary"]["priced_lanes"], 0)

    def test_current_watermark_limits_rescans_but_an_older_or_unversioned_one_forces_a_full_month_rescan(self):
        self.sarvam_lane("old", usage=(1_000_000, 0, 0), minutes_ago=60)
        self.ledger.parent.mkdir(parents=True)
        mark = NOW.timestamp() - 60  # scanned a minute ago
        self.ledger.write_text(json.dumps({"v": su.SCHEMA, "scan_at": mark}) + "\n")
        self.assertEqual(self.run_collect()["summary"]["priced_lanes"], 0)  # predates the watermark: not reread
        for stale in ({"v": su.SCHEMA - 1, "scan_at": mark}, {"scan_at": mark}):
            self.ledger.write_text(json.dumps(stale) + "\n")
            self.assertEqual(self.run_collect()["summary"]["priced_lanes"], 1)  # older/unversioned watermark: rescan


class TrustedTime(Sandbox):
    """A completion with no recoverable timestamp is never placed by guesswork (never the transcript mtime)."""

    def untimed_lane(self, stem, minutes_ago, alias=GLM):
        key = alias.replace("-", "_")
        usage = (1_000_000, 0, 0)
        # No assistant/user event of the result's session precedes it, so its own time cannot be recovered.
        return self.lane(stem, init(alias), result(uuid=f"{stem}-r0", since_last={key: usage}, **{key: usage}),
                         launch_alias=alias, minutes_ago=minutes_ago)

    def test_untimed_completion_makes_month_and_burn_unavailable_never_a_guess(self):
        self.untimed_lane("a", minutes_ago=10)  # last written 10 minutes ago: it could be inside the burn window
        out = self.run_collect()
        self.assertEqual(out["summary"]["untimed"], {GLM: 1})
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertFalse(out["available"])
        self.assertIn("measured estimate UNAVAILABLE (1 completion on " + GLM + " with no recoverable per-completion "
                      "timestamp", out["line"])
        self.assertIn("burn n/a (completion times unrecoverable)", out["line"])
        self.assertNotRegex(out["line"], r"₹\d")

    def test_untimed_completion_last_written_before_the_window_keeps_burn_available(self):
        cheap = "sarvam-105b"
        self.sarvam_lane("in", cheap, usage=(3_000_000, 0, 0), minutes_ago=60)  # timed, inside the window
        self.untimed_lane("old", minutes_ago=60 * 5)  # untimed, last written 5h ago: cannot be in the 3h window
        out = self.run_collect()
        self.assertEqual(out["summary"]["untimed"], {GLM: 1})
        self.assertEqual(out["summary"]["untimed_recent"], 0)
        self.assertIn("measured estimate UNAVAILABLE", out["line"])  # month-to-date still needs that completion's time
        self.assertIn(f"burn {su._inr(priced(cheap, 3_000_000) / 3)}/h (3h avg)", out["line"])

    def test_an_untimed_row_last_written_in_another_month_is_not_this_months(self):
        row = {"id": "x", "ts": None, "route": GLM, "in": 1_000_000, "cin": 0, "out": 0, "seen": "2026-10-30T10:00:00Z"}
        summary = su.summarize({"x": row}, NOW, 3.0)
        self.assertEqual((summary["untimed"], summary["used_inr"], summary["priced_lanes"]), ({}, 0.0, 0))
        current = dict(row, seen=fmt(NOW - timedelta(minutes=30)))
        summary = su.summarize({"x": current}, NOW, 3.0)
        self.assertEqual((summary["untimed"], summary["untimed_recent"], summary["used_inr"]), ({GLM: 1}, 1, 0.0))

    def test_a_later_result_never_borrows_a_message_time_already_used_by_an_earlier_one(self):
        key = GLM.replace("-", "_")
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"], minutes_ago=5),
                  result(uuid="r0", since_last={key: (1_000_000, 0, 0)}, **{key: (1_000_000, 0, 0)}),
                  result(uuid="r1", since_last={key: (1_000_000, 0, 0)}, **{key: (2_000_000, 0, 0)}),
                  launch_alias=GLM)
        out = self.run_collect()
        self.assertEqual(out["summary"]["priced_lanes"], 1)  # r0 is timed by m1
        self.assertEqual(out["summary"]["untimed"], {GLM: 1})  # r1 has no time of its own
        self.assertFalse(out["available"])

    def test_untimed_row_is_recorded_with_its_upper_bound_and_no_invented_time(self):
        self.untimed_lane("a", minutes_ago=10)
        self.run_collect(record=True)
        usage_rows = [json.loads(line) for line in self.ledger.read_text().splitlines() if '"id"' in line]
        self.assertEqual(len(usage_rows), 1)
        self.assertIsNone(usage_rows[0]["ts"])
        self.assertEqual(usage_rows[0]["seen"], ts(10).replace(".000Z", "Z"))


class UnverifiedUsage(Sandbox):
    """Empty or malformed result usage is unverified (excluded and reported), never a priced zero row."""

    def test_empty_usage_result_is_reported_unverified_not_a_zero_priced_row(self):
        self.lane("a", init(GLM), asst("m1", su.ROUTES[GLM]["upstream"]), raw_result("r0", {}), launch_alias=GLM)
        out = self.run_collect(record=True)
        self.assertEqual(out["malformed_lanes"], 1)
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertEqual(out["recorded"], 0)  # nothing written as a zero row
        self.assertFalse(out["available"])
        self.assertTrue(out["line"].startswith("Sarvam TF: measured estimate UNAVAILABLE"), out["line"])
        self.assertIn("reported empty or malformed usage counters; excluded as unverified (not counted as zero)",
                      out["line"])
        self.assertNotIn("₹0.00", out["line"])
        self.assertEqual([line for line in self.ledger.read_text().splitlines() if '"id"' in line], [])

    def test_empty_usage_beside_a_real_completion_counts_only_the_real_one_and_flags_the_gap(self):
        key = GLM.replace("-", "_")
        upstream = su.ROUTES[GLM]["upstream"]
        self.lane("a", init(GLM), asst("m1", upstream),
                  result(uuid="c0", since_last={key: (1_000_000, 0, 0)}, **{key: (1_000_000, 0, 0)}),
                  asst("m2", upstream), raw_result("c1", {}), launch_alias=GLM)
        out = self.run_collect()
        self.assertAlmostEqual(out["summary"]["used_inr"], priced(GLM, 1_000_000), places=6)
        self.assertEqual(out["malformed_lanes"], 1)
        self.assertIn("reported empty or malformed usage counters", out["line"])
        self.assertIn("burn n/a (some lane usage is unavailable)", out["line"])

    def test_missing_partial_or_malformed_counters_are_excluded_and_reported(self):
        full = {"inputTokens": 1_000_000, "cacheReadInputTokens": 0, "outputTokens": 0, "cacheCreationInputTokens": 0}
        bad_usages = {
            "missing-counters": {"inputTokens": 1_000_000},
            "string-counter": dict(full, inputTokens="1000000"),
            "negative-counter": dict(full, outputTokens=-5),
            "float-counter": dict(full, cacheReadInputTokens=1.5),
            "bool-counter": dict(full, inputTokens=True),
            "null-counter": dict(full, outputTokens=None),
            "not-an-object": "1000000",
        }
        for stem, bad in bad_usages.items():
            self.lane(stem, init(GLM), asst(f"{stem}-m", su.ROUTES[GLM]["upstream"]),
                      raw_result(f"{stem}-r", {GLM: bad}), launch_alias=GLM)
        out = self.run_collect()
        self.assertEqual(out["malformed_lanes"], len(bad_usages))
        self.assertEqual(out["summary"]["priced_lanes"], 0)
        self.assertEqual(out["summary"]["used_inr"], 0.0)
        self.assertFalse(out["available"])

    def test_counters_helper_accepts_only_four_present_non_negative_integers(self):
        full = {"inputTokens": 10, "cacheReadInputTokens": 20, "outputTokens": 30, "cacheCreationInputTokens": 5}
        self.assertEqual(su._counters(full), [15, 20, 30])  # cache writes billed as input
        self.assertIsNone(su._counters({}))
        self.assertIsNone(su._counters(None))
        for key in full:
            self.assertIsNone(su._counters({k: v for k, v in full.items() if k != key}), key)


class Reconcile(Sandbox):
    def test_reconcile_backs_up_then_drops_pre_current_lines_and_tombstones(self):
        self.ledger.parent.mkdir(parents=True)
        inflated = {"v": su.SCHEMA - 1, "id": "a:" + GLM + ":r0", "ts": ts(5), "route": GLM, "in": 30_000_000,
                    "cin": 0, "out": 0}
        current = {"v": su.SCHEMA, "id": "b:" + GLM + ":r1", "ts": ts(5), "route": GLM, "in": 1_000_000, "cin": 0,
                   "out": 0}
        original = "\n".join([json.dumps({"scan_at": 123.0}), json.dumps(inflated), '{"torn"', json.dumps(current)]) + "\n"
        self.ledger.write_text(original)
        report = su.reconcile_ledger(self.ledger, NOW)
        self.assertTrue(report["reconciled"])
        self.assertEqual((report["dropped"], report["kept"]), (3, 1))
        self.assertEqual(Path(report["backup"]).read_text(), original)  # the untouched original is kept
        lines = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual(lines[0], current)
        self.assertEqual(lines[-1]["tombstone"]["dropped_lines"], 3)
        self.assertEqual(lines[-1]["tombstone"]["backup"], Path(report["backup"]).name)
        rows, watermark, exists = su.read_ledger(self.ledger)
        self.assertEqual((set(rows), watermark, exists), ({current["id"]}, None, True))  # the inflated total is gone

    def test_reconcile_is_idempotent_and_a_missing_ledger_is_not_an_error(self):
        self.assertEqual(su.reconcile_ledger(self.ledger, NOW)["reason"], "no ledger")
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_text(json.dumps({"scan_at": 1.0}) + "\n")
        self.assertTrue(su.reconcile_ledger(self.ledger, NOW)["reconciled"])
        self.assertEqual(su.reconcile_ledger(self.ledger, NOW)["reason"], "already current")
        self.assertEqual(len(list(self.ledger.parent.glob("ledger.jsonl.bak-*"))), 1)

    def test_cli_reconcile_prints_the_report_and_never_runs_a_scan(self):
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_text(json.dumps({"scan_at": 1.0}) + "\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = su.main(["--reconcile-ledger", "--ledger", str(self.ledger), "--now", fmt(NOW),
                            "--transcripts", str(self.root)])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual((report["reconciled"], report["dropped"]), (True, 1))


class FinalRoundProbe(Sandbox):
    """CTO 4th REVISE probe: month boundary, timestamped-result then untimed-result, next hourly with an open gap.

    Run alone: python3 -I tests/test_sarvam_usage.py FinalRoundProbe -v
    """

    UP = su.ROUTES[GLM]["upstream"]
    BOUNDARY = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)  # 00:30 IST on Dec 1: window 21:30 IST Nov 30 -> now

    def million(self, uuid, when=None):
        """A result event worth 1M GLM input tokens (126 rupees), with its own timestamp when `when` is given."""
        extra = {"timestamp": fmt(when)} if when is not None else {}
        return raw_result(uuid, {GLM: counters((1_000_000, 0, 0))}, **extra)

    def boundary_lanes(self):
        nov = self.BOUNDARY - timedelta(hours=2)  # 22:30 IST Nov 30: inside the window, in the previous month
        dec1, dec2 = self.BOUNDARY - timedelta(minutes=20), self.BOUNDARY - timedelta(minutes=10)
        self.lane("nov", init(GLM), asst("n1", self.UP, when=nov - timedelta(minutes=1)), self.million("rn", nov),
                  launch_alias=GLM, mtime=nov)
        self.lane("dec", init(GLM), asst("d1", self.UP, when=dec1 - timedelta(minutes=1)), self.million("r1", dec1),
                  asst("d2", self.UP, when=dec2 - timedelta(minutes=1)), self.million("r2", dec2),
                  launch_alias=GLM, mtime=dec2)

    # 1. The month filter and the trailing-window filter are separate questions.
    def test_bootstrap_scan_reaches_back_across_the_month_boundary(self):
        self.boundary_lanes()
        out = self.run_collect(now=self.BOUNDARY)  # no ledger: the source scan itself must reach the November lane
        self.assertAlmostEqual(out["summary"]["window_inr"], 3 * priced(GLM, 1_000_000), places=6)  # 378: Nov + Dec
        self.assertAlmostEqual(out["summary"]["used_inr"], 2 * priced(GLM, 1_000_000), places=6)  # month: Dec only
        self.assertIn(f"burn ₹{3 * priced(GLM, 1_000_000) / 3:,.2f}/h (3h avg)", out["line"])

    def test_last_months_ledger_rows_still_count_in_the_window_but_not_the_month(self):
        nov = self.BOUNDARY - timedelta(hours=2)
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_text(
            json.dumps({"v": su.SCHEMA, "id": f"nov:{GLM}:rn", "ts": su._iso(nov), "route": GLM, "in": 1_000_000,
                        "cin": 0, "out": 0}) + "\n"
            + json.dumps({"v": su.SCHEMA, "scan_at": (self.BOUNDARY - timedelta(hours=1)).timestamp()}) + "\n")
        self.boundary_lanes()  # the November lane is older than the watermark, so only the ledger can supply it
        out = self.run_collect(now=self.BOUNDARY)
        self.assertAlmostEqual(out["summary"]["window_inr"], 3 * priced(GLM, 1_000_000), places=6)
        self.assertAlmostEqual(out["summary"]["used_inr"], 2 * priced(GLM, 1_000_000), places=6)

    def test_untimed_row_last_written_last_month_blocks_the_burn_not_month_to_date(self):
        stamp = self.BOUNDARY - timedelta(hours=1)  # last write 23:30 IST Nov 30, no recoverable completion time
        rows = {f"u:{GLM}:r": {"id": f"u:{GLM}:r", "ts": None, "route": GLM, "in": 1_000_000, "cin": 0, "out": 0,
                               "seen": su._iso(stamp)}}
        summary = su.summarize(rows, self.BOUNDARY, 3.0)
        self.assertEqual((summary["untimed"], summary["untimed_recent"]), ({}, 1))

    # 2. A result that carries its own timestamp still consumes the earlier message's time.
    def test_timestamped_result_consumes_the_message_stamp_so_the_next_untimed_result_stays_untimed(self):
        first, own = NOW - timedelta(minutes=50), NOW - timedelta(minutes=30)
        events = [init(GLM), asst("m1", self.UP, when=first), self.million("r1", own), self.million("r2")]
        lane = su.scan_lane(GLM, ("\n".join(events) + "\n").encode())
        by_uuid = {res["uuid"]: res["ts"] for res in lane["results"]}
        self.assertEqual(by_uuid["r1"], su._iso(own))
        self.assertIsNone(by_uuid["r2"])  # not the first message's time, which would place it before r1
        self.lane("a", *events, launch_alias=GLM)
        out = self.run_collect()
        self.assertEqual(out["summary"]["untimed"], {GLM: 1})
        self.assertIn("UNAVAILABLE (1 completion on sarvam-glm-5.3 with no recoverable per-completion timestamp",
                      out["line"])

    def test_a_new_message_after_the_timestamped_result_is_a_fresh_witness_for_the_next_one(self):
        own, later = NOW - timedelta(minutes=30), NOW - timedelta(minutes=20)
        events = [init(GLM), asst("m1", self.UP, when=NOW - timedelta(minutes=50)), self.million("r1", own),
                  asst("m2", self.UP, when=later), self.million("r2")]
        lane = su.scan_lane(GLM, ("\n".join(events) + "\n").encode())
        self.assertEqual({res["uuid"]: res["ts"] for res in lane["results"]}, {"r1": su._iso(own), "r2": su._iso(later)})

    # 3. A gap outlives the scan that saw it, for as long as the interval it affects.
    def hourly(self, hours, **kw):
        return self.run_collect(now=NOW + timedelta(hours=hours), record=True, **kw)

    def test_unresolved_malformed_gap_survives_the_watermark_into_the_next_hourly_scans(self):
        self.sarvam_lane("ok", usage=(1_000_000, 0, 0), minutes_ago=40)  # a real completion keeps the estimate available
        key = GLM.replace("-", "_")
        self.lane("gap", init(GLM), asst("g1", self.UP, when=NOW - timedelta(minutes=40)),
                  result(uuid="g-r0", since_last={key: (1_000_000, 0, 0)}, **{key: (1_000_000, 0, 0)}),
                  asst("g2", self.UP, when=NOW - timedelta(minutes=36)),
                  raw_result("g-r1", {}, timestamp=fmt(NOW - timedelta(minutes=35))), launch_alias=GLM, minutes_ago=30)
        first = self.hourly(0)
        self.assertIn("burn n/a (some lane usage is unavailable)", first["line"])
        for hours in (1, 2):  # the unchanged lane is now older than the watermark: no scan re-reads it
            out = self.hourly(hours)
            self.assertEqual(out["files_scanned"], 0, hours)
            self.assertIn("burn n/a (some lane usage is unavailable)", out["line"], hours)
            self.assertEqual(out["gaps"]["window"]["malformed"], 1)
        out = self.hourly(4)  # the completion the gap belongs to has left the trailing window
        self.assertNotIn("burn n/a", out["line"])
        self.assertEqual((out["gaps"]["window"]["malformed"], out["gaps"]["month"]["malformed"]), (0, 1))
        self.assertIn("reported empty or malformed usage counters", out["line"])  # still disclosed for the month

    def test_in_flight_gap_is_recorded_then_resolved_when_the_lane_reports_usage(self):
        self.sarvam_lane("ok", usage=(1_000_000, 0, 0), minutes_ago=40)
        flight = [init(GLM), asst("f1", self.UP, when=NOW - timedelta(minutes=20))]
        self.lane("fly", *flight, launch_alias=GLM, minutes_ago=20)
        self.assertIn("burn n/a (in-flight lanes report usage when they end)", self.hourly(0)["line"])
        ended = NOW + timedelta(minutes=10)
        self.lane("fly", *flight, self.million("f-r", ended), launch_alias=GLM, mtime=ended)
        out = self.hourly(1)
        self.assertNotIn("burn n/a", out["line"])
        self.assertEqual(out["gaps"]["window"]["unverified"], 0)
        gap_lines = [json.loads(line)["gap"] for line in self.ledger.read_text().splitlines() if '"gap"' in line]
        self.assertEqual([g["kinds"] for g in gap_lines if g["lane"] == "fly"], [{"unverified": {GLM: None}}, {}])
        persisted: dict = {}
        su.read_ledger(self.ledger, persisted)
        self.assertEqual(persisted, {})


class Backfill(Sandbox):
    """The --backfill-gaps flag (one-shot, MoP main): a full re-scan that records a lane's gap the incremental
    watermark no longer reaches. It persists gap state only -- never invents a row and never moves the watermark
    -- so the next hourly, which still skips that lane, reports its gap and keeps the burn n/a while it is in range.

    Run alone: python3 -I tests/test_sarvam_usage.py Backfill -v
    """

    def _seed(self, minutes_ago):
        """A ledger seeded with a watermark `minutes_ago`, plus one already-verified lane, so the malformed lane
        below (older than the watermark) is skipped by the next hourly -- exactly the state a fresh install leaves
        before the gap-persistence code, or a lane that first appears after a scan's watermark has advanced."""
        self.ledger.parent.mkdir(parents=True)
        self.ledger.write_text(
            json.dumps({"v": su.SCHEMA, "id": "ok:sarvam-105b:r0", "ts": su._iso(NOW - timedelta(minutes=40)),
                        "route": "sarvam-105b", "in": 1_000_000, "cin": 0, "out": 0}) + "\n"
            + json.dumps({"v": su.SCHEMA, "scan_at": int((NOW - timedelta(minutes=minutes_ago)).timestamp())}) + "\n")

    def rows(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines() if '"id"' in line]

    def gap_lanes(self):
        return {json.loads(line)["gap"]["lane"]: json.loads(line)["gap"]["kinds"]
                for line in self.ledger.read_text().splitlines() if '"gap"' in line}

    WITNESS = NOW - timedelta(minutes=35)  # the malformed completion's own time (the only witness in its lane)

    def _gap_lane(self):
        """A malformed-only lane: no assistant events (an `asst` message with no verified result would open a
        competing UNVERIFIED gap and flip the burn wording), just the empty-usage result with its own timestamp."""
        self.lane("gap", init(GLM), raw_result("g-r1", {}, timestamp=fmt(self.WITNESS)),
                  launch_alias=GLM, minutes_ago=30)

    # 1. A malformed lane older than the watermark is skipped by the next hourly; the gap is NOT recorded.
    def test_next_hourly_skips_a_lane_older_than_the_watermark_and_records_no_gap(self):
        self.sarvam_lane("ok", usage=(1_000_000, 0, 0), minutes_ago=40)  # available estimate
        self._gap_lane()
        self._seed(10)  # watermark 10 min old: the 30-min-old malformed lane is skipped

        later = self.run_collect(now=NOW + timedelta(minutes=10))
        self.assertEqual(later["files_scanned"], 0)
        self.assertEqual(later["malformed_lanes"], 0)
        self.assertEqual(self.gap_lanes(), {}, "the malformed lane's gap was never recorded by the skipped scan")

    # 2. --backfill-gaps re-scans the full window, records that lane's gap, and invents NO row and NO watermark.
    def test_backfill_records_the_gap_without_inventing_a_row_or_watermark(self):
        self.sarvam_lane("ok", usage=(1_000_000, 0, 0), minutes_ago=40)
        self._gap_lane()
        self._seed(10)
        before_rows = self.rows()
        before_wm = su.read_ledger(self.ledger)[1]

        filled = self.run_collect(now=NOW + timedelta(minutes=10), backfill=True)
        self.assertEqual(filled["malformed_lanes"], 1)
        self.assertEqual(filled["backfilled"], 1)
        self.assertEqual(filled["recorded"], 0, "backfill writes no usage rows -- the read will still read UNAVAILABLE")
        # No row was invented or added: the malformed lane's empty usage is NOT a priced/zero row.
        self.assertEqual(self.rows(), before_rows)
        # The watermark is untouched: the next --record run is not pushed out of this lane.
        self.assertEqual(su.read_ledger(self.ledger)[1], before_wm)
        self.assertEqual(self.gap_lanes(), {"gap": {"malformed": {GLM: su._iso(self.WITNESS)}}})

    # 3. After backfill, the next hourly STILL sees the gap via persisted state, even though it still skips the lane.
    def test_next_hourly_still_sees_the_gap_after_backfill_and_burn_stays_n_a_while_in_range(self):
        self.sarvam_lane("ok", usage=(1_000_000, 0, 0), minutes_ago=40)
        self._gap_lane()
        self._seed(10)
        self.run_collect(now=NOW + timedelta(minutes=10), backfill=True)
        later = self.run_collect(now=NOW + timedelta(minutes=20))
        self.assertEqual(later["files_scanned"], 0)  # it still cannot see the file
        self.assertEqual(later["gaps"]["window"]["malformed"], 1)  # but the persisted gap is reported
        self.assertIn("burn n/a (some lane usage is unavailable)", later["line"])
        self.assertEqual(later["summary"]["priced_lanes"], 1)  # the ok lane still carries the estimate

    # 4. A backfill never re-opens a burn window: a second run rewrites the same state, backfilled == 0.
    def test_backfill_is_idempotent_and_never_reopens_the_burn_window(self):
        self.sarvam_lane("ok", usage=(1_000_000, 0, 0), minutes_ago=40)
        self._gap_lane()
        self._seed(10)
        self.run_collect(now=NOW + timedelta(minutes=10), backfill=True)
        second = self.run_collect(now=NOW + timedelta(minutes=15), backfill=True)
        self.assertEqual(second["backfilled"], 0, "the lane's gap was already recorded")
        self.assertEqual(second["malformed_lanes"], 1)
        self.assertEqual(self.gap_lanes(), {"gap": {"malformed": {GLM: su._iso(self.WITNESS)}}})

    # 5. A lane that resolved (its malformed completion was actually a reported, now-verified completion) records an
    #    EMPTY kinds so the next hourly drops it -- backfill records what the lane currently is, no more, no less.
    def test_backfill_records_a_resolved_lane_as_empty_kinds(self):
        self.sarvam_lane("ok", usage=(1_000_000, 0, 0), minutes_ago=40)
        # A lane whose malformed result is followed by a real completion: it has NO gap now.
        key = GLM.replace("-", "_")
        self.lane("clean", init(GLM), asst("c1", su.ROUTES[GLM]["upstream"], when=NOW - timedelta(minutes=40)),
                  result(uuid="c-r0", since_last={key: (500, 0, 0)}, **{key: (500, 0, 0)}),
                  launch_alias=GLM, minutes_ago=30)
        self._seed(10)
        filled = self.run_collect(now=NOW + timedelta(minutes=10), backfill=True)
        # No lane has a gap, so backfill records nothing new and reports nothing to backfill.
        self.assertEqual(filled["backfilled"], 0)
        self.assertEqual(self.gap_lanes(), {})


class LauncherWiring(unittest.TestCase):
    """Structural, no hand-kept list (rule 60): every Sarvam alias the launcher can route to has a registered route."""

    @staticmethod
    def launcher_text():
        return (HERE.parents[1] / "proxy-agent.sh").read_text()

    def test_every_launcher_ring_alias_has_a_registered_priced_route(self):
        ring = re.search(r'^PROXY_AGENT_SARVAM_RING="([^"]+)"', self.launcher_text(), re.M)
        self.assertIsNotNone(ring, "launcher no longer defines PROXY_AGENT_SARVAM_RING")
        aliases = ring.group(1).split()
        self.assertTrue(aliases)
        for alias in aliases:
            self.assertIn(alias, su.ROUTES, f"{alias} is routable but unregistered: its usage would be unattributed")
            self.assertIsNotNone(su.ROUTES[alias]["price"], f"{alias} is routable but has no published price")

    def test_every_sarvam_alias_in_launcher_tiers_has_a_registered_route(self):
        ids = set()
        for tier in re.findall(r'\bmodels="([^"]+)"', self.launcher_text()):  # discovered from the tier lists
            ids |= {m for m in tier.split() if m.startswith(su.ALIAS_PREFIX)}
        self.assertTrue(ids, "no sarvam-* ids found in launcher tier lists")
        self.assertEqual({i for i in ids if i not in su.ROUTES}, set())
        # Provisioned Throughput (billed by capacity, not tokens) is the one allowed unpriced route, with that reason.
        self.assertLessEqual({a for a in ids if su.ROUTES[a]["price"] is None}, {"sarvam-kimi-k3"})

    def test_route_table_is_self_consistent(self):
        self.assertEqual(len(su.UPSTREAM_ALIAS), len(su.ROUTES), "two aliases share one upstream id")
        for alias, route in su.ROUTES.items():
            self.assertTrue(alias.startswith(su.ALIAS_PREFIX), alias)
            # An upstream id must not collide with a DIFFERENT alias (a self-named upstream like sarvam-105b is fine:
            # it still cannot route a foreign lane, because ROUTES keys are the only route source).
            self.assertNotIn(route["upstream"], {a for a in su.ROUTES if a != alias},
                            "an upstream id must not collide with another alias")
            price = route["price"]
            if price is not None:
                rate_in, rate_cached, rate_out = price
                self.assertTrue(0 <= rate_cached <= rate_in, f"{alias}: cached input must not cost more than input")
                self.assertGreater(rate_out, 0, alias)


if __name__ == "__main__":
    unittest.main(verbosity=1)

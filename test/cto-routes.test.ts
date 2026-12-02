import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { Hono } from "hono";

import { CtoTurnTracker, ctoIsBusy, registerCtoRoutes, CTO_LOST_STOP_MS, type CtoRouteDeps } from "../src/ctoRoutes.js";
import { SendCustodyJournal, type BeginDecision, type CustodyRow, type CustodyStore } from "../src/sendCustody.js";

const fx = (n: string) => readFileSync(new URL(`./fixtures/agy/${n}`, import.meta.url), "utf8");
const IDLE = fx("idle.txt");
const BUSY = fx("busy.txt");
const RULE = "─".repeat(40);
const typed = (t: string) => ["  earlier output", RULE, ...t.split("\n").map((l, i) => (i === 0 ? `> ${l}` : `  ${l}`)), RULE, "  ? for shortcuts"].join("\n");

/** In-memory twin of DB.beginSendCustody/finishSendCustody semantics. */
function memoryStore(): CustodyStore {
  const rows = new Map<string, CustodyRow>();
  return {
    begin(req, nowMs): BeginDecision {
      const row = rows.get(req.scope);
      if (!row) {
        const fresh: CustodyRow = { scope: req.scope, slot: req.slot, key: req.key, digest: req.digest, command_digest: req.commandDigest, destination: req.destination, state: "started", reason: null, attempts: 1, created_at: nowMs, updated_at: nowMs };
        rows.set(req.scope, fresh);
        return { kind: "execute", row: fresh };
      }
      if (row.digest !== req.digest) return { kind: "conflict", row };
      if (row.state === "accepted" || row.state === "queued") return { kind: "duplicate", row };
      if (row.state === "started") return { kind: "in_progress", row };
      if (row.state === "ambiguous") return { kind: "unknown", row };
      row.state = "started"; row.attempts += 1; row.reason = null;
      return { kind: "execute", row };
    },
    finish(scope, state, reason, nowMs) { const r = rows.get(scope)!; r.state = state; r.reason = reason; r.updated_at = nowMs; },
    get: (scope) => rows.get(scope) ?? null,
  };
}

type Fake = { screen: string; pastes: string[]; submits: number; events: Array<[string, Record<string, unknown>]>; verifyOk: boolean; hookOnSubmit: boolean };

function harness(overrides: Partial<CtoRouteDeps> = {}, opts: { screen?: string; hookOnSubmit?: boolean } = {}) {
  const tracker = new CtoTurnTracker();
  const fake: Fake = { screen: opts.screen ?? IDLE, pastes: [], submits: 0, events: [], verifyOk: true, hookOnSubmit: opts.hookOnSubmit ?? true };
  const app = new Hono();
  registerCtoRoutes(app, {
    journal: new SendCustodyJournal(memoryStore()),
    tracker,
    config: () => ({ paneId: "%7", session: "0", agyHome: "/x", cwd: "/x", launchCommand: "", executable: "/x/agy" }),
    readHookToken: async () => "fixture-token",
    verify: async () => fake.verifyOk
      ? { ok: true, snapshot: { paneId: "%7", session: "0", currentPath: "/x", currentCommand: "agy", pid: "100", dead: false, inMode: false } }
      : { ok: false, reason: "pane_unavailable", detail: "gone" },
    capture: async () => fake.screen,
    paste: async (_pane, text) => { fake.pastes.push(text); fake.screen = typed(text); return true; },
    submit: async () => {
      fake.submits += 1;
      const text = fake.pastes[fake.pastes.length - 1];
      fake.screen = BUSY;
      // agy's PreInvocation hook fires with the prompt it just accepted.
      if (fake.hookOnSubmit) tracker.record({ hookEventName: "PreInvocation", conversationId: "c1", lastUserInput: text, invocationNum: 0 });
      return true;
    },
    logEvent: (_s, type, payload) => { fake.events.push([type, payload]); },
    waitIdleMs: 50, acceptanceTimeoutMs: 100, pasteDwellMs: 1, sleep: async () => undefined,
    ...overrides,
  });
  const send = (key: string | null, text: unknown) => app.request("/cto/send", {
    method: "POST",
    headers: { "content-type": "application/json", ...(key ? { "idempotency-key": key } : {}) },
    body: JSON.stringify({ text }),
  });
  return { app, fake, tracker, send };
}

test("send: pastes, submits, accepted only on agy's own turn-start hook; replay never resends", async () => {
  const h = harness();
  const res = await h.send("slack:C1:1.1", '{"channel":"C1","text":"hi cto"}');
  assert.equal(res.status, 200);
  const body = await res.json() as Record<string, unknown>;
  assert.equal(body.accepted, true);
  assert.equal(body.acceptance, "hook_turn_start");
  assert.equal(h.fake.pastes.length, 1);

  const again = await h.send("slack:C1:1.1", '{"channel":"C1","text":"hi cto"}');
  assert.equal(again.status, 200);
  assert.equal(((await again.json()) as Record<string, unknown>).duplicate, true);
  assert.equal(h.fake.pastes.length, 1, "a duplicate key must not paste again");
  assert.equal(h.fake.submits, 1);

  const status = await h.app.request("/cto/send-status?key=slack:C1:1.1");
  assert.equal(((await status.json()) as Record<string, unknown>).state, "accepted");

  const conflict = await h.send("slack:C1:1.1", "a different payload");
  assert.equal(conflict.status, 409);
});

test("send: foreground Stop delivers immediately while a background task runs", async () => {
  const taskScreen = [RULE, "> ", RULE, "  ● [22:11:48] checking status running", RULE, "? for shortcuts"].join("\n");
  let sleepsBeforePaste = 0;
  let h: ReturnType<typeof harness>;
  h = harness({ sleep: async () => { if (h.fake.pastes.length === 0) sleepsBeforePaste++; } }, { screen: taskScreen });
  h.tracker.record({ hookEventName: "PreInvocation", lastUserInput: "previous" });
  h.tracker.record({ hookEventName: "Stop", fullyIdle: false, terminationReason: "NO_TOOL_CALL" });
  assert.equal(h.tracker.openAgeMs(), null);
  const res = await h.send("k-background", "wake");
  assert.equal(res.status, 200);
  assert.deepEqual(h.fake.pastes, ["wake"]);
  assert.equal(h.fake.submits, 1);
  assert.equal(sleepsBeforePaste, 0, "no idle wait before paste");

  const busy = harness({}, { screen: BUSY });
  busy.tracker.record({ hookEventName: "PreInvocation" });
  busy.tracker.record({ hookEventName: "Stop", fullyIdle: false, terminationReason: "NO_TOOL_CALL" });
  assert.equal((await busy.send("k-still-busy", "wake")).status, 503);
  assert.equal(busy.fake.pastes.length, 0);
});

test("send: submits only a single matching counted agy paste placeholder", async () => {
  const payload = "long message ".repeat(100).trim();
  for (const [label, visible, expected] of [
    ["match", `[Pasted text #1 ${payload.length} chars]`, 200],
    ["mismatch", `[Pasted text #1 ${payload.length + 1} chars]`, 502],
    ["two", `[Pasted text #1 ${payload.length} chars][Pasted text #1 ${payload.length} chars]`, 502],
    ["extra", `[Pasted text #1 ${payload.length} chars] extra`, 502],
  ] as const) {
    let h: ReturnType<typeof harness>;
    h = harness({ paste: async (_pane, text) => {
      h.fake.pastes.push(text);
      h.fake.screen = typed(visible);
      return true;
    } });
    const res = await h.send(`k-placeholder-${label}`, payload);
    assert.equal(res.status, expected, label);
    assert.equal(h.fake.submits, expected === 200 ? 1 : 0, label);
    const body = await res.json() as Record<string, unknown>;
    assert.equal(expected === 200 ? body.acceptance : body.reason,
      expected === 200 ? "hook_turn_start" : "cto_paste_unverified", label);
  }
});

test("send: waits for a slowly rendered soft-wrapped payload", async () => {
  let captures = 0;
  let h: ReturnType<typeof harness>;
  h = harness({ capture: async () => {
    captures++;
    if (captures <= 3) return IDLE;
    return h.fake.screen;
  }, paste: async (_pane, text) => {
    h.fake.pastes.push(text);
    h.fake.screen = typed('{"url":"https://exam\nple.test/path"}');
    return true;
  } });
  const res = await h.send("k-slow", '{"url":"https://example.test/path"}');
  assert.equal(res.status, 200);
  assert.ok(captures >= 5);
  assert.equal(h.fake.submits, 1);
});

test("send: retries a swallowed Enter once while payload remains", async () => {
  let h: ReturnType<typeof harness>;
  h = harness({ submit: async () => {
    h.fake.submits++;
    if (h.fake.submits === 2) {
      h.fake.screen = BUSY;
      h.tracker.record({ hookEventName: "PreInvocation", lastUserInput: "wake", invocationNum: 0 });
    }
    return true;
  } });
  assert.equal((await h.send("k-swallowed", "wake")).status, 200);
  assert.equal(h.fake.submits, 2);
});

test("send: does not retry when acceptance is already recorded despite a stale frame", async () => {
  let h: ReturnType<typeof harness>;
  h = harness({ submit: async () => {
    h.fake.submits++;
    h.tracker.record({ hookEventName: "PreInvocation", lastUserInput: "wake", invocationNum: 0 });
    return true;
  } });
  assert.equal((await h.send("k-stale-frame", "wake")).status, 200);
  assert.equal(h.fake.submits, 1);
});

test("send: does not retry Enter when the payload is gone", async () => {
  const h = harness({}, { hookOnSubmit: false });
  assert.equal((await h.send("k-gone", "wake")).status, 502);
  assert.equal(h.fake.submits, 1);
});

test("send: busy turn is a zero-effect refusal and the same key can retry once idle", async () => {
  const h = harness({}, { screen: BUSY });
  const first = await h.send("k-busy", "wake");
  assert.equal(first.status, 503);
  const b = await first.json() as Record<string, unknown>;
  assert.equal(b.reason, "cto_busy");
  assert.equal(b.zero_effect, true);
  assert.equal(h.fake.pastes.length, 0);

  h.fake.screen = IDLE;
  const retry = await h.send("k-busy", "wake");
  assert.equal(retry.status, 200);
  assert.equal(h.fake.pastes.length, 1);
});

test("send: never types over operator text in the composer", async () => {
  const h = harness({}, { screen: typed("half-written thought") });
  const res = await h.send("k-typed", "wake");
  assert.equal(res.status, 409);
  assert.equal(((await res.json()) as Record<string, unknown>).reason, "cto_composer_not_empty");
  assert.equal(h.fake.pastes.length, 0);
});

test("send: a paste with no hook proof is UNKNOWN and is never auto-resent", async () => {
  const h = harness({}, { hookOnSubmit: false });
  const res = await h.send("k-unk", "wake");
  assert.equal(res.status, 502);
  assert.equal(((await res.json()) as Record<string, unknown>).reason, "cto_acceptance_unconfirmed");
  const retry = await h.send("k-unk", "wake");
  assert.equal(retry.status, 409);
  assert.equal(((await retry.json()) as Record<string, unknown>).reason, "send_outcome_unknown");
  assert.equal(h.fake.pastes.length, 1);
});

test("send: losing the composer immediately after paste is UNKNOWN, not replayable", async () => {
  let writes = 0;
  const h = harness({ paste: async () => { writes++; return true; } });
  const first = await h.send("k-empty-after-write", "wake");
  assert.equal(first.status, 502);
  assert.equal((await first.json() as Record<string, unknown>).reason, "cto_paste_unverified");
  assert.equal((await h.send("k-empty-after-write", "wake")).status, 409);
  assert.equal(writes, 1);
  assert.equal(h.fake.submits, 0);
});

test("send: a stale prompt from an earlier turn is not proof", async () => {
  const h = harness({}, { hookOnSubmit: false });
  h.tracker.record({ hookEventName: "PreInvocation", conversationId: "c1", lastUserInput: "wake" });
  h.tracker.record({ hookEventName: "Stop", conversationId: "c1", fullyIdle: true });
  await new Promise((r) => setTimeout(r, 5));
  const res = await h.send("k-stale", "wake");
  assert.equal(res.status, 502, "hook event predates the paste, so it cannot prove this send");
});

test("send: unverifiable pane writes nothing and records no custody", async () => {
  const h = harness();
  h.fake.verifyOk = false;
  const res = await h.send("k-nopane", "wake");
  assert.equal(res.status, 409);
  assert.equal(((await res.json()) as Record<string, unknown>).zero_effect, true);
  assert.equal(h.fake.pastes.length, 0);
  assert.equal((await h.app.request("/cto/send-status?key=k-nopane")).status, 404);
});

test("send: requires an idempotency key and text", async () => {
  const h = harness();
  assert.equal((await h.send(null, "x")).status, 400);
  assert.equal((await h.send("k", "   ")).status, 400);
});

test("send: concurrent sends are serialized (never interleave pastes)", async () => {
  const h = harness();
  const [a, b] = await Promise.all([h.send("k-a", "first"), h.send("k-b", "second")]);
  assert.equal(a.status, 200);
  // The second finds agy mid-turn (BUSY after the first submit) and refuses with zero effect.
  assert.equal(b.status, 503);
  assert.deepEqual(h.fake.pastes, ["first"]);
});

test("hooks: only the authenticated pane generation can open a turn; fully idle Stop closes it", async () => {
  const h = harness();
  const post = (b: object, token = "fixture-token") => h.app.request("/hooks/cto", { method: "POST",
    headers: { "content-type": "application/json", authorization: `Bearer ${token}` },
    body: JSON.stringify({ cwd: "/x", paneId: "%7", agentPid: "100", ...b }) });
  const start = { hookEventName: "PreInvocation", conversationId: "c1", lastUserInput: "hello", invocationNum: 0 };
  await post(start, "wrong-token");
  await post({ ...start, agentPid: "stale" });
  assert.equal(h.tracker.openAgeMs(), null);
  assert.equal((await post(start)).status, 200);
  assert.notEqual(h.tracker.openAgeMs(), null);
  assert.equal((await (await h.app.request("/cto/health")).json() as Record<string, unknown>).active_turn_state, "active");
  await post({ hookEventName: "Stop", conversationId: "c1", fullyIdle: false });
  assert.notEqual(h.tracker.openAgeMs(), null);
  await post({ hookEventName: "Stop", conversationId: "c1", fullyIdle: true, terminationReason: "NO_TOOL_CALL" });
  assert.equal(h.tracker.openAgeMs(), null);
  assert.equal(h.tracker.lastStop?.fullyIdle, true);
  assert.equal((await (await h.app.request("/cto/health")).json() as Record<string, unknown>).active_turn_state, "inactive");
  assert.equal((await h.app.request("/hooks/cto", { method: "POST", body: "not json" })).status, 200);
  // Prompt text is never stored in the event log, only a short hash and length.
  const logged = JSON.stringify(h.fake.events);
  assert.ok(!logged.includes("hello"));
  assert.ok(logged.includes("promptSha"));
});

test("health reports pane, busy and composer state", async () => {
  const h = harness({}, { screen: BUSY });
  const res = await h.app.request("/cto/health");
  const b = await res.json() as Record<string, any>;
  assert.equal(b.configured, true);
  assert.equal(b.pane.ok, true);
  assert.equal(b.busy, true);
  h.fake.screen = IDLE;
  const idle = await (await h.app.request("/cto/health")).json() as Record<string, any>;
  assert.equal(idle.busy, false);
  assert.equal(idle.composer, "empty");
});

test("ctoIsBusy: a lost Stop hook cannot hold the CTO busy forever", () => {
  assert.equal(ctoIsBusy(IDLE, 1_000), true, "just-started turn, screen not yet busy");
  assert.equal(ctoIsBusy(IDLE, CTO_LOST_STOP_MS + 1), false, "open turn contradicted by an idle screen");
  assert.equal(ctoIsBusy(BUSY, null), true);
  assert.equal(ctoIsBusy(IDLE, null), false);
});

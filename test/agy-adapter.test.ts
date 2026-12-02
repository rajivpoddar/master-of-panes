import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  agyComposer, agyComposerHolds, agyIsBusy, agyPromptTextsOf, confirmAgyAcceptance, ctoWedgeVerdict,
  findAgyAcceptedPrompt, hookAcceptsPrompt, agyProfileFromEnv, CTO_PENDING_ACK_MS, CTO_MAX_OPEN_TURN_MS,
} from "../src/agyAdapter.js";

// Real agy 1.5.21 captures (test/fixtures/agy/*), trimmed of trailing space.
const fx = (name: string) => readFileSync(new URL(`./fixtures/agy/${name}`, import.meta.url), "utf8");
const IDLE = fx("idle.txt");
const TYPED = fx("typed.txt");
const PASTED = fx("pasted-multiline.txt");
const TRUST = fx("trust-dialog.txt");
const BUSY = ["  reading files", "  ⠋ Thinking… (42s · esc to interrupt)", "────────────────────────────────────────", "> ", "────────────────────────────────────────"].join("\n");
const SHELL = "fixture@host ~ % ";

test("agyComposer on real frames: placeholder is empty, typed, multi-line paste, trust dialog fails closed", () => {
  assert.deepEqual(agyComposer(IDLE), { kind: "empty", text: "" });
  assert.deepEqual(agyComposer(TYPED), { kind: "text", text: "hello cto" });
  assert.deepEqual(agyComposer(PASTED), { kind: "text", text: "line one\nline two\nline three" });
  // The trust dialog has a `> Yes` line but no input box: must be unknown, never empty/text.
  assert.equal(agyComposer(TRUST).kind, "unknown");
  assert.equal(agyComposer(SHELL).kind, "unknown");
  assert.equal(agyComposer("only output\nno box").kind, "unknown");
  assert.equal(agyComposer(IDLE.replace("Auto mode: edits & safe commands auto-approved", "Draft: check CLI options")).kind, "text");
});

test("agyComposer reads the composer above a running task strip and fails closed without one", () => {
  const rule = "─".repeat(40);
  const strip = "  ● [22:11:48] checking status running";
  const screen = (body: string) => [rule, body, rule, strip, rule, "? for shortcuts"].join("\n");
  assert.deepEqual(agyComposer(screen("> ")), { kind: "empty", text: "" });
  assert.deepEqual(agyComposer(screen("> typed draft")), { kind: "text", text: "typed draft" });
  assert.equal(agyComposer(screen("not a composer")).kind, "unknown");
  assert.equal(agyComposer([rule, "> stale output", rule, "not a task strip", rule].join("\n")).kind, "unknown");
});

test("agyComposerHolds requires the whole payload and accepts only an exact counted placeholder", () => {
  assert.equal(agyComposerHolds(agyComposer(PASTED), "line one line two line three"), true);
  assert.equal(agyComposerHolds(agyComposer(TYPED), "hello cto and more"), false);
  assert.equal(agyComposerHolds({ kind: "text", text: "line one\n[Pasted text #1 +40 lines]" }, "x"), false);
  assert.equal(agyComposerHolds({ kind: "text", text: "[Pasted text #1 3 chars]" }, "a\r\nb"), true);
  assert.equal(agyComposerHolds({ kind: "text", text: "[Pasted text #1 4 chars]" }, "a\r\nb"), true);
  assert.equal(agyComposerHolds({ kind: "text", text: "[Pasted text #1 5 chars]" }, "a\r\nb"), false);
  assert.equal(agyComposerHolds({ kind: "text", text: "[Pasted text #2 3 chars]" }, "abc"), false);
  assert.equal(agyComposerHolds({ kind: "text", text: "[Pasted text #1 3 chars][Pasted text #1 3 chars]" }, "abc"), false);
  assert.equal(agyComposerHolds({ kind: "text", text: "[Pasted text #1 3 chars] extra" }, "abc"), false);
  assert.equal(agyComposerHolds({ kind: "unknown", reason: "x" }, "x"), false);
  assert.equal(agyComposerHolds({ kind: "text", text: '{"url":"https://exam\nple.test/path"}' }, '{"url":"https://example.test/path"}'), true);
  assert.equal(agyComposerHolds({ kind: "text", text: "x" }, "  \n"), false);
});

test("agyIsBusy detects running turn, not idle", () => {
  assert.equal(agyIsBusy(BUSY), true);
  assert.equal(agyIsBusy(IDLE), false);
});

test("agyProfileFromEnv: bad override keeps defaults", () => {
  const p = agyProfileFromEnv({ MOP_AGY_PROMPT_MARKER: "([" });
  assert.ok(p.promptMarker.test("> x"));
  const q = agyProfileFromEnv({ MOP_AGY_PROMPT_MARKER: "^[$] ", MOP_AGY_BUSY_PATTERNS: "BUSY;;WORKING" });
  assert.ok(q.promptMarker.test("$ x"));
  assert.equal(agyIsBusy("... WORKING ...", q), true);
});

test("agyPromptTextsOf: user prompts only", () => {
  assert.deepEqual(agyPromptTextsOf({ role: "user", content: "hi" }), ["hi"]);
  assert.deepEqual(agyPromptTextsOf({ type: "user", message: { content: [{ type: "text", text: "a" }] } }), ["a"]);
  assert.deepEqual(agyPromptTextsOf({ role: "assistant", content: "hi" }), []);
  assert.deepEqual(agyPromptTextsOf({ type: "tool_result", content: "hi" }), []);
});

test("hookAcceptsPrompt: exact prompt at/after paste only", () => {
  const ev = [{ prompt: "old", atMs: 5 }, { prompt: "  wake up\n", atMs: 100 }];
  assert.equal(hookAcceptsPrompt(ev, "wake up", 50), true);
  assert.equal(hookAcceptsPrompt(ev, "wake up", 101), false);
  assert.equal(hookAcceptsPrompt(ev, "wake", 50), false);
});

test("findAgyAcceptedPrompt: skips partial lines, claimed offsets, assistant echo", () => {
  const a = JSON.stringify({ role: "assistant", content: "wake up" });
  const u = JSON.stringify({ role: "user", content: "wake up" });
  const text = `${a}\n${u}\n{"role":"user","content":"wake`;
  const hit = findAgyAcceptedPrompt(text, 0, "wake up", () => false);
  assert.ok(hit);
  assert.equal(hit!.offset, Buffer.byteLength(a) + 1);
  assert.equal(findAgyAcceptedPrompt(text, 0, "wake up", (o) => o === hit!.offset), null);
});

test("confirmAgyAcceptance: via hook, via transcript, timeout, recipient change", async () => {
  let t = 0;
  const base = { now: () => t, sleep: async (ms: number) => { t += ms; }, timeoutMs: 1000, pollMs: 100, notBeforeMs: 0, sentText: "ping" };
  const hook = await confirmAgyAcceptance({ ...base, hookEvents: () => [{ prompt: "ping", atMs: 1 }], recipientIntact: async () => true });
  assert.deepEqual(hook, { accepted: true, reason: "hook_turn_start", via: "hook" });

  const line = JSON.stringify({ role: "user", content: "ping" }) + "\n";
  const viaT = await confirmAgyAcceptance({
    ...base, hookEvents: () => [], recipientIntact: async () => true,
    transcript: { startOffset: 0, size: async () => line.length, read: async () => line },
  });
  assert.equal(viaT.via, "transcript");

  t = 0;
  const none = await confirmAgyAcceptance({ ...base, hookEvents: () => [], recipientIntact: async () => true });
  assert.deepEqual(none, { accepted: false, reason: "cto_acceptance_unconfirmed" });

  const moved = await confirmAgyAcceptance({ ...base, hookEvents: () => [{ prompt: "ping", atMs: 1 }], recipientIntact: async () => false });
  assert.equal(moved.accepted, false);
});

test("ctoWedgeVerdict: idle forever and long busy review are healthy; pending+frozen escalates", () => {
  const base = { paneCommand: "agy", paneDead: false, busy: false, openTurnAgeMs: null, oldestPendingAgeMs: null, unchangedTicks: 500 };
  assert.deepEqual(ctoWedgeVerdict(base), { action: "none", reason: "idle_nothing_pending" });
  // 3h review, screen frozen between tool calls, but the turn is open: not a wedge.
  assert.equal(ctoWedgeVerdict({ ...base, busy: true, openTurnAgeMs: 3 * 3600_000 }).action, "none");
  // A message waiting 11 min, pane frozen, not busy: probe then respawn.
  const pend = { ...base, oldestPendingAgeMs: CTO_PENDING_ACK_MS + 1 };
  assert.equal(ctoWedgeVerdict({ ...pend, unchangedTicks: 6 }).action, "probe");
  assert.equal(ctoWedgeVerdict({ ...pend, unchangedTicks: 10 }).action, "respawn");
  assert.equal(ctoWedgeVerdict({ ...pend, unchangedTicks: 2 }).action, "none");
  // Open turn beyond the max and frozen: hang.
  assert.equal(ctoWedgeVerdict({ ...base, busy: true, openTurnAgeMs: CTO_MAX_OPEN_TURN_MS + 1, unchangedTicks: 10 }).action, "respawn");
  // Dead process.
  assert.deepEqual(ctoWedgeVerdict({ ...base, paneCommand: "zsh" }), { action: "restart", reason: "process_exited" });
  assert.deepEqual(ctoWedgeVerdict({ ...base, paneDead: true }), { action: "restart", reason: "pane_dead" });
  assert.equal(ctoWedgeVerdict({ ...base, paneCommand: null }).action, "none");
});

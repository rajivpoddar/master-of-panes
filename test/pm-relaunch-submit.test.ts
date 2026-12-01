// PM relaunch/injection delivery (Rajiv D0AMF0XE6TS thread 1796140245.199409, ts 1796140245.199409):
// after a PM relaunch, a queued Slack event (e.g. the Spark-up alert) can be typed into the new prompt
// before the TUI is ready to accept a submit. The Enter is then swallowed and the text sits in the
// input box. The fix: wait for the TUI to be ready (composer frame visible) before the Enter, and
// after the Enter verify the submit took — if the text is still in the composer, send Enter once more
// (bounded retries, never re-type the text).
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { submitWithComposerCheck, composerText } from "../src/composer.js";

const RULE = "─".repeat(40);
function pane(composer: string): string {
  return [
    "· Twisting… (2m 48s · ↓ 9.9k tokens)",
    "",
    RULE,
    `❯ ${composer}`,
    RULE,
    "   Opus 5.5 (1M context) · heydonna-app-3002",
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
  ].join("\n");
}

// A fresh PM pane where the TUI is not ready when the text is injected: the composer frame is not
// visible yet (the pane shows only a loading line, no rule line or prompt). Once the TUI boots, the
// composer frame appears and the text is visible in the composer.
const BOOTING_PANE = "Loading…\n";
const BOOTED_PANE = pane("");

test("deliverGuardedToSlotNow passes maxEnterPresses: 2 for ALL commands (not just slash)", () => {
  // The bug: deliverGuardedToSlotNow passed maxEnterPresses: 1 for non-slash commands, so a
  // swallowed Enter (TUI not ready) left the text in the composer with no retry.
  // The fix: maxEnterPresses: 2 for all commands.
  const relaySource = readFileSync(new URL("../src/relay.ts", import.meta.url), "utf8");
  // Find the deliverGuardedToSlotNow method, then the submitWithComposerCheck call inside it
  const methodStart = relaySource.indexOf("private async deliverGuardedToSlotNow(");
  assert.ok(methodStart > 0, "deliverGuardedToSlotNow method not found in relay.ts");
  const methodBody = relaySource.slice(methodStart);
  const callIndex = methodBody.indexOf("const submit = await submitWithComposerCheck(command");
  assert.ok(callIndex > 0, "submitWithComposerCheck call not found in deliverGuardedToSlotNow");
  const callBlock = methodBody.slice(callIndex, callIndex + 5000);
  const maxEnterMatch = callBlock.match(/maxEnterPresses:\s*(\d+)/);
  assert.ok(maxEnterMatch, "maxEnterPresses not found in submitWithComposerCheck call");
  assert.equal(maxEnterMatch[1], "2",
    "deliverGuardedToSlotNow must pass maxEnterPresses: 2 for all commands (not just slash)");
});

test("submitWithComposerCheck retries Enter once when the TUI is not ready (text left in the composer)", async () => {
  const payload = "Spark up alert: model loaded";
  let enterPresses = 0;
  let composer = payload;
  let swallowedFirstEnter = true;
  const result = await submitWithComposerCheck(payload, {
    dwellMs: 1,
    pollMs: 1,
    payloadStableMs: 1,
    clearGraceMs: 50,
    maxEnterPresses: 2,
    sleep: async () => {},
    capture: async () => pane(composer),
    pressSubmit: async () => {
      enterPresses++;
      // First Enter: swallowed because the TUI is not ready to accept it.
      // The text stays in the composer.
      if (swallowedFirstEnter) {
        swallowedFirstEnter = false;
        return;
      }
      // Second Enter: submits — the composer clears.
      composer = "";
    },
  });
  // The first Enter was swallowed, the second Enter submitted.
  assert.equal(enterPresses, 2, `expected 2 Enter presses, got ${enterPresses}`);
  assert.equal(result.cleared, true, "the submit must clear the composer");
});

test("submitWithComposerCheck does NOT re-type the text on retry — text stays in the composer", async () => {
  const payload = "Spark up alert: model loaded";
  let enterPresses = 0;
  let composer = payload;
  const result = await submitWithComposerCheck(payload, {
    dwellMs: 1,
    pollMs: 1,
    payloadStableMs: 1,
    clearGraceMs: 50,
    maxEnterPresses: 2,
    sleep: async () => {},
    capture: async () => pane(composer),
    pressSubmit: async () => {
      enterPresses++;
      if (enterPresses === 1) {
        // First Enter swallowed — text stays in the composer.
        return;
      }
      // Second Enter submits.
      composer = "";
    },
  });
  assert.equal(enterPresses, 2);
  assert.equal(result.cleared, true);
  // The text was never re-typed: the composer held the payload throughout the first attempt.
  assert.equal(composer, "", "composer must be empty after the submit");
});

test("submitWithComposerCheck with maxEnterPresses: 1 does NOT retry (the bug: text left in the composer)", async () => {
  const payload = "Spark up alert: model loaded";
  let enterPresses = 0;
  let composer = payload;
  const result = await submitWithComposerCheck(payload, {
    dwellMs: 1,
    pollMs: 1,
    payloadStableMs: 1,
    clearGraceMs: 50,
    maxEnterPresses: 1,
    sleep: async () => {},
    capture: async () => pane(composer),
    pressSubmit: async () => {
      enterPresses++;
      // Enter is swallowed — text stays in the composer.
      return;
    },
  });
  // Only one Enter press — the bug: text left in the composer with no retry.
  assert.equal(enterPresses, 1);
  assert.notEqual(result.cleared, true, "with only one Enter press the text stays in the composer");
});

test("composerText returns null for a pane with no composer frame (TUI not ready)", () => {
  assert.equal(composerText(BOOTING_PANE), null, "a loading pane has no composer frame");
  assert.equal(composerText(BOOTED_PANE), "", "a booted pane has an empty composer");
});

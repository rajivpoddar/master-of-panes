import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import test from "node:test";

import { composerText, submitWithComposerCheck } from "../src/composer.js";
import { TmuxRelay } from "../src/relay.js";
import { DEFAULT_CONFIG } from "../src/types.js";

// Rajiv DM D0AMF0XE6TS thread 1790826771.236229 (2026-12-01): a PM paste whose Enter never landed must be submitted
// FIRST, before the next inject is delivered. CTO REVISE of 2236c875 (C0ALZJHGE49 thread 1796091257.126229): the
// recovery Enter must be bound to ONE attempt (real pre-paste capture + that attempt's own readback), a queued
// acceptance retires the attempt, and an unconfirmed paste is never appended to. Both entry points are exercised:
//   1. the direct inject (relay.submitToPM)  2. the /slots/0/send path (server.ts pastePayloadWithTmuxBuffer).

const RULE = "─".repeat(40);

/** Minimal stateful tmux: one composer, bracketed pastes append, Enter submits unless swallowed or queued. */
function fakePM(opts: {
  swallowEnters?: number;
  initialComposer?: string;
  collapseMultiline?: boolean;
  /** Every collapsed paste gets placeholder #1 (a replacement then looks identical to the original). */
  fixedPlaceholderNumber?: boolean;
  /** The TUI accepts Enter into its queue: the text stays shown with the "queued messages" hint. */
  queueOnEnter?: boolean;
} = {}) {
  const buffers = new Map<string, string>();
  const log: string[] = [];
  const submitted: string[] = [];
  let shown = opts.initialComposer ?? "";
  let hidden = opts.initialComposer ?? "";
  let swallow = opts.swallowEnters ?? 0;
  let placeholderSeq = 0;
  let queued = false;
  const runShell = async (command: string, _options?: unknown) => {
    let match: RegExpExecArray | null;
    if (command.includes("pane_current_command")) return { stdout: "claude|%1|0:0.0|0\n", stderr: "" };
    if (command.includes("#{pane_id}")) return { stdout: "%1\n", stderr: "" };
    if (command.startsWith("tmux capture-pane")) {
      const hint = queued ? "  ⎿ press up to edit queued messages\n" : "";
      return { stdout: `${hint}${RULE}\n❯ ${shown}\n${RULE}\n`, stderr: "" };
    }
    if ((match = /^tmux load-buffer -b (\S+) '([^']+)'$/.exec(command))) {
      buffers.set(match[1]!, readFileSync(match[2]!, "utf8"));
      return { stdout: "", stderr: "" };
    }
    if ((match = /^tmux paste-buffer -p -b (\S+) /.exec(command))) {
      const text = buffers.get(match[1]!) ?? "";
      if (opts.collapseMultiline && text.includes("\n")) {
        placeholderSeq += 1;
        shown += `[Pasted text #${opts.fixedPlaceholderNumber ? 1 : placeholderSeq} +${text.split("\n").length - 1} lines]`;
      } else {
        shown += text;
      }
      hidden += text;
      log.push("paste");
      return { stdout: "", stderr: "" };
    }
    if (command.endsWith(" Enter")) {
      log.push("enter");
      if (swallow > 0) swallow -= 1;
      else if (shown !== "") {
        submitted.push(hidden);
        if (opts.queueOnEnter) queued = true;
        else { shown = ""; hidden = ""; }
      }
    }
    return { stdout: "", stderr: "" };
  };
  return {
    runShell,
    log,
    submitted,
    composer: () => shown,
    enters: () => log.filter((entry) => entry === "enter").length,
    /** A foreign writer replaces the composer (not MoP's recorded paste). */
    replaceComposer: (text: string) => { shown = text; hidden = text; },
  };
}

function newRelay(pm: ReturnType<typeof fakePM>): TmuxRelay {
  return new TmuxRelay(DEFAULT_CONFIG, { pmRuntime: "claude", runShell: pm.runShell as never });
}

/** The /slots/0/send sequence from server.ts pastePayloadWithTmuxBuffer, with the real composer.ts submit check. */
async function serverSend(relay: TmuxRelay, pm: ReturnType<typeof fakePM>, payload: string) {
  const capture = async (): Promise<string | null> => (await pm.runShell("tmux capture-pane -p -t %1")).stdout;
  if (await relay.submitOwnedUnsubmittedPMPaste("0:0.0") === "unconfirmed") return { refused: true as const };
  const prePasteComposer = composerText(await capture());
  if (prePasteComposer !== null && prePasteComposer !== "") return { refused: true as const };
  const tmpFile = `/tmp/mop-test-send-${process.pid}-${Date.now()}.txt`;
  writeFileSync(tmpFile, payload);
  await pm.runShell(`tmux load-buffer -b sendbuf '${tmpFile}'`);
  await pm.runShell("tmux paste-buffer -p -b sendbuf -t %1 -d");
  let lastObservedComposer: string | null = null;
  const submit = await submitWithComposerCheck(payload, {
    capture: async () => { const snapshot = await capture(); lastObservedComposer = composerText(snapshot); return snapshot; },
    pressSubmit: async () => { await pm.runShell("tmux send-keys -t %1 Enter"); },
    sleep: async () => undefined,
    prePasteComposer,
    dwellMs: 0,
  });
  await relay.notePMPasteOutcome("0:0.0", payload, {
    prePaste: prePasteComposer,
    composerAfter: submit.enterPresses > 0 ? lastObservedComposer : null,
    queued: submit.queued === true,
  });
  return { refused: false as const, submit };
}

test("direct inject: a swallowed Enter is submitted for THAT message before the next inject is pasted", async () => {
  const pm = fakePM({ swallowEnters: 1 });
  const relay = newRelay(pm);

  assert.equal((await relay.submitToPM("first message")).ok, true);
  assert.match(pm.composer(), /first message/, "precondition: the first Enter was swallowed, the text is buffered");
  assert.equal((await relay.submitToPM("second message")).ok, true);

  assert.equal(pm.submitted.length, 2);
  assert.match(pm.submitted[0]!, /first message/);
  assert.doesNotMatch(pm.submitted[0]!, /second message/);
  assert.match(pm.submitted[1]!, /second message/);
  assert.doesNotMatch(pm.submitted[1]!, /first message/);
  // paste A, Enter (swallowed), Enter (recovery for A), paste B, Enter
  assert.deepEqual(pm.log, ["paste", "enter", "enter", "paste", "enter"]);
  assert.equal(pm.composer(), "");
});

test("direct inject: a swallowed multiline (collapsed placeholder) paste delivers A then B once each", async () => {
  const pm = fakePM({ swallowEnters: 1, collapseMultiline: true });
  const relay = newRelay(pm);

  assert.equal((await relay.submitToPM("alpha line 1\nalpha line 2\nalpha line 3")).ok, true);
  assert.match(pm.composer(), /^\[Pasted text #1 \+\d+ lines\]$/, "precondition: opaque placeholder is stuck in the composer");
  assert.equal((await relay.submitToPM("bravo line 1\nbravo line 2\nbravo line 3")).ok, true);

  assert.equal(pm.submitted.length, 2);
  assert.match(pm.submitted[0]!, /alpha line 1/);
  assert.doesNotMatch(pm.submitted[0]!, /bravo/);
  assert.match(pm.submitted[1]!, /bravo line 1/);
  assert.doesNotMatch(pm.submitted[1]!, /alpha/);
  assert.deepEqual(pm.log, ["paste", "enter", "enter", "paste", "enter"]);
});

test("send path: a swallowed Enter delivers A then B once each", async () => {
  const pm = fakePM({ swallowEnters: 2, collapseMultiline: true }); // submitWithComposerCheck presses Enter twice itself
  const relay = newRelay(pm);

  const first = await serverSend(relay, pm, "alpha line 1\nalpha line 2\nalpha line 3");
  assert.equal(first.refused, false);
  assert.match(pm.composer(), /^\[Pasted text #1 /, "precondition: A is still stuck after the send path's own two Enters");
  const second = await serverSend(relay, pm, "bravo line 1\nbravo line 2\nbravo line 3");
  assert.equal(second.refused, false);

  assert.equal(pm.submitted.length, 2);
  assert.match(pm.submitted[0]!, /alpha line 1/);
  assert.doesNotMatch(pm.submitted[0]!, /bravo/);
  assert.match(pm.submitted[1]!, /bravo line 1/);
  assert.doesNotMatch(pm.submitted[1]!, /alpha/);
  assert.deepEqual(pm.log, ["paste", "enter", "enter", "enter", "paste", "enter"]);
});

test("a replacement automated paste gets ZERO recovery Enter (different placeholder, and an identical-looking one)", async () => {
  // Different automated paste: its placeholder differs from the one MoP read back for A.
  const different = fakePM({ swallowEnters: 1, collapseMultiline: true });
  const relayA = newRelay(different);
  await relayA.submitToPM("alpha line 1\nalpha line 2\nalpha line 3");
  assert.equal(different.enters(), 1);
  different.replaceComposer("[Pasted text #2 +9 lines]");
  assert.equal(await relayA.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
  assert.equal(different.enters(), 1, "no recovery Enter for a composer MoP did not read back for A");
  assert.equal(different.composer(), "[Pasted text #2 +9 lines]");

  // Identical-looking replacement written by ANOTHER MoP paste: the paste voids A's record (independent custody proof).
  const same = fakePM({ swallowEnters: 1, collapseMultiline: true, fixedPlaceholderNumber: true });
  const relayB = newRelay(same);
  await relayB.submitToPM("alpha line 1\nalpha line 2\nalpha line 3");
  same.replaceComposer("");
  const tmpFile = `/tmp/mop-test-replacement-${process.pid}.txt`;
  writeFileSync(tmpFile, "other line 1\nother line 2\nother line 3");
  const shell = (relayB as unknown as { runShell: (command: string) => Promise<unknown> }).runShell;
  await shell(`tmux load-buffer -b repl '${tmpFile}'`);
  await shell("tmux paste-buffer -p -b repl -t %1 -d");
  assert.match(same.composer(), /^\[Pasted text #1 \+2 lines\]$/, "precondition: looks identical to A's placeholder");
  assert.equal(await relayB.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
  assert.equal(same.enters(), 1, "no recovery Enter for a replacement that merely looks identical");
});

test("an unreadable or non-empty pre-paste capture is never assumed empty: no record, no recovery Enter", async () => {
  for (const prePaste of [null, "someone's half-typed draft"]) {
    const pm = fakePM({ initialComposer: "stuck send payload" });
    const relay = newRelay(pm);
    await relay.notePMPasteOutcome("0:0.0", "stuck send payload", { prePaste, composerAfter: "stuck send payload", queued: false });
    assert.equal(await relay.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
    assert.equal(pm.enters(), 0);
    assert.equal(pm.composer(), "stuck send payload");
  }
});

test("queue acceptance never re-enters, through both entry points", async () => {
  const direct = fakePM({ queueOnEnter: true });
  const relayD = newRelay(direct);
  assert.equal((await relayD.submitToPM("queued via direct inject")).ok, true);
  assert.equal(await relayD.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
  assert.equal(direct.enters(), 1);
  assert.equal(direct.submitted.length, 1);

  const send = fakePM({ queueOnEnter: true });
  const relayS = newRelay(send);
  const result = await serverSend(relayS, send, "queued via send path");
  assert.equal(result.refused, false);
  assert.equal(await relayS.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
  assert.equal(send.enters(), 1);
  assert.equal(send.submitted.length, 1);
});

test("an unconfirmed A is never appended to: B waits, the composer is untouched, B delivers once A settles", async () => {
  // Direct inject: A's Enter swallowed, then both recovery Enters swallowed.
  const pm = fakePM({ swallowEnters: 3 });
  const relay = newRelay(pm);
  assert.equal((await relay.submitToPM("first message")).ok, true);
  const waiting = await relay.submitToPM("second message");
  assert.equal(waiting.ok, false);
  assert.equal(waiting.notReady, true, "B is retained for retry, never pasted onto A");
  assert.equal(pm.composer(), "first message", "the existing composer is preserved exactly");
  assert.equal(pm.submitted.length, 0);
  assert.equal(pm.log.filter((entry) => entry === "paste").length, 1);

  // The prior paste settles (Enter now lands): the retry delivers A, then B, once each.
  assert.equal((await relay.submitToPM("second message")).ok, true);
  assert.equal(pm.submitted.length, 2);
  assert.match(pm.submitted[0]!, /first message/);
  assert.doesNotMatch(pm.submitted[0]!, /second message/);
  assert.match(pm.submitted[1]!, /second message/);
  assert.doesNotMatch(pm.submitted[1]!, /first message/);

  // Send path: same contract.
  const sendPM = fakePM({ swallowEnters: 4 });
  const sendRelay = newRelay(sendPM);
  assert.equal((await serverSend(sendRelay, sendPM, "first send")).refused, false);
  assert.equal((await serverSend(sendRelay, sendPM, "second send")).refused, true);
  assert.equal(sendPM.composer(), "first send");
  assert.equal(sendPM.submitted.length, 0);
  assert.equal((await serverSend(sendRelay, sendPM, "second send")).refused, false);
  assert.deepEqual(sendPM.submitted, ["first send", "second send"]);
});

test("text MoP did not paste (a human draft) is never submitted on the recovery path", async () => {
  const pm = fakePM({ initialComposer: "my own half-typed draft" });
  const relay = newRelay(pm);

  assert.equal(await relay.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
  assert.equal(pm.enters(), 0);
  assert.equal(pm.composer(), "my own half-typed draft");
});

test("an empty composer after Enter leaves no record, so the next inject presses no extra Enter", async () => {
  const pm = fakePM();
  const relay = newRelay(pm);

  await relay.submitToPM("clean one");
  await relay.submitToPM("clean two");

  assert.deepEqual(pm.log, ["paste", "enter", "paste", "enter"]);
  assert.equal(pm.submitted.length, 2);
});

test("server.ts wires the attempt-bound record: real preimage, queued flag, and an unconfirmed refusal before the C-u block", () => {
  const source = readFileSync(new URL("../src/server.ts", import.meta.url), "utf8");
  assert.match(source, /prePaste:\s*prePasteComposer,\s*\n\s*composerAfter:\s*submit\.enterPresses > 0 \? lastObservedComposer : null,\s*\n\s*queued:\s*submit\.queued === true/);
  const refusal = source.indexOf('await relay.submitOwnedUnsubmittedPMPaste(paneAddress) === "unconfirmed"');
  const staleClear = source.indexOf("send_stale_placeholder_cleared");
  assert.ok(refusal > 0 && staleClear > refusal, "an unconfirmed MoP paste refuses before any stale-placeholder C-u");
});

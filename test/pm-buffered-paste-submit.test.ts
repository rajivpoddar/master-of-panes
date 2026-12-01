import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { TmuxRelay } from "../src/relay.js";
import { DEFAULT_CONFIG } from "../src/types.js";

// Rajiv DM D0AMF0XE6TS thread 1790826771.236229 (2026-12-01): a PM paste whose Enter never landed must be submitted
// FIRST, before the next inject is delivered, instead of every later inject piling up behind it.

const RULE = "─".repeat(40);

/** Minimal stateful tmux: one composer, bracketed pastes append, Enter submits unless swallowed. */
function fakePM(opts: { swallowEnters?: number; initialComposer?: string } = {}) {
  const buffers = new Map<string, string>();
  const log: string[] = [];
  const submitted: string[] = [];
  let composer = opts.initialComposer ?? "";
  let swallow = opts.swallowEnters ?? 0;
  const runShell = async (command: string) => {
    let match: RegExpExecArray | null;
    if (command.includes("pane_current_command")) return { stdout: "claude|%1|0:0.0|0\n", stderr: "" };
    if (command.includes("#{pane_id}")) return { stdout: "%1\n", stderr: "" };
    if (command.startsWith("tmux capture-pane")) return { stdout: `${RULE}\n❯ ${composer}\n${RULE}\n`, stderr: "" };
    if ((match = /^tmux load-buffer -b (\S+) '([^']+)'$/.exec(command))) {
      buffers.set(match[1]!, readFileSync(match[2]!, "utf8"));
      return { stdout: "", stderr: "" };
    }
    if ((match = /^tmux paste-buffer -p -b (\S+) /.exec(command))) {
      composer += buffers.get(match[1]!) ?? "";
      log.push("paste");
      return { stdout: "", stderr: "" };
    }
    if (command.endsWith(" Enter")) {
      log.push("enter");
      if (swallow > 0) swallow -= 1;
      else if (composer !== "") { submitted.push(composer); composer = ""; }
    }
    return { stdout: "", stderr: "" };
  };
  return { runShell, log, submitted, composer: () => composer };
}

test("a swallowed Enter is submitted for THAT message before the next inject is pasted", async () => {
  const pm = fakePM({ swallowEnters: 1 });
  const relay = new TmuxRelay(DEFAULT_CONFIG, { pmRuntime: "claude", runShell: pm.runShell as never });

  const first = await relay.submitToPM("first message");
  assert.equal(first.ok, true);
  assert.match(pm.composer(), /first message/, "precondition: the first Enter was swallowed, the text is buffered");

  const second = await relay.submitToPM("second message");
  assert.equal(second.ok, true);

  // Delivered in order, one message per submit, never concatenated.
  assert.equal(pm.submitted.length, 2);
  assert.match(pm.submitted[0]!, /first message/);
  assert.doesNotMatch(pm.submitted[0]!, /second message/);
  assert.match(pm.submitted[1]!, /second message/);
  assert.doesNotMatch(pm.submitted[1]!, /first message/);
  // paste A, Enter (swallowed), Enter (recovery for A), paste B, Enter
  assert.deepEqual(pm.log, ["paste", "enter", "enter", "paste", "enter"]);
  assert.equal(pm.composer(), "");
});

test("many injects behind one stuck buffer each deliver once, in order", async () => {
  const pm = fakePM({ swallowEnters: 1 });
  const relay = new TmuxRelay(DEFAULT_CONFIG, { pmRuntime: "claude", runShell: pm.runShell as never });

  for (const label of ["m1", "m2", "m3", "m4"]) assert.equal((await relay.submitToPM(label)).ok, true);

  assert.equal(pm.submitted.length, 4);
  pm.submitted.forEach((text, index) => {
    assert.match(text, new RegExp(`m${index + 1}`));
    for (let other = 1; other <= 4; other++) if (other !== index + 1) assert.doesNotMatch(text, new RegExp(`m${other}`));
  });
});

test("text MoP did not paste (a human draft) is never submitted on the recovery path", async () => {
  const pm = fakePM({ initialComposer: "my own half-typed draft" });
  const relay = new TmuxRelay(DEFAULT_CONFIG, { pmRuntime: "claude", runShell: pm.runShell as never });

  assert.equal(await relay.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
  assert.equal(pm.log.includes("enter"), false);
  assert.equal(pm.composer(), "my own half-typed draft");
});

test("send-path contract: a recorded stuck paste is submitted once, then the composer is empty for the next send", async () => {
  const pm = fakePM({ initialComposer: "stuck send payload" });
  const relay = new TmuxRelay(DEFAULT_CONFIG, { pmRuntime: "claude", runShell: pm.runShell as never });

  await relay.notePMPasteOutcome("0:0.0", "stuck send payload", "stuck send payload");
  assert.equal(await relay.submitOwnedUnsubmittedPMPaste("0:0.0"), "submitted");
  assert.deepEqual(pm.submitted, ["stuck send payload"]);
  assert.equal(pm.composer(), "");
  // Record is consumed: a second call does nothing.
  assert.equal(await relay.submitOwnedUnsubmittedPMPaste("0:0.0"), "none");
  assert.equal(pm.log.filter((entry) => entry === "enter").length, 1);
});

test("an empty composer after Enter leaves no record, so the next inject presses no extra Enter", async () => {
  const pm = fakePM();
  const relay = new TmuxRelay(DEFAULT_CONFIG, { pmRuntime: "claude", runShell: pm.runShell as never });

  await relay.submitToPM("clean one");
  await relay.submitToPM("clean two");

  assert.deepEqual(pm.log, ["paste", "enter", "paste", "enter"]);
  assert.equal(pm.submitted.length, 2);
});

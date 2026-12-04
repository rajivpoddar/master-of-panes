// Stranded PM restart, 4 Dec 2026 (Rajiv C0ALZJHGE49 thread 1796373985.404299, ts 1796379445.660769: "fix it now").
// A live PM /exit was refused as claude_process_unknown (one load-induced timeout of the single-shot 2 s process
// probe), the refused terminal then 409'd every later pm_rss arm (owner_state_preserved), and nothing was posted.
// Three fixes, each with a test that fails when it is reverted:
//  1. the tracked-exit process probe retries (bounded) before it refuses;
//  2. a refused exit terminal is superseded by a pm_rss arm (covered by the trace in pm-rss-arm.test.ts), keeping its
//     retained continuation when the arm carries none;
//  3. a refused_pre_effect terminal posts ONE alert naming the reason, once, and never blocks the Stop.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { MoPDatabase } from "../src/db.js";
import { HookProcessor } from "../src/hooks.js";
import { TmuxRelay } from "../src/relay.js";
import { DEFAULT_CONFIG } from "../src/types.js";

const source = (name: string) => readFileSync(new URL(`../src/${name}.ts`, import.meta.url), "utf8");
const PS_OK = "  321   321 S+   Fri Dec  4 09:00:00 2026 claude\n  777   321 S    Fri Dec  4 09:00:01 2026 node\n";

/** A relay whose tmux display-message read fails (like a 1 s timeout under host load) for the first `failures` calls. */
function probeRelay(failures: number) {
  const db = new MoPDatabase({ ...DEFAULT_CONFIG, dbPath: ":memory:" });
  let displayCalls = 0;
  const relay = new TmuxRelay(DEFAULT_CONFIG, { pmRuntime: "claude", runShell: async (command: string) => {
    if (command.startsWith("tmux display-message")) {
      if (++displayCalls <= failures) throw new Error("timed out");
      return { stdout: "%1|321|/dev/ttys004|/Users/rajiv/Downloads/projects/heydonna-app|claude\n", stderr: "" };
    }
    if (command.startsWith("ps -t")) return { stdout: PS_OK, stderr: "" };
    return { stdout: "", stderr: "" };
  } } as any);
  relay.setDatabase(db);
  return { db, relay, calls: () => displayCalls };
}

test("exit process probe: one load-induced timeout no longer yields an unknown process; the pin is the same foreground leader", async () => {
  const f = probeRelay(2);
  try {
    const pin = await f.relay.exitProcessIdentityWithRetry(0, "%1", 3, 1);
    assert.equal(pin, JSON.stringify(["%1", 321, "Fri Dec  4 09:00:00 2026"]));
    assert.equal(f.calls(), 3);
    assert.equal(f.db.getEvents(0, 5, "exit_process_probe_retried").length, 1, "a diagnostic records that a retry was needed");
  } finally { f.db.close(); }
});

test("exit process probe: a persistent failure still refuses (null) after the bounded attempts, with a diagnostic", async () => {
  const f = probeRelay(99);
  try {
    assert.equal(await f.relay.exitProcessIdentityWithRetry(0, "%1", 3, 1), null);
    assert.equal(f.calls(), 3, "bounded: exactly the configured attempts");
    const failed = f.db.getEvents(0, 5, "exit_process_probe_failed");
    assert.equal(failed.length, 1);
    assert.equal(JSON.parse(failed[0]!.payload).attempts, 3);
  } finally { f.db.close(); }
});

test("a tracked /exit pins its process through the retrying probe; the other callers keep the single bounded probe", () => {
  const relay = source("relay");
  const guarded = relay.slice(relay.indexOf("const exitProcess = command === \"/exit\""));
  assert.match(guarded.slice(0, 200), /exitProcessIdentityWithRetry\(slotNum, paneId\)/);
  assert.doesNotMatch(source("health"), /exitProcessIdentityWithRetry/, "health observers keep the bounded single probe");
});

/** PM-only exit armed directly (no handoff) with a relay that refuses the /exit before any effect. */
function refusedExit(reason: string) {
  const db = new MoPDatabase({ ...DEFAULT_CONFIG, dbPath: ":memory:" });
  db.logEvent(0, "SessionStart", "SessionStart", null, { session_id: "pm" });
  const relay = {
    observeSlotPane: async () => ({ paneId: "%40" }),
    captureExitOwner: () => ({ assignment: "PM", boot: 1, input: null, stop: 1 }),
    deliverGuardedToSlot: async () => ({ outcome: "refused_pre_effect", reason }),
    injectToPM() {}, sendToSlot() { throw Error("must not send to a dev"); },
  };
  const processor = new HookProcessor(db, relay as any) as any;
  db.setExitPending(true, false, true, "Run Skill(pm-handoff) mode boot first");
  return { db, processor, stop: () => processor.process(0, { type: "Stop", session_id: "pm" }) };
}

test("a refused_pre_effect PM exit posts ONE alert naming the reason, never blocks the Stop, and is not repeated", async () => {
  const f = refusedExit("claude_process_unknown");
  try {
    const alerts: { episode: string | null; reason: string }[] = [];
    f.processor.onPmExitRefusedTerminal = (terminal: { episode: string | null; reason: string }) => alerts.push(terminal);
    const episode = f.db.getExitStatus().episode;
    assert.deepEqual(await f.stop(), {}, "the Stop hook returns {} (rule 50: no gate)");
    assert.deepEqual(alerts, [{ episode, reason: "claude_process_unknown" }]);
    assert.equal(f.db.getExitStatus().continuation_delivery, "exit_refused");
    assert.deepEqual(await f.stop(), {});
    assert.equal(alerts.length, 1, "a later Stop of the ended episode never re-posts");
  } finally { f.db.close(); }
});

test("a throwing alert callback fails open: the refused terminal is still recorded and the Stop returns", async () => {
  const f = refusedExit("composer_not_empty");
  try {
    f.processor.onPmExitRefusedTerminal = () => { throw new Error("slack down"); };
    assert.deepEqual(await f.stop(), {});
    assert.equal(f.db.getExitStatus().exit_terminal?.reason, "composer_not_empty");
  } finally { f.db.close(); }
});

test("the server wires the refusal callback to ONE HeyDonna Alerts post and logs its receipt", () => {
  const server = source("server");
  const block = server.slice(server.indexOf("processor.onPmExitRefusedTerminal"), server.indexOf("healthChecker.onPmExitStall ="));
  assert.match(block, /slack-send\.sh/);
  assert.match(block, /ALERT_REMINDER_DEFAULT_CHANNEL/);
  assert.match(block, /terminal\.reason/, "the alert names the refusal reason");
  assert.match(block, /pm_exit_refused_alert/);
  assert.equal(ALERT_CHANNEL(), "C0ALZJHGE49");
});
function ALERT_CHANNEL(): string {
  return /ALERT_REMINDER_DEFAULT_CHANNEL = "(\w+)"/.exec(source("alertReminders"))![1]!;
}

test("rule 50/70: no new state, gate or timer in front of PM input; the refused terminal is not an arm owner", () => {
  const arm = source("pmRssArm");
  assert.doesNotMatch(arm, /exit_refused_terminal/);
  assert.doesNotMatch(source("hooks").slice(source("hooks").indexOf("onPmExitRefusedTerminal?.")).slice(0, 300), /decision|block:/);
});

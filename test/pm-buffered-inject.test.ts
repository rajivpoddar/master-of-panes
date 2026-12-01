import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { appendFileSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire, syncBuiltinESMExports } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import type { MoPDatabase } from "../src/db.js";
import type { TmuxRelay } from "../src/relay.js";

const digest = (value: string) => createHash("sha256").update(value).digest("hex");

async function fixture(home: string): Promise<void> {
  // Run the actual server, routes, relay and database in a private process.
  // Only terminal I/O and unrelated background work are replaced.
  const { expectedCheckoutPath } = await import("../src/paneIdentity.js");
  const checkout = expectedCheckoutPath(0);
  const rule = "─".repeat(40);
  const transcript = join(home, "pm.jsonl");
  writeFileSync(transcript, "");
  let input = "";
  let unreadable = false;
  let swallowed = 0;
  let delivery: string[] = [];
  let writes: string[] = [];
  let numberedPastes = 0;
  let interleaveNumberedPaste = false;
  const buffers = new Map<string, string>();
  const words = (text: string) => text.replace(/^'|'$/g, "");
  const execute = (command: string): string => {
    if (command.startsWith("git -C ") && command.endsWith("rev-parse --show-toplevel")) return `${checkout}\n`;
    const target = command.match(/ -t (\S+)/)?.[1];
    if (command.startsWith("tmux display-message")) {
      if (command.includes("#{pane_current_command}|#{pane_id}")) return "claude|%10|0:0.0|0\n";
      if (command.includes("#{pane_id}|#{pane_current_path}")) return `%10|${checkout}\n`;
    }
    if (command.startsWith("tmux list-panes")) return "%10\n";
    if (command.startsWith("tmux capture-pane") && target === "%10") {
      if (interleaveNumberedPaste && command.includes("-J")) {
        interleaveNumberedPaste = false;
        // An independent writer's numbered-slot paste happens between PM operations.
        execute("tmux paste-buffer -p -b numbered -t %11 -d");
      }
      if (unreadable) return "unrecognized screen\n";
      return `old queued message: ctrl+x ctrl+s to send now\n${rule}\n❯ ${input}\n${rule}\n`;
    }
    if (command.startsWith("tmux load-buffer")) {
      const [, name, path] = /^tmux load-buffer -b (\S+) (.+)$/.exec(command)!;
      buffers.set(words(name), readFileSync(words(path), "utf8"));
      return "";
    }
    if (command.startsWith("tmux paste-buffer") && target === "%11") {
      numberedPastes++;
      return "";
    }
    if (command.startsWith("tmux paste-buffer") && target === "%10") {
      const name = words(command.match(/ -b (\S+)/)![1]);
      const text = buffers.get(name);
      assert.notEqual(text, undefined);
      writes.push(`paste:${text}`);
      input += text;
      buffers.delete(name);
      return "";
    }
    if (command === "tmux send-keys -t %10 Enter") {
      writes.push("Enter");
      if (swallowed > 0) swallowed--;
      else if (input !== "") {
        delivery.push(input);
        appendFileSync(transcript, JSON.stringify({ type: "queue-operation", operation: "enqueue", timestamp: new Date().toISOString(), content: input }) + "\n");
        input = "";
      }
      return "";
    }
    throw new Error(`unexpected fixture shell command: ${command}`);
  };
  const childProcess = createRequire(import.meta.url)("node:child_process");
  childProcess.exec = (command: string, _options: unknown, callback: (err: unknown, stdout?: string, stderr?: string) => void) => {
    queueMicrotask(() => {
      try { callback(null, execute(command), ""); }
      catch (error) { callback(error); }
    });
  };
  syncBuiltinESMExports();

  const { LogManager } = await import("../src/logs.js");
  LogManager.prototype.enableLogging = async () => {};
  const { ProcessHealthChecker } = await import("../src/health.js");
  const { StuckDetector } = await import("../src/stuck.js");
  const { OpsAuditScheduler } = await import("../src/opsAudit.js");
  const { PMCadenceScheduler } = await import("../src/pmCadence.js");
  const { P0EscalationWatcher } = await import("../src/p0EscalationWatch.js");
  const { AlertReminderScheduler } = await import("../src/alertReminders.js");
  for (const { prototype } of [ProcessHealthChecker, StuckDetector, OpsAuditScheduler, PMCadenceScheduler, P0EscalationWatcher, AlertReminderScheduler]) {
    prototype.start = () => {};
  }
  const { TmuxRelay } = await import("../src/relay.js");
  const { withSlotSendLock } = await import("../src/slotSendLock.js");
  const setDatabase = TmuxRelay.prototype.setDatabase;
  let relay!: TmuxRelay;
  let db!: MoPDatabase;
  TmuxRelay.prototype.setDatabase = function (database) {
    relay = this;
    db = database;
    setDatabase.call(this, database);
  };
  const log = console.log;
  let listening!: (origin: string) => void;
  const ready = new Promise<string>((resolve) => { listening = resolve; });
  console.log = (...args) => {
    const endpoint = String(args[0]).match(/^\[mop\] Server listening on (127\.0\.0\.1:\d+)$/);
    if (endpoint) listening(`http://${endpoint[1]}`);
    log(...args);
  };
  await import("../src/server.js");
  const origin = await ready;
  db.logEvent(0, "SessionStart", null, null, { transcript_path: transcript });

  let serial = 0;
  for (const path of ["http", "relay"] as const) {
    for (const scenario of ["buffered", "empty", "stuck", "unreadable"] as const) {
      const a = `A-${path}-${scenario} `;
      const b = `B-${path}-${scenario}`;
      input = scenario === "empty" ? "" : a;
      unreadable = scenario === "unreadable";
      swallowed = scenario === "stuck" ? 2 : scenario === "unreadable" ? 1 : 0;
      [writes, delivery] = [[], []];
      const merged = scenario === "stuck" || scenario === "unreadable";
      const before = numberedPastes;
      interleaveNumberedPaste = scenario === "buffered";
      const key = `focused-pm-send-${++serial}`;
      if (path === "http") {
        const response = await fetch(`${origin}/slots/0/send`, {
          method: "POST",
          headers: { "content-type": "application/json", "idempotency-key": key },
          body: JSON.stringify({ command: b }),
        });
        const body = await response.json();
        assert.equal(body.success, !merged, JSON.stringify(body));
        assert.equal(response.status, merged ? 502 : 200, JSON.stringify(body));
        if (merged) {
          assert.equal(body.reason, "pm_inject_merged_after_timeout");
          assert.equal(body.zero_effect, false);
          assert.equal(db.getSendCustody(`0:${key}`)?.state, "ambiguous");
        } else {
          assert.equal(body.accepted, true);
        }
      } else {
        assert.equal(relay.injectToPMDirect(b), true);
        const until = Date.now() + 6_000;
        while (!delivery.some((text) => text.includes(b)) && Date.now() < until) {
          await new Promise((resolve) => setTimeout(resolve, 10));
        }
        await withSlotSendLock(0, async () => {});
      }
      assert.equal(numberedPastes - before, scenario === "buffered" ? 1 : 0);
      assert.deepEqual(writes, [...Array(scenario === "stuck" ? 2 : scenario === "empty" ? 0 : 1).fill("Enter"), `paste:${b}`, "Enter"], `${path}/${scenario}`);
      assert.deepEqual(delivery, merged ? [a + b] : scenario === "empty" ? [b] : [a, b], `${path}/${scenario}`);
      assert.equal(input, "");
      assert.equal(db.getPendingPMEventCount(), 0, "the fallback must not add a retry row");
      const receipt = db.getEvents(0, 1, "MOP_INJECT_MERGED_AFTER_TIMEOUT")[0];
      const payload = receipt && JSON.parse(receipt.payload);
      if (merged) assert.deepEqual(payload, {
        pane_id: "%10", buffered_sha256: unreadable ? null : digest(a.trim()), incoming_sha256: digest(b), message: b,
      });
      else assert.notEqual(payload?.incoming_sha256, digest(b));
    }
  }

  // An existing durable row is retained as ambiguous, not sent again or deleted.
  unreadable = false;
  swallowed = 2;
  input = "A-existing ";
  delivery = [];
  const b = "B-existing";
  const event = "cadence-focused-retained";
  db.enqueuePendingPMEvent(0, event, b);
  const [row] = db.peekPendingPMEvents();
  assert.equal(await relay.drainPMQueue(), 0);
  assert.deepEqual(delivery, ["A-existing B-existing"]);
  assert.equal(db.getPMQueueDeliveryState(0, event, b, row.enqueued_at), "ambiguous");
  assert.equal(await relay.drainPMQueue(), 0);
  assert.deepEqual(delivery, ["A-existing B-existing"]);
  assert.deepEqual(db.peekPendingPMEvents(), [row]);
}

if (process.argv[2] === "--server-fixture") {
  await fixture(process.env.HOME!);
  process.exit(0);
} else {
  test("real /slots/0/send and direct relay serialize buffered PM input; fallback keeps evidence without replay", { timeout: 40_000 }, async () => {
    const home = mkdtempSync(join(tmpdir(), "mop-buffered-inject-"));
    const child = spawn(process.execPath, ["--import", "tsx", fileURLToPath(import.meta.url), "--server-fixture"], {
      env: { HOME: home, PATH: "", MOP_DB_PATH: join(home, "state.db"), MOP_PORT: "0", MOP_PM_RUNTIME: "claude" },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let output = "";
    child.stdout.on("data", (chunk) => { output += chunk; });
    child.stderr.on("data", (chunk) => { output += chunk; });
    const closed = once(child, "close");
    const limit = setTimeout(() => child.kill("SIGKILL"), 35_000);
    try {
      const [code] = await closed;
      assert.equal(code, 0, output);
      assert.match(output, /MOP_INJECT_MERGED_AFTER_TIMEOUT/);
    } finally {
      clearTimeout(limit);
      // Only this fixture's exact mkdtemp path, after its child closed.
      rmSync(home, { recursive: true });
    }
  });
}

import assert from "node:assert/strict";
import test from "node:test";

import { PMCadenceScheduler, isFounderDevPostWindow } from "../src/pmCadence.js";

// Rajiv C0C7U35LBKR thread 1796702400.752199, ts 1796706687.742859: a skill, not a launchd job,
// posts the founder dev alert and attaches its hourly reminder. MoP queues the prompt Tue/Thu 09:30.
class FakeMopDb {
  private readonly config = new Map<string, string>();
  getConfig(key: string): string | null {
    return this.config.get(key) ?? null;
  }
  setConfig(key: string, value: string): void {
    this.config.set(key, value);
  }
  logEvent(): void {}
  hasPMQueueDelivery(): boolean {
    return false;
  }
}

class FakeRelay {
  injections: string[] = [];
  async submitToPM(message: string): Promise<{ ok: boolean }> {
    this.injections.push(message);
    return { ok: true };
  }
}

async function withClock<T>(at: Date, fn: () => Promise<T>): Promise<T> {
  const RealDate = Date;
  class FakeDate extends RealDate {
    constructor(...args: unknown[]) {
      if (args.length === 0) super(at.getTime());
      else super(...(args as [number]));
    }
    static now(): number {
      return at.getTime();
    }
  }
  globalThis.Date = FakeDate as DateConstructor;
  try {
    return await fn();
  } finally {
    globalThis.Date = RealDate;
  }
}

const isDevPost = (m: string) => m.includes("Skill(founder-dev-post)");
// December 2026: Mon 7, Tue 8, Wed 9, Thu 10, Fri 11.
const at = (day: number, h: number, m: number) => new Date(2026, 11, day, h, m, 0);

test("founder-dev-post is a listed cadence task with the pinned prompt", () => {
  const cadence = new PMCadenceScheduler(new FakeMopDb() as never, new FakeRelay() as never);
  const task = cadence.getStatus().tasks.find((t) => t.task === "founder-dev-post");
  assert.ok(task);
  assert.match(task.command, /Invoke Skill\(founder-dev-post\) via a background agent/);
  assert.equal(task.paused, false);
});

test("window is Tue/Thu from 09:30 local only", () => {
  assert.equal(isFounderDevPostWindow(at(8, 9, 29)), false);
  assert.equal(isFounderDevPostWindow(at(8, 9, 30)), true);
  assert.equal(isFounderDevPostWindow(at(10, 9, 30)), true);
  for (const day of [7, 9, 11, 12, 13]) assert.equal(isFounderDevPostWindow(at(day, 12, 0)), false, `day ${day}`);
});

test("scheduled tick queues the prompt once on Tue and Thu, never other days", async () => {
  const db = new FakeMopDb();
  const relay = new FakeRelay();
  const cadence = new PMCadenceScheduler(db as never, relay as never);
  for (const day of [7, 8, 9, 10, 11]) {
    for (const [h, m] of [[9, 0], [9, 29], [9, 31], [9, 41], [14, 0]]) {
      await withClock(at(day, h, m), () => cadence.tick("scheduled"));
    }
  }
  assert.equal(relay.injections.filter(isDevPost).length, 2);
});

test("it does not fire before 09:30 and a boot does not deliver it", async () => {
  const db = new FakeMopDb();
  const relay = new FakeRelay();
  const cadence = new PMCadenceScheduler(db as never, relay as never);
  await withClock(at(8, 9, 29), () => cadence.tick("scheduled"));
  assert.equal(relay.injections.filter(isDevPost).length, 0);
  await withClock(at(8, 12, 0), () => new PMCadenceScheduler(db as never, relay as never).tick("boot"));
  assert.equal(relay.injections.filter(isDevPost).length, 0);
});

test("same-day restart does not re-fire; paused task does not fire", async () => {
  const db = new FakeMopDb();
  const relay = new FakeRelay();
  await withClock(at(8, 9, 45), () => new PMCadenceScheduler(db as never, relay as never).tick("scheduled"));
  await withClock(at(8, 12, 0), () => new PMCadenceScheduler(db as never, relay as never).tick("boot"));
  await withClock(at(8, 12, 5), () => new PMCadenceScheduler(db as never, relay as never).tick("scheduled"));
  assert.equal(relay.injections.filter(isDevPost).length, 1);

  const pausedRelay = new FakeRelay();
  const paused = new PMCadenceScheduler(new FakeMopDb() as never, pausedRelay as never);
  paused.setPaused(true, "founder-dev-post");
  await withClock(at(10, 9, 45), () => paused.tick("scheduled"));
  assert.equal(pausedRelay.injections.filter(isDevPost).length, 0);
});

test("manual run injects the prompt and no other cadence prompt mentions Growth", async () => {
  const relay = new FakeRelay();
  const cadence = new PMCadenceScheduler(new FakeMopDb() as never, relay as never);
  const result = await cadence.runManual("founder-dev-post");
  assert.equal(result.task, "founder-dev-post");
  assert.equal(relay.injections.length, 1);
  assert.doesNotMatch(relay.injections[0], /growth/i);
});

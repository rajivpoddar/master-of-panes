import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, realpathSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { setImmediate, setTimeout } from "node:timers/promises";
import { CTO_MAX_OPEN_TURN_MS, CTO_PENDING_ACK_MS, DEFAULT_AGY_PROFILE } from "../src/agyAdapter.js";
import { CtoHealthChecker, CTO_RESTART_COOLDOWN_MS } from "../src/ctoHealth.js";
import { CtoTurnTracker } from "../src/ctoRoutes.js";
import { AGENT_COMMANDS, SLOT_AGENT_COMMANDS, ProcessHealthChecker } from "../src/health.js";
import { verifyCtoPane, type CtoPaneConfig, type CtoPaneSnapshot } from "../src/ctoPane.js";

const fx = (name: string) => readFileSync(new URL(`./fixtures/agy/${name}.txt`, import.meta.url), "utf8");

function fakeAgy() {
  let now = 10_000;
  const config: CtoPaneConfig = { paneId: "%7", session: "$2", agyHome: "/fake/agy home", cwd: "/fake/checkout", executable: "/fake/agy", launchCommand: "bash '/fake/agy home/.mop/launch-cto-agy.sh' --continue" };
  const tracker = new CtoTurnTracker(() => now);
  const inputs = { screen: fx("idle"), dead: false, available: true, owned: true, command: "agy", restartFails: false };
  const commands: string[] = [];
  const events: string[] = [];
  const health = new CtoHealthChecker({
    tracker, profile: DEFAULT_AGY_PROFILE, now: () => now, config: () => config,
    verify: async () => inputs.available ? { ok: true, snapshot: {
      ...config, pid: "100", dead: inputs.dead, inMode: false, currentPath: config.agyHome, currentCommand: inputs.command,
    } satisfies CtoPaneSnapshot } : { ok: false, reason: "identity_mismatch", detail: "fixture" },
    owns: async () => inputs.owned,
    capture: async () => inputs.screen,
    run: async (command) => {
      commands.push(command);
      if (inputs.restartFails) throw new Error("simulated timeout");
      return { stdout: "", stderr: "" };
    },
    log: (event) => { events.push(event); },
  });
  return { tracker, inputs, health, commands, events, advance: (ms: number) => { now += ms; },
    tick: async (count: number) => { for (let i = 0; i < count; i++) { now += 30_000; await health.check(); } } };
}

test("checkAll includes independent CTO health while numbered/PM agent tests retain their original command set", async () => {
  const f = fakeAgy();
  f.inputs.dead = true;
  const checker = new ProcessHealthChecker({ getPendingPMEventCount: () => 0 } as never, {} as never);
  Object.assign(checker, { ctoHealth: f.health, getPaneCommand: async () => "claude" });
  await checker.checkAll(true);
  await setImmediate();
  assert.equal(AGENT_COMMANDS.has("agy"), true);
  assert.equal(SLOT_AGENT_COMMANDS.has("agy"), false);
  assert.deepEqual(f.events, ["cto_restart_submitted"]);
  assert.match(f.commands[0], /respawn-pane -t %7 .*--continue/);
  assert.doesNotMatch(f.commands[0], /respawn-pane -k/);
});

test("fake agy: idle and long reviews do not wedge; a frozen overlong busy turn probes then respawns", async () => {
  const f = fakeAgy();
  await f.tick(15);
  f.inputs.screen = fx("busy");
  f.tracker.record({ hookEventName: "PreInvocation", lastUserInput: "review", invocationNum: 0 });
  await f.tick(25);
  assert.deepEqual(f.commands, []);
  f.advance(CTO_MAX_OPEN_TURN_MS);
  await f.tick(1);
  assert.deepEqual(f.commands, ["kill -WINCH 100"]);
  await f.tick(4);
  assert.equal(f.commands.length, 2);
  assert.match(f.commands[1], /respawn-pane -k -t %7/);
  assert.deepEqual(f.events, ["cto_wedge_probe", "cto_restart_submitted"]);
  assert.equal(f.tracker.openAgeMs(), null);
});

test("fake agy: activity after redraw, operator text and foreign images are not killed", async () => {
  const f = fakeAgy();
  f.tracker.markPending();
  f.advance(CTO_PENDING_ACK_MS);
  await f.tick(6);
  assert.deepEqual(f.commands, ["kill -WINCH 100"]);
  f.tracker.record({ hookEventName: "Stop", fullyIdle: true });
  await f.tick(4);
  f.inputs.screen = fx("typed");
  await f.tick(12);
  f.inputs.screen = fx("busy");
  f.inputs.owned = false;
  await f.tick(12);
  f.inputs.available = false;
  await f.tick(12);
  assert.deepEqual(f.commands, ["kill -WINCH 100"]);
});

test("fake agy: failed restart attempts consume the CTO budget and cooldown", async () => {
  const f = fakeAgy();
  f.inputs.dead = true;
  f.inputs.restartFails = true;
  await f.tick(2);
  assert.equal(f.commands.length, 1);
  for (let i = 0; i < 4; i++) { f.advance(CTO_RESTART_COOLDOWN_MS); await f.tick(1); }
  assert.equal(f.commands.length, 3);
  assert.deepEqual(f.events, ["cto_restart_unconfirmed", "cto_restart_unconfirmed", "cto_restart_unconfirmed", "cto_restart_budget_exhausted"]);
});


test("real isolated tmux retains and recovers only CTO at 0:0.1 without changing PM", async (t) => {
  const scratch = realpathSync(mkdtempSync(join(tmpdir(), "cto agy tmux test-")));
  const socket = `mop-cto-health-test-${process.pid}`;
  const tmux = (...args: string[]) => execFileSync("tmux", ["-L", socket, "-f", "/dev/null", ...args], { encoding: "utf8", timeout: 3_000 });
  tmux("new-session", "-d", "-s", "0", "-n", "heydonna-app", "/bin/sleep", "30");
  t.after(() => { tmux("kill-server"); }); // Only the socket created by this fixture.
  const pmState = () => tmux("display-message", "-t", "0:0.0", "-p", "#{pane_id}|#{pane_pid}|#{remain-on-exit}");
  const originalPM = pmState();
  const paneId = tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", "0:0.0", "-c", scratch,
    "/bin/sleep", "30").trim();
  assert.equal(tmux("display-message", "-t", "0:0.1", "-p", "#{pane_id}").trim(), paneId);
  const session = tmux("display-message", "-t", paneId, "-p", "#{session_id}").trim();
  const pid = tmux("display-message", "-t", paneId, "-p", "#{pane_pid}").trim();
  tmux("set-option", "-p", "-t", paneId, "remain-on-exit", "on");
  assert.equal(pmState(), originalPM);
  process.kill(Number(pid), "SIGTERM");
  for (let i = 0; i < 30 && tmux("display-message", "-t", paneId, "-p", "#{pane_dead}").trim() !== "1"; i++) await setTimeout(20);
  const base = { paneId, session, agyHome: scratch, cwd: scratch, executable: "/bin/sleep", launchCommand: "/bin/sleep 20" };
  const run = async (command: string) => ({
    stdout: execFileSync("/bin/bash", ["-c", command.replace(/^tmux /, `tmux -L ${socket} `)], { encoding: "utf8", timeout: 3_000 }), stderr: "",
  });
  const events: string[] = [];
  const health = new CtoHealthChecker({
    tracker: new CtoTurnTracker(), profile: DEFAULT_AGY_PROFILE,
    config: () => base, verify: (cfg) => verifyCtoPane(cfg, run, undefined, true), owns: async () => false,
    capture: async () => "", run, log: (event) => { events.push(event); },
  });
  assert.equal(tmux("display-message", "-t", paneId, "-p", "#{pane_dead}").trim(), "1");
  await health.check();
  assert.deepEqual(events, ["cto_restart_submitted"]);
  const next = await verifyCtoPane(base, run);
  assert.ok(next.ok, JSON.stringify(next));
  assert.equal(next.snapshot.paneId, paneId);
  assert.notEqual(next.snapshot.pid, pid);
  assert.equal(pmState(), originalPM);
});

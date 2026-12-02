import assert from "node:assert/strict";
import test from "node:test";

import { loadCtoPaneConfig, parseEnvFile, verifyCtoPane, CTO_SLOT_ID } from "../src/ctoPane.js";
import { verifyPaneIdentity } from "../src/paneIdentity.js";

const pmPaneId = "%11";
const pmHome = "/Users/rajiv/Downloads/projects/heydonna-app";
const cfg = { paneId: "%12", session: "0", agyHome: "/h/.local/share/heydonna-cto-agy", cwd: pmHome, launchCommand: "x", executable: "/h/bin/agy" };
const ctoLine = (overrides: Partial<{ paneId: string; session: string; windowIndex: string; paneIndex: string; dead: string; cwd: string }> = {}) => {
  const { paneId = cfg.paneId, session = cfg.session, windowIndex = "0", paneIndex = "1", dead = "0", cwd = cfg.cwd } = overrides;
  return `${paneId}|$2|${session}|${windowIndex}|${paneIndex}|${dead}|0|100|${dead === "1" ? "" : "agy"}|${cwd}`;
};
const run = (line: string | Error) => async () => {
  if (line instanceof Error) throw line;
  return { stdout: `${line}\n`, stderr: "" };
};

test("parseEnvFile handles quotes, export and comments", () => {
  assert.deepEqual(parseEnvFile("# c\nexport CTO_TMUX_PANE=%3\nCTO_TMUX_SESSION='ops'\nbad line\n"), {
    CTO_TMUX_PANE: "%3",
    CTO_TMUX_SESSION: "ops",
  });
});

test("loadCtoPaneConfig: env wins over file; missing file is unconfigured", () => {
  const empty = loadCtoPaneConfig({}, () => { throw new Error("ENOENT"); }, "/home/u");
  assert.equal(empty.paneId, "");
  assert.equal(empty.agyHome, "/home/u/.local/share/heydonna-cto-agy");
  const c = loadCtoPaneConfig({ CTO_TMUX_PANE: "%9" }, () => "CTO_TMUX_PANE=%1\nCTO_TMUX_SESSION=ops\n", "/home/u");
  assert.equal(c.paneId, "%9");
  assert.equal(c.session, "ops");
});

test("verifyCtoPane: accepts pinned 0:0.1 regardless of the shared window name", async () => {
  const ok = await verifyCtoPane(cfg, run(ctoLine()));
  assert.ok(ok.ok);
  assert.equal(ok.snapshot.paneId, cfg.paneId);
});

test("verifyCtoPane: refuses pane 0 even when the PM ID is mispinned and cwd matches the app", async () => {
  const pm = run(ctoLine({ paneId: pmPaneId, paneIndex: "0" }));
  const r = await verifyCtoPane({ ...cfg, paneId: pmPaneId }, pm);
  assert.ok(!r.ok);
  assert.equal(r.reason, "identity_mismatch");
  assert.match(r.detail, /pane 0/);
});

test("verifyCtoPane: rejects mismatched IDs, session, location and cwd and handles missing/dead probes", async () => {
  const cases: Array<[string, string]> = [
    [ctoLine({ paneId: pmPaneId, paneIndex: "0", cwd: pmHome }), "identity_mismatch"],
    [ctoLine({ paneId: "%13" }), "identity_mismatch"],
    [ctoLine({ session: "other" }), "identity_mismatch"],
    [ctoLine({ windowIndex: "4" }), "identity_mismatch"],
    [ctoLine({ paneIndex: "2" }), "identity_mismatch"],
    [ctoLine({ cwd: cfg.agyHome }), "identity_mismatch"],
    [ctoLine({ dead: "1" }), "pane_unavailable"],
    ["garbage", "pane_unavailable"],
  ];
  for (const [line, reason] of cases) {
    const r = await verifyCtoPane(cfg, run(line));
    assert.equal(r.ok, false, line);
    if (!r.ok) assert.equal(r.reason, reason, line);
  }
  const gone = await verifyCtoPane(cfg, run(new Error("can't find pane")));
  assert.equal(gone.ok, false);
});

test("verifyCtoPane: unconfigured fails closed without touching tmux", async () => {
  let called = false;
  const r = await verifyCtoPane({ ...cfg, paneId: "" }, async () => { called = true; return { stdout: "", stderr: "" }; });
  assert.equal(r.ok, false);
  assert.equal(called, false);
});

test("CTO pseudo-slot is rejected by the PM/dev identity verifier", async () => {
  assert.equal(CTO_SLOT_ID, 9);
  const r = await verifyPaneIdentity(CTO_SLOT_ID, async () => { throw new Error("must not run tmux"); });
  assert.equal(r.ok, false);
  if (!r.ok) assert.equal(r.reason, "unknown_slot");
});

test("verifyCtoPane: recognizes session ID and admits a pinned dead pane to health", async () => {
  const r = await verifyCtoPane({ ...cfg, session: "$2" }, run(ctoLine({ dead: "1" })), undefined, true);
  assert.ok(r.ok && r.snapshot.dead);
});

test("verifyPaneIdentity(0): fallback excludes pinned CTO ID at another index as well as pane 1", async () => {
  const previous = process.env.CTO_TMUX_PANE;
  process.env.CTO_TMUX_PANE = cfg.paneId;
  try {
    const pm = await verifyPaneIdentity(0, async (command) => {
      if (command.startsWith("tmux display-message")) return { stdout: "", stderr: "" };
      if (command.startsWith("tmux list-panes")) return { stdout: `0|${pmPaneId}|${pmHome}\n1|%99|${pmHome}\n2|${cfg.paneId}|${pmHome}\n`, stderr: "" };
      if (command.startsWith("git -C")) return { stdout: `${pmHome}\n`, stderr: "" };
      assert.fail(`unexpected probe: ${command}`);
    });
    assert.ok(pm.ok, JSON.stringify(pm));
    assert.equal(pm.snapshot.paneId, pmPaneId);
  } finally {
    if (previous === undefined) delete process.env.CTO_TMUX_PANE;
    else process.env.CTO_TMUX_PANE = previous;
  }
});

test("verifyPaneIdentity(0): direct lookup and shared-window fallback resolve only the PM checkout", async () => {
  for (const useFallback of [false, true]) {
    const probes: string[] = [];
    const pm = await verifyPaneIdentity(0, async (command) => {
      probes.push(command);
      if (command.startsWith("tmux display-message -t 0:0.0 ")) {
        if (useFallback) return { stdout: "", stderr: "" };
        return { stdout: `${pmPaneId}|${pmHome}\n`, stderr: "" };
      }
      if (command.startsWith("tmux list-panes -t 0:0 ")) {
        return { stdout: `0|${pmPaneId}|${pmHome}\n1|${cfg.paneId}|${pmHome}\n`, stderr: "" };
      }
      if (command === `git -C '${pmHome}' rev-parse --show-toplevel`) return { stdout: `${pmHome}\n`, stderr: "" };
      if (command === `git -C '${cfg.agyHome}' rev-parse --show-toplevel`) throw new Error("not a git repository");
      assert.fail(`unexpected probe: ${command}`);
    });
    assert.ok(pm.ok, JSON.stringify(pm));
    assert.equal(pm.snapshot.paneId, pmPaneId);
    assert.equal(pm.snapshot.address, "0:0.0");
    assert.equal(probes.filter((command) => command.startsWith(`git -C '${pmHome}' `)).length, 1);
  }
});

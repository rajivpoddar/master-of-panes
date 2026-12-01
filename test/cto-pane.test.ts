import assert from "node:assert/strict";
import test from "node:test";

import { loadCtoPaneConfig, parseEnvFile, verifyCtoPane, CTO_SLOT_ID } from "../src/ctoPane.js";
import { verifyPaneIdentity } from "../src/paneIdentity.js";

const cfg = { paneId: "%12", session: "ops", windowName: "cto-agy", agyHome: "/h/agy", launchCommand: "x", executable: "/h/bin/agy" };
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

test("verifyCtoPane: ok only for the pinned pane, session, window and cwd", async () => {
  const ok = await verifyCtoPane(cfg, run("%12|$2|ops|1|cto-agy|0|0|100|agy|/h/agy"));
  assert.equal(ok.ok, true);
  const cases: Array<[string, string]> = [
    ["%13|$2|ops|1|cto-agy|0|0|100|agy|/h/agy", "identity_mismatch"],
    ["%12|$2|other|1|cto-agy|0|0|100|agy|/h/agy", "identity_mismatch"],
    ["%12|$2|ops|1|heydonna-app|0|0|100|claude|/h/agy", "identity_mismatch"],
    ["%12|$2|ops|1|cto-agy|0|0|100|agy|/Users/rajiv/Downloads/projects/heydonna-app", "identity_mismatch"],
    ["%12|$2|ops|1|cto-agy|1|0|100|agy|/h/agy", "pane_unavailable"],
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

test("verifyCtoPane: recognizes session ID and admits only a pinned dead pane to health", async () => {
  const dead = run("%12|$2|ops|1|cto-agy|1|0|100||/h/agy");
  const r = await verifyCtoPane({ ...cfg, session: "$2" }, dead, undefined, true);
  assert.ok(r.ok && r.snapshot.dead);
  const pm = await verifyCtoPane({ ...cfg, session: "$2" }, run("%12|$2|0|0|cto-agy|0|0|100|agy|/h/agy"));
  assert.equal(pm.ok, false);
});

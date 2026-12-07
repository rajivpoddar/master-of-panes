import test from "node:test";
import assert from "node:assert/strict";
import { isClaudePaneCommand } from "../src/claudePane.js";
import type { execShell } from "../src/asyncCommand.js";

const pid = async () => "89431";
const shell = (comm: string): typeof execShell => async (command) => {
  assert.equal(command, "ps -p 89431 -o comm=");
  return { stdout: comm, stderr: "" };
};

test("claude command passes without ps", async () => {
  assert.equal(await isClaudePaneCommand("claude", async () => { throw Error(); }, shell("zsh")), true);
});
test("version command passes with claude process", async () => {
  assert.equal(await isClaudePaneCommand("2.1.337", pid, shell("/usr/bin/claude\n")), true);
});
test("version command refuses another process", async () => {
  assert.equal(await isClaudePaneCommand("2.1.337", pid, shell("zsh")), false);
});
test("version command refuses ps failure", async () => {
  assert.equal(await isClaudePaneCommand("2.1.337", pid, async () => { throw Error(); }), false);
});
test("version command refuses invalid pid without ps", async () => {
  assert.equal(await isClaudePaneCommand("2.1.337", async () => "1; bad", async () => { throw Error(); }), false);
});

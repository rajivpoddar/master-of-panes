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
test("version command passes when claude is a direct child of a shell", async () => {
  const childShell: typeof execShell = async (command) => {
    if (command === "ps -p 89431 -o comm=") return { stdout: "-zsh\n", stderr: "" };
    if (command === "pgrep -P 89431") return { stdout: "70736\n", stderr: "" };
    if (command === "ps -p 70736 -o comm=") return { stdout: "/usr/local/bin/claude\n", stderr: "" };
    throw new Error(`unexpected command: ${command}`);
  };
  assert.equal(await isClaudePaneCommand("2.1.339", pid, childShell), true);
});
test("version command refuses shell with non-claude child", async () => {
  const childShell: typeof execShell = async (command) => {
    if (command === "ps -p 89431 -o comm=") return { stdout: "-zsh\n", stderr: "" };
    if (command === "pgrep -P 89431") return { stdout: "70736\n", stderr: "" };
    if (command === "ps -p 70736 -o comm=") return { stdout: "python3\n", stderr: "" };
    throw new Error(`unexpected command: ${command}`);
  };
  assert.equal(await isClaudePaneCommand("2.1.339", pid, childShell), false);
});
test("bare shell command is refused without ps even if claude child exists", async () => {
  assert.equal(await isClaudePaneCommand("zsh", async () => { throw Error(); }, async () => { throw Error(); }), false);
});

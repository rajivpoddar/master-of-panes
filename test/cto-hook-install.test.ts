import assert from "node:assert/strict";
import { execFile, execFileSync } from "node:child_process";
import { mkdtempSync, realpathSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const exec = promisify(execFile);
const install = fileURLToPath(new URL("../scripts/slack-cutover/install-cto-agy.py", import.meta.url));

test("dedicated launcher and fake agy relay native invocation/Stop hooks and fail open", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-hook-test-")));
  execFileSync("python3", ["-I", install, home]);
  const settings = JSON.parse(readFileSync(join(home, ".agents/hooks.json"), "utf8"));
  assert.deepEqual(Object.keys(settings["mop-cto-lifecycle"]), ["PreInvocation", "PostInvocation", "Stop"]);
  const agy = join(home, "fake-agy");
  writeFileSync(agy, `#!/usr/bin/env python3
import json, os, subprocess, sys
assert sys.argv[1:] == ['--continue']
assert str(os.getpid()) == os.environ['MOP_CTO_AGY_PID']
settings = json.load(open(".agents/hooks.json"))["mop-cto-lifecycle"]
for event in ('PreInvocation', 'PostInvocation', 'Stop'):
    cmd = settings[event][0]['command']
    p = {'hookEventName': event, 'conversationId': 'fixture', 'lastUserInput': 'fixture input', 'invocationNum': 0, 'cwd': os.getcwd()}
    if event == 'Stop': p['fullyIdle'] = True
    r = subprocess.run(cmd, shell=True, input=json.dumps(p), text=True, capture_output=True)
    assert r.returncode == 0 and json.loads(r.stdout) == {}, r.stderr
`, { mode: 0o700 });
  const rows: Array<{ path?: string; auth?: string; body: Record<string, unknown> }> = [];
  const server = createServer(async (req, res) => {
    let text = "";
    for await (const piece of req) text += piece;
    rows.push({ path: req.url, auth: req.headers.authorization, body: JSON.parse(text) });
    res.end("{}");
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as { port: number };
  const launch = () => exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh"), "--continue"], {
    env: { ...process.env, AGY_BIN: agy, MOP_PORT: String(port), TMUX_PANE: "%7" },
  });
  try { await launch(); } finally { await new Promise<void>((resolve) => server.close(() => resolve())); }
  assert.deepEqual(rows.map((row) => row.body.hookEventName), Object.keys(settings["mop-cto-lifecycle"]));
  assert.ok(rows.every((row) => row.path === "/hooks/cto" && row.body.paneId === "%7" && row.body.cwd === home));
  const token = readFileSync(join(home, ".mop/hook-token"), "utf8").trim();
  assert.ok(rows.every((row) => row.auth === `Bearer ${token}` && row.body.agentPid === rows[0].body.agentPid));
  assert.equal(rows[0].body.lastUserInput, "fixture input");
  assert.equal(rows[1].body.lastUserInput, undefined);
  assert.equal(rows[2].body.fullyIdle, true);
  await launch(); // refused connection => no hook veto, even through the generated settings
});

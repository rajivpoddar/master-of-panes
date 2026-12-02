import assert from "node:assert/strict";
import { execFile, execFileSync, spawn } from "node:child_process";
import { mkdtempSync, realpathSync, readFileSync, readlinkSync, writeFileSync } from "node:fs";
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
  const appCwd = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-app-")));
  const gemini = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-gemini-")));
  writeFileSync(agy, `#!/usr/bin/env python3
import json, os, subprocess, sys
assert sys.argv[1:3] == ['--agent', os.environ['CTO_AGENT']]
assert sys.argv[3:] == ['--continue']
assert str(os.getpid()) == os.environ['MOP_CTO_AGY_PID']
hooks = os.path.join(os.environ['AGY_HOME'], '.agents', 'hooks.json')
assert os.getcwd() != os.environ['AGY_HOME']
assert not os.path.exists(os.path.join(os.getcwd(), '.agents', 'hooks.json'))
settings = json.load(open(hooks))["mop-cto-lifecycle"]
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
    env: {
      ...process.env,
      AGY_BIN: agy,
      MOP_PORT: String(port),
      TMUX_PANE: "%7",
      CTO_APP_CWD: appCwd,
      CTO_GEMINI_CONFIG: gemini,
      CTO_AGENT: "heydonna-cto",
    },
  });
  try { await launch(); } finally { await new Promise<void>((resolve) => server.close(() => resolve())); }
  assert.equal(readlinkSync(join(gemini, "hooks.json")), join(home, ".agents/hooks.json"));
  assert.equal(readlinkSync(join(gemini, "agents/heydonna-cto")), join(home, "agents/heydonna-cto"));
  assert.deepEqual(rows.map((row) => row.body.hookEventName), Object.keys(settings["mop-cto-lifecycle"]));
  assert.ok(rows.every((row) => row.path === "/hooks/cto" && row.body.paneId === "%7" && row.body.cwd === appCwd));
  const token = readFileSync(join(home, ".mop/hook-token"), "utf8").trim();
  assert.ok(rows.every((row) => row.auth === `Bearer ${token}` && row.body.agentPid === rows[0].body.agentPid));
  assert.equal(rows[0].body.lastUserInput, "fixture input");
  assert.equal(rows[1].body.lastUserInput, undefined);
  assert.equal(rows[2].body.fullyIdle, true);
  await launch(); // refused connection => no hook veto, even through the generated settings
});

test("sprinto-query posts the helper header and does not print it", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-sprinto-")));
  execFileSync("python3", ["-I", install, home]);
  const secret = "secret-token-not-for-logs";
  const helper = join(home, "headers.py");
  writeFileSync(helper, `import json\nprint(json.dumps({"Authorization": ${JSON.stringify(secret)}}))\n`);
  const seen: string[] = [];
  const server = createServer(async (req, res) => {
    seen.push(String(req.headers.authorization || ""));
    res.end('{"jsonrpc":"2.0","result":{"ok":true}}');
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as { port: number };
  const result = await new Promise<{ code: number | null; stdout: string; stderr: string }>((resolve, reject) => {
    const child = spawn(join(home, "bin/sprinto-query"), [], {
      env: { ...process.env, SPRINTO_HEADER_HELPER: helper, SPRINTO_MCP_URL: `http://127.0.0.1:${port}/mcp` },
    });
    let stdout = "";
    let stderr = "";
    const timer = setTimeout(() => { child.kill(); reject(new Error("sprinto-query timed out")); }, 5000);
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("error", (error) => { clearTimeout(timer); reject(error); });
    child.on("close", (code) => { clearTimeout(timer); resolve({ code, stdout, stderr }); });
    child.stdin.end('{"jsonrpc":"2.0","id":1,"method":"ping"}');
  });
  try {
    assert.equal(result.code, 0);
    assert.equal(result.stdout.includes(secret), false);
    assert.equal(result.stderr.includes(secret), false);
    assert.match(result.stdout, /"ok":true/);
    assert.deepEqual(seen, [secret]);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
  const agent = readFileSync(join(home, "agents/heydonna-cto/agent.md"), "utf8");
  assert.match(agent, /^name: heydonna-cto$/m);
  assert.match(agent, /bin\/sprinto-query/);
  assert.equal(agent.includes("\n+ "), false);
});

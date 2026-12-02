import assert from "node:assert/strict";
import { execFile, execFileSync, spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readlinkSync, realpathSync, renameSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const exec = promisify(execFile);
const install = fileURLToPath(new URL("../scripts/slack-cutover/install-cto-agy.py", import.meta.url));

function pinHomeFor(paneId: string): string {
  const pinHome = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-home-")));
  mkdirSync(join(pinHome, ".config/heydonna"), { recursive: true, mode: 0o700 });
  writeFileSync(join(pinHome, ".config/heydonna/cto-tmux-pane.env"), `CTO_TMUX_PANE='${paneId}'\n`, { mode: 0o600 });
  return pinHome;
}

function listen(): Promise<{ port: number; rows: Array<{ path?: string; auth?: string; body: string }>; close: () => Promise<void> }> {
  const rows: Array<{ path?: string; auth?: string; body: string }> = [];
  const server = createServer(async (req, res) => {
    let text = "";
    for await (const piece of req) text += piece;
    rows.push({ path: req.url, auth: req.headers.authorization, body: text });
    res.end("{}");
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address() as { port: number };
      resolve({
        port,
        rows,
        close: () => new Promise((done) => server.close(() => done())),
      });
    });
  });
}

function runHook(hook: string, env: NodeJS.ProcessEnv, stdin: "block" | string): Promise<{ code: number | null; stdout: string; timedOut: boolean }> {
  return new Promise((resolve, reject) => {
    const child = spawn("python3", ["-I", hook], { env, stdio: ["pipe", "pipe", "pipe"] });
    let stdout = "";
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      child.kill("SIGKILL");
    }, 2000);
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.on("error", (error) => { clearTimeout(timer); reject(error); });
    child.on("close", (code) => {
      clearTimeout(timer);
      child.stdin.destroy();
      resolve({ code, stdout, timedOut });
    });
    if (stdin !== "block") child.stdin.end(stdin);
  });
}

test("dedicated launcher and fake agy relay native invocation/Stop hooks and fail open", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-hook-test-")));
  const pinHome = pinHomeFor("%7");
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
context = open(os.path.join(os.environ['AGY_HOME'], '.mop', 'launcher-context')).read()
assert f"MOP_CTO_AGY_PID={os.getpid()}\\n" in context
assert f"CTO_TMUX_PANE={os.environ['TMUX_PANE']}\\n" in context
settings = json.load(open(hooks))["mop-cto-lifecycle"]
for event in ('PreInvocation', 'PostInvocation', 'Stop'):
    cmd = settings[event][0]['command']
    p = {'hookEventName': event, 'conversationId': 'fixture', 'lastUserInput': 'fixture input', 'invocationNum': 0, 'cwd': os.getcwd()}
    if event == 'Stop': p['fullyIdle'] = True
    r = subprocess.run(cmd, shell=True, input=json.dumps(p), text=True, capture_output=True)
    assert r.returncode == 0 and json.loads(r.stdout) == {}, r.stderr
`, { mode: 0o700 });
  const server = await listen();
  const launch = () => exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh"), "--continue"], {
    env: {
      ...process.env,
      HOME: pinHome,
      AGY_BIN: agy,
      MOP_PORT: String(server.port),
      TMUX_PANE: "%7",
      CTO_APP_CWD: appCwd,
      CTO_GEMINI_CONFIG: gemini,
      CTO_AGENT: "heydonna-cto",
    },
  });
  try { await launch(); } finally { await server.close(); }
  assert.equal(readlinkSync(join(gemini, "hooks.json")), join(home, ".agents/hooks.json"));
  assert.equal(readlinkSync(join(gemini, "agents/heydonna-cto")), join(home, "agents/heydonna-cto"));
  const bodies = server.rows.map((row) => JSON.parse(row.body));
  assert.deepEqual(bodies.map((body) => body.hookEventName), Object.keys(settings["mop-cto-lifecycle"]));
  assert.ok(server.rows.every((row) => row.path === "/hooks/cto"));
  assert.ok(bodies.every((body) => body.paneId === "%7" && body.cwd === appCwd));
  const token = readFileSync(join(home, ".mop/hook-token"), "utf8").trim();
  assert.ok(server.rows.every((row) => row.auth === `Bearer ${token}`));
  assert.equal(bodies[0].lastUserInput, "fixture input");
  assert.equal(bodies[1].lastUserInput, undefined);
  assert.equal(bodies[2].fullyIdle, true);
  assert.equal(bodies[0].agentPid, bodies[1].agentPid);
  assert.equal(server.rows.length, 3);
  await launch(); // refused connection => no hook veto, even through the generated settings
});

test("pushya pane and ordinary agy emit zero CTO requests and do not read the prompt or token", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-gate-")));
  const pinHome = pinHomeFor("%7");
  execFileSync("python3", ["-I", install, home]);
  writeFileSync(join(home, ".mop/launcher-context"), `CTO_TMUX_PANE=%7\nMOP_CTO_AGY_PID=4242\nAGY_HOME=${home}\n`, { mode: 0o600 });
  const hook = join(home, ".mop/agy-hook-relay.py");
  const token = join(home, ".mop/hook-token");
  const saved = join(home, ".mop/hook-token.real");
  renameSync(token, saved);
  execFileSync("mkfifo", [token]);
  const server = await listen();
  const base = { HOME: pinHome, PATH: process.env.PATH, MOP_PORT: String(server.port) };
  const prompt = JSON.stringify({ hookEventName: "PreInvocation", conversationId: "x", lastUserInput: "PUSHYA PROMPT SECRET", invocationNum: 0, cwd: "/tmp" });
  const cases: Array<{ name: string; env: NodeJS.ProcessEnv; stdin: "block" | string }> = [
    { name: "pushya unread", env: { ...base, TMUX_PANE: "%55", AGY_HOME: home }, stdin: "block" },
    { name: "pushya prompt present", env: { ...base, TMUX_PANE: "%55", AGY_HOME: home }, stdin: prompt },
    { name: "ordinary unread", env: { ...base }, stdin: "block" },
    { name: "ordinary prompt present", env: { ...base, AGY_HOME: home }, stdin: prompt },
    { name: "stale launcher pid", env: { ...base, TMUX_PANE: "%7", AGY_HOME: home, MOP_CTO_AGY_PID: "1" }, stdin: "block" },
    { name: "stale launcher pid with prompt", env: { ...base, TMUX_PANE: "%7", AGY_HOME: home, MOP_CTO_AGY_PID: "1" }, stdin: prompt },
  ];
  try {
    for (const item of cases) {
      const result = await runHook(hook, item.env, item.stdin);
      assert.equal(result.timedOut, false, item.name);
      assert.equal(result.code, 0, item.name);
      assert.deepEqual(JSON.parse(result.stdout), {}, item.name);
    }
    assert.deepEqual(server.rows, []);
    renameSync(token, join(home, ".mop/hook-token.fifo"));
    renameSync(saved, token);
    const allowed = await runHook(hook, { ...base, TMUX_PANE: "%7", AGY_HOME: home, MOP_CTO_AGY_PID: "4242" }, prompt);
    assert.equal(allowed.timedOut, false);
    assert.equal(allowed.code, 0);
    assert.equal(server.rows.length, 1);
    assert.equal(JSON.parse(server.rows[0].body).lastUserInput, "PUSHYA PROMPT SECRET");
    assert.equal(JSON.parse(server.rows[0].body).paneId, "%7");
  } finally {
    await server.close();
  }
});

test("recovery rebinds launcher context before agy starts and a stale pid emits nothing", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-recover-")));
  const pinHome = pinHomeFor("%7");
  execFileSync("python3", ["-I", install, home]);
  const appCwd = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-recover-app-")));
  const gemini = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-recover-gemini-")));
  const pidFile = join(home, "agy.pid");
  const agy = join(home, "fake-agy");
  writeFileSync(agy, `#!/usr/bin/env python3
import os
open(os.environ["PID_FILE"], "w").write(os.environ["MOP_CTO_AGY_PID"])
`, { mode: 0o700 });
  const launch = () => exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh"), "--continue"], {
    env: {
      ...process.env,
      HOME: pinHome,
      AGY_BIN: agy,
      PID_FILE: pidFile,
      TMUX_PANE: "%7",
      CTO_APP_CWD: appCwd,
      CTO_GEMINI_CONFIG: gemini,
      CTO_AGENT: "heydonna-cto",
    },
  });
  await launch();
  const first = readFileSync(pidFile, "utf8").trim();
  assert.match(readFileSync(join(home, ".mop/launcher-context"), "utf8"), new RegExp(`MOP_CTO_AGY_PID=${first}\\n`));
  await launch();
  const second = readFileSync(pidFile, "utf8").trim();
  assert.notEqual(first, second);
  const context = readFileSync(join(home, ".mop/launcher-context"), "utf8");
  assert.match(context, new RegExp(`MOP_CTO_AGY_PID=${second}\\n`));
  assert.doesNotMatch(context, new RegExp(`MOP_CTO_AGY_PID=${first}\\n`));
  const server = await listen();
  const hook = join(home, ".mop/agy-hook-relay.py");
  const stale = await runHook(hook, {
    HOME: pinHome,
    PATH: process.env.PATH,
    MOP_PORT: String(server.port),
    TMUX_PANE: "%7",
    AGY_HOME: home,
    MOP_CTO_AGY_PID: first,
  }, JSON.stringify({ hookEventName: "PreInvocation", lastUserInput: "stale prompt", invocationNum: 0, cwd: appCwd }));
  assert.equal(stale.timedOut, false);
  assert.deepEqual(server.rows, []);
  const current = await runHook(hook, {
    HOME: pinHome,
    PATH: process.env.PATH,
    MOP_PORT: String(server.port),
    TMUX_PANE: "%7",
    AGY_HOME: home,
    MOP_CTO_AGY_PID: second,
  }, JSON.stringify({ hookEventName: "PreInvocation", lastUserInput: "recovered prompt", invocationNum: 0, cwd: appCwd }));
  assert.equal(current.timedOut, false);
  assert.equal(current.code, 0);
  try {
    assert.equal(server.rows.length, 1);
    assert.equal(JSON.parse(server.rows[0].body).lastUserInput, "recovered prompt");
    assert.equal(JSON.parse(server.rows[0].body).agentPid, second);
  } finally {
    await server.close();
  }
});

test("launcher does not publish links or start agy for a different pane", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-refuse-")));
  const pinHome = pinHomeFor("%7");
  execFileSync("python3", ["-I", install, home]);
  const appCwd = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-refuse-app-")));
  const gemini = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-refuse-gemini-")));
  const marker = join(home, "started");
  const agy = join(home, "fake-agy");
  writeFileSync(agy, `#!/bin/sh\nprintf started > ${JSON.stringify(marker)}\n`, { mode: 0o700 });
  await assert.rejects(exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh")], {
    env: {
      ...process.env,
      HOME: pinHome,
      AGY_BIN: agy,
      TMUX_PANE: "%55",
      CTO_APP_CWD: appCwd,
      CTO_GEMINI_CONFIG: gemini,
      CTO_AGENT: "heydonna-cto",
    },
  }));
  assert.equal(existsSync(marker), false);
  assert.equal(existsSync(join(gemini, "hooks.json")), false);
  assert.equal(existsSync(join(home, ".mop/launcher-context")), false);
});

test("rollback removes only the config links this cutover created", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-rollback-")));
  const pinHome = pinHomeFor("%7");
  execFileSync("python3", ["-I", install, home]);
  const appCwd = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-rollback-app-")));
  const gemini = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-rollback-gemini-")));
  const agy = join(home, "fake-agy");
  writeFileSync(agy, "#!/bin/sh\nexit 0\n", { mode: 0o700 });
  await exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh")], {
    env: {
      ...process.env,
      HOME: pinHome,
      AGY_BIN: agy,
      TMUX_PANE: "%7",
      CTO_APP_CWD: appCwd,
      CTO_GEMINI_CONFIG: gemini,
      CTO_AGENT: "heydonna-cto",
    },
  });
  writeFileSync(join(gemini, "settings.json"), "keep-me\n");
  mkdirSync(join(gemini, "agents/pushya"), { recursive: true });
  writeFileSync(join(gemini, "agents/pushya/agent.md"), "pushya\n");
  execFileSync("ln", ["-s", "/tmp", join(gemini, "agents/other")]);
  const hookTarget = readFileSync(join(home, ".agents/hooks.json"), "utf8");
  await exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh"), "--rollback-links"], {
    env: { ...process.env, HOME: pinHome, CTO_GEMINI_CONFIG: gemini, CTO_AGENT: "heydonna-cto" },
  });
  assert.equal(existsSync(join(gemini, "hooks.json")), false);
  assert.equal(existsSync(join(gemini, "agents/heydonna-cto")), false);
  assert.equal(readFileSync(join(gemini, "settings.json"), "utf8"), "keep-me\n");
  assert.equal(readFileSync(join(gemini, "agents/pushya/agent.md"), "utf8"), "pushya\n");
  assert.equal(readlinkSync(join(gemini, "agents/other")), "/tmp");
  assert.equal(readFileSync(join(home, ".agents/hooks.json"), "utf8"), hookTarget);
  assert.equal(existsSync(join(home, "agents/heydonna-cto/agent.md")), true);

  const foreign = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-foreign-")));
  writeFileSync(join(foreign, "hooks.json"), "not a symlink\n");
  mkdirSync(join(foreign, "agents"));
  execFileSync("ln", ["-s", "/tmp", join(foreign, "agents/heydonna-cto")]);
  await exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh"), "--rollback-links"], {
    env: { ...process.env, HOME: pinHome, CTO_GEMINI_CONFIG: foreign, CTO_AGENT: "heydonna-cto" },
  });
  assert.equal(readFileSync(join(foreign, "hooks.json"), "utf8"), "not a symlink\n");
  assert.equal(readlinkSync(join(foreign, "agents/heydonna-cto")), "/tmp");
});

test("persona names sprinto-query and does not carry a stray diff marker", () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-persona-")));
  execFileSync("python3", ["-I", install, home]);
  const agent = readFileSync(join(home, "agents/heydonna-cto/agent.md"), "utf8");
  const command = readFileSync(join(home, "bin/sprinto-query"), "utf8");
  assert.match(agent, /^name: heydonna-cto$/m);
  assert.match(agent, /bin\/sprinto-query/);
  assert.match(agent, /https:\/\/mcp\.sprinto\.com\/mcp/);
  assert.equal(agent.includes("\n+ "), false);
  assert.equal(command.includes("SPRINTO_MCP_URL"), false);
  assert.equal(command.includes("SPRINTO_HEADER_HELPER"), false);
  assert.match(command, /https:\/\/mcp\.sprinto\.com\/mcp/);
});

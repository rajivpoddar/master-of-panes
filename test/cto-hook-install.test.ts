import assert from "node:assert/strict";
import { execFile, execFileSync, spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, readlinkSync, realpathSync, renameSync, writeFileSync } from "node:fs";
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

test("dedicated launcher runs plain agy and fake agy relays native invocation/Stop hooks and fails open", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-hook-test-")));
  const pinHome = pinHomeFor("%7");
  execFileSync("python3", ["-I", install, home]);
  const settings = JSON.parse(readFileSync(join(home, ".agents/hooks.json"), "utf8"));
  assert.deepEqual(Object.keys(settings["mop-cto-lifecycle"]), ["PreInvocation", "PostInvocation", "Stop", "PreToolUse"]);
  assert.equal(settings["mop-cto-lifecycle"].PreToolUse[0].matcher, "run_command");
  const agy = join(home, "fake-agy");
  const appCwd = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-app-")));
  const gemini = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-gemini-")));
  writeFileSync(agy, `#!/usr/bin/env python3
import json, os, subprocess, sys
assert sys.argv[1:] == ['--dangerously-skip-permissions', '--add-dir', os.environ['AGY_HOME'], '--continue']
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
guard = settings['PreToolUse'][0]
assert guard['matcher'] == 'run_command'
def pre(line):
    p = {'hookEventName': 'PreToolUse', 'toolCall': {'name': 'run_command', 'args': {'CommandLine': line}}}
    r = subprocess.run(guard['hooks'][0]['command'], shell=True, input=json.dumps(p), text=True, capture_output=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)
assert pre('git reset --hard HEAD')['decision'] == 'deny'
assert pre('gh pr merge 1 --squash') == {'decision': 'allow'}
`, { mode: 0o700 });
  mkdirSync(join(gemini, "rules"), { recursive: true });
  execFileSync("ln", ["-s", join(home, "rules", "mop-cto-01.md"), join(gemini, "rules", "mop-cto-01.md")]);
  execFileSync("ln", ["-s", join(home, ".agents/hooks.json"), join(gemini, "hooks.json")]);
  writeFileSync(join(gemini, "rules/pushya-keep.md"), "keep\n");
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
  assert.equal(existsSync(join(gemini, "hooks.json")), false); // not global: {} from this hook denies every session
  assert.equal(existsSync(join(gemini, "rules/mop-cto-01.md")), false);
  assert.equal(readFileSync(join(gemini, "rules/pushya-keep.md"), "utf8"), "keep\n");
  assert.equal(existsSync(join(gemini, "agents/heydonna-cto")), false); // plain agy: no --agent link
  const ruleNames = readdirSync(join(home, ".agents/rules")).sort();
  assert.ok(ruleNames.length >= 3 && ruleNames.every((name) => /^mop-cto-\d\d\.md$/.test(name)));
  const bodies = server.rows.map((row) => JSON.parse(row.body));
  assert.deepEqual(bodies.map((body) => body.hookEventName), ["PreInvocation", "PostInvocation", "Stop"]);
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

test("launcher drops the legacy --agent link it created but never a foreign one", async () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-legacy-")));
  const pinHome = pinHomeFor("%7");
  execFileSync("python3", ["-I", install, home]);
  const appCwd = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-legacy-app-")));
  const gemini = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-legacy-gemini-")));
  const agy = join(home, "fake-agy");
  writeFileSync(agy, "#!/bin/sh\nexit 0\n", { mode: 0o700 });
  const env = { ...process.env, HOME: pinHome, AGY_BIN: agy, TMUX_PANE: "%7", CTO_APP_CWD: appCwd, CTO_GEMINI_CONFIG: gemini, CTO_AGENT: "heydonna-cto" };
  mkdirSync(join(gemini, "agents"), { recursive: true });
  execFileSync("ln", ["-s", join(home, "agents/heydonna-cto"), join(gemini, "agents/heydonna-cto")]);
  await exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh")], { env });
  assert.equal(existsSync(join(gemini, "agents/heydonna-cto")), false);
  execFileSync("ln", ["-s", "/tmp", join(gemini, "agents/heydonna-cto")]);
  await exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh")], { env });
  assert.equal(readlinkSync(join(gemini, "agents/heydonna-cto")), "/tmp");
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
  assert.equal(existsSync(join(gemini, "rules")), false);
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
  mkdirSync(join(gemini, "rules"), { recursive: true });
  for (const name of readdirSync(join(home, ".agents/rules"))) {
    execFileSync("ln", ["-s", join(home, "rules", name), join(gemini, "rules", name)]);
  }
  execFileSync("ln", ["-s", join(home, ".agents/hooks.json"), join(gemini, "hooks.json")]);
  writeFileSync(join(gemini, "rules/pushya-rule.md"), "keep-rule\n");
  writeFileSync(join(gemini, "settings.json"), "keep-me\n");
  mkdirSync(join(gemini, "agents/pushya"), { recursive: true });
  writeFileSync(join(gemini, "agents/pushya/agent.md"), "pushya\n");
  execFileSync("ln", ["-s", "/tmp", join(gemini, "agents/other")]);
  const hookTarget = readFileSync(join(home, ".agents/hooks.json"), "utf8");
  await exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh"), "--rollback-links"], {
    env: { ...process.env, HOME: pinHome, CTO_GEMINI_CONFIG: gemini, CTO_AGENT: "heydonna-cto" },
  });
  assert.equal(existsSync(join(gemini, "hooks.json")), false);
  assert.deepEqual(readdirSync(join(gemini, "rules")), ["pushya-rule.md"]);
  assert.equal(readFileSync(join(gemini, "rules/pushya-rule.md"), "utf8"), "keep-rule\n");
  assert.equal(readFileSync(join(gemini, "settings.json"), "utf8"), "keep-me\n");
  assert.equal(readFileSync(join(gemini, "agents/pushya/agent.md"), "utf8"), "pushya\n");
  assert.equal(readlinkSync(join(gemini, "agents/other")), "/tmp");
  assert.equal(readFileSync(join(home, ".agents/hooks.json"), "utf8"), hookTarget);
  assert.equal(existsSync(join(home, ".agents/rules/mop-cto-01.md")), true);

  const foreign = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-foreign-")));
  writeFileSync(join(foreign, "hooks.json"), "not a symlink\n");
  mkdirSync(join(foreign, "agents"));
  mkdirSync(join(foreign, "rules"));
  execFileSync("ln", ["-s", "/tmp", join(foreign, "agents/heydonna-cto")]);
  execFileSync("ln", ["-s", "/tmp", join(foreign, "rules/mop-cto-01.md")]);
  await exec("/bin/bash", [join(home, ".mop/launch-cto-agy.sh"), "--rollback-links"], {
    env: { ...process.env, HOME: pinHome, CTO_GEMINI_CONFIG: foreign, CTO_AGENT: "heydonna-cto" },
  });
  assert.equal(readFileSync(join(foreign, "hooks.json"), "utf8"), "not a symlink\n");
  assert.equal(readlinkSync(join(foreign, "agents/heydonna-cto")), "/tmp");
  assert.equal(readlinkSync(join(foreign, "rules/mop-cto-01.md")), "/tmp");
});

test("persona is split into always-on rule files, each far below agy's 24,000-byte truncation", () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-persona-")));
  execFileSync("python3", ["-I", install, home]);
  const names = readdirSync(join(home, ".agents/rules")).sort();
  assert.ok(names.length >= 3);
  const parts = names.map((name) => readFileSync(join(home, ".agents/rules", name), "utf8"));
  for (const [index, part] of parts.entries()) {
    assert.ok(Buffer.byteLength(part) < 20000, names[index]);
    assert.ok(part.startsWith("---\ntrigger: always_on\n---\n"), names[index]);
    assert.ok(part.includes(`<!-- mop-cto-persona part ${index + 1}/${parts.length} -->`), names[index]);
  }
  const body = readFileSync(fileURLToPath(new URL("../scripts/slack-cutover/cto-agent-body.md", import.meta.url)), "utf8");
  const all = parts.join("\n");
  // Every non-blank persona line survives the split, in order (nothing dropped).
  let at = 0;
  for (const line of body.split("\n").filter((l) => l.trim())) {
    const found = all.indexOf(line, at);
    assert.ok(found >= 0, `missing persona line: ${line.slice(0, 60)}`);
    at = found;
  }
  const command = readFileSync(join(home, "bin/sprinto-query"), "utf8");
  assert.match(all, /bin\/sprinto-query/);
  assert.match(all, /https:\/\/mcp\.sprinto\.com\/mcp/);
  assert.match(all, /--no-index/);
  assert.equal(all.includes("\n+ "), false);
  assert.equal(existsSync(join(home, "agents")), false);
  assert.equal(command.includes("SPRINTO_MCP_URL"), false);
  assert.equal(command.includes("SPRINTO_HEADER_HELPER"), false);
  assert.match(command, /https:\/\/mcp\.sprinto\.com\/mcp/);
  execFileSync("python3", ["-I", install, home]); // idempotent
  assert.deepEqual(readdirSync(join(home, ".agents/rules")).sort(), names);
  assert.equal(existsSync(join(home, "rules/mop-cto-01.md")), false); // legacy global-publish directory is not rewritten
});

test("installer replaces a prior --agent cutover's hooks and relay instead of refusing", () => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-upgrade-")));
  execFileSync("python3", ["-I", install, home]);
  writeFileSync(join(home, ".agents/hooks.json"), "{}\n");
  writeFileSync(join(home, ".mop/agy-hook-relay.py"), "# old\n");
  execFileSync("python3", ["-I", install, home]);
  assert.ok(JSON.parse(readFileSync(join(home, ".agents/hooks.json"), "utf8"))["mop-cto-lifecycle"].PreToolUse);
  assert.match(readFileSync(join(home, ".mop/agy-hook-relay.py"), "utf8"), /pretool_decision/);
});

async function pinnedGuard() {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "cto-agy-guard-")));
  const pinHome = pinHomeFor("%7");
  execFileSync("python3", ["-I", install, home]);
  writeFileSync(join(home, ".mop/launcher-context"), `CTO_TMUX_PANE=%7\nMOP_CTO_AGY_PID=4242\nAGY_HOME=${home}\n`, { mode: 0o600 });
  const hook = join(home, ".mop/agy-hook-relay.py");
  const pinned = { HOME: pinHome, PATH: process.env.PATH, TMUX_PANE: "%7", AGY_HOME: home, MOP_CTO_AGY_PID: "4242" };
  const run = async (env: NodeJS.ProcessEnv, payload: unknown) => JSON.parse((await runHook(hook, env, JSON.stringify(payload))).stdout);
  const shell = (command: unknown) => ({ hookEventName: "PreToolUse", toolCall: { name: "run_command", args: { CommandLine: command } } });
  return { pinned, pinHome, run, shell };
}

test("pane guard denies a missing, blank, or non-string command before the policy", async () => {
  const { pinned, run } = await pinnedGuard();
  const malformed = [
    { hookEventName: "PreToolUse", toolCall: { name: "run_command" } },
    { hookEventName: "PreToolUse", toolCall: { name: "run_command", args: {} } },
    { hookEventName: "PreToolUse", toolCall: { name: "run_command", args: { CommandLine: "" } } },
    { hookEventName: "PreToolUse", toolCall: { name: "run_command", args: { CommandLine: "  \n\t" } } },
    { hookEventName: "PreToolUse", toolCall: { name: "run_command", args: { CommandLine: null } } },
    { hookEventName: "PreToolUse", toolCall: { name: "run_command", args: { CommandLine: 1 } } },
    { hookEventName: "PreToolUse", toolCall: { name: "run_command", args: [] } },
  ];
  for (const payload of malformed) {
    const out = await run(pinned, payload);
    assert.equal(out.decision, "deny", JSON.stringify(payload));
    assert.match(out.reason, /missing a command/, JSON.stringify(payload));
  }
  assert.deepEqual(
    await run(pinned, { hookEventName: "PreToolUse", toolCall: { name: "run_command", args: { CommandLine: "git status" } } }),
    { decision: "allow" },
  );
});

test("pane guard denies destructive commands and allows the rest, including gh pr merge", async () => {
  const { pinned, run, shell } = await pinnedGuard();
  const denied = [
    "rm -rf /tmp/x", "rm -fr build", "rm -r -f a", "rm --recursive a", "sudo rm -Rf a", "ls && rm -rf a", "echo hi; git reset --hard", "git reset --hard HEAD~1",
    "git -C /repo reset --hard", "git restore file.txt", "git restore --staged .", "git clean -fd", "git clean -f", "git push --force", "git push -f origin main",
    "git push origin +main", "git push --force-with-lease", "bash -c 'rm -rf /tmp/x'", "env FOO=1 git reset --hard", "timeout 5 git clean -fdx", "echo $(rm -rf /tmp/x)",
  ];
  for (const command of denied) {
    const out = await run(pinned, shell(command));
    assert.equal(out.decision, "deny", command);
    assert.ok(out.reason, command);
  }
  const allowed = [
    "gh pr merge 123 --squash --admin", "git status", "git log --oneline -5", "git diff origin/main...HEAD", "git push origin feature", "git reset HEAD file", "git reset --soft HEAD~1",
    "git clean -n", "git checkout main", "rm one-file.txt", "python3 cto_slack_rest.py read", "gh pr view 5 --json state", "echo 'git reset --hard' is dangerous", "grep -r foo .",
  ];
  for (const command of allowed) assert.deepEqual(await run(pinned, shell(command)), { decision: "allow" }, command);
});

test("pane guard ignores non-shell tools, fails closed on an odd payload, and stays silent for foreign sessions", async () => {
  const { pinned, pinHome, run, shell } = await pinnedGuard();
  assert.deepEqual(await run(pinned, { hookEventName: "PreToolUse", toolCall: { name: "write_to_file", args: { TargetFile: "/x" } } }), {});
  assert.equal((await run(pinned, shell(["rm", "-rf", "x"]))).decision, "deny");
  const destructive = shell("rm -rf /tmp/x");
  assert.deepEqual(await run({ ...pinned, TMUX_PANE: "%55" }, destructive), {}); // Pushya pane
  assert.deepEqual(await run({ HOME: pinHome, PATH: process.env.PATH }, destructive), {}); // ordinary agy
  assert.deepEqual(await run({ ...pinned, MOP_CTO_AGY_PID: "1" }, destructive), {}); // stale launcher
});

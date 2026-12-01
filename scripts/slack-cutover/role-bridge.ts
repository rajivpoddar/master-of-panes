// Install next to the existing bridge's Bolt dependencies and Codex client.
import { App } from "@slack/bolt";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { accepts, CTO_USER, wake, type Role, type SlackEvent } from "./policy.ts";

function required(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`Missing ${name}`);
  return value;
}

const role = process.argv[2] as Role;
if (role !== "cto" && role !== "browser-owner") throw new Error("Expected cto or browser-owner");
const browser = role === "browser-owner";
const ownUser = browser ? required("SLACK_PUSHYA_USER_ID") : CTO_USER;
if (!/^U[A-Z0-9]+$/.test(ownUser) || (browser && ownUser === CTO_USER)) throw new Error("Invalid role Slack user ID");
const prefix = browser ? "SLACK_PUSHYA" : "SLACK_CTO";
const app = new App({ token: required(`${prefix}_BOT_TOKEN`), appToken: required(`${prefix}_APP_TOKEN`), socketMode: true, ignoreSelf: false });
const stateDir = required("ROLE_BRIDGE_STATE_DIR");
const threadId = browser ? required("PUSHYA_CODEX_THREAD_ID") : "";
const paneId = browser ? "" : required("CTO_TMUX_PANE");
const sessionId = browser ? "" : required("CTO_TMUX_SESSION");
if (!browser && (!/^%\d+$/.test(paneId) || !/^\$\d+$/.test(sessionId))) throw new Error("Expected immutable tmux pane and session IDs");
if (browser && !/^[a-f0-9-]{36}$/.test(threadId)) throw new Error("Invalid Pushya Desktop thread ID");
const desktop = browser ? new (await import("./codex-app-server-client.ts")).CodexAppServerClient() : undefined;
mkdirSync(stateDir, { recursive: true, mode: 0o700 });
const identity = await app.client.auth.test();
if (identity.user_id !== ownUser || !identity.bot_id) throw new Error("Slack token does not match configured role identity");

// One process per launchd label. An attempted record survives a crash and is
// never automatically replayed: tmux or Desktop might already have accepted it.
type Status = "pending" | "attempted" | "queued" | "submitted-to-tmux" | "uncertain";
type RecordFile = { status: Status; text: string; submission?: string };
function write(path: string, value: RecordFile) {
  writeFileSync(`${path}.writing`, JSON.stringify(value), { mode: 0o600 });
  renameSync(`${path}.writing`, path);
}
function tmux(args: string[], input?: string): string {
  return execFileSync("tmux", args, { input, encoding: "utf8", timeout: 3000, stdio: ["pipe", "pipe", "pipe"] }).trim();
}
function paneReady(): boolean {
  try {
    // Reject shell prompts, copy-mode, PM/slot panes and recycled IDs.
    return tmux(["display-message", "-p", "-t", paneId,
      "#{session_id} #{pane_id} #{window_name} #{pane_current_command} #{pane_dead} #{pane_in_mode}"])
      === `${sessionId} ${paneId} cto-agy agy 0 0`;
  } catch { return false; }
}

let draining = false;
async function drain(): Promise<void> {
  if (draining) return;
  draining = true;
  try {
    for (const name of readdirSync(stateDir).filter(n => /^[CDG][A-Z0-9]+-\d+\.\d+\.json$/.test(n)).sort()) {
      const path = join(stateDir, name);
      const record = JSON.parse(readFileSync(path, "utf8")) as RecordFile;
      if (record.status !== "pending") continue;
      if (!desktop && !paneReady()) return;
      write(path, { ...record, status: "attempted" });
      let status: Status = "uncertain";
      let submission: string | undefined;
      try {
        if (desktop) {
          const key = name.slice(0, -5).replace("-", ":");
          const result = await desktop.deliver({ destinationThreadId: threadId, routedWakeText: record.text, dedupKey: key, queueOnly: true });
          if (result.status === "queued") {
            status = "queued";
            submission = result.queuedSubmissionId;
          } else if (result.status === "unavailable") {
            write(path, record);
            return;
          }
        } else {
          const buffer = `cto-slack-${name}`;
          // -p uses bracketed paste when supported. The payload is JSON (no raw
          // terminal controls); send Enter only after the literal paste.
          tmux(["load-buffer", "-b", buffer, "-"], record.text);
          if (!paneReady()) throw new Error("CTO runtime changed before paste");
          tmux(["paste-buffer", "-d", "-p", "-b", buffer, "-t", paneId, ";", "send-keys", "-t", paneId, "Enter"]);
          status = "submitted-to-tmux";
        }
      } catch { /* Preserve custody; do not blindly retry an ambiguous send. */ }
      write(path, { ...record, status, ...(submission ? { submission } : {}) });
      console.log(`${role} key=${name} status=${status}`);
    }
  } catch { console.error(`${role} queue read/write failed`); }
  finally { draining = false; }
}

function receive(event: SlackEvent) {
  if (!accepts(event, role, ownUser, identity.bot_id)) return;
  const path = join(stateDir, `${event.channel}-${event.ts}.json`);
  if (!existsSync(path)) write(path, { status: "pending", text: wake(event, role) });
  void drain();
}
if (process.argv[3] === "--check") {
  if (!browser && !paneReady()) throw new Error("Configured pane is not the running cto-agy pane");
  console.log(`${role} Slack identity verified user=${ownUser}`);
} else {
  app.event("message", async ({ event }) => receive(event as SlackEvent));
  app.event("app_mention", async ({ event }) => receive(event as SlackEvent));
  app.error(async () => { console.error(`${role} Slack receiver error`); });
  await app.start();
  console.log(`${role} Slack connected user=${ownUser}`);
  setInterval(() => { void drain(); }, 10_000).unref();
  void drain();
}

/**
 * CTO (agy) managed pane. Rajiv D0AMF0XE6TS thread 1796105846.951199, ts 1796133620.034579.
 *
 * The CTO runs the Antigravity CLI (`agy`) in its OWN tmux window (`cto-agy`) and its OWN working
 * directory (AGY_HOME), never in window 0:0. That keeps `verifyPaneIdentity()` (slot 0 = the single
 * `heydonna-app` match in 0:0) untouched: the CTO pane can never be confused with, or counted as, a
 * PM/dev pane, and the PM input path (rule 50) is not involved here at all.
 *
 * Identity is the immutable tmux pane id pinned in an env file, plus session, window name and cwd.
 * There is no git-toplevel check because AGY_HOME is deliberately not a git repository.
 *
 * `CTO_SLOT_ID` (9) is a pseudo-slot used ONLY for custody rows and event logging. It is outside
 * `slotParamSchema` (0..8), so no existing `/slots/:n` route can ever address it.
 */
import { homedir } from "node:os";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import type { PaneCommandRunner } from "./paneIdentity.js";
import { commandTimeout } from "./paneIdentity.js";
import { execShell } from "./asyncCommand.js";

export { CTO_SLOT_ID } from "./slotConfig.js";
export const CTO_WINDOW_NAME = "cto-agy";
export const CTO_SLACK_USER_ID = "U0BNFGX2UAX";
export const CTO_AGENT_COMMAND = "agy";

export type CtoPaneConfig = {
  /** Immutable tmux pane id, e.g. %12. Empty until the cutover writes the env file. */
  paneId: string;
  session: string;
  windowName: string;
  /** Working directory of the agy process (not a git repo). */
  agyHome: string;
  /** Shell command that (re)launches agy in the pane. */
  launchCommand: string;
  /** Exact executable path used for process ownership, never inferred from the command label. */
  executable: string;
};

export type CtoPaneSnapshot = {
  paneId: string;
  session: string;
  windowName: string;
  currentPath: string;
  currentCommand: string;
  pid: string;
  dead: boolean;
  inMode: boolean;
};

export type CtoPaneResult =
  | { ok: true; snapshot: CtoPaneSnapshot }
  | { ok: false; reason: "cto_not_configured" | "pane_unavailable" | "identity_mismatch"; detail: string };

/** Minimal KEY=VALUE reader (no expansion, optional quotes, `#` comments). */
export function parseEnvFile(text: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const match = /^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$/.exec(line);
    if (!match) continue;
    let value = match[2].trim();
    if (value.length >= 2 && ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'")))) {
      value = value.slice(1, -1);
    }
    out[match[1]] = value;
  }
  return out;
}

export function defaultCtoPaneEnvFile(home = homedir()): string {
  return resolve(home, ".config/heydonna/cto-tmux-pane.env");
}

export function loadCtoPaneConfig(
  env: NodeJS.ProcessEnv = process.env,
  readFile: (path: string) => string = (path) => readFileSync(path, "utf8"),
  home = homedir(),
): CtoPaneConfig {
  const envFile = env.MOP_CTO_PANE_ENV_FILE || defaultCtoPaneEnvFile(home);
  let file: Record<string, string> = {};
  try {
    file = parseEnvFile(readFile(envFile));
  } catch {
    // Not provisioned yet: every CTO surface reports cto_not_configured.
  }
  const agyHome = resolve(env.AGY_HOME || file.AGY_HOME || resolve(home, ".local/share/heydonna-cto-agy"));
  const executable = resolve(env.AGY_BIN || file.AGY_BIN || resolve(home, ".local/bin/agy"));
  return {
    executable,
    paneId: (env.CTO_TMUX_PANE || file.CTO_TMUX_PANE || "").trim(),
    session: (env.CTO_TMUX_SESSION || file.CTO_TMUX_SESSION || "").trim(),
    windowName: CTO_WINDOW_NAME,
    agyHome,
    launchCommand: env.MOP_CTO_LAUNCH_COMMAND || file.MOP_CTO_LAUNCH_COMMAND
      || `env AGY_BIN=${ctoShellQuote(executable)} MOP_PORT=${ctoShellQuote(env.MOP_PORT || file.MOP_PORT || "3100")} /bin/bash ${ctoShellQuote(resolve(agyHome, ".mop/launch-cto-agy.sh"))} --continue`,
  };
}

export function ctoShellQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

/**
 * Verify the pinned CTO pane. Fail closed: the immutable pane id must still exist and report the
 * configured session, the `cto-agy` window name and AGY_HOME as its cwd, and must not be in the
 * PM/dev window. Never falls back to a scan, so it cannot match a PM or dev pane.
 */
export async function verifyCtoPane(
  config: CtoPaneConfig,
  runShell: PaneCommandRunner = execShell,
  deadline?: number,
  includeDead = false,
): Promise<CtoPaneResult> {
  if (!/^%\d+$/.test(config.paneId) || !config.session) {
    return { ok: false, reason: "cto_not_configured", detail: "CTO_TMUX_PANE/CTO_TMUX_SESSION are not set" };
  }
  const timeout = commandTimeout(deadline, 3_000);
  if (timeout === null) return { ok: false, reason: "pane_unavailable", detail: "CTO pane probe deadline expired" };
  let line: string;
  try {
    const result = await runShell(
      `tmux display-message -t ${ctoShellQuote(config.paneId)} -p '#{pane_id}|#{session_id}|#{session_name}|#{window_index}|#{window_name}|#{pane_dead}|#{pane_in_mode}|#{pane_pid}|#{pane_current_command}|#{?pane_dead,#{pane_start_path},#{pane_current_path}}'`,
      { timeout },
    );
    line = result.stdout.trimEnd().split(/\r?\n/, 1)[0] ?? "";
  } catch (error) {
    return {
      ok: false,
      reason: "pane_unavailable",
      detail: `CTO pane ${config.paneId} probe failed: ${error instanceof Error ? error.message : String(error)}`,
    };
  }
  const fields = line.split("|");
  if (fields.length < 10) {
    return { ok: false, reason: "pane_unavailable", detail: `CTO pane ${config.paneId} returned a malformed identity` };
  }
  const [paneId, sessionId, session, windowIndex, windowName, dead, inMode, pid, command] = fields;
  const currentPath = fields.slice(9).join("|");
  if (paneId !== config.paneId) {
    return { ok: false, reason: "identity_mismatch", detail: `pane id ${paneId} != pinned ${config.paneId}` };
  }
  if (session !== config.session && sessionId !== config.session) {
    return { ok: false, reason: "identity_mismatch", detail: `session ${session} != pinned ${config.session}` };
  }
  if (windowIndex === "0" && session === "0") {
    return { ok: false, reason: "identity_mismatch", detail: "CTO cannot occupy the PM window" };
  }
  if (windowName !== config.windowName) {
    return { ok: false, reason: "identity_mismatch", detail: `window ${windowName} != ${config.windowName}` };
  }
  if (!/^[01]$/.test(dead) || !/^[01]$/.test(inMode) || !/^\d+$/.test(pid) || !/^\d+$/.test(windowIndex)) {
    return { ok: false, reason: "pane_unavailable", detail: "CTO pane process state is unreadable" };
  }
  if (dead === "1" && !includeDead) return { ok: false, reason: "pane_unavailable", detail: `CTO pane ${config.paneId} is dead` };
  const normalized = currentPath.trim() ? resolve(currentPath.trim()) : "";
  if (normalized !== resolve(config.agyHome)) {
    return { ok: false, reason: "identity_mismatch", detail: `cwd ${normalized || "empty"} != ${resolve(config.agyHome)}` };
  }
  return { ok: true, snapshot: { paneId, session, windowName, currentPath: normalized, currentCommand: command, pid, dead: dead === "1", inMode: inMode === "1" } };
}

import type { execShell } from "./asyncCommand.js";

/** A tmux version title is accepted only with executable identity proof. */
export async function isClaudePaneCommand(
  command: string,
  getPid: () => Promise<string>,
  runShell: typeof execShell,
): Promise<boolean> {
  if (command === "claude") return true;
  if (!/^\d+\.\d+\.\d+(?:[-+][\w.-]+)?$/.test(command)) return false;
  try {
    const pid = await getPid();
    if (!/^\d+$/.test(pid)) return false;
    const process = await runShell(`ps -p ${pid} -o comm=`, { timeout: 5_000 });
    if (process.stdout.trim().split("/").pop() === "claude") return true;
    // Also accept Claude running as a direct child of a shell in the pane
    // (e.g. -zsh -> claude after a shell respawn).
    const children = await runShell(`pgrep -P ${pid}`, { timeout: 5_000 }).catch(() => ({ stdout: "", stderr: "" }));
    const childPids = children.stdout.trim().split(/\s+/).filter((id) => /^\d+$/.test(id));
    if (childPids.length === 0) return false;
    const childProcs = await runShell(`ps -p ${childPids.join(",")} -o comm=`, { timeout: 5_000 });
    return childProcs.stdout.split(/\r?\n/).some((line) => line.trim().split("/").pop() === "claude");
  } catch {
    return false;
  }
}

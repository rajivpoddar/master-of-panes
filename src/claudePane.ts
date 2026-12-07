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
    return process.stdout.trim().split("/").pop() === "claude";
  } catch {
    return false;
  }
}

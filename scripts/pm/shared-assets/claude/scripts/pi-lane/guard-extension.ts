/**
 * pi-lane command guard extension (Rajiv D0AMF0XE6TS thread 1795816379.294849, ts 1795829175.965249, option C).
 *
 * Loaded by pi-lane/claude with `-e`. Every `bash` tool call is checked BEFORE it executes by command_guard.py
 * (path in PI_GUARD_SCRIPT, interpreter in PI_GUARD_PYTHON, both set by the wrapper). A refusal returns
 * { block: true, reason } so the model sees one clear line and the command never runs.
 * Fails closed: if the guard is not configured, cannot run, or exits with anything but 0 (allow) / 3 (refuse),
 * the command is blocked with a "guard unavailable" reason. Only plain Node imports, so it loads without pi types.
 */
import { spawnSync } from "node:child_process";

const REFUSE_RC = 3;
const MAX_BASH_SECONDS = 20 * 60;

export function bashTimeout(seconds: unknown): number {
	return typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0
		? Math.min(seconds, MAX_BASH_SECONDS)
		: MAX_BASH_SECONDS;
}

export function checkCommand(command: string, env: Record<string, string | undefined> = process.env): string | null {
	const python = env.PI_GUARD_PYTHON;
	const script = env.PI_GUARD_SCRIPT;
	if (!python || !script) return "pi-guard: guard unavailable (PI_GUARD_PYTHON/PI_GUARD_SCRIPT unset); command blocked";
	const res = spawnSync(python, ["-I", script], { input: String(command ?? ""), encoding: "utf8", timeout: 10000 });
	if (res.error || res.status === null) return "pi-guard: guard unavailable (could not run); command blocked";
	if (res.status === 0) return null;
	if (res.status === REFUSE_RC) return (res.stdout || "").trim().split("\n")[0] || "pi-guard: refused before execution";
	return `pi-guard: guard unavailable (rc=${res.status}); command blocked`;
}

export default function (pi: any) {
	pi.on("tool_call", async (event: any) => {
		if (event?.toolName === "read") {
			// Paging a big file with read offset/limit is the same walk as sed slices (Rajiv ts 1795968396.736289).
			const p = event?.input?.path ?? event?.input?.file_path;
			if (!p || (event?.input?.offset == null && event?.input?.limit == null)) return undefined;
			const off = Number(event?.input?.offset ?? 1), lim = Number(event?.input?.limit ?? 2000);
			const r = checkCommand("__pi_read__ " + JSON.stringify(String(p)) + " " + off + " " + lim);
			return r ? { block: true, reason: r } : undefined;
		}
		if (event?.toolName !== "bash") return undefined;
		const reason = checkCommand(event.input.command);
		if (reason) return { block: true, reason };
		// Pi executes these same validated args after the hook and terminates the shell process tree on timeout.
		event.input.timeout = bashTimeout(event.input.timeout);
		return undefined;
	});
	pi.on("tool_result", (event: any) => {
		if (event?.toolName !== "bash" || !event.isError || !Array.isArray(event.content)) return undefined;
		if (!event.content.some((block: any) => block?.type === "text"
			&& typeof block.text === "string" && block.text.trimEnd().endsWith(`Command timed out after ${MAX_BASH_SECONDS} seconds`))) {
			return undefined;
		}
		return { content: [...event.content, { type: "text", text:
			"Pi stopped this shell call at the 20-minute limit. For a remote box, check the existing job with the box tool's own status/wait command; do not restart work blindly or poll with sleep-and-grep." }] };
	});
}

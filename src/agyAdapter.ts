/**
 * Antigravity CLI (`agy`) adapter for the CTO managed pane. Pure and injectable so it is proven
 * with fake-agy fixtures (agy is not installed on this host when this is written).
 *
 * agy's real TUI layout and transcript format are NOT known yet. Everything here is therefore
 * tolerant and configurable (`AgyProfile`), and fails CLOSED: an unrecognised screen is "unknown",
 * never "empty" and never "idle", so MoP will not paste into, or respawn, a pane it cannot read.
 * Calibrate `DEFAULT_AGY_PROFILE` against a real capture at cutover (see the CTO review packet).
 *
 * Nothing in this file is imported by the PM paths (composer.ts, pmAcceptance.ts behaviour is
 * unchanged); it only reuses their pure helpers.
 */
import { completeLines, normalizePrompt, promptMatchesSent } from "./pmAcceptance.js";
import type { TranscriptRecord } from "./pmAcceptance.js";

export type AgyProfile = {
  /** Prompt glyphs that start the input line (`>` `❯` `›` `┃` ...). */
  promptMarkers: RegExp;
  /** Visible while a turn is running. */
  busyIndicators: RegExp[];
};

export const DEFAULT_AGY_PROFILE: AgyProfile = {
  promptMarkers: /^[│┃|]?\s*[>❯›»]\s?/,
  busyIndicators: [
    /esc(?:ape)? to (?:interrupt|cancel|stop)/i,
    /\b(?:thinking|working|generating|running)\b.{0,40}(?:…|\.\.\.|\(\d+s)/i,
    /[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+\S/,
  ],
};

/** Parse env overrides (`MOP_AGY_PROMPT_MARKERS`, `MOP_AGY_BUSY_PATTERNS` as `;;`-separated regex sources). */
export function agyProfileFromEnv(env: NodeJS.ProcessEnv = process.env): AgyProfile {
  const profile: AgyProfile = { ...DEFAULT_AGY_PROFILE, busyIndicators: [...DEFAULT_AGY_PROFILE.busyIndicators] };
  try {
    if (env.MOP_AGY_PROMPT_MARKERS) profile.promptMarkers = new RegExp(env.MOP_AGY_PROMPT_MARKERS);
    if (env.MOP_AGY_BUSY_PATTERNS) {
      profile.busyIndicators = env.MOP_AGY_BUSY_PATTERNS.split(";;").filter(Boolean).map((source) => new RegExp(source, "i"));
    }
  } catch {
    // A bad override keeps the defaults rather than breaking the supervisor.
  }
  return profile;
}

const RULE_LINE = /^[\s─━═╭╮╰╯┌┐└┘│┃|-]{3,}$/;
const BOX_EDGE = /^[\s│┃|]*[╭┌╰└]?[─━═]{3,}[╮┐╯┘]?[\s│┃|]*$/;

export type AgyComposer =
  | { kind: "empty"; text: "" }
  | { kind: "text"; text: string }
  | { kind: "unknown"; reason: string };

/**
 * The text currently in agy's input box. Looks at the last prompt-marker line in the bottom of the
 * capture, plus continuation lines until a box edge/rule. Returns `unknown` when no prompt marker
 * is found (agy not at its prompt, different layout, or still booting).
 */
export function agyComposer(pane: string, profile: AgyProfile = DEFAULT_AGY_PROFILE): AgyComposer {
  const lines = pane.replace(/\r/g, "").split("\n");
  while (lines.length > 0 && lines[lines.length - 1].trim() === "") lines.pop();
  const tail = lines.slice(-14);
  let idx = -1;
  for (let i = tail.length - 1; i >= 0; i--) {
    if (profile.promptMarkers.test(tail[i]) && !RULE_LINE.test(tail[i])) { idx = i; break; }
  }
  if (idx < 0) return { kind: "unknown", reason: "no_prompt_marker" };
  const collected: string[] = [tail[idx].replace(profile.promptMarkers, "")];
  for (let i = idx + 1; i < tail.length; i++) {
    if (BOX_EDGE.test(tail[i]) || RULE_LINE.test(tail[i])) break;
    collected.push(tail[i]);
  }
  const text = collected.map((l, i) => {
    const right = l.replace(/[\s│┃|]+$/, "");
    // Continuation lines sit under the marker: drop the left border and the marker-width indent.
    return i === 0 ? right : right.replace(/^[│┃|]?\s*/, "");
  }).join("\n").trim();
  return text ? { kind: "text", text } : { kind: "empty", text: "" };
}

export function agyIsBusy(pane: string, profile: AgyProfile = DEFAULT_AGY_PROFILE): boolean {
  const tail = pane.split("\n").slice(-12).join("\n");
  return profile.busyIndicators.some((re) => re.test(tail));
}

/** True when the composer visibly holds the whole payload (so Enter will submit exactly it). */
export function agyComposerHolds(composer: AgyComposer, payload: string): boolean {
  if (composer.kind !== "text") return false;
  if (/\[Pasted text/i.test(composer.text)) return false;
  const squash = (s: string) => s.replace(/\s+/g, " ").trim();
  return squash(composer.text).includes(squash(payload));
}

function textOf(value: unknown): string[] {
  if (typeof value === "string") return [value];
  if (Array.isArray(value)) {
    return value.flatMap((block) => {
      if (typeof block === "string") return [block];
      if (block && typeof block === "object") {
        const b = block as { type?: unknown; text?: unknown };
        if ((b.type === undefined || b.type === "text" || b.type === "input_text") && typeof b.text === "string") return [b.text];
      }
      return [];
    });
  }
  return [];
}

/**
 * Prompt texts a transcript record represents, or [] when it is not a user prompt. Tolerant of the
 * shapes agy could plausibly write (role/type = user|human, message.content, content, text, prompt).
 * Assistant, tool and system records never count.
 */
export function agyPromptTextsOf(record: TranscriptRecord): string[] {
  const role = String((record.role ?? record.type ?? (record.message as { role?: unknown } | undefined)?.role ?? "")).toLowerCase();
  if (!["user", "human", "user_message", "user-message", "prompt"].includes(role)) return [];
  const message = record.message as { content?: unknown; text?: unknown } | undefined;
  return [
    ...textOf(message?.content),
    ...textOf(message?.text),
    ...textOf(record.content),
    ...textOf(record.text),
    ...textOf(record.prompt),
  ];
}

export type AgyHookPromptEvent = { prompt: string | null; atMs: number };

/**
 * Acceptance evidence #1 (always available once agy hooks are installed): a turn-start hook whose
 * prompt equals the pasted text, fired at or after the paste.
 */
export function hookAcceptsPrompt(events: AgyHookPromptEvent[], sentText: string, notBeforeMs: number): boolean {
  return events.some((e) => e.atMs >= notBeforeMs && e.prompt !== null && promptMatchesSent(e.prompt, sentText));
}

/** Acceptance evidence #2: an exact user-prompt record appended to the transcript after the cursor. */
export function findAgyAcceptedPrompt(
  text: string,
  baseOffset: number,
  sentText: string,
  isClaimed: (offset: number) => boolean,
): { offset: number; end: number } | null {
  for (const { offset, line, end } of completeLines(text, baseOffset)) {
    if (!line || isClaimed(offset)) continue;
    let record: TranscriptRecord;
    try { record = JSON.parse(line) as TranscriptRecord; } catch { continue; }
    if (agyPromptTextsOf(record).some((candidate) => promptMatchesSent(candidate, sentText))) return { offset, end };
  }
  return null;
}

export type CtoDelivery = { accepted: boolean; reason: string; via?: "hook" | "transcript" };

/**
 * Poll hook evidence and (when a transcript path is known) the transcript until accepted or timeout.
 * "accepted" means agy RECORDED the prompt, not that tmux pasted it. Fail closed on timeout.
 */
export async function confirmAgyAcceptance(options: {
  sentText: string;
  hookEvents: () => AgyHookPromptEvent[];
  notBeforeMs: number;
  transcript?: { size: () => Promise<number>; read: (from: number, to: number) => Promise<string>; startOffset: number } | null;
  isClaimed?: (offset: number) => boolean;
  claim?: (offset: number) => boolean;
  recipientIntact: () => Promise<boolean>;
  timeoutMs: number;
  pollMs?: number;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
}): Promise<CtoDelivery> {
  const now = options.now ?? Date.now;
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const deadline = now() + options.timeoutMs;
  let offset = options.transcript?.startOffset ?? 0;
  for (;;) {
    if (hookAcceptsPrompt(options.hookEvents(), options.sentText, options.notBeforeMs)) {
      return (await options.recipientIntact())
        ? { accepted: true, reason: "hook_turn_start", via: "hook" }
        : { accepted: false, reason: "recipient_changed_during_send" };
    }
    if (options.transcript) {
      try {
        const size = await options.transcript.size();
        if (size < offset) return { accepted: false, reason: "transcript_truncated" };
        if (size > offset) {
          const text = await options.transcript.read(offset, size);
          const hit = findAgyAcceptedPrompt(text, offset, options.sentText, options.isClaimed ?? (() => false));
          if (hit) {
            if (!(await options.recipientIntact())) return { accepted: false, reason: "recipient_changed_during_send" };
            if (options.claim && !options.claim(hit.offset)) return { accepted: false, reason: "record_already_credited" };
            return { accepted: true, reason: "transcript_prompt_record", via: "transcript" };
          }
          const nl = text.lastIndexOf("\n");
          if (nl >= 0) offset += Buffer.byteLength(text.slice(0, nl + 1), "utf8");
        }
      } catch {
        // transient read error is not evidence; keep polling
      }
    }
    if (now() >= deadline) return { accepted: false, reason: "cto_acceptance_unconfirmed" };
    await sleep(options.pollMs ?? 200);
  }
}

// ─── Wedge detection (no Claude JSONL mtime) ───────────────────────────────

export type CtoWedgeInput = {
  paneCommand: string | null;
  paneDead: boolean;
  /** Visible busy indicator, or an open hook turn (turn-start without turn-stop). */
  busy: boolean;
  /** Age of the open hook turn, if any. */
  openTurnAgeMs: number | null;
  /** Oldest queued/undelivered CTO message age, if any. */
  oldestPendingAgeMs: number | null;
  /** Consecutive health ticks with an unchanged pane fingerprint. */
  unchangedTicks: number;
};

export type CtoWedgeVerdict =
  | { action: "none"; reason: string }
  | { action: "restart"; reason: "process_exited" | "pane_dead" }
  | { action: "probe"; reason: string }
  | { action: "respawn"; reason: string };

export const CTO_PENDING_ACK_MS = 10 * 60_000;
export const CTO_PROBE_TICKS = 6;
export const CTO_RESPAWN_TICKS = 10;
/** A single agent turn that stays open this long with a frozen screen is treated as a hang. */
export const CTO_MAX_OPEN_TURN_MS = 6 * 60 * 60_000;

const SHELLS = new Set(["zsh", "bash", "sh", "fish"]);

/**
 * Pure verdict. The key difference from the Claude supervisor: an idle agy with nothing pending is
 * HEALTHY however long its screen is unchanged, and a busy agy (long review) is healthy while its
 * turn is open. Only "work is waiting and the pane is frozen and not busy", or a turn open past
 * CTO_MAX_OPEN_TURN_MS with a frozen screen, escalates probe -> respawn.
 */
export function ctoWedgeVerdict(input: CtoWedgeInput): CtoWedgeVerdict {
  if (input.paneDead) return { action: "restart", reason: "pane_dead" };
  if (input.paneCommand !== null && SHELLS.has(input.paneCommand)) return { action: "restart", reason: "process_exited" };
  if (input.paneCommand === null) return { action: "none", reason: "pane_command_unknown" };
  const hungTurn = input.openTurnAgeMs !== null && input.openTurnAgeMs > CTO_MAX_OPEN_TURN_MS && input.unchangedTicks >= CTO_PROBE_TICKS;
  const stuckPending = !input.busy
    && input.oldestPendingAgeMs !== null && input.oldestPendingAgeMs > CTO_PENDING_ACK_MS && input.unchangedTicks >= CTO_PROBE_TICKS;
  if (!hungTurn && !stuckPending) {
    return { action: "none", reason: input.busy ? "busy" : input.oldestPendingAgeMs === null ? "idle_nothing_pending" : "pending_within_grace" };
  }
  if (input.unchangedTicks >= CTO_RESPAWN_TICKS) return { action: "respawn", reason: hungTurn ? "open_turn_frozen" : "pending_unacknowledged_frozen" };
  return { action: "probe", reason: hungTurn ? "open_turn_frozen" : "pending_unacknowledged_frozen" };
}

export { normalizePrompt };

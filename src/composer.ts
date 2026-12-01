// Shared paste -> dwell -> Enter timing and composer inspection for every
// MoP tmux text delivery (PM pane and numbered slots).
//
// Rajiv 2026-09-25: prompts were left buffered in the Claude Code composer
// because Enter arrived before the TUI finished ingesting the paste. One
// shared dwell (default 1000 ms) now precedes every submit key, and delivery
// is only verified once the composer input line is empty again.

function parseDelay(raw: string | undefined): number | null {
  if (raw === undefined || raw.trim() === "") return null;
  const n = Number.parseInt(raw, 10);
  return Number.isFinite(n) && n >= 0 ? n : null;
}

export function resolveInjectEnterDelayMs(primary?: string, legacy?: string): number {
  const configured = parseDelay(primary) ?? parseDelay(legacy) ?? 1000;
  return Math.max(1000, configured);
}

export const INJECT_ENTER_DELAY_MS: number = resolveInjectEnterDelayMs(
  process.env.MOP_INJECT_ENTER_DELAY_MS,
  process.env.MOP_PM_INJECT_ENTER_DELAY_MS,
);

/** Assignment handoffs need one extra second for Claude to consume a pasted
 * composer before its single submit key. Keep larger operator dwell settings. */
export function resolveAssignmentInjectEnterDelayMs(configured = INJECT_ENTER_DELAY_MS): number {
  return Math.max(2000, configured);
}

/**
 * Slash commands (Rajiv 2026-10-15, Claude Code 2.1.300): typing `/exit` opens
 * an autocomplete menu that swallows an immediate Enter, leaving the text
 * buffered. Slash-command delivery therefore clears the composer (Escape + C-u),
 * types the command, waits MOP_SLASH_COMMAND_ENTER_DELAY_MS (default 1000) and
 * sends Enter separately, retrying Enter once only if the exact text is still
 * buffered.
 */
export function isSlashCommand(command: string): boolean {
  return /^\/[A-Za-z][\w:-]*(?: [^\n]*)?$/.test(command);
}

export function resolveSlashCommandEnterDelayMs(raw = process.env.MOP_SLASH_COMMAND_ENTER_DELAY_MS): number {
  return parseDelay(raw) ?? 1000;
}

/** Composer contents a slash-command send may clear: empty, or our own command left buffered. */
export function slashComposerClearable(composer: string | null, command: string): boolean {
  return composer !== null && (composer === "" || composer.trim() === command.trim());
}

const RULE_LINE = /^\s*─{20,}\s*$/;
/** Claude Code hints shown while prompts sit in the queued-message area. */
const QUEUED_INPUT_PLACEHOLDER = /^press\s+up\s+to\s+edit\s+queued\s+messages$/i;
export const QUEUED_HINT = /press\s+up\s+to\s+edit\s+queued\s+messages|ctrl\+x\s+ctrl\+s\s+to\s+send\s+now/i;

/**
 * Return the text currently sitting in the Claude Code composer, "" when the
 * input line is empty, or null when no composer box can be recognised (other
 * runtimes, dialogs, unexpected layouts). Callers treat null as "cannot
 * judge" and keep their previous verification behaviour.
 */
/**
 * The Claude composer box and the screen above it. `composer` is "" for an
 * empty input line (including the queued-message placeholder). Null when no
 * ❯ box can be recognised — callers must not type.
 */
export function composerFrame(snapshot: string | null | undefined): { above: string; composer: string } | null {
  if (!snapshot) return null;
  const lines = snapshot.replace(/\s+$/, "").split("\n");
  for (let bottom = lines.length - 1; bottom > 0; bottom--) {
    if (!RULE_LINE.test(lines[bottom])) continue;
    let top = bottom - 1;
    while (top >= 0 && !RULE_LINE.test(lines[top])) top--;
    if (top < 0) return null;
    const body = lines.slice(top + 1, bottom);
    if (body.length === 0 || !/^\s*❯/.test(body[0])) {
      bottom = top + 1;
      continue;
    }
    const text = body
      .map((line, index) => (index === 0 ? line.replace(/^\s*❯/, "") : line))
      .join("\n")
      .trim();
    // While a busy turn holds queued messages (rendered above the box),
    // Claude shows this placeholder on an otherwise EMPTY input line.
    const composer = QUEUED_INPUT_PLACEHOLDER.test(text) ? "" : text;
    return { above: lines.slice(0, top).join("\n"), composer };
  }
  return null;
}

export function composerText(snapshot: string | null | undefined): string | null {
  const frame = composerFrame(snapshot);
  return frame ? frame.composer : null;
}

/**
 * Exact characters appended to a verified You-should-know quote. The
 * non-empty composer guard allows nothing else.
 * Rajiv DM D0AMF0XE6TS thread 1794143890.463219 / ts 1794144815.513229 said
 * "process this notice". The rendered quote (session 2026-11-08T18:09:58Z,
 * ts 1794161451.282159) is a side-agent block, and the text that actually
 * submitted it was a blank line plus "process this" — not a suffix glued
 * onto the quote. Anything else still fails the exact-ownership check.
 */
export const YSK_NOTICE_PROCESS_SUFFIX = "\n\nprocess this";

/**
 * First line Choice 2 inserts. Rajiv, DM D0AMF0XE6TS thread 1794143890.463219,
 * ts 1794203645.732629: "just match here's a note offered by the side agent".
 * The delivery path compares this line only, not the wrapped body.
 */
export const YSK_SIDE_AGENT_HEADER = "Here is a note offered by a side agent:";

/**
 * True when the first non-empty composer line is exactly the side-agent header.
 * Tolerates the ❯ prompt, a following nbsp, and blank lines above the header.
 * Text before that header is a human draft and must not match.
 */
export function composerStartsWithSideAgentHeader(composer: string | null | undefined): boolean {
  if (composer == null) return false;
  for (const line of composer.split("\n")) {
    const trimmed = line.replace(/^\s*❯[\s ]*/, "").trim();
    if (!trimmed) continue;
    return trimmed === YSK_SIDE_AGENT_HEADER;
  }
  return false;
}

export type YskNoticeAppend = { verifiedQuote: string };

/**
 * Narrow exception to the non-empty-composer guard. True only when this
 * submit is the You-should-know step that appends {@link YSK_NOTICE_PROCESS_SUFFIX}
 * onto the composer string just verified to be the quoted note. Any other
 * payload, quote, or caller is refused.
 */
export function yskNoticeAppendException(
  payload: string,
  prePasteComposer: string | null | undefined,
  noticeAppend: YskNoticeAppend | undefined,
): boolean {
  if (!noticeAppend) return false;
  const quote = noticeAppend.verifiedQuote;
  if (!quote.trim()) return false;
  if (prePasteComposer !== quote) return false;
  return payload === quote + YSK_NOTICE_PROCESS_SUFFIX;
}

/** Maintenance must not treat Claude's empty-looking queued-input placeholder
 * as an empty queue. Unknown layouts fail closed; own pasted slash text is
 * permitted only at the writer's pre-Enter recheck.
 */
export function maintenanceComposerMatches(snapshot: string | null | undefined, expected = ""): boolean {
  return !!snapshot && !QUEUED_HINT.test(snapshot) && composerText(snapshot) === expected;
}

function squash(text: string): string {
  return text.replace(/\s+/g, "");
}

/**
 * Width of the composer prompt (`❯` plus the following nbsp). Ink lays the
 * prompt and the input on one row, so every later logical line is captured
 * two columns in. tmux `-J` joins soft wraps but not these hard newlines.
 * A blank line is often captured empty because trailing spaces are trimmed.
 */
const PROMPT_CONTINUATION_INDENT = "  ";

/** Composer text with the prompt-column indent removed. */
export function logicalComposerText(composer: string): string {
  const lines = composer.split("\n");
  if (lines.length <= 1) return composer;
  const rest = lines.slice(1);
  const nonempty = rest.filter((line) => line.length > 0);
  if (nonempty.length === 0 || !nonempty.every((line) => line.startsWith(PROMPT_CONTINUATION_INDENT))) {
    return composer;
  }
  return [
    lines[0],
    ...rest.map((line) => (line.startsWith(PROMPT_CONTINUATION_INDENT) ? line.slice(PROMPT_CONTINUATION_INDENT.length) : line)),
  ].join("\n");
}

const MIN_WRAP_CONTENT = 8;

/**
 * Ink's composer wrap for one logical line. Break at the last space that still
 * fits in `width` columns. A token with no such space cannot be wrapped
 * confidently, so the caller fails closed. The break space is not kept: tmux
 * trims the trailing space, and the next visual line starts at the next word.
 */
function wrapLogicalLine(line: string, width: number): string[] | null {
  if (line.length <= width) return [line];
  const parts: string[] = [];
  let rest = line;
  while (rest.length > width) {
    const space = rest.slice(0, width).lastIndexOf(" ");
    if (space <= 0) return null;
    parts.push(rest.slice(0, space));
    rest = rest.slice(space + 1);
  }
  parts.push(rest);
  return parts;
}

/**
 * The composer text Ink paints for `logical` in a pane of `paneWidth` columns.
 * The prompt occupies two columns, so every visual line has that many columns
 * of text. Later visual lines are captured two columns in. A logical newline
 * is a real note-line boundary only when the next line starts with `"> "`;
 * those lines are never produced by a wrap. Null when the width or a token
 * cannot be wrapped confidently.
 */
export function renderWrappedComposer(logical: string, paneWidth: number): string | null {
  if (!Number.isInteger(paneWidth)) return null;
  const width = paneWidth - PROMPT_CONTINUATION_INDENT.length;
  if (width < MIN_WRAP_CONTENT) return null;
  const visual: string[] = [];
  for (const line of logical.split("\n")) {
    const wrapped = wrapLogicalLine(line, width);
    if (!wrapped) return null;
    visual.push(...wrapped);
  }
  return visual
    .map((line, index) => (index === 0 || line.length === 0 ? line : PROMPT_CONTINUATION_INDENT + line))
    .join("\n");
}

/**
 * True when the captured composer is exactly the wrapped rendering of `logical`
 * at `paneWidth`. Characters and spaces stay exact. A manual break, including
 * one inside a word, is not a wrap point and does not match. Unknown width
 * fails closed.
 */
export function composerMatchesLogical(
  composer: string | null | undefined,
  logical: string,
  paneWidth: number | null,
): boolean {
  if (composer == null || paneWidth == null) return false;
  const expected = renderWrappedComposer(logical, paneWidth);
  return expected != null && composer === expected;
}

/**
 * One shell observation: two width reads bracket the capture. A resize or an
 * unreadable width is null, so a decision cannot use a composer from a
 * different width. The returned text is the capture between those reads, not
 * an earlier snapshot.
 */
export function parseBoundPaneObservation(stdout: string): { width: number; text: string } | null {
  const firstBreak = stdout.indexOf("\n");
  if (firstBreak < 0) return null;
  const width = Number(stdout.slice(0, firstBreak).trim());
  const rest = stdout.slice(firstBreak + 1);
  const secondBreak = rest.indexOf("\n");
  if (secondBreak < 0) return null;
  const again = Number(rest.slice(0, secondBreak).trim());
  if (!Number.isInteger(width) || width !== again) return null;
  return { width, text: rest.slice(secondBreak + 1) };
}

/**
 * True only when the full payload is visible in the composer. Claude's
 * `[Pasted text ...]` placeholder hides its contents and cannot prove that a
 * truncated paste contains the expected head, middle, and tail.
 */
export function composerHoldsPayload(composer: string, payload: string): boolean {
  if (/\[Pasted text/i.test(composer)) return false;
  const expected = squash(payload.trim());
  if (!expected) return composer.trim() === "";
  return squash(composer).includes(expected);
}

/**
 * True only when the visible composer is attributable to this refused paste:
 * the pre-paste composer was empty, and the post-paste text is EITHER the
 * complete payload OR a collapsed bracketed-paste placeholder (with any
 * visible tail matching this payload). A visible slice, prefix or scrolled
 * window tail is never ownership: a hidden foreign prefix can sit above an
 * identical visible tail. Ambiguous or truncated text is left untouched for
 * an explicit, generation-fenced clear-composer.
 */
export function composerIsRefusedPasteContent(composer: string, payload: string): boolean {
  const expected = squash(payload.trim());
  if (!expected || !composer.trim()) return false;

  const placeholder = composer.trim().match(
    /^\[Pasted text(?:\s+#\d+)?(?:\s+\+\d+\s+lines?)?\](?:\n([\s\S]*))?$/i,
  );
  if (placeholder) {
    const visibleTail = squash(placeholder[1] ?? "");
    return visibleTail === "" || expected.endsWith(visibleTail);
  }

  return squash(composer.trim()) === expected;
}

/**
 * Mid-clear ownership: after some C-u presses a multi-line payload leaves
 * exactly its first k whole lines. Anything else (foreign text, a partial
 * line, a different order) is not ours and stops the clear.
 */
function composerIsPayloadLinePrefix(composer: string, payload: string): boolean {
  const visible = squash(composer.trim());
  if (!visible) return false;
  let acc = "";
  for (const line of payload.trim().split("\n")) {
    acc += squash(line);
    if (acc === visible) return true;
  }
  return false;
}

const PLACEHOLDER_RE = /\[Pasted text(?:\s+#(\d+))?(?:\s+\+\d+\s+lines?)?\]/gi;

/** Highest `[Pasted text #N]` number in the composer, 0 when none. */
export function maxPastePlaceholderNumber(composer: string | null | undefined): number {
  let max = 0;
  for (const m of (composer ?? "").matchAll(PLACEHOLDER_RE)) {
    max = Math.max(max, m[1] ? Number(m[1]) : 1);
  }
  return max;
}

/** True when the composer holds only collapsed-paste placeholders (stale MoP pastes). */
export function composerIsOnlyPastePlaceholders(composer: string | null | undefined): boolean {
  if (!composer || !composer.trim()) return false;
  return composer.replace(PLACEHOLDER_RE, "").trim() === "";
}

/**
 * Claude Code collapses large pastes into `[Pasted text #N ...]`. A placeholder
 * whose N exceeds every placeholder present before the paste proves that this
 * paste landed in the composer.
 */
export function composerShowsNewPastePlaceholder(composer: string, prePasteComposer: string | null | undefined): boolean {
  const current = maxPastePlaceholderNumber(composer);
  return current > 0 && current > maxPastePlaceholderNumber(prePasteComposer);
}

export type EmptyComposerWaitDeps = {
  capture: () => Promise<string | null>;
  sleep: (ms: number) => Promise<void>;
  stableMs?: number;
  timeoutMs?: number;
  pollMs?: number;
};

export type EmptyComposerWaitResult =
  | { ready: true; snapshot: string; waitedMs: number }
  | { ready: false; snapshot: string | null; waitedMs: number };

/**
 * Wait for a readable empty Claude composer to remain empty before a paste.
 * A cleared input line alone is not enough immediately after `/clear`: the
 * new TUI can still be settling, and a paste during that transition can lose
 * its head. On timeout, callers must leave the pane untouched.
 */
export async function waitForEmptyComposer(deps: EmptyComposerWaitDeps): Promise<EmptyComposerWaitResult> {
  const stableMs = deps.stableMs ?? INJECT_ENTER_DELAY_MS;
  const timeoutMs = deps.timeoutMs ?? 3000;
  const pollMs = deps.pollMs ?? 250;
  let waitedMs = 0;
  let stableForMs = 0;
  let lastComposer: string | null = null;
  let lastSnapshot: string | null = null;

  for (;;) {
    const snapshot = await deps.capture();
    lastSnapshot = snapshot;
    const composer = composerText(snapshot);
    if (composer === "") {
      stableForMs = lastComposer === "" ? stableForMs + pollMs : 0;
      lastComposer = "";
      if (stableForMs >= stableMs && snapshot !== null) {
        return { ready: true, snapshot, waitedMs };
      }
    } else {
      lastComposer = composer;
      stableForMs = 0;
    }

    if (waitedMs >= timeoutMs) {
      return { ready: false, snapshot: lastSnapshot, waitedMs };
    }
    const sleepMs = Math.min(pollMs, timeoutMs - waitedMs);
    await deps.sleep(sleepMs);
    waitedMs += sleepMs;
  }
}

export type SubmitCheckResult = {
  /** true/false once the composer was readable before Enter; null if unrecognised. */
  payloadSeen: boolean | null;
  /** True only after the complete payload stays unchanged for the readiness interval. */
  payloadStable: boolean | null;
  /** true/false once the composer was readable after Enter; null if unrecognised. */
  cleared: boolean | null;
  /** Present only when Claude confirms this still-visible prompt is queued. */
  queued?: true;
  enterPresses: number;
};

export type RefusedPasteCleanupResult = {
  attempted: boolean;
  cleared: boolean;
  reason:
    | "pre_paste_composer_not_empty"
    | "enter_already_sent"
    | "composer_unreadable"
    | "composer_already_empty"
    | "composer_changed_after_refusal"
    | "composer_not_owned_by_send"
    | "pane_mode_refused"
    | "clear_key_outcome_unknown"
    | "composer_cleared"
    | "composer_empty_not_confirmed";
};

export type RefusedPasteCleanupDeps = {
  /** The composer contents captured immediately before this send pasted. */
  prePasteComposer: string | null;
  /** Last readable composer contents seen by submit verification. */
  lastObservedComposer: string | null;
  enterPresses: number;
  capture: () => Promise<string | null>;
  /**
   * Return true after sending C-u; false (or a refusal string) when the pane
   * mode or the operation generation changed and C-u must not be sent.
   * `expectedComposer` is the exact composer text this helper last verified as
   * owned (the verified draft for the first key, the validated remainder for
   * every later key). A caller that awaits anything (an ownership probe)
   * before its key must re-read the composer AFTER that await and send C-u
   * only when it still equals `expectedComposer`: a person may have typed
   * meanwhile (CTO REVISE C0ALZJHGE49/1794941233.245629, ts 1794951624.218829).
   */
  clearComposer: (expectedComposer: string) => Promise<boolean | string>;
  sleep: (ms: number) => Promise<void>;
  stableMs?: number;
  timeoutMs?: number;
  pollMs?: number;
};

type OwnedRepresentation =
  | { kind: "plain" }
  | { kind: "placeholder"; ids: Set<number> };

function placeholderIds(text: string): Set<number> {
  const ids = new Set<number>();
  for (const m of text.matchAll(PLACEHOLDER_RE)) ids.add(m[1] ? Number(m[1]) : 1);
  return ids;
}

/** Plaintext when no collapsed-paste placeholder is visible; else the exact placeholder IDs. */
function recordOwnedRepresentation(composer: string): OwnedRepresentation {
  return /\[Pasted text/i.test(composer) ? { kind: "placeholder", ids: placeholderIds(composer) } : { kind: "plain" };
}

/**
 * After a press, what is left must still be exactly what the send owned:
 * plaintext -> the payload's first k whole lines and NO placeholder at all;
 * placeholder -> only placeholders whose IDs were recorded (nothing else).
 */
function remainderIsStillOwned(remaining: string, owned: OwnedRepresentation, payload: string): boolean {
  if (owned.kind === "plain") {
    return !/\[Pasted text/i.test(remaining) && composerIsPayloadLinePrefix(remaining, payload);
  }
  if (remaining.replace(PLACEHOLDER_RE, "").trim() !== "") return false;
  for (const id of placeholderIds(remaining)) {
    if (!owned.ids.has(id)) return false;
  }
  return true;
}

/**
 * Recover a refused paste only when the send began from a readable empty
 * composer, no Enter was sent, and a fresh read still matches the refused
 * paste observed by verification. C-u is sent once; the payload is never
 * resubmitted and a changed/unreadable composer is left untouched.
 */
export async function clearOwnedRefusedPasteComposer(
  payload: string,
  deps: RefusedPasteCleanupDeps,
): Promise<RefusedPasteCleanupResult> {
  if (deps.prePasteComposer !== "" && !composerIsOnlyPastePlaceholders(deps.prePasteComposer)) {
    return { attempted: false, cleared: false, reason: "pre_paste_composer_not_empty" };
  }
  if (deps.enterPresses !== 0) {
    return { attempted: false, cleared: false, reason: "enter_already_sent" };
  }

  const currentSnapshot = await deps.capture();
  const currentComposer = composerText(currentSnapshot);
  if (currentComposer === null) {
    return { attempted: false, cleared: false, reason: "composer_unreadable" };
  }
  if (currentComposer === "") {
    return { attempted: false, cleared: true, reason: "composer_already_empty" };
  }
  if (currentComposer !== deps.lastObservedComposer) {
    return { attempted: false, cleared: false, reason: "composer_changed_after_refusal" };
  }
  if (!composerIsRefusedPasteContent(currentComposer, payload) && !composerIsOnlyPastePlaceholders(currentComposer)) {
    return { attempted: false, cleared: false, reason: "composer_not_owned_by_send" };
  }

  // Record the OWNED representation now, from the composer verified unchanged
  // since the refused paste: either the complete plaintext payload, or the exact
  // collapsed-paste placeholder IDs. Mid-clear ownership is judged against that
  // record only: plaintext cleanup never becomes placeholder cleanup, and a new
  // or different placeholder (a foreign paste) stops the clear.
  const owned = recordOwnedRepresentation(currentComposer);
  // C-u only deletes back to the start of the current input line, so a
  // multi-line plaintext payload needs one press per payload line, and a
  // placeholder form needs one per owned token plus one per visible line.
  const maxPresses = Math.min(
    MAX_COMPOSER_CLEAR_PRESSES,
    owned.kind === "plain"
      ? Math.max(1, payload.trim().split("\n").length)
      : owned.ids.size + currentComposer.split("\n").length,
  );
  // The composer text the next key may act on: verified above for press 0, then the remainder validated after each press.
  let expectedComposer = currentComposer;
  for (let presses = 0; ; presses++) {
    let clearSent: boolean | string;
    try {
      clearSent = await deps.clearComposer(expectedComposer);
    } catch {
      return { attempted: true, cleared: false, reason: "clear_key_outcome_unknown" };
    }
    if (clearSent !== true) {
      return presses === 0
        ? { attempted: false, cleared: false, reason: "pane_mode_refused" }
        : { attempted: true, cleared: false, reason: "composer_empty_not_confirmed" };
    }

    const empty = await waitForEmptyComposer({
      capture: deps.capture,
      sleep: deps.sleep,
      stableMs: deps.stableMs ?? 250,
      timeoutMs: deps.timeoutMs ?? 1000,
      pollMs: deps.pollMs ?? 250,
    });
    if (empty.ready) return { attempted: true, cleared: true, reason: "composer_cleared" };
    const remaining = composerText(empty.snapshot);
    if (
      presses + 1 >= maxPresses
      || remaining === null
      || !remainderIsStillOwned(remaining, owned, payload)
    ) {
      return { attempted: true, cleared: false, reason: "composer_empty_not_confirmed" };
    }
    expectedComposer = remaining;
  }
}

/** Upper bound on C-u presses for one composer clear (one per input line). */
export const MAX_COMPOSER_CLEAR_PRESSES = 60;

export type ComposerClearResult = {
  cleared: boolean;
  presses: number;
  reason:
    | "already_empty" | "composer_unreadable" | "pane_mode_refused" | "generation_fenced"
    | "composer_cleared" | "composer_empty_not_confirmed";
  /** Typed drift reason when the generation fence refused a key. */
  fenceReason?: string;
  /** Characters that were in the composer before the clear (never the text itself). */
  beforeChars: number;
};

/**
 * Operator recovery: empty whatever sits in the composer, whoever put it
 * there (stale refused pastes, concatenated sends), but only while the
 * caller's generation fence holds before EACH key. Only ever presses C-u
 * (never Enter, never Escape, never Ctrl-C) and stops as soon as the composer
 * reads empty and stays empty, so it cannot submit or cancel anything.
 */
export async function clearComposerText(deps: {
  capture: () => Promise<string | null>;
  /**
   * Send one C-u; return false when the pane mode forbids it, or a string
   * (typed drift reason) when the generation fence refused the key.
   */
  clearComposer: () => Promise<boolean | string>;
  sleep: (ms: number) => Promise<void>;
  maxPresses?: number;
  stableMs?: number;
  timeoutMs?: number;
  pollMs?: number;
}): Promise<ComposerClearResult> {
  const before = composerText(await deps.capture());
  if (before === null) return { cleared: false, presses: 0, reason: "composer_unreadable", beforeChars: 0 };
  const beforeChars = before.length;
  if (before === "") return { cleared: true, presses: 0, reason: "already_empty", beforeChars };
  const maxPresses = deps.maxPresses ?? MAX_COMPOSER_CLEAR_PRESSES;
  let presses = 0;
  while (presses < maxPresses) {
    const sent = await deps.clearComposer();
    if (typeof sent === "string") {
      return { cleared: false, presses, reason: "generation_fenced", fenceReason: sent, beforeChars };
    }
    if (!sent) {
      return { cleared: false, presses, reason: presses === 0 ? "pane_mode_refused" : "composer_empty_not_confirmed", beforeChars };
    }
    presses++;
    const empty = await waitForEmptyComposer({
      capture: deps.capture,
      sleep: deps.sleep,
      stableMs: deps.stableMs ?? 250,
      timeoutMs: deps.timeoutMs ?? 500,
      pollMs: deps.pollMs ?? 250,
    });
    if (empty.ready) return { cleared: true, presses, reason: "composer_cleared", beforeChars };
    if (composerText(empty.snapshot) === null) break;
  }
  return { cleared: false, presses, reason: "composer_empty_not_confirmed", beforeChars };
}

/**
 * Long or many-line sends overflow the TUI's capped composer window in a
 * narrow pane (the head scrolls out of view and can never be verified).
 * Bracketed paste makes the TUI collapse them into one `[Pasted text #N]`
 * placeholder, which the submit check accepts.
 */
export const BRACKETED_PASTE_MIN_BYTES = 600;
export const BRACKETED_PASTE_MIN_LINES = 6;

export function shouldUseBracketedPaste(payload: Buffer | string): boolean {
  const text = typeof payload === "string" ? payload : payload.toString("utf8");
  if (Buffer.byteLength(text, "utf8") >= BRACKETED_PASTE_MIN_BYTES) return true;
  return text.split("\n").length > BRACKETED_PASTE_MIN_LINES;
}

export type SubmitCheckDeps = {
  capture: () => Promise<string | null>;
  pressSubmit: () => Promise<void>;
  sleep: (ms: number) => Promise<void>;
  /** Composer contents sampled before paste; non-empty or unknown blocks Enter. */
  prePasteComposer?: string | null;
  dwellMs?: number;
  payloadGraceMs?: number;
  /**
   * You-should-know only. When set, a non-empty pre-paste composer is allowed
   * solely if {@link yskNoticeAppendException} matches this payload. Every
   * other non-empty composer still blocks Enter.
   */
  noticeAppend?: YskNoticeAppend;
  /** Time the complete visible composer must remain unchanged before Enter. */
  payloadStableMs?: number;
  /** Bounded time to reach a stable complete composer after it first appears. */
  payloadStableGraceMs?: number;
  clearGraceMs?: number;
  pollMs?: number;
  /** Upper bound on Enter presses; guarded recovery nudges pass 1. Default 2. */
  maxEnterPresses?: number;
  /**
   * You-should-know only. Width and composer from one observation. Missing
   * width fails closed. The poll must not approve a composer captured earlier.
   */
  observeComposer?: () => Promise<{ width: number; text: string } | null>;
};

/**
 * Paste has already happened. Dwell, wait (bounded) until the composer shows
 * the payload, then press Enter and confirm either an empty input line or
 * Claude's queued-message indicator for the unchanged prompt. If the composer
 * is partial or unreadable, leave it untouched for an operator; never submit
 * unrelated text or automatically press Enter a second time.
 */
export async function submitWithComposerCheck(payload: string, deps: SubmitCheckDeps): Promise<SubmitCheckResult> {
  const dwellMs = deps.dwellMs ?? INJECT_ENTER_DELAY_MS;
  const payloadGraceMs = deps.payloadGraceMs ?? 5000;
  const payloadStableMs = deps.payloadStableMs ?? INJECT_ENTER_DELAY_MS;
  const payloadStableGraceMs = deps.payloadStableGraceMs ?? payloadGraceMs + payloadStableMs;
  const clearGraceMs = deps.clearGraceMs ?? 5000;
  const pollMs = deps.pollMs ?? 250;

  const noticeAppendOk = yskNoticeAppendException(payload, deps.prePasteComposer, deps.noticeAppend);
  if (deps.prePasteComposer !== undefined && deps.prePasteComposer !== "" && !noticeAppendOk) {
    return {
      payloadSeen: deps.prePasteComposer === null ? null : false,
      payloadStable: deps.prePasteComposer === null ? null : false,
      cleared: null,
      enterPresses: 0,
    };
  }

  await deps.sleep(dwellMs);

  // After a PM relaunch the TUI may still be booting: the composer frame is not
  // visible yet, so composerText returns null and the loop would break immediately
  // with enterPresses: 0 — the text sits in the input box. Wait (bounded) for the
  // composer frame to become visible before proceeding.
  let composerVisibleWaited = 0;
  const composerVisibleGraceMs = deps.payloadStableGraceMs ?? payloadGraceMs + payloadStableMs;
  for (;;) {
    const probe = composerText(await deps.capture());
    if (probe !== null) break;
    await deps.sleep(pollMs);
    composerVisibleWaited += pollMs;
    if (composerVisibleWaited >= composerVisibleGraceMs) break;
  }

  let payloadSeen: boolean | null = null;
  let payloadDiscovered = false;
  let payloadWaited = 0;
  let payloadStableWaited = 0;
  let stableComposer: string | null = null;
  let stableForMs = 0;
  let payloadStable: boolean | null = false;
  for (;;) {
    let composer: string | null;
    if (noticeAppendOk) {
      const observed = deps.observeComposer ? await deps.observeComposer() : null;
      // A width mismatch used to discard the capture. The header check does not
      // use width; fall back to a plain capture so a resize cannot block Enter.
      composer = composerText(observed ? observed.text : await deps.capture());
    } else {
      composer = composerText(await deps.capture());
    }
    if (composer === null) {
      payloadStable = null;
      break;
    }
    // Notice delivery matches the header line only (Rajiv ts 1794203645.732629).
    // Width and re-wrap are not consulted; a human line before the header misses.
    payloadSeen = noticeAppendOk
      ? composerStartsWithSideAgentHeader(composer) && !/\[Pasted text/i.test(composer)
      : composerHoldsPayload(composer, payload)
        || composerShowsNewPastePlaceholder(composer, deps.prePasteComposer);
    if (payloadSeen) {
      payloadDiscovered = true;
      if (composer === stableComposer) {
        stableForMs += pollMs;
      } else {
        stableComposer = composer;
        stableForMs = 0;
      }
      if (stableForMs >= payloadStableMs) {
        payloadStable = true;
        break;
      }
      if (payloadStableWaited >= payloadStableGraceMs) break;
    } else {
      stableComposer = null;
      stableForMs = 0;
      if (!payloadDiscovered && payloadWaited >= payloadGraceMs) break;
      if (payloadDiscovered && payloadStableWaited >= payloadStableGraceMs) break;
    }
    await deps.sleep(pollMs);
    if (payloadDiscovered) payloadStableWaited += pollMs;
    else payloadWaited += pollMs;
  }

  if (payloadSeen !== true || payloadStable !== true) {
    return { payloadSeen, payloadStable, cleared: null, enterPresses: 0 };
  }

  const submittedComposer = stableComposer;
  let enterPresses = 0;
  let cleared: boolean | null = null;
  let queued = false;
  // One Enter, then verify; retry Enter once only if the exact pasted composer
  // is still sitting there (Enter was swallowed), never after it changed.
  const maxEnterPresses = Math.min(2, Math.max(1, deps.maxEnterPresses ?? 2));
  for (let attempt = 0; attempt < maxEnterPresses; attempt++) {
    await deps.pressSubmit();
    enterPresses++;
    let lastComposer: string | null = null;
    for (let waited = 0; ; waited += pollMs) {
      await deps.sleep(pollMs);
      const snapshot = await deps.capture();
      lastComposer = composerText(snapshot);
      if (lastComposer === null) {
        cleared = null;
        break;
      }
      cleared = lastComposer === "";
      if (
        !cleared
        && QUEUED_HINT.test(snapshot ?? "")
        && submittedComposer !== null
        && squash(lastComposer) === squash(submittedComposer)
      ) {
        queued = true;
        break;
      }
      if (cleared || waited + pollMs >= clearGraceMs) break;
    }
    if (queued) break;
    // Mid-turn TUIs reflow the composer after Enter (wrap/indent changes), so
    // compare whitespace-normalized text: retry only when it is still exactly
    // our submitted composer, never after foreign text appeared.
    if (cleared !== false || lastComposer === null || submittedComposer === null) break;
    // Notice submits own the exact composer only. The ordinary paste path still
    // tolerates wrap/indent reflow; that tolerance is not a notice hole.
    const stillOwned = noticeAppendOk
      ? lastComposer === submittedComposer
      : squash(lastComposer) === squash(submittedComposer);
    if (!stillOwned) break;
  }

  return queued
    ? { payloadSeen, payloadStable, cleared, queued: true, enterPresses }
    : { payloadSeen, payloadStable, cleared, enterPresses };
}

/**
 * Pre-Enter ownership for a paste into a composer verified empty just before
 * it: the composer holds exactly this payload, or - only for an eligible
 * bracketed multiline send - exactly one newly created collapsed-paste
 * placeholder attributable to this payload and nothing else. A short send
 * (e.g. /exit) never owns an opaque placeholder: it may be a foreign paste.
 */
export function composerOwnsOnlyPayload(
  composer: string | null,
  payload: string,
  opts: { allowOpaquePlaceholder: boolean; prePasteComposer?: string | null },
): boolean {
  if (composer === null) return false;
  const expected = squash(payload.trim());
  if (!expected) return false;
  if (squash(composer.trim()) === expected) return true;
  if (!opts.allowOpaquePlaceholder) return false;
  return [...composer.matchAll(PLACEHOLDER_RE)].length === 1
    && composerIsOnlyPastePlaceholders(composer)
    && composerIsRefusedPasteContent(composer, payload)
    && composerShowsNewPastePlaceholder(composer, opts.prePasteComposer ?? "");
}

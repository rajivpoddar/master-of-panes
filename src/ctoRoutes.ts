/**
 * CTO (agy) HTTP surface. Additive: nothing here touches the PM send path, the PM hook chain or
 * any `/slots/:n` route (rule 50). The CTO is addressed only through `/cto/*` and `/hooks/cto`.
 *
 *   POST /hooks/cto        agy lifecycle hooks (SessionStart / PreInvocation / PostInvocation / Stop).
 *                          Tracks the open turn and the prompt each turn started with. Always 200.
 *   POST /cto/send         keyed (Idempotency-Key) delivery into the CTO pane, with custody and proof
 *                          that agy RECORDED the prompt (hook turn-start prompt match).
 *   GET  /cto/send-status  custody row for a key.
 *   GET  /cto/health       pane identity, busy/open-turn state, last hook age.
 *
 * Delivery contract (the bridge's durable outbox is the queue):
 *   - Busy or a non-empty composer is a ZERO-EFFECT refusal (409/503, safe_to_retry) after a bounded
 *     wait for the turn to end, so the sender retries with its own backoff and nothing is lost on a
 *     MoP restart. Nothing is ever typed over operator text.
 *   - 200 only when agy's own hook reported a turn whose prompt equals the pasted text.
 *   - A paste with no such proof is UNKNOWN (502): never auto-resent, never reported delivered.
 */
import { randomBytes } from "node:crypto";
import { unlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { Hono } from "hono";

import {
  CTO_MAX_OPEN_TURN_MS, agyComposer, agyComposerHolds, agyIsBusy, confirmAgyAcceptance,
  type AgyHookPromptEvent, type AgyProfile, DEFAULT_AGY_PROFILE,
} from "./agyAdapter.js";
import { CTO_SLOT_ID, type CtoPaneConfig, type CtoPaneResult } from "./ctoPane.js";
import { execShell } from "./asyncCommand.js";
import { sha256Hex, type SendCustodyJournal, parseIdempotencyKey, type SendOutcome } from "./sendCustody.js";

export type CtoHookPayload = {
  hookEventName?: string;
  conversationId?: string;
  transcriptPath?: string;
  lastUserInput?: string;
  invocationNum?: number;
  executionNum?: number;
  fullyIdle?: boolean;
  terminationReason?: string;
};

/** In-memory view of the agy session built from hooks. Rebuilt from the next hook after a MoP restart. */
export class CtoTurnTracker {
  private prompts: AgyHookPromptEvent[] = [];
  private openSinceMs: number | null = null;
  private lastHookMs: number | null = null;
  conversationId: string | null = null;
  transcriptPath: string | null = null;
  lastStop: { atMs: number; fullyIdle: boolean; reason: string } | null = null;
  /** When a delivery first failed to land (busy / unconfirmed) and has not been satisfied since. */
  private pendingSinceMs: number | null = null;

  constructor(private readonly now: () => number = Date.now) {}

  record(p: CtoHookPayload): void {
    const at = this.now();
    this.lastHookMs = at;
    if (typeof p.conversationId === "string") {
      if (this.conversationId && this.conversationId !== p.conversationId) {
        this.prompts = [];
        this.openSinceMs = null;
      }
      this.conversationId = p.conversationId;
    }
    if (typeof p.transcriptPath === "string") this.transcriptPath = p.transcriptPath;
    const event = p.hookEventName;
    const prompt = typeof p.lastUserInput === "string" ? p.lastUserInput : null;
    if (event === "SessionStart" || event === "PreInvocation") {
      if (prompt !== null) this.prompts.push({ prompt, atMs: at });
      if (this.openSinceMs === null) this.openSinceMs = at;
      if (this.prompts.length > 64) this.prompts.splice(0, this.prompts.length - 64);
    } else if (event === "Stop") {
      this.openSinceMs = null;
      this.lastStop = { atMs: at, fullyIdle: p.fullyIdle === true, reason: String(p.terminationReason ?? "") };
    }
  }

  promptEvents(): AgyHookPromptEvent[] { return this.prompts.slice(); }
  openAgeMs(): number | null { return this.openSinceMs === null ? null : this.now() - this.openSinceMs; }
  lastHookAgeMs(): number | null { return this.lastHookMs === null ? null : this.now() - this.lastHookMs; }
  /** The pane was (re)started: any open turn belongs to the dead process. */
  reset(): void { this.prompts = []; this.openSinceMs = null; this.lastStop = null; this.pendingSinceMs = null; }
  markPending(): void { if (this.pendingSinceMs === null) this.pendingSinceMs = this.now(); }
  clearPending(): void { this.pendingSinceMs = null; }
  pendingAgeMs(): number | null { return this.pendingSinceMs === null ? null : this.now() - this.pendingSinceMs; }
}

/** A hook that opened a turn but whose Stop never came cannot hold the CTO "busy" forever. */
export const CTO_LOST_STOP_MS = 60_000;

/**
 * Busy = the screen shows a running turn, OR a hook turn is open and was not contradicted by an idle
 * screen for CTO_LOST_STOP_MS (a lost Stop hook must not wedge delivery). Hard cap CTO_MAX_OPEN_TURN_MS.
 */
export function ctoIsBusy(screen: string, openAgeMs: number | null, profile: AgyProfile = DEFAULT_AGY_PROFILE): boolean {
  if (agyIsBusy(screen, profile)) return true;
  if (openAgeMs === null || openAgeMs >= CTO_MAX_OPEN_TURN_MS) return false;
  return openAgeMs < CTO_LOST_STOP_MS;
}

export type CtoRouteDeps = {
  journal: SendCustodyJournal;
  tracker: CtoTurnTracker;
  config: () => CtoPaneConfig;
  verify: () => Promise<CtoPaneResult>;
  capture: (paneId: string) => Promise<string>;
  /** Paste `text` as ONE bracketed paste (no Enter). Resolves false if tmux refused. */
  paste: (paneId: string, text: string) => Promise<boolean>;
  submit: (paneId: string) => Promise<boolean>;
  profile?: AgyProfile;
  logEvent: (slot: number, type: string, payload: Record<string, unknown>) => void;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
  /** Bounded wait for the current turn to end before a zero-effect `cto_busy` refusal. */
  waitIdleMs?: number;
  acceptanceTimeoutMs?: number;
  pasteDwellMs?: number;
};

const json = (body: unknown, status: number): Response =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const refusal = (reason: string, status: number, detail?: string): SendOutcome => ({
  status,
  body: { success: false, reason, zero_effect: true, safe_to_retry: true, ...(detail ? { detail } : {}) },
});

export function registerCtoRoutes(app: Hono, deps: CtoRouteDeps): void {
  const now = deps.now ?? Date.now;
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const profile = deps.profile ?? DEFAULT_AGY_PROFILE;
  const waitIdleMs = deps.waitIdleMs ?? 20_000;
  const acceptanceTimeoutMs = deps.acceptanceTimeoutMs ?? 15_000;
  const dwellMs = deps.pasteDwellMs ?? 400;
  // One writer into the pane at a time: two keyed sends must never interleave their pastes.
  let tail: Promise<unknown> = Promise.resolve();
  const serialized = <T>(fn: () => Promise<T>): Promise<T> => {
    const next = tail.then(fn, fn);
    tail = next.catch(() => undefined);
    return next;
  };

  app.post("/hooks/cto", async (c) => {
    const body = (await c.req.json().catch(() => null)) as CtoHookPayload | null;
    // Fail open: agy hooks are synchronous, so this must be quick and never an error.
    if (body && typeof body === "object") {
      deps.tracker.record(body);
      const prompt = typeof body.lastUserInput === "string" ? body.lastUserInput : null;
      deps.logEvent(CTO_SLOT_ID, "cto_hook", {
        hook: body.hookEventName ?? null,
        conversationId: body.conversationId ?? null,
        promptSha: prompt === null ? null : sha256Hex(prompt).slice(0, 16),
        promptChars: prompt === null ? null : prompt.length,
        fullyIdle: body.fullyIdle ?? null,
        terminationReason: body.terminationReason ?? null,
      });
    }
    return c.json({});
  });

  app.get("/cto/health", async (c) => {
    const config = deps.config();
    const pane = await deps.verify();
    let busy: boolean | null = null;
    let composer: string | null = null;
    if (pane.ok) {
      const screen = await deps.capture(pane.snapshot.paneId).catch(() => null);
      if (screen !== null) {
        busy = ctoIsBusy(screen, deps.tracker.openAgeMs(), profile);
        composer = agyComposer(screen, profile).kind;
      }
    }
    return c.json({
      configured: config.paneId !== "",
      pane: pane.ok ? { ok: true, command: pane.snapshot.currentCommand, paneId: pane.snapshot.paneId } : { ok: false, reason: pane.reason, detail: pane.detail },
      busy,
      composer,
      openTurnAgeMs: deps.tracker.openAgeMs(),
      lastHookAgeMs: deps.tracker.lastHookAgeMs(),
      lastStop: deps.tracker.lastStop,
      conversationId: deps.tracker.conversationId,
    });
  });

  app.get("/cto/send-status", (c) => {
    const key = parseIdempotencyKey(c.req.query("key"));
    if (!key) return c.json({ error: "Missing or invalid 'key'" }, 400);
    const row = deps.journal.lookup(`${CTO_SLOT_ID}:${key}`);
    if (!row) return c.json({ found: false, state: null }, 404);
    return c.json({ found: true, state: row.state, reason: row.reason, attempts: row.attempts, updated_at: row.updated_at });
  });

  app.post("/cto/send", async (c) => {
    const key = parseIdempotencyKey(c.req.header("idempotency-key"));
    if (!key) return c.json({ success: false, reason: "idempotency_key_required", zero_effect: true, safe_to_retry: false }, 400);
    const body = (await c.req.json().catch(() => null)) as { text?: unknown } | null;
    const text = typeof body?.text === "string" ? body.text.replace(/\r\n/g, "\n").trim() : "";
    if (!text) return c.json({ success: false, reason: "empty_text", zero_effect: true, safe_to_retry: false }, 400);

    const first = await deps.verify();
    if (!first.ok) {
      // Nothing recorded, nothing written.
      return c.json({ success: false, reason: first.reason, detail: first.detail, zero_effect: true, safe_to_retry: true, idempotency_key: key }, 409);
    }
    const paneId = first.snapshot.paneId;
    const recipientIntact = async (): Promise<boolean> => {
      const again = await deps.verify();
      return again.ok && again.snapshot.paneId === paneId;
    };

    const run = await deps.journal.run(
      { scope: `${CTO_SLOT_ID}:${key}`, slot: CTO_SLOT_ID, key, digest: sha256Hex(text), commandDigest: sha256Hex(text), destination: paneId },
      () => serialized(async (): Promise<SendOutcome> => {
        // 1. Wait (bounded) for the current turn to end, then require an idle, EMPTY composer.
        const deadline = now() + waitIdleMs;
        let screen = await deps.capture(paneId).catch(() => "");
        let composer = agyComposer(screen, profile);
        while ((ctoIsBusy(screen, deps.tracker.openAgeMs(), profile) || composer.kind === "text") && now() < deadline) {
          await sleep(500);
          screen = await deps.capture(paneId).catch(() => "");
          composer = agyComposer(screen, profile);
        }
        if (ctoIsBusy(screen, deps.tracker.openAgeMs(), profile)) { deps.tracker.markPending(); return refusal("cto_busy", 503); }
        if (composer.kind === "text") return refusal("cto_composer_not_empty", 409);
        if (composer.kind === "unknown") return refusal("cto_composer_unreadable", 409, composer.reason);
        if (!(await recipientIntact())) return refusal("recipient_changed", 409);

        // 2. Paste as one bracketed paste and prove it landed before submitting.
        const pastedAt = now();
        if (!(await deps.paste(paneId, text))) return refusal("cto_paste_failed", 502);
        await sleep(dwellMs);
        const after = agyComposer(await deps.capture(paneId).catch(() => ""), profile);
        const landed = after.kind === "text" && (agyComposerHolds(after, text) || after.text.includes("[Pasted text"));
        if (!landed) {
          // Not visible in the composer: nothing was submitted. Safe to retry unless the paste is unreadable.
          return after.kind === "empty" ? refusal("cto_paste_not_visible", 502) : { status: 502, body: { success: false, reason: "cto_paste_unverified" } };
        }
        if (!(await recipientIntact())) return { status: 502, body: { success: false, reason: "recipient_changed_after_paste" } };

        // 3. Submit, then require agy's own record of THIS prompt.
        if (!(await deps.submit(paneId))) return { status: 502, body: { success: false, reason: "cto_submit_failed" } };
        const proof = await confirmAgyAcceptance({
          sentText: text,
          hookEvents: () => deps.tracker.promptEvents(),
          notBeforeMs: pastedAt,
          recipientIntact,
          timeoutMs: acceptanceTimeoutMs,
          now,
          sleep,
        });
        if (proof.accepted) {
          deps.tracker.clearPending();
          deps.logEvent(CTO_SLOT_ID, "cto_send_accepted", { key, via: proof.via ?? null });
          return { status: 200, body: { success: true, accepted: true, acceptance: proof.reason, idempotency_key: key } };
        }
        deps.tracker.markPending();
        return { status: 502, body: { success: false, reason: proof.reason, idempotency_key: key } };
      }),
    );

    if (run.kind === "executed") return json({ ...run.outcome.body, idempotency_key: key }, run.outcome.status);
    if (run.kind === "rejected") return json({ ...run.body, idempotency_key: key }, run.status);
    // duplicate: custody already holds an outcome for this key; never resend.
    const accepted = run.row.state === "accepted" || run.row.state === "queued";
    return json(
      { success: accepted, duplicate: true, accepted: run.row.state === "accepted", state: run.row.state, reason: run.row.reason, idempotency_key: key },
      accepted ? 200 : 409,
    );
  });
}

// ─── tmux primitives (default deps) ────────────────────────────────────────

const q = (v: string): string => `'${v.replace(/'/g, `'\\''`)}'`;

export async function tmuxCapture(paneId: string): Promise<string> {
  const { stdout } = await execShell(`tmux capture-pane -t ${q(paneId)} -p`, { timeout: 4_000 });
  return stdout.split("\n").map((l) => l.replace(/\s+$/, "")).join("\n");
}

export async function tmuxPasteBuffer(paneId: string, text: string): Promise<boolean> {
  const buf = `cto-${randomBytes(6).toString("hex")}`;
  const file = join(tmpdir(), `${buf}.txt`);
  try {
    await writeFile(file, text, { mode: 0o600 });
    await execShell(`tmux load-buffer -b ${q(buf)} ${q(file)} && tmux paste-buffer -p -b ${q(buf)} -t ${q(paneId)} -d`, { timeout: 5_000 });
    return true;
  } catch {
    return false;
  } finally {
    await unlink(file).catch(() => undefined);
  }
}

export async function tmuxEnter(paneId: string): Promise<boolean> {
  try {
    await execShell(`tmux send-keys -t ${q(paneId)} Enter`, { timeout: 3_000 });
    return true;
  } catch {
    return false;
  }
}

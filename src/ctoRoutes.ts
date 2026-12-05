/**
 * CTO (agy) HTTP surface. Additive: nothing here touches the PM send path, the PM hook chain or
 * any `/slots/:n` route (rule 50). The CTO is addressed only through `/cto/*` and `/hooks/cto`.
 *
 *   POST /hooks/cto        agy lifecycle hooks (PreInvocation / PostInvocation / Stop).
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
import { randomBytes, timingSafeEqual } from "node:crypto";
import { readFile, unlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { Hono } from "hono";

import {
  CTO_MAX_OPEN_TURN_MS, agyComposer, agyComposerHolds, agyIsBusy, confirmAgyAcceptance, hookAcceptsPrompt,
  type AgyHookPromptEvent, type AgyProfile, DEFAULT_AGY_PROFILE,
} from "./agyAdapter.js";
import { CTO_AGENT_COMMAND, CTO_SLOT_ID, type CtoPaneConfig, type CtoPaneResult } from "./ctoPane.js";
import { withSlotSendLock } from "./slotSendLock.js";
import { execShell } from "./asyncCommand.js";
import { StaleComposerWatch, StuckSourceAlerts } from "./ctoStaleComposer.js";
import { sha256Hex, type SendCustodyJournal, parseIdempotencyKey, type SendOutcome } from "./sendCustody.js";

export type CtoHookPayload = {
  hookEventName?: string;
  cwd?: string;
  paneId?: string;
  agentPid?: string;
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
  private prompts: Array<AgyHookPromptEvent & { seq: number }> = [];
  private seq = 0;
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
    this.seq++;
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
    if (event === "PreInvocation") {
      if (prompt !== null && (p.invocationNum === 0 || this.openSinceMs === null)) this.prompts.push({ prompt, atMs: at, seq: this.seq });
      if (this.openSinceMs === null) this.openSinceMs = at;
      if (this.prompts.length > 64) this.prompts.splice(0, this.prompts.length - 64);
    } else if (event === "Stop") {
      if (p.fullyIdle === true || (p.fullyIdle === false && p.terminationReason === "NO_TOOL_CALL")) this.openSinceMs = null;
      this.lastStop = { atMs: at, fullyIdle: p.fullyIdle === true, reason: String(p.terminationReason ?? "") };
    }
  }

  activitySequence(): number { return this.seq; }
  promptEvents(after: number): AgyHookPromptEvent[] { return this.prompts.filter((event) => event.seq > after); }
  openAgeMs(): number | null { return this.openSinceMs === null ? null : this.now() - this.openSinceMs; }
  lastHookAgeMs(): number | null { return this.lastHookMs === null ? null : this.now() - this.lastHookMs; }
  /** The pane was (re)started: any open turn belongs to the dead process. */
  reset(): void {
    this.seq++; this.prompts = []; this.openSinceMs = null; this.lastStop = null; this.pendingSinceMs = null;
    this.lastHookMs = null; this.conversationId = null; this.transcriptPath = null;
  }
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
  paste: (paneId: string, text: string, pid: string) => Promise<boolean>;
  submit: (paneId: string, pid: string) => Promise<boolean>;
  profile?: AgyProfile;
  readHookToken?: (home: string) => Promise<string>;
  logEvent: (slot: number, type: string, payload: Record<string, unknown>) => void;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
  /** Bounded wait for the current turn to end before a zero-effect `cto_busy` refusal. */
  waitIdleMs?: number;
  acceptanceTimeoutMs?: number;
  pasteDwellMs?: number;
  /** Fire-and-forget operator alert (one Slack line). Absent in tests that do not care. */
  alert?: (text: string) => void;
  /** Stale-composer thresholds (tests shrink them; production uses the ctoStaleComposer defaults). */
  staleComposerMs?: number;
  stuckAlertMs?: number;
};

/** A live braille spinner row ("⣷ Running command... 2s"): the agent is mid-turn even if hooks are stale. */
const SPINNER_ROW = /[\u2800-\u28ff]\s+\S/;

const json = (body: unknown, status: number): Response =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const refusal = (reason: string, status: number, detail?: string): SendOutcome => ({
  status,
  body: { success: false, reason, zero_effect: true, safe_to_retry: true, ...(detail ? { detail } : {}) },
});

export function registerCtoRoutes(app: Hono, deps: CtoRouteDeps) {
  const now = deps.now ?? Date.now;
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const profile = deps.profile ?? DEFAULT_AGY_PROFILE;
  const waitIdleMs = deps.waitIdleMs ?? 20_000;
  const acceptanceTimeoutMs = deps.acceptanceTimeoutMs ?? 15_000;
  const dwellMs = deps.pasteDwellMs ?? 400;
  const staleWatch = new StaleComposerWatch(deps.staleComposerMs);
  const stuckAlerts = new StuckSourceAlerts(deps.stuckAlertMs);
  const readHookToken = deps.readHookToken ?? ((home: string) => readFile(join(home, ".mop/hook-token"), "utf8"));
  app.post("/hooks/cto", async (c) => {
    // Observer only: agy must proceed even if MoP or its journal is down.
    const body = (await c.req.json().catch(() => null)) as CtoHookPayload | null;
    const config = deps.config();
    const token = (await readHookToken(config.agyHome).catch(() => "")).trim();
    const expected = Buffer.from(`Bearer ${token}`);
    const provided = Buffer.from(c.req.header("authorization") ?? "");
    if (!token || expected.length !== provided.length || !timingSafeEqual(expected, provided)
      || !body || body.cwd !== config.cwd || body.paneId !== config.paneId
      || !["PreInvocation", "PostInvocation", "Stop"].includes(body.hookEventName ?? "")) return c.json({});
    const pane = await deps.verify();
    if (!pane.ok || pane.snapshot.dead || pane.snapshot.currentCommand !== CTO_AGENT_COMMAND
      || body.paneId !== pane.snapshot.paneId || pane.snapshot.pid !== body.agentPid) return c.json({});
    deps.tracker.record(body);
    const prompt = typeof body.lastUserInput === "string" ? body.lastUserInput : null;
    try {
      deps.logEvent(CTO_SLOT_ID, "cto_hook", {
        hook: body.hookEventName, conversationId: body.conversationId ?? null,
        promptSha: prompt === null ? null : sha256Hex(prompt).slice(0, 16),
        promptChars: prompt === null ? null : prompt.length,
        fullyIdle: body.fullyIdle ?? null, terminationReason: body.terminationReason ?? null,
      });
    } catch (error) { console.error("[cto] hook event log unavailable", error); }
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
      active_turn_state: deps.tracker.openAgeMs() !== null ? "active" : deps.tracker.lastStop?.fullyIdle ? "inactive" : "indeterminate",
      openTurnAgeMs: deps.tracker.openAgeMs(),
      lastHookAgeMs: deps.tracker.lastHookAgeMs(),
      pendingAgeMs: deps.tracker.pendingAgeMs(),
      lastStop: deps.tracker.lastStop,
      conversationId: deps.tracker.conversationId,
    });
  });

  app.get("/cto/send-status", (c) => {
    const key = parseIdempotencyKey(c.req.query("key"));
    if (!key) return c.json({ error: "Missing or invalid 'key'" }, 400);
    const row = deps.journal.lookup(`${CTO_SLOT_ID}:${key}`);
    if (!row) return c.json({ found: false, state: null }, 404);
    const digest = c.req.query("command_digest");
    return c.json({ found: true, state: row.state, reason: row.reason, attempts: row.attempts,
      updated_at: row.updated_at, command_digest_match: !!digest && digest === row.command_digest });
  });

  const send = async (rawKey: string | null | undefined, rawText: unknown): Promise<Response> => {
    const key = parseIdempotencyKey(rawKey);
    if (!key) return json({ success: false, reason: "idempotency_key_required", zero_effect: true, safe_to_retry: false }, 400);
    const text = typeof rawText === "string" ? rawText.replace(/\r\n/g, "\n").trim() : "";
    if (!text) return json({ success: false, reason: "empty_text", zero_effect: true, safe_to_retry: false }, 400);
    // Bracketed paste cannot safely represent embedded terminal controls.
    if (/[\x00-\x08\x0b-\x1f\x7f-\x9f]/.test(text)) {
      return json({ success: false, reason: "unsafe_control_character", zero_effect: true, safe_to_retry: false }, 400);
    }

    const first = await deps.verify();
    if (!first.ok || first.snapshot.dead || first.snapshot.inMode || first.snapshot.currentCommand !== CTO_AGENT_COMMAND) {
      return json({ success: false, reason: first.ok ? "cto_agent_unavailable" : first.reason, zero_effect: true, safe_to_retry: true, idempotency_key: key }, 409);
    }
    const { paneId, pid } = first.snapshot;
    const recipientIntact = async (): Promise<boolean> => {
      const again = await deps.verify();
      return again.ok && !again.snapshot.dead && !again.snapshot.inMode && again.snapshot.currentCommand === CTO_AGENT_COMMAND
        && again.snapshot.paneId === paneId && again.snapshot.pid === pid;
    };

    const run = await deps.journal.run(
      { scope: `${CTO_SLOT_ID}:${key}`, slot: CTO_SLOT_ID, key, digest: sha256Hex(text), commandDigest: sha256Hex(text), destination: `${paneId}:${pid}` },
      () => withSlotSendLock(CTO_SLOT_ID, async (): Promise<SendOutcome> => {
        // 1. Wait (bounded) for the current turn to end, then require an idle, EMPTY composer.
        //    Operator text is never cleared or typed over; but the SAME text left unsubmitted on an idle
        //    pane for 5+ min is submitted once (the operator evidently meant to send it).
        const deadline = now() + waitIdleMs;
        const settleStaleComposer = async (screen: string, composer: ReturnType<typeof agyComposer>): Promise<void> => {
          const idle = !ctoIsBusy(screen, deps.tracker.openAgeMs(), profile) && !SPINNER_ROW.test(screen.split("\n").slice(-12).join("\n"));
          const decision = staleWatch.observe(now(), composer.kind === "text" ? composer.text : null, idle);
          if (decision.action !== "submit" || !(await recipientIntact())) return;
          const submitted = await deps.submit(paneId, pid).catch(() => false);
          deps.logEvent(CTO_SLOT_ID, "cto_stale_composer_submitted", {
            key, textSha: decision.textSha, chars: decision.chars, heldMs: decision.heldMs, submitted,
          });
        };
        let screen = await deps.capture(paneId).catch(() => "");
        let composer = agyComposer(screen, profile);
        await settleStaleComposer(screen, composer);
        while ((ctoIsBusy(screen, deps.tracker.openAgeMs(), profile) || composer.kind === "text") && now() < deadline) {
          await sleep(500);
          screen = await deps.capture(paneId).catch(() => "");
          composer = agyComposer(screen, profile);
          await settleStaleComposer(screen, composer);
        }
        if (ctoIsBusy(screen, deps.tracker.openAgeMs(), profile)) { deps.tracker.markPending(); return refusal("cto_busy", 503); }
        if (composer.kind === "text" || composer.kind === "unknown") {
          const stuckMs = stuckAlerts.refused(key, now());
          if (stuckMs !== null) {
            deps.logEvent(CTO_SLOT_ID, "cto_inject_stuck_alert", { key, stuckMs, composer: composer.kind });
            try {
              deps.alert?.(`CTO inject ${key} has been refused for ${Math.round(stuckMs / 60_000)} min (composer ${composer.kind === "text" ? "holds unsent text" : "unreadable"}). `
                + "Check the CTO pane (agy, 0:0.1); MoP never clears composer text.");
            } catch { /* alerting must never fail the send path */ }
          }
          return composer.kind === "text" ? refusal("cto_composer_not_empty", 409) : refusal("cto_composer_unreadable", 409, composer.reason);
        }
        if (!(await recipientIntact())) return refusal("recipient_changed", 409);

        // 2. Paste as one bracketed paste and prove it landed before submitting.
        if (!(await deps.paste(paneId, text, pid))) return { status: 502, body: { success: false, reason: "cto_paste_outcome_unknown" } };
        await sleep(dwellMs);
        let landed = false;
        for (let elapsed = 0; elapsed <= 2500; elapsed += 250) {
          const after = agyComposer(await deps.capture(paneId).catch(() => ""), profile);
          if (agyComposerHolds(after, text)) { landed = true; break; }
          if (elapsed < 2500) await sleep(250);
        }
        if (!landed) {
          // A write already happened. Even an empty frame does not prove the TUI had no effect.
          return { status: 502, body: { success: false, reason: "cto_paste_unverified" } };
        }
        if (!(await recipientIntact())) return { status: 502, body: { success: false, reason: "recipient_changed_after_paste" } };

        // 3. Submit, then require agy's own record of THIS prompt.
        const hookCursor = deps.tracker.activitySequence();
        if (!(await deps.submit(paneId, pid))) return { status: 502, body: { success: false, reason: "cto_submit_failed" } };
        await sleep(500);
        const remaining = agyComposer(await deps.capture(paneId).catch(() => ""), profile);
        if (agyComposerHolds(remaining, text) && !hookAcceptsPrompt(deps.tracker.promptEvents(hookCursor), text, 0)) {
          if (!(await recipientIntact())) return { status: 502, body: { success: false, reason: "recipient_changed_after_paste" } };
          if (!(await deps.submit(paneId, pid))) return { status: 502, body: { success: false, reason: "cto_submit_failed" } };
        }
        const proof = await confirmAgyAcceptance({
          sentText: text,
          hookEvents: () => deps.tracker.promptEvents(hookCursor),
          notBeforeMs: 0,
          recipientIntact,
          timeoutMs: acceptanceTimeoutMs,
          now,
          sleep,
        });
        if (proof.accepted) {
          deps.tracker.clearPending();
          stuckAlerts.settled(key);
          deps.logEvent(CTO_SLOT_ID, "cto_send_accepted", { key, via: proof.via ?? null });
          return { status: 200, body: { success: true, accepted: true, acceptance: proof.reason, idempotency_key: key } };
        }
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
  };
  app.post("/cto/send", async (c) => {
    const body = (await c.req.json().catch(() => null)) as { text?: unknown } | null;
    return send(c.req.header("idempotency-key"), body?.text);
  });
  return send;
}

// ─── tmux primitives (default deps) ────────────────────────────────────────

const q = (v: string): string => `'${v.replace(/'/g, `'\\''`)}'`;

export async function tmuxCapture(paneId: string): Promise<string> {
  const { stdout } = await execShell(`tmux capture-pane -t ${q(paneId)} -p -J`, { timeout: 4_000 });
  return stdout.split("\n").map((l) => l.replace(/\s+$/, "")).join("\n");
}

/** Recheck the PID and terminal mode inside tmux's mutation, not just before spawning tmux. */
async function tmuxCtoWrite(paneId: string, pid: string, command: string): Promise<boolean> {
  if (!/^%\d+$/.test(paneId) || !/^\d+$/.test(pid)) return false;
  const match = `#{&&:#{==:#{pane_id},${paneId}},#{&&:#{==:#{pane_pid},${pid}},#{&&:#{==:#{pane_dead},0},#{&&:#{==:#{pane_in_mode},0},#{==:#{pane_current_command},agy}}}}}`;
  const { stdout } = await execShell(`tmux if-shell -F -t ${paneId} ${q(match)} ${q(command)} ${q("display-message -p cto_write_fenced")}`, { timeout: 4_000 });
  return !stdout.includes("cto_write_fenced");
}

export async function tmuxPasteBuffer(paneId: string, text: string, pid: string): Promise<boolean> {
  const buf = `cto-${randomBytes(6).toString("hex")}`;
  const file = join(tmpdir(), `${buf}.txt`);
  try {
    await writeFile(file, text, { mode: 0o600 });
    await execShell(`tmux load-buffer -b ${q(buf)} ${q(file)}`, { timeout: 3_000 });
    return await tmuxCtoWrite(paneId, pid, `paste-buffer -pr -b ${buf} -t ${paneId}`);
  } catch {
    return false;
  } finally {
    await execShell(`tmux delete-buffer -b ${q(buf)}`, { timeout: 2_000 }).catch(() => undefined);
    await unlink(file).catch(() => undefined);
  }
}

export async function tmuxEnter(paneId: string, pid: string): Promise<boolean> {
  try {
    return await tmuxCtoWrite(paneId, pid, `send-keys -t ${paneId} Enter`);
  } catch {
    return false;
  }
}

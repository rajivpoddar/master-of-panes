/**
 * PM exit-pending with a saved handoff and stopped subagents (Rajiv, DM
 * D0AMF0XE6TS thread 1793731816.594829, ts 1793752982.460979: "We should
 * implement the pm exit pending the same way. The additional step here will be
 * to stop all subagents after save handoff").
 *
 * A REST PM-only exit-pending request opens ONE `pm_save_handoff` obligation of
 * variant `exit`. The PM saves the SAME two handoff files the clear flow
 * watches (both mtimes later than the request, or an explicit resolve of this
 * request's own row), stops every background agent with TaskStop, and ends the
 * turn. MoP sends /exit at the next PM Stop once the save is detected.
 *
 * Rajiv, DM D0AMF0XE6TS thread 1793754554.496299, ts 1793758450.451269:
 * "remove the acks and the gates. as long all subgents are stopped and resume
 * point is saved, it should work." This supersedes the CTO ACK/fence REVISE
 * (ts 1793754925.429599): there is no subagents-stopped ACK, no work-bound
 * readiness invalidation and no busy-pane refusal. Stopping subagents is a PM
 * duty stated in the obligation text; MoP does not gate on it. A busy pane
 * queues /exit (Claude Code), so later PM work never voids the exit.
 * Kept from the CTO REVISE:
 * - The pinned pre-await Stop authority selects exactly ONE maintenance command
 *   (clear or exit). A latched clear keeps custody (exit yields); an exit that
 *   was consumed keeps custody until its episode ends (clear yields). Losing
 *   intents are kept, never resent or reset.
 * - Obligation custody: an unknown lookup is not absence; an exactly matching
 *   row (open or completed) is adopted; a write happens only on proven absence.
 *
 * Rule 50: nothing here gates, holds or delays PM input or tools. Until ready,
 * PM Stops fall through to normal handling and the exit stays pending.
 */
import type { MoPDatabase } from "./db.js";
import { exitOwnerMatches, exitReplacementReceiptBinds, pmContinuationSettled, PM_STOP_REPLACEMENT_PROBE_BUDGET_MS, type DevExitAttempt } from "./devExitAttempt.js";
import {
  handoffFilesSaved,
  PM_HANDOFF_FILES,
  type HandoffObligationOps,
  type HandoffObligationVariant,
} from "./pmHandoffClear.js";

export const PM_EXIT_HANDOFF_EPISODE_KEY = "pm_exit_handoff_episode";
export const PM_EXIT_HANDOFF_REQUESTED_AT_KEY = "pm_exit_handoff_requested_at";
export const PM_EXIT_HANDOFF_SESSION_KEY = "pm_exit_handoff_session";
export const PM_EXIT_HANDOFF_OBLIGATION_KEY = "pm_exit_handoff_obligation_id";
/** "" | "uncertain": whether this request's obligation write outcome is unknown. */
export const PM_EXIT_HANDOFF_OBLIGATION_STATE_KEY = "pm_exit_handoff_obligation_state";
/** Episode whose single /exit attempt was taken and may have been written. */
export const PM_EXIT_CONSUMED_EPISODE_KEY = "pm_exit_handoff_consumed_episode";

/** PM work events (the latest id is logged as a Stop's pinned work; never a gate). */
const PM_WORK_EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse"] as const;

export const PM_EXIT_HANDOFF_ACTION =
  "PM exit is pending (daily restart). 1) Save the PM handoff: update MEMORY-session-handoff-current.md "
  + "(~/.claude/projects/-Users-rajiv-Downloads-projects-heydonna-app/memory/) and "
  + "data/pm-continuation-note.md. 2) Let running background agents/tasks finish or hand off; never kill them to force /exit. "
  + "3) End the turn. MoP sends /exit at the next PM Stop after the save (a busy pane queues it); "
  + "MoP waits for the zsh prompt, relaunches PM with the configured model and --continue, and injects the saved continuation "
  + "(daily 04:00: dev slots exit at their own next Stop in the same episode). Nothing is blocked meanwhile.";

export const PM_HANDOFF_EXIT_VARIANT: HandoffObligationVariant = {
  title: "Save PM handoff and let background work finish before /exit",
  action: PM_EXIT_HANDOFF_ACTION,
  dedupeGroup: "pm_save_handoff:pm:exit",
  actionFor: (evidence) => evidence.variant === "exit_refused" ? pmExitRefusedAction(evidence) : PM_EXIT_HANDOFF_ACTION,
};

type Db = Pick<MoPDatabase, "getConfig" | "setConfig" | "logEvent" | "getExitStatus" | "getEvents" | "hasPendingClear">;

function parseMs(value: string | null | undefined): number | null {
  if (!value) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

/** Latest PM work event id (monotonic DB ids). */
export function latestPmWork(db: Pick<MoPDatabase, "getEvents">): number {
  return Math.max(0, ...PM_WORK_EVENTS.map((type) => db.getEvents(0, 1, type)[0]?.id ?? 0));
}

/** Latest PM boot (SessionStart) id and its session id. */
export function latestPmBoot(db: Pick<MoPDatabase, "getEvents">): { id: number; sessionId: string } {
  const boot = db.getEvents(0, 1, "SessionStart")[0];
  let sessionId = "";
  try { sessionId = String(JSON.parse(boot?.payload || "{}").session_id ?? ""); } catch { sessionId = ""; }
  return { id: boot?.id ?? 0, sessionId };
}

/** Obligation target per ORIGINAL request; never collides with a clear request row. */
export function exitHandoffRequestKey(requestedAt: string): string {
  return `pm-dhruva:exit:${requestedAt}`;
}

/** The live exit-handoff request, only while it belongs to the current PM-only episode. */
export function currentPmExitHandoff(db: Pick<MoPDatabase, "getConfig" | "getExitStatus">):
  { requestedAt: string; requestedMs: number; episode: string; session: string } | null {
  const status = db.getExitStatus();
  const requestedAt = db.getConfig(PM_EXIT_HANDOFF_REQUESTED_AT_KEY) || "";
  const requestedMs = parseMs(requestedAt);
  const episode = db.getConfig(PM_EXIT_HANDOFF_EPISODE_KEY) || "";
  if (!status.pending || !status.pm_only || requestedMs === null || !episode || episode !== status.episode) return null;
  return { requestedAt, requestedMs, episode, session: db.getConfig(PM_EXIT_HANDOFF_SESSION_KEY) || "" };
}

async function resolveRow(ops: HandoffObligationOps | null, requestedAt: string, knownId: string | null, reason: string): Promise<boolean> {
  if (!ops) return false;
  let id = knownId;
  if (!id) {
    const found = ops.lookup(exitHandoffRequestKey(requestedAt));
    if (found.status !== "found" || !found.open) return false;
    id = found.id;
  }
  return ops.resolveById(id, reason).catch(() => false);
}

const writersInFlight = new Map<string, Promise<string | null>>();

/**
 * Obligation custody for the live request. Adopt an exactly matching row
 * (open OR completed); an unknown lookup never authorizes a write; a keyed
 * write happens only on proven absence with no writer in flight. A failed or
 * lost-ACK write leaves the state uncertain and is reconciled the same way.
 */
export function ensurePmExitHandoffObligation(db: Db, ops: HandoffObligationOps): Promise<string | null> {
  const live = currentPmExitHandoff(db);
  if (!live) return Promise.resolve(null);
  const existing = db.getConfig(PM_EXIT_HANDOFF_OBLIGATION_KEY);
  if (existing) return Promise.resolve(existing);
  const active = writersInFlight.get(live.requestedAt);
  if (active) return active;
  const found = ops.lookup(exitHandoffRequestKey(live.requestedAt));
  if (found.status === "found" && found.requestedAt === live.requestedAt) {
    db.setConfig(PM_EXIT_HANDOFF_OBLIGATION_KEY, found.id);
    db.setConfig(PM_EXIT_HANDOFF_OBLIGATION_STATE_KEY, "");
    db.logEvent(0, "pm_exit_handoff_obligation", null, null, {
      requested_at: live.requestedAt, obligation_id: found.id, via: "adopted", open: found.open,
    });
    return Promise.resolve(found.id);
  }
  if (found.status !== "absent") {
    db.logEvent(0, "pm_exit_handoff_obligation_unknown", null, null, {
      requested_at: live.requestedAt, lookup: found.status,
      reason: "Lookup did not prove absence; no write (custody kept, retried at a later PM Stop)",
    });
    return Promise.resolve(null);
  }
  const writer = (async () => {
    let id: string | null = null;
    let error: string | null = null;
    try {
      id = await ops.upsert(exitHandoffRequestKey(live.requestedAt), {
        producer: "mop-pm-handoff-exit", variant: "exit", pm_stop_actionable: 1,
        requested_at: live.requestedAt, episode: live.episode, session_id: live.session, files: PM_HANDOFF_FILES,
      });
    } catch (err) { error = String(err); }
    const still = currentPmExitHandoff(db);
    if (!still || still.requestedAt !== live.requestedAt) {
      if (id) void resolveRow(ops, live.requestedAt, id, `stale pm_save_handoff exit for ${live.requestedAt}; request superseded`);
      return null;
    }
    if (id) {
      db.setConfig(PM_EXIT_HANDOFF_OBLIGATION_KEY, id);
      db.setConfig(PM_EXIT_HANDOFF_OBLIGATION_STATE_KEY, "");
      db.logEvent(0, "pm_exit_handoff_obligation", null, null, { requested_at: live.requestedAt, obligation_id: id, via: "created" });
    } else {
      db.setConfig(PM_EXIT_HANDOFF_OBLIGATION_STATE_KEY, "uncertain");
      db.logEvent(0, "pm_exit_handoff_obligation_uncertain", null, null, {
        requested_at: live.requestedAt, error: error ?? "missing obligation id",
        reason: "Write outcome unknown; reconciled by request-key lookup, never blindly reissued",
      });
    }
    return id;
  })().finally(() => writersInFlight.delete(live.requestedAt));
  writersInFlight.set(live.requestedAt, writer);
  return writer;
}

/** Resolve the row of a request that a newer exit-pending call replaced or disabled. */
export function resolveSupersededPmExitHandoff(ops: HandoffObligationOps, previous: { requestedAt: string; obligationId: string | null },
  reason: string): Promise<boolean> {
  return resolveRow(ops, previous.requestedAt, previous.obligationId, reason);
}

/** Save evidence for the live request: the clear flow's detection, unchanged. */
function saveEvidence(db: Db, live: { requestedAt: string; requestedMs: number }, ops: HandoffObligationOps | null,
  files: readonly string[] | undefined): "mtime" | "explicit_resolve" | null {
  if (handoffFilesSaved(live.requestedMs, files ?? PM_HANDOFF_FILES)) return "mtime";
  const obligationId = db.getConfig(PM_EXIT_HANDOFF_OBLIGATION_KEY) || "";
  if (obligationId && ops) {
    const row = ops.lookup(exitHandoffRequestKey(live.requestedAt));
    if (row.status === "found" && row.id === obligationId && !row.open && row.requestedAt === live.requestedAt) return "explicit_resolve";
  }
  return null;
}

export type ExitHandoffReadiness =
  | { kind: "not_required" }
  | { kind: "waiting"; saved: false }
  | { kind: "ready"; via: "mtime" | "explicit_resolve"; requestedAt: string };

/**
 * Pure readiness at a PM Stop: ready once this request's resume point is saved
 * (both handoff files after the request, or an explicit resolve of its own row).
 * No ACK and no work/session binding (Rajiv ts 1793758450.451269).
 */
export function pmExitHandoffReadiness(db: Db, options: {
  ops: HandoffObligationOps | null;
  files?: readonly string[];
}): ExitHandoffReadiness {
  const live = currentPmExitHandoff(db);
  if (!live) return { kind: "not_required" };
  const via = saveEvidence(db, live, options.ops, options.files);
  return via ? { kind: "ready", via, requestedAt: live.requestedAt } : { kind: "waiting", saved: false };
}

/**
 * An exit attempt for the current episode was taken and may have been written.
 * A verified PM-only replacement has already taken over: keeping custody then
 * made every later Stop select exit_custody and defer a pending clear (episode
 * cfbba4ba, memory-threshold exit, verified 1 Dec 2026, stuck ~13h). with_devs
 * stays in custody until the dev slots of that episode settle.
 */
export function pmExitInCustody(db: Pick<MoPDatabase, "getConfig" | "getExitStatus">): boolean {
  const status = db.getExitStatus();
  const consumed = db.getConfig(PM_EXIT_CONSUMED_EPISODE_KEY) || "";
  if (!consumed || !status.pending || !status.pm_only || status.episode !== consumed) return false;
  const attempt = status.attempts?.[0];
  if (!status.with_devs && attempt?.phase === "verified" && attempt.episode === status.episode) return false;
  return true;
}

const PM_EXIT_NO_ATTEMPT_MS = 5 * 60_000;

/** Recover only a selected Stop that is proven not to have issued an effect. */
export function pmExitStallReason(db: Pick<MoPDatabase, "getConfig" | "getExitStatus">, now: number): string | null {
  const status = db.getExitStatus();
  if (!status.pending || !status.pm_only || status.with_devs || !status.episode
      || status.continuation_delivery === "delivered") return null;
  // An observed blockage (including the original process still running) does
  // not cancel a queued /exit. Proven dispatch refusals have their own terminal.
  if (status.attempts[0] || pmExitInCustody(db)) return null;
  const [episode, at] = (db.getConfig("pm_exit_selected_stop_no_effect") ?? "").split(":");
  return episode === status.episode && Number(at) > 0 && now - Number(at) >= PM_EXIT_NO_ATTEMPT_MS
    ? "no_pm_attempt_after_stop" : null;
}

/** Result for the installed PM Stop obligation drain, never for UserPromptSubmit or tools. */
export function drainPmExitStop(
  db: Db & Pick<MoPDatabase, "latestSessionId">,
  ops: HandoffObligationOps,
  session: unknown,
  handoffFresh: () => Promise<boolean>,
  files = PM_HANDOFF_FILES,
): { pending: boolean; block_obligation_id: string | null } {
  const result = (pending: boolean, block_obligation_id: string | null = null) => ({ pending, block_obligation_id });
  const status = db.getExitStatus();
  if (!status.pending || !status.pm_only || !status.episode) return result(false);
  if (typeof session !== "string" || !session || db.latestSessionId(0) !== session) return result(true);

  const live = currentPmExitHandoff(db);
  if (live) {
    const row = ops.lookup(exitHandoffRequestKey(live.requestedAt));
    const openId = row.status === "found" && row.open && row.requestedAt === live.requestedAt ? row.id : null;
    const ready = pmExitHandoffReadiness(db, { ops, files }).kind === "ready";
    if (!ready && openId) return result(true, openId);
    if (ready && openId) {
      // Canonical save evidence already permits Stop. Do not make it wait for the helper or writer.
      void handoffFresh().then((fresh) => {
        if (!fresh || currentPmExitHandoff(db)?.episode !== live.episode || !handoffFilesSaved(live.requestedMs, files)) return;
        return ops.resolveById(openId, "HANDOFF_FRESH: both PM handoff files saved after this exit request");
      }).catch(() => false);
    }
  }
  const current = db.getExitStatus();
  return result(current.pending && current.pm_only);
}

/**
 * A PM /exit whose replacement MoP launched but could not bind (attempt `unknown` /
 * replacement_not_owned_by_restart) holds exit custody, so later PM Stops choose
 * exit_custody (request 45610, 2026-11-27). This Stop backstop credits the
 * replacement ONLY with proof-bound custody (CTO REVISE C0ALZJHGE49 thread
 * 1795798240.220189, ts 1795798363.328589: "an UNKNOWN exit must NOT be credited as a
 * verified cycle from a newer matching SessionStart/Stop alone ... reconcile only
 * when the replacement session is bound to the exact exit attempt and its process"):
 * the latest `exit_replacement_bound` receipt, written by the restart that MoP
 * launched after this attempt's Stop, must bind the exact attempt, its launch, the
 * current boot and an owned replacement process different from the original, and
 * this Stop must come from that bound boot session. A newer UNBOUND boot keeps
 * UNKNOWN. Never creates a clear request, never gates input.
 */
type ReconcileDb = Pick<MoPDatabase, "getConfig" | "getExitStatus" | "getExitAttempt" | "getEvents" | "getSlot"
  | "isExitSlotRetained" | "reconcilePmExitReplacement">;

/**
 * Sync prefilter: the exit in custody is UNKNOWN / replacement_not_owned_by_restart, its continuation is SETTLED, no
 * exit confirmation is open, the attempt still owns slot 0 (assignment epoch, pin, retention) and the latest
 * exit_replacement_bound receipt is from a launch after this attempt's Stop and names this Stop's session. Returns the
 * attempt to probe live, or null (custody kept). Never mutates.
 */
export function pmExitReplacementCandidate(db: Omit<ReconcileDb, "reconcilePmExitReplacement">,
  options: { sessionId: string; pendingConfirmation?: (episode: string) => boolean }): DevExitAttempt | null {
  if (!pmExitInCustody(db)) return null;
  const status = db.getExitStatus();
  const attempt = db.getExitAttempt(0);
  if (!status.episode || status.with_devs || !attempt || attempt.episode !== status.episode
      || attempt.phase !== "unknown" || attempt.blockedReason !== "replacement_not_owned_by_restart") return null;
  // CTO REVISE ts 1795800748.304029 item 1: "attempted" is written BEFORE the guarded send, so it stays in custody
  // until authoritative delivery (this episode's delivered receipt) or an existing terminal disposition; "waiting" is
  // still owned by the health resume path.
  if (!pmContinuationSettled(db, status.episode, status.continuation_delivery)) return null;
  if (options.pendingConfirmation?.(status.episode)) return null;
  // Item 2: the relay's ownership checks (assignment epoch, pin, retention) before any credit.
  if (!exitOwnerMatches(db, 0, attempt, () => "").matches) return null;
  let receipt: any = null;
  try { receipt = JSON.parse(db.getEvents(0, 1, "exit_replacement_bound")[0]?.payload ?? "null"); } catch { receipt = null; }
  if (!receipt || !options.sessionId || receipt.bootSession !== options.sessionId) return null;
  // The receipt's launch must follow this attempt's own Stop: an older restart never binds a newer exit.
  if (!(typeof attempt.stopEventId === "number" && Number.isInteger(receipt.launchEventId)
      && receipt.launchEventId > attempt.stopEventId)) return null;
  return attempt;
}

/**
 * Exit custody backstop at a current-session PM Stop. An UNKNOWN PM exit (phase unknown,
 * replacement_not_owned_by_restart) holds exit custody, so later PM Stops choose exit_custody (request 45610,
 * 2026-11-27). Credit only with proof-bound custody (CTO REVISE C0ALZJHGE49 thread 1795798240.220189,
 * ts 1795798363.328589) AND live authority (REVISE 2, ts 1795800748.304029): `liveProcess` is the relay's
 * currentExitReplacementProcess for this attempt (same pane, a different live foreground Claude, the attempt still owns
 * slot 0, the latest receipt binds that LIVE process). The receipt's own replacementProcess is never the expected value.
 * The continuation must be settled. A newer UNBOUND boot keeps UNKNOWN. Never creates a clear request, never gates input.
 */
export function reconcilePmExitReplacementAtStop(
  db: ReconcileDb,
  options: { sessionId: string; pendingConfirmation?: (episode: string) => boolean; liveProcess: string | null },
): boolean {
  const attempt = pmExitReplacementCandidate(db, options);
  const process = options.liveProcess ?? "";
  if (!attempt || !process || process === attempt.originalProcess) return false;
  const receiptEvent = db.getEvents(0, 1, "exit_replacement_bound")[0];
  let receipt: any = null;
  try { receipt = JSON.parse(receiptEvent?.payload ?? "null"); } catch { receipt = null; }
  const boot = db.getEvents(0, 1, "SessionStart")[0];
  if (!receiptEvent || !exitReplacementReceiptBinds(receipt, boot, attempt, process)) return false;
  return db.reconcilePmExitReplacement(attempt.episode,
    "Current-session PM Stop from the live, receipt-bound, still-owning replacement of this exact /exit attempt",
    { receipt_event_id: receiptEvent.id, boot_event_id: boot!.id, launch_event_id: receipt.launchEventId,
      attempt_stop_event_id: attempt.stopEventId, session_id: options.sessionId, replacement_process: process,
      attempt_submitted_at: attempt.submittedAt, assignment_epoch: attempt.assignmentEpoch });
}

export type PmStopMaintenance = "exit" | "exit_custody" | "clear";

/**
 * The PM Stop selection with the exit custody backstop (server.ts selectStop). Normal Stops stay synchronous; only a
 * sync-prefiltered candidate pays the live probe, under ONE deadline computed here and passed through the whole probe
 * (pane identity, git, fallback scan, process read; CTO REVISE 3, C0ALZJHGE49 thread 1795798240.220189,
 * ts 1795801872.756899). At the deadline, or on any failure, the probe yields null: custody is unchanged and the
 * selection (and so the original Stop) continues. Never gates PM input or tools.
 */
export function selectPmStopWithReplacementProbe(db: ReconcileDb, options: {
  sessionId: string;
  pendingConfirmation: (episode: string) => boolean;
  select: () => PmStopMaintenance;
  probe: (attempt: DevExitAttempt, deadline: number) => Promise<string | null>;
  budgetMs?: number;
}): PmStopMaintenance | Promise<PmStopMaintenance> {
  const { sessionId, pendingConfirmation } = options;
  const candidate = pmExitReplacementCandidate(db, { sessionId, pendingConfirmation });
  if (!candidate) return options.select();
  const deadline = Date.now() + (options.budgetMs ?? PM_STOP_REPLACEMENT_PROBE_BUDGET_MS);
  let probe: Promise<string | null>;
  try { probe = options.probe(candidate, deadline); } catch { probe = Promise.resolve(null); }
  return probe.catch(() => null).then((liveProcess) => {
    try { reconcilePmExitReplacementAtStop(db, { sessionId, pendingConfirmation, liveProcess }); } catch { /* custody kept */ }
    return options.select();
  });
}

/**
 * ONE maintenance command per pinned PM Stop. A latched clear keeps custody;
 * otherwise a ready (or legacy unconditioned) PM-only exit wins; an exit in
 * custody holds the clear. Pure: selects, never mutates.
 */
export function selectPmStopMaintenance(db: Db, options: {
  ops: HandoffObligationOps | null;
  files?: readonly string[];
}): PmStopMaintenance {
  if (pmExitInCustody(db)) return "exit_custody";
  if (db.hasPendingClear(0)) return "clear";
  const status = db.getExitStatus();
  if (!status.pending || !status.pm_only || status.cycled[0]
      || ["dispatching", "delivered", "unknown", "verified"].includes(status.attempts?.[0]?.phase ?? "")) return "clear";
  const handoffRequired = !!db.getConfig(PM_EXIT_HANDOFF_EPISODE_KEY);
  if (!handoffRequired) return "exit"; // legacy direct arming: unconditioned single-Stop exit
  const readiness = pmExitHandoffReadiness(db, { ops: options.ops, files: options.files });
  return readiness.kind === "ready" ? "exit" : "clear";
}

/** Consume the request when its single /exit attempt is taken; custody is kept until the episode ends. */
export function consumePmExitHandoff(db: Db, ops: HandoffObligationOps | null, requestedAt: string, via: string): void {
  const id = db.getConfig(PM_EXIT_HANDOFF_OBLIGATION_KEY) || null;
  const episode = db.getConfig(PM_EXIT_HANDOFF_EPISODE_KEY) || "";
  for (const key of [PM_EXIT_HANDOFF_EPISODE_KEY, PM_EXIT_HANDOFF_REQUESTED_AT_KEY, PM_EXIT_HANDOFF_SESSION_KEY,
    PM_EXIT_HANDOFF_OBLIGATION_KEY, PM_EXIT_HANDOFF_OBLIGATION_STATE_KEY]) db.setConfig(key, "");
  db.setConfig(PM_EXIT_CONSUMED_EPISODE_KEY, episode);
  void resolveRow(ops, requestedAt, id, `PM handoff saved (${via}); MoP sends /exit at this Stop`);
  db.logEvent(0, "pm_exit_handoff_ready", "Stop", null, {
    requested_at: requestedAt, via, obligation_id: id, episode,
    reason: "Handoff saved; consuming the single PM /exit attempt",
  });
}

/** Durable terminal of a PM-only exit episode whose single /exit was refused before any effect. */
export const PM_EXIT_TERMINAL_KEY = "pm_exit_terminal";

export type PmExitTerminal = {
  episode: string; outcome: "refused_pre_effect"; reason: string; continuation_prompt: string | null; with_devs: boolean;
  at: string; pinned_work: number; session_id: string; obligation_id: string | null;
};

export function readPmExitTerminal(db: Pick<MoPDatabase, "getConfig">): PmExitTerminal | null {
  try {
    const t = JSON.parse(db.getConfig(PM_EXIT_TERMINAL_KEY) || "null");
    return t && typeof t.episode === "string" && t.outcome === "refused_pre_effect" ? t as PmExitTerminal : null;
  } catch { return null; }
}

export function pmExitRecoveryCommand(episode: string, withDevs = false): string {
  return "curl -s -X POST http://127.0.0.1:3100/exit-pending -H 'Content-Type: application/json' "
    + `-d '${JSON.stringify({ enabled: true, pm_only: true, with_devs: withDevs, recover_episode: episode })}'`;
}

function pmExitRefusedAction(evidence: Record<string, unknown>): string {
  const episode = typeof evidence.episode === "string" ? evidence.episode : "";
  const reason = typeof evidence.reason === "string" ? evidence.reason : "refused_pre_effect";
  return `PM /exit was REFUSED before any effect (${reason}); the PM did not restart. The saved continuation is kept `
    + "(GET /exit-status exit_terminal). Nothing is resent automatically. To restart, re-arm this same episode "
    + `(a fresh handoff save is required), or arm a new PM-only exit: ${pmExitRecoveryCommand(episode, evidence.with_devs === true)}`;
}

/**
 * CTO REVISE (thread 1793754459.969419, ts 1793756803.183959): a refused
 * (proven zero-effect) /exit ends its episode in an explicit durable terminal
 * instead of leaving it pending/cycled/waiting for a boot that never comes.
 * The continuation and the no-effect evidence are kept, the cycled record is
 * not erased, nothing is resent, and ONE actionable obligation names the
 * same-owner recovery edge (POST /exit-pending with recover_episode).
 */
export function recordPmExitRefusedTerminal(db: Db, ops: HandoffObligationOps | null, options: {
  episode: string | null; reason: string; pinnedWork: number; sessionId: string; nowMs: number;
}): boolean {
  releasePmExitCustodyZeroEffect(db, options.episode, options.reason);
  const status = db.getExitStatus();
  if (!options.episode || status.episode !== options.episode || !status.pending || !status.pm_only) return false;
  const terminal: PmExitTerminal = {
    episode: options.episode, outcome: "refused_pre_effect", reason: options.reason,
    continuation_prompt: status.continuation_prompt, with_devs: status.with_devs, at: new Date(options.nowMs).toISOString(),
    pinned_work: options.pinnedWork, session_id: options.sessionId, obligation_id: null,
  };
  db.setConfig(PM_EXIT_TERMINAL_KEY, JSON.stringify(terminal));
  db.setConfig("exit_pending_continuation_delivery", "exit_refused");
  db.setConfig("exit_pending", "false"); // episode ends; continuation prompt and cycled record are kept
  db.logEvent(0, "pm_exit_refused_terminal", "Stop", null, {
    ...terminal, recovery: pmExitRecoveryCommand(options.episode, terminal.with_devs),
    reason_text: "PM /exit refused before effect; episode ended, continuation kept, no automatic resend",
  });
  if (ops) {
    void ops.upsert(`pm-dhruva:exit-refused:${options.episode}`, {
      producer: "mop-pm-handoff-exit", variant: "exit_refused", pm_stop_actionable: 1,
      requested_at: terminal.at, episode: options.episode, reason: options.reason, with_devs: terminal.with_devs,
    }).then((id) => {
      const current = readPmExitTerminal(db);
      if (id && current && current.episode === options.episode) {
        db.setConfig(PM_EXIT_TERMINAL_KEY, JSON.stringify({ ...current, obligation_id: id }));
      }
    }).catch(() => undefined);
  }
  return true;
}

/** Resolve the refused-terminal obligation once its episode is recovered (or superseded). */
export async function resolvePmExitTerminalRow(ops: HandoffObligationOps, terminal: PmExitTerminal, reason: string): Promise<boolean> {
  let id = terminal.obligation_id;
  if (!id) {
    const found = ops.lookup(`pm-dhruva:exit-refused:${terminal.episode}`);
    if (found.status !== "found" || !found.open) return false;
    id = found.id;
  }
  return ops.resolveById(id, reason).catch(() => false);
}

/** A /exit write refused before any effect releases custody (proven zero effect); never resent. */
export function releasePmExitCustodyZeroEffect(db: Db, episode: string | null, reason: string): void {
  if (!episode || db.getConfig(PM_EXIT_CONSUMED_EPISODE_KEY) !== episode) return;
  db.setConfig(PM_EXIT_CONSUMED_EPISODE_KEY, "");
  db.logEvent(0, "pm_exit_custody_released_zero_effect", "Stop", null, { episode, reason });
}

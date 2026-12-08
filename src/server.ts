/**
 * MoP HTTP Server — Receives Claude Code HTTP hook POSTs
 *
 * Each slot is configured to POST hooks to:
 *   http://localhost:3100/hooks/slot/:slotNum
 *
 * The server:
 * 1. Validates the payload
 * 2. Logs to SQLite
 * 3. Processes events (detects idle, plan-ready, etc.)
 * 4. Relays to PM pane via tmux
 * 5. Returns a HookResponse that Claude Code acts on
 */

import { resolveAcceptedPmSelfClear } from "./pmSelfClearObligation.js";
import { resolveBindHost } from "./bindHost.js";
import { pendingPMMaintenance, registerPMSoftBoundary, type PMStopAuthority, type PMStopAuthorityPins } from "./pmSoftBoundary.js";
import { evaluatePmRssArm, PM_RSS_ARM_CONDITION, type PmRssArmProbes } from "./pmRssArm.js";
import {
  PM_HANDOFF_REQUESTED_AT_KEY,
  PM_HANDOFF_SESSION_KEY,
  armPmClearAfterSavedHandoff,
  pmOpsHandoffObligationOps,
  requestPmHandoffClear,
} from "./pmHandoffClear.js";
import {
  drainPmExitStop,
  ensurePmExitHandoffObligation,
  PM_EXIT_HANDOFF_OBLIGATION_KEY,
  PM_EXIT_HANDOFF_REQUESTED_AT_KEY,
  PM_HANDOFF_EXIT_VARIANT,
  readPmExitTerminal,
  resolvePmExitTerminalRow,
  resolveSupersededPmExitHandoff,
  selectPmStopMaintenance,
  selectPmStopWithReplacementProbe,
} from "./pmHandoffExit.js";
import type { PmExitStopPin } from "./hooks.js";
import { appendFile, mkdir, readFile, unlink, writeFile } from "node:fs/promises";
import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { lstatSync } from "node:fs";
import { homedir } from "node:os";
import { basename, join, resolve } from "node:path";
import { monitorEventLoopDelay } from "node:perf_hooks";
import { Hono } from "hono";
import { serve } from "@hono/node-server";
import { z } from "zod";
import { MoPDatabase } from "./db.js";
import { evaluateLaneEvents, readLaneEvents } from "./laneEvents.js";
import { acceptHourlyBatch, handoffHourlyReceipt, tickHourlyReminders } from "./hourlyReceiptReminder.js";
import { assignmentIdentityPatchFields, registerAssignmentRoute } from "./assignmentRoute.js";
import {
  evaluateRespawnTurnPersistence,
  respawnTurnPersistenceRemedy,
} from "./respawnTurnGuard.js";
import {
  createRespawnWhenIdleTicker,
  registerRespawnWhenIdleRoutes,
  RESPAWN_WHEN_IDLE_TICK_MS,
  deliverRespawnExit,
  respawnSessionAt,
  respawnWorkToken,
  type RespawnWhenIdleRequest,
} from "./respawnWhenIdle.js";
import { createGhIssueOwnershipProjection, configuredProjectionRepository } from "./issueProjection.js";
import { registerFamily2Routes } from "./family2Routes.js";
import { registerAssignmentEffectRoutes } from "./assignmentEffectRoutes.js";
import { isGatedDevSlot, TmuxRelay } from "./relay.js";
import { HookProcessor } from "./hooks.js";
import { LogManager } from "./logs.js";
import { StuckDetector } from "./stuck.js";
import { OpsAuditScheduler } from "./opsAudit.js";
import { PM_OPS_HOURLY_REPORT_DEPS, PMCadenceScheduler } from "./pmCadence.js";
import { P0EscalationWatcher } from "./p0EscalationWatch.js";
import {
  ALERT_REMINDER_DEFAULT_CHANNEL,
  AlertReminderScheduler,
  lookupObligationState,
  registerAlertReminderRoutes,
  SlackAlertsPoster,
} from "./alertReminders.js";
import { ProcessHealthChecker, RESTART_COMMANDS, SHELL_COMMANDS, SLOT_AGENT_COMMANDS, pmLaunchPlan, PM_LAUNCHER_CONFIG_KEY, PM_MODEL_CONFIG_KEY,
  pmFreshLaunchCommand, pmConfiguredModel, pmConfiguredLauncher } from "./health.js";
import { execShell, execShellOk, sleep } from "./asyncCommand.js";
import { isClaudePaneCommand } from "./claudePane.js";
import {
  clearOwnedRefusedPasteComposer,
  composerText,
  INJECT_ENTER_DELAY_MS,
  resolveAssignmentInjectEnterDelayMs,
  submitWithComposerCheck,
  waitForEmptyComposer,
  type SubmitCheckResult,
  type RefusedPasteCleanupResult,
  composerIsOnlyPastePlaceholders,
  clearComposerText,
  shouldUseBracketedPaste,
  parseBoundPaneObservation,
} from "./composer.js";
import { YSK_SEEN_CONFIG_KEY, driveYskNotice, parseYskCapture, yskActivityRefusal, yskNoticeCustodyScope, type YskPin } from "./yskNotice.js";
import { withSlotSendLock } from "./slotSendLock.js";
import { composerClearFence, makeComposerClearKeyWriter } from "./clearComposerFence.js";
import { DEFAULT_CONFIG } from "./types.js";
import {
  NativeSlotReleaseCoordinator,
  type CheckoutReadOnlyObservation,
} from "./slotRelease.js";
import { Family2ReleaseEffectAdapter } from "./family2ReleaseEffect.js";
import {
  registerWedgeInterruptRoute,
  WEDGED_BUSY_REMEDIATION,
  idlePromptStaleTurnRemediation,
  WEDGE_INTERRUPT_KEY,
} from "./wedgeInterruptRoute.js";
import type { HookPayload, MoPConfig } from "./types.js";
import { DEFAULT_DEV_SLOT_COUNT, devSlots, isValidDevSlot, isValidRuntimeSlot, isDecommissionedSlot, PM_SLOT } from "./slotConfig.js";
import { runtimeIdentity } from "./slotConfig.js";
import { paneAddress, paneAddress as resolvePaneAddress, verifyPaneIdentity } from "./paneIdentity.js";
import {
  clearSlotForAssignmentWithReadyWait,
  latestSessionStartEventId,
  waitForSessionStartClearOnDb,
} from "./sessionStartClearWait.js";
import { paneInputModeRefusalReason, type PaneInputModeRefusalReason } from "./paneInputMode.js";
import { recordPmClearFailureProof, isPmClearUndelivered, makePmClearWriteFence, requestPmClearOnce, retryDeferredPmClearOnStop, touchPmClearRequestedMarker, type PMClearSendResult } from "./pmClearLatch.js";
import {
  interruptLiveTurnBeforeClear,
  pinDrift,
  pinFrom,
  type InterruptBeforeClearResult,
  type OperationPin,
  type PaneObservation,
  type SlotRowLike,
} from "./interruptBeforeClear.js";
import { pinnedComposerCleanup, pinnedGuardedSend, type OperationFence } from "./pinnedWriters.js";
import { ASSIGNMENT_INLINE_TASK_MAX_BYTES, buildAssignmentTaskPacket } from "./assignmentTaskPacket.js";
import { SendCustodyJournal } from "./sendCustody.js";
import { registerSendCustody, currentSendGuard, type PmPin } from "./sendCustodyRoutes.js";
import { AcceptanceLedger } from "./pmAcceptance.js";
import { CtoTurnTracker, registerCtoRoutes, tmuxCapture, tmuxEnter, tmuxPasteBuffer } from "./ctoRoutes.js";
import { CTO_SLACK_USER_ID, loadCtoPaneConfig, verifyCtoPane } from "./ctoPane.js";
import { agyProfileFromEnv } from "./agyAdapter.js";
import { dispatchCtoSlackRoute } from "./ctoSlackRoute.js";

// ─── Config ──────────────────────────────────────────────

const config: MoPConfig = {
  ...DEFAULT_CONFIG,
  httpPort: parseInt(process.env.MOP_PORT ?? "3100", 10),
  dbPath: process.env.MOP_DB_PATH ?? DEFAULT_CONFIG.dbPath,
  // Production is intentionally fixed at eight numbered dev slots. Migration
  // fixtures may still open older four-slot databases; no runtime env knob can
  // make health, hooks, or routes disagree with this bound.
  slotCount: DEFAULT_DEV_SLOT_COUNT,
  legacyRepositoryId:
    process.env.MOP_LEGACY_REPOSITORY_ID
    ?? DEFAULT_CONFIG.legacyRepositoryId,
};

// ─── Initialize ──────────────────────────────────────────

const db = new MoPDatabase(config);
const relay = new TmuxRelay(config, { pmIdleHandoff: async () => {
  const request = pmSoftBoundary.status().request;
  if (!request || !pmSoftBoundary.isDailyRestartReady()) return;
  await pmSoftBoundary.withMaintenanceWriter(async () => {
    try {
      const day = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
      const checkpoint = join(homedir(), ".claude/state", `daily-pm-restart-${day}.json`);
      try {
        const saved = JSON.parse(await readFile(checkpoint, "utf8"));
        if (saved.handoff_status !== "pending" || saved.launch_intent) return;
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code === "ENOENT") return;
        throw error;
      }
      if (!pmSoftBoundary.isDailyRestartReady()) return;
      // MoP's child, outside the target Claude tree. No detached PM descendant,
      // timer, new service or polling worker owns this continuation.
      await new Promise<void>((done, reject) => execFile("/bin/bash",
        [join(homedir(), ".claude/scripts/pm/daily-pm-restart.sh"), "--complete-on-idle"],
        { timeout: 330_000, env: { ...process.env, MOP_DB_PATH: resolve(config.dbPath),
          MOP_PM_SOFT_BOUNDARY_REQUEST: pmSoftBoundary.status().request ?? "" } },
        (error) => error ? reject(error) : done()));
    } finally {
      // A refusal, helper timeout, or lost respawn acknowledgement must not
      // retain input admission after all nested writers have returned.
      pmSoftBoundary.failMaintenance(request);
    }
  });
} });
// Wire DB into relay so injectToPM can queue when PM is busy.
// Rajiv directive 2026-05-06 11:18 IST.
relay.setDatabase(db);
const processor = new HookProcessor(db, relay);

function readOnlyGit(checkoutPath: string, args: string[]): Promise<string> {
  return new Promise((resolvePromise, rejectPromise) => {
    execFile("git", ["-C", checkoutPath, ...args], { timeout: 30_000, maxBuffer: 1024 * 1024 }, (error, stdout, stderr) => {
      if (error) {
        rejectPromise(new Error(stderr.trim() || error.message));
        return;
      }
      resolvePromise(stdout);
    });
  });
}

async function observeCheckout(checkoutPath: string): Promise<CheckoutReadOnlyObservation> {
  const resolved = resolve(checkoutPath);
  try {
    const stat = lstatSync(resolved);
    if (stat.isSymbolicLink() || !stat.isDirectory()) {
      return { checkout_path: resolved, clean: false, unpushed_commits: [], error: "checkout is not a regular directory" };
    }
    const status = await readOnlyGit(resolved, ["status", "--porcelain", "--untracked-files=all"]);
    const unpushed = (await readOnlyGit(resolved, ["rev-list", "@{upstream}..HEAD"]))
      .split("\n")
      .map((value) => value.trim())
      .filter(Boolean);
    const branch = (await readOnlyGit(resolved, ["branch", "--show-current"])).trim() || null;
    const head = (await readOnlyGit(resolved, ["rev-parse", "HEAD"])).trim().toLowerCase() || null;
    return {
      checkout_path: resolved,
      clean: status.trim() === "" && unpushed.length === 0,
      unpushed_commits: unpushed,
      branch,
      head,
    };
  } catch (error) {
    return {
      checkout_path: resolved,
      clean: false,
      unpushed_commits: [],
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

const issueProjection = createGhIssueOwnershipProjection({
  priorStatus: {
    get: (issue) => db.getIssuePriorStatus(issue),
    set: (issue, status) => db.setIssuePriorStatus(issue, status),
  },
});
const nativeSlotRelease = new NativeSlotReleaseCoordinator({
  db,
  issueProjection,
  resolveOwningCheckout: (slot) => relay.getSlotCheckoutPath(slot),
  // Simple-release path only: best-effort Ctrl-C through the same relay
  // seam the wedge-interrupt route uses. Audited, never refusing.
  interruptTurn: async (slot) => {
    try {
      const sent = await relay.sendToSlotAsync(slot, WEDGE_INTERRUPT_KEY, true, true);
      if (!sent) return { ok: false, reason: "interrupt_send_failed" };
      const residue = await clearComposerResidueAfterReleaseInterrupt(slot);
      return { ok: true, reason: `interrupt_sent;composer_${residue}` };
    } catch (error) {
      return {
        ok: false,
        reason: `interrupt_threw:${error instanceof Error ? error.message.split("\n")[0].slice(0, 160) : String(error).slice(0, 160)}`,
      };
    }
  },
  observeCheckout,
});
const family2ReleaseEffectAdapter = new Family2ReleaseEffectAdapter();

// MoP events are a bounded operational ring, not an audit archive. Prune once
// after startup and then every six hours so recent-event endpoints stay cheap.
const eventRetentionMaxRows = parseInt(process.env.MOP_EVENT_RETENTION_MAX_ROWS ?? "200000", 10);
const eventRetentionDays = parseInt(process.env.MOP_EVENT_RETENTION_DAYS ?? "14", 10);
const pruneEvents = (): void => {
  const started = performance.now();
  console.log("[mop] event retention starting");
  db.pruneSendCustody(Date.now() - 14 * 24 * 60 * 60 * 1000);
  const removed = db.pruneEvents(eventRetentionMaxRows, eventRetentionDays);
  if (removed > 0) {
    console.log(`[mop] pruned ${removed} old events; retention rows=${eventRetentionMaxRows} days=${eventRetentionDays}`);
  }
  console.log(`[mop] event retention complete elapsed_ms=${Math.round(performance.now() - started)}`);
};
pruneEvents();
const eventRetentionTimer = setInterval(pruneEvents, 6 * 60 * 60 * 1000);

// ─── Pane Logging (Phase 2) ─────────────────────────────
const logManager = new LogManager();
await logManager.enableLogging(config.slotCount);
relay.setLogManager(logManager);

// ─── Stuck Detection (Phase 3) ──────────────────────────
const stuckDetector = new StuckDetector(db, logManager, relay);
// Wire stuckDetector into HookProcessor so SessionStart:compact can clear
// the per-slot lastMatchLine tracker (Bug A defense — see stuck.ts).
processor.setStuckDetector(stuckDetector);
stuckDetector.start();

// ─── Process Health (Phase 4) ───────────────────────────
export const ctoTurnTracker = new CtoTurnTracker();
const healthChecker = new ProcessHealthChecker(db, relay, ctoTurnTracker);
healthChecker.start();
// PM-only /exit -> zsh prompt -> fresh configured-model launcher -> one continuation.
processor.pmExitRestartHandler = (episode, delivery) => healthChecker.onPmExitDispatched(episode, delivery);

// ─── Ops Audit Scheduler (hourly PM-pane exceptions review) ──
// Owns cadence (1h), in-process lock, PM busy queueing (via TmuxRelay).
// Delegates business logic to ~/.claude/scripts/hourly-ops-review-bg.sh.
// Rajiv CTO directive 2026-05-26 thread C0ALZJHGE49/1779790681.847219.
let laneTickRunning = false;
const laneTick = async (): Promise<void> => {
  if (laneTickRunning) return;
  laneTickRunning = true;
  try { await evaluateLaneEvents(db, configuredProjectionRepository()); }
  catch (error) { console.error(`[lane-events] ${String(error)}`); }
  finally { laneTickRunning = false; }
};
void laneTick();
setInterval(() => { void laneTick(); }, 60_000).unref();

const opsAuditScheduler = new OpsAuditScheduler(db, relay);
opsAuditScheduler.start();

// ─── PM Cadence Scheduler (3h heartbeat + daily morning brief) ──
// MoP owns these recurring PM injections so ops cadence state is observable and
// persisted in one control plane. launchd remains only the MoP watchdog.
const pmCadenceScheduler = new PMCadenceScheduler(db, relay, PM_OPS_HOURLY_REPORT_DEPS);
pmCadenceScheduler.start();

// ─── P0 Escalation Watcher ──────────────────────────────────
// Reads PM-owned p0_escalation obligations and wakes PM with a normal prompt
// that tells PM to invoke Skill(alert-processing). It never injects slash
// commands and never clears PM obligations.
const p0EscalationWatcher = new P0EscalationWatcher(db, relay);
p0EscalationWatcher.start();

// ─── Recurring Alerts Reminders ─────────────────────────────
// Durable `alert_reminders` rows posted into Slack threads as the HeyDonna Alerts
// bot. Never gates or holds PM input or tools and never touches the hooks (rule 50). The one
// PM line it sends is a fire-and-forget pre-expiry warning through the existing PM delivery
// path (submitToPM), once per until_at, that fails open. See src/alertReminders.ts.
const alertReminderStore = db.alertReminderStore();
const alertReminderScheduler = new AlertReminderScheduler({
  store: alertReminderStore,
  poster: new SlackAlertsPoster(),
  submitToPM: (message, eventType) => relay.submitToPM(message, eventType),
  obligationState: (id) => lookupObligationState(id),
  logEvent: (type, payload) => {
    try {
      db.logEvent(0, type, null, null, payload);
    } catch {
      /* event ring is best-effort; the reminder row already records the outcome */
    }
  },
});
alertReminderScheduler.start();
let hourlyReminderTickRunning = false;
const hourlyReminderTick = async (): Promise<void> => {
  if (hourlyReminderTickRunning) return;
  hourlyReminderTickRunning = true;
  try {
    // The Alerts post is the sole processing trigger; retain the independent CTO reminder.
    await tickHourlyReminders(db);
  }
  catch (error) { console.error(`[hourly-reminder] ${String(error)}`); }
  finally { hourlyReminderTickRunning = false; }
};
void hourlyReminderTick();
setInterval(() => { void hourlyReminderTick(); }, 30_000).unref();

// You-should-know notices on the PM pane. Keystrokes only while the note is
// visible and the prompt is empty (one verified-quote append excepted).
// Never gates PM input; skips the tick if a drive is already waiting.
// Rajiv DM D0AMF0XE6TS thread 1794143890.463219.
let yskLegacyImported = false;
let yskLegacyUnreadable = false;
const importLegacyYskSeen = (): void => {
  if (yskLegacyImported) return;
  yskLegacyImported = true;
  try {
    const raw = db.getConfig(YSK_SEEN_CONFIG_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed) || parsed.some((item) => typeof item !== "string")) {
      yskLegacyUnreadable = true;
      return;
    }
    for (const hash of parsed) {
      if (!hash) continue;
      const decision = db.beginSendCustody({
        scope: yskNoticeCustodyScope(hash),
        slot: PM_SLOT,
        key: hash,
        digest: hash,
        commandDigest: hash,
        destination: "legacy-config",
      }, Date.now());
      if (decision.kind === "execute") {
        db.finishSendCustody(yskNoticeCustodyScope(hash), "ambiguous", "legacy_seen", Date.now());
      }
    }
  } catch {
    yskLegacyUnreadable = true;
  }
};
const readPmNoticePin = async (): Promise<{ ok: true; pin: YskPin } | { ok: false; reason: string }> => {
  try {
    const shown = await execShell(
      `tmux display-message -t ${shellEscape(config.pmPaneAddress)} -p '#{pane_id}|#{pane_pid}|#{pane_current_command}|#{pane_in_mode}'`,
      { timeout: 3_000 },
    );
    const [id, pid, cmd, mode] = shown.stdout.trim().split("|");
    if (!(await isClaudePaneCommand(cmd ?? "", async () => pid ?? "", execShell))) return { ok: false, reason: "pane_not_claude" };
    if (paneInputModeRefusalReason(mode)) return { ok: false, reason: "pane_mode_refused" };
    if (!/^%\d+$/.test(id ?? "")) return { ok: false, reason: "pane_id_unreadable" };
    if (!/^\d+$/.test(pid ?? "")) return { ok: false, reason: "process_unreadable" };
    const sessionId = currentPmSessionId();
    if (!sessionId) return { ok: false, reason: "session_unreadable" };
    const activity = await relay.getPaneActivityState(id);
    const activityRefusal = yskActivityRefusal(activity);
    if (activityRefusal) return { ok: false, reason: activityRefusal };
    return { ok: true, pin: { paneId: id, processId: pid, sessionId, activity } };
  } catch {
    return { ok: false, reason: "pane_unreadable" };
  }
};
let yskInFlight = false;
const yskNoticeTick = (): void => {
  if (yskInFlight) return;
  yskInFlight = true;
  void (async () => {
    try {
      // Peek without the send lock. The common case (no notice) must not delay
      // PM input. The lock is taken only when a top-level notice is visible,
      // and the drive re-checks the pane inside that lock. A stuck
      // exit_pending latch must not disable this: keystrokes still require a
      // readable claude pane (idle or mid-turn) and an empty composer. A
      // running turn queues the note; it does not defer it.
      const peek = parseYskCapture(await capturePaneSnapshot(config.pmPaneAddress, true));
      if (peek.kind !== "top" && peek.kind !== "submenu") {
        const reason = peek.kind === "uncertain" ? peek.reason
          : peek.kind === "draft" ? "draft_present"
          : peek.kind === "unreadable" ? "composer_unreadable"
          : "no_notice";
        console.log(`[ysk-notice] outcome=noop reason=${reason} keys=0 enter=0`);
        return;
      }
      importLegacyYskSeen();
      if (yskLegacyUnreadable) {
        console.log("[ysk-notice] outcome=noop reason=custody_unreadable keys=0 enter=0");
        return;
      }
      await withSlotSendLock(PM_SLOT, () => driveYskNotice({
        capture: (pin) => capturePaneSnapshot(shellEscape(pin.paneId), true),
        observeComposer: async (pin) => {
          const pane = shellEscape(pin.paneId);
          try {
            // One shell call. Width reads bracket the capture; a mismatch is a
            // resize and the text is not used.
            const result = await execShell(
              `f=$(mktemp) && w1=$(tmux display-message -p -t ${pane} '#{pane_width}') && tmux capture-pane -J -p -t ${pane} > "$f" && w2=$(tmux display-message -p -t ${pane} '#{pane_width}') && printf '%s\\n%s\\n' "$w1" "$w2" && cat "$f" && rm -f "$f"`,
              { timeout: 5_000 },
            );
            return parseBoundPaneObservation(result.stdout);
          } catch {
            return null;
          }
        },
        authority: (pin) => noticeSessionFence(pin),
        sendLiteral: async (text, pin) => {
          // Same fence as relay.ts writePMClearFencedNow: after every await,
          // immediately before the write. A SessionStart here sends nothing.
          const refusal = noticeSessionFence(pin);
          if (refusal) throw new Error(refusal);
          await execShell(
            `tmux send-keys -t ${shellEscape(pin.paneId)} -l ${shellEscape(text)}`,
            { timeout: 5_000 },
          );
        },
        pressEnter: async (pin) => {
          const refusal = noticeSessionFence(pin);
          if (refusal) throw new Error(refusal);
          await execShell(`tmux send-keys -t ${shellEscape(pin.paneId)} Enter`, { timeout: 5_000 });
        },
        sleep,
        noticeCustody: (noteHash) => {
          try {
            const row = db.getSendCustody(yskNoticeCustodyScope(noteHash));
            if (!row) return null;
            return {
              retryable: row.state === "started" && row.reason === "submenu_missing" && row.attempts < 3,
              terminal: row.state === "ambiguous" && row.reason === "failed",
              attempts: row.attempts,
              destination: row.destination,
            };
          } catch {
            return null;
          }
        },
        claimNotice: (noteHash, destination) => {
          if (yskLegacyUnreadable) return null;
          try {
            return db.claimYskNotice({
              scope: yskNoticeCustodyScope(noteHash),
              slot: PM_SLOT,
              key: noteHash,
              digest: noteHash,
              commandDigest: noteHash,
              destination,
            }, Date.now());
          } catch {
            return null;
          }
        },
        finishNotice: (noteHash, state, reason, extra) => {
          const scope = yskNoticeCustodyScope(noteHash);
          const detail = JSON.stringify({
            stage: extra?.stage ?? "submit",
            reason,
            screenHash: extra?.screenHash ?? null,
            attempt: db.getSendCustody(scope)?.attempts ?? null,
            destinationPinId: extra?.destinationPinId ?? null,
          });
          if (state === "retryable") {
            const marked = db.markYskSubmenuMissing(scope, detail, Date.now());
            return marked.terminal ? "terminal" : "retryable";
          }
          db.finishSendCustody(scope, state, reason, Date.now(), detail);
          return state;
        },
        ready: readPmNoticePin,
        revalidate: async (pin) => {
          const current = await readPmNoticePin();
          if (!current.ok) return current;
          if (current.pin.paneId !== pin.paneId) return { ok: false, reason: "pane_replaced" };
          if (current.pin.processId !== pin.processId) return { ok: false, reason: "process_replaced" };
          if (current.pin.sessionId !== pin.sessionId) return { ok: false, reason: "session_replaced" };
          return { ok: true };
        },
        log: (result) => {
          if (result.pmLog === false) return;
          console.log(`[ysk-notice] outcome=${result.outcome} reason=${result.reason} keys=${result.keysSent.length} enter=${result.enterPresses}`);
          try {
            db.logEvent(PM_SLOT, "ysk_notice", null, null, {
              outcome: result.outcome,
              reason: result.reason,
              note_hash: result.noteHash ?? null,
              keys: result.keysSent.length,
              enter_presses: result.enterPresses,
              stage: result.stage ?? null,
              screen_hash: result.screenHash ?? null,
              attempt: result.attempt ?? null,
              destination_pin_id: result.destinationPinId ?? null,
            });
          } catch {
            /* the console line is the receipt; a log failure must not retry the note */
          }
        },
      }));
    } catch (err) {
      console.error(`[ysk-notice] tick failed: ${err instanceof Error ? err.message : "unknown"}`);
    } finally {
      yskInFlight = false;
    }
  })();
};
const yskNoticeFirst = setTimeout(yskNoticeTick, 3_000);
const yskNoticeTimer = setInterval(yskNoticeTick, 15_000);

// ─── Log Rotation (every 10 minutes) ────────────────────
let rotationInFlight = false;
const rotationTimer = setInterval(() => {
  if (rotationInFlight) {
    console.warn("[logs] Skipping overlapping log rotation");
    return;
  }
  rotationInFlight = true;
  void Promise.all(
    Array.from({ length: config.slotCount }, (_, index) =>
      logManager.rotateIfNeeded(index + 1)
    )
  ).finally(() => {
    rotationInFlight = false;
  });
}, 10 * 60 * 1000);

// ─── Event-Loop Lag Instrumentation ─────────────────────
// /health must stay trivial, but healthcheck needs to distinguish "dead"
// from "alive but event-loop starved." Sample here and expose the last value.
const eventLoopHist = monitorEventLoopDelay({ resolution: 20 });
eventLoopHist.enable();
let lastLagSampleMs = 0;
const eventLoopLagTimer = setInterval(() => {
  const maxMs = eventLoopHist.max / 1e6;
  const p99Ms = eventLoopHist.percentile(99) / 1e6;
  const meanMs = eventLoopHist.mean / 1e6;
  lastLagSampleMs = maxMs;
  if (maxMs >= 1000) {
    console.log(
      `[event-loop-lag] WARN max=${maxMs.toFixed(0)}ms p99=${p99Ms.toFixed(0)}ms mean=${meanMs.toFixed(1)}ms — event loop starved, /health may flap`
    );
  } else {
    console.log(`[event-loop-lag] max=${maxMs.toFixed(0)}ms p99=${p99Ms.toFixed(0)}ms mean=${meanMs.toFixed(1)}ms`);
  }
  eventLoopHist.reset();
}, 60 * 1000);

const app = new Hono();
/** Stop pins: snapshot at hook entry, claim after parse, recheck before every effect. */
const pmStopPins: PMStopAuthorityPins = {
  snapshot: () => ({ generation: pmClearDrainGeneration, sessionToken: slotSessionToken(0) }),
  claim: (entry, sessionId) =>
    entry.generation === pmClearDrainGeneration && entry.sessionToken === slotSessionToken(0)
      ? { generation: entry.generation, sessionToken: entry.sessionToken, sessionId }
      : null,
  isCurrent: (authority) =>
    authority.generation === pmClearDrainGeneration && authority.sessionToken === slotSessionToken(0),
};

const pmSoftBoundary = registerPMSoftBoundary(app, db, relay, sendPendingPmClearAtStop, armPmClearAfterHandoffAtStop, pmStopPins,
  (sessionId) => {
    // Settle a stale unknown exit custody once the live, still-owning replacement PM answers a native Stop, so this Stop
    // can clear. Normal Stops stay synchronous; only a sync-prefiltered candidate pays the bounded (1.5s) live probe, and
    // any failure keeps custody (the selection below still runs). Never gates PM input or tools.
    // ONE deadline covers the whole live probe (CTO REVISE 3, ts 1795801872.756899); expiry keeps custody unchanged.
    return selectPmStopWithReplacementProbe(db, {
      sessionId,
      pendingConfirmation: (episode) => relay.hasPendingExitConfirmation(episode),
      select: () => selectPmStopMaintenance(db, { ops: processor.pmExitHandoffOps, files: processor.pmExitHandoffFiles }),
      probe: (candidate, deadline) => relay.currentExitReplacementProcess(0, candidate, deadline),
    });
  });

// ─── MoP Clear Helpers ─────────────────────────────────
// HTTP path for deterministic schedulers that cannot call MCP tools.
// This keeps clears logged in MoP and avoids raw /clear injection from shell.

type ClearSlotResult = { slot: number; name: string; status: string };

const PM_CLEAR_RECENT_SUPPRESS_MS = parseInt(
  process.env.MOP_PM_CLEAR_RECENT_SUPPRESS_MS ?? `${10 * 60 * 1000}`,
  10,
);
const PM_CLEAR_STALE_ACK_REPAIR_MS = parseInt(
  process.env.MOP_PM_CLEAR_STALE_ACK_REPAIR_MS ?? `${10 * 60 * 1000}`,
  10,
);
const PM_CLEAR_REQUESTED_AT_KEY = "pm_clear_requested_at";
let pmClearDrainGeneration = 0;

// ─── resume_prompt fallback (bounded poll) ──────────────
// The hook-driven injection in hooks.ts (SessionStart source=clear) is the
// primary delivery path. This fallback exists only for the case that hook
// never arrives (misconfigured hook, race, dropped POST, etc.) so a
// resume_prompt is never silently lost. Same deadline+poll shape as
// health.ts's AGENT_BOOT_TIMEOUT_MS/AGENT_BOOT_POLL_MS.
const RESUME_PROMPT_FALLBACK_TIMEOUT_MS = parseInt(
  process.env.MOP_RESUME_PROMPT_FALLBACK_TIMEOUT_MS ?? "45000",
  10,
);
const RESUME_PROMPT_FALLBACK_POLL_MS = parseInt(
  process.env.MOP_RESUME_PROMPT_FALLBACK_POLL_MS ?? "1000",
  10,
);

// ─── assign-effect new_issue: post-clear readiness wait ─────────────────
// mop-assign-slot.py's HTTP client times out at 60s; this stays well under
// that so there is headroom left for the delivery paste that follows.
const ASSIGNMENT_CLEAR_READY_TIMEOUT_MS = parseInt(
  process.env.MOP_ASSIGNMENT_CLEAR_READY_TIMEOUT_MS ?? "45000",
  10,
);
const ASSIGNMENT_CLEAR_READY_POLL_MS = parseInt(
  process.env.MOP_ASSIGNMENT_CLEAR_READY_POLL_MS ?? "1000",
  10,
);

/**
 * Background, non-blocking arm: wait (bounded) for slot's SessionStart
 * source=clear acknowledgement. If it lands in time, the hook path in
 * hooks.ts already claimed and injected the resume_prompt — nothing more to
 * do here. If it times out, claim (read-and-clear) the persisted prompt
 * directly and inject it through the same verified buffer-paste PM-submit
 * mechanism, so a dropped/never-arriving hook cannot strand it forever.
 * `claimResumePrompt` is the single consume-once gate shared with the hook
 * path, so at most one of the two ever actually injects.
 */
function armResumePromptFallback(slotNum: number, baselineEventId: number, source: string): void {
  void (async () => {
    const wait = await waitForSessionStartClearOnDb(db, slotNum, baselineEventId, {
      timeoutMs: RESUME_PROMPT_FALLBACK_TIMEOUT_MS,
      pollMs: RESUME_PROMPT_FALLBACK_POLL_MS,
    });
    if (wait.ready) return;
    const prompt = db.claimResumePrompt(slotNum);
    if (!prompt) return;
    const injected = relay.injectToPM(prompt);
    db.logEvent(slotNum, "resume_prompt_fallback_injected", null, null, {
      chars: prompt.length,
      injected,
      via: "fallback_poll",
      waited_ms: wait.waitedMs,
      timeout_ms: RESUME_PROMPT_FALLBACK_TIMEOUT_MS,
      original_source: source,
      reason: "SessionStart source=clear was not observed within the bounded fallback window",
    });
  })();
}

function normalizeClearTarget(raw: string): number[] | null {
  const normalized = raw.trim().toLowerCase();
  if (normalized === "all") return [PM_SLOT, ...devSlots(config.slotCount)];
  if (normalized === "pm") return [PM_SLOT];
  if (/^\d+$/.test(normalized) && isValidRuntimeSlot(Number(normalized), config.slotCount)) {
    return [Number(normalized)];
  }
  return null;
}

function parseMoPIsoMs(value: string | null | undefined): number | null {
  if (!value) return null;
  const trimmed = value.trim();
  const normalized = /(?:Z|[+-]\d{2}:\d{2})$/.test(trimmed) ? trimmed : `${trimmed}Z`;
  const ts = Date.parse(normalized);
  return Number.isFinite(ts) ? ts : null;
}

function hasRecentClearEvent(slotNum: number, windowMs: number): boolean {
  const cutoff = Date.now() - windowMs;
  return db
    .getEvents(slotNum, 20)
    .some((event) => {
      if (!["slot_cleared", "clear_pending_executed"].includes(event.event_type)) return false;
      const ts = parseMoPIsoMs(event.timestamp);
      return ts !== null && ts >= cutoff;
    });
}

function findLaterPmLifecycleEvent(requestedAt: string | null) {
  const requestedMs = parseMoPIsoMs(requestedAt);
  if (requestedMs === null) return null;

  return [
    ...db.getEvents(0, 100, "SessionStart"),
    ...db.getEvents(0, 100, "Stop"),
    ...db.getEvents(0, 100, "pm_status_idle_drained"),
  ]
    .sort((left, right) => right.id - left.id)
    .find((event) => {
      const ts = parseMoPIsoMs(event.timestamp);
      return ts !== null && ts > requestedMs;
  }) ?? null;
}

/** A pending PM clear is sent from the next native Stop, never an idle timer. */
async function sendPendingPmClearAtStop(authority?: PMStopAuthority): Promise<void> {
  if (!isPmClearUndelivered(db)) return;
  if (authority && !pmStopPins.isCurrent(authority)) return;
  // The Stop's pinned generation/boot (taken before its first await) is carried
  // unchanged into the latch claim and the paste/Enter fence (CTO fix 2).
  const generation = authority ? authority.generation : ++pmClearDrainGeneration;
  const sessionToken = authority ? authority.sessionToken : slotSessionToken(0);
  const requestedAt = db.getConfig(PM_CLEAR_REQUESTED_AT_KEY);
  await retryDeferredPmClearOnStop({
    db,
    source: "pm_native_stop",
    onTerminalFailure: recordPmClearFailureProof,
    nowMs: Date.now(),
    staleAfterMs: PM_CLEAR_STALE_ACK_REPAIR_MS,
    recentSuppressMs: PM_CLEAR_RECENT_SUPPRESS_MS,
    hasRecentClearEvent: hasRecentClearEvent(0, PM_CLEAR_RECENT_SUPPRESS_MS),
    laterLifecycleEvent: findLaterPmLifecycleEvent(requestedAt),
    backoffMs: 0,
    settleMs: 0,
    wait: (ms) => new Promise((resolvePromise) => setTimeout(resolvePromise, ms)),
    isCurrent: () => generation === pmClearDrainGeneration,
    isIdleProven: () => pmSoftBoundary.isSafe(),
    send: ({ requestedAt: fencedRequestedAt }) =>
      sendClearViaMopSendPath(0, "pm_native_stop", {
        requestedAt: fencedRequestedAt,
        generation,
        sessionToken,
        stopFenced: true,
      }),
  }).finally(() => pmSoftBoundary.reconcileFailedMaintenance());
}

/** Current PM hook session id (latest SessionStart payload). */
function currentPmSessionId(): string {
  const event = db.getEvents(0, 1, "SessionStart")[0];
  try { return String(JSON.parse(event?.payload || "{}").session_id ?? ""); } catch { return ""; }
}

/** Synchronous. Empty or replaced hook session must not authorize a notice key. */
function noticeSessionFence(pin: { sessionId: string }): string | null {
  const sessionId = currentPmSessionId();
  return sessionId && sessionId === pin.sessionId ? null : "session_replaced";
}

const pmHandoffOps = pmOpsHandoffObligationOps();
/** Same pm_save_handoff kind and save detection; `exit` variant copy (save + TaskStop, no ACK). */
const pmExitHandoffOps = pmOpsHandoffObligationOps(undefined, undefined, undefined, PM_HANDOFF_EXIT_VARIANT);
processor.pmExitHandoffOps = pmExitHandoffOps;
/** A refused PM /exit ends silently otherwise (4 Dec stranded restart): post ONE alert line naming the reason (Rajiv C0ALZJHGE49
 * thread 1796373985.404299). Fire-and-forget: the Stop hook never waits, and a lost receipt is only logged. */
processor.onPmExitRefusedTerminal = (terminal) => {
  const text = `PM restart ${(terminal.episode ?? "unknown").slice(0, 8)} refused before any effect (${terminal.reason}); `
    + "the PM was not restarted. The next PM RSS arm supersedes this terminal, or recover it with recover_episode.";
  execFile(join(homedir(), ".claude/scripts/slack-send.sh"), ["-c", ALERT_REMINDER_DEFAULT_CHANNEL, text],
    { timeout: 15_000 }, (error, stdout) => {
      const ts = error ? null : /^OK ts=(\d+\.\d+) /m.exec(stdout)?.[1] ?? null;
      db.logEvent(0, "pm_exit_refused_alert", null, null, { episode: terminal.episode, reason: terminal.reason, outcome: ts ? "posted" : "unconfirmed", ts });
    });
};
healthChecker.onPmExitStall = (terminal, previous) => {
  if (previous) void resolveSupersededPmExitHandoff(pmExitHandoffOps, previous, "PM exit episode stalled").catch(() => false);
  if (!terminal.retry_episode) return; // The retry's failure is terminal; no second alert/re-arm loop.
  void ensurePmExitHandoffObligation(db, pmExitHandoffOps).catch(() => null);
  const text = `PM restart ${terminal.episode.slice(0, 8)} stalled (${terminal.reason}). `
    + `MoP armed one PM-only retry (${terminal.retry_episode.slice(0, 8)}); save the handoff and end the turn. `
    + "No further automatic retry; check mop exit-status if it stalls again.";
  // The durable episode transition claims this single post before starting the helper. No replay on a lost receipt.
  execFile(join(homedir(), ".claude/scripts/slack-send.sh"), ["-c", "D0AMF0XE6TS", "-t", "1795746567.367609", text],
    { timeout: 15_000 }, (error, stdout) => {
      const ts = error ? null : /^OK ts=(\d+\.\d+) /m.exec(stdout)?.[1] ?? null;
      db.logEvent(0, "pm_exit_stall_alert", null, null, { episode: terminal.episode, outcome: ts ? "posted" : "unconfirmed", ts });
    });
};

function pmExitHandoffFresh(): Promise<boolean> {
  return new Promise((done) => execFile("python3", [join(homedir(), ".claude/scripts/pm-handoff-fresh.py"), "--exit-code"],
    { timeout: 1_000 }, (error, stdout) => done(!error && /^HANDOFF_FRESH\s/.test(stdout))));
}

/**
 * PM Stop: a saved handoff arms the existing Stop-fenced clear latch for THIS
 * Stop (deferred_busy), so the soft-boundary Stop path injects immediately and
 * new input / a session change cancels the write. Never blocks the hook.
 */
async function armPmClearAfterHandoffAtStop(sessionId: string, authority?: PMStopAuthority): Promise<void> {
  const { delivery } = await armPmClearAfterSavedHandoff(db, {
    sessionId,
    ops: pmHandoffOps,
    isCurrent: () => !authority || pmStopPins.isCurrent(authority),
    requestClear: () => requestPmClearOnce({
      onTerminalFailure: recordPmClearFailureProof,
      db,
      source: "pm_handoff_saved_stop",
      nowMs: Date.now(),
      staleAfterMs: PM_CLEAR_STALE_ACK_REPAIR_MS,
      recentSuppressMs: PM_CLEAR_RECENT_SUPPRESS_MS,
      hasRecentClearEvent: hasRecentClearEvent(0, PM_CLEAR_RECENT_SUPPRESS_MS),
      laterLifecycleEvent: findLaterPmLifecycleEvent(db.getConfig(PM_CLEAR_REQUESTED_AT_KEY)),
      deferUntilStop: true,
      isPMBusy: () => relay.isPMBusy(),
      send: async () => ({ success: false, zeroEffect: true, error: "deferUntilStop: arm never sends" }),
    }),
  });
  if (delivery) touchPmClearRequestedMarker(delivery as Parameters<typeof touchPmClearRequestedMarker>[0]);
}

/** Dev-slot session clear through the existing /send path (never PM: PM uses the fenced writer). */
async function sendDevSlotClearViaMopSendPath(
  slotNum: number,
  source: string,
  force = true,
  pmStopGeneration?: number,
): Promise<{ success: boolean; busy?: boolean; status: number; reason?: string; error?: string }> {
  try {
    const res = await fetch(`http://127.0.0.1:${config.httpPort}/slots/${slotNum}/send`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        command: "/clear",
        force,
        allow_pm_clear: slotNum === 0,
        source,
        ...(pmStopGeneration === undefined ? {} : { pm_stop_generation: pmStopGeneration }),
      }),
    });
    const data = (await res.json().catch(() => ({}))) as Record<string, unknown>;
    return {
      success: res.ok && data.success === true,
      busy: data.reason === "pm_busy_deferred",
      status: res.status,
      reason: typeof data.reason === "string" ? data.reason : undefined,
      error: typeof data.error === "string" ? data.error : undefined,
    };
  } catch (err) {
    return {
      success: false,
      status: 0,
      reason: "mop_send_path_error",
      error: String(err),
    };
  }
}

/** Route reasons returned before any PM pane write: proven zero effect. */
const PM_CLEAR_ZERO_EFFECT_ROUTE_REASONS = new Set([
  "pane_identity_mismatch",
  "pane_not_found",
  "pm_control_command_blocked",
]);

/** Send the PM self-clear through the guarded /send writer, carrying the original authority. */
async function sendClearViaMopSendPath(
  slotNum: 0,
  source: string,
  authority: { requestedAt: string; generation: number; sessionToken: string; stopFenced: boolean },
): Promise<PMClearSendResult> {
  let res: Response;
  try {
    res = await fetch(`http://127.0.0.1:${config.httpPort}/slots/${slotNum}/send`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        command: "/clear",
        force: false,
        allow_pm_clear: true,
        source,
        pm_clear_requested_at: authority.requestedAt,
        pm_clear_generation: authority.generation,
        pm_session_token: authority.sessionToken,
        ...(authority.stopFenced ? { pm_stop_generation: authority.generation } : {}),
      }),
    });
  } catch (err) {
    // The request may have reached the writer: never proven zero effect.
    return { success: false, error: `mop_send_path_error: ${String(err)}` };
  }
  const data = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  const reason = typeof data.reason === "string" ? data.reason : undefined;
  const zeroEffect = data.zero_effect === true || (reason !== undefined && PM_CLEAR_ZERO_EFFECT_ROUTE_REASONS.has(reason));
  return {
    success: res.ok && data.success === true,
    busy: reason === "pm_busy_deferred",
    zeroEffect: !(res.ok && data.success === true) && zeroEffect,
    error: (typeof data.error === "string" ? data.error : undefined) ?? reason ?? `send failed status=${res.status}`,
  };
}

/** Immutable pane id + checkout for the operation fence; null = unobservable. */
async function observeSlotPane(slotNum: number): Promise<PaneObservation | null> {
  const identity = await verifyPaneIdentity(slotNum);
  return identity.ok ? { paneId: identity.snapshot.paneId, checkout: identity.snapshot.currentPath } : null;
}

/** Hook-session generation token: the latest SessionStart event id. */
function slotSessionToken(slotNum: number): string {
  return String(latestSessionStartEventId(db, slotNum));
}

function slotRowWithSession(slotNum: number): SlotRowLike | null {
  const row = db.getSlot(slotNum);
  return row ? { ...row, session_id: slotSessionToken(slotNum) } : null;
}

/** Fence: re-observe the pane and re-read the row; null when nothing drifted. */
async function fenceSlotOperation(slotNum: number, pin: OperationPin, stage: string): Promise<string | null> {
  const pane = await observeSlotPane(slotNum);
  const drift = pinDrift(pin, slotRowWithSession(slotNum), pane);
  return drift ? `${drift}@${stage}` : null;
}

/**
 * Interrupt a numbered slot's live/indeterminate turn and verify it is
 * inactive BEFORE any clear or delivery, as ONE pinned operation (pane id,
 * checkout, hook session, epoch + owner, turn). Rajiv 2026-10-07 (thread
 * 1791348298.888079): "fix MoP to trigger interrupt automatically before
 * clear." CTO REVISE d85ede4: unknown is not idle; keys are single-attempt
 * and never replayed; terminalization is a CAS on the original turn.
 */
async function interruptSlotBeforeClear(slotNum: number, source: string): Promise<InterruptBeforeClearResult> {
  return interruptLiveTurnBeforeClear({
    observePane: () => observeSlotPane(slotNum),
    readRow: () => slotRowWithSession(slotNum),
    paneActivity: (paneId) => relay.getSlotActivityState(slotNum, paneId),
    recordPossibleEffect: (key, pin) => {
      db.logEvent(slotNum, "interrupt_key_possible_effect", null, null, {
        key, pane_id: pin.paneId, turn_id: pin.turnId, assignment_epoch: pin.epoch, via: source,
      });
    },
    sendKeyOnce: async (paneId, key) => {
      // Exactly one attempt, pinned to the immutable pane id. A timeout or
      // error may still have applied: report uncertain, never replay.
      try {
        await execShell(`tmux send-keys -t ${shellEscape(paneId)} ${key}`, { timeout: 5_000 });
        return "sent";
      } catch {
        return "uncertain";
      }
    },
    casTerminalize: (pin) => {
      // Synchronous compare-and-set: no await between the read and the write.
      const drift = pinDrift(pin, slotRowWithSession(slotNum));
      if (drift) return false;
      db.updateSlot(slotNum, {
        active_turn_id: null,
        active_turn_started_at: null,
        active_turn_state: "inactive",
        idle: true,
      });
      db.logEvent(slotNum, "turn_terminalized_by_interrupt_before_clear", null, null, {
        prior_turn_id: pin.turnId,
        prior_turn_state: pin.turnState,
        assignment_epoch: pin.epoch,
        pane_id: pin.paneId,
        via: source,
      });
      return true;
    },
    afterInterrupt: (paneId, fence) => clearComposerResidueAfterReleaseInterrupt(slotNum, paneId, fence),
    log: (event, data) => db.logEvent(slotNum, event, null, null, { ...data, via: source }),
    sleep,
    now: () => Date.now(),
  });
}

/** Sync row fence for a pinned writer (pane is pinned by the writer's target). */
function slotOperationFence(slotNum: number, pin: OperationPin): OperationFence {
  return (stage) => {
    const drift = pinDrift(pin, slotRowWithSession(slotNum));
    return drift ? `${drift}@${stage}` : null;
  };
}

/**
 * Send the session clear to the PINNED pane through the guarded writer: the
 * fence and an idle check run inside the send lock before the paste, and the
 * fence again immediately before the one Enter.
 */
async function sendPinnedClear(
  slotNum: number,
  pin: OperationPin,
  source: string,
): Promise<{ success: boolean; reason?: string; error?: string; status?: number }> {
  const sent = await pinnedGuardedSend({
    relay,
    slot: slotNum,
    paneId: pin.paneId,
    text: "/clear",
    fence: slotOperationFence(slotNum, pin),
    requireIdle: true,
    sleep,
  });
  db.logEvent(slotNum, "pinned_clear_send", null, null, { ...sent, via: source, assignment_epoch: pin.epoch });
  return sent.outcome === "delivered"
    ? { success: true, status: 200 }
    : { success: false, reason: `${sent.outcome}:${sent.reason}`, status: 409 };
}

async function clearSlotsThroughMopHttp(
  targetSlots: number[],
  options: { clearExistingPendingForTargets: boolean; source: string; terminalOnly: boolean },
): Promise<ClearSlotResult[]> {
  const normalizedTargets = Array.from(new Set(targetSlots))
    .filter((slot) => isValidRuntimeSlot(slot, config.slotCount));
  const results: ClearSlotResult[] = [];

  if (options.clearExistingPendingForTargets) {
    for (const slotNum of normalizedTargets) {
      db.clearPendingClear(slotNum);
    }
  }

  const devSlots = normalizedTargets.filter((slotNum) => slotNum !== 0);
  const includePmSlot = normalizedTargets.includes(0);

  for (const slotNum of devSlots) {
    const activity = await relay.getSlotActivityState(slotNum);
    if (activity !== "unknown") db.updateSlot(slotNum, { idle: activity === "idle" });

    const slotState = db.getSlot(slotNum);
    const name = slotState?.name ?? `slot-${slotNum}`;

    if (slotState?.occupied) {
      db.clearPendingClear(slotNum);
      db.logEvent(slotNum, "clear_refused_native_release_required", null, null, {
        name,
        assignment_epoch: slotState.assignment_epoch,
        via: options.source,
        reason: "Occupied numbered slots require exact acknowledged native release",
      });
      results.push({ slot: slotNum, name, status: "refused (occupied; native release required)" });
      await sleep(500);
      continue;
    }

    let pin: OperationPin | null = null;
    let refusal: string | null = null;
    let interruptInfo: { ok: boolean; reason: string; steps: string[] } | null = null;
    if (options.terminalOnly) {
      // Non-interrupting path: pin only a verifiably idle slot (same pane,
      // readable idle prompt, present inactive row). A turn that starts
      // later is refused by the writer's in-lock idle check and fence; it
      // never gains interrupt authority.
      const pane = await observeSlotPane(slotNum);
      const paneActivity = pane ? await relay.getSlotActivityState(slotNum, pane.paneId) : "unknown";
      const fresh = slotRowWithSession(slotNum);
      if (!pane || !fresh || paneActivity !== "idle"
          || fresh.active_turn_id !== null || fresh.active_turn_state !== "inactive") {
        db.logEvent(slotNum, "clear_terminal_only_skipped", null, null, {
          name,
          checked_at: new Date().toISOString(),
          reason: `Slot is not verifiably idle (pane=${paneActivity}); terminal-only clear did not arm a pending clear`,
          via: options.source,
          delivery: "http_clear_endpoint",
        });
        results.push({ slot: slotNum, name, status: "active (not terminal; no clear queued)" });
        await sleep(500);
        continue;
      }
      pin = pinFrom(pane, fresh);
    } else {
      // Never queue a clear behind a live turn and never treat unknown as
      // idle: one pinned operation interrupts (if live) and verifies.
      const op = await interruptSlotBeforeClear(slotNum, options.source);
      interruptInfo = { ok: op.ok, reason: op.reason, steps: op.steps };
      if (op.ok && op.pin) pin = op.pin;
      else refusal = `${op.reason} (${op.detail ?? op.steps.join(",")})`;
    }

    if (!pin) {
      results.push({ slot: slotNum, name, status: `failed: ${refusal ?? "unpinned"}` });
    } else {
      const sent = await sendPinnedClear(slotNum, pin, options.source);
      if (sent.success) {
        db.clearPendingClear(slotNum);
        db.logEvent(slotNum, "slot_cleared", null, null, {
          name,
          cleared_at: new Date().toISOString(),
          immediate: true,
          via: options.source,
          delivery: "pinned_guarded_send",
          interrupt: interruptInfo,
        });
        results.push({
          slot: slotNum,
          name,
          status: !interruptInfo || interruptInfo.reason === "no_live_turn"
            ? "cleared (idle)"
            : "cleared (interrupted live turn first)",
        });
      } else {
        results.push({ slot: slotNum, name, status: `failed: ${sent.reason ?? "pinned_clear_refused"}` })
      }
    }

    await sleep(500);
  }

  if (includePmSlot) {
    // A due PM clear first becomes ONE pm_save_handoff obligation; the /clear
    // is armed at the next PM Stop after the handoff files are saved
    // (Rajiv D0AMF0XE6TS ts 1793732417.459339). Nothing is injected here.
    if (options.clearExistingPendingForTargets) {
      for (const key of [PM_HANDOFF_REQUESTED_AT_KEY, PM_HANDOFF_SESSION_KEY]) db.setConfig(key, "");
    }
    const handoff = await requestPmHandoffClear(db, {
      source: options.source,
      sessionId: currentPmSessionId(),
      nowMs: Date.now(),
      automatic: options.source.startsWith("session_age"),
      ops: pmHandoffOps,
    });
    // The legacy pm-self-clear obligation is discharged: MoP owns the clear now.
    if (handoff.kind !== "refused_failopen") {
      await resolveAcceptedPmSelfClear("pending", handoff.requestedAt);
    }
    if (handoff.kind === "refused_failopen") {
      results.push({ slot: 0, name: "PM", status: "skipped (PM clear already failed open for this session; no automatic re-request)" });
    } else {
      results.push({
        slot: 0,
        name: "PM",
        status: handoff.kind === "already_awaiting"
          ? "deferred (pm_save_handoff already open; /clear injects at the next PM Stop after the save)"
          : "deferred (pm_save_handoff obligation opened; /clear injects at the next PM Stop after the save)",
      });
    }
  }

  return results;
}

// ─── Validation ──────────────────────────────────────────

// Claude Code HTTP hooks send `hook_event_name` (not `type`), along with
// session_id, cwd, transcript_path, permission_mode, and event-specific
// fields like tool_name/tool_input (PreToolUse/PostToolUse),
// stop_hook_active/last_assistant_message (Stop).
const hookPayloadSchema = z.object({
  // Core fields present in ALL hook events
  hook_event_name: z.enum([
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "Notification",
    "Stop",
    "UserPromptSubmit",
    "SubagentStop",
    "PreCompact",
    "PostCompact",
    "SessionStart",
    "SessionEnd",
  ]),
  session_id: z.string().optional(),
  cwd: z.string().optional(),
  transcript_path: z.string().optional(),
  permission_mode: z.string().optional(),

  // PreToolUse / PostToolUse fields
  tool_use_id: z.string().optional(),
  tool_name: z.string().optional(),
  tool_input: z.record(z.unknown()).optional(),
  tool_output: z.string().optional(),

  // Stop fields
  stop_hook_active: z.boolean().optional(),
  last_assistant_message: z.string().optional(),
  stop_reason: z.string().optional(),
  // 1 only when the gated slot's allowed Stop relay posts. Absent on PM and
  // on any raw plugin Stop that still reaches the server.
  mop_stop_allowed: z.union([z.literal(1), z.literal(0), z.boolean()]).optional(),

  // Notification fields
  notification_type: z.string().optional(),

  // SessionStart fields
  source: z.string().optional(),

  // PreCompact / PostCompact fields
  trigger: z.string().optional(),
  custom_instructions: z.string().optional(),
  compact_summary: z.string().optional(),
}).passthrough(); // Accept additional unknown fields gracefully

const slotParamSchema = z.coerce.number().int().min(0).max(DEFAULT_DEV_SLOT_COUNT);

// ─── Normalize Payload ───────────────────────────────────

/** Convert Claude Code's wire format to our internal HookPayload */
function normalizePayload(raw: z.infer<typeof hookPayloadSchema>): HookPayload {
  return {
    type: raw.hook_event_name,
    tool_use_id: raw.tool_use_id,
    tool_name: raw.tool_name,
    tool_input: raw.tool_input,
    tool_output: raw.tool_output,
    session_id: raw.session_id,
    cwd: raw.cwd,
    transcript_path: raw.transcript_path,
    notification_type: raw.notification_type,
    stop_reason: raw.stop_reason,
    // Preserve useful context
    transcript: raw.last_assistant_message,
    // SessionStart / PreCompact / PostCompact
    source: raw.source,
    trigger: raw.trigger,
    compact_summary: raw.compact_summary,
    mop_stop_allowed: raw.mop_stop_allowed === 1 || raw.mop_stop_allowed === true,
  };
}

// ─── Routes ──────────────────────────────────────────────

/**
 * Liveness probe. Keep this event-loop trivial: no SQLite, tmux, log scans,
 * or filesystem reads. Deep diagnostics live at /ready.
 */
app.get("/health", (c) => {
  return c.json({
    status: "ok",
    uptime: process.uptime(),
    lastLagMs: Math.round(lastLagSampleMs),
    // Informational only: no caller may treat this as authority to resend (a probe cannot
    // fence a later send across a rollback). Custody is checked per key at send time.
    capabilities: ["send_custody_v2"],
  });
});

/** Deep readiness / control-plane status. Not used by launchd liveness. */
app.get("/ready", (c) => {
  const slots = (() => {
    try {
      return db.getAllSlots().map((s) => ({
        slot: s.slot,
        occupied: s.occupied,
        dnd: s.dnd,
        activity: s.activity,
      }));
    } catch (e) {
      return { error: String(e) };
    }
  })();
  return c.json({
    status: "ok",
    uptime: process.uptime(),
    eventLoop: {
      lastSampleMs: Math.round(lastLagSampleMs),
      warnThresholdMs: 1000,
    },
    watchdogs: {
      stuckDetector: !!stuckDetector,
      healthChecker: !!healthChecker,
      opsAuditScheduler: !!opsAuditScheduler,
      pmCadenceScheduler: !!pmCadenceScheduler,
      p0EscalationWatcher: !!p0EscalationWatcher,
      alertReminderScheduler: !!alertReminderScheduler,
      rotationTimer: !!rotationTimer,
      eventLoopLagTimer: !!eventLoopLagTimer,
    },
    slots,
  });
});

/** Restart the MoP server — exits process, session watcher restarts it */
app.post("/restart", (c) => {
  console.log("[mop] Restart requested via /restart endpoint");
  // Respond first, then exit. The session-start health watcher restarts us.
  setTimeout(() => process.exit(0), 100);
  return c.json({ status: "restarting" });
});

/**
 * /pm-status — toggle the PM busy flag.
 *
 * Rajiv directive 2026-05-06 11:18 IST: queue slot-idle / slot-active /
 * check-slot relays (and any other PM-bound message) while PM is busy
 * (mid-tool/turn). Drain on PM Stop hook.
 *
 * Wired from the heydonna-app project's `.claude/settings.json` Stop +
 * SessionStart hooks via curl POST. Body: `{ "event": "start" | "stop" }`.
 *   start → pm_busy = true
 *   stop  → pm_busy = false + drain queue
 *
 * GET returns current busy flag + queued event peek (diagnostics).
 */
app.post("/pm-status", async (c) => {
  let body: { event?: string } = {};
  try {
    body = (await c.req.json()) as { event?: string };
  } catch {
    return c.json({ success: false, error: "Body must be JSON: { event: 'start'|'stop' }" }, 400);
  }
  const event = body.event;
  if (event !== "start" && event !== "stop") {
    return c.json({ success: false, error: "event must be 'start' or 'stop'" }, 400);
  }
  if (event === "start") {
    pmClearDrainGeneration += 1;
    const result = relay.setPMBusy(true);
    db.logEvent(0, "pm_status_busy", null, null, { event });
    return c.json({ success: true, pm_busy: true, drained: result.drained });
  } else {
    // event === "stop" → drain
    const before = db.getPendingPMEventCount();
    const result = relay.setPMBusy(false);
    db.logEvent(0, "pm_status_idle_drained", null, null, {
      event,
      queued_before: before,
      drained: result.drained,
    });
    // This compatibility status signal only drives notification draining.
    // The tracked native Stop hook owns pending /clear delivery.
    return c.json({ success: true, pm_busy: false, queued_before: before, drained: result.drained });
  }
});

app.get("/pm-status", (c) => {
  return c.json({
    pm_busy: relay.isPMBusy(),
    queue: db.peekPendingPMEvents(),
    queue_count: db.getPendingPMEventCount(),
  });
});

// ─── Ops Audit Endpoints ────────────────────────────────
// Enqueue an audit run (manual trigger from MCP tool / operator).
// reason defaults to "manual" — bypasses pause for operator override.
// Returns immediately with a durable job id; the bg-script runs out of band.
app.post("/ops-audit/run", async (c) => {
  let body: { reason?: string } = {};
  try {
    body = (await c.req.json()) as { reason?: string };
  } catch {
    /* allow empty body */
  }
  const triggerReason = body.reason === "scheduled" || body.reason === "boot" ? body.reason : "manual";
  const result = opsAuditScheduler.enqueue(triggerReason);
  return c.json({ success: true, ...result });
});

// Status of the scheduler (paused?, last-run, payload bytes, etc.).
app.get("/ops-audit/status", (c) => {
  return c.json(opsAuditScheduler.getStatus());
});

app.get("/ops-audit/jobs/:jobId", (c) => {
  const job = opsAuditScheduler.getJob(c.req.param("jobId"));
  if (!job) {
    return c.json({ success: false, error: "job not found" }, 404);
  }
  return c.json({ success: true, job });
});

// Pause/unpause the scheduler. Body: { paused: boolean }
app.post("/ops-audit/pause", async (c) => {
  let body: { paused?: boolean } = {};
  try {
    body = (await c.req.json()) as { paused?: boolean };
  } catch {
    return c.json({ success: false, error: "Body must be JSON: { paused: boolean }" }, 400);
  }
  if (typeof body.paused !== "boolean") {
    return c.json({ success: false, error: "paused must be boolean" }, 400);
  }
  opsAuditScheduler.setPaused(body.paused);
  return c.json({ success: true, status: opsAuditScheduler.getStatus() });
});

// ─── Alert Reminder Endpoints ──────────────────────────────
// `mop reminder add|list|cancel` talks to these. See src/alertReminders.ts.
registerAlertReminderRoutes(app, {
  store: alertReminderStore,
  scheduler: alertReminderScheduler,
});

// ─── PM Cadence Endpoints ─────────────────────────────────
// MoP-owned recurring PM tasks:
// - heartbeat: `[scheduled-task | 3h heartbeat | HH:MM]`
// - morning-brief: `/morning-brief`
app.post("/hourly-receipt", async (c) => {
  try {
    const body = await c.req.json() as { ts?: unknown; receipt?: unknown; bucket?: unknown };
    const bucket = typeof body.bucket === "string" ? body.bucket : undefined;
    if (typeof body.ts !== "string" || typeof body.receipt !== "string" || !handoffHourlyReceipt(db, body.ts, body.receipt, Date.now(), bucket)) {
      return c.json({ error: "invalid hourly receipt" }, 400);
    }
    void hourlyReminderTick();
    return c.json({ ok: true });
  } catch { return c.json({ error: "hourly receipt unavailable" }, 503); }
});

// Lane acceptance of the routine batch on the parent's existing receipt row (CTO REVISE ts 1795798363.328589).
// Body: { ts: <Alerts hourly parent ts>, bucket: <YYYY-MM-DD:HH from the Alerts post's routine_batch_file path> }.
app.post("/hourly-batch-accept", async (c) => {
  try {
    const body = await c.req.json() as { ts?: unknown; bucket?: unknown };
    const result = acceptHourlyBatch(db, body.ts, body.bucket);
    if (result.ok && !result.already) db.logEvent(0, "hourly_batch_accepted", null, null, { ts: result.ts, batch: result.batch });
    return c.json(result, result.ok ? 200 : 409);
  } catch { return c.json({ ok: false, reason: "unavailable" }, 503); }
});

app.get("/pm-cadence/status", (c) => {
  return c.json(pmCadenceScheduler.getStatus());
});

app.post("/pm-cadence/run", async (c) => {
  let body: { task?: string } = {};
  try {
    body = (await c.req.json()) as { task?: string };
  } catch {
    return c.json({ success: false, error: "Body must be JSON: { task: 'heartbeat'|'morning-brief' }" }, 400);
  }
  if (body.task !== "heartbeat" && body.task !== "morning-brief" && body.task !== "hourly-heartbeat" && body.task !== "growth-daily" && body.task !== "lifecycle-email" && body.task !== "daily-pm-restart" && body.task !== "rtb-split-update" && body.task !== "founder-dev-post") {
    return c.json({ success: false, error: "task must be 'heartbeat', 'morning-brief', 'hourly-heartbeat', 'growth-daily', 'lifecycle-email', 'daily-pm-restart', 'rtb-split-update' or 'founder-dev-post'" }, 400);
  }
  const result = await pmCadenceScheduler.runManual(body.task);
  return c.json({ success: true, result, status: pmCadenceScheduler.getStatus() });
});

app.post("/pm-cadence/pause", async (c) => {
  let body: { paused?: boolean; task?: string } = {};
  try {
    body = (await c.req.json()) as { paused?: boolean; task?: string };
  } catch {
    return c.json({ success: false, error: "Body must be JSON: { paused: boolean, task?: 'heartbeat'|'morning-brief' }" }, 400);
  }
  if (typeof body.paused !== "boolean") {
    return c.json({ success: false, error: "paused must be boolean" }, 400);
  }
  if (body.task !== undefined && body.task !== "heartbeat" && body.task !== "morning-brief" && body.task !== "hourly-heartbeat" && body.task !== "growth-daily" && body.task !== "lifecycle-email" && body.task !== "daily-pm-restart" && body.task !== "rtb-split-update" && body.task !== "founder-dev-post") {
    return c.json({ success: false, error: "task must be 'heartbeat', 'morning-brief', 'hourly-heartbeat', 'growth-daily', 'lifecycle-email', 'daily-pm-restart', 'rtb-split-update' or 'founder-dev-post' when provided" }, 400);
  }
  pmCadenceScheduler.setPaused(body.paused, body.task);
  return c.json({ success: true, status: pmCadenceScheduler.getStatus() });
});

// ─── P0 Escalation Watch Endpoints ───────────────────────────
app.get("/p0-escalation-watch/status", (c) => {
  return c.json(p0EscalationWatcher.getStatus());
});

app.post("/p0-escalation-watch/run", async (c) => {
  const result = await p0EscalationWatcher.tick("manual");
  return c.json({ success: true, result, status: p0EscalationWatcher.getStatus() });
});

/** Receive hook from a specific slot */
app.post("/hooks/slot/:slotNum", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) {
    return c.json({ error: "Invalid slot number" }, 400);
  }
  const slotNum = slotParse.data;

  let body: unknown;
  try {
    body = await c.req.json();
  } catch {
    return c.json({ error: "Invalid JSON" }, 400);
  }

  const payloadParse = hookPayloadSchema.safeParse(body);
  if (!payloadParse.success) {
    // Log invalid payloads for debugging but still return 200
    // to avoid Claude Code retrying or showing errors
    db.logEvent(slotNum, "invalid_payload", null, null, {
      raw: body,
      errors: payloadParse.error.issues,
    });
    return c.json({});
  }

  const payload = normalizePayload(payloadParse.data);

  // Native work/boot hooks invalidate an older Stop writer even if the
  // separate compatibility /pm-status start notification is delayed or lost.
  if (slotNum === 0 && (payload.type === "UserPromptSubmit" || payload.type === "PreToolUse" || payload.type === "SessionStart")) {
    pmClearDrainGeneration += 1;
  }

  // Process the hook event
  if (payload.type === "UserPromptSubmit" && payload.session_id?.trim()) {
    db.startAgentTurn(slotNum, payload.session_id);
  } else if (payload.type === "PreToolUse" || payload.type === "PostToolUse") {
    db.touchMeaningfulWork(slotNum, payload.session_id);
  }
  const response = await processor.process(slotNum, payload,
    (c as unknown as { get(key: string): PmExitStopPin | undefined }).get("pmExitStopPin"));
  // Gated dev slots finish a turn only on the allowed Stop (mop_stop_allowed).
  // A raw Stop used to mark the turn idle before the slot hook's block decision,
  // and the 500ms quiet check then dispatched /exit. PM and ungated slots are
  // unchanged. SessionEnd still closes the named turn. CTO ts 1794274758.572099.
  const gatedRawStop = isGatedDevSlot(slotNum) && payload.type === "Stop" && payload.mop_stop_allowed !== true;
  if (!gatedRawStop && (payload.type === "Stop" || payload.type === "SessionEnd") && payload.session_id?.trim()) {
    db.finishAgentTurn(slotNum, payload.session_id);
  }

  // Return hook response — Claude Code uses this to modify behavior
  return c.json(response);
});

/** Get all slot statuses */
app.get("/slots", (c) => {
  const slots = db.getAllSlots().map((s) => ({
    ...s,
    ...(isDecommissionedSlot(s.slot) ? { status: "decommissioned", decommissioned: true } : { decommissioned: false }),
    api_stall: stuckDetector.getApiStallStatus(s.slot),
  }));
  return c.json({ slots, lane_events: readLaneEvents(db) });
});

/** Read-only: resolve the issue MoP assigned for a PR (pr, then branch). */
app.get("/issue-for-pr", (c) => {
  const repo = c.req.query("repo") || configuredProjectionRepository();
  const prRaw = c.req.query("pr");
  const pr = prRaw && /^\d+$/.test(prRaw) ? Number(prRaw) : null;
  const branch = c.req.query("branch")?.trim() || null;
  if (pr === null && branch === null) {
    return c.json({ error: "pr or branch required" }, 400);
  }
  return c.json({ repo, pr, branch, ...db.resolveIssueForPr(String(repo), pr, branch) });
});

/** Get a single slot's status */
app.get("/slots/:slotNum", (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) {
    return c.json({ error: "Invalid slot number" }, 400);
  }

  const slot = db.getSlot(slotParse.data);
  if (!slot) {
    return c.json({ error: "Slot not found" }, 404);
  }

  return c.json(isDecommissionedSlot(slot.slot) ? { ...slot, status: "decommissioned", decommissioned: true } : { ...slot, decommissioned: false });
});

/** Set or clear Do Not Disturb on a slot (REST parity for mop_set_dnd).
 * Same code path and audits as the former MCP direct-DB tool: free-slot
 * rejection, updateSlot, dnd_enabled/disabled events. No second writer. */
app.post("/slots/:slotNum/dnd", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) {
    return c.json({ error: "Invalid slot number" }, 400);
  }
  const slot = slotParse.data;
  if (slot < 1 || slot > DEFAULT_DEV_SLOT_COUNT) {
    return c.json({ error: "DND applies to dev slots 1-8" }, 400);
  }
  let body: { dnd?: boolean } = {};
  try {
    body = await c.req.json();
  } catch {
    body = {};
  }
  if (typeof body.dnd !== "boolean") {
    return c.json({ error: "Missing 'dnd' boolean field" }, 400);
  }
  const current = db.getSlot(slot);
  if (body.dnd && current && !current.occupied) {
    db.updateSlot(slot, { dnd: false });
    db.logEvent(slot, "dnd_free_slot_rejected", null, null, {
      requested: true,
      reason: "free_slot_cannot_be_dnd",
    });
    return c.json({ ok: true, slot, dnd: false, reason: "free_slot_cannot_be_dnd" });
  }
  db.updateSlot(slot, { dnd: body.dnd });
  db.logEvent(slot, body.dnd ? "dnd_enabled" : "dnd_disabled", null, null, {});
  return c.json({ ok: true, slot, dnd: body.dnd });
});

/**
 * PM-only arming opens the pm_save_handoff `exit` obligation after the route
 * commits; re-arming or disabling resolves the replaced request's own row.
 * Never blocks the request outcome (rule 50: fail open).
 */
app.use("/exit-pending", async (c, next) => {
  if (c.req.method !== "POST") return next();
  const previous = {
    requestedAt: db.getConfig(PM_EXIT_HANDOFF_REQUESTED_AT_KEY) || "",
    obligationId: db.getConfig(PM_EXIT_HANDOFF_OBLIGATION_KEY) || null,
  };
  const previousTerminal = readPmExitTerminal(db);
  await next();
  if (previousTerminal && !readPmExitTerminal(db)) {
    void resolvePmExitTerminalRow(pmExitHandoffOps, previousTerminal,
      `PM exit episode ${previousTerminal.episode} re-armed by its owner (recovery)`).catch(() => false);
  }
  const current = db.getConfig(PM_EXIT_HANDOFF_REQUESTED_AT_KEY) || "";
  if (previous.requestedAt && previous.requestedAt !== current) {
    void resolveSupersededPmExitHandoff(pmExitHandoffOps, previous,
      `pm_save_handoff exit for ${previous.requestedAt} superseded by a new exit-pending request`).catch(() => false);
  }
  if (current && current !== previous.requestedAt) {
    await ensurePmExitHandoffObligation(db, pmExitHandoffOps).catch(() => null);
  }
});

/** Read-only owner probes for the conditional PM RSS arm (never mutate, never gate input). */
const pmRssArmProbes: PmRssArmProbes = {
  pendingMaintenance: () => pendingPMMaintenance(db),
  boundaryHeld: () => pmSoftBoundary.isHeld(),
};

/** Set or clear the exit_pending flag (REST parity for mop_set_exit_pending). */
app.post("/exit-pending", async (c) => {
  let body: { enabled?: boolean; dev_only?: boolean; pm_only?: boolean; with_devs?: boolean; continuation_prompt?: string; recover_episode?: unknown; reason?: unknown;
    condition?: unknown; rss_bytes?: unknown; threshold_bytes?: unknown } = {};
  try {
    body = await c.req.json();
  } catch {
    body = {};
  }
  // Conditional PM Claude RSS arm (hourly heartbeat). The owner check and the arm
  // below are ONE synchronous step: with_devs is refused for this condition, so the
  // dev-session probe loop (the only await after this point) is never entered.
  // Any existing owner state is preserved with a 409 and zero mutation.
  const rssArm = body.condition === undefined ? null : evaluatePmRssArm(db, body, pmRssArmProbes);
  if (rssArm && !rssArm.ok) {
    db.logEvent(0, "pm_rss_arm_refused", null, null, {
      reason: rssArm.reason, owner: rssArm.owner, rss_bytes: typeof body.rss_bytes === "number" ? body.rss_bytes : null,
    });
    return c.json({ ok: false, armed: false, reason: rssArm.reason, error: rssArm.error, owner: rssArm.owner }, rssArm.status);
  }
  // A refused (zero-effect) PM exit terminal no longer blocks a pm_rss arm (Rajiv C0ALZJHGE49 thread 1796373985.404299,
  // "fix it now": the stranded 4 Dec restart): the new arm supersedes it below, and inherits the terminal's retained
  // continuation when the arm carries none, so the handoff resume point is not lost. Synchronous: no await here.
  if (rssArm?.ok && body.continuation_prompt === undefined) {
    try {
      const refused = JSON.parse(db.getConfig("pm_exit_terminal") || "null") as { continuation_prompt?: unknown } | null;
      if (refused && typeof refused.continuation_prompt === "string") body.continuation_prompt = refused.continuation_prompt;
    } catch { /* unreadable terminal: arm without an inherited continuation */ }
  }
  // Same-owner recovery edge for a refused (zero-effect) PM exit terminal
  // (CTO REVISE ts 1793756803.183959): re-arm THAT episode's PM-only restart
  // with its retained continuation. A fresh handoff save is required again.
  let recovered: string | null = null;
  if (body.recover_episode !== undefined) {
    let terminal: { episode?: unknown; continuation_prompt?: unknown } | null = null;
    try { terminal = JSON.parse(db.getConfig("pm_exit_terminal") || "null"); } catch { terminal = null; }
    if (typeof body.recover_episode !== "string" || body.enabled !== true || body.pm_only !== true) {
      return c.json({ error: "recover_episode requires enabled:true and pm_only:true" }, 400);
    }
    if (!terminal || terminal.episode !== body.recover_episode) {
      return c.json({ error: "recover_episode does not match the refused PM exit terminal" }, 409);
    }
    if (body.continuation_prompt === undefined && typeof terminal.continuation_prompt === "string") {
      body.continuation_prompt = terminal.continuation_prompt;
    }
    recovered = body.recover_episode;
  }
  if (typeof body.enabled !== "boolean") {
    return c.json({ error: "Missing 'enabled' boolean field" }, 400);
  }
  if (body.dev_only !== undefined && typeof body.dev_only !== "boolean") {
    return c.json({ error: "Invalid 'dev_only' boolean field" }, 400);
  }
  if (body.pm_only !== undefined && typeof body.pm_only !== "boolean") {
    return c.json({ error: "Invalid 'pm_only' boolean field" }, 400);
  }
  if (body.pm_only && body.dev_only) {
    return c.json({ error: "pm_only and dev_only are mutually exclusive" }, 400);
  }
  if (body.with_devs !== undefined && (typeof body.with_devs !== "boolean" || (body.with_devs && !body.pm_only))) {
    return c.json({ error: "with_devs requires pm_only and must be a boolean" }, 400);
  }
  if (body.continuation_prompt !== undefined && (typeof body.continuation_prompt !== "string" || !body.pm_only)) {
    return c.json({ error: "continuation_prompt requires pm_only and must be a string" }, 400);
  }
  if (recovered) {
    // CTO REVISE ts 1793757734.688709: recovery applies only while the typed
    // refused terminal AND the current exit state agree on the SAME ended
    // episode. Any newer, different or pending episode: 409, zero mutation.
    let terminal: { episode?: unknown; outcome?: unknown } | null = null;
    try { terminal = JSON.parse(db.getConfig("pm_exit_terminal") || "null"); } catch { terminal = null; }
    const current = db.getExitStatus();
    if (!terminal || terminal.outcome !== "refused_pre_effect" || terminal.episode !== recovered
        || current.episode !== recovered || current.pending || !current.pm_only
        || current.continuation_delivery !== "exit_refused") {
      return c.json({ error: "recover_episode is not the current refused PM exit episode" }, 409);
    }
  }
  // REST PM-only arming requires the saved handoff (resume point) only.
  // with_devs (04:00 occurrence, obligation 30559): the SAME episode also arms
  // the dev slots. Only ACTIVE non-DND dev sessions belong to it (CTO ts
  // 1793889129.015359 and REVISE ts 1794018596.287469; S5-S8 decommissioned per
  // S111). The running-agent probe happens BEFORE arming; the arm, the
  // exemptions and each slot's arm-time session/epoch are then written with no
  // await in between, so no Stop can act on an unbound slot. A DND slot, a slot
  // with no running agent or no known session can never be this occurrence's
  // exit: it is exempted (consumed) instead of holding the episode pending.
  const withDevs = body.enabled === true && body.pm_only === true && body.with_devs === true;
  const running = new Map<number, boolean>();
  if (withDevs) {
    for (const slot of devSlots(DEFAULT_DEV_SLOT_COUNT)) {
      const command = await healthChecker.getPaneCommandPublic(slot).catch(() => null);
      running.set(slot, !!command && (SLOT_AGENT_COMMANDS.has(command) || /^\d+\.\d+\.\d+$/.test(command)));
    }
  }
  const previousEpisode = db.getExitStatus();
  db.setExitPending(body.enabled, body.dev_only === true, body.pm_only === true, body.continuation_prompt, body.pm_only === true,
    withDevs);
  if (withDevs) {
    const armed = db.getExitStatus().episode ?? "";
    for (const slot of devSlots(DEFAULT_DEV_SLOT_COUNT)) {
      const row = db.getSlot(slot);
      const session = db.latestSessionId(slot);
      const reason = row?.dnd ? "dnd" : !running.get(slot) ? "no_running_agent" : !session ? "session_unknown" : null;
      if (reason) {
        db.retainExitSlot(slot, reason);
        db.logEvent(slot, "exit_pending_slot_exempt", null, null, { episode: armed, reason });
      } else {
        db.recordExitArm(slot, armed, session, row?.assignment_epoch ?? null);
      }
    }
  }
  // A new PM-only episode supersedes any refused terminal (its record stays in the event log).
  if (body.enabled && body.pm_only) db.setConfig("pm_exit_terminal", "");
  db.logEvent(0, body.enabled ? "exit_pending_enabled" : "exit_pending_disabled", null, null, {
    reason: body.enabled ? "PM set exit_pending — slots will /exit at next idle" : "PM cleared exit_pending flag",
    // An explicit supersede reason is recorded as such, never as completion.
    ...(typeof body.reason === "string" && body.reason.trim() ? {
      supersede_reason: body.reason.slice(0, 500), superseded_episode: previousEpisode.episode,
      superseded_pending: previousEpisode.pending, superseded_cycled: previousEpisode.cycled,
    } : {}),
    ...(recovered ? { recovered_episode: recovered, via: "same_owner_recovery" } : {}),
    ...(rssArm ? { source: PM_RSS_ARM_CONDITION, rss_bytes: rssArm.rss_bytes, threshold_bytes: rssArm.threshold_bytes } : {}),
  });
  return c.json({ ok: true, enabled: body.enabled, status: db.getExitStatus(), ...(rssArm ? { conditional: PM_RSS_ARM_CONDITION } : {}) });
});

/** Exit-pending status (REST parity for mop_exit_status). */
/**
 * PM restart launch config (Rajiv DM D0AMF0XE6TS thread 1794015303.639509,
 * ts 1794018254.090169: "for direct claude, it has to use launch-pm.sh").
 * `launcher`: cliproxy (default) | direct, passed as `launch-pm.sh --via <launcher>`;
 * `model`: opus (default) | deepseek (cliproxy only) | a claude-* id.
 * Takes effect at the NEXT PM restart; never restarts, holds or gates the PM.
 */
app.get("/pm-launch-config", (c) => c.json(pmLaunchPlan(db)));

app.post("/pm-launch-config", async (c) => {
  let body: { launcher?: unknown; model?: unknown } = {};
  try { body = await c.req.json(); } catch { body = {}; }
  if (body.launcher === undefined && body.model === undefined) {
    return c.json({ error: "Provide 'launcher' (cliproxy|direct) and/or 'model'" }, 400);
  }
  if (body.launcher !== undefined && body.launcher !== "cliproxy" && body.launcher !== "direct") {
    return c.json({ error: "Invalid 'launcher': expected cliproxy or direct" }, 400);
  }
  if (body.model !== undefined && (typeof body.model !== "string" || !/^[A-Za-z0-9._-]{1,64}$/.test(body.model))) {
    return c.json({ error: "Invalid 'model'" }, 400);
  }
  if (typeof body.launcher === "string") db.setConfig(PM_LAUNCHER_CONFIG_KEY, body.launcher);
  if (typeof body.model === "string") db.setConfig(PM_MODEL_CONFIG_KEY, body.model);
  const plan = pmLaunchPlan(db);
  db.logEvent(0, "pm_launch_config_set", null, null, {
    launcher: body.launcher ?? null, model: body.model ?? null, command: plan.command,
  });
  return c.json({ ok: true, ...plan, effective: "next PM restart" });
});

app.get("/exit-status", (c) => {
  return c.json(db.getExitStatus());
});

/** The PM obligations Stop hook uses this instead of running unrelated validators during a PM exit. */
app.post("/pm-exit-obligation-stop", async (c) => {
  const body: unknown = await c.req.json().catch(() => null);
  const session = body && typeof body === "object" && "session_id" in body ? body.session_id : null;
  return c.json(drainPmExitStop(db, pmExitHandoffOps, session, pmExitHandoffFresh));
});

/** Capture live pane output (REST parity for mop_capture_output).
 * Same server-side relay path and task projection; no MCP direct relay. */
app.get("/slots/:slotNum/capture", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) {
    return c.json({ error: "Invalid slot number" }, 400);
  }
  const slot = slotParse.data;
  if (slot < 1 || slot > DEFAULT_DEV_SLOT_COUNT) {
    return c.json({ error: "Capture applies to dev slots 1-8" }, 400);
  }
  const rawLines = c.req.query("lines") ?? "30";
  const parsed = parseInt(rawLines, 10);
  const lines = Number.isFinite(parsed) ? Math.min(200, Math.max(5, parsed)) : 30;
  const { output, activity } = await relay.captureOutput(slot, lines);
  const slotState = db.getSlot(slot);
  return c.json({ slot, activity, output, task: slotState?.task ?? null });
});

type ClearRequestBody = {
  source?: string;
  clear_existing_pending?: boolean;
  terminal_only?: boolean;
  /**
   * Optional prompt to inject into slot 0 (PM) once its SessionStart
   * source=clear acknowledgement lands. Purely additive: when absent, the
   * response and every clear code path below are byte-for-byte identical to
   * before this field existed.
   */
  resume_prompt?: string;
};

/**
 * Persist an optional `resume_prompt` for slot 0 BEFORE the actual /clear
 * command is sent (durability requirement), then arm the bounded fallback
 * poll. No-op — and no response-shape change — when `resume_prompt` is
 * absent/blank or slot 0 is not among `targetSlots`.
 */
function armResumePromptIfRequested(
  targetSlots: number[],
  body: ClearRequestBody,
  source: string,
): boolean {
  const resumePrompt = typeof body.resume_prompt === "string" ? body.resume_prompt.trim() : "";
  if (!resumePrompt || !targetSlots.includes(PM_SLOT)) return false;

  const baselineEventId = latestSessionStartEventId(db, PM_SLOT);
  db.setResumePrompt(PM_SLOT, resumePrompt);
  db.logEvent(PM_SLOT, "resume_prompt_persisted", null, null, {
    name: "PM",
    via: source,
    chars: resumePrompt.length,
  });
  armResumePromptFallback(PM_SLOT, baselineEventId, source);
  return true;
}

/** Clear one slot, PM, or all slots through MoP logging. */
app.post("/slots/:slotNum/clear", async (c) => {
  const targetSlots = normalizeClearTarget(c.req.param("slotNum"));
  if (!targetSlots) {
    return c.json({ error: "slotNum must be an integer from 0 through 6, pm, or all" }, 400);
  }

  let body: ClearRequestBody = {};
  try {
    body = await c.req.json();
  } catch {
    body = {};
  }

  const source = body.source ?? "http_clear_endpoint";
  const resumePromptArmed = armResumePromptIfRequested(targetSlots, body, source);
  const results = await clearSlotsThroughMopHttp(targetSlots, {
    clearExistingPendingForTargets: body.clear_existing_pending ?? false,
    source,
    terminalOnly: body.terminal_only ?? false,
  });
  return c.json({
    ok: true,
    source,
    results,
    ...(resumePromptArmed ? { resume_prompt: "armed" } : {}),
  });
});

/** Clear endpoint that accepts {slot:"pm"|"all"|"0"..}. */
app.post("/clear", async (c) => {
  let body: ClearRequestBody & { slot?: string } = {};
  try {
    body = await c.req.json();
  } catch {
    body = {};
  }

  const targetSlots = normalizeClearTarget(body.slot ?? "all");
  if (!targetSlots) {
    return c.json({ error: "slot must be an integer from 0 through 6, pm, or all" }, 400);
  }

  const source = body.source ?? "http_clear_endpoint";
  const resumePromptArmed = armResumePromptIfRequested(targetSlots, body, source);
  const results = await clearSlotsThroughMopHttp(targetSlots, {
    clearExistingPendingForTargets: body.clear_existing_pending ?? false,
    source,
    terminalOnly: body.terminal_only ?? false,
  });
  return c.json({
    ok: true,
    source,
    results,
    ...(resumePromptArmed ? { resume_prompt: "armed" } : {}),
  });
});

/** Get event log (optionally filtered by slot) */
app.get("/events", (c) => {
  const slot = c.req.query("slot")
    ? parseInt(c.req.query("slot")!, 10)
    : undefined;
  const limit = parseInt(c.req.query("limit") ?? "50", 10);
  const eventType = c.req.query("type") ?? undefined;

  const events = db.getEvents(slot, limit, eventType);
  return c.json({ events, count: events.length });
});

/** Get recent activity (last N minutes) */
app.get("/activity", (c) => {
  const minutes = parseInt(c.req.query("minutes") ?? "60", 10);
  const events = db.getRecentActivity(minutes);
  return c.json({ events, count: events.length });
});

/**
 * Review status endpoint — unforgeable gate for PR creation hooks.
 *
 * Checks MoP's event log for actual Skill invocations (codex-app-code-review,
 * zen-code-review, etc.) matching the issue number. Slots cannot forge these
 * entries — only real tool invocations logged by MoP hooks create them.
 *
 * Used by: block-direct-pr-create.sh hook (curl http://localhost:3100/review-status/ISSUE)
 *
 * Query params:
 *   window - minutes to search back (default 60)
 *
 * Debug log: /tmp/mop-review-status-debug.log
 */
app.get("/review-status/:issueNumber", (c) => {
  const issueNumber = parseInt(c.req.param("issueNumber"), 10);
  if (isNaN(issueNumber)) {
    return c.json({ error: "Invalid issue number" }, 400);
  }

  const window = parseInt(c.req.query("window") ?? "60", 10);
  const result = db.findReviewEvent(issueNumber, window);

  // Debug log for traceability (Rajiv directive 2026-04-02)
  const debugLine = `${new Date().toISOString()} | /review-status/${issueNumber} | window=${window}m | found=${result.found} | method=${result.method} | slot=${result.slot} | ts=${result.timestamp}\n`;
  try {
    void appendFile("/tmp/mop-review-status-debug.log", debugLine).catch(() => undefined);
  } catch { /* ignore log errors */ }

  return c.json({
    issueNumber,
    reviewed: result.found,
    method: result.method,
    timestamp: result.timestamp,
    slot: result.slot,
    details: result.details,
    windowMinutes: window,
  });
});

/** Update slot state (for PM to manage slots) */
app.patch("/slots/:slotNum", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) {
    return c.json({ error: "Invalid slot number" }, 400);
  }

  const updates = await c.req.json() as Record<string, unknown>;
  const identityFields = assignmentIdentityPatchFields(updates);
  if (identityFields.length > 0) {
    return c.json({
      success: false,
      conflict: true,
      error: "assignment identity must use the guarded assign/release endpoints",
      reason: "assignment_identity_patch_refused",
      identity_fields: identityFields,
    }, 409);
  }
  const current = db.getSlot(slotParse.data);
  if (updates?.dnd === true && current && !current.occupied) {
    updates.dnd = false;
    db.logEvent(slotParse.data, "dnd_free_slot_rejected", null, null, {
      requested: true,
      surface: "rest_patch",
      reason: "free_slot_cannot_be_dnd",
    });
  }
  db.updateSlot(slotParse.data, updates);

  const updated = db.getSlot(slotParse.data);
  return c.json(updated);
});

const abandonTurnBodySchema = z.object({
  turn_id: z.string().trim().min(1).max(128),
  reason: z.string().trim().min(1).max(500),
  actor: z.string().trim().min(1).max(64),
});

/**
 * Canonically abandon one stale agent turn whose owning session is gone
 * (e.g. pane relaunched under a new session, so no Stop hook can arrive).
 * Clears exactly the named turn through the same transition as a normal Stop;
 * assignment identity, epochs, DND, sessions, and checkouts are untouched.
 * A replacement turn, a fresh turn, or an indeterminate turn is refused;
 * repeating an already-cleared turn id is idempotent.
 */
app.post("/slots/:slotNum/abandon-turn", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) {
    return c.json({ error: "Invalid slot number" }, 400);
  }
  let body: unknown;
  try {
    body = await c.req.json();
  } catch {
    return c.json({ ok: false, conflict: true, reason: "body_invalid", idempotent: false }, 400);
  }
  const parsed = abandonTurnBodySchema.safeParse(body);
  if (!parsed.success) {
    return c.json({ ok: false, conflict: true, reason: "body_invalid", idempotent: false }, 400);
  }
  const result = db.abandonTurn(
    slotParse.data,
    parsed.data.turn_id,
    parsed.data.reason,
    parsed.data.actor,
  );
  if (result.ok) {
    return c.json({ ...result, slot: slotParse.data, turn_id: parsed.data.turn_id });
  }
  return c.json({ ...result, slot: slotParse.data }, 409);
});

/** Assign a slot through the guarded PM authority route. */
/**
 * Session clear for the atomic new-issue assignment boundary.
 *
 * Sends `/clear` through the one existing send path regardless of occupancy:
 * assignment onto an occupied slot implicitly releases it first, so the
 * clear is never gated on "free". The outcome is recorded by the caller and
 * never refuses. (The standalone `/slots/:n/clear` HTTP route keeps its own
 * occupied guard; only the assignment boundary uses this.)
 *
 * The readiness wait after a successful clear send is event-driven (bounded
 * poll on SessionStart source=clear via sessionStartClearWait.ts) instead of
 * a blind sleep — this used to leave `deliverTaskFile`'s downstream paste
 * racing the slot's actual session restart. The wait never turns a
 * successful clear into a refusal (timeout just proceeds), so the
 * `{ ok, reason, detail? }` response contract is unchanged.
 */
async function clearSlotForAssignment(
  slotNum: number,
  pin?: OperationPin,
): Promise<{ ok: boolean; reason: string; detail?: string }> {
  return clearSlotForAssignmentWithReadyWait(slotNum, {
    clearPendingClear: (slot) => db.clearPendingClear(slot),
    getBaselineEventId: (slot) => latestSessionStartEventId(db, slot),
    sendClear: (slot) => pin
      ? sendPinnedClear(slot, pin, "mop_assign_slot_new_issue")
      : sendDevSlotClearViaMopSendPath(slot, "mop_assign_slot_new_issue"),
    logSlotCleared: (slot) =>
      db.logEvent(slot, "slot_cleared", null, null, {
        cleared_at: new Date().toISOString(),
        immediate: true,
        via: "mop_assign_slot_new_issue",
        delivery: "mop_send_to_slot",
      }),
    waitForReady: (slot, baselineEventId) =>
      waitForSessionStartClearOnDb(db, slot, baselineEventId, {
        timeoutMs: ASSIGNMENT_CLEAR_READY_TIMEOUT_MS,
        pollMs: ASSIGNMENT_CLEAR_READY_POLL_MS,
      }),
    logReadyWait: (slot, result) =>
      db.logEvent(slot, "assignment_clear_ready_wait", null, null, {
        ready: result.ready,
        waited_ms: result.waitedMs,
        event_id: result.eventId,
        timeout_ms: ASSIGNMENT_CLEAR_READY_TIMEOUT_MS,
        via: "mop_assign_slot_new_issue",
      }),
  });
}

/**
 * Literal task delivery through the existing message-slot/file-send path.
 *
 * This is the same pinned-pane paste + post-send verification the `/send`
 * route performs; it exists as a named function so the assignment boundary can
 * require a verified delivery receipt instead of trusting a dispatch.
 */
async function deliverTaskFileForAssignment(
  slotNum: number,
  filePath: string,
  pin?: OperationPin,
): Promise<{ verified: boolean; receipt: Record<string, unknown>; reason?: string }> {
  const identity = await verifyPaneIdentity(slotNum);
  if (!identity.ok) {
    return {
      verified: false,
      reason: "pane_identity_mismatch",
      receipt: { slot: slotNum, verified: false, detail: identity.detail },
    };
  }
  const paneTarget = identity.snapshot.paneId;
  if (pin && paneTarget !== pin.paneId) {
    return {
      verified: false,
      reason: "operation_drift",
      receipt: { slot: slotNum, verified: false, detail: `drift:pane@pre_delivery ${pin.paneId}->${paneTarget}` },
    };
  }
  let filePayload: Buffer;
  try {
    filePayload = await readFile(filePath);
  } catch {
    return {
      verified: false,
      reason: "task_file_unreadable",
      receipt: { slot: slotNum, pane: paneTarget, verified: false, file: filePath },
    };
  }
  let deliveryPath = filePath;
  if (filePayload.byteLength > ASSIGNMENT_INLINE_TASK_MAX_BYTES) {
    try {
      const archiveDirectory = "/tmp/pm-delivered-archive";
      await mkdir(archiveDirectory, { recursive: true, mode: 0o700 });
      const sourceName = basename(filePath).replace(/[^A-Za-z0-9._-]/g, "-").slice(0, 120) || "task.md";
      deliveryPath = join(
        archiveDirectory,
        `mop-assignment-s${slotNum}-${Date.now()}-${randomUUID()}-${sourceName}`,
      );
      await writeFile(deliveryPath, filePayload, { flag: "wx", mode: 0o600 });
    } catch {
      return {
        verified: false,
        reason: "task_file_archive_failed",
        receipt: { slot: slotNum, pane: paneTarget, task_bytes: filePayload.byteLength, verified: false },
      };
    }
  }
  const packet = buildAssignmentTaskPacket(deliveryPath, filePayload);
  if (pin) {
    // Pinned path (CTO REVISE d15f074): the fence runs inside the send lock
    // immediately before the paste and the Enter, after the composer wait.
    const sent = await pinnedGuardedSend({
      relay,
      slot: slotNum,
      paneId: pin.paneId,
      text: packet.payload.toString("utf8"),
      fence: slotOperationFence(slotNum, pin),
      requireIdle: true,
      bracketedPaste: true,
      sleep,
    });
    const receipt = {
      slot: slotNum,
      pane: pin.paneId,
      mode: packet.mode,
      bytes: packet.taskBytes,
      sha256: packet.taskSha256,
      outcome: sent.outcome,
      verified: sent.outcome === "delivered",
    };
    return sent.outcome === "delivered"
      ? { verified: true, receipt }
      : { verified: false, reason: `${sent.outcome}:${sent.reason}`, receipt };
  }
  const paste = await pastePayloadWithTmuxBuffer(slotNum, paneTarget, packet.payload, {
    source: packet.mode === "file_ref" ? "file_ref" : "file",
    label: filePath,
    requireEmptyComposerBeforePaste: true,
    bracketedPaste: true,
  });
  const verify = paste.verify;
  if (!verify.ok) {
    return {
      verified: false,
      reason: verify.reason ?? "session_delivery_unverified",
      receipt: {
        slot: slotNum,
        pane: paneTarget,
        mode: packet.mode,
        task_bytes: packet.taskBytes,
        task_sha256: packet.taskSha256,
        message_bytes: paste.bytes,
        chunks: paste.chunks,
        verified: false,
      },
    };
  }
  return {
    verified: true,
    receipt: {
      slot: slotNum,
      pane: paneTarget,
      mode: packet.mode,
      bytes: packet.taskBytes,
      sha256: packet.taskSha256,
      message_bytes: paste.bytes,
      chunks: paste.chunks,
      chunkSize: paste.chunkSize,
      verified: true,
    },
  };
}

registerAssignmentRoute(app, db, issueProjection);

// ─── Atomic assignment effect (mop-assign-slot) ───────────────────────
// One durable operation performs clear (new_issue), ownership commit, literal
// delivery, and the dual readback.  Ownership is always committed before
// delivery; a delivery failure leaves a named recoverable state and never
// rolls ownership back implicitly.
registerAssignmentEffectRoutes(app, {
  db,
  clearSlot: (slotNum, pin) => clearSlotForAssignment(slotNum, pin),
  deliverTaskFile: (slotNum, filePath, pin) => deliverTaskFileForAssignment(slotNum, filePath, pin),
  // Best-effort Ctrl-C through the same relay seam the wedge-interrupt
  // route uses. Audited, never refusing.
  // Interrupt-before-clear: Escape, then C-c, verify pane idle AND turn row
  // inactive. ok=false fails the assignment closed before any clear.
  interruptTurn: async (slotNum) => {
    const r = await interruptSlotBeforeClear(slotNum, "mop_assign_slot");
    return {
      ok: r.ok,
      reason: r.ok ? `${r.reason}${r.steps.length ? `;${r.steps.join(";")}` : ""}` : `${r.reason};${r.detail ?? ""}`,
      pin: r.pin,
    };
  },
  observePane: (slotNum) => observeSlotPane(slotNum),
  readSession: (slotNum) => slotSessionToken(slotNum),
  // Read-only dirty/clean observation for the audit row. The worktree is
  // never reset by an assignment.
  observeWorktree: async (slotNum) => {
    const identity = runtimeIdentity(slotNum);
    if (!identity) {
      return { clean: null, detail: "no_runtime_identity" };
    }
    try {
      const observed = await observeCheckout(identity.checkoutPath);
      return {
        clean: observed.clean,
        detail: observed.checkout_path,
      };
    } catch (error) {
      return {
        clean: null,
        detail: `observe_threw:${error instanceof Error ? error.message.split("\n")[0].slice(0, 160) : String(error).slice(0, 160)}`,
      };
    }
  },
  // Canonical issue-side label projection: the assign-effect boundary
  // projects onAssigned (and onReleased for a displaced prior lane) only
  // after ownership and delivery both succeed. Failures are recorded,
  // never refuse.
  issueProjection,
});

registerFamily2Routes(app, {
  db,
  nativeSlotRelease,
  family2ReleaseEffectAdapter,
  clearPlanApprovalTimer: (slot) => processor.clearPlanApprovalTimer(slot),
});

// ─── Interrupt Turn (server-verified wedge escape: Ctrl-C only) ────────
// Trust model: identity pins in the body, every eligibility conjunct from
// server-owned state (slot row, pinned pane identity, live pane snapshot,
// live checkout HEAD/branch, stored meaningful-work timestamps). No caller
// attestation is trusted, and queued input alone never sanctions a wedge.
registerWedgeInterruptRoute(app, {
  db,
  verifyPaneIdentity: (slotNum) => verifyPaneIdentity(slotNum),
  captureSnapshot: (paneId) => capturePaneSnapshot(paneId),
  observeCheckout: (checkoutPath) => readCheckoutMovement(checkoutPath),
  sendInterruptKey: (slotNum) => relay.sendToSlotAsync(slotNum, WEDGE_INTERRUPT_KEY, true, true),
  nowMs: () => Date.now(),
});

// ─── Respawn Slot (MoP-orchestrated /exit → launch → continue) ────────

/**
 * Orchestrate a slot respawn — /exit at idle, wait for shell, launch script, wait for claude, inject continue.
 * Replaces slot-side respawn.sh. Suppresses crash notifications via healthChecker.markPmInitiatedRespawn.
 *
 * POST /slots/:slotNum/respawn { continue_session?: boolean, model?: "opus"|"sonnet"|"kimi"|"glm" }
 *
 * Rajiv directive 2026-04-05: "we need to change the respawn behaviour. it should be a MoP command.
 * MoP should inject /exit at idle. then the start command at zsh prompt and inject continue when it
 * is back up. also not send slot crash events to pm."
 *
 * Rajiv directive 2026-04-16: "update the respawn command to accept the model". When `model` is
 * supplied, we inject it as the first positional arg to launch-slot-N.sh — the launch script's
 * shared lib (launch-slot-lib.sh) parses `[model] [--continue|--fresh]` in any order and switches
 * the env vars accordingly (Max subscription for opus/sonnet, Moonshot proxy for kimi, Z.AI for glm).
 */
const ALLOWED_MODELS = new Set(["opus", "sonnet", "kimi", "kimi26", "glm", "gpt55"]);

app.post("/slots/:slotNum/respawn", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) return c.json({ error: "Invalid slot number" }, 400);

  const slotNum = slotParse.data;
  if (isDecommissionedSlot(slotNum)) return c.json({ error: "slot_decommissioned", reason: "slot_decommissioned" }, 409);
  const body = await c.req.json().catch(() => ({}));
  const continueSession = body.continue_session !== false; // default true
  const model: string | undefined = typeof body.model === "string" ? body.model : undefined;
  if (model !== undefined && !ALLOWED_MODELS.has(model)) {
    return c.json({
      error: `Invalid model '${model}'. Expected one of: opus, sonnet, kimi, kimi26, glm, gpt55`,
    }, 400);
  }
  const restartCmd = RESTART_COMMANDS[slotNum];

  if (!restartCmd) {
    return c.json({ error: `No restart command configured for slot ${slotNum}` }, 500);
  }

  const identity = await verifyPaneIdentity(slotNum);
  if (!identity.ok) {
    return c.json({
      error: `Refused respawn for slot ${slotNum}: ${identity.detail}`,
      reason: "pane_identity_mismatch",
    }, 409);
  }
  // Keep the verified immutable pane id for every respawn step. The numeric
  // slot address is only a lookup key and may be rebound by tmux reindexing.
  const paneTarget = identity.snapshot.paneId;

  // Guard: don't allow concurrent respawns on the same slot.
  if (healthChecker.isPmInitiatedRespawn(slotNum)) {
    return c.json({ error: `Slot ${slotNum} respawn already in progress` }, 409);
  }

  // Guard: slot must be idle before we send /exit. Avoid killing in-flight work.
  // No force bypass: a wedged turn escapes via POST /slots/:slotNum/interrupt-turn
  // (Ctrl-C only, server-verified evidence). Respawn runs only at genuine idle.
  const slotState = db.getSlot(slotNum);
  // The turn record this relaunch inherits. A boot timeout can leave it active
  // forever (its owning session never emits Stop/SessionEnd), so the respawn
  // result below is conditional on that exact turn actually settling.
  const preRespawnTurnId = slotState?.active_turn_id ?? null;
  const originalSession = respawnSessionAt(db, slotNum, identity.snapshot.currentPath);
  // Stop clears active_turn_id/state; prompt history must never restore eligibility.
  const preRespawnWorkToken = respawnWorkToken(db, slotNum);
  const assignmentFence = () => {
    if (slotNum === 0) {
      return pmSoftBoundary.isHeld() && pmSoftBoundary.isSafe()
        && respawnWorkToken(db, 0) === preRespawnWorkToken ? null : "slot_busy_respawn_refused";
    }
    const row = db.getSlot(slotNum);
    if (!row || !slotState || (["assignment_epoch", "issue", "repository_id", "branch_ref", "occupied"] as const)
        .some(key => row[key] !== slotState[key])) return "respawn_assignment_drift";
    if (row.active_turn_state !== "inactive" || row.active_turn_id !== preRespawnTurnId
        || respawnWorkToken(db, slotNum) !== preRespawnWorkToken
        || (row.occupied && !row.idle)) return "slot_busy_respawn_refused";
    return null;
  };
  const sessionFence = (session: string | null) => assignmentFence()
    ?? (respawnSessionAt(db, slotNum, identity.snapshot.currentPath) !== session ? "respawn_session_drift" : null);

  const readPinnedCommand = async () => {
    const command = await healthChecker.getPaneCommandPublic(slotNum);
    const current = await verifyPaneIdentity(slotNum);
    return current.ok && current.snapshot.paneId === paneTarget
      && current.snapshot.currentPath === identity.snapshot.currentPath ? command : null;
  };
  if (slotState && slotState.occupied && !slotState.idle) {
    return c.json({
      error: `Slot ${slotNum} is busy (not idle): its row holds active turn ${slotState.active_turn_id ?? "<none>"} `
        + `(state ${slotState.active_turn_state}). Wait for idle before respawning. `
        + idlePromptStaleTurnRemediation(slotNum, slotState.active_turn_id),
      reason: "slot_busy_respawn_refused",
      active_turn_id: slotState.active_turn_id ?? null,
      active_turn_state: slotState.active_turn_state,
      remediation: WEDGED_BUSY_REMEDIATION,
      stale_turn_remediation: idlePromptStaleTurnRemediation(slotNum, slotState.active_turn_id),
    }, 409);
  }

  const steps: Array<{ step: string; elapsed_ms: number; detail?: string }> = [];
  const startTime = Date.now();
  const recordStep = (step: string, detail?: string) => {
    steps.push({ step, elapsed_ms: Date.now() - startTime, detail });
  };

  // Mark as PM-initiated to suppress crash notifications.
  let respawnCompleted = false;
  let markedByThisRespawn = false;

  try {
    // Step 1: Inject /exit into the Claude Code session.
    try {
      const exit = await deliverRespawnExit({
        db, relay, slot: slotNum, pane: identity.snapshot, verifyPaneIdentity,
        request: body.idle_request as RespawnWhenIdleRequest | undefined,
        pmMaintenanceFence: slotNum === 0 ? () => sessionFence(originalSession) : undefined,
        beforeEffect: () => {
          if (healthChecker.isPmInitiatedRespawn(slotNum)) return "slot_busy_respawn_refused";
          healthChecker.markPmInitiatedRespawn(slotNum);
          markedByThisRespawn = true;
          recordStep("marked_pm_initiated");
          return null;
        },
      });
      // /exit can remove the TUI before its composer-clear readback. A single
      // Enter was attempted for submit_unconfirmed; the existing shell wait
      // below must prove that exit before ANY launch effect. Enter is retried at
      // most once, and only while the exact /exit is still buffered.
      if (exit.outcome !== "delivered" && !(exit.outcome === "uncertain" && exit.reason === "submit_unconfirmed")) {
        if (exit.reason === "respawn_already_satisfied") return c.json({ success: true, already_satisfied: true });
        return c.json({ error: "Respawn /exit was not confirmed", reason: exit.outcome === "uncertain"
          ? "respawn_exit_uncertain" : exit.reason, steps }, exit.outcome === "uncertain" ? 500 : 409);
      }
      recordStep("sent_exit");
    } catch (err) {
      healthChecker.clearPmInitiatedRespawn(slotNum);
      return c.json({
        error: `Failed to send /exit to slot ${slotNum}`,
        detail: String(err),
        steps,
      }, 500);
    }

    // Step 2: Wait for claude to actually exit (pane command transitions to shell).
    const exitTimeout = 20_000;
    const exitDeadline = Date.now() + exitTimeout;
    let exited = false;
    while (Date.now() < exitDeadline) {
      await sleep(500);
      const cmd = await readPinnedCommand();
      if (cmd && SHELL_COMMANDS.has(cmd)) {
        exited = true;
        recordStep("claude_exited", `shell=${cmd}`);
        break;
      }
    }
    if (!exited) {
      healthChecker.clearPmInitiatedRespawn(slotNum);
      return c.json({
        error: `Claude did not exit after /exit (waited ${exitTimeout}ms)`,
        reason: "respawn_exit_uncertain",
        steps,
      }, 504);
    }

    // Step 3: Send the launch script at the zsh prompt.
    // RESTART_COMMANDS[slot] looks like `bash /abs/path/launch-slot-N.sh --continue`.
    // Rebuild as `bash /abs/path/launch-slot-N.sh [model] [--continue]` so the slot's
    // shared launcher lib can switch env vars based on the model arg.
    // PM (slot 0): the single launcher with an explicit --via from MoP config
    // (pm_launcher), so this respawn can never go direct (or proxy) silently;
    // a requested model becomes --model, never a positional prompt argument.
    const baseCmd = slotNum === 0
      ? pmFreshLaunchCommand(model ?? pmConfiguredModel(db), pmConfiguredLauncher(db))
      : restartCmd.replace(" --continue", "");
    const parts = [baseCmd];
    if (model && slotNum !== 0) parts.push(model);
    if (continueSession) parts.push("--continue");
    const launchCmd = parts.join(" ");
    const launchEventId = db.getEvents(slotNum, 1)[0]?.id ?? 0;
    try {
      const launchRefusal = await withSlotSendLock(slotNum, async () => {
        for (const key of ["text", "Enter"]) {
          const current = await verifyPaneIdentity(slotNum);
          if (!current.ok || current.snapshot.paneId !== paneTarget
              || current.snapshot.currentPath !== identity.snapshot.currentPath) return "pane_identity_mismatch";
          const cmd = await readPinnedCommand();
          if (!cmd || !SHELL_COMMANDS.has(cmd)) return "respawn_shell_changed";
          const refusal = sessionFence(originalSession);
          if (refusal) return refusal;
          // No await between the caller fence and either effect; same send lock.
          await execShell(key === "text"
            ? `tmux send-keys -l -t ${paneTarget} '${launchCmd}'`
            : `tmux send-keys -t ${paneTarget} Enter`, { timeout: 10_000 });
        }
        return null;
      });
      if (launchRefusal) return c.json({ error: "Launch suppressed after /exit", reason: launchRefusal, steps }, 409);
      recordStep("sent_launch_cmd", launchCmd);
    } catch (err) {
      healthChecker.clearPmInitiatedRespawn(slotNum);
      return c.json({
        error: `Failed to send launch command to slot ${slotNum}`,
        detail: String(err),
        steps,
      }, 500);
    }

    // Step 4: Wait for the agent to boot (pane command back to an agent TUI:
    // "claude" or "omp"). omp does not use the literal "continue" prompt below;
    // its launcher resumes via the --continue flag.
    const bootTimeout = 60_000;
    const bootDeadline = Date.now() + bootTimeout;
    let booted = false;
    let bootCommand = "";
    while (Date.now() < bootDeadline) {
      await sleep(500);
      const cmd = await readPinnedCommand();
      if (cmd && SLOT_AGENT_COMMANDS.has(cmd)) {
        booted = true;
        bootCommand = cmd;
        recordStep("agent_booted", `cmd=${cmd}`);
        break;
      }
    }
    if (!booted) {
      healthChecker.clearPmInitiatedRespawn(slotNum);
      return c.json({
        error: `Agent did not boot after launch command (waited ${bootTimeout}ms)`,
        steps,
      }, 504);
    }

    // Bind to this boot's hook before settling: a successor cannot inherit continue.
    const bootEvent = db.getEvents(slotNum, 100, "SessionStart").reverse().find(event => event.id > launchEventId);
    let bootSession: string | null = null;
    if (bootEvent) {
      try {
        const p = JSON.parse(bootEvent.payload);
        if ((p.source === "startup" || p.source === "resume") && p.cwd === identity.snapshot.currentPath
            && typeof p.session_id === "string" && p.session_id.trim()) bootSession = p.session_id;
      } catch { /* No trustworthy boot binding: suppress continuation. */ }
    }
    await sleep(2_000);
    // PM's checkpoint sends its persisted resume prompt through the held MoP
    // queue after boot acknowledgement; never inject an unfenced extra turn.
    if (slotNum !== 0 && continueSession && bootCommand === "claude") {
      if (!bootSession) recordStep("continue_suppressed", "respawn_boot_session_unbound");
      else {
        const continueFence = () => sessionFence(bootSession)
          ?? (db.getEvents(slotNum, 1, "SessionStart")[0]?.id !== bootEvent?.id ? "respawn_session_drift" : null);
        const result = await relay.deliverGuardedToSlot(slotNum, "continue", {
          expectedPaneId: paneTarget,
          recheck: async () => {
            const early = continueFence();
            if (early) return early;
            const current = await verifyPaneIdentity(slotNum);
            if (!current.ok || current.snapshot.paneId !== paneTarget
                || current.snapshot.currentPath !== identity.snapshot.currentPath) return "pane_identity_mismatch";
            if (await relay.getSlotActivityState(slotNum, paneTarget) !== "idle") return "pane_not_idle";
            return continueFence();
          },
          finalCheck: continueFence,
        });
        recordStep(result.outcome === "delivered" ? "sent_continue" : "continue_suppressed",
          result.outcome === "delivered" ? undefined : result.reason);
      }
    }
    respawnCompleted = true;
  } finally {
    if (respawnCompleted) {
      // Seed the health-check cooldown before clearing the fence. Otherwise a
      // tick racing the post-launch shell/readback transition can launch the
      // same slot a second time and bypass the controlled respawn receipt.
      healthChecker.completePmInitiatedRespawn(slotNum);
      recordStep("completed_pm_initiated_with_cooldown");
    } else if (markedByThisRespawn) {
      healthChecker.clearPmInitiatedRespawn(slotNum);
      recordStep("cleared_pm_initiated_after_failure");
    }
  }

  const postRespawn = db.getSlot(slotNum);
  const persistence = evaluateRespawnTurnPersistence(preRespawnTurnId, postRespawn);
  if (persistence.persisted && persistence.turn_id) {
    db.logEvent(slotNum, "slot_respawn_turn_persisted", null, null, {
      turn_id: persistence.turn_id,
      duration_ms: Date.now() - startTime,
      steps: steps.map((s) => s.step),
    });
    return c.json({
      success: false,
      reason: "respawn_turn_persisted",
      error:
        `Slot ${slotNum} relaunched, but the pre-respawn hook turn ${persistence.turn_id} is still active; ` +
        "the respawn did not settle it.",
      slot: postRespawn ?? null,
      turn_id: persistence.turn_id,
      duration_ms: Date.now() - startTime,
      steps,
      remediation: respawnTurnPersistenceRemedy(slotNum, persistence.turn_id),
    }, 409);
  }

  db.logEvent(slotNum, "slot_respawned", null, null, {
    continue_session: continueSession,
    model: model ?? null,
    duration_ms: Date.now() - startTime,
    steps: steps.map((s) => s.step),
    settled_turn_id: preRespawnTurnId,
  });

  return c.json({
    success: true,
    slot: slotNum,
    continue_session: continueSession,
    model: model ?? null,
    duration_ms: Date.now() - startTime,
    settled_turn_id: preRespawnTurnId,
    steps,
  });
});

// ─── Respawn When Idle (one-shot --continue respawn at next natural idle) ──
const respawnWhenIdleDeps = {
  db,
  devSlots: devSlots(DEFAULT_DEV_SLOT_COUNT),
  verifyPaneIdentity,
  getSlotActivityState: (slot: number, paneId: string) => relay.getSlotActivityState(slot, paneId),
  respawn: async (slot: number, request: RespawnWhenIdleRequest) => {
    const res = await app.request(`/slots/${slot}/respawn`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ continue_session: true, idle_request: request }),
    });
    const body = await res.json().catch(() => ({}));
    return { status: res.status, body };
  },
  injectToPM: (text: string) => relay.injectToPM(text),
};
registerRespawnWhenIdleRoutes(app, respawnWhenIdleDeps);
const respawnWhenIdleTicker = createRespawnWhenIdleTicker(respawnWhenIdleDeps);
let respawnWhenIdleTicking = false;
const respawnWhenIdleTimer = setInterval(() => {
  if (respawnWhenIdleTicking) return;
  respawnWhenIdleTicking = true;
  void respawnWhenIdleTicker.tick().finally(() => {
    respawnWhenIdleTicking = false;
  });
}, RESPAWN_WHEN_IDLE_TICK_MS);

// ─── Send Command to Slot (Single Gateway) ─────────────

/**
 * Send a command or file content to a dev slot. ALL slot communication
 * goes through this endpoint — send-to-slot.sh calls this instead of
 * tmux directly.
 *
 * If the command is "2" and the slot is awaiting plan approval, this
 * internally routes to the approve-plan handler (with Codex gate).
 *
 * POST /slots/:slotNum/send { command: string, file?: string, force?: boolean }
 *
 * Rajiv directive 2026-03-20: "route all tmux commands through MoP.
 * the send to slot 2 should trigger plan approval internally."
 */
/**
 * Verify pane exists and return a snapshot of recent content for delivery
 * verification. Returns null if the pane doesn't exist or tmux is unreachable.
 */
/**
 * Read the live checkout HEAD/branch for the wedge-interrupt movement leg.
 * Read-only git probes against the already identity-verified slot checkout.
 * Returns null when the checkout cannot be inspected: indeterminate, never
 * "no movement".
 */
async function readCheckoutMovement(
  checkoutPath: string,
): Promise<{ head: string | null; branch: string | null } | null> {
  try {
    const headOut = await execShell(`git -C ${shellEscape(checkoutPath)} rev-parse HEAD`, { timeout: 3_000 });
    const branchOut = await execShell(`git -C ${shellEscape(checkoutPath)} rev-parse --abbrev-ref HEAD`, {
      timeout: 3_000,
    });
    const headSha = headOut.stdout.trim();
    const branchName = branchOut.stdout.trim();
    return {
      head: /^[0-9a-f]{40}$/i.test(headSha) ? headSha : null,
      branch: branchName && branchName !== "HEAD" ? branchName : null,
    };
  } catch {
    return null;
  }
}

/**
 * Claude Code restores an interrupted turn's prompt into the composer. On a
 * release/reassign interrupt that restored text is stale (the lane is being
 * freed), and leaving it there shows up as a "buffered input" that can merge
 * with the next delivery. Wait briefly for the restore, then C-u until the
 * composer reads empty. Bounded; never presses Enter.
 */
async function clearComposerResidueAfterReleaseInterrupt(
  slotNum: number,
  pinnedPaneId?: string,
  fence: OperationFence = () => null,
): Promise<string> {
  const address = pinnedPaneId ?? paneAddress(slotNum);
  return pinnedComposerCleanup({
    slot: slotNum,
    capture: () => capturePaneSnapshot(address),
    modeRefused: async () => (await readPaneInputModeRefusal(address)) !== null,
    sendCtrlU: async () => {
      await execShell(`tmux send-keys -t ${address} C-u`, { timeout: 10_000 });
    },
    fence,
    sleep,
  });
}

async function capturePaneSnapshot(paneAddress: string, joinWrapped = false): Promise<string | null> {
  try {
    // -J joins terminal wraps back into logical lines. The notice quote is
    // exact, so a wrapped capture would never equal the side-agent block.
    const flags = joinWrapped ? "-J -p" : "-p";
    const result = await execShell(`tmux capture-pane -t ${paneAddress} ${flags}`, { timeout: 5000 });
    return result.stdout;
  } catch {
    return null;
  }
}

async function readPaneInputModeRefusal(paneAddress: string): Promise<PaneInputModeRefusalReason | null> {
  try {
    const result = await execShell(
      `tmux display-message -p -t ${shellEscape(paneAddress)} '#{pane_in_mode}'`,
      { timeout: 3000 },
    );
    return paneInputModeRefusalReason(result.stdout);
  } catch {
    return "pane_mode_unreadable";
  }
}

/**
 * Confirm a tmux pane address is live (session + window + pane exist).
 * `tmux list-panes -t <pane>` exits 0 only when the address resolves.
 */
async function paneExists(paneAddress: string): Promise<boolean> {
  return execShellOk(`tmux list-panes -t ${paneAddress}`, { timeout: 3000 });
}

function isPmControlCommand(command: string): boolean {
  return command.trim().startsWith("/");
}

function shellWords(input: string): string[] {
  const words: string[] = [];
  let current = "";
  let quote: string | null = null;
  let escaping = false;

  for (const ch of input) {
    if (escaping) {
      current += ch;
      escaping = false;
      continue;
    }
    if (ch === "\\" && quote !== "'") {
      escaping = true;
      continue;
    }
    if (quote) {
      if (ch === quote) {
        quote = null;
      } else {
        current += ch;
      }
      continue;
    }
    if (ch === "'" || ch === "\"") {
      quote = ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (current) {
        words.push(current);
        current = "";
      }
      continue;
    }
    current += ch;
  }

  if (current) {
    words.push(current);
  }
  return quote || escaping ? [] : words;
}

function parseMessageSlotWrapper(command: string): { targetSlot: number | null; file: string | null; sawMessageToken: boolean } | null {
  const words = shellWords(command.trim());
  const scriptIndex = words.findIndex((word) => /(^|\/)message-slot\.sh$/.test(word));
  if (scriptIndex < 0) {
    return null;
  }

  let targetSlot: number | null = null;
  let file: string | null = null;
  let sawMessageToken = false;
  const args = words.slice(scriptIndex + 1);

  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if ((arg === "--slot" || arg === "--to") && args[i + 1]) {
      targetSlot = Number(args[++i]);
      continue;
    }
    if (arg === "--file" && args[i + 1]) {
      file = args[++i];
      continue;
    }
    if (arg === "--force" || arg === "--wait" || arg === "--allow-command" || arg === "--dry-run") {
      continue;
    }
    if (arg === "--from" && args[i + 1]) {
      i++;
      continue;
    }
    if (!arg.startsWith("-") && targetSlot === null && /^[0-9]+$/.test(arg)) {
      targetSlot = Number(arg);
      continue;
    }
    if (!arg.startsWith("-")) {
      sawMessageToken = true;
    }
  }

  return { targetSlot, file, sawMessageToken };
}

/**
 * Verify keystrokes actually landed in the receiving pane after send.
 * Strategy: post-send pane content must DIFFER from pre-send (Enter cleared
 * input box, or text is now visible, or tool output appeared, or composer
 * scrolled). If the pane is byte-for-byte identical, tmux silently dropped
 * the keystrokes (dead/detached pane, or — worst case — the TUI is in a
 * state that ignores input). Either way: return failure.
 */
async function deliveryConfirmed(
  paneAddress: string,
  preSnapshot: string,
  submit?: SubmitCheckResult,
): Promise<{ ok: boolean; reason?: string }> {
  if (submit && submit.payloadSeen !== true) {
    return { ok: false, reason: "composer never showed the complete payload before Enter" };
  }
  if (submit && submit.payloadStable !== true) {
    return { ok: false, reason: "composer did not hold the complete payload steady before Enter" };
  }
  if (submit && (submit.enterPresses < 1 || submit.enterPresses > 2)) {
    return { ok: false, reason: "payload was not submitted exactly once" };
  }
  if (submit && submit.cleared !== true && submit.queued !== true) {
    return { ok: false, reason: "composer input still holds the prompt after Enter (buffered, not submitted)" };
  }
  const post = await capturePaneSnapshot(paneAddress);
  if (post === null) {
    return { ok: false, reason: "pane disappeared after send (capture-pane failed)" };
  }
  if (post === preSnapshot) {
    return { ok: false, reason: "post-send pane content identical to pre-send (keystrokes dropped)" };
  }
  return { ok: true };
}

function shellEscape(str: string): string {
  return `'${str.replace(/'/g, "'\\''")}'`;
}

function sendChunkSizeBytes(): number {
  const raw = process.env.MOP_SEND_BUFFER_CHUNK_BYTES;
  const parsed = raw ? Number.parseInt(raw, 10) : NaN;
  return Number.isFinite(parsed) && parsed >= 4096 ? parsed : 48 * 1024;
}

async function pastePayloadWithTmuxBuffer(
  slotNum: number,
  paneAddress: string,
  payload: Buffer,
  meta: {
    source: "command" | "file" | "file_ref";
    label: string;
    requireEmptyComposerBeforePaste?: boolean;
    bracketedPaste?: boolean;
    clearOwnedComposerOnRefusal?: boolean;
    activityPin?: OperationPin;
    ensureInsertMode?: boolean;
  },
): Promise<{
  chunks: number;
  bytes: number;
  chunkSize: number;
  submit: SubmitCheckResult;
  cleanup?: RefusedPasteCleanupResult;
  verify: { ok: boolean; reason?: string };
}> {
  return withSlotSendLock(slotNum, async () => {
    const checkActivityTarget = async (): Promise<void> => {
      if (!meta.activityPin) return;
      const drift = await fenceSlotOperation(slotNum, meta.activityPin, "activity_send");
      const activity = await relay.getSlotActivityState(slotNum, meta.activityPin.paneId);
      const lateDrift = slotOperationFence(slotNum, meta.activityPin)("activity_send");
      if (drift || lateDrift || activity !== "idle") throw new Error(drift ?? lateDrift ?? "activity_not_idle");
    };
    await checkActivityTarget();
    if (meta.ensureInsertMode) {
      await execShell(`tmux send-keys -t ${paneAddress} i`, { timeout: 5000 });
      await sleep(300);
      await checkActivityTarget();
    }
    const chunkSize = sendChunkSizeBytes();
    const bytes = payload.byteLength;
    const paneModeRefusal = await readPaneInputModeRefusal(paneAddress);
    if (paneModeRefusal) {
      db.logEvent(slotNum, "send_precheck_refused", null, null, {
        source: meta.source,
        bytes,
        reason: paneModeRefusal,
      });
      return {
        chunks: 0,
        bytes,
        chunkSize,
        submit: { payloadSeen: false, payloadStable: false, cleared: null, enterPresses: 0 },
        verify: { ok: false, reason: paneModeRefusal },
      };
    }

    const submitDwellMs = meta.requireEmptyComposerBeforePaste
      ? resolveAssignmentInjectEnterDelayMs()
      : INJECT_ENTER_DELAY_MS;
    let preSnapshot: string;
    if (meta.requireEmptyComposerBeforePaste) {
      const readiness = await waitForEmptyComposer({
        capture: () => capturePaneSnapshot(paneAddress),
        sleep,
      });
      if (!readiness.ready) {
        const reason = "composer did not remain empty and readable before paste";
        db.logEvent(slotNum, "send_precheck_refused", null, null, {
          source: meta.source,
          bytes,
          waited_ms: readiness.waitedMs,
          reason,
        });
        return {
          chunks: 0,
          bytes,
          chunkSize,
          submit: { payloadSeen: false, payloadStable: false, cleared: null, enterPresses: 0 },
          verify: { ok: false, reason },
        };
      }
      preSnapshot = readiness.snapshot;
    } else {
      preSnapshot = (await capturePaneSnapshot(paneAddress)) ?? "";
      // Stale collapsed-paste placeholders left by earlier refused sends would
      // block this delivery forever; clear them (C-u) before pasting.
      if (composerIsOnlyPastePlaceholders(composerText(preSnapshot))) {
        await checkActivityTarget();
        await execShell(`tmux send-keys -t ${paneAddress} C-u`, { timeout: 10_000 });
        db.logEvent(slotNum, "send_stale_placeholder_cleared", null, null, { source: meta.source });
        await sleep(300);
        preSnapshot = (await capturePaneSnapshot(paneAddress)) ?? "";
      }
    }
    // Refuse BEFORE any pasted byte when the composer already holds text (a
    // stale draft or an earlier refused send). The submit check never presses
    // Enter over a non-empty composer, so pasting would only append to it and
    // leave the pane worse (slot 6, 2026-10-19: three PM sends concatenated).
    // The one exception is not this path: You-should-know appends the exact
    // suffix (a blank line plus "process this") only after driveYskNotice
    // verified the side-agent quote (yskNoticeAppendException).
    const preComposer = composerText(preSnapshot);
    if (preComposer !== null && preComposer !== "") {
      const reason = "composer not empty before paste (stale draft or earlier refused send); nothing was pasted. "
        + `Empty it with POST /slots/${slotNum}/clear-composer (mop clear-composer --slot ${slotNum}), then resend`;
      db.logEvent(slotNum, "send_precheck_refused", null, null, {
        source: meta.source,
        bytes,
        composer_chars: preComposer.length,
        reason: "composer_not_empty",
      });
      return {
        chunks: 0,
        bytes,
        chunkSize,
        submit: { payloadSeen: false, payloadStable: false, cleared: null, enterPresses: 0 },
        verify: { ok: false, reason },
      };
    }
    const bracketedPaste = meta.bracketedPaste ?? shouldUseBracketedPaste(payload);
    const chunks = Math.max(1, Math.ceil(bytes / chunkSize));
    const bufName = `mop-send-${slotNum}-${Date.now()}`;

    db.logEvent(slotNum, "send_buffer_start", null, null, {
      source: meta.source,
      label: meta.label.slice(0, 200),
      bytes,
      chunkSize,
      chunks,
      paste: "buffer",
    });
    console.log(
      `[slots/send] slot=${slotNum} source=${meta.source} bytes=${bytes} chunks=${chunks} chunkSize=${chunkSize} paste=buffer`
    );

    for (let index = 0; index < chunks; index++) {
      const start = index * chunkSize;
      const end = Math.min(start + chunkSize, bytes);
      const tmpFile = `/tmp/mop-send-${slotNum}-${Date.now()}-${index + 1}-of-${chunks}.txt`;
      await writeFile(tmpFile, payload.subarray(start, end));
      try {
        await execShell(`tmux load-buffer -b ${shellEscape(bufName)} ${shellEscape(tmpFile)}`, { timeout: 10_000 });
        await checkActivityTarget();
        await execShell(
          `tmux paste-buffer${bracketedPaste ? " -p" : ""} -b ${shellEscape(bufName)} -t ${paneAddress} -d`,
          { timeout: 10_000 },
        );
        db.logEvent(slotNum, "send_buffer_chunk", null, null, {
          source: meta.source,
          chunk: index + 1,
          chunks,
          bytes: end - start,
        });
      } finally {
        await unlink(tmpFile).catch(() => undefined);
      }
      if (chunks > 1) {
        await sleep(150);
      }
    }

    const payloadText = payload.toString("utf8");
    const prePasteComposer = composerText(preSnapshot);
    let lastObservedComposer: string | null = null;
    const captureForSubmit = async (): Promise<string | null> => {
      const snapshot = await capturePaneSnapshot(paneAddress);
      lastObservedComposer = composerText(snapshot);
      return snapshot;
    };
    const submit = await submitWithComposerCheck(payloadText, {
      capture: captureForSubmit,
      pressSubmit: async () => {
        await checkActivityTarget();
        await execShell(`tmux send-keys -t ${paneAddress} Enter`, { timeout: 10_000 });
      },
      sleep,
      prePasteComposer,
      dwellMs: submitDwellMs,
    });
    // Enter pressed but the composer still holds the paste = never submitted.
    const unsubmitted = submit.enterPresses === 0
      || (submit.cleared === false && submit.queued !== true);
    const cleanup = meta.clearOwnedComposerOnRefusal && unsubmitted
      ? await clearOwnedRefusedPasteComposer(payloadText, {
          prePasteComposer,
          lastObservedComposer,
          enterPresses: 0,
          capture: captureForSubmit,
          clearComposer: async () => {
            if (await readPaneInputModeRefusal(paneAddress)) return false;
            await checkActivityTarget();
            await execShell(`tmux send-keys -t ${paneAddress} C-u`, { timeout: 10_000 });
            return true;
          },
          sleep,
        })
      : { attempted: false, cleared: false, reason: "enter_already_sent" as const };
    db.logEvent(slotNum, "send_submit_check", null, null, {
      source: meta.source,
      dwell_ms: submitDwellMs,
      payload_seen: submit.payloadSeen,
      payload_stable: submit.payloadStable,
      cleared: submit.cleared,
      enter_presses: submit.enterPresses,
    });
    if (cleanup && unsubmitted) {
      db.logEvent(slotNum, "send_refusal_composer_cleanup", null, null, {
        source: meta.source,
        pre_paste_composer_empty: prePasteComposer === "",
        cleanup_attempted: cleanup.attempted,
        composer_cleared: cleanup.cleared,
        reason: cleanup.reason,
      });
    }
    // Keep the pane lock through readback so another send cannot make this
    // delivery look successful by changing the same composer first.
    await sleep(600);
    const verify = await deliveryConfirmed(paneAddress, preSnapshot, submit);
    return { chunks, bytes, chunkSize, submit, cleanup, verify };
  });
}

/**
 * Sanctioned composer recovery for a dev slot: empties the input box (C-u
 * only; never Enter, Escape or Ctrl-C) after a refused or concatenated send
 * left text behind. Same pane-identity pin, send lock and active-slot gate as
 * /send. POST /slots/:slotNum/clear-composer { force?: boolean }
 */
app.post("/slots/:slotNum/clear-composer", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) return c.json({ error: "Invalid slot number" }, 400);
  const slotNum = slotParse.data;
  if (!isValidDevSlot(slotNum, config.slotCount)) {
    return c.json({ success: false, error: "clear-composer is only available for dev slots", reason: "not_a_dev_slot" }, 400);
  }
  const body = await c.req.json().catch(() => ({}));
  const force = body.force === true;

  const identity = await verifyPaneIdentity(slotNum);
  if (!identity.ok) {
    db.logEvent(slotNum, "clear_composer_refused", null, null, { reason: "pane_identity_mismatch", detail: identity.detail });
    return c.json({
      success: false,
      error: `Refused composer clear for slot ${slotNum}: ${identity.detail}`,
      reason: "pane_identity_mismatch",
    }, 409);
  }
  const paneTarget = identity.snapshot.paneId;
  // Pin the operation generation (pane id, checkout, hook session, epoch,
  // owner, turn) BEFORE queuing on the send lock; it is revalidated inside the
  // lock and immediately before each C-u. force bypasses activity, never this.
  const pinRow = slotRowWithSession(slotNum);
  if (!pinRow) {
    db.logEvent(slotNum, "clear_composer_refused", null, null, { reason: "drift:row_missing" });
    return c.json({ success: false, error: "Composer clear refused: slot row missing", reason: "drift:row_missing" }, 409);
  }
  const pin = pinFrom({ paneId: paneTarget, checkout: identity.snapshot.currentPath }, pinRow);
  const fenceDeps = {
    pin,
    force,
    observePane: () => observeSlotPane(slotNum),
    readRow: () => slotRowWithSession(slotNum),
    activity: () => relay.getSlotActivityState(slotNum, paneTarget),
  };
  if (!force) {
    let active = false;
    try {
      active = (await relay.getSlotActivityState(slotNum, paneTarget)) !== "idle";
    } catch {
      active = true;
    }
    if (active) {
      db.logEvent(slotNum, "clear_composer_refused", null, null, { reason: "slot_active_force_required" });
      return c.json({
        success: false,
        error: `Slot ${slotNum} is active and force=false. Pass force: true to clear the composer anyway, or wait for idle.`,
        reason: "slot_active_force_required",
      }, 409);
    }
  }
  const modeRefusal = await readPaneInputModeRefusal(paneTarget);
  if (modeRefusal) {
    db.logEvent(slotNum, "clear_composer_refused", null, null, { reason: modeRefusal });
    return c.json({ success: false, error: `Composer clear refused: ${modeRefusal}`, reason: modeRefusal }, 409);
  }

  const result = await withSlotSendLock(slotNum, async () => {
    // Revalidate once the lock is held: a queued request may be stale.
    const queuedDrift = await composerClearFence(fenceDeps, "clear_composer_lock");
    if (queuedDrift) {
      return { cleared: false, presses: 0, reason: "generation_fenced" as const, fenceReason: queuedDrift, beforeChars: 0 };
    }
    return clearComposerText({
      capture: () => capturePaneSnapshot(paneTarget),
      clearComposer: makeComposerClearKeyWriter({
        ...fenceDeps,
        inputModeRefusal: () => readPaneInputModeRefusal(paneTarget),
        sendKey: () => execShell(`tmux send-keys -t ${paneTarget} C-u`, { timeout: 10_000 }).then(() => undefined),
      }),
      sleep,
    });
  });
  db.logEvent(slotNum, "clear_composer", null, null, {
    cleared: result.cleared,
    presses: result.presses,
    reason: result.reason,
    fence_reason: result.fenceReason ?? null,
    before_chars: result.beforeChars,
    force,
    assignment_epoch: pin.epoch,
  });
  return c.json({
    success: result.cleared,
    slot: slotNum,
    cleared: result.cleared,
    presses: result.presses,
    reason: result.reason,
    ...(result.fenceReason ? { fence_reason: result.fenceReason } : {}),
    before_chars: result.beforeChars,
  }, result.cleared ? 200 : 409);
});

// ─── Keyed send custody ─────────────────────────────────
// A caller that loses the response (timeout, reset, crash) asks MoP instead of guessing.
// Custody is written durably BEFORE any pane I/O; only affirmative zero-effect outcomes may
// be retried; the key binds the payload and the recipient; "accepted" means the PM CLI
// recorded the prompt, not that tmux returned success. See src/sendCustody.ts and
// src/pmAcceptance.ts. 2026-11-07/08: four sends timed out during a 405 s event-loop
// stall (three pasted late, one never connected) and one later paste was reported
// verified but never reached the CLI.
const SEND_CUSTODY_RETENTION_MS = 14 * 24 * 60 * 60 * 1000;
const PM_ACCEPTANCE_TIMEOUT_MS = Math.max(1_000, parseInt(process.env.MOP_PM_ACCEPTANCE_TIMEOUT_MS ?? "15000", 10) || 15_000);
const sendCustody = new SendCustodyJournal({
  begin: (request, nowMs) => db.beginSendCustody(request, nowMs),
  finish: (scope, state, reason, nowMs) => db.finishSendCustody(scope, state, reason, nowMs),
  get: (scope) => db.getSendCustody(scope),
});

/**
 * The PM recipient a keyed send is pinned to: the immutable pane id, the session token (the id
 * of the newest SessionStart event) and the transcript path from THAT SessionStart event. A
 * delayed hook from an older session can never select another file, and a /clear, compact or
 * respawn changes the token.
 */
async function resolvePmPin(slotNum: number): Promise<PmPin | null> {
  const identity = await verifyPaneIdentity(slotNum).catch(() => null);
  if (!identity || !identity.ok) return null;
  const start = db.getEvents(slotNum, 1, "SessionStart")[0];
  let transcriptPath: string | null = null;
  if (start) {
    try {
      const path = (JSON.parse(start.payload) as { transcript_path?: unknown }).transcript_path;
      if (typeof path === "string" && path) transcriptPath = path;
    } catch {
      // No usable path: acceptance stays UNKNOWN.
    }
  }
  return { paneId: identity.snapshot.paneId, session: slotSessionToken(slotNum), transcriptPath };
}

registerSendCustody(app, {
  journal: sendCustody,
  ledger: new AcceptanceLedger(),
  parseSlot: (raw) => {
    const parsed = slotParamSchema.safeParse(raw);
    return parsed.success ? parsed.data : null;
  },
  customSlot: PM_SLOT,
  resolvePin: resolvePmPin,
  acceptanceTimeoutMs: PM_ACCEPTANCE_TIMEOUT_MS,
  logEvent: (slot, type, payload) => db.logEvent(slot, type, null, null, payload),
});

// CTO (agy) pane: separate pseudo-slot, routes and custody scope. Additive only (rule 50): nothing
// above or below changes the PM send path, the PM hook chain or any /slots/:n route.
const sendToCto = registerCtoRoutes(app, {
  journal: sendCustody,
  tracker: ctoTurnTracker,
  profile: agyProfileFromEnv(),
  config: () => loadCtoPaneConfig(),
  verify: () => verifyCtoPane(loadCtoPaneConfig()),
  capture: tmuxCapture,
  paste: tmuxPasteBuffer,
  submit: tmuxEnter,
  acceptanceTimeoutMs: PM_ACCEPTANCE_TIMEOUT_MS,
  logEvent: (slot, type, payload) => db.logEvent(slot, type, null, null, payload),
  // ONE alert per stuck injection key (CTO composer held unsent text 15+ min); fire-and-forget.
  alert: (text) => { execFile(join(homedir(), ".claude/scripts/slack-send.sh"), ["-c", "C0ALZJHGE49", text], { timeout: 15_000 }, () => undefined); },
});

app.post("/slots/:slotNum/send", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) return c.json({ error: "Invalid slot number" }, 400);

  const slotNum = slotParse.data;
  if (isDecommissionedSlot(slotNum)) return c.json({ success: false, reason: "slot_decommissioned" }, 409);
  const body = await c.req.json().catch(() => ({}));
  let command = body.command?.trim() || "";
  let filePath = body.file || "";
  const force = body.force === true;
  const raw = body.raw === true;
  const allowPmClear =
    slotNum === 0 &&
    body.allow_pm_clear === true &&
    command === "/clear";
  if (!command && !filePath) {
    return c.json({ error: "Missing 'command' or 'file' field" }, 400);
  }

  const identity = await verifyPaneIdentity(slotNum);
  if (!identity.ok) {
    db.logEvent(slotNum, "send_rejected_pane_identity", null, null, {
      reason: identity.reason,
      detail: identity.detail,
      address: paneAddress(slotNum),
    });
    return c.json({
      success: false,
      error: `Refused pane delivery for slot ${slotNum}: ${identity.detail}`,
      reason: "pane_identity_mismatch",
    }, 409);
  }
  // Pin all sends, pastes, retries, and post-send reads in this request to
  // the pane id captured by the one identity probe.
  const paneTarget = identity.snapshot.paneId;

  const messageSlotWrapper = command ? parseMessageSlotWrapper(command) : null;
  if (messageSlotWrapper) {
    if (messageSlotWrapper.targetSlot !== slotNum) {
      db.logEvent(slotNum, "send_rejected_message_slot_wrapper", null, null, {
        command: command.slice(0, 200),
        targetSlot: messageSlotWrapper.targetSlot,
        reason: "message_slot_wrapper_target_mismatch",
      });
      return c.json(
        {
          success: false,
          error: `Refused message-slot wrapper command for slot ${messageSlotWrapper.targetSlot ?? "unknown"} on /slots/${slotNum}/send. Execute message-slot.sh locally or call /slots/${messageSlotWrapper.targetSlot}/send.`,
          reason: "message_slot_wrapper_target_mismatch",
        },
        400,
      );
    }
    if (!messageSlotWrapper.file) {
      db.logEvent(slotNum, "send_rejected_message_slot_wrapper", null, null, {
        command: command.slice(0, 200),
        reason: messageSlotWrapper.sawMessageToken ? "message_slot_wrapper_inline_message_blocked" : "message_slot_wrapper_missing_file",
      });
      return c.json(
        {
          success: false,
          error: "Refused to paste message-slot.sh into a dev slot. Execute message-slot.sh locally; file-backed deliveries must use the file transport.",
          reason: messageSlotWrapper.sawMessageToken ? "message_slot_wrapper_inline_message_blocked" : "message_slot_wrapper_missing_file",
        },
        400,
      );
    }
    filePath = messageSlotWrapper.file;
    command = "";
    db.logEvent(slotNum, "send_converted_message_slot_wrapper", null, null, {
      file: filePath,
      reason: "message_slot_wrapper_file_transport",
    });
  }

  // Slot 0 is PM. Dev slots may send PM status text, but must not be able to
  // execute PM-pane slash commands such as /exit, /clear, or /compact.
  if (slotNum === 0 && isPmControlCommand(command) && !allowPmClear) {
    db.logEvent(slotNum, "send_rejected_pm_control_command", null, null, {
      command: command.slice(0, 200),
      force,
      reason: "pm_control_command_blocked",
    });
    return c.json(
      {
        success: false,
        error: "Refused PM-pane slash command. Use message-pm with a plain status body; hard blocks should start with ESCALATION:.",
        reason: "pm_control_command_blocked",
      },
      403,
    );
  }
  if (allowPmClear) {
    db.logEvent(slotNum, "send_allowed_pm_clear_control_command", null, null, {
      command,
      force,
      via: body.source ?? "unknown",
    });
    // The PM self-clear carries its original request id, PM turn generation
    // and hook session into the one serialized, pane-id-pinned writer.
    const requestedAt = typeof body.pm_clear_requested_at === "string" ? body.pm_clear_requested_at : "";
    const generation = typeof body.pm_clear_generation === "number" ? body.pm_clear_generation : Number.NaN;
    const sessionToken = typeof body.pm_session_token === "string" ? body.pm_session_token : "";
    if (!requestedAt || !Number.isInteger(generation) || !sessionToken) {
      db.logEvent(0, "pm_clear_write_refused", null, null, { stage: "route", reason: "pm_clear_authority_missing", zero_effect: true });
      return c.json({
        success: false,
        zero_effect: true,
        error: "PM clear refused: request id, PM turn generation and session are required.",
        reason: "pm_clear_authority_missing",
      }, 409);
    }
    const written = await pmSoftBoundary.withMaintenanceWriter(() => relay.writePMClearFenced({
      paneId: paneTarget,
      check: makePmClearWriteFence({
        db,
        requestedAt,
        generation,
        sessionToken,
        currentGeneration: () => pmClearDrainGeneration,
        currentSessionToken: () => slotSessionToken(0),
        idleProven: () => pmSoftBoundary.isSafe(),
      }),
    }));
    if (written.ok) {
      db.logEvent(0, "send_command", null, null, {
        command,
        force,
        paste: "buffer",
        submit: "Enter",
        verified: true,
        verification: "pm_clear_fenced_writer",
        requested_at: requestedAt,
        pane_id: paneTarget,
      });
      return c.json({ success: true, mode: "command", slot: 0, submit: "Enter", verification: "pm_clear_fenced_writer" });
    }
    return c.json({
      success: false,
      zero_effect: written.zeroEffect,
      error: `PM clear refused (${written.reason ?? "unknown"}).`,
      reason: written.busy ? "pm_busy_deferred" : written.reason ?? "pm_clear_refused",
    }, written.zeroEffect ? 409 : 502);
  }

  // ── GATE 1: pane existence ─────────────────────────────
  // tmux can have a dead/detached session. Catching this up-front prevents
  // false-success where send-keys silently fails. (Rajiv directive 2026-05-05)
  if (!(await paneExists(paneTarget))) {
    db.logEvent(slotNum, "send_error", null, null, {
      error: "pane does not exist",
      command: command.slice(0, 100),
      paneAddress: paneTarget,
    });
    return c.json(
      {
        success: false,
        error: `Pane ${paneTarget} does not exist (tmux session detached, or slot not booted). Run /slot-boot ${slotNum} or check tmux session.`,
        reason: "pane_not_found",
      },
      404,
    );
  }

  // Check DND
  const slotState = db.getSlot(slotNum);
  const activityGated = isValidDevSlot(slotNum, config.slotCount) && (!force || command.includes("/review-and-pr"));
  const activityRow = activityGated ? slotRowWithSession(slotNum) : null;
  if (activityGated && !activityRow) return c.json({ success: false, reason: "activity_identity_missing" }, 409);
  const activityPin = activityRow ? pinFrom({ paneId: paneTarget, checkout: identity.snapshot.currentPath }, activityRow) : undefined;
  if (slotState?.dnd && !force) {
    return c.json(
      {
        success: false,
        error: `Slot ${slotNum} is DND. Use force: true to override.`,
        reason: "dnd_no_force",
      },
      409,
    );
  }

  // Guard (moved server-side for REST-only): block /review-and-pr on an active slot.
  if (command.includes("/review-and-pr") && isValidDevSlot(slotNum, config.slotCount)) {
    let active = false;
    try {
      active = (await relay.getSlotActivityState(slotNum, paneTarget)) !== "idle";
    } catch {
      active = true;
    }
    if (active) {
      db.logEvent(slotNum, "send_rejected_review_active", null, null, {
        command: command.slice(0, 100),
        reason: "slot_active_review_blocked",
      });
      return c.json(
        {
          success: false,
          error: `Slot ${slotNum} is ACTIVE — cannot send /review-and-pr while processing. Wait for idle notification first.`,
          reason: "slot_active_review_blocked",
        },
        409,
      );
    }
  }

  // Raw key sequences (Escape, BTab, C-c) intentionally bypass mode detection.
  // Executed server-side so the MCP process never touches tmux directly.
  if (raw) {
    if (slotNum === 0) {
      db.logEvent(slotNum, "send_rejected_pm_raw", null, null, {
        command: command.slice(0, 200),
        raw,
        reason: "pm_raw_send_blocked",
      });
      return c.json(
        {
          success: false,
          error: "Refused raw send to PM pane (reason=pm_raw_send_blocked). Use message-pm with a plain message body.",
          reason: "pm_raw_send_blocked",
        },
        403,
      );
    }
    const ok = await relay.sendToSlotAsync(slotNum, command, force, true);
    db.logEvent(slotNum, "command_sent", null, null, { command: command.slice(0, 200), force, raw, success: ok, via: "http_send_raw" });
    if (ok) {
      return c.json({ success: true, slot: slotNum, command: command.slice(0, 100), via: "http_send_raw" });
    }
    return c.json({ success: false, error: `Slot ${slotNum} raw send failed (busy or pane unreachable).`, reason: "tmux_exec_error" }, 500);
  }

  if (slotState?.dnd && force) {
    db.logEvent(slotNum, "dnd_override", null, null, {
      command: command.slice(0, 200),
      reason: "force: true used to override DND",
    });
  }

  // ── GATE 2: force=false on active slot returns failure ─
  // Previous behavior: send-to-slot.sh waited up to 10s for idle, then
  // exited 1; the HTTP route ignored force on the active-slot dimension and
  // pasted regardless. Either path returned a misleading status to the
  // caller. New behavior: explicit force:false on an active slot is a
  // first-class failure with a clear reason. Callers must opt into queued
  // delivery by passing force:true (the new default).
  // (Rajiv directive 2026-05-05 21:31 IST — "should never return success
  // if message was not sent.")
  if (!force && isValidDevSlot(slotNum, config.slotCount)) {
    let active = false;
    try {
      active = (await relay.getSlotActivityState(slotNum, paneTarget)) !== "idle";
    } catch {
      active = true;
    }
    if (active) {
      db.logEvent(slotNum, "send_rejected_force_required", null, null, {
        command: command.slice(0, 100),
        force,
      });
      return c.json(
        {
          success: false,
          error: `Slot ${slotNum} is active and force=false. Pass force: true to deliver immediately, or wait for idle.`,
          reason: "slot_active_force_required",
        },
        409,
      );
    }
  }

  // ── GATE: If command is "2" and slot is awaiting plan approval → route to approve-plan
  if (command === "2") {
    const activity = slotState?.activity;
    if (activity === "awaiting_plan_approval") {
      db.logEvent(slotNum, "send_routed_to_approve_plan", null, null, { command, activity });
      // Internally call the approve-plan handler via fetch to localhost
      try {
        const approveRes = await fetch(`http://localhost:${config.httpPort}/slots/${slotNum}/approve-plan`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ option: "2" }),
        });
        const approveData = await approveRes.json() as Record<string, unknown>;
        return c.json(approveData, approveRes.status as 200 | 403 | 408);
      } catch (err: any) {
        return c.json({ success: false, error: `Approve-plan internal call failed: ${err.message?.slice(0, 200)}`, reason: "approve_plan_failed" }, 500);
      }
    }
    // If NOT awaiting plan approval, "2" is just a normal command — send it through
    db.logEvent(slotNum, "send_command_2_not_plan_approval", null, null, { activity });
  }

  if (slotNum > 0) {
    const paneModeRefusal = await readPaneInputModeRefusal(paneTarget);
    if (paneModeRefusal) {
      db.logEvent(slotNum, "send_precheck_refused", null, null, {
        source: filePath ? "file" : "command",
        reason: paneModeRefusal,
      });
      return c.json({
        success: false,
        error: `Send refused before pane input: ${paneModeRefusal}`,
        reason: paneModeRefusal,
      }, 409);
    }
  }

  try {
    if (filePath) {
      // File mode: load-buffer + paste-buffer, chunked when needed. No payload cap.
      const filePayload = await readFile(filePath);
      if (slotNum === 0) {
        // PM file deliveries use the shared submit path. It requires a booted
        // runtime; native Claude preserves its Enter composer behavior, while
        // OMP selects its busy-aware submit key.
        const submitted = await relay.submitToPM(filePayload.toString("utf8"), undefined, currentSendGuard());
        if (!submitted.ok) {
          // `ambiguous` means a paste was invoked before the failure: text may have reached the pane.
          return c.json({
            success: false,
            error: submitted.mergedAfterTimeout
              ? "PM send was attempted, but it may have joined the previous message. Do not retry automatically."
              : "PM pane file submit failed (tmux send-keys).",
            reason: submitted.mergedAfterTimeout ? "pm_inject_merged_after_timeout" : submitted.refused ? `pm_paste_refused_${submitted.refused}` : submitted.withheld ? `pm_submit_withheld_${submitted.withheld}` : submitted.ambiguous ? "pm_submit_outcome_ambiguous" : "tmux_exec_error",
            ambiguous: submitted.ambiguous === true,
            zero_effect: submitted.ambiguous !== true,
            submit: submitted.submitKey,
          }, submitted.ambiguous ? 502 : 500);
        }
        db.logEvent(slotNum, "send_file", null, null, {
          file: filePath,
          bytes: filePayload.byteLength,
          submit: submitted.submitKey,
          verified: !submitted.queued,
          queued: submitted.queued === true,
          verification: submitted.queued ? "durably_queued_until_agent_boot" : "submit_aware_receipt",
        });
        return c.json({
          success: true,
          mode: "file",
          slot: slotNum,
          submit: submitted.submitKey,
          verified: !submitted.queued,
          queued: submitted.queued === true,
          verification: submitted.queued ? "durably_queued_until_agent_boot" : "submit_aware_receipt",
          bytes: filePayload.byteLength,
        });
      }
      const paste = await pastePayloadWithTmuxBuffer(slotNum, paneTarget, filePayload, {
        source: "file",
        label: filePath,
        activityPin,
        clearOwnedComposerOnRefusal: true,
      });
      const verify = paste.verify;
      if (!verify.ok) {
        db.logEvent(slotNum, "send_unverified", null, null, {
          file: filePath,
          paste: "buffer",
          bytes: paste.bytes,
          chunks: paste.chunks,
          composer_cleanup: paste.cleanup,
          reason: verify.reason,
        });
        return c.json(
          {
            success: false,
            error: `Send dispatched but delivery not verified: ${verify.reason}`,
            composer_cleanup: paste.cleanup,
            reason: verify.reason === "pane_in_copy_mode" || verify.reason === "pane_mode_unreadable"
              ? verify.reason
              : "delivery_unverified",
          },
          502,
        );
      }
      db.logEvent(slotNum, "send_file", null, null, { file: filePath, paste: "buffer", bytes: paste.bytes, chunks: paste.chunks, chunkSize: paste.chunkSize });
      return c.json({ success: true, mode: "file", slot: slotNum, paste: "buffer", bytes: paste.bytes, chunks: paste.chunks });
    } else {
      // Command mode: detect INSERT/NORMAL, then always paste through tmux buffer.
      let output = "";
      try {
        const result = await execShell(`tmux capture-pane -t ${paneTarget} -p | tail -5`, { timeout: 5000 });
        output = result.stdout;
      } catch { output = ""; }

      const isInsert = /INSERT/.test(output);
      const isNormal = /NORMAL/.test(output);

      if (isNormal && !activityPin) {
        await execShell(`tmux send-keys -t ${paneTarget} i`, { timeout: 5000 });
        await sleep(300);
      }

      if (slotNum === 0) {
        // Slot 0 is the PM pane. Submit through the relay so it can verify the
        // runtime is booted and apply runtime-specific paste/submit semantics.
        const bytes = Buffer.byteLength(command, "utf8");
        const submitted = await relay.submitToPM(command, undefined, currentSendGuard());
        if (!submitted.ok) {
          db.logEvent(slotNum, "send_error", null, null, {
            error: "pm_submit_failed",
            command: command.slice(0, 200),
            submit: submitted.submitKey,
          });
          // `ambiguous` means a paste was invoked before the failure: text may have reached the pane.
          return c.json(
            {
              success: false,
              error: submitted.mergedAfterTimeout
                ? "PM send was attempted, but it may have joined the previous message. Do not retry automatically."
                : "PM pane submit failed (tmux send-keys).",
              reason: submitted.mergedAfterTimeout ? "pm_inject_merged_after_timeout" : submitted.refused ? `pm_paste_refused_${submitted.refused}` : submitted.withheld ? `pm_submit_withheld_${submitted.withheld}` : submitted.ambiguous ? "pm_submit_outcome_ambiguous" : "tmux_exec_error",
              ambiguous: submitted.ambiguous === true,
              zero_effect: submitted.ambiguous !== true,
            },
            submitted.ambiguous ? 502 : 500,
          );
        }
        db.logEvent(slotNum, "send_command", null, null, {
          command: command.slice(0, 200),
          force,
          mode: isInsert ? "insert" : isNormal ? "normal" : "unknown",
          paste: "buffer",
          submit: submitted.submitKey,
          verified: !submitted.queued,
          queued: submitted.queued === true,
          verification: submitted.queued ? "durably_queued_until_agent_boot" : "submit_aware_receipt",
          bytes,
          chunks: 1,
        });
        return c.json({
          success: true,
          mode: "command",
          slot: slotNum,
          paste: "buffer",
          submit: submitted.submitKey,
          verified: !submitted.queued,
          queued: submitted.queued === true,
          verification: submitted.queued ? "durably_queued_until_agent_boot" : "submit_aware_receipt",
          bytes,
          chunks: 1,
        });
      }

      const commandPayload = Buffer.from(command, "utf8");
      const paste = await pastePayloadWithTmuxBuffer(slotNum, paneTarget, commandPayload, {
        source: "command",
        label: command.slice(0, 200),
        activityPin,
        ensureInsertMode: isNormal && !!activityPin,
        clearOwnedComposerOnRefusal: true,
      });

      const verify = paste.verify;
      if (!verify.ok) {
        db.logEvent(slotNum, "send_unverified", null, null, {
          command: command.slice(0, 200),
          paste: "buffer",
          bytes: paste.bytes,
          chunks: paste.chunks,
          composer_cleanup: paste.cleanup,
          reason: verify.reason,
        });
        return c.json(
          {
            success: false,
            error: `Send dispatched but delivery not verified: ${verify.reason}`,
            composer_cleanup: paste.cleanup,
            reason: verify.reason === "pane_in_copy_mode" || verify.reason === "pane_mode_unreadable"
              ? verify.reason
              : "delivery_unverified",
          },
          502,
        );
      }

      db.logEvent(slotNum, "send_command", null, null, {
        command: command.slice(0, 200),
        force,
        mode: isInsert ? "insert" : isNormal ? "normal" : "unknown",
        paste: "buffer",
        bytes: paste.bytes,
        chunks: paste.chunks,
        chunkSize: paste.chunkSize,
      });
      return c.json({ success: true, mode: "command", slot: slotNum, paste: "buffer", bytes: paste.bytes, chunks: paste.chunks });
    }
  } catch (err: any) {
    db.logEvent(slotNum, "send_error", null, null, { error: err.message?.slice(0, 200), command: command.slice(0, 100) });
    return c.json(
      {
        success: false,
        error: `Send failed: ${err.message?.slice(0, 200)}`,
        reason: "tmux_exec_error",
      },
      500,
    );
  }
});

// ─── Plan Approval ──────────────────────────────────────

/**
 * Approve or reject a slot's plan. MoP handles sending the option
 * and verifying the slot becomes active (retries up to 3 times).
 *
 * For approvals (option "2"): verifies that MoP observed a real plan-review
 * tool event after plan-ready was sent. MoP DB events are authoritative here;
 * raw Codex session/transcript files are not used for approval proof.
 * (Constitutional Principle #1 enforcement)
 *
 * POST /slots/:slotNum/approve-plan { option: "2" | "4", comment?: string }
 */
app.post("/slots/:slotNum/approve-plan", async (c) => {
  const slotParse = slotParamSchema.safeParse(c.req.param("slotNum"));
  if (!slotParse.success) return c.json({ error: "Invalid slot number" }, 400);

  const slotNum = slotParse.data;
  if (isDecommissionedSlot(slotNum)) return c.json({ success: false, reason: "slot_decommissioned" }, 409);
  const body = await c.req.json().catch(() => ({}));
  const option = body.option || "2";
  const comment = body.comment || "";
  // skipCodexCheck removed — Codex gate is mandatory, no bypass. (Rajiv directive 2026-03-20)
  const MAX_RETRIES = 3;

  const identity = await verifyPaneIdentity(slotNum);
  if (!identity.ok) {
    return c.json({
      success: false,
      error: `Refused plan approval for slot ${slotNum}: ${identity.detail}`,
      reason: "pane_identity_mismatch",
    }, 409);
  }
  const paneTarget = identity.snapshot.paneId;
  const planRow = slotRowWithSession(slotNum);
  if (!planRow) return c.json({ success: false, reason: "activity_identity_missing" }, 409);
  const planPin = pinFrom({ paneId: paneTarget, checkout: identity.snapshot.currentPath }, planRow);
  const sendPlanKeys = async (keys: string): Promise<void> => {
    await withSlotSendLock(slotNum, async () => {
      const drift = await fenceSlotOperation(slotNum, planPin, "plan_choice");
      if (drift) throw new Error(drift);
      const lateDrift = slotOperationFence(slotNum, planPin)("plan_choice");
      if (lateDrift) throw new Error(lateDrift);
      await execShell(keys, { timeout: 5000 });
    });
  };

  // ── MoP Plan Review Verification (approvals only) ──────────
  // Constitutional Principle #1: Every plan approval must be backed by a real Codex review.
  // Check that MoP recorded a plan-review tool event AFTER plan-ready was sent.
  if (option === "2") {
    const slotState = db.getSlot(slotNum);
    const issueNum = slotState?.issue;

    // Find when plan-ready was sent for this slot
    const planReadyEvents = db.getEvents(slotNum, 1, "plan_ready_deferred_sent");
    const planReadyHookEvents = db.getEvents(slotNum, 1, "plan_ready_hook");
    const timerEvents = db.getEvents(slotNum, 1, "plan_approval_timer_started");

    // Pick the most recent plan-ready timestamp across all sources
    const allEvents = [...planReadyEvents, ...planReadyHookEvents, ...timerEvents];
    const latestPlanReady = allEvents.reduce((latest, ev) => {
      const evTime = new Date(ev.timestamp).getTime();
      return evTime > latest ? evTime : latest;
    }, 0);

    if (latestPlanReady === 0) {
      db.logEvent(slotNum, "codex_check_no_plan_ready", null, null, { reason: "No plan-ready event found" });
      // Allow approval anyway — plan-ready event might have been lost (MoP restart)
    } else {
      try {
        const cutoff = latestPlanReady - 10_000;
        const events = db.getEvents(slotNum, 500, "PostToolUse");
        const matchingEvent = events.find((event) => {
          const eventTime = new Date(event.timestamp).getTime();
          if (!Number.isFinite(eventTime) || eventTime < cutoff) return false;

          let payload: Record<string, unknown> = {};
          try {
            payload = event.payload ? JSON.parse(event.payload) : {};
          } catch {
            payload = {};
          }

          const toolName = event.tool_name ?? (payload.tool_name as string | undefined) ?? "";
          const toolInput =
            typeof payload.tool_input === "object" && payload.tool_input !== null
              ? (payload.tool_input as Record<string, unknown>)
              : {};
          const rawInput = JSON.stringify(toolInput).toLowerCase();
          const issueText = issueNum ? String(issueNum) : "";
          if (issueText && !rawInput.includes(issueText)) return false;

          if (toolName === "Skill") {
            const skill = String(toolInput.skill ?? "").toLowerCase();
            return ["codex-app-plan-review", "codex-plan-review", "zen-plan-review"].includes(skill);
          }

          if (toolName === "Agent" || toolName === "Task") {
            return rawInput.includes("plan review") && (rawInput.includes("verdict") || rawInput.includes("review"));
          }

          if (toolName === "Bash") {
            const command = String(toolInput.command ?? "").toLowerCase();
            return command.includes("codex-review-companion") && command.includes("--review-type plan");
          }

          return false;
        });

        if (!matchingEvent) {
          db.logEvent(slotNum, "codex_check_failed", null, null, {
            reason: "No MoP plan-review event found after plan-ready",
            plan_ready_at: new Date(latestPlanReady).toISOString(),
            issue: issueNum,
          });
          relay.injectToPM(
            `# ⚠️ CODEX GATE: No MoP plan-review event found after plan-ready for slot ${slotNum} (#${issueNum || "?"}). ` +
            `Plan-ready at ${new Date(latestPlanReady).toISOString()}. Run Codex plan review through the slot before approving.`
          );
          return c.json({
            success: false,
            error: "No MoP plan-review event found after plan-ready. Constitutional Principle #1 requires Codex review before approval.",
            status: "codex_gate_blocked",
            plan_ready_at: new Date(latestPlanReady).toISOString(),
          }, 403);
        }

        db.logEvent(slotNum, "codex_check_passed", null, null, {
          event_id: matchingEvent.id,
          tool_name: matchingEvent.tool_name,
          event_at: matchingEvent.timestamp,
          plan_ready_at: new Date(latestPlanReady).toISOString(),
          issue: issueNum,
        });
      } catch (err: any) {
        // If MoP event inspection itself errors, log but allow (do not wedge PM on control-plane read errors).
        db.logEvent(slotNum, "codex_check_error", null, null, {
          error: err.message?.slice(0, 200),
          issue: issueNum,
        });
      }
    }
  }

  // Phase 1: Wait for the choices prompt to be visible before sending.
  // The prompt can be absent during compaction, rendering, or queued-messages state.
  // Poll pane output for up to 60s looking for the choices prompt. (Rajiv directive 2026-03-18)
  const PROMPT_POLL_MAX = 12; // 12 × 5s = 60s
  const PROMPT_POLL_INTERVAL = 5000;
  const promptPattern = /Would you like to proceed|❯\s*1\.\s*Yes|ctrl-g to edit/i;

  let promptVisible = false;
  for (let poll = 0; poll < PROMPT_POLL_MAX; poll++) {
    // Use tmux capture-pane directly — relay.captureOutput prefers log-based output
    // which doesn't contain the TUI prompt. (Bug fix 2026-03-18)
    let output = "";
    try {
      const raw = await execShell(`tmux capture-pane -t ${paneTarget} -p -S -20`, { timeout: 5_000 });
      output = raw.stdout;
    } catch { output = ""; }
    if (promptPattern.test(output)) {
      promptVisible = true;
      break;
    }
    db.logEvent(slotNum, "plan_approval_waiting_for_prompt", null, null, { poll: poll + 1 });
    await sleep(PROMPT_POLL_INTERVAL);
  }

  if (!promptVisible) {
    db.logEvent(slotNum, "plan_approval_prompt_timeout", null, null, { waited_s: PROMPT_POLL_MAX * 5 });
    return c.json({ success: false, error: "Plan approval prompt not visible after 60s", status: "prompt_timeout" }, 408);
  }

  for (let attempt = 1; attempt <= MAX_RETRIES; attempt++) {
    try {
      // Send the option (2 = approve, 4 = comment)
      if (option === "4" && comment) {
        await sendPlanKeys(`tmux send-keys -t ${paneTarget} -l '4' && tmux send-keys -t ${paneTarget} Enter`);
        await sleep(1000);
        const escaped = comment.replace(/'/g, "'\\''");
        await sendPlanKeys(`tmux send-keys -t ${paneTarget} -l '${escaped}' && tmux send-keys -t ${paneTarget} Enter`);
      } else {
        await sendPlanKeys(`tmux send-keys -t ${paneTarget} -l '${option}' && tmux send-keys -t ${paneTarget} Enter`);
      }

      // Wait longer for the approval to process — slot needs time to
      // render the prompt, receive "2", and trigger ExitPlanMode.
      await sleep(3000);

      // Verify approval landed by checking if activity changed from
      // awaiting_plan_approval. is-active.sh alone is insufficient —
      // the slot can be "active" (processing plan output) without
      // having received the option. (Bug fix 2026-03-16)
      const slotAfter = db.getSlot(slotNum);
      const approvalLanded = slotAfter?.activity !== "awaiting_plan_approval";

      try {
        const activity = await relay.getSlotActivityState(slotNum, paneTarget);
        if (activity === "unknown") return c.json({ success: false, reason: "activity_identity_unknown", status: "unconfirmed" }, 409);
        if (activity !== "active") throw new Error("pane_still_idle");
        const approvalRow = slotRowWithSession(slotNum);
        // This choice may start its own turn, but never authorizes updating a
        // different assignment/session that arrived during the awaited read.
        const approvalDrift = approvalRow ? pinDrift({ ...planPin, turnId: approvalRow.active_turn_id, turnState: approvalRow.active_turn_state }, approvalRow) : "drift:row_missing";
        if (approvalDrift) return c.json({ success: false, reason: approvalDrift, status: "unconfirmed" }, 409);
        // Pane is active — approval landed. The pane becoming active IS the success signal.
        // Don't re-check MoP activity state — it may not have updated yet (race condition).
        // (Bug fix 2026-03-21: MoP reported failure after 3 retries even though attempt 1 succeeded,
        //  because activity state hadn't updated from "awaiting_plan_approval" in time.)
        processor.clearPlanApprovalTimer(slotNum);
        db.updateSlot(slotNum, { activity: "implementing" });
        db.logEvent(slotNum, "plan_approved", null, null, { attempt, option });
        return c.json({ success: true, attempt, status: "active" });
      } catch {
        // Exit code 1 = still idle — retry
        if (attempt < MAX_RETRIES) {
          db.logEvent(slotNum, "plan_approval_retry", null, null, { attempt });
          await sleep(1000);
        }
      }
    } catch (err: any) {
      db.logEvent(slotNum, "plan_approval_error", null, null, { attempt, error: err.message?.slice(0, 200) });
    }
  }

  // All retries exhausted
  db.logEvent(slotNum, "plan_approval_failed", null, null, { maxRetries: MAX_RETRIES });
  relay.injectToPM(`# ⚠️ Plan approval failed for slot ${slotNum} after ${MAX_RETRIES} retries`);
  return c.json({ success: false, error: `Approval failed after ${MAX_RETRIES} retries`, status: "idle" });
});

// ─── Slack Message Routing ───────────────────────────────

/** Bot user ID → tmux pane address mapping */
const SLOT_BOT_MAP: Record<string, string> = {
  [CTO_SLACK_USER_ID]: "cto", // Dedicated managed target; never a broadcast target.
  "U0ALEAYCAUT": "0:0.0",  // Dhruva PM
  "U0AMETSAHC0": "0:0.1",  // Rohini SD
  "U0ALE8Z8X2P": "0:0.2",  // Hasta QA
  "U0AMEUQ8DR6": "0:0.3",  // Ashwini JD
  "U0AMEUZPQ5N": "0:0.4",  // Chitra QA
};

/**
 * Route a Slack message to the correct pane(s) based on @mentions.
 * POST /api/slack-route { text, user, channel, ts, thread_ts? }
 *
 * Routing logic:
 * - If message @mentions a specific slot bot → send to that slot's pane
 * - If message @mentions multiple bots → send to all mentioned panes
 * - If no slot mention → send to PM pane (0:0.0) as default
 * - Preserve the legacy PM copy except for explicitly CTO-addressed events
 */
app.post("/api/slack-route", async (c) => {
  const body = await c.req.json();
  const { text, user, channel, ts, formatted } = body;

  if (!text || !formatted) {
    return c.json({ error: "Missing text or formatted" }, 400);
  }

  const ctoResponse = dispatchCtoSlackRoute({ text, formatted, user, channel, ts }, SLOT_BOT_MAP[CTO_SLACK_USER_ID], sendToCto);
  if (ctoResponse !== null) return ctoResponse;

  // Find all @mentioned bot user IDs in the message text
  const mentionPattern = /<@(U[A-Z0-9]+)>/g;
  const mentions = [...text.matchAll(mentionPattern)].map((m: RegExpMatchArray) => m[1]);

  // Determine target panes
  const targetPanes = new Set<string>();

  // Always route to PM
  targetPanes.add("0:0.0");

  // @channel or @here → broadcast to ALL panes
  if (text.includes("<!channel>") || text.includes("<!here>")) {
    for (const [bot, pane] of Object.entries(SLOT_BOT_MAP)) {
      if (bot !== CTO_SLACK_USER_ID) targetPanes.add(pane);
    }
  }

  // Route to mentioned slot panes
  for (const userId of mentions) {
    const pane = SLOT_BOT_MAP[userId];
    if (pane && pane !== "0:0.0" && userId !== CTO_SLACK_USER_ID) {
      targetPanes.add(pane);
    }
  }

  // Route every text injection through the shared submit primitives. PM uses
  // its canonical observation-bound key; numbered slots always use Enter.
  const results: string[] = [];
  // If PM is one of the targets, submit it first. A failed PM handoff must
  // produce a non-2xx response before any numbered-slot delivery can be
  // acknowledged, otherwise the bridge may lose the Slack event.
  const orderedPanes = [...targetPanes].sort((a, b) => {
    if (a === "0:0.0") return -1;
    if (b === "0:0.0") return 1;
    return 0;
  });
  for (const pane of orderedPanes) {
    try {
      if (pane === "0:0.0") {
        const submitted = await relay.submitToPM(formatted);
        if (!submitted.ok) {
          return c.json({
            routed: [...results, `${pane}: failed (submit=${submitted.submitKey})`],
            mentions,
            targets: [...targetPanes],
            success: false,
            error: "PM submit failed; Slack event was not acknowledged",
            reason: "pm_submit_failed",
            submit: submitted.submitKey,
          }, 502);
        }
        results.push(`${pane}: ${submitted.queued ? "durably queued" : "delivered"} (submit=${submitted.submitKey})`);
      } else {
        const match = /0:0\.(\d+)$/.exec(pane);
        const slotNum = match ? Number(match[1]) : NaN;
        if (!isValidDevSlot(slotNum, config.slotCount)) {
          results.push(`${pane}: failed (unsupported pane)`);
          continue;
        }
        const sent = await relay.sendToSlotAsync(slotNum, formatted, true, false);
        results.push(`${pane}: ${sent ? "delivered" : "failed"} (submit=Enter)`);
      }
    } catch (e) {
      results.push(`${pane}: failed (${e})`);
    }
  }

  return c.json({ routed: results, mentions, targets: [...targetPanes] });
});

// ─── Start ───────────────────────────────────────────────

const port = config.httpPort;
const bindHost = resolveBindHost();

console.log(`
╔══════════════════════════════════════════╗
║  MoP — Master of Panes                  ║
║  HTTP hooks:  http://localhost:${port}     ║
║  DB:          ${config.dbPath.padEnd(26)}║
║  PM pane:     ${config.pmPaneAddress.padEnd(26)}║
╠══════════════════════════════════════════╣
║  Hook URL:    /hooks/slot/:N             ║
║  Slots API:   /slots, /slots/:N         ║
║  Events:      /events?slot=N&limit=50   ║
║  Activity:    /activity?minutes=60       ║
║  Health:      /health                    ║
╠══════════════════════════════════════════╣
║  Pipe-pane:   /tmp/slot-N.log            ║
║  Stuck watch: 60s check, 5min threshold  ║
║  Log rotate:  10min, 100KB cap           ║
╚══════════════════════════════════════════╝
`);

serve({ fetch: app.fetch, port, hostname: bindHost }, (info) => {
  console.log(`[mop] Server listening on ${bindHost}:${info.port}`);
});

// ─── Graceful Shutdown ───────────────────────────────────

process.on("SIGINT", () => {
  console.log("\n[mop] Shutting down...");
  healthChecker.stop();
  stuckDetector.stop();
  opsAuditScheduler.stop();
  pmCadenceScheduler.stop();
  p0EscalationWatcher.stop();
  alertReminderScheduler.stop();
  clearTimeout(yskNoticeFirst);
  clearInterval(yskNoticeTimer);
  clearInterval(rotationTimer);
  clearInterval(eventLoopLagTimer);
  clearInterval(eventRetentionTimer);
  clearInterval(respawnWhenIdleTimer);
  eventLoopHist.disable();
  logManager.disableLogging(config.slotCount);
  db.close();
  process.exit(0);
});

process.on("SIGTERM", () => {
  console.log("[mop] Terminated");
  healthChecker.stop();
  stuckDetector.stop();
  opsAuditScheduler.stop();
  pmCadenceScheduler.stop();
  p0EscalationWatcher.stop();
  alertReminderScheduler.stop();
  clearTimeout(yskNoticeFirst);
  clearInterval(yskNoticeTimer);
  clearInterval(rotationTimer);
  clearInterval(eventLoopLagTimer);
  clearInterval(eventRetentionTimer);
  clearInterval(respawnWhenIdleTimer);
  eventLoopHist.disable();
  logManager.disableLogging(config.slotCount);
  db.close();
  process.exit(0);
});

/**
 * MoP SQLite Database — Event log and slot state persistence
 *
 * Two tables:
 * - events: Append-only log of all hook events (the "chitta" replacement)
 * - slots: Current state of each dev slot (replaces pane-N.json files)
 */

import Database from "better-sqlite3";
import { createHash, randomUUID } from "node:crypto";
import { mkdirSync } from "node:fs";
import { dirname } from "node:path";
import type { EventLogEntry, MoPConfig, OpsJobRecord, OpsJobStatus, SlotState, SlotStatus } from "./types.js";
import { devSlots, PM_SLOT, runtimeIdentity } from "./slotConfig.js";
import type { BeginDecision, BeginRequest, CustodyRow, CustodyState } from "./sendCustody.js";
import { AlertReminderStore, ensureAlertReminderSchema } from "./alertReminders.js";
import { pmContinuationSettled } from "./devExitAttempt.js";

export interface SlotPredecessorContext {
  issue: number | null;
  pr: number | null;
  task: string | null;
  active_turn_id: string | null;
  active_turn_state: string;
  activity: string | null;
  idle: boolean | null;
  claimed_at: string | null;
}

export interface SlotMutationResult {
  ok: boolean;
  conflict: boolean;
  assignment_epoch: number;
  idempotent: boolean;
  /** Owner context displaced by a simple re-assignment or release, if any. */
  predecessor?: SlotPredecessorContext | null;
  reason?:
    | "expected_epoch_required"
    | "epoch_mismatch"
    | "invalid_issue"
    | "invalid_slot"
    | "invalid_repository_id"
    | "invalid_branch_ref"
    | "invalid_assignment_metadata"
    | "invalid_retarget"
    | "invalid_pr_transition"
    | "target_already_assigned"
    | "slot_already_occupied"
    | "active_turn"
    | "slot_not_occupied"
    | "slot_already_free_unverifiable"
    | "expected_tuple_required"
    | "branch_mismatch"
    | "observed_tuple_mismatch"
    | "effect_digest_mismatch"
    | "effect_receipt_conflict"
    | "effect_receipt_malformed"
    | "dnd_active"
    | "task_mismatch"
    | "productive_work"
    | "duplicate_assignment";
  owner_slots?: number[];
  owner_conflicts?: Array<{
    slot: number;
    matching_fields: Array<"issue" | "pr" | "branch_ref">;
  }>;
}

interface BranchIdentity {
  branch: string | null;
  branchRef: string | null;
}

/** Complete occupied identity used by the rebind/release CAS boundary. */
export interface AssignmentTupleInput {
  repository_id: string | number | null;
  issue: number | null;
  pr: number | null;
  branch: string | null;
  head_sha: string | null;
  work_kind: string | null;
  handoff_id: string | null;
  claimed_at: string | null;
}

export interface Family2ReleaseDigestInput {
  effect_id: string;
  expected_epoch: number;
  expected_tuple: AssignmentTupleInput;
  intended_main_head: string;
}

export interface NoPaneReleaseDigestInput {
  effect_id: string;
  expected_epoch: number;
  expected_tuple: AssignmentTupleInput;
  expected_task: string;
  checkout_path: string;
}

export interface AssignmentTuple {
  repository_id: string;
  issue: number | null;
  pr: number | null;
  branch: string | null;
  branch_ref: string | null;
  head_sha: string | null;
  work_kind: string | null;
  handoff_id: string | null;
  claimed_at: string | null;
}

/** Durable receipt for a native release effect committed with the slot clear. */
export interface NativeReleaseEffectReceipt {
  effect_id: string;
  request_digest: string;
  slot: number;
  expected_epoch: number;
  released_epoch: number;
  expected_tuple: AssignmentTupleInput;
  intended_main_head: string;
  created_at: string;
}

/**
 * Durable intent for one atomic assignment effect.
 *
 * The row is the delivery-pending marker adopted from the Family-2 release
 * shape: it is minted before the ownership commit, advanced to
 * `pending_delivery` once the durable ownership row is committed, and only
 * reaches `delivered` after both the ownership and delivery readbacks pass.
 * A crash at any boundary leaves a reconcilable intent instead of a silently
 * half-assigned slot.
 */
export type AssignmentEffectState = "planned" | "pending_delivery" | "delivered";

export interface AssignmentEffectIntent {
  effect_id: string;
  request_digest: string;
  slot: number;
  selection_class: string;
  state: AssignmentEffectState;
  before_epoch: number;
  committed_epoch: number | null;
  desired_tuple: AssignmentTupleInput;
  task_digest: string;
  delivery_receipt: string | null;
  /**
   * JSON {issue, repository_id} of the lane this effect displaced, recorded
   * at commit time so a resume can unwind its labels. NULL when nothing was
   * displaced (or the row predates the column).
   */
  displaced_tuple: string | null;
  created_at: string;
  delivered_at: string | null;
}

/** Covers the complete bounded pane-release sequence (idle wait + reset). */
export const NATIVE_RELEASE_INTENT_TTL_MS = 10 * 60 * 1000;

/** Minimum quiescence before an explicit operator abandon may clear a turn.
 * Accident guard only, not proof of death: the caller verifies the owning
 * session is gone (e.g. pane relaunched under a new session) and attests it
 * in `reason`. Genuinely working turns touch meaningful work on tool use, so
 * a fresh timestamp reliably refuses. */
export const STALE_TURN_QUIESCENCE_MS = 5 * 60 * 1000;

export interface AbandonTurnResult {
  ok: boolean;
  conflict: boolean;
  reason?: string;
  idempotent: boolean;
}


export const ASSIGNMENT_WORK_KINDS = new Set([
  "implementation",
  "rework",
  "repro",
  "review",
]);

function payloadReferencesIssueExactly(value: unknown, issueNumber: number): boolean {
  if (typeof value !== "string") return false;
  const references = [
    ...value.matchAll(/#(\d+)\b/g),
    ...value.matchAll(/\bissue\s*#?\s*(\d+)\b/gi),
  ];
  return references.some((match) => Number(match[1]) === issueNumber);
}

function isCodexReviewerAgentEvent(
  eventType: string,
  toolName: string,
  payload: string,
  issueNumber: number,
): boolean {
  if (eventType !== "PostToolUse" || (toolName !== "Agent" && toolName !== "Task")) {
    return false;
  }
  try {
    const parsed = JSON.parse(payload) as { tool_input?: Record<string, unknown> };
    const input = parsed.tool_input;
    if (!input || input.subagent_type !== "codex-code-reviewer") return false;
    return payloadReferencesIssueExactly(input.description, issueNumber)
      || payloadReferencesIssueExactly(input.prompt, issueNumber);
  } catch {
    return false;
  }
}

export function normalizeRepositoryId(value: unknown): string | null {
  if (typeof value !== "string" && typeof value !== "number") return null;
  const repositoryId = String(value).trim();
  if (
    !repositoryId
    || repositoryId.length > 255
    || /[\u0000-\u001f\u007f\s]/.test(repositoryId)
  ) {
    return null;
  }
  return repositoryId;
}

export function normalizeBranchIdentity(
  value: string | null | undefined
): BranchIdentity | null {
  if (value === null || value === undefined || value.trim() === "") {
    return { branch: null, branchRef: null };
  }

  const raw = value.trim();
  const branch = raw.startsWith("refs/heads/")
    ? raw.slice("refs/heads/".length)
    : raw;
  if (
    (raw.startsWith("refs/") && !raw.startsWith("refs/heads/"))
    || !branch
    || branch.startsWith("/")
    || branch.endsWith("/")
    || branch.endsWith(".")
    || branch.includes("..")
    || branch.includes("//")
    || branch.includes("@{")
    || branch.includes("\\")
    || /[\u0000-\u0020\u007f~^:?*\[]/.test(branch)
  ) {
    return null;
  }
  return { branch, branchRef: `refs/heads/${branch}` };
}

export function normalizeAssignmentTuple(
  value: AssignmentTupleInput,
): AssignmentTuple | null {
  const repositoryId = normalizeRepositoryId(value.repository_id);
  if (!repositoryId) return null;

  const issue = value.issue === null
    ? null
    : Number.isInteger(value.issue) && Number(value.issue) > 0
      ? Number(value.issue)
      : null;
  if (value.issue !== null && issue === null) return null;

  const pr = value.pr === null
    ? null
    : Number.isInteger(value.pr) && Number(value.pr) > 0
      ? Number(value.pr)
      : null;
  if (value.pr !== null && pr === null) return null;

  const branchIdentity = normalizeBranchIdentity(value.branch);
  if (!branchIdentity) return null;

  const headSha = value.head_sha === null
    ? null
    : typeof value.head_sha === "string" && /^[0-9a-f]{40}$/i.test(value.head_sha)
      ? value.head_sha
      : null;
  if (value.head_sha !== null && headSha === null) return null;

  const workKind = value.work_kind === null
    ? null
    : typeof value.work_kind === "string" && ASSIGNMENT_WORK_KINDS.has(value.work_kind.trim())
      ? value.work_kind.trim()
      : null;
  if (value.work_kind !== null && workKind === null) return null;

  const handoffId = value.handoff_id === null
    ? null
    : typeof value.handoff_id === "string" && value.handoff_id.trim()
      ? value.handoff_id.trim()
      : null;
  if (value.handoff_id !== null && handoffId === null) return null;

  const claimedAt = value.claimed_at === null
    ? null
    : typeof value.claimed_at === "string" && value.claimed_at.trim()
      ? value.claimed_at.trim()
      : null;
  if (value.claimed_at !== null && claimedAt === null) return null;

  if ((workKind === null) !== (handoffId === null)) return null;
  if (pr !== null && (branchIdentity.branchRef === null || headSha === null)) return null;
  if (issue === null && pr === null) return null;

  return {
    repository_id: repositoryId,
    issue,
    pr,
    branch: branchIdentity.branch,
    branch_ref: branchIdentity.branchRef,
    head_sha: headSha,
    work_kind: workKind,
    handoff_id: handoffId,
    claimed_at: claimedAt,
  };
}

/** Canonical normalized Family-2 release body shared by adapter and authority. */
export function normalizedFamily2ReleaseBody(
  request: Family2ReleaseDigestInput,
): Record<string, unknown> {
  const tuple = normalizeAssignmentTuple(request.expected_tuple);
  if (!tuple) throw new Error("Family-2 release tuple is invalid");
  if (
    typeof request.effect_id !== "string"
    || request.effect_id.trim() === ""
    || !Number.isInteger(request.expected_epoch)
    || !/^[0-9a-f]{40}$/i.test(request.intended_main_head)
  ) {
    throw new Error("Family-2 release identity is invalid");
  }
  return {
    effect_id: request.effect_id,
    expected_epoch: request.expected_epoch,
    expected_repository_id: tuple.repository_id,
    expected_issue: tuple.issue,
    expected_pr: tuple.pr,
    expected_branch: tuple.branch,
    expected_head_sha: tuple.head_sha,
    expected_work_kind: tuple.work_kind,
    expected_handoff_id: tuple.handoff_id,
    expected_claimed_at: tuple.claimed_at,
    intended_main_head: request.intended_main_head.toLowerCase(),
  };
}

export function computeFamily2ReleaseDigest(
  request: Family2ReleaseDigestInput,
): string {
  return createHash("sha256")
    .update(JSON.stringify(normalizedFamily2ReleaseBody(request)))
    .digest("hex");
}

/** Digest for the explicit no-pane release effect.  It uses the existing
 * native release receipt table; task and checkout identity are part of this
 * narrower effect's binding rather than assignment ownership columns. */
export function computeNoPaneReleaseDigest(
  request: NoPaneReleaseDigestInput,
): string {
  const tuple = normalizeAssignmentTuple(request.expected_tuple);
  if (!tuple || typeof request.effect_id !== "string" || !request.effect_id.trim()
    || !Number.isInteger(request.expected_epoch)
    || typeof request.expected_task !== "string" || !request.expected_task.trim()
    || typeof request.checkout_path !== "string" || !request.checkout_path.trim()) {
    throw new Error("no-pane release identity is invalid");
  }
  return createHash("sha256")
    .update(JSON.stringify({
      checkout_path: request.checkout_path,
      effect_id: request.effect_id,
      expected_epoch: request.expected_epoch,
      expected_handoff_id: tuple.handoff_id,
      expected_head_sha: tuple.head_sha,
      expected_issue: tuple.issue,
      expected_pr: tuple.pr,
      expected_repository_id: tuple.repository_id,
      expected_task: request.expected_task.trim(),
      expected_work_kind: tuple.work_kind,
      expected_branch: tuple.branch,
      expected_claimed_at: tuple.claimed_at,
    }))
    .digest("hex");
}

export function slotAssignmentTuple(slot: SlotState): AssignmentTuple | null {
  if (!slot.repository_id) return null;
  return {
    repository_id: slot.repository_id,
    issue: slot.issue,
    pr: slot.pr,
    branch: slot.branch,
    branch_ref: slot.branch_ref,
    head_sha: slot.head_sha,
    work_kind: slot.work_kind,
    handoff_id: slot.handoff_id,
    claimed_at: slot.claimed_at,
  };
}

export function assignmentTupleMatches(
  left: AssignmentTuple | null,
  right: AssignmentTuple | null,
): boolean {
  if (!left || !right) return false;
  return left.repository_id === right.repository_id
    && left.issue === right.issue
    && left.pr === right.pr
    && left.branch === right.branch
    && left.branch_ref === right.branch_ref
    && left.head_sha === right.head_sha
    && left.work_kind === right.work_kind
    && left.handoff_id === right.handoff_id
    && left.claimed_at === right.claimed_at;
}

export interface NativeReleaseIntent {
  slot: number;
  expected_epoch: number;
  expected_tuple: AssignmentTuple;
  expires_at: number;
  token: string;
}

/** Session id plus turn generation already observed for one stall exception. */
export interface ObservedAgentTurn {
  active_turn_id: string | null;
  active_turn_started_at: string | null;
}

/** True only when current is still that exact turn. A new start time refuses
 * even when the session id and the screen fingerprint are unchanged. */
export function isObservedAgentTurn(
  current: { active_turn_id?: string | null; active_turn_started_at?: string | null } | null | undefined,
  observed: ObservedAgentTurn | null | undefined,
): boolean {
  const id = observed?.active_turn_id;
  const started = observed?.active_turn_started_at;
  if (typeof id !== "string" || id.trim() === "") return false;
  if (typeof started !== "string" || started.trim() === "") return false;
  return current?.active_turn_id === id && current?.active_turn_started_at === started;
}

/**
 * Lane start time: kept when the same issue/PR lane is re-pinned, reset to now
 * whenever the issue or PR changes (or it was never recorded).
 */
function laneAssignedAt(
  current: { issue: number | null; pr: number | null; assigned_at: string | null },
  desired: { issue: number | null; pr: number | null },
): string {
  if (current.assigned_at && current.issue === desired.issue && current.pr === desired.pr) {
    return current.assigned_at;
  }
  return new Date().toISOString();
}

export class MoPDatabase {
  private db: Database.Database;

  constructor(private readonly config: MoPConfig) {
    // Ensure data directory exists
    mkdirSync(dirname(config.dbPath), { recursive: true });

    this.db = new Database(config.dbPath);
    this.db.pragma("journal_mode = WAL"); // Better concurrent read perf
    this.db.pragma("foreign_keys = ON");
    try {
      this.init();
    } catch (error) {
      this.db.close();
      throw error;
    }
  }

  private init(): void {
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        slot INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        hook_type TEXT,
        tool_name TEXT,
        payload TEXT NOT NULL DEFAULT '{}',
        processed INTEGER NOT NULL DEFAULT 0
      );

      CREATE INDEX IF NOT EXISTS idx_events_slot ON events(slot);
      CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
      CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp DESC);
      CREATE INDEX IF NOT EXISTS idx_events_slot_id ON events(slot, id DESC);
      CREATE INDEX IF NOT EXISTS idx_events_type_id ON events(event_type, id DESC);
      CREATE INDEX IF NOT EXISTS idx_events_slot_type_id ON events(slot, event_type, id DESC);
      CREATE INDEX IF NOT EXISTS idx_events_slot_type_tool_time
        ON events(slot, event_type, tool_name, timestamp DESC, id DESC);

      CREATE TABLE IF NOT EXISTS slots (
        slot INTEGER PRIMARY KEY,
        address TEXT NOT NULL,
        name TEXT,
        status TEXT NOT NULL DEFAULT 'free',
        occupied INTEGER NOT NULL DEFAULT 0,
        session_id TEXT,
        task TEXT,
        repository_id TEXT,
        issue INTEGER,
        branch TEXT,
        branch_ref TEXT,
        pr INTEGER,
        head_sha TEXT,
        assignment_epoch INTEGER NOT NULL DEFAULT 0,
        assigned_at TEXT,
        work_kind TEXT,
        handoff_id TEXT,
        claimed_at TEXT,
        last_activity TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        dnd INTEGER NOT NULL DEFAULT 0,
        idle INTEGER NOT NULL DEFAULT 1
      );
    `);

    // Migration: add name column if missing (for existing databases)
    const columns = this.db.prepare("PRAGMA table_info(slots)").all() as Array<{ name: string }>;
    if (!columns.some((c) => c.name === "name")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN name TEXT");
    }

    // Migration: add idle column if missing
    if (!columns.some((c) => c.name === "idle")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN idle INTEGER NOT NULL DEFAULT 1");
    }

    // Migration: add activity column if missing
    if (!columns.some((c) => c.name === "activity")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN activity TEXT");
    }

    if (!columns.some((c) => c.name === "head_sha")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN head_sha TEXT");
    }
    if (!columns.some((c) => c.name === "assignment_epoch")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN assignment_epoch INTEGER NOT NULL DEFAULT 0");
    }
    if (!columns.some((c) => c.name === "active_turn_id")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN active_turn_id TEXT");
    }
    if (!columns.some((c) => c.name === "active_turn_started_at")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN active_turn_started_at TEXT");
    }
    if (!columns.some((c) => c.name === "active_turn_state")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN active_turn_state TEXT NOT NULL DEFAULT 'inactive'");
    }
    if (!columns.some((c) => c.name === "last_meaningful_work_at")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN last_meaningful_work_at TEXT");
    }
    if (!columns.some((c) => c.name === "repository_id")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN repository_id TEXT");
    }
    if (!columns.some((c) => c.name === "branch_ref")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN branch_ref TEXT");
    }
    if (!columns.some((c) => c.name === "work_kind")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN work_kind TEXT");
    }
    if (!columns.some((c) => c.name === "handoff_id")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN handoff_id TEXT");
    }
    if (!columns.some((c) => c.name === "claimed_at")) {
      this.db.exec("ALTER TABLE slots ADD COLUMN claimed_at TEXT");
    }

    this.migrateAssignmentIdentity();

    // PM busy-queue table — coalesce-on-key (slot, event_type) so the latest
    // enqueue per (slot, event_type) wins via INSERT OR REPLACE. Drained on
    // PM Stop transition.
    //
    // Rajiv directive 2026-05-06 11:18 IST: queue slot-idle/active/check-slot
    // events to PM while PM is busy (mid-tool/turn), drain on PM stop hook.
    // Mirrors pm_pending_clears semantics but for PM-pane slash-command relays.
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS pm_pending_events (
        slot INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        payload TEXT,
        enqueued_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        PRIMARY KEY (slot, event_type)
      );
    `);

    this.db.exec(`
      CREATE TABLE IF NOT EXISTS ops_jobs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        started_at TEXT,
        finished_at TEXT,
        pid INTEGER,
        exit_code INTEGER,
        decision TEXT,
        result_reason TEXT,
        payload_bytes INTEGER,
        error TEXT,
        stdout_path TEXT,
        trace_path TEXT
      );

      CREATE INDEX IF NOT EXISTS idx_ops_jobs_kind_status_created
        ON ops_jobs(kind, status, created_at DESC);
      CREATE INDEX IF NOT EXISTS idx_ops_jobs_kind_finished
        ON ops_jobs(kind, finished_at DESC);

      CREATE TABLE IF NOT EXISTS native_release_effect_receipts (
        effect_id TEXT PRIMARY KEY,
        request_digest TEXT NOT NULL,
        slot INTEGER NOT NULL,
        expected_epoch INTEGER NOT NULL,
        released_epoch INTEGER NOT NULL,
        expected_session_id TEXT NOT NULL,
        expected_tuple TEXT NOT NULL,
        intended_main_head TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
      );
      CREATE INDEX IF NOT EXISTS idx_native_release_receipts_slot_epoch
        ON native_release_effect_receipts(slot, expected_epoch);

      -- Durable delivery-pending marker for one atomic assignment effect.
      CREATE TABLE IF NOT EXISTS assignment_effect_intents (
        effect_id TEXT PRIMARY KEY,
        request_digest TEXT NOT NULL,
        slot INTEGER NOT NULL,
        selection_class TEXT NOT NULL,
        state TEXT NOT NULL,
        before_epoch INTEGER NOT NULL,
        committed_epoch INTEGER,
        desired_tuple TEXT NOT NULL,
        task_digest TEXT NOT NULL,
        delivery_receipt TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        delivered_at TEXT
      );
      CREATE INDEX IF NOT EXISTS idx_assignment_effect_intents_slot
        ON assignment_effect_intents(slot, created_at DESC);
    `);

    // Durable custody for keyed POST /slots/:n/send (src/sendCustody.ts). A row is
    // written BEFORE any pane I/O; `started` that never reaches an outcome is UNKNOWN.
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS pm_send_custody (
        scope TEXT PRIMARY KEY,
        slot INTEGER NOT NULL,
        key TEXT NOT NULL,
        digest TEXT NOT NULL,
        command_digest TEXT,
        destination TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('started', 'refused_zero_effect', 'queued', 'ambiguous', 'accepted')),
        reason TEXT,
        attempts INTEGER NOT NULL DEFAULT 1,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_pm_send_custody_updated ON pm_send_custody(updated_at);
    `);
    const custodyColumns = this.db.prepare("PRAGMA table_info(pm_send_custody)").all() as Array<{ name: string }>;
    if (!custodyColumns.some((column) => column.name === "detail")) {
      this.db.exec("ALTER TABLE pm_send_custody ADD COLUMN detail TEXT");
    }

    // Pre-assignment `status:` label per issue, written when an assignment strips it and
    // consumed when the claim is released (issueProjection release target). Additive table.
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS issue_prior_status (
        issue INTEGER PRIMARY KEY,
        status TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
      );
    `);

    // Migration: persist the displaced prior lane on the intent so a resume
    // that completes delivery can unwind its labels (assign-effect label
    // projection). NULL means no displacement was recorded.
    const intentColumns = this.db.prepare("PRAGMA table_info(assignment_effect_intents)").all() as Array<{ name: string }>;
    if (!intentColumns.some((c) => c.name === "displaced_tuple")) {
      this.db.exec("ALTER TABLE assignment_effect_intents ADD COLUMN displaced_tuple TEXT");
    }

    // Durable recurring Alerts reminders (src/alertReminders.ts). Additive table.
    ensureAlertReminderSchema(this.db);

    // Initialize config KV table
    this.initConfig();

    // Seed slot rows if they don't exist
    const insertSlot = this.db.prepare(`
      INSERT OR IGNORE INTO slots (slot, address, name)
      VALUES (?, ?, ?)
    `);
    const fillMissingSlotName = this.db.prepare(`
      UPDATE slots SET name = ?
      WHERE slot = ? AND (name IS NULL OR trim(name) = '')
    `);

    // Display metadata only: keep the configured pane address in step with the
    // layout map (S6 moved to 0:0.7 on 2026-10-07). Never touches ownership,
    // issue or assignment_epoch; effects always pin the verified pane id.
    const syncSlotAddress = this.db.prepare(`
      UPDATE slots SET address = ? WHERE slot = ? AND address IS NOT ?
    `);

    for (const i of devSlots(this.config.slotCount)) {
      const name = runtimeIdentity(i)?.name ?? null;
      const configured = runtimeIdentity(i)?.paneAddress;
      insertSlot.run(i, configured ?? `0:0.${i}`, name);
      if (name) fillMissingSlotName.run(name, i);
      if (configured) syncSlotAddress.run(configured, i, configured);
    }
  }

  private migrateAssignmentIdentity(): void {
    const legacyRepositoryId = this.configuredLegacyRepositoryId();
    const legacyRows = this.db.prepare(`
      SELECT slot, occupied, repository_id, branch, branch_ref
      FROM slots
      WHERE (occupied = 1 AND (repository_id IS NULL OR repository_id = ''))
         OR (branch IS NOT NULL AND branch <> '' AND (branch_ref IS NULL OR branch_ref = ''))
    `).all() as Array<{
      slot: number;
      occupied: number;
      repository_id: string | null;
      branch: string | null;
      branch_ref: string | null;
    }>;

    this.db.transaction(() => {
      for (const row of legacyRows) {
        const branchIdentity = normalizeBranchIdentity(row.branch);
        if (!branchIdentity) {
          throw new Error(
            `cannot migrate slot ${row.slot}: invalid legacy branch ${JSON.stringify(row.branch)}`
          );
        }
        if (branchIdentity.branchRef && !row.branch_ref) {
          this.db.prepare(`
            UPDATE slots SET branch = ?, branch_ref = ? WHERE slot = ?
          `).run(branchIdentity.branch, branchIdentity.branchRef, row.slot);
        }
        if (row.occupied === 1 && !row.repository_id) {
          if (!legacyRepositoryId) {
            throw new Error(
              "MOP_LEGACY_REPOSITORY_ID is required to migrate occupied legacy slots"
            );
          }
          this.db.prepare(`
            UPDATE slots SET repository_id = ? WHERE slot = ?
          `).run(legacyRepositoryId, row.slot);
        }
      }
    })();

    this.db.exec(`
      CREATE UNIQUE INDEX IF NOT EXISTS ux_slots_occupied_repository_issue
        ON slots(repository_id, issue)
        WHERE occupied = 1
          AND repository_id IS NOT NULL
          AND repository_id <> ''
          AND issue IS NOT NULL
          AND issue > 0;

      CREATE UNIQUE INDEX IF NOT EXISTS ux_slots_occupied_repository_pr
        ON slots(repository_id, pr)
        WHERE occupied = 1
          AND repository_id IS NOT NULL
          AND repository_id <> ''
          AND pr IS NOT NULL
          AND pr > 0;

      CREATE UNIQUE INDEX IF NOT EXISTS ux_slots_occupied_repository_branch_ref
        ON slots(repository_id, branch_ref)
        WHERE occupied = 1
          AND repository_id IS NOT NULL
          AND repository_id <> ''
          AND branch_ref IS NOT NULL
          AND branch_ref <> '';
    `);
  }

  private configuredLegacyRepositoryId(): string | null {
    if (this.config.legacyRepositoryId === null) return null;
    const repositoryId = normalizeRepositoryId(this.config.legacyRepositoryId);
    if (!repositoryId) {
      throw new Error("MOP_LEGACY_REPOSITORY_ID is invalid");
    }
    return repositoryId;
  }

  // ─── Event Log ───────────────────────────────────────────

  logEvent(
    slot: number,
    eventType: string,
    hookType: string | null,
    toolName: string | null,
    payload: Record<string, unknown>
  ): number {
    const stmt = this.db.prepare(`
      INSERT INTO events (slot, event_type, hook_type, tool_name, payload)
      VALUES (?, ?, ?, ?, ?)
    `);
    const result = stmt.run(slot, eventType, hookType, toolName, JSON.stringify(payload));
    return Number(result.lastInsertRowid);
  }

  getEvents(
    slot?: number,
    limit: number = 50,
    eventType?: string
  ): EventLogEntry[] {
    let sql = "SELECT * FROM events WHERE 1=1";
    const params: unknown[] = [];

    if (slot !== undefined) {
      sql += " AND slot = ?";
      params.push(slot);
    }
    if (eventType) {
      sql += " AND event_type = ?";
      params.push(eventType);
    }

    // id is monotonic and avoids filtered timestamp scans plus temp sorting.
    sql += " ORDER BY id DESC LIMIT ?";
    params.push(limit);

    return this.db.prepare(sql).all(...params) as EventLogEntry[];
  }

  /**
   * True when a UserPromptSubmit that is NOT a background poll_event was logged for the slot after the
   * given event id. Claude Code tags the prompt events its background agents fire as source "poll_event";
   * a prompt without that source is real input (typed, pasted or injected).
   */
  hasRealPromptSince(slot: number, afterEventId: number): boolean {
    const row = this.db.prepare(`
      SELECT 1 AS hit FROM events
      WHERE slot = ? AND event_type = 'UserPromptSubmit' AND id > ?
        AND COALESCE(json_extract(CASE WHEN json_valid(payload) THEN payload END, '$.source'), '') <> 'poll_event'
      LIMIT 1
    `).get(slot, afterEventId);
    return row !== undefined;
  }

  /**
   * Atomically decide what a keyed send may do. `started` is written here, before the
   * caller performs any pane I/O. Rules: see src/sendCustody.ts.
   */
  beginSendCustody(request: BeginRequest, nowMs: number): BeginDecision {
    const read = this.db.prepare("SELECT * FROM pm_send_custody WHERE scope = ?");
    return this.db.transaction((): BeginDecision => {
      const existing = read.get(request.scope) as CustodyRow | undefined;
      if (!existing) {
        this.db.prepare(`
          INSERT INTO pm_send_custody
            (scope, slot, key, digest, command_digest, destination, state, reason, attempts, created_at, updated_at)
          VALUES (?, ?, ?, ?, ?, ?, 'started', NULL, 1, ?, ?)
        `).run(request.scope, request.slot, request.key, request.digest, request.commandDigest,
          request.destination, nowMs, nowMs);
        return { kind: "execute", row: read.get(request.scope) as CustodyRow };
      }
      if (existing.digest !== request.digest) return { kind: "conflict", row: existing };
      switch (existing.state) {
        case "accepted":
        case "queued":
          return { kind: "duplicate", row: existing };
        case "started":
          return { kind: "in_progress", row: existing };
        case "ambiguous":
          return { kind: "unknown", row: existing };
        case "refused_zero_effect":
          // Nothing was written to a pane: retry is allowed, bound to the CURRENT destination.
          this.db.prepare(`
            UPDATE pm_send_custody
            SET state = 'started', reason = NULL, destination = ?, attempts = attempts + 1, updated_at = ?
            WHERE scope = ?
          `).run(request.destination, nowMs, request.scope);
          return { kind: "execute", row: read.get(request.scope) as CustodyRow };
      }
    }).immediate();
  }

  finishSendCustody(
    scope: string,
    state: CustodyState,
    reason: string | null,
    nowMs: number,
    detail?: string | null,
  ): void {
    if (detail === undefined) {
      this.db.prepare("UPDATE pm_send_custody SET state = ?, reason = ?, updated_at = ? WHERE scope = ?")
        .run(state, reason, nowMs, scope);
      return;
    }
    this.db.prepare("UPDATE pm_send_custody SET state = ?, reason = ?, detail = ?, updated_at = ? WHERE scope = ?")
      .run(state, reason, detail, nowMs, scope);
  }

  /**
   * You-should-know claim. Same custody row as keyed sends. A `submenu_missing`
   * row with enter=0 (reason still submenu_missing, state still started) may
   * execute again, at most 3 attempts. Every other state is consumed. `failed`
   * is terminal and is reported once.
   */
  claimYskNotice(request: BeginRequest, nowMs: number): "execute" | "consumed" | "terminal" {
    const read = this.db.prepare("SELECT * FROM pm_send_custody WHERE scope = ?");
    return this.db.transaction((): "execute" | "consumed" | "terminal" => {
      const existing = read.get(request.scope) as CustodyRow | undefined;
      if (!existing) {
        this.db.prepare(`
          INSERT INTO pm_send_custody
            (scope, slot, key, digest, command_digest, destination, state, reason, attempts, created_at, updated_at)
          VALUES (?, ?, ?, ?, ?, ?, 'started', NULL, 1, ?, ?)
        `).run(request.scope, request.slot, request.key, request.digest, request.commandDigest,
          request.destination, nowMs, nowMs);
        return "execute";
      }
      // Attempt one owns this immutable recipient. Missing or changed bindings
      // stay consumed; per-attempt fences cannot authorize a different recipient.
      if (existing.digest !== request.digest || !existing.destination ||
          !request.destination || existing.destination !== request.destination) return "consumed";
      if (existing.state === "ambiguous") return existing.reason === "failed" ? "terminal" : "consumed";
      if (existing.state !== "started" || existing.reason !== "submenu_missing") return "consumed";
      if (existing.attempts >= 3) {
        this.db.prepare(`
          UPDATE pm_send_custody
          SET state = 'ambiguous', reason = 'failed', updated_at = ?
          WHERE scope = ?
        `).run(nowMs, request.scope);
        return "terminal";
      }
      this.db.prepare(`
        UPDATE pm_send_custody
        SET state = 'started', reason = NULL, attempts = attempts + 1, updated_at = ?
        WHERE scope = ?
      `).run(nowMs, request.scope);
      return "execute";
    }).immediate();
  }

  /**
   * Record a submenu_missing abort (enter already proven 0 by the caller).
   * Attempts 1 and 2 stay started+submenu_missing so a later idle tick can
   * claim again. The third miss becomes terminal `failed` and is not retried.
   */
  markYskSubmenuMissing(scope: string, diagnostics: string | null, nowMs: number): { terminal: boolean; attempts: number } {
    const read = this.db.prepare("SELECT * FROM pm_send_custody WHERE scope = ?");
    return this.db.transaction((): { terminal: boolean; attempts: number } => {
      const existing = read.get(scope) as CustodyRow | undefined;
      if (!existing || existing.state !== "started") {
        return { terminal: existing?.reason === "failed", attempts: existing?.attempts ?? 0 };
      }
      if (existing.attempts >= 3) {
        this.db.prepare(`
          UPDATE pm_send_custody
          SET state = 'ambiguous', reason = 'failed', detail = ?, updated_at = ?
          WHERE scope = ?
        `).run(diagnostics, nowMs, scope);
        return { terminal: true, attempts: existing.attempts };
      }
      this.db.prepare(`
        UPDATE pm_send_custody
        SET reason = 'submenu_missing', detail = ?, updated_at = ?
        WHERE scope = ? AND state = 'started'
      `).run(diagnostics, nowMs, scope);
      return { terminal: false, attempts: existing.attempts };
    }).immediate();
  }

  getSendCustody(scope: string): CustodyRow | null {
    return (this.db.prepare("SELECT * FROM pm_send_custody WHERE scope = ?").get(scope) as CustodyRow | undefined) ?? null;
  }

  /**
   * Age out ONLY proven-unissued custody (`refused_zero_effect`: nothing was ever written to a
   * pane, so forgetting it cannot change what a retry does). `started`, `ambiguous`, `queued`
   * and `accepted` rows are the evidence that a key was consumed or is UNKNOWN; deleting them
   * would let an old key execute anew, so they are kept (a few hundred bytes each).
   */
  pruneSendCustody(olderThanMs: number): number {
    return this.db
      .prepare("DELETE FROM pm_send_custody WHERE state = 'refused_zero_effect' AND updated_at < ?")
      .run(olderThanMs).changes;
  }

  /**
   * Bound the operational event log. MoP events are diagnostics, not durable
   * product records; keeping the newest rows and a short time window prevents
   * synchronous hook/API reads from starving the event loop indefinitely.
   */
  pruneEvents(maxRows: number = 200_000, maxAgeDays: number = 14): number {
    const safeMaxRows = Math.max(1_000, Math.floor(maxRows));
    const safeMaxAgeDays = Math.max(1, Math.floor(maxAgeDays));
    // SQLite otherwise walks the rowid table through 200k payload-bearing rows
    // before HTTP startup. The existing slot index includes rowids: sorting its
    // compact, covering entries preserves the exact ID cutoff without loading
    // event payload pages (or building a new index during first boot).
    const cutoff = this.db
      .prepare("SELECT id FROM events INDEXED BY idx_events_slot ORDER BY id DESC LIMIT 1 OFFSET ?")
      .get(safeMaxRows - 1) as { id: number } | undefined;

    const result = cutoff
      ? this.db.prepare(`
          DELETE FROM events
          WHERE id < ?
             OR timestamp < strftime('%Y-%m-%dT%H:%M:%f', 'now', ?)
        `).run(cutoff.id, `-${safeMaxAgeDays} days`)
      : this.db.prepare(`
          DELETE FROM events
          WHERE timestamp < strftime('%Y-%m-%dT%H:%M:%f', 'now', ?)
        `).run(`-${safeMaxAgeDays} days`);

    this.db.pragma("wal_checkpoint(PASSIVE)");
    this.db.pragma("optimize");
    return result.changes;
  }

  markProcessed(eventId: number): void {
    this.db.prepare("UPDATE events SET processed = 1 WHERE id = ?").run(eventId);
  }

  /**
   * Dedup helper for notifyEscalation — returns the most recent
   * `escalation` event row for (slot, issueNum) within the timestamp
   * window, or undefined if none. Payload match uses LIKE on the
   * JSON-serialized `"issue":N` substring (cheap; payload is < 500 chars).
   */
  getRecentEscalation(
    slot: number,
    issueNum: number,
    sinceIso: string
  ): { id: number; timestamp: string } | undefined {
    return this.db
      .prepare(
        `SELECT id, timestamp FROM events
         WHERE slot = ? AND event_type = 'escalation'
           AND timestamp > ?
           AND payload LIKE ?
         ORDER BY id DESC LIMIT 1`
      )
      .get(slot, sinceIso, `%"issue":${issueNum}%`) as
      | { id: number; timestamp: string }
      | undefined;
  }

  // ─── Slot State ──────────────────────────────────────────

  getSlot(slot: number): SlotState | undefined {
    const row = this.db
      .prepare("SELECT * FROM slots WHERE slot = ?")
      .get(slot) as (Record<string, unknown> & { dnd: number; occupied: number; idle: number }) | undefined;

    if (!row) return undefined;

    return {
      ...row,
      dnd: Boolean(row.dnd),
      occupied: Boolean(row.occupied),
      idle: Boolean(row.idle),
    } as unknown as SlotState;
  }

  getAllSlots(): SlotState[] {
    const rows = this.db
      .prepare("SELECT * FROM slots ORDER BY slot")
      .all() as Array<Record<string, unknown> & { dnd: number; occupied: number; idle: number }>;

    return rows.map((row) => ({
      ...row,
      dnd: Boolean(row.dnd),
      occupied: Boolean(row.occupied),
      idle: Boolean(row.idle),
    })) as unknown as SlotState[];
  }

  // In-memory by design: after a server restart, quiet time must be observed anew.
  private exitQuietSince = new Map<number, number>();

  exitQuietReady(slot: number, now = Date.now()): boolean {
    const row = this.getSlot(slot);
    if (!row || !row.idle || row.active_turn_state !== "inactive") {
      this.exitQuietSince.delete(slot);
      return false;
    }
    const since = this.exitQuietSince.get(slot);
    if (since === undefined) { this.exitQuietSince.set(slot, now); return false; }
    return now - since >= 60_000;
  }

  updateSlot(slot: number, updates: Partial<SlotState>): void {
    const allowedFields = [
      "name", "session_id", "task", "last_activity", "dnd", "idle", "activity",
      "active_turn_id", "active_turn_started_at", "active_turn_state", "last_meaningful_work_at",
    ];
    this.updateSlotFields(slot, updates, allowedFields);
  }

  private updateAssignmentState(
    slot: number,
    updates: Partial<SlotState>
  ): void {
    this.updateSlotFields(slot, updates, [
      "status", "occupied", "session_id", "task", "repository_id", "issue",
      "branch", "branch_ref", "pr", "head_sha", "assignment_epoch",
      "assigned_at", "work_kind", "handoff_id", "claimed_at", "dnd", "idle", "activity", "active_turn_id",
      "active_turn_started_at", "active_turn_state",
    ]);
  }

  private updateSlotFields(
    slot: number,
    updates: Partial<SlotState>,
    allowedFields: string[]
  ): void {
    const sets: string[] = [];
    const values: unknown[] = [];

    for (const [key, value] of Object.entries(updates)) {
      if (!allowedFields.includes(key)) continue;
      sets.push(`${key} = ?`);
      // Convert booleans to integers for SQLite
      values.push(typeof value === "boolean" ? (value ? 1 : 0) : value);
    }

    if (sets.length === 0) return;

    // Always update last_activity
    sets.push("last_activity = strftime('%Y-%m-%dT%H:%M:%f', 'now')");

    values.push(slot);
    this.db.prepare(`UPDATE slots SET ${sets.join(", ")} WHERE slot = ?`).run(...values);
    if (updates.idle === false || (updates.active_turn_state !== undefined && updates.active_turn_state !== "inactive")) {
      this.exitQuietSince.delete(slot);
    }
    this.exitQuietReady(slot);
  }

  /**
   * Internal final clear invoked only after NativeSlotReleaseCoordinator has
   * completed delivery and validated the owning pane's reset acknowledgement.
   * The complete tuple and exact epoch are compared in the same transaction;
   * hook session telemetry is deliberately not an ownership predicate.
   */
  commitNativeRelease(
    slot: number,
    expectedEpoch: number,
    expectedTupleInput: AssignmentTupleInput,
    effect?: {
      effect_id: string;
      request_digest: string;
      intended_main_head: string;
      quiescent?: boolean;
    },
  ): SlotMutationResult {
    if (!Number.isInteger(expectedEpoch)) {
      const current = this.getSlot(slot);
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "expected_epoch_required",
      };
    }
    const expectedTuple = normalizeAssignmentTuple(expectedTupleInput);
    if (!expectedTuple) {
      const current = this.getSlot(slot);
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "expected_tuple_required",
      };
    }
    if (effect && (
      typeof effect.effect_id !== "string"
      || effect.effect_id.trim() === ""
      || !/^[0-9a-f]{64}$/i.test(effect.request_digest)
      || !/^[0-9a-f]{40}$/i.test(effect.intended_main_head)
    )) {
      const current = this.getSlot(slot);
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "effect_receipt_malformed",
      };
    }
    let computedEffectDigest: string | undefined;
    if (effect) {
      try {
        computedEffectDigest = computeFamily2ReleaseDigest({
          effect_id: effect.effect_id,
          expected_epoch: expectedEpoch,
          expected_tuple: expectedTupleInput,
          intended_main_head: effect.intended_main_head,
        });
      } catch {
        const current = this.getSlot(slot);
        return {
          ok: false,
          conflict: true,
          assignment_epoch: current?.assignment_epoch ?? 0,
          idempotent: false,
          reason: "effect_receipt_malformed",
        };
      }
      if (computedEffectDigest !== effect.request_digest.toLowerCase()) {
        const current = this.getSlot(slot);
        return {
          ok: false,
          conflict: true,
          assignment_epoch: current?.assignment_epoch ?? 0,
          idempotent: false,
          reason: "effect_digest_mismatch",
        };
      }
    }

    return this.db.transaction((): SlotMutationResult => {
      if (effect) {
        let prior: NativeReleaseEffectReceipt | null;
        try {
          prior = this.getNativeReleaseEffectReceipt(effect.effect_id);
        } catch {
          const current = this.getSlot(slot);
          return {
            ok: false,
            conflict: true,
            assignment_epoch: current?.assignment_epoch ?? 0,
            idempotent: false,
            reason: "effect_receipt_malformed",
          };
        }
        if (prior) {
          const sameTuple = assignmentTupleMatches(
            normalizeAssignmentTuple(prior.expected_tuple),
            expectedTuple,
          );
          const current = this.getSlot(slot);
          if (
            prior.request_digest.toLowerCase() !== effect.request_digest.toLowerCase()
            || prior.slot !== slot
            || prior.expected_epoch !== expectedEpoch
            || prior.intended_main_head.toLowerCase() !== effect.intended_main_head.toLowerCase()
            || !sameTuple
          ) {
            return {
              ok: false,
              conflict: true,
              assignment_epoch: current?.assignment_epoch ?? prior.released_epoch,
              idempotent: false,
              reason: "effect_receipt_conflict",
            };
          }
          return {
            ok: true,
            conflict: false,
            assignment_epoch: prior.released_epoch,
            idempotent: true,
          };
        }
      }
      const current = this.getSlot(slot);
      const epoch = current?.assignment_epoch ?? 0;
      if (!current) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "epoch_mismatch" };
      }
      if (!current.occupied) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "slot_already_free_unverifiable",
        };
      }
      if (epoch !== expectedEpoch) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "epoch_mismatch" };
      }
      if (!assignmentTupleMatches(slotAssignmentTuple(current), expectedTuple)) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "observed_tuple_mismatch" };
      }
      if (current.active_turn_id !== null || current.active_turn_state !== "inactive") {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "active_turn" };
      }
      if (effect?.quiescent) {
        if (current.dnd) {
          return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "dnd_active" };
        }
        if (!current.idle || (current.activity !== null && current.activity !== "waiting_for_pm_direction")) {
          return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "productive_work" };
        }
      }

      this.updateAssignmentState(slot, {
        status: "free" as SlotStatus,
        occupied: false,
        task: null,
        repository_id: null,
        issue: null,
        branch: null,
        branch_ref: null,
        pr: null,
        head_sha: null,
        assigned_at: null,
        work_kind: null,
        handoff_id: null,
        claimed_at: null,
        dnd: false,
        idle: true,
        activity: null,
        active_turn_id: null,
        active_turn_started_at: null,
        active_turn_state: "inactive",
        assignment_epoch: epoch + 1,
      });
      // Existing SQLite databases retain the retired session_id column. Clear
      // that legacy telemetry in the same release CAS, but never read it as
      // assignment authority.
      this.db.prepare("UPDATE slots SET session_id = NULL WHERE slot = ?").run(slot);
      if (effect) {
        this.db.prepare(`
          INSERT INTO native_release_effect_receipts (
            effect_id, request_digest, slot, expected_epoch, released_epoch,
            expected_session_id, expected_tuple, intended_main_head
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        `).run(
          effect.effect_id,
          computedEffectDigest!,
          slot,
          expectedEpoch,
          epoch + 1,
          "",
          JSON.stringify({
            repository_id: expectedTuple.repository_id,
            issue: expectedTuple.issue,
            pr: expectedTuple.pr,
            branch: expectedTuple.branch,
            head_sha: expectedTuple.head_sha,
            work_kind: expectedTuple.work_kind,
            handoff_id: expectedTuple.handoff_id,
            claimed_at: expectedTuple.claimed_at,
          }),
          effect.intended_main_head.toLowerCase(),
        );
      }
      return { ok: true, conflict: false, assignment_epoch: epoch + 1, idempotent: false };
    })();
  }

  /**
   * Final no-pane release CAS for a stale completed lease.  This intentionally
   * shares the native release receipt table and transaction but has no relay,
   * reset, or pane side effect.  Task, DND, idle, activity, and hook-turn
   * predicates are rechecked inside the transaction.
   */
  commitNativeNoPaneRelease(
    slot: number,
    expectedEpoch: number,
    expectedTupleInput: AssignmentTupleInput,
    expectedTask: string,
    effect: { effect_id: string; request_digest: string; checkout_path: string },
  ): SlotMutationResult {
    const current = this.getSlot(slot);
    const expectedTuple = normalizeAssignmentTuple(expectedTupleInput);
    if (!Number.isInteger(expectedEpoch) || !expectedTuple
      || typeof expectedTask !== "string" || !expectedTask.trim()
      || !effect || typeof effect.effect_id !== "string" || !effect.effect_id.trim()
      || !/^[0-9a-f]{64}$/i.test(effect.request_digest)
      || typeof effect.checkout_path !== "string" || !effect.checkout_path.trim()) {
      return {
        ok: false, conflict: true, assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false, reason: "expected_tuple_required",
      };
    }
    let computedEffectDigest: string;
    try {
      computedEffectDigest = computeNoPaneReleaseDigest({
        effect_id: effect.effect_id,
        expected_epoch: expectedEpoch,
        expected_tuple: expectedTupleInput,
        expected_task: expectedTask,
        checkout_path: effect.checkout_path,
      });
    } catch {
      return {
        ok: false, conflict: true, assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false, reason: "effect_receipt_malformed",
      };
    }
    if (computedEffectDigest !== effect.request_digest.toLowerCase()) {
      return {
        ok: false, conflict: true, assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false, reason: "effect_digest_mismatch",
      };
    }

    return this.db.transaction((): SlotMutationResult => {
      let prior: NativeReleaseEffectReceipt | null;
      try {
        prior = this.getNativeReleaseEffectReceipt(effect.effect_id);
      } catch {
        return {
          ok: false, conflict: true, assignment_epoch: this.getSlot(slot)?.assignment_epoch ?? 0,
          idempotent: false, reason: "effect_receipt_malformed",
        };
      }
      if (prior) {
        const priorTuple = normalizeAssignmentTuple(prior.expected_tuple);
        const priorValue = prior.expected_tuple as AssignmentTupleInput & { task?: unknown };
        const same = prior.slot === slot
          && prior.expected_epoch === expectedEpoch
          && prior.request_digest.toLowerCase() === effect.request_digest.toLowerCase()
          && prior.intended_main_head === ""
          && assignmentTupleMatches(priorTuple, expectedTuple)
          && priorValue.task === expectedTask.trim();
        if (!same) {
          return {
            ok: false, conflict: true,
            assignment_epoch: this.getSlot(slot)?.assignment_epoch ?? prior.released_epoch,
            idempotent: false, reason: "effect_receipt_conflict",
          };
        }
        return {
          ok: true, conflict: false, assignment_epoch: prior.released_epoch, idempotent: true,
        };
      }

      const live = this.getSlot(slot);
      const epoch = live?.assignment_epoch ?? 0;
      if (!live || !live.occupied) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "slot_already_free_unverifiable" };
      }
      if (epoch !== expectedEpoch) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "epoch_mismatch" };
      }
      if (!assignmentTupleMatches(slotAssignmentTuple(live), expectedTuple)) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "observed_tuple_mismatch" };
      }
      // Compare the task modulo surrounding whitespace on BOTH sides: the
      // stored task may itself carry trailing/leading whitespace, so a
      // byte-identical caller value used to be rejected forever
      // (`live.task !== expectedTask.trim()`). Genuinely different text still
      // refuses; the durable effect identity keeps binding the caller's exact
      // value through the digest.
      if ((live.task ?? "").trim() !== expectedTask.trim()) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "task_mismatch" };
      }
      if (live.dnd) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "dnd_active" };
      }
      if (live.active_turn_id !== null || live.active_turn_state !== "inactive") {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "active_turn" };
      }
      if (!live.idle || (live.activity !== null && live.activity !== "waiting_for_pm_direction")) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "productive_work" };
      }

      this.updateAssignmentState(slot, {
        status: "free" as SlotStatus,
        occupied: false,
        task: null,
        repository_id: null,
        issue: null,
        branch: null,
        branch_ref: null,
        pr: null,
        head_sha: null,
        assigned_at: null,
        work_kind: null,
        handoff_id: null,
        claimed_at: null,
        dnd: false,
        idle: true,
        activity: null,
        active_turn_id: null,
        active_turn_started_at: null,
        active_turn_state: "inactive",
        assignment_epoch: epoch + 1,
      });
      this.db.prepare("UPDATE slots SET session_id = NULL WHERE slot = ?").run(slot);
      this.db.prepare(`
        INSERT INTO native_release_effect_receipts (
          effect_id, request_digest, slot, expected_epoch, released_epoch,
          expected_session_id, expected_tuple, intended_main_head
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
      `).run(
        effect.effect_id,
        computedEffectDigest,
        slot,
        expectedEpoch,
        epoch + 1,
        "",
        JSON.stringify({
          ...expectedTuple,
          task: expectedTask.trim(),
          checkout_path: effect.checkout_path,
        }),
        "",
      );
      this.logEvent(slot, "slot_released_no_pane", null, null, {
        assignment_epoch: expectedEpoch,
        released_epoch: epoch + 1,
        expected_tuple: { ...expectedTuple, task: expectedTask.trim() },
        effect_id: effect.effect_id,
        request_digest: computedEffectDigest,
        checkout_path: effect.checkout_path,
        delivery: "none",
      });
      return { ok: true, conflict: false, assignment_epoch: epoch + 1, idempotent: false };
    })();
  }

  /** Read one durable native release receipt by immutable effect identity. */
  getNativeReleaseEffectReceipt(effectId: string): NativeReleaseEffectReceipt | null {
    if (typeof effectId !== "string" || effectId.trim() === "") return null;
    const row = this.db.prepare(`
      SELECT effect_id, request_digest, slot, expected_epoch, released_epoch,
             expected_tuple, intended_main_head, created_at
      FROM native_release_effect_receipts
      WHERE effect_id = ?
    `).get(effectId) as {
      effect_id: string;
      request_digest: string;
      slot: number;
      expected_epoch: number;
      released_epoch: number;
      expected_tuple: string;
      intended_main_head: string;
      created_at: string;
    } | undefined;
    if (!row) return null;
    let expectedTuple: AssignmentTupleInput;
    try {
      const parsed = JSON.parse(row.expected_tuple) as AssignmentTupleInput;
      expectedTuple = parsed;
    } catch (error) {
      throw new Error(`native release effect receipt ${effectId} has malformed tuple`, { cause: error });
    }
    return { ...row, expected_tuple: expectedTuple };
  }

  /**
   * Mint (or read back) one durable assignment-effect intent.
   *
   * A repeated mint of the same immutable binding is idempotent so a crashed
   * or retried invocation resumes the existing intent instead of minting a
   * second assignment. A different binding under the same effect id is a
   * conflict and must never overwrite the committed row.
   */
  mintAssignmentEffectIntent(intent: {
    effect_id: string;
    request_digest: string;
    slot: number;
    selection_class: string;
    before_epoch: number;
    desired_tuple: AssignmentTupleInput;
    task_digest: string;
  }): { ok: boolean; conflict: boolean; reason?: string; intent?: AssignmentEffectIntent } {
    if (typeof intent.effect_id !== "string" || intent.effect_id.trim() === "") {
      return { ok: false, conflict: true, reason: "invalid_effect_id" };
    }
    const existing = this.getAssignmentEffectIntent(intent.effect_id);
    if (existing) {
      if (existing.request_digest === intent.request_digest && existing.slot === intent.slot) {
        return { ok: true, conflict: false, intent: existing };
      }
      return { ok: false, conflict: true, reason: "effect_binding_conflict", intent: existing };
    }
    this.db.prepare(`
      INSERT INTO assignment_effect_intents (
        effect_id, request_digest, slot, selection_class, state,
        before_epoch, committed_epoch, desired_tuple, task_digest, delivery_receipt
      ) VALUES (?, ?, ?, ?, 'planned', ?, NULL, ?, ?, '{"custody":"unissued"}')
    `).run(
      intent.effect_id,
      intent.request_digest,
      intent.slot,
      intent.selection_class,
      intent.before_epoch,
      JSON.stringify(intent.desired_tuple),
      intent.task_digest,
    );
    return { ok: true, conflict: false, intent: this.getAssignmentEffectIntent(intent.effect_id) ?? undefined };
  }

  /** Read one durable assignment-effect intent by immutable effect identity. */
  getAssignmentEffectIntent(effectId: string): AssignmentEffectIntent | null {
    if (typeof effectId !== "string" || effectId.trim() === "") return null;
    const row = this.db.prepare(`
      SELECT effect_id, request_digest, slot, selection_class, state,
             before_epoch, committed_epoch, desired_tuple, task_digest,
             delivery_receipt, displaced_tuple, created_at, delivered_at
      FROM assignment_effect_intents
      WHERE effect_id = ?
    `).get(effectId) as {
      effect_id: string;
      request_digest: string;
      slot: number;
      selection_class: string;
      state: AssignmentEffectState;
      before_epoch: number;
      committed_epoch: number | null;
      desired_tuple: string;
      task_digest: string;
      delivery_receipt: string | null;
      displaced_tuple: string | null;
      created_at: string;
      delivered_at: string | null;
    } | undefined;
    if (!row) return null;
    let desiredTuple: AssignmentTupleInput;
    try {
      desiredTuple = JSON.parse(row.desired_tuple) as AssignmentTupleInput;
    } catch (error) {
      throw new Error(`assignment effect intent ${effectId} has malformed tuple`, { cause: error });
    }
    // Rows created before the displaced_tuple migration read back NULL
    // (the column defaults NULL). The migration runs at construction, so
    // the column always exists here.
    return { ...row, desired_tuple: desiredTuple };
  }

  /**
   * Record the displaced prior lane on a planned intent, BEFORE the
   * ownership overwrite commits, so every later resume can unwind its
   * labels even if this invocation crashes before delivery. Overwriting
   * the same JSON twice is idempotent. Never touches ownership, epochs,
   * turns, or delivery state.
   */
  recordAssignmentEffectDisplaced(
    effectId: string,
    displaced: { issue: number; repository_id: string | null } | null,
  ): void {
    this.db.prepare(`
      UPDATE assignment_effect_intents
      SET displaced_tuple = ?
      WHERE effect_id = ? AND state = 'planned'
    `).run(displaced === null ? null : JSON.stringify(displaced), effectId);
  }

  /**
   * Read-only duplicate check for pre-decision gating: which OTHER occupied
   * slots hold the desired issue/PR/branch. The atomic commit path
   * re-checks inside its own transaction; this exists so a refusal can
   * happen BEFORE any clear/interrupt/delivery side effect.
   */
  duplicateHolders(slot: number, desiredTupleInput: AssignmentTupleInput): number[] {
    const desiredTuple = normalizeAssignmentTuple(desiredTupleInput);
    if (!desiredTuple) return [];
    const owners = this.db.prepare(`
      SELECT slot
      FROM slots
      WHERE occupied = 1
        AND repository_id = ?
        AND slot != ?
        AND (
          (? IS NOT NULL AND pr = ?)
          OR (? IS NOT NULL AND issue = ?)
          OR (? IS NOT NULL AND branch_ref = ?)
        )
      ORDER BY slot
    `).all(
      desiredTuple.repository_id,
      slot,
      desiredTuple.pr, desiredTuple.pr,
      desiredTuple.issue, desiredTuple.issue,
      desiredTuple.branch_ref, desiredTuple.branch_ref,
    ) as Array<{ slot: number }>;
    return owners.map((owner) => owner.slot);
  }

  /**
   * Read-only: which issue did MoP assign for this PR? Matches recorded
   * assignment tuples by pr first, then by branch (covers `new_issue`
   * assignments minted before the slot opened its PR). More than one distinct
   * issue is ambiguous and yields no issue. A row whose issue equals the PR
   * number (repro/rework lanes keyed by PR) is not an issue link and is skipped.
   */
  resolveIssueForPr(
    repository: string,
    pr: number | null,
    branch: string | null,
  ): { issue: number | null; source: "pr" | "branch" | null; ambiguous: boolean } {
    const bareRepo = repository.startsWith("github:") ? repository.slice(7) : repository;
    const repos = ["heydonna-app/heydonna-app", "Scribie/heydonna-app"].includes(bareRepo)
      ? ["heydonna-app/heydonna-app", "github:heydonna-app/heydonna-app", "Scribie/heydonna-app", "github:Scribie/heydonna-app"]
      : [bareRepo, `github:${bareRepo}`];
    // Only established delivery is evidence (CTO REVISE 2026-10-03 09:01 IST):
    // planned / pending_delivery intents never resolve an issue.
    const rows = (field: "pr" | "branch", value: number | string) => this.db.prepare(`
      SELECT selection_class,
             json_extract(desired_tuple, '$.issue') AS issue,
             json_extract(desired_tuple, '$.pr') AS pr
      FROM assignment_effect_intents
      WHERE state = 'delivered' AND committed_epoch IS NOT NULL
        AND json_extract(desired_tuple, '$.repository_id') IN (${repos.map(() => "?").join(", ")})
        AND json_extract(desired_tuple, '$.${field}') = ?
    `).all(...repos, value) as Array<{ selection_class: string; issue: number | null; pr: number | null }>;
    const decide = (issues: number[], source: "pr" | "branch") => {
      const distinct = [...new Set(issues)];
      if (distinct.length === 1) return { issue: distinct[0], source, ambiguous: false };
      if (distinct.length > 1) return { issue: null, source, ambiguous: true };
      return null;
    };
    if (pr !== null && pr !== undefined) {
      const byPr = rows("pr", pr)
        .filter((r) => r.issue !== null && Number(r.issue) !== pr)
        .map((r) => Number(r.issue));
      const hit = decide(byPr, "pr");
      if (hit) return hit;
    }
    if (branch) {
      const onBranch = rows("branch", branch);
      // A branch reused for a different recorded PR is stale/conflicting.
      if (onBranch.some((r) => r.pr !== null && Number(r.pr) !== pr)) {
        return { issue: null, source: "branch", ambiguous: true };
      }
      const lineage = onBranch
        .filter((r) => r.selection_class === "new_issue" && r.issue !== null && Number(r.issue) !== pr)
        .map((r) => Number(r.issue));
      const hit = decide(lineage, "branch");
      if (hit) return hit;
    }
    return { issue: null, source: null, ambiguous: false };
  }

  /** Claim one delivery before its external effect; legacy NULL is unknown. */
  claimAssignmentDelivery(effectId: string): boolean {
    return this.db.prepare(`
      UPDATE assignment_effect_intents SET delivery_receipt = '{"custody":"unknown"}'
      WHERE effect_id = ? AND state = 'pending_delivery'
        AND json_valid(delivery_receipt) AND json_extract(delivery_receipt, '$.custody') = 'unissued'
    `).run(effectId).changes === 1;
  }

  recordAssignmentDelivery(effectId: string, receipt: Record<string, unknown>, verified: boolean): void {
    this.db.prepare(`
      UPDATE assignment_effect_intents SET delivery_receipt = ?
      WHERE effect_id = ? AND state = 'pending_delivery'
        AND delivery_receipt = '{"custody":"unknown"}'
    `).run(JSON.stringify({ custody: verified ? "delivered" : receipt.outcome === "refused_pre_effect" ? "unissued" : "unknown", receipt }), effectId);
  }

  /** Advance a minted intent to pending-delivery once ownership is committed. */
  markAssignmentEffectCommitted(effectId: string, committedEpoch: number): void {
    this.db.prepare(`
      UPDATE assignment_effect_intents
      SET state = 'pending_delivery', committed_epoch = ?
      WHERE effect_id = ? AND state = 'planned'
    `).run(committedEpoch, effectId);
  }

  /** Finalize an intent only after both readbacks have passed. */
  markAssignmentEffectDelivered(effectId: string, deliveryReceipt: string): void {
    this.db.prepare(`
      UPDATE assignment_effect_intents
      SET state = 'delivered',
          delivery_receipt = ?,
          delivered_at = strftime('%Y-%m-%dT%H:%M:%f', 'now')
      WHERE effect_id = ?
    `).run(deliveryReceipt, effectId);
  }

  assignSlot(
    slot: number,
    task: string,
    repositoryId: string | number | null,
    issue: number | null,
    branch: string | null,
    pr: number | null = null,
    headSha: string | null = null,
    expectedEpoch?: number,
    workKind: string | null = null,
    handoffId: string | null = null,
    requireFree = false,
  ): SlotMutationResult {
    const current = this.getSlot(slot);
    if (!Number.isInteger(expectedEpoch)) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "expected_epoch_required",
      };
    }
    const normalizedRepositoryId = normalizeRepositoryId(repositoryId);
    if (!normalizedRepositoryId) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "invalid_repository_id",
      };
    }
    const branchIdentity = normalizeBranchIdentity(branch);
    if (!branchIdentity) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "invalid_branch_ref",
      };
    }
    const normalizedIssue = Number.isInteger(issue) && Number(issue) > 0
      ? Number(issue)
      : null;
    const normalizedPr = Number.isInteger(pr) && Number(pr) > 0
      ? Number(pr)
      : null;
    const normalizedWorkKind = typeof workKind === "string" ? workKind.trim() : workKind;
    const normalizedHandoffId = typeof handoffId === "string" ? handoffId.trim() : handoffId;
    if (
      (workKind !== null && typeof workKind !== "string")
      || (handoffId !== null && typeof handoffId !== "string")
      || (normalizedWorkKind !== null && normalizedWorkKind.length === 0)
      || (normalizedWorkKind !== null && !ASSIGNMENT_WORK_KINDS.has(normalizedWorkKind))
      || (normalizedHandoffId !== null && normalizedHandoffId.length === 0)
      || ((normalizedWorkKind === null) !== (normalizedHandoffId === null))
    ) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "invalid_assignment_metadata",
      };
    }

    return this.db.transaction((): SlotMutationResult => {
      const current = this.getSlot(slot);
      const epoch = current?.assignment_epoch ?? 0;
      if (!current || epoch !== expectedEpoch) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "epoch_mismatch" };
      }
      if (requireFree && current.occupied) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "slot_already_occupied",
          owner_slots: [slot],
        };
      }
      // Ownership projection can be FREE while a hook-authoritative turn is
      // still running. Never admit a replacement over that live turn.
      if (requireFree && !current.occupied && (
        current.active_turn_id !== null
        || current.active_turn_state !== "inactive"
      )) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "active_turn",
        };
      }
      const metadataMatches = normalizedWorkKind === null
        ? current.work_kind === null && current.handoff_id === null
        : current.work_kind === normalizedWorkKind
          && current.handoff_id === normalizedHandoffId;
      const idempotent = current.occupied
        && current.repository_id === normalizedRepositoryId
        && current.issue === normalizedIssue
        && current.pr === normalizedPr
        && current.branch_ref === branchIdentity.branchRef
        && current.head_sha === headSha
        && metadataMatches;
      if (current.occupied) {
        if (idempotent) {
          return {
            ok: true,
            conflict: false,
            assignment_epoch: epoch,
            idempotent: true,
          };
        }
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "slot_already_occupied",
          owner_slots: [slot],
        };
      }

      const owners = this.db.prepare(`
        SELECT slot, issue, pr, branch_ref
        FROM slots
        WHERE occupied = 1
          AND repository_id = ?
          AND slot != ?
          AND (
            (? IS NOT NULL AND pr = ?)
            OR (? IS NOT NULL AND issue = ?)
            OR (? IS NOT NULL AND branch_ref = ?)
          )
        ORDER BY slot
      `).all(
        normalizedRepositoryId,
        slot,
        normalizedPr, normalizedPr,
        normalizedIssue, normalizedIssue,
        branchIdentity.branchRef, branchIdentity.branchRef
      ) as Array<{
        slot: number;
        issue: number | null;
        pr: number | null;
        branch_ref: string | null;
      }>;
      if (owners.length > 0) {
        const ownerConflicts = owners.map((owner) => ({
          slot: owner.slot,
          matching_fields: [
            ...(normalizedIssue !== null && owner.issue === normalizedIssue
              ? ["issue" as const]
              : []),
            ...(normalizedPr !== null && owner.pr === normalizedPr
              ? ["pr" as const]
              : []),
            ...(branchIdentity.branchRef !== null
              && owner.branch_ref === branchIdentity.branchRef
              ? ["branch_ref" as const]
              : []),
          ],
        }));
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "target_already_assigned",
          owner_slots: ownerConflicts.map((owner) => owner.slot),
          owner_conflicts: ownerConflicts,
        };
      }

      const nextEpoch = epoch + 1;
      const assignmentTime = new Date().toISOString();
      try {
        this.updateAssignmentState(slot, {
          status: "active" as SlotStatus,
          occupied: true,
          task,
          repository_id: normalizedRepositoryId,
          issue: normalizedIssue,
          branch: branchIdentity.branch,
          branch_ref: branchIdentity.branchRef,
          pr: normalizedPr,
          head_sha: headSha,
          assignment_epoch: nextEpoch,
          assigned_at: assignmentTime,
          work_kind: normalizedWorkKind,
          handoff_id: normalizedHandoffId,
          claimed_at: assignmentTime,
          dnd: false,
        });
        // Keep the retired column empty without making it part of ownership.
        this.db.prepare("UPDATE slots SET session_id = NULL WHERE slot = ?").run(slot);
      } catch (error) {
        if (
          error instanceof Error
          && error.message.includes("UNIQUE constraint failed")
        ) {
          const racedOwners = this.db.prepare(`
            SELECT slot, issue, pr, branch_ref
            FROM slots
            WHERE occupied = 1
              AND repository_id = ?
              AND slot != ?
              AND (
                (? IS NOT NULL AND pr = ?)
                OR (? IS NOT NULL AND issue = ?)
                OR (? IS NOT NULL AND branch_ref = ?)
              )
            ORDER BY slot
          `).all(
            normalizedRepositoryId,
            slot,
            normalizedPr, normalizedPr,
            normalizedIssue, normalizedIssue,
            branchIdentity.branchRef, branchIdentity.branchRef
          ) as Array<{
            slot: number;
            issue: number | null;
            pr: number | null;
            branch_ref: string | null;
          }>;
          const ownerConflicts = racedOwners.map((owner) => ({
            slot: owner.slot,
            matching_fields: [
              ...(normalizedIssue !== null && owner.issue === normalizedIssue
                ? ["issue" as const]
                : []),
              ...(normalizedPr !== null && owner.pr === normalizedPr
                ? ["pr" as const]
                : []),
              ...(branchIdentity.branchRef !== null
                && owner.branch_ref === branchIdentity.branchRef
                ? ["branch_ref" as const]
                : []),
            ],
          }));
          return {
            ok: false,
            conflict: true,
            assignment_epoch: epoch,
            idempotent: false,
            reason: "target_already_assigned",
            owner_slots: ownerConflicts.map((owner) => owner.slot),
            owner_conflicts: ownerConflicts,
          };
        }
        throw error;
      }
      return {
        ok: true,
        conflict: false,
        assignment_epoch: nextEpoch,
        idempotent: false,
      };
    })();
  }

  /**
   * Assign one GitHub issue to a numbered slot with the minimum PM contract.
   *
   * Epochs and the extended owner tuple remain internal telemetry.  They are
   * deliberately not caller preconditions: the only assignment conflict is
   * the same issue already being owned by another slot.
   */
  assignIssueToSlot(
    slot: number,
    issue: number,
    task: string,
    repositoryId: string | number,
    options: { forceOverOccupied?: boolean } = {},
  ): SlotMutationResult {
    const normalizedIssue = Number.isInteger(issue) && issue > 0 ? issue : null;
    const normalizedRepositoryId = normalizeRepositoryId(repositoryId);
    const current = this.getSlot(slot);
    if (normalizedIssue === null) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "invalid_issue",
      };
    }
    if (!normalizedRepositoryId) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "invalid_repository_id",
      };
    }

    return this.db.transaction((): SlotMutationResult => {
      const before = this.getSlot(slot);
      const epoch = before?.assignment_epoch ?? 0;
      if (!before) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "invalid_slot",
        };
      }

      const duplicate = this.db.prepare(`
        SELECT slot FROM slots
        WHERE occupied = 1 AND issue = ? AND slot != ?
        ORDER BY slot LIMIT 1
      `).get(normalizedIssue, slot) as { slot: number } | undefined;
      if (duplicate) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "target_already_assigned",
          owner_slots: [duplicate.slot],
        };
      }

      if (before.occupied && before.issue === normalizedIssue) {
        return {
          ok: true,
          conflict: false,
          assignment_epoch: epoch,
          idempotent: true,
        };
      }

      const predecessor: SlotPredecessorContext | null = before.occupied
        ? {
            issue: before.issue,
            pr: before.pr,
            task: before.task,
            active_turn_id: before.active_turn_id,
            active_turn_state: before.active_turn_state,
            activity: before.activity,
            idle: before.idle,
            claimed_at: before.claimed_at,
          }
        : null;

      // Release-first invariant: a live owner must be released (or the caller
      // must force the transition explicitly) before a replacement assignment
      // commits. Without this the epoch advanced while the predecessor session
      // was never cleared, leaving the slot carrying the previous lane residue.
      if (before.occupied && !options.forceOverOccupied) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "slot_already_occupied",
          owner_slots: [slot],
          predecessor,
        };
      }
      const assignedAt = new Date().toISOString();
      this.updateAssignmentState(slot, {
        status: "active" as SlotStatus,
        occupied: true,
        task,
        repository_id: normalizedRepositoryId,
        issue: normalizedIssue,
        branch: null,
        branch_ref: null,
        pr: null,
        head_sha: null,
        assignment_epoch: epoch + 1,
        assigned_at: assignedAt,
        work_kind: null,
        handoff_id: null,
        claimed_at: assignedAt,
        dnd: false,
        idle: false,
        activity: null,
        active_turn_id: null,
        active_turn_started_at: null,
        active_turn_state: "inactive",
      });
      this.db.prepare("UPDATE slots SET session_id = NULL WHERE slot = ?").run(slot);
      return {
        ok: true,
        conflict: false,
        assignment_epoch: epoch + 1,
        idempotent: false,
        predecessor,
      };
    })();
  }

  /**
   * Rebind an occupied assignment through the existing assignment authority.
   * The expected tuple is checked under the SQLite transaction; a successful
   * rebind advances the ownership epoch exactly once.  A retry after a lost
   * response is acknowledged only when the desired tuple is already present at
   * the next epoch.
   */
  rebindSlot(
    slot: number,
    expectedEpoch: number,
    expectedTupleInput: AssignmentTupleInput,
    desiredTupleInput: AssignmentTupleInput,
    task?: string | null,
  ): SlotMutationResult {
    const currentBeforeValidation = this.getSlot(slot);
    const expectedTuple = normalizeAssignmentTuple(expectedTupleInput);
    const desiredTuple = normalizeAssignmentTuple(desiredTupleInput);
    if (!expectedTuple || !desiredTuple) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: currentBeforeValidation?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "observed_tuple_mismatch",
      };
    }
    if (!Number.isInteger(expectedEpoch)) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: currentBeforeValidation?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "expected_epoch_required",
      };
    }
    if (expectedTuple.repository_id !== desiredTuple.repository_id) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: currentBeforeValidation?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "invalid_repository_id",
      };
    }

    return this.db.transaction((): SlotMutationResult => {
      const current = this.getSlot(slot);
      const epoch = current?.assignment_epoch ?? 0;
      const currentTuple = current ? slotAssignmentTuple(current) : null;
      if (!current || !current.occupied) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "slot_not_occupied" };
      }

      // There is no durable operation receipt from which to reconstruct the
      // prior tuple after a lost response. A retry therefore has to present
      // the same current epoch and complete expected tuple; an E+1 replay is
      // typed drift rather than an acknowledgement of an unverifiable write.
      if (epoch !== expectedEpoch) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "epoch_mismatch" };
      }
      if (!assignmentTupleMatches(currentTuple, expectedTuple)) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "observed_tuple_mismatch" };
      }
      if (current.active_turn_id !== null || current.active_turn_state !== "inactive") {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "active_turn" };
      }
      if (assignmentTupleMatches(currentTuple, desiredTuple)) {
        return { ok: true, conflict: false, assignment_epoch: epoch, idempotent: true };
      }

      const owners = this.db.prepare(`
        SELECT slot, issue, pr, branch_ref
        FROM slots
        WHERE occupied = 1
          AND repository_id = ?
          AND slot != ?
          AND (
            (? IS NOT NULL AND pr = ?)
            OR (? IS NOT NULL AND issue = ?)
            OR (? IS NOT NULL AND branch_ref = ?)
          )
        ORDER BY slot
      `).all(
        desiredTuple.repository_id,
        slot,
        desiredTuple.pr, desiredTuple.pr,
        desiredTuple.issue, desiredTuple.issue,
        desiredTuple.branch_ref, desiredTuple.branch_ref,
      ) as Array<{ slot: number; issue: number | null; pr: number | null; branch_ref: string | null }>;
      if (owners.length > 0) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "target_already_assigned",
          owner_slots: owners.map((owner) => owner.slot),
          owner_conflicts: owners.map((owner) => ({
            slot: owner.slot,
            matching_fields: [
              ...(desiredTuple.issue !== null && owner.issue === desiredTuple.issue ? ["issue" as const] : []),
              ...(desiredTuple.pr !== null && owner.pr === desiredTuple.pr ? ["pr" as const] : []),
              ...(desiredTuple.branch_ref !== null && owner.branch_ref === desiredTuple.branch_ref ? ["branch_ref" as const] : []),
            ],
          })),
        };
      }

      try {
        this.updateAssignmentState(slot, {
          status: "active" as SlotStatus,
          occupied: true,
          task: task ?? current.task,
          repository_id: desiredTuple.repository_id,
          issue: desiredTuple.issue,
          branch: desiredTuple.branch,
          branch_ref: desiredTuple.branch_ref,
          pr: desiredTuple.pr,
          head_sha: desiredTuple.head_sha,
          assignment_epoch: epoch + 1,
          assigned_at: laneAssignedAt(current, desiredTuple),
          work_kind: desiredTuple.work_kind,
          handoff_id: desiredTuple.handoff_id,
          claimed_at: desiredTuple.claimed_at,
          dnd: current.dnd,
        });
      } catch (error) {
        if (error instanceof Error && error.message.includes("UNIQUE constraint failed")) {
          return {
            ok: false,
            conflict: true,
            assignment_epoch: epoch,
            idempotent: false,
            reason: "target_already_assigned",
          };
        }
        throw error;
      }

      return { ok: true, conflict: false, assignment_epoch: epoch + 1, idempotent: false };
    })();
  }

  /**
   * Simple assignment overwrite (Rajiv directive 2026-09-23 15:57): one
   * slot, one lane. The ONLY refusal is a lane already bound to another
   * occupied slot (`duplicate_assignment`, naming that slot). An occupied
   * target is implicitly released and reassigned in ONE atomic write: prior
   * tuple captured, turn pointer cleared, new tuple committed, epoch bumped
   * exactly once. Same-slot same-lane is idempotent. The pane worktree is
   * never touched here; the caller records its observed state in the audit
   * event and delivers the new task through the normal path.
   */
  assignSlotSimple(
    slot: number,
    desiredTupleInput: AssignmentTupleInput,
    task: string,
  ): SlotMutationResult {
    const currentBeforeValidation = this.getSlot(slot);
    const desiredTuple = normalizeAssignmentTuple(desiredTupleInput);
    if (!desiredTuple) {
      return {
        ok: false,
        conflict: true,
        assignment_epoch: currentBeforeValidation?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "observed_tuple_mismatch",
      };
    }

    return this.db.transaction((): SlotMutationResult => {
      const current = this.getSlot(slot);
      const epoch = current?.assignment_epoch ?? 0;
      if (!current) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "invalid_slot" };
      }
      const currentTuple = slotAssignmentTuple(current);
      if (assignmentTupleMatches(currentTuple, desiredTuple)) {
        return { ok: true, conflict: false, assignment_epoch: epoch, idempotent: true };
      }
      const predecessor: SlotPredecessorContext = {
        issue: current.issue,
        pr: current.pr,
        task: current.task,
        active_turn_id: current.active_turn_id,
        active_turn_state: current.active_turn_state,
        activity: current.activity,
        idle: current.idle,
        claimed_at: current.claimed_at,
      };
      // Force displaces conflicting owners: any OTHER occupied slot holding
      // the desired issue/PR/branch is the ONE invariant violation: refuse
      // with duplicate_assignment naming that slot. Releasing one lane to
      // take it on another slot is an explicit release-then-assign, never an
      // implicit steal.
      const owners = this.db.prepare(`
        SELECT slot, issue, pr, branch_ref
        FROM slots
        WHERE occupied = 1
          AND repository_id = ?
          AND slot != ?
          AND (
            (? IS NOT NULL AND pr = ?)
            OR (? IS NOT NULL AND issue = ?)
            OR (? IS NOT NULL AND branch_ref = ?)
          )
        ORDER BY slot
      `).all(
        desiredTuple.repository_id,
        slot,
        desiredTuple.pr, desiredTuple.pr,
        desiredTuple.issue, desiredTuple.issue,
        desiredTuple.branch_ref, desiredTuple.branch_ref,
      ) as Array<{ slot: number; issue: number | null; pr: number | null; branch_ref: string | null }>;
      if (owners.length > 0) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "duplicate_assignment",
          owner_slots: owners.map((owner) => owner.slot),
        };
      }
      this.updateAssignmentState(slot, {
        status: "active" as SlotStatus,
        occupied: true,
        task,
        repository_id: desiredTuple.repository_id,
        issue: desiredTuple.issue,
        branch: desiredTuple.branch,
        branch_ref: desiredTuple.branch_ref,
        pr: desiredTuple.pr,
        head_sha: desiredTuple.head_sha,
        assignment_epoch: epoch + 1,
        assigned_at: laneAssignedAt(current, desiredTuple),
        work_kind: desiredTuple.work_kind,
        handoff_id: desiredTuple.handoff_id,
        claimed_at: desiredTuple.claimed_at,
        dnd: current.dnd,
        active_turn_id: null,
        active_turn_started_at: null,
        active_turn_state: "inactive",
      });
      return {
        ok: true,
        conflict: false,
        assignment_epoch: epoch + 1,
        idempotent: false,
        predecessor,
        owner_slots: owners.map((owner) => owner.slot),
      };
    })();
  }

  /**
  * Simple release (Rajiv directive 2026-09-23 15:57): freeing a named slot
  * always succeeds. No refusal on active turn, productive work, DND,
  * epoch/tuple drift, or checkout state. An already-free slot is an
  * idempotent success. Otherwise the prior owner is captured, the turn
  * pointer terminalized, and the row freed with the canonical shape and
  * exactly one epoch bump, all in one atomic write. The pane worktree is
  * never touched; the caller audits its observed state.
  *
  * When a machine-internal Family-2 effect binding is supplied (already
  * digest-verified by the caller), its receipt is persisted in the same
  * write so the exactly-once replay keeps working.
   */
  releaseSlotSimple(
    slot: number,
    effect?: {
      effect_id: string;
      request_digest: string;
      expected_epoch: number;
      expected_tuple: AssignmentTupleInput;
      intended_main_head: string;
    },
  ): SlotMutationResult {
    return this.db.transaction((): SlotMutationResult => {
      const current = this.getSlot(slot);
      const epoch = current?.assignment_epoch ?? 0;
      if (!current) {
        return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "invalid_slot" };
      }
      if (!current.occupied) {
        return { ok: true, conflict: false, assignment_epoch: epoch, idempotent: true };
      }
      const predecessor: SlotPredecessorContext = {
        issue: current.issue,
        pr: current.pr,
        task: current.task,
        active_turn_id: current.active_turn_id,
        active_turn_state: current.active_turn_state,
        activity: current.activity,
        idle: current.idle,
        claimed_at: current.claimed_at,
      };
      this.updateAssignmentState(slot, {
        status: "free" as SlotStatus,
        occupied: false,
        task: null,
        repository_id: null,
        issue: null,
        branch: null,
        branch_ref: null,
        pr: null,
        head_sha: null,
        assigned_at: null,
        work_kind: null,
        handoff_id: null,
        claimed_at: null,
        dnd: false,
        idle: true,
        activity: null,
        active_turn_id: null,
        active_turn_started_at: null,
        active_turn_state: "inactive",
        assignment_epoch: epoch + 1,
      });
      this.db.prepare("UPDATE slots SET session_id = NULL WHERE slot = ?").run(slot);
      if (effect) {
        const normalized = normalizeAssignmentTuple(effect.expected_tuple);
        this.db.prepare(`
          INSERT INTO native_release_effect_receipts (
            effect_id, request_digest, slot, expected_epoch, released_epoch,
            expected_session_id, expected_tuple, intended_main_head
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        `).run(
          effect.effect_id,
          effect.request_digest.toLowerCase(),
          slot,
          effect.expected_epoch,
          epoch + 1,
          "",
          JSON.stringify(normalized ? {
            repository_id: normalized.repository_id,
            issue: normalized.issue,
            pr: normalized.pr,
            branch: normalized.branch,
            head_sha: normalized.head_sha,
            work_kind: normalized.work_kind,
            handoff_id: normalized.handoff_id,
            claimed_at: normalized.claimed_at,
          } : effect.expected_tuple),
          effect.intended_main_head.toLowerCase(),
        );
      }
      return {
        ok: true,
        conflict: false,
        assignment_epoch: epoch + 1,
        idempotent: false,
        predecessor,
      };
    })();
  }

  /** Correct PR metadata without transferring ownership or restarting its clock. */
  retargetSlotPr(
    slot: number, expectedEpoch: number, expected: AssignmentTupleInput,
    pr: number, branch: string, head: string, reason: string,
    caller: { pid: number | null; uid: number | null } = { pid: null, uid: null },
  ): SlotMutationResult {
    const tuple = normalizeAssignmentTuple(expected);
    const branchIdentity = normalizeBranchIdentity(branch);
    const invalid = !tuple || !Number.isInteger(expectedEpoch) || !Number.isInteger(pr) || pr <= 0
      || !branchIdentity?.branch || !/^[a-f0-9]{40}$/i.test(head) || !reason.trim();
    return this.db.transaction((): SlotMutationResult => {
      const current = this.getSlot(slot);
      const epoch = current?.assignment_epoch ?? 0;
      if (invalid || !tuple || !branchIdentity) return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "invalid_retarget" };
      if (!current?.occupied) return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "slot_not_occupied" };
      if (epoch !== expectedEpoch) return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "epoch_mismatch" };
      if (!assignmentTupleMatches(slotAssignmentTuple(current), tuple)) return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "observed_tuple_mismatch" };
      if (!current.issue || !current.pr || current.pr === pr) return { ok: false, conflict: true, assignment_epoch: epoch, idempotent: false, reason: "invalid_pr_transition" };
      // updateAssignmentState refreshes last_activity; metadata corrections must not.
      this.db.prepare("UPDATE slots SET pr = ?, branch = ?, branch_ref = ?, head_sha = ? WHERE slot = ?")
        .run(pr, branchIdentity.branch, branchIdentity.branchRef, head.toLowerCase(), slot);
      this.logEvent(slot, "slot_pr_retargeted", null, null, {
        issue: current.issue, assignment_epoch: epoch, old_pr: current.pr,
        old_branch: current.branch, old_head: current.head_sha,
        new_pr: pr, new_branch: branchIdentity.branch, new_head: head.toLowerCase(), reason: reason.trim(),
        operator_claim: "pm", caller_pid: caller.pid, caller_uid: caller.uid,
      });
      return { ok: true, conflict: false, assignment_epoch: epoch, idempotent: false };
    })();
  }

  /**
   * Synchronize the observed checkout head for the branch already owned by a
   * slot. This is not a new assignment: the ownership epoch and active turn
   * remain unchanged.
   */
  syncSlotCheckout(
    slot: number,
    branch: string,
    headSha: string,
    expectedEpoch?: number
  ): SlotMutationResult {
    if (!Number.isInteger(expectedEpoch)) {
      const current = this.getSlot(slot);
      return {
        ok: false,
        conflict: true,
        assignment_epoch: current?.assignment_epoch ?? 0,
        idempotent: false,
        reason: "expected_epoch_required",
      };
    }

    return this.db.transaction((): SlotMutationResult => {
      const current = this.getSlot(slot);
      const epoch = current?.assignment_epoch ?? 0;
      if (!current || epoch !== expectedEpoch) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "epoch_mismatch",
        };
      }
      if (!current.occupied) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "slot_not_occupied",
        };
      }
      const branchIdentity = normalizeBranchIdentity(branch);
      if (!branchIdentity || current.branch_ref !== branchIdentity.branchRef) {
        return {
          ok: false,
          conflict: true,
          assignment_epoch: epoch,
          idempotent: false,
          reason: "branch_mismatch",
        };
      }

      const idempotent = current.head_sha === headSha;
      if (!idempotent) {
        this.updateAssignmentState(slot, { head_sha: headSha });
      }
      return {
        ok: true,
        conflict: false,
        assignment_epoch: epoch,
        idempotent,
      };
    })();
  }

  startAgentTurn(slot: number, turnId: string): void {
    if (typeof turnId !== "string" || turnId.trim() === "") return;
    const now = new Date().toISOString();
    this.updateSlot(slot, {
      active_turn_id: turnId,
      active_turn_started_at: now,
      active_turn_state: "active",
      last_meaningful_work_at: now,
      idle: false,
    });
  }

  touchMeaningfulWork(slot: number, _turnId?: string | null): void {
    const now = new Date().toISOString();
    this.updateSlot(slot, {
      last_meaningful_work_at: now,
      idle: false,
    });
  }

  finishAgentTurn(slot: number, turnId?: string | null): void {
    const current = this.getSlot(slot);
    if (!current) return;
    if (typeof turnId !== "string" || turnId.trim() === "") return;
    if (turnId && current.active_turn_id && turnId !== current.active_turn_id) {
      this.updateSlot(slot, {
        active_turn_state: "indeterminate",
        idle: false,
      });
      return;
    }
    this.updateSlot(slot, {
      active_turn_id: null,
      active_turn_started_at: null,
      active_turn_state: "inactive",
      idle: true,
    });
  }

  /**
   * Canonically abandon one stale agent turn. Clears exactly the named turn
   * through the same state transition as a normal Stop (finishAgentTurn with
   * the exact id) so a wedged turn stops blocking release/respawn without raw
   * row writes or hand-posted hook events. Assignment identity, epochs, DND,
   * sessions, and checkouts are untouched; release remains the separate
   * canonical path once the turn is clear.
   *
   * Fail-closed: exact turn-id match, active state, quiescence, no armed
   * per-slot clear, and non-empty actor/reason (recorded in the audit event)
   * are all required. A replacement turn, a fresh turn, or an indeterminate
   * turn is never cleared by accident.
   */
  abandonTurn(
    slot: number,
    turnId: string,
    reason: string,
    actor: string,
  ): AbandonTurnResult {
    return this.db.transaction((): AbandonTurnResult => {
      const current = this.getSlot(slot);
      if (!current) {
        return { ok: false, conflict: true, reason: "unknown_slot", idempotent: false };
      }
      const id = typeof turnId === "string" ? turnId.trim() : "";
      const why = typeof reason === "string" ? reason.trim() : "";
      const who = typeof actor === "string" ? actor.trim() : "";
      if (!id || id.length > 128) {
        return { ok: false, conflict: true, reason: "turn_id_invalid", idempotent: false };
      }
      if (!why || why.length > 500) {
        return { ok: false, conflict: true, reason: "reason_invalid", idempotent: false };
      }
      if (!who || who.length > 64) {
        return { ok: false, conflict: true, reason: "actor_invalid", idempotent: false };
      }
      if (current.active_turn_id === null && current.active_turn_state === "inactive") {
        return { ok: true, conflict: false, idempotent: true };
      }
      if (current.active_turn_id !== id) {
        return { ok: false, conflict: true, reason: "turn_mismatch", idempotent: false };
      }
      if (current.active_turn_state !== "active") {
        return { ok: false, conflict: true, reason: "turn_state_not_active", idempotent: false };
      }
      if (this.hasPendingClear(slot)) {
        return { ok: false, conflict: true, reason: "clear_pending_active", idempotent: false };
      }
      const last = Date.parse(
        current.last_meaningful_work_at ?? current.active_turn_started_at ?? "",
      );
      if (Number.isNaN(last)) {
        return { ok: false, conflict: true, reason: "turn_timestamps_missing", idempotent: false };
      }
      const quiescentMs = Date.now() - last;
      if (quiescentMs < STALE_TURN_QUIESCENCE_MS) {
        return { ok: false, conflict: true, reason: "turn_recently_active", idempotent: false };
      }
      const startedAt = current.active_turn_started_at;
      this.finishAgentTurn(slot, id);
      this.logEvent(slot, "agent_turn_abandoned", null, null, {
        turn_id: id,
        started_at: startedAt,
        reason: why,
        actor: who,
        quiescent_ms: quiescentMs,
      });
      return { ok: true, conflict: false, idempotent: false };
    })();
  }

  // ─── Config (KV Store) ──────────────────────────────────

  private initConfig(): void {
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS config (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
      )
    `);
  }

  getConfig(key: string): string | null {
    const row = this.db
      .prepare("SELECT value FROM config WHERE key = ?")
      .get(key) as { value: string } | undefined;
    return row?.value ?? null;
  }

  setConfig(key: string, value: string): void {
    this.db.prepare(`
      INSERT INTO config (key, value, updated_at)
      VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%f', 'now'))
      ON CONFLICT(key) DO UPDATE SET
        value = excluded.value,
        updated_at = excluded.updated_at
    `).run(key, value);
  }

  getIssuePriorStatus(issue: number): string | null {
    const row = this.db
      .prepare("SELECT status FROM issue_prior_status WHERE issue = ?")
      .get(issue) as { status: string } | undefined;
    return row?.status ?? null;
  }

  setIssuePriorStatus(issue: number, status: string | null): void {
    if (status === null) {
      this.db.prepare("DELETE FROM issue_prior_status WHERE issue = ?").run(issue);
      return;
    }
    this.db.prepare(`
      INSERT INTO issue_prior_status (issue, status, recorded_at)
      VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%f', 'now'))
      ON CONFLICT(issue) DO UPDATE SET
        status = excluded.status,
        recorded_at = excluded.recorded_at
    `).run(issue, status);
  }

  // ─── Exit Pending ──────────────────────────────────────

  getExitPending(): boolean {
    return this.getConfig("exit_pending") === "true";
  }

  getPmExitStall(): { episode: string; reason: string; at: string; retry_episode: string | null } | null {
    try { return JSON.parse(this.getConfig("pm_exit_stall") || "null"); } catch { return null; }
  }

  /** End the exact failed episode and claim its single replacement together, before any external effect. */
  settleStuckPmExit(episode: string, reason: string, now: number) {
    return this.db.transaction(() => {
      const status = this.getExitStatus();
      if (!status.pending || !status.pm_only || status.with_devs || status.episode !== episode
          || status.continuation_delivery === "delivered") return null;
      const alreadyRetried = this.getPmExitStall()?.retry_episode === episode;
      let retry_episode: string | null = null;
      if (alreadyRetried) {
        // Keep the failed attempt and continuation visible; an RSS tick must not start another retry line.
        this.setConfig("exit_pending", "false");
        this.setConfig("exit_pending_continuation_delivery", "exit_stalled");
      } else {
        // An uncertain continuation is not transferable to the new episode.
        const continuation = status.continuation_delivery === "attempted" ? undefined : status.continuation_prompt ?? undefined;
        this.setExitPending(true, false, true, continuation, true);
        retry_episode = this.getConfig("exit_pending_episode");
      }
      const terminal = { episode, reason, at: new Date(now).toISOString(), retry_episode };
      this.setConfig("pm_exit_stall", JSON.stringify(terminal));
      this.logEvent(0, "pm_exit_stalled", null, null, { ...terminal, attempt: status.attempts[0], delivery: status.continuation_delivery });
      return terminal;
    })();
  }

  /** Record the first Stop that selected this saved exit but had no owner to dispatch it. */
  recordPmExitStopNoEffect(episode: string, now: number): void {
    if (this.getConfig("pm_exit_selected_stop_no_effect")?.startsWith(`${episode}:`)) return;
    this.setConfig("pm_exit_selected_stop_no_effect", `${episode}:${now}`);
  }

  /**
   * `requireHandoff` (REST PM-only arming only): the /exit waits for the
   * pm_save_handoff `exit` variant, meaning both handoff files saved after this
   * request (Rajiv D0AMF0XE6TS thread 1793731816.594829, ts 1793752982.460979;
   * no ACK per thread 1793754554.496299, ts 1793758450.451269). Direct callers
   * keep the unconditioned behaviour.
   */
  /**
   * `withDevs` (PM-only episodes only; obligation 30559, CTO ts 1793889129.015359):
   * ONE episode arms the PM (save-handoff, Stop-only exit, fresh restart +
   * continuation) AND the dev slots together; each non-DND dev exits at its own
   * next Stop / idle empty prompt. No second dev phase after the PM restart.
   */
  setExitPending(enabled: boolean, devOnly = false, pmOnly = false, continuationPrompt?: string, requireHandoff = false, withDevs = false): void {
    const episode = enabled ? randomUUID() : this.getConfig("exit_pending_episode") || randomUUID();
    this.setConfig("exit_pending_episode", episode);
    const handoff = enabled && pmOnly && requireHandoff;
    let session = "";
    if (handoff) {
      try { session = String(JSON.parse(this.getEvents(0, 1, "SessionStart")[0]?.payload || "{}").session_id ?? ""); } catch { session = ""; }
    }
    this.setConfig("pm_exit_handoff_episode", handoff ? episode : "");
    this.setConfig("pm_exit_handoff_requested_at", handoff ? new Date().toISOString() : "");
    this.setConfig("pm_exit_handoff_session", handoff ? session : "");
    this.setConfig("pm_exit_handoff_obligation_id", "");
    // Retired ACK keys (cleared so a pre-upgrade ACK never lingers).
    this.setConfig("pm_exit_subagents_stopped_at", "");
    this.setConfig("pm_exit_subagents_ack", "");
    this.setConfig("pm_exit_handoff_obligation_state", "");
    this.setConfig("pm_exit_handoff_consumed_episode", "");
    this.setConfig("exit_pending_pm_only", enabled && pmOnly ? "true" : "false");
    this.setConfig("exit_pending_with_devs", enabled && pmOnly && withDevs ? "true" : "false");
    this.setConfig("exit_pending_continuation_prompt", enabled ? continuationPrompt ?? "" : "");
    this.setConfig("exit_pending_continuation_delivery", enabled && pmOnly ? "waiting" : "");
    this.setConfig("exit_pending_stop_only", "false");
    // Durable record of the PM restart steps whose effect was attempted (menu keys, launcher); per episode, see health.ts.
    this.setConfig("exit_pending_restart_steps", "");
    this.setConfig("exit_pending_dev_only", enabled && devOnly ? "true" : "false");
    this.setConfig("exit_pending", enabled ? "true" : "false");
    for (const i of devSlots(this.config.slotCount)) this.setConfig(`exit_arm_${i}`, "");
    if (enabled) {
      // PM-first restart must not reset any dev episode before PM has resumed.
      for (const i of pmOnly && !withDevs ? [PM_SLOT] : devOnly ? devSlots(this.config.slotCount) : [PM_SLOT, ...devSlots(this.config.slotCount)]) {
        this.setConfig(`exit_cycled_${i}`, "false");
      }
    }
  }

  /**
   * Terminal completion of a PM-only exit episode as ONE SQLite transaction: clear pending (setExitPending(false) also
   * resets pm_only and the delivery marker), restore the final `delivered` marker and log `exit_pending_complete`. As
   * separate writes a crash between them left pending=true with neither the PM-only flag nor the attempted marker (the PM
   * recovery path skipped it, generic completion waited on dev slots, the RSS guard refused a new arm), or pending=false
   * with only incomplete status and no completion record. Now a crash leaves the episode exactly as it was, the confirmed
   * delivery receipt stays the no-resend authority and the next tick finishes it; a commit leaves all three together
   * (CTO REVISE C0ALZJHGE49 thread 1794970059.617269, ts 1794975890.713959). Returns the completion event id.
   */
  completePMOnlyExitEpisode(episode: string | null, source: string, reason: string): number {
    return this.db.transaction((): number => {
      this.setExitPending(false);
      this.setConfig("exit_pending_continuation_delivery", "delivered");
      return this.logEvent(0, "exit_pending_complete", null, null, { source, episode, reason });
    })();
  }

  /**
   * One transaction: credit the PM's verified replacement (attempt -> verified, cycle flag), then end the PM-only
   * episode WITHOUT writing a delivery receipt (the continuation marker is restored to what it was, never upgraded to
   * `delivered`). Used only by reconcilePmExitReplacementAtStop, after the latest exit_replacement_bound receipt binds
   * the exact attempt, its launch, the current boot and the replacement process, and the Stop comes from that bound
   * session (CTO REVISE C0ALZJHGE49 thread 1795798240.220189, ts 1795798363.328589). Returns false if the episode moved.
   */
  reconcilePmExitReplacement(episode: string, reason: string, evidence: Record<string, unknown>): boolean {
    return this.db.transaction((): boolean => {
      const status = this.getExitStatus();
      const attempt = this.getExitAttempt(0);
      if (!status.pending || !status.pm_only || status.with_devs || status.episode !== episode || !attempt) return false;
      // Same-transaction recheck (CTO REVISE ts 1795800748.304029): exactly the UNKNOWN attempt that was probed, still
      // owning slot 0's assignment epoch, with a settled continuation. Anything else keeps custody untouched.
      if (attempt.phase !== "unknown" || attempt.blockedReason !== "replacement_not_owned_by_restart"
          || (typeof evidence.attempt_submitted_at === "string" && attempt.submittedAt !== evidence.attempt_submitted_at)
          || attempt.assignmentEpoch !== (this.getSlot(0)?.assignment_epoch ?? 0)
          || !pmContinuationSettled(this, episode, status.continuation_delivery)) return false;
      const previousDelivery = status.continuation_delivery;
      const previous = { phase: attempt.phase, blockedReason: attempt.blockedReason };
      attempt.phase = "verified";
      attempt.blockedReason = null;
      this.saveExitAttempt(0, attempt);
      this.markSlotExitCycled(0);
      this.setExitPending(false);
      this.setConfig("exit_pending_continuation_delivery", previousDelivery ?? "");
      this.logEvent(0, "pm_exit_custody_reconciled", "Stop", null, {
        episode, previous, continuation_delivery: previousDelivery, reason, ...evidence,
      });
      return true;
    })();
  }

  /**
   * End a PM-only exit once its replacement process is verified. observeExitAttempts
   * records phase "verified" without clearing pending, so exit_status.pending and
   * pm_exit_handoff_consumed_episode stayed set and selectPmStopMaintenance returned
   * exit_custody at every later Stop (episode cfbba4ba). setExitPending(false) clears
   * pending, the consumed-episode key and the handoff keys together. The continuation
   * marker is restored, not upgraded to "delivered". with_devs episodes are left open.
   * Returns false unless this exact episode is still pending and slot 0 is verified.
   */
  finalizeVerifiedPmOnlyExit(episode: string, reason: string): boolean {
    return this.db.transaction((): boolean => {
      const status = this.getExitStatus();
      const attempt = this.getExitAttempt(0);
      if (!episode || !status.pending || !status.pm_only || status.with_devs || status.episode !== episode) return false;
      if (!attempt || attempt.phase !== "verified" || attempt.episode !== episode) return false;
      const previousDelivery = status.continuation_delivery;
      const previousPrompt = status.continuation_prompt;
      this.setExitPending(false);
      if (previousPrompt) this.setConfig("exit_pending_continuation_prompt", previousPrompt);
      if (previousDelivery) this.setConfig("exit_pending_continuation_delivery", previousDelivery);
      this.logEvent(0, "pm_exit_verified_finalized", null, null, {
        episode, reason, continuation_delivery: previousDelivery,
      });
      return true;
    })();
  }

  getExitAttempt(slot: number): import("./devExitAttempt.js").DevExitAttempt | null {
    try {
      const attempt = JSON.parse(this.getConfig(`exit_attempt_${slot}`) || "null");
      return attempt?.episode === this.getConfig("exit_pending_episode") ? attempt : null;
    } catch { return null; }
  }

  saveExitAttempt(slot: number, attempt: import("./devExitAttempt.js").DevExitAttempt): void {
    this.setConfig(`exit_attempt_${slot}`, JSON.stringify(attempt));
  }

  retainExitSlot(slot: number, reason: string): void {
    this.setConfig(`exit_retained_${slot}`, JSON.stringify({ episode: this.getConfig("exit_pending_episode"), reason }));
  }

  isExitSlotRetained(slot: number): boolean {
    try { return JSON.parse(this.getConfig(`exit_retained_${slot}`) || "null")?.episode === this.getConfig("exit_pending_episode"); }
    catch { return false; }
  }

  hasExitAttemptSubmitted(slot: number): boolean {
    const attempt = this.getExitAttempt(slot);
    return !!attempt && !(attempt.phase === "blocked" && attempt.blockedReason === "exit_dialog_observed"
      && attempt.attemptCount < 2 && attempt.sessionId === this.latestSessionId(slot)
      && attempt.inputEventId === (this.getEvents(slot, 1, "UserPromptSubmit")[0]?.id ?? null)
      && attempt.assignmentEpoch === (this.getSlot(slot)?.assignment_epoch ?? 0));
  }

  markSlotExitCycled(slot: number): void {
    // A legacy flag or a send receipt is never proof of replacement.
    if (this.getExitAttempt(slot)?.phase === "verified") this.setConfig(`exit_cycled_${slot}`, "true");
  }

  /**
   * Arm-time cohort of a with_devs (04:00) episode (CTO REVISE ts
   * 1794018596.287469): the exact session and assignment epoch each armed dev
   * slot had when the occurrence fired. Exit consumers act only on that same
   * session/epoch; a later session never inherits the old exit.
   */
  recordExitArm(slot: number, episode: string, sessionId: string, epoch: number | null): void {
    this.setConfig(`exit_arm_${slot}`, JSON.stringify({ episode, session_id: sessionId, epoch }));
  }

  exitArmCheck(slot: number, sessionId: string | null | undefined): "match" | "not_armed" | "session_changed" | "epoch_changed" {
    let arm: { episode?: unknown; session_id?: unknown; epoch?: unknown } | null = null;
    try { arm = JSON.parse(this.getConfig(`exit_arm_${slot}`) || "null"); } catch { arm = null; }
    const episode = this.getConfig("exit_pending_episode");
    if (!arm || arm.episode !== episode || typeof arm.session_id !== "string") return "not_armed";
    if (!sessionId || sessionId !== arm.session_id) return "session_changed";
    const epoch = this.getSlot(slot)?.assignment_epoch ?? null;
    return epoch === (arm.epoch ?? null) ? "match" : "epoch_changed";
  }

  /** Session id of the slot's latest SessionStart row ("" when unknown). */
  latestSessionId(slot: number): string {
    try { return String(JSON.parse(this.getEvents(slot, 1, "SessionStart")[0]?.payload || "{}").session_id ?? ""); } catch { return ""; }
  }

  getExitStatus(): { pending: boolean; episode: string | null; dev_only: boolean; pm_only: boolean; with_devs: boolean; continuation_prompt: string | null; continuation_delivery: string | null; stop_only: boolean; cycled: Record<number, boolean>;
    handoff_requested_at: string | null; handoff_obligation_id: string | null;
    handoff_episode: string | null; exit_terminal: Record<string, unknown> | null;
    pm_exit_stall: ReturnType<MoPDatabase["getPmExitStall"]>;
    attempts: Record<number, import("./devExitAttempt.js").DevExitAttempt | null>; retained: Record<number, boolean> } {
    const pending = this.getExitPending();
    const cycled: Record<number, boolean> = {};
    for (const i of [PM_SLOT, ...devSlots(this.config.slotCount)]) {
      cycled[i] = this.getConfig(`exit_cycled_${i}`) === "true" && this.getExitAttempt(i)?.phase === "verified";
    }
    return { pending, episode: this.getConfig("exit_pending_episode"), dev_only: this.getConfig("exit_pending_dev_only") === "true",
      pm_only: this.getConfig("exit_pending_pm_only") === "true",
      with_devs: this.getConfig("exit_pending_with_devs") === "true",
      continuation_prompt: this.getConfig("exit_pending_continuation_prompt") || null,
      continuation_delivery: this.getConfig("exit_pending_continuation_delivery") || null,
      stop_only: this.getConfig("exit_pending_stop_only") === "true", cycled,
      attempts: Object.fromEntries(Object.keys(cycled).map(i => [i, this.getExitAttempt(Number(i))])),
      retained: Object.fromEntries(Object.keys(cycled).map(i => [i, this.isExitSlotRetained(Number(i))])),
      handoff_requested_at: this.getConfig("pm_exit_handoff_requested_at") || null,
      handoff_obligation_id: this.getConfig("pm_exit_handoff_obligation_id") || null,
      handoff_episode: this.getConfig("pm_exit_handoff_episode") || null,
      pm_exit_stall: this.getPmExitStall(),
      exit_terminal: (() => { try { return JSON.parse(this.getConfig("pm_exit_terminal") || "null"); } catch { return null; } })() };
  }

  // ─── Clear Pending ─────────────────────────────────────

  /**
   * Set pending clear for a specific slot.
   * When the slot next goes idle, handleStop will send /clear.
   */
  setPendingClear(slot: number): void {
    this.setConfig(`clear_pending_${slot}`, "true");
  }

  /**
   * Check if a specific slot has a pending clear.
   */
  hasPendingClear(slot: number): boolean {
    return this.getConfig(`clear_pending_${slot}`) === "true";
  }

  /**
   * Clear the pending clear flag for a slot (after /clear sent).
   */
  clearPendingClear(slot: number): void {
    this.setConfig(`clear_pending_${slot}`, "false");
  }

  // ─── Resume Prompt (durable, consume-once) ──────────────
  //
  // A `/clear` caller may attach a `resume_prompt` to be injected into the
  // slot's pane once its SessionStart(source=clear) acknowledgement lands.
  // Same KV-config storage pattern as clear_pending_* above; the value is
  // persisted BEFORE the actual /clear command is sent so it survives the
  // clear-and-reconnect cycle. `claimResumePrompt` is the only consumer path:
  // it reads and immediately blanks the key in one synchronous call, so the
  // hook-driven injection and the bounded fallback poll can never both fire
  // for the same prompt (Node's single-threaded event loop makes the
  // read+write here atomic with respect to any other caller in this
  // process, since neither step awaits).

  private resumePromptConfigKey(slot: number): string {
    return `resume_prompt_${slot}`;
  }

  /** Persist a resume prompt for `slot`, replacing any prior unclaimed one. */
  setResumePrompt(slot: number, prompt: string): void {
    this.setConfig(this.resumePromptConfigKey(slot), prompt);
  }

  /** True while a resume prompt for `slot` is persisted and unclaimed. */
  hasResumePrompt(slot: number): boolean {
    return !!this.getConfig(this.resumePromptConfigKey(slot));
  }

  /**
   * Atomically read-and-clear the persisted resume prompt for `slot`.
   * Returns null when none is pending (including "already claimed").
   */
  claimResumePrompt(slot: number): string | null {
    const key = this.resumePromptConfigKey(slot);
    const value = this.getConfig(key);
    if (!value) return null;
    this.setConfig(key, "");
    return value;
  }

  /**
   * Get all pending clear statuses.
   */
  getClearPendingStatus(): Record<number, boolean> {
    const status: Record<number, boolean> = {};
    for (const i of [PM_SLOT, ...devSlots(this.config.slotCount)]) {
      status[i] = this.hasPendingClear(i);
    }
    return status;
  }

  /**
   * Clear all pending clear flags.
   */
  clearAllPendingClears(): void {
    for (const i of [PM_SLOT, ...devSlots(this.config.slotCount)]) {
      this.clearPendingClear(i);
    }
  }

  // ─── Native release intent ─────────────────────────────

  /**
   * Claim one exact owner/epoch while the pane-mediated native release is in
   * flight. StuckDetector reads this same SQLite row before delivering a
   * continuation nudge, so a stale terminal continuation cannot race the
   * release's checkout/reset sequence. The short lease is deliberately
   * recoverable: a crashed/abandoned release expires and normal nudges resume.
   */
  claimNativeReleaseIntent(
    slot: number,
    expectedEpoch: number,
    expectedTupleInput: AssignmentTupleInput,
    // The release path may spend up to 120s proving idle and 180s resetting
    // the checkout, plus bounded pane-delivery overhead. Keep the lease above
    // that complete critical section so a stale nudge cannot overtake it.
    ttlMs = NATIVE_RELEASE_INTENT_TTL_MS,
    allowActiveTurn = false,
    verifiedStallTermination = false,
    observedTurn: ObservedAgentTurn | null = null,
  ): boolean {
    return this.claimNativeReleaseIntentWithToken(
      slot,
      expectedEpoch,
      expectedTupleInput,
      ttlMs,
      allowActiveTurn,
      verifiedStallTermination,
      observedTurn,
    ) !== null;
  }

  /** Claim and return the unique generation used to fence cleanup. */
  claimNativeReleaseIntentWithToken(
    slot: number,
    expectedEpoch: number,
    expectedTupleInput: AssignmentTupleInput,
    ttlMs = NATIVE_RELEASE_INTENT_TTL_MS,
    allowActiveTurn = false,
    verifiedStallTermination = false,
    observedTurn: ObservedAgentTurn | null = null,
  ): string | null {
    const expectedTuple = normalizeAssignmentTuple(expectedTupleInput);
    if (!Number.isInteger(slot) || !Number.isInteger(expectedEpoch) || !expectedTuple) return null;
    const ttl = Number.isFinite(ttlMs) && ttlMs > 0 ? ttlMs : NATIVE_RELEASE_INTENT_TTL_MS;
    const key = `native_release_intent_${slot}`;
    return this.db.transaction((): string | null => {
      const current = this.getSlot(slot);
      // The stale-active exception is bound to the observed turn at every later
      // state. finishAgentTurn clears both fields and sets inactive; that must
      // refuse here, not pass the ordinary idle checks below. Ordinary nudges
      // (verifiedStallTermination false) are unchanged.
      if (verifiedStallTermination && !isObservedAgentTurn(current, observedTurn)) return null;
      // One missing-Stop stall: the hook is exactly "active" because Stop never
      // ran, AND it is still the turn observed before delivery. A later
      // UserPromptSubmit keeps active_turn_id (the session id) and refreshes
      // active_turn_started_at. Indeterminate and every other non-inactive
      // state stay refused. This is not a general active-turn allowance.
      const verifiedStaleActive = verifiedStallTermination
        && current?.active_turn_state === "active"
        && isObservedAgentTurn(current, observedTurn);
      const turnOpen = allowActiveTurn || verifiedStaleActive;
      if (
        !current
        || !current.occupied
        || current.assignment_epoch !== expectedEpoch
        || (!turnOpen && current.active_turn_id !== null)
        || (!turnOpen && current.active_turn_state !== "inactive")
        || !assignmentTupleMatches(slotAssignmentTuple(current), expectedTuple)
      ) return null;

      const now = Date.now();
      const raw = this.getConfig(key);
      if (raw) {
        try {
          const prior = JSON.parse(raw) as NativeReleaseIntent;
          if (Number.isFinite(prior.expires_at) && prior.expires_at > now) {
            // A live lease belongs to the release already in flight. Even if
            // the tuple matches, a second caller must not enter the pane
            // delivery/reset sequence concurrently.
            return null;
          }
        } catch {
          // A malformed/expired intent is safe to replace only after the
          // exact current owner tuple above has been revalidated.
        }
      }
      const token = randomUUID();
      this.setConfig(key, JSON.stringify({
        slot,
        expected_epoch: expectedEpoch,
        expected_tuple: expectedTuple,
        expires_at: now + ttl,
        token,
      } satisfies NativeReleaseIntent));
      return token;
    })();
  }

  /**
   * Return true only for an unexpired intent bound to the exact current
   * owner/epoch. Expired or malformed intents are deleted atomically so they
   * cannot permanently suppress a future legitimate nudge.
   */
  hasActiveNativeReleaseIntent(
    slot: number,
    expectedEpoch: number,
    expectedTupleInput: AssignmentTupleInput,
  ): boolean {
    const expectedTuple = normalizeAssignmentTuple(expectedTupleInput);
    if (!Number.isInteger(slot) || !Number.isInteger(expectedEpoch) || !expectedTuple) return false;
    const key = `native_release_intent_${slot}`;
    return this.db.transaction((): boolean => {
      const raw = this.getConfig(key);
      if (!raw) return false;
      try {
        const prior = JSON.parse(raw) as NativeReleaseIntent;
        if (!Number.isFinite(prior.expires_at) || prior.expires_at <= Date.now()) {
          this.setConfig(key, "");
          return false;
        }
        return prior.expected_epoch === expectedEpoch
          && assignmentTupleMatches(prior.expected_tuple, expectedTuple);
      } catch {
        this.setConfig(key, "");
        return false;
      }
    })();
  }

  /**
   * Claim the live owner for a release critical section, superseding any
   * existing intent atomically.
   *
   * MoP is a single-user local tool driven by PM/CTO: a stale or mis-moded
   * intent left by a crashed or mismoded attempt must never brick the slot's
   * release. The caller learns which intent (if any) it replaced so the
   * supersession can be echoed and audited. Returns null only when the slot is
   * absent, free, or still has an active turn - the single release refusal.
   */
  claimNativeReleaseIntentForLiveOwner(
    slot: number,
    ttlMs = NATIVE_RELEASE_INTENT_TTL_MS,
  ): {
    token: string;
    superseded_intent_id: string | null;
    expected_epoch: number;
    expected_tuple: AssignmentTuple;
  } | null {
    if (!Number.isInteger(slot)) return null;
    const ttl = Number.isFinite(ttlMs) && ttlMs > 0 ? ttlMs : NATIVE_RELEASE_INTENT_TTL_MS;
    const key = `native_release_intent_${slot}`;
    return this.db.transaction(() => {
      const current = this.getSlot(slot);
      if (!current || !current.occupied) return null;
      if (current.active_turn_id !== null || current.active_turn_state !== "inactive") return null;
      const tuple = slotAssignmentTuple(current);
      if (!tuple) return null;
      const now = Date.now();
      let superseded: string | null = null;
      const raw = this.getConfig(key);
      if (raw) {
        try {
          const prior = JSON.parse(raw) as NativeReleaseIntent;
          if (Number.isFinite(prior.expires_at) && prior.expires_at > now && typeof prior.token === "string") {
            superseded = prior.token;
          }
        } catch {
          // A malformed lease is simply replaced by the new claim.
        }
      }
      const token = randomUUID();
      this.setConfig(key, JSON.stringify({
        slot,
        expected_epoch: current.assignment_epoch,
        expected_tuple: tuple,
        expires_at: now + ttl,
        token,
      } satisfies NativeReleaseIntent));
      return {
        token,
        superseded_intent_id: superseded,
        expected_epoch: current.assignment_epoch,
        expected_tuple: tuple,
      };
    })();
  }

  /** Clear only the matching intent; a replacement owner can never clear it. */
  clearNativeReleaseIntent(
    slot: number,
    expectedEpoch: number,
    expectedTupleInput: AssignmentTupleInput,
    token?: string,
  ): void {
    const expectedTuple = normalizeAssignmentTuple(expectedTupleInput);
    if (!Number.isInteger(slot) || !Number.isInteger(expectedEpoch) || !expectedTuple) return;
    const key = `native_release_intent_${slot}`;
    this.db.transaction(() => {
      const raw = this.getConfig(key);
      if (!raw) return;
      try {
        const prior = JSON.parse(raw) as NativeReleaseIntent;
        if (
          prior.expected_epoch === expectedEpoch
          && assignmentTupleMatches(prior.expected_tuple, expectedTuple)
          && (token === undefined || prior.token === token)
        ) {
          this.setConfig(key, "");
        }
      } catch {
        this.setConfig(key, "");
      }
    })();
  }

  // ─── PM Pending Events Queue ─────────────────────────────
  //
  // Holds slot-idle / slot-active / check-slot relays (and any other PM-bound
  // injectToPM calls) when the PM pane is busy. Drained on PM Stop hook.
  //
  // Coalesce semantics: PRIMARY KEY (slot, event_type) means a fresher event
  // of the same shape replaces the older one — we only ever want the latest
  // signal per (slot, event_type) by the time PM drains the queue.
  //
  // Rajiv directive 2026-05-06 11:18 IST.

  enqueuePendingPMEvent(
    slot: number,
    eventType: string,
    payload: string | null = null,
    enqueuedAt?: string,
  ): void {
    const stmt = this.db.prepare(`
      INSERT INTO pm_pending_events (slot, event_type, payload, enqueued_at)
      VALUES (?, ?, ?, COALESCE(?, strftime('%Y-%m-%dT%H:%M:%f', 'now')))
      ON CONFLICT(slot, event_type) DO UPDATE SET
        payload = excluded.payload,
        enqueued_at = excluded.enqueued_at
    `);
    stmt.run(slot, eventType, payload, enqueuedAt ?? null);
  }

  deletePendingPMEvent(slot: number, eventType: string, enqueuedAt?: string): number {
    const result = enqueuedAt === undefined
      ? this.db.prepare(`
          DELETE FROM pm_pending_events
          WHERE slot = ? AND event_type = ?
        `).run(slot, eventType)
      : this.db.prepare(`
          DELETE FROM pm_pending_events
          WHERE slot = ? AND event_type = ? AND enqueued_at = ?
        `).run(slot, eventType, enqueuedAt);
    return result.changes;
  }

  /**
   * Drain all queued PM-bound events. Slot-state transitions are coalesced to
   * the most relevant winner per slot; freeform/cadence/ops occurrences are
   * preserved independently because they carry distinct actionable content.
   *
   * Coalesce policy (Rajiv directive 2026-05-13 14:13 IST thread
   * `1778661820.586119`: "send the last one when pm goes idle after stop
   * hook fire"):
   *
   *   Per-slot priority (highest first):
   *     1. `slot-blocked` — terminal blocker, PM must intervene
   *     2. `slot-idle`     — terminal turn-end, PM acts
   *     3. `slot-active`   — informational state-change
   *     4. `check-slot`    — periodic 5-min wellness ping
   *     5. `freeform-*`    — escalation comments, plan-approval-needed,
   *                          compact warning, scheduled-task. Free-form
   *                          rows are retained as individual occurrences.
   *
   *   When a higher-priority signal exists for a slot, all lower-priority
   *   lower-priority slot-state rows are dropped. Within a tie, the
   *   most-recently-enqueued slot-state row wins; non-state rows are retained.
   *
   *   Free-form/cadence/ops rows do not mix with slot-state coalescing and
   *   remain queued even when a slot-state winner exists for that slot.
   *
   * Returns the deduped rows. Caller injects each row into PM.
   */
  drainPendingPMEvents(): Array<{ slot: number; event_type: string; payload: string | null; enqueued_at: string }> {
    const rows = this.db.prepare(`
      SELECT slot, event_type, payload, enqueued_at
      FROM pm_pending_events
      ORDER BY slot ASC, enqueued_at ASC
    `).all() as Array<{ slot: number; event_type: string; payload: string | null; enqueued_at: string }>;

    const slotStateTypes = new Set(["slot-blocked", "slot-idle", "slot-active", "check-slot"]);
    const isSlotState = (eventType: string): boolean => slotStateTypes.has(eventType);

    // Priority: lower number = higher priority among slot-state rows only.
    const priorityOf = (eventType: string): number => {
      if (eventType === "slot-blocked") return 1;
      if (eventType === "slot-idle") return 2;
      if (eventType === "slot-active") return 3;
      if (eventType === "check-slot") return 4;
      return Number.MAX_SAFE_INTEGER;
    };

    // Group by slot, pick winner per slot.
    type Row = typeof rows[number];
    const bySlot = new Map<number, Row[]>();
    for (const row of rows) {
      const arr = bySlot.get(row.slot) ?? [];
      arr.push(row);
      bySlot.set(row.slot, arr);
    }

    const out: Row[] = [];
    const slots = [...bySlot.keys()].sort((a, b) => a - b);
    for (const slot of slots) {
      const slotRows = bySlot.get(slot)!;
      const stateRows = slotRows.filter((row) => isSlotState(row.event_type));
      const otherRows = slotRows.filter((row) => !isSlotState(row.event_type));
      if (stateRows.length > 0) {
        stateRows.sort((a, b) => {
          const pa = priorityOf(a.event_type);
          const pb = priorityOf(b.event_type);
          if (pa !== pb) return pa - pb;
          return b.enqueued_at.localeCompare(a.enqueued_at);
        });
        out.push(stateRows[0]);
      }
      out.push(...otherRows);
    }

    // Keep selected rows until the relay records a successful submit. Only
    // superseded slot-state rows are intentionally deleted now; every
    // freeform/cadence/ops occurrence remains durable for delivery.
    const selected = new Set(out.map((row) => `${row.slot}\u0000${row.event_type}`));
    for (const row of rows) {
      if (isSlotState(row.event_type) && !selected.has(`${row.slot}\u0000${row.event_type}`)) {
        this.deletePendingPMEvent(row.slot, row.event_type, row.enqueued_at);
      }
    }
    return out;
  }

  /**
   * Read the latest durable delivery outcome for one queue occurrence. The
   * existing append-only event log is the recovery boundary: a started
   * occurrence with no terminal outcome is ambiguous after a crash and must
   * not replay its submit key. The query is exact and unbounded by the
   * diagnostic read horizon, so unrelated event volume cannot make an
   * ambiguous occurrence replayable.
   */
  getPMQueueDeliveryState(
    slot: number,
    eventType: string,
    message: string,
    enqueuedAt?: string,
  ): "none" | "started" | "deferred" | "ambiguous" | "delivered" {
    const rows = this.db.prepare(`
      SELECT id, event_type, payload
      FROM events
      WHERE slot = ?
        AND event_type IN ('pm_queue_delivery_started', 'pm_queue_delivery_deferred', 'pm_queue_delivered')
        AND json_extract(payload, '$.event_type') = ?
        AND json_extract(payload, '$.message') = ?
        AND (? IS NULL OR json_extract(payload, '$.enqueued_at') = ?)
      ORDER BY id DESC
      LIMIT 1
    `).all(slot, eventType, message, enqueuedAt ?? null, enqueuedAt ?? null) as Array<{
      event_type: string;
      payload: string;
    }>;
    if (rows.length === 0) return "none";
    const event = rows[0];
    if (event.event_type === "pm_queue_delivery_started") return "started";
    if (event.event_type === "pm_queue_delivered") return "delivered";
    try {
      const payload = JSON.parse(event.payload) as { ambiguous?: boolean };
      if (payload.ambiguous === true) return "ambiguous";
    } catch {
      // A malformed diagnostic is not evidence of delivery; retryable
      // deferred remains the conservative interpretation.
    }
    return "deferred";
  }

  hasPMQueueDelivery(slot: number, eventType: string, message: string, enqueuedAt?: string): boolean {
    return this.getPMQueueDeliveryState(slot, eventType, message, enqueuedAt) === "delivered";
  }

  /** Returns count of rows currently queued. */
  getPendingPMEventCount(): number {
    const row = this.db.prepare("SELECT COUNT(*) AS n FROM pm_pending_events").get() as { n: number };
    return row?.n ?? 0;
  }

  /** Inspect (without draining). Used by /pm-status GET for diagnostics. */
  peekPendingPMEvents(): Array<{ slot: number; event_type: string; payload: string | null; enqueued_at: string }> {
    return this.db.prepare(`
      SELECT slot, event_type, payload, enqueued_at
      FROM pm_pending_events
      ORDER BY slot ASC, enqueued_at ASC
    `).all() as Array<{ slot: number; event_type: string; payload: string | null; enqueued_at: string }>;
  }

  // ─── Ops Jobs ──────────────────────────────────────────────

  createOpsJob(job: OpsJobRecord): void {
    this.db.prepare(`
      INSERT INTO ops_jobs (
        id, kind, reason, status, created_at, started_at, finished_at,
        pid, exit_code, decision, result_reason, payload_bytes, error,
        stdout_path, trace_path
      )
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `).run(
      job.id,
      job.kind,
      job.reason,
      job.status,
      job.created_at,
      job.started_at,
      job.finished_at,
      job.pid,
      job.exit_code,
      job.decision,
      job.result_reason,
      job.payload_bytes,
      job.error,
      job.stdout_path,
      job.trace_path,
    );
  }

  updateOpsJob(id: string, updates: Partial<Omit<OpsJobRecord, "id">>): void {
    const allowedFields = [
      "kind", "reason", "status", "created_at", "started_at", "finished_at",
      "pid", "exit_code", "decision", "result_reason", "payload_bytes",
      "error", "stdout_path", "trace_path",
    ];
    const sets: string[] = [];
    const values: unknown[] = [];
    for (const [key, value] of Object.entries(updates)) {
      if (!allowedFields.includes(key)) continue;
      sets.push(`${key} = ?`);
      values.push(value);
    }
    if (sets.length === 0) return;
    values.push(id);
    this.db.prepare(`UPDATE ops_jobs SET ${sets.join(", ")} WHERE id = ?`).run(...values);
  }

  getOpsJob(id: string): OpsJobRecord | null {
    const row = this.db.prepare("SELECT * FROM ops_jobs WHERE id = ?").get(id);
    return row ? normalizeOpsJob(row as Record<string, unknown>) : null;
  }

  getRunningOpsJob(kind: string): OpsJobRecord | null {
    const row = this.db.prepare(`
      SELECT * FROM ops_jobs
      WHERE kind = ? AND status = 'running'
      ORDER BY started_at DESC, created_at DESC
      LIMIT 1
    `).get(kind);
    return row ? normalizeOpsJob(row as Record<string, unknown>) : null;
  }

  getQueuedOpsJob(kind: string, reason?: string): OpsJobRecord | null {
    const row = reason
      ? this.db.prepare(`
          SELECT * FROM ops_jobs
          WHERE kind = ? AND reason = ? AND status = 'queued'
          ORDER BY created_at ASC
          LIMIT 1
        `).get(kind, reason)
      : this.db.prepare(`
          SELECT * FROM ops_jobs
          WHERE kind = ? AND status = 'queued'
          ORDER BY created_at ASC
          LIMIT 1
        `).get(kind);
    return row ? normalizeOpsJob(row as Record<string, unknown>) : null;
  }

  getNextQueuedOpsJob(kind: string): OpsJobRecord | null {
    return this.getQueuedOpsJob(kind);
  }

  getLatestOpsJob(kind: string): OpsJobRecord | null {
    const row = this.db.prepare(`
      SELECT * FROM ops_jobs
      WHERE kind = ?
      ORDER BY created_at DESC
      LIMIT 1
    `).get(kind);
    return row ? normalizeOpsJob(row as Record<string, unknown>) : null;
  }

  getLatestCompletedOpsJob(kind: string): OpsJobRecord | null {
    const row = this.db.prepare(`
      SELECT * FROM ops_jobs
      WHERE kind = ? AND status NOT IN ('queued', 'running')
      ORDER BY COALESCE(finished_at, created_at) DESC
      LIMIT 1
    `).get(kind);
    return row ? normalizeOpsJob(row as Record<string, unknown>) : null;
  }

  listOpsJobs(kind: string, limit: number = 10): OpsJobRecord[] {
    const rows = this.db.prepare(`
      SELECT * FROM ops_jobs
      WHERE kind = ?
      ORDER BY created_at DESC
      LIMIT ?
    `).all(kind, limit) as Record<string, unknown>[];
    return rows.map(normalizeOpsJob);
  }

  // ─── Queries ─────────────────────────────────────────────

  getSlotHistory(slot: number, limit: number = 20): EventLogEntry[] {
    return this.getEvents(slot, limit);
  }

  getRecentActivity(minutes: number = 60): EventLogEntry[] {
    const stmt = this.db.prepare(`
      SELECT * FROM events
      WHERE timestamp > strftime('%Y-%m-%dT%H:%M:%f', 'now', '-' || ? || ' minutes')
      ORDER BY timestamp DESC
    `);
    return stmt.all(minutes) as EventLogEntry[];
  }

  getLastVisibleSlotState(
    slotNum: number
  ): { state: "idle" | "active"; timestamp: string; eventType: string } | null {
    const row = this.db.prepare(`
      SELECT e.event_type, e.timestamp FROM events e
      JOIN slots s ON s.slot = e.slot
      WHERE e.slot = ?
        AND s.occupied = 1
        AND s.assigned_at IS NOT NULL
        AND julianday(e.timestamp) >= julianday(s.assigned_at)
        AND e.event_type IN ('slot_idle_notified', 'slot_active_notified')
      ORDER BY e.timestamp DESC, e.id DESC
      LIMIT 1
    `).get(slotNum) as { event_type: string; timestamp: string } | undefined;

    if (!row) return null;
    return {
      state: row.event_type === "slot_idle_notified" ? "idle" : "active",
      timestamp: row.timestamp,
      eventType: row.event_type,
    };
  }

  /**
   * Detect whether a slot has dispatched a subagent in the last `windowSec`
   * seconds and that subagent has not been closed yet.
   *
   * Used by the slot-idle staleness gate (mirroring check-slot's idle-skip):
   * between the IDLE_DEBOUNCE_MS window opening and the timer firing, the slot
   * may have transitioned active again (e.g. plan-agent fired). The MoP
   * idle flag on the SlotState is point-in-time and lags real activity by up
   * to one debounce window. The events table is the source of truth.
   *
   * Returns the latest subagent dispatch timestamp if a recent unclosed dispatch
   * exists; null otherwise.
   *
   * Rajiv directive 2026-05-05: PM nudge interrupted slot 4's plan-agent
   * because the classifier captured JSONL delta BEFORE the Task fired but
   * the PM didn't process the notification until 43s later — by which time
   * the subagent was already running.
   */
  hasRecentSubagentDispatch(
    slotNum: number,
    windowSec: number = 60
  ): { taskTs: string; lastStopTs: string | null; toolName?: string } | null {
    // Most recent Task/Agent dispatches within the window.
    // Use strftime() not datetime() so the cutoff has the same 'YYYY-MM-DDTHH:MM:SS.fff'
    // shape as stored timestamps — datetime() returns 'YYYY-MM-DD HH:MM:SS' (space, no
    // fraction) which lexicographically sorts BELOW any stored 'T...' timestamp,
    // making every row "in window".
    const taskStmt = this.db.prepare(`
      SELECT timestamp, tool_name, payload FROM events
      WHERE slot = ?
        AND event_type IN ('PostToolUse', 'PreToolUse')
        AND tool_name IN ('Task', 'Agent')
        AND timestamp > strftime('%Y-%m-%dT%H:%M:%f', 'now', '-' || ? || ' seconds')
      ORDER BY timestamp DESC
      LIMIT 20
    `);
    const taskRows = taskStmt.all(slotNum, windowSec) as Array<{
      timestamp: string;
      tool_name: string;
      payload: string;
    }>;
    if (taskRows.length === 0) return null;

    const stopStmt = this.db.prepare(`
      SELECT timestamp FROM events
      WHERE slot = ?
        AND event_type = 'Stop'
        AND timestamp > ?
      ORDER BY timestamp DESC
      LIMIT 1
    `);

    const agentCloseStmt = this.db.prepare(`
      SELECT timestamp FROM events
      WHERE slot = ?
        AND timestamp > ?
        AND (
          (event_type = 'PostToolUse' AND tool_name = 'TaskStop')
          OR event_type = 'subagent_completed'
        )
      ORDER BY timestamp DESC
      LIMIT 1
    `);

    for (const taskRow of taskRows) {
      if (taskRow.tool_name === "Agent") {
        let runInBackground = false;
        try {
          const payload = JSON.parse(taskRow.payload) as { tool_input?: { run_in_background?: unknown } };
          runInBackground = payload.tool_input?.run_in_background === true;
        } catch {
          runInBackground = false;
        }
        if (!runInBackground) continue;

        // A normal Stop after Agent dispatch only means the parent prompt is idle;
        // the background agent remains active until TaskStop/subagent_completed.
        const closeRow = agentCloseStmt.get(slotNum, taskRow.timestamp) as { timestamp: string } | undefined;
        if (!closeRow) return { taskTs: taskRow.timestamp, lastStopTs: null, toolName: "Agent" };
        continue;
      }

      // Foreground Task dispatches are closed by the next Stop.
      const stopRow = stopStmt.get(slotNum, taskRow.timestamp) as { timestamp: string } | undefined;
      if (!stopRow) return { taskTs: taskRow.timestamp, lastStopTs: null, toolName: "Task" };
    }

    return null;
  }

  /**
   * Generic recent-tool detector: was ANY tool fired in the last `windowSec`
   * seconds? Used as a secondary staleness gate for slot-idle when the slot
   * is mid-tool-call but happens to be momentarily idle between PostToolUse
   * and the next PreToolUse.
   *
   * Returns the latest tool tuple or null.
   */
  getLastToolFire(
    slotNum: number,
    windowSec: number = 30
  ): { tool: string; timestamp: string } | null {
    // strftime() (not datetime()) for the same lexicographic shape reason as
    // hasRecentSubagentDispatch above.
    const stmt = this.db.prepare(`
      SELECT tool_name, timestamp FROM events
      WHERE slot = ?
        AND event_type = 'PostToolUse'
        AND tool_name IS NOT NULL
        AND tool_name != ''
        AND timestamp > strftime('%Y-%m-%dT%H:%M:%f', 'now', '-' || ? || ' seconds')
      ORDER BY timestamp DESC
      LIMIT 1
    `);
    const row = stmt.get(slotNum, windowSec) as
      | { tool_name: string; timestamp: string }
      | undefined;
    if (!row) return null;
    return { tool: row.tool_name, timestamp: row.timestamp };
  }

  // ─── Review Status (unforgeable gate) ───────────────────

  /**
   * Check if a code review was run for a given issue number.
   * Searches the events table for Skill invocations matching review patterns.
   * This is unforgeable — only actual tool invocations logged by MoP hooks
   * can create these entries. Slots cannot write to the events table.
   *
   * @param issueNumber - GitHub issue number
   * @param windowMinutes - How far back to search (default 60 min)
   * @returns Review status with method, timestamp, and verdict if found
   */
  findReviewEvent(
    issueNumber: number,
    windowMinutes: number = 60
  ): { found: boolean; method: string | null; timestamp: string | null; slot: number | null; details: string | null } {
    const issueStr = String(issueNumber);

    // Read the small, indexed recent tool-event set, then parse Agent/Task
    // payloads so reviewer identity and issue binding are exact rather than a
    // forgeable prose substring. Existing Skill/Bash matching stays intact.
    const stmt = this.db.prepare(`
      SELECT slot, timestamp, event_type, tool_name, payload
      FROM events
      WHERE timestamp > strftime('%Y-%m-%dT%H:%M:%f', 'now', '-' || ? || ' minutes')
        AND tool_name IN ('Skill', 'Bash', 'Agent', 'Task')
      ORDER BY timestamp DESC
    `);

    const rows = stmt.all(windowMinutes) as Array<{
      slot: number;
      timestamp: string;
      event_type: string;
      tool_name: string;
      payload: string;
    }>;
    const row = rows.find((candidate) => {
      if (candidate.tool_name === "Skill") {
        return candidate.payload.includes(issueStr)
          && (/codex.*review/i.test(candidate.payload) || /zen.*review/i.test(candidate.payload));
      }
      if (candidate.tool_name === "Bash") {
        return candidate.payload.includes(issueStr)
          && (candidate.payload.includes("codex exec") || /codex-companion.*review/i.test(candidate.payload));
      }
      return isCodexReviewerAgentEvent(
        candidate.event_type,
        candidate.tool_name,
        candidate.payload,
        issueNumber,
      );
    });

    if (!row) {
      return { found: false, method: null, timestamp: null, slot: null, details: null };
    }

    // Determine method from the match
    let method = "unknown";
    const payload = row.payload.toLowerCase();
    if (row.tool_name === "Agent" || row.tool_name === "Task") method = "codex-agent";
    else if (payload.includes("codex-app")) method = "codex-app";
    else if (payload.includes("zen")) method = "zen";
    else if (payload.includes("codex exec")) method = "codex-cli";
    else if (payload.includes("codex-companion")) method = "codex-plugin";
    else if (payload.includes("codex")) method = "codex";

    return {
      found: true,
      method,
      timestamp: row.timestamp,
      slot: row.slot,
      details: `tool=${row.tool_name}, matched in events DB`,
    };
  }

  /** Store for the recurring Alerts reminders table. */
  alertReminderStore(): AlertReminderStore {
    return new AlertReminderStore(this.db);
  }

  close(): void {
    this.db.close();
  }
}

function normalizeOpsJob(row: Record<string, unknown>): OpsJobRecord {
  return {
    id: String(row.id),
    kind: String(row.kind),
    reason: String(row.reason),
    status: String(row.status) as OpsJobStatus,
    created_at: String(row.created_at),
    started_at: row.started_at === null || row.started_at === undefined ? null : String(row.started_at),
    finished_at: row.finished_at === null || row.finished_at === undefined ? null : String(row.finished_at),
    pid: row.pid === null || row.pid === undefined ? null : Number(row.pid),
    exit_code: row.exit_code === null || row.exit_code === undefined ? null : Number(row.exit_code),
    decision: row.decision === null || row.decision === undefined ? null : String(row.decision),
    result_reason: row.result_reason === null || row.result_reason === undefined ? null : String(row.result_reason),
    payload_bytes: row.payload_bytes === null || row.payload_bytes === undefined ? null : Number(row.payload_bytes),
    error: row.error === null || row.error === undefined ? null : String(row.error),
    stdout_path: row.stdout_path === null || row.stdout_path === undefined ? null : String(row.stdout_path),
    trace_path: row.trace_path === null || row.trace_path === undefined ? null : String(row.trace_path),
  };
}

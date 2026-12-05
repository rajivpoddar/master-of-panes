/**
 * CTO composer custody helpers (Rajiv DM D0AMF0XE6TS thread 1796451024.379739, 5 Dec 2026).
 *
 * A merge ask typed but never submitted sat in agy's composer for 4.5 h and every Slack inject
 * refused with cto_composer_not_empty / cto_composer_unreadable. Two narrow remedies, neither of
 * which ever clears or overwrites composer text:
 *
 *   StaleComposerWatch  the SAME non-empty text, continuously observed on an idle pane for
 *                       STALE_COMPOSER_MS, is submitted ONCE (Enter). Changing text restarts the clock.
 *   StuckSourceAlerts   one injection key refused for composer reasons for STUCK_ALERT_MS yields ONE alert.
 *
 * Pure state machines (injected clock). Nothing here touches the PM pane or any hook chain (rule 50).
 */
import { sha256Hex } from "./sendCustody.js";

export const STALE_COMPOSER_MS = 5 * 60_000;
/** Observations further apart than this do not prove the text sat unchanged in between. */
export const COMPOSER_CONTINUITY_GAP_MS = 2 * 60_000;
export const STUCK_ALERT_MS = 15 * 60_000;
const STUCK_FORGET_MS = 6 * 60 * 60_000;

export type StaleDecision = { action: "wait" } | { action: "submit"; textSha: string; chars: number; heldMs: number };

export class StaleComposerWatch {
  private held: { hash: string; since: number; last: number; submitted: boolean } | null = null;

  constructor(
    private readonly staleMs = STALE_COMPOSER_MS,
    private readonly gapMs = COMPOSER_CONTINUITY_GAP_MS,
  ) {}

  /**
   * @param text the readable composer text, or null when the composer is empty or unreadable.
   * @param idle true only when the pane shows no running turn or spinner.
   */
  observe(nowMs: number, text: string | null, idle: boolean): StaleDecision {
    if (text === null || !idle) { this.held = null; return { action: "wait" }; }
    const hash = sha256Hex(text);
    const held = this.held;
    if (!held || held.hash !== hash || nowMs - held.last > this.gapMs) {
      this.held = { hash, since: nowMs, last: nowMs, submitted: false };
      return { action: "wait" };
    }
    held.last = nowMs;
    if (held.submitted || nowMs - held.since < this.staleMs) return { action: "wait" };
    held.submitted = true; // once per unchanged text: a failed Enter is never retried blindly
    return { action: "submit", textSha: hash.slice(0, 16), chars: text.length, heldMs: nowMs - held.since };
  }
}

export class StuckSourceAlerts {
  private readonly keys = new Map<string, { since: number; alerted: boolean }>();

  constructor(private readonly alertMs = STUCK_ALERT_MS) {}

  /** A composer refusal for this key. Returns the stuck duration exactly once, when it first exceeds the limit. */
  refused(key: string, nowMs: number): number | null {
    for (const [other, entry] of this.keys) if (nowMs - entry.since > STUCK_FORGET_MS) this.keys.delete(other);
    const entry = this.keys.get(key) ?? { since: nowMs, alerted: false };
    this.keys.set(key, entry);
    if (entry.alerted || nowMs - entry.since < this.alertMs) return null;
    entry.alerted = true;
    return nowMs - entry.since;
  }

  /** The key was delivered (or otherwise ended): stop tracking it. */
  settled(key: string): void { this.keys.delete(key); }
}

import { agyComposer, agyIsBusy, ctoWedgeVerdict, CTO_PROBE_TICKS, type AgyProfile } from "./agyAdapter.js";
import { CTO_AGENT_COMMAND, CTO_SLOT_ID, ctoShellQuote, type CtoPaneConfig, type CtoPaneResult, type CtoPaneSnapshot } from "./ctoPane.js";
import type { CtoTurnTracker } from "./ctoRoutes.js";
import { withSlotSendLock } from "./slotSendLock.js";
import type { PaneCommandRunner } from "./paneIdentity.js";

export const CTO_RESTART_COOLDOWN_MS = 120_000;
export const CTO_MAX_RESTARTS_PER_HOUR = 3;

type CtoHealthDeps = {
  config: () => CtoPaneConfig;
  verify: (config: CtoPaneConfig) => Promise<CtoPaneResult>;
  owns: (pane: CtoPaneSnapshot, config: CtoPaneConfig) => Promise<boolean>;
  capture: (paneId: string) => Promise<string>;
  run: PaneCommandRunner;
  tracker: CtoTurnTracker;
  profile: AgyProfile;
  log: (event: string, data: Record<string, unknown>) => void;
  now?: () => number;
};

export class CtoHealthChecker {
  private sample: { key: string; screen: string; activity: number; ticks: number; probed: boolean; busySince: number | null } | null = null;
  private attempts: number[] = [];
  private reported: string | null = null;
  private running = false;
  private readonly now: () => number;

  constructor(private readonly deps: CtoHealthDeps) { this.now = deps.now ?? Date.now; }

  async check(): Promise<void> {
    if (this.running) return;
    this.running = true;
    try { await this.checkPane(); } finally { this.running = false; }
  }

  private report(event: string, detail: Record<string, unknown>): void {
    const key = `${event}:${detail.reason ?? ""}:${detail.paneId ?? ""}`;
    if (key === this.reported) return;
    this.reported = key;
    this.deps.log(event, detail);
  }

  private async checkPane(): Promise<void> {
    const d = this.deps;
    const cfg = d.config();
    const verified = await d.verify(cfg);
    if (!verified.ok) {
      this.sample = null;
      if (verified.reason !== "cto_not_configured") this.report("cto_health_unavailable", { reason: verified.reason, paneId: cfg.paneId });
      return; // Never create a missing pane or scan for a replacement.
    }
    const pane = verified.snapshot;
    const paneId = pane.paneId;
    if (pane.dead) {
      this.sample = null;
      await this.restart(cfg, pane, "pane_dead");
      return;
    }
    if (pane.currentCommand !== CTO_AGENT_COMMAND || !(await d.owns(pane, cfg))) {
      this.sample = null;
      this.report("cto_health_unavailable", { reason: "process_unowned", paneId });
      return; // An operator shell or foreign process is never killed or typed into.
    }
    this.reported = null;
    if (pane.inMode) { this.sample = null; return; }
    const screen = await d.capture(paneId).catch(() => "");
    const composer = agyComposer(screen, d.profile);
    const busy = agyIsBusy(screen, d.profile);
    if (!screen || composer.kind === "text" || (!busy && composer.kind === "unknown")) {
      this.sample = null;
      return; // Trust/permission dialogs, operator drafts and unreadable screens aren't wedges.
    }
    const now = this.now();
    const activity = d.tracker.activitySequence();
    const key = `${paneId}:${pane.pid}`;
    const previous = this.sample?.key === key ? this.sample : null;
    const unchanged = previous?.screen === screen && previous.activity === activity;
    const sample = this.sample = {
      key, screen, activity, ticks: unchanged ? previous.ticks + 1 : 1,
      probed: unchanged ? previous.probed : false,
      busySince: busy ? previous?.busySince ?? now : null,
    };
    const openAge = d.tracker.openAgeMs();
    // A responsive empty composer contradicts a lost Stop. A continuously busy
    // pane first seen after a MoP restart gets the full long-turn grace too.
    const verdict = ctoWedgeVerdict({
      paneCommand: pane.currentCommand, paneDead: false,
      busy: busy || openAge !== null, openTurnAgeMs: busy ? openAge ?? now - sample.busySince! : null,
      oldestPendingAgeMs: d.tracker.pendingAgeMs(), unchangedTicks: sample.ticks,
    });
    if (verdict.action !== "probe" && verdict.action !== "respawn") return;
    if (verdict.action === "respawn" && sample.probed) {
      await this.restart(cfg, pane, verdict.reason, sample);
    } else if (!sample.probed) {
      await withSlotSendLock(CTO_SLOT_ID, async () => {
        if (!(await this.stillFrozen(cfg, pane, sample))) return;
        // Request a redraw from only the owned agy process; don't inject keys.
        await d.run(`kill -WINCH ${pane.pid}`, { timeout: 3_000 });
        sample.probed = true;
        sample.ticks = Math.min(sample.ticks, CTO_PROBE_TICKS); // require more observations after the probe
        d.log("cto_wedge_probe", { paneId, reason: verdict.reason });
      });
    }
  }

  private async stillFrozen(cfg: CtoPaneConfig, pane: CtoPaneSnapshot, sample: NonNullable<CtoHealthChecker["sample"]>): Promise<boolean> {
    const d = this.deps;
    const next = await d.verify(d.config());
    return next.ok && next.snapshot.paneId === pane.paneId && next.snapshot.pid === pane.pid
      && !next.snapshot.dead && !next.snapshot.inMode && next.snapshot.currentCommand === CTO_AGENT_COMMAND
      && await d.owns(next.snapshot, cfg) && await d.capture(pane.paneId).catch(() => "") === sample.screen
      && d.tracker.activitySequence() === sample.activity;
  }

  private async restart(cfg: CtoPaneConfig, pane: CtoPaneSnapshot, reason: string, sample?: NonNullable<CtoHealthChecker["sample"]>): Promise<void> {
    await withSlotSendLock(CTO_SLOT_ID, async () => {
      const d = this.deps;
      const now = this.now();
      this.attempts = this.attempts.filter((at) => now - at < 3_600_000);
      if (this.attempts.length >= CTO_MAX_RESTARTS_PER_HOUR) {
        this.report("cto_restart_budget_exhausted", { paneId: pane.paneId, reason });
        return;
      }
      if (now - (this.attempts.at(-1) ?? -Infinity) < CTO_RESTART_COOLDOWN_MS) return;
      const current = d.config();
      if (current.launchCommand !== cfg.launchCommand || current.agyHome !== cfg.agyHome || current.cwd !== cfg.cwd || current.executable !== cfg.executable) return;
      if (sample) {
        if (!(await this.stillFrozen(cfg, pane, sample))) return;
      } else {
        const next = await d.verify(current);
        if (!next.ok || !next.snapshot.dead || next.snapshot.paneId !== pane.paneId || next.snapshot.pid !== pane.pid) return;
      }
      this.attempts.push(now); // Count even failed/unknown launches, not just successful ones.
      const expectedState = pane.dead ? "#{==:#{pane_dead},1}" : "#{&&:#{==:#{pane_dead},0},#{==:#{pane_in_mode},0}}";
      const expected = `#{&&:#{==:#{pane_id},${pane.paneId}},#{&&:#{==:#{pane_pid},${pane.pid}},${expectedState}}}`;
      const launch = `respawn-pane ${pane.dead ? "" : "-k "}-t ${pane.paneId} -c ${ctoShellQuote(cfg.cwd)} ${ctoShellQuote(`exec ${cfg.launchCommand}`)}`;
      try {
        const result = await d.run(`tmux if-shell -F -t ${pane.paneId} ${ctoShellQuote(expected)} ${ctoShellQuote(launch)} ${ctoShellQuote("display-message -p cto_ownership_changed")}`, { timeout: 5_000 });
        if (result.stdout.includes("cto_ownership_changed")) return;
        d.tracker.reset();
        this.sample = null;
        d.log("cto_restart_submitted", { paneId: pane.paneId, reason });
      } catch {
        d.log("cto_restart_unconfirmed", { paneId: pane.paneId, reason });
      }
    });
  }
}

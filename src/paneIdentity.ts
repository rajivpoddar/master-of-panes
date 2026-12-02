import { resolve } from "node:path";

import type { ExecShellResult } from "./asyncCommand.js";
import { execShell } from "./asyncCommand.js";
import { DEFAULT_DEV_SLOT_COUNT, runtimeIdentity } from "./slotConfig.js";
import { loadCtoPaneConfig } from "./ctoPane.js";

export type PaneIdentitySnapshot = {
  slot: number;
  address: string;
  /** Immutable tmux pane identity captured by the same probe as currentPath. */
  paneId: string;
  currentPath: string;
  expectedPath: string;
};

export type PaneIdentityResult =
  | { ok: true; snapshot: PaneIdentitySnapshot }
  | { ok: false; reason: "unknown_slot" | "pane_unavailable" | "checkout_mismatch"; detail: string };

export type PaneCommandRunner = (command: string, options?: { timeout?: number }) => Promise<ExecShellResult>;

export function paneAddress(slot: number): string {
  return runtimeIdentity(slot)?.paneAddress ?? `0:0.${slot}`;
}

function shellEscape(value: string): string {
  return `'${value.replace(/'/g, "'\\\\''")}'`;
}

function parsePaneIdentityLine(line: string): { paneId: string; panePath: string } | null {
  const fields = line.trim().split("|", 2);
  const paneId = fields[0]?.trim() ?? "";
  const panePath = fields[1]?.trim() ?? "";
  if (!panePath || !/^%\d+$/.test(paneId)) return null;
  return { paneId, panePath };
}

/**
 * Per-command timeout under ONE caller deadline (CTO REVISE C0ALZJHGE49 thread 1795798240.220189,
 * ts 1795801872.756899): never more than `capMs`, never past `deadline`. Returns null once the deadline has passed,
 * so a caller never starts a command it cannot finish, and never passes 0 (child_process treats 0 as "no timeout").
 */
export function commandTimeout(deadline: number | undefined, capMs: number, now = Date.now()): number | null {
  if (deadline === undefined) return capMs;
  const remaining = Math.floor(deadline - now);
  return remaining > 0 ? Math.min(capMs, remaining) : null;
}

export function expectedCheckoutPath(slot: number): string | null {
  if (slot === 0) return "/Users/rajiv/Downloads/projects/heydonna-app";
  return runtimeIdentity(slot)?.checkoutPath ?? null;
}

export function validatePaneIdentity(
  slot: number,
  currentPath: string,
  paneId: string,
): PaneIdentityResult {
  if (!/^%\d+$/.test(paneId)) {
    return { ok: false, reason: "pane_unavailable", detail: `pane ${paneAddress(slot)} returned no immutable pane id` };
  }
  const expectedPath = expectedCheckoutPath(slot);
  if (!expectedPath) {
    return { ok: false, reason: "unknown_slot", detail: `no runtime identity is configured for slot ${slot}` };
  }
  const trimmedCurrent = currentPath.trim();
  const normalizedCurrent = trimmedCurrent ? resolve(trimmedCurrent) : "";
  const normalizedExpected = resolve(expectedPath);
  if (!normalizedCurrent || normalizedCurrent !== normalizedExpected) {
    return {
      ok: false,
      reason: "checkout_mismatch",
      detail: `pane ${paneAddress(slot)} is ${normalizedCurrent || "empty"}; expected ${normalizedExpected}`,
    };
  }
  return {
    ok: true,
    snapshot: {
      slot,
      address: paneAddress(slot),
      paneId,
      currentPath: normalizedCurrent,
      expectedPath: normalizedExpected,
    },
  };
}

/**
 * Verify the pane's actual checkout before any pane-targeted mutation.
 * A mismatch is deliberately fail-closed: numeric tmux addresses are not
 * sufficient identity when a pane was inserted, reused, or manually launched.
 */
export async function verifyPaneIdentity(
  slot: number,
  runShell: PaneCommandRunner = execShell,
  /** Optional absolute deadline (ms epoch) shared by EVERY probe below, the fallback scan included. */
  deadline?: number,
): Promise<PaneIdentityResult> {
  if (!expectedCheckoutPath(slot)) {
    return { ok: false, reason: "unknown_slot", detail: `no runtime identity is configured for slot ${slot}` };
  }
  const address = paneAddress(slot);
  const ctoPaneId = slot === 0 ? loadCtoPaneConfig().paneId : "";
  const expired: PaneIdentityResult = { ok: false, reason: "pane_unavailable", detail: `pane ${address} identity probe deadline expired` };
  try {
    const firstTimeout = commandTimeout(deadline, 3_000);
    if (firstTimeout === null) return expired;
    const result = await runShell(
      // A literal tab is rendered as an underscore by tmux under the
      // launchd environment used by the service.  Use a stable delimiter
      // so the immutable pane id/path probe is environment-independent.
      `tmux display-message -t ${address} -p '#{pane_id}|#{pane_current_path}'`,
      { timeout: firstTimeout },
    );
    const direct = parsePaneIdentityLine(result.stdout.trimEnd().split(/\r?\n/, 1)[0] ?? "");
    if (direct && (!ctoPaneId || direct.paneId !== ctoPaneId)) {
      const gitTimeout = commandTimeout(deadline, 3_000);
      if (gitTimeout === null) return expired;
      try {
        const checkout = await runShell(
          `git -C ${shellEscape(direct.panePath)} rev-parse --show-toplevel`,
          { timeout: gitTimeout },
        );
        const validated = validatePaneIdentity(slot, checkout.stdout, direct.paneId);
        if (validated.ok) return validated;
      } catch {
        // The address may have been rebound; continue with the read-only scan.
      }
    }

    // Numeric pane addresses can be rebound by layout changes. Resolve the
    // slot by its expected checkout in the fixed MoP window, then pin all
    // subsequent effects to the one immutable tmux pane id returned here.
    const listTimeout = commandTimeout(deadline, 3_000);
    if (listTimeout === null) return expired;
    const listed = await runShell(
      `tmux list-panes -t ${address.slice(0, address.lastIndexOf("."))} -F '${slot === 0 ? "#{pane_index}|" : ""}#{pane_id}|#{pane_current_path}'`,
      { timeout: listTimeout },
    );
    const matches: PaneIdentitySnapshot[] = [];
    const lines = listed.stdout.trimEnd().split(/\r?\n/).filter(Boolean);
    if (lines.length === 0) {
      return { ok: false, reason: "pane_unavailable", detail: `pane ${address} returned no enumerable immutable panes` };
    }
    for (const line of lines) {
      const separator = slot === 0 ? line.indexOf("|") : -1;
      const index = slot === 0 ? line.slice(0, separator) : "";
      if (slot === 0 && (separator < 0 || !/^\d+$/.test(index))) {
        return { ok: false, reason: "pane_unavailable", detail: `pane ${address} enumeration contained malformed index` };
      }
      const candidate = parsePaneIdentityLine(slot === 0 ? line.slice(separator + 1) : line);
      if (!candidate) {
        return { ok: false, reason: "pane_unavailable", detail: `pane ${address} enumeration contained malformed identity` };
      }
      if (slot === 0 && (index === "1" || (ctoPaneId && candidate.paneId === ctoPaneId))) continue;
      // A scan cut short by the deadline cannot prove "exactly one match": fail closed, never a partial answer.
      const scanTimeout = commandTimeout(deadline, 3_000);
      if (scanTimeout === null) return expired;
      try {
        const checkout = await runShell(
          `git -C ${shellEscape(candidate.panePath)} rev-parse --show-toplevel`,
          { timeout: scanTimeout },
        );
        const validated = validatePaneIdentity(slot, checkout.stdout, candidate.paneId);
        if (validated.ok) matches.push(validated.snapshot);
      } catch {
        // A pane disappearing or leaving its checkout is not a match.
      }
    }
    if (matches.length === 1) {
      return { ok: true, snapshot: { ...matches[0], address } };
    }
    return {
      ok: false,
      reason: "pane_unavailable",
      detail: `pane ${address} expected exactly one matching immutable checkout, found ${matches.length}`,
    };
  } catch (error) {
    return {
      ok: false,
      reason: "pane_unavailable",
      detail: `pane ${address} identity probe failed: ${error instanceof Error ? error.message : String(error)}`,
    };
  }
}

export function validatePaneLayout(
  paneAddresses: readonly string[],
  slotCount = DEFAULT_DEV_SLOT_COUNT,
): { ok: true } | { ok: false; reason: string } {
  const expected = Array.from({ length: slotCount + 1 }, (_, index) => `0:0.${index}`);
  const actual = [...paneAddresses];
  if (actual.length !== expected.length || new Set(actual).size !== actual.length) {
    return { ok: false, reason: `expected ${expected.length} unique panes, got ${actual.length}` };
  }
  const sortedExpected = [...expected].sort();
  const sortedActual = actual.sort();
  if (sortedActual.some((address, index) => address !== sortedExpected[index])) {
    return { ok: false, reason: `pane addresses must be exactly ${expected.join(", ")}` };
  }
  return { ok: true };
}

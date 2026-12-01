/** Canonical numbered-slot configuration shared by every MoP control surface. */
export const PM_SLOT = 0;
export const DEFAULT_DEV_SLOT_COUNT = 8;
/** Dedicated CTO custody/event ID; intentionally excluded from the numbered runtime slot API. */
export const CTO_SLOT_ID = 9;
/** Remove a slot from this list to return it to service. PM is never included. */
export const DECOMMISSIONED_SLOTS: readonly number[] = Object.freeze([1, 2, 3, 4, 5, 6, 7, 8]);
export function isDecommissionedSlot(slot: number): boolean {
  return DECOMMISSIONED_SLOTS.includes(slot);
}
export const DEV_SLOT_NUMBERS: readonly number[] = Object.freeze(
  Array.from({ length: DEFAULT_DEV_SLOT_COUNT }, (_, index) => index + 1),
);
export const RUNTIME_SLOT_NUMBERS: readonly number[] = Object.freeze([
  PM_SLOT,
  ...DEV_SLOT_NUMBERS,
]);

export function isValidDevSlot(slot: number, slotCount = DEFAULT_DEV_SLOT_COUNT): boolean {
  return Number.isInteger(slot) && slot >= 1 && slot <= slotCount;
}

export function isValidRuntimeSlot(slot: number, slotCount = DEFAULT_DEV_SLOT_COUNT): boolean {
  return slot === PM_SLOT || isValidDevSlot(slot, slotCount);
}

export function devSlots(slotCount = DEFAULT_DEV_SLOT_COUNT): number[] {
  if (!Number.isInteger(slotCount) || slotCount < 1 || slotCount > DEFAULT_DEV_SLOT_COUNT) {
    throw new Error(`invalid configured slot count: ${slotCount}`);
  }
  return Array.from({ length: slotCount }, (_, index) => index + 1);
}

export type SlotRuntimeIdentity = {
  slot: number;
  name: string;
  checkoutPath: string;
  jsonlPath: string;
  launchScript: string;
  /** Read-only verified legacy bindings are preserved; S5-S8 are provisioned. */
  legacyConvexDeployment?: string;
  legacyConvexProject?: string;
  convexDeployment?: string;
  convexProject?: string;
  provisioning: "preserve-live" | "create-isolated";
  appPort: number;
  browserSession: string;
  browserProfile: string;
  modalSuffix: string;
  envPath: string;
  /** Explicit tmux address; panes are numbered by position, not by slot. */
  paneAddress: string;
};

/**
 * Checkout-verified tmux layout as of 2026-10-20. The October 7 S6/S7
 * position swap no longer matches the live panes. Addresses remain hints:
 * every effect must verify the checkout and pin the immutable pane id.
 */
export const DEV_SLOT_PANE_ADDRESSES: Readonly<Record<number, string>> = Object.freeze({
  1: "0:0.1",
  2: "0:0.2",
  3: "0:0.3",
  4: "0:0.4",
  5: "0:0.5",
  6: "0:0.6",
  7: "0:0.7",
  8: "0:0.8",
});

export const DEV_SLOT_NAMES: Readonly<Record<number, string>> = Object.freeze({
  1: "Rohini",
  2: "Hasta",
  3: "Ashwini",
  4: "Chitra",
  5: "Revati",
  6: "Slot6",
  7: "Swati",
  8: "Anuradha",
});

/** Explicit per-slot identities; values are configuration, not a state store. */
export const SLOT_RUNTIME_IDENTITIES: Readonly<Record<number, SlotRuntimeIdentity>> =
  Object.freeze(Object.fromEntries(
    DEV_SLOT_NUMBERS.map((slot) => [slot, {
      slot,
      name: DEV_SLOT_NAMES[slot],
      checkoutPath: `/Users/rajiv/Downloads/projects/heydonna-app-300${slot}`,
      jsonlPath: `/Users/rajiv/.claude/projects/-Users-rajiv-Downloads-projects-heydonna-app-300${slot}`,
      launchScript: `/Users/rajiv/.claude/scripts/launch-slot-${slot}.sh`,
      ...(slot === 1 ? { legacyConvexDeployment: "dev:uncommon-buffalo-66", legacyConvexProject: "heydonna-slot-1", provisioning: "preserve-live" as const } :
        slot === 2 ? { legacyConvexDeployment: "dev:optimistic-camel-445", legacyConvexProject: "heydonna", provisioning: "preserve-live" as const } :
        slot === 3 ? { legacyConvexDeployment: "dev:handsome-finch-141", legacyConvexProject: "heydonna-slot-3", provisioning: "preserve-live" as const } :
        slot === 4 ? { legacyConvexDeployment: "dev:knowing-orca-670", legacyConvexProject: "heydonna-slot-4", provisioning: "preserve-live" as const } :
        { convexDeployment: `heydonna-slot-${slot}`, convexProject: `heydonna-slot-${slot}`, provisioning: "create-isolated" as const }),
      appPort: 3000 + slot,
      browserSession: `slot${slot}`,
      browserProfile: `/Users/rajiv/.agent-browser/profiles/admin-slot${slot}`,
      modalSuffix: `-slot${slot}`,
      envPath: `/Users/rajiv/Downloads/projects/heydonna-app-300${slot}/.env.local`,
      paneAddress: DEV_SLOT_PANE_ADDRESSES[slot],
    } satisfies SlotRuntimeIdentity])) as Record<number, SlotRuntimeIdentity>);

export function runtimeIdentity(slot: number): SlotRuntimeIdentity | null {
  return SLOT_RUNTIME_IDENTITIES[slot] ?? null;
}

/** Entrances, exits and resizes over a Daily / Weekly / Monthly window (website: ActiveEquityBody). */
import type { Change } from "./types";

/** Active weight, else raw weight, else unknown. null (a catch-up fund) is NEVER treated as zero. */
export const deltaOf = (c: Change): number | null => c.activeWeightDelta ?? c.weightDelta ?? null;

/**
 * Which way the position was TRADED: the API's split-adjusted share-count
 * `direction` (api/data.py change_direction), mirroring the website's
 * changeDirection. Active weight nets each trade against the fund's pro-rata
 * inflow, so a buy smaller than the inflow comes out negative (DRAM bought
 * MU, Samsung and Hynix all week and the app said "Trimmed"). A position whose
 * share count rose is never a trim. Older payloads fall back to the delta sign.
 */
export function directionOf(c: Change): "buying" | "selling" | "unchanged" {
  if (c.type === "NEW") return "buying";
  if (c.type === "REMOVED") return "selling";
  if (c.direction === "buying" || c.direction === "selling" || c.direction === "unchanged") return c.direction;
  const d = deltaOf(c) ?? 0;
  return d > 0 ? "buying" : d < 0 ? "selling" : "unchanged";
}

export interface PeriodChanges {
  entrances: Change[];
  exits: Change[];
  increased: Change[];
  trimmed: Change[];
  /** Rows with no known delta (e.g. catch-up): counted, never ranked. Drift-only rows are in no bucket. */
  unknown: number;
}

export function splitPeriod(changes: Change[]): PeriodChanges {
  const eq = changes.filter((c) => !c.isOption);
  const entrances = eq.filter((c) => c.type === "NEW");
  const exits = eq.filter((c) => c.type === "REMOVED");
  const changed = eq.filter((c) => c.type === "CHANGED");
  const withDelta = changed.map((c) => ({ c, d: deltaOf(c) })).filter((x): x is { c: Change; d: number } => x.d !== null);
  return {
    entrances,
    exits,
    // Bucket by what was traded (share count); rank within a bucket by active weight.
    // Rows whose share count did not move are price drift, not a trade: shown in neither (website parity).
    increased: withDelta.filter((x) => directionOf(x.c) === "buying").sort((a, b) => b.d - a.d).map((x) => x.c),
    trimmed: withDelta.filter((x) => directionOf(x.c) === "selling").sort((a, b) => a.d - b.d).map((x) => x.c),
    unknown: changed.length - withDelta.length,
  };
}

export const PERIOD_LABEL = { daily: "Daily", weekly: "Past 7 days", monthly: "Past 30 days" } as const;

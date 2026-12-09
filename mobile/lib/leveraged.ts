/** Leveraged/inverse ETFs on an underlying (/api/v1/leveraged/{ticker}, re-priced nightly). */
export interface LeveragedFund {
  symbol: string;
  leverage: number | null;
  avgDollarVolume20d: number | null;
}

export interface LeveragedDetail {
  underlying: string;
  group: string;
  matchedVia: "underlying" | "alias" | "fund";
  isLeveragedFund: boolean;
  long: LeveragedFund | null;
  short: LeveragedFund | null;
  otherLongs: string[];
  otherShorts: string[];
  asOf: string | null;
  thinBelowUsd: number;
}

/** "$554M", "$4.6M", "$12.5B", "<$0.1M": 20-day average daily dollar volume. */
export function formatDollarVolume(v: number | null | undefined): string {
  if (v == null) return "—";
  if (v >= 1e9) return `$${(v / 1e9).toFixed(1)}B`;
  if (v >= 1e8) return `$${Math.round(v / 1e6)}M`;
  if (v >= 1e5) return `$${(v / 1e6).toFixed(1)}M`;
  return "<$0.1M";
}

export function formatLeverage(l: number | null | undefined): string {
  if (l == null) return "";
  return `${l > 0 ? "+" : ""}${Number.isInteger(l) ? l : l.toFixed(2)}x`;
}

/** Under the thin line, spreads get wide: watch-only. */
export const isThin = (f: LeveragedFund, thinBelowUsd: number): boolean => (f.avgDollarVolume20d ?? 0) < thinBelowUsd;

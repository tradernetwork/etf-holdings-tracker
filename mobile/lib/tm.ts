// Mirrors etf-dashboard/lib/tm.ts. The tag only says the visitor came from this app. No referral code since
// 2026-12-29 (owner decision): never add ?ref= here, tradermatrix.pro ignores UTM tags when it is present.
const TM_TAG = "utm_source=tickertrace&utm_medium=app";
export const TM_URL = `https://www.tradermatrix.pro/?${TM_TAG}`;
export const TM_GOLD = "#E0B03A";

/** Per-ticker TraderMatrix live-flow page; homepage if the symbol looks odd. */
export function tmHref(ticker?: string): string {
  const t = ticker?.trim().toUpperCase();
  if (!t || !/^[A-Z0-9.\-]{1,12}$/.test(t)) return TM_URL;
  return `https://www.tradermatrix.pro/live-flow/${encodeURIComponent(t)}?${TM_TAG}`;
}

/** Where a fund lives now: its free page on TraderMatrix, or the list of every fund when none is given. */
export function tmFundHref(fund?: string): string {
  const f = fund?.trim().toUpperCase();
  return `https://www.tradermatrix.pro/funds${f && /^[A-Z0-9.\-]{1,12}$/.test(f) ? `/${encodeURIComponent(f)}` : ""}?${TM_TAG}`;
}

/** One place for the TraderMatrix hand-off URL. The tag only says the visitor
 *  came from TickerTrace. No referral code since 2026-12-29 (owner decision):
 *  never add ?ref= here, tradermatrix.pro ignores UTM tags when it is present. */
export const TM_TAG = 'utm_source=tickertrace&utm_medium=referral';
export const TM_URL = `https://www.tradermatrix.pro/?${TM_TAG}`;

/** The same destination with no tag. This is what goes in the rendered
 *  href, so crawlers see a clean link to TraderMatrix and not thousands of
 *  sitewide tagged variants (TraderMatrix SEO audit, 2026-12-09). TMLink puts
 *  the tag on the moment a person activates the link, so visits are still
 *  counted. */
export const TM_CLEAN_URL = 'https://www.tradermatrix.pro/';

/** TraderMatrix's public per-ticker pages. All three answer 200 for any symbol
 *  (unknown ones render a noindex page), verified 2026-12-03. */
export type TmTickerPage = 'live-flow' | 'quality-score' | 'options-volume';

function tickerPath(ticker: string | undefined, page: TmTickerPage): string | null {
    const t = ticker?.trim().toUpperCase();
    if (!t || !/^[A-Z0-9.\-]{1,12}$/.test(t)) return null;
    return `https://www.tradermatrix.pro/${page}/${encodeURIComponent(t)}`;
}

/** Per-ticker deep link: TraderMatrix's live-flow page by default (200, no
 *  redirect; verified 2026-10-12). Falls back to the homepage. */
export function tmHref(ticker?: string, page: TmTickerPage = 'live-flow'): string {
    const p = tickerPath(ticker, page);
    return p ? `${p}?${TM_TAG}` : TM_URL;
}

/** tmHref without the tag: the crawler-visible href. */
export function tmCleanHref(ticker?: string, page: TmTickerPage = 'live-flow'): string {
    return tickerPath(ticker, page) ?? TM_CLEAN_URL;
}

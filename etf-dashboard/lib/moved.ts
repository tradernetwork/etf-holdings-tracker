import { TM_CLEAN_URL, TM_TAG } from './tm.ts';

/** Where each TickerTrace page lives on TraderMatrix since 2026-12-29.
 *  Not here on purpose, so they stay on this site:
 *  - /watchlist: the list is only in this browser's storage, so people need the page to get it out.
 *  - /privacy: the Play Store listing points at it.
 *  - /api/*, /openapi.json, /llms.txt, /.well-known: programs and the phone app read them. */
const PAGES: Record<string, string> = {
    '/': 'funds',
    '/dashboard': 'funds',
    '/changes': 'funds',
    '/equity': 'funds',
    '/funds': 'funds',
    '/holdings': 'funds',
    '/layering': 'funds',
    '/stocks': 'funds',
    '/income': 'funds/income',
    '/effectiveness': 'funds/income',
    '/leveraged': 'screeners/leveraged',
    '/options-listings': 'options-listings',
};
const SYMBOL_RE = /^[A-Z0-9.\-]{1,12}$/;

function symbol(raw: string | null | undefined): string | null {
    if (!raw) return null;
    try {
        const s = decodeURIComponent(raw).trim().toUpperCase();
        return SYMBOL_RE.test(s) && /[A-Z0-9]/.test(s) ? s : null;
    } catch {
        return null;
    }
}

/** The TraderMatrix address for a page here, or null when the page stays. People get the source tag so the
 *  visit is counted; search engines get the clean address, the one TraderMatrix calls canonical. */
export function movedTo(path: string, opts: { q?: string | null; tagged: boolean }): string | null {
    const p = path.length > 1 ? path.replace(/\/+$/, '') : path;
    let to: string | undefined = Object.hasOwn(PAGES, p) ? PAGES[p] : undefined;
    const detail = /^\/(stocks|fund|income)\/([^/]+)$/.exec(p);
    if (detail) {
        const s = symbol(detail[2]);
        to = !s ? 'funds' : detail[1] === 'stocks' ? `funds/stock/${s}` : `funds/${s}`;
    } else if (p === '/dashboard' && symbol(opts.q)) {
        to = `funds/stock/${symbol(opts.q)}`;
    }
    return to ? `${TM_CLEAN_URL}${to}${opts.tagged ? `?${TM_TAG}` : ''}` : null;
}

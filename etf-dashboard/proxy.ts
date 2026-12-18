import { NextResponse, type NextRequest } from 'next/server';
import { checkRateLimit } from '@vercel/firewall';
import { slowDownHtml, trafficLogLine, visitorKind, type HitOutcome } from '@/lib/traffic';

/** Runs in front of the per-stock and per-fund pages only (see matcher).
 *
 *  1. Logs who asked: one "[traffic]" JSON line with user agent, IP, country,
 *     city, JA4 fingerprint and referer. Search the runtime logs for
 *     "[traffic]" to see who is crawling.
 *  2. Soft limit: asks the Vercel Firewall rule with rate-limit ID
 *     "detail-pages" whether this IP is over its budget. If it is, the visitor
 *     gets a small 429 page pointing at TraderMatrix (with ?ref=MPHINANCE)
 *     instead of a page render, so no function sits waiting on the API.
 *     Search engine crawlers skip the check.
 *
 *  Fails open: if the firewall rule is missing, the check errors or it takes
 *  longer than RATE_CHECK_TIMEOUT_MS, the page renders as before. The hard
 *  backstop is a separate firewall rule that answers 429 at the edge before
 *  this code runs. */

const RATE_LIMIT_ID = 'detail-pages';
const RATE_CHECK_TIMEOUT_MS = 750;

export async function proxy(request: NextRequest) {
    const path = request.nextUrl.pathname;
    const kind = visitorKind(request.headers.get('user-agent'));

    let outcome: HitOutcome = 'pass';
    if (kind !== 'search' && process.env.VERCEL_ENV === 'production') {
        try {
            const { rateLimited } = await checkRateLimit(RATE_LIMIT_ID, {
                request,
                timeout: RATE_CHECK_TIMEOUT_MS,
            });
            if (rateLimited) outcome = 'soft_limited';
        } catch {
            outcome = 'check_failed';
        }
    }

    console.log(trafficLogLine(path, request.headers, outcome));

    if (outcome === 'soft_limited') {
        return new NextResponse(slowDownHtml(path), {
            status: 429,
            headers: {
                'content-type': 'text/html; charset=utf-8',
                'cache-control': 'no-store',
                'retry-after': '60',
                'x-robots-tag': 'noindex, nofollow',
            },
        });
    }
    return NextResponse.next();
}

export const config = {
    // Page requests only (one path segment, so opengraph-image is not
    // matched). Prefetches carry the next-router-prefetch header;
    // they are skipped so a person hovering a list of tickers isn't counted
    // as a crawler, and so the log stays one line per real page view.
    matcher: [
        {
            source: '/stocks/:ticker',
            missing: [{ type: 'header', key: 'next-router-prefetch' }],
        },
        {
            source: '/fund/:fund',
            missing: [{ type: 'header', key: 'next-router-prefetch' }],
        },
    ],
};

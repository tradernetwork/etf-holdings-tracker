import { tmHref } from './tm.ts';

/** Pure helpers for proxy.ts: who is hitting the detail pages, and what a
 *  throttled visitor sees. No Next or network imports, so node --test can run
 *  them directly.
 *
 *  Background: on 2026-12-10 a crawler sent 788 requests to /stocks/[ticker]
 *  in five minutes (normal is ~20), every page fetched api.tickertrace.pro,
 *  the API timed out under load and function duration went up 15x. Vercel's
 *  runtime logs carry no user agent, so we could not tell who it was. */

/** Search engine crawlers we never throttle (the SEO work depends on them).
 *  A user agent can be faked, so this only decides who skips the soft limit;
 *  the firewall's own rules are the real backstop. */
const SEARCH_CRAWLER_RE =
    /googlebot|google-inspectiontool|storebot-google|bingbot|adidxbot|msnbot|duckduckbot|applebot|yandex(bot|images)|baiduspider|slurp/i;

/** Anything else that says it is automated: AI crawlers, SEO tools, scripts. */
const OTHER_BOT_RE =
    /bot\b|bot\/|crawl|spider|scrape|python-requests|python-urllib|aiohttp|httpx|go-http-client|curl\/|wget|java\/|okhttp|axios|node-fetch|undici|headless|phantomjs|gptbot|claudebot|anthropic|perplexity|bytespider|ccbot|amazonbot|meta-externalagent|semrush|ahrefs|mj12|dotbot|petalbot/i;

export type VisitorKind = 'search' | 'bot' | 'browser' | 'unknown';

export function visitorKind(userAgent: string | null | undefined): VisitorKind {
    const ua = userAgent?.trim();
    if (!ua) return 'unknown';
    if (SEARCH_CRAWLER_RE.test(ua)) return 'search';
    if (OTHER_BOT_RE.test(ua)) return 'bot';
    return 'browser';
}

type HeaderSource = { get(name: string): string | null };

/** First address in x-forwarded-for, else x-real-ip. */
export function clientIp(headers: HeaderSource): string | null {
    const xff = headers.get('x-forwarded-for');
    const first = xff?.split(',')[0]?.trim();
    return first || headers.get('x-real-ip') || null;
}

function decodeHeader(v: string | null): string | null {
    if (!v) return null;
    try { return decodeURIComponent(v); } catch { return v; }
}

export type HitOutcome = 'pass' | 'soft_limited' | 'check_failed';

/** One JSON log line per detail-page request. Prefixed with "[traffic]" so it
 *  can be searched in Vercel's runtime logs, then grouped by ua / ip / ja4. */
export function trafficLogLine(
    path: string,
    headers: HeaderSource,
    outcome: HitOutcome,
): string {
    const ua = headers.get('user-agent');
    return '[traffic] ' + JSON.stringify({
        path,
        kind: visitorKind(ua),
        outcome,
        ip: clientIp(headers),
        country: headers.get('x-vercel-ip-country'),
        region: headers.get('x-vercel-ip-country-region'),
        city: decodeHeader(headers.get('x-vercel-ip-city')),
        ja4: headers.get('x-vercel-ja4-digest'),
        ua: ua ? ua.slice(0, 300) : null,
        referer: headers.get('referer')?.slice(0, 200) ?? null,
    });
}

/** The ticker or fund in a /stocks/X or /fund/X path, if it looks like one. */
export function symbolFromPath(path: string): string | null {
    const m = /^\/(?:stocks|fund)\/([^/?#]+)/.exec(path);
    if (!m) return null;
    let raw: string;
    try { raw = decodeURIComponent(m[1]); } catch { return null; }
    const t = raw.trim().toUpperCase();
    return /^[A-Z0-9.\-]{1,12}$/.test(t) ? t : null;
}

/** What a visitor over the soft limit gets instead of the page: a small
 *  self-contained HTML page (no React, no API call) that points at
 *  TraderMatrix with the MPHINANCE ref code. Served with 429 and noindex, so
 *  search engines never index it and the ref link can't leak into results. */
export function slowDownHtml(path: string): string {
    const symbol = symbolFromPath(path);
    const tm = tmHref(symbol ?? undefined);
    const lead = symbol
        ? `TraderMatrix has live options flow on <b>${symbol}</b> right now, no waiting.`
        : 'TraderMatrix has live options flow, dark pool prints and gamma levels, no waiting.';
    // path is used only as a same-site link back; keep it to safe characters.
    const back = /^\/[A-Za-z0-9/._\-%]*$/.test(path) ? path : '/';
    return `<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Slow down a sec · TickerTrace</title>
<style>
body{margin:0;min-height:100dvh;display:flex;align-items:center;justify-content:center;background:#0b0f14;color:#e2e8f0;font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;padding:24px}
.card{max-width:440px;background:#111821;border:1px solid #1f2a37;border-radius:14px;padding:32px;text-align:center}
h1{margin:0 0 8px;font-size:22px;color:#fff}
p{margin:0 0 18px;color:#94a3b8}
.tm{display:block;background:#22d3ee;color:#0b0f14;font-weight:700;text-decoration:none;border-radius:10px;padding:12px 16px;margin-bottom:12px}
.again{color:#94a3b8;font-size:13px}
</style>
</head><body><main class="card">
<h1>You're moving fast</h1>
<p>TickerTrace caps how many stock and fund pages one visitor can load per minute. Give it a minute and you're back in.</p>
<p>${lead}</p>
<a class="tm" href="${tm}" rel="noopener" data-placement="rate_limited">Open TraderMatrix</a>
<a class="again" href="${back}">Try this page again</a>
</main></body></html>`;
}

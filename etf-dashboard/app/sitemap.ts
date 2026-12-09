import type { MetadataRoute } from 'next';
import { API_BASE } from '@/lib/api';

const SITE = 'https://tickertrace.pro';

// Rebuilt hourly; the holdings data changes once a day.
export const revalidate = 3600;

const STATIC_PAGES: { path: string; priority: number }[] = [
    { path: '', priority: 1 },
    { path: '/dashboard', priority: 0.9 },
    { path: '/stocks', priority: 0.8 },
    { path: '/funds', priority: 0.8 },
    { path: '/holdings', priority: 0.7 },
    { path: '/changes', priority: 0.7 },
    { path: '/income', priority: 0.7 },
    { path: '/leveraged', priority: 0.6 },
    { path: '/options-listings', priority: 0.6 },
    { path: '/layering', priority: 0.6 },
    { path: '/effectiveness', priority: 0.6 },
    { path: '/equity', priority: 0.6 },
    { path: '/privacy', priority: 0.2 },
];

async function getJson<T>(path: string): Promise<T | null> {
    try {
        const res = await fetch(`${API_BASE}${path}`, {
            next: { revalidate },
            signal: AbortSignal.timeout(15_000),
        });
        return res.ok ? ((await res.json()) as T) : null;
    } catch {
        return null; // fail open: the static pages still ship
    }
}

/** A plain listed symbol (AAPL, BRK.B). Skips CUSIPs, cash lines and option
 *  legs that also live in holdings, which would only be thin pages. */
const CLEAN_TICKER = /^[A-Z]{1,5}(\.[A-Z])?$/;

export default async function sitemap(): Promise<MetadataRoute.Sitemap> {
    const [tickers, funds] = await Promise.all([
        // The 1,000 most widely held names (the API's max page), not all ~10k:
        // the long tail is one-fund odd lots that add crawl load, not search value.
        getJson<{ asOfDate?: string; tickers: { ticker: string }[] }>('/api/v1/tickers?limit=1000&sort=funds'),
        getJson<{ funds: { fund: string; lastHoldingsDate?: string | null }[] }>('/api/v1/funds'),
    ]);

    const asOf = tickers?.asOfDate ? new Date(`${tickers.asOfDate}T00:00:00Z`) : undefined;
    const lastModified = asOf && !Number.isNaN(asOf.getTime()) ? asOf : undefined;

    const staticRoutes: MetadataRoute.Sitemap = STATIC_PAGES.map((p) => ({
        url: `${SITE}${p.path}`,
        lastModified,
        changeFrequency: 'daily',
        priority: p.priority,
    }));

    const stockRoutes: MetadataRoute.Sitemap = (tickers?.tickers ?? [])
        .map((t) => t.ticker?.toUpperCase())
        .filter((t): t is string => !!t && CLEAN_TICKER.test(t))
        .map((t) => ({
            url: `${SITE}/stocks/${encodeURIComponent(t)}`,
            lastModified,
            changeFrequency: 'daily',
            priority: 0.6,
        }));

    const fundRoutes: MetadataRoute.Sitemap = (funds?.funds ?? [])
        .filter((f) => f.fund && CLEAN_TICKER.test(f.fund))
        .map((f) => {
            const d = f.lastHoldingsDate ? new Date(`${f.lastHoldingsDate}T00:00:00Z`) : undefined;
            return {
                url: `${SITE}/fund/${encodeURIComponent(f.fund)}`,
                lastModified: d && !Number.isNaN(d.getTime()) ? d : lastModified,
                changeFrequency: 'daily' as const,
                priority: 0.7,
            };
        });

    return [...staticRoutes, ...fundRoutes, ...stockRoutes];
}

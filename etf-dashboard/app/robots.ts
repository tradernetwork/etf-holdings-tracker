import type { MetadataRoute } from 'next';

/** Everything public is crawlable; the sitemap is how search engines find the
 *  per-stock and per-fund pages. Until 2026-12-03 there was no robots.txt and
 *  no sitemap, so crawlers only found pages by following links. */
export default function robots(): MetadataRoute.Robots {
    return {
        rules: [{ userAgent: '*', allow: '/', disallow: ['/api/', '/watchlist'] }],
        sitemap: 'https://tickertrace.pro/sitemap.xml',
        host: 'https://tickertrace.pro',
    };
}

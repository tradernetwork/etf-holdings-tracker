# Traffic guard for the stock and fund pages

Why: on 2026-12-10 between 22:40 and 22:45 UTC a crawler sent 788 requests to
`/stocks/[ticker]` (normal is ~20 per 5 minutes), mostly obscure tickers.
Every page render calls api.tickertrace.pro, the API timed out under the load,
functions sat waiting, and Vercel flagged function duration up 15x
(0.08 to 1.17 GB-hours). The runtime logs had no user agent, so the crawler
could not be named.

## What the code does (`etf-dashboard/proxy.ts`)

Runs only on `/stocks/<ticker>` and `/fund/<fund>` page requests
(not prefetches, not OG images).

- **Logging.** One line per request, starting with `[traffic]`, holding
  `path`, `kind` (search / bot / browser / unknown, from the user agent),
  `outcome`, `ip`, `country`, `region`, `city`, `ja4`, `ua`, `referer`.
  In Vercel: Logs, search `[traffic]`.
- **Soft limit.** Asks the firewall rule with rate-limit ID `detail-pages`
  whether this IP is over budget. Over budget gets a 429 page (no API call,
  noindex) that points at TraderMatrix with the TickerTrace source tag. Search engine
  crawlers skip the check. If the rule is missing or the check fails or takes
  over 750 ms, the page renders as before.

## Firewall rules (Vercel dashboard: ticker-trace, Firewall, Configure)

1. **Detail pages: soft limit**
   - If `@vercel/firewall` (Rate limit ID) equals `detail-pages`
   - Then Rate Limit: fixed window, 60 s, 40 requests, key IP, follow-up 429
2. **Stock pages: hard limit** (answers at the edge, the function never runs)
   - If Request Path starts with `/stocks/`
   - And User Agent does not match
     `(?i)(googlebot|google-inspectiontool|bingbot|adidxbot|duckduckbot|applebot|yandex|baiduspider|slurp)`
   - Then Rate Limit: fixed window, 60 s, 120 requests, key IP, follow-up 429
3. **Stock pages: fingerprint watch** (optional, start in Log)
   - If Request Path starts with `/stocks/`, same user agent exception
   - Then Rate Limit: fixed window, 60 s, 300 requests, key JA4, follow-up Log
   - A crawler spread over many IPs slips past rule 2 but usually shares one
     TLS fingerprint. If the logs show rule 3 catching it, switch it to Challenge.

Visitors between 40 and 120 page loads a minute see the TraderMatrix page;
above 120 they get the plain firewall 429.

"""
TickerTrace FastAPI Server

Public, fully-open REST API for institutional ETF holdings data.
Firebase Auth and Stripe billing were removed May 2026 — TickerTrace is free
forever; we monetize through TraderMatrix.Pro (referral) instead. TraderDaddy
rebranded to TraderMatrix in September 2026; traderdaddy.pro now 301-redirects
to www.tradermatrix.pro.

The /auth/* endpoints (email+password register/login/me) are kept for any
future internal use, but the dashboard no longer renders auth UI.

Usage:
    uvicorn api.server:app --port 8100 --reload

Env vars (all optional):
    TICKERTRACE_BASE_URL — defaults to http://localhost:8100
    ALLOWED_ORIGINS      — comma-separated CORS allowlist; defaults to known sites
"""

import asyncio
import threading
import logging
from pathlib import Path
import os
import threading
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional

import structlog
from fastapi import FastAPI, Response, HTTPException, Query, Request, Depends, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

from . import data, usage
from . import income
from . import structures
from . import leveraged
from . import trades
from . import auth
from . import visits
from . import retail_feed
from .response_schemas import install_response_schemas
from .mcp_server import mcp
# Heavy import paid at server startup, not on first request (review #18)
from effectiveness import analyze_all_funds, analyze_fund


# ─── Structured logging (review #20) ─────────────────────────────
# JSON output → docker logs are greppable / parseable; per-request bound
# context (request_id, path, method) flows through every log call.
logging.basicConfig(format="%(message)s", level=logging.INFO)
structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    logger_factory=structlog.PrintLoggerFactory(),
    cache_logger_on_first_use=True,
)
log = structlog.get_logger()


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Attach a request_id to every log line emitted while handling a request."""

    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=rid,
            path=request.url.path,
            method=request.method,
        )
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("request_failed")
            raise
        else:
            duration_ms = round((time.perf_counter() - start) * 1000, 1)
            log.info("request", status=response.status_code, duration_ms=duration_ms)
            response.headers["x-request-id"] = rid
            return response

BASE_URL = os.getenv("TICKERTRACE_BASE_URL", "http://localhost:8100")

# ─── CORS allowlist ──────────────────────────────────────────────
_DEFAULT_ORIGINS = [
    "https://tickertrace.pro",
    "https://www.tickertrace.pro",
    "https://traderdaddy.pro",
    "https://www.traderdaddy.pro",
    "https://tradermatrix.pro",
    "https://www.tradermatrix.pro",
    "http://localhost:3000",
    "http://localhost:3001",
]
_env_origins = os.getenv("ALLOWED_ORIGINS", "")
ALLOWED_ORIGINS = (
    [o.strip() for o in _env_origins.split(",") if o.strip()]
    if _env_origins
    else _DEFAULT_ORIGINS
)

# ─── Rate limiter (per-IP, in-memory) ────────────────────────────
# headers_enabled is intentionally False: when True, slowapi tries to inject
# X-RateLimit-* headers into the response BEFORE FastAPI has materialized the
# dict return into a JSONResponse, which raises:
#   "parameter `response` must be an instance of starlette.responses.Response"
# and 500s every rate-limited endpoint. Rate limiting itself (the 429 path)
# still works fine; we just don't advertise remaining quota in headers.
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["120/minute", "10000/day"],
    headers_enabled=False,
)


def _effectiveness_refresher(interval_s: float = 60.0) -> None:
    """Warm at startup, then recompute whenever a data-only sync changes the as-of
    date (no restart happens then). Each uvicorn worker runs its own."""
    while True:
        try:
            _all_effectiveness()
        except Exception as e:  # never kill the loop over one bad refresh
            log.warning("effectiveness_prewarm_error", error=str(e))
        time.sleep(interval_s)


# ─── Lifespan: one-time startup work ─────────────────────────────
# 2 workers and MCP sessions would otherwise live in one worker's memory (now 1 worker; keep stateless anyway).
# 2 workers and MCP sessions would otherwise live in one worker's memory.
mcp_app = mcp.http_app(path="/mcp", stateless_http=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    auth.init_db()
    usage.counter.start()
    retail_feed_stop = threading.Event()
    retail_feed.start(retail_feed_stop)
    log.info("startup_complete", allowed_origins=ALLOWED_ORIGINS)
    if os.environ.get("TT_PREWARM", "1") != "0":
        threading.Thread(target=_effectiveness_refresher, name="effectiveness-prewarm", daemon=True).start()
    # Warm the signal/briefing memo now and after every data-only sync (see data.SnapshotPrewarmer).
    prewarmer = data.SnapshotPrewarmer(on_error=lambda e: log.warning("prewarm_error", error=str(e))) if os.environ.get("TT_PREWARM", "1") != "0" else None
    if prewarmer:
        prewarmer.start()
    # The MCP sub-app needs its own lifespan run (FastAPI doesn't do it for mounts).
    try:
        async with mcp_app.lifespan(_app):
            yield
    finally:
        # Runs even if startup/shutdown of the MCP sub-app raised: never leave the prewarm thread behind.
        if prewarmer:
            stopped = await asyncio.to_thread(prewarmer.stop, 10.0)
            if not stopped:
                log.warning("prewarm_thread_still_running_after_stop")
        # graceful shutdown — close any pooled connections
        retail_feed_stop.set()
        await asyncio.to_thread(usage.counter.stop)
        auth.close_all_connections()
    log.info("shutdown_complete")


app = FastAPI(
    title="TickerTrace API",
    description=(
        "**Free, open API** for institutional ETF activity — daily holdings "
        "changes, conviction scores, sector flow, and cross-fund divergences.\n\n"
        "Track what institutional ETF managers are buying and selling. See "
        "`/api/v1/funds` and `/api/v1/stats` for the current list of tracked "
        "funds and providers.\n\n"
        "AI agents: this API is also available as a remote MCP server at "
        "`https://api.tickertrace.pro/mcp` (open, read-only), and an agent-oriented "
        "overview lives at `/llms.txt`.\n\n"
        "Pair with [TraderMatrix.Pro](https://www.tradermatrix.pro/?ref=MPHINANCE) "
        "if you want a trading agent that uses this data."
    ),
    version="2.0.0",
    servers=[{"url": "https://api.tickertrace.pro"}],
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
    openapi_tags=[
        {
            "name": "public",
            "description": "Open data endpoints. No API key, no auth — just the data.",
        },
        {
            "name": "marketing",
            "description": "Pointers to TraderMatrix.Pro and other useful destinations.",
        },
        {
            "name": "auth",
            "description": (
                "Email + password account endpoints. Hidden from the dashboard UI; "
                "kept for any future internal use."
            ),
        },
    ],
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Anonymous opt-in device management; no DB initialization or worker in request paths.
from .notifications import build_router
app.include_router(build_router(limiter))

# Order matters: CORS first so preflight responses get the right headers,
# request-id second so it logs every actual handler invocation.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization", "X-TickerTrace-Client"],
    expose_headers=["X-Fund-Filter"],
    allow_credentials=False,
)
app.add_middleware(RequestIdMiddleware)


class _GZipSkipMCP(GZipMiddleware):
    """GZip for the REST API, but never for the /mcp streamable-HTTP mount.

    MCP responses can be SSE streams; buffering them behind a compressor
    breaks incremental delivery, so /mcp is passed through untouched.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


# Daily-static read-only data: holdings refresh once a day, so 5 minutes of
# client/CDN caching is safe. /health, /auth*, /mcp and everything else are
# deliberately absent.
_CACHEABLE_EXACT = frozenset({
    "/api/v1/signals", "/api/v1/changes", "/api/v1/funds", "/api/v1/sectors",
    "/api/v1/divergences", "/api/v1/stats", "/api/v1/fund-effectiveness",
    "/api/v1/trades", "/api/v1/leveraged",
})
_CACHEABLE_PREFIXES = (
    "/api/v1/fund/", "/api/v1/ticker/", "/api/v1/options/",
    "/api/v1/fund-effectiveness/", "/api/v1/leveraged/",
)
_CACHE_CONTROL = "public, max-age=300"


def _is_cacheable_path(path: str) -> bool:
    return path in _CACHEABLE_EXACT or path.startswith(_CACHEABLE_PREFIXES)


# Outermost, so it compresses the final bytes (CORS/request-id headers already set).
app.add_middleware(_GZipSkipMCP, minimum_size=1000)


@app.middleware("http")
async def snapshot_aum_context(request: Request, call_next):
    # One existing middleware hop; aggregate tracking adds no I/O or waiting.
    with data.aum_snapshot_scope():
        response = await call_next(request)
    if (request.method == 'GET' and response.status_code == 200
            and 'cache-control' not in response.headers
            and _is_cacheable_path(request.url.path)):
        response.headers['Cache-Control'] = _CACHE_CONTROL
    try:
        if request.method == 'GET' and response.status_code == 200:
            key = usage.request_key(request.url.path, request.headers.get('X-TickerTrace-Client', ''), request.headers.get('User-Agent', ''))
            if key:
                usage.counter.add(*key)
                retail_feed.window.add(key[1], visits._visitor_hash(get_remote_address(request)))
    except Exception:
        pass  # Popularity stats can never turn a successful data request into 500.
    return response


@app.get('/api/v1/admin/usage', include_in_schema=False)
def admin_usage(request: Request):
    import hmac
    expected = os.getenv('ADMIN_TOKEN', '')
    supplied = request.headers.get('Authorization', '')
    if not expected or not hmac.compare_digest(supplied.encode(), ('Bearer ' + expected).encode()):
        raise HTTPException(status_code=404, detail='Not found')
    try:
        days = int(request.query_params.get('days', '7'))
        if not 1 <= days <= 90: raise ValueError()
    except ValueError:
        raise HTTPException(status_code=422, detail='days must be 1–90')
    return usage.report(days=days)


# ─── Validation patterns ─────────────────────────────────────────
_TICKER_PATTERN = re.compile(r"^[A-Za-z0-9.\-]{1,10}$")


# ─── Optional auth (only used by /auth/me) ───────────────────────
async def get_api_key(
    request: Request,
    x_api_key: Optional[str] = Header(None),
) -> Optional[str]:
    """Extract API key from header. Query-param auth is intentionally not supported
    (keys in URLs are logged by proxies/CDNs/browser history)."""
    return x_api_key


async def require_auth(
    request: Request,
    key: Optional[str] = Depends(get_api_key),
):
    """Require and validate API key. Only used by /auth/me now that the API is open."""
    if not key:
        raise HTTPException(
            status_code=401,
            detail="API key required. Pass as X-API-Key header.",
        )
    allowed, reason = auth.check_access(key, request.url.path)
    if not allowed:
        raise HTTPException(status_code=403, detail=reason)
    auth.log_api_call(key, request.url.path)
    return key


# ─── Public (no auth) endpoints ──────────────────────────────────
@app.get("/health", tags=["public"])
@limiter.exempt
def health():
    # `commit` is baked in at image build time (Dockerfile ARG GIT_SHA, passed by
    # sync_data.sh). It exists so the freshness canary can catch the box running
    # stale CODE — asOfDate only ever proved the DATA was current, which is why a
    # four-PR deployment freeze on 2026-09-03 went unnoticed.
    return {"status": "ok", "asOfDate": data.get_as_of_date(),
            "commit": os.environ.get("GIT_SHA", "unknown")}


@app.get("/api/v1/signals", tags=["public"])
@limiter.limit("60/minute")
def get_signals(
    request: Request,
    category: Optional[str] = Query(None, pattern="^(active-equity|option-income)$", description="Restrict to one fund category. Omit for all funds."),
    limit: Optional[int] = Query(None, ge=1, le=200, description="Entries per ranked list (signals buying/selling, briefing topBuys/topSells/crossFundConvergence/activeStreaks). Omit for the default top lists (10 signals each side; briefing 3/3/5/10). The order is identical; a larger limit only extends it. Echoed back as `limit` when given, so a client can tell an older server ignored it."),
):
    """
    Full signal payload — conviction-scored buys/sells, daily changes,
    sector flow, divergences. Fully open, no API key required.

    `category` splits the two fund families: 'active-equity' (ARK, Avantis,
    Corgi, Sprott, Amplify's thematic line) or 'option-income' (YieldMax, Kurv,
    REX, Roundhill, NestYield, NicholasX, Amplify's overlay line). Omit it for
    the historical all-funds behaviour.

    Note that conviction scoring is only meaningful for 'active-equity'. An
    option-income fund's stock book is collateral for its overlay and churns by
    design, so its daily deltas are mechanics, not a view on the company.
    """
    if limit is not None:
        return data.get_full_payload_limited(category=category, limit=limit)
    return data.get_full_payload(category=category)


@app.get("/api/v1/stats", tags=["public"])
@limiter.limit("120/minute")
def get_stats(request: Request):
    """Global stats — funds tracked, unique underlyings, options counts."""
    return data.get_global_stats()


@app.get("/api/v1/sectors", tags=["public"])
@limiter.limit("120/minute")
def get_sectors(request: Request, category: Optional[str] = Query(None, pattern="^(active-equity|option-income)$", description="Restrict to one fund category. Omit for all funds.")):
    """Sector-level inflows / outflows."""
    return data.get_sector_flow(category=category)


@app.get("/api/v1/changes", tags=["public"])
@limiter.limit("60/minute")
def get_changes(
    request: Request,
    provider: Optional[str] = Query(None),
    fund: Optional[str] = Query(None),
    direction: Optional[str] = Query(None),
    period: str = Query("daily", pattern="^(daily|weekly|monthly)$"),
    limit: int = Query(50, ge=1, le=5000),
    page: Optional[int] = Query(None, ge=1, description="Opt into uncapped pagination; 1-based. Default page 1 when size is provided."),
    size: Optional[int] = Query(None, ge=1, le=2000, description="Rows per page, max 2000. Opts into paging; default 2000 when page is provided. Overrides legacy limit."),
    snapshot: Optional[str] = Query(None, max_length=64, description="Token from page 1; later pages return 409 if the snapshot changed."),
    sector: Optional[str] = Query(None, description="Exact sector filter, applied before paging/export."),
    q: Optional[str] = Query(None, max_length=200, description="Case-insensitive ticker/company/fund search."),
    type: Optional[str] = Query(None, pattern="^(NEW|REMOVED|CHANGED)$", description="Raw change type; REMOVED is EXIT in the app. Direction uses active delta, not this raw type."),
    format: str = Query("json", pattern="^(json|csv)$", description="csv exports all filtered rows, ignoring limit/page/size; JSON is the default."),
    category: Optional[str] = Query(None, pattern="^(active-equity|option-income)$", description="Restrict to one fund category. Omit for all funds."),
):
    """Guarded equity position changes, with opt-in uncapped pagination/export.

    Without page/size, legacy limit=50 (max 5000) and response shape/order stay
    unchanged. Supply page or size for stable magnitude/fund/ticker/type ordering
    and total/page/size/pages/snapshot metadata. Pass snapshot on later pages:
    409 means the input snapshots changed; restart at page 1. format=csv exports
    every filtered row, ignoring limit/page/size. Weekly/monthly compare ~7/~30
    calendar days; carried/catch-up funds follow the same existing guards.
    """
    paged = page is not None or size is not None
    try:
        result = data.query_changes(period=period, provider=provider, fund=fund,
                                    direction=direction, category=category, sector=sector,
                                    q=q, change_type=type, stable=paged or format == 'csv')
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if snapshot and snapshot != result['snapshot']:
        raise HTTPException(status_code=409, detail="Snapshot changed; restart at page 1.")
    rows = result['changes']
    if format == 'csv':
        import csv
        import io
        output = io.StringIO(newline='')
        fields = list(dict.fromkeys(k for row in rows for k in row)) or ['fund', 'ticker', 'type', 'activeWeightDelta']
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
        return Response(output.getvalue(), media_type='text/csv', headers={
            'Content-Disposition': f'attachment; filename="changes-{period}-{result["asOfDate"]}.csv"'})
    if not paged:
        return {'asOfDate': result['asOfDate'], 'previousDate': result['previousDate'], 'comparisonTradingDays': result['comparisonTradingDays'],
                'count': len(rows[:limit]), 'changes': rows[:limit]}
    page, size = page or 1, size or 2000
    total = len(rows)
    selected = rows[(page - 1) * size:page * size]
    return {'asOfDate': result['asOfDate'], 'previousDate': result['previousDate'], 'comparisonTradingDays': result['comparisonTradingDays'],
            'snapshot': result['snapshot'], 'count': len(selected), 'changes': selected, 'total': total,
            'page': page, 'size': size, 'pages': (total + size - 1) // size}


@app.get("/api/v1/institutional", tags=["public"])
@limiter.limit("60/minute")
def get_institutional(
    request: Request,
    period: str = Query("daily", pattern="^(daily|weekly|monthly)$"),
    limit: int = Query(25, ge=1, le=100),
):
    """Institutions-as-a-whole flow over a daily/weekly/monthly window.

    Blends every stock-picking fund (pure option-income funds excluded) into
    one AUM-weighted portfolio and reports which tickers that combined book is
    net buying and net selling. The 'combined average weight' view — what
    institutions in aggregate are accumulating or trimming.
    """
    return data.compute_institutional_flow(period=period, limit=limit)


@app.get("/api/v1/institutional-trend", tags=["public"])
@limiter.limit("60/minute")
def get_institutional_trend(request: Request, limit: int = Query(15, ge=1, le=50)):
    """Per-ticker institutional flow across day/week/month at once.

    Each ticker carries its blended-weight change over all three horizons
    (one fixed denominator, so they're directly comparable and overlayable)
    plus an accumulation/distribution signal. Ranked by the monthly move.
    Powers the trend-overlay visual: sustained buying vs. the moment selling
    starts.
    """
    return data.compute_institutional_trend(limit=limit)


@app.get("/api/v1/fund/{fund}", tags=["public"])
@limiter.limit("120/minute")
def get_fund(request: Request, fund: str):
    """Fund holdings detail — top holdings, options count, AUM."""
    if not _TICKER_PATTERN.match(fund):
        raise HTTPException(status_code=400, detail="Invalid fund ticker format")
    detail = data.get_fund_detail(fund.upper())
    if not detail:
        raise HTTPException(status_code=404, detail=f"Fund '{fund.upper()}' not found")
    return detail


# analyze_all_funds() takes ~30s (reads every option fund's full history), far
# past what a phone will wait. Holdings change once a day, so memoise per
# as-of date and share one computation between concurrent requests.
_EFF_LOCK = threading.Lock()
_EFF_CACHE: dict = {"key": None, "value": None}


def _all_effectiveness(allow_stale: bool = False) -> list[dict]:
    """Per-as-of-date memo. `allow_stale` (request path) returns yesterday's result
    while the background refresher recomputes, so a data sync never leaves a phone
    waiting ~30-50s on a cold worker (Apache 504s carry no CORS headers, which the
    browser reports as a bare "Failed to fetch")."""
    key = data.get_as_of_date()
    if _EFF_CACHE["key"] == key and _EFF_CACHE["value"] is not None:
        return _EFF_CACHE["value"]
    if allow_stale and _EFF_CACHE["value"] is not None:
        return _EFF_CACHE["value"]
    with _EFF_LOCK:
        if _EFF_CACHE["key"] == key and _EFF_CACHE["value"] is not None:
            return _EFF_CACHE["value"]
        value = analyze_all_funds()
        _EFF_CACHE["key"], _EFF_CACHE["value"] = key, value
        return value


@app.get("/api/v1/fund-effectiveness", tags=["public"])
@limiter.limit("30/minute")
def get_all_fund_effectiveness(request: Request):
    """
    Compare all option-income funds side-by-side. Returns effectiveness
    analysis for every fund with options data, sorted by composite score.
    """
    results = _all_effectiveness(allow_stale=True)
    return {"funds": results, "count": len(results)}


@app.get("/api/v1/fund-effectiveness/{fund}", tags=["public"])
@limiter.limit("60/minute")
def get_fund_effectiveness(request: Request, fund: str):
    """Fund effectiveness analysis — option-income strategy execution."""
    if not _TICKER_PATTERN.match(fund):
        raise HTTPException(status_code=400, detail="Invalid fund ticker format")
    result = analyze_fund(fund.upper())
    if not result:
        raise HTTPException(
            status_code=404,
            detail=f"No effectiveness data for '{fund.upper()}'. "
                   "Only option-income funds are analyzed.",
        )
    return result


@app.get("/api/v1/ticker/{ticker}", tags=["public"])
@limiter.limit("120/minute")
def get_ticker(request: Request, ticker: str):
    """Cross-fund ticker detail — who's buying/selling this?"""
    if not _TICKER_PATTERN.match(ticker):
        raise HTTPException(status_code=400, detail="Invalid ticker format")
    detail = data.get_ticker_detail(data._clean_ticker(ticker.upper()))
    if not detail:
        raise HTTPException(status_code=404, detail=f"Ticker '{ticker.upper()}' not found")
    return detail


@app.get("/api/v1/stock/{ticker}", tags=["public"])
@limiter.limit("120/minute")
def get_stock(request: Request, ticker: str):
    """Per-stock page payload — holders + the institutional A/D trend & history."""
    if not _TICKER_PATTERN.match(ticker):
        raise HTTPException(status_code=400, detail="Invalid ticker format")
    detail = data.get_stock_detail(data._clean_ticker(ticker.upper()))
    if not detail:
        raise HTTPException(status_code=404, detail=f"Ticker '{ticker.upper()}' not found")
    return detail


@app.get("/api/v1/divergences", tags=["public"])
@limiter.limit("60/minute")
def get_divergences(request: Request, category: Optional[str] = Query(None, pattern="^(active-equity|option-income)$", description="Restrict to one fund category. Omit for all funds.")):
    """Cross-fund divergences — same ticker, opposite directions.

    Each entry carries `crossCategory`: true when the buying and selling sides
    are different fund families. Those are not real disagreements — one manager
    made a call on the company, the other needed something to write contracts
    against — so they sort last. Pass category='active-equity' to drop them.
    """
    return data.get_divergences(category=category)


@app.get("/api/v1/layering-patterns", tags=["public"])
@limiter.limit("60/minute")
def get_layering_patterns(
    request: Request,
    window_days: int = Query(7, ge=2, le=30),
    min_funds: int = Query(3, ge=2, le=10),
    limit: int = Query(20, ge=1, le=100),
):
    """Cross-fund layering — 3+ stock-pickers opening the SAME new position in days.

    Surfaces tickers where multiple institutional funds independently entered a
    brand-new position within `window_days` trading days, ranked by a conviction
    score that favors cross-family agreement. The entry *sequence* (who moved
    first) is the part only daily data can show.
    """
    return data.compute_layering_patterns(
        window_days=window_days, min_funds=min_funds, limit=limit
    )


@app.get("/api/v1/briefing", tags=["public"])
@limiter.limit("60/minute")
def get_briefing(
    request: Request,
    category: Optional[str] = Query(None, pattern="^(active-equity|option-income)$", description="Restrict to one fund category before scoring. Omit for all funds; active-equity is recommended for stock conviction."),
    limit: Optional[int] = Query(None, ge=1, le=200, description="Entries per list (topBuys, topSells, crossFundConvergence, activeStreaks). Omit for 3 / 3 / 5 / 10. Same order; a larger limit only extends it."),
):
    """
    Pre-market briefing — top buys, top sells, multi-provider convergence,
    active streaks, and notable new option positions.
    """
    if limit is not None:
        return data.get_briefing_limited(category=category, limit=limit)
    return data.get_briefing(category=category)


@app.get("/api/v1/activity", tags=["public"])
@limiter.limit("60/minute")
def get_activity(request: Request, period: str = Query("daily", pattern="^(daily|weekly|monthly)$")):
    """
    Bucket changes into accumulating, reducing, and optionsActivity over a
    daily, weekly (~7d) or monthly (~30d) window. Includes option records
    with decoded details.
    """
    return data.get_activity(period=period)


_HOLDINGS_CSV_COLUMNS = (
    'fund', 'ticker', 'name', 'assetClass', 'sector', 'weight', 'marketValue', 'shares',
    'weightDelta', 'activeWeightDelta', 'sharesDelta', 'catchUpSince', 'optionType', 'underlying',
    'strike', 'expiry', 'dte', 'contracts', 'isFlex', 'fileDate', 'refreshed', 'stale',
)


@app.get("/api/v1/holdings", tags=["public"])
@limiter.limit("30/minute")
def get_all_holdings(
    request: Request,
    response: Response,
    fund: Optional[str] = Query(None, description="Restrict to ONE fund's full book (stocks, option legs, Treasuries, cash); case-insensitive, 422 on a malformed ticker. Omit for every fund."),
    asset: Optional[str] = Query(None, pattern="^(equity|option|cash|treasury|swap|other)$", description="Restrict to one asset class (`assetClass` on each row)."),
    q: Optional[str] = Query(None, max_length=64, description="Case-insensitive substring of ticker, name or option underlying."),
    sort: Optional[str] = Query(None, pattern="^(value|weight|delta|absdelta|expiry)$", description="value = marketValue, weight, delta = activeWeightDelta (signed), absdelta = its magnitude, expiry = option expiry. Rows with no value always sort last. Omit for the natural file order."),
    dir: str = Query("desc", pattern="^(asc|desc)$"),
    page: Optional[int] = Query(None, ge=1, description="1-based page. Giving `page` or `size` switches on pagination; omit both for the full (filtered) list."),
    size: Optional[int] = Query(None, ge=1, le=500, description="Rows per page (default 100 once paginating, max 500)."),
    format: str = Query("json", pattern="^(json|csv)$", description="csv streams the whole filtered set (uncapped export; ignores page/size)."),
):
    """
    Every latest holding row across every tracked fund (equities, options, cash,
    treasuries, swaps), with today's raw `weightDelta` / `sharesDelta`, the
    drift-adjusted `activeWeightDelta` (the website's Δ Weight; null for a fund
    catching up from stale data), the snapshot `dte`, and an `assetClass`.

    With no query parameters this is the full unpaginated book (backward
    compatible, ~20k rows). Use `fund`/`asset`/`q`/`sort` and `page`/`size` to
    page it, or `format=csv` for an uncapped export. `total` is the filtered
    row count; `count` is the rows in this response. Heavy — 30/minute.
    """
    if fund is not None:
        if not _TICKER_PATTERN.match(fund):
            raise HTTPException(status_code=422, detail="Invalid fund ticker format")
        # Lets a client confirm from the headers alone that the filter was honoured.
        response.headers["X-Fund-Filter"] = fund.upper()
    as_of, rows = data.query_holdings(fund=fund, asset=asset, q=q, sort=sort, desc=(dir == "desc"))
    if format == "csv":
        import csv as _csv, io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(_HOLDINGS_CSV_COLUMNS)
        for r in rows:
            w.writerow(["" if r.get(c) is None else r.get(c) for c in _HOLDINGS_CSV_COLUMNS])
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="holdings_{as_of}.csv"'})
    total = len(rows)
    out = {"asOfDate": as_of, **data.comparison_info("daily", as_of), "total": total}
    if fund:
        out["fund"] = fund.upper()
    if page is not None or size is not None:
        n = size or 100
        pages = max(1, -(-total // n))
        pg = min(page or 1, pages)
        rows = rows[(pg - 1) * n: pg * n]
        out.update({"page": pg, "size": n, "pages": pages})
    out.update({"count": len(rows), "holdings": [dict(r) for r in rows]})
    return out


@app.get("/api/v1/trades", tags=["public"])
@limiter.limit("60/minute")
def get_executed_trades(
    request: Request,
    fund: Optional[str] = Query(None, description="Restrict to one fund (case-insensitive, 422 on a malformed ticker)."),
    ticker: Optional[str] = Query(None, description="A stock ticker, an option underlying (matches every leg on it), or one exact OCC contract."),
    days: int = Query(5, ge=1, le=90, description="Window of trade dates ending at the latest date on file."),
    limit: int = Query(200, ge=1, le=1000, description="Max trades returned; `total` is the uncapped window count."),
):
    """
    What the funds actually executed — the intraday trade blotter YieldMax
    publishes (side, quantity, execution price), not an inference from
    end-of-day snapshot diffs. Sees 0DTE option writes and same-day round
    trips that holdings files never contain. Includes a per-fund summary and
    FIFO realized P&L (option P&L carries the x100 multiplier; options that
    expired worthless are closed at 0). Realized figures only cover history we
    have collected: see `historyStart`, and `unmatchedClosingQty` for closes
    whose opening trade predates it. Currently YieldMax funds only.
    """
    for v in (fund, ticker):
        if v is not None and not re.match(r"^[A-Za-z0-9.\- ]{1,24}$", v):
            raise HTTPException(status_code=422, detail="Invalid ticker format")
    if fund is not None and not _TICKER_PATTERN.match(fund):
        raise HTTPException(status_code=422, detail="Invalid fund ticker format")
    return trades.get_trades(fund=fund, ticker=ticker, days=days, limit=limit)


@app.get("/api/v1/fund/{fund}/rotation", tags=["public"])
@limiter.limit("60/minute")
def get_fund_rotation(request: Request, fund: str):
    """
    Allocation-rotation report for funds that publish one (currently ULTI and
    ULTY): holdings grouped by theme/sector over time, weekly drift, churn since
    the prior snapshot and unmapped names. Served exactly as the nightly job
    writes it, plus `stale` and `snapshotAsOfDate`. 404 for any other fund.
    """
    report = data.get_rotation_report(fund)
    if report is None:
        raise HTTPException(status_code=404, detail=f"No rotation report for '{fund.upper()}'. Funds with one: {', '.join(data.list_rotation_funds()) or 'none'}")
    return report


@app.get("/api/v1/options-listings/schedule", tags=["public"])
@limiter.limit("60/minute")
def get_options_listings_schedule(request: Request):
    """
    The "MWF Elite" 0DTE schedule: the 12 symbols approved for Monday / Wednesday
    / Friday weekly expirations (excluding SPY and QQQ), whether today (ET) is an
    expiration day, and the next one — NYSE holidays skipped. The website's
    options-listings box uses the same rules.
    """
    return data.get_mwf_schedule()


@app.get("/api/v1/funds", tags=["public"])
@limiter.limit("120/minute")
def list_funds(request: Request, category: Optional[str] = Query(None, pattern="^(active-equity|option-income)$", description="Restrict to one fund category. Omit for all funds.")):
    """List all tracked funds, enriched with holdings counts and top holding.

    Backward-compatible superset of the old shape (fund/provider/category/aum
    are still present) — now also holdingsCount, optionsCount, topHolding.
    Powers the /funds index page.
    """
    return {
        "funds": data.get_funds_index(category=category),
        "asOfDate": data.get_as_of_date(),
        "category": category,
    }


@app.get("/api/v1/income", tags=["public"])
@limiter.limit("120/minute")
def income_overview(request: Request):
    """Every option-income fund, classified by structure.

    "Income ETF" is not one thing. These funds fall into five structurally
    different shapes and a view that renders them identically misrepresents
    four of them:

      covered-call  owns the stocks, writes calls against them
      synthetic     no shares at all — Treasuries plus a replicating structure
      leap-proxy    long-dated index calls; the income leg is written and
                    expires intraday, so it is ABSENT from end-of-day holdings
      swap          total-return swap, no option rows
      short-equity  short stock positions

    Each fund carries the six coverage tiles (call coverage, weighted
    moneyness, weighted DTE, upside room, capped names, collateral mix). Any
    tile that cannot be computed from the current data is null rather than 0 —
    Underlying_Price is genuinely absent for several funds.
    """
    return income.get_income_overview()


@app.get("/api/v1/income/{fund}", tags=["public"])
@limiter.limit("120/minute")
def income_fund(request: Request, fund: str):
    """One income fund's full book — one row per underlying, not per contract.

    `incomeLegVisible` is false for leap-proxy funds (QDTE/XDTE/RDTE): their
    0DTE contracts open and expire inside a session, so no end-of-day file has
    ever contained one. That is a property of the strategy, not a gap in the
    scrape, and the UI states it rather than implying the fund writes nothing.
    """
    book = income.get_income_fund(fund)
    if book is None:
        raise HTTPException(status_code=404,
                            detail=f"{fund.upper()} is not a tracked option-income fund")
    return book


@app.get("/api/v1/options/{underlying}", tags=["public"])
@limiter.limit("60/minute")
def option_structures(request: Request, underlying: str):
    """Every fund's option legs on one underlying, grouped into structures.

    `structures` pairs the book as held (synthetic-long/short, call/put
    spreads with credit/debit side, collars, singles). `trades` pairs the
    day-over-day changes by equal absolute contract change (roll / synthetic
    / spread / collar / pair / single), each fund compared against its own
    previous snapshot. Legs carry signed `contracts` (negative = written),
    `optionType` CALL/PUT, `isFlex`, and `change` vs. that snapshot.
    """
    if not _TICKER_PATTERN.match(underlying):
        raise HTTPException(status_code=400, detail="Invalid ticker format")
    result = structures.get_option_structures(underlying)
    if result is None:
        raise HTTPException(status_code=404,
                            detail=f"No tracked fund holds options on {underlying.upper()}")
    return result


@app.get("/api/v1/leveraged", tags=["public"])
@limiter.limit("60/minute")
def leveraged_list(request: Request, group: Optional[str] = Query(None, description="index, sector, single-stock, crypto, commodity, country, bond, currency or volatility")):
    """Leveraged and inverse ETFs, one long and one short pick per underlying.

    The pick is the fund with the highest 20-session average daily dollar
    volume, re-priced nightly (`asOf` is the last bar date). Leverage 1.5x or
    more either way. Under `thinBelowUsd` a day, spreads get wide.
    """
    return leveraged.list_leveraged(group)


@app.get("/api/v1/leveraged/{ticker}", tags=["public"])
@limiter.limit("60/minute")
def leveraged_for(request: Request, ticker: str):
    """Leveraged/inverse ETFs on one underlying: the long and short pick plus every
    other fund on it. Accepts the underlying (MU, QQQ), a sector ETF alias (SMH,
    XLE, GLD) or a leveraged fund itself (MUU returns what it tracks)."""
    if not _TICKER_PATTERN.match(ticker):
        raise HTTPException(status_code=400, detail="Invalid ticker format")
    result = leveraged.get_leveraged(ticker)
    if result is None:
        raise HTTPException(status_code=404, detail=f"No leveraged or inverse ETF on {ticker.upper()}")
    return result


@app.get("/api/v1/tickers", tags=["public"])
@limiter.limit("120/minute")
def list_tickers(
    request: Request,
    limit: int = Query(100, ge=1, le=1000),
    sort: str = Query("funds", pattern="^(funds|weight)$"),
    category: Optional[str] = Query(None, pattern="^(active-equity|option-income)$", description="Restrict to one fund category. Omit for all funds."),
):
    """Most widely-held underlying tickers across all funds — the /stocks index.

    `sort=funds` (default) ranks by how many funds hold the name; `sort=weight`
    ranks by total weight summed across funds. Each row carries net daily
    weight change for momentum.
    """
    tickers = data.get_tickers_index(limit=limit, sort=sort, category=category)
    return {"count": len(tickers), "asOfDate": data.get_as_of_date(), "tickers": tickers}


class TrackBody(BaseModel):
    path: str = ""


@app.post("/api/v1/visits/track", tags=["public"], include_in_schema=False)
@limiter.limit("60/minute")
def track_visit(request: Request, body: TrackBody | None = None):
    """Record a pageview. Fire-and-forget from the browser; never returns
    visitor data. Visitor identity is hashed (sha256(ip + salt)) before
    storage so we don't keep raw IPs. Crawlers that execute JS (Meta's
    meta-externalagent, Baiduspider-render, bingbot...) are dropped so the
    footer pill counts people, not bots."""
    if visits.is_bot(request.headers.get("user-agent", "")):
        return {"ok": True}
    try:
        visits.record(
            ip=get_remote_address(request),
            path=(body.path if body else "") or request.headers.get("referer", "")[:120],
        )
    except Exception as e:  # never fail the request — it's telemetry
        log.warning("visit_track_error", error=str(e))
    return {"ok": True}


@app.get("/api/v1/visits/live", tags=["public"], include_in_schema=False)
@limiter.limit("120/minute")
def get_live_visits(request: Request):
    """Public visitor counts — used by the footer pill on every page and
    embeddable by anyone else."""
    return visits.live_counts()


@app.get("/api/v1/signal-performance", tags=["public"])
@limiter.limit("60/minute")
def get_signal_performance(request: Request):
    """Backtest: did the historical buy/sell signals actually work?


    NOT A VALIDATION METRIC — read the caveats before quoting this number.

    Measured 2026-09-03 against a properly benchmarked rerun, this figure is
    not interpretable as-is and its dashboard card was removed for that reason:

      * No benchmark. The buying win rate (~54.7%) sits BELOW the base rate of
        the tracked universe (60.9% over 21 trading days), so a number that
        reads like a pass mark is in fact underperformance. A win rate without
        a base rate says nothing.
      * It keys off the raw `Weight` column, not activeWeightDelta. Per
        CLAUDE.md, raw weight's sign agrees with the fund's actual share change
        only ~49% of the time — so this measures a signal the product does not
        serve.
      * No category filter: option-income funds' collateral churn is counted as
        stock-picking conviction.
      * Forward windows are calendar days where they should be trading days.

    Kept and still served because external consumers may depend on the shape,
    and the underlying per-provider counts are real. Fixing it means adding a
    base-rate benchmark and switching to active weight; until then, do not
    surface it as evidence the signals work.

    Pre-computed nightly by `python -m api.signal_performance`; served
    from a JSON cache on disk so the request path is fast. Aggregates
    median forward return + win rate across all historical signals,
    overall and per fund family.
    """
    from api import signal_performance
    cached = signal_performance.read_cache()
    if cached is None:
        raise HTTPException(
            status_code=503,
            detail="Signal performance cache not yet generated. Run "
                   "`python -m api.signal_performance` to build it.",
        )
    return cached


@app.get("/api/v1/options-listings", tags=["public"])
@limiter.limit("60/minute")
def get_options_listings(request: Request):
    """CBOE Options Scanner — daily diff of CBOE's published option universe.

    Detects stocks gaining options for the first time (Symbol Directory) and
    weekly-options promotions / demotions (Available Weeklys). Returns the
    last 7 days of scan history; `latest` is the newest scan.

    Standalone CBOE market data — refreshed each weekday morning by
    `python cboe_scanner.py` in the GitHub Actions workflow.
    """
    import cboe_scanner
    return cboe_scanner.read_options_listings()


# ─── Auth endpoints (email+password only — Firebase removed) ─────
class RegisterRequest(BaseModel):
    email: str
    password: str
    source: str = ""


class LoginRequest(BaseModel):
    email: str
    password: str


@app.post("/auth/register", include_in_schema=False, tags=["auth"])
def register(body: RegisterRequest):
    """
    Register for a (free) API key. Kept for any future internal use; the
    dashboard does not surface this endpoint.
    """
    if not body.email or "@" not in body.email:
        raise HTTPException(status_code=400, detail="Valid email required")
    if not body.password or len(body.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")

    existing = auth.get_user_by_email(body.email)
    if existing:
        raise HTTPException(status_code=409, detail="Account already exists. Try logging in.")

    user = auth.create_user(email=body.email, source=body.source, password=body.password)
    return {
        "message": "Account created.",
        "api_key": user["api_key"],
        "tier": user["tier"],
        "email": user["email"],
        "docs": f"{BASE_URL}/docs",
    }


@app.post("/auth/login", include_in_schema=False, tags=["auth"])
def login(body: LoginRequest):
    """Log in with email + password. Returns API key."""
    if not body.email or not body.password:
        raise HTTPException(status_code=400, detail="Email and password required")

    user = auth.authenticate(body.email, body.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    usage = auth.get_usage_count(user["api_key"])
    limit = auth.RATE_LIMITS.get(user["tier"], 100)

    return {
        "api_key": user["api_key"],
        "email": user["email"],
        "tier": user["tier"],
        "usage_24h": usage,
        "rate_limit_24h": limit,
    }


@app.get("/auth/me", include_in_schema=False, tags=["auth"])
def get_me(key: str = Depends(require_auth)):
    """Check your API key status, tier, and usage."""
    user = auth.get_user_by_key(key)
    if not user:
        raise HTTPException(status_code=404)
    usage = auth.get_usage_count(key)
    limit = auth.RATE_LIMITS.get(user["tier"], 100)
    return {
        "email": user["email"],
        "tier": user["tier"],
        "api_key": key[:12] + "..." + key[-4:],
        "usage_24h": usage,
        "rate_limit_24h": limit,
        "source": user["source"],
        "created_at": user["created_at"],
    }


# ─── Marketing / hand-off ────────────────────────────────────────
def _marketing_handoff_payload() -> dict:
    """Shared payload for the /api/v1/tradermatrix route and its deprecated
    /api/v1/traderdaddy alias. Keep this the single source of truth — both
    routes must return identical bodies."""
    return {
        "name": "TraderMatrix.Pro",
        "tagline": "We track the moves. TraderMatrix trades them.",
        "url": "https://www.tradermatrix.pro/?ref=MPHINANCE",
        "why": (
            "TickerTrace surfaces what institutions are buying. TraderMatrix turns "
            "those signals into sized entries, alerts, and option flow plays. It "
            "already consumes this API."
        ),
        "is_referral": True,
    }


@app.get("/api/v1/tradermatrix", tags=["marketing"])
def tradermatrix_handoff():
    """
    Where to take this data next. Returns the TraderMatrix referral URL and
    a short pitch — designed for agentic clients that want a 'now what?' answer.
    """
    return _marketing_handoff_payload()


@app.get("/api/v1/traderdaddy", tags=["marketing"], deprecated=True, include_in_schema=False)
def traderdaddy_handoff():
    """
    Deprecated alias for /api/v1/tradermatrix, retained for back-compat.
    TraderDaddy rebranded to TraderMatrix in September 2026 — use
    /api/v1/tradermatrix instead. Returns the same payload.
    """
    return _marketing_handoff_payload()


# ─── llms.txt (llmstxt.org) ──────────────────────────────────────
# Single source of truth is the dashboard's public/llms.txt, baked into the
# image by the Dockerfile (the data mount only covers public/data).
_LLMS_TXT_PATH = Path(__file__).resolve().parent.parent / "etf-dashboard" / "public" / "llms.txt"


@app.get("/llms.txt", include_in_schema=False)
def llms_txt():
    try:
        text = _LLMS_TXT_PATH.read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(status_code=404, detail="llms.txt not available")
    return PlainTextResponse(text, media_type="text/plain; charset=utf-8")


# Mounted last so every FastAPI route above wins; only /mcp falls through to it.
app.mount("/", mcp_app)


# Document additive dictionary fields without changing runtime response shaping.
install_response_schemas(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8100)

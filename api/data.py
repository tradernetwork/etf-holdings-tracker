"""
TickerTrace data layer — shared by FastAPI and FastMCP servers.

Reads CSV history files and computes signals, changes, sector flow,
divergences, streaks, briefings, and activity buckets. This is the
authoritative source of truth; `etf-dashboard/lib/holdings.ts` is deprecated
(review #10).
"""

import copy
import csv
import functools
import hashlib
import math
import os
import pickle
import tempfile
import re
import threading
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from typing import Any

DATA_DIR = os.path.join(os.path.dirname(__file__), '..', 'etf-dashboard', 'public', 'data')
HISTORY_DIR = os.path.join(DATA_DIR, 'history')

# IBIT/IVV/IWM: passive ETFs removed from scraping.
# MSII/COII/HOII/PLTI: REX Growth & Income funds liquidated 2026-06-16 (trading
# halted 2026-06-09). Filtered so their residual CSV history doesn't surface as
# stale/unlabeled rows. The history files are left on disk — reversible.
EXCLUDED_FUNDS = {'IBIT', 'IVV', 'IWM', 'MSII', 'COII', 'HOII', 'PLTI'}
JUNK_TICKERS = {'CASH', 'OTHER', 'USD', 'CASH&OTHER', '', 'DUMMY', 'TBD', 'B', 'WEEK', 'TBILL'}

# NYSE market holidays (YYYY-MM-DD in ET). Mirrors NYSE_HOLIDAYS in
# etf-dashboard/lib/marketHours.ts — keep the two in sync. Update annually.
# Streaks and week/month lookbacks count *trading days*, so non-market-day
# snapshot files (stray weekend scrapes, holiday runs) must be filtered out at
# read time — otherwise a "5-day streak" silently includes a Saturday, and a
# weekend bad-scrape pollutes the day-over-day delta.
_NYSE_HOLIDAYS = frozenset({
    # 2026
    '2026-01-01', '2026-01-19', '2026-02-16', '2026-04-03', '2026-05-25',
    '2026-06-19', '2026-07-03', '2026-09-07', '2026-11-26', '2026-12-25',
    # 2027
    '2027-01-01', '2027-01-18', '2027-02-15', '2027-03-26', '2027-05-31',
    '2027-06-18', '2027-07-05', '2027-09-06', '2027-11-25', '2027-12-24',
})


def _is_trading_day(iso: str) -> bool:
    """True if `iso` ('YYYY-MM-DD') is a weekday and not an NYSE holiday."""
    d = _parse_iso(iso)
    if d is None:
        return True  # unparseable — don't silently drop, let downstream handle
    return d.weekday() < 5 and iso not in _NYSE_HOLIDAYS

# Common money-market fund tickers. A bare '.endswith("XX")' matched real
# equities (IDXX = IDEXX Labs, SPXX), so this stayed an allowlist — but the
# allowlist silently missed AGPXX and FIGXX, and AGPXX became the #1 buying
# signal on the dashboard while FIGXX drove a top divergence.
#
# Mutual-fund tickers are always 5 characters; money-market ones end in XX.
# Across every snapshot on disk, every 5-char XX ticker is a money-market fund
# (FGXXX, AGPXX, FIGXX) and every shorter one is a real security (IDXX, SPXX).
# So the shape rule below is safe, and the allowlist stays for anything that
# doesn't fit the 5-char convention.
_MONEY_MARKET_FUNDS = frozenset({
    'FGXXX', 'SPAXX', 'TTTXX', 'FZFXX', 'FDRXX', 'SPRXX', 'FNSXX',
    'VMFXX', 'VMRXX', 'VUSXX', 'SWVXX', 'SNAXX', 'SNVXX', 'SNOXX',
    'AGPXX', 'FIGXX',
})


def _is_money_market(t: str) -> bool:
    """True for money-market fund tickers. See _MONEY_MARKET_FUNDS."""
    return t in _MONEY_MARKET_FUNDS or (len(t) == 5 and t.endswith('XX'))

# Valid ticker shape: starts with a letter, 1-10 chars, alphanumeric + dot/dash.
# Anything that fails this is almost certainly a CUSIP / ISIN / placeholder.
_VALID_TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.\-]{0,9}$')


def _is_junk_ticker(ticker: str) -> bool:
    """
    True if the ticker should be hidden — cash placeholders, money-market funds,
    raw CUSIPs, Total-Return-Swap entries.

    Review #13: positive-allowlist on ticker shape instead of a tower of
    heuristics that also caught valid international tickers.
    """
    if not ticker:
        return True
    t = ticker.strip().upper()
    if t in JUNK_TICKERS or _is_money_market(t):
        return True
    if ' TRS ' in t:  # "88160R101 TRS 031926 NM"
        return True
    # Anything not matching the real-ticker shape is almost certainly an identifier.
    if not _VALID_TICKER_RE.match(t):
        return True
    return False


# Bloomberg exchange suffixes (ARK funds use these: "RKLB UQ", "NU UN", etc.)
_BLOOMBERG_SUFFIX_RE = re.compile(r'\s+(?:UQ|UN|UW|UP|UA|FP|LN|GY|SJ|AU|CT|CN|JP|HK|SW|SS|IT|SM|NA|BB|PL|DC|NO|AV|ID|MK|TB|PM|IJ)$')

# Same company, two lines in the data. Providers disagree on how to ticker a
# Korean stock: Avantis AVEM ships Samsung as the London GDR "SMSN", Capital
# Group / Roundhill ship the KRX code "A005930", First Trust ships "005930.KS".
# Left alone, one stock's buying and selling is split across entries (SMSN on
# the Today screen, A005930 on Institutional trend).
#
# Folded into the A-prefixed KRX code because that is the convention the data
# already uses for every other Korean name (A000660, A009150 ...; see
# _prepare_roundhill_active_book in scrape_avantis.py), it is the line the
# majority of funds carry, and it passes the ticker-shape filter that hides
# digit-leading codes like "005930.KS". Only pairs where BOTH lines exist in the
# history files and the names clearly match are listed; never infer one. Not
# aliased on purpose: A005935 (Samsung PREFERRED, a different security), the
# ADRs of Korean banks (KB), and 2330 (TSMC's local line collides with an
# unrelated Saudi 2330 in AVEM).
#
# Applied once at read time (_read_csv_uncached), so every endpoint, diff and
# aggregate sees one ticker. Where a single fund holds both lines (CGGR/CGXU
# hold SK Hynix as both the ADR and the KRX line) the rows are merged there.
_TICKER_ALIASES: dict[str, str] = {
    'SMSN': 'A005930',        # Samsung Electronics GDR (AVEM)
    '005930.KS': 'A005930',   # Samsung Electronics (WCME)
    'SKHY': 'A000660',        # SK Hynix ADR (CGGR, CGXU)
    '000660.KS': 'A000660',   # SK Hynix (WCME)
    '105560.KS': 'A105560',   # KB Financial Group, KRX line (WCME, WCMI)
    '021240.KS': 'A021240',   # Coway (WCME)
}

# Provider names are truncated or noisy ("SAMSUNG ELECTR GDR REG S GDR",
# "SK HYNIX INC COMMON STOCK KRW5000.0"). One clean full name per aliased company.
_ALIAS_DISPLAY_NAMES: dict[str, str] = {
    'A005930': 'Samsung Electronics Co Ltd',
    'A000660': 'SK Hynix Inc',
    'A105560': 'KB Financial Group Inc',
    'A021240': 'Coway Co Ltd',
}


def _clean_ticker(ticker: str) -> str:
    """Strip Bloomberg exchange suffixes and whitespace from ticker strings,
    then fold known same-company aliases (see _TICKER_ALIASES)."""
    t = _BLOOMBERG_SUFFIX_RE.sub('', ticker.strip())
    return _TICKER_ALIASES.get(t, t)


# ─── Sector canonicalization ─────────────────────────────────────────────────
# Providers disagree on sector spelling: Avantis ships GICS sectors in UPPER
# CASE ("MATERIALS"), First Trust in Title Case ("Materials"), so the same
# sector split into two facets/rows everywhere. Canonicalize read-side (history
# CSVs are never rewritten) to GICS-style Title Case. Lookup is case- and
# whitespace-insensitive. Industry-level labels some funds put in the Sector
# column (CRPT, EMLP) map to their GICS parent sector; unknown labels keep their
# text (whitespace-collapsed) so nothing is silently dropped.
_GICS_SECTORS = (
    'Communication Services', 'Consumer Discretionary', 'Consumer Staples',
    'Energy', 'Financials', 'Health Care', 'Industrials',
    'Information Technology', 'Materials', 'Real Estate', 'Utilities',
)
_SECTOR_ALIASES: dict[str, str] = {
    **{g.casefold(): g for g in _GICS_SECTORS},
    'miscellaneous': 'Other',
    # CRPT industry labels
    'software': 'Information Technology',
    'capital markets': 'Financials',
    'hotels, restaurants & leisure': 'Consumer Discretionary',
    'health care equipment & supplies': 'Health Care',
    # EMLP midstream sub-industries
    'crude oil transmission': 'Energy',
    'natural gas transmission': 'Energy',
    'nat. gas gathering & processing': 'Energy',
    'petroleum product transmission': 'Energy',
    'propane': 'Energy',
    'electric power & transmission': 'Utilities',
}


def canonical_sector(raw: str | None) -> str:
    """Map a provider sector string to its canonical spelling ('' stays '')."""
    s = ' '.join((raw or '').split())
    if not s:
        return ''
    return _SECTOR_ALIASES.get(s.casefold(), s)


# ─── Static sector fallback ──────────────────────────────────────────────────
# Most fund providers (ARK, Corgi, Roundhill, YieldMax, REX, Amplify thematic)
# don't include GICS sector in their holdings files — only Avantis does.  That
# means ~70% of holdings arrive with an empty Sector field, making the sector
# flow analysis largely blind to trades in tech, comm services, and financials.
#
# This table maps the ~100 most commonly held tickers to their GICS sector.  It
# is applied at read time (in _build_map and _blend_institutional) as a fallback
# when the CSV field is empty — it never overwrites a provider-supplied value.
_SECTOR_FALLBACK: dict[str, str] = {
    # Information Technology
    'AAPL': 'INFORMATION TECHNOLOGY',
    'MSFT': 'INFORMATION TECHNOLOGY',
    'NVDA': 'INFORMATION TECHNOLOGY',
    'AMD': 'INFORMATION TECHNOLOGY',
    'AVGO': 'INFORMATION TECHNOLOGY',
    'TSM': 'INFORMATION TECHNOLOGY',
    'INTC': 'INFORMATION TECHNOLOGY',
    'MU': 'INFORMATION TECHNOLOGY',
    'AMAT': 'INFORMATION TECHNOLOGY',
    'LRCX': 'INFORMATION TECHNOLOGY',
    'KLAC': 'INFORMATION TECHNOLOGY',
    'TXN': 'INFORMATION TECHNOLOGY',
    'QCOM': 'INFORMATION TECHNOLOGY',
    'MRVL': 'INFORMATION TECHNOLOGY',
    'PANW': 'INFORMATION TECHNOLOGY',
    'CRWD': 'INFORMATION TECHNOLOGY',
    'FTNT': 'INFORMATION TECHNOLOGY',
    'NET': 'INFORMATION TECHNOLOGY',
    'DDOG': 'INFORMATION TECHNOLOGY',
    'SNPS': 'INFORMATION TECHNOLOGY',
    'CDNS': 'INFORMATION TECHNOLOGY',
    'PLTR': 'INFORMATION TECHNOLOGY',
    'IBM': 'INFORMATION TECHNOLOGY',
    'WDC': 'INFORMATION TECHNOLOGY',
    'SNDK': 'INFORMATION TECHNOLOGY',
    'COHR': 'INFORMATION TECHNOLOGY',
    'CIEN': 'INFORMATION TECHNOLOGY',
    'LITE': 'INFORMATION TECHNOLOGY',
    'CRDO': 'INFORMATION TECHNOLOGY',
    'VRNS': 'INFORMATION TECHNOLOGY',
    'TER': 'INFORMATION TECHNOLOGY',
    'JKHY': 'INFORMATION TECHNOLOGY',
    'CRWV': 'INFORMATION TECHNOLOGY',
    'ORCL': 'INFORMATION TECHNOLOGY',
    'CRM': 'INFORMATION TECHNOLOGY',
    'NOW': 'INFORMATION TECHNOLOGY',
    'ADBE': 'INFORMATION TECHNOLOGY',
    'INTU': 'INFORMATION TECHNOLOGY',
    'ANET': 'INFORMATION TECHNOLOGY',
    'MCHP': 'INFORMATION TECHNOLOGY',
    'STX': 'INFORMATION TECHNOLOGY',
    'DELL': 'INFORMATION TECHNOLOGY',
    'HPQ': 'INFORMATION TECHNOLOGY',
    'ACN': 'INFORMATION TECHNOLOGY',
    'ON': 'INFORMATION TECHNOLOGY',
    'KEYS': 'INFORMATION TECHNOLOGY',
    'ZBRA': 'INFORMATION TECHNOLOGY',
    # Communication Services
    'GOOGL': 'COMMUNICATION SERVICES',
    'GOOG': 'COMMUNICATION SERVICES',
    'META': 'COMMUNICATION SERVICES',
    'NFLX': 'COMMUNICATION SERVICES',
    'SPOT': 'COMMUNICATION SERVICES',
    'RBLX': 'COMMUNICATION SERVICES',
    'DIS': 'COMMUNICATION SERVICES',
    'T': 'COMMUNICATION SERVICES',
    'VZ': 'COMMUNICATION SERVICES',
    'TMUS': 'COMMUNICATION SERVICES',
    'SNAP': 'COMMUNICATION SERVICES',
    'PINS': 'COMMUNICATION SERVICES',
    'RDDT': 'COMMUNICATION SERVICES',
    # Consumer Discretionary
    'AMZN': 'CONSUMER DISCRETIONARY',
    'TSLA': 'CONSUMER DISCRETIONARY',
    'NKE': 'CONSUMER DISCRETIONARY',
    'ETSY': 'CONSUMER DISCRETIONARY',
    'DASH': 'CONSUMER DISCRETIONARY',
    'ABNB': 'CONSUMER DISCRETIONARY',
    'LYFT': 'CONSUMER DISCRETIONARY',
    'EXPE': 'CONSUMER DISCRETIONARY',
    'MELI': 'CONSUMER DISCRETIONARY',
    'SE': 'CONSUMER DISCRETIONARY',
    'SHOP': 'CONSUMER DISCRETIONARY',
    'BKNG': 'CONSUMER DISCRETIONARY',
    'HD': 'CONSUMER DISCRETIONARY',
    'LOW': 'CONSUMER DISCRETIONARY',
    'TGT': 'CONSUMER DISCRETIONARY',
    'MCD': 'CONSUMER DISCRETIONARY',
    'CMG': 'CONSUMER DISCRETIONARY',
    'SBUX': 'CONSUMER DISCRETIONARY',
    'TJX': 'CONSUMER DISCRETIONARY',
    # Consumer Staples
    'WMT': 'CONSUMER STAPLES',
    'COST': 'CONSUMER STAPLES',
    'PG': 'CONSUMER STAPLES',
    'KO': 'CONSUMER STAPLES',
    'PEP': 'CONSUMER STAPLES',
    'MDLZ': 'CONSUMER STAPLES',
    # Financials
    'V': 'FINANCIALS',
    'MA': 'FINANCIALS',
    'COIN': 'FINANCIALS',
    'XYZ': 'FINANCIALS',    # Block Inc
    'ICE': 'FINANCIALS',
    'AXP': 'FINANCIALS',
    'PYPL': 'FINANCIALS',
    'NU': 'FINANCIALS',
    'BR': 'FINANCIALS',
    'GLBE': 'FINANCIALS',
    'CRCL': 'FINANCIALS',   # Circle Internet Group
    'ETOR': 'FINANCIALS',   # eToro
    'HOOD': 'FINANCIALS',
    'TOST': 'FINANCIALS',
    'GS': 'FINANCIALS',
    'MS': 'FINANCIALS',
    'JPM': 'FINANCIALS',
    'BAC': 'FINANCIALS',
    'SCHW': 'FINANCIALS',
    'BLK': 'FINANCIALS',
    # Industrials
    'UBER': 'INDUSTRIALS',
    'RKLB': 'INDUSTRIALS',
    'CAT': 'INDUSTRIALS',
    'RTX': 'INDUSTRIALS',
    'LMT': 'INDUSTRIALS',
    'FDX': 'INDUSTRIALS',
    'BWXT': 'INDUSTRIALS',
    'ESLT': 'INDUSTRIALS',
    'TDY': 'INDUSTRIALS',
    'UPS': 'INDUSTRIALS',
    'GE': 'INDUSTRIALS',
    'BA': 'INDUSTRIALS',
    'NOC': 'INDUSTRIALS',
    'GD': 'INDUSTRIALS',
    'SPCX': 'INDUSTRIALS',  # Space Exploration Technologies
    # Health Care
    'LLY': 'HEALTH CARE',
    'VCYT': 'HEALTH CARE',
    'TXG': 'HEALTH CARE',
    'MRNA': 'HEALTH CARE',
    'ABBV': 'HEALTH CARE',
    'PFE': 'HEALTH CARE',
    'JNJ': 'HEALTH CARE',
    'UNH': 'HEALTH CARE',
    'AMGN': 'HEALTH CARE',
    'GILD': 'HEALTH CARE',
    'VRTX': 'HEALTH CARE',
    'ISRG': 'HEALTH CARE',
    'REGN': 'HEALTH CARE',
    'BIIB': 'HEALTH CARE',
    # Energy
    'XOM': 'ENERGY',
    'CVX': 'ENERGY',
    'COP': 'ENERGY',
    'OXY': 'ENERGY',
    # Materials
    'STLD': 'MATERIALS',
    'NUE': 'MATERIALS',
    # Real Estate
    'AMT': 'REAL ESTATE',
    'CCI': 'REAL ESTATE',
    'EQIX': 'REAL ESTATE',
}
_SECTOR_FALLBACK = {t: canonical_sector(v) for t, v in _SECTOR_FALLBACK.items()}


# ─── Significance thresholds (review #10 — porting from holdings.ts) ──────────
# Broad-index funds (AVUV/AVLV with 700+ holdings) need a smaller threshold to
# pick up real moves. Concentrated funds (ARK with 30-70 holdings) move bigger.
# Broad funds hold hundreds of names, so each position is a smaller slice of
# NAV and a 2bp move is genuinely significant. AVMV was missing here despite
# holding 286 positions — more than AVLV's 272 — so it was being judged on the
# concentrated threshold while its sibling got the broad one.
_BROAD_FUNDS = {'AVUV', 'AVLV', 'AVMV', 'AVEM', 'AVDV', 'AVDE', 'AVUS', 'AVSC', 'AVES', 'AVIV'}
_SIGNIFICANCE_BROAD = 0.01           # 1 bp
_SIGNIFICANCE_CONCENTRATED = 0.02    # 2 bps


def _significance_threshold(fund: str) -> float:
    """Minimum weightDelta magnitude (percentage points) that counts as a signal."""
    return _SIGNIFICANCE_BROAD if fund in _BROAD_FUNDS else _SIGNIFICANCE_CONCENTRATED

FUND_PROVIDERS = {
    'AVUV': 'Avantis', 'AVLV': 'Avantis', 'AVMV': 'Avantis',
    'AVEM': 'Avantis', 'AVDV': 'Avantis', 'AVDE': 'Avantis', 'AVUS': 'Avantis', 'AVSC': 'Avantis', 'AVES': 'Avantis', 'AVIV': 'Avantis',
    'ARKK': 'ARK Invest', 'ARKQ': 'ARK Invest', 'ARKW': 'ARK Invest',
    'ARKG': 'ARK Invest', 'ARKF': 'ARK Invest', 'ARKX': 'ARK Invest',
    'KYLD': 'Kurv', 'KQQQ': 'Kurv', 'TSLP': 'Kurv',
    'ULTY': 'YieldMax',
    'SLTY': 'YieldMax',
    'ULTI': 'REX Shares',
    'BLOX': 'Tidal / NicholasX',
    'EGGQ': 'Tidal / NestYield',
    'EGGY': 'Tidal / NestYield',
    'EGGS': 'Tidal / NestYield',
    # Weekly pay suite
    'MSTW': 'Roundhill', 'NVDW': 'Roundhill', 'COIW': 'Roundhill',
    'TSLW': 'Roundhill', 'HOOW': 'Roundhill', 'PLTW': 'Roundhill',
    'QDTE': 'Roundhill', 'XDTE': 'Roundhill', 'RDTE': 'Roundhill', 'YBTC': 'Roundhill',
    # Roundhill actively managed equity (DRAM memory chips, CHAT generative AI) —
    # provider is income-heavy, so these two need _ACTIVE_EQUITY_FUNDS below.
    'DRAM': 'Roundhill', 'CHAT': 'Roundhill',
    'MSTY': 'YieldMax', 'NVDY': 'YieldMax', 'CONY': 'YieldMax',
    'CHPY': 'YieldMax', 'YMAX': 'YieldMax', 'AMDY': 'YieldMax', 'AMZY': 'YieldMax', 'GOOY': 'YieldMax', 'GDXY': 'YieldMax',
    'TSLY': 'YieldMax', 'HOOY': 'YieldMax', 'PLTY': 'YieldMax',
    'AIYY': 'YieldMax', 'BABO': 'YieldMax', 'BIGY': 'YieldMax', 'CRSH': 'YieldMax', 'CVNY': 'YieldMax', 'DIPS': 'YieldMax',
    'FBY': 'YieldMax', 'FIAT': 'YieldMax', 'GPTY': 'YieldMax', 'LFGY': 'YieldMax', 'MARO': 'YieldMax',
    'MRNY': 'YieldMax', 'MSFO': 'YieldMax', 'NFLY': 'YieldMax', 'OARK': 'YieldMax', 'PYPY': 'YieldMax', 'RDTY': 'YieldMax',
    'SDTY': 'YieldMax', 'SMCY': 'YieldMax', 'SNOY': 'YieldMax', 'SOXY': 'YieldMax', 'TSMY': 'YieldMax',
    'WNTR': 'YieldMax', 'XOMO': 'YieldMax', 'YQQQ': 'YieldMax',
    'NVII': 'REX Shares', 'TSII': 'REX Shares',
    'YMAG': 'YieldMax',
    'MSST': 'YieldMax',
    'NVIT': 'YieldMax',
    'AMDW': 'Roundhill', 'TOPW': 'Roundhill', 'XPAY': 'Roundhill', 'WEEK': 'Roundhill',
    'FEPI': 'REX Shares', 'AIPI': 'REX Shares', 'CEPI': 'REX Shares',
    # Neos Funds — covered-call / put-write income ETFs
    'SPYI': 'Neos', 'QQQI': 'Neos', 'IWMI': 'Neos', 'BTCI': 'Neos', 'CSHI': 'Neos', 'IAUI': 'Neos',
    # Global X — index covered-call / risk-managed income ETFs
    'QYLD': 'Global X', 'XYLD': 'Global X', 'RYLD': 'Global X', 'QRMI': 'Global X', 'XRMI': 'Global X', 'QYLG': 'Global X', 'XYLG': 'Global X', 'DJIA': 'Global X',
    # Corgi Funds — thematic + founder-led (launched May 2026)
    'EUV': 'Corgi Funds', 'CMAG': 'Corgi Funds', 'CQTM': 'Corgi Funds',
    'XA': 'Corgi Funds', 'EYES': 'Corgi Funds', 'KYC': 'Corgi Funds',
    'GNMX': 'Corgi Funds', 'AV': 'Corgi Funds', 'DOCK': 'Corgi Funds',
    'WATS': 'Corgi Funds', 'GLAM': 'Corgi Funds', 'NYNY': 'Corgi Funds',
    'STYL': 'Corgi Funds', 'WNDR': 'Corgi Funds', 'FDRS': 'Corgi Funds',
    'FDRX': 'Corgi Funds',
    # Sprott — actively managed precious metals miners
    'GBUG': 'Sprott',
    # VanEck WARP (space economy, index-tracking) and Tuttle Capital FOTO (photonics, active,
    # swap-heavy) — both added 2026-11-04 for TraderMatrix #1408
    'WARP': 'VanEck', 'FOTO': 'Tuttle Capital',
    # State Street active ETFs. HECO (collars) and SPIN (written SPX calls) are in _OPTION_INCOME_FUNDS.
    'DECO': 'State Street', 'TEKX': 'State Street', 'HECO': 'State Street', 'SPIN': 'State Street',
    # Amplify ETFs — thematic + dividend/income (Firestore feed)
    'BLOK': 'Amplify', 'AIEQ': 'Amplify', 'ETHO': 'Amplify', 'IBUY': 'Amplify',
    'HACK': 'Amplify', 'SILJ': 'Amplify', 'BATT': 'Amplify', 'IPAY': 'Amplify',
    'ITEQ': 'Amplify', 'COWS': 'Amplify', 'DRVR': 'Amplify', 'AWAY': 'Amplify',
    'CNBS': 'Amplify', 'GAMR': 'Amplify', 'DIVO': 'Amplify', 'QDVO': 'Amplify',
    'IDVO': 'Amplify', 'YYY': 'Amplify',
    # Capital Group — actively managed, multi-manager active-equity ETFs
    'CGDV': 'Capital Group', 'CGGR': 'Capital Group', 'CGGO': 'Capital Group',
    'CGUS': 'Capital Group', 'CGXU': 'Capital Group',
    # First Trust — actively managed equity (long/short, market-neutral-adjacent, multi-manager, sub-advised international)
    'FTLS': 'First Trust', 'WCME': 'First Trust', 'WCMG': 'First Trust',
    'WCMI': 'First Trust', 'CRPT': 'First Trust', 'MMSC': 'First Trust',
    'EMLP': 'First Trust',
}

FUND_AUM = {
    'ARKK': 6.8, 'ARKW': 1.8, 'ARKQ': 1.1, 'ARKG': 1.5, 'ARKF': 0.9, 'ARKX': 0.3,
    'AVUV': 12.5, 'AVLV': 3.2, 'AVMV': 0.8,
    # Added 2026-09-03. Third-party estimates — this whole table is known
    # stale (measured up to 14x understated vs summed holdings on 2026-09-03)
    # and feeds convictionScore directly. See docs/REDESIGN-PLAN.md.
    'AVEM': 22.0, 'AVDV': 18.5, 'AVDE': 15.5, 'AVUS': 12.0, 'AVSC': 2.4, 'AVES': 1.3, 'AVIV': 0.7,
    'CHPY': 1.15, 'YMAX': 0.38, 'AMDY': 0.38, 'AMZY': 0.23, 'GOOY': 0.23, 'GDXY': 0.32,
    'KYLD': 0.15, 'KQQQ': 0.1,
    'ULTY': 0.5, 'SLTY': 0.02, 'ULTI': 0.05, 'BLOX': 0.02,
    'EGGQ': 0.06, 'EGGY': 0.02, 'EGGS': 0.02,
    # Weekly pay suite
    'MSTW': 0.05, 'NVDW': 0.04, 'COIW': 0.03, 'TSLW': 0.04, 'HOOW': 0.02, 'PLTW': 0.03,
    'QDTE': 0.3, 'XDTE': 0.2, 'RDTE': 0.1, 'YBTC': 0.1,
    'MSTY': 1.1, 'NVDY': 1.3, 'CONY': 0.4, 'TSLY': 0.9, 'HOOY': 0.05, 'PLTY': 0.05,
    'NVII': 0.04, 'TSII': 0.03,
    # Corgi Funds (launched May 2026, AUM placeholder $50M each)
    'EUV': 0.05, 'CMAG': 0.05, 'CQTM': 0.05, 'XA': 0.05, 'EYES': 0.05,
    'KYC': 0.05, 'GNMX': 0.05, 'AV': 0.05, 'DOCK': 0.05, 'WATS': 0.05,
    'GLAM': 0.05, 'NYNY': 0.05, 'STYL': 0.05, 'WNDR': 0.05, 'FDRS': 0.05,
    'FDRX': 0.05,
    # Sprott
    'GBUG': 0.16,
    # VanEck / Tuttle Capital (approximate, non-authoritative)
    'WARP': 0.04, 'FOTO': 0.09,
    # State Street active ETFs (summed from the 2026-12-24 files)
    'DECO': 0.015, 'TEKX': 0.012, 'HECO': 0.048, 'SPIN': 0.045,
    # Amplify ETFs (approximate, non-authoritative)
    'BLOK': 1.0, 'AIEQ': 0.1, 'ETHO': 0.15, 'IBUY': 0.25, 'HACK': 0.4,
    'SILJ': 1.2, 'BATT': 0.1, 'IPAY': 0.5, 'ITEQ': 0.15, 'COWS': 0.6,
    'DRVR': 0.15, 'AWAY': 0.2, 'CNBS': 0.05, 'GAMR': 0.05, 'DIVO': 4.0,
    'QDVO': 0.7, 'IDVO': 0.5, 'YYY': 0.4,
    # Capital Group (approximate, non-authoritative)
    'CGDV': 39.0, 'CGGR': 25.0, 'CGGO': 12.0, 'CGUS': 12.0, 'CGXU': 6.8,
    # First Trust (approximate, non-authoritative — real AUM auto-derives from holdings once scraped)
    'FTLS': 3.0, 'WCME': 0.1, 'WCMG': 0.2, 'WCMI': 0.3, 'CRPT': 0.05, 'MMSC': 0.1, 'EMLP': 1.9,
    # Roundhill active equity (approximate, non-authoritative)
    'DRAM': 27.3, 'CHAT': 1.9,
}


# ─── Derived AUM ──────────────────────────────────────────────────────────────
# FUND_AUM above is hand-maintained and badly stale — measured 2026-09-03,
# every sampled entry understated actual AUM, some by up to 14x (AVLV: $3.2B
# static vs $21.6B of actual holdings). It feeds convictionScore directly, so
# a stale table means systematically wrong signal rankings.
#
# get_fund_aum() derives AUM from the latest holdings snapshot instead:
#
#   1. The `NetAssets` column — first non-zero value seen for that fund.
#      Authoritative where present.
#   2. Otherwise the sum of `Market Value` across the fund's rows. Validated
#      against NetAssets on every fund carrying both (2026-09-03): median
#      ratio 1.0000, none outside 0.998-1.000 — a safe proxy.
#   3. Otherwise the static FUND_AUM entry. Kept as the final fallback for a
#      newly added fund that hasn't been scraped yet.
#
# Units are $B, matching FUND_AUM. Mirrors etf-dashboard/lib/holdings.ts's
# getFundAum — keep the two in lockstep (see that file's docstring).
def _derive_fund_aum_map() -> dict[str, float | None]:
    rows = get_latest_holdings()
    net_assets: dict[str, float] = {}
    own_figure: dict[str, float] = {}  # Corgi's own column; its rows disagree a little, so only when the sum is unusable
    mv_sum: dict[str, float] = defaultdict(float)
    funds_seen: set[str] = set()
    for r in rows:
        fund = r.get('ETF Ticker', '')
        if not fund:
            continue
        funds_seen.add(fund)
        if fund not in net_assets:
            na = _safe_float(r.get('NetAssets', '0'))
            if na > 0:
                net_assets[fund] = na
        if (r.get('Ticker') or '') != 'OTHER':
            mv_sum[fund] += _safe_float(r.get('Market Value', '0'))
        if fund not in own_figure and _safe_float(r.get('net_assets', '0')) > 0:
            own_figure[fund] = _safe_float(r.get('net_assets', '0'))

    # REX and Global X file every sold option under the ticker OTHER and _read_csv keeps one row per ticker, so what
    # the fund owes on the rest was missed (FEPI read $625M for $607M). Those rows come straight from the file.
    path = os.path.join(HISTORY_DIR, f'holdings_{get_as_of_date()}.csv')
    if os.path.exists(path):
        with open(path, newline='', encoding='utf-8') as f:
            for r in csv.DictReader(f):
                if r.get('Ticker') == 'OTHER' and r.get('ETF Ticker') in funds_seen:
                    mv_sum[r['ETF Ticker']] += _safe_float(r.get('Market Value', '0'))

    derived: dict[str, float | None] = {}
    for fund in funds_seen | set(FUND_AUM):
        if fund in net_assets:
            derived[fund] = net_assets[fund] / 1e9
        elif mv_sum.get(fund, 0.0) > 0:
            derived[fund] = mv_sum[fund] / 1e9
        elif fund in own_figure:
            derived[fund] = own_figure[fund] / 1e9
        else:
            derived[fund] = FUND_AUM.get(fund)
    return derived


@functools.lru_cache(maxsize=8)
def _fund_aum_map(as_of_date: str, snapshot_key: tuple | None = None) -> dict[str, float | None]:
    """Memoize derived AUM by date and file signature (including corrections)."""
    return _derive_fund_aum_map()


_aum_context: ContextVar[dict | None] = ContextVar('aum_snapshot', default=None)


@contextmanager
def aum_snapshot_scope():
    """Resolve AUM once per request/computation, isolated across workers/threads.

    Nested scopes reuse the same snapshot; a new scope validates file metadata
    again, so new dates and same-day corrections never depend on a TTL.
    """
    if _aum_context.get() is not None:
        yield
        return
    token = _aum_context.set({})
    try:
        yield
    finally:
        _aum_context.reset(token)


def _with_aum_snapshot(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with aum_snapshot_scope():
            return fn(*args, **kwargs)
    return wrapper


def get_fund_aum(fund: str) -> float | None:
    """AUM for `fund` in $B, derived from the latest holdings snapshot.

    See the precedence note above _derive_fund_aum_map. Cached via
    functools.lru_cache keyed on snapshot date/path/mtime/size so it recomputes
    on a new date or same-day correction, not on every call.
    """
    scoped = _aum_context.get()
    if scoped is not None and 'values' in scoped:
        value = scoped['values'].get(fund, FUND_AUM.get(fund))
        return value if value is not None and math.isfinite(value) and value > 0 else None
    as_of = get_as_of_date()
    path = os.path.join(HISTORY_DIR, f'holdings_{as_of}.csv')
    if os.path.exists(path):
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    else:
        key = None
    values = _fund_aum_map(as_of, key)
    if scoped is not None:
        scoped['values'] = values
    value = values.get(fund, FUND_AUM.get(fund))
    return value if value is not None and math.isfinite(value) and value > 0 else None


def get_fund_aum_usd(fund: str) -> int | None:
    """Whole USD from the shared AUM resolver; missing/nonpositive AUM is unknown."""
    aum = get_fund_aum(fund)
    return round(aum * 1e9) if aum and math.isfinite(aum) and aum > 0 else None


def estimate_position_usd(fund: str, weight: float) -> int | None:
    """Estimated signed value: percentage-point weight × fund AUM in USD."""
    aum = get_fund_aum_usd(fund)
    return round(weight / 100 * aum) if aum is not None else None


def _sum_known(values: list[int | None]) -> int | None:
    """Don't publish a deceptively complete aggregate when any AUM is missing."""
    return sum(values) if all(v is not None for v in values) else None


# ─── Fund categories ─────────────────────────────────────────────
# Two fundamentally different fund types need different treatment:
#
#   active-equity  — the manager picks stocks. The signal a trader cares
#                    about is conviction over time: what's been accumulated
#                    over a week or a month, what positions were newly
#                    entered, what was fully exited. Daily noise matters less
#                    than the trend. (Avantis, ARK, Corgi Funds, Sprott.)
#
#   option-income  — the fund sells options for yield. Its equity book churns
#                    by design, so day-to-day holdings deltas are not a
#                    "signal" — the option strategy (covered calls / cash-
#                    secured puts, strikes, expiries) is the story.
#                    (Kurv, YieldMax, REX Shares, Roundhill, NestYield,
#                    NicholasX.)
_OPTION_INCOME_PROVIDERS = frozenset({
    'Kurv', 'YieldMax', 'REX Shares', 'Roundhill', 'Neos', 'Global X',
    'Tidal / NestYield', 'Tidal / NicholasX',
})

# Per-fund overrides for providers that ship BOTH product lines, where the
# provider name alone can't decide the category. Amplify is the live case:
# its thematic funds (BLOK, HACK, SILJ ...) are genuine stock-pickers, while
# DIVO/QDVO/IDVO are covered-call income funds — every one of their option
# rows is written (short). Before this override DIVO drove the #1 sell signal
# on the board as an "active-equity" fund.
#
# YYY (Amplify High Income) holds closed-end funds and is an income vehicle: its
# turnover is allocation noise across CEFs, not stock-picking conviction, so it
# stays out of Active Equity even though it writes no options.
#
# INVARIANT: any fund holding written option rows must land in 'option-income'.
# tests/test_categories.py asserts this against the latest snapshot, so a new
# overlay fund from a mixed provider fails CI instead of silently polluting
# the equity signals.
_OPTION_INCOME_FUNDS = frozenset({'DIVO', 'QDVO', 'IDVO', 'YYY', 'HECO', 'SPIN'})

# The mirror image: Roundhill is an option-income provider (WeeklyPay, 0DTE
# overlays), but DRAM and CHAT are actively managed stock-pickers with no
# written options — their equity book IS the signal. Checked first, so the
# provider default can't pull them into the income bucket.
_ACTIVE_EQUITY_FUNDS = frozenset({'DRAM', 'CHAT'})


def get_fund_category(fund: str) -> str:
    """Return 'option-income' or 'active-equity' for a fund ticker.

    Keyed per fund: the provider decides it for single-line shops, with
    _OPTION_INCOME_FUNDS / _ACTIVE_EQUITY_FUNDS overriding for providers that
    ship both. Unknown
    funds default to 'active-equity'.
    """
    if fund in _ACTIVE_EQUITY_FUNDS:
        return 'active-equity'
    if fund in _OPTION_INCOME_FUNDS:
        return 'option-income'
    provider = FUND_PROVIDERS.get(fund, '')
    return 'option-income' if provider in _OPTION_INCOME_PROVIDERS else 'active-equity'


def is_institutional_fund(fund: str) -> bool:
    """True if a fund's equity holdings reflect genuine stock-picking conviction.

    Exactly the inverse of the option-income category — there is one definition
    of "income fund" in this codebase and this is it.

    This used to be a NARROWER set (_INCOME_ONLY_PROVIDERS) that kept NicholasX
    (BLOX) and NestYield (EGG*) in the institutional aggregate on the theory
    that their equity books are real stock picks. That produced a split brain:
    those funds were labelled 'option-income' in the UI while being counted as
    stock-pickers in the institutional blend, layering, and stock-detail math —
    which is why EGGQ/EGGY dumping Kroger showed up as the #2 institutional
    sell signal. They write calls against that book; it is collateral, not
    conviction. One rule now, applied everywhere.
    """
    return get_fund_category(fund) == 'active-equity'


@functools.lru_cache(maxsize=5)
def _read_csv_cached(path: str, mtime_ns: int, size: int) -> tuple[dict, ...]:
    # mtime/size are part of the key so a rewritten file is re-read, never stale.
    return tuple(_read_csv_uncached(path))


@functools.lru_cache(maxsize=256)
def _fund_meta_cached(path: str, mtime_ns: int, size: int) -> dict:
    """Same key as the CSV cache, so it invalidates with it."""
    return _fund_meta(_read_csv_cached(path, mtime_ns, size))


def _read_csv(path: str) -> list[dict]:
    """Parsed snapshot rows, memoized per (path, mtime, size).

    Parsing a ~4MB holdings CSV dominated request time — one request could
    parse four of them, and every request re-did it. Rows are shared between
    callers and treated as read-only; the returned list is a fresh copy.
    """
    st = os.stat(path)
    rows = _Rows(_read_csv_cached(path, st.st_mtime_ns, st.st_size))
    rows.fund_meta = _fund_meta_cached(path, st.st_mtime_ns, st.st_size)
    return rows


def _read_csv_uncached(path: str) -> list[dict]:
    """Read a holdings CSV, filter excluded funds, and dedupe to one row
    per (fund, ticker).

    Defensive dedup: some providers (notably the Corgi Funds JSON API) have
    historically returned multi-day time-series in a single snapshot file.
    Without collapsing, /api/v1/ticker/<symbol> ends up showing the same
    fund holding the same ticker N times. We keep the row with the most
    recent `holding_date` if present, otherwise the last row encountered
    (input order). An ETF holding the same ticker more than once at the
    same moment is always a data error, so this is safe to apply globally.
    """
    rows = []
    with open(path, newline='') as fh:
        for r in csv.DictReader(fh):
            if r.get('ETF Ticker', '') not in EXCLUDED_FUNDS:
                r['Sector'] = canonical_sector(r.get('Sector'))
                rows.append(r)

    # Group by (fund, ticker) and keep the freshest row per group.
    seen: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r.get('ETF Ticker', ''), r.get('Ticker', ''))
        existing = seen.get(key)
        if existing is None:
            seen[key] = r
            continue
        # Both rows present — pick the one with the later holding_date.
        # Empty / missing dates sort last, so a real date beats nothing.
        if r.get('holding_date', '') > existing.get('holding_date', ''):
            seen[key] = r
    _apply_ticker_aliases(seen)
    # Only curated labels are safe: symbols collide across exchanges and funds.
    for r in seen.values():
        if not r.get('Sector') and not r.get('Option_Type'):
            r['Sector'] = _SECTOR_FALLBACK.get(_clean_ticker(r.get('Ticker', '')), '')
    return list(seen.values())


def _apply_ticker_aliases(seen: dict[tuple[str, str], dict]) -> None:
    """Fold _TICKER_ALIASES into the (fund, ticker) -> row map, in place.

    Active-weight math is zero-sum within a fund, so a fund must never end up
    with two rows for one ticker (the later would silently overwrite the
    earlier in _build_map and its weight would vanish). When a fund holds both
    lines, weight and market value are summed and the share count / price stay
    those of the canonical (KRX) line: ADR and GDR share counts are in
    depositary units, not comparable to ordinary shares, and mixing them would
    fake a share delta. Option rows are never touched.
    """
    for key in [k for k in seen if k[1].strip() in _TICKER_ALIASES]:
        row = seen[key]
        if row.get('Option_Type'):
            continue
        fund = key[0]
        canon = _TICKER_ALIASES[key[1].strip()]
        del seen[key]
        target = seen.get((fund, canon))
        if target is None:
            row['Ticker'] = canon
            seen[(fund, canon)] = row
        else:
            target['Weight'] = repr(_safe_float(target.get('Weight')) + _safe_float(row.get('Weight')))
            target['Market Value'] = repr(_safe_float(target.get('Market Value')) + _safe_float(row.get('Market Value')))
    for (fund, t), row in seen.items():
        if t in _ALIAS_DISPLAY_NAMES and not row.get('Option_Type'):
            row['Name'] = _ALIAS_DISPLAY_NAMES[t]


def _safe_float(v: str, default: float = 0.0) -> float:
    try:
        return float(v or '0')
    except (ValueError, TypeError):
        return default


def _nullable_float(v: str | None) -> float | None:
    """Parse a float, or None when the value is blank/missing.

    Distinct from _safe_float's 0.0: for option analytics a real 0 is
    meaningful (a 0-DTE contract, a perfectly at-the-money strike), so a
    missing value must not masquerade as one.
    """
    if v is None or str(v).strip() == '':
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


@functools.lru_cache(maxsize=4)
def _available_dates(history_dir: str, dir_mtime_ns: int) -> tuple[str, ...]:
    files = [f for f in os.listdir(history_dir) if f.startswith('holdings_') and f.endswith('.csv')]
    dates = [f.replace('holdings_', '').replace('.csv', '') for f in files]
    return tuple(sorted([d for d in dates if _is_trading_day(d)], reverse=True))


def get_available_dates() -> list[str]:
    """Return sorted (newest-first) list of *trading-day* dates with history files.

    Non-market-day files (weekend scrapes, holiday runs) are filtered out so that
    streaks and week/month lookbacks count real trading days only.

    Memoized on the directory's mtime: this is called per-row from hot paths
    (get_fund_aum -> get_as_of_date), and the rescan + trading-day filter was
    ~95% of the cost of the institutional endpoints. A new or removed file
    bumps the dir mtime, so the cache never goes stale.
    """
    return list(_available_dates(HISTORY_DIR, os.stat(HISTORY_DIR).st_mtime_ns))


# ─── Row provenance & option-leg fields ──────────────────────────────────────
# See docs/DATA_QUALITY_2026-09.md. The scraper now writes three additive
# columns: Refreshed (False = carried forward from an earlier file because the
# issuer fetch failed), Source_Date (the date the rows are really from) and
# Is_Flex. Files written before 2026-09-27 lack them, so every reader below
# falls back to deriving what it can from the columns that do exist.

_FLEX_ROOT_RE = re.compile(r'^\d[A-Z]')


def _iso_date(v: str | None) -> str | None:
    """'2026-08-14', '08/14/2026' or '2026-08-14 00:00:00' → '2026-08-14'."""
    v = (v or '').strip()
    if not v:
        return None
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', v)
    if m:
        return m.group(0)
    m = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{4})', v)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return None


def row_file_date(r: dict) -> str | None:
    """The date a row's data is actually from: Source_Date, else the issuer's
    own Date column. NOT the history file's name — that is the run date."""
    return _iso_date(r.get('Source_Date')) or _iso_date(r.get('Date'))


def row_refreshed(r: dict) -> bool | None:
    """False when the scraper carried the row forward. None for files that
    predate the Refreshed column (unknown — use `stale` instead)."""
    v = (r.get('Refreshed') or '').strip().lower()
    if v in ('true', '1'):
        return True
    if v in ('false', '0'):
        return False
    return None


def row_is_flex(r: dict) -> bool | None:
    """FLEX option leg. Mirrors scrape_avantis.is_flex_option (the API image
    doesn't ship the scraper): OCC root with a leading digit, or a strike off
    the $0.25 listing grid. None for non-option rows."""
    if not (r.get('Option_Type') or '').strip():
        return None
    v = (r.get('Is_Flex') or '').strip().lower()
    if v in ('true', 'false'):
        return v == 'true'
    for field in ('Ticker', 'Name'):
        if _FLEX_ROOT_RE.match((r.get(field) or '').strip()):
            return True
    strike = _nullable_float(r.get('Option_Strike'))
    return strike is not None and round(strike * 100) % 25 != 0


def previous_trading_day(day: str) -> str:
    """Weekday before `day` (ISO). Exchange holidays are not modelled — on the
    day after one, a fund is judged against the holiday, which errs toward
    calling it fresh."""
    d = date.fromisoformat(day) - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def is_stale(file_date: str | None, as_of: str | None = None) -> bool:
    """File date older than the trading day before the snapshot. Issuers stamp
    files T-1 or T, so both count as fresh; anything older is stale."""
    as_of = as_of or get_as_of_date()
    if not file_date or as_of == 'unknown':
        return False
    return file_date < previous_trading_day(as_of)


def option_leg_fields(r: dict) -> dict:
    """Option-leg fields for API rows. `optionType` is uppercase CALL/PUT (the
    CSV stores 'Call'/'Put'); `contracts` is signed, negative = written."""
    opt = (r.get('Option_Type') or '').strip()
    return {
        'underlying': (r.get('Underlying_Ticker') or '').strip() or None,
        'optionType': opt.upper() or None,
        'strike': _nullable_float(r.get('Option_Strike')),
        'expiry': _iso_date(r.get('Option_Expiry')),
        'contracts': _safe_float(r.get('Share Quantity', '0')),
        'isFlex': row_is_flex(r),
    }


def option_leg_expired(r: dict, as_of: str | None = None) -> bool:
    """Option already past expiry as of the snapshot date."""
    exp = _iso_date(r.get('Option_Expiry'))
    as_of = as_of or get_as_of_date()
    return bool(exp and as_of != 'unknown' and exp < as_of)


def get_as_of_date() -> str:
    dates = get_available_dates()
    return dates[0] if dates else 'unknown'


def get_latest_holdings() -> list[dict]:
    dates = get_available_dates()
    if not dates:
        return []
    return _read_csv(os.path.join(HISTORY_DIR, f'holdings_{dates[0]}.csv'))


def get_previous_holdings() -> list[dict]:
    dates = get_available_dates()
    if len(dates) < 2:
        return []
    return _read_csv(os.path.join(HISTORY_DIR, f'holdings_{dates[1]}.csv'))


def _parse_iso(s: str) -> date | None:
    """Parse a 'YYYY-MM-DD' history-file date; None if it can't be parsed."""
    try:
        return date.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def _lookback_date(days_back: int) -> str | None:
    """The date of the snapshot a `days_back` calendar-day diff is measured against (None with < 2 snapshots).

    History files land on an irregular cadence — weekends are occasionally
    present, market holidays leave gaps — so counting files ("5 files ago")
    drifts away from the intended window. We instead pick the newest snapshot
    whose date is on or before (latest - days_back), and fall back to the
    oldest snapshot we have when history doesn't reach back that far.
    """
    dates = get_available_dates()  # ISO strings, newest-first
    if len(dates) < 2:
        return None
    latest = _parse_iso(dates[0])
    if latest is None:
        # Unparseable filename date — degrade gracefully to index-based lookup
        # (~5 trading days per 7 calendar days).
        idx = min(max(1, round(days_back * 5 / 7)), len(dates) - 1)
        return dates[idx]
    target = latest - timedelta(days=days_back)
    chosen = None
    for d in dates[1:]:  # skip the latest snapshot itself
        pd = _parse_iso(d)
        if pd is not None and pd <= target:
            chosen = d
            break
    if chosen is None:
        chosen = dates[-1]  # not enough history — use the oldest snapshot we have
    return chosen


def _snapshot_for_lookback(days_back: int) -> list[dict]:
    """Holdings rows from the snapshot `_lookback_date(days_back)` picks."""
    chosen = _lookback_date(days_back)
    return _read_csv(os.path.join(HISTORY_DIR, f'holdings_{chosen}.csv')) if chosen else []


def comparison_date(period: str = 'daily') -> str | None:
    """The snapshot date the deltas of `period` (daily/weekly/monthly) are measured against, using the SAME choice the diff makes
    (daily = the previous trading-day file, weekly/monthly = `_lookback_date`)."""
    if period == 'weekly':
        return _lookback_date(7)
    if period == 'monthly':
        return _lookback_date(30)
    dates = get_available_dates()
    return dates[1] if len(dates) > 1 else None


def trading_days_between(previous: str | None, as_of: str | None) -> int | None:
    """Trading days in (previous, as_of]: 1 for consecutive sessions, more across a holiday or a missed scrape (the
    skipped session is still a trading day the delta spans). None when either date is unknown."""
    a, b = _parse_iso(previous or ''), _parse_iso(as_of or '')
    if a is None or b is None or b <= a:
        return None
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if _is_trading_day(d.isoformat()):
            n += 1
    return n


def comparison_info(period: str = 'daily', as_of: str | None = None) -> dict:
    """`previousDate` (what the deltas are measured against) and `comparisonTradingDays` (how many sessions that spans).
    A catch-up fund's own span is catchUpSince -> asOfDate, and its deltas are null (see get_catch_up_funds)."""
    prev = comparison_date(period)
    return {'previousDate': prev, 'comparisonTradingDays': trading_days_between(prev, as_of or get_as_of_date())}


def _row_price(r: dict) -> float:
    """Per-unit price for a holding row.

    The providers' `Price` column is populated on <10% of rows, but `Market
    Value` and `Share Quantity` are present on essentially all of them, so we
    derive price from those and fall back to the explicit column. Returns 0.0
    when neither is usable — callers treat that as "price unknown" and assume
    no drift rather than inventing a return.
    """
    shares = _safe_float(r.get('Share Quantity', '0'))
    mv = _safe_float(r.get('Market Value', '0'))
    if shares and mv:
        return mv / shares
    return _safe_float(r.get('Price', '0'))


def _build_map(rows: list[dict]) -> dict:
    m = {}
    for r in rows:
        raw_ticker = _clean_ticker(r.get('Ticker', ''))
        key = (r.get('ETF Ticker', ''), raw_ticker)
        m[key] = {
            'fund': r.get('ETF Ticker', ''),
            'ticker': raw_ticker,
            'name': r.get('Name', ''),
            'sector': r.get('Sector', '') or _SECTOR_FALLBACK.get(raw_ticker, ''),
            'weight': _safe_float(r.get('Weight', '0')),
            'shares': _safe_float(r.get('Share Quantity', '0')),
            'price': _row_price(r),
            'option_type': r.get('Option_Type', ''),
            'underlying': r.get('Underlying_Ticker', ''),
            'strike': r.get('Option_Strike', ''),
            'expiry': r.get('Option_Expiry', ''),
        }
    return m


class _Rows(list):
    """Snapshot rows plus `fund_meta`, computed once per file by _read_csv."""
    fund_meta: dict


def _fund_meta(rows) -> dict[str, tuple[bool, str | None]]:
    """fund -> (every row carried forward?, latest real date of the carried rows).

    Computed once per file (see _read_csv), not per diff: it only needs the
    Refreshed flag and, for carried rows, their Source_Date.
    """
    n: dict[str, int] = defaultdict(int)
    n_false: dict[str, int] = defaultdict(int)
    last: dict[str, str] = {}
    for r in rows:
        fund = r.get('ETF Ticker', '')
        n[fund] += 1
        if row_refreshed(r) is False:
            n_false[fund] += 1
            d = row_file_date(r)
            if d and d > last.get(fund, ''):
                last[fund] = d
    return {f: (n_false[f] == n[f], last.get(f)) for f in n}


def _meta_of(rows) -> dict:
    if isinstance(rows, dict):          # already a fund_meta
        return rows
    return getattr(rows, 'fund_meta', None) or _fund_meta(rows)


def _catch_up_funds(curr_rows, prev_rows) -> dict[str, str | None]:
    """Funds whose `prev` rows were all carried forward (Refreshed=False) while
    `curr` is fresh: fund -> date the old rows are really from.

    A fund the scraper couldn't fetch is carried forward day after day. When its
    issuer file comes back, the diff against the carried rows is the whole gap's
    trading (ARK: 2026-09-25 -> 2026-10-12) — not one day's. Reading that as
    "today's" change would plant weeks of trades in signals, streaks and
    divergences, so callers drop these funds from the pair instead.

    Invariant this leans on: the scraper stamps or carries a WHOLE fund at once
    (scrape_avantis.carry_forward_rows). A fund whose rows are only partly
    carried is deliberately NOT guarded — tests/test_catch_up.py pins that.
    A current fund with no Refreshed flag (None) counts as fresh.
    """
    cm, pm = _meta_of(curr_rows), _meta_of(prev_rows)
    return {fund: since for fund, (all_false, since) in pm.items()
            if all_false and fund in cm and not cm[fund][0]}


def _without_funds(m: dict, funds) -> dict:
    return {k: v for k, v in m.items() if v['fund'] not in funds} if funds else m


def _one_sided_funds(curr_rows, prev_rows) -> set[str]:
    """Funds with rows on only one side of a pair, when both sides have data.

    A diff needs both sides. A newly tracked fund has no previous rows, so its
    whole book would read as buying on its first day (and for as long as a
    weekly or monthly window starts before it existed); a fund missing from the
    latest file would read as selling everything. Not a catch-up: nothing is
    carried, so these are dropped from the pair but not reported as `catchUp`.
    """
    cm, pm = _meta_of(curr_rows), _meta_of(prev_rows)
    return set(cm) ^ set(pm) if cm and pm else set()


def catch_up_funds_between(curr_rows, prev_rows) -> dict[str, str | None]:
    """Every fund to drop from a pair: catch-ups plus one-sided funds (since None)."""
    return {**{f: None for f in _one_sided_funds(curr_rows, prev_rows)},
            **_catch_up_funds(curr_rows, prev_rows)}


def drop_funds_from_rows(rows: list[dict], funds) -> list[dict]:
    return [r for r in rows if r.get('ETF Ticker', '') not in funds] if funds else rows


def get_catch_up_funds() -> dict[str, str | None]:
    """Funds whose latest daily change is a catch-up (see `_catch_up_funds`):
    fund -> `sinceDate`, the last real disclosure the delta would span."""
    return _catch_up_funds(get_latest_holdings(), get_previous_holdings())


# Share ratios a corporate action can plausibly produce. A split multiplies
# shares by k and divides price by k, leaving the position's VALUE untouched —
# which is exactly how we tell it apart from a trade.
_SPLIT_FACTORS = (1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 10.0, 20.0)
_SPLIT_FACTORS = _SPLIT_FACTORS + tuple(1.0 / k for k in _SPLIT_FACTORS)


def _split_factor(prev_shares: float, curr_shares: float,
                  prev_price: float, curr_price: float) -> float:
    """Detect a stock split / reverse split between two snapshots. 1.0 = none.

    WHY THIS IS LOAD-BEARING
    ------------------------
    CrowdStrike split 4:1 between 2026-07-01 and 07-02. Share count went
    4,395 -> 17,580 and the price quartered; the position's weight barely moved
    (3.560% -> 3.547%). To a naive drift model that looks like a 75% price
    collapse the manager leaned into by quadrupling the position: it produced a
    phantom +2.64pp "active buy". Worse, because active weight is zero-sum
    within a fund, that phantom pushed all 54 untouched FDRS holdings negative
    and manufactured 34 false sell signals from a single corporate action.

    A split preserves value: shares_ratio * price_ratio ~= 1. A real trade does
    not — buying more of something costs money and moves the position's value.
    We additionally require the share ratio to sit within 2% of a recognizable
    split factor, so a manager who happens to add 35% into a 26% drawdown is
    not mistaken for a corporate action.
    """
    if prev_shares <= 0 or curr_shares <= 0 or prev_price <= 0 or curr_price <= 0:
        return 1.0
    share_ratio = curr_shares / prev_shares
    price_ratio = curr_price / prev_price
    for k in _SPLIT_FACTORS:
        if abs(share_ratio / k - 1.0) < 0.02 and abs(price_ratio * k - 1.0) < 0.15:
            return k
    return 1.0


# Day-over-day implied price ratios outside this band, with no recognisable
# split, mean the share/value columns can't be trusted for that position.
_MIN_PLAUSIBLE_PRICE_RATIO = 0.2
_MAX_PLAUSIBLE_PRICE_RATIO = 5.0


def _shares_traded(prev_shares: float, curr_shares: float, split: float = 1.0) -> float | None:
    """Split-adjusted share change, or None when either side has no usable count.

    A 4:1 split turns 100 shares into 400 with nothing bought; the trade is
    `curr - prev * split`. Written options carry negative counts and funds that
    report only weights carry 0 — both read as "unknown", never as a trade.
    """
    if prev_shares <= 0 or curr_shares <= 0:
        return None
    traded = curr_shares - prev_shares * split
    return 0.0 if abs(traded) < 1e-6 else traded


def change_direction(kind: str, active: float, prev_shares: float = 0.0,
                     curr_shares: float = 0.0, split: float = 1.0) -> str:
    """'buying' / 'selling' / 'unchanged': which way the position was TRADED.

    The badge truth, not the signal. `activeWeightDelta` nets each trade against
    the fund's pro-rata flow, so a buy smaller than the day's creation units
    comes out slightly negative (2026-10-20: AVUS added 5,170 AMZN and the app
    said TRIM; 1,123 of 3,381 rows with a real share move carried the opposite
    sign). The share count is what the fund actually did: a position whose
    count rose is never 'selling', one whose count fell is never 'buying'. NEW
    is buying and REMOVED is selling. Only when no share count is usable does
    the active figure decide. Significance, conviction, ranking, streaks and
    divergences still key off `activeWeightDelta`; streaks additionally
    require the share count to agree (see _compute_streaks).
    """
    if kind == 'NEW':
        return 'buying'
    if kind == 'REMOVED':
        return 'selling'
    traded = _shares_traded(prev_shares, curr_shares, split)
    if traded is None:
        traded = active
    if traded > 0:
        return 'buying'
    if traded < 0:
        return 'selling'
    return 'unchanged'


def _active_weight_deltas(curr: dict, prev: dict) -> dict[tuple[str, str], float]:
    """Weight change attributable to the MANAGER, with price drift removed.

    WHY RAW WEIGHT IS NOT A SIGNAL
    ------------------------------
    A holding's weight moves when its price moves, even if nobody trades a
    single share. Measured against the live board, raw `weightDelta` agreed
    with the fund's actual share change only ~49% of the time — a coin flip —
    and ~55% of all "signals" came from rows where zero shares changed hands.
    ARKK was shown as the top *buyer* of AMD on a day it sold 6,338 shares.

    WHY RAW SHARES ARE NOT A SIGNAL EITHER
    -------------------------------------
    Share counts move on creation/redemption. When EGGY issued +2.63% creation
    units, all 19 of its equity positions gained exactly +2.63% shares because
    the inflow was deployed pro-rata. The manager expressed no view whatsoever;
    a shares-based metric would report nineteen fresh buys.

    THE MEASURE
    -----------
    Compare each holding's actual weight to the weight it *would* have had if
    the manager never traded and only prices moved (the buy-and-hold drift):

        drift_i = w_prev_i * (p_curr_i / p_prev_i) / Σ_j [w_prev_j * ratio_j]
        active_i = w_curr_i - drift_i

    Because the drift weights are renormalized to the previous snapshot's total,
    this cancels price moves AND fund flows in one step: a pro-rata inflow
    leaves every weight unchanged, so every `active_i` is ~0. It is a zero-sum
    reallocation — Σ active_i ≈ 0 — which is exactly what "the manager moved
    money from here to there" should look like.

    Options and money-market rows are deliberately INCLUDED in the denominator:
    weights sum to 100 across the whole book, so excluding a sleeve would skew
    the renormalization for every equity in the fund.

    Positions absent from `prev` are entirely active (a brand-new position is
    100% a decision). Positions absent from `curr` drift to their would-be
    weight and are then fully unwound.

    Keys whose fund cannot be normalized (no usable previous weights) are
    omitted; callers fall back to the raw delta for those.
    """
    prev_by_fund: dict[str, list] = defaultdict(list)
    for key in prev:
        prev_by_fund[key[0]].append(key)

    active: dict[tuple[str, str], float] = {}
    unreliable: set[tuple[str, str]] = set()
    for _fund, keys in prev_by_fund.items():
        prev_sum = sum(prev[k]['weight'] for k in keys)
        if prev_sum <= 0:
            continue  # nothing to renormalize against — caller uses raw delta
        ratios: dict[tuple[str, str], float] = {}
        denom = 0.0
        for k in keys:
            p = prev[k]
            c = curr.get(k)
            # Price unknown on either side (or a REMOVED row with no current
            # price) => assume no drift rather than fabricate a return.
            ratio = 1.0
            if c is not None and p['price'] > 0 and c['price'] > 0:
                # An untouched position through a k:1 split is worth
                # (k * shares) * (price / k) — so its value grows by
                # k * price_ratio, not price_ratio. Without this the split
                # reads as a massive discretionary buy.
                split = _split_factor(p['shares'], c['shares'], p['price'], c['price'])
                price_ratio = c['price'] / p['price']
                if split == 1.0 and not (_MIN_PLAUSIBLE_PRICE_RATIO <= price_ratio <= _MAX_PLAUSIBLE_PRICE_RATIO):
                    # Implied price (value / shares) moved >5x overnight and it
                    # is not a recognised split: a corporate action or provider
                    # restatement we can't model (AVIV IAG: shares 1,333,518 ->
                    # 25,381, implied price ~26x, came out as a fake -8.77pp
                    # "active" sell). Treat as no drift and report 0 below.
                    unreliable.add(k)
                else:
                    ratio = price_ratio * split
            ratios[k] = ratio
            denom += p['weight'] * ratio
        if denom <= 0:
            continue
        for k in keys:
            drift = prev[k]['weight'] * ratios[k] / denom * prev_sum
            curr_weight = curr[k]['weight'] if k in curr else 0.0
            active[k] = 0.0 if k in unreliable else curr_weight - drift

    # A position with no previous snapshot has no drift to subtract — all of it
    # is a decision the manager made today.
    for key, c in curr.items():
        if key not in prev:
            active[key] = c['weight']
    return active


def _changes_between(curr_rows: list[dict], prev_rows: list[dict], *, include_options: bool = False) -> list[dict]:
    """
    Compute change records between two holdings snapshots.

    By default options are excluded (matches existing /api/v1/changes contract).
    Pass include_options=True to get a richer payload with `isOption` and
    `optionDetails` — used by /api/v1/activity and /api/v1/briefing.

    Every record carries both `weightDelta` (raw, price-contaminated, kept for
    backwards compatibility) and `activeWeightDelta` (price-drift removed —
    see `_active_weight_deltas`). Direction and conviction downstream key off
    the active figure; the raw one is retained so existing consumers and the
    fund-level "how did this position's weight actually move" view still work.

    `direction` ('buying' / 'selling' / 'unchanged') is the split-adjusted
    share-count direction (`change_direction`): what the ADD/TRIM badge shows.
    It can disagree with the sign of `activeWeightDelta` (a buy smaller than
    the fund's inflow is 'buying' with a slightly negative active tilt) — that
    is the point. Filters on `direction=` keep the active-sign (signal) meaning.
    """
    curr = _build_map(curr_rows)
    prev = _build_map(prev_rows)
    # A fund coming back from carried-forward rows would report its whole gap
    # as one window's trades — in daily, weekly and monthly alike, since all
    # three come through here. Drop it from both sides (before the per-fund
    # renormalization in _active_weight_deltas, which is zero-sum per fund).
    catch_up = catch_up_funds_between(curr_rows, prev_rows)
    curr, prev = _without_funds(curr, catch_up), _without_funds(prev, catch_up)
    # Computed over the FULL maps (options + cash included) before any junk or
    # option filtering, so the per-fund renormalization sees the whole book.
    active = _active_weight_deltas(curr, prev)
    changes: list[dict] = []
    aum_usd_by_fund: dict[str, int | None] = {}

    def _record(c: dict, kind: str, weight_delta: float, shares_delta: float,
                active_delta: float, prev_weight: float = 0.0,
                prev_shares: float = 0.0, split: float = 1.0) -> dict:
        is_option = bool(c.get('option_type'))
        rec: dict = {
            'fund': c['fund'],
            'ticker': c['ticker'],
            'name': c['name'],
            'sector': c['sector'],
            'weightDelta': round(weight_delta, 4),
            'activeWeightDelta': round(active_delta, 4),
            'direction': change_direction(kind, active_delta, prev_shares, c['shares'], split),
            'sharesDelta': round(shares_delta, 2),
            'currentWeight': round(c['weight'], 4),
            'previousWeight': round(prev_weight, 4),
            'currentShares': round(c['shares'], 2),
            'previousShares': round(prev_shares, 2),
            # The fund's own per-share mark (market value / shares) on the
            # snapshot date: an end-of-day valuation, never an execution price.
            'price': round(c['price'], 4) if c.get('price') else None,
            'type': kind,
            'isOption': is_option,
            'fundCategory': get_fund_category(c['fund']),
        }
        fund = c['fund']
        if fund not in aum_usd_by_fund:
            aum_usd_by_fund[fund] = get_fund_aum_usd(fund)
        aum_usd = aum_usd_by_fund[fund]
        rec['positionUsd'] = round(c['weight'] / 100 * aum_usd) if aum_usd is not None else None
        rec['activeFlowUsd'] = round(rec['activeWeightDelta'] / 100 * aum_usd) if aum_usd is not None else None
        if include_options and is_option:
            rec['optionDetails'] = {
                'type': c.get('option_type', ''),
                'strike': _safe_float(c.get('strike', '0')),
                'expiry': c.get('expiry', ''),
                'underlying': c.get('underlying', ''),
            }
        return rec

    for key, c in curr.items():
        if c['option_type']:
            if not include_options:
                continue
            # Option tickers (e.g. "NVDA  260522C00200000") are deliberately
            # "junk-shaped" — they must skip the equity junk-ticker filter,
            # which otherwise drops every option row even when include_options.
        elif _is_junk_ticker(c['ticker']):
            continue
        p = prev.get(key)
        if p:
            wd = c['weight'] - p['weight']
            sd = c['shares'] - p['shares']
            if abs(wd) > 0.0001 or abs(sd) > 0:
                split = _split_factor(p['shares'], c['shares'], p['price'], c['price'])
                rec = _record(c, 'CHANGED', wd, sd, active.get(key, wd),
                              prev_weight=p['weight'], prev_shares=p['shares'], split=split)
                # A 4:1 split shows sharesDelta=+13,185 while nothing was
                # bought. Flag it so consumers don't read the raw share move as
                # a purchase; activeWeightDelta and direction already account for it.
                if split != 1.0:
                    rec['splitFactor'] = round(split, 4)
                changes.append(rec)
        elif c['weight'] > 0 or (c['option_type'] and (c['weight'] != 0 or c['shares'] != 0)):
            # Equities count as NEW only with positive weight; an option can be
            # written (negative weight), so any non-zero position counts.
            changes.append(_record(c, 'NEW', c['weight'], c['shares'],
                                   active.get(key, c['weight'])))

    for key, p in prev.items():
        if p['option_type']:
            if not include_options:
                continue
        elif _is_junk_ticker(p['ticker']):
            continue
        if key in curr:
            continue
        # The "removed" record uses the previous snapshot's fields
        c_like = {**p, 'weight': 0.0, 'shares': 0.0}
        changes.append(_record(c_like, 'REMOVED', -p['weight'], -p['shares'],
                               active.get(key, -p['weight']),
                               prev_weight=p['weight'], prev_shares=p['shares']))

    changes.sort(key=lambda x: -abs(x['activeWeightDelta']))
    return changes


def compute_daily_changes() -> list[dict]:
    """Compute all changes between the two most recent days (equities only)."""
    return _changes_between(get_latest_holdings(), get_previous_holdings(), include_options=False)


def compute_daily_changes_with_options() -> list[dict]:
    """Daily changes including option rows, with optionDetails attached."""
    return _changes_between(get_latest_holdings(), get_previous_holdings(), include_options=True)


def compute_weekly_changes(*, include_options: bool = False) -> list[dict]:
    """Changes between today and the snapshot closest to 7 calendar days ago.

    A position present today but absent a week ago surfaces as a NEW change;
    one present a week ago but gone today surfaces as REMOVED — that's the
    week-over-week "entered / exited a position" view.
    """
    older = _snapshot_for_lookback(7)
    if not older:
        return []
    return _changes_between(get_latest_holdings(), older, include_options=include_options)


def compute_monthly_changes(*, include_options: bool = False) -> list[dict]:
    """Changes between today and the snapshot closest to 30 calendar days ago.

    Same NEW / REMOVED semantics as compute_weekly_changes, over a month —
    the right horizon for slower-moving active-equity funds (Avantis, ARK).
    """
    older = _snapshot_for_lookback(30)
    if not older:
        return []
    return _changes_between(get_latest_holdings(), older, include_options=include_options)


@_with_aum_snapshot
def _blend_institutional(rows: list[dict], total_aum: float) -> tuple[dict, dict, dict, dict]:
    """AUM-weighted blended portfolio weight per underlying ticker.

    Treats every institutional fund as one combined portfolio of size
    `total_aum` ($B). A ticker's blended weight is the sum over funds of
    (fund weight in % × fund AUM) / total_aum — i.e. the percentage of the
    combined institutional book sitting in that ticker. Options rows, junk
    tickers, income-only funds, and funds with no AUM figure are skipped.

    Returns (blended_weight, name, sector, funds_holding) keyed by ticker.
    """
    weight: dict[str, float] = defaultdict(float)
    name: dict[str, str] = {}
    sector: dict[str, str] = {}
    funds: dict[str, set] = defaultdict(set)
    for r in rows:
        if r.get('Option_Type'):
            continue
        fund = r.get('ETF Ticker', '')
        if not is_institutional_fund(fund):
            continue
        aum = get_fund_aum(fund)
        if aum is None or aum <= 0:
            continue
        ticker = _clean_ticker(r.get('Ticker', ''))
        if _is_junk_ticker(ticker):
            continue
        weight[ticker] += _safe_float(r.get('Weight', '0')) * aum / total_aum
        name.setdefault(ticker, r.get('Name', ''))
        if not sector.get(ticker):
            sector[ticker] = r.get('Sector', '') or _SECTOR_FALLBACK.get(ticker, '')
        funds[ticker].add(fund)
    return weight, name, sector, funds


@functools.lru_cache(maxsize=16)
def _institutional_flow_cached(as_of: str, period: str, limit: int) -> dict:
    return _compute_institutional_flow(period, limit)


def compute_institutional_flow(period: str = 'daily', limit: int = 25) -> dict:
    """Memoized per data date — the result only changes when a new snapshot lands."""
    return _institutional_flow_cached(get_as_of_date(), period, limit)


def _compute_institutional_flow(period: str = 'daily', limit: int = 25) -> dict:
    """Cross-fund 'institutions as a whole' flow over a daily/weekly/monthly window.

    Blends every stock-picking fund (income funds excluded) into one
    AUM-weighted portfolio and reports how the combined weight of each ticker
    shifted over the window — the net buying/selling of institutions in
    aggregate. Positive weightDelta = the combined book grew its position.
    """
    latest = get_latest_holdings()
    if period == 'weekly':
        older = _snapshot_for_lookback(7)
    elif period == 'monthly':
        older = _snapshot_for_lookback(30)
    else:
        period = 'daily'
        older = get_previous_holdings()

    empty = {'period': period, 'asOfDate': get_as_of_date(),
             'fundCount': 0, 'totalAum': 0.0, 'buying': [], 'selling': []}
    if not latest or not older:
        return empty

    # Fixed denominator across both snapshots: the AUM of institutional funds
    # present today. Using one constant keeps the day-vs-window delta apples-to-
    # apples — a fund absent from the older snapshot simply contributes 0 then,
    # which correctly surfaces a freshly built position.
    inst_funds = {r.get('ETF Ticker', '') for r in latest
                  if is_institutional_fund(r.get('ETF Ticker', ''))}
    total_aum = sum(get_fund_aum(f) or 0 for f in inst_funds)
    if total_aum <= 0:
        return empty

    # A fund returning from carried-forward rows would add its whole gap to
    # this window; drop it from BOTH sides. The denominator stays put so every
    # other ticker's number is unchanged.
    catch_up = catch_up_funds_between(latest, older)
    new_w, name, sector, funds_now = _blend_institutional(
        drop_funds_from_rows(latest, catch_up), total_aum)
    old_w, _, _, _ = _blend_institutional(drop_funds_from_rows(older, catch_up), total_aum)

    rows: list[dict] = []
    for ticker in set(new_w) | set(old_w):
        delta = new_w.get(ticker, 0.0) - old_w.get(ticker, 0.0)
        if round(delta, 4) == 0:
            continue
        rows.append({
            'ticker': ticker,
            'name': name.get(ticker, ''),
            'sector': sector.get(ticker, ''),
            'blendedWeight': round(new_w.get(ticker, 0.0), 4),
            'previousBlendedWeight': round(old_w.get(ticker, 0.0), 4),
            'weightDelta': round(delta, 4),
            'fundCount': len(funds_now.get(ticker, set())),
            'funds': sorted(funds_now.get(ticker, set())),
            'direction': 'buying' if delta > 0 else 'selling',
        })

    buying = sorted([r for r in rows if r['weightDelta'] > 0],
                    key=lambda x: (-x['weightDelta'], x['ticker']))[:limit]
    selling = sorted([r for r in rows if r['weightDelta'] < 0],
                     key=lambda x: (x['weightDelta'], x['ticker']))[:limit]
    return {
        'period': period,
        'asOfDate': get_as_of_date(),
        'fundCount': len(inst_funds),
        'totalAum': round(total_aum, 2),
        'buying': buying,
        'selling': selling,
    }


def _trend_signal(monthly: float, weekly: float, daily: float) -> str:
    """Classify an accumulation/distribution trajectory from the dominant
    (monthly) trend versus the most recent (daily) move.

      accumulating          monthly up, still buying today
      distribution-starting monthly up but selling today — the topping signal
      distributing          monthly down, still selling today
      bottoming             monthly down but buying today
    """
    if monthly >= 0:
        return 'accumulating' if daily >= 0 else 'distribution-starting'
    return 'distributing' if daily <= 0 else 'bottoming'


@functools.lru_cache(maxsize=16)
def _institutional_trend_cached(as_of: str, limit: int) -> dict:
    return _compute_institutional_trend(limit)


def compute_institutional_trend(limit: int = 15) -> dict:
    """Memoized per data date — the result only changes when a new snapshot lands."""
    return _institutional_trend_cached(get_as_of_date(), limit)


def _compute_institutional_trend(limit: int = 15) -> dict:
    """Per-ticker institutional flow across all three horizons at once.

    Blends every stock-picking fund into one AUM-weighted book (income funds
    excluded — see is_institutional_fund) and, for each ticker, reports the
    change in its blended weight over the day, week, and month using ONE fixed
    denominator (today's institutional AUM) so the three are directly
    comparable and can be overlaid. Ranked by the monthly move — the dominant
    trend — so sustained accumulation and fresh distribution both surface.
    """
    latest = get_latest_holdings()
    mo = _snapshot_for_lookback(30)
    empty = {'asOfDate': get_as_of_date(), 'fundCount': 0, 'tickers': []}
    if not latest or not mo:
        return empty

    inst_funds = {r.get('ETF Ticker', '') for r in latest
                  if is_institutional_fund(r.get('ETF Ticker', ''))}
    total_aum = sum(get_fund_aum(f) or 0 for f in inst_funds)
    if total_aum <= 0:
        return empty

    cur_w, name, sector, funds_now = _blend_institutional(latest, total_aum)
    prev = get_previous_holdings()
    wk = _snapshot_for_lookback(7)
    # Each horizon compares today against its own start snapshot. If a fund's
    # rows at that start were carried forward (a stale stretch ending today),
    # the delta is the whole gap, so the fund is dropped from both sides of
    # THAT horizon (see _catch_up_funds). Denominator unchanged.
    def _horizon(older):
        if not older:
            return cur_w, {}
        drop = catch_up_funds_between(latest, older)
        if not drop:
            return cur_w, _blend_institutional(older, total_aum)[0]
        return (_blend_institutional(drop_funds_from_rows(latest, drop), total_aum)[0],
                _blend_institutional(drop_funds_from_rows(older, drop), total_aum)[0])

    cur_d, prev_w = _horizon(prev)
    cur_wk, wk_w = _horizon(wk)
    cur_mo, mo_w = _horizon(mo)

    rows = []
    for t in set(cur_w) | set(mo_w):
        cur = cur_w.get(t, 0.0)
        daily = (cur_d.get(t, 0.0) if prev else cur) - prev_w.get(t, 0.0)
        weekly = (cur_wk.get(t, 0.0) if wk else cur) - wk_w.get(t, 0.0)
        monthly = cur_mo.get(t, 0.0) - mo_w.get(t, 0.0)
        if round(monthly, 4) == 0 and round(weekly, 4) == 0 and round(daily, 4) == 0:
            continue
        rows.append({
            'ticker': t,
            'name': name.get(t, ''),
            'sector': sector.get(t, ''),
            'blendedWeight': round(cur, 4),
            'daily': round(daily, 4),
            'weekly': round(weekly, 4),
            'monthly': round(monthly, 4),
            'fundCount': len(funds_now.get(t, set())),
            'signal': _trend_signal(monthly, weekly, daily),
        })

    rows.sort(key=lambda x: -abs(x['monthly']))
    return {
        'asOfDate': get_as_of_date(),
        'fundCount': len(inst_funds),
        'tickers': rows[:limit],
    }


def tracked_funds(latest: list[dict]) -> set[str]:
    """Funds with at least one row in the latest file, minus EXCLUDED_FUNDS.

    The single definition behind both /stats `fundsTracked` and the length of
    the /funds list, so the two can never disagree.
    """
    return {r.get('ETF Ticker', '') for r in latest} - EXCLUDED_FUNDS - {''}


def get_global_stats(changes: list[dict] | None = None) -> dict:
    latest = get_latest_holdings()
    funds = tracked_funds(latest)
    tickers = set()
    options = 0
    puts = 0
    calls = 0

    for r in latest:
        if r.get('Option_Type', ''):
            options += 1
            if r.get('Option_Type', '') == 'Put':
                puts += 1
            elif r.get('Option_Type', '') == 'Call':
                calls += 1
        else:
            tickers.add(r.get('Ticker', ''))

    # Count brand-new equity positions opened today. Accepts a pre-computed
    # changes list (from get_full_payload) to avoid a second CSV pass; falls
    # back to computing fresh when called standalone (e.g. /api/v1/stats).
    if changes is None:
        changes = compute_daily_changes()
    new_positions_today = sum(
        1 for c in changes
        if c.get('type') == 'NEW' and not c.get('isOption')
    )
    exits_today = sum(
        1 for c in changes
        if c.get('type') == 'REMOVED' and not c.get('isOption')
    )

    return {
        'asOfDate': get_as_of_date(),
        'fundsTracked': len(funds),
        'uniqueTickers': len(tickers),
        'optionsContracts': options,
        'putCallRatio': round(puts / calls, 2) if calls > 0 else 0,
        'newPositionsToday': new_positions_today,
        'exitsToday': exits_today,
    }


FundCategory = str  # 'active-equity' | 'option-income'


def _filter_by_category(changes: list[dict], category: str | None) -> list[dict]:
    """Restrict change records to one fund category. None means all.

    MUST be applied AFTER _changes_between returns, never to the rows going in:
    _active_weight_deltas is zero-sum within a fund and renormalizes over the
    whole book, so pre-filtering would corrupt the denominator for every
    position that survives.
    """
    if not category:
        return changes
    return [c for c in changes if c.get('fundCategory') == category]


def _filter_streaks_by_category(streaks: dict[tuple[str, str], int],
                                category: str | None) -> dict[tuple[str, str], int]:
    """Streaks are keyed (fund, ticker), so category filtering is by key[0]."""
    if not category:
        return streaks
    return {k: v for k, v in streaks.items() if get_fund_category(k[0]) == category}


# ─── Per-snapshot result memo ────────────────────────────────────────────────
# get_signals / get_briefing / get_full_payload recompute everything per request
# (~3s warm: _compute_streaks alone re-parses and re-diffs ten CSVs, and the
# 5-slot CSV cache thrashes on that ten-file scan). The answer only changes when
# the data does, so cache the FULL result keyed on a signature of the history
# files the call can read: directory mtime plus (date, mtime_ns, size) of the
# newest N files. That is the same (mtime, size) notion _read_csv_cached and
# _fund_aum_map already use, so a same-day re-scrape (rewritten file) and a new
# day's file both invalidate. Two uvicorn workers each keep their own memo.
#
# WHAT EACH MEMOIZED FUNCTION READS (the signature must cover all of it):
#   get_signals(category)       newest 2 history CSVs (latest + previous, for the daily
#                               changes and the catch-up check) + newest 10 (streaks);
#                               fund AUM derives from the LATEST CSV (_fund_aum_map)
#   get_briefing(category)      same files as get_signals (options rows live in the same CSVs)
#   get_full_payload(category)  same files, plus get_global_stats / get_catch_up_funds,
#                               which read only latest + previous
#   _compute_streaks(max_days)  the newest `max_days` CSVs (default 10)
#   Not history files: FUND_AUM, _SECTOR_FALLBACK, EXCLUDED_FUNDS, _BROAD_FUNDS and the
#   category tables are in-code constants (they change only with a deploy, which also
#   resets this per-process memo). Nothing here reads a JSON snapshot, the clock, or
#   the network. `_is_trading_day` is date arithmetic on the file names.
# So depth = _SIGNATURE_FILES (12 = 10 streak files + latest/previous margin) for the
# three public functions, and max(12, max_days + 2) for _compute_streaks: the
# signature is derived from the call's own parameters, never a fixed window that a
# deeper call can read past.
_SIGNATURE_FILES = 12
_MEMO_MAX = 16
_memo: "OrderedDict[tuple, tuple]" = OrderedDict()   # key -> (signature, depth, value)
_memo_lock = threading.Lock()
_memo_key_locks: dict[tuple, threading.Lock] = {}


def snapshot_signature(depth: int = _SIGNATURE_FILES) -> tuple:
    """Changes whenever one of the newest `depth` history files is added or rewritten."""
    try:
        dir_mtime = os.stat(HISTORY_DIR).st_mtime_ns
    except OSError:
        return (HISTORY_DIR, None, ())
    parts = []
    for d in get_available_dates()[:depth]:
        try:
            st = os.stat(os.path.join(HISTORY_DIR, f'holdings_{d}.csv'))
            parts.append((d, st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append((d, None, None))
    return (HISTORY_DIR, dir_mtime, tuple(parts))


def _memoize_per_snapshot(fn=None, *, depth=None, copy_result=True):
    """Memoize a pure, keyword-parameterised data function per snapshot signature.

    `depth` is an int, or a callable (args, kwargs) -> int giving how many of the
    newest history files THIS call can read (default _SIGNATURE_FILES). Returns a
    deep copy so callers (REST, MCP, notifications) may mutate the result freely.
    `fn.__wrapped__` is the uncached original. Entries of the same depth from an
    older signature are dropped on insert, and the table is size-bounded.
    `copy_result=False` returns the SHARED cached object (callers must treat it as
    read-only and copy what they hand out): used for the large full-ranked-list
    entries that many `limit` slices are cut from.
    """
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            n = depth(args, kwargs) if callable(depth) else (depth or _SIGNATURE_FILES)
            sig = snapshot_signature(n)
            key = (fn.__name__, args, tuple(sorted(kwargs.items())))
            with _memo_lock:
                hit = _memo.get(key)
                if hit is not None and hit[0] == sig:
                    _memo.move_to_end(key)
                    return copy.deepcopy(hit[2]) if copy_result else hit[2]
                klock = _memo_key_locks.setdefault(key, threading.Lock())
            with klock:                       # one computation per key; others wait for it
                with _memo_lock:
                    hit = _memo.get(key)
                    if hit is not None and hit[0] == sig:
                        return copy.deepcopy(hit[2]) if copy_result else hit[2]
                with aum_snapshot_scope():
                    value = fn(*args, **kwargs)
                with _memo_lock:
                    for k in [k for k, (s_, d_, _) in _memo.items() if d_ == n and s_ != sig]:
                        del _memo[k]          # stale snapshot (same depth): free it
                    _memo[key] = (sig, n, value)
                    _memo.move_to_end(key)
                    while len(_memo) > _MEMO_MAX:
                        _memo.popitem(last=False)
                return copy.deepcopy(value) if copy_result else value
        return wrapper
    return decorate(fn) if fn is not None else decorate


def clear_result_memo() -> None:
    with _memo_lock:
        _memo.clear()


def _changes_signature_depth(period: str) -> int:
    """Cover the actual calendar-lookback file, even with very sparse history."""
    if period == 'daily':
        return 2
    dates = get_available_dates()
    if len(dates) < 2:
        return max(2, len(dates))
    latest = _parse_iso(dates[0])
    days = 7 if period == 'weekly' else 30
    if latest is None:
        return min(max(1, round(days * 5 / 7)), len(dates) - 1) + 1
    target = latest - timedelta(days=days)
    for i, d in enumerate(dates[1:], 1):
        parsed = _parse_iso(d)
        if parsed is not None and parsed <= target:
            return i + 1
    return len(dates)


@_memoize_per_snapshot(depth=lambda args, kwargs: _changes_signature_depth(args[0] if args else kwargs.get('period', 'daily')))
def _full_changes(period: str = 'daily') -> dict:
    """Full guarded equity book, memoized before request filters/paging.

    Inputs: latest + previous (daily), or latest + chosen calendar lookback
    (weekly/monthly); latest also supplies AUM. Fund/sector/category rules are
    deployed constants. No JSON snapshots, network, wall clock or option rows.
    Token is checked around computation so a sync cannot publish mixed data.
    """
    for _ in range(3):
        before = snapshot_signature(_changes_signature_depth(period))
        compute = {'daily': compute_daily_changes, 'weekly': compute_weekly_changes,
                   'monthly': compute_monthly_changes}[period]
        rows = compute()
        as_of = get_as_of_date()
        after = snapshot_signature(_changes_signature_depth(period))
        if before == after:
            return {'asOfDate': as_of, **comparison_info(period, as_of), 'snapshot': hashlib.sha256(repr(after).encode()).hexdigest(),
                    'changes': rows}
    raise RuntimeError('Snapshot changed while computing changes; retry.')


def query_changes(*, period: str = 'daily', fund: str | None = None,
                  provider: str | None = None, direction: str | None = None,
                  category: str | None = None, sector: str | None = None,
                  q: str | None = None, change_type: str | None = None,
                  stable: bool = True) -> dict:
    """Apply filters to the full snapshot memo. Legacy ordering is opt-in retained."""
    result = _full_changes(period=period)
    rows = result['changes']
    if category:
        rows = [r for r in rows if r.get('fundCategory') == category]
    if fund:  # Existing contract: explicit fund takes precedence over provider.
        rows = [r for r in rows if r['fund'] == fund.upper()]
    elif provider:
        rows = [r for r in rows if FUND_PROVIDERS.get(r['fund'], r['fund']) == provider]
    if direction == 'buying':
        rows = [r for r in rows if r.get('activeWeightDelta') is not None and r['activeWeightDelta'] > 0]
    elif direction == 'selling':
        rows = [r for r in rows if r.get('activeWeightDelta') is not None and r['activeWeightDelta'] < 0]
    if sector:
        rows = [r for r in rows if r.get('sector') == sector]
    if q:
        needle = q.strip().casefold()
        rows = [r for r in rows if any(needle in str(r.get(k) or '').casefold()
                                      for k in ('ticker', 'name', 'fund'))]
    if change_type:
        rows = [r for r in rows if r.get('type') == change_type]
    if stable:
        rows.sort(key=lambda r: (r.get('activeWeightDelta') is None,
                                 -abs(r.get('activeWeightDelta') or 0), r['fund'],
                                 r['ticker'], r['type']))
    return {**result, 'changes': rows}


def prewarm_snapshot_caches(should_stop=lambda: False) -> bool:
    """Compute the common requests so the first real one is instant.

    `should_stop` is checked between units of work (a single unit, ~3s, cannot be
    interrupted). Returns True if every unit ran, False if it stopped early."""
    for category in (None, 'active-equity'):
        for unit in (get_full_payload, get_briefing, get_signals):
            if should_stop():
                return False
            unit(category=category)
    if should_stop():
        return False
    query_holdings()          # the /holdings book (first page request is then instant)
    if should_stop():
        return False
    _full_changes(period='daily')  # reuse the guarded daily book for discovery pages
    if should_stop():
        return False
    _ticker_snapshot_index(get_latest_holdings)
    if should_stop():
        return False
    # Same positional argument get_stock_detail uses: the memo key includes args, so
    # `_stock_history_index()` and `_stock_history_index(30)` would be two cached copies.
    _stock_history_index(30)
    return True


class SnapshotPrewarmer:
    """Background thread: prewarm at startup and again whenever the snapshot
    signature changes (a data-only sync adds a CSV with NO restart, so this is
    what keeps the first post-sync request fast). Each uvicorn worker runs its
    own. Failures are swallowed: prewarming is an optimisation, never a dependency."""

    def __init__(self, interval_s: float = 30.0, on_error=None):
        self._interval = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_error = on_error or (lambda e: None)
        self._last: tuple | None = None

    def _tick(self) -> None:
        try:
            sig = snapshot_signature(_stock_signature_depth())
            if sig != self._last and prewarm_snapshot_caches(self._stop.is_set) is not False:
                self._last = sig            # only a COMPLETE warm counts as done
        except Exception as e:  # noqa: BLE001
            self._on_error(e)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(self._interval)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="snapshot-prewarm", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 10.0) -> bool:
        """Ask the thread to stop and wait up to `timeout`s. Returns True once it is dead.
        An in-flight unit of work (<= a few seconds) finishes first; no further unit starts."""
        self._stop.set()
        t = self._thread
        if t is None:
            return True
        t.join(timeout)
        return not t.is_alive()


@_memoize_per_snapshot(depth=lambda args, kwargs: max(_SIGNATURE_FILES, int(args[0] if args else kwargs.get('max_days', 10)) + 2))
def _compute_streaks(max_days: int = 10) -> dict[tuple[str, str], int]:
    """
    Read up to `max_days` of history files and compute consecutive-day
    streaks per (fund, ticker). Positive = accumulating, negative = reducing.
    Only streaks of magnitude >= 2 are returned.

    A day counts only when the share count moved the same way as the active
    weight (funds that report no usable count fall back to the weight alone):
    an unchanged count is drift, and a count moving against the active sign is
    a creation or redemption basket, not a call.

    Mirrors getStreaks() from holdings.ts (review #10).

    Each day's step is an `activeWeightDelta`, not a raw weight change. On raw
    weight a stock that simply rallied five sessions running reads as a
    five-day accumulation streak by every fund holding it — the streak measured
    the price chart, not the manager.
    """
    dates = get_available_dates()
    if len(dates) < 2:
        return {}

    snapshots: list[dict[tuple[str, str], dict]] = []
    snapshot_meta: list[dict] = []
    for d in dates[:max_days]:
        rows = _read_csv(os.path.join(HISTORY_DIR, f'holdings_{d}.csv'))
        snapshots.append(_build_map(rows))
        snapshot_meta.append(_meta_of(rows))

    # pair_active[i] = drift-adjusted move from snapshots[i] (older) into
    # snapshots[i-1] (newer). Index 0 is unused; days are newest-first.
    pair_active: list[dict | None] = [None]
    pair_catch_up: list[dict] = [{}]
    for i in range(1, len(snapshots)):
        catch_up = catch_up_funds_between(snapshot_meta[i - 1], snapshot_meta[i])
        pair_catch_up.append(catch_up)
        pair_active.append(_active_weight_deltas(_without_funds(snapshots[i - 1], catch_up),
                                                 _without_funds(snapshots[i], catch_up)))

    streaks: dict[tuple[str, str], int] = {}
    newest = snapshots[0]
    for key, curr in newest.items():
        # Cash sleeves, money-market funds, CUSIPs and swap legs roll every day
        # and won every streak on the board (FDRX's TRS leg, 8 days, 2026-12-03).
        if curr['option_type'] or _is_junk_ticker(key[1]):
            continue
        streak = 0
        for i in range(1, len(snapshots)):
            if key[0] in pair_catch_up[i]:
                break                       # gap, not a day: the streak ends here
            prev = snapshots[i].get(key)
            if prev is None:
                if streak == 0:
                    streak = 1
                break
            curr_i = snapshots[i - 1].get(key, {})
            raw_delta = curr_i.get('weight', 0.0) - prev['weight']
            day_delta = (pair_active[i] or {}).get(key, raw_delta)
            # The share count is what the fund did (see change_direction). A day
            # whose count did not move is drift, not a trade, and one whose count
            # moved against the active sign is a pro-rata creation/redemption
            # the manager under- or over-filled: either ends the streak. CQTM
            # 2026-12-03 added ~28% to every holding (RGTI +64,386 shares) and
            # the briefing called it a 6-day RGTI selling streak.
            traded = _shares_traded(
                prev.get('shares', 0.0), curr_i.get('shares', 0.0),
                _split_factor(prev.get('shares', 0.0), curr_i.get('shares', 0.0),
                              prev.get('price', 0.0), curr_i.get('price', 0.0)))
            if traded is not None and (traded == 0 or (traded > 0) != (day_delta > 0)):
                break
            if day_delta > 0.001:
                if streak >= 0:
                    streak += 1
                else:
                    break
            elif day_delta < -0.001:
                if streak <= 0:
                    streak -= 1
                else:
                    break
            else:
                break
        if abs(streak) >= 2:
            streaks[key] = streak
    return streaks


def _signals_from(changes: list[dict], streaks: dict[tuple[str, str], int] | None = None, *, limit: int | None = 10) -> dict:
    """
    Compute top buying/selling signals from a precomputed changes list.

    Enriched in review #10 finale: now includes per-fund details, fundCount,
    providerCount, totalWeightDelta, convictionScore, and streak — matching
    what the dashboard's holdings.ts produced. Original fields (ticker, name,
    weightDelta, funds, providers, conviction, direction) are retained for
    backwards-compat with existing API consumers.

    Direction, significance, and conviction are all driven by
    `activeWeightDelta` (price drift removed) rather than raw weight — a stock
    whose weight rose purely because it rallied is not a fund buying it. The
    signal's `weightDelta` therefore reports the ACTIVE total, so its sign
    always agrees with `direction`; the price-inclusive sum is preserved
    alongside as `rawWeightDelta`.
    """
    if streaks is None:
        streaks = {}

    # Resolve each participating fund once, then reuse for rows and scoring.
    fund_aums: dict[str, float | None] = {}
    # Group equity changes by ticker (options live in their own bucket)
    by_ticker: dict[str, dict] = defaultdict(lambda: {
        'name': '', 'sector': '',
        'fundDetails': [],  # list of {fund, weightDelta, currentWeight, type}
    })
    for c in changes:
        if c.get('isOption') or _is_junk_ticker(c['ticker']):
            continue
        # Significance filter — small moves don't count
        threshold = _significance_threshold(c['fund'])
        if abs(c['activeWeightDelta']) < threshold:
            continue
        fund = c['fund']
        if fund not in fund_aums:
            fund_aums[fund] = get_fund_aum(fund)
        aum = fund_aums[fund]
        entry = by_ticker[c['ticker']]
        entry['name'] = c['name'] or entry['name']
        entry['sector'] = c['sector'] or entry['sector']
        entry['fundDetails'].append({
            'fund': c['fund'],
            'provider': FUND_PROVIDERS.get(c['fund'], c['fund']),
            'weightDelta': c['activeWeightDelta'],
            'rawWeightDelta': c['weightDelta'],
            'activeWeightDelta': c['activeWeightDelta'],
            'sharesDelta': c.get('sharesDelta', 0.0),
            'currentWeight': c.get('currentWeight', 0.0),
            'type': c['type'],
            # $B, from get_fund_aum() — lets consumers (dashboard/equity page
            # dollar-exposure estimates) read AUM straight off the signal
            # instead of re-deriving it client-side.
            'aum': aum,
            'aumUsd': round(aum * 1e9) if aum is not None else None,
        })

    signals: list[dict] = []
    for ticker, v in by_ticker.items():
        for direction_label, direction_filter in (('buying', lambda f: f['activeWeightDelta'] > 0),
                                                   ('selling', lambda f: f['activeWeightDelta'] < 0)):
            side_funds = [f for f in v['fundDetails'] if direction_filter(f)]
            if not side_funds:
                continue
            total_wd = sum(f['activeWeightDelta'] for f in side_funds)
            total_raw_wd = sum(f['rawWeightDelta'] for f in side_funds)
            providers = sorted({FUND_PROVIDERS.get(f['fund'], f['fund']) for f in side_funds})
            aum_total = sum(fund_aums[f['fund']] or 0.01 for f in side_funds)
            avg_aum = aum_total / len(side_funds)
            # Streak — max abs streak across funds in this signal
            streak = 0
            for f in side_funds:
                s = streaks.get((f['fund'], ticker), 0)
                if abs(s) > abs(streak):
                    streak = s

            signals.append({
                'ticker': ticker,
                'name': v['name'],
                'sector': v['sector'],
                # Backwards-compatible fields (now drift-adjusted, so the sign
                # always matches `direction`):
                'weightDelta': round(total_wd, 4),
                'funds': [f['fund'] for f in side_funds],
                'providers': providers,
                'conviction': round(abs(total_wd) * aum_total * (1.5 if len(providers) > 1 else 1), 3),
                'direction': direction_label,
                # Enriched fields (review #10):
                'fundDetails': side_funds,
                'fundCount': len(side_funds),
                'providerCount': len(providers),
                'totalWeightDelta': round(total_wd, 4),
                # The price-inclusive move, for anyone who wants to see how much
                # of the weight change was the market rather than the manager.
                'rawWeightDelta': round(total_raw_wd, 4),
                'avgWeightDelta': round(total_wd / len(side_funds), 4),
                'convictionScore': round(len(side_funds) * abs(total_wd) * avg_aum, 4),
                'streak': abs(streak) if abs(streak) >= 2 else None,
            })

    # Two sort modes coexist:
    # - 'conviction' (legacy) is what the existing API consumer sees
    # - 'convictionScore' (new, dashboard-shaped) is the additive richer score
    # We sort by convictionScore since that's what the dashboard uses.
    signals.sort(key=lambda x: -x['convictionScore'])
    # `limit` only truncates the one shared ranking: None returns every signal, in
    # exactly the order the default top-10 is cut from.
    return {
        'buying': [s for s in signals if s['direction'] == 'buying'][:limit],
        'selling': [s for s in signals if s['direction'] == 'selling'][:limit],
    }


def _activity_from(changes: list[dict]) -> dict:
    """
    Bucket changes into accumulating / reducing / optionsActivity, applying
    the per-fund significance threshold. Mirrors getBuyingSelling() from
    holdings.ts.

    "Accumulating" and "reducing" mean the manager traded, so the split is on
    `activeWeightDelta` — a position that merely appreciated is not being
    accumulated. Option rows keep the raw ordering: an option's weight moves
    with its premium, and the drift model (built for equity share counts)
    doesn't describe that meaningfully.
    """
    accumulating: list[dict] = []
    reducing: list[dict] = []
    options_activity: list[dict] = []
    for r in changes:
        if r.get('isOption'):
            # Option contract tickers ("MSTR  261016C00095000") are deliberately
            # junk-shaped, so they must skip the equity junk filter (as
            # _changes_between does). Checking junk first emptied optionsActivity
            # and the briefing's notableOptions entirely.
            options_activity.append(r)
            continue
        if _is_junk_ticker(r['ticker']):
            continue
        if abs(r['activeWeightDelta']) < _significance_threshold(r['fund']):
            continue
        (accumulating if r['activeWeightDelta'] > 0 else reducing).append(r)

    accumulating.sort(key=lambda r: -r['activeWeightDelta'])
    reducing.sort(key=lambda r: r['activeWeightDelta'])
    options_activity.sort(key=lambda r: -abs(r['weightDelta']))
    return {
        'accumulating': accumulating,
        'reducing': reducing,
        'optionsActivity': options_activity,
    }


def _decode_option_signal(record: dict) -> dict | None:
    """Translate a covered call or cash-secured put record into plain English."""
    if not record.get('isOption') or 'optionDetails' not in record:
        return None
    opt = record['optionDetails']
    type_str = (opt.get('type') or '').lower()
    strike = opt.get('strike', 0)
    moneyness = 'OTM (likely)' if record.get('currentWeight', 0) > 0 else 'ATM/ITM'
    if type_str.startswith('p'):
        return {
            'strategy': 'Cash-Secured Put',
            'directionalView': f'Bullish above ${strike}',
            'moneyness': moneyness,
        }
    if type_str.startswith('c'):
        return {
            'strategy': 'Covered Call',
            'directionalView': f'Capping upside at ${strike}',
            'moneyness': moneyness,
        }
    return None


def _briefing_from(
    signals: dict,
    activity: dict,
    streaks: dict[tuple[str, str], int],
    *,
    everything: bool = False,
) -> dict:
    """
    Pre-market briefing: top buys/sells, multi-provider convergence, active
    streaks, notable new options. Mirrors getPreMarketBriefing() from
    holdings.ts.
    """
    buying = signals.get('buying', [])
    selling = signals.get('selling', [])

    cross_fund = sorted(
        [s for s in buying + selling if s.get('providerCount', 0) >= 2],
        key=lambda s: -s.get('convictionScore', 0),
    )
    if not everything:
        cross_fund = cross_fund[:5]

    notable_options: list[dict] = []
    for r in activity.get('optionsActivity', [])[:5]:
        if r.get('type') != 'NEW':
            continue
        sig = _decode_option_signal(r)
        if sig:
            notable_options.append({'record': r, 'signal': sig})

    active_streaks = [
        {
            'fund': fund,
            'ticker': ticker,
            'days': abs(days),
            'direction': 'up' if days > 0 else 'down',
        }
        for (fund, ticker), days in streaks.items()
        if abs(days) >= 3
    ]
    active_streaks.sort(key=lambda s: -s['days'])

    # Brand-new equity positions, biggest dollar bet first. A $124M MRNA entry
    # by CGGO ranked 8th on conviction (one fund, mid-sized AUM) and was
    # invisible on the briefing; a manager going from 0 to a 1% position is the
    # clearest call on the board and deserves its own line.
    notable_entries = sorted(
        [r for r in activity.get('accumulating', []) if r.get('type') == 'NEW'],
        key=lambda r: (-(r.get('positionUsd') or 0), -r.get('currentWeight', 0)),
    )

    # everything=True keeps the full ranked lists (the `limit` slices are cut from
    # these); the default keeps today's 3 / 3 / 5 / 10 / 5.
    return {
        'topBuys': buying if everything else buying[:3],
        'topSells': selling if everything else selling[:3],
        'crossFundConvergence': cross_fund,
        'activeStreaks': active_streaks if everything else active_streaks[:10],
        'notableOptions': notable_options,
        'notableEntries': notable_entries if everything else notable_entries[:5],
    }


def _sector_flow_from(changes: list[dict]) -> dict:
    """Compute sector flow from a precomputed changes list.

    Keys off activeWeightDelta, not raw weightDelta — a sector's weight moves
    when its constituents' prices move, even if nobody traded. This mirrors
    getSectorFlow() in etf-dashboard/lib/holdings.ts, which has always summed
    the active delta; the Python side had drifted to raw weight and was the
    one the dashboard actually rendered.
    """
    sectors: dict[str, float] = defaultdict(float)
    for c in changes:
        if c['sector'] and not _is_junk_ticker(c['ticker']):
            sectors[c['sector']] += c['activeWeightDelta']

    inflows: list[dict] = []
    outflows: list[dict] = []
    for sector, delta in sorted(sectors.items(), key=lambda x: -abs(x[1])):
        if abs(delta) < 0.001:
            continue
        entry = {'sector': sector, 'delta': round(delta, 4)}
        (inflows if delta > 0 else outflows).append(entry)
    return {'inflows': inflows, 'outflows': outflows}


def _divergences_from(changes: list[dict]) -> list[dict]:
    """
    Compute divergences from a precomputed changes list.

    Enriched in review #10: applies the per-fund significance threshold, adds
    name + provider + per-fund weightDelta, and flags `intrashop` when buying
    and selling funds share a provider. The original simple shape (`buying` /
    `selling` as plain fund-name lists) is kept for backwards compat.

    Buy/sell classification uses `activeWeightDelta`. Raw weight actively
    *hides* divergences: a ticker's price move pushes its weight the same
    direction in every fund holding it, so two managers genuinely trading
    against each other can both look like buyers on a green day.
    """
    grouped: dict[str, dict] = defaultdict(lambda: {
        'name': '',
        'buyingFunds': [],
        'sellingFunds': [],
    })
    for c in changes:
        if c.get('isOption') or _is_junk_ticker(c['ticker']):
            continue
        if abs(c['activeWeightDelta']) < _significance_threshold(c['fund']):
            continue
        entry = grouped[c['ticker']]
        entry['name'] = c['name'] or entry['name']
        record = {
            'fund': c['fund'],
            'provider': FUND_PROVIDERS.get(c['fund'], c['fund']),
            'category': c.get('fundCategory', get_fund_category(c['fund'])),
            'weightDelta': c['activeWeightDelta'],
            'rawWeightDelta': c['weightDelta'],
        }
        (entry['buyingFunds'] if c['activeWeightDelta'] > 0 else entry['sellingFunds']).append(record)

    divs: list[dict] = []
    for ticker, d in grouped.items():
        if not d['buyingFunds'] or not d['sellingFunds']:
            continue
        buying_providers = {f['provider'] for f in d['buyingFunds']}
        selling_providers = {f['provider'] for f in d['sellingFunds']}
        intrashop = bool(buying_providers & selling_providers)
        # A "disagreement" between a stock-picker and an option-overlay fund is
        # not a disagreement — one made a call on the company, the other needed
        # something to write contracts against. Flagged rather than dropped so
        # the UI can demote it and an unfiltered API caller still sees it.
        categories = {f['category'] for f in d['buyingFunds'] + d['sellingFunds']}
        divs.append({
            'ticker': ticker,
            'name': d['name'],
            # Backwards-compat plain lists:
            'buying': [f['fund'] for f in d['buyingFunds']],
            'selling': [f['fund'] for f in d['sellingFunds']],
            # Enriched fields:
            'buyingFunds': d['buyingFunds'],
            'sellingFunds': d['sellingFunds'],
            'intrashop': intrashop,
            'crossCategory': len(categories) > 1,
        })

    # Sort: real intra-shop conflicts first, then by total conflict magnitude.
    # crossCategory ones sink — they were auto-expanding the dashboard card.
    def _magnitude(d: dict) -> float:
        return sum(abs(f['weightDelta']) for f in d['buyingFunds'] + d['sellingFunds'])

    divs.sort(key=lambda d: (d['crossCategory'], not d['intrashop'], -_magnitude(d)))
    return divs


# ─── Public wrappers (each still callable standalone) ──────────────
@_memoize_per_snapshot
def get_signals(*, category: str | None = None) -> dict:
    """Top buying/selling signals with conviction scores.

    `category` restricts to 'active-equity' or 'option-income'; None (the
    default) keeps every fund, so existing callers are unaffected.

    Conviction on an option-income fund is not conviction — its equity book is
    collateral for the overlay and churns by design — so the equity world
    passes 'active-equity' here rather than filtering the result afterwards.
    Filtering afterwards would leave convictionScore and totalWeightDelta
    computed over the mixed universe and therefore wrong.
    """
    changes = _filter_by_category(compute_daily_changes(), category)
    streaks = _filter_streaks_by_category(_compute_streaks(), category)
    return _signals_from(changes, streaks)


def get_sector_flow(*, category: str | None = None) -> dict:
    """Sector-level weight changes."""
    return _sector_flow_from(_filter_by_category(compute_daily_changes(), category))


def get_divergences(*, category: str | None = None) -> list[dict]:
    """Cross-fund divergences: same ticker, opposite directions."""
    return _divergences_from(_filter_by_category(compute_daily_changes(), category))


def compute_layering_patterns(window_days: int = 5, min_funds: int = 3,
                              limit: int = 20) -> dict:
    """Cross-fund 'layering': stock-pickers piling into the SAME new name in days.

    A layering pattern is a ticker where >= ``min_funds`` distinct institutional
    funds each opened a BRAND-NEW position (held nothing -> holds it) inside a
    rolling window of ``window_days`` trading days. Daily granularity is the
    whole point: only day-by-day snapshots reveal the *order* funds piled in
    ("ARK Mon -> Corgi Tue -> Avantis Wed") — a quarterly 13F can't.

    Only genuine stock-pickers count (``is_institutional_fund`` — the pure
    option-income books churn equities for their overlay, not from conviction),
    and only equity entries (options excluded). Ranked by a conviction score
    that blends distinct funds, distinct *families* (cross-provider layering is
    the strong signal), and combined AUM.
    """
    window_days = max(2, int(window_days))
    min_funds = max(2, int(min_funds))

    dates = get_available_dates()          # ISO strings, newest-first, trading days
    if len(dates) < 2:
        return {'asOfDate': get_as_of_date(), 'windowDays': window_days,
                'minFunds': min_funds, 'patterns': [], 'total': 0}

    ordered = list(reversed(dates))        # oldest -> newest
    # Scan recent entries so patterns are *active*; read one extra prior snapshot
    # so we can tell "brand new" from "already held" on the earliest scanned day.
    scan_len = min(len(ordered) - 1, max(window_days * 2, 10))
    start = len(ordered) - scan_len        # first index we detect entries ON (needs start-1)

    # Read each needed snapshot once; index maps by trading-day position.
    maps: dict[int, dict] = {}
    metas: dict[int, dict] = {}
    for i in range(start - 1, len(ordered)):
        rows = _read_csv(os.path.join(HISTORY_DIR, f'holdings_{ordered[i]}.csv'))
        maps[i] = _build_map(rows)
        metas[i] = _meta_of(rows)

    def _held(m: dict, fund: str, ticker: str) -> bool:
        row = m.get((fund, ticker))
        return bool(row) and not row.get('option_type') and row.get('weight', 0) > 0

    def _company(row: dict) -> str:
        return ' '.join((row.get('name') or '').upper().split())

    # Collect each fund's FIRST new-entry per ticker within the scan window.
    # events[ticker][fund] = {idx, date, weight, name, sector}
    events: dict[str, dict[str, dict]] = defaultdict(dict)
    for i in range(start, len(ordered)):
        curr, prev = maps[i], maps[i - 1]
        catch_up = catch_up_funds_between(metas[i], metas[i - 1])
        names_before = {(f, _company(r)) for (f, _t), r in prev.items() if _company(r) and not r.get('option_type') and r.get('weight', 0) > 0}
        for (fund, ticker), row in curr.items():
            if row.get('option_type') or row.get('weight', 0) <= 0:
                continue
            if fund in catch_up:
                continue                    # positions since the gap, not new today
            if not ticker or _is_junk_ticker(ticker) or not is_institutional_fund(fund):
                continue
            if _held(prev, fund, ticker):
                continue                    # not new — already held yesterday
            if (fund, _company(row)) in names_before:
                continue                    # same company under another symbol: a rename or a share-class switch
            if fund not in events[ticker]:  # keep the earliest entry in-window
                events[ticker][fund] = {
                    'idx': i, 'date': ordered[i], 'weight': round(row.get('weight', 0), 4),
                    'name': row.get('name', ''), 'sector': row.get('sector', ''),
                }

    patterns: list[dict] = []
    for ticker, per_fund in events.items():
        entries = sorted(per_fund.items(), key=lambda kv: kv[1]['idx'])  # (fund, ev)
        # Slide a window_days-wide window; find the densest distinct-fund cluster.
        best: list = []
        lo = 0
        for hi in range(len(entries)):
            while entries[hi][1]['idx'] - entries[lo][1]['idx'] > window_days - 1:
                lo += 1
            if hi - lo + 1 > len(best):
                best = entries[lo:hi + 1]
        if len(best) < min_funds:
            continue

        funds = [f for f, _ in best]
        providers = sorted({FUND_PROVIDERS.get(f, f) for f in funds})
        fund_aums = [get_fund_aum(f) for f in funds]
        known_aum = sum(aum or 0 for aum in fund_aums)
        consensus_aum = round(known_aum, 3) if all(aum is not None for aum in fund_aums) else None
        first_idx = best[0][1]['idx']
        meta = best[-1][1]                  # freshest entry carries name/sector
        seq = [{
            'fund': f, 'provider': FUND_PROVIDERS.get(f, f),
            'entryDate': ev['date'], 'weight': ev['weight'],
            'positionUsd': estimate_position_usd(f, ev['weight']),
            'aum': get_fund_aum(f), 'aumUsd': get_fund_aum_usd(f),
            'daysIntoLayering': ev['idx'] - first_idx,
        } for f, ev in best]
        # Cross-FAMILY layering (independent shops agreeing) is the strong
        # signal, so distinct providers carry more weight than raw fund count.
        raw = len(funds) + 1.25 * len(providers) + 0.3 * (known_aum ** 0.5)
        patterns.append({
            'ticker': ticker, 'name': meta['name'], 'sector': meta['sector'],
            'distinctFunds': len(funds), 'distinctProviders': len(providers),
            'providers': providers, 'consensusAum': consensus_aum,
            'consensusAumUsd': _sum_known([e['aumUsd'] for e in seq]),
            'positionUsdTotal': _sum_known([e['positionUsd'] for e in seq]),
            'firstEntry': best[0][1]['date'], 'lastEntry': best[-1][1]['date'],
            'entrySequence': seq, '_raw': raw,
        })

    patterns.sort(key=lambda p: p['_raw'], reverse=True)
    total = len(patterns)
    patterns = patterns[:max(1, int(limit))]
    top = patterns[0]['_raw'] if patterns else 1.0
    for p in patterns:
        p['layeringStrength'] = round(100 * p.pop('_raw') / top) if top else 0

    return {'asOfDate': dates[0], 'windowDays': window_days, 'minFunds': min_funds,
            'patterns': patterns, 'total': total}


def get_activity(period: str = 'daily', *, category: str | None = None) -> dict:
    """
    Bucket changes into accumulating / reducing / optionsActivity.
    `period` accepts 'daily' (latest two snapshots), 'weekly' (~7 calendar
    days) or 'monthly' (~30 calendar days).
    """
    if period == 'weekly':
        changes = compute_weekly_changes(include_options=True)
    elif period == 'monthly':
        changes = compute_monthly_changes(include_options=True)
    else:
        changes = compute_daily_changes_with_options()
    return _activity_from(_filter_by_category(changes, category))


@_memoize_per_snapshot
def get_briefing(*, category: str | None = None) -> dict:
    """Pre-market briefing — top moves, multi-provider convergence, streaks, options."""
    changes = _filter_by_category(compute_daily_changes_with_options(), category)
    streaks = _filter_streaks_by_category(_compute_streaks(), category)
    signals = _signals_from([c for c in changes if not c.get('isOption')], streaks)
    activity = _activity_from(changes)
    return _briefing_from(signals, activity, streaks)


# ─── `limit`: the same ranking, cut longer ───────────────────────────────────────
# The default endpoints keep their fixed top-N (and stay byte-identical). A request with
# `limit` is served from ONE full ranked payload per snapshot and category, memoized once
# and shared; each limit is just a slice of it, so different limits never multiply
# compute or memory. Only the default (no limit) is prewarmed.
MAX_LIMIT = 200


@_memoize_per_snapshot(copy_result=False)
def _full_payload_everything(*, category: str | None = None) -> dict:
    """get_full_payload with every signal / briefing list untruncated. Shared: read-only."""
    changes_all = _filter_by_category(compute_daily_changes_with_options(), category)
    changes_eq = [c for c in changes_all if not c.get('isOption')]
    streaks = _filter_streaks_by_category(_compute_streaks(), category)
    signals = _signals_from(changes_eq, streaks, limit=None)
    activity = _activity_from(changes_all)
    return {
        '_meta': {
            'endpoint': '/api/v1/signals',
            'description': 'TickerTrace public API — institutional ETF activity signals.',
            'source': 'FastAPI + FastMCP',
        },
        'asOfDate': get_as_of_date(),
        **comparison_info('daily'),
        'category': category,
        'stats': get_global_stats(changes_eq),
        'signals': signals,
        'changes': changes_eq[:50],
        'sectorFlow': _sector_flow_from(changes_eq),
        'divergences': _divergences_from(changes_eq),
        'briefing': _briefing_from(signals, activity, streaks, everything=True),
        'activity': activity,
        'catchUp': get_catch_up_funds(),
    }


def _slice_briefing(b: dict, limit: int) -> dict:
    return {**b, 'topBuys': b['topBuys'][:limit], 'topSells': b['topSells'][:limit],
            'crossFundConvergence': b['crossFundConvergence'][:limit], 'activeStreaks': b['activeStreaks'][:limit],
            'notableEntries': b.get('notableEntries', [])[:limit]}


def get_full_payload_limited(*, category: str | None = None, limit: int) -> dict:
    """/api/v1/signals with `limit` per list. Same order as the default; `limit` is echoed back."""
    full = _full_payload_everything(category=category)
    return copy.deepcopy({
        **full,
        'limit': limit,
        'signals': {'buying': full['signals']['buying'][:limit], 'selling': full['signals']['selling'][:limit]},
        'briefing': _slice_briefing(full['briefing'], limit),
    })


def get_signals_limited(*, category: str | None = None, limit: int) -> dict:
    full = _full_payload_everything(category=category)['signals']
    return copy.deepcopy({'buying': full['buying'][:limit], 'selling': full['selling'][:limit]})


def get_briefing_limited(*, category: str | None = None, limit: int) -> dict:
    return copy.deepcopy({**_slice_briefing(_full_payload_everything(category=category)['briefing'], limit), 'limit': limit})


_CASH_TYPES = {'cash', 'cash_fx', 'money_market'}
_COMPANY_NAME_RE = re.compile(
    r'\b(COMMON STOCK|INC|CORP|CORPORATION|LTD|PLC|HOLDINGS|BANCORP|FINANCIAL|ADR|CO|COMPANY|GROUP|SA|NV|AG)\b', re.I)


def is_cash_placeholder(ticker: str, name: str) -> bool:
    """A literal CASH/USD/MARGIN ticker is a cash line only when the NAME isn't a
    company: Pathward Financial (a real AVUV stock) trades under the ticker CASH."""
    return (ticker or '').strip().upper() in ('CASH', 'USD', 'MARGIN') and not _COMPANY_NAME_RE.search(name or '')



def _is_company_name(name: str) -> bool:
    """A name that reads as a company or a share class (COMMON STOCK, LTD, INC, PLC, ORD, ADR ...) is never a cash line."""
    return bool(_STOCK_NAME_RE.search(name or '') or _COMPANY_NAME_RE.search(name or ''))


_CASH_WORD_RE = re.compile(r'\bCASH\b', re.I)


def is_cash_name(name: str) -> bool:
    """A cash line by NAME: "CASH", "CASH & OTHER", "CASH EQUIVALENT", "USD CASH" ... The word CASH must be a whole token, never
    the start of a company ("CASHBUILD LTD COMMON STOCK", "EUROCASH", "FirstCash" are stocks), and a company or share-class
    name can never be cash whatever it contains."""
    return not _is_company_name(name) and bool(_CASH_WORD_RE.search(name or ''))


# Money-market / government-obligations FUNDS held as the cash sleeve (FGXXX, FIGXX, AGPXX, CMQXX, Goldman
# FS Treasury Obligations ...). They are funds, not stocks, so they must read as cash everywhere. Names are
# matched with phrases (never a bare "CASH"/"TREASURY"/"FUND": EUROCASH, FirstCash, Treasury Wine Estates and
# the closed-end funds YYY holds are real equities).
_MONEY_MARKET_NAME_RE = re.compile(
    r'(GOVERNMENT|GOVT|GOV|TREASURY|TRSY)\s+OBLIG|MONEY\s+MARKET|\bMMKT\b|\bMM\b|'
    r'(TREASURY|GOVERNMENT|GOVT)\s+(PLUS\s+)?PORTFOLIO|GOVERNMENT\s*(&|AND)\s*AGENCY|'
    r'CENTRAL\s+CASH\s+FUN|LIQUID\s+ASSETS|MONEY\s+FUND', re.I)
_STOCK_NAME_RE = re.compile(r'COMMON STOCK|\bORD\b|\bADR\b|\bETF\b', re.I)


def is_money_market(ticker: str, name: str) -> bool:
    """A money-market / government-obligations fund line (cash), not a stock.

    A known money-market ticker (allowlist, or the 5-letter-XX shape rule above), or a name that says so. A name that reads as a
    common stock never matches, so real companies are not swept up."""
    if _STOCK_NAME_RE.search(name or ''):
        return False
    t = (ticker or '').strip().upper()
    return _is_money_market(t) or bool(_MONEY_MARKET_NAME_RE.search(name or ''))   # ticker rule: the junk-ticker allowlist/shape above


def holding_asset_class(r: dict) -> str:
    """equity | option | cash | treasury | swap | other, from the CSV's own typing.

    holding_type (when the scraper set it) wins; otherwise Security Type / name.
    Cash and treasuries stay IN the book (the website's /holdings hides them, the
    API does not) — this label is how a client tells them apart from stocks.
    """
    if (r.get('Option_Type') or '').strip():
        return 'option'
    ht = (r.get('holding_type') or '').strip().lower()
    st = (r.get('Security Type') or '').strip().lower()
    name = (r.get('Name') or '').lower()
    ticker = (r.get('Ticker') or '').strip().upper()
    if ht == 'swap' or 'swap' in name or 'total return' in name:
        return 'swap'
    if ht == 'treasury' or ticker == 'TBILL' or 'treasury bill' in name or 'treasury note' in name or 'treasury bond' in name:
        return 'treasury'
    if ht in _CASH_TYPES or st in ('cash & equivalent', 'spot fx', 'sweep investment vehicle') \
            or is_cash_placeholder(ticker, r.get('Name') or '') or is_cash_name(r.get('Name') or '') \
            or is_money_market(ticker, r.get('Name') or ''):
        return 'cash'
    if ht in ('', 'equity') and ticker not in ('OTHER', ''):
        return 'equity'
    return 'other'


@functools.lru_cache(maxsize=2)
def _holdings_book(signature: tuple) -> tuple:
    """The enriched latest book, built once per snapshot signature and shared
    (treat as read-only). 20k rows: building it is ~0.5s, slicing a page ~ms."""
    latest = get_latest_holdings()
    as_of = get_as_of_date()
    # Same guarded active Δ the daily changes/signals use: price drift removed,
    # splits excluded, catch-up funds dropped. Position-for-position equal to the
    # website's computeDiff (tests/test_holdings_query.py pins this with a golden).
    active = {(c['fund'], c['ticker']): c['activeWeightDelta']
              for c in compute_daily_changes_with_options()}
    prev_map: dict[tuple[str, str], dict] = {}
    for r in get_previous_holdings():
        key = (r.get('ETF Ticker', ''), _clean_ticker(r.get('Ticker', '')))
        prev_map[key] = {
            'weight': _safe_float(r.get('Weight', '0')),
            'shares': _safe_float(r.get('Share Quantity', '0')),
        }
    # A catch-up fund's delta against the carried rows is the whole gap, not a
    # day: null (unknown), with catchUpSince so clients can say why.
    catch_up = get_catch_up_funds()
    rows: list[dict] = []
    for r in latest:
        fund = r.get('ETF Ticker', '')
        ticker = _clean_ticker(r.get('Ticker', ''))
        weight = _safe_float(r.get('Weight', '0'))
        shares = _safe_float(r.get('Share Quantity', '0'))
        prev = prev_map.get((fund, ticker))
        is_option = bool(r.get('Option_Type'))
        file_date = row_file_date(r)
        caught = fund in catch_up
        rows.append({
            'fund': fund,
            'ticker': ticker,
            'name': r.get('Name', ''),
            'sector': r.get('Sector', '') or _SECTOR_FALLBACK.get(ticker, ''),
            'weight': weight,
            'positionUsd': estimate_position_usd(fund, weight),
            'shares': shares,
            'weightDelta': (None if caught
                            else round(weight - prev['weight'], 4) if prev else 0.0),
            'sharesDelta': (None if caught
                            else round(shares - prev['shares'], 2) if prev else 0.0),
            # Drift-adjusted (manager-attributable) Δ, the figure the website's
            # /holdings Δ Weight column shows. 0.0 = no change; null = catch-up fund.
            'activeWeightDelta': None if caught else active.get((fund, ticker), 0.0),
            **({'catchUpSince': catch_up[fund]} if caught else {}),
            'isOption': is_option,
            'assetClass': holding_asset_class(r),
            'cusip': r.get('CUSIP', ''),
            # ── Added 2026-09-27 (additive; see docs/DATA_QUALITY_2026-09.md) ──
            # `shares` is unchanged: on option rows it is the signed contract
            # count (negative = written), repeated as `contracts` below.
            'marketValue': _nullable_float(r.get('Market Value')),
            'fileDate': file_date,
            'refreshed': row_refreshed(r),
            'stale': is_stale(file_date, as_of),
            # Snapshot DTE straight from the CSV (null on non-options / blank) —
            # not recomputed from today's date, so it matches the issuer file.
            'dte': _nullable_float(r.get('DTE')) if is_option else None,
            **(option_leg_fields(r) if is_option else {
                'underlying': None, 'optionType': None, 'strike': None,
                'expiry': None, 'contracts': None, 'isFlex': None,
            }),
        })
    return as_of, tuple(rows)


# ─── Rotation reports & MWF schedule ─────────────────────────────────────────
# ULTI/ULTY rotation JSON is written nightly by scripts/rotation_tracker.py into the
# same public/data directory the API already mounts read-only, so it is served from
# there verbatim (every field kept) plus two additive freshness fields.

_ROTATION_FUND_RE = re.compile(r'^[A-Za-z0-9]{2,10}$')


def _public_data_dir() -> str:
    return os.path.dirname(HISTORY_DIR)


def list_rotation_funds() -> list[str]:
    try:
        names = os.listdir(_public_data_dir())
    except OSError:
        return []
    return sorted(n[:-len('_rotation.json')].upper() for n in names if n.endswith('_rotation.json'))


def get_rotation_report(fund: str) -> dict | None:
    """The fund's rotation report, unchanged, or None when it has none.

    Added: `stale` (the report's own `asOf` is older than the previous trading
    day relative to the API's snapshot) and `snapshotAsOfDate`. `asOf` itself is
    the report's date, exactly as written."""
    import json
    if not _ROTATION_FUND_RE.match(fund or ''):
        return None
    path = os.path.join(_public_data_dir(), f'{fund.lower()}_rotation.json')
    try:
        with open(path, encoding='utf-8') as f:
            report = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict):
        return None
    as_of = get_as_of_date()
    report['stale'] = is_stale(_iso_date(report.get('asOf')), as_of)
    report['snapshotAsOfDate'] = as_of
    return report


# "MWF Elite": the 12 non-SPY/QQQ symbols approved for Monday/Wednesday/Friday weekly
# options. Mirrors MWF_TICKERS in etf-dashboard/lib/marketHours.ts (a test pins the
# two lists and the holiday sets together).
MWF_TICKERS = ('GLD', 'IBIT', 'SLV', 'TLT', 'AAPL', 'AMZN', 'AVGO', 'GOOGL',
               'META', 'MSFT', 'NVDA', 'TSLA')
_DAY_NAMES = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')


def get_mwf_schedule(now=None) -> dict:
    """Eligible MWF symbols plus the Mon/Wed/Fri expiration calendar in ET.

    Same rules as getMWFExpirationStatus() on the website: today is an
    expiration day on Mon/Wed/Fri unless it is an NYSE holiday; the next one
    is the first later M/W/F (within 14 days) that is not a holiday."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = (now or datetime.now(ZoneInfo('America/New_York'))).astimezone(ZoneInfo('America/New_York'))
    today = et.date()
    is_exp = today.weekday() in (0, 2, 4) and today.isoformat() not in _NYSE_HOLIDAYS
    nxt = None
    for i in range(1, 15):
        d = today + timedelta(days=i)
        if d.weekday() in (0, 2, 4) and d.isoformat() not in _NYSE_HOLIDAYS:
            nxt = d
            break
    return {
        'tickers': list(MWF_TICKERS),
        'excludes': ['SPY', 'QQQ'],
        'expirationWeekdays': ['Monday', 'Wednesday', 'Friday'],
        'timezone': 'America/New_York',
        'today': today.isoformat(),
        'dayName': _DAY_NAMES[today.weekday()],
        'isExpirationDay': is_exp,
        'nextExpirationDay': _DAY_NAMES[nxt.weekday()] if nxt else 'Monday',
        'nextExpirationDate': nxt.isoformat() if nxt else None,
        'holidays': sorted(h for h in _NYSE_HOLIDAYS if h >= today.isoformat()),
    }


HOLDINGS_ASSETS = ('equity', 'option', 'cash', 'treasury', 'swap', 'other')
HOLDINGS_SORTS = ('value', 'weight', 'delta', 'absdelta', 'expiry')
_HOLDINGS_SORT_KEY = {
    'value': lambda r: r['marketValue'],
    'weight': lambda r: r['weight'],
    'delta': lambda r: r['activeWeightDelta'],
    'absdelta': lambda r: abs(r['activeWeightDelta']) if r['activeWeightDelta'] is not None else None,
    'expiry': lambda r: r['expiry'],
}


def query_holdings(*, fund: str | None = None, asset: str | None = None, q: str | None = None,
                   sort: str | None = None, desc: bool = True) -> tuple[str, list[dict]]:
    """Filter + sort the cached book. Returns (asOfDate, rows) — rows are the
    shared cached dicts: callers copy before mutating."""
    # Key = files on disk + the identity of the readers (so a patched reader, as in
    # tests, can never be served another snapshot's cached book).
    sig = (snapshot_signature(2), id(get_latest_holdings), id(get_previous_holdings),
           id(get_as_of_date), id(compute_daily_changes_with_options))
    as_of, book = _holdings_book(sig)
    rows = list(book)
    if fund:
        f = fund.strip().upper()
        rows = [r for r in rows if r['fund'] == f]
    if asset:
        rows = [r for r in rows if r['assetClass'] == asset]
    if q:
        needle = q.strip().lower()
        rows = [r for r in rows if needle in r['ticker'].lower() or needle in (r['name'] or '').lower()
                or needle in (r['underlying'] or '').lower()]
    if sort:
        key = _HOLDINGS_SORT_KEY[sort]
        have = [r for r in rows if key(r) is not None]
        missing = [r for r in rows if key(r) is None]     # blanks always sink to the bottom
        have.sort(key=key, reverse=desc)
        rows = have + missing
    return as_of, rows


def get_all_holdings(fund: str | None = None) -> dict:
    """The book — legacy shape (asOfDate, count, holdings), with activeWeightDelta /
    assetClass / dte per row. `fund` restricts to one fund's full book (rows identical
    to the same rows of the unfiltered call) and adds `fund` to the response."""
    as_of, rows = query_holdings(fund=fund)
    out = {'asOfDate': as_of, **comparison_info('daily', as_of), 'count': len(rows), 'holdings': [dict(r) for r in rows]}
    if fund:
        out['fund'] = fund.upper()
    return out


def get_fund_detail(fund: str) -> dict | None:
    """
    Full detail for a specific fund. Enriched in review #10 with per-holding
    weightDelta/sharesDelta vs. previous day and a recentChanges list.
    """
    latest = get_latest_holdings()
    fund_rows = [r for r in latest if r.get('ETF Ticker') == fund]
    if not fund_rows:
        return None

    # Previous-day map for delta computation
    catch_up = get_catch_up_funds()
    is_catch_up = fund in catch_up
    prev_map: dict[str, dict] = {}
    for r in get_previous_holdings():
        if r.get('ETF Ticker') == fund and not r.get('Option_Type') and not _is_junk_ticker(r.get('Ticker', '')):
            prev_map[_clean_ticker(r.get('Ticker', ''))] = {
                'weight': _safe_float(r.get('Weight', '0')),
                'shares': _safe_float(r.get('Share Quantity', '0')),
            }

    equities = []
    options = []
    others = []  # Treasuries, cash, money-market, swaps: part of the book, not stocks
    for r in fund_rows:
        if r.get('Option_Type', ''):
            options.append(r)
        elif _is_junk_ticker(r.get('Ticker', '')):
            others.append(r)
        elif not _is_junk_ticker(r.get('Ticker', '')):
            ticker = _clean_ticker(r.get('Ticker', ''))
            weight = _safe_float(r.get('Weight', '0'))
            shares = _safe_float(r.get('Share Quantity', '0'))
            prev = prev_map.get(ticker)
            equities.append({
                'ticker': ticker,
                'name': r.get('Name', ''),
                'weight': weight,
                'positionUsd': estimate_position_usd(fund, weight),
                'shares': shares,
                'sector': r.get('Sector', '') or _SECTOR_FALLBACK.get(ticker, ''),
                # Catch-up fund: the delta spans a carried-forward gap — unknown (null).
                'weightDelta': (None if is_catch_up
                                else round(weight - prev['weight'], 4) if prev else 0.0),
                'sharesDelta': (None if is_catch_up
                                else round(shares - prev['shares'], 2) if prev else 0.0),
            })

    equities.sort(key=lambda x: -x['weight'])

    # The rest of the non-option book, so a fund whose stock sleeve is empty
    # (a FLEX-only book of T-bills + cash) still lists every position.
    other_holdings = [{
        'ticker': r.get('Ticker', '').strip(),
        'name': r.get('Name', ''),
        'weight': _safe_float(r.get('Weight', '0')),
        'positionUsd': estimate_position_usd(fund, _safe_float(r.get('Weight', '0'))),
        'shares': _safe_float(r.get('Share Quantity', '0')),
        'assetClass': holding_asset_class(r),
        'marketValue': _nullable_float(r.get('Market Value')),
    } for r in others]
    other_holdings.sort(key=lambda x: -x['weight'])

    # Current option book — the fund's live option positions (type/strike/
    # expiry/underlying). Used by the income-fund Portfolio section.
    option_holdings = []
    for r in options:
        option_holdings.append({
            'ticker': _clean_ticker(r.get('Ticker', '')),
            'name': r.get('Name', ''),
            'weight': _safe_float(r.get('Weight', '0')),
            'positionUsd': estimate_position_usd(fund, _safe_float(r.get('Weight', '0'))),
            'shares': _safe_float(r.get('Share Quantity', '0')),
            'optionType': r.get('Option_Type', ''),
            'underlying': r.get('Underlying_Ticker', ''),
            'strike': _safe_float(r.get('Option_Strike', '0')),
            'expiry': r.get('Option_Expiry', ''),
            # Option analytics — already produced by the scraper, surfaced here
            # for the option-income fund page (ITM/OTM badges, days-to-expiry,
            # distance-to-strike). Nullable: a blank column must not read as a
            # real 0-DTE / at-the-money value.
            'dte': _nullable_float(r.get('DTE')),
            'moneyness': _nullable_float(r.get('Moneyness')),
            'underlyingPrice': _nullable_float(r.get('Underlying_Price')),
            'isFlex': row_is_flex(r),
            'marketValue': _nullable_float(r.get('Market Value')),
        })
    option_holdings.sort(key=lambda x: -abs(x['weight']))

    # Recent changes for this fund — include option activity so the
    # option-income view can show contracts opened/closed, not just equities.
    recent_changes = [c for c in compute_daily_changes_with_options() if c['fund'] == fund]

    # Enrich topHoldings with activeWeightDelta (drift-adjusted) from the
    # changes computation, which already does the per-fund renormalization.
    # Falls back to 0.0 for unchanged positions (no real share move → delta ≈ 0).
    _active_map = {
        c['ticker']: c['activeWeightDelta']
        for c in recent_changes
        if not c.get('isOption')
    }
    for e in equities:
        e['activeWeightDelta'] = None if is_catch_up else _active_map.get(e['ticker'], 0.0)

    # Active accumulation / distribution streaks among this fund's holdings —
    # consecutive-day weight moves of magnitude >= 2 days. Drives the streak
    # tracker on the active-equity fund view.
    fund_streaks = sorted(
        (
            {
                'ticker': tk,
                'days': abs(days),
                'direction': 'up' if days > 0 else 'down',
            }
            for (fd, tk), days in _compute_streaks().items()
            if fd == fund
        ),
        key=lambda s: -s['days'],
    )

    # Net fund flow — change in shares outstanding over the recent window, as a
    # percent of shares outstanding. Shares outstanding move only via
    # creations/redemptions, so this is the fund's organic growth from inflows
    # vs outflows. We deliberately do NOT dollar-value it: the scraper's
    # per-share price is unreliable for several providers, and a bad price
    # produces a wildly wrong dollar figure (a $50M fund showed "+$2.9B").
    # Share counts are clean integer data. None when the provider doesn't
    # report shares outstanding at all (ARK and Avantis don't; option-income
    # and Corgi funds do).
    def _fund_shares_out(rows: list[dict]) -> float | None:
        """Shares outstanding for `fund` — a fund-level field repeated on every
        row; return the first non-blank value seen."""
        for r in rows:
            if r.get('ETF Ticker') != fund:
                continue
            so = _nullable_float(r.get('SharesOutstanding') or r.get('shares_outstanding'))
            if so is not None:
                return so
        return None

    so_now = _fund_shares_out(latest)
    flow = None
    latest_date = _parse_iso(get_as_of_date())
    if so_now is not None and so_now > 0 and latest_date is not None:
        # Compare against the furthest-back snapshot within 7 days that still
        # reports shares outstanding for this fund. The scraper began capturing
        # it only recently, so a 7-day-old file may not have it yet —
        # periodDays reflects the real span actually found.
        for d in get_available_dates()[1:]:
            pd = _parse_iso(d)
            if pd is None:
                continue
            span = (latest_date - pd).days
            if span > 7:
                break
            so_then = _fund_shares_out(
                _read_csv(os.path.join(HISTORY_DIR, f'holdings_{d}.csv'))
            )
            if so_then is not None:
                shares_delta = so_now - so_then
                flow = {
                    'sharesOutstanding': round(so_now, 0),
                    'sharesDelta': round(shares_delta, 0),
                    'flowPct': round((shares_delta / so_now) * 100, 2),
                    'periodDays': span,
                }

    # Option rolls — a contract closed + another opened on the same underlying
    # (same call/put) is the fund rolling its position, e.g. NVDA C200 -> C210.
    # Framed as strategy mechanics, not a buy + a sell.
    roll_groups: dict[tuple[str, str], dict] = defaultdict(lambda: {'closed': [], 'opened': []})
    for c in recent_changes:
        if not c.get('isOption'):
            continue
        od = c.get('optionDetails') or {}
        underlying = od.get('underlying') or ''
        if not underlying:
            continue
        leg = {'strike': od.get('strike', 0.0), 'expiry': od.get('expiry', '')}
        key = (underlying, od.get('type') or '')
        if c['type'] == 'REMOVED':
            roll_groups[key]['closed'].append(leg)
        elif c['type'] == 'NEW':
            roll_groups[key]['opened'].append(leg)
    option_rolls = [
        {
            'underlying': underlying,
            'optionType': otype,
            'closed': grp['closed'],
            'opened': grp['opened'],
        }
        for (underlying, otype), grp in sorted(roll_groups.items())
        if grp['closed'] and grp['opened']
    ]

    return {
        'fund': fund,
        'provider': FUND_PROVIDERS.get(fund, fund),
        'category': get_fund_category(fund),
        'aum': get_fund_aum(fund),
        'aumUsd': get_fund_aum_usd(fund),
        'asOfDate': get_as_of_date(),
        **comparison_info('daily'),
        # Every non-option position (stocks + Treasuries + cash + swaps), so a
        # FLEX-only / T-bill book never reads "0 holdings". Option legs are
        # counted separately in optionsCount.
        'holdingsCount': len(equities) + len(other_holdings),
        'optionsCount': len(options),
        'totalWeight': round(sum(e['weight'] for e in equities) + sum(o['weight'] for o in other_holdings), 2),
        'topHoldings': equities[:20],
        'otherHoldings': other_holdings,
        'optionHoldings': option_holdings,
        'recentChanges': recent_changes,
        'streaks': fund_streaks,
        'flow': flow,
        'optionRolls': option_rolls,
        # The fund's own holdings date — asOfDate is the snapshot (run) date,
        # which a frozen or carried-forward fund doesn't actually match.
        **_fund_freshness(fund_rows),
        'catchUp': is_catch_up,
        'catchUpSince': catch_up.get(fund),
    }


def _fund_freshness(fund_rows: list[dict]) -> dict:
    dates = [fd for fd in (row_file_date(r) for r in fund_rows) if fd]
    holdings_date = max(dates) if dates else None
    flags = [f for f in (row_refreshed(r) for r in fund_rows) if f is not None]
    return {
        'holdingsDate': holdings_date,
        'stale': is_stale(holdings_date),
        'refreshed': (all(flags) if flags else None),
    }


@_memoize_per_snapshot(depth=2, copy_result=False)
def _ticker_snapshot_index(reader=None) -> dict:
    """All cross-fund holders + guarded daily changes, built once per snapshot.

    Latest/previous CSVs, latest AUM and deployed taxonomy are the only inputs.
    Shared internally; get_ticker_detail copies only the requested ticker.
    """
    latest = (reader or get_latest_holdings)()
    as_of = get_as_of_date()
    aums = {f: get_fund_aum(f) for f in {r.get('ETF Ticker', '') for r in latest}}
    matches = defaultdict(list)
    for r in latest:
        for t in {_clean_ticker(r.get('Ticker', '')), r.get('Underlying_Ticker', '')} - {''}:
            matches[t].append(r)
    changes = defaultdict(list)
    for c in compute_daily_changes_with_options():
        keys = {c['ticker']}
        if c.get('isOption'):
            keys.add(c.get('optionDetails', {}).get('underlying', ''))
        for t in keys - {''}:
            changes[t].append(c)
    out = {}
    for ticker, rows in matches.items():
        funds = []
        for r in rows:
            fund = r.get('ETF Ticker', '')
            is_option = bool(r.get('Option_Type'))
            if is_option and option_leg_expired(r, as_of):
                continue
            weight = _safe_float(r.get('Weight', '0'))
            aum = aums.get(fund)
            file_date = row_file_date(r)
            entry = {
                'fund': fund, 'provider': FUND_PROVIDERS.get(fund, fund),
                'weight': weight,
                'positionUsd': round(weight / 100 * round(aum * 1e9)) if aum is not None else None,
                'shares': _safe_float(r.get('Share Quantity', '0')),
                'isOption': is_option, 'aum': aum,
                'aumUsd': round(aum * 1e9) if aum is not None else None,
                'fileDate': file_date, 'stale': is_stale(file_date, as_of),
                'refreshed': row_refreshed(r),
            }
            if is_option:
                entry['optionDetails'] = {
                    'type': r.get('Option_Type', ''),
                    'strike': _safe_float(r.get('Option_Strike', '0')),
                    'expiry': r.get('Option_Expiry', ''), **option_leg_fields(r),
                }
            funds.append(entry)
        funds.sort(key=lambda x: -x['weight'])
        name_src = next((r for r in rows if not r.get('Option_Type')), rows[0])
        out[ticker] = {
            'ticker': ticker, 'name': name_src.get('Name', ''),
            'asOfDate': as_of, **comparison_info('daily', as_of),
            'sector': name_src.get('Sector', '') or _SECTOR_FALLBACK.get(ticker, ''),
            'fundCount': len({f['fund'] for f in funds}), 'holdings': funds,
            'totalWeight': round(sum(f['weight'] for f in funds if not f['isOption']), 4),
            'changes': changes.get(ticker, []),
        }
    return out


def get_ticker_detail(ticker: str) -> dict | None:
    value = _ticker_snapshot_index(get_latest_holdings).get(ticker)
    return copy.deepcopy(value) if value is not None else None


@_with_aum_snapshot
def _blended_weight_for(rows: list[dict], ticker: str, total_aum: float) -> tuple[float, int]:
    """AUM-blended institutional weight of a single ticker in one snapshot.

    Returns (blended_weight_pct, holding_fund_count). Mirrors the per-ticker
    contribution in _blend_institutional but for just one name, so we can walk
    the history cheaply.
    """
    w = 0.0
    funds = 0
    for r in rows:
        if r.get('Option_Type'):
            continue
        fund = r.get('ETF Ticker', '')
        if not is_institutional_fund(fund):
            continue
        aum = get_fund_aum(fund)
        if aum is None or aum <= 0:
            continue
        if _clean_ticker(r.get('Ticker', '')) != ticker:
            continue
        w += _safe_float(r.get('Weight', '0')) * aum / total_aum
        funds += 1
    return w, funds


# --- stock-index disk cache -------------------------------------------------
# _stock_history_index parses ~30 holdings CSVs (1+ GB of transient Python
# objects). It is memoized per process, but a worker that gets OOM-killed
# respawns with a cold memo and every /api/v1/stock/<ticker> then pays the full
# parse again (60-76s measured, which is what the box was dying of). The result
# is a few MB, so persist it next to the SQLite db (api/data is the writable
# mount; the history dir is read-only) and let any worker, old or new, load it
# in milliseconds. The key covers the snapshot signature AND the deployed code,
# so a new CSV or a new release can never read a stale file.
_STOCK_INDEX_DIR = os.environ.get('STOCK_INDEX_CACHE_DIR') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


def _stock_index_disk_path(history_days: int, depth: int) -> str | None:
    try:
        code = f"{os.environ.get('GIT_SHA', 'dev')}:{os.stat(os.path.abspath(__file__)).st_mtime_ns}"
        key = hashlib.sha1(repr((snapshot_signature(depth), history_days, code)).encode()).hexdigest()[:20]
        return os.path.join(_STOCK_INDEX_DIR, f'stock_index_{key}.pkl')
    except OSError:
        return None


def _load_stock_index(path: str | None) -> dict | None:
    if not path:
        return None
    try:
        with open(path, 'rb') as fh:
            value = pickle.load(fh)
        return value if isinstance(value, dict) else None
    except Exception:           # missing, truncated, or from an incompatible build: recompute
        return None


def _save_stock_index(path: str | None, value: dict) -> None:
    """Atomic write (tmp + rename) so a concurrent worker never reads a partial file."""
    if not path:
        return
    try:
        directory = os.path.dirname(path)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix='.stock_index_', suffix='.tmp')
        try:
            with os.fdopen(fd, 'wb') as fh:
                pickle.dump(value, fh, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, path)
        except BaseException:
            try: os.unlink(tmp)
            except OSError: pass
            raise
        for name in os.listdir(directory):          # drop superseded snapshots
            if name.startswith('stock_index_') and name.endswith('.pkl') and os.path.join(directory, name) != path:
                try: os.unlink(os.path.join(directory, name))
                except OSError: pass
    except Exception:           # read-only mount etc.: the in-process memo still works
        pass


def _release_memory() -> None:
    """Hand freed heap back to the OS after a big transient build.

    CPython frees the parsed rows, but glibc keeps the fragmented arenas, so RSS
    stays at the peak and the container creeps toward its memory cap. gc +
    malloc_trim(0) returns it. No-op where libc/malloc_trim is unavailable.
    """
    import gc
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL('libc.so.6').malloc_trim(0)
    except Exception:
        pass


def _stock_signature_depth(history_days: int = 30) -> int:
    # Sparse histories may put the calendar-month baseline outside 30 sessions.
    return max(2, history_days, _changes_signature_depth('monthly'))


@_memoize_per_snapshot(depth=lambda args, kwargs: _stock_signature_depth(
    args[0] if args else kwargs.get('history_days', 30)), copy_result=False)
def _stock_history_index(history_days: int = 30) -> dict:
    """All-ticker series/horizons in one pass per file, no per-row AUM stat.

    Inputs: requested session history, daily and calendar 7/30-day baselines,
    latest fund AUM, fund freshness metadata and deployed institutional rules.
    Results are shared read-only; requests copy their own small payload only.
    """
    dates = get_available_dates()
    if not dates:
        return {}
    depth = min(len(dates), _stock_signature_depth(history_days))
    disk_path = _stock_index_disk_path(history_days, depth)
    on_disk = _load_stock_index(disk_path)
    if on_disk is not None:
        return on_disk
    latest = get_latest_holdings()
    inst_funds = {r.get('ETF Ticker', '') for r in latest
                  if is_institutional_fund(r.get('ETF Ticker', ''))}
    all_funds = inst_funds | set(FUND_AUM)
    aums = {f: get_fund_aum(f) for f in all_funds}
    total_aum = sum(aums.get(f) or 0 for f in inst_funds) or 1.0
    snapshots = {}
    universe = set()
    for date in dates[:depth]:
        # Uncached on purpose: one file is live at a time and dropped as soon as it is
        # reduced to weights. Going through _read_csv pushed 30 files through its
        # 5-slot LRU, which held ~5 parsed books resident forever and evicted the
        # entries every other endpoint relies on.
        rows = latest if date == dates[0] else _read_csv_uncached(os.path.join(HISTORY_DIR, f'holdings_{date}.csv'))
        weights, counts, per_fund = defaultdict(float), defaultdict(int), defaultdict(lambda: defaultdict(float))
        for r in rows:
            if r.get('Option_Type'):
                continue
            fund = r.get('ETF Ticker', '')
            if not is_institutional_fund(fund):
                continue
            # Historic funds absent from today's book still use the deployed fallback.
            if fund not in aums:
                aums[fund] = get_fund_aum(fund)
            aum = aums[fund]
            if aum is None or aum <= 0:
                continue
            ticker = _clean_ticker(r.get('Ticker', ''))
            contribution = _safe_float(r.get('Weight', '0')) * aum / total_aum
            weights[ticker] += contribution
            per_fund[fund][ticker] += contribution
            counts[ticker] += 1
        universe.update(weights)
        snapshots[date] = (weights, counts, per_fund, _fund_meta(rows))

    ordered = list(reversed(dates[:min(history_days, len(dates))]))
    pair_cache = {}
    def pair(current, previous):
        key = (current, previous)
        if key not in pair_cache:
            c, p = snapshots[current], snapshots[previous]
            caught = catch_up_funds_between(c[3], p[3])
            # Subtraction drops exactly the caught funds' contributions on BOTH sides,
            # using the fixed latest AUM denominator, as the institutional endpoints do.
            cw, pw = dict(c[0]), dict(p[0])
            for fund in caught:
                for t, w in c[2].get(fund, {}).items(): cw[t] = cw.get(t, 0) - w
                for t, w in p[2].get(fund, {}).items(): pw[t] = pw.get(t, 0) - w
            pair_cache[key] = (cw, pw, caught)
        return pair_cache[key]

    horizons = {'daily': dates[1] if len(dates) > 1 else dates[0]}
    for period in ('weekly', 'monthly'):
        horizons[period] = dates[min(len(dates), _changes_signature_depth(period)) - 1]
    out = {}
    for ticker in universe:
        history = [(dt, round(snapshots[dt][0].get(ticker, 0.0), 4),
                    snapshots[dt][1].get(ticker, 0)) for dt in ordered]
        # Stitch backward from the real latest exposure. A catch-up jump changes the
        # level, not the daily trading series; earlier levels shift only for tickers
        # whose caught-fund contributions changed. Ordinary series remain byte-identical.
        correction = 0.0
        adjusted = False
        for i in range(len(history) - 1, 0, -1):
            cur_date, prev_date = ordered[i], ordered[i - 1]
            cw, pw, caught = pair(cur_date, prev_date)
            if caught:
                raw_step = snapshots[cur_date][0].get(ticker, 0.0) - snapshots[prev_date][0].get(ticker, 0.0)
                guarded_step = cw.get(ticker, 0.0) - pw.get(ticker, 0.0)
                adjustment = raw_step - guarded_step
                correction += adjustment
                adjusted = adjusted or bool(adjustment)
            if correction:
                history[i - 1] = (prev_date, round(snapshots[prev_date][0].get(ticker, 0.0) + correction, 4),
                                  history[i - 1][2])
        streak = 0
        for i in range(len(history) - 1, 0, -1):
            delta = history[i][1] - history[i - 1][1]
            if delta > 0.001 and streak >= 0: streak += 1
            elif delta < -0.001 and streak <= 0: streak -= 1
            else: break
        cur = round(snapshots[dates[0]][0].get(ticker, 0.0), 4)
        deltas = {}
        raw_deltas = {}
        for period, prev_date in horizons.items():
            cw, pw, caught = pair(dates[0], prev_date)
            # Legacy uses rounded current weight minus unrounded previous weight.
            now = round(cw.get(ticker, 0.0), 4) if caught else cur
            raw_deltas[period] = now - pw.get(ticker, 0.0)
            deltas[period] = round(raw_deltas[period], 4)
        out[ticker] = {'history': tuple(history), 'institutional': {
            'blendedWeight': cur, **deltas,
            'fundCount': snapshots[dates[0]][1].get(ticker, 0),
            'signal': _trend_signal(raw_deltas['monthly'], raw_deltas['weekly'], raw_deltas['daily']),
            'streak': streak if abs(streak) >= 2 else None,
        }}
        if adjusted:
            out[ticker]['historyAdjustedForCatchUp'] = True
    _save_stock_index(disk_path, out)
    snapshots.clear()
    _release_memory()
    return out


def get_stock_detail(ticker: str, history_days: int = 30) -> dict | None:
    ticker = _clean_ticker(ticker)
    base = get_ticker_detail(ticker)
    if not base:
        return None
    value = _stock_history_index(history_days).get(ticker)
    if value is None:
        # Option-only/non-institutional tickers have known zero institutional exposure.
        dates = list(reversed(get_available_dates()[:history_days]))
        value = {'history': [(d, 0.0, 0) for d in dates],
                 'institutional': {'blendedWeight': 0.0, 'daily': 0.0, 'weekly': 0.0,
                    'monthly': 0.0, 'fundCount': 0, 'signal': _trend_signal(0, 0, 0), 'streak': None}}
    details = {'institutional': dict(value['institutional']), 'history': [
        {'date': d, 'blendedWeight': w, 'fundCount': n} for d, w, n in value['history']]}
    details['institutional']['estimatedExposureM'] = round(sum(
        h['weight'] / 100 * (h['aum'] or 0) * 1000 for h in base['holdings']
        if not h['isOption'] and is_institutional_fund(h['fund'])), 1)
    result = {**base, 'institutional': details['institutional'], 'history': details['history']}
    if value.get('historyAdjustedForCatchUp'):
        result['historyAdjustedForCatchUp'] = True
    return result


def get_funds_index(*, category: str | None = None) -> list[dict]:
    """All tracked funds enriched with holdings counts and top holding.

    Powers the /funds index page (HedgeFollow-style "funds we follow" list).
    Based on the funds actually present in the latest snapshot, so delisted
    funds drop off; provider/category/AUM come from the static maps.
    """
    latest = get_latest_holdings()
    by_fund: dict[str, dict] = {}
    for r in latest:
        fund = r.get('ETF Ticker', '')
        if not fund or fund in EXCLUDED_FUNDS:
            continue
        if category and get_fund_category(fund) != category:
            continue
        d = by_fund.setdefault(fund, {'holdings': 0, 'options': 0, 'top': None,
                                      'fileDate': None, 'refreshed': None})
        fd = row_file_date(r)
        if fd and (d['fileDate'] is None or fd > d['fileDate']):
            d['fileDate'] = fd
        rf = row_refreshed(r)
        if rf is not None:
            d['refreshed'] = rf if d['refreshed'] is None else (d['refreshed'] and rf)
        if r.get('Option_Type'):
            d['options'] += 1
            continue
        ticker = _clean_ticker(r.get('Ticker', ''))
        d['holdings'] += 1
        if _is_junk_ticker(ticker):
            continue
        w = _safe_float(r.get('Weight', '0'))
        if d['top'] is None or w > d['top']['weight']:
            d['top'] = {'ticker': ticker, 'weight': round(w, 4)}

    as_of = get_as_of_date()
    out = []
    catch_up = get_catch_up_funds()
    for fund in sorted(by_fund):
        d = by_fund[fund]
        if d['holdings'] == 0 and d['options'] == 0:
            continue
        out.append({
            'fund': fund,
            'provider': FUND_PROVIDERS.get(fund, 'Other'),
            'category': get_fund_category(fund),
            'aum': get_fund_aum(fund),
            'aumUsd': get_fund_aum_usd(fund),
            'holdingsCount': d['holdings'],
            'optionsCount': d['options'],
            'topHolding': d['top'],
            # The fund's own holdings date (not the snapshot date) and whether
            # it is older than the previous trading day. `refreshed` is False
            # when today's fetch failed and yesterday's rows were carried
            # forward; None for snapshots that predate that column.
            'lastHoldingsDate': d['fileDate'],
            'stale': is_stale(d['fileDate'], as_of),
            'refreshed': d['refreshed'],
            'catchUp': fund in catch_up,
            'catchUpSince': catch_up.get(fund),
        })
    return out


def get_tickers_index(limit: int = 100, sort: str = 'funds', *,
                      category: str | None = None) -> list[dict]:
    """Most widely-held underlying tickers across all tracked funds.

    Powers the /stocks index page (HedgeFollow-style "most popular stocks").
    Equities only — options are excluded. `sort` is 'funds' (breadth of
    ownership, default) or 'weight' (total weight summed across funds). Each
    row also carries the net daily weight change, a list of any funds that
    opened a brand-new position today, and the strongest multi-day
    accumulation/distribution streak across any fund holding the ticker.
    """
    latest = get_latest_holdings()
    daily: dict[str, float] = {}
    new_entries: dict[str, list[str]] = {}
    exits: dict[str, list[str]] = {}
    for c in _filter_by_category(compute_daily_changes(), category):
        ticker = c['ticker']
        daily[ticker] = daily.get(ticker, 0.0) + (c.get('activeWeightDelta') or c['weightDelta'])
        if c.get('type') == 'NEW':
            new_entries.setdefault(ticker, []).append(c['fund'])
        elif c.get('type') == 'REMOVED':
            exits.setdefault(ticker, []).append(c['fund'])

    # Per-ticker streak: strongest (by abs value) fund-level streak for each ticker.
    # Positive = buying, negative = selling. None = no streak of 2+ days.
    raw_streaks = _filter_streaks_by_category(_compute_streaks(), category)
    ticker_streaks: dict[str, int] = {}
    for (_, ticker), streak_val in raw_streaks.items():
        if ticker not in ticker_streaks or abs(streak_val) > abs(ticker_streaks[ticker]):
            ticker_streaks[ticker] = streak_val

    agg: dict[str, dict] = {}
    for r in latest:
        if r.get('Option_Type'):
            continue
        fund = r.get('ETF Ticker', '')
        if fund in EXCLUDED_FUNDS:
            continue
        if category and get_fund_category(fund) != category:
            continue
        ticker = _clean_ticker(r.get('Ticker', ''))
        if _is_junk_ticker(ticker):
            continue
        d = agg.setdefault(ticker, {
            'name': r.get('Name', ''), 'sector': r.get('Sector', '') or _SECTOR_FALLBACK.get(ticker, ''),
            'funds': set(), 'providers': set(), 'totalWeight': 0.0,
        })
        d['funds'].add(fund)
        d['providers'].add(FUND_PROVIDERS.get(fund, fund))
        d['totalWeight'] += _safe_float(r.get('Weight', '0'))

    rows = [{
        'ticker': t,
        'name': d['name'],
        'sector': d['sector'],
        'fundCount': len(d['funds']),
        'funds': sorted(d['funds']),
        'distinctProviders': len(d['providers']),
        'totalWeight': round(d['totalWeight'], 4),
        'netChange': round(daily.get(t, 0.0), 4),
        'newEntryFunds': sorted(new_entries.get(t, [])),
        'exitFunds': sorted(exits.get(t, [])),
        'streak': ticker_streaks.get(t),
    } for t, d in agg.items()]

    if sort == 'weight':
        rows.sort(key=lambda x: -x['totalWeight'])
    else:
        rows.sort(key=lambda x: (-x['fundCount'], -x['totalWeight']))
    return rows[:limit]


@_memoize_per_snapshot
def get_full_payload(*, category: str | None = None) -> dict:
    """
    Complete API payload — the single endpoint everything else can be derived from.

    Compute changes (including options) ONCE, derive an equity-only view by
    filtering, then thread both through every downstream computation. (Review
    #14 + #10 finale.)
    """
    changes_all = _filter_by_category(compute_daily_changes_with_options(), category)
    changes_eq = [c for c in changes_all if not c.get('isOption')]
    streaks = _filter_streaks_by_category(_compute_streaks(), category)
    signals = _signals_from(changes_eq, streaks)
    activity = _activity_from(changes_all)
    return {
        '_meta': {
            'endpoint': '/api/v1/signals',
            'description': 'TickerTrace public API — institutional ETF activity signals.',
            'source': 'FastAPI + FastMCP',
        },
        'asOfDate': get_as_of_date(),
        **comparison_info('daily'),
        'category': category,  # null when unfiltered — echoes the applied filter
        'stats': get_global_stats(changes_eq),  # reuse already-computed equity changes
        'signals': signals,
        'changes': changes_eq[:50],
        'sectorFlow': _sector_flow_from(changes_eq),
        'divergences': _divergences_from(changes_eq),
        'briefing': _briefing_from(signals, activity, streaks),
        'activity': activity,
        # fund -> sinceDate: funds whose daily change is withheld because it
        # would span a carried-forward gap (changes are "since <date>", not today).
        'catchUp': get_catch_up_funds(),
    }

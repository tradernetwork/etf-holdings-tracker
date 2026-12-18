"""Leveraged and inverse ETFs mapped to their underlying.

A list ported from mphinance/leveraged-etfs: one long and one short
pick per underlying (the fund with the highest 20-session average daily dollar
volume), plus every other fund on the same underlying. scripts/refresh_leveraged.py
re-prices it nightly from the scrape job; `asOf` is the last bar date. Which funds
exist is curated by hand (new launches are added to the CSVs). Leverage 1.5x or
more either way, so -1x inverse funds are left out, as in the source list.

Files live in etf-dashboard/public/data/leveraged/ (the same read-only mount
the holdings CSVs come from), re-read only when a file changes.
"""
from __future__ import annotations

import csv
import json
import os
import threading
from typing import Optional

from .data import DATA_DIR

LEV_DIR = os.path.join(DATA_DIR, 'leveraged')
MIN_LEVERAGE = 1.5

# Sector/commodity buckets carry a descriptive name, not a ticker. Map the
# ETF people actually type to the bucket so /leveraged/SMH finds SOXL/SOXS.
# Buckets already named by ticker (QQQ, SPY, XBI, KRE, IBB, MU...) need none.
ALIASES = {
    'SMH': 'Semiconductors', 'SOXX': 'Semiconductors', 'SOX': 'Semiconductors',
    'XLK': 'Technology', 'VGT': 'Technology',
    'XLF': 'Financials', 'XLE': 'Energy', 'XLV': 'Health care',
    'XLU': 'Utilities', 'XLP': 'Consumer staples', 'XLY': 'Consumer discretionary',
    'XLI': 'Industrials', 'XLB': 'Materials', 'XLC': 'Communication services',
    'XLRE': 'Real estate', 'IYR': 'Real estate',
    'GDX': 'Gold miners', 'GDXJ': 'Gold miners (junior)',
    'XOP': 'Oil & gas E&P', 'ITB': 'Homebuilders', 'XHB': 'Homebuilders',
    'ITA': 'Defense', 'XAR': 'Defense', 'XRT': 'Retail', 'IYT': 'Transportation',
    'FDN': 'Internet (FDN)', 'MSOS': 'Cannabis (MSOS)', 'JETS': 'Airlines (JETS)',
    'ARKK': 'ARKK / Innovation', 'URA': 'Uranium', 'XPH': 'Pharma',
    'GLD': 'Gold', 'IAU': 'Gold', 'SLV': 'Silver', 'USO': 'Crude oil',
    'UNG': 'Natural gas', 'CPER': 'Copper', 'IBIT': 'BTC', 'ETHA': 'ETH',
    'TLT': '20+yr Treasury', 'IEF': '7-10yr Treasury', 'HYG': 'High yield',
    'EWY': 'South Korea', 'FXI': 'China', 'EWZ': 'Brazil', 'KWEB': 'China internet',
    'INDA': 'India', 'ASHR': 'China A-shares', 'VGK': 'Europe (VGK)',
    'EWJ': 'Japan', 'EWW': 'Mexico', 'EWT': 'Taiwan', 'VIXY': 'VIX futures',
    'IJH': 'Mid cap 400', 'MDY': 'Mid cap 400', 'IJR': 'Small cap 600',
    'IVV': 'SPY', 'VOO': 'SPY', 'QQQM': 'QQQ',
}

_lock = threading.Lock()
_cache: dict = {'sig': None, 'data': None}


def _num(v: str) -> Optional[float]:
    try:
        return float(v) if v not in ('', None) else None
    except ValueError:
        return None


def _fund(sym: str, lev: Optional[float], vol: Optional[float], **extra) -> dict:
    return {'symbol': sym, 'leverage': lev, 'avgDollarVolume20d': vol, **extra}


def _signature() -> tuple:
    sig = []
    for name in ('best_per_underlying.csv', 'all_long_etfs.csv', 'all_inverse_etfs.csv', 'meta.json'):
        p = os.path.join(LEV_DIR, name)
        sig.append(os.stat(p).st_mtime_ns if os.path.exists(p) else None)
    return tuple(sig)


def _read(name: str) -> list[dict]:
    p = os.path.join(LEV_DIR, name)
    if not os.path.exists(p):
        return []
    with open(p, newline='') as f:
        return list(csv.DictReader(f))


def _load() -> dict:
    sig = _signature()
    with _lock:
        if _cache['sig'] == sig and _cache['data'] is not None:
            return _cache['data']

        meta_path = os.path.join(LEV_DIR, 'meta.json')
        meta = {}
        if os.path.exists(meta_path):
            with open(meta_path) as f:
                meta = json.load(f)

        # Every fund, by symbol, with the bucket it tracks.
        funds: dict[str, dict] = {}
        by_bucket: dict[str, dict[str, list]] = {}
        for r in _read('all_long_etfs.csv'):
            lev = _num(r['leverage'])
            if lev is None or lev < MIN_LEVERAGE:
                continue
            f = _fund(r['symbol'], lev, _num(r['avg_dollar_vol_20d']),
                      name=r.get('fund_name') or None, last=_num(r.get('last', '')))
            funds[r['symbol']] = {**f, 'underlying': r['bucket'], 'group': r['group'], 'side': 'long'}
            by_bucket.setdefault(r['bucket'], {'long': [], 'short': []})['long'].append(f)
        for r in _read('all_inverse_etfs.csv'):
            lev = _num(r['leverage'])
            if lev is None or lev > -MIN_LEVERAGE:
                continue
            f = _fund(r['symbol'], lev, _num(r['avg_dollar_vol_20d']),
                      issuer=r.get('issuer') or None, last=_num(r.get('last', '')))
            funds[r['symbol']] = {**f, 'underlying': r['bucket'], 'group': r['group'], 'side': 'short'}
            by_bucket.setdefault(r['bucket'], {'long': [], 'short': []})['short'].append(f)
        for sides in by_bucket.values():
            for lst in sides.values():
                lst.sort(key=lambda f: -(f['avgDollarVolume20d'] or 0))

        rows = []
        for r in _read('best_per_underlying.csv'):
            u = r['underlying']
            long_pick = _fund(r['long_pick'], _num(r['long_leverage']), _num(r['long_avg_dollar_vol_20d'])) if r['long_pick'] else None
            short_pick = _fund(r['short_pick'], _num(r['short_leverage']), _num(r['short_avg_dollar_vol_20d'])) if r['short_pick'] else None
            rows.append({
                'underlying': u,
                'group': r['group'],
                'long': long_pick,
                'short': short_pick,
                'otherLongs': r['long_other_funds'].split() if r['long_other_funds'] else [],
                'otherShorts': r['short_other_funds'].split() if r['short_other_funds'] else [],
            })
        rows.sort(key=lambda x: -max((x['long'] or {}).get('avgDollarVolume20d') or 0,
                                     (x['short'] or {}).get('avgDollarVolume20d') or 0))

        data = {
            'meta': {
                'asOf': meta.get('asOf'),
                'method': meta.get('method'),
                'source': meta.get('source'),
                'thinBelowUsd': meta.get('thinBelowUsd', 5_000_000),
            },
            'rows': rows,
            'byUnderlying': {r['underlying'].upper(): r for r in rows},
            'buckets': by_bucket,
            'funds': funds,
        }
        _cache.update(sig=sig, data=data)
        return data


def list_leveraged(group: Optional[str] = None) -> dict:
    """Every underlying with its long and short pick, biggest volume first."""
    d = _load()
    rows = d['rows']
    if group:
        rows = [r for r in rows if r['group'] == group.lower()]
    return {
        **d['meta'],
        'groups': sorted({r['group'] for r in d['rows']}),
        'count': len(rows),
        'underlyings': rows,
    }


def get_leveraged(ticker: str) -> Optional[dict]:
    """Leveraged/inverse funds on one underlying (or, given a leveraged fund, what it tracks).

    Looks up the ticker as an underlying (MU, QQQ, DRAM), then as an alias
    (SMH -> Semiconductors), then as a leveraged fund itself (MUU -> MU).
    None when nothing matches.
    """
    d = _load()
    t = ticker.upper().strip()
    matched_via = 'underlying'
    key = t if t in d['byUnderlying'] else None
    if key is None and t in ALIASES and ALIASES[t].upper() in d['byUnderlying']:
        key, matched_via = ALIASES[t].upper(), 'alias'
    fund = d['funds'].get(t)
    if key is None and fund is not None and fund['underlying'].upper() in d['byUnderlying']:
        key, matched_via = fund['underlying'].upper(), 'fund'
    if key is None:
        return None
    row = d['byUnderlying'][key]
    sides = d['buckets'].get(row['underlying'], {'long': [], 'short': []})
    return {
        **d['meta'],
        'query': t,
        'matchedVia': matched_via,
        'isLeveragedFund': fund is not None,
        'fund': fund,
        **row,
        'allLongs': sides['long'],
        'allShorts': sides['short'],
    }

#!/usr/bin/env python3
"""Nightly refresh of the leveraged/inverse ETF list's volume and picks.

Re-pulls 20 sessions of daily bars for every fund already on the list
(etf-dashboard/public/data/leveraged/all_long_etfs.csv + all_inverse_etfs.csv),
rewrites avg_shares_20d / avg_dollar_vol_20d / last, re-picks the most traded
long and short fund per underlying into best_per_underlying.csv, and moves
meta.json's asOf to the last bar date.

What it does NOT do: discover newly launched funds. The universe (which funds
exist, their leverage and underlying) is curated by hand; add a row to the
long/inverse CSV and the next run prices and ranks it.

Safety: if fewer than MIN_COVERAGE of the funds come back with bars (Yahoo
outage, rate limit), nothing is written and the old list stays live. A single
fund with no bars keeps its previous numbers. Exits 0 either way: this must
never block the holdings commit in scrape.yml.

Usage: python scripts/refresh_leveraged.py [--dir PATH]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from typing import Callable, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(ROOT, 'etf-dashboard', 'public', 'data', 'leveraged')
SESSIONS = 20
MIN_LEVERAGE = 1.5
MIN_COVERAGE = 0.8

# symbol -> (avg_shares_20d, avg_dollar_vol_20d, last_close), plus the last bar date.
Stats = dict[str, tuple[float, float, float]]
Fetcher = Callable[[list[str]], tuple[Stats, Optional[str]]]

BEST_FIELDS = ['underlying', 'group', 'long_pick', 'long_leverage', 'long_avg_dollar_vol_20d',
               'long_other_funds', 'short_pick', 'short_leverage', 'short_avg_dollar_vol_20d',
               'short_other_funds']


def yfinance_fetch(symbols: list[str]) -> tuple[Stats, Optional[str]]:
    """20-session average share and dollar volume per symbol from Yahoo daily bars."""
    import yfinance as yf

    out: Stats = {}
    last_date: Optional[str] = None
    for i in range(0, len(symbols), 200):
        chunk = symbols[i:i + 200]
        df = yf.download(chunk, period='2mo', interval='1d', progress=False,
                         auto_adjust=False, group_by='ticker', threads=True)
        if df is None or df.empty:
            continue
        for sym in chunk:
            try:
                bars = df[sym] if len(chunk) > 1 else df
                bars = bars.dropna(subset=['Close', 'Volume']).tail(SESSIONS)
            except KeyError:
                continue
            if len(bars) == 0:
                continue
            vol = bars['Volume'].astype(float)
            out[sym] = (float(vol.mean()), float((bars['Close'] * vol).mean()),
                        float(bars['Close'].iloc[-1]))
            d = bars.index[-1].strftime('%Y-%m-%d')
            last_date = max(last_date or d, d)
    return out, last_date


def _read(path: str) -> tuple[list[str], list[dict]]:
    with open(path, newline='') as f:
        r = csv.DictReader(f)
        return list(r.fieldnames or []), list(r)


def _write(path: str, fields: list[str], rows: list[dict]) -> None:
    tmp = path + '.tmp'
    with open(tmp, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator='\n')
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _lev(v) -> str:
    return str(float(v))


def build_best(longs: list[dict], inverses: list[dict], prior_order: list[str]) -> list[dict]:
    """One long + one short pick per underlying, by 20-day dollar volume.

    Keeps the prior file's underlying order (so the diff is just numbers) and
    appends any new underlying at the end.
    """
    buckets: dict[str, dict] = {}
    for r in longs:
        if _f(r['leverage']) >= MIN_LEVERAGE:
            buckets.setdefault(r['bucket'], {'group': r['group'], 'long': [], 'short': []})['long'].append(r)
    for r in inverses:
        if _f(r['leverage']) <= -MIN_LEVERAGE:
            buckets.setdefault(r['bucket'], {'group': r['group'], 'long': [], 'short': []})['short'].append(r)

    order = [u for u in prior_order if u in buckets] + sorted(u for u in buckets if u not in prior_order)
    rows = []
    for u in order:
        b = buckets[u]
        row = {'underlying': u, 'group': b['group']}
        for side in ('long', 'short'):
            funds = sorted(b[side], key=lambda r: -_f(r['avg_dollar_vol_20d']))
            pick = funds[0] if funds else None
            row[f'{side}_pick'] = pick['symbol'] if pick else ''
            row[f'{side}_leverage'] = _lev(pick['leverage']) if pick else ''
            row[f'{side}_avg_dollar_vol_20d'] = pick['avg_dollar_vol_20d'] if pick else ''
            row[f'{side}_other_funds'] = ' '.join(r['symbol'] for r in funds[1:])
        rows.append(row)
    return rows


def refresh(directory: str = DEFAULT_DIR, fetch: Optional[Fetcher] = None) -> bool:
    """Refresh in place. Returns True when the files were rewritten."""
    fetch = fetch or yfinance_fetch  # looked up at call time, so tests can swap it
    long_path = os.path.join(directory, 'all_long_etfs.csv')
    inv_path = os.path.join(directory, 'all_inverse_etfs.csv')
    best_path = os.path.join(directory, 'best_per_underlying.csv')
    meta_path = os.path.join(directory, 'meta.json')

    long_fields, longs = _read(long_path)
    inv_fields, inverses = _read(inv_path)
    symbols = sorted({r['symbol'] for r in longs + inverses})

    try:
        stats, last_date = fetch(symbols)
    except Exception as e:  # network, rate limit, yfinance API change
        print(f'leveraged refresh: fetch failed ({e!r}); keeping the existing list')
        return False

    coverage = len(stats) / len(symbols) if symbols else 0
    if coverage < MIN_COVERAGE or not last_date:
        print(f'leveraged refresh: only {len(stats)}/{len(symbols)} funds priced; keeping the existing list')
        return False

    for r in longs + inverses:
        s = stats.get(r['symbol'])
        if s is None:
            continue  # keep the previous numbers for a fund Yahoo skipped today
        r['avg_shares_20d'] = str(round(s[0], 1))
        r['avg_dollar_vol_20d'] = str(round(s[1], 1))
        r['last'] = str(round(s[2], 2))

    _, prior_best = _read(best_path) if os.path.exists(best_path) else ([], [])
    best = build_best(longs, inverses, [r['underlying'] for r in prior_best])

    _write(long_path, long_fields, longs)
    _write(inv_path, inv_fields, inverses)
    _write(best_path, BEST_FIELDS, best)

    meta = {}
    if os.path.exists(meta_path):
        with open(meta_path) as f:
            meta = json.load(f)
    meta['asOf'] = last_date
    meta['priced'] = len(stats)
    meta['universe'] = len(symbols)
    with open(meta_path, 'w') as f:
        json.dump(meta, f, indent=2)
        f.write('\n')
    missing = len(symbols) - len(stats)
    print(f'leveraged refresh: {len(stats)}/{len(symbols)} funds priced as of {last_date}'
          + (f'; {missing} kept their previous numbers' if missing else ''))
    return True


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--dir', default=DEFAULT_DIR)
    args = ap.parse_args(argv)
    try:
        refresh(args.dir)
    except Exception as e:
        print(f'leveraged refresh: unexpected error ({e!r}); keeping the existing list')
    return 0


if __name__ == '__main__':
    sys.exit(main())

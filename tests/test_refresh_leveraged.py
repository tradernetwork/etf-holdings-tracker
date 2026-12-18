"""Nightly leveraged-list refresh: re-picks by fresh volume, never clobbers on a bad fetch."""
import csv
import json
import os
import shutil
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))
import refresh_leveraged as R  # noqa: E402


@pytest.fixture
def lev_dir(tmp_path):
    d = tmp_path / 'leveraged'
    shutil.copytree(R.DEFAULT_DIR, d)
    return str(d)


def _rows(d, name):
    with open(os.path.join(d, name), newline='') as f:
        return list(csv.DictReader(f))


def _universe(d):
    return sorted({r['symbol'] for r in _rows(d, 'all_long_etfs.csv') + _rows(d, 'all_inverse_etfs.csv')})


def test_rebuild_reproduces_the_published_picks(lev_dir):
    longs, invs, best = (_rows(lev_dir, n) for n in ('all_long_etfs.csv', 'all_inverse_etfs.csv', 'best_per_underlying.csv'))
    assert R.build_best(longs, invs, [r['underlying'] for r in best]) == best


def test_fresh_volume_flips_the_pick_and_moves_as_of(lev_dir):
    syms = _universe(lev_dir)

    def fake(symbols):
        stats = {s: (1000.0, 1000.0, 10.0) for s in symbols}
        stats['MULL'] = (5e7, 9e9, 25.0)  # MULL now out-trades MUU
        return stats, '2026-12-08'

    assert R.refresh(lev_dir, fake) is True
    mu = next(r for r in _rows(lev_dir, 'best_per_underlying.csv') if r['underlying'] == 'MU')
    assert mu['long_pick'] == 'MULL' and 'MUU' in mu['long_other_funds'].split()
    meta = json.load(open(os.path.join(lev_dir, 'meta.json')))
    assert meta['asOf'] == '2026-12-08' and meta['universe'] == len(syms)


def test_a_fund_yahoo_skips_keeps_its_previous_numbers(lev_dir):
    before = next(r for r in _rows(lev_dir, 'all_long_etfs.csv') if r['symbol'] == 'TQQQ')
    R.refresh(lev_dir, lambda s: ({x: (1.0, 1.0, 1.0) for x in s if x != 'TQQQ'}, '2026-12-08'))
    after = next(r for r in _rows(lev_dir, 'all_long_etfs.csv') if r['symbol'] == 'TQQQ')
    assert after == before


@pytest.mark.parametrize('fetch', [
    lambda s: ({x: (1.0, 1.0, 1.0) for x in s[:10]}, '2026-12-08'),  # outage: 10 of ~700 priced
    lambda s: ({}, None),
    lambda s: (_ for _ in ()).throw(ConnectionError('403')),
])
def test_bad_fetch_writes_nothing(lev_dir, fetch):
    snap = {n: open(os.path.join(lev_dir, n)).read() for n in os.listdir(lev_dir)}
    assert R.refresh(lev_dir, fetch) is False
    assert {n: open(os.path.join(lev_dir, n)).read() for n in os.listdir(lev_dir)} == snap


def test_main_never_fails_the_job(lev_dir, monkeypatch):
    monkeypatch.setattr(R, 'yfinance_fetch', lambda s: (_ for _ in ()).throw(RuntimeError('boom')))
    assert R.main(['--dir', lev_dir]) == 0

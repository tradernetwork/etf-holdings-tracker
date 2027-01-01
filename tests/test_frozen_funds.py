"""FROZEN check in scripts/check_freshness.py: a source that stopped moving, whatever its labels say."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    'check_freshness', Path(__file__).resolve().parents[1] / 'scripts' / 'check_freshness.py')
cf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cf)

HEAD = 'ETF Ticker,Ticker,Share Quantity,Market Value,Refreshed\n'


def _days(tmp_path, n, rows):
    for i in range(n):
        (tmp_path / f'holdings_2026-12-{i + 10}.csv').write_text(HEAD + rows(i))


def test_identical_book_is_frozen_even_when_labelled_fresh(tmp_path):
    _days(tmp_path, 5, lambda i: f'ARKW,NVDA,415897,99357793,True\nARKK,NVDA,443823,{60657289 + i},True\n')
    assert cf.frozen_funds(tmp_path, 5) == [('ARKW', '2026-12-10')]


def test_one_moved_session_clears_it(tmp_path):
    _days(tmp_path, 5, lambda i: f'ARKW,NVDA,415897,{99357793 if i < 4 else 42347199},True\n')
    assert cf.frozen_funds(tmp_path, 5) == []


def test_new_removed_or_short_history_is_not_frozen(tmp_path):
    _days(tmp_path, 5, lambda i: 'ULTI,FGXXX,1,1,True\n' if i < 4 else 'SPIN,NVDA,1,1,True\n')
    assert cf.frozen_funds(tmp_path, 5) == []
    assert cf.frozen_funds(tmp_path, 6) == []

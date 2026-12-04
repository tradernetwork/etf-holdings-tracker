"""Streaks must agree with the share count (CQTM, 2026-12-03).

CQTM took a creation basket that added ~28% to every holding; its trade-driven
(active) weight on RGTI was still slightly negative, and the briefing showed a
6-day RGTI *selling* streak on the day the fund bought 64,386 shares."""
import csv
import pytest
from api import data

FIELDS = ['ETF Ticker', 'Ticker', 'Name', 'Weight', 'Share Quantity', 'Market Value',
          'Sector', 'Option_Type', 'Refreshed', 'Source_Date', 'Date']


@pytest.fixture
def history(tmp_path, monkeypatch):
    def build(days):
        # days: newest-first list of (date, {ticker: (weight, shares, price)})
        for day, book in days:
            with (tmp_path / f'holdings_{day}.csv').open('w', newline='') as f:
                w = csv.DictWriter(f, fieldnames=FIELDS, restval='')
                w.writeheader()
                for t, (wt, sh, px) in book.items():
                    w.writerow({'ETF Ticker': 'CQTM', 'Ticker': t, 'Name': t, 'Weight': wt,
                                'Share Quantity': sh, 'Market Value': sh * px, 'Sector': 'X',
                                'Refreshed': 'True', 'Source_Date': day, 'Date': day})
        monkeypatch.setattr(data, 'HISTORY_DIR', str(tmp_path))
        if hasattr(data._read_csv, 'cache_clear'):
            data._read_csv.cache_clear()
        data._available_dates.cache_clear()
    return build


def _streaks():
    return data._compute_streaks.__wrapped__()


def test_weight_falling_while_shares_rise_is_not_a_selling_streak(history):
    # RGTI's weight share slips each day (price lags the rest of the book) while
    # the fund keeps ADDING shares: never a selling streak.
    history([
        ('2026-12-03', {'RGTI': (14.0, 1300, 12.0), 'IONQ': (86.0, 2600, 35.0)}),
        ('2026-12-02', {'RGTI': (15.0, 1200, 12.5), 'IONQ': (85.0, 2400, 35.0)}),
        ('2026-12-01', {'RGTI': (16.0, 1100, 13.0), 'IONQ': (84.0, 2200, 35.0)}),
        ('2026-11-30', {'RGTI': (17.0, 1000, 13.5), 'IONQ': (83.0, 2000, 35.0)}),
    ])
    s = _streaks()
    assert s.get(('CQTM', 'RGTI'), 0) >= 0


def test_flat_share_count_is_drift_not_a_streak(history):
    history([
        ('2026-12-03', {'AAA': (53.0, 1000, 53.0), 'BBB': (47.0, 1000, 47.0)}),
        ('2026-12-02', {'AAA': (52.0, 1000, 52.0), 'BBB': (48.0, 1000, 48.0)}),
        ('2026-12-01', {'AAA': (51.0, 1000, 51.0), 'BBB': (49.0, 1000, 49.0)}),
        ('2026-11-30', {'AAA': (50.0, 1000, 50.0), 'BBB': (50.0, 1000, 50.0)}),
    ])
    assert _streaks() == {}


def test_real_selling_still_streaks(history):
    # The fund sells AAA every day (count falls, weight falls) and adds to BBB.
    history([
        ('2026-12-03', {'AAA': (35.0, 700, 50.0), 'BBB': (65.0, 1300, 50.0)}),
        ('2026-12-02', {'AAA': (40.0, 800, 50.0), 'BBB': (60.0, 1200, 50.0)}),
        ('2026-12-01', {'AAA': (45.0, 900, 50.0), 'BBB': (55.0, 1100, 50.0)}),
        ('2026-11-30', {'AAA': (50.0, 1000, 50.0), 'BBB': (50.0, 1000, 50.0)}),
    ])
    s = _streaks()
    assert s[('CQTM', 'AAA')] == -3
    assert s[('CQTM', 'BBB')] == 3


def test_cash_and_swap_rows_never_streak(history):
    days = []
    for i, day in enumerate(['2026-12-03', '2026-12-02', '2026-12-01', '2026-11-30']):
        k = 3 - i
        days.append((day, {'AAA': (50.0, 1000, 50.0),
                           'Cash&Other': (10.0 + k, 1000 + 100 * k, 1.0),
                           'FGXXX': (10.0 + k, 1000 + 100 * k, 1.0),
                           '218946101-TRS-01/19/28-L': (30.0 - 2 * k, 1000 + 100 * k, 1.0)}))
    history(days)
    s = _streaks()
    assert not any(t != 'AAA' for (_, t) in s), s

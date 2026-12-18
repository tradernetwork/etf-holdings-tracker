import datetime
import importlib.util
import io
import json
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "check_freshness", Path(__file__).resolve().parent.parent / "scripts" / "check_freshness.py")
cf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cf)

ASOF = datetime.date(2026, 10, 9)


def _fake_urlopen(funds, held):
    def _open(url, timeout=0):
        if url.endswith("/api/v1/funds"):
            return io.StringIO(json.dumps({"funds": funds}))
        return io.StringIO(json.dumps({"holdingsDate": held[url.rsplit("/", 1)[1]]}))
    return _open


def test_fund_stuck_for_two_weeks_is_reported(monkeypatch):
    funds = [{"fund": "ARKK", "stale": True}, {"fund": "AVUV", "stale": False}]
    monkeypatch.setattr(cf.urllib.request, "urlopen", _fake_urlopen(funds, {"ARKK": "2026-09-25"}))
    out = cf.stale_funds("http://x", ASOF)
    assert [(n, d) for n, d, _ in out] == [("ARKK", "2026-09-25")]
    assert out[0][2] == 10


def test_briefly_stale_fund_is_tolerated(monkeypatch):
    funds = [{"fund": "ARKK", "stale": True}]
    monkeypatch.setattr(cf.urllib.request, "urlopen", _fake_urlopen(funds, {"ARKK": "2026-10-08"}))
    assert cf.stale_funds("http://x", ASOF) == []


# --- the deadline floor (2026-12-08 false alarm) -----------------------------
# A canary run GitHub fired at 02:59 UTC on Tue 2026-12-08 saw asOfDate=2026-12-04
# and failed it for "2 business days behind". Monday's snapshot was not owed
# until 04:00 UTC, so Friday was correct data and the alarm was wrong.

def _utc(y, m, d, hh, mm=0):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=datetime.timezone.utc)


def test_early_utc_run_before_deadline_owes_previous_session():
    # Mon 2026-12-07 21:59 ET == Tue 2026-12-08 02:59 UTC
    assert cf.due_snapshot(_utc(2026, 12, 8, 2, 59)) == datetime.date(2026, 12, 4)


def test_run_after_deadline_owes_last_session():
    # Tue 2026-12-08 13:19 UTC: Monday's 04:00 deadline has passed.
    assert cf.due_snapshot(_utc(2026, 12, 8, 13, 19)) == datetime.date(2026, 12, 7)


def test_strict_cron_after_deadline_owes_last_session():
    assert cf.due_snapshot(_utc(2026, 12, 8, 4, 17)) == datetime.date(2026, 12, 7)


def test_saturday_run_owes_friday():
    # Sat 2026-12-05 04:17 UTC: Friday's snapshot is due.
    assert cf.due_snapshot(_utc(2026, 12, 5, 4, 17)) == datetime.date(2026, 12, 4)


def test_monday_morning_run_owes_friday_not_saturday():
    assert cf.due_snapshot(_utc(2026, 12, 7, 13, 19)) == datetime.date(2026, 12, 4)

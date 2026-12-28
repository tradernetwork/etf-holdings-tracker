"""State Street daily holdings XLSX (DECO, TEKX, HECO, SPIN)."""
import io
import re
from pathlib import Path

import openpyxl
import pytest

import scrape_avantis
from api.data import FUND_AUM, FUND_PROVIDERS, get_fund_category

ROOT = Path(__file__).resolve().parent.parent
HEADER = ["Name", "Ticker", "Identifier", "SEDOL", "Weight", "Market Value", "Notional Value", "Sector",
          "Shares Held", "Local Currency"]


def _xlsx(as_of="As of 24-Dec-2026", contracts=True, rows=None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Fund Name:", "State Street Test ETF"])
    ws.append(["Ticker Symbol:", "HECO"])
    ws.append(["Holdings:", as_of])
    ws.append([])
    ws.append(HEADER + (["Number of Contracts"] if contracts else []))
    for r in rows if rows is not None else [
        ["MICROSOFT CORP", "MSFT", "594918104", "2588173", 60, 6000.0, "-", "-", 12.0, "USD", "-"],
        ["BERKSHIRE HATHAWAY INC CL B", "BRK.B", "084670702", "2073390", 42, 4200.0, "-", "-", 8.0, "USD", "-"],
        ["US DOLLAR", "-", "999USDZ92", "-", 1.0, 100.0, "-", "-", 100.0, "USD", "-"],
        ["SSI US GOV MONEY MARKET CLASS", "-", "924QSGII3", "-", 1.0, 100.0, "-", "-", 100.0, "USD", "-"],
        ["MICROSOFT CORP JAN27 455 CALL", "MSFT270115C00455000", "ADI3F7MP6", "-", -2, -200.0, "-", "-", -7800.0, "USD", -78.0],
    ]:
        ws.append(r if contracts else r[:-1])
    ws.append([])
    ws.append(["Before investing, consider the funds' investment objectives."])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class _Resp:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        pass


def _fetch(monkeypatch, content, ticker="HECO"):
    monkeypatch.setattr(scrape_avantis, "_http_get", lambda *a, **k: _Resp(content))
    return scrape_avantis.fetch_fund({"ticker": ticker, "type": "ssga"})


@pytest.mark.parametrize("contracts", [True, False])  # SPIN's sheet has no contracts column
def test_rows_cash_and_contract_counts(monkeypatch, contracts):
    df = _fetch(monkeypatch, _xlsx(contracts=contracts))
    assert list(df["Ticker"]) == ["MSFT", "BRK.B", "MSFT270115C00455000"]  # cash, money market, footer dropped
    assert list(df["Share Quantity"]) == [12, 8, -78]  # contracts, not underlying shares

    monkeypatch.setattr(scrape_avantis, "get_underlying_prices", lambda t: {})
    monkeypatch.setattr(scrape_avantis, "RAW_DIR", str(ROOT / ".pytest_cache" / "raw"))
    out = scrape_avantis.process_fund_frame(df, "HECO", "2026-12-28")
    assert set(out["Date"]) == {"2026-12-24"}  # the file's date, not today
    leg = out[out["Option_Type"].notna()].iloc[0]
    assert (leg["Underlying_Ticker"], leg["Option_Strike"], leg["Option_Expiry"], leg["Option_Type"]) == (
        "MSFT", 455.0, "2027-01-15", "Call")
    assert out["Weight"].sum() == pytest.approx(100)


@pytest.mark.parametrize("content", [b"<html>blocked</html>", _xlsx(as_of="n/a"), _xlsx(rows=[])])
def test_bad_file_returns_none(monkeypatch, content):
    # None makes the scraper carry yesterday's rows forward, flagged stale.
    assert _fetch(monkeypatch, content) is None


@pytest.mark.parametrize("fund,category", [
    ("DECO", "active-equity"), ("TEKX", "active-equity"), ("HECO", "option-income"), ("SPIN", "option-income")])
def test_fund_is_registered_everywhere(fund, category):
    assert [f["type"] for f in scrape_avantis.FUNDS if f["ticker"] == fund] == ["ssga"]
    assert FUND_PROVIDERS[fund] == "State Street" and fund in FUND_AUM
    assert get_fund_category(fund) == category
    ts = (ROOT / "etf-dashboard" / "lib" / "providers.ts").read_text(encoding="utf-8")
    assert re.search(rf"\b{fund}: 'State Street'", ts) and "'State Street'," in ts.split("PROVIDER_ORDER")[1]
    scope = (ROOT / "mobile" / "lib" / "discovery" / "scope.ts").read_text(encoding="utf-8")
    ts_income = ts.split("OPTION_INCOME_FUNDS = new Set")[1].split(")")[0]
    app_income = scope.split("OPTION_INCOME_FUNDS: ReadonlySet<string> = new Set(")[1].split(")")[0]
    assert (fund in ts_income) == (fund in app_income) == (category == "option-income")

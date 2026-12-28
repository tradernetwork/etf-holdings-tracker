"""Leveraged/inverse ETF list: lookups, aliases, reverse lookup, endpoints."""
from fastapi.testclient import TestClient

from api import leveraged
from api.server import app

client = TestClient(app)


def test_underlying_lookup_returns_long_and_short_pick():
    r = leveraged.get_leveraged("MU")
    assert r["matchedVia"] == "underlying"
    assert r["long"]["symbol"] == "MUU" and r["long"]["leverage"] == 2.0
    assert r["short"]["symbol"] == "MUZ" and r["short"]["leverage"] == -2.0
    assert {f["symbol"] for f in r["allLongs"]} >= {"MUU", "MULL"}
    assert r["asOf"] >= "2026-11-19"  # re-priced nightly by refresh_leveraged.py


def test_leveraged_fund_resolves_to_what_it_tracks():
    r = leveraged.get_leveraged("muu")
    assert r["matchedVia"] == "fund" and r["isLeveragedFund"]
    assert r["underlying"] == "MU" and r["fund"]["side"] == "long"


def test_sector_alias_and_tracked_fund_bucket():
    assert leveraged.get_leveraged("SMH")["long"]["symbol"] == "SOXL"
    # DRAM is both a tracked TickerTrace fund and a leveraged bucket.
    assert leveraged.get_leveraged("DRAM")["long"]["symbol"] == "RAM"


def test_every_alias_points_at_a_real_bucket():
    by = leveraged._load()["byUnderlying"]
    assert [k for k, v in leveraged.ALIASES.items() if v.upper() not in by] == []


def test_minus_one_x_inverse_funds_are_excluded():
    # AAPD is -1x: the list is 1.5x or more either way, as in the source.
    assert "AAPD" not in leveraged._load()["funds"]
    for r in leveraged.list_leveraged()["underlyings"]:
        if r["short"]:
            assert r["short"]["leverage"] <= -1.5


def test_list_and_group_filter():
    all_ = leveraged.list_leveraged()
    assert all_["count"] == 315
    crypto = leveraged.list_leveraged("crypto")
    assert crypto["count"] > 0 and all(r["group"] == "crypto" for r in crypto["underlyings"])


def test_endpoints():
    r = client.get("/api/v1/leveraged/TSLA")
    assert r.status_code == 200 and r.json()["long"]["symbol"] == "TSLL"
    assert r.headers.get("cache-control") == "public, max-age=300"
    assert client.get("/api/v1/leveraged/ZZZZ").status_code == 404
    assert client.get("/api/v1/leveraged/bad$tk").status_code == 400
    r = client.get("/api/v1/leveraged?group=index")
    assert r.status_code == 200 and r.json()["underlyings"][0]["underlying"] == "QQQ"

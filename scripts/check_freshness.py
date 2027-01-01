#!/usr/bin/env python3
"""
Data-freshness canary.

Two independent checks against the live API's /health:

  DATA   `asOfDate` older than the newest session whose 04:00 UTC delivery
         deadline has elapsed. A normal weekend/Monday never trips it (the
         session is simply not due yet), but a genuine freeze (2026-06-09) does.

  CODE   `commit` behind origin/main by more than MAX_COMMITS_BEHIND. This
         exists because on 2026-09-03 the Vultr box sat FOUR PRs behind for
         hours while asOfDate stayed perfectly current: sync_data.sh hit a
         tracked local edit, correctly refused to force, and logged
         "ff-only merge BLOCKED" into a file nobody reads. Every check was
         green and the fix was not live. Fresh data proves nothing about
         whether the code serving it is current.

  FUNDS  any fund whose own holdings are more than MAX_FUND_LAG business days
         behind `asOfDate`. The scraper carries a failing fund forward so the
         run stays green and global `asOfDate` stays current; on 2026-09-27 all
         six ARK funds went stale that way for two weeks with every check
         above passing.

  FROZEN any fund whose rows (ticker, shares, market value) are identical for
         FROZEN_SESSIONS snapshots in a row, read from the history files in this
         checkout. FUNDS trusts the scraper's own stale label; this does not.
         On 2027-01-01 ARKF, ARKX and ARKW had served abandoned files for months
         labelled as fresh, because ARK renamed the funds and left the old URLs
         online. A live fund's market values move every session.

Usage:
    python3 scripts/check_freshness.py [API_BASE]
    # default API_BASE = https://tickertrace-api-production.up.railway.app
"""
import csv
import datetime
import json
import os
from pathlib import Path
import sys
import urllib.request

# Share the API's NYSE calendar without external dependencies or API calls.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api.data import _is_trading_day

API_BASE = (sys.argv[1] if len(sys.argv) > 1 else "https://tickertrace-api-production.up.railway.app").rstrip("/")
MAX_COMMITS_BEHIND = 5     # alert when the deployed CODE is >5 commits behind main.
                           # The box syncs every 15 min and the nightly scrape commits
                           # on its own, so being 1-2 behind is normal transient lag.
MAX_FUND_LAG = 3           # alert when a fund's own holdings are >3 business days behind
FROZEN_SESSIONS = 5        # identical books in this many snapshots in a row = frozen source
HISTORY_DIR = Path(__file__).resolve().parents[1] / "etf-dashboard/public/data/history"
REPO = "tradernetwork/etf-holdings-tracker"

# The scrape starts at or after 19:50 New York, or overnight for the session that
# just closed (scripts/scrape_schedule.py), so a
# session's snapshot is due by 04:00 UTC the next day: 23:00 EST, midnight EDT.
# Shifting the clock back by DEADLINE_SHIFT puts that deadline at 21:00 on the
# session's own date, which the logic below reads.
DEADLINE_SHIFT = datetime.timedelta(hours=7)


def required_snapshot_date(now: datetime.datetime, *, require_due: bool = False) -> datetime.date | None:
    """The latest session whose 04:00 UTC (next day) delivery deadline has elapsed.

    Strict late-canary runs still enforce yesterday if GitHub delays them past
    midnight. Morning checks retain the existing relaxed business-day rule.
    """
    now = now.astimezone(datetime.timezone.utc) - DEADLINE_SHIFT
    day = now.date()
    after_deadline = now.hour >= 21
    if not require_due:
        return day if after_deadline and _is_trading_day(day.isoformat()) else None
    if not after_deadline:
        day -= datetime.timedelta(days=1)
    while not _is_trading_day(day.isoformat()):
        day -= datetime.timedelta(days=1)
    return day


def business_days_between(start: datetime.date, end: datetime.date) -> int:
    """Count weekdays strictly after `start` up to and including `end`."""
    days, d = 0, start
    while d < end:
        d += datetime.timedelta(days=1)
        if d.weekday() < 5:  # Mon–Fri
            days += 1
    return days

def stale_funds(api_base: str, asof: datetime.date, max_lag: int = MAX_FUND_LAG) -> list[tuple[str, str, int]]:
    """(fund, holdingsDate, lag) for funds carried forward more than `max_lag`
    business days. Inconclusive lookups are skipped, never counted as stale."""
    try:
        with urllib.request.urlopen(f"{api_base}/api/v1/funds", timeout=20) as resp:
            funds = json.load(resp)
        funds = funds["funds"] if isinstance(funds, dict) else funds
    except Exception as e:
        print(f"::warning::Could not list funds for the per-fund check: {e}")
        return []
    out = []
    for f in funds:
        if not f.get("stale"):
            continue
        name = f["fund"]
        try:
            with urllib.request.urlopen(f"{api_base}/api/v1/fund/{name}", timeout=20) as resp:
                held = json.load(resp).get("holdingsDate")
            lag = business_days_between(datetime.date.fromisoformat(held), asof)
        except Exception as e:
            print(f"::warning::Could not read holdingsDate for stale fund {name}: {e}")
            continue
        if lag > max_lag:
            out.append((name, held, lag))
    return out


def frozen_funds(history_dir: Path = HISTORY_DIR, sessions: int = FROZEN_SESSIONS) -> list[tuple[str, str]]:
    """(fund, oldest date checked) for funds in the newest snapshot whose book is
    identical in each of the last `sessions` snapshots, whatever its labels say."""
    files = sorted(Path(history_dir).glob("holdings_????-??-??.csv"))[-sessions:]
    if len(files) < sessions:
        print(f"::warning::Only {len(files)} snapshot(s) in {history_dir}; skipping the frozen-fund check.")
        return []
    books = []
    for path in files:
        book: dict[str, list] = {}
        with open(path, newline="", encoding="utf-8", errors="replace") as f:
            for r in csv.DictReader(f):
                book.setdefault(r.get("ETF Ticker", ""), []).append(
                    (r.get("Ticker"), r.get("Share Quantity"), r.get("Market Value")))
        books.append({fund: sorted(rows, key=repr) for fund, rows in book.items()})
    since = files[0].stem[-10:]
    return [(fund, since) for fund, rows in sorted(books[-1].items())
            if fund and all(b.get(fund) == rows for b in books[:-1])]


def due_snapshot(now: datetime.datetime) -> datetime.date | None:
    """The newest session whose 04:00 UTC delivery deadline has elapsed.

    This is the single floor the canary measures against, at both crons. The
    relaxed morning run used to fall back to a raw business-day count from
    `today(UTC)`, which counts a session that is not due yet: a run that GitHub
    fires at ~03:00 UTC on a Tuesday sees Friday's data and calls it 2 business
    days stale, when Monday's snapshot is not owed until 04:00 UTC. The
    false alarm is silent-by-design's opposite (it emails about a healthy
    system), so the lag branch is gone and the deadline rule is the only rule.
    """
    return required_snapshot_date(now, require_due=True)


def main() -> int:
    url = f"{API_BASE}/health"
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            payload = json.load(resp)
    except Exception as e:
        print(f"::error::Freshness canary could not reach {url}: {e}")
        return 1

    asof_str = payload.get("asOfDate")
    if not asof_str:
        print(f"::error::/health returned no asOfDate: {payload}")
        return 1

    asof = datetime.date.fromisoformat(asof_str)
    now = datetime.datetime.now(datetime.timezone.utc)
    today = now.date()
    lag = business_days_between(asof, today)
    print(f"Live API: {API_BASE} | asOfDate={asof} | today(UTC)={today} | business-day lag={lag}")

    failed = False
    due = due_snapshot(now)
    if due is not None and asof < due:
        print(f"::error::MISSED DAILY SNAPSHOT — expected at least {due} by 04:00 UTC the next day; "
              f"live API still serves {asof}. Check scheduled scrape delivery, failed runs "
              "and sync_data.sh. Dispatch scrape.yml manually if today's run is missing.")
        failed = True
    else:
        print("✅ Data is fresh.")

    stale = stale_funds(API_BASE, asof)
    if stale:
        listing = ", ".join(f"{n} (holdings {d}, {lag} bd behind)" for n, d, lag in stale)
        print(f"::error::STALE FUNDS — {len(stale)} fund(s) carried forward >{MAX_FUND_LAG} "
              f"business days while the global asOfDate is current: {listing}. "
              f"The scraper's per-fund fetch is failing silently; read the scrape run's "
              f"'Funds not refreshed' warning and 'Error processing' log lines.")
        failed = True
    else:
        print("✅ No fund stuck on old holdings.")

    frozen = frozen_funds()
    if frozen:
        print(f"::error::FROZEN FUNDS — identical holdings and market values since at least "
              f"{frozen[0][1]}: {', '.join(f for f, _ in frozen)}. The issuer probably renamed or moved "
              f"its file, or closed the fund. Compare the source URL's own date with today.")
        failed = True
    else:
        print("✅ No fund serving a frozen book.")

    if check_code_drift(payload.get("commit")):
        failed = True

    return 1 if failed else 0


def check_code_drift(commit: str | None) -> bool:
    """True if the DEPLOYED COMMIT is too far behind main. Never fails the run
    on an inconclusive answer — an unreachable GitHub API or an image built
    before GIT_SHA existed is not evidence of a freeze."""
    if not commit or commit == "unknown":
        print("::warning::/health reports no commit — the image predates GIT_SHA, "
              "or sync_data.sh did not pass it. Code drift cannot be checked.")
        return False

    url = f"https://api.github.com/repos/{REPO}/compare/{commit}...main"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            # compare/BASE...MAIN returns ahead_by = commits main has that BASE
            # does not, which is exactly "how far behind is the deployed build".
            # behind_by is the mirror (commits BASE has that main lacks) and is
            # always 0 for a deployed ancestor, so reading it made STALE CODE
            # unreachable: on 2026-12-08 the box sat on dad4b53 with the canary
            # fix unmerged and the check still printed "0 commit(s) behind".
            behind = json.load(resp).get("ahead_by")
    except Exception as e:
        print(f"::warning::Could not compare deployed commit against main: {e}")
        return False

    if behind is None:
        print("::warning::GitHub compare returned no ahead_by; skipping drift check.")
        return False

    print(f"Deployed commit {commit[:8]} is {behind} commit(s) behind main.")
    if behind > MAX_COMMITS_BEHIND:
        print(f"::error::STALE CODE — the box is running a build {behind} commits behind "
              f"main while its data looks current. Check sync_data.sh's log on the box: "
              f"tail /var/log/tickertrace-sync.log — an 'ff-only merge BLOCKED' line means "
              f"a tracked local edit is stopping the pull.")
        return True

    print("✅ Deployed code is current.")
    return False

if __name__ == "__main__":
    sys.exit(main())

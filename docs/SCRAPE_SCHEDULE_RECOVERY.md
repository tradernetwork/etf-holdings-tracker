# Missing scheduled scrape: October 12, 2026

## What the evidence says

- GitHub reports `scrape.yml` state **active** (workflow ID 238316184).
- The latest 30 `schedule` runs cover every weekday from August 31 through
  October 9. No weekday was skipped in that interval; October 5 ran but failed.
  Recent starts: October 6 18:16, October 7 18:48, October 8 18:46,
  October 9 18:16 UTC, despite a configured 12:00 UTC trigger.
- No scheduled run existed for October 12 at investigation time. Manual run
  [38304673872](https://github.com/tradernetwork/etf-holdings-tracker/actions/runs/38304673872)
  started at 20:30:32 UTC and succeeded.
- No October 12 edit changed `scrape.yml`. Its latest substantive change was
  July 22, making the CBOE scanner non-fatal. No name/trigger/YAML regression
  explains the absence.
- GitHub documents that schedule events can be delayed and even dropped during
  high load, particularly at the start of the hour:
  [official scheduling documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
  A dropped/delayed scheduler event is the likely explanation, not a proven
  internal GitHub root cause. There is no failed run or scheduler diagnostic
  that distinguishes a permanently dropped event from a very late one.

## Small recovery and alarm, no new secrets

The primary now requests **18:17 UTC** and the backup **20:37 UTC**, weekdays.
Both avoid the busy hour boundary. The primary deliberately preserves the
observed ~18:00 collection window: moving an effective afternoon scrape to
12:00 could capture older provider files. October 9's committed snapshot had
89 funds with Source_Date October 9, three October 8, and six frozen September
25 ARK books. The October 12 manual snapshot has all 98 dated October 12.
Those observations do NOT prove that a noon scrape would capture the same data.

A workflow concurrency group prevents overlapping scrapes from racing the
commit; it does not cancel an active run. A cheap preflight checks current main
AFTER entering that group, rather than the event-time commit. Scheduled runs
skip the expensive scrape if the session's nonempty snapshot already exists;
manual dispatch bypasses the check, allowing issuer retries on an existing day.
The archive and commit use the SAME preflight date. It is New York's date, so
Monday's delayed backup starting Tuesday 02:37 UTC still writes Monday, rather
than poisoning Tuesday's guard with an overnight file. Delays extending into a
new New York calendar day cannot be assigned to the original nominal cron date
because GitHub does not supply that nominal date; the deadline canary is the
alarm for that case.

The canary retains its relaxed morning check, moves that minute to 13:19, and
adds one **21:17 UTC** check. After 21:00 on a market day, serving yesterday's
snapshot is a failure even though the old one-business-day tolerance accepted
it. The late workflow sets `REQUIRE_DAILY_SNAPSHOT=1`: if GitHub delivers it
past midnight, it still checks the most recent elapsed 21:00 deadline. NYSE
holidays/weekends use the API's shared calendar and do not create false alarms.
The single late workflow fails loudly with a `MISSED DAILY SNAPSHOT` annotation;
notification email follows the repository user's existing Actions notification
settings. No outbound email service or new notification credentials are added.
Existing morning freeze/per-fund/code checks remain intact.

## Limits and operational response

**This reduces risk; it is not an independent scheduling guarantee.** The
primary, backup and canary still depend on GitHub's scheduler. Any of them can
be delayed or dropped, and a delayed backup can arrive after the alarm. If all
are dropped, GitHub cannot announce its own absence.

A truly independent recovery path would need a Vultr timer and a narrowly
scoped Actions-dispatch credential on the box (rotation, storage and dispatch
rate limits), or an external monitor. This PR avoids that new operational
surface. If missed schedules recur, use that independent timer/monitor next.

On the deadline alarm, inspect scrape runs; dispatch `scrape.yml` manually if
missing/failed. If a current committed snapshot exists but the API is behind,
inspect `sync_data.sh` instead. A committed daily snapshot is not proof every
issuer refreshed; the existing per-fund freshness alarm remains necessary.

Tests cover backup/manual behavior, empty files, Monday's deadline, delayed
canary execution, weekends/holidays, UTC-midnight dating, and live-canary exit
status for stale/current data. YAML parsing and the full Python suite validate
this change; the workflow is not dispatched from this PR.

# Evening window: November 19, 2026

## What changed since October

GitHub now starts the scheduled scrape 5 to 7.5 hours after the requested time.
The 18:17 UTC primary started at 23:26 UTC on November 10 and at 01:52 UTC on
November 17. From November 10 on the backup arrived after it every day and skipped.

That delay moved the scrape across the time issuers swap their files. Per-fund
file dates for each snapshot, by the New York time the scrape started:

| Snapshot | Scrape start (New York) | Funds with the next session's file |
|---|---|---|
| Nov 6 | 18:12 | 0 of 148 |
| Nov 10 | 18:26 | 16 of 150 |
| Nov 12 | 18:40 | 0 of 150 |
| Nov 18 | 19:26 | 88 of 150 |
| Nov 11 | 19:47 | 94 of 150 |
| Nov 17 | 19:58 | 94 of 150 |
| Nov 16 | 20:52 | 94 of 150 |

A snapshot taken before the swap holds the previous close under today's date.
One taken after holds today's close. The November 12 snapshot repeated what
November 11 already had for 94 funds, so that day's diff was flat and the next
late scrape carried two days of trades.

## The fix

`scrape.yml` requests a start every 30 minutes from 14:17 UTC to 04:47 UTC.
`scripts/scrape_schedule.py` lets a scheduled run scrape only at or after 19:50
New York, and only when the session has no snapshot yet. Whichever run GitHub
starts first inside that window does the work. The rest exit in the preflight.
Manual dispatch still bypasses both checks.

The deadline canary moves with it: the strict check is requested at 04:17 UTC
and expects the previous New York evening's snapshot by 04:00 UTC.

## What this gives up

The October note kept an afternoon collection on purpose. This drops it. The
snapshot dated D now arrives in the evening of D and holds D's close, about 17
hours fresher than an afternoon scrape of the same label. No scheduled run has
published before 17:30 New York since October 16, so no consumer loses a time
it had.

Still true (see "Late issuers" below for the 19:50 caveat): every trigger depends on GitHub's scheduler. A run that starts after
New York midnight skips, because it belongs to no session. If no run starts
between 19:50 and midnight the day is missed and the 04:17 UTC canary fails.
Dispatch `scrape.yml` by hand in that case.

# After-midnight starts: November 27, 2026

## What broke

From November 24 GitHub started every scheduled scrape either before 19:50
New York (17:59, 18:06, 18:29) or after New York midnight (00:04, 00:41,
03:29, 03:43). The November 19 guard accepted only 19:50 to midnight, so every
run exited in the preflight with `before 19:50 New York; skip` and reported
success. No snapshot was committed for November 24, 25 or 26 (26 was
Thanksgiving). TraderMatrix's `etf_holdings_history` stopped at November 23,
and its nightly sync reported success too, because there was nothing new to load.

## The fix

The issuers' files hold session D's close from D 19:50 until the next trading
day's swap starts, around 18:10. So `scripts/scrape_schedule.py` now dates a
run with the last trading session whose 19:50 rollover has passed (NYSE
calendar from `api/data.py`, the same one the canary uses) and scrapes it if
that snapshot is missing. A run at 00:04 New York writes the session that just
closed instead of skipping. Only the swap itself, 18:00 to 19:50 on a trading
day, skips. A holiday evening scrapes nothing new, because the last session has
not changed.

Sessions that were missed cannot be recovered: by the time a run starts, the
issuers have published a newer file.

# Late issuers: December 4, 2026

## What broke

"The issuers' files hold session D's close from 19:50" was true for 94 of 150
funds, not all of them. YieldMax, Global X and about 50 others replace their
file after 22:30 New York. The 2026-12-03 snapshot was taken before that: 53
live funds still served the exact file the 12-02 snapshot already held (same
`Source_Date`), every one marked `Refreshed=True`. Their 12-03 diff was flat and
their 12-04 diff would carry two sessions of trades as one, which
`_catch_up_funds` did not catch because it only guards `Refreshed=False` rows.
TraderMatrix noticed it as wrong ADD/TRIM signals and a print-attribution
window one day early for next-session-dated issuers.

## The fix

1. **The data says so.** `scrape_avantis.mark_unchanged_files` compares each
   freshly fetched fund's `Source_Date` with the previous snapshot's. A fund
   whose file has not moved is marked `Refreshed=False` as a whole, exactly
   like a carried-forward fund, so it is not written to SQLite and the next
   fresh day is dropped from daily changes as a catch-up. Only the issuer's own
   date is compared, never date arithmetic, because issuers date files
   differently (next session, close date, calendar day).
2. **The scrape tries again.** The scraper writes
   `etf-dashboard/public/data/scrape_status.json` (snapshot, attempt times, and
   each stale fund's real date). The preflight re-scrapes a committed session
   while it still has stale funds, at most `MAX_ATTEMPTS` (4) runs,
   `RETRY_SPACING` (55 min) apart, which reaches past 22:45 New York from a
   19:50 start. A fund stuck on one file for more than `FROZEN_AFTER` (5 days,
   e.g. EGGQ/EGGS/EGGY on 2026-11-12) is a broken page, not a late one, and
   does not trigger retries.
3. **A retry never loses data.** A fund that was fresh on an earlier attempt
   and fails on the retry keeps the earlier attempt's rows
   (`same_day_fresh_rows`) instead of falling back to the previous session.

The snapshot file for a session can therefore be rewritten up to three times
in one evening. Consumers that load `holdings_<date>.csv` must upsert by date,
not skip a date they have already seen.

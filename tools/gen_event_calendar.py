"""Write ``bot/data/event_calendar.yaml``: the bundled high-impact event calendar (SPEC §5, §8.3).

Every date below was read from the publisher's own page on 2026-10-03:

* FOMC (statement 14:00 New York, second day):
  https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
* US CPI (08:30 New York): https://www.bls.gov/schedule/news_release/cpi.htm
* US Employment Situation (08:30 New York): https://www.bls.gov/schedule/news_release/empsit.htm
* ECB (decision 14:15 Frankfurt, second day):
  https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html
* Bank of England (12:00 London): https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates
* Bank of Japan (second day; the release minute is not fixed, so the event covers 11:00-14:00
  Tokyo): https://www.boj.or.jp/en/mopo/mpmsche_minu/index.htm
* BLS 2027 (both releases, read 2026-12-23): https://www.bls.gov/schedule/2027/home.htm
* RBI MPC 2026-27 (decision about 10:00 Mumbai on the last day; covers 10:00-11:00):
  https://www.rbi.org.in/scripts/BS_PressReleaseDisplay.aspx?prid=62422
* India Union Budget: customarily 1 February at 11:00 Mumbai; **not yet announced for 2027**
  (marked VERIFY).

The announcement times are the publishers' customary ones; a moved time is still covered by the
default blackout (30 minutes before, 15 after) only if it moves by less than that.  Re-run this
tool and ship the file with every release; ``valid_until`` is the end of the published schedules
(December 2027).  The RBI has not published its 2027-28 dates, so from 1 April 2027 the Indian
exchanges are blacked out until someone adds them here: unknown dates never mean "no event".

    python tools/gen_event_calendar.py            # writes the file
    python tools/gen_event_calendar.py --check    # fails if the file differs (used by the tests)
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

OUT = Path(__file__).resolve().parents[1] / "bot" / "data" / "event_calendar.yaml"
SINCE = date(2026, 10, 3)  # events before this are not shipped
VALID_UNTIL = date(2027, 12, 31)

US = ["XNYS", "XNAS", "ARCX", "XASE", "BATS", "XCME", "XCBO", "FOREX", "CRYPTO"]
EU = ["XETR", "XPAR", "FOREX"]
UK = ["XLON", "FOREX"]
JP = ["XTKS", "FOREX"]
IN = ["XNSE", "XBOM", "XMCX", "FOREX"]
IN_EQ = ["XNSE", "XBOM", "XMCX"]

NY, FRA, LON = ZoneInfo("America/New_York"), ZoneInfo("Europe/Berlin"), ZoneInfo("Europe/London")
TYO, BOM = ZoneInfo("Asia/Tokyo"), ZoneInfo("Asia/Kolkata")

READ = "(read 2026-10-03)"
FED = f"federalreserve.gov FOMC calendar {READ}"
BLS_CPI = f"bls.gov CPI release schedule {READ}"
BLS_EMP = f"bls.gov Employment Situation schedule {READ}"
BLS_2027 = "bls.gov/schedule/2027 (read 2026-12-23)"
NO_RBI = "rbi.org.in has not published the 2027-28 MPC schedule (checked 2026-12-23)"
ECB = f"ecb.europa.eu Governing Council calendar {READ}"
BOE = f"bankofengland.co.uk upcoming MPC dates {READ}"
BOJ = f"boj.or.jp MPM schedule {READ}; release minute not fixed"
RBI = f"rbi.org.in press release 2025-2026/2306 {READ}"
BUDGET = "customary date; the Government of India has not announced the 2027 date yet"

# name, category, local dates, local time, zone, markets, duration (minutes), source
SCHEDULES: list[tuple[str, str, str, time, ZoneInfo, list[str], int, str]] = [
    (
        "FOMC decision",
        "central_bank",
        "2026-01-28 2026-03-18 2026-04-29 2026-06-17 2026-07-29 2026-09-16 2026-10-28 2026-12-09 "
        "2027-01-27 2027-03-17 2027-04-28 2027-06-09 2027-07-28 2027-09-15 2027-10-27 2027-12-08",
        time(14, 0), NY, US, 0, FED,
    ),
    ("US CPI", "inflation", "2026-10-14 2026-11-10 2026-12-10", time(8, 30), NY, US, 0, BLS_CPI),
    (
        "US CPI",
        "inflation",
        "2027-01-13 2027-02-11 2027-03-10 2027-04-13 2027-05-12 2027-06-10 2027-07-14 2027-08-11 "
        "2027-09-14 2027-10-14 2027-11-10 2027-12-10",
        time(8, 30), NY, US, 0, BLS_2027,
    ),
    (
        "US Employment Situation",
        "employment",
        "2027-01-08 2027-02-05 2027-03-05 2027-04-02 2027-05-07 2027-06-04 2027-07-02 2027-08-06 "
        "2027-09-03 2027-10-08 2027-11-05 2027-12-03",
        time(8, 30), NY, US, 0, BLS_2027,
    ),
    (
        "US Employment Situation",
        "employment",
        "2026-10-02 2026-11-06 2026-12-04",
        time(8, 30), NY, US, 0, BLS_EMP,
    ),
    (
        "ECB monetary policy decision",
        "central_bank",
        "2026-10-29 2026-12-17 2027-02-04 2027-03-18 2027-04-29 2027-06-10 2027-07-22 2027-09-09 "
        "2027-10-28 2027-12-16",
        time(14, 15), FRA, EU, 0, ECB,
    ),
    (
        "Bank of England MPC announcement",
        "central_bank",
        "2026-11-05 2026-12-17 2027-02-04 2027-03-18 2027-04-29 2027-06-17 2027-07-29 2027-09-16 "
        "2027-11-04 2027-12-16",
        time(12, 0), LON, UK, 0, BOE,
    ),
    (
        "Bank of Japan monetary policy decision",
        "central_bank",
        "2026-10-30 2026-12-18 2027-01-22 2027-03-18 2027-04-28 2027-06-11 2027-07-22 2027-09-22 "
        "2027-10-29 2027-12-17",
        time(11, 0), TYO, JP, 180, BOJ,
    ),
    (
        "RBI MPC decision",
        "central_bank",
        "2026-10-07 2026-12-04 2027-02-05",
        time(10, 0), BOM, IN, 60, RBI,
    ),
    (
        "India Union Budget (VERIFY: date not yet announced)",
        "budget",
        "2027-02-01",
        time(11, 0), BOM, IN_EQ, 240, BUDGET,
    ),
    (
        "Indian trading paused: RBI 2027-28 dates are not in this calendar yet",
        "central_bank",
        "2027-04-01",
        time(0, 0), BOM, IN_EQ, 275 * 24 * 60, NO_RBI,
    ),
]  # fmt: skip


def build() -> str:
    rows = [
        (date.fromisoformat(d), name, cat, at, zone, markets, dur, src)
        for name, cat, days, at, zone, markets, dur, src in SCHEDULES
        for d in days.split()
    ]
    items = []
    for day, name, cat, at, zone, markets, dur, src in sorted(rows, key=lambda r: (r[0], r[3])):
        if day < SINCE:
            continue
        ts = datetime.combine(day, at, zone).astimezone(UTC)
        item: dict[str, object] = {
            "name": name,
            "category": cat,
            "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "impact": 3,
            "markets": sorted(markets),
            "source": src,
        }
        if dur:
            item["duration_minutes"] = dur
        items.append(item)
    header = (
        "# GENERATED by tools/gen_event_calendar.py from the publishers' schedules:\n"
        "# edit the tool, not this file.  High-impact events for the blackout; times in UTC.\n"
    )
    data = {"valid_until": VALID_UNTIL.isoformat(), "events": items}
    return header + yaml.safe_dump(data, sort_keys=False, width=200)


def main(argv: list[str]) -> int:
    text = build()
    if "--check" in argv:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            print(f"{OUT} is out of date: run python tools/gen_event_calendar.py")
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    count = len(text.split("- name:")) - 1
    print(f"wrote {OUT} ({count} events, valid until {VALID_UNTIL})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

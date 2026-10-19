#!/usr/bin/env python3
"""EVENTS block for the pre-market brief (2026-10-18, Ian: "go" on removing recurring data gaps).

Every brief used to carry "futures not verified / macro figures not captured / print date
unverified" lines and spend one Alpha Vantage EARNINGS_CALENDAR call per fund per day. This
prints, for the held names, the next earnings date (Yahoo, via the platform's venv yfinance,
cached fleet-wide once a day) and the scheduled macro prints (BLS release calendar and the
FOMC schedule, hard-coded with their sources) for the next --days days.

    python3 ops/event_calendar.py --held CBRS,GOOGL,JPM [--days 14] [--refresh]

round_context.py runs it on PRE-MARKET BRIEF rounds and prints the lines verbatim. It never
raises: any failure degrades to a line that says so. Yahoo dates for unconfirmed prints are
ranges; those are marked (est) and the brief confirms them from the company only when the
name is within 3 sessions of the date.

REFRESH THE MACRO TABLE when it runs out (it ends with the Jan 2027 FOMC): BLS schedule
https://www.bls.gov/schedule/2026/MM_sched_list.htm ; FOMC https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
"""
import argparse, datetime, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, ".event_calendar_cache.json")
VENV_PY = os.path.join(os.path.dirname(HERE), ".venv", "bin", "python")

# (date, time ET, label, weight)  weight: MAJOR prints move the tape; minor are context.
# Sources: BLS 2026 release schedule (Oct/Nov/Dec lists, fetched 2026-10-18); FOMC calendar.
MACRO = [
    ("2026-10-20", "10:00", "State Employment and Unemployment (Sep)", "minor"),
    ("2026-10-21", "10:00", "Usual Weekly Earnings Q3", "minor"),
    ("2026-10-28", "14:00", "FOMC decision (no SEP; statement 14:00, presser 14:30)", "MAJOR"),
    ("2026-10-30", "08:30", "Employment Cost Index Q3", "minor"),
    ("2026-11-03", "10:00", "JOLTS (Sep)", "minor"),
    ("2026-11-06", "08:30", "Employment Situation (Oct) - jobs report", "MAJOR"),
    ("2026-11-10", "08:30", "CPI (Oct) + Real Earnings", "MAJOR"),
    ("2026-11-13", "08:30", "PPI (Oct)", "MAJOR"),
    ("2026-11-17", "08:30", "Import/Export Price Indexes (Oct)", "minor"),
    ("2026-11-26", "",      "NYSE closed - Thanksgiving", "MAJOR"),
    ("2026-11-27", "13:00", "NYSE early close 13:00 ET", "MAJOR"),
    ("2026-12-01", "10:00", "JOLTS (Oct)", "minor"),
    ("2026-12-04", "08:30", "Employment Situation (Nov) - jobs report", "MAJOR"),
    ("2026-12-09", "14:00", "FOMC decision (with SEP / dot plot; presser 14:30)", "MAJOR"),
    ("2026-12-10", "08:30", "CPI (Nov) + Real Earnings", "MAJOR"),
    ("2026-12-15", "08:30", "PPI (Nov)", "MAJOR"),
    ("2026-12-17", "08:30", "Import/Export Price Indexes (Nov)", "minor"),
    ("2026-12-24", "13:00", "NYSE early close 13:00 ET", "MAJOR"),
    ("2026-12-25", "",      "NYSE closed - Christmas", "MAJOR"),
    ("2027-01-01", "",      "NYSE closed - New Year", "MAJOR"),
    ("2027-01-27", "14:00", "FOMC decision (tentative schedule)", "MAJOR"),
]
MACRO_ENDS = "2027-01-27"


def _load_cache():
    try:
        return json.load(open(CACHE))
    except Exception:
        return {}


def _save_cache(c):
    tmp = CACHE + ".tmp"
    json.dump(c, open(tmp, "w"), indent=0)
    os.replace(tmp, CACHE)


def _yahoo_dates(tickers):
    """{ticker: [iso dates]} via yfinance; raises if yfinance is missing."""
    import yfinance as yf  # only in the platform venv
    out = {}
    for t in tickers:
        try:
            cal = yf.Ticker(t).calendar
            ds = cal.get("Earnings Date") if isinstance(cal, dict) else None
            out[t] = sorted({d.isoformat() if hasattr(d, "isoformat") else str(d)[:10] for d in (ds or [])})
        except Exception as e:
            out[t] = ["ERR:" + str(e)[:40]]
    return out


def earnings(tickers, today, refresh=False):
    """Cached per calendar day; refetches only tickers the cache lacks. Returns (dates, note)."""
    tickers = sorted({t.upper() for t in tickers if t})
    c = _load_cache()
    if c.get("day") != today or refresh:
        c = {"day": today, "earnings": {}}
    have = c.get("earnings", {})
    missing = [t for t in tickers if t not in have]
    note = ""
    if missing:
        try:
            have.update(_yahoo_dates(missing))
            c["earnings"] = have
            _save_cache(c)
        except Exception as e:
            note = "earnings dates unavailable for %s (%s)" % (",".join(missing), str(e)[:60])
    return {t: have.get(t) for t in tickers}, note


def lines(held, today=None, days=14):
    today = today or datetime.date.today().isoformat()
    d0 = datetime.date.fromisoformat(today)
    d1 = d0 + datetime.timedelta(days=days)
    out = ["EVENTS (next %d days; earnings dates from Yahoo, macro from the BLS/Fed schedules):" % days]
    ed, note = earnings(held, today)
    rows = []   # (date, text)
    for d, tm, label, w in MACRO:
        dd = datetime.date.fromisoformat(d)
        if d0 <= dd <= d1:
            rows.append((d, "%s%s %s" % ("" if w == "MAJOR" else "(minor) ", (tm + " ET") if tm else "all day", label)))
    unknown, later, est, past = [], [], [], []
    for t, ds in ed.items():
        if not ds or any(str(x).startswith("ERR") for x in ds):
            unknown.append(t); continue
        first = datetime.date.fromisoformat(ds[0])
        tag = " (est, Yahoo range %s..%s)" % (ds[0][5:], ds[-1][5:]) if len(ds) > 1 else ""
        if d0 <= first <= d1:
            rows.append((ds[0], "%s earnings%s" % (t, tag)))
            if tag:
                est.append(t)
        elif first > d1:
            later.append("%s %s" % (t, ds[0][5:]))
        else:
            past.append("%s %s" % (t, ds[-1][5:]))
    rows.sort()
    for d, text in rows:
        dd = datetime.date.fromisoformat(d)
        when = "TODAY" if dd == d0 else dd.strftime("%b %d %a")
        out.append("  %-10s %s" % (when, text))
    if not rows:
        out.append("  none in the window")
    if later:
        out.append("  later: " + ", ".join(later))
    if past:
        out.append("  already reported (last date Yahoo shows): " + ", ".join(past))
    if unknown:
        out.append("  no Yahoo date: " + ", ".join(unknown) + " - confirm from the company IR page if a print is plausible this window")
    if est:
        out.append("  (est) dates are Yahoo ranges: confirm from the company only when within 3 sessions")
    if note:
        out.append("  " + note)
    if d1.isoformat() > MACRO_ENDS:
        out.append("  MACRO TABLE ENDS %s - refresh ops/event_calendar.py from the BLS/Fed schedules" % MACRO_ENDS)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--held", default="", help="comma-separated tickers")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--today", help="testing: YYYY-MM-DD")
    ap.add_argument("--refresh", action="store_true", help="drop today's cache and refetch")
    a = ap.parse_args()
    held = [t for t in a.held.split(",") if t.strip()]
    if a.refresh:
        try:
            os.remove(CACHE)
        except OSError:
            pass
    for ln in lines(held, a.today, a.days):
        print(ln)


if __name__ == "__main__":
    main()

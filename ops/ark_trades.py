#!/usr/bin/env python3
"""ARK Invest daily trade disclosures for the pre-market brief (2026-10-16, audit item).

Source: arkfunds.io, an unofficial JSON mirror of ARK's own daily Trade Notification
(the PDF/CSV ARK emails after each close). One HTTPS call per ETF, no scraping, no search
credits. The briefs used to hunt for this through news trackers that were paywalled or
missing on about half the days.

  ark_trades.py [--held NVDA,TSM,...] [--days 3] [--max 25]

Prints the most recent disclosure day found in the window, trades on HELD names first and
flagged, then the largest other trades by ETF weight. Prints one line saying so if the
source is unreachable, so a brief never spends a search on it.
"""
import argparse, datetime, json, sys, urllib.request

ETFS = ("ARKK", "ARKW", "ARKG", "ARKQ", "ARKF", "ARKX")
URL = "https://arkfunds.io/api/v1/etf/trades?symbol=%s&date_from=%s"


def fetch(days):
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    trades, errors = [], []
    for etf in ETFS:
        try:
            req = urllib.request.Request(URL % (etf, since), headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Safari/537.36",
                "Accept": "application/json"})   # the mirror 403s a bare urllib UA
            with urllib.request.urlopen(req, timeout=12) as r:
                d = json.load(r)
            for t in d.get("trades") or []:
                t["etf"] = etf
                trades.append(t)
        except Exception as e:
            errors.append("%s: %s" % (etf, str(e)[:60]))
    return trades, errors


def summary(held=(), days=3, limit=25):
    held = {h.strip().upper() for h in held if h.strip()}
    trades, errors = fetch(days)
    if not trades:
        return ["ARK TRADES: unavailable (%s) - say so in the brief, do not search for them"
                % ("; ".join(errors) if errors else "no disclosures in the last %d days" % days)]
    day = max(t["date"] for t in trades)
    day_trades = [t for t in trades if t["date"] == day]
    out = ["ARK TRADES for %s (ARK's own daily disclosure via arkfunds.io; %d trades across %s):"
           % (day, len(day_trades), "/".join(sorted({t["etf"] for t in day_trades})))]
    def line(t, flag=""):
        return "  %s%-4s %-5s %-6s %9s sh  %5.2f%% of %s  %s" % (
            flag, t["etf"], t["direction"].upper(), t.get("ticker") or "?", "{:,}".format(int(t.get("shares") or 0)),
            float(t.get("etf_percent") or 0), t["etf"], (t.get("company") or "")[:34])
    on_held = [t for t in day_trades if (t.get("ticker") or "").upper() in held]
    rest = [t for t in day_trades if t not in on_held]
    if held:
        out.append("  HELD NAMES: " + (", ".join(sorted({t["ticker"] for t in on_held})) if on_held else "none traded"))
    for t in sorted(on_held, key=lambda t: -float(t.get("etf_percent") or 0)):
        out.append(line(t, "* "))
    rest.sort(key=lambda t: -float(t.get("etf_percent") or 0))
    for t in rest[: max(0, limit - len(on_held))]:
        out.append(line(t, "  "))
    if len(rest) > limit - len(on_held):
        out.append("  (+%d smaller trades not shown)" % (len(rest) - (limit - len(on_held))))
    if errors:
        out.append("  (partial: %s)" % "; ".join(errors))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--held", default="")
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--max", type=int, default=25)
    a = ap.parse_args()
    print("\n".join(summary(a.held.split(","), a.days, a.max)))


if __name__ == "__main__":
    main()

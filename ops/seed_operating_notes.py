#!/usr/bin/env python3
"""Seed OPERATING NOTES for the four active funds (2026-10-16 evening, Ian: do them all).
Facts only - each checked against code (ops/, app.py) or the Oct 16 journal/lessons; no judgement rules.
Writes <out>/notes-<fund>.md; `--apply` then runs memwrite.py notes <fund> --from <file>."""
import os, subprocess, sys

V = "(verified 2026-10-16)"
ACCOUNT = {"ai": "AI Trader", "bold": "Bold AI Trader", "cruise": "Cruise AI Trader", "rocket": "Rocket AI Trader"}
LABEL = {"ai": "AI Fund / BALANCED", "bold": "Bold AI Fund / AMBITIOUS", "cruise": "Cruise AI Fund / COMFORT", "rocket": "Rocket AI Fund / RISK_TAKER"}
STAGE = {"ai": ".ai-fund-tmp/ with an aifund_ prefix", "bold": "the round outputs folder with a bold_ prefix",
         "cruise": "the round outputs folder with a cruise_ prefix", "rocket": "the round outputs folder with a rocket_ prefix"}


def common(k):
    return [
        "PLATFORM: platform quote (/api/quote/T) is the price of record. Trade: curl POST /api/trade. Journal body max 5000 chars (app.py): draft to a file, wc -c, curl --data-binary @file. Since Oct 16 previous_close is pinned per ET day, so the day P/L field no longer flips. " + V,
        "MASSIVE: /v2/aggs/ticker/X/prev and /v2/reference/news work; snapshot, gainers/losers, intraday aggs, futures = 403 on this plan, never retry. /prev at 16:05 ET is still the prior bar. News lags 1-3 h: empty = feed lag, not no-news; match the tickers field. " + V,
        "ALPHA VANTAGE (shared key, 5/day, sequential): GLOBAL_QUOTE is the prior-day bar in-session, same-day by ~16:40 ET - check latestDay. NEWS_SENTIMENT, REALTIME_BULK_QUOTES, TOP_GAINERS_LOSERS unusable; EARNINGS_CALENDAR horizon=3month and NATURAL_GAS daily work. " + V,
        "ARK: brief rounds get an ARK TRADES block from round_context (ARK's own daily files via ops/ark_trades.py, held names flagged). Never search or scrape for ARK trades; if the block says unavailable, say so. " + V,
        "COMMODITIES: OilPriceAPI is dead. Crude and gas come from ops/commodity.py (cached, keyless); on STALE or DATA GAP cite a live blog and record the gap. " + V,
        "NOTIFY: ops/notify.py %s /tmp/notify-%s.json retries 502/503/504 and non-quota 429 (2/5/10 s); a LINE monthly-quota 429 is final, never retry. Mail sends are serialised across funds by a lock; each call appends to ops/notify_results.jsonl - read it before any re-send. " % (k, k) + V,
        "MEMORY FILE: cap 50000 B. memwrite.py %s replace|append|lessons|notes|check; lessons REFUSES over 8 bullets / 400 B / 3200 B, notes over 300 B / 3000 B or untagged. condense_memory.py %s --days 3 --per-ticker 1 --apply never touches this block or lessons. " % (k, k) + V,
        "HISTORY: history.py %s --find 'EXACT TITLE' returns same-day entries; --journal-id and --date can miss same-day rows (id None). Fallback: curl GET /api/journal?account=%s&limit=N parsed with python3 - never conclude an entry is missing. " % (k, ACCOUNT[k].replace(" ", "%20")) + V,
        "STAGING: /tmp is shared by the parallel funds - only the prompt-named notify json goes there. Stage journal bodies in %s; check the first line reads %s before posting and before every send. " % (STAGE[k], LABEL[k]) + V,
        "WRAP SOURCES: the index line is the platform SPY mark (matched the retro GLOBAL_QUOTE within 1 bp 11 times running). Index-close or same-afternoon macro searches return stale pages. Live blog: Yahoo, else TheStreet; CNBC often empty. " + V,
    ]


EXTRA = {
    "ai": [],
    "bold": ["SEARCH: Bright Data search_engine is unreliable and WebSearch can be unavailable - plan on one search. AV spend: CONGRESS_TRADES, EARNINGS_CALENDAR, IPO_CALENDAR, first action of the pre-market round. " + V],
    "cruise": ["PEERS: settle an EMS sector move with one curl of platform quotes for SANM and CLS beside JBL (Oct 14: JBL -7.5, SANM -8.2, CLS -9.5) before a wrap says peers unchecked. " + V],
    "rocket": ["AR DATA: AR's commodity leg is Henry Hub gas, not oil - AV NATURAL_GAS daily (first two rows) and Massive UNG /prev once per brief; intraday and wrap read ops/commodity.py first. Massive news: ticker=X, parse as CSV (csv.DictReader). " + V],
}


def main():
    out = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "."
    apply = "--apply" in sys.argv
    for k in ("ai", "bold", "cruise", "rocket"):
        notes = ["- " + n for n in common(k) + EXTRA[k]]
        body = "\n".join(notes)
        sizes = [len(n.encode()) for n in notes]
        print("%-7s %d notes, %d bytes, max note %d" % (k, len(notes), len(body.encode()), max(sizes)))
        bad = [i for i, s in enumerate(sizes, 1) if s > 300]
        if bad or len(body.encode()) > 3000:
            print("   OVER CAP: notes", bad, "total", len(body.encode()))
        p = os.path.join(out, "notes-%s.md" % k)
        open(p, "w", encoding="utf-8").write(body + "\n")
        if apply:
            r = subprocess.run(["python3", os.path.expanduser("~/dev/stock-agent/ops/memwrite.py"), "notes", k, "--from", p],
                               capture_output=True, text=True)
            print((r.stdout + r.stderr).strip())


if __name__ == "__main__":
    main()

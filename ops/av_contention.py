#!/usr/bin/env python3
"""Is the shared Alpha Vantage key actually being exhausted?

Counts, per fund per day, the Alpha Vantage tool CALLS made and the responses
that came back as a rate-limit / quota notice. Only tool_use and tool_result
blocks are read - the prompts name Alpha Vantage and its limits in plain text,
so any substring search over the raw transcript reports contention on every
round whether or not it happened.

Usage: python3 ops/av_contention.py [--days 10]
"""
import argparse, collections, glob, json, os, re, time

BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))

# The Alpha Vantage connector does NOT always appear as mcp__Alpha_Vantage_*.
# In the scheduled runs it is exposed under a UUID server name
# (mcp__d4b885c4-...__IPO_CALENDAR), so match on the ENDPOINT name too.
AV_ENDPOINTS = {
    "IPO_CALENDAR", "CONGRESS_TRADES", "NATURAL_GAS", "NEWS_SENTIMENT",
    "GLOBAL_QUOTE", "EARNINGS_CALENDAR", "INSIDER_TRANSACTIONS", "WTI", "BRENT",
    "COMPANY_OVERVIEW", "TOP_GAINERS_LOSERS", "INSTITUTIONAL_HOLDINGS",
    "REALTIME_BULK_QUOTES", "TREASURY_YIELD", "CPI", "FEDERAL_FUNDS_RATE",
    "ALL_COMMODITIES", "COPPER", "ALUMINUM", "MARKET_STATUS", "ETF_PROFILE",
    "EARNINGS", "DIVIDENDS", "SPLITS", "BALANCE_SHEET", "CASH_FLOW",
    "INCOME_STATEMENT", "SYMBOL_SEARCH", "RSI", "SMA", "EMA", "MACD", "VWAP",
}


def is_av(name):
    if "Alpha_Vantage" in name:
        return True
    return name.rsplit("__", 1)[-1] in AV_ENDPOINTS


LIMIT_PAT = re.compile(
    r"(rate limit|standard api rate|premium plan|higher api call|"
    r"thank you for using alpha vantage|api call frequency|25 requests per day|"
    r"quota|too many requests)", re.I)


def task_of(p):
    sk = os.path.join(p, "uploads", "SKILL.md")
    if not os.path.isfile(sk):
        return None
    for ln in open(sk, errors="ignore").readlines()[:6]:
        if ln.startswith("name:"):
            return ln.split(":", 1)[1].strip()
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    a = ap.parse_args()
    cut = time.time() - a.days * 86400
    agg = collections.defaultdict(lambda: [0, 0, 0])  # calls, limited, empty
    first_min = collections.defaultdict(list)
    for root in BASE:
        for d in os.listdir(root):
            p = os.path.join(root, d)
            t = task_of(p)
            if not t or not t.startswith("ai-trading"):
                continue
            try:
                st = os.stat(p).st_mtime
            except OSError:
                continue
            if st < cut:
                continue
            day = time.strftime("%Y-%m-%d", time.localtime(st))
            ids = {}
            for f in glob.glob(p + "/.claude/projects/*/*.jsonl"):
                for ln in open(f, errors="ignore"):
                    if "tool_use" not in ln and "tool_result" not in ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    for b in (o.get("message") or {}).get("content") or []:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "tool_use" and is_av(b.get("name", "")):
                            agg[(day, t)][0] += 1
                            ids[b.get("id")] = True
                            first_min[(day, t)].append(time.strftime("%H:%M", time.localtime(st)))
                        elif b.get("type") == "tool_result" and ids.get(b.get("tool_use_id")):
                            txt = b.get("content")
                            if isinstance(txt, list):
                                txt = " ".join(x.get("text", "") for x in txt if isinstance(x, dict))
                            txt = str(txt)
                            if LIMIT_PAT.search(txt):
                                agg[(day, t)][1] += 1
                            elif len(txt.strip()) < 40:
                                agg[(day, t)][2] += 1
    print("%-11s %-20s %7s %10s %8s" % ("day", "task", "AV calls", "rate-ltd", "empty"))
    for k in sorted(agg):
        c, l, e = agg[k]
        print("%-11s %-20s %7d %10d %8d" % (k[0], k[1], c, l, e))
    tot = [sum(v[i] for v in agg.values()) for i in range(3)]
    print("\nTOTAL calls=%d  rate-limited=%d  empty=%d" % tuple(tot))


if __name__ == "__main__":
    main()

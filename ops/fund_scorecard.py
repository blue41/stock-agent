#!/usr/bin/env python3
"""Per-fund performance scorecard, straight from the platform.

Everything is read, nothing is written. Performance comes from /api/performance
(the platform's own windowed P/L), the benchmark from SPY daily closes, trades
from /api/ai/trades, realized results from /api/realized.

Usage: python3 ops/fund_scorecard.py [--json]
"""
import datetime, json, os, sys, time, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from round_context import FUNDS, get

ORDER = ["ai", "bold", "cruise", "rocket", "steady"]
PROFILE = {"ai": "BALANCED", "bold": "AMBITIOUS", "cruise": "COMFORT",
           "rocket": "RISK_TAKER", "steady": "CONSERVATIVE"}


def spy_daily():
    for rng in ("6M", "3M", "1Y", "YTD"):
        try:
            h = get("/api/history/SPY?range=" + rng)
        except Exception:
            continue
        pts = h.get("points") or []
        if pts:
            out = {}
            for p in pts:
                d = datetime.datetime.fromtimestamp(p["t"] / 1000).date().isoformat()
                out[d] = p["close"]           # last close of the day wins
            return out
    return {}


def spy_return(spy, start, end):
    ds = sorted(spy)
    before = [d for d in ds if d < start]      # close on the day before inception
    upto = [d for d in ds if d <= end]
    if not before or not upto:
        return None
    return 100.0 * (spy[upto[-1]] - spy[before[-1]]) / spy[before[-1]]


def perf(portfolio, token, frm=None):
    q = {"portfolio": portfolio}
    if frm:
        q["date_from"] = frm
    return get("/api/performance?" + urllib.parse.urlencode(q), token)


def main():
    spy = spy_daily()
    today = datetime.date.today()
    wk = (today - datetime.timedelta(days=7)).isoformat()
    rows = []
    for k in ORDER:
        portfolio, account, token = FUNDS[k]
        p = perf(portfolio, token)
        w = perf(portfolio, token, wk)
        r = get("/api/realized?" + urllib.parse.urlencode({"portfolio": portfolio}), token)
        pf = get("/api/portfolios/" + urllib.parse.quote(portfolio), token)
        tr = get("/api/ai/trades?" + urllib.parse.urlencode({"limit": 500, "fund": portfolio}))
        pos = pf.get("positions") or []
        tv = pf.get("total_value") or p["end_value"]
        cash = pf.get("cash") or 0
        by = sorted(p.get("by_ticker") or [], key=lambda x: x["gain"])
        held = {x["ticker"] for x in pos}
        rows.append({
            "fund": k, "portfolio": portfolio, "profile": PROFILE[k],
            "start": p["start"], "value": round(p["end_value"], 2),
            "total_pct": round(p["total_gain_pct"], 2),
            "spy_pct": None if spy_return(spy, p["start"], p["end"]) is None
                       else round(spy_return(spy, p["start"], p["end"]), 2),
            "week_pct": round(w["total_gain_pct"], 2),
            "spy_week_pct": None if spy_return(spy, w["start"], w["end"]) is None
                            else round(spy_return(spy, w["start"], w["end"]), 2),
            "cash_pct": round(100.0 * cash / tv, 1) if tv else None,
            "positions": len(pos),
            "trades": len(tr),
            "buys": sum(1 for t in tr if (t.get("side") or "").lower() == "buy"),
            "sells": sum(1 for t in tr if (t.get("side") or "").lower() == "sell"),
            "realized": round(r.get("realized_pnl") or 0, 2),
            "closed": r.get("trade_count") or 0,
            "wins": r.get("wins") or 0,
            "best": [(x["ticker"], round(x["gain"], 0), round(x["gain_pct"], 1)) for x in by[::-1][:2]],
            "worst": [(x["ticker"], round(x["gain"], 0), round(x["gain_pct"], 1)) for x in by[:2]],
            "largest": sorted(((x["ticker"], round(100.0 * x["market_value"] / tv, 1)) for x in pos),
                              key=lambda z: -z[1])[:3] if tv else [],
        })
    if "--json" in sys.argv:
        print(json.dumps(rows, indent=1)); return
    for x in rows:
        print("%-15s %-12s since %s  value %10.2f  total %+6.2f%% (SPY %s)  week %+6.2f%% (SPY %s)  cash %s%%  pos %d  trades %d (%dB/%dS)  closed %d wins %d realized %+.0f"
              % (x["portfolio"], x["profile"], x["start"], x["value"], x["total_pct"],
                 "%+.2f%%" % x["spy_pct"] if x["spy_pct"] is not None else "?",
                 x["week_pct"], "%+.2f%%" % x["spy_week_pct"] if x["spy_week_pct"] is not None else "?",
                 x["cash_pct"], x["positions"], x["trades"], x["buys"], x["sells"],
                 x["closed"], x["wins"], x["realized"]))
        print("      best %s   worst %s   largest %s" % (x["best"], x["worst"], x["largest"]))


if __name__ == "__main__":
    main()

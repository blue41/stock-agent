#!/usr/bin/env python3
"""Decision-quality review: are the funds making good calls, not just cheap ones?

Read-only. For every BUY: return since entry vs SPY over the same window (did the
pick beat simply buying the index that day?). For every fund: cash drag (what the
uninvested cash cost vs SPY), positions past their own drawdown trigger, and how
often the journal records a fired level being blocked.

Usage: python3 ops/decision_review.py [--json]
"""
import datetime, json, os, re, sys, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from round_context import FUNDS, get
import fund_scorecard as F

ORDER = ["ai", "bold", "cruise", "rocket", "steady"]
DD = {"ai": 15, "bold": 20, "cruise": 12, "rocket": 25, "steady": 10}


def spy_on_or_before(spy, d):
    ks = [k for k in sorted(spy) if k <= d]
    return spy[ks[-1]] if ks else None


def main():
    spy = F.spy_daily()
    spy_now = spy[sorted(spy)[-1]]
    out = {}
    for k in ORDER:
        portfolio, account, token = FUNDS[k]
        pf = get("/api/portfolios/" + urllib.parse.quote(portfolio), token)
        px = {p["ticker"]: p["price"] for p in pf.get("positions") or []}
        tr = get("/api/ai/trades?" + urllib.parse.urlencode({"limit": 500, "fund": portfolio}))
        rows = []
        for t in tr:
            if (t["side"] or "").lower() != "buy":
                continue
            d = t["executed_at"][:10]
            now = px.get(t["ticker"])
            if now is None:
                try:
                    now = get("/api/quote/" + t["ticker"]).get("price")
                except Exception:
                    now = None
            s0 = spy_on_or_before(spy, d)
            r = 100 * (now / t["price"] - 1) if now else None
            sr = 100 * (spy_now / s0 - 1) if s0 else None
            rows.append({"date": d, "ticker": t["ticker"], "qty": t["quantity"], "px": t["price"],
                         "now": now, "ret": r, "spy": sr,
                         "excess": (r - sr) if (r is not None and sr is not None) else None,
                         "usd": (now - t["price"]) * t["quantity"] if now else None})
        sells = [t for t in tr if (t["side"] or "").lower() == "sell"]
        tv = pf.get("total_value") or 0
        cash = pf.get("cash") or 0
        # positions beyond the fund's own drawdown trigger
        breach = [(p["ticker"], round(p["unrealized_pl_pct"], 1)) for p in pf.get("positions") or []
                  if p["unrealized_pl_pct"] <= -DD[k]]
        # journal: how often a level fired but was blocked, and re-underwrites
        ents = get("/api/journal?account=%s&limit=400" % account.replace(" ", "%20"), token)
        txt = "\n".join((e.get("title") or "") + "\n" + (e.get("body") or "") for e in ents)
        blocked = len(re.findall(r"(?i)\bblocked\b", txt))
        reund = len(re.findall(r"(?i)re-?underwrite", txt))
        out[k] = {"portfolio": portfolio, "buys": rows, "sells": len(sells),
                  "cash_pct": round(100 * cash / tv, 1) if tv else None,
                  "breach": breach, "journal_entries": len(ents),
                  "blocked_mentions": blocked, "reunderwrite_mentions": reund}
    if "--json" in sys.argv:
        print(json.dumps(out, indent=1)); return
    for k, v in out.items():
        b = v["buys"]
        ex = [x["excess"] for x in b if x["excess"] is not None]
        beat = sum(1 for x in ex if x > 0)
        print("=" * 78)
        print("%s  buys %d  sells %d  cash %s%%  beat-SPY %d/%d  avg excess %+.1f pts  journal %d (blocked x%d, re-underwrite x%d)"
              % (v["portfolio"], len(b), v["sells"], v["cash_pct"], beat, len(ex),
                 sum(ex) / len(ex) if ex else 0, v["journal_entries"], v["blocked_mentions"], v["reunderwrite_mentions"]))
        if v["breach"]:
            print("  PAST OWN DRAWDOWN TRIGGER:", v["breach"])
        for x in sorted(b, key=lambda x: x["date"]):
            print("  %s %-5s %6.1f @ %9.2f -> %9.2f  %+6.1f%%  SPY %+5.1f%%  excess %+6.1f  $%+8.0f"
                  % (x["date"], x["ticker"], x["qty"], x["px"], x["now"] or 0, x["ret"] or 0,
                     x["spy"] or 0, x["excess"] or 0, x["usd"] or 0))


if __name__ == "__main__":
    main()

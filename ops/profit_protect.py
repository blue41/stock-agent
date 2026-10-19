#!/usr/bin/env python3
"""PROFIT PROTECTION lines (2026-10-18; dormant until a prompt sets PROFIT_PROTECT: on).

Exits were the fleet's missing discipline: adds fire mechanically on registry levels, sells
were discretionary and almost never happened (6 sells in 3 months, 4 of them one forced trim).
Bold's OKTA went +41.8% to +14% in a week with no rule able to act. This is the mechanical
counterpart to the add levels, computed from the tape so no registry bookkeeping is needed:

  ARM        a name is armed once its highest CLOSE since the position opened (or since the
             last protection trim) is ARM_PCT or more above average cost
  LINE       cost + GIVEBACK x (peak close - cost): half the peak gain is the most it may give back
  FIRE       a CLOSE at or below the line -> sell TRIM_FRACTION of the position at the next
             trading round (first post-10:00 quote), journaled as "profit protection fired"
  RE-ARM     after a trim the peak window restarts at the trim date; a new peak ARM_PCT above
             cost arms it again
  RETIRE     only by a written re-underwrite that names what changed in the thesis - never by price

round_context prints the block on PRE-MARKET BRIEF and POST-CLOSE WRAP rounds when called with
--profit-protect on.  python3 ops/profit_protect.py bold   shows the same block.
"""
import sys, os, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from round_context import FUNDS, get  # noqa: E402
import decision_ledger as D  # noqa: E402  (closes_for, lots)

ARM_PCT = 20.0
GIVEBACK = 0.5
TRIM_FRACTION = 1.0 / 3.0


def evaluate(cost, closes, opened, last_trim=None, arm_pct=ARM_PCT, giveback=GIVEBACK, since=None):
    """Pure. closes: {date: close}. opened: ISO date the position opened. last_trim: ISO date of
    the last protection trim (window restarts there). since: the knob's activation date - the peak
    window never reaches back before it, so a name already past its line when the rule is switched
    on is NOT sold into a drawdown; it needs a new +ARM_PCT peak from there. None when no closes."""
    start = max(d for d in (opened, last_trim, since) if d)
    since = {d: c for d, c in closes.items() if d >= start}
    if not since or not cost:
        return None
    peak_d = max(since, key=since.get)
    peak = since[peak_d]
    gain = 100.0 * (peak / cost - 1)
    last_d = max(since)
    last = since[last_d]
    armed = gain >= arm_pct
    line = cost + giveback * (peak - cost) if armed else None
    fired = armed and last <= line and last_d > peak_d
    return {"peak": peak, "peak_day": peak_d, "peak_gain_pct": gain, "line": line,
            "last": last, "last_day": last_d, "armed": armed, "fired": fired,
            "gap_pct": (100.0 * (last / line - 1)) if line else None}


def lines(fund_key, positions=None, trades=None, since=None):
    portfolio, account, token = FUNDS[fund_key]
    if positions is None:
        positions = get("/api/portfolios/" + urllib.parse.quote(portfolio)).get("positions") or []
    if trades is None:
        trades = get("/api/ai/trades?" + urllib.parse.urlencode({"fund": portfolio, "limit": 5000}))
    tagged = D.lots(trades)
    out = ["PROFIT PROTECTION (on since %s; armed at +%.0f%% peak close over cost; line = cost + %.0f%% of the peak gain; a close at/below it sells a third next trading round):"
           % (since or "inception", ARM_PCT, 100 * GIVEBACK)]
    fired_any = []
    for p in sorted(positions, key=lambda x: -x["market_value"]):
        t = p["ticker"]
        opens = [x["day"] for x in tagged if x["ticker"] == t and x["kind"] == "new"]
        if not opens:
            continue
        opened = max(opens)
        trims = [x["day"] for x in tagged if x["ticker"] == t and x["kind"] == "sell"
                 and "protection" in str(x.get("note") or "").lower() and x["day"] >= opened]
        ev = evaluate(p["avg_cost"], D.closes_for(t), opened, max(trims) if trims else None, since=since)
        if not ev or not ev["armed"]:
            continue
        state = "FIRED on the %s close - sell %d sh (a third) at the first post-10:00 quote, journal 'profit protection fired'" % (
            ev["last_day"][5:], max(1, int(round(p["quantity"] * TRIM_FRACTION)))) if ev["fired"] else \
            "armed, %.1f%% above the line" % ev["gap_pct"]
        out.append("  %-5s cost %.2f  peak close %.2f (%s, %+.1f%%)  line %.2f  last %.2f  -> %s"
                   % (t, p["avg_cost"], ev["peak"], ev["peak_day"][5:], ev["peak_gain_pct"], ev["line"], ev["last"], state))
        if ev["fired"]:
            fired_any.append(t)
    if len(out) == 1:
        out.append("  no held name is armed (none has closed +%.0f%% over cost since %s)" % (ARM_PCT, since or "it opened or its last protection trim"))
    if fired_any:
        out.append("  FIRED: %s - the trim is pre-committed; only a journaled re-underwrite that RETIRES protection on that name can skip it" % ", ".join(fired_any))
    return out


def main():
    k = sys.argv[1] if len(sys.argv) > 1 else "bold"
    since = sys.argv[2] if len(sys.argv) > 2 else None
    print("\n".join(lines(k, since=since)))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""DECISION SCORECARD - what the fund's decisions did afterwards (2026-10-18, Ian: "go").

Lessons were written from one day's narrative; nothing scored whether the rules pay. This
scores every decision type against SPY over fixed horizons (+5 / +10 / +20 sessions and
now), from the trade tape and the journal:

  NEW NAMES   first lot of a position           fill -> close at +n sessions, vs SPY close-to-close
  ADDS        later lots (flag: below first lot = averaging down)
  TRIMS/SELLS price after the sale (negative = sold well)
  REASSESS    journal "Reassessment ... HOLD|SELL|ADD" entries: the name after the verdict
  REAFFIRM    re-underwrite REAFFIRMs parsed from journal text (approximate): the name after
  CANDIDATES  brief lines "CANDIDATE: TICKER ARMED|PASSED" (from 2026-10-19): PASSED names'
              forward return (the counterfactual), ARMED names filled or not

    python3 ops/decision_ledger.py bold            # text block (what the Friday retro reads)
    python3 ops/decision_ledger.py bold --json     # machine form (+ "text": the block, "summary": compact)
    python3 ops/decision_ledger.py --all

Pure math lives in forward_returns() / summarize() so the regression suite can test it
without the server. Prices: /api/history/{T}?range=6M (daily closes) and the trade tape
/api/ai/trades. round_context.py prints this on Friday DAILY RETRO rounds (or --scorecard).
"""
import argparse, collections, datetime, json, os, re, sys, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from round_context import FUNDS, get  # noqa: E402

HORIZONS = (5, 10, 20)
try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    _ET = None


def et_date(iso):
    """Trade/journal timestamps are UTC ISO; the decision date is the ET calendar day."""
    try:
        dt = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(_ET).date().isoformat() if _ET else dt.date().isoformat()
    except Exception:
        return iso[:10]


# ----------------------------------------------------------------------------- pure math
def forward_returns(closes, spy, day, entry_px, horizons=HORIZONS):
    """closes/spy: {iso date: close}. day: decision date. entry_px: fill (or close) on day.
    Returns {h: (ret_pct, spy_pct, excess)} for elapsed horizons plus 'now'; SPY is measured
    close-to-close from the decision day. Sessions = SPY trading days after `day`."""
    sessions = sorted(d for d in spy if d > day)
    spy0 = spy.get(day) or (spy[max(d for d in spy if d < day)] if any(d < day for d in spy) else None)
    out = {}
    if not sessions or spy0 is None or not entry_px:
        return out
    for h in horizons:
        if len(sessions) >= h:
            d = sessions[h - 1]
            c = closes.get(d) or _on_or_before(closes, d)
            if c:
                r = 100.0 * (c / entry_px - 1)
                s = 100.0 * (spy[d] / spy0 - 1)
                out[h] = (r, s, r - s)
    last = sessions[-1]
    c = closes.get(last) or _on_or_before(closes, last)
    if c:
        r = 100.0 * (c / entry_px - 1)
        s = 100.0 * (spy[last] / spy0 - 1)
        out["now"] = (r, s, r - s)
    return out


def _on_or_before(series, d):
    ks = [k for k in series if k <= d]
    return series[max(ks)] if ks else None


def summarize(rows, key="excess"):
    """rows: list of dicts with 'fwd' = forward_returns(). Per horizon: n, beat, avg excess."""
    out = {}
    for h in list(HORIZONS) + ["now"]:
        vals = [r["fwd"][h] for r in rows if h in r.get("fwd", {})]
        if not vals:
            continue
        ex = [v[2] for v in vals]
        out[h] = {"n": len(vals), "beat": sum(1 for e in ex if e > 0), "avg_excess": sum(ex) / len(ex),
                  "avg_ret": sum(v[0] for v in vals) / len(vals)}
    return out


def lots(trades):
    """Tag each BUY as new/add(+below_first) and each SELL; running qty per ticker."""
    qty, first = {}, {}
    tagged = []
    for t in sorted(trades, key=lambda x: x["executed_at"]):
        k, q = t["ticker"], qty.get(t["ticker"], 0.0)
        side = str(t["side"]).upper()
        if side == "BUY":
            if q <= 1e-9:
                kind, first[k] = "new", float(t["price"])
            else:
                kind = "add_below" if float(t["price"]) < first.get(k, float(t["price"])) else "add_above"
            qty[k] = q + float(t["quantity"])
        else:
            kind = "sell"
            qty[k] = q - float(t["quantity"])
            if qty[k] <= 1e-9:
                first.pop(k, None)
        tagged.append(dict(t, kind=kind, day=et_date(t["executed_at"])))
    return tagged


REASSESS_RE = re.compile(r"reassess", re.I)
VERDICT_RE = re.compile(r"\b(HOLD|SELL|ADD|TRIM)\b")
# In a body, only an explicit verdict counts: "Conclusion: HOLD", "-> SELL", "concluding HOLD",
# "reassessed, HOLD". A bare SELL in "TRACKED INVESTOR SELL" (Bold SNDK Aug 31) is not a verdict.
BODY_VERDICT_RE = re.compile(r"(?:conclusion|concluding|concluded|verdict|outcome|decision|reassessed,?)\W{0,12}(HOLD|SELL|ADD|TRIM)\b|(?:->|=>|→)\s*(HOLD|SELL|ADD|TRIM)\b", re.I)
REAFFIRM_RE = re.compile(r"\bREAFFIRM(?:ED)?\b")
CANDIDATE_RE = re.compile(r"CANDIDATE:\s*([A-Z][A-Z.\-]{0,6})\s+(ARMED|PASSED)\b")


def parse_journal(entries, known):
    """-> (reassessments, reaffirms, candidates) as lists of dicts {ticker, day, ...}."""
    reass, reaff, cands = [], [], []
    seen_reaff = set()
    for e in entries:
        title, body = e.get("title") or "", e.get("body") or ""
        day = et_date(e.get("at") or e.get("created_at") or "")
        if REASSESS_RE.search(title):
            tk = [w for w in re.findall(r"\b[A-Z][A-Z.]{1,5}\b", title) if w in known]
            v = VERDICT_RE.search(title)
            verdict = v.group(1) if v else None
            if not verdict:
                m = BODY_VERDICT_RE.search(body)
                verdict = (m.group(1) or m.group(2)).upper() if m else "UNCLEAR"
            if tk:
                reass.append({"ticker": tk[0], "day": day, "verdict": verdict, "title": title[:70]})
        for sent in re.split(r"(?<=[.;])\s+|\n", body):
            if REAFFIRM_RE.search(sent) and re.search(r"re-?underwr", sent, re.I):
                for tk in re.findall(r"\b[A-Z][A-Z.]{1,5}\b", sent):
                    if tk in known and (tk, day) not in seen_reaff:
                        seen_reaff.add((tk, day))
                        reaff.append({"ticker": tk, "day": day})
        if title.startswith("Pre-Market Brief"):
            for tk, st in CANDIDATE_RE.findall(body):
                cands.append({"ticker": tk, "day": day, "status": st})
    return reass, reaff, cands


# ----------------------------------------------------------------------------- data
_HIST = {}


def closes_for(ticker):
    if ticker in _HIST:
        return _HIST[ticker]
    out = {}
    for rng in ("6M", "1Y"):
        try:
            h = get("/api/history/%s?range=%s" % (urllib.parse.quote(ticker), rng))
        except Exception:
            continue
        for p in h.get("points") or []:
            d = datetime.datetime.fromtimestamp(p["t"] / 1000, tz=datetime.timezone.utc).astimezone(_ET).date().isoformat() if _ET \
                else datetime.datetime.utcfromtimestamp(p["t"] / 1000).date().isoformat()
            out[d] = p["close"]
        if out:
            break
    _HIST[ticker] = out
    return out


def build(fund_key):
    portfolio, account, token = FUNDS[fund_key]
    trades = get("/api/ai/trades?" + urllib.parse.urlencode({"fund": portfolio, "limit": 5000}))
    entries = get("/api/journal?account=%s&limit=1000" % urllib.parse.quote(account), token)
    spy = closes_for("SPY")
    tagged = lots(trades)
    known = {t["ticker"] for t in trades}
    reass, reaff, cands = parse_journal(entries, known)
    for r in tagged:
        r["fwd"] = forward_returns(closes_for(r["ticker"]), spy, r["day"], float(r["price"]))
    for lst in (reass, reaff, cands):
        for r in lst:
            c = closes_for(r["ticker"])
            px = c.get(r["day"]) or _on_or_before(c, r["day"])
            r["fwd"] = forward_returns(c, spy, r["day"], px) if px else {}
    # ARMED candidates: did a BUY of that name follow within 10 sessions?
    buys_by_t = collections.defaultdict(list)
    for r in tagged:
        if r["kind"] != "sell":
            buys_by_t[r["ticker"]].append(r["day"])
    for cnd in cands:
        if cnd["status"] == "ARMED":
            cnd["filled"] = any(cnd["day"] <= d <= _plus_sessions(spy, cnd["day"], 10) for d in buys_by_t.get(cnd["ticker"], []))
    return {"fund": fund_key, "portfolio": portfolio, "trades": tagged, "reassess": reass, "reaffirm": reaff,
            "candidates": cands, "asof": max(spy) if spy else None, "since": min((t["day"] for t in tagged), default=None)}


def _plus_sessions(spy, day, n):
    s = sorted(d for d in spy if d > day)
    return s[min(n, len(s)) - 1] if s else day


# ----------------------------------------------------------------------------- text
def _hz(summary, h):
    s = summary.get(h)
    return "%d/%d beat, %+.1f pts" % (s["beat"], s["n"], s["avg_excess"]) if s else "n/a"


def render(b, width=1):
    L = []
    w = L.append
    w("DECISION SCORECARD - %s (trades since %s; forward returns vs SPY, close-to-close; as of %s)" % (b["portfolio"], b["since"], b["asof"]))
    w("  horizon              +5 sessions          +10 sessions         +20 sessions         now")
    groups = [("NEW NAMES", [t for t in b["trades"] if t["kind"] == "new"]),
              ("ADDS avg-down", [t for t in b["trades"] if t["kind"] == "add_below"]),
              ("ADDS avg-up", [t for t in b["trades"] if t["kind"] == "add_above"])]
    for name, rows in groups:
        if not rows:
            continue
        s = summarize(rows)
        w("  %-18s %-20s %-20s %-20s %s" % ("%s n=%d" % (name, len(rows)), _hz(s, 5), _hz(s, 10), _hz(s, 20), _hz(s, "now")))
    sells = [t for t in b["trades"] if t["kind"] == "sell"]
    if sells:
        s = summarize(sells)
        parts = []
        for h in list(HORIZONS) + ["now"]:
            if h in s:
                parts.append("%s: name %+.1f%% after the sale" % (("+%d" % h) if h != "now" else "now", s[h]["avg_ret"]))
        w("  TRIMS/SELLS n=%d  %s  (negative = sold well)" % (len(sells), "; ".join(parts)))
    if b["reassess"]:
        for verdict in ("HOLD", "SELL", "ADD", "TRIM", "UNCLEAR"):
            rows = [r for r in b["reassess"] if r["verdict"] == verdict]
            if rows:
                s = summarize(rows)
                w("  REASSESS->%-6s n=%d  name after: %s | %s | %s" % (verdict, len(rows),
                  _ret(s, 5), _ret(s, 10), _ret(s, "now")))
    if b["reaffirm"]:
        s = summarize(b["reaffirm"])
        w("  REAFFIRMs n=%d (parsed, approx)  name after vs SPY: %s | %s | %s" % (len(b["reaffirm"]), _hz(s, 5), _hz(s, 10), _hz(s, "now")))
    cands = b["candidates"]
    if cands:
        passed = [c for c in cands if c["status"] == "PASSED"]
        armed = [c for c in cands if c["status"] == "ARMED"]
        if passed:
            s = summarize(passed)
            w("  CANDIDATES PASSED n=%d  what they did vs SPY: %s | %s | %s" % (len(passed), _hz(s, 5), _hz(s, 10), _hz(s, "now")))
            worst = sorted((c for c in passed if "now" in c["fwd"]), key=lambda c: -c["fwd"]["now"][2])[:3]
            if worst:
                w("    biggest misses: " + ", ".join("%s %+.1f pts" % (c["ticker"], c["fwd"]["now"][2]) for c in worst))
        if armed:
            filled = sum(1 for c in armed if c.get("filled"))
            unf = [c for c in armed if not c.get("filled") and "now" in c["fwd"]]
            w("  CANDIDATES ARMED n=%d  filled %d; unfilled since: %s" % (len(armed), filled,
              ", ".join("%s %+.1f%%" % (c["ticker"], c["fwd"]["now"][0]) for c in unf) or "none"))
    else:
        w("  CANDIDATES: none parsed yet (CANDIDATE: TICKER ARMED|PASSED lines start 2026-10-19)")
    # best / worst by dollars among open and closed lots
    scored = [t for t in b["trades"] if t["kind"] != "sell" and "now" in t["fwd"]]
    if scored:
        best = max(scored, key=lambda t: t["fwd"]["now"][2])
        worst = min(scored, key=lambda t: t["fwd"]["now"][2])
        w("  best lot vs SPY: %s %s @ %.2f %+.1f pts | worst: %s %s @ %.2f %+.1f pts"
          % (best["ticker"], best["day"], best["price"], best["fwd"]["now"][2],
             worst["ticker"], worst["day"], worst["price"], worst["fwd"]["now"][2]))
    w("  Read: 'beat' = the lot beat SPY over that window; pts = average excess over SPY. Evidence for the retro, not a rule.")
    return L


def _ret(s, h):
    x = s.get(h)
    return ("%s %+.1f%% (SPY-rel %+.1f)" % (("+%d" % h) if h != "now" else "now", x["avg_ret"], x["avg_excess"])) if x else "n/a"


def compact_summary(b):
    """Per-category n / beat / avg excess at +5/+10/+20/now, JSON-shaped (the dashboard and the
    Five-Fund Board read this; the text block above stays the retro's view)."""
    cats = [("new", [t for t in b["trades"] if t["kind"] == "new"]),
            ("add_below", [t for t in b["trades"] if t["kind"] == "add_below"]),
            ("add_above", [t for t in b["trades"] if t["kind"] == "add_above"]),
            ("sell", [t for t in b["trades"] if t["kind"] == "sell"]),
            ("reaffirm", b["reaffirm"]),
            ("candidates_passed", [c for c in b["candidates"] if c["status"] == "PASSED"]),
            ("candidates_armed", [c for c in b["candidates"] if c["status"] == "ARMED"])]
    for verdict in ("HOLD", "SELL", "ADD", "TRIM", "UNCLEAR"):
        cats.append(("reassess_" + verdict.lower(), [r for r in b["reassess"] if r["verdict"] == verdict]))
    out = {}
    for name, rows in cats:
        if not rows:
            continue
        s = summarize(rows)
        out[name] = {"n": len(rows)}
        for h in list(HORIZONS) + ["now"]:
            if h in s:
                out[name][str(h)] = {"n": s[h]["n"], "beat": s[h]["beat"],
                                     "avg_excess": round(s[h]["avg_excess"], 2),
                                     "avg_ret": round(s[h]["avg_ret"], 2)}
    return out


def to_json(b):
    """build() plus the rendered block and the compact summary - what --json prints."""
    d = dict(b)
    d["text"] = render(b)
    d["summary"] = compact_summary(b)
    d["generated_at"] = datetime.datetime.now(_ET or datetime.timezone.utc).isoformat(timespec="seconds")
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fund", nargs="?", choices=sorted(FUNDS))
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    keys = sorted(k for k in FUNDS if k != "steady") if a.all else [a.fund]
    if not keys or keys == [None]:
        ap.error("fund or --all")
    for k in keys:
        b = build(k)
        if a.json:
            print(json.dumps(to_json(b), default=str))
        else:
            print("\n".join(render(b)))
            if len(keys) > 1:
                print()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""One-call round context for the AI fund scheduled tasks.

Replaces the per-round sequence of separate curl calls (status, portfolio,
journal, quotes) with a single invocation that prints a compact digest.
Designed to be called once per round over osascript:

    do shell script "python3 $HOME/dev/stock-agent/ops/round_context.py bold --conc 25 --dd 20"

Everything it prints is meant to be read directly into the round's reasoning;
it deliberately does NOT dump raw API JSON.
"""
import argparse, datetime, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BASE = "http://127.0.0.1:8642"
START_CMD = "cd $HOME/dev/stock-agent && nohup .venv/bin/uvicorn stock_agent.web.app:app --port 8642 > /tmp/stock-agent-dashboard.log 2>&1 &"

# Per-fund account tokens (sa_...) live in fund_tokens.json beside this file,
# which is gitignored - the plaintext is shown once by `stock-agent token issue`
# and must never be committed. Shape: {"ai": "sa_...", "steady": "sa_...", ...}
TOKENS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fund_tokens.json")


def load_fund_tokens():
    try:
        with open(TOKENS_PATH) as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        sys.exit("cannot read fund tokens from %s (%s) - create it as "
                 '{"<fund>": "sa_..."} from `stock-agent token issue`' % (TOKENS_PATH, e))


_TOKENS = load_fund_tokens()

FUNDS = {
    "ai":     ("AI Fund",        "AI Trader",        _TOKENS.get("ai")),
    "steady": ("Steady AI Fund", "Steady AI Trader", _TOKENS.get("steady")),
    "cruise": ("Cruise AI Fund", "Cruise AI Trader", _TOKENS.get("cruise")),
    "bold":   ("Bold AI Fund",   "Bold AI Trader",   _TOKENS.get("bold")),
    "rocket": ("Rocket AI Fund", "Rocket AI Trader", _TOKENS.get("rocket")),
}

# NYSE full-day closures. REFRESH EACH YEAR - if the current year is absent the
# script says so rather than silently assuming the market is open.
HOLIDAYS = {
    2026: {"01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "09-07", "11-26", "12-25"},
    2027: {"01-01", "01-18", "02-15", "03-26", "05-31", "06-18", "09-06", "11-25", "12-24"},
}

# 1:00 p.m. ET early closes. These are NOT holidays - the market trades a half
# session, so the trading window ends at 13:00 and the wrap/retro move up with it.
# Verified against nyse.com/markets/hours-calendars and the ICE NYSE calendar
# announcement. Note July 3 2026 and July 5 2027 are early closes, NOT closures.
EARLY_CLOSE = {
    2026: {"07-03", "11-27", "12-24"},
    2027: {"07-05", "11-26", "12-23"},
}


# 2026-11-05: a pre-market brief that never got posted (Nov 4: the 9:13 ET Rocket
# run died mid-research) used to be unrecoverable - every later round read
# TRADING ROUND and traded off a game plan that was never written. The trading
# window now reports LATE BRIEF until the brief exists, so the next round writes
# it before it trades.
LATE_BRIEF = "LATE BRIEF (missed pre-market)"


def round_type(minutes, brief_done, wrap_done, retro_done, close_min):
    """Pure. The STEP 0 round-type decision, by ET minutes-since-midnight and
    what has already posted today. close_min is 13:00 on an early-close day."""
    retro_min = close_min + 30
    if minutes < 9 * 60:
        return "SKIP (before PREMARKET_WINDOW_ET)"
    if minutes < 9 * 60 + 30:
        return "PRE-MARKET BRIEF" if not brief_done else "SKIP (brief already posted)"
    if minutes < close_min:
        return "TRADING ROUND" if brief_done else LATE_BRIEF
    if not wrap_done:
        return "POST-CLOSE WRAP"
    if minutes >= retro_min and not retro_done:
        return "DAILY RETRO"
    if minutes >= retro_min:
        return "SKIP (retro already posted)"
    return "SKIP (retro window not yet reached)"


def et_day(iso):
    """ET calendar day of a UTC ISO timestamp (trade/journal rows)."""
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        return str(iso)[:10]


def day_pl_adjustment(trades_today, prev_close_by_ticker):
    """Pure. The naive day P/L, sum((price - prev_close) * qty_now), treats shares bought today
    as if they were held at the prior close and ignores shares sold today. True day move =
    naive + sum over buys of q * (prev_close - fill) + sum over sells of q * (fill - prev_close)
    (fees are zero on this platform). Returns (adjustment, [one line per fill])."""
    adj, parts = 0.0, []
    for t in trades_today:
        pc = prev_close_by_ticker.get(t["ticker"])
        if not pc:
            parts.append("%s: no prior close - fill not applied" % t["ticker"])
            continue
        q, f = float(t["quantity"]), float(t["price"])
        d = q * (pc - f) if str(t["side"]).upper() == "BUY" else q * (f - pc)
        adj += d
        parts.append("%s %s %g @ %.2f vs prev close %.2f -> %+.2f" % (t["ticker"], str(t["side"]).upper(), q, f, pc, d))
    return adj, parts


# --- CASH CEILING (2026-12-04, draft) --------------------------------------------
# Rocket sat at ~47% cash and Cruise at ~60% through the Dec 1-3 rebound, so the
# recovery reached only half the book. Above the ceiling, idle cash parks in the
# benchmark (SPY) until a name qualifies under the fund's own entry rules; a
# qualified buy is then funded by selling the parked shares first. Advisory, like
# every other flag here: nothing in the server enforces it.
def cash_ceiling_lines(tv, cash, ceiling_pct, park, park_price, parked_value,
                       min_ticket_pct=2.0, trading=True):
    """Pure. The CASH CEILING block. ``parked_value`` is the market value of the
    park ticker already held. Flags only when the excess over the ceiling is at
    least ``min_ticket_pct`` of the fund, so a round never parks crumbs."""
    if not tv or tv <= 0:
        return ["CASH CEILING: fund value unavailable - skip the ceiling this round"]
    cash_pct = 100.0 * cash / tv
    excess = cash - tv * ceiling_pct / 100.0
    out = []
    if excess >= tv * min_ticket_pct / 100.0:
        shares = int(excess // park_price) if park_price and park_price > 0 else 0
        park_txt = ("park it in %s (~%d sh @ %.2f)" % (park, shares, park_price)) if shares \
            else "park it in %s (quote unavailable - size from a fresh quote)" % park
        out.append("CASH CEILING: cash %.1f%% is above CASH_CEILING_PCT %.0f by %s%s"
                   % (cash_pct, ceiling_pct, money(excess),
                      (" -> this round: put the excess into a name that passes your entry rules, or %s. "
                       "Parking is not a view: it keeps idle cash in the benchmark." % park_txt) if trading
                      else " -> plan to deploy or park it in the first trading round"))
    else:
        out.append("CASH CEILING: cash %.1f%% vs CASH_CEILING_PCT %.0f - nothing to park" % (cash_pct, ceiling_pct))
    if parked_value > 0:
        out.append("PARKED %s: %s (%.1f%% of fund) - fund a qualified buy by selling %s first, "
                   "before cash; %s is exempt from CONCENTRATION_FLAG_PCT"
                   % (park, money(parked_value), 100.0 * parked_value / tv, park, park))
    return out


def get(path, token=None, timeout=12):
    req = urllib.request.Request(BASE + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# --- first-lot cost (DRAWDOWN_ANCHOR first_lot, 2026-10-16) ----------------------
# Average cost falls with every averaged-down add, so a drawdown line measured from it
# moves down with the adds. The first lot of the CURRENT position (the buy that took it
# from zero) does not move. Pure function + one fetch so the math is unit-testable.
def first_lot_from(trades):
    """ticker -> fill price of the lot that opened the position currently held.
    `trades` are dicts with ticker/side/quantity/price/executed_at, any order."""
    qty, first = {}, {}
    for t in sorted(trades, key=lambda t: t["executed_at"]):
        k = t["ticker"]
        q = qty.get(k, 0.0)
        if str(t["side"]).upper() == "BUY":
            if q <= 1e-9:
                first[k] = float(t["price"])
            qty[k] = q + float(t["quantity"])
        else:
            qty[k] = q - float(t["quantity"])
            if qty[k] <= 1e-9:
                first.pop(k, None)
    return first


def first_lot_costs(portfolio):
    return first_lot_from(get("/api/ai/trades?fund=%s&limit=5000" % urllib.parse.quote(portfolio)))


def ensure_server():
    for attempt in range(2):
        try:
            get("/api/ai/status", timeout=5)
            return True
        except Exception:
            if attempt == 0:
                subprocess.run(["/bin/bash", "-lc", START_CMD], capture_output=True)
                time.sleep(3)
    return False


def tldr_of(body):
    i = (body or "").upper().rfind("TL;DR")
    return "" if i < 0 else body[i:].strip()


def money(x):
    return "{:,.2f}".format(x)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fund", choices=sorted(FUNDS))
    ap.add_argument("--conc", type=float, default=20.0, help="CONCENTRATION_FLAG_PCT for the active profile")
    ap.add_argument("--dd", type=float, default=15.0, help="DRAWDOWN_TRIGGER_PCT for the active profile")
    ap.add_argument("--dd-anchor", choices=["average_cost", "first_lot", "stricter"], default="average_cost",
                    help="DRAWDOWN_ANCHOR: measure the drawdown from the platform's average cost, "
                         "or from the fill of the lot that opened the position (adds never move it)")
    ap.add_argument("--journal", type=int, default=8, help="how many journal entries to scan")
    ap.add_argument("--tldr", type=int, default=6,
                    help="how many recent note entries to show a TL;DR for "
                         "(the DAILY RETRO round should raise this with --journal)")
    ap.add_argument("--dedupe-min", type=int, default=15)
    ap.add_argument("--as-of", help="testing only: pretend it is this ET moment, "
                    "format \"YYYY-MM-DD HH:MM Day\" (e.g. \"2026-11-27 14:00 Fri\")")
    ap.add_argument("--profit-protect", default="off",
                    help="PROFIT_PROTECT knob: off, or the ISO date it was switched on (peak window starts there); "
                         "prints the PROFIT PROTECTION block on brief and wrap rounds")
    ap.add_argument("--group-flag", default="off",
                    help="GROUP_FLAG_PCT: flag a GROUP (lines 'GROUP name: T1 T2' in the memory file) at or above this pct of fund; off = disabled")
    ap.add_argument("--cash-ceiling", default="off",
                    help="CASH_CEILING_PCT: above this pct of fund in cash, flag the excess to deploy or park "
                         "in --park; off = disabled")
    ap.add_argument("--park", default="SPY", help="CASH_PARK_TICKER for --cash-ceiling (default SPY)")
    ap.add_argument("--park-min", type=float, default=2.0,
                    help="smallest excess over the ceiling, in pct of fund, worth parking")
    ap.add_argument("--scorecard", action="store_true",
                    help="print the DECISION SCORECARD (default: on Friday DAILY RETRO rounds only)")
    ap.add_argument("--ignore-gate", action="store_true",
                    help="testing only: report the closed-market verdict but keep going")
    a = ap.parse_args()

    portfolio, account, token = FUNDS[a.fund]
    out = []
    w = out.append

    # ---- STEP 0 gate -------------------------------------------------------
    et = a.as_of or subprocess.run(
        ["/bin/bash", "-lc", 'TZ=America/New_York date "+%Y-%m-%d %H:%M %a"'],
        capture_output=True, text=True).stdout.strip()
    date_s, time_s, dow = et.split()
    year = int(date_s[:4])
    mmdd = date_s[5:]
    hhmm = time_s
    minutes = int(hhmm[:2]) * 60 + int(hhmm[3:5])

    w("ET NOW: %s %s (%s)" % (date_s, hhmm, dow))

    # ---- MEMORY FILE -------------------------------------------------------
    # Resolved here so no round ever has to search for it. Rounds were burning
    # 3-5 extra shell turns on Glob/find sweeps of the mounted folders, which do
    # not contain the file at all - it lives in the Cowork space memory dir.
    mem_path = None
    try:
        import memfile
        _mf, _warn = memfile.resolve(a.fund, verbose=False)
        mem_path = _mf
        w("MEMORY FILE (already resolved - use this exact path, do NOT search for it):")
        w("  " + _mf)
        for _wn in _warn:
            w("  WARNING: " + _wn.replace("\n", "\n  "))
    except Exception as _exc:
        w("MEMORY FILE: could not resolve (%s: %s) - fall back to "
          "python3 ~/dev/stock-agent/ops/memfile.py %s" % (type(_exc).__name__, _exc, a.fund))
    if year not in HOLIDAYS or year not in EARLY_CLOSE:
        w("GATE: HOLIDAY LIST MISSING for %d - refresh ops/round_context.py before trusting this gate" % year)
    closed = dow in ("Sat", "Sun") or mmdd in HOLIDAYS.get(year, set())
    if closed:
        why = "weekend" if dow in ("Sat", "Sun") else "NYSE holiday"
        w("GATE: MARKET CLOSED (%s) -> output 'skipped: market closed' and STOP. Nothing else in this file matters." % why)
        if not a.ignore_gate:
            print("\n".join(out))
            return

    if not ensure_server():
        w("GATE: PLATFORM UNREACHABLE after restart attempt -> output 'skipped: platform unreachable' and STOP.")
        print("\n".join(out))
        return

    # ---- journal -----------------------------------------------------------
    q = urllib.parse.urlencode({"account": account, "limit": a.journal})
    entries = get("/api/journal?" + q, token)
    notes = [e for e in entries if (e.get("kind") or "") != "trade"]
    todays = [e for e in entries if (e.get("at") or "").startswith(date_s)]
    titles_today = " | ".join((e.get("title") or "")[:60] for e in todays) or "(none yet)"

    def posted(word):
        return any(word in (e.get("title") or "").lower() for e in todays)

    brief_done, wrap_done, retro_done = posted("pre-market brief"), posted("post-close wrap"), posted("daily retro")

    early = mmdd in EARLY_CLOSE.get(year, set())
    close_min = 13 * 60 if early else 16 * 60
    if early:
        w("GATE: EARLY CLOSE TODAY - the session ends 13:00 ET. Do not trade after it; "
          "the wrap is due from 13:00 and the retro from 13:30.")
    rtype = round_type(minutes, brief_done, wrap_done, retro_done, close_min)
    w("GATE: ROUND TYPE = %s%s" % (rtype, "  [TEST MODE - market is actually closed]" if closed else ""))
    w("POSTED TODAY: brief=%s wrap=%s retro=%s" % (brief_done, wrap_done, retro_done))
    w("TODAYS ENTRY TITLES: %s" % titles_today)

    if entries:
        last_at = entries[0].get("at") or ""
        try:
            dt = datetime.datetime.fromisoformat(last_at.replace("Z", "+00:00"))
            age = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds() / 60.0
            w("DEDUPE: last entry %.0f min ago (guard window %d min)%s"
              % (age, a.dedupe_min, "  <-- INSIDE GUARD, check for overlap before acting" if age < a.dedupe_min else ""))
        except Exception:
            pass

    # ---- portfolio ---------------------------------------------------------
    p = get("/api/portfolios/" + urllib.parse.quote(portfolio))
    tv, cash = p["total_value"], p["cash"]
    pos = sorted(p.get("positions") or [], key=lambda x: -x["market_value"])
    day_pl = sum((x["price"] - (x.get("previous_close") or x["price"])) * x["quantity"] for x in pos)
    # ---- same-day fills (2026-10-21, Ian) -----------------------------------------
    # Shares bought today were not held at the prior close and shares sold today are gone
    # from the book, so the naive sum above was off by the prior-close-to-fill move on every
    # trade day (the drift the funds kept noting). Fold today's fills in.
    fills_note = ""
    try:
        _trades = get("/api/ai/trades?" + urllib.parse.urlencode({"fund": portfolio, "limit": 100}))
        _today = [t for t in _trades if et_day(t.get("executed_at", "")) == date_s]
        if _today:
            _pc = {x["ticker"]: (x.get("previous_close") or None) for x in pos}
            for t in _today:
                if not _pc.get(t["ticker"]):
                    try:
                        _pc[t["ticker"]] = get("/api/quote/" + urllib.parse.quote(t["ticker"])).get("previous_close")
                    except Exception:
                        pass
            _adj, _parts = day_pl_adjustment(_today, _pc)
            day_pl += _adj
            fills_note = "DAY P/L includes todays fills (prior-close arithmetic, %+.2f): " % _adj + "; ".join(_parts)
    except Exception as e:
        fills_note = "DAY P/L: todays fills could not be applied (%s) - use prior-close arithmetic in the entry" % str(e)[:60]
    prev_tv = tv - day_pl
    w("")
    w("FUND %s: total %s | cash %s (%.1f%%) | total P/L %s (%.2f%%) | day P/L %s (%.2f%%)"
      % (portfolio, money(tv), money(cash), 100.0 * cash / tv if tv else 0,
         money(p["total_pl"]), p["total_pl_pct"], money(day_pl),
         100.0 * day_pl / prev_tv if prev_tv else 0))
    if fills_note:
        w(fills_note)
    spy = {}
    try:
        spy = get("/api/quote/SPY")
        pc = spy.get("previous_close") or 0
        if pc:
            w("SPY today: %.2f%%" % (100.0 * (spy["price"] - pc) / pc))
    except Exception:
        w("SPY today: unavailable")

    try:
        _ceil = float(a.cash_ceiling)
    except (TypeError, ValueError):
        _ceil = 0.0
    park = a.park.strip().upper() if _ceil > 0 else None

    first = {}
    if a.dd_anchor in ("first_lot", "stricter"):
        try:
            first = first_lot_costs(portfolio)
            if a.dd_anchor == "first_lot":
                w("DRAWDOWN_ANCHOR first_lot: the drawdown line is measured from each position's FIRST-lot fill "
                  "(first@ / fromFirst% below), not average cost - averaging down never moves it.")
            else:
                w("DRAWDOWN_ANCHOR stricter: the drawdown line is measured from average cost OR the FIRST-lot fill "
                  "(first@ / fromFirst% below), whichever is further below - averaging down never loosens it, "
                  "and neither does averaging up. RULE FLAGS say which one fired.")
        except Exception as e:
            w("FIRST-LOT COST: unavailable (%s) - drawdown measured from average cost this round, say so"
              % str(e)[:60])
    w("POSITIONS (ticker qty avg->px  P/L%  %fund  today%" + ("  first@  fromFirst%" if first else "") + "):")
    flags = []

    # 2026-10-23 (Rocket CONFIG SUGGESTION (h), Ian approved): the DRAWDOWN REASSESSMENT RULE
    # already says not to repeat a reassessment at the same level, but this flag kept saying
    # "required this round" after a HOLD was journaled. Look for that HOLD in the name's
    # registry bullet and in the journal entries already fetched, and say so instead.
    _hold_re = re.compile(r"(?i:reassess\w*)[^\n]{0,80}?\bHOLD\b")

    def _dd_reassessed(tk):
        try:
            if mem_path and os.path.exists(mem_path):
                for ln in open(mem_path, encoding="utf-8", errors="ignore"):
                    s = ln.strip()
                    if (s.startswith("- %s " % tk) or s.startswith("- %s:" % tk)) and _hold_re.search(s):
                        return "registry"
        except Exception:
            pass
        tk_re = re.compile(r"\b%s\b" % re.escape(tk))
        for e in entries:
            body = (e.get("title") or "") + " " + (e.get("body") or "")
            for m in tk_re.finditer(body):
                if _hold_re.search(body[max(0, m.start() - 60): m.end() + 260]):
                    return "journal #%s" % e.get("id", "?")
        return None

    for x in pos:
        pct_fund = 100.0 * x["market_value"] / tv if tv else 0
        pc = x.get("previous_close") or x["price"]
        today_pct = 100.0 * (x["price"] - pc) / pc if pc else 0
        line = ("  %-6s %8.2f  %9.2f -> %9.2f  %+7.2f%%  %5.1f%%  %+6.2f%%"
                % (x["ticker"], x["quantity"], x["avg_cost"], x["price"],
                   x["unrealized_pl_pct"], pct_fund, today_pct))
        dd_pct, dd_from = x["unrealized_pl_pct"], "cost"
        if first:
            fl = first.get(x["ticker"])
            if fl:
                fl_pct = 100.0 * (x["price"] - fl) / fl
                line += "  %9.2f  %+7.2f%%" % (fl, fl_pct)
                if a.dd_anchor == "first_lot" or fl_pct <= x["unrealized_pl_pct"]:
                    dd_pct, dd_from = fl_pct, "first-lot cost %.2f%s" % (fl, " (the stricter of the two)" if a.dd_anchor == "stricter" else "")
                else:
                    dd_from = "cost (the stricter of the two; first lot %.2f is the looser line)" % fl
            else:
                line += "  %9s  %8s" % ("n/a", "n/a")
        w(line)
        if pct_fund >= a.conc and x["ticker"] != park:
            flags.append("%s is %.1f%% of fund (>= CONCENTRATION_FLAG_PCT %.0f) - written justification required"
                         % (x["ticker"], pct_fund, a.conc))
        if dd_pct <= -a.dd:
            _seen = _dd_reassessed(x["ticker"])
            if _seen:
                flags.append("%s is %.1f%% from %s (<= -DRAWDOWN_TRIGGER_PCT %.0f) - already reassessed HOLD (%s): "
                             "no new entry unless it is a further DRAWDOWN_RETRIGGER_STEP_PCT below the reassessed level "
                             "(check that level in the registry)" % (x["ticker"], dd_pct, dd_from, a.dd, _seen))
            else:
                flags.append("%s is %.1f%% from %s (<= -DRAWDOWN_TRIGGER_PCT %.0f) - written reassessment required this round"
                             % (x["ticker"], dd_pct, dd_from, a.dd))
    w("RULE FLAGS: " + ("; ".join(flags) if flags else "none"))
    if park:
        try:
            _held = next((x for x in pos if x["ticker"] == park), None)
            _px = _held["price"] if _held else None
            if not _px:
                _px = (spy if park == "SPY" else get("/api/quote/" + urllib.parse.quote(park))).get("price")
            for line in cash_ceiling_lines(tv, cash, _ceil, park, _px,
                                           _held["market_value"] if _held else 0.0,
                                           a.park_min, trading=rtype == "TRADING ROUND"):
                w(line)
        except Exception as e:
            w("CASH CEILING: unavailable (%s) - read cash %% from the FUND line and apply the rule by hand" % str(e)[:60])
    # ---- GROUP exposure (GROUP_FLAG_PCT; dormant unless --group-flag > 0; 2026-10-18) -----
    # CONCENTRATION_FLAG_PCT sees single names only; the moves that hurt most were themes
    # (Rocket's AI-infra basket, Bold's semis). The fund declares its groups in the memory file
    # as lines "GROUP <name>: T1 T2 T3" and this sums them from the live book.
    try:
        _gf = float(a.group_flag)
    except (TypeError, ValueError):
        _gf = 0.0
    if _gf > 0:
        try:
            groups = []
            if mem_path and os.path.exists(mem_path):
                for ln in open(mem_path, encoding="utf-8", errors="ignore"):
                    m = re.match(r"^\s*-?\s*GROUP\s+([A-Za-z0-9_/-]+)\s*:\s*([A-Z][A-Z0-9. ,]+)$", ln.strip())
                    if m:
                        groups.append((m.group(1), [t.strip(" ,") for t in m.group(2).split() if t.strip(" ,")]))
            if not groups:
                w("GROUPS: none declared - add lines 'GROUP <name>: T1 T2 ...' to the memory file (one per theme) so this flag can sum them")
            for name, members in groups:
                mv = sum(x["market_value"] for x in pos if x["ticker"] in members)
                pct = 100.0 * mv / tv if tv else 0
                held = [x["ticker"] for x in pos if x["ticker"] in members]
                flag = " - at/above GROUP_FLAG_PCT %.0f: written justification required for any add in the group this round" % _gf if pct >= _gf else ""
                w("GROUP %s: %.1f%% of fund (%s)%s" % (name, pct, " ".join(held) or "none held", flag))
        except Exception as e:
            w("GROUPS: unavailable (%s)" % str(e)[:60])

    # ---- PROFIT PROTECTION (brief + wrap; dormant unless --profit-protect is a date; 2026-10-18)
    if a.profit_protect and a.profit_protect.lower() != "off" and rtype in ("PRE-MARKET BRIEF", LATE_BRIEF, "POST-CLOSE WRAP"):
        w("")
        try:
            import profit_protect
            for line in profit_protect.lines(a.fund, positions=pos, since=a.profit_protect):
                w(line)
        except Exception as e:
            w("PROFIT PROTECTION: unavailable (%s) - carry the protection lines from the registry this round" % str(e)[:80])
    # ---- ARK disclosures (pre-market or late brief; 2026-10-16) ----------
    # ARK publishes its own trades daily; the briefs used to hunt for them through
    # paywalled trackers. One call here, held names flagged, so STEP 2.5 never searches.
    if rtype in ("PRE-MARKET BRIEF", LATE_BRIEF):
        w("")
        try:
            import ark_trades
            for line in ark_trades.summary([x["ticker"] for x in pos], days=3, limit=20):
                w(line)
        except Exception as e:
            w("ARK TRADES: unavailable (%s) - say so in the brief, do not search for them" % str(e)[:80])
        # ---- EVENTS: held-name earnings dates + macro prints (2026-10-18) ---------
        # Replaces the per-fund Alpha Vantage EARNINGS_CALENDAR call and the recurring
        # "macro figures not captured" gap. yfinance lives in the platform venv, so the
        # helper runs under that interpreter; the daily cache is shared by all funds.
        w("")
        try:
            _here = os.path.dirname(os.path.abspath(__file__))
            _py = os.path.join(os.path.dirname(_here), ".venv", "bin", "python")
            if not os.path.exists(_py):
                _py = sys.executable
            _held = ",".join(x["ticker"] for x in pos)
            _r = subprocess.run([_py, os.path.join(_here, "event_calendar.py"), "--held", _held, "--days", "14"],
                                capture_output=True, text=True, timeout=60)
            _txt = (_r.stdout or "").strip()
            if _r.returncode != 0 or not _txt.startswith("EVENTS"):
                raise RuntimeError((_r.stderr or _txt or "no output").strip().splitlines()[-1][:80])
            for line in _txt.splitlines():
                w(line)
        except Exception as e:
            w("EVENTS: unavailable (%s) - verify a print date from the company only for a name within 3 sessions of a plausible print" % str(e)[:80])

    # ---- journal digest ----------------------------------------------------
    w("")
    w("TODAYS BRIEF (governing game plan, full text):")
    brief = next((e for e in todays if "pre-market brief" in (e.get("title") or "").lower()), None)
    w(("  " + (brief.get("body") or "").strip().replace("\n", "\n  ")) if brief else "  (no brief posted today)")

    w("")
    w("RECENT ENTRIES (%d shown, TL;DR footers only - request a full body only if you must):" % a.tldr)
    shown = 0
    for e in notes:
        if brief is not None and e is brief:
            continue
        t = tldr_of(e.get("body"))
        w("  [%s] %s" % ((e.get("at") or "")[:16], (e.get("title") or "")[:80]))
        if t:
            w("    " + t.replace("\n", "\n    "))
        shown += 1
        if shown >= a.tldr:
            break
    trades_today = [e for e in todays if (e.get("kind") or "") == "trade"]
    w("TRADE TICKETS TODAY: " + ("; ".join((e.get("title") or "") for e in trades_today) if trades_today else "none"))

    # ---- DECISION SCORECARD (Friday retros, or --scorecard; 2026-10-18) ---------
    # What this fund's decisions did afterwards, vs SPY, so the week's lessons are written
    # against numbers rather than the last bad day. ~2 s; one screen.
    if a.scorecard or (rtype == "DAILY RETRO" and dow == "Fri"):
        w("")
        try:
            import decision_ledger
            for line in decision_ledger.render(decision_ledger.build(a.fund)):
                w(line)
        except Exception as e:
            w("DECISION SCORECARD: unavailable (%s) - write the retro from the journal as usual" % str(e)[:80])

    print("\n".join(out))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("ROUND CONTEXT FAILED: %s: %s" % (type(exc).__name__, exc))
        print("Fall back to individual curl calls for this round, and note the failure in STEP 5.")
        sys.exit(1)

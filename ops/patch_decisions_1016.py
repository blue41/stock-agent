#!/usr/bin/env python3
"""2026-10-16 audit decisions 6 and 7 (Ian: "do these two following the suggestions").
DRY RUN unless --apply; --restore undoes.

7. DRAWDOWN_ANCHOR  (Rocket: first_lot; the other four: average_cost = unchanged behaviour)
   Rocket's -25% reassessment line was measured from average cost, so every averaged-down
   add moved the line further down (CBRS: first lot 194.18, add at 163.24). Under first_lot
   the line is anchored to the fill that OPENED the current position. round_context.py
   computes it from the trade tape (/api/ai/trades) and prints first@ / fromFirst% columns;
   RULE FLAGS use it. Falls back to average cost, saying so, if the tape is unavailable.

6. TRIM_TO_FUND  (Bold: on; the other four: off = unchanged behaviour)
   Bold has sat 19 sessions with cash a few hundred dollars above its 10% floor and semis at
   its own band, so no new name could be funded. When on, a new name that passes the full
   quality bar may be funded by trimming a held name the same round, under written rules.

prompts (5)   two CONFIG knobs under NEW_POSITION_FREQUENCY_LIMIT; Units line; NEVER TOUCH
              list; round_context call passes --dd-anchor; brief "positions of note";
              DRAWDOWN REASSESSMENT RULE anchor wording; NEW POSITIONS condition (f).
round_context first_lot_from() (pure) + first_lot_costs(); --dd-anchor; columns and flags.
tests         parity checks (knob present everywhere; rocket first_lot; bold on; rule text);
              regression: pure first-lot math, columns appear only when asked.
"""
import glob, os, shutil, sys, datetime, py_compile

ROOT = os.path.expanduser("~/dev/stock-agent")
SCHED = glob.glob(os.path.expanduser("~/Documents/Documents*-*Mac/Claude/Scheduled"))[0]
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "decisions1016"

RC = os.path.join(ROOT, "ops", "round_context.py")
PAR = os.path.join(ROOT, "ops", "verify_prompt_parity.py")
REG = os.path.join(ROOT, "ops", "regression_test.py")
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))

# ---------------------------------------------------------------- round_context.py
RC_GET_OLD = '''    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

'''
RC_GET_NEW = '''    with urllib.request.urlopen(req, timeout=timeout) as r:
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

'''
RC_ARG_OLD = '''    ap.add_argument("--dd", type=float, default=15.0, help="DRAWDOWN_TRIGGER_PCT for the active profile")
'''
RC_ARG_NEW = '''    ap.add_argument("--dd", type=float, default=15.0, help="DRAWDOWN_TRIGGER_PCT for the active profile")
    ap.add_argument("--dd-anchor", choices=["average_cost", "first_lot"], default="average_cost",
                    help="DRAWDOWN_ANCHOR: measure the drawdown from the platform's average cost, "
                         "or from the fill of the lot that opened the position (adds never move it)")
'''
RC_POS_OLD = '''    w("POSITIONS (ticker qty avg->px  P/L%  %fund  today%):")
    flags = []
    for x in pos:
'''
RC_POS_NEW = '''    first = {}
    if a.dd_anchor == "first_lot":
        try:
            first = first_lot_costs(portfolio)
            w("DRAWDOWN_ANCHOR first_lot: the drawdown line is measured from each position's FIRST-lot fill "
              "(first@ / fromFirst% below), not average cost - averaging down never moves it.")
        except Exception as e:
            w("FIRST-LOT COST: unavailable (%s) - drawdown measured from average cost this round, say so"
              % str(e)[:60])
    w("POSITIONS (ticker qty avg->px  P/L%  %fund  today%" + ("  first@  fromFirst%" if first else "") + "):")
    flags = []
    for x in pos:
'''
RC_LINE_OLD = '''        w("  %-6s %8.2f  %9.2f -> %9.2f  %+7.2f%%  %5.1f%%  %+6.2f%%"
          % (x["ticker"], x["quantity"], x["avg_cost"], x["price"],
             x["unrealized_pl_pct"], pct_fund, today_pct))
        if pct_fund >= a.conc:
            flags.append("%s is %.1f%% of fund (>= CONCENTRATION_FLAG_PCT %.0f) - written justification required"
                         % (x["ticker"], pct_fund, a.conc))
        if x["unrealized_pl_pct"] <= -a.dd:
            flags.append("%s is %.1f%% from cost (<= -DRAWDOWN_TRIGGER_PCT %.0f) - written reassessment required this round"
                         % (x["ticker"], x["unrealized_pl_pct"], a.dd))
'''
RC_LINE_NEW = '''        line = ("  %-6s %8.2f  %9.2f -> %9.2f  %+7.2f%%  %5.1f%%  %+6.2f%%"
                % (x["ticker"], x["quantity"], x["avg_cost"], x["price"],
                   x["unrealized_pl_pct"], pct_fund, today_pct))
        dd_pct, dd_from = x["unrealized_pl_pct"], "cost"
        if first:
            fl = first.get(x["ticker"])
            if fl:
                fl_pct = 100.0 * (x["price"] - fl) / fl
                line += "  %9.2f  %+7.2f%%" % (fl, fl_pct)
                dd_pct, dd_from = fl_pct, "first-lot cost %.2f" % fl
            else:
                line += "  %9s  %8s" % ("n/a", "n/a")
        w(line)
        if pct_fund >= a.conc:
            flags.append("%s is %.1f%% of fund (>= CONCENTRATION_FLAG_PCT %.0f) - written justification required"
                         % (x["ticker"], pct_fund, a.conc))
        if dd_pct <= -a.dd:
            flags.append("%s is %.1f%% from %s (<= -DRAWDOWN_TRIGGER_PCT %.0f) - written reassessment required this round"
                         % (x["ticker"], dd_pct, dd_from, a.dd))
'''

# ---------------------------------------------------------------- prompts
P_UNITS_OLD = "except DRAWDOWN_* which are percentages from a position's average cost. CASH_FLOOR_PCT applies to NEW-NAME buys only."
P_UNITS_NEW = "except DRAWDOWN_* which are percentages from a position's anchor cost (DRAWDOWN_ANCHOR below). CASH_FLOOR_PCT applies to NEW-NAME buys only."

P_KNOB_OLD = "- NEW_POSITION_FREQUENCY_LIMIT: none\n"
P_KNOB_NEW = ("- NEW_POSITION_FREQUENCY_LIMIT: none\n"
              "- DRAWDOWN_ANCHOR: {ANCHOR}   (average_cost | first_lot. What DRAWDOWN_TRIGGER_PCT is measured from: the platform's average cost, or the fill price of the FIRST lot of the current position - under first_lot an averaged-down add never lowers the reassessment line. round_context prints first@ / fromFirst% when first_lot is set.{ANCHOR_NOTE})\n"
              "- TRIM_TO_FUND: {TRIM}   (on | off. When on, a new name that passes the full quality bar MAY be funded by trimming a held name once deployable cash is below one starter - NEW POSITIONS condition (f).{TRIM_NOTE})\n")
KNOBS = {
    "rocket": ("first_lot", " Set first_lot Oct 16 2026 per the Oct 11 audit: this fund's line had been moving down with every averaged-down add.", "off", ""),
    "bold":   ("average_cost", "", "on", " Set on Oct 16 2026 per the Oct 11 audit: 19 zero-trade sessions with cash at the floor and the semis band full."),
}
P_TOUCH_OLD = "any *_PCT knob, MAX_TRADES_PER_ROUND, MAX_POSITION_SIZE_PCT, ROUND_INTERVAL_MIN"
P_TOUCH_NEW = "any *_PCT knob, MAX_TRADES_PER_ROUND, MAX_POSITION_SIZE_PCT, DRAWDOWN_ANCHOR, TRIM_TO_FUND, ROUND_INTERVAL_MIN"
P_CALL_OLD = "--dd <DRAWDOWN_TRIGGER_PCT> --journal <JOURNAL_READ_LIMIT>\""
P_CALL_NEW = "--dd <DRAWDOWN_TRIGGER_PCT> --dd-anchor <DRAWDOWN_ANCHOR> --journal <JOURNAL_READ_LIMIT>\""
P_NOTE_OLD = "any position down DRAWDOWN_TRIGGER_PCT or more from cost"
P_NOTE_NEW = "any position down DRAWDOWN_TRIGGER_PCT or more from its DRAWDOWN_ANCHOR cost"
P_DD_OLD = "- DRAWDOWN REASSESSMENT RULE: if any position is down DRAWDOWN_TRIGGER_PCT or more FROM AVERAGE COST (per the platform's position P/L), this round must journal"
P_DD_NEW = ("- DRAWDOWN REASSESSMENT RULE: if any position is down DRAWDOWN_TRIGGER_PCT or more FROM ITS ANCHOR COST "
            "(DRAWDOWN_ANCHOR average_cost: the platform's position P/L; first_lot: the first@ / fromFirst% columns round_context prints - "
            "the fill of the lot that opened the position, so averaging down never moves the line; if round_context says first-lot cost is "
            "unavailable, use average cost that round and say so in the entry), this round must journal")
P_NEW_OLD = '(e) do not manufacture activity — "no good idea this round" means no new buys, and that is fine too.'
P_NEW_NEW = ('(e) do not manufacture activity — "no good idea this round" means no new buys, and that is fine too; '
             '(f) TRIM_TO_FUND (when on): when deployable cash (cash above CASH_FLOOR_PCT) is less than one NEW_NAME_TRANCHE_PCT starter '
             'and a new name passes the full quality bar for the active profile, the round MAY fund that starter by trimming a held name the SAME round. '
             'The funding trim comes only from a name trading at or above its no-add ceiling, a name in a group sitting at or above the fund\'s own trim trigger, '
             'or a name showing a gain on the platform - never from a name under an open drawdown reassessment or a repeat-add pause, and never more than the starter costs. '
             'The journal entry states both legs, why the new name is better money from here than the piece sold, and updates both registry lines; '
             'a SPENT deployable number does not close the door on new names while TRIM_TO_FUND is on. One funded starter per round; '
             'MAX_POSITION_SIZE_PCT, MAX_TRADES_PER_ROUND and NEW_NAME_TRANCHE_PCT still apply. When TRIM_TO_FUND is off, a trim may never be journaled as the source of a new-name buy.')

# ---------------------------------------------------------------- tests
PARITY_OLD = '    ("retro maintains notes (own key)", lambda t, k: ("memwrite.py notes %s " % k) in t, None),\n'
PARITY_NEW = PARITY_OLD + '''    # 2026-10-16: audit decisions - DRAWDOWN_ANCHOR (rocket first_lot) and TRIM_TO_FUND (bold on).
    ("DRAWDOWN_ANCHOR knob",          lambda t, k: "- DRAWDOWN_ANCHOR: " in t, None),
    ("  ...rocket first_lot",         lambda t, k: "- DRAWDOWN_ANCHOR: first_lot" in t, ["rocket"]),
    ("  ...others average_cost",      lambda t, k: "- DRAWDOWN_ANCHOR: average_cost" in t, ["ai", "steady", "cruise", "bold"]),
    ("  ...context gets the anchor",  lambda t, k: "--dd-anchor <DRAWDOWN_ANCHOR>" in t, None),
    ("  ...rule measures from anchor", lambda t, k: "FROM ITS ANCHOR COST" in t and "FROM AVERAGE COST" not in t, None),
    ("TRIM_TO_FUND knob",             lambda t, k: "- TRIM_TO_FUND: " in t, None),
    ("  ...bold on",                  lambda t, k: "- TRIM_TO_FUND: on" in t, ["bold"]),
    ("  ...others off",               lambda t, k: "- TRIM_TO_FUND: off" in t, ["ai", "steady", "cruise", "rocket"]),
    ("  ...condition (f) present",    lambda t, k: "(f) TRIM_TO_FUND (when on)" in t, None),
'''
REG_ANCHOR = "\n# 2026-10-16: memwrite length caps (pure helpers, no file touched)\n"
REG_ADD = '''
# 2026-10-16: audit decisions - first-lot drawdown anchor (Rocket) and trim-to-fund (Bold).
_tr = [{"ticker": "X", "side": "BUY", "quantity": 10, "price": 100, "executed_at": "2026-01-01T10:00"},
       {"ticker": "X", "side": "BUY", "quantity": 10, "price": 80, "executed_at": "2026-01-02T10:00"},
       {"ticker": "Y", "side": "BUY", "quantity": 5, "price": 50, "executed_at": "2026-01-01T10:00"},
       {"ticker": "Y", "side": "SELL", "quantity": 5, "price": 40, "executed_at": "2026-01-03T10:00"},
       {"ticker": "Y", "side": "BUY", "quantity": 5, "price": 30, "executed_at": "2026-01-04T10:00"},
       {"ticker": "Z", "side": "BUY", "quantity": 5, "price": 20, "executed_at": "2026-01-01T10:00"},
       {"ticker": "Z", "side": "SELL", "quantity": 2, "price": 25, "executed_at": "2026-01-02T10:00"}]
check("first-lot cost ignores averaged-down adds, resets after a flat, survives a partial trim",
      RC.first_lot_from(_tr) == {"X": 100.0, "Y": 30.0, "Z": 20.0}, str(RC.first_lot_from(_tr)))
rc, out = run(["round_context.py", "rocket", "--conc", "35", "--dd", "25", "--dd-anchor", "first_lot", "--ignore-gate"])
check("round_context --dd-anchor first_lot prints first-lot columns",
      rc == 0 and "DRAWDOWN_ANCHOR first_lot" in out and "first@" in out, "%d bytes" % len(out))
rc, out = run(["round_context.py", "rocket", "--conc", "35", "--dd", "25", "--ignore-gate"])
check("round_context default anchor stays average cost", rc == 0 and "first@" not in out)
''' + REG_ANCHOR


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def fund_key(p):
    d = os.path.basename(os.path.dirname(p))
    return "ai" if d == "ai-trading" else d.replace("ai-trading-", "")


def edits():
    e = [(RC, RC_GET_OLD, RC_GET_NEW, 1), (RC, RC_ARG_OLD, RC_ARG_NEW, 1),
         (RC, RC_POS_OLD, RC_POS_NEW, 1), (RC, RC_LINE_OLD, RC_LINE_NEW, 1),
         (PAR, PARITY_OLD, PARITY_NEW, 1), (REG, REG_ANCHOR, REG_ADD, 1)]
    for p in PROMPTS:
        anchor, anote, trim, tnote = KNOBS.get(fund_key(p), ("average_cost", "", "off", ""))
        knob = (P_KNOB_NEW.replace("{ANCHOR_NOTE}", anote).replace("{ANCHOR}", anchor)
                .replace("{TRIM_NOTE}", tnote).replace("{TRIM}", trim))
        e += [(p, P_UNITS_OLD, P_UNITS_NEW, 1), (p, P_KNOB_OLD, knob, 1), (p, P_TOUCH_OLD, P_TOUCH_NEW, 1),
              (p, P_CALL_OLD, P_CALL_NEW, 1), (p, P_NOTE_OLD, P_NOTE_NEW, 1), (p, P_DD_OLD, P_DD_NEW, 1),
              (p, P_NEW_OLD, P_NEW_NEW, 1)]
    return e


def main():
    if "--restore" in sys.argv:
        for p in {x[0] for x in edits()}:
            baks = sorted(f for f in os.listdir(ARCHIVE) if f.startswith(key_of(p) + "." + TAG + ".bak."))
            if baks:
                shutil.copy2(os.path.join(ARCHIVE, baks[-1]), p); print("restored", p)
        return
    dry = "--apply" not in sys.argv
    texts, problems = {}, []
    for p, old, new, n in edits():
        t = texts.get(p) or open(p, encoding="utf-8").read()
        c = t.count(old)
        if c != n:
            problems.append("%s: %d found, expected %d: %r" % (key_of(p), c, n, old[:70]))
        else:
            texts[p] = t.replace(old, new)
    if problems:
        print("ABORT - nothing written:"); [print("  " + x) for x in problems]; sys.exit(1)
    for p in (RC, PAR, REG):
        tmp = p + ".patchcheck"
        open(tmp, "w").write(texts[p])
        try:
            py_compile.compile(tmp, doraise=True)
        finally:
            os.remove(tmp)
    if dry:
        print("DRY RUN OK - %d files, all anchors found, python compiles; re-run with --apply" % len(texts)); return
    for p, t in texts.items():
        shutil.copy2(p, os.path.join(ARCHIVE, "%s.%s.bak.%s" % (key_of(p), TAG, STAMP)))
        open(p, "w", encoding="utf-8").write(t)
        print("patched", p)


if __name__ == "__main__":
    main()

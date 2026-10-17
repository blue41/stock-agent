#!/usr/bin/env python3
"""2026-10-16 (evening) audit items 2 and 3, Ian: "do them all except 1".  DRY RUN unless --apply; --restore undoes.

2. REPEAT-ADD PAUSE lifts on PRICE RECOVERY only (all five prompts).
   Before: the third same-band fill paused the add level until a re-underwrite; a REAFFIRM lifted
   the pause for one more fill. The audit (Cruise JPM) showed a REAFFIRM lets the averaging-down
   continue on the strength of the fund's own re-statement of its thesis. Now the pause lifts only
   when the name has CLOSED above the top of the paused band - the market confirming it - and a
   MOVE to a lower band carries the paused count instead of starting fresh. Re-underwrites are
   still due; they just cannot lift the pause. Prospective: pauses already closed stay closed.

3. DRAWDOWN_ANCHOR gains `stricter` (Rocket set to it; others unchanged at average_cost).
   first_lot alone is the looser line for a name that averaged UP (Rocket RKLB: first lot 62.70,
   add 71.45 -> -18.9% from first lot vs -21.9% from average). stricter = whichever of average
   cost / first-lot cost is further below. round_context computes both and says which one fired.
"""
import glob, os, shutil, sys, datetime, py_compile

ROOT = os.path.expanduser("~/dev/stock-agent")
SCHED = glob.glob(os.path.expanduser("~/Documents/Documents*-*Mac/Claude/Scheduled"))[0]
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "decisions1016b"

RC = os.path.join(ROOT, "ops", "round_context.py")
PAR = os.path.join(ROOT, "ops", "verify_prompt_parity.py")
REG = os.path.join(ROOT, "ops", "regression_test.py")
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))

# ---------------------------------------------------------------- round_context.py
RC_ARG_OLD = '''    ap.add_argument("--dd-anchor", choices=["average_cost", "first_lot"], default="average_cost",
'''
RC_ARG_NEW = '''    ap.add_argument("--dd-anchor", choices=["average_cost", "first_lot", "stricter"], default="average_cost",
'''
RC_POS_OLD = '''    if a.dd_anchor == "first_lot":
        try:
            first = first_lot_costs(portfolio)
            w("DRAWDOWN_ANCHOR first_lot: the drawdown line is measured from each position's FIRST-lot fill "
              "(first@ / fromFirst% below), not average cost - averaging down never moves it.")
'''
RC_POS_NEW = '''    if a.dd_anchor in ("first_lot", "stricter"):
        try:
            first = first_lot_costs(portfolio)
            if a.dd_anchor == "first_lot":
                w("DRAWDOWN_ANCHOR first_lot: the drawdown line is measured from each position's FIRST-lot fill "
                  "(first@ / fromFirst% below), not average cost - averaging down never moves it.")
            else:
                w("DRAWDOWN_ANCHOR stricter: the drawdown line is measured from average cost OR the FIRST-lot fill "
                  "(first@ / fromFirst% below), whichever is further below - averaging down never loosens it, "
                  "and neither does averaging up. RULE FLAGS say which one fired.")
'''
RC_LINE_OLD = '''                line += "  %9.2f  %+7.2f%%" % (fl, fl_pct)
                dd_pct, dd_from = fl_pct, "first-lot cost %.2f" % fl
'''
RC_LINE_NEW = '''                line += "  %9.2f  %+7.2f%%" % (fl, fl_pct)
                if a.dd_anchor == "first_lot" or fl_pct <= x["unrealized_pl_pct"]:
                    dd_pct, dd_from = fl_pct, "first-lot cost %.2f%s" % (fl, " (the stricter of the two)" if a.dd_anchor == "stricter" else "")
                else:
                    dd_from = "cost (the stricter of the two; first lot %.2f is the looser line)" % fl
'''

# ---------------------------------------------------------------- prompts (all five)
P_KNOB_OLD = ("(average_cost | first_lot. What DRAWDOWN_TRIGGER_PCT is measured from: the platform's average cost, or the fill price of the FIRST lot of the current position - under first_lot an averaged-down add never lowers the reassessment line. round_context prints first@ / fromFirst% when first_lot is set.")
P_KNOB_NEW = ("(average_cost | first_lot | stricter. What DRAWDOWN_TRIGGER_PCT is measured from: the platform's average cost; the fill price of the FIRST lot of the current position (an averaged-down add never lowers the line); or stricter = whichever of those two is further below, which also covers a name that averaged UP, where first-lot is the looser line. round_context prints first@ / fromFirst% for first_lot and stricter.")
P_DD_OLD = "the fill of the lot that opened the position, so averaging down never moves the line; if round_context says first-lot cost is "
P_DD_NEW = "the fill of the lot that opened the position, so averaging down never moves the line; stricter: whichever of those two is further below, as round_context's RULE FLAGS state; if round_context says first-lot cost is "

P_PAUSE_OLD = ("On the THIRD such fill the add level is PAUSED - no further add in that name at any price until a written re-underwrite of it is journaled. "
               "That re-underwrite must do more than confirm there are no negative headlines: it must say WHY the name keeps returning to the band (sector flow, rates, company-specific, or unknown), whether the original thesis still predicts a recovery from here, and what evidence would RETIRE the level. "
               "Outcomes per REUNDERWRITE_OUTCOMES - REAFFIRM lifts the pause for ONE more fill and then it re-arms; MOVE or RETIRE per the normal rules. "
               "Untouched by this rule: the first two fills, adds at a different (lower) registry band, and every other name. "
               "Write 'pause in force' or 'pause lifted (REAFFIRM <date>)' into that name's level-registry line the same round.")
P_PAUSE_NEW = ("On the THIRD such fill the add level is PAUSED - no further add in that name at any price until the PAUSE LIFTS ON PRICE RECOVERY (amended by Ian, Oct 16 2026, per the Oct 11 audit): "
               "the pause lifts only when the name has CLOSED above the top of the paused add band - the market confirming the thesis, not the fund re-stating it - and the band then re-arms with a fresh count. "
               "A written re-underwrite of the name is still due by the next PRE-MARKET BRIEF, and it must do more than confirm there are no negative headlines: say WHY the name keeps returning to the band (sector flow, rates, company-specific, or unknown), whether the original thesis still predicts a recovery from here, and what evidence would RETIRE the level. "
               "But its outcome can no longer lift the pause: REAFFIRM keeps the level and the pause both in force; MOVE to a LOWER band carries the paused count with it (the new band does not start at zero and inherits the pause); RETIRE removes the level. "
               "Untouched by this rule: the first two fills, adds at a different band that was already on the registry before the pause, and every other name. Prospective: a pause closed by a REAFFIRM or MOVE before Oct 16 2026 stays closed; from Oct 19 2026 recovery is the only lift. "
               "Write 'pause in force (since <date>; lifts on a close above <band top>)' or 'pause lifted (recovery <date>: close <px> above <band top>)' into that name's level-registry line the same round.")

# rocket only
P_RK_OLD = "- DRAWDOWN_ANCHOR: first_lot   "
P_RK_NEW = "- DRAWDOWN_ANCHOR: stricter   "
P_RK_NOTE_OLD = " Set first_lot Oct 16 2026 per the Oct 11 audit: this fund's line had been moving down with every averaged-down add."
P_RK_NOTE_NEW = " Set stricter Oct 16 2026 per the Oct 11 audit: this fund's line had been moving down with every averaged-down add, and stricter also keeps a name that averaged up (RKLB) from being loosened."

# ---------------------------------------------------------------- tests
PAR_OLD = '''    ("  ...rocket first_lot",         lambda t, k: "- DRAWDOWN_ANCHOR: first_lot" in t, ["rocket"]),
'''
PAR_NEW = '''    ("  ...rocket stricter",          lambda t, k: "- DRAWDOWN_ANCHOR: stricter" in t, ["rocket"]),
    ("  ...knob offers stricter",     lambda t, k: "average_cost | first_lot | stricter" in t, None),
    # 2026-10-16 evening: the repeat-add pause lifts on price recovery only (a REAFFIRM no longer re-arms it).
    ("pause lifts on recovery only",  lambda t, k: "PAUSE LIFTS ON PRICE RECOVERY" in t and "REAFFIRM lifts the pause" not in t, None),
    ("  ...MOVE carries the count",   lambda t, k: "MOVE to a LOWER band carries the paused count" in t, None),
'''
REG_OLD = '''rc, out = run(["round_context.py", "rocket", "--conc", "35", "--dd", "25", "--ignore-gate"])
check("round_context default anchor stays average cost", rc == 0 and "first@" not in out)
'''
REG_NEW = REG_OLD + '''rc, out = run(["round_context.py", "rocket", "--conc", "35", "--dd", "25", "--dd-anchor", "stricter", "--ignore-gate"])
check("round_context --dd-anchor stricter prints columns and names the stricter line",
      rc == 0 and "DRAWDOWN_ANCHOR stricter" in out and "first@" in out, "%d bytes" % len(out))
'''


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def fund_key(p):
    d = os.path.basename(os.path.dirname(p))
    return "ai" if d == "ai-trading" else d.replace("ai-trading-", "")


def edits():
    e = [(RC, RC_ARG_OLD, RC_ARG_NEW, 1), (RC, RC_POS_OLD, RC_POS_NEW, 1), (RC, RC_LINE_OLD, RC_LINE_NEW, 1),
         (PAR, PAR_OLD, PAR_NEW, 1), (REG, REG_OLD, REG_NEW, 1)]
    for p in PROMPTS:
        e += [(p, P_KNOB_OLD, P_KNOB_NEW, 1), (p, P_DD_OLD, P_DD_NEW, 1), (p, P_PAUSE_OLD, P_PAUSE_NEW, 1)]
        if fund_key(p) == "rocket":
            e += [(p, P_RK_OLD, P_RK_NEW, 1), (p, P_RK_NOTE_OLD, P_RK_NOTE_NEW, 1)]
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

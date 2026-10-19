#!/usr/bin/env python3
"""2026-10-18 decision-performance step 1 and 3 (Ian: "Go"). DRY RUN unless --apply; --restore undoes.

1. DECISION SCORECARD: round_context prints decision_ledger.render() on Friday DAILY RETRO rounds
   (forward returns of this fund's new names, adds, trims, reassess verdicts, REAFFIRMs and
   named candidates vs SPY at +5/+10/+20 sessions and now). The retro reads it before WHAT
   WORKED / WHAT DIDNT and cites it; a lesson the scorecard contradicts is not written.
   The brief's candidate line gets a fixed shape so the ledger can score it:
   "CANDIDATE: TICKER ARMED - ..." / "CANDIDATE: TICKER PASSED - ...".
3. EVENTS block: round_context prints held-name earnings dates (Yahoo) and the BLS/Fed macro
   calendar on brief rounds (ops/event_calendar.py). Prompts stop spending an Alpha Vantage
   EARNINGS_CALENDAR call unless the block says unavailable.
No posture change: nothing here alters what a fund may buy or sell.
"""
import glob, os, shutil, sys, datetime

H = os.path.expanduser("~")
SCHED = glob.glob(H + "/Documents/Documents*-*Mac/Claude/Scheduled")[0]
ARCHIVE = H + "/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive"
PAR = H + "/dev/stock-agent/ops/verify_prompt_parity.py"
REG = H + "/dev/stock-agent/ops/regression_test.py"
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "decisioninputs"
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))

P_AV_OLD = "- ALPHA_VANTAGE_DAILY_BUDGET: "   # per-fund budgets differ; the knob is inserted after that whole line
P_AV_NEW = ("- EVENTS_BLOCK: on   (round_context prints EVENTS on brief rounds: each held name's next earnings date from Yahoo and the "
                       "BLS/Fed macro calendar - CPI, PPI, jobs, JOLTS, FOMC, market closures - for the next 14 days. Use it; do not spend an "
                       "Alpha Vantage EARNINGS_CALENDAR call unless the block says unavailable. A date marked (est), or any name within 3 sessions "
                       "of its print, is confirmed from the company IR page - never from a search summary. Added Oct 18 2026.)\n")
P_CAND_OLD = "CANDIDATE LINE (when NAMED_CANDIDATE is on, one of the bullets, every brief): either ARM one new-name starter"
P_CAND_NEW = ("CANDIDATE LINE (when NAMED_CANDIDATE is on, one of the bullets, every brief; begin the bullet exactly "
              "CANDIDATE: TICKER ARMED - ... or CANDIDATE: TICKER PASSED - ... so the decision ledger can score it): either ARM one new-name starter")
P_RETRO_OLD = "  - WHAT WORKED: bullets citing specific evidence (a rule that fired correctly, a trade already profitable, a reassessment that avoided a loss, a well-timed re-underwrite).\n"
P_RETRO_NEW = ("  - DECISION SCORECARD (Friday retros, from Oct 23 2026): when STEP 1 printed a DECISION SCORECARD block, read it BEFORE writing the two "
               "sections below. It shows what this fund's decisions did afterwards versus SPY - new names, averaging-down adds, trims, reassess "
               "verdicts, REAFFIRMs and the week's named candidates - at +5, +10, +20 sessions and now. Cite its numbers where they bear on a point "
               "(e.g. averaging-down adds 1/4 beat SPY); a lesson the scorecard contradicts is not written; one bullet in WHAT WORKED or WHAT DIDNT "
               "states the single most important scorecard finding of the week. It is evidence for the retro, not a rule, and it never changes a CONFIG knob.\n") + P_RETRO_OLD

PAR_OLD = '    ("  ...candidate line in brief",  lambda t, k: "CANDIDATE LINE (when NAMED_CANDIDATE is on" in t, None),\n'
PAR_NEW = PAR_OLD + '''    ("  ...candidate line has a shape",lambda t, k: "CANDIDATE: TICKER ARMED - ... or CANDIDATE: TICKER PASSED - ..." in t, None),
    # 2026-10-18: decision inputs - EVENTS block in the brief, DECISION SCORECARD in Friday retros.
    ("EVENTS_BLOCK knob",             lambda t, k: "- EVENTS_BLOCK: on" in t, None),
    ("retro reads the scorecard",     lambda t, k: "DECISION SCORECARD (Friday retros" in t, None),
'''
REG_OLD = "\n# 2026-10-16: memwrite length caps (pure helpers, no file touched)\n"
REG_NEW = '''
# 2026-10-18: decision inputs - event calendar (macro table offline) and decision ledger (pure math).
rc, out = run(["event_calendar.py", "--today", "2026-10-26", "--days", "14"])
check("event_calendar lists the Oct 28 FOMC in a window with no held names",
      rc == 0 and out.startswith("EVENTS") and "FOMC decision" in out and "Nov 06" in out, out.split("\\n")[0][:60])
rc, out = run(["event_calendar.py", "--today", "2027-01-20", "--days", "30"])
check("event_calendar warns when its macro table runs out", rc == 0 and "MACRO TABLE ENDS" in out)
import decision_ledger as _dl
_spy = {"2026-01-0%d" % d: 100.0 + d for d in range(1, 10)}          # 9 sessions, SPY +1/day
_px = {"2026-01-0%d" % d: 50.0 + 2 * d for d in range(1, 10)}       # name +2/day
_f = _dl.forward_returns(_px, _spy, "2026-01-02", 54.0)
check("ledger forward returns: +5 sessions from a Jan 2 fill",
      5 in _f and abs(_f[5][0] - 100.0 * (64.0 / 54.0 - 1)) < 1e-9 and abs(_f[5][1] - 100.0 * (107.0 / 102.0 - 1)) < 1e-9, str(_f.get(5)))
check("ledger forward returns: +10 not yet elapsed, now present", 10 not in _f and "now" in _f and 20 not in _f)
_tr = [{"ticker": "X", "side": "BUY", "quantity": 1, "price": 10, "executed_at": "2026-01-02T15:00:00"},
       {"ticker": "X", "side": "BUY", "quantity": 1, "price": 8, "executed_at": "2026-01-03T15:00:00"},
       {"ticker": "X", "side": "BUY", "quantity": 1, "price": 12, "executed_at": "2026-01-04T15:00:00"},
       {"ticker": "X", "side": "SELL", "quantity": 3, "price": 11, "executed_at": "2026-01-05T15:00:00"},
       {"ticker": "X", "side": "BUY", "quantity": 1, "price": 9, "executed_at": "2026-01-06T15:00:00"}]
check("ledger tags lots new / add-below / add-above / sell / new again after a flat",
      [t["kind"] for t in _dl.lots(_tr)] == ["new", "add_below", "add_above", "sell", "new"])
_ents = [{"title": "Pre-Market Brief - Oct 19 2026", "body": "GAME PLAN - CANDIDATE: ASML PASSED - 12 pct above value", "at": "2026-10-19T13:05:00"},
         {"title": "Reassessment - CBRS 135.30 printed, HOLD - 2026-10-16", "body": "x", "at": "2026-10-16T14:37:00"},
         {"title": "Trading Round - SNDK Reassessment After Tepper Exit", "body": "TRACKED INVESTOR SELL. Conclusion: HOLD.", "at": "2026-08-31T14:25:00"}]
_re, _ra, _ca = _dl.parse_journal(_ents, {"CBRS", "SNDK", "ASML"})
check("ledger parses candidate lines and reassess verdicts (body SELL is not a verdict)",
      _ca == [{"ticker": "ASML", "day": "2026-10-19", "status": "PASSED"}] and [r["verdict"] for r in _re] == ["HOLD", "HOLD"], str(_re))
rc, out = run(["round_context.py", "cruise", "--conc", "15", "--dd", "12", "--scorecard", "--ignore-gate"])
check("round_context --scorecard prints the DECISION SCORECARD", rc == 0 and "DECISION SCORECARD - Cruise AI Fund" in out, "%d bytes" % len(out))
rc, out = run(["round_context.py", "cruise", "--conc", "15", "--dd", "12", "--as-of", "2026-11-30 09:05 Mon", "--ignore-gate"], timeout=150)
check("round_context prints EVENTS on a brief round", rc == 0 and "EVENTS (next 14 days" in out, "%d bytes" % len(out))
''' + REG_OLD


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def edits():
    e = [(PAR, PAR_OLD, PAR_NEW, 1), (REG, REG_OLD, REG_NEW, 1)]
    for p in PROMPTS:
        t = open(p, encoding="utf-8").read()
        i = t.find(P_AV_OLD); j = t.find("\n", i)
        av_line = t[i:j + 1] if i >= 0 and j > i else "<<ALPHA_VANTAGE_DAILY_BUDGET line>>"
        e += [(p, av_line, av_line + P_AV_NEW, 1), (p, P_CAND_OLD, P_CAND_NEW, 1), (p, P_RETRO_OLD, P_RETRO_NEW, 1)]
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
    import py_compile
    for p in (PAR, REG):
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

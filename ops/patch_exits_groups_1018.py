#!/usr/bin/env python3
"""Decision-performance items 2 and 4 - PENDING IAN'S WORD. DRY RUN unless --apply; --restore undoes.

2. PROFIT_PROTECT (Bold and Rocket: on since 2026-10-19; others off). The mechanical exit
   counterpart to the add levels: once a held name's peak CLOSE since activation is +20% over
   average cost, a give-back line sits at cost + half the peak gain; a close at or below it sells a
   third at the next trading round, journaled, trade note "profit protection fired". Re-arms from a
   new peak; retired only by a written re-underwrite. Peaks before activation do not count, so no
   name is sold into an existing drawdown on day one (Bold's OKTA/CLS/INTC/SNDK all round-tripped
   already - the rule starts fresh).
4. GROUP_FLAG_PCT (Bold 38, Rocket 35; others off). Themes declared in the memory file as
   'GROUP <name>: T1 T2 ...' are summed by round_context and flagged like a single-name
   concentration. Seeds Bold's semis group and Rocket's AI-infra basket from their own lessons.
"""
import glob, os, re, shutil, sys, datetime

H = os.path.expanduser("~")
SCHED = glob.glob(H + "/Documents/Documents*-*Mac/Claude/Scheduled")[0]
MEM = H + "/Documents/Documents - Mac/Claude/Projects/Stock Finance"
ARCHIVE = MEM + "/memory-archive"
PAR = H + "/dev/stock-agent/ops/verify_prompt_parity.py"
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "exitsgroups"
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))

VALUES = {"bold": ("2026-10-19", "38"), "rocket": ("2026-10-19", "35")}
KNOBS = ("- PROFIT_PROTECT: {PP}   (off | YYYY-MM-DD = on since that date. Mechanical exit discipline computed by round_context from the tape: "
         "a held name is ARMED once its highest CLOSE since that date is +20 pct or more over average cost; its give-back LINE is cost + half the peak gain and only ratchets up; "
         "a CLOSE at or below the line FIRES - see PROFIT PROTECTION RULE. Set Oct 18 2026 for Bold and Rocket after four Bold winners round-tripped with no rule able to act.)\n"
         "- GROUP_FLAG_PCT: {GF}   (off | pct. Themes declared in MEMORY_FILE as lines GROUP <name>: T1 T2 ... are summed from the live book by round_context and printed as GROUP lines; "
         "at or above this pct the group is flagged like a single-name concentration - see GROUP EXPOSURE RULE. Set Oct 18 2026: Bold 38 (its semis band floor), Rocket 35 (its basket falsifier).)\n")
TOUCH_OLD = "DRAWDOWN_ANCHOR, TRIM_TO_FUND, NAMED_CANDIDATE, ROUND_INTERVAL_MIN"
TOUCH_NEW = "DRAWDOWN_ANCHOR, TRIM_TO_FUND, NAMED_CANDIDATE, PROFIT_PROTECT, GROUP_FLAG_PCT, ROUND_INTERVAL_MIN"
CALL_OLD = "--dd-anchor <DRAWDOWN_ANCHOR> --journal <JOURNAL_READ_LIMIT>\""
CALL_NEW = "--dd-anchor <DRAWDOWN_ANCHOR> --profit-protect <PROFIT_PROTECT> --group-flag <GROUP_FLAG_PCT> --journal <JOURNAL_READ_LIMIT>\""
RULE_ANCHOR = "- REPEAT-ADD PAUSE (standing instruction from Ian, Oct 3 2026"
RULES = ("- PROFIT PROTECTION RULE (when PROFIT_PROTECT is a date; Ian, Oct 18 2026): STEP 1 prints a PROFIT PROTECTION block on brief and wrap rounds with each armed name's peak close, line and state. "
         "On FIRED the next trading round SELLS a third of that position (the share count the block names) at the first post-10:00 platform quote, journals it as 'profit protection fired - <name> closed <px> at/below <line>' "
         "and sends the trade with the note profit protection fired (the note is how round_context knows the trim happened and restarts the peak window). This sell is pre-committed: it is not a judgement call, it is not blocked by a game plan that said hold, "
         "and MAX_TRADES_PER_ROUND counts it first. The only way not to sell is a journaled re-underwrite of that name that RETIRES protection by naming what changed in the thesis since the level was armed - price alone is never a reason - and writes 'protection retired <date>' into its registry line; "
         "a retired name does not re-arm until a later re-underwrite re-enables it in writing. After a protection trim the remaining shares keep every other level unchanged. Each brief copies the armed names and their lines into the GAME PLAN sell line.\n"
         "- GROUP EXPOSURE RULE (when GROUP_FLAG_PCT is set; Ian, Oct 18 2026): MEMORY_FILE carries one line per theme in the level-registry section, exactly 'GROUP <name>: T1 T2 ...' (a name may sit in more than one group). "
         "Every new name states in its buy rationale which group it joins (or none) and the brief that buys it updates the GROUP line the same round. STEP 1 prints each group's live pct of fund; at or above GROUP_FLAG_PCT any add inside that group needs a written justification that names the group pct and why more of the theme still has edge, "
         "and the brief's OUR BOOK line carries the group pct. The flag does not force a sale and does not replace the fund's own band or trim rules - it makes sure the theme is seen every round.\n")
PAR_OLD = '    ("retro reads the scorecard",     lambda t, k: "DECISION SCORECARD (Friday retros" in t, None),\n'
PAR_NEW = PAR_OLD + '''    # 2026-10-18: exits and groups - Bold and Rocket on, others off.
    ("PROFIT_PROTECT knob",           lambda t, k: "- PROFIT_PROTECT: " in t, None),
    ("  ...bold/rocket on since",     lambda t, k: "- PROFIT_PROTECT: 2026-10-19" in t, ["bold", "rocket"]),
    ("  ...others off",               lambda t, k: "- PROFIT_PROTECT: off" in t, ["ai", "steady", "cruise"]),
    ("  ...rule + call",              lambda t, k: "PROFIT PROTECTION RULE" in t and "--profit-protect <PROFIT_PROTECT>" in t, None),
    ("GROUP_FLAG_PCT knob",           lambda t, k: "- GROUP_FLAG_PCT: " in t, None),
    ("  ...bold 38 / rocket 35",      lambda t, k: ("- GROUP_FLAG_PCT: 38" in t and k == "bold") or ("- GROUP_FLAG_PCT: 35" in t and k == "rocket"), ["bold", "rocket"]),
    ("  ...others off",               lambda t, k: "- GROUP_FLAG_PCT: off" in t, ["ai", "steady", "cruise"]),
    ("  ...group rule + call",        lambda t, k: "GROUP EXPOSURE RULE" in t and "--group-flag <GROUP_FLAG_PCT>" in t, None),
'''
GROUP_SEED = {"bold": ["GROUP semis: CLS GLW INTC NVDA QCOM SNDK"],
              "rocket": ["GROUP ai-infra-basket: SNDK MU HPE GNRC BWXT BE CBRS", "GROUP basket-plus-RKLB: SNDK MU HPE GNRC BWXT BE CBRS RKLB"]}


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def fund_key(p):
    d = os.path.basename(os.path.dirname(p))
    return "ai" if d == "ai-trading" else d.replace("ai-trading-", "")


def edits():
    e = [(PAR, PAR_OLD, PAR_NEW, 1)]
    for p in PROMPTS:
        t = open(p, encoding="utf-8").read()
        m = re.search(r"^- NAMED_CANDIDATE: (on|off) .*\n", t, re.M)
        pp, gf = VALUES.get(fund_key(p), ("off", "off"))
        knob = KNOBS.replace("{PP}", pp).replace("{GF}", gf)
        e += [(p, m.group(0) if m else "<<NAMED_CANDIDATE line>>", (m.group(0) if m else "") + knob, 1),
              (p, TOUCH_OLD, TOUCH_NEW, 1), (p, CALL_OLD, CALL_NEW, 1), (p, RULE_ANCHOR, RULES + RULE_ANCHOR, 1)]
    for k, lines in GROUP_SEED.items():
        mp = os.path.join(MEM, "stock-agent-%s-fund.md" % k)
        t = open(mp, encoding="utf-8").read()
        anchor = next((ln for ln in t.split("\n") if ln.startswith("Last intraday status:")), None)
        if anchor and not any("GROUP " in ln and ln.strip().startswith("GROUP") for ln in t.split("\n")):
            e.append((mp, anchor, "\n".join(lines) + "\n" + anchor, 1))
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
    if dry:
        print("DRY RUN OK - %d files, all anchors found; re-run with --apply" % len(texts)); return
    for p, t in texts.items():
        shutil.copy2(p, os.path.join(ARCHIVE, "%s.%s.bak.%s" % (key_of(p), TAG, STAMP)))
        open(p, "w", encoding="utf-8").write(t)
        print("patched", p)


if __name__ == "__main__":
    main()

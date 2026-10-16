#!/usr/bin/env python3
"""Two standing instructions from Ian, 2026-10-03, into all five prompts.

1. REPEAT-ADD PAUSE - generalises the rule the Cruise fund wrote for itself on
   Sep 25 after three same-band JPM fills: a third consecutive same-band add
   below first-lot cost pauses the level until a written re-underwrite that
   explains the repeated weakness, not merely the absence of bad news.

2. MEMORY_FILE ON HELD ROUNDS - Rocket was appending a dated "held:" line on
   ~22 rounds a day (its own lesson told it to), regrowing the file ~11 KB a
   session and spending a write turn every 20 minutes. Held rounds with no
   state change now write nothing; carry-forward observations live in ONE
   replaceable "Last intraday status:" line.

Both insert as new bullets next to existing, identical anchors. Exact-match or
the prompt is skipped and reported; backups go to the memory archive.
"""
import os, shutil, sys, time

SCHED = os.path.expanduser("~/Documents/Documents - Mac/Claude/Scheduled")
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
TASKS = ["ai-trading", "ai-trading-steady", "ai-trading-cruise", "ai-trading-bold", "ai-trading-rocket"]

ANCHOR_1 = "- LEVEL RE-UNDERWRITE RULE (per [LEVELS]"
PAUSE = (
    "- REPEAT-ADD PAUSE (standing instruction from Ian, Oct 3 2026; the rule the Cruise fund wrote for itself on Sep 25 "
    "after three same-band JPM fills, now binding on every fund): count consecutive adds of the SAME name filled inside the "
    "SAME add band while the name trades below its FIRST lot's cost. On the THIRD such fill the add level is PAUSED - no "
    "further add in that name at any price until a written re-underwrite of it is journaled. That re-underwrite must do "
    "more than confirm there are no negative headlines: it must say WHY the name keeps returning to the band (sector flow, "
    "rates, company-specific, or unknown), whether the original thesis still predicts a recovery from here, and what "
    "evidence would RETIRE the level. Outcomes per REUNDERWRITE_OUTCOMES - REAFFIRM lifts the pause for ONE more fill and "
    "then it re-arms; MOVE or RETIRE per the normal rules. Untouched by this rule: the first two fills, adds at a different "
    "(lower) registry band, and every other name. Write 'pause in force' or 'pause lifted (REAFFIRM <date>)' into that "
    "name's level-registry line the same round.\n"
)

ANCHOR_2 = "- If you did not trade and no rule state changed, do NOT journal"
MEMORY = (
    "- MEMORY_FILE ON HELD ROUNDS (standing instruction from Ian, Oct 3 2026): a held round with no trade, no fired rule "
    "and no level change writes NOTHING to MEMORY_FILE. The journal is the history and the level registry is the state; a "
    "dated 'held, no state change' line is noise that regrows the file and costs a write turn every 20 minutes (Rocket: "
    "~22 such lines a day, six condenses in eight days). If a round learns something the NEXT round needs that is not "
    "already in the registry or the journal - a trigger window opened or closed, a quote-verification result that gates a "
    "level, a verification left unfinished - keep it in ONE line beginning 'Last intraday status:' placed just below the "
    "level registry, and REPLACE that line in place with memwrite.py replace; never append a new dated line for it. "
    "Registry changes (a new level, a re-underwrite outcome, pause in force / lifted) are written the same round, also via "
    "replace. This overrides any lesson in MEMORY_FILE that tells a held round to append a per-round status line.\n"
)


def main():
    apply = "--apply" in sys.argv
    stamp = time.strftime("%Y%m%d-%H%M%S")
    os.makedirs(ARCHIVE, exist_ok=True)
    for t in TASKS:
        p = os.path.join(SCHED, t, "SKILL.md")
        s = open(p, encoding="utf-8").read()
        if "REPEAT-ADD PAUSE" in s and "MEMORY_FILE ON HELD ROUNDS" in s:
            print("%-20s already patched" % t); continue
        lines = s.split("\n")
        i1 = [i for i, l in enumerate(lines) if l.startswith(ANCHOR_1)]
        i2 = [i for i, l in enumerate(lines) if l.startswith(ANCHOR_2)]
        if len(i1) != 1 or len(i2) != 1:
            print("%-20s SKIP - anchors %d/%d" % (t, len(i1), len(i2))); continue
        # insert the new bullet directly ABOVE each anchor (later index first so the
        # earlier one does not shift). The ai-trading prompt separates bullets with
        # blank lines - inserting above the anchor keeps whatever separator precedes it.
        for idx, text in sorted(((i1[0], PAUSE), (i2[0], MEMORY)), reverse=True):
            lines.insert(idx, text.rstrip("\n"))
        out = "\n".join(lines)
        if apply:
            shutil.copy2(p, os.path.join(ARCHIVE, "%s.SKILL.md.bak.%s" % (t, stamp)))
            open(p, "w", encoding="utf-8").write(out)
        print("%-20s %s" % (t, "patched" if apply else "would patch"))
    if not apply:
        print("\ndry run - pass --apply to write")


if __name__ == "__main__":
    main()

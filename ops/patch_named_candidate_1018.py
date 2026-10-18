#!/usr/bin/env python3
"""2026-10-18 NAMED_CANDIDATE knob (Ian: yes - the AI Fund should look for new ideas each morning).
DRY RUN unless --apply; --restore undoes.

The AI Fund has not traded since Aug 12. Its briefs restrict buys to registry levels that sit 8-15 pct
below spot and write "no new names" without naming anything it looked at. Funding is not the block
(cash 20 pct vs a 15 pct floor = one starter). So, when NAMED_CANDIDATE is on, every PRE-MARKET BRIEF
either ARMS one new-name starter or NAMES one specific candidate it scanned and why it failed the
profile bar. 0 trades stays valid. AI Fund: on. Others: off (Rocket does this through its own lesson;
Cruise deferred by Ian on Oct 16).
"""
import glob, os, re, shutil, sys, datetime

H = os.path.expanduser("~")
SCHED = glob.glob(H + "/Documents/Documents*-*Mac/Claude/Scheduled")[0]
ARCHIVE = H + "/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive"
PAR = H + "/dev/stock-agent/ops/verify_prompt_parity.py"
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "namedcandidate"
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))

KNOB = ("- NAMED_CANDIDATE: {VAL}   (on | off. When on, every PRE-MARKET BRIEF either ARMS one new-name starter or NAMES one specific "
        "candidate it scanned and why it failed the active profile bar - see the GAME PLAN candidate line. It forces looking, not buying.{NOTE})\n")
NOTE = {"ai": " Set on Oct 18 2026 by Ian: no trade since Aug 12 with briefs writing no-new-names unexamined while one starter of cash sat free."}
TOUCH_OLD = "MAX_POSITION_SIZE_PCT, DRAWDOWN_ANCHOR, TRIM_TO_FUND, ROUND_INTERVAL_MIN"
TOUCH_NEW = "MAX_POSITION_SIZE_PCT, DRAWDOWN_ANCHOR, TRIM_TO_FUND, NAMED_CANDIDATE, ROUND_INTERVAL_MIN"
GP_OLD = ("  - GAME PLAN: 3-5 bullets stating today's intentions in plain terms — what would make us buy, what would make us sell, levels being watched, "
          "what we plan to ignore. Frame these consistently with the active RISK_PROFILE posture. These become pre-committed guidance for today's trading rounds.")
GP_NEW = GP_OLD + (" CANDIDATE LINE (when NAMED_CANDIDATE is on, one of the bullets, every brief): either ARM one new-name starter - the name, "
          "why it should make money under the active posture, the tranche sized to conviction (NEW_NAME_TRANCHE_PCT is the cap), the entry (a pullback level "
          "or a first-post-10:00 strength leg under CHASE_GUARD_INTRADAY_PCT) and the source that verified the thesis fact - or NAME one specific candidate "
          "scanned this morning and the reason it failed the bar (price vs value, no catalyst, thesis fact unverified, posture mismatch). Sourcing comes from "
          "what the brief already holds: the ARK TRADES block, Massive sector news, the earnings calendar, one Alpha Vantage fundamentals call. "
          "A bare no-new-names line with no named candidate is not a valid game plan while the knob is on; an armed starter is kept through its window and the "
          "trading rounds execute it only when its entry condition is met; 0 trades remains a valid outcome every day.")
PAR_OLD = '    ("  ...no Cowork-era tool name",   lambda t, k: t.count("mcp__remote-devices__") == 1, None),   # only the historical note on the knob line\n'
PAR_NEW = PAR_OLD + '''    # 2026-10-18: NAMED_CANDIDATE - the AI Fund's brief must arm or name-and-reject one new idea each morning.
    ("NAMED_CANDIDATE knob",          lambda t, k: "- NAMED_CANDIDATE: " in t, None),
    ("  ...ai on",                    lambda t, k: "- NAMED_CANDIDATE: on" in t, ["ai"]),
    ("  ...others off",               lambda t, k: "- NAMED_CANDIDATE: off" in t, ["steady", "cruise", "bold", "rocket"]),
    ("  ...candidate line in brief",  lambda t, k: "CANDIDATE LINE (when NAMED_CANDIDATE is on" in t, None),
'''


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def fund_key(p):
    d = os.path.basename(os.path.dirname(p))
    return "ai" if d == "ai-trading" else d.replace("ai-trading-", "")


def edits():
    e = [(PAR, PAR_OLD, PAR_NEW, 1)]
    for p in PROMPTS:
        t = open(p, encoding="utf-8").read()
        m = re.search(r"^- TRIM_TO_FUND: (on|off) .*\n", t, re.M)
        if not m:
            e.append((p, "<<TRIM_TO_FUND knob line>>", "", 1)); continue
        k = fund_key(p)
        knob = KNOB.replace("{VAL}", "on" if k == "ai" else "off").replace("{NOTE}", NOTE.get(k, ""))
        e += [(p, m.group(0), m.group(0) + knob, 1), (p, TOUCH_OLD, TOUCH_NEW, 1), (p, GP_OLD, GP_NEW, 1)]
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

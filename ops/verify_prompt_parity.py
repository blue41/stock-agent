#!/usr/bin/env python3
"""Did every scheduled ai-trading prompt get every change?

"All five updated" is not quite the right claim: two changes are deliberately
fund-specific (the retro condense helper, and the AI Fund's level-registry
bootstrap). This tabulates every change against every fund and marks an expected
exception as PASS only where it is expected, so real drift cannot hide behind
"that one is different on purpose".

Exit 1 on any drift.
"""
import glob, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memwrite as _memwrite

SCHED = glob.glob(os.path.expanduser("~/Documents/Documents*-*Mac/Claude/Scheduled"))[0]
FUNDS = {"ai-trading": "ai", "ai-trading-steady": "steady", "ai-trading-cruise": "cruise",
         "ai-trading-bold": "bold", "ai-trading-rocket": "rocket"}

# 2026-11-04: Mail.app was dropped and email moved to the Gmail connector in the
# four ENABLED prompts only. ai-trading-steady has been disabled since 2026-08-31
# and was deliberately left on the old Mail wording, so every transport check here
# is scoped to GMAIL_FUNDS - steady shows n/a, not drift. If steady is ever
# re-enabled it must be switched over FIRST: as written, it would try Mail.app.
GMAIL_FUNDS = ["ai", "cruise", "bold", "rocket"]

# (label, predicate(text, key) -> bool, applies_to)  applies_to: None = all funds
CHECKS = [
    ("STEP 1 one-call context",      lambda t, k: "STEP 1 — ONE-CALL ROUND CONTEXT" in t, None),
    ("  ...with its own fund key",   lambda t, k: ("round_context.py %s " % k) in t, None),
    ("STEP 2 remaining context",     lambda t, k: "STEP 2 — REMAINING CONTEXT" in t, None),
    ("STEP E one-call notify",       lambda t, k: ("notify.py %s " % k) in t, None),
    ("history.py escape hatch",      lambda t, k: ("history.py %s " % k) in t, None),
    ("never-skip-a-check rule",      lambda t, k: "NEVER let a thin digest" in t, None),
    ("connector output discipline",  lambda t, k: "CONNECTOR OUTPUT DISCIPLINE" in t, None),
    # expected cap comes from memwrite.cap_for() (rocket 100000, others 50000) so it can't drift from the code
    ("MEMORY_FILE_MAX_BYTES per fund", lambda t, k: ("MEMORY_FILE_MAX_BYTES: %d." % _memwrite.cap_for(k)) in t, None),
    ("retro --tldr args",            lambda t, k: "--tldr 12" in t, None),
    # 2026-09-24: the email fallback SENDS via Gmail (drafts sat unsent Sep 22-23),
    # and only when notify.py confirms Mail did not deliver.
    ("Gmail fallback sends, not drafts", lambda t, k: "Gmail connector send_message" in t
                                                  and "FALLBACK: Gmail connector create_draft" not in t, None),
    # Mail-era fallback wording: gone from the enabled four, still in disabled steady.
    ("fallback keyed to notify.py line", lambda t, k: "EMAIL FALLBACK NEEDED" in t, ["steady"]),
    ("no improvised probe emails",       lambda t, k: "never send test, probe or diagnostic emails" in t, None),
    # 2026-11-04 Ian: email transport is the Gmail connector; Mail.app is gone.
    ("email transport is Gmail (Nov 4)", lambda t, k: "TRANSPORT: Gmail connector send_message" in t,
                                          GMAIL_FUNDS),
    ("  ...no Mail.app transport left",  lambda t, k: "Mac Mail app via AppleScript" not in t,
                                          GMAIL_FUNDS),
    ("  ...reads the hand-off block",    lambda t, k: "===== GMAIL SEND REQUIRED" in t
                                                  and "GMAIL_EMAIL {json}" in t, GMAIL_FUNDS),
    ("  ...records the send outcome",    lambda t, k: "notify.py record-send <id> ok --message-id" in t
                                                  and 'record-send <id> fail --error' in t, GMAIL_FUNDS),
    ("  ...a failed send continues",     lambda t, k: "log FAILED for that channel in STEP 5 and CONTINUE" in t,
                                          GMAIL_FUNDS),
    ("  ...one attempt, no retry",       lambda t, k: "one send_message attempt per email, per round" in t,
                                          GMAIL_FUNDS),
    ("  ...no Mail.app improvising",     lambda t, k: "do not open Mail.app or write AppleScript" in t,
                                          GMAIL_FUNDS),
    ("repeat-add pause rule (Oct 3)",  lambda t, k: "REPEAT-ADD PAUSE (standing instruction from Ian, Oct 3 2026" in t, None),
    ("held rounds write nothing (Oct 3)", lambda t, k: "MEMORY_FILE ON HELD ROUNDS (standing instruction from Ian, Oct 3 2026)" in t, None),
    ("  ...single Last-intraday line", lambda t, k: "Last intraday status:" in t, None),
    # 2026-10-15: Japanese email on trades only (notify.py enforces it too).
    ("ja email trades only (Oct 15)",  lambda t, k: "JAPANESE EMAIL IS TRADES ONLY" in t
                                                  and "TRIGGERS: trade executed only" in t, None),
    ("  ...payload carries kind",      lambda t, k: '\\"kind\\": \\"trade|brief|wrap|retro\\"' in t, None),
    ("  ...no JA wrap subject",        lambda t, k: "引け後まとめ" not in t, None),
    ("zh URL via notify_config",     lambda t, k: "notify_config.json" in t, None),
    ("no inline ngrok URL",          lambda t, k: "ngrok-free.app" not in t, None),
    ("404 = dead tunnel wording",    lambda t, k: "TUNNEL IS OFFLINE" in t, None),
    # deliberately fund-specific
    ("retro calls condense_memory",  lambda t, k: "condense_memory.py %s " % k in t, None),
    # 2026-10-16: length enforcement - condense on every retro, caps named in the prompt.
    ("condense on EVERY retro",       lambda t, k: "On EVERY DAILY RETRO round, condense it" in t, None),
    ("LESSON_BULLET_MAX_BYTES 400",   lambda t, k: "LESSON_BULLET_MAX_BYTES 400" in t, None),
    ("RETRO_NOTE_MAX_BYTES 800",      lambda t, k: "RETRO_NOTE_MAX_BYTES 800" in t, None),
    # 2026-10-16: OPERATING NOTES block - knob, STEP 2 read, retro maintenance step with the fund key.
    ("OPERATING_NOTES knob",          lambda t, k: "- OPERATING_NOTES: on" in t, None),
    ("STEP 2 reads operating notes",  lambda t, k: "and its OPERATING NOTES block" in t, None),
    ("retro maintains notes (own key)", lambda t, k: ("memwrite.py notes %s " % k) in t, None),
    # 2026-10-16: audit decisions - DRAWDOWN_ANCHOR (rocket first_lot) and TRIM_TO_FUND (bold on).
    ("DRAWDOWN_ANCHOR knob",          lambda t, k: "- DRAWDOWN_ANCHOR: " in t, None),
    ("  ...rocket stricter",          lambda t, k: "- DRAWDOWN_ANCHOR: stricter" in t, ["rocket"]),
    ("  ...knob offers stricter",     lambda t, k: "average_cost | first_lot | stricter" in t, None),
    # 2026-10-16 evening: the repeat-add pause lifts on price recovery only (a REAFFIRM no longer re-arms it).
    ("pause lifts on recovery only",  lambda t, k: "PAUSE LIFTS ON PRICE RECOVERY" in t and "REAFFIRM lifts the pause" not in t, None),
    ("  ...MOVE carries the count",   lambda t, k: "MOVE to a LOWER band carries the paused count" in t, None),
    # 2026-10-16: the prompts name the Claude Code tool directly; the Cowork-era name is gone.
    ("ACCESS_CHANNEL = local tool",    lambda t, k: "- ACCESS_CHANNEL: mcp__Control_your_Mac__osascript" in t, None),
    ("  ...no Cowork-era tool name",   lambda t, k: t.count("mcp__remote-devices__") == 1, None),   # only the historical note on the knob line
    # 2026-10-18: NAMED_CANDIDATE - the AI Fund's brief must arm or name-and-reject one new idea each morning.
    ("NAMED_CANDIDATE knob",          lambda t, k: "- NAMED_CANDIDATE: " in t, None),
    ("  ...ai/bold/rocket on",        lambda t, k: "- NAMED_CANDIDATE: on" in t, ["ai", "bold", "rocket"]),
    ("  ...steady/cruise off",        lambda t, k: "- NAMED_CANDIDATE: off" in t, ["steady", "cruise"]),
    ("  ...candidate line in brief",  lambda t, k: "CANDIDATE LINE (when NAMED_CANDIDATE is on" in t, None),
    ("  ...candidate line has a shape",lambda t, k: "CANDIDATE: TICKER ARMED - ... or CANDIDATE: TICKER PASSED - ..." in t, None),
    # 2026-10-18: decision inputs - EVENTS block in the brief, DECISION SCORECARD in Friday retros.
    ("EVENTS_BLOCK knob",             lambda t, k: "- EVENTS_BLOCK: on" in t, None),
    ("retro reads the scorecard",     lambda t, k: "DECISION SCORECARD (Friday retros" in t, None),
    # 2026-10-18: exits and groups - Bold and Rocket on, others off.
    ("PROFIT_PROTECT knob",           lambda t, k: "- PROFIT_PROTECT: " in t, None),
    ("  ...bold/rocket on since",     lambda t, k: "- PROFIT_PROTECT: 2026-10-21" in t, ["bold", "rocket"]),
    ("  ...others off",               lambda t, k: "- PROFIT_PROTECT: off" in t, ["ai", "steady", "cruise"]),
    ("  ...rule + call",              lambda t, k: "PROFIT PROTECTION RULE" in t and "--profit-protect <PROFIT_PROTECT>" in t, None),
    ("GROUP_FLAG_PCT knob",           lambda t, k: "- GROUP_FLAG_PCT: " in t, None),
    ("  ...bold 38 / rocket 35",      lambda t, k: ("- GROUP_FLAG_PCT: 38" in t and k == "bold") or ("- GROUP_FLAG_PCT: 35" in t and k == "rocket"), ["bold", "rocket"]),
    ("  ...others off",               lambda t, k: "- GROUP_FLAG_PCT: off" in t, ["ai", "steady", "cruise"]),
    ("  ...group rule + call",        lambda t, k: "GROUP EXPOSURE RULE" in t and "--group-flag <GROUP_FLAG_PCT>" in t, None),
    ("  ...others average_cost",      lambda t, k: "- DRAWDOWN_ANCHOR: average_cost" in t, ["ai", "steady", "cruise", "bold"]),
    ("  ...context gets the anchor",  lambda t, k: "--dd-anchor <DRAWDOWN_ANCHOR>" in t, None),
    ("  ...rule measures from anchor", lambda t, k: "FROM ITS ANCHOR COST" in t and "FROM AVERAGE COST" not in t, None),
    ("TRIM_TO_FUND knob",             lambda t, k: "- TRIM_TO_FUND: " in t, None),
    ("  ...bold on",                  lambda t, k: "- TRIM_TO_FUND: on" in t, ["bold"]),
    ("  ...others off",               lambda t, k: "- TRIM_TO_FUND: off" in t, ["ai", "steady", "cruise", "rocket"]),
    ("  ...condition (f) present",    lambda t, k: "(f) TRIM_TO_FUND (when on)" in t, None),
    # 2026-10-15: the AI Fund condense EXCEPTION is gone (memory split out of the platform file).
    ("no condense EXCEPTION left",   lambda t, k: "EXCEPTION FOR THIS FUND" not in t, None),
    ("ai: level registry bootstrap", lambda t, k: "Level registry (AI Fund)" in t, ["ai"]),
    ("ai: no-invented-level rule",   lambda t, k: "NEVER invent a level to fill a blank" in t, ["ai"]),
    # things that must be GONE
    ("no stale journal curl",        lambda t, k: "Read the latest journal entries:" not in t, None),
    ("no stale mark-the-book",       lambda t, k: "Mark the book:" not in t, None),
    ("no stale mail osascript",      lambda t, k: "tell m to send" not in t, None),
]

texts = {}
for task, key in FUNDS.items():
    p = os.path.join(SCHED, task, "SKILL.md")
    texts[key] = open(p, encoding="utf-8").read() if os.path.exists(p) else None

order = ["ai", "steady", "cruise", "bold", "rocket"]
print("%-32s %s" % ("change", "  ".join("%-7s" % k for k in order)))
print("-" * 32 + "  " + "-" * (9 * len(order)))
drift = 0
for label, pred, applies in CHECKS:
    cells = []
    for k in order:
        t = texts.get(k)
        if t is None:
            cells.append("MISSING")
            drift += 1
            continue
        expected = (applies is None) or (k in applies)
        got = pred(t, k)
        if expected and got:
            cells.append("yes")
        elif not expected and not got:
            cells.append("n/a")
        elif not expected and got:
            cells.append("EXTRA")
            drift += 1
        else:
            cells.append("MISSING")
            drift += 1
    print("%-32s %s" % (label, "  ".join("%-7s" % c for c in cells)))

print("\nlegend: yes = present as intended | n/a = intentionally not applicable | "
      "MISSING/EXTRA = drift")
print("drift: %d" % drift)
sys.exit(1 if drift else 0)

#!/usr/bin/env python3
"""Japanese email on trade notifications only (2026-10-15, Ian's decision).

The JA recipient keeps getting the buy/sell trade emails, and stops getting the
pre-market brief, post-close wrap and daily retro. notify.py enforces it (it
skips email-ja for any non-trade payload); this tells the five round prompts so
the model stops translating content nobody will receive, and so a SKIPPED line
is read as expected rather than as a failure to work around.

Round prompts, each edit asserted to match exactly once (else the prompt is skipped):
  1. CHANNEL email-ja gets a TRIGGERS line.
  2. STEP E delivers only to channels whose TRIGGERS include this trigger.
  3. The payload carries "kind"; a JAPANESE EMAIL IS TRADES ONLY bullet says what
     to put in subject_ja/body_ja and how to read SKIPPED.
  4. The brief / wrap / retro subject conventions lose their JA subject.
Unscheduled retro-ai-trading* prompts (no task store references them): the JA
recipient line is removed as hygiene.

Dry run by default; --apply writes, backing each prompt up to the memory archive.
--restore <stamp> puts the backups from that run back.
"""
import glob, os, re, shutil, sys, time

SCHED = glob.glob(os.path.expanduser("~/Documents/Documents*-*Mac/Claude/Scheduled"))[0]
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
ROUNDS = ["ai-trading", "ai-trading-steady", "ai-trading-cruise", "ai-trading-bold", "ai-trading-rocket"]
RETROS = ["retro-ai-trading", "retro-ai-trading-steady", "retro-ai-trading-cruise",
          "retro-ai-trading-bold", "retro-ai-trading-rocket"]
TAG = "ja-trades-only"
MARK = "JAPANESE EMAIL IS TRADES ONLY"

TRIGGERS = ("    TRIGGERS: trade executed only (standing instruction from Ian, Oct 15 2026) - never the "
            "pre-market brief, post-close wrap or daily retro")
RULE = (
    "- " + MARK + " (standing instruction from Ian, Oct 15 2026): set \"kind\" in the payload to this "
    "trigger - trade, brief, wrap or retro. On a trade, fill subject_ja and body_ja as usual. On a brief, wrap or "
    "retro, write subject_ja and body_ja as empty strings and do not translate anything into Japanese. notify.py "
    "then prints \"email-ja (...): SKIPPED (trades only; ...)\" - that is expected, not a failure: no Gmail "
    "fallback, no retry, and STEP 5 reports it as skipped (trades only)."
)

# (label, old, new) exact substring edits, each must occur exactly once
SUBS = [
    ("deliver gate",
     "whose ENABLED is yes — one delivery per channel",
     "whose ENABLED is yes and whose TRIGGERS, if listed, include this trigger — one delivery per channel"),
    ("payload kind",
     '{\\"subject_en\\": ..., ',
     '{\\"kind\\": \\"trade|brief|wrap|retro\\", \\"subject_en\\": ..., '),
    ("script sends",
     "The script sends email-en, email-ja and webhook-zh,",
     "The script sends email-en and webhook-zh every time and email-ja on trades only,"),
]
SUBJECT_LINES = ("  - Pre-market brief:", "  - Post-close wrap:", "  - Daily retro:")
JA_SUBJECT = re.compile(r' / JA "[^"]*"')
JA_RECIPIENT = re.compile(r"^  - \S+@\S+ — Japanese\b.*$")


def patch_round(s):
    """Return (new_text, None) or (None, why)."""
    if MARK in s:
        return None, "already patched"
    for label, old, new in SUBS:
        if s.count(old) != 1:
            return None, "anchor '%s' found %d times" % (label, s.count(old))
        s = s.replace(old, new)
    lines = s.split("\n")
    ch = [i for i, l in enumerate(lines) if l == "  CHANNEL email-ja"]
    if len(ch) != 1:
        return None, "CHANNEL email-ja found %d times" % len(ch)
    lang = [i for i in range(ch[0] + 1, min(ch[0] + 8, len(lines))) if lines[i] == "    LANG: Japanese"]
    if len(lang) != 1:
        return None, "LANG: Japanese not under CHANNEL email-ja"
    for prefix in SUBJECT_LINES:
        hit = [i for i, l in enumerate(lines) if l.startswith(prefix)]
        if len(hit) != 1 or len(JA_SUBJECT.findall(lines[hit[0]])) != 1:
            return None, "subject line '%s' not unique or has no single JA part" % prefix.strip()
        lines[hit[0]] = JA_SUBJECT.sub("", lines[hit[0]])
    anchor = [i for i, l in enumerate(lines) if l.startswith("- EMAIL DELIVERY: notify.py")]
    if len(anchor) != 1:
        return None, "EMAIL DELIVERY anchor found %d times" % len(anchor)
    # Inserting above the anchor keeps whatever separator precedes it; the ai-trading
    # prompt separates bullets with blank lines, so mirror that.
    a = anchor[0]
    block = [RULE, ""] if a > 0 and lines[a - 1] == "" else [RULE]
    lines[a:a] = block
    lines.insert(lang[0] + 1, TRIGGERS)   # above the anchor, so its index is unaffected
    return "\n".join(lines), None


def patch_retro(s):
    lines = s.split("\n")
    hit = [i for i, l in enumerate(lines) if JA_RECIPIENT.match(l)]
    if not hit:
        return None, "no JA recipient line (already patched?)"
    if len(hit) != 1:
        return None, "JA recipient line found %d times" % len(hit)
    del lines[hit[0]]
    return "\n".join(lines), None


def restore(stamp):
    for t in ROUNDS + RETROS:
        b = os.path.join(ARCHIVE, "%s.SKILL.md.%s.bak.%s" % (t, TAG, stamp))
        if os.path.exists(b):
            shutil.copy2(b, os.path.join(SCHED, t, "SKILL.md"))
            print("%-26s restored" % t)


def main():
    if "--restore" in sys.argv:
        restore(sys.argv[sys.argv.index("--restore") + 1])
        return
    apply = "--apply" in sys.argv
    stamp = time.strftime("%Y%m%d-%H%M%S")
    os.makedirs(ARCHIVE, exist_ok=True)
    for t, fn in [(t, patch_round) for t in ROUNDS] + [(t, patch_retro) for t in RETROS]:
        p = os.path.join(SCHED, t, "SKILL.md")
        if not os.path.exists(p):
            print("%-26s SKIP - no prompt" % t)
            continue
        out, why = fn(open(p, encoding="utf-8").read())
        if out is None:
            print("%-26s SKIP - %s" % (t, why))
            continue
        if apply:
            shutil.copy2(p, os.path.join(ARCHIVE, "%s.SKILL.md.%s.bak.%s" % (t, TAG, stamp)))
            tmp = p + ".tmp"
            open(tmp, "w", encoding="utf-8").write(out)
            os.replace(tmp, p)
        print("%-26s %s" % (t, "patched" if apply else "would patch"))
    print("\nbackup stamp: %s (--restore %s)" % (stamp, stamp) if apply else "\ndry run - pass --apply to write")


if __name__ == "__main__":
    main()

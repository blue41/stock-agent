#!/usr/bin/env python3
"""2026-10-16 OPERATING NOTES section (Ian approved, option 1). DRY RUN unless --apply; --restore undoes.

The lessons block was doing two jobs: judgement rules AND environment how-to (endpoints that
403, which series to read, journal body limits, per-ticker verification procedures). With the
400 B/bullet cap the how-to was going to be compressed away. It now gets its own bounded,
condense-protected block, and every note carries a verified date so staleness is visible.

memwrite.py        new `notes <fund> --from <file>` command: replaces the block between
                   <!-- OPERATING NOTES START --> / END --> (creates it before the LESSONS block
                   when missing). REFUSES: block > 3000 B, bullet > 300 B, bullet without
                   "(verified YYYY-MM-DD)", delimiter lines inside. `append` keeps the retro note
                   ahead of both blocks; `check` reports notes size and stale (>30 d) notes.
condense_memory.py keeps the notes block whatever its age.
prompts (5)        [RETRO] OPERATING_NOTES knob; STEP 2 reads the block; retro step MAINTAIN
                   OPERATING NOTES (rule vs note, caps, verified tag, 30-day re-check).
tests              parity checks; regression unit-checks for notes_problems.
"""
import glob, os, shutil, sys, datetime, py_compile

ROOT = os.path.expanduser("~/dev/stock-agent")
SCHED = glob.glob(os.path.expanduser("~/Documents/Documents*-*Mac/Claude/Scheduled"))[0]
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "opnotes"

MW = os.path.join(ROOT, "ops", "memwrite.py")
CM = os.path.join(ROOT, "ops", "condense_memory.py")
PAR = os.path.join(ROOT, "ops", "verify_prompt_parity.py")
REG = os.path.join(ROOT, "ops", "regression_test.py")
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))

MW_HELPERS = '''
# --- OPERATING NOTES block (2026-10-16) ---------------------------------------
# Environment facts the rounds rely on (endpoints, data quirks, per-ticker procedures),
# kept apart from the judgement rules in LESSONS LEARNED. Bounded, dated, condense-safe.
N_START, N_END = "<!-- OPERATING NOTES START -->", "<!-- OPERATING NOTES END -->"
NOTES_BLOCK_MAX = 3000
NOTE_BULLET_MAX = 300
NOTE_MAX_AGE_DAYS = 30
_VERIFIED = _re.compile(r"\\(verified (\\d{4}-\\d{2}-\\d{2})\\)")


def split_notes(text):
    """(before, notes_body, after) on the notes delimiter LINES, or None when absent."""
    lines = text.split("\\n")
    try:
        i = next(n for n, l in enumerate(lines) if l.strip() == N_START)
        j = next(n for n, l in enumerate(lines) if l.strip() == N_END)
    except StopIteration:
        return None
    if j < i:
        return None
    return ("\\n".join(lines[:i]), "\\n".join(lines[i + 1:j]), "\\n".join(lines[j + 1:]))


def notes_problems(body):
    """Problems with a proposed notes body; empty when it is within every rule."""
    probs = []
    if START in body or END in body or N_START in body or N_END in body:
        probs.append("contains a delimiter line")
    bullets = split_bullets(body)
    if not bullets:
        probs.append("no bullets (every note is a '- ' bullet)")
    for i, b in enumerate(bullets, 1):
        n = len(b.encode("utf-8"))
        if n > NOTE_BULLET_MAX:
            probs.append("note %d is %d bytes, cap is %d: %s..." % (i, n, NOTE_BULLET_MAX, b[:60].replace("\\n", " ")))
        if not _VERIFIED.search(b):
            probs.append("note %d has no (verified YYYY-MM-DD) tag: %s..." % (i, b[:60].replace("\\n", " ")))
    total = len(body.encode("utf-8"))
    if total > NOTES_BLOCK_MAX:
        probs.append("block is %d bytes, cap is %d" % (total, NOTES_BLOCK_MAX))
    return probs


def stale_notes(body, today=None):
    """Bullets whose verified date is older than NOTE_MAX_AGE_DAYS."""
    today = today or datetime.date.today()
    out = []
    for b in split_bullets(body):
        m = _VERIFIED.search(b)
        if not m:
            continue
        try:
            d = datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if (today - d).days > NOTE_MAX_AGE_DAYS:
            out.append((b[:60].replace("\\n", " "), (today - d).days))
    return out


def cmd_notes(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    body = open(a.getfrom, encoding="utf-8").read().strip("\\n")
    body = "\\n".join(l for l in body.split("\\n") if l.strip())   # one block: no blank lines
    probs = notes_problems(body)
    if probs and not os.environ.get("MEMWRITE_NO_CAP"):
        print("REFUSED: operating notes break the rules (%d bytes total, %d per note, every note tagged (verified YYYY-MM-DD)). Nothing was changed."
              % (NOTES_BLOCK_MAX, NOTE_BULLET_MAX))
        for x in probs:
            print("   - " + x)
        print("   Fix the flagged notes and retry once.")
        return 1
    block = N_START + "\\n" + body + "\\n" + N_END
    parts = split_notes(t)
    if parts is not None:
        before, _, after = parts
        out = before.rstrip("\\n") + "\\n\\n" + block + "\\n" + (("\\n" + after.lstrip("\\n")) if after.strip() else "")
        how = "replaced"
    else:
        lp = split_block(t)
        if lp is None:
            out = t.rstrip("\\n") + "\\n\\n" + block + "\\n"
        else:
            lb, lbody, lafter = lp
            out = (lb.rstrip("\\n") + "\\n\\n" + block + "\\n\\n" + START + "\\n" + lbody + "\\n" + END + "\\n")
            if lafter.strip():
                out += lafter.lstrip("\\n")
        how = "created (ahead of the lessons block)"
    b = backup(p, "notes")
    write_atomic(p, out)
    n = len(split_bullets(body))
    print("operating notes %s: %d notes, %d bytes.  backup: %s" % (how, n, len(body.encode("utf-8")), b))
    for text, age in stale_notes(body):
        print("   STALE (%d days): %s" % (age, text))
    report(p, a.fund)
    return 0

'''

MW_APPEND_OLD = '''    else:
        before, body, after = parts
        # keep the lessons block last: the new text goes ahead of it
        out = (before.rstrip("\\n") + "\\n\\n" + add + "\\n\\n" + START + "\\n" + body + "\\n" + END + "\\n")
'''
MW_APPEND_NEW = '''    else:
        before, body, after = parts
        # keep the lessons block last, and the operating-notes block (if any) just ahead
        # of it: the new text goes ahead of both
        np_ = split_notes(before)
        if np_ is not None:
            nb, nbody, nafter = np_
            before = (nb.rstrip("\\n") + "\\n\\n" + add + "\\n\\n" + N_START + "\\n" + nbody + "\\n" + N_END
                      + (("\\n" + nafter) if nafter.strip() else ""))
            add = ""
        out = (before.rstrip("\\n") + "\\n\\n" + (add + "\\n\\n" if add else "") + START + "\\n" + body + "\\n" + END + "\\n")
'''

MW_CHECK_OLD = '''    for x in lessons_problems(body):
        print("   LESSON_CAP: " + x)
    return 0
'''
MW_CHECK_NEW = '''    for x in lessons_problems(body):
        print("   LESSON_CAP: " + x)
    np_ = split_notes(t)
    if np_ is None:
        print("notes  : no OPERATING NOTES block yet (memwrite.py notes creates it)")
    else:
        nbody = np_[1]
        print("notes  : %d notes, %d bytes (max %d)" % (len(split_bullets(nbody)), len(nbody.encode("utf-8")), NOTES_BLOCK_MAX))
        for text, age in stale_notes(nbody):
            print("   STALE (%d days, re-verify or retire): %s" % (age, text))
        for x in notes_problems(nbody):
            print("   NOTES: " + x)
    return 0
'''

MW_MAIN_OLD = '''    for name in ("check", "read", "replace", "lessons", "append", "prune"):
'''
MW_MAIN_NEW = '''    for name in ("check", "read", "replace", "lessons", "append", "prune", "notes"):
'''
MW_MAIN_OLD2 = '''        if name in ("lessons", "append"):
            s.add_argument("--from", dest="getfrom", required=True)
'''
MW_MAIN_NEW2 = '''        if name in ("lessons", "append", "notes"):
            s.add_argument("--from", dest="getfrom", required=True)
'''
MW_MAIN_OLD3 = '''            "lessons": cmd_lessons, "append": cmd_append, "prune": cmd_prune}[a.cmd](a)
'''
MW_MAIN_NEW3 = '''            "lessons": cmd_lessons, "append": cmd_append, "prune": cmd_prune,
            "notes": cmd_notes}[a.cmd](a)
'''

CM_OLD = '''        if recent or hit:
            keep.append(b)
'''
CM_NEW = '''        # 2026-10-16: the OPERATING NOTES block is kept whatever its age (it carries its
        # own verified dates and its own cap; memwrite.py notes maintains it).
        if b.strip().startswith("<!-- OPERATING NOTES START -->"):
            keep.append(b)
            continue
        if recent or hit:
            keep.append(b)
'''

P_KNOB_OLD = "- LESSON_QUALITY_BAR: specific and actionable, tied to something that actually happened that day"
P_KNOB_NEW = ('- OPERATING_NOTES: on (added Oct 16 2026). A second block in MEMORY_FILE between the exact lines '
              '"<!-- OPERATING NOTES START -->" and "<!-- OPERATING NOTES END -->", sitting just ahead of the LESSONS block. '
              'It holds verified ENVIRONMENT FACTS the rounds rely on - data endpoints that work or 403 on this plan, which series '
              'and rows to read for a check, helper quirks, the journal body limit, per-ticker verification procedures, dated '
              'events. A LESSON is a rule about judgement; a NOTE is a fact about how things work. OPERATING_NOTES_MAX_BYTES 3000, '
              'NOTE_MAX_BYTES 300 per bullet, and every bullet ENDS with (verified YYYY-MM-DD) - the date it was last confirmed '
              'true; NOTE_MAX_AGE_DAYS 30 - a note older than that is re-verified or retired at the retro. Every round reads the '
              'block in STEP 2 and trusts a note only inside its age window.\n'
              "- LESSON_QUALITY_BAR: specific and actionable, tied to something that actually happened that day")

P_READ_OLD = ("- Read project memory file MEMORY_FILE, including its LESSONS LEARNED block (see [RETRO] LESSONS_LOCATION) — "
              "that block is binding standing guidance for this round, alongside the level registry.")
P_READ_NEW = ("- Read project memory file MEMORY_FILE, including its LESSONS LEARNED block (see [RETRO] LESSONS_LOCATION) — "
              "that block is binding standing guidance for this round, alongside the level registry — and its OPERATING NOTES "
              "block (see [RETRO] OPERATING_NOTES): verified how-to facts; trust each note only within NOTE_MAX_AGE_DAYS of its "
              "verified date, otherwise re-check before relying on it.")

P_STEP_OLD = ("  - REFINE LESSONS: per [RETRO] LESSONS_LOCATION and LESSONS_EDIT_SCOPE, merge the candidate lessons into the "
              "LESSONS LEARNED block in MEMORY_FILE per LESSON_CAP; put any config-worthy idea in as a CONFIG SUGGESTION bullet "
              "instead of applying it. This is a plain file edit to MEMORY_FILE — never touch this prompt. If there is nothing "
              "to add or change, say so.")
P_STEP_NEW = (P_STEP_OLD + "\n"
              "  - MAINTAIN OPERATING NOTES: per [RETRO] OPERATING_NOTES. When a lesson has to be shortened to LESSON_CAP, move its "
              "how-to detail (endpoints, series, rows, limits, procedures) into a NOTE instead of dropping it. Add notes for "
              "environment facts learned today; re-verify or retire notes older than NOTE_MAX_AGE_DAYS; keep the block within "
              "OPERATING_NOTES_MAX_BYTES. Write the WHOLE block in one call: python3 $HOME/dev/stock-agent/ops/memwrite.py notes "
              "{KEY} --from <file> (it creates the block on first use, refuses and explains if a cap or a (verified date) tag is "
              "missing - fix and retry once). No CONFIG SUGGESTIONS in notes; those belong in the retro journal entry. If nothing "
              "changed, say so and skip the write.")

PARITY_OLD = '''    ("RETRO_NOTE_MAX_BYTES 800",      lambda t, k: "RETRO_NOTE_MAX_BYTES 800" in t, None),
'''
PARITY_NEW = '''    ("RETRO_NOTE_MAX_BYTES 800",      lambda t, k: "RETRO_NOTE_MAX_BYTES 800" in t, None),
    # 2026-10-16: OPERATING NOTES block - knob, STEP 2 read, retro maintenance step with the fund key.
    ("OPERATING_NOTES knob",          lambda t, k: "- OPERATING_NOTES: on" in t, None),
    ("STEP 2 reads operating notes",  lambda t, k: "and its OPERATING NOTES block" in t, None),
    ("retro maintains notes (own key)", lambda t, k: ("memwrite.py notes %s " % k) in t, None),
'''

REG_ANCHOR = 'check("memwrite leaves a short retro note alone", _mw.trim_note("short note")[1] is False)\n'
REG_ADD = REG_ANCHOR + '''_good = "- Massive /v2/aggs/ticker/X/prev works on this plan; /snapshot is 403 (verified 2026-10-16)"
_badn = "- untagged note that is also way too long " + "y" * 300 + "\\n- fine (verified 2026-10-16)"
check("memwrite accepts a tagged note within caps", _mw.notes_problems(_good) == [])
_q = _mw.notes_problems(_badn)
check("memwrite flags an untagged over-long note",
      any("no (verified" in x for x in _q) and any("note 1 is" in x for x in _q), "; ".join(_q)[:80])
check("memwrite reports a stale note",
      _mw.stale_notes("- old (verified 2026-08-01)", today=__import__("datetime").date(2026, 10, 16)) != [])
'''


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def edits():
    e = [(MW, "\n\ndef cmd_lessons(a):\n", MW_HELPERS + "\ndef cmd_lessons(a):\n", 1),
         (MW, MW_APPEND_OLD, MW_APPEND_NEW, 1),
         (MW, MW_CHECK_OLD, MW_CHECK_NEW, 1),
         (MW, MW_MAIN_OLD, MW_MAIN_NEW, 1),
         (MW, MW_MAIN_OLD2, MW_MAIN_NEW2, 1),
         (MW, MW_MAIN_OLD3, MW_MAIN_NEW3, 1),
         (CM, CM_OLD, CM_NEW, 1),
         (PAR, PARITY_OLD, PARITY_NEW, 1),
         (REG, REG_ANCHOR, REG_ADD, 1)]
    for p in PROMPTS:
        key = os.path.basename(os.path.dirname(p)).replace("ai-trading-", "") if os.path.basename(os.path.dirname(p)) != "ai-trading" else "ai"
        e += [(p, P_KNOB_OLD, P_KNOB_NEW, 1), (p, P_READ_OLD, P_READ_NEW, 1),
              (p, P_STEP_OLD, P_STEP_NEW.replace("{KEY}", key), 1)]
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
    for p in (MW, CM, PAR, REG):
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

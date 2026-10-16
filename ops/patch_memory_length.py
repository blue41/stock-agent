#!/usr/bin/env python3
"""2026-10-16 memory-length enforcement (Ian approved). DRY RUN unless --apply; --restore undoes.

The prompts already say LESSON_CAP = 8 bullets of 1-2 lines and the retro note is a condensed
summary. Nothing enforced it: Rocket's lessons block reached 11.3 KB (bullets up to 2.7 KB),
and Rocket/Bold bump the 50 KB cap every few days because condense keeps lessons intact.

memwrite.py   lessons: REFUSES a block with > 8 bullets, any bullet > 400 B, or > 3200 B total,
                       printing which bullets to shorten (the retro shortens and retries once)
              append : trims a retro note longer than 800 B at a sentence boundary and says so
              check  : lists bullet sizes and flags the over-cap ones
prompts (5)   condense on EVERY retro, not only over cap; the caps named next to LESSON_CAP
              and the retro UPDATE step
tests         parity checks for the new wording; regression unit-checks for the two helpers
"""
import glob, os, shutil, sys, datetime, py_compile

ROOT = os.path.expanduser("~/dev/stock-agent")
SCHED = glob.glob(os.path.expanduser("~/Documents/Documents*-*Mac/Claude/Scheduled"))[0]
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "memlen"

MW = os.path.join(ROOT, "ops", "memwrite.py")
PAR = os.path.join(ROOT, "ops", "verify_prompt_parity.py")
REG = os.path.join(ROOT, "ops", "regression_test.py")
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))

HELPERS = '''
# --- length caps (2026-10-16) ---------------------------------------------------
# The prompts say LESSON_CAP = 8 bullets of 1-2 lines and the retro note is condensed;
# nothing enforced it, so blocks grew to 11 KB and the files sawtoothed against the cap.
LESSONS_MAX_BULLETS = 8
LESSON_BULLET_MAX = 400       # bytes per bullet (about 2 lines)
LESSON_BLOCK_MAX = 3200       # bytes for the whole block
RETRO_NOTE_MAX = 800          # bytes per appended retro note; the journal has the full retro


def split_bullets(body):
    """Bullets are lines starting with '- ' or '* '; other lines continue the previous one."""
    out = []
    for ln in body.split("\\n"):
        if ln.strip().startswith(("- ", "* ")):
            out.append(ln.rstrip())
        elif out and ln.strip():
            out[-1] += "\\n" + ln.rstrip()
    return out


def lessons_problems(body):
    """List of human-readable problems; empty when the block is within every cap."""
    bullets = split_bullets(body)
    probs = []
    if len(bullets) > LESSONS_MAX_BULLETS:
        probs.append("%d bullets, cap is %d - retire %d"
                     % (len(bullets), LESSONS_MAX_BULLETS, len(bullets) - LESSONS_MAX_BULLETS))
    for i, b in enumerate(bullets, 1):
        n = len(b.encode("utf-8"))
        if n > LESSON_BULLET_MAX:
            probs.append("bullet %d is %d bytes, cap is %d: %s..."
                         % (i, n, LESSON_BULLET_MAX, b[:70].replace("\\n", " ")))
    total = len(body.encode("utf-8"))
    if total > LESSON_BLOCK_MAX:
        probs.append("block is %d bytes, cap is %d" % (total, LESSON_BLOCK_MAX))
    return probs


def trim_note(text, cap=RETRO_NOTE_MAX):
    """Trim at the last sentence/line boundary before cap, with a marker. (text, trimmed?)"""
    if len(text.encode("utf-8")) <= cap:
        return text, False
    marker = " ... (trimmed to RETRO_NOTE_MAX_BYTES %d; the full retro is the journal entry)" % cap
    room = cap - len(marker.encode("utf-8"))
    enc = text.encode("utf-8")[:room].decode("utf-8", "ignore")
    cut = max(enc.rfind(". "), enc.rfind("\\n"), enc.rfind("; "))
    if cut < room // 2:
        cut = len(enc) - 1
    return enc[:cut + 1].rstrip() + marker, True

'''

LESSONS_OLD = '''    if START in body or END in body:
        print("REFUSED: the replacement body contains a delimiter line. Nothing was changed.")
        return 1
'''
LESSONS_NEW = '''    if START in body or END in body:
        print("REFUSED: the replacement body contains a delimiter line. Nothing was changed.")
        return 1
    probs = lessons_problems(body)
    if probs and not os.environ.get("MEMWRITE_NO_CAP"):
        print("REFUSED: lessons block breaks LESSON_CAP (%d bullets, %d bytes each, %d bytes total). Nothing was changed."
              % (LESSONS_MAX_BULLETS, LESSON_BULLET_MAX, LESSON_BLOCK_MAX))
        for x in probs:
            print("   - " + x)
        print("   Shorten the flagged bullets (a lesson is a rule, not its revision history) and retry once.")
        return 1
'''

APPEND_OLD = '''    add = open(a.getfrom, encoding="utf-8").read().strip("\\n")
    parts = split_block(t)
    if parts is None:
        out = t.rstrip("\\n") + "\\n\\n" + add + "\\n"
'''
APPEND_NEW = '''    add = open(a.getfrom, encoding="utf-8").read().strip("\\n")
    add, trimmed = trim_note(add)
    if trimmed:
        print("note: appended text was over RETRO_NOTE_MAX_BYTES (%d) and was trimmed at a sentence boundary"
              % RETRO_NOTE_MAX)
    parts = split_block(t)
    if parts is None:
        out = t.rstrip("\\n") + "\\n\\n" + add + "\\n"
'''

CHECK_OLD = '''        "NOT last - %d chars follow it" % len(after.strip())))
    return 0
'''
CHECK_NEW = '''        "NOT last - %d chars follow it" % len(after.strip())))
    for i, b in enumerate(split_bullets(body), 1):
        n = len(b.encode("utf-8"))
        print("   %s bullet %d: %4d B  %s" % ("OVER" if n > LESSON_BULLET_MAX else "    ", i, n, b[:60].replace("\\n", " ")))
    for x in lessons_problems(body):
        print("   LESSON_CAP: " + x)
    return 0
'''

P_CONDENSE_OLD = ("On the DAILY RETRO round, if MEMORY_FILE exceeds this, condense it in the same round "
                  "before writing the lessons block")
P_CONDENSE_NEW = ("On EVERY DAILY RETRO round, condense it before writing the lessons block - whether or not "
                  "it is over the cap (the helper is deterministic and keeps the same things, so the file "
                  "stays flat instead of climbing to the cap and dropping)")
P_CAP_OLD = "- LESSON_CAP: at most 8 bullets in the block, each 1-2 lines."
P_CAP_NEW = ("- LESSON_CAP: at most 8 bullets in the block, each 1-2 lines. ENFORCED since Oct 16 2026: "
             "LESSON_BULLET_MAX_BYTES 400 per bullet, LESSON_BLOCK_MAX_BYTES 3200 for the block - memwrite.py "
             "lessons REFUSES a block that breaks either and prints which bullets to shorten; shorten them and "
             "retry once. A lesson is a rule, not its revision history: keep one date per bullet and drop trails "
             "like (Sep 8, revised Sep 17, Sep 22, Oct 6).")
P_NOTE_OLD = ('append a dated "Retro - <date>" note with a condensed WHAT WORKED / WHAT DIDNT / lessons distilled')
P_NOTE_NEW = ('append a dated "Retro - <date>" note with a condensed WHAT WORKED / WHAT DIDNT / lessons distilled '
              '(RETRO_NOTE_MAX_BYTES 800 - memwrite.py append trims anything longer at a sentence boundary; '
              'the journal entry is the full retro, this note is the index card)')

PARITY_OLD = '''    ("retro calls condense_memory",  lambda t, k: "condense_memory.py %s " % k in t, None),
'''
PARITY_NEW = '''    ("retro calls condense_memory",  lambda t, k: "condense_memory.py %s " % k in t, None),
    # 2026-10-16: length enforcement - condense on every retro, caps named in the prompt.
    ("condense on EVERY retro",       lambda t, k: "On EVERY DAILY RETRO round, condense it" in t, None),
    ("LESSON_BULLET_MAX_BYTES 400",   lambda t, k: "LESSON_BULLET_MAX_BYTES 400" in t, None),
    ("RETRO_NOTE_MAX_BYTES 800",      lambda t, k: "RETRO_NOTE_MAX_BYTES 800" in t, None),
'''

REG_ANCHOR = 'print("\\n=== 6. PROMPTS ===")'
REG_ADD = '''# 2026-10-16: memwrite length caps (pure helpers, no file touched)
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("memwrite", os.path.join(OPS, "memwrite.py"))
_mw = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_mw)
_ok = "- (Oct 1) short rule one\\n- (Oct 2) short rule two"
_bad = "- " + "x" * 500 + "\\n" + "\\n".join("- b%d" % i for i in range(9))
check("memwrite accepts a block within LESSON_CAP", _mw.lessons_problems(_ok) == [])
_p = _mw.lessons_problems(_bad)
check("memwrite flags an over-long bullet and a 10th bullet",
      any("bullet 1 is" in x for x in _p) and any("10 bullets" in x for x in _p), "; ".join(_p)[:80])
_t, _was = _mw.trim_note("Sentence one. " * 100)
check("memwrite trims a long retro note with a marker",
      _was and len(_t.encode()) <= _mw.RETRO_NOTE_MAX and "trimmed to RETRO_NOTE_MAX_BYTES" in _t)
check("memwrite leaves a short retro note alone", _mw.trim_note("short note")[1] is False)

'''


def edits():
    e = [(MW, "\n\ndef cmd_lessons(a):\n", HELPERS + "\ndef cmd_lessons(a):\n", 1),
         (MW, LESSONS_OLD, LESSONS_NEW, 1),
         (MW, APPEND_OLD, APPEND_NEW, 1),
         (MW, CHECK_OLD, CHECK_NEW, 1),
         (PAR, PARITY_OLD, PARITY_NEW, 1),
         (REG, REG_ANCHOR, REG_ADD + REG_ANCHOR, 1)]
    for p in PROMPTS:
        e += [(p, P_CONDENSE_OLD, P_CONDENSE_NEW, 1), (p, P_CAP_OLD, P_CAP_NEW, 1), (p, P_NOTE_OLD, P_NOTE_NEW, 1)]
    return e


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def main():
    if "--restore" in sys.argv:
        for p in {x[0] for x in edits()}:
            baks = sorted(f for f in os.listdir(ARCHIVE) if f.startswith(key_of(p) + "." + TAG + ".bak."))
            if baks:
                shutil.copy2(os.path.join(ARCHIVE, baks[-1]), p); print("restored", p)
        return
    dry = "--apply" not in sys.argv
    texts = {}
    problems = []
    for p, old, new, n in edits():
        t = texts.get(p) or open(p, encoding="utf-8").read()
        c = t.count(old)
        if c != n:
            problems.append("%s: %d found, expected %d: %r" % (key_of(p), c, n, old[:60]))
        else:
            texts[p] = t.replace(old, new)
    if problems:
        print("ABORT - nothing written:"); [print("  " + x) for x in problems]; sys.exit(1)
    for p in (MW, PAR, REG):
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

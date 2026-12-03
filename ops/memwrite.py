#!/usr/bin/env python3
"""Read and edit a fund's MEMORY_FILE from the shell, safely.

WHY
The memory files now live in the project folder
(~/Documents/Documents - Mac/Claude/Projects/Stock Finance) so Ian can open them
like any other file. That folder is not a connected folder for bold / cruise /
rocket / steady, so their rounds cannot reach it with the Edit or Write tool.
They already run shell commands every round, so the retro edits go through here
instead. ai-trading uses the same path for uniformity.

GUARANTEES
  * the file is resolved through memfile - never a guessed path
  * every write backs the previous version up to memory-archive first
  * writes are atomic (temp file + rename): an interrupted round cannot leave a
    half-written memory file
  * an edit that does not match EXACTLY ONCE is refused and changes nothing
  * the LESSONS LEARNED block is always left as the last thing in the file
  * the size is reported against MEMORY_FILE_MAX_BYTES after every write

RETENTION
  Every write also prunes the per-write backups (*.append/.replace/.lessons.<ts>.bak)
  older than RETAIN_DAYS from memory-archive. Only those files are ever removed: the
  full-file condense archives (*-full-<date>.md, searched by history.py), the prompt
  backups and the subfolders are never touched. `prune <fund>` runs it by hand;
  add --dry-run to see what would go.

COMMANDS
  prune     <fund> [--dry-run]                     remove per-write backups > RETAIN_DAYS old
  read      <fund> [--section lessons|retros] [--tail N]
  replace   <fund> --old OLDFILE --new NEWFILE     one exact, unique replacement
  lessons   <fund> --from FILE                     replace the lessons block body
  append    <fund> --from FILE                     add text, keeping lessons last
  check     <fund>                                 path, size, block integrity

FILE arguments are paths to files holding the text, never the text itself, so
nothing is mangled by shell quoting. Write them with the Write tool into the
round's own scratch area first.

Examples
  python3 ops/memwrite.py check rocket
  python3 ops/memwrite.py append rocket --from /tmp/retro-section.md
  python3 ops/memwrite.py lessons rocket --from /tmp/lessons.md
"""
import argparse, datetime, os, shutil, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memfile

START = "<!-- LESSONS LEARNED START -->"
END = "<!-- LESSONS LEARNED END -->"
MAX_BYTES = 50000                     # default cap: ai / steady / cruise / bold (rocket overrides below)
MAX_BYTES_BY_FUND = {"rocket": 100000}  # 2026-12-02 Ian raised Rocket's cap (file hit 49,545/50,000); others stay at the default


def cap_for(fund):
    return MAX_BYTES_BY_FUND.get(fund, MAX_BYTES)
ARCHIVE = os.path.expanduser(
    "~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
RETAIN_DAYS = 14
# The ONLY files retention may remove: the per-write backups this script makes.
import re as _re
_PRUNABLE = _re.compile(r"^stock-agent-[a-z-]+\.(append|replace|lessons)\.\d{8}-\d{6}\.bak$")


def resolve(fund):
    p, warns = memfile.resolve(fund, verbose=False)
    for w in warns:
        sys.stderr.write("WARNING: %s\n" % w)
    return p


def split_block(text):
    """(before, block_body, after) using delimiter LINES only."""
    lines = text.split("\n")
    try:
        i = next(n for n, l in enumerate(lines) if l.strip() == START)
        j = next(n for n, l in enumerate(lines) if l.strip() == END)
    except StopIteration:
        return None
    if j < i:
        return None
    return ("\n".join(lines[:i]), "\n".join(lines[i + 1:j]), "\n".join(lines[j + 1:]))


def prune(dry_run=False, days=RETAIN_DAYS):
    """Remove per-write backups older than `days`. Returns (removed, kept, bytes).
    Never recurses, never touches anything _PRUNABLE does not match."""
    cutoff = datetime.datetime.now().timestamp() - days * 86400
    removed, kept, freed = [], 0, 0
    try:
        names = os.listdir(ARCHIVE)
    except FileNotFoundError:
        return removed, kept, freed
    for n in names:
        if not _PRUNABLE.match(n):
            continue
        p = os.path.join(ARCHIVE, n)
        if not os.path.isfile(p):
            continue
        if os.path.getmtime(p) < cutoff:
            freed += os.path.getsize(p)
            removed.append(n)
            if not dry_run:
                try:
                    os.remove(p)
                except OSError:
                    pass
        else:
            kept += 1
    return removed, kept, freed


def backup(path, tag):
    os.makedirs(ARCHIVE, exist_ok=True)
    dest = os.path.join(ARCHIVE, "%s.%s.%s.bak" % (
        os.path.basename(path)[:-3], tag, datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    shutil.copy2(path, dest)
    try:
        prune()          # retention rides along with every write; never fatal
    except Exception:
        pass
    return dest


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def report(path, fund=None):
    n = os.path.getsize(path)
    cap = cap_for(fund)
    flag = "  OVER MEMORY_FILE_MAX_BYTES (%d) - condense on the next retro" % cap \
        if n > cap else ""
    print("   %s now %d bytes%s" % (os.path.basename(path), n, flag))


def cmd_prune(a):
    removed, kept, freed = prune(dry_run=a.dry_run)
    verb = "would remove" if a.dry_run else "removed"
    print("%s %d per-write backup(s) older than %d days (%.1f MB); %d kept"
          % (verb, len(removed), RETAIN_DAYS, freed / 1e6, kept))
    for n in sorted(removed)[:12]:
        print("   " + n)
    if len(removed) > 12:
        print("   ... and %d more" % (len(removed) - 12))
    return 0


def cmd_check(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    parts = split_block(t)
    print("path   : %s" % p)
    print("size   : %d bytes (max %d)" % (len(t.encode()), cap_for(a.fund)))
    if parts is None:
        print("lessons: BLOCK MISSING OR MALFORMED - create it once at the end of the file")
        return 1
    before, body, after = parts
    bullets = [l for l in body.split("\n") if l.strip().startswith(("- ", "* "))]
    print("lessons: %d bullets, block is %s" % (
        len(bullets), "last in file" if not after.strip() else
        "NOT last - %d chars follow it" % len(after.strip())))
    for i, b in enumerate(split_bullets(body), 1):
        n = len(b.encode("utf-8"))
        print("   %s bullet %d: %4d B  %s" % ("OVER" if n > LESSON_BULLET_MAX else "    ", i, n, b[:60].replace("\n", " ")))
    for x in lessons_problems(body):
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


def cmd_read(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    if a.section == "lessons":
        parts = split_block(t)
        t = parts[1] if parts else "(no lessons block)"
    elif a.section == "retros":
        keep = [l for l in t.split("\n") if l.lstrip("#").strip().lower().startswith("retro")]
        t = "\n".join(keep)
    if a.tail:
        t = "\n".join(t.split("\n")[-a.tail:])
    print(t)
    return 0


def cmd_replace(a):
    p = resolve(a.fund)
    old = open(a.old, encoding="utf-8").read().rstrip("\n")
    new = open(a.new, encoding="utf-8").read().rstrip("\n")
    t = open(p, encoding="utf-8").read()
    n = t.count(old)
    if n != 1:
        print("REFUSED: the old text matches %d times, not once. Nothing was changed." % n)
        print("  Widen it with neighbouring lines until it is unique.")
        return 1
    b = backup(p, "replace")
    write_atomic(p, t.replace(old, new))
    print("replaced 1 occurrence.  backup: %s" % b)
    report(p, a.fund)
    return 0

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
    for ln in body.split("\n"):
        if ln.strip().startswith(("- ", "* ")):
            out.append(ln.rstrip())
        elif out and ln.strip():
            out[-1] += "\n" + ln.rstrip()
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
                         % (i, n, LESSON_BULLET_MAX, b[:70].replace("\n", " ")))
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
    cut = max(enc.rfind(". "), enc.rfind("\n"), enc.rfind("; "))
    if cut < room // 2:
        cut = len(enc) - 1
    return enc[:cut + 1].rstrip() + marker, True

# --- OPERATING NOTES block (2026-10-16) ---------------------------------------
# Environment facts the rounds rely on (endpoints, data quirks, per-ticker procedures),
# kept apart from the judgement rules in LESSONS LEARNED. Bounded, dated, condense-safe.
N_START, N_END = "<!-- OPERATING NOTES START -->", "<!-- OPERATING NOTES END -->"
NOTES_BLOCK_MAX = 3000
NOTE_BULLET_MAX = 300
NOTE_MAX_AGE_DAYS = 30
_VERIFIED = _re.compile(r"\(verified (\d{4}-\d{2}-\d{2})\)")


def split_notes(text):
    """(before, notes_body, after) on the notes delimiter LINES, or None when absent."""
    lines = text.split("\n")
    try:
        i = next(n for n, l in enumerate(lines) if l.strip() == N_START)
        j = next(n for n, l in enumerate(lines) if l.strip() == N_END)
    except StopIteration:
        return None
    if j < i:
        return None
    return ("\n".join(lines[:i]), "\n".join(lines[i + 1:j]), "\n".join(lines[j + 1:]))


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
            probs.append("note %d is %d bytes, cap is %d: %s..." % (i, n, NOTE_BULLET_MAX, b[:60].replace("\n", " ")))
        if not _VERIFIED.search(b):
            probs.append("note %d has no (verified YYYY-MM-DD) tag: %s..." % (i, b[:60].replace("\n", " ")))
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
            out.append((b[:60].replace("\n", " "), (today - d).days))
    return out


def cmd_notes(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    body = open(a.getfrom, encoding="utf-8").read().strip("\n")
    body = "\n".join(l for l in body.split("\n") if l.strip())   # one block: no blank lines
    probs = notes_problems(body)
    if probs and not os.environ.get("MEMWRITE_NO_CAP"):
        print("REFUSED: operating notes break the rules (%d bytes total, %d per note, every note tagged (verified YYYY-MM-DD)). Nothing was changed."
              % (NOTES_BLOCK_MAX, NOTE_BULLET_MAX))
        for x in probs:
            print("   - " + x)
        print("   Fix the flagged notes and retry once.")
        return 1
    block = N_START + "\n" + body + "\n" + N_END
    parts = split_notes(t)
    if parts is not None:
        before, _, after = parts
        out = before.rstrip("\n") + "\n\n" + block + "\n" + (("\n" + after.lstrip("\n")) if after.strip() else "")
        how = "replaced"
    else:
        lp = split_block(t)
        if lp is None:
            out = t.rstrip("\n") + "\n\n" + block + "\n"
        else:
            lb, lbody, lafter = lp
            out = (lb.rstrip("\n") + "\n\n" + block + "\n\n" + START + "\n" + lbody + "\n" + END + "\n")
            if lafter.strip():
                out += lafter.lstrip("\n")
        how = "created (ahead of the lessons block)"
    b = backup(p, "notes")
    write_atomic(p, out)
    n = len(split_bullets(body))
    print("operating notes %s: %d notes, %d bytes.  backup: %s" % (how, n, len(body.encode("utf-8")), b))
    for text, age in stale_notes(body):
        print("   STALE (%d days): %s" % (age, text))
    report(p, a.fund)
    return 0


def cmd_lessons(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    parts = split_block(t)
    if parts is None:
        print("REFUSED: no well-formed lessons block. Nothing was changed.")
        return 1
    before, _, after = parts
    body = open(a.getfrom, encoding="utf-8").read().strip("\n")
    if START in body or END in body:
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
    out = before.rstrip("\n") + "\n\n" + START + "\n" + body + "\n" + END + "\n"
    if after.strip():
        out += after.lstrip("\n")
    b = backup(p, "lessons")
    write_atomic(p, out)
    bullets = len([l for l in body.split("\n") if l.strip().startswith(("- ", "* "))])
    print("lessons block replaced: %d bullets.  backup: %s" % (bullets, b))
    report(p, a.fund)
    return 0


def cmd_append(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    add = open(a.getfrom, encoding="utf-8").read().strip("\n")
    add, trimmed = trim_note(add)
    if trimmed:
        print("note: appended text was over RETRO_NOTE_MAX_BYTES (%d) and was trimmed at a sentence boundary"
              % RETRO_NOTE_MAX)
    parts = split_block(t)
    if parts is None:
        out = t.rstrip("\n") + "\n\n" + add + "\n"
    else:
        before, body, after = parts
        # keep the lessons block last, and the operating-notes block (if any) just ahead
        # of it: the new text goes ahead of both
        np_ = split_notes(before)
        if np_ is not None:
            nb, nbody, nafter = np_
            before = (nb.rstrip("\n") + "\n\n" + add + "\n\n" + N_START + "\n" + nbody + "\n" + N_END
                      + (("\n" + nafter) if nafter.strip() else ""))
            add = ""
        out = (before.rstrip("\n") + "\n\n" + (add + "\n\n" if add else "") + START + "\n" + body + "\n" + END + "\n")
        if after.strip():
            out += after.lstrip("\n")
    b = backup(p, "append")
    write_atomic(p, out)
    print("appended %d chars%s.  backup: %s"
          % (len(add), "" if parts is None else " (lessons block kept last)", b))
    report(p, a.fund)
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "read", "replace", "lessons", "append", "prune", "notes"):
        s = sub.add_parser(name)
        s.add_argument("fund", choices=sorted(memfile.FILENAME))
        if name == "prune":
            s.add_argument("--dry-run", action="store_true")
        if name == "read":
            s.add_argument("--section", choices=["lessons", "retros"])
            s.add_argument("--tail", type=int)
        if name == "replace":
            s.add_argument("--old", required=True)
            s.add_argument("--new", required=True)
        if name in ("lessons", "append", "notes"):
            s.add_argument("--from", dest="getfrom", required=True)
    a = ap.parse_args()
    return {"check": cmd_check, "read": cmd_read, "replace": cmd_replace,
            "lessons": cmd_lessons, "append": cmd_append, "prune": cmd_prune,
            "notes": cmd_notes}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())

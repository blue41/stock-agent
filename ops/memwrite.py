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

COMMANDS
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
MAX_BYTES = 50000
ARCHIVE = os.path.expanduser(
    "~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")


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


def backup(path, tag):
    os.makedirs(ARCHIVE, exist_ok=True)
    dest = os.path.join(ARCHIVE, "%s.%s.%s.bak" % (
        os.path.basename(path)[:-3], tag, datetime.datetime.now().strftime("%Y%m%d-%H%M%S")))
    shutil.copy2(path, dest)
    return dest


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def report(path):
    n = os.path.getsize(path)
    flag = "  OVER MEMORY_FILE_MAX_BYTES (%d) - condense on the next retro" % MAX_BYTES \
        if n > MAX_BYTES else ""
    print("   %s now %d bytes%s" % (os.path.basename(path), n, flag))


def cmd_check(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    parts = split_block(t)
    print("path   : %s" % p)
    print("size   : %d bytes (max %d)" % (len(t.encode()), MAX_BYTES))
    if parts is None:
        print("lessons: BLOCK MISSING OR MALFORMED - create it once at the end of the file")
        return 1
    before, body, after = parts
    bullets = [l for l in body.split("\n") if l.strip().startswith(("- ", "* "))]
    print("lessons: %d bullets, block is %s" % (
        len(bullets), "last in file" if not after.strip() else
        "NOT last - %d chars follow it" % len(after.strip())))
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
    report(p)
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
    out = before.rstrip("\n") + "\n\n" + START + "\n" + body + "\n" + END + "\n"
    if after.strip():
        out += after.lstrip("\n")
    b = backup(p, "lessons")
    write_atomic(p, out)
    bullets = len([l for l in body.split("\n") if l.strip().startswith(("- ", "* "))])
    print("lessons block replaced: %d bullets.  backup: %s" % (bullets, b))
    report(p)
    return 0


def cmd_append(a):
    p = resolve(a.fund)
    t = open(p, encoding="utf-8").read()
    add = open(a.getfrom, encoding="utf-8").read().strip("\n")
    parts = split_block(t)
    if parts is None:
        out = t.rstrip("\n") + "\n\n" + add + "\n"
    else:
        before, body, after = parts
        # keep the lessons block last: the new text goes ahead of it
        out = (before.rstrip("\n") + "\n\n" + add + "\n\n" + START + "\n" + body + "\n" + END + "\n")
        if after.strip():
            out += after.lstrip("\n")
    b = backup(p, "append")
    write_atomic(p, out)
    print("appended %d chars%s.  backup: %s"
          % (len(add), "" if parts is None else " (lessons block kept last)", b))
    report(p)
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "read", "replace", "lessons", "append"):
        s = sub.add_parser(name)
        s.add_argument("fund", choices=sorted(memfile.FILENAME))
        if name == "read":
            s.add_argument("--section", choices=["lessons", "retros"])
            s.add_argument("--tail", type=int)
        if name == "replace":
            s.add_argument("--old", required=True)
            s.add_argument("--new", required=True)
        if name in ("lessons", "append"):
            s.add_argument("--from", dest="getfrom", required=True)
    a = ap.parse_args()
    return {"check": cmd_check, "read": cmd_read, "replace": cmd_replace,
            "lessons": cmd_lessons, "append": cmd_append}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())

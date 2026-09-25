#!/usr/bin/env python3
"""Is the retro loop actually working - running, writing, and not repeating itself?

Three questions, answered from primary sources only:

  1. CADENCE    - did a Daily Retro get posted, per fund per trading day?
                  (journal API, entries titled "Daily Retro - <date>")
  2. STOCK      - size and age profile of each LESSONS LEARNED block, from the
                  LIVE memory file (resolved via memfile, never guessed).
  3. REPETITION - are later lessons restating earlier ones? A lesson that has to
                  be re-learned was not absorbed. Compared on content words so
                  rewording does not hide a repeat.

Usage: python3 ops/retro_health.py [--days 12] [--show-dupes]
"""
import argparse, collections, difflib, os, re, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memfile
from round_context import FUNDS, get

START = "<!-- LESSONS LEARNED START -->"
END = "<!-- LESSONS LEARNED END -->"

STOP = set("""the a an and or but if then than that this these those of in on at to for with
from by as is are was were be been being it its it's not no do does did have has had
when while so we you they he she i our your their my me us them there here what which who
whom whose how why all any both each few more most other some such only own same too very
can will just don should now round rounds fund funds day days write written writes note
noted entry entries journal brief wrap retro level levels""".split())


def words(s):
    return {w for w in re.findall(r"[a-z]{4,}", s.lower()) if w not in STOP}


def lessons_of(text):
    """Bullets inside the delimiter block. Delimiter LINES only - retros quote
    the marker in prose, and a substring search reads that as a second block."""
    lines = text.split("\n")
    try:
        i = next(n for n, l in enumerate(lines) if l.strip() == START)
        j = next(n for n, l in enumerate(lines) if l.strip() == END)
    except StopIteration:
        return []
    out = []
    for l in lines[i + 1:j]:
        s = l.strip()
        if s.startswith("- ") or s.startswith("* "):
            out.append(s[2:].strip())
        elif out and s:
            out[-1] += " " + s
    return out


DATE_RE = re.compile(r"\((?:Sep|Aug|Jul|Jun|Oct|Nov|Dec)\s+\d{1,2}[^)]*\)\s*$")
MON_RE = re.compile(r"\b(Sep|Aug|Jul|Jun|Oct|Nov|Dec)\s+(\d{1,2})\b")


def stamp(bullet):
    m = None
    for m in MON_RE.finditer(bullet):
        pass
    return "%s %s" % (m.group(1), m.group(2)) if m else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=12)
    ap.add_argument("--show-dupes", action="store_true")
    a = ap.parse_args()

    funds = ["ai", "bold", "cruise", "rocket"]

    # ---- 1. cadence -------------------------------------------------------
    print("=== 1. RETRO CADENCE (Daily Retro posted?) ===")
    days = set()
    table = {}
    for f in funds:
        portfolio, account, token = FUNDS[f]
        try:
            ents = get("/api/journal?" + "account=%s&limit=400" % account.replace(" ", "%20"), token)
        except Exception as e:
            print("  %-7s journal unreachable: %s" % (f, e))
            continue
        cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - a.days * 86400))
        got = collections.defaultdict(set)
        for e in ents:
            d = (e.get("at") or "")[:10]
            if d < cut:
                continue
            days.add(d)
            t = (e.get("title") or "").lower()
            if "daily retro" in t:
                got[d].add("R")
            if "pre-market brief" in t:
                got[d].add("B")
            if "post-close wrap" in t:
                got[d].add("W")
        table[f] = got
    alldays = sorted(days)
    print("      " + " ".join(d[5:] for d in alldays))
    for f in funds:
        if f not in table:
            continue
        row = []
        for d in alldays:
            g = table[f].get(d, set())
            row.append("BWR" if g == {"B", "W", "R"} else ("".join(sorted(g)) or "--"))
        print("  %-7s %s" % (f, " ".join("%-5s" % c for c in row)))
    print("  legend: B=brief W=wrap R=retro   BWR = complete day")

    # ---- 2. stock ---------------------------------------------------------
    print("\n=== 2. LESSONS BLOCK (live memory file) ===")
    all_lessons = {}
    for f in funds:
        try:
            p, _ = memfile.resolve(f, verbose=False)
            txt = open(p, encoding="utf-8").read()
        except Exception as e:
            print("  %-7s memory file unreadable: %s" % (f, e))
            continue
        ls = lessons_of(txt)
        all_lessons[f] = ls
        stamps = [s for s in (stamp(x) for x in ls) if s]
        avg = sum(len(x) for x in ls) / len(ls) if ls else 0
        print("  %-7s %2d lessons  avg %3d chars  dated %d/%d  newest %s  oldest %s"
              % (f, len(ls), avg, len(stamps), len(ls),
                 stamps[-1] if stamps else "-", stamps[0] if stamps else "-"))

    # ---- 3. repetition ----------------------------------------------------
    print("\n=== 3. REPEATED LESSONS (same ground re-learned) ===")
    for f in funds:
        ls = all_lessons.get(f) or []
        dupes = []
        for i in range(len(ls)):
            for j in range(i + 1, len(ls)):
                wi, wj = words(ls[i]), words(ls[j])
                if not wi or not wj:
                    continue
                jac = len(wi & wj) / len(wi | wj)
                seq = difflib.SequenceMatcher(None, ls[i][:400], ls[j][:400]).ratio()
                if jac >= 0.34 or seq >= 0.55:
                    dupes.append((jac, i, j))
        print("  %-7s %d lessons, %d overlapping pair%s"
              % (f, len(ls), len(dupes), "" if len(dupes) == 1 else "s"))
        if a.show_dupes:
            for jac, i, j in sorted(dupes, reverse=True)[:4]:
                print("      overlap %.0f%%" % (100 * jac))
                print("        [%s] %s" % (stamp(ls[i]) or "?", ls[i][:150]))
                print("        [%s] %s" % (stamp(ls[j]) or "?", ls[j][:150]))


if __name__ == "__main__":
    main()

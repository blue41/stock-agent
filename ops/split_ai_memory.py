#!/usr/bin/env python3
"""Split the AI Fund's working memory out of stock-agent-platform.md (2026-10-15).

Before: one 138 KB file that every ai-trading round loads, exempt from condensing because it
was called the "shared platform reference" - which no other task reads.
After:
  stock-agent-ai-fund.md    the fund's working memory (header, level registry, intraday status,
                            recent retro history, LESSONS block) - condensable like the other four
  stock-agent-platform.md   platform reference only (sections 1-9), not loaded by any round
The full pre-split file is archived first. Dropped from the live view, never from the archive:
per-round status paragraphs (Aug 12 - Oct 2) and retro blocks older than the last three days.

Also updates the five places that name the AI Fund's memory file or its condense exemption:
ai-trading/SKILL.md (CONFIG MEMORY_FILE + MEMORY_FILE_MAX_BYTES back to 50000 + EXCEPTION ->
standard condense sentence), memfile.py, condense_memory.py, memwrite.py, regression_test.py,
verify_prompt_parity.py.  --apply writes; without it, prints what would happen.
"""
import glob, os, re, shutil, sys, datetime

H = os.path.expanduser("~")
MEM = os.path.join(H, "Documents", "Documents - Mac", "Claude", "Projects", "Stock Finance")
ARCHIVE = os.path.join(MEM, "memory-archive")
SCHED = glob.glob(os.path.join(H, "Documents", "Documents*-*Mac", "Claude", "Scheduled"))[0]
OPS = os.path.join(H, "dev", "stock-agent", "ops")
PLATFORM = os.path.join(MEM, "stock-agent-platform.md")
AIFUND = os.path.join(MEM, "stock-agent-ai-fund.md")
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "ai-split"
KEEP_RETROS = 3
L_START, L_END = "<!-- LESSONS LEARNED START -->", "<!-- LESSONS LEARNED END -->"


def die(msg):
    print("ABORT - nothing written: " + msg)
    sys.exit(1)


def build(src):
    lines = src.split("\n")

    def find(pred, start=0):
        for i in range(start, len(lines)):
            if pred(lines[i]):
                return i
        return -1

    i_reg = find(lambda l: l.strip() == "## Level registry (AI Fund)")
    i_sec1 = find(lambda l: l.startswith("## 1. "))
    i_sec10 = find(lambda l: l.startswith("## 10. "))
    i_sec11 = find(lambda l: l.startswith("## 11. "))
    i_ls = find(lambda l: l.strip() == L_START)
    i_le = find(lambda l: l.strip() == L_END)
    for name, idx in (("registry", i_reg), ("section 1", i_sec1), ("section 10", i_sec10),
                      ("section 11", i_sec11), ("lessons start", i_ls), ("lessons end", i_le)):
        if idx < 0:
            die("could not find %s heading" % name)
    if not (i_reg < i_sec1 < i_sec10 < i_sec11 < i_ls < i_le):
        die("sections are not in the expected order")

    i_status = find(lambda l: l.startswith(("Last updated:", "Earlier update", "Intraday status")))
    if not (0 < i_status < i_reg):
        die("status paragraphs not where expected")
    header = [l for l in lines[1:i_status] if l.strip()]

    reg_body = lines[i_reg + 1:i_sec1]
    preamble, bullets, status = [], [], None
    for l in reg_body:
        s = l.strip()
        if not s or s == "---":
            continue
        if s.startswith("- "):
            bullets.append(s)
        elif s.startswith("Last intraday status:"):
            status = s
        elif s.startswith(("Earlier update", "Earlier Aug", "Last updated:")):
            continue
        elif not bullets:
            preamble.append(s)
        else:
            continue
    if len(bullets) < 10 or status is None:
        die("registry parse looks wrong: %d bullets, status=%r" % (len(bullets), status))

    platform_ref = lines[i_sec1:i_sec10]

    hist = lines[i_sec10:i_ls]
    consolidated, retros, cur = [], [], None
    for l in hist:
        if l.startswith("## 1"):
            continue
        if l.startswith("### Retro - "):
            cur = [l]
            retros.append(cur)
        elif l.startswith("### Earlier lessons"):
            cur = [l]
            consolidated.append(cur)
        elif cur is not None:
            cur.append(l)
    if not retros:
        die("no retro blocks found")
    kept = retros[-KEEP_RETROS:]
    lessons = lines[i_ls:i_le + 1]

    def para(block):
        return "\n".join(x for x in block).strip("\n")

    today = datetime.date.today().isoformat()
    ai = []
    ai.append("---")
    ai.append("name: stock-agent-ai-fund")
    ai.append('description: "AI Fund (BALANCED) on the stock-agent sim — level registry, intraday status, retro history, lessons"')
    ai.append("---")
    ai.append("")
    ai.append("# stock-agent-ai-fund.md — AI Fund working memory")
    ai.append("")
    ai.append("Split from stock-agent-platform.md on %s. The platform reference (access, scheduling, "
              "governing rules, data sources, market-structure facts) stays in stock-agent-platform.md "
              "and is NOT loaded by any round; the full pre-split file is archived as "
              "memory-archive/stock-agent-platform-full-%s-presplit.md and searchable with history.py. "
              "This file is condensed like the other four funds (MEMORY_FILE_MAX_BYTES applies)."
              % (today, today))
    ai.append("")
    for h in header:
        ai.append(h.replace("stock-agent-platform.md", "stock-agent-ai-fund.md"))
        ai.append("")
    for p in preamble:
        ai.append(p)
        ai.append("")
    ai.append("## Level registry (AI Fund)")
    ai.extend(bullets)
    ai.append(status)
    ai.append("")
    ai.append("## Retro history (consolidated lessons, then the last %d daily retros; older retros are in the archive)" % KEEP_RETROS)
    ai.append("")
    for c in consolidated:
        ai.append(para(c))
        ai.append("")
    for r in kept:
        ai.append(para(r))
        ai.append("")
    ai.extend(lessons)
    ai.append("")
    ai_text = "\n".join(ai)

    plat = []
    plat.append("# stock-agent-platform.md — stock-agent platform reference (shared, not loaded by any round)")
    plat.append("")
    plat.append("The AI Fund's working memory (level registry, intraday status, retro history, LESSONS LEARNED) "
                "moved to stock-agent-ai-fund.md on %s. This file is reference material about the platform; "
                "the five round prompts carry their own copies of the access and scheduling details in CONFIG. "
                "Pre-split file: memory-archive/stock-agent-platform-full-%s-presplit.md." % (today, today))
    plat.append("")
    plat.extend(platform_ref)
    plat_text = "\n".join(plat).rstrip("\n") + "\n"

    stats = dict(bullets=len(bullets), preamble=len(preamble), consolidated=len(consolidated),
                 retros_total=len(retros), retros_kept=len(kept))
    return ai_text, plat_text, stats


def code_edits():
    sched_ai = os.path.join(SCHED, "ai-trading", "SKILL.md")
    sentence = ("Prefer the deterministic helper over rewriting by hand — one ACCESS_CHANNEL call: "
                "python3 $HOME/dev/stock-agent/ops/condense_memory.py ai --days 3 --per-ticker 1 --apply "
                "(it always keeps the frontmatter, the level registry and the lessons block, archives the full "
                "file first, and prints what it kept and dropped). Run it BEFORE writing this round lessons block.")
    return [
        (sched_ai, "- MEMORY_FILE: stock-agent-platform.md   NOTE:", "- MEMORY_FILE: stock-agent-ai-fund.md   NOTE:", 1),
        (sched_ai, "- MEMORY_FILE_MAX_BYTES: 150000.", "- MEMORY_FILE_MAX_BYTES: 50000.", 1),
        (sched_ai, re.compile(r" EXCEPTION FOR THIS FUND: MEMORY_FILE here is stock-agent-platform\.md.*?read-only to this task\."), " " + sentence, 1),
        (sched_ai, "(this fund keeps its registry in MEMORY_FILE; the other four keep theirs in a per-fund file)",
                   "(this fund keeps its registry in MEMORY_FILE, like the other four)", 1),
        (os.path.join(OPS, "memfile.py"), 'FILENAME = {"ai": "stock-agent-platform.md",', 'FILENAME = {"ai": "stock-agent-ai-fund.md",', 1),
        (os.path.join(OPS, "condense_memory.py"), 'FUNDS = {"ai": ("stock-agent-platform.md", "AI Fund"),', 'FUNDS = {"ai": ("stock-agent-ai-fund.md", "AI Fund"),', 1),
        (os.path.join(OPS, "condense_memory.py"),
         re.compile(r"    # The AI Fund's MEMORY_FILE is stock-agent-platform\.md.*?\n    if a\.fund == \"ai\":\n        sys\.exit\(.*?\)\n", re.S),
         "    # 2026-10-15: the AI Fund's memory was split out of the platform reference into\n"
         "    # stock-agent-ai-fund.md, so it condenses like the other four. The platform file\n"
         "    # is reference only and is not a fund key here.\n", 1),
        (os.path.join(OPS, "memwrite.py"),
         'MAX_BYTES_BY_FUND = {"ai": 150000}  # 2026-10-11 Ian raised the AI Fund cap (file is exempt from condense)',
         'MAX_BYTES_BY_FUND = {}  # 2026-10-15: all five at the default since the AI Fund memory was split out of the platform file', 1),
        (os.path.join(OPS, "regression_test.py"),
         '"ai":     ("ai-trading", "AI Fund", "AI Trader", "stock-agent-platform.md",',
         '"ai":     ("ai-trading", "AI Fund", "AI Trader", "stock-agent-ai-fund.md",', 1),
        (os.path.join(OPS, "regression_test.py"),
         '    _cap = 150000 if k == "ai" else 50000   # ai raised 2026-10-11 (file exempt from condense)\n',
         '    _cap = 50000   # all five since the 2026-10-15 split of the AI Fund memory file\n', 1),
        (os.path.join(OPS, "verify_prompt_parity.py"),
         '    ("MEMORY_FILE_MAX_BYTES 50000",  lambda t, k: "MEMORY_FILE_MAX_BYTES: 50000" in t,\n'
         '                                     ["steady", "cruise", "bold", "rocket"]),\n'
         '    # 2026-10-11: Ian raised the AI Fund cap to 150000 (its file is exempt from condense).\n'
         '    ("ai: MEMORY_FILE_MAX_BYTES 150000", lambda t, k: "MEMORY_FILE_MAX_BYTES: 150000" in t, ["ai"]),\n',
         '    ("MEMORY_FILE_MAX_BYTES 50000",  lambda t, k: "MEMORY_FILE_MAX_BYTES: 50000" in t, None),\n', 1),
        (os.path.join(OPS, "verify_prompt_parity.py"),
         re.compile(r'    \("retro calls condense_memory",  lambda t, k: "condense_memory\.py %s " % k in t,\n\s*\[[^\]]*\]\),\n'),
         '    ("retro calls condense_memory",  lambda t, k: "condense_memory.py %s " % k in t, None),\n', 1),
        (os.path.join(OPS, "verify_prompt_parity.py"),
         re.compile(r'    \("ai: condense EXCEPTION",\s*lambda t, k: "EXCEPTION FOR THIS FUND" in t, \["ai"\]\),\n'),
         '    # 2026-10-15: the AI Fund condense EXCEPTION is gone (memory split out of the platform file).\n'
         '    ("no condense EXCEPTION left",   lambda t, k: "EXCEPTION FOR THIS FUND" not in t, None),\n', 1),
    ]


def apply_edits(edits, dry):
    texts = {}
    for path, old, new, n in edits:
        t = texts.get(path) or open(path, encoding="utf-8").read()
        c = t.count(old) if isinstance(old, str) else len(old.findall(t))
        if c != n:
            die("%s: anchor found %d time(s), expected %d: %r" % (os.path.basename(path), c, n,
                                                                  (old if isinstance(old, str) else old.pattern)[:90]))
        texts[path] = t.replace(old, new) if isinstance(old, str) else old.sub(lambda m: new, t)
    if dry:
        for p in texts:
            print("would patch %s" % p)
        return
    for p, t in texts.items():
        shutil.copy2(p, os.path.join(ARCHIVE, "%s.%s.bak.%s" % (os.path.basename(p), TAG, STAMP)))
        with open(p, "w", encoding="utf-8") as f:
            f.write(t)
        print("patched %s (%d bytes)" % (p, len(t.encode())))


def main():
    dry = "--apply" not in sys.argv
    src = open(PLATFORM, encoding="utf-8").read()
    if os.path.exists(AIFUND):
        die("%s already exists" % AIFUND)
    ai_text, plat_text, stats = build(src)
    print("source          %7d bytes" % len(src.encode()))
    print("ai-fund file    %7d bytes" % len(ai_text.encode()))
    print("platform file   %7d bytes" % len(plat_text.encode()))
    print("stats", stats)
    for l in src.split("\n"):
        s = l.strip()
        if s.startswith("- ") and ("@" in s and ")" in s and s[2:7].isupper()) and s not in ai_text:
            die("registry bullet missing from new file: %s" % s[:60])
    if src[src.index(L_START):src.index(L_END)] not in ai_text:
        die("lessons block changed")
    apply_edits(code_edits(), dry)
    if dry:
        print("\nDRY RUN - re-run with --apply to write")
        return
    os.makedirs(ARCHIVE, exist_ok=True)
    arch = os.path.join(ARCHIVE, "stock-agent-platform-full-%s-presplit.md" % datetime.date.today().isoformat())
    shutil.copy2(PLATFORM, arch)
    with open(AIFUND, "w", encoding="utf-8") as f:
        f.write(ai_text)
    with open(PLATFORM, "w", encoding="utf-8") as f:
        f.write(plat_text)
    print("archived full file -> %s" % arch)
    print("wrote %s and rewrote %s" % (AIFUND, PLATFORM))


if __name__ == "__main__":
    main()

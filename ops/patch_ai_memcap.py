#!/usr/bin/env python3
"""Raise the AI Fund's MEMORY_FILE_MAX_BYTES from 50000 to 150000 (2026-10-11, Ian's decision).

Scope: the AI Fund ONLY. The other four funds keep 50000 and keep condensing as designed.
Why only the prompt knob is not enough: the cap is also hard-coded in three ops scripts
(memwrite.py size flag, regression_test.py warning, verify_prompt_parity.py check), so all
four places change together or the tooling keeps reporting the file as over cap.

Every file is backed up to the memory archive first. --restore puts the backups back.
Each edit asserts its anchor text occurs exactly once, so a drifted file aborts the run
instead of being half-patched.
"""
import glob, os, shutil, sys, datetime

HOME = os.path.expanduser("~")
SCHED = glob.glob(os.path.join(HOME, "Documents", "Documents*-*Mac", "Claude", "Scheduled"))[0]
OPS = os.path.join(HOME, "dev", "stock-agent", "ops")
ARCHIVE = os.path.join(HOME, "Documents", "Documents - Mac", "Claude", "Projects", "Stock Finance", "memory-archive")
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "ai-memcap-150k"

FILES = {
    "prompt": os.path.join(SCHED, "ai-trading", "SKILL.md"),
    "memwrite": os.path.join(OPS, "memwrite.py"),
    "regression": os.path.join(OPS, "regression_test.py"),
    "parity": os.path.join(OPS, "verify_prompt_parity.py"),
}

# (file key, old text, new text, expected occurrences)
EDITS = [
    ("prompt",
     "- MEMORY_FILE_MAX_BYTES: 50000.",
     "- MEMORY_FILE_MAX_BYTES: 150000.", 1),

    ("memwrite",
     "MAX_BYTES = 50000\n",
     "MAX_BYTES = 50000                     # default cap: steady / cruise / bold / rocket\n"
     "MAX_BYTES_BY_FUND = {\"ai\": 150000}  # 2026-10-11 Ian raised the AI Fund cap (file is exempt from condense)\n"
     "\n"
     "\n"
     "def cap_for(fund):\n"
     "    return MAX_BYTES_BY_FUND.get(fund, MAX_BYTES)\n", 1),

    ("memwrite",
     "def report(path):\n"
     "    n = os.path.getsize(path)\n"
     "    flag = \"  OVER MEMORY_FILE_MAX_BYTES (%d) - condense on the next retro\" % MAX_BYTES \\\n"
     "        if n > MAX_BYTES else \"\"\n",
     "def report(path, fund=None):\n"
     "    n = os.path.getsize(path)\n"
     "    cap = cap_for(fund)\n"
     "    flag = \"  OVER MEMORY_FILE_MAX_BYTES (%d) - condense on the next retro\" % cap \\\n"
     "        if n > cap else \"\"\n", 1),

    ("memwrite",
     "    report(p)\n",
     "    report(p, a.fund)\n", 3),

    ("memwrite",
     "print(\"size   : %d bytes (max %d)\" % (len(t.encode()), MAX_BYTES))",
     "print(\"size   : %d bytes (max %d)\" % (len(t.encode()), cap_for(a.fund)))", 1),

    ("regression",
     "    if size > 50000:\n"
     "        warn(\"%s memory file over MEMORY_FILE_MAX_BYTES\" % k, \"%d bytes\" % size)\n",
     "    _cap = 150000 if k == \"ai\" else 50000   # ai raised 2026-10-11 (file exempt from condense)\n"
     "    if size > _cap:\n"
     "        warn(\"%s memory file over MEMORY_FILE_MAX_BYTES (%d)\" % (k, _cap), \"%d bytes\" % size)\n", 1),

    ("parity",
     "    (\"MEMORY_FILE_MAX_BYTES 50000\",  lambda t, k: \"MEMORY_FILE_MAX_BYTES: 50000\" in t, None),\n",
     "    (\"MEMORY_FILE_MAX_BYTES 50000\",  lambda t, k: \"MEMORY_FILE_MAX_BYTES: 50000\" in t,\n"
     "                                     [\"steady\", \"cruise\", \"bold\", \"rocket\"]),\n"
     "    # 2026-10-11: Ian raised the AI Fund cap to 150000 (its file is exempt from condense).\n"
     "    (\"ai: MEMORY_FILE_MAX_BYTES 150000\", lambda t, k: \"MEMORY_FILE_MAX_BYTES: 150000\" in t, [\"ai\"]),\n", 1),
]


def backup_name(key):
    return os.path.join(ARCHIVE, "%s.%s.bak.%s" % (os.path.basename(FILES[key]), TAG, STAMP))


def restore():
    for key, path in FILES.items():
        baks = sorted(glob.glob(os.path.join(ARCHIVE, "%s.%s.bak.*" % (os.path.basename(path), TAG))))
        if not baks:
            print("no backup for %s - skipped" % path)
            continue
        shutil.copy2(baks[-1], path)
        print("restored %s from %s" % (path, os.path.basename(baks[-1])))


def apply():
    texts = {k: open(p, encoding="utf-8").read() for k, p in FILES.items()}
    # dry pass: every anchor must match exactly the expected number of times
    problems = []
    for key, old, new, n in EDITS:
        c = texts[key].count(old)
        if c != n:
            problems.append("%s: anchor found %d time(s), expected %d: %r" % (key, c, n, old[:70]))
    if problems:
        print("ABORT - nothing written:")
        for p in problems:
            print("  " + p)
        sys.exit(1)
    os.makedirs(ARCHIVE, exist_ok=True)
    for key, path in FILES.items():
        shutil.copy2(path, backup_name(key))
    for key, old, new, n in EDITS:
        texts[key] = texts[key].replace(old, new)
    for key, path in FILES.items():
        before = os.path.getsize(path)
        with open(path, "w", encoding="utf-8") as f:
            f.write(texts[key])
        print("patched %-11s %7d -> %7d bytes  (backup %s)" % (key, before, os.path.getsize(path), os.path.basename(backup_name(key))))
    import py_compile
    for key in ("memwrite", "regression", "parity"):
        py_compile.compile(FILES[key], doraise=True)
    print("python files compile OK")


if __name__ == "__main__":
    if "--restore" in sys.argv:
        restore()
    else:
        apply()

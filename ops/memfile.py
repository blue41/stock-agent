#!/usr/bin/env python3
"""Resolve a fund's LIVE memory file, and refuse to guess when copies disagree.

MEMORY_FILE in the prompts is a bare filename. For four funds that is unambiguous,
but stock-agent-platform.md exists in TWO places and the copies had diverged badly:

  ~/Documents/Documents - Mac/Claude/Projects/Stock Finance/  80,001 B, modified today
  <local-agent-mode-sessions>/.../spaces/.../memory/            5,425 B, last touched Sep 5

The AI Fund's rounds have been reading and writing the Projects copy all along; the
memory-dir copy is a stale duplicate. Tooling that assumed the memory dir was
reading a file nine days out of date.

Rule: when a name resolves to more than one file, the most recently MODIFIED one
wins and the divergence is reported. Never silently pick one.
"""
import glob, os

MEM_DIRS = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*/spaces/*/memory"))

# CANONICAL as of 2026-09-18: every fund's live memory file lives in the project
# folder, where Ian can open it. Previously the four non-ai funds wrote theirs
# into the Cowork space memory dir, which is app-managed internal state.
CANONICAL_DIR = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance")
# The second entry is the LEGACY folder - a near-identically named directory that
# bold/cruise/rocket/steady used to have connected. It stays in the search path
# on purpose: if a file ever reappears there it must be FOUND and reported as a
# duplicate, not silently ignored.
PROJECT_DIRS = [CANONICAL_DIR,
                os.path.expanduser("~/Documents/Claude/Projects/Stock Finance")]

FILENAME = {"ai": "stock-agent-platform.md", "steady": "stock-agent-steady-fund.md",
            "cruise": "stock-agent-cruise-fund.md", "bold": "stock-agent-bold-fund.md",
            "rocket": "stock-agent-rocket-fund.md"}


def candidates(fund):
    name = FILENAME[fund]
    out = []
    for d in MEM_DIRS + PROJECT_DIRS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            out.append(p)
    return sorted(set(out), key=lambda p: -os.path.getmtime(p))


def resolve(fund, verbose=True):
    """Path to the live memory file, plus a warning list.

    The canonical copy wins even if another is newer, so a stray file recreated
    in the space memory dir cannot silently take over mid-week. A newer
    non-canonical copy is reported loudly instead of being chosen quietly.
    """
    c = candidates(fund)
    warnings = []
    if not c:
        raise FileNotFoundError("no memory file found for fund %r (%s)" % (fund, FILENAME[fund]))
    canon = os.path.join(CANONICAL_DIR, FILENAME[fund])
    if canon in c and c[0] != canon:
        import time as _t
        warnings.append(
            "a NON-CANONICAL copy of %s is newer than the canonical one - using the canonical "
            "copy anyway:\n    canonical %s  %s\n    newer     %s  %s"
            % (FILENAME[fund], canon,
               _t.strftime("%Y-%m-%d %H:%M", _t.localtime(os.path.getmtime(canon))),
               c[0], _t.strftime("%Y-%m-%d %H:%M", _t.localtime(os.path.getmtime(c[0])))))
        if verbose:
            print("WARNING: " + warnings[-1])
        c = [canon] + [x for x in c if x != canon]
    if len(c) > 1:
        import time
        lines = ["DUPLICATE memory files for %r - using the most recently modified:" % fund]
        for p in c:
            lines.append("    %8d B  %s  %s" % (
                os.path.getsize(p),
                time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(p))), p))
        warnings.append("\n".join(lines))
        if verbose:
            print("WARNING: " + warnings[0])
    return c[0], warnings


if __name__ == "__main__":
    import sys
    for f in (sys.argv[1:] or sorted(FILENAME)):
        p, w = resolve(f, verbose=False)
        print("%-7s -> %s (%d B)%s" % (f, p, os.path.getsize(p), "   [DUPLICATES]" if w else ""))

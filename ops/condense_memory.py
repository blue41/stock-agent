#!/usr/bin/env python3
"""Condense a fund MEMORY_FILE without losing anything binding.

Every round reads its fund memory file in STEP 2, and it then sits in context for
every remaining turn. Bold's had grown to 336KB (~84k tokens), which is most of
why a Bold round cost ~3.3M tokens. The platform journal is the authoritative
history; this file needs the level registry, the lessons block, and recent status.

ALWAYS KEPT (verbatim, never filtered):
  - the frontmatter and fund header
  - the level-registry bullet run
  - the <!-- LESSONS LEARNED --> block wherever it sits
THEN, from the remaining narrative blocks:
  - every block dated within --days of today
  - for each CURRENTLY HELD ticker, the most recent --per-ticker blocks that state
    a level for it (so no live rule is lost even if the registry missed it)
Everything else is dropped; the full original is archived first.

Usage: condense_memory.py <fund_key> [--days 3] [--per-ticker 2] [--apply]
"""
import argparse, datetime, glob, json, os, re, shutil, sys, urllib.parse, urllib.request

FUNDS = {"ai": ("stock-agent-platform.md", "AI Fund"),
         "steady": ("stock-agent-steady-fund.md", "Steady AI Fund"),
         "cruise": ("stock-agent-cruise-fund.md", "Cruise AI Fund"),
         "bold": ("stock-agent-bold-fund.md", "Bold AI Fund"),
         "rocket": ("stock-agent-rocket-fund.md", "Rocket AI Fund")}
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
LEVEL_WORDS = ("add zone", "no-add", "ceiling", "reassess", "re-underwrit",
               "add level", "trim", "retire", "armed", "trigger")
DATE = re.compile(r"20\d\d-\d\d-\d\d")
L_START, L_END = "<!-- LESSONS LEARNED START -->", "<!-- LESSONS LEARNED END -->"


def held_tickers(portfolio):
    url = "http://127.0.0.1:8642/api/portfolios/" + urllib.parse.quote(portfolio)
    with urllib.request.urlopen(url, timeout=12) as r:
        d = json.loads(r.read().decode())
    return {p["ticker"] for p in d.get("positions") or []}


def split_blocks(text):
    return [b for b in text.split("\n\n") if b.strip()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fund", choices=sorted(FUNDS))
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--per-ticker", type=int, default=2)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    fname, portfolio = FUNDS[a.fund]
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import memfile
    path, _w = memfile.resolve(a.fund)
    if not path:
        sys.exit("memory file not found: " + fname)

    src = open(path, encoding="utf-8").read()
    tickers = held_tickers(portfolio)
    cutoff = (datetime.date.today() - datetime.timedelta(days=a.days)).isoformat()

    # The AI Fund's MEMORY_FILE is stock-agent-platform.md - the SHARED platform
    # reference that every sibling fund links to as [[stock-agent-platform]]. It holds
    # operating instructions, not a per-fund level registry, and condensing it would
    # damage knowledge four other tasks depend on. Refuse by name, not by accident.
    if a.fund == "ai":
        sys.exit("REFUSING: %s is the shared platform reference used by all five funds, "
                 "not a per-fund history. It is not a condense target. If it has grown "
                 "large, raise it with Ian rather than trimming it here." % fname)

    if L_START not in src or L_END not in src:
        sys.exit("no LESSONS LEARNED block - refusing to touch this file")
    li, lj = src.index(L_START), src.index(L_END) + len(L_END)
    lessons = src[li:lj]
    body = src[:li] + src[lj:]

    blocks = split_blocks(body)
    # Head = everything up to AND INCLUDING the last level-registry block. Anchoring
    # on the registry marker rather than on block length matters: the registry block
    # is the largest one in the file, so any size-based rule pushes it into the
    # droppable tail, which is exactly the content that must never be dropped.
    # Match the block whose FIRST LINE is the registry heading. Searching anywhere in
    # the block matches the frontmatter description too ("...portfolio, level registry").
    reg = [i for i, b in enumerate(blocks)
           if b.strip().split("\n")[0].lower().lstrip("#- ").startswith("level registry")]
    if not reg:
        sys.exit("no 'Level registry' block found - refusing to touch this file")
    # FIRST registry block, not the last: "level registry" also appears inside later
    # narrative blocks, and anchoring on the last one swallows the whole history.
    cut = reg[0] + 1
    while cut < len(blocks) and all(l.lstrip().startswith("- ") or not l.strip()
                                    for l in blocks[cut].split("\n")):
        cut += 1                                  # registry continuation bullets
    head, rest = blocks[:cut], blocks[cut:]

    keep, per_t, dropped = [], {t: 0 for t in tickers}, 0
    for b in reversed(rest):                      # newest first
        dates = DATE.findall(b)
        recent = any(d >= cutoff for d in dates)
        hit = None
        if any(w in b.lower() for w in LEVEL_WORDS):
            for t in tickers:
                if re.search(r"\b%s\b" % re.escape(t), b) and per_t[t] < a.per_ticker:
                    hit = t
                    break
        if recent or hit:
            keep.append(b)
            if hit:
                per_t[hit] += 1
        else:
            dropped += 1
    keep.reverse()

    note = ("> Condensed %s: narrative blocks older than %d days that stated no live level were dropped.\n"
            "> The platform journal is the authoritative history; the full previous file is archived at\n"
            "> ~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive/." %
            (datetime.date.today().isoformat(), a.days))
    new = "\n\n".join(head + [note] + keep) + "\n\n" + lessons + "\n"

    print("%s: %d -> %d bytes (%.0f%% smaller) | head %d, kept %d, dropped %d"
          % (fname, len(src.encode()), len(new.encode()),
             100 * (1 - len(new.encode()) / max(len(src.encode()), 1)),
             len(head), len(keep), dropped))
    print("   held: " + ", ".join("%s=%d" % (t, per_t[t]) for t in sorted(tickers)))
    missing = [t for t in sorted(tickers) if not re.search(r"\b%s\b" % re.escape(t), "\n".join(head))]
    if missing:
        print("   NOTE: no registry line in head for: " + ", ".join(missing))
    if not a.apply:
        print("   (dry run - pass --apply to write)")
        return
    os.makedirs(ARCHIVE, exist_ok=True)
    dest = os.path.join(ARCHIVE, fname[:-3] + "-full-" + datetime.date.today().isoformat() + ".md")
    shutil.copy(path, dest)
    open(path, "w", encoding="utf-8").write(new)
    print("   archived -> " + dest + "\n   written.")


if __name__ == "__main__":
    main()

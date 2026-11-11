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

FUNDS = {"ai": ("stock-agent-ai-fund.md", "AI Fund"),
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


def fit_to_cap(head, reg0, note, keep, lessons, cap, today):
    """Bring the condensed file to <= cap bytes; returns (text, [what was done]).

    2026-11-10: the age/level filter alone could finish "successfully" on a file that
    was over the cap, because the always-kept head (Rocket's registry: ~40 KB of the
    50 KB cap) was never measured against it. Steps, least harmful first, each only
    while the file is still over the cap:
      1. drop earlier "> Condensed" notes (each run added one and kept the rest)
      2. drop kept narrative blocks, oldest first (never OPERATING NOTES)
      3. trim the longest registry bullets from the MIDDLE: the opening sentence
         (entry + thesis) and the newest sentences at the end (current levels) stay,
         the oldest history after the opening goes, with a marker left in its place.
    The full original is archived before anything is written.
    """
    head, keep, actions = list(head), list(keep), []
    build = lambda: "\n\n".join(head + [note] + keep) + "\n\n" + lessons + "\n"  # noqa: E731
    size = lambda: len(build().encode())                                         # noqa: E731
    if size() <= cap:
        return build(), actions

    old_notes = [b for b in keep if b.lstrip().startswith("> Condensed ")]
    if old_notes:
        keep = [b for b in keep if b not in old_notes]
        actions.append("dropped %d earlier condense note(s)" % len(old_notes))

    n = 0
    while size() > cap:
        i = next((i for i, b in enumerate(keep)
                  if not b.strip().startswith("<!-- OPERATING NOTES START -->")), None)
        if i is None:
            break
        del keep[i]
        n += 1
    if n:
        actions.append("dropped %d more narrative block(s), oldest first" % n)

    marker = "[older history trimmed %s - full line in memory-archive]" % today
    trimmed = {}
    while size() > cap:
        best = None                                   # (bytes, block idx, line idx, parts)
        for bi in range(reg0, len(head)):
            for li, line in enumerate(head[bi].split("\n")):
                if not line.lstrip().startswith("- "):
                    continue
                parts = line.split(". ")
                spare = len(parts) - (3 if marker in parts else 2)   # opening + newest stay
                if spare > 0 and (best is None or len(line.encode()) > best[0]):
                    best = (len(line.encode()), bi, li, parts)
        if best is None:
            break
        _, bi, li, parts = best
        if marker not in parts:
            parts.insert(1, marker)
        del parts[2]                                  # oldest sentence after the opening
        lines = head[bi].split("\n")
        lines[li] = ". ".join(parts)
        head[bi] = "\n".join(lines)
        name = parts[0].lstrip("- ").split(" ")[0]
        trimmed[name] = trimmed.get(name, 0) + 1
    if trimmed:
        actions.append("trimmed oldest registry history: " + ", ".join(
            "%s -%d sentence(s)" % kv for kv in sorted(trimmed.items())))
    return build(), actions


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fund", choices=sorted(FUNDS))
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--per-ticker", type=int, default=2)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--max-bytes", type=int, default=None,
                    help="override the fund's MEMORY_FILE_MAX_BYTES cap")
    a = ap.parse_args()

    fname, portfolio = FUNDS[a.fund]
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import memfile
    path, _w = memfile.resolve(a.fund)
    if not path:
        sys.exit("memory file not found: " + fname)
    import memwrite
    cap = a.max_bytes or memwrite.cap_for(a.fund)   # same cap memwrite.py reports against

    src = open(path, encoding="utf-8").read()
    tickers = held_tickers(portfolio)
    cutoff = (datetime.date.today() - datetime.timedelta(days=a.days)).isoformat()

    # 2026-10-15: the AI Fund's memory was split out of the platform reference into
    # stock-agent-ai-fund.md, so it condenses like the other four. The platform file
    # is reference only and is not a fund key here.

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
        # 2026-10-16: the OPERATING NOTES block is kept whatever its age (it carries its
        # own verified dates and its own cap; memwrite.py notes maintains it).
        if b.strip().startswith("<!-- OPERATING NOTES START -->"):
            keep.append(b)
            continue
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
    new, cap_actions = fit_to_cap(head, reg[0], note, keep, lessons, cap,
                                  datetime.date.today().isoformat())

    print("%s: %d -> %d bytes (%.0f%% smaller) | head %d, kept %d, dropped %d"
          % (fname, len(src.encode()), len(new.encode()),
             100 * (1 - len(new.encode()) / max(len(src.encode()), 1)),
             len(head), len(keep), dropped))
    for act in cap_actions:
        print("   CAP %d: %s" % (cap, act))
    if len(new.encode()) > cap:
        # Never report success on a file that is still over the cap.
        sys.exit("STILL OVER CAP: %d > %d bytes after every cap step - nothing written. "
                 "The registry and lessons need a manual rewrite." % (len(new.encode()), cap))
    print("   held: " + ", ".join("%s=%d" % (t, per_t[t]) for t in sorted(tickers)))
    missing = [t for t in sorted(tickers) if not re.search(r"\b%s\b" % re.escape(t), "\n".join(head))]
    if missing:
        print("   NOTE: no registry line in head for: " + ", ".join(missing))
    if not a.apply:
        print("   (dry run - pass --apply to write)")
        return
    os.makedirs(ARCHIVE, exist_ok=True)
    dest = os.path.join(ARCHIVE, fname[:-3] + "-full-" + datetime.date.today().isoformat() + ".md")
    if os.path.exists(dest):
        # A second run on the same day must not overwrite the day's first full archive
        # with an already-condensed file (the cap steps can trim registry history).
        dest = dest[:-3] + "-" + datetime.datetime.now().strftime("%H%M%S") + ".md"
    shutil.copy(path, dest)
    open(path, "w", encoding="utf-8").write(new)
    print("   archived -> " + dest + "\n   written.")


if __name__ == "__main__":
    main()

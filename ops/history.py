#!/usr/bin/env python3
"""On-demand lookup into everything a round no longer carries in context.

The round digest is a DEFAULT VIEW, not a limit. Nothing has been deleted: the
condensed narrative lives in the memory archive and the full journal lives on the
platform. This searches both and returns only the matching slice, so a round can
reach any of it in one call instead of pre-loading all of it on every turn.

  history.py <fund> --ticker RKLB              # every mention, newest first
  history.py <fund> --find "no-add ceiling"    # free-text search
  history.py <fund> --journal-id 212           # one full journal entry body
  history.py <fund> --date 2026-09-04          # everything from that day
Add --full to lift the per-hit truncation, --max N to change how many hits.
"""
import argparse, glob, json, os, re, sys, urllib.parse, urllib.request

BASE = "http://127.0.0.1:8642"
from round_context import load_fund_tokens  # noqa: E402  (sibling script)

_TOKENS = load_fund_tokens()
FUNDS = {
    "ai":     ("AI Fund", "AI Trader", _TOKENS.get("ai"), "stock-agent-platform"),
    "steady": ("Steady AI Fund", "Steady AI Trader", _TOKENS.get("steady"), "stock-agent-steady-fund"),
    "cruise": ("Cruise AI Fund", "Cruise AI Trader", _TOKENS.get("cruise"), "stock-agent-cruise-fund"),
    "bold":   ("Bold AI Fund", "Bold AI Trader", _TOKENS.get("bold"), "stock-agent-bold-fund"),
    "rocket": ("Rocket AI Fund", "Rocket AI Trader", _TOKENS.get("rocket"), "stock-agent-rocket-fund"),
}
ARCHIVE = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive")
# The project folder holds every live memory file since 2026-09-18. The space
# memory dir and the legacy project folder stay in the search path so an old or
# stray copy is still FOUND by a history query rather than silently missed.
LIVE_MEM = [os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance")] + \
    glob.glob(os.path.expanduser(
        "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*/spaces/*/memory")) + [
    os.path.expanduser("~/Documents/Claude/Projects/Stock Finance")]   # see memfile.py


def journal(account, token, limit):
    q = urllib.parse.urlencode({"account": account, "limit": limit})
    req = urllib.request.Request(BASE + "/api/journal?" + q)
    req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def sources(stem):
    """Archived full memory (newest first), then the live condensed file."""
    out = []
    for p in sorted(glob.glob(os.path.join(ARCHIVE, stem + "-full-*.md")), reverse=True):
        out.append(("archive:" + os.path.basename(p), open(p, encoding="utf-8", errors="ignore").read()))
    for d in LIVE_MEM:
        p = os.path.join(d, stem + ".md")
        if os.path.exists(p):
            out.append(("memory:" + stem + ".md", open(p, encoding="utf-8", errors="ignore").read()))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fund", choices=sorted(FUNDS))
    ap.add_argument("--ticker")
    ap.add_argument("--find")
    ap.add_argument("--date")
    ap.add_argument("--journal-id", type=int)
    ap.add_argument("--max", type=int, default=8)
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--scan", type=int, default=60, help="journal entries to scan")
    a = ap.parse_args()
    portfolio, account, token, stem = FUNDS[a.fund]

    if a.ticker:
        pat = re.compile(r"\b%s\b" % re.escape(a.ticker.upper()))
    elif a.find:
        pat = re.compile(re.escape(a.find), re.I)
    elif a.date:
        pat = re.compile(re.escape(a.date))
    elif a.journal_id is None:
        sys.exit("give one of --ticker / --find / --date / --journal-id")

    hits = 0
    if a.journal_id is not None:
        for e in journal(account, token, a.scan):
            if str(e.get("id")) == str(a.journal_id) or ("id %d" % a.journal_id) in (e.get("title") or ""):
                print("=== JOURNAL %s | %s" % (e.get("at", "")[:16], e.get("title")))
                print(e.get("body") or "(no body)")
                return
        print("journal id %d not in the last %d entries - raise --scan" % (a.journal_id, a.scan))
        return

    print("=== JOURNAL (last %d entries scanned) ===" % a.scan)
    try:
        for e in journal(account, token, a.scan):
            body = (e.get("body") or "") + " " + (e.get("title") or "")
            if not pat.search(body):
                continue
            hits += 1
            print("\n--- %s | %s" % (e.get("at", "")[:16], e.get("title")))
            txt = e.get("body") or ""
            print(txt if a.full else txt[:1200] + ("\n  [...truncated, --full for all]" if len(txt) > 1200 else ""))
            if hits >= a.max:
                print("\n[stopped at --max %d]" % a.max)
                break
    except Exception as exc:
        print("journal unavailable: %s" % exc)

    print("\n=== MEMORY (archived full history + live file) ===")
    mhits = 0
    for label, text in sources(stem):
        for block in text.split("\n\n"):
            if pat.search(block):
                mhits += 1
                print("\n--- %s" % label)
                print(block if a.full else block[:1200] + ("\n  [...truncated, --full for all]" if len(block) > 1200 else ""))
                if mhits >= a.max:
                    print("\n[stopped at --max %d]" % a.max)
                    return
    if not mhits:
        print("(no match in memory)")


if __name__ == "__main__":
    main()

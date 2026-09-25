#!/usr/bin/env python3
"""Connector spend on HELD rounds - the clearest read on whether the retro
lessons about round discipline are actually being followed.

A held round is one that placed no trade and posted no journal entry. The
standing lesson across the funds is that such a round should cost close to
nothing: read the one-call context, conclude nothing fires, stop. This counts
what those rounds actually spent, per fund per day.

Only tool_use blocks are counted - never raw transcript text. The prompts
themselves name every connector, and a substring search over the transcript
reports 100 pct usage on every round, which is how earlier readings went wrong.

Usage: python3 ops/held_round_spend.py [--days 10]
"""
import argparse, collections, glob, json, os, time

BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))

# outbound research/data connectors - the expensive part of a round
CONNECTOR_HINTS = ("Massive", "Bright_Data", "WebSearch", "WebFetch",
                   "Alpha_Vantage", "OilPrice")


def task_of(p):
    sk = os.path.join(p, "uploads", "SKILL.md")
    if not os.path.isfile(sk):
        return None
    for ln in open(sk, errors="ignore").readlines()[:6]:
        if ln.startswith("name:"):
            return ln.split(":", 1)[1].strip()
    return None


def scan(p):
    """(connector_calls, posted_journal, placed_trade) for one run."""
    conn = 0
    posted = traded = False
    for f in glob.glob(p + "/.claude/projects/*/*.jsonl"):
        for ln in open(f, errors="ignore"):
            if "tool_use" not in ln:
                continue
            try:
                o = json.loads(ln)
            except Exception:
                continue
            for b in (o.get("message") or {}).get("content") or []:
                if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                    continue
                nm = b.get("name", "")
                if any(h in nm for h in CONNECTOR_HINTS):
                    conn += 1
                inp = b.get("input") or {}
                blob = " ".join(str(inp.get(k, "")) for k in
                                ("command", "script", "url", "path"))
                if "/api/journal" in blob and ("POST" in blob or "-d " in blob or "json=" in blob):
                    posted = True
                if "/api/trade" in blob or "/api/orders" in blob:
                    traded = True
    return conn, posted, traded


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    a = ap.parse_args()
    cut = time.time() - a.days * 86400
    agg = collections.defaultdict(lambda: [0, 0, 0])  # held, conn_calls, zero_spend
    for root in BASE:
        for d in os.listdir(root):
            p = os.path.join(root, d)
            t = task_of(p)
            if not t or not t.startswith("ai-trading"):
                continue
            try:
                st = os.stat(p).st_mtime
            except OSError:
                continue
            if st < cut:
                continue
            conn, posted, traded = scan(p)
            if posted or traded:
                continue
            k = (time.strftime("%Y-%m-%d", time.localtime(st)), t)
            r = agg[k]
            r[0] += 1
            r[1] += conn
            r[2] += 1 if conn == 0 else 0
    print("%-11s %-20s %6s %14s %14s" %
          ("day", "task", "held", "conn/held", "zero-spend"))
    for k in sorted(agg):
        held, conn, zero = agg[k]
        print("%-11s %-20s %6d %14.2f %11d/%d" %
              (k[0], k[1], held, conn / max(held, 1), zero, held))


if __name__ == "__main__":
    main()

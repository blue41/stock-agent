#!/usr/bin/env python3
"""What notify.py actually reported, per channel, per round - over N days.

Reads only the NOTIFY RESULTS / NOTIFY DRY RUN blocks notify.py itself printed
into each run's tool_result. Never counts channel names in raw transcript text:
the prompts name every channel, so a substring search reports delivery on every
round whether or not anything was sent.

Usage: python3 ops/notify_history.py [--days 2] [--rows]
"""
import argparse, collections, glob, json, os, re, time

BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))


def task_of(p):
    sk = os.path.join(p, "uploads", "SKILL.md")
    if not os.path.isfile(sk):
        return None
    for ln in open(sk, errors="ignore").readlines()[:6]:
        if ln.startswith("name:"):
            return ln.split(":", 1)[1].strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--rows", action="store_true")
    a = ap.parse_args()
    cut = time.time() - a.days * 86400
    rows = []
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
            for f in glob.glob(p + "/.claude/projects/*/*.jsonl"):
                for ln in open(f, errors="ignore"):
                    if "NOTIFY" not in ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    for b in (o.get("message") or {}).get("content") or []:
                        if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                            continue
                        txt = b.get("content")
                        if isinstance(txt, list):
                            txt = " ".join(x.get("text", "") for x in txt if isinstance(x, dict))
                        txt = str(txt)
                        i = txt.find("NOTIFY RESULTS")
                        if i < 0:
                            continue
                        block = txt[i:i + 1500]
                        for ch in ("email-en", "email-ja", "webhook-zh"):
                            m = re.search(re.escape(ch) + r"(?: \([^)]*\))?:\s*([^\n]{0,110})", block)
                            if m:
                                rows.append((st, t, ch, m.group(1).strip()))
    rows.sort()
    agg = collections.defaultdict(collections.Counter)
    for st, t, ch, msg in rows:
        day = time.strftime("%Y-%m-%d", time.localtime(st))
        low = msg.lower()
        state = ("sent" if low.startswith("sent") else
                 "drafted" if low.startswith("draft") else
                 "dry" if low.startswith("dry") else "FAILED")
        agg[(day, ch)][state] += 1
        if a.rows:
            print("%s %-18s %-10s %s" % (time.strftime("%m-%d %H:%M", time.localtime(st)), t, ch, msg[:90]))
    print("\n%-11s %-11s %s" % ("day", "channel", "outcomes"))
    for k in sorted(agg):
        print("%-11s %-11s %s" % (k[0], k[1], dict(agg[k])))
    if not rows:
        print("no NOTIFY RESULTS blocks in the window")


if __name__ == "__main__":
    main()

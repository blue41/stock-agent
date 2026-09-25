#!/usr/bin/env python3
"""Delivery outcome of the Chinese (LINE) channel per round, over N days.

Reads ONLY the 'webhook-zh:' lines notify.py itself emitted in each run's
transcript. It never counts Chinese characters or HTTP codes found in raw
transcript text - the prompts themselves contain both, which produced false
"192 of 192 delivered" style readings before.

Usage: python3 ops/zh_history.py [--days 3]
"""
import argparse, glob, json, os, re, time

BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))


def task_of(p):
    sk = os.path.join(p, "uploads", "SKILL.md")
    if not os.path.isfile(sk):
        return None
    for ln in open(sk, errors="ignore").readlines()[:6]:
        if ln.startswith("name:"):
            return ln.split(":", 1)[1].strip()
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3)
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
                    if "webhook-zh:" not in ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    # tool_result content only - never the raw prompt text
                    c = (o.get("message") or {}).get("content")
                    if not isinstance(c, list):
                        continue
                    for b in c:
                        if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                            continue
                        txt = b.get("content")
                        if isinstance(txt, list):
                            txt = " ".join(x.get("text", "") for x in txt if isinstance(x, dict))
                        for m in re.finditer(r"webhook-zh:\s*([^\n]{0,120})", str(txt)):
                            rows.append((st, t, m.group(1).strip()))
    rows.sort()
    ok = collections_ok = 0
    per_day = {}
    for st, t, msg in rows:
        day = time.strftime("%Y-%m-%d", time.localtime(st))
        sent = msg.lower().startswith("sent") or "delivered ok" in msg.lower()
        d = per_day.setdefault(day, {"sent": 0, "failed": 0, "reasons": {}})
        if sent:
            d["sent"] += 1
        else:
            d["failed"] += 1
            key = re.sub(r"\d{3,}", "#", msg)[:70]
            d["reasons"][key] = d["reasons"].get(key, 0) + 1
    for day in sorted(per_day):
        d = per_day[day]
        print("%s  sent=%-4d failed=%d" % (day, d["sent"], d["failed"]))
        for k, v in sorted(d["reasons"].items(), key=lambda x: -x[1]):
            print("      %3dx  %s" % (v, k))
    if not per_day:
        print("no webhook-zh lines in the window")


if __name__ == "__main__":
    main()

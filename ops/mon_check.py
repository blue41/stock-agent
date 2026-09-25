#!/usr/bin/env python3
"""Two precise answers: what notify.py reported per round today, and the registry state."""
import glob, json, os, re, sys, time

DATE = time.strftime("%Y-%m-%d")
BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))


def task_of(d):
    sk = os.path.join(d, "uploads", "SKILL.md")
    if not os.path.exists(sk):
        return None
    for ln in open(sk, errors="ignore").readlines()[:6]:
        if ln.startswith("name:"):
            return ln.split(":", 1)[1].strip()
    return None


print("=== every 'webhook-zh:' line notify.py emitted today ===")
rows = []
for root in BASE:
    for d in os.listdir(root):
        # Session dirs were named local_<uuid>/ until 2026-09-15 and are named
        # <shorthash>/ after that. Identify a run by its contents, not its name.
        p = os.path.join(root, d)
        if not os.path.isfile(os.path.join(p, "uploads", "SKILL.md")):
            continue
        try:
            st = os.stat(p).st_mtime
        except OSError:
            continue
        if time.strftime("%Y-%m-%d", time.localtime(st)) != DATE:
            continue
        nm = task_of(p)
        if not nm or not nm.startswith("ai-trading"):
            continue
        for f in glob.glob(p + "/.claude/projects/*/*.jsonl"):
            blob = open(f, errors="ignore").read()
            for m in re.finditer(r"webhook-zh:\s*([^\"\\\n,}]{0,70})", blob):
                rows.append((time.strftime("%H:%M", time.localtime(st)), nm, m.group(1).strip()))
seen = set()
for t, nm, res in sorted(rows):
    k = (t, nm, res)
    if k in seen:
        continue
    seen.add(k)
    print("  %-6s %-20s %s" % (t, nm, res))
if not rows:
    print("  (none captured)")
ok = sum(1 for _, _, r in rows if "sent" in r.lower())
bad = sum(1 for _, _, r in rows if "fail" in r.lower())
print("  --> sent=%d  failed=%d" % (ok, bad))

print("\n=== AI Fund level registry, verbatim ===")
P = os.path.expanduser(
    "~/Documents/Documents - Mac/Claude/Projects/Stock Finance/stock-agent-platform.md")
txt = open(P, encoding="utf-8").read()
i = txt.find("## Level registry (AI Fund)")
if i < 0:
    print("  HEADING NOT FOUND")
    sys.exit()
seg = txt[i:i + 4000]
end = seg.find("\n## ", 5)
seg = seg[:end] if end > 0 else seg
lines = [l for l in seg.split("\n") if l.strip()]
print("  lines in section: %d" % len(lines))
for l in lines[:20]:
    print("   " + " ".join(l.split())[:150])
print("\n  journal ids cited in section : %d  %s"
      % (len(set(re.findall(r"#\d+", seg))), sorted(set(re.findall(r"#\d+", seg)))[:14]))
print("  DELIBERATE NO-LEVEL in section: %d" % seg.count("DELIBERATE NO-LEVEL"))

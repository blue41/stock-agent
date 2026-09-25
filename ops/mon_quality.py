#!/usr/bin/env python3
"""Did rounds actually hit the fallback, and did they actually call history.py?

Searching the raw transcript for these strings returns 96/96 because BOTH appear
in the prompt itself ("If it prints ROUND CONTEXT FAILED, fall back..." and the
history.py usage line). Same trap as counting Han characters. Only a tool_result
counts as a real failure, and only a tool_use input counts as a real invocation.
"""
import glob, json, os, re, time

DATE = time.strftime("%Y-%m-%d")
BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))

fails, hist, sessions = [], [], 0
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
        sk = os.path.join(p, "uploads", "SKILL.md")
        if not os.path.exists(sk):
            continue
        nm = ""
        for ln in open(sk, errors="ignore").readlines()[:6]:
            if ln.startswith("name:"):
                nm = ln.split(":", 1)[1].strip()
        if not nm.startswith("ai-trading"):
            continue
        sessions += 1
        when = time.strftime("%H:%M", time.localtime(st))
        for f in glob.glob(p + "/.claude/projects/*/*.jsonl"):
            for ln in open(f, errors="ignore").read().splitlines():
                try:
                    o = json.loads(ln)
                except Exception:
                    continue
                content = (o.get("message") or {}).get("content") or []
                if not isinstance(content, list):
                    continue
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    if c.get("type") == "tool_use":
                        blob = json.dumps(c.get("input") or {})
                        if re.search(r"ops/history\.py\s+\w+\s+--", blob):
                            hist.append((when, nm, " ".join(blob.split())[:110]))
                    elif c.get("type") == "tool_result":
                        s = json.dumps(c.get("content"))
                        if "ROUND CONTEXT FAILED" in s:
                            fails.append((when, nm, " ".join(s.split())[:110]))

print("ai-trading sessions today: %d\n" % sessions)
print("ROUND CONTEXT FAILED in actual tool OUTPUT: %d" % len(fails))
for r in sorted(set(fails))[:8]:
    print("   %-6s %-20s %s" % r)
print("\nreal history.py INVOCATIONS: %d" % len(hist))
for r in sorted(set(hist))[:10]:
    print("   %-6s %-20s %s" % r)

#!/usr/bin/env python3
"""Recompute the Sep 8-11 2026 token baseline with the message-deduped counter.

The old BASELINE numbers in round_cost_report.py were counted once per transcript LINE;
a message with several content blocks was counted once per block (~2x for Opus/Sonnet).
The Sep 8-11 Cowork run dirs are now in the run-archive tarballs, so this pulls their
transcripts out of the archive (index.jsonl -> tarball members) into a temp dir and
re-counts them with round_cost_report.usage_of_files. Prints mean billed tokens per
weekday per task and the runs/day it is based on. Read-only on the archive.
"""
import collections, datetime, json, os, sys, tarfile, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import round_cost_report as rcr

ARCH = os.path.expanduser("~/Documents/Documents - Mac/Claude/Projects/Stock Finance/run-archive")
DAYS = {"2026-09-08", "2026-09-09", "2026-09-10", "2026-09-11"}
if len(sys.argv) > 1:
    DAYS = set(sys.argv[1].split(","))

want = collections.defaultdict(dict)   # tarball -> {run path: (task, day)}
for ln in open(os.path.join(ARCH, "index.jsonl")):
    r = json.loads(ln)
    if r.get("source") != "cowork" or not str(r.get("task", "")).startswith("ai-trading"):
        continue
    day = r["mtime"][:10]
    if day in DAYS:
        want[r["tarball"]][r["path"]] = (r["task"], day)
print("runs selected:", sum(len(v) for v in want.values()), "across", len(want), "tarball(s)")

tmp = tempfile.mkdtemp(prefix="baseline-")
files = collections.defaultdict(list)   # (task, day, run) -> [jsonl paths]
for tb, runs in want.items():
    with tarfile.open(os.path.join(ARCH, tb), "r:gz") as tf:
        for m in tf:
            if not m.isfile() or not m.name.endswith(".jsonl"):
                continue
            top = m.name.split("/")[0]
            if top not in runs or "/.claude/projects/" not in m.name:
                continue
            tf.extract(m, tmp, filter="data") if hasattr(tarfile, "data_filter") else tf.extract(m, tmp)
            task, day = runs[top]
            files[(task, day, top)].append(os.path.join(tmp, m.name))

per = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0, 0]))  # task -> day -> [tokens, runs, peak]
for (task, day, run), fl in files.items():
    tok, turns, peak = rcr.usage_of_files(fl)
    d = per[task][day]
    d[0] += tok; d[1] += 1; d[2] = max(d[2], peak)

print("%-18s %-11s %6s %12s %10s" % ("task", "day", "runs", "tokens", "peak ctx"))
means = {}
for task in sorted(per):
    tot = 0; n = 0
    for day in sorted(per[task]):
        tok, runs, peak = per[task][day]
        print("%-18s %-11s %6d %12s %10s" % (task, day, runs, format(tok, ","), format(peak, ",")))
        tot += tok; n += 1
    means[task] = tot / n if n else 0
print()
print("MEAN billed tokens per weekday (deduped) vs the OLD baseline constant:")
for task, m in sorted(means.items()):
    old = rcr.BASELINE.get(task, 0)
    print("  %-18s %12s   old %12s   ratio %.2fx" % (task, format(int(m), ","), format(old, ","), (old / m) if m else 0))
print("temp files in", tmp)

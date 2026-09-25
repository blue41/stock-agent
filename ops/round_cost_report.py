#!/usr/bin/env python3
"""Token cost per scheduled round, read from the local run transcripts.

Each scheduled run leaves a session directory under the Cowork local-agent-mode
store; uploads/SKILL.md identifies which task it was, and the .jsonl transcript
carries per-turn usage. This sums that up per task per day so a change to the
prompts can be measured instead of guessed.

Usage:  python3 ops/round_cost_report.py [--days 10] [--task ai-trading-bold]
"""
import argparse, collections, glob, json, os, time

BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))

# Measured 2026-09-08..11, BEFORE the 2026-09-13 changes (one-call round context,
# notify in one call, condensed memory files). Mean billed tokens per weekday.
BASELINE = {"ai-trading": 67_050_000, "ai-trading-bold": 93_760_000,
            "ai-trading-cruise": 78_510_000, "ai-trading-rocket": 57_350_000}
BASELINE_RUNS = 24


def task_name(session_dir):
    sk = os.path.join(session_dir, "uploads", "SKILL.md")
    if not os.path.exists(sk):
        return None
    try:
        for ln in open(sk, errors="ignore").readlines()[:6]:
            if ln.startswith("name:"):
                return ln.split(":", 1)[1].strip()
    except Exception:
        pass
    return None


def usage_of(session_dir):
    tok = turns = peak = 0
    for f in glob.glob(session_dir + "/.claude/projects/*/*.jsonl"):
        try:
            lines = open(f, errors="ignore").read().splitlines()
        except Exception:
            continue
        for ln in lines:
            if '"usage"' not in ln:
                continue
            try:
                o = json.loads(ln)
            except Exception:
                continue
            u = (o.get("message") or {}).get("usage") or o.get("usage")
            if not isinstance(u, dict):
                continue
            ctx = ((u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
                   + (u.get("cache_read_input_tokens") or 0))
            tok += ctx + (u.get("output_tokens") or 0)
            peak = max(peak, ctx)
            if o.get("type") == "assistant":
                turns += 1
    return tok, turns, peak


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--task", default="ai-trading")
    a = ap.parse_args()
    cut = time.time() - a.days * 86400

    agg = collections.defaultdict(lambda: [0, 0, 0, 0])   # runs, tokens, turns, peak
    for root in BASE:
        for d in os.listdir(root):
            # Session dirs were named local_<uuid>/ until 2026-09-15 and are
            # named <shorthash>/ after that. Identify a run by its contents,
            # not by the directory name, so both layouts are counted.
            p = os.path.join(root, d)
            if not os.path.isfile(os.path.join(p, "uploads", "SKILL.md")):
                continue
            try:
                st = os.stat(p).st_mtime
            except OSError:
                continue
            if st < cut:
                continue
            nm = task_name(p)
            if not nm or not nm.startswith(a.task):
                continue
            tok, turns, peak = usage_of(p)
            k = (time.strftime("%Y-%m-%d", time.localtime(st)), nm)
            r = agg[k]
            r[0] += 1
            r[1] += tok
            r[2] += turns
            r[3] = max(r[3], peak)

    print("%-11s %-20s %5s %14s %12s %10s %10s" %
          ("day", "task", "runs", "tokens", "per run", "turns/run", "peak ctx"))
    for k in sorted(agg):
        runs, tok, turns, peak = agg[k]
        print("%-11s %-20s %5d %14s %12s %10.1f %10s" %
              (k[0], k[1], runs, "{:,}".format(tok), "{:,}".format(tok // max(runs, 1)),
               turns / max(runs, 1), "{:,}".format(peak)))

    days = sorted({k[0] for k in agg})
    if not days:
        print("\nno runs found in the window")
        return
    last = days[-1]
    print("\nvs the pre-change baseline (mean weekday, 2026-09-08..11), for %s:" % last)
    tot_now = tot_base = 0
    for task, base in sorted(BASELINE.items()):
        now = agg.get((last, task), [0, 0, 0, 0])[1]
        runs = agg.get((last, task), [0, 0, 0, 0])[0]
        if not runs:
            print("  %-20s no runs" % task)
            continue
        tot_now += now
        tot_base += base
        print("  %-20s %14s vs %14s   %+.0f%%   (%d runs vs %d)" %
              (task, "{:,}".format(now), "{:,}".format(base),
               100.0 * (now - base) / base, runs, BASELINE_RUNS))
    if tot_base:
        print("  %-20s %14s vs %14s   %+.0f%%" %
              ("TOTAL", "{:,}".format(tot_now), "{:,}".format(tot_base),
               100.0 * (tot_now - tot_base) / tot_base))
        print("\n  Note: compare like with like - a day with fewer runs (holiday, Mac asleep,")
        print("  a fund disabled) is not a saving. Check the runs column before reading the %.")


if __name__ == "__main__":
    main()

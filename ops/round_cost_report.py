#!/usr/bin/env python3
"""Token cost per scheduled round, read from the local run transcripts.

Two sources are counted, and every row says which one it came from:

  cowork  Each Cowork scheduled run leaves a session directory under the
          local-agent-mode store; uploads/SKILL.md identifies which task it was,
          and the .jsonl transcript carries per-turn usage.
  claude-code  Since 2026-10-14 the funds can also run as local Claude Code scheduled
          tasks (~/.claude/scheduled-tasks/<id>/). Each run is one transcript in
          ~/.claude/projects/*/ whose first user message starts with
          <scheduled-task name="<id>" ...>, which identifies the task.

So a change to the prompts - or the move from Cowork to Claude Code tasks - can be
measured instead of guessed. During a cutover a fund can show both sources on
the same day; the baseline comparison adds them together.

Usage:
  python3 ops/round_cost_report.py [--days 10] [--task ai-trading-bold] [--source cowork|claude-code|all]
"""
import argparse, datetime, collections, glob, json, os, re, time

BASE = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*"))
LOCAL_TRANSCRIPTS = os.path.expanduser("~/.claude/projects/*/*.jsonl")
SCHED_RE = re.compile(r'<scheduled-task name="([^"]+)"')

# Measured 2026-09-08..11, BEFORE the 2026-09-13 changes (one-call round context,
# notify in one call, condensed memory files). Mean billed tokens per weekday.
# Recounted 2026-10-16 with the message-deduped counter (ops/baseline_recompute.py,
# from the run-archive): the earlier constants (67.05M / 93.76M / 78.51M / 57.35M)
# were counted once per transcript line and ran 1.7-2.1x high.
BASELINE = {"ai-trading": 39_640_000, "ai-trading-bold": 47_710_000,
            "ai-trading-cruise": 37_170_000, "ai-trading-rocket": 31_760_000}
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


def usage_of_files(files):
    # One API message can be written to the transcript as several lines (one per content
    # block: thinking, text, tool_use), each carrying the SAME usage. Fable 5.1 emits
    # 3-5 blocks per message, so counting every line overstated Rocket 2.5-3x on
    # 2026-10-15/16. Count each message id once.
    tok = turns = peak = 0
    seen = set()
    for f in files:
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
            mid = (o.get("message") or {}).get("id") or o.get("uuid")
            if mid in seen:
                continue
            seen.add(mid)
            ctx = ((u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
                   + (u.get("cache_read_input_tokens") or 0))
            tok += ctx + (u.get("output_tokens") or 0)
            peak = max(peak, ctx)
            if o.get("type") == "assistant":
                turns += 1
    return tok, turns, peak


def usage_of(session_dir):
    return usage_of_files(glob.glob(session_dir + "/.claude/projects/*/*.jsonl"))


def cowork_runs(cut, prefix):
    """Yield (mtime, task, tokens, turns, peak) for Cowork scheduled runs."""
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
            if not nm or not nm.startswith(prefix):
                continue
            yield (st,) + (nm,) + usage_of(p)


def local_task_of(path):
    """The scheduled-task name of a local Claude Code transcript, or None.

    Only the first real user message is checked, so an interactive session that
    merely mentions a task is never counted as a run."""
    try:
        with open(path, errors="ignore") as fh:
            for i, ln in enumerate(fh):
                if i > 40:
                    return None
                try:
                    o = json.loads(ln)
                except Exception:
                    continue
                if o.get("type") != "user":
                    continue
                c = (o.get("message") or {}).get("content")
                if isinstance(c, list):
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
                m = SCHED_RE.search(c or "")
                return m.group(1) if m else None
    except OSError:
        return None
    return None


def local_runs(cut, prefix):
    """Yield (mtime, task, tokens, turns, peak) for local Claude Code scheduled runs."""
    for f in glob.glob(LOCAL_TRANSCRIPTS):
        try:
            st = os.stat(f).st_mtime
        except OSError:
            continue
        if st < cut:
            continue
        nm = local_task_of(f)
        if not nm or not nm.startswith(prefix):
            continue
        yield (st,) + (nm,) + usage_of_files([f])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--task", default="ai-trading")
    ap.add_argument("--source", choices=["cowork", "claude-code", "all"], default="all")
    a = ap.parse_args()
    # Calendar days, not a rolling N*24h window: --days 1 = today, --days 2 = yesterday
    # and today. The rolling cut made the first row a partial day (2026-10-11: 19 of 24
    # runs showed for Oct 6 and read like missed rounds).
    _today = datetime.date.today()
    cut = time.mktime((_today - datetime.timedelta(days=a.days - 1)).timetuple())
    sources = []
    if a.source in ("cowork", "all"):
        sources.append(("cowork", cowork_runs(cut, a.task)))
    if a.source in ("claude-code", "all"):
        sources.append(("claude-code", local_runs(cut, a.task)))

    agg = collections.defaultdict(lambda: [0, 0, 0, 0])   # runs, tokens, turns, peak
    for src, runs in sources:
        for st, nm, tok, turns, peak in runs:
            k = (time.strftime("%Y-%m-%d", time.localtime(st)), nm, src)
            r = agg[k]
            r[0] += 1
            r[1] += tok
            r[2] += turns
            r[3] = max(r[3], peak)

    print("%-11s %-20s %-11s %5s %14s %12s %10s %10s" %
          ("day", "task", "source", "runs", "tokens", "per run", "turns/run", "peak ctx"))
    for k in sorted(agg):
        runs, tok, turns, peak = agg[k]
        print("%-11s %-20s %-11s %5d %14s %12s %10.1f %10s" %
              (k[0], k[1], k[2], runs, "{:,}".format(tok), "{:,}".format(tok // max(runs, 1)),
               turns / max(runs, 1), "{:,}".format(peak)))

    days = sorted({k[0] for k in agg})
    if not days:
        print("\nno runs found in the window")
        return
    last = days[-1]

    # Per task for the last day, both sources added together.
    by_task = collections.defaultdict(lambda: [0, 0, set()])   # runs, tokens, sources
    for (day, task, src), (runs, tok, _, _) in agg.items():
        if day == last:
            by_task[task][0] += runs
            by_task[task][1] += tok
            by_task[task][2].add(src)

    print("\nvs the pre-change baseline (mean weekday, 2026-09-08..11), for %s:" % last)
    tot_now = tot_base = 0
    for task, base in sorted(BASELINE.items()):
        runs, now, srcs = by_task.get(task, [0, 0, set()])
        if not runs:
            print("  %-20s no runs" % task)
            continue
        tot_now += now
        tot_base += base
        print("  %-20s %14s vs %14s   %+.0f%%   (%d runs vs %d; %s)" %
              (task, "{:,}".format(now), "{:,}".format(base),
               100.0 * (now - base) / base, runs, BASELINE_RUNS, "+".join(sorted(srcs))))
    if tot_base:
        print("  %-20s %14s vs %14s   %+.0f%%" %
              ("TOTAL", "{:,}".format(tot_now), "{:,}".format(tot_base),
               100.0 * (tot_now - tot_base) / tot_base))
        print("\n  Note: compare like with like - a day with fewer runs (holiday, Mac asleep,")
        print("  a fund disabled) is not a saving. Check the runs column before reading the %.")
        print("  On a cutover day a fund can run under BOTH sources; more than %d runs in a" % BASELINE_RUNS)
        print("  day means the Cowork and Claude Code tasks overlapped - both were enabled.")


if __name__ == "__main__":
    main()

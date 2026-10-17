#!/usr/bin/env python3
"""2026-10-16: point ACCESS_CHANNEL at the Claude Code tool name (Ian: do them all).
DRY RUN unless --apply; --restore undoes.

Since 2026-10-15 the five fund prompts run as local Claude Code scheduled tasks, where the Mac
shell tool is mcp__Control_your_Mac__osascript. The prompts still named the Cowork-era
mcp__remote-devices__Control_your_Mac__osascript and each wrapper translated it. The Cowork
tasks are being retired (retire_cowork_fund_tasks.py), so the prompt now names the real tool
and the wrapper note shrinks to the Bash fallback.
"""
import glob, os, shutil, sys, datetime

H = os.path.expanduser("~")
SCHED = glob.glob(H + "/Documents/Documents*-*Mac/Claude/Scheduled")[0]
ARCHIVE = H + "/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive"
PAR = H + "/dev/stock-agent/ops/verify_prompt_parity.py"
STAMP = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
TAG = "accesschannel"
PROMPTS = sorted(glob.glob(os.path.join(SCHED, "ai-trading*", "SKILL.md")))
WRAPPERS = sorted(glob.glob(H + "/.claude/scheduled-tasks/ai-trading*/SKILL.md"))

P_OLD = '- ACCESS_CHANNEL: mcp__remote-devices__Control_your_Mac__osascript, via: do shell script "curl -s ..."'
P_NEW = ('- ACCESS_CHANNEL: mcp__Control_your_Mac__osascript, via: do shell script "curl -s ..."   '
         '(the Mac shell tool as the local Claude Code scheduled-task session names it; under Cowork, until Oct 15 2026, '
         'the same tool was mcp__remote-devices__Control_your_Mac__osascript. If it is unavailable, run the same command '
         'with the Bash tool, same order.)')
W_OLD1 = "It is the same prompt the Cowork task {TASK} runs; keep it as the single source of truth and never edit it."
W_NEW1 = "It is the single source of truth for this fund (the Cowork task of the same name was retired Oct 16 2026); never edit it."
W_OLD2 = ('- The prompt names ACCESS_CHANNEL as mcp__remote-devices__Control_your_Mac__osascript. In this local session the same tool is called '
          'mcp__Control_your_Mac__osascript: use it exactly as the prompt describes (do shell script CMD). Only if that tool is unavailable, '
          'run CMD directly with the Bash tool instead, same command and same order.')
W_NEW2 = ('- ACCESS_CHANNEL is mcp__Control_your_Mac__osascript, exactly as the prompt names it (do shell script CMD). Only if that tool is '
          'unavailable, run CMD directly with the Bash tool instead, same command and same order.')
PAR_OLD = '    ("  ...MOVE carries the count",   lambda t, k: "MOVE to a LOWER band carries the paused count" in t, None),\n'
PAR_NEW = PAR_OLD + '''    # 2026-10-16: the prompts name the Claude Code tool directly; the Cowork-era name is gone.
    ("ACCESS_CHANNEL = local tool",    lambda t, k: "- ACCESS_CHANNEL: mcp__Control_your_Mac__osascript" in t, None),
    ("  ...no Cowork-era tool name",   lambda t, k: t.count("mcp__remote-devices__") == 1, None),   # only the historical note on the knob line
'''


def key_of(p):
    return (os.path.basename(os.path.dirname(p)) + "." if p.endswith("SKILL.md") else "") + os.path.basename(p)


def edits():
    e = [(PAR, PAR_OLD, PAR_NEW, 1)]
    for p in PROMPTS:
        e.append((p, P_OLD, P_NEW, 1))
    for w in WRAPPERS:
        task = os.path.basename(os.path.dirname(w))
        e += [(w, W_OLD1.replace("{TASK}", task), W_NEW1, 1), (w, W_OLD2, W_NEW2, 1)]
    return e


def main():
    if "--restore" in sys.argv:
        for p in {x[0] for x in edits()}:
            pref = ("wrapper." if "/.claude/" in p else "") + key_of(p) + "." + TAG + ".bak."
            baks = sorted(f for f in os.listdir(ARCHIVE) if f.startswith(pref))
            if baks:
                shutil.copy2(os.path.join(ARCHIVE, baks[-1]), p); print("restored", p)
        return
    dry = "--apply" not in sys.argv
    texts, problems = {}, []
    for p, old, new, n in edits():
        t = texts.get(p) or open(p, encoding="utf-8").read()
        c = t.count(old)
        if c != n:
            problems.append("%s: %d found, expected %d: %r" % (key_of(p), c, n, old[:70]))
        else:
            texts[p] = t.replace(old, new)
    if problems:
        print("ABORT - nothing written:"); [print("  " + x) for x in problems]; sys.exit(1)
    if dry:
        print("DRY RUN OK - %d files, all anchors found; re-run with --apply" % len(texts)); return
    for p, t in texts.items():
        pref = ("wrapper." if "/.claude/" in p else "")
        shutil.copy2(p, os.path.join(ARCHIVE, "%s%s.%s.bak.%s" % (pref, key_of(p), TAG, STAMP)))
        open(p, "w", encoding="utf-8").write(t)
        print("patched", p)


if __name__ == "__main__":
    main()

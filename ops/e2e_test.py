#!/usr/bin/env python3
"""End-to-end test of a full scheduled round, for every fund, with no side effects.

The regression suite checks the pieces. This walks the CHAIN a real round walks -
gate, context, memory, reach, commodities, notification, condense, journal - and
fails if any link is broken, in the order a round would hit it.

SAFETY. This test never places a trade, never posts a journal entry, and never
sends a notification. The memory-file write test runs against a COPY in a scratch
directory, not the live file. notify.py runs with NOTIFY_MODE=dry. condense runs
without --apply. Everything else is a read.

Usage: python3 ops/e2e_test.py [--fund bold] [--verbose]
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time

OPS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, OPS)
import memfile

FUNDS = ["ai", "bold", "cruise", "rocket", "steady"]
PROFILE = {"ai": ("20", "15"), "bold": ("25", "20"), "cruise": ("15", "12"),
           "rocket": ("35", "25"), "steady": ("12", "10")}

PASS = FAIL = 0
FAILURES = []
VERBOSE = False


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  PASS %-62s %s" % (name, detail))
    else:
        FAIL += 1
        FAILURES.append((name, detail))
        print("  FAIL %-62s %s" % (name, detail))


def run(args, env=None, timeout=90):
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        p = subprocess.run([sys.executable] + args, cwd=OPS, capture_output=True,
                           text=True, timeout=timeout, env=e)
        out = (p.stdout or "") + (p.stderr or "")
        if VERBOSE:
            print("    $ %s\n%s" % (" ".join(args), out[:900]))
        return p.returncode, out
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT after %ds" % timeout


# ---------------------------------------------------------------- 1. the gate
def stage_gate(k):
    conc, dd = PROFILE[k]
    rc, out = run(["round_context.py", k, "--conc", conc, "--dd", dd,
                   "--as-of", "2026-09-19 11:00 Sat"])
    check("%-7s gate: weekend closes the round" % k,
          rc == 0 and "MARKET CLOSED (weekend)" in out)

    rc, out = run(["round_context.py", k, "--conc", conc, "--dd", dd,
                   "--as-of", "2026-11-26 11:00 Thu"])
    check("%-7s gate: NYSE holiday closes the round" % k,
          rc == 0 and "MARKET CLOSED (NYSE holiday)" in out)

    rc, out = run(["round_context.py", k, "--conc", conc, "--dd", dd,
                   "--as-of", "2026-07-03 14:00 Fri"])
    check("%-7s gate: July 3 half day is post-close, not a trading round" % k,
          rc == 0 and "POST-CLOSE WRAP" in out)

    rc, out = run(["round_context.py", k, "--conc", conc, "--dd", dd,
                   "--as-of", "2026-07-03 11:00 Fri"])
    check("%-7s gate: July 3 morning still trades, with the early close flagged" % k,
          rc == 0 and "EARLY CLOSE" in out and "MARKET CLOSED" not in out)


# ------------------------------------------------------- 2. the round context
def stage_context(k):
    conc, dd = PROFILE[k]
    rc, out = run(["round_context.py", k, "--conc", conc, "--dd", dd,
                   "--journal", "10", "--tldr", "3",
                   "--as-of", "2026-09-21 11:00 Mon", "--ignore-gate"])
    ok = rc == 0 and "ROUND CONTEXT FAILED" not in out
    check("%-7s context: one call returns a round digest" % k, ok,
          "%d bytes" % len(out))
    if not ok:
        return None
    for label, token in (("portfolio mark", "FUND "),
                         ("positions block", "POSITIONS ("),
                         ("rule flags line", "RULE FLAGS:"),
                         ("resolved memory path", "MEMORY FILE (already resolved")):
        check("%-7s context: carries the %s" % (k, label), token in out)
    check("%-7s context: no unresolved memory-file search" % k,
          "could not resolve" not in out)
    return out


# --------------------------------------------------------- 3. the memory file
def stage_memory(k, scratch):
    try:
        live, warns = memfile.resolve(k, verbose=False)
    except Exception as e:
        check("%-7s memory: resolves to one live file" % k, False, str(e)[:60])
        return
    check("%-7s memory: resolves to one live file" % k, not warns,
          os.path.basename(live))
    check("%-7s memory: lives in the project folder" % k,
          os.path.dirname(live) == memfile.CANONICAL_DIR)

    rc, out = run(["memwrite.py", "check", k])
    check("%-7s memory: check reports a well-formed lessons block" % k,
          rc == 0 and "block is last in file" in out,
          out.split("lessons:")[-1].strip()[:40] if "lessons:" in out else "")

    # write test against a COPY - the live file is never touched
    copy = os.path.join(scratch, os.path.basename(live))
    shutil.copy2(live, copy)
    before = open(copy, encoding="utf-8").read()
    add = os.path.join(scratch, "add-%s.md" % k)
    open(add, "w").write("## Retro - e2e scratch entry\n- written to a copy, never the live file\n")

    # exercise memwrite's own logic directly on the copy
    sys.path.insert(0, OPS)
    import memwrite
    parts = memwrite.split_block(before)
    check("%-7s memory: delimiter parse finds exactly one block" % k, parts is not None)
    if parts:
        pre, body, post = parts
        rebuilt = (pre.rstrip("\n") + "\n\n" +
                   open(add).read().strip("\n") + "\n\n" +
                   memwrite.START + "\n" + body + "\n" + memwrite.END + "\n" +
                   (post.lstrip("\n") if post.strip() else ""))
        open(copy, "w").write(rebuilt)
        after = open(copy, encoding="utf-8").read()
        re_parts = memwrite.split_block(after)
        check("%-7s memory: append keeps the block intact" % k,
              re_parts is not None and re_parts[1] == body)
        check("%-7s memory: append leaves the block last in the file" % k,
              re_parts is not None and not re_parts[2].strip())
        check("%-7s memory: nothing was lost from the original" % k,
              all(l in after for l in before.split("\n") if l.strip()))

    live_now = open(live, encoding="utf-8").read()
    check("%-7s memory: the LIVE file was not modified by this test" % k,
          live_now == before)


# ------------------------------------------------------------- 4. reach/tools
def stage_reach(k):
    rc, out = run(["history.py", k, "--find", "ceiling", "--max", "2"])
    check("%-7s reach: history.py answers a free-text lookup" % k,
          rc == 0 and "Traceback" not in out, "%d bytes" % len(out))

    rc, out = run(["history.py", k, "--ticker", "ZZZZ"])
    check("%-7s reach: history.py handles a no-match ticker cleanly" % k,
          rc == 0 and "Traceback" not in out)


def stage_shared():
    print("\n=== SHARED SERVICES ===")
    rc, out = run(["commodity.py", "--codes", "BRENT_CRUDE_USD,NATURAL_GAS_USD"])
    ok = rc == 0 and "BRENT_CRUDE_USD" in out and "not carried" not in out
    check("commodities: keyless feed returns the energy basket", ok,
          "cached" if "cache" in out else "live")
    check("commodities: no OilPriceAPI connector call is implied",
          "opa_" not in out)

    # notify in dry mode - builds and validates, sends nothing
    payload = os.path.join(tempfile.gettempdir(), "e2e-notify-payload.json")
    json.dump({"subject": "e2e dry-run (not sent)",
               "body_en": "end-to-end test payload",
               "body_ja": "テスト",
               "body_zh": "測試"}, open(payload, "w"))
    rc, out = run(["notify.py", "steady", payload], env={"NOTIFY_MODE": "dry"})
    check("notify: dry mode runs all channels without sending",
          rc == 0 and "NOTIFY DRY RUN" in out, out.strip().split("\n")[-1][:60])
    check("notify: dry mode names all three channels",
          all(t in out for t in ("email-en", "email-ja", "webhook-zh")))
    check("notify: dry mode KEEPS the payload (a real send deletes it)",
          os.path.exists(payload))
    if os.path.exists(payload):
        os.remove(payload)

    rc, out = run(["notify.py", "steady", "/nonexistent/payload.json"],
                  env={"NOTIFY_MODE": "dry"})
    check("notify: a missing payload fails cleanly, not with a traceback",
          "Traceback" not in out)

    # notify.py --selftest is deliberately NOT run here. It probes the live LINE
    # endpoint and, on a transport fault, sends a real alert email. With the LINE
    # free quota exhausted that probe is expected to fault, so running it as part
    # of a routine test would mail Ian on every run. Use --with-selftest when the
    # transport itself is what you are testing.
    if "--with-selftest" in sys.argv:
        rc, out = run(["notify.py", "--selftest"])
        check("notify: selftest confirms auth + transport", rc == 0,
              out.strip().split("\n")[-1][:70])


def stage_condense(k):
    live, _ = memfile.resolve(k, verbose=False)
    before = open(live, "rb").read()
    rc, out = run(["condense_memory.py", k, "--days", "3", "--per-ticker", "1"])
    if k == "ai":
        check("%-7s condense: refuses the shared platform file by name" % k,
              "refus" in out.lower() or "never" in out.lower() or rc != 0,
              out.strip().split("\n")[-1][:60])
    else:
        check("%-7s condense: dry run reports a plan" % k,
              rc == 0 and "dry run" in out)
    check("%-7s condense: dry run left the file byte-identical" % k,
          open(live, "rb").read() == before)


def stage_journal(k):
    import round_context as RC
    portfolio, account, token = RC.FUNDS[k]
    try:
        ents = RC.get("/api/journal?account=%s&limit=5" % account.replace(" ", "%20"), token)
        check("%-7s journal: readable through the fund's own token" % k,
              isinstance(ents, list), "%d entries" % len(ents))
    except Exception as e:
        check("%-7s journal: readable through the fund's own token" % k, False, str(e)[:60])


def main():
    global VERBOSE
    ap = argparse.ArgumentParser()
    ap.add_argument("--fund", choices=FUNDS)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    VERBOSE = a.verbose
    funds = [a.fund] if a.fund else FUNDS

    print("E2E ROUND TEST  %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    print("no trades, no journal posts, no notifications - memory writes go to a scratch copy")

    scratch = tempfile.mkdtemp(prefix="e2e-mem-")
    try:
        for k in funds:
            print("\n=== %s ===" % k.upper())
            stage_gate(k)
            stage_context(k)
            stage_memory(k, scratch)
            stage_reach(k)
            stage_condense(k)
            stage_journal(k)
        stage_shared()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        check("cleanup: scratch directory removed", not os.path.exists(scratch))

    print("\n" + "=" * 72)
    print("PASS %d   FAIL %d" % (PASS, FAIL))
    for n, d in FAILURES:
        print("  - %s  %s" % (n, d))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

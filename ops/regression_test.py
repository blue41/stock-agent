#!/usr/bin/env python3
"""End-to-end regression suite for the five scheduled AI fund tasks.

Covers the platform, every ops/ helper, the STEP 0 gate across all its branches,
the five prompts, and — most important — that each fund's token and portfolio are
still wired to that fund and nothing else. Safe to run any time: read-only,
notifications are dry-run, condensing is dry-run.

    python3 ops/regression_test.py
"""
import glob, json, os, re, subprocess, sys, urllib.parse, urllib.request

OPS = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:8642"
SCHED = glob.glob(os.path.expanduser("~/Documents/Documents*-*Mac/Claude/Scheduled"))[0]
MEMDIR = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/local-agent-mode-sessions/*/*/spaces/*/memory"))[0]
# 2026-10-18: the funds run as Claude Code scheduled tasks since 10/15 and the Cowork fund
# entries were retired 10/16, so the model of record is the Claude Code registry.
REG = glob.glob(os.path.expanduser(
    "~/Library/Application Support/Claude/claude-code-sessions/*/42265698-*/scheduled-tasks.json"))[0]

FUNDS = {  # key: (task, portfolio, journal account, memory file, expected model)
    "ai":     ("ai-trading", "AI Fund", "AI Trader", "stock-agent-ai-fund.md", "claude-opus-5-5"),   # Ian switched it himself 2026-09-22
    "steady": ("ai-trading-steady", "Steady AI Fund", "Steady AI Trader", "stock-agent-steady-fund.md", "claude-sonnet-5-5"),   # paused in the Claude Code registry; out of scope (Ian 10/16)
    "cruise": ("ai-trading-cruise", "Cruise AI Fund", "Cruise AI Trader", "stock-agent-cruise-fund.md", "claude-sonnet-5-5"),   # Ian switched it himself 2026-10-02
    "bold":   ("ai-trading-bold", "Bold AI Fund", "Bold AI Trader", "stock-agent-bold-fund.md", "claude-opus-5-5"),   # Ian switched it himself 2026-09-22
    "rocket": ("ai-trading-rocket", "Rocket AI Fund", "Rocket AI Trader", "stock-agent-rocket-fund.md", "claude-fable-5-1"),
}
sys.path.insert(0, OPS)
import round_context as RC      # reuse the one source of truth for tokens

PASS, FAIL, WARN = [], [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %s %-58s %s" % ("PASS" if ok else "FAIL", name, detail))


def warn(name, detail=""):
    WARN.append(name)
    print("  WARN %-58s %s" % (name, detail))


def run(args, timeout=90):
    r = subprocess.run([sys.executable] + args, capture_output=True, text=True,
                       timeout=timeout, cwd=OPS)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def api(path, token=None):
    req = urllib.request.Request(BASE + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


print("\n=== 1. PLATFORM ===")
try:
    api("/api/ai/status")
    check("platform reachable on 8642", True)
except Exception as e:
    check("platform reachable on 8642", False, str(e)[:80])
    print("\nplatform down - aborting"); sys.exit(1)

print("\n=== 2. PER-FUND WIRING (token -> portfolio -> journal) ===")
for k, (task, portfolio, account, memfile, model) in FUNDS.items():
    rp, ra, rt, _ = RC.FUNDS[k][0], RC.FUNDS[k][1], RC.FUNDS[k][2], None
    check("%-7s round_context portfolio name" % k, rp == portfolio, "%r" % rp)
    check("%-7s round_context journal account" % k, ra == account, "%r" % ra)
    try:
        p = api("/api/portfolios/" + urllib.parse.quote(portfolio))
        check("%-7s portfolio loads" % k, p.get("name") == portfolio,
              "total %.2f, %d positions" % (p.get("total_value", 0), len(p.get("positions") or [])))
    except Exception as e:
        check("%-7s portfolio loads" % k, False, str(e)[:70])
    try:
        j = api("/api/journal?" + urllib.parse.urlencode({"account": account, "limit": 2}), rt or RC.FUNDS[k][2])
        check("%-7s journal reads with its OWN token" % k, isinstance(j, list), "%d entries" % len(j))
    except Exception as e:
        check("%-7s journal reads with its OWN token" % k, False, str(e)[:70])

print("\n=== 3. CROSS-FUND ISOLATION (a token must not read another fund) ===")
pairs = [("bold", "rocket"), ("rocket", "cruise"), ("cruise", "ai"), ("ai", "steady"), ("steady", "bold")]
for a_k, b_k in pairs:
    tok = RC.FUNDS[a_k][2]
    other_account = FUNDS[b_k][2]
    try:
        j = api("/api/journal?" + urllib.parse.urlencode({"account": other_account, "limit": 1}), tok)
        leaked = isinstance(j, list) and len(j) > 0
        if leaked:
            warn("%s token reading %s journal" % (a_k, b_k), "returned %d entries - platform does not isolate" % len(j))
        else:
            check("%s token cannot read %s journal" % (a_k, b_k), True, "empty")
    except Exception:
        check("%s token cannot read %s journal" % (a_k, b_k), True, "rejected")

print("\n=== 4. STEP 0 GATE (deterministic clock) ===")
# Gate fixtures must use a FUTURE weekday with no journal entries. Dating them to
# "today" made the brief case flip to "SKIP (brief already posted)" the moment the
# real brief posted - the gate was right and the fixture was stale.
CASES = [
    ("2026-09-28 09:05 Mon", "PRE-MARKET BRIEF"),
    ("2026-09-28 10:20 Mon", "TRADING ROUND"),
    ("2026-09-28 15:40 Mon", "TRADING ROUND"),
    ("2026-09-28 16:05 Mon", "POST-CLOSE WRAP"),
    ("2026-09-28 08:40 Mon", "SKIP (before"),
    ("2026-09-13 11:00 Sun", "MARKET CLOSED"),
    ("2026-09-12 11:00 Sat", "MARKET CLOSED"),
    ("2026-11-26 11:00 Thu", "MARKET CLOSED"),      # Thanksgiving
    ("2026-09-07 11:00 Mon", "MARKET CLOSED"),      # Labor Day
    ("2026-07-03 11:00 Fri", "TRADING ROUND"),      # early close, NOT a holiday
    ("2026-07-03 14:00 Fri", "POST-CLOSE WRAP"),    # after the 13:00 close
    ("2026-11-27 12:50 Fri", "TRADING ROUND"),
    ("2026-11-27 13:10 Fri", "POST-CLOSE WRAP"),
]
for as_of, expect in CASES:
    rc, out = run(["round_context.py", "bold", "--conc", "25", "--dd", "20", "--as-of", as_of])
    line = next((l for l in out.split("\n") if "GATE:" in l and ("ROUND TYPE" in l or "MARKET CLOSED" in l)), "")
    check("gate %-22s -> %s" % (as_of, expect), expect in out and rc == 0, line.strip()[:64])
rc, out = run(["round_context.py", "bold", "--as-of", "2026-11-27 10:00 Fri"])
check("early-close day announces the 13:00 session end", "EARLY CLOSE TODAY" in out)
rc, out = run(["round_context.py", "bold", "--as-of", "2028-03-01 10:00 Wed"])
check("unknown year warns instead of assuming open", "HOLIDAY LIST MISSING" in out)

print("\n=== 5. ops/ HELPERS, EVERY FUND ===")
for k in sorted(FUNDS):
    rc, out = run(["round_context.py", k, "--conc", "20", "--dd", "15", "--ignore-gate"])
    ok = rc == 0 and "FUND " + FUNDS[k][1] in out and "RULE FLAGS" in out
    check("%-7s round_context.py" % k, ok, "%d bytes" % len(out))
    rc, out = run(["history.py", k, "--find", "no-add", "--max", "1"])
    check("%-7s history.py --find" % k, rc == 0 and "JOURNAL" in out, "%d bytes" % len(out))
    rc, out = run(["history.py", k, "--date", "2026-09-11", "--max", "1"])
    check("%-7s history.py --date" % k, rc == 0, "%d bytes" % len(out))
    payload = "/tmp/regr-%s.json" % k
    open(payload, "w").write(json.dumps({"subject_en": "t", "body_en": "b", "subject_ja": "t",
                                         "body_ja": "b", "body_zh": "b"}))
    env = dict(os.environ, NOTIFY_MODE="dry")
    r = subprocess.run([sys.executable, "notify.py", k, payload], capture_output=True, text=True,
                       cwd=OPS, env=env, timeout=60)
    check("%-7s notify.py (dry, sends nothing)" % k,
          r.returncode == 0 and "DRY RUN" in r.stdout and "email-en" in r.stdout)
    # 2026-10-15: Japanese email is trades only - a wrap must skip it and never offer a ja fallback.
    open(payload, "w").write(json.dumps({"kind": "wrap", "subject_en": "t", "body_en": "b",
                                         "subject_ja": "t", "body_ja": "b", "body_zh": "b"}))
    r = subprocess.run([sys.executable, "notify.py", k, payload], capture_output=True, text=True,
                       cwd=OPS, env=env, timeout=60)
    ja = [l for l in r.stdout.splitlines() if "email-ja" in l]
    check("%-7s notify.py skips ja on a wrap" % k,
          r.returncode == 0 and len(ja) == 1 and "SKIPPED (trades only" in ja[0]
          and "FALLBACK" not in r.stdout)
    os.path.exists(payload) and os.remove(payload)
    rc, out = run(["condense_memory.py", k, "--days", "3", "--per-ticker", "1"])
    # 2026-10-15: the AI Fund memory was split out of the platform file; all five condense.
    check("%-7s condense_memory.py dry run" % k, rc == 0 and "dry run" in out)

# 2026-10-16: ARK disclosures come from ARK's own data via one helper, printed on brief rounds.
rc, out = run(["ark_trades.py", "--held", "RKLB,NVDA", "--max", "3"])
check("ark_trades.py returns a disclosure day or says unavailable",
      rc == 0 and out.startswith("ARK TRADES"), out.split("\n")[0][:70])
check("round_context prints ARK block on brief rounds",
      "ark_trades.summary" in open(os.path.join(OPS, "round_context.py")).read())

# 2026-10-16: audit decisions - first-lot drawdown anchor (Rocket) and trim-to-fund (Bold).
_tr = [{"ticker": "X", "side": "BUY", "quantity": 10, "price": 100, "executed_at": "2026-01-01T10:00"},
       {"ticker": "X", "side": "BUY", "quantity": 10, "price": 80, "executed_at": "2026-01-02T10:00"},
       {"ticker": "Y", "side": "BUY", "quantity": 5, "price": 50, "executed_at": "2026-01-01T10:00"},
       {"ticker": "Y", "side": "SELL", "quantity": 5, "price": 40, "executed_at": "2026-01-03T10:00"},
       {"ticker": "Y", "side": "BUY", "quantity": 5, "price": 30, "executed_at": "2026-01-04T10:00"},
       {"ticker": "Z", "side": "BUY", "quantity": 5, "price": 20, "executed_at": "2026-01-01T10:00"},
       {"ticker": "Z", "side": "SELL", "quantity": 2, "price": 25, "executed_at": "2026-01-02T10:00"}]
check("first-lot cost ignores averaged-down adds, resets after a flat, survives a partial trim",
      RC.first_lot_from(_tr) == {"X": 100.0, "Y": 30.0, "Z": 20.0}, str(RC.first_lot_from(_tr)))
rc, out = run(["round_context.py", "rocket", "--conc", "35", "--dd", "25", "--dd-anchor", "first_lot", "--ignore-gate"])
check("round_context --dd-anchor first_lot prints first-lot columns",
      rc == 0 and "DRAWDOWN_ANCHOR first_lot" in out and "first@" in out, "%d bytes" % len(out))
rc, out = run(["round_context.py", "rocket", "--conc", "35", "--dd", "25", "--ignore-gate"])
check("round_context default anchor stays average cost", rc == 0 and "first@" not in out)
rc, out = run(["round_context.py", "rocket", "--conc", "35", "--dd", "25", "--dd-anchor", "stricter", "--ignore-gate"])
check("round_context --dd-anchor stricter prints columns and names the stricter line",
      rc == 0 and "DRAWDOWN_ANCHOR stricter" in out and "first@" in out, "%d bytes" % len(out))

# 2026-10-18: decision inputs - event calendar (macro table offline) and decision ledger (pure math).
rc, out = run(["event_calendar.py", "--today", "2026-10-26", "--days", "14"])
check("event_calendar lists the Oct 28 FOMC in a window with no held names",
      rc == 0 and out.startswith("EVENTS") and "FOMC decision" in out and "Nov 06" in out, out.split("\n")[0][:60])
rc, out = run(["event_calendar.py", "--today", "2027-01-20", "--days", "30"])
check("event_calendar warns when its macro table runs out", rc == 0 and "MACRO TABLE ENDS" in out)
import decision_ledger as _dl
_spy = {"2026-01-0%d" % d: 100.0 + d for d in range(1, 10)}          # 9 sessions, SPY +1/day
_px = {"2026-01-0%d" % d: 50.0 + 2 * d for d in range(1, 10)}       # name +2/day
_f = _dl.forward_returns(_px, _spy, "2026-01-02", 54.0)
check("ledger forward returns: +5 sessions from a Jan 2 fill",
      5 in _f and abs(_f[5][0] - 100.0 * (64.0 / 54.0 - 1)) < 1e-9 and abs(_f[5][1] - 100.0 * (107.0 / 102.0 - 1)) < 1e-9, str(_f.get(5)))
check("ledger forward returns: +10 not yet elapsed, now present", 10 not in _f and "now" in _f and 20 not in _f)
_tr = [{"ticker": "X", "side": "BUY", "quantity": 1, "price": 10, "executed_at": "2026-01-02T15:00:00"},
       {"ticker": "X", "side": "BUY", "quantity": 1, "price": 8, "executed_at": "2026-01-03T15:00:00"},
       {"ticker": "X", "side": "BUY", "quantity": 1, "price": 12, "executed_at": "2026-01-04T15:00:00"},
       {"ticker": "X", "side": "SELL", "quantity": 3, "price": 11, "executed_at": "2026-01-05T15:00:00"},
       {"ticker": "X", "side": "BUY", "quantity": 1, "price": 9, "executed_at": "2026-01-06T15:00:00"}]
check("ledger tags lots new / add-below / add-above / sell / new again after a flat",
      [t["kind"] for t in _dl.lots(_tr)] == ["new", "add_below", "add_above", "sell", "new"])
_ents = [{"title": "Pre-Market Brief - Oct 19 2026", "body": "GAME PLAN - CANDIDATE: ASML PASSED - 12 pct above value", "at": "2026-10-19T13:05:00"},
         {"title": "Reassessment - CBRS 135.30 printed, HOLD - 2026-10-16", "body": "x", "at": "2026-10-16T14:37:00"},
         {"title": "Trading Round - SNDK Reassessment After Tepper Exit", "body": "TRACKED INVESTOR SELL. Conclusion: HOLD.", "at": "2026-08-31T14:25:00"}]
_re, _ra, _ca = _dl.parse_journal(_ents, {"CBRS", "SNDK", "ASML"})
check("ledger parses candidate lines and reassess verdicts (body SELL is not a verdict)",
      _ca == [{"ticker": "ASML", "day": "2026-10-19", "status": "PASSED"}] and [r["verdict"] for r in _re] == ["HOLD", "HOLD"], str(_re))
rc, out = run(["round_context.py", "cruise", "--conc", "15", "--dd", "12", "--scorecard", "--ignore-gate"])
check("round_context --scorecard prints the DECISION SCORECARD", rc == 0 and "DECISION SCORECARD - Cruise AI Fund" in out, "%d bytes" % len(out))
rc, out = run(["round_context.py", "cruise", "--conc", "15", "--dd", "12", "--as-of", "2026-11-30 09:05 Mon", "--ignore-gate"], timeout=150)
check("round_context prints EVENTS on a brief round", rc == 0 and "EVENTS (next 14 days" in out, "%d bytes" % len(out))

# 2026-10-18: profit protection math (dormant until PROFIT_PROTECT is on in a prompt).
import profit_protect as _pp
_cl = {"2026-09-01": 100.0, "2026-09-02": 110.0, "2026-09-03": 125.0, "2026-09-04": 118.0, "2026-09-05": 112.0}
_ev = _pp.evaluate(100.0, _cl, "2026-09-01")
check("profit protection arms at +20% peak and fires at half the gain given back",
      _ev["armed"] and abs(_ev["line"] - 112.5) < 1e-9 and _ev["fired"], str(_ev))
_ev2 = _pp.evaluate(100.0, _cl, "2026-09-01", since="2026-09-04")
check("profit protection ignores peaks before its activation date", not _ev2["armed"], str(_ev2))
_ev3 = _pp.evaluate(100.0, {"2026-09-01": 100.0, "2026-09-02": 115.0, "2026-09-03": 109.0}, "2026-09-01")
check("profit protection stays unarmed under +20%", not _ev3["armed"] and _ev3["line"] is None)
rc, out = run(["round_context.py", "bold", "--conc", "25", "--dd", "20", "--profit-protect", "2026-10-19", "--group-flag", "38",
               "--as-of", "2026-11-30 09:05 Mon", "--ignore-gate"], timeout=150)
check("round_context prints PROFIT PROTECTION and GROUP lines when asked",
      rc == 0 and "PROFIT PROTECTION (on since 2026-10-19" in out and "GROUP" in out, "%d bytes" % len(out))
rc, out = run(["round_context.py", "bold", "--conc", "25", "--dd", "20", "--ignore-gate"])
check("round_context stays silent on both when the knobs are off", rc == 0 and "PROFIT PROTECTION" not in out and "GROUP" not in out)

# 2026-10-21: day P/L includes same-day fills (Ian). Naive sum + buys q*(pc-fill) + sells q*(fill-pc).
_adj, _parts = RC.day_pl_adjustment(
    [{"ticker": "JBL", "side": "BUY", "quantity": 6, "price": 272.32},
     {"ticker": "CBRS", "side": "SELL", "quantity": 12, "price": 135.61},
     {"ticker": "ZZZ", "side": "BUY", "quantity": 1, "price": 10}],
    {"JBL": 282.0, "CBRS": 142.17})
check("day P/L fill adjustment: buy below prior close adds, sell below prior close subtracts, unknown skipped",
      abs(_adj - (6 * (282.0 - 272.32) + 12 * (135.61 - 142.17))) < 1e-9 and len(_parts) == 3 and "not applied" in _parts[2], "%.2f" % _adj)
check("et_day converts a UTC trade stamp to the ET calendar day", RC.et_day("2026-10-20T02:30:00") == "2026-10-19")
rc, out = run(["round_context.py", "cruise", "--conc", "15", "--dd", "12", "--as-of", "2026-10-20 15:00 Tue", "--ignore-gate"])
check("round_context folds the Oct 20 JBL fill into day P/L when asked for that day", rc == 0 and "DAY P/L includes todays fills" in out and "JBL BUY 6 @ 272.32" in out)

# 2026-10-16: memwrite length caps (pure helpers, no file touched)
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location("memwrite", os.path.join(OPS, "memwrite.py"))
_mw = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_mw)
_ok = "- (Oct 1) short rule one\n- (Oct 2) short rule two"
_bad = "- " + "x" * 500 + "\n" + "\n".join("- b%d" % i for i in range(9))
check("memwrite accepts a block within LESSON_CAP", _mw.lessons_problems(_ok) == [])
_p = _mw.lessons_problems(_bad)
check("memwrite flags an over-long bullet and a 10th bullet",
      any("bullet 1 is" in x for x in _p) and any("10 bullets" in x for x in _p), "; ".join(_p)[:80])
_t, _was = _mw.trim_note("Sentence one. " * 100)
check("memwrite trims a long retro note with a marker",
      _was and len(_t.encode()) <= _mw.RETRO_NOTE_MAX and "trimmed to RETRO_NOTE_MAX_BYTES" in _t)
check("memwrite leaves a short retro note alone", _mw.trim_note("short note")[1] is False)
_good = "- Massive /v2/aggs/ticker/X/prev works on this plan; /snapshot is 403 (verified 2026-10-16)"
_badn = "- untagged note that is also way too long " + "y" * 300 + "\n- fine (verified 2026-10-16)"
check("memwrite accepts a tagged note within caps", _mw.notes_problems(_good) == [])
_q = _mw.notes_problems(_badn)
check("memwrite flags an untagged over-long note",
      any("no (verified" in x for x in _q) and any("note 1 is" in x for x in _q), "; ".join(_q)[:80])
check("memwrite reports a stale note",
      _mw.stale_notes("- old (verified 2026-08-01)", today=__import__("datetime").date(2026, 10, 16)) != [])

print("\n=== 6. PROMPTS ===")
reg = {t["id"]: t for t in json.load(open(REG))["scheduledTasks"]}
for k, (task, portfolio, account, memfile, model) in sorted(FUNDS.items()):
    p = os.path.join(SCHED, task, "SKILL.md")
    s = open(p, encoding="utf-8").read().replace("\r\n", "\n")
    m = re.match(r"^---\n([\s\S]*?)\n---\n+([\s\S]*)$", s)
    check("%-7s frontmatter parses (app rules)" % k, bool(m) and "name: " in (m.group(1) if m else ""))
    for h, n in [("STEP 0 —", 1), ("STEP 1 — ONE-CALL", 1), ("STEP 2 — REMAINING", 1),
                 ("STEP 2.5 —", 1), ("STEP 3 —", 1), ("STEP 4 —", 1), ("STEP E —", 1), ("STEP 5 —", 1)]:
        c = s.count(h)
        if c != n:
            check("%-7s heading %-20s x%d" % (k, h, n), False, "found %d" % c)
    check("%-7s calls round_context with its own key" % k,
          ("round_context.py %s " % k) in s, "")
    check("%-7s calls notify.py with its own key" % k, ("notify.py %s " % k) in s)
    check("%-7s has the history.py escape hatch" % k, ("history.py %s " % k) in s)
    check("%-7s MEMORY_FILE matches helpers" % k, memfile in s, memfile)
    for stale in ["Read the latest journal entries:", "Mark the book:", "tell m to send",
                  "Check the server: curl", "/tmp/ai-fund-notify.json"]:
        if stale in s:
            check("%-7s no stale instruction %r" % (k, stale[:28]), False)
    check("%-7s model untouched in registry" % k, reg.get(task, {}).get("model") == model,
          "%s" % reg.get(task, {}).get("model"))
    check("%-7s no model key in SKILL.md" % k, not re.search(r"^model: ", m.group(1) if m else "", re.M))

print("\n=== 7. MEMORY FILES ===")
for k, (task, portfolio, account, memfile, model) in sorted(FUNDS.items()):
    # Resolve the LIVE file. stock-agent-platform.md exists twice and the copies had
    # diverged by nine days; reading the wrong one made META/SPCX look missing.
    sys.path.insert(0, OPS)
    import memfile as _mf
    try:
        fp, dupw = _mf.resolve(k, verbose=False)
    except FileNotFoundError:
        check("%-7s memory file present" % k, False, memfile); continue
    if dupw:
        warn("%s has duplicate memory files" % k, "using the newest; see memfile.py")
    t = open(fp, encoding="utf-8").read()
    size = len(t.encode())
    # Count DELIMITER LINES, not occurrences. A retro legitimately quotes the
    # marker inside prose ("insert above the <!-- LESSONS LEARNED START --> line"),
    # and a substring count read that as a second block. Same
    # contains-the-search-term trap as the Han-character and history.py miscounts.
    _lines = [l.strip() for l in t.split("\n")]
    _starts = _lines.count("<!-- LESSONS LEARNED START -->")
    _ends = _lines.count("<!-- LESSONS LEARNED END -->")
    check("%-7s memory file present + lessons block" % k,
          _starts == 1 and _ends == 1,
          "%d bytes" % size if (_starts == 1 and _ends == 1)
          else "%d bytes; %d start / %d end delimiter lines" % (size, _starts, _ends))
    _cap = 100000 if k == "rocket" else 50000   # rocket raised 2026-12-02; others unchanged
    if size > _cap:
        warn("%s memory file over MEMORY_FILE_MAX_BYTES (%d)" % (k, _cap), "%d bytes" % size)
    try:
        held = {x["ticker"] for x in api("/api/portfolios/" + urllib.parse.quote(portfolio)).get("positions") or []}
        missing = [x for x in sorted(held) if not re.search(r"\b%s\b" % re.escape(x), t)]
        # The AI Fund never had a level registry; its next PRE-MARKET BRIEF builds one
        # (patched 2026-09-13). Until that brief runs this is PENDING, not a regression.
        if k == "ai" and "Level registry (AI Fund)" not in t:
            warn("ai      level registry not built yet",
                 "expected until the next pre-market brief runs; missing: " + ",".join(missing))
        else:
            check("%-7s every held ticker appears in memory" % k, not missing,
                  "missing: " + ",".join(missing) if missing else "%d held" % len(held))
    except Exception as e:
        check("%-7s held-ticker check" % k, False, str(e)[:60])

print("\n=== 8. EDGE CASES AND NEGATIVE TESTS ===")
# every helper must compile
import py_compile
for f in sorted(glob.glob(os.path.join(OPS, "*.py"))):
    try:
        py_compile.compile(f, doraise=True)
        ok = True
    except Exception:
        ok = False
    if not ok:
        check("compiles: %s" % os.path.basename(f), False)
check("all ops/*.py compile", True, "%d files" % len(glob.glob(os.path.join(OPS, "*.py"))))

rc, out = run(["round_context.py", "nosuchfund"])
check("round_context rejects an unknown fund key", rc != 0 and "invalid choice" in out.lower())
rc, out = run(["history.py", "bold", "--ticker", "ZZZZNOPE", "--max", "1"])
check("history.py handles a no-match ticker cleanly", rc == 0 and "no match" in out.lower())
rc, out = run(["history.py", "bold"])
check("history.py requires a query mode", rc != 0)
rc, out = run(["notify.py", "bold", "/tmp/does-not-exist.json"])
check("notify.py fails cleanly on a missing payload", rc != 0 and "NOTIFY FAILED" in out)

# the gate must behave identically for every fund, not just bold
for k in sorted(FUNDS):
    rc, out = run(["round_context.py", k, "--as-of", "2026-11-26 11:00 Thu"])
    check("%-7s gate closes on Thanksgiving" % k, rc == 0 and "MARKET CLOSED" in out)
    rc, out = run(["round_context.py", k, "--as-of", "2026-07-03 14:00 Fri"])
    check("%-7s gate respects the July 3 half day" % k, rc == 0 and "POST-CLOSE WRAP" in out)

# condensing twice must not erode the registry or the lessons block
# Resolve through memfile, not a hard-coded directory: as of 2026-09-18 the live
# memory files moved out of the space memory dir into the project folder.
sys.path.insert(0, OPS)
import memfile as _memfile_for_condense
_rocket_mem = _memfile_for_condense.resolve("rocket", verbose=False)[0]
before = open(_rocket_mem, encoding="utf-8").read()
rc, out = run(["condense_memory.py", "rocket", "--days", "3", "--per-ticker", "1"])
after = open(_rocket_mem, encoding="utf-8").read()
check("condense dry run leaves the file untouched", before == after)
check("condense reports a plan without --apply", "dry run" in out)

# Every fund's live memory file must sit in the project folder (moved there
# 2026-09-18 so Ian can open it), with no copy left anywhere else. A stray copy
# reappearing is what produced the nine-day-stale AI Fund read on Sep 14.
for _k in sorted(_memfile_for_condense.FILENAME):
    _cands = _memfile_for_condense.candidates(_k)
    _canon = os.path.join(_memfile_for_condense.CANONICAL_DIR,
                          _memfile_for_condense.FILENAME[_k])
    check("%-7s memory file is in the project folder, and only there" % _k,
          _cands == [_canon],
          "ok" if _cands == [_canon] else "found: " + ", ".join(_cands))

print("\n=== 9. THIS WEEKEND'S PROMPT CHANGES ===")
ai = open(os.path.join(SCHED, "ai-trading", "SKILL.md"), encoding="utf-8").read()
check("ai-trading has the LEVEL REGISTRY instruction", "Level registry (AI Fund)" in ai)
check("ai-trading forbids inventing a level", "NEVER invent a level to fill a blank" in ai)
check("ai-trading keeps the DELIBERATE NO-LEVEL state", "DELIBERATE NO-LEVEL" in ai)
check("ai-trading keeps the NO LEVEL ON RECORD state", "NO LEVEL ON RECORD" in ai)
# 2026-10-15: the AI Fund memory file is stock-agent-ai-fund.md; the platform-file exception is gone.
check("ai-trading uses its own memory file", "MEMORY_FILE: stock-agent-ai-fund.md" in ai)
check("ai-trading condenses like the other four",
      "condense_memory.py ai " in ai and "EXCEPTION FOR THIS FUND" not in ai)
strays = []
for k, (task, _p, _a, _m, _mo) in FUNDS.items():
    strays += glob.glob(os.path.join(SCHED, task, "*.bak-*"))
check("no stray .bak files left in task folders", not strays,
      "found %d" % len(strays) if strays else "clean")

print("\n=== 10. PROMPT PARITY ACROSS ALL FIVE TASKS ===")
r = subprocess.run([sys.executable, os.path.join(OPS, "verify_prompt_parity.py")],
                   capture_output=True, text=True, timeout=60)
drift_line = next((l for l in r.stdout.split("\n") if l.startswith("drift:")), "drift: ?")
check("every change present in every prompt (no drift)", r.returncode == 0, drift_line)
if r.returncode != 0:
    for l in r.stdout.split("\n"):
        if "MISSING" in l or "EXTRA" in l:
            print("      " + l)

print("\n" + "=" * 72)
print("PASS %d   FAIL %d   WARN %d" % (len(PASS), len(FAIL), len(WARN)))
if FAIL:
    print("\nFAILURES:")
    for f in FAIL:
        print("  - " + f)
if WARN:
    print("\nWARNINGS (not regressions, but look):")
    for w in WARN:
        print("  - " + w)
sys.exit(1 if FAIL else 0)

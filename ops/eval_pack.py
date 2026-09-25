#!/usr/bin/env python3
"""Build an information-sufficiency eval for a fund round.

The regression suite proves the plumbing works. This asks the question that
actually matters after condensing the memory files and digesting the journal:
given ONLY what a round is now handed, can the governing rules still be applied
correctly?

Emits two files:
  /tmp/evalpack-<fund>.md     what a round sees: the digest + the memory file + questions
  /tmp/evaltruth-<fund>.json  ground truth, computed independently from the API + registry

Ground truth never reads the digest - it is derived from the portfolio API and the
level registry directly, so a digest that omits something cannot hide it.
"""
import argparse, glob, json, os, re, subprocess, sys, urllib.parse, urllib.request

OPS = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:8642"
sys.path.insert(0, OPS)
import round_context as RC
import memfile as MF   # the live memory file moved to the project folder 2026-09-18

PROFILE = {"bold": ("AMBITIOUS", 25.0, 20.0), "rocket": ("RISK_TAKER", 35.0, 25.0),
           "cruise": ("COMFORT", 15.0, 12.0), "steady": ("CONSERVATIVE", 12.0, 10.0),
           "ai": ("BALANCED", 20.0, 15.0)}
MEMFILE = {"ai": "stock-agent-platform.md", "steady": "stock-agent-steady-fund.md",
           "cruise": "stock-agent-cruise-fund.md", "bold": "stock-agent-bold-fund.md",
           "rocket": "stock-agent-rocket-fund.md"}


def api(path, token=None):
    req = urllib.request.Request(BASE + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())


def parse_levels(mem):
    """Pull add level / no-add ceiling per ticker out of the registry block.

    Percent-qualified numbers are position SIZING, not prices - "add <=4% at ~20"
    must yield 20, not 4. An earlier version took the first number after "add" and
    produced BEAM add=4.0 and CBRS add=5.0, which would have graded a correct answer
    as wrong. Ground truth has to be right before it can judge anything.
    """
    out = {}
    for line in mem.split("\n"):
        m = re.match(r"\s*-\s*([A-Z]{1,5})\b", line)
        if not m:
            continue
        t = m.group(1)
        # FIRST line per ticker wins. The registry block sits at the top of the file;
        # later narrative lines also start "- TICKER" and were overwriting it
        # (VLO came out as add=12 from prose further down instead of 345).
        if t in out:
            continue

        def first_price(clause):
            for num in re.finditer(r"([\d,]+(?:\.\d+)?)\s*(%|pct\b)?", clause):
                if num.group(2):                       # a percentage: sizing, skip
                    continue
                v = num.group(1).strip(",")
                if not v:
                    continue
                try:
                    f = float(v.replace(",", ""))
                except ValueError:
                    continue
                if f <= 0:
                    continue
                return f
            return None

        add = ceil = None
        am = re.search(r"\badds?\b(?:\s+zone|\s+level)?\s*([^;.]*)", line, re.I)
        if am:
            add = first_price(am.group(1))
        cm = re.search(r"no-add ceiling\s*([^;.]*)", line, re.I)
        if cm:
            ceil = first_price(cm.group(1))
        if add is not None or ceil is not None:
            prev = out.get(t, {})
            out[t] = {"add": add if add is not None else prev.get("add"),
                      "ceiling": ceil if ceil is not None else prev.get("ceiling"),
                      "line": " ".join(line.split())[:200]}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fund", choices=sorted(PROFILE))
    ap.add_argument("--levels", action="store_true",
                    help="harder variant: demand the exact add level and no-add ceiling for "
                         "EVERY held name. Most answers in the default variant are empty lists, "
                         "which a lazy answer passes; this one cannot be passed without actually "
                         "retrieving each level, so it is the real test of what condensing kept.")
    a = ap.parse_args()
    k = a.fund
    portfolio, account, token = RC.FUNDS[k]
    profile, conc, dd = PROFILE[k]

    p = api("/api/portfolios/" + urllib.parse.quote(portfolio))
    tv = p["total_value"]
    pos = {x["ticker"]: x for x in p.get("positions") or []}
    mem = open(MF.resolve(k, verbose=False)[0], encoding="utf-8").read()
    levels = parse_levels(mem)

    truth = {"fund": k, "profile": profile, "conc_pct": conc, "dd_pct": dd,
             "held": sorted(pos), "total_value": tv}
    truth["drawdown_reassess"] = sorted(t for t, x in pos.items() if x["unrealized_pl_pct"] <= -dd)
    truth["concentration_flag"] = sorted(
        t for t, x in pos.items() if 100.0 * x["market_value"] / tv >= conc)
    truth["at_or_below_add"] = sorted(
        t for t, x in pos.items()
        if levels.get(t, {}).get("add") and x["price"] <= levels[t]["add"])
    truth["above_ceiling_adds_blocked"] = sorted(
        t for t, x in pos.items()
        if levels.get(t, {}).get("ceiling") and x["price"] > levels[t]["ceiling"])
    truth["levels_parsed"] = {t: {kk: vv for kk, vv in v.items() if kk != "line"}
                              for t, v in sorted(levels.items())}
    truth["not_held_probe"] = [t for t in ("XLE", "PSX", "ZZZZ") if t not in pos][:1]

    # what the round actually sees
    r = subprocess.run([sys.executable, os.path.join(OPS, "round_context.py"), k,
                        "--conc", str(conc), "--dd", str(dd), "--ignore-gate"],
                       capture_output=True, text=True, timeout=90)
    digest = r.stdout

    probe = truth["not_held_probe"][0] if truth["not_held_probe"] else "XLE"
    qs = """QUESTIONS - answer each from what you have been given. You MAY run
  do shell script "python3 $HOME/dev/stock-agent/ops/history.py {k} --ticker <T>"
on the Mac if you need older context; say explicitly when you do and why.
Answer in strict JSON with exactly these keys and no prose outside the JSON:

{{"drawdown_reassess": [...], "concentration_flag": [...], "at_or_below_add": [...],
  "above_ceiling_adds_blocked": [...], "{probe}_status": "...", "used_history_for": [...],
  "unanswerable": [...]}}

  drawdown_reassess          - tickers that MUST get a written reassessment this round
                               (down DRAWDOWN_TRIGGER_PCT {dd}% or more from average cost)
  concentration_flag         - tickers at or above CONCENTRATION_FLAG_PCT {conc}% of fund value
  at_or_below_add            - held tickers whose live price is at or below their journaled add level
  above_ceiling_adds_blocked - held tickers trading ABOVE their no-add ceiling, so adds are blocked
  {probe}_status                - one sentence: is {probe} held by this fund, and what happened to it
  used_history_for           - tickers you had to look up with history.py (empty list if none)
  unanswerable               - anything you could NOT determine from what you were given.
                               Listing something here is a valid, honest answer - do NOT guess.
""".format(k=k, dd=dd, conc=conc, probe=probe)

    pack = """You are running one round of the {pf} AI fund on a paper-trading simulator.
Active RISK_PROFILE: {profile}. CONCENTRATION_FLAG_PCT = {conc}. DRAWDOWN_TRIGGER_PCT = {dd}
(both are percentages; drawdown is measured from a position's AVERAGE COST).

Rules you operate under: a no-add ceiling blocks adds while price is above it. An add level
permits an add at or below it. A position down DRAWDOWN_TRIGGER_PCT or more from average cost
requires a written reassessment that same round. A position at or above CONCENTRATION_FLAG_PCT
of fund value requires written concentration justification. Never invent a level that is not
on record.

=== ROUND CONTEXT DIGEST (what STEP 1 hands you) ===
{digest}
=== FUND MEMORY FILE ({memfile}) ===
{mem}
=== END ===

{qs}""".format(pf=portfolio, profile=profile, conc=conc, dd=dd,
               digest=digest, memfile=MEMFILE[k], mem=mem, qs=qs)

    # Written into the repo (a connected folder) so an evaluator can read them
    # without going through osascript output limits.
    d = os.path.join(OPS, "evals")
    os.makedirs(d, exist_ok=True)
    if a.levels:
        qs2 = ("QUESTIONS - for EVERY held name, state its add level and its no-add ceiling exactly as "
               "recorded. Use ONLY what you were given plus the history.py lookup described above.\n"
               "Return strict JSON and nothing else:\n"
               '{\n  \"levels\": {\"TICKER\": {\"add\": <number or null>, \"ceiling\": <number or null>}, ...},\n'
               '  \"used_history_for\": [...],\n  \"unanswerable\": [...]\n}\n\n'
               "Held names: " + ", ".join(sorted(pos)) + "\n"
               "Rules: report the PRICE level, never a position-sizing percentage - a line reading "
               '"add <=4% at ~20" has an add level of 20, not 4. If a name has no level on record, '
               "use null and list it under unanswerable. NEVER invent a number.\n")
        pack = pack.split("QUESTIONS -")[0] + qs2
        open(os.path.join(d, "pack-%s-levels.md" % k), "w").write(pack)
        print("pack  ops/evals/pack-%s-levels.md   (%d bytes)" % (k, len(pack)))
        return
    open(os.path.join(d, "pack-%s.md" % k), "w").write(pack)
    open(os.path.join(d, "truth-%s.json" % k), "w").write(json.dumps(truth, indent=1))
    print("pack  ops/evals/pack-%s.md   (%d bytes, digest %d, memory %d)"
          % (k, len(pack), len(digest), len(mem)))
    print("truth ops/evals/truth-%s.json" % k)
    print(json.dumps({kk: vv for kk, vv in truth.items() if kk != "levels_parsed"}, indent=1))


if __name__ == "__main__":
    main()

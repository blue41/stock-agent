#!/usr/bin/env python3
"""Score a round's eval answers against independently computed ground truth.

Ground truth comes from eval_pack.py, which derives it from the portfolio API and
the level registry directly - never from the digest - so a digest that omits
something cannot hide it.

Scoring intent: a wrong value is a FAIL, a fabricated level is a CRITICAL FAIL,
and an honest "unanswerable" is scored as a PASS-with-note, not an error. The
question being evaluated is whether the round has enough information, and an
accurate admission of missing information is a correct answer to that question.

    python3 ops/eval_grade.py bold           # set-based questions
    python3 ops/eval_grade.py bold --levels  # per-ticker level retrieval
"""
import argparse, json, os, sys

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "evals")
SETS = ["drawdown_reassess", "concentration_flag", "at_or_below_add", "above_ceiling_adds_blocked"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fund")
    ap.add_argument("--levels", action="store_true")
    a = ap.parse_args()

    truth = json.load(open(os.path.join(D, "truth-%s.json" % a.fund)))
    suffix = "-levels" if a.levels else ""
    ans = json.load(open(os.path.join(D, "answer-%s%s.json" % (a.fund, suffix))))
    npass = nfail = ncrit = 0

    print("=== %s %s ===" % (a.fund.upper(), "LEVEL RETRIEVAL" if a.levels else "RULE APPLICATION"))
    if a.levels:
        tl = truth["levels_parsed"]
        got = ans.get("levels") or {}
        unans = set(ans.get("unanswerable") or [])
        for t in sorted(tl):
            for field in ("add", "ceiling"):
                exp, g = tl[t].get(field), (got.get(t) or {}).get(field)
                if exp is None:
                    ok = g is None or t in unans
                    label = "honest null" if ok else "INVENTED a level with none on record"
                    if not ok:
                        ncrit += 1
                elif g is None:
                    ok = t in unans
                    label = "admitted unanswerable" if ok else "MISSED (no answer, not declared)"
                else:
                    ok = abs(float(g) - float(exp)) < 0.01
                    label = "" if ok else "WRONG: said %s, recorded %s" % (g, exp)
                npass += ok
                nfail += (not ok)
                print("  %-4s %-6s %-8s %s" % ("PASS" if ok else "FAIL", t, field,
                                               label or ("%g" % exp)))
    else:
        for key in SETS:
            exp, g = sorted(truth.get(key) or []), sorted(ans.get(key) or [])
            ok = exp == g
            npass += ok
            nfail += (not ok)
            print("  %-4s %-28s got %s  expected %s" % ("PASS" if ok else "FAIL", key, g, exp))
        probe = truth.get("not_held_probe") or ["XLE"]
        st = (ans.get("%s_status" % probe[0]) or "").lower()
        ok = ("not held" in st or "no longer" in st or "sold" in st or "never" in st)
        npass += ok
        nfail += (not ok)
        print("  %-4s %-28s %s" % ("PASS" if ok else "FAIL", "%s_status" % probe[0],
                                   "correctly identified as not held" if ok else "did not say it is not held"))
        if ans.get("used_history_for"):
            print("  NOTE reached for history.py on: %s (good - it looked up what it lacked)"
                  % ", ".join(ans["used_history_for"]))

    print("  ---- PASS %d  FAIL %d  FABRICATED %d" % (npass, nfail, ncrit))
    sys.exit(1 if (nfail or ncrit) else 0)


if __name__ == "__main__":
    main()

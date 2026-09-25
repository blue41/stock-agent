#!/usr/bin/env python3
"""Deterministic information-sufficiency check on a freshly built eval pack.

The graded eval asks a model to answer the pack and scores it. That needs fresh
answers every time the book moves, so it cannot run unattended. This asks the
narrower question that CAN be checked mechanically, which is the one that
matters after condensing a memory file or digesting the journal:

  for every fact the ground truth contains, is the evidence for it actually
  present in what the round is handed?

Ground truth is computed by eval_pack.py from the portfolio API and the level
registry directly - never from the digest - so a digest that dropped something
cannot hide it here. A ticker the truth says is at or below its add level, or in
drawdown, or over the concentration flag, must be findable in the pack; and the
not-held probe ticker must NOT appear as a holding, or a round could not
correctly answer "we do not hold that".

Usage: python3 ops/eval_sufficiency.py [bold rocket ...]
"""
import json, os, re, subprocess, sys

OPS = os.path.dirname(os.path.abspath(__file__))
EVALS = os.path.join(OPS, "evals")
SETS = ["drawdown_reassess", "concentration_flag", "at_or_below_add",
        "above_ceiling_adds_blocked"]

PASS = FAIL = 0
FAILED = []


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  PASS %-58s %s" % (name, detail))
    else:
        FAIL += 1
        FAILED.append(name)
        print("  FAIL %-58s %s" % (name, detail))


def held_tickers(pack):
    """Tickers the pack presents as held, from the POSITIONS block."""
    out = set()
    grab = False
    for line in pack.split("\n"):
        if line.startswith("POSITIONS ("):
            grab = True
            continue
        if grab:
            m = re.match(r"\s+([A-Z]{1,5})\s+[\d.]+\s", line)
            if m:
                out.add(m.group(1))
            elif line.startswith("RULE FLAGS") or not line.strip():
                grab = False
    return out


def main():
    funds = sys.argv[1:] or ["bold", "rocket"]
    for k in funds:
        print("\n=== %s ===" % k.upper())
        r = subprocess.run([sys.executable, os.path.join(OPS, "eval_pack.py"), k],
                           capture_output=True, text=True, cwd=OPS, timeout=120)
        pack_p = os.path.join(EVALS, "pack-%s.md" % k)
        truth_p = os.path.join(EVALS, "truth-%s.json" % k)
        if r.returncode != 0 or not (os.path.exists(pack_p) and os.path.exists(truth_p)):
            check("%-7s eval pack builds" % k, False, (r.stderr or "")[-70:])
            continue
        check("%-7s eval pack builds" % k, True, "%d KB" % (os.path.getsize(pack_p) // 1024))
        pack = open(pack_p, encoding="utf-8").read()
        truth = json.load(open(truth_p))
        held = held_tickers(pack)
        check("%-7s pack presents a readable positions block" % k, bool(held),
              "%d held: %s" % (len(held), ",".join(sorted(held))[:40]))

        for s in SETS:
            names = truth.get(s) or []
            if not names:
                check("%-7s %s: nothing to evidence" % (k, s), True, "empty set")
                continue
            missing = [t for t in names
                       if not re.search(r"\b%s\b" % re.escape(t), pack)]
            check("%-7s %s: every named ticker is evidenced in the pack" % (k, s),
                  not missing,
                  "missing: " + ",".join(missing) if missing else
                  "%d/%d present" % (len(names), len(names)))

        probe = truth.get("not_held_probe") or []
        for t in probe:
            check("%-7s not-held probe %s is absent from the positions block" % (k, t),
                  t not in held, "held set has %d names" % len(held))

    print("\n" + "=" * 72)
    print("PASS %d   FAIL %d" % (PASS, FAIL))
    for n in FAILED:
        print("  - %s" % n)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""CHANGE REVIEW - did each approved change do what it was for? (2026-10-23, Ian: "yes")

Every approved change lives in ops/change_registry.json with the one number that shows
whether it worked, a pre-set keep / revert line, a review date and how to undo it. This
script measures those numbers and says KEEP / REVERT? / EXTEND / VERIFIED / BROKEN.

It is READ-ONLY against the funds: it never edits a prompt, a memory file, a knob, the
database or the trade tape, and it never places a trade. Its only writes are its own
outputs under ops/change_metrics/ and - only through `decide`, i.e. Ian's call - the
status/history of an entry in the registry. Reverting is done by hand from the entry's
`revert` line, after Ian says so.

    python3 ops/change_review.py record             # weekdays after the close (launchd 16:20)
    python3 ops/change_review.py review [--email] [--json] [--force-email]
    python3 ops/change_review.py list
    python3 ops/change_review.py snapshot           # interim readings -> change_metrics/latest.json (dashboards)
    python3 ops/change_review.py decide C11-ai-group-flag keep|revert|extend|retire --note "..."

Measurement rules (the traps that bit earlier readings):
  * fund P/L is never the judge - one portfolio over a few weeks is market noise;
    rules are judged on the decisions they touch (decision ledger, excess vs SPY);
  * a decision counts only once its horizon has matured (pending ones are shown);
  * a fix is judged on its data check, never on P/L;
  * costs come from round_cost_report (tool usage per transcript), never a text grep.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import time

OPS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(OPS)
sys.path.insert(0, OPS)

REGISTRY = os.path.join(OPS, "change_registry.json")
METRICS = os.path.join(OPS, "change_metrics")
DAILY = os.path.join(METRICS, "daily.jsonl")
LATEST = os.path.join(METRICS, "latest.json")  # what /api/changes and the Five-Fund Board read
PIN_FILE = os.path.join(REPO, ".day_baseline.json")
# The digest's recipient lives in notify_config.json (gitignored, beside this
# file) as "email_en", like every other address, so none is baked into source.
def _recipient() -> str:
    try:
        with open(os.path.join(OPS, "notify_config.json")) as f:
            return json.load(f).get("email_en", "")
    except Exception:
        return ""


TO = _recipient()
TASK = {"ai": "ai-trading", "bold": "ai-trading-bold", "cruise": "ai-trading-cruise",
        "rocket": "ai-trading-rocket", "steady": "ai-trading-steady"}
SINCE = "2026-08-27"  # common inception of the four newer funds; "before" never reaches further back
GROUP_RE = re.compile(r"^\s*-?\s*GROUP\s+([A-Za-z0-9_/-]+)\s*:\s*([A-Z][A-Z0-9. ,]+)$")

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    _ET = None


def today_et() -> str:
    now = datetime.datetime.now(_ET) if _ET else datetime.datetime.now()
    return now.date().isoformat()


# ============================================================================ pure helpers
# (no server, no files - the regression suite tests these)

def stats(scores):
    """scores: list of floats (higher = better). -> {n, mean, beat}"""
    if not scores:
        return {"n": 0, "mean": None, "beat": 0}
    return {"n": len(scores), "mean": sum(scores) / len(scores), "beat": sum(1 for s in scores if s > 0)}


def decision_score(row, horizon, direction=1):
    """Excess return vs SPY at `horizon` sessions, signed so higher = better.
    Reassessments: a HOLD/ADD is right when the name then beats SPY, a SELL/TRIM when it lags.
    Returns None while the horizon has not matured (or the verdict is unclear)."""
    fwd = row.get("fwd") or {}
    v = fwd.get(horizon) or fwd.get(str(horizon))  # ledger keeps int keys; its JSON form has str keys
    if v is None and str(horizon).isdigit():
        v = fwd.get(int(horizon))
    if not v:
        return None
    ex = float(v[2])
    if "verdict" in row:
        verdict = str(row.get("verdict") or "").upper()
        if verdict in ("HOLD", "ADD"):
            sign = 1
        elif verdict in ("SELL", "TRIM"):
            sign = -1
        else:
            return None
        return direction * sign * ex
    return direction * ex


def ledger_effect(treated, controls, effective, horizon, direction=1, baseline=None):
    """treated / controls: lists of decision rows {day, fwd, ...}.
    -> dict(effect, n, pending, method, tb, ta, cb, ca). Effect is in pct points vs SPY."""
    def split(rows):
        before, after, pending = [], [], 0
        for r in rows:
            s = decision_score(r, horizon, direction)
            if s is None:
                if r.get("day", "") >= effective:
                    pending += 1
                continue
            (after if r["day"] >= effective else before).append(s)
        return stats(before), stats(after), pending

    tb, ta, pend = split(treated)
    cb, ca, _ = split(controls)
    out = {"tb": tb, "ta": ta, "cb": cb, "ca": ca, "n": ta["n"], "pending": pend}
    if ta["n"] == 0:
        out.update(effect=None, method="no matured decisions since the change")
    elif baseline == "zero":
        out.update(effect=ta["mean"], method="after vs 0 (no before period for this rule)")
    elif tb["n"] and cb["n"] and ca["n"]:
        out.update(effect=(ta["mean"] - tb["mean"]) - (ca["mean"] - cb["mean"]),
                   method="difference-in-differences vs control funds")
    elif tb["n"]:
        out.update(effect=ta["mean"] - tb["mean"], method="before vs after (no usable control)")
    else:
        out.update(effect=ta["mean"], method="after only (no before decisions)")
    return out


def pct_change_effect(before, after, direction=-1):
    """Per-session rates -> effect in pct, signed so higher = better."""
    if before in (None, 0) or after is None:
        return None
    return direction * (after - before) / before * 100.0


def verdict(change, res, today):
    """-> (VERDICT, why). VERDICT in VERIFIED / BROKEN / KEEP / REVERT? / INCONCLUSIVE / EXTEND / JUDGE / NO DATA."""
    rule = change.get("rule") or {}
    kind = change.get("type")
    if (change.get("metric") or {}).get("type") == "manual":
        return "JUDGE", (change["metric"].get("note") or "no automatic metric")
    if not res or res.get("error"):
        return "NO DATA", (res or {}).get("error", "metric unavailable")
    n, eff, min_n = res.get("n", 0), res.get("effect"), rule.get("min_n", 1)
    if n < min_n or eff is None:
        return "EXTEND", "n=%d of the %d needed" % (n, min_n)
    if kind == "fix":
        return ("VERIFIED", "clean over %d sessions" % n) if eff >= rule.get("keep_if", 0) \
            else ("BROKEN", "check failed - investigate, do not judge on P/L")
    keep_if, revert_if = rule.get("keep_if"), rule.get("revert_if")
    if keep_if is not None and eff >= keep_if:
        return "KEEP", "effect %+.2f >= keep line %+.2f" % (eff, keep_if)
    if revert_if is not None and eff <= revert_if:
        return "REVERT?", "effect %+.2f <= revert line %+.2f - Ian decides" % (eff, revert_if)
    return "INCONCLUSIVE", "effect %+.2f between the lines (%s / %s)" % (eff, revert_if, keep_if)


# ============================================================================ data access

class Ctx:
    def __init__(self):
        self._ledger, self._journal, self._groups, self._spy = {}, {}, {}, None

    def ledger(self, fund):
        if fund not in self._ledger:
            import decision_ledger as L
            self._ledger[fund] = L.build(fund)
        return self._ledger[fund]

    def journal(self, fund):
        if fund not in self._journal:
            import urllib.parse
            from round_context import FUNDS, get
            _p, account, token = FUNDS[fund]
            self._journal[fund] = get("/api/journal?account=%s&limit=1000" % urllib.parse.quote(account), token,
                                      timeout=60)
        return self._journal[fund]

    def sessions(self):
        if self._spy is None:
            import decision_ledger as L
            self._spy = sorted(L.closes_for("SPY"))
        return self._spy

    def groups(self, fund):
        if fund not in self._groups:
            out = {}
            try:
                import memfile
                path, _w = memfile.resolve(fund, verbose=False)
                for ln in open(path, encoding="utf-8", errors="ignore"):
                    m = GROUP_RE.match(ln.strip())
                    if m:
                        out[m.group(1)] = [t.strip(" ,") for t in m.group(2).split() if t.strip(" ,")]
            except Exception:
                pass
            self._groups[fund] = out
        return self._groups[fund]


def _ledger_rows(ctx, fund, metric, control=False):
    """Decision rows of the metric's kinds for one fund. Controls ignore the ticker filter:
    they have no groups of their own, and all their decisions of the same kinds are the
    market-conditions baseline the difference-in-differences needs."""
    b = ctx.ledger(fund)
    since = metric.get("since", SINCE)
    want = None if control else metric.get("tickers")
    tickers = None
    if want == "group":
        tickers = {t for members in ctx.groups(fund).values() for t in members}
    elif isinstance(want, str) and want.startswith("group:"):
        tickers = set(ctx.groups(fund).get(want.split(":", 1)[1], []))
    elif isinstance(want, list):
        tickers = set(want)
    rows = []
    for kind in metric["kinds"]:
        if kind in ("new", "add_below", "add_above", "sell"):
            src = [r for r in b["trades"] if r["kind"] == kind]
        elif kind.startswith("candidate:"):
            st = kind.split(":", 1)[1]
            src = [r for r in b["candidates"] if r.get("status") == st]
        elif kind == "reassess":
            src = b["reassess"]
        else:
            src = []
        for r in src:
            if r.get("day", "") < since:
                continue
            if tickers is not None and r.get("ticker") not in tickers:
                continue
            rows.append(dict(r, fund=fund, kind_tag=kind))
    return rows


def m_ledger(change, metric, ctx):
    eff, h, d = change["effective"], metric.get("horizon", 10), metric.get("direction", 1)
    treated = [r for f in change["funds"] for r in _ledger_rows(ctx, f, metric)]
    controls = [r for f in change.get("controls", []) for r in _ledger_rows(ctx, f, metric, control=True)]
    res = ledger_effect(treated, controls, eff, h, d, metric.get("baseline"))
    sess = ctx.sessions()
    n_before_sess = len([s for s in sess if metric.get("since", SINCE) <= s < eff]) or 1
    n_after_sess = len([s for s in sess if s >= eff]) or 1
    cnt_b = len([r for r in treated if r["day"] < eff])
    cnt_a = len([r for r in treated if r["day"] >= eff])

    def fmt(s):
        return "n=%d" % s["n"] if s["mean"] is None else "n=%d avg %+.2f beat %d/%d" % (s["n"], s["mean"], s["beat"], s["n"])
    res["unit"] = "pp vs SPY at +%d sessions" % h
    res["detail"] = [
        "treated before %s | after %s" % (fmt(res["tb"]), fmt(res["ta"])),
        "controls (%s, all decisions of these kinds) before %s | after %s" % (",".join(change.get("controls", [])) or "none", fmt(res["cb"]), fmt(res["ca"])),
        "volume: %.2f per 10 sessions before -> %.2f after (%d pending, horizon not matured)"
        % (10.0 * cnt_b / n_before_sess, 10.0 * cnt_a / n_after_sess, res["pending"]),
    ]
    if any(k == "candidate:PASSED" for k in metric["kinds"]):
        armed = [r for f in change["funds"] for r in ctx.ledger(f)["candidates"] if r.get("status") == "ARMED"]
        res["detail"].append("ARMED candidates: %d, filled %d" % (len(armed), sum(1 for r in armed if r.get("filled"))))
    return res


def m_journal_rate(change, metric, ctx):
    import decision_ledger as L
    rx = re.compile(metric["title_regex"])
    win, eff = metric.get("window", 10), change["effective"]
    sess = [s for s in ctx.sessions() if s < today_et()]  # finished sessions only
    before = [s for s in sess if s < eff][-win:]
    after = [s for s in sess if s >= eff][:win]
    counts = {}
    for f in change["funds"]:
        for e in ctx.journal(f):
            if rx.search(e.get("title") or ""):
                day = L.et_date(e.get("at") or e.get("created_at") or "")
                counts[day] = counts.get(day, 0) + 1
    rb = sum(counts.get(s, 0) for s in before) / len(before) if before else None
    ra = sum(counts.get(s, 0) for s in after) / len(after) if after else None
    res = {"n": len(after), "effect": pct_change_effect(rb, ra, metric.get("direction", -1)),
           "unit": "pct change per session (signed: + = better)"}
    res["detail"] = ["matching entries per session: %s before (%d sessions) -> %s after (%d sessions)"
                     % ("%.2f" % rb if rb is not None else "n/a", len(before),
                        "%.2f" % ra if ra is not None else "n/a", len(after))]
    return res


def m_round_cost(change, metric, ctx):
    import round_cost_report as R
    eff, win = change["effective"], metric.get("window", 5)
    cut = time.mktime((datetime.date.fromisoformat(eff) - datetime.timedelta(days=30)).timetuple())
    runs = list(R.cowork_runs(cut, "ai-trading")) + list(R.local_runs(cut, "ai-trading"))
    today = datetime.date.today().isoformat()
    lines, pcts, n_after = [], [], 0
    for f in change["funds"]:
        task = TASK[f]
        per = {}
        for st, nm, tok, _turns, _peak in runs:
            if nm != task:
                continue
            day = time.strftime("%Y-%m-%d", time.localtime(st))
            if day == today:
                continue
            r = per.setdefault(day, [0, 0])
            r[0] += 1
            r[1] += tok
        before = [d for d in sorted(per) if d < eff][-win:]
        after = [d for d in sorted(per) if d >= eff][:win]
        if not before or not after:
            lines.append("%s: not enough days (before %d, after %d)" % (task, len(before), len(after)))
            continue
        tpr_b = sum(per[d][1] for d in before) / sum(per[d][0] for d in before)
        tpr_a = sum(per[d][1] for d in after) / sum(per[d][0] for d in after)
        rpd_b = sum(per[d][0] for d in before) / len(before)
        rpd_a = sum(per[d][0] for d in after) / len(after)
        p = pct_change_effect(tpr_b, tpr_a, metric.get("direction", -1))
        pcts.append(p)
        n_after = max(n_after, len(after))
        lines.append("%s: %.2fM -> %.2fM tokens/run (%+.0f%% cost), runs/day %.1f -> %.1f"
                     % (task, tpr_b / 1e6, tpr_a / 1e6, -p, rpd_b, rpd_a))
    return {"n": n_after, "effect": (sum(pcts) / len(pcts)) if pcts else None,
            "unit": "pct cost saved per run (avg across funds)", "detail": lines}


def read_daily():
    rows = []
    if os.path.exists(DAILY):
        for ln in open(DAILY):
            try:
                rows.append(json.loads(ln))
            except Exception:
                pass
    return rows


def m_pin(change, metric, ctx):
    rows = [r for r in read_daily() if r.get("day", "") >= change["effective"] and r.get("pins")]
    bad = sum(len(r.get("pin_mismatches", [])) for r in rows)
    worst = [m for r in rows for m in r.get("pin_mismatches", [])][:5]
    det = ["%d checked days, %d stale pins in total" % (len(rows), bad)]
    det += ["  %s %s pin %.2f vs close %.2f" % (m["day"], m["ticker"], m["pin"], m["close"]) for m in worst]
    return {"n": len(rows), "effect": -bad, "unit": "stale pins (0 = clean)", "detail": det}


METRIC_FUNCS = {"ledger": m_ledger, "journal_rate": m_journal_rate, "round_cost": m_round_cost,
                "pin_mismatch": m_pin}


def measure(change, ctx):
    mt = (change.get("metric") or {}).get("type")
    if mt == "manual":
        return {"n": 0, "effect": None, "detail": [change["metric"].get("note", "")]}
    fn = METRIC_FUNCS.get(mt)
    if not fn:
        return {"error": "unknown metric type %r" % mt}
    try:
        return fn(change, change["metric"], ctx)
    except Exception as e:  # one broken metric must not sink the whole review
        return {"error": "%s: %s" % (type(e).__name__, str(e)[:160])}


# ============================================================================ commands

def load_registry():
    with open(REGISTRY) as f:
        return json.load(f)


def save_registry(reg):
    tmp = REGISTRY + ".tmp"
    with open(tmp, "w") as f:
        json.dump(reg, f, indent=2)
        f.write("\n")
    os.replace(tmp, REGISTRY)


def cmd_record(_a):
    """Facts that cannot be rebuilt later: today's day-baseline pins vs the daily closes."""
    os.makedirs(METRICS, exist_ok=True)
    day = today_et()
    row = {"day": day, "recorded_at": datetime.datetime.now().isoformat(timespec="seconds"),
           "pins": 0, "pin_mismatches": [], "unverified": []}
    try:
        saved = json.load(open(PIN_FILE))
    except Exception as e:
        saved = {}
        row["note"] = "no pin file (%s)" % type(e).__name__
    if saved.get("day") == day:
        sys.path.insert(0, os.path.join(REPO, "src"))
        from stock_agent.data.market import _close_before, _et_date, _yf
        yf = _yf()
        row["unverified"] = saved.get("unverified", [])
        for t, v in sorted(saved.get("pins", {}).items()):
            try:
                closes = yf.Ticker(t).history(period="5d")["Close"].dropna()
                c = _close_before(closes, _et_date())
            except Exception:
                c = None
            if c is None:
                continue
            row["pins"] += 1
            if abs(float(v) - c) / c > 0.0005:
                row["pin_mismatches"].append({"day": day, "ticker": t, "pin": float(v), "close": float(c)})
    elif saved:
        row["note"] = "pin file is for %s, not today" % saved.get("day")
    rows = [r for r in read_daily() if r.get("day") != day] + [row]
    tmp = DAILY + ".tmp"
    with open(tmp, "w") as f:
        for r in sorted(rows, key=lambda r: r["day"]):
            f.write(json.dumps(r) + "\n")
    os.replace(tmp, DAILY)
    print("recorded %s: %d pins checked, %d stale, %d unverified%s"
          % (day, row["pins"], len(row["pin_mismatches"]), len(row["unverified"]),
             (" (" + row["note"] + ")") if row.get("note") else ""))


def build_review(reg, today):
    ctx = Ctx()
    due, interim, closed = [], [], []
    for ch in reg["changes"]:
        if ch.get("status") != "live":
            closed.append(ch)
            continue
        res = measure(ch, ctx)
        v, why = verdict(ch, res, today)
        item = {"id": ch["id"], "title": ch["title"], "type": ch["type"], "funds": ch["funds"],
                "effective": ch["effective"], "review_on": ch["review_on"], "verdict": v, "why": why,
                "effect": res.get("effect"), "n": res.get("n"), "unit": res.get("unit"),
                "detail": res.get("detail", []), "error": res.get("error"), "guards": ch.get("guards", []),
                "revert": ch.get("revert")}
        (due if today >= ch["review_on"] else interim).append(item)
    return {"day": today, "due": due, "interim": interim,
            "closed": [{"id": c["id"], "status": c["status"]} for c in closed]}


def render(rv):
    counts = {}
    for it in rv["due"]:
        counts[it["verdict"]] = counts.get(it["verdict"], 0) + 1
    head = ", ".join("%d %s" % (n, v) for v, n in sorted(counts.items())) or "nothing due"
    subject = "Change Review - %s: %s" % (rv["day"], head)
    L = [subject, "",
         "Read-only report. Nothing was changed. Reverts happen only after Ian says so.", ""]

    def block(it, show_revert):
        eff = "n/a" if it["effect"] is None else "%+.2f" % it["effect"]
        tag = it["verdict"] if show_revert else "interim: " + it["verdict"]
        L.append("[%s] %s - %s" % (tag, it["id"], it["title"]))
        L.append("  funds %s | live since %s | review %s" % (",".join(it["funds"]), it["effective"], it["review_on"]))
        L.append("  effect %s %s (n=%s) - %s" % (eff, it.get("unit") or "", it.get("n"), it["why"]))
        if it.get("error"):
            L.append("  metric error: " + it["error"])
        for d in it.get("detail") or []:
            if d and d != it["why"]:
                L.append("  " + d)
        for g in it.get("guards") or []:
            L.append("  check: " + g)
        if show_revert and it["verdict"] in ("REVERT?", "BROKEN"):
            L.append("  to undo: " + (it.get("revert") or "see registry"))
        L.append("")

    L.append("DUE FOR A DECISION (%d)" % len(rv["due"]))
    L.append("")
    for it in rv["due"]:
        block(it, True)
    if not rv["due"]:
        L += ["  none this week", ""]
    L.append("NOT DUE YET - interim readings, no verdict (%d)" % len(rv["interim"]))
    L.append("")
    for it in rv["interim"]:
        block(it, False)
    L += ["HOW TO ACT",
          "  keep / revert / extend / retire: tell Claude, or run",
          "  python3 ops/change_review.py decide <id> <keep|revert|extend|retire> --note \"why\"",
          "  extend pushes the review two weeks. revert logs the decision; the undo itself is the entry's revert line.",
          "",
          "Rules: rules are judged on the decisions they touch vs SPY, never on fund P/L; fixes on their data",
          "check; a decision counts only after its horizon matures. Educational simulation, not financial advice."]
    return subject, "\n".join(L)


def write_latest(rv):
    """The dashboards' copy: the review plus when it was computed. Atomic."""
    os.makedirs(METRICS, exist_ok=True)
    out = dict(rv, generated_at=datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    tmp = LATEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, default=str)
    os.replace(tmp, LATEST)
    return out


def cmd_snapshot(_a):
    """Interim readings for the dashboards: measure, write latest.json, print it as one JSON line.
    No email, no report files - safe to run any time."""
    out = write_latest(build_review(load_registry(), today_et()))
    print(json.dumps(out, default=str))


def cmd_review(a):
    os.makedirs(METRICS, exist_ok=True)
    reg = load_registry()
    today = today_et()
    rv = build_review(reg, today)
    write_latest(rv)
    subject, body = render(rv)
    with open(os.path.join(METRICS, "review-%s.json" % today), "w") as f:
        json.dump(rv, f, indent=2, default=str)
    with open(os.path.join(METRICS, "review-%s.txt" % today), "w") as f:
        f.write(body + "\n")
    print(json.dumps(rv, indent=2, default=str) if a.json else body)
    if a.email:
        # 2026-11-04 Ian: Mail.app is dropped and all email now goes through the
        # Gmail connector, which only a Claude session can call. This digest runs
        # from launchd (com.ianlee.stockagent-change-record), so there is no
        # session here and no transport to use: write the composed email to a file
        # and say plainly that email was SKIPPED. The digest is never lost - it is
        # in review-<date>.txt and in the .email file below, ready to be sent by
        # hand or read off the dashboard.
        out = os.path.join(METRICS, "review-%s.email" % today)
        with open(out, "w") as f:
            f.write("To: %s\nSubject: %s\n\n%s\n" % (TO, subject, body))
        print("\nemail: SKIPPED (no Gmail connector from launchd; Mail.app dropped "
              "2026-11-04). Digest written to %s - send it with the Gmail connector "
              "send_message if you want it in the inbox." % out)


def cmd_list(_a):
    reg = load_registry()
    for ch in reg["changes"]:
        print("%-28s %-8s %-7s live %s review %s  %s" % (ch["id"], ch["status"], ch["type"], ch["effective"],
                                                       ch["review_on"], ch["title"][:70]))


def cmd_decide(a):
    reg = load_registry()
    ch = next((c for c in reg["changes"] if c["id"] == a.id), None)
    if not ch:
        sys.exit("no change %s" % a.id)
    today = today_et()
    entry = {"day": today, "decision": a.decision, "note": a.note or ""}
    if a.decision == "extend":
        new = (datetime.date.fromisoformat(max(ch["review_on"], today)) + datetime.timedelta(weeks=a.weeks)).isoformat()
        entry["review_on"] = new
        ch["review_on"] = new
    elif a.decision == "keep":
        ch["status"] = "kept"
    elif a.decision == "revert":
        ch["status"] = "reverted"
        print("Logged. Now undo it: " + (ch.get("revert") or "see registry"))
    elif a.decision == "retire":
        ch["status"] = "retired"
    ch.setdefault("history", []).append(entry)
    save_registry(reg)
    print("%s -> %s (%s)" % (ch["id"], ch["status"], entry))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("record")
    r = sub.add_parser("review")
    r.add_argument("--email", action="store_true")
    r.add_argument("--force-email", action="store_true")
    r.add_argument("--json", action="store_true")
    sub.add_parser("list")
    sub.add_parser("snapshot")
    d = sub.add_parser("decide")
    d.add_argument("id")
    d.add_argument("decision", choices=["keep", "revert", "extend", "retire"])
    d.add_argument("--note")
    d.add_argument("--weeks", type=int, default=2)
    a = ap.parse_args()
    {"record": cmd_record, "review": cmd_review, "list": cmd_list, "decide": cmd_decide,
     "snapshot": cmd_snapshot}[a.cmd](a)


if __name__ == "__main__":
    main()

"""Change review (2026-10-23): the pure scoring and verdict logic, no server needed."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops"))

import change_review as CR  # noqa: E402


def row(day, ex10, verdict=None):
    r = {"day": day, "fwd": {"10": [ex10 + 1.0, 1.0, ex10]} if ex10 is not None else {}}
    if verdict:
        r["verdict"] = verdict
    return r


def test_pending_decisions_are_counted_not_scored():
    res = CR.ledger_effect([row("2026-10-26", None), row("2026-10-27", 2.0)], [], "2026-10-23", 10)
    assert res["n"] == 1 and res["pending"] == 1


def test_diff_in_diff_uses_controls():
    treated = [row("2026-10-01", -1.0), row("2026-10-26", 2.0)]
    controls = [row("2026-10-01", 0.0), row("2026-10-26", 1.0)]
    res = CR.ledger_effect(treated, controls, "2026-10-23", 10)
    assert res["method"].startswith("difference-in-differences")
    assert abs(res["effect"] - 2.0) < 1e-9  # (+3 treated) - (+1 control)


def test_reassess_sign_rewards_right_verdicts():
    assert CR.decision_score(row("d", 3.0, "HOLD"), 10) == 3.0    # held, then beat SPY: good
    assert CR.decision_score(row("d", 3.0, "SELL"), 10) == -3.0   # sold, then it beat SPY: bad
    assert CR.decision_score(row("d", 3.0, "UNCLEAR"), 10) is None


def test_baseline_zero_for_passed_candidates():
    passed = [row("2026-10-26", -2.0)]  # passed on it, it lagged SPY by 2: a good pass
    res = CR.ledger_effect([dict(r, fwd=r["fwd"]) for r in passed], [], "2026-10-19", 10, direction=-1, baseline="zero")
    assert res["effect"] == 2.0


def test_verdicts_follow_the_preset_lines():
    ch = {"type": "rule", "metric": {"type": "ledger"}, "rule": {"min_n": 3, "keep_if": 0.5, "revert_if": -2.0}}
    assert CR.verdict(ch, {"n": 2, "effect": 5.0}, "x")[0] == "EXTEND"
    assert CR.verdict(ch, {"n": 3, "effect": 1.0}, "x")[0] == "KEEP"
    assert CR.verdict(ch, {"n": 3, "effect": -3.0}, "x")[0] == "REVERT?"
    assert CR.verdict(ch, {"n": 3, "effect": 0.0}, "x")[0] == "INCONCLUSIVE"


def test_fix_is_judged_on_its_check_not_pnl():
    ch = {"type": "fix", "metric": {"type": "pin_mismatch"}, "rule": {"min_n": 5}}
    assert CR.verdict(ch, {"n": 5, "effect": 0}, "x")[0] == "VERIFIED"
    assert CR.verdict(ch, {"n": 5, "effect": -2}, "x")[0] == "BROKEN"


def test_cost_effect_sign():
    assert CR.pct_change_effect(10.0, 8.0, direction=-1) == 20.0   # 20 pct cheaper = +20


def test_registry_is_well_formed():
    reg = json.load(open(CR.REGISTRY))
    ids = [c["id"] for c in reg["changes"]]
    assert len(ids) == len(set(ids))
    for c in reg["changes"]:
        for k in ("id", "title", "type", "funds", "effective", "metric", "rule", "review_on", "revert", "status"):
            assert k in c, (c.get("id"), k)
        assert c["type"] in ("fix", "rule", "process")
        assert c["metric"]["type"] in ("manual",) + tuple(CR.METRIC_FUNCS)
        assert c["review_on"] >= c["effective"]


def test_ledger_int_horizon_keys_are_read():
    r = {"day": "2026-10-01", "fwd": {10: [3.0, 1.0, 2.0], "now": [0, 0, 0]}}
    assert CR.decision_score(r, 10) == 2.0

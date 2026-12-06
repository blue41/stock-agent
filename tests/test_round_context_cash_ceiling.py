"""ops/round_context.py CASH CEILING: the advisory flag that says how much idle
cash sits above the fund's ceiling and how many shares of the park ticker would
absorb it. Pure, so no server and no network."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ops"))
import round_context as rc  # noqa: E402


def test_cash_above_the_ceiling_names_the_excess_and_a_park_size():
    # Rocket on Dec 3: ~$85.9k, ~47% cash. 25% ceiling -> ~$18.7k over.
    lines = rc.cash_ceiling_lines(85_946.0, 40_217.0, 25.0, "SPY", 680.0, 0.0)
    assert len(lines) == 1
    assert lines[0].startswith("CASH CEILING: cash 46.8% is above CASH_CEILING_PCT 25 by 18,730.50")
    assert "park it in SPY (~27 sh @ 680.00)" in lines[0]
    assert "this round" in lines[0]


def test_outside_a_trading_round_it_plans_rather_than_acts():
    line = rc.cash_ceiling_lines(100_000.0, 60_000.0, 25.0, "SPY", 680.0, 0.0, trading=False)[0]
    assert "plan to deploy or park it in the first trading round" in line
    assert "this round" not in line


def test_excess_below_the_minimum_ticket_is_not_flagged():
    # 26% cash vs 25% ceiling: 1% of fund, under the 2% minimum ticket.
    line = rc.cash_ceiling_lines(100_000.0, 26_000.0, 25.0, "SPY", 680.0, 0.0)[0]
    assert line == "CASH CEILING: cash 26.0% vs CASH_CEILING_PCT 25 - nothing to park"


def test_parked_shares_are_reported_as_the_first_source_of_funds():
    lines = rc.cash_ceiling_lines(100_000.0, 24_000.0, 25.0, "SPY", 680.0, 20_400.0)
    assert lines[1].startswith("PARKED SPY: 20,400.00 (20.4% of fund) - fund a qualified buy by selling SPY first")


def test_missing_quote_or_value_degrades_to_words():
    line = rc.cash_ceiling_lines(100_000.0, 60_000.0, 25.0, "SPY", None, 0.0)[0]
    assert "quote unavailable - size from a fresh quote" in line
    assert "unavailable" in rc.cash_ceiling_lines(0, 0, 25.0, "SPY", 680.0, 0.0)[0]

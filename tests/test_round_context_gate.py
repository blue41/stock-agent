"""ops/round_context.py STEP 0: which round type the clock and the journal imply.

round_type() is pure, so this needs no server and no network: the live gate in
main() feeds it ET minutes-since-midnight plus what has already posted today.
The branch under test is the 2026-11-05 LATE BRIEF recovery - a trading-window
round with no brief posted catches the brief up instead of trading.
"""
from __future__ import annotations

import sys
from pathlib import Path

# ops/ is a script directory, not a package: round_context.py is run as a script.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ops"))
import round_context  # noqa: E402

CLOSE = 16 * 60          # regular session
EARLY_CLOSE = 13 * 60    # half session (July 3, day after Thanksgiving, Christmas Eve)


def rt(hhmm, brief=False, wrap=False, retro=False, close_min=CLOSE):
    h, m = hhmm.split(":")
    return round_context.round_type(int(h) * 60 + int(m), brief, wrap, retro, close_min)


def test_trading_window_without_a_brief_is_a_late_brief():
    assert rt("10:00") == "LATE BRIEF (missed pre-market)"
    assert rt("10:00") == round_context.LATE_BRIEF


def test_trading_window_with_the_brief_posted_still_trades():
    assert rt("10:00", brief=True) == "TRADING ROUND"


def test_late_brief_holds_all_day_until_the_brief_exists():
    # Rocket's Nov 4 crash was at 9:13; every later round read TRADING ROUND.
    assert rt("09:31") == round_context.LATE_BRIEF
    assert rt("15:59") == round_context.LATE_BRIEF
    assert rt("15:59", brief=True) == "TRADING ROUND"


def test_premarket_window_is_unchanged():
    assert rt("09:00") == "PRE-MARKET BRIEF"
    assert rt("09:29", brief=True) == "SKIP (brief already posted)"
    assert rt("08:59") == "SKIP (before PREMARKET_WINDOW_ET)"


def test_the_catch_up_window_closes_at_the_close():
    # After the close a missing brief no longer diverts the round: wrap, then retro.
    assert rt("16:00") == "POST-CLOSE WRAP"
    assert rt("16:30", wrap=True) == "DAILY RETRO"
    assert rt("16:30", wrap=True, retro=True) == "SKIP (retro already posted)"
    assert rt("16:05", wrap=True) == "SKIP (retro window not yet reached)"


def test_early_close_day_moves_the_boundary_with_the_session():
    assert rt("12:00", close_min=EARLY_CLOSE) == round_context.LATE_BRIEF
    assert rt("12:00", brief=True, close_min=EARLY_CLOSE) == "TRADING ROUND"
    assert rt("13:05", close_min=EARLY_CLOSE) == "POST-CLOSE WRAP"
    assert rt("13:30", wrap=True, close_min=EARLY_CLOSE) == "DAILY RETRO"

"""ops/round_context.py: a DAILY RETRO round reads more journal than a trading round.

retro_limits() is pure, so this needs no server and no network. The scheduled
prompts call round_context with --journal 10 before they know the round type,
so the retro floors (30 journal entries, 12 TL;DRs) are applied with max():
a higher value the caller passes still wins.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# ops/ is a script directory, not a package: round_context.py is run as a script.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ops"))
import round_context  # noqa: E402

RETRO = "DAILY RETRO"


def test_retro_raises_argparse_defaults():
    assert round_context.retro_limits(RETRO, 8, 6) == (30, 12)


def test_retro_raises_the_prompts_explicit_journal_10():
    assert round_context.retro_limits(RETRO, 10, 6) == (30, 12)


def test_retro_keeps_higher_caller_values():
    assert round_context.retro_limits(RETRO, 40, 20) == (40, 20)


@pytest.mark.parametrize("rtype", [
    "PRE-MARKET BRIEF",
    "TRADING ROUND",
    round_context.LATE_BRIEF,
    "POST-CLOSE WRAP",
    "SKIP (retro already posted)",
])
def test_other_round_types_are_unchanged(rtype):
    assert round_context.retro_limits(rtype, 10, 6) == (10, 6)


def test_round_type_retro_string_feeds_the_helper():
    close = 16 * 60
    rtype = round_context.round_type(16 * 60 + 45, True, True, False, close)
    assert rtype == RETRO
    assert round_context.retro_limits(rtype, 10, 6) == (30, 12)
    # retro already posted -> a SKIP string, limits untouched
    done = round_context.round_type(16 * 60 + 45, True, True, True, close)
    assert round_context.retro_limits(done, 10, 6) == (10, 6)

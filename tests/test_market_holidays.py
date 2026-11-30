"""is_us_market_open honours NYSE holidays and 1:00 PM ET early closes."""

from datetime import datetime, timezone

import pytest

from stock_agent.data.market import (
    MARKET_TZ,
    _NYSE_EARLY_CLOSES,
    _NYSE_HOLIDAYS,
    is_us_market_open,
)


def et(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=MARKET_TZ)


@pytest.mark.parametrize(
    "day",
    [
        (2026, 11, 26),  # Thanksgiving
        (2026, 12, 25),  # Christmas
        (2027, 1, 1),    # New Year's Day
    ],
)
def test_closed_all_day_on_holidays(day):
    for hour, minute in [(9, 30), (10, 0), (12, 30), (15, 59)]:
        assert not is_us_market_open(et(*day, hour, minute))


@pytest.mark.parametrize("day", [(2026, 11, 27), (2026, 12, 24), (2027, 11, 26)])
def test_early_close_days_shut_at_1pm(day):
    assert not is_us_market_open(et(*day, 9, 29))
    assert is_us_market_open(et(*day, 9, 30))
    assert is_us_market_open(et(*day, 12, 30))
    assert is_us_market_open(et(*day, 12, 59))
    assert not is_us_market_open(et(*day, 13, 0))
    assert not is_us_market_open(et(*day, 13, 30))


def test_normal_weekday_hours_unchanged():
    assert is_us_market_open(et(2026, 11, 30, 10, 0))      # Monday
    assert is_us_market_open(et(2026, 11, 30, 15, 59))
    assert not is_us_market_open(et(2026, 11, 30, 16, 1))
    assert not is_us_market_open(et(2026, 11, 30, 9, 29))


def test_weekend_closed():
    assert not is_us_market_open(et(2026, 11, 28, 12, 0))  # Saturday
    assert not is_us_market_open(et(2026, 11, 29, 12, 0))  # Sunday


def test_holiday_is_judged_in_eastern_time():
    # 01:00 UTC on Nov 27 is still Thanksgiving evening in New York; 15:00 UTC
    # on Thanksgiving is 10:00 ET — closed either way, whatever tz comes in.
    assert not is_us_market_open(datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc))
    # 17:30 UTC on the early-close Friday is 12:30 ET (open); 18:30 UTC is 13:30 ET.
    assert is_us_market_open(datetime(2026, 11, 27, 17, 30, tzinfo=timezone.utc))
    assert not is_us_market_open(datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc))


def test_calendar_tables_are_sane():
    assert all(d.weekday() < 5 for d in _NYSE_HOLIDAYS | _NYSE_EARLY_CLOSES)
    assert not _NYSE_HOLIDAYS & _NYSE_EARLY_CLOSES
    for year in (2026, 2027):
        assert sum(d.year == year for d in _NYSE_HOLIDAYS) == 10

"""History must price NaN or missing sessions at the official close, not an older one.

SNDK after its 8-for-1 (Fri 2026-11-20): Yahoo's daily bars were Nov 19 94.39, Nov 20 NaN and
nothing for Nov 23 and 24, while the official closes were 79.24, 87.71 and 77.95. No network.
"""
from __future__ import annotations

import io
import json
import urllib.request
from datetime import date, timezone, datetime

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent.data import market
from stock_agent.db.models import Base, TradeSide
from stock_agent.portfolio import performance as perf
from stock_agent.portfolio import service

_REAL_NASDAQ = market._nasdaq_closes  # conftest stubs it for every test
ET = "America/New_York"
OFFICIAL = {
    date(2026, 11, 19): 94.395,
    date(2026, 11, 20): 79.24,
    date(2026, 11, 23): 87.71,
    date(2026, 11, 24): 77.95,
}


def _yahoo(monkeypatch, days, closes, today=date(2026, 11, 25)):
    df = pd.DataFrame(
        {"Close": closes}, index=pd.DatetimeIndex([pd.Timestamp(d, tz=ET) for d in days])
    )

    class FakeTicker:
        def history(self, start=None, end=None, **kwargs):
            return df if end is None else df[[ts.date() < end for ts in df.index]]

    monkeypatch.setattr(
        market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: FakeTicker())})
    )
    monkeypatch.setattr(market, "_et_date", lambda: today)


def _gappy(monkeypatch):
    _yahoo(monkeypatch, ["2026-11-19", "2026-11-20", "2026-11-25"], [94.395, float("nan"), 70.0])


def _official(monkeypatch, answers=OFFICIAL):
    calls = []

    def fake(ticker, start, end):
        calls.append((ticker, start, end))
        return answers

    monkeypatch.setattr(market, "_nasdaq_closes", fake)
    return calls


def test_get_history_fills_nan_and_missing_sessions(monkeypatch):
    _gappy(monkeypatch)
    _official(monkeypatch)
    df = market.get_history("SNDK", date(2026, 11, 19), date(2026, 11, 25))
    assert [d.date().day for d in df.index] == [19, 20, 23, 24, 25]
    assert list(df["Close"]) == [94.395, 79.24, 87.71, 77.95, 70.0]


@pytest.mark.parametrize(
    "day, close", [(20, 79.24), (22, 79.24), (23, 87.71), (24, 77.95)]
)
def test_close_price_on_or_before(monkeypatch, day, close):
    _gappy(monkeypatch)
    _official(monkeypatch)
    assert market.close_price_on_or_before("SNDK", date(2026, 11, day)) == close


def test_today_is_never_filled_and_a_complete_history_makes_no_call(monkeypatch):
    _yahoo(monkeypatch, ["2026-11-23", "2026-11-24"], [87.71, 77.95])
    calls = _official(monkeypatch)
    market.get_history("SNDK", date(2026, 11, 23), date(2026, 11, 25))
    assert calls == []


def test_a_holiday_is_looked_up_once(monkeypatch):
    # Thanksgiving Thu 11-26: no bar, and Nasdaq has the days around it but not that one
    _yahoo(monkeypatch, ["2026-11-25", "2026-11-27"], [70.0, 71.0], today=date(2026, 11, 30))
    calls = _official(monkeypatch, {date(2026, 11, 25): 70.0, date(2026, 11, 27): 71.0})
    for _ in range(2):
        df = market.get_history("SNDK", date(2026, 11, 25), date(2026, 11, 27))
    assert len(df) == 2 and len(calls) == 1


def test_gap_stays_when_nasdaq_cannot_answer(monkeypatch):
    _gappy(monkeypatch)
    assert market.close_price_on_or_before("SNDK", date(2026, 11, 24)) == 94.395


def test_nasdaq_closes_parses_rows_and_tries_etf(monkeypatch):
    seen = []

    def fake(req, timeout=None):
        seen.append(req.full_url)
        if "assetclass=stocks" in req.full_url:
            return io.BytesIO(b'{"data": null}')
        rows = [{"date": "11/24/2026", "close": "$1,077.95"}, {"date": "11/23/2026", "close": "N/A"}]
        return io.BytesIO(json.dumps({"data": {"tradesTable": {"rows": rows}}}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert _REAL_NASDAQ("SPY", date(2026, 11, 23), date(2026, 11, 24)) == {date(2026, 11, 24): 1077.95}
    assert len(seen) == 2


def test_value_series_uses_the_official_closes(monkeypatch):
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False, future=True)()
    p = service.create_portfolio(session, "gaps", 10_000)
    service.execute_trade(
        session, p, "SNDK", TradeSide.BUY, 8, price=100.0,
        executed_at=datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc),
    )
    _gappy(monkeypatch)
    _official(monkeypatch)
    series = perf.value_series(p, date(2026, 11, 19), date(2026, 11, 24), tz=timezone.utc)
    cash = 10_000 - 800
    closes = [94.395, 79.24, 79.24, 79.24, 87.71, 77.95]
    assert [s["value"] for s in series] == pytest.approx([cash + 8 * c for c in closes])
    session.close()

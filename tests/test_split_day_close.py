"""A split date's daily bar must not be priced at the pre-split close.

Yahoo's bar for a split date is a placeholder (Close=NaN, Volume=0, Stock Splits>0). Every
``dropna()`` over the history erased it, so on SNDK's 8-for-1 (effective Fri 2026-11-20) the
performance history valued Bold and Rocket's shares at Nov 19's 94.39 for Nov 20-22 instead of
the real 79.24. Earlier closes are already split-adjusted by Yahoo, so only the placeholder
needs a real value. No network: urlopen and yfinance are stubbed.
"""
from __future__ import annotations

import io
import json
import urllib.request
from datetime import date, datetime, timezone

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent.data import market
from stock_agent.db.models import Base, TradeSide
from stock_agent.portfolio import performance as perf
from stock_agent.portfolio import service

ET = "America/New_York"
PRE, SPLIT, POST = "2026-11-19", "2026-11-20", "2026-11-23"
PRE_CLOSE, SPLIT_CLOSE, POST_CLOSE = 94.39, 79.24, 87.71


def _split_week(close_on_split=float("nan")):
    index = pd.DatetimeIndex([pd.Timestamp(d, tz=ET) for d in (PRE, SPLIT, POST)])
    return pd.DataFrame(
        {
            "Close": [PRE_CLOSE, close_on_split, POST_CLOSE],
            "Volume": [119852712, 0, 112706160],
            "Stock Splits": [0.0, 8.0, 0.0],
        },
        index=index,
    )


def _yahoo(monkeypatch, df):
    class FakeTicker:
        def history(self, start=None, end=None, **kwargs):
            # yfinance's ``end`` is exclusive
            return df if end is None else df[[ts.date() < end for ts in df.index]]

    monkeypatch.setattr(
        market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: FakeTicker())})
    )


@pytest.fixture
def real_close(monkeypatch):
    """The split date's real close, as the chart-meta lookup would answer."""
    calls = []

    def fake(ticker, day):
        calls.append((ticker, day))
        return SPLIT_CLOSE

    monkeypatch.setattr(market, "_split_day_close", fake)
    return calls


def _chart(timestamps, prev):
    body = {"chart": {"result": [{"timestamp": timestamps, "meta": {"chartPreviousClose": prev}}]}}
    return io.BytesIO(json.dumps(body).encode())


def test_split_day_close_asks_for_a_range_that_starts_the_day_after(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        return _chart([1795000000], SPLIT_CLOSE)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert market._split_day_close("SNDK", date(2026, 11, 20)) == SPLIT_CLOSE
    # a range starting ON the split date answers with the session before it (94.39)
    first = int(datetime(2026, 11, 21, tzinfo=market.MARKET_TZ).timestamp())
    assert f"period1={first}" in seen[0] and "interval=1d" in seen[0]


def test_split_day_close_is_unknown_without_a_later_bar_or_on_error(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _chart([], PRE_CLOSE))
    assert market._split_day_close("SNDK", date(2026, 11, 20)) is None

    def boom(req, timeout=None):
        raise OSError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert market._split_day_close("SNDK", date(2026, 11, 20)) is None


def test_get_history_fills_only_the_split_placeholder(monkeypatch, real_close):
    _yahoo(monkeypatch, _split_week())

    df = market.get_history("SNDK", date(2026, 11, 19), date(2026, 11, 23))

    assert list(df["Close"]) == [PRE_CLOSE, SPLIT_CLOSE, POST_CLOSE]
    assert real_close == [("SNDK", date(2026, 11, 20))]


def test_a_nan_that_is_not_a_split_date_is_left_alone(monkeypatch, real_close):
    df = _split_week()
    df["Stock Splits"] = 0.0  # rate-limit NaN: no split flag, so no lookup and no guess
    _yahoo(monkeypatch, df)

    out = market.get_history("SNDK", date(2026, 11, 19), date(2026, 11, 23))

    assert out["Close"].isna().tolist() == [False, True, False]
    assert real_close == []


def test_close_price_on_or_before_prices_the_split_weekend_at_the_real_close(monkeypatch, real_close):
    _yahoo(monkeypatch, _split_week())

    assert market.close_price_on_or_before("SNDK", date(2026, 11, 20)) == SPLIT_CLOSE
    assert market.close_price_on_or_before("SNDK", date(2026, 11, 22)) == SPLIT_CLOSE
    assert market.close_price_on_or_before("SNDK", date(2026, 11, 19)) == pytest.approx(PRE_CLOSE)


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, expire_on_commit=False, future=True)()
    try:
        yield s
    finally:
        s.close()


def test_value_series_does_not_fall_back_to_the_pre_split_close(session, monkeypatch, real_close):
    p = service.create_portfolio(session, "split", 10_000)
    service.execute_trade(
        session, p, "SNDK", TradeSide.BUY, 8, price=100.0,
        executed_at=datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc),
    )
    _yahoo(monkeypatch, _split_week())

    series = perf.value_series(p, date(2026, 11, 19), date(2026, 11, 23), tz=timezone.utc)
    values = {s["date"]: s["value"] for s in series}

    cash = 10_000 - 8 * 100.0
    assert values["2026-11-19"] == pytest.approx(cash + 8 * PRE_CLOSE)
    for day in ("2026-11-20", "2026-11-21", "2026-11-22"):
        assert values[day] == pytest.approx(cash + 8 * SPLIT_CLOSE)
    assert values["2026-11-23"] == pytest.approx(cash + 8 * POST_CLOSE)

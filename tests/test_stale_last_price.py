"""A quote must not be marked at a weeks-old close when Yahoo's recent daily bars are NaN.

SNDK 2026-11-25 pre-market: bars were Nov 19 94.39, then NaN for Nov 20 (split), 23 and 24.
dropna() left 94.39 as the "last price", so Rocket (56 sh) and Bold (8 sh) were marked $921 /
$132 too high. The true last regular-session price (Nov 24 close) is 77.95. No network.
"""
from __future__ import annotations

import io
import json
import urllib.request
from datetime import date, datetime

import pandas as pd

from stock_agent.data import market

ET = "America/New_York"
WED = date(2026, 11, 25)  # pre-market: today's bar does not exist yet


def _bars(days, closes):
    index = pd.DatetimeIndex([pd.Timestamp(d, tz=ET) for d in days])
    return pd.DataFrame({"Close": closes}, index=index)


class _Ticker:
    fast_info: dict = {}

    def __init__(self, hist):
        self._hist = hist

    def history(self, *a, **k):
        return self._hist

    def get_info(self):
        return {"shortName": "Sandisk", "currency": "USD"}


def _setup(monkeypatch, hist, today=WED):
    monkeypatch.setattr(market, "_finnhub_quote", lambda _t: None)
    monkeypatch.setattr(market, "_et_date", lambda: today)
    ticker = _Ticker(hist)
    monkeypatch.setattr(market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: ticker)}))


def _chart(monkeypatch, price, at, calls=None):
    def fake(req, timeout=None):
        if calls is not None:
            calls.append(req.full_url)
        body = {"chart": {"result": [{"meta": {
            "regularMarketPrice": price,
            "regularMarketTime": int(datetime(*at, tzinfo=market.MARKET_TZ).timestamp()),
        }}]}}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)


STALE = _bars(["2026-11-19", "2026-11-20"], [94.39, float("nan")])


def test_stale_daily_bars_are_replaced_by_the_last_regular_session_price(monkeypatch):
    _setup(monkeypatch, STALE)
    _chart(monkeypatch, 77.95, (2026, 11, 24, 16, 0))
    q = market.get_quote("SNDK")
    assert q.price == 77.95
    assert q.as_of.date() == date(2026, 11, 24)


def test_chart_answer_not_newer_than_the_bar_is_ignored(monkeypatch):
    _setup(monkeypatch, STALE)
    _chart(monkeypatch, 80.0, (2026, 11, 19, 16, 0))
    assert market.get_quote("SNDK").price == 94.39


def test_chart_failure_keeps_the_old_behaviour(monkeypatch):
    _setup(monkeypatch, STALE)

    def boom(req, timeout=None):
        raise OSError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert market.get_quote("SNDK").price == 94.39


def test_a_current_daily_bar_never_calls_the_chart(monkeypatch):
    # Wed pre-market with Tuesday's bar present: nothing is stale
    _setup(monkeypatch, _bars(["2026-11-23", "2026-11-24"], [87.71, 77.95]))
    calls = []
    _chart(monkeypatch, 1.0, (2026, 11, 24, 16, 0), calls)
    assert market.get_quote("SNDK").price == 77.95
    assert calls == []

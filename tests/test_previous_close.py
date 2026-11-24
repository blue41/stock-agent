"""The day baseline must be the *previous session's* close, never two back.

Mon 2026-10-19 the dashboard served previous_close = Thursday Oct 15 (CBRS
142.17 instead of Friday's 127.21, SPY -0.67% instead of +0.42%), so every
fund's post-close wrap reported a two-day move. Two independent off-by-one
sessions caused it, and both are covered here:

* ``ops/monitor_snapshot.py`` asked Yahoo for ``range=2d``, whose
  ``meta.chartPreviousClose`` is the close *before the first bar in the range*.
* ``market.get_quote`` took ``closes.iloc[-2]``, which is the session before
  last whenever today's bar does not exist yet (pre-market).

No network: urlopen and yfinance are stubbed and the market date is injected.
"""
from __future__ import annotations

import importlib.util
import io
import json
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from stock_agent.data import market

# conftest stubs market._bar_previous_close for every test; keep the real one for the split-day test
_REAL_BAR_PREVIOUS_CLOSE = market._bar_previous_close

ET = "America/New_York"
THU, FRI, MON = "2026-10-15", "2026-10-16", "2026-10-19"
THU_CLOSE, FRI_CLOSE, MON_PRICE = 142.17, 127.21, 120.66
MONDAY = date(2026, 10, 19)


# --- ops/monitor_snapshot.py: the Yahoo chart range -------------------------
# ops/ is a script directory, not a package; load the file by path.
def _load_monitor_snapshot():
    path = Path(__file__).resolve().parent.parent / "ops" / "monitor_snapshot.py"
    spec = importlib.util.spec_from_file_location("ops_monitor_snapshot", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def monitor(monkeypatch):
    mod = _load_monitor_snapshot()
    mod._quote_cache.clear()
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    return mod


def test_monitor_snapshot_asks_for_one_day_of_bars(monitor, monkeypatch):
    """range=2d puts chartPreviousClose two sessions back; range=1d is right."""
    seen = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        seen.append(url)
        # Yahoo's chartPreviousClose is the close before the range's first bar:
        # with range=2d (Fri + Mon) that is Thursday, with range=1d it is Friday.
        prev = THU_CLOSE if "range=2d" in url else FRI_CLOSE
        body = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": MON_PRICE,
                            "chartPreviousClose": prev,
                            "previousClose": prev,
                        }
                    }
                ]
            }
        }
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(monitor.urllib.request, "urlopen", fake_urlopen)

    quotes = monitor.fetch_quotes(["CBRS"])

    assert len(seen) == 1
    assert "range=1d" in seen[0] and "range=2d" not in seen[0]
    assert quotes["CBRS"]["prev_close"] == FRI_CLOSE
    assert quotes["CBRS"]["last"] == MON_PRICE


# --- market.get_quote: the daily-history baseline ---------------------------
def _closes(days, values):
    index = pd.DatetimeIndex([pd.Timestamp(d, tz=ET) for d in days])
    return pd.DataFrame({"Close": values}, index=index)


class FakeFastInfo:
    """yfinance FastInfo only matches camelCase keys in get()."""

    _VALUES = {
        "lastPrice": MON_PRICE,
        "previousClose": FRI_CLOSE,
        "regularMarketPreviousClose": FRI_CLOSE,
        "currency": "USD",
    }

    def keys(self):
        return list(self._VALUES)

    def get(self, key, default=None):
        return self._VALUES.get(key, default) if key in self.keys() else default


class FakeTicker:
    def __init__(self, hist, fast_info=None, hist_error=None):
        self._hist = hist
        self._hist_error = hist_error
        self.fast_info = fast_info if fast_info is not None else FakeFastInfo()

    def history(self, *args, **kwargs):
        if self._hist_error is not None:
            raise self._hist_error
        return self._hist

    def get_info(self):
        return {"shortName": "Test Co", "currency": "USD"}


@pytest.fixture
def yahoo(monkeypatch):
    """Point get_quote at a fake yfinance with Monday as the market date."""

    def install(ticker):
        monkeypatch.setattr(market, "_finnhub_quote", lambda _t: None)
        monkeypatch.setattr(market, "_et_date", lambda: MONDAY)
        monkeypatch.setattr(
            market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: ticker)})
        )

    return install


def test_close_before_skips_todays_bar_and_ignores_older_sessions():
    closes = _closes([THU, FRI, MON], [THU_CLOSE, FRI_CLOSE, MON_PRICE])["Close"]
    assert market._close_before(closes, MONDAY) == FRI_CLOSE
    # Only one session on file and it is today's: there is no baseline to serve.
    assert market._close_before(closes.tail(1), MONDAY) is None


def test_previous_close_is_friday_when_mondays_bar_is_missing(yahoo):
    """Pre-market Monday: the last bar IS Friday, so iloc[-2] would be Thursday."""
    yahoo(FakeTicker(_closes([THU, FRI], [THU_CLOSE, FRI_CLOSE])))

    q = market.get_quote("CBRS")

    assert q.previous_close == FRI_CLOSE
    assert q.price == FRI_CLOSE  # nothing newer has traded yet


def test_previous_close_is_friday_once_mondays_bar_exists(yahoo):
    yahoo(FakeTicker(_closes([THU, FRI, MON], [THU_CLOSE, FRI_CLOSE, MON_PRICE])))

    q = market.get_quote("CBRS")

    assert q.previous_close == FRI_CLOSE
    assert q.price == MON_PRICE
    assert round(q.change_pct, 2) == -5.15


def test_fast_info_answers_only_camelcase_keys(yahoo):
    """With history unavailable, the camelCase fast_info lookup must still work.

    ``fast_info.get("last_price")`` silently returns None -- FastInfo.get()
    matches keys(), which are camelCase -- which is why this fallback used to
    be dead code.
    """
    fi = FakeFastInfo()
    assert fi.get("last_price") is None and fi.get("previous_close") is None

    yahoo(FakeTicker(None, fast_info=fi, hist_error=RuntimeError("rate limited")))

    q = market.get_quote("CBRS")

    assert q.price == MON_PRICE
    assert q.previous_close == FRI_CLOSE


def test_market_data_error_when_neither_source_answers(yahoo):
    empty = FakeFastInfo()
    empty._VALUES = {}
    yahoo(FakeTicker(None, fast_info=empty, hist_error=RuntimeError("rate limited")))

    with pytest.raises(market.MarketDataError):
        market.get_quote("CBRS")


# --- 2026-10-23: day baseline pinned from the daily bar (Rocket CONFIG SUGGESTION (i)) ---

def _fresh_pins(monkeypatch, tmp_path):
    from stock_agent.data import market
    monkeypatch.setattr(market, "_PIN_PATH", str(tmp_path / "pins.json"))
    monkeypatch.setattr(market, "_PIN", {})
    monkeypatch.setattr(market, "_PIN_DAY", None)
    market._PIN_UNVERIFIED.clear()
    return market


def test_pin_prefers_daily_bar_over_stale_observed(monkeypatch, tmp_path):
    market = _fresh_pins(monkeypatch, tmp_path)
    monkeypatch.setattr(market, "_bar_previous_close", lambda t: 1260.93)
    assert market.pinned_previous_close("SNDK", 1378.22) == 1260.93
    # later calls serve the pin, even with a different observed value
    assert market.pinned_previous_close("SNDK", 999.0) == 1260.93


def test_pin_falls_back_to_observed_then_upgrades_when_bar_answers(monkeypatch, tmp_path):
    market = _fresh_pins(monkeypatch, tmp_path)
    answers = {"v": None}
    monkeypatch.setattr(market, "_bar_previous_close", lambda t: answers["v"])
    assert market.pinned_previous_close("VLO", 436.75) == 436.75
    assert "VLO" in market._PIN_UNVERIFIED
    answers["v"] = 426.28
    market._PIN_UNVERIFIED["VLO"] = float("-inf")  # retry window elapsed
    assert market.pinned_previous_close("VLO", 436.75) == 426.28
    assert "VLO" not in market._PIN_UNVERIFIED


def test_pins_from_an_old_file_are_rechecked(monkeypatch, tmp_path):
    import json
    market = _fresh_pins(monkeypatch, tmp_path)
    day = market._et_today()
    (tmp_path / "pins.json").write_text(json.dumps({"day": day, "pins": {"CLS": 304.61}}))
    monkeypatch.setattr(market, "_bar_previous_close", lambda t: 269.01)
    assert market.pinned_previous_close("CLS", 304.61) == 269.01


# --- 2026-11-23: a split date's daily bar is a NaN placeholder (SNDK 8-for-1, Nov 20) ---
# Yahoo already restates earlier closes (Nov 19 = 755.16 / 8 = 94.39), so nothing needs
# dividing; the bug was dropna() erasing the split date, which made Nov 19 look like the
# previous session on Mon Nov 23 (true previous close 79.24).
PRE_SPLIT, SPLIT_DAY, AFTER_SPLIT = "2026-11-19", "2026-11-20", "2026-11-23"


def _split_week_yahoo(monkeypatch, fast_info=None):
    hist = _closes([PRE_SPLIT, SPLIT_DAY, AFTER_SPLIT], [94.39, float("nan"), 87.71])
    monkeypatch.setattr(market, "_finnhub_quote", lambda _t: None)
    monkeypatch.setattr(market, "_et_date", lambda: date(2026, 11, 23))
    ticker = FakeTicker(hist, fast_info=fast_info)
    monkeypatch.setattr(market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: ticker)}))
    monkeypatch.setattr(market, "_chart_previous_close", lambda _t, _d: None)  # no 2nd source


def test_nan_split_day_bar_is_unknown_not_the_session_before(monkeypatch):
    _split_week_yahoo(monkeypatch)
    assert _REAL_BAR_PREVIOUS_CLOSE("SNDK") is None


def test_get_quote_does_not_serve_the_pre_split_close_as_previous_close(monkeypatch):
    empty = FakeFastInfo()
    empty._VALUES = {}
    _split_week_yahoo(monkeypatch, fast_info=empty)
    q = market.get_quote("SNDK")
    assert q.price == 87.71
    assert q.previous_close is None  # unknown beats 94.39


def test_bar_previous_close_still_answers_for_ordinary_sessions(monkeypatch):
    hist = _closes([THU, FRI, MON], [THU_CLOSE, FRI_CLOSE, MON_PRICE])
    monkeypatch.setattr(market, "_et_date", lambda: MONDAY)
    ticker = FakeTicker(hist)
    monkeypatch.setattr(market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: ticker)}))
    assert _REAL_BAR_PREVIOUS_CLOSE("CBRS") == FRI_CLOSE


# --- 2026-11-24: Yahoo dropped SNDK's Nov 23 bar entirely; the daily bars were
# Nov 19 94.39, Nov 20 NaN (split), Nov 24 (today) -> no previous close at all. A second
# Yahoo source (chart API) must answer, but never off-by-one-session pre-market.
TUE = date(2026, 11, 24)


def _gap_yahoo(monkeypatch, today=TUE):
    hist = _closes([PRE_SPLIT, SPLIT_DAY, "2026-11-24"], [94.39, float("nan"), 79.23])
    monkeypatch.setattr(market, "_et_date", lambda: today)
    ticker = FakeTicker(hist)
    monkeypatch.setattr(market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: ticker)}))


def _chart_urlopen(monkeypatch, bar_days, prev=87.71, seen=None):
    from datetime import datetime

    def fake(req, timeout=None):
        if seen is not None:
            seen.append(req.full_url)
        ts = [int(datetime(d.year, d.month, d.day, 10, tzinfo=market.MARKET_TZ).timestamp()) for d in bar_days]
        body = {"chart": {"result": [{"timestamp": ts, "meta": {"chartPreviousClose": prev}}]}}
        return io.BytesIO(json.dumps(body).encode())

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake)


def test_missing_session_falls_back_to_the_chart_previous_close(monkeypatch):
    _gap_yahoo(monkeypatch)
    seen = []
    _chart_urlopen(monkeypatch, [TUE], seen=seen)
    assert _REAL_BAR_PREVIOUS_CLOSE("SNDK") == 87.71
    # the range starts at today's ET midnight, so chartPreviousClose is the close before today
    first = int(datetime(2026, 11, 24, tzinfo=market.MARKET_TZ).timestamp())
    assert f"period1={first}" in seen[0]


def test_chart_fallback_is_unknown_without_todays_bar(monkeypatch):
    """Pre-market the range is empty and Yahoo may answer with the prior session: unknown."""
    _gap_yahoo(monkeypatch)
    _chart_urlopen(monkeypatch, [], prev=94.39)
    assert _REAL_BAR_PREVIOUS_CLOSE("SNDK") is None


def test_chart_fallback_failure_is_unknown(monkeypatch):
    _gap_yahoo(monkeypatch)
    import urllib.request

    def boom(req, timeout=None):
        raise OSError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert _REAL_BAR_PREVIOUS_CLOSE("SNDK") is None


def test_ordinary_previous_session_does_not_call_the_chart(monkeypatch):
    hist = _closes([THU, FRI, MON], [THU_CLOSE, FRI_CLOSE, MON_PRICE])
    monkeypatch.setattr(market, "_et_date", lambda: MONDAY)
    ticker = FakeTicker(hist)
    monkeypatch.setattr(market, "_yf", lambda: type("yf", (), {"Ticker": staticmethod(lambda _t: ticker)}))

    def no_call(_t, _d):
        raise AssertionError("chart must not be asked when the previous weekday's bar is there")

    monkeypatch.setattr(market, "_chart_previous_close", no_call)
    assert _REAL_BAR_PREVIOUS_CLOSE("CBRS") == FRI_CLOSE

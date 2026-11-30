"""Real market data via yfinance.

Works for any market yfinance supports (US tickers like ``AAPL`` plus suffixed
international symbols like ``SHOP.TO`` or ``7203.T``). Prices are real but may be
delayed; this is a research/simulation tool, not a trading terminal.

yfinance is imported lazily so the rest of the package (DB, models) can be used
and tested without a network dependency installed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time as dtime
import os
from functools import lru_cache
from zoneinfo import ZoneInfo

# US market hours are always US Eastern, independent of the user's display
# timezone (STOCK_AGENT_TZ).
MARKET_TZ = ZoneInfo("America/New_York")
_ET = MARKET_TZ  # backwards-compatible alias


# NYSE full-day closures and 1:00 PM ET early closes, 2026-2027.
# Source: NYSE "Holidays & Trading Hours" (https://www.nyse.com/markets/hours-calendars).
# Hardcoded because no exchange-calendar package is a dependency; years outside
# this table fall back to plain Mon-Fri hours, so extend it before 2028.
_NYSE_HOLIDAYS = frozenset(
    {
        date(2026, 1, 1),    # New Year's Day
        date(2026, 1, 19),   # Martin Luther King Jr. Day
        date(2026, 2, 16),   # Washington's Birthday
        date(2026, 4, 3),    # Good Friday
        date(2026, 5, 25),   # Memorial Day
        date(2026, 6, 19),   # Juneteenth
        date(2026, 7, 3),    # Independence Day (observed)
        date(2026, 9, 7),    # Labor Day
        date(2026, 11, 26),  # Thanksgiving
        date(2026, 12, 25),  # Christmas
        date(2027, 1, 1),    # New Year's Day
        date(2027, 1, 18),   # Martin Luther King Jr. Day
        date(2027, 2, 15),   # Washington's Birthday
        date(2027, 3, 26),   # Good Friday
        date(2027, 5, 31),   # Memorial Day
        date(2027, 6, 18),   # Juneteenth (observed)
        date(2027, 7, 5),    # Independence Day (observed)
        date(2027, 9, 6),    # Labor Day
        date(2027, 11, 25),  # Thanksgiving
        date(2027, 12, 24),  # Christmas (observed)
    }
)
_NYSE_EARLY_CLOSES = frozenset(
    {
        date(2026, 11, 27),  # day after Thanksgiving
        date(2026, 12, 24),  # Christmas Eve
        date(2027, 11, 26),  # day after Thanksgiving
    }
)
_EARLY_CLOSE = dtime(13, 0)


def is_us_market_open(now: datetime | None = None) -> bool:
    """Mon-Fri 9:30-16:00 ET, minus NYSE holidays; 13:00 close on early-close days."""
    now = (now or datetime.now(MARKET_TZ)).astimezone(MARKET_TZ)
    day = now.date()
    if now.weekday() >= 5 or day in _NYSE_HOLIDAYS:
        return False
    close = _EARLY_CLOSE if day in _NYSE_EARLY_CLOSES else dtime(16, 0)
    return dtime(9, 30) <= now.time() < close


class MarketDataError(RuntimeError):
    """Raised when market data cannot be retrieved for a symbol."""


@dataclass
class Quote:
    ticker: str
    price: float
    currency: str | None
    name: str | None
    previous_close: float | None
    as_of: datetime | None

    @property
    def change(self) -> float | None:
        if self.previous_close is None:
            return None
        return self.price - self.previous_close

    @property
    def change_pct(self) -> float | None:
        if not self.previous_close:
            return None
        return (self.price - self.previous_close) / self.previous_close * 100


@lru_cache(maxsize=1)
def _yf():
    try:
        import yfinance as yf  # noqa: WPS433 (lazy import by design)
    except ImportError as exc:  # pragma: no cover
        raise MarketDataError(
            "yfinance is not installed. Run: pip install -e ."
        ) from exc
    return yf


# Company names change ~never; cache them so fast quote paths skip the slow
# yfinance .get_info() call.
_name_cache: dict[str, tuple[str | None, str | None]] = {}


def _finnhub_quote(ticker: str) -> Quote | None:
    """Real-time US quote via Finnhub, when FINNHUB_API_KEY is set.

    Returns None (→ fall back to Yahoo) for non-US symbols (suffixed tickers),
    unknown symbols, or any failure.
    """
    import json
    import os
    import urllib.parse
    import urllib.request

    token = os.getenv("FINNHUB_API_KEY")
    # Skip non-US suffixed symbols (SHOP.TO, 7203.T…) and indices (^VIX,
    # ^GSPC…) — Finnhub's quote endpoint serves neither; don't waste the call.
    if not token or "." in ticker or ticker.startswith("^"):
        return None
    url = (
        "https://finnhub.io/api/v1/quote?symbol="
        f"{urllib.parse.quote(ticker)}&token={urllib.parse.quote(token)}"
    )
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            d = json.load(r)
        # _as_float: json.load parses a bare NaN into float("nan"), which is
        # truthy — without this it would pass the check below and poison the
        # quote cache (REST responses reject NaN with a 500).
        price, prev = _as_float(d.get("c")), _as_float(d.get("pc"))
        if not price:  # Finnhub returns 0 for unknown symbols
            return None
        name, currency = _name_cache.get(ticker, (None, None))
        if ticker not in _name_cache:
            try:
                info = _yf().Ticker(ticker).get_info()
                name = info.get("shortName") or info.get("longName")
                currency = info.get("currency")
            except Exception:
                pass
            _name_cache[ticker] = (name, currency)
        return Quote(
            ticker=ticker,
            price=price,
            currency=currency or "USD",
            name=name,
            previous_close=prev if prev else None,
            as_of=None,
        )
    except Exception:
        return None


def _close_before(closes, today: date) -> float | None:
    """The last close in ``closes`` dated strictly before ``today``.

    ``closes`` is a pandas Series of daily closes indexed by timestamp. Taking
    ``iloc[-2]`` instead is an off-by-one-session bug whenever the frame has no
    bar for today -- pre-market, or any time Yahoo has not published the
    current session yet -- because then the *last* bar already is the previous
    session and ``[-2]`` is two sessions back. (Monday 2026-10-19: the day
    baseline came out as Thursday's close, so every fund reported a two-day
    move.) Pure function of the series + the day so it is testable offline.
    """
    return _last_bar_before(closes, today)[1]


def _last_bar_before(closes, today: date) -> tuple[date | None, float | None]:
    """(date, close) of the last bar strictly before ``today``; (None, None) if there is none."""
    for ts, value in zip(closes.index[::-1], closes.values[::-1]):
        day = ts.date() if hasattr(ts, "date") else ts
        if day < today:
            return day, _as_float(value)
    return None, None


def _et_date() -> date:
    """Today's calendar date in market (US Eastern) terms."""
    return datetime.now(MARKET_TZ).date()


def get_quote(ticker: str) -> Quote:
    """Latest available price for a symbol.

    Provider order: Finnhub (real-time, US, needs FINNHUB_API_KEY) → Yahoo.
    """
    ticker = ticker.strip().upper()

    quote = _finnhub_quote(ticker)
    if quote is not None:
        return quote

    yf = _yf()
    t = yf.Ticker(ticker)

    price: float | None = None
    prev_close: float | None = None
    currency: str | None = None
    name: str | None = None
    as_of: datetime | None = None

    # Daily history is the primary source: it is one request and, unlike
    # fast_info, it carries the session dates the previous close has to be
    # measured against. (fast_info's own regularMarketPreviousClose is a bare
    # iloc[-2] over daily bars inside yfinance -- the same off-by-one.)
    hist = None
    hist_error: Exception | None = None
    try:
        hist = t.history(period="5d")
    except Exception as exc:  # yfinance raises raw errors (e.g. rate limits)
        hist_error = exc
    closes = hist["Close"].dropna() if hist is not None and not hist.empty else None
    if closes is not None and not closes.empty:
        price = _as_float(closes.iloc[-1])
        # the raw series, not ``closes``: a NaN bar before today is an unknown close, not a
        # session to skip (see _bar_previous_close)
        prev_close = _close_before(hist["Close"], _et_date())
        as_of = closes.index[-1].to_pydatetime()
        # Yahoo's daily bars after a split can be NaN for sessions that already happened
        # (SNDK: Nov 20, 23 and 24 all NaN), and dropna() then leaves a weeks-old close as the
        # "last" one: SNDK was marked at 94.39 (Nov 19) from Nov 24's close until Nov 25's first
        # bar. When the newest valid bar is older than the previous weekday, ask the chart API
        # for the last regular-session trade and take it if it is newer than that bar.
        last_bar = closes.index[-1].date()
        if last_bar < _prev_weekday(_et_date()):
            fresh = _chart_last_trade(ticker)
            if fresh is not None and fresh[1].date() > last_bar:
                price, as_of = fresh

    if price is None or prev_close is None:
        # fast_info keys are camelCase ("lastPrice", not "last_price"):
        # FastInfo.get() only matches keys(), so a snake_case name silently
        # returns the default and this whole branch used to be dead code.
        try:
            fi = t.fast_info
            price = price if price is not None else _as_float(fi.get("lastPrice"))
            if prev_close is None:
                prev_close = _as_float(
                    fi.get("regularMarketPreviousClose") or fi.get("previousClose")
                )
            currency = currency or fi.get("currency")
        except Exception:
            pass

    if price is None:
        if hist_error is not None:
            raise MarketDataError(
                f"Market data unavailable for '{ticker}' ({hist_error.__class__.__name__})."
            ) from hist_error
        raise MarketDataError(f"No market data found for '{ticker}'.")

    try:
        info = t.get_info()
        name = info.get("shortName") or info.get("longName")
        currency = currency or info.get("currency")
    except Exception:
        pass

    return Quote(
        ticker=ticker,
        price=float(price),
        currency=currency,
        name=name,
        previous_close=prev_close,
        as_of=as_of,
    )


# --- Day baseline pin (2026-10-16) -------------------------------------------
# previous_close came from whichever provider answered (Finnhub pc, else Yahoo fast_info),
# per ticker per call, so the day-P/L baseline could flip between calls. Pin the first
# value seen for each ticker on each ET trading day and serve the pin for the rest of it.
_PIN_PATH = os.environ.get(
    "STOCK_AGENT_DAY_PIN", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", ".day_baseline.json"))
_PIN: dict[str, float] = {}
_PIN_DAY: str | None = None
_PIN_UNVERIFIED: dict[str, float] = {}  # ticker -> monotonic time of the last bar attempt


def _et_today() -> str:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def _pin_load(day: str) -> None:
    global _PIN, _PIN_DAY
    if _PIN_DAY == day:
        return
    _PIN, _PIN_DAY = {}, day
    _PIN_UNVERIFIED.clear()
    try:
        import json
        with open(_PIN_PATH) as f:
            saved = json.load(f)
        if saved.get("day") == day:
            _PIN = {k: float(v) for k, v in saved.get("pins", {}).items()}
            # files written before 2026-10-23 carry no verification record: treat every pin
            # as unverified so the first call re-checks it against the daily bar
            unv = saved.get("unverified", list(_PIN)) if "unverified" in saved else list(_PIN)
            for k in unv:
                if k in _PIN:
                    _PIN_UNVERIFIED[k] = float("-inf")
    except Exception:
        pass


# 2026-10-23 (Rocket CONFIG SUGGESTION (i), Ian approved): the first provider answer of the
# day is not trustworthy - on Oct 23 13 of 37 pins (CLS, SNDK, GLW, INTC, NVDA ...) were a
# session stale. The pin now comes from the last DAILY BAR before today; the observed value
# is only a fallback, pinned as UNVERIFIED and replaced once a bar answers.
_PIN_RETRY_SEC = 600


def _chart_previous_close(ticker: str, today: date) -> float | None:
    """The close before ``today``'s session, from Yahoo's chart API (a second source).

    ``chartPreviousClose`` is the close before the first bar of the requested range, so a range
    that starts at today's ET midnight answers with the last close before today -- but ONLY when
    the response holds today's own bar. Without it (pre-market) the range is empty and Yahoo may
    hand back the prior session instead (the Oct 19 off-by-one-session bug), so that is unknown.
    """
    import json
    import urllib.parse
    import urllib.request
    from datetime import timedelta

    first = datetime.combine(today, dtime.min, tzinfo=MARKET_TZ)
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
        f"?period1={int(first.timestamp())}&period2={int((first + timedelta(days=1)).timestamp())}"
        "&interval=1d"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            result = json.load(r)["chart"]["result"][0]
        days = {datetime.fromtimestamp(t, MARKET_TZ).date() for t in result.get("timestamp") or []}
        if today not in days:
            return None
        v = _as_float(result["meta"].get("chartPreviousClose"))
        return v if v is not None and math.isfinite(v) else None
    except Exception:
        return None


def _chart_last_trade(ticker: str) -> tuple[float, datetime] | None:
    """(price, time) of the last regular-session trade, from Yahoo's chart meta, or None.

    ``regularMarketPrice`` is the live price in session and the last regular close outside it,
    and ``regularMarketTime`` dates it, so the caller can tell a fresh answer from a stale one.
    """
    import json
    import urllib.parse
    import urllib.request

    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
        "?range=5d&interval=1d"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            meta = json.load(r)["chart"]["result"][0]["meta"]
        price = _as_float(meta.get("regularMarketPrice"))
        when = meta.get("regularMarketTime")
        if price is None or not math.isfinite(price) or price <= 0 or not when:
            return None
        return price, datetime.fromtimestamp(int(when), MARKET_TZ)
    except Exception:
        return None


def _prev_weekday(today: date) -> date:
    from datetime import timedelta

    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _bar_previous_close(ticker: str) -> float | None:
    """Last daily close strictly before today's ET date (Yahoo history), or None."""
    try:
        hist = _yf().Ticker(ticker).history(period="5d")
        if hist is None or hist.empty:
            return None
        # No dropna(): Yahoo's bar for a split date has Close=NaN (Stock Splits=8, Volume=0).
        # Dropping it made the session BEFORE the split look like "yesterday" (SNDK 2026-11-23:
        # pinned 94.39, the Nov 19 close; the Nov 20 close was 79.24). NaN here means unknown.
        today = _et_date()
        day, v = _last_bar_before(hist["Close"], today)
        v = v if v is not None and math.isfinite(v) else None
        if v is not None and day == _prev_weekday(today):
            return v
        # The bar is NaN, or the previous weekday has no bar (Yahoo dropped SNDK's 2026-11-23 bar
        # entirely, leaving a NaN split placeholder as the last "session"), or it is a holiday.
        # Ask a second Yahoo source; it wins, and the bar stands only if that cannot answer.
        chart = _chart_previous_close(ticker, today)
        return chart if chart is not None else v
    except Exception:
        return None


def _pin_save(day: str) -> None:
    try:
        import json
        tmp = _PIN_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"day": day, "pins": _PIN, "unverified": sorted(_PIN_UNVERIFIED)}, f)
        os.replace(tmp, _PIN_PATH)
    except Exception:
        pass


def pinned_previous_close(ticker: str, observed: float | None) -> float | None:
    import time
    day = _et_today()
    _pin_load(day)
    t = ticker.strip().upper()
    if t in _PIN and t not in _PIN_UNVERIFIED:
        return _PIN[t]
    if t in _PIN and time.monotonic() - _PIN_UNVERIFIED[t] < _PIN_RETRY_SEC:
        return _PIN[t]
    bar = _bar_previous_close(t)
    if bar is not None:
        _PIN[t] = float(bar)
        _PIN_UNVERIFIED.pop(t, None)
    elif t in _PIN:
        _PIN_UNVERIFIED[t] = time.monotonic()
        return _PIN[t]
    elif observed is None or not math.isfinite(observed):
        return observed
    else:
        _PIN[t] = float(observed)
        _PIN_UNVERIFIED[t] = time.monotonic()
    _pin_save(day)
    return _PIN[t]


def get_history(ticker: str, start: date, end: date):
    """Daily OHLCV history in ``[start, end]`` as a pandas DataFrame.

    Returns a DataFrame indexed by date with at least a ``Close`` column.
    """
    ticker = ticker.strip().upper()
    yf = _yf()
    # yfinance treats ``end`` as exclusive; nudge forward by one day.
    from datetime import timedelta

    try:
        df = yf.Ticker(ticker).history(start=start, end=end + timedelta(days=1))
    except Exception as exc:  # rate limits etc. → typed error, not a 500
        raise MarketDataError(
            f"History unavailable for '{ticker}' ({exc.__class__.__name__})."
        ) from exc
    if df.empty:
        raise MarketDataError(
            f"No historical data for '{ticker}' in {start}..{end}."
        )
    return _fill_missing_closes(ticker, df, end)


_NON_SESSIONS: set[tuple[str, date]] = set()  # (ticker, weekday) with no session (holiday)


def _nasdaq_closes(ticker: str, start: date, end: date) -> dict[date, float]:
    """Official daily closes (split-adjusted) from Nasdaq's public history API; {} on failure."""
    import json
    import urllib.parse
    import urllib.request

    for asset in ("stocks", "etf"):
        url = (
            f"https://api.nasdaq.com/api/quote/{urllib.parse.quote(ticker)}/historical"
            f"?assetclass={asset}&fromdate={start.isoformat()}&todate={end.isoformat()}"
            f"&limit={(end - start).days + 1}"
        )
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                rows = json.load(r)["data"]["tradesTable"]["rows"]
            out = {}
            for row in rows:
                v = _as_float(str(row["close"]).replace("$", "").replace(",", ""))
                if v is not None and math.isfinite(v) and v > 0:
                    out[datetime.strptime(row["date"], "%m/%d/%Y").date()] = v
        except Exception:
            continue
        if out:
            return out
    return {}


def _fill_missing_closes(ticker: str, df, end: date):
    """``df`` with the Close of every NaN or absent past weekday taken from Nasdaq.

    Yahoo's daily bars after SNDK's 8-for-1 were NaN (Nov 20) or missing (Nov 23, 24), so
    every ``dropna()`` priced those days at an older close. Today is never filled (its bar is
    live). If Nasdaq cannot answer, the gap stays and callers behave as before.
    """
    from datetime import timedelta

    if df is None or df.empty or any(c in ticker for c in ".^="):  # US listings only
        return df
    have = {ts.date(): ts for ts in df.index}
    today = _et_date()
    day, last = min(have), min(end, today - timedelta(days=1))
    gaps = []
    while day <= last:
        if day.weekday() < 5 and (ticker, day) not in _NON_SESSIONS:
            if day not in have or math.isnan(df.loc[have[day], "Close"]):
                gaps.append(day)
        day += timedelta(days=1)
    if not gaps:
        return df
    # a week either side, so rows around an absent day show it was a holiday
    official = _nasdaq_closes(ticker, gaps[0] - timedelta(days=7), min(today, last + timedelta(days=7)))
    if not official:
        return df
    import pandas as pd

    df = df.copy()
    for day in gaps:
        if day in official:
            ts = have.get(day, pd.Timestamp(day, tz=df.index.tz))
            df.loc[ts, "Close"] = official[day]
        elif day not in have and min(official) < day < max(official):
            _NON_SESSIONS.add((ticker, day))
    return df.sort_index()


def close_price_on_or_before(ticker: str, day: date) -> float | None:
    """The last close at or before ``day`` (handles weekends/holidays)."""
    from datetime import timedelta

    yf = _yf()
    start = day - timedelta(days=7)
    try:
        df = yf.Ticker(ticker).history(start=start, end=day + timedelta(days=1))
    except Exception:
        return None
    if df.empty:
        return None
    closes = _fill_missing_closes(ticker, df, day)["Close"].dropna()
    return _as_float(closes.iloc[-1]) if not closes.empty else None


_FUNDAMENTAL_KEYS = (
    "marketCap",
    "trailingPE",
    "forwardPE",
    "revenueGrowth",
    "profitMargins",
    "dividendYield",
)


def get_fundamentals(ticker: str) -> dict:
    """Key valuation/quality stats from Yahoo Finance. Empty dict on failure."""
    ticker = ticker.strip().upper()
    yf = _yf()
    try:
        info = yf.Ticker(ticker).get_info()
    except Exception:
        return {}
    return {k: info.get(k) for k in _FUNDAMENTAL_KEYS if info.get(k) is not None}


def _as_float(value) -> float | None:
    """Coerce to float, treating None and non-finite values as missing.

    Yahoo hands back NaN prices when it rate-limits us; NaN is not None, so
    letting it through silently poisons every downstream sum (portfolio value,
    P/L, performance) into NaN — which serializes as null and shows up as "—".
    """
    try:
        if value is None:
            return None
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None

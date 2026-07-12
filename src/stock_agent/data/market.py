"""Real market data via yfinance.

Works for any market yfinance supports (US tickers like ``AAPL`` plus suffixed
international symbols like ``SHOP.TO`` or ``7203.T``). Prices are real but may be
delayed; this is a research/simulation tool, not a trading terminal.

yfinance is imported lazily so the rest of the package (DB, models) can be used
and tested without a network dependency installed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache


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


def get_quote(ticker: str) -> Quote:
    """Latest available price for a symbol."""
    ticker = ticker.strip().upper()
    yf = _yf()
    t = yf.Ticker(ticker)

    price: float | None = None
    prev_close: float | None = None
    currency: str | None = None
    name: str | None = None
    as_of: datetime | None = None

    # fast_info is cheap and reliable for price; .info is richer but heavier.
    try:
        fi = t.fast_info
        price = _as_float(fi.get("last_price"))
        prev_close = _as_float(fi.get("previous_close"))
        currency = fi.get("currency")
    except Exception:
        pass

    if price is None:
        # Fall back to the most recent close from history.
        hist = t.history(period="5d")
        if hist.empty:
            raise MarketDataError(f"No market data found for '{ticker}'.")
        price = float(hist["Close"].iloc[-1])
        if len(hist) >= 2:
            prev_close = float(hist["Close"].iloc[-2])
        as_of = hist.index[-1].to_pydatetime()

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


def get_history(ticker: str, start: date, end: date):
    """Daily OHLCV history in ``[start, end]`` as a pandas DataFrame.

    Returns a DataFrame indexed by date with at least a ``Close`` column.
    """
    ticker = ticker.strip().upper()
    yf = _yf()
    # yfinance treats ``end`` as exclusive; nudge forward by one day.
    from datetime import timedelta

    df = yf.Ticker(ticker).history(start=start, end=end + timedelta(days=1))
    if df.empty:
        raise MarketDataError(
            f"No historical data for '{ticker}' in {start}..{end}."
        )
    return df


def close_price_on_or_before(ticker: str, day: date) -> float | None:
    """The last close at or before ``day`` (handles weekends/holidays)."""
    from datetime import timedelta

    yf = _yf()
    start = day - timedelta(days=7)
    df = yf.Ticker(ticker).history(start=start, end=day + timedelta(days=1))
    if df.empty:
        return None
    return float(df["Close"].iloc[-1])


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
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None

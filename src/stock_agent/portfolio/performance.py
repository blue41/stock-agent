"""Windowed performance: gain/loss over any custom date range.

Reconstructs portfolio market value at the start and end of the window from the
trade ledger + historical closes, then attributes the change per ticker. Also
accounts for cash flows (deposits/withdrawals via trades) so the reported gain
reflects investment performance, not just balance movement.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo as _tzinfo

from ..data.market import MarketDataError, close_price_on_or_before, get_history
from ..db.models import Portfolio, TradeSide
from .service import cash_balance, positions


@dataclass
class TickerPerformance:
    ticker: str
    start_value: float
    end_value: float
    net_invested: float  # net cash put into this ticker during the window

    @property
    def gain(self) -> float:
        # Value created = ending value - starting value - net new money in.
        return self.end_value - self.start_value - self.net_invested

    @property
    def gain_pct(self) -> float | None:
        base = self.start_value + max(self.net_invested, 0.0)
        if base <= 0:
            return None
        return self.gain / base * 100


@dataclass
class PerformanceReport:
    portfolio: str
    start: date
    end: date
    start_value: float
    end_value: float
    net_cash_flow: float  # net deposits/withdrawals during window (trades net to 0)
    by_ticker: list[TickerPerformance] = field(default_factory=list)

    @property
    def total_gain(self) -> float:
        return self.end_value - self.start_value - self.net_cash_flow

    @property
    def total_gain_pct(self) -> float | None:
        base = self.start_value + max(self.net_cash_flow, 0.0)
        if base <= 0:
            return None
        return self.total_gain / base * 100


def _end_of_day(d: date, tz: _tzinfo | None = None) -> datetime:
    """End of the given calendar day in the reporting timezone (or ``tz``).

    Windows are what a user means by a date: an evening trade in their timezone
    still belongs to that day even if it lands past midnight UTC. Defaults to
    STOCK_AGENT_TZ, falling back to the machine's local zone.
    """
    if tz is None:
        from ..config import load_config

        tz = load_config().tzinfo
    return datetime.combine(d, time.max, tzinfo=tz)


def _portfolio_value_at(portfolio: Portfolio, as_of: datetime, d: date) -> tuple[float, dict[str, float]]:
    """Total value (cash + holdings) at end of day ``d`` and per-ticker values."""
    cash = cash_balance(portfolio, until=as_of)
    per_ticker: dict[str, float] = {}
    for pos in positions(portfolio, until=as_of):
        px = close_price_on_or_before(pos.ticker, d)
        if px is None:
            continue
        per_ticker[pos.ticker] = pos.quantity * px
    holdings_value = sum(per_ticker.values())
    return cash + holdings_value, per_ticker


def value_series(
    portfolio: Portfolio, start: date, end: date, tz: _tzinfo | None = None
) -> list[dict]:
    """Daily total portfolio value (cash + holdings) across the window.

    One history fetch per ticker; holdings are reconstructed from the trade
    ledger per day, priced at the last close on or before that day.
    """
    if end < start:
        raise ValueError("end date must be on or after start date.")

    tickers = sorted({t.ticker for t in portfolio.trades})
    closes: dict[str, dict[date, float]] = {}
    for ticker in tickers:
        try:
            df = get_history(ticker, start - timedelta(days=10), end)
            closes[ticker] = {
                idx.date(): float(v) for idx, v in df["Close"].dropna().items()
            }
        except MarketDataError:
            closes[ticker] = {}

    def close_on_or_before(ticker: str, day: date) -> float | None:
        m = closes.get(ticker, {})
        for back in range(11):
            px = m.get(day - timedelta(days=back))
            if px is not None:
                return px
        return None

    out: list[dict] = []
    day = start
    while day <= end:
        as_of = _end_of_day(day, tz)
        total = cash_balance(portfolio, until=as_of)
        for pos in positions(portfolio, until=as_of):
            px = close_on_or_before(pos.ticker, day)
            if px is not None:
                total += pos.quantity * px
        out.append({"date": day.isoformat(), "value": total})
        day += timedelta(days=1)
    return out


def performance(
    portfolio: Portfolio, start: date, end: date, tz: _tzinfo | None = None
) -> PerformanceReport:
    if end < start:
        raise ValueError("end date must be on or after start date.")

    start_as_of = _end_of_day(start, tz)
    end_as_of = _end_of_day(end, tz)

    start_total, start_by = _portfolio_value_at(portfolio, start_as_of, start)
    end_total, end_by = _portfolio_value_at(portfolio, end_as_of, end)

    # Net cash flows (deposits/withdrawals) inside the window. In this model the
    # only external flow is the initial deposit; trades net to zero cash-wise
    # against holdings, so we track per-ticker net invested for attribution.
    net_invested: dict[str, float] = {}
    net_cash_flow = 0.0
    for trade in portfolio.trades:
        ts = trade.executed_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if not (start_as_of < ts <= end_as_of):
            continue
        signed = trade.quantity * trade.price
        if trade.side is TradeSide.SELL:
            signed = -signed
        net_invested[trade.ticker] = net_invested.get(trade.ticker, 0.0) + signed

    tickers = sorted(set(start_by) | set(end_by) | set(net_invested))
    by_ticker = [
        TickerPerformance(
            ticker=t,
            start_value=start_by.get(t, 0.0),
            end_value=end_by.get(t, 0.0),
            net_invested=net_invested.get(t, 0.0),
        )
        for t in tickers
    ]

    return PerformanceReport(
        portfolio=portfolio.name,
        start=start,
        end=end,
        start_value=start_total,
        end_value=end_total,
        net_cash_flow=net_cash_flow,
        by_ticker=by_ticker,
    )

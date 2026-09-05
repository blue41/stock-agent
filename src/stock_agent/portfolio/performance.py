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

# Index proxy the fund is measured against. Absolute return says little on
# its own — +12% in a +15% tape is underperformance.
DEFAULT_BENCHMARK = "SPY"
TRADING_DAYS_PER_YEAR = 252
# Annualizing a two-week curve produces absurd figures (a +3% fortnight reads
# as +115%/yr), so Calmar and the annualized return need a minimum sample.
MIN_ANNUALIZE_OBS = 20
# Beta/correlation are noise below a handful of paired observations.
MIN_BETA_OBS = 5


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
    # Benchmark leg — None when no benchmark was requested or its price was
    # unavailable (best-effort: a missing index never fails the report).
    benchmark: str | None = None
    benchmark_start_price: float | None = None
    benchmark_end_price: float | None = None

    @property
    def total_gain(self) -> float:
        return self.end_value - self.start_value - self.net_cash_flow

    @property
    def total_gain_pct(self) -> float | None:
        base = self.start_value + max(self.net_cash_flow, 0.0)
        if base <= 0:
            return None
        return self.total_gain / base * 100

    @property
    def benchmark_return_pct(self) -> float | None:
        """Buy-and-hold return of the benchmark over the same window."""
        start_px, end_px = self.benchmark_start_price, self.benchmark_end_price
        if not start_px or end_px is None:
            return None
        return (end_px / start_px - 1) * 100

    @property
    def alpha_pct(self) -> float | None:
        """Excess return over the benchmark, in percentage points."""
        mine, bench = self.total_gain_pct, self.benchmark_return_pct
        if mine is None or bench is None:
            return None
        return mine - bench


@dataclass
class RiskMetrics:
    """Risk characteristics of an equity curve from :func:`value_series`.

    Only weekdays are sampled. ``value_series`` emits a point for every calendar
    day, and the flat weekend points are not observations — keeping them would
    understate volatility and stretch drawdown duration. Market holidays still
    slip through, a small and conservative bias.

    ``total_return_pct`` is the raw movement of the curve; it does not adjust for
    cash flows the way :attr:`PerformanceReport.total_gain_pct` does. (In this
    model the only external flow is the opening deposit, so inside a window
    the two agree whenever the portfolio predates it.)

    Drawdown comes in two flavours: ``max_drawdown_*`` is the deepest
    peak-to-trough fall anywhere in the window, ``current_drawdown_pct`` is how
    far the *last* point sits below the window's running high — "how bad did
    it get" versus "are we still in it". ``recovery_date`` is the first day the
    curve regained the max-drawdown peak, or ``None`` while still underwater.

    ``beta``/``correlation`` are against a benchmark close series when one is
    supplied, over the ``benchmark_days`` weekday pairs where both moved.
    """

    days: int
    start_value: float
    end_value: float
    total_return_pct: float | None = None
    annualized_return_pct: float | None = None  # None below MIN_ANNUALIZE_OBS
    volatility_pct: float | None = None  # annualized stdev of daily returns
    sharpe: float | None = None
    sortino: float | None = None
    calmar: float | None = None  # annualized return / max drawdown
    max_drawdown_pct: float | None = None
    max_drawdown_value: float | None = None
    peak_date: str | None = None
    trough_date: str | None = None
    recovery_date: str | None = None
    current_drawdown_pct: float | None = None
    days_since_peak: int | None = None  # weekdays since the running high
    best_day_pct: float | None = None
    worst_day_pct: float | None = None
    positive_days: int = 0
    negative_days: int = 0
    beta: float | None = None
    correlation: float | None = None
    benchmark_days: int = 0


def risk_metrics(
    series: list[dict],
    risk_free_pct: float = 0.0,
    benchmark: dict[str, float] | None = None,
) -> RiskMetrics:
    """Volatility, Sharpe/Sortino/Calmar, drawdown, and beta for a daily value series.

    ``risk_free_pct`` is an annual rate in percent (e.g. ``4.0``), converted to a
    daily figure for the excess-return calculations. Ratios return ``None``
    rather than dividing by a zero standard deviation.

    ``benchmark`` maps ISO dates to the index close on that day (trading days
    only is fine — a day missing on either side is simply not a pair).
    """
    points = [p for p in series if date.fromisoformat(p["date"]).weekday() < 5]
    values = [float(p["value"]) for p in points]
    days = [p["date"] for p in points]

    if len(values) < 2:
        return RiskMetrics(
            days=len(values),
            start_value=values[0] if values else 0.0,
            end_value=values[-1] if values else 0.0,
        )

    total_return = (
        (values[-1] / values[0] - 1) * 100 if values[0] > 0 else None
    )

    # Daily simple returns. A non-positive prior value has no defined return.
    rets = [cur / prev - 1 for prev, cur in zip(values, values[1:]) if prev > 0]

    vol = sharpe = sortino = None
    best = worst = None
    positive = negative = 0
    if rets:
        best = max(rets) * 100
        worst = min(rets) * 100
        positive = sum(1 for r in rets if r > 0)
        negative = sum(1 for r in rets if r < 0)
        mean = sum(rets) / len(rets)
        if len(rets) > 1:
            variance = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            sd = variance ** 0.5
            vol = sd * (TRADING_DAYS_PER_YEAR ** 0.5) * 100
            rf_daily = risk_free_pct / 100 / TRADING_DAYS_PER_YEAR
            excess = [r - rf_daily for r in rets]
            mean_excess = sum(excess) / len(excess)
            if sd > 0:
                sharpe = mean_excess / sd * (TRADING_DAYS_PER_YEAR ** 0.5)
            downside = [e for e in excess if e < 0]
            if downside:
                dsd = (sum(e * e for e in downside) / len(downside)) ** 0.5
                if dsd > 0:
                    sortino = mean_excess / dsd * (TRADING_DAYS_PER_YEAR ** 0.5)

    # Geometric annualization over the observed return legs. Gated: a short
    # window compounds a lucky week into a triple-digit annual figure.
    annualized = None
    if len(rets) >= MIN_ANNUALIZE_OBS and values[0] > 0 and values[-1] > 0:
        annualized = ((values[-1] / values[0]) ** (TRADING_DAYS_PER_YEAR / len(rets)) - 1) * 100

    # Max drawdown: deepest peak-to-trough decline along the curve.
    peak = values[0]
    peak_day = days[0]
    peak_idx = 0
    max_dd = 0.0
    max_dd_value = 0.0
    dd_peak_value = 0.0
    dd_peak_day: str | None = None
    dd_trough_day: str | None = None
    dd_trough_idx: int | None = None
    for i, (day, value) in enumerate(zip(days, values)):
        if value > peak:
            peak = value
            peak_day = day
            peak_idx = i
        if peak > 0:
            dd = (peak - value) / peak
            if dd > max_dd:
                max_dd = dd
                max_dd_value = peak - value
                dd_peak_value = peak
                dd_peak_day = peak_day
                dd_trough_day = day
                dd_trough_idx = i

    # Recovery: first day after the trough that regains the drawdown's peak.
    recovery_day: str | None = None
    if dd_trough_idx is not None:
        for day, value in zip(days[dd_trough_idx + 1 :], values[dd_trough_idx + 1 :]):
            if value >= dd_peak_value:
                recovery_day = day
                break

    # Where the curve stands now relative to its running high.
    current_dd = (peak - values[-1]) / peak * 100 if peak > 0 else None
    since_peak = len(values) - 1 - peak_idx

    calmar = None
    if annualized is not None and max_dd > 0:
        calmar = annualized / (max_dd * 100)

    beta = corr = None
    pairs = 0
    if benchmark:
        xs: list[float] = []  # benchmark daily returns
        ys: list[float] = []  # portfolio daily returns on the same legs
        for prev_day, day, prev_v, v in zip(days, days[1:], values, values[1:]):
            b0 = benchmark.get(prev_day)
            b1 = benchmark.get(day)
            if b0 and b1 and prev_v > 0:
                xs.append(b1 / b0 - 1)
                ys.append(v / prev_v - 1)
        pairs = len(xs)
        if pairs >= MIN_BETA_OBS:
            mx = sum(xs) / pairs
            my = sum(ys) / pairs
            cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            var_x = sum((x - mx) ** 2 for x in xs)
            var_y = sum((y - my) ** 2 for y in ys)
            if var_x > 0:
                beta = cov / var_x
            if var_x > 0 and var_y > 0:
                corr = cov / (var_x * var_y) ** 0.5

    return RiskMetrics(
        days=len(values),
        start_value=values[0],
        end_value=values[-1],
        total_return_pct=total_return,
        annualized_return_pct=annualized,
        volatility_pct=vol,
        sharpe=sharpe,
        sortino=sortino,
        calmar=calmar,
        max_drawdown_pct=max_dd * 100,
        max_drawdown_value=max_dd_value,
        peak_date=dd_peak_day,
        trough_date=dd_trough_day,
        recovery_date=recovery_day,
        current_drawdown_pct=current_dd,
        days_since_peak=since_peak,
        best_day_pct=best,
        worst_day_pct=worst,
        positive_days=positive,
        negative_days=negative,
        beta=beta,
        correlation=corr,
        benchmark_days=pairs,
    )


def monthly_returns(series: list[dict]) -> list[dict]:
    """Calendar-month returns of a daily value series, chained month to month.

    Each month is measured from the last value of the previous month (the first
    month from the series' first point) to its own last value, so the months
    compound to the window's total return. ``return_pct`` is ``None`` when the
    base is not positive.
    """
    if not series:
        return []
    months: dict[str, tuple[float, float]] = {}  # ym -> (first, last) value
    order: list[str] = []
    for p in series:
        ym = p["date"][:7]
        v = float(p["value"])
        if ym not in months:
            months[ym] = (v, v)
            order.append(ym)
        else:
            months[ym] = (months[ym][0], v)

    out: list[dict] = []
    base = months[order[0]][0]
    for ym in order:
        end = months[ym][1]
        out.append(
            {
                "month": ym,
                "start_value": base,
                "end_value": end,
                "return_pct": (end / base - 1) * 100 if base > 0 else None,
            }
        )
        base = end
    return out


def benchmark_closes(ticker: str, start: date, end: date) -> dict[str, float]:
    """ISO date -> close for ``ticker`` over the window, ``{}`` on any failure.

    Best-effort by design: beta is a decoration on the risk panel, and a
    rate-limited index must never sink the report that carries it.
    """
    try:
        df = get_history(ticker, start - timedelta(days=10), end)
    except MarketDataError:
        return {}
    out: dict[str, float] = {}
    for idx, v in df["Close"].dropna().items():
        f = float(v)
        if f == f and f > 0:  # NaN-guard: Yahoo returns NaN when rate-limiting
            out[idx.date().isoformat()] = f
    return out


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
    portfolio: Portfolio,
    start: date,
    end: date,
    tz: _tzinfo | None = None,
    benchmark: str | None = DEFAULT_BENCHMARK,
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

    # Benchmark is best-effort: a rate-limited index must not sink the report.
    bench_start = bench_end = None
    if benchmark:
        try:
            bench_start = close_price_on_or_before(benchmark, start)
            bench_end = close_price_on_or_before(benchmark, end)
        except MarketDataError:
            bench_start = bench_end = None

    return PerformanceReport(
        portfolio=portfolio.name,
        start=start,
        end=end,
        start_value=start_total,
        end_value=end_total,
        net_cash_flow=net_cash_flow,
        by_ticker=by_ticker,
        benchmark=benchmark if bench_start and bench_end else None,
        benchmark_start_price=bench_start,
        benchmark_end_price=bench_end,
    )

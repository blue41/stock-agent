"""Claude-powered stock analysis and projection.

Given real market history and summary stats, Claude produces a structured
qualitative analysis and a scenario-based projection. This is decision *support*
and educational commentary — explicitly not personalized investment advice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from ..config import Config, load_config
from ..data.market import get_fundamentals, get_history, get_quote
from .client import build_client, system_prompt

SYSTEM_PROMPT = (
    "You are a markets research assistant. You analyze real price data and "
    "produce clear, balanced, educational commentary. You are NOT a licensed "
    "financial advisor and you never give personalized investment advice or "
    "tell the user to buy or sell. Always note key risks and the uncertainty of "
    "any projection. Ground every statement in the data provided."
)


class AIUnavailableError(RuntimeError):
    pass


@dataclass
class MarketSnapshot:
    ticker: str
    name: str | None
    price: float
    currency: str | None
    change_pct: float | None
    period_days: int
    period_return_pct: float | None
    high_52w: float | None
    low_52w: float | None
    volatility_pct: float | None  # annualized, from daily returns
    fundamentals: dict | None = None

    def to_prompt(self) -> str:
        def fmt(x, suffix=""):
            return f"{x:,.2f}{suffix}" if x is not None else "n/a"

        out = (
            f"Ticker: {self.ticker} ({self.name or 'unknown'})\n"
            f"Current price: {fmt(self.price)} {self.currency or ''}\n"
            f"1-day change: {fmt(self.change_pct, '%')}\n"
            f"Return over last {self.period_days} days: {fmt(self.period_return_pct, '%')}\n"
            f"High / low over last {self.period_days} days: {fmt(self.high_52w)} / {fmt(self.low_52w)}\n"
            f"Annualized volatility: {fmt(self.volatility_pct, '%')}\n"
        )
        f = self.fundamentals or {}
        if f:
            cap = f.get("marketCap")
            cap_s = f"{cap / 1e9:,.1f}B" if cap else "n/a"
            out += (
                f"Market cap: {cap_s} | P/E (ttm/fwd): {fmt(f.get('trailingPE'))} / "
                f"{fmt(f.get('forwardPE'))} | Revenue growth: "
                f"{fmt(f.get('revenueGrowth', 0) * 100 if f.get('revenueGrowth') is not None else None, '%')} | "
                f"Profit margin: "
                f"{fmt(f.get('profitMargins', 0) * 100 if f.get('profitMargins') is not None else None, '%')} | "
                f"Dividend yield: {fmt(f.get('dividendYield'), '%')}\n"
            )
        return out


def build_snapshot(ticker: str, lookback_days: int = 365) -> MarketSnapshot:
    quote = get_quote(ticker)
    end = date.today()
    start = end - timedelta(days=lookback_days)
    hist = get_history(ticker, start, end)
    closes = hist["Close"].dropna()

    period_return = None
    if len(closes) >= 2 and closes.iloc[0]:
        period_return = (closes.iloc[-1] / closes.iloc[0] - 1) * 100

    volatility = None
    if len(closes) >= 2:
        daily_ret = closes.pct_change().dropna()
        if not daily_ret.empty:
            volatility = float(daily_ret.std() * (252 ** 0.5) * 100)

    return MarketSnapshot(
        ticker=quote.ticker,
        name=quote.name,
        price=quote.price,
        currency=quote.currency,
        change_pct=quote.change_pct,
        period_days=lookback_days,
        period_return_pct=period_return,
        high_52w=float(closes.max()) if not closes.empty else None,
        low_52w=float(closes.min()) if not closes.empty else None,
        volatility_pct=volatility,
        fundamentals=get_fundamentals(ticker) or None,
    )


def analyze(
    ticker: str,
    *,
    horizon: str = "3 months",
    lookback_days: int = 365,
    config: Config | None = None,
) -> str:
    """Return Claude's markdown analysis + projection for a ticker."""
    config = config or load_config()
    if not config.ai_enabled:
        raise AIUnavailableError(
            "AI features need ANTHROPIC_API_KEY. Set it in your environment or .env."
        )

    try:
        import anthropic  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise AIUnavailableError("anthropic SDK not installed. Run: pip install -e .") from exc

    snapshot = build_snapshot(ticker, lookback_days=lookback_days)

    user_prompt = (
        f"Here is real market data:\n\n{snapshot.to_prompt()}\n"
        f"Please provide, in markdown:\n"
        f"1. **Summary** — what the data shows about recent performance and trend.\n"
        f"2. **Signals** — momentum, volatility, and where price sits in its range.\n"
        f"3. **Projection ({horizon})** — a base / bull / bear scenario with rough "
        f"price ranges, each with the key assumption behind it.\n"
        f"4. **Risks & caveats** — what could invalidate the projection.\n\n"
        f"Be concise and explicitly flag the uncertainty. Do not tell me to buy or sell."
    )

    client = build_client(config)
    # Stream (avoids HTTP timeouts on long generations) and let the model use
    # adaptive thinking for the projection reasoning.
    with client.messages.stream(
        model=config.model,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=system_prompt(SYSTEM_PROMPT, config),
        messages=[{"role": "user", "content": user_prompt}],
    ) as stream:
        message = stream.get_final_message()
    return "".join(block.text for block in message.content if block.type == "text")

"""The AI trader: Claude manages its own virtual portfolio.

Given the fund's cash, positions, and market snapshots for held + watchlist
tickers, Claude returns structured trade decisions which are executed against
the simulated portfolio at real market prices. Virtual money only — this never
touches a real brokerage, and it is a simulation/education feature, not advice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..config import Config, load_config
from ..data.market import MarketDataError, get_quote
from ..db.models import Portfolio, TradeSide
from ..portfolio import service
from .analyst import AIUnavailableError, build_snapshot

DEFAULT_WATCHLIST = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "SPY"]

_ET = ZoneInfo("America/New_York")


def is_us_market_open(now: datetime | None = None) -> bool:
    """Mon-Fri 9:30-16:00 ET. (Does not account for exchange holidays.)"""
    now = (now or datetime.now(_ET)).astimezone(_ET)
    return now.weekday() < 5 and dtime(9, 30) <= now.time() < dtime(16, 0)

TRADER_SYSTEM = (
    "You are managing a simulated stock portfolio with virtual money using real "
    "market data. Your goal is prudent, diversified growth. You may BUY with "
    "available cash, SELL existing holdings, or HOLD. Rules:\n"
    "- Never spend more cash than available; never sell more than held.\n"
    "- Prefer a small number of well-reasoned trades over churning; HOLD is a "
    "valid and common answer.\n"
    "- Keep any single new position under ~20% of total portfolio value.\n"
    "- Give a one-sentence rationale per decision.\n"
    "This is an educational simulation; there is no real money involved."
)

DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["BUY", "SELL", "HOLD"]},
                    "ticker": {"type": "string"},
                    "quantity": {"type": "number"},
                    "rationale": {"type": "string"},
                },
                "required": ["action", "ticker", "quantity", "rationale"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["decisions", "summary"],
    "additionalProperties": False,
}


RESEARCH_SYSTEM = (
    "You are a markets research assistant. Search the web for current, "
    "market-moving information and summarize it factually with dates. "
    "No advice — just what happened and why it matters."
)


def _research_news(client, config: Config, tickers: list[str]) -> str | None:
    """Phase 1: Claude searches the web for current news on the fund's tickers.

    Separate call from the decision phase because search results carry
    citations, which are incompatible with structured outputs. Best-effort:
    returns None on any failure and the round proceeds without news.
    """
    prompt = (
        f"Today's tickers: {', '.join(tickers)}.\n"
        "Search for market-moving news from the last few days for these "
        "companies and the overall market (earnings, guidance, analyst moves, "
        "macro events). Then write a compact brief (<= 250 words) of only the "
        "material findings, most important first. If nothing material, say so."
    )
    try:
        messages = [{"role": "user", "content": prompt}]
        for _ in range(4):  # allow a few pause_turn continuations
            resp = client.messages.create(
                model=config.model,
                max_tokens=4000,
                thinking={"type": "adaptive"},
                system=RESEARCH_SYSTEM,
                tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 6}],
                messages=messages,
            )
            if resp.stop_reason != "pause_turn":
                break
            messages = [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": resp.content},
            ]
        return "".join(b.text for b in resp.content if b.type == "text") or None
    except Exception:
        return None  # research is an enhancement, never a blocker


@dataclass
class ExecutedDecision:
    action: str
    ticker: str
    quantity: float
    rationale: str
    executed: bool
    price: float | None = None
    error: str | None = None


def _brightdata_headlines(tickers: list[str]) -> str | None:
    """Optional extra news source via Bright Data's SERP API.

    Activates only when BRIGHTDATA_API_TOKEN is set (BRIGHTDATA_SERP_ZONE
    defaults to 'serp'). Best-effort; returns None on any failure.
    NOTE: unverified against a live token — validate once a token is available.
    """
    import json
    import os
    import urllib.parse
    import urllib.request

    token = os.getenv("BRIGHTDATA_API_TOKEN")
    if not token:
        return None
    zone = os.getenv("BRIGHTDATA_SERP_ZONE", "serp")
    lines: list[str] = []
    try:
        for ticker in tickers[:6]:
            q = urllib.parse.quote(f"{ticker} stock news")
            payload = json.dumps(
                {
                    "zone": zone,
                    "url": f"https://www.google.com/search?q={q}&tbm=nws&brd_json=1",
                    "format": "raw",
                }
            ).encode()
            req = urllib.request.Request(
                "https://api.brightdata.com/request",
                data=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode())
            for item in (data.get("news") or [])[:3]:
                title = item.get("title")
                source = item.get("source")
                if title:
                    lines.append(f"  [{ticker}] {title}" + (f" — {source}" if source else ""))
    except Exception:
        return None
    return "Recent headlines (Bright Data):\n" + "\n".join(lines) if lines else None


def _fund_prompt(portfolio: Portfolio, watchlist: list[str]) -> str:
    cash = service.cash_balance(portfolio)
    positions = service.positions(portfolio)
    lines = [f"Available cash: {cash:,.2f} USD", "", "Current positions:"]
    if not positions:
        lines.append("  (none)")
    held = []
    for pos in positions:
        held.append(pos.ticker)
        try:
            px = get_quote(pos.ticker).price
            lines.append(
                f"  {pos.ticker}: {pos.quantity:g} shares, avg cost {pos.avg_cost:,.2f}, "
                f"now {px:,.2f} ({(px - pos.avg_cost) / pos.avg_cost * 100:+.1f}%)"
            )
        except MarketDataError:
            lines.append(f"  {pos.ticker}: {pos.quantity:g} shares (price unavailable)")

    lines += ["", "Market snapshots (held + watchlist):"]
    for ticker in dict.fromkeys(held + watchlist):  # ordered de-dup
        try:
            snap = build_snapshot(ticker, lookback_days=120)
            lines.append(snap.to_prompt())
        except MarketDataError:
            lines.append(f"Ticker: {ticker} — data unavailable\n")

    lines += [
        "",
        "Decide the fund's next moves. Return BUY/SELL orders with share "
        "quantities, or HOLD decisions. Only trade when you see a clear reason.",
    ]
    return "\n".join(lines)


def run_ai_trader(
    session: Session,
    portfolio: Portfolio,
    *,
    watchlist: list[str] | None = None,
    config: Config | None = None,
) -> dict:
    """One AI trading round: ask Claude for decisions and execute them."""
    config = config or load_config()
    if not config.ai_enabled:
        raise AIUnavailableError(
            "AI trading needs ANTHROPIC_API_KEY. Set it in your environment or .env."
        )
    try:
        from anthropic import Anthropic
    except ImportError as exc:  # pragma: no cover
        raise AIUnavailableError("anthropic SDK not installed. Run: pip install -e .") from exc

    watchlist = [t.strip().upper() for t in (watchlist or DEFAULT_WATCHLIST) if t.strip()]
    client = Anthropic(api_key=config.anthropic_api_key)

    # Phase 1 (best-effort): current news via web search + optional Bright Data.
    held = [p.ticker for p in service.positions(portfolio)]
    research_tickers = list(dict.fromkeys(held + watchlist))
    research = _research_news(client, config, research_tickers)
    headlines = _brightdata_headlines(research_tickers)

    # Phase 2: structured decisions grounded in state + snapshots + research.
    prompt = _fund_prompt(portfolio, watchlist)
    for extra, label in ((research, "Current market research (web search)"),
                         (headlines, None)):
        if extra:
            prompt += f"\n\n{label + ':' if label else ''}\n{extra}"
    with client.messages.stream(
        model=config.model,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=TRADER_SYSTEM,
        output_config={"format": {"type": "json_schema", "schema": DECISION_SCHEMA}},
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        message = stream.get_final_message()

    import json

    text = next((b.text for b in message.content if b.type == "text"), "{}")
    plan = json.loads(text)

    results: list[ExecutedDecision] = []
    for d in plan.get("decisions", []):
        action = str(d.get("action", "")).upper()
        ticker = str(d.get("ticker", "")).upper()
        qty = float(d.get("quantity") or 0)
        rationale = str(d.get("rationale", ""))[:500]
        if action == "HOLD" or not ticker:
            results.append(ExecutedDecision(action or "HOLD", ticker, 0, rationale, False))
            continue
        try:
            side = TradeSide(action)
            trade = service.execute_trade(
                session, portfolio, ticker, side, qty, note=rationale
            )
            results.append(
                ExecutedDecision(action, ticker, qty, rationale, True, price=trade.price)
            )
        except (service.PortfolioError, MarketDataError, ValueError) as exc:
            # The model's plan can be stale vs. live prices — record, don't crash.
            results.append(
                ExecutedDecision(action, ticker, qty, rationale, False, error=str(exc))
            )

    result = {
        "summary": plan.get("summary", ""),
        "research": research,
        "decisions": [vars(r) for r in results],
    }
    _journal_round(session, portfolio, result)
    return result


def _journal_round(session: Session, portfolio: Portfolio, result: dict) -> None:
    """Document the round's full reasoning in the account journal — including
    HOLDs and rejected orders, which leave no trace in the trade ledger."""
    account = portfolio.account
    if account is None:
        return
    executed = sum(1 for d in result["decisions"] if d["executed"])
    lines = [result.get("summary") or "(no summary)"]
    if result["decisions"]:
        lines.append("")
        for d in result["decisions"]:
            mark = "✓" if d["executed"] else ("✗" if d.get("error") else "·")
            px = f" @ {d['price']:,.2f}" if d.get("price") else ""
            err = f"  [rejected: {d['error']}]" if d.get("error") else ""
            qty = f" {d['quantity']:g}" if d["quantity"] else ""
            lines.append(f"{mark} {d['action']}{qty} {d['ticker']}{px} — {d['rationale']}{err}")
    if result.get("research"):
        lines += ["", "— Research used —", result["research"]]
    service.add_journal_entry(
        session,
        account,
        "\n".join(lines),
        kind="ai_round",
        title=f"AI trading round — {executed} trade(s) executed",
        payload=result,
    )

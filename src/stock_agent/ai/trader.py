"""The AI trader: Claude manages its own virtual portfolio.

Given the fund's cash, positions, and market snapshots for held + watchlist
tickers, Claude returns structured trade decisions which are executed against
the simulated portfolio at real market prices. Virtual money only — this never
touches a real brokerage, and it is a simulation/education feature, not advice.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Config, load_config
from ..data.market import MARKET_TZ, MarketDataError, get_quote
from ..db.models import JournalEntry, PendingOrder, Portfolio, TradeSide
from ..portfolio import service
from .analyst import AIUnavailableError, build_snapshot
from .summarizer import SKIPPED as NO_SUMMARY
from .usage import RoundUsage

log = logging.getLogger("stock_agent.trader")

DEFAULT_WATCHLIST = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "SPY"]

# Re-exported for existing callers; the implementation lives in data.market.
from ..data.market import is_us_market_open  # noqa: E402,F401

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


def _cached_system(prompt: str) -> list[dict]:
    """A fixed system prompt as one block with a prompt-cache breakpoint. It
    covers the tools and system prompt only, never the per-round user message.

    1h TTL because rounds are ~15 min apart, past the 5-minute default. A
    prefix below the model's minimum cacheable length is silently not cached;
    the usage record's cache token counts show what happened.
    """
    return [
        {"type": "text", "text": prompt,
         "cache_control": {"type": "ephemeral", "ttl": "1h"}}
    ]


def _research_news(
    client, config: Config, tickers: list[str], usage: RoundUsage | None = None
) -> str | None:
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
                model=config.ai_research_model,
                max_tokens=4000,
                thinking={"type": "adaptive"},
                system=_cached_system(RESEARCH_SYSTEM),
                tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 6}],
                messages=messages,
            )
            if usage is not None:
                usage.add("research", config.ai_research_model, resp)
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
    queued: bool = False  # market closed → waiting in the order queue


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


def _market_context() -> str | None:
    """One line of regime context (VIX level + SPY day move) for the decision
    prompt. Best-effort: any failure → None and the round proceeds without it."""
    parts = []
    try:
        v = get_quote("^VIX")
        chg = f" ({v.change_pct:+.1f}% today)" if v.change_pct is not None else ""
        parts.append(f"VIX {v.price:.1f}{chg}")
    except Exception:
        pass
    try:
        s = get_quote("SPY")
        if s.change_pct is not None:
            parts.append(f"SPY {s.change_pct:+.2f}% today")
    except Exception:
        pass
    return ("Market context: " + " · ".join(parts)) if parts else None


def _fund_prompt(portfolio: Portfolio, watchlist: list[str]) -> str:
    cash = service.cash_balance(portfolio)
    positions = service.positions(portfolio)
    lines = [f"Available cash: {cash:,.2f} USD"]
    ctx = _market_context()
    if ctx:
        lines.append(ctx)
    lines += ["", "Current positions:"]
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


# --------------------------------------------------------------------------- #
# Idle-round skip: no Claude call when nothing has happened since the last one
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _quote_prices(tickers: list[str], now: datetime) -> dict[str, float]:
    """Current price per ticker. A ticker with no usable price is left out,
    which makes the idle check run the round rather than skip it."""
    prices: dict[str, float] = {}
    for ticker in tickers:
        try:
            quote = get_quote(ticker)
            price = float(quote.price)
        except Exception:
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        as_of = quote.as_of
        # During the session, a price dated before today is stale: an unchanged
        # old close must not pass for "no move".
        if as_of is not None and is_us_market_open(now):
            if as_of.tzinfo is not None:
                as_of = as_of.astimezone(MARKET_TZ)
            if as_of.date() < now.astimezone(MARKET_TZ).date():
                continue
        prices[ticker] = price
    return prices


def _headline_lines(headlines: str | None) -> list[str]:
    return headlines.splitlines()[1:] if headlines else []  # [0] is the heading


def _last_decision(session: Session, portfolio: Portfolio) -> dict | None:
    """``idle_ref`` of this fund's latest round that Claude actually decided.
    Skipped and failed rounds carry none, so slow drift accumulates against the
    last real decision instead of resetting every round."""
    if portfolio.account is None:
        return None
    payloads = session.scalars(
        select(JournalEntry.payload)
        .where(
            JournalEntry.account_id == portfolio.account.id,
            JournalEntry.kind == "ai_round",
        )
        .order_by(JournalEntry.created_at.desc(), JournalEntry.id.desc())
        .limit(500)
    )
    for payload in payloads:
        ref = (payload or {}).get("idle_ref")
        if ref and ref.get("portfolio_id") == portfolio.id:
            return ref
    return None


def _idle_check(
    ref: dict | None,
    tickers: list[str],
    prices: dict[str, float],
    headlines: str | None,
    threshold_pct: float,
    now: datetime,
) -> tuple[bool, str, dict]:
    """(skip?, why, detail). Skips only when every check can be made and passes.

    Fresh news: the only cheap source here is the optional Bright Data helper.
    Without BRIGHTDATA_API_TOKEN (or if it fails) ``headlines`` is None, and the
    skip rests on the price-move and first-round-of-day rules alone.
    """
    if ref is None:
        return False, "no earlier AI decision to compare against", {}
    ref_at = datetime.fromisoformat(ref["at"])
    if ref_at.astimezone(MARKET_TZ).date() != now.astimezone(MARKET_TZ).date():
        return False, "first round of the trading day", {}
    # A pre-market run must not stand in for the session's first round.
    if is_us_market_open(now) and not is_us_market_open(ref_at):
        return False, "first round of the trading session", {}

    ref_prices = ref.get("prices") or {}
    unknown = [t for t in tickers if t not in prices or not ref_prices.get(t)]
    if unknown:
        return False, f"cannot compare prices for {', '.join(unknown)}", {}
    moves = {t: round((prices[t] / ref_prices[t] - 1) * 100, 2) for t in tickers}
    moved = [t for t in tickers if abs(prices[t] / ref_prices[t] - 1) * 100 > threshold_pct]
    detail = {
        "threshold_pct": threshold_pct,
        "reference_at": ref["at"],
        "moves_pct": moves,
        "news_checked": headlines is not None,
    }
    if moved:
        listed = ", ".join(f"{t} {moves[t]:+.2f}%" for t in moved)
        return False, f"moved more than {threshold_pct:g}%: {listed}", detail
    fresh = set(_headline_lines(headlines)) - set(ref.get("headlines") or [])
    if fresh:
        return False, f"{len(fresh)} new headline(s)", detail

    checked = ", ".join(f"{t} {m:+.2f}%" for t, m in moves.items())
    news = "no new headlines" if headlines is not None else "news not checked (no headline source)"
    why = (
        f"no held or watchlist price moved more than {threshold_pct:g}% since the "
        f"AI decision at {ref_at.astimezone(MARKET_TZ):%H:%M ET} ({checked}); {news}"
    )
    return True, why, detail


def _skip_round(session: Session, portfolio: Portfolio, why: str, detail: dict) -> dict:
    summary = f"Skipped (idle), no Claude call: {why}."
    held_note = ExecutedDecision("HOLD", "", 0, "Idle round: holding.", False)
    result = {
        "summary": summary,
        "research": None,
        "decisions": [vars(held_note)],
        "skipped": True,
        "skip": detail,
        "usage": RoundUsage().summary("skipped"),
    }
    log.info("AI round skipped for %s: %s", portfolio.name, why)
    _journal_round(session, portfolio, result)
    return result


def _journal_failed_round(
    session: Session, portfolio: Portfolio, usage: RoundUsage, exc: Exception
) -> None:
    """A round that died after a billed call still leaves its cost on record.
    Commits, because the caller's session rolls back when the error propagates.
    Only used before any order is placed. Never masks the original error."""
    if portfolio.account is None or not usage.calls:
        return
    try:
        entry = service.add_journal_entry(
            session,
            portfolio.account,
            f"The round failed before any order was placed: {exc}",
            kind="ai_round",
            title="AI trading round — failed",
            payload={"summary": "Round failed.", "research": None, "decisions": [],
                     "usage": usage.summary("failed")},
        )
        entry.summary = dict(NO_SUMMARY)
        session.commit()
    except Exception as log_exc:  # pragma: no cover - best effort
        log.warning("could not record the failed round's usage: %s", log_exc)


def run_ai_trader(
    session: Session,
    portfolio: Portfolio,
    *,
    watchlist: list[str] | None = None,
    config: Config | None = None,
    skip_idle: bool = False,
) -> dict:
    """One AI trading round: ask Claude for decisions and execute them.

    ``skip_idle`` (the auto-trade loop) records a HOLD without calling Claude
    when nothing has happened since the fund's last decision; see _idle_check.
    A round someone asks for explicitly always runs.
    """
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
    held = [p.ticker for p in service.positions(portfolio)]
    research_tickers = list(dict.fromkeys(held + watchlist))
    started = _now()
    prices = _quote_prices(research_tickers, started)
    headlines = _brightdata_headlines(research_tickers)

    if skip_idle and config.ai_idle_skip_pct > 0:
        skip, why, detail = _idle_check(
            _last_decision(session, portfolio), research_tickers, prices,
            headlines, config.ai_idle_skip_pct, started,
        )
        if skip:
            return _skip_round(session, portfolio, why, detail)
        log.info("AI round runs for %s: %s", portfolio.name, why)

    client = Anthropic(api_key=config.anthropic_api_key)
    usage = RoundUsage()
    try:
        # Phase 1 (best-effort): current news via web search.
        research = _research_news(client, config, research_tickers, usage)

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
            system=_cached_system(TRADER_SYSTEM),
            output_config={"format": {"type": "json_schema", "schema": DECISION_SCHEMA}},
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            message = stream.get_final_message()
        usage.add("decision", config.model, message)

        import json

        text = next((b.text for b in message.content if b.type == "text"), "{}")
        plan = json.loads(text)
    except Exception as exc:
        _journal_failed_round(session, portfolio, usage, exc)
        raise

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
            # Same path as human trades: market open → immediate fill at the
            # live quote; closed → queue for the open (never fill at a stale
            # last-close price).
            res = service.place_order(session, portfolio, ticker, side, qty, note=rationale)
            if isinstance(res, PendingOrder):
                results.append(
                    ExecutedDecision(action, ticker, qty, rationale, False, queued=True)
                )
            else:
                results.append(
                    ExecutedDecision(action, ticker, qty, rationale, True, price=res.price)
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
        "usage": usage.summary("ran"),
        # What the next idle check compares against.
        "idle_ref": {
            "portfolio_id": portfolio.id,
            "at": started.isoformat(),
            "prices": prices,
            "headlines": _headline_lines(headlines),
        },
    }
    log.info(
        "AI round usage for %s: %s", portfolio.name,
        {k: v for k, v in result["usage"].items() if k != "calls"},
    )
    _journal_round(session, portfolio, result)
    return result


def _journal_round(session: Session, portfolio: Portfolio, result: dict) -> None:
    """Document the round's full reasoning in the account journal — including
    HOLDs and rejected orders, which leave no trace in the trade ledger."""
    account = portfolio.account
    if account is None:
        return
    executed = sum(1 for d in result["decisions"] if d["executed"])
    queued = sum(1 for d in result["decisions"] if d.get("queued"))
    lines = [result.get("summary") or "(no summary)"]
    if result["decisions"]:
        lines.append("")
        for d in result["decisions"]:
            mark = "✓" if d["executed"] else "✗" if d.get("error") else "⏳" if d.get("queued") else "·"
            px = f" @ {d['price']:,.2f}" if d.get("price") else ""
            err = (
                f"  [rejected: {d['error']}]" if d.get("error")
                else "  [queued for the open]" if d.get("queued") else ""
            )
            qty = f" {d['quantity']:g}" if d["quantity"] else ""
            ticker = f" {d['ticker']}" if d["ticker"] else ""
            lines.append(f"{mark} {d['action']}{qty}{ticker}{px} — {d['rationale']}{err}")
    if result.get("research"):
        lines += ["", "— Research used —", result["research"]]
    if result.get("skipped"):
        title = "AI trading round — skipped (idle), HOLD"
    else:
        title = f"AI trading round — {executed} trade(s) executed" + (
            f", {queued} queued" if queued else ""
        )
    entry = service.add_journal_entry(
        session,
        account,
        "\n".join(lines),
        kind="ai_round",
        title=title,
        payload=result,
    )
    if result.get("skipped"):
        # Never spend a summarizer call on a round that was skipped to save one.
        entry.summary = dict(NO_SUMMARY)

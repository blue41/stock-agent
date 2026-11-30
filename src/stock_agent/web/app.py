"""FastAPI backend for the live trading dashboard.

Thin HTTP layer over the existing portfolio engine. Quotes are cached briefly
so the UI can poll without hammering the market-data provider. When
STOCK_AGENT_AI_INTERVAL is set (and an API key is present), a background loop
runs an AI trading round on a randomized cadence while the server is up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock, Thread

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import load_config
from ..data.market import MarketDataError, Quote, get_quote, pinned_previous_close
from ..data.stream import PriceHub
from ..db.models import TradeSide
from ..db.session import get_session, init_engine
from ..portfolio import service

log = logging.getLogger("stock_agent.autotrade")

price_hub = PriceHub()

app = FastAPI(title="stock-agent dashboard")

STATIC_DIR = Path(__file__).parent / "static"

# --------------------------------------------------------------------------- #
# Short-lived quote cache (UI polls every few seconds)
# --------------------------------------------------------------------------- #
# Fresh-enough window for REST quotes. The WebSocket stream carries live
# ticks, so REST can afford a longer TTL — this keeps us under Yahoo's rate
# limits with many positions polled by multiple viewers (the dashboard's 3s
# detail poll re-reads every held ticker; the stats page adds ~17 more).
_QUOTE_TTL = 30.0
_quote_cache: dict[str, tuple[float, Quote]] = {}
_cache_lock = Lock()


def _live_price(ticker: str) -> float | None:
    """Latest price, or None when market data is unavailable."""
    try:
        price = cached_quote(ticker).price
    except MarketDataError:
        return None
    return price if price is not None and math.isfinite(price) else None


def cached_quote(ticker: str) -> Quote:
    ticker = ticker.strip().upper()
    now = time.monotonic()
    with _cache_lock:
        hit = _quote_cache.get(ticker)
        if hit and now - hit[0] < _QUOTE_TTL:
            return hit[1]
    try:
        quote = get_quote(ticker)
    except MarketDataError:
        if hit:  # upstream hiccup (e.g. rate limit): stale beats an error
            return hit[1]
        raise
    with _cache_lock:
        _quote_cache[ticker] = (now, quote)
    return quote


# --------------------------------------------------------------------------- #
# Auto-trading scheduler
# --------------------------------------------------------------------------- #
_ai_status: dict = {
    "panel": False,          # show the AI Trader panel in the dashboard
    "auto": False,
    "reason": None,          # why auto-trading is off / what it's waiting for
    "interval_min": None,    # [lo, hi]
    "market_hours_only": True,
    "fund": None,            # AI account the loop trades (None = not identified)
    "fund_portfolio": None,  # that account's fund
    "fund_key": None,        # its notify/scorecard key, when it has one
    "next_run_at": None,
    "last_run_at": None,
    "last_summary": None,
    "last_error": None,
}


def _run_ai_round(fund: str | None = None) -> tuple[str | None, dict]:
    """One round on ``fund`` (None = the default AI fund), with its notify fund
    key (see _notify_round). ``fund`` is a selector _resolve_ai understands: an
    account name or a portfolio name. An unresolvable one raises — the caller
    must never silently get the default fund's book."""
    from ..ai.trader import run_ai_trader

    with get_session() as s:
        acct, p = _resolve_ai(s, fund)
        return _scorecard_key(acct.name), run_ai_trader(s, p, skip_idle=True)


async def _autotrade_loop(
    lo: int, hi: int, market_hours_only: bool, fund: str | None = None
) -> None:
    from ..ai.trader import is_us_market_open

    while True:
        delay_min = random.uniform(lo, hi)
        _ai_status["next_run_at"] = (
            datetime.now(timezone.utc) + timedelta(minutes=delay_min)
        ).isoformat()
        await asyncio.sleep(delay_min * 60)

        if market_hours_only and not is_us_market_open():
            _ai_status["last_summary"] = "Skipped: US market closed."
            log.info("auto-trade skipped: market closed")
            continue
        try:
            fund_key, result = await asyncio.to_thread(_run_ai_round, fund)
            _perf_cache.clear()  # the round may have traded
            _notify_round_bg(fund_key, result)
            executed = sum(1 for d in result["decisions"] if d["executed"])
            _ai_status["last_run_at"] = datetime.now(timezone.utc).isoformat()
            _ai_status["last_summary"] = (
                f"{executed} trade(s) executed. {result.get('summary', '')}".strip()
            )
            _ai_status["last_error"] = None
            log.info("auto-trade round: %s", _ai_status["last_summary"])
        except Exception as exc:  # keep the loop alive on any failure
            _ai_status["last_error"] = str(exc)
            log.warning("auto-trade round failed: %s", exc)


def _autotrade_fund(selector: str | None) -> tuple[str, str, str | None]:
    """(account name, portfolio name, notify fund key) for the loop's fund.

    ``selector`` may be a scorecard key ("agentic"), an account name or a
    portfolio name; the key form is translated here because
    ``service.resolve_ai_account`` only knows names. None = the default AI
    fund. Raises PortfolioError when the fund does not exist, is not an AI
    account, or has no portfolio to trade.
    """
    sel = (selector or "").strip()
    key = _scorecard_key(sel) if sel else None
    if key:  # "agentic" / "Agentic AI Native Fund" -> the account name
        sel = _SCORECARD_FUNDS[key][1]
    with get_session() as s:
        acct = service.resolve_ai_account(s, sel or None)
        portfolio = service.ai_portfolio(s, acct)  # a fund with no book cannot trade
        return acct.name, portfolio.name, _scorecard_key(acct.name)


def _arm_autotrade(cfg) -> tuple[int, int, str | None] | None:
    """Whether the built-in auto-trade loop runs, and on which fund.

    Returns ``(lo, hi, fund)`` to arm it — ``fund`` being the selector each
    round passes to _resolve_ai, None meaning the default AI fund — or None to
    leave auto-trading off, with the why in ``_ai_status["reason"]``.

    A configured STOCK_AGENT_AI_FUND that does not resolve is fatal to the
    loop, never a quiet fall back to the default fund: a misconfigured
    selector must not trade another fund's book.
    """
    _ai_status["panel"] = cfg.show_ai_panel
    _ai_status["market_hours_only"] = cfg.ai_market_hours_only
    _ai_status.update(auto=False, fund=None, fund_portfolio=None, fund_key=None)

    fund: str | None = None
    try:
        name, portfolio, key = _autotrade_fund(cfg.ai_fund)
        _ai_status.update(fund=name, fund_portfolio=portfolio, fund_key=key)
        if cfg.ai_fund:
            fund = name
    except service.PortfolioError as exc:
        if cfg.ai_fund:
            reason = f"STOCK_AGENT_AI_FUND '{cfg.ai_fund}' does not resolve: {exc}"
            _ai_status.update(reason=reason, last_error=reason)
            log.error("auto-trading disabled: %s", reason)
            return None
        # No fund named: the default fund is only being identified for status.
        log.warning("could not identify the default AI fund: %s", exc)

    if cfg.ai_interval_min is None:
        _ai_status["reason"] = "STOCK_AGENT_AI_INTERVAL not set"
        return None
    if not cfg.ai_enabled:
        _ai_status["reason"] = "ANTHROPIC_API_KEY not set"
        return None
    lo, hi = cfg.ai_interval_min
    _ai_status.update(auto=True, reason=None, interval_min=[lo, hi])
    return lo, hi, fund


async def _order_queue_loop() -> None:
    """Fill queued orders when the market opens (checked every 30s)."""
    from ..data.market import is_us_market_open

    while True:
        try:
            if is_us_market_open():
                def _process():
                    with get_session() as s:
                        return service.process_pending_orders(s)

                done = await asyncio.to_thread(_process)
                if done:
                    _perf_cache.clear()  # fills changed the ledger
                for o in done:
                    log.info("queued order #%s → %s", o.id, o.status.value)
        except Exception as exc:
            log.warning("order queue processing error: %s", exc)
        await asyncio.sleep(30)


# Strong references to the background loops: the event loop only keeps weak
# refs to tasks, so an un-referenced task can be garbage-collected mid-flight —
# silently killing order filling / summarizing / auto-trading.
_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@app.on_event("startup")
async def _startup() -> None:
    init_engine()
    # Default human account + the AI trader account (with its own fund).
    with get_session() as s:
        service.ensure_base_accounts(s)
    _spawn(_order_queue_loop())

    cfg = load_config()
    armed = _arm_autotrade(cfg)
    if armed is None:
        log.info("auto-trading off: %s", _ai_status["reason"])
    else:
        lo, hi, fund = armed
        _spawn(_autotrade_loop(lo, hi, cfg.ai_market_hours_only, fund))
        log.info(
            "auto-trading enabled: every %s-%s min on %s",
            lo, hi, _ai_status["fund_portfolio"] or "the default AI fund",
        )


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #
class CreateAccount(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class RenameAccount(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class CreatePortfolio(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    cash: float = Field(default=100_000.0, ge=0)
    account: str = Field(default=service.DEFAULT_ACCOUNT)


class AIRunRequest(BaseModel):
    watchlist: list[str] | None = None
    # Which AI fund to run: account name ("Steady AI Trader") or portfolio name
    # ("Steady AI Fund"). Omitted → the default (original) AI fund.
    fund: str | None = None


class CreateJournalNote(BaseModel):
    account: str
    body: str = Field(min_length=1, max_length=5000)
    title: str | None = Field(default=None, max_length=200)


class TradeRequest(BaseModel):
    # Unknown keys are an error, not silently dropped: a misspelt or misplaced
    # field (this bit us with "note") must fail loudly with a 422.
    model_config = ConfigDict(extra="forbid")

    portfolio: str
    ticker: str
    side: str  # "BUY" | "SELL"
    quantity: float = Field(gt=0)
    # Why the trade was made. Stored on the trade row (Trade.note, 500 chars)
    # so the rationale is joined to the fill, not just narrated in the journal.
    note: str | None = Field(default=None, max_length=500)

    @field_validator("note")
    @classmethod
    def _blank_note_is_none(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v or None


class AnalyzeRequest(BaseModel):
    ticker: str = Field(min_length=1, max_length=12)
    horizon: str = Field(default="3 months", max_length=40)
    lookback_days: int = Field(default=365, ge=30, le=1825)


class ProjectRequest(BaseModel):
    # Unknown keys fail loudly (422), as for trades: a scheduler that misspells
    # "fund" must not silently project on the default fund.
    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(min_length=1, max_length=12)
    # Which AI fund makes the call: account name or portfolio name. Omitted →
    # the default (original) AI fund, as for /api/ai/run.
    fund: str | None = None
    # Trading sessions ahead; 20 lines up with the decision scorecard's +20.
    horizon_sessions: int = Field(default=20, ge=1, le=250)
    lookback_days: int = Field(default=120, ge=30, le=1825)

    @field_validator("ticker")
    @classmethod
    def _ticker_not_blank(cls, v: str) -> str:
        v = (v or "").strip().upper()
        if not v:  # "  " passes min_length; make it a 422, not a 502 from the model path
            raise ValueError("ticker must not be blank")
        return v


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/")
def index() -> FileResponse:
    """Homepage: fleet stats — every portfolio ranked, market context, distributions."""
    # Revalidate on every load so UI upgrades apply without a hard refresh.
    return FileResponse(STATIC_DIR / "stats.html", headers={"Cache-Control": "no-cache"})


@app.get("/stats")
def stats_page() -> RedirectResponse:
    """Legacy URL for the stats page, which is now the homepage."""
    return RedirectResponse("/", status_code=308)


@app.get("/dashboard")
def dashboard_page() -> FileResponse:
    """Per-account live simulator: charts, positions, trading, journal."""
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/positions")
def positions_page() -> FileResponse:
    """Every agent's open positions in one sortable table, with per-agent summaries."""
    return FileResponse(STATIC_DIR / "positions.html", headers={"Cache-Control": "no-cache"})


@app.get("/journals")
def journals_page() -> FileResponse:
    """Every AI agent's journal, side by side or as one merged stream."""
    return FileResponse(STATIC_DIR / "journals.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/accounts")
def list_accounts() -> list[dict]:
    with get_session() as s:
        return [
            {
                "name": a.name,
                "kind": a.kind.value,
                "is_default": bool(a.is_default),
                "portfolios": [p.name for p in service.list_portfolios(s, account=a)],
            }
            for a in service.list_accounts(s)
        ]


@app.post("/api/accounts/{name}/rename")
def rename_account(name: str, body: RenameAccount) -> dict:
    with get_session() as s:
        try:
            acct = service.get_account(s, name)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))
        try:
            service.rename_account(s, acct, body.name)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        return {"name": acct.name}


@app.post("/api/accounts/{name}/default")
def set_default_account(name: str) -> dict:
    """Make this the account the dashboard opens with."""
    with get_session() as s:
        try:
            acct = service.get_account(s, name)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))
        service.set_default_account(s, acct)
        return {"name": acct.name, "is_default": True}


@app.post("/api/accounts")
def create_account(body: CreateAccount) -> dict:
    with get_session() as s:
        try:
            a = service.create_account(s, body.name)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        return {"name": a.name, "kind": a.kind.value}


@app.get("/api/portfolios")
def list_portfolios(account: str | None = None) -> list[dict]:
    with get_session() as s:
        acct = None
        if account:
            try:
                acct = service.get_account(s, account)
            except service.PortfolioError as exc:
                raise HTTPException(404, str(exc))
        return [
            {"name": p.name, "initial_cash": p.initial_cash}
            for p in service.list_portfolios(s, account=acct)
        ]


@app.post("/api/portfolios")
def create_portfolio(body: CreatePortfolio) -> dict:
    with get_session() as s:
        try:
            acct = service.get_account(s, body.account)
            p = service.create_portfolio(s, body.name, body.cash, account=acct)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        return {"name": p.name, "cash": body.cash, "account": body.account}


def _portfolio_snapshot(p) -> dict:
    """Cash, live-valued positions, and totals for one portfolio.

    Shared by /api/portfolios/{name} and the fleet-wide /api/context so both
    describe a portfolio the same way.
    """
    cash = service.cash_balance(p)
    rows = []
    holdings = 0.0
    held = service.positions(p)

    # Warm the quote cache for all positions concurrently: a cold cache
    # otherwise serializes one upstream call per ticker, which is the
    # difference between a snappy and a multi-second portfolio load.
    def _try_quote(t: str) -> Quote | None:
        try:
            return cached_quote(t)
        except MarketDataError:
            return None

    from concurrent.futures import ThreadPoolExecutor

    quotes: dict[str, Quote | None] = {}
    if held:
        with ThreadPoolExecutor(max_workers=min(8, len(held))) as ex:
            tickers = [pos.ticker for pos in held]
            quotes = dict(zip(tickers, ex.map(_try_quote, tickers)))

    for pos in held:
        price = prev_close = None
        q = quotes.get(pos.ticker)
        if q is not None:
            if q.price is not None and math.isfinite(q.price):
                price = q.price
            prev_close = pinned_previous_close(pos.ticker, q.previous_close)
        mkt = pos.quantity * price if price is not None else None
        if mkt is not None:
            holdings += mkt
        rows.append(
            {
                "ticker": pos.ticker,
                "quantity": pos.quantity,
                "avg_cost": pos.avg_cost,
                "price": price,
                "previous_close": prev_close,
                "market_value": mkt,
                "unrealized_pl": (mkt - pos.cost_basis) if mkt is not None else None,
                "unrealized_pl_pct": (
                    (mkt - pos.cost_basis) / pos.cost_basis * 100
                    if mkt is not None and pos.cost_basis
                    else None
                ),
            }
        )
    total = cash + holdings
    return {
        "name": p.name,
        "cash": cash,
        "holdings_value": holdings,
        "total_value": total,
        "initial_cash": p.initial_cash,
        "total_pl": total - p.initial_cash,
        "total_pl_pct": (
            (total - p.initial_cash) / p.initial_cash * 100 if p.initial_cash else None
        ),
        "created_at": service._aware(p.created_at).isoformat(),
        "positions": rows,
    }


@app.get("/api/portfolios/{name}")
def portfolio_detail(name: str) -> dict:
    """Cash, live-valued positions, and totals for one portfolio."""
    with get_session() as s:
        try:
            p = service.get_portfolio(s, name)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))
        return _portfolio_snapshot(p)


# Duplicate-fill guard for POST /api/trade: a second identical order (same
# portfolio + ticker + side + quantity) within _DUP_TRADE_WINDOW_S of an
# accepted one is refused with 409 instead of filling again (Rocket double-sold
# MU on a client retry). In-memory and per process: it resets on restart and
# covers only this endpoint; the AI trader and the CLI call the service directly.
_DUP_TRADE_WINDOW_S = 60.0
_RECENT_TRADES: dict[tuple, float] = {}
_RECENT_TRADES_LOCK = Lock()


def _reserve_trade(key: tuple, now: float | None = None) -> bool:
    """Claim *key* for the window; False when an identical order was accepted
    within it. Check-and-insert is one critical section so two overlapping
    identical requests cannot both pass."""
    now = time.monotonic() if now is None else now
    with _RECENT_TRADES_LOCK:
        for k, seen in list(_RECENT_TRADES.items()):
            if now - seen >= _DUP_TRADE_WINDOW_S:
                del _RECENT_TRADES[k]
        if key in _RECENT_TRADES:
            return False
        _RECENT_TRADES[key] = now
        return True


def _release_trade(key: tuple) -> None:
    """Drop a reservation whose order did not go through, so a retry can."""
    with _RECENT_TRADES_LOCK:
        _RECENT_TRADES.pop(key, None)


@app.post("/api/trade")
def trade(body: TradeRequest, authorization: str | None = Header(None)) -> dict:
    """Execute at the live price — or, when the market is closed, queue the
    order to fill at the open.

    Trading on a token-protected account's portfolio requires that account's
    token (same opt-in model as the journal); no token issued → open."""
    from ..db.models import PendingOrder

    try:
        side = TradeSide(body.side.upper())
    except ValueError:
        raise HTTPException(400, "side must be BUY or SELL")
    with get_session() as s:
        try:
            p = service.get_portfolio(s, body.portfolio)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))
        if p.account:
            _require_account_auth(s, p.account, authorization)
        dup_key = (p.id, body.ticker.strip().upper(), side, body.quantity)
        if not _reserve_trade(dup_key):
            raise HTTPException(
                409,
                f"Duplicate order: an identical {side.value} of {body.quantity:g} "
                f"{body.ticker.strip().upper()} on {p.name} was accepted within "
                f"the last {_DUP_TRADE_WINDOW_S:g}s and was not filled again.",
            )
        try:
            result = service.place_order(
                s, p, body.ticker, side, body.quantity, note=body.note
            )
        except service.PortfolioError as exc:
            _release_trade(dup_key)
            raise HTTPException(400, str(exc))
        except MarketDataError as exc:
            _release_trade(dup_key)
            raise HTTPException(502, str(exc))
        except BaseException:
            _release_trade(dup_key)
            raise
        _perf_cache.clear()  # the ledger changed — cached windows are stale
        if isinstance(result, PendingOrder):
            return {
                "queued": True,
                "order_id": result.id,
                "ticker": result.ticker,
                "side": result.side.value,
                "quantity": result.quantity,
                "note": result.note,
                "cash": service.cash_balance(p),
            }
        return {
            "queued": False,
            "ticker": result.ticker,
            "side": result.side.value,
            "quantity": result.quantity,
            "price": result.price,
            "note": result.note,
            "cash": service.cash_balance(p),
        }


@app.get("/api/orders")
def list_orders(portfolio: str) -> list[dict]:
    """Queued orders for a portfolio (awaiting market open)."""
    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))
        return [
            {
                "id": o.id,
                "ticker": o.ticker,
                "side": o.side.value,
                "quantity": o.quantity,
                # _aware: naive SQLite timestamps parse as local time in JS
                "created_at": service._aware(o.created_at).isoformat(),
            }
            for o in service.list_pending_orders(s, p)
        ]


@app.delete("/api/orders/{order_id}")
def cancel_order(order_id: int, authorization: str | None = Header(None)) -> dict:
    from ..db.models import PendingOrder

    with get_session() as s:
        order = s.get(PendingOrder, order_id)
        if not order:
            raise HTTPException(404, f"No order #{order_id}.")
        acct = order.portfolio.account if order.portfolio else None
        if acct:  # token-protected account → cancelling needs its token
            _require_account_auth(s, acct, authorization)
        try:
            service.cancel_order(s, order)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        return {"id": order_id, "status": "CANCELLED"}


@app.get("/api/market")
def market_status() -> dict:
    from ..data.market import MARKET_TZ, is_us_market_open

    out = {"open": is_us_market_open(), "market_timezone": str(MARKET_TZ)}
    # Regime gauge for the header chip. Best-effort: no VIX → chip hidden,
    # never an error (same degrade contract as every other quote path).
    try:
        v = cached_quote("^VIX")
        out["vix"] = {"level": v.price, "change_pct": v.change_pct}
    except Exception:
        out["vix"] = None
    return out


@app.get("/api/settings")
def settings() -> dict:
    """Server-side display settings the dashboard should adopt."""
    from ..config import load_config
    from ..data.market import MARKET_TZ

    cfg = load_config()
    return {
        # None → the browser picks its own local zone
        "timezone": cfg.timezone,
        "market_timezone": str(MARKET_TZ),
    }


@app.get("/api/quote/{ticker}")
def quote(ticker: str) -> dict:
    try:
        q = cached_quote(ticker)
    except MarketDataError as exc:
        raise HTTPException(404, str(exc))
    return {
        "ticker": q.ticker,
        "name": q.name,
        "price": q.price,
        "currency": q.currency,
        "previous_close": pinned_previous_close(q.ticker, q.previous_close),
        "change": q.change,
        "change_pct": q.change_pct,
    }


# range → (yfinance period, interval)
_RANGES = {
    "1D": ("1d", "5m"),
    "5D": ("5d", "30m"),
    "1M": ("1mo", "1d"),
    "6M": ("6mo", "1d"),
    "1Y": ("1y", "1d"),
}


_HIST_TTL = 60.0
_hist_cache: dict[tuple[str, str], tuple[float, dict]] = {}


@app.get("/api/history/{ticker}")
def history(ticker: str, range: str = "1D") -> dict:
    """Closes for the chart. Intraday granularity for short ranges.

    Cached for a minute per (ticker, range); serves the stale copy when the
    upstream (Yahoo) errors or rate-limits.
    """
    if range not in _RANGES:
        raise HTTPException(400, f"range must be one of {sorted(_RANGES)}")
    ticker = ticker.strip().upper()
    key = (ticker, range)
    now = time.monotonic()
    hit = _hist_cache.get(key)
    if hit and now - hit[0] < _HIST_TTL:
        return hit[1]

    period, interval = _RANGES[range]
    import yfinance as yf

    try:
        df = yf.Ticker(ticker).history(period=period, interval=interval)
    except Exception:
        if hit:
            return hit[1]  # stale beats an error
        raise HTTPException(503, "Market data rate-limited — try again shortly.")
    if df.empty:
        if hit:
            return hit[1]
        raise HTTPException(404, f"No history for '{ticker}'.")
    closes = df["Close"].dropna()
    payload = {
        "ticker": ticker,
        "range": range,
        "points": [
            {"t": int(ts.timestamp() * 1000), "close": float(v)}
            for ts, v in closes.items()
        ],
    }
    _hist_cache[key] = (now, payload)
    return payload


# --------------------------------------------------------------------------- #
# Performance (windowed gain/loss + value series for the chart)
# --------------------------------------------------------------------------- #
# One reconstruction fans out into ~3 upstream history calls per ticker, so a
# computed window is cached briefly (and served stale on upstream failure —
# same degrade contract as quotes/history). Both dashboards poll this.
_PERF_TTL = 120.0
_perf_cache: dict[tuple, tuple[float, dict]] = {}


@app.get("/api/performance")
def performance_api(
    portfolio: str,
    date_from: str | None = None,
    date_to: str | None = None,
    tz: str | None = None,
) -> dict:
    """Windowed gain/loss. ``tz`` (IANA name) sets the day boundaries; it
    defaults to the server's configured reporting zone."""
    from datetime import date as _date

    from ..config import load_config, resolve_tz
    from ..portfolio import performance as perf

    def parse(v: str) -> _date:
        try:
            return datetime.strptime(v, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(400, f"Invalid date '{v}'; use YYYY-MM-DD.")

    if tz:
        zone = resolve_tz(tz)
        if zone is None:
            raise HTTPException(400, f"Unknown timezone '{tz}'.")
    else:
        zone = load_config().tzinfo

    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))

        end = parse(date_to) if date_to else datetime.now(zone).date()
        if date_from:
            start = parse(date_from)
        else:  # "All": since the portfolio existed (or its earliest trade)
            candidates = [p.created_at.date()] + [t.executed_at.date() for t in p.trades]
            start = min(candidates)
        if end < start:
            raise HTTPException(400, "date_to must be on or after date_from.")
        if (end - start).days > 1100:
            raise HTTPException(400, "Window too large (max ~3 years).")

        key = (p.name, start.isoformat(), end.isoformat(), str(zone))
        now = time.monotonic()
        hit = _perf_cache.get(key)
        if hit and now - hit[0] < _PERF_TTL:
            return hit[1]
        try:
            report = perf.performance(p, start, end, tz=zone)
            series = perf.value_series(p, start, end, tz=zone)
        except MarketDataError:
            if hit:  # upstream hiccup: a stale window beats a 502
                return hit[1]
            raise HTTPException(503, "Market data rate-limited — try again shortly.")
        # Benchmark closes for beta — best-effort, {} when the index is
        # rate-limited, so the report itself never depends on it.
        bench_closes = perf.benchmark_closes(perf.DEFAULT_BENCHMARK, start, end)
        payload = {
            "portfolio": report.portfolio,
            "start": report.start.isoformat(),
            "end": report.end.isoformat(),
            "start_value": report.start_value,
            "end_value": report.end_value,
            "total_gain": report.total_gain,
            "total_gain_pct": report.total_gain_pct,
            "by_ticker": [
                {
                    "ticker": t.ticker,
                    "start_value": t.start_value,
                    "end_value": t.end_value,
                    "net_invested": t.net_invested,
                    "gain": t.gain,
                    "gain_pct": t.gain_pct,
                    # Live price — also covers tickers sold out of the window,
                    # which aren't in the positions feed.
                    "price": _live_price(t.ticker),
                }
                for t in report.by_ticker
                if t.start_value or t.end_value or t.net_invested
            ],
            "series": series,
            # Benchmark leg: absolute return is not a verdict on its own.
            "benchmark": report.benchmark,
            "benchmark_return_pct": report.benchmark_return_pct,
            "alpha_pct": report.alpha_pct,
            "risk": _risk_payload(perf.risk_metrics(series, benchmark=bench_closes)),
            "monthly": perf.monthly_returns(series),
            "exposure": _exposure_payload(report),
        }
        _perf_cache[key] = (now, payload)
        return payload


def _exposure_payload(report) -> dict:
    """Where the money sits at the window's end: cash vs invested, and how
    concentrated the invested part is. A high Sharpe on a book that is 90%
    cash is a cash statistic, not a stock-picking one."""
    total = report.end_value
    held = [(t.ticker, t.end_value) for t in report.by_ticker if t.end_value > 0]
    invested = sum(v for _, v in held)
    top = max(held, key=lambda kv: kv[1], default=None)
    # Herfindahl index of holdings weights: 1.0 = one position, 1/n = equal.
    hhi = (
        sum((v / invested) ** 2 for _, v in held) if invested > 0 else None
    )
    return {
        "cash": total - invested,
        "cash_pct": (total - invested) / total * 100 if total > 0 else None,
        "invested_pct": invested / total * 100 if total > 0 else None,
        "positions": len(held),
        "top_ticker": top[0] if top else None,
        "top_weight_pct": top[1] / total * 100 if top and total > 0 else None,
        "concentration": hhi,
    }


def _risk_payload(risk) -> dict:
    """Serialize RiskMetrics for JSON (all values are plain floats or None)."""
    return {
        "days": risk.days,
        "total_return_pct": risk.total_return_pct,
        "annualized_return_pct": risk.annualized_return_pct,
        "volatility_pct": risk.volatility_pct,
        "sharpe": risk.sharpe,
        "sortino": risk.sortino,
        "calmar": risk.calmar,
        "max_drawdown_pct": risk.max_drawdown_pct,
        "max_drawdown_value": risk.max_drawdown_value,
        "peak_date": risk.peak_date,
        "trough_date": risk.trough_date,
        "recovery_date": risk.recovery_date,
        "current_drawdown_pct": risk.current_drawdown_pct,
        "days_since_peak": risk.days_since_peak,
        "best_day_pct": risk.best_day_pct,
        "worst_day_pct": risk.worst_day_pct,
        "positive_days": risk.positive_days,
        "negative_days": risk.negative_days,
        "beta": risk.beta,
        "correlation": risk.correlation,
        "benchmark_days": risk.benchmark_days,
    }


@app.get("/api/realized")
def realized_api(portfolio: str, limit: int = 100) -> dict:
    """Closed round-trips and their aggregate stats.

    Read-only and derived from the trade ledger, so it needs no market data and
    cannot be rate-limited. Open like the other portfolio reads.
    """
    with get_session() as s:
        try:
            p = service.get_portfolio(s, portfolio)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))

        summary = service.realized_summary(p)
        lots = sorted(summary.lots, key=lambda lot: lot.closed_at, reverse=True)
        return {
            "portfolio": p.name,
            "realized_pnl": summary.realized_pnl,
            "trade_count": summary.trade_count,
            "wins": len(summary.wins),
            "losses": len(summary.losses),
            "win_rate_pct": summary.win_rate_pct,
            "gross_profit": summary.gross_profit,
            "gross_loss": summary.gross_loss,
            "avg_win": summary.avg_win,
            "avg_loss": summary.avg_loss,
            "profit_factor": summary.profit_factor,
            "avg_holding_days": summary.avg_holding_days,
            "expectancy": summary.expectancy,
            "payoff_ratio": summary.payoff_ratio,
            "largest_win": summary.largest_win,
            "largest_loss": summary.largest_loss,
            "max_win_streak": summary.max_win_streak,
            "max_loss_streak": summary.max_loss_streak,
            "median_holding_days_wins": summary.median_holding_days_wins,
            "median_holding_days_losses": summary.median_holding_days_losses,
            "by_ticker": summary.by_ticker(),
            "lots": [
                {
                    "ticker": lot.ticker,
                    "quantity": lot.quantity,
                    "avg_cost": lot.avg_cost,
                    "price": lot.price,
                    "fees": lot.fees,
                    "cost": lot.cost,
                    "proceeds": lot.proceeds,
                    "pnl": lot.pnl,
                    "pnl_pct": lot.pnl_pct,
                    "holding_days": lot.holding_days,
                    "opened_at": lot.opened_at.isoformat() if lot.opened_at else None,
                    "closed_at": lot.closed_at.isoformat(),
                    "note": lot.note,
                }
                for lot in lots[: max(0, limit)]
            ],
        }


# --------------------------------------------------------------------------- #
# Live price stream (WebSocket push to the dashboard)
# --------------------------------------------------------------------------- #
@app.websocket("/ws/prices")
async def ws_prices(ws: WebSocket) -> None:
    """Push live ticks. Client sends {"subscribe": ["AAPL", ...]} (replaceable);
    server pushes {"ticker", "price", "change_pct", "at"} as ticks arrive."""
    await ws.accept()
    q = price_hub.attach()

    async def sender() -> None:
        while True:
            await ws.send_json(await q.get())

    send_task = asyncio.create_task(sender())
    try:
        while True:
            data = await ws.receive_json()
            subs = [s for s in (data.get("subscribe") or []) if isinstance(s, str)][:50]
            if subs:
                await price_hub.subscribe(subs)
                for t in subs:  # replay latest known tick immediately
                    # fresh-only: replaying an old tick as "live" once showed a
                    # 36h-old price straight through a 10% crash
                    tick = price_hub.latest_fresh(t.strip().upper())
                    if tick:
                        try:
                            q.put_nowait(tick)
                        except asyncio.QueueFull:
                            pass
    except WebSocketDisconnect:
        pass
    finally:
        send_task.cancel()
        price_hub.detach(q)


@app.post("/api/dev/tick")
def dev_tick(body: dict) -> dict:
    """Inject a synthetic tick (testing only; requires STOCK_AGENT_DEV=1)."""
    import os

    if os.getenv("STOCK_AGENT_DEV") != "1":
        raise HTTPException(404, "Not Found")
    tick = {
        "ticker": str(body["ticker"]).upper(),
        "price": float(body["price"]),
        "change_pct": body.get("change_pct"),
        "at": datetime.now(timezone.utc).isoformat(),
    }
    price_hub.push(tick)
    return tick


# --------------------------------------------------------------------------- #
# Journal & activity timeline
# --------------------------------------------------------------------------- #
@app.get("/api/journal")
def journal_timeline(
    account: str, limit: int = 50, authorization: str | None = Header(None)
) -> list[dict]:
    """Unified feed: journal entries + activity + trades, newest first.

    Human accounts' journals are private (token required once one is issued).
    AI accounts' journals are open to read — they exist for observability —
    but writing to them still requires the agent's token.
    """
    from ..db.models import AccountKind

    with get_session() as s:
        try:
            acct = service.get_account(s, account)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))
        if acct.kind is not AccountKind.AI:
            _require_account_auth(s, acct, authorization)
        return service.timeline(s, acct, limit=min(limit, 200))


@app.get("/api/journal/agents")
def journal_agents(limit: int = 100) -> dict:
    """Every AI agent's timeline in one feed, newest first.

    Open to read like the per-agent journal (AI journals exist for
    observability). ``limit`` caps entries *per agent*, not overall."""
    from collections import Counter

    from ..db.models import AccountKind

    per_agent = min(max(limit, 1), 200)
    with get_session() as s:
        agents = [a for a in service.list_accounts(s) if a.kind is AccountKind.AI]
        items = service.fleet_timeline(s, agents, limit_per_account=per_agent)
        counts = Counter(i["account"] for i in items)
        return {
            "accounts": [
                {
                    "name": a.name,
                    "kind": a.kind.value,
                    "portfolios": [p.name for p in service.list_portfolios(s, account=a)],
                    "entries": counts.get(a.name, 0),
                }
                for a in agents
            ],
            "items": items,
        }


@app.post("/api/journal")
def journal_add(
    body: CreateJournalNote, authorization: str | None = Header(None)
) -> dict:
    with get_session() as s:
        try:
            acct = service.get_account(s, body.account)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        _require_account_auth(s, acct, authorization)
        try:
            e = service.add_journal_entry(s, acct, body.body, title=body.title)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        return {"id": e.id, "at": service._aware(e.created_at).isoformat()}


@app.post("/api/journal/summarize")
def journal_summarize() -> dict:
    """Summarize one batch (up to 10 entries) now, and report how many entries
    still need a decision so the caller can loop through a backlog with visible
    progress. Requires ANTHROPIC_API_KEY."""
    from ..ai.summarizer import remaining_count, summarize_missing

    cfg = load_config()
    if not cfg.ai_enabled:
        raise HTTPException(
            400, "Journal summaries need ANTHROPIC_API_KEY. Set it in .env."
        )
    with get_session() as s:
        done = summarize_missing(s, limit=10, config=cfg)
        remaining = remaining_count(s)
    return {"summarized": done, "remaining": remaining}


@app.post("/api/analyze")
def api_analyze(body: AnalyzeRequest) -> dict:
    """AI analysis + projection for a ticker, returned as markdown. Needs an
    AI credential (ANTHROPIC_API_KEY or the OAuth token). Educational only."""
    from ..ai.analyst import AIUnavailableError
    from ..ai.analyst import analyze as run_analysis

    try:
        report = run_analysis(
            body.ticker, horizon=body.horizon, lookback_days=body.lookback_days
        )
    except AIUnavailableError as exc:
        raise HTTPException(400, str(exc))
    except MarketDataError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # surface model/data errors readably
        raise HTTPException(502, f"Analysis failed: {exc}")
    return {"ticker": body.ticker.upper(), "markdown": report}


# --------------------------------------------------------------------------- #
# AI trader
# --------------------------------------------------------------------------- #
def _resolve_ai_account(s, selector: str | None = None):
    """The named AI account, or the default AI account.

    ``selector`` accepts the account name or the portfolio name. Unknown names
    are 404; a real account that simply is not an AI account is 400 — the
    distinction matters when a scheduler is misconfigured.
    """
    try:
        return service.resolve_ai_account(s, selector)
    except service.PortfolioError as exc:
        raise HTTPException(400 if "not an AI account" in str(exc) else 404, str(exc))


def _resolve_ai(s, selector: str | None = None):
    """(account, portfolio) for the named AI fund, or the default AI fund."""
    acct = _resolve_ai_account(s, selector)
    try:
        return acct, service.ai_portfolio(s, acct)
    except service.PortfolioError as exc:
        raise HTTPException(500, str(exc))


def _ai_portfolio(s, selector: str | None = None):
    return _resolve_ai(s, selector)[1]


def _require_account_auth(s, acct, authorization: str | None) -> None:
    """Opt-in privacy: if the account has a token issued, require it (Bearer).
    If no token was ever issued, the endpoint stays open for local use."""
    if not acct.api_token_hash:
        return
    token = (authorization or "").removeprefix("Bearer").strip()
    authed = service.authenticate_token(s, token)
    if not authed or authed.id != acct.id:
        raise HTTPException(
            401,
            f"Account '{acct.name}' is token-protected: send Authorization: "
            "Bearer <token> (issue one with `stock-agent token issue <account>`).",
        )


def _require_ai_auth(s, authorization: str | None, acct=None) -> None:
    """Authenticate against the fund being targeted, not 'the' AI account.

    With several AI funds, one fund's token must not authorize a round on
    another — _require_account_auth compares account ids, so passing the
    resolved account here is what keeps them isolated.
    """
    _require_account_auth(s, acct or service.get_ai_account(s), authorization)


@app.post("/api/ai/run")
def ai_run(body: AIRunRequest, authorization: str | None = Header(None)) -> dict:
    """One AI trading round on the AI Trader's own fund."""
    from ..ai.analyst import AIUnavailableError
    from ..ai.trader import run_ai_trader

    with get_session() as s:
        acct, p = _resolve_ai(s, body.fund)
        _require_ai_auth(s, authorization, acct)
        try:
            result = run_ai_trader(s, p, watchlist=body.watchlist)
            _perf_cache.clear()  # the round may have traded
            _notify_round_bg(_scorecard_key(acct.name), result)
            return result
        except AIUnavailableError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:  # surface model/data errors readably
            raise HTTPException(502, f"AI trading round failed: {exc}")


@app.get("/api/ai/status")
def ai_status() -> dict:
    """Auto-trading scheduler state (built-in loop only)."""
    return _ai_status


@app.get("/api/ai/funds")
def ai_funds() -> list[dict]:
    """Every AI fund and the name a scheduler should pass as ``fund``.

    Open, like the other AI observability reads. ``is_default`` marks the fund
    used when a caller omits the selector.
    """
    with get_session() as s:
        accounts = service.list_ai_accounts(s)
        default_id = accounts[0].id if accounts else None
        out = []
        for acct in accounts:
            folios = service.list_portfolios(s, account=acct)
            out.append(
                {
                    "account": acct.name,
                    "portfolio": folios[0].name if folios else None,
                    "is_default": acct.id == default_id,
                    "token_required": bool(acct.api_token_hash),
                    "trades": len(folios[0].trades) if folios else 0,
                }
            )
        return out


@app.get("/api/ai/trades")
def ai_trades(limit: int = 20, fund: str | None = None) -> list[dict]:
    """An AI fund's recent trades, with rationale (open — observability).

    ``fund`` selects by account or portfolio name; omitted → the default fund.
    """
    with get_session() as s:
        p = _ai_portfolio(s, fund)
        trades = sorted(p.trades, key=lambda t: t.executed_at, reverse=True)[:limit]
        return [
            {
                "ticker": t.ticker,
                "side": t.side.value,
                "quantity": t.quantity,
                "price": t.price,
                "note": t.note,
                "executed_at": service._aware(t.executed_at).isoformat(),
            }
            for t in trades
        ]


# --------------------------------------------------------------------------- #
# Projections: a fund's call on where a ticker is heading, and why
# --------------------------------------------------------------------------- #
@app.post("/api/ai/project")
def ai_project(body: ProjectRequest, authorization: str | None = Header(None)) -> dict:
    """Ask an AI fund where a ticker is heading over the horizon, and why.

    The call is made from the fund's seat (its position, trade rationale and
    journal mentions are in the prompt) and recorded in its journal as a
    ``projection`` entry. Gated like /api/ai/run: the fund's own token when one
    is issued. Uses the analyst's credential flag — ANTHROPIC_API_KEY, or the
    Claude Code OAuth token when STOCK_AGENT_USE_OAUTH_TOKEN is on. Educational
    simulation, not advice.
    """
    from ..ai.analyst import AIUnavailableError
    from ..ai.projection import project

    with get_session() as s:
        acct = _resolve_ai_account(s, body.fund)
        _require_ai_auth(s, authorization, acct)
        try:
            return project(
                s,
                acct,
                body.ticker,
                horizon_sessions=body.horizon_sessions,
                lookback_days=body.lookback_days,
            )
        except AIUnavailableError as exc:
            raise HTTPException(400, str(exc))
        except MarketDataError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:  # surface model/data errors readably
            raise HTTPException(502, f"Projection failed: {exc}")


@app.get("/api/ai/projections")
def ai_projections(
    fund: str | None = None, ticker: str | None = None, limit: int = 20, progress: int = 1
) -> list[dict]:
    """Recent projections, newest first (open — observability, like /api/ai/trades).

    ``fund`` selects one AI fund by account or portfolio name; omitted → every
    AI fund. ``ticker`` narrows to one symbol. With ``progress=1`` (default)
    each item also carries ``price_now`` / ``move_pct`` / ``on_track`` from the
    quote cache: how the call is doing so far, not a final grade.
    """
    from ..ai.projection import list_projections, public_projection
    from ..ai.projection import progress as _progress

    limit = max(1, min(limit, 200))
    with get_session() as s:
        if fund:
            ids = [_resolve_ai_account(s, fund).id]
        else:
            ids = [a.id for a in service.list_ai_accounts(s)]
        items = [
            public_projection(e)
            for e in list_projections(s, account_ids=ids, ticker=ticker, limit=limit)
        ]
    if progress:
        prices: dict[str, float | None] = {}
        for it in items:
            t = it["ticker"]
            if t not in prices:
                prices[t] = _live_price(t)
            it.update(_progress(it, prices[t]))
    return items


# --------------------------------------------------------------------------- #
# Decision scorecard (ops/decision_ledger.py, run out of process)
# --------------------------------------------------------------------------- #
# The ledger calls this server back over HTTP (/api/history, /api/ai/trades,
# /api/journal), so it must never run on the event loop: the handler is a plain
# ``def`` (FastAPI runs it in the threadpool) and the ledger is a subprocess on
# the venv python, not an import of ops/round_context into this process. One
# run takes ~2 s and ~15 history calls, so results are cached per fund for 30
# minutes; ``?refresh=1`` bypasses the cache. The ``text`` lines are exactly
# the block the funds' Friday retro reads.
_SCORECARD_FUNDS: dict[str, tuple[str, str]] = {  # key -> (portfolio, account); mirrors ops/round_context.FUNDS
    "ai": ("AI Fund", "AI Trader"),
    "steady": ("Steady AI Fund", "Steady AI Trader"),
    "cruise": ("Cruise AI Fund", "Cruise AI Trader"),
    "bold": ("Bold AI Fund", "Bold AI Trader"),
    "rocket": ("Rocket AI Fund", "Rocket AI Trader"),
    # 2026-11-05: Agentic has no Claude scheduled prompt and no ops/round_context
    # token, so it trades in-app only. It is here so its rounds resolve a notify
    # fund key instead of being skipped with "account has no notify fund key";
    # ``/api/scorecard?fund=agentic`` consequently 503s (decision_ledger.py has no
    # such fund) where it used to 404.
    "agentic": ("Agentic AI Native Fund", "Agentic AI Native Trader"),
}
_SCORECARD_TTL = 30 * 60.0
_scorecard_cache: dict[str, tuple[float, dict]] = {}
_scorecard_lock = Lock()
_REPO_ROOT = Path(__file__).resolve().parents[3]
_LEDGER = _REPO_ROOT / "ops" / "decision_ledger.py"


def _scorecard_key(selector: str | None) -> str | None:
    """Fund key for ``fund=`` given as the key, the portfolio name or the account name."""
    sel = (selector or "").strip().lower()
    for key, (portfolio, account) in _SCORECARD_FUNDS.items():
        if sel in (key, portfolio.lower(), account.lower()):
            return key
    return None


def _run_ledger(key: str) -> dict:
    """``ops/decision_ledger.py <key> --json`` on the venv python; raises on any failure."""
    py = _REPO_ROOT / ".venv" / "bin" / "python"
    cmd = [str(py) if py.exists() else sys.executable, str(_LEDGER), key, "--json"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=str(_REPO_ROOT))
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError(f"decision_ledger exited {r.returncode}: " + " | ".join(tail))
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("decision_ledger printed nothing")
    return json.loads(lines[-1])


# --------------------------------------------------------------------------- #
# Trade notifications for in-app rounds (ops/notify.py, run out of process)
# --------------------------------------------------------------------------- #
# The Claude desktop rounds notify email-en / email-ja / LINE through
# ops/notify.py; rounds run inside this server (the auto-trade loop and
# POST /api/ai/run) traded silently. Same payload shape and the same subject
# conventions as a desktop trade notification, so both arrive looking alike.
# Downstream only, by design: no notification can touch the round, the loop or
# the API response — it runs in a daemon thread, with a subprocess timeout, and
# every failure is a log warning.
#
# Only the EN body is the trader's own prose. The in-app round has no translator
# (that would mean a second model call inside the request), so the JA and ZH
# bodies carry localized headers plus the language-neutral fill lines, and the
# rationale as written — in English, labelled as such.
_NOTIFY = _REPO_ROOT / "ops" / "notify.py"
# notify.py can legitimately take minutes: up to 90s waiting for the cross-fund
# Mail lock, then 75s confirming the messages left Mail's outbox.
_NOTIFY_TIMEOUT = 300.0
_JA_FUND_LABEL = {"ai": "AIファンド"}  # the only fund with a Japanese label in the prompts
_NOTIFY_TEXT = {
    "en": {"account": "Account", "trade": "trade", "trades": "Trades",
           "queued": "queued for the open", "shares": "shares",
           "why": "Rationale", "tldr": "TL;DR",
           "counts": "%(executed)d executed, %(queued)d queued for the open"},
    "ja": {"account": "口座", "trade": "取引", "trades": "取引",
           "queued": "寄り付きで執行予定", "shares": "株",
           "why": "判断理由 (英語原文)", "tldr": "要点",
           "counts": "約定 %(executed)d 件、寄り付き待ち %(queued)d 件"},
    "zh": {"account": "帳戶", "trade": "交易", "trades": "交易",
           "queued": "等待開盤執行", "shares": "股",
           "why": "理由 (英文原文)", "tldr": "摘要",
           "counts": "已成交 %(executed)d 筆、等待開盤 %(queued)d 筆"},
}


def _notify_trades(result: dict) -> list[dict]:
    """The round's decisions that actually moved: filled or queued for the open."""
    return [d for d in result.get("decisions") or [] if d.get("executed") or d.get("queued")]


def _notify_body(lang: str, label: str, subject: str, result: dict, traded: list[dict]) -> str:
    t = _NOTIFY_TEXT[lang]
    counts = t["counts"] % {
        "executed": sum(1 for d in traded if d.get("executed")),
        "queued": sum(1 for d in traded if d.get("queued")),
    }
    fills = []
    for d in traded:
        qty = f" {d['quantity']:g} {t['shares']}" if d.get("quantity") else ""
        tail = (f" @ {d['price']:,.2f}" if d.get("price")
                else f" — {t['queued']}" if d.get("queued") else "")
        fills.append(f"{d['ticker']} {d['action']}{qty}{tail}")
    lines = [f"{t['account']}: {label}", subject, "", t["tldr"], f"- {counts}"]
    lines += [f"- {f}" for f in fills]
    lines += ["", "-" * 40, ""]
    if result.get("summary"):
        lines += [str(result["summary"]), ""]
    lines.append(f"{t['trades']}:")
    for d, fill in zip(traded, fills):
        lines += [fill, f"  {t['why']}: {d.get('rationale') or '-'}"]
    return "\n".join(lines)


def _trade_notification(fund_key: str, result: dict) -> dict | None:
    """The notify.py payload for this round, or None on a pure-HOLD round."""
    traded = _notify_trades(result)
    if not traded:
        return None
    label = _SCORECARD_FUNDS[fund_key][0]  # mirrors notify.FUND_LABEL
    ja_label = _JA_FUND_LABEL.get(fund_key, label)
    parts = ", ".join(dict.fromkeys(f"{d['ticker']} {d['action']}" for d in traded))
    subjects = {
        "en": f"{label} {_NOTIFY_TEXT['en']['trade']} — {parts}",
        "ja": f"{ja_label} {_NOTIFY_TEXT['ja']['trade']} — {parts}",
        "zh": f"{label} {_NOTIFY_TEXT['zh']['trade']} — {parts}",
    }
    return {
        "kind": "trade",
        "subject_en": subjects["en"],
        "body_en": _notify_body("en", label, subjects["en"], result, traded),
        "subject_ja": subjects["ja"],
        "body_ja": _notify_body("ja", ja_label, subjects["ja"], result, traded),
        "body_zh": _notify_body("zh", label, subjects["zh"], result, traded),
    }


def _notify_round(fund_key: str | None, result: dict) -> None:
    """Notify one in-app AI round through ops/notify.py. Never raises."""
    try:
        if not fund_key:
            log.warning("trade notification skipped: account has no notify fund key")
            return
        payload = _trade_notification(fund_key, result)
        if payload is None:
            return  # nothing executed or queued — not a trade notification
        with tempfile.NamedTemporaryFile(
            mode="w", prefix=f"notify-{fund_key}-", suffix=".json",
            delete=False, encoding="utf-8",
        ) as f:
            json.dump(payload, f, ensure_ascii=False)
            path = f.name
        # The payload file belongs to notify.py from here: it deletes it when
        # every channel went out, and deliberately KEEPS it when an email needs
        # the manual Gmail fallback. Never remove it here.
        py = _REPO_ROOT / ".venv" / "bin" / "python"
        cmd = [str(py) if py.exists() else sys.executable, str(_NOTIFY), fund_key, path]
        # This process has no Claude session, so notify.py's default "session"
        # transport would compose the hand-off emails and never send them. Forced
        # per subprocess, not in notify_config.json, so a desktop session running
        # notify.py itself keeps the hand-off block it knows how to act on.
        # Spread os.environ: a bare env= would strip PATH/HOME and gog's own
        # config and keyring lookups go with them.
        env = {**os.environ, "NOTIFY_EMAIL_TRANSPORT": "gog"}
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=_NOTIFY_TIMEOUT, cwd=str(_REPO_ROOT), env=env)
        if r.returncode != 0:
            log.warning("trade notification exited %s: %s", r.returncode,
                        (r.stderr or r.stdout or "").strip()[-400:])
        else:
            log.info("trade notification sent: %s", payload["subject_en"])
    except Exception as exc:  # the trade and the journal already stand
        log.warning("trade notification failed (round unaffected): %s", exc)


def _notify_round_bg(fund_key: str | None, result: dict) -> None:
    """Hand the notification to a daemon thread so it is off the round's path."""
    try:
        Thread(target=_notify_round, args=(fund_key, result), daemon=True).start()
    except Exception as exc:
        log.warning("could not start the trade notification: %s", exc)


# --------------------------------------------------------------------------- #
# Change review (ops/change_review.py, run out of process; 2026-10-25)
# --------------------------------------------------------------------------- #
# Every approved change and how it is doing against its pre-set keep / revert
# lines. Same shape as the scorecard: a plain ``def`` handler, the tool runs as a
# subprocess on the venv python (it calls this server back for the ledger), the
# result is cached 30 minutes, ``?refresh=1`` re-measures. When a re-measure
# fails, the last saved reading (ops/change_metrics/latest.json) is served with
# ``stale: true`` instead of an error, so the panel never goes blank.
_CHANGES_TTL = 30 * 60.0
_changes_cache: list = []  # [(monotonic, payload)]
_changes_lock = Lock()
_CHANGE_REVIEW = _REPO_ROOT / "ops" / "change_review.py"
_CHANGES_LATEST = _REPO_ROOT / "ops" / "change_metrics" / "latest.json"


def _run_change_review() -> dict:
    """``ops/change_review.py snapshot`` on the venv python; raises on any failure."""
    py = _REPO_ROOT / ".venv" / "bin" / "python"
    cmd = [str(py) if py.exists() else sys.executable, str(_CHANGE_REVIEW), "snapshot"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=240, cwd=str(_REPO_ROOT))
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError(f"change_review exited {r.returncode}: " + " | ".join(tail))
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("change_review printed nothing")
    return json.loads(lines[-1])


def _changes_payload(d: dict, stale: bool = False, error: str | None = None) -> dict:
    keep = ("id", "title", "type", "funds", "effective", "review_on", "verdict", "why",
            "effect", "n", "unit", "detail", "guards", "error")
    slim = lambda items: [{k: it.get(k) for k in keep} for it in (items or [])]  # noqa: E731
    out = {"day": d.get("day"), "generated_at": d.get("generated_at"),
           "due": slim(d.get("due")), "interim": slim(d.get("interim")),
           "closed": list(d.get("closed") or []), "stale": stale}
    if error:
        out["error"] = error
    return out


@app.get("/api/changes")
def changes(refresh: int = 0) -> dict:
    """Live changes under review: due ones with a verdict, the rest as interim readings.

    Open, like the other observability reads. 503 only when the measure fails AND
    there is no saved reading to fall back on.
    """
    now = time.monotonic()
    if not refresh:
        with _changes_lock:
            hit = _changes_cache[0] if _changes_cache else None
        if hit and now - hit[0] < _CHANGES_TTL:
            return hit[1]
    try:
        payload = _changes_payload(_run_change_review())
    except Exception as exc:  # subprocess error, timeout, bad JSON
        try:
            saved = json.loads(_CHANGES_LATEST.read_text())
        except Exception:
            raise HTTPException(503, f"Change review failed: {exc}")
        payload = _changes_payload(saved, stale=True, error=str(exc)[:300])
    with _changes_lock:
        _changes_cache[:] = [(now, payload)]
    return payload


@app.get("/api/ai/scorecard")
def ai_scorecard(fund: str, refresh: int = 0) -> dict:
    """One fund's Decision Scorecard: the retro's text block plus a compact summary.

    ``fund`` is the key (``bold``), the portfolio name or the account name.
    Open, like the other AI observability reads. 404 unknown fund; 503 when
    the ledger fails (its last lines are in ``detail``).
    """
    key = _scorecard_key(fund)
    if key is None:
        raise HTTPException(404, f"Unknown fund '{fund}'.")
    now = time.monotonic()
    if not refresh:
        with _scorecard_lock:
            hit = _scorecard_cache.get(key)
        if hit and now - hit[0] < _SCORECARD_TTL:
            return hit[1]
    try:
        b = _run_ledger(key)
    except Exception as exc:  # subprocess error, timeout, bad JSON
        raise HTTPException(503, f"Decision ledger failed: {exc}")
    payload = {
        "fund": key,
        "portfolio": b.get("portfolio") or _SCORECARD_FUNDS[key][0],
        "asof": b.get("asof"),
        "since": b.get("since"),
        "generated_at": b.get("generated_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "text": list(b.get("text") or []),
        "summary": b.get("summary") or {},
    }
    with _scorecard_lock:
        _scorecard_cache[key] = (now, payload)
    return payload


# --------------------------------------------------------------------------- #
# One-call context for external assistants
# --------------------------------------------------------------------------- #
@app.get("/api/context")
def context(trades: int = 10) -> dict:
    """The whole simulator in one response: every account, its portfolios with
    live-valued positions, queued orders, recent trades, and market state.

    The dashboard assembles this view from a dozen polled endpoints, which is
    right for a page that re-renders every three seconds and wrong for a chat
    assistant that needs the current picture in a single round-trip before it
    can answer "how is the fund doing?".

    Open, like the other observability reads: everything here is already on the
    public dashboard. Tokens guard *writes* and journal reads, not totals.
    """
    trades = max(0, min(trades, 50))
    cfg = load_config()
    zone = cfg.tzinfo

    with get_session() as s:
        accounts: list[dict] = []
        fleet_value = 0.0
        fleet_initial = 0.0

        for a in service.list_accounts(s):
            folios = []
            for p in service.list_portfolios(s, account=a):
                snap = _portfolio_snapshot(p)
                snap["pending_orders"] = [
                    {
                        "id": o.id,
                        "ticker": o.ticker,
                        "side": o.side.value,
                        "quantity": o.quantity,
                        "created_at": service._aware(o.created_at).isoformat(),
                    }
                    for o in service.list_pending_orders(s, p)
                ]
                recent = sorted(p.trades, key=lambda t: t.executed_at, reverse=True)
                snap["recent_trades"] = [
                    {
                        "ticker": t.ticker,
                        "side": t.side.value,
                        "quantity": t.quantity,
                        "price": t.price,
                        # The AI trader's rationale lives here — the single most
                        # useful field when explaining what the fund has been up to.
                        "note": t.note,
                        "executed_at": service._aware(t.executed_at).isoformat(),
                    }
                    for t in recent[:trades]
                ]
                snap["trade_count"] = len(p.trades)
                folios.append(snap)
                fleet_value += snap["total_value"]
                fleet_initial += snap["initial_cash"]

            accounts.append(
                {
                    "name": a.name,
                    "kind": a.kind.value,
                    "is_default": bool(a.is_default),
                    "token_required": bool(a.api_token_hash),
                    "portfolios": folios,
                }
            )

    return {
        "generated_at": datetime.now(zone).isoformat(),
        "timezone": str(zone),
        "market": market_status(),
        "accounts": accounts,
        "fleet": {
            "total_value": fleet_value,
            "initial_cash": fleet_initial,
            "total_pl": fleet_value - fleet_initial,
            "total_pl_pct": (
                (fleet_value - fleet_initial) / fleet_initial * 100 if fleet_initial else None
            ),
        },
        "disclaimer": (
            "Paper trading on real market data. Virtual money only — no real "
            "orders are ever placed, and nothing here is investment advice."
        ),
    }

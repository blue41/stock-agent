"""FastAPI backend for the live trading dashboard.

Thin HTTP layer over the existing portfolio engine. Quotes are cached briefly
so the UI can poll without hammering the market-data provider. When
STOCK_AGENT_AI_INTERVAL is set (and an API key is present), a background loop
runs an AI trading round on a randomized cadence while the server is up.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..config import load_config
from ..data.market import MarketDataError, Quote, get_quote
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
# limits with many positions polled by multiple viewers.
_QUOTE_TTL = 10.0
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
    "next_run_at": None,
    "last_run_at": None,
    "last_summary": None,
    "last_error": None,
}


def _run_ai_round() -> dict:
    from ..ai.trader import run_ai_trader

    with get_session() as s:
        return run_ai_trader(s, _ai_portfolio(s))


async def _autotrade_loop(lo: int, hi: int, market_hours_only: bool) -> None:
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
            result = await asyncio.to_thread(_run_ai_round)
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
                for o in done:
                    log.info("queued order #%s → %s", o.id, o.status.value)
        except Exception as exc:
            log.warning("order queue processing error: %s", exc)
        await asyncio.sleep(30)


async def _summarizer_loop() -> None:
    """Digest new journal entries in the background (needs ANTHROPIC_API_KEY)."""
    from ..ai.summarizer import summarize_missing

    await asyncio.sleep(10)  # let startup settle
    while True:
        try:
            cfg = load_config()
            if cfg.ai_enabled:
                def _pass():
                    with get_session() as s:
                        return summarize_missing(s, limit=10, config=cfg)

                done = await asyncio.to_thread(_pass)
                if done:
                    log.info("summarized %s journal entr%s", done, "y" if done == 1 else "ies")
        except Exception as exc:
            log.warning("journal summarizer error: %s", exc)
        await asyncio.sleep(300)


@app.on_event("startup")
async def _startup() -> None:
    init_engine()
    # Default human account + the AI trader account (with its own fund).
    with get_session() as s:
        service.ensure_base_accounts(s)
    asyncio.create_task(_order_queue_loop())
    asyncio.create_task(_summarizer_loop())

    cfg = load_config()
    _ai_status["panel"] = cfg.show_ai_panel
    _ai_status["market_hours_only"] = cfg.ai_market_hours_only
    if cfg.ai_interval_min is None:
        _ai_status["reason"] = "STOCK_AGENT_AI_INTERVAL not set"
    elif not cfg.ai_enabled:
        _ai_status["reason"] = "ANTHROPIC_API_KEY not set"
    else:
        lo, hi = cfg.ai_interval_min
        _ai_status.update(auto=True, reason=None, interval_min=[lo, hi])
        asyncio.create_task(_autotrade_loop(lo, hi, cfg.ai_market_hours_only))
        log.info("auto-trading enabled: every %s-%s min", lo, hi)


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


class CreateJournalNote(BaseModel):
    account: str
    body: str = Field(min_length=1, max_length=5000)
    title: str | None = Field(default=None, max_length=200)


class TradeRequest(BaseModel):
    portfolio: str
    ticker: str
    side: str  # "BUY" | "SELL"
    quantity: float = Field(gt=0)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/")
def index() -> FileResponse:
    # Revalidate on every load so UI upgrades apply without a hard refresh.
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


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


@app.get("/api/portfolios/{name}")
def portfolio_detail(name: str) -> dict:
    """Cash, live-valued positions, and totals for one portfolio."""
    with get_session() as s:
        try:
            p = service.get_portfolio(s, name)
        except service.PortfolioError as exc:
            raise HTTPException(404, str(exc))

        cash = service.cash_balance(p)
        rows = []
        holdings = 0.0
        for pos in service.positions(p):
            price = _live_price(pos.ticker)   # never NaN — see _as_float
            mkt = pos.quantity * price if price is not None else None
            if mkt is not None:
                holdings += mkt
            rows.append(
                {
                    "ticker": pos.ticker,
                    "quantity": pos.quantity,
                    "avg_cost": pos.avg_cost,
                    "price": price,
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
            "positions": rows,
        }


@app.post("/api/trade")
def trade(body: TradeRequest) -> dict:
    """Execute at the live price — or, when the market is closed, queue the
    order to fill at the open."""
    from ..db.models import PendingOrder

    try:
        side = TradeSide(body.side.upper())
    except ValueError:
        raise HTTPException(400, "side must be BUY or SELL")
    with get_session() as s:
        try:
            p = service.get_portfolio(s, body.portfolio)
            result = service.place_order(s, p, body.ticker, side, body.quantity)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        except MarketDataError as exc:
            raise HTTPException(502, str(exc))
        if isinstance(result, PendingOrder):
            return {
                "queued": True,
                "order_id": result.id,
                "ticker": result.ticker,
                "side": result.side.value,
                "quantity": result.quantity,
                "cash": service.cash_balance(p),
            }
        return {
            "queued": False,
            "ticker": result.ticker,
            "side": result.side.value,
            "quantity": result.quantity,
            "price": result.price,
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
                "created_at": o.created_at.isoformat(),
            }
            for o in service.list_pending_orders(s, p)
        ]


@app.delete("/api/orders/{order_id}")
def cancel_order(order_id: int) -> dict:
    from ..db.models import PendingOrder

    with get_session() as s:
        order = s.get(PendingOrder, order_id)
        if not order:
            raise HTTPException(404, f"No order #{order_id}.")
        try:
            service.cancel_order(s, order)
        except service.PortfolioError as exc:
            raise HTTPException(400, str(exc))
        return {"id": order_id, "status": "CANCELLED"}


@app.get("/api/market")
def market_status() -> dict:
    from ..data.market import MARKET_TZ, is_us_market_open

    return {"open": is_us_market_open(), "market_timezone": str(MARKET_TZ)}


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
        "previous_close": q.previous_close,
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

        report = perf.performance(p, start, end, tz=zone)
        series = perf.value_series(p, start, end, tz=zone)
        return {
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
        return {"id": e.id, "at": e.created_at.isoformat()}


@app.post("/api/journal/summarize")
def journal_summarize() -> dict:
    """Run one summarization pass now (the background loop also does this
    every 5 minutes). Requires ANTHROPIC_API_KEY."""
    from ..ai.summarizer import summarize_missing

    cfg = load_config()
    if not cfg.ai_enabled:
        raise HTTPException(
            400, "Journal summaries need ANTHROPIC_API_KEY. Set it in .env."
        )
    with get_session() as s:
        done = summarize_missing(s, limit=10, config=cfg)
    return {"summarized": done}


# --------------------------------------------------------------------------- #
# AI trader
# --------------------------------------------------------------------------- #
def _ai_portfolio(s):
    acct = service.get_ai_account(s)
    folios = service.list_portfolios(s, account=acct)
    if not folios:
        raise HTTPException(500, "AI account has no portfolio.")
    return folios[0]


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


def _require_ai_auth(s, authorization: str | None) -> None:
    _require_account_auth(s, service.get_ai_account(s), authorization)


@app.post("/api/ai/run")
def ai_run(body: AIRunRequest, authorization: str | None = Header(None)) -> dict:
    """One AI trading round on the AI Trader's own fund."""
    from ..ai.analyst import AIUnavailableError
    from ..ai.trader import run_ai_trader

    with get_session() as s:
        _require_ai_auth(s, authorization)
        p = _ai_portfolio(s)
        try:
            return run_ai_trader(s, p, watchlist=body.watchlist)
        except AIUnavailableError as exc:
            raise HTTPException(400, str(exc))
        except Exception as exc:  # surface model/data errors readably
            raise HTTPException(502, f"AI trading round failed: {exc}")


@app.get("/api/ai/status")
def ai_status() -> dict:
    """Auto-trading scheduler state."""
    return _ai_status


@app.get("/api/ai/trades")
def ai_trades(limit: int = 20) -> list[dict]:
    """The AI fund's recent trades, with rationale (open — observability)."""
    with get_session() as s:
        p = _ai_portfolio(s)
        trades = sorted(p.trades, key=lambda t: t.executed_at, reverse=True)[:limit]
        return [
            {
                "ticker": t.ticker,
                "side": t.side.value,
                "quantity": t.quantity,
                "price": t.price,
                "note": t.note,
                "executed_at": t.executed_at.isoformat(),
            }
            for t in trades
        ]

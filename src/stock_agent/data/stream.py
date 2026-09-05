"""Live price streaming.

A single PriceHub receives ticks from one upstream source and fans them out to
any number of connected dashboard clients. Sources:

  - Yahoo Finance streamer (via yfinance's AsyncWebSocket) — default, no key
  - Finnhub trade stream — used when FINNHUB_API_KEY is set (US symbols,
    true real-time)

The hub is best-effort by design: if the upstream dies it reconnects with
backoff, and the dashboard's polling keeps working regardless.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone

from .market import _as_float

log = logging.getLogger("stock_agent.stream")


# --------------------------------------------------------------------------- #
# Message normalization (pure functions — unit tested)
# --------------------------------------------------------------------------- #
def normalize_yahoo(msg: dict) -> dict | None:
    """Yahoo streamer message → tick dict (or None if not a price message).

    Prices go through _as_float: a NaN (Yahoo rate-limiting) must become "no
    tick", not an unserializable tick that breaks the client's JSON.parse.
    """
    ticker = msg.get("id")
    price = _as_float(msg.get("price"))
    if not ticker or price is None:
        return None
    return {
        "ticker": str(ticker).upper(),
        "price": price,
        "change_pct": _as_float(msg.get("change_percent", msg.get("changePercent"))),
        "at": datetime.now(timezone.utc).isoformat(),
    }


def normalize_finnhub(payload: dict) -> list[dict]:
    """Finnhub trade message → list of tick dicts."""
    if payload.get("type") != "trade":
        return []
    now = datetime.now(timezone.utc).isoformat()
    out = []
    for d in payload.get("data", []):
        symbol, price = d.get("s"), _as_float(d.get("p"))  # non-finite → skip
        if symbol and price is not None:
            out.append(
                {
                    "ticker": str(symbol).upper(),
                    "price": price,
                    "change_pct": None,
                    "at": now,
                }
            )
    return out


# A tick older than this is history, not a price. Replaying or rendering it
# as live silently misprices portfolios (a dead upstream once showed a
# 36-hour-old AAPL price through a 10% crash).
MAX_TICK_AGE_S = 120.0

# During market hours, liquid tickers trade continuously; a silent stream
# this long means the connection zombied (TCP alive, no data, no error) and
# must be torn down and rebuilt.
STREAM_SILENCE_TIMEOUT_S = 300.0


def is_fresh(tick: dict | None, max_age_s: float = MAX_TICK_AGE_S, now: datetime | None = None) -> bool:
    """True when the tick's ``at`` timestamp is within ``max_age_s``."""
    if not tick or not tick.get("at"):
        return False
    try:
        at = datetime.fromisoformat(tick["at"])
    except (TypeError, ValueError):
        return False
    now = now or datetime.now(timezone.utc)
    return (now - at).total_seconds() <= max_age_s


# --------------------------------------------------------------------------- #
# Hub
# --------------------------------------------------------------------------- #
class PriceHub:
    def __init__(self) -> None:
        self.latest: dict[str, dict] = {}
        self._clients: set[asyncio.Queue] = set()
        self._subscribed: set[str] = set()
        self._pending: set[str] = set()
        self._task: asyncio.Task | None = None
        self._last_push: float | None = None  # monotonic time of the last tick

    @property
    def source_name(self) -> str:
        return "finnhub" if os.getenv("FINNHUB_API_KEY") else "yahoo"

    # -- client side ---------------------------------------------------------
    def attach(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._clients.add(q)
        return q

    def detach(self, q: asyncio.Queue) -> None:
        self._clients.discard(q)

    def push(self, tick: dict) -> None:
        """Record + fan out one tick (also used by the dev injection hook)."""
        self.latest[tick["ticker"]] = tick
        self._last_push = time.monotonic()
        for q in list(self._clients):
            try:
                q.put_nowait(tick)
            except asyncio.QueueFull:  # slow client: drop, never block the hub
                pass

    def latest_fresh(self, ticker: str) -> dict | None:
        """The last tick for ``ticker`` — only if it's recent enough to show
        as a live price. Stale ticks are never replayed to clients."""
        tick = self.latest.get(ticker)
        return tick if is_fresh(tick) else None

    async def subscribe(self, tickers: list[str]) -> None:
        new = {t.strip().upper() for t in tickers if t and t.strip()}
        new -= self._subscribed | self._pending
        if new:
            self._pending |= new
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    # -- upstream side ---------------------------------------------------------
    async def _run(self) -> None:
        delay = 5
        while True:
            try:
                # force a full resubscribe on every (re)connect
                self._pending |= self._subscribed
                self._subscribed = set()
                if self.source_name == "finnhub":
                    await self._run_finnhub()
                else:
                    await self._run_yahoo()
                delay = 5
                await asyncio.sleep(delay)  # clean close → reconnect, unhurried
            except Exception as exc:
                log.warning("price stream (%s) error: %s — retry in %ss",
                            self.source_name, exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)

    def _stream_is_silent(self, connected_at: float) -> bool:
        """Detect a zombied connection: no ticks while the market is open.

        Outside market hours silence is normal, so the watchdog only counts
        silence during trading. A dead-but-open TCP connection otherwise
        streams nothing forever and the hub keeps replaying ancient prices.
        """
        from .market import is_us_market_open

        if not is_us_market_open() or not self._subscribed:
            return False
        anchor = self._last_push if self._last_push is not None else connected_at
        return time.monotonic() - anchor > STREAM_SILENCE_TIMEOUT_S

    async def _run_yahoo(self) -> None:
        import yfinance as yf

        def on_message(msg: dict) -> None:
            tick = normalize_yahoo(msg)
            if tick:
                self.push(tick)

        async with yf.AsyncWebSocket() as ws:
            connected_at = time.monotonic()
            self._last_push = None  # judge this connection on its own ticks
            listen_task = asyncio.create_task(ws.listen(on_message))
            try:
                while not listen_task.done():
                    if self._pending:
                        batch, self._pending = self._pending, set()
                        await ws.subscribe(sorted(batch))
                        self._subscribed |= batch
                        log.info("yahoo stream subscribed: %s", sorted(self._subscribed))
                    if self._stream_is_silent(connected_at):
                        raise TimeoutError(
                            f"no ticks for {STREAM_SILENCE_TIMEOUT_S:.0f}s during "
                            "market hours — reconnecting"
                        )
                    await asyncio.sleep(1)
                # surface listener errors to the retry loop
                listen_task.result()
            finally:
                listen_task.cancel()

    async def _run_finnhub(self) -> None:
        import websockets

        token = os.environ["FINNHUB_API_KEY"]
        async with websockets.connect(
            f"wss://ws.finnhub.io?token={token}", ping_interval=20
        ) as ws:
            connected_at = time.monotonic()
            self._last_push = None
            while True:
                if self._stream_is_silent(connected_at):
                    raise TimeoutError(
                        f"no ticks for {STREAM_SILENCE_TIMEOUT_S:.0f}s during "
                        "market hours — reconnecting"
                    )
                if self._pending:
                    batch, self._pending = self._pending, set()
                    for t in sorted(batch):
                        await ws.send(json.dumps({"type": "subscribe", "symbol": t}))
                    self._subscribed |= batch
                    log.info("finnhub stream subscribed: %s", sorted(self._subscribed))
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                try:
                    for tick in normalize_finnhub(json.loads(raw)):
                        self.push(tick)
                except (json.JSONDecodeError, TypeError):
                    continue

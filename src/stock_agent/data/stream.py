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
from datetime import datetime, timezone

log = logging.getLogger("stock_agent.stream")


# --------------------------------------------------------------------------- #
# Message normalization (pure functions — unit tested)
# --------------------------------------------------------------------------- #
def normalize_yahoo(msg: dict) -> dict | None:
    """Yahoo streamer message → tick dict (or None if not a price message)."""
    ticker = msg.get("id")
    price = msg.get("price")
    if not ticker or price is None:
        return None
    change_pct = msg.get("change_percent", msg.get("changePercent"))
    return {
        "ticker": str(ticker).upper(),
        "price": float(price),
        "change_pct": float(change_pct) if change_pct is not None else None,
        "at": datetime.now(timezone.utc).isoformat(),
    }


def normalize_finnhub(payload: dict) -> list[dict]:
    """Finnhub trade message → list of tick dicts."""
    if payload.get("type") != "trade":
        return []
    now = datetime.now(timezone.utc).isoformat()
    out = []
    for d in payload.get("data", []):
        symbol, price = d.get("s"), d.get("p")
        if symbol and price is not None:
            out.append(
                {
                    "ticker": str(symbol).upper(),
                    "price": float(price),
                    "change_pct": None,
                    "at": now,
                }
            )
    return out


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
        for q in list(self._clients):
            try:
                q.put_nowait(tick)
            except asyncio.QueueFull:  # slow client: drop, never block the hub
                pass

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
                if self.source_name == "finnhub":
                    await self._run_finnhub()
                else:
                    await self._run_yahoo()
                delay = 5
            except Exception as exc:
                log.warning("price stream (%s) error: %s — retry in %ss",
                            self.source_name, exc, delay)
                # force a full resubscribe on reconnect
                self._pending |= self._subscribed
                self._subscribed = set()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)

    async def _run_yahoo(self) -> None:
        import yfinance as yf

        def on_message(msg: dict) -> None:
            tick = normalize_yahoo(msg)
            if tick:
                self.push(tick)

        async with yf.AsyncWebSocket() as ws:
            listen_task = asyncio.create_task(ws.listen(on_message))
            try:
                while not listen_task.done():
                    if self._pending:
                        batch, self._pending = self._pending, set()
                        await ws.subscribe(sorted(batch))
                        self._subscribed |= batch
                        log.info("yahoo stream subscribed: %s", sorted(self._subscribed))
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
            self._pending |= self._subscribed
            self._subscribed = set()
            while True:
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

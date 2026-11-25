"""Shared test guards.

The day-baseline pin (data.market.pinned_previous_close) persists the first
previous_close seen per ticker per ET day to ``.day_baseline.json`` at the repo
root — the *live* server's file. Tests stub quotes with made-up prices (50.0,
120.0), and without this guard every ``pytest`` run pinned those into the live
file, which the live server reloads on its first quote of the day.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_day_baseline_pin(tmp_path, monkeypatch):
    from stock_agent.data import market

    monkeypatch.setattr(market, "_PIN_PATH", str(tmp_path / "day_baseline.json"))
    monkeypatch.setattr(market, "_PIN", {})
    monkeypatch.setattr(market, "_PIN_DAY", None)
    # 2026-10-23: pins now come from the daily bar (Yahoo); tests never hit the network for it
    monkeypatch.setattr(market, "_bar_previous_close", lambda t: None)
    # history gap fill asks Nasdaq; tests never hit the network for it
    monkeypatch.setattr(market, "_nasdaq_closes", lambda t, s, e: {})
    monkeypatch.setattr(market, "_NON_SESSIONS", set())
    market._PIN_UNVERIFIED.clear()


@pytest.fixture(autouse=True)
def _isolate_duplicate_trade_guard(monkeypatch):
    """POST /api/trade remembers accepted orders in-process for a short window;
    scratch DBs reuse portfolio ids, so one test's fill must not 409 the next."""
    from stock_agent.web import app as web

    monkeypatch.setattr(web, "_RECENT_TRADES", {})

"""POST /api/trade refuses a second identical order inside the duplicate window.

Rocket double-sold MU on a client retry: the endpoint accepted every identical
POST. The guard keys on (portfolio, ticker, side, quantity), answers 409 for a
repeat within web._DUP_TRADE_WINDOW_S, and records one fill. No network: quotes
and market hours are monkeypatched, the DB is a scratch file.
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from stock_agent.web import app as web

PRICE = 50.0
PORTFOLIO = "Guard Fund"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from stock_agent.data.market import Quote
    from stock_agent.db import session as db_session
    from stock_agent.portfolio import service

    monkeypatch.setenv("STOCK_AGENT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_SessionLocal", None)
    quote = lambda t: Quote(ticker=t.upper(), name=t, price=PRICE, currency="USD",  # noqa: E731
                            previous_close=PRICE, as_of=None)
    monkeypatch.setattr(service, "get_quote", quote)
    monkeypatch.setattr(web, "cached_quote", quote)
    monkeypatch.setattr(service, "is_us_market_open", lambda: True)
    monkeypatch.setattr(web, "_RECENT_TRADES", {})  # no state across tests
    db_session.init_engine()
    with db_session.get_session() as s:
        service.ensure_base_accounts(s)
        service.create_portfolio(s, PORTFOLIO, 100_000.0)
    return TestClient(web.app)


def _trade(client, **kw):
    body = {"portfolio": PORTFOLIO, "ticker": "ABC", "side": "BUY", "quantity": 10} | kw
    return client.post("/api/trade", json=body)


def _held(client, ticker="ABC"):
    rows = client.get(f"/api/portfolios/{PORTFOLIO}").json()["positions"]
    return next((r["quantity"] for r in rows if r["ticker"] == ticker), 0)


def test_identical_retry_is_refused_and_fills_once(client):
    first = _trade(client)
    assert first.status_code == 200 and first.json()["queued"] is False

    second = _trade(client)
    assert second.status_code == 409
    assert "Duplicate order" in second.json()["detail"]
    assert _held(client) == 10


def test_different_quantity_or_side_still_fills(client):
    assert _trade(client).status_code == 200
    assert _trade(client, quantity=5).status_code == 200
    assert _trade(client, side="SELL", quantity=10).status_code == 200
    assert _held(client) == 5


def test_key_normalizes_ticker_case_and_whitespace(client):
    assert _trade(client, ticker="abc").status_code == 200
    assert _trade(client, ticker=" ABC ").status_code == 409
    assert _held(client) == 10


def test_failed_order_does_not_block_the_retry(client):
    # Nothing held: the SELL fails on validation (400), so the identical retry
    # must get the same 400, never a 409 — a failed attempt reserves nothing.
    assert _trade(client, side="SELL").status_code == 400
    assert _trade(client, side="SELL").status_code == 400
    assert _held(client) == 0


def test_window_expiry_allows_a_later_identical_order(client, monkeypatch):
    assert _trade(client).status_code == 200
    key = next(iter(web._RECENT_TRADES))
    web._RECENT_TRADES[key] -= web._DUP_TRADE_WINDOW_S  # age the reservation out
    assert _trade(client).status_code == 200
    assert _held(client) == 20


def test_overlapping_identical_requests_fill_exactly_once(client):
    n = 6
    barrier = threading.Barrier(n)
    codes: list[int] = []
    lock = threading.Lock()

    def fire():
        barrier.wait()
        code = _trade(client).status_code
        with lock:
            codes.append(code)

    threads = [threading.Thread(target=fire) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(codes) == [200] + [409] * (n - 1)
    assert _held(client) == 10


def test_reserve_is_atomic_under_contention():
    # The critical section itself: of N racers on one key, exactly one wins.
    web._RECENT_TRADES.clear()
    n = 32
    barrier = threading.Barrier(n)
    wins = []
    lock = threading.Lock()

    def race():
        barrier.wait()
        if web._reserve_trade(("p", "XYZ", "SELL", 1.0)):
            with lock:
                wins.append(1)

    threads = [threading.Thread(target=race) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1
    web._RECENT_TRADES.clear()

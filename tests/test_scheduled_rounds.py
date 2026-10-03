"""The HTTP path a scheduled AI fund round takes, end to end.

The Claude desktop app's Cowork scheduler runs each fund's round every 20
minutes. A round reads its book (ops/round_context.py), trades with
`POST /api/trade`, journals with `POST /api/journal`, all with that fund's
bearer token. These tests drive exactly those calls through the app so a web
change can't silently break a round. No network: quotes and market hours are
monkeypatched, the DB is a scratch file.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from stock_agent.web import app as web

PRICE = 50.0


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    """Two AI funds with their own tokens, laid out like the live DB."""
    from stock_agent.data.market import Quote
    from stock_agent.db import session as db_session
    from stock_agent.db.models import AccountKind
    from stock_agent.portfolio import service

    monkeypatch.setenv("STOCK_AGENT_DB", str(tmp_path / "rounds.db"))
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_SessionLocal", None)
    quote = lambda t: Quote(ticker=t.upper(), name=t, price=PRICE, currency="USD",  # noqa: E731
                            previous_close=PRICE, as_of=None)
    monkeypatch.setattr(service, "get_quote", quote)
    monkeypatch.setattr(web, "cached_quote", quote)

    db_session.init_engine()
    with db_session.get_session() as s:
        service.ensure_base_accounts(s)                       # AI Trader + AI Fund
        bold = service.create_account(s, "Bold AI Trader", AccountKind.AI)
        service.create_portfolio(s, "Bold AI Fund", 100_000.0, account=bold)
        tokens = {
            "ai": service.issue_token(s, service.get_ai_account(s)),
            "bold": service.issue_token(s, bold),
        }
    return TestClient(web.app), tokens


def _market(monkeypatch, is_open: bool):
    from stock_agent.portfolio import service
    monkeypatch.setattr(service, "is_us_market_open", lambda: is_open)


def _auth(token):
    return {"Authorization": "Bearer " + token}


def _trade(client, token, **kw):
    body = {"portfolio": "Bold AI Fund", "ticker": "ABC", "side": "BUY", "quantity": 10} | kw
    return client.post("/api/trade", json=body, headers=_auth(token) if token else {})


def test_round_reads_what_round_context_needs(fleet):
    """round_context.py's reads: AI status, the book, the journal, a quote."""
    client, tokens = fleet
    assert client.get("/api/ai/status").status_code == 200
    book = client.get("/api/portfolios/Bold AI Fund").json()
    for k in ("name", "cash", "holdings_value", "total_value", "positions"):
        assert k in book
    j = client.get("/api/journal?account=Bold AI Trader&limit=5", headers=_auth(tokens["bold"]))
    assert j.status_code == 200 and isinstance(j.json(), list)
    assert client.get("/api/quote/SPY").json()["price"] == PRICE


def test_round_trade_fills_when_open_and_shows_everywhere(fleet, monkeypatch):
    client, tokens = fleet
    _market(monkeypatch, True)
    r = _trade(client, tokens["bold"], note="breakout over 50dma")
    assert r.status_code == 200, r.text
    fill = r.json()
    assert fill["queued"] is False and fill["price"] == PRICE and fill["note"] == "breakout over 50dma"

    # The round re-marks its book from here...
    pos = client.get("/api/portfolios/Bold AI Fund").json()["positions"]
    assert [(p["ticker"], p["quantity"]) for p in pos] == [("ABC", 10.0)]
    # ...and the Positions page / LINE bot see the same fill via /api/context.
    ctx = client.get("/api/context?trades=0").json()
    bold = next(p for a in ctx["accounts"] for p in a["portfolios"] if p["name"] == "Bold AI Fund")
    assert bold["positions"][0]["ticker"] == "ABC"
    assert bold["cash"] == pytest.approx(100_000 - 10 * PRICE)


def test_round_trade_queues_when_closed_and_fills_at_open(fleet, monkeypatch):
    from stock_agent.db import session as db_session
    from stock_agent.portfolio import service

    client, tokens = fleet
    _market(monkeypatch, False)
    r = _trade(client, tokens["bold"])
    assert r.status_code == 200 and r.json()["queued"] is True
    assert client.get("/api/portfolios/Bold AI Fund").json()["positions"] == []

    # What the 30s loop in web/app.py does at the open.
    with db_session.get_session() as s:
        done = service.process_pending_orders(s, market_open=True)
    assert [o.status.value for o in done] == ["FILLED"]
    assert client.get("/api/portfolios/Bold AI Fund").json()["positions"][0]["quantity"] == 10.0


@pytest.mark.parametrize("who", [None, "ai", "garbage"])
def test_round_trade_rejects_missing_or_other_funds_token(fleet, monkeypatch, who):
    """A fund can only trade its own book — no token, or another fund's, is 401."""
    client, tokens = fleet
    _market(monkeypatch, True)
    token = {"ai": tokens["ai"], "garbage": "sa_not-a-real-token", None: None}[who]
    r = _trade(client, token)
    assert r.status_code == 401
    assert client.get("/api/portfolios/Bold AI Fund").json()["positions"] == []


def test_round_journal_write_needs_own_token_and_reads_back(fleet):
    client, tokens = fleet
    entry = {"account": "Bold AI Trader", "title": "Round 10:20", "body": "BUY 10 ABC - breakout"}
    assert client.post("/api/journal", json=entry).status_code == 401
    assert client.post("/api/journal", json=entry, headers=_auth(tokens["ai"])).status_code == 401
    ok = client.post("/api/journal", json=entry, headers=_auth(tokens["bold"]))
    assert ok.status_code == 200, ok.text
    # AI journals are open to read (observability) — round_context and the
    # journals page both rely on that.
    feed = client.get("/api/journal?account=Bold AI Trader&limit=10").json()
    assert any(e.get("title") == "Round 10:20" for e in feed)


def test_round_trade_validation_errors_are_400_not_500(fleet, monkeypatch):
    """The ledger disposes: an oversell or overspend comes back as a clean 400."""
    client, tokens = fleet
    _market(monkeypatch, True)
    assert _trade(client, tokens["bold"], side="SELL").status_code == 400
    assert _trade(client, tokens["bold"], quantity=10_000_000).status_code == 400
    assert _trade(client, tokens["bold"], side="HOLD").status_code == 400

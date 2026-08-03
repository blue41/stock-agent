"""Tests for portfolio simulation logic (no network / market data needed)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent.db.models import Base, TradeSide
from stock_agent.portfolio import service


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    s = Session()
    try:
        yield s
    finally:
        s.close()


def test_create_and_cash(session):
    p = service.create_portfolio(session, "test", 100_000)
    assert service.cash_balance(p) == 100_000


def test_buy_reduces_cash_and_creates_position(session):
    p = service.create_portfolio(session, "test", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=200.0)

    assert service.cash_balance(p) == pytest.approx(98_000)
    pos = service.positions(p)
    assert len(pos) == 1
    assert pos[0].ticker == "AAPL"
    assert pos[0].quantity == 10
    assert pos[0].avg_cost == pytest.approx(200.0)


def test_average_cost_basis(session):
    p = service.create_portfolio(session, "test", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=200.0)
    pos = service.positions(p)[0]
    assert pos.quantity == 20
    assert pos.avg_cost == pytest.approx(150.0)


def test_sell_reduces_position(session):
    p = service.create_portfolio(session, "test", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0)
    service.execute_trade(session, p, "AAPL", TradeSide.SELL, 4, price=150.0)
    pos = service.positions(p)[0]
    assert pos.quantity == 6
    assert pos.avg_cost == pytest.approx(100.0)  # avg cost unchanged by a sale
    # cash: 100000 - 1000 (buy) + 600 (sell) = 99600
    assert service.cash_balance(p) == pytest.approx(99_600)


def test_cannot_overspend(session):
    p = service.create_portfolio(session, "test", 1_000)
    with pytest.raises(service.PortfolioError):
        service.execute_trade(session, p, "AAPL", TradeSide.BUY, 100, price=200.0)


def test_cannot_oversell(session):
    p = service.create_portfolio(session, "test", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 5, price=100.0)
    with pytest.raises(service.PortfolioError):
        service.execute_trade(session, p, "AAPL", TradeSide.SELL, 10, price=100.0)


def test_accounts_scope_portfolios(session):
    a1 = service.create_account(session, "alice")
    a2 = service.create_account(session, "bob")
    service.create_portfolio(session, "alice-growth", 50_000, account=a1)
    service.create_portfolio(session, "bob-value", 25_000, account=a2)

    assert [p.name for p in service.list_portfolios(session, account=a1)] == ["alice-growth"]
    assert [p.name for p in service.list_portfolios(session, account=a2)] == ["bob-value"]
    assert len(service.list_portfolios(session)) == 2  # unscoped → all


def test_ensure_base_accounts_creates_ai_fund_and_adopts_orphans(session):
    orphan = service.create_portfolio(session, "legacy", 10_000)  # no account
    service.ensure_base_accounts(session)

    names = {a.name for a in service.list_accounts(session)}
    assert service.DEFAULT_ACCOUNT in names and service.AI_ACCOUNT in names

    ai = service.get_account(session, service.AI_ACCOUNT)
    assert ai.kind.value == "AI"
    assert service.get_ai_account(session).id == ai.id  # resolved by kind, not name
    assert [p.name for p in service.list_portfolios(session, account=ai)] == ["AI Fund"]

    default = service.get_account(session, service.DEFAULT_ACCOUNT)
    assert orphan.account_id == default.id  # adopted


def test_trade_note_persisted(session):
    p = service.create_portfolio(session, "noted", 10_000)
    t = service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 5, price=100.0, note="momentum entry"
    )
    assert t.note == "momentum entry"


def test_journal_and_activity_timeline(session):
    acct = service.create_account(session, "journaler")          # logs "Account created"
    p = service.create_portfolio(session, "jf", 10_000, account=acct)  # logs "Portfolio created"
    service.add_journal_entry(session, acct, "Watching semis this week.", title="Plan")
    service.execute_trade(session, p, "NVDA", TradeSide.BUY, 2, price=200.0, note="momentum")

    entries = service.list_journal(session, acct)
    kinds = [e.kind for e in entries]
    assert "note" in kinds and "activity" in kinds
    assert entries[0].body == "Watching semis this week."      # newest journal entry first

    tl = service.timeline(session, acct)
    types = {i["type"] for i in tl}
    assert types == {"journal", "trade"}                        # trades merged, not duplicated
    trade_items = [i for i in tl if i["type"] == "trade"]
    assert trade_items[0]["title"] == "BUY 2 NVDA @ 200.00"
    assert trade_items[0]["body"] == "momentum"

    # scoping: another account sees none of it
    other = service.create_account(session, "other")
    assert all("journaler" not in (i["title"] or "") for i in service.timeline(session, other))
    assert len(service.timeline(session, other)) == 1           # just its own "Account created"


def test_journal_rejects_empty(session):
    acct = service.create_account(session, "quiet")
    with pytest.raises(service.PortfolioError):
        service.add_journal_entry(session, acct, "   ")


def test_token_issue_authenticate_revoke(session):
    acct = service.create_account(session, "agent")
    token = service.issue_token(session, acct)

    assert token.startswith("sa_")
    assert acct.api_token_hash != token  # only the hash is stored
    assert service.authenticate_token(session, token).id == acct.id
    assert service.authenticate_token(session, "sa_wrong") is None
    assert service.authenticate_token(session, None) is None

    # rotation invalidates the old token
    token2 = service.issue_token(session, acct)
    assert service.authenticate_token(session, token) is None
    assert service.authenticate_token(session, token2).id == acct.id

    service.revoke_token(session, acct)
    assert acct.api_token_hash is None
    assert service.authenticate_token(session, token2) is None


def test_performance_window_uses_local_day(session, monkeypatch):
    """An evening trade (past midnight UTC) still belongs to the local day."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from stock_agent.portfolio import performance as perf

    # Pretend the machine is in US Pacific time.
    pacific = ZoneInfo("America/Los_Angeles")

    p = service.create_portfolio(session, "tz", 10_000)
    # 5:14 PM PDT on Jul 11 == 00:14 UTC on Jul 12
    service.execute_trade(
        session, p, "MSFT", TradeSide.BUY, 2, price=385.0,
        executed_at=datetime(2026, 7, 12, 0, 14, tzinfo=timezone.utc),
    )

    # No market lookups needed: value the window via the trade ledger only.
    monkeypatch.setattr(perf, "close_price_on_or_before", lambda t, d: 385.0)

    report = perf.performance(p, date(2026, 7, 1), date(2026, 7, 11), tz=pacific)
    msft = [t for t in report.by_ticker if t.ticker == "MSFT"]
    assert msft and msft[0].net_invested == pytest.approx(770.0)

    # ...whereas a UTC window (old behavior) would have excluded it
    report_utc = perf.performance(p, date(2026, 7, 1), date(2026, 7, 11), tz=timezone.utc)
    assert not [t for t in report_utc.by_ticker if t.ticker == "MSFT"]


def test_as_float_rejects_non_finite():
    """Yahoo returns NaN prices when rate-limiting; NaN must read as missing."""
    from stock_agent.data.market import _as_float

    assert _as_float(12.5) == 12.5
    assert _as_float("12.5") == 12.5
    assert _as_float(None) is None
    assert _as_float("abc") is None
    assert _as_float(float("nan")) is None      # would poison downstream sums
    assert _as_float(float("inf")) is None
    assert _as_float(float("-inf")) is None


def test_resolve_tz_and_config_tzinfo(monkeypatch):
    from zoneinfo import ZoneInfo

    from stock_agent.config import load_config, resolve_tz

    assert resolve_tz("America/Toronto") == ZoneInfo("America/Toronto")
    assert resolve_tz("") is None
    assert resolve_tz(None) is None
    assert resolve_tz("Not/AZone") is None          # unknown → caller's default

    monkeypatch.setenv("STOCK_AGENT_TZ", "Asia/Tokyo")
    assert load_config().tzinfo == ZoneInfo("Asia/Tokyo")
    monkeypatch.setenv("STOCK_AGENT_TZ", "Bogus/Zone")
    assert load_config().tzinfo is not None          # falls back to system local
    monkeypatch.delenv("STOCK_AGENT_TZ")
    assert load_config().timezone is None


def test_configured_tz_drives_performance_window(session, monkeypatch):
    """STOCK_AGENT_TZ decides which calendar day a trade falls in."""
    from datetime import date

    from stock_agent.portfolio import performance as perf

    p = service.create_portfolio(session, "tzcfg", 10_000)
    # 22:30 UTC on Jul 14 == 18:30 in Toronto (same day), 07:30 Jul 15 in Tokyo
    service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 1, price=100.0,
        executed_at=datetime(2026, 7, 14, 22, 30, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(perf, "close_price_on_or_before", lambda t, d: 100.0)

    monkeypatch.setenv("STOCK_AGENT_TZ", "America/Toronto")
    windowed = perf.performance(p, date(2026, 7, 1), date(2026, 7, 14))
    assert [t.ticker for t in windowed.by_ticker] == ["AAPL"]   # inside the window

    monkeypatch.setenv("STOCK_AGENT_TZ", "Asia/Tokyo")
    windowed = perf.performance(p, date(2026, 7, 1), date(2026, 7, 14))
    assert windowed.by_ticker == []                            # next day in Tokyo


def test_default_account_and_rename(session):
    a = service.create_account(session, "alpha")
    b = service.create_account(session, "beta")

    service.set_default_account(session, a)
    assert service.get_default_account(session).name == "alpha"

    service.set_default_account(session, b)                    # exclusive
    assert service.get_default_account(session).name == "beta"
    assert a.is_default is False

    service.rename_account(session, b, "Ian")
    assert service.get_account(session, "Ian").is_default is True
    assert service.get_default_account(session).name == "Ian"
    with pytest.raises(service.PortfolioError):                # name collision
        service.rename_account(session, a, "Ian")
    with pytest.raises(service.PortfolioError):                # empty name
        service.rename_account(session, a, "  ")


def test_bootstrap_is_idempotent_after_renaming_default(session):
    """Renaming 'default' must not make the bootstrap recreate it."""
    service.ensure_base_accounts(session)
    human = service.get_account(session, service.DEFAULT_ACCOUNT)
    assert human.is_default is True

    service.rename_account(session, human, "Ian")
    service.ensure_base_accounts(session)                      # second start

    names = sorted(a.name for a in service.list_accounts(session))
    assert names == ["AI Trader", "Ian"]                       # no new 'default'
    assert service.get_default_account(session).name == "Ian"


def test_interval_parsing():
    from stock_agent.config import _parse_interval

    assert _parse_interval("30-60") == (30, 60)
    assert _parse_interval("45") == (45, 45)
    assert _parse_interval("") is None
    assert _parse_interval("0") is None
    assert _parse_interval("60-30") is None  # hi < lo
    assert _parse_interval("abc") is None


def test_us_market_hours():
    from zoneinfo import ZoneInfo

    from stock_agent.ai.trader import is_us_market_open

    et = ZoneInfo("America/New_York")
    assert is_us_market_open(datetime(2026, 7, 8, 10, 0, tzinfo=et))       # Wed 10:00
    assert not is_us_market_open(datetime(2026, 7, 8, 9, 29, tzinfo=et))   # pre-open
    assert not is_us_market_open(datetime(2026, 7, 8, 16, 0, tzinfo=et))   # at close
    assert not is_us_market_open(datetime(2026, 7, 11, 12, 0, tzinfo=et))  # Saturday


def test_order_queue_fill_and_cancel(session, monkeypatch):
    from stock_agent.db.models import OrderStatus, PendingOrder, Trade
    from stock_agent.portfolio import service as svc

    # deterministic quotes: no network
    class Q:
        price = 100.0
    monkeypatch.setattr(svc, "get_quote", lambda t: Q())

    p = service.create_portfolio(session, "queue2", 10_000)

    # market open → executes immediately as a Trade
    t = service.place_order(session, p, "NVDA", TradeSide.BUY, 1, market_open=True)
    assert isinstance(t, Trade) and t.price == pytest.approx(100.0)

    # market closed → queues a PendingOrder
    o1 = service.place_order(session, p, "AAPL", TradeSide.BUY, 10, market_open=False)
    assert isinstance(o1, PendingOrder)

    # queue-time soft checks
    with pytest.raises(service.PortfolioError):  # invalid quantity
        service.place_order(session, p, "MSFT", TradeSide.BUY, 0, market_open=False)
    with pytest.raises(service.PortfolioError):  # oversell (nothing held)
        service.place_order(session, p, "MSFT", TradeSide.SELL, 5, market_open=False)
    with pytest.raises(service.PortfolioError):  # cash check (999*100 > 10k)
        service.place_order(session, p, "AAPL", TradeSide.BUY, 999, market_open=False)

    assert o1.status is OrderStatus.QUEUED
    assert len(service.list_pending_orders(session, p)) == 1

    # closed → nothing processes
    assert service.process_pending_orders(session, market_open=False) == []

    # open → fills at the live quote
    done = service.process_pending_orders(session, market_open=True)
    assert [o.status for o in done] == [OrderStatus.FILLED]
    assert done[0].fill_price == pytest.approx(100.0)
    pos = service.positions(p)
    assert pos and pos[0].ticker == "AAPL" and pos[0].quantity == 10
    assert service.cash_balance(p) == pytest.approx(8_900)  # 10k - 100 NVDA - 1k AAPL

    # cancel path
    o3 = service.place_order(session, p, "AAPL", TradeSide.SELL, 2, market_open=False)
    service.cancel_order(session, o3)
    assert o3.status is OrderStatus.CANCELLED
    assert service.list_pending_orders(session, p) == []
    with pytest.raises(service.PortfolioError):  # can't cancel twice
        service.cancel_order(session, o3)


def test_value_series(session, monkeypatch):
    import pandas as pd

    from datetime import date
    from stock_agent.portfolio import performance as perf

    p = service.create_portfolio(session, "vs", 10_000)
    service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 10, price=100.0,
        executed_at=datetime(2026, 7, 14, 15, 0, tzinfo=timezone.utc),
    )
    idx = pd.to_datetime(["2026-07-13", "2026-07-14", "2026-07-15", "2026-07-16"])
    fake = pd.DataFrame({"Close": [100.0, 110.0, 120.0, 130.0]}, index=idx)
    monkeypatch.setattr(perf, "get_history", lambda t, s, e: fake)

    series = perf.value_series(p, date(2026, 7, 13), date(2026, 7, 16), tz=timezone.utc)
    values = [s["value"] for s in series]
    assert values[0] == pytest.approx(10_000)            # before the buy: all cash
    assert values[1] == pytest.approx(9_000 + 10 * 110)  # buy day, priced at close
    assert values[3] == pytest.approx(9_000 + 10 * 130)  # gains tracked daily


def test_stream_normalizers():
    from stock_agent.data.stream import normalize_finnhub, normalize_yahoo

    tick = normalize_yahoo({"id": "aapl", "price": 315.5, "change_percent": -0.3})
    assert tick["ticker"] == "AAPL" and tick["price"] == 315.5 and tick["change_pct"] == -0.3
    # camelCase variant + missing change
    tick = normalize_yahoo({"id": "MSFT", "price": 385, "changePercent": 0.2})
    assert tick["change_pct"] == 0.2
    assert normalize_yahoo({"id": "AAPL"}) is None            # no price
    assert normalize_yahoo({"price": 1.0}) is None            # no ticker

    ticks = normalize_finnhub(
        {"type": "trade", "data": [{"s": "NVDA", "p": 210.5, "v": 10}, {"s": "AMD", "p": 155.1}]}
    )
    assert [(t["ticker"], t["price"]) for t in ticks] == [("NVDA", 210.5), ("AMD", 155.1)]
    assert normalize_finnhub({"type": "ping"}) == []


def test_journal_summarizer_pass(session, monkeypatch):
    """Long entries get digests, short ones get the skip sentinel, and the
    timeline serves summaries (skip sentinel → None)."""
    from stock_agent.ai import summarizer

    acct = service.create_account(session, "digest")           # logs 1 activity entry
    long_body = "The fund rotated into energy because " + "x" * 300
    e_long = service.add_journal_entry(session, acct, long_body, title="Rotation")
    e_short = service.add_journal_entry(session, acct, "Quick note.")

    # activity entries are not candidates; both notes are
    cand = summarizer.candidates(session)
    assert {c.id for c in cand} == {e_long.id, e_short.id}

    monkeypatch.setattr(
        summarizer, "summarize_text",
        lambda title, body, cfg: {"sentence": "Rotated into energy.", "points": ["XOM up", "CVX added"]},
    )
    done = summarizer.summarize_missing(session, config=object())
    assert done == 1                                           # only the long entry
    assert e_long.summary["sentence"] == "Rotated into energy."
    assert e_short.summary == summarizer.SKIPPED               # decided, not re-examined
    assert summarizer.candidates(session) == []                # nothing left to do

    by_title = {i["title"]: i for i in service.timeline(session, acct) if i["kind"] == "note"}
    assert by_title["Rotation"]["summary"]["points"] == ["XOM up", "CVX added"]
    assert by_title[None]["summary"] is None                   # sentinel hidden from clients


def test_tick_freshness():
    """A dead upstream must never keep presenting its last tick as live."""
    from datetime import timedelta

    from stock_agent.data.stream import PriceHub, is_fresh

    now = datetime(2026, 7, 31, 15, 0, tzinfo=timezone.utc)
    tick = lambda age_s: {  # noqa: E731
        "ticker": "AAPL", "price": 340.22, "change_pct": None,
        "at": (now - timedelta(seconds=age_s)).isoformat(),
    }
    assert is_fresh(tick(30), now=now)
    assert is_fresh(tick(119), now=now)
    assert not is_fresh(tick(121), now=now)
    assert not is_fresh(tick(36 * 3600), now=now)     # the real-world case
    assert not is_fresh(None, now=now)
    assert not is_fresh({"ticker": "AAPL", "price": 1.0}, now=now)  # no timestamp
    assert not is_fresh({**tick(0), "at": "garbage"}, now=now)

    # latest_fresh: stale ticks are remembered but never replayed
    hub = PriceHub()
    hub.push(tick(36 * 3600))
    assert hub.latest["AAPL"]["price"] == 340.22      # recorded…
    assert hub.latest_fresh("AAPL") is None           # …but not served as live
    hub.push({**tick(0), "at": datetime.now(timezone.utc).isoformat()})
    assert hub.latest_fresh("AAPL") is not None


def test_price_hub_fanout():
    import asyncio

    from stock_agent.data.stream import PriceHub

    async def scenario():
        hub = PriceHub()
        q1, q2 = hub.attach(), hub.attach()
        tick = {"ticker": "AAPL", "price": 316.0, "change_pct": None, "at": "t"}
        hub.push(tick)
        assert hub.latest["AAPL"]["price"] == 316.0
        assert q1.get_nowait() == tick and q2.get_nowait() == tick
        hub.detach(q2)
        hub.push({**tick, "price": 317.0})
        assert q1.get_nowait()["price"] == 317.0
        assert q2.empty()                                     # detached client gets nothing

    asyncio.run(scenario())


def test_positions_as_of_time(session):
    p = service.create_portfolio(session, "test", 100_000)
    early = datetime(2024, 1, 1, tzinfo=timezone.utc)
    late = datetime(2024, 6, 1, tzinfo=timezone.utc)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0, executed_at=early)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0, executed_at=late)

    as_of_march = datetime(2024, 3, 1, tzinfo=timezone.utc)
    pos = service.positions(p, until=as_of_march)
    assert pos[0].quantity == 10  # only the January buy counts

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


def test_stream_normalizers_reject_non_finite():
    """A NaN price (Yahoo rate-limiting) must become 'no tick', not a tick that
    serializes as invalid JSON and breaks the client's JSON.parse."""
    from stock_agent.data.stream import normalize_finnhub, normalize_yahoo

    assert normalize_yahoo({"id": "AAPL", "price": float("nan")}) is None
    tick = normalize_yahoo({"id": "AAPL", "price": 100.0, "change_percent": float("nan")})
    assert tick["price"] == 100.0 and tick["change_pct"] is None
    ticks = normalize_finnhub(
        {"type": "trade", "data": [{"s": "NVDA", "p": float("nan")}, {"s": "AMD", "p": 155.1}]}
    )
    assert [(t["ticker"], t["price"]) for t in ticks] == [("AMD", 155.1)]


def test_timeline_timestamps_are_utc_aware(session):
    """SQLite hands back naive datetimes; the timeline must serialize them with
    an explicit UTC offset or browsers parse them as *local* time."""
    acct = service.create_account(session, "tzsafe")
    p = service.create_portfolio(session, "tzsafe-p", 10_000, account=acct)
    service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 1, price=100.0,
        executed_at=datetime(2026, 7, 12, 18, 48, 32),  # naive, as read from SQLite
    )
    items = service.timeline(session, acct)
    assert any(i["type"] == "trade" for i in items)
    for item in items:
        assert item["at"].endswith("+00:00"), item


def test_fleet_timeline_merges_and_attributes(session):
    """The all-agents feed tags every item with its account, interleaves by
    time (newest first), and caps entries per account rather than overall."""
    from stock_agent.db.models import AccountKind

    a = service.create_account(session, "Bold", kind=AccountKind.AI)
    b = service.create_account(session, "Steady", kind=AccountKind.AI)
    human = service.create_account(session, "me")
    for i in range(3):
        service.add_journal_entry(session, a, f"Bold note {i} " + "x" * 10, title=f"B{i}")
    service.add_journal_entry(session, b, "Steady note", title="S0")
    service.add_journal_entry(session, human, "private", title="H0")

    items = service.fleet_timeline(session, [a, b])
    assert {i["account"] for i in items} == {"Bold", "Steady"}
    assert all("account_kind" in i for i in items)
    assert not any(i["title"] == "H0" for i in items)              # human account not included
    ats = [i["at"] for i in items]
    assert ats == sorted(ats, reverse=True)                        # newest first across accounts

    capped = service.fleet_timeline(session, [a, b], limit_per_account=1)
    assert [i["account"] for i in capped].count("Bold") == 1
    assert [i["account"] for i in capped].count("Steady") == 1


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


def test_indices_are_not_tradeable(session):
    """^VIX etc. are chartable market context, not holdable instruments —
    rejected before any quote lookup, at both execute and queue time."""
    p = service.create_portfolio(session, "idx", 10_000)
    with pytest.raises(service.PortfolioError, match="index"):
        service.execute_trade(session, p, "^VIX", TradeSide.BUY, 1, price=15.0)
    with pytest.raises(service.PortfolioError, match="index"):
        service.place_order(session, p, "^vix", TradeSide.BUY, 1, market_open=False)


def test_finnhub_skips_indices(monkeypatch):
    """Finnhub serves no index quotes; ^-symbols must short-circuit to Yahoo
    without spending an API call (returns None before any network I/O)."""
    from stock_agent.data.market import _finnhub_quote

    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
    assert _finnhub_quote("^VIX") is None
    assert _finnhub_quote("SHOP.TO") is None


def test_market_context_line(monkeypatch):
    """The AI decision prompt gets a VIX/SPY regime line; failures omit it."""
    from stock_agent.ai import trader
    from stock_agent.data.market import MarketDataError, Quote

    def fake_quote(t):
        if t == "^VIX":
            return Quote("^VIX", 14.2, "USD", None, 14.7, None)
        return Quote("SPY", 772.0, "USD", None, 768.0, None)

    monkeypatch.setattr(trader, "get_quote", fake_quote)
    ctx = trader._market_context()
    assert ctx.startswith("Market context: VIX 14.2")
    assert "SPY +0.52% today" in ctx

    def broken(t):
        raise MarketDataError("down")

    monkeypatch.setattr(trader, "get_quote", broken)
    assert trader._market_context() is None


def test_ai_round_journal_records_queued_orders(session):
    """Off-hours AI decisions queue (never fill at a stale price) and the
    round's journal entry says so."""
    from stock_agent.ai.trader import _journal_round

    acct = service.create_account(session, "ai-j")
    p = service.create_portfolio(session, "ai-jf", 10_000, account=acct)
    result = {
        "summary": "Queued a buy overnight.",
        "research": None,
        "decisions": [
            {"action": "BUY", "ticker": "AAPL", "quantity": 5, "rationale": "r",
             "executed": False, "price": None, "error": None, "queued": True},
        ],
    }
    _journal_round(session, p, result)
    entries = [e for e in service.list_journal(session, acct) if e.kind == "ai_round"]
    assert entries and "1 queued" in entries[0].title
    assert "[queued for the open]" in entries[0].body


def test_positions_as_of_time(session):
    p = service.create_portfolio(session, "test", 100_000)
    early = datetime(2024, 1, 1, tzinfo=timezone.utc)
    late = datetime(2024, 6, 1, tzinfo=timezone.utc)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0, executed_at=early)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0, executed_at=late)

    as_of_march = datetime(2024, 3, 1, tzinfo=timezone.utc)
    pos = service.positions(p, until=as_of_march)
    assert pos[0].quantity == 10  # only the January buy counts


# --------------------------------------------------------------------------- #
# Realized P/L
# --------------------------------------------------------------------------- #
def test_realized_pnl_simple_round_trip(session):
    p = service.create_portfolio(session, "r1", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0)
    service.execute_trade(session, p, "AAPL", TradeSide.SELL, 4, price=150.0)

    lots = service.realized_lots(p)
    assert len(lots) == 1
    lot = lots[0]
    assert lot.ticker == "AAPL"
    assert lot.quantity == 4
    assert lot.avg_cost == pytest.approx(100.0)
    assert lot.pnl == pytest.approx(200.0)          # 4 * (150 - 100)
    assert lot.pnl_pct == pytest.approx(50.0)
    # The open remainder is untouched by the realization.
    assert service.positions(p)[0].quantity == 6


def test_realized_uses_average_cost_and_includes_fees(session):
    p = service.create_portfolio(session, "r2", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0, fees=10.0)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=200.0, fees=10.0)
    # basis = (1000 + 10) + (2000 + 10) = 3020 over 20 shares => 151.0/share
    service.execute_trade(session, p, "AAPL", TradeSide.SELL, 20, price=160.0, fees=20.0)

    lot = service.realized_lots(p)[0]
    assert lot.avg_cost == pytest.approx(151.0)
    assert lot.cost == pytest.approx(3020.0)
    assert lot.proceeds == pytest.approx(20 * 160.0 - 20.0)
    assert lot.pnl == pytest.approx(160.0)          # 3200 - 20 - 3020
    assert not service.positions(p)                 # fully closed


def test_realized_pnl_reconciles_with_cash(session):
    """Closing every position must leave cash = start + realized P/L."""
    p = service.create_portfolio(session, "r3", 50_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0, fees=5.0)
    service.execute_trade(session, p, "MSFT", TradeSide.BUY, 5, price=400.0)
    service.execute_trade(session, p, "AAPL", TradeSide.SELL, 10, price=120.0, fees=5.0)
    service.execute_trade(session, p, "MSFT", TradeSide.SELL, 5, price=380.0)

    summary = service.realized_summary(p)
    assert not service.positions(p)
    assert service.cash_balance(p) == pytest.approx(50_000 + summary.realized_pnl)


def test_realized_summary_stats(session):
    p = service.create_portfolio(session, "r4", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0)
    service.execute_trade(session, p, "AAPL", TradeSide.SELL, 10, price=130.0)   # +300
    service.execute_trade(session, p, "MSFT", TradeSide.BUY, 10, price=100.0)
    service.execute_trade(session, p, "MSFT", TradeSide.SELL, 10, price=90.0)    # -100

    s = service.realized_summary(p)
    assert s.trade_count == 2
    assert s.realized_pnl == pytest.approx(200.0)
    assert s.win_rate_pct == pytest.approx(50.0)
    assert s.gross_profit == pytest.approx(300.0)
    assert s.gross_loss == pytest.approx(100.0)     # positive magnitude
    assert s.avg_win == pytest.approx(300.0)
    assert s.avg_loss == pytest.approx(100.0)
    assert s.profit_factor == pytest.approx(3.0)
    assert s.best.ticker == "AAPL" and s.worst.ticker == "MSFT"
    assert s.by_ticker() == {"AAPL": pytest.approx(300.0), "MSFT": pytest.approx(-100.0)}


def test_profit_factor_none_without_losses(session):
    p = service.create_portfolio(session, "r5", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0)
    service.execute_trade(session, p, "AAPL", TradeSide.SELL, 10, price=110.0)
    # No losing trade => undefined rather than infinity, so the API stays JSON-safe.
    assert service.realized_summary(p).profit_factor is None


def test_realized_holding_period_is_quantity_weighted(session):
    p = service.create_portfolio(session, "r6", 100_000)
    service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 10, price=100.0,
        executed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 30, price=100.0,
        executed_at=datetime(2026, 1, 11, tzinfo=timezone.utc),
    )
    service.execute_trade(
        session, p, "AAPL", TradeSide.SELL, 40, price=110.0,
        executed_at=datetime(2026, 1, 21, tzinfo=timezone.utc),
    )
    # Weighted entry = (10*Jan1 + 30*Jan11)/40 = Jan 8.5 => 12.5 days held.
    assert service.realized_lots(p)[0].holding_days == pytest.approx(12.5)


def test_realized_respects_until(session):
    p = service.create_portfolio(session, "r7", 100_000)
    service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 10, price=100.0,
        executed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    service.execute_trade(
        session, p, "AAPL", TradeSide.SELL, 10, price=150.0,
        executed_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
    )
    cutoff = datetime(2026, 2, 1, tzinfo=timezone.utc)
    assert service.realized_lots(p, until=cutoff) == []
    assert len(service.realized_lots(p)) == 1


def test_no_realized_lots_without_sales(session):
    p = service.create_portfolio(session, "r8", 100_000)
    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0)
    s = service.realized_summary(p)
    assert s.lots == [] and s.realized_pnl == 0
    assert s.win_rate_pct is None and s.avg_win is None


# --------------------------------------------------------------------------- #
# Benchmark-relative return & risk metrics
# --------------------------------------------------------------------------- #
def test_performance_benchmark_and_alpha(session, monkeypatch):
    from datetime import date

    from stock_agent.portfolio import performance as perf

    p = service.create_portfolio(session, "b1", 10_000)
    service.execute_trade(
        session, p, "AAPL", TradeSide.BUY, 10, price=100.0,
        executed_at=datetime(2026, 7, 1, 15, 0, tzinfo=timezone.utc),
    )
    # AAPL 100 -> 110 (+10% on a 10k book = +1000). SPY 400 -> 424 (+6%).
    prices = {
        ("AAPL", date(2026, 7, 1)): 100.0,
        ("AAPL", date(2026, 7, 31)): 110.0,
        ("SPY", date(2026, 7, 1)): 400.0,
        ("SPY", date(2026, 7, 31)): 424.0,
    }
    monkeypatch.setattr(perf, "close_price_on_or_before", lambda t, d: prices[(t, d)])

    r = perf.performance(p, date(2026, 7, 1), date(2026, 7, 31), tz=timezone.utc)
    assert r.benchmark == "SPY"
    assert r.benchmark_return_pct == pytest.approx(6.0)
    assert r.total_gain == pytest.approx(100.0)          # 10 shares * +10
    assert r.total_gain_pct == pytest.approx(1.0)        # on a 10,000 book
    assert r.alpha_pct == pytest.approx(1.0 - 6.0)       # trailing the index


def test_performance_benchmark_can_be_disabled(session, monkeypatch):
    from datetime import date

    from stock_agent.portfolio import performance as perf

    p = service.create_portfolio(session, "b2", 10_000)
    seen: list[str] = []

    def fake(ticker, day):
        seen.append(ticker)
        return 100.0

    monkeypatch.setattr(perf, "close_price_on_or_before", fake)
    r = perf.performance(
        p, date(2026, 7, 1), date(2026, 7, 31), tz=timezone.utc, benchmark=None
    )
    assert r.benchmark is None
    assert r.benchmark_return_pct is None and r.alpha_pct is None
    assert "SPY" not in seen  # no benchmark fetch when opted out


def test_performance_survives_benchmark_outage(session, monkeypatch):
    from datetime import date

    from stock_agent.data.market import MarketDataError
    from stock_agent.portfolio import performance as perf

    p = service.create_portfolio(session, "b3", 10_000)

    def flaky(ticker, day):
        if ticker == "SPY":
            raise MarketDataError("rate limited")
        return 100.0

    monkeypatch.setattr(perf, "close_price_on_or_before", flaky)
    r = perf.performance(p, date(2026, 7, 1), date(2026, 7, 31), tz=timezone.utc)
    # The report still lands; only the benchmark leg is missing.
    assert r.benchmark is None and r.alpha_pct is None
    assert r.start_value == pytest.approx(10_000)


def _series(pairs):
    return [{"date": d, "value": v} for d, v in pairs]


def test_risk_metrics_drawdown():
    from stock_agent.portfolio import performance as perf

    # Mon-Fri: peak 120 on Tue, trough 90 on Thu => 25% drawdown.
    m = perf.risk_metrics(_series([
        ("2026-07-06", 100.0),
        ("2026-07-07", 120.0),
        ("2026-07-08", 108.0),
        ("2026-07-09", 90.0),
        ("2026-07-10", 96.0),
    ]))
    assert m.days == 5
    assert m.max_drawdown_pct == pytest.approx(25.0)
    assert m.max_drawdown_value == pytest.approx(30.0)
    assert m.peak_date == "2026-07-07"
    assert m.trough_date == "2026-07-09"
    assert m.total_return_pct == pytest.approx(-4.0)
    assert m.positive_days == 2 and m.negative_days == 2


def test_risk_metrics_skips_weekends():
    from stock_agent.portfolio import performance as perf

    # Sat 2026-07-11 and Sun 2026-07-12 are flat filler, not observations.
    m = perf.risk_metrics(_series([
        ("2026-07-10", 100.0),
        ("2026-07-11", 100.0),
        ("2026-07-12", 100.0),
        ("2026-07-13", 110.0),
    ]))
    assert m.days == 2                                # Fri + Mon only
    assert m.total_return_pct == pytest.approx(10.0)


def test_risk_metrics_flat_curve_has_no_ratios():
    from stock_agent.portfolio import performance as perf

    m = perf.risk_metrics(_series([
        ("2026-07-06", 100.0),
        ("2026-07-07", 100.0),
        ("2026-07-08", 100.0),
    ]))
    assert m.volatility_pct == pytest.approx(0.0)
    assert m.sharpe is None                           # zero stdev, not a divide
    assert m.sortino is None
    assert m.max_drawdown_pct == pytest.approx(0.0)


def test_risk_metrics_degenerate_input():
    from stock_agent.portfolio import performance as perf

    empty = perf.risk_metrics([])
    assert empty.days == 0 and empty.sharpe is None
    one = perf.risk_metrics(_series([("2026-07-06", 100.0)]))
    assert one.days == 1 and one.max_drawdown_pct is None


def test_risk_metrics_sharpe_is_positive_for_a_rising_curve():
    from stock_agent.portfolio import performance as perf

    days = ["2026-07-06", "2026-07-07", "2026-07-08", "2026-07-09", "2026-07-10"]
    m = perf.risk_metrics(_series(list(zip(days, [100.0, 101.0, 103.0, 104.0, 107.0]))))
    assert m.sharpe is not None and m.sharpe > 0
    assert m.volatility_pct is not None and m.volatility_pct > 0
    assert m.sortino is None                          # no down days => no downside dev
    assert m.best_day_pct == pytest.approx(100 * (107 / 104 - 1))  # the last leg


# --------------------------------------------------------------------------- #
# Multi-fund AI routing
# --------------------------------------------------------------------------- #
def _two_ai_funds(session):
    """The original AI fund plus a second one, as the live DB is laid out."""
    from stock_agent.db.models import AccountKind

    service.ensure_base_accounts(session)          # creates 'AI Trader' + 'AI Fund'
    second = service.create_account(session, "Steady AI Trader", AccountKind.AI)
    service.create_portfolio(session, "Steady AI Fund", 100_000.0, account=second)
    return service.get_ai_account(session), second


def test_list_ai_accounts_is_oldest_first(session):
    first, second = _two_ai_funds(session)
    names = [a.name for a in service.list_ai_accounts(session)]
    assert names == ["AI Trader", "Steady AI Trader"]
    assert first.name == "AI Trader"  # default stays the original fund


def test_resolve_ai_account_defaults_to_the_original(session):
    _two_ai_funds(session)
    assert service.resolve_ai_account(session).name == "AI Trader"
    assert service.resolve_ai_account(session, None).name == "AI Trader"
    assert service.resolve_ai_account(session, "  ").name == "AI Trader"


def test_resolve_ai_account_by_account_or_portfolio_name(session):
    _two_ai_funds(session)
    # Schedulers know their fund by JOURNAL_ACCOUNT or by PORTFOLIO — both work.
    assert service.resolve_ai_account(session, "Steady AI Trader").name == "Steady AI Trader"
    assert service.resolve_ai_account(session, "Steady AI Fund").name == "Steady AI Trader"


def test_resolve_ai_account_rejects_non_ai_account(session):
    """A misconfigured scheduler must fail loudly, not silently hit the default."""
    _two_ai_funds(session)
    human = service.create_account(session, "Ian")
    service.create_portfolio(session, "growth", 1_000.0, account=human)
    with pytest.raises(service.PortfolioError, match="not an AI account"):
        service.resolve_ai_account(session, "Ian")
    with pytest.raises(service.PortfolioError, match="not an AI account"):
        service.resolve_ai_account(session, "growth")


def test_resolve_ai_account_unknown_name(session):
    _two_ai_funds(session)
    with pytest.raises(service.PortfolioError, match="No AI fund matches"):
        service.resolve_ai_account(session, "Nope AI Fund")


def test_ai_portfolio_maps_each_account_to_its_own_fund(session):
    first, second = _two_ai_funds(session)
    assert service.ai_portfolio(session, first).name == "AI Fund"
    assert service.ai_portfolio(session, second).name == "Steady AI Fund"


def test_ai_fund_tokens_do_not_cross_authorize(session):
    """One fund's token must not authenticate as another fund."""
    first, second = _two_ai_funds(session)
    tok_first = service.issue_token(session, first)
    tok_second = service.issue_token(session, second)

    assert service.authenticate_token(session, tok_first).id == first.id
    assert service.authenticate_token(session, tok_second).id == second.id
    # This identity check is exactly what _require_account_auth relies on.
    assert service.authenticate_token(session, tok_second).id != first.id


def test_ensure_base_accounts_is_stable_with_several_ai_accounts(session):
    """Startup must not invent another AI fund once extras exist."""
    _two_ai_funds(session)
    before = [a.name for a in service.list_ai_accounts(session)]
    service.ensure_base_accounts(session)
    service.ensure_base_accounts(session)
    assert [a.name for a in service.list_ai_accounts(session)] == before


# --------------------------------------------------------------------------- #
# Drawdown state, Calmar, beta, monthly returns, trade quality
# --------------------------------------------------------------------------- #
def test_risk_metrics_current_drawdown_and_recovery():
    from stock_agent.portfolio import performance as perf

    # Peak 120 Tue, trough 90 Thu, back above 120 the next Tue; then slips.
    m = perf.risk_metrics(_series([
        ("2026-07-06", 100.0),
        ("2026-07-07", 120.0),
        ("2026-07-08", 108.0),
        ("2026-07-09", 90.0),
        ("2026-07-10", 96.0),
        ("2026-07-13", 121.0),
        ("2026-07-14", 125.0),
        ("2026-07-15", 115.0),
        ("2026-07-16", 110.0),
    ]))
    assert m.max_drawdown_pct == pytest.approx(25.0)
    assert m.recovery_date == "2026-07-13"           # first close >= the 120 peak
    assert m.current_drawdown_pct == pytest.approx(12.0)   # 110 vs the 125 high
    assert m.days_since_peak == 2


def test_risk_metrics_still_underwater():
    from stock_agent.portfolio import performance as perf

    m = perf.risk_metrics(_series([
        ("2026-07-06", 100.0),
        ("2026-07-07", 120.0),
        ("2026-07-08", 90.0),
        ("2026-07-09", 100.0),
    ]))
    assert m.recovery_date is None
    assert m.current_drawdown_pct == pytest.approx(100 * (120 - 100) / 120)
    # A curve at its high has zero current drawdown and zero days since peak.
    top = perf.risk_metrics(_series([("2026-07-06", 100.0), ("2026-07-07", 110.0)]))
    assert top.current_drawdown_pct == pytest.approx(0.0)
    assert top.days_since_peak == 0


def test_risk_metrics_calmar_needs_a_sample():
    from datetime import date, timedelta

    from stock_agent.portfolio import performance as perf

    short = perf.risk_metrics(_series([
        ("2026-07-06", 100.0), ("2026-07-07", 90.0), ("2026-07-08", 110.0),
    ]))
    assert short.annualized_return_pct is None and short.calmar is None

    # 30 weekdays, a dip on day 2, ends higher: enough to annualize.
    days, d = [], date(2026, 7, 6)
    while len(days) < 30:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    values = [100.0, 95.0] + [100.0 + i * 0.5 for i in range(28)]
    m = perf.risk_metrics(_series(list(zip(days, values))))
    assert m.annualized_return_pct is not None and m.annualized_return_pct > 0
    assert m.max_drawdown_pct == pytest.approx(5.0)
    assert m.calmar == pytest.approx(m.annualized_return_pct / 5.0)


def test_risk_metrics_beta_against_benchmark():
    from stock_agent.portfolio import performance as perf

    days = ["2026-07-06", "2026-07-07", "2026-07-08", "2026-07-09",
            "2026-07-10", "2026-07-13", "2026-07-14"]
    bench_vals = [100.0, 102.0, 101.0, 104.0, 103.0, 106.0, 105.0]
    bench = dict(zip(days, bench_vals))
    # Portfolio moving exactly 2x the index each day => beta 2, corr 1.
    port, v = [], 100.0
    for prev, cur in zip(bench_vals, bench_vals[1:]):
        v *= 1 + 2 * (cur / prev - 1)
        port.append(v)
    m = perf.risk_metrics(_series(list(zip(days, [100.0] + port))), benchmark=bench)
    assert m.benchmark_days == 6
    assert m.beta == pytest.approx(2.0)
    assert m.correlation == pytest.approx(1.0)

    # Missing index days are not pairs; too few pairs => no beta at all.
    sparse = {d: bench[d] for d in days[:3]}
    m2 = perf.risk_metrics(_series(list(zip(days, [100.0] + port))), benchmark=sparse)
    assert m2.benchmark_days == 2 and m2.beta is None and m2.correlation is None
    # No benchmark supplied: fields stay unset.
    assert perf.risk_metrics(_series(list(zip(days, [100.0] + port)))).beta is None


def test_monthly_returns_chain_to_total():
    from stock_agent.portfolio import performance as perf

    rows = perf.monthly_returns(_series([
        ("2026-06-29", 100.0),
        ("2026-06-30", 110.0),
        ("2026-07-01", 105.0),
        ("2026-07-31", 121.0),
        ("2026-08-03", 121.0),
        ("2026-08-14", 60.5),
    ]))
    assert [r["month"] for r in rows] == ["2026-06", "2026-07", "2026-08"]
    assert rows[0]["return_pct"] == pytest.approx(10.0)      # 100 -> 110
    assert rows[1]["return_pct"] == pytest.approx(10.0)      # 110 -> 121, not 105 -> 121
    assert rows[2]["return_pct"] == pytest.approx(-50.0)
    total = 1.0
    for r in rows:
        total *= 1 + r["return_pct"] / 100
    assert total == pytest.approx(60.5 / 100)
    assert perf.monthly_returns([]) == []


def test_realized_trade_quality_stats(session):
    p = service.create_portfolio(session, "rq", 100_000)

    def rt(ticker, buy, sell, day_open, day_close):
        service.execute_trade(
            session, p, ticker, TradeSide.BUY, 10, price=buy,
            executed_at=datetime(2026, 1, day_open, tzinfo=timezone.utc),
        )
        service.execute_trade(
            session, p, ticker, TradeSide.SELL, 10, price=sell,
            executed_at=datetime(2026, 1, day_close, tzinfo=timezone.utc),
        )

    rt("A", 100, 130, 1, 3)    # +300, held 2d
    rt("B", 100, 110, 4, 8)    # +100, held 4d
    rt("C", 100, 90, 9, 19)    # -100, held 10d
    rt("D", 100, 80, 20, 22)   # -200, held 2d
    rt("E", 100, 100, 23, 24)  # scratch: breaks the losing streak
    rt("F", 100, 95, 25, 26)   # -50

    s = service.realized_summary(p)
    assert s.trade_count == 6
    assert s.expectancy == pytest.approx(50.0 / 6)          # +50 total over 6 trades
    assert s.payoff_ratio == pytest.approx(200.0 / (350.0 / 3))
    assert s.largest_win == pytest.approx(300.0)
    assert s.largest_loss == pytest.approx(200.0)
    assert s.max_win_streak == 2
    assert s.max_loss_streak == 2                           # C, D — E resets it
    assert s.median_holding_days_wins == pytest.approx(3.0)   # (2 + 4) / 2
    assert s.median_holding_days_losses == pytest.approx(2.0)  # 10, 2, 1 => 2


def test_realized_trade_quality_degenerate(session):
    p = service.create_portfolio(session, "rq2", 100_000)
    empty = service.realized_summary(p)
    assert empty.expectancy is None and empty.payoff_ratio is None
    assert empty.largest_win is None and empty.largest_loss is None
    assert empty.max_win_streak == 0 and empty.max_loss_streak == 0

    service.execute_trade(session, p, "AAPL", TradeSide.BUY, 10, price=100.0)
    service.execute_trade(session, p, "AAPL", TradeSide.SELL, 10, price=120.0)
    only_wins = service.realized_summary(p)
    assert only_wins.payoff_ratio is None                   # no loss to divide by
    assert only_wins.largest_loss is None
    assert only_wins.median_holding_days_losses is None


def test_api_context_reports_the_whole_fleet(tmp_path, monkeypatch):
    """/api/context is what an outside agent (the LINE bot) reads, so its shape
    is a contract: accounts → portfolios → positions, plus fleet totals."""
    from fastapi.testclient import TestClient

    from stock_agent.data.market import Quote
    from stock_agent.db import session as db_session
    from stock_agent.db.models import TradeSide
    from stock_agent.web import app as web

    monkeypatch.setenv("STOCK_AGENT_DB", str(tmp_path / "ctx.db"))
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_SessionLocal", None)
    # The day-P/L pin (2026-10-16) is process state backed by a repo-root file; keep the
    # live pins out of the test so the quote stub's previous_close is what gets served.
    from stock_agent.data import market
    monkeypatch.setattr(market, "_PIN_PATH", str(tmp_path / "pins.json"))
    monkeypatch.setattr(market, "_PIN", {})
    monkeypatch.setattr(market, "_PIN_DAY", None)
    # No network in tests: every price the endpoint asks for comes from here.
    monkeypatch.setattr(
        web,
        "cached_quote",
        lambda t: Quote(ticker=t, name=t, price=120.0, currency="USD",
                        previous_close=100.0, as_of=None),
    )

    db_session.init_engine()
    with db_session.get_session() as s:
        service.ensure_base_accounts(s)
        p = service.create_portfolio(s, "ctx", 1000.0, account=service.get_default_account(s))
        service.execute_trade(s, p, "AAPL", TradeSide.BUY, 2, price=100.0, note="why not")

    body = TestClient(web.app).get("/api/context?trades=5").json()

    folio = next(
        f for a in body["accounts"] for f in a["portfolios"] if f["name"] == "ctx"
    )
    assert folio["cash"] == 800.0
    assert folio["positions"][0] == {
        "ticker": "AAPL", "quantity": 2.0, "avg_cost": 100.0, "price": 120.0,
        "previous_close": 100.0, "market_value": 240.0,
        "unrealized_pl": 40.0, "unrealized_pl_pct": 20.0,
    }
    assert folio["total_value"] == 1040.0
    # The AI trader's rationale is the field that makes trades worth reporting.
    assert folio["recent_trades"][0]["note"] == "why not"
    assert folio["pending_orders"] == []

    # AI Fund (100k, untouched) + ctx → fleet totals span every account.
    assert body["fleet"]["total_value"] == 101040.0
    assert body["fleet"]["total_pl"] == 40.0
    assert body["market"]["market_timezone"] == "America/New_York"


# --------------------------------------------------------------------------- #
# Trade rationale: attached to the fill, on every write path
# --------------------------------------------------------------------------- #
def test_trade_request_accepts_and_normalises_note():
    from stock_agent.web.app import TradeRequest

    r = TradeRequest(portfolio="p", ticker="AAPL", side="BUY", quantity=1, note="  earnings beat  ")
    assert r.note == "earnings beat"                      # trimmed
    for blank in ("", "   ", None):
        r = TradeRequest(portfolio="p", ticker="AAPL", side="BUY", quantity=1, note=blank)
        assert r.note is None                             # never store an empty string
    assert TradeRequest(portfolio="p", ticker="AAPL", side="BUY", quantity=1).note is None


def test_trade_request_rejects_unknown_fields_and_oversized_note():
    """Extras must 422, not vanish — a dropped field is how the note went
    missing on 36/36 trades without anyone noticing."""
    import pydantic

    from stock_agent.web.app import TradeRequest

    with pytest.raises(pydantic.ValidationError, match="extra"):
        TradeRequest(portfolio="p", ticker="AAPL", side="BUY", quantity=1, notes="typo")
    with pytest.raises(pydantic.ValidationError):
        TradeRequest(portfolio="p", ticker="AAPL", side="BUY", quantity=1, note="x" * 501)
    assert TradeRequest(portfolio="p", ticker="AAPL", side="BUY", quantity=1, note="x" * 500).note


def test_place_order_note_lands_on_immediate_fill(session, monkeypatch):
    from stock_agent.portfolio import service as svc

    class Q:
        price = 100.0
    monkeypatch.setattr(svc, "get_quote", lambda t: Q())

    p = service.create_portfolio(session, "note-open", 10_000)
    t = service.place_order(
        session, p, "NVDA", TradeSide.BUY, 1, note="momentum entry", market_open=True
    )
    assert t.note == "momentum entry"
    assert p.trades[-1].note == "momentum entry"          # persisted on the ledger row


def test_place_order_note_survives_the_queue(session, monkeypatch):
    """After-hours orders park in PendingOrder; the reason must ride along and
    end up on the Trade the open produces — that is the path the funds hit."""
    from stock_agent.db.models import OrderStatus
    from stock_agent.portfolio import service as svc

    class Q:
        price = 50.0
    monkeypatch.setattr(svc, "get_quote", lambda t: Q())

    p = service.create_portfolio(session, "note-queued", 10_000)
    o = service.place_order(
        session, p, "AAPL", TradeSide.BUY, 4, note="pre-market thesis", market_open=False
    )
    assert o.note == "pre-market thesis"

    done = service.process_pending_orders(session, market_open=True)
    assert [x.status for x in done] == [OrderStatus.FILLED]
    filled = [t for t in p.trades if t.ticker == "AAPL"]
    assert len(filled) == 1 and filled[0].note == "pre-market thesis"


def test_place_order_without_note_stays_null(session, monkeypatch):
    """No rationale given → NULL, not ''. Keeps the audit distinction intact."""
    from stock_agent.portfolio import service as svc

    class Q:
        price = 10.0
    monkeypatch.setattr(svc, "get_quote", lambda t: Q())

    p = service.create_portfolio(session, "note-null", 1_000)
    t = service.place_order(session, p, "MSFT", TradeSide.BUY, 1, market_open=True)
    assert t.note is None

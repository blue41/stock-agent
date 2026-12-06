"""AI trader cost controls: idle-round skip, research model split, prompt
caching and per-round usage logging.

No network and no API calls: quotes, snapshots, headlines, the clock and the
Anthropic client are all stubbed, and the DB is in memory.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import anthropic
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from stock_agent import config as config_mod
from stock_agent.ai import trader, usage as usage_mod
from stock_agent.ai.summarizer import candidates
from stock_agent.config import Config
from stock_agent.data.market import MARKET_TZ, MarketDataError, Quote
from stock_agent.db.models import AccountKind, Base, TradeSide
from stock_agent.portfolio import service

# Tuesday 2026-12-01, a full NYSE session.
OPEN = datetime(2026, 12, 1, 9, 35, tzinfo=MARKET_TZ).astimezone(timezone.utc)
LATER = OPEN + timedelta(minutes=15)


def _usage(inp=0, out=0, read=0, write=0, write_5m=0, searches=0):
    return NS(
        input_tokens=inp, output_tokens=out,
        cache_read_input_tokens=read, cache_creation_input_tokens=write,
        cache_creation=NS(ephemeral_5m_input_tokens=write_5m,
                          ephemeral_1h_input_tokens=write - write_5m),
        server_tool_use=NS(web_search_requests=searches),
    )


class FakeClient:
    """Records every request; answers research with text and decisions with HOLD."""

    def __init__(self):
        self.research: list[dict] = []
        self.decision: list[dict] = []
        self.research_replies: list = []
        self.decision_text = json.dumps({"decisions": [], "summary": "Holding."})
        self.messages = self

    def create(self, **kw):
        self.research.append(kw)
        if self.research_replies:
            return self.research_replies.pop(0)
        return NS(stop_reason="end_turn", content=[NS(type="text", text="Quiet day.")],
                  usage=_usage(inp=20_000, out=1_000, searches=3))

    def stream(self, **kw):
        self.decision.append(kw)
        message = NS(content=[NS(type="text", text=self.decision_text)],
                     usage=_usage(inp=3_000, out=500))

        class _Stream:
            def __enter__(self_inner):
                return NS(get_final_message=lambda: message)

            def __exit__(self_inner, *exc):
                return False

        return _Stream()

    @property
    def calls(self) -> int:
        return len(self.research) + len(self.decision)


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, expire_on_commit=False, future=True)()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def fund(session):
    """An AI fund holding TSLA (not on the watchlist)."""
    acct = service.create_account(session, "ai-cost", AccountKind.AI)
    p = service.create_portfolio(session, "cost-fund", 10_000, account=acct)
    service.execute_trade(session, p, "TSLA", TradeSide.BUY, 5, price=100.0)
    return p


@pytest.fixture()
def world(monkeypatch):
    """Mutable market, clock, headlines and client the trader sees."""
    w = NS(prices={"TSLA": 100.0, "AAPL": 200.0, "SPY": 600.0}, now=OPEN,
           headlines=None, client=FakeClient(), as_of=None, closes={})

    def quote(t):
        if t not in w.prices:
            raise MarketDataError(f"no {t}")
        return Quote(t, w.prices[t], "USD", None, None, w.as_of)

    monkeypatch.setattr(trader, "get_quote", quote)
    monkeypatch.setattr(trader, "build_snapshot",
                        lambda t, **kw: NS(to_prompt=lambda: f"Ticker: {t}"))
    monkeypatch.setattr(trader, "_brightdata_headlines", lambda tickers: w.headlines)
    monkeypatch.setattr(trader, "_now", lambda: w.now)
    monkeypatch.setattr(trader, "close_price_on_or_before", lambda t, d: w.closes.get(t))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: w.client)
    return w


def _cfg(**kw) -> Config:
    base = dict(
        anthropic_api_key="sk-test", anthropic_oauth_token=None, use_oauth_token=False,
        model="claude-opus-5-5", db_path=Path("unused.db"), ai_interval_min=(15, 15),
        ai_market_hours_only=True, show_ai_panel=False, timezone=None,
    )
    return Config(**(base | kw))


def _round(session, fund, *, skip_idle=True, config=None):
    return trader.run_ai_trader(
        session, fund, watchlist=["AAPL", "SPY"], config=config or _cfg(),
        skip_idle=skip_idle,
    )


def _entries(session, fund):
    rows = [e for e in service.list_journal(session, fund.account) if e.kind == "ai_round"]
    return sorted(rows, key=lambda e: e.id)


# --------------------------------------------------------------------------- #
# Idle skip
# --------------------------------------------------------------------------- #
def test_idle_round_makes_no_claude_call_records_hold_and_logs(session, fund, world, caplog):
    _round(session, fund)
    assert world.client.calls == 2
    world.now = LATER
    world.prices["TSLA"] = 101.9  # under the 2% threshold

    with caplog.at_level("INFO", logger="stock_agent.trader"):
        result = _round(session, fund)

    assert world.client.calls == 2  # no further research or decision call
    assert result["skipped"] is True
    assert [d["action"] for d in result["decisions"]] == ["HOLD"]
    assert result["decisions"][0]["executed"] is False
    assert result["skip"]["threshold_pct"] == 2.0
    assert result["skip"]["moves_pct"] == {"TSLA": 1.9, "AAPL": 0.0, "SPY": 0.0}
    assert result["skip"]["news_checked"] is False
    entry = _entries(session, fund)[-1]
    assert "skipped (idle), HOLD" in entry.title
    assert "no Claude call" in entry.body and "TSLA +1.90%" in entry.body
    assert "news not checked" in entry.body
    assert "AI round skipped for cost-fund" in caplog.text and "2%" in caplog.text
    assert entry not in candidates(session, limit=50)  # no summarizer spend either


@pytest.mark.parametrize("ticker,price", [
    ("TSLA", 102.5),   # held name up
    ("TSLA", 97.0),    # held name down
    ("AAPL", 205.0),   # watchlist name
])
def test_a_move_over_the_threshold_runs_the_round(session, fund, world, ticker, price):
    _round(session, fund)
    world.now = LATER
    world.prices[ticker] = price
    result = _round(session, fund)
    assert "skipped" not in result
    assert len(world.client.research) == 2 and len(world.client.decision) == 2


def test_slow_drift_is_measured_from_the_last_decision_not_the_last_skip(session, fund, world):
    _round(session, fund)
    world.now, world.prices["TSLA"] = LATER, 101.5
    assert _round(session, fund)["skipped"]
    world.now, world.prices["TSLA"] = LATER + timedelta(minutes=15), 102.5
    assert "skipped" not in _round(session, fund)


def test_first_round_of_a_trading_day_runs_with_no_move(session, fund, world):
    assert "skipped" not in _round(session, fund)  # no earlier decision at all
    world.now = LATER
    assert _round(session, fund)["skipped"]
    world.now = OPEN + timedelta(days=1)
    assert "skipped" not in _round(session, fund)
    assert len(world.client.decision) == 2


def test_a_pre_market_run_does_not_use_up_the_sessions_first_round(session, fund, world):
    world.now = OPEN - timedelta(hours=1)
    _round(session, fund, skip_idle=False)
    world.now = OPEN
    assert "skipped" not in _round(session, fund)


def test_fresh_headline_runs_the_round(session, fund, world):
    world.headlines = "Recent headlines (Bright Data):\n  [TSLA] old story"
    _round(session, fund)
    world.now = LATER
    assert _round(session, fund)["skip"]["news_checked"] is True
    world.headlines += "\n  [TSLA] new story"
    assert "skipped" not in _round(session, fund)


def test_unusable_quote_runs_the_round(session, fund, world):
    _round(session, fund)
    world.now = LATER
    del world.prices["SPY"]
    assert "skipped" not in _round(session, fund)


def test_stale_quote_during_the_session_runs_the_round(session, fund, world):
    _round(session, fund)
    world.now = LATER
    world.as_of = OPEN - timedelta(days=1)
    assert "skipped" not in _round(session, fund)


def test_same_day_quote_timestamp_still_skips(session, fund, world):
    """Yahoo's daily bar stamps the live session as midnight Eastern."""
    world.as_of = datetime(2026, 12, 1, tzinfo=MARKET_TZ)
    _round(session, fund)
    world.now = LATER
    assert _round(session, fund)["skipped"]


def test_newly_held_ticker_runs_the_round(session, fund, world):
    _round(session, fund)
    world.now = LATER
    world.prices["NVDA"] = 150.0
    service.execute_trade(session, fund, "NVDA", TradeSide.BUY, 1, price=150.0)
    assert "skipped" not in _round(session, fund)


def test_explicit_rounds_and_a_zero_threshold_never_skip(session, fund, world):
    _round(session, fund)
    world.now = LATER
    assert "skipped" not in _round(session, fund, skip_idle=False)
    assert "skipped" not in _round(session, fund, config=_cfg(ai_idle_skip_pct=0.0))
    assert len(world.client.decision) == 3


def test_the_auto_trade_loop_asks_for_the_idle_skip(monkeypatch):
    from contextlib import nullcontext

    from stock_agent.web import app as web

    seen = {}
    monkeypatch.setattr(web, "get_session", lambda: nullcontext(None))
    monkeypatch.setattr(web, "_resolve_ai", lambda s, f: (NS(name="AI Trader"), None))
    monkeypatch.setattr(trader, "run_ai_trader",
                        lambda s, p, **kw: seen.update(kw) or {"decisions": []})
    web._run_ai_round()
    assert seen == {"skip_idle": True}


@pytest.mark.parametrize("raw,expected", [
    ("", 2.0), ("3.5", 3.5), ("0", 0.0), ("off", 0.0), ("-1", 0.0),
    ("junk", 2.0), ("nan", 2.0),
])
def test_idle_skip_setting(monkeypatch, raw, expected):
    monkeypatch.setenv("STOCK_AGENT_AI_IDLE_SKIP_PCT", raw)
    assert config_mod.load_config().ai_idle_skip_pct == expected


# --------------------------------------------------------------------------- #
# Models and prompt caching
# --------------------------------------------------------------------------- #
def test_research_uses_its_own_model_and_decision_uses_config_model(session, fund, world):
    _round(session, fund, config=_cfg(model="decide-model", ai_research_model="research-model"))
    assert world.client.research[0]["model"] == "research-model"
    assert world.client.decision[0]["model"] == "decide-model"


def test_research_model_setting_and_default(monkeypatch):
    monkeypatch.delenv("STOCK_AGENT_AI_RESEARCH_MODEL", raising=False)
    monkeypatch.setenv("STOCK_AGENT_MODEL", "claude-opus-5-5")
    assert config_mod.load_config().ai_research_model == "claude-sonnet-5"
    monkeypatch.setenv("STOCK_AGENT_AI_RESEARCH_MODEL", "claude-sonnet-5-5")
    assert config_mod.load_config().ai_research_model == "claude-sonnet-5-5"


@pytest.mark.parametrize("oauth", [False, True])
def test_only_the_fixed_system_prompt_carries_cache_control(session, fund, world, oauth):
    cfg = _cfg(use_oauth_token=oauth, anthropic_oauth_token="tok" if oauth else None)
    _round(session, fund, config=cfg)
    for request, prompt in (
        (world.client.research[0], trader.RESEARCH_SYSTEM),
        (world.client.decision[0], trader.TRADER_SYSTEM),
    ):
        # The trader always authenticates by API key: no OAuth identity block.
        assert request["system"] == [{
            "type": "text", "text": prompt,
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }]
        assert "cache_control" not in json.dumps(request["messages"])
        assert "cache_control" not in request


# --------------------------------------------------------------------------- #
# Usage logging
# --------------------------------------------------------------------------- #
def test_round_usage_sums_every_call_and_prices_it(session, fund, world):
    world.client.research_replies = [
        NS(stop_reason="pause_turn", content=[], usage=_usage(inp=1_000, searches=2)),
        NS(stop_reason="end_turn", content=[NS(type="text", text="brief")],
           usage=_usage(inp=2_000, out=100, read=500, write=300, write_5m=100, searches=1)),
    ]
    record = _round(session, fund)["usage"]

    assert record["status"] == "ran"
    assert record["models"] == ["claude-sonnet-5", "claude-opus-5-5"]
    assert [c["phase"] for c in record["calls"]] == ["research", "research", "decision"]
    assert record["input_tokens"] == 6_000
    assert record["output_tokens"] == 600
    assert record["cache_read_input_tokens"] == 500
    assert record["cache_creation_input_tokens"] == 300
    assert record["web_search_requests"] == 3
    research = (3_000 * 2 + 100 * 10 + 500 * 0.20 + 100 * 2.50 + 200 * 4) / 1e6 + 3 * 0.01
    decision = (3_000 * 4 + 500 * 20) / 1e6
    assert record["est_usd"] == pytest.approx(research + decision)
    assert _entries(session, fund)[-1].payload["usage"] == record


def test_skip_records_zero_and_totals_add_up(session, fund, world):
    first = _round(session, fund)["usage"]
    world.now = LATER
    skipped = _round(session, fund)["usage"]

    assert skipped["status"] == "skipped" and skipped["calls"] == []
    assert skipped["est_usd"] == 0
    assert all(skipped[k] == 0 for k in usage_mod._COUNTERS)
    totals = usage_mod.usage_totals(session)
    assert (totals["rounds"], totals["ran"], totals["skipped"]) == (2, 1, 1)
    assert totals["input_tokens"] == first["input_tokens"]
    assert totals["web_search_requests"] == 3
    assert totals["est_usd"] == pytest.approx(first["est_usd"])
    later = datetime.now(timezone.utc) + timedelta(days=1)
    assert usage_mod.usage_totals(session, since=later)["rounds"] == 0


def test_unpriced_model_reports_unknown_cost(session, fund, world):
    record = _round(session, fund, config=_cfg(model="claude-test"))["usage"]
    assert record["est_usd"] is None
    assert record["input_tokens"] == 23_000
    assert usage_mod.usage_totals(session)["unpriced_rounds"] == 1


def test_failed_round_keeps_its_cost_and_is_not_a_reference(session, fund, world):
    session.commit()
    world.client.decision_text = "not json"
    with pytest.raises(json.JSONDecodeError):
        _round(session, fund)
    session.rollback()  # what get_session does when the error propagates

    totals = usage_mod.usage_totals(session)
    assert totals["failed"] == 1 and totals["input_tokens"] == 23_000
    world.now = LATER
    world.client.decision_text = json.dumps({"decisions": [], "summary": "ok"})
    assert "skipped" not in _round(session, fund)


# --------------------------------------------------------------------------- #
# Decision prompt: scoreboard vs SPY, recent rounds, configurable watchlist
# --------------------------------------------------------------------------- #
def _decision_prompt(world, i=-1) -> str:
    return world.client.decision[i]["messages"][0]["content"]


def test_prompt_carries_total_value_and_return_vs_spy_since_inception(session, fund, world):
    world.prices["TSLA"] = 120.0          # 5 x 120 + 9,500 cash = 10,100: +1.00%
    world.closes["SPY"] = 500.0           # SPY 600 now: +20.00%
    _round(session, fund, skip_idle=False)
    prompt = _decision_prompt(world)
    assert "Total value 10,100.00 USD (cash 9,500.00, 94.1%) · started with 10,000.00" in prompt
    assert "fund +1.00% · SPY +20.00% · vs SPY -19.00 pts" in prompt


def test_missing_held_price_drops_the_comparison_not_the_round(session, fund, world):
    del world.prices["TSLA"]
    _round(session, fund, skip_idle=False)
    prompt = _decision_prompt(world)
    assert "Total value unavailable" in prompt
    assert "vs SPY" not in prompt


def test_benchmark_window_return_and_logged_ai_cost(session, fund, world, monkeypatch):
    from datetime import date

    from stock_agent.portfolio import performance

    monkeypatch.setattr(performance, "close_price_on_or_before", lambda t, d: None)
    world.closes["SPY"] = 600.0
    cfg = _cfg(ai_benchmark_since=date(2026, 11, 5))
    _round(session, fund, skip_idle=False, config=cfg)
    first = _decision_prompt(world)
    assert "Since 2026-11-05 (benchmark window, includes that day)" in first
    assert "AI cost logged" not in first  # nothing logged before this round

    world.now = LATER
    _round(session, fund, skip_idle=False, config=cfg)
    second = _decision_prompt(world)
    cost = usage_mod.usage_totals(session)["est_usd"]
    first_round_cost = _entries(session, fund)[0].payload["usage"]["est_usd"]
    assert f"AI cost logged since 2026-11-05: ~${first_round_cost:,.2f} over 1 decided round(s)" in second
    assert cost > first_round_cost


def test_prompt_lists_recent_decided_rounds_not_idle_skips(session, fund, world, monkeypatch):
    monkeypatch.setattr(service, "place_order", lambda *a, **kw: NS(price=200.0))
    world.client.decision_text = json.dumps({
        "decisions": [{"action": "BUY", "ticker": "AAPL", "quantity": 2, "rationale": "r"}],
        "summary": "Bought some AAPL.",
    })
    _round(session, fund)                             # decided, buys AAPL
    world.now = LATER
    assert _round(session, fund).get("skipped")       # idle skip: not a decided round
    world.client.decision_text = json.dumps({"decisions": [], "summary": "Holding."})
    _round(session, fund, skip_idle=False)
    _round(session, fund, skip_idle=False)
    prompt = _decision_prompt(world)
    assert "Your last 2 decided round(s), newest first:" in prompt
    assert "BUY 2 AAPL filled @ 200.00. Bought some AAPL." in prompt
    assert "HOLD. Holding." in prompt
    assert "Idle round" not in prompt and "Skipped" not in prompt


def test_watchlist_comes_from_config_unless_the_caller_names_one(session, fund, world):
    world.prices["MSFT"] = 400.0
    trader.run_ai_trader(session, fund, config=_cfg(ai_watchlist=("MSFT",)))
    assert "MSFT" in world.client.research[-1]["messages"][0]["content"]
    assert "Ticker: MSFT" in _decision_prompt(world)
    assert "Ticker: NVDA" not in _decision_prompt(world)
    _round(session, fund, skip_idle=False, config=_cfg(ai_watchlist=("MSFT",)))
    assert "Ticker: MSFT" not in _decision_prompt(world)  # explicit ["AAPL", "SPY"] wins


@pytest.mark.parametrize("raw,expected", [
    ("", None), ("  ", None), ("aapl, msft NVDA,,aapl", ("AAPL", "MSFT", "NVDA")),
])
def test_watchlist_setting(monkeypatch, raw, expected):
    monkeypatch.setenv("STOCK_AGENT_AI_WATCHLIST", raw)
    assert config_mod.load_config().ai_watchlist == expected


@pytest.mark.parametrize("raw,expected", [("", None), ("2026-11-05", "2026-11-05"), ("Nov 5", None)])
def test_benchmark_since_setting(monkeypatch, raw, expected):
    monkeypatch.setenv("STOCK_AGENT_AI_BENCHMARK_SINCE", raw)
    got = config_mod.load_config().ai_benchmark_since
    assert (got.isoformat() if got else None) == expected

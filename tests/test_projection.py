"""Projections: an AI fund's structured call on a ticker, journaled.

No network: the Claude client, the market snapshot and quotes are stubbed; the
DB is a scratch file. What is pinned: the call goes through build_client /
system_prompt (so the OAuth flag is honoured and the identity block is present
exactly on that path), the fund's own context is in the prompt, model output is
normalized, the entry lands in the journal with its payload, and the HTTP
routes keep /api/ai/run's auth contract (own token only) and open reads.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from stock_agent.ai import projection
from stock_agent.ai.analyst import AIUnavailableError, MarketSnapshot
from stock_agent.ai.client import CLAUDE_CODE_IDENTITY
from stock_agent.config import Config
from stock_agent.web import app as web

PRICE = 120.0
MODEL_OUTPUT = {
    "direction": "UP",
    "confidence": 0.7,
    "expected_move_pct": 8.0,
    "range_low_pct": -3.0,
    "range_high_pct": 15.0,
    "summary": "NVDA likely grinds higher into earnings.",
    "thesis": "Momentum is intact and the fund's entry thesis still holds.",
    "drivers": ["Data-center demand", "Buyback support"],
    "risks": ["Export-control headlines"],
    "invalidation": "A close below 110 on volume.",
}


def _cfg(*, api_key="sk-test", oauth=None, use_oauth=False, timezone=None):
    return Config(
        anthropic_api_key=api_key, anthropic_oauth_token=oauth, use_oauth_token=use_oauth,
        model="claude-test", db_path=Path("unused.db"), ai_interval_min=None,
        ai_market_hours_only=True, show_ai_panel=False, timezone=timezone,
    )


class FakeClaude:
    """Stands in for anthropic.Anthropic: records each messages.stream() call
    and returns canned structured output. Set ``text = None`` for a reply with
    no text block, ``stop_reason`` for an abnormal stop."""

    def __init__(self, text: str):
        self.text, self.calls = text, []
        self.stop_reason = "end_turn"
        self.messages = self

    def stream(self, **kw):
        self.calls.append(kw)
        fake = self

        class _Stream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                content = [SimpleNamespace(type="thinking", thinking="")]
                if fake.text is not None:
                    content.append(SimpleNamespace(type="text", text=fake.text))
                return SimpleNamespace(content=content, stop_reason=fake.stop_reason)

        return _Stream()


def _snapshot(ticker, lookback_days=120):
    return MarketSnapshot(
        ticker=ticker.upper(), name="NVIDIA", price=PRICE, currency="USD", change_pct=1.2,
        period_days=lookback_days, period_return_pct=25.0, high_52w=130.0, low_52w=80.0,
        volatility_pct=45.0, fundamentals={"marketCap": 3e12},
    )


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    """Two AI funds with tokens; Bold holds NVDA with a fill rationale and a note about it."""
    from stock_agent.data.market import Quote
    from stock_agent.db import session as db_session
    from stock_agent.db.models import AccountKind, TradeSide
    from stock_agent.portfolio import service

    monkeypatch.setenv("STOCK_AGENT_DB", str(tmp_path / "proj.db"))
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_SessionLocal", None)
    quote = lambda t: Quote(ticker=t.upper(), name=t, price=PRICE, currency="USD",  # noqa: E731
                            previous_close=PRICE, as_of=None)
    monkeypatch.setattr(service, "get_quote", quote)
    monkeypatch.setattr(web, "cached_quote", quote)

    fake = FakeClaude(json.dumps(MODEL_OUTPUT))
    monkeypatch.setattr(projection, "build_client", lambda cfg: fake)
    monkeypatch.setattr(projection, "build_snapshot", _snapshot)
    monkeypatch.setattr(projection, "_market_context", lambda: "Market context: VIX 15.0 · SPY +0.20% today")
    monkeypatch.setattr(projection, "load_config", lambda: _cfg())

    db_session.init_engine()
    with db_session.get_session() as s:
        service.ensure_base_accounts(s)                       # AI Trader + AI Fund
        bold = service.create_account(s, "Bold AI Trader", AccountKind.AI)
        p = service.create_portfolio(s, "Bold AI Fund", 100_000.0, account=bold)
        service.execute_trade(s, p, "NVDA", TradeSide.BUY, 10, price=100.0, note="breakout over the 50dma")
        service.add_journal_entry(
            s, bold, "NVDA earnings on the 20th; hold through unless 110 breaks.", title="NVDA plan"
        )
        tokens = {
            "ai": service.issue_token(s, service.get_ai_account(s)),
            "bold": service.issue_token(s, bold),
        }
    return SimpleNamespace(client=TestClient(web.app), tokens=tokens, claude=fake, db=db_session)


def _auth(token):
    return {"Authorization": "Bearer " + token}


def _bold(s):
    from stock_agent.portfolio import service
    return service.get_account(s, "Bold AI Trader")


# --------------------------------------------------------------------------- #
# The call itself
# --------------------------------------------------------------------------- #
def test_project_records_the_call_in_the_journal(fleet):
    from stock_agent.portfolio import service

    with fleet.db.get_session() as s:
        bold = _bold(s)
        p = projection.project(s, bold, "nvda", config=_cfg())
        entries = [e for e in service.list_journal(s, bold) if e.kind == "projection"]
        assert len(entries) == 1
        e = entries[0]
        assert e.title == "Projection — NVDA: UP over 20 sessions (70%)"
        assert "NVDA likely grinds higher" in e.body
        assert "Call: UP · confidence 70% · next 20 sessions · expected +8.0% (range -3.0% to +15.0%) from 120.00" in e.body
        assert "Why: Momentum" in e.body and "- Data-center demand" in e.body and "Wrong if: A close below 110" in e.body
        assert e.payload["ticker"] == "NVDA" and e.payload["price_at"] == PRICE
        assert e.payload["position"] == {"quantity": 10.0, "avg_cost": 100.0}
        assert e.payload["auth"] == "api_key" and e.payload["model"] == "claude-test"
        assert e.payload["portfolio"] == "Bold AI Fund"
        assert p["id"] == e.id and p["account"] == "Bold AI Trader"
    assert p["direction"] == "UP" and p["confidence"] == 0.7 and p["horizon_sessions"] == 20
    assert p["drivers"] == ["Data-center demand", "Buyback support"]


def test_prompt_is_made_from_the_funds_seat(fleet):
    with fleet.db.get_session() as s:
        projection.project(s, _bold(s), "NVDA", config=_cfg())
    call = fleet.claude.calls[-1]
    user = call["messages"][0]["content"]
    assert "Fund: Bold AI Trader" in user
    assert "next 20 trading sessions (about 4 weeks)" in user
    assert "Position: 10 shares, avg cost 100.00 (+20.0% unrealized)" in user
    assert "BUY 10 @ 100.00 — breakout over the 50dma" in user
    assert "[note] NVDA plan: NVDA earnings on the 20th" in user
    assert "Market context: VIX 15.0" in user
    assert "Ticker: NVDA (NVIDIA)" in user                         # the analyst's snapshot, reused
    assert call["model"] == "claude-test"
    assert call["thinking"] == {"type": "adaptive"}
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": projection.PROJECTION_SCHEMA}


def test_prompt_shows_no_position_when_the_fund_does_not_hold_it(fleet):
    with fleet.db.get_session() as s:
        projection.project(s, _bold(s), "AAPL", config=_cfg())
    user = fleet.claude.calls[-1]["messages"][0]["content"]
    assert "Position: none (not currently held)" in user
    assert "Recent trades in AAPL:\n  (none)" in user
    assert "Recent journal mentions of AAPL:\n  (none)" in user


def test_mentions_matches_whole_symbols_only():
    m = projection._mentions
    assert m("NVDA", "Trimmed NVDA.") and m("NVDA", "NVDA's earnings") and m("NVDA", "Bought NVDA, hold")
    assert not m("NVDA", "NVDA.TO moved") and not m("NVDA", "Nvidia news") and not m("NVDA", "xNVDA")
    assert m("SHOP.TO", "Watching SHOP.TO.") and not m("SHOP", "Watching SHOP.TO.")
    assert m("F", "F position trimmed") and not m("F", "Fund rebalance") and not m("T", "The token")
    assert not m("NVDA", None) and not m("NVDA", "")


def test_prompt_days_follow_the_reporting_zone(fleet):
    """An evening fill (22:30 ET = 02:30 UTC next day) belongs to the user's day."""
    from datetime import datetime, timezone as tz

    from stock_agent.db.models import TradeSide
    from stock_agent.portfolio import service

    with fleet.db.get_session() as s:
        p = service.get_portfolio(s, "Bold AI Fund")
        service.execute_trade(s, p, "NVDA", TradeSide.BUY, 1, price=101.0,
                              executed_at=datetime(2026, 10, 21, 2, 30, tzinfo=tz.utc))
        projection.project(s, _bold(s), "NVDA", config=_cfg(timezone="America/New_York"))
        projection.project(s, _bold(s), "NVDA", config=_cfg(timezone="UTC"))
    ny, utc = (c["messages"][0]["content"] for c in fleet.claude.calls[-2:])
    assert "2026-10-20 BUY 1 @ 101.00" in ny
    assert "2026-10-21 BUY 1 @ 101.00" in utc


def test_a_reply_without_text_fails_loudly_and_journals_nothing(fleet):
    """A refusal or a thinking budget blown must not become a SIDEWAYS/50% call
    the fund then reads back as its own."""
    from stock_agent.portfolio import service

    fleet.claude.text, fleet.claude.stop_reason = None, "max_tokens"
    with fleet.db.get_session() as s:
        with pytest.raises(RuntimeError, match="no projection .*max_tokens"):
            projection.project(s, _bold(s), "NVDA", config=_cfg())
        assert not [e for e in service.list_journal(s, _bold(s)) if e.kind == "projection"]
    r = fleet.client.post("/api/ai/project", json={"ticker": "NVDA", "fund": "Bold AI Fund"},
                          headers=_auth(fleet.tokens["bold"]))
    assert r.status_code == 502 and "stop_reason=max_tokens" in r.json()["detail"]
    assert fleet.client.get("/api/ai/projections").json() == []

    fleet.claude.text, fleet.claude.stop_reason = json.dumps(MODEL_OUTPUT), "refusal"   # text, but refused
    with fleet.db.get_session() as s:
        with pytest.raises(RuntimeError, match="refusal"):
            projection.project(s, _bold(s), "NVDA", config=_cfg())


def test_a_prior_projection_is_in_the_next_prompt(fleet):
    """The fund sees its own last call, so it can stay consistent or revise it."""
    with fleet.db.get_session() as s:
        projection.project(s, _bold(s), "NVDA", config=_cfg())
        projection.project(s, _bold(s), "NVDA", config=_cfg())
    user = fleet.claude.calls[-1]["messages"][0]["content"]
    assert "[projection] Projection — NVDA: UP over 20 sessions (70%): NVDA likely grinds higher" in user


@pytest.mark.parametrize("use_oauth", [False, True])
def test_system_prompt_follows_the_auth_flag(fleet, use_oauth):
    """The one that matters: on the OAuth path the first system block must be
    the Claude Code identity (else the API answers a spurious 429); on the
    API-key path the prompt is passed through bare."""
    cfg = _cfg(api_key=None if use_oauth else "sk-test",
               oauth="oauth-test" if use_oauth else None, use_oauth=use_oauth)
    with fleet.db.get_session() as s:
        p = projection.project(s, _bold(s), "NVDA", config=cfg)
    system = fleet.claude.calls[-1]["system"]
    if use_oauth:
        assert system[0] == {"type": "text", "text": CLAUDE_CODE_IDENTITY}
        assert system[1] == {"type": "text", "text": projection.PROJECTION_SYSTEM}
        assert p["auth"] == "oauth"
    else:
        assert system == projection.PROJECTION_SYSTEM
        assert p["auth"] == "api_key"


def test_build_client_picks_the_credential_the_flag_selects(monkeypatch):
    """The flag the feature hangs on: OAuth token → auth_token=, else api_key=."""
    import anthropic

    from stock_agent.ai import client as ai_client

    seen: list[dict] = []
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: seen.append(kw) or "client")
    assert ai_client.build_client(_cfg()) == "client" and seen[-1] == {"api_key": "sk-test"}
    oauth = _cfg(api_key="sk-test", oauth="oauth-test", use_oauth=True)
    ai_client.build_client(oauth)
    assert seen[-1] == {"auth_token": "oauth-test"}                 # the token wins when the flag is on
    assert ai_client.auth_mode(oauth) == "oauth" and ai_client.auth_mode(_cfg()) == "api_key"
    assert ai_client.auth_mode(_cfg(oauth="oauth-test", use_oauth=False)) == "api_key"   # flag off → ignored


@pytest.mark.parametrize("cfg", [
    _cfg(api_key=None),
    _cfg(api_key=None, oauth="oauth-test", use_oauth=False),   # token present, flag off
])
def test_project_without_a_credential_is_unavailable(fleet, cfg):
    with fleet.db.get_session() as s:
        with pytest.raises(AIUnavailableError, match="ANTHROPIC_API_KEY"):
            projection.project(s, _bold(s), "NVDA", config=cfg)
    assert fleet.claude.calls == []


def test_normalize_tidies_model_output():
    out = projection.normalize({
        "direction": "up", "confidence": 70, "expected_move_pct": "5",
        "range_low_pct": 9, "range_high_pct": -2, "summary": "  a   b ", "thesis": "x" * 3000,
        "drivers": ["d1", "", 3, "d4", "d5", "d6", "d7", "d8"], "risks": "not a list", "invalidation": None,
    })
    assert out["direction"] == "UP" and out["confidence"] == 0.7
    assert out["expected_move_pct"] == 5.0
    assert (out["range_low_pct"], out["range_high_pct"]) == (-2.0, 9.0)   # swapped ends re-ordered
    assert out["summary"] == "a b" and len(out["thesis"]) == 2000
    assert out["drivers"] == ["d1", "3", "d4", "d5", "d6", "d7"]
    assert out["risks"] == [] and out["invalidation"] == ""
    assert projection.normalize({"direction": "moon"})["direction"] == "SIDEWAYS"
    assert projection.normalize({"confidence": "nan"})["confidence"] == 0.5
    assert projection.normalize({"confidence": 150})["confidence"] == 1.0
    assert projection.normalize({"expected_move_pct": 4})["range_low_pct"] == 4.0   # band defaults to the point


def test_progress_is_a_check_in_not_a_grade():
    up = {"price_at": 100.0, "direction": "UP"}
    assert projection.progress(up, 103.0) == {"price_now": 103.0, "move_pct": pytest.approx(3.0), "on_track": True}
    assert projection.progress(up, 98.0)["on_track"] is False
    assert projection.progress({"price_at": 100.0, "direction": "DOWN"}, 98.0)["on_track"] is True
    flat = {"price_at": 100.0, "direction": "SIDEWAYS", "range_low_pct": -2.0, "range_high_pct": 2.0}
    assert projection.progress(flat, 101.0)["on_track"] is True
    assert projection.progress(flat, 104.0)["on_track"] is False
    assert projection.progress({"price_at": 100.0, "direction": "SIDEWAYS"}, 104.0)["on_track"] is None
    none = {"price_now": None, "move_pct": None, "on_track": None}
    assert projection.progress(up, None) == none
    assert projection.progress(up, float("nan")) == none                  # a NaN tick never becomes a number
    assert projection.progress({"price_at": 0, "direction": "UP"}, 5.0) == none


# --------------------------------------------------------------------------- #
# HTTP: same auth contract as /api/ai/run, open reads
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("who", [None, "ai", "garbage"])
def test_api_project_needs_the_funds_own_token(fleet, who):
    token = {"ai": fleet.tokens["ai"], "garbage": "sa_not-a-real-token", None: None}[who]
    r = fleet.client.post("/api/ai/project", json={"ticker": "NVDA", "fund": "Bold AI Fund"},
                          headers=_auth(token) if token else {})
    assert r.status_code == 401
    assert fleet.claude.calls == []


def test_api_project_makes_the_call_and_journals_it(fleet):
    r = fleet.client.post(
        "/api/ai/project",
        json={"ticker": "nvda", "fund": "Bold AI Trader", "horizon_sessions": 10},
        headers=_auth(fleet.tokens["bold"]),
    )
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["ticker"] == "NVDA" and p["account"] == "Bold AI Trader" and p["horizon_sessions"] == 10
    assert p["direction"] == "UP" and p["confidence"] == 0.7 and p["price_at"] == PRICE
    assert p["invalidation"] == "A close below 110 on volume."
    # The journal read is open (observability): round_context and /journals see it.
    feed = fleet.client.get("/api/journal?account=Bold AI Trader&limit=10").json()
    entry = next(e for e in feed if e["kind"] == "projection")
    assert entry["title"] == "Projection — NVDA: UP over 10 sessions (70%)"
    assert entry["payload"]["direction"] == "UP" and "next 10 sessions" in entry["body"]


def test_api_projections_lists_newest_first_and_checks_in(fleet, monkeypatch):
    from stock_agent.data.market import Quote

    h = _auth(fleet.tokens["bold"])
    assert fleet.client.post("/api/ai/project", json={"ticker": "NVDA", "fund": "Bold AI Fund"}, headers=h).status_code == 200
    assert fleet.client.post("/api/ai/project", json={"ticker": "AAPL", "fund": "Bold AI Fund"}, headers=h).status_code == 200
    # fund omitted → the default (original) AI fund, with its own token
    assert fleet.client.post("/api/ai/project", json={"ticker": "NVDA"}, headers=_auth(fleet.tokens["ai"])).status_code == 200

    # The price has moved since the calls were made.
    monkeypatch.setattr(web, "cached_quote", lambda t: Quote(
        ticker=t, name=t, price=PRICE * 1.05, currency="USD", previous_close=PRICE, as_of=None))
    everything = fleet.client.get("/api/ai/projections").json()
    assert [(p["account"], p["ticker"]) for p in everything] == [
        ("AI Trader", "NVDA"), ("Bold AI Trader", "AAPL"), ("Bold AI Trader", "NVDA")]
    for p in everything:
        assert p["price_now"] == pytest.approx(PRICE * 1.05)
        assert p["move_pct"] == pytest.approx(5.0) and p["on_track"] is True

    bold_nvda = fleet.client.get("/api/ai/projections?fund=Bold%20AI%20Fund&ticker=nvda").json()
    assert [(p["account"], p["ticker"]) for p in bold_nvda] == [("Bold AI Trader", "NVDA")]
    lean = fleet.client.get("/api/ai/projections?progress=0&limit=1").json()
    assert len(lean) == 1 and "move_pct" not in lean[0]
    assert fleet.client.get("/api/ai/projections?fund=nope").status_code == 404


def test_api_projections_survive_a_quote_outage(fleet, monkeypatch):
    from stock_agent.data.market import MarketDataError

    h = _auth(fleet.tokens["bold"])
    assert fleet.client.post("/api/ai/project", json={"ticker": "NVDA", "fund": "Bold AI Fund"}, headers=h).status_code == 200

    def down(t):
        raise MarketDataError("rate limited")

    monkeypatch.setattr(web, "cached_quote", down)
    items = fleet.client.get("/api/ai/projections?ticker=NVDA").json()
    assert len(items) == 1 and items[0]["price_now"] is None and items[0]["on_track"] is None


def test_api_project_without_credentials_is_400_with_the_message(fleet, monkeypatch):
    monkeypatch.setattr(projection, "load_config", lambda: _cfg(api_key=None))
    r = fleet.client.post("/api/ai/project", json={"ticker": "NVDA", "fund": "Bold AI Fund"},
                          headers=_auth(fleet.tokens["bold"]))
    assert r.status_code == 400 and "ANTHROPIC_API_KEY" in r.json()["detail"]


def test_api_project_market_data_error_is_400(fleet, monkeypatch):
    from stock_agent.data.market import MarketDataError

    def boom(t, lookback_days=120):
        raise MarketDataError(f"No market data found for '{t}'.")

    monkeypatch.setattr(projection, "build_snapshot", boom)
    r = fleet.client.post("/api/ai/project", json={"ticker": "ZZZZ", "fund": "Bold AI Fund"},
                          headers=_auth(fleet.tokens["bold"]))
    assert r.status_code == 400 and "ZZZZ" in r.json()["detail"]


def test_api_project_rejects_bad_requests_before_calling_the_model(fleet):
    h = _auth(fleet.tokens["bold"])
    post = lambda body: fleet.client.post("/api/ai/project", json=body, headers=h).status_code  # noqa: E731
    assert post({"ticker": "NVDA", "fund": "Bold AI Fund", "horizon": 5}) == 422        # misspelt field
    assert post({"ticker": "NVDA", "fund": "Bold AI Fund", "horizon_sessions": 0}) == 422
    assert post({"ticker": "   ", "fund": "Bold AI Fund"}) == 422                        # blank, not a 502
    assert post({"ticker": "NVDA", "fund": "nope"}) == 404
    assert post({"ticker": "NVDA", "fund": "default"}) == 400                           # a human account
    assert fleet.claude.calls == []


def test_project_handler_runs_off_the_event_loop():
    """A Claude call takes seconds; a coroutine handler would stall the 3s polls and the WS."""
    import inspect
    assert not inspect.iscoroutinefunction(web.ai_project)
    assert not inspect.iscoroutinefunction(web.ai_projections)


# --------------------------------------------------------------------------- #
# Pages and CLI
# --------------------------------------------------------------------------- #
def test_pages_know_the_projection_kind_and_routes():
    static = Path(web.STATIC_DIR)
    journals = (static / "journals.html").read_text()
    assert 'projection: "Projection"' in journals
    assert re.search(r'KIND_GROUP = \{ note: \[[^\]]*"projection"', journals), "projection must sit in a filter tab"
    index = (static / "index.html").read_text()
    assert '"/api/ai/project"' in index and "/api/ai/projections?" in index
    assert 'id="projectBtn"' in index
    assert 'projection: "Projection"' in index                 # the dashboard journal has its own KIND maps


def test_cli_ai_project_prints_the_call_and_lists_it(fleet):
    from stock_agent.cli import app as cli

    r = CliRunner().invoke(cli, ["ai-project", "nvda", "--fund", "Bold AI Fund", "--horizon", "5"])
    assert r.exit_code == 0, r.output
    assert "NVDA" in r.output and "UP" in r.output and "Why:" in r.output
    assert "Data-center demand" in r.output and "Wrong if:" in r.output
    assert fleet.claude.calls[-1]["messages"][0]["content"].count("next 5 trading sessions") == 1

    r2 = CliRunner().invoke(cli, ["projections", "--ticker", "NVDA"])
    assert r2.exit_code == 0, r2.output
    assert "Projections" in r2.output and "NVDA" in r2.output and "Bold" in r2.output
    assert CliRunner().invoke(cli, ["projections", "--ticker", "AAPL"]).output.strip() == "No projections yet."


def test_cli_escapes_model_text_for_rich(fleet):
    """A stray "[/bold]" in a thesis must print literally, not raise MarkupError."""
    from stock_agent.cli import app as cli

    fleet.claude.text = json.dumps({**MODEL_OUTPUT, "thesis": "Breaks [/bold] below 110; [red]tape risk[/red]."})
    r = CliRunner().invoke(cli, ["ai-project", "NVDA", "--fund", "Bold AI Fund"])
    assert r.exit_code == 0, r.output
    assert "Breaks [/bold] below 110; [red]tape risk[/red]." in r.output


def test_cli_ai_project_exits_1_without_a_credential(fleet, monkeypatch):
    from stock_agent.cli import app as cli

    monkeypatch.setattr(projection, "load_config", lambda: _cfg(api_key=None))
    r = CliRunner().invoke(cli, ["ai-project", "NVDA", "--fund", "Bold AI Fund"])
    assert r.exit_code == 1 and "ANTHROPIC_API_KEY" in r.output
    assert fleet.claude.calls == []

"""Which fund the built-in auto-trade loop trades (STOCK_AGENT_AI_FUND).

The loop used to be hard-wired to the default AI fund (the oldest AI account).
With several AI funds in one DB, the in-app loop is pointed at one of them by
config. The rule under test is fail-closed: a selector that does not resolve
disarms the loop instead of quietly trading the default fund's book.

No network and no real rounds: ai.trader.run_ai_trader is monkeypatched and the
DB is a scratch file, so nothing here can touch the live ledger.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stock_agent.config import Config
from stock_agent.web import app as web


def _cfg(**kw) -> Config:
    """A config with auto-trading otherwise armed (interval set, key present)."""
    base = dict(
        anthropic_api_key="sk-test", anthropic_oauth_token=None, use_oauth_token=False,
        model="claude-test", db_path=Path("unused.db"), ai_interval_min=(15, 15),
        ai_market_hours_only=True, show_ai_panel=False, timezone=None, ai_fund=None,
    )
    return Config(**(base | kw))


@pytest.fixture(autouse=True)
def _restore_ai_status():
    """_ai_status is module state the arming code writes; don't leak it."""
    before = dict(web._ai_status)
    yield
    web._ai_status.clear()
    web._ai_status.update(before)


@pytest.fixture()
def fleet(tmp_path, monkeypatch):
    """The default AI fund, the Agentic fund, and a human account, like the live DB."""
    from stock_agent.db import session as db_session
    from stock_agent.db.models import AccountKind
    from stock_agent.portfolio import service

    monkeypatch.setenv("STOCK_AGENT_DB", str(tmp_path / "funds.db"))
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_SessionLocal", None)

    db_session.init_engine()
    with db_session.get_session() as s:
        service.ensure_base_accounts(s)                      # AI Trader + AI Fund
        agentic = service.create_account(s, "Agentic AI Native Trader", AccountKind.AI)
        service.create_portfolio(s, "Agentic AI Native Fund", 100_000.0, account=agentic)
        human = service.create_account(s, "Ian")
        service.create_portfolio(s, "growth", 10_000.0, account=human)


@pytest.fixture()
def rounds(monkeypatch):
    """Capture the portfolio each round would trade, running no round at all."""
    from stock_agent.ai import trader

    seen: list[str] = []

    def fake_round(session, portfolio, **kw):
        seen.append(portfolio.name)
        return {"summary": "stubbed", "decisions": []}

    monkeypatch.setattr(trader, "run_ai_trader", fake_round)
    return seen


# --------------------------------------------------------------------------- #
# Unset: the default AI fund, exactly as before
# --------------------------------------------------------------------------- #
def test_unset_fund_keeps_trading_the_default_ai_fund(fleet):
    assert web._arm_autotrade(_cfg()) == (15, 15, None)      # None = default fund
    assert web._ai_status["auto"] is True
    assert web._ai_status["reason"] is None
    # Still reported, so /api/ai/status names the fund either way.
    assert web._ai_status["fund"] == "AI Trader"
    assert web._ai_status["fund_portfolio"] == "AI Fund"
    assert web._ai_status["fund_key"] == "ai"


def test_unset_fund_runs_the_round_on_the_default_fund(fleet, rounds):
    assert web._run_ai_round()[0] == "ai"
    assert rounds == ["AI Fund"]


# --------------------------------------------------------------------------- #
# Configured: the named fund, and only it
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "selector",
    ["agentic", "Agentic AI Native Trader", "Agentic AI Native Fund", "  agentic  "],
)
def test_configured_fund_is_what_the_loop_arms_on(fleet, selector):
    """The scorecard key, the account name and the portfolio name all resolve —
    the key only because _autotrade_fund translates it (resolve_ai_account
    itself knows names only)."""
    armed = web._arm_autotrade(_cfg(ai_fund=selector))

    assert armed == (15, 15, "Agentic AI Native Trader")
    assert web._ai_status["auto"] is True and web._ai_status["reason"] is None
    assert web._ai_status["fund"] == "Agentic AI Native Trader"
    assert web._ai_status["fund_portfolio"] == "Agentic AI Native Fund"
    assert web._ai_status["fund_key"] == "agentic"


def test_the_round_trades_the_configured_fund(fleet, rounds):
    _, _, fund = web._arm_autotrade(_cfg(ai_fund="agentic"))

    assert web._run_ai_round(fund)[0] == "agentic"   # notify key follows the fund
    assert rounds == ["Agentic AI Native Fund"]      # not the default "AI Fund"


def test_status_endpoint_exposes_the_selected_fund(fleet):
    web._arm_autotrade(_cfg(ai_fund="agentic"))
    body = TestClient(web.app).get("/api/ai/status").json()

    assert body["fund"] == "Agentic AI Native Trader"
    assert body["fund_portfolio"] == "Agentic AI Native Fund"
    assert body["fund_key"] == "agentic"
    assert body["auto"] is True


# --------------------------------------------------------------------------- #
# Unresolvable: off, never the default fund
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("selector", ["Nope AI Fund", "Ian", "growth"])
def test_unresolvable_fund_disarms_the_loop_instead_of_falling_back(
    fleet, rounds, selector
):
    """Unknown name, and a real account that is not an AI account: both must
    leave auto-trading off rather than trade the default AI fund."""
    assert web._arm_autotrade(_cfg(ai_fund=selector)) is None

    assert web._ai_status["auto"] is False
    assert "STOCK_AGENT_AI_FUND" in web._ai_status["reason"]
    assert selector in web._ai_status["reason"]
    assert web._ai_status["last_error"] == web._ai_status["reason"]
    assert web._ai_status["fund"] is None            # nothing claimed as selected
    assert rounds == []                              # and nothing traded


@pytest.mark.parametrize("selector", ["Nope AI Fund", "Ian"])
def test_a_bad_selector_reaching_a_round_raises_rather_than_trading(
    fleet, rounds, selector
):
    """Belt and braces for the loop's own call path: _run_ai_round must not
    degrade an unresolvable fund into the default one."""
    with pytest.raises(Exception):
        web._run_ai_round(selector)
    assert rounds == []


def test_an_ai_fund_with_no_portfolio_does_not_arm(fleet, monkeypatch):
    from stock_agent.db import session as db_session
    from stock_agent.db.models import AccountKind
    from stock_agent.portfolio import service

    with db_session.get_session() as s:
        service.create_account(s, "Empty AI Trader", AccountKind.AI)

    assert web._arm_autotrade(_cfg(ai_fund="Empty AI Trader")) is None
    assert web._ai_status["auto"] is False
    assert "no portfolio" in web._ai_status["reason"]


# --------------------------------------------------------------------------- #
# The other off-switches still win, and still name the fund
# --------------------------------------------------------------------------- #
def test_interval_and_key_checks_survive_the_fund_option(fleet):
    assert web._arm_autotrade(_cfg(ai_fund="agentic", ai_interval_min=None)) is None
    assert web._ai_status["reason"] == "STOCK_AGENT_AI_INTERVAL not set"
    assert web._ai_status["fund_portfolio"] == "Agentic AI Native Fund"

    assert web._arm_autotrade(_cfg(ai_fund="agentic", anthropic_api_key=None)) is None
    assert web._ai_status["reason"] == "ANTHROPIC_API_KEY not set"

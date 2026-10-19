"""/api/ai/scorecard — the Decision Scorecard served to /dashboard and the Five-Fund Board.

The ledger itself (ops/decision_ledger.py) is covered by ops/regression_test.py.
Here the subprocess runner is monkeypatched, so nothing needs the server, the
DB or the network; what is pinned is the route contract: selector resolution,
the payload shape, the 30-minute cache and ``?refresh=1``, 404 and 503.
"""

from __future__ import annotations

import inspect

import pytest
from fastapi.testclient import TestClient

from stock_agent.web import app as web

FAKE = {
    "fund": "bold", "portfolio": "Bold AI Fund", "asof": "2026-10-16", "since": "2026-08-31",
    "generated_at": "2026-10-19T00:30:00-04:00",
    "text": [
        "DECISION SCORECARD - Bold AI Fund (trades since 2026-08-31; forward returns vs SPY, close-to-close; as of 2026-10-16)",
        "  horizon              +5 sessions          +10 sessions         +20 sessions         now",
        "  NEW NAMES n=14     9/14 beat, +1.9 pts  8/14 beat, +2.8 pts  8/13 beat, +6.3 pts  6/14 beat, -1.6 pts",
    ],
    "summary": {"new": {"n": 14, "5": {"n": 14, "beat": 9, "avg_excess": 1.95, "avg_ret": 1.63}}},
    "trades": [{"ticker": "OKTA"}],  # raw build() fields must not leak into the API payload
}


@pytest.fixture()
def client(monkeypatch):
    calls: list[str] = []

    def fake_run(key: str) -> dict:
        calls.append(key)
        return dict(FAKE, fund=key)

    monkeypatch.setattr(web, "_run_ledger", fake_run)
    monkeypatch.setattr(web, "_scorecard_cache", {})
    c = TestClient(web.app)
    c.calls = calls  # type: ignore[attr-defined]
    return c


def test_scorecard_returns_the_block_and_summary(client):
    r = client.get("/api/ai/scorecard?fund=bold")
    assert r.status_code == 200
    b = r.json()
    assert set(b) == {"fund", "portfolio", "asof", "since", "generated_at", "text", "summary"}
    assert b["fund"] == "bold" and b["portfolio"] == "Bold AI Fund"
    assert b["asof"] == "2026-10-16" and b["since"] == "2026-08-31"
    assert b["text"] == FAKE["text"]            # byte-for-byte what the retro reads
    assert b["summary"]["new"]["5"]["beat"] == 9
    assert client.calls == ["bold"]


def test_scorecard_accepts_portfolio_and_account_names(client):
    assert client.get("/api/ai/scorecard?fund=Bold%20AI%20Fund").json()["fund"] == "bold"
    assert client.get("/api/ai/scorecard?fund=Bold%20AI%20Trader").json()["fund"] == "bold"
    assert client.get("/api/ai/scorecard?fund=AI%20Fund").json()["fund"] == "ai"
    assert client.calls == ["bold", "ai"]      # the second Bold spelling hit the cache


def test_scorecard_is_cached_until_refresh(client):
    client.get("/api/ai/scorecard?fund=rocket")
    client.get("/api/ai/scorecard?fund=rocket")
    assert client.calls == ["rocket"]
    r = client.get("/api/ai/scorecard?fund=rocket&refresh=1")
    assert r.status_code == 200
    assert client.calls == ["rocket", "rocket"]


def test_scorecard_unknown_fund_is_404(client):
    r = client.get("/api/ai/scorecard?fund=nope")
    assert r.status_code == 404
    assert "nope" in r.json()["detail"]
    assert client.calls == []                     # the ledger is never run for an unknown fund


def test_scorecard_ledger_failure_is_503_with_the_error(client, monkeypatch):
    def boom(key: str) -> dict:
        raise RuntimeError("decision_ledger exited 1: KeyError: SPY")

    monkeypatch.setattr(web, "_run_ledger", boom)
    r = client.get("/api/ai/scorecard?fund=cruise")
    assert r.status_code == 503
    assert "KeyError: SPY" in r.json()["detail"]


def test_scorecard_handler_runs_off_the_event_loop():
    """The ledger subprocess calls this server back over HTTP; a coroutine handler would deadlock."""
    assert not inspect.iscoroutinefunction(web.ai_scorecard)

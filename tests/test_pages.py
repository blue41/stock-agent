"""Regression tests for the web pages and what their consumers rely on.

The HTML pages, the ops/ scripts, the LINE bot and the iOS app all reach the
same FastAPI app. These tests pin the seams between them: every page is served,
every nav link and in-page anchor resolves, every API path a page calls exists,
and the /api/context fields the positions page reads are in the payload.
No network: quotes are monkeypatched, the DB is a scratch file.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stock_agent.web import app as web

STATIC = Path(web.STATIC_DIR)
PAGES = {  # route → file it must serve
    "/": "stats.html",
    "/dashboard": "index.html",
    "/journals": "journals.html",
    "/positions": "positions.html",
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from stock_agent.data.market import Quote
    from stock_agent.db import session as db_session
    from stock_agent.db.models import TradeSide
    from stock_agent.portfolio import service

    monkeypatch.setenv("STOCK_AGENT_DB", str(tmp_path / "pages.db"))
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_SessionLocal", None)
    monkeypatch.setattr(
        web,
        "cached_quote",
        lambda t: Quote(ticker=t, name=t, price=120.0, currency="USD",
                        previous_close=100.0, as_of=None),
    )
    db_session.init_engine()
    with db_session.get_session() as s:
        service.ensure_base_accounts(s)
        p = service.create_portfolio(s, "pages", 1000.0, account=service.get_default_account(s))
        service.execute_trade(s, p, "AAPL", TradeSide.BUY, 2, price=100.0)
    return TestClient(web.app)


def _html(name: str) -> str:
    return (STATIC / name).read_text()


# --------------------------------------------------------------------------- #
# Pages are served, uncached, from the file they claim
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("route,file", PAGES.items())
def test_page_served_with_no_cache(client, route, file):
    r = client.get(route)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["cache-control"] == "no-cache"
    assert r.text == _html(file)


def test_legacy_stats_url_still_redirects_home(client):
    r = client.get("/stats", follow_redirects=False)
    assert r.status_code == 308
    assert r.headers["location"] == "/"


def test_every_static_page_has_a_route():
    """A new .html dropped in static/ without a route is unreachable."""
    assert {p.name for p in STATIC.glob("*.html")} == set(PAGES.values())


# --------------------------------------------------------------------------- #
# Navigation: every link lands somewhere real
# --------------------------------------------------------------------------- #
def _hrefs(html: str) -> list[str]:
    return re.findall(r'<a\b[^>]*\bhref="([^"]+)"', html)


@pytest.mark.parametrize("file", PAGES.values())
def test_nav_links_resolve(client, file):
    route_of = {f: r for r, f in PAGES.items()}
    for href in _hrefs(_html(file)):
        if href.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, frag = href.partition("#")
        target = path or route_of[file]           # "#x" is same-page
        r = client.get(target, follow_redirects=True)
        assert r.status_code == 200, f"{file}: {href} → {r.status_code}"
        if frag:
            assert f'id="{frag}"' in r.text, f"{file}: {href} anchor missing on {target}"


@pytest.mark.parametrize("file", PAGES.values())
def test_header_nav_reaches_positions_and_holdings(file):
    """The header is how people move between pages; keep it consistent."""
    nav = re.search(r"<nav>(.*?)</nav>", _html(file), re.S).group(1)
    links = dict((t.strip(), h) for h, t in re.findall(r'href="([^"]+)"[^>]*>([^<]+)</a>', nav))
    assert links["Positions"] == "/positions"
    assert links["Holdings"].endswith("#positions")
    assert links["Agent journals"] == "/journals"
    assert "Stats" in links


# --------------------------------------------------------------------------- #
# Every API path a page calls exists on the app
# --------------------------------------------------------------------------- #
def _api_paths(html: str) -> set[str]:
    out = set()
    for lit in re.findall(r"""["'`](/api/[^"'`]*)""", html):
        lit = re.sub(r"\$\{[^}]*\}", "X", lit).split("?")[0]
        if lit.endswith("/"):                     # "/api/x/" + encodeURIComponent(...)
            lit += "X"
        out.add(lit)
    return out


@pytest.mark.parametrize("file", PAGES.values())
def test_page_api_calls_hit_real_routes(file):
    regexes = [r.path_regex for r in web.app.routes if getattr(r, "path", "").startswith("/api/")]
    paths = _api_paths(_html(file))
    assert paths, f"{file} calls no API?"
    missing = sorted(p for p in paths if not any(rx.match(p) for rx in regexes))
    assert not missing, f"{file} calls routes that don't exist: {missing}"


# --------------------------------------------------------------------------- #
# Positions page ↔ /api/context contract
# --------------------------------------------------------------------------- #
# Fields positions.html reads. If /api/context drops or renames one, the page
# silently shows "—"; if the page stops using one, trim it here.
CONTEXT_TOP = ["generated_at", "market", "fleet", "accounts"]
FLEET = ["total_value", "initial_cash", "total_pl", "total_pl_pct"]
ACCOUNT = ["name", "kind", "portfolios"]
PORTFOLIO = ["name", "cash", "holdings_value", "total_value", "total_pl", "total_pl_pct", "positions"]
POSITION = ["ticker", "quantity", "avg_cost", "price", "previous_close",
            "market_value", "unrealized_pl", "unrealized_pl_pct"]


def test_positions_page_reads_only_fields_context_provides(client):
    body = client.get("/api/context?trades=0").json()
    assert set(CONTEXT_TOP) <= body.keys()
    assert "open" in body["market"]
    assert set(FLEET) <= body["fleet"].keys()
    acct = next(a for a in body["accounts"] if any(p["positions"] for p in a["portfolios"]))
    assert set(ACCOUNT) <= acct.keys()
    folio = next(p for p in acct["portfolios"] if p["positions"])
    assert set(PORTFOLIO) <= folio.keys()
    assert set(POSITION) <= folio["positions"][0].keys()


def test_positions_field_list_matches_the_page():
    """Keep the contract above honest: every listed field is used by the page."""
    html = _html("positions.html")
    for f in FLEET + PORTFOLIO + POSITION + ["generated_at", "open", "kind", "portfolios"]:
        assert re.search(rf"\.{f}\b", html), f"positions.html no longer reads .{f}"
    assert "/api/context?trades=0" in html


def test_context_trades_zero_keeps_shape_for_other_consumers(client):
    """The page asks for trades=0; the LINE bot asks for more. Both get the same shape."""
    lean = client.get("/api/context?trades=0").json()
    full = client.get("/api/context?trades=5").json()
    lf = next(p for a in lean["accounts"] for p in a["portfolios"] if p["name"] == "pages")
    ff = next(p for a in full["accounts"] for p in a["portfolios"] if p["name"] == "pages")
    assert lf["recent_trades"] == [] and len(ff["recent_trades"]) == 1
    assert lf.keys() == ff.keys()
    assert lf["positions"] == ff["positions"]
    assert lean["fleet"] == full["fleet"]


def test_positions_page_never_uses_innerhtml():
    """Account names and tickers are user/model controlled → textContent only."""
    assert "innerHTML" not in _html("positions.html")

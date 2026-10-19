#!/usr/bin/env python3
"""Read-only anomaly-monitor snapshot writer for stock-agent.

Polls the local trade ledger (SQLite, read-only), probes the dashboard at
http://localhost:8642, fetches live quotes via Yahoo (stdlib only), and
writes a JSON snapshot every 60 seconds to ops/.monitor_snapshot.json,
where Muse's anomaly watch reads it.

Writes NOTHING to the trading DB. Safe to run alongside the dashboard.

Run:  cd ~/dev/stock-agent && nohup python3 ops/monitor_snapshot.py > ops/.monitor_snapshot.log 2>&1 &
"""

from __future__ import annotations

import json
import sqlite3
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DB_PATH = BASE / "stock_agent.db"
OUT_PATH = BASE / "ops" / ".monitor_snapshot.json"
INTERVAL_SEC = 60
DASHBOARD_URL = "http://localhost:8642/"
QUOTE_TTL = 120  # seconds; quotes don't need to be fresher than this


def probe_dashboard() -> dict:
    """Is the stats web app answering on :8642?"""
    try:
        req = urllib.request.Request(DASHBOARD_URL, headers={"User-Agent": "monitor/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return {"up": True, "status": r.status}
    except Exception as e:  # noqa: BLE001 - we want the reason string
        return {"up": False, "status": None, "error": str(e)[:200]}


_quote_cache: dict[str, tuple[float, dict]] = {}


def fetch_quotes(tickers: list[str]) -> dict[str, dict]:
    """last + previous close per ticker via Yahoo v8 chart (no auth needed)."""
    out: dict[str, dict] = {}
    now = time.monotonic()
    for t in tickers:
        hit = _quote_cache.get(t)
        if hit and now - hit[0] < QUOTE_TTL:
            out[t] = hit[1]
            continue
        info: dict = {"last": None, "prev_close": None}
        try:
            # range=1d, not 2d: chartPreviousClose is the close BEFORE the
            # range's first bar, so range=2d hands back two sessions back
            # (Mon 2026-10-19: CBRS 142.17, the Thursday close, instead of
            # Friday's 127.21) and every day move came out as a two-day move.
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{t}?interval=1d&range=1d"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.load(r)
            meta = data["chart"]["result"][0]["meta"]
            info["last"] = meta.get("regularMarketPrice")
            info["prev_close"] = meta.get("chartPreviousClose") or meta.get("previousClose")
        except Exception as e:  # noqa: BLE001
            info["error"] = str(e)[:120]
        _quote_cache[t] = (now, info)
        out[t] = info
        time.sleep(0.15)  # be polite to Yahoo
    return out


def load_ledger(conn: sqlite3.Connection):
    """Derive positions + cash from the immutable trade ledger (average cost)."""
    conn.row_factory = sqlite3.Row
    portfolios = {
        r["id"]: {"name": r["name"], "initial_cash": r["initial_cash"] or 0.0}
        for r in conn.execute("SELECT id, name, initial_cash FROM portfolios")
    }
    cash = {pid: p["initial_cash"] for pid, p in portfolios.items()}
    pos: dict[tuple[int, str], dict] = {}
    for r in conn.execute(
        "SELECT portfolio_id, ticker, side, quantity, price, fees FROM trades ORDER BY executed_at, id"
    ):
        pid, ticker = r["portfolio_id"], r["ticker"]
        qty, price, fees = float(r["quantity"]), float(r["price"]), float(r["fees"] or 0)
        key = (pid, ticker)
        p = pos.setdefault(key, {"qty": 0.0, "cost": 0.0})
        gross = qty * price
        side = str(r["side"]).upper()
        if "BUY" in side:
            p["qty"] += qty
            p["cost"] += gross + fees
            cash[pid] = cash.get(pid, 0.0) - gross - fees
        else:  # SELL
            if p["qty"] > 0:
                avg = p["cost"] / p["qty"]
                p["cost"] -= avg * min(qty, p["qty"])
                p["cost"] = max(p["cost"], 0.0)
            p["qty"] -= qty
            cash[pid] = cash.get(pid, 0.0) + gross - fees
    # drop dust positions
    pos = {k: v for k, v in pos.items() if abs(v["qty"]) > 1e-9}
    failed_orders = [
        {
            "portfolio_id": r["portfolio_id"],
            "ticker": r["ticker"],
            "side": r["side"],
            "quantity": r["quantity"],
            "error": r["error"],
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            "SELECT portfolio_id, ticker, side, quantity, error, created_at"
            " FROM pending_orders WHERE status='FAILED' ORDER BY created_at DESC LIMIT 20"
        )
    ]
    return portfolios, pos, cash, failed_orders


def build_snapshot() -> dict:
    snap: dict = {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "dashboard": probe_dashboard(),
        "db_mtime": DB_PATH.stat().st_mtime if DB_PATH.exists() else None,
        "portfolios": [],
        "failed_orders": [],
        "quote_errors": [],
        "script": "monitor_snapshot.py v1",
    }
    if not DB_PATH.exists():
        snap["error"] = f"DB not found at {DB_PATH}"
        return snap
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    try:
        portfolios, pos, cash, failed_orders = load_ledger(conn)
    finally:
        conn.close()
    snap["failed_orders"] = failed_orders

    tickers = sorted({t for (_, t) in pos})
    quotes = fetch_quotes(tickers)

    by_portfolio: dict[int, list[dict]] = {}
    for (pid, ticker), p in pos.items():
        q = quotes.get(ticker, {})
        last, prev = q.get("last"), q.get("prev_close")
        if q.get("error"):
            snap["quote_errors"].append(ticker)
        avg_cost = p["cost"] / p["qty"] if p["qty"] else 0.0
        mkt_value = (last or 0) * p["qty"]
        unreal = (last - avg_cost) * p["qty"] if last else 0.0
        day_pl = (last - prev) * p["qty"] if last and prev else 0.0
        by_portfolio.setdefault(pid, []).append(
            {
                "ticker": ticker,
                "qty": round(p["qty"], 4),
                "avg_cost": round(avg_cost, 2),
                "last": round(last, 2) if last else None,
                "prev_close": round(prev, 2) if prev else None,
                "mkt_value": round(mkt_value, 2),
                "unrealized_pl": round(unreal, 2),
                "unrealized_pl_pct": round(100 * unreal / (avg_cost * p["qty"]), 2)
                if avg_cost and p["qty"]
                else 0.0,
                "day_pl": round(day_pl, 2),
            }
        )

    for pid, meta in portfolios.items():
        positions = sorted(by_portfolio.get(pid, []), key=lambda x: -abs(x["mkt_value"]))
        positions_value = sum(x["mkt_value"] for x in positions)
        day_pl = sum(x["day_pl"] for x in positions)
        cash_val = cash.get(pid, 0.0)
        snap["portfolios"].append(
            {
                "id": pid,
                "name": meta["name"],
                "cash": round(cash_val, 2),
                "positions_value": round(positions_value, 2),
                "equity": round(cash_val + positions_value, 2),
                "day_pl": round(day_pl, 2),
                "positions": positions,
            }
        )
    snap["portfolios"].sort(key=lambda x: x["name"])
    return snap


def atomic_write(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(path)


def main() -> None:
    print(f"monitor_snapshot: writing {OUT_PATH} every {INTERVAL_SEC}s", flush=True)
    while True:
        try:
            atomic_write(OUT_PATH, build_snapshot())
        except Exception:  # noqa: BLE001 - keep looping; log the traceback
            traceback.print_exc()
        time.sleep(INTERVAL_SEC)


if __name__ == "__main__":
    main()

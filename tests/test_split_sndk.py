"""ops/split_sndk_20261120.py restates pre-split SNDK trades in portfolios 5 and 6.

Everything runs against a temp copy of the ledger with a temp scratch dir, so the
live stock_agent.db, its .scratch backups and the real .done marker are never
touched. Exact numbers come from a synthetic ledger (the four known rows plus
decoys); the live-copy test only checks invariants, since Bold may add a fill and
a fresh copy taken after the real apply is already split.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
OPS = REPO / "ops"
LIVE_DB = REPO / "stock_agent.db"

# The three tables as the live ledger declares them (sqlite3 .schema, 2026-11-19),
# so the synthetic tests need no db file at all.
SCHEMA = {
    "portfolios": """CREATE TABLE portfolios (
        id INTEGER NOT NULL, name VARCHAR(120) NOT NULL, initial_cash FLOAT NOT NULL,
        created_at DATETIME NOT NULL, account_id INTEGER REFERENCES accounts(id),
        PRIMARY KEY (id))""",
    "trades": """CREATE TABLE trades (
        id INTEGER NOT NULL, portfolio_id INTEGER NOT NULL, ticker VARCHAR(20) NOT NULL,
        side VARCHAR(4) NOT NULL, quantity FLOAT NOT NULL, price FLOAT NOT NULL, fees FLOAT NOT NULL,
        executed_at DATETIME NOT NULL, note VARCHAR(500),
        PRIMARY KEY (id), FOREIGN KEY(portfolio_id) REFERENCES portfolios (id) ON DELETE CASCADE)""",
    "pending_orders": """CREATE TABLE pending_orders (
        id INTEGER NOT NULL, portfolio_id INTEGER NOT NULL, ticker VARCHAR(20) NOT NULL,
        side VARCHAR(4) NOT NULL, quantity FLOAT NOT NULL, note VARCHAR(500), status VARCHAR(9) NOT NULL,
        error VARCHAR(300), fill_price FLOAT, created_at DATETIME NOT NULL, resolved_at DATETIME,
        PRIMARY KEY (id), FOREIGN KEY(portfolio_id) REFERENCES portfolios (id) ON DELETE CASCADE)""",
}

spec = importlib.util.spec_from_file_location("split_sndk_under_test", OPS / "split_sndk_20261120.py")
split = importlib.util.module_from_spec(spec)
spec.loader.exec_module(split)

KNOWN = [  # id, portfolio, side, qty, price, executed_at - the ledger as of Nov 19
    (26, 5, "SNDK", "BUY", 4.0, 1528.89501953125, "2026-08-31 14:00:32.937904"),
    (27, 6, "SNDK", "BUY", 6.0, 1525.94995117188, "2026-08-31 14:06:01.983978"),
    (65, 6, "SNDK", "BUY", 1.0, 1474.41003417969, "2026-10-12 14:04:09.026149"),
    (108, 5, "SNDK", "SELL", 2.0, 875.169982910156, "2026-11-06 15:03:02.218071"),
]
DECOYS = [
    (200, 1, "SNDK", "BUY", 3.0, 1500.0, "2026-09-01 14:00:00.000000"),   # other portfolio
    (201, 5, "NVDA", "BUY", 10.0, 155.0, "2026-09-01 14:00:00.000000"),   # other ticker
    (202, 6, "SNDK", "BUY", 8.0, 97.0, "2026-11-20 15:00:00.000000"),     # post-split fill
]


@pytest.fixture()
def synthetic(tmp_path):
    db = tmp_path / "ledger.db"
    con = sqlite3.connect(db)
    for ddl in SCHEMA.values():
        con.execute(ddl)
    for pid, name in [(1, "growth"), (5, "Bold AI Fund"), (6, "Rocket AI Fund")]:
        con.execute("insert into portfolios (id, name, initial_cash, created_at) values (?,?,100000,'2026-08-01')",
                    (pid, name))
    for row in KNOWN + DECOYS:
        con.execute("insert into trades (id, portfolio_id, ticker, side, quantity, price, fees, executed_at) "
                    "values (?,?,?,?,?,?,0,?)", row)
    con.executemany(
        "insert into pending_orders (id, portfolio_id, ticker, side, quantity, status, fill_price, created_at) "
        "values (?,?,?,?,?,?,?,?)",
        [(1, 5, "SNDK", "SELL", 1.0, "QUEUED", None, "2026-11-20 01:10:00"),   # queued Nov 19 evening ET
         (2, 5, "SNDK", "SELL", 2.0, "FILLED", 875.17, "2026-11-06 01:00:00"),  # not pending
         (3, 6, "NVDA", "BUY", 5.0, "QUEUED", None, "2026-11-20 01:00:00"),     # other ticker
         (4, 1, "SNDK", "BUY", 1.0, "QUEUED", None, "2026-11-20 01:00:00")])    # other portfolio
    con.commit()
    con.close()
    return db


def _rows(db, sql):
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _trades(db):
    return {r[0]: r for r in _rows(db, "select id, portfolio_id, ticker, side, quantity, price, fees, executed_at from trades order by id")}


def _position(db, pid):
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in con.execute(
            "select side, quantity, price, fees from trades where ticker='SNDK' and portfolio_id=? "
            "and executed_at < ? order by id", (pid, split.CUTOFF))]
    finally:
        con.close()
    return split.position(rows)


def test_dry_run_reports_and_writes_nothing(synthetic, tmp_path, capsys):
    scratch = tmp_path / "scratch"
    before = _trades(synthetic)
    assert split.main(["--db", str(synthetic), "--scratch-dir", str(scratch)]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "2.0000 ->      16.0000" in out      # Bold net shares
    assert "7.0000 ->      56.0000" in out      # Rocket net shares
    assert "1 pending_orders rows to adjust" in out
    assert "id 202" in out and "NOT changed" in out
    assert _trades(synthetic) == before
    assert not scratch.exists()


def test_apply_restates_only_the_targeted_rows(synthetic, tmp_path):
    scratch = tmp_path / "scratch"
    before = _trades(synthetic)
    bold0, rocket0 = _position(synthetic, 5), _position(synthetic, 6)
    assert (bold0["shares"], rocket0["shares"]) == (2.0, 7.0)

    assert split.main(["--db", str(synthetic), "--scratch-dir", str(scratch), "--apply"]) == 0

    after = _trades(synthetic)
    for tid in (26, 27, 65, 108):
        b, a = before[tid], after[tid]
        assert a[4] == b[4] * 8 and a[5] == b[5] / 8
        assert a[4] * a[5] == b[4] * b[5]              # notional exact, x8 and /8 are exact in floats
        assert a[6] == b[6] and a[7] == b[7]           # fees and timestamp untouched
    for tid in (200, 201, 202):
        assert after[tid] == before[tid]

    bold, rocket = _position(synthetic, 5), _position(synthetic, 6)
    assert (bold["shares"], rocket["shares"]) == (16.0, 56.0)
    assert bold["cost"] == bold0["cost"] and rocket["cost"] == rocket0["cost"]
    assert bold["avg_cost"] == pytest.approx(191.11, abs=0.01)
    assert rocket["avg_cost"] == pytest.approx(189.82, abs=0.01)

    orders = {r[0]: r for r in _rows(synthetic, "select id, quantity, fill_price, status from pending_orders order by id")}
    assert orders[1][1:] == (8.0, None, "QUEUED")
    assert orders[2][1:] == (2.0, 875.17, "FILLED")
    assert orders[3][1] == 5.0 and orders[4][1] == 1.0

    marker = json.loads((scratch / split.MARKER_NAME).read_text())
    assert marker["trade_ids"] == [26, 27, 65, 108] and marker["pending_order_ids"] == [1]
    backups = list(scratch.glob("stock_agent.db.before-sndk-split-*"))
    assert len(backups) == 1
    assert _trades(backups[0]) == before                # the snapshot is the pre-split ledger


def test_second_apply_refuses(synthetic, tmp_path, capsys):
    scratch = tmp_path / "scratch"
    args = ["--db", str(synthetic), "--scratch-dir", str(scratch)]
    assert split.main(args + ["--apply"]) == 0
    once = _trades(synthetic)
    assert split.main(args + ["--apply"]) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert _trades(synthetic) == once
    assert len(list(scratch.glob("stock_agent.db.before-sndk-split-*"))) == 1


def test_refuses_rows_that_look_already_split(synthetic, tmp_path, capsys):
    scratch = tmp_path / "scratch"
    con = sqlite3.connect(synthetic)
    con.execute("update trades set quantity = quantity * 8, price = price / 8 where id = 26")
    con.commit()
    con.close()
    before = _trades(synthetic)
    assert split.main(["--db", str(synthetic), "--scratch-dir", str(scratch), "--apply"]) == 1
    assert "look already split" in capsys.readouterr().err
    assert _trades(synthetic) == before
    assert not (scratch / split.MARKER_NAME).exists()


@pytest.mark.skipif(not LIVE_DB.exists(), reason="live ledger not present")
def test_live_copy_invariants(tmp_path):
    """Against a temp copy of the real ledger: only SNDK in 5/6 before the cutoff
    moves, every other trade row is identical, and cost basis is unchanged."""
    # The server is live on this file (journal rows land during the day), so a
    # whole-file hash would flake; compare the rows the split targets instead.
    live_sndk = lambda: _rows(LIVE_DB, "select * from trades where ticker='SNDK' and portfolio_id in (5,6) order by id")
    live_before = live_sndk()
    real_marker = REPO / ".scratch" / split.MARKER_NAME
    marker_existed = real_marker.exists()

    db = tmp_path / "copy.db"
    src = sqlite3.connect("file:%s?mode=ro" % LIVE_DB, uri=True)
    dst = sqlite3.connect(db)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()

    before = _trades(db)
    pos0 = {pid: _position(db, pid) for pid in (5, 6)}
    targets = [tid for tid, r in before.items()
               if r[2] == "SNDK" and r[1] in (5, 6) and r[7] < "2026-11-20"]
    scratch = tmp_path / "scratch"
    rc = split.main(["--db", str(db), "--scratch-dir", str(scratch), "--apply"])
    after = _trades(db)
    if rc == 1:   # a live copy taken after the real apply is already split; nothing may change
        assert after == before
    else:
        assert rc == 0 and targets
        for tid, r in before.items():
            if tid in targets:
                assert after[tid][4] == r[4] * 8 and after[tid][5] == r[5] / 8
                assert after[tid][4] * after[tid][5] == r[4] * r[5]
            else:
                assert after[tid] == r
        for pid in (5, 6):
            pos = _position(db, pid)
            assert pos["shares"] == pos0[pid]["shares"] * 8
            assert pos["cost"] == pytest.approx(pos0[pid]["cost"], abs=1e-6)

    assert live_sndk() == live_before                   # the live ledger was only read
    assert real_marker.exists() == marker_existed

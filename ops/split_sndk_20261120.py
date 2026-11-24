#!/usr/bin/env python3
"""One-off ledger fix for the SNDK 8-for-1 split (split-adjusted trading 2026-11-20).

The platform has no split handling and positions are replayed from the trades
table, so without this the Bold and Rocket funds would show 1/8 of their SNDK
shares at a post-split quote. This restates every pre-split SNDK trade in the two
funds that hold it: quantity x8, price /8, fees unchanged, so quantity*price per
row (and therefore cash and cost basis) is exactly unchanged. A queued (not yet
filled) SNDK order in those portfolios gets quantity x8 and fill_price /8 too.

Scope, deliberately narrow:
  ticker = SNDK, portfolio_id IN (5 Bold AI Fund, 6 Rocket AI Fund),
  trades.executed_at < 2026-11-20 (naive UTC text in the ledger; nothing fills
  after 21:00 UTC, so a calendar-date compare is exact for trades),
  pending_orders.status = QUEUED (the ledger's name for a pending order), any date.
Nothing else is read for writing: no other tickers, portfolios or tables.

Default is a DRY RUN that opens the DB read-only and creates no files.
--apply (1) refuses if the marker file exists, (2) snapshots the DB with the
sqlite backup API into <scratch>/stock_agent.db.before-sndk-split-<timestamp>,
(3) selects and updates inside one BEGIN IMMEDIATE transaction, asserting every
row's quantity*price is unchanged before committing, (4) writes the marker
<scratch>/sndk-split-20261120.done with the changed ids and before-values.

Usage: split_sndk_20261120.py [--db PATH] [--scratch-dir DIR] [--apply]
Nothing is restarted; the server reads the ledger per request.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sqlite3
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(REPO, "stock_agent.db")
DEFAULT_SCRATCH = os.path.join(REPO, ".scratch")
MARKER_NAME = "sndk-split-20261120.done"

TICKER = "SNDK"
PORTFOLIOS = (5, 6)
PORTFOLIO_NAMES = {5: "Bold AI Fund", 6: "Rocket AI Fund"}
RATIO = 8
CUTOFF = "2026-11-20"          # executed_at is stored as 'YYYY-MM-DD HH:MM:SS.ffffff' UTC
QUEUED = "QUEUED"              # db.models.OrderStatus.QUEUED - what the task calls "pending"
# Every pre-split SNDK fill in the ledger is above 700. A targeted row priced
# below this looks already split; --apply refuses rather than splitting twice.
ALREADY_SPLIT_PRICE = 400.0

_PH = ",".join("?" * len(PORTFOLIOS))
TRADES_SQL = (
    "SELECT id, portfolio_id, side, quantity, price, fees, executed_at FROM trades "
    "WHERE ticker = ? AND portfolio_id IN (%s) AND executed_at < ? ORDER BY id" % _PH
)
LATER_TRADES_SQL = (
    "SELECT id, portfolio_id, side, quantity, price, fees, executed_at FROM trades "
    "WHERE ticker = ? AND portfolio_id IN (%s) AND executed_at >= ? ORDER BY id" % _PH
)
ORDERS_SQL = (
    "SELECT id, portfolio_id, side, quantity, fill_price, status, created_at FROM pending_orders "
    "WHERE ticker = ? AND portfolio_id IN (%s) AND status = ? ORDER BY id" % _PH
)


class Refused(Exception):
    """A precondition for --apply failed; nothing was written."""


# ----------------------------------------------------------------- selection

def select_rows(conn):
    """The rows the split touches, as plain dicts, plus the later rows it leaves alone."""
    conn.row_factory = sqlite3.Row
    trades = [dict(r) for r in conn.execute(TRADES_SQL, (TICKER, *PORTFOLIOS, CUTOFF))]
    later = [dict(r) for r in conn.execute(LATER_TRADES_SQL, (TICKER, *PORTFOLIOS, CUTOFF))]
    orders = [dict(r) for r in conn.execute(ORDERS_SQL, (TICKER, *PORTFOLIOS, QUEUED))]
    return trades, later, orders


def split_trade(t):
    """The restated row. x8 and /8 are exact in binary floating point."""
    return {**t, "quantity": t["quantity"] * RATIO, "price": t["price"] / RATIO}


def split_order(o):
    fp = o["fill_price"]
    return {**o, "quantity": o["quantity"] * RATIO,
            "fill_price": (fp / RATIO) if fp is not None else None}


def position(trades):
    """Net shares, cost basis and avg cost by average-cost replay, exactly as
    stock_agent.portfolio.service.positions() does it (a SELL releases basis
    proportionally)."""
    q = 0.0
    basis = 0.0
    for t in trades:
        if t["side"] == "BUY":
            q += t["quantity"]
            basis += t["quantity"] * t["price"] + t["fees"]
        else:
            avg = basis / q if q else 0.0
            sold = min(t["quantity"], q)
            q -= sold
            basis -= avg * sold
    avg = basis / q if q > 1e-9 else 0.0
    return {"shares": q, "cost": basis, "avg_cost": avg}


# ------------------------------------------------------------------- report

def _fmt_trade(t, label=""):
    return "    %-7s id %-4d %-4s qty %10.4f  price %12.6f  fees %6.2f  at %s  notional %.6f" % (
        label, t["id"], t["side"], t["quantity"], t["price"], t["fees"], t["executed_at"],
        t["quantity"] * t["price"])


def report(trades, later, orders, header):
    out = [header, "ticker %s, portfolios %s, trades executed before %s, orders status %s"
           % (TICKER, ", ".join("%d (%s)" % (p, PORTFOLIO_NAMES[p]) for p in PORTFOLIOS),
              CUTOFF, QUEUED), ""]
    if not trades:
        out.append("No matching trades.")
    for pid in PORTFOLIOS:
        mine = [t for t in trades if t["portfolio_id"] == pid]
        if not mine:
            continue
        before = position(mine)
        after = position([split_trade(t) for t in mine])
        out.append("portfolio %d (%s): %d trade(s)" % (pid, PORTFOLIO_NAMES[pid], len(mine)))
        out.append("  net shares  %12.4f -> %12.4f" % (before["shares"], after["shares"]))
        out.append("  total cost  %12.4f -> %12.4f  (%s)" % (
            before["cost"], after["cost"],
            "unchanged" if abs(before["cost"] - after["cost"]) < 1e-6 else "CHANGED"))
        out.append("  avg cost/sh %12.4f -> %12.4f" % (before["avg_cost"], after["avg_cost"]))
        for t in mine:
            out.append(_fmt_trade(t, "before"))
            out.append(_fmt_trade(split_trade(t), "after"))
        out.append("")
    if later:
        out.append("NOT changed (executed on/after %s, already post-split):" % CUTOFF)
        out.extend(_fmt_trade(t) for t in later)
        out.append("")
    if orders:
        out.append("%s pending_orders rows to adjust:" % len(orders))
        for o in orders:
            s = split_order(o)
            out.append("    id %-4d portfolio %d %-4s qty %.4f -> %.4f  fill_price %s -> %s  created %s"
                       % (o["id"], o["portfolio_id"], o["side"], o["quantity"], s["quantity"],
                          o["fill_price"], s["fill_price"], o["created_at"]))
    else:
        out.append("No QUEUED pending_orders rows for %s in portfolios %s." % (TICKER, PORTFOLIOS))
    return "\n".join(out)


# -------------------------------------------------------------------- apply

def apply(db_path, scratch_dir, trades, orders, now=None):
    """Back up, restate in one transaction, write the marker. Returns the marker path."""
    marker = os.path.join(scratch_dir, MARKER_NAME)
    if os.path.exists(marker):
        raise Refused("marker exists, split already applied: %s" % marker)
    if not trades and not orders:
        raise Refused("nothing to change")
    low = [t for t in trades if t["price"] < ALREADY_SPLIT_PRICE]
    if low:
        raise Refused("trade id(s) %s priced under %.0f look already split; refusing"
                      % ([t["id"] for t in low], ALREADY_SPLIT_PRICE))

    now = now or _dt.datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    os.makedirs(scratch_dir, exist_ok=True)
    backup = os.path.join(scratch_dir, "stock_agent.db.before-sndk-split-" + stamp)

    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        # Consistent snapshot even if the live server is mid-write.
        dst = sqlite3.connect(backup)
        with dst:
            conn.backup(dst)
        dst.close()

        conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-select inside the lock so the rows we checked are the rows we write.
            live_trades, _, live_orders = select_rows(conn)
            if [t["id"] for t in live_trades] != [t["id"] for t in trades] or \
               [o["id"] for o in live_orders] != [o["id"] for o in orders]:
                raise Refused("ledger changed since the dry run; re-run to review")
            for t in live_trades:
                s = split_trade(t)
                if abs(s["quantity"] * s["price"] - t["quantity"] * t["price"]) > 1e-9:
                    raise Refused("notional would change on trade %d" % t["id"])
                cur = conn.execute(
                    "UPDATE trades SET quantity = ?, price = ? WHERE id = ? AND ticker = ? "
                    "AND portfolio_id = ? AND quantity = ? AND price = ?",
                    (s["quantity"], s["price"], t["id"], TICKER, t["portfolio_id"],
                     t["quantity"], t["price"]))
                if cur.rowcount != 1:
                    raise Refused("trade %d did not update exactly once" % t["id"])
            for o in live_orders:
                s = split_order(o)
                cur = conn.execute(
                    "UPDATE pending_orders SET quantity = ?, fill_price = ? WHERE id = ? "
                    "AND ticker = ? AND portfolio_id = ? AND status = ?",
                    (s["quantity"], s["fill_price"], o["id"], TICKER, o["portfolio_id"], QUEUED))
                if cur.rowcount != 1:
                    raise Refused("order %d did not update exactly once" % o["id"])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    record = {
        "applied_at": now.isoformat(timespec="seconds"),
        "db": os.path.abspath(db_path),
        "backup": backup,
        "ratio": RATIO,
        "trade_ids": [t["id"] for t in trades],
        "pending_order_ids": [o["id"] for o in orders],
        "before": {"trades": trades, "pending_orders": orders},
    }
    with open(marker, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2, default=str)
        fh.write("\n")
    return marker


# --------------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--scratch-dir", default=DEFAULT_SCRATCH,
                    help="where the backup and the .done marker go (default: <repo>/.scratch)")
    ap.add_argument("--apply", action="store_true", help="write the change (default: dry run)")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("no such db: %s" % args.db, file=sys.stderr)
        return 2
    marker = os.path.join(args.scratch_dir, MARKER_NAME)

    ro = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(args.db), uri=True, timeout=30)
    try:
        trades, later, orders = select_rows(ro)
    finally:
        ro.close()

    mode = "APPLY" if args.apply else "DRY RUN (no changes written)"
    print(report(trades, later, orders, "SNDK %d-for-1 split - %s - db %s" % (RATIO, mode, args.db)))
    if os.path.exists(marker):
        print("\nmarker present: %s (already applied; --apply will refuse)" % marker)
    if not args.apply:
        return 0

    try:
        path = apply(args.db, args.scratch_dir, trades, orders)
    except Refused as e:
        print("\nREFUSED: %s" % e, file=sys.stderr)
        return 1
    print("\napplied %d trade(s), %d order(s); marker %s" % (len(trades), len(orders), path))
    return 0


if __name__ == "__main__":
    sys.exit(main())

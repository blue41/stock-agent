"""Portfolio operations: create, deposit, buy, sell, and derive positions.

Cash and positions are always computed from the trade ledger plus deposits, so
the stored state can't drift out of sync with the transaction history.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..data.market import get_quote, is_us_market_open
from ..db.models import (
    Account,
    AccountKind,
    JournalEntry,
    OrderStatus,
    PendingOrder,
    Portfolio,
    Trade,
    TradeSide,
)


class PortfolioError(RuntimeError):
    pass


DEFAULT_ACCOUNT = "default"
AI_ACCOUNT = "AI Trader"


# --------------------------------------------------------------------------- #
# Journal & activity log
# --------------------------------------------------------------------------- #
def add_journal_entry(
    session: Session,
    account: Account,
    body: str,
    *,
    kind: str = "note",
    title: str | None = None,
    payload: dict | None = None,
) -> JournalEntry:
    body = (body or "").strip()
    if not body:
        raise PortfolioError("Journal entry must not be empty.")
    entry = JournalEntry(
        account_id=account.id, kind=kind, title=title, body=body, payload=payload
    )
    session.add(entry)
    session.flush()
    return entry


def list_journal(
    session: Session, account: Account, limit: int = 50
) -> list[JournalEntry]:
    return list(
        session.scalars(
            select(JournalEntry)
            .where(JournalEntry.account_id == account.id)
            .order_by(JournalEntry.created_at.desc(), JournalEntry.id.desc())
            .limit(limit)
        )
    )


def timeline(session: Session, account: Account, limit: int = 50) -> list[dict]:
    """Unified per-account activity feed: journal entries + the trade ledger
    (merged at read time — trades are never duplicated into the journal)."""
    from ..ai.summarizer import public_summary

    items: list[dict] = [
        {
            "type": "journal",
            "kind": e.kind,
            "title": e.title,
            "body": e.body,
            "payload": e.payload,
            "summary": public_summary(e.summary),
            # _aware: SQLite returns naive datetimes; without an explicit UTC
            # offset, browsers parse the string as *local* time.
            "at": _aware(e.created_at).isoformat(),
        }
        for e in list_journal(session, account, limit)
    ]
    for p in list_portfolios(session, account=account):
        for t in p.trades:
            items.append(
                {
                    "type": "trade",
                    "kind": "trade",
                    "title": f"{t.side.value} {t.quantity:g} {t.ticker} @ {t.price:,.2f}",
                    "body": t.note or "",
                    "payload": {"portfolio": p.name},
                    "at": _aware(t.executed_at).isoformat(),
                }
            )
    items.sort(key=lambda x: x["at"], reverse=True)
    return items[:limit]


def fleet_timeline(
    session: Session, accounts: list[Account], limit_per_account: int = 100
) -> list[dict]:
    """Merged feed across several accounts (e.g. every AI agent), newest first.

    Each item carries its ``account`` so a combined view can attribute it. The
    cap is *per account* so one chatty agent cannot crowd the others out."""
    items: list[dict] = []
    for acct in accounts:
        for it in timeline(session, acct, limit=limit_per_account):
            items.append({**it, "account": acct.name, "account_kind": acct.kind.value})
    items.sort(key=lambda x: x["at"], reverse=True)
    return items


def _log(session: Session, account: Account, body: str, title: str | None = None) -> None:
    """Best-effort activity logging — never blocks the primary operation."""
    try:
        add_journal_entry(session, account, body, kind="activity", title=title)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Accounts
# --------------------------------------------------------------------------- #
def create_account(
    session: Session, name: str, kind: AccountKind = AccountKind.HUMAN
) -> Account:
    name = name.strip()
    if not name:
        raise PortfolioError("Account name must not be empty.")
    if session.scalar(select(Account).where(Account.name == name)):
        raise PortfolioError(f"An account named '{name}' already exists.")
    account = Account(name=name, kind=kind)
    session.add(account)
    session.flush()
    _log(session, account, f"Account '{name}' created ({kind.value}).", "Account created")
    return account


def get_account(session: Session, name: str) -> Account:
    account = session.scalar(select(Account).where(Account.name == name))
    if not account:
        raise PortfolioError(f"No account named '{name}'.")
    return account


def list_accounts(session: Session) -> list[Account]:
    return list(session.scalars(select(Account).order_by(Account.created_at)))


def rename_account(session: Session, account: Account, new_name: str) -> Account:
    """Rename an account (the 'default' account is renamable like any other)."""
    new_name = new_name.strip()
    if not new_name:
        raise PortfolioError("Account name must not be empty.")
    if new_name == account.name:
        return account
    if session.scalar(select(Account).where(Account.name == new_name)):
        raise PortfolioError(f"An account named '{new_name}' already exists.")
    old = account.name
    account.name = new_name
    session.flush()
    _log(session, account, f"Account renamed from '{old}' to '{new_name}'.", "Account renamed")
    return account


def set_default_account(session: Session, account: Account) -> Account:
    """Make ``account`` the one the dashboard/CLI open with (exclusive)."""
    for other in session.scalars(select(Account).where(Account.is_default.is_(True))):
        other.is_default = False
    account.is_default = True
    session.flush()
    _log(session, account, f"'{account.name}' set as the default account.", "Default account")
    return account


def get_default_account(session: Session) -> Account | None:
    """The flagged default account, else the oldest account, else None."""
    return session.scalar(
        select(Account).where(Account.is_default.is_(True))
    ) or session.scalar(select(Account).order_by(Account.created_at))


def get_ai_account(session: Session) -> Account:
    """The *default* AI account — the earliest by creation, identified by kind.

    There can be several AI funds; this returns the original one and exists for
    callers with no fund to name (the built-in auto-trade loop, back-compatible
    API calls). To target a specific fund use :func:`resolve_ai_account`.
    """
    account = session.scalar(
        select(Account).where(Account.kind == AccountKind.AI).order_by(Account.created_at)
    )
    if not account:
        raise PortfolioError("No AI account exists yet.")
    return account


def list_ai_accounts(session: Session) -> list[Account]:
    """Every AI-kind account, oldest first."""
    return list(
        session.scalars(
            select(Account)
            .where(Account.kind == AccountKind.AI)
            .order_by(Account.created_at)
        )
    )


def resolve_ai_account(session: Session, selector: str | None = None) -> Account:
    """Find the AI fund named by ``selector``, or the default AI account.

    ``selector`` may be either the account name ("Steady AI Trader") or the
    portfolio name ("Steady AI Fund") — schedulers know their fund by one or the
    other, so both resolve. A name that exists but is not an AI account is an
    error rather than a silent fallback to the default fund.
    """
    if selector is None or not selector.strip():
        return get_ai_account(session)

    selector = selector.strip()
    account = session.scalar(select(Account).where(Account.name == selector))
    if account is None:
        portfolio = session.scalar(select(Portfolio).where(Portfolio.name == selector))
        if portfolio is not None:
            account = portfolio.account
    if account is None:
        known = ", ".join(a.name for a in list_ai_accounts(session)) or "(none)"
        raise PortfolioError(
            f"No AI fund matches '{selector}'. Known AI accounts: {known}."
        )
    if account.kind is not AccountKind.AI:
        raise PortfolioError(
            f"Account '{account.name}' is not an AI account "
            f"(kind={account.kind.value}); AI rounds only run on AI accounts."
        )
    return account


def ai_portfolio(session: Session, account: Account) -> Portfolio:
    """The fund an AI account trades. Accounts hold one portfolio in practice."""
    folios = list_portfolios(session, account=account)
    if not folios:
        raise PortfolioError(f"AI account '{account.name}' has no portfolio.")
    return folios[0]


def issue_token(session: Session, account: Account) -> str:
    """Issue (or rotate) the account's API token. The plaintext is returned
    exactly once; only its SHA-256 is stored."""
    import hashlib
    import secrets

    rotated = account.api_token_hash is not None
    token = "sa_" + secrets.token_urlsafe(32)
    account.api_token_hash = hashlib.sha256(token.encode()).hexdigest()
    session.flush()
    _log(
        session,
        account,
        "API token rotated (previous token invalidated)." if rotated else "API token issued.",
        "Token " + ("rotated" if rotated else "issued"),
    )
    return token


def revoke_token(session: Session, account: Account) -> None:
    account.api_token_hash = None
    session.flush()
    _log(session, account, "API token revoked; endpoint open again.", "Token revoked")


def authenticate_token(session: Session, token: str | None) -> Account | None:
    """Resolve a plaintext token to its account, or None."""
    import hashlib

    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    return session.scalar(select(Account).where(Account.api_token_hash == digest))


def ensure_base_accounts(session: Session) -> None:
    """Ensure a human account and the AI trader account exist; adopt any
    pre-account portfolios; guarantee exactly one default account.

    Accounts are matched by *kind*, not name, so renaming them (e.g. 'default'
    → 'Ian') doesn't cause duplicates to be recreated on the next start.
    """
    human = session.scalar(
        select(Account)
        .where(Account.kind == AccountKind.HUMAN)
        .order_by(Account.created_at)
    )
    if not human:
        human = create_account(session, DEFAULT_ACCOUNT, AccountKind.HUMAN)
    if not session.scalar(select(Account).where(Account.kind == AccountKind.AI)):
        ai = create_account(session, AI_ACCOUNT, AccountKind.AI)
        create_portfolio(session, "AI Fund", 100_000.0, account=ai)
    for p in session.scalars(select(Portfolio).where(Portfolio.account_id.is_(None))):
        p.account_id = human.id
    if not session.scalar(select(Account).where(Account.is_default.is_(True))):
        human.is_default = True
    session.flush()


@dataclass
class Position:
    ticker: str
    quantity: float
    avg_cost: float  # average cost basis per share of the open position

    @property
    def cost_basis(self) -> float:
        return self.quantity * self.avg_cost


@dataclass
class ValuedPosition:
    ticker: str
    quantity: float
    avg_cost: float
    price: float

    @property
    def market_value(self) -> float:
        return self.quantity * self.price

    @property
    def cost_basis(self) -> float:
        return self.quantity * self.avg_cost

    @property
    def unrealized_pl(self) -> float:
        return self.market_value - self.cost_basis

    @property
    def unrealized_pl_pct(self) -> float | None:
        if not self.cost_basis:
            return None
        return self.unrealized_pl / self.cost_basis * 100


def create_portfolio(
    session: Session,
    name: str,
    starting_cash: float,
    account: Account | None = None,
) -> Portfolio:
    if starting_cash < 0:
        raise PortfolioError("Starting cash must be non-negative.")
    existing = session.scalar(select(Portfolio).where(Portfolio.name == name))
    if existing:
        raise PortfolioError(f"A portfolio named '{name}' already exists.")
    portfolio = Portfolio(
        name=name,
        initial_cash=starting_cash,
        account_id=account.id if account else None,
    )
    session.add(portfolio)
    session.flush()
    if account:
        _log(
            session,
            account,
            f"Portfolio '{name}' created with {starting_cash:,.2f} starting cash.",
            "Portfolio created",
        )
    return portfolio


def get_portfolio(session: Session, name: str) -> Portfolio:
    portfolio = session.scalar(select(Portfolio).where(Portfolio.name == name))
    if not portfolio:
        raise PortfolioError(f"No portfolio named '{name}'.")
    return portfolio


def list_portfolios(session: Session, account: Account | None = None) -> list[Portfolio]:
    q = select(Portfolio).order_by(Portfolio.created_at)
    if account is not None:
        q = q.where(Portfolio.account_id == account.id)
    return list(session.scalars(q))


def cash_balance(portfolio: Portfolio, until: datetime | None = None) -> float:
    """Cash available, optionally as of a point in time."""
    balance = portfolio.initial_cash
    for trade in portfolio.trades:
        if until is not None and _aware(trade.executed_at) > until:
            continue
        balance += trade.cash_delta
    return balance


def positions(portfolio: Portfolio, until: datetime | None = None) -> list[Position]:
    """Open positions with average cost basis, optionally as of a time."""
    # Track quantity and running cost basis per ticker using average-cost method.
    qty: dict[str, float] = {}
    basis: dict[str, float] = {}

    for trade in portfolio.trades:
        if until is not None and _aware(trade.executed_at) > until:
            continue
        t = trade.ticker
        q = qty.get(t, 0.0)
        b = basis.get(t, 0.0)
        if trade.side is TradeSide.BUY:
            qty[t] = q + trade.quantity
            basis[t] = b + trade.quantity * trade.price + trade.fees
        else:  # SELL reduces basis proportionally, realizing P/L (not tracked here)
            avg = (b / q) if q else 0.0
            sell_q = min(trade.quantity, q)
            qty[t] = q - sell_q
            basis[t] = b - avg * sell_q

    result: list[Position] = []
    for t, q in qty.items():
        if q <= 1e-9:
            continue
        avg = basis[t] / q if q else 0.0
        result.append(Position(ticker=t, quantity=q, avg_cost=avg))
    result.sort(key=lambda p: p.ticker)
    return result


def value_positions(portfolio: Portfolio) -> list[ValuedPosition]:
    """Current positions priced at the live market."""
    valued: list[ValuedPosition] = []
    for pos in positions(portfolio):
        quote = get_quote(pos.ticker)
        valued.append(
            ValuedPosition(
                ticker=pos.ticker,
                quantity=pos.quantity,
                avg_cost=pos.avg_cost,
                price=quote.price,
            )
        )
    return valued


# --------------------------------------------------------------------------- #
# Realized P/L (closed round-trips)
# --------------------------------------------------------------------------- #
@dataclass
class RealizedLot:
    """One closed round-trip: shares sold, matched against average cost basis.

    Emitted per SELL in ledger order. ``cost`` uses the same average-cost basis
    (buy fees included) that :func:`positions` maintains, so realized and
    unrealized P/L stay consistent with each other and with cash.
    """

    ticker: str
    quantity: float
    avg_cost: float  # basis per share consumed by this sale
    price: float  # execution price per share
    fees: float  # fees attributable to the matched portion of the sale
    closed_at: datetime
    opened_at: datetime | None = None  # quantity-weighted entry of the basis
    note: str | None = None

    @property
    def cost(self) -> float:
        return self.quantity * self.avg_cost

    @property
    def proceeds(self) -> float:
        return self.quantity * self.price - self.fees

    @property
    def pnl(self) -> float:
        return self.proceeds - self.cost

    @property
    def pnl_pct(self) -> float | None:
        if self.cost <= 0:
            return None
        return self.pnl / self.cost * 100

    @property
    def holding_days(self) -> float | None:
        if self.opened_at is None:
            return None
        return (_aware(self.closed_at) - _aware(self.opened_at)).total_seconds() / 86400


@dataclass
class RealizedSummary:
    """Aggregate outcome of every closed round-trip.

    Ratios that need a denominator return ``None`` rather than infinity when
    there is nothing to divide by (e.g. profit factor with zero losing trades),
    so the result stays JSON-safe.
    """

    lots: list[RealizedLot] = field(default_factory=list)

    @property
    def trade_count(self) -> int:
        return len(self.lots)

    @property
    def wins(self) -> list[RealizedLot]:
        return [lot for lot in self.lots if lot.pnl > 0]

    @property
    def losses(self) -> list[RealizedLot]:
        return [lot for lot in self.lots if lot.pnl < 0]

    @property
    def realized_pnl(self) -> float:
        return sum(lot.pnl for lot in self.lots)

    @property
    def gross_profit(self) -> float:
        return sum(lot.pnl for lot in self.wins)

    @property
    def gross_loss(self) -> float:
        """Total losses as a positive magnitude."""
        return -sum(lot.pnl for lot in self.losses)

    @property
    def win_rate_pct(self) -> float | None:
        decided = len(self.wins) + len(self.losses)
        if not decided:  # only scratch trades (exactly break-even)
            return None
        return len(self.wins) / decided * 100

    @property
    def avg_win(self) -> float | None:
        return self.gross_profit / len(self.wins) if self.wins else None

    @property
    def avg_loss(self) -> float | None:
        """Average losing trade as a positive magnitude."""
        return self.gross_loss / len(self.losses) if self.losses else None

    @property
    def profit_factor(self) -> float | None:
        if self.gross_loss <= 0:
            return None  # undefined without a losing trade
        return self.gross_profit / self.gross_loss

    @property
    def avg_holding_days(self) -> float | None:
        spans = [lot.holding_days for lot in self.lots if lot.holding_days is not None]
        return sum(spans) / len(spans) if spans else None

    @property
    def expectancy(self) -> float | None:
        """Mean P/L per closed trade — the sign says whether the process pays.

        Equivalent to ``win_rate × avg_win − loss_rate × avg_loss`` with scratch
        trades counted in the denominator.
        """
        return self.realized_pnl / self.trade_count if self.lots else None

    @property
    def payoff_ratio(self) -> float | None:
        """Average win over average loss (both magnitudes)."""
        if self.avg_win is None or not self.avg_loss:
            return None
        return self.avg_win / self.avg_loss

    @property
    def largest_win(self) -> float | None:
        best = self.best
        return best.pnl if best is not None and best.pnl > 0 else None

    @property
    def largest_loss(self) -> float | None:
        """Largest losing trade as a positive magnitude."""
        worst = self.worst
        return -worst.pnl if worst is not None and worst.pnl < 0 else None

    def _streaks(self) -> tuple[int, int]:
        """Longest run of consecutive wins and of consecutive losses.

        Lots are in ledger (close) order; a scratch trade ends both runs.
        """
        best_w = best_l = run_w = run_l = 0
        for lot in sorted(self.lots, key=lambda x: _aware(x.closed_at)):
            if lot.pnl > 0:
                run_w, run_l = run_w + 1, 0
            elif lot.pnl < 0:
                run_w, run_l = 0, run_l + 1
            else:
                run_w = run_l = 0
            best_w = max(best_w, run_w)
            best_l = max(best_l, run_l)
        return best_w, best_l

    @property
    def max_win_streak(self) -> int:
        return self._streaks()[0]

    @property
    def max_loss_streak(self) -> int:
        return self._streaks()[1]

    @staticmethod
    def _median_holding(lots: list[RealizedLot]) -> float | None:
        spans = sorted(lot.holding_days for lot in lots if lot.holding_days is not None)
        if not spans:
            return None
        mid = len(spans) // 2
        return spans[mid] if len(spans) % 2 else (spans[mid - 1] + spans[mid]) / 2

    @property
    def median_holding_days_wins(self) -> float | None:
        """Holding period of winners — compare with losers to spot the classic
        'cut winners, ride losers' pattern."""
        return self._median_holding(self.wins)

    @property
    def median_holding_days_losses(self) -> float | None:
        return self._median_holding(self.losses)

    @property
    def best(self) -> RealizedLot | None:
        return max(self.lots, key=lambda lot: lot.pnl, default=None)

    @property
    def worst(self) -> RealizedLot | None:
        return min(self.lots, key=lambda lot: lot.pnl, default=None)

    def by_ticker(self) -> dict[str, float]:
        """Realized P/L per ticker, most profitable first."""
        totals: dict[str, float] = {}
        for lot in self.lots:
            totals[lot.ticker] = totals.get(lot.ticker, 0.0) + lot.pnl
        return dict(sorted(totals.items(), key=lambda kv: kv[1], reverse=True))


def realized_lots(portfolio: Portfolio, until: datetime | None = None) -> list[RealizedLot]:
    """Closed round-trips, derived by replaying the trade ledger.

    Mirrors :func:`positions`' average-cost bookkeeping: a BUY adds quantity and
    basis (its fees included), a SELL consumes basis pro rata and realizes the
    difference. Nothing is stored — the ledger remains the only source of truth.
    """
    qty: dict[str, float] = {}
    basis: dict[str, float] = {}
    opened: dict[str, float] = {}  # quantity-weighted mean entry, epoch seconds
    out: list[RealizedLot] = []

    for trade in portfolio.trades:
        ts = _aware(trade.executed_at)
        if until is not None and ts > until:
            continue
        t = trade.ticker
        q = qty.get(t, 0.0)
        b = basis.get(t, 0.0)
        if trade.side is TradeSide.BUY:
            total = q + trade.quantity
            prior = opened.get(t)
            epoch = ts.timestamp()
            # Weight entry time by shares so holding period tracks the position,
            # not the number of tickets written.
            opened[t] = (
                epoch
                if prior is None or q <= 0 or total <= 0
                else (q * prior + trade.quantity * epoch) / total
            )
            qty[t] = total
            basis[t] = b + trade.quantity * trade.price + trade.fees
        else:  # SELL realizes the spread between proceeds and consumed basis
            avg = (b / q) if q else 0.0
            sell_q = min(trade.quantity, q)
            if sell_q > 1e-9:
                entry = opened.get(t)
                out.append(
                    RealizedLot(
                        ticker=t,
                        quantity=sell_q,
                        avg_cost=avg,
                        price=trade.price,
                        # Fees scale with the portion actually matched.
                        fees=(
                            trade.fees * (sell_q / trade.quantity)
                            if trade.quantity
                            else 0.0
                        ),
                        closed_at=ts,
                        opened_at=(
                            datetime.fromtimestamp(entry, tz=timezone.utc)
                            if entry is not None
                            else None
                        ),
                        note=trade.note,
                    )
                )
            qty[t] = q - sell_q
            basis[t] = b - avg * sell_q
            if qty[t] <= 1e-9:
                opened.pop(t, None)
    return out


def realized_summary(
    portfolio: Portfolio, until: datetime | None = None
) -> RealizedSummary:
    """Aggregate stats over every closed round-trip, optionally as of a time."""
    return RealizedSummary(lots=realized_lots(portfolio, until=until))


def execute_trade(
    session: Session,
    portfolio: Portfolio,
    ticker: str,
    side: TradeSide,
    quantity: float,
    *,
    price: float | None = None,
    fees: float = 0.0,
    note: str | None = None,
    executed_at: datetime | None = None,
) -> Trade:
    """Record a simulated buy/sell at the current (or supplied) market price."""
    if quantity <= 0:
        raise PortfolioError("Quantity must be positive.")

    ticker = ticker.strip().upper()
    if ticker.startswith("^"):  # ^VIX, ^GSPC… — chartable, not holdable
        raise PortfolioError(
            f"'{ticker}' is an index, not a tradeable instrument."
        )
    if price is None:
        price = get_quote(ticker).price

    if side is TradeSide.BUY:
        cost = quantity * price + fees
        available = cash_balance(portfolio)
        if cost > available + 1e-9:
            raise PortfolioError(
                f"Insufficient cash: need {cost:,.2f}, have {available:,.2f}."
            )
    else:  # SELL — cannot sell more than held
        held = next(
            (p.quantity for p in positions(portfolio) if p.ticker == ticker), 0.0
        )
        if quantity > held + 1e-9:
            raise PortfolioError(
                f"Cannot sell {quantity} {ticker}; only {held} held."
            )

    trade = Trade(
        portfolio_id=portfolio.id,
        ticker=ticker,
        side=side,
        quantity=quantity,
        price=price,
        fees=fees,
        note=note,
        executed_at=executed_at or datetime.now(timezone.utc),
    )
    session.add(trade)
    portfolio.trades.append(trade)
    session.flush()
    return trade


def _aware(dt: datetime) -> datetime:
    """Normalize possibly-naive DB timestamps to UTC-aware for comparison."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------- #
# Order queue (market-closed trades wait for the open)
# --------------------------------------------------------------------------- #
def place_order(
    session: Session,
    portfolio: Portfolio,
    ticker: str,
    side: TradeSide,
    quantity: float,
    *,
    note: str | None = None,
    market_open: bool | None = None,
) -> Trade | PendingOrder:
    """Execute immediately if the market is open; otherwise queue for the open.

    Returns a Trade (filled) or a PendingOrder (queued). Queue-time checks are
    a soft sanity pass against current data; the authoritative validation
    happens at fill time. (Market hours are US hours — international tickers
    queue on US-closed periods too.)
    """
    if market_open is None:
        market_open = is_us_market_open()
    if market_open:
        return execute_trade(session, portfolio, ticker, side, quantity, note=note)

    if quantity <= 0:
        raise PortfolioError("Quantity must be positive.")
    ticker = ticker.strip().upper()
    if ticker.startswith("^"):  # reject at queue time, same as at fill time
        raise PortfolioError(
            f"'{ticker}' is an index, not a tradeable instrument."
        )

    # Soft sanity checks so obviously-invalid orders are rejected up front.
    if side is TradeSide.SELL:
        held = next((p.quantity for p in positions(portfolio) if p.ticker == ticker), 0.0)
        queued_sells = sum(
            o.quantity
            for o in list_pending_orders(session, portfolio)
            if o.ticker == ticker and o.side is TradeSide.SELL
        )
        if quantity + queued_sells > held + 1e-9:
            raise PortfolioError(
                f"Cannot queue sell of {quantity} {ticker}; only {held} held "
                f"({queued_sells} already queued to sell)."
            )
    else:
        try:
            est = get_quote(ticker).price * quantity
            if est > cash_balance(portfolio) + 1e-9:
                raise PortfolioError(
                    f"Insufficient cash for queued buy (~{est:,.2f} needed)."
                )
        except PortfolioError:
            raise
        except Exception:
            pass  # no quote available — validate at fill

    order = PendingOrder(
        portfolio_id=portfolio.id,
        ticker=ticker,
        side=side,
        quantity=quantity,
        note=note,
    )
    session.add(order)
    session.flush()
    if portfolio.account:
        _log(
            session,
            portfolio.account,
            f"Market closed — queued {side.value} {quantity:g} {ticker} "
            f"in '{portfolio.name}'; will execute at the open.",
            "Order queued",
        )
    return order


def list_pending_orders(
    session: Session, portfolio: Portfolio | None = None
) -> list[PendingOrder]:
    q = select(PendingOrder).where(PendingOrder.status == OrderStatus.QUEUED)
    if portfolio is not None:
        q = q.where(PendingOrder.portfolio_id == portfolio.id)
    return list(session.scalars(q.order_by(PendingOrder.created_at)))


def cancel_order(session: Session, order: PendingOrder) -> None:
    if order.status is not OrderStatus.QUEUED:
        raise PortfolioError(f"Order {order.id} is {order.status.value}, not QUEUED.")
    order.status = OrderStatus.CANCELLED
    order.resolved_at = datetime.now(timezone.utc)
    session.flush()


def process_pending_orders(session: Session, market_open: bool | None = None) -> list[PendingOrder]:
    """Fill every queued order at live prices (call when the market opens).

    Failures (insufficient cash by fill time, oversell, no market data) mark
    the order FAILED with the reason — never raised. Returns processed orders.
    """
    from ..data.market import MarketDataError

    if market_open is None:
        market_open = is_us_market_open()
    if not market_open:
        return []

    processed: list[PendingOrder] = []
    for order in list_pending_orders(session):
        portfolio = session.get(Portfolio, order.portfolio_id)
        try:
            trade = execute_trade(
                session, portfolio, order.ticker, order.side, order.quantity,
                note=order.note or f"Filled from queued order #{order.id}",
            )
            order.status = OrderStatus.FILLED
            order.fill_price = trade.price
            outcome = f"filled @ {trade.price:,.2f}"
        except (PortfolioError, MarketDataError) as exc:
            order.status = OrderStatus.FAILED
            order.error = str(exc)[:300]
            outcome = f"failed: {order.error}"
        order.resolved_at = datetime.now(timezone.utc)
        session.flush()
        if portfolio and portfolio.account:
            _log(
                session,
                portfolio.account,
                f"Queued order #{order.id} ({order.side.value} {order.quantity:g} "
                f"{order.ticker}) {outcome}.",
                "Queued order " + ("filled" if order.status is OrderStatus.FILLED else "failed"),
            )
        processed.append(order)
    return processed

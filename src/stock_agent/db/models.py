"""ORM models.

The design keeps trades as the source of truth. Positions and cash are derived
from the immutable trade ledger, which makes historical reconstruction (needed
for windowed performance) straightforward and auditable.
"""

from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Enum, Float, ForeignKey, String, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TradeSide(str, enum.Enum):
    BUY = "BUY"
    SELL = "SELL"


class AccountKind(str, enum.Enum):
    HUMAN = "HUMAN"
    AI = "AI"


class Account(Base):
    """A user of the simulator. The AI trader is an account like any other."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    kind: Mapped[AccountKind] = mapped_column(Enum(AccountKind), default=AccountKind.HUMAN)
    # SHA-256 of the account's API token (None = no token issued; endpoint open).
    api_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The account the dashboard/CLI open with. Exactly one account holds this.
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    portfolios: Mapped[list["Portfolio"]] = relationship(back_populates="account")


class JournalEntry(Base):
    """Per-account journal & activity log.

    kinds:
      - "note":     human-written reasoning/annotation
      - "ai_round": full record of an AI trading round (research, summary,
                    every decision incl. HOLDs and rejected orders)
      - "projection": an AI fund's structured call on where a ticker is
                    heading and why (ai/projection.py); the fields live in
                    ``payload``, the body is a readable rendering
      - "activity": system events (account/portfolio created, token issued...)
    Trades themselves live in the immutable trade ledger and are merged into
    the timeline at read time — never duplicated here.
    """

    __tablename__ = "journal_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(20), default="note", index=True)
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    body: Mapped[str] = mapped_column(Text)
    # Structured detail (e.g. the AI round's decisions) for programmatic use.
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # AI-generated digest: {"sentence": str, "points": [str, ...]}. Filled in
    # on demand via POST /api/journal/summarize (needs ANTHROPIC_API_KEY);
    # None until then.
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )

    account: Mapped[Account] = relationship()


class Portfolio(Base):
    __tablename__ = "portfolios"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    # Nullable for pre-account databases; backfilled to the default account.
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True, index=True
    )
    # Cash added by the user (deposits). Starting virtual money is the first deposit.
    initial_cash: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    account: Mapped[Account | None] = relationship(back_populates="portfolios")
    trades: Mapped[list["Trade"]] = relationship(
        back_populates="portfolio",
        cascade="all, delete-orphan",
        order_by="Trade.executed_at",
    )


class Trade(Base):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    ticker: Mapped[str] = mapped_column(String(20), index=True)
    side: Mapped[TradeSide] = mapped_column(Enum(TradeSide))
    quantity: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)  # execution price per share
    fees: Mapped[float] = mapped_column(Float, default=0.0)
    # Free-text rationale — used by the AI trader to explain its decisions.
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )

    portfolio: Mapped[Portfolio] = relationship(back_populates="trades")

    @property
    def cash_delta(self) -> float:
        """Signed effect of this trade on cash (negative for buys)."""
        gross = self.quantity * self.price
        if self.side is TradeSide.BUY:
            return -(gross + self.fees)
        return gross - self.fees


class OrderStatus(str, enum.Enum):
    QUEUED = "QUEUED"
    FILLED = "FILLED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class PendingOrder(Base):
    """An order placed while the market was closed, awaiting the open.

    Queued orders are market orders: they fill at the live price when the
    market opens (validated against cash/holdings at fill time, not queue
    time). Cash is not reserved while queued.
    """

    __tablename__ = "pending_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    portfolio_id: Mapped[int] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE"), index=True
    )
    ticker: Mapped[str] = mapped_column(String(20))
    side: Mapped[TradeSide] = mapped_column(Enum(TradeSide))
    quantity: Mapped[float] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[OrderStatus] = mapped_column(
        Enum(OrderStatus), default=OrderStatus.QUEUED, index=True
    )
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    portfolio: Mapped[Portfolio] = relationship()

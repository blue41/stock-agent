"""Engine / session factory. Creates the schema on first use."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from ..config import Config, load_config
from .models import Base

_engine = None
_SessionLocal: sessionmaker[Session] | None = None


def _migrate(engine) -> None:
    """Additive column migrations for databases created before accounts."""
    with engine.begin() as conn:
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(portfolios)"))}
        if cols and "account_id" not in cols:
            conn.execute(
                text("ALTER TABLE portfolios ADD COLUMN account_id INTEGER REFERENCES accounts(id)")
            )
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(trades)"))}
        if cols and "note" not in cols:
            conn.execute(text("ALTER TABLE trades ADD COLUMN note VARCHAR(500)"))
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(accounts)"))}
        if cols and "api_token_hash" not in cols:
            conn.execute(text("ALTER TABLE accounts ADD COLUMN api_token_hash VARCHAR(64)"))
        if cols and "is_default" not in cols:
            conn.execute(
                text("ALTER TABLE accounts ADD COLUMN is_default BOOLEAN DEFAULT 0 NOT NULL")
            )
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(journal_entries)"))}
        if cols and "summary" not in cols:
            conn.execute(text("ALTER TABLE journal_entries ADD COLUMN summary JSON"))


def init_engine(config: Config | None = None):
    global _engine, _SessionLocal
    config = config or load_config()
    _engine = create_engine(config.db_url, future=True)
    Base.metadata.create_all(_engine)
    _migrate(_engine)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


@contextmanager
def get_session() -> Iterator[Session]:
    if _SessionLocal is None:
        init_engine()
    assert _SessionLocal is not None
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

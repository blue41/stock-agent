"""Runtime configuration, loaded from the environment (and a local .env if present)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:  # optional; the app works without python-dotenv installed
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover - best effort
    pass

# Most capable current Claude model (Opus 4.8).
DEFAULT_MODEL = "claude-opus-4-8"


@dataclass(frozen=True)
class Config:
    anthropic_api_key: str | None
    model: str
    db_path: Path
    # Auto-trade cadence in minutes, e.g. (30, 60) → run every 30–60 min
    # (uniform random). None = auto-trading off.
    ai_interval_min: tuple[int, int] | None
    ai_market_hours_only: bool

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    @property
    def ai_enabled(self) -> bool:
        return bool(self.anthropic_api_key)


def _parse_interval(raw: str) -> tuple[int, int] | None:
    """'30-60' → (30, 60); '45' → (45, 45); '' / '0' / invalid → None."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        lo, _, hi = raw.partition("-")
        lo_i = int(lo)
        hi_i = int(hi) if hi else lo_i
        if lo_i <= 0 or hi_i < lo_i:
            return None
        return (lo_i, hi_i)
    except ValueError:
        return None


def load_config() -> Config:
    return Config(
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY") or None,
        model=os.getenv("STOCK_AGENT_MODEL", DEFAULT_MODEL),
        db_path=Path(os.getenv("STOCK_AGENT_DB", "./stock_agent.db")).expanduser(),
        ai_interval_min=_parse_interval(os.getenv("STOCK_AGENT_AI_INTERVAL", "")),
        ai_market_hours_only=os.getenv("STOCK_AGENT_AI_MARKET_HOURS_ONLY", "1")
        not in ("0", "false", "no"),
    )

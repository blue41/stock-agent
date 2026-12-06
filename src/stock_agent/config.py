"""Runtime configuration, loaded from the environment (and a local .env if present)."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:  # optional; the app works without python-dotenv installed
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover - best effort
    pass

# Default Claude model for all AI features (override via STOCK_AGENT_MODEL).
DEFAULT_MODEL = "claude-sonnet-5"
# The AI trader's web-search research call (STOCK_AGENT_AI_RESEARCH_MODEL);
# its trade decision uses STOCK_AGENT_MODEL.
DEFAULT_RESEARCH_MODEL = "claude-sonnet-5"
# Auto-trade rounds are skipped unless a price moved more than this (percent).
DEFAULT_IDLE_SKIP_PCT = 2.0


@dataclass(frozen=True)
class Config:
    anthropic_api_key: str | None
    # Claude Code OAuth token (`claude setup-token`), subscription-scoped.
    # Alternative to anthropic_api_key, gated by use_oauth_token (off by
    # default — see CLAUDE.md before enabling).
    anthropic_oauth_token: str | None
    use_oauth_token: bool
    model: str
    db_path: Path
    # Auto-trade cadence in minutes, e.g. (30, 60) → run every 30–60 min
    # (uniform random). None = auto-trading off.
    ai_interval_min: tuple[int, int] | None
    ai_market_hours_only: bool
    # Show the AI Trader panel in the dashboard (Run button, trade log,
    # auto-trade status). Off by default: external schedulers drive the AI
    # via /api/ai/run or `stock-agent ai-run`; the AI account itself stays
    # visible in the account switcher regardless.
    show_ai_panel: bool
    # IANA timezone for reporting/display (e.g. "America/Toronto"). None =
    # follow the machine's local zone. Does NOT affect market hours, which are
    # always US Eastern.
    timezone: str | None
    # AI fund the built-in auto-trade loop trades, as a scorecard key
    # ("agentic"), an account name ("Agentic AI Native Trader") or a portfolio
    # name ("Agentic AI Native Fund"). None = the default AI fund (the oldest
    # AI account), which is the historical behaviour. A value that does not
    # resolve disarms the loop rather than falling back to the default fund.
    ai_fund: str | None = None
    ai_research_model: str = DEFAULT_RESEARCH_MODEL
    # Idle-round skip threshold for the built-in auto-trade loop; 0 = never skip.
    ai_idle_skip_pct: float = DEFAULT_IDLE_SKIP_PCT
    # The AI trader's watchlist (STOCK_AGENT_AI_WATCHLIST, comma-separated).
    # None = trader.DEFAULT_WATCHLIST. Each ticker adds a 120-day snapshot to
    # the decision prompt and a name to the research call, so it costs tokens.
    ai_watchlist: tuple[str, ...] | None = None
    # Start of the benchmark window the trader's scoreboard reports
    # (STOCK_AGENT_AI_BENCHMARK_SINCE, YYYY-MM-DD), e.g. a hurdle's start date.
    # The window includes that day's move. None = since inception only.
    ai_benchmark_since: date | None = None

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    @property
    def ai_enabled(self) -> bool:
        return bool(self.anthropic_api_key) or bool(
            self.use_oauth_token and self.anthropic_oauth_token
        )

    @property
    def tzinfo(self) -> tzinfo:
        """The configured reporting timezone, or the system local zone."""
        return resolve_tz(self.timezone) or datetime.now().astimezone().tzinfo


def resolve_tz(name: str | None) -> tzinfo | None:
    """IANA name → tzinfo. None/blank/unknown → None (caller picks a default)."""
    if not name or not name.strip():
        return None
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None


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


def _parse_idle_skip_pct(raw: str) -> float:
    """'2' → 2.0; '0' / 'off' / negative → 0.0 (never skip); blank or
    unreadable → the default."""
    raw = raw.strip().lower()
    if raw == "off":
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_IDLE_SKIP_PCT
    if not math.isfinite(value):
        return DEFAULT_IDLE_SKIP_PCT
    return max(value, 0.0)


def _parse_watchlist(raw: str) -> tuple[str, ...] | None:
    """'aapl, msft NVDA' → ('AAPL', 'MSFT', 'NVDA'); blank → None (default list)."""
    tickers = [t.strip().upper() for t in raw.replace(",", " ").split()]
    return tuple(dict.fromkeys(t for t in tickers if t)) or None


def _parse_date(raw: str) -> date | None:
    """'2026-11-05' → date; blank or unreadable → None."""
    try:
        return date.fromisoformat(raw.strip()) if raw.strip() else None
    except ValueError:
        return None


def load_config() -> Config:
    return Config(
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY") or None,
        anthropic_oauth_token=os.getenv("CLAUDE_CODE_OAUTH_TOKEN") or None,
        use_oauth_token=os.getenv("STOCK_AGENT_USE_OAUTH_TOKEN", "0") in ("1", "true", "yes"),
        model=os.getenv("STOCK_AGENT_MODEL", DEFAULT_MODEL),
        db_path=Path(os.getenv("STOCK_AGENT_DB", "./stock_agent.db")).expanduser(),
        ai_interval_min=_parse_interval(os.getenv("STOCK_AGENT_AI_INTERVAL", "")),
        ai_market_hours_only=os.getenv("STOCK_AGENT_AI_MARKET_HOURS_ONLY", "1")
        not in ("0", "false", "no"),
        show_ai_panel=os.getenv("STOCK_AGENT_AI_PANEL", "0") in ("1", "true", "yes"),
        timezone=os.getenv("STOCK_AGENT_TZ") or None,
        ai_fund=os.getenv("STOCK_AGENT_AI_FUND") or None,
        ai_research_model=os.getenv("STOCK_AGENT_AI_RESEARCH_MODEL") or DEFAULT_RESEARCH_MODEL,
        ai_idle_skip_pct=_parse_idle_skip_pct(os.getenv("STOCK_AGENT_AI_IDLE_SKIP_PCT", "")),
        ai_watchlist=_parse_watchlist(os.getenv("STOCK_AGENT_AI_WATCHLIST", "")),
        ai_benchmark_since=_parse_date(os.getenv("STOCK_AGENT_AI_BENCHMARK_SINCE", "")),
    )

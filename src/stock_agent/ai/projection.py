"""Projection: an AI fund's structured call on where a stock is heading, and why.

The analyst (analyst.py) writes free-form markdown for a human reader. A
projection is made *from the fund's seat* — its position, its own trade
rationale and its recent journal mentions of the ticker go into the prompt —
and comes back as structured fields (direction, confidence, horizon, expected
range, thesis, drivers, risks, invalidation) so it can be listed, compared
across funds and checked against what the price did afterwards. Each one is
recorded in the fund's journal (kind="projection": the structured form is the
entry's payload, the body is a readable rendering). Virtual money, educational
commentary — not advice.

Authentication follows the same flag as the analyst and summarizer:
build_client() picks the Claude Code OAuth token when
STOCK_AGENT_USE_OAUTH_TOKEN is on, else ANTHROPIC_API_KEY, and system_prompt()
adds the identity block the OAuth path requires.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone, tzinfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Config, load_config
from ..db.models import Account, JournalEntry, Portfolio
from ..portfolio import service
from .analyst import AIUnavailableError, MarketSnapshot, build_snapshot
from .client import auth_mode, build_client, system_prompt
from .trader import _market_context

KIND = "projection"
DIRECTIONS = ("UP", "DOWN", "SIDEWAYS")
# The decision scorecard (ops/decision_ledger.py) grades decisions at +5/+10/+20
# sessions; defaulting to its longest horizon lets a projection be read against
# the same yardstick. Horizons are trading sessions, not calendar days.
DEFAULT_HORIZON_SESSIONS = 20
MAX_HORIZON_SESSIONS = 250  # about one trading year

PROJECTION_SYSTEM = (
    "You are the research desk of a simulated stock fund (virtual money, real "
    "market data). Asked about one ticker, you project where its price is "
    "likely to head over a stated horizon and explain why, grounded only in "
    "the data provided: the price snapshot, the fund's own position and trade "
    "rationale, and its recent journal notes. Be specific and falsifiable: "
    "name the drivers, the risks, and what would prove the call wrong. "
    "Confidence is the probability (0-1) that the direction is right; be "
    "calibrated, and prefer SIDEWAYS with low confidence over a forced call. "
    "This is an educational simulation, not advice — never tell anyone to buy "
    "or sell."
)

PROJECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "direction": {"type": "string", "enum": list(DIRECTIONS)},
        "confidence": {"type": "number"},
        "expected_move_pct": {"type": "number"},
        "range_low_pct": {"type": "number"},
        "range_high_pct": {"type": "number"},
        "summary": {"type": "string"},
        "thesis": {"type": "string"},
        "drivers": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "invalidation": {"type": "string"},
    },
    "required": [
        "direction",
        "confidence",
        "expected_move_pct",
        "range_low_pct",
        "range_high_pct",
        "summary",
        "thesis",
        "drivers",
        "risks",
        "invalidation",
    ],
    "additionalProperties": False,
}


# --------------------------------------------------------------------------- #
# The fund's own view of the ticker (goes into the prompt)
# --------------------------------------------------------------------------- #
def _mentions(ticker: str, text: str | None) -> bool:
    """Whole-symbol match: ``NVDA`` in "Trimmed NVDA." but not in "NVDA.TO";
    a one-letter ticker like ``F`` must not match the F in "Fund"."""
    if not text:
        return False
    pattern = rf"(?<![A-Za-z0-9.]){re.escape(ticker)}(?!\.?[A-Za-z0-9])"
    return re.search(pattern, text) is not None


def _day(dt: datetime, zone: tzinfo | None) -> str:
    """Calendar day in the reporting zone — an evening fill belongs to the
    user's day even past midnight UTC, as for performance windows."""
    return service._aware(dt).astimezone(zone).date().isoformat()


def _excerpt(text: str, limit: int = 300) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _position(portfolio: Portfolio | None, ticker: str) -> service.Position | None:
    if portfolio is None:
        return None
    return next((p for p in service.positions(portfolio) if p.ticker == ticker), None)


def fund_context(
    session: Session,
    account: Account,
    portfolio: Portfolio | None,
    ticker: str,
    *,
    price: float | None = None,
    zone: tzinfo | None = None,
) -> str:
    """What the fund itself knows about ``ticker``: its position, its recent
    trades (with the rationale stored on each fill) and the journal entries
    that mention the symbol — prior projections included, so a new call can be
    consistent with (or deliberately revise) the last one. Days are labelled
    in ``zone`` (the reporting timezone)."""
    lines: list[str] = []
    pos = _position(portfolio, ticker)
    if pos:
        line = f"Position: {pos.quantity:g} shares, avg cost {pos.avg_cost:,.2f}"
        if price and pos.avg_cost:
            line += f" ({(price - pos.avg_cost) / pos.avg_cost * 100:+.1f}% unrealized)"
        lines.append(line)
    else:
        lines.append("Position: none (not currently held)")

    trades = []
    if portfolio is not None:
        # _aware: rows loaded from SQLite are naive, a trade made in this same
        # session is aware — sorting the raw column would raise TypeError.
        trades = sorted(
            (t for t in portfolio.trades if t.ticker == ticker),
            key=lambda t: service._aware(t.executed_at),
            reverse=True,
        )[:5]
    lines.append(f"Recent trades in {ticker}:")
    if not trades:
        lines.append("  (none)")
    for t in trades:
        note = f" — {t.note}" if t.note else ""
        lines.append(
            f"  {_day(t.executed_at, zone)} {t.side.value} {t.quantity:g} @ {t.price:,.2f}{note}"
        )

    mentions = [
        e
        for e in service.list_journal(session, account, limit=80)
        if _mentions(ticker, e.title) or _mentions(ticker, e.body)
    ][:5]
    lines.append(f"Recent journal mentions of {ticker}:")
    if not mentions:
        lines.append("  (none)")
    for e in mentions:
        head = f"{e.title}: " if e.title else ""
        lines.append(f"  {_day(e.created_at, zone)} [{e.kind}] {head}{_excerpt(e.body)}")
    return "\n".join(lines)


def _prompt(
    account: Account,
    snapshot: MarketSnapshot,
    context: str,
    horizon_sessions: int,
    today: str,
) -> str:
    weeks = horizon_sessions / 5
    market_ctx = _market_context()
    out = (
        f"Fund: {account.name}\n"
        f"Ticker: {snapshot.ticker}\n"
        f"Horizon: the next {horizon_sessions} trading sessions "
        f"(about {weeks:g} week{'s' if weeks != 1 else ''}) from {today}.\n\n"
        f"Market data:\n{snapshot.to_prompt()}"
    )
    if market_ctx:
        out += f"{market_ctx}\n"
    out += (
        f"\nThe fund's own view of {snapshot.ticker}:\n{context}\n\n"
        "Project where the price is likely to be at the end of the horizon, "
        "relative to the current price, and why. Return: direction (UP, DOWN "
        "or SIDEWAYS), confidence (0-1 probability the direction is right), "
        "expected_move_pct (your central estimate, signed, in percent), "
        "range_low_pct and range_high_pct (a plausible band around it), "
        "summary (one sentence), thesis (the why, 2-5 sentences grounded in "
        "the data above), drivers (2-5 short points), risks (2-4 short "
        "points), invalidation (what would prove the call wrong). "
        "Educational simulation — do not tell anyone to buy or sell."
    )
    return out


# --------------------------------------------------------------------------- #
# Model output → stored fields
# --------------------------------------------------------------------------- #
def _num(value, default: float) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _points(value, limit: int = 6) -> list[str]:
    if not isinstance(value, list):
        return []
    out = [_text(v, 200) for v in value]
    return [v for v in out if v][:limit]


def normalize(data: dict) -> dict:
    """Clamp and tidy the model's structured output. The schema fixes the
    shape; this fixes the values (a confidence given as 70 instead of 0.7, a
    band whose ends are swapped, an over-long thesis)."""
    direction = str(data.get("direction", "")).strip().upper()
    if direction not in DIRECTIONS:
        direction = "SIDEWAYS"
    conf = _num(data.get("confidence"), 0.5)
    if conf > 1.0:  # given in percent
        conf = conf / 100.0 if conf <= 100.0 else 1.0
    conf = max(0.0, min(1.0, conf))
    expected = _num(data.get("expected_move_pct"), 0.0)
    low = _num(data.get("range_low_pct"), expected)
    high = _num(data.get("range_high_pct"), expected)
    if low > high:
        low, high = high, low
    return {
        "direction": direction,
        "confidence": conf,
        "expected_move_pct": expected,
        "range_low_pct": low,
        "range_high_pct": high,
        "summary": _text(data.get("summary"), 300),
        "thesis": _text(data.get("thesis"), 2000),
        "drivers": _points(data.get("drivers")),
        "risks": _points(data.get("risks")),
        "invalidation": _text(data.get("invalidation"), 500),
    }


def render_body(p: dict) -> str:
    """The journal body: the whole call in plain text, readable on the
    journals page, in `stock-agent journal list` and in round_context."""
    lines = [p.get("summary") or f"{p['ticker']}: {p['direction']}"]
    lines += [
        "",
        f"Call: {p['direction']} · confidence {p['confidence']:.0%} · next "
        f"{p['horizon_sessions']} sessions · expected {p['expected_move_pct']:+.1f}% "
        f"(range {p['range_low_pct']:+.1f}% to {p['range_high_pct']:+.1f}%) "
        f"from {p['price_at']:,.2f}",
    ]
    if p.get("thesis"):
        lines += ["", f"Why: {p['thesis']}"]
    if p.get("drivers"):
        lines += ["", "Drivers:"] + [f"- {d}" for d in p["drivers"]]
    if p.get("risks"):
        lines += ["", "Risks:"] + [f"- {r}" for r in p["risks"]]
    if p.get("invalidation"):
        lines += ["", f"Wrong if: {p['invalidation']}"]
    return "\n".join(lines)


def _title(p: dict) -> str:
    return (
        f"Projection — {p['ticker']}: {p['direction']} over "
        f"{p['horizon_sessions']} sessions ({p['confidence']:.0%})"
    )


# --------------------------------------------------------------------------- #
# Make one
# --------------------------------------------------------------------------- #
def project(
    session: Session,
    account: Account,
    ticker: str,
    *,
    horizon_sessions: int = DEFAULT_HORIZON_SESSIONS,
    lookback_days: int = 120,
    config: Config | None = None,
) -> dict:
    """Ask Claude, from ``account``'s seat, where ``ticker`` is heading over the
    horizon and why; record the call in the account's journal; return it.

    Raises AIUnavailableError without a credential (the caller turns that into
    exit 1 / HTTP 400) and MarketDataError when the snapshot can't be built.
    """
    config = config or load_config()
    if not config.ai_enabled:
        raise AIUnavailableError(
            "Projections need ANTHROPIC_API_KEY (or CLAUDE_CODE_OAUTH_TOKEN with "
            "STOCK_AGENT_USE_OAUTH_TOKEN=1). Set it in your environment or .env."
        )
    try:
        import anthropic  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise AIUnavailableError("anthropic SDK not installed. Run: pip install -e .") from exc

    ticker = (ticker or "").strip().upper()
    if not ticker:
        raise ValueError("Ticker is required.")
    horizon_sessions = max(1, min(int(horizon_sessions), MAX_HORIZON_SESSIONS))

    folios = service.list_portfolios(session, account=account)
    portfolio = folios[0] if folios else None
    snapshot = build_snapshot(ticker, lookback_days=lookback_days)
    ticker = snapshot.ticker
    zone = config.tzinfo
    context = fund_context(session, account, portfolio, ticker, price=snapshot.price, zone=zone)
    today = datetime.now(timezone.utc).astimezone(zone).date().isoformat()
    prompt = _prompt(account, snapshot, context, horizon_sessions, today)

    client = build_client(config)
    # Same call shape as the trader's decision phase: stream (no HTTP timeout on
    # long generations), adaptive thinking, structured output; the system value
    # must come from system_prompt() so the OAuth path gets its identity block.
    with client.messages.stream(
        model=config.model,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=system_prompt(PROJECTION_SYSTEM, config),
        output_config={"format": {"type": "json_schema", "schema": PROJECTION_SCHEMA}},
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        message = stream.get_final_message()
    text = next((b.text for b in message.content if b.type == "text"), None)
    stop = getattr(message, "stop_reason", None)
    if text is None or (stop is not None and stop != "end_turn"):
        # No structured output (a refusal, or thinking spent the token budget).
        # Fail loudly — the route maps this to 502 — rather than journal a
        # made-up SIDEWAYS/50% call the fund would then read back as its own.
        raise RuntimeError(f"Claude returned no projection (stop_reason={stop or 'unknown'}).")
    fields = normalize(json.loads(text))

    pos = _position(portfolio, ticker)
    payload = {
        "ticker": ticker,
        "account": account.name,
        "portfolio": portfolio.name if portfolio else None,
        "price_at": snapshot.price,
        "currency": snapshot.currency,
        "horizon_sessions": horizon_sessions,
        "lookback_days": lookback_days,
        **fields,
        "position": {"quantity": pos.quantity, "avg_cost": pos.avg_cost} if pos else None,
        "model": config.model,
        "auth": auth_mode(config),
    }
    entry = service.add_journal_entry(
        session, account, render_body(payload), kind=KIND, title=_title(payload), payload=payload
    )
    return public_projection(entry)


# --------------------------------------------------------------------------- #
# Read them back
# --------------------------------------------------------------------------- #
def public_projection(entry: JournalEntry) -> dict:
    """The stored call as served to clients: the payload plus the entry's id,
    timestamp and the account's *current* name (accounts are renamable)."""
    p = dict(entry.payload or {})
    p["id"] = entry.id
    p["at"] = service._aware(entry.created_at).isoformat()
    if entry.account is not None:
        p["account"] = entry.account.name
    return p


def list_projections(
    session: Session,
    *,
    account_ids: list[int] | None = None,
    ticker: str | None = None,
    limit: int = 20,
    scan: int = 1000,
) -> list[JournalEntry]:
    """Projection entries, newest first. ``account_ids`` narrows to those
    accounts (None = every account); ``ticker`` to one symbol. The ticker
    filter reads the JSON payload in Python over at most ``scan`` rows —
    simple, dialect-independent, and plenty at this volume."""
    limit = max(1, int(limit))
    q = select(JournalEntry).where(JournalEntry.kind == KIND)
    if account_ids is not None:
        q = q.where(JournalEntry.account_id.in_(account_ids))
    q = q.order_by(JournalEntry.created_at.desc(), JournalEntry.id.desc())
    if not ticker:
        return list(session.scalars(q.limit(limit)))
    ticker = ticker.strip().upper()
    out: list[JournalEntry] = []
    for e in session.scalars(q.limit(scan)):
        if (e.payload or {}).get("ticker") == ticker:
            out.append(e)
            if len(out) >= limit:
                break
    return out


def progress(p: dict, price_now: float | None) -> dict:
    """How a call is doing *so far*: the move since it was made and whether
    the direction is holding (UP/DOWN by sign; SIDEWAYS by staying inside the
    projected band). A check-in, not a grade — the horizon may not have
    elapsed, and a right call can be under water on the way."""
    out: dict = {"price_now": None, "move_pct": None, "on_track": None}
    price_at = p.get("price_at")
    if price_now is None or not math.isfinite(price_now) or not price_at:
        return out
    move = (price_now - price_at) / price_at * 100
    direction = p.get("direction")
    if direction == "UP":
        on_track: bool | None = move > 0
    elif direction == "DOWN":
        on_track = move < 0
    elif direction == "SIDEWAYS":
        low, high = p.get("range_low_pct"), p.get("range_high_pct")
        on_track = (low <= move <= high) if low is not None and high is not None else None
    else:
        on_track = None
    return {"price_now": price_now, "move_pct": move, "on_track": on_track}

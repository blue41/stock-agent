"""Token usage and estimated cost of the AI trader's rounds.

Each round's record is stored on its journal entry (``payload["usage"]``), so
there is no extra table; ``usage_totals`` adds them up (CLI: ``ai-usage``).
Estimates are for tracking, not billing: the Anthropic Console is the bill.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import JournalEntry

log = logging.getLogger("stock_agent.usage")

# Anthropic first-party list prices, USD per million tokens, as published at
# https://platform.claude.com/docs/en/about-claude/pricing on 2026-11-30.
# Assumes standard speed and global inference: no batch discount, fast mode,
# data-residency multiplier or negotiated rate. A model missing from this table
# gets no estimate (est_usd = None) rather than a guessed one — add a row.
PRICES_PER_MTOK: dict[str, dict[str, float]] = {
    "claude-opus-5-5": {
        "input": 4.00, "output": 20.00,
        "cache_write_5m": 5.00, "cache_write_1h": 8.00, "cache_read": 0.20,
    },
    "claude-sonnet-5": {
        "input": 2.00, "output": 10.00,
        "cache_write_5m": 2.50, "cache_write_1h": 4.00, "cache_read": 0.20,
    },
    "claude-sonnet-5-5": {
        "input": 2.00, "output": 10.00,
        "cache_write_5m": 2.50, "cache_write_1h": 4.00, "cache_read": 0.10,
    },
}
# Web search is billed per search, on top of the tokens its results add.
WEB_SEARCH_USD_PER_1000 = 10.00

_COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "web_search_requests",
)


def _int(obj, name: str) -> int:
    value = getattr(obj, name, None)
    return value if isinstance(value, int) else 0


def call_usage(phase: str, model: str, response) -> dict:
    """One Messages response → its token counts and estimated USD."""
    usage = getattr(response, "usage", None)
    row = {
        "phase": phase,
        "model": model,
        "input_tokens": _int(usage, "input_tokens"),
        "output_tokens": _int(usage, "output_tokens"),
        "cache_read_input_tokens": _int(usage, "cache_read_input_tokens"),
        "cache_creation_input_tokens": _int(usage, "cache_creation_input_tokens"),
        "web_search_requests": _int(
            getattr(usage, "server_tool_use", None), "web_search_requests"
        ),
        "est_usd": None,
    }
    price = PRICES_PER_MTOK.get(model)
    if usage is None or price is None:
        return row
    # Cache writes cost more at the 1h TTL. Server tools add their own 5m
    # writes, so use the per-TTL breakdown; without one, assume the dearer 1h.
    breakdown = getattr(usage, "cache_creation", None)
    write_5m = _int(breakdown, "ephemeral_5m_input_tokens")
    write_1h = max(row["cache_creation_input_tokens"] - write_5m, 0)
    tokens_usd = (
        row["input_tokens"] * price["input"]
        + row["output_tokens"] * price["output"]
        + row["cache_read_input_tokens"] * price["cache_read"]
        + write_5m * price["cache_write_5m"]
        + write_1h * price["cache_write_1h"]
    ) / 1_000_000
    search_usd = row["web_search_requests"] * WEB_SEARCH_USD_PER_1000 / 1000
    row["est_usd"] = round(tokens_usd + search_usd, 6)
    return row


class RoundUsage:
    """Collects the calls of one round."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def add(self, phase: str, model: str, response) -> None:
        """Best-effort: accounting must never break a round."""
        try:
            self.calls.append(call_usage(phase, model, response))
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("could not record %s usage: %s", phase, exc)

    def summary(self, status: str) -> dict:
        """``status``: "ran", "skipped" (no calls, zero cost) or "failed"."""
        costs = [c["est_usd"] for c in self.calls]
        return {
            "status": status,
            "models": list(dict.fromkeys(c["model"] for c in self.calls)),
            **{k: sum(c[k] for c in self.calls) for k in _COUNTERS},
            # Unknown if any call is unpriced: a partial sum would read as cheap.
            "est_usd": None if None in costs else round(sum(costs), 6),
            "calls": list(self.calls),
        }


def usage_totals(
    session: Session, *, since: datetime | None = None, account_id: int | None = None
) -> dict:
    """Sum the usage recorded on AI round journal entries.

    ``since`` must be timezone-aware UTC. Rounds journaled before usage logging
    existed carry no record and are not counted.
    """
    query = select(JournalEntry.payload).where(JournalEntry.kind == "ai_round")
    if since is not None:
        query = query.where(JournalEntry.created_at >= since)
    if account_id is not None:
        query = query.where(JournalEntry.account_id == account_id)
    totals = {"rounds": 0, "ran": 0, "skipped": 0, "failed": 0, "unpriced_rounds": 0,
              **dict.fromkeys(_COUNTERS, 0), "est_usd": 0.0}
    for payload in session.scalars(query):
        record = (payload or {}).get("usage")
        if not record:
            continue
        totals["rounds"] += 1
        if record.get("status") in ("ran", "skipped", "failed"):
            totals[record["status"]] += 1
        for key in _COUNTERS:
            totals[key] += record.get(key) or 0
        if record.get("est_usd") is None:
            totals["unpriced_rounds"] += 1
        else:
            totals["est_usd"] += record["est_usd"]
    totals["est_usd"] = round(totals["est_usd"], 6)
    return totals

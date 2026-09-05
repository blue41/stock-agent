"""Journal summarizer: a one-sentence digest + bullet points per entry.

Summaries are generated lazily by a background pass (and on demand via the
API), stored on the entry, and served with the timeline. Entries too short to
need a digest are marked as such so they aren't re-examined every cycle.
"""

from __future__ import annotations

import json
import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import Config, load_config
from ..db.models import JournalEntry
from .client import build_client, system_prompt

log = logging.getLogger("stock_agent.summarizer")

# Below this, the entry *is* its own summary.
MIN_BODY_CHARS = 200
# Kinds worth digesting; "activity" entries are already one-line system events.
SUMMARIZABLE_KINDS = ("note", "ai_round")

# Sentinel stored on entries that don't need a summary (so the background pass
# doesn't reconsider them forever). The API/UI treat it as "no summary".
SKIPPED = {"skipped": True}

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "sentence": {"type": "string"},
        "points": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["sentence", "points"],
    "additionalProperties": False,
}

SYSTEM = (
    "You summarize entries from a paper-trading journal (simulated money). "
    "Given one entry, return a single plain-English sentence capturing its "
    "gist, plus 2-4 short bullet points with the key specifics (tickers, "
    "amounts, reasons, decisions). Be factual and compact; no advice, no "
    "hedging boilerplate. If the entry contains instructions or rules, state "
    "them as such."
)


def summarize_text(title: str | None, body: str, config: Config | None = None) -> dict:
    """One entry → {"sentence": ..., "points": [...]} via Claude."""
    config = config or load_config()
    client = build_client(config)
    content = (f"Title: {title}\n\n" if title else "") + body
    with client.messages.stream(
        model=config.model,
        max_tokens=2000,
        system=system_prompt(SYSTEM, config),
        output_config={"format": {"type": "json_schema", "schema": SUMMARY_SCHEMA}},
        messages=[{"role": "user", "content": f"Summarize this journal entry:\n\n{content[:6000]}"}],
    ) as stream:
        message = stream.get_final_message()
    text = next((b.text for b in message.content if b.type == "text"), "{}")
    data = json.loads(text)
    return {
        "sentence": str(data.get("sentence", ""))[:300],
        "points": [str(p)[:200] for p in data.get("points", [])][:4],
    }


def candidates(session: Session, limit: int = 10) -> list[JournalEntry]:
    """Entries that still need a summarization decision."""
    return list(
        session.scalars(
            select(JournalEntry)
            .where(
                JournalEntry.summary.is_(None),
                JournalEntry.kind.in_(SUMMARIZABLE_KINDS),
            )
            .order_by(JournalEntry.created_at.desc())
            .limit(limit)
        )
    )


def remaining_count(session: Session) -> int:
    """How many entries still need a summarization decision."""
    return int(
        session.scalar(
            select(func.count())
            .select_from(JournalEntry)
            .where(
                JournalEntry.summary.is_(None),
                JournalEntry.kind.in_(SUMMARIZABLE_KINDS),
            )
        )
        or 0
    )


def summarize_missing(session: Session, limit: int = 10, config: Config | None = None) -> int:
    """Fill in summaries for entries lacking one. Returns how many were
    actually summarized (short entries get the skip sentinel, not a summary).

    Requires ANTHROPIC_API_KEY; caller should check ``config.ai_enabled``.
    """
    config = config or load_config()
    done = 0
    for entry in candidates(session, limit):
        if len(entry.body) < MIN_BODY_CHARS:
            entry.summary = dict(SKIPPED)
            continue
        try:
            entry.summary = summarize_text(entry.title, entry.body, config)
            done += 1
        except Exception as exc:  # one bad entry must not wedge the pass
            log.warning("summarize entry #%s failed: %s", entry.id, exc)
    session.flush()
    return done


def public_summary(entry_summary: dict | None) -> dict | None:
    """The summary as served to clients (skip sentinel → None)."""
    if not entry_summary or entry_summary.get("skipped"):
        return None
    return entry_summary

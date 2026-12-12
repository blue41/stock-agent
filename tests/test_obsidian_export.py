"""ops/obsidian_export.py: pure pieces only (no network, no live vault, no transcripts).

Covers secret scrubbing and the final self-check, held / skipped round
classification, journal-body section extraction, the API page-coverage guard,
the scheduler-skip day filter, and note rendering (deterministic, five-section
shape, nothing secret-looking left in the output).
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

# ops/ is a script directory, not a package: obsidian_export.py is run as a script.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ops"))
import obsidian_export as ox  # noqa: E402

DAY = dt.date(2026, 12, 11)
FAKE_TOKEN = "sa_" + "Q7xk2" * 8
FAKE_KEY = "sk-ant-api03-" + "abc123XYZ" * 4


# --------------------------------------------------------------------------- #
# Scrubbing
# --------------------------------------------------------------------------- #
def test_scrub_redacts_every_secret_kind():
    raw = (f"curl -H 'Authorization: Bearer {FAKE_TOKEN}' x; key {FAKE_KEY}; "
           "gh ghp_" + "a1B2c3D4e5" * 3 + " and github_pat_" + "Z9y8X7w6" * 3 + "; "
           "api_key=hunter2 token: abc password=pw; mail ops.person@example.com; "
           "host 10.0.0.12 mac aa:bb:cc:dd:ee:ff; hex " + "deadbeef" * 5 + "; "
           "blob " + "Ab3dEf9hIj" * 5)
    out = ox.scrub(raw)
    for leaked in (FAKE_TOKEN, FAKE_KEY, "Bearer", "ghp_", "github_pat_", "hunter2",
                   "example.com", "10.0.0.12", "aa:bb:cc", "deadbeef", "Ab3dEf9hIj", "@"):
        assert leaked not in out, leaked
    assert "[redacted]" in out
    assert ox.secret_hits(out) == []


def test_scrub_keeps_prices_and_prose_readable():
    out = ox.scrub("OKTA SELL 9 @ 192.555 - profit protection fired; SPY -0.09 pct")
    assert out == "OKTA SELL 9 at 192.555 - profit protection fired; SPY -0.09 pct"


def test_scrub_leaves_lowercase_slugs_and_separators_alone():
    url = "reuters.com/markets/us/senate-passes-stopgap-funding-bill-to-avoid-shutdown"
    assert ox.scrub(url) == url
    assert ox.scrub("|---|---|---|---|---|---|") == "|---|---|---|---|---|---|"


def test_scrub_runs_before_truncation():
    # A token straddling the cut must still be redacted, never half-kept.
    line = ox.one_line("x" * 190 + " " + FAKE_TOKEN, cap=200)
    assert "sa_" not in line and "Q7xk2" not in line


def test_self_check_flags_unscrubbed_text():
    assert ox.secret_hits(f"leak {FAKE_TOKEN}")
    assert ox.secret_hits("someone@example.com")
    assert ox.secret_hits("Bearer abc")
    assert ox.secret_hits("plain note, 9 at 192.555") == []


# --------------------------------------------------------------------------- #
# Round classification
# --------------------------------------------------------------------------- #
def test_api_rows_decide_traded_and_journaled_first():
    assert ox.classify_round("anything at all", traded=True, journaled=True) == "traded"
    assert ox.classify_round("held, no trades", traded=False, journaled=True) == "journaled"


def test_held_lines():
    for line in ("Rocket AI Fund — TRADING ROUND (09:33 ET) — market open: held, no trades.",
                 "Cruise AI Fund, trading round at 09:41 ET (COMFORT profile). No trades.",
                 "No rule fires, so this round holds.",
                 "AI Fund · trading round 13:21 ET · Held, 0 trades."):
        assert ox.classify_round(line, False, False) == "held", line


def test_skip_lines():
    for line in ("skipped: retro already posted",
                 "The gate says SKIP: it is 16:21 ET.",
                 "Cruise AI Fund (COMFORT) skipped this round because the brief had posted."):
        assert ox.classify_round(line, False, False) == "skipped", line


def test_held_wins_over_a_passing_skip_mention_but_not_over_skipped_colon():
    assert ox.classify_round("Held, no trades; skipped the news search.", False, False) == "held"
    assert ox.classify_round("skipped: held over from the brief", False, False) == "skipped"


def test_no_verdict_is_unclassified_not_guessed():
    for line in ("**Cruise AI Fund** · TRADING ROUND · COMFORT · market open (13:41 ET)",
                 "Bold AI Fund · trading round · market open. Fund is $82,520.56", ""):
        assert ox.classify_round(line, False, False) == "unclassified", line


def test_first_line_strips_markdown():
    assert ox.first_line("\n\n**Bold AI Fund: held.**\nmore") == "Bold AI Fund: held."
    assert ox.first_line("- **AI Fund** held") == "AI Fund held"


def test_annotate_rounds_uses_the_round_window():
    t0 = dt.datetime(2026, 12, 11, 15, 2, 42, tzinfo=dt.timezone.utc)
    rounds = [{"task": "ai-trading-bold", "start": t0, "end": t0 + dt.timedelta(minutes=3),
               "models": [], "line": "Bold AI Fund, 10:02 ET trading round."},
              {"task": "ai-trading-bold", "start": t0 + dt.timedelta(minutes=20),
               "end": t0 + dt.timedelta(minutes=22), "models": [], "line": "held"}]
    trades = [{"executed_at": (t0 + dt.timedelta(seconds=18)).isoformat()}]
    out = ox.annotate_rounds(rounds, [], trades)
    assert [r["outcome"] for r in out] == ["traded", "held"]


# --------------------------------------------------------------------------- #
# Journal bodies, coverage, scheduler skips
# --------------------------------------------------------------------------- #
BODY = """Account: Bold AI Fund (AMBITIOUS)

TRADE
- OKTA SELL 9 @ 192.555

SUMMARY
The pre-committed trim filled and nothing else triggered.

POINT FORM
- OKTA SELL 9 of 28

TL;DR
- Trades: OKTA SELL 9
- Fund: about 82,240"""


def test_split_sections_pulls_summary_and_tldr_out_of_the_body():
    rest, sec = ox.split_sections(BODY)
    assert sec["SUMMARY"] == "The pre-committed trim filled and nothing else triggered."
    assert sec["TL;DR"].splitlines() == ["- Trades: OKTA SELL 9", "- Fund: about 82,240"]
    assert "TRADE\n- OKTA SELL 9 @ 192.555" in rest
    assert "SUMMARY" not in rest and "TL;DR" not in rest and "POINT FORM" not in rest


def test_trim_body_marks_truncation():
    text, cut = ox.trim_body("line\n" * 1000, cap=100)
    assert cut and len(text) <= 100
    assert ox.trim_body("short", cap=100) == ("short", False)


def test_full_page_that_does_not_reach_the_day_start_is_not_coverage():
    start, _ = ox.day_bounds(DAY)
    inside = [{"at": (start + dt.timedelta(hours=1)).isoformat()}] * 200
    assert not ox.covers_day(inside, "at", 200, start)
    older = inside[:-1] + [{"at": (start - dt.timedelta(days=1)).isoformat()}]
    assert ox.covers_day(older, "at", 200, start)
    assert ox.covers_day(inside[:5], "at", 200, start)  # short page = everything


def test_scheduler_skips_keep_only_the_day(tmp_path):
    def ms(y, m, d, h, mi):
        return int(dt.datetime(y, m, d, h, mi, tzinfo=ox.TZ).timestamp() * 1000)
    store = tmp_path / "a" / "b"
    store.mkdir(parents=True)
    (store / "scheduled-tasks.json").write_text(json.dumps({"recordedSkips": {
        "ai-trading-cruise": [{"at": ms(2026, 12, 10, 16, 21), "reason": "global_limit"},
                              {"at": ms(2026, 12, 11, 11, 20), "reason": "global_limit"}],
        "ai-trading-bold": [{"at": "garbage"}]}}))
    got = ox.scheduler_skips(DAY, str(tmp_path / "*" / "*" / "scheduled-tasks.json"))
    assert list(got) == ["ai-trading-cruise"]
    assert [(ox.hhmm(t), r) for t, r in got["ai-trading-cruise"]] == [("11:20", "global_limit")]


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def _bold_fixture():
    data = {
        "trades": [{"ticker": "OKTA", "side": "SELL", "quantity": 9.0,
                    "price": 192.55499267578125, "note": "profit protection | fired",
                    "executed_at": "2026-12-11T15:03:00.941645+00:00"}],
        "journal": [{"type": "journal", "kind": "note",
                     "title": "Bold AI Fund - OKTA SELL 9 - Dec 11 2026",
                     "body": BODY + f"\nposted with Bearer {FAKE_TOKEN} to ops@example.com",
                     "payload": None, "summary": None,
                     "at": "2026-12-11T15:03:14.875774+00:00"}],
    }
    t0 = dt.datetime(2026, 12, 11, 15, 2, 42, tzinfo=dt.timezone.utc)
    rounds = ox.annotate_rounds([
        {"task": "ai-trading-bold", "start": t0, "end": t0 + dt.timedelta(minutes=2),
         "models": ["claude-opus-5-5"], "line": "Bold AI Fund, 10:02 ET trading round."},
        {"task": "ai-trading-bold", "start": t0 + dt.timedelta(minutes=20),
         "end": t0 + dt.timedelta(minutes=21), "models": ["claude-opus-5-5"],
         "line": "Held, no trades."},
        {"task": "ai-trading-bold", "start": t0 + dt.timedelta(minutes=40),
         "end": t0 + dt.timedelta(minutes=41), "models": ["claude-opus-5-5"],
         "line": "skipped: retro window not yet reached"},
    ], data["journal"], data["trades"])
    skips = [(dt.datetime(2026, 12, 11, 11, 20, tzinfo=ox.TZ), "global_limit")]
    return data, {"rounds": rounds, "skips": skips, "error": None}


def test_render_note_shape_and_frontmatter():
    data, rounds = _bold_fixture()
    note = ox.render_note("Bold", DAY, data, rounds, {"stock-agent": True, "dev-day": False})
    head = note.split("---")[1]
    assert "type: trade-day" in head and "fund: Bold" in head and "date: 2026-12-11" in head
    assert "trades: 1" in head and "held: 1" in head and "skipped: 1" in head
    assert "journal_entries: 1" in head and "model: claude-opus-5-5" in head
    assert "est_usd" not in head  # only where the API provides it
    for section in ("## Trades", "## Rounds", "## Decisions and journal"):
        assert section in note
    assert "| 10:03 | OKTA | SELL | 9 | 192.555 | profit protection \\| fired |" in note
    assert "[[stock-agent]]" in note and "[[Dev 2026-12-11]]" not in note
    assert "traded 1 · journaled 0 · held 1 · skipped 1" in note
    assert "11:20 ET · did not run (global_limit)" in note
    assert "**Summary:** The pre-committed trim filled" in note
    assert note.rstrip().endswith(ox.SOURCE_LINE)
    assert ox.secret_hits(note) == []
    assert FAKE_TOKEN not in note and "example.com" not in note


def test_render_note_is_deterministic():
    data, rounds = _bold_fixture()
    links = {"stock-agent": True, "dev-day": True}
    assert ox.render_note("Bold", DAY, data, rounds, links) == \
        ox.render_note("Bold", DAY, data, rounds, links)


def test_render_empty_day_and_unavailable_rounds():
    empty = {"journal": [], "trades": []}
    note = ox.render_note("Rocket", DAY, empty, {"rounds": [], "skips": [], "error": None}, {})
    assert "No trades." in note and "No scheduled rounds ran." in note
    assert "No journal entries." in note and "trades: 0" in note
    na = ox.render_note("Rocket", DAY, empty,
                        {"rounds": [], "skips": [], "error": "transcripts unreadable"}, {})
    assert "Rounds: unavailable" in na and "held: unavailable" in na


def test_render_agentic_rounds_from_ai_round_entries():
    def entry(at, payload, title="AI trading round"):
        return {"type": "journal", "kind": "ai_round", "title": title, "body": "",
                "payload": payload, "summary": None, "at": at}
    journal = [
        entry("2026-12-11T14:38:00+00:00", {
            "summary": "No trades this round.", "skipped": False,
            "decisions": [{"action": "HOLD", "ticker": "SPY", "quantity": 0,
                           "rationale": "Core holding.", "executed": False}],
            "usage": {"status": "ran", "models": ["claude-opus-5-5"], "est_usd": 0.17361}}),
        entry("2026-12-11T15:00:00+00:00", {"summary": "Skipped (idle).", "skipped": True,
                                             "decisions": [], "usage": {"status": "skipped",
                                                                        "est_usd": 0}}),
        entry("2026-12-11T15:30:00+00:00", {"summary": "Round failed.", "decisions": [],
                                             "usage": {"status": "failed", "est_usd": 0.01}},
              title="AI trading round — failed"),
    ]
    note = ox.render_note("Agentic", DAY, {"journal": journal, "trades": []}, None, {})
    assert "rounds: 3" in note and "skipped: 1" in note and "est_usd: 0.1836" in note
    assert "ran 1 · skipped-idle 1 · failed 1" in note
    assert "  - HOLD SPY: Core holding." in note
    assert "journal_entries: 0" in note


def test_note_path_is_under_bots_projects_trading():
    path = ox.note_path("/vault", "AI Fund", DAY)
    assert path == "/vault/Bots/Projects/Trading/AI Fund/2026-12-11 AI Fund.md"

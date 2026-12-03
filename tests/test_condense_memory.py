"""ops/condense_memory.py must bring an over-cap memory file under the cap.

The Nov 10 bug: Rocket's file was 50,862 B against a 50,000 B cap, almost all of
it the always-kept level registry, so the age filter found nothing to drop and
the run "succeeded" with the file still over. These tests run main() against a
scratch file: memfile, the held-ticker lookup and the archive dir are stubbed, so
nothing touches the live memory files, the dashboard or the network.
"""

from __future__ import annotations

import datetime
import importlib.util
import sys
import types
from pathlib import Path

import pytest

OPS = Path(__file__).resolve().parents[1] / "ops"
CAP = 50_000          # the default fund cap; the trim tests run as a 50k fund (steady), not Rocket
FUND = "steady"
TODAY = datetime.date.today().isoformat()
LESSONS = "<!-- LESSONS LEARNED START -->\n- size starters small\n<!-- LESSONS LEARNED END -->"
NOTES = "<!-- OPERATING NOTES START -->\n- [%s] quote of record is the platform\n<!-- OPERATING NOTES END -->" % TODAY


def _bullet(ticker, sentences):
    middle = ". ".join("History item %d for %s with level 12.34 and journal id %d" % (i, ticker, i)
                       for i in range(sentences))
    return ("- %s — entered 2026-09-02 @ 10.00 (100 sh). %s. "
            "Now 100 sh: add 9.00, ceiling 15.00, reassess 7.50 CURRENT-%s." % (ticker, middle, ticker))


def _memory(sentences_per_bullet, narrative=()):
    registry = "\n".join(["Level registry (2 open names - AAA, BBB):",
                          _bullet("AAA", sentences_per_bullet),
                          _bullet("BBB", sentences_per_bullet),
                          "Last intraday status: no trades."])
    blocks = ["---\nname: scratch fund\n---", "Scratch fund header.", registry,
              *narrative, NOTES, LESSONS]
    return "\n\n".join(blocks) + "\n"


@pytest.fixture()
def condense(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("condense_memory_under_test", OPS / "condense_memory.py")
    cm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cm)
    path = tmp_path / "stock-agent-rocket-fund.md"
    fake_memfile = types.ModuleType("memfile")
    fake_memfile.resolve = lambda fund, verbose=True: (str(path), [])
    monkeypatch.setitem(sys.modules, "memfile", fake_memfile)
    monkeypatch.delitem(sys.modules, "memwrite", raising=False)
    monkeypatch.setattr(cm, "held_tickers", lambda portfolio: {"AAA", "BBB"})
    monkeypatch.setattr(cm, "ARCHIVE", str(tmp_path / "archive"))

    def run(text, *extra):
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["condense_memory.py", FUND, "--days", "3",
                                          "--per-ticker", "1", *extra])
        cm.main()
        return path.read_text(encoding="utf-8")

    return run, path, tmp_path


def test_fund_caps_rocket_100k_others_50k():
    spec = importlib.util.spec_from_file_location("memwrite_under_test", OPS / "memwrite.py")
    mw = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(OPS))
    try:
        spec.loader.exec_module(mw)
    finally:
        sys.path.remove(str(OPS))
    assert mw.cap_for("rocket") == 100_000
    assert {mw.cap_for(f) for f in ("ai", "steady", "cruise", "bold")} == {CAP}


def test_over_cap_file_with_nothing_old_to_drop_ends_under_the_cap(condense):
    """The Nov 10 case: over the cap, all of it registry, no stale narrative."""
    run, path, tmp = condense
    src = _memory(sentences_per_bullet=500)
    assert len(src.encode()) > CAP

    out = run(src, "--apply")

    assert len(out.encode()) <= CAP
    assert path.stat().st_size <= CAP
    # what must survive a registry trim: opening, newest levels, lessons, notes
    for t in ("AAA", "BBB"):
        assert "- %s — entered 2026-09-02 @ 10.00 (100 sh)." % t in out
        assert "CURRENT-%s." % t in out
    assert "older history trimmed" in out
    assert LESSONS in out and NOTES in out
    assert "Last intraday status: no trades." in out
    # the untouched original is archived
    archived = list((tmp / "archive").glob("*-full-*.md"))
    assert len(archived) == 1 and archived[0].read_text(encoding="utf-8") == src


def test_narrative_goes_before_any_registry_line_is_touched(condense):
    run, _path, _tmp = condense
    recent = tuple("Retro - %s: note %d %s" % (TODAY, i, "x" * 900) for i in range(4))
    src = _memory(sentences_per_bullet=380, narrative=recent)
    registry_before = src.split("\n\n")[2]
    assert len(src.encode()) > CAP

    out = run(src, "--apply")

    assert len(out.encode()) <= CAP
    assert registry_before in out                 # registry byte-identical
    assert "older history trimmed" not in out
    assert LESSONS in out and NOTES in out


def test_under_cap_file_is_not_trimmed_and_dry_run_writes_nothing(condense):
    run, path, tmp = condense
    src = _memory(sentences_per_bullet=20)
    assert run(src) == src                        # dry run: byte-identical
    assert not (tmp / "archive").exists()

    out = run(src, "--apply")
    assert src.split("\n\n")[2] in out and "older history trimmed" not in out


def test_unreachable_cap_fails_loudly_and_leaves_the_file_alone(condense):
    run, path, _tmp = condense
    src = _memory(sentences_per_bullet=500)
    with pytest.raises(SystemExit) as exc:
        run(src, "--apply", "--max-bytes", "200")
    assert "STILL OVER CAP" in str(exc.value)
    assert path.read_text(encoding="utf-8") == src


def test_second_run_the_same_day_keeps_the_first_full_archive(condense):
    run, _path, tmp = condense
    src = _memory(sentences_per_bullet=500)
    once = run(src, "--apply")
    run(once, "--apply")
    archives = sorted((tmp / "archive").glob("*-full-*.md"), key=lambda p: len(p.name))
    assert len(archives) == 2
    assert archives[0].read_text(encoding="utf-8") == src

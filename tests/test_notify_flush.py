"""Batched LINE notifications: the spool (ops/notify.py) and the one push per
slot (ops/notify_flush.py).

Nothing leaves the machine. `_attempt` is stubbed in every test that reaches
the transport, the spool lives in tmp_path, and the live notify_config.json is
never read back or rewritten. notify.py no longer sends email at all (Mail.app
dropped 2026-11-04), so an alert that fires is merely queued for the session -
the fixture clears that queue instead of stubbing a transport.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

# ops/ is a script directory, not a package: these are run as scripts.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ops"))
import notify  # noqa: E402
import notify_flush  # noqa: E402

# Relative to today: flush() prunes spool days older than SPOOL_KEEP_DAYS, so a
# fixed date silently turns every flush test into a pruned-spool test.
_TODAY = datetime.now(ZoneInfo(notify.MARKET_TZ))
DATE = (_TODAY - timedelta(days=1)).strftime("%Y-%m-%d")
PREV_DATE = (_TODAY - timedelta(days=2)).strftime("%Y-%m-%d")


def payload(kind, zh="身體", **kw):
    p = {"kind": kind, "subject_en": kind, "body_en": "en", "body_zh": zh}
    p.update(kw)
    return p


@pytest.fixture
def spool(tmp_path, monkeypatch):
    """Batching on, spool in tmp_path, no transport, no email, fixed ET date."""
    root = tmp_path / "spool"
    monkeypatch.setenv("NOTIFY_SPOOL_DIR", str(root))
    monkeypatch.setattr(notify, "_BATCH", {"enabled": True})
    monkeypatch.setattr(notify, "WEBHOOK_ON", True)
    monkeypatch.setattr(notify, "market_date", lambda: DATE)
    monkeypatch.setattr(notify, "_RESULTS_PATH", str(tmp_path / "notify_results.jsonl"))
    monkeypatch.setattr(notify, "_ALERT_STATE_PATH", str(tmp_path / "alert_state.json"))
    monkeypatch.setattr(notify, "_PENDING_EMAILS", [])
    return root


@pytest.fixture
def sent(monkeypatch):
    """Capture every payload that would reach the bot; never POST."""
    seen: list[dict] = []
    monkeypatch.setattr(notify, "_attempt",
                        lambda url, key, p: (seen.append(p), (True, "sent (HTTP 200)", None))[1])
    return seen


# --------------------------------------------------------------------------- #
# spool routing: which kinds batch, which push now
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kind, slot", [("brief", "pre"), ("wrap", "post"), ("retro", "post")])
def test_batched_kinds_are_spooled_by_date_slot_fund_and_kind(spool, sent, kind, slot):
    result = notify.dispatch_webhook("bold", payload(kind, zh="block"))

    assert result.startswith("SPOOLED (%s slot" % slot)
    assert sent == []                                   # nothing pushed
    f = spool / DATE / slot / ("bold.%s.zh.txt" % kind)
    assert f.read_text(encoding="utf-8") == "block"


def test_a_trade_still_goes_out_immediately(spool, sent):
    result = notify.dispatch_webhook("ai", payload("trade", zh="META BUY 3"))

    assert result.startswith("sent (HTTP 200)")
    assert sent == [{"target": "group", "message": "META BUY 3"}]
    assert not (spool / DATE).exists()                  # nothing spooled


def test_without_the_batch_block_every_kind_pushes_as_before(spool, sent, monkeypatch):
    monkeypatch.setattr(notify, "_BATCH", {})
    assert notify.dispatch_webhook("ai", payload("wrap", zh="x")).startswith("sent (HTTP 200)")
    assert sent == [{"target": "group", "message": "x"}]


def test_respooling_the_same_round_rewrites_one_file(spool, sent):
    notify.dispatch_webhook("ai", payload("wrap", zh="first"))
    notify.dispatch_webhook("ai", payload("wrap", zh="second"))

    slot_dir = spool / DATE / "post"
    assert [p.name for p in sorted(slot_dir.iterdir())] == ["ai.wrap.zh.txt"]
    assert (slot_dir / "ai.wrap.zh.txt").read_text(encoding="utf-8") == "second"


def test_a_wrap_and_a_retro_from_one_fund_both_survive(spool, sent):
    notify.dispatch_webhook("ai", payload("wrap", zh="the wrap"))
    notify.dispatch_webhook("ai", payload("retro", zh="the retro"))

    slot_dir = spool / DATE / "post"
    assert sorted(p.name for p in slot_dir.iterdir()) == ["ai.retro.zh.txt", "ai.wrap.zh.txt"]


def test_an_unknown_fund_key_is_pushed_rather_than_spooled_where_it_would_be_lost(spool, sent):
    assert notify.dispatch_webhook("ghost", payload("wrap", zh="x")).startswith("sent (HTTP 200)")
    assert sent == [{"target": "group", "message": "x"}]
    assert not (spool / DATE).exists()


def test_dry_mode_spools_nothing_and_sends_nothing(spool, sent):
    result = notify.dispatch_webhook("ai", payload("wrap"), mode="dry")

    assert result.startswith("DRY RUN") and "would spool" in result
    assert sent == [] and not (spool / DATE).exists()


def test_a_disabled_webhook_is_skipped_not_spooled(spool, sent, monkeypatch):
    monkeypatch.setattr(notify, "WEBHOOK_ON", False)
    assert "SKIPPED" in notify.dispatch_webhook("ai", payload("wrap"))
    assert sent == [] and not (spool / DATE).exists()


def test_an_empty_chinese_body_takes_the_old_path(spool, sent):
    """There is nothing to batch, so send_webhook's own behaviour stands - the
    spool never gets an empty block the flush would have to skip."""
    notify.dispatch_webhook("ai", payload("wrap", zh="  "))
    assert not (spool / DATE).exists()
    assert sent == [{"target": "group", "message": "  "}]

    notify.dispatch_webhook("ai", payload("wrap", zh=""))
    assert sent[-1] == {"target": "group"}              # nothing to say, nothing said


def test_a_spool_fault_falls_back_to_pushing(spool, sent, monkeypatch):
    monkeypatch.setattr(notify, "spool_webhook",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("read-only fs")))
    result = notify.dispatch_webhook("ai", payload("wrap", zh="x"))

    assert "SPOOL FAILED" in result and "sent (HTTP 200)" in result
    assert sent == [{"target": "group", "message": "x"}]


# --------------------------------------------------------------------------- #
# the late rule: an item that misses its flush is sent, never dropped
# --------------------------------------------------------------------------- #
def test_an_item_arriving_after_the_flush_is_sent_directly(spool, sent):
    code, _ = notify_flush.flush("post", DATE, root=str(spool))      # claims the marker
    assert code == 0

    result = notify.dispatch_webhook("rocket", payload("retro", zh="late retro"))

    assert result.startswith("LATE (post slot already flushed)")
    assert sent == [{"target": "group", "message": "late retro"}]
    assert not (spool / DATE / "post" / "rocket.retro.zh.txt").exists()


def test_the_pre_marker_does_not_make_post_items_late(spool, sent):
    notify_flush.flush("pre", DATE, root=str(spool))
    assert notify.dispatch_webhook("ai", payload("wrap", zh="x")).startswith("SPOOLED")


# --------------------------------------------------------------------------- #
# the flush: order, one push, the marker, empty, dry run
# --------------------------------------------------------------------------- #
def _spool_fleet(spool, funds=("rocket", "ai", "cruise"), kinds=("retro", "wrap")):
    for fund in funds:
        for kind in kinds:
            notify.spool_webhook(fund, "%s %s body" % (fund, kind), kind,
                                 date=DATE, root=str(spool))


def test_the_flush_sends_one_push_in_fleet_order_wrap_before_retro(spool, sent):
    _spool_fleet(spool)

    code, lines = notify_flush.flush("post", DATE, root=str(spool))

    assert code == 0
    assert len(sent) == 1                                # ONE push for the whole slot
    text = sent[0]["message"]
    assert "收盤總結 %s · 3 檔基金" % DATE in text.splitlines()[0]
    headers = [ln for ln in text.splitlines() if ln.startswith("── ")]
    assert headers == ["── AI Fund · 收盤 ──", "── AI Fund · 覆盤 ──",
                       "── Cruise AI Fund · 收盤 ──", "── Cruise AI Fund · 覆盤 ──",
                       "── Rocket AI Fund · 收盤 ──", "── Rocket AI Fund · 覆盤 ──"]
    for fund in ("ai", "cruise", "rocket"):
        assert "%s wrap body" % fund in text and "%s retro body" % fund in text
    assert any("3 funds" in ln for ln in lines)


def test_the_marker_prevents_a_second_post(spool, sent):
    _spool_fleet(spool, funds=("ai",), kinds=("wrap",))

    first_code, _ = notify_flush.flush("post", DATE, root=str(spool))
    second_code, second_lines = notify_flush.flush("post", DATE, root=str(spool))

    assert (first_code, second_code) == (0, 0)
    assert len(sent) == 1                                # the rerun sent nothing
    assert any("ALREADY SENT" in ln for ln in second_lines)


def test_an_empty_slot_sends_nothing_and_exits_zero(spool, sent):
    code, lines = notify_flush.flush("post", DATE, root=str(spool))

    assert code == 0 and sent == []
    assert any("EMPTY" in ln for ln in lines)
    marker = Path(notify.sent_marker("post", DATE, str(spool)))
    assert json.loads(marker.read_text())["outcome"] == "empty"


def test_the_marker_records_the_outcome(spool, sent):
    _spool_fleet(spool, funds=("ai",), kinds=("wrap",))
    notify_flush.flush("post", DATE, root=str(spool))

    rec = json.loads(Path(notify.sent_marker("post", DATE, str(spool))).read_text())
    assert rec["outcome"] == "sent" and rec["funds"] == ["ai"]
    assert rec["items"] == ["ai/wrap"] and rec["bubbles"] == [len(sent[0]["message"])]


def test_a_failed_send_is_recorded_and_exits_nonzero(spool, monkeypatch):
    monkeypatch.setattr(notify, "_attempt",
                        lambda *a: (False, "HTTP Error 400: Bad Request", "ERR_NGROK_8012"))
    _spool_fleet(spool, funds=("ai",), kinds=("wrap",))

    code, lines = notify_flush.flush("post", DATE, root=str(spool))

    assert code == 1
    assert any("NOT DELIVERED" in ln for ln in lines)
    rec = json.loads(Path(notify.sent_marker("post", DATE, str(spool))).read_text())
    assert rec["outcome"] == "failed" and rec["fault"] == "8012"


def test_the_flush_logs_one_line_to_notify_results(spool, sent):
    _spool_fleet(spool, funds=("ai",), kinds=("wrap",))
    notify_flush.flush("post", DATE, root=str(spool))

    recs = [json.loads(ln) for ln in Path(notify._RESULTS_PATH).read_text().splitlines()]
    assert len(recs) == 1
    assert recs[0]["fund"] == "_fleet" and recs[0]["kind"] == "post"


def test_dry_run_never_sends_and_writes_no_marker(spool, tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "send_to_line",
                        lambda *a, **k: pytest.fail("a dry run must not send"))
    _spool_fleet(spool)
    out = tmp_path / "dry.txt"

    code, lines = notify_flush.flush("post", DATE, root=str(spool), dry_run=str(out))

    assert code == 0
    assert not Path(notify.sent_marker("post", DATE, str(spool))).exists()
    body = out.read_text(encoding="utf-8")
    assert "DRY RUN" in body and "ai wrap body" in body and "=== bubble 1/1" in body
    assert any("bubbles: 1" in ln for ln in lines)


def test_dry_run_on_an_empty_slot_reports_nothing_to_send(spool, tmp_path):
    out = tmp_path / "dry.txt"
    code, _ = notify_flush.flush("pre", DATE, root=str(spool), dry_run=str(out))
    assert code == 0
    assert "items: 0 (none)" in out.read_text(encoding="utf-8")
    assert not Path(notify.sent_marker("pre", DATE, str(spool))).exists()


def test_a_stray_file_in_the_spool_is_ignored(spool, sent):
    d = spool / DATE / "post"
    d.mkdir(parents=True)
    (d / "ai.wrap.zh.txt").write_text("real", encoding="utf-8")
    (d / "notes.txt").write_text("not a spool file", encoding="utf-8")
    (d / "ghost.wrap.zh.txt").write_text("unknown fund", encoding="utf-8")
    (d / "ai.wrap.en.txt").write_text("other language", encoding="utf-8")

    notify_flush.flush("post", DATE, root=str(spool))

    text = sent[0]["message"]
    assert "real" in text
    for stray in ("not a spool file", "unknown fund", "other language"):
        assert stray not in text


def test_only_the_asked_for_date_is_flushed(spool, sent):
    notify.spool_webhook("ai", "yesterday", "wrap", date=PREV_DATE, root=str(spool))
    notify.spool_webhook("ai", "today", "wrap", date=DATE, root=str(spool))

    notify_flush.flush("post", DATE, root=str(spool))
    assert "today" in sent[0]["message"] and "yesterday" not in sent[0]["message"]


# --------------------------------------------------------------------------- #
# bubbles: one push, up to 5 parts, split on line boundaries
# --------------------------------------------------------------------------- #
def test_a_12300_char_post_slot_splits_into_three_bubbles(spool, sent):
    """The measured post-market shape: 4 funds x (wrap ~1430 + retro ~1654)."""
    for fund in ("ai", "cruise", "bold", "rocket"):
        notify.spool_webhook(fund, "\n".join(["wrap line %d" % i for i in range(100)])[:1430],
                             "wrap", date=DATE, root=str(spool))
        notify.spool_webhook(fund, "\n".join(["retro line %d" % i for i in range(120)])[:1654],
                             "retro", date=DATE, root=str(spool))

    code, lines = notify_flush.flush("post", DATE, root=str(spool))

    assert code == 0
    assert len(sent) == 1                               # still ONE API call
    bubbles = sent[0]["messages"]
    assert len(bubbles) == 3
    assert all(len(b) <= notify.LINE_MAX_BUBBLE_CHARS for b in bubbles)
    assert sum(len(b) for b in bubbles) + len(bubbles) - 1 > 12000
    assert any("3 bubble(s)" in ln for ln in lines)


def test_one_bubble_serialises_as_message_so_the_trade_path_is_unchanged(spool, sent):
    notify.send_to_line(["only one"])
    assert sent == [{"target": "group", "message": "only one"}]


def test_split_never_cuts_a_line_that_fits(spool):
    text = "\n".join("line %d %s" % (i, "y" * 300) for i in range(60))
    bubbles = notify.split_bubbles(text)
    assert len(bubbles) == 4
    assert "\n".join(bubbles) == text                   # nothing lost, nothing duplicated
    assert all(len(b) <= notify.LINE_MAX_BUBBLE_CHARS for b in bubbles)


def test_a_single_line_longer_than_the_cap_is_hard_split(spool):
    bubbles = notify.split_bubbles("z" * 12300)
    assert [len(b) for b in bubbles] == [5000, 5000, 2300]


def test_beyond_five_bubbles_the_fifth_is_truncated(spool):
    bubbles = notify.split_bubbles("\n".join(["q" * 4500] * 8))
    assert len(bubbles) == notify.LINE_MAX_BUBBLES
    assert bubbles[-1].endswith(notify.TRUNCATION_NOTE)
    assert len(bubbles[-1]) <= notify.LINE_MAX_BUBBLE_CHARS


def test_a_short_message_round_trips_unchanged(spool):
    text = "Account: AI Fund\n\n收盤總結\n  indented\n"
    assert notify.split_bubbles(text) == [text]


# --------------------------------------------------------------------------- #
# the flush also resends failed English emails through gog (2026-11-15)
# --------------------------------------------------------------------------- #
@pytest.fixture
def gog(monkeypatch):
    """Stub `gog gmail send`; returns the list of calls. No mail can leave."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        import subprocess as sp
        calls.append(cmd)
        return sp.CompletedProcess(cmd, 0, '{"id": "18fabc"}', "")

    monkeypatch.setattr(notify.subprocess, "run", fake_run)
    monkeypatch.setattr(notify, "gog_bin", lambda: "/opt/homebrew/bin/gog")
    monkeypatch.setattr(notify, "_CFG", {"email_from": "en@example.com"})
    return calls


def _spool_failed_email(spool, eid="ai.brief.en.20261103T090611"):
    d = spool / DATE / "email"
    d.mkdir(parents=True, exist_ok=True)
    path = d / (eid + ".json")
    path.write_text(json.dumps({"id": eid, "channel": "email-en", "to": "en@example.com",
                                "subject": "AI Fund - Pre-Market Brief", "body": "brief"}))
    notify.record_send(eid, "fail", error="Gmail send_message server error")
    return path


def test_the_flush_resends_a_failed_email_after_the_line_push(spool, sent, gog, monkeypatch, capsys):
    _spool_fleet(spool, funds=("ai",), kinds=("brief",))
    path = _spool_failed_email(spool)
    monkeypatch.setattr(sys, "argv", ["notify_flush.py", "pre", "--date", DATE])

    with pytest.raises(SystemExit) as exc:
        notify_flush.main()

    assert exc.value.code == 0
    assert len(sent) == 1                                 # the LINE digest went out
    assert len(gog) == 1 and not path.exists()            # and the email was resent
    out = capsys.readouterr().out
    assert "EMAIL RESEND (gog fallback):" in out
    recs = [json.loads(ln) for ln in Path(notify._RESULTS_PATH).read_text().splitlines()]
    assert recs[-1]["transport"] == "gog_cli" and recs[-1]["outcome"] == "ok"


def test_the_email_resend_runs_even_when_the_slot_was_already_flushed(spool, sent, gog, monkeypatch):
    notify_flush.flush("pre", DATE, root=str(spool))       # claims the marker (EMPTY)
    path = _spool_failed_email(spool)
    monkeypatch.setattr(sys, "argv", ["notify_flush.py", "pre", "--date", DATE])

    with pytest.raises(SystemExit) as exc:
        notify_flush.main()

    assert exc.value.code == 0 and len(gog) == 1 and not path.exists()


def test_a_dry_run_flush_resends_no_email(spool, sent, gog, tmp_path, monkeypatch):
    path = _spool_failed_email(spool)
    out_file = tmp_path / "dry.txt"
    monkeypatch.setattr(sys, "argv", ["notify_flush.py", "pre", "--date", DATE,
                                      "--dry-run", str(out_file)])

    with pytest.raises(SystemExit):
        notify_flush.main()

    assert gog == [] and path.exists()


def test_a_failed_email_resend_makes_the_flush_exit_nonzero(spool, sent, monkeypatch):
    def failing_run(cmd, **kw):
        import subprocess as sp
        return sp.CompletedProcess(cmd, 1, "", "gog: token expired")
    monkeypatch.setattr(notify.subprocess, "run", failing_run)
    monkeypatch.setattr(notify, "gog_bin", lambda: "/opt/homebrew/bin/gog")
    monkeypatch.setattr(notify, "_CFG", {"email_from": "en@example.com"})
    path = _spool_failed_email(spool)
    monkeypatch.setattr(sys, "argv", ["notify_flush.py", "pre", "--date", DATE])

    with pytest.raises(SystemExit) as exc:
        notify_flush.main()

    assert exc.value.code == 1 and path.exists()

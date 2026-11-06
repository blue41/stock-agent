"""Trade notifications for the in-app AI rounds (web.app._notify_round).

ops/notify.py is never run: subprocess.run is monkeypatched and the payload is
read inside the fake, so no email or LINE message can leave the machine. The
daemon-thread wrapper is tested with _notify_round itself stubbed, for the same
reason — a real thread can outlive the monkeypatch.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from stock_agent.web import app as web

ROUND = {
    "summary": "Trimmed the loser, added on the breakout.",
    "decisions": [
        {"action": "BUY", "ticker": "META", "quantity": 3, "rationale": "breakout on volume",
         "executed": True, "price": 712.4},
        {"action": "SELL", "ticker": "AAPL", "quantity": 10, "rationale": "thesis broke",
         "executed": False, "queued": True},
        {"action": "HOLD", "ticker": "NVDA", "quantity": 0, "rationale": "still working",
         "executed": False},
    ],
}
HELD = {"summary": "Nothing to do.", "decisions": [ROUND["decisions"][2]]}


@pytest.fixture()
def runs(monkeypatch):
    """Capture (argv, kwargs, payload) per subprocess.run, never launching one."""
    seen: list[dict] = []

    def fake_run(cmd, **kw):
        seen.append({"cmd": cmd, "kw": kw, "payload": json.load(open(cmd[-1]))})
        os.unlink(cmd[-1])  # notify.py owns the payload file and deletes it
        return subprocess.CompletedProcess(cmd, 0, "NOTIFY RESULTS", "")

    monkeypatch.setattr(web.subprocess, "run", fake_run)
    return seen


def test_executed_and_queued_round_notifies_like_the_desktop_rounds(runs):
    web._notify_round("ai", ROUND)

    assert len(runs) == 1
    cmd, kw, p = runs[0]["cmd"], runs[0]["kw"], runs[0]["payload"]
    assert cmd[1].endswith("ops/notify.py") and cmd[2] == "ai"
    assert kw["timeout"] == web._NOTIFY_TIMEOUT      # a round never waits forever

    assert p["kind"] == "trade"                      # email-ja is trades-only
    assert p["subject_en"] == "AI Fund trade — META BUY, AAPL SELL"
    assert p["subject_ja"] == "AIファンド 取引 — META BUY, AAPL SELL"
    assert set(p) == {"kind", "subject_en", "body_en", "subject_ja", "body_ja", "body_zh"}

    body = p["body_en"]
    assert body.startswith("Account: AI Fund\nAI Fund trade — META BUY, AAPL SELL")
    assert "META BUY 3 shares @ 712.40" in body     # ticker, side, qty, fill price
    assert "AAPL SELL 10 shares — queued for the open" in body
    assert "breakout on volume" in body and "thesis broke" in body
    assert ROUND["summary"] in body
    assert "NVDA" not in body                       # a HOLD is journal material, not a notice

    for other in (p["body_ja"], p["body_zh"]):      # same fills, localized headers
        assert "META BUY 3" in other and "AAPL SELL 10" in other
        assert "breakout on volume" in other        # rationale stays as written


def test_hold_only_round_sends_nothing(runs):
    web._notify_round("ai", HELD)
    assert runs == []


def test_unknown_fund_key_sends_nothing(runs):
    web._notify_round(None, ROUND)
    assert runs == []


@pytest.mark.parametrize(
    "outcome",
    [
        lambda cmd, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, 1)),
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "notify blew up"),
    ],
)
def test_notification_failure_never_reaches_the_round(monkeypatch, outcome):
    monkeypatch.setattr(web.subprocess, "run", outcome)
    web._notify_round("ai", ROUND)        # must return, not raise


def test_rounds_do_not_wait_on_the_notification(monkeypatch):
    """The call sites hand off to a daemon thread; _notify_round itself is stubbed
    here so no real notify.py can run from a thread outliving this test."""
    done = []
    monkeypatch.setattr(web, "_notify_round", lambda key, result: done.append(key))
    web._notify_round_bg("steady", ROUND)
    for _ in range(100):
        if done:
            break
        __import__("time").sleep(0.01)
    assert done == ["steady"]


def test_the_in_app_round_forces_the_gog_email_transport(runs):
    """This process has no Claude session, so notify.py's default "session"
    transport would compose the emails and never send them. Forced for THIS
    subprocess only - a desktop session running notify.py keeps the default."""
    web._notify_round("ai", ROUND)

    env = runs[0]["kw"]["env"]
    assert env["NOTIFY_EMAIL_TRANSPORT"] == "gog"
    # The rest of the environment is inherited, not replaced: gog finds its
    # config and keyring through HOME/PATH.
    assert env["PATH"] == os.environ["PATH"] and env["HOME"] == os.environ["HOME"]
    assert "NOTIFY_EMAIL_TRANSPORT" not in os.environ      # this process is untouched


def test_agentic_is_a_known_notify_fund_key(runs):
    """Agentic trades in-app only (no Claude scheduled prompt), so without a fund
    key its rounds were skipped with "account has no notify fund key"."""
    assert web._scorecard_key("Agentic AI Native Trader") == "agentic"
    assert web._scorecard_key("Agentic AI Native Fund") == "agentic"

    web._notify_round("agentic", ROUND)
    assert len(runs) == 1
    assert runs[0]["cmd"][2] == "agentic"
    assert runs[0]["payload"]["subject_en"].startswith("Agentic AI Native Fund trade")

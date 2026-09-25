"""ops/notify.py transport: fault diagnosis, ngrok URL self-heal, alert dedup.

No network and no Mail: urlopen, _attempt and send_mail are stubbed, and every
path the module writes to is redirected into tmp_path so the live
notify_config.json is never read back or rewritten.
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

# ops/ is a script directory, not a package: notify.py is run as a script.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ops"))
import notify  # noqa: E402

STALE = "https://old-host.ngrok-free.app/send"
LIVE = "https://new-host.ngrok-free.app"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "notify_config.json"
    path.write_text(json.dumps({"webhook_zh": {"url": STALE, "api_key": "k"}}))
    monkeypatch.setattr(notify, "_CFG_PATH", str(path))
    monkeypatch.setattr(notify, "_ALERT_STATE_PATH", str(tmp_path / "alert_state.json"))
    monkeypatch.setattr(notify, "WEBHOOK_URL", STALE)
    return path


def _tunnels(monkeypatch, tunnels):
    """Stub the ngrok agent's local API to report `tunnels`."""
    body = json.dumps({"tunnels": tunnels}).encode()
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(body))


def _tunnel(public_url=LIVE, addr="http://localhost:3000", proto="https"):
    return {"proto": proto, "public_url": public_url, "config": {"addr": addr}}


# --------------------------------------------------------------------------- #
# _diagnose: the response BODY decides the fault, never the HTTP status
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw, body, fault",
    [
        ("HTTP Error 400: Bad Request", "... ERR_NGROK_8012 ...", "8012"),
        ("HTTP Error 404: Not Found", "... ERR_NGROK_3200 ...", "3200"),
        ("HTTP Error 502: Bad Gateway", "ERR_NGROK_6024", "ngrok_other"),
        ("HTTP Error 502: Bad Gateway",
         '{"lineStatus": 429, "lineMessage": "You have reached your monthly limit."}',
         "line_quota"),
        ("HTTP Error 502: Bad Gateway",
         '{"lineStatus": 400, "lineMessage": "Invalid reply token"}', "line_api_error"),
        ("HTTP Error 400: Bad Request", '{"error": "message is required"}', "payload_400"),
        ("<urlopen error [Errno 61] Connection refused>", "", "unreachable"),
    ],
)
def test_diagnose_classifies_by_body(raw, body, fault):
    got, text = notify._diagnose(raw, body, STALE, "/cfg")
    assert got == fault
    assert text.startswith("NOT DELIVERED")


def test_diagnose_8012_warns_not_to_touch_the_url():
    """400 + 8012 means the URL is right and the bot is down — the one case
    where re-pointing the URL is exactly the wrong fix."""
    _, text = notify._diagnose("HTTP Error 400", "ERR_NGROK_8012", STALE, "/cfg")
    assert "Do NOT change the URL" in text


# --------------------------------------------------------------------------- #
# resync_ngrok_url: re-point only when exactly one tunnel is unambiguous
# --------------------------------------------------------------------------- #
def test_resync_rewrites_config_to_the_single_live_tunnel(cfg, monkeypatch):
    _tunnels(monkeypatch, [_tunnel(), _tunnel(addr="http://localhost:8080")])
    assert notify.resync_ngrok_url(STALE) == LIVE + "/send"
    saved = json.loads(cfg.read_text())["webhook_zh"]
    assert saved["url"] == LIVE + "/send"
    assert saved["api_key"] == "k"                          # rest of the config kept
    assert notify.WEBHOOK_URL == LIVE + "/send"


@pytest.mark.parametrize(
    "tunnels",
    [
        [],                                                  # ngrok not serving :3000
        [_tunnel(), _tunnel(public_url="https://other.ngrok-free.app")],  # ambiguous
        [_tunnel(proto="http", public_url="http://x.ngrok-free.app")],    # not https
        [_tunnel(public_url=STALE[: -len("/send")])],        # same URL: not a rotation
    ],
)
def test_resync_refuses_to_guess(cfg, monkeypatch, tunnels):
    before = cfg.read_text()
    _tunnels(monkeypatch, tunnels)
    assert notify.resync_ngrok_url(STALE) is None
    assert cfg.read_text() == before
    assert notify.WEBHOOK_URL == STALE


def test_resync_survives_unreachable_ngrok_api(cfg, monkeypatch):
    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(notify.urllib.request, "urlopen", boom)
    assert notify.resync_ngrok_url(STALE) is None


# --------------------------------------------------------------------------- #
# send_to_line: 3200 → resync → one retry
# --------------------------------------------------------------------------- #
def test_send_to_line_self_heals_a_rotated_tunnel(cfg, monkeypatch):
    _tunnels(monkeypatch, [_tunnel()])
    calls = []

    def attempt(url, key, payload):
        calls.append(url)
        if url == STALE:
            return False, "HTTP Error 404: Not Found", "ERR_NGROK_3200"
        return True, "sent (HTTP 200)", None
    monkeypatch.setattr(notify, "_attempt", attempt)

    ok, info, fault = notify.send_to_line("hello")
    assert ok and fault is None
    assert "auto-healed" in info
    assert calls == [STALE, LIVE + "/send"]


def test_send_to_line_does_not_resync_when_the_bot_is_down(cfg, monkeypatch):
    calls = []

    def attempt(url, key, payload):
        calls.append(url)
        return False, "HTTP Error 400: Bad Request", "ERR_NGROK_8012"
    monkeypatch.setattr(notify, "_attempt", attempt)
    monkeypatch.setattr(notify, "resync_ngrok_url",
                        lambda *_: pytest.fail("8012 must not trigger a resync"))

    ok, _, fault = notify.send_to_line("hello")
    assert not ok and fault == "8012"
    assert calls == [STALE]                                 # no retry


def test_probe_payload_never_carries_a_message(cfg, monkeypatch):
    """--selftest relies on the bot rejecting a message-less payload."""
    seen = []
    monkeypatch.setattr(notify, "_attempt",
                        lambda u, k, p: (seen.append(p), (True, "ok", None))[1])
    notify.send_to_line(None)
    assert "message" not in seen[0]


# --------------------------------------------------------------------------- #
# maybe_send_alert: one email per fault per hour, only counted once sent
# --------------------------------------------------------------------------- #
def test_alert_is_deduplicated_per_fault(cfg, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send_mail",
                        lambda to, subj, body, mode="send": (sent.append(subj), "handed")[1])

    notify.maybe_send_alert("8012", "bot down", "AI Fund")
    second = notify.maybe_send_alert("8012", "bot down", "AI Fund")
    notify.maybe_send_alert("3200", "tunnel offline", "AI Fund")

    assert "suppressed" in second
    assert sent == [notify._ALERT_SUBJECTS["8012"], notify._ALERT_SUBJECTS["3200"]]


def test_failed_alert_does_not_buy_an_hour_of_silence(cfg, monkeypatch):
    results = iter(["FAILED: Mail did not respond", "handed"])
    monkeypatch.setattr(notify, "send_mail", lambda *a, **k: next(results))

    notify.maybe_send_alert("8012", "bot down", "AI Fund")
    retry = notify.maybe_send_alert("8012", "bot down", "AI Fund")
    assert "suppressed" not in retry


def test_alert_never_raises(cfg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("osascript exploded")
    monkeypatch.setattr(notify, "send_mail", boom)
    assert "FAILED silently" in notify.maybe_send_alert("8012", "x", "AI Fund")

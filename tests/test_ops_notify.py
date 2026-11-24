"""ops/notify.py transport: fault diagnosis, ngrok URL self-heal, alert dedup.

No network and no Mail: urlopen and _attempt are stubbed, and every path the
module writes to is redirected into tmp_path so the live notify_config.json is
never read back or rewritten. Email is never sent by notify.py at all any more
(Mail.app dropped 2026-11-04) - it is composed and handed to the session, so the
alert tests assert on the queued payload instead of on a send.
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


@pytest.fixture(autouse=True)
def _never_touch_the_live_spool(tmp_path, monkeypatch):
    """main() on the session transport now spools a copy of every email under
    the spool root, and the live flush job resends what it finds there. Every
    test in this module therefore gets its own spool root."""
    monkeypatch.setenv("NOTIFY_SPOOL_DIR", str(tmp_path / "spool"))


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "notify_config.json"
    path.write_text(json.dumps({"webhook_zh": {"url": STALE, "api_key": "k"}}))
    monkeypatch.setattr(notify, "_CFG_PATH", str(path))
    monkeypatch.setattr(notify, "_ALERT_STATE_PATH", str(tmp_path / "alert_state.json"))
    monkeypatch.setattr(notify, "WEBHOOK_URL", STALE)
    monkeypatch.setattr(notify, "_PENDING_EMAILS", [])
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


# --------------------------------------------------------------------------- #
# _attempt: what is worth retrying, and what costs quota for nothing
# --------------------------------------------------------------------------- #
class _HTTPError(Exception):
    """Minimal stand-in for urllib.error.HTTPError: a code and a readable body."""

    def __init__(self, code, body=""):
        super().__init__("HTTP Error %d" % code)
        self.code = code
        self._body = body.encode()

    def read(self):
        return self._body


@pytest.fixture
def attempts(monkeypatch):
    """Count POSTs; each raises the queued error. No network, no sleeping."""
    monkeypatch.setattr(notify.time, "sleep", lambda _s: None)
    calls = []

    def run(errors):
        queue = list(errors)

        def urlopen(req, timeout=None):
            calls.append(req)
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return item
        monkeypatch.setattr(notify.urllib.request, "urlopen", urlopen)
        ok, info, body = notify._attempt(STALE, "k", {"message": "x"})
        return len(calls), ok, info, body
    return run


@pytest.mark.parametrize(
    "error",
    [
        # LINE's own 429, now that the bot passes its status through: the monthly
        # quota (no retry fixes it) or the rate limit (a retry makes it worse).
        _HTTPError(429, '{"lineStatus": 429, "lineMessage": "You have reached your monthly limit."}'),
        _HTTPError(429, '{"lineStatus": 429, "lineMessage": "Too many requests"}'),
        # A bot that still answers 502 for everything: the 429 is only in the body.
        _HTTPError(502, '{"lineStatus": 429, "lineMessage": "You have reached your monthly limit."}'),
        _HTTPError(502, '{"error": "x", "lineMessage": "You have reached your monthly limit."}'),
    ],
)
def test_a_429_is_never_retried(attempts, error):
    """Three attempts per logical push is what turned 190 pushes into 570 failed
    API calls last month. A 429 gets exactly one."""
    n, ok, _info, _body = attempts([error])
    assert (n, ok) == (1, False)


@pytest.mark.parametrize("code", [502, 503, 504])
def test_a_tunnel_or_bot_restart_is_still_retried(attempts, code):
    n, ok, info, _ = attempts([_HTTPError(code, "ERR_NGROK_8012")])
    assert (n, ok) == (3, False)
    assert "gave up after 3 attempts" in info


def test_a_retry_that_succeeds_says_so(attempts):
    class _OK:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False
    n, ok, info, _ = attempts([_HTTPError(503, ""), _OK()])
    assert (n, ok) == (2, True)
    assert "after 1 retries" in info


@pytest.mark.parametrize("code", [400, 401, 404])
def test_a_rejected_payload_is_not_retried(attempts, code):
    n, ok, _info, _ = attempts([_HTTPError(code, '{"error": "message is required"}')])
    assert (n, ok) == (1, False)


# --------------------------------------------------------------------------- #
# send_to_line: one string or up to five bubbles, one push either way
# --------------------------------------------------------------------------- #
def test_bubbles_go_out_as_one_push(cfg, monkeypatch):
    seen = []
    monkeypatch.setattr(notify, "_attempt",
                        lambda u, k, p: (seen.append(p), (True, "sent (HTTP 200)", None))[1])

    notify.send_to_line(["one", "two", "three"])
    assert seen == [{"target": "group", "messages": ["one", "two", "three"]}]

    seen.clear()
    notify.send_to_line("just the one")        # the trade path, byte-identical
    assert seen == [{"target": "group", "message": "just the one"}]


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
    monkeypatch.setattr(notify, "ALERT_RECIPIENT", "ops@example.com")

    notify.maybe_send_alert("8012", "bot down", "AI Fund")
    second = notify.maybe_send_alert("8012", "bot down", "AI Fund")
    notify.maybe_send_alert("3200", "tunnel offline", "AI Fund")

    assert "suppressed" in second
    assert [e["subject"] for e in notify._PENDING_EMAILS] == [
        notify._ALERT_SUBJECTS["8012"], notify._ALERT_SUBJECTS["3200"]]
    assert {e["to"] for e in notify._PENDING_EMAILS} == {"ops@example.com"}


def test_alert_is_handed_to_the_session_and_never_sent(cfg, monkeypatch):
    """Mail.app is gone: notify.py composes, the session's Gmail connector sends."""
    monkeypatch.setattr(notify, "ALERT_RECIPIENT", "ops@example.com")
    assert not hasattr(notify, "send_mail")           # no Mail transport left at all

    line = notify.maybe_send_alert("8012", "bot down", "AI Fund")
    assert "HANDED TO SESSION" in line

    (queued,) = notify._PENDING_EMAILS
    assert queued["channel"] == "alert-email"
    assert "bot down" in queued["body"] and "AI Fund" in queued["body"]

    block = "\n".join(notify.pending_email_block())
    assert "GMAIL SEND REQUIRED" in block and "send_message" in block
    assert "create_draft" in block                     # spelled out as the wrong tool
    assert json.loads(block.split("GMAIL_EMAIL ")[1].splitlines()[0])["id"] == queued["id"]


def test_a_recipientless_alert_queues_nothing(cfg, monkeypatch):
    """No alert_email configured must not put a to-less email in the block."""
    monkeypatch.setattr(notify, "ALERT_RECIPIENT", "")
    assert "SKIPPED" in notify.maybe_send_alert("8012", "bot down", "AI Fund")
    assert notify._PENDING_EMAILS == []


def test_alert_never_raises(cfg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("compose exploded")
    monkeypatch.setattr(notify, "compose_email", boom)
    assert "FAILED silently" in notify.maybe_send_alert("8012", "x", "AI Fund")


# --------------------------------------------------------------------------- #
# record-send: the session writes back what the Gmail connector did
# --------------------------------------------------------------------------- #
def test_record_send_appends_the_gmail_outcome(tmp_path, monkeypatch):
    log = tmp_path / "notify_results.jsonl"
    monkeypatch.setattr(notify, "_RESULTS_PATH", str(log))

    assert notify.record_send("ai.trade.en.20261104T093000", "ok",
                              message_id="18f2abc") == 0
    assert notify.record_send("ai.trade.ja.20261104T093000", "fail",
                              error="connector timeout") == 0

    sent, failed = [json.loads(x) for x in log.read_text().splitlines()]
    assert sent["event"] == "gmail_send" and sent["outcome"] == "ok"
    assert sent["message_id"] == "18f2abc"
    assert sent["transport"] == "gmail_connector_send_message"
    assert failed["outcome"] == "fail" and failed["error"] == "connector timeout"


def test_record_send_never_rewrites_the_handoff_line(tmp_path, monkeypatch):
    """notify_results.jsonl is append-only: the hand-off line must survive."""
    log = tmp_path / "notify_results.jsonl"
    monkeypatch.setattr(notify, "_RESULTS_PATH", str(log))
    monkeypatch.setattr(notify, "_PENDING_EMAILS", [])

    eid, _ = notify.compose_email("a@b.c", "subj", "body", "email-en",
                                  fund_key="ai", kind="trade", code="en")
    notify._record("ai", "AI Fund", "send", {"kind": "trade"}, ["email-en: handed"],
                   [{"id": eid, "channel": "email-en", "to": "a@b.c", "subject": "subj"}])
    notify.record_send(eid, "ok", message_id="xyz")

    handoff, outcome = [json.loads(x) for x in log.read_text().splitlines()]
    assert handoff["emails"][0]["id"] == eid          # still there, untouched
    assert outcome["email_id"] == eid


# --------------------------------------------------------------------------- #
# main(): email is handed over, zh still dispatched, payload still deleted
# --------------------------------------------------------------------------- #
def test_main_hands_both_emails_over_and_deletes_the_payload(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(notify, "RECIPIENT_EN", "en@example.com")
    monkeypatch.setattr(notify, "RECIPIENT_JA", "ja@example.com")
    monkeypatch.setattr(notify, "_RESULTS_PATH", str(tmp_path / "results.jsonl"))
    monkeypatch.setattr(notify, "dispatch_webhook", lambda *a, **k: "SPOOLED (post slot)")

    payload = tmp_path / "notify-ai.json"
    payload.write_text(json.dumps({"kind": "trade", "subject_en": "S-EN", "body_en": "B-EN",
                                   "subject_ja": "S-JA", "body_ja": "B-JA", "body_zh": "zh"}))
    monkeypatch.setattr(sys, "argv", ["notify.py", "ai", str(payload)])
    monkeypatch.setenv("NOTIFY_MODE", "send")
    notify.main()

    out = capsys.readouterr().out
    assert "email-en (en@example.com): HANDED TO SESSION" in out
    assert "email-ja (ja@example.com): HANDED TO SESSION" in out
    assert "GMAIL SEND REQUIRED (2 email(s))" in out
    assert not payload.exists()                        # no stale copy for a later round

    queued = [json.loads(l.split("GMAIL_EMAIL ", 1)[1])
              for l in out.splitlines() if l.startswith("GMAIL_EMAIL ")]
    assert [(q["to"], q["subject"], q["body"]) for q in queued] == [
        ("en@example.com", "S-EN", "B-EN"), ("ja@example.com", "S-JA", "B-JA")]


def test_main_still_skips_japanese_on_a_non_trade(cfg, tmp_path, monkeypatch, capsys):
    """The trades-only gate is unchanged: ja is skipped, never handed over."""
    monkeypatch.setattr(notify, "RECIPIENT_EN", "en@example.com")
    monkeypatch.setattr(notify, "RECIPIENT_JA", "ja@example.com")
    monkeypatch.setattr(notify, "JA_TRADES_ONLY", True)
    monkeypatch.setattr(notify, "_RESULTS_PATH", str(tmp_path / "results.jsonl"))
    monkeypatch.setattr(notify, "dispatch_webhook", lambda *a, **k: "SPOOLED (post slot)")

    payload = tmp_path / "notify-ai.json"
    payload.write_text(json.dumps({"kind": "wrap", "subject_en": "S", "body_en": "B",
                                   "subject_ja": "", "body_ja": "", "body_zh": "zh"}))
    monkeypatch.setattr(sys, "argv", ["notify.py", "ai", str(payload)])
    monkeypatch.setenv("NOTIFY_MODE", "send")
    notify.main()

    out = capsys.readouterr().out
    assert "email-ja (ja@example.com): SKIPPED (trades only; this is a wrap)" in out
    assert "GMAIL SEND REQUIRED (1 email(s))" in out


def test_a_dry_run_sends_nothing_and_keeps_the_payload(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(notify, "RECIPIENT_EN", "en@example.com")
    monkeypatch.setattr(notify, "_RESULTS_PATH", str(tmp_path / "results.jsonl"))
    monkeypatch.setattr(notify, "dispatch_webhook", lambda *a, **k: "DRY RUN")

    payload = tmp_path / "notify-ai.json"
    payload.write_text(json.dumps({"kind": "trade", "subject_en": "S", "body_en": "B",
                                   "subject_ja": "J", "body_ja": "JB", "body_zh": "zh"}))
    monkeypatch.setattr(sys, "argv", ["notify.py", "ai", str(payload)])
    monkeypatch.setenv("NOTIFY_MODE", "dry")
    notify.main()

    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "GMAIL SEND REQUIRED" not in out            # nothing to hand over
    assert notify._PENDING_EMAILS == []
    assert payload.exists()


# --------------------------------------------------------------------------- #
# email transport: the session hand-off (default) vs the gog CLI (headless)
# --------------------------------------------------------------------------- #
# gog is never executed here: subprocess.run is stubbed, so no mail can leave
# and the tests pass on a machine where gog is not authed (it is not, yet).
@pytest.fixture
def gog(tmp_path, monkeypatch):
    """Stub `gog gmail send`. Returns the calls list; set .rc / .stdout / .stderr
    on it to choose what gog "did"."""
    class _Calls(list):
        rc, stdout, stderr = 0, '{"id": "18fabc"}', ""

    calls = _Calls()

    def fake_run(cmd, **kw):
        # The body never rides in argv; assert the file exists while gog "runs".
        body_file = cmd[cmd.index("--body-file") + 1]
        calls.append({"cmd": cmd, "kw": kw, "body": Path(body_file).read_text()})
        import subprocess as sp
        return sp.CompletedProcess(cmd, calls.rc, calls.stdout, calls.stderr)

    monkeypatch.setattr(notify.subprocess, "run", fake_run)
    monkeypatch.setattr(notify, "gog_bin", lambda: "/opt/homebrew/bin/gog")
    monkeypatch.setattr(notify, "RECIPIENT_EN", "en@example.com")
    monkeypatch.setattr(notify, "RECIPIENT_JA", "ja@example.com")
    monkeypatch.setattr(notify, "_RESULTS_PATH", str(tmp_path / "results.jsonl"))
    monkeypatch.setattr(notify, "dispatch_webhook", lambda *a, **k: "SPOOLED (post slot)")
    monkeypatch.setattr(notify, "_CFG", {"email_from": "en@example.com"})
    return calls


def _trade_payload(tmp_path, monkeypatch, fund="ai"):
    payload = tmp_path / ("notify-%s.json" % fund)
    payload.write_text(json.dumps({"kind": "trade", "subject_en": "S-EN", "body_en": "B-EN",
                                   "subject_ja": "S-JA", "body_ja": "B-JA", "body_zh": "zh"}))
    monkeypatch.setattr(sys, "argv", ["notify.py", fund, str(payload)])
    monkeypatch.setenv("NOTIFY_MODE", "send")
    return payload


def _records(tmp_path):
    lines = (tmp_path / "results.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_transport_defaults_to_session(monkeypatch):
    monkeypatch.delenv("NOTIFY_EMAIL_TRANSPORT", raising=False)
    monkeypatch.setattr(notify, "_CFG", {})
    assert notify.email_transport() == "session"


def test_env_transport_overrides_the_config(monkeypatch):
    monkeypatch.setattr(notify, "_CFG", {"email_transport": "session"})
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    assert notify.email_transport() == "gog"
    monkeypatch.delenv("NOTIFY_EMAIL_TRANSPORT")
    assert notify.email_transport() == "session"


def test_gog_transport_sends_each_email_and_records_ok(cfg, gog, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    payload = _trade_payload(tmp_path, monkeypatch)
    notify.main()

    out = capsys.readouterr().out
    assert "email-en (en@example.com): SENT via gog gmail send (message 18fabc)" in out
    assert "email-ja (ja@example.com): SENT via gog gmail send (message 18fabc)" in out
    # Nothing is handed back: no session can double-send what gog already sent.
    assert "GMAIL SEND REQUIRED" not in out
    assert notify._PENDING_EMAILS == []
    assert not payload.exists()

    assert [c["cmd"][:4] for c in gog] == [["/opt/homebrew/bin/gog", "gmail", "send",
                                            "--no-input"]] * 2
    assert [c["body"] for c in gog] == ["B-EN", "B-JA"]
    for call in gog:
        cmd = call["cmd"]
        assert cmd[cmd.index("-a") + 1] == "en@example.com"
        assert cmd[cmd.index("--subject") + 1] in ("S-EN", "S-JA")
        # The body file is gone once the send returns.
        assert not Path(cmd[cmd.index("--body-file") + 1]).exists()

    sends = [r for r in _records(tmp_path) if r.get("event") == "gmail_send"]
    assert [(r["outcome"], r["transport"], r["message_id"]) for r in sends] == [
        ("ok", "gog_cli", "18fabc")] * 2
    assert [r["email_id"] for r in sends] == [e["id"] for e in _records(tmp_path)[0]["emails"]]


def test_a_nonzero_gog_exit_is_recorded_as_a_failure(cfg, gog, tmp_path, monkeypatch, capsys):
    gog.rc, gog.stderr = 1, "gog: not authenticated for en@example.com"
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    _trade_payload(tmp_path, monkeypatch)
    notify.main()

    out = capsys.readouterr().out
    assert "FAILED via gog (exit 1): gog: not authenticated" in out
    sends = [r for r in _records(tmp_path) if r.get("event") == "gmail_send"]
    assert [r["outcome"] for r in sends] == ["fail", "fail"]
    assert "not authenticated" in sends[0]["error"]
    assert "message_id" not in sends[0]


def test_a_missing_gog_binary_fails_without_raising(cfg, gog, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(notify, "gog_bin", lambda: None)
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    _trade_payload(tmp_path, monkeypatch)
    notify.main()

    out = capsys.readouterr().out
    assert "FAILED via gog: gog not found" in out
    assert gog == []                                   # never attempted a send
    sends = [r for r in _records(tmp_path) if r.get("event") == "gmail_send"]
    assert [r["outcome"] for r in sends] == ["fail", "fail"]


def test_a_gog_timeout_is_recorded_and_the_round_goes_on(cfg, gog, tmp_path, monkeypatch, capsys):
    def boom(cmd, **kw):
        raise notify.subprocess.TimeoutExpired(cmd, notify._GOG_TIMEOUT)
    monkeypatch.setattr(notify.subprocess, "run", boom)
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    _trade_payload(tmp_path, monkeypatch)
    notify.main()

    out = capsys.readouterr().out
    assert "FAILED via gog: TimeoutExpired" in out
    assert "webhook-zh: SPOOLED" in out                # the LINE path is untouched
    sends = [r for r in _records(tmp_path) if r.get("event") == "gmail_send"]
    assert [r["outcome"] for r in sends] == ["fail", "fail"]


def test_the_session_transport_never_calls_gog(cfg, gog, tmp_path, monkeypatch, capsys):
    """The desktop default, unchanged: hand off, send nothing, run nothing."""
    monkeypatch.delenv("NOTIFY_EMAIL_TRANSPORT", raising=False)
    monkeypatch.setattr(notify, "_CFG", {})            # no email_transport key
    _trade_payload(tmp_path, monkeypatch)
    notify.main()

    out = capsys.readouterr().out
    assert "GMAIL SEND REQUIRED (2 email(s))" in out
    assert "HANDED TO SESSION" in out
    assert "via gog" not in out
    assert gog == []
    assert [r.get("event") for r in _records(tmp_path)] == [None]   # no send lines yet


def test_an_alert_email_also_goes_out_on_the_gog_transport(cfg, gog, tmp_path, monkeypatch, capsys):
    """A LINE fault composes its alert inside dispatch_webhook - downstream of the
    composed round emails - so the flush has to run after it, not inside the loop."""
    monkeypatch.setattr(notify, "ALERT_RECIPIENT", "alert@example.com")
    monkeypatch.setattr(notify, "dispatch_webhook",
                        lambda *a, **k: notify.maybe_send_alert("8012", "bot down", "AI Fund"))
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    _trade_payload(tmp_path, monkeypatch)
    notify.main()

    out = capsys.readouterr().out
    assert [c["cmd"][c["cmd"].index("--to") + 1] for c in gog] == [
        "en@example.com", "ja@example.com", "alert@example.com"]
    assert "alert-email (alert@example.com): SENT via gog" in out


def test_selftest_never_sends_mail_on_the_gog_transport(cfg, gog, monkeypatch, capsys):
    monkeypatch.setattr(notify, "ALERT_RECIPIENT", "alert@example.com")
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    monkeypatch.setattr(notify, "send_to_line",
                        lambda *a, **k: (False, "NOT DELIVERED - bot down", "8012"))
    assert notify.selftest() == 1

    out = capsys.readouterr().out
    assert "COMPOSED AND NOT SENT" in out
    assert "would send to alert@example.com" in out
    assert "GMAIL SEND REQUIRED" not in out
    assert gog == []


# --------------------------------------------------------------------------- #
# email fallback spool: a copy of every handed-off email, resent via gog by the
# flush when the session's one send_message attempt is recorded as fail
# (2026-11-15, after three pre-market briefs were lost on Nov 13)
# --------------------------------------------------------------------------- #
DATE = "2026-11-13"


@pytest.fixture
def email_spool(tmp_path, monkeypatch):
    root = tmp_path / "spool"
    monkeypatch.setenv("NOTIFY_SPOOL_DIR", str(root))
    monkeypatch.setattr(notify, "market_date", lambda: DATE)
    monkeypatch.delenv("NOTIFY_EMAIL_TRANSPORT", raising=False)
    return root


def _spooled(root):
    return sorted(p.name for p in (root / DATE / "email").glob("*.json")) \
        if (root / DATE / "email").exists() else []


def test_the_session_transport_spools_a_copy_of_each_handed_off_email(cfg, gog, email_spool,
                                                                       tmp_path, monkeypatch, capsys):
    _trade_payload(tmp_path, monkeypatch)
    notify.main()

    out = capsys.readouterr().out
    assert "GMAIL SEND REQUIRED (2 email(s))" in out          # the hand-off is unchanged
    assert gog == []                                          # and nothing was sent by gog
    files = _spooled(email_spool)
    assert len(files) == 2
    copies = {json.loads((email_spool / DATE / "email" / f).read_text())["channel"]: f
              for f in files}
    en = json.loads((email_spool / DATE / "email" / copies["email-en"]).read_text())
    assert en["to"] == "en@example.com" and en["subject"] == "S-EN" and en["body"] == "B-EN"
    assert en["id"] == copies["email-en"][:-len(".json")]
    assert "fallback copy: 2 email(s) kept" in out
    # A status line about the fallback must never read as a channel outcome.
    fallback = [ln for ln in out.splitlines() if "fallback copy" in ln][0]
    assert "fail" not in fallback.lower() and not fallback.strip().startswith("email-")
    handoff = _records(tmp_path)[0]
    assert {e["id"] for e in handoff["emails"]} == {f[:-len(".json")] for f in files}


def test_the_gog_transport_spools_nothing_because_it_already_sent(cfg, gog, email_spool,
                                                                    tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NOTIFY_EMAIL_TRANSPORT", "gog")
    _trade_payload(tmp_path, monkeypatch)
    notify.main()
    assert len(gog) == 2 and _spooled(email_spool) == []


def test_a_dry_run_spools_nothing(cfg, gog, email_spool, tmp_path, monkeypatch, capsys):
    _trade_payload(tmp_path, monkeypatch)
    monkeypatch.setenv("NOTIFY_MODE", "dry")
    notify.main()
    assert _spooled(email_spool) == [] and not (email_spool / DATE).exists()


def test_a_spool_fault_never_fails_the_hand_off(cfg, gog, email_spool, tmp_path, monkeypatch, capsys):
    # Point the spool root at a plain file: makedirs must fail.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setenv("NOTIFY_SPOOL_DIR", str(blocker))
    _trade_payload(tmp_path, monkeypatch)

    notify.main()

    out = capsys.readouterr().out
    assert "WARNING: fallback copy not written" in out
    assert "GMAIL SEND REQUIRED (2 email(s))" in out


def _spool_one(root, eid="ai.brief.en.20261113T090611", body="brief body", channel="email-en"):
    d = root / DATE / "email"
    d.mkdir(parents=True, exist_ok=True)
    path = d / (eid + ".json")
    path.write_text(json.dumps({"id": eid, "channel": channel, "to": "en@example.com",
                                "subject": "AI Fund - Pre-Market Brief", "body": body}))
    return path


def test_record_send_ok_removes_the_copy_and_fail_keeps_it(gog, email_spool, tmp_path):
    kept = _spool_one(email_spool, "cruise.brief.en.20261113T090217")
    gone = _spool_one(email_spool, "bold.brief.en.20261113T090542")

    notify.record_send("cruise.brief.en.20261113T090217", "fail", error="server error")
    notify.record_send("bold.brief.en.20261113T090542", "ok", message_id="1a1d53c29f54a344")

    assert kept.exists() and not gone.exists()


def test_a_recorded_fail_is_resent_via_gog_and_the_copy_cleared(gog, email_spool, tmp_path):
    path = _spool_one(email_spool)
    notify.record_send("ai.brief.en.20261113T090611", "fail", error="timed out")

    ok, lines = notify.resend_spooled_emails()

    assert ok
    assert len(gog) == 1
    cmd = gog[0]["cmd"]
    assert cmd[cmd.index("--to") + 1] == "en@example.com"
    assert cmd[cmd.index("--subject") + 1] == "AI Fund - Pre-Market Brief"
    assert gog[0]["body"] == "brief body"
    assert not path.exists()
    recs = _records(tmp_path)
    assert [r["outcome"] for r in recs] == ["fail", "ok"]
    assert recs[1]["transport"] == "gog_cli" and recs[1]["resend"] == "recorded fail"
    assert recs[1]["email_id"] == "ai.brief.en.20261113T090611"
    assert any("RESENT" in ln or "SENT via gog" in ln for ln in lines)


def test_a_copy_with_no_outcome_waits_until_it_is_old(gog, email_spool, tmp_path):
    import os
    path = _spool_one(email_spool)
    now = 1_800_000_000.0
    os.utime(path, (now - 60, now - 60))                 # one minute old: a round in progress

    ok, lines = notify.resend_spooled_emails(now=now)
    assert ok and gog == [] and path.exists()
    assert any("waiting" in ln for ln in lines)

    os.utime(path, (now - 20 * 60, now - 20 * 60))       # twenty minutes: the session is gone
    ok, lines = notify.resend_spooled_emails(now=now)
    assert ok and len(gog) == 1 and not path.exists()
    assert _records(tmp_path)[-1]["resend"].startswith("no outcome recorded after 20 min")


def test_a_copy_already_recorded_ok_is_removed_without_sending(gog, email_spool, tmp_path):
    path = _spool_one(email_spool)
    notify._append_result(notify._send_record("ai.brief.en.20261113T090611", "ok",
                                              notify.SESSION_TRANSPORT, message_id="x"))

    ok, lines = notify.resend_spooled_emails()

    assert ok and gog == [] and not path.exists()
    assert any("already sent" in ln for ln in lines)


def test_a_gog_failure_keeps_the_copy_and_the_flush_gives_up_after_three(gog, email_spool, tmp_path):
    path = _spool_one(email_spool)
    notify.record_send("ai.brief.en.20261113T090611", "fail", error="server error")
    gog.rc, gog.stderr = 1, "gog: token expired"

    for _ in range(3):
        ok, lines = notify.resend_spooled_emails()
        assert not ok and path.exists()
    assert len(gog) == 3

    ok, lines = notify.resend_spooled_emails()
    assert not ok and len(gog) == 3                       # no fourth attempt
    assert any("GAVE UP after 3 gog failures" in ln for ln in lines)
    fails = [r for r in _records(tmp_path) if r["transport"] == "gog_cli"]
    assert len(fails) == 3 and all(r["outcome"] == "fail" for r in fails)


def test_a_resend_dry_run_sends_nothing_and_keeps_the_copy(gog, email_spool, tmp_path):
    path = _spool_one(email_spool)
    notify.record_send("ai.brief.en.20261113T090611", "fail", error="server error")

    ok, lines = notify.resend_spooled_emails(dry_run=True)

    assert ok and gog == [] and path.exists()
    assert any("WOULD RESEND" in ln for ln in lines)
    assert len(_records(tmp_path)) == 1                   # only the session's fail line


def test_the_resend_sweeps_every_day_in_the_spool(gog, email_spool, tmp_path):
    """An email that fails after the post flush must go out at 09:35 next morning."""
    yesterday = email_spool / "2026-11-12" / "email"
    yesterday.mkdir(parents=True)
    path = yesterday / "rocket.retro.en.20261112T164000.json"
    path.write_text(json.dumps({"id": "rocket.retro.en.20261112T164000", "channel": "email-en",
                                "to": "en@example.com", "subject": "Retro", "body": "b"}))
    notify.record_send("rocket.retro.en.20261112T164000", "fail", error="server error")

    ok, _ = notify.resend_spooled_emails()

    assert ok and len(gog) == 1 and not path.exists()


def test_the_resend_emails_command_runs_the_pass(gog, email_spool, tmp_path, monkeypatch, capsys):
    _spool_one(email_spool)
    notify.record_send("ai.brief.en.20261113T090611", "fail", error="server error")
    monkeypatch.setattr(sys, "argv", ["notify.py", "resend-emails"])

    with pytest.raises(SystemExit) as exc:
        notify.main()

    assert exc.value.code == 0 and len(gog) == 1
    assert "EMAIL RESEND (gog fallback):" in capsys.readouterr().out

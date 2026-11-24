#!/usr/bin/env python3
"""Send one round notification to every enabled channel in a single call.

Usage:  python3 ops/notify.py <fund_key> <payload.json>
        python3 ops/notify.py --selftest

payload.json:
  {"kind": "trade|brief|wrap|retro",
   "subject_en": "...", "body_en": "...",
   "subject_ja": "...", "body_ja": "...",
   "body_zh": "..."}

email-ja goes out on trade notifications only (see ja_skip_reason); on a
brief, wrap or retro it prints SKIPPED and is never a fallback channel.

With webhook_zh.batch.enabled in notify_config.json, the Chinese channel is
BATCHED: a brief is spooled into the day's "pre" slot and a wrap or retro into
"post" (ops/.notify_spool/<YYYY-MM-DD ET>/<slot>/<fund>.<kind>.zh.txt), and
ops/notify_flush.py later sends the whole slot as ONE push. Trades are never
batched. An item that arrives after its slot was flushed is sent on its own
rather than dropped. Without the batch block, every kind pushes immediately,
exactly as before.

EMAIL IS NO LONGER SENT BY THIS SCRIPT (2026-11-04, Ian). Mail.app is gone:
osascript is never called. Each composed email (to, subject, body) is printed
back to the calling session inside a GMAIL SEND REQUIRED block, and the session
delivers it with the Gmail connector's send_message, then reports the outcome:

    python3 ops/notify.py record-send <email_id> ok   --message-id <id>
    python3 ops/notify.py record-send <email_id> fail --error "<why>"

Both the hand-off and the session's result land in ops/notify_results.jsonl, so
delivery is still auditable from one file. The payload file is DELETED when done
(the printed block carries everything the session needs) so a stale copy is
never picked up by a later round - see the ai-fund-notify-dedupe note.

EMAIL TRANSPORT (notify_config.json "email_transport", env
NOTIFY_EMAIL_TRANSPORT wins; 2026-11-05, Ian: "let's get the in app bot
capability to also send email"):

  "session"  DEFAULT, and what every Claude desktop round uses. Exactly the
             behaviour above: compose, print the GMAIL SEND REQUIRED block,
             and let the session's Gmail connector do the sending.
  "gog"      Send each composed email immediately with `gog gmail send`
             (/opt/homebrew/bin/gog, else PATH). For the HEADLESS callers -
             the in-app trader in src/stock_agent/web/app.py:_notify_round has
             no Claude session and therefore no connector, so on the session
             transport its hand-off emails were composed and never sent. The
             server forces NOTIFY_EMAIL_TRANSPORT=gog for its own subprocess
             only; a desktop session running notify.py by hand stays on the
             config value (session unless Ian changes it).

On the gog transport nothing is handed back: _PENDING_EMAILS is flushed and
cleared, so the GMAIL SEND REQUIRED block is absent and no session can
double-send. Each gog outcome is appended to notify_results.jsonl in the same
shape record-send writes, with transport "gog_cli". A gog failure is recorded
as outcome "fail" and never raises - the LINE/webhook path is untouched.

EMAIL FALLBACK SPOOL (2026-11-15, after the Nov 13 incident: the Gmail
connector was down for 20+ minutes at the open, three pre-market briefs failed
on their single send_message attempt, and nothing anywhere kept a copy). On the
session transport every handed-off email is ALSO written to
ops/.notify_spool/<YYYY-MM-DD ET>/email/<id>.json. `record-send <id> ok`
removes that copy. ops/notify_flush.py (launchd, 09:35 and the post slot) then
calls resend_spooled_emails(): a copy whose id has a recorded `fail` is resent
through gog at once; a copy with no outcome at all (a session that died
mid-send) is resent once it is older than EMAIL_RESEND_MIN_AGE_S; a copy whose
id has an `ok` is simply removed. Each resend is recorded as transport
"gog_cli" with a "resend" reason. After EMAIL_RESEND_MAX_ATTEMPTS gog failures
the flush leaves the copy alone (the 14-day prune collects it). The bots' rule
is unchanged - one send_message attempt, then record-send - the fallback is
entirely downstream. `notify.py resend-emails [--dry-run]` runs the same pass
by hand. If an email is ever resent by other means, `record-send <id> ok`
is what stops the flush from sending it again.

Chinese channel (LINE via ngrok) self-heals and self-reports:
  - If the ngrok tunnel rotated (ERR_NGROK_3200), it looks up the CURRENT
    public URL from the ngrok agent's local API, re-points notify_config.json
    at it, and retries once - no human involved.
  - If delivery still fails (bot down = ERR_NGROK_8012, or anything else),
    it COMPOSES a deduplicated alert email (one per distinct fault per hour)
    to alert_email with the plain-English diagnosis and fix command, and hands
    it to the session in the same GMAIL SEND REQUIRED block. Best-effort as
    before: it never raises and never blocks the round.

--selftest exercises the whole path (auth, transport, resync-and-retry)
without ever delivering a real LINE message: it POSTs a payload with no
"message" field, which the bot always rejects with 400 "message is
required" AFTER validating the API key - identical to the safe manual probe
(`curl -X POST .../send` with body `{}`). See NGROK_RUNBOOK.md.
"""
import glob, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.request
from datetime import datetime

OPS_DIR = os.path.dirname(os.path.abspath(__file__))
_CFG_PATH = os.path.join(OPS_DIR, "notify_config.json")
_ALERT_STATE_PATH = os.path.join(OPS_DIR, ".notify_alert_state.json")
_ALERT_DEDUP_SECONDS = 3600
NGROK_LOCAL_API = "http://localhost:4040/api/tunnels"

try:
    _CFG = json.load(open(_CFG_PATH))
except Exception:
    _CFG = {}
# Recipients and the webhook live only in notify_config.json (gitignored), so
# no address or tunnel URL is baked into the committed script.
RECIPIENT_EN = _CFG.get("email_en", "")
RECIPIENT_JA = _CFG.get("email_ja", "")
ALERT_RECIPIENT = _CFG.get("alert_email", RECIPIENT_EN)
_WH = _CFG.get("webhook_zh", {})
WEBHOOK_URL = _WH.get("url", "")
WEBHOOK_KEY = _WH.get("api_key", "")
WEBHOOK_ON = _WH.get("enabled", True)

FUND_LABEL = {"ai": "AI Fund", "steady": "Steady AI Fund", "cruise": "Cruise AI Fund",
              "bold": "Bold AI Fund", "rocket": "Rocket AI Fund",
              "agentic": "Agentic AI Native Fund"}

# --- email transport: session hand-off (default) or gog CLI ---------------
SESSION_TRANSPORT = "gmail_connector_send_message"
GOG_TRANSPORT = "gog_cli"
_GOG_PREFERRED = "/opt/homebrew/bin/gog"
# A hung gog must not eat the caller's whole budget: web.app allows notify.py
# 300s in total, and the LINE path can legitimately use minutes of that.
_GOG_TIMEOUT = 120.0


def email_transport():
    """"session" (default) or "gog". The env var wins over notify_config.json so
    the in-app server can force gog for its own subprocess without changing what
    a Claude desktop session gets. Read per call, never cached at import."""
    t = os.environ.get("NOTIFY_EMAIL_TRANSPORT") or _CFG.get("email_transport") or "session"
    return str(t).strip().lower() or "session"


def gog_bin():
    """The gog executable, or None. Homebrew's path first (that is the install
    Ian verified), then whatever PATH offers."""
    if os.path.exists(_GOG_PREFERRED) and os.access(_GOG_PREFERRED, os.X_OK):
        return _GOG_PREFERRED
    return shutil.which("gog")


def gog_from_account():
    """The Gmail account gog sends AS (-a). Explicit email_from if configured,
    else the English recipient - the funds mail themselves."""
    return _CFG.get("email_from") or RECIPIENT_EN

_ALERT_SUBJECTS = {
    "3200": "AI fund: Chinese notification NOT delivered — ngrok tunnel offline",
    "8012": "AI fund: Chinese notification NOT delivered — LINE bot is down",
    "line_quota": "AI fund: Chinese notification NOT delivered — LINE monthly quota exhausted",
    "line_api_error": "AI fund: Chinese notification NOT delivered — LINE API rejected the message",
}
_DEFAULT_ALERT_SUBJECT = "AI fund: Chinese notification NOT delivered — transport fault"


# --- composed email: handed back to the session, never sent from here ------
# 2026-11-04 Ian: Mail.app is dropped. Nothing here talks to osascript. An email
# is COMPOSED here and printed for the session to send with the Gmail connector's
# send_message; _record writes the hand-off, and `record-send` writes what the
# connector actually did. Two lines per email in notify_results.jsonl, so a
# silent non-delivery is visible in the same place it always was.
_PENDING_EMAILS = []          # [{"id", "channel", "to", "subject", "body"}]


def _email_id(fund_key, kind, code):
    return "%s.%s.%s.%s" % (fund_key or "_", kind or "_", code,
                            datetime.now().strftime("%Y%m%dT%H%M%S"))


def compose_email(to, subject, body, channel, fund_key=None, kind=None, code=None):
    """Queue one email for the session to send. Returns (email_id, status_line).
    Never delivers anything itself."""
    if not to:
        return None, "SKIPPED (no recipient configured)"
    eid = _email_id(fund_key, kind, code or channel)
    _PENDING_EMAILS.append({"id": eid, "channel": channel, "to": to,
                            "subject": subject or "", "body": body or ""})
    return eid, ("HANDED TO SESSION for Gmail send_message (id %s, subject %d chars, "
                 "body %d chars)" % (eid, len(subject or ""), len(body or "")))


def pending_email_block():
    """The marked block the session reads. One JSON object per email, each on a
    single line after its GMAIL_EMAIL marker so it survives log wrapping."""
    if not _PENDING_EMAILS:
        return []
    lines = ["===== GMAIL SEND REQUIRED (%d email(s)) =====" % len(_PENDING_EMAILS)]
    for e in _PENDING_EMAILS:
        lines.append("GMAIL_EMAIL " + json.dumps(e, ensure_ascii=False))
    lines += [
        "===== END GMAIL SEND REQUIRED =====",
        "Send EACH of the above with the Gmail connector send_message (NOT create_draft),",
        "using its exact to/subject/body, then record each outcome:",
        "  python3 %s record-send <id> ok --message-id <gmail message id>" % __file__,
        "  python3 %s record-send <id> fail --error \"<why>\"" % __file__,
        "If send_message fails, record it as fail, log FAILED in the round report, and",
        "CONTINUE - never retry notify.py and never improvise another transport.",
        "(A send recorded as fail is resent automatically by the flush job through gog.)",
    ]
    return lines


# 2026-10-15 Ian: the Japanese recipient gets trade (buy/sell) notifications only -
# no pre-market brief, post-close wrap or daily retro. Enforced here, not just in
# the prompts, because the prompts' ENABLED flags are read by the model only.
JA_TRADES_ONLY = _CFG.get("email_ja_trades_only", True)
_NON_TRADE_SUBJECTS = (("brief", "pre-market brief"), ("wrap", "post-close wrap"),
                       ("retro", "daily retro"))


def payload_kind(p):
    """trade | brief | wrap | retro. Uses the payload's "kind"; without one it is
    inferred from subject_en (the subject conventions are fixed in every prompt).
    An unrecognised subject counts as a trade - better one extra email than a
    dropped trade notice."""
    k = str(p.get("kind") or "").strip().lower()
    if k:
        return k
    s = (p.get("subject_en") or "").lower()
    for kind, words in _NON_TRADE_SUBJECTS:
        if words in s:
            return kind
    return "trade"


def ja_skip_reason(p):
    """Why email-ja is not sent for this payload, or None to send it."""
    if not RECIPIENT_JA:
        return "no email_ja in notify_config.json"
    if JA_TRADES_ONLY and payload_kind(p) != "trade":
        return "trades only; this is a %s" % payload_kind(p)
    if not (p.get("body_ja") or "").strip():
        return "no Japanese body in the payload"
    return None


# --- ngrok URL auto-sync -------------------------------------------------

def resync_ngrok_url(stale_url):
    """Ask the ngrok agent's local API what it's actually serving right now,
    and re-point notify_config.json at it if that differs from stale_url.

    Fail-safe by design: any ambiguity (API unreachable, zero or multiple
    matching tunnels, a non-https public_url) means we DO NOT GUESS - we
    leave the config alone and return None so the caller reports plainly.
    Returns the new full webhook URL (".../send") on success, else None.
    """
    global WEBHOOK_URL
    try:
        with urllib.request.urlopen(NGROK_LOCAL_API, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return None

    tunnels = data.get("tunnels") or []
    candidates = [
        t for t in tunnels
        if t.get("proto") == "https"
        and (t.get("config") or {}).get("addr", "").rstrip("/").endswith(":3000")
        and str(t.get("public_url", "")).startswith("https://")
    ]
    if len(candidates) != 1:
        return None  # none or ambiguous - don't guess

    new_url = candidates[0]["public_url"].rstrip("/") + "/send"
    if new_url == stale_url:
        return None  # nothing to resync; the failure isn't a stale-URL problem

    try:
        cfg = json.load(open(_CFG_PATH))
        wh = cfg.setdefault("webhook_zh", {})
        wh["url"] = new_url
        wh["note"] = ("Auto-synced by notify.py on %s (previous: %s)"
                       % (datetime.now().isoformat(timespec="seconds"), stale_url))
        tmp = _CFG_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, _CFG_PATH)
    except Exception:
        pass  # still usable for this round even if the persist failed

    WEBHOOK_URL = new_url
    return new_url


# --- alert email, deduplicated -------------------------------------------

def _load_alert_state():
    try:
        return json.load(open(_ALERT_STATE_PATH))
    except Exception:
        return {}


def _save_alert_state(state):
    try:
        tmp = _ALERT_STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, _ALERT_STATE_PATH)
    except Exception:
        pass  # best-effort; a lost dedup record just risks one extra email


def maybe_send_alert(fault, diagnosis, fund_label):
    """Best-effort, deduplicated (one per distinct fault per hour) alert
    email. COMPOSES it for the session's Gmail send_message - nothing is
    delivered from here. Never raises and never blocks the round.

    Dedup is recorded when the alert is QUEUED, not when Gmail confirms it:
    handing the payload back always succeeds, so there is no transport hiccup
    left to keep the loud channel quiet for an hour (that was the Mail.app
    failure mode). A queued alert the session fails to send is recorded as
    FAILED by `record-send` and visible in notify_results.jsonl."""
    try:
        key = fault or "unknown"
        state = _load_alert_state()
        now = time.time()
        last = state.get(key, 0)
        if now - last < _ALERT_DEDUP_SECONDS:
            return "alert email: suppressed (already alerted for %s in the last hour)" % key
        subject = _ALERT_SUBJECTS.get(fault, _DEFAULT_ALERT_SUBJECT)
        body = ("Fund: %s\nTime: %s\n\n%s\n" %
                (fund_label, datetime.now().isoformat(timespec="seconds"), diagnosis))
        eid, result = compose_email(ALERT_RECIPIENT, subject, body, "alert-email",
                                    fund_key="_alert", kind=key, code="alert")
        if eid:
            state[key] = now
            _save_alert_state(state)
        return "alert email (%s): %s" % (ALERT_RECIPIENT, result)
    except Exception as e:
        return "alert email FAILED silently (round continues): %s" % e


# --- transport: attempt, diagnose, retry-after-resync ---------------------

def _body_line_status(body):
    """LINE's own HTTP status as reported in the bot's response body, or None."""
    try:
        parsed = json.loads(body)
    except Exception:
        return None
    if isinstance(parsed, dict) and parsed.get("lineStatus") is not None:
        return str(parsed["lineStatus"])
    return None


def _attempt(url, key, payload):
    """POST payload to url. Returns (ok, info, body) where info is the
    success string on ok, or str(exception) on failure; body is the raw
    HTTP response body on failure (used to find the ngrok error code)."""
    data = json.dumps(payload).encode()
    # 2026-10-16: transient faults get a short backoff. 502/503/504 are the tunnel or the
    # bot restarting. Three attempts at most so a round never stalls on notify.
    # 2026-11-03: a 429 is NEVER retried. It is either LINE's monthly quota (no retry can
    # fix it) or its rate limit (a retry 2s later makes it worse), and each attempt costs
    # an API call out of the same 200/month. It reaches us two ways: as the HTTP status,
    # now that the bot passes LINE's own through, or - from a bot that still answers 502
    # for every push failure - only as lineStatus in the body.
    delays = (2, 5, 10)
    for i in range(len(delays)):
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("x-api-key", key)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                note = " (after %d retries)" % i if i else ""
                return True, "sent (HTTP %d)%s" % (r.status, note), None
        except Exception as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")[:4000]
            except Exception:
                pass
            code = getattr(e, "code", None)
            final = (code == 429 or _body_line_status(body) == "429"
                     or "monthly limit" in body.lower())
            transient = not final and code in (502, 503, 504)
            if transient and i < len(delays) - 1:
                time.sleep(delays[i])
                continue
            note = " (gave up after %d attempts)" % (i + 1) if i else ""
            return False, str(e)[:120] + note, body


_RESULTS_PATH = os.path.join(OPS_DIR, "notify_results.jsonl")


def _record(key, label, mode, p, results, emails=None):
    """One JSON line per notify call, so delivery can be verified when stdout is
    lost. `emails` lists every email handed to the session this call (id, channel,
    to, subject) - `record-send` later appends one line per outcome, keyed by id."""
    try:
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "fund": key, "label": label,
               "mode": mode, "kind": payload_kind(p), "subject_en": (p.get("subject_en") or "")[:120],
               "results": results}
        if emails is not None:
            rec["emails"] = emails
        with open(_RESULTS_PATH, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + chr(10))
    except Exception as e:
        results.append("WARNING: could not write notify_results.jsonl (%s)" % e)


def _append_result(rec):
    """One JSON line onto notify_results.jsonl. Raises so callers can report."""
    with open(_RESULTS_PATH, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + chr(10))


def _send_record(email_id, outcome, transport, message_id=None, error=None):
    """The one send-outcome shape, written by both transports: `record-send` for
    the session's Gmail connector, and the gog flush for its own CLI sends."""
    ok = str(outcome).lower() in ("ok", "sent", "success", "true")
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "event": "gmail_send",
           "email_id": email_id, "outcome": "ok" if ok else "fail",
           "transport": transport}
    if message_id:
        rec["message_id"] = message_id
    if error:
        rec["error"] = str(error)[:500]
    return rec


def record_send(email_id, outcome, message_id=None, error=None):
    """Append the Gmail connector's outcome for one handed-off email. A new line,
    never a rewrite of the hand-off line - notify_results.jsonl is append-only."""
    rec = _send_record(email_id, outcome, SESSION_TRANSPORT, message_id, error)
    try:
        _append_result(rec)
    except Exception as e:
        print("RECORD FAILED: could not write %s (%s)" % (_RESULTS_PATH, e))
        return 1
    if rec["outcome"] == "ok":
        # Delivered: the fallback copy has done its job. A fail leaves it for
        # the flush to resend. Best-effort - the outcome line above is the record.
        try:
            unspool_email(email_id)
        except Exception:
            pass
    print("recorded: %s %s%s" % (email_id, rec["outcome"],
                                 (" (" + message_id + ")") if message_id else ""))
    return 0


# --- gog transport: send now, for callers with no Claude session -----------

def _gog_message_id(stdout):
    """A Gmail message id out of `gog -j` output, or None. Best-effort by design:
    the id is provenance, never the success signal - gog's exit code is that. The
    JSON shape is not pinned down here, so any id-ish string found anywhere in it
    counts and an unparseable stdout simply omits the field."""
    try:
        data = json.loads(stdout or "")
    except Exception:
        return None
    queue = [data]
    while queue:
        node = queue.pop(0)
        if isinstance(node, dict):
            for k in ("id", "messageId", "message_id"):
                v = node.get(k)
                if isinstance(v, str) and v:
                    return v
            queue.extend(node.values())
        elif isinstance(node, list):
            queue.extend(node)
    return None


def send_via_gog(email):
    """Deliver ONE composed email with `gog gmail send`. Returns (ok, status_line,
    record) where record is the notify_results.jsonl line for the attempt. Never
    raises: a transport fault is an outcome, not an exception, exactly as the
    session transport's `record-send ... fail` is.

    The body goes through --body-file rather than --body: round bodies run to
    thousands of characters and carry newlines, and an argv-sized body is the
    kind of thing that works until the first long retro."""
    binary = gog_bin()
    if not binary:
        err = "gog not found (looked at %s and on PATH)" % _GOG_PREFERRED
        return False, "FAILED via gog: " + err, _send_record(
            email["id"], "fail", GOG_TRANSPORT, error=err)

    sender = gog_from_account()
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", prefix="notify-gog-", suffix=".txt",
                                         delete=False, encoding="utf-8") as f:
            f.write(email.get("body") or "")
            path = f.name
        cmd = [binary, "gmail", "send", "--no-input", "-j",
               "--to", email["to"], "--subject", email.get("subject") or "",
               "--body-file", path]
        if sender:
            cmd += ["-a", sender]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=_GOG_TIMEOUT)
        if r.returncode == 0:
            mid = _gog_message_id(r.stdout)
            return True, ("SENT via gog gmail send%s" % ((" (message %s)" % mid) if mid else "")), \
                _send_record(email["id"], "ok", GOG_TRANSPORT, message_id=mid)
        err = (r.stderr or r.stdout or "").strip()[-400:] or ("gog exited %d" % r.returncode)
        return False, "FAILED via gog (exit %d): %s" % (r.returncode, err), _send_record(
            email["id"], "fail", GOG_TRANSPORT, error="exit %d: %s" % (r.returncode, err))
    except Exception as e:
        # A timeout, a missing binary that vanished between the check and the
        # run, an unwritable tmp dir: recorded as a failure and the round goes on.
        err = "%s: %s" % (type(e).__name__, e)
        return False, "FAILED via gog: " + err, _send_record(
            email["id"], "fail", GOG_TRANSPORT, error=err)
    finally:
        if path:
            try:
                os.remove(path)
            except Exception:
                pass


def flush_pending_emails(records):
    """Send every composed email with gog and CLEAR the queue. Appends each
    attempt's result line to `records` for the caller to write after the round's
    own record, and returns one status line per email.

    Clearing matters: with the queue drained, pending_email_block() prints
    nothing, so a GMAIL SEND REQUIRED block can never appear alongside a gog
    send and no session can deliver the same mail a second time."""
    lines = []
    for e in list(_PENDING_EMAILS):
        ok, status, rec = send_via_gog(e)
        records.append(rec)
        lines.append("%s (%s): %s" % (e["channel"], e["to"], status))
    del _PENDING_EMAILS[:]
    return lines


def _diagnose(raw, body, url, cfg_path):
    """Returns (fault_code, plain-English diagnosis + fix command)."""
    # Lead with the PLAIN-ENGLISH diagnosis and the exact fix. The HTTP status alone
    # is actively misleading here: 404 and 400 are both ngrok faults with opposite
    # remedies, and a round that guesses wrong sends someone chasing the wrong thing.
    # The distinguishing information is the ngrok code in the response BODY.
    if "ERR_NGROK_8012" in body:
        return "8012", (
            "NOT DELIVERED - THE LINE BOT IS DOWN (ngrok ERR_NGROK_8012)\n"
            "      The tunnel and the URL are FINE. Do NOT change the URL.\n"
            "      FIX:    cd ~/dev/line-bot && npm start        (it listens on port 3000)\n"
            "      CHECK:  curl -s %s/   -> should print: LINE bot is running.\n"
            "      The Chinese message was composed correctly and was NOT sent. [%s]"
            % (url.rsplit("/", 1)[0], raw))

    if "ERR_NGROK_3200" in body:
        return "3200", (
            "NOT DELIVERED - THE NGROK TUNNEL IS OFFLINE (ERR_NGROK_3200)\n"
            "      ngrok free issues a NEW hostname every restart, so the saved URL is dead.\n"
            "      Auto-heal already tried resyncing from %s and either couldn't reach it\n"
            "      or the retry itself failed - see above.\n"
            "      MANUAL FIX: 1) ngrok http 3000\n"
            "              2) copy the new https://....ngrok-free.app address\n"
            "              3) set webhook_zh.url to it in %s\n"
            "      (the LINE bot itself may be fine - this is the public address only)\n"
            "      The Chinese message was composed correctly and was NOT sent. [%s]"
            % (NGROK_LOCAL_API, cfg_path, raw))

    m = re.search(r"ERR_NGROK_\d+", body)
    if m:
        return "ngrok_other", (
            "NOT DELIVERED - ngrok returned %s, so the fault is in the tunnel or the\n"
            "      service behind it, NOT in the message. Check the bot on port 3000 and the\n"
            "      tunnel, then retry. The Chinese message was composed correctly. [%s]"
            % (m.group(0), raw))

    # The bot (index.js /send) reached LINE's Messaging API and LINE itself rejected the
    # push - not an ngrok fault at all. The bot forwards LINE's own status/message in the
    # response body precisely so this is distinguishable from every other failure mode.
    line_status, line_msg = None, ""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict) and parsed.get("lineStatus"):
            line_status = str(parsed["lineStatus"])
            line_msg = str(parsed.get("lineMessage") or "")
    except Exception:
        pass
    if line_status:
        if line_status == "429" and "monthly limit" in line_msg.lower():
            return "line_quota", (
                "NOT DELIVERED - LINE'S MONTHLY MESSAGE QUOTA IS EXHAUSTED (LINE API 429)\n"
                "      The bot and the tunnel are BOTH fine - this is LINE's own send quota,\n"
                "      not a transport fault. No retry, resync, or restart will fix this.\n"
                "      CHECK:  curl -s -H \"Authorization: Bearer $CHANNEL_ACCESS_TOKEN\" \\\n"
                "                https://api.line.me/v2/bot/message/quota/consumption\n"
                "      FIX:    wait for the plan's monthly reset, or upgrade the LINE Official\n"
                "              Account's messaging plan in the LINE Developers console.\n"
                "      The Chinese message was composed correctly and was NOT sent. [%s]" % raw)
        return "line_api_error", (
            "NOT DELIVERED - LINE's own API rejected the push (HTTP %s: %s)\n"
            "      The bot and the tunnel are both fine - LINE rejected the send. Check the\n"
            "      channel access token, and whether the bot is still in the group.\n"
            "      The Chinese message was composed correctly and was NOT sent. [%s]"
            % (line_status, line_msg or "no message given", raw))

    if "400" in raw:
        return "payload_400", (
            "NOT DELIVERED - the LINE bot rejected the PAYLOAD (no ngrok error present).\n"
            "      This one really is the message, not the transport - check the message\n"
            "      field is a non-empty string. [%s]" % raw)

    return "unreachable", (
        "NOT DELIVERED - %s\n"
        "      No ngrok error code in the response, so this is not a known tunnel fault.\n"
        "      Check the bot on port 3000, then the tunnel." % raw)


# A LINE text message holds 5000 characters and one push carries at most 5 of
# them. The bot splits an oversized "message" the same way (line-bot/lib/
# bubbles.js) - this is here so the flush can report the split before sending,
# and so a combined digest arrives as deliberate bubbles rather than whatever
# the far side decides.
LINE_MAX_BUBBLE_CHARS = 5000
LINE_MAX_BUBBLES = 5
TRUNCATION_NOTE = "\n…(truncated)"


def split_bubbles(text, max_chars=LINE_MAX_BUBBLE_CHARS, max_bubbles=LINE_MAX_BUBBLES):
    """Split text into bubbles on line boundaries. Only a single line longer
    than max_chars is ever cut mid-line; past max_bubbles the content cannot be
    delivered at all, so the last bubble says so instead of trailing off."""
    bubbles = []
    current = None                      # None = no bubble open; "" is an open, empty one
    for line in str(text).split("\n"):
        if len(line) > max_chars:
            if current is not None:
                bubbles.append(current)
            pieces = [line[i:i + max_chars] for i in range(0, len(line), max_chars)]
            bubbles.extend(pieces[:-1])
            current = pieces[-1]
            continue
        candidate = line if current is None else current + "\n" + line
        if len(candidate) <= max_chars:
            current = candidate
            continue
        bubbles.append(current)
        current = line
    if current is not None:
        bubbles.append(current)
    bubbles = [b for b in bubbles if b != ""]       # LINE rejects an empty text message
    if len(bubbles) > max_bubbles:
        bubbles = bubbles[:max_bubbles]
        bubbles[-1] = bubbles[-1][:max_chars - len(TRUNCATION_NOTE)] + TRUNCATION_NOTE
    return bubbles


def send_to_line(text, allow_resync=True):
    """Core send/resync/retry logic, shared by real sends and --selftest.

    text is a single string, or a list of up to 5 strings - one bubble each,
    delivered in ONE push (and one API call). A one-element list serialises as
    today's {"message": ...} so the trade path and --selftest are unchanged.

    text=None sends a probe payload with no "message" key at all - the bot
    rejects it with 400 "message is required" after validating the API key,
    so nothing is ever delivered to the group.

    Returns (ok, info, fault_code). fault_code is None on success.
    """
    global WEBHOOK_URL
    payload = {"target": "group"}
    parts = ([text] if text else []) if isinstance(text, str) else [p for p in (text or []) if p]
    if len(parts) == 1:
        payload["message"] = parts[0]
    elif parts:
        payload["messages"] = parts

    ok, raw, body = _attempt(WEBHOOK_URL, WEBHOOK_KEY, payload)
    if ok:
        return True, raw, None

    fault, diagnosis = _diagnose(raw, body or "", WEBHOOK_URL, _CFG_PATH)

    if fault == "3200" and allow_resync:
        new_url = resync_ngrok_url(WEBHOOK_URL)
        if new_url:
            ok2, raw2, body2 = _attempt(new_url, WEBHOOK_KEY, payload)
            if ok2:
                return True, raw2 + " [auto-healed: ngrok URL resynced to %s]" % new_url, None
            fault2, diagnosis2 = _diagnose(raw2, body2 or "", new_url, _CFG_PATH)
            return False, diagnosis2 + ("\n      (auto-heal: resynced URL to %s, retried, still failing)" % new_url), fault2
        return False, diagnosis + "\n      (auto-heal: could not resync - ngrok local API unreachable or ambiguous)", fault

    return False, diagnosis, fault


def send_webhook(text, mode="send", fund_label=""):
    if mode != "send":
        return "DRY RUN (%d chars)" % len(text)
    if not WEBHOOK_ON:
        return "SKIPPED (disabled in notify_config.json)"
    ok, info, fault = send_to_line(text, allow_resync=True)
    if ok:
        return info
    alert_result = maybe_send_alert(fault, info, fund_label)
    return info + "\n      " + alert_result


# --- batched slots: spool now, one push per slot later --------------------
# Five funds x (brief + wrap + retro) is up to 15 LINE pushes a trading day
# against a 200/month quota - exhausted on the 14th trading day in both
# September and October. With webhook_zh.batch.enabled, those kinds are written
# to a per-day, per-slot spool and ops/notify_flush.py sends ONE push per slot.
# Nothing about email changes, and trade notices are never batched: they are the
# one time-sensitive kind, and they measure ~1.2 pushes a day.
_BATCH = _WH.get("batch") or {}
SLOT_OF_KIND = {"brief": "pre", "wrap": "post", "retro": "post"}
SLOTS = ("pre", "post")
KIND_ORDER = {"brief": 0, "wrap": 0, "retro": 1}      # wrap before retro within a fund
MARKET_TZ = "America/New_York"
_DEFAULT_SPOOL_DIR = os.path.join(OPS_DIR, ".notify_spool")


def batch_enabled():
    return bool(_BATCH.get("enabled"))


def spool_root():
    """Where the slot spool lives. NOTIFY_SPOOL_DIR wins, so a test or a trial
    run can point it at a temp dir; a relative config value is read from ops/."""
    d = os.environ.get("NOTIFY_SPOOL_DIR") or _BATCH.get("spool_dir") or _DEFAULT_SPOOL_DIR
    return d if os.path.isabs(d) else os.path.join(OPS_DIR, d)


def market_date():
    """Today on the funds' clock (US Eastern), not the display timezone: a slot
    is a slot of a US trading day."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(MARKET_TZ)).strftime("%Y-%m-%d")


def slot_for_kind(kind):
    return SLOT_OF_KIND.get(kind)


def slot_dir(slot, date=None, root=None):
    return os.path.join(root or spool_root(), date or market_date(), slot)


def sent_marker(slot, date=None, root=None, lang="zh"):
    """The flush claims this file before it sends; its existence means the slot
    has been dealt with and must never be sent a second time."""
    return os.path.join(slot_dir(slot, date, root), ".sent." + lang)


def spool_path(fund_key, kind, slot=None, date=None, root=None, lang="zh"):
    slot = slot or slot_for_kind(kind)
    return os.path.join(slot_dir(slot, date, root), "%s.%s.%s.txt" % (fund_key, kind, lang))


def spool_webhook(fund_key, text, kind, slot=None, date=None, root=None, lang="zh"):
    """Write this fund's block for the slot - atomically, and to a path keyed by
    kind, so a re-run of the same round rewrites its own file instead of adding
    a second copy or clobbering the other kind in the slot."""
    path = spool_path(fund_key, kind, slot, date, root, lang)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return "SPOOLED (%s slot, %d chars, %s)" % (slot or slot_for_kind(kind), len(text),
                                                os.path.basename(path))


def dispatch_webhook(fund_key, p, mode="send", fund_label=""):
    """The Chinese channel for one payload: spooled into its slot, or pushed now
    (a trade, an unbatched kind, or an item that arrived after its slot was
    already flushed - late news is still news, so it goes on its own)."""
    text = p.get("body_zh") or ""
    kind = payload_kind(p)
    # An unknown fund key is pushed, not spooled: the flush reads the fleet by
    # FUND_LABEL, so a block filed under a name it does not know would never be
    # picked up again.
    batchable = batch_enabled() and text.strip() and fund_key in FUND_LABEL
    slot = slot_for_kind(kind) if batchable else None
    if slot is None:
        return send_webhook(text, mode, fund_label)
    if mode != "send":
        return "DRY RUN (%d chars, would spool to %s)" % (len(text),
                                                          spool_path(fund_key, kind, slot))
    if not WEBHOOK_ON:
        return "SKIPPED (disabled in notify_config.json)"
    if os.path.exists(sent_marker(slot)):
        return "LATE (%s slot already flushed) - sent on its own: %s" % (
            slot, send_webhook(text, mode, fund_label))
    try:
        return spool_webhook(fund_key, text, kind, slot)
    except Exception as e:
        # A spool fault must not lose a notification: push it instead.
        return "SPOOL FAILED (%s) - sent directly: %s" % (e, send_webhook(text, mode, fund_label))


# --- email fallback spool: resend via gog what a session could not send ------
# 2026-11-15, after Nov 13: the Gmail connector failed or hung from 09:02 to at
# least 09:24 ET, three pre-market briefs failed their one send_message attempt,
# and the English body existed nowhere notify tooling could reach once each
# session ended. Every email handed to a session is now copied here; `record-send
# ok` removes the copy; the flush job resends what is left through gog, which
# the headless in-app trader has used since Nov 5. Same spool root as the LINE
# slots (NOTIFY_SPOOL_DIR wins), same 14-day prune.
EMAIL_SPOOL_SUBDIR = "email"
EMAIL_RESEND_MIN_AGE_S = 15 * 60    # a copy with NO outcome is left this long: the
                                    # session may simply still be sending it
EMAIL_RESEND_MAX_ATTEMPTS = 3       # gog failures before the flush stops trying


def email_spool_dir(date=None, root=None):
    return os.path.join(root or spool_root(), date or market_date(), EMAIL_SPOOL_SUBDIR)


def email_spool_path(email_id, date=None, root=None):
    return os.path.join(email_spool_dir(date, root), email_id + ".json")


def spool_pending_emails(date=None, root=None):
    """Write a copy of every email about to be handed to the session. Returns
    status lines for the round report; never raises - the hand-off itself still
    happens, a spool fault only means a failed send stays failed as before."""
    if not _PENDING_EMAILS:
        return []
    try:
        d = email_spool_dir(date, root)
        os.makedirs(d, exist_ok=True)
        for e in _PENDING_EMAILS:
            path = os.path.join(d, e["id"] + ".json")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(e, f, ensure_ascii=False)
            os.replace(tmp, path)
        # Deliberately not "email-..." and no "fail": notify_history.py and the
        # bots' STEP 5 read the per-channel lines, and this is not a channel.
        return ["fallback copy: %d email(s) kept in %s (the flush job resends through gog "
                "whatever the session reports as undelivered; nothing for the session to do)"
                % (len(_PENDING_EMAILS), d)]
    except Exception as e:
        return ["WARNING: fallback copy not written (%s) - an undelivered send stays undelivered" % e]


def unspool_email(email_id, root=None):
    """Remove the spooled copy of one email, whatever day it was filed under.
    Returns how many files were removed."""
    n = 0
    pattern = os.path.join(root or spool_root(), "*", EMAIL_SPOOL_SUBDIR, email_id + ".json")
    for path in glob.glob(pattern):
        try:
            os.remove(path)
            n += 1
        except OSError:
            pass
    return n


def _send_outcomes(results_path=None):
    """email_id -> [(outcome, transport), ...] from every gmail_send line."""
    out = {}
    try:
        with open(results_path or _RESULTS_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("event") == "gmail_send" and r.get("email_id"):
                    out.setdefault(r["email_id"], []).append((r.get("outcome"), r.get("transport")))
    except OSError:
        pass
    return out


def resend_spooled_emails(root=None, min_age_s=EMAIL_RESEND_MIN_AGE_S, now=None, dry_run=False):
    """One pass over every spooled email copy, all days. Resend through gog when
    the id has a recorded `fail` and no `ok`, or when it has no outcome at all and
    the copy is older than min_age_s. Remove a copy whose id already has an `ok`.
    Stop after EMAIL_RESEND_MAX_ATTEMPTS gog failures. Returns (all_ok, lines)."""
    root = root or spool_root()
    now = time.time() if now is None else now
    outcomes = _send_outcomes()
    paths = sorted(glob.glob(os.path.join(root, "*", EMAIL_SPOOL_SUBDIR, "*.json")))
    lines, failed = [], 0
    for path in paths:
        eid = os.path.basename(path)[:-len(".json")]
        seen = outcomes.get(eid, [])
        if any(o == "ok" for o, _t in seen):
            try:
                os.remove(path)
            except OSError:
                pass
            lines.append("%s: already sent - spool copy removed" % eid)
            continue
        gog_fails = sum(1 for o, t in seen if o == "fail" and t == GOG_TRANSPORT)
        if gog_fails >= EMAIL_RESEND_MAX_ATTEMPTS:
            lines.append("%s: GAVE UP after %d gog failures - copy left in %s"
                         % (eid, gog_fails, os.path.dirname(path)))
            failed += 1
            continue
        if seen:
            why = "recorded fail"
        else:
            try:
                age = now - os.stat(path).st_mtime
            except OSError:
                continue
            if age < min_age_s:
                lines.append("%s: no outcome recorded yet (%d s old) - waiting" % (eid, age))
                continue
            why = "no outcome recorded after %d min" % (age // 60)
        try:
            with open(path, encoding="utf-8") as f:
                email = json.load(f)
        except Exception as e:
            lines.append("%s: unreadable spool copy (%s) - skipped" % (eid, e))
            failed += 1
            continue
        if dry_run:
            lines.append("%s: WOULD RESEND via gog (%s) to %s: %s"
                         % (eid, why, email.get("to"), email.get("subject")))
            continue
        ok, status, rec = send_via_gog(email)
        rec["resend"] = why
        try:
            _append_result(rec)
        except Exception as e:
            lines.append("WARNING: could not record the resend of %s (%s)" % (eid, e))
        if ok:
            try:
                os.remove(path)
            except OSError:
                pass
        else:
            failed += 1
        lines.append("%s (%s): %s [%s]" % (eid, email.get("to"), status, why))
    return failed == 0, lines


# --- selftest --------------------------------------------------------------

def selftest():
    print("NOTIFY SELFTEST - no message will be delivered to the LINE group, and no "
          "email will be sent on either transport")
    print("  config: %s" % _CFG_PATH)
    print("  email transport: %s" % email_transport())
    print("  url:    %s" % WEBHOOK_URL)
    ok, info, fault = send_to_line(None, allow_resync=True)
    print("  " + info.replace("\n", "\n  "))
    if fault == "payload_400":
        print("RESULT: PASS - auth + transport OK (bot correctly rejected the empty probe)")
        return 0
    if ok:
        print("RESULT: UNEXPECTED - server accepted a payload with no message field; check /send validation")
        return 1
    alert_result = maybe_send_alert(fault, info, "selftest probe")
    print("  " + alert_result)
    # --selftest never delivers mail on either transport. On "session" the block
    # below is a hand-off the human reads and decides about; on "gog" a send
    # would be immediate and real, so the alert is described and dropped.
    if email_transport() == "gog":
        print("  email transport is gog: %d alert email(s) COMPOSED AND NOT SENT "
              "(--selftest never delivers mail; gog: %s)"
              % (len(_PENDING_EMAILS), gog_bin() or "NOT FOUND"))
        for e in _PENDING_EMAILS:
            print("    would send to %s: %s" % (e["to"], e["subject"]))
        del _PENDING_EMAILS[:]
    for line in pending_email_block():
        print(line)
    print("RESULT: FAIL - transport fault (%s); see diagnosis above" % fault)
    return 1


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--selftest":
        sys.exit(selftest())

    # The session reports what the Gmail connector did with a handed-off email.
    # Checked before the arg-count gate so it is reachable with its own flags.
    if len(sys.argv) >= 2 and sys.argv[1] == "record-send":
        import argparse
        ap = argparse.ArgumentParser(prog="notify.py record-send")
        ap.add_argument("email_id")
        ap.add_argument("outcome", choices=["ok", "fail"])
        ap.add_argument("--message-id", dest="message_id")
        ap.add_argument("--error")
        a = ap.parse_args(sys.argv[2:])
        sys.exit(record_send(a.email_id, a.outcome, a.message_id, a.error))

    # The flush job's email pass, runnable by hand after a connector incident.
    if len(sys.argv) >= 2 and sys.argv[1] == "resend-emails":
        import argparse
        ap = argparse.ArgumentParser(prog="notify.py resend-emails")
        ap.add_argument("--dry-run", action="store_true",
                        help="list what would be resent; send nothing, change nothing")
        a = ap.parse_args(sys.argv[2:])
        ok, lines = resend_spooled_emails(dry_run=a.dry_run)
        print("EMAIL RESEND (gog fallback)%s:" % (" - DRY RUN" if a.dry_run else ""))
        for line in lines or ["nothing spooled"]:
            print("  " + line)
        sys.exit(0 if ok else 1)

    if len(sys.argv) != 3:
        print("usage: NOTIFY_MODE=send|dry notify.py <fund_key> <payload.json>")
        print("       notify.py record-send <email_id> ok|fail "
              "[--message-id ID] [--error WHY]")
        print("       notify.py resend-emails [--dry-run]")
        print("       notify.py --selftest")
        sys.exit(2)
    key, path = sys.argv[1], sys.argv[2]
    mode = os.environ.get("NOTIFY_MODE", "send")   # send | dry
    label = FUND_LABEL.get(key, key)
    try:
        p = json.load(open(path))
    except Exception as e:
        print("NOTIFY FAILED: cannot read payload: %s" % e)
        sys.exit(1)

    kind = payload_kind(p)
    results = []
    mails = [("email-en", "en", RECIPIENT_EN, p.get("subject_en") or label, p.get("body_en") or "")]
    ja_skip = ja_skip_reason(p)
    if ja_skip:
        results.append("email-ja (%s): SKIPPED (%s)" % (RECIPIENT_JA, ja_skip))
    else:
        mails.append(("email-ja", "ja", RECIPIENT_JA, p.get("subject_ja") or label, p.get("body_ja") or ""))

    # Email is composed, logged and handed back - never sent from here.
    for tag, code, to, subj, body in mails:
        if mode != "send":
            results.append("%s (%s): DRY RUN (subject %d chars, body %d chars)"
                           % (tag, to, len(subj), len(body)))
            continue
        _eid, status = compose_email(to, subj, body, tag, fund_key=key, kind=kind, code=code)
        results.append("%s (%s): %s" % (tag, to, status))

    results.append("webhook-zh: %s" % dispatch_webhook(key, p, mode, label))

    # Anything that is not an explicit "send" keeps the payload. The old "draft"
    # mode is gone with Mail.app, and a typo'd NOTIFY_MODE must not delete a
    # round's notification with nothing composed and nothing handed over.
    if mode != "send":
        _record(key, label, mode, p, results)
        print("NOTIFY DRY RUN for %s (payload kept, NOTIFY_MODE=%s):" % (label, mode))
        for r in results:
            print("  " + r)
        return

    # Captured BEFORE a gog flush drains the queue, so the round's record still
    # lists every email either transport dealt with.
    emails = [{k: e[k] for k in ("id", "channel", "to", "subject")} for e in _PENDING_EMAILS]
    # The gog transport sends here and now (no session to hand back to). Anything
    # composed downstream of the webhook - including a LINE-fault alert email -
    # is in the queue by this point, so it goes out too.
    send_records = []
    transport = email_transport()
    if transport == "gog" and _PENDING_EMAILS:
        results.extend(flush_pending_emails(send_records))
    elif _PENDING_EMAILS:
        # Session transport: the session gets one attempt; this copy is what the
        # flush job resends through gog if that attempt is recorded as fail.
        results.extend(spool_pending_emails())
    try:
        os.remove(path)
        results.append("payload file removed (the round's email and LINE content is "
                       "already composed; nothing later needs the payload)")
    except Exception as e:
        results.append("WARNING: could not remove payload %s (%s) - delete it so a later round does not reuse it" % (path, e))
    _record(key, label, mode, p, results, emails)
    for rec in send_records:
        try:
            _append_result(rec)
        except Exception as e:
            results.append("WARNING: could not record a gog send outcome (%s)" % e)
    print("NOTIFY RESULTS for %s:" % label)
    for r in results:
        print("  " + r)
    for line in pending_email_block():
        print(line)


if __name__ == "__main__":
    main()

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

Replaces the old per-channel sequence (two Mail AppleScripts + a curl), and
DELETES the payload file when done so a stale copy is never picked up by a
later round - see the ai-fund-notify-dedupe note.

Chinese channel (LINE via ngrok) self-heals and self-reports:
  - If the ngrok tunnel rotated (ERR_NGROK_3200), it looks up the CURRENT
    public URL from the ngrok agent's local API, re-points notify_config.json
    at it, and retries once - no human involved.
  - If delivery still fails (bot down = ERR_NGROK_8012, or anything else),
    it sends a deduplicated alert email (one per distinct fault per hour) to
    alert_email with the plain-English diagnosis and fix command. The alert
    is best-effort: if it fails, it fails quietly and never blocks the round.

--selftest exercises the whole path (auth, transport, resync-and-retry)
without ever delivering a real LINE message: it POSTs a payload with no
"message" field, which the bot always rejects with 400 "message is
required" AFTER validating the API key - identical to the safe manual probe
(`curl -X POST .../send` with body `{}`). See NGROK_RUNBOOK.md.
"""
import json, os, re, subprocess, sys, time, urllib.error, urllib.request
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
              "bold": "Bold AI Fund", "rocket": "Rocket AI Fund"}

_ALERT_SUBJECTS = {
    "3200": "AI fund: Chinese notification NOT delivered — ngrok tunnel offline",
    "8012": "AI fund: Chinese notification NOT delivered — LINE bot is down",
    "line_quota": "AI fund: Chinese notification NOT delivered — LINE monthly quota exhausted",
    "line_api_error": "AI fund: Chinese notification NOT delivered — LINE API rejected the message",
}
_DEFAULT_ALERT_SUBJECT = "AI fund: Chinese notification NOT delivered — transport fault"


def as_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


MAIL_PROBE_SECS = 12      # how long Mail gets to answer "are you alive"
MAIL_SEND_SECS = 45       # how long one hand-off to Mail may take
MAIL_CONFIRM_SECS = 75    # how long we wait for messages to LEAVE the outbox


def _osa(script, timeout):
    """Run AppleScript; never raise. Returns (ok, stdout_or_error)."""
    try:
        r = subprocess.run(["osascript", "-"], input=script, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "Mail did not respond within %ds" % timeout
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)
    if r.returncode != 0:
        return False, (r.stderr or "").strip()[:200]
    return True, (r.stdout or "").strip()


def mail_alive():
    """Mail.app hung on 2026-09-22/23 (AppleEvent timed out) and every round
    that called it blocked for minutes, then improvised. Ask first, briefly."""
    ok, out = _osa('with timeout of %d seconds\n tell application "Mail" to get name\nend timeout\n'
                   % MAIL_PROBE_SECS, MAIL_PROBE_SECS + 5)
    return ok, out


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


def send_mail(to, subject, body, mode="send"):
    """Hand one message to Mail. Returns 'handed' / 'drafted' / 'FAILED: ...'.
    'handed' is NOT delivery - confirm_left_outbox() decides that."""
    if mode == "dry":
        return "DRY RUN (subject %d chars, body %d chars)" % (len(subject), len(body))
    tail = "  send m\n" if mode == "send" else "  -- draft only, not sent\n"
    script = (
        'with timeout of %d seconds\n'
        'tell application "Mail"\n'
        '  set m to make new outgoing message with properties '
        '{subject:%s, content:%s, visible:false}\n'
        '  tell m to make new to recipient at end of to recipients '
        'with properties {address:%s}\n'
        '%s'
        'end tell\n'
        'end timeout\n' % (MAIL_SEND_SECS, as_str(subject), as_str(body), as_str(to), tail)
    )
    ok, out = _osa(script, MAIL_SEND_SECS + 10)
    if not ok:
        return "FAILED: " + out
    return "handed" if mode == "send" else "drafted"


def outbox_subjects():
    ok, out = _osa('with timeout of 15 seconds\n tell application "Mail"\n'
                   '  set AppleScript\'s text item delimiters to "\\n"\n'
                   '  return (subject of messages of mailbox "Outbox") as text\n'
                   ' end tell\nend timeout\n', 25)
    if not ok:
        return None
    return [x for x in out.split("\n") if x.strip()]


def confirm_left_outbox(subjects):
    """Poll until none of `subjects` is still sitting in Mail's Outbox.
    Returns the list of subjects that never left (empty = all delivered)."""
    pending = [x for x in subjects if x]
    deadline = time.time() + MAIL_CONFIRM_SECS
    while pending and time.time() < deadline:
        time.sleep(5)
        box = outbox_subjects()
        if box is None:
            continue
        pending = [x for x in pending if x in box]
    return pending


def pull_from_outbox(subject):
    """Remove a stuck message so a fallback send cannot become a duplicate
    when Mail recovers later."""
    _osa('with timeout of 20 seconds\n tell application "Mail"\n'
         '  delete (every message of mailbox "Outbox" whose subject is %s)\n'
         ' end tell\nend timeout\n' % as_str(subject), 30)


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
    email. Never raises and never blocks the round - if this fails, the
    trading round must proceed regardless."""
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
        result = send_mail(ALERT_RECIPIENT, subject, body, mode="send")
        if not result.startswith("FAILED"):
            # Only dedup on an actual send - a Mail hiccup shouldn't buy an hour of
            # silence on the one channel meant to be LOUD when something breaks.
            state[key] = now
            _save_alert_state(state)
        return "alert email (%s): %s" % (ALERT_RECIPIENT, result)
    except Exception as e:
        return "alert email FAILED silently (round continues): %s" % e


# --- transport: attempt, diagnose, retry-after-resync ---------------------

def _attempt(url, key, payload):
    """POST payload to url. Returns (ok, info, body) where info is the
    success string on ok, or str(exception) on failure; body is the raw
    HTTP response body on failure (used to find the ngrok error code)."""
    data = json.dumps(payload).encode()
    # 2026-10-16: transient faults get a short backoff. 502/503/504 are the tunnel or the
    # bot restarting; 429 is retried UNLESS the body carries LINE's own monthly-quota text,
    # which no retry can fix. Three attempts at most so a round never stalls on notify.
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
            transient = code in (502, 503, 504) or (code == 429 and "monthly limit" not in body.lower())
            if transient and i < len(delays) - 1:
                time.sleep(delays[i])
                continue
            note = " (gave up after %d attempts)" % (i + 1) if i else ""
            return False, str(e)[:120] + note, body


# --- Mail hand-off lock (2026-10-16) ------------------------------------------
# Four funds post their wrap at the same minute; concurrent AppleScript hand-offs to Mail
# were the suspected cause of the lost-output / stuck-outbox cases. One sender at a time.
_MAIL_LOCK_PATH = os.path.join(OPS_DIR, ".notify_mail.lock")
_MAIL_LOCK_WAIT = 90


def _acquire_mail_lock():
    """Returns (fd, note). Never blocks longer than _MAIL_LOCK_WAIT; on timeout the send
    goes ahead unlocked and the note says so, because a missed email is worse than a race."""
    import fcntl
    fd = open(_MAIL_LOCK_PATH, "a+")
    deadline = time.time() + _MAIL_LOCK_WAIT
    waited = 0
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd, ("mail lock acquired after %ds" % waited if waited else "")
        except OSError:
            if time.time() > deadline:
                return fd, "mail lock NOT acquired within %ds - sending anyway" % _MAIL_LOCK_WAIT
            time.sleep(2)
            waited += 2


def _release_mail_lock(fd):
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()
    except Exception:
        pass


_RESULTS_PATH = os.path.join(OPS_DIR, "notify_results.jsonl")


def _record(key, label, mode, p, results):
    """One JSON line per notify call, so delivery can be verified when stdout is lost."""
    try:
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "fund": key, "label": label,
               "mode": mode, "kind": payload_kind(p), "subject_en": (p.get("subject_en") or "")[:120],
               "results": results}
        with open(_RESULTS_PATH, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + chr(10))
    except Exception as e:
        results.append("WARNING: could not write notify_results.jsonl (%s)" % e)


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


def send_to_line(text, allow_resync=True):
    """Core send/resync/retry logic, shared by real sends and --selftest.

    text=None sends a probe payload with no "message" key at all - the bot
    rejects it with 400 "message is required" after validating the API key,
    so nothing is ever delivered to the group.

    Returns (ok, info, fault_code). fault_code is None on success.
    """
    global WEBHOOK_URL
    payload = {"target": "group"}
    if text:
        payload["message"] = text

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


# --- selftest --------------------------------------------------------------

def selftest():
    print("NOTIFY SELFTEST - no message will be delivered to the LINE group")
    print("  config: %s" % _CFG_PATH)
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
    print("RESULT: FAIL - transport fault (%s); see diagnosis above" % fault)
    return 1


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--selftest":
        sys.exit(selftest())

    if len(sys.argv) != 3:
        print("usage: NOTIFY_MODE=send|draft|dry notify.py <fund_key> <payload.json>")
        print("       notify.py --selftest")
        sys.exit(2)
    key, path = sys.argv[1], sys.argv[2]
    mode = os.environ.get("NOTIFY_MODE", "send")   # send | draft | dry
    label = FUND_LABEL.get(key, key)
    try:
        p = json.load(open(path))
    except Exception as e:
        print("NOTIFY FAILED: cannot read payload: %s" % e)
        sys.exit(1)

    results = []
    fallback = []   # channels the round must re-send via the Gmail connector
    mails = [("email-en", "en", RECIPIENT_EN, p.get("subject_en") or label, p.get("body_en") or "")]
    ja_skip = ja_skip_reason(p)
    if ja_skip:
        # Skipped up front so ja can never land in the fallback list.
        results.append("email-ja (%s): SKIPPED (%s)" % (RECIPIENT_JA, ja_skip))
    else:
        mails.append(("email-ja", "ja", RECIPIENT_JA, p.get("subject_ja") or label, p.get("body_ja") or ""))
    _lock_fd, _lock_note = (None, "") if mode == "dry" else _acquire_mail_lock()
    if _lock_note:
        results.append("mail: " + _lock_note)
    alive, why = (True, "") if mode == "dry" else mail_alive()
    handed = []
    for tag, code, to, subj, body in mails:
        if not alive:
            results.append("%s (%s): NOT SENT - Mail.app is not responding (%s)" % (tag, to, why))
            fallback.append(code)
            continue
        r = send_mail(to, subj, body, mode)
        if r == "handed":
            handed.append((tag, code, to, subj))
        else:
            results.append("%s (%s): %s" % (tag, to, r))
            if r.startswith("FAILED"):
                fallback.append(code)
    if handed:
        stuck = confirm_left_outbox([h[3] for h in handed])
        for tag, code, to, subj in handed:
            if subj in stuck:
                pull_from_outbox(subj)
                results.append("%s (%s): NOT SENT - still in Mail's outbox after %ds; "
                               "pulled from the outbox so a fallback cannot duplicate it"
                               % (tag, to, MAIL_CONFIRM_SECS))
                fallback.append(code)
            else:
                results.append("%s (%s): sent (confirmed: left Mail's outbox)" % (tag, to))
    if _lock_fd is not None:
        _release_mail_lock(_lock_fd)
    if fallback:
        results.append("EMAIL FALLBACK NEEDED: %s - send these with the Gmail connector "
                       "send_message (NOT create_draft), using %s from the payload"
                       % (",".join(fallback),
                          " and ".join("subject_%s/body_%s" % (c, c) for c in fallback)))
    results.append("webhook-zh: %s" % send_webhook(p.get("body_zh") or "", mode, label))

    if mode == "dry":
        _record(key, label, mode, p, results)
        print("NOTIFY DRY RUN for %s (payload kept):" % label)
        for r in results:
            print("  " + r)
        return
    if fallback:
        results.append("payload file KEPT at %s for the Gmail fallback - delete it after sending" % path)
        _record(key, label, mode, p, results)
        print("NOTIFY RESULTS for %s:" % label)
        for r in results:
            print("  " + r)
        return
    try:
        os.remove(path)
        results.append("payload file removed")
    except Exception as e:
        results.append("WARNING: could not remove payload %s (%s) - delete it so a later round does not reuse it" % (path, e))
    _record(key, label, mode, p, results)
    print("NOTIFY RESULTS for %s:" % label)
    for r in results:
        print("  " + r)


if __name__ == "__main__":
    main()

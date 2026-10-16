#!/usr/bin/env python3
"""2026-10-16 infrastructure batch (audit items). DRY RUN unless --apply. --restore undoes.

notify.py
  * transient-HTTP retry in _attempt: 502/503/504, and 429 unless LINE's own monthly-quota
    message is in the body (that one is final) - 3 attempts, 2s/5s/10s backoff
  * a file lock around the Mail.app section so four funds posting at the same minute hand off
    one at a time instead of colliding in AppleScript
  * every call appends one JSON line to ops/notify_results.jsonl (fund, mode, kind, subject,
    per-channel results) so a round whose stdout is lost (Rocket, Oct 9) still leaves a record
market.py / app.py
  * previous_close is PINNED per ticker per ET trading day the first time it is observed and
    served from the pin afterwards, so the day-P/L baseline cannot flip between quote providers
    mid-session (the ~250 USD drift Rocket logged Sep 23, Oct 1, Oct 8, Oct 9)
"""
import os, re, shutil, sys, datetime, py_compile

ROOT = os.path.expanduser('~/dev/stock-agent')
ARCHIVE = os.path.expanduser('~/Documents/Documents - Mac/Claude/Projects/Stock Finance/memory-archive')
STAMP = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
TAG = 'infra-1016'
F = {
    'notify': os.path.join(ROOT, 'ops', 'notify.py'),
    'market': os.path.join(ROOT, 'src', 'stock_agent', 'data', 'market.py'),
    'app': os.path.join(ROOT, 'src', 'stock_agent', 'web', 'app.py'),
}

ATTEMPT_OLD = '''    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("x-api-key", key)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return True, "sent (HTTP %d)" % r.status, None
    except Exception as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "ignore")[:4000]
        except Exception:
            pass
        return False, str(e)[:120], body
'''
ATTEMPT_NEW = '''    data = json.dumps(payload).encode()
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
'''

LOCK_FUNCS = '''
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

'''

EDITS = [
    ('notify', ATTEMPT_OLD, ATTEMPT_NEW, 1),
    ('notify', '\ndef _diagnose(raw, body, url, cfg_path):\n', LOCK_FUNCS + '\ndef _diagnose(raw, body, url, cfg_path):\n', 1),
    ('notify',
     '    alive, why = (True, "") if mode == "dry" else mail_alive()\n',
     '    _lock_fd, _lock_note = (None, "") if mode == "dry" else _acquire_mail_lock()\n'
     '    if _lock_note:\n'
     '        results.append("mail: " + _lock_note)\n'
     '    alive, why = (True, "") if mode == "dry" else mail_alive()\n', 1),
    ('notify',
     '    if fallback:\n        results.append("EMAIL FALLBACK NEEDED: %s',
     '    if _lock_fd is not None:\n        _release_mail_lock(_lock_fd)\n'
     '    if fallback:\n        results.append("EMAIL FALLBACK NEEDED: %s', 1),
    ('notify',
     '        print("NOTIFY DRY RUN for %s (payload kept):" % label)\n',
     '        _record(key, label, mode, p, results)\n        print("NOTIFY DRY RUN for %s (payload kept):" % label)\n', 1),
    ('notify',
     '\n    print("NOTIFY RESULTS for %s:" % label)\n',
     '\n    _record(key, label, mode, p, results)\n    print("NOTIFY RESULTS for %s:" % label)\n', 1),
    ('notify',
     '        print("NOTIFY RESULTS for %s:" % label)\n',
     '        _record(key, label, mode, p, results)\n        print("NOTIFY RESULTS for %s:" % label)\n', 1),
    ('market',
     '\ndef get_history(ticker: str, start: date, end: date):\n',
     '''
# --- Day baseline pin (2026-10-16) -------------------------------------------
# previous_close came from whichever provider answered (Finnhub pc, else Yahoo fast_info),
# per ticker per call, so the day-P/L baseline could flip between calls. Pin the first
# value seen for each ticker on each ET trading day and serve the pin for the rest of it.
_PIN_PATH = os.environ.get(
    "STOCK_AGENT_DAY_PIN", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", ".day_baseline.json"))
_PIN: dict[str, float] = {}
_PIN_DAY: str | None = None


def _et_today() -> str:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def _pin_load(day: str) -> None:
    global _PIN, _PIN_DAY
    if _PIN_DAY == day:
        return
    _PIN, _PIN_DAY = {}, day
    try:
        import json
        with open(_PIN_PATH) as f:
            saved = json.load(f)
        if saved.get("day") == day:
            _PIN = {k: float(v) for k, v in saved.get("pins", {}).items()}
    except Exception:
        pass


def pinned_previous_close(ticker: str, observed: float | None) -> float | None:
    day = _et_today()
    _pin_load(day)
    t = ticker.strip().upper()
    if t in _PIN:
        return _PIN[t]
    if observed is None or not math.isfinite(observed):
        return observed
    _PIN[t] = float(observed)
    try:
        import json
        tmp = _PIN_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"day": day, "pins": _PIN}, f)
        os.replace(tmp, _PIN_PATH)
    except Exception:
        pass
    return _PIN[t]


def get_history(ticker: str, start: date, end: date):
''', 1),
    ('app', '            prev_close = q.previous_close\n', '            prev_close = pinned_previous_close(pos.ticker, q.previous_close)\n', 1),
    ('app', '        "previous_close": q.previous_close,\n', '        "previous_close": pinned_previous_close(q.ticker, q.previous_close),\n', 1),
]


def ensure_imports(texts):
    m = texts['market']
    for mod in ('math', 'os'):
        if not re.search(r'^import .*\b%s\b' % mod, m, re.M) and not re.search(r'^import %s$' % mod, m, re.M):
            m = re.sub(r'^(from functools import lru_cache)$', r'import %s\n\1' % mod, m, count=1, flags=re.M)
    if not re.search(r'^from datetime import .*\bdatetime\b', m, re.M) and not re.search(r'^import datetime', m, re.M):
        m = 'from datetime import datetime\n' + m
    texts['market'] = m
    a = texts['app']
    if 'pinned_previous_close' not in a.split('def ')[0]:
        # add to the existing market import line
        mm = re.search(r'^from (\.\.data\.market|stock_agent\.data\.market|\.data\.market|\.\.data import market)[^\n]*$', a, re.M)
        if mm and 'import market' not in mm.group(0):
            line = mm.group(0)
            a = a.replace(line, line.rstrip(')') + ', pinned_previous_close' + (')' if line.rstrip().endswith(')') else ''), 1) if 'import (' in line else a.replace(line, line + ', pinned_previous_close', 1)
        else:
            a = a.replace('\nfrom ', '\nfrom stock_agent.data.market import pinned_previous_close\nfrom ', 1)
    texts['app'] = a


def main():
    if '--restore' in sys.argv:
        for k, p in F.items():
            baks = sorted(f for f in os.listdir(ARCHIVE) if f.startswith(os.path.basename(p) + '.' + TAG + '.bak.'))
            if baks:
                shutil.copy2(os.path.join(ARCHIVE, baks[-1]), p); print('restored', p)
        return
    dry = '--apply' not in sys.argv
    texts = {k: open(p, encoding='utf-8').read() for k, p in F.items()}
    problems = []
    for k, old, new, n in EDITS:
        c = texts[k].count(old)
        if c != n:
            problems.append('%s: %d found, expected %d: %r' % (k, c, n, old[:60]))
    if problems:
        print('ABORT:'); [print('  ' + x) for x in problems]; sys.exit(1)
    for k, old, new, n in EDITS:
        texts[k] = texts[k].replace(old, new)
    ensure_imports(texts)
    for k, p in F.items():
        tmp = p + '.patchcheck'
        open(tmp, 'w').write(texts[k])
        try:
            py_compile.compile(tmp, doraise=True)
        finally:
            os.remove(tmp)
    if dry:
        print('DRY RUN OK - all anchors found, all three files compile; re-run with --apply'); return
    for k, p in F.items():
        shutil.copy2(p, os.path.join(ARCHIVE, '%s.%s.bak.%s' % (os.path.basename(p), TAG, STAMP)))
        open(p, 'w', encoding='utf-8').write(texts[k])
        print('patched', p)


if __name__ == '__main__':
    main()

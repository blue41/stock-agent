#!/usr/bin/env python3
"""Bring the whole stack back after a reboot, then report what's up.

    python3 ops/post_reboot.py            # check + fix everything
    python3 ops/post_reboot.py --check    # read-only: report, change nothing

What it does, in order (each step reports OK / FIXED / FAIL):

  1. LINE bot (launchd com.ianlee1.line-bot, :3000) and ngrok
     (com.ianlee1.ngrok, :4040) - kickstarts either one if it isn't answering.
  2. stock-agent server (:8642) - starts it with the same command the fund
     rounds use (ops/round_context.py START_CMD) if it's down.
  3. LINE webhook URL - the free ngrok URL changes on every restart, so this
     reads the live tunnel and re-points LINE's webhook at <tunnel>/webhook
     through the Messaging API (no console visit), then asks LINE to send a
     test event to confirm the bot answers.
  4. notify.py --selftest - exercises the outbound Chinese channel without
     delivering anything; it also re-syncs notify_config.json to the new
     tunnel as a side effect.
  5. Dashboard snapshot - loads the launchd agent
     (com.ianlee.stockagent-snapshot, every 15 min) if it isn't loaded, then
     runs ops/dashboard_snapshot.py once and checks every portfolio landed.
  6. Claude desktop app - the Cowork fund rounds only fire while it runs.

Never touches stock_agent.db and never sends a LINE message to anyone. The
channel access token is read from ~/dev/line-bot/.env and never printed.
Stdlib only, so it runs under the system python3 like the other ops scripts.
"""
import argparse, json, os, re, subprocess, sys, time, urllib.error, urllib.request

HOME = os.path.expanduser("~")
OPS = os.path.dirname(os.path.abspath(__file__))
LINE_BOT_ENV = os.path.join(HOME, "dev", "line-bot", ".env")
UID = os.getuid()

BOT_LABEL, NGROK_LABEL = "com.ianlee1.line-bot", "com.ianlee1.ngrok"
BOT_URL = "http://127.0.0.1:3000/"
NGROK_API = "http://127.0.0.1:4040/api/tunnels"
SERVER_URL = "http://127.0.0.1:8642/api/market"
# Keep in step with ops/round_context.py START_CMD so a later round sees the
# same process/log it would have started itself.
SERVER_START_CMD = ("cd $HOME/dev/stock-agent && nohup .venv/bin/uvicorn "
                    "stock_agent.web.app:app --port 8642 > /tmp/stock-agent-dashboard.log 2>&1 &")
LINE_API = "https://api.line.me/v2/bot/channel/webhook"

results = []  # (status, step, detail)


def report(status, step, detail=""):
    results.append((status, step, detail))
    print("  %-6s %-22s %s" % (status, step, detail))


def http(url, method="GET", body=None, headers=None, timeout=10):
    """Return (status, parsed-json-or-text). status None = no connection."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code, raw = r.status, r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read().decode("utf-8", "ignore")
    except Exception:
        return None, None
    try:
        return code, json.loads(raw)
    except ValueError:
        return code, raw


def wait_until(check, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if check():
            return True
        time.sleep(1)
    return check()


# --- 1. launchd services ---------------------------------------------------

def bot_up():
    code, _ = http(BOT_URL, timeout=3)
    return code == 200


def ngrok_url():
    """The single https tunnel forwarding to :3000, or None (none/ambiguous)."""
    code, data = http(NGROK_API, timeout=3)
    if code != 200 or not isinstance(data, dict):
        return None
    hits = [t["public_url"].rstrip("/") for t in data.get("tunnels") or []
            if str(t.get("public_url", "")).startswith("https://")
            and (t.get("config") or {}).get("addr", "").rstrip("/").endswith(":3000")]
    return hits[0] if len(hits) == 1 else None


def ensure_service(step, label, is_up, fix):
    if is_up():
        return report("OK", step, "running")
    if not fix:
        return report("FAIL", step, "not answering (run without --check to kickstart)")
    subprocess.run(["launchctl", "kickstart", "-k", "gui/%d/%s" % (UID, label)],
                   capture_output=True)
    if wait_until(is_up):
        report("FIXED", step, "kickstarted %s" % label)
    else:
        report("FAIL", step, "still down after kickstart - see ~/Library/Logs/%s/err.log"
               % ("line-bot" if "line-bot" in label else "ngrok"))


# --- 2. stock-agent server -------------------------------------------------

def server_up():
    code, _ = http(SERVER_URL, timeout=5)
    return code == 200


def ensure_server(fix):
    if server_up():
        return report("OK", "stock-agent :8642", "running")
    if not fix:
        return report("FAIL", "stock-agent :8642", "down (the 9:00 ET round would start it)")
    subprocess.run(SERVER_START_CMD, shell=True)
    if wait_until(server_up, 30):
        report("FIXED", "stock-agent :8642", "started (log: /tmp/stock-agent-dashboard.log)")
    else:
        report("FAIL", "stock-agent :8642", "did not come up - see /tmp/stock-agent-dashboard.log")


# --- 3. LINE webhook -------------------------------------------------------

def line_token():
    try:
        for line in open(LINE_BOT_ENV):
            m = re.match(r"\s*CHANNEL_ACCESS_TOKEN\s*=\s*(.*)$", line)
            if m:
                return m.group(1).strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def ensure_webhook(fix):
    tunnel = ngrok_url()
    if not tunnel:
        return report("FAIL", "LINE webhook", "no single https ngrok tunnel to :3000 - can't tell the URL")
    want = tunnel + "/webhook"
    token = line_token()
    if not token:
        return report("FAIL", "LINE webhook", "CHANNEL_ACCESS_TOKEN not found in %s - set %s by hand"
                      % (LINE_BOT_ENV, want))
    auth = {"Authorization": "Bearer " + token}

    code, cur = http(LINE_API + "/endpoint", headers=auth)
    if code != 200 or not isinstance(cur, dict):
        return report("FAIL", "LINE webhook", "couldn't read current endpoint (HTTP %s) - set %s by hand"
                      % (code, want))
    have, active = cur.get("endpoint"), cur.get("active")

    if have != want:
        if not fix:
            return report("FAIL", "LINE webhook", "stale: %s -> should be %s" % (have, want))
        code, body = http(LINE_API + "/endpoint", method="PUT", body={"endpoint": want}, headers=auth)
        if code != 200:
            return report("FAIL", "LINE webhook", "update rejected (HTTP %s: %s) - set %s by hand"
                          % (code, body, want))
        status, detail = "FIXED", "%s (was %s)" % (want, have)
    else:
        status, detail = "OK", want

    # Ask LINE to deliver a test event to the bot: proves tunnel + bot + signature.
    code, test = http(LINE_API + "/test", method="POST", body={"endpoint": want}, headers=auth, timeout=20)
    if code == 200 and isinstance(test, dict) and test.get("success"):
        detail += " - LINE test event delivered"
    else:
        reason = test.get("reason") if isinstance(test, dict) else test
        return report("FAIL", "LINE webhook", "%s set, but LINE's test failed (%s: %s)" % (want, code, reason))
    if active is False:
        detail += " - WARNING: 'Use webhook' is OFF in the LINE console"
    report(status, "LINE webhook", detail)


# --- 4. outbound notify channel -------------------------------------------

def notify_selftest(fix):
    if not fix:
        return report("SKIP", "notify selftest", "skipped in --check (it may rewrite notify_config.json)")
    p = subprocess.run([sys.executable, os.path.join(OPS, "notify.py"), "--selftest"],
                       capture_output=True, text=True, timeout=90)
    tail = (p.stdout.strip().splitlines() or [""])[-1]
    report("OK" if p.returncode == 0 else "FAIL", "notify selftest", tail[:140])
    if p.returncode != 0:
        print(("\n" + p.stdout + p.stderr).replace("\n", "\n      ")[:2000])


# --- 5. dashboard snapshot -------------------------------------------------

SNAPSHOT_LABEL = "com.ianlee.stockagent-snapshot"
SNAPSHOT_PLIST = os.path.join(HOME, "Library", "LaunchAgents", SNAPSHOT_LABEL + ".plist")
SNAPSHOT_SCRIPT = os.path.join(OPS, "dashboard_snapshot.py")
SNAPSHOT_OUT = os.path.join(OPS, ".dashboard_snapshot.json")


def snapshot_loaded():
    return subprocess.run(["launchctl", "print", "gui/%d/%s" % (UID, SNAPSHOT_LABEL)],
                          capture_output=True).returncode == 0


def ensure_snapshot_agent(fix):
    if snapshot_loaded():
        return report("OK", "snapshot agent", "loaded (every 15 min)")
    if not fix:
        return report("FAIL", "snapshot agent", "not loaded (run without --check to load it)")
    p = subprocess.run(["launchctl", "load", "-w", SNAPSHOT_PLIST], capture_output=True, text=True)
    if snapshot_loaded():
        report("FIXED", "snapshot agent", "loaded %s" % SNAPSHOT_LABEL)
    else:
        report("FAIL", "snapshot agent", "load failed: %s" % (p.stderr.strip() or p.stdout.strip())[:120])


def snapshot_now(fix):
    if not fix:
        return report("SKIP", "dashboard snapshot", "skipped in --check (it rewrites %s)"
                      % os.path.basename(SNAPSHOT_OUT))
    p = subprocess.run([sys.executable, SNAPSHOT_SCRIPT], capture_output=True, text=True, timeout=180)
    try:
        snap = json.load(open(SNAPSHOT_OUT))
    except (OSError, ValueError) as e:
        return report("FAIL", "dashboard snapshot", "no readable output (%s) %s" % (e, p.stderr.strip()[-120:]))
    ports = snap.get("portfolios") or {}
    missing = [n for n, v in ports.items() if v is None]
    if p.returncode != 0 or snap.get("error") or missing:
        report("FAIL", "dashboard snapshot", "missing %s - %s" % (missing, snap.get("error")))
    else:
        report("OK", "dashboard snapshot", "%d portfolios written at %s" % (len(ports), snap.get("taken_at")))


# --- 6. Claude app ---------------------------------------------------------

def claude_app():
    # `is running` asks without launching the app (pgrep can miss it from sandboxed shells).
    p = subprocess.run(["osascript", "-e", 'application "Claude" is running'],
                       capture_output=True, text=True)
    running = p.stdout.strip() == "true"
    report("OK" if running else "FAIL", "Claude desktop app",
           "running - Cowork fund rounds can fire" if running
           else "not running - open it or the fund rounds won't fire")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="report only; change nothing")
    fix = not ap.parse_args().check

    print("POST-REBOOT %s" % ("CHECK (read-only)" if not fix else "SETUP"))
    ensure_service("LINE bot :3000", BOT_LABEL, bot_up, fix)
    ensure_service("ngrok :4040", NGROK_LABEL, lambda: ngrok_url() is not None, fix)
    ensure_server(fix)
    ensure_webhook(fix)
    notify_selftest(fix)
    ensure_snapshot_agent(fix)
    snapshot_now(fix)
    claude_app()

    bad = [r for r in results if r[0] == "FAIL"]
    print("\n%s" % ("ALL GOOD" if not bad else "%d problem(s): %s" % (len(bad), ", ".join(r[1] for r in bad))))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()

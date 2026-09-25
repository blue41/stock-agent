# Chinese (LINE) notification channel — runbook

The AI fund notification pipeline sends every brief/trade/wrap/retro to three
channels: English email, Japanese email, and Traditional Chinese to a LINE
group via `~/dev/line-bot` behind an ngrok tunnel. The two email channels are
reliable. The LINE channel has three known failure modes, each now
**self-healing where possible** and **alerting (deduplicated, by email)
where not**.

## How it's supervised

Both processes run under `launchd` (LaunchAgents, so they start at login and
restart on crash):

| Service | Label | Plist |
|---|---|---|
| LINE bot (`node index.js`, port 3000) | `com.ianlee1.line-bot` | `~/Library/LaunchAgents/com.ianlee1.line-bot.plist` |
| ngrok tunnel (`ngrok http 3000`) | `com.ianlee1.ngrok` | `~/Library/LaunchAgents/com.ianlee1.ngrok.plist` |

Logs: `~/Library/Logs/line-bot/{out,err}.log` and `~/Library/Logs/ngrok/{out,err}.log`.

Useful commands:
```bash
launchctl print gui/$(id -u)/com.ianlee1.line-bot   # state, pid, last exit code
launchctl print gui/$(id -u)/com.ianlee1.ngrok
launchctl kickstart -k gui/$(id -u)/com.ianlee1.line-bot   # force-restart
launchctl kickstart -k gui/$(id -u)/com.ianlee1.ngrok
```
`RunAtLoad` + `KeepAlive` mean both survive logout, crash, and reboot with no
manual step — launchd loads every plist in `~/Library/LaunchAgents` at login.

## Telling the failure modes apart

All of these look identical from the outside ("the Chinese message didn't
arrive" / "I got a 502"). Distinguish by the **code embedded in the response
body**, never by HTTP status alone (404, 400, and 502 all show up for
completely different, oppositely-fixed reasons):

| Code | Meaning | Fix |
|---|---|---|
| `ERR_NGROK_3200` (HTTP 404) | No tunnel — the ngrok hostname rotated, saved URL is dead | **Self-heals automatically.** `notify.py` reads ngrok's local API (`http://localhost:4040/api/tunnels`), finds the live `https://*.ngrok-free.app` URL forwarding to port 3000, rewrites `notify_config.json`, and retries once. Manual fix only if that fails: `ngrok http 3000`, copy the new URL into `notify_config.json` → `webhook_zh.url`. |
| `ERR_NGROK_8012` (HTTP 400) | Tunnel is up and the URL is correct, but nothing is listening on port 3000 — the bot died | **Not a URL problem — don't touch the config.** `cd ~/dev/line-bot && npm start`, or `launchctl kickstart -k gui/$(id -u)/com.ianlee1.line-bot` (should already be happening automatically via `KeepAlive`). |
| plain `400`, no ngrok code | Genuine payload error from the bot itself | Check the payload — this is the one case that really is "the message," not the transport. |
| `lineStatus: 429` + `"monthly limit"` in `lineMessage` (HTTP 502) | Bot and tunnel are both fine — **LINE's own Messaging API send quota is exhausted for the month.** The bot forwards LINE's real status/message instead of a bare 502 specifically so this is distinguishable. | **Not self-healable — no retry, resync, or restart fixes this.** Check usage: `curl -s -H "Authorization: Bearer $CHANNEL_ACCESS_TOKEN" https://api.line.me/v2/bot/message/quota/consumption` vs. `.../quota`. Wait for the plan's monthly reset, or upgrade the LINE Official Account's plan in the LINE Developers console. (Seen live on 2026-09-18: `{"type":"limited","value":500}` plan, `{"totalUsage":500}` — fully exhausted 12 days before month-end.) |
| `lineStatus` present, any other value (HTTP 502) | LINE rejected the push for some other reason (bad/revoked channel token, bot removed from the group, etc.) | Read `lineMessage` in the alert email / response body — it's LINE's own explanation. |

Quick manual checks (all read-only, nothing delivered):
```bash
curl -s localhost:3000/                     # -> "LINE bot is running."
curl -s localhost:4040/api/tunnels           # -> current public ngrok URL
lsof -nP -iTCP -sTCP:LISTEN | grep 3000      # bot listening?
```

## Self-test (safe — never delivers to the group)

```bash
cd ~/dev/stock-agent
python3 ops/notify.py --selftest
```
Posts a payload with **no `message` field** to `/send`. The bot validates the
API key first, then rejects the empty payload with `400 "message is
required"` — proving auth + transport work without ever sending a real LINE
message. Exercises the full pipeline including the 3200 auto-resync-and-retry
path. Exit code 0 = pass, 1 = fail (see printed diagnosis).

**Never** test with a real message body — `POST /send` with a non-empty
`message` delivers to the real group.

## Alerting

On a failure `notify.py` can't self-heal (or that persists after resync),
it sends a short email to `alert_email` in `notify_config.json` (defaults to
`email_en`) via the same Mac Mail AppleScript path already used for
the English channel. Subject names the problem for a phone lock screen
(e.g. *"AI fund: Chinese notification NOT delivered — LINE bot is down"*);
body is the same plain-English diagnosis + fix command printed to stdout.

Deduplicated: **one alert per distinct fault code per hour**, tracked in
`ops/.notify_alert_state.json` (untracked scratch file, like the rest of
`ops/` — safe to delete to reset the cooldown). The fund's own EN/JA/ZH content is never altered by
this — it's a separate, additional message. If the alert email itself fails,
it fails silently and the trading round is never blocked.

## Config

`ops/notify_config.json` is the single source of truth for all three
channels' addresses/URL. The five scheduled task prompts carry no URLs and
must stay that way — `notify.py` is the only thing that reads or writes this
file (including the auto-sync on 3200).

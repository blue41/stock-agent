#!/usr/bin/env python3
"""Energy/metal spot prices without the OilPriceAPI connector.

WHY THIS EXISTS
The OilPriceAPI MCP extension has no API key configured, so every call it makes
returns 401 UNAUTHORIZED and the tool reports "the API may be temporarily
unavailable". That is not a transient outage - it has never had a key. With
COMMODITY_CHECK on and energy names held, the funds were spending a connector
call per round on a guaranteed failure (recorded in the AI Fund lessons block,
Sep 14).

The vendor publishes an unauthenticated demo feed - /v1/demo/prices - that
carries the benchmarks these funds actually use (Brent, WTI, Henry Hub, diesel,
gasoline, heating oil, gold, silver) with live intraday timestamps. This reads
that, caches it, and prints the few codes asked for. One call, no key, no
connector, no account.

RATE LIMITS are the real constraint on the demo feed: 30/hour and 25/DAY, and
they are per source IP, so all five funds draw on the same 25. Hence the cache:
a fetch older than --ttl minutes is reused, and the funds can call this freely.
On a rate-limit or network failure the cached payload is served with its true
age shown, so a round never silently trades on a stale number believing it fresh.

If an API key is ever added, set OILPRICEAPI_KEY in the environment and this
switches to the full authenticated endpoint automatically - no prompt change.

Usage:
    python3 ops/commodity.py                       # the default basket
    python3 ops/commodity.py --codes WTI_USD,NATURAL_GAS_USD
    python3 ops/commodity.py --all                 # everything the feed carries
    python3 ops/commodity.py --ttl 60              # accept a cache up to 1h old
"""
import argparse, json, os, sys, time, urllib.error, urllib.request

DEMO_URL = "https://api.oilpriceapi.com/v1/demo/prices"
AUTH_URL = "https://api.oilpriceapi.com/v1/prices/latest"
CACHE = os.path.expanduser("~/.cache/stock-agent/oilprice.json")

DEFAULT = ["BRENT_CRUDE_USD", "WTI_USD", "NATURAL_GAS_USD",
           "DIESEL_USD", "GASOLINE_USD", "HEATING_OIL_USD"]


def fetch():
    key = os.environ.get("OILPRICEAPI_KEY")
    url, hdrs = (AUTH_URL, {"Authorization": "Token " + key}) if key else (DEMO_URL, {})
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode()), dict(r.headers)


def load_cache():
    try:
        with open(CACHE) as f:
            c = json.load(f)
        return c, time.time() - os.path.getmtime(CACHE)
    except Exception:
        return None, None


def save_cache(payload):
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f)
    os.replace(tmp, CACHE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", help="comma-separated codes; default is the energy basket")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--ttl", type=int, default=30, help="minutes a cached fetch stays good")
    a = ap.parse_args()

    cached, age = load_cache()
    payload = note = None

    if cached is not None and age is not None and age < a.ttl * 60:
        payload, note = cached, "cache %d min old (ttl %d)" % (age // 60, a.ttl)
    else:
        try:
            payload, hdrs = fetch()
            save_cache(payload)
            left = hdrs.get("x-ratelimit-remaining-day")
            note = "live fetch" + (" (%s of daily quota left)" % left if left else "")
        except urllib.error.HTTPError as e:
            if cached is None:
                print("COMMODITY DATA UNAVAILABLE: HTTP %s and no cache to fall back on." % e.code)
                print("  The feed is https://api.oilpriceapi.com/v1/demo/prices (25 calls/day, shared by all funds).")
                print("  Treat the commodity leg as a DATA GAP this round - do not infer a price.")
                return 1
            payload, note = cached, "STALE cache %d min old - live fetch got HTTP %s" % (age // 60, e.code)
        except Exception as e:
            if cached is None:
                print("COMMODITY DATA UNAVAILABLE: %s: %s and no cache." % (type(e).__name__, e))
                print("  Treat the commodity leg as a DATA GAP this round - do not infer a price.")
                return 1
            payload, note = cached, "STALE cache %d min old - live fetch failed (%s)" % (age // 60, type(e).__name__)

    prices = (payload.get("data") or {}).get("prices") or []
    by = {p.get("code"): p for p in prices}
    want = sorted(by) if a.all else [c.strip().upper() for c in
                                     (a.codes.split(",") if a.codes else DEFAULT)]

    print("COMMODITIES (%s)" % note)
    for c in want:
        p = by.get(c)
        if not p:
            print("  %-20s not carried by this feed" % c)
            continue
        print("  %-20s %12.3f %-4s  chg24h %+6.2f%%  as of %s"
              % (c, p.get("price") or 0, p.get("currency") or "", p.get("change_24h") or 0.0,
                 p.get("updated_at") or "?"))
    if not a.all:
        print("  (feed carries %d codes; --all lists them, --codes picks others)" % len(by))
    return 0


if __name__ == "__main__":
    sys.exit(main())

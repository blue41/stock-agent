#!/usr/bin/env python3
"""Snapshot stock-agent dashboard portfolios to JSON for the anomaly watch.

Runs on the Mac mini (localhost:8642 is only reachable here). Fetches the
dashboard's own /api/portfolios/<name> endpoints and writes a combined
snapshot that MetaBot reads via file access -- no browser control needed.
"""
import json
import os
import urllib.request
import urllib.parse
import datetime

PORTFOLIOS = [
    "AI Fund",
    "Bold AI Fund",
    "Rocket AI Fund",
    "growth",
    "Cruise AI Fund",
    "Steady AI Fund",
]
BASE = "http://localhost:8642/api/portfolios/"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dashboard_snapshot.json")


def fetch(name):
    url = BASE + urllib.parse.quote(name, safe="")
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def main():
    snap = {
        "taken_at": datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(),
        "portfolios": {},
        "error": None,
    }
    for name in PORTFOLIOS:
        try:
            snap["portfolios"][name] = fetch(name)
        except Exception as e:  # noqa: BLE001 -- record and continue
            snap["portfolios"][name] = None
            snap["error"] = "%s: %s: %s" % (name, type(e).__name__, e)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snap, f)
    os.replace(tmp, OUT)
    print("wrote", OUT)


if __name__ == "__main__":
    main()

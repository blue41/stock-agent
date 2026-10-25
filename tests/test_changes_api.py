"""/api/changes - the change review served to /dashboard (2026-10-25).

ops/change_review.py itself is covered by tests/test_change_review.py. Here the
subprocess runner is monkeypatched, so nothing needs the server, the DB or the
network; what is pinned is the route contract: payload shape, the 30-minute
cache, ``?refresh=1``, the stale fallback to the last saved reading, and 503.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from stock_agent.web import app as web

ITEM = {"id": "C10-pin-from-daily-close", "title": "Fix: day baseline pinned from the last daily close",
        "type": "fix", "funds": ["ai"], "effective": "2026-10-23", "review_on": "2026-10-30",
        "verdict": "EXTEND", "why": "n=1 of the 5 needed", "effect": 0, "n": 1,
        "unit": "stale pins (0 = clean)", "detail": ["1 checked days, 0 stale pins in total"],
        "guards": [], "error": None, "revert": "git checkout ...", "secret_extra": "x"}
FAKE = {"day": "2026-10-23", "generated_at": "2026-10-23T16:15:00-04:00", "due": [], "interim": [ITEM], "closed": []}


@pytest.fixture()
def client(monkeypatch, tmp_path):
    calls = []

    def fake_run():
        calls.append(1)
        return dict(FAKE)

    monkeypatch.setattr(web, "_run_change_review", fake_run)
    monkeypatch.setattr(web, "_changes_cache", [])
    monkeypatch.setattr(web, "_CHANGES_LATEST", tmp_path / "latest.json")
    c = TestClient(web.app)
    c.calls = calls  # type: ignore[attr-defined]
    return c


def test_payload_shape_and_slimming(client):
    r = client.get("/api/changes")
    assert r.status_code == 200
    d = r.json()
    assert d["day"] == "2026-10-23" and d["stale"] is False and d["due"] == []
    it = d["interim"][0]
    assert it["id"] == "C10-pin-from-daily-close" and it["verdict"] == "EXTEND"
    assert "secret_extra" not in it and "revert" not in it


def test_cache_and_refresh(client):
    client.get("/api/changes")
    client.get("/api/changes")
    assert len(client.calls) == 1
    client.get("/api/changes?refresh=1")
    assert len(client.calls) == 2


def test_failure_serves_last_saved_reading(client, monkeypatch, tmp_path):
    (tmp_path / "latest.json").write_text(json.dumps(FAKE))

    def boom():
        raise RuntimeError("change_review exited 1: x")

    monkeypatch.setattr(web, "_run_change_review", boom)
    d = client.get("/api/changes?refresh=1").json()
    assert d["stale"] is True and "exited 1" in d["error"] and d["interim"][0]["id"].startswith("C10")


def test_503_when_nothing_saved(client, monkeypatch):
    def boom():
        raise RuntimeError("nope")

    monkeypatch.setattr(web, "_run_change_review", boom)
    r = client.get("/api/changes?refresh=1")
    assert r.status_code == 503 and "nope" in r.json()["detail"]

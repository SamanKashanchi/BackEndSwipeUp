"""Saved + projects routes (library.py) against a real Postgres.

Skipped without LIBRARY_TEST_DSN. Needs accounts acc1/acc2, a creator, videos
v1/v2 and migration 0038 (see the 0038 header for the tables)."""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import library
import script
from auth import verify_id_token

DSN = os.getenv("LIBRARY_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LIBRARY_TEST_DSN not set")

BEATS = [{"label": l, "text": t} for l, t in zip(
    ["Hook", "Context shock", "How it works", "Why it matters", "Outro"],
    ["Why does one late text ruin your night?", "It is not you.", "Your brain does this.", "Same alarm.", "Thanks brain."])]


@pytest.fixture
def client(monkeypatch):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=2, kwargs={"autocommit": False})
    pool.wait()
    monkeypatch.setattr(library, "get_pool", lambda: pool)
    monkeypatch.setattr(script, "get_pool", lambda: pool)
    monkeypatch.setattr(library, "assert_account_owner", lambda a, u: None)
    app = FastAPI()
    app.include_router(library.router)
    app.dependency_overrides[verify_id_token] = lambda: "uid1"
    with pool.connection() as conn:
        conn.execute("DELETE FROM projects")
        conn.execute("DELETE FROM saved_videos")
        conn.commit()
    yield TestClient(app)
    pool.close()


def test_context_reads_only_the_reel(client):
    ctx = script._context(script.Brief(account_id="acc1", video_id="v1"))
    assert set(ctx) == {"video"} and ctx["video"]["handle"] == "recode_mind_"


def test_save_list_unsave(client):
    r = client.post("/account/acc1/saved", json={"video_id": "v1"})
    assert r.status_code == 200 and r.json()["created"] is True
    assert r.json()["saved"]["handle"] == "recode_mind_" and r.json()["saved"]["url"]
    assert client.post("/account/acc1/saved", json={"video_id": "v1"}).json()["created"] is False
    assert client.post("/account/acc1/saved", json={"video_id": "nope"}).status_code == 404
    assert client.post("/account/zzz/saved", json={"video_id": "v1"}).status_code == 404
    saved = client.get("/account/acc1/saved").json()["saved"]
    assert [s["video_id"] for s in saved] == ["v1"]
    assert client.get("/account/acc2/saved").json()["saved"] == []
    assert client.delete("/account/acc1/saved/v1").status_code == 204
    assert client.delete("/account/acc1/saved/v1").status_code == 404


def test_import_skips_unknown_and_duplicates(client):
    client.post("/account/acc1/saved", json={"video_id": "v1"})
    r = client.post("/account/acc1/saved/import", json={"items": [
        {"video_id": "v1"}, {"video_id": "v2", "saved_at": "2026-12-01T10:00:00Z"}, {"video_id": "gone"}]})
    assert r.json() == {"imported": 1}
    saved = client.get("/account/acc1/saved").json()["saved"]
    assert [s["video_id"] for s in saved] == ["v1", "v2"]  # v2 keeps its old date
    assert client.post("/account/acc1/saved/import", json={"items": []}).json() == {"imported": 0}


def test_project_create_update_list_delete(client):
    client.post("/account/acc1/saved", json={"video_id": "v1"})
    body = {"video_id": "v1", "emotion": "surprised", "hook": {"type": "question", "line": "x"},
            "structure": "breakdown", "length_sec": 30, "beats": BEATS}
    r = client.put("/account/acc1/projects/script", json=body)
    assert r.status_code == 200, r.text
    p = r.json()
    pid = p["project_id"]
    assert p["status"] == "script" and p["video"]["handle"] == "recode_mind_"
    assert p["script"]["hook_line"] == BEATS[0]["text"] and p["script"]["different_pct"] is not None

    # Same project, new script: still one project, one script.
    beats2 = [dict(b) for b in BEATS]
    beats2[0]["text"] = "New hook line?"
    r = client.put("/account/acc1/projects/script", json={**body, "project_id": pid, "beats": beats2})
    assert r.json()["project_id"] == pid and r.json()["script"]["hook_line"] == "New hook line?"
    drafts = client.get("/account/acc1/projects").json()["projects"]
    assert [d["project_id"] for d in drafts] == [pid]
    assert client.get("/account/acc1/projects?tab=exported").json()["projects"] == []
    row = client.get("/account/acc1/saved").json()["saved"][0]
    assert row["projects"] == 1 and row["exported"] == 0

    # Another channel can't touch it; a wrong Reel doesn't match it.
    assert client.put("/account/acc2/projects/script", json={**body, "project_id": pid}).status_code == 404
    assert client.put("/account/acc1/projects/script", json={**body, "project_id": pid, "video_id": "v2"}).status_code == 404
    assert client.get(f"/account/acc2/projects/{pid}").status_code == 404
    assert client.get("/account/acc1/projects/not-a-uuid").status_code == 404

    # Unsaving the Reel keeps the draft.
    client.delete("/account/acc1/saved/v1")
    assert client.get(f"/account/acc1/projects/{pid}").json()["script"]["beats"][0]["text"] == "New hook line?"

    assert client.delete(f"/account/acc1/projects/{pid}").status_code == 204
    assert client.get("/account/acc1/projects").json()["projects"] == []

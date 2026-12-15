"""Script save/list + context against a real Postgres (skipped without SCRIPT_TEST_DSN).

Needs accounts, creators, videos, preset_niches(+creators) and migration 0036."""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import script
from auth import verify_id_token

DSN = os.getenv("SCRIPT_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="SCRIPT_TEST_DSN not set")


@pytest.fixture
def client(monkeypatch):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=2, kwargs={"autocommit": False})
    pool.wait()
    monkeypatch.setattr(script, "get_pool", lambda: pool)
    monkeypatch.setattr(script, "assert_account_owner", lambda a, u: None)
    app = FastAPI()
    app.include_router(script.router)
    app.dependency_overrides[verify_id_token] = lambda: "uid1"
    with pool.connection() as conn:
        conn.execute("DELETE FROM scripts")
        conn.commit()
    yield TestClient(app)
    pool.close()


BEATS = [{"label": l, "text": t} for l, t in zip(
    ["Hook", "Context shock", "How it works", "Why it matters", "Outro"],
    ["Why does one late text ruin your night?", "It is not you.", "Your brain does this.", "Same alarm.", "Thanks brain."])]


def test_context_reads_reel_and_niche_examples():
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=1); pool.wait()
    orig = script.get_pool
    script.get_pool = lambda: pool
    try:
        ctx = script._context(script.Brief(account_id="acc1", source="reel", video_id="v1", niche_id="psychology"))
    finally:
        script.get_pool = orig; pool.close()
    assert ctx["video"]["handle"] == "recode_mind_"
    assert ctx["niche"] == "Psychology" and ctx["examples"]
    assert "Are you counting" in script._brief_text(ctx)


def test_save_list_get(client):
    body = {"brief": {"account_id": "acc1", "source": "reel", "video_id": "v1", "niche_id": "psychology"},
            "emotion": "surprised", "hook": {"type": "question", "line": "old hook"},
            "structure": "breakdown", "length_sec": 30, "beats": BEATS}
    r = client.post("/account/acc1/scripts", json=body)
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["video_id"] == "v1" and s["video_handle"] == "recode_mind_"
    assert s["preset_niche_id"] == "psychology" and s["niche_name"] == "Psychology"
    assert s["hook_line"] == BEATS[0]["text"]  # the hook as finally written
    assert s["beats"][2]["label"] == "How it works" and s["word_count"] > 5
    assert 0 <= s["different_pct"] <= 100

    idea = {**body, "brief": {"account_id": "acc1", "source": "idea", "idea": "Why I assume people are mad", "niche_name": "Anxiety"}}
    r2 = client.post("/account/acc1/scripts", json=idea)
    assert r2.status_code == 201, r2.text
    assert r2.json()["video_id"] is None and r2.json()["niche_name"] == "Anxiety" and r2.json()["different_pct"] is None

    lst = client.get("/account/acc1/scripts").json()["scripts"]
    assert [x["source"] for x in lst] == ["idea", "reel"]
    one = client.get(f"/account/acc1/scripts/{s['script_id']}")
    assert one.status_code == 200 and one.json()["script_id"] == s["script_id"]
    assert client.get("/account/acc1/scripts/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.delete(f"/account/acc1/scripts/{s['script_id']}").status_code == 204
    assert client.get(f"/account/acc1/scripts/{s['script_id']}").status_code == 404
    assert client.delete(f"/account/acc1/scripts/{s['script_id']}").status_code == 404
    assert client.delete("/account/acc1/scripts/not-a-uuid").status_code == 404


def test_save_rejects_bad_input(client):
    base = {"emotion": "surprised", "structure": "story", "length_sec": 30, "beats": BEATS}
    assert client.post("/account/acc1/scripts", json={**base, "brief": {"account_id": "other", "source": "idea", "idea": "x"}}).status_code == 400
    assert client.post("/account/acc1/scripts", json={**base, "brief": {"account_id": "acc1", "source": "reel"}}).status_code == 400
    assert client.post("/account/acc1/scripts", json={**base, "brief": {"account_id": "acc1", "source": "reel", "video_id": "nope"}}).status_code == 404
    assert client.post("/account/nope/scripts", json={**base, "brief": {"account_id": "nope", "source": "idea", "idea": "x"}}).status_code == 404


def test_deleting_video_keeps_script(client):
    with script.get_pool().connection() as conn:
        conn.execute("INSERT INTO videos(video_id,platform,creator_id,caption) VALUES ('v2','instagram','instagram_recode_mind_','tmp') ON CONFLICT DO NOTHING")
        conn.commit()
    body = {"brief": {"account_id": "acc1", "source": "reel", "video_id": "v2"}, "emotion": "moved",
            "structure": "story", "length_sec": 30, "beats": BEATS}
    sid = client.post("/account/acc1/scripts", json=body).json()["script_id"]
    with script.get_pool().connection() as conn:
        conn.execute("DELETE FROM videos WHERE video_id='v2'")
        conn.commit()
    got = client.get(f"/account/acc1/scripts/{sid}").json()
    assert got["video_id"] is None and got["source"] == "reel"

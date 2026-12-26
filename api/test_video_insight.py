"""Library side-panel insight against a real Postgres (skipped without SCRIPT_TEST_DSN)."""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import script
import video_insight
from auth import verify_id_token

DSN = os.getenv("SCRIPT_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="SCRIPT_TEST_DSN not set")


@pytest.fixture
def client(monkeypatch):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=2, kwargs={"autocommit": True})
    pool.wait()
    with pool.connection() as conn:
        # Live has these columns (0001); the local test schema is trimmed.
        conn.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS shares INT DEFAULT 0")
        conn.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS time_posted TIMESTAMPTZ")
        conn.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS insight_summary JSONB")
        conn.execute("ALTER TABLE videos ADD COLUMN IF NOT EXISTS insight_summary_at TIMESTAMPTZ")
        conn.execute("DELETE FROM videos WHERE video_id LIKE 'vi_%'")
        for i, views in enumerate([1000, 1200, 900, 1100, 1000, 12000]):
            conn.execute(
                "INSERT INTO videos (video_id, platform, creator_id, views, likes, comments, shares,"
                " time_posted, transcript, caption) VALUES (%s,'instagram','instagram_recode_mind_',%s,"
                " %s, 10, 5, NOW() - INTERVAL '10 hours', %s, 'cap')",
                (f"vi_{i}", views, views // 10, "Your brain treats a late text like danger." if i == 5 else ""))
    monkeypatch.setattr(video_insight, "get_pool", lambda: pool)
    monkeypatch.setattr(video_insight, "assert_account_owner", lambda a, u: None)
    calls = []

    def fake(prompt, out_type, **kw):
        calls.append(kw)
        return video_insight.SummaryOut(about="Why late texts feel scary.", hook="Ever felt sick seeing a 2am text?", hook_type="relatable question", why_it_works="Everyone has felt it.", beats=["Brain sees danger", "Old alarm"])
    monkeypatch.setattr(script, "CLAUDE", fake)
    app = FastAPI()
    app.include_router(video_insight.router)
    app.dependency_overrides[verify_id_token] = lambda: "uid1"
    c = TestClient(app)
    c.calls = calls
    yield c
    with pool.connection() as conn:
        conn.execute("DELETE FROM videos WHERE video_id LIKE 'vi_%'")
    pool.close()


def test_insight_stats_breakout_summary(client):
    r = client.get("/account/acc1/videos/vi_5/insight")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["stats"]["views"] == 12000 and j["stats"]["views_per_hour"] == 1200
    assert j["stats"]["engagement"] == round((1200 + 10 + 5) / 12000, 4)
    assert j["breakout"]["basis"] == "creator" and j["breakout"]["ratio"] >= 10
    assert j["summary"]["about"] == "Why late texts feel scary." and len(j["summary"]["beats"]) == 2
    assert j["summary"]["hook_type"] == "relatable question" and j["summary"]["points"] == j["summary"]["beats"]
    assert client.calls[-1]["model"] == "claude-haiku-5-5"
    # stored in the DB: later calls (even summary=false) return it without AI
    j2 = client.get("/account/acc1/videos/vi_5/insight?summary=false").json()
    assert j2["summary"]["about"] == "Why late texts feel scary."
    assert len(client.calls) == 1


def test_insight_no_transcript_no_ai(client):
    j = client.get("/account/acc1/videos/vi_0/insight").json()
    assert j["has_transcript"] is False and j["summary"] is None
    assert client.calls == []


def test_insight_404(client):
    assert client.get("/account/acc1/videos/nope/insight").status_code == 404


def test_breakout_batch(client):
    j = client.post("/account/acc1/videos/breakout", json={"video_ids": ["vi_5", "vi_0", "nope", ""]}).json()
    assert j["breakout"]["vi_5"] >= 10 and j["breakout"]["vi_0"] < 2 and "nope" not in j["breakout"]
    assert client.calls == []

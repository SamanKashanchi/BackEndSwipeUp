"""Voiceover routes (voice.py) against a real Postgres, ElevenLabs + storage faked.

Skipped without LIBRARY_TEST_DSN. Needs accounts acc1/acc2, video v1 and
migrations 0036, 0038, 0039."""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import library
import voice
from auth import verify_id_token

DSN = os.getenv("LIBRARY_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LIBRARY_TEST_DSN not set")

BEATS = [{"label": l, "text": t} for l, t in zip(
    ["Hook", "Context shock", "How it works", "Why it matters", "Outro"],
    ["Why does one late text ruin your night?", "It is not you.", "Your brain does this.", "Same alarm.", "Thanks brain."])]


@pytest.fixture
def env(monkeypatch):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=3, kwargs={"autocommit": False})
    pool.wait()
    store, calls = {}, []

    def tts(pvid, text, speed, previous_text="", next_text="", **kw):
        calls.append({"pvid": pvid, "text": text, "speed": speed, "prev": previous_text, "next": next_text, **kw})
        return {"audio": b"MP3:" + text.encode(), "duration": len(text) / 15, "alignment": {"characters": list(text)}}

    for mod in (library, voice):
        monkeypatch.setattr(mod, "get_pool", lambda: pool)
        monkeypatch.setattr(mod, "assert_account_owner", lambda a, u: None)
    monkeypatch.setattr(voice, "TTS", tts)
    monkeypatch.setattr(voice, "PUT", lambda p, d: store.__setitem__(p, d))
    monkeypatch.setattr(voice, "GET", lambda p: store[p])  # KeyError = missing, like GCS NotFound
    monkeypatch.setattr(voice, "DELETE", lambda p: store.pop(p, None))
    app = FastAPI()
    app.include_router(library.router)
    app.include_router(voice.router)
    app.dependency_overrides[verify_id_token] = lambda: "uid1"
    with pool.connection() as conn:
        conn.execute("DELETE FROM projects")
        conn.execute("DELETE FROM account_voices")
        conn.execute("DELETE FROM voice_generations")
        conn.execute("DELETE FROM voice_presets WHERE voice_id LIKE 'lib\\_%'")
        conn.execute("UPDATE voice_presets SET provider_voice_id = NULL")
        conn.execute("UPDATE voice_presets SET provider_voice_id = 'el_' || voice_id"
                     " WHERE voice_id IN ('calm_narrator', 'energetic_host')")
        conn.commit()
    c = TestClient(app)
    pid = c.put("/account/acc1/projects/script", json={
        "video_id": "v1", "emotion": "amused", "structure": "breakdown", "length_sec": 30, "beats": BEATS,
    }).json()["project_id"]
    yield c, pid, store, calls
    pool.close()


def test_options_hide_presets_without_provider_voice(env):
    c, *_ = env
    out = c.get("/voice/options").json()
    assert [v["voice_id"] for v in out["voices"]] == ["calm_narrator", "energetic_host"]
    assert out["voices"][0]["preview"] == "/voice/preview/calm_narrator.mp3"
    assert out["suggest_by_emotion"]["amused"] == "energetic_host"


def test_save_channel_voice(env):
    c, *_ = env
    assert c.get("/account/acc1/voice").json() == {"voice": None}
    assert c.put("/account/acc1/voice", json={"voice_id": "soft_whisper", "speed": 1}).status_code == 400
    assert c.put("/account/acc1/voice", json={"voice_id": "energetic_host", "speed": 1.5}).status_code == 422
    out = c.put("/account/acc1/voice", json={"voice_id": "energetic_host", "speed": 1.1}).json()
    assert out == {"voice": {"voice_id": "energetic_host", "speed": 1.1}}


def test_generate_all_then_redo_one_line(env):
    c, pid, store, calls = env
    before = c.get(f"/account/acc1/projects/{pid}/voiceover").json()
    assert before["suggested_voice"] == "energetic_host" and not any(l["ready"] for l in before["lines"])

    out = c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0}).json()
    assert out["complete"] and out["status"] == "voice" and len(calls) == 5 and len(store) == 5
    assert calls[1]["prev"] == BEATS[0]["text"] and calls[1]["next"] == BEATS[2]["text"]
    assert calls[0]["pvid"] == "el_calm_narrator"

    # Nothing changed → nothing is paid for again.
    c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0})
    assert len(calls) == 5

    # Redo one line: only that line, old file removed.
    c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0, "beats": [2]})
    assert len(calls) == 6 and calls[-1]["text"] == BEATS[2]["text"] and len(store) == 5

    audio = c.get(f"/account/acc1/projects/{pid}/voiceover/2.mp3")
    assert audio.status_code == 200 and audio.content == b"MP3:" + BEATS[2]["text"].encode()
    assert audio.headers["cache-control"] == "private, no-store"  # a redo must not play the old take
    assert c.get(f"/account/acc2/projects/{pid}/voiceover/2.mp3").status_code == 404


def test_script_edit_marks_line_stale(env):
    c, pid, store, calls = env
    c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0})
    beats = [dict(b) for b in BEATS]
    beats[4]["text"] = "Next time: thanks brain, I've got this."
    c.put("/account/acc1/projects/script", json={"project_id": pid, "video_id": "v1", "emotion": "amused",
                                                  "structure": "breakdown", "length_sec": 30, "beats": beats})
    out = c.get(f"/account/acc1/projects/{pid}/voiceover").json()
    assert [l["stale"] for l in out["lines"]] == [False, False, False, False, True] and not out["complete"]
    c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0})
    assert len(calls) == 6 and calls[-1]["text"] == beats[4]["text"]


def test_daily_cap(env, monkeypatch):
    c, pid, store, calls = env
    monkeypatch.setattr(voice, "DAILY_CHARS", 50)
    r = c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0})
    assert r.status_code == 429 and calls == []


def test_missing_key_is_503(env, monkeypatch):
    c, pid, *_ = env
    monkeypatch.setattr(voice, "TTS", voice._elevenlabs_tts)
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    r = c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0})
    assert r.status_code == 503


def test_preview_made_once_then_served_from_storage(env):
    c, pid, store, calls = env
    a = c.get("/voice/preview/calm_narrator.mp3")
    b = c.get("/voice/preview/calm_narrator.mp3")
    assert a.status_code == b.status_code == 200 and a.content == b.content
    assert len(calls) == 1 and calls[0]["text"] == voice.PREVIEW_LINE
    assert "voice-previews/elevenlabs-el_calm_narrator.mp3" in store
    assert c.get("/voice/preview/soft_whisper.mp3").status_code == 400  # no provider voice


LIB = {"voices": [
    {"voice_id": "AbCdEfGhIj0123456789", "public_owner_id": "owner0123456789abc", "name": "Gravel Gary",
     "gender": "male", "age": "old", "accent": "american", "descriptive": "deep", "use_case": "narrative_story",
     "preview_url": "https://cdn.example/p.mp3", "cloned_by_count": 12, "rate": 1, "fiat_rate": None},
    {"voice_id": "PricyVoice0123456789", "public_owner_id": "owner0123456789abc", "name": "Pricy",
     "gender": "female", "rate": 2},
], "has_more": True}


def test_library_search_pick_and_use(env, monkeypatch):
    c, pid, store, calls = env
    seen, added = [], []
    monkeypatch.setattr(voice, "LIBRARY_SEARCH", lambda params: seen.append(params) or LIB)
    monkeypatch.setattr(voice, "LIBRARY_ADD", lambda o, v, n: added.append((o, v, n)) or v)
    out = c.get("/voice/library", params={"search": "deep", "gender": "male"}).json()
    assert seen[0]["search"] == "deep" and seen[0]["gender"] == "male" and seen[0]["include_custom_rates"] == "false"
    assert [v["name"] for v in out["voices"]] == ["Gravel Gary"] and out["has_more"]  # custom-rate voice hidden
    g = out["voices"][0]
    assert g["description"] == "deep · american · male" and g["preview_url"] == "https://cdn.example/p.mp3"

    pick = {k: g[k] for k in ("provider_voice_id", "public_owner_id", "name", "description", "gender")}
    v = c.post("/voice/library/pick", json=pick).json()["voice"]
    assert v["voice_id"] == "lib_AbCdEfGhIj0123456789" and v["name"] == "Gravel Gary"
    c.post("/voice/library/pick", json=pick)
    assert len(added) == 1  # second pick reuses the row

    # Not in the shared list; listed for a channel once it uses it.
    assert "lib_AbCdEfGhIj0123456789" not in [x["voice_id"] for x in c.get("/voice/options").json()["voices"]]
    c.put("/account/acc1/voice", json={"voice_id": v["voice_id"], "speed": 1.0})
    mine = c.get("/voice/options", params={"account_id": "acc1"}).json()["voices"]
    assert mine[-1]["voice_id"] == v["voice_id"]
    assert v["voice_id"] not in [x["voice_id"] for x in c.get("/voice/options", params={"account_id": "acc2"}).json()["voices"]]

    c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": v["voice_id"], "speed": 1.0, "beats": [0]})
    assert calls[-1]["pvid"] == "AbCdEfGhIj0123456789"
    bad = dict(pick, provider_voice_id="../etc")
    assert c.post("/voice/library/pick", json=bad).status_code == 422


def test_style_choice_and_regenerate_on_change(env):
    c, pid, store, calls = env
    out = c.get("/voice/options").json()
    assert [x["id"] for x in out["styles"]] == ["standard", "expressive"]
    c.post(f"/account/acc1/projects/{pid}/voiceover", json={"voice_id": "calm_narrator", "speed": 1.0})
    assert len(calls) == 5 and "model" not in calls[0]
    v = c.post(f"/account/acc1/projects/{pid}/voiceover",
               json={"voice_id": "calm_narrator", "speed": 1.0, "style": "expressive"}).json()
    assert len(calls) == 10 and calls[-1]["model"] == voice.EXPRESSIVE_MODEL and calls[-1]["emotion"] == "amused"
    assert {l["style"] for l in v["lines"]} == {"expressive"}
    # Studio edit (no style given) keeps expressive.
    voice.record_lines("acc1", pid, "uid1", {"provider_voice_id": "el_calm_narrator"}, "calm_narrator", 1.0,
                       BEATS, [0])
    assert calls[-1]["model"] == voice.EXPRESSIVE_MODEL
    assert c.post(f"/account/acc1/projects/{pid}/voiceover",
                  json={"voice_id": "calm_narrator", "speed": 1.0, "style": "loud"}).status_code == 422

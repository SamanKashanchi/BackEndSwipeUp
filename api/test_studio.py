"""Studio editor routes (studio.py). Needs Postgres (LIBRARY_TEST_DSN) with
migrations 0038-0040 + 0042 and ffmpeg; storage is a temp folder."""
import json
import os
import shutil
import subprocess

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import animate
import studio
from auth import verify_id_token

DSN = os.getenv("LIBRARY_TEST_DSN")


def test_clean_segments():
    assert studio.clean_segments([[0, 2], [3, 5.5]], 10) == [[0, 2], [3, 5.5]]
    assert studio.clean_segments([[-1, 3]], 2.5) == [[0, 2.5]]
    for bad in ([], [[2, 1]], [[0, 3], [2, 4]], [[0, 0.5]], "x", [[0, "a"]]):
        with pytest.raises(HTTPException):
            studio.clean_segments(bad, 10)


def _make_video(path, seconds=4):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size=108x192:rate=30:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", path], check=True)


@pytest.fixture
def env(monkeypatch, tmp_path):
    if not DSN:
        pytest.skip("LIBRARY_TEST_DSN not set")
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=3, kwargs={"autocommit": False})
    pool.wait()
    bucket = tmp_path / "bucket"
    bucket.mkdir()

    def fpath(p):
        f = bucket / p.replace("/", "__")
        return str(f)
    monkeypatch.setattr(studio, "get_pool", lambda: pool)
    monkeypatch.setattr(studio.animate, "get_pool", lambda: pool)
    monkeypatch.setattr(studio.animate, "EMAIL", lambda uid: "")
    monkeypatch.setattr(studio, "assert_account_owner", lambda a, u: None)
    monkeypatch.setattr(studio, "DOWNLOAD", lambda p, d: shutil.copy(fpath(p), d))
    monkeypatch.setattr(studio, "UPLOAD", lambda s, p: shutil.copy(s, fpath(p)))
    monkeypatch.setattr(studio, "DELETE", lambda p: os.remove(fpath(p)))
    _make_video(fpath("remixes/uid1/animate/r.mp4"))
    app = FastAPI()
    app.include_router(studio.router)
    app.dependency_overrides[verify_id_token] = lambda: "uid1"
    with pool.connection() as conn:
        conn.execute("DELETE FROM projects")
        conn.execute("DELETE FROM sandbox_sessions")
        conn.execute("DELETE FROM animate_access")
        conn.execute("INSERT INTO animate_access (who) VALUES ('uid1')")
        pid = conn.execute("INSERT INTO projects (account_id, user_id, video_id, status) VALUES ('acc1', 'uid1', 'v1', 'exported')"
                           " RETURNING project_id").fetchone()[0]
        conn.commit()
    yield TestClient(app), str(pid), pool, fpath
    pool.close()


def test_save_cut_and_revert(env):
    c, pid, pool, fpath = env
    assert c.get(f"/account/acc1/projects/{pid}/studio").json()["render_id"] is None
    assert c.put(f"/account/acc1/projects/{pid}/studio", json={"segments": [[0, 1]]}).status_code == 409
    with pool.connection() as conn:
        rid = conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, status, video_path)"
                           " VALUES (%s, 'acc1', 'uid1', 's', 'done', 'remixes/uid1/animate/r.mp4') RETURNING render_id",
                           (pid,)).fetchone()[0]
        conn.commit()
    out = c.get(f"/account/acc1/projects/{pid}/studio").json()
    assert out["edited_url"] is None and out["video_url"] == out["original_url"]
    out = c.put(f"/account/acc1/projects/{pid}/studio", json={"segments": [[0, 1], [2.5, 4]]}).json()
    assert out["segments"] == [[0, 1], [2.5, 4]] and out["edited_url"].endswith(f"{rid}-edit.mp4?alt=media")
    assert out["video_url"] == out["edited_url"]
    dur = studio._probe_duration(fpath(f"remixes/uid1/animate/{rid}-edit.mp4"))
    assert 2.3 < dur < 2.7
    assert os.path.exists(fpath("remixes/uid1/animate/r.mp4"))          # original untouched
    out = c.delete(f"/account/acc1/projects/{pid}/studio").json()
    assert out["edited_url"] is None and out["segments"] is None
    assert not os.path.exists(fpath(f"remixes/uid1/animate/{rid}-edit.mp4"))
    # saving the whole video = no edit
    c.put(f"/account/acc1/projects/{pid}/studio", json={"segments": [[0, 2]]})
    out = c.put(f"/account/acc1/projects/{pid}/studio", json={"segments": [[0, 10]]}).json()
    assert out["edited_url"] is None


def test_to_source_time():
    assert studio.to_source_time(3, None) == 3
    assert studio.to_source_time(0.5, [[0, 1], [2.5, 4]]) == 0.5
    assert studio.to_source_time(1.5, [[0, 1], [2.5, 4]]) == 3.0
    assert studio.to_source_time(99, [[0, 1], [2.5, 4]]) == 4


def test_chat_edit_cap_and_undo(env, monkeypatch):
    c, pid, pool, fpath = env
    started = []
    monkeypatch.setattr(animate, "START_JOB", lambda t: started.append(1))
    monkeypatch.setattr(studio, "MAX_CHAT_EDITS", 2)
    base = f"/account/acc1/projects/{pid}/studio"
    assert c.post(f"{base}/edits", json={"text": "darker"}).status_code == 409        # no video yet
    with pool.connection() as conn:
        rid = conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, status, video_path)"
                           " VALUES (%s, 'acc1', 'uid1', 'styles/a.zip', 'done', 'remixes/uid1/animate/r.mp4') RETURNING render_id",
                           (pid,)).fetchone()[0]
        conn.commit()
    c.put(base, json={"segments": [[0, 1], [2.5, 4]]})
    assert c.post(f"{base}/edits", json={"text": "  "}).status_code == 400
    out = c.post(f"{base}/edits", json={"text": "make the sky red", "at_sec": 1.5}).json()
    assert started and out["edits_left"] == 1 and out["edits"][0]["status"] == "queued"
    assert c.post(f"{base}/edits", json={"text": "again"}).status_code == 409         # one at a time
    with pool.connection() as conn:
        row = conn.execute("SELECT parent_id, at_sec, style_path FROM renders WHERE parent_id IS NOT NULL").fetchone()
        assert str(row[0]) == str(rid) and abs(row[1] - 3.0) < 1e-6 and row[2] == "styles/a.zip"
        # the job finished it: new video, same cuts on top
        shutil.copy(fpath("remixes/uid1/animate/r.mp4"), fpath("remixes/uid1/animate/e.mp4"))
        conn.execute("UPDATE renders SET status = 'done', video_path = 'remixes/uid1/animate/e.mp4', reply = 'Made it red',"
                     " edit_segments = '[[0, 1], [2.5, 4]]', edited_path = 'remixes/uid1/animate/e-edit.mp4' WHERE parent_id IS NOT NULL")
        conn.commit()
    out = c.get(base).json()
    assert out["original_url"].endswith("e.mp4?alt=media") and out["edits"][0]["reply"] == "Made it red"
    # the Animate step still shows the first render
    with pool.connection() as conn, conn.cursor() as cur:
        assert str(animate._latest(cur, pid)[0]) == str(rid)
    out = c.post(f"{base}/edits/undo").json()
    assert out["render_id"] == str(rid) and out["edits"][0]["status"] == "undone" and out["segments"] == [[0, 1], [2.5, 4]]
    assert c.post(f"{base}/edits/undo").status_code == 409
    # undone still counts: 1 left of 2, then capped
    assert c.post(f"{base}/edits", json={"text": "blue"}).json()["edits_left"] == 0
    with pool.connection() as conn:
        conn.execute("UPDATE renders SET status = 'failed' WHERE status = 'queued'")
        conn.commit()
    assert c.post(f"{base}/edits", json={"text": "green"}).status_code == 200        # failed ones don't count
    with pool.connection() as conn:
        conn.execute("UPDATE renders SET status = 'done' WHERE status = 'queued'")
        conn.commit()
    assert c.post(f"{base}/edits", json={"text": "pink"}).status_code == 429


def test_warm_starts_once(env, monkeypatch):
    c, pid, pool, fpath = env
    started = []
    monkeypatch.setattr(animate, "START_JOB", lambda t: started.append(1))
    assert c.post(f"/account/acc1/projects/{pid}/studio/warm").json() == {"started": True}
    assert c.post(f"/account/acc1/projects/{pid}/studio/warm").json() == {"started": False}
    assert started == [1]


def test_redo_script_and_voice_with_undo(env, monkeypatch):
    import voice
    c, pid, pool, fpath = env
    started, store = [], {}
    monkeypatch.setattr(animate, "START_JOB", lambda t: started.append(1))
    monkeypatch.setattr(voice, "get_pool", lambda: pool)
    monkeypatch.setattr(voice, "TTS", lambda vid, text, speed, **kw: {"audio": b"MP3", "duration": len(text) / 15,
                                                                      "alignment": {"characters": list(text)}})
    monkeypatch.setattr(voice, "PUT", lambda p, d: store.__setitem__(p, d))
    deleted = []
    monkeypatch.setattr(voice, "DELETE", lambda p: deleted.append(p))
    base = f"/account/acc1/projects/{pid}/studio"
    with pool.connection() as conn:
        conn.execute("UPDATE voice_presets SET provider_voice_id = 'el_' || voice_id")
        v1, v2 = [r[0] for r in conn.execute("SELECT voice_id FROM voice_presets ORDER BY voice_id LIMIT 2").fetchall()]
        conn.execute("INSERT INTO scripts (project_id, beats, emotion, structure, hook_line) VALUES (%s, %s, 'moved', 'story', 'One.')",
                     (pid, json.dumps([{"label": "hook", "text": "One."}, {"label": "turn", "text": "Two."}])))
        for i, t in enumerate(["One.", "Two."]):
            conn.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path, duration_sec, alignment)"
                         " VALUES (%s, %s, %s, %s, 1, 'm', %s, 1.0, '{}'::jsonb)", (pid, i, t, v1, f"vo/{i}-old.mp3"))
        rid = conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, status, video_path, edit_segments)"
                           " VALUES (%s, 'acc1', 'uid1', 'styles/a.zip', 'done', 'remixes/uid1/animate/r.mp4', '[[0, 2]]') RETURNING render_id",
                           (pid,)).fetchone()[0]
        conn.commit()
    out = c.get(base).json()
    assert out["script"]["beats"][1]["text"] == "Two." and out["script"]["voice_id"] == v1 and out["redos_left"] == 10
    assert c.post(f"{base}/redo", json={"beats": ["One.", "Two."], "voice_id": v1, "speed": 1}).status_code == 400   # nothing changed
    assert c.post(f"{base}/redo", json={"beats": ["One."], "voice_id": v1}).status_code == 400                      # wrong count
    out = c.post(f"{base}/redo", json={"beats": ["One.", "Two, but new."], "voice_id": v1, "speed": 1}).json()
    assert started and out["edits"][-1]["kind"] == "redo" and out["edits"][-1]["text"] == "Changed line 2"
    assert out["redos_left"] == 9 and out["edits_left"] == 10 and out["script"]["beats"][1]["text"] == "Two, but new."
    assert len(store) == 1 and deleted == []                         # only line 2 re-recorded, old take kept
    with pool.connection() as conn:
        snap = conn.execute("SELECT inputs FROM renders WHERE render_id = %s", (rid,)).fetchone()[0]
        assert [ln["text"] for ln in snap["lines"]] == ["One.", "Two."]
        ch = conn.execute("SELECT changes FROM renders WHERE kind = 'redo'").fetchone()[0]
        assert ch == {"lines": [1], "voice": False, "old": {"1": "Two."}}
        # the job finished it
        conn.execute("UPDATE renders SET status = 'done', video_path = 'remixes/uid1/animate/n.mp4' WHERE kind = 'redo'")
        conn.commit()
    # narrator change re-records every line
    out = c.post(f"{base}/redo", json={"beats": ["One.", "Two, but new."], "voice_id": v2, "speed": 1.1}).json()
    assert out["edits"][-1]["text"] == "Changed the narrator" and len(store) == 3
    with pool.connection() as conn:
        conn.execute("UPDATE renders SET status = 'failed' WHERE status = 'queued'")
        conn.commit()
    # undo the line change: script + voiceover come back, the first video keeps its cuts
    out = c.post(f"{base}/edits/undo").json()
    assert out["render_id"] == str(rid) and out["segments"] == [[0, 2]]
    assert out["script"]["beats"][1]["text"] == "Two." and out["script"]["voice_id"] == v1
    with pool.connection() as conn:
        assert conn.execute("SELECT storage_path FROM voiceover_lines WHERE project_id = %s AND beat_index = 1", (pid,)).fetchone()[0] == "vo/1-old.mp3"


def test_edits_need_animate_access(env, monkeypatch):
    c, pid, pool, fpath = env
    started = []
    monkeypatch.setattr(studio.animate, "START_JOB", lambda t: started.append(1))
    with pool.connection() as conn:
        conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, status, video_path)"
                     " VALUES (%s, 'acc1', 'uid1', 's', 'done', 'remixes/uid1/animate/r.mp4')", (pid,))
        conn.execute("DELETE FROM animate_access")
        conn.commit()
    assert c.post(f"/account/acc1/projects/{pid}/studio/edits", json={"text": "make it blue"}).status_code == 403
    assert c.post(f"/account/acc1/projects/{pid}/studio/redo", json={"beats": ["a"], "voice_id": "v"}).status_code == 403
    assert c.post(f"/account/acc1/projects/{pid}/studio/warm").json() == {"started": False} and not started

"""Animation styles + Animate routes (animate.py).

The zip check runs everywhere. The route tests need a real Postgres
(LIBRARY_TEST_DSN) with accounts acc1/acc2, video v1 and migrations 0038-0040;
storage and the job trigger are faked."""
import io
import json
import os
import zipfile

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import animate
import voice
from auth import verify_id_token

DSN = os.getenv("LIBRARY_TEST_DSN")


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, d in files.items():
            zf.writestr(n, d)
    return buf.getvalue()


SKILL = "---\nname: unstuckstick-animation\ndescription: Animate videos in the pro style.\n---\n# Skill\n"


def test_zip_with_skill_folder():
    info = animate.inspect_skill_zip(_zip({"mystyle/SKILL.md": SKILL, "mystyle/pro.py": "x=1", "__MACOSX/mystyle/._pro.py": "junk"}))
    assert info["name"] == "unstuckstick-animation" and info["description"].startswith("Animate") and info["file_count"] == 2


def test_zip_with_skill_at_root():
    assert animate.inspect_skill_zip(_zip({"SKILL.md": "# no frontmatter"}), "Fallback")["name"] == "Fallback"


@pytest.mark.parametrize("files,msg", [
    ({"a/b/SKILL.md": SKILL}, "no SKILL.md"),
    ({"x/readme.md": "hi"}, "no SKILL.md"),
    ({"SKILL.md": SKILL, "../evil.py": "x"}, "unsafe"),
])
def test_zip_rejected(files, msg):
    with pytest.raises(HTTPException) as e:
        animate.inspect_skill_zip(_zip(files))
    assert msg in e.value.detail


def test_not_a_zip():
    with pytest.raises(HTTPException):
        animate.inspect_skill_zip(b"hello")


BEATS = [{"label": "Hook", "text": "In 1916, a tree had a man inside."}, {"label": "Outro", "text": "It was watching them."}]


@pytest.fixture
def env(monkeypatch):
    if not DSN:
        pytest.skip("LIBRARY_TEST_DSN not set")
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=3, kwargs={"autocommit": False})
    pool.wait()
    store, started = {}, []
    for mod in (animate, voice):
        monkeypatch.setattr(mod, "get_pool", lambda: pool)
        monkeypatch.setattr(mod, "assert_account_owner", lambda a, u: None)
    monkeypatch.setattr(animate, "GET", lambda p: store[p])
    monkeypatch.setattr(animate, "PUT", lambda p, d: store.__setitem__(p, d))
    monkeypatch.setattr(animate, "DELETE", lambda p: store.pop(p, None))
    monkeypatch.setattr(animate, "START_JOB", lambda t: started.append(1))
    monkeypatch.setattr(animate, "EMAIL", lambda uid: "maker@example.com")
    app = FastAPI()
    app.include_router(animate.router)
    app.dependency_overrides[verify_id_token] = lambda: "uid1"
    with pool.connection() as conn:
        conn.execute("DELETE FROM projects")
        conn.execute("DELETE FROM sandbox_sessions")
        conn.execute("DELETE FROM animation_styles")
        conn.execute("DELETE FROM animate_access")
        conn.execute("INSERT INTO animate_access (who) VALUES ('MAKER@example.com')")
        pid = conn.execute("INSERT INTO projects (account_id, user_id, video_id, status) VALUES ('acc1', 'uid1', 'v1', 'voice')"
                           " RETURNING project_id").fetchone()[0]
        conn.execute("INSERT INTO scripts (project_id, beats) VALUES (%s, %s)", (pid, json.dumps(BEATS)))
        conn.commit()
    yield TestClient(app), str(pid), store, started, pool
    pool.close()


def _voice_lines(pool, pid, n=2):
    with pool.connection() as conn:
        for i in range(n):
            conn.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path)"
                         " VALUES (%s, %s, %s, 'calm_narrator', 1, 'm', %s)", (pid, i, BEATS[i]["text"], f"voice/{i}.mp3"))
        conn.commit()


def test_upload_style_moves_zip_and_replaces(env):
    c, pid, store, started, pool = env
    assert c.get("/account/acc1/style").json() == {"style": None}
    assert c.put("/account/acc1/style", json={"path": "users/uid2/styles/acc1.zip"}).status_code == 400
    assert c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"}).status_code == 404
    store["users/uid1/styles/acc1.zip"] = _zip({"s/SKILL.md": SKILL, "s/pro.py": "x"})
    out = c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"}).json()["style"]
    assert out["name"] == "unstuckstick-animation" and out["file_count"] == 2
    assert "users/uid1/styles/acc1.zip" not in store and any(k.startswith("styles/acc1/") for k in store)
    store["users/uid1/styles/acc1.zip"] = _zip({"SKILL.md": "---\nname: v2\n---"})
    assert c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"}).json()["style"]["name"] == "v2"
    assert c.get("/account/acc1/style").json()["style"]["name"] == "v2"


def test_animate_needs_style_and_full_voiceover(env):
    c, pid, store, started, pool = env
    r = c.post(f"/account/acc1/projects/{pid}/animate")
    assert r.status_code == 409 and "skill" in r.json()["detail"]
    store["users/uid1/styles/acc1.zip"] = _zip({"SKILL.md": SKILL})
    c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"})
    _voice_lines(pool, pid, 1)
    r = c.post(f"/account/acc1/projects/{pid}/animate")
    assert r.status_code == 409 and "voiceover" in r.json()["detail"]


def test_animate_queues_once_and_reports(env):
    c, pid, store, started, pool = env
    store["users/uid1/styles/acc1.zip"] = _zip({"SKILL.md": SKILL})
    c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"})
    _voice_lines(pool, pid)
    r1 = c.post(f"/account/acc1/projects/{pid}/animate").json()["render"]
    assert r1["status"] == "queued" and started == [1]
    r2 = c.post(f"/account/acc1/projects/{pid}/animate").json()["render"]
    assert r2["render_id"] == r1["render_id"] and started == [1]   # no second run while one is queued
    with pool.connection() as conn:
        conn.execute("UPDATE renders SET status = 'done', video_path = 'remixes/uid1/animate/x.mp4' WHERE render_id = %s", (r1["render_id"],))
        conn.commit()
        assert conn.execute("SELECT status FROM projects WHERE project_id = %s", (pid,)).fetchone()[0] == "visuals"
    out = c.get(f"/account/acc1/projects/{pid}/animate").json()
    assert out["style"] == "unstuckstick-animation" and out["render"]["status"] == "done"
    assert out["render"]["video_url"].endswith("/o/remixes%2Fuid1%2Fanimate%2Fx.mp4?alt=media")
    assert c.get("/account/acc1/projects/00000000-0000-0000-0000-000000000000/animate").status_code == 404


def test_only_listed_people(env):
    c, pid, store, started, pool = env
    with pool.connection() as conn:
        conn.execute("DELETE FROM animate_access")
        conn.commit()
    store["users/uid1/styles/acc1.zip"] = _zip({"SKILL.md": SKILL})
    assert c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"}).status_code == 403
    assert c.post(f"/account/acc1/projects/{pid}/animate").status_code == 403
    with pool.connection() as conn:
        conn.execute("INSERT INTO animate_access (who) VALUES ('uid1')")
        conn.commit()
    assert c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"}).status_code == 200


def test_animate_returns_live_progress(env, monkeypatch):
    c, pid, pool = env[0], env[1], env[4]
    with pool.connection() as conn:
        conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, status, step)"
                     " VALUES (%s, 'acc1', 'uid1', 'styles/a.zip', 'running', 'x')", (pid,))
        conn.commit()
    seen = []
    monkeypatch.setattr(animate, "GET", lambda p: (seen.append(p), b'{"phase": "drawing", "shots": []}')[1])
    r = c.get(f"/account/acc1/projects/{pid}/animate").json()["render"]
    assert r["live"]["phase"] == "drawing" and seen[0].startswith("remixes/uid1/animate/live/")


def test_admin_approves_requests(env, monkeypatch):
    c, pool = env[0], env[4]
    monkeypatch.setattr(animate, "ACCESS_REQUESTS", lambda: [
        {"uid": "uid9", "email": "new@example.com", "account_id": "a9", "asked_at": "2026-12-24T10:00:00+00:00"},
        {"uid": "uid9", "email": "new@example.com", "account_id": "a9", "asked_at": "2026-12-23T10:00:00+00:00"},
        {"uid": "uid8", "email": "", "account_id": "a8", "asked_at": None},
    ])
    # maker@example.com is listed but not an admin
    assert c.get("/animate/me").json() == {"allowed": True, "admin": False}
    assert c.get("/admin/animate-access").status_code == 403
    assert c.post("/admin/animate-access", json={"who": "new@example.com"}).status_code == 403
    with pool.connection() as conn:
        conn.execute("UPDATE animate_access SET is_admin = TRUE")
        conn.commit()
    assert c.get("/animate/me").json() == {"allowed": True, "admin": True}
    out = c.get("/admin/animate-access").json()
    assert [(r["email"] or r["uid"], r["approved"]) for r in out["requests"]] == [("new@example.com", False), ("uid8", False)]
    assert c.post("/admin/animate-access", json={"who": " New@Example.com ", "note": "asked 12-24"}).json()["approved"]
    assert c.post("/admin/animate-access", json={"who": "uid8"}).status_code == 200
    out = c.get("/admin/animate-access").json()
    assert all(r["approved"] for r in out["requests"]) and {"new@example.com", "uid8"} <= {a["who"] for a in out["allowed"]}
    assert c.post("/admin/animate-access", json={"who": "two words"}).status_code == 400
    assert c.delete("/admin/animate-access/new@example.com").json()["approved"] is False
    c.delete("/admin/animate-access/MAKER@example.com")   # admins can't remove admins
    with pool.connection() as conn:
        left = {r[0] for r in conn.execute("SELECT who FROM animate_access").fetchall()}
    assert left == {"MAKER@example.com", "uid8"}


def test_admin_check_before_0046(env, monkeypatch):
    c, pool = env[0], env[4]
    with pool.connection() as conn:
        conn.execute("ALTER TABLE animate_access DROP COLUMN is_admin")
        conn.commit()
    try:
        assert c.get("/animate/me").json() == {"allowed": True, "admin": False}
        assert c.get("/admin/animate-access").status_code == 403
    finally:
        with pool.connection() as conn:
            conn.execute("ALTER TABLE animate_access ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE")
            conn.commit()


def test_reuse_own_style_on_another_channel(env):
    c, pid, store, started, pool = env
    assert c.get("/styles").json() == {"styles": []}
    store["users/uid1/styles/acc1.zip"] = _zip({"SKILL.md": SKILL})
    c.put("/account/acc1/style", json={"path": "users/uid1/styles/acc1.zip"})
    styles = c.get("/styles").json()["styles"]
    assert [s["name"] for s in styles] == ["unstuckstick-animation"] and styles[0]["used_by"] == ["acc1"]
    assert c.put("/account/acc2/style/use", json={"from_account": "nope"}).status_code == 404
    out = c.put("/account/acc2/style/use", json={"from_account": "acc1"}).json()["style"]
    assert out["name"] == "unstuckstick-animation"
    with pool.connection() as conn:
        paths = conn.execute("SELECT DISTINCT storage_path FROM animation_styles").fetchall()
    assert len(paths) == 1                                     # same private zip, no copy
    styles = c.get("/styles").json()["styles"]
    assert len(styles) == 1 and sorted(styles[0]["used_by"]) == ["acc1", "acc2"] and styles[0]["preview_url"] is None
    with pool.connection() as conn:
        conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, status, video_path)"
                     " VALUES (%s, 'acc1', 'uid1', %s, 'done', 'remixes/uid1/animate/p.mp4')", (pid, paths[0][0]))
        conn.commit()
    assert c.get("/styles").json()["styles"][0]["preview_url"].endswith("remixes%2Fuid1%2Fanimate%2Fp.mp4?alt=media")
    # someone else's style is never listed or usable
    with pool.connection() as conn:
        conn.execute("UPDATE animation_styles SET user_id = 'uid2'")
        conn.commit()
    assert c.get("/styles").json() == {"styles": []}
    assert c.put("/account/acc2/style/use", json={"from_account": "acc1"}).status_code == 404


def test_drawn_video_saves_new_pieces_into_style(env, monkeypatch):
    c, pid, store, started, pool = env
    monkeypatch.setattr(animate, "MUX", lambda v, a: v + a)
    monkeypatch.setattr(animate, "PUT_VIDEO", lambda p, d: store.__setitem__(p, d))
    store["styles/acc1/s.zip"] = _zip({"k/SKILL.md": SKILL, "k/things.js": "cat"})
    with pool.connection() as conn:
        conn.execute("INSERT INTO animation_styles (account_id, user_id, name, storage_path, file_count, size_bytes)"
                     " VALUES ('acc1', 'uid1', 'k', 'styles/acc1/s.zip', 2, 10)")
        rid = conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, status, draw)"
                           " VALUES (%s, 'acc1', 'uid1', 'styles/acc1/s.zip', 'drawing', %s) RETURNING render_id",
                           (pid, json.dumps({"page": "p.html", "library": {"added": [{"name": "goat"}], "files": ["things.js"]}}))).fetchone()[0]
        conn.commit()
    store[f"renders/{rid}/audio.m4a"] = b"a"
    store[f"renders/{rid}/style.zip"] = _zip({"k/SKILL.md": SKILL, "k/things.js": "cat goat"})
    r = c.post(f"/account/acc1/projects/{pid}/animate/{rid}/drawn", content=b"v" * 20000)
    assert r.status_code == 200 and r.json()["render"]["status"] == "done"
    with pool.connection() as conn:
        path = conn.execute("SELECT storage_path FROM animation_styles WHERE account_id = 'acc1'").fetchone()[0]
    assert path != "styles/acc1/s.zip" and zipfile.ZipFile(io.BytesIO(store[path])).read("k/things.js") == b"cat goat"
    styles = c.get("/styles").json()["styles"]
    assert styles[0]["preview_url"]                       # the new zip still shows the channel's newest video

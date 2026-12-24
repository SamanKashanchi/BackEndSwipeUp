"""Sandbox routes (sandbox.py): a ticket only reaches its own user's renders, and
the Claude proxy enforces model, custom tools and the cost cap. Needs a real
Postgres (LIBRARY_TEST_DSN) with accounts acc1/acc2, video v1 and migrations
0038-0047; storage and Anthropic are faked."""
import base64
import json
import os

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import sandbox

DSN = os.getenv("LIBRARY_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="LIBRARY_TEST_DSN not set")


@pytest.fixture
def env(monkeypatch):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(conninfo=DSN, min_size=1, max_size=3, kwargs={"autocommit": False})
    pool.wait()
    store, signed = {}, []
    monkeypatch.setattr(sandbox, "get_pool", lambda: pool)
    monkeypatch.setattr(sandbox, "SIGN", lambda p, m="GET", ct=None, mb=None: (signed.append((m, p)), f"https://signed/{m}/{p}")[1])
    monkeypatch.setattr(sandbox, "PUT", lambda p, d, ct: store.__setitem__(p, d))
    monkeypatch.setattr(sandbox, "EXISTS", lambda p: p in store)
    app = FastAPI()
    app.include_router(sandbox.router)
    with pool.connection() as conn:
        for t in ("sandbox_sessions", "projects"):
            conn.execute(f"DELETE FROM {t}")
        pids = []
        for acc, uid in (("acc1", "uid1"), ("acc2", "uid2")):
            pid = conn.execute("INSERT INTO projects (account_id, user_id, video_id, status) VALUES (%s, %s, 'v1', 'visuals')"
                               " RETURNING project_id", (acc, uid)).fetchone()[0]
            conn.execute("INSERT INTO scripts (project_id, beats, emotion, structure, length_sec) VALUES (%s, %s, 'x', 'x', 45)",
                         (pid, json.dumps([{"label": "Hook", "text": "Hi there."}])))
            conn.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path)"
                         " VALUES (%s, 0, 'Hi there.', 'calm_narrator', 1, 'm', %s)", (pid, f"voice/{uid}.mp3"))
            conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path) VALUES (%s, %s, %s, %s)",
                         (pid, acc, uid, f"styles/{acc}/s.zip"))
            pids.append(str(pid))
        for tok, uid in (("tok1", "uid1"), ("tok2", "uid2")):
            conn.execute("INSERT INTO sandbox_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, NOW() + INTERVAL '5 minutes')",
                         (sandbox.token_hash(tok), uid))
        conn.commit()
    yield TestClient(app), pool, store, signed, pids
    pool.close()


H1 = {"Authorization": "Bearer tok1"}
H2 = {"Authorization": "Bearer tok2"}


def test_claim_only_own_renders_and_finish(env):
    c, pool, store, signed, pids = env
    assert c.post("/sandbox/claim", json={}).status_code == 401
    assert c.post("/sandbox/claim", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.post("/sandbox/step", json={"step": "x"}, headers=H1).status_code == 409      # nothing claimed yet
    spec = c.post("/sandbox/claim", json={}, headers=H1).json()["render"]
    assert spec["user_id"] == "uid1" and spec["project_id"] == pids[0] and spec["model"] == sandbox.MODEL
    assert spec["style_url"] == "https://signed/GET/styles/acc1/s.zip" and spec["lines"][0]["url"].endswith("voice/uid1.mp3")
    assert spec["beats"][0]["text"] == "Hi there." and spec["parent"] is None
    assert all("uid2" not in p and "acc2" not in p for _, p in signed)
    assert c.post("/sandbox/claim", json={}, headers=H1).status_code == 409                 # one at a time
    assert c.post("/sandbox/step", json={"step": "Drawing"}, headers=H1).json() == {"ok": True}
    # live files and uploads land under uid1 + this render only
    assert c.post("/sandbox/live", json={"name": "../x.json", "data_b64": ""}, headers=H1).status_code == 400
    assert c.post("/sandbox/live", json={"name": "003.jpg", "data_b64": base64.b64encode(b"JPG").decode()}, headers=H1).status_code == 200
    assert f"remixes/uid1/animate/live/{spec['render_id']}/003.jpg" in store
    assert c.post("/sandbox/upload-url", json={"name": "evil.sh"}, headers=H1).status_code == 400
    up = c.post("/sandbox/upload-url", json={"name": "final.mp4"}, headers=H1).json()
    assert up["url"] == f"https://signed/PUT/remixes/uid1/animate/{spec['render_id']}.mp4"
    # finish without a video = failed
    assert c.post("/sandbox/finish", json={"ok": True}, headers=H1).json() == {"ok": False}
    with pool.connection() as conn:
        assert conn.execute("SELECT status, error FROM renders WHERE render_id = %s", (spec["render_id"],)).fetchone() == ("failed", "no video was uploaded")
        # uid2's render was never touched
        assert conn.execute("SELECT status FROM renders WHERE user_id = 'uid2'").fetchone()[0] == "queued"
    assert c.post("/sandbox/claim", json={}, headers=H1).json() == {"render": None}         # idle, ticket kept alive


def test_done_and_edit_spec(env):
    c, pool, store, signed, pids = env
    spec = c.post("/sandbox/claim", json={}, headers=H2).json()["render"]
    store[f"remixes/uid2/animate/{spec['render_id']}.mp4"] = b"mp4"
    assert c.post("/sandbox/finish", json={"ok": True, "reply": "hi"}, headers=H2).json() == {"ok": True}
    with pool.connection() as conn:
        assert conn.execute("SELECT status, video_path, reply FROM renders WHERE render_id = %s", (spec["render_id"],)).fetchone() == \
            ("done", f"remixes/uid2/animate/{spec['render_id']}.mp4", None)
        assert conn.execute("SELECT status FROM projects WHERE project_id = %s", (pids[1],)).fetchone()[0] == "exported"
        conn.execute("UPDATE renders SET edit_segments = '[[0, 1]]' WHERE render_id = %s", (spec["render_id"],))
        conn.execute("INSERT INTO renders (project_id, account_id, user_id, style_path, parent_id, instruction, at_sec)"
                     " VALUES (%s, 'acc2', 'uid2', 's', %s, 'make it red', 1.5)", (pids[1], spec["render_id"]))
        conn.commit()
    edit = c.post("/sandbox/claim", json={"edits_only": True}, headers=H2).json()["render"]
    assert edit["parent_id"] == spec["render_id"] and edit["instruction"] == "make it red" and edit["model"] == sandbox.EDIT_MODEL
    assert edit["parent"]["edit_segments"] == [[0, 1]] and edit["parent"]["work_url"].endswith(f"renders/{spec['render_id']}/work.zip")
    store[f"remixes/uid2/animate/{edit['render_id']}.mp4"] = b"mp4"
    store[f"remixes/uid2/animate/{edit['render_id']}-edit.mp4"] = b"cut"
    assert c.post("/sandbox/finish", json={"ok": True, "reply": "Made it red.", "cuts": True}, headers=H2).json()["ok"]
    with pool.connection() as conn:
        assert conn.execute("SELECT reply, edited_path, edit_segments FROM renders WHERE render_id = %s", (edit["render_id"],)).fetchone() == \
            ("Made it red.", f"remixes/uid2/animate/{edit['render_id']}-edit.mp4", [[0, 1]])


def _sse(*events):
    return b"".join(b"event: x\ndata: " + json.dumps(e).encode() + b"\n\n" for e in events)


def test_claude_proxy(env, monkeypatch):
    c, pool, store, signed, pids = env
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.headers.get("x-api-key"), json.loads(req.content)))
        return httpx.Response(200, content=_sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 1000, "cache_read_input_tokens": 10000, "output_tokens": 1}}},
            {"type": "message_delta", "usage": {"output_tokens": 500}}), headers={"content-type": "text/event-stream"})
    monkeypatch.setattr(sandbox, "UPSTREAM", lambda: httpx.MockTransport(handler))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "real-key")
    body = {"model": "claude-opus-5-6", "max_tokens": 999999, "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"name": "bash", "input_schema": {"type": "object"}}], "mcp_servers": [{"url": "x"}]}
    assert c.post("/sandbox/v1/messages", json=body, headers={"x-api-key": "tok1"}).status_code == 409   # nothing claimed
    rid = c.post("/sandbox/claim", json={}, headers=H1).json()["render"]["render_id"]
    bad = dict(body, tools=[{"type": "web_search_20250305", "name": "web_search"}])
    assert c.post("/sandbox/v1/messages", json=bad, headers={"x-api-key": "tok1"}).status_code == 400
    r = c.post("/sandbox/v1/messages", json=body, headers={"x-api-key": "tok1"})
    assert r.status_code == 200 and b"message_delta" in r.content
    key, sent = seen[-1]
    assert key == "real-key" and sent["model"] == sandbox.MODEL and sent["max_tokens"] == sandbox.MAX_TOKENS
    assert sent["stream"] is True and "mcp_servers" not in sent
    with pool.connection() as conn:
        tin, tout, cost = conn.execute("SELECT input_tokens, output_tokens, cost_usd FROM renders WHERE render_id = %s", (rid,)).fetchone()
    assert (tin, tout) == (11000, 500) and abs(float(cost) - (1000 * 4 + 10000 * 0.2 + 500 * 20) / 1e6) < 1e-4
    with pool.connection() as conn:   # not enough budget left for one more worst-case call
        conn.execute("UPDATE renders SET cost_usd = %s WHERE render_id = %s", (sandbox.MAX_USD - sandbox._reserve(sandbox.MODEL) + 0.01, rid))
        conn.commit()
    r = c.post("/sandbox/v1/messages", json=body, headers={"x-api-key": "tok1"})
    assert r.status_code == 402 and len(seen) == 1

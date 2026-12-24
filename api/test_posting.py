"""Tests for the pure parts of posting.py (no DB, no network)."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import posting as p  # noqa: E402


def test_profile_name_is_safe():
    assert p.profile_name("AbC123xyz") == "su_AbC123xyz"
    assert p.profile_name("a-b_c/d") == "su_abcd"


def test_connected_accounts_skips_empty_and_flags_reconnect():
    prof = {"social_accounts": {
        "instagram": {"display_name": "calm.minds", "social_images": "https://x/y.jpg"},
        "tiktok": "",
        "youtube": {"username": "calmminds", "reauth_required": True},
        "x": {"username": "ignored"},
    }}
    got = p.connected_accounts(prof)
    assert set(got) == {"instagram", "youtube"}
    assert got["instagram"] == {"name": "calm.minds", "avatar": "https://x/y.jpg", "reconnect": False}
    assert got["youtube"]["reconnect"] is True
    assert p.connected_accounts(None) == {}
    assert p.connected_accounts({"social_accounts": {"tiktok": {}}}) == {}


def test_pick_platforms_needs_connected_and_wanted():
    connected = {"instagram": {"reconnect": False}, "youtube": {"reconnect": True}, "tiktok": {"reconnect": False}}
    assert p.pick_platforms(["TikTok", "instagram", "youtube", "x"], connected) == ["instagram", "tiktok"]
    assert p.pick_platforms([], connected) == []
    assert p.pick_platforms(None, connected) == []


def test_youtube_title():
    assert p.youtube_title("Hook line", "cap") == "Hook line"
    assert p.youtube_title("", "first line\nsecond") == "first line"
    assert p.youtube_title(None, None) == "New video"
    long = "x" * 150
    assert len(p.youtube_title(long, "")) == 100


def test_upload_form_fields():
    form = p.upload_form(video_url="https://v/1.mp4", user="su_u", platforms=["instagram", "tiktok", "youtube"],
                         title="Hook", caption="My caption #tag")
    keys = [k for k, _ in form]
    assert ("video", "https://v/1.mp4") in form and ("user", "su_u") in form
    assert keys.count("platform[]") == 3
    assert ("title", "My caption #tag") in form
    assert ("youtube_title", "Hook") in form
    assert ("is_aigc", "true") in form
    ig_only = p.upload_form(video_url="u", user="s", platforms=["instagram"], title="H", caption="")
    assert ("title", "H") in ig_only
    assert not any(k.startswith("youtube") or k == "is_aigc" for k, _ in ig_only)


def test_read_outcome():
    assert p.read_outcome({"status": "in_progress"})[0] == "sending"
    state, results, err = p.read_outcome({"status": "completed", "results": [
        {"platform": "instagram", "success": True, "post_url": "https://ig/p/1"},
        {"platform": "tiktok", "success": False, "error": "token expired"},
    ]})
    assert state == "posted" and err is None
    assert results[0]["url"] == "https://ig/p/1" and results[1]["error"] == "token expired"
    state, _, err = p.read_outcome({"status": "completed", "results": [{"platform": "tiktok", "success": False, "error": "x"}]})
    assert state == "failed" and "tiktok" in err
    assert p.read_outcome({"status": "failed", "message": "bad video"})[0:3:2] == ("failed", "bad video")
    state, results, _ = p.read_outcome({"status": "completed", "results": {"youtube": {"success": True, "url": "u"}}})
    assert state == "posted" and results[0]["platform"] == "youtube"


# ── cron flow with fakes (no DB, no Firestore, no network) ───────────────────

from datetime import datetime, timedelta, timezone  # noqa: E402


class _Snap:
    def __init__(self, d):
        self._d = d
        self.exists = d is not None

    def to_dict(self):
        return dict(self._d)


class _Ref:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def get(self):
        return _Snap(self.store.get(self.key))

    def set(self, fields, merge=False):
        self.store.setdefault(self.key, {}).update(fields)


class _Cur:
    """Answers the few queries _send_due/_poll_sending make; records updates."""
    def __init__(self, rows, video="renders/u/p.mp4"):
        self.rows, self.video, self.updates, self._last = rows, video, [], None

    def execute(self, sql, args=()):
        if sql.lstrip().startswith("UPDATE"):
            self.updates.append((sql, args))
            self._last = None
        elif "FROM projects" in sql:
            self._last = [(self.video,)]
        else:
            self._last = self.rows

    def fetchall(self):
        return self._last or []

    def fetchone(self):
        return (self._last or [None])[0]


def test_send_then_poll(monkeypatch):
    now = datetime(2026, 12, 30, 18, 0, tzinfo=timezone.utc)
    store = {("u1", "acc", "post1"): {"autoPost": True, "status": "scheduled", "scheduledAt": now,
                                      "title": "Hook", "caption": "cap"}}
    monkeypatch.setattr(p, "_post_ref", lambda uid, a, pid: _Ref(store, (uid, a, pid)))
    calls = []

    def fake_call(method, path, **kw):
        calls.append((method, path, kw))
        if path == "/upload":
            return {"success": True, "request_id": "req-1"}
        return {"status": "completed", "results": [{"platform": "instagram", "success": True, "url": "https://ig/1"}]}

    monkeypatch.setattr(p, "_call", fake_call)
    import animate
    monkeypatch.setattr(animate, "_video_url", lambda path: f"https://storage/{path}")

    cur = _Cur([("row1", "u1", "acc", "post1", "11111111-1111-1111-1111-111111111111", ["instagram"], now, 0)])
    assert p._send_due(cur, now) == 1
    method, path, kw = calls[0]
    assert path == "/upload" and ("video", "https://storage/renders/u/p.mp4") in kw["data"]
    assert store[("u1", "acc", "post1")]["uploadPost"]["state"] == "sending"
    assert store[("u1", "acc", "post1")]["status"] == "scheduled"

    cur = _Cur([("row1", "u1", "acc", "post1", ["instagram"], "req-1", now)])
    assert p._poll_sending(cur, now + timedelta(minutes=5)) == 1
    doc = store[("u1", "acc", "post1")]
    assert doc["status"] == "posted" and doc["uploadPost"]["results"][0]["url"] == "https://ig/1"


def test_send_skips_cancelled_and_moved(monkeypatch):
    now = datetime(2026, 12, 30, 18, 0, tzinfo=timezone.utc)
    store = {("u1", "acc", "gone"): None,
             ("u1", "acc", "later"): {"autoPost": True, "status": "scheduled", "scheduledAt": now + timedelta(hours=1)}}
    store = {k: v for k, v in store.items() if v is not None}
    monkeypatch.setattr(p, "_post_ref", lambda uid, a, pid: _Ref(store, (uid, a, pid)))
    monkeypatch.setattr(p, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not send")))
    pid = "11111111-1111-1111-1111-111111111111"
    cur = _Cur([("r1", "u1", "acc", "gone", pid, ["instagram"], now, 0),
                ("r2", "u1", "acc", "later", pid, ["instagram"], now, 0)])
    assert p._send_due(cur, now) == 0
    assert "cancelled" in cur.updates[0][0]
    assert cur.updates[1][1][0] == now + timedelta(hours=1)

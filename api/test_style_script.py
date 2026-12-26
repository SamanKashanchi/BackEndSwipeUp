"""An uploaded skill's SCRIPT.md decides how hook, structure and script are written."""
import io
import zipfile
from unittest.mock import MagicMock

from fastapi import HTTPException

import animate
import script
from test_script import BRIEF, FAKE_CTX, client  # noqa: F401

MD = """---
name: teddy
feeling: amused
structure: story
hooks: comparison, nonsense, list
length: 55 s
---
# How this channel talks
Dry and short.

## Ending
No moral.

## amused
The baby never laughs.

## moved
A quiet look.
"""


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, t in files.items():
            zf.writestr(n, t)
    return buf.getvalue()


def test_parse():
    s = script.parse_style_script(MD)
    assert (s["feeling"], s["structure"], s["hooks"]) == ("amused", "story", ["comparison", "list"])
    assert "No moral." in s["always"] and "never laughs" not in s["always"] and "name:" not in s["always"]
    assert set(s["feelings"]) == {"amused", "moved"}


def test_unknown_ids_are_ignored():
    s = script.parse_style_script("---\nname: a\nfeeling: hungry\nstructure: poem\n---\nDry.")
    assert (s["feeling"], s["structure"], s["hooks"]) == (None, None, [])
    assert s["length"] is None
    assert script.parse_style_script("---\nlength: 900\n---\nDry.")["length"] == script.MAX_LEN


def test_read_from_the_stored_zip(monkeypatch):
    zips = {"with": _zip({"t/SKILL.md": "x", "t/SCRIPT.md": MD, "t/films/a/SCRIPT.md": "no"}),
            "without": _zip({"t/SKILL.md": "x", "t/films/a/SCRIPT.md": "no"}), "broken": b"no zip"}
    monkeypatch.setattr(animate, "GET", lambda p: zips[p])
    script._style_script.cache_clear()
    assert script._channel_style("with")["structure"] == "story"
    for p in ("without", "broken", "missing", None):
        assert script._channel_style(p) == {}
    script._style_script.cache_clear()


def test_every_writing_step_gets_the_rules(client, monkeypatch):
    monkeypatch.setattr(script, "_context", lambda b: {**FAKE_CTX, "style": script.parse_style_script(MD)})
    base = {"brief": BRIEF, "emotion": "amused"}
    beats = [{"label": "x", "text": "y"}] * 5
    r = client.post("/script/hooks", json=base).json()
    assert r["recommended_structure"] == "story"
    full = {**base, "structure": "story", "length_sec": 45}
    client.post("/script/build", json={**full, "hook": {"type": "list", "line": "One cake"}})
    client.post("/script/beat", json={**full, "beats": beats, "index": 1})
    client.post("/script/beat-options", json={**full, "beats": beats, "index": 0})
    client.post("/script/hook-check", json={**base, "line": "One cake"})
    assert len(client.calls) == 5
    for prompt, _, _ in client.calls:
        assert "No moral." in prompt and "never laughs" in prompt and "A quiet look." not in prompt
    assert "in this order: comparison, list, " in client.calls[0][0]
    r = client.post("/script/source", json=BRIEF).json()
    assert r["original_emotion"] == r["style_emotion"] == "amused"
    assert len(client.calls) == 5  # the skill knows the feeling: no AI call
    assert r["video"]["video_id"]


def test_without_rules_nothing_changes(client):
    client.post("/script/hooks", json={"brief": BRIEF, "emotion": "amused"})
    assert "channel_rules" not in client.calls[0][0]
    assert script.hook_types(FAKE_CTX, "amused") == script.EMOTION_BY_ID["amused"]["hooks"]


def test_options_tell_what_the_skill_decided(client, monkeypatch):
    assert client.get("/script/options").json()["style"] is None
    monkeypatch.setattr(script, "_style_path", lambda cur, a: a)
    monkeypatch.setattr(script, "_channel_style", lambda p: script.parse_style_script(MD) if p == "acc1" else {})
    monkeypatch.setattr(script, "get_pool", MagicMock())
    r = client.get("/script/options", params={"account_id": "acc1"}).json()
    assert r["style"] == {"feeling": "amused", "structure": "story", "hooks": ["comparison", "list"], "length": 55}
    assert len(r["emotions"]) == 6
    assert client.get("/script/options", params={"account_id": "other"}).json()["style"] is None


def test_options_of_a_foreign_channel_are_refused(client, monkeypatch):
    def no(a, u):
        raise HTTPException(status_code=403)
    monkeypatch.setattr(script, "assert_account_owner", no)
    assert client.get("/script/options", params={"account_id": "acc1"}).status_code == 403

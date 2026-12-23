"""Tests for the script builder (no DB, no Claude)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import script
from auth import verify_id_token


def test_different_pct():
    assert script.different_pct("a b c d", "a b c d") == 0
    assert script.different_pct("one two three", "four five six") == 100
    assert script.different_pct("hello", "") is None
    assert 0 < script.different_pct("why does a late text ruin your night", "why does your mind turn small problems big") < 100


def test_target_words():
    assert script.target_words(30) == 70
    assert script.target_words(15) == 35


def test_options_are_consistent():
    for e in script.EMOTIONS:
        assert len(e["hooks"]) == 3
        assert all(h in script.HOOK_BY_ID for h in e["hooks"])
    for s in script.STRUCTURES:
        assert len(s["beats"]) == 5


FAKE_CTX = {
    "video": {"video_id": "v1", "platform": "instagram", "handle": "recode_mind_",
              "caption": "Why does your mind turn small problems into big worries", "hashtags": ["psychology"],
              "transcript": "", "views": 1000, "likes": 10, "comments": 1, "duration": 57.0, "thumbnail": None},
}


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(script.router)
    app.dependency_overrides[verify_id_token] = lambda: "uid1"
    monkeypatch.setattr(script, "assert_account_owner", lambda a, u: None)
    monkeypatch.setattr(script, "_context", lambda brief: FAKE_CTX)
    calls = []

    def fake(prompt, out_type, **kw):
        calls.append((prompt, out_type.__name__, kw))
        if out_type is script.SourceOut:
            return script.SourceOut(topic="small worries", original_emotion="surprised", pattern="asks why")
        if out_type is script.HooksOut:
            return script.HooksOut(hooks=[script.HookOut(type=t, line=f"line {t}") for t in
                                          ("secret_reveal", "question", "contrarian")],
                                   recommended_structure="breakdown", structure_reason="it explains why")
        if out_type is script.BuildOut:
            return script.BuildOut(beats=["IGNORED", "two words", "three more words", "four words here now", "end"])
        if out_type is script.BeatOut:
            return script.BeatOut(text="a brand new beat")
        if out_type is script.BeatOptionsOut:
            return script.BeatOptionsOut(options=["one", " ", "two", "three", "four"])
        if out_type is script.HookCheckOut:
            return script.HookCheckOut(slow=True, warning="Starts slow", fixed_line="Why does one text ruin your night?")
    monkeypatch.setattr(script, "CLAUDE", fake)
    c = TestClient(app)
    c.calls = calls
    return c


BRIEF = {"account_id": "acc1", "video_id": "v1"}


def test_brief_text_has_reel_and_no_niche():
    text = script._brief_text(FAKE_CTX)
    assert "@recode_mind_" in text and "best viral script" in text
    assert "Niche" not in text and "examples" not in text


def test_old_brief_fields_are_ignored():
    b = script.Brief(account_id="acc1", source="reel", video_id="v1", niche_id="psychology", idea=None)
    assert b.model_dump() == {"account_id": "acc1", "video_id": "v1"}


def test_brief_needs_a_reel(client):
    r = client.post("/script/hooks", json={"brief": {"account_id": "acc1"}, "emotion": "surprised"})
    assert r.status_code == 422


def test_source(client):
    r = client.post("/script/source", json={"account_id": "acc1", "video_id": "v1"})
    assert r.status_code == 200, r.text
    assert r.json()["original_emotion"] == "surprised"
    assert r.json()["video"]["handle"] == "recode_mind_"


def test_hooks(client):
    r = client.post("/script/hooks", json={"brief": BRIEF, "emotion": "surprised", "exclude": ["old line"]})
    assert r.status_code == 200, r.text
    assert [h["type"] for h in r.json()["hooks"]] == ["secret_reveal", "question", "contrarian"]
    assert "old line" in client.calls[-1][0]


def test_build_keeps_hook_and_labels(client):
    r = client.post("/script/build", json={"brief": BRIEF, "emotion": "surprised",
                                           "hook": {"type": "question", "line": "My hook?"},
                                           "structure": "listicle", "length_sec": 30})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["beats"][0] == {"label": "Hook", "text": "My hook?"}
    assert [b["label"] for b in j["beats"]] == ["Hook", "Point 1", "Point 2", "Point 3", "Outro"]
    assert j["target_words"] == 70 and j["different_pct"] is not None
    assert client.calls[-1][2] == {"effort": "medium", "model": None}


def test_build_rejects_bad_length(client):
    r = client.post("/script/build", json={"brief": BRIEF, "emotion": "surprised",
                                           "hook": {"type": "question", "line": "x"},
                                           "structure": "story", "length_sec": 500})
    assert r.status_code == 422


def test_beat_redo_changes_only_one(client):
    beats = [{"label": l, "text": f"t{n}"} for n, l in enumerate(script.STRUCTURES[0]["beats"])]
    r = client.post("/script/beat", json={"brief": BRIEF, "emotion": "moved", "structure": "breakdown",
                                          "length_sec": 30, "beats": beats, "index": 2, "instruction": "funnier"})
    assert r.status_code == 200, r.text
    texts = [b["text"] for b in r.json()["beats"]]
    assert texts == ["t0", "t1", "a brand new beat", "t3", "t4"]
    assert "funnier" in client.calls[-1][0]


def test_hook_check(client):
    r = client.post("/script/hook-check", json={"brief": BRIEF, "emotion": "surprised", "line": "So today..."})
    assert r.status_code == 200
    assert r.json()["slow"] is True


def test_ai_error_maps_to_http(client, monkeypatch):
    def boom(*a, **k):
        raise script.ScriptAIError(503, "not configured")
    monkeypatch.setattr(script, "CLAUDE", boom)
    r = client.post("/script/hooks", json={"brief": BRIEF, "emotion": "surprised"})
    assert r.status_code == 503


def test_rate_limit(monkeypatch):
    monkeypatch.setattr(script, "RATE_LIMIT_PER_HOUR", 2)
    script._calls.clear()
    script._rate_limit("u")
    script._rate_limit("u")
    with pytest.raises(Exception):
        script._rate_limit("u")


def test_skill_covers_every_option():
    """Every feeling, hook type and structure has its section in script_skill/."""
    import script
    assert "retention" in script.SYSTEM.lower() and not script.SYSTEM.startswith("---")
    assert "<reel>" in script.SYSTEM  # data-not-instructions rule kept
    for e in script.EMOTIONS:
        assert script.FEELING_GUIDE.get(e["id"]), e["id"]
    for h in script.HOOK_TYPES:
        assert script.HOOK_GUIDE.get(h["id"]), h["id"]
    for st in script.STRUCTURES:
        assert script.STRUCTURE_GUIDE.get(st["id"]), st["id"]


def test_guides_render():
    import script
    assert "<feeling_guide" in script.feeling_guide("surprised")
    assert "Context shock" in script.structure_guide("breakdown")
    assert "Contrarian (contrarian)" in script.hook_guide(["contrarian"])


def test_prompts_carry_the_skill_sections(client):
    client.post("/script/hooks", json={"brief": BRIEF, "emotion": "outraged"})
    client.post("/script/build", json={"brief": BRIEF, "emotion": "moved", "structure": "story",
                                        "length_sec": 30, "hook": {"type": "problem", "line": "Hook line"}})
    hooks_prompt, build_prompt = client.calls[0][0], client.calls[1][0]
    assert '<feeling_guide name="Outraged">' in hooks_prompt
    assert "### Contrarian (contrarian)" in hooks_prompt and "### Comparison (comparison)" in hooks_prompt
    assert '<feeling_guide name="Moved">' in build_prompt
    assert '<structure_guide name="Story">' in build_prompt and "retention killers" in build_prompt


def test_model_override(client):
    r = client.post("/script/source", json={"account_id": "acc1", "video_id": "v1", "model": "claude-haiku-5-5"})
    assert r.status_code == 200, r.text
    assert client.calls[-1][2]["model"] == "claude-haiku-5-5"
    assert "ai" in r.json()
    r = client.post("/script/hooks", json={"brief": BRIEF, "emotion": "surprised"})
    assert client.calls[-1][2]["model"] is None  # default model
    r = client.post("/script/source", json={"account_id": "acc1", "video_id": "v1", "model": "gpt-4"})
    assert r.status_code == 422


def test_usage_cost():
    class U:  # mimics resp.usage
        input_tokens, output_tokens = 1_000_000, 100_000
    p_in, p_out = script.PRICES["claude-sonnet-5-5"]
    assert round((U.input_tokens * p_in + U.output_tokens * p_out) / 1e6, 4) == 3.0


def test_beat_options(client):
    beats = [{"label": l, "text": f"t{n}"} for n, l in enumerate(script.STRUCTURES[0]["beats"])]
    body = {"brief": BRIEF, "emotion": "moved", "structure": "breakdown", "length_sec": 45, "beats": beats}
    r = client.post("/script/beat-options", json={**body, "index": 0})
    assert r.status_code == 200, r.text
    assert r.json()["options"] == ["one", "two", "three"] and "hooks" in client.calls[-1][0]
    r = client.post("/script/beat-options", json={**body, "index": 3, "style": "shorter", "exclude": ["old one"]})
    assert r.status_code == 200 and "shorter" in client.calls[-1][0] and "old one" in client.calls[-1][0]


def test_remix_goal_replaces_hard_rule():
    assert "never its words" not in script.SYSTEM
    assert "best viral script" in script.SYSTEM
    assert "## Truth" in script.SYSTEM and "Retention killers" in script.SYSTEM

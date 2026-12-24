"""Tests for suggested-creator helpers (no DB)."""
import suggestions
from suggestions import interleave, parse_niche_ids


def _r(n, h):
    return {"niche_id": n, "platform": "instagram", "handle": h}


def test_parse_niche_ids():
    assert parse_niche_ids(" psychology,,storytime,psychology") == ["psychology", "storytime"]
    assert parse_niche_ids(None) == []


def test_interleave_round_robin_and_dedupe():
    rows = {"a": [_r("a", "x"), _r("a", "y"), _r("a", "z")], "b": [_r("b", "x"), _r("b", "w")]}
    out = interleave(rows, ["a", "b"], 10)
    assert [r["handle"] for r in out] == ["x", "w", "y", "z"]


def test_interleave_limit():
    rows = {"a": [_r("a", str(i)) for i in range(10)]}
    assert len(interleave(rows, ["a"], 3)) == 3


def test_request_fill_throttled(monkeypatch):
    calls = []
    monkeypatch.setattr(suggestions, "START_JOB", lambda: calls.append(1))
    monkeypatch.setattr(suggestions, "_last_trigger", 0.0)
    assert suggestions.request_fill("t") is True
    assert suggestions.request_fill("t") is False
    assert len(calls) == 1


def test_request_fill_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("no")
    monkeypatch.setattr(suggestions, "START_JOB", boom)
    monkeypatch.setattr(suggestions, "_last_trigger", 0.0)
    assert suggestions.request_fill("t") is False


def test_request_fill_disabled(monkeypatch):
    monkeypatch.setenv("SUGGEST_TRIGGER_ENABLED", "0")
    monkeypatch.setattr(suggestions, "_last_trigger", 0.0)
    assert suggestions.request_fill("t") is False


def test_mix_platforms_round_robin():
    from api.suggestions import mix_platforms
    rows = [{"platform": "instagram", "handle": f"i{n}"} for n in range(3)] + \
           [{"platform": "tiktok", "handle": "t0"}, {"platform": "youtube", "handle": "y0"}]
    assert [r["handle"] for r in mix_platforms(rows)] == ["i0", "t0", "y0", "i1", "i2"]

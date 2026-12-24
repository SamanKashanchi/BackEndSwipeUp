"""Tests for keyword suggestion helpers (no DB, no network)."""
import keyword_suggestions as ks


def test_clean_keyword():
    assert ks.clean_keyword("#Dark  Psychology ") == "dark psychology"
    assert ks.clean_keyword("#fyp") == ""
    assert ks.clean_keyword("For You") == ""  # 'foryou' generic
    assert ks.clean_keyword("x" * 80) == ""


def test_dedupe_keeps_order_and_limit():
    assert ks.dedupe(["Stoicism", "#stoicism", "viral", "egypt", "rome"], 2) == ["stoicism", "egypt"]


def test_build_prompt_has_context():
    body = ks.SuggestBody(handle="mindstick", bio="psych facts", niche_ids=["psychology"])
    p = ks.build_prompt(body, ["Psychology"], ["darkpsychology", "mindset"])
    assert "@mindstick" in p and "Psychology" in p and "darkpsychology" in p


def test_endpoint_uses_ai_then_falls_back(monkeypatch):
    monkeypatch.setattr(ks, "_niche_context", lambda ids: (["Psychology"], ["darkpsychology", "fyp", "mindstick"]))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setattr(ks, "ASK", lambda p: ["Dark Psychology", "#mindstick", "body language"])
    body = ks.SuggestBody(handle="mindstick", niche_ids=["psychology"])
    assert ks.suggest_keywords(body, uid="u") == {"keywords": ["dark psychology", "body language"], "source": "ai"}

    def boom(p):
        raise RuntimeError("down")
    monkeypatch.setattr(ks, "ASK", boom)
    assert ks.suggest_keywords(body, uid="u") == {"keywords": ["darkpsychology"], "source": "hashtags"}


def test_endpoint_nothing_known(monkeypatch):
    monkeypatch.setattr(ks, "_niche_context", lambda ids: ([], []))
    assert ks.suggest_keywords(ks.SuggestBody(), uid="u") == {"keywords": [], "source": "none"}

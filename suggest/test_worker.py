"""Tests for the suggest worker's pure helpers (no DB, no network)."""
from datetime import datetime, timedelta, timezone

import worker

NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)


def _post(days_ago, likes=100, pinned=False, typ="Video", alt="May be a doodle"):
    ts = (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")
    return {"timestamp": ts, "likesCount": likes, "isPinned": pinned, "type": typ, "alt": alt,
            "caption": "hello\nworld", "displayUrl": f"https://img/{days_ago}.jpg"}


def _profile(**kw):
    p = {"username": "Some.Page", "fullName": "Some Page", "biography": "psych facts",
         "followersCount": 20000, "private": False,
         "latestPosts": [_post(400, pinned=True), _post(2, 50), _post(5, 150)]}
    p.update(kw)
    return p


def test_pick_candidates_skips_known_private_and_dupes():
    rows = [
        {"username": "A", "seed_username": "s1"},
        {"username": "b", "seed_username": "s1", "is_private": True},
        {"username": "a", "seed_username": "s2"},
        {"username": "known", "seed_username": "s2"},
        {"username": "c", "seed_username": "S2"},
    ]
    assert worker.pick_candidates(rows, {"known"}, 10) == [("a", "s1"), ("c", "s2")]
    assert worker.pick_candidates(rows, set(), 1) == [("a", "s1")]


def test_pick_candidates_round_robin_over_seeds():
    rows = [{"username": f"x{i}", "seed_username": "s1"} for i in range(5)]
    rows += [{"username": f"y{i}", "seed_username": "s2"} for i in range(5)]
    got = [h for h, _ in worker.pick_candidates(rows, set(), 4)]
    assert got == ["x0", "y0", "x1", "y1"]


def test_summarize_profile():
    s = worker.summarize_profile(_profile(), NOW)
    assert s["handle"] == "some.page"
    assert s["last_post_at"] == NOW - timedelta(days=2)
    assert s["median_likes"] == 100
    assert s["image_url"] == "https://img/2.jpg"  # pinned post skipped
    assert s["captions"][0] == "hello world"
    assert s["videos"] == 3


def test_rule_check():
    ok = worker.summarize_profile(_profile(), NOW)
    assert worker.rule_check(ok, NOW) is None
    assert worker.rule_check(worker.summarize_profile(_profile(private=True), NOW), NOW) == "private"
    assert worker.rule_check(worker.summarize_profile(_profile(followersCount=10), NOW), NOW) == "too few followers"
    assert worker.rule_check(worker.summarize_profile(_profile(followersCount=9_000_000), NOW), NOW) == "too big"
    stale = _profile(latestPosts=[_post(90)])
    assert "no post" in worker.rule_check(worker.summarize_profile(stale, NOW), NOW)
    photos = _profile(latestPosts=[_post(1, typ="Image")])
    assert worker.rule_check(worker.summarize_profile(photos, NOW), NOW) == "no videos"


def test_choose_seeds_prefers_unused_niche_creators():
    assert worker.choose_seeds(["a", "b", "c"], {"a"}, ["x", "b"]) == ["b", "c", "x"]
    assert worker.choose_seeds(["a"], {"a"}, []) == []


def test_build_prompt_mentions_niche_and_labels():
    s = worker.summarize_profile(_profile(), NOW)
    txt = worker.build_prompt("Psychology", ["psykeeu"], s)
    assert "Niche: Psychology" in txt and "@psykeeu" in txt and "May be a doodle" in txt


def test_clean_summary():
    assert worker.clean_summary('  "Hand-drawn  stick figures\nexplaining psychology."  ') == \
        "Hand-drawn stick figures explaining psychology"
    assert worker.clean_summary("") is None
    assert worker.clean_summary(None) is None
    assert len(worker.clean_summary("x" * 200)) == 90


def test_verdict_has_summary():
    v = worker.Verdict(fits_niche=True, animated=True, reason="r", summary="Doodle money explainers")
    assert v.summary == "Doodle money explainers"

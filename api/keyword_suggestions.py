"""Keyword suggestions for onboarding (SwipeUp Animation).

POST /suggest-keywords
  {"platform": "instagram", "handle": "...", "full_name": "...", "bio": "...",
   "niche_ids": ["psychology"]}
-> {"keywords": ["dark psychology", ...], "source": "ai" | "hashtags" | "none"}

Claude Haiku picks up to 8 search keywords from what we know about the new
channel (handle, name, bio, picked niches) plus the hashtags the niches' own
creators actually used on their recent videos, weighted by views. Keywords
are searched on TikTok + YouTube Shorts (keywords.KEYWORD_SEARCH_PLATFORMS),
so they must work as search terms there: 1-3 words, specific, no #fyp.
If Claude is unavailable it falls back to the top niche hashtags.
One call costs about $0.0003. Never 5xx: worst case it returns [].

Env: ANTHROPIC_API_KEY, KEYWORD_SUGGEST_MODEL (default claude-haiku-5-5).
"""
from __future__ import annotations

import logging
import os
import re

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from auth import verify_id_token
from db import get_pool
from keywords import MAX_KEYWORD_LEN
from preset_niches import clean_niche_ids

log = logging.getLogger("swipeup.keyword_suggestions")

router = APIRouter()

MODEL = os.getenv("KEYWORD_SUGGEST_MODEL", "claude-haiku-5-5")
MAX_SUGGESTIONS = 8
HASHTAG_DAYS = 90
GENERIC = {
    "fyp", "foryou", "foryoupage", "viral", "explore", "explorepage", "reels", "reel",
    "trending", "trend", "instagood", "instagram", "tiktok", "shorts", "youtubeshorts",
    "follow", "like", "likes", "love", "video", "videos", "fy", "fypシ", "viralvideo",
    "reelsinstagram", "instadaily", "foryourpage", "xyzbca", "capcut",
}


class SuggestBody(BaseModel):
    platform: str = Field(default="instagram", max_length=20)
    handle: str = Field(default="", max_length=100)
    full_name: str = Field(default="", max_length=200)
    bio: str = Field(default="", max_length=1000)
    niche_ids: list[str] = Field(default_factory=list, max_length=20)


class Suggestions(BaseModel):
    keywords: list[str] = Field(description="up to 8 search keywords, best first")


def clean_keyword(raw: str) -> str:
    """Lowercase, drop '#', collapse spaces, cap length. '' if unusable."""
    s = re.sub(r"\s+", " ", (raw or "").replace("#", " ")).strip().lower()
    if not s or len(s) > MAX_KEYWORD_LEN or s.replace(" ", "") in GENERIC:
        return ""
    return s


def dedupe(words: list[str], limit: int = MAX_SUGGESTIONS) -> list[str]:
    out: list[str] = []
    for w in words:
        c = clean_keyword(w)
        if c and c not in out:
            out.append(c)
        if len(out) >= limit:
            break
    return out


def _niche_context(niche_ids: list[str]) -> tuple[list[str], list[str]]:
    """(niche names, top hashtags of the niches' creators by total views)."""
    if not niche_ids:
        return [], []
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM preset_niches WHERE niche_id = ANY(%s) AND active ORDER BY sort_order",
                        (niche_ids,))
            names = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT lower(tag) AS t, count(*) AS n, sum(coalesce(v.views, 0)) AS views"
                "  FROM preset_niche_creators pnc"
                "  JOIN videos v ON v.creator_id = pnc.creator_id"
                "  CROSS JOIN LATERAL unnest(v.hashtags) AS tag"
                " WHERE pnc.niche_id = ANY(%s)"
                "   AND coalesce(v.time_posted, v.scraped_at) > NOW() - make_interval(days => %s)"
                " GROUP BY 1 ORDER BY views DESC, n DESC LIMIT 60",
                (niche_ids, HASHTAG_DAYS),
            )
            tags = [r[0] for r in cur.fetchall()]
        conn.rollback()
    return names, [t for t in (clean_keyword(x) for x in tags) if t]


def build_prompt(body: SuggestBody, niche_names: list[str], tags: list[str]) -> str:
    return (
        "A faceless creator is setting up an ANIMATED short-video channel. Suggest up to 8 keywords "
        "we should search on TikTok and YouTube Shorts to fill their feed with breakout videos "
        "they can learn from.\n"
        "Rules: 1-3 words each, lowercase, no '#', specific to their topic (e.g. 'dark psychology', "
        "'stoicism', 'ancient egypt'), not generic ('viral', 'fyp', 'motivation' alone is too broad), "
        "not their own handle or another page's brand name, best first. Split joined hashtags into words "
        "('cognitivepsychology' -> 'cognitive psychology').\n\n"
        f"Channel: @{body.handle or '-'} ({body.full_name or '-'}) on {body.platform}\n"
        f"Bio: {body.bio or '-'}\n"
        f"Niches they picked: {', '.join(niche_names) or '-'}\n"
        f"Hashtags top creators in those niches used lately (most viewed first): {', '.join(tags[:40]) or '-'}\n"
    )


def _ask_claude(prompt: str) -> list[str]:
    import anthropic
    client = anthropic.Anthropic(max_retries=1, timeout=20)
    resp = client.messages.parse(
        model=MODEL, max_tokens=400,
        messages=[{"role": "user", "content": prompt}],
        output_format=Suggestions,
    )
    log.info("keyword suggest %s in=%s out=%s", MODEL, resp.usage.input_tokens, resp.usage.output_tokens)
    return resp.parsed_output.keywords if resp.parsed_output else []


ASK = _ask_claude


@router.post("/suggest-keywords")
def suggest_keywords(body: SuggestBody, uid: str = Depends(verify_id_token)) -> dict:
    ids = clean_niche_ids(body.niche_ids)
    try:
        names, tags = _niche_context(ids)
    except Exception as exc:  # noqa: BLE001 — still try with what the user typed
        log.warning("niche context failed: %s", exc)
        names, tags = [], []

    if not (body.handle or body.bio or names):
        return {"keywords": [], "source": "none"}

    handle = clean_keyword(body.handle)
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            words = [w for w in dedupe(ASK(build_prompt(body, names, tags)), 20) if w != handle]
            if words:
                return {"keywords": words[:MAX_SUGGESTIONS], "source": "ai"}
        except Exception as exc:  # noqa: BLE001
            log.warning("keyword suggest AI failed: %s: %s", type(exc).__name__, exc)

    fallback = [t for t in dedupe(tags, 20) if t != handle][:MAX_SUGGESTIONS]
    return {"keywords": fallback, "source": "hashtags" if fallback else "none"}

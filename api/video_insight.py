"""Library side panel: how a saved video performed and what it says.

GET /account/{account_id}/videos/{video_id}/insight
  -> stats (views, likes, comments, shares, engagement, views/hour),
     breakout vs the creator's usual views (same rule as the feed),
     and a short AI breakdown of the transcript (Haiku). The breakdown is made
     once per video and stored in videos.insight_summary (migration 0037).
"""
from __future__ import annotations

from datetime import datetime, timezone

from psycopg.types.json import Json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import script
from auth import assert_account_owner, verify_id_token
from db import get_pool
from feed import breakout_for

router = APIRouter()

SUMMARY_MODEL = "claude-haiku-5-5"


class SummaryOut(BaseModel):
    about: str          # what the video is about, 1 plain sentence
    hook: str           # the actual opening line, as said (short)
    hook_type: str      # e.g. bold claim, question, shock stat
    why_it_works: str   # why it holds attention, 1 sentence
    beats: list[str]    # 3-5 beats in order, a few words each


_SQL = (
    "SELECT v.video_id, v.platform, v.views, v.likes, v.comments, v.shares, v.time_posted,"
    "       v.video_duration, v.transcript, v.caption, c.handle, v.creator_id, v.insight_summary,"
    "       (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY o.views)"
    "          FROM videos o WHERE o.creator_id = v.creator_id AND o.views > 0),"
    "       (SELECT count(*) FROM videos o WHERE o.creator_id = v.creator_id AND o.views > 0)"
    "  FROM videos v LEFT JOIN creators c ON c.creator_id = v.creator_id"
    " WHERE v.video_id = %s"
)


def _summary(video_id: str, transcript: str, caption: str) -> dict:
    out: SummaryOut = script._call(
        "You are a short-form video strategist breaking down a Reel for a creator "
        "who wants to remake its idea.\n\n"
        f"Transcript:\n{script._clean(transcript, 4000)}\n\n"
        f"{('Caption: ' + script._clean(caption, 500)) if caption else ''}\n\n"
        "Return:\n"
        "- about: what the video is about, one plain sentence, max 20 words.\n"
        "- hook: the opening line as it is said in the first seconds, max 20 words.\n"
        "- hook_type: 2-4 words naming the hook technique (e.g. bold claim, curiosity gap, shock stat).\n"
        "- why_it_works: why viewers keep watching, one sentence, max 22 words.\n"
        "- beats: 3-5 beats in the order they happen, max 8 words each.\n"
        "Plain words, no hype, no emojis.",
        SummaryOut,
        model=SUMMARY_MODEL,
    )
    beats = [b.strip() for b in out.beats if b.strip()][:5]
    res = {
        "about": out.about.strip(), "hook": out.hook.strip(), "hook_type": out.hook_type.strip(),
        "why": out.why_it_works.strip(), "beats": beats,
        # old shape, kept for clients that haven't updated
        "text": out.about.strip(), "points": beats,
    }
    with get_pool().connection() as conn:
        conn.execute(
            "UPDATE videos SET insight_summary = %s, insight_summary_at = NOW() WHERE video_id = %s",
            (Json(res), video_id))
    return res


@router.get("/account/{account_id}/videos/{video_id}/insight")
def video_insight(account_id: str, video_id: str, summary: bool = True,
                  uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_SQL, (video_id,))
            r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="video not found")
    (vid, platform, views, likes, comments, shares, posted, duration, transcript, caption,
     handle, _creator_id, stored, med, n) = r
    views, likes, comments, shares = int(views or 0), int(likes or 0), int(comments or 0), int(shares or 0)
    ratio, basis = breakout_for(views, med, int(n or 0), None, None)
    hours = None
    if posted is not None:
        hours = max((datetime.now(timezone.utc) - posted).total_seconds() / 3600, 1.0)
    transcript = (transcript or "").strip()
    out = {
        "video_id": vid,
        "platform": platform,
        "handle": handle,
        "stats": {
            "views": views, "likes": likes, "comments": comments, "shares": shares,
            "engagement": round((likes + comments + shares) / views, 4) if views else None,
            "views_per_hour": round(views / hours) if hours else None,
            "posted_at": posted.isoformat() if posted else None,
            "duration": float(duration) if duration is not None else None,
        },
        "breakout": (
            {"ratio": round(ratio, 1), "basis": basis, "usual_views": int(med), "based_on": int(n)}
            if ratio is not None else None
        ),
        "has_transcript": bool(transcript),
        "summary": None,
    }
    if stored and stored.get("about"):
        out["summary"] = stored          # made before: free and instant
    elif summary and transcript:
        script._rate_limit(uid)
        out["summary"] = _summary(vid, transcript, caption or "")
    return out


class BreakoutBody(BaseModel):
    video_ids: list[str]


_BATCH_SQL = (
    "SELECT v.video_id, v.views,"
    "       (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY o.views)"
    "          FROM videos o WHERE o.creator_id = v.creator_id AND o.views > 0),"
    "       (SELECT count(*) FROM videos o WHERE o.creator_id = v.creator_id AND o.views > 0)"
    "  FROM videos v WHERE v.video_id = ANY(%s)"
)


@router.post("/account/{account_id}/videos/breakout")
def videos_breakout(account_id: str, body: BreakoutBody,
                    uid: str = Depends(verify_id_token)) -> dict:
    """Library grid flags: {video_id: ratio} vs the creator's usual views.
    Videos without enough of the creator's posts are left out. No AI."""
    assert_account_owner(account_id, uid)
    ids = [i for i in dict.fromkeys(body.video_ids) if i][:200]
    if not ids:
        return {"breakout": {}}
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_BATCH_SQL, (ids,))
            rows = cur.fetchall()
    out = {}
    for vid, views, med, n in rows:
        ratio, _ = breakout_for(int(views or 0), med, int(n or 0), None, None)
        if ratio is not None:
            out[vid] = round(ratio, 1)
    return {"breakout": out}

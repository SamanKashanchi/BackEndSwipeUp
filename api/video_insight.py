"""Library side panel: how a saved video performed and what it says.

GET /account/{account_id}/videos/{video_id}/insight
  -> stats (views, likes, comments, shares, engagement, views/hour),
     breakout vs the creator's usual views (same rule as the feed),
     and a short AI summary of the transcript (Haiku, cached in memory).
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import script
from auth import assert_account_owner, verify_id_token
from db import get_pool
from feed import breakout_for

router = APIRouter()

SUMMARY_MODEL = "claude-haiku-5-5"
_CACHE_MAX = 2000
_cache: "OrderedDict[str, dict]" = OrderedDict()
_cache_lock = threading.Lock()


class SummaryOut(BaseModel):
    summary: str        # what the video says, 1-2 sentences
    points: list[str]   # up to 3 key points / beats, a few words each


_SQL = (
    "SELECT v.video_id, v.platform, v.views, v.likes, v.comments, v.shares, v.time_posted,"
    "       v.video_duration, v.transcript, v.caption, c.handle, v.creator_id,"
    "       (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY o.views)"
    "          FROM videos o WHERE o.creator_id = v.creator_id AND o.views > 0),"
    "       (SELECT count(*) FROM videos o WHERE o.creator_id = v.creator_id AND o.views > 0)"
    "  FROM videos v LEFT JOIN creators c ON c.creator_id = v.creator_id"
    " WHERE v.video_id = %s"
)


def _summary(video_id: str, transcript: str, caption: str) -> dict | None:
    with _cache_lock:
        if video_id in _cache:
            _cache.move_to_end(video_id)
            return _cache[video_id]
    out: SummaryOut = script._call(
        "Here is the transcript of a short video"
        f"{' and its caption' if caption else ''}.\n\n"
        f"Transcript:\n{script._clean(transcript, 4000)}\n\n"
        f"{('Caption: ' + script._clean(caption, 500)) if caption else ''}\n\n"
        "For a creator deciding whether to remake it:\n"
        "- summary: what the video says and how it hooks, in 1-2 plain sentences, max 40 words.\n"
        "- points: up to 3 key points or beats in order, max 8 words each.\n"
        "Do not quote long passages.",
        SummaryOut,
        model=SUMMARY_MODEL,
    )
    res = {"text": out.summary.strip(), "points": [p.strip() for p in out.points if p.strip()][:3]}
    with _cache_lock:
        _cache[video_id] = res
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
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
     handle, _creator_id, med, n) = r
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
    if summary and transcript:
        script._rate_limit(uid)
        out["summary"] = _summary(vid, transcript, caption or "")
    return out

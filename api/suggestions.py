"""Suggested creators for onboarding (SwipeUp Animation).

GET /suggested-creators?niche_ids=psychology,storytime[&limit=12]

Returns approved creators from the per-niche pool (suggested_creators,
migration 0045) for the niches the user picked. The pool is filled by the
`suggest` Cloud Run Job (suggest/worker.py): Instagram "similar accounts" of
each niche's creators, checked with Apify and judged by Claude Haiku.

When a requested niche has fewer than MIN_POOL approved creators and no run
started for it in the last RERUN_AFTER_H hours, this starts the job (one call
per TRIGGER_MIN_INTERVAL_S per instance) and returns filling=true. The app
can show what is there and try again later.

Nothing here adds a creator to the account: the app does that through
POST /account/{id}/creators with origin 'suggested' when the user taps one.

Env: SUGGEST_JOB_NAME (default suggest), SUGGEST_JOB_PROJECT, SUGGEST_JOB_REGION,
SUGGEST_TRIGGER_ENABLED ("0" to turn off).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable

import httpx
from fastapi import APIRouter, Depends, Query

from auth import verify_id_token
from db import get_pool
from preset_niches import clean_niche_ids

log = logging.getLogger("swipeup.suggestions")

router = APIRouter()

MIN_POOL = 10          # fewer approved than this -> ask the job to refill
RERUN_AFTER_H = 6      # but not if a run for that niche started this recently
MAX_LIMIT = 30
TRIGGER_MIN_INTERVAL_S = 60.0

_lock = threading.Lock()
_last_trigger = 0.0
_creds = None


def _enabled() -> bool:
    return os.environ.get("SUGGEST_TRIGGER_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def _access_token() -> str:
    global _creds
    import google.auth
    import google.auth.transport.requests
    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        _creds.refresh(google.auth.transport.requests.Request())
    return _creds.token


def _start_job() -> None:
    project = os.environ.get("SUGGEST_JOB_PROJECT", "reel-swipe-app")
    region = os.environ.get("SUGGEST_JOB_REGION", "us-central1")
    job = os.environ.get("SUGGEST_JOB_NAME", "suggest")
    url = f"https://run.googleapis.com/v2/projects/{project}/locations/{region}/jobs/{job}:run"
    r = httpx.post(url, headers={"Authorization": f"Bearer {_access_token()}"}, json={}, timeout=8)
    r.raise_for_status()


START_JOB: Callable = _start_job


def request_fill(reason: str) -> bool:
    """Start the suggest job unless off or started recently here. Never raises."""
    global _last_trigger
    if not _enabled():
        return False
    with _lock:
        now = time.monotonic()
        if _last_trigger and now - _last_trigger < TRIGGER_MIN_INTERVAL_S:
            return False
        _last_trigger = now
    try:
        START_JOB()
        log.info("suggest job started (%s)", reason)
        return True
    except Exception as exc:  # noqa: BLE001 — must never break the request
        log.warning("suggest job trigger failed (%s): %s: %s", reason, type(exc).__name__, exc)
        return False


def parse_niche_ids(raw: str | None) -> list[str]:
    return clean_niche_ids((raw or "").split(","))[:20]


def mix_platforms(rows: list[dict]) -> list[dict]:
    """Within one niche, take one creator per platform in turn (each platform's
    list keeps its order), so TikTok and YouTube show up next to Instagram."""
    queues: dict[str, list[dict]] = {}
    for r in rows:
        queues.setdefault(r["platform"], []).append(r)
    out: list[dict] = []
    while any(queues.values()):
        for q in queues.values():
            if q:
                out.append(q.pop(0))
    return out


def interleave(rows_by_niche: dict[str, list[dict]], order: list[str], limit: int) -> list[dict]:
    """Take one creator per niche in turn (in the order picked) so every niche
    shows up, skipping handles already taken."""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    queues = {n: list(rows_by_niche.get(n, [])) for n in order}
    while len(out) < limit and any(queues.values()):
        for n in order:
            q = queues[n]
            while q:
                row = q.pop(0)
                key = (row["platform"], row["handle"])
                if key in seen:
                    continue
                seen.add(key)
                out.append(row)
                break
            if len(out) >= limit:
                break
    return out


@router.get("/suggested-creators")
def suggested_creators(
    niche_ids: str = Query(default=""),
    limit: int = Query(default=12, ge=1, le=MAX_LIMIT),
    uid: str = Depends(verify_id_token),
) -> dict:
    ids = parse_niche_ids(niche_ids)
    if not ids:
        return {"creators": [], "filling": False}

    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT sc.niche_id, sc.platform, sc.handle, sc.full_name, sc.bio,"
                "       sc.followers, sc.profile_pic_url, to_jsonb(sc)->>'summary'"
                "  FROM suggested_creators sc"
                "  JOIN preset_niches pn ON pn.niche_id = sc.niche_id AND pn.active"
                " WHERE sc.niche_id = ANY(%s) AND sc.status = 'approved'"
                "   AND NOT EXISTS ("
                "        SELECT 1 FROM preset_niche_creators pnc"
                "          JOIN creators c ON c.creator_id = pnc.creator_id"
                "         WHERE c.platform = sc.platform AND lower(c.handle) = sc.handle)"
                " ORDER BY sc.niche_id, sc.followers DESC NULLS LAST",
                (ids,),
            )
            rows = cur.fetchall()
            cur.execute(
                "SELECT pn.niche_id,"
                "       (SELECT count(*) FROM suggested_creators sc"
                "         WHERE sc.niche_id = pn.niche_id AND sc.status = 'approved'),"
                "       EXISTS (SELECT 1 FROM suggest_runs sr WHERE sr.niche_id = pn.niche_id"
                "                 AND sr.started_at > NOW() - make_interval(hours => %s)),"
                "       EXISTS (SELECT 1 FROM suggest_runs sr WHERE sr.niche_id = pn.niche_id"
                "                 AND sr.finished_at IS NULL"
                "                 AND sr.started_at > NOW() - interval '1 hour')"
                "  FROM preset_niches pn WHERE pn.niche_id = ANY(%s) AND pn.active",
                (RERUN_AFTER_H, ids),
            )
            pool_state = cur.fetchall()
        conn.rollback()

    by_niche: dict[str, list[dict]] = {}
    for niche_id, platform, handle, full_name, bio, followers, pic, summary in rows:
        by_niche.setdefault(niche_id, []).append({
            "niche_id": niche_id, "platform": platform, "handle": handle,
            "full_name": full_name or "", "bio": bio or "", "summary": summary or "",
            "followers": followers, "profile_pic_url": pic,
        })

    by_niche = {n: mix_platforms(rows) for n, rows in by_niche.items()}
    low = [n for n, count, recent, _ in pool_state if count < MIN_POOL and not recent]
    started = bool(low) and request_fill("low pool: " + ",".join(low))
    running = any(count < MIN_POOL and run for _, count, _, run in pool_state)
    filling = started or running

    return {"creators": interleave(by_niche, ids, limit), "filling": filling}

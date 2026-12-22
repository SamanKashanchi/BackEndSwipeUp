"""Library + Studio projects for SwipeUp Animation (migration 0038).

Library tabs: Saved · Drafts · Exported.

Saved (table saved_videos): the Reels a channel saved in Swipe.
GET    /account/{id}/saved                 saved Reels, newest first, with how many
                                           projects (drafts) and exports came from each
POST   /account/{id}/saved                 save one Reel {video_id}; idempotent
POST   /account/{id}/saved/import          one-time import of old Firestore saves
DELETE /account/{id}/saved/{video_id}      remove from Saved (its drafts stay)

Projects (tables projects + scripts): one video being made in Studio. It
always starts from a saved Reel. The script is one part of it (one-to-one).
GET    /account/{id}/projects?tab=drafts|exported   newest activity first
GET    /account/{id}/projects/{pid}                 one project with its script
PUT    /account/{id}/projects/script                create the project with its
                                                    first script, or update it
DELETE /account/{id}/projects/{pid}                 delete a project (+ its script)
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from auth import assert_account_owner, verify_id_token
from db import get_pool
from script import MAX_LEN, MIN_LEN, Beat, EmotionId, HookPick, StructureId, _words, different_pct

log = logging.getLogger(__name__)
router = APIRouter()

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _iso(d):
    return d.isoformat() if d else None


def _require_account(cur, account_id: str) -> None:
    cur.execute("SELECT 1 FROM accounts WHERE account_id = %s", (account_id,))
    if cur.fetchone() is None:
        raise HTTPException(status_code=404, detail="account not found")


def _require_video(cur, video_id: str) -> None:
    cur.execute("SELECT 1 FROM videos WHERE video_id = %s", (video_id,))
    if cur.fetchone() is None:
        raise HTTPException(status_code=404, detail="Reel not found")


# ── Saved ────────────────────────────────────────────────────────────────────

_SAVED_SQL = (
    "SELECT sv.video_id, sv.saved_at, v.platform, c.handle, c.creator_name, v.public_url,"
    "       v.display_url, v.caption, v.video_duration, v.views, v.hashtags,"
    "       (SELECT count(*) FROM projects p WHERE p.account_id = sv.account_id"
    "          AND p.video_id = sv.video_id) AS projects,"
    "       (SELECT count(*) FROM projects p WHERE p.account_id = sv.account_id"
    "          AND p.video_id = sv.video_id AND p.status = 'exported') AS exported"
    "  FROM saved_videos sv"
    "  JOIN videos v ON v.video_id = sv.video_id"
    "  LEFT JOIN creators c ON c.creator_id = v.creator_id"
)


def _saved_row(r) -> dict:
    return {
        "video_id": r[0], "saved_at": _iso(r[1]), "platform": r[2], "handle": r[3],
        "creator_name": r[4], "url": r[5], "thumbnail": r[6], "caption": r[7] or "",
        "duration": float(r[8]) if r[8] is not None else None, "views": int(r[9] or 0),
        "hashtags": list(r[10] or []), "projects": int(r[11] or 0), "exported": int(r[12] or 0),
    }


class SaveBody(BaseModel):
    video_id: str = Field(..., min_length=1, max_length=200)


class ImportItem(BaseModel):
    video_id: str = Field(..., min_length=1, max_length=200)
    saved_at: datetime | None = None


class ImportBody(BaseModel):
    items: list[ImportItem] = Field(..., max_length=1000)


@router.get("/account/{account_id}/saved")
def list_saved(account_id: str, limit: int = 200, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    limit = max(1, min(limit, 500))
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"{_SAVED_SQL} WHERE sv.account_id = %s ORDER BY sv.saved_at DESC LIMIT %s",
                        (account_id, limit))
            return {"saved": [_saved_row(r) for r in cur.fetchall()]}


@router.post("/account/{account_id}/saved")
def save_video(account_id: str, body: SaveBody, uid: str = Depends(verify_id_token)) -> dict:
    """Save a Reel. Saving one that is already saved is fine: created=false."""
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            _require_account(cur, account_id)
            _require_video(cur, body.video_id)
            cur.execute(
                "INSERT INTO saved_videos (account_id, video_id, user_id) VALUES (%s, %s, %s)"
                " ON CONFLICT (account_id, video_id) DO NOTHING",
                (account_id, body.video_id, uid),
            )
            created = cur.rowcount == 1
            cur.execute(f"{_SAVED_SQL} WHERE sv.account_id = %s AND sv.video_id = %s",
                        (account_id, body.video_id))
            row = _saved_row(cur.fetchone())
        conn.commit()
    return {"created": created, "saved": row}


@router.post("/account/{account_id}/saved/import")
def import_saved(account_id: str, body: ImportBody, uid: str = Depends(verify_id_token)) -> dict:
    """Copy the channel's old Firestore saves in once. Unknown Reels are skipped."""
    assert_account_owner(account_id, uid)
    ids = [i.video_id for i in body.items]
    when = [i.saved_at for i in body.items]
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            _require_account(cur, account_id)
            if not ids:
                return {"imported": 0}
            cur.execute(
                "INSERT INTO saved_videos (account_id, video_id, user_id, saved_at)"
                " SELECT %s, x.video_id, %s, COALESCE(x.saved_at, NOW())"
                "   FROM unnest(%s::text[], %s::timestamptz[]) AS x(video_id, saved_at)"
                "   JOIN videos v ON v.video_id = x.video_id"
                " ON CONFLICT (account_id, video_id) DO NOTHING",
                (account_id, uid, ids, when),
            )
            n = cur.rowcount
        conn.commit()
    log.info("import_saved: account=%s sent=%d imported=%d", account_id, len(ids), n)
    return {"imported": n}


@router.delete("/account/{account_id}/saved/{video_id:path}", status_code=204)
def unsave_video(account_id: str, video_id: str, uid: str = Depends(verify_id_token)) -> Response:
    """Remove a Reel from Saved. Drafts made from it stay."""
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM saved_videos WHERE account_id = %s AND video_id = %s",
                        (account_id, video_id))
            gone = cur.rowcount
        conn.commit()
    if not gone:
        raise HTTPException(status_code=404, detail="not saved")
    return Response(status_code=204)


# ── Projects ─────────────────────────────────────────────────────────────────

_PROJECT_SQL = (
    "SELECT p.project_id, p.account_id, p.video_id, p.status, p.created_at, p.updated_at,"
    "       s.emotion, s.hook_type, s.hook_line, s.structure, s.length_sec, s.beats,"
    "       s.word_count, s.different_pct,"
    "       v.platform, c.handle, v.display_url, v.caption, v.public_url,"
    "       (SELECT COALESCE(r.edited_path, r.video_path) FROM renders r WHERE r.project_id = p.project_id"
    "          AND r.status = 'done' AND r.video_path IS NOT NULL ORDER BY r.created_at DESC LIMIT 1) AS animated"
    "  FROM projects p"
    "  LEFT JOIN scripts s ON s.project_id = p.project_id"
    "  JOIN videos v ON v.video_id = p.video_id"
    "  LEFT JOIN creators c ON c.creator_id = v.creator_id"
)


def _project_row(r) -> dict:
    script = None
    if r[6] is not None:
        script = {
            "emotion": r[6], "hook_type": r[7], "hook_line": r[8], "structure": r[9],
            "length_sec": r[10], "beats": r[11], "word_count": r[12], "different_pct": r[13],
        }
    return {
        "project_id": str(r[0]), "account_id": r[1], "video_id": r[2], "status": r[3],
        "created_at": _iso(r[4]), "updated_at": _iso(r[5]), "script": script,
        "video": {"platform": r[14], "handle": r[15], "thumbnail": r[16], "caption": r[17] or "", "url": r[18]},
        # the finished animated video (Studio edit if saved, else the Animate original)
        "animated_url": _animated_url(r[19]),
    }


def _animated_url(path):
    if not path:
        return None
    from animate import _video_url  # same Firebase Storage URL format
    return _video_url(path)


class ScriptBody(BaseModel):
    project_id: str | None = Field(default=None, max_length=36)  # empty = start a new project
    video_id: str = Field(..., min_length=1, max_length=200)
    emotion: EmotionId
    hook: HookPick | None = None
    structure: StructureId
    length_sec: int = Field(..., ge=MIN_LEN, le=MAX_LEN)
    beats: list[Beat] = Field(..., min_length=1, max_length=10)


def _check_pid(project_id: str) -> None:
    if not _UUID.fullmatch(project_id or ""):
        raise HTTPException(status_code=404, detail="project not found")


@router.get("/account/{account_id}/projects")
def list_projects(account_id: str, tab: Literal["drafts", "exported", "all"] = "drafts",
                  limit: int = 100, uid: str = Depends(verify_id_token)) -> dict:
    """Drafts = not exported yet. Exported = status 'exported'."""
    assert_account_owner(account_id, uid)
    limit = max(1, min(limit, 300))
    where = {"drafts": " AND p.status <> 'exported'", "exported": " AND p.status = 'exported'", "all": ""}[tab]
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"{_PROJECT_SQL} WHERE p.account_id = %s{where} ORDER BY p.updated_at DESC LIMIT %s",
                        (account_id, limit))
            return {"projects": [_project_row(r) for r in cur.fetchall()]}


@router.get("/account/{account_id}/projects/{project_id}")
def get_project(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    _check_pid(project_id)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"{_PROJECT_SQL} WHERE p.project_id = %s AND p.account_id = %s", (project_id, account_id))
            r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="project not found")
    return _project_row(r)


@router.put("/account/{account_id}/projects/script")
def put_project_script(account_id: str, body: ScriptBody, uid: str = Depends(verify_id_token)) -> dict:
    """Store the script of a project. Without project_id a new project is made
    (the first time a script is written); with it, that project's script is replaced."""
    assert_account_owner(account_id, uid)
    beats = [{"label": b.label, "text": b.text.strip()} for b in body.beats]
    full = " ".join(b["text"] for b in beats)
    hook = body.hook
    hook_line = (beats[0]["text"] if beats else None) or (hook.line if hook else None)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            _require_account(cur, account_id)
            cur.execute("SELECT transcript, caption FROM videos WHERE video_id = %s", (body.video_id,))
            v = cur.fetchone()
            if v is None:
                raise HTTPException(status_code=404, detail="Reel not found")
            if body.project_id:
                _check_pid(body.project_id)
                cur.execute(
                    "UPDATE projects SET updated_at = NOW() WHERE project_id = %s AND account_id = %s"
                    " AND video_id = %s RETURNING project_id",
                    (body.project_id, account_id, body.video_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="project not found")
            else:
                cur.execute(
                    "INSERT INTO projects (account_id, user_id, video_id) VALUES (%s, %s, %s) RETURNING project_id",
                    (account_id, uid, body.video_id),
                )
                row = cur.fetchone()
            project_id = row[0]
            cur.execute(
                "INSERT INTO scripts (project_id, emotion, hook_type, hook_line, structure, length_sec,"
                "  beats, word_count, different_pct)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)"
                " ON CONFLICT (project_id) DO UPDATE SET emotion = EXCLUDED.emotion,"
                "  hook_type = EXCLUDED.hook_type, hook_line = EXCLUDED.hook_line,"
                "  structure = EXCLUDED.structure, length_sec = EXCLUDED.length_sec,"
                "  beats = EXCLUDED.beats, word_count = EXCLUDED.word_count,"
                "  different_pct = EXCLUDED.different_pct, updated_at = NOW()",
                (project_id, body.emotion, hook.type if hook else None, hook_line, body.structure,
                 body.length_sec, json.dumps(beats), len(_words(full)), different_pct(full, v[0] or v[1] or "")),
            )
            cur.execute(f"{_PROJECT_SQL} WHERE p.project_id = %s", (project_id,))
            out = _project_row(cur.fetchone())
        conn.commit()
    log.info("put_project_script: account=%s project=%s new=%s", account_id, out["project_id"], not body.project_id)
    return out


@router.delete("/account/{account_id}/projects/{project_id}", status_code=204)
def delete_project(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> Response:
    assert_account_owner(account_id, uid)
    _check_pid(project_id)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM projects WHERE project_id = %s AND account_id = %s", (project_id, account_id))
            gone = cur.rowcount
        conn.commit()
    if not gone:
        raise HTTPException(status_code=404, detail="project not found")
    return Response(status_code=204)

"""Studio editor for animated videos (SwipeUp Animation). Migration 0042.

Studio opens the latest finished Animate render of a project. The user cuts
and trims it on a timeline; Save sends the kept segments (seconds of the
original video). We re-cut the original with ffmpeg and store the result next
to it. The Animate original is never changed, so Revert is always possible.

GET    /account/{id}/projects/{pid}/studio    original + edited video, segments
PUT    /account/{id}/projects/{pid}/studio    {segments: [[start, end], ...]}  save
DELETE /account/{id}/projects/{pid}/studio    drop the edit, back to the original
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import animate
from auth import assert_account_owner, verify_id_token
from db import get_pool

log = logging.getLogger("swipeup.studio")
router = APIRouter()

MAX_SEGMENTS = 100
MIN_SEGMENT = 0.1      # seconds
MIN_TOTAL = 1.0        # seconds


def _download(path: str, dest: str) -> None:
    animate._gcs_bucket().blob(path).download_to_filename(dest)


def _upload(src: str, path: str) -> None:
    animate._gcs_bucket().blob(path).upload_from_filename(src, content_type="video/mp4")


def _delete(path: str) -> None:
    animate._gcs_delete(path)


def _probe_duration(src: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
                         capture_output=True, text=True, timeout=60, check=True).stdout.strip()
    return float(out)


def _has_audio(src: str) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", src],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    return bool(out)


def cut(src: str, dst: str, segments: list[list[float]]) -> None:
    """Keep `segments` of src (in order) and join them into dst."""
    audio = _has_audio(src)
    parts, joins = [], []
    for i, (s, e) in enumerate(segments):
        parts.append(f"[0:v]trim={s:.3f}:{e:.3f},setpts=PTS-STARTPTS[v{i}]")
        if audio:
            parts.append(f"[0:a]atrim={s:.3f}:{e:.3f},asetpts=PTS-STARTPTS[a{i}]")
        joins.append(f"[v{i}][a{i}]" if audio else f"[v{i}]")
    graph = ";".join(parts) + ";" + "".join(joins) + f"concat=n={len(segments)}:v=1:a={1 if audio else 0}[v]" + ("[a]" if audio else "")
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", src, "-filter_complex", graph, "-map", "[v]"]
    if audio:
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", dst]
    subprocess.run(cmd, check=True, timeout=600, capture_output=True)


DOWNLOAD: Callable = _download
UPLOAD: Callable = _upload
DELETE: Callable = _delete
CUT: Callable = cut
PROBE: Callable = _probe_duration


def clean_segments(raw, duration: float | None) -> list[list[float]]:
    if not isinstance(raw, list) or not raw or len(raw) > MAX_SEGMENTS:
        raise HTTPException(status_code=400, detail=f"send 1 to {MAX_SEGMENTS} segments")
    out: list[list[float]] = []
    for seg in raw:
        try:
            s, e = float(seg[0]), float(seg[1])
        except (TypeError, ValueError, IndexError):
            raise HTTPException(status_code=400, detail="each segment is [start, end] in seconds")
        if duration is not None:
            s, e = max(0.0, s), min(duration, e)
        if s < 0 or e - s < MIN_SEGMENT:
            raise HTTPException(status_code=400, detail="segments must be at least 0.1 s long")
        if out and s < out[-1][1] - 0.001:
            raise HTTPException(status_code=400, detail="segments must be in order and not overlap")
        out.append([round(s, 3), round(e, 3)])
    if sum(e - s for s, e in out) < MIN_TOTAL:
        raise HTTPException(status_code=400, detail="keep at least 1 second of video")
    return out


def _done_render(cur, project_id: str):
    cur.execute("SELECT render_id, user_id, video_path, edit_segments, edited_path, edited_at, finished_at FROM renders"
                " WHERE project_id = %s AND status = 'done' AND video_path IS NOT NULL ORDER BY created_at DESC LIMIT 1",
                (project_id,))
    return cur.fetchone()


def _out(r) -> dict:
    if r is None:
        return {"render_id": None, "original_url": None, "edited_url": None, "video_url": None, "segments": None}
    edited = animate._video_url(r[4])
    return {
        "render_id": str(r[0]),
        "original_url": animate._video_url(r[2]),
        "edited_url": edited,
        "video_url": edited or animate._video_url(r[2]),   # what Download / Library should use
        "segments": r[3],
        "edited_at": r[5].isoformat() if r[5] else None,
    }


@router.get("/account/{account_id}/projects/{project_id}/studio")
def get_studio(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn, conn.cursor() as cur:
        animate._check_project(cur, account_id, project_id)
        return _out(_done_render(cur, project_id))


class EditBody(BaseModel):
    segments: list


@router.put("/account/{account_id}/projects/{project_id}/studio")
def save_studio(account_id: str, project_id: str, body: EditBody, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn, conn.cursor() as cur:
        animate._check_project(cur, account_id, project_id)
        r = _done_render(cur, project_id)
    if r is None:
        raise HTTPException(status_code=409, detail="no finished video to edit yet")
    rid, owner, original = str(r[0]), r[1], r[2]
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = os.path.join(tmp, "in.mp4"), os.path.join(tmp, "out.mp4")
        DOWNLOAD(original, src)
        duration = PROBE(src)
        segments = clean_segments(body.segments, duration)
        whole = len(segments) == 1 and segments[0][0] <= 0.05 and segments[0][1] >= duration - 0.05
        if whole:   # nothing cut: same as the original
            return revert_studio(account_id, project_id, uid)
        try:
            CUT(src, dst, segments)
        except subprocess.CalledProcessError as exc:
            log.error("studio cut failed for %s: %s", rid, (exc.stderr or b"")[-500:])
            raise HTTPException(status_code=500, detail="could not cut the video")
        path = f"remixes/{owner}/animate/{rid}-edit.mp4"
        UPLOAD(dst, path)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET edit_segments = %s, edited_path = %s, edited_at = NOW() WHERE render_id = %s",
                        (json.dumps(segments), path, rid))
            r = _done_render(cur, project_id)
        conn.commit()
    return _out(r)


@router.delete("/account/{account_id}/projects/{project_id}/studio")
def revert_studio(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            animate._check_project(cur, account_id, project_id)
            r = _done_render(cur, project_id)
            if r is not None and r[4]:
                cur.execute("UPDATE renders SET edit_segments = NULL, edited_path = NULL, edited_at = NULL WHERE render_id = %s", (r[0],))
                DELETE(r[4])
                r = _done_render(cur, project_id)
        conn.commit()
    return _out(r)

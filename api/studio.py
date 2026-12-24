"""Studio editor for animated videos (SwipeUp Animation). Migration 0042.

Studio opens the latest finished Animate render of a project. The user cuts
and trims it on a timeline; Save sends the kept segments (seconds of the
original video). We re-cut the original with ffmpeg and store the result next
to it. The Animate original is never changed, so Revert is always possible.

GET    /account/{id}/projects/{pid}/studio    original + edited video, segments
PUT    /account/{id}/projects/{pid}/studio    {segments: [[start, end], ...]}  save
DELETE /account/{id}/projects/{pid}/studio    drop the edit, back to the original

Chat edits (migration 0043): the user describes a change to the visuals or
sound effects; we queue a render that starts from the current video's saved
work files (animate/ job, parent_id set). When it is done it becomes the video
Studio shows, with the same timeline cuts on top. Up to MAX_CHAT_EDITS per
project; Undo marks the newest edit 'undone' so the one before shows again.

POST   /account/{id}/projects/{pid}/studio/edits       {text, at_sec}  queue a chat edit
POST   /account/{id}/projects/{pid}/studio/edits/undo  undo the newest finished edit
POST   /account/{id}/projects/{pid}/studio/warm        Studio opened: start the job early

Script & voice (migration 0044): Apply sends all 5 lines + the narrator; we
re-record the changed lines (all of them if the narrator changed), keep the old
takes, and queue a 'redo' render that re-times the shots to the new voice and
redraws the changed lines' shots. Own limit (MAX_REDOS), not the chat changes.
Every render keeps the script + voiceover it was made from (renders.inputs), so
Undo puts them back.

POST   /account/{id}/projects/{pid}/studio/redo        {beats: [text, ...], voice_id, speed}
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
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
MAX_CHAT_EDITS = int(os.getenv("STUDIO_MAX_CHAT_EDITS", "10"))
MAX_EDIT_TEXT = 600
MAX_REDOS = int(os.getenv("STUDIO_MAX_REDOS", "10"))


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


def _edits(cur, project_id: str) -> list[dict]:
    cur.execute("SELECT render_id, instruction, at_sec, status, step, error, reply, created_at, finished_at, kind FROM renders"
                " WHERE project_id = %s AND parent_id IS NOT NULL ORDER BY created_at", (project_id,))
    return [{"id": str(r[0]), "text": r[1], "at_sec": r[2], "status": r[3], "step": r[4], "error": r[5], "reply": r[6],
             "created_at": r[7].isoformat(), "finished_at": r[8].isoformat() if r[8] else None, "kind": r[9] or "chat"}
            for r in cur.fetchall()]


def _out(r, edits: list[dict] | None = None, script: dict | None = None) -> dict:
    edits = edits or []
    used = lambda kind: sum(e["status"] != "failed" and e["kind"] == kind for e in edits)
    chat = {"edits": edits, "edits_left": max(0, MAX_CHAT_EDITS - used("chat")), "edits_max": MAX_CHAT_EDITS,
            "redos_left": max(0, MAX_REDOS - used("redo")), "redos_max": MAX_REDOS}
    if script is not None:
        chat["script"] = script
    if r is None:
        return {"render_id": None, "original_url": None, "edited_url": None, "video_url": None, "segments": None, **chat}
    edited = animate._video_url(r[4])
    return {**chat,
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
        return _out(_done_render(cur, project_id), _edits(cur, project_id), _script(cur, project_id))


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
            edits = _edits(cur, project_id)
        conn.commit()
    return _out(r, edits)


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
            edits = _edits(cur, project_id)
        conn.commit()
    return _out(r, edits)


def to_source_time(t: float, segments) -> float:
    """Playhead on the cut timeline -> seconds of the uncut video."""
    if not segments:
        return max(0.0, t)
    acc = 0.0
    for s, e in segments:
        if t <= acc + (e - s):
            return s + max(0.0, t - acc)
        acc += e - s
    return segments[-1][1]


class ChatBody(BaseModel):
    text: str
    at_sec: float | None = None


@router.post("/account/{account_id}/projects/{project_id}/studio/edits")
def chat_edit(account_id: str, project_id: str, body: ChatBody, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="say what to change")
    if len(text) > MAX_EDIT_TEXT:
        raise HTTPException(status_code=400, detail=f"keep it under {MAX_EDIT_TEXT} characters")
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            animate._check_project(cur, account_id, project_id)
            if not animate.has_access(cur, uid):   # edits and redos run the skill's code too
                raise HTTPException(status_code=403, detail=animate.NO_ACCESS)
            r = _done_render(cur, project_id)
            if r is None:
                raise HTTPException(status_code=409, detail="no finished video to edit yet")
            edits = _edits(cur, project_id)
            if any(e["status"] in ("queued", "running") for e in edits):
                raise HTTPException(status_code=409, detail="wait for the change you asked for to finish")
            if sum(e["status"] != "failed" and e["kind"] == "chat" for e in edits) >= MAX_CHAT_EDITS:
                raise HTTPException(status_code=429, detail=f"this video already used its {MAX_CHAT_EDITS} changes")
            cur.execute("SELECT style_path FROM renders WHERE render_id = %s", (r[0],))
            style_path = cur.fetchone()[0]
            at = to_source_time(float(body.at_sec), r[3]) if body.at_sec is not None else None
            cur.execute(
                "INSERT INTO renders (project_id, account_id, user_id, style_path, step, parent_id, instruction, at_sec)"
                " VALUES (%s, %s, %s, %s, 'Waiting to start', %s, %s, %s)",
                (project_id, account_id, uid, style_path, r[0], text, at),
            )
            edits = _edits(cur, project_id)
        conn.commit()
    try:
        animate.START_JOB()
    except Exception as exc:  # the row stays queued; the next job run picks it up
        log.error("animate job trigger failed for edit of %s: %s: %s", project_id, type(exc).__name__, exc)
    return _out(r, edits)


# ── script & voice ───────────────────────────────────────────────────────────

def _script(cur, project_id: str) -> dict | None:
    cur.execute("SELECT s.beats, s.emotion, s.structure, s.hook_type, p.video_id, s.length_sec FROM scripts s JOIN projects p"
                " ON p.project_id = s.project_id WHERE s.project_id = %s", (project_id,))
    r = cur.fetchone()
    if r is None:
        return None
    cur.execute("SELECT voice_id, speed FROM voiceover_lines WHERE project_id = %s ORDER BY beat_index LIMIT 1", (project_id,))
    v = cur.fetchone()
    return {"beats": [{"label": b.get("label", ""), "text": b.get("text", "")} for b in (r[0] or [])],
            "emotion": r[1], "structure": r[2], "hook_type": r[3], "video_id": r[4], "length_sec": r[5] or 45,
            "voice_id": v[0] if v else None, "speed": float(v[1]) if v else 1.0}


def _snapshot(cur, project_id: str) -> dict:
    cur.execute("SELECT beats, hook_line FROM scripts WHERE project_id = %s", (project_id,))
    beats, hook = cur.fetchone()
    cur.execute("SELECT beat_index, text, voice_id, speed, model, storage_path, duration_sec, alignment FROM voiceover_lines"
                " WHERE project_id = %s ORDER BY beat_index", (project_id,))
    lines = [{"beat_index": r[0], "text": r[1], "voice_id": r[2], "speed": float(r[3]), "model": r[4], "storage_path": r[5],
              "duration_sec": r[6], "alignment": r[7] if not isinstance(r[7], str) else json.loads(r[7])} for r in cur.fetchall()]
    return {"beats": beats, "hook_line": hook, "lines": lines}


def _restore(cur, project_id: str, snap: dict) -> None:
    cur.execute("UPDATE scripts SET beats = %s, hook_line = %s, updated_at = NOW() WHERE project_id = %s",
                (json.dumps(snap["beats"]), snap.get("hook_line"), project_id))
    cur.execute("DELETE FROM voiceover_lines WHERE project_id = %s", (project_id,))
    for ln in snap["lines"]:
        cur.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path, duration_sec, alignment)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                    (project_id, ln["beat_index"], ln["text"], ln["voice_id"], ln["speed"], ln["model"], ln["storage_path"],
                     ln["duration_sec"], json.dumps(ln["alignment"]) if ln["alignment"] is not None else None))


class RedoBody(BaseModel):
    beats: list[str]
    voice_id: str
    speed: float = 1.0


RECORD: Callable | None = None   # tests swap in a fake; default voice.record_lines


@router.post("/account/{account_id}/projects/{project_id}/studio/redo")
def redo_script_voice(account_id: str, project_id: str, body: RedoBody, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    import voice
    speed = voice._speed(body.speed)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            animate._check_project(cur, account_id, project_id)
            if not animate.has_access(cur, uid):   # edits and redos run the skill's code too
                raise HTTPException(status_code=403, detail=animate.NO_ACCESS)
            r = _done_render(cur, project_id)
            if r is None:
                raise HTTPException(status_code=409, detail="no finished video to change yet")
            edits = _edits(cur, project_id)
            if any(e["status"] in ("queued", "running") for e in edits):
                raise HTTPException(status_code=409, detail="wait for the change you asked for to finish")
            if sum(e["status"] != "failed" and e["kind"] == "redo" for e in edits) >= MAX_REDOS:
                raise HTTPException(status_code=429, detail=f"this video already used its {MAX_REDOS} script and voice changes")
            _, beats, _ = voice._load_project(cur, account_id, project_id)
            texts = [(t or "").strip() for t in body.beats]
            if len(texts) != len(beats) or not all(texts):
                raise HTTPException(status_code=400, detail="every line needs words")
            if any(len(t) > voice.MAX_LINE_CHARS for t in texts):
                raise HTTPException(status_code=400, detail="a line is too long")
            have = voice._lines(cur, project_id)
            first = have.get(0) or {}
            voice_changed = body.voice_id != first.get("voice_id") or abs(speed - float(first.get("speed") or 1.0)) > 0.001
            changed = [i for i, t in enumerate(texts) if t != beats[i]["text"]]
            todo = list(range(len(texts))) if voice_changed else changed
            if not todo:
                raise HTTPException(status_code=400, detail="nothing changed")
            preset = voice._preset(cur, body.voice_id)
            voice._check_caps(cur, uid, sum(len(texts[i]) for i in todo))
            cur.execute("SELECT style_path, inputs FROM renders WHERE render_id = %s", (r[0],))
            style_path, parent_inputs = cur.fetchone()
            before = _snapshot(cur, project_id)
            if parent_inputs is None:       # so Undo can come back to this video's script + voice
                cur.execute("UPDATE renders SET inputs = %s WHERE render_id = %s", (json.dumps(before), r[0]))
            new_beats = [{**b, "text": texts[i]} for i, b in enumerate(before["beats"])]
            cur.execute("UPDATE scripts SET beats = %s, hook_line = %s, updated_at = NOW() WHERE project_id = %s",
                        (json.dumps(new_beats), texts[0], project_id))
        conn.commit()
    new = [{"label": b["label"], "text": texts[i]} for i, b in enumerate(beats)]
    made = (RECORD or voice.record_lines)(account_id, project_id, uid, preset, body.voice_id, speed, new, todo, delete_old=False)
    if made < len(todo):
        with get_pool().connection() as conn, conn.cursor() as cur:
            _restore(cur, project_id, before)
            conn.commit()
        raise HTTPException(status_code=502, detail="the voiceover could not be recorded, nothing changed. Try again.")
    parts = []
    if changed:
        parts.append("line" + ("s " if len(changed) > 1 else " ") + ", ".join(str(i + 1) for i in changed))
    if voice_changed:
        parts.append("the narrator")
    summary = "Changed " + " and ".join(parts)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO renders (project_id, account_id, user_id, style_path, step, parent_id, instruction, kind, changes, inputs)"
                " VALUES (%s, %s, %s, %s, 'Waiting to start', %s, %s, 'redo', %s, %s)",
                (project_id, account_id, uid, style_path, r[0], summary,
                 json.dumps({"lines": changed, "voice": voice_changed, "old": {str(i): beats[i]["text"] for i in changed}}),
                 json.dumps(_snapshot(cur, project_id))),
            )
            edits = _edits(cur, project_id)
            script = _script(cur, project_id)
        conn.commit()
    try:
        animate.START_JOB()
    except Exception as exc:
        log.error("animate job trigger failed for redo of %s: %s: %s", project_id, type(exc).__name__, exc)
    return _out(r, edits, script)


_last_warm: dict = {"t": 0.0}


@router.post("/account/{account_id}/projects/{project_id}/studio/warm")
def warm_studio(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    """Studio opened: start an animate execution now, so it is up (it waits ~10 min)
    by the time the creator asks for a change. At most one start per 5 min."""
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            if not animate.has_access(cur, uid):
                return {"started": False}
    now = time.time()
    if now - _last_warm["t"] < 300:
        return {"started": False}
    _last_warm["t"] = now
    try:
        animate.START_JOB()
    except Exception as exc:
        log.error("warm start failed: %s: %s", type(exc).__name__, exc)
        return {"started": False}
    return {"started": True}


@router.post("/account/{account_id}/projects/{project_id}/studio/edits/undo")
def undo_chat_edit(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            animate._check_project(cur, account_id, project_id)
            r = _done_render(cur, project_id)
            parent = None
            if r is not None:
                cur.execute("SELECT parent_id FROM renders WHERE render_id = %s", (r[0],))
                parent = cur.fetchone()[0]
            if parent is None:
                raise HTTPException(status_code=409, detail="nothing to undo")
            cur.execute("UPDATE renders SET status = 'undone' WHERE render_id = %s", (r[0],))
            cur.execute("SELECT kind FROM renders WHERE render_id = %s", (r[0],))
            was_redo = cur.fetchone()[0] == "redo"
            undone_segments = r[3]
            prev = _done_render(cur, project_id)
            if prev is not None:   # the script + voiceover of the video that shows again
                cur.execute("SELECT inputs FROM renders WHERE render_id = %s", (prev[0],))
                snap = cur.fetchone()[0]
                if snap:
                    _restore(cur, project_id, snap)
        conn.commit()
    if was_redo:            # its timing differs; the earlier video keeps its own cuts
        return get_studio(account_id, project_id, uid)
    # keep the timeline cuts the user has now on the video that shows again
    if prev is not None and (prev[3] or None) != (undone_segments or None):
        if undone_segments:
            return save_studio(account_id, project_id, EditBody(segments=undone_segments), uid)
        return revert_studio(account_id, project_id, uid)
    return get_studio(account_id, project_id, uid)

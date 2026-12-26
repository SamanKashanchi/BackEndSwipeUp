"""Sandbox side of the animate job: what a locked-in execution may ask swipeup-api for.

Since migration 0047 the animate job (animate/worker.py) runs a creator's
uploaded skill code with NO database URL, NO Claude key and a Google service
account without any rights, on a network that reaches only Google's own
addresses (see animate/cloud-setup.sh). swipeup-api starts one execution per
user (animate.start_runner) with a random ticket in SANDBOX_TOKEN; only its
sha256 is in sandbox_sessions. Every call below needs that ticket as a Bearer
token (the Claude proxy also takes it as x-api-key, which is what the Anthropic
SDK sends). A ticket can only touch its own user's renders:

POST /sandbox/claim       {edits_only}        next queued render of this user + everything to make it
POST /sandbox/step        {step}              progress note for the app
POST /sandbox/live        {name, data_b64}    live storyboard file (progress.json, NNN.jpg)
POST /sandbox/upload-url  {name}              signed PUT URL: final.mp4, edited.mp4, work.zip, site.zip, audio.m4a
POST /sandbox/finish      {ok, reply, error, cuts, draw}   draw = kit style: frames are drawn on the
                                              creator's device (status 'drawing', migration 0048)
POST /sandbox/bye                             execution is exiting
POST /sandbox/v1/messages                     Claude (streaming only; model, max_tokens,
                                              custom tools only, and a cost cap per render
                                              are enforced here; each call holds its worst
                                              case against the cap while it runs)

Env: ANTHROPIC_API_KEY, ANIMATE_MODEL (claude-opus-5-5), ANIMATE_EDIT_MODEL
(claude-sonnet-5-6), ANIMATE_MAX_USD (8 per video), ANIMATE_EDIT_MAX_USD (1.5
per change), VOICE_BUCKET.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import logging
import os
import re
from typing import Callable

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from db import get_pool

log = logging.getLogger("swipeup.sandbox")
router = APIRouter(prefix="/sandbox")

BUCKET = os.getenv("VOICE_BUCKET", "reel-swipe-app.firebasestorage.app")
MODEL = os.getenv("ANIMATE_MODEL", "claude-opus-5-5")
EDIT_MODEL = os.getenv("ANIMATE_EDIT_MODEL", "claude-sonnet-5-6")
MAX_USD = float(os.getenv("ANIMATE_MAX_USD", "8"))
EDIT_MAX_USD = float(os.getenv("ANIMATE_EDIT_MAX_USD", "1.5"))
MAX_TOKENS = 32000
# $ per million tokens (input, output); cache writes 1.25x input, cache reads 0.05x input.
PRICES = {"claude-opus-5-6": (4, 20), "claude-opus-5-5": (4, 20), "claude-sonnet-5-6": (2, 10), "claude-sonnet-5-5": (2, 10)}
WORK_MINUTES = 80          # a claimed render's ticket stays valid this long
IDLE_SECONDS = 60          # between renders the execution keeps its ticket alive by polling
MAX_SESSION_HOURS = 2      # nothing lives longer than the job's task timeout
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
LIVE_NAME = re.compile(r"^(progress\.json|\d{3}\.jpg)$")
UPLOADS = {"final.mp4": ("video/mp4", "remixes/{uid}/animate/{rid}.mp4", 300_000_000),
           "edited.mp4": ("video/mp4", "remixes/{uid}/animate/{rid}-edit.mp4", 300_000_000),
           "work.zip": ("application/zip", "renders/{rid}/work.zip", 50_000_000),
           # kit styles: the skill folder with the video's plan (served to the creator's browser by
           # animate.draw_site) and the finished sound; the browser draws the frames (migration 0048)
           "site.zip": ("application/zip", "renders/{rid}/site.zip", 200_000_000),
           "audio.m4a": ("audio/mp4", "renders/{rid}/audio.m4a", 50_000_000),
           # the style zip with pieces this video added to its library (animate.promote_style)
           "style.zip": ("application/zip", "renders/{rid}/style.zip", 200_000_000)}
DRAW_KEYS = {"page": str, "fps": (int, float), "width": int, "height": int, "duration": (int, float),
             "ready": str, "draw": str, "canvas": str}
ALLOWED_BODY = {"model", "max_tokens", "system", "messages", "tools", "tool_choice", "stream", "temperature",
                "top_p", "top_k", "stop_sequences", "metadata", "thinking"}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── storage (swapped out in tests) ───────────────────────────────────────────

_bucket = None
_creds = None


def _gcs():
    global _bucket
    if _bucket is None:
        from google.cloud import storage
        _bucket = storage.Client().bucket(BUCKET)
    return _bucket


def _sign(path: str, method: str = "GET", content_type: str | None = None, max_bytes: int | None = None) -> str:
    """V4 signed URL. On Cloud Run there is no key file, so Google signs it for us
    (the API's service account needs iam.serviceAccounts.signBlob on itself)."""
    global _creds
    import google.auth
    import google.auth.transport.requests
    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid or not _creds.token:
        _creds.refresh(google.auth.transport.requests.Request())
    headers = {"x-goog-content-length-range": f"0,{max_bytes}"} if max_bytes else None
    return _gcs().blob(path).generate_signed_url(
        version="v4", expiration=dt.timedelta(hours=2), method=method, content_type=content_type, headers=headers,
        service_account_email=getattr(_creds, "service_account_email", None), access_token=_creds.token)


def _put(path: str, data: bytes, content_type: str) -> None:
    blob = _gcs().blob(path)
    blob.cache_control = "no-store"
    blob.upload_from_string(data, content_type=content_type)


def _exists(path: str) -> bool:
    return _gcs().blob(path).exists()


SIGN: Callable = _sign
PUT: Callable = _put
EXISTS: Callable = _exists


# ── tickets ──────────────────────────────────────────────────────────────────

def _token(authorization: str | None, x_api_key: str | None = None) -> str:
    if x_api_key:
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    raise HTTPException(status_code=401, detail="missing ticket")


def _session(cur, token: str, need_render: bool = True) -> dict:
    """The live session for this ticket (+ its running render), or 401/409."""
    cur.execute(
        "SELECT s.user_id, s.render_id, r.status, r.project_id, r.parent_id, r.kind, r.model, r.cost_usd"
        " FROM sandbox_sessions s LEFT JOIN renders r ON r.render_id = s.render_id"
        " WHERE s.token_hash = %s AND s.expires_at > NOW() AND s.created_at > NOW() - make_interval(hours => %s)",
        (token_hash(token), MAX_SESSION_HOURS))
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="ticket expired")
    s = {"user_id": row[0], "render_id": row[1], "status": row[2], "project_id": row[3], "parent_id": row[4],
         "kind": row[5], "model": row[6], "cost": float(row[7] or 0), "hash": token_hash(token)}
    if need_render and (s["render_id"] is None or s["status"] != "running"):
        raise HTTPException(status_code=409, detail="no render in progress for this ticket")
    return s


def _cap(s: dict) -> float:
    return EDIT_MAX_USD if s["parent_id"] else MAX_USD


# ── claim: everything the worker needs, without database access ──────────────

def _words_from_alignment(align: dict, offset: float) -> list[list]:
    chars = align.get("characters") or []
    st = align.get("character_start_times_seconds") or []
    en = align.get("character_end_times_seconds") or []
    out, cur, s0, e0 = [], "", None, None
    for c, s, e in zip(chars, st, en):
        if c.isspace():
            if cur.strip():
                out.append([round(s0 + offset, 3), round(e0 + offset, 3), cur])
            cur, s0 = "", None
            continue
        if s0 is None:
            s0 = s
        cur += c
        e0 = e
    if cur.strip():
        out.append([round(s0 + offset, 3), round(e0 + offset, 3), cur])
    return out


def _spec(cur, row) -> dict:
    rid, project_id, account_id, uid, style_path, parent_id, instruction, at_sec, kind, changes, model = row
    cur.execute("SELECT beats FROM scripts WHERE project_id = %s", (project_id,))
    beats = (cur.fetchone() or [None])[0] or []
    cur.execute("SELECT beat_index, text, storage_path, alignment FROM voiceover_lines WHERE project_id = %s ORDER BY beat_index",
                (project_id,))
    lines = [{"beat_index": i, "text": t, "url": SIGN(p), "alignment": json.loads(a) if isinstance(a, str) else a}
             for i, t, p, a in cur.fetchall()]
    spec = {"render_id": str(rid), "project_id": str(project_id), "account_id": account_id, "user_id": uid,
            "parent_id": str(parent_id) if parent_id else None, "instruction": instruction,
            "at_sec": float(at_sec) if at_sec is not None else None, "kind": kind or "chat", "changes": changes,
            "model": model, "style_url": SIGN(style_path), "beats": beats, "lines": lines, "parent": None}
    if parent_id:
        cur.execute("SELECT video_path, edit_segments, inputs FROM renders WHERE render_id = %s", (parent_id,))
        video_path, segments, inputs = cur.fetchone()
        if isinstance(inputs, str):
            inputs = json.loads(inputs)
        if isinstance(segments, str):
            segments = json.loads(segments)
        prev_words, offset = [], 0.0
        for ln in (inputs or {}).get("lines", []):
            prev_words += _words_from_alignment(ln.get("alignment") or {}, offset)
            offset += float(ln.get("duration_sec") or 0)
        history, cur_id = [], parent_id
        for _ in range(50):
            cur.execute("SELECT parent_id, instruction, reply FROM renders WHERE render_id = %s", (cur_id,))
            r = cur.fetchone()
            if r is None or r[0] is None:
                break
            history.append([r[1] or "", r[2] or "done"])
            cur_id = r[0]
        spec["parent"] = {"work_url": SIGN(f"renders/{parent_id}/work.zip"), "video_url": SIGN(video_path) if video_path else None,
                          "edit_segments": segments, "prev_words": prev_words, "history": history[::-1]}
    return spec


class ClaimBody(BaseModel):
    edits_only: bool = False


@router.post("/claim")
def claim(body: ClaimBody, authorization: str | None = Header(default=None)) -> dict:
    token = _token(authorization)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            s = _session(cur, token, need_render=False)
            if s["render_id"] is not None and s["status"] == "running":
                raise HTTPException(status_code=409, detail="finish the current render first")
            uid = s["user_id"]
            cur.execute("UPDATE renders SET status = 'failed', error = 'timed out', finished_at = NOW()"
                        " WHERE user_id = %s AND status = 'running' AND started_at < NOW() - INTERVAL '75 minutes'", (uid,))
            cur.execute(
                "UPDATE renders SET status = 'running', started_at = NOW(), step = 'Starting',"
                " model = CASE WHEN parent_id IS NULL THEN %s ELSE %s END"
                " WHERE render_id = (SELECT render_id FROM renders WHERE status = 'queued' AND user_id = %s"
                + (" AND parent_id IS NOT NULL" if body.edits_only else "") +
                " ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)"
                " RETURNING render_id, project_id, account_id, user_id, style_path, parent_id, instruction, at_sec, kind, changes, model",
                (MODEL, EDIT_MODEL, uid))
            row = cur.fetchone()
            if row is None:
                cur.execute("UPDATE sandbox_sessions SET render_id = NULL, expires_at = NOW() + make_interval(secs => %s)"
                            " WHERE token_hash = %s", (IDLE_SECONDS, s["hash"]))
                conn.commit()
                return {"render": None}
            cur.execute("UPDATE sandbox_sessions SET render_id = %s, expires_at = NOW() + make_interval(mins => %s) WHERE token_hash = %s",
                        (row[0], WORK_MINUTES, s["hash"]))
            spec = _spec(cur, row)
        conn.commit()
    log.info("sandbox claimed render %s for %s", spec["render_id"], uid)
    return {"render": spec}


class StepBody(BaseModel):
    step: str


@router.post("/step")
def step(body: StepBody, authorization: str | None = Header(default=None)) -> dict:
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            s = _session(cur, _token(authorization))
            cur.execute("UPDATE renders SET step = %s WHERE render_id = %s", (body.step[:200], s["render_id"]))
        conn.commit()
    return {"ok": True}


class LiveBody(BaseModel):
    name: str
    data_b64: str


@router.post("/live")
def live(body: LiveBody, authorization: str | None = Header(default=None)) -> dict:
    if not LIVE_NAME.fullmatch(body.name):
        raise HTTPException(status_code=400, detail="bad name")
    data = base64.b64decode(body.data_b64, validate=True)
    if len(data) > 400_000:
        raise HTTPException(status_code=413, detail="too big")
    with get_pool().connection() as conn, conn.cursor() as cur:
        s = _session(cur, _token(authorization))
    ctype = "application/json" if body.name.endswith(".json") else "image/jpeg"
    PUT(f"remixes/{s['user_id']}/animate/live/{s['render_id']}/{body.name}", data, ctype)
    return {"ok": True}


class UploadBody(BaseModel):
    name: str


@router.post("/upload-url")
def upload_url(body: UploadBody, authorization: str | None = Header(default=None)) -> dict:
    if body.name not in UPLOADS:
        raise HTTPException(status_code=400, detail="bad name")
    with get_pool().connection() as conn, conn.cursor() as cur:
        s = _session(cur, _token(authorization))
    ctype, pattern, max_bytes = UPLOADS[body.name]
    path = pattern.format(uid=s["user_id"], rid=s["render_id"])
    return {"url": SIGN(path, "PUT", ctype, max_bytes), "content_type": ctype, "max_bytes": max_bytes}


def _restore_inputs(cur, project_id, parent_id) -> None:
    """A script/voice change failed: the video shown is still the parent's, so put its script + voiceover back."""
    cur.execute("SELECT inputs FROM renders WHERE render_id = %s", (parent_id,))
    row = cur.fetchone()
    snap = row[0] if row else None
    if isinstance(snap, str):
        snap = json.loads(snap)
    if not snap:
        return
    cur.execute("UPDATE scripts SET beats = %s, hook_line = %s, updated_at = NOW() WHERE project_id = %s",
                (json.dumps(snap["beats"]), snap.get("hook_line"), project_id))
    cur.execute("DELETE FROM voiceover_lines WHERE project_id = %s", (project_id,))
    for ln in snap["lines"]:
        cur.execute("INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model, storage_path, duration_sec, alignment)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                    (project_id, ln["beat_index"], ln["text"], ln["voice_id"], ln["speed"], ln["model"], ln["storage_path"],
                     ln["duration_sec"], json.dumps(ln["alignment"]) if ln["alignment"] is not None else None))


class FinishBody(BaseModel):
    ok: bool
    reply: str = ""
    error: str = ""
    cuts: bool = False        # the worker uploaded edited.mp4 = the parent's timeline cuts on the new video
    draw: dict | None = None  # kit style: how the browser draws the frames (see clean_draw)
    library: dict | None = None  # {added: [{name, what}], files: [...]}: new pieces saved into the style
    steps: list | None = None    # per Claude step: tokens, cost, tools (renders.steps, migration 0049)


STEP_KEYS = {"turn": int, "s": int, "in": int, "cache_write": int, "cache_read": int, "out": int, "cost": (int, float), "pruned": int}


def clean_steps(steps: list | None) -> list | None:
    if not isinstance(steps, list):
        return None
    out = []
    for st in steps[:200]:
        if not isinstance(st, dict):
            continue
        row = {k: st[k] for k, t in STEP_KEYS.items() if isinstance(st.get(k), t) and not isinstance(st.get(k), bool)}
        row["tools"] = [str(x)[:120] for x in (st.get("tools") or [])[:12]]
        out.append(row)
    return out or None


def clean_library(d: dict | None) -> dict | None:
    if not isinstance(d, dict):
        return None
    added = [{"name": str(a.get("name", ""))[:60], "what": str(a.get("what", ""))[:200]}
             for a in (d.get("added") or [])[:20] if isinstance(a, dict) and a.get("name")]
    files = [str(f)[:200] for f in (d.get("files") or [])[:40]]
    return {"added": added, "files": files} if added and files else None


def clean_draw(d: dict) -> dict:
    """The worker's draw.json: page (path in site.zip + query), fps, width, height, duration,
    and three JS expressions run inside that page: ready (true once loaded), draw (draws time t)
    and canvas (the canvas to grab)."""
    out = {}
    for k, kind in DRAW_KEYS.items():
        v = d.get(k)
        if not isinstance(v, kind) or isinstance(v, bool):
            raise ValueError(f"draw.{k} missing or wrong")
        out[k] = v[:1000] if isinstance(v, str) else v
    if out["page"].startswith("/") or ".." in out["page"].split("?")[0].split("/"):
        raise ValueError("draw.page must be a path inside the skill folder")
    if not (1 <= out["fps"] <= 60 and 64 <= out["width"] <= 2160 and 64 <= out["height"] <= 3840 and 1 <= out["duration"] <= 600):
        raise ValueError("draw size, fps or duration out of range")
    return out


@router.post("/finish")
def finish(body: FinishBody, authorization: str | None = Header(default=None)) -> dict:
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            s = _session(cur, _token(authorization))
            rid, uid = s["render_id"], s["user_id"]
            ok = body.ok
            path = f"remixes/{uid}/animate/{rid}.mp4"
            draw = None
            if ok and body.draw is not None and not s["parent_id"]:
                try:
                    draw = clean_draw(body.draw)
                except ValueError as exc:
                    ok, body.error = False, str(exc)
                if ok and not (EXISTS(f"renders/{rid}/site.zip") and EXISTS(f"renders/{rid}/audio.m4a")):
                    ok, body.error = False, "the plan or the sound was not uploaded"
            elif ok and not EXISTS(path):
                ok, body.error = False, "no video was uploaded"
            library = clean_library(body.library) if ok and not s["parent_id"] else None
            if library and not EXISTS(f"renders/{rid}/style.zip"):
                library = None
            if ok and draw is not None:
                if library:   # saved into the style once the creator's device has drawn the video
                    draw["library"] = library
                cur.execute("UPDATE renders SET status = 'drawing', step = 'Drawing on your device', draw = %s::jsonb"
                            " WHERE render_id = %s", (json.dumps(draw), rid))
            elif ok:
                cur.execute("UPDATE renders SET status = 'done', step = 'Done', video_path = %s, reply = %s, finished_at = NOW()"
                            " WHERE render_id = %s", (path, body.reply[:500] if s["parent_id"] else None, rid))
                cur.execute("UPDATE projects SET status = 'exported', updated_at = NOW() WHERE project_id = %s", (s["project_id"],))
                if library:
                    from animate import promote_style
                    try:
                        cur.execute("SAVEPOINT lib")
                        promote_style(cur, str(rid))
                        cur.execute("RELEASE SAVEPOINT lib")
                    except Exception as exc:   # the video is fine without it
                        cur.execute("ROLLBACK TO SAVEPOINT lib")
                        log.error("style update %s failed: %s", rid, exc)
                edited = f"remixes/{uid}/animate/{rid}-edit.mp4"
                if body.cuts and s["parent_id"] and EXISTS(edited):
                    cur.execute("UPDATE renders SET edit_segments = (SELECT edit_segments FROM renders WHERE render_id = %s),"
                                " edited_path = %s, edited_at = NOW() WHERE render_id = %s", (s["parent_id"], edited, rid))
            else:
                if s["kind"] == "redo" and s["parent_id"]:
                    try:
                        cur.execute("SAVEPOINT restore")
                        _restore_inputs(cur, s["project_id"], s["parent_id"])
                        cur.execute("RELEASE SAVEPOINT restore")
                    except Exception as exc:
                        cur.execute("ROLLBACK TO SAVEPOINT restore")
                        log.error("could not restore inputs of %s: %s", s["parent_id"], exc)
                cur.execute("UPDATE renders SET status = 'failed', error = %s, finished_at = NOW() WHERE render_id = %s",
                            ((body.error or "Something went wrong.")[:500], rid))
            steps = clean_steps(body.steps)
            if steps:
                cur.execute("UPDATE renders SET steps = %s::jsonb WHERE render_id = %s", (json.dumps(steps), rid))
            cur.execute("UPDATE sandbox_sessions SET render_id = NULL, expires_at = NOW() + make_interval(secs => %s)"
                        " WHERE token_hash = %s", (IDLE_SECONDS, s["hash"]))
        conn.commit()
    log.info("sandbox render %s %s", rid, ("drawing" if draw else "done") if ok else f"failed: {body.error[:200]}")
    return {"ok": ok}


@router.post("/bye")
def bye(authorization: str | None = Header(default=None)) -> dict:
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE sandbox_sessions SET expires_at = NOW() WHERE token_hash = %s AND render_id IS NULL",
                        (token_hash(_token(authorization)),))
        conn.commit()
    return {"ok": True}


# ── Claude proxy ─────────────────────────────────────────────────────────────

def _clean_body(body: dict, model: str) -> dict:
    out = {k: v for k, v in body.items() if k in ALLOWED_BODY}
    out["model"] = model
    out["stream"] = True
    out["max_tokens"] = max(1, min(int(out.get("max_tokens") or MAX_TOKENS), MAX_TOKENS))
    for t in out.get("tools") or []:
        # custom tools only: server tools (web search, web fetch, code execution...)
        # would give the sandbox a way out to the internet
        if not isinstance(t, dict) or "input_schema" not in t or t.get("type") not in (None, "custom"):
            raise HTTPException(status_code=400, detail="only custom tools are allowed")
    return out


def _cost(model: str, u: dict) -> float:
    p_in, p_out = PRICES.get(model, (4, 20))
    return (u.get("input_tokens", 0) * p_in + u.get("cache_creation_input_tokens", 0) * p_in * 1.25
            + u.get("cache_read_input_tokens", 0) * p_in * 0.05 + u.get("output_tokens", 0) * p_out) / 1e6


def _reserve(model: str) -> float:
    """Worst case of one call (full context in, max_tokens out), held against the
    cap while it runs, so parallel calls can't run past it."""
    p_in, p_out = PRICES.get(model, (4, 20))
    return (200_000 * p_in + MAX_TOKENS * p_out) / 1e6


def _hold(rid, reserve: float, cap: float) -> bool:
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET cost_usd = COALESCE(cost_usd, 0) + %s WHERE render_id = %s AND COALESCE(cost_usd, 0) + %s <= %s"
                        " RETURNING 1", (reserve, rid, reserve, cap))
            ok = cur.fetchone() is not None
        conn.commit()
    return ok


def _record(rid, model: str, u: dict, reserve: float) -> None:
    """Swap the held reserve for what the call really cost."""
    tin = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET input_tokens = COALESCE(input_tokens, 0) + %s, output_tokens = COALESCE(output_tokens, 0) + %s,"
                        " cost_usd = GREATEST(COALESCE(cost_usd, 0) - %s + %s, 0) WHERE render_id = %s",
                        (tin, u.get("output_tokens", 0), reserve, _cost(model, u), rid))
        conn.commit()


def _usage_from_sse(line: bytes, u: dict) -> None:
    if not line.startswith(b"data:"):
        return
    try:
        ev = json.loads(line[5:].strip() or b"{}")
    except ValueError:
        return
    usage = (ev.get("message") or {}).get("usage") if ev.get("type") == "message_start" else ev.get("usage")
    if isinstance(usage, dict):
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
            if isinstance(usage.get(k), int):
                u[k] = usage[k]          # message_delta carries running totals


def _session_now(token: str) -> dict:
    with get_pool().connection() as conn, conn.cursor() as cur:
        return _session(cur, token)


UPSTREAM: Callable | None = None   # tests swap in an httpx transport


@router.post("/v1/messages")
async def messages(request: Request, authorization: str | None = Header(default=None),
                   x_api_key: str | None = Header(default=None)):
    s = await asyncio.to_thread(_session_now, _token(authorization, x_api_key))
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        raise HTTPException(status_code=503, detail="Claude is not configured")
    body = _clean_body(await request.json(), s["model"] or MODEL)
    reserve = _reserve(body["model"])
    if not await asyncio.to_thread(_hold, s["render_id"], reserve, _cap(s)):
        return JSONResponse(status_code=402, content={"type": "error", "error": {
            "type": "budget_exceeded", "message": f"this render used its ${_cap(s):g} Claude budget"}})
    u: dict = {}

    async def settle():
        try:
            await asyncio.to_thread(_record, s["render_id"], body["model"], u, reserve)
        except Exception as exc:
            log.error("sandbox usage record failed for %s: %s", s["render_id"], exc)

    client = httpx.AsyncClient(timeout=httpx.Timeout(900, connect=20), transport=UPSTREAM() if UPSTREAM else None)
    try:
        req = client.build_request("POST", ANTHROPIC_URL, json=body, headers={
            "x-api-key": key, "anthropic-version": request.headers.get("anthropic-version", "2023-06-01"), "content-type": "application/json"})
        resp = await client.send(req, stream=True)
    except Exception:
        await client.aclose()
        await settle()
        raise
    if resp.status_code != 200:
        data = await resp.aread()
        await resp.aclose()
        await client.aclose()
        await settle()
        return JSONResponse(status_code=resp.status_code, content=json.loads(data or b"{}") if data[:1] == b"{" else {"error": data.decode()[:500]})

    async def relay():
        buf = b""
        try:
            async for chunk in resp.aiter_bytes():
                buf += chunk
                *done, buf = buf.split(b"\n")
                for line in done:
                    _usage_from_sse(line, u)
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()
            await settle()

    return StreamingResponse(relay(), media_type="text/event-stream")

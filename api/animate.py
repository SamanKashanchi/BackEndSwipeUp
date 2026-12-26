"""Animation styles (uploaded skills) + the Animate step (SwipeUp Animation). Migration 0040.

A channel uploads ONE animation skill: a zip whose folder has a SKILL.md
(Claude skill format), e.g. Anmol's "unstuckstick-animation". The app uploads
the zip with the Firebase SDK to users/{uid}/styles/{account_id}.zip (the
storage rules let a user write there), then calls PUT /account/{id}/style.
We check the zip, move it to styles/{account_id}/… (no client can read that
path) and delete the user's copy.

Animate = one render of a Studio project: the animate Cloud Run Job (folder
animate/ in this repo) claims queued renders, gives Claude the skill, the
script and the voiceover (with word timings) and stores the MP4. The project
then shows under Library → Exported.

GET    /account/{id}/style                             the channel's style or null
PUT    /account/{id}/style       {path}                take in an uploaded zip; an ElevenLabs voice the
                                                       skill names becomes the channel's voice
DELETE /account/{id}/style
GET    /styles                                         every style this user uploaded (any of their channels) + preview_url
PUT    /account/{id}/style/use   {from_account}        give this channel a style the user already has
POST   /account/{id}/projects/{pid}/animate            queue a render
GET    /account/{id}/projects/{pid}/animate            latest render (status, step, video_url)
GET    /draw-site/{rid}/{sig}/{path}                    kit styles: the skill folder for the creator's browser (no login; sig)
POST   /account/{id}/projects/{pid}/animate/{rid}/drawn  the browser's drawn video (raw MP4) -> sound added -> done
GET    /animate/me                                     {allowed, admin} for the signed-in user
GET    /admin/animate-access                           admins: access requests + allow-list
POST   /admin/animate-access     {who, note}           admins: approve (email or UID)
DELETE /admin/animate-access/{who}                     admins: take access away

Env: ANIMATE_JOB_NAME (default animate), ANIMATE_DAILY_RUNS (default 10 per user),
VOICE_BUCKET (shared with voice.py).
"""
from __future__ import annotations

import datetime
import functools
import hashlib
import hmac
import io
import json
import logging
import os
import re
import uuid
import zipfile
from typing import Callable
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from auth import assert_account_owner, verify_id_token
from db import get_pool

log = logging.getLogger("swipeup.animate")
router = APIRouter()

BUCKET = os.getenv("VOICE_BUCKET", "reel-swipe-app.firebasestorage.app")
DAILY_RUNS = int(os.getenv("ANIMATE_DAILY_RUNS", "10"))
MAX_ZIP_BYTES = 200 * 1024 * 1024
MAX_UNZIPPED_BYTES = 600 * 1024 * 1024
MAX_FILES = 3000
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


# ── storage (swapped out in tests) ───────────────────────────────────────────

_bucket = None


def _gcs_bucket():
    global _bucket
    if _bucket is None:
        from google.cloud import storage
        _bucket = storage.Client().bucket(BUCKET)
    return _bucket


def _gcs_get(path: str) -> bytes:
    return _gcs_bucket().blob(path).download_as_bytes()


def _gcs_put(path: str, data: bytes) -> None:
    _gcs_bucket().blob(path).upload_from_string(data, content_type="application/zip")


def _gcs_delete(path: str) -> None:
    try:
        _gcs_bucket().blob(path).delete()
    except Exception as exc:  # best effort
        log.info("animate: could not delete %s: %s", path, exc)


GET: Callable = _gcs_get
PUT: Callable = _gcs_put
DELETE: Callable = _gcs_delete


# ── job trigger (same pattern as refresh_trigger.py) ─────────────────────────

_creds = None


def _access_token() -> str:
    global _creds
    import google.auth
    import google.auth.transport.requests
    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        _creds.refresh(google.auth.transport.requests.Request())
    return _creds.token


def _start_job(token: str) -> None:
    """One execution of the animate job for one user. The job has no secrets of
    its own; the ticket in SANDBOX_TOKEN is all it gets (api/sandbox.py)."""
    project = os.environ.get("ANIMATE_JOB_PROJECT", "reel-swipe-app")
    region = os.environ.get("ANIMATE_JOB_REGION", "us-central1")
    job = os.environ.get("ANIMATE_JOB_NAME", "animate")
    url = f"https://run.googleapis.com/v2/projects/{project}/locations/{region}/jobs/{job}:run"
    body = {"overrides": {"containerOverrides": [{"env": [{"name": "SANDBOX_TOKEN", "value": token}]}]}}
    r = httpx.post(url, headers={"Authorization": f"Bearer {_access_token()}"}, json=body, timeout=8)
    r.raise_for_status()


START_JOB: Callable = _start_job


def start_runner(uid: str) -> bool:
    """Make sure an animate execution is up for this user: it claims their queued
    renders and then waits ~10 min for chat edits. No-op when one is already up.
    Never raises (a queued render is picked up by the next start)."""
    import secrets
    from sandbox import token_hash
    try:
        with get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM sandbox_sessions WHERE user_id = %s AND expires_at > NOW() LIMIT 1", (uid,))
                if cur.fetchone():
                    return False
                token = secrets.token_urlsafe(32)
                # 5 min to boot and claim; the session is extended from then on
                cur.execute("INSERT INTO sandbox_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, NOW() + INTERVAL '5 minutes')",
                            (token_hash(token), uid))
            conn.commit()
        START_JOB(token)
        return True
    except Exception as exc:
        log.error("animate job start failed for %s: %s: %s", uid, type(exc).__name__, exc)
        return False


# ── zip check ────────────────────────────────────────────────────────────────

def _frontmatter(md: str) -> dict:
    out = {}
    m = re.match(r"\s*---\s*\n(.*?)\n---", md, re.S)
    if m:
        for ln in m.group(1).splitlines():
            if ":" in ln:
                k, v = ln.split(":", 1)
                out[k.strip().lower()] = v.strip().strip('"').strip("'")
    return out


def inspect_skill_zip(data: bytes, fallback_name: str = "My style") -> dict:
    """Check an uploaded skill zip. → {name, description, file_count, size}.
    Raises HTTPException(400) with a message the app can show."""
    if len(data) > MAX_ZIP_BYTES:
        raise HTTPException(status_code=400, detail="the zip is too big (max 200 MB)")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="that file is not a zip")
    infos = [i for i in zf.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")]
    if not infos:
        raise HTTPException(status_code=400, detail="the zip is empty")
    if len(infos) > MAX_FILES:
        raise HTTPException(status_code=400, detail="the zip has too many files")
    total = 0
    for i in infos:
        n = i.filename
        if n.startswith("/") or "\\" in n or any(p == ".." for p in n.split("/")):
            raise HTTPException(status_code=400, detail="the zip has unsafe file paths")
        total += i.file_size
    if total > MAX_UNZIPPED_BYTES:
        raise HTTPException(status_code=400, detail="the skill is too big unzipped (max 600 MB)")
    skill = sorted((i for i in infos if i.filename.split("/")[-1] == "SKILL.md"), key=lambda i: i.filename.count("/"))
    if not skill or skill[0].filename.count("/") > 1:
        raise HTTPException(status_code=400, detail="no SKILL.md found: zip the skill folder that has SKILL.md in it")
    meta = _frontmatter(zf.read(skill[0]).decode("utf-8", "replace"))
    return {"name": (meta.get("name") or fallback_name)[:80], "description": (meta.get("description") or "")[:500],
            "file_count": len(infos), "size": total, "voices": _named_voices(zf, infos, skill[0], meta)}


_VOICE_FILES = (".md", ".txt", ".json", ".py", ".js", ".mjs", ".ts", ".yaml", ".yml", ".sh", ".toml")


def _named_voices(zf: zipfile.ZipFile, infos: list, skill, meta: dict) -> list[str]:
    """The ElevenLabs voices the skill names: SKILL.md first, then its other text files, top folders first."""
    from voice import skill_voices
    rest = sorted((i for i in infos if i is not skill and i.filename.lower().endswith(_VOICE_FILES)
                   and i.file_size < 300_000 and "node_modules" not in i.filename.split("/")),
                  key=lambda i: (i.filename.count("/"), i.filename))[:200]
    return skill_voices(meta, [zf.read(i).decode("utf-8", "replace") for i in (skill, *rest)])


# ── access (migration 0041) ──────────────────────────────────────────────────
# A skill is code the animate job runs. Until that runs in a real sandbox, only
# people listed in animate_access (Firebase UID or email) may upload or animate.

def _email(uid: str) -> str:
    try:
        from firebase_admin import auth as firebase_auth
        return (firebase_auth.get_user(uid).email or "").strip().lower()
    except Exception as exc:  # unknown user / no Firebase in tests
        log.info("animate: no email for %s: %s", uid, exc)
        return ""


EMAIL: Callable = _email


def has_access(cur, uid: str) -> bool:
    cur.execute("SELECT 1 FROM animate_access WHERE who = %s", (uid,))
    if cur.fetchone():
        return True
    email = EMAIL(uid)
    if not email:
        return False
    cur.execute("SELECT 1 FROM animate_access WHERE lower(who) = %s", (email,))
    return cur.fetchone() is not None


NO_ACCESS = "Your own animation skill isn't open for your account yet. Ask us to turn it on."


def is_admin(cur, uid: str) -> bool:
    """animate_access.is_admin (migration 0046). False until that column exists."""
    email = EMAIL(uid)
    try:
        cur.execute("SAVEPOINT adm")
        cur.execute("SELECT 1 FROM animate_access WHERE is_admin AND (who = %s OR lower(who) = %s)", (uid, email or uid))
        ok = cur.fetchone() is not None
        cur.execute("RELEASE SAVEPOINT adm")
        return ok
    except Exception as exc:  # column not there yet
        cur.execute("ROLLBACK TO SAVEPOINT adm")
        log.info("animate: admin check skipped: %s", exc)
        return False


def _access_requests() -> list[dict]:
    """People who pressed "Ask for access" on the Animate step (Firestore waitlist,
    source animate-access; the app writes them, nobody can read them but us)."""
    from firebase_admin import firestore as fb_firestore
    out = []
    for d in fb_firestore.client().collection("waitlist").where("source", "==", "animate-access").stream():
        v = d.to_dict() or {}
        at = v.get("createdAt")
        out.append({"uid": v.get("uid") or "", "email": (v.get("email") or "").strip().lower(),
                    "account_id": v.get("accountId") or "", "asked_at": at.isoformat() if hasattr(at, "isoformat") else None})
    return out


ACCESS_REQUESTS: Callable = _access_requests


# ── routes ───────────────────────────────────────────────────────────────────

class StyleBody(BaseModel):
    path: str


def _style_out(r) -> dict | None:
    if r is None:
        return None
    return {"name": r[0], "description": r[1], "file_count": r[2], "size_bytes": r[3], "uploaded_at": r[4].isoformat()}


@router.get("/account/{account_id}/style")
def get_style(account_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT name, description, file_count, size_bytes, created_at FROM animation_styles WHERE account_id = %s",
                    (account_id,))
        return {"style": _style_out(cur.fetchone())}


@router.put("/account/{account_id}/style")
def put_style(account_id: str, body: StyleBody, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn, conn.cursor() as cur:
        if not has_access(cur, uid):
            raise HTTPException(status_code=403, detail=NO_ACCESS)
    expected = f"users/{uid}/styles/{account_id}.zip"
    if body.path != expected:
        raise HTTPException(status_code=400, detail="upload the zip to " + expected)
    try:
        data = GET(body.path)
    except Exception as exc:
        log.warning("style upload %s: %s", body.path, exc)
        raise HTTPException(status_code=404, detail="uploaded zip not found, try again")
    info = inspect_skill_zip(data)
    new_path = f"styles/{account_id}/{uuid.uuid4()}.zip"
    PUT(new_path, data)
    DELETE(body.path)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT storage_path FROM animation_styles WHERE account_id = %s", (account_id,))
            old = cur.fetchone()
            cur.execute(
                "INSERT INTO animation_styles (account_id, user_id, name, description, storage_path, file_count, size_bytes)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (account_id) DO UPDATE SET user_id = EXCLUDED.user_id, name = EXCLUDED.name,"
                "  description = EXCLUDED.description, storage_path = EXCLUDED.storage_path,"
                "  file_count = EXCLUDED.file_count, size_bytes = EXCLUDED.size_bytes, created_at = NOW()"
                " RETURNING name, description, file_count, size_bytes, created_at",
                (account_id, uid, info["name"], info["description"], new_path, info["file_count"], info["size"]),
            )
            row = cur.fetchone()
        conn.commit()
    # old zips stay: past renders point at them (renders.style_path)
    log.info("style %s uploaded for %s (%d files, old=%s)", info["name"], account_id, info["file_count"], bool(old))
    import voice
    return {"style": _style_out(row), "voice": voice.select_skill_voice(account_id, info["voices"])}


# ── new pieces go back into the style ────────────────────────────────────────
# When a video needed something the style's library didn't have, the agent adds it to the library
# and the worker uploads the style zip with it (renders/{rid}/style.zip). Once that video is done
# (drawn, for kit styles) the zip becomes the style for every channel of this user that used the
# old zip. If the style changed in between (a new upload, another video's pieces), it is skipped
# rather than overwriting the newer one. Old zips stay: past renders point at them.

def promote_style(cur, rid: str) -> list[str]:
    cur.execute("SELECT user_id, account_id, style_path FROM renders WHERE render_id = %s", (rid,))
    row = cur.fetchone()
    if row is None or not row[2]:
        return []
    uid, account_id, old = row
    try:
        data = GET(f"renders/{rid}/style.zip")
        info = inspect_skill_zip(data)
    except Exception as exc:
        log.warning("style update %s unusable: %s", rid, getattr(exc, "detail", exc))
        return []
    new_path = f"styles/{account_id}/{uuid.uuid4()}.zip"
    PUT(new_path, data)
    cur.execute("UPDATE animation_styles SET storage_path = %s, file_count = %s, size_bytes = %s"
                " WHERE user_id = %s AND storage_path = %s RETURNING account_id",
                (new_path, info["file_count"], info["size"], uid, old))
    accounts = [r[0] for r in cur.fetchall()]
    if not accounts:
        DELETE(new_path)
        log.info("style update %s skipped: the style changed meanwhile", rid)
    else:
        log.info("style update %s saved for %s", rid, accounts)
    return accounts


# ── reuse a style on another channel ─────────────────────────────────────────
# A style belongs to the person who uploaded it. Any of their channels can use
# it: the row is copied and points at the same private zip (zips are never
# deleted, see put_style). Only styles with user_id = the caller are listed or
# copied, so nobody sees or runs someone else's skill.

class UseStyleBody(BaseModel):
    from_account: str


@router.get("/styles")
def list_styles(uid: str = Depends(verify_id_token)) -> dict:
    with get_pool().connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT account_id, name, description, file_count, size_bytes, created_at, storage_path"
            " FROM animation_styles WHERE user_id = %s ORDER BY created_at DESC", (uid,))
        rows = cur.fetchall()
        # newest finished video per zip: the style's preview picture
        cur.execute("SELECT DISTINCT ON (style_path) style_path, video_path FROM renders"
                    " WHERE user_id = %s AND status = 'done' AND video_path IS NOT NULL AND parent_id IS NULL"
                    " ORDER BY style_path, created_at DESC", (uid,))
        previews = dict(cur.fetchall())
        # a style that just took new pieces has a new zip: fall back to the channel's newest video
        cur.execute("SELECT DISTINCT ON (account_id) account_id, video_path FROM renders"
                    " WHERE user_id = %s AND status = 'done' AND video_path IS NOT NULL AND parent_id IS NULL"
                    " ORDER BY account_id, created_at DESC", (uid,))
        by_account = dict(cur.fetchall())
    out, seen = [], {}
    for acc, name, desc, files, size, at, path in rows:
        # the same zip (reused, or uploaded again on another channel) shows once
        hit = seen.get(path) or seen.get((name, files, size))
        if hit is None:
            hit = {"from_account": acc, "name": name, "description": desc, "file_count": files,
                   "size_bytes": size, "uploaded_at": at.isoformat(), "used_by": [], "preview_url": None}
            out.append(hit)
        hit["used_by"].append(acc)
        if not hit["preview_url"] and (previews.get(path) or by_account.get(acc)):
            hit["preview_url"] = _video_url(previews.get(path) or by_account[acc])
        seen[path] = seen[(name, files, size)] = hit
    return {"styles": out}


@router.put("/account/{account_id}/style/use")
def use_style(account_id: str, body: UseStyleBody, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            if not has_access(cur, uid):
                raise HTTPException(status_code=403, detail=NO_ACCESS)
            cur.execute("SELECT name, description, storage_path, file_count, size_bytes FROM animation_styles"
                        " WHERE account_id = %s AND user_id = %s", (body.from_account, uid))
            src = cur.fetchone()
            if src is None:
                raise HTTPException(status_code=404, detail="style not found")
            cur.execute(
                "INSERT INTO animation_styles (account_id, user_id, name, description, storage_path, file_count, size_bytes)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (account_id) DO UPDATE SET user_id = EXCLUDED.user_id, name = EXCLUDED.name,"
                "  description = EXCLUDED.description, storage_path = EXCLUDED.storage_path,"
                "  file_count = EXCLUDED.file_count, size_bytes = EXCLUDED.size_bytes, created_at = NOW()"
                " RETURNING name, description, file_count, size_bytes, created_at",
                (account_id, uid, *src),
            )
            row = cur.fetchone()
        conn.commit()
    log.info("style %s reused on %s (from %s)", src[0], account_id, body.from_account)
    import voice
    try:
        wanted = inspect_skill_zip(GET(src[2]))["voices"]
    except Exception as exc:  # the style is in use already, only its voice stays unknown
        log.warning("style voice %s: %s", src[2], getattr(exc, "detail", exc))
        wanted = []
    return {"style": _style_out(row), "voice": voice.select_skill_voice(account_id, wanted)}


@router.delete("/account/{account_id}/style")
def delete_style(account_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM animation_styles WHERE account_id = %s", (account_id,))
        conn.commit()
    return {"style": None}


def _video_url(path: str | None) -> str | None:
    if not path:
        return None
    return f"https://firebasestorage.googleapis.com/v0/b/{BUCKET}/o/{quote(path, safe='')}?alt=media"


def _render_out(r) -> dict | None:
    if r is None:
        return None
    out = {"render_id": str(r[0]), "status": r[1], "step": r[2], "video_url": _video_url(r[3]), "error": r[4],
           "created_at": r[5].isoformat(), "finished_at": r[6].isoformat() if r[6] else None}
    draw = r[7] if len(r) > 7 else None
    if r[1] == "drawing" and draw:
        if isinstance(draw, str):
            draw = json.loads(draw)
        out["draw"] = {**draw, "site": f"/draw-site/{r[0]}/{_site_sig(str(r[0]))}/"}
    return out


def _latest(cur, project_id: str):
    cur.execute("SELECT render_id, status, step, video_path, error, created_at, finished_at, draw FROM renders"
                " WHERE project_id = %s AND parent_id IS NULL ORDER BY created_at DESC LIMIT 1", (project_id,))
    return cur.fetchone()


def _check_project(cur, account_id: str, project_id: str) -> None:
    if not _UUID.fullmatch(project_id or ""):
        raise HTTPException(status_code=404, detail="project not found")
    cur.execute("SELECT 1 FROM projects WHERE project_id = %s AND account_id = %s", (project_id, account_id))
    if cur.fetchone() is None:
        raise HTTPException(status_code=404, detail="project not found")


@router.get("/account/{account_id}/projects/{project_id}/animate")
def get_animate(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn, conn.cursor() as cur:
        _check_project(cur, account_id, project_id)
        cur.execute("SELECT name FROM animation_styles WHERE account_id = %s", (account_id,))
        st = cur.fetchone()
        r = _latest(cur, project_id)
        out = _render_out(r)
        if out and r[1] == "running":
            out["live"] = _live(cur, r[0])
        stuck = r is not None and r[1] == "queued" and r[5] < _now(cur) - _STUCK
    if stuck:   # the start failed or the execution died before claiming: start again
        start_runner(uid)
    return {"style": st[0] if st else None, "render": out}


_STUCK = datetime.timedelta(minutes=3)


def _now(cur):
    cur.execute("SELECT NOW()")
    return cur.fetchone()[0]


def _live(cur, render_id) -> dict | None:
    """The worker's storyboard progress (shots, stills, phase), or None before it starts."""
    cur.execute("SELECT user_id FROM renders WHERE render_id = %s", (render_id,))
    row = cur.fetchone()
    if not row:
        return None
    try:
        return json.loads(GET(f"remixes/{row[0]}/animate/live/{render_id}/progress.json"))
    except Exception:
        return None


@router.post("/account/{account_id}/projects/{project_id}/animate")
def start_animate(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    import voice  # the voiceover state lives there
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            _check_project(cur, account_id, project_id)
            if not has_access(cur, uid):
                raise HTTPException(status_code=403, detail=NO_ACCESS)
            cur.execute("SELECT storage_path FROM animation_styles WHERE account_id = %s", (account_id,))
            st = cur.fetchone()
            if st is None:
                raise HTTPException(status_code=409, detail="upload your animation skill first")
            vo = voice._voiceover_out(cur, account_id, project_id)
            if not vo["complete"]:
                raise HTTPException(status_code=409, detail="finish the voiceover first")
            last = _latest(cur, project_id)
            if last is not None and last[1] in ("queued", "running"):
                return {"render": _render_out(last)}
            cur.execute("SELECT COUNT(*) FROM renders WHERE user_id = %s AND parent_id IS NULL AND created_at > NOW() - INTERVAL '1 day'", (uid,))
            if cur.fetchone()[0] >= DAILY_RUNS:
                raise HTTPException(status_code=429, detail=f"daily limit reached ({DAILY_RUNS} videos a day)")
            cur.execute(
                "INSERT INTO renders (project_id, account_id, user_id, style_path, step) VALUES (%s, %s, %s, %s, 'Waiting to start')"
                " RETURNING render_id, status, step, video_path, error, created_at, finished_at",
                (project_id, account_id, uid, st[0]),
            )
            row = cur.fetchone()
            cur.execute("UPDATE projects SET status = 'visuals', updated_at = NOW() WHERE project_id = %s AND status IN ('script', 'voice')",
                        (project_id,))
        conn.commit()
    start_runner(uid)
    return {"render": _render_out(row)}


# ── kit styles: the creator's browser draws the frames (migration 0048) ──────
# The animate job wrote the plan into the skill folder (renders/{rid}/site.zip)
# and mixed the sound (renders/{rid}/audio.m4a). The app loads the page named in
# renders.draw inside an iframe from THIS origin (not the app's), so the skill's
# own code never runs next to the user's login. A small bridge script, added to
# every HTML page served here, draws a frame on request and hands back the picture.
_SITE_KEY = (os.getenv("DRAW_SITE_SECRET") or ("draw-site:" + os.getenv("DATABASE_URL", ""))).encode()
_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".mjs": "text/javascript", ".json": "application/json",
          ".css": "text/css", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
          ".svg": "image/svg+xml", ".gif": "image/gif", ".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff",
          ".woff2": "font/woff2", ".wasm": "application/wasm", ".glb": "model/gltf-binary", ".gltf": "model/gltf+json",
          ".mp3": "audio/mpeg", ".wav": "audio/wav", ".txt": "text/plain; charset=utf-8"}
MAX_DRAWN_BYTES = 31 * 1024 * 1024   # Cloud Run's request limit is 32 MiB

# The page draws a frame, the bridge grabs it as an ImageBitmap for the app. A <canvas> is grabbed
# as-is; an <svg> (2D kits draw SVG) is copied with the page's CSS, fonts, images and referenced
# defs inlined, then turned into a picture, because createImageBitmap can't take an <svg>.
SVG_GRAB = r"""var XL='http://www.w3.org/1999/xlink',DU={},CSS=null;
function du(u){if(!DU[u])DU[u]=fetch(u).then(function(r){return r.blob()}).then(function(b){return new Promise(function(ok){var f=new FileReader();f.onload=function(){ok(f.result)};f.readAsDataURL(b)})}).catch(function(){return u});return DU[u]}
async function inl(txt,base){var re=/url\(\s*(['"]?)([^'")]+)\1\s*\)/g,out=txt,m;while((m=re.exec(txt))){if(/^(data:|#)/.test(m[2]))continue;out=out.split(m[0]).join('url("'+await du(new URL(m[2],base).href)+'")')}return out}
async function css(){if(CSS!==null)return CSS;var s='';for(var sh of document.styleSheets){var rs;try{rs=sh.cssRules}catch(e){continue}for(var r of rs)s+=await inl(r.cssText,sh.href||document.baseURI)+'\n'}return CSS=s}
async function svgShot(el){var c=el.cloneNode(true),w=el.width.baseVal.value||el.getBoundingClientRect().width,h=el.height.baseVal.value||el.getBoundingClientRect().height;
c.setAttribute('xmlns','http://www.w3.org/2000/svg');c.setAttribute('xmlns:xlink',XL);c.setAttribute('width',w);c.setAttribute('height',h);
var have=new Set([].map.call(c.querySelectorAll('[id]'),function(x){return x.id})),defs=document.createElementNS('http://www.w3.org/2000/svg','defs'),todo=[c];
while(todo.length){var n=todo.pop(),refs=(n.outerHTML.match(/(?:url\(\s*['"]?#|href=['"]#)([^'")\s]+)/g)||[]);for(var r of refs){var id=r.replace(/^.*#/,'');if(have.has(id))continue;have.add(id);var t=document.getElementById(id);if(t){var k=t.cloneNode(true);defs.appendChild(k);todo.push(k)}}}
if(defs.childNodes.length)c.insertBefore(defs,c.firstChild);
for(var im of c.querySelectorAll('image')){var hr=im.getAttribute('href')||im.getAttributeNS(XL,'href');if(hr&&!/^data:/.test(hr)){im.removeAttributeNS(XL,'href');im.setAttribute('href',await du(new URL(hr,document.baseURI).href))}}
var st=document.createElementNS('http://www.w3.org/2000/svg','style');st.textContent=await css();c.insertBefore(st,c.firstChild);
var u=URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(c)],{type:'image/svg+xml'})),img=new Image();img.width=w;img.height=h;img.src=u;
try{await img.decode()}finally{URL.revokeObjectURL(u)}var cv=new OffscreenCanvas(Math.round(w),Math.round(h));cv.getContext('2d').drawImage(img,0,0,cv.width,cv.height);return createImageBitmap(cv)}
async function grab(el){if(el instanceof SVGSVGElement)return svgShot(el);if(!el)throw new Error('the canvas expression found nothing');return createImageBitmap(el)}"""

BRIDGE = ("""<script>(function(){var P=window.parent;function E(x){return(0,eval)(x)}
""" + SVG_GRAB + """
window.addEventListener('message',async function(e){if(e.source!==P)return;var m=e.data||{};
if(m.cmd==='ready'){try{var ok=!!E(m.ready);P.postMessage({id:m.id,ok:ok},'*')}catch(err){P.postMessage({id:m.id,ok:false,error:String(err)},'*')}}
if(m.cmd==='frame'){try{var r=(new Function('t','return ('+m.draw+')'))(m.t);if(r&&r.then)await r;var b=await grab(E(m.canvas));P.postMessage({id:m.id,bmp:b},'*',[b])}catch(err){P.postMessage({id:m.id,error:String(err&&err.stack||err).slice(0,500)},'*')}}});
window.addEventListener('error',function(e){P.postMessage({pageError:String(e.message||e).slice(0,500)},'*')});
window.addEventListener('unhandledrejection',function(e){P.postMessage({pageError:String(e.reason&&e.reason.message||e.reason).slice(0,500)},'*')});
})();</script>""")


# The bridge's version is part of the signed path, so a changed bridge never meets a cached page.
_BRIDGE_V = hashlib.sha256(BRIDGE.encode()).hexdigest()[:8]


def _site_sig(rid: str) -> str:
    return hmac.new(_SITE_KEY, f"{rid}:{_BRIDGE_V}".encode(), hashlib.sha256).hexdigest()[:32]


@functools.lru_cache(maxsize=4)
def _site_zip(rid: str) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(GET(f"renders/{rid}/site.zip")))


def _with_bridge(html: bytes) -> bytes:
    low = html[:400].lower()
    at = html.find(b">") + 1 if low.lstrip().startswith(b"<!doctype") else 0
    return html[:at] + BRIDGE.encode() + html[at:]


@router.get("/draw-site/{rid}/{sig}/{path:path}")
def draw_site(rid: str, sig: str, path: str) -> Response:
    if not _UUID.fullmatch(rid) or not hmac.compare_digest(sig, _site_sig(rid)):
        raise HTTPException(status_code=404, detail="not found")
    if not path or path.endswith("/"):
        path += "index.html"
    if path.startswith("/") or ".." in path.split("/"):
        raise HTTPException(status_code=404, detail="not found")
    try:
        zf = _site_zip(rid)
        data = zf.read(path)
    except KeyError:
        raise HTTPException(status_code=404, detail="not found")
    except Exception as exc:
        log.warning("draw-site %s/%s: %s", rid, path, exc)
        raise HTTPException(status_code=404, detail="not found")
    ext = os.path.splitext(path)[1].lower()
    if ext == ".html":
        data = _with_bridge(data)
    return Response(data, media_type=_TYPES.get(ext, "application/octet-stream"),
                    headers={"Cache-Control": "private, max-age=3600", "Cross-Origin-Resource-Policy": "cross-origin"})


def _mux(video: bytes, audio: bytes) -> bytes:
    """The browser's silent video + the job's sound -> the finished MP4 (no re-encode)."""
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        v, a, o = os.path.join(d, "v.mp4"), os.path.join(d, "a.m4a"), os.path.join(d, "o.mp4")
        with open(v, "wb") as f:
            f.write(video)
        with open(a, "wb") as f:
            f.write(audio)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", v, "-i", a, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                        "-shortest", "-movflags", "+faststart", o], check=True, timeout=120)
        with open(o, "rb") as f:
            return f.read()


def _put_video(path: str, data: bytes) -> None:
    _gcs_bucket().blob(path).upload_from_string(data, content_type="video/mp4")


MUX: Callable = _mux
PUT_VIDEO: Callable = _put_video


@router.post("/account/{account_id}/projects/{project_id}/animate/{render_id}/drawn")
async def drawn(account_id: str, project_id: str, render_id: str, request: Request, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    if not _UUID.fullmatch(render_id):
        raise HTTPException(status_code=404, detail="render not found")
    with get_pool().connection() as conn, conn.cursor() as cur:
        _check_project(cur, account_id, project_id)
        cur.execute("SELECT status, user_id FROM renders WHERE render_id = %s AND project_id = %s", (render_id, project_id))
        row = cur.fetchone()
    if row is None or row[1] != uid:
        raise HTTPException(status_code=404, detail="render not found")
    if row[0] != "drawing":
        raise HTTPException(status_code=409, detail="this video isn't waiting to be drawn")
    video = await request.body()
    if len(video) < 10_000 or len(video) > MAX_DRAWN_BYTES:
        raise HTTPException(status_code=413, detail="the drawn video is empty or too big")
    import asyncio
    try:
        audio = await asyncio.to_thread(GET, f"renders/{render_id}/audio.m4a")
        final = await asyncio.to_thread(MUX, video, audio)
    except Exception as exc:
        log.error("drawn %s: mux failed: %s", render_id, exc)
        raise HTTPException(status_code=422, detail="couldn't add the sound to the drawn video")
    path = f"remixes/{uid}/animate/{render_id}.mp4"
    await asyncio.to_thread(PUT_VIDEO, path, final)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE renders SET status = 'done', step = 'Done', video_path = %s, finished_at = NOW()"
                        " WHERE render_id = %s AND status = 'drawing'"
                        " RETURNING render_id, status, step, video_path, error, created_at, finished_at", (path, render_id))
            out = cur.fetchone()
            cur.execute("UPDATE projects SET status = 'exported', updated_at = NOW() WHERE project_id = %s", (project_id,))
            cur.execute("SELECT draw FROM renders WHERE render_id = %s", (render_id,))
            draw = (cur.fetchone() or [None])[0]
            if isinstance(draw, str):
                draw = json.loads(draw)
            if out is not None and (draw or {}).get("library"):
                try:
                    cur.execute("SAVEPOINT lib")
                    promote_style(cur, render_id)
                    cur.execute("RELEASE SAVEPOINT lib")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT lib")
                    log.error("style update %s failed: %s", render_id, exc)
        conn.commit()
    return {"render": _render_out(out)}


# ── access admin (one-tap Approve) ───────────────────────────────────────────

@router.get("/animate/me")
def animate_me(uid: str = Depends(verify_id_token)) -> dict:
    """Whether this user may use their own skill, and whether they see the Access requests list."""
    with get_pool().connection() as conn, conn.cursor() as cur:
        return {"allowed": has_access(cur, uid), "admin": is_admin(cur, uid)}


def _need_admin(cur, uid: str) -> None:
    if not is_admin(cur, uid):
        raise HTTPException(status_code=403, detail="admins only")


@router.get("/admin/animate-access")
def list_access(uid: str = Depends(verify_id_token)) -> dict:
    with get_pool().connection() as conn, conn.cursor() as cur:
        _need_admin(cur, uid)
        cur.execute("SELECT who, note, created_at, COALESCE(is_admin, FALSE) FROM animate_access ORDER BY created_at DESC")
        allowed = [{"who": w, "note": n, "added_at": a.isoformat(), "admin": bool(ad)} for w, n, a, ad in cur.fetchall()]
    keys = {a["who"].lower() for a in allowed}
    seen, requests = set(), []
    for r in sorted(ACCESS_REQUESTS(), key=lambda r: r["asked_at"] or "", reverse=True):
        k = r["email"] or r["uid"]
        if not k or k in seen:
            continue
        seen.add(k)
        r["approved"] = bool((r["email"] and r["email"] in keys) or (r["uid"] and r["uid"].lower() in keys))
        requests.append(r)
    return {"requests": requests, "allowed": allowed}


class AccessBody(BaseModel):
    who: str
    note: str = ""


def _who(raw: str) -> str:
    w = (raw or "").strip()
    if "@" in w:
        w = w.lower()
    if not w or len(w) > 200 or any(c.isspace() for c in w):
        raise HTTPException(status_code=400, detail="give an email or a user id")
    return w


@router.post("/admin/animate-access")
def approve_access(body: AccessBody, uid: str = Depends(verify_id_token)) -> dict:
    who = _who(body.who)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            _need_admin(cur, uid)
            cur.execute("INSERT INTO animate_access (who, note) VALUES (%s, %s) ON CONFLICT (who) DO NOTHING", (who, body.note[:200]))
        conn.commit()
    log.info("animate access approved for %s by %s", who, uid)
    return {"who": who, "approved": True}


@router.delete("/admin/animate-access/{who}")
def revoke_access(who: str, uid: str = Depends(verify_id_token)) -> dict:
    who = _who(who)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            _need_admin(cur, uid)
            cur.execute("DELETE FROM animate_access WHERE (who = %s OR lower(who) = lower(%s)) AND NOT COALESCE(is_admin, FALSE)", (who, who))
        conn.commit()
    return {"who": who, "approved": False}

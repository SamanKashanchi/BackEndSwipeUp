"""Auto-posting for SwipeUp Animation through Upload-Post (migration 0048).

Users connect their own Instagram / TikTok / YouTube accounts on Upload-Post's
white-label connect page. Each SwipeUp user gets one Upload-Post profile,
named from their Firebase UID. Only finished Studio videos can be posted: a
Schedule post must carry a projectId, and the video URL comes from that
project's render on the server, never from the client.

GET    /posting/accounts                          which platforms are connected
POST   /posting/connect                           link to Upload-Post's connect page
POST   /posting/auto/{account_id}/{post_id}       post this Schedule post by itself
DELETE /posting/auto/{account_id}/{post_id}       stop it (only while still queued)

The queue (auto_posts) is drained by run_auto_posts, called from the 5-minute
cron in notifications.py. Results are written back onto the Firestore Schedule
doc: status 'posted' + postedAt, and an `uploadPost` map
{state, platforms, results, error, updatedAt} the app can show.

Needs the env var UPLOAD_POST_API_KEY on swipeup-api. Without it every
endpoint answers 503 and the cron job does nothing.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field

from auth import assert_account_owner, verify_id_token
from db import get_pool

log = logging.getLogger(__name__)
router = APIRouter()

API_BASE = "https://api.upload-post.com/api"
PLATFORMS = ("instagram", "tiktok", "youtube")
APP_URL = os.getenv("ANIMATE_APP_URL", "https://animate.getswipeup.com")
LOGO_URL = os.getenv("UPLOAD_POST_LOGO_URL", f"{APP_URL}/FrontEndIcon.png")
# Videos made in Studio are AI-generated, so TikTok gets the AI-content label.
TIKTOK_AIGC = True

SEND_BATCH = 20          # posts sent per cron run
POLL_BATCH = 40          # in-flight posts checked per cron run
GIVE_UP_AFTER = timedelta(hours=2)   # a post still "sending" after this is failed
MAX_ATTEMPTS = 3
FINAL_OK = {"completed"}
FINAL_BAD = {"failed", "cancelled", "canceled", "rejected", "withdrawn", "expired", "not_found"}


# ── Upload-Post client ────────────────────────────────────────────────────────

class UploadPostError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def api_key() -> str:
    return os.getenv("UPLOAD_POST_API_KEY", "").strip().strip('"')


def configured() -> bool:
    return bool(api_key())


def _call(method: str, path: str, *, json=None, data=None, params=None, headers=None, timeout=30) -> dict:
    key = api_key()
    if not key:
        raise UploadPostError("UPLOAD_POST_API_KEY is not set", 503)
    h = {"Authorization": f"Apikey {key}"}
    if headers:
        h.update(headers)
    try:
        r = httpx.request(method, f"{API_BASE}{path}", json=json, data=data, params=params,
                          headers=h, timeout=timeout)
    except httpx.HTTPError as exc:
        raise UploadPostError(f"Upload-Post unreachable: {type(exc).__name__}") from exc
    try:
        body = r.json()
    except ValueError:
        body = {"message": r.text[:300]}
    if r.status_code >= 400:
        msg = body.get("message") or body.get("error") or f"HTTP {r.status_code}"
        raise UploadPostError(str(msg)[:300], r.status_code)
    return body


def profile_name(uid: str) -> str:
    """One Upload-Post profile per SwipeUp user. Firebase UIDs are [A-Za-z0-9]."""
    return "su_" + re.sub(r"[^A-Za-z0-9]", "", uid)[:60]


def ensure_profile(uid: str) -> str:
    name = profile_name(uid)
    try:
        _call("POST", "/uploadposts/users", json={"username": name})
    except UploadPostError as exc:
        if exc.status_code != 409:   # 409 = already exists, which is fine
            raise
    return name


def connected_accounts(profile: dict | None) -> dict:
    """{platform: {"name", "avatar", "reconnect"}} for the platforms we use.
    An unconnected slot comes back as "" / null / {}."""
    accounts = (profile or {}).get("social_accounts") or {}
    out = {}
    for p in PLATFORMS:
        v = accounts.get(p)
        if not v or (isinstance(v, dict) and not v):
            continue
        if isinstance(v, dict):
            name = v.get("display_name") or v.get("username") or v.get("handle") or v.get("name") or ""
            avatar = v.get("social_images") or v.get("profile_picture") or v.get("avatar") or ""
            out[p] = {"name": str(name), "avatar": avatar if isinstance(avatar, str) else "",
                      "reconnect": v.get("reauth_required") is True}
        else:
            out[p] = {"name": str(v), "avatar": "", "reconnect": False}
    return out


def get_connected(uid: str) -> dict:
    try:
        body = _call("GET", f"/uploadposts/users/{profile_name(uid)}")
    except UploadPostError as exc:
        if exc.status_code == 404:
            return {}
        raise
    return connected_accounts(body.get("profile") or body)


# ── pure helpers (tested in test_posting.py) ─────────────────────────────────

def youtube_title(title: str | None, caption: str | None) -> str:
    """YouTube needs a title (max 100 chars). Use the hook line, else the
    caption's first line."""
    t = (title or "").strip() or ((caption or "").strip().splitlines() or [""])[0].strip()
    t = t or "New video"
    return t if len(t) <= 100 else t[:97].rstrip() + "..."


def pick_platforms(wanted, connected: dict) -> list[str]:
    """The doc's channels that we support and the user has connected (and that
    don't need a reconnect), in a stable order."""
    want = {str(w).lower() for w in (wanted or [])}
    return [p for p in PLATFORMS if p in want and p in connected and not connected[p].get("reconnect")]


def upload_form(*, video_url: str, user: str, platforms: list[str], title: str | None,
                caption: str | None) -> list[tuple[str, str]]:
    """Form fields for POST /upload (multipart, repeated platform[] keys)."""
    caption = (caption or "").strip()
    form: list[tuple[str, str]] = [("video", video_url), ("user", user), ("async_upload", "true")]
    for p in platforms:
        form.append(("platform[]", p))
    # `title` is the caption on Instagram/TikTok; YouTube has its own title field.
    form.append(("title", caption or youtube_title(title, caption)))
    if "youtube" in platforms:
        form.append(("youtube_title", youtube_title(title, caption)))
        form.append(("youtube_description", caption))
        form.append(("privacyStatus", "public"))
    if "tiktok" in platforms and TIKTOK_AIGC:
        form.append(("is_aigc", "true"))
    return form


def read_outcome(body: dict) -> tuple[str, list[dict], str | None]:
    """Turn a GET /uploadposts/status answer into (state, results, error).
    state: 'sending' | 'posted' | 'failed'. A 'completed' upload where every
    platform failed counts as failed; partly failed counts as posted (the
    results say which)."""
    st = str(body.get("status") or (body.get("data") or {}).get("status") or "").lower()
    raw = body.get("results")
    if raw is None:
        raw = (body.get("data") or {}).get("results") or (body.get("data") or {}).get("platforms")
    results = []
    if isinstance(raw, dict):
        raw = [dict(v, platform=k) if isinstance(v, dict) else {"platform": k, "success": bool(v)}
               for k, v in raw.items()]
    for r in raw or []:
        if not isinstance(r, dict):
            continue
        ok = r.get("success")
        if ok is None:
            ok = not r.get("error") and str(r.get("status", "")).lower() not in FINAL_BAD
        results.append({
            "platform": r.get("platform") or r.get("name") or "",
            "success": bool(ok),
            "url": r.get("post_url") or r.get("url") or "",
            "error": (str(r.get("error") or r.get("message") or "")[:300]) if not ok else "",
        })
    if st in FINAL_OK:
        if results and not any(r["success"] for r in results):
            return "failed", results, "; ".join(f"{r['platform']}: {r['error']}" for r in results)[:500]
        return "posted", results, None
    if st in FINAL_BAD or st == "retryable":
        err = body.get("error") or body.get("message") or st
        return "failed", results, str(err)[:500]
    return "sending", results, None


# ── Firestore + project lookups ───────────────────────────────────────────────

def _post_ref(uid: str, account_id: str, post_id: str):
    from firebase_admin import firestore as fb_firestore
    return (fb_firestore.client().collection("users").document(uid).collection("Accounts")
            .document(account_id).collection("Schedule").document(post_id))


def _write_doc(uid: str, account_id: str, post_id: str, fields: dict) -> None:
    try:
        _post_ref(uid, account_id, post_id).set(fields, merge=True)
    except Exception:  # the queue row is the source of truth; never crash the cron
        log.exception("could not update Schedule doc %s/%s", account_id, post_id)


def _project_video(cur, project_id: str, account_id: str) -> str | None:
    """The finished video of a project on this account, or None."""
    cur.execute(
        "SELECT (SELECT COALESCE(r.edited_path, r.video_path) FROM renders r"
        "         WHERE r.project_id = p.project_id AND r.status = 'done' AND r.video_path IS NOT NULL"
        "         ORDER BY r.created_at DESC LIMIT 1)"
        "  FROM projects p WHERE p.project_id = %s AND p.account_id = %s",
        (project_id, account_id),
    )
    row = cur.fetchone()
    if not row or not row[0]:
        return None
    from animate import _video_url
    return _video_url(row[0])


_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _require_configured() -> None:
    if not configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "auto-posting is not set up yet")


def _upstream(exc: UploadPostError) -> HTTPException:
    log.warning("Upload-Post error %s: %s", exc.status_code, exc)
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "the posting service did not answer, try again")


# ── endpoints ─────────────────────────────────────────────────────────────────

@router.get("/posting/accounts")
def accounts(uid: str = Depends(verify_id_token)) -> dict:
    if not configured():
        return {"configured": False, "accounts": {}}
    try:
        return {"configured": True, "accounts": get_connected(uid)}
    except UploadPostError as exc:
        raise _upstream(exc)


class ConnectBody(BaseModel):
    platforms: list[str] = Field(default_factory=lambda: list(PLATFORMS), max_length=3)
    return_path: str = Field(default="/Schedule", max_length=200)


@router.post("/posting/connect")
def connect(body: ConnectBody, uid: str = Depends(verify_id_token)) -> dict:
    _require_configured()
    platforms = [p for p in PLATFORMS if p in {x.lower() for x in body.platforms}] or list(PLATFORMS)
    path = body.return_path if body.return_path.startswith("/") and not body.return_path.startswith("//") else "/Schedule"
    try:
        name = ensure_profile(uid)
        jwt = _call("POST", "/uploadposts/users/generate-jwt", json={
            "username": name,
            "redirect_url": f"{APP_URL}{path}",
            "redirect_button_text": "Back to SwipeUp",
            "logo_image": LOGO_URL,
            "platforms": platforms,
            "connect_title": "Connect your channels",
            "connect_description": "SwipeUp posts the videos you finish in Studio to these accounts, at the times you pick.",
            "connect_theme": "dark",
            "show_calendar": False,
        })
    except UploadPostError as exc:
        raise _upstream(exc)
    url = jwt.get("access_url") or jwt.get("connection_url") or jwt.get("url")
    if not url:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "the posting service gave no link")
    return {"url": url}


@router.post("/posting/auto/{account_id}/{post_id}")
def queue_post(account_id: str, post_id: str, uid: str = Depends(verify_id_token)) -> dict:
    """Make a Schedule post publish itself at its time. Re-calling it after the
    user edits the post updates the queue row (time, channels)."""
    _require_configured()
    assert_account_owner(account_id, uid)
    snap = _post_ref(uid, account_id, post_id).get()
    if not snap.exists:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "post not found")
    doc = snap.to_dict() or {}
    if doc.get("status") == "posted":
        raise HTTPException(status.HTTP_409_CONFLICT, "already posted")
    project_id = str(doc.get("projectId") or "")
    if not _UUID.fullmatch(project_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "only videos made in Studio can post automatically")
    scheduled_at = doc.get("scheduledAt")
    if not isinstance(scheduled_at, datetime):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "pick a time first")
    try:
        connected = get_connected(uid)
    except UploadPostError as exc:
        raise _upstream(exc)
    platforms = pick_platforms(doc.get("channels"), connected)
    if not platforms:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "connect the channel first")
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            if not _project_video(cur, project_id, account_id):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "this video isn't finished yet")
            cur.execute(
                "INSERT INTO auto_posts (user_id, account_id, post_id, project_id, platforms, scheduled_at)"
                " VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (account_id, post_id) DO UPDATE SET"
                "   platforms = EXCLUDED.platforms, scheduled_at = EXCLUDED.scheduled_at,"
                "   project_id = EXCLUDED.project_id, error = NULL, updated_at = NOW(),"
                "   status = CASE WHEN auto_posts.status IN ('sending', 'posted') THEN auto_posts.status ELSE 'queued' END,"
                "   attempts = CASE WHEN auto_posts.status IN ('sending', 'posted') THEN auto_posts.attempts ELSE 0 END"
                " RETURNING status",
                (uid, account_id, post_id, project_id, platforms, scheduled_at),
            )
            row_status = cur.fetchone()[0]
        conn.commit()
    state = "queued" if row_status == "queued" else row_status
    _write_doc(uid, account_id, post_id, {
        "autoPost": True,
        "uploadPost": {"state": state, "platforms": platforms, "error": None,
                       "updatedAt": datetime.now(timezone.utc)},
    })
    return {"state": state, "platforms": platforms, "scheduled_at": scheduled_at.isoformat()}


@router.delete("/posting/auto/{account_id}/{post_id}", status_code=204)
def cancel_post(account_id: str, post_id: str, uid: str = Depends(verify_id_token)) -> Response:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auto_posts SET status = 'cancelled', updated_at = NOW()"
                " WHERE account_id = %s AND post_id = %s AND user_id = %s AND status IN ('queued', 'failed')"
                " RETURNING 1", (account_id, post_id, uid))
            done = cur.fetchone() is not None
            if not done:
                cur.execute("SELECT status FROM auto_posts WHERE account_id = %s AND post_id = %s AND user_id = %s",
                            (account_id, post_id, uid))
                row = cur.fetchone()
                if row and row[0] in ("sending", "posted"):
                    raise HTTPException(status.HTTP_409_CONFLICT, "it is already being posted")
        conn.commit()
    _write_doc(uid, account_id, post_id, {"autoPost": False, "uploadPost": None})
    return Response(status_code=204)


# ── cron job ─────────────────────────────────────────────────────────────────

def _send_due(cur, now: datetime) -> int:
    cur.execute(
        "SELECT id, user_id, account_id, post_id, project_id, platforms, scheduled_at, attempts"
        "  FROM auto_posts WHERE status = 'queued' AND scheduled_at <= %s"
        " ORDER BY scheduled_at LIMIT %s FOR UPDATE SKIP LOCKED", (now, SEND_BATCH))
    sent = 0
    for row_id, uid, account_id, post_id, project_id, platforms, scheduled_at, attempts in cur.fetchall():
        snap = _post_ref(uid, account_id, post_id).get()
        doc = snap.to_dict() if snap.exists else None
        if not doc or doc.get("status") == "posted" or not doc.get("autoPost"):
            cur.execute("UPDATE auto_posts SET status = 'cancelled', updated_at = NOW() WHERE id = %s", (row_id,))
            continue
        doc_at = doc.get("scheduledAt")
        if isinstance(doc_at, datetime) and doc_at > now + timedelta(minutes=1):
            # the user moved it later without telling us; follow the doc
            cur.execute("UPDATE auto_posts SET scheduled_at = %s, updated_at = NOW() WHERE id = %s", (doc_at, row_id))
            continue
        video_url = _project_video(cur, str(project_id), account_id)
        if not video_url:
            cur.execute("UPDATE auto_posts SET status = 'failed', error = %s, updated_at = NOW() WHERE id = %s",
                        ("video not found", row_id))
            _write_doc(uid, account_id, post_id, {"uploadPost": {
                "state": "failed", "platforms": list(platforms), "error": "The video could not be found.",
                "updatedAt": now}})
            continue
        form = upload_form(video_url=video_url, user=profile_name(uid), platforms=list(platforms),
                           title=doc.get("title"), caption=doc.get("caption"))
        try:
            body = _call("POST", "/upload", data=form, timeout=120,
                         headers={"Idempotency-Key": f"swipeup-{row_id}-{attempts}"})
        except UploadPostError as exc:
            attempts += 1
            final = attempts >= MAX_ATTEMPTS or (exc.status_code is not None and 400 <= exc.status_code < 500
                                                 and exc.status_code != 429)
            cur.execute("UPDATE auto_posts SET status = %s, attempts = %s, error = %s, updated_at = NOW()"
                        " WHERE id = %s", ("failed" if final else "queued", attempts, str(exc), row_id))
            if final:
                _write_doc(uid, account_id, post_id, {"uploadPost": {
                    "state": "failed", "platforms": list(platforms), "error": str(exc), "updatedAt": now}})
            continue
        request_id = body.get("request_id") or body.get("job_id")
        state, results, err = read_outcome(body) if not request_id else ("sending", [], None)
        new_status = {"sending": "sending", "posted": "posted", "failed": "failed"}[state]
        cur.execute(
            "UPDATE auto_posts SET status = %s, request_id = %s, attempts = attempts + 1, sent_at = %s,"
            " results = %s::jsonb, error = %s, finished_at = CASE WHEN %s <> 'sending' THEN %s END,"
            " updated_at = NOW() WHERE id = %s",
            (new_status, request_id, now, _json(results), err, new_status, now, row_id))
        _apply_result(uid, account_id, post_id, list(platforms), state, results, err, now)
        sent += 1
    return sent


def _poll_sending(cur, now: datetime) -> int:
    cur.execute(
        "SELECT id, user_id, account_id, post_id, platforms, request_id, sent_at FROM auto_posts"
        " WHERE status = 'sending' ORDER BY sent_at LIMIT %s FOR UPDATE SKIP LOCKED", (POLL_BATCH,))
    done = 0
    for row_id, uid, account_id, post_id, platforms, request_id, sent_at in cur.fetchall():
        try:
            body = _call("GET", "/uploadposts/status", params={"request_id": request_id})
            state, results, err = read_outcome(body)
        except UploadPostError as exc:
            state, results, err = "sending", [], str(exc)
        if state == "sending" and sent_at and now - sent_at > GIVE_UP_AFTER:
            state, err = "failed", err or "the posting service never finished"
        if state == "sending":
            continue
        cur.execute("UPDATE auto_posts SET status = %s, results = %s::jsonb, error = %s, finished_at = %s,"
                    " updated_at = NOW() WHERE id = %s", (state, _json(results), err, now, row_id))
        _apply_result(uid, account_id, post_id, list(platforms), state, results, err, now)
        done += 1
    return done


def _apply_result(uid, account_id, post_id, platforms, state, results, err, now) -> None:
    fields = {"uploadPost": {"state": state, "platforms": platforms, "results": results,
                             "error": err, "updatedAt": now}}
    if state == "posted":
        fields.update({"status": "posted", "postedAt": now})
    _write_doc(uid, account_id, post_id, fields)


def _json(v) -> str:
    import json
    return json.dumps(v or [])


def run_auto_posts(now: datetime) -> dict:
    """Cron job: send what is due, then check what is in flight."""
    if not configured():
        return {"skipped": "not configured"}
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            sent = _send_due(cur, now)
        conn.commit()
        with conn.cursor() as cur:
            finished = _poll_sending(cur, now)
        conn.commit()
    return {"sent": sent, "finished": finished}

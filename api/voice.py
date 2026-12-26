"""Studio → Voiceover (SwipeUp Animation, step 2 of 6). Migration 0039.

The script's beats are voiced ONE LINE PER BEAT, so a Redo on one line only
pays for that line. Audio comes from ElevenLabs (text-to-speech with
timestamps), is stored in Cloud Storage and streamed back through this API.

The voices in the app are OUR presets (table voice_presets: "Calm Narrator"
…), each mapped to a provider voice id. Changing which ElevenLabs voice sits
behind a preset is one UPDATE, no deploy. Switching provider later = one more
function next to _elevenlabs_tts.

Library voices: users can also search ElevenLabs' public Voice Library. A
picked one becomes a voice_presets row (voice_id lib_<id>, groups {library})
so lines, saved voice and previews work unchanged. Library rows are left out
of the public preset list; /voice/options?account_id= adds the ones that
channel uses. Voices with owner-set custom rates are hidden (they cost more).

A skill can name its voice (see skill_voices). animate.py calls
select_skill_voice when a channel gets a style, so that voice is found in the
Voice Library and saved for the channel: the app then opens with it picked.

GET  /voice/options                                  presets, speed range,
                                                     suggested preset per script feeling
GET  /voice/preview/{voice_id}.mp3                   the voice reading PREVIEW_LINE (made once)
GET  /voice/library?search=&gender=&page=            search ElevenLabs' public Voice Library
POST /voice/library/pick                             turn a library voice into a preset row
                                                     ("lib_<provider id>", groups {library})
GET  /account/{id}/voice                             the channel's saved voice + speed
PUT  /account/{id}/voice                             save it {voice_id, speed}
GET  /account/{id}/projects/{pid}/voiceover          lines: ready / stale / missing
POST /account/{id}/projects/{pid}/voiceover          generate {voice_id, speed, beats?, style?}
GET  /account/{id}/projects/{pid}/voiceover/{n}.mp3  one line's audio

Costs are capped per user per day (VOICE_DAILY_CHARS, counted in
voice_generations) and per hour (VOICE_LINES_PER_HOUR).

Env: ELEVENLABS_API_KEY (routes that generate return 503 without it),
VOICE_MODEL ("standard", default eleven_multilingual_v2), VOICE_EXPRESSIVE_MODEL
("expressive", default eleven_v4), VOICE_BUCKET (default
reel-swipe-app.firebasestorage.app).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Callable

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from auth import assert_account_owner, verify_id_token
from db import get_pool

log = logging.getLogger("swipeup.voice")
router = APIRouter()

MODEL = os.getenv("VOICE_MODEL", "eleven_multilingual_v2")          # "standard"
EXPRESSIVE_MODEL = os.getenv("VOICE_EXPRESSIVE_MODEL", "eleven_v4")  # "expressive"
# The user picks one in the Voiceover step. Expressive (Eleven v4) acts out
# emotion from an [audio tag] in front of each line (from the script's
# feeling), but has no speed setting and no previous/next text, so speed is
# applied by us afterwards (ffmpeg atempo) and the word timings are scaled.
MODELS = {"standard": MODEL, "expressive": EXPRESSIVE_MODEL}
STYLES = [
    {"id": "standard", "name": "Standard", "description": "Steady, clear narration"},
    {"id": "expressive", "name": "Expressive", "description": "Acts out the script's feeling (Eleven v4)"},
]
# Script feeling (script.EMOTIONS ids) → the tag put in front of every line.
EMOTION_TAGS = {
    "surprised": "curious",
    "moved": "softly",
    "inspired": "warmly",
    "amused": "playful",
    "excited": "excited",
    "outraged": "frustrated",
}


def _expressive(model: str) -> bool:
    return (model or "").startswith(("eleven_v3", "eleven_v4"))


def _model(style: str | None) -> str:
    return MODELS.get(style or "standard", MODEL)


def _style_of(model: str | None) -> str:
    return "expressive" if _expressive(model or "") else "standard"
BUCKET = os.getenv("VOICE_BUCKET", "reel-swipe-app.firebasestorage.app")
DAILY_CHARS = int(os.getenv("VOICE_DAILY_CHARS", "20000"))      # ~20 min of audio
LINES_PER_HOUR = int(os.getenv("VOICE_LINES_PER_HOUR", "120"))
SPEED_MIN, SPEED_MAX = 0.7, 1.2                                 # ElevenLabs voice_settings.speed
MAX_LINE_CHARS = 1500
ELEVEN = "https://api.elevenlabs.io"

# Which preset fits the script's feeling (script.EMOTIONS ids).
SUGGEST_BY_EMOTION = {
    "surprised": "bright_explainer",
    "moved": "calm_narrator",
    "inspired": "deep_storyteller",
    "amused": "energetic_host",
    "excited": "energetic_host",
    "outraged": "deep_storyteller",
}
DEFAULT_VOICE = "calm_narrator"

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class VoiceError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


# ── ElevenLabs ───────────────────────────────────────────────────────────────

def _key() -> str:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        raise VoiceError(503, "voiceover is not configured yet (ELEVENLABS_API_KEY missing)")
    return key


# ElevenLabs puts the real reason in detail.status; 401 covers more than a bad
# key (used-up credits, a missing key permission, a flagged account).
_ELEVEN_REASONS = {
    "quota_exceeded": (402, "out of voice credits (ElevenLabs quota used up)"),
    "invalid_api_key": (503, "voice service key rejected (invalid key)"),
    "missing_permissions": (503, "voice key lacks a needed permission"),
    "detected_unusual_activity": (503, "ElevenLabs flagged the account (unusual activity)"),
    "voice_not_found": (400, "this voice is not available on ElevenLabs"),
    "payment_required": (402, "ElevenLabs plan needs payment"),
}


def _eleven_error(r) -> "VoiceError":
    status = ""
    try:
        d = r.json().get("detail")
        if isinstance(d, dict):
            status = str(d.get("status") or d.get("code") or "")
    except ValueError:
        pass
    log.error("elevenlabs %s %s: %s", r.status_code, status, r.text[:300])
    if status in _ELEVEN_REASONS:
        code, msg = _ELEVEN_REASONS[status]
        return VoiceError(code, msg)
    if r.status_code == 429:
        return VoiceError(429, "voice service is busy, try again in a minute")
    if r.status_code in (401, 403):
        return VoiceError(503, f"voice service refused the request ({status or r.status_code})")
    return VoiceError(502, f"voice generation failed ({status or r.status_code})")


def _tag_prefix(emotion: str) -> str:
    tag = EMOTION_TAGS.get(emotion or "")
    return f"[{tag}] " if tag else ""


def _strip_prefix(align: dict, prefix: str) -> dict:
    """Drop the audio tag from the timings, so captions only see the script text."""
    chars = align.get("characters") or []
    n = len(prefix)
    if not n or "".join(chars[:n]) != prefix:
        return align
    return {k: (v[n:] if isinstance(v, list) and len(v) == len(chars) else v) for k, v in align.items()}


def _scale_timings(align: dict, speed: float) -> dict:
    return {k: ([round(t / speed, 3) for t in v] if k.endswith("_seconds") and isinstance(v, list) else v)
            for k, v in align.items()}


def _atempo(audio: bytes, speed: float) -> bytes:
    """Speed an mp3 up/down without changing pitch."""
    import subprocess
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "mp3", "-i", "pipe:0",
         "-filter:a", f"atempo={speed:.2f}", "-b:a", "128k", "-f", "mp3", "pipe:1"],
        input=audio, capture_output=True, timeout=60,
    )
    if p.returncode != 0 or not p.stdout:
        log.error("atempo failed: %s", p.stderr[:300])
        raise VoiceError(502, "could not change the voice speed")
    return p.stdout


def _elevenlabs_tts(provider_voice_id: str, text: str, speed: float,
                    previous_text: str = "", next_text: str = "",
                    model: str | None = None, emotion: str = "") -> dict:
    """One line → {audio: bytes, duration: float, alignment: dict}."""
    model = model or MODEL
    expressive = _expressive(model)
    prefix = _tag_prefix(emotion) if expressive else ""
    settings = {"stability": 0.5, "similarity_boost": 0.75}
    if not expressive:
        settings["speed"] = speed
    body = {"text": prefix + text, "model_id": model, "voice_settings": settings}
    # Keeps the tone flowing across separately generated lines (not on v3/v4).
    if not expressive:
        if previous_text:
            body["previous_text"] = previous_text
        if next_text:
            body["next_text"] = next_text
    t0 = time.monotonic()
    try:
        r = httpx.post(
            f"{ELEVEN}/v1/text-to-speech/{provider_voice_id}/with-timestamps",
            params={"output_format": "mp3_44100_128"},
            headers={"xi-api-key": _key()},
            json=body, timeout=60,
        )
    except httpx.HTTPError as exc:
        log.warning("elevenlabs connection error: %s", exc)
        raise VoiceError(502, "voice service unreachable, try again")
    if r.status_code >= 400:
        raise _eleven_error(r)
    data = r.json()
    align = _strip_prefix(data.get("alignment") or {}, prefix)
    audio = base64.b64decode(data["audio_base64"])
    if expressive and abs(speed - 1.0) > 0.001:
        audio = _atempo(audio, speed)
        align = _scale_timings(align, speed)
    ends = align.get("character_end_times_seconds") or []
    log.info("elevenlabs %s %s chars=%d %.1fs", model, provider_voice_id, len(text), time.monotonic() - t0)
    return {"audio": audio, "duration": float(ends[-1]) if ends else None, "alignment": align or None}


# Every voice reads the SAME line in "Choose a voice", so users compare like
# for like. Made once per provider voice (~60 chars), kept in storage.
PREVIEW_LINE = "Why does one late text ruin your whole night? Here's what your brain is really doing."
_preview_lock = threading.Lock()


# ── Storage (Cloud Storage, private; streamed by this API) ───────────────────

_bucket = None


def _gcs_bucket():
    global _bucket
    if _bucket is None:
        from google.cloud import storage
        _bucket = storage.Client().bucket(BUCKET)
    return _bucket


def _gcs_put(path: str, data: bytes) -> None:
    _gcs_bucket().blob(path).upload_from_string(data, content_type="audio/mpeg")


def _gcs_get(path: str) -> bytes:
    return _gcs_bucket().blob(path).download_as_bytes()


def _gcs_delete(path: str) -> None:
    try:
        _gcs_bucket().blob(path).delete()
    except Exception as exc:  # best effort: an orphan file costs nothing much
        log.info("voice: could not delete %s: %s", path, exc)


# Swapped out in tests.
TTS: Callable = _elevenlabs_tts
PUT: Callable = _gcs_put
GET: Callable = _gcs_get
DELETE: Callable = _gcs_delete


# ── Helpers ──────────────────────────────────────────────────────────────────

def _check_pid(project_id: str) -> None:
    if not _UUID.fullmatch(project_id or ""):
        raise HTTPException(status_code=404, detail="project not found")


def _presets(cur, only_ready: bool = True) -> list[dict]:
    cur.execute(
        "SELECT voice_id, name, description, gender, groups, provider, provider_voice_id"
        "  FROM voice_presets WHERE active ORDER BY sort, voice_id"
    )
    out = [{"voice_id": r[0], "name": r[1], "description": r[2], "gender": r[3], "groups": list(r[4] or []),
            "provider": r[5], "provider_voice_id": r[6]} for r in cur.fetchall()]
    return [p for p in out if p["provider_voice_id"]] if only_ready else out


def _preset(cur, voice_id: str) -> dict:
    for p in _presets(cur):
        if p["voice_id"] == voice_id:
            return p
    raise HTTPException(status_code=400, detail="unknown voice")


def _speed(v: float) -> float:
    return round(min(SPEED_MAX, max(SPEED_MIN, float(v))), 2)


def _load_project(cur, account_id: str, project_id: str) -> tuple[str, list[dict], str | None]:
    """→ (status, beats, emotion). 404 if the project or its script is missing."""
    cur.execute(
        "SELECT p.status, s.beats, s.emotion FROM projects p LEFT JOIN scripts s ON s.project_id = p.project_id"
        " WHERE p.project_id = %s AND p.account_id = %s",
        (project_id, account_id),
    )
    r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="project not found")
    if not r[1]:
        raise HTTPException(status_code=409, detail="write the script first")
    return r[0], [{"label": b.get("label", ""), "text": (b.get("text") or "").strip()} for b in r[1]], r[2]


def _lines(cur, project_id: str) -> dict[int, dict]:
    cur.execute(
        "SELECT beat_index, text, voice_id, speed, duration_sec, created_at, storage_path, model"
        "  FROM voiceover_lines WHERE project_id = %s",
        (project_id,),
    )
    return {r[0]: {"text": r[1], "voice_id": r[2], "speed": float(r[3]), "duration": r[4],
                   "created_at": r[5], "storage_path": r[6], "style": _style_of(r[7])} for r in cur.fetchall()}


def _saved_voice(cur, account_id: str) -> dict | None:
    cur.execute("SELECT voice_id, speed FROM account_voices WHERE account_id = %s", (account_id,))
    r = cur.fetchone()
    return {"voice_id": r[0], "speed": float(r[1])} if r else None


def _save_voice(cur, account_id: str, voice_id: str, speed: float = 1.0) -> None:
    cur.execute(
        "INSERT INTO account_voices (account_id, voice_id, speed) VALUES (%s, %s, %s)"
        " ON CONFLICT (account_id) DO UPDATE SET voice_id = EXCLUDED.voice_id,"
        "  speed = EXCLUDED.speed, updated_at = NOW()",
        (account_id, voice_id, _speed(speed)),
    )


def _voiceover_out(cur, account_id: str, project_id: str) -> dict:
    status, beats, emotion = _load_project(cur, account_id, project_id)
    have = _lines(cur, project_id)
    lines = []
    for i, b in enumerate(beats):
        h = have.get(i)
        lines.append({
            "beat_index": i, "label": b["label"], "text": b["text"],
            "ready": h is not None,
            # the script line changed after this take was made → needs a redo
            "stale": h is not None and h["text"] != b["text"],
            "duration": h["duration"] if h else None,
            "voice_id": h["voice_id"] if h else None,
            "speed": h["speed"] if h else None,
            "style": h["style"] if h else None,
            "version": h["created_at"].isoformat() if h else None,
        })
    ready = [ln for ln in lines if ln["ready"]]
    return {
        "project_id": project_id, "status": status, "emotion": emotion,
        "lines": lines,
        "complete": len(ready) == len(lines) and not any(ln["stale"] for ln in lines),
        "duration": round(sum(ln["duration"] or 0 for ln in ready), 1),
        "saved_voice": _saved_voice(cur, account_id),
        "suggested_voice": SUGGEST_BY_EMOTION.get(emotion or "", DEFAULT_VOICE),
    }


def _check_caps(cur, uid: str, chars: int) -> None:
    cur.execute(
        "SELECT COALESCE(SUM(chars) FILTER (WHERE created_at > NOW() - INTERVAL '1 day'), 0),"
        "       COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '1 hour')"
        "  FROM voice_generations WHERE user_id = %s AND created_at > NOW() - INTERVAL '1 day'",
        (uid,),
    )
    used, lines_hour = cur.fetchone()
    if used + chars > DAILY_CHARS:
        raise HTTPException(status_code=429, detail="daily voiceover limit reached, try again tomorrow")
    if lines_hour >= LINES_PER_HOUR:
        raise HTTPException(status_code=429, detail="too many voiceover takes this hour, try again later")


LIBRARY_GROUP = "library"
_search_hits: dict[str, list[float]] = {}
SEARCHES_PER_MIN = 30


def _account_library_ids(cur, account_id: str) -> set[str]:
    """Library voices this channel uses: its saved voice and voices of its lines."""
    cur.execute(
        "SELECT voice_id FROM account_voices WHERE account_id = %s AND voice_id LIKE 'lib\\_%%'"
        " UNION SELECT DISTINCT l.voice_id FROM voiceover_lines l JOIN projects p ON p.project_id = l.project_id"
        "  WHERE p.account_id = %s AND l.voice_id LIKE 'lib\\_%%'",
        (account_id, account_id),
    )
    return {r[0] for r in cur.fetchall()}


def _library_desc(v: dict) -> str:
    parts = [v.get("descriptive"), v.get("accent"), v.get("gender")]
    out = " · ".join(str(x).replace("_", " ").strip() for x in parts if x and str(x).strip())
    return out[:80]


# ── Routes ───────────────────────────────────────────────────────────────────

@router.get("/voice/options")
def voice_options(account_id: str | None = None, uid: str = Depends(verify_id_token)) -> dict:
    if account_id:
        assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            presets = _presets(cur)
            mine = _account_library_ids(cur, account_id) if account_id else set()
    voices = []
    for p in presets:
        if LIBRARY_GROUP in p["groups"] and p["voice_id"] not in mine:
            continue
        voices.append({k: p[k] for k in ("voice_id", "name", "description", "gender", "groups")}
                      | {"preview": f"/voice/preview/{p['voice_id']}.mp3"})
    return {
        "voices": voices,
        "groups": [{"id": "calm", "name": "Calm"}, {"id": "energetic", "name": "Energetic"},
                   {"id": "deep", "name": "Deep"}, {"id": "storyteller", "name": "Storyteller"}],
        "speed": {"min": SPEED_MIN, "max": SPEED_MAX, "default": 1.0},
        "styles": STYLES,
        "default_style": "standard",
        "suggest_by_emotion": SUGGEST_BY_EMOTION,
        "default_voice": DEFAULT_VOICE,
        "configured": bool(os.getenv("ELEVENLABS_API_KEY", "").strip()),
    }


@router.get("/account/{account_id}/voice")
def get_account_voice(account_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            return {"voice": _saved_voice(cur, account_id)}


class VoiceBody(BaseModel):
    voice_id: str = Field(..., min_length=1, max_length=60)
    speed: float = Field(1.0, ge=SPEED_MIN, le=SPEED_MAX)


@router.put("/account/{account_id}/voice")
def put_account_voice(account_id: str, body: VoiceBody, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            _preset(cur, body.voice_id)
            _save_voice(cur, account_id, body.voice_id, body.speed)
            out = _saved_voice(cur, account_id)
        conn.commit()
    return {"voice": out}


@router.get("/account/{account_id}/projects/{project_id}/voiceover")
def get_voiceover(account_id: str, project_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    _check_pid(project_id)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            return _voiceover_out(cur, account_id, project_id)


class GenerateBody(BaseModel):
    voice_id: str = Field(..., min_length=1, max_length=60)
    speed: float = Field(1.0, ge=SPEED_MIN, le=SPEED_MAX)
    # Which beats to (re)make. Empty = every line that is missing, stale, or
    # was made with another voice/speed.
    beats: list[int] = Field(default_factory=list, max_length=10)
    style: str = Field("standard", pattern="^(standard|expressive)$")


@router.post("/account/{account_id}/projects/{project_id}/voiceover")
def generate_voiceover(account_id: str, project_id: str, body: GenerateBody,
                       uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    _check_pid(project_id)
    speed = _speed(body.speed)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            preset = _preset(cur, body.voice_id)
            _, beats, _ = _load_project(cur, account_id, project_id)
            have = _lines(cur, project_id)
            if body.beats:
                todo = sorted({i for i in body.beats if 0 <= i < len(beats)})
            else:
                todo = [i for i, b in enumerate(beats)
                        if i not in have or have[i]["text"] != b["text"]
                        or have[i]["voice_id"] != body.voice_id or abs(have[i]["speed"] - speed) > 0.001
                        or have[i]["style"] != body.style]
            todo = [i for i in todo if beats[i]["text"]]
            if any(len(beats[i]["text"]) > MAX_LINE_CHARS for i in todo):
                raise HTTPException(status_code=400, detail="a script line is too long to voice")
            _check_caps(cur, uid, sum(len(beats[i]["text"]) for i in todo))
        conn.commit()

    record_lines(account_id, project_id, uid, preset, body.voice_id, speed, beats, todo, style=body.style)
    with get_pool().connection() as conn, conn.cursor() as cur:
        out = _voiceover_out(cur, account_id, project_id)
    return out


def record_lines(account_id: str, project_id: str, uid: str, preset: dict, voice_id: str, speed: float,
                 beats: list[dict], todo: list[int], delete_old: bool = True, style: str | None = None) -> int:
    """Voice beats[i] for i in todo and store them as the project's lines.
    delete_old=False keeps the replaced mp3s (Studio: an earlier version may still use them).
    style None = keep the style the project's lines already use (Studio edits)."""
    with get_pool().connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT emotion FROM scripts WHERE project_id = %s", (project_id,))
        r = cur.fetchone()
        emotion = (r[0] if r else "") or ""
        if style is None:
            cur.execute("SELECT model FROM voiceover_lines WHERE project_id = %s ORDER BY created_at DESC LIMIT 1",
                        (project_id,))
            m = cur.fetchone()
            style = _style_of(m[0] if m else None)
    model = _model(style)
    extra = {"model": model, "emotion": emotion} if _expressive(model) else {}
    # No DB connection is held while ElevenLabs works.
    made = 0
    for i in todo:
        text = beats[i]["text"]
        try:
            res = TTS(preset["provider_voice_id"], text, speed,
                      previous_text=beats[i - 1]["text"] if i > 0 else "",
                      next_text=beats[i + 1]["text"] if i + 1 < len(beats) else "", **extra)
        except VoiceError as exc:
            if made:  # keep what was made; the app shows which lines are still missing
                log.warning("voiceover %s: stopped after %d lines: %s", project_id, made, exc.detail)
                break
            raise HTTPException(status_code=exc.status, detail=exc.detail)
        path = f"voiceovers/{account_id}/{project_id}/{i}-{uuid.uuid4().hex[:12]}.mp3"
        try:
            PUT(path, res["audio"])
        except Exception as exc:
            log.error("voiceover %s: storage upload failed: %s", project_id, exc)
            raise HTTPException(status_code=502, detail="could not store the voiceover")
        with get_pool().connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO voice_generations (user_id, account_id, project_id, beat_index, voice_id, model, chars)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (uid, account_id, project_id, i, voice_id, model, len(text)),
            )
            cur.execute("SELECT storage_path FROM voiceover_lines WHERE project_id = %s AND beat_index = %s",
                        (project_id, i))
            old = cur.fetchone()
            cur.execute(
                "INSERT INTO voiceover_lines (project_id, beat_index, text, voice_id, speed, model,"
                "  storage_path, duration_sec, alignment)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)"
                " ON CONFLICT (project_id, beat_index) DO UPDATE SET text = EXCLUDED.text,"
                "  voice_id = EXCLUDED.voice_id, speed = EXCLUDED.speed, model = EXCLUDED.model,"
                "  storage_path = EXCLUDED.storage_path, duration_sec = EXCLUDED.duration_sec,"
                "  alignment = EXCLUDED.alignment, created_at = NOW()",
                (project_id, i, text, voice_id, speed, model, path, res["duration"],
                 _json(res["alignment"])),
            )
            # The project is now on the Voiceover step.
            cur.execute(
                "UPDATE projects SET status = CASE WHEN status = 'script' THEN 'voice' ELSE status END,"
                "  updated_at = NOW() WHERE project_id = %s",
                (project_id,),
            )
            conn.commit()
        if old and old[0] != path and delete_old:
            DELETE(old[0])
        made += 1
    log.info("voiceover %s: made %d of %d lines (voice=%s speed=%s model=%s)", project_id, made, len(todo), voice_id, speed, model)
    return made


def _json(v) -> str | None:
    return json.dumps(v) if v is not None else None


@router.get("/account/{account_id}/projects/{project_id}/voiceover/{beat_index}.mp3")
def voiceover_audio(account_id: str, project_id: str, beat_index: int,
                    uid: str = Depends(verify_id_token)) -> Response:
    assert_account_owner(account_id, uid)
    _check_pid(project_id)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT l.storage_path FROM voiceover_lines l JOIN projects p ON p.project_id = l.project_id"
                " WHERE l.project_id = %s AND p.account_id = %s AND l.beat_index = %s",
                (project_id, account_id, beat_index),
            )
            r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="no voiceover for this line yet")
    try:
        data = GET(r[0])
    except Exception as exc:
        log.error("voiceover audio %s: %s", r[0], exc)
        raise HTTPException(status_code=502, detail="could not load the voiceover")
    # A redo replaces the take behind this same URL, so the browser must not
    # keep an old copy (it played the previous speed/style after a redo).
    return Response(content=data, media_type="audio/mpeg", headers={"Cache-Control": "private, no-store"})


@router.get("/voice/preview/{voice_id}.mp3")
def voice_preview(voice_id: str, uid: str = Depends(verify_id_token)) -> Response:
    """The same sample line in this voice. Generated on first request, then stored."""
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            preset = _preset(cur, voice_id)
    path = f"voice-previews/{preset['provider']}-{preset['provider_voice_id']}.mp3"
    headers = {"Cache-Control": "private, max-age=86400"}
    try:
        return Response(content=GET(path), media_type="audio/mpeg", headers=headers)
    except Exception:
        pass  # not made yet
    with _preview_lock:  # one generation at a time per instance
        try:
            return Response(content=GET(path), media_type="audio/mpeg", headers=headers)
        except Exception:
            pass
        try:
            res = TTS(preset["provider_voice_id"], PREVIEW_LINE, 1.0)
        except VoiceError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail)
        try:
            PUT(path, res["audio"])
        except Exception as exc:
            log.error("voice preview %s: storage upload failed: %s", voice_id, exc)
            raise HTTPException(status_code=502, detail="could not store the voiceover")
        with get_pool().connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO voice_generations (user_id, account_id, voice_id, model, chars)"
                " VALUES (%s, %s, %s, %s, %s)",
                (uid, "_preview", voice_id, MODEL, len(PREVIEW_LINE)),
            )
            conn.commit()
    log.info("voice preview %s made", voice_id)
    return Response(content=res["audio"], media_type="audio/mpeg", headers=headers)


# ── Voice Library (ElevenLabs public voices) ─────────────────────────────────

def _library_search(params: dict) -> dict:
    try:
        r = httpx.get(f"{ELEVEN}/v1/shared-voices", params=params, headers={"xi-api-key": _key()}, timeout=20)
    except httpx.HTTPError as exc:
        log.warning("elevenlabs library search error: %s", exc)
        raise VoiceError(502, "voice library unreachable, try again")
    if r.status_code >= 400:
        raise _eleven_error(r)
    return r.json()


def _library_add(public_owner_id: str, provider_voice_id: str, name: str) -> str | None:
    """Add a library voice to our ElevenLabs account (needs Voices: Write on the
    key). Returns the voice id to use, or None if adding failed."""
    try:
        r = httpx.post(f"{ELEVEN}/v1/voices/add/{public_owner_id}/{provider_voice_id}",
                       headers={"xi-api-key": _key()}, json={"new_name": name[:60]}, timeout=20)
    except (httpx.HTTPError, VoiceError) as exc:
        log.warning("elevenlabs library add %s failed: %s", provider_voice_id, exc)
        return None
    if r.status_code >= 400:
        log.warning("elevenlabs library add %s: %s %s", provider_voice_id, r.status_code, r.text[:300])
        return None
    return (r.json() or {}).get("voice_id") or provider_voice_id


LIBRARY_ADD: Callable = _library_add
LIBRARY_SEARCH: Callable = _library_search


def _library_voices(data: dict) -> list[dict]:
    voices = []
    for v in data.get("voices") or []:
        # Owner-set prices cost more than our plan credits: hide them.
        if v.get("fiat_rate") is not None or float(v.get("rate") or 1) > 1:
            continue
        if not v.get("voice_id") or not v.get("public_owner_id"):
            continue
        voices.append({
            "provider_voice_id": v["voice_id"], "public_owner_id": v["public_owner_id"],
            "name": (v.get("name") or "Voice")[:40], "description": _library_desc(v),
            "gender": v.get("gender") or "", "age": v.get("age") or "", "accent": v.get("accent") or "",
            "use_case": (v.get("use_case") or "").replace("_", " "), "language": v.get("language") or "",
            "preview_url": v.get("preview_url"), "uses": v.get("cloned_by_count") or 0,
        })
    return voices


@router.get("/voice/library")
def voice_library(search: str = "", gender: str = "", page: int = 0,
                  uid: str = Depends(verify_id_token)) -> dict:
    now = time.monotonic()
    hits = [t for t in _search_hits.get(uid, []) if now - t < 60]
    if len(hits) >= SEARCHES_PER_MIN:
        raise HTTPException(status_code=429, detail="too many searches, wait a minute")
    _search_hits[uid] = hits + [now]
    params: dict = {"page_size": 20, "page": max(0, min(int(page), 50)), "include_custom_rates": "false"}
    if search.strip():
        params["search"] = search.strip()[:80]
    if gender in ("male", "female", "neutral"):
        params["gender"] = gender
    try:
        data = LIBRARY_SEARCH(params)
    except VoiceError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)
    return {"voices": _library_voices(data), "has_more": bool(data.get("has_more")), "page": params["page"]}


class LibraryPick(BaseModel):
    provider_voice_id: str = Field(..., pattern=r"^[A-Za-z0-9]{10,40}$")
    public_owner_id: str = Field(..., pattern=r"^[A-Za-z0-9]{10,80}$")
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field("", max_length=200)
    gender: str = Field("", max_length=20)


@router.post("/voice/library/pick")
def voice_library_pick(body: LibraryPick, uid: str = Depends(verify_id_token)) -> dict:
    p = _pick_library_voice(body)
    return {"voice": {k: p[k] for k in ("voice_id", "name", "description", "gender", "groups")}
            | {"preview": f"/voice/preview/{p['voice_id']}.mp3"}}


def _pick_library_voice(body: LibraryPick) -> dict:
    """The preset row of a library voice, made (and added to our account) if new."""
    voice_id = f"lib_{body.provider_voice_id}"
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM voice_presets WHERE voice_id = %s", (voice_id,))
            exists = cur.fetchone() is not None
    if not exists:
        provider_id = LIBRARY_ADD(body.public_owner_id, body.provider_voice_id, body.name) or body.provider_voice_id
        with get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO voice_presets (voice_id, name, description, gender, groups, provider,"
                    "  provider_voice_id, sort, active)"
                    " VALUES (%s, %s, %s, %s, %s, 'elevenlabs', %s, 1000, TRUE)"
                    " ON CONFLICT (voice_id) DO NOTHING",
                    (voice_id, body.name.strip()[:40], body.description.strip()[:80],
                     body.gender.strip()[:20], [LIBRARY_GROUP], provider_id),
                )
            conn.commit()
        log.info("library voice %s picked (provider id %s)", voice_id, provider_id)
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            return _preset(cur, voice_id)


# ── The voice a skill asks for ───────────────────────────────────────────────

_ID = r"[A-Za-z0-9]{20,21}(?![A-Za-z0-9_-])"
# voice_id = "…", "voiceId": "…", ELEVENLABS_VOICE_ID=…, voice: …, /text-to-speech/…, ?voiceId=…
_VOICE_ID = re.compile(r"(?:voice(?:[ _-]?id)?[\"'`*]*\s*[:=][\s\"'`*]*|text-to-speech/)(" + _ID + ")", re.I)
# "ElevenLabs voice: Denzel", "Voice: Denzel (ElevenLabs)", on one line
_VOICE_NAME = re.compile(r"(?i:voice(?:[ _-]?name)?)[\"'`*]*\s*[:=][\s\"'`*]*([A-Z][\w .'-]{1,38}[\w.])")


def skill_voices(meta: dict, texts: list[str]) -> list[str]:
    """The ElevenLabs voices a skill names (ids or names), best first: SKILL.md
    frontmatter (voice / voice_id / elevenlabs_voice[_id]), then its files in the
    order given: ids anywhere, names only on a line that says ElevenLabs."""
    found: list[str] = []
    for k in ("elevenlabs_voice_id", "elevenlabs_voice", "voice_id", "voice"):
        v = re.sub(r"\(?\beleven\s?labs\b\)?\s*:?", "", meta.get(k) or "", flags=re.I).strip(" \"'")
        hit = re.search(r"(?<![A-Za-z0-9_-])" + _ID, v)
        if v:
            found.append(hit.group(0) if hit else v[:60])
    for t in texts:
        # a real id mixes letters and digits; "voice: storytellerstoryteller" does not
        found += [i for i in _VOICE_ID.findall(t) if re.search(r"\d", i) and re.search(r"[A-Za-z]", i)]
        for ln in t.splitlines():
            if re.search(r"eleven\s?labs", ln, re.I) and not _VOICE_ID.search(ln):
                found += [n.strip() for n in _VOICE_NAME.findall(ln) if not re.match(r"eleven\s?labs$|.*\b" + _ID, n.strip(), re.I)]
    return list(dict.fromkeys(found))[:3]


def _voice_name(provider_voice_id: str) -> str:
    """The name behind an id, "" if ElevenLabs does not show it to us."""
    try:
        r = httpx.get(f"{ELEVEN}/v1/voices/{provider_voice_id}", headers={"xi-api-key": _key()}, timeout=20)
    except httpx.HTTPError:
        return ""
    return (r.json() or {}).get("name") or "" if r.status_code < 400 else ""


VOICE_NAME: Callable = _voice_name


def _find_in_library(wanted: str) -> dict | None:
    """The public library voice with exactly this id, or this name ("Denzel" also
    fits "Denzel - Deep and warm"; the most used one wins). Never a near miss."""
    def search(q: str) -> list[dict]:
        return _library_voices(LIBRARY_SEARCH({"page_size": 100, "page": 0, "include_custom_rates": "false", "search": q[:80]}))
    if re.fullmatch(_ID, wanted) and re.search(r"\d", wanted):
        hits = [v for v in search(wanted) if v["provider_voice_id"] == wanted]
        # ElevenLabs does not document that the search matches ids, so ask for the name too
        if not hits and (name := VOICE_NAME(wanted)):
            hits = [v for v in search(name) if v["provider_voice_id"] == wanted]
    else:
        w = wanted.lower()
        hits = [v for v in search(wanted) if re.fullmatch(re.escape(w) + r"(\s*[-–—|,:(].*)?", v["name"].lower())]
    return max(hits, key=lambda v: v["uses"], default=None)


def select_skill_voice(account_id: str, wanted: list[str]) -> dict | None:
    """Save the first voice a skill names that we can use as the channel's voice.
    → {wanted, voice} (voice None: not found, the channel keeps its voice), None
    if the skill names none. Never raises: a style must upload without it."""
    if not wanted:
        return None
    try:
        for w in wanted:
            with get_pool().connection() as conn, conn.cursor() as cur:
                have = next((p for p in _presets(cur) if w in (p["provider_voice_id"], p["voice_id"].removeprefix("lib_"))
                             or w.lower() == p["name"].lower()), None)
            if have is None:
                hit = _find_in_library(w)
                if hit is None:
                    continue
                have = _pick_library_voice(LibraryPick(**{k: hit[k] for k in LibraryPick.model_fields}))
            with get_pool().connection() as conn:
                with conn.cursor() as cur:
                    _save_voice(cur, account_id, have["voice_id"])
                conn.commit()
            log.info("skill voice %s -> %s for %s", w, have["voice_id"], account_id)
            return {"wanted": w, "voice": {"voice_id": have["voice_id"], "name": have["name"]}}
        log.info("skill voice not found: %s", wanted)
    except Exception as exc:
        log.warning("skill voice %s: %s: %s", wanted, type(exc).__name__, exc)
    return {"wanted": wanted[0], "voice": None}

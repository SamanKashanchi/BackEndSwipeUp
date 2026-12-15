"""Script step for SwipeUp Animation: Start -> Feel -> Hook -> Structure.

GET  /script/options     emotions, hook types, structures (one source of truth)
POST /script/source      a saved Reel: its caption/metrics + topic + the feeling it gave
POST /script/hooks       3 hooks for (topic, emotion) + the structure that fits best
POST /script/build       the 5-beat script (beat 1 = the picked hook)
POST /script/beat        rewrite one beat ("Redo")
POST /script/hook-check  is an edited hook too slow? returns a warning + a fix

POST /account/{id}/scripts      save a finished script (Postgres `scripts`, 0036)
GET  /account/{id}/scripts      a channel's scripts, newest first
GET  /account/{id}/scripts/{sid} one script
DELETE /account/{id}/scripts/{sid} delete one script

The AI calls are stateless: the app sends the "brief" (saved Reel or own idea,
plus the niche) each time and we look up the Reel and the niche's top posts
in Postgres. Only the save route writes.

The AI is Claude via the Anthropic API (ANTHROPIC_API_KEY env var on Cloud
Run). Without the key every AI route answers 503.

Transcripts: ContentEngine transcribes each NEW video with Whisper during the
scrape (videos.transcript). Older videos have none (no backfill), so for them a
saved Reel is described to Claude by its caption, hashtags and numbers only.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Callable, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import assert_account_owner, verify_id_token
from db import get_pool

log = logging.getLogger("swipeup.script")

router = APIRouter()

MODEL = os.getenv("SCRIPT_MODEL", "claude-opus-5-5")
WORDS_PER_SEC = 70 / 30  # ~2.3 spoken words per second
MIN_LEN, MAX_LEN = 15, 180
LONG_WARN_SEC = 75

# ── Options ──────────────────────────────────────────────────────────────────

EMOTIONS = [
    {"id": "surprised", "name": "Surprised", "line": "Wait, what? I never knew that.", "color": "#38BDF8",
     "hooks": ["secret_reveal", "question", "contrarian"]},
    {"id": "moved", "name": "Moved", "line": "That is so me. I feel seen.", "color": "#F472B6",
     "hooks": ["personal_experience", "problem", "question"]},
    {"id": "inspired", "name": "Inspired", "line": "I want to do that too.", "color": "#A78BFA",
     "hooks": ["case_study", "secret_reveal", "education"]},
    {"id": "amused", "name": "Amused", "line": "Haha, that is too real.", "color": "#FACC15",
     "hooks": ["personal_experience", "comparison", "list"]},
    {"id": "excited", "name": "Excited", "line": "I have to try this now.", "color": "#4ADE80",
     "hooks": ["list", "education", "case_study"]},
    {"id": "outraged", "name": "Outraged", "line": "Not fair. Everyone should hear this.", "color": "#F87171",
     "hooks": ["contrarian", "problem", "comparison"]},
]

HOOK_TYPES = [
    {"id": "secret_reveal", "name": "Secret reveal", "def": "Tease a hidden insight"},
    {"id": "question", "name": "Question", "def": "Ask what they wonder"},
    {"id": "contrarian", "name": "Contrarian", "def": "Flip a common belief"},
    {"id": "personal_experience", "name": "Personal experience", "def": "Start from a moment they know"},
    {"id": "problem", "name": "Problem", "def": "Name the pain right away"},
    {"id": "case_study", "name": "Case study", "def": "One real example, then the lesson"},
    {"id": "education", "name": "Education", "def": "Promise a clear lesson"},
    {"id": "comparison", "name": "Comparison", "def": "This vs that"},
    {"id": "list", "name": "List", "def": "Promise a number of points"},
]

STRUCTURES = [
    {"id": "breakdown", "name": "Breakdown", "line": "Explain why",
     "beats": ["Hook", "Context shock", "How it works", "Why it matters", "Outro"]},
    {"id": "problem_solver", "name": "Problem solver", "line": "Pain, then the fix",
     "beats": ["Hook", "The pain", "Why it happens", "The fix", "Outro"]},
    {"id": "listicle", "name": "Listicle", "line": "3 quick points",
     "beats": ["Hook", "Point 1", "Point 2", "Point 3", "Outro"]},
    {"id": "story", "name": "Story", "line": "Character goes through it",
     "beats": ["Hook", "Setup", "Struggle", "Turn", "Lesson"]},
]

EMOTION_BY_ID = {e["id"]: e for e in EMOTIONS}
HOOK_BY_ID = {h["id"]: h for h in HOOK_TYPES}
STRUCTURE_BY_ID = {s["id"]: s for s in STRUCTURES}

EmotionId = Literal["surprised", "moved", "inspired", "amused", "excited", "outraged"]
HookTypeId = Literal["secret_reveal", "question", "contrarian", "personal_experience", "problem",
                     "case_study", "education", "comparison", "list"]
StructureId = Literal["breakdown", "problem_solver", "listicle", "story"]

# Models a request may ask for (used by the Studio model comparison page).
# $ per million tokens (input, output). Unset = MODEL.
ModelId = Literal["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}


@router.get("/script/options")
def script_options(uid: str = Depends(verify_id_token)) -> dict:
    return {
        "emotions": EMOTIONS,
        "hook_types": HOOK_TYPES,
        "structures": STRUCTURES,
        "length": {"min": MIN_LEN, "max": MAX_LEN, "default": 30, "long_warn": LONG_WARN_SEC,
                   "words_per_sec": WORDS_PER_SEC},
    }


# ── Request bodies ───────────────────────────────────────────────────────────

class Brief(BaseModel):
    """Where the script starts. Sent with every call."""
    account_id: str = Field(..., min_length=1, max_length=200)
    source: Literal["reel", "idea"]
    video_id: str | None = Field(default=None, max_length=200)
    idea: str | None = Field(default=None, max_length=500)
    niche_id: str | None = Field(default=None, max_length=100)
    niche_name: str | None = Field(default=None, max_length=100)  # typed-in niche


class SourceBody(BaseModel):
    account_id: str = Field(..., min_length=1, max_length=200)
    video_id: str = Field(..., min_length=1, max_length=200)
    model: ModelId | None = None


class HooksBody(BaseModel):
    brief: Brief
    emotion: EmotionId
    hook_type: HookTypeId | None = None  # one extra type picked from "Other hook types"
    exclude: list[str] = Field(default_factory=list, max_length=30)  # lines already shown
    model: ModelId | None = None


class HookPick(BaseModel):
    type: HookTypeId
    line: str = Field(..., min_length=1, max_length=300)


class BuildBody(BaseModel):
    brief: Brief
    emotion: EmotionId
    hook: HookPick
    structure: StructureId
    length_sec: int = Field(30, ge=MIN_LEN, le=MAX_LEN)
    model: ModelId | None = None


class Beat(BaseModel):
    label: str = Field(..., max_length=60)
    text: str = Field(..., max_length=2000)


class BeatBody(BaseModel):
    brief: Brief
    emotion: EmotionId
    structure: StructureId
    length_sec: int = Field(30, ge=MIN_LEN, le=MAX_LEN)
    beats: list[Beat] = Field(..., min_length=5, max_length=5)
    index: int = Field(..., ge=0, le=4)
    instruction: str | None = Field(default=None, max_length=300)
    model: ModelId | None = None


class HookCheckBody(BaseModel):
    brief: Brief
    emotion: EmotionId
    line: str = Field(..., min_length=1, max_length=300)
    model: ModelId | None = None


# ── Claude output shapes ─────────────────────────────────────────────────────

class SourceOut(BaseModel):
    topic: str
    original_emotion: EmotionId
    pattern: str


class HookOut(BaseModel):
    type: HookTypeId
    line: str


class HooksOut(BaseModel):
    hooks: list[HookOut]
    recommended_structure: StructureId
    structure_reason: str


class BuildOut(BaseModel):
    beats: list[str]


class BeatOut(BaseModel):
    text: str


class HookCheckOut(BaseModel):
    slow: bool
    warning: str
    fixed_line: str


# ── Claude call ──────────────────────────────────────────────────────────────

# The script-writing skill (script_skill/): SKILL.md is the system prompt, and
# the sections of feelings.md, hooks.md and structures.md that apply to a call
# are added to that call's prompt. Edit the craft there, not here.

SKILL_DIR = Path(__file__).parent / "script_skill"


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:].lstrip()
    return text


def _sections(text: str) -> dict[str, str]:
    """`## <id>` sections of a reference file, keyed by id."""
    out: dict[str, str] = {}
    for block in re.split(r"(?m)^## ", text)[1:]:
        key, _, body = block.partition("\n")
        out[key.strip()] = body.strip()
    return out


SYSTEM = _strip_frontmatter((SKILL_DIR / "SKILL.md").read_text(encoding="utf-8"))
FEELING_GUIDE = _sections((SKILL_DIR / "feelings.md").read_text(encoding="utf-8"))
HOOK_GUIDE = _sections((SKILL_DIR / "hooks.md").read_text(encoding="utf-8"))
STRUCTURE_GUIDE = _sections((SKILL_DIR / "structures.md").read_text(encoding="utf-8"))


def feeling_guide(emotion: str) -> str:
    e = EMOTION_BY_ID[emotion]
    return f"<feeling_guide name=\"{e['name']}\">\n{FEELING_GUIDE.get(emotion, '')}\n</feeling_guide>"


def hook_guide(types: list[str]) -> str:
    parts = [f"### {HOOK_BY_ID[t]['name']} ({t})\n{HOOK_GUIDE.get(t, '')}" for t in types]
    return "<hook_guide>\n" + "\n\n".join(parts) + "\n</hook_guide>"


def structure_guide(structure: str) -> str:
    st = STRUCTURE_BY_ID[structure]
    return f"<structure_guide name=\"{st['name']}\">\n{STRUCTURE_GUIDE.get(structure, '')}\n</structure_guide>"


class ScriptAIError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


_client = None


def _anthropic_client():
    global _client
    if _client is None:
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise ScriptAIError(503, "script AI is not configured (ANTHROPIC_API_KEY missing)")
        import anthropic
        _client = anthropic.Anthropic(max_retries=2, timeout=90)
    return _client


def _claude(prompt: str, out_type, effort: str = "low", max_tokens: int = 4000, model: str | None = None):
    """One structured Claude call. Returns an instance of out_type."""
    import anthropic

    client = _anthropic_client()
    t0 = time.monotonic()
    try:
        resp = client.messages.parse(
            model=model or MODEL,
            max_tokens=max_tokens,
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": effort},
            output_format=out_type,
        )
    except anthropic.RateLimitError:
        raise ScriptAIError(429, "AI is busy, try again in a minute")
    except anthropic.APIStatusError as exc:
        log.warning("claude status error %s: %s", exc.status_code, exc.message)
        raise ScriptAIError(502, "AI request failed")
    except anthropic.APIConnectionError as exc:
        log.warning("claude connection error: %s", exc)
        raise ScriptAIError(502, "AI request failed")

    used = model or MODEL
    secs = time.monotonic() - t0
    log.info("claude %s %s effort=%s %.1fs in=%s out=%s stop=%s", used, out_type.__name__, effort,
             secs, resp.usage.input_tokens, resp.usage.output_tokens, resp.stop_reason)
    p_in, p_out = PRICES.get(used, (0.0, 0.0))
    _usage.last = {
        "model": used, "seconds": round(secs, 1),
        "input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
        "cost_usd": round((resp.usage.input_tokens * p_in + resp.usage.output_tokens * p_out) / 1e6, 4),
    }
    if resp.stop_reason == "refusal":
        raise ScriptAIError(422, "AI declined this topic, try another idea")
    if resp.parsed_output is None:
        raise ScriptAIError(502, "AI returned an unusable answer, try again")
    return resp.parsed_output


# Swapped out in tests.
CLAUDE: Callable = _claude

# Usage of the last Claude call on this thread (FastAPI runs sync routes in a
# thread pool, one request per thread at a time).
_usage = threading.local()


def _ai() -> dict | None:
    return getattr(_usage, "last", None)


def _call(prompt: str, out_type, **kw):
    _usage.last = None
    try:
        return CLAUDE(prompt, out_type, **kw)
    except ScriptAIError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail)


# ── Simple per-user limit (Claude costs money) ───────────────────────────────

RATE_LIMIT_PER_HOUR = int(os.getenv("SCRIPT_RATE_LIMIT_PER_HOUR", "120"))
_calls: dict[str, deque] = defaultdict(deque)
_calls_lock = threading.Lock()


def _rate_limit(uid: str) -> None:
    now = time.time()
    with _calls_lock:
        q = _calls[uid]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= RATE_LIMIT_PER_HOUR:
            raise HTTPException(status_code=429, detail="too many script requests, try again later")
        q.append(now)


# ── Context from Postgres ────────────────────────────────────────────────────

def _clean(text: str | None, limit: int = 1200) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s[:limit]


def _fetch_video(cur, video_id: str) -> dict | None:
    cur.execute(
        "SELECT v.video_id, v.platform, v.caption, v.hashtags, v.transcript, v.views, v.likes,"
        "       v.comments, v.video_duration, v.display_url, c.handle"
        "  FROM videos v LEFT JOIN creators c ON c.creator_id = v.creator_id"
        " WHERE v.video_id = %s",
        (video_id,),
    )
    r = cur.fetchone()
    if r is None:
        return None
    return {
        "video_id": r[0], "platform": r[1], "caption": r[2] or "", "hashtags": list(r[3] or []),
        "transcript": r[4] or "", "views": int(r[5] or 0), "likes": int(r[6] or 0),
        "comments": int(r[7] or 0), "duration": float(r[8]) if r[8] is not None else None,
        "thumbnail": r[9], "handle": r[10],
    }


def _niche_examples(cur, niche_id: str | None, limit: int = 8) -> tuple[str | None, list[str]]:
    """The niche's name and the captions of its creators' most-viewed posts."""
    if not niche_id:
        return None, []
    cur.execute("SELECT name FROM preset_niches WHERE niche_id = %s AND active", (niche_id,))
    row = cur.fetchone()
    if row is None:
        return None, []
    cur.execute(
        "SELECT v.caption, v.views FROM preset_niche_creators pnc"
        "  JOIN videos v ON v.creator_id = pnc.creator_id"
        " WHERE pnc.niche_id = %s AND v.caption IS NOT NULL AND length(v.caption) > 10"
        " ORDER BY v.views DESC NULLS LAST LIMIT %s",
        (niche_id, limit),
    )
    examples = [f"{_clean(c, 200)} ({int(v or 0):,} views)" for c, v in cur.fetchall()]
    return row[0], examples


def _context(brief: Brief) -> dict:
    """Everything Claude needs about where this script starts."""
    if brief.source == "reel" and not brief.video_id:
        raise HTTPException(status_code=400, detail="video_id is required for a saved Reel")
    if brief.source == "idea" and not (brief.idea or "").strip():
        raise HTTPException(status_code=400, detail="idea is required")

    video = None
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            if brief.source == "reel":
                video = _fetch_video(cur, brief.video_id)
                if video is None:
                    raise HTTPException(status_code=404, detail="saved Reel not found")
            niche_name, examples = _niche_examples(cur, brief.niche_id)
    if not niche_name and brief.niche_name:
        niche_name = _clean(brief.niche_name, 100)
    return {"video": video, "idea": _clean(brief.idea, 500), "niche": niche_name, "examples": examples}


def _brief_text(ctx: dict) -> str:
    parts = []
    v = ctx["video"]
    if v:
        said = f"\nWhat is said in it: {_clean(v['transcript'], 3000)}" if v["transcript"] else ""
        parts.append(
            "<reel>\n"
            f"Saved Reel by @{v['handle'] or 'unknown'} on {v['platform']}, "
            f"{v['views']:,} views, {v['likes']:,} likes, "
            f"{round(v['duration']) if v['duration'] else '?'} sec.\n"
            f"Caption: {_clean(v['caption'])}\n"
            f"Hashtags: {' '.join('#' + h for h in v['hashtags'][:15])}{said}\n"
            "</reel>\n"
            "The new video remakes this Reel's idea and feel with all-new words."
        )
    else:
        parts.append(f"The creator's own idea for the video: {ctx['idea']}")
    if ctx["niche"]:
        parts.append(f"Niche: {ctx['niche']}")
    if ctx["examples"]:
        parts.append(
            "<examples>\nCaptions of the most-viewed posts in this niche (style reference only):\n- "
            + "\n- ".join(ctx["examples"]) + "\n</examples>"
        )
    return "\n\n".join(parts)


def _hook_list() -> str:
    return "\n".join(f"- {h['id']}: {h['name']} ({h['def']})" for h in HOOK_TYPES)


# ── Similarity ───────────────────────────────────────────────────────────────

def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def different_pct(script: str, original: str) -> int | None:
    """How different the script's words are from the original (0-100).

    Word-level SequenceMatcher ratio. None when there is no original text."""
    a, b = _words(script), _words(original)
    if not a or not b:
        return None
    ratio = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    return max(0, min(100, round((1 - ratio) * 100)))


def _original_text(ctx: dict) -> str:
    v = ctx["video"]
    if not v:
        return ""
    return v["transcript"] or v["caption"]


def target_words(length_sec: int) -> int:
    return max(20, round(length_sec * WORDS_PER_SEC))


# ── Routes ───────────────────────────────────────────────────────────────────

@router.post("/script/source")
def script_source(body: SourceBody, uid: str = Depends(verify_id_token)) -> dict:
    """Read a saved Reel: what it is about and which feeling it gave viewers."""
    assert_account_owner(body.account_id, uid)
    _rate_limit(uid)
    brief = Brief(account_id=body.account_id, source="reel", video_id=body.video_id)
    ctx = _context(brief)
    v = ctx["video"]
    emotions = ", ".join(f"{e['id']} ({e['line']})" for e in EMOTIONS)
    out: SourceOut = _call(
        f"{_brief_text(ctx)}\n\n"
        "Describe this Reel for the creator who wants to remake it:\n"
        "- topic: what it is about, in under 12 words.\n"
        f"- original_emotion: the feeling it most likely gave viewers, one of: {emotions}.\n"
        "- pattern: one sentence on why it worked (its angle or format), without quoting it.",
        SourceOut,
        model=body.model,
    )
    return {
        "video": {k: v[k] for k in ("video_id", "platform", "handle", "caption", "views", "duration", "thumbnail")},
        "has_transcript": bool(v["transcript"]),
        "topic": out.topic,
        "original_emotion": out.original_emotion,
        "pattern": out.pattern,
        "ai": _ai(),
    }


@router.post("/script/hooks")
def script_hooks(body: HooksBody, uid: str = Depends(verify_id_token)) -> dict:
    """3 hook lines for the picked feeling, plus the structure that fits best."""
    assert_account_owner(body.brief.account_id, uid)
    _rate_limit(uid)
    ctx = _context(body.brief)
    emo = EMOTION_BY_ID[body.emotion]
    types = [body.hook_type] if body.hook_type else emo["hooks"]
    want = ", ".join(types)
    avoid = ""
    if body.exclude:
        avoid = "\nDo not repeat or closely paraphrase these lines:\n- " + "\n- ".join(
            _clean(x, 300) for x in body.exclude[-15:])
    structures = "\n".join(f"- {s['id']}: {s['name']} ({s['line']})" for s in STRUCTURES)
    out: HooksOut = _call(
        f"{_brief_text(ctx)}\n\n"
        f"Viewers should feel: {emo['name']} (\"{emo['line']}\").\n"
        f"{feeling_guide(body.emotion)}\n"
        f"Hook types:\n{_hook_list()}\n"
        f"{hook_guide(list(dict.fromkeys(types)))}\n\n"
        f"Write exactly 3 hook lines, one of each of these types, in this order: {want}"
        f"{' (3 different lines of that type)' if body.hook_type else ''}.\n"
        "Each hook is the first spoken line of the video: max 15 words, under 3 seconds, "
        "written for this topic and this feeling, following its hook guide. "
        "Each must be specific (a number, name, moment or claim) and open a question the viewer needs answered."
        f"{avoid}\n\n"
        f"Also pick the structure that fits this video best:\n{structures}\n"
        "and give the reason in under 10 words.",
        HooksOut,
        model=body.model,
    )
    hooks = [{"type": h.type, "line": h.line.strip()} for h in out.hooks if h.line.strip()][:3]
    if len(hooks) < 3:
        raise HTTPException(status_code=502, detail="AI returned too few hooks, try again")
    return {
        "hooks": hooks,
        "recommended_structure": out.recommended_structure,
        "structure_reason": out.structure_reason,
        "ai": _ai(),
    }


def _labels(structure: str) -> list[str]:
    return STRUCTURE_BY_ID[structure]["beats"]


@router.post("/script/build")
def script_build(body: BuildBody, uid: str = Depends(verify_id_token)) -> dict:
    """Write the full 5-beat script. Beat 1 is the picked hook, word for word."""
    assert_account_owner(body.brief.account_id, uid)
    _rate_limit(uid)
    ctx = _context(body.brief)
    emo = EMOTION_BY_ID[body.emotion]
    st = STRUCTURE_BY_ID[body.structure]
    labels = st["beats"]
    words = target_words(body.length_sec)
    out: BuildOut = _call(
        f"{_brief_text(ctx)}\n\n"
        f"Viewers should feel: {emo['name']} (\"{emo['line']}\").\n"
        f"{feeling_guide(body.emotion)}\n"
        f"Structure: {st['name']} ({st['line']}). Beats in order: {', '.join(labels)}.\n"
        f"{structure_guide(body.structure)}\n"
        f"The video is {body.length_sec} seconds long, so the whole script is about {words} words "
        "spoken at a calm pace.\n"
        f"Beat 1 ({labels[0]}) is already written and must stay exactly: \"{body.hook.line}\"\n\n"
        "Return `beats`: exactly 5 strings, one per beat in order, beat 1 being the hook above. "
        "Each beat is what the voiceover says, nothing else. Follow the structure guide beat by beat, "
        "make every line drawable, keep a question open until the last beat, put the strongest "
        "material in beat 4, and let the last beat pay off the hook. Before answering, check the "
        "draft against the retention killers and fix any you find.",
        BuildOut,
        effort="medium",
        model=body.model,
    )
    texts = [t.strip() for t in out.beats]
    if len(texts) != 5 or not all(texts[1:]):
        raise HTTPException(status_code=502, detail="AI returned a broken script, try again")
    texts[0] = body.hook.line.strip()
    beats = [{"label": labels[i], "text": texts[i]} for i in range(5)]
    return {**_script_result(beats, ctx, body.length_sec), "ai": _ai()}


def _script_result(beats: list[dict], ctx: dict, length_sec: int) -> dict:
    full = " ".join(b["text"] for b in beats)
    n = len(_words(full))
    return {
        "beats": beats,
        "word_count": n,
        "est_seconds": round(n / WORDS_PER_SEC),
        "target_words": target_words(length_sec),
        "different_pct": different_pct(full, _original_text(ctx)),
    }


@router.post("/script/beat")
def script_beat(body: BeatBody, uid: str = Depends(verify_id_token)) -> dict:
    """Rewrite one beat, keeping the rest of the script as it is."""
    assert_account_owner(body.brief.account_id, uid)
    _rate_limit(uid)
    ctx = _context(body.brief)
    emo = EMOTION_BY_ID[body.emotion]
    labels = _labels(body.structure)
    i = body.index
    per_beat = max(5, round(target_words(body.length_sec) / 5))
    script = "\n".join(f"{n + 1}. {labels[n]}: {b.text}" for n, b in enumerate(body.beats))
    ask = f"The creator asked for this change: {_clean(body.instruction, 300)}\n" if body.instruction else ""
    out: BeatOut = _call(
        f"{_brief_text(ctx)}\n\n"
        f"Viewers should feel: {emo['name']}.\n{feeling_guide(body.emotion)}\n"
        f"{structure_guide(body.structure)}\n"
        f"Current script:\n{script}\n\n"
        f"Rewrite only beat {i + 1} ({labels[i]}). {ask}"
        f"Make it clearly different from the current version, about {per_beat} words, "
        "and make it flow from the beat before and into the beat after. Return only its new text.",
        BeatOut,
        model=body.model,
    )
    text = out.text.strip()
    if not text:
        raise HTTPException(status_code=502, detail="AI returned an empty beat, try again")
    beats = [{"label": labels[n], "text": b.text} for n, b in enumerate(body.beats)]
    beats[i]["text"] = text
    result = _script_result(beats, ctx, body.length_sec)
    result["text"] = text
    result["ai"] = _ai()
    return result


@router.post("/script/hook-check")
def script_hook_check(body: HookCheckBody, uid: str = Depends(verify_id_token)) -> dict:
    """Check a hook the creator edited by hand. Warns if it starts slow."""
    assert_account_owner(body.brief.account_id, uid)
    _rate_limit(uid)
    ctx = _context(body.brief)
    emo = EMOTION_BY_ID[body.emotion]
    out: HookCheckOut = _call(
        f"{_brief_text(ctx)}\n\nViewers should feel: {emo['name']}.\n{feeling_guide(body.emotion)}\n"
        f"The creator wrote this opening line: \"{_clean(body.line, 300)}\"\n\n"
        "Would most viewers scroll away in the first 3 seconds (slow start, filler, vague, too long)? "
        "Set slow. If slow, warning is under 8 words saying why, and fixed_line keeps the creator's "
        "idea but grabs attention (max 15 words). If not slow, warning is empty and fixed_line is the "
        "line unchanged.",
        HookCheckOut,
        model=body.model,
    )
    return {"slow": out.slow, "warning": out.warning.strip(), "fixed_line": out.fixed_line.strip(), "ai": _ai()}


# ── Saved scripts (Postgres `scripts`, migration 0036) ───────────────────────

class SaveScriptBody(BaseModel):
    brief: Brief
    emotion: EmotionId
    hook: HookPick | None = None
    structure: StructureId
    length_sec: int = Field(..., ge=MIN_LEN, le=MAX_LEN)
    beats: list[Beat] = Field(..., min_length=1, max_length=10)


_SCRIPT_COLS = (
    "s.script_id, s.account_id, s.source, s.video_id, s.idea, s.preset_niche_id, s.niche_name,"
    " s.emotion, s.hook_type, s.hook_line, s.structure, s.length_sec, s.beats, s.word_count,"
    " s.different_pct, s.status, s.created_at, s.updated_at, v.caption, c.handle"
)
_SCRIPT_FROM = (
    " FROM scripts s"
    " LEFT JOIN videos v ON v.video_id = s.video_id"
    " LEFT JOIN creators c ON c.creator_id = v.creator_id"
)


def _script_row(r) -> dict:
    keys = ("script_id", "account_id", "source", "video_id", "idea", "preset_niche_id", "niche_name",
            "emotion", "hook_type", "hook_line", "structure", "length_sec", "beats", "word_count",
            "different_pct", "status", "created_at", "updated_at", "video_caption", "video_handle")
    d = dict(zip(keys, r))
    d["script_id"] = str(d["script_id"])
    for k in ("created_at", "updated_at"):
        d[k] = d[k].isoformat() if d[k] else None
    return d


@router.post("/account/{account_id}/scripts", status_code=201)
def save_script(account_id: str, body: SaveScriptBody, uid: str = Depends(verify_id_token)) -> dict:
    """Save a finished script for this channel."""
    if body.brief.account_id != account_id:
        raise HTTPException(status_code=400, detail="account_id mismatch")
    assert_account_owner(account_id, uid)
    brief = body.brief
    if brief.source == "reel" and not brief.video_id:
        raise HTTPException(status_code=400, detail="video_id is required for a saved Reel")

    beats = [{"label": b.label, "text": b.text.strip()} for b in body.beats]
    full = " ".join(b["text"] for b in beats)
    hook = body.hook
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM accounts WHERE account_id = %s", (account_id,))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="account not found")
            video = None
            if brief.source == "reel":
                video = _fetch_video(cur, brief.video_id)
                if video is None:
                    raise HTTPException(status_code=404, detail="saved Reel not found")
            niche_id, niche_name = None, _clean(brief.niche_name, 100) or None
            if brief.niche_id:
                cur.execute("SELECT name FROM preset_niches WHERE niche_id = %s", (brief.niche_id,))
                row = cur.fetchone()
                if row:
                    niche_id, niche_name = brief.niche_id, row[0]
            original = (video["transcript"] or video["caption"]) if video else ""
            cur.execute(
                "INSERT INTO scripts (account_id, user_id, source, video_id, idea, preset_niche_id, niche_name,"
                "  emotion, hook_type, hook_line, structure, length_sec, beats, word_count, different_pct)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)"
                " RETURNING script_id",
                (account_id, uid, brief.source, brief.video_id if video else None,
                 _clean(brief.idea, 500) or None if brief.source == "idea" else None,
                 niche_id, niche_name, body.emotion,
                 hook.type if hook else None, (beats[0]["text"] if beats else None) or (hook.line if hook else None),
                 body.structure, body.length_sec, json.dumps(beats), len(_words(full)),
                 different_pct(full, original)),
            )
            script_id = cur.fetchone()[0]
            cur.execute(f"SELECT {_SCRIPT_COLS}{_SCRIPT_FROM} WHERE s.script_id = %s", (script_id,))
            saved = _script_row(cur.fetchone())
        conn.commit()
    log.info("save_script: account=%s script=%s source=%s", account_id, saved["script_id"], brief.source)
    return saved


@router.get("/account/{account_id}/scripts")
def list_scripts(account_id: str, limit: int = 50, uid: str = Depends(verify_id_token)) -> dict:
    """This channel's scripts, newest first."""
    assert_account_owner(account_id, uid)
    limit = max(1, min(limit, 200))
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_SCRIPT_COLS}{_SCRIPT_FROM} WHERE s.account_id = %s"
                " ORDER BY s.created_at DESC LIMIT %s",
                (account_id, limit),
            )
            return {"scripts": [_script_row(r) for r in cur.fetchall()]}


@router.get("/account/{account_id}/scripts/{script_id}")
def get_script(account_id: str, script_id: str, uid: str = Depends(verify_id_token)) -> dict:
    assert_account_owner(account_id, uid)
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", script_id):
        raise HTTPException(status_code=404, detail="script not found")
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_SCRIPT_COLS}{_SCRIPT_FROM} WHERE s.script_id = %s AND s.account_id = %s",
                        (script_id, account_id))
            r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="script not found")
    return _script_row(r)


@router.delete("/account/{account_id}/scripts/{script_id}", status_code=204)
def delete_script(account_id: str, script_id: str, uid: str = Depends(verify_id_token)) -> None:
    """Delete one of this channel's scripts (Library → Created → Delete)."""
    assert_account_owner(account_id, uid)
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", script_id):
        raise HTTPException(status_code=404, detail="script not found")
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM scripts WHERE script_id = %s AND account_id = %s", (script_id, account_id))
            gone = cur.rowcount
    if not gone:
        raise HTTPException(status_code=404, detail="script not found")

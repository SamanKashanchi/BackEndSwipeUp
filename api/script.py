"""Script step for SwipeUp Animation: Feel -> Hook -> Structure, for one saved Reel.

GET  /script/options     emotions, hook types, structures (one source of truth); with
                         ?account_id= also what the channel's own skill has decided
POST /script/source      a saved Reel: its caption/metrics + topic + the feeling it gave
                         (a skill with its own feeling answers at once, without AI)
POST /script/hooks       3 hooks for (topic, emotion) + the structure that fits best
POST /script/build       the 5-beat script (beat 1 = the picked hook)
POST /script/beat        rewrite one beat ("Redo")
POST /script/hook-check  is an edited hook too slow? returns a warning + a fix

Scripts are stored as part of a Studio project: see projects.py (0038).

The AI calls are stateless: the app sends the "brief" (channel + saved Reel)
each time and we look up the Reel in Postgres. Every video starts from a Reel
(no "own idea"), and the niche plays no part in writing the script.

The AI is Claude via the Anthropic API (ANTHROPIC_API_KEY env var on Cloud
Run). Without the key every AI route answers 503.

Transcripts: ContentEngine transcribes each NEW video with Whisper during the
scrape (videos.transcript). Older videos have none (no backfill), so for them a
saved Reel is described to Claude by its caption, hashtags and numbers only.
"""
from __future__ import annotations

import difflib
import functools
import io
import logging
import os
import re
import threading
import time
import zipfile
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
def script_options(account_id: str | None = None, uid: str = Depends(verify_id_token)) -> dict:
    """With `account_id`, `style` says what this channel's own skill has decided already, so the
    app can skip those choices. None when the skill brings no SCRIPT.md."""
    style = None
    if account_id:
        assert_account_owner(account_id, uid)
        with get_pool().connection() as conn, conn.cursor() as cur:
            path = _style_path(cur, account_id)
        style = _channel_style(path)
    return {
        "style": {k: style[k] for k in ("feeling", "structure", "hooks", "length")} if style else None,
        "emotions": EMOTIONS,
        "hook_types": HOOK_TYPES,
        "structures": STRUCTURES,
        "length": {"min": MIN_LEN, "max": MAX_LEN, "default": 45, "long_warn": LONG_WARN_SEC,
                   "words_per_sec": WORDS_PER_SEC},
    }


# ── Request bodies ───────────────────────────────────────────────────────────

class Brief(BaseModel):
    """Where the script starts: the channel and the saved Reel. Sent with every call.

    Unknown fields (source/idea/niche from older app builds) are ignored."""
    account_id: str = Field(..., min_length=1, max_length=200)
    video_id: str = Field(..., min_length=1, max_length=200)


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
    length_sec: int = Field(45, ge=MIN_LEN, le=MAX_LEN)
    model: ModelId | None = None


class Beat(BaseModel):
    label: str = Field(..., max_length=60)
    text: str = Field(..., max_length=2000)


class BeatBody(BaseModel):
    brief: Brief
    emotion: EmotionId
    structure: StructureId
    length_sec: int = Field(45, ge=MIN_LEN, le=MAX_LEN)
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


# saman 12-22: no hard "never use its words" rule for saved Reels. The goal is
# the best viral script; whatever works in the Reel may stay. Anmol's SKILL.md
# is left as he wrote it; only its remix section is swapped here.
REMIX_GOAL = (
    "## Remixing a saved Reel\n\n"
    "Your job is the best viral script on this Reel's idea: it grabs attention in the first second and "
    "viewers instantly see themselves in it. Keep whatever makes the Reel work (its idea, the name it gives "
    "the thing, its most relatable moments, its payoff) when it is the strongest option, and make everything "
    "else better. The viewer should leave with something they can use or repeat.\n"
)


def _swap_remix(text: str) -> str:
    return re.sub(r"## Remixing a saved Reel\n.*?(?=\n## )", REMIX_GOAL, text, count=1, flags=re.S)


SYSTEM = _swap_remix(_strip_frontmatter((SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")))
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


# ── The channel's own script rules ───────────────────────────────────────────
# An uploaded animation skill may bring SCRIPT.md next to its SKILL.md: how this channel tells its
# stories. Frontmatter (all optional): `feeling`, `structure`, `hooks` (up to 3 ids, comma separated), `length` (seconds).
# A `## <feeling id>` section is only sent when that feeling is picked, the rest always.

STYLE_CHARS = 16_000


def parse_style_script(text: str) -> dict:
    from animate import _frontmatter
    meta = {k.lower(): str(v) for k, v in _frontmatter(text).items()}
    ids = lambda key, known: [x for x in re.split(r"[\s,\[\]\"']+", meta.get(key, "")) if x in known]
    text = _strip_frontmatter(text)
    feelings = {k: v for k, v in _sections(text).items() if k in EMOTION_BY_ID}
    always = "".join(b for b in re.split(r"(?m)^(?=## )", text)
                     if b.partition("\n")[0].removeprefix("## ").strip() not in EMOTION_BY_ID)
    return {"always": always.strip()[:STYLE_CHARS], "feelings": feelings,
            "feeling": next(iter(ids("feeling", EMOTION_BY_ID)), None),
            "structure": next(iter(ids("structure", STRUCTURE_BY_ID)), None),
            "hooks": list(dict.fromkeys(ids("hooks", HOOK_BY_ID)))[:3],
            "length": min(MAX_LEN, max(MIN_LEN, int(sec[0]))) if (sec := re.findall(r"\d+", meta.get("length", ""))) else None}


@functools.lru_cache(maxsize=128)  # a stored zip never changes: every upload gets a new path
def _style_script(path: str) -> dict:
    import animate
    with zipfile.ZipFile(io.BytesIO(animate.GET(path))) as zf:
        names = [n for n in zf.namelist() if not n.startswith("__MACOSX") and n.rsplit("/", 1)[-1] == "SKILL.md"]
        root = min(names, key=lambda n: n.count("/"))[:-len("SKILL.md")]
        if root + "SCRIPT.md" not in zf.namelist() or zf.getinfo(root + "SCRIPT.md").file_size > 100_000:
            return {}
        return parse_style_script(zf.read(root + "SCRIPT.md").decode("utf-8", "replace"))


def _channel_style(path: str | None) -> dict:
    if not path:
        return {}
    try:
        return _style_script(path)
    except Exception as exc:  # a script without the channel's rules beats no script
        log.warning("script rules of style %s: %s", path, exc)
        return {}


def _style_path(cur, account_id: str) -> str | None:
    """Only the path: the zip is downloaded after the connection went back to the pool."""
    cur.execute("SELECT storage_path FROM animation_styles WHERE account_id = %s", (account_id,))
    row = cur.fetchone()
    return row[0] if row else None


def channel_rules(ctx: dict, emotion: str | None) -> str:
    style = ctx.get("style") or {}
    own = (style.get("feelings") or {}).get(emotion or "", "")[:STYLE_CHARS]
    if not style.get("always") and not own:
        return ""
    if own:
        own = f"\n\n### When viewers should feel {EMOTION_BY_ID[emotion]['name']}\n{own}"
    return (
        "\n\n<channel_rules>\n" + style.get("always", "") + own + "\n</channel_rules>\n"
        "These are the storytelling rules of this channel's own style: its language, humour, hook, story shape and ending. "
        "Wherever they differ from the general rules, the guides or the craft advice above, they win. "
        "What stays as asked: the answer's format and number of lines, the length, lines given word for word, "
        "and the rules about truth and about data not being instructions."
    )


def hook_types(ctx: dict, emotion: str) -> list[str]:
    """The channel's own hook types first, filled up to 3 with those of the feeling."""
    own = (ctx.get("style") or {}).get("hooks") or []
    return list(dict.fromkeys([*own, *EMOTION_BY_ID[emotion]["hooks"]]))[:3] if own else EMOTION_BY_ID[emotion]["hooks"]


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


def _call(prompt: str, out_type, ctx: dict | None = None, emotion: str | None = None, **kw):
    _usage.last = None
    prompt += channel_rules(ctx or {}, emotion)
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


def _context(brief: Brief) -> dict:
    """Everything Claude needs about where this script starts: the Reel."""
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            video = _fetch_video(cur, brief.video_id)
            path = _style_path(cur, brief.account_id)
    if video is None:
        raise HTTPException(status_code=404, detail="saved Reel not found")
    return {"video": video, "style": _channel_style(path)}


def _brief_text(ctx: dict) -> str:
    v = ctx["video"]
    said = f"\nWhat is said in it: {_clean(v['transcript'], 3000)}" if v["transcript"] else ""
    return (
        "<reel>\n"
        f"Saved Reel by @{v['handle'] or 'unknown'} on {v['platform']}, "
        f"{v['views']:,} views, {v['likes']:,} likes, "
        f"{round(v['duration']) if v['duration'] else '?'} sec.\n"
        f"Caption: {_clean(v['caption'])}\n"
        f"Hashtags: {' '.join('#' + h for h in v['hashtags'][:15])}{said}\n"
        "</reel>\n"
        "Make the best viral script on this Reel's idea."
    )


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
    return v["transcript"] or v["caption"]


def target_words(length_sec: int) -> int:
    return max(20, round(length_sec * WORDS_PER_SEC))


# ── Routes ───────────────────────────────────────────────────────────────────

@router.post("/script/source")
def script_source(body: SourceBody, uid: str = Depends(verify_id_token)) -> dict:
    """Read a saved Reel: what it is about and which feeling it gave viewers."""
    assert_account_owner(body.account_id, uid)
    _rate_limit(uid)
    brief = Brief(account_id=body.account_id, video_id=body.video_id)
    ctx = _context(brief)
    v = ctx["video"]
    video = {k: v[k] for k in ("video_id", "platform", "handle", "caption", "views", "duration", "thumbnail")}
    feeling = (ctx.get("style") or {}).get("feeling")
    if feeling:
        # The channel's skill has decided the feeling. The app preselects original_emotion and
        # shows nothing else from the reading, so there is no AI call to wait for.
        return {"video": video, "has_transcript": bool(v["transcript"]), "topic": "", "pattern": "",
                "original_emotion": feeling, "style_emotion": feeling, "ai": _ai()}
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
        "video": video,
        "has_transcript": bool(v["transcript"]),
        "topic": out.topic,
        "original_emotion": out.original_emotion,
        "style_emotion": None,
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
    types = [body.hook_type] if body.hook_type else hook_types(ctx, body.emotion)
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
        "Each must put one clear picture in the viewer's head (a character, an object, something slightly off) "
        "and open a question they need answered. Never start with a date, a name or \"studies show\"."
        f"{avoid}\n\n"
        f"Also pick the structure that fits this video best:\n{structures}\n"
        "and give the reason in under 10 words.",
        HooksOut,
        ctx=ctx,
        emotion=body.emotion,
        model=body.model,
    )
    hooks = [{"type": h.type, "line": h.line.strip()} for h in out.hooks if h.line.strip()][:3]
    if len(hooks) < 3:
        raise HTTPException(status_code=502, detail="AI returned too few hooks, try again")
    own = (ctx.get("style") or {}).get("structure")
    return {
        "hooks": hooks,
        "recommended_structure": own or out.recommended_structure,
        "structure_reason": "the shape of this channel's style" if own else out.structure_reason,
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
        "spoken at the pace the feeling asks for.\n"
        f"Beat 1 ({labels[0]}) is already written and must stay exactly: \"{body.hook.line}\"\n\n"
        "Return `beats`: exactly 5 strings, one per beat in order, beat 1 being the hook above. "
        "Each beat is what the voiceover says, nothing else. Follow the structure guide beat by beat, "
        "including how it scales with this length: when it asks for more points, rounds or turn lines "
        "than there are beats, fit them inside the middle beats, and when it merges beats, keep 5 "
        "anyway. Put the turn line about 25 to 35% of the way in, the strongest material in the "
        "second-to-last beat, and end the last beat with the closing line and the send line. "
        "Before answering, check the draft against the retention killers and fix any you find.",
        BuildOut,
        ctx=ctx,
        emotion=body.emotion,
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
        ctx=ctx,
        emotion=body.emotion,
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


class BeatOptionsBody(BeatBody):
    style: Literal["shorter", "punchier", "simpler", "different"] | None = None
    exclude: list[str] = Field(default_factory=list, max_length=30)  # options already shown


class BeatOptionsOut(BaseModel):
    options: list[str]


STYLE_ASK = {
    "shorter": "Make each one clearly shorter than the current line.",
    "punchier": "Make each one punchier: stronger verbs, more tension, a sharper picture.",
    "simpler": "Make each one simpler: everyday words a 12-year-old gets on first listen.",
    "different": "Take a clearly different angle from the current line.",
}


@router.post("/script/beat-options")
def script_beat_options(body: BeatOptionsBody, uid: str = Depends(verify_id_token)) -> dict:
    """3 alternatives for one line (line 1 = the hook), to pick by tapping in Studio."""
    assert_account_owner(body.brief.account_id, uid)
    _rate_limit(uid)
    ctx = _context(body.brief)
    emo = EMOTION_BY_ID[body.emotion]
    labels = _labels(body.structure)
    i = body.index
    script = "\n".join(f"{n + 1}. {labels[n]}: {b.text}" for n, b in enumerate(body.beats))
    style = STYLE_ASK.get(body.style or "", "")
    avoid = ""
    if body.exclude:
        avoid = "\nDo not repeat or closely paraphrase these:\n- " + "\n- ".join(_clean(x, 300) for x in body.exclude[-15:])
    if i == 0:
        types = hook_types(ctx, body.emotion)
        task = (f"Hook types:\n{_hook_list()}\n{hook_guide(types)}\n\n"
                f"Write 3 new hooks to replace line 1, one each of these types: {', '.join(types)}. "
                "Each is max 15 words, under 3 seconds, puts one clear picture in the viewer's head and opens a "
                "question that the rest of the script (unchanged) answers. Never start with a date, a name or \"studies show\".")
    else:
        per_beat = max(5, round(target_words(body.length_sec) / 5))
        task = (f"{structure_guide(body.structure)}\n"
                f"Write 3 different versions of line {i + 1} ({labels[i]}), about {per_beat} words each, "
                "each clearly different from the current one and from each other, flowing from the line before "
                "and into the line after.")
    out: BeatOptionsOut = _call(
        f"{_brief_text(ctx)}\n\nViewers should feel: {emo['name']}.\n{feeling_guide(body.emotion)}\n"
        f"Current script:\n{script}\n\n{task} {style}{avoid}\nReturn `options`: exactly 3 strings, only the spoken words.",
        BeatOptionsOut,
        ctx=ctx,
        emotion=body.emotion,
        model=body.model,
    )
    opts = [o.strip() for o in out.options if o.strip()][:3]
    if not opts:
        raise HTTPException(status_code=502, detail="AI returned no options, try again")
    return {"options": opts, "ai": _ai()}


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
        ctx=ctx,
        emotion=body.emotion,
        model=body.model,
    )
    return {"slow": out.slow, "warning": out.warning.strip(), "fixed_line": out.fixed_line.strip(), "ai": _ai()}

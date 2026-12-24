"""suggest — Cloud Run Job that fills the suggested-creator pool per preset niche.

swipeup-api (api/suggestions.py) starts it when onboarding asks for suggestions
of a niche whose pool is low. One execution walks every active niche that has
fewer than TARGET approved creators and wasn't run in the last RERUN_AFTER_H
hours:

 1. Seeds: the niche's own creators (preset_niche_creators) not used as a seed
    before, plus a few approved suggestions not used yet (so the pool snowballs).
 2. Instagram "similar accounts" of each seed (Apify publicsignallabs
    instagram-related-profiles, names only, ~$0.0004 per page).
 3. New pages -> profile lookup (Apify apify/instagram-profile-scraper: bio,
    followers, last 12 posts with Instagram's own image labels).
 4. Rules: public, follower range, posted in the last ACTIVE_DAYS days.
 5. Claude Haiku judges each one from bio + post labels/captions + one post
    image: does it fit the niche AND is it animated/illustrated?
 6. Approved -> profile picture copied to our Storage (never an IG CDN link).
    Every checked page is stored (approved or rejected) so it's never re-paid.

TikTok and YouTube (added 2026-12-24) are found differently, then go through
the same rules + judge:
 - TikTok: Claude writes TIKTOK_SEARCHES native searches for the niche (new ones
   each run), Apify apidojo/tiktok-scraper returns this month's videos; their
   authors (followers + a recent video come with the search) are the candidates.
 - YouTube: Apify zinin/youtube-channel-lookalike-finder ("YouTube shows it next
   to this channel's videos") seeded with approved YouTube channels, or else
   with the @handles of the niche's own and approved Instagram/TikTok pages
   (animated pages often use the same name on YouTube).
Seeds used are kept in suggest_runs.seeds ("tiktok:<search>", "youtube:@handle").

Measured 2026-12-24 (2 niches, 226 similar pages): ~22% fit by bio, 29/50
animated by Instagram's labels. Roughly $0.005-0.02 per approved creator.

Env: DATABASE_URL, APIFY_TOKEN, ANTHROPIC_API_KEY (required);
SUGGEST_MODEL (default claude-haiku-5-5), SUGGEST_TARGET (30),
SUGGEST_MAX_CHECK (60 per niche per run), SUGGEST_MIN_FOLLOWERS (1000),
SUGGEST_MAX_FOLLOWERS (5000000), SUGGEST_ACTIVE_DAYS (30),
SUGGEST_RERUN_AFTER_H (6), VOICE_BUCKET (Storage bucket).
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
import psycopg
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("suggest")

MODEL = os.getenv("SUGGEST_MODEL", "claude-haiku-5-5")
TARGET = int(os.getenv("SUGGEST_TARGET", "30"))
MAX_CHECK = int(os.getenv("SUGGEST_MAX_CHECK", "60"))
MIN_FOLLOWERS = int(os.getenv("SUGGEST_MIN_FOLLOWERS", "1000"))
MAX_FOLLOWERS = int(os.getenv("SUGGEST_MAX_FOLLOWERS", "5000000"))
ACTIVE_DAYS = int(os.getenv("SUGGEST_ACTIVE_DAYS", "30"))
RERUN_AFTER_H = int(os.getenv("SUGGEST_RERUN_AFTER_H", "6"))
BUCKET = os.getenv("VOICE_BUCKET", "reel-swipe-app.firebasestorage.app")
RELATED_ACTOR = "publicsignallabs~instagram-related-profiles"
PROFILE_ACTOR = "apify~instagram-profile-scraper"
TIKTOK_ACTOR = "apidojo~tiktok-scraper"
YOUTUBE_ACTOR = "zinin~youtube-channel-lookalike-finder"
TIKTOK_SEARCHES = 4          # AI-written searches per niche per run
TIKTOK_ITEMS = 120           # videos per run (all searches together)
YOUTUBE_SEEDS = 4            # channels to find lookalikes of, per niche per run
YOUTUBE_PER_SEED = 20
OTHER_MAX_CHECK = int(os.getenv("SUGGEST_OTHER_MAX_CHECK", "40"))  # TikTok / YouTube, per run
RELATED_PER_SEED = 40
MAX_SEEDS = 8
EXTRA_SEEDS_FROM_POOL = 3
# USD per million tokens (input, output). Haiku 5.5 under 100k-token prompts.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-6": (2.0, 10.0)}


# ── Apify ────────────────────────────────────────────────────────────────────

def _apify_token() -> str:
    return os.environ["APIFY_TOKEN"].strip().strip('"').strip("'")


def apify_run(actor: str, run_input: dict, timeout_s: int = 900) -> tuple[list[dict], float]:
    """Run an actor, wait for it, return (dataset items, cost in USD)."""
    tok = _apify_token()
    base = "https://api.apify.com/v2"
    with httpx.Client(timeout=90) as c:
        r = c.post(f"{base}/acts/{actor}/runs", params={"token": tok}, json=run_input)
        r.raise_for_status()
        run = r.json()["data"]
        deadline = time.monotonic() + timeout_s
        while run["status"] in ("READY", "RUNNING"):
            if time.monotonic() > deadline:
                c.post(f"{base}/actor-runs/{run['id']}/abort", params={"token": tok})
                raise TimeoutError(f"{actor} run {run['id']} took too long")
            r = c.get(f"{base}/actor-runs/{run['id']}", params={"token": tok, "waitForFinish": 60})
            r.raise_for_status()
            run = r.json()["data"]
        cost = float(run.get("usageTotalUsd") or 0)
        if run["status"] != "SUCCEEDED":
            raise RuntimeError(f"{actor} run {run['id']} ended {run['status']} (cost ${cost:.3f})")
        r = c.get(f"{base}/datasets/{run['defaultDatasetId']}/items",
                  params={"token": tok, "clean": "true", "format": "json"})
        r.raise_for_status()
        items = r.json()
        # Pay-per-event charges land a few seconds after the run ends: read the final cost.
        time.sleep(5)
        try:
            again = c.get(f"{base}/actor-runs/{run['id']}", params={"token": tok}).json()["data"]
            cost = max(cost, float(again.get("usageTotalUsd") or 0))
        except Exception:  # noqa: BLE001 — keep the first number
            pass
        return items, cost


# ── pure helpers (tested) ────────────────────────────────────────────────────

def norm(handle: str | None) -> str:
    return (handle or "").strip().lstrip("@").lower()


def pick_candidates(related: list[dict], known: set[str], limit: int) -> list[tuple[str, str]]:
    """New, public usernames from the similar-accounts rows, taking one per
    seed in turn (so a cap doesn't fill up from the first seed alone), each
    seed's list in Instagram's rank order. → [(handle, source_seed)]"""
    by_seed: dict[str, list[str]] = {}
    for row in related:
        h = norm(row.get("username"))
        if h and not row.get("is_private"):
            by_seed.setdefault(norm(row.get("seed_username")), []).append(h)
    out: list[tuple[str, str]] = []
    seen = set(known)
    queues = list(by_seed.items())
    while len(out) < limit and any(q for _, q in queues):
        for seed, q in queues:
            while q:
                h = q.pop(0)
                if h not in seen:
                    seen.add(h)
                    out.append((h, seed))
                    break
            if len(out) >= limit:
                break
    return out


def summarize_profile(p: dict, now: datetime | None = None) -> dict:
    """Facts the rules and the judge need from an instagram-profile-scraper item."""
    now = now or datetime.now(timezone.utc)
    posts = [x for x in (p.get("latestPosts") or []) if isinstance(x, dict)]
    stamps = []
    for x in posts:
        try:
            stamps.append(datetime.fromisoformat(str(x.get("timestamp", "")).replace("Z", "+00:00")))
        except ValueError:
            pass
    likes = [x.get("likesCount") for x in posts if isinstance(x.get("likesCount"), int) and x["likesCount"] >= 0]
    unpinned = [x for x in posts if not x.get("isPinned")] or posts
    return {
        "handle": norm(p.get("username")),
        "full_name": p.get("fullName") or "",
        "bio": (p.get("biography") or "")[:500],
        "category": p.get("businessCategoryName") or "",
        "followers": p.get("followersCount"),
        "private": bool(p.get("private")),
        "last_post_at": max(stamps) if stamps else None,
        "median_likes": int(statistics.median(likes)) if likes else None,
        "post_labels": [(x.get("alt") or "")[:160] for x in unpinned[:12]],
        "captions": [(x.get("caption") or "").replace("\n", " ")[:120] for x in unpinned[:6]],
        "image_url": next((x.get("displayUrl") for x in unpinned if x.get("displayUrl")), None),
        "pic_url": p.get("profilePicUrlHD") or p.get("profilePicUrl"),
        "videos": sum(1 for x in posts if x.get("type") == "Video"),
        "posts": len(posts),
    }


def rule_check(s: dict, now: datetime | None = None) -> str | None:
    """None if the page passes the cheap rules, else the reason it fails."""
    now = now or datetime.now(timezone.utc)
    if not s["handle"]:
        return "no profile"
    if s["private"]:
        return "private"
    f = s["followers"]
    if not isinstance(f, int) or f < MIN_FOLLOWERS:
        return "too few followers"
    if f > MAX_FOLLOWERS:
        return "too big"
    if not s["last_post_at"] or s["last_post_at"] < now - timedelta(days=ACTIVE_DAYS):
        return f"no post in {ACTIVE_DAYS} days"
    if s["posts"] and s["videos"] == 0:
        return "no videos"
    lang = (s.get("language") or "").lower()
    if lang and not lang.startswith("en"):
        return "not English"
    return None


def _page(platform: str, handle: str, **kw) -> dict:
    base = {"platform": platform, "handle": handle, "full_name": "", "bio": "", "category": "",
            "followers": None, "private": False, "last_post_at": None, "median_likes": None,
            "post_labels": [], "captions": [], "image_url": None, "pic_url": None,
            "videos": 0, "posts": 0, "language": None, "source_seed": None}
    base.update(kw)
    return base


def summarize_tiktok(items: list[dict]) -> list[dict]:
    """TikTok search videos -> one candidate per author, authors found by more
    searches/videos first, then by followers."""
    by: dict[str, dict] = {}
    for it in items:
        ch = it.get("channel") or {}
        h = norm(ch.get("username"))
        if not h:
            continue
        ts = it.get("uploadedAt")
        when = datetime.fromtimestamp(ts, timezone.utc) if isinstance(ts, (int, float)) else None
        cover = (it.get("video") or {}).get("cover") if isinstance(it.get("video"), dict) else None
        e = by.get(h)
        if e is None:
            e = by[h] = _page("tiktok", h, full_name=ch.get("name") or "", followers=ch.get("followers"),
                              pic_url=ch.get("avatar"), image_url=cover, source_seed=it.get("inputSource"),
                              _likes=[], _hits=0)
        e["_hits"] += 1
        e["videos"] += 1
        e["posts"] += 1
        if isinstance(it.get("likes"), int):
            e["_likes"].append(it["likes"])
        if when and (e["last_post_at"] is None or when > e["last_post_at"]):
            e["last_post_at"] = when
        if len(e["captions"]) < 6 and it.get("title"):
            e["captions"].append(str(it["title"]).replace("\n", " ")[:120])
        if not e["image_url"] and cover:
            e["image_url"] = cover
    out = list(by.values())
    for e in out:
        likes = e.pop("_likes")
        e["median_likes"] = int(statistics.median(likes)) if likes else None
    out.sort(key=lambda e: (-e["_hits"], -(e["followers"] or 0)))
    for e in out:
        e.pop("_hits")
    return out


def youtube_handle(url: str | None) -> str:
    """'https://www.youtube.com/@Some.Channel' -> 'some.channel'; '' if the URL has no @handle."""
    if not url or "/@" not in url:
        return ""
    return norm(url.split("/@", 1)[1].split("/")[0].split("?")[0])


def summarize_youtube(items: list[dict], now: datetime | None = None) -> list[dict]:
    """zinin lookalike rows -> one candidate per channel (best relevance first)."""
    now = now or datetime.now(timezone.utc)
    rows = [r for r in items if r.get("status", "ok") == "ok" and r.get("similarChannelId")]
    rows.sort(key=lambda r: -(r.get("relevanceScore") or 0))
    out, seen = [], set()
    for r in rows:
        h = youtube_handle(r.get("similarChannelUrl"))
        if not h or h in seen:
            continue
        seen.add(h)
        age = r.get("lastVideoAgeDays")
        vid = (r.get("exampleVideoUrl") or "").split("v=")[-1].split("&")[0] if "v=" in (r.get("exampleVideoUrl") or "") else ""
        out.append(_page(
            "youtube", h,
            full_name=r.get("similarChannelName") or "",
            bio=(r.get("description") or "")[:500],
            followers=r.get("subscriberCount"),
            last_post_at=(now - timedelta(days=float(age))) if isinstance(age, (int, float)) else None,
            median_likes=None,
            captions=[str(r.get("exampleVideoTitle"))[:120]] if r.get("exampleVideoTitle") else [],
            image_url=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else None,
            language=r.get("detectedLanguage") or r.get("channelLanguage"),
            source_seed=norm(r.get("requestedChannel")),
            videos=1, posts=1,
        ))
    return out


def choose_youtube_seeds(youtube_pool: list[str], other_handles: list[str], used: set[str],
                         limit: int = YOUTUBE_SEEDS) -> list[str]:
    """Approved YouTube channels not used yet first (the pool snowballs), then
    the niche's Instagram/TikTok names tried as YouTube @handles."""
    out: list[str] = []
    for h in youtube_pool + other_handles:
        h = norm(h)
        if h and "youtube:@" + h not in used and h not in out:
            out.append(h)
        if len(out) >= limit:
            break
    return out


PLATFORM_LABEL = {"instagram": "Instagram page", "tiktok": "TikTok account", "youtube": "YouTube channel"}


# ── Claude judge ─────────────────────────────────────────────────────────────

SUMMARY_RULE = (
    "what the page posts, for the creator browsing suggestions: one plain line, at most 60 characters, "
    "naming the visual style and the topic, e.g. 'Hand-drawn stick figures explaining dark psychology'. "
    "No handle, no follower count, no hype, no emoji, no words like niche, reference, fits or matches"
)


class Verdict(BaseModel):
    fits_niche: bool = Field(description="the page's topic fits the niche")
    animated: bool = Field(description="its videos are animated or drawn (cartoon, doodle, stick figure, illustration, motion graphics), not real people, real footage or photoreal images")
    reason: str = Field(description="one short line why")
    summary: str = Field(description=SUMMARY_RULE)


SYSTEM = (
    "You pick Instagram pages, TikTok accounts and YouTube channels to suggest to a faceless creator "
    "who makes ANIMATED short videos. "
    "A good suggestion is an active page in the given niche whose videos are animated or drawn: "
    "cartoons, doodles, stick figures, 2D/3D animation, illustrated explainers, motion graphics. "
    "Not good: real people talking, real footage, photo archives, photoreal AI pictures, "
    "news clips, memes made of screenshots, gameplay, apps or brands selling a product, "
    "kids' nursery content. Be strict."
)


def build_prompt(niche_name: str, examples: list[str], s: dict) -> str:
    labels = "\n".join(f"- {l}" for l in s["post_labels"] if l) or "- (none)"
    caps = "\n".join(f"- {c}" for c in s["captions"] if c) or "- (none)"
    return (
        f"Niche: {niche_name}\n"
        f"Pages already in this niche (style reference): {', '.join('@' + e for e in examples) or '(none)'}\n\n"
        f"Candidate {PLATFORM_LABEL.get(s.get('platform', 'instagram'), 'page')}: @{s['handle']} ({s['full_name']})\n"
        f"Category: {s['category'] or '-'}\nFollowers: {s['followers']}\n"
        f"Bio: {s['bio'] or '-'}\n"
        + (f"Instagram's own labels for its latest posts:\n{labels}\n" if s["post_labels"] else "")
        + f"Latest video captions/titles:\n{caps}\n\n"
        "The image (if any) is one of its recent videos. Judge it."
    )


def _image_block(url: str | None) -> dict | None:
    if not url:
        return None
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True)
        r.raise_for_status()
        from PIL import Image
        im = Image.open(io.BytesIO(r.content)).convert("RGB")
        im.thumbnail((512, 512))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80)
        return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                            "data": base64.b64encode(buf.getvalue()).decode()}}
    except Exception as exc:  # noqa: BLE001 — judge without the picture
        log.info("no image for judge: %s", exc)
        return None


class Judge:
    def __init__(self):
        import anthropic
        self.client = anthropic.Anthropic(max_retries=3, timeout=60)
        self.cost = 0.0

    def __call__(self, niche_name: str, examples: list[str], s: dict) -> Verdict:
        content: list[dict] = []
        img = _image_block(s["image_url"])
        if img:
            content.append(img)
        content.append({"type": "text", "text": build_prompt(niche_name, examples, s)})
        resp = self.client.messages.parse(
            model=MODEL, max_tokens=800, system=SYSTEM,
            messages=[{"role": "user", "content": content}],
            output_format=Verdict,
        )
        p_in, p_out = PRICES.get(MODEL, (0.0, 0.0))
        self.cost += (resp.usage.input_tokens * p_in + resp.usage.output_tokens * p_out) / 1e6
        if resp.parsed_output is None:
            # Not a verdict: leave the page unstored so the next run asks again.
            raise RuntimeError(f"no verdict (stop_reason={resp.stop_reason})")
        return resp.parsed_output

    def tiktok_searches(self, niche_name: str, examples: list[str], used: list[str],
                        n: int = TIKTOK_SEARCHES) -> list[str]:
        resp = self.client.messages.parse(
            model=MODEL, max_tokens=400,
            system=("You write TikTok search terms that surface small and mid-size creators who post "
                    "ANIMATED short videos (stick figures, doodles, 2D/3D cartoons, illustrated explainers) "
                    "in a niche. 2-5 words each, English, the way TikTok users search. "
                    "Mix the topic with an animation word. No hashtags, no creator names."),
            messages=[{"role": "user", "content": (
                f"Niche: {niche_name}\nPages we already suggest (what good looks like):\n"
                + ("\n".join(f"- {e}" for e in examples[:12]) or "- (none yet)")
                + "\nSearches already used (write different ones):\n"
                + ("\n".join(f"- {u}" for u in used[-40:]) or "- (none)")
                + f"\n\nWrite {n} new searches.")}],
            output_format=Searches,
        )
        p_in, p_out = PRICES.get(MODEL, (0.0, 0.0))
        self.cost += (resp.usage.input_tokens * p_in + resp.usage.output_tokens * p_out) / 1e6
        got = resp.parsed_output.searches if resp.parsed_output else []
        return clean_searches(got, used, n)

    def summarize(self, handle: str, full_name: str | None, bio: str | None, reason: str | None) -> str | None:
        resp = self.client.messages.parse(
            model=MODEL, max_tokens=300,
            system="You describe Instagram, TikTok and YouTube pages that make animated short videos, for creators looking for inspiration.",
            messages=[{"role": "user", "content": (
                f"Page: @{handle} ({full_name or '-'})\nBio: {bio or '-'}\n"
                f"What a reviewer saw in its posts: {reason or '-'}\n\nWrite the summary.")}],
            output_format=Summary,
        )
        p_in, p_out = PRICES.get(MODEL, (0.0, 0.0))
        self.cost += (resp.usage.input_tokens * p_in + resp.usage.output_tokens * p_out) / 1e6
        return clean_summary(resp.parsed_output.summary) if resp.parsed_output else None


class Searches(BaseModel):
    searches: list[str] = Field(description="TikTok search terms")


def clean_searches(got: list[str], used: list[str], n: int) -> list[str]:
    seen = {u.strip().lower() for u in used}
    out: list[str] = []
    for g in got or []:
        t = " ".join(str(g).replace("#", " ").split()).strip().lower()[:60]
        if t and t not in seen and len(t.split()) <= 6:
            seen.add(t)
            out.append(t)
    return out[:n]


class Summary(BaseModel):
    summary: str = Field(description=SUMMARY_RULE)


def clean_summary(text: str | None) -> str | None:
    t = " ".join((text or "").split()).strip().strip('"').rstrip(".")
    return t[:90] or None


def backfill_summaries(conn, judge, limit: int = 200) -> int:
    """Approved pages stored before summaries existed get one from their stored bio + verdict."""
    with conn.cursor() as cur:
        cur.execute("SELECT niche_id, handle, full_name, bio, reason FROM suggested_creators"
                    " WHERE status = 'approved' AND summary IS NULL LIMIT %s", (limit,))
        rows = cur.fetchall()
    conn.commit()
    done = 0
    for niche_id, handle, full_name, bio, reason in rows:
        try:
            text = judge.summarize(handle, full_name, bio, reason)
        except Exception as exc:  # noqa: BLE001 — try again next run
            log.warning("summary failed for %s: %s", handle, exc)
            continue
        if not text:
            continue
        with conn.cursor() as cur:
            cur.execute("UPDATE suggested_creators SET summary = %s WHERE niche_id = %s AND handle = %s",
                        (text, niche_id, handle))
        conn.commit()
        done += 1
    log.info("backfilled %s summaries", done)
    return done


# ── storage ──────────────────────────────────────────────────────────────────

def to_jpeg(data: bytes) -> bytes:
    """Any picture (TikTok avatars can be HEIC) -> 320px JPEG browsers can show."""
    from PIL import Image
    try:
        import pillow_heif  # noqa: F401
        pillow_heif.register_heif_opener()
    except Exception:  # noqa: BLE001 — JPEG/PNG/WebP still work
        pass
    im = Image.open(io.BytesIO(data)).convert("RGB")
    im.thumbnail((320, 320))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def youtube_avatar(handle: str) -> str | None:
    """The channel picture URL from the channel page's og:image."""
    try:
        r = httpx.get(f"https://www.youtube.com/@{handle}", timeout=20, follow_redirects=True,
                      headers={"Accept-Language": "en"})
        m = re.search(r'<meta property="og:image" content="([^"]+)"', r.text)
        return m.group(1) if m else None
    except Exception as exc:  # noqa: BLE001
        log.info("no youtube avatar for %s: %s", handle, exc)
        return None


def copy_avatar(handle: str, url: str | None, platform: str = "instagram") -> str | None:
    """Copy the profile picture to thumbnails/_suggested/ (public read)."""
    if platform == "youtube" and not url:
        url = youtube_avatar(handle)
    if not url:
        return None
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True)
        r.raise_for_status()
        from google.cloud import storage
        path = f"thumbnails/_suggested/{platform}_{handle}.jpg"
        blob = storage.Client().bucket(BUCKET).blob(path)
        blob.cache_control = "public, max-age=86400"
        blob.upload_from_string(to_jpeg(r.content), content_type="image/jpeg")
        return f"https://firebasestorage.googleapis.com/v0/b/{BUCKET}/o/{quote(path, safe='')}?alt=media"
    except Exception as exc:  # noqa: BLE001
        log.warning("avatar copy failed for %s: %s", handle, exc)
        return None


# ── DB ───────────────────────────────────────────────────────────────────────

def niches_to_fill(cur) -> list[tuple[str, str, int]]:
    cur.execute(
        "SELECT pn.niche_id, pn.name,"
        "       (SELECT count(*) FROM suggested_creators sc"
        "         WHERE sc.niche_id = pn.niche_id AND sc.status = 'approved') AS n"
        "  FROM preset_niches pn"
        " WHERE pn.active"
        "   AND NOT EXISTS (SELECT 1 FROM suggest_runs sr WHERE sr.niche_id = pn.niche_id"
        "                    AND sr.started_at > NOW() - make_interval(hours => %s))"
        " ORDER BY n, pn.sort_order",
        (RERUN_AFTER_H,),
    )
    return [r for r in cur.fetchall() if r[2] < TARGET]


def niche_creator_handles(cur, niche_id: str) -> list[str]:
    cur.execute(
        "SELECT lower(c.handle) FROM preset_niche_creators pnc"
        "  JOIN creators c ON c.creator_id = pnc.creator_id"
        " WHERE pnc.niche_id = %s AND c.platform = 'instagram'"
        " ORDER BY pnc.sort_order, c.handle",
        (niche_id,),
    )
    return [r[0] for r in cur.fetchall()]


def choose_seeds(niche_handles: list[str], used: set[str], pool_seeds: list[str]) -> list[str]:
    fresh = [h for h in niche_handles if h not in used]
    return (fresh + [h for h in pool_seeds if h not in fresh])[:MAX_SEEDS]


def store_page(conn, niche_id: str, s: dict, status: str, reason: str, summary: str | None,
               pic: str | None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO suggested_creators (niche_id, platform, handle, full_name, bio, followers,"
            "   profile_pic_url, last_post_at, median_likes, source_seed, status, reason, summary, checked_at)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())"
            " ON CONFLICT (niche_id, platform, handle) DO UPDATE SET"
            "   full_name = EXCLUDED.full_name, bio = EXCLUDED.bio, followers = EXCLUDED.followers,"
            "   profile_pic_url = EXCLUDED.profile_pic_url, last_post_at = EXCLUDED.last_post_at,"
            "   median_likes = EXCLUDED.median_likes, status = EXCLUDED.status,"
            "   reason = EXCLUDED.reason, summary = EXCLUDED.summary, checked_at = NOW()"
            " WHERE suggested_creators.reason = 'no answer'",
            (niche_id, s.get("platform", "instagram"), s["handle"], s["full_name"], s["bio"], s["followers"],
             pic, s["last_post_at"], s["median_likes"], s.get("source_seed"), status, reason, summary),
        )
    conn.commit()


def check_pages(conn, niche_id: str, niche_name: str, own: list[str], pages: list[dict],
                known: set[tuple[str, str]], judge, stats: dict, limit: int) -> None:
    """Rules -> judge -> store, for up to `limit` new pages."""
    now = datetime.now(timezone.utc)
    n = 0
    for s in pages:
        key = (s.get("platform", "instagram"), s["handle"])
        if not s["handle"] or key in known:
            continue
        if n >= limit:
            break
        known.add(key)
        n += 1
        stats["checked"] += 1
        fail = rule_check(s, now)
        if fail:
            status, reason, summary = "rejected", fail, None
        else:
            try:
                v = judge(niche_name, own, s)
            except Exception as exc:  # noqa: BLE001 — retry next run
                log.warning("judge failed for %s: %s", s["handle"], exc)
                continue
            status = "approved" if (v.fits_niche and v.animated) else "rejected"
            reason, summary = v.reason[:300], clean_summary(v.summary)
        pic = copy_avatar(s["handle"], s["pic_url"], key[0]) if status == "approved" else None
        if status == "approved":
            stats["approved"] += 1
        store_page(conn, niche_id, s, status, reason, summary, pic)


def instagram_source(conn, niche_id, niche_name, own, seeds, known, judge, stats) -> None:
    if not seeds:
        return
    related, cost = apify_run(RELATED_ACTOR, {"profiles": seeds, "maxResultsPerProfile": RELATED_PER_SEED,
                                              "enrichProfiles": False})
    stats["apify_usd"] += cost
    stats["found"] += len(related)
    ig_known = {h for p, h in known if p == "instagram"}
    cands = pick_candidates(related, ig_known, MAX_CHECK)
    if not cands:
        return
    seed_of = dict(cands)
    profiles, cost = apify_run(PROFILE_ACTOR, {"usernames": [h for h, _ in cands]})
    stats["apify_usd"] += cost
    now = datetime.now(timezone.utc)
    pages = []
    for p in profiles:
        page = summarize_profile(p, now)
        page["platform"] = "instagram"
        page["source_seed"] = seed_of.get(page["handle"])
        pages.append(page)
    check_pages(conn, niche_id, niche_name, own, pages, known, judge, stats, MAX_CHECK)
    with conn.cursor() as cur:
        cur.execute("UPDATE suggested_creators SET used_as_seed_at = NOW()"
                    " WHERE niche_id = %s AND platform = 'instagram' AND handle = ANY(%s)", (niche_id, seeds))
    conn.commit()


def tiktok_source(conn, niche_id, niche_name, own, used, examples, known, judge, stats, run_id) -> None:
    old = [u[len("tiktok:"):] for u in used if u.startswith("tiktok:")]
    try:
        searches = judge.tiktok_searches(niche_name, examples, old)
    except Exception as exc:  # noqa: BLE001
        log.warning("search writer failed for %s: %s", niche_id, exc)
        searches = []
    if not searches:
        searches = clean_searches([f"animated {niche_name}", f"{niche_name} animation",
                                   f"{niche_name} stick figure", f"{niche_name} cartoon explained"], old, TIKTOK_SEARCHES)
    if not searches:
        return
    with conn.cursor() as cur:
        cur.execute("UPDATE suggest_runs SET seeds = seeds || %s WHERE run_id = %s",
                    (["tiktok:" + q for q in searches], run_id))
    conn.commit()
    items, cost = apify_run(TIKTOK_ACTOR, {"keywords": searches, "maxItems": TIKTOK_ITEMS,
                                           "dateRange": "THIS_MONTH", "sortType": "RELEVANCE",
                                           "location": "US", "includeSearchKeywords": False})
    stats["apify_usd"] += cost
    pages = summarize_tiktok(items)
    stats["found"] += len(pages)
    check_pages(conn, niche_id, niche_name, own, pages, known, judge, stats, OTHER_MAX_CHECK)


def youtube_source(conn, niche_id, niche_name, own, seeds, known, judge, stats) -> None:
    if not seeds:
        return
    items, cost = apify_run(YOUTUBE_ACTOR, {"channels": ["@" + h for h in seeds],
                                            "maxTopicChannels": YOUTUBE_PER_SEED, "relevanceLanguage": "en"})
    stats["apify_usd"] += cost
    pages = summarize_youtube(items)
    stats["found"] += len(pages)
    check_pages(conn, niche_id, niche_name, own, pages, known, judge, stats, OTHER_MAX_CHECK)
    with conn.cursor() as cur:
        cur.execute("UPDATE suggested_creators SET used_as_seed_at = NOW()"
                    " WHERE niche_id = %s AND platform = 'youtube' AND handle = ANY(%s)", (niche_id, seeds))
    conn.commit()


def run_niche(conn, niche_id: str, niche_name: str, judge) -> dict | None:
    with conn.cursor() as cur:
        # Two executions can overlap: the lock + re-check makes the second skip.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('suggest:' || %s))", (niche_id,))
        cur.execute("SELECT 1 FROM suggest_runs WHERE niche_id = %s"
                    "   AND started_at > NOW() - make_interval(hours => %s)", (niche_id, RERUN_AFTER_H))
        if cur.fetchone():
            conn.commit()
            log.info("niche %s already being filled, skipping", niche_id)
            return None
        own = niche_creator_handles(cur, niche_id)
        cur.execute("SELECT coalesce(array_agg(DISTINCT s), '{}') FROM suggest_runs, unnest(seeds) s"
                    " WHERE niche_id = %s", (niche_id,))
        used = set(cur.fetchone()[0] or [])
        cur.execute("SELECT handle FROM suggested_creators WHERE niche_id = %s AND platform = 'instagram'"
                    "   AND status = 'approved' AND used_as_seed_at IS NULL"
                    " ORDER BY followers DESC NULLS LAST LIMIT %s", (niche_id, EXTRA_SEEDS_FROM_POOL))
        pool_seeds = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT platform, handle, used_as_seed_at, coalesce(summary, full_name, handle)"
                    "  FROM suggested_creators WHERE niche_id = %s AND status = 'approved'"
                    " ORDER BY followers DESC NULLS LAST", (niche_id,))
        approved = cur.fetchall()
        # Pages the first deploy stored as "no answer" were never judged: check them again.
        cur.execute("SELECT platform, handle FROM suggested_creators WHERE niche_id = %s"
                    "   AND reason IS DISTINCT FROM 'no answer'", (niche_id,))
        known = {(p, h) for p, h in cur.fetchall()} | {("instagram", h) for h in own}
        seeds = choose_seeds(own, used, pool_seeds)
        yt_seeds = choose_youtube_seeds(
            [h for p, h, u, _ in approved if p == "youtube" and u is None],
            own + [h for p, h, _, _ in approved if p != "youtube"], used)
        examples = [f"@{h} ({p}): {d}" for p, h, _, d in approved[:12]] or ["@" + h for h in own]
        cur.execute("INSERT INTO suggest_runs (niche_id, seeds) VALUES (%s, %s) RETURNING run_id",
                    (niche_id, seeds + ["youtube:@" + h for h in yt_seeds]))
        run_id = cur.fetchone()[0]
    conn.commit()

    stats = {"found": 0, "checked": 0, "approved": 0, "apify_usd": 0.0, "claude_usd": 0.0, "error": None}
    judge_cost_before = getattr(judge, "cost", 0.0)
    errors = []
    sources = [
        ("instagram", lambda: instagram_source(conn, niche_id, niche_name, own, seeds, known, judge, stats)),
        ("tiktok", lambda: tiktok_source(conn, niche_id, niche_name, own, used, examples, known, judge, stats, run_id)),
        ("youtube", lambda: youtube_source(conn, niche_id, niche_name, own, yt_seeds, known, judge, stats)),
    ]
    try:
        for name, fn in sources:
            before = stats["approved"]
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 — one platform failing doesn't stop the others
                conn.rollback()
                errors.append(f"{name}: {type(exc).__name__}: {exc}"[:240])
                log.exception("niche %s %s failed", niche_id, name)
            log.info("niche %s %s: +%s approved", niche_id, name, stats["approved"] - before)
        if not seeds and not yt_seeds:
            errors.append("no instagram/youtube seeds left")
        stats["error"] = "; ".join(errors)[:500] or None
        return stats
    finally:
        stats["claude_usd"] = getattr(judge, "cost", 0.0) - judge_cost_before
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE suggest_runs SET finished_at = NOW(), found = %s, checked = %s, approved = %s,"
                "   apify_usd = %s, claude_usd = %s, error = %s WHERE run_id = %s",
                (stats["found"], stats["checked"], stats["approved"], round(stats["apify_usd"], 4),
                 round(stats["claude_usd"], 4), stats["error"], run_id),
            )
        conn.commit()
        log.info("niche %s: %s", niche_id, json.dumps(stats))


def main() -> int:
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=False) as conn:
        with conn.cursor() as cur:
            todo = niches_to_fill(cur)
        conn.commit()
        judge = Judge()
        backfill_summaries(conn, judge)
        if not todo:
            log.info("every niche has %s+ approved suggestions or ran recently", TARGET)
            return 0
        for niche_id, name, have in todo:
            log.info("filling %s (%s approved)", niche_id, have)
            run_niche(conn, niche_id, name, judge)
    return 0


if __name__ == "__main__":
    sys.exit(main())

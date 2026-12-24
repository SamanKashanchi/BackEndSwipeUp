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
        return r.json(), cost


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
    return None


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
    "You pick Instagram pages to suggest to a faceless creator who makes ANIMATED short videos. "
    "A good suggestion is an active page in the given niche whose reels are animated or drawn: "
    "cartoons, doodles, stick figures, 2D/3D animation, illustrated explainers, motion graphics. "
    "Not good: real people talking, real footage, photo archives, photoreal AI pictures, "
    "news clips, memes made of screenshots, apps or brands selling a product. Be strict."
)


def build_prompt(niche_name: str, examples: list[str], s: dict) -> str:
    labels = "\n".join(f"- {l}" for l in s["post_labels"] if l) or "- (none)"
    caps = "\n".join(f"- {c}" for c in s["captions"] if c) or "- (none)"
    return (
        f"Niche: {niche_name}\n"
        f"Pages already in this niche (style reference): {', '.join('@' + e for e in examples) or '(none)'}\n\n"
        f"Candidate: @{s['handle']} ({s['full_name']})\n"
        f"Category: {s['category'] or '-'}\nFollowers: {s['followers']}\n"
        f"Bio: {s['bio'] or '-'}\n"
        f"Instagram's own labels for its latest posts:\n{labels}\n"
        f"Latest captions:\n{caps}\n\n"
        "The image (if any) is its latest post. Judge it."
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

    def summarize(self, handle: str, full_name: str | None, bio: str | None, reason: str | None) -> str | None:
        resp = self.client.messages.parse(
            model=MODEL, max_tokens=300,
            system="You describe Instagram pages that make animated short videos, for creators looking for inspiration.",
            messages=[{"role": "user", "content": (
                f"Page: @{handle} ({full_name or '-'})\nBio: {bio or '-'}\n"
                f"What a reviewer saw in its posts: {reason or '-'}\n\nWrite the summary.")}],
            output_format=Summary,
        )
        p_in, p_out = PRICES.get(MODEL, (0.0, 0.0))
        self.cost += (resp.usage.input_tokens * p_in + resp.usage.output_tokens * p_out) / 1e6
        return clean_summary(resp.parsed_output.summary) if resp.parsed_output else None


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

def copy_avatar(handle: str, url: str | None) -> str | None:
    """Copy the profile picture to thumbnails/_suggested/ (public read)."""
    if not url:
        return None
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True)
        r.raise_for_status()
        from google.cloud import storage
        path = f"thumbnails/_suggested/instagram_{handle}.jpg"
        blob = storage.Client().bucket(BUCKET).blob(path)
        blob.cache_control = "public, max-age=86400"
        blob.upload_from_string(r.content, content_type="image/jpeg")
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
        cur.execute("SELECT handle FROM suggested_creators WHERE niche_id = %s AND status = 'approved'"
                    "   AND used_as_seed_at IS NULL ORDER BY followers DESC NULLS LAST LIMIT %s",
                    (niche_id, EXTRA_SEEDS_FROM_POOL))
        pool_seeds = [r[0] for r in cur.fetchall()]
        # Pages the first deploy stored as "no answer" were never judged: check them again.
        cur.execute("SELECT handle FROM suggested_creators WHERE niche_id = %s"
                    "   AND reason IS DISTINCT FROM 'no answer'", (niche_id,))
        known = {r[0] for r in cur.fetchall()} | set(own)
        seeds = choose_seeds(own, used, pool_seeds)
        cur.execute("INSERT INTO suggest_runs (niche_id, seeds) VALUES (%s, %s) RETURNING run_id",
                    (niche_id, seeds))
        run_id = cur.fetchone()[0]
    conn.commit()

    stats = {"found": 0, "checked": 0, "approved": 0, "apify_usd": 0.0, "claude_usd": 0.0, "error": None}
    judge_cost_before = getattr(judge, "cost", 0.0)
    try:
        if not seeds:
            stats["error"] = "no seeds left"
            return stats
        related, cost = apify_run(RELATED_ACTOR, {"profiles": seeds, "maxResultsPerProfile": RELATED_PER_SEED,
                                                  "enrichProfiles": False})
        stats["apify_usd"] += cost
        stats["found"] = len(related)
        cands = pick_candidates(related, known, MAX_CHECK)
        if not cands:
            return stats
        seed_of = dict(cands)
        profiles, cost = apify_run(PROFILE_ACTOR, {"usernames": [h for h, _ in cands]})
        stats["apify_usd"] += cost
        now = datetime.now(timezone.utc)
        for p in profiles:
            s = summarize_profile(p, now)
            if not s["handle"] or s["handle"] in known:
                continue
            known.add(s["handle"])
            stats["checked"] += 1
            fail = rule_check(s, now)
            if fail:
                status, reason, summary = "rejected", fail, None
            else:
                try:
                    v = judge(niche_name, own, s)
                    ok = v.fits_niche and v.animated
                    status, reason = ("approved" if ok else "rejected"), v.reason[:300]
                    summary = clean_summary(v.summary)
                except Exception as exc:  # noqa: BLE001 — retry next run
                    log.warning("judge failed for %s: %s", s["handle"], exc)
                    continue
            pic = copy_avatar(s["handle"], s["pic_url"]) if status == "approved" else None
            if status == "approved":
                stats["approved"] += 1
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO suggested_creators (niche_id, platform, handle, full_name, bio, followers,"
                    "   profile_pic_url, last_post_at, median_likes, source_seed, status, reason, summary, checked_at)"
                    " VALUES (%s,'instagram',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())"
                    " ON CONFLICT (niche_id, platform, handle) DO UPDATE SET"
                    "   full_name = EXCLUDED.full_name, bio = EXCLUDED.bio, followers = EXCLUDED.followers,"
                    "   profile_pic_url = EXCLUDED.profile_pic_url, last_post_at = EXCLUDED.last_post_at,"
                    "   median_likes = EXCLUDED.median_likes, status = EXCLUDED.status,"
                    "   reason = EXCLUDED.reason, summary = EXCLUDED.summary, checked_at = NOW()"
                    " WHERE suggested_creators.reason = 'no answer'",
                    (niche_id, s["handle"], s["full_name"], s["bio"], s["followers"], pic,
                     s["last_post_at"], s["median_likes"], seed_of.get(s["handle"]), status, reason, summary),
                )
            conn.commit()
        with conn.cursor() as cur:
            cur.execute("UPDATE suggested_creators SET used_as_seed_at = NOW()"
                        " WHERE niche_id = %s AND handle = ANY(%s)", (niche_id, seeds))
        conn.commit()
        return stats
    except Exception as exc:  # noqa: BLE001 — record and move on
        conn.rollback()
        stats["error"] = f"{type(exc).__name__}: {exc}"[:500]
        log.exception("niche %s failed", niche_id)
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

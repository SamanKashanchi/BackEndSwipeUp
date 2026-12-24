-- ============================================================
-- 0045 — Suggested creators (SwipeUp Animation onboarding)
-- ============================================================
-- A pool of creators to SUGGEST per preset niche. The suggest job
-- (suggest/worker.py) fills it: Instagram "similar accounts" of the niche's
-- creators -> profile check (Apify) -> Claude Haiku judge (bio + recent posts
-- + one thumbnail). Onboarding shows approved rows for the niches a user
-- picked; a tap adds the creator as the user's OWN creator
-- (account_creators, origin 'suggested'). Nothing is added without a tap.
--
-- Separate from preset_niche_creators (those feed the niche directly and
-- are never shown as the user's own creators).
--
-- RLS ON with no policies: only swipeup-api and the job touch these.
-- Safe to re-run.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS suggested_creators (
    niche_id         TEXT        NOT NULL REFERENCES preset_niches(niche_id) ON DELETE CASCADE,
    platform         TEXT        NOT NULL DEFAULT 'instagram',
    handle           TEXT        NOT NULL,
    full_name        TEXT,
    bio              TEXT,
    followers        INTEGER,
    profile_pic_url  TEXT,          -- our own copy (Firebase Storage), never an IG CDN link
    last_post_at     TIMESTAMPTZ,
    median_likes     INTEGER,
    source_seed      TEXT,          -- the page whose "similar accounts" listed it
    status           TEXT        NOT NULL DEFAULT 'candidate'
                     CHECK (status IN ('candidate', 'approved', 'rejected', 'hidden')),
    reason           TEXT,          -- the judge's one-line reason
    used_as_seed_at  TIMESTAMPTZ,   -- set once its own similar accounts were pulled
    checked_at       TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (niche_id, platform, handle)
);
CREATE INDEX IF NOT EXISTS suggested_creators_approved_idx
    ON suggested_creators (niche_id, followers DESC) WHERE status = 'approved';

CREATE TABLE IF NOT EXISTS suggest_runs (
    run_id       BIGSERIAL   PRIMARY KEY,
    niche_id     TEXT        REFERENCES preset_niches(niche_id) ON DELETE CASCADE,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at  TIMESTAMPTZ,
    seeds        TEXT[],
    found        INTEGER     NOT NULL DEFAULT 0,   -- similar accounts returned
    checked      INTEGER     NOT NULL DEFAULT 0,   -- profiles looked up
    approved     INTEGER     NOT NULL DEFAULT 0,
    apify_usd    NUMERIC(10,4) NOT NULL DEFAULT 0,
    claude_usd   NUMERIC(10,4) NOT NULL DEFAULT 0,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS suggest_runs_niche_idx ON suggest_runs (niche_id, started_at DESC);

ALTER TABLE suggested_creators ENABLE ROW LEVEL SECURITY;
ALTER TABLE suggest_runs       ENABLE ROW LEVEL SECURITY;

COMMIT;

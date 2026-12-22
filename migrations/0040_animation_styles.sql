-- ============================================================
-- 0040 — Animation styles (uploaded skills) + renders (SwipeUp Animation)
-- ============================================================
-- 1. animation_styles: ONE uploaded animation skill per channel (a zip with a
--    SKILL.md, e.g. Anmol's "unstuckstick-animation"). The zip lives in Cloud
--    Storage under styles/ (private: no client rule reads that path).
--    Uploading again replaces the row.
-- 2. renders: one Animate run of a Studio project. The animate Cloud Run Job
--    claims queued rows (FOR UPDATE SKIP LOCKED), runs Claude with the
--    channel's skill on the script + voiceover, and stores the MP4.
--
-- RLS ON with no policies: only swipeup-api and the animate job touch these.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS animation_styles (
    account_id    TEXT        PRIMARY KEY REFERENCES accounts(account_id) ON DELETE CASCADE,
    user_id       TEXT        NOT NULL,
    name          TEXT        NOT NULL,              -- skill name from SKILL.md (or file name)
    description   TEXT        NOT NULL DEFAULT '',
    storage_path  TEXT        NOT NULL,              -- styles/{account_id}/{uuid}.zip
    file_count    INT         NOT NULL DEFAULT 0,
    size_bytes    BIGINT      NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE animation_styles ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS renders (
    render_id     UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id    UUID        NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    account_id    TEXT        NOT NULL,
    user_id       TEXT        NOT NULL,
    style_path    TEXT        NOT NULL,              -- the skill zip used (kept if the style changes later)
    status        TEXT        NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'running', 'done', 'failed')),
    step          TEXT        NOT NULL DEFAULT '',   -- last progress note for the app
    video_path    TEXT,                              -- MP4 in Cloud Storage when done
    error         TEXT,
    model         TEXT,
    input_tokens  BIGINT      NOT NULL DEFAULT 0,
    output_tokens BIGINT      NOT NULL DEFAULT 0,
    cost_usd      NUMERIC(8,3) NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at    TIMESTAMPTZ,
    finished_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS renders_project_idx ON renders (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS renders_queued_idx ON renders (created_at) WHERE status = 'queued';
ALTER TABLE renders ENABLE ROW LEVEL SECURITY;

COMMIT;

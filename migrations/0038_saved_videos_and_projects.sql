-- ============================================================
-- 0038 — Saved Reels + Studio projects (SwipeUp Animation)
-- ============================================================
-- Library tabs: Saved · Drafts · Exported.
--
-- 1. saved_videos: the Reels a channel saved in Swipe (Saved tab). Replaces
--    the Firestore users/{uid}/Accounts/{id}/Remix list for the Animation app
--    (the old SwipeUp app keeps using Firestore). The app imports its old
--    Firestore saves once through POST /account/{id}/saved/import.
-- 2. projects: one video being made in Studio = the hub. Always starts from a
--    saved Reel (no "own idea"). status says how far it got:
--    script → voice → visuals → sfx → captions → exported.
--    Drafts tab = status <> 'exported'. Later steps (voiceovers, scenes,
--    exports) get their own tables pointing at project_id.
-- 3. scripts: becomes ONE part of a project, one-to-one (project_id UNIQUE).
--    The niche, idea, source and per-channel columns go: niche is not used
--    for writing scripts any more, and channel/Reel live on the project.
--    Existing scripts (all from a Reel) each become a project.
--
-- RLS ON with no policies: only swipeup-api touches these tables.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS saved_videos (
    account_id  TEXT        NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
    video_id    TEXT        NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    user_id     TEXT        NOT NULL,            -- Firebase UID that saved it
    saved_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (account_id, video_id)
);
CREATE INDEX IF NOT EXISTS saved_videos_account_saved_idx ON saved_videos (account_id, saved_at DESC);
ALTER TABLE saved_videos ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS projects (
    project_id  UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id  TEXT        NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
    user_id     TEXT        NOT NULL,            -- Firebase UID that started it
    video_id    TEXT        NOT NULL REFERENCES videos(video_id) ON DELETE RESTRICT,  -- source Reel
    status      TEXT        NOT NULL DEFAULT 'script'
                CHECK (status IN ('script', 'voice', 'visuals', 'sfx', 'captions', 'exported')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS projects_account_updated_idx ON projects (account_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS projects_video_idx ON projects (video_id);
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;

-- scripts → one part of a project
ALTER TABLE scripts ADD COLUMN IF NOT EXISTS project_id UUID REFERENCES projects(project_id) ON DELETE CASCADE;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_name = 'scripts' AND column_name = 'account_id') THEN
        -- Scripts without a Reel can't become a project (none exist live).
        DELETE FROM scripts WHERE video_id IS NULL AND project_id IS NULL;
        -- Reuse script_id as project_id so the move is one statement each way.
        INSERT INTO projects (project_id, account_id, user_id, video_id, status, created_at, updated_at)
        SELECT script_id, account_id, user_id, video_id, 'script', created_at, updated_at
          FROM scripts WHERE project_id IS NULL
        ON CONFLICT (project_id) DO NOTHING;
        UPDATE scripts SET project_id = script_id WHERE project_id IS NULL;
    END IF;
END $$;

ALTER TABLE scripts ALTER COLUMN project_id SET NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'scripts_project_id_key') THEN
        ALTER TABLE scripts ADD CONSTRAINT scripts_project_id_key UNIQUE (project_id);
    END IF;
END $$;

ALTER TABLE scripts
    DROP COLUMN IF EXISTS account_id,
    DROP COLUMN IF EXISTS user_id,
    DROP COLUMN IF EXISTS source,
    DROP COLUMN IF EXISTS video_id,
    DROP COLUMN IF EXISTS idea,
    DROP COLUMN IF EXISTS preset_niche_id,
    DROP COLUMN IF EXISTS niche_name,
    DROP COLUMN IF EXISTS status;

COMMIT;

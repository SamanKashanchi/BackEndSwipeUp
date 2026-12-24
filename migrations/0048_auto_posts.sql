-- ============================================================
-- 0048 — Auto-posting queue (SwipeUp Animation, via Upload-Post)
-- ============================================================
-- One row per scheduled post that should publish itself. The post itself
-- lives in Firestore (users/{uid}/Accounts/{account_id}/Schedule/{post_id});
-- this table is the queue the 5-minute cron (POST /internal/notifications/run)
-- drains: queued -> sending -> posted | failed, or cancelled.
--
-- Only finished Studio videos can be queued (project_id is required and must
-- belong to the account). The video URL is looked up from the project's
-- render at send time, never taken from the client.
--
-- RLS ON with no policies: only swipeup-api touches it.
-- Safe to re-run.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS auto_posts (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       TEXT        NOT NULL,                 -- Firebase UID
    account_id    TEXT        NOT NULL,                 -- the SwipeUp channel
    post_id       TEXT        NOT NULL,                 -- Firestore Schedule doc id
    project_id    UUID        NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    platforms     TEXT[]      NOT NULL,
    scheduled_at  TIMESTAMPTZ NOT NULL,
    status        TEXT        NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'sending', 'posted', 'failed', 'cancelled')),
    request_id    TEXT,                                 -- Upload-Post async request id
    results       JSONB,                                -- per-platform outcome
    error         TEXT,
    attempts      INT         NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at       TIMESTAMPTZ,
    finished_at   TIMESTAMPTZ,
    UNIQUE (account_id, post_id)
);
CREATE INDEX IF NOT EXISTS auto_posts_due_idx ON auto_posts (status, scheduled_at);
CREATE INDEX IF NOT EXISTS auto_posts_user_idx ON auto_posts (user_id, created_at DESC);
ALTER TABLE auto_posts ENABLE ROW LEVEL SECURITY;

COMMIT;

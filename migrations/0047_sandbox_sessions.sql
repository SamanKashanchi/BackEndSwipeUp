-- ============================================================
-- 0047 — Sandbox sessions for the animate job (user skills run locked in)
-- ============================================================
-- The animate job runs a creator's uploaded skill code. It now runs with no
-- database URL, no Claude key and no storage rights. swipeup-api starts one
-- execution per USER and hands it a random ticket (only its sha256 is stored
-- here). With the ticket the execution can only:
--   * claim that user's queued renders (never anyone else's),
--   * ask Claude through swipeup-api (model and cost cap set by the server),
--   * read its own inputs and write its own outputs (signed URLs).
-- api/sandbox.py uses this table; expires_at is pushed forward while the
-- execution works or waits for chat edits.
-- Needs 0040. Safe to re-run.
-- ============================================================
BEGIN;
CREATE TABLE IF NOT EXISTS sandbox_sessions (
    token_hash  TEXT        PRIMARY KEY,
    user_id     TEXT        NOT NULL,
    render_id   UUID        REFERENCES renders(render_id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS sandbox_sessions_user_idx ON sandbox_sessions (user_id, expires_at DESC);
ALTER TABLE sandbox_sessions ENABLE ROW LEVEL SECURITY;
COMMIT;

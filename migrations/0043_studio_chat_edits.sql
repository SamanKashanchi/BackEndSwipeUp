-- ============================================================
-- 0043 — Studio chat edits (SwipeUp Animation)
-- ============================================================
-- A chat edit is a new render that starts from an earlier render's saved work
-- files (renders/{id}/work.zip): Claude changes only the visuals / sound
-- effects the user asked for and renders again. The newest 'done' render is
-- the video Studio shows; Undo marks the newest edit 'undone', so the one
-- before it shows again. Timeline cuts (edit_segments) carry over to each edit.
-- ============================================================

BEGIN;

ALTER TABLE renders ADD COLUMN IF NOT EXISTS parent_id   UUID REFERENCES renders(render_id) ON DELETE SET NULL;
ALTER TABLE renders ADD COLUMN IF NOT EXISTS instruction TEXT;   -- what the user typed (chat edits only)
ALTER TABLE renders ADD COLUMN IF NOT EXISTS at_sec      REAL;   -- playhead, seconds of the parent's uncut video
ALTER TABLE renders ADD COLUMN IF NOT EXISTS reply       TEXT;   -- Claude's one-line answer shown in the chat

ALTER TABLE renders DROP CONSTRAINT IF EXISTS renders_status_check;
ALTER TABLE renders ADD CONSTRAINT renders_status_check
    CHECK (status IN ('queued', 'running', 'done', 'failed', 'undone'));

COMMIT;

-- ============================================================
-- 0044 — Studio script & voice changes (SwipeUp Animation)
-- ============================================================
-- In Studio the creator can change script lines and the narrator. Apply
-- re-records the changed lines and queues a 'redo' render (parent_id set):
-- Claude moves the shots to the new word timings, redraws the shots of the
-- changed lines, and renders again. Redos have their own limit (not the 10
-- chat changes).
--   kind    NULL = Animate render or chat edit, 'redo' = script/voice change
--   inputs  the script beats + voiceover lines this video was made from, so
--           Undo can put the script and voiceover back
--   changes what the redo changed ({"lines": [i, ...], "voice": bool})
-- Old voiceover mp3s are kept while a render's inputs point at them.
-- ============================================================

BEGIN;

ALTER TABLE renders ADD COLUMN IF NOT EXISTS kind    TEXT CHECK (kind IN ('redo'));
ALTER TABLE renders ADD COLUMN IF NOT EXISTS inputs  JSONB;
ALTER TABLE renders ADD COLUMN IF NOT EXISTS changes JSONB;

COMMIT;

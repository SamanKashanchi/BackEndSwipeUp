-- Studio editor (SwipeUp Animation): a timeline edit saved on top of the
-- Animate render. The original video_path is never touched; the edit is the
-- list of kept segments of the original plus the re-cut MP4.
ALTER TABLE renders ADD COLUMN IF NOT EXISTS edit_segments JSONB;
ALTER TABLE renders ADD COLUMN IF NOT EXISTS edited_path TEXT;
ALTER TABLE renders ADD COLUMN IF NOT EXISTS edited_at TIMESTAMPTZ;

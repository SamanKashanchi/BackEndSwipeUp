-- Kit styles draw their frames on the creator's own device (Animate in the browser).
-- The animate job writes the plan + sound, then the render waits in 'drawing'
-- until the app uploads the drawn video (POST .../animate/{rid}/drawn).
ALTER TABLE renders DROP CONSTRAINT IF EXISTS renders_status_check;
ALTER TABLE renders ADD CONSTRAINT renders_status_check
  CHECK (status IN ('queued', 'running', 'drawing', 'done', 'failed', 'undone'));
ALTER TABLE renders ADD COLUMN IF NOT EXISTS draw JSONB;

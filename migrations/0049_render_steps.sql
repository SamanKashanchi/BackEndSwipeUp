-- 0049: what each Claude step of a render cost (animate/worker.py run_agent -> /sandbox/finish).
-- One JSON object per step: turn, s (seconds in), in, cache_write, cache_read, out, cost (USD),
-- pruned (chars of old history cut before it), tools ("read_file path", "bash command", ...).
ALTER TABLE renders ADD COLUMN IF NOT EXISTS steps JSONB;

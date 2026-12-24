-- ============================================================
-- 0046 — Who may approve animation-skill access in the app
-- ============================================================
-- Adds animate_access.is_admin. Admins see "Access requests" in the
-- Animation app (Profile) and approve people with one tap
-- (GET/POST/DELETE /admin/animate-access in api/animate.py).
-- Make someone an admin (they must already be in animate_access):
--   UPDATE animate_access SET is_admin = TRUE WHERE who = 'name@example.com';
-- Needs 0041. Safe to re-run.
-- ============================================================
BEGIN;
ALTER TABLE animate_access ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE;
COMMIT;

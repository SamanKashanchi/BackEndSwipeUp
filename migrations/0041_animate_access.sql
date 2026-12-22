-- ============================================================
-- 0041 — Who may upload and run an animation skill (until the sandbox exists)
-- ============================================================
-- An uploaded skill is code that the animate job runs. Until that runs in a
-- locked-down sandbox, only listed people may upload a skill or press Animate.
-- who = a Firebase UID or a lowercase email address.
-- Add someone:  INSERT INTO animate_access (who, note) VALUES ('name@example.com', 'Anmol');
-- ============================================================
BEGIN;
CREATE TABLE IF NOT EXISTS animate_access (
    who        TEXT        PRIMARY KEY,
    note       TEXT        NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE animate_access ENABLE ROW LEVEL SECURITY;
COMMIT;

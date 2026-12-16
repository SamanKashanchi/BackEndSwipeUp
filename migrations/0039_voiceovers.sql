-- ============================================================
-- 0039 — Studio Voiceover (SwipeUp Animation, step 2 of 6)
-- ============================================================
-- 1. voice_presets: the voices shown in "Choose a voice". OUR names
--    ("Calm Narrator"), mapped to a provider voice (ElevenLabs voice id).
--    Swapping the provider voice = UPDATE one row, no deploy. A preset with
--    provider_voice_id NULL (or active = false) is hidden in the app.
-- 2. account_voices: the saved voice + speed per channel.
-- 3. voiceover_lines: one audio take per script beat (project_id, beat_index).
--    A redo replaces the row. The mp3 lives in Cloud Storage (storage_path);
--    alignment = per-character timings from ElevenLabs (for Captions later).
-- 4. voice_generations: log of every paid generation (daily caps + cost).
--    No FK on project: the log stays when a project is deleted.
--
-- RLS ON with no policies: only swipeup-api touches these tables.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS voice_presets (
    voice_id          TEXT        PRIMARY KEY,           -- our id, e.g. calm_narrator
    name              TEXT        NOT NULL,
    description       TEXT        NOT NULL DEFAULT '',   -- "Warm · slow · male"
    gender            TEXT        NOT NULL DEFAULT '',
    groups            TEXT[]      NOT NULL DEFAULT '{}', -- calm / energetic / deep / storyteller
    provider          TEXT        NOT NULL DEFAULT 'elevenlabs',
    provider_voice_id TEXT,                              -- NULL = not set up yet (hidden)
    sort              INT         NOT NULL DEFAULT 100,
    active            BOOLEAN     NOT NULL DEFAULT TRUE,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE voice_presets ENABLE ROW LEVEL SECURITY;

INSERT INTO voice_presets (voice_id, name, description, gender, groups, sort) VALUES
    ('calm_narrator',    'Calm Narrator',    'Warm · slow · male',          'male',   '{calm,storyteller}', 10),
    ('warm_guide',       'Warm Guide',       'Gentle · clear · female',     'female', '{calm}',             20),
    ('deep_storyteller', 'Deep Storyteller', 'Low · dramatic · male',       'male',   '{deep,storyteller}', 30),
    ('bright_explainer', 'Bright Explainer', 'Curious · upbeat · female',   'female', '{energetic}',        40),
    ('energetic_host',   'Energetic Host',   'Fast · punchy · male',        'male',   '{energetic}',        50),
    ('wise_elder',       'Wise Elder',       'Deep · slow · male',          'male',   '{deep,calm}',        60),
    ('soft_whisper',     'Soft Whisper',     'Quiet · intimate · female',   'female', '{calm}',             70)
ON CONFLICT (voice_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS account_voices (
    account_id  TEXT          PRIMARY KEY REFERENCES accounts(account_id) ON DELETE CASCADE,
    voice_id    TEXT          NOT NULL REFERENCES voice_presets(voice_id),
    speed       NUMERIC(3,2)  NOT NULL DEFAULT 1.00 CHECK (speed BETWEEN 0.70 AND 1.20),
    updated_at  TIMESTAMPTZ   NOT NULL DEFAULT NOW()
);
ALTER TABLE account_voices ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS voiceover_lines (
    project_id    UUID          NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    beat_index    SMALLINT      NOT NULL CHECK (beat_index BETWEEN 0 AND 9),
    text          TEXT          NOT NULL,            -- the beat text this take was made from
    voice_id      TEXT          NOT NULL REFERENCES voice_presets(voice_id),
    speed         NUMERIC(3,2)  NOT NULL,
    model         TEXT          NOT NULL,
    storage_path  TEXT          NOT NULL,
    duration_sec  REAL,
    alignment     JSONB,
    created_at    TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    PRIMARY KEY (project_id, beat_index)
);
ALTER TABLE voiceover_lines ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS voice_generations (
    id          BIGSERIAL   PRIMARY KEY,
    user_id     TEXT        NOT NULL,
    account_id  TEXT        NOT NULL,
    project_id  UUID,
    beat_index  SMALLINT,
    voice_id    TEXT        NOT NULL,
    model       TEXT        NOT NULL,
    chars       INT         NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS voice_generations_user_idx ON voice_generations (user_id, created_at DESC);
ALTER TABLE voice_generations ENABLE ROW LEVEL SECURITY;

COMMIT;

-- ============================================================
-- 0034 — Preset niches (SwipeUp Animation onboarding)
-- ============================================================
-- A preset niche is a named, fixed list of creators. A channel picks one
-- or more niches and /feed adds the videos of those niches' creators.
-- No embeddings, no classification: a video is "in" a niche only because
-- its creator is on the niche's list.
--
-- Separate from the legacy taxonomy tables (niches, account_niches,
-- creator_niche_affinity), which are left untouched.
--
-- Niche creators are NOT linked through account_creators, so they never
-- show up as a user's own creators. They live in the normal `creators`
-- pool and the acquire job (ContentEngine refresh_creators.py) scrapes
-- them like tracked creators.
--
-- RLS is ON with no policies: only swipeup-api and the Cloud Run job
-- (direct DATABASE_URL connection) touch these tables. Safe to re-run.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS preset_niches (
    niche_id    TEXT        PRIMARY KEY,
    name        TEXT        NOT NULL,
    sort_order  INTEGER     NOT NULL DEFAULT 0,
    active      BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS preset_niche_creators (
    niche_id    TEXT        NOT NULL REFERENCES preset_niches(niche_id) ON DELETE CASCADE,
    creator_id  TEXT        NOT NULL REFERENCES creators(creator_id) ON DELETE CASCADE,
    sort_order  INTEGER     NOT NULL DEFAULT 0,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (niche_id, creator_id)
);
CREATE INDEX IF NOT EXISTS preset_niche_creators_creator_idx
    ON preset_niche_creators (creator_id);

CREATE TABLE IF NOT EXISTS account_preset_niches (
    account_id  TEXT        NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
    niche_id    TEXT        NOT NULL REFERENCES preset_niches(niche_id) ON DELETE CASCADE,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (account_id, niche_id)
);
CREATE INDEX IF NOT EXISTS account_preset_niches_niche_idx
    ON account_preset_niches (niche_id);

ALTER TABLE preset_niches         ENABLE ROW LEVEL SECURITY;
ALTER TABLE preset_niche_creators ENABLE ROW LEVEL SECURITY;
ALTER TABLE account_preset_niches ENABLE ROW LEVEL SECURITY;

-- Seed: the first 5 niches (2026-12-15). All Instagram.

INSERT INTO preset_niches (niche_id, name, sort_order) VALUES
    ('ui_minimalist',         'UI Minimalist',         1),
    ('psychology',            'Psychology',            2),
    ('financial_explanation', 'Financial explanation', 3),
    ('storytime',             'Storytime',             4),
    ('mindset_minimalistic',  'Mindset minimalistic',  5)
ON CONFLICT (niche_id) DO NOTHING;

CREATE TEMP TABLE _preset_seed (niche_id TEXT, handle TEXT, sort_order INTEGER) ON COMMIT DROP;
INSERT INTO _preset_seed (niche_id, handle, sort_order) VALUES
    ('ui_minimalist',         'thedankoe',              1),
    ('psychology',            'psykeeu',                1),
    ('psychology',            'recode_mind_',           2),
    ('psychology',            'yourmindexplaineddaily', 3),
    ('financial_explanation', 'professoroverdraft',     1),
    ('financial_explanation', 'zekoglobal',             2),
    ('financial_explanation', 'ifnomics',               3),
    ('storytime',             'oddhourtales',           1),
    ('storytime',             'traficstory',            2),
    ('storytime',             'quirky.sticky',          3),
    ('mindset_minimalistic',  'visualhustles',          1),
    ('mindset_minimalistic',  'cryothum',               2),
    ('mindset_minimalistic',  'sqmindset',              3);

-- Same id scheme as swipeup-api _make_creator_id: <platform>_<handle>.
INSERT INTO creators (creator_id, platform, handle, origin, status)
SELECT DISTINCT 'instagram_' || handle, 'instagram', handle, 'preset_niche', 'pending'
  FROM _preset_seed
ON CONFLICT (creator_id) DO NOTHING;

INSERT INTO preset_niche_creators (niche_id, creator_id, sort_order)
SELECT niche_id, 'instagram_' || handle, sort_order
  FROM _preset_seed
ON CONFLICT (niche_id, creator_id) DO NOTHING;

COMMIT;

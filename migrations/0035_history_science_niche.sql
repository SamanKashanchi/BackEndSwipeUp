-- ============================================================
-- 0035 — 6th preset niche: History & science stories (2026-12-15)
-- ============================================================
-- Animated stories about history, science and curiosity. Starts with
-- oddsofmind; more creators get added as rows in preset_niche_creators.
-- Applied to live on 2026-12-15. Safe to re-run.
-- ============================================================

BEGIN;

INSERT INTO preset_niches (niche_id, name, sort_order) VALUES
    ('history_science_stories', 'History & science stories', 6)
ON CONFLICT (niche_id) DO NOTHING;

INSERT INTO creators (creator_id, platform, handle, origin, status)
VALUES ('instagram_oddsofmind', 'instagram', 'oddsofmind', 'preset_niche', 'pending')
ON CONFLICT (creator_id) DO NOTHING;

INSERT INTO preset_niche_creators (niche_id, creator_id, sort_order)
VALUES ('history_science_stories', 'instagram_oddsofmind', 1)
ON CONFLICT (niche_id, creator_id) DO NOTHING;

COMMIT;

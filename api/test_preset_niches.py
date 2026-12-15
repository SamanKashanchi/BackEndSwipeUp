"""Tests for preset niche id cleaning (no DB)."""
from preset_niches import clean_niche_ids


def test_clean_drops_empty_and_duplicates_keeps_order():
    assert clean_niche_ids([" psychology", "", "storytime", "psychology", "  "]) == [
        "psychology", "storytime",
    ]


def test_clean_empty():
    assert clean_niche_ids([]) == []

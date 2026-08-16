"""Unit tests for title cleaning and sort-key helpers (no network)."""

from youtube_bulk_uploader.core import (
    clean_display_title,
    normalize_title,
    parse_sort_date,
    parse_sort_part,
    truncate_title,
)


def test_clean_strips_iso_date_and_weekday():
    raw = "1996-01-03 Wed, Honor and Respect, Part 1, Pastor Doug Fisher Part 1"
    assert clean_display_title(raw) == "Honor and Respect, Part 1, Pastor Doug Fisher Part 1"


def test_clean_strips_short_date_and_ampm():
    raw = "01-28-09 AM, New Levels, New Devils, Pastor Doug Fisher Part 1"
    assert clean_display_title(raw) == "New Levels, New Devils, Pastor Doug Fisher Part 1"


def test_clean_strips_list_prefix():
    raw = "1 - Christ-Like Love, Pastor Doug Fisher Part 1"
    assert clean_display_title(raw) == "Christ-Like Love, Pastor Doug Fisher Part 1"


def test_clean_thur_pm_prefix():
    raw = "2020-16-01 Thur. PM. Pastor Doug Fisher, Small Thoughts Part 10"
    cleaned = clean_display_title(raw)
    assert cleaned.startswith("Pastor Doug Fisher")
    assert "Thur" not in cleaned
    assert not cleaned[0].isdigit()


def test_parse_sort_date_iso():
    assert parse_sort_date("2023-07-25 Wed, Father Abraham, Pope") == "2023-07-25"


def test_parse_sort_date_mmddyy():
    assert parse_sort_date("01-28-09 AM, New Levels") == "2009-01-28"


def test_parse_sort_date_unknown():
    assert parse_sort_date("Wrestling with Greater Authority Part 9") == "9999-12-31"


def test_parse_sort_part_from_stem():
    assert parse_sort_part("Foo Part 10") == 10
    assert parse_sort_part("Foo Part 2") == 2
    assert parse_sort_part("Foo #7 Bar") == 7
    assert parse_sort_part("Foo", clip_index=3) == 3


def test_normalize_title_stable():
    a = normalize_title("Discouragement, Pastor Doug Fisher Part 7")
    b = normalize_title("Discouragement (Part 7) | Pastor Doug Fisher #Shorts")
    assert a == b == "discouragement 7"


def test_truncate_title():
    long = "A" * 120
    out = truncate_title(long, limit=100)
    assert len(out) <= 100
    assert out.endswith("…")

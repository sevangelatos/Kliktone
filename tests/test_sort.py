"""Stage 1 checks for sorting.py."""

from __future__ import annotations

from shutterbox.sorting import natural_key


def test_natural_order():
    names = ["DSC_10000.JPG", "DSC_9780.JPG", "DSC_9779.JPG"]
    assert sorted(names, key=natural_key) == [
        "DSC_9779.JPG",
        "DSC_9780.JPG",
        "DSC_10000.JPG",
    ]
    burst = [f"DSC_{n}.JPG" for n in (9491, 9493, 9494, 9495, 9496)]
    assert sorted(burst, key=natural_key) == burst


def test_case_insensitive():
    assert sorted(["b.jpg", "A.jpg"], key=natural_key) == ["A.jpg", "b.jpg"]


def test_tilde_suffix_after_plain():
    names = ["20261215_113840~2.jpg", "20261215_113840.jpg"]
    assert sorted(names, key=natural_key) == [
        "20261215_113840.jpg",
        "20261215_113840~2.jpg",
    ]


def test_non_decimal_digits_sort_as_text():
    """isdigit() accepts superscripts/circled digits that int() rejects;
    such runs must take the text path instead of crashing the sort."""
    assert natural_key("\u00b21.jpg") == [(1, "\u00b2"), (0, 1), (1, ".jpg")]
    names = ["b10.jpg", "\u00b21.jpg", "a2.jpg", "\u24602.jpg"]
    assert sorted(names, key=natural_key) == [
        "a2.jpg",
        "b10.jpg",
        "\u00b21.jpg",
        "\u24602.jpg",
    ]


def test_non_ascii_decimal_digits_still_sort_numerically():
    # Arabic-Indic digits are \d matches that int() accepts: numeric path
    assert natural_key("img\u0666\u0667.jpg") == [(1, "img"), (0, 67), (1, ".jpg")]

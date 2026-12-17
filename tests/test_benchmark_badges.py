"""Vendor badges are self-contained SVG: they parse, say who and what and when, draw the vendor's own
100-square grid, and load nothing from the network (an <img> SVG could not)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from treg import benchmark_badges as bb
from treg import benchmark_pages as bp

NS = "{http://www.w3.org/2000/svg}"


def _parse(svg: str) -> ET.Element:
    return ET.fromstring(svg)


def test_card_says_who_what_when():
    root = _parse(bb.card_svg(bp.badge_for("anymailfinder", "work-email")))
    title = root.find(f"{NS}title").text
    assert "Anymail Finder" in title and "Dec 2026" in title and "1st" in title and "Work email" in title


def test_card_draws_the_vendors_grid():
    svg = bb.card_svg(bp.badge_for("anymailfinder", "work-email"))
    cells = [e for e in _parse(svg).iter(f"{NS}rect") if e.get("class") == "m"]
    assert len(cells) == 100
    assert sum(1 for e in cells if e.get("fill") == bb.LIGHT["right"]) == 59
    assert sum(1 for e in cells if e.get("fill") == bb.LIGHT["wrong"]) == 3


def test_no_remote_references():
    svg = bb.card_svg(bp.badge_for("anymailfinder", "work-email"))
    assert not re.search(r"https?://(?!www\.w3\.org/)", svg)


def test_dark_theme():
    assert bb.DARK["bg"] in bb.card_svg(bp.badge_for("surfe", "phone"), "dark")


def test_neutral_badge_makes_no_claim():
    svg = bb.card_svg(None)
    _parse(svg)
    assert "#" not in svg.split("<title>")[1].split("</title>")[0]


def test_strip():
    root = _parse(bb.strip_svg(bp.badge_for("surfe", "phone")))
    assert root.get("height") == "28"
    assert "Tied 1st" in root.find(f"{NS}title").text


def test_text_is_escaped():
    assert "&amp;" in bb.esc("A & B") and "&lt;" in bb.esc("<x>")


def test_headlines_use_plain_words_not_tie_groups():
    top10 = bp.badge_for("tomba", "people-enrich", "personal-email")
    assert bb._headline(top10) == ("10th", "of 15 vendors")
    joint = bp.badge_for("sixtyfour", "work-email", "linkedin-url")
    assert bb._headline(joint) == ("1st", "tied with 6 others")
    clear = bp.badge_for("anymailfinder", "work-email")
    assert bb._headline(clear) == ("1st", "best of 27 vendors")


def _bg(svg: str) -> str:
    return next(_parse(svg).iter(f"{NS}rect")).get("fill")


def test_only_the_winner_gets_the_trophy_on_a_plain_card():
    clear = bp.badge_for("anymailfinder", "work-email")
    tied = bp.badge_for("surfe", "phone")
    for theme, c in (("light", bb.LIGHT), ("dark", bb.DARK)):
        assert _bg(bb.card_svg(clear, theme)) == c["bg"]
        assert bb.GOLD in bb.card_svg(clear, theme) and bb.GOLD in bb.strip_svg(clear, theme)
        assert bb.GOLD not in bb.card_svg(tied, theme) and bb.GOLD not in bb.strip_svg(tied, theme)


def _trophy_fill(svg: str) -> str | None:
    g = next((e for e in _parse(svg).iter(f"{NS}g") if e.get("class") == "trophy"), None)
    return None if g is None else g.get("fill")


def test_trophy_is_gold_alone_and_ink_when_tied():
    clear = bp.badge_for("anymailfinder", "work-email")
    tied = bp.badge_for("surfe", "phone")
    second = bp.badge_for("sixtyfour", "people-search", "search-description")
    for theme, c in (("light", bb.LIGHT), ("dark", bb.DARK)):
        for draw in (bb.card_svg, bb.strip_svg):
            assert _trophy_fill(draw(clear, theme)) == bb.GOLD
            assert _trophy_fill(draw(tied, theme)) == c["ink"]
            assert _trophy_fill(draw(second, theme)) is None


def test_card_names_the_input_its_count_is_for():
    root = _parse(bb.card_svg(bp.badge_for("sixtyfour", "people-enrich", "name-company-domain")))
    shown = [t.text for t in root.iter(f"{NS}text")]
    assert "Name + company domain" in shown and "best of 13 vendors" in shown


def test_card_without_grid():
    badge = bp.badge_for("anymailfinder", "work-email")
    svg = bb.card_svg(badge, grid=False)
    _parse(svg)
    assert not [e for e in _parse(svg).iter(f"{NS}rect") if e.get("class") == "m"]
    assert "best of 27 vendors" in svg


def test_pixel_face_draws_tied():
    assert all(ch in bb.GLYPHS for ch in "Tied 1st 2nd 3rd 10th")

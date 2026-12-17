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


def test_card_is_a_short_ribbon_without_answer_grid():
    root = _parse(bb.card_svg(bp.badge_for("anymailfinder", "work-email")))
    assert (root.get("width"), root.get("height")) == ("336", "92")
    assert not [e for e in root.iter(f"{NS}rect") if e.get("class") == "m"]


def test_vendor_logo_has_round_corners():
    root = _parse(bb.card_svg(bp.badge_for("anymailfinder", "work-email")))
    image = next(e for e in root.iter(f"{NS}image") if not (e.get("class") or "").startswith("trophy"))
    clip = image.get("clip-path")
    assert clip and next(root.iter(f"{NS}clipPath")).find(f"{NS}rect").get("rx")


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
    root = _parse(bb.strip_svg(bp.badge_for("aiark", "people-search", "job-title-no-company")))
    assert root.get("height") == "34"
    assert "Tied 1st" in root.find(f"{NS}title").text


def test_text_is_escaped():
    assert "&amp;" in bb.esc("A & B") and "&lt;" in bb.esc("<x>")


def test_headlines_use_plain_words_not_tie_groups():
    top10 = bp.badge_for("leadmagic", "work-email")
    assert bb._headline(top10) == ("8th", "of 27 vendors")
    bottom_half = bp.badge_for("tomba", "people-enrich", "personal-email")
    assert bottom_half.kind != "rank"
    joint = bp.badge_for("aiark", "people-search", "job-title-no-company")
    assert bb._headline(joint) == ("1st", "tied with 1 other")
    clear = bp.badge_for("anymailfinder", "work-email")
    assert bb._headline(clear) == ("1st", "best of 27 vendors")


def _bg(svg: str) -> str:
    return next(_parse(svg).iter(f"{NS}rect")).get("fill")


def test_only_the_winner_gets_the_trophy_on_a_plain_card():
    clear = bp.badge_for("anymailfinder", "work-email")
    tied = bp.badge_for("surfe", "phone")
    for theme, c in (("light", bb.LIGHT), ("dark", bb.DARK)):
        assert _bg(bb.card_svg(clear, theme)) == c["bg"] == _bg(bb.card_svg(tied, theme))
        assert _trophy_kind(bb.card_svg(clear, theme)) == "gold" == _trophy_kind(bb.strip_svg(clear, theme))


def _trophy_kind(svg: str) -> str | None:
    pic = next((e for e in _parse(svg).iter(f"{NS}image") if (e.get("class") or "").startswith("trophy")), None)
    if pic is None:
        return None
    assert pic.get("href").startswith("data:image/png;base64,")
    return pic.get("class").split()[1]


def test_trophy_is_gold_alone_and_muted_gold_when_tied():
    clear = bp.badge_for("anymailfinder", "work-email")
    tied = bp.badge_for("aiark", "people-search", "job-title-no-company")
    second = bp.badge_for("sixtyfour", "people-search", "search-description")
    for theme in ("light", "dark"):
        for draw in (bb.card_svg, bb.strip_svg):
            assert _trophy_kind(draw(clear, theme)) == "gold"
            assert _trophy_kind(draw(tied, theme)) == "tied"
            assert _trophy_kind(draw(second, theme)) is None


def test_tied_badges_draw_the_muted_gold_trophy():
    assert bb.TROPHIES["tied"] == "trophy-tied.png"


def test_trophy_pictures_stay_small():
    for kind in ("gold", "tied"):
        assert len(bb._trophy_uri(kind)) < 5000


def test_card_names_the_input_its_count_is_for():
    root = _parse(bb.card_svg(bp.badge_for("sixtyfour", "people-enrich", "name-company-domain")))
    shown = [t.text for t in root.iter(f"{NS}text")]
    assert "Name + company domain" in shown and "best of 13 vendors" in shown


def test_pixel_face_draws_tied():
    assert all(ch in bb.GLYPHS for ch in "Tied 1st 2nd 3rd 10th")

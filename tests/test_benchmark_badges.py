"""Vendor badge previews and public embeds share the same self-contained artwork."""

from __future__ import annotations

import base64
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


def test_card_matches_vendor_hero_without_answer_grid():
    root = _parse(bb.card_svg(bp.badge_for("anymailfinder", "work-email")))
    assert (root.get("width"), root.get("height")) == ("350", "154")
    assert not [e for e in root.iter(f"{NS}rect") if e.get("class") == "m"]


def test_vendor_logo_has_round_corners():
    root = _parse(bb.card_svg(bp.badge_for("anymailfinder", "work-email")))
    image = next(e for e in root.iter(f"{NS}image") if not (e.get("class") or "").startswith("trophy"))
    clip = image.get("clip-path")
    assert clip and root.find(f".//{NS}clipPath[@id='lg']/{NS}rect").get("rx")


def test_no_remote_references():
    svg = bb.card_svg(bp.badge_for("anymailfinder", "work-email"))
    assert not re.search(r"https?://(?!www\.w3\.org/)", svg)


def test_dark_theme():
    assert bb.DARK["bg"] in bb.card_svg(bp.badge_for("surfe", "phone"), "dark")


def test_neutral_badge_makes_no_claim():
    svg = bb.card_svg(None)
    _parse(svg)
    assert "#" not in svg.split("<title>")[1].split("</title>")[0]


def test_ticket_is_portrait_and_identifies_ties():
    root = _parse(bb.strip_svg(bp.badge_for("aiark", "people-search", "job-title-no-company")))
    assert (root.get("width"), root.get("height")) == ("222", "254")
    assert "Tied 1st" in root.find(f"{NS}title").text


def test_text_is_escaped():
    assert "&amp;" in bb.esc("A & B") and "&lt;" in bb.esc("<x>")


def test_badges_keep_the_hero_headline_and_vendor_count():
    results = [
        (bp.badge_for("leadmagic", "work-email"), "8th", "of 27 vendors"),
        (bp.badge_for("aiark", "people-search", "job-title-no-company"), "Tied 1st", "of 23 vendors"),
        (bp.badge_for("anymailfinder", "work-email"), "1st", "of 27 vendors"),
        (bp.badge_for("aiark", "company-search", "structured-filters"), "83.8", "net score"),
    ]
    for badge, headline, caption in results:
        for draw in (bb.card_svg, bb.strip_svg):
            svg = _parse(draw(badge))
            assert headline in svg.find(f"{NS}title").text
            assert caption in [t.text for t in svg.iter(f"{NS}text")]


def _trophy_kind(svg: str) -> str | None:
    pic = next((e for e in _parse(svg).iter(f"{NS}image") if (e.get("class") or "").startswith("trophy")), None)
    if pic is None:
        return None
    assert pic.get("href").startswith("data:image/svg+xml;base64,")
    assert ("saturate" in pic.get("style", "")) == ("tied" in pic.get("class"))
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


def test_shareable_trophy_is_the_same_pixel_art_as_the_podium():
    assert base64.b64decode(bb._cup_uri().split(",")[1]) == (bp.DATA.parent / "podium-cup.svg").read_bytes()
    assert len(bb._cup_uri()) < 5000


def test_non_winners_show_their_test_icon_in_both_formats():
    for slug in bp.BOARDS:
        board = bp.boards(slug)[0]
        row = next(r for r in bp.best_rows(board) if r.rank_num != 1)
        badge = bp.badge_for(row.vendor, slug, board.input_slug)
        for draw in (bb.card_svg, bb.strip_svg):
            assert bb.test_icon(slug, 40) in draw(badge)
            assert _trophy_kind(draw(badge)) is None


def test_card_names_the_input_its_count_is_for():
    root = _parse(bb.card_svg(bp.badge_for("sixtyfour", "people-enrich", "name-company-domain")))
    shown = [t.text for t in root.iter(f"{NS}text")]
    assert "Name + company domain" in shown and "of 13 vendors" in shown


def test_card_and_strip_identify_each_input_in_both_themes():
    for slug in bp.BOARDS:
        for board in bp.boards(slug):
            badge = bp.badge_for(board.rows[0].vendor, slug, board.input_slug)
            for draw in (bb.card_svg, bb.strip_svg):
                for theme, colors in (("light", bb.LIGHT), ("dark", bb.DARK)):
                    svg = _parse(draw(badge, theme))
                    labels = [t.text for t in svg.iter(f"{NS}text")]
                    assert labels[labels.index("via") + 1] == board.input_label
                    assert f"via {board.input_label}" in svg.find(f"{NS}title").text
                    assert any(r.get("fill") == colors["mint"] for r in svg.iter(f"{NS}rect"))
    for draw in (bb.card_svg, bb.strip_svg):
        assert ">via<" not in draw(None)


def test_pixel_face_covers_ranks_awards_and_scores():
    assert all(ch in bb.GLYPHS for ch in "Tied 1st 2nd 3rd 10th Cheapest Fastest -45.6789")

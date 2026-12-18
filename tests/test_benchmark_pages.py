"""The benchmark model: boards in page order, ranks read from the published labels, awards that skip
missing numbers, and one badge per vendor per board."""

from __future__ import annotations

from treg import benchmark_pages as bp


def test_board_order():
    assert list(bp.BOARDS) == ["work-email", "personal-email", "phone", "people-search", "people-enrich",
                               "company-search", "company-enrich"]


def test_default_input_is_site_order():
    assert bp.board("phone").input_label == "LinkedIn URL"
    assert bp.board("work-email").input_label == "Name + company domain"
    assert bp.board("phone", "name-company-domain").input_label == "Name + company domain"


def test_rank_parsing():
    assert bp.parse_rank("=1") == (1, True)
    assert bp.parse_rank("4") == (4, False)
    assert bp.parse_rank(None) == (None, False)


def test_badge_rank():
    assert bp.badge_for("anymailfinder", "work-email").headline == "1st"
    assert bp.badge_for("surfe", "phone").headline == "1st"
    tie = bp.badge_for("aiark", "people-search", "job-title-no-company")
    assert tie.headline == "Tied 1st" and bp.tied(tie) == 2


def test_only_the_same_score_ties():
    for slug in bp.BOARDS:
        for b in bp.boards(slug):
            rows = bp.best_rows(b)
            for r in rows:
                higher = {o.vendor for o in rows if o.vendor != r.vendor and round(o.net, 1) > round(r.net, 1)}
                same = any(o.vendor != r.vendor and round(o.net, 1) == round(r.net, 1) for o in rows)
                assert (r.rank_num, r.joint) == (1 + len(higher), same)


def test_awards_skip_missing():
    assert bp.awards(bp.board("company-search"))["fastest"] is None
    for slug in bp.BOARDS:
        for b in bp.boards(slug):
            cheap = bp.awards(b)["cheapest"]
            assert cheap is None or cheap.cost not in (None, 0)


def test_one_badge_row_per_vendor_with_two_rows():
    b = bp.board("people-enrich", "name-company-domain")
    vendors = [r.vendor for r in b.rows]
    twice = {v for v in vendors if vendors.count(v) > 1}
    assert twice
    best = bp.best_rows(b)
    for v in twice:
        assert len([r for r in best if r.vendor == v]) == 1


def test_grid():
    assert bp.grid(58.8, 3.1) == (59, 3)
    assert bp.grid(99.6, 0.6) == (99, 1)
    assert bp.grid(None, None) == (0, 0)


def test_unknown():
    assert bp.board("nope") is None
    assert bp.board("work-email", "nope") is None
    assert bp.badge_for("nope", "work-email") is None


def test_vendor_results_cover_every_row():
    res = bp.vendor_results("anymailfinder")
    assert {b.slug for b, _ in res} == {"work-email"}
    assert len(res) == 2


def test_month_and_names():
    assert bp.month() == "Dec 2026"
    assert bp.name("anymailfinder") == "Anymail Finder"


def test_top_n_badges_match_the_real_position():
    for slug in bp.BOARDS:
        for b in bp.boards(slug):
            rows = bp.best_rows(b)
            for r in rows:
                badge = bp.badge_for(r.vendor, slug, b.input_slug)
                place = 1 + sum(o.net > r.net for o in rows)
                if badge.kind == "rank" and badge.headline[0].isdigit():
                    assert badge.headline == bp.ordinal(place), (slug, b.input_slug, r.vendor, place)
                if badge.headline == "1st":
                    assert place == 1, (slug, b.input_slug, r.vendor)
    last = bp.badge_for("tomba", "work-email", "linkedin-url")
    assert last.kind != "rank"


def test_vendor_badges_strongest_first():
    def key(x):
        if x.kind == "rank":
            tier = (0, 0) if x.headline == "1st" else (1, 0) if x.headline == "Tied 1st" else (2, bp.badge_place(x)[0])
        else:
            tier = (4, 0) if x.kind == "award" else (5, 0)
        return (*tier, -x.row.net)

    for v in bp.vendors():
        got = bp.vendor_badges(v)
        assert got == sorted(got, key=key), v
        assert len({(x.board.slug, x.board.input_slug) for x in got}) == len(got), v
    assert bp.vendor_badges("sixtyfour")[0].headline == "1st"


def test_place_counts_other_vendors_ahead():
    for slug in bp.BOARDS:
        for b in bp.boards(slug):
            rows = bp.best_rows(b)
            for r in b.rows:
                pos, n = bp.place(b, r)
                assert n == len(rows)
                assert pos == 1 + sum(o.net > r.net for o in rows if o.vendor != r.vendor)
                assert 1 <= pos <= n


def test_a_rank_claim_needs_the_top_ten_and_the_top_half():
    assert bp.good_place(1, 1) and bp.good_place(1, 3)
    assert bp.good_place(2, 4) and not bp.good_place(3, 4) and not bp.good_place(4, 4)
    assert not bp.good_place(2, 3)
    assert bp.good_place(10, 20) and not bp.good_place(11, 30)
    for x in bp.vendor_badges("companyenrich"):
        if x.kind == "rank":
            assert bp.good_place(*bp.badge_place(x))
    last = next(x for x in bp.vendor_badges("companyenrich") if x.board.slug == "people-search")
    assert last.kind != "rank"

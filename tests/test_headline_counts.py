"""The catalog's size on the front door is generated, never typed (`catalog_store.headline_counts`)."""
from scripts import og_images
from treg.domain.catalog import store as catalog_store


def test_headline_counts_round_down_and_skip_routed():
    cat = catalog_store.Catalog()
    for i in range(3218):
        cat.by_id[f"p{i % 69}.e{i}"] = {"id": f"p{i % 69}.e{i}", "provider": f"p{i % 69}"}
    for i in range(75):
        cat.by_id[f"treg.r{i}"] = {"id": f"treg.r{i}", "provider": "treg", "kind": "routed"}
    assert catalog_store.headline_counts(cat) == ("3,200+", "60+")


def test_site_share_card_uses_the_catalog_headline(monkeypatch):
    monkeypatch.setattr(catalog_store, "headline_counts", lambda _: ("9,800+", "150+"))
    card, = og_images.GROUPS["site"]()
    html = og_images.LAYOUTS[card["layout"]](card)
    assert "9,800+ tools" in html
    assert "9,800+ endpoints" in html
    assert og_images.out_file(card["path"]) == og_images.WEB / "media" / "og.png"

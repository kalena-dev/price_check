"""Tests for expanded prebuilt desktop support, UX embeds, and BuyRAM monitor."""

from __future__ import annotations

import argparse
from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock

from bs4 import BeautifulSoup

import buyram_monitor
import watcher
from notifier.discord import (
    build_alert_digest_embed,
    build_digest_embeds,
    build_embed,
    clean_listing_title,
)
from ranking import digest_snapshot, estimate_fair_value, rank_listings, value_rating
from retailers._availability import (
    fetch_bestbuy_batch_availability,
    parse_bestbuy_ecomm_availability,
)
from retailers._components import (
    is_modern_desktop_cpu,
    looks_like_prebuilt,
    normalize_desktop_cpu,
    normalize_gpu,
    parse_storage_label,
)
from retailers.base import Listing
from retailers.bestbuy_prebuilts import BestBuyPrebuilts
from retailers.canadacomputers_prebuilts import CanadaComputersPrebuilts
from retailers.memoryexpress_prebuilts import MemoryExpressPrebuilts
from retailers.newegg_prebuilts import NeweggPrebuilts
from retailers.redflagdeals_prebuilts import RedFlagDealsPrebuilts
from store.sqlite import Store


def _prebuilt(
    sku: str,
    price: str,
    *,
    cpu: str = "7800X3D",
    gpu: str = "RTX 5070",
    ram_gb: int = 32,
    retailer: str = "bestbuy_prebuilts",
    availability: str = "in_stock",
    title: str | None = None,
) -> Listing:
    return Listing(
        retailer=retailer,
        sku=sku,
        url=f"https://example.com/{sku}",
        title=title or f"Lenovo Legion Tower 5i Desktop - {gpu}, Ryzen 7 {cpu}, {ram_gb}GB DDR5, 2TB NVMe SSD",
        cpu=cpu,
        ram_gb=ram_gb,
        gpu=gpu,
        price_cad=Decimal(price),
        image_url="https://example.com/img.jpg",
        condition="new",
        product_type="prebuilt",
        availability=availability,
    )


def test_component_helpers_cover_towers_modern_cpus_gpus_and_storage() -> None:
    assert looks_like_prebuilt(
        "Lenovo Legion Tower 5i Desktop- RTX 5060 Ti, Intel Core Ultra 7 265F, 32GB Memory, 1TB SSD"
    )
    assert looks_like_prebuilt("Acer Predator Orion 6000 RTX 5070 Core Ultra 7 265KF")
    assert looks_like_prebuilt("ASUS ROG G16CH RTX 4070", trusted_category=True)
    assert not looks_like_prebuilt("MSI GeForce RTX 5070 Graphics Card", trusted_category=True)
    assert not looks_like_prebuilt("Lenovo Legion Pro 7i Gaming Laptop RTX 5080", trusted_category=True)

    assert normalize_desktop_cpu("Intel Core Ultra 7 Processor 265F") == "265F"
    assert normalize_gpu("NVIDIA GeForce RTX 4070 Ti Super 16GB") == "RTX 4070 Ti Super"
    assert normalize_gpu("AMD Radeon RX 7900 XTX 24GB") == "RX 7900 XTX"
    assert parse_storage_label("32GB RAM, 2TB NVMe SSD, Win 11") == "2 TB SSD"
    assert parse_storage_label("16GB RAM, 512GB SSD") == "512 GB SSD"

    assert is_modern_desktop_cpu("9800X3D")
    assert is_modern_desktop_cpu("7800X3D")
    assert is_modern_desktop_cpu("8400F")
    assert is_modern_desktop_cpu("265F")
    assert is_modern_desktop_cpu("14700F")
    assert is_modern_desktop_cpu("5700X3D")
    assert not is_modern_desktop_cpu("6700")
    assert not is_modern_desktop_cpu("8400")
    assert not is_modern_desktop_cpu("8700")
    assert not is_modern_desktop_cpu("11700F")
    assert not is_modern_desktop_cpu("3700X")


def test_bestbuy_batch_availability_parses_shipping_and_pickup() -> None:
    assert parse_bestbuy_ecomm_availability({
        "shipping": {"status": "InStock", "purchasable": True},
        "pickup": {"status": "NotAvailable", "purchasable": False},
    }) == "in_stock"
    assert parse_bestbuy_ecomm_availability({
        "shipping": {"status": "SoldOutOnline", "purchasable": False},
        "pickup": {"status": "NotAvailable", "purchasable": False},
    }) == "out_of_stock"
    # Online-only item with unknown shipping status and unavailable pickup must not be OOS.
    assert parse_bestbuy_ecomm_availability({
        "shipping": {"status": "Backorder"},
        "pickup": {"status": "NotAvailable", "purchasable": False},
    }) == "unknown"

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "availabilities": [
                    {
                        "sku": "19823933",
                        "shipping": {"status": "InStock", "purchasable": True},
                        "pickup": {"status": "NotAvailable", "purchasable": False},
                    },
                    {
                        "sku": "99999999",
                        "shipping": {"status": "SoldOutOnline", "purchasable": False},
                        "pickup": {"status": "NotAvailable", "purchasable": False},
                    },
                ]
            }

    class FakeClient:
        def get(self, _url, params):
            assert "19823933" in params["skus"]
            return FakeResp()

    mapped = fetch_bestbuy_batch_availability(FakeClient(), ["19823933", "99999999"])
    assert mapped == {"19823933": "in_stock", "99999999": "out_of_stock"}


def test_new_prebuilt_retailer_parsers() -> None:
    # Best Buy Legion Tower (previously rejected by looks_like_prebuilt!)
    bb = BestBuyPrebuilts()._parse_product({
        "sku": "19823933",
        "name": "Lenovo Legion Tower 5i Desktop- RTX 5060 Ti, Intel Core Ultra 7 265F, 32GB Memory, 1TB SSD",
        "primaryParentCategoryId": "30441",
        "salePrice": 2299.99,
        "productUrl": "/en-ca/product/legion-tower/19823933",
    })
    assert bb is not None and bb.cpu == "265F" and bb.gpu == "RTX 5060 Ti" and bb.ram_gb == 32

    # Newegg prebuilt JSON card
    newegg = NeweggPrebuilts()._parse_product({
        "ItemCell": {
            "Item": "83-360-574",
            "Subcategory": {"SubcategoryDescription": "Gaming Desktops"},
            "Description": {
                "Title": "ABS Cyclone Ruby Gaming PC - AMD Ryzen 7 7800X3D - RTX 5070 - 32GB DDR5 - 1TB SSD"
            },
            "UnitCost": 1999.99,
            "Instock": True,
        }
    })
    assert newegg is not None
    assert newegg.product_type == "prebuilt"
    assert newegg.cpu == "7800X3D" and newegg.gpu == "RTX 5070" and newegg.ram_gb == 32
    assert newegg.availability == "in_stock"
    assert newegg.url == "https://www.newegg.ca/p/N82E16883360574"

    # Newegg rejects graphics cards
    assert NeweggPrebuilts()._parse_product({
        "ItemCell": {
            "Item": "14-126-700",
            "Subcategory": {"SubcategoryDescription": "Desktop Graphics Cards"},
            "Description": {"Title": "ASUS RTX 5070 Desktop Graphics Card Ryzen 7 7800X3D"},
            "UnitCost": 899.99,
        }
    }) is None

    # Canada Computers prebuilt HTML card
    cc_soup = BeautifulSoup("""
    <div class="product-desc-box">
      <a class="product-desc" href="/en/gaming-desktops/265432/armoury-gaming-pc.html">
        <span class="product-desc-title">Armoury Gaming PC AMD Ryzen 7 9800X3D, RTX 5070 Ti, 32GB DDR5, 2TB SSD</span>
      </a>
      <span class="c-DA0000">$2,499.99</span>
      <button>Add to Cart</button>
    </div>
    """, "html.parser")
    cc = CanadaComputersPrebuilts()._parse_card(cc_soup.select_one(".product-desc-box"))
    assert cc is not None and cc.sku == "265432" and cc.cpu == "9800X3D" and cc.gpu == "RTX 5070 Ti"
    assert cc.availability == "in_stock"

    # Memory Express prebuilt HTML card
    me_soup = BeautifulSoup("""
    <div class="c-shca-icon-item" data-product-id="MX00131234">
      <div class="c-shca-icon-item__name">
        <a href="/Products/MX00131234">MSI Codex R2 Gaming Desktop, Core i7-14700F, RTX 5070, 32GB RAM, 2TB SSD</a>
      </div>
      <div class="c-shca-icon-item__price">$2,199.99</div>
      <div>In Stock</div>
    </div>
    """, "html.parser")
    me = MemoryExpressPrebuilts()._parse_card(me_soup.select_one(".c-shca-icon-item"))
    assert me is not None and me.sku == "MX00131234" and me.cpu == "14700F" and me.gpu == "RTX 5070"
    assert me.availability == "in_stock"

    # RedFlagDeals prebuilt post
    rfd_soup = BeautifulSoup("""
    <div class="post_subject">
      <a class="post_subject_link" href="/costco-msi-aegis-gaming-desktop-2754321/">
        [Costco] MSI Aegis Gaming Desktop Ryzen 7 7800X3D RTX 5070 32GB DDR5 $1,899
      </a>
    </div>
    """, "html.parser")
    rfd = RedFlagDealsPrebuilts()._parse_post(rfd_soup.select_one(".post_subject"))
    assert rfd is not None and rfd.sku == "2754321" and rfd.cpu == "7800X3D" and rfd.gpu == "RTX 5070"
    assert rfd.price_cad == Decimal("1899")


def test_legacy_marketplace_prebuilt_scores_below_modern_rig() -> None:
    modern = _prebuilt("MOD", "1599", cpu="7800X3D", gpu="RTX 5060", ram_gb=32)
    legacy = _prebuilt("OLD", "1229", cpu="8400", gpu="RTX 5050", ram_gb=16)
    modern_fair, modern_idx, _ = estimate_fair_value(modern)
    legacy_fair, legacy_idx, _ = estimate_fair_value(legacy)
    assert modern_fair > legacy_fair
    assert modern_idx > legacy_idx


def test_digest_and_alert_ux_embeds_are_well_formed() -> None:
    deals = rank_listings(
        [
            _prebuilt("PC1", "1799", cpu="7800X3D", gpu="RTX 5070"),
            _prebuilt("PC2", "2199", cpu="9800X3D", gpu="RTX 5070 Ti"),
            _prebuilt("PC3", "1499", cpu="14400F", gpu="RTX 5060"),
            _prebuilt("PC4", "2599", cpu="9800X3D", gpu="RTX 5080"),
        ],
        product_type="prebuilt",
    )
    digest = build_digest_embeds(deals, "prebuilt", spotlight_count=2)
    assert len(digest) == 3  # 1 overview leaderboard + 2 spotlights
    assert "Top 4 Prebuilt Desktops" in digest[0]["title"]
    assert "🥇" in digest[0]["description"]
    assert digest[1]["title"].startswith("#1 Prebuilt value")
    assert digest[2]["title"].startswith("#2 Prebuilt value")

    alert = build_embed(deals[0].listing, "DROP", Decimal("2999.00"))
    assert "PREBUILT DESKTOP" in alert["author"]["name"]
    assert deals[0].listing.gpu in alert["title"]
    assert "↓" in alert["title"]
    assert any(f["name"] == "Storage" and f["value"] == "2 TB SSD" for f in alert["fields"])

    summary = build_alert_digest_embed([
        (deals[0].listing, "NEW", None),
        (deals[1].listing, "DROP", Decimal("2499.00")),
    ])
    assert "2 New Deals & Drops" in summary["title"]
    assert "Prebuilt Desktops" in summary["description"]
    assert clean_listing_title("ASUS ROG - Only at Best Buy, Win 11 Home, 1-Year Warranty") == "ASUS ROG"
    assert value_rating(Decimal("125"))[0] == "🔥"


def test_watcher_fires_prebuilt_alerts_and_posts_daily_digest(tmp_path, monkeypatch) -> None:
    modern_pc = _prebuilt("MOD1", "1899", cpu="7800X3D", gpu="RTX 5070")
    legacy_pc = _prebuilt("OLD1", "1299", cpu="8400", gpu="RTX 5070")

    class FakePrebuilts:
        def search(self, _):
            return [modern_pc, legacy_pc]

    monkeypatch.setattr(watcher, "load_config", lambda _: {
        "watch_tiers": {"mid": {"max_price_cad": 1500, "cpus": ["8845HS"]}},
        "prebuilt_watch_tiers": {"mid_high": {"max_price_cad": 2000, "gpus": ["RTX 5070"]}},
        "prebuilt_require_modern_cpu": True,
        "retailers": [],
        "prebuilt_retailers": ["bestbuy_prebuilts"],
        "ranking": {"presentation": "digest", "post_daily": True, "spotlight_count": 2},
    })
    monkeypatch.setattr(watcher, "load_retailer", lambda *_: FakePrebuilts())
    posted: list[list[dict]] = []
    monkeypatch.setattr(watcher.notifier, "post", lambda _url, embeds: posted.append(embeds))
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.com/webhook")

    db = tmp_path / "watcher.db"
    args = argparse.Namespace(
        config="unused", db=db, retailer=None, dry_run=False, debug=False, digest_preview=False
    )
    assert watcher.run(args) == 0

    # Call 1: single NEW alert for modern_pc (legacy_pc blocked by prebuilt_require_modern_cpu)
    # Call 2: daily prebuilt digest (overview + spotlights)
    assert len(posted) == 2
    assert len(posted[0]) == 1
    assert "PREBUILT DESKTOP" in posted[0][0]["author"]["name"]
    assert "Top 2 Prebuilt Desktops" in posted[1][0]["title"]
    with Store(db) as store:
        assert not store.daily_ranking_due()
        assert store.get_digest_snapshot("prebuilt") is not None


def test_digest_skips_unchanged_and_highlights_whats_new_per_device(tmp_path, monkeypatch) -> None:
    laptop_a = Listing(
        retailer="bestbuy_ca", sku="LAP1", url="https://example.com/lap1",
        title="ASUS ROG Strix 16 Ryzen 9 8945HX RTX 5070 32GB 1TB SSD",
        cpu="8945HX", ram_gb=32, gpu="RTX 5070", price_cad=Decimal("1999.00"),
        image_url=None, condition="new", product_type="laptop", availability="in_stock",
    )
    laptop_b = Listing(
        retailer="bestbuy_ca", sku="LAP2", url="https://example.com/lap2",
        title="Lenovo Legion 5 16 Ryzen 7 8845HS RTX 5060 16GB 1TB SSD",
        cpu="8845HS", ram_gb=16, gpu="RTX 5060", price_cad=Decimal("1499.00"),
        image_url=None, condition="new", product_type="laptop", availability="in_stock",
    )
    pc_a = _prebuilt("PC1", "1899", cpu="7800X3D", gpu="RTX 5070")

    current_laptops = [laptop_a]
    current_prebuilts = [pc_a]

    class FakeRetailer:
        def __init__(self, kind: str):
            self.kind = kind

        def search(self, _):
            return list(current_laptops if self.kind == "laptop" else current_prebuilts)

    monkeypatch.setattr(watcher, "load_config", lambda _: {
        "watch_tiers": {"mid": {"max_price_cad": 1400, "cpus": ["8845HS", "8945HX"]}},
        "prebuilt_watch_tiers": {"mid_high": {"max_price_cad": 1700, "gpus": ["RTX 5070"]}},
        "prebuilt_require_modern_cpu": True,
        "retailers": ["bestbuy_ca"],
        "prebuilt_retailers": ["bestbuy_prebuilts"],
        "ranking": {
            "presentation": "digest",
            "post_daily": True,
            "only_on_change": True,
            "spotlight_count": 2,
        },
    })
    monkeypatch.setattr(
        watcher,
        "load_retailer",
        lambda key, _cfg: FakeRetailer("laptop" if key == "bestbuy_ca" else "prebuilt"),
    )
    posted: list[list[dict]] = []
    monkeypatch.setattr(watcher.notifier, "post", lambda _url, embeds: (posted.append(embeds) or True))
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.com/webhook")

    db = tmp_path / "change_gated.db"
    args = argparse.Namespace(
        config="unused", db=db, retailer=None, dry_run=False, debug=False, digest_preview=False
    )

    # Run 1: Initial snapshots post for both laptops and prebuilts.
    assert watcher.run(args) == 0
    assert len(posted) == 2
    assert "Top 1 Laptops" in posted[0][0]["title"]
    assert "Top 1 Prebuilt Desktops" in posted[1][0]["title"]

    # Simulate next UTC day with ZERO changes -> NO digests posted at all!
    with Store(db) as store:
        store.mark_daily_ranking("2026-01-01", product_type="laptop")
        store.mark_daily_ranking("2026-01-01", product_type="prebuilt")
    posted.clear()
    assert watcher.run(args) == 0
    assert posted == []

    # Now ONLY laptops change (laptop_a drops $200 and laptop_b enters Top 10);
    # prebuilts are unchanged -> ONLY the laptop digest posts, showing what's new!
    current_laptops = [replace(laptop_a, price_cad=Decimal("1799.00")), laptop_b]
    assert watcher.run(args) == 0
    assert len(posted) == 1
    overview = posted[0][0]
    assert "Top 2 Laptops" in overview["title"]
    assert "DEAL DIGEST UPDATE" in overview["author"]["name"]
    assert "What's new:" in overview["description"]
    assert "🆕" in overview["description"]
    assert "📉 -$200" in overview["description"]
    assert any("🆕 NEW" in e["author"]["name"] or "📉 -$200" in e["author"]["name"] for e in posted[0][1:])

    # Next run same day with unchanged laptops and now prebuilts change ->
    # prebuilts still hadn't used today's slot so prebuilts posts immediately!
    current_prebuilts = [replace(pc_a, price_cad=Decimal("1799.00"))]
    posted.clear()
    assert watcher.run(args) == 0
    assert len(posted) == 1
    assert "Top 1 Prebuilt Desktops" in posted[0][0]["title"]
    assert "📉 -$100" in posted[0][0]["description"]


def test_rank_listings_tie_breaks_deterministically() -> None:
    a = _prebuilt("SKU-A", "1800", cpu="7800X3D", gpu="RTX 5070")
    b = _prebuilt("SKU-B", "1800", cpu="7800X3D", gpu="RTX 5070")
    r1 = digest_snapshot(rank_listings([a, b], product_type="prebuilt"))
    r2 = digest_snapshot(rank_listings([b, a], product_type="prebuilt"))
    assert r1 == r2
    assert [x["sku"] for x in r1] == ["SKU-A", "SKU-B"]


def test_failed_webhook_post_does_not_save_snapshot_or_claim_day(tmp_path, monkeypatch) -> None:
    pc = _prebuilt("PC1", "1899", cpu="7800X3D", gpu="RTX 5070")

    class FakePrebuilts:
        def search(self, _):
            return [pc]

    monkeypatch.setattr(watcher, "load_config", lambda _: {
        "watch_tiers": {"mid": {"max_price_cad": 1400, "cpus": ["8845HS"]}},
        "prebuilt_watch_tiers": {},
        "retailers": [],
        "prebuilt_retailers": ["bestbuy_prebuilts"],
        "ranking": {"presentation": "digest", "post_daily": True, "only_on_change": True},
    })
    monkeypatch.setattr(watcher, "load_retailer", lambda *_: FakePrebuilts())
    monkeypatch.setattr(watcher.notifier, "post", lambda *_: False)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.com/webhook")

    db = tmp_path / "fail.db"
    args = argparse.Namespace(
        config="unused", db=db, retailer=None, dry_run=False, debug=False, digest_preview=False
    )
    assert watcher.run(args) == 0
    with Store(db) as store:
        assert store.get_digest_snapshot("prebuilt") is None
        assert store.daily_ranking_due(product_type="prebuilt")


def test_buyram_monitor_diffs_restock_price_and_html_changes() -> None:
    prev = {
        "shop_grid": {"hash": "aaa", "result_count": "Showing 1-20 of 31 results"},
        "products": {
            "31": {
                "id": 31, "sku": "CMK32", "name": "Corsair 32GB",
                "permalink": "https://buyram.ca/p/31",
                "is_in_stock": False, "is_purchasable": True,
                "low_stock_remaining": None, "price_cad": "409.99",
                "modified_gmt": "2026-05-01T05:20:15",
            }
        },
    }
    curr = {
        "shop_grid": {"hash": "bbb", "result_count": "Showing 1-20 of 32 results"},
        "products": {
            "31": {
                "id": 31, "sku": "CMK32", "name": "Corsair 32GB",
                "permalink": "https://buyram.ca/p/31",
                "is_in_stock": True, "is_purchasable": True,
                "low_stock_remaining": 5, "price_cad": "379.99",
                "modified_gmt": "2026-12-04T02:00:00",
            },
            "400": {
                "id": 400, "sku": "NEWKIT", "name": "Kingston 64GB",
                "permalink": "https://buyram.ca/p/400",
                "is_in_stock": True, "is_purchasable": True,
                "low_stock_remaining": 2, "price_cad": "599.99",
                "modified_gmt": "2026-12-04T02:00:01",
            },
        },
    }
    diffs = buyram_monitor.diff_snapshots(prev, curr)
    kinds = {d["kind"] for d in diffs}
    assert kinds == {
        "restock",
        "price_change",
        "modified_timestamp",
        "product_added",
        "shop_html_change",
    }
    clusters = buyram_monitor.summarize_historical_updates(curr["products"])
    assert len(clusters) == 1 and clusters[0]["count"] == 2


def test_discord_post_chunks_by_char_limit_and_retries_429(monkeypatch) -> None:
    import notifier.discord as discord_mod

    sent_batches: list[list[dict]] = []
    sleeps: list[float] = []
    responses = [
        Mock(status_code=429, headers={"Retry-After": "0.25"}, text="rate limited", json=lambda: {"retry_after": 0.25}),
        Mock(status_code=204, headers={}, text=""),
        Mock(status_code=204, headers={}, text=""),
    ]

    def fake_post(_url, json, timeout):
        sent_batches.append(json["embeds"])
        return responses.pop(0)

    monkeypatch.setattr(discord_mod.httpx, "post", fake_post)
    monkeypatch.setattr(discord_mod.time, "sleep", lambda s: sleeps.append(s))

    # 5 embeds of 1,500 chars each = 7,500 chars -> must split into 2 chunks <= 5,800 chars.
    embeds = [{"title": f"Deal {i}", "description": "x" * 1490} for i in range(5)]
    assert discord_mod.post("https://example.com/webhook", embeds) is True
    assert sleeps == [0.25]
    # 1st attempt got 429, retry succeeded (chunk 1 = 3 embeds), chunk 2 = 2 embeds.
    assert [len(b) for b in sent_batches] == [3, 3, 2]
    for batch in sent_batches:
        assert sum(discord_mod._embed_char_count(e) for e in batch) <= discord_mod.MAX_CHARS_PER_POST


def test_failed_alert_post_does_not_suppress_retry(tmp_path, monkeypatch) -> None:
    pc = _prebuilt("RETRY1", "1899", cpu="7800X3D", gpu="RTX 5070")

    class FakePrebuilts:
        def search(self, _):
            return [pc]

    monkeypatch.setattr(watcher, "load_config", lambda _: {
        "watch_tiers": {"mid": {"max_price_cad": 1500, "cpus": ["8845HS"]}},
        "prebuilt_watch_tiers": {"mid_high": {"max_price_cad": 2000, "gpus": ["RTX 5070"]}},
        "prebuilt_require_modern_cpu": True,
        "retailers": [],
        "prebuilt_retailers": ["bestbuy_prebuilts"],
        "ranking": {"presentation": "menu"},
    })
    monkeypatch.setattr(watcher, "load_retailer", lambda *_: FakePrebuilts())
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.com/webhook")

    db = tmp_path / "retry.db"
    args = argparse.Namespace(
        config="unused", db=db, retailer=None, dry_run=False, debug=False, digest_preview=False
    )

    # First run fails webhook delivery -> alert must NOT be marked sent.
    posted: list[list[dict]] = []
    monkeypatch.setattr(watcher.notifier, "post", lambda _url, embeds: (posted.append(embeds), False)[1])
    assert watcher.run(args) == 0
    assert len(posted) == 1

    # Second run succeeds -> alert is retried and then marked sent.
    posted.clear()
    monkeypatch.setattr(watcher.notifier, "post", lambda _url, embeds: (posted.append(embeds) or True))
    assert watcher.run(args) == 0
    assert len(posted) == 1

    # Third run at same price -> already alerted, silent.
    posted.clear()
    assert watcher.run(args) == 0
    assert posted == []

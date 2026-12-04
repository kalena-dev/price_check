"""Newegg CA gaming-desktop/prebuilt adapter.

Reuses Newegg's embedded ``window.__initialState__`` JSON extraction from
``retailers/newegg_ca.py`` and scopes to complete gaming desktop / tower
subcategories (excluding barebones, mini-PCs, laptops, and parts).
"""

from __future__ import annotations

import logging
import time
import urllib.parse
from decimal import Decimal

from retailers._availability import availability_from_mapping
from retailers._components import (
    looks_like_prebuilt,
    normalize_desktop_cpu,
    normalize_gpu,
    parse_system_ram,
)
from retailers._http import make_client
from retailers.base import Listing, Retailer, RetailerBlockedError
from retailers.newegg_ca import (
    SEARCH_URL,
    _build_image_url,
    _build_product_url,
    _extract_init_state,
    _extract_title,
)

logger = logging.getLogger(__name__)


SEARCH_QUERIES = (
    "RTX 5080 gaming desktop",
    "RTX 5070 Ti gaming desktop",
    "RTX 5070 gaming desktop",
    "RTX 5060 Ti gaming desktop",
    "RTX 5060 gaming desktop",
    "RX 9070 XT gaming desktop",
    "RX 9060 XT gaming desktop",
    "RTX 4070 gaming desktop",
)
MIN_PREBUILT_PRICE = Decimal("500")

_EXCLUDED_SUBCAT_KEYWORDS = (
    "laptop",
    "notebook",
    "all-in-one",
    "all in one",
    "barebone",
    "mini",
    "accessor",
    "adapter",
    "charger",
    "case",
    "stand",
    "cable",
    "dock",
    "cooler",
    "memory",
    "graphics",
    "video card",
    "motherboard",
    "power supply",
    "monitor",
)


def _is_desktop_subcategory(sub_desc: str) -> bool:
    sd = (sub_desc or "").lower()
    if not sd:
        return False
    if any(kw in sd for kw in _EXCLUDED_SUBCAT_KEYWORDS):
        return False
    return any(kw in sd for kw in ("desktop", "gaming pc", "workstation", "tower"))


class NeweggPrebuilts(Retailer):
    name = "newegg_prebuilts"

    def search(self, cpu_filter: list[str]) -> list[Listing]:
        del cpu_filter
        listings: list[Listing] = []
        seen_skus: set[str] = set()
        consecutive_400 = 0
        with make_client() as client:
            for index, query in enumerate(SEARCH_QUERIES):
                if index > 0:
                    time.sleep(0.4)
                try:
                    chunk, status = self._search_one(client, query, seen_skus)
                except RetailerBlockedError:
                    if listings:
                        logger.warning(
                            "newegg_prebuilts: returning %d partial results after block",
                            len(listings),
                        )
                        return listings
                    raise
                except Exception as exc:
                    logger.warning("newegg_prebuilts: query %r failed: %s", query, exc)
                    continue
                listings.extend(chunk)
                if status == 400:
                    consecutive_400 += 1
                    if consecutive_400 >= 4:
                        if listings:
                            return listings
                        raise RetailerBlockedError(
                            "newegg_prebuilts returning 400 across 4+ queries"
                        )
                else:
                    consecutive_400 = 0
        return listings

    def _search_one(
        self,
        client,
        query: str,
        seen_skus: set[str],
    ) -> tuple[list[Listing], int]:
        url = f"{SEARCH_URL}?{urllib.parse.urlencode({'d': query})}"
        resp = client.get(url)
        if resp.status_code in (403, 429, 503):
            raise RetailerBlockedError(f"newegg_prebuilts returned {resp.status_code}")
        if resp.status_code == 400:
            return [], 400
        if resp.status_code != 200:
            logger.warning("newegg_prebuilts: HTTP %s for %r", resp.status_code, query)
            return [], resp.status_code

        state = _extract_init_state(resp.text)
        if state is None:
            return [], resp.status_code

        products = state.get("Products") or []
        if not isinstance(products, list):
            return [], resp.status_code

        out: list[Listing] = []
        for product in products:
            try:
                listing = self._parse_product(product)
            except Exception as exc:
                logger.debug("newegg_prebuilts: parse error: %s", exc)
                continue
            if listing is None or listing.sku in seen_skus:
                continue
            seen_skus.add(listing.sku)
            out.append(listing)
        return out, resp.status_code

    def _parse_product(self, product: dict) -> Listing | None:
        cell = product.get("ItemCell")
        if not isinstance(cell, dict):
            return None
        item = str(cell.get("Item") or "").strip()
        if not item:
            return None

        sub = cell.get("Subcategory") or {}
        sub_desc = ""
        if isinstance(sub, dict):
            sub_desc = (
                sub.get("SubcategoryDescription")
                or sub.get("RealSubCategoryDescription")
                or ""
            )
        trusted_cat = _is_desktop_subcategory(sub_desc)
        if sub_desc and not trusted_cat:
            return None

        title = _extract_title(cell.get("Description"))
        if not title or not looks_like_prebuilt(title, trusted_category=trusted_cat):
            return None

        cpu = normalize_desktop_cpu(title)
        gpu = normalize_gpu(title)
        if cpu is None or gpu is None:
            return None

        price_value = cell.get("UnitCost")
        if price_value is None:
            price_value = cell.get("FinalPrice")
        if price_value is None:
            return None
        try:
            price = Decimal(str(price_value))
        except Exception:
            return None
        if price < MIN_PREBUILT_PRICE:
            return None

        image_info = cell.get("Image") or {}
        normal = image_info.get("Normal") if isinstance(image_info, dict) else None
        image_url = None
        if isinstance(normal, dict):
            image_url = _build_image_url(item, normal.get("ImageNameList") or "")

        availability = availability_from_mapping(
            cell,
            status_keys=(
                "availability",
                "availabilityStatus",
                "stockStatus",
                "inventoryStatus",
            ),
            in_stock_keys=("instock", "inStock", "isInStock", "isAvailable"),
            out_of_stock_keys=("isSoldOut", "soldOut", "isOutOfStock", "outOfStock"),
        )

        condition = "new"
        low = title.lower()
        if "open box" in low or "open-box" in low:
            condition = "open_box"
        elif "refurb" in low or "renewed" in low:
            condition = "refurb"
        elif "used" in low or "pre-owned" in low:
            condition = "used"

        return Listing(
            retailer=self.name,
            sku=item,
            url=_build_product_url(item),
            title=title,
            cpu=cpu,
            ram_gb=parse_system_ram(title),
            gpu=gpu,
            price_cad=price,
            image_url=image_url,
            condition=condition,
            product_type="prebuilt",
            availability=availability,
        )

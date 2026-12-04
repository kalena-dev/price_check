"""Memory Express gaming-desktop/prebuilt adapter."""

from __future__ import annotations

import logging
import re
import time
from decimal import Decimal

from bs4 import BeautifulSoup

from retailers._availability import availability_from_html_card
from retailers._components import (
    looks_like_prebuilt,
    normalize_desktop_cpu,
    normalize_gpu,
    parse_system_ram,
)
from retailers._http import make_client
from retailers.base import Listing, Retailer, RetailerBlockedError
from retailers.memoryexpress import SEARCH_URL, _parse_price

logger = logging.getLogger(__name__)


SEARCH_QUERIES = ("RTX 5080", "RTX 5070", "RTX 5060", "RX 9070", "RX 9060", "RTX 4070")
MIN_PREBUILT_PRICE = Decimal("500")


class MemoryExpressPrebuilts(Retailer):
    name = "memoryexpress_prebuilts"

    def search(self, cpu_filter: list[str]) -> list[Listing]:
        del cpu_filter
        listings: list[Listing] = []
        seen_skus: set[str] = set()
        with make_client() as client:
            for index, query in enumerate(SEARCH_QUERIES):
                if index:
                    time.sleep(0.35)
                try:
                    chunk = self._search_one(client, query, seen_skus)
                except RetailerBlockedError:
                    if listings:
                        return listings
                    raise
                except Exception as exc:
                    logger.warning("memoryexpress_prebuilts: query %r failed: %s", query, exc)
                    continue
                listings.extend(chunk)
        return listings

    def _search_one(self, client, query: str, seen_skus: set[str]) -> list[Listing]:
        resp = client.get(SEARCH_URL, params={"Search": query, "Category": "DesktopGaming"})
        if resp.status_code in (403, 429, 503):
            raise RetailerBlockedError(
                f"memoryexpress_prebuilts returned HTTP {resp.status_code}"
            )
        if resp.status_code != 200:
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.select(".c-shca-icon-item, .c-prod-grid__item")
        out: list[Listing] = []
        for card in cards:
            try:
                listing = self._parse_card(card)
            except Exception as exc:
                logger.debug("memoryexpress_prebuilts: parse error: %s", exc)
                continue
            if listing is None or listing.sku in seen_skus:
                continue
            seen_skus.add(listing.sku)
            out.append(listing)
        return out

    def _parse_card(self, card) -> Listing | None:
        title_el = (
            card.select_one(".c-shca-icon-item__name a")
            or card.select_one(".c-shca-icon-item__name")
            or card.select_one("a.c-prod-grid__item-name")
        )
        if title_el is None:
            return None
        title = title_el.get_text(" ", strip=True)
        if not title or not looks_like_prebuilt(title, trusted_category=True):
            return None

        url = title_el.get("href", "") if title_el.name == "a" else ""
        if not url:
            link = card.select_one("a")
            url = link.get("href", "") if link else ""
        if url.startswith("/"):
            url = "https://www.memoryexpress.com" + url

        cpu = normalize_desktop_cpu(title)
        gpu = normalize_gpu(title)
        if cpu is None or gpu is None:
            return None

        sku = card.get("data-product-id") or card.get("data-sku") or ""
        if not sku and url:
            match = re.search(r"/Products/([A-Z0-9\-]+)", url, re.IGNORECASE)
            if match:
                sku = match.group(1)
        if not sku:
            return None

        price_el = (
            card.select_one(".c-shca-icon-item__price")
            or card.select_one(".c-prod-grid__item-price")
        )
        price = _parse_price(price_el.get_text() if price_el else None)
        if price is None or price < MIN_PREBUILT_PRICE:
            return None

        img_el = card.select_one("img")
        image_url = (img_el.get("src") or img_el.get("data-src")) if img_el else None
        if image_url and image_url.startswith("//"):
            image_url = "https:" + image_url
        elif image_url and image_url.startswith("/"):
            image_url = "https://www.memoryexpress.com" + image_url

        condition = "new"
        if re.search(r"\bopen[\s-]*box\b", title, re.IGNORECASE):
            condition = "open_box"
        elif re.search(r"\brefurb", title, re.IGNORECASE):
            condition = "refurb"

        return Listing(
            retailer=self.name,
            sku=sku,
            url=url,
            title=title,
            cpu=cpu,
            ram_gb=parse_system_ram(title),
            gpu=gpu,
            price_cad=price,
            image_url=image_url,
            condition=condition,
            product_type="prebuilt",
            availability=availability_from_html_card(card),
        )

"""Canada Computers gaming-desktop/prebuilt adapter."""

from __future__ import annotations

import logging
import re
import time
import urllib.parse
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
from retailers.canadacomputers import SEARCH_URL, _extract_current_price

logger = logging.getLogger(__name__)


CATEGORY_URLS = (
    "https://www.canadacomputers.com/en/932/gaming-desktops",
    "https://www.canadacomputers.com/en/932/gaming-desktops?page=2",
)
SEARCH_QUERIES = (
    "RTX 5070 desktop",
    "RTX 5060 desktop",
    "RX 9070 desktop",
    "RX 9060 desktop",
)
_DESKTOP_PATH_RE = re.compile(
    r"/(?:gaming-desktops|desktop-computers|desktops|gaming-pcs|armoury-desktops?)/(\d+)/",
    re.IGNORECASE,
)
_GENERIC_ID_RE = re.compile(r"/(\d{5,})/")
MIN_PREBUILT_PRICE = Decimal("500")


class CanadaComputersPrebuilts(Retailer):
    name = "canadacomputers_prebuilts"

    def search(self, cpu_filter: list[str]) -> list[Listing]:
        del cpu_filter
        listings: list[Listing] = []
        seen_skus: set[str] = set()
        with make_client() as client:
            for index, url in enumerate(CATEGORY_URLS):
                if index:
                    time.sleep(0.35)
                try:
                    chunk = self._scrape_url(client, url, seen_skus, trusted_category=True)
                except RetailerBlockedError:
                    if listings:
                        return listings
                    raise
                except Exception as exc:
                    logger.warning("canadacomputers_prebuilts: %s failed: %s", url, exc)
                    continue
                listings.extend(chunk)

            if not listings:
                for index, query in enumerate(SEARCH_QUERIES):
                    if index:
                        time.sleep(0.35)
                    url = f"{SEARCH_URL}?{urllib.parse.urlencode({'action': 'search', 'keywords': query})}"
                    try:
                        chunk = self._scrape_url(client, url, seen_skus, trusted_category=False)
                    except RetailerBlockedError:
                        if listings:
                            return listings
                        raise
                    except Exception as exc:
                        logger.warning(
                            "canadacomputers_prebuilts: query %r failed: %s",
                            query, exc,
                        )
                        continue
                    listings.extend(chunk)
        return listings

    def _scrape_url(
        self,
        client,
        url: str,
        seen_skus: set[str],
        *,
        trusted_category: bool,
    ) -> list[Listing]:
        resp = client.get(url)
        if resp.status_code in (403, 429, 503):
            raise RetailerBlockedError(
                f"canadacomputers_prebuilts returned HTTP {resp.status_code}"
            )
        if resp.status_code != 200:
            logger.warning("canadacomputers_prebuilts: HTTP %s for %s", resp.status_code, url)
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        cards = soup.select(".product-desc-box, article.product-miniature, .js-product-miniature")
        out: list[Listing] = []
        for card in cards:
            try:
                listing = self._parse_card(card, trusted_category=trusted_category)
            except Exception as exc:
                logger.debug("canadacomputers_prebuilts: parse error: %s", exc)
                continue
            if listing is None or listing.sku in seen_skus:
                continue
            seen_skus.add(listing.sku)
            out.append(listing)
        return out

    def _parse_card(self, card, *, trusted_category: bool = False) -> Listing | None:
        title_el = card.select_one(".product-desc-title, .product-title a, h2 a, h3 a")
        if title_el is None:
            img = card.select_one("a img")
            title = img.get("alt", "").strip() if img else ""
        else:
            title = title_el.get_text(" ", strip=True)
        if not title:
            return None

        link = card.select_one("a.product-desc, .product-title a, a[href]")
        url = link.get("href", "") if link else ""
        if url.startswith("/"):
            url = "https://www.canadacomputers.com" + url

        match = _DESKTOP_PATH_RE.search(url)
        if match is not None:
            sku = match.group(1)
            in_desktop_path = True
        elif trusted_category:
            id_match = _GENERIC_ID_RE.search(url)
            sku = id_match.group(1) if id_match else str(card.get("data-id-product") or "")
            in_desktop_path = True
        else:
            return None

        if not sku or not looks_like_prebuilt(title, trusted_category=in_desktop_path):
            return None

        cpu = normalize_desktop_cpu(title)
        gpu = normalize_gpu(title)
        if cpu is None or gpu is None:
            return None

        price = _extract_current_price(card)
        if price is None or price < MIN_PREBUILT_PRICE:
            return None

        img_el = card.select_one("img")
        image_url = (img_el.get("data-src") or img_el.get("src")) if img_el else None
        if image_url and image_url.startswith("data:"):
            image_url = img_el.get("data-src") if img_el else None
        if image_url and image_url.startswith("//"):
            image_url = "https:" + image_url

        condition = "new"
        if re.search(r"\bopen[\s-]*box\b|\bb[\-\s]?stock\b", title, re.IGNORECASE):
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

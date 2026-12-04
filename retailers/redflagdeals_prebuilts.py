"""RedFlagDeals Hot Deals prebuilt desktop adapter.

Catches community-posted prebuilt gaming PC deals across Costco, Dell, HP,
Lenovo, Best Buy, Newegg, Canada Computers, and Memory Express.
"""

from __future__ import annotations

import logging
import re
import time
import urllib.parse

from bs4 import BeautifulSoup

from retailers._components import (
    looks_like_prebuilt,
    normalize_desktop_cpu,
    normalize_gpu,
    parse_system_ram,
)
from retailers._http import make_client
from retailers.base import Listing, Retailer, RetailerBlockedError
from retailers.redflagdeals import (
    HOT_DEALS_FORUM_ID,
    SEARCH_URL,
    THREAD_BASE,
    _extract_price,
    _extract_retailer,
    _extract_thread_id,
)

logger = logging.getLogger(__name__)


SEARCH_QUERIES = (
    "gaming desktop",
    "gaming PC",
    "prebuilt desktop",
    "Legion Tower",
    "Alienware Aurora",
    "RTX 5070 desktop",
    "RTX 5080 desktop",
)


class RedFlagDealsPrebuilts(Retailer):
    name = "redflagdeals_prebuilts"

    def search(self, cpu_filter: list[str]) -> list[Listing]:
        del cpu_filter
        listings: list[Listing] = []
        seen_threads: set[str] = set()
        with make_client() as client:
            for index, query in enumerate(SEARCH_QUERIES):
                if index > 0:
                    time.sleep(0.5)
                try:
                    chunk = self._search_one(client, query, seen_threads)
                except RetailerBlockedError:
                    if listings:
                        return listings
                    raise
                except Exception as exc:
                    logger.warning("redflagdeals_prebuilts: query %r failed: %s", query, exc)
                    continue
                listings.extend(chunk)
        return listings

    def _search_one(
        self,
        client,
        query: str,
        seen_threads: set[str],
    ) -> list[Listing]:
        params = {
            "keywords": query,
            "forum_id": HOT_DEALS_FORUM_ID,
            "sort_by_joined_date": "lastpostdate",
            "search_orderby": "lastpostdate",
        }
        url = f"{SEARCH_URL}?{urllib.parse.urlencode(params)}"
        resp = client.get(url)
        if resp.status_code in (403, 429, 503):
            raise RetailerBlockedError(
                f"redflagdeals_prebuilts returned HTTP {resp.status_code}"
            )
        if resp.status_code != 200:
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        out: list[Listing] = []
        for subj in soup.select(".post_subject"):
            try:
                listing = self._parse_post(subj)
            except Exception as exc:
                logger.debug("redflagdeals_prebuilts: post parse error: %s", exc)
                continue
            if listing is None or listing.sku in seen_threads:
                continue
            seen_threads.add(listing.sku)
            out.append(listing)
        return out

    def _parse_post(self, subj_el) -> Listing | None:
        link = subj_el.select_one("a.post_subject_link") or subj_el.select_one("a")
        if link is None:
            return None
        title = link.get_text(strip=True)
        href = link.get("href", "")
        title_clean = re.sub(r"\s*Re:\s*", " ", title, flags=re.IGNORECASE).strip()
        retailer_tag, title_no_prefix = _extract_retailer(title_clean)

        if not looks_like_prebuilt(title_no_prefix):
            return None

        cpu = normalize_desktop_cpu(title_no_prefix)
        gpu = normalize_gpu(title_no_prefix)
        if cpu is None or gpu is None:
            return None

        price = _extract_price(title_clean)
        if price is None:
            return None

        thread_id = _extract_thread_id(href)
        if not thread_id:
            return None

        url = href if href.startswith("http") else THREAD_BASE + href.lstrip("/")
        descriptive_title = (
            f"[{retailer_tag}] {title_no_prefix}".strip()
            if retailer_tag
            else title_clean
        )

        condition = "new"
        low = title_clean.lower()
        if "open box" in low or "open-box" in low:
            condition = "open_box"
        elif "refurb" in low:
            condition = "refurb"

        return Listing(
            retailer=self.name,
            sku=thread_id,
            url=url,
            title=descriptive_title,
            cpu=cpu,
            ram_gb=parse_system_ram(title_no_prefix),
            gpu=gpu,
            price_cad=price,
            image_url=None,
            condition=condition,
            product_type="prebuilt",
        )

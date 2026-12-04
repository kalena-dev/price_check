"""Lenovo CA gaming-desktop/prebuilt adapter — Legion Tower & LOQ Tower.

Uses the same Playwright SPA search path as ``retailers/lenovo_ca.py`` and
normalizes desktop CPUs + discrete GPUs for prebuilt towers.
"""

from __future__ import annotations

import logging
import urllib.parse
from decimal import Decimal

from retailers._availability import availability_from_text
from retailers._browser import PlaywrightUnavailable, browser_session
from retailers._components import (
    looks_like_prebuilt,
    normalize_desktop_cpu,
    normalize_gpu,
    parse_system_ram,
)
from retailers.base import Listing, Retailer, RetailerBlockedError
from retailers.lenovo_ca import LenovoCA, SEARCH_BASE

logger = logging.getLogger(__name__)


SEARCH_QUERIES = ("Legion Tower", "LOQ Tower")
MIN_PREBUILT_PRICE = Decimal("600")


class LenovoPrebuilts(Retailer):
    name = "lenovo_prebuilts"

    def search(self, cpu_filter: list[str]) -> list[Listing]:
        del cpu_filter
        try:
            return self._search()
        except PlaywrightUnavailable as exc:
            raise RetailerBlockedError(f"lenovo_prebuilts: {exc}") from exc

    def _search(self) -> list[Listing]:
        listings: list[Listing] = []
        seen_skus: set[str] = set()

        with browser_session() as ctx:
            page = ctx.new_page()
            for query in SEARCH_QUERIES:
                url = f"{SEARCH_BASE}?{urllib.parse.urlencode({'text': query})}"
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:
                    logger.warning("lenovo_prebuilts: navigation failed for %r: %s", query, exc)
                    continue
                if resp is None or resp.status >= 500 or resp.status in (403, 429):
                    logger.warning(
                        "lenovo_prebuilts: HTTP %s for %r",
                        resp.status if resp else None, query,
                    )
                    continue
                try:
                    page.wait_for_selector("[data-product-code]", timeout=10000)
                except Exception:
                    logger.debug("lenovo_prebuilts: no product cards for %r", query)
                    continue

                cards = page.locator("[data-product-code]")
                count = cards.count()
                for idx in range(count):
                    try:
                        card = cards.nth(idx)
                        code = card.get_attribute("data-product-code") or ""
                        if not code or code in seen_skus:
                            continue
                        text = card.inner_text()
                        listing = self._parse_card(code, text, card)
                    except Exception as exc:
                        logger.debug("lenovo_prebuilts: card %d error: %s", idx, exc)
                        continue
                    if listing is None:
                        continue
                    seen_skus.add(listing.sku)
                    listings.append(listing)
        return listings

    def _parse_card(self, code: str, text: str, card_locator) -> Listing | None:
        title = LenovoCA._extract_title(text)
        if not title or not looks_like_prebuilt(title):
            return None

        cpu = normalize_desktop_cpu(text)
        gpu = normalize_gpu(text)
        if cpu is None or gpu is None:
            return None

        price = LenovoCA._extract_price(text)
        if price is None or price < MIN_PREBUILT_PRICE:
            return None

        url = ""
        try:
            href = card_locator.locator("a").first.get_attribute("href")
            if href:
                url = href if href.startswith("http") else f"https://www.lenovo.com{href}"
        except Exception:
            pass
        if not url:
            url = f"https://www.lenovo.com/ca/en/p/{code}"

        has_purchase_action: bool | None = None
        try:
            has_purchase_action = bool(card_locator.evaluate("""card => {
                const pattern = /\\b(add\\s+to\\s+(cart|bag)|buy\\s+now|purchase)\\b/i;
                return [...card.querySelectorAll('button, input, a, [role="button"]')]
                    .some(el => {
                        const label = [el.innerText, el.value, el.getAttribute('aria-label'), el.title]
                            .filter(Boolean).join(' ');
                        const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true'
                            || el.classList.contains('disabled');
                        return pattern.test(label) && !disabled;
                    });
            }"""))
        except Exception:
            pass

        return Listing(
            retailer=self.name,
            sku=code,
            url=url,
            title=title,
            cpu=cpu,
            ram_gb=parse_system_ram(text),
            gpu=gpu,
            price_cad=price,
            image_url=None,
            condition="new",
            product_type="prebuilt",
            availability=availability_from_text(
                text,
                has_purchase_action=has_purchase_action,
            ),
        )

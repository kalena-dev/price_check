"""Discord webhook notifier — rich embed builders, quick-scan digests, and poster."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Sequence

import httpx
from dotenv import load_dotenv

from ranking import RankedDeal, estimate_fair_value, value_rating
from retailers._components import normalize_gpu, parse_storage_label
from retailers.base import Listing

logger = logging.getLogger(__name__)


COLOR_NEW = 0x2ECC71             # emerald green (new laptop deal)
COLOR_NEW_PREBUILT = 0x1ABC9C    # teal (new prebuilt desktop deal)
COLOR_DROP = 0xFEE75C            # gold/yellow (price drop)
COLOR_ERROR = 0xED4245           # red (scraper issue / summary warning)
COLOR_RANKED = 0x5865F2          # blurple (laptop value rankings)
COLOR_RANKED_PREBUILT = 0x3B82F6 # blue (prebuilt desktop value rankings)
COLOR_DIGEST = 0x9B59B6          # purple (multi-deal scan overview)

# Display names per retailer key.
RETAILER_DISPLAY = {
    "bestbuy_ca": "Best Buy CA",
    "newegg_ca": "Newegg CA",
    "canadacomputers": "Canada Computers",
    "memoryexpress": "Memory Express",
    "walmart_ca": "Walmart CA",
    "apple_ca": "Apple CA",
    "lenovo_ca": "Lenovo CA",
    "redflagdeals": "RedFlagDeals",
    "visions_ca": "Visions Electronics",
    "bestbuy_prebuilts": "Best Buy CA",
    "newegg_prebuilts": "Newegg CA",
    "walmart_prebuilts": "Walmart CA",
    "canadacomputers_prebuilts": "Canada Computers",
    "lenovo_prebuilts": "Lenovo CA",
    "memoryexpress_prebuilts": "Memory Express",
    "redflagdeals_prebuilts": "RedFlagDeals",
}

_RANK_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}

_NOISE_PATTERNS = (
    re.compile(r"\s*[-–—]\s*only at best buy\b", re.IGNORECASE),
    re.compile(r"\bhigh value performance build\b", re.IGNORECASE),
    re.compile(r",?\s*\b1-year warranty\b", re.IGNORECASE),
    re.compile(r",?\s*\bwindows\s*1[01]\s*(?:home|pro)?\b", re.IGNORECASE),
    re.compile(r",?\s*\bwin\s*1[01]\s*(?:home|pro)?\b", re.IGNORECASE),
    re.compile(r",?\s*\bkeyboard,\s*mouse\b", re.IGNORECASE),
    re.compile(r"\s*\(en\)\s*|\s*-\s*en\s*$", re.IGNORECASE),
)


def _stock_label(listing: Listing) -> str:
    return {
        "in_stock": "In stock (last scan)",
        "out_of_stock": "Out of stock (last scan)",
    }.get(listing.availability, "Unverified — check retailer")


def _stock_dot(listing: Listing) -> str:
    return {
        "in_stock": "🟢",
        "out_of_stock": "🔴",
    }.get(listing.availability, "⚪")


def _category_icon(product_type: str) -> str:
    return "🖥️" if product_type == "prebuilt" else "💻"


def _category_name(product_type: str, *, plural: bool = False) -> str:
    if product_type == "prebuilt":
        return "Prebuilt Desktops" if plural else "Prebuilt Desktop"
    return "Laptops" if plural else "Laptop"


def _format_price(p: Decimal) -> str:
    return f"${p:,.2f} CAD"


def _format_price_short(p: Decimal) -> str:
    if p == p.to_integral_value():
        return f"${p:,.0f}"
    return f"${p:,.2f}"


def clean_listing_title(title: str, max_len: int = 74) -> str:
    """Trim repetitive marketplace boilerplate for scannable digest rows."""
    cleaned = re.sub(r"\s+", " ", (title or "").strip())
    for pat in _NOISE_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;-–—|")
    if not cleaned:
        cleaned = (title or "").strip()
    if len(cleaned) <= max_len:
        return cleaned
    clipped = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;-–—|/")
    return f"{clipped or cleaned[: max_len - 1]}…"


def _display_gpu(gpu: str | None) -> str | None:
    if not gpu:
        return None
    return normalize_gpu(gpu) or gpu


def _spec_pills(listing: Listing) -> str:
    parts: list[str] = []
    gpu = _display_gpu(listing.gpu)
    if listing.product_type == "prebuilt":
        if gpu:
            parts.append(gpu)
        parts.append(listing.cpu)
    else:
        parts.append(listing.cpu)
        if gpu:
            parts.append(gpu)
    if listing.ram_gb is not None:
        parts.append(f"{listing.ram_gb}GB")
    storage = parse_storage_label(listing.title)
    if storage:
        parts.append(storage)
    return " · ".join(parts)


def _rank_badge(rank: int) -> str:
    return _RANK_MEDALS.get(rank, f"`#{rank}`")


def build_embed(
    listing: Listing,
    reason: str,
    prev_price: Decimal | None,
) -> dict:
    """Build a polished Discord embed dict for a NEW or DROP deal alert."""
    is_prebuilt = listing.product_type == "prebuilt"
    if reason == "DROP":
        color = COLOR_DROP
    else:
        color = COLOR_NEW_PREBUILT if is_prebuilt else COLOR_NEW

    retailer_name = RETAILER_DISPLAY.get(listing.retailer, listing.retailer)
    icon = _category_icon(listing.product_type)
    cat_label = _category_name(listing.product_type).upper()

    fair_val, value_idx, confidence = estimate_fair_value(listing)
    val_emoji, val_label = value_rating(value_idx)

    gpu = _display_gpu(listing.gpu)

    # Headline: GPU-first for prebuilt desktops, CPU-first for laptops.
    if is_prebuilt and gpu:
        headline_spec = f"{gpu} · {listing.cpu}"
    elif gpu:
        headline_spec = f"{listing.cpu} · {gpu}"
    else:
        headline_spec = listing.cpu

    title = f"{headline_spec} — {_format_price(listing.price_cad)}"
    author_text = f"{icon} {cat_label} · NEW DEAL"
    drop_callout = ""
    if reason == "DROP" and prev_price is not None and prev_price > listing.price_cad:
        savings = prev_price - listing.price_cad
        pct = savings / prev_price * 100
        title = f"{headline_spec} — {_format_price(listing.price_cad)} (↓{pct:.1f}%)"
        author_text = f"{icon} {cat_label} · PRICE DROP (-{pct:.1f}%)"
        drop_callout = (
            f"~~{_format_price(prev_price)}~~ → **{_format_price(listing.price_cad)}** "
            f"(Save **{_format_price(savings)}**)\n"
        )

    description = (
        f"{listing.title[:220]}\n\n"
        f"{drop_callout}"
        f"{val_emoji} **Value {value_idx}** ({val_label} · Est. {_format_price(fair_val)})"
    )

    fields: list[dict[str, object]] = [
        {"name": "CPU", "value": listing.cpu, "inline": True},
    ]
    if gpu:
        fields.append({"name": "GPU", "value": gpu, "inline": True})
    if listing.ram_gb:
        fields.append({"name": "RAM", "value": f"{listing.ram_gb} GB", "inline": True})
    storage = parse_storage_label(listing.title)
    if storage:
        fields.append({"name": "Storage", "value": storage, "inline": True})
    fields.append({"name": "Retailer", "value": retailer_name, "inline": True})
    fields.append({"name": "Stock", "value": _stock_label(listing), "inline": True})
    if reason == "DROP" and prev_price is not None:
        fields.append({
            "name": "Was",
            "value": _format_price(prev_price),
            "inline": True,
        })
    if listing.condition and listing.condition != "new":
        fields.append({
            "name": "Condition",
            "value": listing.condition.replace("_", " ").title(),
            "inline": True,
        })

    embed: dict = {
        "author": {"name": author_text},
        "title": title,
        "description": description,
        "url": listing.url,
        "color": color,
        "fields": fields,
        "timestamp": listing.retrieved_at.isoformat(),
        "footer": {
            "text": (
                f"{reason} · {_category_name(listing.product_type)} · "
                f"{confidence} confidence · price-watcher"
            )
        },
    }
    if listing.image_url:
        embed["thumbnail"] = {"url": listing.image_url}
    return embed


def build_alert_digest_embed(
    alerts: Sequence[tuple[Listing, str, Decimal | None]],
) -> dict:
    """Build a single quick-scan summary card prepended to multi-alert runs."""
    laptops = [item for item in alerts if item[0].product_type == "laptop"]
    prebuilts = [item for item in alerts if item[0].product_type == "prebuilt"]

    parts: list[str] = []
    if laptops:
        parts.append(f"{len(laptops)} laptop{'s' if len(laptops) != 1 else ''}")
    if prebuilts:
        parts.append(
            f"{len(prebuilts)} prebuilt desktop{'s' if len(prebuilts) != 1 else ''}"
        )

    def _format_group(
        items: Sequence[tuple[Listing, str, Decimal | None]],
    ) -> list[str]:
        rows: list[str] = []
        for listing, reason, prev_price in items[:12]:
            _, value_idx, _ = estimate_fair_value(listing)
            val_emoji, _ = value_rating(value_idx)
            retailer_name = RETAILER_DISPLAY.get(listing.retailer, listing.retailer)
            tag = "📉" if reason == "DROP" else "🆕"
            drop_str = ""
            if reason == "DROP" and prev_price is not None and prev_price > 0:
                pct = (prev_price - listing.price_cad) / prev_price * 100
                drop_str = f" (-{pct:.0f}%)"
            short = clean_listing_title(listing.title, max_len=58)
            rows.append(
                f"{tag} [{short}]({listing.url})\n"
                f"　**{_format_price_short(listing.price_cad)}**{drop_str} · "
                f"`{_spec_pills(listing)}` · {val_emoji} {value_idx} · "
                f"{retailer_name} {_stock_dot(listing)}"
            )
        if len(items) > 12:
            rows.append(f"…and {len(items) - 12} more in the cards below.")
        return rows

    sections: list[str] = []
    if laptops:
        sections.append("**💻 Laptops**\n" + "\n".join(_format_group(laptops)))
    if prebuilts:
        sections.append(
            "**🖥️ Prebuilt Desktops**\n" + "\n".join(_format_group(prebuilts))
        )

    return {
        "author": {"name": "🔔 PRICE-WATCHER SCAN SUMMARY"},
        "title": f"{len(alerts)} New Deals & Drops ({' · '.join(parts)})",
        "description": "\n\n".join(sections)[:4000],
        "color": COLOR_DIGEST,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {
            "text": "🟢 In stock (last scan) · ⚪ Check retailer · Detailed cards follow below"
        },
    }


def _build_ranked_card(
    deal: RankedDeal,
    rank: int,
    total: int,
    product_type: str,
    *,
    change_badge: str | None = None,
) -> dict:
    listing = deal.listing
    kind = "Laptop" if product_type == "laptop" else "Prebuilt"
    icon = _category_icon(product_type)
    color = COLOR_RANKED_PREBUILT if product_type == "prebuilt" else COLOR_RANKED
    retailer_name = RETAILER_DISPLAY.get(listing.retailer, listing.retailer)
    val_emoji, val_label = value_rating(deal.value_index)
    medal = _RANK_MEDALS.get(rank, f"#{rank}")

    delta = deal.fair_value_cad - listing.price_cad
    if delta >= 0:
        delta_text = f"+{_format_price_short(delta)} est. value margin"
    else:
        delta_text = f"{_format_price_short(abs(delta))} above component est."

    description = (
        f"{val_emoji} **Value {deal.value_index}** — {val_label} ({delta_text})\n\n"
        f"{listing.title[:240]}"
    )

    fields: list[dict[str, object]] = [
        {
            "name": "Value index",
            "value": f"{val_emoji} **{deal.value_index}**",
            "inline": True,
        },
        {
            "name": "Component estimate",
            "value": _format_price(deal.fair_value_cad),
            "inline": True,
        },
        {"name": "CPU", "value": listing.cpu, "inline": True},
    ]
    gpu = _display_gpu(listing.gpu)
    if gpu:
        fields.append({"name": "GPU", "value": gpu, "inline": True})
    if listing.ram_gb is not None:
        fields.append({
            "name": "RAM", "value": f"{listing.ram_gb} GB", "inline": True,
        })
    storage = parse_storage_label(listing.title)
    if storage:
        fields.append({"name": "Storage", "value": storage, "inline": True})
    fields.append({"name": "Retailer", "value": retailer_name, "inline": True})
    fields.append({"name": "Stock", "value": _stock_label(listing), "inline": True})
    if listing.condition != "new":
        fields.append({
            "name": "Condition",
            "value": listing.condition.replace("_", " ").title(),
            "inline": True,
        })

    author_name = (
        f"{medal} RANK {rank} OF {total} · "
        f"{icon} TOP {_category_name(product_type, plural=True).upper()}"
    )
    if change_badge:
        author_name = f"{author_name} · {change_badge}"

    embed: dict = {
        "author": {"name": author_name},
        "title": f"#{rank} {kind} value — {_format_price(listing.price_cad)}",
        "description": description,
        "url": listing.url,
        "color": color,
        "fields": fields,
        "timestamp": listing.retrieved_at.isoformat(),
        "footer": {
            "text": (
                f"Top {kind.lower()} deals · {deal.confidence} confidence · "
                "value = estimated hardware value / price"
            )
        },
    }
    if listing.image_url:
        embed["thumbnail"] = {"url": listing.image_url}
    return embed


def build_ranking_embeds(
    ranked: list[RankedDeal],
    product_type: str,
) -> list[dict]:
    """Build a worst-to-best Discord stack, so scrolling upward gets worse.

    ``ranked`` is best-first. Discord displays embeds top-to-bottom, so #10 is
    deliberately emitted first and #1 last (closest to the newest content).
    """
    trimmed = ranked[:10]
    total = len(trimmed)
    numbered = list(enumerate(trimmed, start=1))
    return [
        _build_ranked_card(deal, rank, total, product_type)
        for rank, deal in reversed(numbered)
    ]


def build_digest_embeds(
    ranked: list[RankedDeal],
    product_type: str,
    *,
    spotlight_count: int = 3,
    max_price_cad: Decimal = Decimal("3000"),
    prev_snapshot: Sequence[dict[str, str]] | None = None,
) -> list[dict]:
    """Build a scannable best-first deal digest: 1 Top-10 table + Top N cards.

    Fits comfortably in a single Discord webhook message (<= 4 embeds for the
    default spotlight_count=3) so users can compare all 10 deals at a glance
    without scrolling through 20 giant cards. When ``prev_snapshot`` is given,
    new Top-10 entries, price changes, and rank shifts are highlighted inline.
    """
    trimmed = ranked[:10]
    if not trimmed:
        return []

    total = len(trimmed)
    icon = _category_icon(product_type)
    plural = _category_name(product_type, plural=True)
    color = COLOR_RANKED_PREBUILT if product_type == "prebuilt" else COLOR_RANKED

    prev_index: dict[tuple[str, str], tuple[int, Decimal | None]] = {}
    if prev_snapshot is not None:
        for idx, item in enumerate(prev_snapshot, start=1):
            r = item.get("retailer")
            s = item.get("sku")
            if not r or not s:
                continue
            try:
                p = Decimal(str(item["price_cad"])) if "price_cad" in item else None
            except Exception:
                p = None
            prev_index[(str(r), str(s))] = (idx, p)

    new_entries = 0
    price_drops = 0
    price_rises = 0
    rank_moves = 0
    spotlight_badges: dict[int, str] = {}

    lines: list[str] = []
    curr_keys: set[tuple[str, str]] = set()
    for rank, deal in enumerate(trimmed, start=1):
        listing = deal.listing
        key = (listing.retailer, listing.sku)
        curr_keys.add(key)
        retailer_name = RETAILER_DISPLAY.get(listing.retailer, listing.retailer)
        val_emoji, _ = value_rating(deal.value_index)
        short = clean_listing_title(listing.title, max_len=66)
        cond = (
            f" · *{listing.condition.replace('_', ' ').title()}*"
            if listing.condition != "new"
            else ""
        )

        title_badge = ""
        price_delta_note = ""
        rank_note = ""
        if prev_snapshot is not None:
            if key not in prev_index:
                new_entries += 1
                title_badge = " 🆕"
                spotlight_badges[rank] = "🆕 NEW"
            else:
                prev_rank, prev_price = prev_index[key]
                if prev_price is not None and listing.price_cad != prev_price:
                    diff = listing.price_cad - prev_price
                    if diff < 0:
                        price_drops += 1
                        saved = _format_price_short(-diff)
                        price_delta_note = f" (📉 -{saved})"
                        spotlight_badges[rank] = f"📉 -{saved}"
                    else:
                        price_rises += 1
                        added = _format_price_short(diff)
                        price_delta_note = f" (📈 +{added})"
                if rank != prev_rank:
                    rank_moves += 1
                    shift = prev_rank - rank
                    rank_note = f" `▲{shift}`" if shift > 0 else f" `▼{-shift}`"

        lines.append(
            f"{_rank_badge(rank)}{rank_note} **[{short}]({listing.url})**{title_badge}\n"
            f"　**{_format_price_short(listing.price_cad)}**{price_delta_note} · "
            f"`{_spec_pills(listing)}` · "
            f"{val_emoji} **{deal.value_index}** (Est. {_format_price_short(deal.fair_value_cad)}) · "
            f"{retailer_name} {_stock_dot(listing)}{cond}"
        )

    header_prefix = ""
    if prev_snapshot is not None:
        dropped_off = len(set(prev_index.keys()) - curr_keys)
        change_parts: list[str] = []
        if new_entries:
            change_parts.append(f"🆕 {new_entries} new in Top {total}")
        if price_drops:
            change_parts.append(
                f"📉 {price_drops} price drop{'s' if price_drops != 1 else ''}"
            )
        if price_rises:
            change_parts.append(
                f"📈 {price_rises} price increase{'s' if price_rises != 1 else ''}"
            )
        if rank_moves and not new_entries:
            change_parts.append(f"↕️ {rank_moves} rank shift{'s' if rank_moves != 1 else ''}")
        if dropped_off:
            change_parts.append(f"{dropped_off} dropped out")
        if not change_parts:
            change_parts.append("stock/condition updated")
        header_prefix = f"✨ **What's new:** {' · '.join(change_parts)}\n\n"

    spotlights = max(0, min(spotlight_count, total, 9))
    footer_note = (
        f" · Top {spotlights} spotlight card{'s' if spotlights != 1 else ''} below"
        if spotlights
        else ""
    )
    author_prefix = "DEAL DIGEST UPDATE" if prev_snapshot is not None else "DEAL DIGEST"
    overview = {
        "author": {
            "name": f"{author_prefix} · UNDER {_format_price_short(max_price_cad)} CAD"
        },
        "title": f"{icon} Top {total} {plural} — Best Value Leaderboard",
        "description": (header_prefix + "\n\n".join(lines))[:4000],
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {
            "text": (
                "🟢 In stock (last scan) · ⚪ Check retailer · "
                f"Value = est. hardware / price × 100{footer_note}"
            )
        },
    }

    embeds = [overview]
    for rank, deal in enumerate(trimmed[:spotlights], start=1):
        embeds.append(
            _build_ranked_card(
                deal,
                rank,
                total,
                product_type,
                change_badge=spotlight_badges.get(rank),
            )
        )
    return embeds


def format_terminal_digest(ranked: list[RankedDeal], product_type: str) -> str:
    """Format a compact, readable CLI table for ``watcher.py --digest-preview``."""
    plural = _category_name(product_type, plural=True)
    if not ranked:
        return f"=== Top {plural} ===\n  (no current listings in freshness window)\n"

    lines = [f"=== Top {len(ranked)} {plural} (Best Value First) ==="]
    for rank, deal in enumerate(ranked, start=1):
        listing = deal.listing
        retailer_name = RETAILER_DISPLAY.get(listing.retailer, listing.retailer)
        stock_tag = {
            "in_stock": "IN STOCK",
            "out_of_stock": "OOS",
        }.get(listing.availability, "CHECK")
        short = clean_listing_title(listing.title, max_len=64)
        lines.append(
            f"  #{rank:2d} | {deal.value_index:>5} (est {_format_price_short(deal.fair_value_cad):>6}) "
            f"| {_format_price_short(listing.price_cad):>7} | {stock_tag:<8} | {retailer_name:<16} "
            f"| {_spec_pills(listing)}"
        )
        lines.append(f"      {short}  <{listing.url}>")
    return "\n".join(lines) + "\n"


MAX_EMBEDS_PER_POST = 10
MAX_CHARS_PER_POST = 5800


def _embed_char_count(embed: dict) -> int:
    """Count characters counted toward Discord's 6,000-char multi-embed limit."""
    total = len(str(embed.get("title") or ""))
    total += len(str(embed.get("description") or ""))
    footer = embed.get("footer")
    if isinstance(footer, dict):
        total += len(str(footer.get("text") or ""))
    author = embed.get("author")
    if isinstance(author, dict):
        total += len(str(author.get("name") or ""))
    for field in embed.get("fields") or ():
        if isinstance(field, dict):
            total += len(str(field.get("name") or ""))
            total += len(str(field.get("value") or ""))
    return total


def _chunk_embeds(
    embeds: list[dict],
    *,
    max_embeds: int = MAX_EMBEDS_PER_POST,
    max_chars: int = MAX_CHARS_PER_POST,
) -> list[list[dict]]:
    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_chars = 0
    for embed in embeds:
        size = _embed_char_count(embed)
        if current and (len(current) >= max_embeds or current_chars + size > max_chars):
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(embed)
        current_chars += size
    if current:
        chunks.append(current)
    return chunks


def _retry_after_seconds(resp: httpx.Response) -> float:
    retry_after: float | None = None
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            retry_after = float(body["retry_after"])
    except Exception:
        pass
    if retry_after is None:
        headers = getattr(resp, "headers", None)
        header = headers.get("Retry-After") if headers is not None else None
        if header is not None:
            try:
                retry_after = float(header)
            except ValueError:
                retry_after = None
    if retry_after is None or retry_after < 0:
        return 1.0
    return min(retry_after, 60.0)


def post(
    webhook_url: str,
    embeds: list[dict],
    *,
    max_rate_limit_retries: int = 3,
) -> bool:
    """POST one or more embeds to a Discord webhook. Returns True on success."""
    if not embeds:
        return True
    ok = True
    # Discord accepts up to 10 embeds and 6,000 total embed chars per request.
    for chunk in _chunk_embeds(embeds):
        payload = {"embeds": chunk}
        resp = None
        for attempt in range(max_rate_limit_retries + 1):
            try:
                resp = httpx.post(webhook_url, json=payload, timeout=15.0)
            except Exception as e:
                logger.error("discord post failed: %s", e)
                return False
            if resp.status_code == 429 and attempt < max_rate_limit_retries:
                delay = _retry_after_seconds(resp)
                logger.warning(
                    "discord webhook rate-limited (HTTP 429); retrying in %.2fs",
                    delay,
                )
                time.sleep(delay)
                continue
            break
        if resp is None or resp.status_code >= 400:
            logger.error(
                "discord webhook returned HTTP %s: %s",
                resp.status_code if resp is not None else "unknown",
                resp.text[:300] if resp is not None else "",
            )
            ok = False
    return ok


def build_summary_embed(
    retailer: str,
    shown_count: int,
    suppressed_count: int,
) -> dict:
    """Build a summary embed when we suppressed alerts to avoid flooding."""
    retailer_name = RETAILER_DISPLAY.get(retailer, retailer)
    total = shown_count + suppressed_count
    return {
        "title": f"{retailer_name}: {total} matches under ceiling",
        "description": (
            f"Showing first **{shown_count}** alerts above; **{suppressed_count}** "
            "more matches are stored in state.db but not posted to keep the "
            "channel readable. Tighten the tier ceiling for the noisy tier "
            "or adjust `max_alerts_per_retailer` in `config.yaml`."
        ),
        "color": COLOR_ERROR,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": f"summary - {retailer}"},
    }


def post_error(webhook_url: str, retailer: str, message: str) -> None:
    """Post a single 'scraper broken' notice."""
    embed = {
        "title": f"⚠ {retailer} scraper issue",
        "description": message[:1500],
        "color": COLOR_ERROR,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": "price-watcher"},
    }
    post(webhook_url, [embed])


# --------------------------------------------------------------------------
# CLI: `python -m notifier.discord --test` smoke-tests the webhook.

def _cli() -> int:
    parser = argparse.ArgumentParser(description="Discord notifier smoke test")
    parser.add_argument(
        "--test", action="store_true",
        help="Post sample laptop + prebuilt embeds to the configured webhook",
    )
    args = parser.parse_args()

    load_dotenv()
    url = os.getenv("DISCORD_WEBHOOK_URL")
    if not url:
        print("DISCORD_WEBHOOK_URL not set in .env", file=sys.stderr)
        return 1

    if args.test:
        sample_laptop = Listing(
            retailer="newegg_ca",
            sku="TEST-001",
            url="https://www.newegg.ca/",
            title="TEST — Sample gaming laptop with Ryzen 9 8945HX, 32GB DDR5, 1TB SSD, RTX 4080",
            cpu="8945HX",
            ram_gb=32,
            gpu="RTX 4080",
            price_cad=Decimal("1799.00"),
            image_url=None,
            condition="new",
            availability="in_stock",
        )
        sample_prebuilt = Listing(
            retailer="bestbuy_prebuilts",
            sku="TEST-PC-001",
            url="https://www.bestbuy.ca/",
            title="TEST — Lenovo Legion Tower 5i Desktop RTX 5070, Ryzen 7 7800X3D, 32GB DDR5, 2TB SSD",
            cpu="7800X3D",
            ram_gb=32,
            gpu="RTX 5070",
            price_cad=Decimal("1899.00"),
            image_url=None,
            condition="new",
            product_type="prebuilt",
            availability="in_stock",
        )
        embeds = [
            build_alert_digest_embed([
                (sample_laptop, "NEW", None),
                (sample_prebuilt, "DROP", Decimal("2199.00")),
            ]),
            build_embed(sample_laptop, "NEW", None),
            build_embed(sample_prebuilt, "DROP", Decimal("2199.00")),
        ]
        post(url, embeds)
        print("Posted test digest + laptop + prebuilt embeds. Check your Discord channel.")
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(_cli())

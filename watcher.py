"""laptop-price-watcher entry point (laptops + prebuilt gaming desktops).

Loads config.yaml, expands watch_tiers (laptops by CPU) and prebuilt_watch_tiers
(prebuilt desktops by GPU) into ceiling maps, runs each configured retailer,
diffs against state.db, fires Discord embeds on NEW/DROP, posts a daily
scannable digest (or legacy stack), and writes back state.

Flags:
    --once               single run, then exit (default behavior anyway)
    --dry-run            print would-be alerts; no Discord, no DB writes
    --retailer NAME      restrict to one retailer (repeatable)
    --digest-preview     print current Top 10 laptops & prebuilts from state.db
    --debug              print scan stats per retailer
"""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

import yaml
from dotenv import load_dotenv

from notifier import discord as notifier
from ranking import digest_snapshot, rank_listings
from retailers._components import is_modern_desktop_cpu, normalize_gpu
from retailers.base import (
    Listing,
    Retailer,
    RetailerBlockedError,
    RetailerParseError,
)
from store.sqlite import Store


REPO_ROOT = Path(__file__).parent
DEFAULT_CONFIG = REPO_ROOT / "config.yaml"
DEFAULT_DB = REPO_ROOT / "state.db"


# Module path per retailer key; class name follows CamelCase convention.
RETAILER_REGISTRY = {
    "bestbuy_ca":      ("retailers.bestbuy_ca",      "BestBuyCA"),
    "newegg_ca":       ("retailers.newegg_ca",       "NeweggCA"),
    "canadacomputers": ("retailers.canadacomputers", "CanadaComputers"),
    "memoryexpress":   ("retailers.memoryexpress",   "MemoryExpress"),
    "walmart_ca":      ("retailers.walmart_ca",      "WalmartCA"),
    "apple_ca":        ("retailers.apple_ca",        "AppleCA"),
    "lenovo_ca":       ("retailers.lenovo_ca",       "LenovoCA"),
    "redflagdeals":    ("retailers.redflagdeals",    "RedFlagDeals"),
    "visions_ca":      ("retailers.visions_ca",      "VisionsCA"),
    "bestbuy_prebuilts": (
        "retailers.bestbuy_prebuilts", "BestBuyPrebuilts",
    ),
    "newegg_prebuilts": (
        "retailers.newegg_prebuilts", "NeweggPrebuilts",
    ),
    "walmart_prebuilts": (
        "retailers.walmart_prebuilts", "WalmartPrebuilts",
    ),
    "canadacomputers_prebuilts": (
        "retailers.canadacomputers_prebuilts", "CanadaComputersPrebuilts",
    ),
    "lenovo_prebuilts": (
        "retailers.lenovo_prebuilts", "LenovoPrebuilts",
    ),
    "memoryexpress_prebuilts": (
        "retailers.memoryexpress_prebuilts", "MemoryExpressPrebuilts",
    ),
    "redflagdeals_prebuilts": (
        "retailers.redflagdeals_prebuilts", "RedFlagDealsPrebuilts",
    ),
}


def load_config(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def expand_watch_tiers(config: dict) -> dict[str, Decimal]:
    """Flatten watch_tiers into {canonical_cpu: max_price_cad}."""
    out: dict[str, Decimal] = {}
    tiers = config.get("watch_tiers") or {}
    for _tier_name, tier in tiers.items():
        ceiling = Decimal(str(tier.get("max_price_cad", 0)))
        for cpu in tier.get("cpus", []):
            out[cpu] = ceiling
    return out


def expand_prebuilt_watch_tiers(config: dict) -> dict[str, Decimal]:
    """Flatten prebuilt_watch_tiers into {canonical_gpu: max_price_cad}."""
    out: dict[str, Decimal] = {}
    tiers = config.get("prebuilt_watch_tiers") or {}
    for _tier_name, tier in tiers.items():
        ceiling = Decimal(str(tier.get("max_price_cad", 0)))
        for gpu in tier.get("gpus", []):
            canonical = normalize_gpu(str(gpu)) or str(gpu)
            out[canonical] = ceiling
    return out


def load_retailer(key: str, config: dict) -> Retailer:
    if key not in RETAILER_REGISTRY:
        raise ValueError(f"Unknown retailer: {key}")
    mod_path, class_name = RETAILER_REGISTRY[key]
    module = importlib.import_module(mod_path)
    cls = getattr(module, class_name)
    if key == "apple_ca":
        return cls(include_refurb=config.get("apple_include_refurb", True))
    return cls()


def listing_passes_filters(
    listing: Listing,
    config: dict,
) -> bool:
    """Apply availability, condition, and RAM filters before alerts."""
    if listing.availability == "out_of_stock":
        return False
    conditions = set(config.get("conditions", ["new"]))
    apple_refurb_ok = config.get("apple_include_refurb", False)

    if listing.condition not in conditions:
        if not (listing.retailer == "apple_ca"
                and listing.condition == "refurb"
                and apple_refurb_ok):
            return False

    min_ram = config.get("min_ram_gb")
    if min_ram and listing.ram_gb is not None and listing.ram_gb < min_ram:
        return False

    return True


def _print_digest_preview(config: dict, db_path: Path) -> int:
    ranking_config = config.get("ranking") or {}
    max_price = min(
        Decimal("3000"),
        Decimal(str(ranking_config.get("max_price_cad", 3000))),
    )
    max_age = float(ranking_config.get("max_age_hours", 36))
    laptop_limit = min(10, int(ranking_config.get("laptop_limit", 10)))
    prebuilt_limit = min(10, int(ranking_config.get("prebuilt_limit", 10)))

    with Store(db_path, read_only=Path(db_path).exists()) as store:
        laptop_ranked = rank_listings(
            store.current_listings(
                "laptop", max_age_hours=max_age, max_price_cad=max_price,
            ),
            product_type="laptop",
            max_price_cad=max_price,
            limit=laptop_limit,
        )
        prebuilt_ranked = rank_listings(
            store.current_listings(
                "prebuilt", max_age_hours=max_age, max_price_cad=max_price,
            ),
            product_type="prebuilt",
            max_price_cad=max_price,
            limit=prebuilt_limit,
        )

    print(notifier.format_terminal_digest(laptop_ranked, "laptop"))
    print(notifier.format_terminal_digest(prebuilt_ranked, "prebuilt"))
    return 0


def run(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("watcher")

    config = load_config(args.config)
    if getattr(args, "digest_preview", False):
        return _print_digest_preview(config, args.db)

    ceilings = expand_watch_tiers(config)
    if not ceilings:
        log.error("no CPUs configured in watch_tiers — aborting")
        return 2

    prebuilt_ceilings = expand_prebuilt_watch_tiers(config)
    require_modern_desktop_cpu = bool(config.get("prebuilt_require_modern_cpu", True))

    cpu_filter = list(ceilings.keys())
    log.info(
        "watching %d laptop CPUs across %d tiers; %d prebuilt GPUs across %d tiers",
        len(cpu_filter),
        len(config.get("watch_tiers", {})),
        len(prebuilt_ceilings),
        len(config.get("prebuilt_watch_tiers", {})),
    )

    configured_retailers = config.get("retailers", [])
    configured_prebuilts = config.get("prebuilt_retailers", [])
    if args.retailer:
        retailer_keys = [key for key in args.retailer if key in configured_retailers]
        prebuilt_keys = [key for key in args.retailer if key in configured_prebuilts]
        unknown = [
            key for key in args.retailer
            if key not in configured_retailers and key not in configured_prebuilts
        ]
        if unknown:
            log.error("unknown or disabled retailer(s): %s", ", ".join(unknown))
            return 2
    else:
        retailer_keys = configured_retailers
        prebuilt_keys = configured_prebuilts
    if not retailer_keys and not prebuilt_keys:
        log.error("no retailers configured — aborting")
        return 2

    drop_pct = float(config.get("alert_on_drop_pct", 5))

    load_dotenv()
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "")
    if not webhook_url and not args.dry_run:
        log.warning("DISCORD_WEBHOOK_URL not set; alerts will be skipped")

    # Cap alerts per retailer per cycle so a wide-open ceiling or a noisy
    # retailer can't flood the Discord channel. Beyond the cap, we still
    # write to state.db (so they're deduped on the next run) and post one
    # summary embed instead of N individual ones.
    max_per_retailer = int(config.get("max_alerts_per_retailer", 10))

    if args.dry_run:
        store = None
    else:
        store = Store(args.db)

    embeds_to_post: list[dict] = []
    posted_alert_records: list[tuple[Listing, str, Decimal | None]] = []
    alerts_to_mark: list[Listing] = []
    pending_alert_keys: set[tuple[str, str]] = set()

    for key in retailer_keys:
        try:
            retailer = load_retailer(key, config)
        except Exception as e:
            log.error("failed to load retailer %r: %s", key, e)
            continue

        log.info("running %s ...", key)
        stats = Counter()
        try:
            listings = retailer.search(cpu_filter)
        except RetailerBlockedError as e:
            log.warning("%s blocked: %s — skipping for this run", key, e)
            continue
        except RetailerParseError as e:
            log.error("%s parse error: %s", key, e)
            if webhook_url and not args.dry_run:
                notifier.post_error(webhook_url, key, str(e))
            continue
        except Exception as e:
            log.error("%s unexpected error: %s", key, e)
            continue

        stats["scanned"] = len(listings)
        retailer_alerts: list[dict] = []
        retailer_alerts_suppressed = 0

        for listing in listings:
            if listing.product_type != "laptop" or listing.cpu not in ceilings:
                continue
            stats["matched_cpu"] += 1

            # Persist negative stock observations before filtering: otherwise
            # yesterday's in-stock snapshot would remain in the catalog.
            if listing.availability == "out_of_stock":
                stats["out_of_stock"] += 1
                if store is not None:
                    store.record_listing(listing)
                continue

            if not listing_passes_filters(listing, config):
                continue
            stats["passed_filters"] += 1

            ceiling = ceilings[listing.cpu]
            if listing.price_cad <= ceiling:
                stats["under_ceiling"] += 1

            if args.dry_run:
                if listing.price_cad <= ceiling:
                    stats["would_alert_new"] += 1
                    log.info(
                        "[DRY] NEW LAPTOP %s %s — %s @ $%s (ceiling $%s)",
                        listing.retailer, listing.cpu, listing.title[:80],
                        listing.price_cad, ceiling,
                    )
                continue

            decision = store.upsert_and_diff(
                listing, ceiling, drop_pct, record_alert=False
            )
            if decision.reason is None:
                continue
            listing_key = (listing.retailer, listing.sku)
            if listing_key in pending_alert_keys:
                continue
            pending_alert_keys.add(listing_key)
            stats[f"alert_{decision.reason.lower()}"] += 1
            log.info(
                "%s LAPTOP %s %s — $%s",
                decision.reason, listing.retailer, listing.cpu, listing.price_cad,
            )
            if webhook_url:
                alerts_to_mark.append(listing)
                if len(retailer_alerts) < max_per_retailer:
                    retailer_alerts.append(
                        notifier.build_embed(listing, decision.reason, decision.prev_price)
                    )
                    posted_alert_records.append(
                        (listing, decision.reason, decision.prev_price)
                    )
                else:
                    retailer_alerts_suppressed += 1

        embeds_to_post.extend(retailer_alerts)
        if retailer_alerts_suppressed > 0:
            embeds_to_post.append(notifier.build_summary_embed(
                key, len(retailer_alerts), retailer_alerts_suppressed,
            ))
            log.warning(
                "%s: capped at %d alerts; %d more suppressed (tighten config "
                "ceilings or adjust max_alerts_per_retailer)",
                key, len(retailer_alerts), retailer_alerts_suppressed,
            )

        log.info("%s stats: %s", key, dict(stats))

    # Prebuilt gaming desktops: catalogued for daily value rankings AND eligible
    # for NEW/DROP webhook alerts when prebuilt_watch_tiers is configured.
    ranking_config = config.get("ranking") or {}
    max_print_price = min(
        Decimal("3000"),
        Decimal(str(ranking_config.get("max_price_cad", 3000))),
    )
    for key in prebuilt_keys:
        try:
            retailer = load_retailer(key, config)
        except Exception as e:
            log.error("failed to load prebuilt retailer %r: %s", key, e)
            continue

        log.info("running %s ...", key)
        stats = Counter()
        try:
            listings = retailer.search([])
        except RetailerBlockedError as e:
            log.warning("%s blocked: %s — skipping for this run", key, e)
            continue
        except RetailerParseError as e:
            log.error("%s parse error: %s", key, e)
            if webhook_url and not args.dry_run:
                notifier.post_error(webhook_url, key, str(e))
            continue
        except Exception as e:
            log.error("%s unexpected error: %s", key, e)
            continue

        stats["scanned"] = len(listings)
        retailer_alerts = []
        retailer_alerts_suppressed = 0

        for listing in listings:
            if listing.product_type != "prebuilt":
                continue
            stats["matched_prebuilt"] += 1
            if listing.availability == "out_of_stock":
                stats["out_of_stock"] += 1
                if store is not None:
                    store.record_listing(listing)
                continue
            if not listing_passes_filters(listing, config):
                continue
            stats["passed_filters"] += 1
            if listing.price_cad <= max_print_price:
                stats["under_print_cap"] += 1

            gpu_key = normalize_gpu(listing.gpu or "") or (listing.gpu or "")
            ceiling = prebuilt_ceilings.get(gpu_key)
            cpu_eligible = (
                not require_modern_desktop_cpu
                or is_modern_desktop_cpu(listing.cpu)
            )

            if ceiling is not None and cpu_eligible:
                stats["matched_alert_tier"] += 1
                if listing.price_cad <= ceiling:
                    stats["under_ceiling"] += 1
                if args.dry_run:
                    if listing.price_cad <= ceiling:
                        stats["would_alert_new"] += 1
                        log.info(
                            "[DRY] NEW PREBUILT %s %s/%s — %s @ $%s (ceiling $%s)",
                            listing.retailer, gpu_key, listing.cpu,
                            listing.title[:75], listing.price_cad, ceiling,
                        )
                    continue

                decision = store.upsert_and_diff(
                    listing, ceiling, drop_pct, record_alert=False
                )
                if decision.reason is None:
                    continue
                listing_key = (listing.retailer, listing.sku)
                if listing_key in pending_alert_keys:
                    continue
                pending_alert_keys.add(listing_key)
                stats[f"alert_{decision.reason.lower()}"] += 1
                log.info(
                    "%s PREBUILT %s %s/%s — $%s",
                    decision.reason, listing.retailer, gpu_key,
                    listing.cpu, listing.price_cad,
                )
                if webhook_url:
                    alerts_to_mark.append(listing)
                    if len(retailer_alerts) < max_per_retailer:
                        retailer_alerts.append(
                            notifier.build_embed(
                                listing, decision.reason, decision.prev_price
                            )
                        )
                        posted_alert_records.append(
                            (listing, decision.reason, decision.prev_price)
                        )
                    else:
                        retailer_alerts_suppressed += 1
            else:
                if args.dry_run:
                    continue
                store.record_listing(listing)

        embeds_to_post.extend(retailer_alerts)
        if retailer_alerts_suppressed > 0:
            embeds_to_post.append(notifier.build_summary_embed(
                key, len(retailer_alerts), retailer_alerts_suppressed,
            ))
            log.warning(
                "%s: capped at %d alerts; %d more suppressed",
                key, len(retailer_alerts), retailer_alerts_suppressed,
            )

        log.info("%s stats: %s", key, dict(stats))

    if not args.dry_run and webhook_url and embeds_to_post:
        final_alert_embeds = list(embeds_to_post)
        if len(posted_alert_records) >= 2:
            final_alert_embeds.insert(
                0, notifier.build_alert_digest_embed(posted_alert_records)
            )
        sent = notifier.post(webhook_url, final_alert_embeds)
        if sent is not False:
            if store is not None:
                store.mark_alerts_sent(alerts_to_mark)
            log.info("posted %d alert embeds to Discord", len(final_alert_embeds))
        else:
            log.error(
                "failed to post %d alert embeds to Discord; leaving %d alert(s) unmarked for retry",
                len(final_alert_embeds),
                len(alerts_to_mark),
            )

    # Daily webhook value rankings:
    #   "digest" — scannable Top-10 leaderboard + Top N spotlight cards per category
    #   "stack"  — legacy worst-to-best 10-embed stack
    #   "menu"   — disabled for webhooks (handled by persistent discord_bot.py)
    presentation = str(ranking_config.get("presentation", "menu")).lower()
    ranking_enabled = presentation in {"digest", "stack"} and (
        ranking_config.get("post_daily", True)
        or ranking_config.get("post_each_cycle", False)
    )
    if not args.dry_run and store is not None and webhook_url and ranking_enabled:
        max_age = float(ranking_config.get("max_age_hours", 36))
        laptop_limit = min(10, int(ranking_config.get("laptop_limit", 10)))
        prebuilt_limit = min(10, int(ranking_config.get("prebuilt_limit", 10)))
        spotlight_count = int(ranking_config.get("spotlight_count", 3))
        laptop_ranked = rank_listings(
            store.current_listings(
                "laptop", max_age_hours=max_age, max_price_cad=max_print_price,
            ),
            product_type="laptop",
            max_price_cad=max_print_price,
            limit=laptop_limit,
        )
        prebuilt_ranked = rank_listings(
            store.current_listings(
                "prebuilt", max_age_hours=max_age, max_price_cad=max_print_price,
            ),
            product_type="prebuilt",
            max_price_cad=max_print_price,
            limit=prebuilt_limit,
        )
        only_on_change = bool(ranking_config.get("only_on_change", True))
        post_each_cycle = bool(ranking_config.get("post_each_cycle", False))
        post_daily = bool(ranking_config.get("post_daily", True))
        posted_categories: dict[str, int] = {}

        for product_type, ranked in (
            ("laptop", laptop_ranked),
            ("prebuilt", prebuilt_ranked),
        ):
            if not ranked:
                continue
            snapshot = digest_snapshot(ranked)
            prev_snapshot = store.get_digest_snapshot(product_type)
            changed = prev_snapshot is None or snapshot != prev_snapshot
            if only_on_change and not changed:
                log.info(
                    "skipping %s %s: Top %d unchanged since last digest",
                    product_type, presentation, len(ranked),
                )
                continue

            due = post_each_cycle or (
                post_daily
                and not args.retailer
                and store.daily_ranking_due(product_type=product_type)
            )
            if not due:
                log.info(
                    "skipping %s %s: already posted today",
                    product_type, presentation,
                )
                continue

            if presentation == "digest":
                embeds = notifier.build_digest_embeds(
                    ranked,
                    product_type,
                    spotlight_count=spotlight_count,
                    max_price_cad=max_print_price,
                    prev_snapshot=prev_snapshot,
                )
            else:
                embeds = notifier.build_ranking_embeds(ranked, product_type)

            sent = notifier.post(webhook_url, embeds)
            if sent is not False:
                store.save_digest_snapshot(product_type, snapshot)
                if post_daily and not post_each_cycle:
                    store.mark_daily_ranking(product_type=product_type)
                posted_categories[product_type] = len(ranked)

        if posted_categories:
            log.info(
                "posted %s rankings: %d laptops, %d prebuilts",
                presentation,
                posted_categories.get("laptop", 0),
                posted_categories.get("prebuilt", 0),
            )
        else:
            log.info("no value ranking updates due or changed; skipping this cycle")

    if store is not None:
        store.close()

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="laptop-price-watcher")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help="Path to config.yaml")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help="Path to state.db")
    parser.add_argument("--once", action="store_true",
                        help="Single run (default behavior)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print would-be alerts; no Discord, no DB writes")
    parser.add_argument("--retailer", action="append", default=[],
                        help="Restrict to one retailer (repeatable)")
    parser.add_argument("--digest-preview", action="store_true",
                        help="Print current Top 10 laptops & prebuilts from state.db")
    parser.add_argument("--debug", action="store_true",
                        help="Verbose logging + per-retailer scan stats")
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())

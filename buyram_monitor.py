"""Live refresh & restock monitor for https://buyram.ca/shop/.

Polls BuyRAM.ca's public WooCommerce Store API, WordPress product metadata
timestamps, and the /shop/ product grid to pinpoint the exact time (within the
polling window, plus server-reported ``modified_gmt`` to the exact second)
whenever inventory, pricing, catalog membership, or the shop page refreshes.

Usage:
    python buyram_monitor.py                   # monitor continuously (15s interval)
    python buyram_monitor.py --interval 10     # custom interval in seconds
    python buyram_monitor.py --once            # run one check & diff against saved state
    python buyram_monitor.py --status          # show current state + detected refreshes
    python buyram_monitor.py --webhook         # also post refresh alerts to DISCORD_WEBHOOK_URL
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import signal
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv

logger = logging.getLogger("buyram_monitor")

SHOP_URL = "https://buyram.ca/shop/"
WC_PRODUCTS_URL = (
    "https://buyram.ca/wp-json/wc/store/v1/products"
    "?per_page=100&_fields=id,sku,name,permalink,is_in_stock,is_purchasable,"
    "low_stock_remaining,prices,add_to_cart"
)
WP_PRODUCTS_URL = (
    "https://buyram.ca/wp-json/wp/v2/product"
    "?per_page=100&_fields=id,slug,date_gmt,modified_gmt"
)

DEFAULT_STATE_PATH = Path(__file__).parent / "buyram_state.json"
DEFAULT_EVENTS_PATH = Path(__file__).parent / "buyram_events.jsonl"
DEFAULT_LOG_PATH = Path(__file__).parent / "buyram_monitor.log"
try:
    LOCAL_TZ: Any = ZoneInfo("America/Toronto")
except Exception:
    # Windows Python without tzdata: show Eastern Time (UTC-5 EST / UTC-4 EDT).
    LOCAL_TZ = timezone(timedelta(hours=-5), name="EST")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-CA,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}


def _now_pair() -> tuple[str, str]:
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(LOCAL_TZ)
    return now_utc.isoformat(), now_local.strftime("%Y-%m-%d %H:%M:%S %Z")


def _format_minor_price(prices: dict[str, Any] | None) -> str | None:
    if not isinstance(prices, dict):
        return None
    raw = prices.get("price")
    if raw is None or raw == "":
        return None
    try:
        minor = int(prices.get("currency_minor_unit", 2))
        val = int(raw) / (10 ** minor)
        return f"{val:.2f}"
    except (TypeError, ValueError):
        return str(raw)


def _extract_shop_grid_signature(html: str) -> dict[str, Any]:
    """Extract a deterministic structural snapshot of /shop/ product cards.

    Ignores volatile tokens (nonces, W3TC comments, CSRF values) so only real
    catalog, price, badge, sort-order, or stock changes alter the digest.
    """
    soup = BeautifulSoup(html, "html.parser")
    result_count_el = soup.select_one(".woocommerce-result-count")
    result_count = result_count_el.get_text(" ", strip=True) if result_count_el else ""

    cards: list[dict[str, str]] = []
    for card in soup.select(".product-small, li.product, .products .product"):
        link = card.select_one("a[href*='/shop/']") or card.select_one("a[href]")
        href = link.get("href", "").strip() if link else ""
        title_el = (
            card.select_one(".name, .woocommerce-loop-product__title, p.name a")
            or link
        )
        title = title_el.get_text(" ", strip=True) if title_el else ""
        price_el = card.select_one(".price")
        price = price_el.get_text(" ", strip=True) if price_el else ""
        badges = " | ".join(
            el.get_text(" ", strip=True)
            for el in card.select(".out-of-stock-label, .badge, .stock, .onsale")
            if el.get_text(" ", strip=True)
        )
        if title or href:
            cards.append({
                "href": href,
                "title": title,
                "price": price,
                "badges": badges,
            })

    canonical = json.dumps(
        {"result_count": result_count, "cards": cards},
        sort_keys=True,
        ensure_ascii=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return {
        "result_count": result_count,
        "card_count": len(cards),
        "hash": digest,
    }


def fetch_snapshot(
    client: httpx.Client,
    *,
    include_shop_html: bool = True,
) -> dict[str, Any]:
    """Fetch a point-in-time snapshot from BuyRAM.ca."""
    wc_resp = client.get(WC_PRODUCTS_URL)
    wc_resp.raise_for_status()
    wc_items = wc_resp.json()
    if not isinstance(wc_items, list):
        raise ValueError(f"Unexpected WC products payload type: {type(wc_items)}")

    wp_resp = client.get(WP_PRODUCTS_URL)
    wp_resp.raise_for_status()
    wp_items = wp_resp.json()
    wp_by_id = {
        int(item["id"]): item
        for item in (wp_items if isinstance(wp_items, list) else [])
        if isinstance(item, dict) and "id" in item
    }

    products: dict[str, dict[str, Any]] = {}
    for item in wc_items:
        if not isinstance(item, dict) or "id" not in item:
            continue
        pid = int(item["id"])
        wp = wp_by_id.get(pid, {})
        prices = item.get("prices") or {}
        atc = item.get("add_to_cart") or {}
        products[str(pid)] = {
            "id": pid,
            "sku": str(item.get("sku") or ""),
            "name": str(item.get("name") or ""),
            "permalink": str(item.get("permalink") or ""),
            "is_in_stock": bool(item.get("is_in_stock")),
            "is_purchasable": bool(item.get("is_purchasable")),
            "low_stock_remaining": item.get("low_stock_remaining"),
            "price_cad": _format_minor_price(prices),
            "regular_price_cad": _format_minor_price(
                {**prices, "price": prices.get("regular_price")}
                if isinstance(prices, dict) else None
            ),
            "sale_price_cad": _format_minor_price(
                {**prices, "price": prices.get("sale_price")}
                if isinstance(prices, dict) else None
            ),
            "add_to_cart_text": str(atc.get("text") or ""),
            "add_to_cart_max": atc.get("maximum"),
            "date_gmt": str(wp.get("date_gmt") or ""),
            "modified_gmt": str(wp.get("modified_gmt") or ""),
        }

    shop_sig = None
    shop_headers: dict[str, str] = {}
    if include_shop_html:
        shop_resp = client.get(SHOP_URL)
        shop_resp.raise_for_status()
        shop_sig = _extract_shop_grid_signature(shop_resp.text)
        shop_headers = {
            "date": shop_resp.headers.get("date", ""),
            "cf_cache_status": shop_resp.headers.get("cf-cache-status", ""),
            "x_proxy_cache": shop_resp.headers.get("x-proxy-cache", ""),
            "last_modified": shop_resp.headers.get("last-modified", ""),
            "etag": shop_resp.headers.get("etag", ""),
        }

    utc_iso, local_str = _now_pair()
    in_stock_ids = [
        pid for pid, prod in products.items() if prod.get("is_in_stock")
    ]
    latest_mod = max(
        (p.get("modified_gmt") or "" for p in products.values()),
        default="",
    )
    return {
        "captured_at_utc": utc_iso,
        "captured_at_local": local_str,
        "server_date": wc_resp.headers.get("date", ""),
        "product_count": len(products),
        "in_stock_count": len(in_stock_ids),
        "in_stock_ids": sorted(in_stock_ids),
        "latest_modified_gmt": latest_mod,
        "shop_grid": shop_sig,
        "shop_headers": shop_headers,
        "products": products,
    }


def diff_snapshots(
    prev: dict[str, Any] | None,
    curr: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return structured change records between two BuyRAM.ca snapshots."""
    if prev is None:
        return []

    changes: list[dict[str, Any]] = []
    prev_products: dict[str, dict[str, Any]] = prev.get("products") or {}
    curr_products: dict[str, dict[str, Any]] = curr.get("products") or {}

    for pid, prod in curr_products.items():
        if pid not in prev_products:
            changes.append({
                "kind": "product_added",
                "id": prod["id"],
                "sku": prod["sku"],
                "name": prod["name"],
                "is_in_stock": prod["is_in_stock"],
                "price_cad": prod["price_cad"],
                "modified_gmt": prod["modified_gmt"],
                "permalink": prod["permalink"],
            })
            continue
        old = prev_products[pid]
        if old.get("is_in_stock") != prod.get("is_in_stock"):
            changes.append({
                "kind": "restock" if prod["is_in_stock"] else "out_of_stock",
                "id": prod["id"],
                "sku": prod["sku"],
                "name": prod["name"],
                "old_in_stock": old.get("is_in_stock"),
                "new_in_stock": prod.get("is_in_stock"),
                "price_cad": prod["price_cad"],
                "low_stock_remaining": prod.get("low_stock_remaining"),
                "modified_gmt": prod["modified_gmt"],
                "permalink": prod["permalink"],
            })
        if old.get("price_cad") != prod.get("price_cad"):
            changes.append({
                "kind": "price_change",
                "id": prod["id"],
                "sku": prod["sku"],
                "name": prod["name"],
                "old_price_cad": old.get("price_cad"),
                "new_price_cad": prod.get("price_cad"),
                "is_in_stock": prod["is_in_stock"],
                "modified_gmt": prod["modified_gmt"],
                "permalink": prod["permalink"],
            })
        if (
            old.get("low_stock_remaining") != prod.get("low_stock_remaining")
            and old.get("is_in_stock") == prod.get("is_in_stock")
        ):
            changes.append({
                "kind": "stock_qty_change",
                "id": prod["id"],
                "sku": prod["sku"],
                "name": prod["name"],
                "old_qty": old.get("low_stock_remaining"),
                "new_qty": prod.get("low_stock_remaining"),
                "modified_gmt": prod["modified_gmt"],
            })
        if old.get("modified_gmt") != prod.get("modified_gmt"):
            changes.append({
                "kind": "modified_timestamp",
                "id": prod["id"],
                "sku": prod["sku"],
                "name": prod["name"],
                "old_modified_gmt": old.get("modified_gmt"),
                "new_modified_gmt": prod.get("modified_gmt"),
            })

    for pid, old in prev_products.items():
        if pid not in curr_products:
            changes.append({
                "kind": "product_removed",
                "id": old["id"],
                "sku": old["sku"],
                "name": old["name"],
            })

    prev_grid = prev.get("shop_grid")
    curr_grid = curr.get("shop_grid")
    if prev_grid and curr_grid and prev_grid.get("hash") != curr_grid.get("hash"):
        changes.append({
            "kind": "shop_html_change",
            "old_hash": prev_grid.get("hash"),
            "new_hash": curr_grid.get("hash"),
            "old_result_count": prev_grid.get("result_count"),
            "new_result_count": curr_grid.get("result_count"),
        })

    return changes


def summarize_historical_updates(products: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Group historical ``modified_gmt`` timestamps into refresh windows."""
    stamps: list[tuple[datetime, str]] = []
    for prod in products.values():
        raw = prod.get("modified_gmt") or ""
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)
            stamps.append((dt, prod.get("sku") or str(prod.get("id"))))
        except ValueError:
            continue
    stamps.sort(key=lambda item: item[0], reverse=True)

    clusters: list[dict[str, Any]] = []
    for dt, sku in stamps:
        if clusters:
            prev_dt = datetime.fromisoformat(clusters[-1]["end_utc"])
            if abs((prev_dt - dt).total_seconds()) <= 300:
                clusters[-1]["start_utc"] = dt.isoformat()
                clusters[-1]["count"] += 1
                clusters[-1]["skus"].append(sku)
                continue
        local_dt = dt.astimezone(LOCAL_TZ)
        clusters.append({
            "start_utc": dt.isoformat(),
            "end_utc": dt.isoformat(),
            "local_time": local_dt.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "count": 1,
            "skus": [sku],
        })
    return clusters


def _post_discord_refresh(webhook_url: str, event: dict[str, Any]) -> None:
    changes = event.get("changes") or []
    restocks = [c for c in changes if c["kind"] == "restock"]
    lines: list[str] = []
    for change in changes[:10]:
        kind = change["kind"]
        if kind == "restock":
            lines.append(
                f"🟢 **RESTOCK** [{change['name'][:65]}]({change.get('permalink', SHOP_URL)}) "
                f"— **${change.get('price_cad', '?')} CAD**"
            )
        elif kind == "out_of_stock":
            lines.append(f"🔴 **SOLD OUT** {change['name'][:65]}")
        elif kind == "price_change":
            lines.append(
                f"💲 **PRICE** {change['name'][:55]}: "
                f"${change.get('old_price_cad')} → **${change.get('new_price_cad')}**"
            )
        elif kind == "product_added":
            lines.append(
                f"🆕 **ADDED** [{change['name'][:60]}]({change.get('permalink', SHOP_URL)}) "
                f"— ${change.get('price_cad', '?')} CAD"
            )
        elif kind == "modified_timestamp":
            lines.append(
                f"🕒 **UPDATED** {change['name'][:55]} (`{change.get('new_modified_gmt')}Z`)"
            )
        elif kind == "shop_html_change":
            lines.append(
                f"🔄 **/shop/ HTML changed** (`{change.get('old_hash')}` → `{change.get('new_hash')}`)"
            )

    color = 0x57F287 if restocks else 0x5865F2
    title = (
        f"🚨 BuyRAM.ca RESTOCK ({len(restocks)} kit(s) live!)"
        if restocks
        else f"🔄 BuyRAM.ca shop refresh detected ({len(changes)} change(s))"
    )
    embed = {
        "title": title,
        "url": SHOP_URL,
        "description": "\n".join(lines)[:3900],
        "color": color,
        "fields": [
            {
                "name": "Detected (Local)",
                "value": event["detected_at_local"],
                "inline": True,
            },
            {
                "name": "Precision",
                "value": f"±{event.get('poll_window_seconds', '?')}s",
                "inline": True,
            },
            {
                "name": "In Stock Now",
                "value": f"{event.get('in_stock_count', 0)} / {event.get('product_count', 0)}",
                "inline": True,
            },
        ],
        "timestamp": event["detected_at_utc"],
        "footer": {"text": "buyram.ca refresh monitor"},
    }
    try:
        resp = httpx.post(webhook_url, json={"embeds": [embed]}, timeout=15.0)
        if resp.status_code >= 400:
            logger.error("Discord webhook returned HTTP %s", resp.status_code)
    except Exception as exc:
        logger.error("Failed to post BuyRAM alert to Discord: %s", exc)


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _append_event(path: Path, event: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def print_status(state_path: Path, events_path: Path) -> int:
    state = _load_json(state_path)
    if state is None:
        print(f"No monitor state found yet at {state_path}")
        return 1

    snap = state.get("snapshot") or {}
    meta = state.get("meta") or {}
    print("=== BuyRAM.ca Refresh Monitor Status ===")
    print(f"Started (UTC):      {meta.get('started_at_utc')}")
    print(f"Last check (UTC):   {meta.get('last_check_utc')} ({meta.get('last_check_local')})")
    print(f"Poll interval:      {meta.get('interval_seconds')}s")
    print(f"Checks / Errors:    {meta.get('checks_total', 0)} / {meta.get('errors_total', 0)}")
    print(f"Refresh events:     {meta.get('events_total', 0)}")
    print(f"Products / InStock: {snap.get('product_count', 0)} / {snap.get('in_stock_count', 0)}")
    print(f"Latest modifiedGMT: {snap.get('latest_modified_gmt')}")
    if snap.get("shop_grid"):
        print(f"Shop HTML hash:     {snap['shop_grid'].get('hash')} ({snap['shop_grid'].get('result_count')})")

    clusters = summarize_historical_updates(snap.get("products") or {})
    if clusters:
        print("\nHistorical WP product update batches (server modified_gmt):")
        for cluster in clusters[:8]:
            print(f"  {cluster['local_time']}  ({cluster['end_utc']}) — {cluster['count']} kit(s)")

    if events_path.exists():
        lines = [
            json.loads(line)
            for line in events_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        real_events = [ev for ev in lines if ev.get("event_type") != "baseline"]
        print(f"\nObserved live refresh events: {len(real_events)}")
        for ev in real_events[-10:]:
            kinds = Counter(c["kind"] for c in ev.get("changes", []))
            print(
                f"  [{ev['detected_at_local']}] (±{ev.get('poll_window_seconds')}s) "
                f"in_stock={ev.get('in_stock_count')} changes={dict(kinds)}"
            )
    return 0


def run_monitor(args: argparse.Namespace) -> int:
    log_handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if args.log_file:
        log_handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=log_handlers,
        force=True,
    )
    if not args.debug:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)

    if args.status:
        return print_status(args.state_file, args.events_file)

    load_dotenv()
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip() if args.webhook else ""

    stop_requested = False
    stop_signal: int | None = None

    def _handle_stop(signum, _frame):
        nonlocal stop_requested, stop_signal
        stop_signal = signum
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop)

    saved = _load_json(args.state_file)
    prev_snapshot = saved.get("snapshot") if isinstance(saved, dict) else None
    utc_iso, local_str = _now_pair()
    meta = (saved.get("meta") if isinstance(saved, dict) else None) or {
        "started_at_utc": utc_iso,
        "started_at_local": local_str,
        "checks_total": 0,
        "errors_total": 0,
        "events_total": 0,
    }
    meta["interval_seconds"] = args.interval
    meta["pid"] = os.getpid()

    backoff = args.interval
    last_check_ts = time.monotonic()
    poll_index = 0

    with httpx.Client(headers=HEADERS, timeout=20.0, follow_redirects=True) as client:
        while not stop_requested:
            poll_index += 1
            include_html = (
                prev_snapshot is None
                or args.once
                or (poll_index % max(1, args.html_every) == 0)
            )
            now_mono = time.monotonic()
            elapsed = round(now_mono - last_check_ts, 1) if poll_index > 1 else 0.0
            last_check_ts = now_mono

            try:
                snap = fetch_snapshot(client, include_shop_html=include_html)
                # Preserve last known shop_grid when we skipped HTML this tick.
                if snap["shop_grid"] is None and prev_snapshot is not None:
                    snap["shop_grid"] = prev_snapshot.get("shop_grid")
                    snap["shop_headers"] = prev_snapshot.get("shop_headers")

                changes = diff_snapshots(prev_snapshot, snap)
                # If API changed on a tick where HTML was skipped, fetch HTML immediately
                # so we capture whether /shop/ refreshed in lockstep.
                if changes and not include_html:
                    try:
                        shop_resp = client.get(SHOP_URL)
                        if shop_resp.status_code == 200:
                            snap["shop_grid"] = _extract_shop_grid_signature(shop_resp.text)
                            changes = diff_snapshots(prev_snapshot, snap)
                    except Exception as exc:
                        logger.debug("Follow-up /shop/ fetch failed: %s", exc)

                meta["checks_total"] = int(meta.get("checks_total", 0)) + 1
                meta["last_check_utc"] = snap["captured_at_utc"]
                meta["last_check_local"] = snap["captured_at_local"]
                backoff = args.interval

                if prev_snapshot is None:
                    baseline_event = {
                        "event_type": "baseline",
                        "detected_at_utc": snap["captured_at_utc"],
                        "detected_at_local": snap["captured_at_local"],
                        "server_date": snap["server_date"],
                        "product_count": snap["product_count"],
                        "in_stock_count": snap["in_stock_count"],
                        "latest_modified_gmt": snap["latest_modified_gmt"],
                        "shop_grid": snap["shop_grid"],
                    }
                    _append_event(args.events_file, baseline_event)
                    logger.info(
                        "Baseline captured: %d products (%d in stock), latest modified_gmt=%s, shop_hash=%s",
                        snap["product_count"],
                        snap["in_stock_count"],
                        snap["latest_modified_gmt"],
                        (snap.get("shop_grid") or {}).get("hash"),
                    )
                elif changes:
                    event = {
                        "event_type": "refresh",
                        "detected_at_utc": snap["captured_at_utc"],
                        "detected_at_local": snap["captured_at_local"],
                        "server_date": snap["server_date"],
                        "poll_window_seconds": elapsed or args.interval,
                        "product_count": snap["product_count"],
                        "in_stock_count": snap["in_stock_count"],
                        "latest_modified_gmt": snap["latest_modified_gmt"],
                        "changes": changes,
                    }
                    _append_event(args.events_file, event)
                    meta["events_total"] = int(meta.get("events_total", 0)) + 1
                    logger.warning(
                        "REFRESH DETECTED at %s (±%ss): %d change(s), %d in stock — %s",
                        snap["captured_at_local"],
                        event["poll_window_seconds"],
                        len(changes),
                        snap["in_stock_count"],
                        Counter(c["kind"] for c in changes),
                    )
                    if webhook_url:
                        _post_discord_refresh(webhook_url, event)
                else:
                    if poll_index % 20 == 0:
                        logger.info(
                            "Heartbeat #%d: no change (%d products, %d in stock, latest mod=%s)",
                            meta["checks_total"],
                            snap["product_count"],
                            snap["in_stock_count"],
                            snap["latest_modified_gmt"],
                        )

                prev_snapshot = snap
                _save_json(args.state_file, {"meta": meta, "snapshot": snap})

            except httpx.HTTPStatusError as exc:
                meta["errors_total"] = int(meta.get("errors_total", 0)) + 1
                code = exc.response.status_code
                if code in (403, 429, 503):
                    backoff = min(300, max(backoff * 2, 30))
                    logger.warning(
                        "BuyRAM.ca returned HTTP %s; backing off to %ss",
                        code, backoff,
                    )
                else:
                    logger.warning("BuyRAM.ca HTTP %s: %s", code, exc)
                _save_json(args.state_file, {"meta": meta, "snapshot": prev_snapshot})
            except Exception as exc:
                meta["errors_total"] = int(meta.get("errors_total", 0)) + 1
                backoff = min(180, max(backoff * 2, 30))
                logger.warning("Check failed (%s); retrying in %ss", exc, backoff)
                _save_json(args.state_file, {"meta": meta, "snapshot": prev_snapshot})

            if args.once:
                break

            sleep_until = time.monotonic() + backoff
            while not stop_requested and time.monotonic() < sleep_until:
                time.sleep(min(0.5, sleep_until - time.monotonic()))

    if stop_signal is not None:
        logger.info("Received signal %s; stopping cleanly...", stop_signal)

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Monitor https://buyram.ca/shop/ for exact refresh/restock times"
    )
    parser.add_argument(
        "--interval", type=int, default=15,
        help="Seconds between API checks (default: 15)",
    )
    parser.add_argument(
        "--html-every", type=int, default=4,
        help="Also check /shop/ HTML every N API polls (default: 4)",
    )
    parser.add_argument(
        "--once", action="store_true",
        help="Run a single check and exit",
    )
    parser.add_argument(
        "--status", action="store_true",
        help="Print monitor status and detected refresh times",
    )
    parser.add_argument(
        "--webhook", action="store_true",
        help="Send Discord webhook notifications on refresh (uses DISCORD_WEBHOOK_URL)",
    )
    parser.add_argument(
        "--state-file", type=Path, default=DEFAULT_STATE_PATH,
        help="Path to persisted snapshot JSON",
    )
    parser.add_argument(
        "--events-file", type=Path, default=DEFAULT_EVENTS_PATH,
        help="Path to append-only JSONL refresh log",
    )
    parser.add_argument(
        "--log-file", type=Path, default=DEFAULT_LOG_PATH,
        help="Path to human-readable monitor log",
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="Verbose debug logging",
    )
    args = parser.parse_args(argv)
    return run_monitor(args)


if __name__ == "__main__":
    sys.exit(main())

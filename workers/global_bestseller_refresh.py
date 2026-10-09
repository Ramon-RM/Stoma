"""
workers/global_bestseller_refresh.py
------------------------------------------------------------------------------
NEW FILE. workers/bar_refresh.py (India) is not touched.

Runs every BSR_REFRESH_INTERVAL_HOURS (config/constants.py — shared, not
duplicated) for each global marketplace. For every DISTINCT asin+marketplace
in global_competitor_watchlist, scrapes ONCE (not once per user tracking
it), writes a snapshot, and updates last_known_* on every matching
watchlist row across all users tracking that ASIN.

NO ALERT GENERATION HERE — same degrade as global_tracker.py: the
global_alerts table doesn't exist yet, so this worker only ever writes
snapshots + updates watchlist rows. Once global_alerts + a
global_alert_engine.py exist, this file gets one new call added at the
bottom of _refresh_one_asin(), nothing else changes.

CREDIT DEDUCTION: mirrors India's "Daily background worker (auto-deducted
per tracked ASIN per day)" — CreditCost.DAILY_TRACK_PER_ASIN, deducted
once PER USER per ASIN refreshed (not once per scrape). If a user is out
of credits, that user's row is still refreshed with fresh data (the scrape
already happened and shouldn't be wasted) but no credit is deducted and a
warning is logged — same "don't block on a non-critical failure" pattern
used throughout the global_* files.
"""

import asyncio
from typing import Optional
from config.database import get_service_client
from config.global_constants import Marketplace, MARKETPLACE_CONFIG
from config.constants import CreditCost
from services.scraper.global_brightdata_client import scrape_global_amazon_product
from services.scraper.global_amazon_scraper import parse_product_page
from services.billing.global_credit_manager import check_global_credits, deduct_global_credits
from logs.logger import get_logger
from services.competitor.global_alert_engine import run_alert_check_for_asin
from services.scale.listing import record_refresh

logger = get_logger(__name__)

# Small delay between scrapes so we don't hammer Bright Data with a burst
# of requests when the watchlist is large. Tune based on your Bright Data
# concurrency limits.
_SCRAPE_DELAY_SEC = 1.5


async def run_global_bestseller_refresh() -> dict:
    """
    Entry point called by the scheduler. Runs both marketplaces sequentially
    (not in parallel) to keep Bright Data load predictable. Returns a
    summary dict for logging.
    """
    summary = {"US": {"asins": 0, "refreshed": 0, "failed": 0},
               "GB": {"asins": 0, "refreshed": 0, "failed": 0}}

    for marketplace in (Marketplace.US, Marketplace.GB):
        result = await _refresh_marketplace(marketplace)
        summary[marketplace.value] = result

    logger.info(f"[global] Bestseller refresh complete: {summary}")
    return summary


async def _refresh_marketplace(marketplace: Marketplace) -> dict:
    # Background workers have no logged-in user, so the anon client's RLS
    # scope (auth.uid() = user_id) blocks it from ever seeing a row here —
    # this silently returned an empty list forever. Service client bypasses
    # RLS, same as every other cross-user background job in this codebase.
    db = get_service_client()
    refreshed, failed = 0, 0

    try:
        from services.scale.billing import blocked_users
        blocked = blocked_users(marketplace.value)
        res = (db.table("global_competitor_watchlist").select("asin, user_id")
               .eq("marketplace", marketplace.value).execute())
        asins = sorted({row["asin"] for row in (res.data or []) if row["user_id"] not in blocked})
    except Exception as e:
        logger.error(f"[global] Failed to load watchlist ASINs [{marketplace.value}]: {e}")
        return {"asins": 0, "refreshed": 0, "failed": 0}

    logger.info(f"[global] Refreshing {len(asins)} distinct ASINs [{marketplace.value}]")

    for asin in asins:
        try:
            ok = await _refresh_one_asin(asin, marketplace)
            if ok:
                refreshed += 1
            else:
                failed += 1
        except Exception as e:
            logger.warning(f"[global] Refresh failed for {asin} [{marketplace.value}]: {e}")
            failed += 1
        await asyncio.sleep(_SCRAPE_DELAY_SEC)

    return {"asins": len(asins), "refreshed": refreshed, "failed": failed}


async def _refresh_one_asin(asin: str, marketplace: Marketplace) -> bool:
    html = await scrape_global_amazon_product(asin, marketplace)
    if not html:
        logger.warning(f"[global] Scrape returned nothing for {asin} [{marketplace.value}]")
        return False

    product = parse_product_page(html, asin, marketplace)
    if not product:
        return False

    _write_snapshot(asin, marketplace, product)
    record_refresh(marketplace.value, asin, product)
    _write_product_cache(product, marketplace)
    _update_watchlist_rows(asin, marketplace, product)
    run_alert_check_for_asin(asin, marketplace)

    return True


def _write_snapshot(asin: str, marketplace: Marketplace, data: dict) -> None:
    try:
        db = get_service_client()
        db.table("global_competitor_snapshots").insert({
            "asin":           asin,
            "marketplace":    marketplace.value,
            "price":          data.get("price", 0),
            "original_price": data.get("original_price"),
            "bsr":            data.get("bsr"),
            "bsr_category":   data.get("bsr_category"),
            "rating":         data.get("rating", 0),
            "review_count":   data.get("review_count", 0),
            "seller_count":   data.get("seller_count") or 0,
            "in_stock":       data.get("in_stock", True),
        }).execute()
    except Exception as e:
        logger.warning(f"[global] Snapshot write failed (non-fatal) for {asin} [{marketplace.value}]: {e}")


def _write_product_cache(data: dict, marketplace: Marketplace) -> None:
    try:
        if not data.get("asin"):
            return
        db = get_service_client()
        domain = MARKETPLACE_CONFIG[marketplace]["domain"]
        db.table("global_product_cache").upsert({
            "asin":         data["asin"],
            "marketplace":  marketplace.value,
            "title":        data.get("title", ""),
            "brand":        data.get("brand"),
            "image_url":    data.get("image_url"),
            "image_urls":   data.get("image_urls", []),
            "platform_url": data.get("platform_url", f"https://www.{domain}/dp/{data['asin']}"),
            "price":        data.get("price", 0),
            "bsr":          data.get("bsr"),
            "bsr_category": data.get("bsr_category"),
            "rating":       data.get("rating", 0),
            "review_count": data.get("review_count", 0),
            "in_stock":     data.get("in_stock", True),
            "variants":     data.get("variants", []),
            "best_seller_colors": data.get("best_seller_colors", []),
            "bullet_points": data.get("bullet_points", []),
        }, on_conflict="asin,marketplace").execute()
    except Exception as e:
        logger.warning(f"[global] Product cache write failed (non-fatal): {e}")


def _update_watchlist_rows(asin: str, marketplace: Marketplace, data: dict) -> None:
    """
    Updates last_known_* on EVERY watchlist row for this asin+marketplace
    (one row per user tracking it), and deducts DAILY_TRACK_PER_ASIN credits
    per user — matching India's "1 credit/day per product" convention.
    """
    db = get_service_client()

    try:
        db.table("global_competitor_watchlist").update({
            "last_known_price":        data.get("price", 0),
            "last_known_bsr":          data.get("bsr"),
            "last_known_rating":       data.get("rating", 0),
            "last_known_review_count": data.get("review_count", 0),
            "last_known_in_stock":     data.get("in_stock", True),
        }).eq("asin", asin).eq("marketplace", marketplace.value).execute()
    except Exception as e:
        logger.warning(f"[global] Watchlist update failed for {asin} [{marketplace.value}]: {e}")
        return

    from services.scale.billing import billing_enabled
    if billing_enabled(marketplace.value):
        return      # credits are charged once per day by /internal/daily-billing, not per refresh run

    try:
        rows_res = (
            db.table("global_competitor_watchlist")
            .select("user_id")
            .eq("asin", asin)
            .eq("marketplace", marketplace.value)
            .execute()
        )
        user_ids = [r["user_id"] for r in (rows_res.data or [])]
    except Exception:
        return

    for user_id in user_ids:
        try:
            check_global_credits(user_id, CreditCost.DAILY_TRACK_PER_ASIN)
            deduct_global_credits(
                user_id=user_id,
                cost=CreditCost.DAILY_TRACK_PER_ASIN,
                action="global_daily_track",
                description=f"Daily tracking: {asin} [{marketplace.value}]",
            )
        except Exception:
            # Out of credits or deduction failed — data is already refreshed
            # for this user, just skip the charge. Non-fatal by design.
            logger.info(f"[global] Skipped daily-track charge for user={user_id} asin={asin} (insufficient credits or error)")
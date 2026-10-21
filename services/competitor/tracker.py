"""
services/competitor/tracker.py
--------------------------------
Core logic for the Competitor Tracker feature.

Functions:
  add_to_watchlist(user_id, request)     → scrape ASIN, save snapshot, add to watchlist
  get_watchlist(user_id)                 → list all tracked ASINs with latest data
  get_competitor_detail(user_id, asin)   → full history + alerts for one ASIN
  remove_from_watchlist(user_id, asin)   → stop tracking
  refresh_competitor(user_id, asin)      → manual refresh, deducts credits
  mark_alerts_read(user_id, asin)        → marks all alerts for ASIN as read
"""

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform, PLAN_TRACKER_LIMIT, Plan
from services.scraper.brightdata_client import scrape_amazon_product, scrape_flipkart_product
from services.scraper.amazon_scraper import parse_product_page
from models.competitor import (
    CompetitorAddRequest, WatchlistItem, WatchlistResponse,
    CompetitorDetailResponse, AlertRule, Alert, AlertType, AlertSeverity,
    CompetitorSnapshot
)
from logs.logger import get_logger
from services.competitor.alert_engine import run_alert_check_for_asin, backfill_alerts
from services.scale.listing import record_refresh
from services.scale.common import latest_snapshot_map, effective_since

logger = get_logger(__name__)


async def add_to_watchlist(user_id: str, plan: str, request: CompetitorAddRequest) -> dict:
    """
    Scrapes the ASIN immediately, saves first snapshot, adds to watchlist.
    Returns the newly tracked product data.
    Raises ValueError if watchlist is full for user's plan.
    """
    db = get_service_client()

    # Check slot limit for user's plan
    plan_enum = Plan(plan)
    limit = PLAN_TRACKER_LIMIT[plan_enum]

    count_res = (
        db.table("competitor_watchlist")
        .select("id", count="exact")
        .eq("user_id", user_id)
        .execute()
    )
    current_count = count_res.count or 0

    if current_count >= limit:
        raise ValueError(
            f"Watchlist full. Your {plan} plan allows {limit} tracked products. "
            f"Upgrade to track more."
        )

    # Check if already tracking this ASIN
    existing = (
        db.table("competitor_watchlist")
        .select("id")
        .eq("user_id", user_id)
        .eq("asin", request.asin)
        .eq("platform", request.platform.value)
        .execute()
    )
    if existing.data:
        raise ValueError(f"Already tracking {request.asin} on {request.platform.value}")

    # Scrape the product to get initial data
    logger.info(f"Scraping {request.asin} for watchlist add")
    product_data = await _scrape_product(request.asin, request.platform)

    if not product_data:
        raise ValueError(f"Could not fetch product {request.asin}. Check the ASIN and try again.")

    price        = product_data.get("price", 0)
    rating       = product_data.get("rating", 0)
    review_count = product_data.get("review_count", 0)
    bsr          = product_data.get("bsr")
    title        = product_data.get("title", "")
    image_url    = product_data.get("image_url")

    now = datetime.now(timezone.utc).isoformat()

    # Save first snapshot
    _write_snapshot(request.asin, request.platform, product_data)
    if request.platform == Platform.AMAZON:
        record_refresh("IN", request.asin, product_data)      # in add_to_watchlist use request.asin / request.platform

    # Add to watchlist
    db.table("competitor_watchlist").insert({
        "user_id":                  user_id,
        "asin":                     request.asin,
        "platform":                 request.platform.value,
        "nickname":                 request.nickname,
        "alert_price_change_pct":   request.alert_on_price_change_pct,
        "alert_bsr_change_pct":     request.alert_on_bsr_change_pct,
        "alert_review_spike":       request.alert_on_review_spike,
        "alert_stock_change":       request.alert_on_stock_change,
        "last_known_price":         price,
        "last_known_bsr":           bsr,
        "last_known_rating":        rating,
        "last_known_review_count":  review_count,
        "last_known_in_stock":      product_data.get("in_stock", True),
    }).execute()

    # Also cache in product_cache for product finder
    _write_product_cache(product_data, request.platform)

    logger.info(f"Added to watchlist: user={user_id} asin={request.asin} title={title[:40]}")

    return {
        "asin":         request.asin,
        "platform":     request.platform.value,
        "title":        title,
        "image_url":    image_url,
        "price":        price,
        "bsr":          bsr,
        "rating":       rating,
        "review_count": review_count,
        "message":      f"Now tracking {title[:50] or request.asin}",
    }


def get_watchlist(user_id: str) -> WatchlistResponse:
    """
    Returns all tracked ASINs for a user with latest snapshot data.
    Also returns unread alert count per ASIN.
    """
    db    = get_anon_client()
    plan  = _get_user_plan(user_id)
    limit = PLAN_TRACKER_LIMIT[Plan(plan)]

    watchlist_res = (
        db.table("competitor_watchlist")
        .select("*")
        .eq("user_id", user_id)
        .order("tracking_since", desc=True)
        .execute()
    )
    items_raw = watchlist_res.data or []

    # Fetch product titles and images from product_cache
    asins     = [i["asin"] for i in items_raw]
    snap_map = latest_snapshot_map("IN", asins)
    cache_map = {}
    if asins:
        cache_res = (
            db.table("product_cache")
            .select("asin, platform, title, image_url, brand")
            .in_("asin", asins)
            .execute()
        )
        for p in (cache_res.data or []):
            cache_map[f"{p['asin']}_{p['platform']}"] = p

    # Latest real reading per product. The watchlist's last_known_* columns are only refreshed by some
    # paths, so a snapshot saved by another job (e.g. the daily one) could leave "current price" stale.
    live = _latest_readings(db, asins)

    # Fetch unread alert counts
    alert_counts = {}
    if asins:
        alert_res = (
            db.table("alerts")
            .select("asin, id")
            .eq("user_id", user_id)
            .eq("is_read", False)
            .in_("asin", asins)
            .execute()
        )
        for a in (alert_res.data or []):
            alert_counts[a["asin"]] = alert_counts.get(a["asin"], 0) + 1

    items = []
    for raw in items_raw:
        asin     = raw["asin"]
        platform = raw["platform"]
        cache    = cache_map.get(f"{asin}_{platform}", {})

        items.append(WatchlistItem(
            asin=asin,
            platform=Platform(platform),
            title=cache.get("title", asin),
            brand=cache.get("brand"),
            image_url=cache.get("image_url"),
            nickname=raw.get("nickname"),
            current_price=live.get(asin, {}).get("price") or raw.get("last_known_price") or 0,
            current_bsr=live.get(asin, {}).get("bsr") or raw.get("last_known_bsr"),
            current_rating=live.get(asin, {}).get("rating") or raw.get("last_known_rating") or 0,
            current_review_count=live.get(asin, {}).get("review_count") or raw.get("last_known_review_count") or 0,
            in_stock=live.get(asin, {}).get("in_stock", raw.get("last_known_in_stock", True)),
            price_change_pct=None,
            bsr_change_pct=None,
            review_change=None,
            unread_alerts=alert_counts.get(asin, 0),
            alert_rules=AlertRule(
                price_change_pct=raw["alert_price_change_pct"],
                bsr_change_pct=raw["alert_bsr_change_pct"],
                review_spike=raw["alert_review_spike"],
                stock_change=raw["alert_stock_change"],
            ),
            tracking_since=raw["tracking_since"],
            last_updated=raw["last_updated"],
            last_snapshot_at=snap_map.get(asin),
        ))

    return WatchlistResponse(
        items=items,
        total=len(items),
        slots_used=len(items),
        slots_limit=limit,
    )


def _latest_readings(db, asins: list) -> dict:
    """{asin: {price, bsr, rating, review_count, in_stock}} from the newest snapshots.
    A failed scrape saves price 0 / no rank, so each field takes the newest USABLE value."""
    out = {}
    if not asins:
        return out
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
        rows = (db.table("competitor_snapshots")
                .select("asin, scraped_at, price, bsr, rating, review_count, in_stock")
                .in_("asin", asins).eq("platform", "amazon").gte("scraped_at", since)
                .order("scraped_at", desc=True).limit(2000).execute().data or [])
    except Exception as e:
        logger.warning(f"latest readings failed (using last_known): {e}")
        return out
    for r in rows:                                   # newest first
        cur = out.setdefault(r["asin"], {"in_stock": r.get("in_stock", True)})
        for k in ("price", "bsr", "rating", "review_count"):
            if k not in cur and r.get(k):
                cur[k] = r[k]
    return out


def get_competitor_detail(user_id: str, asin: str, platform: Platform) -> Optional[CompetitorDetailResponse]:
    """
    Returns full history + alerts for one tracked ASIN.
    """
    db = get_anon_client()

    # Verify user is tracking this ASIN
    watchlist_res = (
        db.table("competitor_watchlist")
        .select("*")
        .eq("user_id", user_id)
        .eq("asin", asin)
        .eq("platform", platform.value)
        .single()
        .execute()
    )
    if not watchlist_res.data:
        return None

    wl = watchlist_res.data

    # Get product info from cache
    cache_res = (
        db.table("product_cache")
        .select("title, brand, image_url, platform_url")
        .eq("asin", asin)
        .eq("platform", platform.value)
        .execute()
    )
    cache = cache_res.data[0] if cache_res.data else {}

    # Get 90 days of snapshots
    cutoff = effective_since(wl["tracking_since"], 90)   # chart starts the day THIS user started tracking
    snap_res = (
        db.table("competitor_snapshots")
        .select("scraped_at, price, bsr, rating, review_count, seller_count, in_stock")
        .eq("asin", asin)
        .eq("platform", platform.value)
        .gte("scraped_at", cutoff)
        .order("scraped_at", desc=False)
        .execute()
    )
    snapshots = snap_res.data or []

    # Build history arrays for charts
    price_history  = [{"date": s["scraped_at"], "price": s["price"]} for s in snapshots]
    bsr_history    = [{"date": s["scraped_at"], "bsr": s["bsr"]} for s in snapshots if s.get("bsr")]
    review_history = [{"date": s["scraped_at"], "count": s["review_count"], "rating": s["rating"]} for s in snapshots]
    seller_history = [{"date": s["scraped_at"], "seller_count": s["seller_count"]} for s in snapshots]

    # Get alerts (last 30, unread first)
    alert_res = (
        db.table("alerts")
        .select("*")
        .eq("user_id", user_id)
        .eq("asin", asin)
        .order("is_read", desc=False)
        .order("triggered_at", desc=True)
        .limit(30)
        .execute()
    )
    # Alerts are normally created by the daily refresh. If this product has history but no alerts
    # (older rows, or a refresh path that never ran the check), build them from the real snapshots once.
    if not alert_res.data and len(snapshots) >= 2:
        if backfill_alerts(asin, platform, user_id):
            alert_res = (
                db.table("alerts")
                .select("*")
                .eq("user_id", user_id)
                .eq("asin", asin)
                .order("is_read", desc=False)
                .order("triggered_at", desc=True)
                .limit(30)
                .execute()
            )
    alerts = [
        Alert(
            id=a["id"],
            asin=a["asin"],
            platform=Platform(a["platform"]),
            alert_type=AlertType(a["alert_type"]),
            severity=AlertSeverity(a["severity"]),
            message=a["message"],
            old_value=a.get("old_value"),
            new_value=a.get("new_value"),
            triggered_at=a["triggered_at"],
            is_read=a["is_read"],
        )
        for a in (alert_res.data or [])
    ]

    return CompetitorDetailResponse(
        asin=asin,
        platform=platform,
        title=cache.get("title", asin),
        brand=cache.get("brand"),
        image_url=cache.get("image_url"),
        platform_url=cache.get("platform_url", f"https://www.amazon.in/dp/{asin}"),
        nickname=wl.get("nickname"),
        price_history=price_history,
        bsr_history=bsr_history,
        review_history=review_history,
        seller_history=seller_history,
        alerts=alerts,
        alert_rules=AlertRule(
            price_change_pct=wl["alert_price_change_pct"],
            bsr_change_pct=wl["alert_bsr_change_pct"],
            review_spike=wl["alert_review_spike"],
            stock_change=wl["alert_stock_change"],
        ),
        tracking_since=wl["tracking_since"],
        last_updated=wl["last_updated"],
    )


def remove_from_watchlist(user_id: str, asin: str, platform: Platform) -> bool:
    db = get_service_client()
    db.table("competitor_watchlist").delete().eq("user_id", user_id).eq("asin", asin).eq("platform", platform.value).execute()
    logger.info(f"Removed from watchlist: user={user_id} asin={asin}")
    return True


async def refresh_competitor(user_id: str, asin: str, platform: Platform) -> dict:
    """Manual refresh — re-scrapes the product and saves new snapshot."""
    product_data = await _scrape_product(asin, platform)
    if not product_data:
        raise ValueError(f"Scrape failed for {asin}")

    if not _write_snapshot(asin, platform, product_data):
        raise ValueError(f"Could not save the new reading for {asin}. Please try again.")
    if platform == Platform.AMAZON:
        record_refresh("IN", asin, product_data)

    # Update last_known values in watchlist
    db = get_service_client()
    db.table("competitor_watchlist").update({
        "last_known_price":        product_data.get("price", 0),
        "last_known_bsr":          product_data.get("bsr"),
        "last_known_rating":       product_data.get("rating", 0),
        "last_known_review_count": product_data.get("review_count", 0),
        "last_known_in_stock":     product_data.get("in_stock", True),
    }).eq("user_id", user_id).eq("asin", asin).execute()

    # A manual refresh used to save the new reading WITHOUT checking it, so the daily run then saw
    # "no change" and the alert never appeared. Check it now.
    if platform == Platform.AMAZON:
        await asyncio.to_thread(run_alert_check_for_asin, asin, platform)

    return {
        "asin":         asin,
        "price":        product_data.get("price"),
        "bsr":          product_data.get("bsr"),
        "rating":       product_data.get("rating"),
        "review_count": product_data.get("review_count"),
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    }


def mark_alerts_read(user_id: str, asin: str) -> None:
    db = get_service_client()
    db.table("alerts").update({"is_read": True}).eq("user_id", user_id).eq("asin", asin).execute()


# ── Internal helpers ───────────────────────────────────────────────────────

async def _scrape_product(asin: str, platform: Platform) -> Optional[dict]:
    """Scrapes product detail page and returns parsed dict."""
    if platform == Platform.AMAZON:
        html = await scrape_amazon_product(asin)
        if not html:
            return None
        return await asyncio.to_thread(parse_product_page, html, asin)               # India
    else:
        # Flipkart — asin here is the product URL for Flipkart
        html = await scrape_flipkart_product(asin)
        if not html:
            return None
        # Flipkart parser Phase 2 — return basic structure for now
        return {"asin": asin, "platform": "flipkart", "title": asin, "price": 0, "rating": 0, "review_count": 0}


def _write_snapshot(asin: str, platform: Platform, data: dict) -> bool:
    row = {
        "asin": asin, "platform": platform.value,
        "price": data.get("price") or 0, "original_price": data.get("original_price"),
        "bsr": data.get("bsr"), "bsr_category": data.get("bsr_category"),
        "rating": data.get("rating") or 0, "review_count": data.get("review_count") or 0,
        "seller_count": data.get("seller_count") or 0,
        "in_stock": data.get("in_stock", True), "price_source": data.get("price_source"),
    }
    for attempt in (1, 2):
        try:
            get_service_client().table("competitor_snapshots").insert(row).execute()
            return True
        except Exception as e:
            logger.error(f"SNAPSHOT WRITE FAILED asin={asin} attempt={attempt}: {e}")
            get_service_client.cache_clear()   # drop the dead connection; next call builds a fresh client
    return False


def _write_product_cache(data: dict, platform: Platform) -> None:
    """Caches product in product_cache table."""
    try:
        if not data.get("asin"):
            return
        db = get_service_client()
        db.table("product_cache").upsert({
            "asin":         data["asin"],
            "platform":     platform.value,
            "title":        data.get("title", ""),
            "brand":        data.get("brand"),
            "image_url":    data.get("image_url"),
            "image_urls":   data.get("image_urls", []),
            "platform_url": data.get("platform_url", f"https://www.amazon.in/dp/{data['asin']}"),
            "price":        data.get("price", 0),
            "bsr":          data.get("bsr"),
            "bsr_category": data.get("bsr_category"),
            "rating":       data.get("rating", 0),
            "review_count": data.get("review_count", 0),
            "in_stock":     data.get("in_stock", True),
            "variants":     data.get("variants", []),
            "best_seller_colors": data.get("best_seller_colors", []),
            "bullet_points":data.get("bullet_points", []),
        }, on_conflict="asin,platform").execute()
    except Exception as e:
        logger.warning(f"Product cache write failed (non-fatal): {e}")


def _get_user_plan(user_id: str) -> str:
    try:
        db  = get_anon_client()
        res = db.table("profiles").select("plan").eq("id", user_id).single().execute()
        return res.data["plan"] if res.data else "starter"
    except Exception:
        return "starter"

def _charge_india_daily(asin: str, platform: Platform) -> None:
    """Per-run 1 credit per user per product. Skipped when the once-a-day billing job is on."""
    from services.scale.billing import billing_enabled
    if billing_enabled("IN"):
        return
    from services.billing.credit_manager import check_credits, deduct_credits
    db = get_service_client()
    try:
        rows = (db.table("competitor_watchlist").select("user_id")
                .eq("asin", asin).eq("platform", platform.value).execute().data or [])
    except Exception:
        return
    for r in rows:
        try:
            check_credits(r["user_id"], 1)
            deduct_credits(user_id=r["user_id"], cost=1, action="daily_track",
                           description=f"Daily tracking: {asin}")
        except Exception:
            logger.info(f"Skipped daily-track charge user={r['user_id']} asin={asin}")


def _persist_india(asin, platform, product_data):
    if not _write_snapshot(asin, platform, product_data):
        raise RuntimeError(f"snapshot not saved for {asin}")   # counted as failed; retried first next run
    if platform == Platform.AMAZON:
        record_refresh("IN", asin, product_data)
    db = get_service_client()            # fetched AFTER the write, in case the client was reset
    db.table("competitor_watchlist").update({
        "last_known_price": product_data.get("price", 0), "last_known_bsr": product_data.get("bsr"),
        "last_known_rating": product_data.get("rating", 0), "last_known_review_count": product_data.get("review_count", 0),
        "last_known_in_stock": product_data.get("in_stock", True),
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }).eq("asin", asin).eq("platform", platform.value).execute()

    alerts = run_alert_check_for_asin(asin, platform)
    _charge_india_daily(asin, platform)
    return alerts

async def refresh_all_tracked_products(max_per_run: int = 100) -> dict:
    """
    Re-scrapes every DISTINCT ASIN currently on ANY user's watchlist, writes
    one new snapshot per ASIN (not per user — avoids scraping the same
    product twice just because two users both track it), updates
    last_known_* for every watchlist row referencing that ASIN, and runs the
    alert check so price/BSR/stock changes actually generate alerts.

    Called by /internal/refresh-snapshots, which cron-job.org hits once a
    day (same account already pinging /health every 5 minutes).

    Processes oldest-last_updated-first, capped at max_per_run per call, so
    a single run can't time out even if the watchlist grows large — the
    next scheduled run picks up whatever's left.
    """
    db = get_service_client()

    from services.scale.billing import blocked_users
    blocked = blocked_users("IN")

    rows = (
        db.table("competitor_watchlist")
        .select("asin, platform, last_updated, user_id")
        .order("last_updated", desc=False)
        .execute()
    ).data or []

    seen = set()
    targets = []
    for r in rows:
        if r["user_id"] in blocked:
            continue                      # paused: not enough credits today
        key = (r["asin"], r["platform"])
        if key not in seen:
            seen.add(key)
            targets.append(key)
        if len(targets) >= max_per_run:
            break

    refreshed, failed, alerts_created = 0, 0, 0

    for asin, platform_str in targets:
        try:
            platform = Platform(platform_str)
            product_data = await _scrape_product(asin, platform)
            if not product_data:
                failed += 1
                continue

            alerts_created += await asyncio.to_thread(_persist_india, asin, platform, product_data)
            refreshed += 1
        except Exception as e:
            logger.error(f"Bulk refresh failed for {asin}: {e}")
            failed += 1

    logger.info(f"Bulk refresh: {refreshed} refreshed, {failed} failed, {alerts_created} alerts created")

    return {
        "refreshed": refreshed,
        "failed": failed,
        "alerts_created": alerts_created,
        "total_candidates": len(targets),
    }
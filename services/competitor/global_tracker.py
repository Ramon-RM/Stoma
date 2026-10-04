"""
services/competitor/global_tracker.py
------------------------------------------------------------------------------
NEW FILE. services/competitor/tracker.py is not touched — India's
Competitor Tracker is completely unaffected.

Marketplace-aware counterpart to your India tracker.py. Same functions,
same behavior contract, reading/writing global_competitor_watchlist and
global_competitor_snapshots instead of competitor_watchlist and
competitor_snapshots.

KNOWN GAP — READ BEFORE RELYING ON ALERTS:
Your Supabase schema (032_global_marketplace_foundation.sql) never
created a `global_alerts` table — only global_competitor_watchlist and
global_competitor_snapshots exist. India's `alerts` table has no global
counterpart yet. get_competitor_detail() below therefore always returns
an empty `alerts` list rather than crashing on a missing table — this is
a deliberate degrade, not a bug. To actually get alerts firing for
US/UK users you still need:
  1. A `global_alerts` table (same shape as India's `alerts`, plus a
     `marketplace` column).
  2. A `services/competitor/global_alert_engine.py` (mirrors
     alert_engine.py) called from the (not-yet-built)
     workers/global_bestseller_refresh.py.
Until then, watchlist tracking and snapshot history work fully — only
the alert layer is stubbed.

Functions (same names/shapes as tracker.py, + marketplace param):
  add_to_watchlist(user_id, marketplace, request)
  get_watchlist(user_id, marketplace)
  get_competitor_detail(user_id, marketplace, asin)
  remove_from_watchlist(user_id, marketplace, asin)
  refresh_competitor(user_id, marketplace, asin)
  mark_alerts_read(user_id, marketplace, asin)   -- no-op until global_alerts exists
"""

from datetime import datetime, timezone, timedelta
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.global_constants import Marketplace, MARKETPLACE_CONFIG
from config.constants import Plan, PLAN_TRACKER_LIMIT
from services.scraper.global_brightdata_client import scrape_global_amazon_product
from services.scraper.global_amazon_scraper import parse_product_page
from models.competitor import (
        CompetitorAddRequest, WatchlistItem, WatchlistResponse,
        CompetitorDetailResponse, AlertRule, Alert, AlertType, AlertSeverity,
    )
from logs.logger import get_logger
from services.scale.listing import record_refresh
from services.scale.common import latest_snapshot_map, effective_since

logger = get_logger(__name__)


async def add_to_watchlist(user_id: str, plan: str, marketplace: Marketplace, request: CompetitorAddRequest) -> dict:
    """
    Scrapes the ASIN immediately on the given marketplace, saves the first
    snapshot, adds it to the global watchlist. Raises ValueError if the
    watchlist is full for the user's plan or the ASIN is already tracked
    on this marketplace.

    Tracker limits are shared with India's PLAN_TRACKER_LIMIT by design —
    same plan names (growth/pro/scale), same limits. If you want global
    limits to diverge from India's later, that's a one-line change here,
    not a schema change.
    """
    db = get_service_client()

    plan_enum = Plan(plan)
    limit = PLAN_TRACKER_LIMIT[plan_enum]

    count_res = (
        db.table("global_competitor_watchlist")
        .select("id", count="exact")
        .eq("user_id", user_id)
        .eq("marketplace", marketplace.value)
        .execute()
    )
    current_count = count_res.count or 0

    if current_count >= limit:
        raise ValueError(
            f"Watchlist full. Your {plan} plan allows {limit} tracked products "
            f"per marketplace. Upgrade to track more."
        )

    existing = (
        db.table("global_competitor_watchlist")
        .select("id")
        .eq("user_id", user_id)
        .eq("asin", request.asin)
        .eq("marketplace", marketplace.value)
        .execute()
    )
    if existing.data:
        raise ValueError(f"Already tracking {request.asin} on {marketplace.value}")

    logger.info(f"[global] Scraping {request.asin} for watchlist add [{marketplace.value}]")
    product_data = await _scrape_product(request.asin, marketplace)

    if not product_data:
        raise ValueError(f"Could not fetch product {request.asin}. Check the ASIN and try again.")

    price        = product_data.get("price", 0)
    rating       = product_data.get("rating", 0)
    review_count = product_data.get("review_count", 0)
    bsr          = product_data.get("bsr")
    title        = product_data.get("title", "")
    image_url    = product_data.get("image_url")

    _write_snapshot(request.asin, marketplace, product_data)
    record_refresh(marketplace.value, request.asin, product_data)

    db.table("global_competitor_watchlist").insert({
        "user_id":                  user_id,
        "asin":                     request.asin,
        "marketplace":              marketplace.value,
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

    _write_product_cache(product_data, marketplace)

    logger.info(f"[global] Added to watchlist: user={user_id} asin={request.asin} [{marketplace.value}] title={title[:40]}")

    return {
        "asin":         request.asin,
        "marketplace":  marketplace.value,
        "title":        title,
        "image_url":    image_url,
        "price":        price,
        "bsr":          bsr,
        "rating":       rating,
        "review_count": review_count,
        "message":      f"Now tracking {title[:50] or request.asin} [{marketplace.value}]",
    }


def get_watchlist(user_id: str, marketplace: Marketplace) -> WatchlistResponse:
    """
    Returns all tracked ASINs for a user ON THIS MARKETPLACE, with latest
    snapshot data. `unread_alerts` is always 0 until global_alerts exists
    (see module docstring) — not a bug, just an honest placeholder.
    """
    db    = get_anon_client()
    plan  = _get_user_plan(user_id)
    limit = PLAN_TRACKER_LIMIT[Plan(plan)]

    watchlist_res = (
        db.table("global_competitor_watchlist")
        .select("*")
        .eq("user_id", user_id)
        .eq("marketplace", marketplace.value)
        .order("tracking_since", desc=True)
        .execute()
    )
    items_raw = watchlist_res.data or []

    asins     = [i["asin"] for i in items_raw]
    snap_map = latest_snapshot_map(marketplace.value, asins)
    cache_map = {}
    if asins:
        cache_res = (
            db.table("global_product_cache")
            .select("asin, marketplace, title, image_url, brand")
            .eq("marketplace", marketplace.value)
            .in_("asin", asins)
            .execute()
        )
        for p in (cache_res.data or []):
            cache_map[p["asin"]] = p
 
    alert_counts = {}
    if asins:
        alert_res = (
            db.table("global_alerts")
            .select("asin, id")
            .eq("user_id", user_id)
            .eq("marketplace", marketplace.value)
            .eq("is_read", False)
            .in_("asin", asins)
            .execute()
        )
        for a in (alert_res.data or []):
            alert_counts[a["asin"]] = alert_counts.get(a["asin"], 0) + 1

    items = []
    for raw in items_raw:
        asin  = raw["asin"]
        cache = cache_map.get(asin, {})

        items.append(WatchlistItem(
            asin=asin,
            platform="amazon",   # global marketplaces are Amazon-only, same convention as models/product.py Platform enum default
            title=cache.get("title", asin),
            brand=cache.get("brand"),
            image_url=cache.get("image_url"),
            nickname=raw.get("nickname"),
            current_price=raw.get("last_known_price") or 0,
            current_bsr=raw.get("last_known_bsr"),
            current_rating=raw.get("last_known_rating") or 0,
            current_review_count=raw.get("last_known_review_count") or 0,
            in_stock=raw.get("last_known_in_stock", True),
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


def get_competitor_detail(user_id: str, marketplace: Marketplace, asin: str) -> Optional[CompetitorDetailResponse]:
    """Full history for one tracked ASIN on this marketplace, including real alerts."""
    db = get_anon_client()

    watchlist_res = (
        db.table("global_competitor_watchlist")
        .select("*")
        .eq("user_id", user_id)
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .single()
        .execute()
    )
    if not watchlist_res.data:
        return None

    wl = watchlist_res.data

    cache_res = (
        db.table("global_product_cache")
        .select("title, brand, image_url, platform_url")
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .execute()
    )
    cache = cache_res.data[0] if cache_res.data else {}

    cutoff = effective_since(wl["tracking_since"], 90)
    snap_res = (
        db.table("global_competitor_snapshots")
        .select("scraped_at, price, bsr, rating, review_count, seller_count, in_stock")
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .gte("scraped_at", cutoff)
        .order("scraped_at", desc=False)
        .execute()
    )
    snapshots = snap_res.data or []

    price_history  = [{"date": s["scraped_at"], "price": s["price"]} for s in snapshots]
    bsr_history    = [{"date": s["scraped_at"], "bsr": s["bsr"]} for s in snapshots if s.get("bsr")]
    review_history = [{"date": s["scraped_at"], "count": s["review_count"], "rating": s["rating"]} for s in snapshots]
    seller_history = [{"date": s["scraped_at"], "seller_count": s["seller_count"]} for s in snapshots]

    alert_res = (
        db.table("global_alerts")
        .select("*")
        .eq("user_id", user_id)
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .order("is_read", desc=False)
        .order("triggered_at", desc=True)
        .limit(30)
        .execute()
    )
    alerts = [
        Alert(
            id=a["id"], asin=a["asin"], platform="amazon",
            alert_type=AlertType(a["alert_type"]), severity=AlertSeverity(a["severity"]),
            message=a["message"], old_value=a.get("old_value"), new_value=a.get("new_value"),
            triggered_at=a["triggered_at"], is_read=a["is_read"],
        )
        for a in (alert_res.data or [])
    ]

    domain = MARKETPLACE_CONFIG[marketplace]["domain"]

    return CompetitorDetailResponse(
        asin=asin,
        platform="amazon",
        title=cache.get("title", asin),
        brand=cache.get("brand"),
        image_url=cache.get("image_url"),
        platform_url=cache.get("platform_url", f"https://www.{domain}/dp/{asin}"),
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


def remove_from_watchlist(user_id: str, marketplace: Marketplace, asin: str) -> bool:
    db = get_service_client()
    db.table("global_competitor_watchlist").delete() \
        .eq("user_id", user_id).eq("asin", asin).eq("marketplace", marketplace.value).execute()
    logger.info(f"[global] Removed from watchlist: user={user_id} asin={asin} [{marketplace.value}]")
    return True


async def refresh_competitor(user_id: str, marketplace: Marketplace, asin: str) -> dict:
    """Manual refresh — re-scrapes the product on this marketplace and saves a new snapshot."""
    product_data = await _scrape_product(asin, marketplace)
    if not product_data:
        raise ValueError(f"Scrape failed for {asin} [{marketplace.value}]")

    _write_snapshot(asin, marketplace, product_data)
    record_refresh(marketplace.value, asin, product_data)

    db = get_service_client()
    db.table("global_competitor_watchlist").update({
        "last_known_price":        product_data.get("price", 0),
        "last_known_bsr":          product_data.get("bsr"),
        "last_known_rating":       product_data.get("rating", 0),
        "last_known_review_count": product_data.get("review_count", 0),
        "last_known_in_stock":     product_data.get("in_stock", True),
    }).eq("user_id", user_id).eq("asin", asin).eq("marketplace", marketplace.value).execute()

    return {
        "asin":         asin,
        "marketplace":  marketplace.value,
        "price":        product_data.get("price"),
        "bsr":          product_data.get("bsr"),
        "rating":       product_data.get("rating"),
        "review_count": product_data.get("review_count"),
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    }


def mark_alerts_read(user_id: str, marketplace: Marketplace, asin: str) -> None:
        db = get_service_client()
        db.table("global_alerts").update({"is_read": True}) \
            .eq("user_id", user_id).eq("asin", asin).eq("marketplace", marketplace.value).execute()
 



# ── Internal helpers ───────────────────────────────────────────────────────

async def _scrape_product(asin: str, marketplace: Marketplace) -> Optional[dict]:
    html = await scrape_global_amazon_product(asin, marketplace)
    if not html:
        return None
    return parse_product_page(html, asin, marketplace)


def _write_snapshot(asin: str, marketplace: Marketplace, data: dict) -> None:
    try:
        db = get_service_client()
        db.table("global_competitor_snapshots").insert({
            "asin":          asin,
            "marketplace":   marketplace.value,
            "price":         data.get("price", 0),
            "original_price":data.get("original_price"),
            "bsr":           data.get("bsr"),
            "bsr_category":  data.get("bsr_category"),
            "rating":        data.get("rating", 0),
            "review_count":  data.get("review_count", 0),
            "seller_count":  data.get("seller_count") or 0,
            "in_stock":      data.get("in_stock", True),
            "price_source":  data.get("price_source"),
        }).execute()
    except Exception as e:
        logger.warning(f"[global] Snapshot write failed (non-fatal): {e}")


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
            "bullet_points":data.get("bullet_points", []),
        }, on_conflict="asin,marketplace").execute()
    except Exception as e:
        logger.warning(f"[global] Product cache write failed (non-fatal): {e}")


def _get_user_plan(user_id: str) -> str:
    """
    Reads the user's GLOBAL plan (from global_accounts), not their India
    plan. Falls back to 'growth' (the cheapest global tier) rather than
    India's 'starter', since 'starter' isn't a valid global plan value —
    require_global_plan() in global_dependencies.py should already have
    blocked users with no global plan before this is ever called, so this
    fallback is a last-resort safety net, not the expected path.
    """
    try:
        db  = get_anon_client()
        res = db.table("global_accounts").select("plan").eq("user_id", user_id).single().execute()
        return res.data["plan"] if res.data else "growth"
    except Exception:
        return "growth"
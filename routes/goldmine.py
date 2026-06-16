"""
routes/goldmine.py
------------------
Goldmine — product discovery with plan-based quota system.

Plan limits (searches per month / products per search):
  Starter: 1 search / 1 product
  Growth:  10 searches / 10 products
  Pro:     30 searches / 40 products
  Scale:   unlimited / 48 products

No credits charged — quota tracked in goldmine_usage table.
Results are shuffled every search so users see different products each time.
"""

from fastapi import APIRouter, Depends, HTTPException
from services.auth.dependencies import get_current_user
from config.database import get_anon_client, get_service_client
from config.constants import Plan
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone, timedelta
import random
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/goldmine", tags=["goldmine"])


# ── Plan limits ────────────────────────────────────────────────────────────

PLAN_SEARCH_LIMIT = {
    "starter": 1,
    "growth":  10,
    "pro":     30,
    "scale":   -1,   # -1 = unlimited
}

PLAN_PRODUCT_LIMIT = {
    "starter": 1,
    "growth":  10,
    "pro":     40,
    "scale":   48,
}


class GoldmineRequest(BaseModel):
    category:        Optional[str]   = None
    min_price:       Optional[float] = None
    max_price:       Optional[float] = None
    max_reviews:     Optional[int]   = None
    min_rating:      Optional[float] = None
    competition:     Optional[str]   = None
    min_opportunity: Optional[float] = None
    max_bsr:         Optional[int]   = None


def _estimate_search_volume(review_count: int, bsr: Optional[int], price: float) -> int:
    """Proxy India monthly search volume from review velocity + BSR."""
    if review_count >= 10000: base = 80000
    elif review_count >= 5000: base = 50000
    elif review_count >= 2000: base = 25000
    elif review_count >= 1000: base = 12000
    elif review_count >= 500:  base = 6000
    elif review_count >= 200:  base = 3000
    elif review_count >= 100:  base = 1500
    elif review_count >= 50:   base = 700
    else: base = 200

    bsr_mult = 1.0
    if bsr:
        if bsr <= 500:    bsr_mult = 2.5
        elif bsr <= 2000:  bsr_mult = 1.8
        elif bsr <= 5000:  bsr_mult = 1.4
        elif bsr <= 20000: bsr_mult = 1.1
        elif bsr <= 50000: bsr_mult = 0.9
        else:              bsr_mult = 0.6

    price_mult = 1.3 if price <= 100 else 1.1 if price <= 500 else 1.0 if price <= 2000 else 0.8 if price <= 5000 else 0.5

    return int(base * bsr_mult * price_mult)


def _get_usage(user_id: str) -> dict:
    """Get current month goldmine usage for user."""
    try:
        db = get_service_client()
        month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        res = (
            db.table("goldmine_usage")
            .select("searches_used, last_reset")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        if not res.data:
            return {"searches_used": 0}
        data = res.data
        # Reset if new month
        last_reset = data.get("last_reset", "")
        if last_reset < month_start:
            db.table("goldmine_usage").update({
                "searches_used": 0,
                "last_reset": month_start,
            }).eq("user_id", user_id).execute()
            return {"searches_used": 0}
        return {"searches_used": data.get("searches_used", 0)}
    except Exception:
        return {"searches_used": 0}


def _increment_usage(user_id: str) -> None:
    """Increment goldmine search count for user this month."""
    try:
        db = get_service_client()
        month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        # Upsert row
        existing = db.table("goldmine_usage").select("searches_used").eq("user_id", user_id).execute()
        if existing.data:
            current = existing.data[0].get("searches_used", 0)
            db.table("goldmine_usage").update({
                "searches_used": current + 1,
                "last_reset": month_start,
            }).eq("user_id", user_id).execute()
        else:
            db.table("goldmine_usage").insert({
                "user_id": user_id,
                "searches_used": 1,
                "last_reset": month_start,
            }).execute()
    except Exception as e:
        logger.warning(f"Failed to increment goldmine usage: {e}")


@router.get("/status")
def goldmine_status(current_user: dict = Depends(get_current_user)):
    """Returns current plan limits and searches used this month."""
    plan = current_user.get("plan", "starter")
    usage = _get_usage(current_user["id"])
    search_limit = PLAN_SEARCH_LIMIT.get(plan, 1)
    product_limit = PLAN_PRODUCT_LIMIT.get(plan, 1)
    searches_used = usage["searches_used"]

    if search_limit == -1:
        searches_remaining = -1
        limit_reached = False
    else:
        searches_remaining = max(0, search_limit - searches_used)
        limit_reached = searches_used >= search_limit

    return {
        "plan":               plan,
        "search_limit":       search_limit,
        "product_limit":      product_limit,
        "searches_used":      searches_used,
        "searches_remaining": searches_remaining,
        "limit_reached":      limit_reached,
    }


@router.post("/search")
async def goldmine_search(
    body: GoldmineRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Goldmine product discovery — quota-based, no credits charged.
    Shuffles results so users see different products every search.
    Diverse results: pulls top products across different BSR categories.
    """
    user_id = current_user["id"]
    plan    = current_user.get("plan", "starter")

    search_limit  = PLAN_SEARCH_LIMIT.get(plan, 1)
    product_limit = PLAN_PRODUCT_LIMIT.get(plan, 1)

    # Check quota
    usage = _get_usage(user_id)
    searches_used = usage["searches_used"]

    if search_limit != -1 and searches_used >= search_limit:
        raise HTTPException(
            status_code=403,
            detail={
                "error":       "goldmine_limit_reached",
                "message":     f"You've used all {search_limit} Goldmine searches for this month.",
                "plan":        plan,
                "searches_used":   searches_used,
                "search_limit":    search_limit,
            }
        )

    try:
        db = get_anon_client()

        # Fetch a large pool to shuffle from (4x the limit for diversity)
        pool_size = max(product_limit * 4, 80)

        query = (
            db.table("product_cache")
            .select(
                "asin, platform, title, brand, image_url, price, "
                "bsr, bsr_category, rating, review_count, "
                "opportunity_score, competition_level, in_stock, platform_url, "
                "seller_count, fulfilled_by_platform"
            )
            .eq("platform", "amazon")
            .eq("in_stock", True)
            #.not_.is_("opportunity_score", "null")
            #.not_.is_("bsr", "null")
        )

        if body.min_price is not None:    query = query.gte("price", body.min_price)
        if body.max_price is not None:    query = query.lte("price", body.max_price)
        if body.max_reviews is not None:  query = query.lte("review_count", body.max_reviews)
        if body.min_rating is not None:   query = query.gte("rating", body.min_rating)
        if body.competition is not None:  query = query.eq("competition_level", body.competition)
        if body.min_opportunity is not None: query = query.gte("opportunity_score", body.min_opportunity)
        if body.max_bsr is not None:      query = query.lte("bsr", body.max_bsr)
        if body.category is not None:     query = query.eq("bsr_category", body.category)

        res = query.order("opportunity_score", desc=True).limit(pool_size).execute()
        pool = res.data or []

        if not pool:
            return {
                "products":           [],
                "total":              0,
                "searches_used":      searches_used,
                "searches_remaining": max(0, search_limit - searches_used) if search_limit != -1 else -1,
                "search_limit":       search_limit,
                "message":            "No products found with these filters. Try relaxing them.",
            }

        # ── Diversity shuffle ──────────────────────────────────────────────
        # Group by bsr_category, pick top from each category to ensure variety
        # This means first result could be a toy, next a sunscreen, next kitchenware etc.
        category_buckets: dict[str, list] = {}
        uncategorised = []
        for p in pool:
            cat = p.get("bsr_category") or "other"
            category_buckets.setdefault(cat, []).append(p)
            if cat == "other":
                uncategorised.append(p)

        # Round-robin across categories for maximum diversity
        diverse_pool = []
        buckets = list(category_buckets.values())
        random.shuffle(buckets)   # Shuffle order of categories each time
        for bucket in buckets:
            random.shuffle(bucket)   # Shuffle within each category too

        # Interleave: one from each bucket until we have enough
        max_rounds = pool_size
        for i in range(max_rounds):
            for bucket in buckets:
                if i < len(bucket):
                    diverse_pool.append(bucket[i])
            if len(diverse_pool) >= pool_size:
                break

        # Remove duplicates (preserve order)
        seen_asins = set()
        deduped = []
        for p in diverse_pool:
            if p["asin"] not in seen_asins:
                seen_asins.add(p["asin"])
                deduped.append(p)

        # Final random cut to product_limit
        random.shuffle(deduped)
        selected = deduped[:product_limit]

        # Enrich with search volume
        enriched = []
        for p in selected:
            vol = _estimate_search_volume(
                p.get("review_count", 0),
                p.get("bsr"),
                p.get("price", 0),
            )
            enriched.append({**p, "est_search_volume": vol})

        # Sort by opportunity score after shuffle (best products rise but variety preserved)
        enriched.sort(key=lambda x: x.get("opportunity_score", 0), reverse=True)

        # Increment usage
        _increment_usage(user_id)
        new_searches_used = searches_used + 1
        searches_remaining = max(0, search_limit - new_searches_used) if search_limit != -1 else -1

        logger.info(f"Goldmine: user={user_id} plan={plan} used={new_searches_used}/{search_limit} results={len(enriched)}")

        return {
            "products":           enriched,
            "total":              len(enriched),
            "searches_used":      new_searches_used,
            "searches_remaining": searches_remaining,
            "search_limit":       search_limit,
            "product_limit":      product_limit,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Goldmine search failed: {e}")
        raise HTTPException(status_code=500, detail="Goldmine search failed. Try again.")
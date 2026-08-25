"""
routes/competitor.py
---------------------
Competitor Tracker HTTP endpoints.

Endpoints:
  POST   /competitor/track              → add ASIN to watchlist
  GET    /competitor/watchlist          → list all tracked ASINs
  GET    /competitor/{asin}             → full detail + history + alerts
  DELETE /competitor/{asin}             → stop tracking
  POST   /competitor/{asin}/refresh     → manual refresh (costs credits)
  PATCH  /competitor/{asin}/alerts/read → mark all alerts as read
"""

from fastapi import APIRouter, Depends, HTTPException, status, Query
from services.auth.dependencies import get_current_user
from services.billing.credit_manager import check_credits, deduct_credits
from services.competitor.tracker import (
    add_to_watchlist, get_watchlist, get_competitor_detail,
    remove_from_watchlist, refresh_competitor, mark_alerts_read
)
from config.constants import CreditCost, Platform
from models.competitor import CompetitorAddRequest, WatchlistResponse, CompetitorDetailResponse
from logs.logger import get_logger

from services.competitor.intelligence import compute_quick_stats, generate_attack_briefing
from config.constants import COMPETITOR_INTEL_ALLOWED_PLANS
from models.competitor import CompetitorQuickStats, CompetitorBriefingResponse

logger = get_logger(__name__)
router = APIRouter(prefix="/competitor", tags=["competitor-tracker"])


@router.post("/track", status_code=status.HTTP_201_CREATED)
async def track_competitor(
    body: CompetitorAddRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Adds an ASIN to the user's watchlist.
    Scrapes the product immediately to get baseline data.
    Costs 8 credits (first scrape).
    """
    user_id = current_user["id"]
    plan    = current_user["plan"]

    check_credits(user_id, CreditCost.COMPETITOR_ADD)

    try:
        result = await add_to_watchlist(user_id, plan, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Add to watchlist failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to track competitor. Please try again.")

    deduct_credits(
        user_id=user_id,
        cost=CreditCost.COMPETITOR_ADD,
        action="competitor_add",
        description=f"Started tracking {body.asin} on {body.platform}",
    )

    return result


@router.get("/watchlist", response_model=WatchlistResponse)
def watchlist(current_user: dict = Depends(get_current_user)):
    """
    Returns all tracked ASINs with latest price, BSR, rating, unread alerts.
    No credit cost — pure DB read.
    """
    try:
        return get_watchlist(current_user["id"])
    except Exception as e:
        logger.error(f"Watchlist fetch failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to load watchlist.")


@router.get("/{asin}", response_model=CompetitorDetailResponse)
def competitor_detail(
    asin:     str,
    platform: Platform = Query(default=Platform.AMAZON),
    current_user: dict = Depends(get_current_user),
):
    """
    Returns full detail for one tracked ASIN:
    price history, BSR history, review history, all alerts.
    No credit cost — data already collected.
    """
    asin = asin.upper().strip()
    detail = get_competitor_detail(current_user["id"], asin, platform)
    if not detail:
        raise HTTPException(
            status_code=404,
            detail=f"Not tracking {asin}. Add it to your watchlist first."
        )
    return detail


@router.delete("/{asin}", status_code=status.HTTP_204_NO_CONTENT)
def untrack_competitor(
    asin:     str,
    platform: Platform = Query(default=Platform.AMAZON),
    current_user: dict = Depends(get_current_user),
):
    """Stops tracking an ASIN. Removes from watchlist. History is kept."""
    remove_from_watchlist(current_user["id"], asin.upper(), platform)


@router.post("/{asin}/refresh")
async def refresh(
    asin:     str,
    platform: Platform = Query(default=Platform.AMAZON),
    current_user: dict = Depends(get_current_user),
):
    """
    Manually re-scrapes a tracked ASIN right now.
    Useful when user wants fresh data outside the 6-hour refresh cycle.
    Costs 3 credits.
    """
    user_id = current_user["id"]
    asin    = asin.upper().strip()

    check_credits(user_id, CreditCost.COMPETITOR_REFRESH)

    try:
        result = await refresh_competitor(user_id, asin, platform)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Manual refresh failed for {asin}: {e}")
        raise HTTPException(status_code=500, detail="Refresh failed. Please try again.")

    deduct_credits(
        user_id=user_id,
        cost=CreditCost.COMPETITOR_REFRESH,
        action="competitor_refresh",
        description=f"Manual refresh: {asin}",
    )

    return result


@router.patch("/{asin}/alerts/read", status_code=status.HTTP_204_NO_CONTENT)
def read_alerts(
    asin:     str,
    current_user: dict = Depends(get_current_user),
):
    """Marks all unread alerts for this ASIN as read."""
    mark_alerts_read(current_user["id"], asin.upper())

    
_INTEL_ALLOWED_PLAN_VALUES = [p.value for p in COMPETITOR_INTEL_ALLOWED_PLANS]
 
 
def _require_pro_or_scale(current_user: dict) -> None:
    """Hard server-side gate — the frontend lock is UX only, this is the real check."""
    if current_user.get("plan") not in _INTEL_ALLOWED_PLAN_VALUES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "plan_upgrade_required",
                "message": "Competitor Intelligence is available on the Pro and Scale plans only.",
                "current_plan": current_user.get("plan", "starter"),
                "required_plan": "pro",
            },
        )
 
 
@router.get("/{asin}/intelligence-preview", response_model=CompetitorQuickStats)
def intelligence_preview(
    asin: str,
    platform: Platform = Query(default=Platform.AMAZON),
    current_user: dict = Depends(get_current_user),
):
    """
    Free, instant stats computed from snapshot history already on file —
    no scrape, no AI call, no credit cost. Pro + Scale only.
    """
    _require_pro_or_scale(current_user)
    stats = compute_quick_stats(asin.upper().strip(), platform)
    if not stats:
        raise HTTPException(
            status_code=404,
            detail="Not enough snapshot history yet — check back after the next daily refresh.",
        )
    return stats
 
 
@router.post("/{asin}/intelligence-briefing", response_model=CompetitorBriefingResponse)
async def intelligence_briefing(
    asin: str,
    platform: Platform = Query(default=Platform.AMAZON),
    current_user: dict = Depends(get_current_user),
):
    """
    Full AI attack briefing for one tracked competitor: strategic verdict,
    a specific pricing move, and 3 concrete actions. Costs 15 credits.
    Pro + Scale only.
    """
    _require_pro_or_scale(current_user)
    user_id = current_user["id"]
    asin = asin.upper().strip()
 
    check_credits(user_id, CreditCost.COMPETITOR_INTEL_BRIEFING)
 
    try:
        result = await generate_attack_briefing(user_id, asin, platform)
    except Exception as e:
        logger.error(f"Competitor briefing failed for {asin}: {e}")
        raise HTTPException(status_code=500, detail="Briefing generation failed. Please try again.")
 
    if not result:
        raise HTTPException(status_code=404, detail=f"Not enough data on {asin} yet to generate a briefing.")
 
    deduct_credits(
        user_id=user_id,
        cost=CreditCost.COMPETITOR_INTEL_BRIEFING,
        action="competitor_intel_briefing",
        description=f"Attack briefing: {asin}",
    )
    return result
 
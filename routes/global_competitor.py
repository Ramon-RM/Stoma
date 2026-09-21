"""
routes/global_competitor.py
------------------------------------------------------------------------------
NEW FILE. routes/competitor.py is not touched — India's Competitor Tracker
is completely unaffected.

  POST   /global/competitor/track                 → add ASIN to watchlist
  GET    /global/competitor/watchlist              → list tracked ASINs
  GET    /global/competitor/{asin}                 → full detail + history
  DELETE /global/competitor/{asin}                 → stop tracking
  POST   /global/competitor/{asin}/refresh         → manual refresh (credits)
  PATCH  /global/competitor/{asin}/alerts/read     → no-op — see global_tracker.py docstring
  POST   /global/competitor/{asin}/intelligence    → generate AI briefing (credits)
  GET    /global/competitor/{asin}/intelligence    → briefing history (no cost)

`marketplace` is a required query param on every route — same convention as
routes/global_product_finder.py. Requires an active global plan
(require_global_plan), checked before any credit or scrape work.
"""

from fastapi import APIRouter, Depends, HTTPException, status, Query
from services.auth.global_dependencies import get_current_global_user, require_global_plan
from services.billing.global_credit_manager import check_global_credits, deduct_global_credits
from services.competitor.global_tracker import (
    add_to_watchlist, get_watchlist, get_competitor_detail,
    remove_from_watchlist, refresh_competitor, mark_alerts_read,
)
from services.competitor.global_intelligence import (
    generate_intelligence_briefing, get_briefing_history, get_intelligence_preview, INTEL_BRIEFING_COST,
)
from config.global_constants import Marketplace
from config.constants import CreditCost
from models.competitor import CompetitorAddRequest, WatchlistResponse, CompetitorDetailResponse
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/global/competitor", tags=["global-competitor-tracker"])


@router.post("/track", status_code=status.HTTP_201_CREATED)
async def track_competitor(
    body: CompetitorAddRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Adds an ASIN to the user's global watchlist. Costs 8 credits — same per-action cost as India."""
    require_global_plan(current_user)
    user_id = current_user["id"]
    plan    = current_user["plan"]

    check_global_credits(user_id, CreditCost.COMPETITOR_ADD)

    try:
        result = await add_to_watchlist(user_id, plan, marketplace, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[global] Add to watchlist failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to track competitor. Please try again.")

    deduct_global_credits(
        user_id=user_id,
        cost=CreditCost.COMPETITOR_ADD,
        action="global_competitor_add",
        description=f"Started tracking {body.asin} [{marketplace.value}]",
    )

    return result


@router.get("/watchlist", response_model=WatchlistResponse)
def watchlist(
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """All tracked ASINs on this marketplace. No credit cost — pure DB read."""
    require_global_plan(current_user)
    try:
        return get_watchlist(current_user["id"], marketplace)
    except Exception as e:
        logger.error(f"[global] Watchlist fetch failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to load watchlist.")


@router.get("/{asin}", response_model=CompetitorDetailResponse)
def competitor_detail(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Full detail for one tracked ASIN: price/BSR/review history. No credit cost."""
    require_global_plan(current_user)
    asin = asin.upper().strip()
    detail = get_competitor_detail(current_user["id"], marketplace, asin)
    if not detail:
        raise HTTPException(
            status_code=404,
            detail=f"Not tracking {asin} on {marketplace.value}. Add it to your watchlist first.",
        )
    return detail


@router.delete("/{asin}", status_code=status.HTTP_204_NO_CONTENT)
def untrack_competitor(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Stops tracking an ASIN on this marketplace. History is kept."""
    require_global_plan(current_user)
    remove_from_watchlist(current_user["id"], marketplace, asin.upper())


@router.post("/{asin}/refresh")
async def refresh(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Manually re-scrapes a tracked ASIN. Costs 3 credits — same as India."""
    require_global_plan(current_user)
    user_id = current_user["id"]
    asin    = asin.upper().strip()

    check_global_credits(user_id, CreditCost.COMPETITOR_REFRESH)

    try:
        result = await refresh_competitor(user_id, marketplace, asin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[global] Manual refresh failed for {asin}: {e}")
        raise HTTPException(status_code=500, detail="Refresh failed. Please try again.")

    deduct_global_credits(
        user_id=user_id,
        cost=CreditCost.COMPETITOR_REFRESH,
        action="global_competitor_refresh",
        description=f"Manual refresh: {asin} [{marketplace.value}]",
    )

    return result


@router.patch("/{asin}/alerts/read", status_code=status.HTTP_204_NO_CONTENT)
def read_alerts(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """
    No-op today — kept so the frontend can wire this identically to India's
    competitor page. global_alerts doesn't exist yet (see global_tracker.py's
    module docstring); once it does, only mark_alerts_read()'s body changes.
    """
    require_global_plan(current_user)
    mark_alerts_read(current_user["id"], marketplace, asin.upper())


@router.post("/{asin}/intelligence")
async def create_intelligence_briefing(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """
    Generates a fresh AI-assisted intelligence briefing: price/BSR/review
    trend summary + a short plain-English read. Costs 15 credits
    (INTEL_BRIEFING_COST — see global_intelligence.py for why it isn't in
    the shared CreditCost enum yet).

    Needs at least 2 snapshots of history — a brand-new ASIN won't qualify
    yet, and the error message says so rather than returning something
    misleadingly empty.
    """
    require_global_plan(current_user)
    user_id = current_user["id"]
    asin    = asin.upper().strip()

    check_global_credits(user_id, INTEL_BRIEFING_COST)

    try:
        result = await generate_intelligence_briefing(user_id, marketplace, asin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[global] Intelligence briefing failed for {asin}: {e}")
        raise HTTPException(status_code=500, detail="Briefing generation failed. Please try again.")

    deduct_global_credits(
        user_id=user_id,
        cost=INTEL_BRIEFING_COST,
        action="global_competitor_intelligence",
        description=f"Intelligence briefing: {asin} [{marketplace.value}]",
    )

    return result


@router.get("/{asin}/intelligence")
def intelligence_history(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Past briefings for this ASIN. No credit cost — pure DB read."""
    require_global_plan(current_user)
    asin = asin.upper().strip()
    return {"briefings": get_briefing_history(current_user["id"], marketplace, asin)}

@router.get("/{asin}/intelligence-preview")
async def intelligence_preview(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Free quick stats shown inline on watchlist expand — no credit cost, same role as India's version."""
    require_global_plan(current_user)
    asin = asin.upper().strip()
    result = await get_intelligence_preview(current_user["id"], marketplace, asin)
    if not result:
        raise HTTPException(status_code=404, detail="Not enough tracked history yet.")
    return result
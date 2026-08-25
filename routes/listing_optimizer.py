"""
routes/listing_optimizer.py
------------------------------
AI Listing Optimizer endpoints — Pro + Scale plans only.

Endpoints:
  POST /listing-optimizer/optimize   → full AI-rewritten listing for one ASIN
  GET  /listing-optimizer/history    → user's last 20 optimizations
"""

from fastapi import APIRouter, Depends, HTTPException, status
from services.auth.dependencies import get_current_user
from services.billing.credit_manager import check_credits, deduct_credits
from services.listing.optimizer import optimize_listing, get_optimization_history
from config.constants import CreditCost, LISTING_OPTIMIZER_ALLOWED_PLANS
from models.listing import ListingOptimizeRequest, ListingOptimizeResponse
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/listing-optimizer", tags=["listing-optimizer"])

_ALLOWED_PLAN_VALUES = [p.value for p in LISTING_OPTIMIZER_ALLOWED_PLANS]


def _require_pro_or_scale(current_user: dict) -> None:
    """Hard server-side gate — the frontend blur/lock is UX only, this is the real check."""
    if current_user.get("plan") not in _ALLOWED_PLAN_VALUES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "plan_upgrade_required",
                "message": "Listing Optimizer is available on the Pro and Scale plans only.",
                "current_plan": current_user.get("plan", "starter"),
                "required_plan": "pro",
            },
        )


@router.post("/optimize", response_model=ListingOptimizeResponse)
async def optimize(
    body: ListingOptimizeRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Rewrites a listing's title, bullets, brand story, and FAQs using AI,
    grounded in the real scraped/cached listing content. Costs 50 credits.
    Pro + Scale plans only.
    """
    _require_pro_or_scale(current_user)

    user_id = current_user["id"]
    asin = body.asin.strip()

    if len(asin) < 5:
        raise HTTPException(status_code=400, detail="Invalid ASIN format.")

    # Check before doing any scrape/AI work — don't waste it if the user is broke
    check_credits(user_id, CreditCost.AI_LISTING_OPTIMIZE)

    try:
        result = await optimize_listing(user_id, asin, body.platform)
    except Exception as e:
        logger.error(f"Listing optimizer failed for {asin}: {e}")
        raise HTTPException(status_code=500, detail="Listing optimization failed. Please try again.")

    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Could not fetch or analyze {asin}. Check the ASIN and try again.",
        )

    # Only deduct once we actually have a usable result
    deduct_credits(
        user_id=user_id,
        cost=CreditCost.AI_LISTING_OPTIMIZE,
        action="listing_optimize",
        description=f"Listing optimization: {asin} on {body.platform}",
    )

    return result


@router.get("/history")
async def history(current_user: dict = Depends(get_current_user)):
    """User's last 20 listing optimizations. No credit cost."""
    _require_pro_or_scale(current_user)
    return {"history": get_optimization_history(current_user["id"])}
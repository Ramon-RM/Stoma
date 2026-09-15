"""
routes/global_keywords.py
------------------------------------------------------------------------------
NEW FILE. routes/keywords.py is not touched — India's Keyword Research and
Keyword Expand are completely unaffected.

  POST /global/keywords/research   → seed/ASIN -> ~15-20 keywords (4 credits)
  POST /global/keywords/expand     → seed/ASIN -> up to 100 keywords (40 credits, Pro+Scale only)
  GET  /global/keywords/history    → last 20 searches on this marketplace (no cost)

`marketplace` is a required query param on every route — same convention
as routes/global_product_finder.py and routes/global_competitor.py.
require_global_plan() gates all three before any credit check.

/expand is additionally gated to Pro/Scale — enforced here server-side
rather than trusted to the frontend, same reasoning as every other
plan-gated route in this codebase.

Reuses models/keyword.py's KeywordSearchRequest/Response unchanged —
KeywordSearchRequest.platform still defaults to Platform.AMAZON but is
simply ignored here; marketplace comes from the query param instead.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from services.auth.global_dependencies import get_current_global_user, require_global_plan
from services.billing.global_credit_manager import check_global_credits, deduct_global_credits
from services.keyword.global_research import research_global_keywords, get_global_search_history
from services.keyword.global_expand import research_global_keywords_expanded, KEYWORD_EXPAND_COST
from config.global_constants import Marketplace
from config.constants import CreditCost
from models.keyword import KeywordSearchRequest, KeywordSearchResponse
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/global/keywords", tags=["global-keyword-research"])

_EXPAND_ELIGIBLE_PLANS = {"pro", "scale"}


@router.post("/research", response_model=KeywordSearchResponse)
async def research(
    body: KeywordSearchRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Seed keyword or ASIN -> related terms with estimated volume + competition. Costs 4 credits — same as India."""
    require_global_plan(current_user)
    user_id = current_user["id"]
    check_global_credits(user_id, CreditCost.KEYWORD_SUGGEST)

    try:
        result = await research_global_keywords(body.seed_keyword, marketplace, user_id)
    except Exception as e:
        logger.error(f"[global] Keyword research failed for '{body.seed_keyword}' [{marketplace.value}]: {e}")
        raise HTTPException(status_code=500, detail="Keyword research failed. Please try again.")

    if not result.keywords:
        logger.info(f"[global] No keyword suggestions for '{body.seed_keyword}' [{marketplace.value}] — not deducting credits")
        return result

    deduct_global_credits(
        user_id=user_id,
        cost=CreditCost.KEYWORD_SUGGEST,
        action="global_keyword_research",
        description=f"Keyword research: '{body.seed_keyword}' [{marketplace.value}]",
    )

    return result


@router.post("/expand", response_model=KeywordSearchResponse)
async def expand(
    body: KeywordSearchRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """
    Seed keyword or ASIN -> up to 100 keywords via second-hop autosuggest
    widening (seed mode) or 2/3/4-word n-grams (ASIN mode). Costs 40
    credits. Pro/Scale plans only.
    """
    require_global_plan(current_user)
    plan = current_user.get("plan")
    if plan not in _EXPAND_ELIGIBLE_PLANS:
        raise HTTPException(
            status_code=402,
            detail={
                "error": "plan_upgrade_required",
                "message": "Keyword Expand is available on Pro and Scale plans.",
                "current_plan": plan,
            },
        )

    user_id = current_user["id"]
    check_global_credits(user_id, KEYWORD_EXPAND_COST)

    try:
        result = await research_global_keywords_expanded(body.seed_keyword, marketplace, user_id)
    except Exception as e:
        logger.error(f"[global] Keyword expand failed for '{body.seed_keyword}' [{marketplace.value}]: {e}")
        raise HTTPException(status_code=500, detail="Keyword expand failed. Please try again.")

    if not result.keywords:
        logger.info(f"[global] No expanded keywords for '{body.seed_keyword}' [{marketplace.value}] — not deducting credits")
        return result

    deduct_global_credits(
        user_id=user_id,
        cost=KEYWORD_EXPAND_COST,
        action="global_keyword_expand",
        description=f"Keyword expand: '{body.seed_keyword}' [{marketplace.value}]",
    )

    return result


@router.get("/history")
async def history(
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """User's last 20 keyword searches on this marketplace (research + expand share one table). No credit cost."""
    require_global_plan(current_user)
    return {"history": get_global_search_history(current_user["id"], marketplace)}
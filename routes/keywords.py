"""
routes/keywords.py
-------------------
Keyword Research endpoints — Phase 2.

Endpoints:
  POST /keywords/research   → seed keyword -> related keywords + volume/competition
  GET  /keywords/history    → user's last 20 keyword searches
"""

from fastapi import APIRouter, Depends, HTTPException
from services.auth.dependencies import get_current_user
from services.billing.credit_manager import check_credits, deduct_credits
from services.keyword.research import research_keywords, get_search_history
from config.constants import CreditCost
from models.keyword import KeywordSearchRequest, KeywordSearchResponse
from logs.logger import get_logger
from services.keyword.research import research_keywords_expanded
from config.constants import KEYWORD_EXPAND_ALLOWED_PLANS

logger = get_logger(__name__)
router = APIRouter(prefix="/keywords", tags=["keyword-research"])


@router.post("/research", response_model=KeywordSearchResponse)
async def research(
    body: KeywordSearchRequest,
    current_user: dict = Depends(get_current_user),
):
    """Seed keyword -> related terms with estimated volume + competition. Costs 4 credits."""
    user_id = current_user["id"]
    check_credits(user_id, CreditCost.KEYWORD_SUGGEST)

    try:
        result = await research_keywords(body.seed_keyword, body.platform, user_id)
    except Exception as e:
        logger.error(f"Keyword research failed for '{body.seed_keyword}': {e}")
        raise HTTPException(status_code=500, detail="Keyword research failed. Please try again.")

    if not result.keywords:
        logger.info(f"No keyword suggestions for '{body.seed_keyword}' — not deducting credits")
        return result

    deduct_credits(
        user_id=user_id,
        cost=CreditCost.KEYWORD_SUGGEST,
        action="keyword_research",
        description=f"Keyword research: '{body.seed_keyword}'",
    )

    return result


@router.get("/history")
async def history(current_user: dict = Depends(get_current_user)):
    """User's last 20 keyword searches. No credit cost."""
    return {"history": get_search_history(current_user["id"])}


_KEYWORD_EXPAND_ALLOWED_PLAN_VALUES = [p.value for p in KEYWORD_EXPAND_ALLOWED_PLANS]
 
 
def _require_pro_or_scale_for_expand(current_user: dict) -> None:
    """Hard server-side gate — the frontend lock is UX only, this is the real check."""
    if current_user.get("plan") not in _KEYWORD_EXPAND_ALLOWED_PLAN_VALUES:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "plan_upgrade_required",
                "message": "Get More Keywords is available on the Pro and Scale plans only.",
                "current_plan": current_user.get("plan", "starter"),
                "required_plan": "pro",
            },
        )
 
 
@router.post("/expand", response_model=KeywordSearchResponse)
async def research_expand(
    body: KeywordSearchRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Same seed keyword or ASIN as /keywords/research, but returns up to 100
    keywords instead of ~15-20. Costs 40 credits. Pro + Scale only.
    """
    _require_pro_or_scale_for_expand(current_user)
    user_id = current_user["id"]
 
    check_credits(user_id, CreditCost.KEYWORD_EXPAND)
 
    try:
        result = await research_keywords_expanded(body.seed_keyword, body.platform, user_id)
    except Exception as e:
        logger.error(f"Keyword expand failed for '{body.seed_keyword}': {e}")
        raise HTTPException(status_code=500, detail="Keyword expansion failed. Please try again.")
 
    if not result.keywords:
        logger.info(f"No expanded keywords for '{body.seed_keyword}' — not deducting credits")
        return result
 
    deduct_credits(
        user_id=user_id,
        cost=CreditCost.KEYWORD_EXPAND,
        action="keyword_expand",
        description=f"Expanded keyword research: '{body.seed_keyword}'",
    )
 
    return result
 
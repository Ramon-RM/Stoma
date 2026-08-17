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
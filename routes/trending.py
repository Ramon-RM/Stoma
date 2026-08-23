"""
routes/trending.py
---------------------
Trending Intelligence — Scale plan ONLY.

Endpoints:
  POST /trending/ask     → ask a natural-language trend question, get 5 real products
  GET  /trending/history  → user's last 20 questions asked
"""

from fastapi import APIRouter, Depends, HTTPException, status
from services.auth.dependencies import get_current_user
from services.billing.credit_manager import check_credits, deduct_credits
from services.trending.intelligence import answer_trending_query
from config.constants import CreditCost, TRENDING_INTEL_MIN_PLAN
from config.database import get_anon_client
from models.trending import TrendingQueryRequest, TrendingQueryResponse
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/trending", tags=["trending-intelligence"])


def _require_scale_plan(current_user: dict) -> None:
    """Hard server-side gate — frontend lock is UX only, this is the real check."""
    if current_user.get("plan") != TRENDING_INTEL_MIN_PLAN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "plan_upgrade_required",
                "message": "Trending Intelligence is available on the Scale plan only.",
                "current_plan": current_user.get("plan", "starter"),
                "required_plan": "scale",
            },
        )


@router.post("/ask", response_model=TrendingQueryResponse)
async def ask_trending(
    body: TrendingQueryRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Ask the AI a trend question — e.g. "which category is going to be big for Diwali"
    or "which colour of yoga mats is trending now". Returns 5 real products backed
    by actual bestseller_snapshots data, never AI-invented ones.
    Costs 15 credits. Scale plan only.
    """
    _require_scale_plan(current_user)

    user_id = current_user["id"]
    check_credits(user_id, CreditCost.TRENDING_INTEL_QUERY)

    try:
        result = await answer_trending_query(user_id, body.question.strip(), body.category)
    except Exception as e:
        logger.error(f"Trending intelligence failed for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Trending analysis failed. Please try again.")

    if result.products:
        deduct_credits(
            user_id=user_id,
            cost=CreditCost.TRENDING_INTEL_QUERY,
            action="trending_intel_query",
            description=f"Trending query: '{body.question[:60]}'",
        )
    else:
        logger.info(f"No trending results for '{body.question}' — not deducting credits")

    return result


@router.get("/history")
async def trending_history(current_user: dict = Depends(get_current_user)):
    """User's last 20 trending questions. No credit cost. Scale plan only."""
    _require_scale_plan(current_user)
    try:
        db = get_anon_client()
        res = (
            db.table("trending_intel_queries")
            .select("question, answer_summary, category_used, created_at")
            .eq("user_id", current_user["id"])
            .order("created_at", desc=True)
            .limit(20)
            .execute()
        )
        return {"history": res.data or []}
    except Exception as e:
        logger.error(f"Trending history fetch failed: {e}")
        return {"history": []}
"""
routes/pro_intel.py
------------------------------------------------------------------------------
New endpoints for the upgraded Listing Optimizer ("Listing Studio") and Attack Plan.
Self-contained: nothing existing is changed. Register once in main.py:

    from routes import pro_intel
    app.include_router(pro_intel.router)

  GET  /pro/status                              what the billing hook found (any signed-in user)
  POST /pro/listing/studio?asin=&marketplace=   50 credits  - live audit + new copy + media plan
  POST /pro/competitor/{asin}/attack?marketplace=  15 credits - verified weaknesses + attack level + strategy
  GET  /pro/competitor/{asin}/weaknesses?marketplace=  free   - rule-based weaknesses only (no AI)

Credits are charged FIRST (so nobody can drain the AI for free) and refunded if the work fails.
"""
import re
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, HTTPException, Query

from config.database import get_service_client
from logs.logger import get_logger
from services.auth.dependencies import get_current_user
from services.competitor.attack import ATTACK_CREDITS, build_attack_plan, listing_weaknesses
from services.listing.studio import STUDIO_CREDITS, build_studio
from services.pro import charge as billing

logger = get_logger(__name__)
router = APIRouter(prefix="/pro", tags=["pro-intel"])

ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
MARKETS = {"IN", "US", "GB"}
_HITS: dict = defaultdict(deque)


def _norm(asin: str, marketplace: str) -> tuple[str, str]:
    asin, market = (asin or "").strip().upper(), (marketplace or "IN").strip().upper()
    market = "GB" if market == "UK" else market
    if not ASIN_RE.match(asin):
        raise HTTPException(status_code=422, detail="That doesn't look like a valid ASIN: it should be 10 characters, e.g. B08XX12345.")
    if market not in MARKETS:
        raise HTTPException(status_code=422, detail="Unknown marketplace.")
    return asin, market


def _limit(uid: str, key: str, per_minute: int, per_hour: int) -> None:
    now, q = time.time(), _HITS[(uid, key)]
    while q and now - q[0] > 3600:
        q.popleft()
    if sum(1 for t in q if now - t < 60) >= per_minute or len(q) >= per_hour:
        raise HTTPException(status_code=429, detail="You're going a little fast. Try again in a minute.")
    q.append(now)


def _gate(uid: str, market: str) -> None:
    """India: Pro or Scale plan. US/UK: any active plan in that market (the page shows the 'get a plan' banner)."""
    db = get_service_client()
    if market == "IN":
        row = (db.table("profiles").select("plan").eq("id", uid).limit(1).execute().data or [{}])[0]
        if row.get("plan") not in ("pro", "scale"):
            raise HTTPException(status_code=403, detail="This is a Pro / Scale plan feature.")
        return
    rows = db.table("global_accounts").select("plan,marketplace").eq("user_id", uid).execute().data or []
    if not any(r.get("plan") and r.get("marketplace") == market for r in rows):
        raise HTTPException(status_code=402, detail={"error": "no_active_plan"})


def _action(name: str, fallback: str) -> str:
    try:
        from config.constants import CreditCost
        return getattr(CreditCost, name).name.lower()
    except Exception:
        return fallback


@router.get("/status")
def status(_: dict = Depends(get_current_user)):
    return {"billing_hook": billing.describe(), "studio_credits": STUDIO_CREDITS, "attack_credits": ATTACK_CREDITS}


@router.post("/listing/studio")
async def studio(asin: str = Query(...), marketplace: str = Query("IN"), current_user: dict = Depends(get_current_user)):
    asin, market = _norm(asin, marketplace)
    uid = current_user["id"]
    _gate(uid, market)
    _limit(uid, "studio", 3, 20)
    billing.charge(uid, market, STUDIO_CREDITS, _action("LISTING_OPTIMIZER", "listing_optimizer"), f"Listing Studio {asin}", asin)
    try:
        result = await build_studio(asin, market)
    except Exception as e:
        logger.error(f"[pro] studio failed for {asin}: {e}")
        result = None
    if not result:
        billing.refund(uid, market, STUDIO_CREDITS, f"Refund: Listing Studio {asin} could not be completed", asin)
        raise HTTPException(status_code=502, detail="We couldn't read or rewrite that listing right now. Your credits were returned. Please try again.")
    return result


@router.post("/competitor/{asin}/attack")
async def attack(asin: str, marketplace: str = Query("IN"), current_user: dict = Depends(get_current_user)):
    asin, market = _norm(asin, marketplace)
    uid = current_user["id"]
    _gate(uid, market)
    _limit(uid, "attack", 4, 30)
    billing.charge(uid, market, ATTACK_CREDITS, _action("COMPETITOR_INTEL_BRIEFING", "competitor_intel_briefing"), f"Attack Plan {asin}", asin)
    try:
        result = await build_attack_plan(asin, market)
    except Exception as e:
        logger.error(f"[pro] attack plan failed for {asin}: {e}")
        result = None
    if not result:
        billing.refund(uid, market, ATTACK_CREDITS, f"Refund: Attack Plan {asin} could not be completed", asin)
        raise HTTPException(status_code=502, detail="We couldn't read that listing right now. Your credits were returned. Please try again.")
    return result


@router.get("/competitor/{asin}/weaknesses")
async def weaknesses(asin: str, marketplace: str = Query("IN"), current_user: dict = Depends(get_current_user)):
    asin, market = _norm(asin, marketplace)
    _limit(current_user["id"], "weak", 6, 60)
    result = await listing_weaknesses(asin, market)
    if not result:
        raise HTTPException(status_code=502, detail="Couldn't read that listing right now.")
    return result
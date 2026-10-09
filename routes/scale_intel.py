"""
routes/scale_intel.py
------------------------------------------------------------------------------
Scale-plan competitor intelligence. One router for India, US and UK:
every route takes ?marketplace=IN|US|GB.

  GET    /scale/status                          plan check (never 403)
  GET    /scale/teaser                          counts of changes spotted (ANY plan, no details)
  GET    /scale/cost                            daily tracking cost summary (ANY plan)
  GET    /scale/feed                            Watchtower feed: what changed overnight
  GET/PUT /scale/watchtower/settings            email digest, which change types, min price move, muted products
  GET    /scale/asin/{asin}/timeline            listing events + daily metrics since YOUR tracking date
  GET    /scale/rules      POST /scale/rules    trend alert rules (+ live evaluation)
  DELETE /scale/rules/{id} PATCH /scale/rules/{id}
  GET    /scale/alerts     POST /scale/alerts/read
  GET    /scale/groups     POST /scale/groups   DELETE /scale/groups/{id}
  PUT    /scale/groups/{id}/members
  GET    /scale/groups/{id}/leaderboard

Plan gate is enforced HERE (server side). India reads profiles.plan, US/UK read
global_accounts.plan, exactly like the existing routes.
"""
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from config.database import get_service_client
from config.global_constants import Marketplace
from logs.logger import get_logger
try:                                    # your existing routes import `dependencies`; your folder tree shows `dependency`
    from services.auth.dependencies import get_current_user, bearer_scheme
except ImportError:
    from services.auth.dependency import get_current_user, bearer_scheme
from services.auth.global_dependencies import get_current_global_user
from services.scale import groups as G
from services.scale import rules as R
from services.scale import watchtower as W
from services.scale.billing import cost_summary
from services.scale.common import parse_ts, tracked_row

logger = get_logger(__name__)
router = APIRouter(prefix="/scale", tags=["scale-competitor-intel"])


async def _load_user(marketplace: Marketplace, credentials) -> dict:
    if marketplace == Marketplace.IN:
        return await get_current_user(credentials)
    return await get_current_global_user(credentials)


async def scale_user(marketplace: Marketplace = Query(...), credentials=Depends(bearer_scheme)) -> dict:
    user = await _load_user(marketplace, credentials)
    if user.get("plan") != "scale":
        raise HTTPException(status_code=403, detail={
            "error": "plan_upgrade_required", "required_plan": "scale",
            "message": "Trend alerts and watch groups are available on the Scale plan.",
            "current_plan": user.get("plan")})
    user["market"] = marketplace.value
    return user


@router.get("/status")
async def status(marketplace: Marketplace = Query(...), credentials=Depends(bearer_scheme)):
    user = await _load_user(marketplace, credentials)
    return {"marketplace": marketplace.value, "plan": user.get("plan"), "is_scale": user.get("plan") == "scale"}


# ── watchtower ───────────────────────────────────────────────────────────────
@router.get("/teaser")
async def teaser(marketplace: Marketplace = Query(...), credentials=Depends(bearer_scheme)):
    """Any plan. Real counts only (never what changed), so Growth/Pro users can see what they are missing."""
    user = await _load_user(marketplace, credentials)
    try:
        return await run_in_threadpool(W.teaser, user["id"], marketplace.value)
    except Exception as e:
        logger.error(f"[scale] teaser failed: {e}")
        return {"changes_7d": 0, "products_affected": 0, "by_group": {}}


@router.get("/cost")
async def tracking_cost(marketplace: Marketplace = Query(...), credentials=Depends(bearer_scheme)):
    """Any plan. What daily tracking costs this user, how long their credits last, and whether today's update is paused."""
    user = await _load_user(marketplace, credentials)
    try:
        return await run_in_threadpool(cost_summary, user["id"], marketplace.value, int(user.get("credits") or 0))
    except Exception as e:
        logger.error(f"[scale] cost failed: {e}")
        return {"billing_enabled": False, "products": 0, "keyword_groups": 0, "per_day": 0,
                "per_month": 0, "balance": int(user.get("credits") or 0), "days_left": None,
                "status_today": None, "rate": 0}


@router.get("/feed")
def get_feed(days: int = Query(14, ge=1, le=60), asin: Optional[str] = None, user: dict = Depends(scale_user)):
    return W.get_feed(user["id"], user["market"], days=days, asin=asin)


class SettingsIn(BaseModel):
    email_mode: str = "off"
    email_groups: list[str] = []
    min_price_pct: float = Field(2.0, ge=0.5, le=50)
    muted_asins: list[str] = []


@router.get("/watchtower/settings")
def get_wt_settings(user: dict = Depends(scale_user)):
    return {"settings": W.get_settings(user["id"], user["market"]), "groups": W.GROUP_LABELS}


@router.put("/watchtower/settings")
def put_wt_settings(body: SettingsIn, user: dict = Depends(scale_user)):
    try:
        return {"settings": W.save_settings(user["id"], user["market"], body.model_dump()), "groups": W.GROUP_LABELS}
    except ValueError as e:
        raise HTTPException(400, str(e))


# ── timeline ─────────────────────────────────────────────────────────────────
@router.get("/asin/{asin}/timeline")
def timeline(asin: str, user: dict = Depends(scale_user)):
    m, asin = user["market"], asin.upper().strip()
    row = tracked_row(user["id"], m, asin)
    if not row:
        raise HTTPException(404, "You are not tracking this ASIN.")
    since = parse_ts(row["tracking_since"])
    db = get_service_client()
    events = (db.table("competitor_events").select("id,event_type,label,old_value,new_value,occurred_at")
              .eq("marketplace", m).eq("asin", asin).gte("occurred_at", since.isoformat())
              .order("occurred_at", desc=True).limit(100).execute().data or [])
    daily = (db.table("competitor_metrics_daily").select("day,avg_bsr,avg_price,est_sales")
             .eq("marketplace", m).eq("asin", asin).gte("day", since.date().isoformat())
             .order("day").execute().data or [])
    return {"asin": asin, "tracking_since": row["tracking_since"], "events": events, "daily": daily}


# ── rules ────────────────────────────────────────────────────────────────────
class RuleIn(BaseModel):
    asin: str = Field(..., min_length=5, max_length=20)
    metric: str = "est_sales"
    direction: str = "up"
    threshold_pct: float = Field(20, ge=1, le=500)
    window_days: int = 7
    notify_email: bool = False


class RulePatch(BaseModel):
    is_active: Optional[bool] = None
    notify_email: Optional[bool] = None


@router.get("/rules")
def get_rules(user: dict = Depends(scale_user)):
    return {"rules": R.list_rules(user["id"], user["market"]), "metrics": R.METRICS}


@router.post("/rules", status_code=201)
def post_rule(body: RuleIn, user: dict = Depends(scale_user)):
    try:
        return R.create_rule(user["id"], user["market"], body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.patch("/rules/{rule_id}")
def patch_rule(rule_id: str, body: RulePatch, user: dict = Depends(scale_user)):
    upd = {k: v for k, v in body.model_dump().items() if v is not None}
    if not upd:
        raise HTTPException(400, "Nothing to update.")
    res = (get_service_client().table("competitor_alert_rules").update(upd).eq("id", rule_id)
           .eq("user_id", user["id"]).eq("marketplace", user["market"]).execute().data)
    if not res:
        raise HTTPException(404, "Rule not found.")
    return res[0]


@router.delete("/rules/{rule_id}", status_code=204)
def delete_rule(rule_id: str, user: dict = Depends(scale_user)):
    get_service_client().table("competitor_alert_rules").delete().eq("id", rule_id) \
        .eq("user_id", user["id"]).eq("marketplace", user["market"]).execute()


# ── alerts ───────────────────────────────────────────────────────────────────
class ReadIn(BaseModel):
    ids: Optional[list[str]] = None
    all: bool = False


@router.get("/alerts")
def get_alerts(limit: int = Query(30, ge=1, le=100), user: dict = Depends(scale_user)):
    db = get_service_client()
    rows = (db.table("scale_alerts").select("*").eq("user_id", user["id"]).eq("marketplace", user["market"])
            .order("triggered_at", desc=True).limit(limit).execute().data or [])
    from services.scale.common import asin_meta
    meta = asin_meta(user["market"], {r["asin"] for r in rows})
    for r in rows:
        r["title"] = (meta.get(r["asin"]) or {}).get("title")
    unread = sum(1 for r in rows if not r["is_read"])
    return {"alerts": rows, "unread": unread}


@router.post("/alerts/read", status_code=204)
def read_alerts(body: ReadIn, user: dict = Depends(scale_user)):
    q = get_service_client().table("scale_alerts").update({"is_read": True}) \
        .eq("user_id", user["id"]).eq("marketplace", user["market"])
    if body.ids:
        q = q.in_("id", body.ids)
    elif not body.all:
        return
    q.execute()


# ── groups ───────────────────────────────────────────────────────────────────
class GroupIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    keyword: Optional[str] = Field(None, max_length=80)
    asins: list[str] = []


class MembersIn(BaseModel):
    asins: list[str]


def _wrap(fn, *a):
    try:
        return fn(*a)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/groups")
def get_groups(user: dict = Depends(scale_user)):
    return {"groups": G.list_groups(user["id"], user["market"])}


@router.post("/groups", status_code=201)
def post_group(body: GroupIn, user: dict = Depends(scale_user)):
    return _wrap(G.create_group, user["id"], user["market"], body.name, body.keyword, body.asins)


@router.delete("/groups/{group_id}", status_code=204)
def remove_group(group_id: str, user: dict = Depends(scale_user)):
    _wrap(G.delete_group, user["id"], user["market"], group_id)


@router.put("/groups/{group_id}/members", status_code=204)
def put_members(group_id: str, body: MembersIn, user: dict = Depends(scale_user)):
    _wrap(G.set_members, user["id"], user["market"], group_id, body.asins)


@router.get("/groups/{group_id}/leaderboard")
def get_leaderboard(group_id: str, user: dict = Depends(scale_user)):
    return _wrap(G.leaderboard, user["id"], user["market"], group_id)
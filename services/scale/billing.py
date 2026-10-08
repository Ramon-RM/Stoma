"""
services/scale/billing.py
------------------------------------------------------------------------------
Daily tracking billing. ONE charge per user per market per day, taken BEFORE
the refresh jobs run, instead of a deduction inside every scrape loop.

Why this shape:
  * A scrape costs you ~$0.0015. A product tracked daily costs ~$0.045/month.
    The loss risk is not Watchtower / trends / groups (they only read data you
    already paid to collect). It is scraping more often than daily.
  * Charging per refresh run meant a 6-hour cron could charge 4x. Charging once
    a day (idempotent) makes the bill predictable.
  * Paused users are simply not scraped, so a user at 0 credits costs you nothing.

ADDITIVE BY DESIGN: it never edits your credit_manager, Razorpay, Paddle, plans or billing routes.
It only calls your existing deduct_credits / deduct_global_credits. With the switch off (the
default) it does nothing at all.

Tune from Render environment variables, no redeploy of code needed:
  DAILY_BILLING_ENABLED=true
  DAILY_BILLING_MARKETS=IN              (start with IN; add US,GB only after PATCHES.md patch 5b)
  TRACK_CREDITS_PER_PRODUCT_DAY=0.6     (rounded UP per user per day)
  KEYWORD_GROUP_CREDITS_PER_DAY=1

Fail-open: if the billing job did not run, nobody is blocked. Only users whose
row says 'unpaid' TODAY are skipped by the refresh and keyword jobs.
"""
import math
from typing import Optional

from fastapi import HTTPException

from config.database import get_service_client
from logs.logger import get_logger
from services.scale.common import today_utc

logger = get_logger(__name__)

DEFAULT_TRACK_RATE = 0.6
DEFAULT_GROUP_RATE = 1


def _settings():
    try:
        from config.settings import settings
        return settings
    except Exception:
        return None


def billing_markets() -> set:
    raw = str(getattr(_settings(), "DAILY_BILLING_MARKETS", "IN") or "")
    return {m.strip().upper() for m in raw.split(",") if m.strip()}


def billing_enabled(market: Optional[str] = None) -> bool:
    """Master switch AND (optionally) per-market switch. Default: OFF everywhere."""
    if not bool(getattr(_settings(), "DAILY_BILLING_ENABLED", False)):
        return False
    return True if market is None else market.upper() in billing_markets()


def track_rate() -> float:
    return float(getattr(_settings(), "TRACK_CREDITS_PER_PRODUCT_DAY", DEFAULT_TRACK_RATE))


def group_rate() -> int:
    return int(getattr(_settings(), "KEYWORD_GROUP_CREDITS_PER_DAY", DEFAULT_GROUP_RATE))


def daily_charge(n_products: int, n_keyword_groups: int = 0,
                 rate: Optional[float] = None, g_rate: Optional[int] = None) -> int:
    """PURE. Whole credits per day. Rounded up once per user so tiny trackers aren't charged zero."""
    rate = track_rate() if rate is None else rate
    g_rate = group_rate() if g_rate is None else g_rate
    return math.ceil(round(max(n_products, 0) * rate, 6)) + max(n_keyword_groups, 0) * g_rate


def monthly_projection(n_products: int, n_keyword_groups: int = 0, days: int = 30, **kw) -> int:
    return daily_charge(n_products, n_keyword_groups, **kw) * days


def _fetch_all(table: str, cols: str, **eq) -> list[dict]:
    db, out, start = get_service_client(), [], 0
    while True:
        q = db.table(table).select(cols)
        for k, v in eq.items():
            q = q.eq(k, v)
        page = q.range(start, start + 999).execute().data or []
        out += page
        if len(page) < 1000:
            return out
        start += 1000


def _usage() -> dict:
    """(user_id, market) -> {'products': n, 'groups': g}"""
    usage: dict = {}
    if billing_enabled("IN"):
        for r in _fetch_all("competitor_watchlist", "user_id", platform="amazon"):
            usage.setdefault((r["user_id"], "IN"), {"products": 0, "groups": 0})["products"] += 1
    for r in _fetch_all("global_competitor_watchlist", "user_id,marketplace"):
        if billing_enabled(r["marketplace"]):
            usage.setdefault((r["user_id"], r["marketplace"]), {"products": 0, "groups": 0})["products"] += 1
    for r in _fetch_all("competitor_groups", "user_id,marketplace,keyword"):
        if r.get("keyword") and (r["user_id"], r["marketplace"]) in usage:
            usage[(r["user_id"], r["marketplace"])]["groups"] += 1
    return usage


def _deduct(user_id: str, market: str, amount: int, day: str) -> None:
    desc = f"Daily tracking {day}"
    if market == "IN":
        from services.billing.credit_manager import deduct_credits
        deduct_credits(user_id=user_id, cost=amount, action="daily_tracking", description=desc, reference_id=day)
    else:
        from services.billing.global_credit_manager import deduct_global_credits
        deduct_global_credits(user_id=user_id, cost=amount, action="global_daily_tracking",
                              description=f"{desc} [{market}]", reference_id=day)


def _bill_one(user_id: str, market: str, products: int, groups: int, day: str) -> str:
    amount = daily_charge(products, groups)
    if amount <= 0:
        return "skipped"
    db = get_service_client()
    try:                                            # claim the day first: re-runs can never double charge
        db.table("daily_billing_log").insert({
            "user_id": user_id, "marketplace": market, "day": day, "products": products,
            "keyword_groups": groups, "credits": amount, "status": "pending"}).execute()
    except Exception:
        return "already"
    status = "error"
    try:
        _deduct(user_id, market, amount, day)
        status = "paid"
    except HTTPException as e:
        status = "unpaid" if e.status_code == 402 else "error"
        if status == "error":
            logger.error(f"[billing] deduct failed {user_id}/{market}: {e.detail}")
    except Exception as e:
        logger.error(f"[billing] deduct crashed {user_id}/{market}: {e}")
    db.table("daily_billing_log").update({"status": status}).eq("user_id", user_id) \
        .eq("marketplace", market).eq("day", day).execute()
    return status


async def run_daily_billing() -> dict:
    if not billing_enabled():
        return {"enabled": False, "note": "DAILY_BILLING_ENABLED is off. Nobody was charged."}
    day = today_utc().isoformat()
    summary = {"day": day, "users": 0, "paid": 0, "unpaid": 0, "already": 0, "error": 0, "credits_charged": 0}
    for (uid, market), u in _usage().items():
        summary["users"] += 1
        try:
            res = _bill_one(uid, market, u["products"], u["groups"], day)
        except Exception as e:
            logger.error(f"[billing] {uid}/{market} failed: {e}")
            res = "error"
        if res in summary:
            summary[res] += 1
        if res == "paid":
            summary["credits_charged"] += daily_charge(u["products"], u["groups"])
    logger.info(f"[billing] {summary}")
    return summary


def blocked_users(market: str) -> set:
    """Users whose daily charge FAILED today for lack of credits. Empty when billing is off or hasn't run."""
    if not billing_enabled(market):
        return set()
    try:
        rows = (get_service_client().table("daily_billing_log").select("user_id").eq("marketplace", market)
                .eq("day", today_utc().isoformat()).eq("status", "unpaid").execute().data or [])
        return {r["user_id"] for r in rows}
    except Exception as e:
        logger.warning(f"[billing] blocked_users failed (failing open): {e}")
        return set()


def cost_summary(user_id: str, market: str, balance: int) -> dict:
    """What the Tracker page shows: predictable cost, days of credit left, paused or not."""
    from services.scale.common import tracked_rows
    db = get_service_client()
    products = len(tracked_rows(user_id, market))
    groups = len([g for g in (db.table("competitor_groups").select("keyword").eq("user_id", user_id)
                              .eq("marketplace", market).execute().data or []) if g.get("keyword")])
    per_day = daily_charge(products, groups)
    log = (db.table("daily_billing_log").select("status").eq("user_id", user_id).eq("marketplace", market)
           .eq("day", today_utc().isoformat()).limit(1).execute().data)
    return {"billing_enabled": billing_enabled(market), "rate": track_rate(), "products": products,
            "keyword_groups": groups, "per_day": per_day, "per_month": per_day * 30, "balance": balance,
            "days_left": (balance // per_day) if per_day else None,
            "status_today": log[0]["status"] if log else None}
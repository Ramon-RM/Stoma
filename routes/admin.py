"""
routes/admin.py
------------------------------------------------------------------------------
NEW FILE (additive). Private admin panel for AppStoma.

  GET  /admin/                → serves the dashboard HTML (admin_panel.html)
  POST /admin/login           → {password} -> short-lived admin token
  GET  /admin/overview        → stats + every user (India + global) with credits
  POST /admin/set-plan        → manually give any user a plan (IN / US / GB)
  POST /admin/add-credits     → add (or subtract) credits for a user
  POST /admin/revoke-plan     → remove a user's plan on a market

SETUP: set an env var  ADMIN_PASSWORD  (Render dashboard / .env). If it is not
set, the whole admin panel stays disabled (returns 503) — safe by default.

Auth: password -> signed token (type="admin", 8h). Normal user tokens have
type="access" so they can NEVER open admin routes.
"""

import os
import hmac
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import jwt, JWTError
from pydantic import BaseModel
from dotenv import load_dotenv

from config.database import get_service_client
from config.settings import settings
from logs.logger import get_logger

load_dotenv()
logger = get_logger(__name__)
router = APIRouter(prefix="/admin", tags=["admin"])
bearer = HTTPBearer(auto_error=False)

ADMIN_TOKEN_HOURS = 8
ONLINE_WINDOW_MINUTES = 15

# Mirrors what your pricing pages show (frontend: 550 / 1200 / 3000 for India).
INDIA_PLAN_CREDITS = {"growth": 550, "pro": 1200, "scale": 3000}

# Simple in-memory brute-force guard: 5 wrong passwords -> 15 min lockout per IP
_fails: dict[str, list[float]] = {}


def _admin_password() -> str:
    return os.getenv("ADMIN_PASSWORD", "")


# ── Auth ────────────────────────────────────────────────────────────────────

class LoginBody(BaseModel):
    password: str


@router.post("/login")
def admin_login(body: LoginBody, request: Request):
    pw = _admin_password()
    if not pw:
        raise HTTPException(status_code=503, detail="Admin panel disabled: ADMIN_PASSWORD env var not set.")

    ip = request.client.host if request.client else "unknown"
    now = time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < 900]
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in 15 minutes.")

    if not hmac.compare_digest(body.password.encode(), pw.encode()):
        recent.append(now)
        _fails[ip] = recent
        logger.warning(f"[admin] Failed login from {ip}")
        raise HTTPException(status_code=401, detail="Wrong password.")

    _fails.pop(ip, None)
    exp = datetime.now(timezone.utc) + timedelta(hours=ADMIN_TOKEN_HOURS)
    token = jwt.encode({"type": "admin", "exp": exp}, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    logger.info(f"[admin] Login OK from {ip}")
    return {"token": token, "expires_in_hours": ADMIN_TOKEN_HOURS}


def require_admin(credentials: HTTPAuthorizationCredentials = Depends(bearer)) -> None:
    if not _admin_password():
        raise HTTPException(status_code=503, detail="Admin panel disabled.")
    if not credentials:
        raise HTTPException(status_code=401, detail="Admin login required.")
    try:
        payload = jwt.decode(credentials.credentials, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=401, detail="Admin session expired. Log in again.")
    if payload.get("type") != "admin":
        raise HTTPException(status_code=401, detail="Not an admin token.")


# ── Dashboard page ──────────────────────────────────────────────────────────

@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def admin_page():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin_panel.html")
    try:
        with open(path, "r", encoding="utf-8") as f:
            html = f.read()
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="admin_panel.html missing next to routes/admin.py")
    return HTMLResponse(html, headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"})


# ── Data helpers ────────────────────────────────────────────────────────────

def _fetch_all(table: str, columns: str) -> list[dict]:
    """Pages through a table (Supabase caps a single response at ~1000 rows)."""
    db = get_service_client()
    rows, start, step = [], 0, 1000
    while True:
        res = db.table(table).select(columns).range(start, start + step - 1).execute()
        batch = res.data or []
        rows.extend(batch)
        if len(batch) < step:
            break
        start += step
    return rows


def _latest_activity(table: str) -> dict[str, str]:
    """user_id -> most recent credit transaction time (any feature use writes one)."""
    try:
        db = get_service_client()
        res = (db.table(table).select("user_id, created_at")
               .order("created_at", desc=True).limit(5000).execute())
        out: dict[str, str] = {}
        for r in res.data or []:
            out.setdefault(r["user_id"], r["created_at"])
        return out
    except Exception as e:
        logger.warning(f"[admin] activity lookup failed for {table}: {e}")
        return {}


def _last_sign_ins() -> dict[str, str]:
    """user_id -> last_sign_in_at from Supabase Auth (best effort)."""
    out: dict[str, str] = {}
    try:
        db = get_service_client()
        page = 1
        while page <= 20:
            users = db.auth.admin.list_users(page=page, per_page=1000)
            if not users:
                break
            for u in users:
                ts = getattr(u, "last_sign_in_at", None)
                if ts:
                    out[str(u.id)] = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
            if len(users) < 1000:
                break
            page += 1
    except Exception as e:
        logger.warning(f"[admin] last_sign_in lookup failed: {e}")
    return out


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


@router.get("/overview")
def overview(_: None = Depends(require_admin)):
    profiles = _fetch_all("profiles", "id, email, full_name, plan, created_at")
    credits = {r["user_id"]: r for r in _fetch_all("credits", "user_id, balance, monthly_allowance, next_reset_date")}
    g_accounts = {r["user_id"]: r for r in _fetch_all("global_accounts", "user_id, marketplace, plan, billing_cycle")}
    g_credits = {r["user_id"]: r for r in _fetch_all("global_credits", "user_id, balance, next_reset_date")}

    act_in = _latest_activity("credit_transactions")
    act_gl = _latest_activity("global_credit_transactions")
    sign_in = _last_sign_ins()

    now = datetime.now(timezone.utc)
    online_cut = now - timedelta(minutes=ONLINE_WINDOW_MINUTES)
    day_cut = now - timedelta(hours=24)

    users, online_n, active24_n = [], 0, 0
    plan_in = {"starter": 0, "growth": 0, "pro": 0, "scale": 0}
    plan_gl = {"growth": 0, "pro": 0, "scale": 0}

    for p in profiles:
        uid = p["id"]
        stamps = [_parse(x) for x in (act_in.get(uid), act_gl.get(uid), sign_in.get(uid))]
        stamps = [s for s in stamps if s]
        last = max(stamps) if stamps else None
        online = bool(last and last >= online_cut)
        active24 = bool(last and last >= day_cut)
        online_n += online
        active24_n += active24

        plan_in[p.get("plan", "starter")] = plan_in.get(p.get("plan", "starter"), 0) + 1
        ga = g_accounts.get(uid)
        if ga:
            plan_gl[ga["plan"]] = plan_gl.get(ga["plan"], 0) + 1

        users.append({
            "id": uid,
            "email": p.get("email"),
            "full_name": p.get("full_name"),
            "joined": p.get("created_at"),
            "india": {
                "plan": p.get("plan", "starter"),
                "credits": (credits.get(uid) or {}).get("balance", 0),
                "next_reset": (credits.get(uid) or {}).get("next_reset_date"),
            },
            "global": ({
                "marketplace": ga["marketplace"], "plan": ga["plan"], "cycle": ga["billing_cycle"],
                "credits": (g_credits.get(uid) or {}).get("balance", 0),
                "next_reset": (g_credits.get(uid) or {}).get("next_reset_date"),
            } if ga else None),
            "last_active": last.isoformat() if last else None,
            "online": online,
        })

    users.sort(key=lambda u: u["last_active"] or "", reverse=True)

    return {
        "stats": {
            "total_users": len(users),
            "online_now": online_n,
            "online_window_minutes": ONLINE_WINDOW_MINUTES,
            "active_24h": active24_n,
            "india_plans": plan_in,
            "global_plans": plan_gl,
            "paid_india": sum(v for k, v in plan_in.items() if k != "starter"),
            "paid_global": sum(plan_gl.values()),
            "total_credits_india": sum(u["india"]["credits"] for u in users),
            "total_credits_global": sum((u["global"] or {}).get("credits", 0) for u in users),
        },
        "users": users,
    }


# ── Actions ─────────────────────────────────────────────────────────────────

Market = Literal["IN", "US", "GB"]
PaidPlan = Literal["growth", "pro", "scale"]


def _resolve_user(identifier: str) -> dict:
    ident = identifier.strip()
    if not ident:
        raise HTTPException(status_code=400, detail="Enter an email or user ID.")
    db = get_service_client()
    col = "email" if "@" in ident else "id"
    val = ident.lower() if col == "email" else ident
    try:
        res = db.table("profiles").select("id, email, plan").eq(col, val).limit(1).execute()
    except Exception:
        raise HTTPException(status_code=404, detail="User not found (check the ID format).")
    if not res.data:
        raise HTTPException(status_code=404, detail=f"No user found for '{identifier}'.")
    return res.data[0]


class SetPlanBody(BaseModel):
    identifier: str                      # email or user UUID
    market: Market = "IN"
    plan: PaidPlan
    credits: Optional[int] = None        # override; default = plan's standard credits
    billing_cycle: Literal["monthly", "quarterly"] = "monthly"   # global only


@router.post("/set-plan")
def set_plan(body: SetPlanBody, _: None = Depends(require_admin)):
    user = _resolve_user(body.identifier)
    uid, email = user["id"], user["email"]
    db = get_service_client()
    now = datetime.now(timezone.utc)

    if body.market == "IN":
        credits = body.credits if body.credits is not None else INDIA_PLAN_CREDITS[body.plan]
        next_reset = (now.replace(day=1) + timedelta(days=32)).replace(day=1)

        cur = db.table("credits").select("balance").eq("user_id", uid).limit(1).execute().data
        old_bal = cur[0]["balance"] if cur else 0

        db.table("profiles").update({"plan": body.plan}).eq("id", uid).execute()
        payload = {"balance": credits, "monthly_allowance": credits, "next_reset_date": next_reset.isoformat()}
        if cur:
            db.table("credits").update(payload).eq("user_id", uid).execute()
        else:
            db.table("credits").insert({"user_id": uid, **payload}).execute()

        db.table("credit_transactions").insert({
            "user_id": uid, "amount": credits - old_bal, "action": "admin_set_plan",
            "description": f"Admin set plan: {body.plan} — balance set to {credits}",
            "balance_after": credits, "reference_id": "admin",
        }).execute()
        logger.info(f"[admin] IN plan set: {email} -> {body.plan} ({credits} credits)")
        return {"ok": True, "message": f"{email}: India plan = {body.plan}, credits = {credits}"}

    # Global (US / GB)
    pricing = (db.table("global_plan_pricing").select("monthly_credits, quarterly_credits")
               .eq("marketplace", body.market).eq("plan", body.plan).limit(1).execute().data)
    if not pricing:
        raise HTTPException(status_code=400, detail="No pricing row for that plan/market.")
    std = pricing[0]["quarterly_credits"] if body.billing_cycle == "quarterly" else pricing[0]["monthly_credits"]
    credits = body.credits if body.credits is not None else std
    days = 90 if body.billing_cycle == "quarterly" else 30
    next_reset = now + timedelta(days=days)

    # One global account per user; upsert (insert trigger auto-creates a 0 credits row)
    db.table("global_accounts").upsert({
        "user_id": uid, "marketplace": body.market,
        "plan": body.plan, "billing_cycle": body.billing_cycle,
    }, on_conflict="user_id").execute()

    cur = db.table("global_credits").select("balance").eq("user_id", uid).limit(1).execute().data
    old_bal = cur[0]["balance"] if cur else 0
    payload = {
        "marketplace": body.market, "balance": credits, "monthly_allowance": credits,
        "next_reset_date": next_reset.isoformat(), "last_renewed_at": now.isoformat(),
    }
    if cur:
        db.table("global_credits").update(payload).eq("user_id", uid).execute()
    else:
        db.table("global_credits").insert({"user_id": uid, **payload}).execute()

    db.table("global_credit_transactions").insert({
        "user_id": uid, "marketplace": body.market, "amount": credits - old_bal,
        "action": "admin_set_plan",
        "description": f"Admin set plan: {body.plan} {body.billing_cycle} [{body.market}] — balance set to {credits}",
        "balance_after": credits, "reference_id": "admin",
    }).execute()
    logger.info(f"[admin] {body.market} plan set: {email} -> {body.plan} ({credits} credits)")
    return {"ok": True, "message": f"{email}: {body.market} plan = {body.plan} ({body.billing_cycle}), credits = {credits}"}


class AddCreditsBody(BaseModel):
    identifier: str
    market: Market = "IN"
    amount: int                          # negative subtracts


@router.post("/add-credits")
def add_credits_admin(body: AddCreditsBody, _: None = Depends(require_admin)):
    if body.amount == 0:
        raise HTTPException(status_code=400, detail="Amount can't be 0.")
    user = _resolve_user(body.identifier)
    uid, email = user["id"], user["email"]
    db = get_service_client()

    if body.market == "IN":
        cur = db.table("credits").select("balance").eq("user_id", uid).limit(1).execute().data
        if not cur:
            raise HTTPException(status_code=404, detail="This user has no India credits row.")
        new_bal = max(0, cur[0]["balance"] + body.amount)
        db.table("credits").update({"balance": new_bal}).eq("user_id", uid).execute()
        db.table("credit_transactions").insert({
            "user_id": uid, "amount": new_bal - cur[0]["balance"], "action": "admin_adjust",
            "description": f"Admin credit adjustment ({body.amount:+d})",
            "balance_after": new_bal, "reference_id": "admin",
        }).execute()
    else:
        cur = db.table("global_credits").select("balance, marketplace").eq("user_id", uid).limit(1).execute().data
        if not cur:
            raise HTTPException(status_code=404, detail="This user has no global plan yet — use Set Plan first.")
        new_bal = max(0, cur[0]["balance"] + body.amount)
        db.table("global_credits").update({"balance": new_bal}).eq("user_id", uid).execute()
        db.table("global_credit_transactions").insert({
            "user_id": uid, "marketplace": cur[0]["marketplace"],
            "amount": new_bal - cur[0]["balance"], "action": "admin_adjust",
            "description": f"Admin credit adjustment ({body.amount:+d})",
            "balance_after": new_bal, "reference_id": "admin",
        }).execute()

    logger.info(f"[admin] credits adjusted: {email} [{body.market}] {body.amount:+d} -> {new_bal}")
    return {"ok": True, "message": f"{email}: new {body.market} balance = {new_bal}"}


class RevokeBody(BaseModel):
    identifier: str
    market: Market = "IN"


@router.post("/revoke-plan")
def revoke_plan(body: RevokeBody, _: None = Depends(require_admin)):
    user = _resolve_user(body.identifier)
    uid, email = user["id"], user["email"]
    db = get_service_client()

    if body.market == "IN":
        db.table("profiles").update({"plan": "starter"}).eq("id", uid).execute()
        db.table("credits").update({"balance": 0, "monthly_allowance": 0}).eq("user_id", uid).execute()
    else:
        db.table("global_credits").delete().eq("user_id", uid).execute()
        db.table("global_accounts").delete().eq("user_id", uid).execute()

    logger.info(f"[admin] plan revoked: {email} [{body.market}]")
    return {"ok": True, "message": f"{email}: {body.market} plan removed."}
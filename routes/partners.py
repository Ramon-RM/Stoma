"""
routes/partners.py
------------------------------------------------------------------------------
Referral partners, signup attribution and coupon codes.

PUBLIC (needs a logged-in user)
  POST /attribution/claim    called once by the frontend after signup: records WHERE this user came from
  POST /attribution/redeem   user types a partner/coupon code -> bonus credits, once per user

ADMIN (needs the admin token from /admin/login, same as the admin panel)
  GET  /admin/partners/            the partners dashboard page (partners_panel.html)
  GET  /admin/partners/data        partners + signups + paid + estimated revenue + sources
  POST /admin/partners/create      make a new partner link/code
  POST /admin/partners/toggle      switch a partner on or off

One partner `code` is BOTH the referral link (https://sellsi.site/r/CODE, redirects to /?ref=CODE) and the coupon code.

Optional env var:  FRONTEND_URL   (default https://sellsi.site), used to build the links.
"""
import os
import re
from datetime import timedelta
from typing import Literal, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from config.database import get_service_client
from logs.logger import get_logger
from routes.admin import require_admin
from services.auth.dependencies import get_current_user

logger = get_logger(__name__)
public_router = APIRouter(prefix="/attribution", tags=["attribution"])
admin_router = APIRouter(prefix="/admin/partners", tags=["admin-partners"])

NEW_USER_DAYS = 3          # only brand-new accounts are attributed, so an old login never steals credit
KINDS = ("youtuber", "agency", "teacher", "own_channel", "other")
Kind = Literal["youtuber", "agency", "teacher", "own_channel", "other"]
Market = Literal["IN", "US", "GB"]
KIND_PREFIX = {"youtuber": "YT", "agency": "AG", "teacher": "TCH", "own_channel": "OWN", "other": "REF"}
INDIA_MONTHLY_INR = {"growth": 799, "pro": 1299, "scale": 7599}      # same as your billing page (constants.py)
CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,23}$")


# ── pure helpers (unit-tested in tests/test_partners.py) ─────────────────────
def normalize_code(raw) -> Optional[str]:
    """'  yt-rahul ' -> 'YT-RAHUL'. Anything that is not a valid code -> None."""
    code = str(raw or "").strip().upper()
    return code if CODE_RE.match(code) else None


def make_code(kind: str, name: str, taken: set) -> str:
    """YouTuber 'Rahul Seller Tips' -> YT-RAHULSELLE (adds 2, 3... if already used)."""
    slug = re.sub(r"[^A-Z0-9]", "", (name or "").upper())[:10] or "PARTNER"
    base = f"{KIND_PREFIX.get(kind, 'REF')}-{slug}"
    code, n = base, 1
    while code in taken:
        n += 1
        code = f"{base}{n}"
    return code


def clean(value, limit: int = 160) -> Optional[str]:
    v = str(value or "").strip()
    return v[:limit] or None


def referrer_host(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    try:
        host = urlparse(url if "//" in url else f"//{url}").hostname or ""
    except ValueError:
        return None
    host = host.lower()
    return (host[4:] if host.startswith("www.") else host) or None


def source_key(row: dict) -> str:
    """The one label shown in 'where signups come from'."""
    if row.get("ref_code"):
        return f"partner: {row['ref_code']}"
    if row.get("utm_source"):
        return f"utm: {row['utm_source']}"
    host = referrer_host(row.get("referrer"))
    return f"site: {host}" if host else "direct / unknown"


def _ts(v):
    """ISO string -> aware datetime, or None."""
    from datetime import datetime, timezone
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def summarize(partners, attributions, profiles, g_accounts, g_prices, redemptions=None, pay_times=None):
    """
    PURE. Builds everything the dashboard shows.
      profiles    : {user_id: {"email","plan","created_at"}}
      g_accounts  : {user_id: {"marketplace","plan"}}
      g_prices    : {(marketplace, plan): (monthly_price_cents, currency)}
      redemptions : [{"user_id","code","market","credits","applied","created_at"}]   (coupon_redemptions)

    Conversion, revenue and commission count only people the partner really converted:
      - someone who came through the LINK and paid, or
      - someone who paid AFTER entering the CODE (a plan bought before the code was entered does not count).
Two different things are counted separately:
      SIGNUP  = the person arrived through the partner's LINK (and the account is newer than the partner).
      REDEEM  = the person typed the partner's CODE in billing (any account, old or new).
    "Paid" = has an India plan OR a US/UK plan right now. Revenue is an ESTIMATE from monthly list prices.
    """
    redemptions = redemptions or []
    pay_times = pay_times or {}      # {user_id: ISO time of their first verified payment}
    partner_created = {p["code"]: _ts(p.get("created_at")) for p in partners}

    def user_money(uid: str):
        p = profiles.get(uid) or {}
        out = {}
        plan = p.get("plan")
        if plan in INDIA_MONTHLY_INR:
            out["INR"] = INDIA_MONTHLY_INR[plan]
        g = g_accounts.get(uid)
        if g:
            cents, cur = g_prices.get((g["marketplace"], g["plan"]), (0, "USD"))
            out[cur] = out.get(cur, 0) + cents / 100
        return out

    def is_link_signup(a) -> bool:
        """A real link signup: has a partner code, was not created by a coupon, and the account is not older than the partner."""
        if not a.get("ref_code") or a.get("utm_source") == "coupon":
            return False
        made = _ts((profiles.get(a["user_id"]) or {}).get("created_at"))
        since = partner_created.get(a["ref_code"])
        return not (made and since and made < since)       # an account that existed before the link did cannot have used it

    def fresh():
        return {"signups": 0, "signups_paid": 0, "redeems": 0, "redeems_paid": 0, "pending": 0,
                "credits_given": 0, "paid_before": 0, "paid_after": 0, "paid_unknown": 0, "users": {}, "converted": {}}

    by_code, sources, recent, recent_redeems = {}, {}, [], []
    for a in attributions:
        uid = a["user_id"]
        money = user_money(uid)
        paid = bool(money)
        link = is_link_signup(a)
        row = a if link or not a.get("ref_code") else {**a, "ref_code": None}   # a coupon / pre-partner row is not a partner signup
        if a.get("utm_source") == "coupon":
            row = {**row, "utm_source": None}
        key = source_key(row)
        s = sources.setdefault(key, {"source": key, "signups": 0, "paid": 0})
        s["signups"] += 1
        s["paid"] += paid
        if link:
            c = by_code.setdefault(a["ref_code"], fresh())
            c["signups"] += 1
            c["signups_paid"] += paid
            c["users"][uid] = money
            if paid:
                c["converted"][uid] = money            # came through the link and paid: the link earned it
        recent.append({
            "email": (profiles.get(uid) or {}).get("email"), "source": key, "paid": paid,
            "plan": (profiles.get(uid) or {}).get("plan") if (profiles.get(uid) or {}).get("plan") != "starter" else None,
            "global_plan": (g_accounts.get(uid) or {}).get("plan"), "created_at": a.get("created_at"),
        })

    for r in redemptions:
        uid, code = r["user_id"], r["code"]
        money = user_money(uid)
        paid = bool(money)
        c = by_code.setdefault(code, fresh())
        c["redeems"] += 1
        c["redeems_paid"] += paid
        pt, rt = _ts(pay_times.get(uid)), _ts(r.get("created_at"))
        timing = None
        if paid:
            timing = "unknown" if not (pt and rt) else ("after" if pt >= rt else "before")
            c["paid_" + timing] += 1
        if r.get("applied"):
            c["credits_given"] += int(r.get("credits") or 0)
        else:
            c["pending"] += 1
        c["users"][uid] = money                              # same person via link AND code is counted once
        if timing == "after":
            c["converted"][uid] = money                      # paid AFTER typing the code: the code earned it
        recent_redeems.append({
            "email": (profiles.get(uid) or {}).get("email"), "code": code, "market": r.get("market"),
            "credits": r.get("credits"), "applied": bool(r.get("applied")), "paid": paid, "paid_timing": timing,
            "plan": (profiles.get(uid) or {}).get("plan") if (profiles.get(uid) or {}).get("plan") != "starter" else None,
            "global_plan": (g_accounts.get(uid) or {}).get("plan"), "created_at": r.get("created_at"),
        })

    rows, total_mrr, all_users, all_converted = [], {}, {}, {}
    for p in partners:
        st = by_code.get(p["code"]) or fresh()
        mrr = {}
        for money in st["converted"].values():           # revenue and commission only from people the partner really converted
            for cur, amt in money.items():
                mrr[cur] = round(mrr.get(cur, 0) + amt, 2)
        pct = float(p.get("commission_pct") or 0)
        paid_users = len(st["converted"])
        reach = len(st["users"])
        rows.append({**p, "signups": st["signups"], "paid": st["signups_paid"],
                     "redeems": st["redeems"], "redeems_paid": st["redeems_paid"], "pending": st["pending"],
                     "paid_before": st["paid_before"], "paid_after": st["paid_after"], "paid_unknown": st["paid_unknown"],
                     "credits_given": st["credits_given"], "people": reach, "people_paid": paid_users,
                     "mrr": mrr, "commission_est": {cur: round(v * pct / 100, 2) for cur, v in mrr.items()}})
        for cur, v in mrr.items():
            total_mrr[cur] = round(total_mrr.get(cur, 0) + v, 2)
        all_users.update(st["users"])
        all_converted.update(st["converted"])
    rows.sort(key=lambda r: (r["people_paid"], r["people"]), reverse=True)
    recent.sort(key=lambda r: r["created_at"] or "", reverse=True)
    recent_redeems.sort(key=lambda r: r["created_at"] or "", reverse=True)
    return {
        "partners": rows,
        "sources": sorted(sources.values(), key=lambda s: (s["paid"], s["signups"]), reverse=True),
        "recent": recent[:60],
        "redeems": recent_redeems[:60],
        "totals": {"attributed_signups": len(attributions), "paid": sum(s["paid"] for s in sources.values()),
                   "link_signups": sum(r["signups"] for r in rows), "code_redeems": sum(r["redeems"] for r in rows),
                   "people": len(all_users), "people_paid": len(all_converted),
                   "partner_mrr": total_mrr},
    }


# ── data helpers ─────────────────────────────────────────────────────────────
def _frontend_url() -> str:
    return (os.getenv("FRONTEND_URL") or "https://sellsi.site").rstrip("/")


def _link(code: str) -> str:
    """Short, clean link. PARTNER_SUBDOMAINS=1 -> https://cherry01.sellsi.site (needs wildcard DNS + proxy.ts),
    otherwise https://sellsi.site/r/CHERRY01 (works with just proxy.ts). Both redirect to /?ref=CODE."""
    if os.getenv("PARTNER_SUBDOMAINS") == "1":
        host = _frontend_url().split("://", 1)[-1].removeprefix("www.")
        return f"https://{code.lower()}.{host}"
    return f"{_frontend_url()}/r/{code}"


def _fetch_all(table: str, columns: str) -> list:
    db, rows, start = get_service_client(), [], 0
    while True:
        batch = db.table(table).select(columns).range(start, start + 999).execute().data or []
        rows += batch
        if len(batch) < 1000:
            return rows
        start += 1000


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _partner(code: Optional[str]) -> Optional[dict]:
    if not code:
        return None
    r = get_service_client().table("partners").select("*").eq("code", code).limit(1).execute().data
    return r[0] if r else None


# ── public endpoints ─────────────────────────────────────────────────────────
class ClaimBody(BaseModel):
    ref: Optional[str] = None
    utm_source: Optional[str] = None
    utm_medium: Optional[str] = None
    utm_campaign: Optional[str] = None
    referrer: Optional[str] = None
    landing_path: Optional[str] = None


@public_router.post("/claim")
def claim(body: ClaimBody, current_user: dict = Depends(get_current_user)):
    """First touch wins. Only accounts created in the last few days are recorded."""
    from services.scale.common import parse_ts, utcnow
    db, uid = get_service_client(), current_user["id"]

    if db.table("signup_attribution").select("user_id").eq("user_id", uid).limit(1).execute().data:
        return {"recorded": False, "reason": "already_recorded"}
    prof = db.table("profiles").select("created_at").eq("id", uid).limit(1).execute().data
    created = parse_ts(prof[0]["created_at"]) if prof else None
    if not created or utcnow() - created > timedelta(days=NEW_USER_DAYS):
        return {"recorded": False, "reason": "existing_user"}

    code = normalize_code(body.ref)
    if code and not _partner(code):
        code = None                                   # unknown code: ignore it, never trust the browser
    db.table("signup_attribution").upsert({
        "user_id": uid, "ref_code": code, "utm_source": clean(body.utm_source, 80),
        "utm_medium": clean(body.utm_medium, 80), "utm_campaign": clean(body.utm_campaign, 120),
        "referrer": clean(body.referrer, 300), "landing_path": clean(body.landing_path, 200),
    }, on_conflict="user_id", ignore_duplicates=True).execute()
    return {"recorded": True, "partner": code}


class RedeemBody(BaseModel):
    code: str
    market: Market = "IN"


@public_router.get("/version")
def redeem_version():
    """Open /attribution/version in a browser: if you see this JSON, the server is running the paid-only rule."""
    return {"redeem_rule": "paid-only-v2", "india": "verified PayU or Razorpay payment", "us_uk": "Paddle purchase"}


@public_router.post("/redeem")
def redeem(body: RedeemBody, current_user: dict = Depends(get_current_user)):
    """Bonus credits, once per user. The credits go to the market the user is looking at."""
    db, uid = get_service_client(), current_user["id"]
    code = normalize_code(body.code)
    partner = _partner(code)
    if not partner or not partner["is_active"] or partner["bonus_credits"] <= 0:
        raise HTTPException(status_code=404, detail="This code isn't valid.")
    bonus = int(partner["bonus_credits"])

    has_global = _has_paid_plan(db, uid, body.market)      # name kept: True = a paid plan exists, grant now
    # No US/UK plan yet: save the code now (applied=False); the credits are added automatically once they have a plan.
    try:
        db.table("coupon_redemptions").insert({"user_id": uid, "code": code, "market": body.market,
                                               "credits": bonus, "applied": has_global}).execute()
    except Exception:
        raise HTTPException(status_code=409, detail="You've already used a code on this account.")

    if has_global:
        try:
            _grant(uid, body.market, bonus, code)
        except Exception:
            db.table("coupon_redemptions").delete().eq("user_id", uid).execute()   # let them retry
            raise

    # NOTE: a redeemed code is recorded in coupon_redemptions only. It is NOT a signup, so signup_attribution is left alone.
    logger.info(f"[partners] coupon {code} redeemed by {uid} (+{bonus} {body.market}, applied={has_global})")
    if not has_global:
        return {"ok": True, "pending": True, "credits_added": 0,
                "message": f"Code saved! +{bonus} credits will be added automatically when you buy a plan."}
    return {"ok": True, "credits_added": bonus, "message": f"+{bonus} credits added."}


def _has_paid_plan(db, uid: str, market: str) -> bool:
    """Bonus credits are only for customers who really PAID. A plan set by hand in the admin panel does not count.
    India : a subscriptions row that Razorpay verified (active + a razorpay_payment_id).
    US/UK : a Paddle purchase in that market (global_credit_transactions action 'paddle_plan_purchase')."""
    try:
        if market == "IN":
            rows = (db.table("subscriptions").select("razorpay_payment_id,payu_txnid,status")
                    .eq("user_id", uid).eq("status", "active").limit(20).execute().data or [])
            paid = any(r.get("razorpay_payment_id") or r.get("payu_txnid") for r in rows)
            if not paid:                                        # PayU: a payment the backend verified
                paid = bool(db.table("payu_transactions").select("txnid").eq("user_id", uid)
                            .eq("status", "success").limit(1).execute().data)
            logger.info(f"[partners] paid-check v2 IN user={uid} verified_subscriptions={len(rows)} -> {paid}")
            return paid
        rows = (db.table("global_credit_transactions").select("action")
                .eq("user_id", uid).eq("marketplace", market).eq("action", "paddle_plan_purchase")
                .limit(1).execute().data or [])
        logger.info(f"[partners] paid-check v2 {market} user={uid} paddle_purchases={len(rows)} -> {bool(rows)}")
        return bool(rows)
    except Exception as e:
        logger.warning(f"[partners] paid-check failed for {uid} [{market}]: {e}")
        return False          # when unsure, do NOT give free credits


def _grant(uid: str, market: str, credits: int, code: str):
    if market == "IN":
        from services.billing.credit_manager import add_credits
        add_credits(uid, credits, "coupon_bonus", f"Code {code}: +{credits} credits", reference_id=code)
    else:
        from services.billing.global_credit_manager import add_global_credits
        add_global_credits(uid, credits, "coupon_bonus", f"Code {code}: +{credits} credits", reference_id=code)


@public_router.post("/apply-pending")
def apply_pending(current_user: dict = Depends(get_current_user)):
    """Called by the dashboard on load. Grants a saved US/UK code once the user has a plan. Safe to call often."""
    db, uid = get_service_client(), current_user["id"]
    row = db.table("coupon_redemptions").select("code,market,credits").eq("user_id", uid).eq("applied", False).limit(1).execute().data
    if not row:
        return {"applied": False}
    r = row[0]
    if not _has_paid_plan(db, uid, r["market"]):
        return {"applied": False, "waiting_for_plan": True}
    won = db.table("coupon_redemptions").update({"applied": True}).eq("user_id", uid).eq("applied", False).execute().data
    if not won:                                       # another tab already took it
        return {"applied": False}
    try:
        _grant(uid, r["market"], int(r["credits"]), r["code"])
    except Exception:
        db.table("coupon_redemptions").update({"applied": False}).eq("user_id", uid).execute()
        raise
    logger.info(f"[partners] pending coupon {r['code']} applied for {uid}")
    return {"applied": True, "credits_added": r["credits"]}


# ── admin endpoints ──────────────────────────────────────────────────────────
@admin_router.get("/", response_class=HTMLResponse, include_in_schema=False)
def partners_page():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "partners_panel.html")
    try:
        with open(path, "r", encoding="utf-8") as f:
            html = f.read()
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="partners_panel.html missing next to routes/partners.py")
    return HTMLResponse(html, headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"})


@admin_router.get("/data")
def partners_data(_: None = Depends(require_admin)):
    db = get_service_client()
    partners = _fetch_all("partners", "id,code,name,kind,contact,commission_pct,bonus_credits,is_active,notes,created_at")
    attrs = _fetch_all("signup_attribution", "user_id,ref_code,utm_source,utm_medium,utm_campaign,referrer,created_at")
    reds = _fetch_all("coupon_redemptions", "user_id,code,market,credits,applied,created_at")
    ids = list({x["user_id"] for x in attrs} | {x["user_id"] for x in reds})
    profiles, g_accounts = {}, {}
    for chunk in _chunks(ids, 150):
        for r in db.table("profiles").select("id,email,plan,created_at").in_("id", chunk).execute().data or []:
            profiles[r["id"]] = r
        for r in db.table("global_accounts").select("user_id,marketplace,plan").in_("user_id", chunk).execute().data or []:
            g_accounts[r["user_id"]] = r
    pay_times = {}
    def _note(uid, ts):
        if uid and ts and (uid not in pay_times or ts < pay_times[uid]):
            pay_times[uid] = ts
    for chunk in _chunks(ids, 150):
        try:
            for r in db.table("subscriptions").select("user_id,created_at,razorpay_payment_id,status").in_("user_id", chunk).execute().data or []:
                if r.get("razorpay_payment_id") and r.get("status") == "active":
                    _note(r["user_id"], r.get("created_at"))
        except Exception as e:
            logger.warning(f"[partners] could not read subscription dates: {e}")
        try:                                                    # India, PayU payments
            for r in db.table("payu_transactions").select("user_id,created_at,activated_at").in_("user_id", chunk).eq("status", "success").execute().data or []:
                _note(r["user_id"], r.get("activated_at") or r.get("created_at"))
        except Exception as e:
            logger.warning(f"[partners] could not read PayU payment dates: {e}")
        try:
            for r in db.table("global_credit_transactions").select("user_id,created_at").in_("user_id", chunk).eq("action", "paddle_plan_purchase").execute().data or []:
                _note(r["user_id"], r.get("created_at"))
        except Exception as e:
            logger.warning(f"[partners] could not read Paddle purchase dates: {e}")
    g_prices = {(r["marketplace"], r["plan"]): (r["monthly_price_cents"], r["currency"])
                for r in db.table("global_plan_pricing").select("marketplace,plan,monthly_price_cents,currency").execute().data or []}
    out = summarize(partners, attrs, profiles, g_accounts, g_prices, reds, pay_times)
    for p in out["partners"]:
        p["link"] = _link(p["code"])
    return out


class PartnerIn(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    kind: Kind
    code: Optional[str] = None
    contact: Optional[str] = Field(default=None, max_length=120)
    commission_pct: float = Field(default=0, ge=0, le=100)
    first_pct: Optional[float] = Field(default=None, ge=0, le=100)       # first payment, default 30 (env)
    recurring_pct: Optional[float] = Field(default=None, ge=0, le=100)   # every later payment, default 10 (env)
    bonus_credits: int = Field(default=0, ge=0, le=5000)
    notes: Optional[str] = Field(default=None, max_length=300)


@admin_router.post("/create")
def partner_create(body: PartnerIn, _: None = Depends(require_admin)):
    db = get_service_client()
    taken = {r["code"] for r in db.table("partners").select("code").execute().data or []}
    if body.code and body.code.strip():
        code = normalize_code(body.code)
        if not code:
            raise HTTPException(status_code=400, detail="Code must be 3-24 letters, numbers, - or _.")
        if code in taken:
            raise HTTPException(status_code=409, detail=f"{code} already exists.")
    else:
        code = make_code(body.kind, body.name, taken)
    row = {
        "code": code, "name": body.name.strip(), "kind": body.kind, "contact": clean(body.contact, 120),
        "commission_pct": body.commission_pct, "bonus_credits": body.bonus_credits, "notes": clean(body.notes, 300),
    }
    if body.first_pct is not None:
        row["first_pct"] = body.first_pct            # needs commission.sql (adds the two columns)
    if body.recurring_pct is not None:
        row["recurring_pct"] = body.recurring_pct
    db.table("partners").insert(row).execute()
    logger.info(f"[partners] created {code} ({body.kind})")
    return {"ok": True, "code": code, "link": _link(code), "message": f"Created {code}"}


class ToggleBody(BaseModel):
    code: str
    active: bool


@admin_router.post("/toggle")
def partner_toggle(body: ToggleBody, _: None = Depends(require_admin)):
    code = normalize_code(body.code)
    if not code or not _partner(code):
        raise HTTPException(status_code=404, detail="Partner not found.")
    get_service_client().table("partners").update({"is_active": body.active}).eq("code", code).execute()
    return {"ok": True, "message": f"{code} is now {'active' if body.active else 'off'}."}
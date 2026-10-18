"""
routes/partner_commission.py
------------------------------------------------------------------------------
NEW FILE (additive). Real commission ledger for partners / influencers.

  Rule:  first payment from a referred user -> FIRST_PCT (default 30%)
         every later payment from that user  -> RECURRING_PCT (default 10%)
         optional cap: COMMISSION_RECURRING_MONTHS (default 0 = no cap)

  GET  /admin/partners/commissions         monthly ledger + every referred user, per partner
  POST /admin/partners/commissions/payout  mark a month paid for a partner (numbers reset to 0 due)

A user belongs to ONE partner: whichever came first, their link signup or their code redemption.
Only payments made AFTER that moment count. Months are IST calendar months.

Optional env:   COMMISSION_FIRST_PCT, COMMISSION_RECURRING_PCT, COMMISSION_RECURRING_MONTHS
Optional columns on partners: first_pct, recurring_pct (per-partner override)  -> see commission.sql
"""
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from config.database import get_service_client
from logs.logger import get_logger
from routes.admin import require_admin
from routes.partners import (INDIA_MONTHLY_INR, _chunks, _fetch_all, _ts, normalize_code)

logger = get_logger(__name__)
router = APIRouter(prefix="/admin/partners/commissions", tags=["admin-partners"])

IST = timezone(timedelta(hours=5, minutes=30))


def _num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


DEFAULTS = {
    "first_pct": _num("COMMISSION_FIRST_PCT", 30),
    "recurring_pct": _num("COMMISSION_RECURRING_PCT", 10),
    "recurring_months": int(_num("COMMISSION_RECURRING_MONTHS", 0)),   # 0 = every month the user pays
}


def month_key(ts: datetime) -> str:
    return ts.astimezone(IST).strftime("%Y-%m")


def _add(d: dict, cur: str, amt: float):
    d[cur] = round(d.get(cur, 0) + amt, 2)


def _sub(a: dict, b: dict) -> dict:
    out = {}
    for cur in set(a) | set(b):
        v = round(a.get(cur, 0) - b.get(cur, 0), 2)
        if v:
            out[cur] = v
    return out


# ── PURE: the whole ledger ───────────────────────────────────────────────────
def build_ledger(partners, attrs, reds, profiles, payments, payouts, now=None, defaults=None):
    """
    partners : [{"code","name","first_pct"?,"recurring_pct"?,"created_at"}]
    attrs    : signup_attribution rows           (link signups)
    reds     : coupon_redemptions rows           (typed code)
    profiles : {uid: {"email","plan","created_at"}}
    payments : [{"user_id","paid_at","amount","currency","ref"}]   real payments, one per charge
    payouts  : [{"code","month","currency","amount"}]             already paid to partners
    """
    now = now or datetime.now(timezone.utc)
    defaults = defaults or DEFAULTS
    cur_month = month_key(now)
    by_code = {p["code"]: p for p in partners}
    created = {p["code"]: _ts(p.get("created_at")) for p in partners}

    # 1) who belongs to which partner (earliest touch wins)
    member = {}   # uid -> {"code","via","since"}
    def claim(uid, code, via, since):
        if code not in by_code or not since:
            return
        cur = member.get(uid)
        if cur is None or since < cur["since"]:
            member[uid] = {"code": code, "via": via, "since": since}
    for a in attrs:
        if not a.get("ref_code") or a.get("utm_source") == "coupon":
            continue
        made = _ts((profiles.get(a["user_id"]) or {}).get("created_at"))
        since_p = created.get(a["ref_code"])
        if made and since_p and made < since_p:            # account older than the partner cannot have used the link
            continue
        claim(a["user_id"], a["ref_code"], "link", _ts(a.get("created_at")))
    for r in reds:
        claim(r["user_id"], r["code"], "code", _ts(r.get("created_at")))

    # 2) walk each referred user's payments in order
    pays = defaultdict(list)
    seen = set()
    for p in payments:
        key = p.get("ref") or (p["user_id"], p.get("paid_at"))
        if key in seen or not p.get("amount"):
            continue
        seen.add(key)
        t = _ts(p.get("paid_at"))
        if t:
            pays[p["user_id"]].append({**p, "t": t})

    paid_out = defaultdict(dict)                              # (code, month) -> {cur: amount}
    for po in payouts:
        _add(paid_out[(po["code"], po["month"])], po["currency"], float(po["amount"]))

    out = {}
    for code, p in by_code.items():
        out[code] = {"code": code, "name": p.get("name"),
                     "first_pct": float(p.get("first_pct") if p.get("first_pct") is not None else defaults["first_pct"]),
                     "recurring_pct": float(p.get("recurring_pct") if p.get("recurring_pct") is not None else defaults["recurring_pct"]),
                     "months": defaultdict(lambda: {"earned": {}, "payments": 0, "users": set()}),
                     "users": [], "lifetime": {}}

    for uid, m in member.items():
        P = out[m["code"]]
        mine = sorted((x for x in pays.get(uid, []) if x["t"] >= m["since"]), key=lambda x: x["t"])
        prof = profiles.get(uid) or {}
        row = {"email": prof.get("email"), "via": m["via"], "since": m["since"].isoformat(),
               "plan": prof.get("plan") if prof.get("plan") != "starter" else None,
               "payments": 0, "first_paid_at": None, "last_paid_at": None,
               "this_month": {}, "lifetime": {}, "next_pct": P["first_pct"], "capped": False}
        for i, x in enumerate(mine):
            if i == 0:
                pct = P["first_pct"]
            elif defaults["recurring_months"] and i > defaults["recurring_months"]:
                pct, row["capped"] = 0.0, True
            else:
                pct = P["recurring_pct"]
            com = x["amount"] * pct / 100
            mk = month_key(x["t"])
            M = P["months"][mk]
            _add(M["earned"], x["currency"], com)
            M["payments"] += 1
            M["users"].add(uid)
            _add(row["lifetime"], x["currency"], com)
            _add(P["lifetime"], x["currency"], com)
            if mk == cur_month:
                _add(row["this_month"], x["currency"], com)
            row["payments"] += 1
            row["first_paid_at"] = row["first_paid_at"] or x["t"].isoformat()
            row["last_paid_at"] = x["t"].isoformat()
        row["next_pct"] = P["first_pct"] if not mine else (0.0 if row["capped"] else P["recurring_pct"])
        P["users"].append(row)

    result = []
    for code, P in out.items():
        months = []
        for mk in sorted(set(P["months"]) | {k[1] for k in paid_out if k[0] == code} | {cur_month}, reverse=True):
            M = P["months"].get(mk)
            earned = M["earned"] if M else {}
            paid = paid_out.get((code, mk), {})
            months.append({"month": mk, "earned": earned, "paid": paid, "due": _sub(earned, paid),
                           "payments": M["payments"] if M else 0, "paying_users": len(M["users"]) if M else 0})
        due_all = {}
        for M in months:
            for cur, v in M["due"].items():
                _add(due_all, cur, v)
        cm = next(m for m in months if m["month"] == cur_month)
        P["users"].sort(key=lambda u: (u["payments"], u["since"]), reverse=True)
        result.append({"code": code, "name": P["name"], "first_pct": P["first_pct"], "recurring_pct": P["recurring_pct"],
                       "this_month": cm, "months": months, "due_all": due_all, "lifetime_earned": P["lifetime"],
                       "referred": len(P["users"]), "paying": sum(1 for u in P["users"] if u["payments"]),
                       "users": P["users"]})
    result.sort(key=lambda r: (sum(r["due_all"].values()), r["referred"]), reverse=True)
    return {"month": cur_month, "rules": {"first_pct": defaults["first_pct"], "recurring_pct": defaults["recurring_pct"],
                                           "recurring_months": defaults["recurring_months"]}, "partners": result}


# ── data: real payments from your tables ─────────────────────────────────────
PADDLE_ACTIONS = ["paddle_plan_purchase", "paddle_plan_renewal", "paddle_renewal"]


def _load_payments(db, ids, profiles, g_accounts, g_prices):
    out = []
    for chunk in _chunks(ids, 150):
        try:   # India: Razorpay subscriptions
            for r in db.table("subscriptions").select("*").in_("user_id", chunk).execute().data or []:
                if not r.get("razorpay_payment_id") or r.get("status") not in ("active", "paid", "completed", "captured", None):
                    continue
                plan = r.get("plan") or (profiles.get(r["user_id"]) or {}).get("plan")
                price = INDIA_MONTHLY_INR.get(plan)
                if price:
                    out.append({"user_id": r["user_id"], "paid_at": r.get("created_at"), "amount": price,
                                "currency": "INR", "ref": "rzp:" + str(r["razorpay_payment_id"])})
        except Exception as e:
            logger.warning(f"[commission] subscriptions read failed: {e}")
        try:   # US / UK: Paddle
            for r in (db.table("global_credit_transactions").select("*").in_("user_id", chunk)
                      .in_("action", PADDLE_ACTIONS).execute().data or []):
                g = g_accounts.get(r["user_id"])
                if not g:
                    continue
                cents, cur = g_prices.get((g["marketplace"], g["plan"]), (0, "USD"))
                if cents:
                    out.append({"user_id": r["user_id"], "paid_at": r.get("created_at"), "amount": cents / 100,
                                "currency": cur, "ref": "pad:" + str(r.get("id") or r.get("reference_id") or r.get("created_at"))})
        except Exception as e:
            logger.warning(f"[commission] Paddle read failed: {e}")
    return out


@router.get("")
def commissions(_: None = Depends(require_admin)):
    db = get_service_client()
    try:
        partners = _fetch_all("partners", "code,name,created_at,first_pct,recurring_pct")
    except Exception:                                   # per-partner columns not added yet
        partners = _fetch_all("partners", "code,name,created_at")
    attrs = _fetch_all("signup_attribution", "user_id,ref_code,utm_source,created_at")
    reds = _fetch_all("coupon_redemptions", "user_id,code,created_at")
    ids = list({x["user_id"] for x in attrs if x.get("ref_code")} | {x["user_id"] for x in reds})
    profiles, g_accounts = {}, {}
    for chunk in _chunks(ids, 150):
        for r in db.table("profiles").select("id,email,plan,created_at").in_("id", chunk).execute().data or []:
            profiles[r["id"]] = r
        for r in db.table("global_accounts").select("user_id,marketplace,plan").in_("user_id", chunk).execute().data or []:
            g_accounts[r["user_id"]] = r
    g_prices = {(r["marketplace"], r["plan"]): (r["monthly_price_cents"], r["currency"])
                for r in db.table("global_plan_pricing").select("marketplace,plan,monthly_price_cents,currency").execute().data or []}
    payments = _load_payments(db, ids, profiles, g_accounts, g_prices)
    try:
        payouts = _fetch_all("partner_payouts", "code,month,currency,amount")
    except Exception:
        payouts = []
    return build_ledger(partners, attrs, reds, profiles, payments, payouts)


class PayoutBody(BaseModel):
    code: str
    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    note: Optional[str] = Field(default=None, max_length=200)


@router.post("/payout")
def payout(body: PayoutBody, _: None = Depends(require_admin)):
    code = normalize_code(body.code)
    if not code:
        raise HTTPException(status_code=400, detail="Bad partner code.")
    ledger = commissions(None)
    P = next((p for p in ledger["partners"] if p["code"] == code), None)
    M = next((m for m in (P or {}).get("months", []) if m["month"] == body.month), None)
    if not M or not M["due"]:
        raise HTTPException(status_code=409, detail="Nothing due for that month.")
    db = get_service_client()
    for cur, amt in M["due"].items():
        if amt > 0:
            db.table("partner_payouts").insert({"code": code, "month": body.month, "currency": cur,
                                                "amount": amt, "note": body.note}).execute()
    logger.info(f"[commission] paid {code} {body.month}: {M['due']}")
    return {"ok": True, "paid": M["due"]}
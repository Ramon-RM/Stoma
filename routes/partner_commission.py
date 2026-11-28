"""
routes/partner_commission.py
------------------------------------------------------------------------------
Real commission ledger for partners / influencers.

  Rule:  first payment from a referred user -> FIRST_PCT (default 30%)
         every later payment from that user  -> RECURRING_PCT (default 10%)
         optional cap: COMMISSION_RECURRING_MONTHS (default 0 = no cap)

  GET  /admin/partners/commissions         monthly ledger + every referred user, per partner
  (the same ledger now also has per-month signups / code uses / new-vs-repeat payments / cohorts,
   which the creator dashboard uses; PayU payments are counted)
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
from routes.partners import (_chunks, _fetch_all, _ts, normalize_code)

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
def _mask_email(e) -> str:
    """rahul.sharma@gmail.com -> ra***@gmail.com  (what a partner is allowed to see)."""
    e = str(e or "")
    if "@" not in e:
        return "—"
    name, host = e.split("@", 1)
    return name[:2] + "***@" + host


def _fill_months(keys, last):
    """Every month from the earliest key to `last`, newest first, with no gaps."""
    keys = sorted(k for k in keys if k)
    if not keys:
        return [last]
    y, m = map(int, keys[0].split("-"))
    ly, lm = map(int, last.split("-"))
    out = []
    while (y, m) <= (ly, lm):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out[::-1]


def build_ledger(partners, attrs, reds, profiles, payments, payouts, now=None, defaults=None):
    """
    partners : [{"code","name","first_pct"?,"recurring_pct"?,"created_at"}]
    attrs    : signup_attribution rows           (link signups)
    reds     : coupon_redemptions rows           (typed code)
    profiles : {uid: {"email","plan","created_at"}}
    payments : [{"user_id","paid_at","amount","currency","ref"}]   real payments, one per charge
    payouts  : [{"code","month","currency","amount"}]             already paid to partners

    Per partner it returns (old keys unchanged, new keys added):
      months  : earned / paid / due per month                          (as before)
      monthly : per month -> link_signups, code_uses, payments, first_payments, repeat_payments,
                payments_from_joiners_this_month, payments_from_earlier_months, paying_users, revenue, earned, paid, due
      cohorts : per join month -> how many joined and what they paid in each later month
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
    link_by_month = defaultdict(lambda: defaultdict(int))     # code -> month -> real link signups
    code_by_month = defaultdict(lambda: defaultdict(int))     # code -> month -> code uses
    for a in attrs:
        if not a.get("ref_code") or a.get("utm_source") == "coupon":
            continue
        made = _ts((profiles.get(a["user_id"]) or {}).get("created_at"))
        since_p = created.get(a["ref_code"])
        if made and since_p and made < since_p:            # account older than the partner cannot have used the link
            continue
        t = _ts(a.get("created_at"))
        if t and a["ref_code"] in by_code:
            link_by_month[a["ref_code"]][month_key(t)] += 1
        claim(a["user_id"], a["ref_code"], "link", t)
    for r in reds:
        t = _ts(r.get("created_at"))
        if t and r["code"] in by_code:
            code_by_month[r["code"]][month_key(t)] += 1
        claim(r["user_id"], r["code"], "code", t)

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

    def new_month():
        return {"earned": {}, "payments": 0, "users": set(), "revenue": {}, "first": 0, "repeat": 0,
                "from_this": 0, "from_earlier": 0}

    out = {}
    for code, p in by_code.items():
        out[code] = {"code": code, "name": p.get("name"),
                     "first_pct": float(p.get("first_pct") if p.get("first_pct") is not None else defaults["first_pct"]),
                     "recurring_pct": float(p.get("recurring_pct") if p.get("recurring_pct") is not None else defaults["recurring_pct"]),
                     "months": defaultdict(new_month),
                     "cohorts": defaultdict(lambda: {"link": 0, "code": 0, "payers": set(), "by_month": {}}),
                     "users": [], "lifetime": {}}

    for uid, m in member.items():
        P = out[m["code"]]
        jm = month_key(m["since"])
        C = P["cohorts"][jm]
        C["link" if m["via"] == "link" else "code"] += 1
        mine = sorted((x for x in pays.get(uid, []) if x["t"] >= m["since"]), key=lambda x: x["t"])
        prof = profiles.get(uid) or {}
        row = {"email": prof.get("email"), "via": m["via"], "since": m["since"].isoformat(), "joined_month": jm,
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
            _add(M["revenue"], x["currency"], x["amount"])
            M["payments"] += 1
            M["users"].add(uid)
            M["first" if i == 0 else "repeat"] += 1
            M["from_this" if mk == jm else "from_earlier"] += 1
            C["payers"].add(uid)
            CM = C["by_month"].setdefault(mk, {"payments": 0, "earned": {}})
            CM["payments"] += 1
            _add(CM["earned"], x["currency"], com)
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
        paid_months = {k[1] for k in paid_out if k[0] == code}
        all_keys = (set(P["months"]) | paid_months | set(link_by_month[code]) | set(code_by_month[code])
                    | set(P["cohorts"]) | {cur_month})
        months, monthly = [], []
        for mk in _fill_months(all_keys, cur_month):
            M = P["months"].get(mk)
            earned = M["earned"] if M else {}
            paid = paid_out.get((code, mk), {})
            due = _sub(earned, paid)
            months.append({"month": mk, "earned": earned, "paid": paid, "due": due,
                           "payments": M["payments"] if M else 0, "paying_users": len(M["users"]) if M else 0})
            monthly.append({"month": mk,
                            "link_signups": link_by_month[code].get(mk, 0),
                            "code_uses": code_by_month[code].get(mk, 0),
                            "payments": M["payments"] if M else 0,
                            "first_payments": M["first"] if M else 0,
                            "repeat_payments": M["repeat"] if M else 0,
                            "from_joiners_this_month": M["from_this"] if M else 0,
                            "from_earlier_months": M["from_earlier"] if M else 0,
                            "paying_users": len(M["users"]) if M else 0,
                            "revenue": M["revenue"] if M else {},
                            "earned": earned, "paid": paid, "due": due})
        cohorts = [{"month": mk, "joined": c["link"] + c["code"], "via_link": c["link"], "via_code": c["code"],
                    "paying_users": len(c["payers"]), "by_month": c["by_month"]}
                   for mk, c in sorted(P["cohorts"].items(), reverse=True)]
        due_all = {}
        for M in months:
            for cur, v in M["due"].items():
                _add(due_all, cur, v)
        cm = next(m for m in months if m["month"] == cur_month)
        P["users"].sort(key=lambda u: (u["payments"], u["since"]), reverse=True)
        result.append({"code": code, "name": P["name"], "first_pct": P["first_pct"], "recurring_pct": P["recurring_pct"],
                       "this_month": cm, "months": months, "monthly": monthly, "cohorts": cohorts,
                       "due_all": due_all, "lifetime_earned": P["lifetime"],
                       "referred": len(P["users"]), "paying": sum(1 for u in P["users"] if u["payments"]),
                       "users": P["users"]})
    result.sort(key=lambda r: (sum(r["due_all"].values()), r["referred"]), reverse=True)
    return {"month": cur_month, "rules": {"first_pct": defaults["first_pct"], "recurring_pct": defaults["recurring_pct"],
                                           "recurring_months": defaults["recurring_months"]}, "partners": result}


# ── data: real payments from your tables ─────────────────────────────────────
# What each plan costs in India when a payment row has no amount of its own (matches constants.py / billing page).
INDIA_FALLBACK_INR = {"starter": 499, "growth": 799, "pro": 1299, "scale": 7599}
PADDLE_ACTIONS = ["paddle_plan_purchase", "paddle_plan_renewal", "paddle_renewal"]


def _load_payments(db, ids, profiles, g_accounts, g_prices):
    out = []
    for chunk in _chunks(ids, 150):
        try:   # India: PayU (one row per real payment, amount is exact)
            for r in (db.table("payu_transactions").select("txnid,user_id,amount_inr,status,created_at,activated_at")
                      .in_("user_id", chunk).eq("status", "success").execute().data or []):
                if r.get("amount_inr"):
                    out.append({"user_id": r["user_id"], "paid_at": r.get("activated_at") or r.get("created_at"),
                                "amount": float(r["amount_inr"]), "currency": "INR", "ref": "payu:" + str(r["txnid"])})
        except Exception as e:
            logger.warning(f"[commission] payu_transactions read failed (run payu_setup.sql?): {e}")
        try:   # India: older Razorpay subscriptions (PayU rows in this table are skipped, they are counted above)
            for r in db.table("subscriptions").select("*").in_("user_id", chunk).execute().data or []:
                if not r.get("razorpay_payment_id") or r.get("status") not in ("active", "paid", "completed", "captured", None):
                    continue
                plan = r.get("plan") or (profiles.get(r["user_id"]) or {}).get("plan")
                price = r.get("amount_inr") or INDIA_FALLBACK_INR.get(plan)
                if price:
                    out.append({"user_id": r["user_id"], "paid_at": r.get("created_at"), "amount": float(price),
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


def load_ledger():
    """The whole ledger from the database. Used by the admin page, the payout button and the creator portal."""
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


@router.get("")
def commissions(_: None = Depends(require_admin)):
    return load_ledger()


class PayoutBody(BaseModel):
    code: str
    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    note: Optional[str] = Field(default=None, max_length=200)


@router.post("/payout")
def payout(body: PayoutBody, _: None = Depends(require_admin)):
    code = normalize_code(body.code)
    if not code:
        raise HTTPException(status_code=400, detail="Bad partner code.")
    ledger = load_ledger()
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
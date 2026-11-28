"""
routes/partner_portal.py
------------------------------------------------------------------------------
Creator (partner) dashboard.

  GET  /partner/                          the creator page (partner_portal.html, same folder)
  POST /partner/api/login                 {code, password}  -> token (12 h). Partner tokens can ONLY open /partner/api/me
  GET  /partner/api/me                    that partner's own monthly numbers (customer emails are masked)

ADMIN (admin token, same as the admin panel; no partner password needed)
  GET  /admin/partners/portal/{code}      the same dashboard for any partner, with full emails + revenue
  POST /admin/partners/portal/password    {code, password?}  set / reset a creator password (blank = generate one)
  POST /admin/partners/portal/access      {code, enabled}    switch a creator's dashboard login on / off

A partner only ever sees rows that belong to their own code. The password is stored hashed (PBKDF2-SHA256).
Changing the password signs out every old session of that partner.
Needs the new table from partner_portal_setup.sql (partner_portal_auth). Nothing existing is changed.
"""
import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from pydantic import BaseModel, Field

from config.database import get_service_client
from config.settings import settings
from logs.logger import get_logger
from routes.admin import require_admin
from routes.partner_commission import _mask_email, load_ledger
from routes.partners import _link, normalize_code

logger = get_logger(__name__)
router = APIRouter(tags=["partner-portal"])
bearer = HTTPBearer(auto_error=False)

PARTNER_TOKEN_HOURS = 12
PBKDF2_ROUNDS = 200_000
CACHE_SECONDS = 60

_fails: dict = {}                     # "ip:1.2.3.4" / "code:YT-X" -> [timestamps]   (in-memory brute-force guard)
_cache: dict = {"t": 0.0, "v": None}  # the ledger is heavy to build; partners can use a 60 s old copy


# ── passwords ────────────────────────────────────────────────────────────────
def hash_password(pw: str, salt: Optional[bytes] = None) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2${PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: Optional[str]) -> bool:
    try:
        _, rounds, salt, want = (stored or "").split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(dk.hex(), want)
    except Exception:
        hashlib.pbkdf2_hmac("sha256", pw.encode(), b"x" * 16, PBKDF2_ROUNDS)   # same time cost when there is no password
        return False


def _stamp(stored: str) -> str:
    """Short fingerprint of the stored hash: a new password changes it, which kills old tokens."""
    return (stored or "")[-12:]


def _blocked(keys) -> bool:
    now = time.time()
    for k, limit in keys:
        recent = [t for t in _fails.get(k, []) if now - t < 900]
        _fails[k] = recent
        if len(recent) >= limit:
            return True
    return False


def _fail(keys):
    now = time.time()
    for k, _ in keys:
        _fails.setdefault(k, []).append(now)


# ── data ─────────────────────────────────────────────────────────────────────
def _row(code: str) -> Optional[dict]:
    """The partner plus their dashboard login (kept in its own table, partner_portal_auth)."""
    db = get_service_client()
    r = db.table("partners").select("code,name,kind,is_active,bonus_credits").eq("code", code).limit(1).execute().data
    if not r:
        return None
    row = dict(r[0])
    try:
        a = db.table("partner_portal_auth").select("password_hash,enabled").eq("code", code).limit(1).execute().data
    except Exception as e:
        logger.error(f"[partner-portal] partner_portal_auth missing? run partner_portal_setup.sql: {e}")
        a = []
    row["portal_password_hash"] = a[0]["password_hash"] if a else None
    row["portal_enabled"] = bool(a[0]["enabled"]) if a else False
    return row


def _ledger(fresh: bool = False) -> dict:
    if not fresh and _cache["v"] is not None and time.time() - _cache["t"] < CACHE_SECONDS:
        return _cache["v"]
    v = load_ledger()
    _cache.update(t=time.time(), v=v)
    return v


def partner_view(code: str, admin: bool) -> dict:
    """Everything one partner's page shows. admin=True keeps full emails and gross revenue."""
    led = _ledger(fresh=admin)
    P = next((p for p in led["partners"] if p["code"] == code), None)
    if not P:
        raise HTTPException(status_code=404, detail="Partner not found.")
    row = _row(code) or {}
    monthly = []
    for m in P["monthly"]:
        m = dict(m)
        if not admin:
            m.pop("revenue", None)               # what customers paid in total is not shown to the creator
        monthly.append(m)
    customers = []
    for u in P["users"]:
        customers.append({"email": u["email"] if admin else _mask_email(u["email"]), "via": u["via"],
                          "joined_month": u["joined_month"], "since": (u["since"] or "")[:10], "plan": u["plan"],
                          "payments": u["payments"], "first_paid_at": (u["first_paid_at"] or "")[:10] or None,
                          "last_paid_at": (u["last_paid_at"] or "")[:10] or None, "lifetime": u["lifetime"],
                          "next_pct": u["next_pct"], "capped": u["capped"]})
    return {
        "admin": admin, "month": led["month"], "rules": led["rules"],
        "partner": {"code": code, "name": P["name"], "link": _link(code), "first_pct": P["first_pct"],
                    "recurring_pct": P["recurring_pct"], "bonus_credits": int(row.get("bonus_credits") or 0),
                    "active": bool(row.get("is_active", True)), "portal_enabled": bool(row.get("portal_enabled")),
                    "has_password": bool(row.get("portal_password_hash"))},
        "totals": {"link_signups": sum(m["link_signups"] for m in monthly), "code_uses": sum(m["code_uses"] for m in monthly),
                   "referred": P["referred"], "paying": P["paying"], "lifetime_earned": P["lifetime_earned"],
                   "due_all": P["due_all"], "this_month": P["this_month"]},
        "monthly": monthly, "cohorts": P["cohorts"], "customers": customers,
    }


# ── creator login ────────────────────────────────────────────────────────────
class LoginBody(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=200)


@router.post("/partner/api/login")
def partner_login(body: LoginBody, request: Request):
    ip = request.client.host if request.client else "unknown"
    code = normalize_code(body.code)
    keys = [("ip:" + ip, 5), ("code:" + (code or "-"), 20)]
    if _blocked(keys):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in 15 minutes.")
    try:
        row = _row(code) if code else None
    except Exception as e:
        logger.error(f"[partner-portal] login lookup failed (run partner_portal_setup.sql?): {e}")
        raise HTTPException(status_code=503, detail="Dashboard is not ready yet.")
    ok = verify_password(body.password, (row or {}).get("portal_password_hash"))
    if not (row and ok and row.get("portal_enabled")):
        _fail(keys)
        logger.warning(f"[partner-portal] failed login code={code} ip={ip}")
        raise HTTPException(status_code=401, detail="Wrong code or password.")
    _fails.pop("ip:" + ip, None)
    exp = datetime.now(timezone.utc) + timedelta(hours=PARTNER_TOKEN_HOURS)
    token = jwt.encode({"type": "partner", "sub": code, "h": _stamp(row["portal_password_hash"]), "exp": exp},
                       settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    try:
        get_service_client().table("partner_portal_auth").update(
            {"last_login": datetime.now(timezone.utc).isoformat()}).eq("code", code).execute()
    except Exception:
        pass
    logger.info(f"[partner-portal] login ok code={code}")
    return {"token": token, "expires_in_hours": PARTNER_TOKEN_HOURS, "code": code}


def require_partner(credentials: HTTPAuthorizationCredentials = Depends(bearer)) -> str:
    """Returns the partner code from a valid creator token. User tokens and admin tokens are rejected."""
    if not credentials:
        raise HTTPException(status_code=401, detail="Please sign in.")
    try:
        p = jwt.decode(credentials.credentials, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")
    if p.get("type") != "partner" or not p.get("sub"):
        raise HTTPException(status_code=401, detail="Please sign in.")
    row = _row(p["sub"])
    if not row or not row.get("portal_enabled") or p.get("h") != _stamp(row.get("portal_password_hash")):
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")
    return p["sub"]


@router.get("/partner/api/me")
def partner_me(code: str = Depends(require_partner)):
    return partner_view(code, admin=False)


# ── pages ────────────────────────────────────────────────────────────────────
@router.get("/partner/", response_class=HTMLResponse, include_in_schema=False)
def partner_page():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "partner_portal.html")
    try:
        with open(path, "r", encoding="utf-8") as f:
            html = f.read()
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="partner_portal.html missing next to routes/partner_portal.py")
    return HTMLResponse(html, headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"})


# ── admin ────────────────────────────────────────────────────────────────────
@router.get("/admin/partners/portal/{code}")
def admin_view(code: str, _: None = Depends(require_admin)):
    c = normalize_code(code)
    if not c or not _row(c):
        raise HTTPException(status_code=404, detail="Partner not found.")
    return partner_view(c, admin=True)


class PasswordBody(BaseModel):
    code: str
    password: Optional[str] = Field(default=None, max_length=100)


@router.post("/admin/partners/portal/password")
def admin_set_password(body: PasswordBody, _: None = Depends(require_admin)):
    code = normalize_code(body.code)
    if not code or not _row(code):
        raise HTTPException(status_code=404, detail="Partner not found.")
    pw = (body.password or "").strip()
    if pw and len(pw) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
    generated = not pw
    pw = pw or secrets.token_urlsafe(9)
    try:
        get_service_client().table("partner_portal_auth").upsert(
            {"code": code, "password_hash": hash_password(pw), "enabled": True,
             "updated_at": datetime.now(timezone.utc).isoformat()}, on_conflict="code").execute()
    except Exception as e:
        logger.error(f"[partner-portal] could not save password: {e}")
        raise HTTPException(status_code=500, detail="Could not save. Run partner_portal_setup.sql in Supabase first.")
    logger.info(f"[partner-portal] password {'generated' if generated else 'set'} for {code}")
    base = (os.getenv("BACKEND_URL") or os.getenv("PAYU_BACKEND_URL") or "https://stoma.onrender.com").rstrip("/")
    return {"ok": True, "code": code, "password": pw, "generated": generated, "login_url": f"{base}/partner/"}


class AccessBody(BaseModel):
    code: str
    enabled: bool


@router.post("/admin/partners/portal/access")
def admin_access(body: AccessBody, _: None = Depends(require_admin)):
    code = normalize_code(body.code)
    if not code or not _row(code):
        raise HTTPException(status_code=404, detail="Partner not found.")
    if not get_service_client().table("partner_portal_auth").update({"enabled": body.enabled}).eq("code", code).execute().data:
        raise HTTPException(status_code=409, detail="This partner has no password yet. Set one first.")
    return {"ok": True, "message": f"{code} dashboard login is now {'on' if body.enabled else 'off'}."}
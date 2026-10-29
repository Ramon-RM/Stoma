"""
routes/analytics.py
------------------------------------------------------------------------------
NEW FILE (additive). First-party visitor analytics for the landing page.

PUBLIC
  POST /analytics/collect       the frontend beacon. Never fails the page: always answers 204.

ADMIN (same admin token as /admin)
  GET  /admin/analytics/        the dashboard page (analytics_panel.html)
  GET  /admin/analytics/data    ?days=7  visitors, funnel, sources, devices, countries, daily chart

Stores: random visitor id, page, button label, scroll %, seconds on page, UTM / partner code,
referrer host, device, browser time zone. No IP address, no cookie, nothing personal.
"""
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse

from config.database import get_service_client
from logs.logger import get_logger
from routes.admin import require_admin

logger = get_logger(__name__)
public_router = APIRouter(prefix="/analytics", tags=["analytics"])
admin_router = APIRouter(prefix="/admin/analytics", tags=["admin-analytics"])

TYPES = {"view", "scroll", "click", "leave", "signup_open", "signup_done"}
BOT_RE = re.compile(r"bot|crawl|spider|slurp|headless|lighthouse|preview|facebookexternalhit|whatsapp|telegram|curl|wget|python|monitor|uptime", re.I)
MAX_BODY = 2048
_hits: dict[str, list[float]] = {}          # per-visitor flood guard (in memory)

TZ_COUNTRY = {
    "Asia/Calcutta": "India", "Asia/Kolkata": "India", "Europe/London": "UK", "Europe/Belfast": "UK",
    "Asia/Dubai": "UAE", "Asia/Karachi": "Pakistan", "Asia/Dhaka": "Bangladesh", "Asia/Kathmandu": "Nepal",
    "Asia/Colombo": "Sri Lanka", "Asia/Singapore": "Singapore", "Australia/Sydney": "Australia", "Australia/Melbourne": "Australia",
    "America/Toronto": "Canada", "America/Vancouver": "Canada", "Africa/Lagos": "Nigeria",
}


def country_of(tz: Optional[str]) -> str:
    if not tz:
        return "Unknown"
    if tz in TZ_COUNTRY:
        return TZ_COUNTRY[tz]
    if tz.startswith("America/") or tz.startswith("US/"):
        return "USA / Americas"
    if tz.startswith("Europe/"):
        return "Europe"
    return tz.split("/")[0]


def _clip(v, n=80) -> Optional[str]:
    if v is None:
        return None
    v = str(v).strip()[:n]
    return v or None


def clean_event(raw: dict) -> Optional[dict]:
    """Validate and shrink an incoming beacon. None = drop it."""
    if not isinstance(raw, dict):
        return None
    t = raw.get("type")
    vid = _clip(raw.get("vid"), 40)
    if t not in TYPES or not vid or not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", vid):
        return None
    depth = raw.get("depth")
    try:
        depth = max(0, min(int(depth), 3600)) if depth is not None else None
    except (TypeError, ValueError):
        depth = None
    return {
        "vid": vid, "sid": _clip(raw.get("sid"), 40), "type": t, "path": _clip(raw.get("path"), 120), "label": _clip(raw.get("label"), 60),
        "depth": depth, "ref_code": _clip(raw.get("ref"), 30), "utm_source": _clip(raw.get("us"), 60), "utm_medium": _clip(raw.get("um"), 60),
        "utm_campaign": _clip(raw.get("uc"), 80), "referrer": _clip(raw.get("rf"), 80),
        "device": raw.get("dv") if raw.get("dv") in ("mobile", "desktop") else None, "tz": _clip(raw.get("tz"), 40), "in_app": _clip(raw.get("ia"), 20),
    }


def flooded(vid: str, now: Optional[float] = None) -> bool:
    now = now or time.time()
    arr = [x for x in _hits.get(vid, []) if now - x < 3600]
    arr.append(now)
    _hits[vid] = arr
    if len(_hits) > 20000:
        _hits.clear()
    return len(arr) > 120


@public_router.post("/collect", status_code=204)
async def collect(request: Request):
    try:
        if BOT_RE.search(request.headers.get("user-agent", "")):
            return Response(status_code=204)
        body = await request.body()
        if len(body) > MAX_BODY:
            return Response(status_code=204)
        ev = clean_event(json.loads(body or b"{}"))
        if ev and not flooded(ev["vid"]):
            get_service_client().table("site_events").insert(ev).execute()
    except Exception as e:                       # analytics must never break anything
        logger.warning(f"analytics collect failed: {e}")
    return Response(status_code=204)


# ── pure summary (unit-tested) ───────────────────────────────────────────────
def source_of(e: dict) -> str:
    """Where did this visitor come from? partner code > utm_source > in-app browser > referrer host > direct."""
    if e.get("ref_code"):
        return "partner:" + e["ref_code"].upper()
    if e.get("utm_source"):
        return e["utm_source"].lower()
    if e.get("in_app"):
        return e["in_app"].lower() + " (in-app)"
    rf = (e.get("referrer") or "").lower().replace("www.", "")
    if rf and "sellsi" not in rf:
        for key, name in (("instagram", "instagram"), ("l.instagram", "instagram"), ("facebook", "facebook"), ("t.co", "x / twitter"), ("twitter", "x / twitter"),
                          ("linkedin", "linkedin"), ("youtube", "youtube"), ("google", "google"), ("reddit", "reddit"), ("whatsapp", "whatsapp")):
            if key in rf:
                return name
        return rf
    return "direct"


def summarize(events: list[dict], now: datetime, days: int, accounts_created: Optional[int] = None) -> dict:
    by_v: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        by_v[e["vid"]].append(e)

    def has(evs, t, pred=None):
        return any(x["type"] == t and (pred is None or pred(x)) for x in evs)

    visitors = {v: evs for v, evs in by_v.items() if has(evs, "view", lambda x: (x.get("path") or "/") == "/")}
    clicked = {v for v, evs in visitors.items() if has(evs, "click")}
    pricing = {v for v, evs in by_v.items() if has(evs, "view", lambda x: (x.get("path") or "").startswith("/pricing"))}
    opened = {v for v, evs in by_v.items() if has(evs, "signup_open") or has(evs, "view", lambda x: (x.get("path") or "").startswith("/signup"))}
    done = {v for v, evs in by_v.items() if has(evs, "signup_done")}
    scrolled50 = {v for v, evs in visitors.items() if has(evs, "scroll", lambda x: (x.get("depth") or 0) >= 50)}

    secs = []
    for v, evs in visitors.items():
        s = [x["depth"] for x in evs if x["type"] == "leave" and x.get("depth") is not None]
        if s:
            secs.append(max(s))
    bounced = [v for v, evs in visitors.items() if not has(evs, "click") and not has(evs, "scroll", lambda x: (x.get("depth") or 0) >= 25)
               and (max([x["depth"] for x in evs if x["type"] == "leave" and x.get("depth") is not None] or [0]) < 10)]

    first = {}
    for v, evs in by_v.items():
        ordered = sorted(evs, key=lambda x: x["created_at"])
        first[v] = next((x for x in ordered if x["type"] == "view"), ordered[0])
    src: dict[str, dict] = defaultdict(lambda: {"visitors": 0, "clicked": 0, "opened_signup": 0, "signed_up": 0})
    for v in visitors:
        s = src[source_of(first[v])]
        s["visitors"] += 1
        s["clicked"] += v in clicked
        s["opened_signup"] += v in opened
        s["signed_up"] += v in done
    sources = sorted(({"source": k, **v} for k, v in src.items()), key=lambda r: -r["visitors"])

    def tally(keyf):
        c: dict[str, int] = defaultdict(int)
        for v in visitors:
            c[keyf(first[v])] += 1
        return sorted(({"name": k, "visitors": n} for k, n in c.items()), key=lambda r: -r["visitors"])

    clicks: dict[str, int] = defaultdict(int)
    for evs in visitors.values():
        for x in evs:
            if x["type"] == "click" and x.get("label"):
                clicks[x["label"]] += 1

    daily: dict[str, set] = defaultdict(set)
    for v, evs in visitors.items():
        for x in evs:
            if x["type"] == "view" and (x.get("path") or "/") == "/":
                daily[x["created_at"][:10]].add(v)
    start = (now - timedelta(days=days - 1)).date()
    chart = []
    for i in range(days):
        d = (start + timedelta(days=i)).isoformat()
        chart.append({"day": d, "visitors": len(daily.get(d, ()))})

    recent = {v for v, evs in by_v.items() if any(_age_s(x["created_at"], now) < 300 for x in evs)}
    n = len(visitors) or 1
    return {
        "days": days, "visitors": len(visitors), "online_now": len(recent),
        "avg_seconds": round(sum(secs) / len(secs)) if secs else None,
        "bounce_pct": round(100 * len(bounced) / n) if visitors else None,
        "funnel": [
            {"step": "Visited the landing page", "n": len(visitors)},
            {"step": "Scrolled past halfway", "n": len(scrolled50)},
            {"step": "Clicked a button", "n": len(clicked)},
            {"step": "Opened the signup page", "n": len(opened)},
            {"step": "Created an account", "n": len(done)},
        ],
        "pricing_viewers": len(pricing),
        "sources": sources, "devices": tally(lambda e: e.get("device") or "unknown"),
        "countries": tally(lambda e: country_of(e.get("tz")))[:8], "clicks": sorted(({"label": k, "clicks": c} for k, c in clicks.items()), key=lambda r: -r["clicks"])[:10],
        "daily": chart, "accounts_created": accounts_created,
    }


def _age_s(ts: str, now: datetime) -> float:
    try:
        return (now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return 1e9


@admin_router.get("/data")
def data(days: int = 7, _: None = Depends(require_admin)):
    days = max(1, min(days, 90))
    now = datetime.now(timezone.utc)
    db = get_service_client()
    since = (now - timedelta(days=days)).isoformat()
    rows, off = [], 0
    while off < 100000:
        page = (db.table("site_events").select("*").gte("created_at", since).order("created_at").range(off, off + 999).execute().data or [])
        rows += page
        if len(page) < 1000:
            break
        off += 1000
    accounts = None
    try:
        accounts = len(db.table("signup_attribution").select("user_id").gte("created_at", since).limit(10000).execute().data or [])
    except Exception:
        pass
    return summarize(rows, now, days, accounts)


@admin_router.get("/", response_class=HTMLResponse, include_in_schema=False)
def page():
    p = os.path.join(os.path.dirname(os.path.dirname(__file__)), "analytics_panel.html")
    try:
        with open(p, encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers={"Cache-Control": "no-store"})
    except OSError:
        return HTMLResponse("analytics_panel.html is missing next to main.py", status_code=500)
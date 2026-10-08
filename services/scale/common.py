"""
services/scale/common.py
------------------------------------------------------------------------------
Shared helpers for Scale-plan competitor intelligence. One module serves all
three markets (IN / US / GB); only table routing differs.
"""
import re
from datetime import datetime, date, timezone, timedelta
from typing import Optional

from config.database import get_service_client
from logs.logger import get_logger

logger = get_logger(__name__)

MARKETS = ("IN", "US", "GB")
MAX_RULES = 20
MAX_GROUPS = 5
MAX_MEMBERS = 10
STALE_HOURS = 36


# ── time ────────────────────────────────────────────────────────────────────
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def today_utc() -> date:
    return utcnow().date()


_FRAC = re.compile(r"\.(\d+)")


def parse_ts(v) -> Optional[datetime]:
    """Tolerant ISO parser (Supabase sometimes returns 5-digit fractions)."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    s = _FRAC.sub(lambda m: "." + (m.group(1) + "000000")[:6], str(v).replace("Z", "+00:00"), count=1)
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def effective_since(tracking_since, days: int = 90) -> str:
    """Chart start: the user's own tracking date, never earlier than `days` ago."""
    floor = utcnow() - timedelta(days=days)
    ts = parse_ts(tracking_since)
    return (max(floor, ts) if ts else floor).isoformat()


# ── table routing ────────────────────────────────────────────────────────────
def _route(kind: str, m: str):
    if m == "IN":
        return {"snap": ("competitor_snapshots", {"platform": "amazon"}),
                "watch": ("competitor_watchlist", {"platform": "amazon"}),
                "cache": ("product_cache", {"platform": "amazon"})}[kind]
    return {"snap": ("global_competitor_snapshots", {"marketplace": m}),
            "watch": ("global_competitor_watchlist", {"marketplace": m}),
            "cache": ("global_product_cache", {"marketplace": m})}[kind]


def q_for(kind: str, m: str, columns: str):
    """Select-query already filtered to the right market for `kind`."""
    table, flt = _route(kind, m)
    q = get_service_client().table(table).select(columns)
    for k, v in flt.items():
        q = q.eq(k, v)
    return q


def tracked_rows(user_id: str, m: str) -> list[dict]:
    return q_for("watch", m, "asin,nickname,tracking_since").eq("user_id", user_id).execute().data or []


def tracked_row(user_id: str, m: str, asin: str) -> Optional[dict]:
    r = q_for("watch", m, "asin,nickname,tracking_since").eq("user_id", user_id).eq("asin", asin).limit(1).execute().data
    return r[0] if r else None


def asin_meta(m: str, asins) -> dict:
    asins = list(asins)
    if not asins:
        return {}
    rows = q_for("cache", m, "asin,title,image_url,brand,price").in_("asin", asins).execute().data or []
    return {r["asin"]: r for r in rows}


def latest_snapshot_map(m: str, asins) -> dict:
    """asin -> ISO time of its newest REAL snapshot. Used for the 'Updated X ago' badge, which must
    come from snapshots, not from the watchlist row (that row is updated even when the snapshot
    insert silently fails). One query for fresh products, then one tiny lookup per STALE product so
    the badge can say '9d ago' instead of 'no data'."""
    asins = list(asins)
    if not asins:
        return {}
    out: dict = {}
    since = (utcnow() - timedelta(days=4)).isoformat()
    try:
        rows = (q_for("snap", m, "asin,scraped_at").in_("asin", asins)
                .gte("scraped_at", since).order("scraped_at", desc=True).limit(3000).execute().data or [])
        for r in rows:
            out.setdefault(r["asin"], r["scraped_at"])
        for a in [a for a in asins if a not in out][:100]:
            one = q_for("snap", m, "scraped_at").eq("asin", a).order("scraped_at", desc=True).limit(1).execute().data
            if one:
                out[a] = one[0]["scraped_at"]
    except Exception as e:
        logger.warning(f"latest_snapshot_map failed: {e}")
    return out


# ── category + sales estimate ────────────────────────────────────────────────
_CATS = [
    ("mobile accessor", "mobile_accessories"), ("mobile", "mobile_phones"), ("laptop", "laptops"),
    ("computer", "computers"), ("television", "televisions"), ("camera", "cameras"),
    ("home & kitchen", "home_kitchen"), ("kitchen", "home_kitchen"), ("home", "home_kitchen"),
    ("garden", "outdoor_living"), ("patio", "outdoor_living"), ("outdoor", "outdoor_living"),
    ("tools", "tools_hardware"), ("clothing", "clothing"), ("apparel", "clothing"),
    ("shoe", "footwear"), ("footwear", "footwear"), ("watch", "watches"), ("bag", "bags_luggage"),
    ("luggage", "bags_luggage"), ("beauty", "beauty"), ("health", "health_personal_care"),
    ("baby", "baby_products"), ("book", "books"), ("sport", "sports_fitness"),
    ("fitness", "sports_fitness"), ("toy", "toys_games"), ("grocery", "grocery_gourmet"),
    ("automotive", "automotive"), ("car &", "automotive"), ("furniture", "furniture"),
    ("video game", "video_games"), ("audio", "audio_video"), ("electronic", "audio_video"),
]


def normalize_category(text: Optional[str]) -> str:
    """Amazon's raw 'Home & Kitchen' text -> the slug keys BSR_CURVES actually uses."""
    t = (text or "").lower()
    for needle, slug in _CATS:
        if needle in t:
            return slug
    return "default"


def estimate_sales(m: str, bsr, category_text: Optional[str]) -> int:
    if not bsr or bsr <= 0:
        return 0
    if m == "IN":
        from services.product.sales_estimator import estimate_monthly_sales
        return estimate_monthly_sales(int(bsr), normalize_category(category_text))
    from services.product.global_sales_estimator import estimate_global_monthly_sales
    from config.global_constants import Marketplace
    return estimate_global_monthly_sales(int(bsr), Marketplace(m))


# ── job log ──────────────────────────────────────────────────────────────────
def log_job_run(job: str, status: str, started_at: datetime, summary: Optional[dict] = None) -> None:
    try:
        get_service_client().table("internal_job_runs").insert({
            "job": job, "status": status, "started_at": started_at.isoformat(),
            "summary": summary or {},
        }).execute()
    except Exception as e:
        logger.warning(f"log_job_run failed: {e}")
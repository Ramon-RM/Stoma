"""
routes/sales_estimate.py
------------------------------------------------------------------------------
NEW FILE (additive). A sales estimate fitted to REAL data.

Amazon prints "2K+ bought in past month" on many listings. Every time the extension (or the tracker)
sees that figure next to a Best Sellers Rank, the pair is saved. For listings where Amazon prints no figure,
we read the estimate off a curve fitted to those pairs, for that country and category.

  POST /sales/calibrate   (logged-in user)  save one (rank, Amazon figure) pair
  GET  /sales/estimate    (logged-in user)  ?market=US&bsr=75&category=Sports%20%26%20Outdoors
                          -> {status:"ok", low, high, n, basis, label}  or  {status:"insufficient"|...}

An estimate is only returned when there is enough real data (see MIN_N / MIN_SPAN / MIN_R2). Otherwise the
extension shows no number. The estimate is always a RANGE and always labelled as an estimate.
"""
import math
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from config.database import get_service_client
from logs.logger import get_logger
from services.auth.dependencies import get_current_user

logger = get_logger(__name__)
router = APIRouter(prefix="/sales", tags=["sales-estimate"])

MARKETS = ("IN", "US", "GB")
MIN_N = 25             # real pairs needed in a group
MIN_SPAN = math.log(10)  # the pairs must cover at least a 10x range of ranks
MIN_R2 = 0.35
MAX_SIGMA = 1.2        # residual spread (natural log). Wider than ~3.3x -> too uncertain to show
MAX_BSR = 5_000_000
Z = 1.28               # range = about 80% of listings like this one fall inside it
FIT_TTL_S = 1800
USER_DAILY_CAP = 300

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


def category_slug(text: Optional[str]) -> str:
    t = (text or "").lower()
    for needle, slug in _CATS:
        if needle in t:
            return slug
    return "other"


# ── pure maths (unit-tested) ─────────────────────────────────────────────────
def bucket_mid(b: int) -> float:
    """Amazon shows a rounded-DOWN bucket: 2K+ means 2,000 to 2,999. Use the middle of the bucket."""
    upper = 100 if b < 100 else b + 100 if b < 1000 else b + 1000 if b < 10000 else b + 10000
    return (b + upper - 1) / 2


def _ols(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    k = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - k * mx
    res = [y - (a + k * x) for x, y in zip(xs, ys)]
    sst = sum((y - my) ** 2 for y in ys)
    sse = sum(r * r for r in res)
    return a, k, res, (1 - sse / sst) if sst > 0 else 0.0


def fit(points: list[tuple[int, int]]) -> Optional[dict]:
    """points = [(bsr, bought)]. Fits ln(sales) = a + k * ln(bsr). None if the data is not good enough."""
    pts = [(math.log(b), math.log(bucket_mid(s))) for b, s in points if 0 < b <= MAX_BSR and s > 0]
    if len(pts) < MIN_N:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    if max(xs) - min(xs) < MIN_SPAN:
        return None
    r = _ols(xs, ys)
    if not r:
        return None
    a, k, res, r2 = r
    if len(pts) >= 40:                                   # drop the worst 5% (bad reads, odd listings) and refit
        cut = sorted(abs(e) for e in res)[int(len(res) * 0.95) - 1]
        keep = [(x, y) for (x, y), e in zip(pts, res) if abs(e) <= cut]
        if len(keep) >= MIN_N:
            r2_ = _ols([p[0] for p in keep], [p[1] for p in keep])
            if r2_:
                a, k, res, r2 = r2_
                xs = [p[0] for p in keep]
    sigma = math.sqrt(sum(e * e for e in res) / max(1, len(res) - 2))
    if k >= 0 or r2 < MIN_R2 or sigma > MAX_SIGMA:
        return None
    return {"a": a, "k": k, "sigma": sigma, "r2": r2, "n": len(res), "bsr_min": math.exp(min(xs)), "bsr_max": math.exp(max(xs))}


def _nice(v: float) -> int:
    """Round to 2 significant digits so a range never looks falsely precise."""
    if v < 20:
        return max(1, int(round(v)))
    d = 10 ** (int(math.floor(math.log10(v))) - 1)
    return int(round(v / d) * d)


def estimate(f: dict, bsr: int) -> dict:
    if bsr < f["bsr_min"] / 2 or bsr > f["bsr_max"] * 1.5:
        return {"status": "out_of_range"}               # outside the ranks we have real data for: no guessing
    mid = f["a"] + f["k"] * math.log(bsr)
    lo, hi = math.exp(mid - Z * f["sigma"]), math.exp(mid + Z * f["sigma"])
    return {"status": "ok", "low": _nice(lo), "high": max(_nice(hi), _nice(lo) + 1), "mid": _nice(math.exp(mid))}


# ── data access ──────────────────────────────────────────────────────────────
_fits: dict[str, tuple[float, dict]] = {}


def _load(market: str) -> list[tuple[str, int, int]]:
    db = get_service_client()
    rows, off = [], 0
    while off < 50000:
        page = db.table("sales_calibration").select("category,bsr,bought").eq("market", market).range(off, off + 999).execute().data or []
        rows += [(r["category"], r["bsr"], r["bought"]) for r in page]
        if len(page) < 1000:
            break
        off += 1000
    return rows


def _fits_for(market: str) -> dict:
    hit = _fits.get(market)
    if hit and time.time() - hit[0] < FIT_TTL_S:
        return hit[1]
    rows = _load(market)
    groups: dict[str, list] = {}
    for cat, b, s in rows:
        groups.setdefault(cat, []).append((b, s))
    out = {"all": fit([(b, s) for _, b, s in rows]), "n_all": len(rows)}
    for cat, pts in groups.items():
        out[cat] = fit(pts)
    _fits[market] = (time.time(), out)
    return out


def estimate_for(market: str, bsr: int, category_text: Optional[str], fits: Optional[dict] = None) -> dict:
    fits = fits if fits is not None else _fits_for(market)
    slug = category_slug(category_text)
    f, basis = fits.get(slug), "category"
    if f is None:
        f, basis = fits.get("all"), "market"
    if f is None:
        return {"status": "insufficient", "n": fits.get("n_all", 0)}
    e = estimate(f, bsr)
    if e["status"] != "ok":
        return {**e, "n": f["n"]}
    e.update({"n": f["n"], "basis": basis})
    unit = "listings in this category" if basis == "category" else "listings across all categories"
    wide = " Wide range: this category has little data yet." if basis == "market" else ""
    e["label"] = f"Estimated from sales rank, not an Amazon figure. Based on {f['n']} {unit} where Amazon shows real sales.{wide}"
    return e


def record_point(market: str, asin: str, bsr, category_text, bought, source: str = "server", user_id: Optional[str] = None) -> bool:
    """Save one real pair. Safe to call from anywhere; never raises."""
    try:
        if market not in MARKETS or not asin or not (bsr and 0 < int(bsr) <= MAX_BSR) or not (bought and 50 <= int(bought) <= 5_000_000):
            return False
        get_service_client().table("sales_calibration").upsert({
            "market": market, "asin": str(asin).upper()[:12], "category": category_slug(category_text),
            "bsr": int(bsr), "bought": int(bought), "source": source, "user_id": user_id,
        }, on_conflict="market,asin").execute()
        return True
    except Exception as e:
        logger.warning(f"record_point failed: {e}")
        return False


# ── routes ───────────────────────────────────────────────────────────────────
_user_hits: dict[str, list[float]] = {}


class CalibrateBody(BaseModel):
    market: str
    asin: str = Field(min_length=10, max_length=10)
    bsr: int
    category: Optional[str] = None
    bought: int


@router.post("/calibrate", status_code=204)
def calibrate(body: CalibrateBody, user: dict = Depends(get_current_user)):
    now = time.time()
    hits = [t for t in _user_hits.get(user["id"], []) if now - t < 86400]
    if len(hits) >= USER_DAILY_CAP:
        return
    _user_hits[user["id"]] = hits + [now]
    record_point(body.market, body.asin, body.bsr, body.category, body.bought, "client", user["id"])


@router.get("/estimate")
def get_estimate(market: str = Query(...), bsr: int = Query(..., gt=0, le=MAX_BSR), category: Optional[str] = Query(None),
                 user: dict = Depends(get_current_user)):
    if market not in MARKETS:
        raise HTTPException(status_code=400, detail="Unknown market")
    return estimate_for(market, bsr, category)
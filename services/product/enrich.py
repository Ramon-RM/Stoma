"""
services/product/enrich.py
------------------------------------------------------------------------------
NEW FILE. Adds the Jungle-Scout-style columns to Product Finder results:
category, rank (BSR), monthly sales, seller count, seller type (AMZ/FBA/FBM)
and net per unit. Works for India (IN) and global (US, GB).

WHY THIS EXISTS: Amazon's search-results page does not carry rank, seller
count or fulfilment type. Those only exist on each product's own page. So:

  * decorate()  - cheap, no scraping. Adds the new fields to rows we already
                  have (search rows, or cached rows that were enriched earlier).
  * enrich()    - scrapes the product page for ASINs that still lack a rank,
                  saves the result into the same product cache, and returns
                  the new fields. The frontend calls it for the rows on screen.

Guard rails (so this cannot be used as a free scraper):
  * only ASINs that are already in the product cache (i.e. came from a search)
    can be enriched, max 20 per call
  * a per-user daily cap on fresh scrapes (ENRICH_DAILY_CAP)
  * a scrape that returns no price AND no rank is discarded, never saved over
    good data (this is the same failure that blanked your tracked product)

SALES (one number, never invented):
  1. Amazon's own "bought in past month" figure, if we hold one for this ASIN
     (read from the sales_calibration table that the extension and tracker fill)
  2. otherwise the calibrated range from routes/sales_estimate.py (real data)
  3. otherwise nothing - the cell shows a dash.
NET = price - tax - Amazon referral fee - estimated FBA fee. It is BEFORE the
seller's own product cost, and the fee is an estimate: label it that way.
"""

import asyncio
import os
import re
import time
from typing import Optional

from fastapi import HTTPException

from config.database import get_service_client
from config.constants import AMAZON_REFERRAL_FEES, GST_RATES
from logs.logger import get_logger

logger = get_logger(__name__)

MAX_PER_CALL = 20
def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, default)))
    except ValueError:
        return default


# All three can be changed in Render -> Environment without touching the code.
ENRICH_DAILY_CAP = _env_int("ENRICH_DAILY_CAP", 400)          # fresh product-page fetches per user per day (each one costs money)
GLOBAL_SCRAPE_LIMIT = _env_int("ENRICH_CONCURRENCY", 12)      # product pages fetched at the same time across ALL users
SCRAPE_TIMEOUT_S = _env_int("ENRICH_TIMEOUT_S", 45)           # give up on one page after this many seconds
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_BOUGHT_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([KkMm])?\+?\s*(?:&nbsp;|\s)*bought\s+in\s+past\s+month", re.I)
_sem: Optional[asyncio.Semaphore] = None


def _global_sem() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(GLOBAL_SCRAPE_LIMIT)
    return _sem


def extract_bought(html: Optional[str]) -> Optional[int]:
    """Amazon's own "2K+ bought in past month" text, read straight from the page. 2K+ -> 2000, 100+ -> 100. None if absent."""
    if not html:
        return None
    # Only the badge near the product's own title counts. Related-product carousels further down the page
    # print the same words for other products, and must never be read as this product's figure.
    i = html.find("productTitle")
    if i < 0:
        return None
    m = _BOUGHT_RE.search(html[i:i + 9000])
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    n *= {"k": 1_000, "m": 1_000_000}.get((m.group(2) or "").lower(), 1)
    return int(n) if n > 0 else None


# ── Net per unit ─────────────────────────────────────────────────────────────
def unit_net(market: str, price: Optional[float], category: Optional[str]) -> Optional[float]:
    """Price minus tax, referral fee and an estimated FBA fee. Before product cost."""
    if not price or price <= 0:
        return None
    cat = category or "default"
    if market == "IN":
        referral = AMAZON_REFERRAL_FEES.get(cat, AMAZON_REFERRAL_FEES["default"])
        gst = GST_RATES.get(cat, GST_RATES["default"])
        fulfil = 60 if price < 500 else 90 if price < 2000 else 130      # same tiers as scorer.py
        tax = price - price / (1 + gst)
        return round(price - price * referral - fulfil - tax, 2)

    from config.global_constants import Marketplace
    from config.global_fee_constants import (
        GLOBAL_REFERRAL_FEE_DEFAULT, GLOBAL_TAX_RATE_DEFAULT, get_global_fba_estimate,
    )
    mp = Marketplace(market)
    tax_rate = GLOBAL_TAX_RATE_DEFAULT[mp]
    tax = price - price / (1 + tax_rate) if tax_rate > 0 else 0.0
    return round(price - price * GLOBAL_REFERRAL_FEE_DEFAULT[mp] - get_global_fba_estimate(price, mp) - tax, 2)


# ── Seller type ──────────────────────────────────────────────────────────────
def seller_type(p: dict) -> Optional[str]:
    """AMZ = sold by Amazon, FBA = third party fulfilled by Amazon, FBM = merchant fulfilled."""
    sellers = p.get("sellers") or []
    first = sellers[0] if sellers else None
    name = ""
    if isinstance(first, dict):
        name = (first.get("seller_name") or "").lower()
    if name.startswith("amazon"):
        return "AMZ"
    if p.get("fulfilled_by_platform"):
        return "FBA"
    if sellers:
        return "FBM"
    return None


def _pretty(cat: Optional[str]) -> Optional[str]:
    return cat.replace("_", " ").title() if cat else None


# ── Sales (Amazon figure, else calibrated range, else nothing) ───────────────
def _sales_tools():
    try:
        from routes.sales_estimate import _fits_for, estimate_for, record_point
        return _fits_for, estimate_for, record_point
    except Exception as e:
        logger.warning(f"sales_estimate not available: {e}")
        return None, None, None


def _bought_map(market: str, asins: list[str]) -> dict[str, int]:
    if not asins:
        return {}
    try:
        res = (get_service_client().table("sales_calibration").select("asin,bought")
               .eq("market", market).in_("asin", asins).execute())
        return {r["asin"]: r["bought"] for r in (res.data or []) if r.get("bought")}
    except Exception as e:
        logger.warning(f"bought lookup failed (non-fatal): {e}")
        return {}


def _shape_into(p: dict, market: str, bought: Optional[int], fits: Optional[dict], estimate_for) -> None:
    """Adds the display fields to p (in place)."""
    bsr = p.get("bsr")
    p["enriched"] = bool(bsr)
    p["category_label"] = p.get("bsr_category") or _pretty(p.get("category"))
    p["seller_type"] = seller_type(p)
    p["net_per_unit"] = unit_net(market, p.get("price"), p.get("category"))
    p["sales_low"] = p["sales_high"] = p["sales_source"] = p["sales_note"] = None
    bought = bought or p.get("_bought")       # figure read from the page a moment ago (not stored on the row)

    if bought:
        p["sales_low"] = p["sales_high"] = int(bought)
        p["sales_source"] = "amazon"
        p["sales_note"] = "Amazon's own \"bought in past month\" figure. Amazon rounds it down."
    elif bsr and estimate_for and fits:
        try:
            e = estimate_for(market, int(bsr), p.get("bsr_category") or p.get("category"), fits)
        except Exception as ex:
            logger.warning(f"estimate_for failed: {ex}")
            e = {}
        if e.get("status") == "ok":
            p["sales_low"], p["sales_high"] = e["low"], e["high"]
            p["sales_source"], p["sales_note"] = "estimate", e.get("label")


def decorate(market: str, products: list[dict]) -> None:
    """No scraping. Adds the new fields to the given product dicts."""
    if not products:
        return
    _fits_for, estimate_for, _ = _sales_tools()
    fits = None
    if _fits_for:
        try:
            fits = _fits_for(market)
        except Exception as e:
            logger.warning(f"fits unavailable: {e}")
    bought = _bought_map(market, [p["asin"] for p in products if p.get("asin")])
    for p in products:
        _shape_into(p, market, bought.get(p.get("asin")), fits, estimate_for)


# ── Cache + scraping adapters (module-level so tests can replace them) ───────
def _cache_rows(market: str, asins: list[str]) -> dict[str, dict]:
    db = get_service_client()
    if market == "IN":
        q = db.table("product_cache").select("*").in_("asin", asins).eq("platform", "amazon")
    else:
        q = db.table("global_product_cache").select("*").in_("asin", asins).eq("marketplace", market)
    return {r["asin"]: r for r in (q.execute().data or [])}


def _with_bought(raw: Optional[dict], html: Optional[str]) -> Optional[dict]:
    """Make sure the page's own 'bought in past month' figure is on the result, even if the parser did not pick it up."""
    if raw is not None and not raw.get("bought_past_month"):
        b = extract_bought(html)
        if b:
            raw["bought_past_month"] = b
    return raw


async def _scrape(market: str, asin: str) -> Optional[dict]:
    if market == "IN":
        from services.scraper.brightdata_client import scrape_amazon_product
        from services.scraper.amazon_scraper import parse_product_page
        html = await scrape_amazon_product(asin)
        raw = parse_product_page(html, asin) if html else None
        return _with_bought(raw, html)
    from config.global_constants import Marketplace
    from services.scraper.global_brightdata_client import scrape_global_amazon_product
    from services.scraper.global_amazon_scraper import parse_product_page
    mp = Marketplace(market)
    html = await scrape_global_amazon_product(asin, mp)
    raw = parse_product_page(html, asin, mp) if html else None
    return _with_bought(raw, html)


def _score(market: str, p: dict) -> tuple[float, str]:
    if market == "IN":
        from services.product.scorer import compute_opportunity_score
        return compute_opportunity_score(p)
    from config.global_constants import Marketplace
    from services.product.global_scorer import compute_opportunity_score_global
    return compute_opportunity_score_global(p, Marketplace(market))


def _write(market: str, p: dict) -> None:
    if market == "IN":
        from config.constants import Platform
        from services.product.finder import _write_product_cache
        _write_product_cache([p], Platform.AMAZON)
    else:
        from config.global_constants import Marketplace
        from services.product.global_finder import _write_product_cache
        _write_product_cache([p], Marketplace(market))


# ── Per-user daily cap (in memory, resets on restart: it is a cost guard) ────
_used: dict[str, tuple[str, int]] = {}


def _check_cap(user_id: str, n: int) -> None:
    if n <= 0:
        return
    today = time.strftime("%Y-%m-%d", time.gmtime())
    day, used = _used.get(user_id, (today, 0))
    if day != today:
        used = 0
    if used + n > ENRICH_DAILY_CAP:
        raise HTTPException(status_code=429, detail="Daily product-detail limit reached. Try again tomorrow.")
    _used[user_id] = (today, used + n)


# ── Main entry ───────────────────────────────────────────────────────────────
async def enrich(market: str, asins: list[str], user_id: str) -> dict:
    clean, seen = [], set()
    for a in asins:
        a = (a or "").upper().strip()
        if ASIN_RE.match(a) and a not in seen:
            seen.add(a)
            clean.append(a)
    clean = clean[:MAX_PER_CALL]
    if not clean:
        return {"items": [], "scraped": 0}

    known = _cache_rows(market, clean)
    clean = [a for a in clean if a in known]          # only ASINs that came from a search
    need = [a for a in clean if not known[a].get("bsr")]
    _check_cap(user_id, len(need))

    async def one(a: str):
        for attempt in (1, 2):
            t0 = time.time()
            try:
                async with _global_sem():
                    t0 = time.time()
                    raw = await asyncio.wait_for(_scrape(market, a), SCRAPE_TIMEOUT_S)
            except Exception as e:                      # timeout or fetch error: do not retry, move on
                logger.warning(f"[enrich {market}] {a} failed after {time.time() - t0:.1f}s: {type(e).__name__} {e}")
                return a, None
            took = time.time() - t0
            if raw and (raw.get("price") or raw.get("bsr")):
                logger.info(f"[enrich {market}] {a} ok in {took:.1f}s bsr={raw.get('bsr')} bought={raw.get('bought_past_month')}")
                return a, raw
            logger.warning(f"[enrich {market}] {a} came back empty in {took:.1f}s (try {attempt})")
        return a, None

    scraped = 0
    t_batch = time.time()
    _, _, record_point = _sales_tools()
    bought_now: dict[str, int] = {}
    for a, raw in await asyncio.gather(*[one(a) for a in need]):
        if not raw or not (raw.get("price") or raw.get("bsr")):
            continue                                   # empty page: never overwrite good data
        if raw.get("bought_past_month"):
            bought_now[a] = int(raw["bought_past_month"])
        merged = {**known[a], **{k: v for k, v in raw.items() if v not in (None, "", [], {}, 0)}}
        merged["estimated_monthly_revenue"] = known[a].get("est_monthly_revenue")
        merged["opportunity_score"], merged["competition_level"] = _score(market, merged)
        try:
            _write(market, merged)
        except Exception as e:
            logger.warning(f"[enrich {market}] cache write failed for {a}: {e}")
        if record_point and raw.get("bought_past_month") and merged.get("bsr"):
            record_point(market, a, merged["bsr"], merged.get("bsr_category") or merged.get("category"),
                         raw["bought_past_month"], "server")
        known[a] = merged
        scraped += 1
    for a, b in bought_now.items():
        known[a] = {**known[a], "_bought": b}          # shown now; saved for later by record_point when the sales module is installed

    logger.info(f"[enrich {market}] batch of {len(clean)}: fetched {len(need)}, read {scraped}, with Amazon sales figure {len(bought_now)}, took {time.time() - t_batch:.1f}s")
    rows = [known[a] for a in clean]
    decorate(market, rows)
    items = [{
        "asin": r["asin"], "enriched": r["enriched"], "brand": r.get("brand"),
        "category_label": r["category_label"], "bsr": r.get("bsr"),
        "seller_count": r.get("seller_count") or None, "seller_type": r["seller_type"],
        "net_per_unit": r["net_per_unit"], "sales_low": r["sales_low"], "sales_high": r["sales_high"],
        "sales_source": r["sales_source"], "sales_note": r["sales_note"],
        "opportunity_score": r.get("opportunity_score"), "competition_level": r.get("competition_level"),
    } for r in rows]
    return {"items": items, "scraped": scraped}
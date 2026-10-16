"""
services/listing/audit.py
------------------------------------------------------------------------------
ONE listing-health rubric, shared by the Listing Optimizer and the Attack Plan.
It is a line-by-line port of healthScore() in the Sellsi Chrome extension
(11 checks, 100 points), so the web app and the extension can never disagree:
the same listing gets the same score everywhere.

  audit_listing(L)       pure function: facts about a listing -> score + checks
  read_page_flags(html)  facts that only the live page can tell us (A+, video,
                         image count, bullets, buy-box fulfilment ...)
  fetch_live_listing()   scrape the live page, merge parser data + page flags

Why this exists: the old optimizer asked an AI to GUESS a "before" score
(it said 30 for a listing the extension scores 83) and the attack plan read
`has_a_plus` from a cache row that was often stale. Both now use real page facts.
"""
import re
from typing import Optional

from logs.logger import get_logger

logger = get_logger(__name__)

# ── helpers ──────────────────────────────────────────────────────────────────

def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _num(v) -> Optional[float]:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _fmt_int(n: int, market: str) -> str:
    """12,34,567 for India, 1,234,567 elsewhere."""
    n = int(n or 0)
    if market != "IN" or n < 1000:
        return f"{n:,}"
    s = str(n)
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts + [tail])


# ── the rubric ───────────────────────────────────────────────────────────────

def audit_listing(L: dict, market: str = "IN") -> dict:
    """
    L keys used: title, bullets[list], image_count, has_video, has_aplus, has_description,
                 rating, review_count, in_stock, prime, fulfilment ('FBA'|'Amazon'|'Merchant'|'Unknown')
    Returns {score, label, passed, total, checks[]} - same shape as the extension.
    """
    checks = []

    def add(cid, group, label, mx, pts, detail, tip):
        status = "pass" if pts >= mx else "warn" if pts >= mx * 0.5 else "fail"
        checks.append({"id": cid, "group": group, "label": label, "max": mx, "pts": pts,
                       "status": status, "detail": detail, "tip": None if status == "pass" else tip})

    title = _clean(L.get("title"))
    tl = len(title)
    add("title_len", "Title", "Title length", 12,
        12 if 80 <= tl <= 200 else 7 if (50 <= tl < 80) or (200 < tl <= 250) else 2 if tl else 0,
        f"{tl} characters" if tl else "No title found",
        "Over 200 characters is cut off on mobile. Trim filler words." if tl > 200
        else "Aim for 80-200 characters: brand, product type, key feature, size or quantity.")

    words = [w for w in title.split(" ") if w]
    shouting = sum(1 for w in words if len(w) > 3 and re.fullmatch(r"[A-Z0-9&\-]+", w) and re.search(r"[A-Z]", w))
    spam = bool(re.search(r"[!$?*{}<>~^]", title)) or shouting > 3
    add("title_clean", "Title", "Clean title", 4, 0 if not title else 1 if spam else 4,
        "Looks shouty or uses special characters" if spam else "No spammy characters",
        "Avoid ALL-CAPS runs and symbols like ! $ ? in titles. Amazon may suppress them.")

    bullets = [b for b in (L.get("bullets") or []) if _clean(b)]
    bc = len(bullets)
    add("bullets", "Bullets", "Bullet points", 12, 12 if bc >= 5 else 8 if bc >= 3 else 4 if bc >= 1 else 0,
        f"{bc} bullet{'' if bc == 1 else 's'}", "Use all 5 bullets, one clear benefit in each.")

    avg = sum(len(_clean(b)) for b in bullets) / bc if bc else 0
    add("bullet_len", "Bullets", "Bullet quality", 10,
        0 if not bc else 10 if 80 <= avg <= 250 else 5 if avg >= 40 else 2,
        f"Avg {round(avg)} characters" if bc else "No bullets",
        "Write 80-250 characters per bullet and lead with the benefit, then the feature.")

    ic = int(L.get("image_count") or 0)
    add("images", "Media", "Images", 14, 14 if ic >= 7 else 10 if ic >= 5 else 6 if ic >= 3 else 2 if ic >= 1 else 0,
        f"{ic} image{'' if ic == 1 else 's'}", "Add 7+ images: main, lifestyle, size/scale, infographic, packaging.")

    hv = bool(L.get("has_video"))
    add("video", "Media", "Product video", 6, 6 if hv else 0, "Video present" if hv else "No video",
        "A short product video lifts conversion. Upload one in Seller Central.")

    ha, hd = bool(L.get("has_aplus")), bool(L.get("has_description"))
    add("aplus", "Media", "A+ Content", 10, 10 if ha else 4 if hd else 0,
        "A+ section found" if ha else "Text description only" if hd else "No A+ or description",
        "Add A+ Content (needs Brand Registry): comparison chart, lifestyle images, brand story.")

    r = _num(L.get("rating"))
    add("rating", "Trust", "Star rating", 12,
        0 if r is None else 12 if r >= 4.3 else 8 if r >= 4.0 else 4 if r >= 3.5 else 1,
        "No rating yet" if r is None else f"{r:.1f} out of 5",
        "Below 4.0 hurts conversion. Read the 1-3 star reviews for fixable product or listing issues.")

    rc = int(L.get("review_count") or 0)
    add("reviews", "Trust", "Review volume", 8, 8 if rc >= 1000 else 6 if rc >= 100 else 4 if rc >= 25 else 2 if rc >= 1 else 0,
        f"{_fmt_int(rc, market)} ratings",
        "Use Amazon's Request a Review button on every order and insert a thank-you card (no incentives).")

    ins = bool(L.get("in_stock"))
    add("stock", "Offer", "In stock", 6, 6 if ins else 0, "Available" if ins else "Unavailable or unknown",
        "Out-of-stock listings lose rank. Restock before you run out.")

    ful = L.get("fulfilment") or "Unknown"
    good_ful = bool(L.get("prime")) or ful in ("FBA", "Amazon")
    add("fulfil", "Offer", "Prime / FBA", 6, 6 if good_ful else 2,
        "Prime eligible" if L.get("prime") else "Not shown" if ful == "Unknown" else ful,
        "Prime-eligible (FBA) offers usually convert better than merchant-fulfilled.")

    score = sum(c["pts"] for c in checks)
    return {
        "score": score,
        "label": "Excellent" if score >= 85 else "Good" if score >= 70 else "Needs work" if score >= 50 else "Weak",
        "passed": sum(1 for c in checks if c["status"] == "pass"),
        "total": len(checks),
        "checks": checks,
    }


# ── live-page facts ──────────────────────────────────────────────────────────

_APLUS_SELECTORS = ("#aplus", "#aplus_feature_div", "#aplus3p_feature_div", "#aplusBrandStory_feature_div",
                    "#aplusProductDescription", "div.aplus-v2", "div.aplus-module", "#dpx-aplus-product-description_feature_div")
_VIDEO_JSON = re.compile(r'"videos"\s*:\s*\[\s*\{|vse-vms-transcoding|"videoUrl"|"hasVideo"\s*:\s*true|"mediaType"\s*:\s*"VIDEO"', re.I)
_HIRES = re.compile(r'"hiRes"\s*:\s*"(https:[^"]+)"')


def read_page_flags(html: str) -> dict:
    """Facts read straight from the live product page HTML. Only what we can really see is set."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    out: dict = {}

    t = soup.select_one("#productTitle")
    out["title"] = _clean(t.get_text()) if t else ""

    bullets = []
    for li in soup.select("#feature-bullets ul li .a-list-item, #feature-bullets li .a-list-item"):
        txt = _clean(li.get_text())
        if txt and not re.search(r"make sure this fits", txt, re.I) and txt not in bullets:
            bullets.append(txt)
    out["bullets"] = bullets

    # images: thumbnails + "N+" overflow tile, or the unique hi-res URLs in the page data
    thumbs = soup.select("#altImages li.imageThumbnail, #altImages .imageThumbnail")
    count = len(thumbs)
    last = soup.select_one("#altImages li.a-spacing-small.item:last-child, #altImages li:last-child")
    m = re.search(r"(\d+)\s*\+", _clean(last.get_text()) if last else "")
    if m:
        count += int(m.group(1))
    hires = {u.split("._")[0] for u in _HIRES.findall(html or "")}
    count = max(count, len(hires))
    if not count and soup.select_one("#landingImage"):
        count = 1
    out["image_count"] = count

    alt_text = _clean(soup.select_one("#altImages").get_text()) if soup.select_one("#altImages") else ""
    out["has_video"] = bool(soup.select_one("#altImages .videoThumbnail, #altImages li[class*='video'], #videoCount, .video-count")
                            or re.search(r"\bvideos?\b", alt_text, re.I) or _VIDEO_JSON.search(html or ""))

    aplus = False
    for sel in _APLUS_SELECTORS:
        el = soup.select_one(sel)
        if el and (len(_clean(el.get_text())) > 40 or el.select_one("img")):
            aplus = True
            break
    out["has_aplus"] = aplus
    desc = soup.select_one("#productDescription")
    out["has_description"] = bool(desc and len(_clean(desc.get_text())) > 40)

    avail = soup.select_one("#availability, #outOfStock")
    avail_t = _clean(avail.get_text()) if avail else ""
    has_cart = bool(soup.select_one("#add-to-cart-button, #buy-now-button"))
    out["in_stock"] = False if re.search(r"currently unavailable|out of stock", avail_t, re.I) else (True if avail_t else has_cart)

    page_text = _clean(soup.get_text(" "))
    ships = sold = None
    m = re.search(r"Ships from\s+(.+?)\s+Sold by\s+(.+?)(?:\s+Returns|\s+Payment|\s+Packaging|\s+Gift|\s+Add a gift|$)", page_text)
    if m:
        ships, sold = _clean(m.group(1))[:60], _clean(m.group(2))[:60]
    out["ships_from"], out["sold_by"] = ships, sold
    if ships and re.search(r"amazon", ships, re.I):
        out["fulfilment"] = "Amazon"
    elif re.search(r"fulfilled by amazon|dispatched from and sold by amazon|ships from amazon", page_text, re.I):
        out["fulfilment"] = "FBA"
    elif ships:
        out["fulfilment"] = "Merchant"
    else:
        out["fulfilment"] = "Unknown"
    out["prime"] = bool(soup.select_one("#buybox i.a-icon-prime, #desktop_buybox i.a-icon-prime, #corePrice_feature_div i.a-icon-prime, i.a-icon-prime"))

    rt = soup.select_one("#acrPopover")
    mr = re.search(r"([\d.]+)\s*out of", (rt.get("title") or "") if rt else "")
    out["rating"] = float(mr.group(1)) if mr else None
    rc = soup.select_one("#acrCustomerReviewText")
    mc = re.search(r"([\d,]+)", rc.get_text() if rc else "")
    out["review_count"] = int(mc.group(1).replace(",", "")) if mc else None
    out["page_complete"] = bool(out["title"]) and (bool(soup.select_one("#feature-bullets")) or bool(soup.select_one("#altImages")))
    return out


async def fetch_live_listing(asin: str, market: str) -> Optional[dict]:
    """
    Scrape the live page and return one merged dict of listing facts.
    market: "IN" | "US" | "GB". Parser fields (price, BSR, brand ...) come from the
    existing scrapers; content facts (A+, video, images, bullets) come from the page itself.
    A+ and video use OR: if EITHER the page or the parser saw them, they exist.
    """
    from services.cache.redis_cache import make_key, cached_call

    async def _load():
        html, parsed = None, None
        try:
            if market == "IN":
                from services.scraper.brightdata_client import scrape_amazon_product
                from services.scraper.amazon_scraper import parse_product_page
                html = await scrape_amazon_product(asin)
                parsed = parse_product_page(html, asin) if html else None
            else:
                from config.global_constants import Marketplace
                from services.scraper.global_brightdata_client import scrape_global_amazon_product
                from services.scraper.global_amazon_scraper import parse_product_page as parse_global
                mp = Marketplace(market)
                html = await scrape_global_amazon_product(asin, mp)
                parsed = parse_global(html, asin, mp) if html else None
        except Exception as e:
            logger.warning(f"[audit] live scrape failed for {asin} [{market}]: {e}")
        if not html:
            return None

        flags = read_page_flags(html)
        p = parsed or {}
        bullets = flags["bullets"] or [b for b in (p.get("bullet_points") or []) if b]
        rating = p.get("rating") if p.get("rating") else flags["rating"]
        reviews = p.get("review_count") if p.get("review_count") else flags["review_count"]
        fulfilment = flags["fulfilment"]
        if fulfilment == "Unknown" and p.get("fulfilled_by_platform"):
            fulfilment = "FBA"
        return {
            "asin": asin, "market": market, "verified": True, "page_complete": flags["page_complete"],
            "title": flags["title"] or p.get("title") or "",
            "brand": p.get("brand"), "price": p.get("price"), "bsr": p.get("bsr"),
            "category": p.get("bsr_category") or p.get("category"),
            "image_url": p.get("image_url"),
            "bullets": bullets, "image_count": flags["image_count"],
            "has_video": bool(flags["has_video"] or p.get("has_video")),
            "has_aplus": bool(flags["has_aplus"] or p.get("has_a_plus")),
            "has_description": flags["has_description"],
            "in_stock": flags["in_stock"] if flags["in_stock"] is not None else bool(p.get("in_stock", True)),
            "fulfilment": fulfilment, "prime": flags["prime"], "sold_by": flags["sold_by"], "ships_from": flags["ships_from"],
            "rating": rating, "review_count": reviews, "seller_count": p.get("seller_count"),
            "variants": p.get("variants") or [],
        }

    try:
        return await cached_call(make_key("livelisting1", market, asin), 1800, _load)
    except Exception as e:
        logger.warning(f"[audit] live listing cache layer failed for {asin}: {e}")
        return await _load()
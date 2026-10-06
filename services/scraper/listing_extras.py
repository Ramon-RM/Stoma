"""
services/scraper/listing_extras.py
------------------------------------------------------------------------------
Shared by the India and global scrapers.

parse_main_price(soup)   Reads the price ONLY from the buy-box containers, so
                         carousel / sponsored / "customers also bought" prices
                         can never leak in. Prefers .a-offscreen ("$24.99"),
                         because .a-price-whole drops the cents ($24).
parse_listing_extras()   Image IDs, coupon, deal badge, buy-box seller and the
                         "X+ bought in past month" badge, for change detection.
"""
import json
import re
from typing import Optional

_PRICE_BOXES = (
    "corePriceDisplay_desktop_feature_div", "corePrice_feature_div",
    "apex_desktop", "apex_offerDisplay_desktop", "desktop_buybox", "buybox",
)
_IMG_ID = re.compile(r"/images/I/([A-Za-z0-9%+\-]+)[._]")
_BOUGHT = re.compile(r"([\d.,]+)\s*([kKmM]?)\+?\s*bought in past month")
_LOW_STOCK = re.compile(r"only\s+(\d+)\s+left in stock", re.I)


def _to_price(text: str) -> Optional[float]:
    if not text:
        return None
    cleaned = re.sub(r"[^\d.,]", "", text).replace(",", "")
    try:
        v = float(cleaned)
    except ValueError:
        return None
    return v if v > 0 else None


def _digits(s: Optional[str]) -> str:
    return re.sub(r"[^\d]", "", s or "")


def _clip(s: Optional[str], n: int = 90) -> str:
    return re.sub(r"\s+", " ", s or "").strip()[:n]


def parse_main_price(soup) -> tuple[Optional[float], str]:
    """Returns (price, source). source: primary | range | fallback | none."""
    for box_id in _PRICE_BOXES:
        box = soup.find(id=box_id)
        if not box:
            continue
        # Variant ranges (apparel): always take the LOWEST so the value is
        # stable between scrapes instead of flipping with the selected size.
        rng = box.select_one("span.a-price-range")
        if rng:
            vals = [v for v in (_to_price(o.get_text()) for o in rng.select(".a-offscreen")) if v]
            if vals:
                return min(vals), "range"
        for pr in box.select("span.a-price"):
            if "a-text-price" in (pr.get("class") or []):   # struck-through list price
                continue
            off = pr.select_one(".a-offscreen")
            v = _to_price(off.get_text()) if off else None
            if not v:
                whole, frac = pr.select_one(".a-price-whole"), pr.select_one(".a-price-fraction")
                if whole and _digits(whole.get_text()):
                    v = _to_price(f"{_digits(whole.get_text())}.{_digits(frac.get_text()) if frac else '0'}")
            if v:
                return v, "primary"

    for finder in (
        lambda: soup.find("span", id="priceblock_ourprice"),
        lambda: soup.find("span", id="priceblock_dealprice"),
        lambda: soup.find("span", class_="a-price-whole"),
    ):
        tag = finder()
        v = _to_price(tag.get_text()) if tag else None
        if v:
            return v, "fallback"
    return None, "none"


def _image_ids(soup) -> tuple[Optional[str], list[str]]:
    urls: list[str] = []
    main = soup.find(id="landingImage")
    if main:
        urls += [main.get("data-old-hires") or "", main.get("src") or ""]
        try:
            urls += list(json.loads(main.get("data-a-dynamic-image") or "{}").keys())
        except Exception:
            pass
    main_id = next((m.group(1) for u in urls if (m := _IMG_ID.search(u))), None)
    alt = soup.find(id="altImages")
    if alt:
        urls += [(i.get("src") or "") for i in alt.find_all("img")]
    ids: list[str] = []
    for u in urls:
        m = _IMG_ID.search(u or "")
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    if main_id and main_id in ids:
        ids.remove(main_id)
        ids.insert(0, main_id)
    return main_id, ids[:12]


def parse_listing_extras(soup) -> dict:
    main_id, ids = _image_ids(soup)

    coupon = None
    for sel in ("#couponBadgeRegularVpc", "#vpcButton", "[id^=couponText]", ".couponBadge", "#promoPriceBlockMessage_feature_div"):
        el = soup.select_one(sel)
        if el:
            txt = _clip(el.get_text(" ", strip=True))
            if re.search(r"coupon|save", txt, re.I):
                coupon = txt
                break

    deal = None
    for sel in ("#dealBadge_feature_div", "#dealsBadge_feature_div", ".dealBadge", "#apex_desktop .a-badge-text"):
        el = soup.select_one(sel)
        if el:
            txt = _clip(el.get_text(" ", strip=True), 60)
            if re.search(r"deal|lightning|prime day|limited time", txt, re.I):
                deal = txt
                break

    seller = None
    el = soup.select_one("#sellerProfileTriggerId, #merchant-info a, #tabular-buybox .tabular-buybox-text a")
    if el:
        seller = _clip(el.get_text(" ", strip=True), 80) or None

    bought = None
    m = _BOUGHT.search(soup.get_text(" "))
    if m:
        try:
            n = float(m.group(1).replace(",", ""))
            bought = int(n * {"k": 1_000, "m": 1_000_000}.get(m.group(2).lower(), 1))
        except ValueError:
            pass

    low_stock = None
    av = soup.find(id="availability")
    if av:
        lm = _LOW_STOCK.search(av.get_text(" "))
        if lm:
            low_stock = int(lm.group(1))

    return {
        "image_ids": ids,
        "main_image_id": main_id,
        "coupon_text": coupon,
        "deal_badge": deal,
        "buybox_seller": seller,
        "bought_past_month": bought,
        "low_stock": low_stock,            # "Only 3 left in stock" -> 3, otherwise None
    }
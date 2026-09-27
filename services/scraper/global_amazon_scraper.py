"""
services/scraper/global_amazon_scraper.py
------------------------------------------------------------------------------
NEW FILE. services/scraper/amazon_scraper.py is not touched — not one
line changes in it, and India's parsing behavior is completely unaffected.

WHAT'S REUSED vs. DUPLICATED, and why:

  - `_clean_int()` and `_clean_rating()` are imported directly from your
    existing amazon_scraper.py. These just extract a number from text —
    currency-agnostic, no reason to duplicate them.

  - `_clean_price()` is NOT reused — your existing one only strips ₹
    specifically. This file has its own version that strips any currency
    symbol ($ / £ / commas / spaces), since it needs to handle both US and
    UK prices.

  - The actual HTML-selector logic (parse_search_results,
    _parse_search_item, parse_product_page, and their helpers) IS
    duplicated from your existing file, adapted to build marketplace-
    correct URLs. This is the one real, ongoing cost of the separate-file
    approach: Amazon's US/UK pages are built on the same underlying
    template system as India's, so most of these selectors will likely
    keep working unchanged — but "likely" isn't "verified," and if Amazon
    changes that template, this file would need the same fix applied
    separately from amazon_scraper.py. Flagging that plainly rather than
    pretending there's no tradeoff.

  - `_parse_sellers()` here uses the IMPROVED detection logic (returns
    None when genuinely undetected, instead of defaulting to a
    misleading 1) — the same fix already applied to your India scraper
    after the seller-count investigation, carried forward into this file
    from day one instead of needing the same bug fixed twice later.

TEST BEFORE TRUSTING: run this against one real US and one real UK
product page before relying on results for those markets — Amazon's
exact class names can differ subtly by marketplace even on a shared
template, and this hasn't been verified against live pages.
"""

import re
from typing import Optional
from bs4 import BeautifulSoup, Tag
from config.global_constants import Marketplace, MARKETPLACE_CONFIG
from services.scraper.amazon_scraper import _clean_int, _clean_rating  # reused, not duplicated
from logs.logger import get_logger

logger = get_logger(__name__)


def _clean_price(text: str) -> Optional[float]:
    """Strips any currency symbol/separator — $, £, commas, spaces — leaving just the number."""
    if not text:
        return None
    cleaned = re.sub(r"[^\d.]", "", text.strip())
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def parse_search_results(html: str, marketplace: Marketplace) -> list[dict]:
    if not html:
        logger.error(f"[global] parse_search_results: received empty HTML [{marketplace.value}]")
        return []

    soup = BeautifulSoup(html, "html.parser")
    logger.info(f"[global] Parsing HTML of length {len(html)} [{marketplace.value}]")

    title_tag = soup.find("title")
    logger.info(f"[global] Page title: {title_tag.text if title_tag else 'no title'}")

    # Same 4-strategy fallback as your India parser — Amazon's shared
    # template means these selectors are the most likely to still apply.
    result_items = soup.find_all("div", attrs={"data-component-type": "s-search-result"})
    if not result_items:
        result_items = [
            div for div in soup.find_all("div", attrs={"data-asin": True})
            if len(div.get("data-asin", "")) >= 10
        ]
    if not result_items:
        result_items = soup.find_all("div", class_=re.compile(r"s-result-item"))
    if not result_items:
        result_items = soup.find_all("div", attrs={"data-index": True})
        result_items = [d for d in result_items if d.get("data-asin")]

    if not result_items:
        logger.error(f"[global] All strategies failed [{marketplace.value}]. First 800 chars: {html[:800]}")
        return []

    products = []
    for item in result_items:
        try:
            product = _parse_search_item(item, marketplace)
            if product and product.get("asin") and product.get("title"):
                products.append(product)
        except Exception as e:
            logger.warning(f"[global] Failed to parse one search result item: {e}")
            continue

    logger.info(f"[global] Parsed {len(products)} products from {len(result_items)} items [{marketplace.value}]")
    return products


def _parse_search_item(item: Tag, marketplace: Marketplace) -> Optional[dict]:
    asin = item.get("data-asin", "").strip()
    if not asin or len(asin) < 5:
        return None

    title = ""
    for selector in [
        lambda: item.find("span", class_="a-size-base-plus a-color-base a-text-normal"),
        lambda: item.find("span", class_="a-size-medium a-color-base a-text-normal"),
        lambda: item.find("span", class_="a-size-base a-color-base a-text-normal"),
        lambda: item.find("h2"),
        lambda: item.find("span", class_=re.compile(r"a-text-normal")),
    ]:
        tag = selector()
        if tag:
            title = tag.get_text(strip=True)
            if title:
                break

    if not title:
        return None

    price = None
    price_tag = item.find("span", class_="a-price-whole")
    if price_tag:
        price = _clean_price(price_tag.get_text())
    if not price:
        offscreen = item.find("span", class_="a-offscreen")
        if offscreen:
            price = _clean_price(offscreen.get_text())

    original_price = None
    original_tag = item.find("span", class_="a-price a-text-price")
    if original_tag:
        orig_whole = original_tag.find("span", class_="a-offscreen")
        original_price = _clean_price(orig_whole.get_text() if orig_whole else "")

    discount_pct = None
    discount_tag = item.find("span", class_=re.compile(r"savingsPercentage"))
    if discount_tag:
        discount_pct = _clean_int(discount_tag.get_text())

    rating_tag = item.find("span", class_="a-icon-alt")
    rating = _clean_rating(rating_tag.get_text() if rating_tag else "") or 0.0

    review_count = 0
    review_tag = item.find("span", attrs={"aria-label": re.compile(r"\d")})
    if review_tag:
        review_count = _clean_int(review_tag.get("aria-label", "")) or 0
    if not review_count:
        count_link = item.find("a", href=re.compile(r"customerReviews"))
        if count_link:
            review_count = _clean_int(count_link.get_text()) or 0

    brand = None
    byline = item.find("span", class_="a-color-secondary")
    if byline:
        text = byline.get_text(strip=True)
        if text.lower().startswith("by "):
            brand = text[3:]

    img_tag = item.find("img", class_="s-image")
    image_url = img_tag.get("src") if img_tag else None

    sponsored = bool(item.find("span", string=re.compile(r"Sponsored", re.I)))

    link_tag = item.find("a", class_="a-link-normal s-no-outline") or \
               item.find("a", class_=re.compile(r"a-link-normal"))
    path = link_tag.get("href", f"/dp/{asin}") if link_tag else f"/dp/{asin}"
    domain = MARKETPLACE_CONFIG[marketplace]["domain"]
    platform_url = f"https://www.{domain}{path.split('?')[0]}"

    return {
        "asin":           asin,
        "platform":       "amazon",
        "marketplace":    marketplace.value,
        "title":          title,
        "brand":          brand,
        "image_url":      image_url,
        "price":          price or 0.0,
        "original_price": original_price,
        "discount_pct":   discount_pct,
        "rating":         rating,
        "review_count":   review_count,
        "bsr":            None,
        "sponsored":      sponsored,
        "platform_url":   platform_url,
    }


def parse_product_page(html: str, asin: str, marketplace: Marketplace) -> Optional[dict]:
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    domain = MARKETPLACE_CONFIG[marketplace]["domain"]
    product = {"asin": asin, "platform": "amazon", "marketplace": marketplace.value}
    try:
        title_tag = soup.find("span", id="productTitle")
        product["title"] = title_tag.get_text(strip=True) if title_tag else ""

        brand_tag = soup.find("a", id="bylineInfo") or soup.find("span", id="brand")
        if brand_tag:
            text = brand_tag.get_text(strip=True)
            product["brand"] = re.sub(r"^(Visit the |Brand: )", "", text).strip()

        price_tag = (
            soup.find("span", class_="a-price-whole") or
            soup.find("span", id="priceblock_ourprice") or
            soup.find("span", id="priceblock_dealprice")
        )
        product["price"] = _clean_price(price_tag.get_text() if price_tag else "") or 0.0

        rating_tag = soup.find("span", class_="a-icon-alt")
        product["rating"] = _clean_rating(rating_tag.get_text() if rating_tag else "") or 0.0

        review_count_tag = soup.find("span", id="acrCustomerReviewText")
        product["review_count"] = _clean_int(review_count_tag.get_text() if review_count_tag else "") or 0

        product["rating_breakdown"] = {}
        product["bsr"], product["bsr_category"] = _parse_bsr(soup)
        product["image_urls"] = _parse_images(soup)
        product["image_url"] = product["image_urls"][0] if product["image_urls"] else None
        product["bullet_points"] = _parse_bullets(soup)
        product["variants"] = _parse_variants(soup)
        product["best_seller_colors"] = _extract_best_seller_colors(product["variants"])
        product["sellers"], product["seller_count"] = _parse_sellers(soup)
        product["fulfilled_by_platform"] = _is_fba(soup)
        product["in_stock"] = _parse_stock(soup)
        product["has_a_plus"] = bool(soup.find("div", id="aplus"))
        product["has_video"] = bool(soup.find("div", id="videoBlock_feature_div"))
        product["platform_url"] = f"https://www.{domain}/dp/{asin}"
    except Exception as e:
        logger.error(f"[global] Error parsing Amazon product {asin} [{marketplace.value}]: {e}")
        if not product.get("title"):
            return None
    return product


# Amazon.co.uk (and some Amazon.com pages) often label this "Amazon
# Bestsellers Rank" (no space) instead of "Best Sellers Rank", and often
# render it as a <li> in the detail-bullets list instead of a <th>/<td>
# table row. This tries the old table format first, then both of those.
_BSR_LABEL_RE = re.compile(r"Best\s*Sellers?\s*Rank", re.I)
_BSR_VALUE_RE = re.compile(r"#?\s?([\d,]+)\s+in\s+([^(#\n]+?)(?:\s*\(|$)")


def _parse_bsr(soup):
    # Strategy 1: classic th/td table
    bsr_section = soup.find("th", string=_BSR_LABEL_RE)
    if bsr_section:
        bsr_td = bsr_section.find_next_sibling("td")
        if bsr_td:
            match = _BSR_VALUE_RE.search(bsr_td.get_text(" ", strip=True))
            if match:
                return _clean_int(match.group(1)), match.group(2).strip()

    # Strategy 2: detail-bullets list format (common on .com/.co.uk)
    bullets = soup.find("div", id="detailBulletsWrapper_feature_div")
    if bullets:
        label = bullets.find(string=_BSR_LABEL_RE)
        if label:
            container = label.find_parent("li") or label.find_parent("span")
            if container:
                match = _BSR_VALUE_RE.search(container.get_text(" ", strip=True))
                if match:
                    return _clean_int(match.group(1)), match.group(2).strip()

    # Strategy 3: last resort — find the label anywhere on the page
    label = soup.find(string=_BSR_LABEL_RE)
    if label:
        parent = label.find_parent(["li", "tr", "td", "span", "div"])
        if parent:
            match = _BSR_VALUE_RE.search(parent.get_text(" ", strip=True))
            if match:
                return _clean_int(match.group(1)), match.group(2).strip()


    # DIAGNOSTIC — safe, additive only. Logs what the page actually contains
    # around any "sellers rank" mention so we can see the real HTML shape
    # instead of guessing at the regex again.
    from logs.logger import get_logger as _get_logger
    _logger = _get_logger(__name__)
    any_mention = soup.find(string=re.compile(r"sellers?\s*rank", re.I))
    if any_mention:
        parent = any_mention.find_parent(["li", "tr", "td", "span", "div"])
        _logger.warning(f"[bsr-debug] found mention but no match: {parent.get_text(' ', strip=True)[:300] if parent else any_mention[:300]}")
    else:
        _logger.warning("[bsr-debug] no 'sellers rank' text found anywhere on page")

    return None, None

def _parse_images(soup):
    urls = []
    img_block = soup.find("div", id="imgTagWrapperId") or soup.find("div", id="altImages")
    if img_block:
        for img in img_block.find_all("img"):
            src = img.get("data-old-hires") or img.get("src", "")
            if src and "images/I/" in src and src not in urls:
                hi_res = re.sub(r"\._[A-Z0-9_,]+_\.", ".", src)
                urls.append(hi_res)
    return urls[:8]


def _parse_bullets(soup):
    bullets = []
    feature_div = soup.find("div", id="feature-bullets")
    if feature_div:
        for li in feature_div.find_all("li"):
            text = li.get_text(strip=True)
            if text and len(text) > 5:
                bullets.append(text)
    return bullets[:10]


def _parse_variants(soup):
    variants = []
    variation_section = soup.find("div", id="variation_color_name") or \
                        soup.find("div", id="variation_size_name")
    if not variation_section:
        return variants
    for item in variation_section.find_all("li"):
        name = item.get("title", "") or item.get_text(strip=True)
        asin_val = item.get("data-defaultasin", "")
        if name:
            variants.append({
                "name": name.strip(),
                "asin": asin_val or None,
                "price": None,
                "rating": None,
                "review_count": None,
                "in_stock": "unavailable" not in " ".join(item.get("class", [])),
            })
    return variants


def _extract_best_seller_colors(variants):
    colour_keywords = {
        "red", "blue", "green", "black", "white", "yellow", "pink",
        "purple", "orange", "grey", "gray", "brown", "navy", "beige",
        "gold", "silver", "multicolor", "multi"
    }
    colors = []
    for v in variants:
        if any(kw in v["name"].lower() for kw in colour_keywords):
            colors.append({
                "color": v["name"],
                "asin": v.get("asin"),
                "review_count": 0,
                "rating": 0.0,
                "percentage_of_total_reviews": 0.0,
            })
    return colors


def _parse_sellers(soup):
    """
    Same improved logic as your India scraper's post-investigation fix:
    returns None when genuinely undetected instead of a misleading 1.
    """
    sellers = []
    seller_count = None

    sold_by = soup.find("span", string=re.compile(r"Sold by", re.I))
    if sold_by:
        seller_link = sold_by.find_next("a")
        if seller_link:
            sellers.append({
                "seller_name": seller_link.get_text(strip=True),
                "price": 0,
                "fulfilled_by": "seller",
            })

    offer_count_tag = soup.find(id=re.compile(r"olp[-_]?(upd[-_])?new[-_]?used[-_]?count", re.I))
    if not offer_count_tag:
        offer_count_tag = soup.find("a", href=re.compile(r"offer-listing", re.I))

    if offer_count_tag:
        match = re.search(r"(\d+)", offer_count_tag.get_text())
        if match:
            seller_count = int(match.group(1))

    if seller_count is None:
        text_match = re.search(r"(\d+)\s*new\s*from", soup.get_text(), re.I)
        if text_match:
            seller_count = int(text_match.group(1))

    if seller_count is None and sellers:
        seller_count = len(sellers)

    return sellers, seller_count


def _is_fba(soup):
    return bool(soup.find(string=re.compile(r"Fulfilled by Amazon", re.I)))


def _parse_stock(soup):
    availability = soup.find(id="availability")
    text = availability.get_text() if availability else soup.get_text()
    return not bool(re.search(r"Currently unavailable|Out of Stock", text, re.I))
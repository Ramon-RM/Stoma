"""
services/scraper/amazon_scraper.py — FIXED
Key fix: added 4 fallback strategies since Amazon.in HTML differs from Amazon.com
The original only used data-component-type which Amazon.in sometimes doesn't use.
"""

import re
from typing import Optional
from bs4 import BeautifulSoup, Tag
from logs.logger import get_logger

logger = get_logger(__name__)


def _clean_price(text: str) -> Optional[float]:
    if not text:
        return None
    # Handle non-breaking space (\xa0) and rupee symbol
    cleaned = re.sub(r"[₹,\s\xa0]", "", text.strip())
    try:
        return float(cleaned)
    except ValueError:
        return None


def _clean_int(text: str) -> Optional[int]:
    if not text:
        return None
    cleaned = re.sub(r"[^0-9]", "", text.strip())
    try:
        return int(cleaned) if cleaned else None
    except ValueError:
        return None


def _clean_rating(text: str) -> Optional[float]:
    if not text:
        return None
    match = re.search(r"(\d+\.?\d*)", text.strip())
    return float(match.group(1)) if match else None


def parse_search_results(html: str) -> list[dict]:
    if not html:
        logger.error("parse_search_results: received empty HTML")
        return []

    soup = BeautifulSoup(html, "html.parser")
    logger.info(f"Parsing HTML of length {len(html)}")

    # Log page title — tells us if we got a CAPTCHA or bot page
    title_tag = soup.find("title")
    logger.info(f"Page title: {title_tag.text if title_tag else 'no title'}")

    # Strategy 1: Standard Amazon desktop selector
    result_items = soup.find_all(
        "div", attrs={"data-component-type": "s-search-result"}
    )
    logger.info(f"Strategy 1 (data-component-type): {len(result_items)} items")

    # Strategy 2: Any div with a valid ASIN (10 char alphanumeric)
    if not result_items:
        result_items = [
            div for div in soup.find_all("div", attrs={"data-asin": True})
            if len(div.get("data-asin", "")) >= 10
        ]
        logger.info(f"Strategy 2 (data-asin length>=10): {len(result_items)} items")

    # Strategy 3: s-result-item class
    if not result_items:
        result_items = soup.find_all("div", class_=re.compile(r"s-result-item"))
        logger.info(f"Strategy 3 (s-result-item): {len(result_items)} items")

    # Strategy 4: sg-col-inner divs containing price
    if not result_items:
        result_items = soup.find_all("div", attrs={"data-index": True})
        result_items = [d for d in result_items if d.get("data-asin")]
        logger.info(f"Strategy 4 (data-index+data-asin): {len(result_items)} items")

    if not result_items:
        logger.error(
            f"All 4 strategies failed. First 800 chars of HTML: {html[:800]}"
        )
        return []

    products = []
    for item in result_items:
        try:
            product = _parse_search_item(item)
            if product and product.get("asin") and product.get("title"):
                products.append(product)
        except Exception as e:
            logger.warning(f"Failed to parse one search result item: {e}")
            continue

    logger.info(f"Parsed {len(products)} products from {len(result_items)} items")
    return products


def _parse_search_item(item: Tag) -> Optional[dict]:
    asin = item.get("data-asin", "").strip()
    if not asin or len(asin) < 5:
        return None

    # Title — multiple fallbacks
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

    # Price
    price = None
    price_tag = item.find("span", class_="a-price-whole")
    if price_tag:
        price = _clean_price(price_tag.get_text())
    if not price:
        offscreen = item.find("span", class_="a-offscreen")
        if offscreen:
            price = _clean_price(offscreen.get_text())

    # Original price
    original_price = None
    original_tag = item.find("span", class_="a-price a-text-price")
    if original_tag:
        orig_whole = original_tag.find("span", class_="a-offscreen")
        original_price = _clean_price(orig_whole.get_text() if orig_whole else "")

    # Discount
    discount_pct = None
    discount_tag = item.find("span", class_=re.compile(r"savingsPercentage"))
    if discount_tag:
        discount_pct = _clean_int(discount_tag.get_text())

    # Rating
    rating_tag = item.find("span", class_="a-icon-alt")
    rating = _clean_rating(rating_tag.get_text() if rating_tag else "") or 0.0

    # Review count
    review_count = 0
    review_tag = item.find("span", attrs={"aria-label": re.compile(r"\d")})
    if review_tag:
        review_count = _clean_int(review_tag.get("aria-label", "")) or 0
    if not review_count:
        count_link = item.find("a", href=re.compile(r"customerReviews"))
        if count_link:
            review_count = _clean_int(count_link.get_text()) or 0

    # Brand
    brand = None
    byline = item.find("span", class_="a-color-secondary")
    if byline:
        text = byline.get_text(strip=True)
        if text.lower().startswith("by "):
            brand = text[3:]

    # Image
    img_tag = item.find("img", class_="s-image")
    image_url = img_tag.get("src") if img_tag else None

    # Sponsored
    sponsored = bool(item.find("span", string=re.compile(r"Sponsored", re.I)))

    # URL
    link_tag = item.find("a", class_="a-link-normal s-no-outline") or \
               item.find("a", class_=re.compile(r"a-link-normal"))
    path = link_tag.get("href", f"/dp/{asin}") if link_tag else f"/dp/{asin}"
    platform_url = f"https://www.amazon.in{path.split('?')[0]}"

    return {
        "asin":           asin,
        "platform":       "amazon",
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


# ── Keep all existing product detail / review functions exactly as they were ──
# Only parse_search_results and _parse_search_item changed above.
# Copy the rest from your current amazon_scraper.py unchanged:
# parse_product_page, _parse_rating_breakdown, _parse_bsr, _parse_images,
# _parse_bullets, _parse_variants, _extract_best_seller_colors,
# _parse_sellers, _is_fba, _parse_stock, _parse_date_first_available,
# parse_reviews_page

from bs4 import BeautifulSoup


def parse_product_page(html: str, asin: str) -> Optional[dict]:
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    product = {"asin": asin, "platform": "amazon"}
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
        product["platform_url"] = f"https://www.amazon.in/dp/{asin}"
    except Exception as e:
        logger.error(f"Error parsing Amazon product {asin}: {e}")
        if not product.get("title"):
            return None
    return product


def _parse_bsr(soup):
    bsr_section = soup.find("th", string=re.compile(r"Best Sellers Rank", re.I))
    if bsr_section:
        bsr_td = bsr_section.find_next_sibling("td")
        if bsr_td:
            text = bsr_td.get_text()
            match = re.search(r"#([\d,]+)\s+in\s+([^(#\n]+)", text)
            if match:
                return _clean_int(match.group(1)), match.group(2).strip()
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
    Returns (sellers list, seller_count).
    seller_count is None when we genuinely can't detect it — never
    silently defaulted to 1, since that was actively misleading the
    Opportunity Score's competition calculation toward "low competition"
    for every product regardless of how crowded the listing actually is.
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
 
    # Amazon's own offer-count element near the buybox (varies by listing,
    # so we try a few known id/href patterns before falling back to text).
    offer_count_tag = soup.find(id=re.compile(r"olp[-_]?(upd[-_])?new[-_]?used[-_]?count", re.I))
    if not offer_count_tag:
        offer_count_tag = soup.find("a", href=re.compile(r"/gp/offer-listing/", re.I))
 
    if offer_count_tag:
        match = re.search(r"(\d+)", offer_count_tag.get_text())
        if match:
            seller_count = int(match.group(1))
 
    if seller_count is None:
        # Amazon sometimes shows "12 New from ₹499" as plain text near the
        # price block instead of a dedicated element with a stable id.
        text_match = re.search(r"(\d+)\s*new\s*from", soup.get_text(), re.I)
        if text_match:
            seller_count = int(text_match.group(1))
 
    if seller_count is None and sellers:
        # We at least confirmed ONE seller from "Sold by" — that's a real
        # floor, not a guess, so it's fine to use as the count.
        seller_count = len(sellers)
 
    return sellers, seller_count
 

def _is_fba(soup):
    return bool(soup.find(string=re.compile(r"Fulfilled by Amazon", re.I)))


def _parse_stock(soup):
    availability = soup.find(id="availability")
    text = availability.get_text() if availability else soup.get_text()
    return not bool(re.search(r"Currently unavailable|Out of Stock", text, re.I))


def parse_reviews_page(html: str) -> dict:
    return {
        "total_reviews": 0,
        "average_rating": 0.0,
        "rating_breakdown": {},
        "color_breakdown": [],
    }
"""
services/scraper/amazon_scraper.py
------------------------------------
Parses raw Amazon.in HTML into clean Python dicts.
Called by services/product/finder.py after brightdata_client fetches the HTML.

If Amazon changes their HTML structure, ONLY this file needs updating.
Nothing else in the codebase breaks.

Functions:
  parse_search_results(html)   → list of product dicts (list view)
  parse_product_page(html, asin) → full product dict (detail view)
  parse_reviews_page(html)     → review summary + colour breakdown
"""

import re
from typing import Optional
from bs4 import BeautifulSoup, Tag
from logs.logger import get_logger

logger = get_logger(__name__)


def _clean_price(text: str) -> Optional[float]:
    """Extract float price from strings like '₹1,299', '1299.00', etc."""
    if not text:
        return None
    cleaned = re.sub(r"[₹,\s]", "", text.strip())
    try:
        return float(cleaned)
    except ValueError:
        return None


def _clean_int(text: str) -> Optional[int]:
    """Extract int from strings like '1,234 ratings', '45,678'."""
    if not text:
        return None
    cleaned = re.sub(r"[^0-9]", "", text.strip())
    try:
        return int(cleaned) if cleaned else None
    except ValueError:
        return None


def _clean_rating(text: str) -> Optional[float]:
    """Extract rating from '4.3 out of 5 stars' or '4.3'."""
    if not text:
        return None
    match = re.search(r"(\d+\.?\d*)", text.strip())
    return float(match.group(1)) if match else None


# ── Search results ─────────────────────────────────────────────────────────

def parse_search_results(html: str) -> list[dict]:
    """
    Parses Amazon.in search results page.
    Returns a list of lean product dicts — enough for the search result cards.
    Full detail is fetched per-ASIN separately.

    Each dict contains:
        asin, title, brand, image_url, price, original_price,
        discount_pct, rating, review_count, bsr (if shown),
        sponsored (bool), platform_url
    """
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    products = []

    # Amazon search result items share this data-component-type attribute
    result_items = soup.find_all(
        "div",
        attrs={"data-component-type": "s-search-result"}
    )

    if not result_items:
        logger.warning("Amazon search: no result items found — page structure may have changed")
        return []

    for item in result_items:
        try:
            product = _parse_search_item(item)
            if product and product.get("asin") and product.get("price"):
                products.append(product)
        except Exception as e:
            logger.warning(f"Failed to parse one search result item: {e}")
            continue

    logger.info(f"Amazon search parsed {len(products)} products from {len(result_items)} items")
    return products


def _parse_search_item(item: Tag) -> Optional[dict]:
    """Parses one search result div into a product dict."""
    asin = item.get("data-asin", "").strip()
    if not asin:
        return None

    # Title
    title_tag = (
        item.find("span", class_="a-size-base-plus a-color-base a-text-normal") or
        item.find("span", class_="a-size-medium a-color-base a-text-normal") or
        item.find("h2")
    )
    title = title_tag.get_text(strip=True) if title_tag else ""
    if not title:
        return None

    # Price — current
    price_tag = item.find("span", class_="a-price-whole")
    price = _clean_price(price_tag.get_text() if price_tag else "")

    # Original price (strikethrough MRP)
    original_tag = item.find("span", class_="a-price a-text-price")
    original_price = None
    if original_tag:
        orig_whole = original_tag.find("span", class_="a-offscreen")
        original_price = _clean_price(orig_whole.get_text() if orig_whole else "")

    # Discount
    discount_tag = item.find("span", class_=re.compile(r"a-color-price.*savingsPercentage|savingsPercentage"))
    discount_pct = None
    if discount_tag:
        discount_pct = _clean_int(discount_tag.get_text())

    # Rating
    rating_tag = item.find("span", class_="a-icon-alt")
    rating = _clean_rating(rating_tag.get_text() if rating_tag else "")

    # Review count
    review_tag = item.find("span", attrs={"aria-label": re.compile(r"\d")})
    review_count = None
    if review_tag:
        review_count = _clean_int(review_tag.get("aria-label", ""))

    # Brand (often in byline)
    brand_tag = item.find("span", class_="a-size-base-plus a-color-base") or \
                item.find("h2", class_=re.compile(r"s-line-clamp"))
    brand = None
    byline = item.find("span", class_="a-color-secondary")
    if byline:
        text = byline.get_text(strip=True)
        if text.startswith("by "):
            brand = text[3:]

    # Image
    img_tag = item.find("img", class_="s-image")
    image_url = img_tag.get("src") if img_tag else None

    # Sponsored
    sponsored = bool(item.find("span", string=re.compile(r"Sponsored", re.I)))

    # URL
    link_tag = item.find("a", class_="a-link-normal s-no-outline")
    path = link_tag.get("href", "") if link_tag else f"/dp/{asin}"
    platform_url = f"https://www.amazon.in{path.split('?')[0]}"

    return {
        "asin":           asin,
        "platform":       "amazon",
        "title":          title,
        "brand":          brand,
        "image_url":      image_url,
        "price":          price,
        "original_price": original_price,
        "discount_pct":   discount_pct,
        "rating":         rating or 0.0,
        "review_count":   review_count or 0,
        "bsr":            None,       # not available on search page — fetched in detail
        "sponsored":      sponsored,
        "platform_url":   platform_url,
    }


# ── Product detail page ────────────────────────────────────────────────────

def parse_product_page(html: str, asin: str) -> Optional[dict]:
    """
    Parses a full Amazon.in product page.
    Returns a comprehensive dict including variants, colours, sellers, BSR.
    """
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    product = {"asin": asin, "platform": "amazon"}

    try:
        # Title
        title_tag = soup.find("span", id="productTitle")
        product["title"] = title_tag.get_text(strip=True) if title_tag else ""

        # Brand
        brand_tag = soup.find("a", id="bylineInfo") or soup.find("span", id="brand")
        if brand_tag:
            text = brand_tag.get_text(strip=True)
            product["brand"] = re.sub(r"^(Visit the |Brand: )", "", text).strip()

        # Price
        price_tag = (
            soup.find("span", class_="a-price-whole") or
            soup.find("span", id="priceblock_ourprice") or
            soup.find("span", id="priceblock_dealprice")
        )
        product["price"] = _clean_price(price_tag.get_text() if price_tag else "") or 0.0

        # MRP
        mrp_tag = soup.find("span", class_="a-price a-text-price")
        if mrp_tag:
            mrp_offscreen = mrp_tag.find("span", class_="a-offscreen")
            product["original_price"] = _clean_price(
                mrp_offscreen.get_text() if mrp_offscreen else ""
            )

        # Rating
        rating_tag = soup.find("span", class_="a-icon-alt")
        product["rating"] = _clean_rating(
            rating_tag.get_text() if rating_tag else ""
        ) or 0.0

        # Review count
        review_count_tag = soup.find("span", id="acrCustomerReviewText")
        product["review_count"] = _clean_int(
            review_count_tag.get_text() if review_count_tag else ""
        ) or 0

        # Rating breakdown (1-5 stars)
        product["rating_breakdown"] = _parse_rating_breakdown(soup)

        # BSR
        product["bsr"], product["bsr_category"] = _parse_bsr(soup)

        # Images
        product["image_urls"] = _parse_images(soup)
        product["image_url"] = product["image_urls"][0] if product["image_urls"] else None

        # Bullet points (key features)
        product["bullet_points"] = _parse_bullets(soup)

        # Variants (size, colour, etc.)
        product["variants"] = _parse_variants(soup)

        # Best seller colours derived from variant data
        product["best_seller_colors"] = _extract_best_seller_colors(product["variants"])

        # Sellers / buy box info
        product["sellers"], product["seller_count"] = _parse_sellers(soup)
        product["fulfilled_by_platform"] = _is_fba(soup)

        # Stock
        product["in_stock"] = _parse_stock(soup)
        availability_tag = soup.find("div", id="availability")
        product["stock_estimate"] = (
            availability_tag.get_text(strip=True) if availability_tag else None
        )

        # Listing quality signals
        product["has_a_plus"] = bool(soup.find("div", id="aplus") or soup.find("div", id="aplusBrandStory_feature_div"))
        product["has_video"]  = bool(soup.find("div", id="videoBlock_feature_div"))

        # Category
        breadcrumb = soup.find("div", id="wayfinding-breadcrumbs_feature_div")
        if breadcrumb:
            crumbs = [a.get_text(strip=True) for a in breadcrumb.find_all("a")]
            product["category"]    = crumbs[0] if crumbs else None
            product["subcategory"] = crumbs[-1] if len(crumbs) > 1 else None

        # Date first available
        product["date_first_available"] = _parse_date_first_available(soup)

        # URL
        product["platform_url"] = f"https://www.amazon.in/dp/{asin}"

    except Exception as e:
        logger.error(f"Error parsing Amazon product {asin}: {e}")
        if not product.get("title"):
            return None     # incomplete parse — don't return garbage

    return product


def _parse_rating_breakdown(soup: BeautifulSoup) -> dict:
    breakdown = {}
    for star in range(1, 6):
        selector = soup.find("td", class_=re.compile(f"a-text-right.*"))
        # Amazon's rating histogram table
    hist = soup.find("table", id="histogramTable")
    if hist:
        rows = hist.find_all("tr")
        for i, row in enumerate(rows[:5], 1):
            pct_span = row.find("span", class_="a-size-base")
            if pct_span:
                pct = _clean_int(pct_span.get_text())
                breakdown[str(6 - i)] = pct or 0
    return breakdown


def _parse_bsr(soup: BeautifulSoup) -> tuple[Optional[int], Optional[str]]:
    bsr_section = soup.find("th", string=re.compile(r"Best Sellers Rank", re.I))
    if bsr_section:
        bsr_td = bsr_section.find_next_sibling("td")
        if bsr_td:
            text = bsr_td.get_text()
            match = re.search(r"#([\d,]+)\s+in\s+([^(#\n]+)", text)
            if match:
                return _clean_int(match.group(1)), match.group(2).strip()
    return None, None


def _parse_images(soup: BeautifulSoup) -> list[str]:
    urls = []
    img_block = soup.find("div", id="imgTagWrapperId") or soup.find("div", id="altImages")
    if img_block:
        for img in img_block.find_all("img"):
            src = img.get("data-old-hires") or img.get("src", "")
            if src and "images/I/" in src and src not in urls:
                # Convert thumbnail URL to high-res
                hi_res = re.sub(r"\._[A-Z0-9_,]+_\.", ".", src)
                urls.append(hi_res)
    return urls[:8]     # max 8 images


def _parse_bullets(soup: BeautifulSoup) -> list[str]:
    bullets = []
    feature_div = soup.find("div", id="feature-bullets")
    if feature_div:
        for li in feature_div.find_all("li"):
            text = li.get_text(strip=True)
            if text and len(text) > 5:
                bullets.append(text)
    return bullets[:10]


def _parse_variants(soup: BeautifulSoup) -> list[dict]:
    """
    Extracts product variants (colour, size, etc.) from the variation swatches.
    Each variant includes its own ASIN if available.
    """
    variants = []
    variation_section = soup.find("div", id="variation_color_name") or \
                        soup.find("div", id="variation_size_name")
    if not variation_section:
        return variants

    for item in variation_section.find_all("li"):
        name = item.get("title", "") or item.get_text(strip=True)
        asin = item.get("data-defaultasin", "")
        if name:
            variants.append({
                "name":         name.strip(),
                "asin":         asin or None,
                "price":        None,   # requires separate scrape
                "rating":       None,
                "review_count": None,
                "in_stock":     "unavailable" not in item.get("class", []),
            })
    return variants


def _extract_best_seller_colors(variants: list[dict]) -> list[dict]:
    """
    From the variant list, identifies colour variants.
    Returns them sorted — most reviews first.
    NOTE: review counts per colour require the reviews page scrape.
    This gives the list; review_count gets filled by parse_reviews_page.
    """
    colour_keywords = {
        "red", "blue", "green", "black", "white", "yellow", "pink",
        "purple", "orange", "grey", "gray", "brown", "navy", "beige",
        "gold", "silver", "multicolor", "multi"
    }
    colors = []
    for v in variants:
        name_lower = v["name"].lower()
        if any(kw in name_lower for kw in colour_keywords):
            colors.append({
                "color":                        v["name"],
                "asin":                         v.get("asin"),
                "review_count":                 0,      # filled later
                "rating":                       0.0,
                "percentage_of_total_reviews":  0.0,
            })
    return colors


def _parse_sellers(soup: BeautifulSoup) -> tuple[list[dict], int]:
    sellers = []
    # Sold by text
    sold_by = soup.find("span", string=re.compile(r"Sold by", re.I))
    if sold_by:
        seller_link = sold_by.find_next("a")
        if seller_link:
            sellers.append({
                "seller_name":   seller_link.get_text(strip=True),
                "price":         0,
                "fulfilled_by":  "seller",
            })
    return sellers, len(sellers)


def _is_fba(soup: BeautifulSoup) -> bool:
    fulfilled = soup.find(string=re.compile(r"Fulfilled by Amazon", re.I))
    return bool(fulfilled)


def _parse_stock(soup: BeautifulSoup) -> bool:
    out_of_stock = soup.find(string=re.compile(r"Currently unavailable|Out of Stock", re.I))
    return not bool(out_of_stock)


def _parse_date_first_available(soup: BeautifulSoup) -> Optional[str]:
    date_row = soup.find("th", string=re.compile(r"Date First Available", re.I))
    if date_row:
        date_td = date_row.find_next_sibling("td")
        return date_td.get_text(strip=True) if date_td else None
    return None


# ── Reviews page ───────────────────────────────────────────────────────────

def parse_reviews_page(html: str) -> dict:
    """
    Parses Amazon.in reviews page.
    Extracts: overall rating, count, breakdown, and colour-filtered review counts.
    The colour breakdown is what powers BestSellerColor — unique to Stoma.
    """
    if not html:
        return {}

    soup = BeautifulSoup(html, "html.parser")
    result = {
        "total_reviews":     0,
        "average_rating":    0.0,
        "rating_breakdown":  {},
        "color_breakdown":   [],   # [{color, count}]
    }

    # Total reviews
    total_tag = soup.find("span", attrs={"data-hook": "total-review-count"})
    if total_tag:
        result["total_reviews"] = _clean_int(total_tag.get_text()) or 0

    # Average rating
    avg_tag = soup.find("span", attrs={"data-hook": "rating-out-of-text"})
    if avg_tag:
        result["average_rating"] = _clean_rating(avg_tag.get_text()) or 0.0

    # Colour filter counts — Amazon shows review counts per colour option
    # These are in the filter sidebar
    color_section = soup.find("span", string=re.compile(r"Color", re.I))
    if color_section:
        color_list = color_section.find_parent("div")
        if color_list:
            for link in color_list.find_all("a"):
                text = link.get_text(strip=True)
                count_match = re.search(r"\((\d+)\)", text)
                color_name = re.sub(r"\s*\(\d+\)", "", text).strip()
                if color_name and count_match:
                    result["color_breakdown"].append({
                        "color": color_name,
                        "count": int(count_match.group(1)),
                    })

    # Calculate percentage_of_total_reviews for each colour
    total = result["total_reviews"] or 1
    for c in result["color_breakdown"]:
        c["percentage"] = round(c["count"] / total, 4)

    # Sort by count desc
    result["color_breakdown"].sort(key=lambda x: x["count"], reverse=True)

    return result
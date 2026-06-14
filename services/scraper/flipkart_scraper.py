"""
services/scraper/flipkart_scraper.py
------------------------------------
Parses Flipkart HTML into Stoma's standardized product dictionary format.
Uses the 'asin' key to store Flipkart's FSN (Flipkart Serial Number) so it 
works seamlessly with the existing database.
"""

import re
from typing import Optional
from bs4 import BeautifulSoup, Tag
from logs.logger import get_logger

logger = get_logger(__name__)

def _clean_price(text: str) -> Optional[float]:
    if not text: return None
    cleaned = re.sub(r"[₹,\s\xa0]", "", text.strip())
    try: return float(cleaned)
    except ValueError: return None

def _clean_int(text: str) -> Optional[int]:
    if not text: return None
    cleaned = re.sub(r"[^0-9]", "", text.strip())
    try: return int(cleaned) if cleaned else None
    except ValueError: return None

def _clean_rating(text: str) -> Optional[float]:
    if not text: return None
    match = re.search(r"(\d+\.?\d*)", text.strip())
    return float(match.group(1)) if match else None

def parse_search_results(html: str) -> list[dict]:
    if not html:
        logger.error("parse_search_results: received empty HTML from Flipkart")
        return []

    soup = BeautifulSoup(html, "html.parser")
    logger.info(f"Parsing Flipkart HTML of length {len(html)}")

    # Strategy 1: Standard Flipkart Grid/List items (usually div with data-id)
    result_items = soup.find_all("div", attrs={"data-id": True})
    logger.info(f"Strategy 1 (data-id): {len(result_items)} items")

    if not result_items:
        logger.error("Flipkart strategy failed. Check Bright Data targeting.")
        return []

    products = []
    for item in result_items:
        try:
            product = _parse_search_item(item)
            if product and product.get("asin") and product.get("title"):
                products.append(product)
        except Exception as e:
            logger.warning(f"Failed to parse Flipkart search result item: {e}")
            continue

    logger.info(f"Parsed {len(products)} products from Flipkart")
    return products

def _parse_search_item(item: Tag) -> Optional[dict]:
    # Flipkart's FSN is equivalent to Amazon's ASIN
    fsn = item.get("data-id", "").strip()
    if not fsn or len(fsn) < 5:
        return None

    # Title (Flipkart uses different classes for list vs grid views)
    title = ""
    for selector in [
        lambda: item.find("div", class_=re.compile(r"_4rR01T|KzDlHZ")), # List view
        lambda: item.find("a", class_=re.compile(r"IRpwTa|s1Q9rs|WKTcLC")), # Grid view
    ]:
        tag = selector()
        if tag:
            title = tag.get_text(strip=True)
            if title: break

    if not title:
        return None

    # Price
    price = None
    price_tag = item.find("div", class_=re.compile(r"_30jeq3|Nx9bqj"))
    if price_tag:
        price = _clean_price(price_tag.get_text())

    # Original Price
    original_price = None
    orig_tag = item.find("div", class_=re.compile(r"_3I9_wc|yRaY8j"))
    if orig_tag:
        original_price = _clean_price(orig_tag.get_text())

    # Discount Percentage
    discount_pct = None
    disc_tag = item.find("div", class_=re.compile(r"_3Ay6Sb|UkUFwK"))
    if disc_tag:
        discount_pct = _clean_int(disc_tag.get_text())

    # Rating
    rating_tag = item.find("div", class_=re.compile(r"_3LWZlK|XQDdHH"))
    rating = _clean_rating(rating_tag.get_text() if rating_tag else "") or 0.0

    # Review Count
    review_count = 0
    review_tag = item.find("span", class_=re.compile(r"_2_R_DZ|Wphh3N"))
    if review_tag:
        # Format is usually "1,234 Ratings & 56 Reviews" or "(1,234)"
        rev_text = review_tag.get_text().split('&')[0]
        review_count = _clean_int(rev_text) or 0

    # Image
    img_tag = item.find("img", class_=re.compile(r"_396cs4|_2r_T1I|DByuf4"))
    image_url = img_tag.get("src") if img_tag else None

    # URL
    link_tag = item.find("a", class_=re.compile(r"_1fQZEK|IRpwTa|_2rpwqI|CGtC98"))
    path = link_tag.get("href") if link_tag else f"/p/item?pid={fsn}"
    platform_url = f"https://www.flipkart.com{path.split('?')[0]}?pid={fsn}"

    # Brand (Flipkart sometimes puts brand in a separate div in grid view)
    brand = None
    brand_tag = item.find("div", class_=re.compile(r"_2WkVRV|syl9yP"))
    if brand_tag:
        brand = brand_tag.get_text(strip=True)

    return {
        "asin":           fsn,  # Mapped to ASIN for db compatibility
        "platform":       "flipkart",
        "title":          title,
        "brand":          brand or "Generic",
        "image_url":      image_url,
        "price":          price or 0.0,
        "original_price": original_price,
        "discount_pct":   discount_pct,
        "rating":         rating,
        "review_count":   review_count,
        "bsr":            None, # Flipkart does not expose BSR
        "sponsored":      bool(item.find("div", string=re.compile(r"Ad", re.I))),
        "platform_url":   platform_url,
    }

def parse_product_page(html: str, fsn: str) -> Optional[dict]:
    """Basic implementation for Flipkart Detail Pages"""
    if not html: return None
    soup = BeautifulSoup(html, "html.parser")
    
    product = {"asin": fsn, "platform": "flipkart"}
    try:
        title_tag = soup.find("span", class_="B_NuCI") or soup.find("span", class_="VU-ZEz")
        product["title"] = title_tag.get_text(strip=True) if title_tag else ""
        
        price_tag = soup.find("div", class_=re.compile(r"_30jeq3|Nx9bqj"))
        product["price"] = _clean_price(price_tag.get_text() if price_tag else "") or 0.0
        
        rating_tag = soup.find("div", class_=re.compile(r"_3LWZlK|XQDdHH"))
        product["rating"] = _clean_rating(rating_tag.get_text() if rating_tag else "") or 0.0
        
        product["bsr"] = None
        product["image_urls"] = []
        product["variants"] = []
        product["platform_url"] = f"https://www.flipkart.com/p/item?pid={fsn}"
        
    except Exception as e:
        logger.error(f"Error parsing Flipkart product {fsn}: {e}")
        if not product.get("title"):
            return None
            
    return product
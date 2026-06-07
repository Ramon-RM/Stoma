"""
routes/debug_scraper.py — TEMPORARY DIAGNOSTIC TOOL
Delete this file after product finder is confirmed working.

Add to main.py:
  from routes import auth, product_finder, debug_scraper
  app.include_router(debug_scraper.router)
"""

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
from services.auth.dependencies import get_current_user
from services.scraper.brightdata_client import scrape_amazon_search
from services.scraper.amazon_scraper import parse_search_results
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/debug", tags=["debug"])


@router.get("/scraper-test")
async def scraper_test(current_user: dict = Depends(get_current_user)):
    """
    Tests the full scrape+parse pipeline.
    Visit: stoma.onrender.com/debug/scraper-test (must be logged in via Bearer token)
    Or use the debug page at appstoma.site/debug
    """
    logger.info("Debug scraper test called")
    
    html = await scrape_amazon_search("yoga mat", page=1)
    
    if not html:
        return {
            "status": "FAILED",
            "step": "bright_data",
            "error": "Bright Data returned None. Check BRIGHTDATA_API_KEY and BRIGHTDATA_ZONE_AMAZON in Render env.",
            "html_received": False,
            "products_parsed": 0,
        }
    
    logger.info(f"Got HTML length={len(html)}")
    products = parse_search_results(html)
    
    # Get page title to detect CAPTCHA
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    title = soup.find("title")
    page_title = title.text if title else "no title tag found"
    
    return {
        "status": "OK" if products else "PARSED_BUT_EMPTY",
        "html_received": True,
        "html_length": len(html),
        "page_title": page_title,
        "products_parsed": len(products),
        "first_product": products[0] if products else None,
        "html_first_500": html[:500],
        "diagnosis": (
            "Working correctly" if products
            else "CAPTCHA detected — enable Premium Domains in Bright Data zone" if "robot" in page_title.lower() or "captcha" in html[:1000].lower()
            else "Parser selectors don't match Amazon.in HTML — check Render logs for Strategy lines"
        ),
    }


@router.get("/raw-html", response_class=HTMLResponse)
async def raw_html(current_user: dict = Depends(get_current_user)):
    """Returns raw HTML from Bright Data — view in browser to see what Amazon returned."""
    html = await scrape_amazon_search("yoga mat", page=1)
    return HTMLResponse(content=html or "<h1>Bright Data returned no HTML</h1>")
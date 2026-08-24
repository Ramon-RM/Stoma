"""
workers/bestseller_refresh.py
--------------------------------
Daily background job — THIS is what makes Trending Intelligence real.

Runs once every 24 hours, independent of any user question. Scrapes all
configured categories via Bright Data's live bestseller endpoint, and
writes each day's snapshot with bsr_rank_prev carried forward from
yesterday's row for the same ASIN — so rank_change becomes a real,
evidence-backed number instead of always null.

Without this running daily, "trending" has no meaning — it's just today's
single snapshot. This job is what turns raw Bright Data pulls into an
actual trending signal over time.

Schedule this via workers/scheduler.py (APScheduler), once daily,
ideally early morning IST before sellers start their day.
"""

from datetime import date, timedelta
from config.database import get_service_client
from services.scraper.brightdata_client import scrape_bestseller_dataset
from logs.logger import get_logger

logger = get_logger(__name__)

# Same URLs used by services/trending/intelligence.py — kept identical so
# the daily job and the on-demand query path never drift out of sync.
AMAZON_IN_BESTSELLER_URLS: dict[str, str] = {
    "baby_products":         "https://www.amazon.in/gp/bestsellers/baby",
    "bags_luggage":          "https://www.amazon.in/gp/bestsellers/luggage",
    "beauty":                "https://www.amazon.in/gp/bestsellers/beauty",
    "books":                 "https://www.amazon.in/gp/bestsellers/books",
    "automotive":            "https://www.amazon.in/gp/bestsellers/automotive",
    "clothing":              "https://www.amazon.in/gp/bestsellers/apparel",
    "computers":             "https://www.amazon.in/gp/bestsellers/computers",
    "audio_video":           "https://www.amazon.in/gp/bestsellers/electronics",
    "tools_hardware":        "https://www.amazon.in/gp/bestsellers/garden",
    "health_personal_care":  "https://www.amazon.in/gp/bestsellers/hpc",
    "home_kitchen":          "https://www.amazon.in/gp/bestsellers/kitchen",
    "furniture":             "https://www.amazon.in/gp/bestsellers/home-improvement",
    "sports_fitness":        "https://www.amazon.in/gp/bestsellers/sports",
    "launchpad":             "https://www.amazon.in/gp/bestsellers/boost",
    "renewed":               "https://www.amazon.in/gp/bestsellers/amazon-renewed",
    "industrial_scientific": "https://www.amazon.in/gp/bestsellers/industrial",
}

SCRAPE_LIMIT_PER_CATEGORY = 100  # Amazon bestseller lists top out at ~100 anyway


async def run_daily_bestseller_refresh() -> dict:
    """
    Scrapes every category once, writes today's snapshot with rank_change
    computed against yesterday's row for the same ASIN.
    Returns a summary dict for logging/monitoring.
    """
    db = get_service_client()
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    summary = {"categories_processed": 0, "rows_written": 0, "categories_failed": []}

    for category, url in AMAZON_IN_BESTSELLER_URLS.items():
        try:
            # Skip if we already ran today (e.g. worker restarted mid-run)
            existing = (
                db.table("bestseller_snapshots")
                .select("id", count="exact")
                .eq("category", category)
                .eq("snapshot_date", today)
                .execute()
            )
            if existing.count and existing.count > 0:
                logger.info(f"Bestseller refresh: '{category}' already done today, skipping")
                summary["categories_processed"] += 1
                continue

            raw_rows = await scrape_bestseller_dataset(url, limit=SCRAPE_LIMIT_PER_CATEGORY)
            if not raw_rows:
                logger.warning(f"Bestseller refresh: '{category}' returned no data")
                summary["categories_failed"].append(category)
                continue

            # Pull yesterday's ranks for this category to carry forward
            prev_res = (
                db.table("bestseller_snapshots")
                .select("asin, bsr_rank")
                .eq("category", category)
                .eq("snapshot_date", yesterday)
                .execute()
            )
            prev_rank_map = {r["asin"]: r["bsr_rank"] for r in (prev_res.data or [])}

            rows = []
            for idx, item in enumerate(raw_rows, start=1):
                asin = item.get("asin") or item.get("product_id") or item.get("id")
                if not asin:
                    continue
                title = item.get("title", "")
                rows.append({
                    "asin": asin,
                    "platform": "amazon",
                    "title": title,
                    "brand": item.get("brand"),
                    "category": category,
                    "subcategory": item.get("subcategory") or item.get("category_name"),
                    "color": _extract_color(title),
                    "price": _to_float(item.get("final_price") or item.get("price") or item.get("initial_price")),
                    "rating": _to_float(item.get("rating")),
                    "review_count": _to_int(item.get("reviews_count") or item.get("review_count")) or 0,
                    "bsr_rank": _to_int(item.get("rank")) or idx,
                    "bsr_rank_prev": prev_rank_map.get(asin),  # ← THIS is the piece that was missing
                    "image_url": item.get("image_url") or item.get("image"),
                    "platform_url": item.get("url") or f"https://www.amazon.in/dp/{asin}",
                    "snapshot_date": today,
                })

            if rows:
                db.table("bestseller_snapshots").insert(rows).execute()
                summary["rows_written"] += len(rows)
                logger.info(f"Bestseller refresh: '{category}' -> {len(rows)} rows, "
                            f"{sum(1 for r in rows if r['bsr_rank_prev'] is not None)} with prior-day comparison")

            summary["categories_processed"] += 1

        except Exception as e:
            logger.error(f"Bestseller refresh failed for '{category}': {e}")
            summary["categories_failed"].append(category)

    logger.info(f"Bestseller daily refresh complete: {summary}")
    return summary


_COLOR_KEYWORDS = [
    "black", "white", "red", "blue", "green", "yellow", "pink", "purple",
    "orange", "grey", "gray", "brown", "navy", "beige", "gold", "silver",
    "maroon", "teal", "multicolor", "multi",
]


def _extract_color(title: str) -> str | None:
    if not title:
        return None
    lower = title.lower()
    for c in _COLOR_KEYWORDS:
        if c in lower:
            return c
    return None


def _to_float(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _to_int(v) -> int | None:
    try:
        return int(float(v)) if v not in (None, "") else None
    except (ValueError, TypeError):
        return None
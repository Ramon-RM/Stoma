"""
services/trending/intelligence.py
------------------------------------
Trending Intelligence — pay-per-scrape, live version.

Handles open-ended seller questions:
  - "Which category is trending for Diwali?"
  - "What colour of yoga mats is trending right now?"
  - "Most popular products under ₹500"
  - "Best budget kitchen products right now"
  - literally anything — the AI extracts category + optional price/keyword
    constraints, we scrape real live data, AI picks the final 5 from real rows.

Flow:
  1. AI (Groq) reads the question, decides which categories are relevant,
     and extracts any price/keyword constraints mentioned.
  2. Cache check (today's date) — reuse if already scraped today.
  3. If not cached, live-scrape via Bright Data's synchronous bestseller
     discover endpoint, store as today's snapshot.
  4. AI picks final 5 from REAL scraped rows only — applying any price/
     keyword constraints as a hard filter before the AI even sees them,
     so it physically cannot violate a stated budget constraint.
"""

import json
from datetime import date
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import TRENDING_INTEL_RESULTS_PER_QUERY, AMAZON_REFERRAL_FEES
from services.trending.groq_client import ask_groq_json
from services.scraper.brightdata_client import scrape_bestseller_dataset
from models.trending import TrendingQueryResponse, TrendingProduct
from logs.logger import get_logger

logger = get_logger(__name__)

MAX_CATEGORIES_PER_QUERY = 4
SCRAPE_LIMIT_PER_CATEGORY = 60

ALL_CATEGORY_SLUGS = [c for c in AMAZON_REFERRAL_FEES.keys() if c != "default"]

# Real Amazon.in bestseller category URLs — verified manually, not guessed.
# Add more here as you confirm them via amazon.in/gp/bestsellers/ in-browser.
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

    # Not in AMAZON_REFERRAL_FEES yet — new slugs, added here for trending only
    "launchpad":             "https://www.amazon.in/gp/bestsellers/boost",
    "renewed":               "https://www.amazon.in/gp/bestsellers/amazon-renewed",
    "industrial_scientific": "https://www.amazon.in/gp/bestsellers/industrial",
}


async def answer_trending_query(user_id: str, question: str, category_filter: Optional[str]) -> TrendingQueryResponse:
    plan = await _plan_query(question, category_filter)
    if not plan or not plan.get("categories"):
        return TrendingQueryResponse(
            question=question,
            answer="Couldn't figure out which categories to check for that question — "
                   "try naming a category, a product type, or a price range.",
            products=[],
            credits_used=0,
        )

    categories = [c for c in plan["categories"][:MAX_CATEGORIES_PER_QUERY] if c in AMAZON_IN_BESTSELLER_URLS]
    if not categories:
        return TrendingQueryResponse(
            question=question,
            answer="That category isn't covered by live data yet — try a broader or different category.",
            products=[],
            credits_used=0,
        )

    reasoning = plan.get("reasoning", "")
    max_price = plan.get("max_price")     # e.g. "under ₹500" -> 500
    min_price = plan.get("min_price")
    keyword = plan.get("keyword")          # e.g. "yoga mat" mentioned specifically

    all_rows: list[dict] = []
    for cat in categories:
        rows = await _get_or_scrape_category(cat)
        all_rows.extend(rows)

    if not all_rows:
        return TrendingQueryResponse(
            question=question,
            answer="Live data pull didn't return results for those categories right now — please try again shortly.",
            products=[],
            credits_used=0,
        )

    # Hard filter BEFORE the AI sees the rows — guarantees constraints like
    # "under ₹500" can never be violated by the AI's picks, since rows that
    # don't qualify are removed here, not left to the model's judgement.
    filtered_rows = _apply_constraints(all_rows, max_price, min_price, keyword)
    if not filtered_rows:
        return TrendingQueryResponse(
            question=question,
            answer="No live products matched that constraint right now — try a wider price range or different category.",
            products=[],
            credits_used=0,
        )

    final = await _select_final_answer(question, reasoning, filtered_rows)
    if not final:
        return TrendingQueryResponse(
            question=question, answer="Analysis failed — please try again.",
            products=[], credits_used=0,
        )

    products = _build_products_from_selection(filtered_rows, final.get("selected_asins", []))
    answer_text = final.get("answer", "").strip() or reasoning or "Here's what the data shows."

    _log_query(user_id, question, answer_text, ",".join(categories), [p.asin for p in products])

    return TrendingQueryResponse(
        question=question,
        answer=answer_text,
        category_focus=categories[0] if categories else None,
        subcategory_focus=None,
        products=products,
        credits_used=30,
    )


# ── Step 1: AI plans categories + extracts any price/keyword constraints ────

async def _plan_query(question: str, category_filter: Optional[str]) -> Optional[dict]:
    system_prompt = (
        "You are Sellsi's Amazon India market analyst. A seller asks ANYTHING about "
        "products, trends, or categories — could be about seasons/festivals, price "
        "budgets, specific product types, colours, or general 'what's popular' "
        "questions. Extract what they actually want. Today is " + date.today().isoformat() + ". "
        "Respond ONLY as JSON: "
        '{"categories": ["slug1","slug2"], '
        '"reasoning": "1-3 sentences on why these categories/context (festival, season, budget)", '
        '"max_price": null or a number if they mention a price ceiling (e.g. "under 500" -> 500), '
        '"min_price": null or a number if they mention a price floor, '
        '"keyword": null or a specific product type/colour mentioned (e.g. "yoga mat", "black")}. '
        f"Valid category slugs (pick ONLY from this list): {', '.join(ALL_CATEGORY_SLUGS)}. "
        "Pick 1 to 4 categories most relevant to the question — if the question names "
        "a specific product (e.g. 'yoga mats'), pick the category it most likely belongs to."
    )
    user_prompt = json.dumps({"question": question, "forced_category": category_filter})
    return await ask_groq_json(system_prompt, user_prompt)


# ── Step 2/3: cache-first, scrape-live-if-needed ─────────────────────────────

async def _get_or_scrape_category(category: str) -> list[dict]:
    """
    Reads from cache only — never scrapes live during a user's question.
    Live scraping happens exclusively via the daily worker (bestseller_refresh.py).
    Falls back to the most recent available snapshot if today's hasn't run yet.
    """
    rows = _read_today_cache(category)
    if rows:
        logger.info(f"Trending: cache hit for '{category}' ({len(rows)} rows)")
        return rows

    logger.info(f"No snapshot for '{category}' today — falling back to most recent available")
    return _read_latest_cache(category)


def _read_latest_cache(category: str) -> list[dict]:
    try:
        db = get_anon_client()
        res = (
            db.table("bestseller_snapshots")
            .select("*")
            .eq("category", category)
            .order("snapshot_date", desc=True)
            .limit(SCRAPE_LIMIT_PER_CATEGORY)
            .execute()
        )
        return res.data or []
    except Exception as e:
        logger.warning(f"Latest cache read failed for {category}: {e}")
        return []


def _read_today_cache(category: str) -> list[dict]:
    try:
        db = get_anon_client()
        today = date.today().isoformat()
        res = (
            db.table("bestseller_snapshots")
            .select("*")
            .eq("category", category)
            .eq("snapshot_date", today)
            .limit(SCRAPE_LIMIT_PER_CATEGORY)
            .execute()
        )
        return res.data or []
    except Exception as e:
        logger.warning(f"Cache read failed for {category}: {e}")
        return []


_COLOR_KEYWORDS = [
    "black", "white", "red", "blue", "green", "yellow", "pink", "purple",
    "orange", "grey", "gray", "brown", "navy", "beige", "gold", "silver",
    "maroon", "teal", "multicolor", "multi",
]


def _extract_color(title: str) -> Optional[str]:
    if not title:
        return None
    lower = title.lower()
    for c in _COLOR_KEYWORDS:
        if c in lower:
            return c
    return None


def _normalise_and_cache(category: str, raw_rows: list[dict]) -> list[dict]:
    today = date.today().isoformat()
    rows = []
    for idx, item in enumerate(raw_rows, start=1):
        asin = item.get("asin") or item.get("product_id") or item.get("id")
        if not asin:
            continue
        title = item.get("title", "")
        rows.append({
            "asin": asin, "platform": "amazon", "title": title,
            "brand": item.get("brand"), "category": category,
            "subcategory": item.get("subcategory") or item.get("category_name"),
            "color": _extract_color(title),
            "price": _to_float(item.get("final_price") or item.get("price") or item.get("initial_price")),
            "rating": _to_float(item.get("rating")),
            "review_count": _to_int(item.get("reviews_count") or item.get("review_count")) or 0,
            "bsr_rank": _to_int(item.get("rank") or item.get("bsr")) or idx,
            "bsr_rank_prev": None,
            "image_url": item.get("image_url") or item.get("image"),
            "platform_url": item.get("url") or f"https://www.amazon.in/dp/{asin}",
            "snapshot_date": today,
        })

    if rows:
        try:
            db = get_service_client()
            db.table("bestseller_snapshots").insert(rows).execute()
        except Exception as e:
            logger.warning(f"Bestseller cache write failed (non-fatal): {e}")

    return rows


def _to_float(v) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _to_int(v) -> Optional[int]:
    try:
        return int(float(v)) if v not in (None, "") else None
    except (ValueError, TypeError):
        return None


# ── Hard constraint filter — applied BEFORE the AI ever sees the rows ───────

def _apply_constraints(
    rows: list[dict], max_price: Optional[float], min_price: Optional[float], keyword: Optional[str]
) -> list[dict]:
    filtered = rows
    if max_price is not None:
        filtered = [r for r in filtered if r.get("price") and r["price"] <= max_price]
    if min_price is not None:
        filtered = [r for r in filtered if r.get("price") and r["price"] >= min_price]
    if keyword:
        kw = keyword.lower()
        filtered = [r for r in filtered if kw in (r.get("title") or "").lower()]
    return filtered


# ── Step 4: AI picks final answer from real, already-filtered rows only ─────

async def _select_final_answer(question: str, reasoning: str, rows: list[dict]) -> Optional[dict]:
    compact = [
        {
            "asin": r["asin"], "title": r["title"][:100], "category": r["category"],
            "price": r.get("price"), "rating": r.get("rating"),
            "review_count": r.get("review_count"), "bsr_rank": r.get("bsr_rank"),
            "color": r.get("color"),
        }
        for r in rows[:200]
    ]

    system_prompt = (
        "You are Stoma's Amazon India analyst. You are given real scraped best-seller rows, "
        "already filtered to match the seller's stated constraints (price/keyword). Answer "
        "using ONLY this data — never invent an ASIN or fact not present. "
        f"Select exactly {TRENDING_INTEL_RESULTS_PER_QUERY} of the strongest ASINs (best "
        "combination of low bsr_rank, high rating, strong review_count, relevance). "
        'Respond ONLY as JSON: {"answer": "3-5 sentence direct answer, India-focused", '
        '"selected_asins": ["asin1","asin2","asin3","asin4","asin5"]}'
    )
    user_prompt = json.dumps({
        "question": question, "context_reasoning": reasoning, "rows": compact,
    }, ensure_ascii=False)
    return await ask_groq_json(system_prompt, user_prompt)


def _build_products_from_selection(all_rows: list[dict], selected_asins: list[str]) -> list[TrendingProduct]:
    row_map = {r["asin"]: r for r in all_rows}
    products = []
    for asin in selected_asins[:TRENDING_INTEL_RESULTS_PER_QUERY]:
        r = row_map.get(asin)
        if not r:
            continue
        products.append(TrendingProduct(
            asin=r["asin"], title=r.get("title", ""), brand=r.get("brand"),
            category=r.get("category", ""), subcategory=r.get("subcategory"),
            color=r.get("color"), price=r.get("price"), rating=r.get("rating"),
            review_count=r.get("review_count", 0), bsr_rank=r.get("bsr_rank"),
            rank_change=None, image_url=r.get("image_url"), platform_url=r.get("platform_url"),
            why_trending=None,
        ))
    return products


def _log_query(user_id: str, question: str, answer: str, categories: str, asins: list[str]) -> None:
    try:
        db = get_service_client()
        db.table("trending_intel_queries").insert({
            "user_id": user_id, "question": question, "answer_summary": answer[:500],
            "category_used": categories, "asins_returned": asins,
        }).execute()
    except Exception as e:
        logger.warning(f"Trending query log failed (non-fatal): {e}")
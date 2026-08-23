"""
services/trending/intelligence.py
------------------------------------
Trending Intelligence — pay-per-scrape version.

Flow:
  1. AI (Groq) reads the user's question and decides WHICH categories are
     relevant and WHY (e.g. "next month is September -> Big Billion Days /
     festive season in India -> home_kitchen, beauty, electronics").
  2. We check bestseller_snapshots cache first (today's date) — if we
     already scraped that category today, reuse it, don't pay again.
  3. If not cached, we trigger a LIVE filtered Bright Data scrape for each
     category the AI picked (capped, so cost stays controlled) and store
     the results in bestseller_snapshots as today's snapshot.
  4. AI reasons over the real scraped rows and picks the final 5
     categories OR 5 products (depending on what the user asked), with a
     short "why" for each. AI never invents ASINs or categories — it can
     only pick from what was actually scraped.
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

# Cap how many categories we'll actually scrape per query — controls cost.
MAX_CATEGORIES_PER_QUERY = 4
SCRAPE_LIMIT_PER_CATEGORY = 60

ALL_CATEGORY_SLUGS = [c for c in AMAZON_REFERRAL_FEES.keys() if c != "default"]


async def answer_trending_query(user_id: str, question: str, category_filter: Optional[str]) -> TrendingQueryResponse:
    # Step 1 — AI decides which categories are relevant to the question
    plan = await _plan_categories(question, category_filter)
    if not plan or not plan.get("categories"):
        return TrendingQueryResponse(
            question=question,
            answer="Couldn't figure out which categories to check for that question — "
                   "try naming a category or asking about a specific season/festival.",
            products=[],
            credits_used=0,
        )

    categories = plan["categories"][:MAX_CATEGORIES_PER_QUERY]
    reasoning = plan.get("reasoning", "")
    wants_products = plan.get("wants_products", True)

    # Step 2 & 3 — get real data, cache or scrape live
    all_rows: list[dict] = []
    for cat in categories:
        rows = await _get_or_scrape_category(cat)
        all_rows.extend(rows)

    if not all_rows:
        return TrendingQueryResponse(
            question=question,
            answer="Live data pull didn't return results for those categories right now — "
                   "please try again in a moment.",
            products=[],
            credits_used=0,
        )

    # Step 4 — AI picks the final 5 + writes the answer, grounded only in real rows
    final = await _select_final_answer(question, reasoning, all_rows, wants_products)
    if not final:
        return TrendingQueryResponse(
            question=question,
            answer="Analysis failed — please try again.",
            products=[],
            credits_used=0,
        )

    products = _build_products_from_selection(all_rows, final.get("selected_asins", []))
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


# ── Step 1: AI plans which categories to check ───────────────────────────────

async def _plan_categories(question: str, category_filter: Optional[str]) -> Optional[dict]:
    system_prompt = (
        "You are Stoma's Amazon India market analyst. A seller asks a question about "
        "what's trending or about to trend. You must pick which Amazon categories to "
        "investigate to answer it — using real-world context (upcoming Indian festivals: "
        "Diwali, Big Billion Days, Republic Day, Holi, wedding season, back-to-school, "
        "monsoon, summer) and today being " + date.today().isoformat() + ". "
        "Respond ONLY as JSON: "
        '{"categories": ["slug1","slug2"], "reasoning": "1-3 sentences explaining WHY these '
        'categories, referencing the season/festival/context", "wants_products": true}. '
        "Set wants_products to false if the user is asking about categories/sub-niches in "
        "general terms rather than specific products. "
        f"Valid category slugs (pick ONLY from this list): {', '.join(ALL_CATEGORY_SLUGS)}. "
        "Pick 1 to 4 categories max, the ones most relevant to the question."
    )
    user_prompt = json.dumps({"question": question, "forced_category": category_filter})

    return await ask_groq_json(system_prompt, user_prompt)


# ── Step 2/3: cache-first, scrape-live-if-needed ─────────────────────────────

async def _get_or_scrape_category(category: str) -> list[dict]:
    cached = _read_today_cache(category)
    if cached:
        logger.info(f"Trending: cache hit for '{category}' ({len(cached)} rows)")
        return cached

    logger.info(f"Trending: live scraping '{category}' — pay-per-record")
    raw = await scrape_bestseller_dataset(category, limit=SCRAPE_LIMIT_PER_CATEGORY)
    if not raw:
        return []

    rows = _normalise_and_cache(category, raw)
    return rows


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
            "asin": asin,
            "platform": "amazon",
            "title": title,
            "brand": item.get("brand"),
            "category": category,
            "subcategory": item.get("subcategory") or item.get("category_name"),
            "color": _extract_color(title),
            "price": _to_float(item.get("final_price") or item.get("initial_price") or item.get("price")),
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


# ── Step 4: AI picks final answer from real scraped rows only ───────────────

async def _select_final_answer(question: str, reasoning: str, rows: list[dict], wants_products: bool) -> Optional[dict]:
    # Compact the rows so we don't blow the token budget — only fields AI needs to judge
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
        "You are Stoma's Amazon India analyst. You are given real scraped best-seller rows "
        "and must answer the seller's question using ONLY this data — never invent an ASIN, "
        "category, or fact not present in the rows. "
        f"Select exactly {TRENDING_INTEL_RESULTS_PER_QUERY} of the strongest ASINs from the "
        "data that best answer the question (best combination of low bsr_rank, high rating, "
        "strong review_count, and relevance). "
        'Respond ONLY as JSON: {"answer": "3-5 sentence direct answer to the question, India-focused, '
        'mention the reasoning about season/festival if relevant", '
        '"selected_asins": ["asin1","asin2","asin3","asin4","asin5"]}'
    )
    user_prompt = json.dumps({
        "question": question, "category_reasoning": reasoning, "rows": compact,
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
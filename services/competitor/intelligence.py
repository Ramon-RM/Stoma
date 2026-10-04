"""
services/competitor/intelligence.py
--------------------------------------
Competitor Intelligence — Pro + Scale plans only.

Turns the snapshot history you're already collecting for every tracked
ASIN (via services/competitor/tracker.py + the daily refresh worker) into
two things:

  1. compute_quick_stats()   — free, instant, pure math on data already on
     file. No scrape, no AI call, no credits. Shown inline in the
     Competitor Tracker's expanded row.

  2. generate_attack_briefing() — paid, on-demand AI verdict (Groq) built
     on top of the same stats + recent snapshot history + the
     competitor's actual listing content (title/bullets/rating/
     fulfillment already sitting in product_cache from your scraper) —
     so the AI can name 3-5 concrete weaknesses in their listing, not
     just read numeric trends.

Reuses existing infra — no new scraper, no new AI provider:
  - competitor_snapshots / product_cache tables (already populated)
  - services/product/sales_estimator for monthly sales/revenue estimates
  - services/trending/groq_client.ask_groq_json for the AI call
"""

from datetime import datetime, timezone, timedelta
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform
from services.product.sales_estimator import estimate_monthly_sales, estimate_monthly_revenue
from services.trending.groq_client import ask_groq_json
from models.competitor import CompetitorQuickStats, CompetitorBriefingResponse, AttackAction
from logs.logger import get_logger
from services.scale.common import parse_ts, normalize_category, effective_since

logger = get_logger(__name__)

BRIEFING_CREDITS_COST = 15  # kept in sync with config.constants.CreditCost.COMPETITOR_INTEL_BRIEFING
SNAPSHOT_WINDOW_DAYS = 30


# ── Free quick stats (pure math, no AI) ─────────────────────────────────────

def compute_quick_stats(asin: str, platform: Platform, since=None) -> Optional[CompetitorQuickStats]:
    snaps = _get_snapshots(asin, platform, since=since)
    if not snaps:
        return None

    oldest, newest = snaps[0], snaps[-1]
    span_days = max(1, (parse_ts(newest["scraped_at"]) - parse_ts(oldest["scraped_at"])).days)
    days_tracked = len({parse_ts(s["scraped_at"]).date() for s in snaps})
    insufficient = len(snaps) < 3 or days_tracked < 3

    prices = [s["price"] for s in snaps if s.get("price")]
    price_volatility_pct = 0.0
    if prices and min(prices) > 0:
        price_volatility_pct = round(((max(prices) - min(prices)) / min(prices)) * 100, 1)

    review_velocity = max((newest.get("review_count") or 0) - (oldest.get("review_count") or 0), 0)

    bsr_trend_pct = None
    old_bsr, new_bsr = oldest.get("bsr"), newest.get("bsr")
    if old_bsr and new_bsr and old_bsr > 0:
        bsr_trend_pct = round(((old_bsr - new_bsr) / old_bsr) * 100, 1)

    stockout_ratio = sum(1 for s in snaps if not s.get("in_stock", True)) / len(snaps)
    category = _get_category(asin, platform)
    latest_bsr, latest_price = newest.get("bsr"), newest.get("price") or 0
    est_sales = estimate_monthly_sales(latest_bsr, category) if latest_bsr else None
    est_revenue = estimate_monthly_revenue(latest_bsr, latest_price, category) if latest_bsr else None

    score = _score_vulnerability(bsr_trend_pct=bsr_trend_pct, stockout_ratio=stockout_ratio,
                                 review_velocity=review_velocity, snapshot_count=len(snaps),
                                 price_volatility_pct=price_volatility_pct)
    return CompetitorQuickStats(
        asin=asin, estimated_monthly_sales=est_sales, estimated_monthly_revenue=est_revenue,
        review_velocity=review_velocity, price_volatility_pct=price_volatility_pct, bsr_trend_pct=bsr_trend_pct,
        vulnerability_score=0 if insufficient else score,
        window_days=span_days, snapshots_used=len(snaps), days_tracked=days_tracked,
        insufficient_history=insufficient,
    )


def _score_vulnerability(
    bsr_trend_pct: Optional[float],
    stockout_ratio: float,
    review_velocity: int,
    snapshot_count: int,
    price_volatility_pct: float,
) -> int:
    """
    0-100. Higher = more beatable right now. Deliberately a transparent
    heuristic (not a black-box model) so the reasoning holds up to a
    seller's own judgement of the numbers.
    """
    score = 40.0  # neutral baseline

    if bsr_trend_pct is not None:
        score += max(-25, min(25, -bsr_trend_pct * 0.6))

    score += stockout_ratio * 25

    if snapshot_count >= 3 and review_velocity <= 2:
        score += 10

    if price_volatility_pct >= 15:
        score += 10

    return int(max(0, min(100, round(score))))


# ── Paid AI attack briefing ──────────────────────────────────────────────

async def generate_attack_briefing(user_id: str, asin: str, platform: Platform) -> Optional[CompetitorBriefingResponse]:
    stats = compute_quick_stats(asin, platform)
    if not stats:
        return None

    snaps = _get_snapshots(asin, platform)
    product = _get_product_summary(asin, platform)
    if not product:
        return None

    ai_result = await _ask_ai_for_briefing(product, stats, snaps)
    if not ai_result:
        return None

    try:
        response = CompetitorBriefingResponse(
            asin=asin,
            platform=platform,
            title=product.get("title", asin),
            verdict=ai_result.get("verdict", ""),
            verdict_label=ai_result.get("verdict_label", "Stable Competitor"),
            reasoning=ai_result.get("reasoning", ""),
            price_recommendation=ai_result.get("price_recommendation", ""),
            actions=[AttackAction(**a) for a in (ai_result.get("actions") or [])[:3]],
            weaknesses=[AttackAction(**w) for w in (ai_result.get("weaknesses") or [])[:5]],
            stats=stats,
            credits_used=BRIEFING_CREDITS_COST,
        )
    except Exception as e:
        logger.error(f"Competitor briefing: response parsing failed for {asin}: {e}")
        return None

    _log_briefing(user_id, asin, platform, response)
    return response


async def _ask_ai_for_briefing(product: dict, stats: CompetitorQuickStats, snaps: list[dict]) -> Optional[dict]:
    recent = snaps[-10:] if len(snaps) > 10 else snaps
    history_text = "\n".join(
        f"- {s['scraped_at'][:10]}: price ₹{s.get('price')}, BSR #{s.get('bsr')}, "
        f"reviews {s.get('review_count')}, in_stock={s.get('in_stock')}"
        for s in recent
    ) or "(limited history — this ASIN was tracked recently)"

    bullets = product.get("bullet_points") or []
    bullets_text = "\n".join(f"- {b}" for b in bullets[:8]) or "(no bullet points on file)"

    system_prompt = (
        "You are Stoma's competitive intelligence analyst for Amazon.in sellers. "
        "You're given a tracked competitor's real snapshot history, computed "
        "trend metrics, AND their actual current listing content (title, bullet "
        "points, rating, fulfillment). Do two things:\n\n"
        "1) Decide whether NOW is a good time to compete against this specific "
        "competitor, and give exactly 3 concrete, doable actions — never vague "
        "advice like 'improve your listing'.\n\n"
        "2) Separately, read their ACTUAL listing content and name exactly 3 to "
        "5 concrete weaknesses — specific things they are doing wrong or "
        "leaving on the table right now (e.g. bullets that list features "
        "without benefits, no mention of warranty/authenticity, thin bullet "
        "count, no Prime/FBA badge, rating/review count mismatch for their BSR, "
        "vague or generic title). Every weakness must be traceable to the "
        "actual content given — never invent claims about the product you "
        "weren't given, and never repeat the same weakness twice with "
        "different wording.\n\n"
        "Ground every claim in the numbers and content given. Speak like a "
        "sharp analyst giving a same-day briefing, not a generic blog post.\n\n"
        'Respond ONLY as JSON, no markdown fences: '
        '{"verdict": "one punchy sentence", '
        '"verdict_label": "Attack Window Open" | "Stable Competitor" | "Hard to Dislodge", '
        '"reasoning": "2-3 sentences citing the actual numbers given", '
        '"price_recommendation": "one specific, numeric pricing suggestion in rupees", '
        '"actions": [{"title": str, "detail": str}, ... exactly 3], '
        '"weaknesses": [{"title": str, "detail": str}, ... 3 to 5]}'
    )

    user_prompt = (
        f"COMPETITOR: {product.get('title', '')[:200]}\n"
        f"BRAND: {product.get('brand') or 'Unknown'}\n"
        f"RATING: {product.get('rating') or 'unknown'} ({product.get('review_count') or 0} reviews)\n"
        f"FULFILLMENT: {'FBA / Prime-eligible' if product.get('fulfilled_by_platform') else 'Merchant-fulfilled'}\n"
        f"HAS A+ CONTENT: {'Yes' if product.get('has_a_plus') else 'No'}\n"
        f"CURRENT BULLET POINTS:\n{bullets_text}\n\n"
        f"VULNERABILITY SCORE: {stats.vulnerability_score}/100 (higher = more beatable)\n"
        f"BSR TREND: {stats.bsr_trend_pct}% "
        f"({'improving' if (stats.bsr_trend_pct or 0) > 0 else 'declining' if stats.bsr_trend_pct is not None else 'unknown'})\n"
        f"REVIEW VELOCITY: +{stats.review_velocity} reviews over {stats.window_days} days\n"
        f"PRICE VOLATILITY: {stats.price_volatility_pct}%\n"
        f"ESTIMATED MONTHLY SALES: {stats.estimated_monthly_sales or 'unknown'}\n"
        f"ESTIMATED MONTHLY REVENUE: ₹{stats.estimated_monthly_revenue or 'unknown'}\n"
        f"RECENT SNAPSHOT HISTORY:\n{history_text}\n\n"
        "Give your verdict, action plan, and weaknesses per the system instructions."
    )

    return await ask_groq_json(system_prompt, user_prompt, timeout=40)


# ── Shared data helpers ──────────────────────────────────────────────────

def _get_snapshots(asin: str, platform: Platform, days: int = SNAPSHOT_WINDOW_DAYS, since=None) -> list[dict]:
    try:
        db = get_service_client()
        res = (
            db.table("competitor_snapshots")
            .select("scraped_at, price, bsr, rating, review_count, seller_count, in_stock")
            .eq("asin", asin)
            .eq("platform", platform.value)
            .gte("scraped_at", effective_since(since, days))
            .order("scraped_at", desc=False)
            .execute()
        )
        return res.data or []
    except Exception as e:
        logger.warning(f"Competitor intelligence: snapshot fetch failed for {asin}: {e}")
        return []


def _get_category(asin: str, platform: Platform) -> str:
    try:
        db = get_anon_client()
        res = (
            db.table("product_cache")
            .select("bsr_category, category")
            .eq("asin", asin)
            .eq("platform", platform.value)
            .limit(1)
            .execute()
        )
        if res.data:
            row = res.data[0]
            return normalize_category(row.get("bsr_category") or row.get("category"))
    except Exception:
        pass
    return "default"


def _get_product_summary(asin: str, platform: Platform) -> Optional[dict]:
    """
    Pulls the competitor's actual listing content — not just price/category —
    so the AI can diagnose real weaknesses instead of only reading trend
    numbers. All fields already exist in product_cache from your scraper;
    no new scrape needed.
    """
    try:
        db = get_anon_client()
        res = (
            db.table("product_cache")
            .select(
                "title, brand, price, bsr_category, category, bullet_points, "
                "rating, review_count, has_a_plus, fulfilled_by_platform, in_stock"
            )
            .eq("asin", asin)
            .eq("platform", platform.value)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else {"title": asin}
    except Exception:
        return {"title": asin}


# ── History log (service-role write, own table, RLS-protected reads) ──────

def _log_briefing(user_id: str, asin: str, platform: Platform, response: CompetitorBriefingResponse) -> None:
    try:
        db = get_service_client()
        db.table("competitor_intel_briefings").insert({
            "user_id":       user_id,
            "asin":          asin,
            "platform":      platform.value,
            "verdict_label": response.verdict_label,
            "result":        response.model_dump(mode="json"),
            "credits_used":  BRIEFING_CREDITS_COST,
        }).execute()
    except Exception as e:
        logger.warning(f"Competitor briefing log write failed (non-fatal): {e}")
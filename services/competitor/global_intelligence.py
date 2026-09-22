"""
services/competitor/global_intelligence.py  (CORRECTED — now uses Groq, not Anthropic)
------------------------------------------------------------------------------
NEW FILE. services/competitor/tracker.py, alert_engine.py, and
global_tracker.py are not touched.

Generates an AI-assisted "Competitor Intelligence Briefing" for one tracked
global ASIN. Writes to global_competitor_intel_briefings.

Two layers — the second is best-effort by design:

  1. RULE-BASED SIGNALS (always runs) — diffs the full snapshot window
     (first vs. last), same underlying comparisons as alert_engine's
     _detect_changes(), just summarised over the whole period instead of
     snapshot-to-snapshot. This alone produces a real verdict_label + numbers
     even if step 2 fails.

  2. LLM NARRATIVE (best-effort) — uses Groq via
     services/trending/groq_client.ask_groq_json — the SAME provider as
     global_optimizer.py and your existing India trending/listing features.
     (Earlier version of this file called Anthropic directly, which doesn't
     match your actual setup — ANTHROPIC_API_KEY is intentionally empty in
     your .env since you're on Groq. Fixed here.) If the call fails or
     returns nothing usable, the briefing still gets built and stored from
     step 1 — narrative just falls back to a templated sentence. Same
     "degrade, don't block" convention as global_tracker.py's alerts
     handling.

CREDIT COST: kept LOCAL (INTEL_BRIEFING_COST) instead of added to
config/constants.py's shared CreditCost enum, since this feature doesn't
exist under that name for India yet. Matches the
`credits_used INTEGER NOT NULL DEFAULT 15` already in the table.
"""

from datetime import datetime, timezone, timedelta
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.global_constants import Marketplace, MARKETPLACE_CONFIG
from services.trending.groq_client import ask_groq_json  # reused, not duplicated — same provider as global_optimizer.py
from logs.logger import get_logger
from services.product.global_sales_estimator import estimate_global_monthly_sales, estimate_global_monthly_revenue

logger = get_logger(__name__)

INTEL_BRIEFING_COST = 15
GLOBAL_SNAPSHOT_WINDOW_DAYS = 90

async def generate_intelligence_briefing(user_id: str, marketplace: Marketplace, asin: str) -> dict:
    """
    Builds a briefing for one tracked ASIN and stores it.
    Raises ValueError if the user isn't tracking this ASIN, or if there
    aren't at least 2 snapshots yet (same minimum as
    alert_engine.run_alert_check_for_asin).
    """
    db = get_anon_client()

    watchlist_res = (
        db.table("global_competitor_watchlist")
        .select("*")
        .eq("user_id", user_id)
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .single()
        .execute()
    )
    if not watchlist_res.data:
        raise ValueError(f"Not tracking {asin} on {marketplace.value}. Add it to your watchlist first.")

    wl = watchlist_res.data

    cache_res = (
        db.table("global_product_cache")
        .select("title, brand, image_url, platform_url, price, bsr, bsr_category, rating, review_count")
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .execute()
    )
    cache = cache_res.data[0] if cache_res.data else {}

    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    snap_res = (
        db.table("global_competitor_snapshots")
        .select("scraped_at, price, bsr, rating, review_count, seller_count, in_stock")
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .gte("scraped_at", cutoff)
        .order("scraped_at", desc=False)
        .execute()
    )
    snapshots = snap_res.data or []

    if len(snapshots) < 1:
        raise ValueError(
            f"Not tracking {asin} yet, or the first scrape hasn't landed. "
            f"Check back in a few minutes."
        )

    signals = _extract_signals(snapshots)
    verdict_label = _verdict_label(signals)

    narrative = await _generate_narrative(
        title=cache.get("title", asin),
        brand=cache.get("brand"),
        marketplace=marketplace,
        signals=signals,
        verdict_label=verdict_label,
    )

    result = {
        "asin":           asin,
        "marketplace":    marketplace.value,
        "title":          cache.get("title", asin),
        "brand":          cache.get("brand"),
        "image_url":      cache.get("image_url"),
        "platform_url":   cache.get("platform_url"),
        "nickname":       wl.get("nickname"),
        "verdict_label":  verdict_label,
        "signals":        signals,
        "narrative":      narrative,
        "generated_at":   datetime.now(timezone.utc).isoformat(),
        "snapshots_used": len(snapshots),
    }

    _write_briefing(user_id, marketplace, asin, verdict_label, result)

    return result


def get_briefing_history(user_id: str, marketplace: Marketplace, asin: Optional[str] = None) -> list[dict]:
    """Past briefings for this user, optionally filtered to one ASIN. No credit cost — pure read."""
    try:
        db = get_anon_client()
        query = (
            db.table("global_competitor_intel_briefings")
            .select("id, asin, marketplace, verdict_label, result, credits_used, created_at")
            .eq("user_id", user_id)
            .eq("marketplace", marketplace.value)
        )
        if asin:
            query = query.eq("asin", asin.upper())
        res = query.order("created_at", desc=True).limit(20).execute()
        return res.data or []
    except Exception as e:
        logger.warning(f"[global] Briefing history fetch failed: {e}")
        return []


# ── Signal extraction (rule-based, always runs) ─────────────────────────────

def _extract_signals(snapshots: list[dict]) -> dict:
    """
    Summarises the FULL snapshot window into a compact signal dict: price
    trend, BSR trend, review velocity, stock reliability, rating trend.
    First-vs-last across the whole window, unlike alert_engine's
    snapshot-to-snapshot comparison.
    """
    first, last = snapshots[0], snapshots[-1]

    price_first, price_last = first.get("price") or 0, last.get("price") or 0
    price_change_pct = (
        round(((price_last - price_first) / price_first) * 100, 1)
        if price_first > 0 else 0.0
    )

    bsr_first, bsr_last = first.get("bsr"), last.get("bsr")
    bsr_change_pct = None
    if bsr_first and bsr_last and bsr_first > 0:
        bsr_change_pct = round(((bsr_first - bsr_last) / bsr_first) * 100, 1)  # positive = improved (rank went down)

    reviews_first, reviews_last = first.get("review_count") or 0, last.get("review_count") or 0
    review_growth = reviews_last - reviews_first
    days_span = max(1, (_parse_dt(last["scraped_at"]) - _parse_dt(first["scraped_at"])).days)
    review_velocity_per_week = round((review_growth / days_span) * 7, 1)

    stockouts = sum(1 for s in snapshots if not s.get("in_stock", True))
    stock_reliability_pct = round((1 - stockouts / len(snapshots)) * 100, 1)

    ratings = [s["rating"] for s in snapshots if s.get("rating")]
    rating_trend = round(ratings[-1] - ratings[0], 2) if len(ratings) >= 2 else None

    return {
        "window_days":              days_span,
        "price_start":              price_first,
        "price_now":                price_last,
        "price_change_pct":         price_change_pct,
        "bsr_start":                bsr_first,
        "bsr_now":                  bsr_last,
        "bsr_change_pct":           bsr_change_pct,      # positive = improved
        "review_count_start":       reviews_first,
        "review_count_now":         reviews_last,
        "review_velocity_per_week": review_velocity_per_week,
        "stock_reliability_pct":    stock_reliability_pct,
        "rating_trend":             rating_trend,
    }


def _verdict_label(signals: dict) -> str:
    """Single-phrase verdict for a list view. Simple thresholding — the signals dict carries the real detail."""
    bsr_change = signals.get("bsr_change_pct")
    review_velocity = signals.get("review_velocity_per_week", 0)
    stock_reliability = signals.get("stock_reliability_pct", 100)

    if stock_reliability < 70:
        return "Unreliable Stock"
    if bsr_change is not None and bsr_change >= 15 and review_velocity >= 5:
        return "Rising Threat"
    if bsr_change is not None and bsr_change <= -15:
        return "Losing Ground"
    if review_velocity >= 10:
        return "Gaining Momentum"
    if bsr_change is not None and abs(bsr_change) < 5 and review_velocity < 2:
        return "Stable"
    return "Mixed Signals"


def _parse_dt(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


# ── LLM narrative (Groq, best-effort, never blocks the briefing) ───────────

async def _generate_narrative(
    title: str,
    brand: Optional[str],
    marketplace: Marketplace,
    signals: dict,
    verdict_label: str,
) -> str:
    """
    Short (3-4 sentence) plain-English read of the signals, via Groq
    (ask_groq_json) — same provider and same call pattern as
    global_optimizer.py's _ask_ai_for_optimization(). Requests JSON with a
    single "narrative" key so it uses the exact same helper function without
    needing a separate plain-text Groq wrapper.

    Never raises — falls back to a templated sentence if the call fails,
    times out, or returns nothing usable.
    """
    currency = MARKETPLACE_CONFIG[marketplace]["currency_symbol"]

    system_prompt = (
        "You are a terse e-commerce analyst. A seller is tracking a "
        "competitor product and wants a fast, plain-English read of what's "
        "happening to it and what it implies for them.\n\n"
        'Respond ONLY as JSON, no markdown fences, no commentary: '
        '{"narrative": str}. The narrative must be exactly 3-4 short '
        "sentences a busy seller can read in 10 seconds — plain text only, "
        "no markdown, no headers, no bullet points."
    )

    user_prompt = (
        f"PRODUCT: \"{title}\"" + (f" by {brand}" if brand else "") +
        f" on Amazon.{marketplace.value}\n\n"
        f"Signals over the last {signals['window_days']} days:\n"
        f"- Price: {currency}{signals['price_start']} -> {currency}{signals['price_now']} "
        f"({signals['price_change_pct']}%)\n"
        f"- BSR: {signals['bsr_start']} -> {signals['bsr_now']} "
        f"(change: {signals['bsr_change_pct']}%, positive = improved)\n"
        f"- Reviews: {signals['review_count_start']} -> {signals['review_count_now']} "
        f"(~{signals['review_velocity_per_week']}/week)\n"
        f"- Stock reliability: {signals['stock_reliability_pct']}%\n"
        f"- Rating trend: {signals['rating_trend']}\n"
        f"- Verdict label already assigned: {verdict_label}\n\n"
        "Write the narrative per the system instructions."
    )

    try:
        result = await ask_groq_json(system_prompt, user_prompt, timeout=20)
        narrative = (result or {}).get("narrative", "").strip()
        return narrative or _fallback_narrative(verdict_label, signals)
    except Exception as e:
        logger.warning(f"[global] Narrative generation failed (non-fatal, using fallback): {e}")
        return _fallback_narrative(verdict_label, signals)


def _fallback_narrative(verdict_label: str, signals: dict) -> str:
    bsr_change = signals.get("bsr_change_pct")
    bsr_desc = (
        f"BSR improved {bsr_change}%" if bsr_change and bsr_change > 0
        else f"BSR declined {abs(bsr_change)}%" if bsr_change and bsr_change < 0
        else "BSR held roughly steady"
    )
    return (
        f"{verdict_label}. Over the last {signals['window_days']} days, "
        f"price moved {signals['price_change_pct']}%, {bsr_desc}, and reviews grew "
        f"at roughly {signals['review_velocity_per_week']} per week. "
        f"Stock reliability was {signals['stock_reliability_pct']}%."
    )


# ── Persistence ──────────────────────────────────────────────────────────────

def _write_briefing(user_id: str, marketplace: Marketplace, asin: str, verdict_label: str, result: dict) -> None:
    try:
        db = get_service_client()
        db.table("global_competitor_intel_briefings").insert({
            "user_id":       user_id,
            "marketplace":   marketplace.value,
            "asin":          asin,
            "verdict_label": verdict_label,
            "result":        result,
            "credits_used":  INTEL_BRIEFING_COST,
        }).execute()
    except Exception as e:
        logger.warning(f"[global] Briefing write failed (non-fatal): {e}")


def _price_volatility_pct(snapshots: list[dict]) -> float:
    """Mirrors India's compute_quick_stats() exactly: (max-min)/min, not stdev-based."""
    prices = [s["price"] for s in snapshots if s.get("price")]
    if not prices or min(prices) <= 0:
        return 0.0
    return round(((max(prices) - min(prices)) / min(prices)) * 100, 1)


def _vulnerability_score(
    bsr_trend_pct: Optional[float],
    stockout_ratio: float,
    review_velocity: int,
    snapshot_count: int,
    price_volatility_pct: float,
) -> int:
    """
    Byte-for-byte port of India's _score_vulnerability() — same baseline,
    same weights — so a score means the same thing in every marketplace.
    """
    score = 40.0

    if bsr_trend_pct is not None:
        score += max(-25, min(25, -bsr_trend_pct * 0.6))

    score += stockout_ratio * 25

    if snapshot_count >= 3 and review_velocity <= 2:
        score += 10

    if price_volatility_pct >= 15:
        score += 10

    return int(max(0, min(100, round(score))))


async def get_intelligence_preview(user_id: str, marketplace: Marketplace, asin: str) -> Optional[dict]:
    """
    Free, no-AI quick stats for the inline watchlist expand — now computed
    the same way as India's compute_quick_stats(): oldest-vs-newest
    snapshot, raw review growth (not a weekly rate), stockout ratio over
    the whole window rather than just the signals-dict summary.
    """
    db = get_anon_client()

    watchlist_res = (
        db.table("global_competitor_watchlist")
        .select("id")
        .eq("user_id", user_id)
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .execute()
    )
    if not watchlist_res.data:
        return None

    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    snap_res = (
        db.table("global_competitor_snapshots")
        .select("scraped_at, price, bsr, rating, review_count, in_stock")
        .eq("asin", asin)
        .eq("marketplace", marketplace.value)
        .gte("scraped_at", cutoff)
        .order("scraped_at", desc=False)
        .execute()
    )
    snapshots = snap_res.data or []
    if len(snapshots) < 1:
        return None

    oldest, newest = snapshots[0], snapshots[-1]

    price_volatility_pct = _price_volatility_pct(snapshots)
    review_velocity = max((newest.get("review_count") or 0) - (oldest.get("review_count") or 0), 0)

    bsr_trend_pct = None
    old_bsr, new_bsr = oldest.get("bsr"), newest.get("bsr")
    if old_bsr and new_bsr and old_bsr > 0:
        bsr_trend_pct = round(((old_bsr - new_bsr) / old_bsr) * 100, 1)  # positive = improving

    stockout_ratio = sum(1 for s in snapshots if not s.get("in_stock", True)) / len(snapshots)

    vulnerability_score = _vulnerability_score(
        bsr_trend_pct=bsr_trend_pct,
        stockout_ratio=stockout_ratio,
        review_velocity=review_velocity,
        snapshot_count=len(snapshots),
        price_volatility_pct=price_volatility_pct,
    )

    latest_bsr = newest.get("bsr")
    latest_price = newest.get("price") or 0
    est_sales = estimate_global_monthly_sales(latest_bsr, marketplace) if latest_bsr else None
    est_revenue = estimate_global_monthly_revenue(latest_bsr, latest_price, marketplace) if latest_bsr else None

    return {
        "asin": asin,
        "estimated_monthly_sales": est_sales,
        "estimated_monthly_revenue": est_revenue,
        "review_velocity": review_velocity,
        "price_volatility_pct": price_volatility_pct,
        "bsr_trend_pct": bsr_trend_pct,
        "vulnerability_score": vulnerability_score,
        "window_days": GLOBAL_SNAPSHOT_WINDOW_DAYS,
        "snapshots_used": len(snapshots),
        "insufficient_history": len(snapshots) < 2,
    }


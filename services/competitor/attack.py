"""
services/competitor/attack.py
------------------------------------------------------------------------------
Attack Plan engine.

The old briefing let the AI read `has_a_plus` from a cached database row. When that row was
stale it said "No A+ content" about a listing that has A+ (the extension, which reads the live
page, said it had). Now:

  1. Every listing fact comes from the LIVE page (services.listing.audit.fetch_live_listing).
     A+ / video count as present if the page OR the parser saw them.
  2. Weaknesses and strengths are found by RULES on those verified facts. Each one carries its
     evidence, a severity and a counter-move. The AI cannot add or remove a weakness; it only
     writes the strategy around them.
  3. "Attack Level" (0-100) is a transparent formula, and the page shows what drove it.
  4. If the AI is down, the plan is still complete (rule-based moves).
"""
import json
import re
from typing import Optional

from services.listing.audit import audit_listing, fetch_live_listing
from services.trending.groq_client import ask_groq_json
from logs.logger import get_logger

logger = get_logger(__name__)

ATTACK_CREDITS = 15
_SYM = {"IN": "₹", "US": "$", "GB": "£"}


# ── stats (India snapshots; optional) ────────────────────────────────────────

def _india_stats(asin: str):
    """Tracked-history stats. None when the ASIN has not been tracked long enough."""
    try:
        from config.constants import Platform
        from services.competitor.intelligence import compute_quick_stats, _get_snapshots
        stats = compute_quick_stats(asin, Platform.AMAZON)
        if not stats:
            return None, 0.0
        snaps = _get_snapshots(asin, Platform.AMAZON)
        stockout = (sum(1 for s in snaps if not s.get("in_stock", True)) / len(snaps)) if snaps else 0.0
        return stats.model_dump(mode="json"), stockout
    except Exception as e:
        logger.warning(f"[attack] stats unavailable for {asin}: {e}")
        return None, 0.0


def _revenue_estimate(live: dict, market: str):
    bsr, price = live.get("bsr"), live.get("price") or 0
    if not bsr:
        return None, None
    try:
        if market == "IN":
            from services.product.sales_estimator import estimate_monthly_sales, estimate_monthly_revenue
            cat = live.get("category") or "default"
            return estimate_monthly_sales(bsr, cat), estimate_monthly_revenue(bsr, price, cat)
        from config.global_constants import Marketplace
        from services.product.global_sales_estimator import estimate_global_monthly_sales, estimate_global_monthly_revenue
        mp = Marketplace(market)
        return estimate_global_monthly_sales(bsr, mp), estimate_global_monthly_revenue(bsr, price, mp)
    except Exception:
        return None, None


# ── rule engine ──────────────────────────────────────────────────────────────

def _w(wid, title, detail, severity, evidence, exploit, confidence="verified"):
    return {"id": wid, "title": title, "detail": detail, "severity": severity,
            "evidence": evidence, "exploit": exploit, "confidence": confidence}


def find_weaknesses(live: dict, audit: dict, stats: Optional[dict], stockout: float, market: str) -> list[dict]:
    out = []
    complete = bool(live.get("page_complete"))
    reviews = int(live.get("review_count") or 0)
    rating = live.get("rating")
    conf = "verified" if complete else "likely"

    if not live.get("has_aplus"):
        out.append(_w("aplus", "No A+ content on the page",
                      "Their page is plain text and bullets. Buyers get no comparison chart, lifestyle story or brand proof.",
                      "high" if reviews < 1500 else "medium", "No A+ section found on the live product page.",
                      "Publish A+ with a comparison chart against generic options and 3 benefit modules. It is the cheapest way to look more trustworthy than them.", conf))
    if not live.get("has_video"):
        out.append(_w("video", "No product video",
                      "Shoppers cannot see the product in use before buying.", "medium",
                      "No video found in the listing's media data.",
                      "Add a 20-30 second video: unboxing, size next to a hand, one real use. Most competitors skip it.", "likely"))
    ic = int(live.get("image_count") or 0)
    if ic < 7:
        out.append(_w("images", f"Only {ic} image{'' if ic == 1 else 's'}",
                      "A thin gallery leaves size, use and what's-in-the-box unanswered.", "high" if ic <= 3 else "medium",
                      f"{ic} images found; 7+ is the standard.", "Ship 7+ images: infographic, lifestyle, size scale, in-the-box, comparison. Answer every doubt they leave open.", conf))
    bl = [b for b in (live.get("bullets") or []) if b]
    avg = sum(len(b) for b in bl) / len(bl) if bl else 0
    if len(bl) < 5:
        out.append(_w("bullets_count", f"Uses {len(bl)} of 5 bullets", "Unused bullet slots are unused selling space.",
                      "high" if len(bl) <= 2 else "medium", f"{len(bl)} bullets found.", "Fill all 5 bullets, one buyer benefit each, and lead with the benefit they leave out.", conf))
    elif avg < 80:
        out.append(_w("bullets_thin", "Thin, feature-only bullets", "Short bullets state specs without telling the buyer why it matters.",
                      "medium", f"Average bullet is {round(avg)} characters (80-250 is the healthy range).",
                      "Write benefit-first bullets of 110-230 characters. Turn each of their specs into an outcome."))
    tl = len(live.get("title") or "")
    if tl and (tl < 60 or tl > 200):
        out.append(_w("title", "Weak title structure", "A title that is too short wastes search terms; too long gets cut on mobile.", "low",
                      f"{tl} characters (80-200 is the target).", "Use the full 80-200 characters with brand, product type, 2-3 attributes and size/quantity."))
    if rating is not None and rating < 4.3:
        sev = "high" if rating < 3.9 else "medium"
        out.append(_w("rating", f"Rated {rating:.1f} stars", "Below about 4.3 stars, many buyers pick the better-rated alternative.", sev,
                      f"{rating:.1f} out of 5 from {reviews:,} ratings.",
                      "Read their 1-3 star reviews and list the top two complaints. Fix them in your product or packaging, then say so in your first bullet and image 2."))
    if live.get("fulfilment") == "Merchant" and not live.get("prime"):
        out.append(_w("fba", "Merchant-fulfilled, no Prime", "Slower delivery loses the Prime shoppers and often the buy box.", "medium",
                      f"Ships from {live.get('ships_from') or 'the seller'}, no Prime badge.", "List with FBA or Prime so your delivery promise beats theirs."))
    if live.get("in_stock") is False:
        out.append(_w("stock", "Out of stock right now", "Every day they are unavailable, their rank and buyers move to whoever is in stock.", "high",
                      "The live page shows the product as unavailable.", "Push ads and a deal while they are out and capture their buyers."))
    elif stockout >= 0.15:
        out.append(_w("stock_hist", "Unreliable stock", "They run out often, which hurts rank and trust.", "medium",
                      f"Out of stock in {round(stockout * 100)}% of tracked checks.", "Hold deeper inventory than they do and say 'ships today' in your listing."))
    if stats and not stats.get("insufficient_history"):
        bt = stats.get("bsr_trend_pct")
        if bt is not None and bt <= -10:
            out.append(_w("bsr", "Losing sales rank", "Their BSR has been getting worse.", "medium",
                          f"BSR moved {bt}% over {stats.get('window_days')} days.", "Increase ad spend on their brand and product keywords now, while they are weakening."))
        if stats.get("review_velocity", 0) <= 2 and (stats.get("window_days") or 0) >= 7:
            out.append(_w("velocity", "Reviews have stalled", "Few new reviews means few recent sales or no review programme.", "medium",
                          f"+{stats.get('review_velocity', 0)} reviews in {stats.get('window_days')} days.", "Run the Request a Review button on every order so your review count closes the gap."))
        pv = stats.get("price_volatility_pct") or 0
        if pv >= 15:
            out.append(_w("price", "Unstable pricing", "Large price swings suggest discount chasing and thin margin.", "low",
                          f"Price moved {pv}% within the window.", "Hold a steady, slightly lower price. Stable beats flashy."))
    order = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda w: order[w["severity"]])
    return out


def find_strengths(live: dict, stats: Optional[dict]) -> list[dict]:
    s = []
    reviews = int(live.get("review_count") or 0)
    if reviews >= 1000:
        s.append({"title": f"Review moat: {reviews:,} ratings", "detail": "You will not out-review them quickly. Win on a better offer, not on volume."})
    if live.get("rating") and live["rating"] >= 4.3:
        s.append({"title": f"Strong rating: {live['rating']:.1f}", "detail": "Their quality is not the opening. Attack elsewhere."})
    if live.get("has_aplus"):
        s.append({"title": "Has A+ content", "detail": "Match it. Not having A+ against them would be a handicap."})
    if live.get("has_video"):
        s.append({"title": "Has a product video", "detail": "Match it with your own."})
    if (live.get("image_count") or 0) >= 7:
        s.append({"title": f"Full gallery: {live['image_count']} images", "detail": "Their media is solid. Differentiate on the message, not the count."})
    if live.get("fulfilment") in ("FBA", "Amazon") or live.get("prime"):
        s.append({"title": "Prime / FBA delivery", "detail": "Match it. Merchant-fulfilled would lose you the buy box."})
    if stats and (stats.get("bsr_trend_pct") or 0) >= 10:
        s.append({"title": f"Rising: BSR improved {stats['bsr_trend_pct']}%", "detail": "They have momentum. Be careful picking a head-on fight."})
    return s


# ── Attack Level ─────────────────────────────────────────────────────────────

def attack_level(live: dict, audit: dict, stats: Optional[dict]) -> dict:
    """0-100. Higher = easier to beat. Every input is shown to the user."""
    reviews = int(live.get("review_count") or 0)
    rating = live.get("rating")
    gap = 100 - audit["score"]
    rating_weak = 40 if rating is None else max(0, min(100, (4.5 - rating) / 1.5 * 100))
    moat = max(0, min(100, reviews / 50))
    vuln = None if (not stats or stats.get("insufficient_history")) else stats.get("vulnerability_score")
    if vuln is None:
        score = 0.5 * gap + 0.25 * rating_weak + 0.25 * (100 - moat)
        drivers = [("Listing gaps", gap, 0.50), ("Rating weakness", rating_weak, 0.25), ("Review moat (lower is better for you)", 100 - moat, 0.25)]
    else:
        score = 0.30 * vuln + 0.30 * gap + 0.15 * rating_weak + 0.25 * (100 - moat)
        drivers = [("Trend vulnerability", vuln, 0.30), ("Listing gaps", gap, 0.30), ("Rating weakness", rating_weak, 0.15),
                   ("Review moat (lower is better for you)", 100 - moat, 0.25)]
    score = int(round(max(0, min(100, score))))
    label = "Strike now" if score >= 70 else "Opening exists" if score >= 50 else "Fortified" if score >= 35 else "Fortress"
    return {
        "score": score, "label": label, "used_history": vuln is not None,
        "drivers": [{"name": n, "value": int(round(v)), "weight": int(w * 100)} for n, v, w in drivers],
        "moat_reviews": reviews,
    }


# ── AI strategy on top of verified facts ─────────────────────────────────────

_SYSTEM = (
    "You are a sharp Amazon competitive strategist writing a same-day attack briefing for a seller. "
    "You are given VERIFIED facts about a competitor's live listing, weaknesses and strengths found by rules, and an Attack Level. "
    "Do NOT add, remove or contradict any fact, weakness or strength: the facts come from the live page and are final. "
    "Never claim anything about their reviews' content, their margins or their ad spend; you have not seen them. "
    "Write strategy around the weaknesses given. Respond ONLY as JSON: "
    '{"verdict": "one punchy sentence", "reasoning": "2-3 sentences that cite the numbers given", '
    '"price_recommendation": "one specific numeric suggestion in the local currency, with the reason", '
    '"positioning": "one sentence: how your listing should position against theirs", '
    '"actions": [{"title": str, "detail": str, "when": "Now" | "This week" | "This month", "impact": "High" | "Medium" | "Low", "effort": "Low" | "Medium" | "High"}, ... exactly 5], '
    '"avoid": "one sentence on where NOT to fight them"}'
)


async def _strategy(live: dict, audit: dict, level: dict, weaknesses: list, strengths: list, stats: Optional[dict], market: str) -> Optional[dict]:
    sym = _SYM.get(market, "")
    ws = "\n".join(f"- [{w['severity'].upper()}] {w['title']} ({w['evidence']})" for w in weaknesses) or "- none found"
    ss = "\n".join(f"- {s['title']}" for s in strengths) or "- none found"
    st = "no tracked history" if not stats else (
        f"BSR trend {stats.get('bsr_trend_pct')}% over {stats.get('window_days')} days; review velocity +{stats.get('review_velocity')}; "
        f"price volatility {stats.get('price_volatility_pct')}%; est monthly sales {stats.get('estimated_monthly_sales')}")
    user = (
        f"COMPETITOR: {live.get('title', '')[:200]}\nBRAND: {live.get('brand') or 'unknown'}\n"
        f"PRICE: {sym}{live.get('price') or 'unknown'}   RATING: {live.get('rating')} ({live.get('review_count') or 0} ratings)\n"
        f"THEIR LISTING HEALTH (verified, same rubric as the Sellsi extension): {audit['score']}/100 {audit['label']}\n"
        f"ATTACK LEVEL: {level['score']}/100 - {level['label']}\n"
        f"HISTORY: {st}\nWEAKNESSES (verified):\n{ws}\nSTRENGTHS (verified):\n{ss}\n"
    )
    try:
        return await ask_groq_json(_SYSTEM, user, timeout=50)
    except Exception as e:
        logger.warning(f"[attack] AI strategy failed: {e}")
        return None


def _fallback_strategy(live: dict, weaknesses: list, level: dict, market: str) -> dict:
    sym = _SYM.get(market, "")
    price = live.get("price")
    top = weaknesses[:3]
    actions = []
    whens = ["Now", "This week", "This month", "This month", "This month"]
    for i, w in enumerate(weaknesses[:5]):
        actions.append({"title": w["title"].rstrip("."), "detail": w["exploit"], "when": whens[i],
                        "impact": "High" if w["severity"] == "high" else "Medium", "effort": "Medium"})
    return {
        "verdict": f"Attack level {level['score']}/100: {level['label'].lower()}.",
        "reasoning": "Built from the verified listing facts: " + "; ".join(w["evidence"] for w in top) if top else "No clear listing weakness was found on the live page.",
        "price_recommendation": f"Price within 3-5% of {sym}{price} and compete on the gaps above, not on price." if price else "Hold your price and compete on the gaps above.",
        "positioning": "Position as the same product with the proof and clarity they leave out.",
        "actions": actions, "avoid": "Do not fight them on the strengths listed above.",
    }


# ── public ───────────────────────────────────────────────────────────────────

async def listing_weaknesses(asin: str, market: str) -> Optional[dict]:
    """Free, rule-based. No AI call. Used by the US/UK briefing and as the base of the paid plan."""
    live = await fetch_live_listing(asin, market)
    if not live or not live.get("title"):
        return None
    audit = audit_listing(live, market)
    stats, stockout = _india_stats(asin) if market == "IN" else (None, 0.0)
    weaknesses = find_weaknesses(live, audit, stats, stockout, market)
    strengths = find_strengths(live, stats)
    level = attack_level(live, audit, stats)
    return _pack(asin, market, live, audit, stats, weaknesses, strengths, level, None)


def _pack(asin, market, live, audit, stats, weaknesses, strengths, level, strategy):
    sales, revenue = _revenue_estimate(live, market)
    if stats is None and (sales or revenue):
        stats = {"estimated_monthly_sales": sales, "estimated_monthly_revenue": revenue}
    elif stats is not None:
        stats = {**stats, "estimated_monthly_sales": stats.get("estimated_monthly_sales") or sales,
                 "estimated_monthly_revenue": stats.get("estimated_monthly_revenue") or revenue}
    return {
        "asin": asin, "market": market, "verified": True, "page_complete": live.get("page_complete", True),
        "title": live.get("title"), "brand": live.get("brand"), "image_url": live.get("image_url"),
        "price": live.get("price"), "rating": live.get("rating"), "review_count": live.get("review_count"),
        "facts": {"aplus": bool(live.get("has_aplus")), "video": bool(live.get("has_video")), "images": live.get("image_count") or 0,
                  "bullets": len(live.get("bullets") or []), "prime": bool(live.get("prime")), "fulfilment": live.get("fulfilment"),
                  "in_stock": live.get("in_stock"), "sold_by": live.get("sold_by")},
        "listing_audit": audit, "attack_level": level, "weaknesses": weaknesses, "strengths": strengths,
        "stats": stats, "strategy": strategy, "credits_used": ATTACK_CREDITS if strategy else 0,
    }


async def build_attack_plan(asin: str, market: str) -> Optional[dict]:
    base = await listing_weaknesses(asin, market)
    if not base:
        return None
    live = await fetch_live_listing(asin, market)            # cached 30 min, so no second scrape
    strategy = await _strategy(live, base["listing_audit"], base["attack_level"], base["weaknesses"], base["strengths"], base["stats"], market)
    if not strategy or not strategy.get("actions"):
        strategy = _fallback_strategy(live, base["weaknesses"], base["attack_level"], market)
    strategy["actions"] = (strategy.get("actions") or [])[:5]
    base["strategy"] = strategy
    base["credits_used"] = ATTACK_CREDITS
    return base
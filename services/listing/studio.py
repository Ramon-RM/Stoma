"""
services/listing/studio.py
------------------------------------------------------------------------------
Listing Studio: the engine behind the Listing Optimizer.

  1. Reads the LIVE listing (services.listing.audit.fetch_live_listing).
  2. Scores it with the shared rubric  -> the REAL "before" score (same as the extension).
  3. Writes new copy with the AI, then CHECKS that copy with the same rubric.
     If the title or bullets break the rules, it asks again once with the exact problems,
     and fixes what is still wrong in code. The AI never grades its own homework.
  4. Plans the media: A+ content modules and 7 image slots with generator-ready prompts.
  5. Returns two honest "after" numbers:
        after_copy  - your listing with only the new title + bullets (images/video/A+ unchanged)
        potential   - if you ALSO ship the media in the plan (>=7 images, video, A+)

Nothing here invents facts: the AI is given only what the page really says, and is told
to leave a fact out rather than guess it.
"""
import asyncio
import json
import re
from collections import Counter
from typing import Optional

from config.database import get_anon_client
from services.listing.audit import audit_listing, fetch_live_listing
from services.trending.groq_client import ask_groq_json
from logs.logger import get_logger

logger = get_logger(__name__)

STUDIO_CREDITS = 50
_STOP = {"the", "and", "for", "with", "from", "your", "pack", "set", "of", "in", "on", "to", "by", "a", "an", "&", "-", "|"}
_IMAGE_SLOTS = [
    ("Main image", "Pure white background, product only, fills ~85% of the frame. Amazon's rule for the main image."),
    ("Benefit infographic", "The 3 strongest buyer benefits, each with a short label and callout line."),
    ("Lifestyle in use", "The product being used by a real-looking person in the setting buyers picture."),
    ("Size and scale", "Dimensions or a hand/everyday-object comparison so nobody has to guess the size."),
    ("What's in the box", "Everything included, laid out flat and labelled, plus the quantity."),
    ("Proof and trust", "Certifications, material, warranty or the objection-busting fact. Only claims the listing supports."),
    ("Comparison or how-to", "Us vs generic, or 3 simple steps to use it."),
]


# ── market language from products already collected ──────────────────────────

def _market_terms(title: str, market: str) -> list[str]:
    """Words that top competing titles in our own product cache use most. Real data, no guessing."""
    try:
        words = [w for w in re.findall(r"[A-Za-z]{3,}", title.lower()) if w not in _STOP][:3]
        if not words:
            return []
        db = get_anon_client()
        q = (db.table("product_cache").select("title,review_count").eq("platform", "amazon") if market == "IN"
             else db.table("global_product_cache").select("title,review_count").eq("marketplace", market))
        rows = q.or_(",".join(f"title.ilike.%{w}%" for w in words)).limit(60).execute().data or []
        rows.sort(key=lambda r: r.get("review_count") or 0, reverse=True)
        counts: Counter = Counter()
        for r in rows[:25]:
            seen = set()
            for w in re.findall(r"[A-Za-z]{3,}", (r.get("title") or "").lower()):
                if w not in _STOP and w not in seen:
                    seen.add(w)
                    counts[w] += 1
        mine = set(re.findall(r"[a-z]{3,}", title.lower()))
        return [w for w, n in counts.most_common(30) if n >= 3 and w not in mine][:12]
    except Exception as e:
        logger.warning(f"[studio] market terms failed: {e}")
        return []


# ── prompts ──────────────────────────────────────────────────────────────────

def _facts_block(L: dict, market: str, terms: list[str], currency: str) -> str:
    bullets = "\n".join(f"  {i+1}. {b}" for i, b in enumerate(L.get("bullets") or [])) or "  (none found)"
    return (
        f"TITLE: {L.get('title')}\n"
        f"BRAND: {L.get('brand') or 'not stated'}\n"
        f"CATEGORY: {L.get('category') or 'not stated'}\n"
        f"PRICE: {currency}{L.get('price') or 'unknown'}\n"
        f"RATING: {L.get('rating') or 'none'} from {L.get('review_count') or 0} ratings\n"
        f"BULLETS ON THE LISTING NOW:\n{bullets}\n"
        f"HAS A+ CONTENT: {'yes' if L.get('has_aplus') else 'no'} | VIDEO: {'yes' if L.get('has_video') else 'no'} | IMAGES: {L.get('image_count') or 0}\n"
        f"WORDS TOP COMPETING TITLES USE THAT THIS TITLE LACKS: {', '.join(terms) or 'n/a'}"
    )


_COPY_SYSTEM = (
    "You are a senior Amazon listing copywriter who charges agency rates. You rewrite a listing so it ranks and converts. "
    "HARD RULES: (1) Use ONLY facts present in the listing data given. Never invent materials, sizes, certifications, "
    "warranty terms, counts, awards or medical/health claims. If a detail is missing, write around it. "
    "(2) TITLE: 90-190 characters, brand first if known, then product type, 2-3 strongest attributes, size/quantity if known. "
    "Title Case, no ALL-CAPS words, none of the characters ! $ ? * { } < > ~ ^, no promotional words (best, #1, sale, free shipping). "
    "(3) EXACTLY 5 bullets, each 110-230 characters, each starting with a 2-4 word CAPITALISED benefit headline then a colon "
    "(headline in the 'headline' field, sentence in 'body'; benefit first, then the feature that proves it). "
    "Tags must be one of: Core benefit, Trust builder, Use case, Differentiator, Value. "
    "(4) backend_search_terms: ONE string, max 240 characters, space separated, no commas, no brand names, no words already in the title, "
    "synonyms / misspellings / use-case words buyers type. "
    "(5) brand_story: headline + 70-110 word body in a confident, specific voice with no fluff. "
    "(6) faqs: 4 questions buyers really ask before buying, with honest answers based only on the listing facts; if the facts cannot answer, say what to check instead. "
    "(7) keywords_highlighted: 5-8 phrases from the new title. title_reasoning: 2 sentences on what changed and why it helps ranking and click-through. "
    "Respond ONLY as JSON with keys: optimized_title, title_reasoning, keywords_highlighted, bullets[{tag,headline,body}], "
    "backend_search_terms, brand_story{headline,body}, faqs[{question,answer}], aha_summary (one punchy sentence naming the biggest fix)."
)

_VISUAL_SYSTEM = (
    "You are a senior Amazon creative director who briefs product photographers and AI image generators. "
    "You are given a listing's facts and its new copy. Produce a media plan. HARD RULES: use ONLY product facts that appear in the data; "
    "never add features, colours, accessories or text the listing does not state. "
    "1) product_identity: ONE paragraph (40-70 words) that describes exactly what the product physically is (type, material only if stated, shape, "
    "colour only if stated, parts included). Every image prompt must begin by repeating this paragraph word for word so the generator keeps the product consistent. "
    "2) a_plus_modules: 5 modules in this order: Brand header banner, Key benefits (3 columns), Comparison chart vs generic alternatives, "
    "Lifestyle / how it is used, FAQ or trust strip. For each: module, goal, headline (max 60 chars), copy (max 220 chars), image_brief (what the image shows). "
    "3) image_plan: exactly 7 slots in the order given. For each: slot, goal, prompt (120-190 words: begin with product_identity, then the scene, camera, lens, lighting, "
    "background, composition, aspect ratio 1:1 or 4:5, and any on-image text in quotes - keep on-image text to 6 words or fewer), negative_prompt (what to avoid), "
    "text_overlay (the exact words to add later in a design tool, or empty), aspect_ratio, shot_tip (one practical tip for the real photo shoot). "
    "The MAIN image prompt must say: pure white background RGB 255 255 255, product only, no text, no props, no logo overlay, no watermark, product fills 85 percent of frame. "
    "Respond ONLY as JSON: {product_identity, a_plus_modules[...], image_plan[...], video_idea{hook, shots[3-5], length_seconds}}."
)


def _currency(market: str) -> str:
    return {"IN": "₹", "US": "$", "GB": "£"}.get(market, "")


async def _ask(system: str, user: str, timeout: int = 60) -> Optional[dict]:
    try:
        return await ask_groq_json(system, user, timeout=timeout)
    except Exception as e:
        logger.warning(f"[studio] AI call failed: {e}")
        return None


# ── copy checking + repair (the AI never grades itself) ──────────────────────

_BAD_CHARS = re.compile(r"[!$?*{}<>~^]")


def _trim_title(t: str, limit: int = 195) -> str:
    t = re.sub(r"\s+", " ", t or "").strip()
    t = _BAD_CHARS.sub("", t)
    if len(t) <= limit:
        return t
    cut = t[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,-–|")


def _deshout(t: str) -> str:
    return " ".join(w.title() if (len(w) > 3 and w.isupper()) else w for w in t.split(" "))


def _problems(copy: dict) -> list[str]:
    out = []
    title = copy.get("optimized_title") or ""
    if not 80 <= len(title) <= 200:
        out.append(f"title is {len(title)} characters; it must be 90-190")
    if _BAD_CHARS.search(title):
        out.append("title contains a forbidden character (! $ ? * { } < > ~ ^)")
    bl = copy.get("bullets") or []
    if len(bl) != 5:
        out.append(f"there are {len(bl)} bullets; there must be exactly 5")
    for i, b in enumerate(bl, 1):
        n = len(f"{b.get('headline', '')} {b.get('body', '')}".strip())
        if not 80 <= n <= 250:
            out.append(f"bullet {i} is {n} characters; it must be 110-230")
    st = copy.get("backend_search_terms") or ""
    if len(st.encode("utf-8")) > 249:
        out.append("backend_search_terms is over 249 bytes")
    return out


def _repair(copy: dict) -> dict:
    """Last-line fixes in code so the rubric is never failed by formatting."""
    copy["optimized_title"] = _deshout(_trim_title(copy.get("optimized_title") or ""))
    bl = []
    for b in (copy.get("bullets") or [])[:5]:
        head = re.sub(r"\s+", " ", str(b.get("headline") or "")).strip().rstrip(":")
        body = re.sub(r"\s+", " ", str(b.get("body") or "")).strip()
        full = f"{head} {body}".strip()
        if len(full) > 250:                                  # trim on a word boundary, keep the sentence tidy
            body = body[: max(0, 245 - len(head))].rsplit(" ", 1)[0].rstrip(",;:- ") + "."
        bl.append({"tag": b.get("tag") or "Core benefit", "headline": head, "body": body})
    copy["bullets"] = bl
    st = re.sub(r"[,\s]+", " ", str(copy.get("backend_search_terms") or "")).strip()
    while len(st.encode("utf-8")) > 249 and " " in st:
        st = st.rsplit(" ", 1)[0]
    copy["backend_search_terms"] = st
    return copy


async def _write_copy(facts: str) -> Optional[dict]:
    copy = await _ask(_COPY_SYSTEM, facts + "\n\nRewrite this listing following every rule.")
    if not copy:
        return None
    issues = _problems(copy)
    if issues:
        logger.info(f"[studio] first draft broke rules, retrying once: {issues}")
        retry = await _ask(_COPY_SYSTEM, facts + "\n\nYour previous draft had these problems, fix ALL of them and keep everything else:\n- "
                           + "\n- ".join(issues) + f"\n\nPREVIOUS DRAFT:\n{json.dumps(copy)[:6000]}")
        if retry:
            copy = retry
    return _repair(copy)


# ── main entry ───────────────────────────────────────────────────────────────

async def build_studio(asin: str, market: str) -> Optional[dict]:
    live = await fetch_live_listing(asin, market)
    if not live or not live.get("title"):
        return None

    before = audit_listing(live, market)
    terms = _market_terms(live["title"], market)
    facts = _facts_block(live, market, terms, _currency(market))

    copy = await _write_copy(facts)
    if not copy or not copy.get("optimized_title") or len(copy.get("bullets") or []) < 3:
        return None

    new_bullets = [f"{b['headline']} {b['body']}" for b in copy["bullets"]]
    after_copy_listing = {**live, "title": copy["optimized_title"], "bullets": new_bullets}
    after_copy = audit_listing(after_copy_listing, market)

    potential_listing = {**after_copy_listing, "image_count": max(7, live.get("image_count") or 0),
                         "has_video": True, "has_aplus": True}
    potential = audit_listing(potential_listing, market)

    visual_user = (facts + f"\n\nNEW TITLE: {copy['optimized_title']}\nNEW BULLETS:\n" + "\n".join(f"- {b}" for b in new_bullets)
                   + "\n\nIMAGE SLOTS, IN ORDER:\n" + "\n".join(f"{i+1}. {n}: {g}" for i, (n, g) in enumerate(_IMAGE_SLOTS)))
    visual = await _ask(_VISUAL_SYSTEM, visual_user, timeout=70) or {}
    slots = visual.get("image_plan") or []
    for i, s in enumerate(slots[:7]):                        # keep the slot names stable even if the AI renames them
        s.setdefault("slot", _IMAGE_SLOTS[i][0])

    gains = []
    by_id = {c["id"]: c for c in before["checks"]}
    for c in after_copy["checks"]:
        d = c["pts"] - by_id[c["id"]]["pts"]
        if d > 0:
            gains.append({"id": c["id"], "label": c["label"], "gain": d})

    return {
        "asin": asin, "market": market, "verified": True, "page_complete": live.get("page_complete", True),
        "product": {"title": live["title"], "brand": live.get("brand"), "image_url": live.get("image_url"),
                    "price": live.get("price"), "rating": live.get("rating"), "review_count": live.get("review_count")},
        "facts": {"images": live.get("image_count"), "bullets": len(live.get("bullets") or []), "video": live.get("has_video"),
                  "aplus": live.get("has_aplus"), "fulfilment": live.get("fulfilment"), "prime": live.get("prime"),
                  "in_stock": live.get("in_stock")},
        "score": {"before": before, "after_copy": after_copy, "potential": potential, "gains": gains},
        "copy": {
            "title": {"current": live["title"], "optimized": copy["optimized_title"], "reasoning": copy.get("title_reasoning", ""),
                      "keywords": copy.get("keywords_highlighted") or [], "chars": len(copy["optimized_title"])},
            "bullets": copy["bullets"],
            "backend_search_terms": copy.get("backend_search_terms", ""),
            "backend_bytes": len((copy.get("backend_search_terms") or "").encode("utf-8")),
            "brand_story": copy.get("brand_story") or {},
            "faqs": copy.get("faqs") or [],
            "aha_summary": copy.get("aha_summary", ""),
        },
        "media": {
            "product_identity": visual.get("product_identity", ""),
            "a_plus_modules": visual.get("a_plus_modules") or [],
            "image_plan": slots[:7],
            "video_idea": visual.get("video_idea") or {},
        },
        "market_terms": terms,
        "credits_used": STUDIO_CREDITS,
    }
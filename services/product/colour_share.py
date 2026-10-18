"""
services/product/colour_share.py
--------------------------------
Share of reviews per colour/option, read from the review cards that Amazon already
renders on the product page (each card carries a "Colour: Black" format-strip tag).
No extra Bright Data request: it reuses the HTML the detail route already fetched.

Honest by design: Amazon shows only ~8-13 reviews on the product page, so this is a
SAMPLE. Every row carries sample_size; below MIN_SAMPLE we return [] rather than
show a misleading percentage.
"""
import re
from collections import Counter

MIN_SAMPLE = 5
_LABELS = r"(?:colou?r|style|pattern|flavou?r|size|configuration|scent|material|team)"
_STRIP = re.compile(
    r'data-hook="format-strip"[^>]*>(.*?)</a>', re.I | re.S)
_TAG = re.compile(r"<[^>]+>")
_PART = re.compile(r"(?:^|\s)(" + _LABELS + r")\s*:\s*([^:]+?)(?=\s+" + _LABELS + r"\s*:|$)", re.I)


def _clean(s: str) -> str:
    s = _TAG.sub(" ", s)
    s = s.replace("&amp;", "&").replace("&nbsp;", " ").replace("&#39;", "'")
    return re.sub(r"\s+", " ", s).strip()


def parse_colour_share(html: str, max_rows: int = 8) -> list[dict]:
    """[{color, percentage_of_total_reviews, review_count, sample_size}] best first."""
    if not html:
        return []
    counts: Counter = Counter()
    total = 0
    for raw in _STRIP.findall(html):
        text = _clean(raw)
        parts = {m.group(1).lower().replace("colour", "color"): m.group(2).strip()
                 for m in _PART.finditer(text)}
        # prefer colour; fall back to style/pattern/flavour
        val = parts.get("color") or parts.get("style") or parts.get("pattern") or parts.get("flavor") or parts.get("flavour")
        if not val or len(val) > 60:
            continue
        counts[val.title() if val.islower() else val] += 1
        total += 1
    if total < MIN_SAMPLE:
        return []
    return [{
        "color": c,
        "percentage_of_total_reviews": round(n * 100.0 / total, 1),
        "review_count": n,
        "sample_size": total,
    } for c, n in counts.most_common(max_rows)]
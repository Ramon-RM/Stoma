"""
tests/test_scale_logic.py
Run from the backend folder:   python -m pytest tests/test_scale_logic.py -q
(or just: python tests/test_scale_logic.py)
Only pure logic is tested; no database, no Amazon.
"""
import logging
import os
import sys
import types
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def _stub(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m


if "config.database" not in sys.modules:           # standalone run: fake the app plumbing
    _stub("config")
    _stub("config.database", get_service_client=lambda: None)
    _stub("logs")
    _stub("logs.logger", get_logger=lambda n: logging.getLogger(n))

from bs4 import BeautifulSoup  # noqa: E402
from services.scraper.listing_extras import parse_main_price, parse_listing_extras  # noqa: E402
from services.scale.common import normalize_category, parse_ts  # noqa: E402
from services.scale.listing import build_fingerprint, plan_update, diff_offer  # noqa: E402
from services.scale.rules import evaluate, find_inflection, rank_drivers, ppc_from_days  # noqa: E402
from services.scale.groups import detect_entrants  # noqa: E402


# ── price parsing ────────────────────────────────────────────────────────────
def test_price_keeps_cents_and_ignores_carousel_and_list_price():
    html = """
    <div id="corePriceDisplay_desktop_feature_div">
      <span class="a-price a-text-price"><span class="a-offscreen">$39.99</span></span>
      <span class="a-price"><span class="a-offscreen">$24.99</span><span class="a-price-whole">24<span class="a-price-decimal">.</span></span></span>
    </div>
    <div id="sims-carousel"><span class="a-price"><span class="a-offscreen">$9.99</span></span></div>"""
    price, src = parse_main_price(BeautifulSoup(html, "html.parser"))
    assert (price, src) == (24.99, "primary")


def test_price_inr_with_thousands():
    html = '<div id="corePrice_feature_div"><span class="a-price"><span class="a-offscreen">₹1,160.00</span></span></div>'
    assert parse_main_price(BeautifulSoup(html, "html.parser")) == (1160.0, "primary")


def test_price_range_takes_lowest_for_stability():
    html = ('<div id="corePrice_feature_div"><span class="a-price-range">'
            '<span class="a-price"><span class="a-offscreen">₹1,360.00</span></span>'
            '<span class="a-price"><span class="a-offscreen">₹1,020.00</span></span></span></div>')
    assert parse_main_price(BeautifulSoup(html, "html.parser")) == (1020.0, "range")


def test_price_fallback_is_flagged():
    html = '<span class="a-price-whole">499.</span>'
    assert parse_main_price(BeautifulSoup(html, "html.parser")) == (499.0, "fallback")


def test_listing_extras():
    html = """
    <img id="landingImage" src="https://m.media-amazon.com/images/I/71abcDEF+L._AC_SL1500_.jpg">
    <div id="altImages"><img src="https://m.media-amazon.com/images/I/61xyz-AB._AC_US40_.jpg">
    <img src="https://m.media-amazon.com/images/I/71abcDEF+L._AC_US40_.jpg"></div>
    <div id="couponBadgeRegularVpc">Save 10% with coupon</div>
    <span>2K+ bought in past month</span>"""
    ex = parse_listing_extras(BeautifulSoup(html, "html.parser"))
    assert ex["main_image_id"] == "71abcDEF+L"
    assert ex["image_ids"] == ["71abcDEF+L", "61xyz-AB"]
    assert "coupon" in ex["coupon_text"].lower()
    assert ex["bought_past_month"] == 2000


# ── change detection ─────────────────────────────────────────────────────────
def _product(**kw):
    base = {"title": "Pot Stand", "bullet_points": ["a", "b"], "image_ids": ["i1", "i2"], "main_image_id": "i1",
            "price": 999.0, "price_source": "primary", "fulfilled_by_platform": True, "in_stock": True,
            "has_a_plus": False, "has_video": False}
    base.update(kw)
    return build_fingerprint(base)


def test_content_change_needs_two_sightings():
    last = _product()
    flick = _product(main_image_id="i9", image_ids=["i9", "i2"])
    first = plan_update(last, None, flick)
    assert first["events"] == [] and first["pending_fp"] is not None and first["confirmed_fp"] is None
    pend = {"fingerprint": flick, "captured_at": "2026-10-01T00:00:00+00:00"}
    second = plan_update(last, pend, flick)
    types_ = {e["event_type"] for e in second["events"]}
    assert "main_image_changed" in types_
    assert all(e["occurred_at"] == "2026-10-01T00:00:00+00:00" for e in second["events"])
    assert second["confirmed_fp"] is not None and second["clear_pending"]


def test_flicker_that_reverts_clears_pending():
    last = _product()
    pend = {"fingerprint": _product(title="Other"), "captured_at": "2026-10-01T00:00:00+00:00"}
    res = plan_update(last, pend, last)
    assert res["events"] == [] and res["clear_pending"] and res["confirmed_fp"] is None


def test_price_event_is_immediate_and_small_creep_is_silent():
    last = _product()
    drop = plan_update(last, None, _product(price=849.0))
    assert [e["event_type"] for e in drop["events"]] == ["price_drop"]
    assert drop["confirmed_fp"]["price"] == 849.0
    creep = plan_update(last, None, _product(price=985.0))          # -1.4%
    assert creep["events"] == [] and creep["confirmed_fp"] is None  # stored price held, no new row


def test_fallback_price_never_creates_events():
    last = _product()
    res = plan_update(last, None, _product(price=1500.0, price_source="fallback"))
    assert res["events"] == []


def test_empty_image_parse_is_not_a_removal():
    last = _product()
    new = _product(image_ids=[], main_image_id=None)
    pend = {"fingerprint": new, "captured_at": "2026-10-01T00:00:00+00:00"}
    res = plan_update(last, pend, new)
    assert "gallery_changed" not in {e["event_type"] for e in res["events"]}


# ── rules ────────────────────────────────────────────────────────────────────
def _rows(today, sales_prev, sales_cur, w=7, bsr=5000):
    rows = []
    for i in range(2 * w):
        day = today - timedelta(days=2 * w - 1 - i)
        rows.append({"day": day, "est_sales": sales_prev if i < w else sales_cur, "avg_bsr": bsr,
                     "avg_price": 20.0, "est_revenue": 0, "review_count": 10})
    return rows


RULE = {"metric": "est_sales", "direction": "up", "threshold_pct": 20, "window_days": 7}


def test_rule_triggers_on_20pct_rise():
    today = date(2026, 10, 3)
    ev = evaluate(RULE, _rows(today, 100, 130), today)
    assert ev["status"] == "ready" and ev["triggered"] and ev["change_pct"] == 30.0 and ev["confidence"] == "high"


def test_rule_waits_for_history():
    today = date(2026, 10, 3)
    ev = evaluate(RULE, _rows(today, 100, 130)[-5:], today)
    assert ev["status"] == "insufficient_history" and not ev["triggered"]


def test_rule_refuses_tiny_products():
    today = date(2026, 10, 3)
    ev = evaluate(RULE, _rows(today, 1, 3), today)
    assert ev["status"] == "too_small" and not ev["triggered"]


def test_bsr_improvement_counts_as_up():
    today = date(2026, 10, 3)
    rows = _rows(today, 100, 100)
    for r in rows[:7]:
        r["avg_bsr"] = 1000
    for r in rows[7:]:
        r["avg_bsr"] = 600        # rank improved 40%
    ev = evaluate({**RULE, "metric": "bsr"}, rows, today)
    assert ev["change_pct"] == 40.0 and ev["triggered"]


def test_drivers_prefer_events_just_before_the_rise():
    today = date(2026, 10, 3)
    rows = []
    for i in range(14):
        rows.append({"day": today - timedelta(days=13 - i), "est_sales": 100 if i < 8 else 160})
    infl = find_inflection(rows, "est_sales", +1)
    assert infl is not None
    evs = [
        {"event_type": "main_image_changed", "label": "Main image replaced", "occurred_at": (datetime.combine(infl, datetime.min.time(), timezone.utc) - timedelta(days=2)).isoformat()},
        {"event_type": "price_rise", "label": "Price rose", "occurred_at": (datetime.combine(infl, datetime.min.time(), timezone.utc) - timedelta(days=2)).isoformat()},
        {"event_type": "title_changed", "label": "Title changed", "occurred_at": (datetime.combine(infl, datetime.min.time(), timezone.utc) - timedelta(days=20)).isoformat()},
    ]
    drivers = rank_drivers(evs, infl, +1)
    assert [d["type"] for d in drivers] == ["main_image_changed", "price_rise"]   # old title change ignored, price rise demoted
    assert "2 days before the rise" in drivers[0]["relation"]


def test_ppc_inference_needs_enough_data():
    d0 = date(2026, 9, 20)
    started = [(d0 + timedelta(days=i), i >= 6) for i in range(10)]
    assert ppc_from_days(started) == "ads_started"
    assert ppc_from_days(started[:4]) is None


# ── groups / misc ────────────────────────────────────────────────────────────
def test_entrants_need_history_and_ignore_sponsored():
    prior = [[{"asin": "A"}, {"asin": "B"}]] * 2
    today = [{"asin": "A"}, {"asin": "N", "sponsored": True}, {"asin": "C"}]
    assert [e["asin"] for e in detect_entrants(today, prior)] == ["C"]
    assert detect_entrants(today, prior[:1]) == []


def test_category_normalizer_maps_amazon_text_to_curve_keys():
    assert normalize_category("Home & Kitchen") == "home_kitchen"
    assert normalize_category("Garden & Outdoors") == "outdoor_living"
    assert normalize_category("Clothing & Accessories") == "clothing"
    assert normalize_category("Something unknown") == "default"


def test_timestamp_parser_handles_short_fractions():
    assert parse_ts("2026-10-02T10:11:12.12345+00:00").microsecond == 123450
    assert parse_ts("2026-10-02T10:11:12Z").tzinfo is not None


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
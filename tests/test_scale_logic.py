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
from services.scale.groups import detect_entrants, rank_changes  # noqa: E402
from services.scale.billing import daily_charge, monthly_projection, blocked_users, billing_enabled  # noqa: E402
from services.scale.watchtower import build_alert_rows, build_digest, group_of, severity_for, DEFAULTS  # noqa: E402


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


# ── watchtower ───────────────────────────────────────────────────────────────
def test_low_stock_event_appears_once_and_ignores_count_changes():
    last = _product()
    low = _product(low_stock=3)
    pend = {"fingerprint": low, "captured_at": "2026-10-01T00:00:00+00:00"}
    first = plan_update(last, None, low)
    assert first["events"] == []                                   # needs a second sighting
    second = plan_update(last, pend, low)
    assert [e["event_type"] for e in second["events"]] == ["low_stock"]
    assert "3 left" in second["events"][0]["label"]
    # 3 -> 2 left is NOT a new change
    again = plan_update(second["confirmed_fp"], None, _product(low_stock=2))
    assert again["events"] == [] and again["pending_fp"] is None


def _evs():
    return [
        {"event_type": "price_drop", "label": "Price dropped 15.0%", "old_value": "999", "new_value": "849",
         "detail": {"pct": -15.0}},
        {"event_type": "price_rise", "label": "Price rose 2.5%", "old_value": "100", "new_value": "102.5",
         "detail": {"pct": 2.5}},
        {"event_type": "main_image_changed", "label": "Main image replaced", "detail": {},
         "occurred_at": "2026-09-01T00:00:00+00:00"},
    ]


def test_feed_rows_respect_tracking_date_mute_and_min_price():
    now = datetime(2026, 10, 3, tzinfo=timezone.utc)
    st = {**DEFAULTS, "min_price_pct": 5.0}
    rows = build_alert_rows("u1", "IN", "B0TEST", _evs(), st, "2026-09-20T00:00:00+00:00", now=now)
    kinds = [r["event_type"] for r in rows]
    assert kinds == ["price_drop"]                  # 2.5% rise below 5% filter; image change predates tracking
    assert rows[0]["severity"] == "urgent" and rows[0]["kind"] == "event"
    muted = build_alert_rows("u1", "IN", "B0TEST", _evs(), {**st, "muted_asins": ["B0TEST"]},
                             "2026-08-01T00:00:00+00:00", now=now)
    assert muted == []
    older = build_alert_rows("u1", "IN", "B0TEST", _evs(), DEFAULTS, "2026-08-01T00:00:00+00:00", now=now)
    assert {"main_image_changed", "price_drop", "price_rise"} == {r["event_type"] for r in older}


def test_severity_and_groups():
    assert severity_for("out_of_stock") == "urgent"
    assert severity_for("price_drop", -4) == "warning" and severity_for("price_drop", -12) == "urgent"
    assert severity_for("gallery_changed") == "info"
    assert group_of("event", "coupon_added") == "promo" and group_of("rank", None) == "rank"
    assert group_of("new_entrant", None) == "entrant" and group_of("event", "low_stock") == "stock"


def test_digest_escapes_amazon_text_and_groups_by_product():
    items = [
        {"asin": "A1", "title": "<script>alert(1)</script> Mat", "message": "Price dropped 15.0%",
         "old_value": "999", "new_value": "849", "severity": "urgent"},
        {"asin": "A1", "title": "<script>alert(1)</script> Mat", "message": "Main image replaced",
         "old_value": None, "new_value": None, "severity": "warning"},
        {"asin": "B2", "title": "Hose", "message": "Running low: only 3 left in stock",
         "old_value": None, "new_value": "3", "severity": "warning"},
    ]
    subject, body = build_digest(items)
    assert "3 competitor changes" in subject
    assert "<script>" not in body and "&lt;script&gt;" in body
    assert body.count("<ul") == 2                   # one block per product
    assert "Turn it off" in body                    # manage/opt-out line is always present


def test_rank_changes_need_history_and_ignore_small_moves():
    def day(order, spons=()):
        return [{"asin": a, "sponsored": a in spons} for a in order]
    prior = [day(["A", "B", "C", "D", "E", "F", "G", "H"])] * 3
    assert rank_changes(day(["B", "C", "D", "E", "F", "G", "H", "A"]), prior[:1], ["A"]) == []   # not enough history
    out = rank_changes(day(["B", "C", "D", "E", "F", "G", "H", "A"]), prior, ["A"])
    assert out[0]["event_type"] == "rank_drop" and out[0]["from"] == 1 and out[0]["to"] == 8
    small = rank_changes(day(["B", "A", "C", "D", "E", "F", "G", "H"]), prior, ["A"])
    assert small == []                                                                           # #1 -> #2 is noise
    gone = rank_changes(day(["B", "C", "D"]), prior, ["A"])
    assert gone[0]["to"] is None and gone[0]["severe"]
    # sponsored slots must not count as organic rank
    sp = rank_changes(day(["A", "B", "C", "D", "E", "F", "G", "H"], spons={"A"}), prior, ["A"])
    assert sp and sp[0]["to"] is None


def test_rank_gain_and_never_visible_products():
    def day(order):
        return [{"asin": a} for a in order]
    prior = [day(["B", "C", "D", "E", "F", "G", "H", "A"])] * 3
    up = rank_changes(day(["A", "B", "C", "D", "E", "F", "G", "H"]), prior, ["A"])
    assert up[0]["event_type"] == "rank_gain" and up[0]["to"] == 1
    assert rank_changes(day(["B"]), prior, ["ZZZ"]) == []                                       # never seen before


# ── billing ──────────────────────────────────────────────────────────────────
def test_daily_charge_rounds_up_once_per_user_and_is_float_safe():
    assert daily_charge(0) == 0
    assert daily_charge(1, rate=0.6) == 1            # a single product is never free
    assert daily_charge(3, rate=0.6) == 2            # 1.8 -> 2
    assert daily_charge(20, rate=0.6) == 12
    assert daily_charge(10, rate=0.7) == 7           # 7.000000000000001 must NOT become 8
    assert daily_charge(90, 5, rate=0.6, g_rate=1) == 59


def test_full_slots_fit_every_plan_allowance_without_being_trivial():
    """The point of the schedule: a fully used plan should consume most of the month's credits,
    but never overrun them from tracking alone."""
    plans = {"growth": (20, 0, 550), "pro": (55, 0, 1100), "scale": (90, 5, 3000)}
    for name, (slots, groups, credits) in plans.items():
        used = monthly_projection(slots, groups, rate=0.6, g_rate=1)
        assert 0.5 * credits <= used <= 0.95 * credits, (name, used, credits)
    assert monthly_projection(55, 0, rate=1.0) > 1100          # the OLD 1 credit/day rate overran Pro


def test_billing_is_off_and_blocks_nobody_by_default():
    assert billing_enabled() is False and billing_enabled("IN") is False
    assert blocked_users("IN") == set() and blocked_users("US") == set()


def test_billing_does_nothing_when_off():
    import asyncio
    from services.scale.billing import run_daily_billing
    res = asyncio.run(run_daily_billing())
    assert res["enabled"] is False                  # no database touched, nobody charged


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
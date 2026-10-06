"""
services/scale/listing.py
------------------------------------------------------------------------------
Turns every refresh the tracker already does into:
  * listing change EVENTS (title, bullets, images, coupon, price, ...)
  * DAILY METRICS (avg BSR, price, estimated sales) that never get pruned

Hook: call record_refresh(marketplace, asin, product_dict) right after a
snapshot is written. It never raises.

Trust rule: content changes (title/bullets/images/A+/video/seller/stock/FBA)
are only reported after being seen on TWO consecutive refreshes, so a flaky
scrape cannot invent a "title changed" event. Price/coupon/deal changes are
reported immediately (price comes only from the buy box, see listing_extras).
"""
import hashlib
import json
import re
from datetime import date, timedelta
from itertools import zip_longest
from typing import Optional

from config.database import get_service_client
from logs.logger import get_logger
from services.scale.common import (MARKETS, estimate_sales, parse_ts, q_for, today_utc, utcnow)

logger = get_logger(__name__)

CONTENT_KEYS = ("title", "bullets", "image_ids", "main_image_id", "has_a_plus",
                "has_video", "buybox_seller", "fba", "in_stock", "low_stock")
OFFER_KEYS = ("price", "coupon", "deal")
PRICE_EVENT_PCT = 2.0


def _norm(s) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def build_fingerprint(product: dict) -> dict:
    ids = list(product.get("image_ids") or [])[:12]
    price_ok = product.get("price_source") in ("primary", "range")
    price = product.get("price") if price_ok else None
    return {
        "title": _norm(product.get("title")),
        "bullets": [_norm(b) for b in (product.get("bullet_points") or [])][:10],
        "image_ids": ids,
        "main_image_id": product.get("main_image_id") or (ids[0] if ids else None),
        "has_a_plus": bool(product.get("has_a_plus")),
        "has_video": bool(product.get("has_video")),
        "buybox_seller": _norm(product.get("buybox_seller")) or None,
        "fba": bool(product.get("fulfilled_by_platform")),
        "in_stock": bool(product.get("in_stock", True)),
        "low_stock": product.get("low_stock") or None,
        "price": round(float(price), 2) if price else None,
        "coupon": _norm(product.get("coupon_text")) or None,
        "deal": _norm(product.get("deal_badge")) or None,
    }


def content_key(fp: dict) -> str:
    d = {k: fp.get(k) for k in CONTENT_KEYS}
    d["image_ids"] = sorted(d.get("image_ids") or [])
    d["low_stock"] = bool(d.get("low_stock"))        # 5 -> 4 left must not look like a new change
    return json.dumps(d, sort_keys=True, default=str)


def content_hash(fp: dict) -> str:
    return hashlib.sha1(content_key(fp).encode()).hexdigest()


def _ev(event_type: str, label: str, old=None, new=None, **detail) -> dict:
    return {"event_type": event_type, "label": label,
            "old_value": None if old is None else str(old)[:300],
            "new_value": None if new is None else str(new)[:300],
            "detail": detail}


def diff_offer(old: dict, new: dict) -> list[dict]:
    ev = []
    op, np_ = old.get("price"), new.get("price")
    if op and np_ and op > 0:
        pct = (np_ - op) / op * 100
        if abs(pct) >= PRICE_EVENT_PCT:
            ev.append(_ev("price_drop" if pct < 0 else "price_rise",
                          f"Price {'dropped' if pct < 0 else 'rose'} {abs(pct):.1f}%", op, np_, pct=round(pct, 1)))
    for key, noun in (("coupon", "Coupon"), ("deal", "Deal badge")):
        o, n = old.get(key), new.get(key)
        if not o and n:
            ev.append(_ev(f"{key}_added", f"{noun} added", None, n))
        elif o and not n:
            ev.append(_ev(f"{key}_removed", f"{noun} removed", o, None))
        elif o and n and o != n:
            ev.append(_ev(f"{key}_changed", f"{noun} changed", o, n))
    return ev


def diff_content(old: dict, new: dict, when: Optional[str] = None) -> list[dict]:
    ev = []
    if new.get("title") and old.get("title") != new["title"]:
        ev.append(_ev("title_changed", "Title changed", old.get("title"), new["title"]))
    if new.get("bullets") and old.get("bullets") != new["bullets"]:
        n = sum(1 for a, b in zip_longest(old.get("bullets") or [], new["bullets"]) if a != b)
        ev.append(_ev("bullets_changed", f"{n} bullet point{'s' if n != 1 else ''} changed",
                      " | ".join(old.get("bullets") or [])[:300], " | ".join(new["bullets"])[:300]))
    om, nm = old.get("main_image_id"), new.get("main_image_id")
    if om and nm and om != nm:
        ev.append(_ev("main_image_changed", "Main image replaced", om, nm))
    oi, ni = set(old.get("image_ids") or []), set(new.get("image_ids") or [])
    if oi and ni:                                   # an empty list means "parse failed", not "all removed"
        added, removed = (ni - oi) - {nm}, (oi - ni) - {om}
        if added or removed:
            ev.append(_ev("gallery_changed", f"Gallery changed (+{len(added)} / -{len(removed)} images)",
                          len(oi), len(ni), added=len(added), removed=len(removed)))
    for key, noun in (("has_a_plus", "A+ content"), ("has_video", "Video")):
        if not old.get(key) and new.get(key):
            ev.append(_ev(f"{'a_plus' if key == 'has_a_plus' else 'video'}_added", f"{noun} added"))
        elif old.get(key) and not new.get(key):
            ev.append(_ev(f"{'a_plus' if key == 'has_a_plus' else 'video'}_removed", f"{noun} removed"))
    if old.get("buybox_seller") and new.get("buybox_seller") and old["buybox_seller"] != new["buybox_seller"]:
        ev.append(_ev("buybox_changed", "Buy Box seller changed", old["buybox_seller"], new["buybox_seller"]))
    if old.get("fba") != new.get("fba"):
        ev.append(_ev("fulfillment_changed", "Fulfillment changed", "FBA" if old.get("fba") else "Merchant",
                      "FBA" if new.get("fba") else "Merchant"))
    if old.get("in_stock") and not new.get("in_stock"):
        ev.append(_ev("out_of_stock", "Went out of stock"))
    elif not old.get("in_stock") and new.get("in_stock"):
        ev.append(_ev("back_in_stock", "Back in stock"))
    if new.get("in_stock") and not old.get("low_stock") and new.get("low_stock"):
        ev.append(_ev("low_stock", f"Running low: only {new['low_stock']} left in stock", None, new["low_stock"]))
    if when:
        for e in ev:
            e["occurred_at"] = when
    return ev


def plan_update(last_fp: dict, pend: Optional[dict], fp: dict) -> dict:
    """
    PURE decision function (unit-tested).
      last_fp : latest confirmed fingerprint
      pend    : {'fingerprint', 'captured_at'} of an unconfirmed sighting, or None
      fp      : fingerprint from this refresh
    """
    events = diff_offer(last_fp, fp)
    merged = dict(fp)
    # Keep the stored price until a real >=2% move happens, so slow creep can't
    # hide a change and cents-level jitter can't spam new rows.
    if not any(e["event_type"].startswith("price_") for e in events):
        if last_fp.get("price") and fp.get("price") is not None:
            merged["price"] = last_fp["price"]
        elif last_fp.get("price") and fp.get("price") is None:
            merged["price"] = last_fp["price"]

    content_changed = content_key(fp) != content_key(last_fp)
    content_confirmed = False
    pending_fp, clear = None, False

    if not content_changed:
        clear = pend is not None
    elif pend and content_key(pend["fingerprint"]) == content_key(fp):
        events += diff_content(last_fp, fp, when=pend.get("captured_at"))
        content_confirmed, clear = True, True
    else:
        pending_fp, clear = fp, pend is not None
        for k in CONTENT_KEYS:                       # hold old content until confirmed
            merged[k] = last_fp.get(k)

    offer_changed = any(merged.get(k) != last_fp.get(k) for k in OFFER_KEYS)
    confirmed_fp = merged if (offer_changed or content_confirmed) else None
    return {"events": events, "confirmed_fp": confirmed_fp, "pending_fp": pending_fp, "clear_pending": clear}


# ── DB side ──────────────────────────────────────────────────────────────────
_LS = "competitor_listing_snapshots"


def _latest(db, m, asin, confirmed):
    r = (db.table(_LS).select("fingerprint,content_hash,captured_at").eq("marketplace", m).eq("asin", asin)
         .eq("confirmed", confirmed).order("captured_at", desc=True).limit(1).execute().data)
    return r[0] if r else None


def _insert(db, m, asin, fp, confirmed):
    db.table(_LS).insert({"marketplace": m, "asin": asin, "content_hash": content_hash(fp),
                          "fingerprint": fp, "confirmed": confirmed}).execute()


def process_listing(m: str, asin: str, product: dict) -> list[dict]:
    fp = build_fingerprint(product)
    if not fp["title"]:
        return []                                    # failed parse: never record
    db = get_service_client()
    last = _latest(db, m, asin, True)
    if not last:
        _insert(db, m, asin, fp, True)
        return []
    plan = plan_update(last["fingerprint"], _latest(db, m, asin, False), fp)
    if plan["clear_pending"]:
        db.table(_LS).delete().eq("marketplace", m).eq("asin", asin).eq("confirmed", False).execute()
    if plan["pending_fp"]:
        _insert(db, m, asin, plan["pending_fp"], False)
    if plan["confirmed_fp"]:
        _insert(db, m, asin, plan["confirmed_fp"], True)
    return plan["events"]


def _write_events(m: str, asin: str, events: list[dict]) -> None:
    if not events:
        return
    rows = []
    for e in events:
        row = {"marketplace": m, "asin": asin, "event_type": e["event_type"], "label": e["label"],
               "old_value": e.get("old_value"), "new_value": e.get("new_value"), "detail": e.get("detail") or {}}
        if e.get("occurred_at"):
            row["occurred_at"] = e["occurred_at"]
        rows.append(row)
    get_service_client().table("competitor_events").insert(rows).execute()


# ── daily metrics ────────────────────────────────────────────────────────────
def upsert_daily_metrics(m: str, asin: str, product: dict) -> None:
    db = get_service_client()
    day = today_utc().isoformat()
    cur = (db.table("competitor_metrics_daily").select("*").eq("marketplace", m).eq("asin", asin)
           .eq("day", day).limit(1).execute().data)
    row = cur[0] if cur else {"bsr_sum": 0, "n_bsr": 0, "price_sum": 0, "n_price": 0}
    bsr = product.get("bsr")
    price = product.get("price") if product.get("price_source") in ("primary", "range") else None
    if bsr:
        row["bsr_sum"], row["n_bsr"] = float(row["bsr_sum"]) + bsr, int(row["n_bsr"]) + 1
    if price:
        row["price_sum"], row["n_price"] = float(row["price_sum"]) + price, int(row["n_price"]) + 1
    avg_bsr = row["bsr_sum"] / row["n_bsr"] if row["n_bsr"] else None
    avg_price = row["price_sum"] / row["n_price"] if row["n_price"] else None
    category = product.get("bsr_category") or row.get("category")
    est = estimate_sales(m, avg_bsr, category) if avg_bsr else None
    db.table("competitor_metrics_daily").upsert({
        "marketplace": m, "asin": asin, "day": day,
        "bsr_sum": row["bsr_sum"], "n_bsr": row["n_bsr"], "price_sum": row["price_sum"], "n_price": row["n_price"],
        "avg_bsr": avg_bsr, "avg_price": avg_price, "est_sales": est,
        "est_revenue": round(est * avg_price, 2) if est and avg_price else None,
        "review_count": product.get("review_count") or row.get("review_count"),
        "rating": product.get("rating") or row.get("rating"),
        "category": category, "updated_at": utcnow().isoformat(),
    }, on_conflict="marketplace,asin,day").execute()


def record_refresh(m: str, asin: str, product: Optional[dict]) -> None:
    """The one hook the trackers call. Never raises."""
    try:
        if not product or not product.get("title") or m not in MARKETS:
            return
        events = process_listing(m, asin, product)
        upsert_daily_metrics(m, asin, product)
        _write_events(m, asin, events)
        if events:                                   # tell every Scale user tracking this ASIN
            from services.scale.watchtower import fan_out_events
            fan_out_events(m, asin, events)
    except Exception as e:
        logger.error(f"[scale] record_refresh failed {m}/{asin}: {e}")


# ── one-off backfill from existing snapshots ─────────────────────────────────
def backfill_daily_metrics(m: str) -> dict:
    """Builds daily rows from snapshots you already have, so rules have history on day one.
    Existing live rows are left untouched (ignore_duplicates)."""
    db = get_service_client()
    asins = sorted({r["asin"] for r in (q_for("watch", m, "asin").execute().data or [])})
    written = 0
    for asin in asins:
        snaps = (q_for("snap", m, "scraped_at,price,bsr,bsr_category,rating,review_count")
                 .eq("asin", asin).order("scraped_at").limit(3000).execute().data or [])
        by_day: dict = {}
        for s in snaps:
            d = parse_ts(s["scraped_at"])
            if d:
                by_day.setdefault(d.date().isoformat(), []).append(s)
        rows = []
        for day, items in by_day.items():
            bs = [float(i["bsr"]) for i in items if i.get("bsr")]
            ps = [float(i["price"]) for i in items if i.get("price")]
            avg_bsr = sum(bs) / len(bs) if bs else None
            avg_price = sum(ps) / len(ps) if ps else None
            cat = next((i.get("bsr_category") for i in items if i.get("bsr_category")), None)
            est = estimate_sales(m, avg_bsr, cat) if avg_bsr else None
            rows.append({"marketplace": m, "asin": asin, "day": day,
                         "bsr_sum": sum(bs), "n_bsr": len(bs), "price_sum": sum(ps), "n_price": len(ps),
                         "avg_bsr": avg_bsr, "avg_price": avg_price, "est_sales": est,
                         "est_revenue": round(est * avg_price, 2) if est and avg_price else None,
                         "review_count": items[-1].get("review_count"), "rating": items[-1].get("rating"),
                         "category": cat})
        if rows:
            db.table("competitor_metrics_daily").upsert(rows, on_conflict="marketplace,asin,day",
                                                        ignore_duplicates=True).execute()
            written += len(rows)
    return {"market": m, "asins": len(asins), "days_written": written}
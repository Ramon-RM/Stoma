"""
services/scale/watchtower.py
------------------------------------------------------------------------------
The "what did my competitors do while I slept?" layer.

  fan_out_events()  Called by record_refresh() when a refresh detects changes.
                    Writes one feed item per Scale user who tracks that ASIN.
  get_feed()        The Watchtower feed (Scale only).
  teaser()          Real counts of changes we spotted for ANY plan. No details,
                    so Growth/Pro users see what they are missing.
  send_digests()    One morning email per opted-in user, not one per event
                    (keeps you far inside the free email limit).

How fresh is it? Exactly as fresh as your refresh jobs: once a day for India,
as often as your US/UK cron runs. This is a daily watchtower, not real-time.
"""
import html as _html
from datetime import timedelta
from typing import Optional

from config.database import get_service_client
from logs.logger import get_logger
from services.scale.common import (asin_meta, latest_snapshot_map, parse_ts, q_for, tracked_rows, utcnow)
from services.scale.notify import send_charged_async
from services.scale.rules import _user_email, _user_is_scale, send_email

logger = get_logger(__name__)

EVENT_GROUPS = {
    "price":   ["price_drop", "price_rise"],
    "promo":   ["coupon_added", "coupon_removed", "coupon_changed", "deal_added", "deal_removed", "deal_changed"],
    "content": ["title_changed", "bullets_changed", "main_image_changed", "gallery_changed",
                "a_plus_added", "a_plus_removed", "video_added", "video_removed"],
    "stock":   ["out_of_stock", "back_in_stock", "low_stock"],
    "seller":  ["buybox_changed", "fulfillment_changed"],
}
ALL_GROUPS = list(EVENT_GROUPS) + ["rank", "entrant"]
GROUP_LABELS = {"price": "Price", "promo": "Coupons & deals", "content": "Listing content", "stock": "Stock",
                "seller": "Seller / fulfillment", "rank": "Keyword rank", "entrant": "New entrants"}
_TYPE_TO_GROUP = {t: g for g, ts in EVENT_GROUPS.items() for t in ts}
DEFAULTS = {"email_mode": "off", "email_groups": ["price", "promo", "content", "stock", "rank", "entrant"],
            "min_price_pct": 2.0, "muted_asins": []}
FEED_KINDS = ["event", "rank", "new_entrant"]


def group_of(kind: str, event_type: Optional[str]) -> str:
    if kind == "rank":
        return "rank"
    if kind == "new_entrant":
        return "entrant"
    return _TYPE_TO_GROUP.get(event_type or "", "content")


def severity_for(event_type: str, pct: Optional[float] = None) -> str:
    if event_type == "out_of_stock":
        return "urgent"
    if event_type == "price_drop":
        return "urgent" if pct is not None and abs(pct) >= 10 else "warning"
    if event_type in ("low_stock", "main_image_changed", "title_changed", "coupon_added", "deal_added", "rank_drop"):
        return "warning"
    return "info"


# ── settings ─────────────────────────────────────────────────────────────────
def get_settings(user_id: str, m: str) -> dict:
    r = (get_service_client().table("watchtower_settings").select("*").eq("user_id", user_id)
         .eq("marketplace", m).limit(1).execute().data)
    if not r:
        return dict(DEFAULTS)
    row = r[0]
    return {"email_mode": row["email_mode"], "email_groups": row["email_groups"] or [],
            "min_price_pct": float(row["min_price_pct"]), "muted_asins": row["muted_asins"] or []}


def save_settings(user_id: str, m: str, p: dict) -> dict:
    if p.get("email_mode") not in ("off", "digest", "instant"):
        raise ValueError("Email mode must be off, digest or instant.")
    groups = [g for g in p.get("email_groups", []) if g in ALL_GROUPS]
    if not 0.5 <= float(p.get("min_price_pct", 2)) <= 50:
        raise ValueError("Minimum price move must be between 0.5% and 50%.")
    tracked = {r["asin"] for r in tracked_rows(user_id, m)}
    muted = [a.upper().strip() for a in p.get("muted_asins", []) if a.upper().strip() in tracked]
    row = {"user_id": user_id, "marketplace": m, "email_mode": p["email_mode"], "email_groups": groups,
           "min_price_pct": float(p.get("min_price_pct", 2)), "muted_asins": muted,
           "updated_at": utcnow().isoformat()}
    get_service_client().table("watchtower_settings").upsert(row, on_conflict="user_id,marketplace").execute()
    return get_settings(user_id, m)


# ── fan-out ──────────────────────────────────────────────────────────────────
def build_alert_rows(user_id: str, m: str, asin: str, events: list[dict], settings: dict,
                     tracking_since, now=None) -> list[dict]:
    """PURE. Decides which detected events become feed items for one user."""
    if asin in settings.get("muted_asins", []):
        return []
    since = parse_ts(tracking_since)
    now = now or utcnow()
    rows = []
    for e in events:
        when = parse_ts(e.get("occurred_at")) or now
        if since and when < since:
            continue                                   # happened before THIS user started tracking
        pct = (e.get("detail") or {}).get("pct")
        if e["event_type"].startswith("price_") and pct is not None and abs(pct) < float(settings.get("min_price_pct", 2)):
            continue
        rows.append({
            "user_id": user_id, "marketplace": m, "asin": asin, "kind": "event", "event_type": e["event_type"],
            "message": e["label"], "old_value": e.get("old_value"), "new_value": e.get("new_value"),
            "change_pct": pct, "severity": severity_for(e["event_type"], pct), "triggered_at": when.isoformat(),
        })
    return rows


def critical_items(rows: list[dict], settings: dict) -> list[dict]:
    """PURE. Which of these new feed rows deserve an immediate email."""
    from services.scale.notify import CRITICAL, INSTANT_MIN_DROP_PCT
    wanted = set(settings.get("email_groups") or [])
    out = []
    for r in rows:
        t = r.get("event_type")
        if t not in CRITICAL or group_of("event", t) not in wanted:
            continue
        if t == "price_drop" and abs(r.get("change_pct") or 0) < INSTANT_MIN_DROP_PCT:
            continue
        out.append(r)
    return out


def _instant_email(user_id: str, m: str, asin: str, saved: list[dict], settings: dict) -> None:
    """One email per listing per refresh (5 credits). Never raises. Rows that were emailed are marked so the digest skips them."""
    try:
        items = critical_items(saved, settings)
        if not items:
            return
        from services.scale.notify import build_event_email, gather_activity, send_charged
        title = (asin_meta(m, [asin]).get(asin) or {}).get("title") or asin
        subject, body = build_event_email(title, asin, items, gather_activity(user_id, m, asin, 7))
        status = send_charged(user_id, m, subject, body, f"instant:{asin}")
        logger.info(f"[watchtower] instant email user={user_id} {m}/{asin}: {status}")
        ids = [r["id"] for r in items if r.get("id")]
        if status == "sent" and ids:
            get_service_client().table("scale_alerts").update({"emailed": True}).in_("id", ids).execute()
    except Exception as e:
        logger.error(f"[watchtower] instant email failed {m}/{asin}: {e}")


def fan_out_events(m: str, asin: str, events: list[dict]) -> int:
    """Never raises. Returns the number of feed items created."""
    try:
        if not events:
            return 0
        db = get_service_client()
        trackers = q_for("watch", m, "user_id,tracking_since").eq("asin", asin).execute().data or []
        cache, created = {}, 0
        for t in trackers:
            if not _user_is_scale(t["user_id"], m, cache):
                continue
            st = get_settings(t["user_id"], m)
            rows = build_alert_rows(t["user_id"], m, asin, events, st, t["tracking_since"])
            if rows:
                saved = db.table("scale_alerts").insert(rows).execute().data or []
                created += len(rows)
                if st.get("email_mode") == "instant":
                    _instant_email(t["user_id"], m, asin, saved, st)
        return created
    except Exception as e:
        logger.error(f"[watchtower] fan_out failed {m}/{asin}: {e}")
        return 0


# ── feed / teaser ────────────────────────────────────────────────────────────
def get_feed(user_id: str, m: str, days: int = 14, asin: Optional[str] = None, limit: int = 200) -> dict:
    db = get_service_client()
    since = (utcnow() - timedelta(days=days)).isoformat()
    q = (db.table("scale_alerts")
         .select("id,asin,kind,event_type,message,old_value,new_value,change_pct,severity,narrative,is_read,triggered_at")
         .eq("user_id", user_id).eq("marketplace", m).in_("kind", FEED_KINDS)
         .gte("triggered_at", since).order("triggered_at", desc=True).limit(limit))
    if asin:
        q = q.eq("asin", asin.upper().strip())
    rows = q.execute().data or []
    meta = asin_meta(m, {r["asin"] for r in rows})
    last24, cutoff = {}, utcnow() - timedelta(hours=24)
    for r in rows:
        r["group"] = group_of(r["kind"], r.get("event_type"))
        r["title"] = (meta.get(r["asin"]) or {}).get("title")
        r["image_url"] = (meta.get(r["asin"]) or {}).get("image_url")
        if (parse_ts(r["triggered_at"]) or cutoff) >= cutoff:
            last24[r["group"]] = last24.get(r["group"], 0) + 1
    snaps = latest_snapshot_map(m, [t["asin"] for t in tracked_rows(user_id, m)])
    last_scan = max(snaps.values(), default=None)
    return {"items": rows, "summary": {"last_24h": last24, "unread": sum(1 for r in rows if not r["is_read"])},
            "last_scan_at": last_scan, "group_labels": GROUP_LABELS}


def teaser(user_id: str, m: str) -> dict:
    """Counts only. Real data, no details. Works for any plan, never reveals what changed."""
    rows = tracked_rows(user_id, m)
    if not rows:
        return {"changes_7d": 0, "products_affected": 0, "by_group": {}}
    since_map = {r["asin"]: parse_ts(r["tracking_since"]) for r in rows}
    evs = (get_service_client().table("competitor_events").select("asin,event_type,occurred_at")
           .eq("marketplace", m).in_("asin", list(since_map))
           .gte("occurred_at", (utcnow() - timedelta(days=7)).isoformat()).execute().data or [])
    by_group, products, n = {}, set(), 0
    for e in evs:
        when, since = parse_ts(e["occurred_at"]), since_map.get(e["asin"])
        if since and when and when < since:
            continue
        n += 1
        products.add(e["asin"])
        g = group_of("event", e["event_type"])
        by_group[g] = by_group.get(g, 0) + 1
    return {"changes_7d": n, "products_affected": len(products), "by_group": by_group}


# ── morning digest ───────────────────────────────────────────────────────────
_DOT = {"urgent": "#ef4444", "warning": "#f5a623", "info": "#2d7ef7"}


def build_digest(items: list[dict], base_url: str = "https://sellsi.site") -> tuple[str, str]:
    """PURE. items need: asin,title,message,old_value,new_value,severity. Everything from Amazon is escaped."""
    esc = lambda s: _html.escape(str(s or ""))
    by_asin: dict = {}
    for it in items:
        by_asin.setdefault(it["asin"], []).append(it)
    blocks = []
    for asin, its in by_asin.items():
        lines = "".join(
            f'<li style="margin:4px 0"><span style="color:{_DOT.get(i.get("severity"), "#2d7ef7")}">&#9679;</span> '
            f'{esc(i["message"])}'
            + (f' <span style="color:#6b7280">({esc(i["old_value"])} &rarr; {esc(i["new_value"])})</span>'
               if i.get("old_value") and i.get("new_value") and len(str(i["old_value"])) < 40 else "")
            + "</li>" for i in its)
        blocks.append(f'<p style="margin:16px 0 4px"><b>{esc((its[0].get("title") or asin)[:90])}</b></p>'
                      f'<ul style="margin:0;padding-left:18px">{lines}</ul>')
    n = len(items)
    subject = f"Sellsi Watchtower: {n} competitor change{'s' if n != 1 else ''} overnight"
    body = (f'<div style="font-family:Arial,sans-serif;font-size:14px;color:#111">'
            f'<p>Here is what changed on the competitors you track:</p>{"".join(blocks)}'
            f'<p style="margin-top:24px"><a href="{base_url}/competitor">Open the Watchtower</a></p>'
            f'<p style="color:#6b7280;font-size:12px">You get this because you turned on the morning digest. '
            f'Turn it off any time in Competitor Tracker &rarr; Watchtower &rarr; Settings. '
            f'Changes are checked once a day.</p></div>')
    return subject, body


async def send_digests() -> dict:
    db = get_service_client()
    prefs = db.table("watchtower_settings").select("*").in_("email_mode", ["digest", "instant"]).execute().data or []
    summary = {"users": len(prefs), "sent": 0, "skipped": 0, "failed": 0, "no_credits": 0}
    cache = {}
    for st in prefs:
        try:
            uid, m = st["user_id"], st["marketplace"]
            if not _user_is_scale(uid, m, cache):
                summary["skipped"] += 1
                continue
            rows = (db.table("scale_alerts").select("id,asin,kind,event_type,message,old_value,new_value,severity")
                    .eq("user_id", uid).eq("marketplace", m).in_("kind", FEED_KINDS).eq("emailed", False)
                    .gte("triggered_at", (utcnow() - timedelta(hours=48)).isoformat())
                    .order("triggered_at", desc=True).limit(80).execute().data or [])
            wanted = set(st["email_groups"] or [])
            rows = [r for r in rows if group_of(r["kind"], r.get("event_type")) in wanted]
            if not rows:
                summary["skipped"] += 1
                continue
            meta = asin_meta(m, {r["asin"] for r in rows})
            for r in rows:
                r["title"] = (meta.get(r["asin"]) or {}).get("title")
            subject, body = build_digest(rows)
            status = await send_charged_async(uid, m, subject, body, f"digest:{m}")
            if status == "no_credits":
                summary["no_credits"] += 1        # not sent, not charged; the items stay in the feed and in tomorrow's digest
                continue
            ok = status == "sent"
            if ok:
                db.table("scale_alerts").update({"emailed": True}).in_("id", [r["id"] for r in rows]).execute()
                db.table("watchtower_settings").update({"last_digest_at": utcnow().isoformat()}) \
                    .eq("user_id", uid).eq("marketplace", m).execute()
                summary["sent"] += 1
            else:
                summary["failed"] += 1
        except Exception as e:
            logger.error(f"[watchtower] digest failed: {e}")
            summary["failed"] += 1
    return summary
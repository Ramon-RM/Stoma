"""
services/competitor/alert_engine.py
-------------------------------------
Compares latest snapshot against previous snapshot.
Writes alert rows when configured thresholds are crossed.

Called by:
  - workers/alert_checker.py  (runs at midnight for all tracked ASINs)
  - tracker.py refresh_competitor (on manual refresh)

Functions:
  check_and_create_alerts(asin, platform, old, new, watchlist_rows)
  get_severity(alert_type, change_pct) → AlertSeverity
"""

from datetime import datetime, timezone
from config.database import get_service_client
from config.constants import Platform
from logs.logger import get_logger

logger = get_logger(__name__)


def check_and_create_alerts(
    asin:          str,
    platform:      Platform,
    old:           dict,    # previous snapshot values
    new:           dict,    # latest snapshot values
    watchlist_rows: list,   # all users tracking this ASIN
) -> int:
    """
    Compares old vs new snapshot. Creates alert rows for every user
    whose configured threshold was crossed.
    Returns number of alerts created.
    """
    alerts_created = 0
    triggered      = _detect_changes(old, new)

    if not triggered:
        return 0

    db = get_service_client()

    for wl in watchlist_rows:
        user_id  = wl["user_id"]
        rows     = []

        for change in triggered:
            alert_type = change["type"]
            should_alert = _should_alert_user(wl, change)
            if not should_alert:
                continue

            severity = _get_severity(alert_type, change.get("pct", 0))
            message  = _build_message(change, new)

            rows.append({
                "user_id":      user_id,
                "asin":         asin,
                "platform":     platform.value,
                "alert_type":   alert_type,
                "severity":     severity,
                "message":      message,
                "old_value":    str(change.get("old", "")),
                "new_value":    str(change.get("new", "")),
                "triggered_at": datetime.now(timezone.utc).isoformat(),
                "is_read":      False,
            })

        if rows:
            n = _insert_alerts(db, rows)
            alerts_created += n
            logger.info(f"Created {n}/{len(rows)} alerts for user={user_id} asin={asin}")

    return alerts_created


def _insert_alerts(db, rows: list) -> int:
    """
    Insert alert rows. Never fails silently: the real database error is logged, and if the
    old_value / new_value columns reject the text ("₹499", "#1,234" in a numeric column),
    the rows are saved again without them (the message already carries both values).
    """
    try:
        db.table("alerts").insert(rows).execute()
        return len(rows)
    except Exception as e:
        logger.error(f"ALERT INSERT FAILED ({len(rows)} rows): {e}")
    try:
        slim = [{k: v for k, v in r.items() if k not in ("old_value", "new_value")} for r in rows]
        db.table("alerts").insert(slim).execute()
        logger.warning("Alerts saved WITHOUT old_value/new_value - check the column types of the alerts table")
        return len(slim)
    except Exception as e:
        logger.error(f"ALERT INSERT FAILED AGAIN (without old/new values): {e}")
        return 0


def _detect_changes(old: dict, new: dict) -> list[dict]:
    """
    Compares two snapshots and returns a list of detected changes.
    Each change is a dict with: type, pct, old, new
    """
    changes = []

    old_price   = old.get("price") or 0
    new_price   = new.get("price") or 0
    old_bsr     = old.get("bsr")
    new_bsr     = new.get("bsr")
    old_reviews = old.get("review_count") or 0
    new_reviews = new.get("review_count") or 0
    old_stock   = old.get("in_stock", True)
    new_stock   = new.get("in_stock", True)

    # Price change
    if old_price > 0 and new_price > 0:
        price_pct = ((new_price - old_price) / old_price) * 100
        if price_pct <= -1:   # dropped by at least 1%
            changes.append({
                "type": "price_drop",
                "pct":  abs(price_pct),
                "old":  f"₹{old_price:.0f}",
                "new":  f"₹{new_price:.0f}",
            })
        elif price_pct >= 1:  # rose by at least 1%
            changes.append({
                "type": "price_rise",
                "pct":  price_pct,
                "old":  f"₹{old_price:.0f}",
                "new":  f"₹{new_price:.0f}",
            })

    # BSR change (lower BSR = better rank)
    if old_bsr and new_bsr:
        bsr_pct = ((old_bsr - new_bsr) / old_bsr) * 100  # positive = improved
        if bsr_pct >= 5:    # rank improved by 5%+
            changes.append({
                "type": "bsr_improve",
                "pct":  bsr_pct,
                "old":  f"#{old_bsr:,}",
                "new":  f"#{new_bsr:,}",
            })
        elif bsr_pct <= -5:  # rank declined
            changes.append({
                "type": "bsr_decline",
                "pct":  abs(bsr_pct),
                "old":  f"#{old_bsr:,}",
                "new":  f"#{new_bsr:,}",
            })

    # Review spike — sudden jump in reviews (could be fake reviews)
    if old_reviews > 0 and new_reviews > old_reviews:
        review_jump_pct = ((new_reviews - old_reviews) / old_reviews) * 100
        if review_jump_pct >= 10:  # 10%+ jump in review count
            changes.append({
                "type": "review_spike",
                "pct":  review_jump_pct,
                "old":  str(old_reviews),
                "new":  str(new_reviews),
            })

    # Stock change
    if old_stock and not new_stock:
        changes.append({"type": "out_of_stock", "pct": 0, "old": "In stock", "new": "Out of stock"})
    elif not old_stock and new_stock:
        changes.append({"type": "back_in_stock", "pct": 0, "old": "Out of stock", "new": "In stock"})

    return changes


def _should_alert_user(wl: dict, change: dict) -> bool:
    """
    Checks if this change crosses the user's configured threshold.
    """
    alert_type = change["type"]
    pct        = change.get("pct", 0)

    if alert_type in ("price_drop", "price_rise"):
        threshold = wl.get("alert_price_change_pct", 5.0)
        return pct >= threshold

    if alert_type in ("bsr_improve", "bsr_decline"):
        threshold = wl.get("alert_bsr_change_pct", 10.0)
        return pct >= threshold

    if alert_type == "review_spike":
        return wl.get("alert_review_spike", True)

    if alert_type in ("out_of_stock", "back_in_stock"):
        return wl.get("alert_stock_change", True)

    return False


def _get_severity(alert_type: str, pct: float) -> str:
    """Maps alert type + magnitude to severity level."""
    if alert_type == "out_of_stock":
        return "urgent"
    if alert_type == "back_in_stock":
        return "info"
    if alert_type == "review_spike":
        return "warning"
    if alert_type in ("price_drop", "price_rise"):
        if pct >= 20:
            return "urgent"
        if pct >= 10:
            return "warning"
        return "info"
    if alert_type in ("bsr_improve", "bsr_decline"):
        if pct >= 30:
            return "urgent"
        if pct >= 15:
            return "warning"
        return "info"
    return "info"


def _build_message(change: dict, new_data: dict) -> str:
    """Builds a human-readable alert message in plain English."""
    t   = change["type"]
    pct = change.get("pct", 0)
    old = change.get("old", "")
    new = change.get("new", "")

    messages = {
        "price_drop":    f"Price dropped {pct:.1f}% — from {old} to {new}",
        "price_rise":    f"Price increased {pct:.1f}% — from {old} to {new}",
        "bsr_improve":   f"BSR improved {pct:.1f}% — from {old} to {new} (selling more)",
        "bsr_decline":   f"BSR declined {pct:.1f}% — from {old} to {new} (selling less)",
        "review_spike":  f"Review count jumped {pct:.1f}% — from {old} to {new} reviews",
        "out_of_stock":  f"Product went out of stock",
        "back_in_stock": f"Product is back in stock",
    }
    return messages.get(t, f"Change detected: {old} → {new}")


def run_alert_check_for_asin(asin: str, platform: Platform) -> int:
    """
    Fetches last 2 snapshots for an ASIN and runs alert check.
    Called by the nightly worker for every tracked ASIN.
    Returns number of alerts created.
    """
    try:
        db = get_service_client()

        # Get last 2 snapshots
        snap_res = (
            db.table("competitor_snapshots")
            .select("*")
            .eq("asin", asin)
            .eq("platform", platform.value)
            .order("scraped_at", desc=True)
            .limit(2)
            .execute()
        )
        snaps = snap_res.data or []
        if len(snaps) < 2:
            logger.info(f"Alert check {asin}: only {len(snaps)} snapshot(s), need 2")
            return 0   # Need at least 2 snapshots to compare

        new_snap = snaps[0]
        old_snap = snaps[1]

        # Get all users tracking this ASIN
        wl_res = (
            db.table("competitor_watchlist")
            .select("user_id, alert_price_change_pct, alert_bsr_change_pct, alert_review_spike, alert_stock_change")
            .eq("asin", asin)
            .eq("platform", platform.value)
            .execute()
        )
        watchlist_rows = wl_res.data or []
        if not watchlist_rows:
            return 0

        n = check_and_create_alerts(asin, platform, old_snap, new_snap, watchlist_rows)
        logger.info(f"Alert check {asin}: price {old_snap.get('price')}->{new_snap.get('price')} "
                    f"bsr {old_snap.get('bsr')}->{new_snap.get('bsr')} -> {n} alert(s)")
        return n

    except Exception as e:
        logger.error(f"Alert check failed for {asin}: {e}")
        return 0


def _minute(ts) -> str:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ts)[:16]


def backfill_alerts(asin: str, platform: Platform, user_id: str = None) -> int:
    """
    Builds the alerts that SHOULD already exist from the snapshot history (every consecutive pair of
    snapshots since the user started tracking), skipping any that are already saved. Each alert keeps
    the time of the snapshot where the change was seen. Safe to run any number of times.
    """
    try:
        db = get_service_client()
        q = (db.table("competitor_watchlist")
             .select("user_id, tracking_since, alert_price_change_pct, alert_bsr_change_pct, alert_review_spike, alert_stock_change")
             .eq("asin", asin).eq("platform", platform.value))
        if user_id:
            q = q.eq("user_id", user_id)
        wls = q.execute().data or []
        if not wls:
            return 0
        snaps = (db.table("competitor_snapshots").select("*").eq("asin", asin).eq("platform", platform.value)
                 .order("scraped_at", desc=False).limit(500).execute().data or [])
        if len(snaps) < 2:
            return 0

        made, now = 0, datetime.now(timezone.utc)
        for wl in wls:
            since = _minute(wl.get("tracking_since")) if wl.get("tracking_since") else ""
            have = {(a["alert_type"], _minute(a["triggered_at"])) for a in (
                db.table("alerts").select("alert_type, triggered_at").eq("user_id", wl["user_id"]).eq("asin", asin)
                .execute().data or [])}
            rows = []
            for old, new in zip(snaps, snaps[1:]):
                if since and _minute(new["scraped_at"]) < since:
                    continue                                   # happened before this user started tracking
                for change in _detect_changes(old, new):
                    if not _should_alert_user(wl, change):
                        continue
                    key = (change["type"], _minute(new["scraped_at"]))
                    if key in have:
                        continue
                    have.add(key)
                    age_days = (now - datetime.fromisoformat(str(new["scraped_at"]).replace("Z", "+00:00"))).days
                    rows.append({
                        "user_id": wl["user_id"], "asin": asin, "platform": platform.value,
                        "alert_type": change["type"], "severity": _get_severity(change["type"], change.get("pct", 0)),
                        "message": _build_message(change, new),
                        "old_value": str(change.get("old", "")), "new_value": str(change.get("new", "")),
                        "triggered_at": new["scraped_at"], "is_read": age_days >= 2,
                    })
            if rows:
                made += _insert_alerts(db, rows)
        if made:
            logger.info(f"Backfilled {made} alert(s) for {asin}")
        return made
    except Exception as e:
        logger.error(f"Alert backfill failed for {asin}: {e}")
        return 0
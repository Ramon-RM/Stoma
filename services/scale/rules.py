"""
services/scale/rules.py
------------------------------------------------------------------------------
Trend rules ("alert me if est. sales are up 20% vs the previous 7 days"),
driver attribution ("what changed just before it?"), the AI narrative and the
nightly runner.

Honesty rules baked in:
  * est_sales / est_revenue come from BSR, so every alert carries a confidence
    label and rules refuse to fire on products too small to measure.
  * Drivers are TIMING matches ("seen 2 days before the rise"), never proof.
  * Ad activity is only ever INFERRED from sponsored placements, and says so.
"""
import asyncio
import math
from datetime import date, timedelta
from typing import Optional

from config.database import get_service_client
from logs.logger import get_logger
from services.scale.common import (MAX_RULES, asin_meta, parse_ts, today_utc, tracked_row, utcnow)

logger = get_logger(__name__)

METRICS = {"est_sales": "Estimated sales", "est_revenue": "Estimated revenue", "price": "Price",
           "bsr": "Sales rank (BSR)", "reviews": "Review count"}
DIRECTIONS = ("up", "down", "either")
WINDOWS = (7, 30, 90)
MIN_SALES_FLOOR = 5.0          # units/month; below this BSR noise swamps the signal
_FIELD = {"est_sales": "est_sales", "est_revenue": "est_revenue", "price": "avg_price",
          "bsr": "avg_bsr", "reviews": "review_count"}

IMPORTANCE = {
    "main_image_changed": 5, "price_drop": 5, "price_rise": 5, "out_of_stock": 5, "back_in_stock": 5,
    "title_changed": 4, "coupon_added": 4, "deal_added": 4,
    "coupon_removed": 3, "coupon_changed": 3, "deal_removed": 3, "deal_changed": 3, "bullets_changed": 3,
    "a_plus_added": 3, "a_plus_removed": 3, "video_added": 3, "buybox_changed": 3, "fulfillment_changed": 3,
    "video_removed": 2, "gallery_changed": 2, "low_stock": 4,
}
# A price RISE rarely explains a sales jump; an out-of-stock never does (and vice versa).
UNLIKELY_UP = {"price_rise": 0.4, "out_of_stock": 0.1, "low_stock": 0.3, "coupon_removed": 0.4, "deal_removed": 0.4}
UNLIKELY_DOWN = {"price_drop": 0.4, "back_in_stock": 0.1, "coupon_added": 0.4, "deal_added": 0.4}


# ── evaluation (pure) ────────────────────────────────────────────────────────
def _val(r: dict, metric: str) -> Optional[float]:
    v = r.get(_FIELD[metric])
    return float(v) if v is not None else None


def _mean(vals) -> Optional[float]:
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _confidence(cur_rows: list[dict]) -> str:
    m = _mean([float(r["avg_bsr"]) for r in cur_rows if r.get("avg_bsr")])
    if m is None:
        return "low"
    return "high" if m < 20_000 else "medium" if m < 100_000 else "low"


def evaluate(rule: dict, rows: list[dict], today: Optional[date] = None) -> dict:
    """Compares the last `window_days` against the `window_days` before them."""
    today = today or today_utc()
    w, metric = int(rule["window_days"]), rule["metric"]
    thr = float(rule["threshold_pct"])
    need = math.ceil(w * 1.5)
    first = min((r["day"] for r in rows), default=None)
    have = (today - first).days + 1 if first else 0
    out = {"status": "insufficient_history", "window_days": w, "days_tracked": have, "days_needed": need,
           "cur_days": 0, "prev_days": 0, "change_pct": None, "cur_mean": None, "prev_mean": None,
           "confidence": None, "triggered": False}

    cur_start = today - timedelta(days=w - 1)
    prev_start = cur_start - timedelta(days=w)
    cur = [r for r in rows if cur_start <= r["day"] <= today]
    prev = [r for r in rows if prev_start <= r["day"] < cur_start]
    out["cur_days"], out["prev_days"] = len(cur), len(prev)
    min_cov = max(2, math.ceil(w * 0.5))
    if len(cur) < min_cov or len(prev) < min_cov:
        return out

    cm, pm = _mean([_val(r, metric) for r in cur]), _mean([_val(r, metric) for r in prev])
    if cm is None or pm is None or pm <= 0:
        out["status"] = "no_baseline"
        return out
    if metric in ("est_sales", "est_revenue"):
        sc = _mean([_val(r, "est_sales") for r in cur]) or 0
        sp = _mean([_val(r, "est_sales") for r in prev]) or 0
        if max(sc, sp) < MIN_SALES_FLOOR:
            out["status"] = "too_small"
            return out

    change = (pm - cm) / pm * 100 if metric == "bsr" else (cm - pm) / pm * 100   # + always = "better/more"
    d = rule["direction"]
    hit = (d == "up" and change >= thr) or (d == "down" and change <= -thr) or (d == "either" and abs(change) >= thr)
    out.update(status="ready", change_pct=round(change, 1), cur_mean=round(cm, 2), prev_mean=round(pm, 2),
               confidence=_confidence(cur), triggered=bool(hit))
    return out


# ── attribution (pure) ───────────────────────────────────────────────────────
def find_inflection(rows: list[dict], metric: str, sign: int) -> Optional[date]:
    """Day where the (2-day) level moved most in the direction of the change."""
    series = [(r["day"], _val(r, metric)) for r in rows if _val(r, metric) is not None]
    if len(series) < 5:
        return None
    best, best_score = None, None
    for i in range(2, len(series) - 1):
        before = _mean([v for _, v in series[i - 2:i]])
        after = _mean([v for _, v in series[i:i + 2]])
        score = sign * (after - before)
        if best_score is None or score > best_score:
            best, best_score = series[i][0], score
    return best if best_score and best_score > 0 else None


def rank_drivers(events: list[dict], infl: date, sign: int, limit: int = 4) -> list[dict]:
    unlikely = UNLIKELY_UP if sign > 0 else UNLIKELY_DOWN
    word = "rise" if sign > 0 else "drop"
    out = []
    for e in events:
        ts = parse_ts(e.get("occurred_at"))
        if not ts:
            continue
        lag = (infl - ts.date()).days          # >0 = event came BEFORE the move
        if lag < -1 or lag > 6:
            continue
        score = IMPORTANCE.get(e["event_type"], 1) / (1 + max(lag, 0)) * unlikely.get(e["event_type"], 1.0)
        relation = (f"{lag} day{'s' if lag != 1 else ''} before the {word}" if lag > 0
                    else f"same day as the {word}" if lag == 0 else f"1 day after the {word} began")
        out.append({"type": e["event_type"], "label": e["label"], "old_value": e.get("old_value"),
                    "new_value": e.get("new_value"), "when": ts.date().isoformat(), "days_before": lag,
                    "relation": relation, "inferred": False, "_s": score})
    out.sort(key=lambda d: d["_s"], reverse=True)
    for d in out:
        d.pop("_s")
    return out[:limit]


def ppc_from_days(days: list[tuple[date, bool]]) -> Optional[str]:
    """days: (day, was_sponsored_on_page_1). Returns 'ads_started' | 'ads_stopped' | None."""
    days = sorted(days)
    if len(days) < 6:
        return None
    recent, earlier = days[-4:], days[:-4]
    r = sum(1 for _, s in recent if s) / len(recent)
    e = sum(1 for _, s in earlier if s) / len(earlier)
    if r >= 0.5 and e <= 0.2:
        return "ads_started"
    if r <= 0.2 and e >= 0.5:
        return "ads_stopped"
    return None


def ppc_signal(user_id: str, m: str, asin: str) -> Optional[dict]:
    """Looks at the user's keyword groups containing this ASIN. None if we have no data."""
    try:
        db = get_service_client()
        groups = (db.table("competitor_groups").select("id,keyword").eq("user_id", user_id)
                  .eq("marketplace", m).execute().data or [])
        gids = [g["id"] for g in groups if g.get("keyword")]
        if not gids:
            return None
        member = (db.table("competitor_group_members").select("group_id").in_("group_id", gids)
                  .eq("asin", asin).execute().data or [])
        kws = {g["keyword"] for g in groups if g["id"] in {x["group_id"] for x in member}}
        if not kws:
            return None
        since = (today_utc() - timedelta(days=14)).isoformat()
        rows = (db.table("competitor_serp_daily").select("keyword,day,results").eq("marketplace", m)
                .in_("keyword", list(kws)).gte("day", since).execute().data or [])
        per_day: dict = {}
        for r in rows:
            d = date.fromisoformat(str(r["day"])[:10])
            hit = any(x.get("asin") == asin and x.get("sponsored") for x in (r["results"] or []))
            per_day[d] = per_day.get(d, False) or hit
        verdict = ppc_from_days(list(per_day.items()))
        if not verdict:
            return None
        label = ("Started running sponsored ads (inferred from search placements)" if verdict == "ads_started"
                 else "Stopped appearing in sponsored slots (inferred from search placements)")
        return {"type": "ppc_inferred", "label": label, "old_value": None, "new_value": None, "when": None,
                "days_before": None, "relation": "recent days vs the 10 days before", "inferred": True}
    except Exception as e:
        logger.warning(f"ppc_signal failed: {e}")
        return None


# ── narrative + notify ───────────────────────────────────────────────────────
def _fallback_narrative(title: str, metric: str, change: float, drivers: list[dict]) -> str:
    base = f"{METRICS[metric]} for this product moved {change:+.0f}% over the comparison window."
    if not drivers:
        return base + " No listing change was detected around that time, so the cause is unknown."
    top = ", then ".join(d["label"].lower() for d in drivers[:2])
    return base + f" The closest listing changes were: {top}. These line up in time but are not proof of cause."


async def build_narrative(title: str, metric: str, change: float, drivers: list[dict], ppc_known: bool) -> str:
    try:
        from services.trending.groq_client import ask_groq_json
        system = (
            "You are a terse e-commerce analyst. Using ONLY the facts provided, write exactly 3 short plain "
            "sentences explaining what likely drove the change. Say 'likely', never 'caused'. If drivers is empty, "
            "say no listing change was detected and the cause is unknown. Items with inferred=true are inferences "
            "and must be described that way. If ppc_data_available is false, say ad activity is unknown. "
            'Never invent facts. Respond ONLY as JSON: {"narrative": str}.')
        import json
        user = json.dumps({"product": title[:120], "metric": METRICS[metric], "change_pct": change,
                           "drivers": drivers, "ppc_data_available": ppc_known}, default=str)
        res = await ask_groq_json(system, user, timeout=20)
        text = ((res or {}).get("narrative") or "").strip()
        return text or _fallback_narrative(title, metric, change, drivers)
    except Exception as e:
        logger.warning(f"narrative failed (using fallback): {e}")
        return _fallback_narrative(title, metric, change, drivers)


async def send_email(to: str, subject: str, html: str) -> bool:
    """Optional. Needs RESEND_API_KEY in settings. Returns True only if the provider accepted it."""
    try:
        from config.settings import settings
        key = getattr(settings, "RESEND_API_KEY", "")
        if not key or not to:
            return False
        import httpx
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post("https://api.resend.com/emails",
                             headers={"Authorization": f"Bearer {key}"},
                             json={"from": getattr(settings, "ALERT_FROM_EMAIL", "Sellsi <alerts@sellsi.site>"),
                                   "to": [to], "subject": subject, "html": html})
        if r.status_code >= 300:
            logger.warning(f"email rejected {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        logger.warning(f"email send failed: {e}")
        return False


# ── DB-backed pieces ─────────────────────────────────────────────────────────
def fetch_daily(m: str, asin: str, start: date, end: date) -> list[dict]:
    rows = (get_service_client().table("competitor_metrics_daily")
            .select("day,avg_bsr,avg_price,est_sales,est_revenue,review_count,rating")
            .eq("marketplace", m).eq("asin", asin).gte("day", start.isoformat()).lte("day", end.isoformat())
            .order("day").execute().data or [])
    for r in rows:
        r["day"] = date.fromisoformat(str(r["day"])[:10])
    return rows


def _user_is_scale(user_id: str, m: str, cache: dict) -> bool:
    key = (user_id, m == "IN")
    if key not in cache:
        db = get_service_client()
        if m == "IN":
            r = db.table("profiles").select("plan").eq("id", user_id).limit(1).execute().data
        else:
            r = db.table("global_accounts").select("plan").eq("user_id", user_id).limit(1).execute().data
        cache[key] = bool(r) and r[0]["plan"] == "scale"
    return cache[key]


def _user_email(user_id: str) -> Optional[str]:
    r = get_service_client().table("profiles").select("email").eq("id", user_id).limit(1).execute().data
    return r[0]["email"] if r else None


def _cooldown_ok(rule: dict) -> bool:
    last = parse_ts(rule.get("last_triggered_at"))
    return not last or (utcnow() - last).total_seconds() >= int(rule.get("cooldown_hours") or 84) * 3600


async def _fire(rule: dict, ev: dict, rows: list[dict]) -> None:
    db = get_service_client()
    m, asin, metric = rule["marketplace"], rule["asin"], rule["metric"]
    change = ev["change_pct"]
    sign = 1 if change > 0 else -1
    series = "est_sales" if metric in ("est_sales", "est_revenue", "bsr") else metric
    infl = find_inflection(rows, series, sign)
    drivers: list[dict] = []
    if infl:
        evs = (db.table("competitor_events").select("event_type,label,old_value,new_value,occurred_at")
               .eq("marketplace", m).eq("asin", asin)
               .gte("occurred_at", (infl - timedelta(days=8)).isoformat())
               .lte("occurred_at", (infl + timedelta(days=3)).isoformat()).execute().data or [])
        drivers = rank_drivers(evs, infl, sign)
    ppc = ppc_signal(rule["user_id"], m, asin)
    if ppc:
        drivers.append(ppc)

    # Every change seen lately, not only the ones that line up with the move. If timing found nothing,
    # show these as "recent changes" so the email never says "no change" while a coupon or title edit exists.
    from services.scale.notify import gather_activity, build_rule_email, send_charged_async
    activity = await asyncio.to_thread(gather_activity, rule["user_id"], m, asin, max(14, min(int(rule["window_days"]), 30)))
    if not [d for d in drivers if not d.get("inferred")] and activity["events"]:
        top = sorted(activity["events"], key=lambda e: IMPORTANCE.get(e["type"], 1), reverse=True)[:4]
        drivers = [{"type": e["type"], "label": e["label"], "old_value": e["old"], "new_value": e["new"],
                    "when": e["when"], "days_before": None, "relation": f"changed {e['when']}, inside the comparison period",
                    "inferred": False} for e in top] + drivers

    title = (asin_meta(m, [asin]).get(asin) or {}).get("title") or asin
    narrative = await build_narrative(title, metric, change, drivers, ppc is not None)
    ratio = abs(change) / float(rule["threshold_pct"])
    severity = "urgent" if ratio >= 3 else "warning" if ratio >= 1.5 else "info"
    w = rule["window_days"]
    msg = f"{METRICS[metric]} {'up' if change > 0 else 'down'} {abs(change):.0f}% vs the previous {w} days"
    db.table("scale_alerts").insert({
        "user_id": rule["user_id"], "marketplace": m, "asin": asin, "rule_id": rule["id"], "kind": "trend",
        "metric": metric, "change_pct": change, "window_days": w, "severity": severity, "message": msg,
        "narrative": narrative, "drivers": drivers, "confidence": ev.get("confidence"),
    }).execute()
    db.table("competitor_alert_rules").update({"last_triggered_at": utcnow().isoformat()}).eq("id", rule["id"]).execute()

    if rule.get("notify_email"):
        body = build_rule_email(title, asin, msg, ev.get("confidence"), narrative, drivers, activity)
        status = await send_charged_async(rule["user_id"], m, f"Sellsi: {msg} - {title[:50]}", body, f"rule:{rule['id']}")
        logger.info(f"[scale] rule email {rule['id']} -> {status}")


async def run_all_rules() -> dict:
    db = get_service_client()
    rules = db.table("competitor_alert_rules").select("*").eq("is_active", True).execute().data or []
    today = today_utc()
    summary = {"rules": len(rules), "evaluated": 0, "triggered": 0, "skipped_not_scale": 0, "errors": 0}
    cache, rows_cache = {}, {}
    for rule in rules:
        try:
            m = rule["marketplace"]
            if not _user_is_scale(rule["user_id"], m, cache):
                summary["skipped_not_scale"] += 1
                continue
            key = (m, rule["asin"])
            if key not in rows_cache:
                rows_cache[key] = fetch_daily(m, rule["asin"], today - timedelta(days=182), today)
            ev = evaluate(rule, rows_cache[key], today)
            db.table("competitor_alert_rules").update({"last_eval": ev, "last_eval_at": utcnow().isoformat()}) \
                .eq("id", rule["id"]).execute()
            summary["evaluated"] += 1
            if ev["triggered"] and _cooldown_ok(rule):
                await _fire(rule, ev, rows_cache[key])
                summary["triggered"] += 1
        except Exception as e:
            logger.error(f"[scale] rule {rule.get('id')} failed: {e}")
            summary["errors"] += 1
    return summary


# ── CRUD used by the routes ──────────────────────────────────────────────────
def create_rule(user_id: str, m: str, p: dict) -> dict:
    asin = p["asin"].upper().strip()
    if p["metric"] not in METRICS:
        raise ValueError("Unknown metric.")
    if p["direction"] not in DIRECTIONS:
        raise ValueError("Direction must be up, down or either.")
    if int(p["window_days"]) not in WINDOWS:
        raise ValueError("Window must be 7, 30 or 90 days.")
    if not (1 <= float(p["threshold_pct"]) <= 500):
        raise ValueError("Threshold must be between 1% and 500%.")
    if not tracked_row(user_id, m, asin):
        raise ValueError("Track this ASIN in the Tracker tab first.")
    db = get_service_client()
    n = db.table("competitor_alert_rules").select("id", count="exact").eq("user_id", user_id) \
        .eq("marketplace", m).execute().count or 0
    if n >= MAX_RULES:
        raise ValueError(f"You can have up to {MAX_RULES} rules per market.")
    w = int(p["window_days"])
    row = db.table("competitor_alert_rules").insert({
        "user_id": user_id, "marketplace": m, "asin": asin, "metric": p["metric"], "direction": p["direction"],
        "threshold_pct": float(p["threshold_pct"]), "window_days": w, "cooldown_hours": max(24, w * 12),
        "notify_email": bool(p.get("notify_email")),
    }).execute().data[0]
    return row


def list_rules(user_id: str, m: str) -> list[dict]:
    db = get_service_client()
    rules = (db.table("competitor_alert_rules").select("*").eq("user_id", user_id).eq("marketplace", m)
             .order("created_at", desc=True).execute().data or [])
    meta = asin_meta(m, {r["asin"] for r in rules})
    today, cache = today_utc(), {}
    for r in rules:
        if r["asin"] not in cache:
            cache[r["asin"]] = fetch_daily(m, r["asin"], today - timedelta(days=182), today)
        r["eval"] = evaluate(r, cache[r["asin"]], today)
        r["title"] = (meta.get(r["asin"]) or {}).get("title")
        r["image_url"] = (meta.get(r["asin"]) or {}).get("image_url")
    return rules
"""
services/scale/groups.py
------------------------------------------------------------------------------
Watch groups: up to 10 tracked ASINs ranked by estimated sales, plus an
optional keyword. The keyword costs ONE search scrape per (market, keyword)
per day, shared across users, and gives:
  * "new on page 1" entrants   (organic top 10 today vs the last 14 days)
  * sponsored-placement history (the only honest signal we have for ad activity)

Ranking is by BSR-derived estimates, not by Amazon's real sales.
"""
from datetime import date, timedelta
from typing import Optional

from config.database import get_service_client
from logs.logger import get_logger
from services.scale.common import (MAX_GROUPS, MAX_MEMBERS, asin_meta, today_utc, tracked_rows, utcnow)
from services.scale.rules import fetch_daily, _mean

logger = get_logger(__name__)


# ── CRUD ─────────────────────────────────────────────────────────────────────
def _own_group(user_id: str, m: str, group_id: str) -> dict:
    r = (get_service_client().table("competitor_groups").select("*").eq("id", group_id)
         .eq("user_id", user_id).eq("marketplace", m).limit(1).execute().data)
    if not r:
        raise LookupError("Group not found.")
    return r[0]


def _validate_asins(user_id: str, m: str, asins: list[str]) -> list[str]:
    asins = list(dict.fromkeys(a.upper().strip() for a in asins if a.strip()))
    if len(asins) > MAX_MEMBERS:
        raise ValueError(f"A group can hold up to {MAX_MEMBERS} products.")
    tracked = {r["asin"] for r in tracked_rows(user_id, m)}
    missing = [a for a in asins if a not in tracked]
    if missing:
        raise ValueError(f"Track these first in the Tracker tab: {', '.join(missing)}")
    return asins


def create_group(user_id: str, m: str, name: str, keyword: Optional[str], asins: list[str]) -> dict:
    name = name.strip()[:60]
    if not name:
        raise ValueError("Give the group a name.")
    db = get_service_client()
    n = db.table("competitor_groups").select("id", count="exact").eq("user_id", user_id) \
        .eq("marketplace", m).execute().count or 0
    if n >= MAX_GROUPS:
        raise ValueError(f"You can have up to {MAX_GROUPS} groups per market.")
    asins = _validate_asins(user_id, m, asins)
    kw = (keyword or "").strip().lower()[:80] or None
    g = db.table("competitor_groups").insert({"user_id": user_id, "marketplace": m, "name": name, "keyword": kw}) \
        .execute().data[0]
    if asins:
        db.table("competitor_group_members").insert([{"group_id": g["id"], "asin": a} for a in asins]).execute()
    return g


def delete_group(user_id: str, m: str, group_id: str) -> None:
    _own_group(user_id, m, group_id)
    get_service_client().table("competitor_groups").delete().eq("id", group_id).execute()


def set_members(user_id: str, m: str, group_id: str, asins: list[str]) -> None:
    _own_group(user_id, m, group_id)
    asins = _validate_asins(user_id, m, asins)
    db = get_service_client()
    db.table("competitor_group_members").delete().eq("group_id", group_id).execute()
    if asins:
        db.table("competitor_group_members").insert([{"group_id": group_id, "asin": a} for a in asins]).execute()


def list_groups(user_id: str, m: str) -> list[dict]:
    db = get_service_client()
    groups = (db.table("competitor_groups").select("*").eq("user_id", user_id).eq("marketplace", m)
              .order("created_at", desc=True).execute().data or [])
    if not groups:
        return []
    mem = db.table("competitor_group_members").select("group_id,asin").in_("group_id", [g["id"] for g in groups]) \
        .execute().data or []
    meta = asin_meta(m, {x["asin"] for x in mem})
    for g in groups:
        g["members"] = [{"asin": x["asin"], "title": (meta.get(x["asin"]) or {}).get("title"),
                         "image_url": (meta.get(x["asin"]) or {}).get("image_url")}
                        for x in mem if x["group_id"] == g["id"]]
    return groups


# ── leaderboard ──────────────────────────────────────────────────────────────
def _window_mean(rows: list[dict], end_offset: int, span: int, field: str = "est_sales") -> Optional[float]:
    end = today_utc() - timedelta(days=end_offset)
    start = end - timedelta(days=span - 1)
    return _mean([float(r[field]) for r in rows if start <= r["day"] <= end and r.get(field) is not None])


def _ranks(values: dict) -> dict:
    ordered = sorted((a for a, v in values.items() if v is not None), key=lambda a: values[a], reverse=True)
    return {a: i + 1 for i, a in enumerate(ordered)}


def leaderboard(user_id: str, m: str, group_id: str) -> dict:
    g = _own_group(user_id, m, group_id)
    db = get_service_client()
    asins = [x["asin"] for x in (db.table("competitor_group_members").select("asin")
                                 .eq("group_id", group_id).execute().data or [])]
    meta = asin_meta(m, asins)
    today = today_utc()
    series = {a: fetch_daily(m, a, today - timedelta(days=24), today) for a in asins}

    cur = {a: _window_mean(series[a], 0, 3) for a in asins}
    prev = {a: _window_mean(series[a], 7, 3) for a in asins}
    rank_now, rank_prev = _ranks(cur), _ranks(prev)

    spons: dict = {}
    serp_days = 0
    if g.get("keyword"):
        since = (today - timedelta(days=7)).isoformat()
        serp = (db.table("competitor_serp_daily").select("day,results").eq("marketplace", m)
                .eq("keyword", g["keyword"]).gte("day", since).execute().data or [])
        serp_days = len(serp)
        for a in asins:
            spons[a] = (sum(1 for s in serp if any(x.get("asin") == a and x.get("sponsored") for x in s["results"]))
                        / serp_days) if serp_days else None

    rows = []
    for a in asins:
        last7, before7 = _window_mean(series[a], 0, 7), _window_mean(series[a], 7, 7)
        trend = round((last7 - before7) / before7 * 100, 1) if last7 is not None and before7 and before7 > 0 else None
        latest = series[a][-1] if series[a] else {}
        rows.append({
            "asin": a, "title": (meta.get(a) or {}).get("title"), "image_url": (meta.get(a) or {}).get("image_url"),
            "rank": rank_now.get(a), "prev_rank": rank_prev.get(a),
            "movement": (rank_prev[a] - rank_now[a]) if a in rank_now and a in rank_prev else None,
            "est_sales": round(cur[a]) if cur[a] is not None else None, "trend_pct_7d": trend,
            "bsr": round(float(latest["avg_bsr"])) if latest.get("avg_bsr") else None,
            "price": round(float(latest["avg_price"]), 2) if latest.get("avg_price") else None,
            "sponsored_share": round(spons[a], 2) if spons.get(a) is not None else None,
            "days_of_data": len(series[a]),
        })
    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0))

    entrants = (db.table("competitor_group_entrants").select("asin,title,image_url,position,first_seen")
                .eq("group_id", group_id).eq("dismissed", False).order("first_seen", desc=True)
                .limit(10).execute().data or [])
    return {"group": {"id": g["id"], "name": g["name"], "keyword": g.get("keyword")}, "rows": rows,
            "entrants": entrants, "serp_days": serp_days, "as_of": today.isoformat()}


# ── search-page job ──────────────────────────────────────────────────────────
def _organic_top10(results: list[dict]) -> list[str]:
    return [r["asin"] for r in results if not r.get("sponsored")][:10]


def detect_entrants(today_results: list[dict], prior_days: list[list[dict]]) -> list[dict]:
    """Organic page-1 listings not seen in any of the prior days' top 10. Needs >=2 prior days."""
    if len(prior_days) < 2:
        return []
    seen = {a for day in prior_days for a in _organic_top10(day)}
    organic = [r for r in today_results if not r.get("sponsored")][:10]
    return [dict(r, position=i + 1) for i, r in enumerate(organic) if r["asin"] not in seen]


def _organic_rank(results: list[dict], asin: str) -> Optional[int]:
    organic = [r["asin"] for r in results if not r.get("sponsored")]
    return organic.index(asin) + 1 if asin in organic else None


def rank_changes(today: list[dict], prior_days: list[list[dict]], members: list[str]) -> list[dict]:
    """
    PURE. Organic position of each member today vs the MEDIAN of the last 3 days.
    Needs >=2 prior days. Search order shifts a little between scrapes, so only
    big moves count: fell out of top 3, dropped 5+ places, fell off the results,
    or the same in reverse.
    """
    if len(prior_days) < 2:
        return []
    out, n_organic = [], len([r for r in today if not r.get("sponsored")])
    for a in members:
        seen = sorted(p for p in (_organic_rank(d, a) for d in prior_days[-3:]) if p is not None)
        if not seen:
            continue                                   # was never visible: nothing to "drop" from
        base, now = seen[len(seen) // 2], _organic_rank(today, a)
        if now is None:
            out.append({"asin": a, "event_type": "rank_drop", "from": base, "to": None,
                        "text": f"Fell out of the top {n_organic} results (was #{base})", "severe": True})
        elif base <= 3 < now:
            out.append({"asin": a, "event_type": "rank_drop", "from": base, "to": now,
                        "text": f"Fell out of the top 3: #{base} to #{now}", "severe": True})
        elif now - base >= 5:
            out.append({"asin": a, "event_type": "rank_drop", "from": base, "to": now,
                        "text": f"Dropped from #{base} to #{now}", "severe": False})
        elif now <= 3 < base:
            out.append({"asin": a, "event_type": "rank_gain", "from": base, "to": now,
                        "text": f"Entered the top 3: #{base} to #{now}", "severe": False})
        elif base - now >= 5:
            out.append({"asin": a, "event_type": "rank_gain", "from": base, "to": now,
                        "text": f"Climbed from #{base} to #{now}", "severe": False})
    return out


async def _scrape_results(m: str, keyword: str) -> list[dict]:
    if m == "IN":
        from services.scraper.brightdata_client import scrape_amazon_search
        from services.scraper.amazon_scraper import parse_search_results
        html = await scrape_amazon_search(keyword)
        items = parse_search_results(html) if html else []
    else:
        from services.scraper.global_brightdata_client import scrape_global_amazon_search
        from services.scraper.global_amazon_scraper import parse_search_results
        from config.global_constants import Marketplace
        html = await scrape_global_amazon_search(keyword, Marketplace(m))
        items = parse_search_results(html, Marketplace(m)) if html else []
    out, seen = [], set()
    for it in items:
        if it["asin"] in seen:
            continue
        seen.add(it["asin"])
        out.append({"asin": it["asin"], "pos": len(out) + 1, "sponsored": bool(it.get("sponsored")),
                    "title": (it.get("title") or "")[:140], "price": it.get("price"), "image_url": it.get("image_url")})
        if len(out) >= 40:
            break
    return out


async def run_serp_for_keyword(m: str, keyword: str) -> dict:
    db = get_service_client()
    results = await _scrape_results(m, keyword)
    if not results:
        return {"market": m, "keyword": keyword, "ok": False}
    today = today_utc()
    prior = (db.table("competitor_serp_daily").select("day,results").eq("marketplace", m).eq("keyword", keyword)
             .gte("day", (today - timedelta(days=14)).isoformat()).lt("day", today.isoformat())
             .order("day").execute().data or [])
    prior_results = [p["results"] for p in prior]
    entrants = detect_entrants(results, prior_results)
    db.table("competitor_serp_daily").upsert({"marketplace": m, "keyword": keyword, "day": today.isoformat(),
                                              "results": results}, on_conflict="marketplace,keyword,day").execute()

    created, rank_alerts = 0, 0
    groups = (db.table("competitor_groups").select("id,user_id,name").eq("marketplace", m)
              .eq("keyword", keyword).execute().data or [])
    for g in groups:
        members = {x["asin"] for x in (db.table("competitor_group_members").select("asin")
                                       .eq("group_id", g["id"]).execute().data or [])}
        known = {x["asin"] for x in (db.table("competitor_group_entrants").select("asin")
                                     .eq("group_id", g["id"]).execute().data or [])}

        for ch in rank_changes(results, prior_results, sorted(members)):
            db.table("scale_alerts").insert({
                "user_id": g["user_id"], "marketplace": m, "asin": ch["asin"], "kind": "rank",
                "event_type": ch["event_type"], "message": f"{ch['text']} for \"{keyword}\"",
                "old_value": f"#{ch['from']}", "new_value": f"#{ch['to']}" if ch["to"] else "off page",
                "severity": "warning" if ch["severe"] else "info", "drivers": [],
                "narrative": f"Organic position in the first search results for \"{keyword}\" "
                             f"(group: {g['name']}). Compared with the median of the last 3 days. "
                             f"Search order can vary a little between checks."}).execute()
            rank_alerts += 1

        for e in entrants:
            if e["asin"] in members or e["asin"] in known:
                continue
            db.table("competitor_group_entrants").insert({
                "group_id": g["id"], "asin": e["asin"], "title": e["title"],
                "image_url": e.get("image_url"), "position": e["position"]}).execute()
            db.table("scale_alerts").insert({
                "user_id": g["user_id"], "marketplace": m, "asin": e["asin"], "kind": "new_entrant",
                "severity": "info", "message": f"New on page 1 for \"{keyword}\": {e['title'][:80]} (position {e['position']})",
                "narrative": f"This listing was not in the top 10 organic results for \"{keyword}\" "
                             f"on any of the previous days we checked. Group: {g['name']}.",
                "drivers": []}).execute()
            created += 1
    return {"market": m, "keyword": keyword, "ok": True, "results": len(results),
            "new_entrants": created, "rank_alerts": rank_alerts}


async def run_all_serp() -> dict:
    from services.scale.billing import blocked_users
    db = get_service_client()
    rows = db.table("competitor_groups").select("marketplace,keyword,user_id").execute().data or []
    blocked = {m: blocked_users(m) for m in {r["marketplace"] for r in rows}}
    pairs = sorted({(r["marketplace"], r["keyword"]) for r in rows
                    if r.get("keyword") and r["user_id"] not in blocked.get(r["marketplace"], set())})
    summary = {"keywords": len(pairs), "ok": 0, "failed": 0, "new_entrants": 0, "rank_alerts": 0}
    for m, kw in pairs:
        try:
            res = await run_serp_for_keyword(m, kw)
            if res.get("ok"):
                summary["ok"] += 1
                summary["new_entrants"] += res.get("new_entrants", 0)
                summary["rank_alerts"] += res.get("rank_alerts", 0)
            else:
                summary["failed"] += 1
        except Exception as e:
            logger.error(f"[scale] serp failed {m}/{kw}: {e}")
            summary["failed"] += 1
    return summary
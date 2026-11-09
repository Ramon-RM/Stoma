"""Run: python3 test_enrich.py  (uses stubs, no database or scraper needed)"""
import sys, types, asyncio, enum

def mod(name, **kw):
    m = types.ModuleType(name); m.__dict__.update(kw); sys.modules[name] = m; return m
class HTTPException(Exception):
    def __init__(self, status_code, detail=""): self.status_code, self.detail = status_code, detail
mod("fastapi", HTTPException=HTTPException)
mod("config"); mod("logs")
mod("config.database", get_service_client=lambda: None)
mod("config.constants", AMAZON_REFERRAL_FEES={"default": 0.15, "home_kitchen": 0.10}, GST_RATES={"default": 0.18})
class MP(str, enum.Enum): US = "US"; GB = "GB"
mod("config.global_constants", Marketplace=MP)
mod("config.global_fee_constants", GLOBAL_REFERRAL_FEE_DEFAULT={MP.US: 0.15, MP.GB: 0.15},
    GLOBAL_TAX_RATE_DEFAULT={MP.US: 0.0, MP.GB: 0.20}, get_global_fba_estimate=lambda p, m: 5.0)
class L:
    def info(*a): pass
    warning = error = info
mod("logs.logger", get_logger=lambda n: L())
sys.path.insert(0, ".")
import enrich as E

# net per unit
assert E.unit_net("IN", 649, "home_kitchen") == round(649 - 64.9 - 90 - (649 - 649/1.18), 2)
assert E.unit_net("US", 24.98, None) == round(24.98 - 24.98*0.15 - 5.0, 2)
assert E.unit_net("GB", 20, None) == round(20 - 3 - 5 - (20 - 20/1.2), 2)
assert E.unit_net("US", 0, None) is None and E.unit_net("US", None, None) is None

# seller type
assert E.seller_type({"sellers": [{"seller_name": "Amazon.com"}]}) == "AMZ"
assert E.seller_type({"sellers": [{"seller_name": "Acme"}], "fulfilled_by_platform": True}) == "FBA"
assert E.seller_type({"sellers": [{"seller_name": "Acme"}]}) == "FBM"
assert E.seller_type({}) is None

# decorate: Amazon figure wins; estimate used only when no figure; nothing when neither
E._bought_map = lambda m, a: {"A000000001": 2000}
fits = {"ok": 1}
est = lambda m, b, c, f: {"status": "ok", "low": 1100, "high": 2400, "label": "est"} if b == 500 else {"status": "out_of_range"}
E._sales_tools = lambda: (lambda m: fits, est, None)
rows = [
  {"asin": "A000000001", "price": 25, "bsr": 500},
  {"asin": "A000000002", "price": 25, "bsr": 500},
  {"asin": "A000000003", "price": 25, "bsr": 9_999_999},
  {"asin": "A000000004", "price": 25},
]
E.decorate("US", rows)
assert (rows[0]["sales_low"], rows[0]["sales_high"], rows[0]["sales_source"]) == (2000, 2000, "amazon")
assert (rows[1]["sales_low"], rows[1]["sales_high"], rows[1]["sales_source"]) == (1100, 2400, "estimate")
assert rows[2]["sales_low"] is None and rows[2]["enriched"] is True
assert rows[3]["sales_low"] is None and rows[3]["enriched"] is False

# enrich flow
async def run():
    cache = {a: {"asin": a, "price": 25, "title": "t", "bsr": None} for a in
             ["B000000001", "B000000002", "B000000003"]}
    cache["B000000003"]["bsr"] = 100            # already enriched: must not be scraped
    scraped, written = [], []
    E._cache_rows = lambda m, a: {k: v for k, v in cache.items() if k in a}
    async def fake_scrape(m, a):
        scraped.append(a)
        return {"price": 25, "bsr": 700, "seller_count": 4, "sellers": [{"seller_name": "X"}], "fulfilled_by_platform": True} if a == "B000000001" else {"price": 0, "title": "Generic"}
    E._scrape = fake_scrape
    E._score = lambda m, p: (61.5, "medium")
    E._write = lambda m, p: written.append(p)
    out = await E.enrich("US", ["b000000001", "B000000002", "B000000003", "ZZZ", "B000000099", "B000000001"], "u1")
    assert sorted(scraped) == ["B000000001", "B000000002"], scraped          # unknown asin and enriched asin not scraped
    assert len(written) == 1 and written[0]["asin"] == "B000000001"           # empty page never saved
    by = {i["asin"]: i for i in out["items"]}
    assert by["B000000001"]["bsr"] == 700 and by["B000000001"]["seller_type"] == "FBA" and by["B000000001"]["seller_count"] == 4
    assert by["B000000001"]["opportunity_score"] == 61.5
    assert by["B000000002"]["enriched"] is False and "B000000099" not in by
    assert out["scraped"] == 1
    # cap
    E.ENRICH_DAILY_CAP = 2
    try:
        cache2 = {f"C00000000{i}": {"asin": f"C00000000{i}", "price": 1} for i in range(1, 4)}
        E._cache_rows = lambda m, a: {k: v for k, v in cache2.items() if k in a}
        await E.enrich("US", list(cache2), "u2"); assert False
    except HTTPException as e:
        assert e.status_code == 429
asyncio.run(run())
print("enrich tests OK")
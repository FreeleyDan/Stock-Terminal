"""
test_all.py -- offline tests (no network) for the data layer, valuation,
signals, storage, scanner and universe modules. Run: python3 test_all.py
"""
import json
import os
import tempfile
import threading
import time

import data_fetcher as df_mod
import gatekeeper
import screener
import signals
import storage
import universe
import valuation
from calculations import calculate_sticker_price
from test_synthetic import _duration_fact, _instant_fact, build_mock_companyfacts

# Isolate the disk cache from any real cache on this machine.
TMP = tempfile.mkdtemp()
df_mod.DISK_CACHE_DIR = os.path.join(TMP, "cache")

failures = []


def check(label, actual, expected=True, approx=None):
    ok = (abs(actual - expected) <= approx) if approx is not None else (actual == expected)
    print(f"{'OK  ' if ok else 'FAIL'} {label}" + ("" if ok else f"  -> got {actual!r}, expected {expected!r}"))
    if not ok:
        failures.append(label)


def section(title):
    print(f"\n=== {title} ===")


# --------------------------------------------------------------------------
section("Horizon matching tolerance (was +/-600 days at 10yr)")
series = {"2024-09-30": 10.0, "2023-09-30": 9.0, "2016-03-31": 2.0}  # 8.5yr-old value only
m = df_mod._map_series_to_horizons(series)
check("an 8.5-year-old figure is NOT matched as '10 years ago'", 10 in m, False)
exact = df_mod._map_series_to_horizons({"2024-09-30": 10.0, "2014-10-05": 2.0})
check("a genuine ~10-year-old figure (5 days drift) still matches", exact.get(10), 2.0)

# --------------------------------------------------------------------------
section("Stock-split adjustment (EDGAR reports per-share data as originally filed)")


def split_payload():
    # 4:1 split on 2023-06-01. FY2022 EPS/DPS were filed BEFORE the split
    # (pre-split shares); FY2023+ were filed after (post-split shares).
    eps = [
        _duration_fact("2021-10-01", "2022-09-30", 4.00, filed="2022-11-01"),
        _duration_fact("2022-10-01", "2023-09-30", 1.20, filed="2023-11-01"),
        _duration_fact("2023-10-01", "2024-09-30", 1.50, filed="2024-11-01"),
    ]
    dps = [
        _duration_fact("2021-10-01", "2022-09-30", 2.00, filed="2022-11-01"),
        _duration_fact("2022-10-01", "2023-09-30", 0.60, filed="2023-11-01"),
        _duration_fact("2023-10-01", "2024-09-30", 0.70, filed="2024-11-01"),
    ]
    shares = [
        _duration_fact("2021-10-01", "2022-09-30", 100e6, filed="2022-11-01"),
        _duration_fact("2022-10-01", "2023-09-30", 400e6, filed="2023-11-01"),
    ]
    return {"facts": {"us-gaap": {
        "EarningsPerShareDiluted": {"units": {"USD/shares": eps}},
        "CommonStockDividendsPerShareDeclared": {"units": {"USD/shares": dps}},
        "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": shares}},
    }}}


SPLITS = [("2023-06-01", 4.0)]
raw_hist = df_mod._build_financial_history(split_payload())
adj_hist = df_mod._build_financial_history(split_payload(), SPLITS)
check("unadjusted FY2022 EPS is the raw 4.00 (the trap)", raw_hist["_eps_history_by_date"]["2022-09-30"], 4.00)
check("adjusted FY2022 EPS = 4.00 / 4 = 1.00", adj_hist["_eps_history_by_date"]["2022-09-30"], 1.00)
check("EPS filed AFTER the split is left alone", adj_hist["_eps_history_by_date"]["2023-09-30"], 1.20)
check("dividends/share adjusted too (2.00 -> 0.50)", adj_hist["_dividends_per_share_history"]["2022-09-30"], 0.50)
check("pre-split share count scaled up (100M -> 400M)",
      df_mod._get_best_tag_series(split_payload(), "Shares_Outstanding", SPLITS)["2022-09-30"], 400e6)
from datetime import date as _date
check("dividend streak is 2 yrs once split-adjusted (0.50 -> 0.60 -> 0.70)",
      valuation.consecutive_dividend_growth_years(adj_hist["_dividends_per_share_history"], today=_date(2024, 12, 1)), 2)
check("...but unadjusted, the split looks like a dividend CUT (2.00 -> 0.60) and the streak is cut short",
      valuation.consecutive_dividend_growth_years(raw_hist["_dividends_per_share_history"], today=_date(2024, 12, 1)), 1)
check("stale DPS (stopped payer) streak is 0",
      valuation.consecutive_dividend_growth_years(adj_hist["_dividends_per_share_history"], today=_date(2026, 12, 1)), 0)
check("reverse split (1:10 = 0.1) multiplies per-share values",
      df_mod._split_factor("2022-01-01", [("2023-01-01", 0.1)]), 0.1, approx=1e-12)
check("split before the filing date is ignored", df_mod._split_factor("2024-01-01", [("2023-01-01", 4.0)]), 1.0)

# --------------------------------------------------------------------------
section("Historical P/E (median, paired with each year's own price)")
closes = {"2024-09-30": 100.0, "2023-09-29": 80.0, "2022-09-30": 60.0, "2021-09-30": 5000.0}
eps = {"2024-09-30": 5.0, "2023-09-30": 4.0, "2022-09-30": 3.0, "2021-09-30": 0.01, "2020-09-30": -2.0}
pe = df_mod.historical_median_pe(closes, eps)
check("median of [20, 20, 20, 500000] ignores the near-zero-EPS outlier", pe, 20.0, approx=1e-9)
check("loss years skipped; no pairable year -> None", df_mod.historical_median_pe({"2010-01-01": 5.0}, {"2024-09-30": 5.0}), None)
check("weekend/holiday: falls back to prior trading day", df_mod._nearest_price_on_or_before({"2024-09-27": 148.5}, "2024-09-30"), 148.5)

# --------------------------------------------------------------------------
section("Disk cache: None is never cached, int keys survive")
calls = {"n": 0}


@df_mod.cached(ttl_seconds=60)
def flaky(x):
    calls["n"] += 1
    return None if calls["n"] == 1 else {0: "ok", 1: "int keys"}


check("first call fails (None)", flaky(1), None)
check("second call retries (failure wasn't cached)", flaky(1), {0: "ok", 1: "int keys"})
check("third call served from cache", (flaky(1), calls["n"]), ({0: "ok", 1: "int keys"}, 2))
df_mod.cache_set("k", {"a": 1})
check("expired entries are ignored", df_mod.cache_get("k", ttl=-1), None)
check("... unexpired are returned", df_mod.cache_get("k", ttl=60), {"a": 1})
df_mod.clear_cache()
check("clear_cache removes everything", df_mod.cache_get("k", ttl=60), None)

# --------------------------------------------------------------------------
section("Ticker handling / SEC fetch statuses")
check("BRK.B normalizes to BRK-B", df_mod.normalize_ticker(" brk.b "), "BRK-B")


class Resp:
    def __init__(self, status=200, payload=None):
        self.status_code, self._p = status, payload

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError("http")

    def json(self):
        return self._p


MAP = {"0": {"ticker": "AAPL", "cik_str": 320193}, "1": {"ticker": "BRK-B", "cik_str": 1067983}}
gets = {"map": 0, "facts": 0}
facts_status = {"code": 200}


def fake_sec_get(url, headers, timeout=30):
    if "company_tickers.json" in url:
        gets["map"] += 1
        return Resp(200, MAP)
    gets["facts"] += 1
    return Resp(facts_status["code"], {"facts": {}})


df_mod.sec_get = fake_sec_get
df_mod._cik_map_memo.update({"map": None, "at": 0.0})
check("CIK found for BRK.B written the Wikipedia way", df_mod.get_cik_for_ticker("BRK.B"), 1067983)
df_mod.get_cik_for_ticker("AAPL"); df_mod.get_cik_for_ticker("AAPL")
check("ticker map downloaded once for many lookups", gets["map"], 1)
check("unknown ticker -> 'not_covered'", df_mod.fetch_raw_companyfacts("ZZZZ")[1], "not_covered")
facts_status["code"] = 404
check("EDGAR 404 -> 'not_covered' (permanent)", df_mod.fetch_raw_companyfacts("AAPL")[1], "not_covered")
facts_status["code"] = 503
check("EDGAR 503 -> 'transient' (retry later)", df_mod.fetch_raw_companyfacts("AAPL")[1], "transient")
facts_status["code"] = 200
check("EDGAR 200 -> ok", df_mod.fetch_raw_companyfacts("AAPL")[1], "ok")

# --------------------------------------------------------------------------
section("Snapshots (build_snapshot) with faked SEC + Yahoo")
MOCK = build_mock_companyfacts()  # ~12% grower, EPS 6.0 in FY2024
PRICE_BUNDLE = {
    "closes": {"2024-09-30": 100.0, "2023-09-29": 90.0, "2021-09-30": 70.0, "2019-09-30": 50.0, "2014-09-30": 20.0},
    "splits": [], "last_close": 100.0, "last_date": "2024-10-01",
}
state = {"raw": (MOCK, "ok"), "price": (PRICE_BUNDLE, "ok"), "raw_calls": 0, "price_calls": 0, "latest_calls": 0, "latest": (111.0, "2024-10-02")}


def fake_raw(t):
    state["raw_calls"] += 1
    return state["raw"]


def fake_price(t):
    state["price_calls"] += 1
    return state["price"]


def fake_latest(t):
    state["latest_calls"] += 1
    return state["latest"]


valuation.fetch_raw_companyfacts = fake_raw
valuation.get_price_history = fake_price
valuation.get_latest_price = fake_latest

snap = valuation.build_snapshot("TEST", price_max_age=3600)
check("snapshot builds with no error", snap["error"], None)
check("price comes from the price history", snap["current_price"], 100.0)
check("EPS growth ~12%", snap["growth_rate"], 0.12, approx=0.01)
check("historical P/E is a real median of year-end price/EPS", snap["historical_pe"] is not None and snap["historical_pe"] > 0)
check("Quality Score computed", snap["quality_score"] > 0)
check("Moat Score computed (mock: debt/cash only at year 0, so ROIC has 1 horizon value; no gross/operating margin tags — only revenue stability scores)",
      snap["moat_score"], 10.0)

before = state["raw_calls"]
valuation.build_snapshot("TEST", price_max_age=3600)
check("second call served from cache (no refetch)", state["raw_calls"], before)

# stale price refresh (cache key carries the snapshot version — see valuation)
_snap_key = f"snapshot:v{valuation.SNAPSHOT_CACHE_VERSION}:TEST"
cached_snap = df_mod.cache_get(_snap_key, 3600)
cached_snap["price_asof"] -= 7200
df_mod.cache_set(_snap_key, cached_snap)
refreshed = valuation.build_snapshot("TEST", price_max_age=3600)
check("stale price is refreshed with the cheap latest-price call", (refreshed["current_price"], state["latest_calls"]), (111.0, 1))
check("...without refetching fundamentals", state["raw_calls"], before)
state["latest"] = None
cached_snap = df_mod.cache_get(_snap_key, 3600); cached_snap["price_asof"] -= 99999; df_mod.cache_set(_snap_key, cached_snap)
check("price refresh failure keeps the older price instead of erroring",
      valuation.build_snapshot("TEST", price_max_age=3600)["current_price"], 111.0)

# permanent vs transient
state["raw"] = (None, "not_covered")
s = valuation.build_snapshot("NOCOV")
check("not covered by EDGAR + Yahoo data -> fund snapshot, not an error",
      (bool(s["error"]), s.get("is_fund"), s["current_price"]), (False, True, 100.0))
n = state["raw_calls"]
valuation.build_snapshot("NOCOV")
check("fund snapshots are cached (no refetch)", state["raw_calls"], n)
state["price"] = (None, "empty")
s = valuation.build_snapshot("NOCOV2")
check("not covered by EDGAR + no Yahoo data -> transient (throttling must not cache 24h)", (bool(s["error"]), s["error_kind"]), (True, "transient"))
state["price"] = (PRICE_BUNDLE, "ok")

state["raw"] = (None, "transient")
s = valuation.build_snapshot("FLAKY")
check("SEC outage -> transient error", s["error_kind"], "transient")
n = state["raw_calls"]
valuation.build_snapshot("FLAKY")
check("transient errors are NOT cached (retried)", state["raw_calls"], n + 1)

state["raw"] = (MOCK, "ok")
state["price"] = (None, "error")
check("Yahoo exception -> transient", valuation.build_snapshot("YFAIL")["error_kind"], "transient")
state["price"] = (None, "empty")
check("Yahoo has no data -> transient (throttling must not cache 24h)", valuation.build_snapshot("YEMPTY")["error_kind"], "transient")
state["price"] = (PRICE_BUNDLE, "ok")

# loss-maker + prune mode
LOSS = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": [
    _duration_fact("2023-10-01", "2024-09-30", -2.0, filed="2024-11-01"),
    _duration_fact("2022-10-01", "2023-09-30", -1.0, filed="2023-11-01")]}}}}}
state["raw"] = (LOSS, "ok")
pc = state["price_calls"]
s = valuation.build_snapshot("LOSER", prune_unvaluable=True)
check("scan mode prunes a loss-maker without calling Yahoo", (bool(s["error"]), state["price_calls"]), (True, pc))
s = valuation.build_snapshot("LOSER")
check("lookup mode still returns a full snapshot for a loss-maker", s["error"], None)
val = valuation.valuation_from_snapshot(s)
check("...with no Sticker Price and a plain-English note", (val["sticker_price"], "negative" in val["note"]), (None, True))
state["raw"] = ({"facts": {"us-gaap": {}}}, "ok")
_noeps = valuation.build_snapshot("NOEPS")
check("company with no EPS facts -> fund fallback (price + distributions), not permanent NO DATA",
      (_noeps["error"], _noeps.get("is_fund"), _noeps["current_price"], _noeps.get("fund_fallback")),
      (None, True, 100.0, "no_annual_eps"))
check("...prune mode still errors without a Yahoo call",
      valuation.build_snapshot("NOEPSP", prune_unvaluable=True)["error_kind"], "permanent")
state["raw"] = (MOCK, "ok")

# --------------------------------------------------------------------------
section("valuation_from_snapshot")
base = {"current_price": 50.0, "current_eps": 5.0, "growth_rate": 0.12, "historical_pe": 18.0, "quality_score": 70.0}
v1 = valuation.valuation_from_snapshot(dict(base, current_price=50.0))
v2 = valuation.valuation_from_snapshot(dict(base, current_price=150.0))
check("Sticker Price does NOT move with today's price", v1["sticker_price"], v2["sticker_price"])
check("so % undervalued now differs between cheap and expensive", v1["undervalued_pct"] > 0 > v2["undervalued_pct"])
hot = dict(base, growth_rate=0.40)
check("growth capped at 15% by default", valuation.valuation_from_snapshot(hot)["growth_used"], 0.15)
check("cap is adjustable", valuation.valuation_from_snapshot(hot, max_growth_rate=0.25)["growth_used"], 0.25)
check("capped sticker equals a direct 15% calculation",
      valuation.valuation_from_snapshot(hot)["sticker_price"], calculate_sticker_price(5.0, 0.15, 18.0, 0.15), approx=1e-9)  # app default discount is 15% since c83e977, not 10%)
check("action UNDERVALUED_BUY when price <= MOS",
      valuation.valuation_from_snapshot(dict(base, current_price=1.0))["action"], "UNDERVALUED_BUY")
check("no growth history -> note", "history" in valuation.valuation_from_snapshot(dict(base, growth_rate=None))["note"])
check("flat/negative growth -> no sticker", valuation.valuation_from_snapshot(dict(base, growth_rate=-0.02))["sticker_price"], None)
check("missing historical P/E -> no sticker", valuation.valuation_from_snapshot(dict(base, historical_pe=None))["sticker_price"], None)

# --------------------------------------------------------------------------
section("Buy signals")
gk_ok = {"debt_test": {"status": "pass"}}


def mk(price, quality=70.0, sticker=100.0):
    snap_ = {"current_price": price, "quality_score": quality, "gatekeeper": gk_ok}
    val_ = {"sticker_price": sticker, "margin_of_safety_price": sticker / 2 if sticker else None, "note": "n/a"}
    return snap_, val_


check("BUY: at MOS + strong quality", signals.buy_signal(*mk(45.0))["signal"], "BUY")
check("BUY boundary: exactly at MOS", signals.buy_signal(*mk(50.0))["signal"], "BUY")
check("CHEAP, WEAK QUALITY: at MOS but quality below minimum", signals.buy_signal(*mk(45.0, quality=30.0))["signal"], "CHEAP, WEAK QUALITY")
check("NEAR BUY: 10% above MOS, good quality", signals.buy_signal(*mk(55.0))["signal"], "NEAR BUY")
check("WAIT: 40% above MOS", signals.buy_signal(*mk(70.0))["signal"], "WAIT")
check("WAIT (not NEAR BUY) when near but quality weak", signals.buy_signal(*mk(55.0, quality=30.0))["signal"], "WAIT")
check("NO VALUATION when there's no sticker", signals.buy_signal(*mk(55.0, sticker=None))["signal"], "NO VALUATION")
check("thresholds are adjustable", signals.buy_signal(*mk(45.0, quality=55.0), min_moat_score=50)["signal"], "BUY")
check("reasons always provided", len(signals.buy_signal(*mk(45.0))["reasons"]) >= 1)
# Pre-rename snapshots carry only "moat_score" (which WAS the quality
# score) — signals must still gate on it.
check("old snapshot shape (moat_score only) still gates on quality",
      signals.buy_signal({"current_price": 45.0, "moat_score": 30.0, "gatekeeper": gk_ok},
                         {"sticker_price": 100.0, "margin_of_safety_price": 50.0, "note": "n/a"})["signal"],
      "CHEAP, WEAK QUALITY")
check("new snapshot shape prefers quality_score over moat_score",
      signals.quality_score({"quality_score": 70.0, "moat_score": 20.0}), 70.0)
check("quality_score reads 0.0 for a fund snapshot (both None)", signals.quality_score({"quality_score": None, "moat_score": None}), 0.0)

# --------------------------------------------------------------------------
section("Sell signals")
check("SELL: price above Sticker", signals.sell_signal(*mk(120.0))["signal"], "SELL")
check("SELL boundary: exactly at Sticker", signals.sell_signal(*mk(100.0))["signal"], "SELL")
check("REVIEW: within 10% of Sticker", signals.sell_signal(*mk(95.0))["signal"], "REVIEW")
check("HOLD: well below Sticker with good quality", signals.sell_signal(*mk(60.0))["signal"], "HOLD")
check("REVIEW: weak quality even when cheap", signals.sell_signal(*mk(60.0, quality=20.0))["signal"], "REVIEW")
check("SELL outranks REVIEW (weak quality + above sticker)", signals.sell_signal(*mk(120.0, quality=20.0))["signal"], "SELL")
s_dbt = mk(60.0)[0]; s_dbt["gatekeeper"] = {"debt_test": {"status": "fail"}}
check("REVIEW: failed Debt Test", signals.sell_signal(s_dbt, mk(60.0)[1])["signal"], "REVIEW")
check("loss limit off by default", signals.sell_signal(*mk(60.0), avg_cost=100.0)["signal"], "HOLD")
check("REVIEW: down 40% vs cost with a 25% limit", signals.sell_signal(*mk(60.0), avg_cost=100.0, max_loss_pct=25)["signal"], "REVIEW")
check("loss limit ignores a missing cost basis", signals.sell_signal(*mk(60.0), avg_cost=None, max_loss_pct=25)["signal"], "HOLD")
check("REVIEW (not HOLD) when no valuation can be made", signals.sell_signal(*mk(60.0, sticker=None))["signal"], "REVIEW")

# --------------------------------------------------------------------------
section("Moat Score (competitive-moat footprint, from 10-K history)")


def _grow_series(base, rate=0.12):
    return {y: round(base / ((1 + rate) ** y), 2) for y in (0, 1, 3, 5, 10)}


_sales = _grow_series(10_000_000_000)
_perfect_hist = {
    "ROIC": {y: 0.30 for y in (0, 1, 3, 5, 10)},
    "Sales": _sales,
    "Gross_Profit": {y: round(_sales[y] * 0.60, 2) for y in _sales},
    "Operating_Income": {y: round(_sales[y] * 0.20, 2) for y in _sales},
}
check("perfect moat scores 100", gatekeeper._compute_moat_score(_perfect_hist)["score"], 100.0)
check("perfect moat has no missing components", gatekeeper._compute_moat_score(_perfect_hist)["missing"], [])
check("perfect moat components add up",
      gatekeeper._compute_moat_score(_perfect_hist)["components"],
      {"roic_level": 30.0, "roic_persistence": 25.0, "gross_margin": 25.0,
       "revenue_stability": 10.0, "operating_margin_stability": 10.0})
_weak_sales = {0: 10_000_000_000, 1: 13_000_000_000, 3: 8_000_000_000, 5: 12_000_000_000, 10: 9_000_000_000}
_weak_hist = {
    "ROIC": {y: 0.05 for y in (0, 1, 3, 5, 10)},
    "Sales": _weak_sales,
    "Gross_Profit": {y: round(_weak_sales[y] * 0.20, 2) for y in _weak_sales},
    "Operating_Income": {y: round(_weak_sales[y] * 0.05, 2) for y in _weak_sales},
}
check("weak moat scores low (constant low margins still earn stability points)",
      gatekeeper._compute_moat_score(_weak_hist)["score"], 33.2)
check("no data scores 0 and flags every component",
      gatekeeper._compute_moat_score({}),
      {"score": 0.0,
       "components": {"roic_level": 0.0, "roic_persistence": 0.0, "gross_margin": 0.0,
                      "revenue_stability": 0.0, "operating_margin_stability": 0.0},
       "missing": ["roic", "gross_margin", "revenue_stability", "operating_margin_stability"]})
check("thin data (2 ROIC points) scores only the computable component",
      gatekeeper._compute_moat_score({"ROIC": {0: 0.25, 1: 0.25}, "Sales": _sales})["score"], 10.0)
# The full Gatekeeper return carries both scores: quality (the renamed
# 80/10/10) and moat (the new footprint). ROIC is flat here so its Big
# Five CAGRs fail — quality 84, moat 100.
_full_hist = dict(_perfect_hist)
for _m in ("Equity_Per_Share", "EPS", "Free_Cash_Flow"):
    _full_hist[_m] = {y: 100.0 / ((1.12) ** y) for y in (0, 1, 3, 5, 10)}
_full_hist["Long_Term_Debt"] = {0: 0.0}
_full_hist["Owner_Earnings"] = {0: 1_000_000_000}
_full_hist["Cap_Ex"] = {0: 100_000_000}
_full_hist["Net_Income"] = {0: 1_000_000_000}
_gk = gatekeeper.evaluate_business_quality(_full_hist)
check("gatekeeper returns the renamed Quality Score", _gk["quality_score"], 84.0)
check("gatekeeper returns the new Moat Score", _gk["moat_score"], 100.0)
check("gatekeeper returns the moat detail", _gk["moat_detail"]["missing"], [])

# --------------------------------------------------------------------------
section("Storage")
p = os.path.join(TMP, "user_data.json")
d_missing = storage.load_user_data(p)
check("missing file -> empty portfolio", d_missing["portfolio"], [])
check("missing file -> empty watchlist", d_missing["watchlist"], [])
check("save portfolio", storage.save_portfolio([{"ticker": "AAPL", "shares": 10.0, "avg_cost": 150.0}, {"ticker": "KO", "shares": None, "avg_cost": None}], path=p))
check("save watchlist (keeps the portfolio)", storage.save_watchlist(["MCD", "SBUX"], path=p))
d = storage.load_user_data(p)
check("round trip portfolio", d["portfolio"][0], {"ticker": "AAPL", "shares": 10.0, "avg_cost": 150.0, "drip": False})
check("blank shares/cost stay None", d["portfolio"][1], {"ticker": "KO", "shares": None, "avg_cost": None, "drip": False})
check("round trip watchlist", d["watchlist"], ["MCD", "SBUX"])
with open(p, "w") as f:
    f.write("{not json")
d_corrupt = storage.load_user_data(p)
check("corrupt file doesn't crash; returns empty portfolio", d_corrupt["portfolio"], [])
check("corrupt file doesn't crash; returns empty watchlist", d_corrupt["watchlist"], [])
check("...and is moved aside, not deleted", os.path.exists(p + ".corrupt"))
with open(p, "w") as f:
    json.dump({"portfolio": [{"ticker": "brk.b", "shares": "abc", "avg_cost": float("nan")}, "junk", {"ticker": ""}], "watchlist": ["a", "A", "b.c", ""]}, f)
d = storage.load_user_data(p)
check("sanitizes junk rows / NaN / bad numbers", d["portfolio"], [{"ticker": "BRK-B", "shares": None, "avg_cost": None, "drip": False}])
check("watchlist deduped + normalized", d["watchlist"], ["A", "B-C"])
check("save to an unwritable path returns False, doesn't raise", storage.save_user_data({}, "/nonexistent-dir/x.json"), False)
check("save dividend goal", storage.save_dividend_goal(12000.0, path=p))
d = storage.load_user_data(p)
check("dividend goal round-trips", d.get("dividend_income_goal"), 12000.0)
check("negative dividend goal clamps to 0", storage.save_dividend_goal(-5.0, path=p) and storage.load_user_data(p).get("dividend_income_goal"), 0.0)
check("missing file -> dividend goal defaults to 0", storage.load_user_data(os.path.join(TMP, "nope.json")).get("dividend_income_goal"), 0.0)
check("save dividend watch", storage.save_dividend_watch({"KO": {"payout": 0.65, "date": "2026-11-05"}}, path=p))
d = storage.load_user_data(p)
check("dividend watch round-trips", d.get("dividend_watch"), {"KO": {"payout": 0.65, "date": "2026-11-05"}})
check("record goal month", storage.record_dividend_goal_month("2026-11", 5000.0, 12000.0, path=p))
check("record same month twice keeps one entry, latest wins",
      storage.record_dividend_goal_month("2026-11", 5200.0, 12000.0, path=p) and storage.load_user_data(p).get("dividend_goal_history"),
      [{"month": "2026-11", "income": 5200.0, "goal": 12000.0, "buys": 0.0, "raises": 0.0}])
_months = [f"2024-{m:02d}" for m in range(1, 13)] + [f"2025-{m:02d}" for m in range(1, 13)] + ["2026-01"]
for _m in _months:
    storage.record_dividend_goal_month(_m, 100.0, 12000.0, path=p)
d = storage.load_user_data(p)
check("goal history keeps only the last 24 months", len(d.get("dividend_goal_history")), 24)
check("goal history drops the oldest months", d["dividend_goal_history"][0]["month"], "2024-03")
check("save holdings baseline", storage.save_holdings_baseline({"KO": {"shares": 100.0, "dps": 2.0, "income": 200.0, "date": "2026-11-05"}}, path=p))
d = storage.load_user_data(p)
check("holdings baseline round-trips", d.get("holdings_baseline"), {"KO": {"shares": 100.0, "dps": 2.0, "income": 200.0, "date": "2026-11-05"}})
check("parse_date accepts MM-DD-YYYY, normalizes to ISO", storage._parse_date("01-15-2024"), "2024-01-15")
check("parse_date keeps YYYY-MM-DD", storage._parse_date("2024-01-15"), "2024-01-15")
check("parse_date rejects a bad month", storage._parse_date("13-01-2024"), None)
check("record goal month with attribution",
      storage.record_dividend_goal_month("2026-11", 5200.0, 12000.0, buys=300.0, raises=50.0, path=p)
      and storage.load_user_data(p).get("dividend_goal_history")[-1],
      {"month": "2026-11", "income": 5200.0, "goal": 12000.0, "buys": 300.0, "raises": 50.0})

# --------------------------------------------------------------------------
section("Sheets backend")


class _FakeSheet:
    """In-memory stand-in for a gspread worksheet."""
    def __init__(self):
        self.rows = []
        self.writes = 0
        self.spreadsheet = None

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def clear(self):
        self.rows = []

    def update(self, _range, values, value_input_option="RAW"):
        self.rows = [list(r) for r in values]
        self.writes += 1

    def append_rows(self, values, value_input_option="RAW"):
        self.rows.extend([list(r) for r in values])
        self.writes += 1

    def delete_rows(self, start, end):
        # 1-based inclusive, like gspread.
        del self.rows[start - 1:end]


class _FakeBook:
    """In-memory stand-in for a gspread Spreadsheet."""
    def __init__(self):
        self.sheets = {}

    def worksheet(self, title):
        if title not in self.sheets:
            raise Exception("WorksheetNotFound: " + title)
        return self.sheets[title]

    def add_worksheet(self, title, rows=1000, cols=2):
        ws = _FakeSheet()
        ws.spreadsheet = self
        self.sheets[title] = ws
        return ws


_fake = _FakeSheet()
_fake_book = _FakeBook()
_fake_book.sheets["data"] = _fake
_fake.spreadsheet = _fake_book
_orig_config = storage._sheets_config
_orig_worksheet = storage._sheets_worksheet
_orig_data_file = storage.DATA_FILE
_sheets_tmp = os.path.join(TMP, "sheets_user_data.json")
storage.DATA_FILE = _sheets_tmp
storage._sheets_config = lambda: ("fake-sheet-id", {"type": "service_account"})
storage._sheets_worksheet = lambda _sid, _creds: _fake
try:
    check("sheets chunk boundary 40000 -> 1", len(storage._sheets_split("x" * 40000)), 1)
    check("sheets chunk boundary 40001 -> 2", len(storage._sheets_split("x" * 40001)), 2)
    _big = {"signal_log": [{"date": "2026-01-01", "ticker": "AAPL", "price": 1.0, "sticker": 2.0, "signal": "HOLD", "lean": ""} for _ in range(600)]}
    check("sheets write + read round-trips >50k chars",
          storage._sheets_write(_fake, _big) and storage._sheets_read(_fake)[0] == _big, True)
    check("sheets write split into 2+ chunks", len(_fake.rows) - 1 >= 2, True)
    _fake.rows = []
    check("sheets empty sheet reads as empty", storage._sheets_read(_fake)[2], "empty")
    _fake.rows = [[storage.SHEETS_MARKER, "2026-01-01T00:00:00+00:00", "1"], ["{bad json"]]
    check("sheets corrupt JSON reads as corrupt, never ok", storage._sheets_read(_fake)[2], "corrupt")
    # Migration: empty sheet + local data -> local uploads to the sheet.
    _fake.rows = []
    storage._reset_sheets_read_cache()
    with open(_sheets_tmp, "w") as f:
        json.dump({"portfolios": {"Main": [{"ticker": "SCHD", "shares": 10.0, "avg_cost": 80.0}]}}, f)
    d = storage.load_user_data(_sheets_tmp)
    check("sheets migration returns the local data", d["portfolios"]["Main"][0]["ticker"], "SCHD")
    check("sheets migration uploads local to the sheet", storage._sheets_read(_fake)[2], "ok")
    # Sheet wins when local is missing.
    _fake.rows = []
    storage._sheets_write(_fake, {"portfolios": {"Main": [{"ticker": "VOO", "shares": 5.0, "avg_cost": 500.0, "drip": False}]}})
    if os.path.exists(_sheets_tmp):
        os.remove(_sheets_tmp)
    d = storage.load_user_data(_sheets_tmp)
    check("sheets data loads when the local file is gone", d["portfolios"]["Main"][0]["ticker"], "VOO")
    check("sheets load caches the sheet copy locally", os.path.exists(_sheets_tmp), True)
    # Local-newer heal: sheet old, local written after it -> local wins and heals the sheet.
    _fake.rows = []
    storage._sheets_write(_fake, {"portfolios": {"Main": [{"ticker": "KO", "shares": 1.0, "avg_cost": 60.0, "drip": False}]}})
    time.sleep(0.05)
    with open(_sheets_tmp, "w") as f:
        json.dump({"portfolios": {"Main": [{"ticker": "SCHD", "shares": 10.0, "avg_cost": 80.0}]}}, f)
    d = storage.load_user_data(_sheets_tmp)
    check("local-newer load returns the local data", d["portfolios"]["Main"][0]["ticker"], "SCHD")
    check("local-newer load heals the sheet", storage._sheets_read(_fake)[0]["portfolios"]["Main"][0]["ticker"], "SCHD")
    # Outage: worksheet open raises -> load/save fall back to local, never raise.
    def _raising(_sid, _creds):
        raise RuntimeError("sheets down")
    storage._sheets_worksheet = _raising
    # The cache would mask the outage (a hit returns without opening),
    # so forget it — this load must actually hit the failing worksheet.
    storage._reset_sheets_read_cache()
    with open(_sheets_tmp, "w") as f:
        json.dump({"portfolios": {"Main": [{"ticker": "SCHD", "shares": 10.0, "avg_cost": 80.0}]}}, f)
    d = storage.load_user_data(_sheets_tmp)
    check("sheets outage load falls back to local", d["portfolios"]["Main"][0]["ticker"], "SCHD")
    check("sheets outage save reports False (Sheet not written)",
          storage.save_user_data({"portfolios": {"Main": [{"ticker": "SCHD", "shares": 10.0, "avg_cost": 80.0, "drip": False}]}}, _sheets_tmp), False)
    check("sheets outage save still lands locally",
          storage.load_user_data(_sheets_tmp)["portfolios"]["Main"][0]["ticker"], "SCHD")
    storage._sheets_worksheet = lambda _sid, _creds: _fake
    # A non-default path never touches the sheet, even when configured.
    _writes_before = _fake.writes
    _other = os.path.join(TMP, "other_user_data.json")
    storage.save_user_data({"portfolios": {"Main": [{"ticker": "AAPL", "shares": 1.0, "avg_cost": 1.0, "drip": False}]}}, _other)
    storage.load_user_data(_other)
    check("non-default path never touches the sheet", _fake.writes, _writes_before)
    # Read cache: one sheet read serves repeated loads for a minute, so
    # dozens of load_user_data() calls per rerun cost one API read.
    _open_count = {"n": 0}
    def _counting(_sid, _creds):
        _open_count["n"] += 1
        return _fake
    storage._sheets_worksheet = _counting
    storage._sheets_write(_fake, {"portfolios": {"Main": [{"ticker": "SCHD", "shares": 10.0, "avg_cost": 80.0, "drip": False}]}})
    if os.path.exists(_sheets_tmp):
        os.remove(_sheets_tmp)
    storage._reset_sheets_read_cache()
    storage.load_user_data(_sheets_tmp)
    storage.load_user_data(_sheets_tmp)
    storage.load_user_data(_sheets_tmp)
    check("sheets read cache: repeated loads make one API read", _open_count["n"], 1)
    # A save warms the cache: the next load needs no API read either.
    storage._reset_sheets_read_cache()
    storage.save_user_data({"portfolios": {"Main": [{"ticker": "VOO", "shares": 5.0, "avg_cost": 500.0, "drip": False}]}}, _sheets_tmp)
    _open_count["n"] = 0
    d = storage.load_user_data(_sheets_tmp)
    check("sheets save warms the read cache", (_open_count["n"], d["portfolios"]["Main"][0]["ticker"]), (0, "VOO"))
    # The cache expires: with a 0.05s TTL the next load re-reads.
    _open_count["n"] = 0
    _orig_ttl = storage._SHEETS_READ_TTL_SECONDS
    storage._SHEETS_READ_TTL_SECONDS = 0.05
    time.sleep(0.1)
    storage.load_user_data(_sheets_tmp)
    check("sheets read cache expires after its TTL", _open_count["n"], 1)
    storage._SHEETS_READ_TTL_SECONDS = _orig_ttl
    storage._sheets_worksheet = lambda _sid, _creds: _fake
    # Wipe guard (Nov 18): a save that looks wiped never overwrites a
    # Sheet or local file that still holds the user's data.
    _full = {"portfolios": {"Main": [{"ticker": "SCHD", "shares": 10.0, "avg_cost": 80.0, "drip": False}]},
             "watchlists": {"Main": ["AAPL"]},
             "notes": {"SCHD": {"meaning": "div"}},
             "manual": {},
             "sales_log": [],
             "signal_log": [{"date": "2026-11-18", "ticker": "SCHD", "price": 80.0, "sticker": 100.0, "signal": "HOLD", "lean": ""}],
             "dividend_income_goal": 100000.0,
             "holdings_baseline": {"SCHD": {"shares": 10.0, "dps": 2.5, "income": 25.0, "date": "2026-11-18"}},
             "dividend_goal_history": [{"month": "2026-11", "income": 25.0, "goal": 100000.0, "buys": 0.0, "raises": 0.0}]}
    # The Nov 18 wiped shape: everything a wipe loses is empty, but the
    # goal, baseline and history survive — so they must NOT save the write.
    _wiped = dict(_full)
    _wiped.update({"portfolios": {"Main": []}, "watchlists": {"Main": []}, "notes": {}, "signal_log": []})
    check("wiped shape is detected", storage._looks_wiped(_wiped), True)
    check("full shape is not wiped", storage._looks_wiped(_full), False)
    check("delete-all-holdings (signal log kept) is not wiped",
          storage._looks_wiped(dict(_full, portfolios={"Main": []})), False)
    # Sheet + local both hold content -> the wiped save is refused, and
    # neither store changes.
    storage._sheets_write(_fake, _full)
    with open(_sheets_tmp, "w") as f:
        json.dump(_full, f)
    storage._reset_sheets_read_cache()
    _writes_before = _fake.writes
    check("wiped save is refused when the Sheet holds data", storage.save_user_data(_wiped, _sheets_tmp), False)
    check("refused save does not touch the Sheet", _fake.writes, _writes_before)
    check("refused save leaves the Sheet data intact",
          storage._sheets_read(_fake)[0]["portfolios"]["Main"][0]["ticker"], "SCHD")
    check("refused save leaves the local file intact",
          storage.load_user_data(_sheets_tmp)["portfolios"]["Main"][0]["ticker"], "SCHD")
    # Nothing to protect (sheet + local both empty) -> the save is allowed.
    _fake.rows = []
    storage._reset_sheets_read_cache()
    if os.path.exists(_sheets_tmp):
        os.remove(_sheets_tmp)
    check("wiped save is allowed when nothing is stored", storage.save_user_data(storage._empty(), _sheets_tmp), True)
    # Heal guard: a wiped local file newer than the Sheet never heals it.
    storage._sheets_write(_fake, _full)
    time.sleep(0.05)
    with open(_sheets_tmp, "w") as f:
        json.dump(_wiped, f)
    storage._reset_sheets_read_cache()
    d = storage.load_user_data(_sheets_tmp)
    check("wiped local file does not heal (overwrite) the Sheet",
          d["portfolios"]["Main"][0]["ticker"], "SCHD")
    check("load repairs the wiped local file from the Sheet",
          json.load(open(_sheets_tmp))["portfolios"]["Main"][0]["ticker"], "SCHD")
    # Versioned backups (Nov 19): a changed state is stamped into a
    # "backups" worksheet; unchanged states and the 15-minute throttle
    # write nothing; old blocks are pruned; a guard-refused save writes
    # no backup; and a wiped live sheet + wiped local file restores the
    # newest backup instead of returning an empty state. Earlier tests
    # above already saved (and backed up) other states, so start clean.
    if "backups" in _fake_book.sheets:
        del _fake_book.sheets["backups"]
    check("no backups worksheet before the first backup", _fake_book.sheets.get("backups"), None)
    storage._LAST_BACKUP_HASH = None
    storage._LAST_BACKUP_AT = 0.0
    storage._LAST_BACKUP_COUNT = 0
    storage._reset_sheets_read_cache()
    _fake.rows = []
    storage._sheets_write(_fake, _full)
    if os.path.exists(_sheets_tmp):
        os.remove(_sheets_tmp)
    storage.save_user_data(_full, _sheets_tmp)
    _backups = _fake_book.sheets.get("backups")
    check("first changed save writes one backup block",
          len(storage._read_backups(_backups)) if _backups is not None else -1, 1)
    check("backup block holds the saved portfolios",
          storage._read_backups(_backups)[0]["data"]["portfolios"]["Main"][0]["ticker"], "SCHD")
    storage.save_user_data(_full, _sheets_tmp)
    check("unchanged state writes no second backup", len(storage._read_backups(_backups)), 1)
    _changed = dict(_full)
    _changed["portfolios"] = {"Main": [{"ticker": "VOO", "shares": 5.0, "avg_cost": 500.0, "drip": False}]}
    storage.save_user_data(_changed, _sheets_tmp)
    check("changed state inside the throttle window writes no backup", len(storage._read_backups(_backups)), 1)
    storage._LAST_BACKUP_AT = time.time() - 3600
    storage.save_user_data(_changed, _sheets_tmp)
    check("changed state after the throttle window writes a backup", len(storage._read_backups(_backups)), 2)
    # Guard-refused save writes no backup.
    _before = len(storage._read_backups(_backups))
    check("wiped save is still refused with backups present", storage.save_user_data(_wiped, _sheets_tmp), False)
    check("refused save writes no backup", len(storage._read_backups(_backups)), _before)
    # Prune (direct): 12 blocks with a keep limit of 3 leaves the newest 3.
    if "backups" in _fake_book.sheets:
        del _fake_book.sheets["backups"]
    _bws = storage._backups_worksheet("fake-sheet-id", {"type": "service_account"})
    for _i in range(12):
        storage._write_backup(_bws, {"portfolios": {"Main": [{"ticker": "P%d" % _i, "shares": 1.0, "avg_cost": 1.0, "drip": False}]}}, "2026-11-19T%02d:00:00+00:00" % _i)
    _kept = storage._read_backups(_bws)
    check("twelve backup blocks parse back", len(_kept), 12)
    _orig_keep = storage.BACKUP_KEEP
    storage.BACKUP_KEEP = 3
    storage._prune_backups(_bws, _kept)
    _kept = storage._read_backups(_bws)
    check("prune keeps only the newest BACKUP_KEEP backups", len(_kept), 3)
    check("prune keeps the newest backup, not the oldest",
          _kept[-1]["data"]["portfolios"]["Main"][0]["ticker"], "P11")
    storage.BACKUP_KEEP = _orig_keep
    # Auto-restore: live sheet empty + local empty + backup exists.
    _fake.rows = []
    storage._reset_sheets_read_cache()
    storage._LAST_BACKUP_HASH = None
    storage._LAST_BACKUP_AT = 0.0
    storage._LAST_BACKUP_COUNT = 0
    if os.path.exists(_sheets_tmp):
        os.remove(_sheets_tmp)
    d = storage.load_user_data(_sheets_tmp)
    check("empty sheet + empty local restores the newest backup",
          d["portfolios"]["Main"][0]["ticker"], "P11")
    check("restore writes the backup back into the live sheet",
          storage._sheets_read(_fake)[0]["portfolios"]["Main"][0]["ticker"], "P11")
    # Fresh install: no backups at all -> empty state, nothing restored.
    del _fake_book.sheets["backups"]
    _fake.rows = []
    storage._reset_sheets_read_cache()
    storage._LAST_BACKUP_HASH = None
    if os.path.exists(_sheets_tmp):
        os.remove(_sheets_tmp)
    d = storage.load_user_data(_sheets_tmp)
    check("fresh install with no backups returns an empty state", d, storage._empty())
    # Both-wiped live state + a backup -> restore.
    storage._sheets_write(_fake, _full)
    storage._LAST_BACKUP_HASH = None
    storage._LAST_BACKUP_AT = 0.0
    storage._LAST_BACKUP_COUNT = 0
    storage.save_user_data(_full, _sheets_tmp)  # writes a backup of _full
    storage._sheets_write(_fake, _wiped)  # simulate the wiped live sheet
    with open(_sheets_tmp, "w") as f:
        json.dump(_wiped, f)
    storage._reset_sheets_read_cache()
    d = storage.load_user_data(_sheets_tmp)
    check("wiped sheet + wiped local restores the newest backup",
          d["portfolios"]["Main"][0]["ticker"], "SCHD")
    # Sheet empty + local full -> migrate, backup untouched.
    _nb_before = len(storage._read_backups(_fake_book.sheets["backups"]))
    _fake.rows = []
    storage._reset_sheets_read_cache()
    with open(_sheets_tmp, "w") as f:
        json.dump(_full, f)
    d = storage.load_user_data(_sheets_tmp)
    check("empty sheet + full local migrates the local data",
          d["portfolios"]["Main"][0]["ticker"], "SCHD")
    check("migration writes no backup", len(storage._read_backups(_fake_book.sheets["backups"])), _nb_before)
    # Top 25 scan persistence (Dec 10): a scan is backed up into a "scan"
    # worksheet as base64-pickled blocks; the local pickle stays primary
    # and the sheet is only read when the local file is missing.
    if "scan" in _fake_book.sheets:
        del _fake_book.sheets["scan"]
    check("no scan worksheet before the first sync", _fake_book.sheets.get("scan"), None)
    storage._LAST_SCAN_HASH = None
    storage._LAST_SCAN_AT = 0.0
    _scan1 = {"snapshots": [{"ticker": "AAPL", "quality_score": 60.0, "moat_score": 92.9}],
              "errors": {}, "total": 1, "done": 1, "aborted": None, "label": "S&P 500"}
    _orig_scan_file = storage.SCAN_FILE
    _scan_tmp = os.path.join(TMP, "last_scan.pkl")
    storage.SCAN_FILE = _scan_tmp
    try:
        check("first scan sync writes one block", storage.sync_scan_to_sheet(_scan1), True)
        _scan_ws = _fake_book.sheets.get("scan")
        check("scan block parses back to the same scan",
              storage._read_scan_blocks(_scan_ws)[0]["scan"] if _scan_ws is not None else None, _scan1)
        if os.path.exists(_scan_tmp):
            os.remove(_scan_tmp)
        _restored, _restored_at = storage.restore_scan_from_sheet()
        check("restore returns the synced scan", _restored, _scan1)
        check("restore returns a saved_at timestamp", _restored_at is not None, True)
        check("restore heals the local pickle", storage.load_last_scan()[0], _scan1)
        check("unchanged scan syncs nothing", storage.sync_scan_to_sheet(_scan1), False)
        check("unchanged scan writes no second block", len(storage._read_scan_blocks(_scan_ws)), 1)
        _scan2 = dict(_scan1, done=2, total=2,
                      snapshots=_scan1["snapshots"] + [{"ticker": "MSFT", "quality_score": 80.0, "moat_score": 70.0}])
        check("changed scan inside the throttle window syncs nothing", storage.sync_scan_to_sheet(_scan2), False)
        check("forced sync writes the changed scan", storage.sync_scan_to_sheet(_scan2, force=True), True)
        check("forced sync leaves two blocks", len(storage._read_scan_blocks(_scan_ws)), 2)
        # Corrupt block is skipped; the newest parseable block wins.
        _scan_ws.append_rows([[storage.SCAN_MARKER, "2026-01-01T00:00:00+00:00", "1", "deadbeef"], ["{bad json"]],
                             value_input_option="RAW")
        _restored2, _ = storage.restore_scan_from_sheet()
        check("corrupt scan block is skipped on restore", _restored2, _scan2)
        # Prune (direct): 12 blocks with a keep limit of 2 leaves the newest 2.
        if "scan" in _fake_book.sheets:
            del _fake_book.sheets["scan"]
        _sws = storage._scan_worksheet("fake-sheet-id", {"type": "service_account"})
        for _i in range(12):
            storage._write_scan_block(_sws, dict(_scan1, done=_i), "2026-01-01T00:00:00+00:00")
        storage._prune_scan_blocks(_sws, storage._read_scan_blocks(_sws))
        _kept = storage._read_scan_blocks(_sws)
        check("scan prune keeps the newest 3 blocks", len(_kept), 3)
        check("scan prune keeps the newest block, not the oldest", _kept[-1]["scan"]["done"], 11)
        # Empty scan worksheet restores nothing.
        if "scan" in _fake_book.sheets:
            del _fake_book.sheets["scan"]
        check("empty scan worksheet restores nothing", storage.restore_scan_from_sheet(), (None, None))
    finally:
        storage.SCAN_FILE = _orig_scan_file
        if os.path.exists(_scan_tmp):
            os.remove(_scan_tmp)
finally:
    storage._sheets_config = _orig_config
    storage._sheets_worksheet = _orig_worksheet
    storage.DATA_FILE = _orig_data_file
    storage._reset_sheets_config_cache()
    storage._reset_sheets_read_cache()


# --------------------------------------------------------------------------
section("Company name search")

_name_entries = [
    {"ticker": "AAPL", "title": "Apple Inc.", "cik": 320193},
    {"ticker": "MSFT", "title": "Microsoft Corp", "cik": 789019},
    {"ticker": "MCD", "title": "McDonald's Corp", "cik": 63908},
    {"ticker": "AMZN", "title": "Amazon.com Inc", "cik": 1018724},
    {"ticker": "AAPL2", "title": "Apple Hospitality REIT Inc", "cik": 123456},
]
check("name search ranks title-starts-with first",
      [m["ticker"] for m in df_mod._match_companies(_name_entries, "apple")], ["AAPL2", "AAPL"])
check("name search matches by ticker prefix",
      [m["ticker"] for m in df_mod._match_companies(_name_entries, "aapl")], ["AAPL", "AAPL2"])
check("name search finds substring in title",
      [m["ticker"] for m in df_mod._match_companies(_name_entries, "micro")], ["MSFT"])
check("name search is case-insensitive",
      [m["ticker"] for m in df_mod._match_companies(_name_entries, "MCDONALD")], ["MCD"])
check("name search returns [] on no match", df_mod._match_companies(_name_entries, "zzznope"), [])
check("name search returns [] on an empty query", df_mod._match_companies(_name_entries, "  "), [])
check("name search respects the limit",
      [m["ticker"] for m in df_mod._match_companies(_name_entries, "a", limit=2)], ["AMZN", "AAPL2"])
check("filing note round-trips through save/load",
      (storage.save_filing_note("AAPL", {"text": "Revenue up.", "as_of": "2026-11-01",
                                         "filing": "10-Q Q3 2026",
                                         "source_url": "https://www.sec.gov/x"}, _sheets_tmp)
       and (storage.load_user_data(_sheets_tmp).get("filing_notes") or {}).get("AAPL", {}).get("text")),
      "Revenue up.")
check("filing note clears on empty text",
      (storage.save_filing_note("AAPL", {"text": ""}, _sheets_tmp)
       and "AAPL" not in (storage.load_user_data(_sheets_tmp).get("filing_notes") or {})), True)


# --------------------------------------------------------------------------
section("Scanner")


def good(t, price=50.0, streak=0, quality=70.0, eps=5.0):
    return {"ticker": t, "name": t + " Inc", "error": None, "error_kind": None, "current_price": price, "current_eps": eps,
            "growth_rate": 0.12, "historical_pe": 18.0, "quality_score": quality, "dividend_streak": streak, "gatekeeper": gk_ok}


fake_db = {f"T{i}": good(f"T{i}", price=10 + i) for i in range(20)}
fake_db["PERM"] = {"ticker": "PERM", "error": "No SEC filings found", "error_kind": "permanent"}
counter = {"n": 0}
lock = threading.Lock()


def fake_build(t, price_max_age=0, prune_unvaluable=False):
    with lock:
        counter["n"] += 1
    return fake_db[t]


screener.build_snapshot = fake_build
res = screener.scan_snapshots(list(fake_db) + ["T3", " t4 "], workers=4)
check("scan dedupes and normalizes tickers", res["total"], 21)
check("valid snapshots collected", len(res["snapshots"]), 20)
check("permanent failures recorded with their reason", res["errors"], {"PERM": "No SEC filings found"})
check("not aborted", res["aborted"], None)
seen = []
screener.scan_snapshots(["T1", "T2", "T3"], workers=2, progress_callback=lambda d, t, tk: seen.append((d, t)))
check("progress callback reports done/total", sorted(seen), [(1, 3), (2, 3), (3, 3)])
check("a crashing progress callback doesn't kill the scan",
      screener.scan_snapshots(["T1"], progress_callback=lambda *a: 1 / 0)["done"], 1)

# throttling: everything transient -> abort early instead of hammering
call_log = []


def always_transient(t, price_max_age=0, prune_unvaluable=False):
    call_log.append(t)
    time.sleep(0.01)
    return {"ticker": t, "error": "Couldn't reach Yahoo", "error_kind": "transient"}


screener.build_snapshot = always_transient
res = screener.scan_snapshots([f"X{i}" for i in range(400)], workers=2, max_consecutive_transient=6, retry_delay=0)
check("scan aborts early when SEC/Yahoo keeps failing", res["aborted"] is not None)
check("...and didn't grind through all 400 tickers", len(call_log) < 100)

# transient is retried once and recovers
tries = {}


def recovers(t, price_max_age=0, prune_unvaluable=False):
    tries[t] = tries.get(t, 0) + 1
    return {"ticker": t, "error": "x", "error_kind": "transient"} if tries[t] == 1 else good(t)


screener.build_snapshot = recovers
res = screener.scan_snapshots(["A1", "A2"], retry_delay=0)
check("a transient failure is retried once and recovers", (len(res["snapshots"]), res["errors"]), (2, {}))

# ranking
snaps = [good("CHEAP", price=20.0, streak=10), good("MID", price=60.0, streak=2), good("PRICEY", price=500.0, streak=30),
         good("NODIV", price=10.0, streak=0, quality=20.0), dict(good("LOSS"), current_eps=-1.0)]
r = screener.rank_snapshots(snaps)
order = [x["ticker"] for x in r["top_results"]]
check("ranked most-undervalued first, overvalued PRICEY excluded", order, ["NODIV", "CHEAP", "MID"])
check("loss-maker excluded (no valuation)", ("LOSS" in order, r["valued_count"]), (False, 4))
r = screener.rank_snapshots(snaps, min_dividend_years=5)
check("dividend filter keeps only >=5-year streaks", [x["ticker"] for x in r["top_results"]], ["CHEAP"])
r = screener.rank_snapshots(snaps, min_dividend_years=11)
check("a stricter slider value keeps fewer", [x["ticker"] for x in r["top_results"]], [])
r = screener.rank_snapshots(snaps, min_moat_score=50)
check("quality filter drops weak-quality names", "NODIV" in [x["ticker"] for x in r["top_results"]], False)
many = [good(f"M{i}", price=10 + i) for i in range(60)]
check("top_n limits to 25 but counts all matches", (len(screener.rank_snapshots(many)["top_results"]), screener.rank_snapshots(many)["matched_count"]), (25, 60))
cheap_pct = screener.rank_snapshots(snaps, discount_rate=0.10)["top_results"][0]["undervalued_pct"]
check("changing discount rate re-ranks instantly from the same snapshots",
      screener.rank_snapshots(snaps, discount_rate=0.15)["top_results"][0]["undervalued_pct"] != cheap_pct)

# --------------------------------------------------------------------------
section("Universe")
EXCH = {"fields": ["cik", "name", "ticker", "exchange"],
        "data": [[i, f"Co{i}", f"TK{i}", "Nasdaq" if i % 2 else "NYSE"] for i in range(1500)]
        + [[9001, "Pink", "PINK", "OTC"], [9002, "Brk", "BRK.B", "NYSE"], [9003, "Cboe", "CBOE1", "CBOE"]]}


def fake_sec_get_exch(url, headers, timeout=30):
    if "exchange" in url:
        return Resp(200, EXCH)
    return Resp(200, MAP)


universe.sec_get = fake_sec_get_exch
df_mod.clear_cache()
allt = universe.get_all_us_listed_tickers()
check("NYSE + Nasdaq only (OTC and CBOE excluded)", ("PINK" in allt, "CBOE1" in allt, "TK1" in allt, "TK2" in allt), (False, False, True, True))
check("BRK.B normalized to BRK-B", "BRK-B" in allt)
check("returns the full ~1500 (not capped at the S&P 500)", len(allt), 1501)


def broken_sec_get(url, headers, timeout=30):
    raise RuntimeError("network down")


universe.sec_get = broken_sec_get
df_mod.clear_cache()
df_mod._cik_map_memo["map"] = {"AAPL": 1, "MSFT": 2}
check("exchange file unavailable -> small fallback (app refuses scan)",
      len(universe.get_all_us_listed_tickers()) <= 60, True)
df_mod._cik_map_memo.update({"map": None, "at": 0.0})
df_mod.sec_get = broken_sec_get
df_mod.clear_cache()
check("everything unavailable -> small fallback list, no crash", len(universe.get_all_us_listed_tickers()) >= 50)


# --------------------------------------------------------------------------
section("Cyclical growth fallback (median YoY, gated)")
from datetime import date as _date, timedelta as _td

from calculations import dividends_received_per_share, estimate_next_dividend

# Peak-base-year case (NKE-like): endpoint CAGR negative, typical year
# grows, no recent losses -> fallback fires with the median YoY growth.
_nke_by_date = {
    "2018-05-31": 1.00, "2019-05-31": 1.20, "2020-05-31": 1.44,
    "2021-05-31": 3.00, "2022-05-31": 1.80, "2023-05-31": 1.90,
    "2024-05-31": 2.00, "2025-05-31": 2.10,
}
_g, _src = valuation._growth_estimate({0: 2.10, 3: 3.00}, _nke_by_date)
check("peak base year: fallback fires", _src, "median_yoy")
check("peak base year: growth is the median YoY (~5.6%)", _g, 0.0556, approx=0.002)

# Distress case (CPRI-like): a recent loss year blocks the fallback even
# though the median YoY is positive.
_cpri_by_date = dict(_nke_by_date)
_cpri_by_date["2024-05-31"] = -10.00
_g, _src = valuation._growth_estimate({0: 2.10, 3: 3.00}, _cpri_by_date)
check("recent loss year blocks fallback", _src, "cagr")
check("recent loss year keeps the negative CAGR", _g is not None and _g < 0)

# True no-growth cyclical (OXY-like): median YoY negative -> no rescue.
_oxy_by_date = {
    "2018-12-31": 4.00, "2019-12-31": 3.80, "2020-12-31": 3.60,
    "2021-12-31": 6.00, "2022-12-31": 3.00, "2023-12-31": 2.90,
    "2024-12-31": 2.80, "2025-12-31": 2.70,
}
_g, _src = valuation._growth_estimate({0: 2.70, 3: 6.00}, _oxy_by_date)
check("negative median YoY: no fallback", _src, "cagr")

# Near-zero median YoY (OXY live case, +0.2%): below the 5% floor,
# no rescue — near-zero growth makes a garbage Sticker.
_flat_by_date = {
    "2018-12-31": 2.00, "2019-12-31": 2.01, "2020-12-31": 2.02,
    "2021-12-31": 6.00, "2022-12-31": 2.03, "2023-12-31": 2.04,
    "2024-12-31": 2.05, "2025-12-31": 2.06,
}
_g, _src = valuation._growth_estimate({0: 2.06, 3: 6.00}, _flat_by_date)
check("median YoY below 5% floor: no fallback", _src, "cagr")

# Standard path untouched: a positive CAGR wins even when the median
# YoY differs.
_g, _src = valuation._growth_estimate({0: 2.00, 5: 1.00}, _nke_by_date)
check("positive CAGR stays standard", _src, "cagr")
check("positive CAGR value unchanged", _g, 2.0 ** 0.2 - 1.0, approx=1e-9)

# Short history blocks the fallback (fewer than six fiscal years).
_short_by_date = {k: v for k, v in list(_nke_by_date.items())[-5:]}
_g, _src = valuation._growth_estimate({0: 2.10, 3: 3.00}, _short_by_date)
check("short history blocks fallback", _src, "cagr")

# Current-year loss blocks it too.
_g, _src = valuation._growth_estimate({0: -0.50, 3: 3.00}, _nke_by_date)
check("current loss blocks fallback", _src, "cagr")

# No Sticker is not "overpriced": unvaluable names get NO_STICKER.
check("no sticker -> NO_STICKER", gatekeeper.determine_action(50.0, None, None), "NO_STICKER")
check("no price -> NO_STICKER", gatekeeper.determine_action(None, 100.0, 50.0), "NO_STICKER")
check("price above sticker still OVERPRICED_AVOID",
      gatekeeper.determine_action(120.0, 100.0, 50.0), "OVERPRICED_AVOID")
check("price at MOS still UNDERVALUED_BUY",
      gatekeeper.determine_action(50.0, 100.0, 50.0), "UNDERVALUED_BUY")

# Holdings-shrink guard (2026-12-17 stale-editor wipe: 26 -> 1 saved
# over good data because the signal log kept the state from looking
# "wiped"). Drastic shrink refused; small edits and explicit
# allow_shrink still save.
check("drastic shrink 26->1", storage._drastic_shrink(26, 1, 5), True)
check("drastic shrink 26->12", storage._drastic_shrink(26, 12, 5), True)
check("small shrink 26->25 ok", storage._drastic_shrink(26, 25, 5), False)
check("below minimum never drastic", storage._drastic_shrink(4, 0, 5), False)
check("growth never drastic", storage._drastic_shrink(5, 26, 5), False)
import tempfile, os as _os
_tf = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
_tf.close()
_big = [{"ticker": f"T{i}", "shares": 1, "avg_cost": 10} for i in range(26)]
check("seed 26 holdings", storage.save_portfolio(_big, name="P", path=_tf.name), True)
check("wipe save refused", storage.save_portfolio(_big[:1], name="P", path=_tf.name), False)
check("holdings intact after refused wipe",
      len(storage.load_user_data(_tf.name)["portfolios"]["P"]), 26)
check("one-row delete saves", storage.save_portfolio(_big[:25], name="P", path=_tf.name), True)
check("explicit allow_shrink saves",
      storage.save_portfolio(_big[:1], name="P", path=_tf.name, allow_shrink=True), True)
_os.unlink(_tf.name)

# Sweep guards (2026-12-17, whole-app bug hunt): exactly-half counts
# as drastic, restore skips partial-wipe backups, and a routine save
# may not shrink watchlists/sales/filing-notes in slices it did not
# touch.
check("exactly half is drastic", storage._drastic_shrink(52, 26, 10), True)
check("just over half ok", storage._drastic_shrink(52, 27, 10), False)
_bk = [{"saved_at": "2026-12-17T04:43:00+00:00", "data": {"portfolios": {"A": [{}] * 26, "B": [{}] * 26}}},
       {"saved_at": "2026-12-17T05:00:00+00:00", "data": {"portfolios": {"A": [{}], "B": []}}},
       {"saved_at": "2026-12-17T05:10:00+00:00", "data": {"portfolios": {"A": [{}] * 17, "B": []}}}]
check("restore skips partial-wipe backups",
      storage._pick_restore_backup(_bk)["saved_at"], "2026-12-17T04:43:00+00:00")
_bk2 = _bk[:1] + [{"saved_at": "4", "data": {"portfolios": {"A": [{}] * 25, "B": [{}] * 26}}}]
check("restore takes newest healthy backup",
      storage._pick_restore_backup(_bk2)["saved_at"], "4")
_stored = {"portfolios": {"A": [{}] * 26}, "watchlists": {"M": ["X"] * 10},
           "sales_log": [{}] * 3, "filing_notes": {"A": {}, "B": {}}}
check("watchlist wipe in routine save blocked",
      storage._save_would_shrink(_stored, {**_stored, "watchlists": {"M": []}}), True)
check("sales log shrink blocked",
      storage._save_would_shrink(_stored, {**_stored, "sales_log": []}), True)
check("filing notes shrink blocked",
      storage._save_would_shrink(_stored, {**_stored, "filing_notes": {}}), True)
check("unchanged save passes", storage._save_would_shrink(_stored, dict(_stored)), False)
check("growth save passes",
      storage._save_would_shrink(_stored, {**_stored, "sales_log": [{}] * 4}), False)

section("Dividend payment estimates")
_q_payments = [
    ("2025-03-15", 0.25), ("2025-06-15", 0.25),
    ("2025-09-15", 0.25), ("2025-12-15", 0.25),
]
_next = estimate_next_dividend(_q_payments, today=_date(2026, 1, 10))
check("quarterly payer: next date estimated",
      _next[0], (_date(2025, 12, 15) + _td(days=92)).isoformat())
check("quarterly payer: amount is last payment", _next[1], 0.25)

_m_payments = [("2025-10-01", 0.10), ("2025-11-01", 0.10), ("2025-12-01", 0.10)]
_next = estimate_next_dividend(_m_payments, today=_date(2026, 1, 20))
check("monthly payer rolls forward past today", _next[0] > "2026-01-20")
check("monthly payer amount", _next[1], 0.10)

check("stale payer -> no estimate",
      estimate_next_dividend(_q_payments, today=_date(2028, 1, 10)), None)
check("fewer than three payments -> no estimate",
      estimate_next_dividend(_q_payments[:2], today=_date(2026, 1, 10)), None)
check("no payments -> no estimate", estimate_next_dividend([], today=_date(2026, 1, 10)), None)

_special = [
    ("2025-03-15", 0.25), ("2025-06-15", 0.25),
    ("2025-09-15", 0.25), ("2025-12-15", 2.00),
]
_next = estimate_next_dividend(_special, today=_date(2026, 1, 10))
check("special dividend does not inflate the estimate", _next[1], 0.25)

check("received per share: trailing-year window",
      dividends_received_per_share(_q_payments, today=_date(2026, 1, 10)), 1.00, approx=1e-9)
check("received per share: old payments excluded",
      dividends_received_per_share(_q_payments, today=_date(2026, 7, 1)), 0.50, approx=1e-9)
check("received per share: empty history is zero",
      dividends_received_per_share([], today=_date(2026, 1, 10)), 0.0)

# --- Round-2 sweep regressions (2026-12-17) --------------------------------
from gatekeeper import evaluate_business_quality as _ebq
_collapse = _ebq({"EPS": {0: -1.0, 1: 2.0, 3: 1.0, 5: 0.5, 10: 0.2},
                  "Long_Term_Debt": {0: 0.0}, "Owner_Earnings": {0: 100.0},
                  "Cap_Ex": {0: 1.0}, "Net_Income": {0: 100.0}})
check("collapsing EPS is FAIL evidence, not Quality 100",
      _collapse["quality_score"] < 60, True)
_thin = _ebq({"Long_Term_Debt": {0: 0.0}, "Owner_Earnings": {0: 100.0},
              "Cap_Ex": {0: 1.0}, "Net_Income": {0: 100.0}})
check("debt+capex alone cannot clear the 60 buy bar",
      _thin["quality_score"] <= 59.0, True)

import storage as _storage_mod
_base = _storage_mod._clean_holdings_baseline(
    {"Robinhood|SCHD": {"shares": 10, "dps": 1.0, "income": 10, "date": "2026-12-01"}})
check("baseline key keeps portfolio case", list(_base.keys()), ["Robinhood|SCHD"])
check("inf rejected by _to_float", _storage_mod._to_float(float("inf")), None)
check("negative shares cleaned to None",
      _storage_mod._clean_holding({"ticker": "NKE", "shares": -5, "avg_cost": 10})["shares"], None)

from calculations import calculate_cagr as _cagr, calculate_ddm_value as _ddm
check("NaN CAGR is None", _cagr(float("nan"), 10, 5), None)
check("DDM near discount rate is None", _ddm(1.0, 0.149, 0.15), None)

from signals import buy_signal as _buy
check("zero MOS reads NO VALUATION, not a crash",
      _buy({"current_price": 10, "quality_score": 80, "gatekeeper": {}},
           {"sticker_price": 0, "margin_of_safety_price": 0, "note": None})["signal"],
      "NO VALUATION")

import data_fetcher as _df2
def _facts(tag, unit, rows):
    return {tag: {"units": {unit: [
        {"form": "10-K", "start": a, "end": b, "filed": c, "val": v}
        for a, b, c, v in rows]}}}
_raw_fcf = {"entityName": "X", "facts": {"us-gaap": {}}}
_raw_fcf["facts"]["us-gaap"].update(_facts(
    "NetCashProvidedByUsedInOperatingActivities", "USD",
    [("2023-10-01", "2024-09-30", "2024-11-01", 90),
     ("2024-10-01", "2025-09-30", "2025-11-01", 100)]))
_raw_fcf["facts"]["us-gaap"].update(_facts(
    "PaymentsToAcquirePropertyPlantAndEquipment", "USD",
    [("2022-10-01", "2023-09-30", "2023-11-01", 9),
     ("2023-10-01", "2024-09-30", "2024-11-01", 10)]))
_hist_fcf = _df2._build_financial_history(_raw_fcf)
check("FCF horizon 0 is date-matched FY24, not FY25 OCF - FY24 CapEx",
      _hist_fcf["Free_Cash_Flow"].get(0), 80.0)

# --- Round-3 sweep regressions (2026-12-18) --------------------------------
from valuation import _error as _val_error, consecutive_dividend_growth_years as _streak
check("error snapshot carries built_at", "built_at" in _val_error("X", "m", "permanent"), True)
check("special dividend does not break streak",
      _streak({"2021-12-31": 1.0, "2022-12-31": 1.1, "2023-12-31": 1.2,
               "2024-12-31": 3.0, "2025-12-31": 1.4, "2026-12-31": 1.5},
              today=__import__("datetime").date(2027, 6, 1)) >= 4, True)
from signals import buy_signal as _buy3, sell_signal as _sell3
check("NaN price buy = NO VALUATION",
      _buy3({"current_price": float("nan"), "quality_score": 80},
            {"sticker_price": 100, "margin_of_safety_price": 50})["signal"], "NO VALUATION")
check("NaN price sell = REVIEW not HOLD",
      _sell3({"current_price": float("nan"), "quality_score": 80, "gatekeeper": {}},
             {"sticker_price": 100})["signal"], "REVIEW")
from data_fetcher import _ttm_dividends as _ttm_div
check("TTM dividends split-adjusted",
      _ttm_div([("2026-03-15", 1.0), ("2026-06-15", 1.0),
                ("2026-09-15", 0.25), ("2026-12-15", 0.25)],
               splits=[("2026-07-01", 4.0)]), 1.0, approx=1e-9)

# --------------------------------------------------------------------------
print("\n" + "=" * 60)
    
# --- Round 4 regressions ---
import gatekeeper as _gk4
check("zero price is NO_STICKER not BUY", _gk4._determine_action(0.0, 100.0, 50.0), "NO_STICKER")
check("negative price is NO_STICKER", _gk4._determine_action(-5.0, 100.0, 50.0), "NO_STICKER")
_nan_hist = {"Long_Term_Debt": {0: float("nan")}, "Owner_Earnings": {0: 100.0},
             "Cap_Ex": {0: float("nan")}, "Net_Income": {0: 100.0}}
check("NaN debt test not determined", _gk4._evaluate_debt_test(_nan_hist)["status"], "not_yet_determined")
check("NaN capex test not determined", _gk4._evaluate_capital_allocation_test(_nan_hist)["status"], "not_yet_determined")
_thin = {m: {0: {"status": "pass"}, 1: {"status": "pass"}} for m in _gk4.BIG_FIVE_METRICS}
check("thin-horizon Quality capped", _gk4._compute_quality_score(_thin, {"status": "pass"}, {"status": "pass"}) < 80, True)
_full = {m: {h: {"status": "pass"} for h in (0, 1, 3, 5, 10)} for m in _gk4.BIG_FIVE_METRICS}
check("full-evidence Quality 100", _gk4._compute_quality_score(_full, {"status": "pass"}, {"status": "pass"}), 100.0)
check("missing tests cost points", _gk4._compute_quality_score(_full, {"status": "not_yet_determined"}, {"status": "not_yet_determined"}), 80.0)
import screener as _scr4
_inf_safety = _scr4.dividend_safety_score(0.4, float("inf"), 1.0, 30, 0.1, 5)
check("inf coverage flagged missing", "FCF coverage" in _inf_safety["missing"], True)
import holdings as _hold4
_calls = {"n": 0}
@_hold4._cache
def _fake_fetch(cik):
    _calls["n"] += 1
    return {"error": "boom"}
_fake_fetch(1); _fake_fetch(1)
check("holdings cache hits", _calls["n"], 1)
_fake_fetch.delete(1); _fake_fetch(1)
check("holdings cache delete works", _calls["n"], 2)


# --- Round-10 regressions (2026-12-18) -------------------------------------
# DDM: a true 2pp spread (0.15-0.13) is 0.019999... in float; it values.
check("DDM exactly-2pp spread values", _ddm(1.0, 0.13, 0.15) is not None, True)
check("DDM inside 2pp still None", _ddm(1.0, 0.131, 0.15), None)
# Big Five: exactly 10% CAGR must FAIL the strict >10% test (float noise
# made 100->110 compute as 0.10000000000000009 and pass).
check("Big Five exactly-10% CAGR fails",
      _gk4._evaluate_metric_growth({"EPS": {0: 110.0, 1: 100.0}}, "EPS")[1]["status"], "fail")
check("Big Five 11% CAGR passes",
      _gk4._evaluate_metric_growth({"EPS": {0: 111.0, 1: 100.0}}, "EPS")[1]["status"], "pass")
# Debt Test failure blocks a first BUY (and NEAR BUY), like the add gate.
_debt_fail_snap = {"current_price": 45.0, "quality_score": 90.0,
                   "gatekeeper": {"debt_test": {"status": "fail", "ratio": 10.0}}}
_debt_val = {"sticker_price": 100.0, "margin_of_safety_price": 50.0}
_debt_buy = signals.buy_signal(_debt_fail_snap, _debt_val)
check("debt-fail cheap+quality is not BUY", _debt_buy["signal"], "CHEAP, WEAK QUALITY")
check("debt-fail reason names Debt Test",
      any("Debt Test failed" in r for r in _debt_buy["reasons"]), True)
check("debt-fail near price is WAIT not NEAR BUY",
      signals.buy_signal({**_debt_fail_snap, "current_price": 55.0}, _debt_val)["signal"], "WAIT")
# Stale derived series anchor to the core-metric FY: equity/shares/SBC/
# interest ending 2020 with EPS through 2025 must not label 2020 values
# as horizon 0 (current).
def _facts10(tag, unit, rows):
    return {tag: {"units": {unit: [
        {"form": "10-K", "start": a, "end": b, "filed": c, "val": v}
        for a, b, c, v in rows]}}}
_raw10 = {"entityName": "X", "facts": {"us-gaap": {}}}
_g10 = _raw10["facts"]["us-gaap"]
_g10.update(_facts10("EarningsPerShareDiluted", "USD/shares",
    [("2024-01-01", "2024-12-31", "2025-02-01", 2.0),
     ("2025-01-01", "2025-12-31", "2026-02-01", 2.2)]))
_g10.update(_facts10("StockholdersEquity", "USD",
    [(None, "2020-12-31", "2021-02-01", 1000.0)]))
_g10.update(_facts10("WeightedAverageNumberOfDilutedSharesOutstanding", "shares",
    [("2020-01-01", "2020-12-31", "2021-02-01", 100.0)]))
_g10.update(_facts10("NetCashProvidedByUsedInOperatingActivities", "USD",
    [("2020-01-01", "2020-12-31", "2021-02-01", 500.0)]))
_g10.update(_facts10("PaymentsToAcquirePropertyPlantAndEquipment", "USD",
    [("2020-01-01", "2020-12-31", "2021-02-01", 50.0)]))
_g10.update(_facts10("ShareBasedCompensation", "USD",
    [("2020-01-01", "2020-12-31", "2021-02-01", 30.0)]))
_g10.update(_facts10("OperatingIncomeLoss", "USD",
    [("2020-01-01", "2020-12-31", "2021-02-01", 200.0)]))
_g10.update(_facts10("InterestExpense", "USD",
    [("2020-01-01", "2020-12-31", "2021-02-01", 20.0)]))
_hist10 = _df2._build_financial_history(_raw10)
check("stale BVPS not horizon 0", 0 in _hist10["Equity_Per_Share"], False)
check("stale BVPS at horizon 5", _hist10["Equity_Per_Share"].get(5), 10.0)
check("stale SBC-adj FCF not current", _hist10["SBC_Adjusted_FCF"], {})
check("stale SBC-adj FCF at horizon 5",
      _hist10["_sbc_adjusted_fcf_history"].get(5), 420.0)
check("stale interest coverage not horizon 0",
      0 in _hist10["_interest_coverage_history"], False)
check("stale interest coverage at horizon 5",
      _hist10["_interest_coverage_history"].get(5), 10.0)

# --- Round 11: lease debt tags, non-common block, manual caps, finite ---
section("Round 11 numbers hardening")
import calculations as _calc11
# Lease-only filer (KO shape): noncurrent 400 + current 40, no plain tags.
_raw11 = {"entityName": "KO-like", "facts": {"us-gaap": {}}}
_g11 = _raw11["facts"]["us-gaap"]
_g11.update(_facts10("EarningsPerShareDiluted", "USD/shares",
    [("2025-01-01", "2025-12-31", "2026-02-01", 2.0)]))
_g11.update(_facts10("NetIncomeLoss", "USD",
    [("2025-01-01", "2025-12-31", "2026-02-01", 100.0)]))
_g11.update(_facts10("LongTermDebtAndCapitalLeaseObligations", "USD",
    [(None, "2025-12-31", "2026-02-01", 400.0)]))
_g11.update(_facts10("LongTermDebtAndCapitalLeaseObligationsCurrent", "USD",
    [(None, "2025-12-31", "2026-02-01", 40.0)]))
_g11.update(_facts10("StockholdersEquity", "USD",
    [(None, "2025-12-31", "2026-02-01", 500.0)]))
_g11.update(_facts10("CashAndCashEquivalentsAtCarryingValue", "USD",
    [(None, "2025-12-31", "2026-02-01", 50.0)]))
_hist11 = df_mod._build_financial_history(_raw11)
check("lease noncurrent is Long_Term_Debt", _hist11["Long_Term_Debt"].get(0), 400.0)
check("total debt = lease nc + current, no double count",
      _hist11["Total_Debt"].get(0), 440.0)
check("ROIC uses lease-inclusive IC", _hist11["ROIC"].get(0), 100.0 / 890.0)
# Including-current total tag must not double-count with parts.
_g11.update(_facts10(
    "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities", "USD",
    [(None, "2025-12-31", "2026-02-01", 440.0)]))
_hist11b = df_mod._build_financial_history(_raw11)
check("including-current total not double-counted",
      _hist11b["Total_Debt"].get(0), 440.0)
# Non-common tickers blocked in snapshot path; class shares pass shape.
for _t in ("BAC-PL", "XYZ-PA", "ABC-W", "ABC-WS", "ABC-WT", "ABC-U",
            "ABC-UN", "ABC-R", "ABC-RI"):
    _snap11 = valuation.build_snapshot(_t)
    check(f"non-common {_t} blocked", "Non-common" in _snap11.get("error", ""), True)
check("BRK-B not non-common shape",
      bool(valuation._NON_COMMON_SUFFIX.search("BRK-B")), False)
check("snapshot cache v16", valuation.SNAPSHOT_CACHE_VERSION, 16)
# Manual magnitude caps.
_m11 = storage._clean_manual({"KO": {
    "dividend_per_share": 99999, "payout_ratio": 54.0,
    "dividend_growth_5yr": 10.0, "dividend_streak": 500,
    "debt_ratio": 99999, "fcf_dividend_coverage": 99999}})
check("manual over-cap fields all rejected", _m11, {})
_m11b = storage._clean_manual({"KO": {
    "dividend_per_share": 10000, "payout_ratio": 5.0,
    "dividend_growth_5yr": 1.0, "dividend_streak": 100,
    "debt_ratio": 1000}})
check("manual at-cap fields kept", len(_m11b["KO"]), 5)
check("manual bool rejected",
      storage._clean_manual({"KO": {"dividend_per_share": True}}), {})
# Finite returns + bool inputs.
check("sticker overflow -> None",
      _calc11.calculate_sticker_price(1e308, 0.15, 30), None)
check("sticker bool -> None", _calc11.calculate_sticker_price(True, 0.1, 20), None)
check("cagr overflow -> None", _calc11.calculate_cagr(1e-308, 1e308, 1), None)
check("cagr bool -> None", _calc11.calculate_cagr(True, 2, 1), None)
check("ddm overflow -> None", _calc11.calculate_ddm_value(1e308, 0.0, 0.02), None)
check("median yoy overflow steps dropped",
      _calc11.median_yoy_growth({"2022-12-31": 1e-308, "2023-12-31": 1e308,
                                 "2024-12-31": 1e308}), None)
check("debt ratio inf input -> fail/None",
      gatekeeper._evaluate_debt_test(
          {"Long_Term_Debt": {0: float("inf")}, "Owner_Earnings": {0: 1.0}}),
      {"ratio": None, "status": "not_yet_determined"})
check("capex ratio overflow -> fail/None",
      gatekeeper._evaluate_capital_allocation_test(
          {"Cap_Ex": {0: 1e308}, "Net_Income": {0: 1e-308}}),
      {"ratio": None, "status": "fail"})
check("buy pct overflow -> None, no crash",
      signals.buy_signal({"current_price": 1e308, "quality_score": 90},
                         {"sticker_price": 1e308,
                          "margin_of_safety_price": 1e-308})["pct_above_buy"], None)
check("signals bool quality -> 0",
      signals.quality_score({"quality_score": True}), 0.0)


# --- Round 12: notes/convertible debt, bank sales, warrant block, tables ---
section("Round 12 numbers hardening")
# O shape: NotesPayable only. HIMS shape: convertible noncurrent.
# ST max: lease-current 10 vs DebtCurrent 500 -> 500.
_raw12 = {"entityName": "O-like", "facts": {"us-gaap": {}}}
_g12 = _raw12["facts"]["us-gaap"]
_g12.update(_facts10("EarningsPerShareDiluted", "USD/shares",
    [("2025-01-01", "2025-12-31", "2026-02-01", 2.0)]))
_g12.update(_facts10("NetIncomeLoss", "USD",
    [("2025-01-01", "2025-12-31", "2026-02-01", 100.0)]))
_g12.update(_facts10("NotesPayable", "USD",
    [(None, "2025-12-31", "2026-02-01", 2500.0)]))
_g12.update(_facts10("LongTermDebtAndCapitalLeaseObligationsCurrent", "USD",
    [(None, "2025-12-31", "2026-02-01", 10.0)]))
_g12.update(_facts10("DebtCurrent", "USD",
    [(None, "2025-12-31", "2026-02-01", 500.0)]))
_g12.update(_facts10("StockholdersEquity", "USD",
    [(None, "2025-12-31", "2026-02-01", 1000.0)]))
_g12.update(_facts10("CashAndCashEquivalentsAtCarryingValue", "USD",
    [(None, "2025-12-31", "2026-02-01", 50.0)]))
# SOFI shape: contract revenue component vs bank net revenue total.
_g12.update(_facts10("RevenueFromContractWithCustomerExcludingAssessedTax", "USD",
    [("2025-01-01", "2025-12-31", "2026-02-01", 600.0)]))
_g12.update(_facts10("RevenuesNetOfInterestExpense", "USD",
    [("2025-01-01", "2025-12-31", "2026-02-01", 3600.0)]))
_hist12 = df_mod._build_financial_history(_raw12)
check("NotesPayable is Long_Term_Debt", _hist12["Long_Term_Debt"].get(0), 2500.0)
check("total debt uses ST max (500 not lease sliver 10)",
      _hist12["Total_Debt"].get(0), 3000.0)
check("bank net revenue wins over contract component",
      _hist12["Sales"].get(0), 3600.0)
_g12.update(_facts10("ConvertibleDebtNoncurrent", "USD",
    [(None, "2025-12-31", "2026-02-01", 900.0)]))
check("convertible noncurrent SUMS with notes (distinct components)",
      df_mod._build_financial_history(_raw12)["Long_Term_Debt"].get(0), 3400.0)
_raw12b = {"entityName": "HIMS-like", "facts": {"us-gaap": {}}}
_g12b = _raw12b["facts"]["us-gaap"]
_g12b.update(_facts10("EarningsPerShareDiluted", "USD/shares",
    [("2025-01-01", "2025-12-31", "2026-02-01", 1.0)]))
_g12b.update(_facts10("ConvertibleDebtNoncurrent", "USD",
    [(None, "2025-12-31", "2026-02-01", 972.0)]))
_g12b.update(_facts10("DebtLongtermAndShorttermCombinedAmount", "USD",
    [(None, "2025-12-31", "2026-02-01", 1800.0)]))
_hist12b = df_mod._build_financial_history(_raw12b)
check("convertible-only LT debt", _hist12b["Long_Term_Debt"].get(0), 972.0)
check("combined total debt", _hist12b["Total_Debt"].get(0), 1800.0)
# Anchor: series newer than anchor lands horizon 0; stale still excluded.
check("newer-than-anchor series is horizon 0",
      df_mod._map_series_to_horizons({"2026-12-31": 5.0, "2025-12-31": 4.0},
                                     "2025-12-31").get(0), 5.0)
check("stale series still no horizon 0",
      0 in df_mod._map_series_to_horizons({"2020-12-31": 5.0}, "2025-12-31"), False)
# No-dash warrant/unit: same-CIK base blocks, legit passes.
_orig_cik = valuation.get_cik_for_ticker
valuation.get_cik_for_ticker = lambda t: {"ABCDW": 111, "ABCD": 111,
                                          "LEGITW": 222}.get(t)
try:
    check("no-dash warrant same CIK blocked",
          valuation._is_no_dash_non_common("ABCDW"), True)
    check("legit W ticker passes", valuation._is_no_dash_non_common("LEGITW"), False)
    check("short W ticker passes", valuation._is_no_dash_non_common("ABW"), False)
    check("build_snapshot blocks no-dash warrant",
          "Non-common" in valuation.build_snapshot("ABCDW").get("error", ""), True)
finally:
    valuation.get_cik_for_ticker = _orig_cik
# Manual debt_ratio gates BUY like gatekeeper fail.
_snap12 = {"current_price": 10.0, "quality_score": 90, "debt_ratio_manual": 7.3}
_val12 = {"sticker_price": 40.0, "margin_of_safety_price": 20.0}
check("manual debt >3 blocks BUY",
      signals.buy_signal(_snap12, _val12)["signal"], signals.WEAK)
check("manual debt reason named",
      "manual debt ratio" in " ".join(signals.buy_signal(_snap12, _val12)["reasons"]), True)
check("manual debt <=3 allows BUY",
      signals.buy_signal({**_snap12, "debt_ratio_manual": 2.0}, _val12)["signal"],
      signals.BUY)
check("manual debt bool ignored",
      signals.buy_signal({**_snap12, "debt_ratio_manual": True}, _val12)["signal"],
      signals.BUY)
# big_five_pass_count strict epsilon + bool reject.
_bf12 = {"gatekeeper": {"big_five": {
    m: {10: {"cagr": 0.10000000000000009}} for m in screener.BIG_FIVE_METRICS}}}
check("exactly-10% CAGR passes 0 in screener count",
      screener.big_five_pass_count(_bf12, 0.10), 0)
_bf12b = {"gatekeeper": {"big_five": {
    m: {10: {"cagr": True}} for m in screener.BIG_FIVE_METRICS}}}
check("bool CAGR passes 0", screener.big_five_pass_count(_bf12b, 0.10), 0)
# _dividend_metrics finite/bool.
_dm12 = valuation._dividend_metrics(
    {"2020-12-31": 1.0, "2025-12-31": 1.6}, True, float("inf"), {}, {})
check("bool EPS -> payout None", _dm12["payout_ratio"], None)
check("inf price -> yield None", _dm12["dividend_yield"], None)
_dm12b = valuation._dividend_metrics(
    {"2020-12-31": True, "2025-12-31": 1.6}, 3.0, 32.0, {}, {})
check("bool DPS dropped from series", _dm12b["dividend_growth_5yr"], None)


# app.py display helpers via AST (app imports streamlit; extract pure fns).
import ast as _ast12, math as _math12
_src12 = open("app.py").read()
_tree12 = _ast12.parse(_src12)
import typing as _typing12
_ns12 = {"math": _math12, "Any": _typing12.Any, "Optional": _typing12.Optional, "Dict": dict}
for _node in _tree12.body:
    if isinstance(_node, _ast12.FunctionDef) and _node.name in (
            "_pct_or_dash", "_num", "_pct_pts"):
        _fn = _ast12.Module(body=[_node], type_ignores=[])
        _ast12.fix_missing_locations(_fn)
        exec(compile(_fn, "app.py", "exec"), _ns12)
check("_pct_or_dash overflow dashes", _ns12["_pct_or_dash"](1e308), "\u2014")
check("_pct_or_dash normal", _ns12["_pct_or_dash"](0.123), "12.3%")
check("_num bool -> None", _ns12["_num"](True), None)
check("_pct_pts fraction -> points", _ns12["_pct_pts"](0.123), 12.3)


# Round 13: debt-free Debt Test pass with balance-sheet evidence.
def _raw13(equity=True, cash=True, debt=None, st_debt=None, old_debt=None):
    raw = {"entityName": "DebtFree", "facts": {"us-gaap": {}}}
    g = raw["facts"]["us-gaap"]
    g.update(_facts10("EarningsPerShareDiluted", "USD/shares",
        [("2024-01-01", "2024-12-31", "2025-02-01", 1.0),
         ("2025-01-01", "2025-12-31", "2026-02-01", 1.2)]))
    if equity:
        g.update(_facts10("StockholdersEquity", "USD",
            [(None, "2024-12-31", "2025-02-01", 900.0),
             (None, "2025-12-31", "2026-02-01", 1000.0)]))
    if cash:
        g.update(_facts10("CashAndCashEquivalentsAtCarryingValue", "USD",
            [(None, "2024-12-31", "2025-02-01", 90.0),
             (None, "2025-12-31", "2026-02-01", 100.0)]))
    if debt is not None:
        g.update(_facts10("LongTermDebtNoncurrent", "USD",
            [(None, "2025-12-31", "2026-02-01", debt)]))
    if st_debt is not None:
        g.update(_facts10("ShortTermBorrowings", "USD",
            [(None, "2024-12-31", "2025-02-01", st_debt)]))
    if old_debt is not None:
        g.update(_facts10("LongTermDebtNoncurrent", "USD",
            [(None, "2022-12-31", "2023-02-01", old_debt)]))
    return raw

_h13 = df_mod._build_financial_history(_raw13())
check("debt-free evidence set", _h13["_debt_free_evidence"], True)
check("debt-free pass ratio 0",
      gatekeeper._evaluate_debt_test(_h13), {"ratio": 0.0, "status": "pass"})
_h13b = df_mod._build_financial_history(_raw13(cash=False))
check("no cash evidence -> no flag", _h13b["_debt_free_evidence"], False)
check("no balance sheet stays NYD",
      gatekeeper._evaluate_debt_test(_h13b)["status"], "not_yet_determined")
_h13c = df_mod._build_financial_history(_raw13(equity=False))
check("no equity evidence stays NYD",
      gatekeeper._evaluate_debt_test(_h13c)["status"], "not_yet_determined")
_h13d = df_mod._build_financial_history(_raw13(st_debt=50.0))
check("ST debt last FY blocks debt-free", _h13d["_debt_free_evidence"], False)
_h13e = df_mod._build_financial_history(_raw13(old_debt=50.0))
check("debt 3 FYs ago does not block", _h13e["_debt_free_evidence"], True)
_h13f = df_mod._build_financial_history(_raw13(debt=400.0))
check("positive LT debt no flag", _h13f["_debt_free_evidence"], False)
check("flag cannot override positive debt",
      gatekeeper._evaluate_debt_test(
          {"Long_Term_Debt": {0: 400.0}, "Owner_Earnings": {0: 100.0},
           "_debt_free_evidence": True})["status"], "fail")
check("debt-free pass without OE (TROW shape)",
      gatekeeper._evaluate_debt_test(
          {"Long_Term_Debt": {}, "Owner_Earnings": {},
           "_debt_free_evidence": True}), {"ratio": 0.0, "status": "pass"})
check("no flag stays NYD without OE",
      gatekeeper._evaluate_debt_test(
          {"Long_Term_Debt": {}, "Owner_Earnings": {}})["status"],
      "not_yet_determined")
_q13 = gatekeeper.evaluate_business_quality(
    {"_debt_free_evidence": True, "Long_Term_Debt": {}, "Owner_Earnings": {}})
check("debt-free Quality +10", _q13["quality_score"], 10.0)


# --- Round 14: final-check fixes --------------------------------------
section("Round 14 final-check fixes")
# Scan completeness / downgrade guard.
_complete_scan = {"snapshots": [{"ticker": "AAPL"}], "errors": {"X": "no"},
                  "done": 500, "total": 500, "aborted": None, "completed": True}
check("complete scan recognized", storage.scan_is_complete(_complete_scan), True)
check("partial scan not complete",
      storage.scan_is_complete(dict(_complete_scan, done=25)), False)
check("all-error scan not complete despite done==total",
      storage.scan_is_complete({"snapshots": [], "errors": {"A": "x", "B": "y"},
                                "done": 2, "total": 2, "aborted": None,
                                "completed": True}), False)
check("aborted scan not complete",
      storage.scan_is_complete(dict(_complete_scan, aborted="Partial scan")), False)
check("partial cannot overwrite complete",
      storage.scan_would_downgrade(_complete_scan, dict(_complete_scan, done=25)), True)
check("all-error cannot overwrite complete",
      storage.scan_would_downgrade(_complete_scan,
          {"snapshots": [], "errors": {"A": "x"}, "done": 500, "total": 500,
           "aborted": None, "completed": True}), True)
check("small complete cannot overwrite larger complete",
      storage.scan_would_downgrade(_complete_scan,
          {"snapshots": [{"ticker": "AAPL"}], "errors": {}, "done": 5,
           "total": 5, "aborted": None, "completed": True}), True)
check("same-size complete can overwrite complete",
      storage.scan_would_downgrade(_complete_scan, dict(_complete_scan)), False)
check("anything can overwrite a partial",
      storage.scan_would_downgrade(dict(_complete_scan, done=25),
                                   dict(_complete_scan, done=30)), False)
_scan14_path = os.path.join(TMP, "scan14.pkl")
check("save complete scan", storage.save_last_scan(_complete_scan, _scan14_path), True)
check("partial save refused over complete",
      storage.save_last_scan(dict(_complete_scan, done=25), _scan14_path), False)
check("saved scan still the complete one",
      storage.load_last_scan(_scan14_path)[0]["done"], 500)
check("small-universe save refused over complete",
      storage.save_last_scan({"snapshots": [{"ticker": "AAPL"}], "errors": {},
                              "done": 5, "total": 5, "aborted": None},
                             _scan14_path), False)
# Scan prune keeps the newest complete scan behind partials.
class _FakeScanWS14:
    def __init__(self):
        self.deleted = None
    def delete_rows(self, first, last):
        self.deleted = (first, last)
_blocks14 = [{"start_row": 1, "scan": dict(_complete_scan)}] + [
    {"start_row": 10 + i * 10, "scan": dict(_complete_scan, done=25)}
    for i in range(12)]
_ws14 = _FakeScanWS14()
storage._prune_scan_blocks(_ws14, _blocks14)
check("prune never deletes newest complete scan block", _ws14.deleted, None)
_blocks14b = [{"start_row": 1, "scan": dict(_complete_scan, done=25)},
              {"start_row": 10, "scan": dict(_complete_scan)}] + [
    {"start_row": 20 + i * 10, "scan": dict(_complete_scan, done=25)}
    for i in range(12)]
_ws14b = _FakeScanWS14()
storage._prune_scan_blocks(_ws14b, _blocks14b)
check("prune deletes only rows before newest complete block",
      _ws14b.deleted, (1, 9))
# Blank note does not defeat the wipe guard.
_blank_note = {"portfolios": {"Main": []}, "watchlists": {"Main": []},
               "notes": {"NKE": {"meaning": "", "moat_type": "  "}},
               "manual": {}, "sales_log": [], "signal_log": [],
               "filing_notes": {"NKE": {"note": ""}}}
check("blank note still looks wiped", storage._looks_wiped(_blank_note), True)
check("real note is content",
      storage._looks_wiped(dict(_blank_note,
          notes={"NKE": {"meaning": "shoes", "moat_type": ""}})), False)
# Rebase base updated after save (local path).
_rebase_path = os.path.join(TMP, "rebase14.json")
storage._LAST_LOAD_BASE = ("stale", {"portfolios": {}})
_rebase_data = {"portfolios": {"Main": [{"ticker": "NKE", "shares": 1.0,
                                         "avg_cost": 10.0, "drip": False}]}}
check("local save succeeds", storage.save_user_data(_rebase_data, _rebase_path), True)
check("rebase base updated after save",
      storage._LAST_LOAD_BASE[1].get("portfolios"), _rebase_data["portfolios"])
# Debt-free evidence tightening + new debt tags.
def _raw14(eq=1000.0, cash=100.0, fy="2025-12-31", extra=None):
    raw = {"entityName": "X", "facts": {"us-gaap": {}}}
    g = raw["facts"]["us-gaap"]
    y = int(fy[:4])
    g.update(_facts10("EarningsPerShareDiluted", "USD/shares",
        [(f"{y}-01-01", fy, f"{y+1}-02-01", 2.0)]))
    g.update(_facts10("NetIncomeLoss", "USD",
        [(f"{y}-01-01", fy, f"{y+1}-02-01", 100.0)]))
    g.update(_facts10("StockholdersEquity", "USD", [(None, fy, f"{y+1}-02-01", eq)]))
    g.update(_facts10("CashAndCashEquivalentsAtCarryingValue", "USD",
        [(None, fy, f"{y+1}-02-01", cash)]))
    for tag, val in (extra or {}).items():
        g.update(_facts10(tag, "USD", [(None, fy, f"{y+1}-02-01", val)]))
    return raw
check("debt-free evidence still set when clean",
      df_mod._build_financial_history(_raw14())["_debt_free_evidence"], True)
check("negative equity blocks debt-free evidence",
      df_mod._build_financial_history(_raw14(eq=-100.0))["_debt_free_evidence"], False)
check("negative cash blocks debt-free evidence",
      df_mod._build_financial_history(_raw14(cash=-5.0))["_debt_free_evidence"], False)
check("zero cash still debt-free evidence",
      df_mod._build_financial_history(_raw14(cash=0.0))["_debt_free_evidence"], True)
check("stale anchor (>18mo) blocks debt-free evidence",
      df_mod._build_financial_history(_raw14(fy="2023-12-31"))["_debt_free_evidence"], False)
_h14_lease = df_mod._build_financial_history(_raw14(
    extra={"FinanceLeaseLiabilityNoncurrent": 300.0,
           "FinanceLeaseLiabilityCurrent": 30.0}))
check("finance lease noncurrent is Long_Term_Debt",
      _h14_lease["Long_Term_Debt"].get(0), 300.0)
check("finance lease in total debt", _h14_lease["Total_Debt"].get(0), 330.0)
check("finance lease blocks debt-free evidence",
      _h14_lease["_debt_free_evidence"], False)
_h14_other = df_mod._build_financial_history(_raw14(
    extra={"OtherLongTermDebtNoncurrent": 250.0}))
check("other LT debt is Long_Term_Debt", _h14_other["Long_Term_Debt"].get(0), 250.0)
check("other LT debt in total debt", _h14_other["Total_Debt"].get(0), 250.0)
# Warrant block widening.
for _t14 in ("BAC-PA1", "BAC-P1", "ABCD-WS1", "ABCD-W1", "ABCD-U1", "ABCD-R1"):
    check(f"non-common {_t14} blocked",
          valuation.build_snapshot(_t14).get("error_kind"), "permanent")
_orig_cik14 = valuation.get_cik_for_ticker
try:
    valuation.get_cik_for_ticker = lambda t: {"ABCW": 111, "ABC": 111,
                                              "ABCR": 222, "XYZR": 333}.get(t)
    check("4-char no-dash warrant same-CIK blocked",
          valuation._is_no_dash_non_common("ABCW"), True)
    check("4-char no-dash right same-CIK blocked",
          valuation._is_no_dash_non_common("ABCR"), False)  # base ABC has CIK 111 != 222
    valuation.get_cik_for_ticker = lambda t: {"ABCR": 111, "ABC": 111,
                                              "XYZR": 333, "XYZ": 444}.get(t)
    check("4-char right same-CIK blocked",
          valuation._is_no_dash_non_common("ABCR"), True)
    check("legit R-ending ticker passes",
          valuation._is_no_dash_non_common("XYZR"), False)
finally:
    valuation.get_cik_for_ticker = _orig_cik14


# --- Holdings eye-check regressions (2026-12-19) ----------------------------
# Issuer-name matching: 13F abbreviations vs spelled-out company names.
import holdings as _hold15
_N15 = _hold15.normalize_issuer_name
_M15 = lambda a, b: _hold15._issuer_matches(_N15(a), _N15(b))
check("INTL expansion matches", _M15("MARRIOTT INTL INC", "Marriott International, Inc."), True)
check("COS expansion matches", _M15("LOWES COS INC", "Lowe's Companies, Inc."), True)
check("HLDGS expansion matches", _M15("HILTON WORLDWIDE HLDGS INC", "Hilton Worldwide Holdings Inc."), True)
check("INTL IBM matches", _M15("INTL BUSINESS MACHINES CORP", "International Business Machines Corp"), True)
check("& equals and", _M15("ELI LILLY & CO", "Eli Lilly and Company"), True)
check("apostrophe space rejoined", _M15("O REILLY AUTOMOTIVE INC", "O'Reilly Automotive, Inc."), True)
check("GROUP mid-name kept", "GROUP" in _N15("GROUP 1 AUTOMOTIVE INC"), True)
check("GROUP suffix still stripped", _N15("AMERICAN INTERNATIONAL GROUP INC"),
      _N15("American International Group, Inc."))
check("name match still rejects different co", _M15("APPLE HOSPITALITY REIT INC", "Apple Inc"), False)

# 13F value unit: PUT/CALL rows must not drag the median into x1000.
_put_heavy15 = [
    {"value": 10000, "shares": 100, "amount_type": "SH", "put_call": ""},
    {"value": 20000, "shares": 200, "amount_type": "SH", "put_call": ""},
    {"value": 1000, "shares": 1000, "amount_type": "SH", "put_call": "Put"},
    {"value": 1000, "shares": 1000, "amount_type": "SH", "put_call": "Call"},
    {"value": 1000, "shares": 1000, "amount_type": "SH", "put_call": "Put"},
]
check("puts excluded from unit median (dollars stay dollars)",
      _hold15._value_scale_for_holdings(_put_heavy15), 1)
_thousands15 = [
    {"value": 48838, "shares": 97600, "amount_type": "SH", "put_call": ""},
    {"value": 25000, "shares": 50000, "amount_type": "SH", "put_call": ""},
]
check("thousands filing detected", _hold15._value_scale_for_holdings(_thousands15), 1000)
_scaled15 = [dict(h) for h in _thousands15]
check("apply unit returns 1000", _hold15._apply_value_unit(_scaled15), 1000)
check("apply unit scales values", _scaled15[0]["value"], 48838000)
_dollars15 = [
    {"value": 500, "shares": 100, "amount_type": "SH", "put_call": ""},
    {"value": 15000, "shares": 100, "amount_type": "SH", "put_call": ""},
]
check("cheap dollar stocks not scaled", _hold15._value_scale_for_holdings(_dollars15), 1)
_prn15 = [
    {"value": 100000, "shares": 1000, "amount_type": "SH", "put_call": ""},
    {"value": 900, "shares": 900, "amount_type": "PRN", "put_call": ""},
    {"value": 900, "shares": 900, "amount_type": "PRN", "put_call": ""},
]
check("PRN rows excluded from unit vote", _hold15._value_scale_for_holdings(_prn15), 1)

# Candidate XML: complete schedule wins, infotable wins ties.
check("complete schedule preferred over first-parsed partial",
      len(_hold15._select_infotable({"a.xml": [{"x": 1}], "b.xml": [{"x": 1}, {"x": 2}]})), 2)
check("infotable wins size tie",
      _hold15._select_infotable({"56757.xml": [{"tag": "num"}], "infotable.xml": [{"tag": "info"}]})[0]["tag"], "info")

# Amendment type: NEW HOLDINGS is partial, RESTATEMENT is complete.
check("amendmentType parsed",
      _hold15._amendment_type_from_xml('<edgarSubmission><headerData/><formData><amendmentType>NEW HOLDINGS</amendmentType></formData></edgarSubmission>'),
      "NEW HOLDINGS")
check("new holdings amendment is partial",
      _hold15._amendment_fields("13F-HR/A", "NEW HOLDINGS")["partial_amendment"], True)
check("new holdings label says partial",
      "partial" in _hold15._amendment_fields("13F-HR/A", "NEW HOLDINGS")["amendment_label"], True)
check("restatement amendment is complete",
      _hold15._amendment_fields("13F-HR/A", "RESTATEMENT")["partial_amendment"], False)
check("non-amendment has no label", _hold15._amendment_fields("13F-HR", "")["amendment_label"], "")

# N-PORT: shorts and missing/zero balances are not holdings.
_NPORT15 = """<nport>
  <genInfo><seriesName>Rule One Fund</seriesName><seriesId>S000065131</seriesId>
  <repPdDate>2026-06-30</repPdDate></genInfo>
  <invstOrSecs>
    <invstOrSec><name>Long Corp</name><cusip>111111111</cusip><balance>1000</balance><valUSD>50000</valUSD><pctVal>1.0</pctVal><assetCat>EC</assetCat></invstOrSec>
    <invstOrSec><name>Short Corp</name><cusip>222222222</cusip><balance>-500</balance><valUSD>-20000</valUSD><pctVal>-0.4</pctVal><assetCat>EC</assetCat></invstOrSec>
    <invstOrSec><name>NoBalance Corp</name><cusip>333333333</cusip><valUSD>1000</valUSD><pctVal>0.1</pctVal><assetCat>EC</assetCat></invstOrSec>
    <invstOrSec><name>Zero Corp</name><cusip>444444444</cusip><balance>0</balance><valUSD>0</valUSD><pctVal>0</pctVal><assetCat>EC</assetCat></invstOrSec>
  </invstOrSecs>
</nport>"""
_parsed15 = _hold15.parse_nport_xml(_NPORT15)
check("nport keeps only the long holding",
      [h["issuer"] for h in _parsed15["holdings"]], ["Long Corp"])
# Latest N-PORT by report date, not submissions order: a late amendment
# to the March quarter must not beat the June report.
_cands15 = [
    {"report_date": "2026-03-31", "filing_date": "2026-08-30", "form": "NPORT-P/A", "tag": "march-amendment"},
    {"report_date": "2026-06-30", "filing_date": "2026-08-25", "form": "NPORT-P", "tag": "june"},
]
check("nport latest is by report date", _hold15._pick_latest_nport(_cands15)["tag"], "june")
check("nport pick empty is None", _hold15._pick_latest_nport([]), None)

# Integration: mocked EDGAR fetch — amendment label flows through, the
# complete candidate schedule wins, N-PORT picks the latest report date.
class _Resp15:
    def __init__(self, text="", payload=None, status=200):
        self.text = text; self._payload = payload; self.status_code = status
    def json(self):
        return self._payload

_INFO15 = lambda issuer, val, sh: (
    f"<infoTable><nameOfIssuer>{issuer}</nameOfIssuer><cusip>123456789</cusip>"
    f"<value>{val}</value><shrsOrPrnAmt><sshPrnamt>{sh}</sshPrnamt>"
    f"<sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>")
_COVER15 = ("<edgarSubmission><formData>"
            "<amendmentType>NEW HOLDINGS</amendmentType></formData></edgarSubmission>")
_SUB15_13F = {"filings": {"recent": {
    "form": ["13F-HR/A"], "reportDate": ["2026-06-30"], "filingDate": ["2026-08-10"],
    "accessionNumber": ["0000999001-26-000001"], "primaryDocument": ["primary_doc.xml"]}}}
_URLS15 = {
    "index.json": _Resp15(payload={"directory": {"item": [
        {"name": "small.xml"}, {"name": "infotable.xml"}, {"name": "primary_doc.xml"}]}}),
    "small.xml": _Resp15(text=f"<informationTable>{_INFO15('ONLY CORP', 5000, 100)}</informationTable>"),
    "infotable.xml": _Resp15(text=("<informationTable>" + _INFO15("ONLY CORP", 5000, 100)
                                  + _INFO15("SECOND CORP", 7000, 100) + "</informationTable>")),
    "primary_doc.xml": _Resp15(text=_COVER15),
}
_orig_sec15, _orig_sub15 = _hold15.sec_get, _hold15._submissions
try:
    _hold15.sec_get = lambda url, **kw: _URLS15[url.rsplit("/", 1)[-1]]
    _hold15._submissions = lambda cik: _SUB15_13F
    _hold15._cache_store.clear()
    _d15 = _hold15._fetch_latest_13f_cached(999001)
    check("fetch keeps complete schedule", len(_d15.get("holdings") or []), 2)
    check("fetch labels new-holdings amendment partial", _d15.get("partial_amendment"), True)
    check("fetch amendment label present", "partial" in (_d15.get("amendment_label") or ""), True)
    _hold15._cache_store.clear()

    _NP15 = lambda rep: (
        f"<nport><genInfo><seriesName>Rule One Fund</seriesName>"
        f"<seriesId>S000065131</seriesId><repPdDate>{rep}</repPdDate></genInfo>"
        f"<invstOrSecs><invstOrSec><name>Long Corp</name><cusip>111111111</cusip>"
        f"<balance>100</balance><valUSD>5000</valUSD><pctVal>1.0</pctVal>"
        f"<assetCat>EC</assetCat></invstOrSec></invstOrSecs></nport>")
    _SUB15_NP = {"filings": {"recent": {
        "form": ["NPORT-P/A", "NPORT-P"],
        "reportDate": ["2026-03-31", "2026-06-30"],
        "filingDate": ["2026-08-30", "2026-08-25"],
        "accessionNumber": ["0000999002-26-000002", "0000999002-26-000001"],
        "primaryDocument": ["primary_doc.xml", "primary_doc.xml"]}}}
    _hold15._submissions = lambda cik: _SUB15_NP
    _hold15.sec_get = lambda url, **kw: _Resp15(
        text=_NP15("2026-03-31" if "99900226000002" in url.replace("-", "") or "000002" in url else "2026-06-30"))
    _np15 = _hold15._fetch_latest_nport_cached(999002, "S000065131")
    check("nport fetch picks latest report date", _np15.get("report_date"), "2026-06-30")
    _hold15._cache_store.clear()
finally:
    _hold15.sec_get, _hold15._submissions = _orig_sec15, _orig_sub15

# ---------------------------------------------------------------------------
section("Round 15b: full-import preservation, row-level rebase, financial flag")
import copy as _copy15

# 1. parse_imported_full preserves every slice of a full backup.
_full15 = {
    "portfolios": {"Main": [{"ticker": "KO", "shares": 10, "avg_cost": 60,
                             "target_pct": 5, "drip": True,
                             "purchase_date": "2024-01-15"}]},
    "watchlists": {"Main": ["KO"]},
    "portfolio_cash": {"Main": 100.0},
    "notes": {}, "manual": {},
    "tax_rates": {"lt_pct": 15, "st_pct": 22, "ca_pct": 9.3},
    "portfolio_account_types": {"Main": "Taxable"},
    "dividend_income_goal": 5000,
    "sales_log": [{"date": "2026-01-05", "ticker": "NKE", "portfolio": "Main",
                   "shares": 2, "sale_price": 70, "avg_cost": 60, "gain": 20,
                   "term": "Long-term", "purchase_date": "2024-01-01"}],
    "dividend_watch": {"KO": {"payout": 0.6, "date": "2026-11-05"}},
    "dividend_goal_history": [{"month": "2026-11", "income": 100, "goal": 5000,
                               "buys": 0, "raises": 0}],
    "holdings_baseline": {"Main|KO": {"shares": 10, "dps": 2, "income": 20,
                                      "date": "2026-11-05"}},
    "filing_notes": {"KO": {"text": "note text", "as_of": "2026-11-05",
                            "filing": "10-K",
                            "source_url": "https://www.sec.gov/x"}},
}
_imp15 = storage.parse_imported_full(_full15)
check("import preserves tax_rates", _imp15["tax_rates"],
      {"lt_pct": 15.0, "st_pct": 22.0, "ca_pct": 9.3})
check("import preserves account types",
      _imp15["portfolio_account_types"].get("Main"), "Taxable")
check("import preserves dividend goal", _imp15["dividend_income_goal"], 5000.0)
check("import preserves sales_log",
      [e["ticker"] for e in _imp15["sales_log"]], ["NKE"])
check("import preserves dividend_watch", _imp15["dividend_watch"],
      {"KO": {"payout": 0.6, "date": "2026-11-05"}})
check("import preserves goal history",
      [e["month"] for e in _imp15["dividend_goal_history"]], ["2026-11"])
check("import preserves holdings baseline",
      _imp15["holdings_baseline"].get("Main|KO", {}).get("shares"), 10.0)
check("import preserves filing notes",
      _imp15["filing_notes"].get("KO", {}).get("text"), "note text")
check("import full keeps target_pct",
      _imp15["portfolios"]["Main"][0].get("target_pct"), 5.0)
check("import full keeps drip", _imp15["portfolios"]["Main"][0].get("drip"), True)
check("import full keeps purchase_date",
      _imp15["portfolios"]["Main"][0].get("purchase_date"), "2024-01-15")
# Round-trip: the imported dict loads back through _clean_loaded intact.
_rt15 = storage._clean_loaded(_imp15)
check("import round-trip tax_rates", _rt15["tax_rates"], _imp15["tax_rates"])
check("import round-trip sales_log", _rt15["sales_log"], _imp15["sales_log"])
check("import round-trip filing_notes", _rt15["filing_notes"], _imp15["filing_notes"])
check("import round-trip baseline", _rt15["holdings_baseline"], _imp15["holdings_baseline"])
check("import round-trip account types",
      _rt15["portfolio_account_types"].get("Main"), "Taxable")
check("import round-trip dividend goal", _rt15["dividend_income_goal"], 5000.0)
check("import round-trip dividend watch", _rt15["dividend_watch"], _imp15["dividend_watch"])
check("import round-trip goal history",
      _rt15["dividend_goal_history"], _imp15["dividend_goal_history"])
# Legacy parser keeps holding optionals too.
_leg15 = storage.parse_imported_data(
    {"portfolio": [{"ticker": "AAPL", "shares": 1, "avg_cost": 100,
                    "target_pct": 7.5, "drip": True,
                    "purchase_date": "2023-05-01"}]})[0][0]
check("legacy import keeps target_pct", _leg15.get("target_pct"), 7.5)
check("legacy import keeps drip", _leg15.get("drip"), True)
check("legacy import keeps purchase_date", _leg15.get("purchase_date"), "2023-05-01")
_imp_leg15 = storage.parse_imported_full(
    {"portfolio": [{"ticker": "AAPL", "shares": 1, "avg_cost": 100,
                    "target_pct": 7.5, "drip": True,
                    "purchase_date": "2023-05-01"}]})
check("legacy full import keeps purchase_date",
      _imp_leg15["portfolios"]["Main"][0].get("purchase_date"), "2023-05-01")

# 2. Row-level rebase merge (unit).
_b15 = [{"ticker": "NKE", "shares": 1.0, "avg_cost": 10.0, "drip": False},
        {"ticker": "KO", "shares": 2.0, "avg_cost": 20.0, "drip": False}]
_f15 = _copy15.deepcopy(_b15) + [{"ticker": "MSFT", "shares": 3.0,
                                  "avg_cost": 30.0, "drip": False}]
_n15 = [_copy15.deepcopy(_b15[0]), _copy15.deepcopy(_b15[1])]
_n15[0]["shares"] = 5.0
_m15 = {r["ticker"]: r["shares"] for r in storage._merge_holding_rows(_b15, _f15, _n15)}
check("row merge: external append survives stale save", _m15.get("MSFT"), 3.0)
check("row merge: stale caller's edit applies", _m15.get("NKE"), 5.0)
check("row merge: untouched row intact", _m15.get("KO"), 2.0)
_m15b = storage._merge_holding_rows(_b15, _copy15.deepcopy(_b15), _b15[:1])
check("row merge: caller deletion honored when fresh unchanged",
      [r["ticker"] for r in _m15b], ["NKE"])
_f15c = _copy15.deepcopy(_b15)
_f15c[1]["shares"] = 9.0
_m15c = {r["ticker"]: r["shares"]
         for r in storage._merge_holding_rows(_b15, _f15c, _b15[:1])}
check("row merge: external edit beats stale deletion", _m15c.get("KO"), 9.0)
check("watchlist merge: both additions survive",
      storage._merge_watchlist_rows(["A"], ["A", "B"], ["A", "C"]), ["A", "B", "C"])
check("watchlist merge: caller removal honored",
      storage._merge_watchlist_rows(["A", "B"], ["A", "B"], ["A"]), ["A"])

# 2b. End-to-end two-tab save through the fake Sheet: tab A loads,
# tab B appends a holding + watchlist ticker straight to the Sheet,
# tab A saves an edit from its stale copy — both changes must survive.
_tab15_path = os.path.join(TMP, "twotab15.json")
_orig_cfg15, _orig_ws15, _orig_df15 = (storage._sheets_config,
                                       storage._sheets_worksheet,
                                       storage.DATA_FILE)
_fake.rows = []
storage.DATA_FILE = _tab15_path
storage._sheets_config = lambda: ("fake-sheet-id", {"type": "service_account"})
storage._sheets_worksheet = lambda _sid, _creds: _fake
storage._reset_sheets_read_cache()
try:
    _base15 = {"portfolios": {"Main": [
        {"ticker": "NKE", "shares": 1.0, "avg_cost": 10.0, "drip": False},
        {"ticker": "KO", "shares": 2.0, "avg_cost": 20.0, "drip": False}]},
        "watchlists": {"Main": ["NKE"]}}
    storage._sheets_write(_fake, _copy15.deepcopy(_base15))
    _loaded15 = storage.load_user_data(_tab15_path)
    _ext15 = _copy15.deepcopy(_loaded15)
    _ext15["portfolios"]["Main"].append(
        {"ticker": "MSFT", "shares": 3.0, "avg_cost": 30.0, "drip": False})
    _ext15["watchlists"]["Main"].append("PEP")
    storage._sheets_write(_fake, _ext15)
    _stale15 = _copy15.deepcopy(_loaded15)
    _stale15["portfolios"]["Main"][0]["shares"] = 5.0
    _stale15["watchlists"]["Main"].append("SBUX")
    check("two-tab stale save succeeds",
          storage.save_user_data(_stale15, _tab15_path), True)
    storage._reset_sheets_read_cache()
    _final15 = storage._sheets_read(_fake)[0]
    _tick15 = {r["ticker"]: r["shares"] for r in _final15["portfolios"]["Main"]}
    check("two-tab: external append survives", _tick15.get("MSFT"), 3.0)
    check("two-tab: stale edit applies", _tick15.get("NKE"), 5.0)
    check("two-tab: untouched row intact", _tick15.get("KO"), 2.0)
    check("two-tab: watchlist external add survives",
          "PEP" in _final15["watchlists"]["Main"], True)
    check("two-tab: watchlist stale add applies",
          "SBUX" in _final15["watchlists"]["Main"], True)
finally:
    storage._sheets_config = _orig_cfg15
    storage._sheets_worksheet = _orig_ws15
    storage.DATA_FILE = _orig_df15
    storage._reset_sheets_config_cache()
    storage._reset_sheets_read_cache()

# 3. Financial-sector flag: no CapEx tag -> OE/FCF empty -> flagged,
# debt test NYD and labeled; a normal filer is not flagged.
_fin15 = {"EPS": {0: 5.0, 1: 4.0, 3: 3.0, 5: 2.0, 10: 1.0},
          "Sales": {0: 1000.0, 1: 900.0, 3: 800.0, 5: 700.0, 10: 600.0},
          "Net_Income": {0: 100.0},
          "Long_Term_Debt": {0: 500.0}}
_gk15 = gatekeeper.evaluate_business_quality(_fin15)
check("financial shape flagged", _gk15["financial_limited_data"], True)
check("financial debt test stays NYD",
      _gk15["debt_test"]["status"], "not_yet_determined")
check("financial debt test labeled",
      _gk15["debt_test"].get("label"), "financial — limited data")
_nonfin15 = dict(_fin15, Cap_Ex={0: 10.0}, Owner_Earnings={0: 90.0},
                 Free_Cash_Flow={0: 80.0, 1: 70.0, 3: 60.0, 5: 50.0, 10: 40.0})
_gk15b = gatekeeper.evaluate_business_quality(_nonfin15)
check("non-financial not flagged", _gk15b["financial_limited_data"], False)
check("non-financial debt test unlabeled", _gk15b["debt_test"].get("label"), None)
check("non-financial debt test determined",
      _gk15b["debt_test"]["status"], "fail")


# --- Round 16: debt component sums, regular-DPS dividend metrics ---
section("Round 16 debt sums + special dividends")
def _raw16(facts):
    raw = {"entityName": "R16", "facts": {"us-gaap": {}}}
    g = raw["facts"]["us-gaap"]
    g.update(_facts10("EarningsPerShareDiluted", "USD/shares",
        [("2025-01-01", "2025-12-31", "2026-02-01", 2.0)]))
    g.update(_facts10("NetIncomeLoss", "USD",
        [("2025-01-01", "2025-12-31", "2026-02-01", 250.0)]))
    g.update(_facts10("NetCashProvidedByUsedInOperatingActivities", "USD",
        [("2025-01-01", "2025-12-31", "2026-02-01", 300.0)]))
    g.update(_facts10("PaymentsToAcquirePropertyPlantAndEquipment", "USD",
        [("2025-01-01", "2025-12-31", "2026-02-01", 100.0)]))
    g.update(_facts10("DepreciationDepletionAndAmortization", "USD",
        [("2025-01-01", "2025-12-31", "2026-02-01", 50.0)]))
    g.update(_facts10("StockholdersEquity", "USD",
        [(None, "2025-12-31", "2026-02-01", 1000.0)]))
    g.update(_facts10("CashAndCashEquivalentsAtCarryingValue", "USD",
        [(None, "2025-12-31", "2026-02-01", 50.0)]))
    for tag, val in facts.items():
        g.update(_facts10(tag, "USD", [(None, "2025-12-31", "2026-02-01", val)]))
    return raw

# Distinct components SUM: LTDNC 500 + ConvertibleNC 300 = 800.
_h16a = df_mod._build_financial_history(_raw16(
    {"LongTermDebtNoncurrent": 500.0, "ConvertibleDebtNoncurrent": 300.0}))
check("debt components sum LT", _h16a["Long_Term_Debt"].get(0), 800.0)
check("debt components sum Total", _h16a["Total_Debt"].get(0), 800.0)
check("debt test on summed debt fails 4.0x",
      gatekeeper._evaluate_debt_test(_h16a), {"ratio": 4.0, "status": "fail"})
# Aggregate caps the sum: combined-amount 800 + convertible 300 -> 800 total.
_h16b = df_mod._build_financial_history(_raw16(
    {"DebtLongtermAndShorttermCombinedAmount": 800.0,
     "ConvertibleDebtNoncurrent": 300.0}))
check("aggregate caps component sum (Total)", _h16b["Total_Debt"].get(0), 800.0)
check("aggregate used in LT when components < 50% of it (round 18 rule)",
      _h16b["Long_Term_Debt"].get(0), 800.0)
# ST components sum: 200 + 300 + 100 = 600, no DebtCurrent aggregate.
_h16c = df_mod._build_financial_history(_raw16(
    {"LongTermDebtCurrent": 200.0, "ShortTermBorrowings": 300.0,
     "ConvertibleDebtCurrent": 100.0}))
check("ST components sum", df_mod._get_best_tag_series(_raw16(
    {"LongTermDebtCurrent": 200.0, "ShortTermBorrowings": 300.0,
     "ConvertibleDebtCurrent": 100.0}), "Short_Term_Debt").get("2025-12-31"), 600.0)
check("ST components sum in Total", _h16c["Total_Debt"].get(0), 600.0)
# Lease-inclusive superset: finance lease not double-counted.
_h16d = df_mod._build_financial_history(_raw16(
    {"LongTermDebtAndCapitalLeaseObligations": 400.0,
     "FinanceLeaseLiabilityNoncurrent": 100.0}))
check("finance lease inside lease-inclusive not summed",
      _h16d["Long_Term_Debt"].get(0), 400.0)

# Special in the 5yr base: 2020 total 3.00 (regular 1.00 + special),
# regular DPS grows 10%/yr to 1.61051 -> growth +10%, Chowder 15%.
_dm16 = valuation._dividend_metrics(
    {"2020-12-31": 3.00, "2021-12-31": 1.10, "2022-12-31": 1.21,
     "2023-12-31": 1.331, "2024-12-31": 1.4641, "2025-12-31": 1.61051},
    3.22102, 32.2102, {}, {})
check("base special DPS is latest regular", _dm16["dividend_per_share"], 1.61051)
check("base special growth5 is regular +10%", _dm16["dividend_growth_5yr"], 0.10, approx=0.005)
check("base special chowder 15%", _dm16["chowder"], 0.15, approx=0.005)
# Legit latest doubling is NOT capped to the prior median.
_dm16b = valuation._dividend_metrics(
    {"2021-12-31": 1.0, "2022-12-31": 1.0, "2023-12-31": 1.0,
     "2024-12-31": 1.0, "2025-12-31": 2.1}, 4.2, 42.0, {}, {})
check("legit doubling DPS not capped", _dm16b["dividend_per_share"], 2.1)
check("legit doubling yield 5%", _dm16b["dividend_yield"], 0.05, approx=0.005)
# Extreme latest spike (>2.5x priors) reads as special: regular DPS used.
_dm16c = valuation._dividend_metrics(
    {"2021-12-31": 1.0, "2022-12-31": 1.0, "2023-12-31": 1.0,
     "2024-12-31": 1.0, "2025-12-31": 3.5}, 4.2, 42.0, {}, {})
check("latest special excluded, regular DPS", _dm16c["dividend_per_share"], 1.0)
# Middle special does not poison endpoints either.
_dm16d = valuation._dividend_metrics(
    {"2020-12-31": 1.0, "2021-12-31": 1.1, "2022-12-31": 3.0,
     "2023-12-31": 1.21, "2024-12-31": 1.33, "2025-12-31": 1.46},
    2.92, 29.2, {}, {})
check("middle special growth5 clean", _dm16d["dividend_growth_5yr"], 0.0786, approx=0.005)


# --- Round 17: seasonal TTM specials + declared-DPS income rate ---
section("Round 17 TTM seasonal specials + declared DPS")
# VXUS shape: December year-end distribution is 3-4x the other
# quarters EVERY year — seasonal, not a special. Both Decembers must
# survive the special-drop; TTM = last 4 payments = 2.151.
_vxus_pays = [("2024-12-20", 1.005), ("2025-03-21", 0.191), ("2025-06-20", 0.485),
              ("2025-09-19", 0.360), ("2025-12-19", 1.363), ("2026-03-20", 0.080),
              ("2026-06-18", 0.386), ("2026-09-18", 0.156), ("2026-12-18", 1.529)]
check("VXUS December distributions kept in TTM", _ttm_div(_vxus_pays), 2.151, approx=1e-9)
# VWO shape: same December pattern, sparse mid-year payments.
_vwo_pays = [("2024-12-20", 1.066), ("2025-03-21", 0.047), ("2025-06-20", 0.139),
             ("2025-09-19", 0.280), ("2025-12-19", 1.033), ("2026-06-18", 0.071),
             ("2026-09-18", 0.114), ("2026-12-18", 1.062)]
check("VWO December distributions kept in TTM", _ttm_div(_vwo_pays), 2.280, approx=1e-9)
# A genuine one-off special is still dropped — even in December, when
# its own month's prior-year payments were regular-sized.
_sp_pays = [(f"{y}-{m:02d}-15", 0.55) for y in (2024, 2025, 2026) for m in (3, 6, 9, 12)]
_sp_pays = [(d, 3.00 if d == "2025-12-15" else v) for d, v in _sp_pays]
check("one-off December special still dropped", _ttm_div(_sp_pays), 2.20, approx=1e-9)
_sp2_pays = [(d, 3.00 if d == "2026-06-15" else v) for d, v in
             [(f"{y}-{m:02d}-15", 0.55) for y in (2024, 2025, 2026) for m in (3, 6, 9, 12)]]
check("one-off June special still dropped", _ttm_div(_sp2_pays), 2.20, approx=1e-9)
# Declared-DPS candidates (forward rate from declared payments).
from data_fetcher import _declared_dps_candidate as _cand17
_nvda_pays = [("2025-12-04", 0.01), ("2026-03-11", 0.01), ("2026-06-04", 0.25),
              ("2026-09-10", 0.25), ("2026-12-02", 0.25)]
check("NVDA raise run-rate candidate", _cand17(_nvda_pays)[0], 1.00, approx=1e-9)
check("NVDA candidate date", _cand17(_nvda_pays)[1], "2026-12-02")
# NVDA's REAL 800-day window: six old-rate payments dominate both
# medians — the raise survives the special-drop only because a real
# raise repeats (isolation test), unlike a one-off special.
_nvda_real = [("2024-12-05", 0.01), ("2025-03-12", 0.01), ("2025-06-11", 0.01),
              ("2025-09-11", 0.01), ("2025-12-04", 0.01), ("2026-03-11", 0.01),
              ("2026-06-04", 0.25), ("2026-09-10", 0.25), ("2026-12-02", 0.25)]
check("NVDA real-history raise candidate", _cand17(_nvda_real)[0], 1.00, approx=1e-9)
check("NVDA real-history TTM is trailing 0.76", _ttm_div(_nvda_real), 0.76, approx=1e-9)
_pypl_pays = [("2025-11-19", 0.14), ("2026-03-04", 0.14), ("2026-06-04", 0.14),
              ("2026-09-04", 0.14), ("2026-12-04", 0.14)]
check("PYPL new-payer candidate", _cand17(_pypl_pays)[0], 0.56, approx=1e-9)
_googl_pays = [("2025-12-08", 0.21), ("2026-03-09", 0.21), ("2026-06-08", 0.22),
               ("2026-09-04", 0.22), ("2026-12-07", 0.22)]
check("GOOGL small-raise candidate", _cand17(_googl_pays)[0], 0.88, approx=1e-9)
# O shape: gradual monthly raises — the latest rate has NOT repeated,
# so no run-rate uplift; candidate is the plain TTM sum.
_o_pays = [("2025-12-31", 0.270), ("2026-01-30", 0.270), ("2026-02-27", 0.270),
           ("2026-03-31", 0.271), ("2026-04-30", 0.271), ("2026-05-29", 0.271),
           ("2026-06-30", 0.271), ("2026-07-31", 0.271), ("2026-08-31", 0.271),
           ("2026-09-30", 0.272), ("2026-10-30", 0.272), ("2026-11-30", 0.274)]
_o_cand = _cand17(_o_pays)[0]
check("O gradual monthly stays TTM", _o_cand, sum(v for _d, v in _o_pays), approx=1e-9)
check("O candidate below run rate", _o_cand < 0.274 * 12, True)
check("stale payer gets no candidate", _cand17([("2024-06-15", 0.50)]), (None, None))
# _dividend_metrics: candidate drives income/yield only when newer
# AND higher; growth/Chowder/payout stay on the annual series.
_dm17 = valuation._dividend_metrics(
    {"2024-01-31": 0.16, "2025-01-31": 0.04, "2026-01-31": 0.04},
    2.0, 100.0, {}, {}, ttm_candidate=1.00, ttm_candidate_date="2026-12-02")
check("candidate DPS drives income", _dm17["dividend_per_share"], 1.00)
check("candidate yield from candidate DPS", _dm17["dividend_yield"], 0.01, approx=1e-9)
check("payout stays annual with candidate", _dm17["payout_ratio"], 0.02, approx=1e-9)
_dm17b = valuation._dividend_metrics(
    {"2024-01-31": 0.16, "2025-01-31": 0.04, "2026-01-31": 0.04},
    2.0, 100.0, {}, {}, ttm_candidate=1.00, ttm_candidate_date="2025-06-01")
check("older candidate ignored", _dm17b["dividend_per_share"], 0.04)
_dm17c = valuation._dividend_metrics(
    {"2024-01-31": 0.16, "2025-01-31": 0.04, "2026-01-31": 0.04},
    2.0, 100.0, {}, {}, ttm_candidate=0.02, ttm_candidate_date="2026-12-02")
check("lower candidate ignored (cut)", _dm17c["dividend_per_share"], 0.04)
_dm17d = valuation._dividend_metrics(
    {"2020-12-31": 3.00, "2021-12-31": 1.10, "2022-12-31": 1.21,
     "2023-12-31": 1.331, "2024-12-31": 1.4641, "2025-12-31": 1.61051},
    3.22102, 32.2102, {}, {}, ttm_candidate=2.00, ttm_candidate_date="2026-06-01")
check("candidate raises income DPS", _dm17d["dividend_per_share"], 2.00)
check("chowder stays annual with candidate", _dm17d["chowder"], 0.15, approx=0.005)
check("growth stays annual with candidate", _dm17d["dividend_growth_5yr"], 0.10, approx=0.005)


# --- Round 18: debt aggregates, declared-wins upcoming, non-positive ---
section("Round 18 debt aggregate rules + declared dividends")
_dcv = df_mod._debt_combined_value
_LTAGG = df_mod._LT_DEBT_TOTAL_TAGS
# Lease-inclusive total + its own subset must NOT sum (1000+800 trap).
check("lease total + subset not summed (fills)",
      _dcv({"LongTermDebtAndCapitalLeaseObligations": 1000.0,
            "LongTermDebtNoncurrent": 800.0}, _LTAGG, aggregate_fills_only=True), 1000.0)
check("lease total + subset not summed (non-fills)",
      _dcv({"LongTermDebtAndCapitalLeaseObligations": 1000.0,
            "LongTermDebtNoncurrent": 800.0}, _LTAGG), 1000.0)
# Sliver component must not suppress a real total aggregate.
check("sliver component does not suppress aggregate",
      _dcv({"FinanceLeaseLiabilityNoncurrent": 10.0, "LongTermDebt": 500.0},
           _LTAGG, aggregate_fills_only=True), 500.0)
# Components >= 50% of a total aggregate are the credible LT portion.
check("components >= 50% of aggregate win (HIMS shape)",
      _dcv({"ConvertibleDebtNoncurrent": 972.6,
            "DebtLongtermAndShorttermCombinedAmount": 1800.0},
           _LTAGG, aggregate_fills_only=True), 972.6)
check("components < 50% of aggregate lose to aggregate",
      _dcv({"ConvertibleDebtNoncurrent": 300.0,
            "DebtLongtermAndShorttermCombinedAmount": 800.0},
           _LTAGG, aggregate_fills_only=True), 800.0)
# Negative tags never net against real debt; non-positive-only -> None.
check("negative component dropped, not netted",
      _dcv({"LongTermDebtNoncurrent": -200.0,
            "ConvertibleDebtNoncurrent": 300.0}, _LTAGG), 300.0)
check("negative-only debt -> None",
      _dcv({"LongTermDebtNoncurrent": -5.0}, _LTAGG), None)
check("zero-only debt -> None",
      _dcv({"LongTermDebtNoncurrent": 0.0}, _LTAGG), None)
# Distinct components still sum when no aggregate is present.
check("distinct components still sum (fills)",
      _dcv({"LongTermDebtNoncurrent": 500.0,
            "ConvertibleDebtNoncurrent": 300.0}, _LTAGG, aggregate_fills_only=True), 800.0)
# Integration: total line + subset through the history builder.
_h18 = df_mod._build_financial_history(_raw16(
    {"LongTermDebtAndCapitalLeaseObligations": 1000.0,
     "LongTermDebtNoncurrent": 800.0}))
check("history LT is lease total, not sum", _h18["Long_Term_Debt"].get(0), 1000.0)
check("history Total is lease total, not sum", _h18["Total_Debt"].get(0), 1000.0)
# Declared upcoming payment REPLACES an estimate within 7 days.
from calculations import estimate_upcoming_dividends as _eud18
from datetime import date as _date18
_pays18 = [("2025-12-15", 0.50), ("2026-03-16", 0.50), ("2026-06-15", 0.50),
           ("2026-09-14", 0.50), ("2026-12-14", 0.50), ("2027-03-16", 0.60)]
check("declared payment replaces estimate in same week",
      _eud18(_pays18, today=_date18(2026, 12, 20)), [("2027-03-16", 0.60)])
_pays18b = _pays18[:-1] + [("2027-01-20", 2.0)]
_out18b = _eud18(_pays18b, today=_date18(2026, 12, 20))
check("far declared kept alongside estimate",
      (("2027-01-20", 2.0) in _out18b) and (("2027-03-15", 0.50) in _out18b), True)


# --------------------------------------------------------------------------
section("ARORC calculator (ARORC_Calculator.xlsx, formula-for-formula)")
from calculations import arorc_cash_secured_put as _csp, arorc_covered_call as _cc, arorc_put_credit_spread as _pcs
_r = _csp(50, 0.125, 27)  # Sheet 1 defaults
check("CSP risk capital = strike - premium", _r["risk_capital"], 49.875, approx=1e-9)
check("CSP risk capital per contract (sheet C5)", _r["risk_capital_per_contract"], 4987.5, approx=1e-9)
check("CSP RORC = premium / RC", _r["rorc"], 0.0025062656641604, approx=1e-12)
check("CSP multiplier = 365 / DTE", _r["multiplier"], 13.5185185185185, approx=1e-9)
check("CSP ARORC = RORC x multiplier", _r["arorc"], 0.0338809987932795, approx=1e-12)
check("CSP DTE 0 rejected", _csp(50, 0.125, 0), None)
check("CSP premium >= strike rejected (no risk capital)", _csp(50, 50, 27), None)
check("CSP negative premium rejected", _csp(50, -0.1, 27), None)
check("CSP zero premium is a valid 0% return", _csp(50, 0, 27)["arorc"], 0.0)
check("CSP bool input rejected", _csp(50, True, 27), None)
_k = _cc(50, 55, 1.0, 30)  # covered call: basis 50, strike 55, premium 1, 30 DTE
check("CC risk capital = cost basis - premium", _k["risk_capital"], 49.0, approx=1e-9)
check("CC risk capital per contract", _k["risk_capital_per_contract"], 4900.0, approx=1e-9)
check("CC static RORC = premium / cost basis (broker convention)", _k["static_rorc"], 0.02, approx=1e-12)
check("CC static RORC alias matches rorc", _k["rorc"], _k["static_rorc"], approx=1e-15)
check("CC multiplier = 365 / DTE", _k["multiplier"], 12.166666666666666, approx=1e-9)
check("CC static ARORC = static RORC x multiplier", _k["static_arorc"], 0.24333333333333332, approx=1e-12)
check("CC static ARORC alias matches arorc", _k["arorc"], _k["static_arorc"], approx=1e-15)
check("CC if-called profit/share = strike - basis + premium", _k["if_called_profit_per_share"], 6.0, approx=1e-9)
check("CC if-called profit/contract", _k["if_called_profit_per_contract"], 600.0, approx=1e-9)
check("CC if-called return = profit / cost basis (broker convention)", _k["if_called_return"], 0.12, approx=1e-12)
check("CC if-called ARORC = return x multiplier", _k["if_called_arorc"], 1.46, approx=1e-9)
check("CC downside cushion = premium / cost basis", _k["downside_cushion"], 0.02, approx=1e-12)
check("CC strike below basis allowed (negative if-called return)",
      _cc(50, 45, 1.0, 30)["if_called_return"], -0.08, approx=1e-12)
check("CC big premium: static return uses full basis (50/55/10)",
      _cc(50, 55, 10.0, 30)["static_rorc"], 0.20, approx=1e-12)
check("CC big premium: if-called return uses full basis (50/55/10)",
      _cc(50, 55, 10.0, 30)["if_called_return"], 0.30, approx=1e-12)
check("CC zero premium if-called return = strike gain / basis",
      _cc(50, 55, 0, 30)["if_called_return"], 0.10, approx=1e-12)
check("CC premium >= cost basis rejected", _cc(50, 55, 50, 30), None)
check("CC premium > cost basis rejected", _cc(50, 55, 60, 30), None)
check("CC zero premium is a valid 0% static return", _cc(50, 55, 0, 30)["static_arorc"], 0.0)
check("CC zero cost basis rejected", _cc(0, 55, 1.0, 30), None)
check("CC zero strike rejected", _cc(50, 0, 1.0, 30), None)
check("CC DTE 0 rejected", _cc(50, 55, 1.0, 0), None)
check("CC negative DTE rejected", _cc(50, 55, 1.0, -30), None)
check("CC NaN strike rejected", _cc(50, float("nan"), 1.0, 30), None)
check("CC inf premium rejected", _cc(50, 55, float("inf"), 30), None)
check("CC bool input rejected", _cc(50, 55, True, 30), None)
_s = _pcs(31.3, 27, 26, 0.225, 0.125, 26)  # Sheet2 core defaults
check("spread credit = collected - paid", _s["credit"], 0.10, approx=1e-9)
check("spread width = short - long", _s["width"], 1.0, approx=1e-9)
check("spread RC = width - credit", _s["risk_capital"], 0.90, approx=1e-9)
check("spread return on RC", _s["return_on_rc"], 0.111111111111111, approx=1e-9)
check("spread multiplier = 365 / DTE", _s["multiplier"], 14.0384615384615, approx=1e-9)
check("spread ARORC", _s["arorc"], 1.55982905982906, approx=1e-9)
check("spread % OTM = 1 - short/price", _s["pct_otm"], 0.137380191693291, approx=1e-9)
check("spread credit >= width rejected", _pcs(31.3, 27, 26, 1.5, 0.1, 26), None)
check("spread short <= long rejected", _pcs(31.3, 26, 27, 0.2, 0.1, 26), None)
check("spread DTE 0 rejected", _pcs(31.3, 27, 26, 0.225, 0.125, 0), None)
check("spread debit (paid > collected) rejected", _pcs(31.3, 27, 26, 0.100, 0.225, 26), None)
check("spread zero credit is a valid 0% return", _pcs(31.3, 27, 26, 0.125, 0.125, 26)["arorc"], 0.0)
check("spread price 0 rejected", _pcs(0, 27, 26, 0.225, 0.125, 26), None)
check("spread negative price rejected", _pcs(-31.3, 27, 26, 0.225, 0.125, 26), None)
check("spread long strike 0 rejected", _pcs(31.3, 27, 0, 0.225, 0.125, 26), None)
check("spread negative long strike rejected", _pcs(31.3, 27, -26, 0.225, 0.125, 26), None)
check("spread negative DTE rejected", _pcs(31.3, 27, 26, 0.225, 0.125, -26), None)
check("spread NaN price rejected", _pcs(float("nan"), 27, 26, 0.225, 0.125, 26), None)
check("spread inf premium rejected", _pcs(31.3, 27, 26, float("inf"), 0.125, 26), None)
check("spread NaN DTE rejected", _pcs(31.3, 27, 26, 0.225, 0.125, float("nan")), None)
check("CSP negative DTE rejected", _csp(50, 0.125, -27), None)
check("CSP NaN strike rejected", _csp(float("nan"), 0.125, 27), None)
check("CSP inf premium rejected", _csp(50, float("inf"), 27), None)


# --------------------------------------------------------------------------
section("Round 19: missing-quality / fund / REIT signal guards, EPS gap, forward payout, BUY disclosures")
from signals import display_signal as _ds19
_val19 = {"sticker_price": 100.0, "margin_of_safety_price": 50.0, "note": "n/a"}
# Fund guard lives in signals.py: no caller can signal a fund anymore.
_fund19 = {"is_fund": True, "current_price": 50.0, "quality_score": None, "moat_score": None, "gatekeeper": {}}
_pf19 = signals.portfolio_signal(_fund19, _val19)
check("fund portfolio_signal -> REVIEW/UNKNOWN", (_pf19["signal"], _pf19["lean"]), ("REVIEW", "UNKNOWN"))
check("fund display stays REVIEW (never LEAN SELL)", _ds19(_pf19), "REVIEW")
check("fund buy_signal -> NO VALUATION", signals.buy_signal(_fund19, _val19)["signal"], "NO VALUATION")
check("fund sell_signal -> REVIEW/UNKNOWN",
      (signals.sell_signal(_fund19, _val19)["signal"], signals.sell_signal(_fund19, _val19)["lean"]),
      ("REVIEW", "UNKNOWN"))
# Quality None (GLD shape: no sticker, no usable quality) -> UNKNOWN, not SELL lean.
_gld19 = {"current_price": 333.99, "quality_score": None, "moat_score": None,
          "gatekeeper": {"debt_test": {"status": "not_yet_determined"}, "financial_limited_data": True}}
_noval19 = {"sticker_price": None, "margin_of_safety_price": None, "note": "no sticker"}
_pg19 = signals.portfolio_signal(_gld19, _noval19)
check("quality None + financial-limited -> REVIEW/UNKNOWN", (_pg19["signal"], _pg19["lean"]), ("REVIEW", "UNKNOWN"))
check("quality None display stays REVIEW (never LEAN SELL)", _ds19(_pg19), "REVIEW")
# Financial-limited WITH a numeric score and a valuation: still no quality lean.
_fin19 = {"current_price": 60.0, "quality_score": 5.3,
          "gatekeeper": {"debt_test": {"status": "not_yet_determined"}, "financial_limited_data": True}}
_pf19b = signals.portfolio_signal(_fin19, _val19)
check("financial-limited numeric quality -> REVIEW/UNKNOWN", (_pf19b["signal"], _pf19b["lean"]), ("REVIEW", "UNKNOWN"))
# A real low score still earns the SELL lean (guard is not a blanket pass).
_low19 = {"current_price": 60.0, "quality_score": 20.0, "gatekeeper": gk_ok}
_pl19 = signals.portfolio_signal(_low19, _val19)
check("real low quality still -> REVIEW/SELL lean", (_pl19["signal"], _pl19["lean"]), ("REVIEW", "SELL"))
check("real low quality display is LEAN SELL", _ds19(_pl19), "LEAN SELL")
# Manual REIT tag caps the holdings signal even with terrible GAAP numbers.
_reit19 = {"current_price": 58.14, "quality_score": 44.7, "sector_manual": "REIT",
           "gatekeeper": {"debt_test": {"status": "fail"}}}
_pr19 = signals.portfolio_signal(_reit19, _noval19)
check("REIT-tagged holding -> REVIEW/UNKNOWN", (_pr19["signal"], _pr19["lean"]), ("REVIEW", "UNKNOWN"))
check("REIT reason points at the Dividend tab", "REIT — see Dividend tab" in " ".join(_pr19["reasons"]), True)
check("non-REIT sector tag does not cap", signals.portfolio_signal(
    {"current_price": 60.0, "quality_score": 70.0, "sector_manual": "Utility", "gatekeeper": gk_ok},
    _val19)["signal"] in ("HOLD", "REVIEW", "NEAR BUY", "BUY"), True)
# BUY / NEAR BUY disclosures: failing 1-yr Big Five cells + TTM EPS below annual.
_disc19 = {"current_price": 45.0, "quality_score": 80.0, "ttm_used": True,
           "current_eps": 8.0, "annual_eps": 10.0,
           "gatekeeper": {"debt_test": {"status": "pass"},
                          "big_five": {"EPS": {1: {"status": "fail"}, 3: {"status": "pass"}},
                                       "Sales": {1: {"status": "pass"}}}}}
_buy19 = signals.buy_signal(_disc19, _val19)
check("disclosed snapshot still BUYs", _buy19["signal"], "BUY")
check("BUY reasons disclose failing 1-yr EPS", any("1-yr Big Five failing" in r and "EPS" in r for r in _buy19["reasons"]), True)
check("BUY reasons disclose TTM EPS below annual", any("TTM EPS" in r and "below the latest annual EPS" in r for r in _buy19["reasons"]), True)
_near19 = signals.buy_signal({**_disc19, "current_price": 55.0}, _val19)
check("NEAR BUY carries the same disclosures",
      (_near19["signal"], any("1-yr Big Five failing" in r for r in _near19["reasons"])), ("NEAR BUY", True))
_clean19 = signals.buy_signal({"current_price": 45.0, "quality_score": 80.0, "gatekeeper": gk_ok}, _val19)
check("clean BUY has no disclosure noise", any("Heads-up" in r for r in _clean19["reasons"]), False)
# Forward payout display: candidate DPS drives the displayed payout;
# the annual payout_ratio (filters/safety/watch) is unchanged.
check("displayed payout uses forward DPS", _dm17["payout_ratio_display"], 0.50, approx=1e-9)
check("annual payout alias matches payout_ratio", _dm17["payout_ratio_annual"], _dm17["payout_ratio"], approx=1e-12)
_dm19 = valuation._dividend_metrics(
    {"2024-01-31": 0.50, "2025-01-31": 0.55, "2026-01-31": 0.60}, 3.0, 60.0, {}, {})
check("no candidate: displayed payout == annual payout", _dm19["payout_ratio_display"], _dm19["payout_ratio"], approx=1e-12)
check("no candidate: displayed payout value", _dm19["payout_ratio_display"], 0.20, approx=1e-9)


# --- Round 20: restore plumbing, per-session rebase + log union merges,
# --- throttled-backup flush, PT "today", duplicate dedupe, scan zlib ------
section("Round 20: concurrency merges, backup flush, timezone, dedupe, scan compression")
from datetime import datetime as _dt20, timezone as _tz20
try:
    from zoneinfo import ZoneInfo as _ZI20
    _PT20 = _ZI20("America/Los_Angeles")
except Exception:
    _PT20 = None

# "Today" is the user's day (America/Los_Angeles), not the UTC server's:
# 2026-12-31 18:00 PT is 2027-01-01 02:00 UTC, and the app must still
# call it Dec 31 (tax terms, sale dates, goal-history months).
check("today_pt: 2027-01-01 02:00 UTC is still Dec 31 in PT",
      storage.today_pt(_dt20(2027, 1, 1, 2, 0, tzinfo=_tz20.utc)), _date(2026, 12, 31))
if _PT20 is not None:
    check("today_pt: Dec 31 18:00 PT is Dec 31",
          storage.today_pt(_dt20(2026, 12, 31, 18, 0, tzinfo=_PT20)), _date(2026, 12, 31))
check("today_pt: Jul 1 06:30 UTC is Jun 30 in PT (DST)",
      storage.today_pt(_dt20(2026, 7, 1, 6, 30, tzinfo=_tz20.utc)), _date(2026, 6, 30))
check("today_pt: naive input is read as UTC",
      storage.today_pt(_dt20(2027, 1, 1, 2, 0)), _date(2026, 12, 31))

# Duplicate ticker rows in one portfolio merge into a single row.
_dup20 = storage._clean_portfolios({"Main": [
    {"ticker": "AAPL", "shares": 10, "avg_cost": 100, "purchase_date": "2024-06-01"},
    {"ticker": "AAPL", "shares": 30, "avg_cost": 200, "purchase_date": "2023-01-15", "drip": True},
    {"ticker": "MSFT", "shares": 5, "avg_cost": 300},
]}, [])
check("dedupe: duplicate rows merge to one row per ticker", len(_dup20["Main"]), 2)
_aapl20 = _dup20["Main"][0]
check("dedupe: shares summed", _aapl20["shares"], 40.0)
check("dedupe: avg_cost share-weighted", _aapl20["avg_cost"], 175.0)
check("dedupe: earliest purchase date kept", _aapl20["purchase_date"], "2023-01-15")
check("dedupe: drip OR-ed", _aapl20["drip"], True)

# The restore picker counts a legacy-only backup's holdings.
check("holdings_total counts the legacy list when portfolios are empty",
      storage._holdings_total({"portfolios": {"Main": []},
                                "portfolio": [{"ticker": "X"}, {"ticker": "Y"}]}), 2)
check("holdings_total does not double-count the legacy mirror",
      storage._holdings_total({"portfolios": {"Main": [{"ticker": "X"}]},
                                "portfolio": [{"ticker": "X"}]}), 1)

# Append-only slices union-merge in the rebase (two tabs saving in the
# same window must not lose either side's entries).
_s1 = {"date": "2026-01-05", "ticker": "AAPL", "portfolio": "Main", "shares": 10.0,
       "sale_price": 150.0, "avg_cost": 100.0, "gain": 500.0, "term": "Long-term",
       "purchase_date": "2024-01-01"}
_s2 = dict(_s1, ticker="MSFT")
_s3 = dict(_s1, ticker="NKE")
check("sales union: both tabs' sales survive the rebase",
      [e["ticker"] for e in storage._merge_sales_log([_s1], [_s1, _s2], [_s1, _s3])],
      ["AAPL", "MSFT", "NKE"])
_g1 = {"date": "2026-01-05", "ticker": "AAPL", "portfolio": "Main", "price": 100.0,
       "sticker": 90.0, "signal": "HOLD", "lean": ""}
_g1b = dict(_g1, price=101.0)
_g2 = dict(_g1, ticker="MSFT")
_g3 = dict(_g1, ticker="NKE")
_mg20 = storage._merge_signal_log([_g1], [_g1, _g2], [_g1b, _g3])
check("signal union: fresh-only and caller-only rows survive",
      sorted(e["ticker"] for e in _mg20), ["AAPL", "MSFT", "NKE"])
check("signal union: the caller's update to a shared key wins",
      [e["price"] for e in _mg20 if e["ticker"] == "AAPL"], [101.0])
_h1 = [{"month": "2026-11", "income": 100.0, "goal": 1000.0, "buys": 0.0, "raises": 0.0}]
_h2 = [{"month": "2026-12", "income": 110.0, "goal": 1000.0, "buys": 0.0, "raises": 0.0}]
_h1b = [{"month": "2026-11", "income": 105.0, "goal": 1000.0, "buys": 5.0, "raises": 0.0}]
_mh20 = storage._merge_goal_history(_h1, _h1 + _h2, _h1b)
check("goal-history union: months from both sides survive",
      [e["month"] for e in _mh20], ["2026-11", "2026-12"])
check("goal-history union: the caller's changed month wins",
      [e["income"] for e in _mh20 if e["month"] == "2026-11"], [105.0])
_md20 = storage._merge_dict_slice(
    {"AAPL": {"x": 1}, "MSFT": {"x": 2}, "NKE": {"x": 3}},
    {"AAPL": {"x": 1}, "MSFT": {"x": 22}, "NKE": {"x": 33}},
    {"AAPL": {"x": 11}, "MSFT": {"x": 2}})
check("dict merge: the caller's edit wins", _md20["AAPL"], {"x": 11})
check("dict merge: an untouched key takes the fresh value", _md20["MSFT"], {"x": 22})
check("dict merge: a stale deletion loses to an external edit", _md20.get("NKE"), {"x": 33})
_rb20 = storage._rebase_onto_fresh(
    {"sales_log": [_s1], "signal_log": [], "portfolios": {"Main": []}, "watchlists": {"Main": []}},
    {"sales_log": [_s1, _s2], "signal_log": [], "portfolios": {"Main": []}, "watchlists": {"Main": []}},
    {"sales_log": [_s1, _s3], "signal_log": [], "portfolios": {"Main": []}, "watchlists": {"Main": []}})
check("rebase: sales recorded on both sides survive",
      [e["ticker"] for e in _rb20["sales_log"]], ["AAPL", "MSFT", "NKE"])

# The rebase base is per Streamlit session: tab B's load must not
# replace the base tab A's next save rebases against.
_orig_sid20 = storage._current_session_id
try:
    storage._SESSION_BASES.clear()
    storage._LAST_LOAD_BASE = None
    storage._current_session_id = lambda: "sess-A"
    storage._set_base(("t1", {"portfolios": {"A": []}}))
    storage._current_session_id = lambda: "sess-B"
    storage._set_base(("t2", {"portfolios": {"B": []}}))
    storage._current_session_id = lambda: "sess-A"
    check("per-session base: A still rebases against A's load", storage._get_base()[0], "t1")
    storage._current_session_id = lambda: "sess-B"
    check("per-session base: B rebases against B's load", storage._get_base()[0], "t2")
finally:
    storage._current_session_id = _orig_sid20
    storage._SESSION_BASES.clear()
    storage._LAST_LOAD_BASE = None

# A throttled backup is parked and flushed after the window, not dropped.
_bk_book20 = _FakeBook()
_bk_data20 = _FakeSheet()
_bk_data20.spreadsheet = _bk_book20
_bk_book20.sheets["data"] = _bk_data20
_orig_ws20 = storage._sheets_worksheet
storage._sheets_worksheet = lambda _sid, _creds: _bk_data20
try:
    storage._LAST_BACKUP_HASH = None
    storage._LAST_BACKUP_AT = 0.0
    storage._LAST_BACKUP_COUNT = 0
    storage._PENDING_BACKUP = None
    _st_a20 = {"portfolios": {"Main": [{"ticker": "AAA", "shares": 1.0, "avg_cost": 1.0}]},
               "watchlists": {"Main": []}}
    _st_b20 = {"portfolios": {"Main": [{"ticker": "BBB", "shares": 2.0, "avg_cost": 2.0}]},
               "watchlists": {"Main": []}}
    storage._maybe_backup("fake", {}, _st_a20)
    _bk_ws20 = _bk_book20.sheets.get("backups")
    check("backup flush: the first state is backed up immediately",
          len(storage._read_backups(_bk_ws20)), 1)
    storage._maybe_backup("fake", {}, _st_b20)  # inside the 15-min window
    check("backup flush: a throttled state is not yet backed up",
          len(storage._read_backups(_bk_ws20)), 1)
    check("backup flush: a throttled state is parked, not dropped",
          storage._PENDING_BACKUP is not None and storage._PENDING_BACKUP[1] == _st_b20, True)
    storage._LAST_BACKUP_AT = time.time() - storage.BACKUP_MIN_SECONDS - 1
    storage._flush_pending_backup("fake", {})
    check("backup flush: the parked state is written after the window",
          len(storage._read_backups(_bk_ws20)), 2)
    check("backup flush: pending is cleared after the flush", storage._PENDING_BACKUP, None)
finally:
    storage._sheets_worksheet = _orig_ws20
    storage._PENDING_BACKUP = None
    storage._LAST_BACKUP_HASH = None
    storage._LAST_BACKUP_AT = 0.0
    storage._LAST_BACKUP_COUNT = 0

# Scan blocks are zlib-compressed (legacy uncompressed blocks still
# read), and the throttle decision happens before any block read.
_sc_book20 = _FakeBook()
_sc_data20 = _FakeSheet()
_sc_data20.spreadsheet = _sc_book20
_sc_book20.sheets["data"] = _sc_data20
_orig_cfg20 = storage._sheets_config
_orig_ws20b = storage._sheets_worksheet
storage._sheets_config = lambda: ("fake-sheet-id", {"type": "service_account"})
storage._sheets_worksheet = lambda _sid, _creds: _sc_data20
try:
    _sws20 = storage._scan_worksheet("fake-sheet-id", {})
    _big_scan20 = {"snapshots": [{"ticker": "AAPL", "pad": "x" * 500} for _ in range(50)],
                   "errors": {}, "total": 50, "done": 50, "aborted": None}
    check("scan zlib: a compressed block writes",
          storage._write_scan_block(_sws20, _big_scan20, "2026-01-01T00:00:00+00:00"), True)
    _rd20 = storage._read_scan_blocks(_sws20)
    check("scan zlib: a compressed block round-trips", _rd20[0]["scan"] if _rd20 else None, _big_scan20)
    check("scan zlib: the payload is flagged compressed", json.loads(_sws20.rows[1][0]).get("z"), 1)
    check("scan zlib: compression keeps a big scan far under the reader cap",
          len(_sws20.rows) - 1 < 5, True)
    import base64 as _b64_20, pickle as _pk20
    _legacy_raw20 = _pk20.dumps(_big_scan20)
    _legacy_chunks20 = storage._sheets_split(
        json.dumps({"b64": _b64_20.b64encode(_legacy_raw20).decode("ascii")}))
    _sws20.append_rows(
        [[storage.SCAN_MARKER, "2026-01-02T00:00:00+00:00", str(len(_legacy_chunks20)),
          storage._scan_block_sha(_legacy_raw20)]] + [[c] for c in _legacy_chunks20],
        value_input_option="RAW")
    check("scan zlib: a legacy uncompressed block still reads",
          len(storage._read_scan_blocks(_sws20)), 2)
    storage._LAST_SCAN_HASH = "something-else"
    storage._LAST_SCAN_AT = time.time()
    _orig_rsb20 = storage._read_scan_blocks
    _rsb_calls20 = []
    storage._read_scan_blocks = lambda ws: (_rsb_calls20.append(1), _orig_rsb20(ws))[1]
    try:
        check("scan throttle: a throttled sync refuses",
              storage.sync_scan_to_sheet(dict(_big_scan20, done=49), force=False), False)
        check("scan throttle: the refusal happens before any block read", len(_rsb_calls20), 0)
    finally:
        storage._read_scan_blocks = _orig_rsb20
finally:
    storage._sheets_config = _orig_cfg20
    storage._sheets_worksheet = _orig_ws20b
    storage._LAST_SCAN_HASH = None
    storage._LAST_SCAN_AT = 0.0


# --------------------------------------------------------------------------
section("Round 21: automatic sector detection (SEC submissions SIC)")
# classify_sector: only buckets the app treats differently.
check("SIC 6798 -> REIT", df_mod.classify_sector(6798), "REIT")
check("SIC '6798' (string) -> REIT", df_mod.classify_sector("6798"), "REIT")
check("SIC 6799 + REIT name evidence -> REIT",
      df_mod.classify_sector(6799, "Acme Real Estate Investment Trust"), "REIT")
check("SIC 6799 + bare REIT word -> REIT", df_mod.classify_sector(6799, "Acme REIT, Inc."), "REIT")
check("SIC 6799 without name evidence -> None", df_mod.classify_sector(6799, "Miscellaneous Investors LLC"), None)
check("SIC 6799 with no name -> None", df_mod.classify_sector(6799), None)
check("SIC 4931 -> Utility", df_mod.classify_sector(4931), "Utility")
check("SIC 4911 -> Utility", df_mod.classify_sector(4911), "Utility")
check("SIC 4900 (range floor) -> Utility", df_mod.classify_sector(4900), "Utility")
check("SIC 4999 (range ceiling) -> Utility", df_mod.classify_sector(4999), "Utility")
check("SIC 7374 (GOOGL, software) -> None", df_mod.classify_sector(7374), None)
check("SIC 3674 (NVDA, semiconductors) -> None", df_mod.classify_sector(3674), None)
check("SIC None -> None", df_mod.classify_sector(None), None)
check("SIC garbage -> None", df_mod.classify_sector("n/a"), None)
# get_sector_info over a stubbed submissions payload (offline).
_orig_cik21 = df_mod.get_cik_for_ticker
_orig_sub21 = df_mod._fetch_submissions_for_cik
try:
    df_mod.get_cik_for_ticker = lambda t: 12345
    df_mod._fetch_submissions_for_cik = lambda cik: {
        "sic": "6798", "sicDescription": "Real Estate Investment Trusts",
        "name": "Realty Income Corp"}
    _info21 = df_mod.get_sector_info("O")
    check("get_sector_info parses SIC to int", _info21["sic"], 6798)
    check("get_sector_info keeps the SIC description", _info21["sic_description"], "Real Estate Investment Trusts")
    check("get_sector_info: O-shape payload -> REIT auto", _info21["sector_auto"], "REIT")
    df_mod._fetch_submissions_for_cik = lambda cik: {
        "sic": "4931", "sicDescription": "Electric & Other Services Combined", "name": "Duke Energy Corp"}
    check("get_sector_info: DUK-shape payload -> Utility auto",
          df_mod.get_sector_info("DUK")["sector_auto"], "Utility")
    df_mod._fetch_submissions_for_cik = lambda cik: None
    check("get_sector_info: SEC failure -> None (no auto sector)", df_mod.get_sector_info("O"), None)
    df_mod.get_cik_for_ticker = lambda t: None
    check("get_sector_info: unknown ticker -> None", df_mod.get_sector_info("ZZZZ"), None)
finally:
    df_mod.get_cik_for_ticker = _orig_cik21
    df_mod._fetch_submissions_for_cik = _orig_sub21
# valuation._sector_fields: snapshot fields, failure-safe.
_orig_gsi21 = valuation.get_sector_info
try:
    valuation.get_sector_info = lambda t, name=None: {
        "sic": 6798, "sic_description": "Real Estate Investment Trusts", "sector_auto": "REIT"}
    check("_sector_fields carries sector_auto/sic",
          valuation._sector_fields("O"),
          {"sector_auto": "REIT", "sic": 6798, "sic_description": "Real Estate Investment Trusts"})
    valuation.get_sector_info = lambda t, name=None: None
    check("_sector_fields: no info -> all None",
          valuation._sector_fields("O"),
          {"sector_auto": None, "sic": None, "sic_description": None})
    valuation.get_sector_info = None
    check("_sector_fields: stale data_fetcher (no get_sector_info) -> all None",
          valuation._sector_fields("O"),
          {"sector_auto": None, "sic": None, "sic_description": None})
finally:
    valuation.get_sector_info = _orig_gsi21
# effective_sector: manual tag wins, else auto, else None.
check("effective_sector: auto used when no manual tag",
      signals.effective_sector({"sector_auto": "REIT"}), "REIT")
check("effective_sector: manual overrides auto",
      signals.effective_sector({"sector_manual": "Utility", "sector_auto": "REIT"}), "Utility")
check("effective_sector: manual REIT overrides auto Utility",
      signals.effective_sector({"sector_manual": "REIT", "sector_auto": "Utility"}), "REIT")
check("effective_sector: neither -> None", signals.effective_sector({}), None)
check("effective_sector: blank manual falls through to auto",
      signals.effective_sector({"sector_manual": None, "sector_auto": "Utility"}), "Utility")
# The REIT cap fires on the AUTO sector alone — O with no manual tag.
_auto_reit21 = {"current_price": 58.14, "quality_score": 44.7, "sector_auto": "REIT",
                "gatekeeper": {"debt_test": {"status": "fail"}}}
_pa21 = signals.portfolio_signal(_auto_reit21, _noval19)
check("auto-REIT holding -> REVIEW/UNKNOWN (no manual tag needed)",
      (_pa21["signal"], _pa21["lean"]), ("REVIEW", "UNKNOWN"))
check("auto-REIT reason says auto-detected + Dividend tab",
      ("auto-detected" in " ".join(_pa21["reasons"])) and ("Dividend tab" in " ".join(_pa21["reasons"])), True)
check("auto-REIT display stays REVIEW (never LEAN SELL)", _ds19(_pa21), "REVIEW")
# Manual override beats the auto cap in both directions.
check("manual Utility overrides auto REIT (not capped)",
      signals.portfolio_signal(
          {"current_price": 60.0, "quality_score": 70.0, "sector_manual": "Utility",
           "sector_auto": "REIT", "gatekeeper": gk_ok}, _val19)["signal"] != "REVIEW"
      or "REIT" not in " ".join(signals.portfolio_signal(
          {"current_price": 60.0, "quality_score": 70.0, "sector_manual": "Utility",
           "sector_auto": "REIT", "gatekeeper": gk_ok}, _val19)["reasons"]), True)
check("manual REIT overrides auto Utility (capped)",
      signals.portfolio_signal(
          {"current_price": 60.0, "quality_score": 70.0, "sector_manual": "REIT",
           "sector_auto": "Utility", "gatekeeper": gk_ok}, _val19)["lean"], "UNKNOWN")
# Dividend safety tiers key off the effective sector the caller resolves:
# a 90% payout scores 0 on the standard tiers but 18 on the REIT tiers.
check("safety: 90% payout, no sector -> payout tier 0",
      screener.dividend_safety_score(0.90, None, None, None, None, None)["components"]["payout_coverage"], 0)
check("safety: 90% payout, effective REIT -> payout tier 18",
      screener.dividend_safety_score(0.90, None, None, None, None, None,
                                     sector=signals.effective_sector(_auto_reit21))["components"]["payout_coverage"], 18)
check("safety: 80% payout, effective Utility -> payout tier 18",
      screener.dividend_safety_score(0.80, None, None, None, None, None,
                                     sector=signals.effective_sector({"sector_auto": "Utility"}))["components"]["payout_coverage"], 18)


if failures:
    print(f"{len(failures)} FAILURE(S):")
    for f in failures:
        print("  -", f)
else:
    print("ALL TESTS PASSED")
print("=" * 60)
raise SystemExit(1 if failures else 0)


# --- LEAN SELL / LEAN HOLD display labels ---
from signals import display_signal as _ds
assert _ds({"signal": "REVIEW", "lean": "SELL"}) == "LEAN SELL"
assert _ds({"signal": "REVIEW", "lean": "KEEP"}) == "LEAN HOLD"
assert _ds({"signal": "REVIEW", "lean": "UNKNOWN"}) == "REVIEW"
assert _ds({"signal": "REVIEW"}) == "REVIEW"
assert _ds({"signal": "SELL", "lean": "SELL"}) == "SELL"
assert _ds({"signal": "HOLD", "lean": "KEEP"}) == "HOLD"
assert _ds({"signal": "BUY", "lean": "ADD"}) == "BUY"
print("lean display labels ok")

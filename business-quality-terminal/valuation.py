"""
valuation.py

The single place every tab gets its numbers from.

  build_snapshot(ticker)  -> everything that does NOT depend on the
      discount-rate / growth-cap settings: latest price, trailing-12-month
      (or latest annual) current EPS, historical growth, multi-year median
      P/E, Gatekeeper results, dividend-growth streak. Cached on disk, so
      a long market scan can be interrupted and resumed.
  valuation_from_snapshot(snapshot, discount_rate, max_growth_rate)
      -> Sticker Price / MOS / % undervalued / action, computed instantly
      from a snapshot, so moving a slider never triggers a refetch.
"""

from __future__ import annotations

import math
import re
import time
from datetime import date
from typing import Any, Dict, Optional, Tuple

from calculations import (
    calculate_margin_of_safety,
    calculate_sticker_price,
    estimate_growth_rate_from_eps_history,
    median_yoy_growth,
)
from data_fetcher import (
    DURATION_MAX_DAYS,
    DURATION_MIN_DAYS,
    _build_financial_history,
    _days_between,
    cache_get,
    cache_set,
    fetch_raw_companyfacts,
    get_latest_price,
    get_price_history,
    historical_median_pe,
    normalize_ticker,
)
try:  # stale-deploy guard: older data_fetcher may lack this name
    from data_fetcher import get_cik_for_ticker
except Exception:  # pragma: no cover
    get_cik_for_ticker = None  # type: ignore
try:  # stale-deploy guard: older data_fetcher may lack this name
    from data_fetcher import get_sector_info
except Exception:  # pragma: no cover
    get_sector_info = None  # type: ignore
from gatekeeper import determine_action, evaluate_business_quality

SNAPSHOT_TTL_SECONDS = 24 * 60 * 60
# Bump when the snapshot shape changes (e.g. a new score) so every cached
# snapshot rebuilds with the new code on the next render instead of serving
# stale pre-change data until its 24h TTL expires. v2: the Moat Score
# (pre-rename snapshots carry no real moat — see app.py's moat_score()).
# v3: growth_source + the cyclical median-YoY growth fallback.
# v5: dividend staleness guard + scan-error cache fix (evicts any
# poisoned "no SEC filings" fund errors cached under the full key).
SNAPSHOT_CACHE_VERSION = 16  # round 21: sector_auto / sic fields from SEC submissions (auto sector detection)
DEFAULT_MAX_GROWTH_RATE = 0.15

PERMANENT = "permanent"

# Mirror of universe.py's scan exclusion (not imported: universe pulls
# pandas). Class shares (BRK-B, BF-B) stay.
_NON_COMMON_SUFFIX = re.compile(r"-(P[A-Z]?[0-9]?|W[0-9]?|WS[0-9]?|WT[0-9]?|WTA|U[0-9]?|UN|R[0-9]?|RT|RI)$")
TRANSIENT = "transient"


DPS_STALE_DAYS = 550  # latest annual DPS older than this = stopped payer


def _dps_is_stale(latest_date_str: str, today: Optional[date] = None) -> bool:
    """True when the newest DPS on file is too old to describe a
    current payer. The series only contains years a dividend was
    declared, so a cut to zero just stops appearing — without this
    check a company that stopped paying in 2023 still shows its old
    streak and yield as current. 550 days leaves room for a fiscal
    year-end ~12 months back with the next 10-K not yet filed."""
    age = _days_between(latest_date_str, (today or date.today()).isoformat())
    return age is None or age > DPS_STALE_DAYS


def consecutive_dividend_growth_years(dividend_series: Dict[str, float],
                                      today: Optional[date] = None) -> int:
    """
    Consecutive year-over-year dividend-per-share increases, newest first.
    Stops at the first non-increase or the first gap that isn't a normal
    ~1-fiscal-year span (a missing year is never skipped over). 0 for a
    company with no (or only one year of) dividend history, and 0 when
    the latest DPS is stale (stopped payer — see _dps_is_stale).
    """
    if not dividend_series or len(dividend_series) < 2:
        return 0
    dates = sorted(dividend_series.keys(), reverse=True)
    if _dps_is_stale(dates[0], today):
        return 0
    streak = 0
    i = 0
    while i < len(dates) - 1:
        newer, older = dates[i], dates[i + 1]
        gap = _days_between(older, newer)
        if gap is None or not (DURATION_MIN_DAYS <= gap <= DURATION_MAX_DAYS):
            break
        if dividend_series[newer] > dividend_series[older]:
            streak += 1
            i += 1
        elif (i + 2 < len(dates)
              and dividend_series[older] > 2.0 * dividend_series[dates[i + 2]]
              and dividend_series[newer] > dividend_series[dates[i + 2]]
              and _days_between(dates[i + 2], older) is not None
              and DURATION_MIN_DAYS <= _days_between(dates[i + 2], older) <= DURATION_MAX_DAYS):
            # Special-dividend year: DPS spiked >2x then fell back to
            # a still-growing regular level. Skip BOTH pairs around
            # the spike — counting spike-vs-pre-spike as an increase
            # extended streaks through real cuts.
            streak += 1
            i += 2
        else:
            break
    return streak


def _regular_dps_series(dps_series: Dict[str, float]) -> Dict[str, float]:
    """Annual DPS with special-dividend years removed, so growth /
    Chowder / yield are computed on the recurring rate — the annual
    analog of the TTM path dropping special payments.

    A year is a special-spike when it dwarfs the rest of the series
    AND (for a non-latest year) the DPS fell back afterward — a spike
    that never reverts is a step-up, not a special. Thresholds mirror
    the codebase's existing special logic: >2x the median of the
    other years for a reverted spike (the streak rule), >2.5x for
    the latest year (the TTM payment rule), where no revert can be
    observed yet. The old code instead CAPPED the latest year at the
    prior median whenever it doubled, which halved the yield of a
    legitimate doubling raise (1.00 -> 2.10 read as DPS 1.00), and
    left a special year in the 5yr base untouched, which flipped
    dividend growth negative for steady raisers (base 3.00 incl. a
    special vs latest 1.61 read as -12%/yr on a true +10%/yr)."""
    dates = sorted(d for d, v in dps_series.items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool)
                   and math.isfinite(v) and v > 0)
    if len(dates) < 3:
        return {d: dps_series[d] for d in dates}
    vals = {d: float(dps_series[d]) for d in dates}

    def _median(xs):
        s = sorted(xs)
        n = len(s)
        return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0

    flagged = set()
    for i, d in enumerate(dates):
        others = [vals[o] for o in dates if o != d]
        med = _median(others)
        if med <= 0:
            continue
        if i == len(dates) - 1:
            if vals[d] > 2.5 * med:
                flagged.add(d)
        elif vals[d] > 2.0 * med and any(vals[o] < 0.7 * vals[d] for o in dates[i + 1:]):
            flagged.add(d)
    return {d: vals[d] for d in dates if d not in flagged}


def _dividend_metrics(
    dps_series: Dict[str, float],
    current_eps: Optional[float],
    current_price: Optional[float],
    fcf_history: Dict[Any, float],
    shares_history: Dict[Any, float],
    ttm_candidate: Optional[float] = None,
    ttm_candidate_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Dividend-growth metrics used ONLY by the dividend tab (Miller /
    Van Knapp layer). All values are None when the SEC data does not
    support them — callers must show "—" for None, never 0.

    - dividend_per_share: the DPS used for income — the latest annual
      SEC DPS, unless declared payments since that fiscal year-end
      imply a higher current rate (ttm_candidate, from
      data_fetcher._declared_dps_candidate), in which case the
      candidate. A new payer or a mid-year raise otherwise reads at
      the stale annual rate for up to a year (PYPL's first year read
      $0.14 against a $0.56 run rate; NVDA's raise read $0.04
      against $1.00).
    - dividend_yield: dividend_per_share / current price.
      Growth, Chowder, payout and coverage stay on the ANNUAL series:
      they are annual concepts and the candidate has no history —
      Chowder in particular must not pair a forward yield with a
      historical growth rate.
    - dividend_growth_5yr / _10yr: CAGR of DPS over ~5 / ~10 years,
      using the filing nearest the target date (within 200 days).
    - payout_ratio: ANNUAL DPS / annual EPS (Miller: <60% non-utilities,
      <70-85% utilities; the user's screener uses <65% generally). This
      stays the ratio of record for filters, safety scoring, and the
      payout-jump watch — annual concepts stay on the annual series.
    - payout_ratio_display: the DISPLAYED payout — the same forward
      (declared-candidate) DPS the card shows for income, over annual
      EPS. After the declared-DPS fix the two diverged (PYPL showed
      DPS $0.56 with a 2.6% payout computed on the stale $0.14 annual
      DPS); display surfaces use this field, labeled
      "Payout (forward DPS)".
    - chowder: yield + 5yr dividend growth (Van Knapp / Chowder rule:
      >=8% is favored as likely to deliver ~8% annualized returns).
    - years_to_10pct_yield_on_cost: years for yield-on-cost to reach
      10% at the current 5yr growth rate (Van Knapp "10 by 10").
    - fcf_dividend_coverage: free cash flow per share / DPS.
    """
    out: Dict[str, Any] = {
        "dividend_per_share": None,
        "dividend_yield": None,
        "dividend_growth_5yr": None,
        "dividend_growth_10yr": None,
        "payout_ratio": None,
        "payout_ratio_annual": None,
        "payout_ratio_display": None,
        "chowder": None,
        "years_to_10pct_yield_on_cost": None,
        "fcf_dividend_coverage": None,
    }
    if not dps_series:
        return out
    # All metrics run on the REGULAR series (special-dividend years
    # excluded — see _regular_dps_series): a special in the base year
    # or the latest year otherwise poisons growth/Chowder/yield.
    regular = _regular_dps_series(dps_series)
    dates = sorted(regular)
    if not dates:
        return out
    # Staleness is judged on the newest DECLARED year, not the newest
    # regular one: a payer whose latest year was special-inflated is
    # still a current payer.
    _declared_dates = sorted(d for d, v in dps_series.items()
                             if isinstance(v, (int, float)) and not isinstance(v, bool)
                             and math.isfinite(v))
    latest_date_str = dates[-1]
    latest_dps = regular[latest_date_str]
    if latest_dps is None or latest_dps <= 0 or _dps_is_stale(_declared_dates[-1]):
        # Stale DPS = stopped payer; every metric here would present
        # years-old payments as current yield/payout/Chowder.
        return out
    # Income DPS: declared payments after the annual series' latest
    # fiscal year-end, at a HIGHER rate than that annual DPS, are the
    # current rate (new payer / mid-year raise). The candidate is
    # ignored when it is not newer (string compare is safe on ISO
    # dates), not higher (a cut still reads at the annual rate until
    # the next 10-K), or malformed.
    income_dps = latest_dps
    if (isinstance(ttm_candidate, (int, float)) and not isinstance(ttm_candidate, bool)
            and math.isfinite(ttm_candidate) and ttm_candidate > latest_dps
            and isinstance(ttm_candidate_date, str)
            and ttm_candidate_date > latest_date_str):
        income_dps = float(ttm_candidate)
    out["dividend_per_share"] = income_dps
    latest_days = _days_between("1970-01-01", latest_date_str)
    if latest_days is None:
        return out

    _flagged = [d for d in _declared_dates if d not in regular]

    def _cagr_years_ago(years: float) -> Optional[float]:
        target = years * 365.25
        best = None
        best_diff = None
        for d in dates[:-1]:
            days = _days_between("1970-01-01", d)
            if days is None:
                continue
            elapsed = latest_days - days
            if elapsed <= 0:
                continue
            diff = abs(elapsed - target)
            if best_diff is None or diff < best_diff:
                best_diff = diff
                best = (d, elapsed)
        # Tolerance is 200 days — but when the year nearest the
        # target was excluded as a special, the nearest REGULAR year
        # sits a full year away; accept it (annualized by actual
        # elapsed time) instead of reporting no growth at all.
        _tol = 200
        for _fd in _flagged:
            _fdays = _days_between("1970-01-01", _fd)
            if _fdays is not None and abs((latest_days - _fdays) - target) <= 200:
                _tol = 550
                break
        if best is None or best_diff is None or best_diff > _tol:
            return None
        past = regular[best[0]]
        if past is None or isinstance(past, bool) or not math.isfinite(past) or past <= 0:
            return None
        actual_years = best[1] / 365.25
        if actual_years <= 0:
            return None
        _g = (latest_dps / past) ** (1.0 / actual_years) - 1.0
        return _g if math.isfinite(_g) else None

    out["dividend_growth_5yr"] = _cagr_years_ago(5)
    out["dividend_growth_10yr"] = _cagr_years_ago(10)
    def _pos_finite(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0
    if _pos_finite(current_eps):
        _p = latest_dps / current_eps
        out["payout_ratio"] = _p if math.isfinite(_p) else None
        out["payout_ratio_annual"] = out["payout_ratio"]
        # Displayed payout pairs the displayed (forward) DPS with the
        # same annual EPS — identical to payout_ratio whenever no
        # declared candidate raised the income DPS.
        _pd = income_dps / current_eps
        out["payout_ratio_display"] = _pd if math.isfinite(_pd) else None
    if _pos_finite(current_price):
        _y = income_dps / current_price
        out["dividend_yield"] = _y if math.isfinite(_y) else None
    # Chowder / 10-by-10 pair the ANNUAL yield with annual growth —
    # never the forward candidate yield (see docstring).
    _annual_yield = (latest_dps / current_price) if _pos_finite(current_price) else None
    if _annual_yield is not None and math.isfinite(_annual_yield) \
            and out["dividend_growth_5yr"] is not None:
        _ch = _annual_yield + out["dividend_growth_5yr"]
        out["chowder"] = _ch if math.isfinite(_ch) else None
        if _annual_yield >= 0.10:
            out["years_to_10pct_yield_on_cost"] = 0.0
        elif out["dividend_growth_5yr"] > 0:
            out["years_to_10pct_yield_on_cost"] = math.log(0.10 / _annual_yield) / math.log(1.0 + out["dividend_growth_5yr"])
    fcf0 = (fcf_history or {}).get(0)
    shares0 = (shares_history or {}).get(0)
    if (isinstance(fcf0, (int, float)) and not isinstance(fcf0, bool)
            and math.isfinite(fcf0)
            and isinstance(shares0, (int, float)) and not isinstance(shares0, bool)
            and math.isfinite(shares0) and shares0 > 0):
        _cov = (fcf0 / shares0) / latest_dps if latest_dps else None
        out["fcf_dividend_coverage"] = _cov if math.isfinite(_cov) else None
    return out


def _growth_estimate(eps_history, eps_by_date) -> Tuple[Optional[float], str]:
    """(growth, source) for the Sticker, source in {"cagr", "median_yoy"}.

    Standard: longest-horizon EPS CAGR. Cyclical fallback: when that
    CAGR is missing or non-positive — a peak-earnings base year poisons
    the endpoint math (an oil name measured from the 2022 spike shows
    roughly -49%/yr) — but the company is consistently profitable
    (positive EPS in each of the last three fiscal years, at least six
    years of history) and its typical year grows at least 5% (median
    YoY EPS growth >= 5%), use the median YoY growth instead.

    The fallback never changes a company the CAGR already values. It
    does not rescue distress (a recent loss year blocks it) or true
    no-growth cyclicals: OXY's live median YoY growth is +0.2%, and
    near-zero growth through the Rule #1 formula produces a garbage
    Sticker ($0.26 when this shipped without the floor), so below
    the 5% floor it still gets no Sticker — the method's correct
    answer for it.
    """
    growth = estimate_growth_rate_from_eps_history(eps_history)
    if growth is not None and growth >= 0.05:
        return growth, "cagr"
    # Barely-positive endpoint CAGR (peak base year) also blocks the
    # Sticker via the 5% floor — same cyclical shape, same fallback.
    try:
        dated = sorted((eps_by_date or {}).items())
        recent = [float(v) for _, v in dated[-3:]]
        current = (eps_history or {}).get(0)
        # Recency: last 3 FYs must be contiguous-ish and median uses
        # only the last 8 years (ancient growth must not rescue).
        _recent_years = [int(str(d)[:4]) for d, _ in dated[-3:]]
        _contiguous = (len(_recent_years) == 3 and _recent_years[-1] - _recent_years[0] <= 3
                       and _recent_years[-1] >= date.today().year - 2)
        _cutoff_year = _recent_years[-1] - 8 if _recent_years else 0
        _recent_series = {d: v for d, v in dated if int(str(d)[:4]) >= _cutoff_year}
        if (
            current is not None and current > 0
            and len(dated) >= 6 and _contiguous
            and len(recent) == 3 and all(v > 0 for v in recent)
            and recent[-1] >= recent[0] * 0.9
            and all(float(v) > 0 for _, v in dated[-8:])
        ):
            median_growth = median_yoy_growth(_recent_series)
            if median_growth is not None and median_growth >= 0.05:
                return median_growth, "median_yoy"
    except (TypeError, ValueError):
        pass
    return growth, "cagr"


def _error(ticker: str, message: str, kind: str) -> Dict[str, Any]:
    # built_at required: without it the cache-hit age check treated
    # permanent errors as expired and refetched SEC every render.
    return {"ticker": ticker, "error": message, "error_kind": kind,
            "built_at": time.time()}


def _sector_fields(ticker: str, name: Optional[str] = None) -> Dict[str, Any]:
    """Auto-detected sector fields for a snapshot: {"sector_auto",
    "sic", "sic_description"} from the SEC submissions SIC (see
    data_fetcher.get_sector_info / classify_sector). sector_auto is
    "REIT", "Utility", or None; the effective sector used by signals
    and the dividend safety score is the manual tag when set, else
    this (signals.effective_sector). Any failure — no CIK, SEC
    unreachable, stale data_fetcher — yields all-None fields: no auto
    sector, never an error, and the snapshot still builds."""
    fields: Dict[str, Any] = {"sector_auto": None, "sic": None, "sic_description": None}
    if get_sector_info is None:
        return fields
    try:
        info = get_sector_info(ticker, name=name)
    except Exception:
        return fields
    if isinstance(info, dict):
        fields["sector_auto"] = info.get("sector_auto")
        fields["sic"] = info.get("sic")
        fields["sic_description"] = info.get("sic_description")
    return fields


def _fund_snapshot(ticker: str) -> Tuple[Dict[str, Any], Optional[str]]:
    """Yahoo-only snapshot for a fund/ETF the SEC has no 10-K for: price
    and trailing-12-month distributions. No Sticker, Quality Score, or
    signal — the snapshot says so (is_fund), and every consumer must
    check it before touching stock-only fields. Returns (snapshot,
    where_to_cache) like _evaluate."""
    bundle, pstatus = get_price_history(ticker)
    if bundle is None:
        if pstatus == "empty":
            # Not cached: "empty" can be Yahoo throttling, and caching
            # it permanent-full errors the ticker everywhere for 24h.
            return _error(ticker, "No SEC filings and no Yahoo price data — check the ticker", TRANSIENT), None
        return _error(ticker, "Couldn't reach Yahoo Finance (try again shortly)", TRANSIENT), None
    ttm_dps = bundle.get("ttm_dividends")
    if not (isinstance(ttm_dps, (int, float)) and ttm_dps > 0 and ttm_dps == ttm_dps
            and abs(ttm_dps) != float("inf")):
        ttm_dps = None
    price = bundle["last_close"]
    if not (isinstance(price, (int, float)) and price > 0 and price == price
            and abs(price) != float("inf")):
        return _error(ticker, "Yahoo returned an invalid price — try again shortly", TRANSIENT), None
    return {
        "ticker": ticker,
        "built_at": time.time(),
        "name": None,
        "error": None,
        "error_kind": None,
        "is_fund": True,
        "current_price": price,
        "price_date": bundle["last_date"],
        "price_asof": time.time(),
        "current_eps": None,
        "growth_rate": None,
        "growth_source": None,
        "historical_pe": None,
        "quality_score": None,
        "moat_score": None,
        "gatekeeper": None,
        "dividend_streak": 0,
        "split_count": len(bundle["splits"]),
        "owner_earnings": None,
        "shares_history": {},
        "free_cash_flow": None,
        "net_income": None,
        "sbc": None,
        "sbc_adjusted_fcf": None,
        "interest_expense": None,
        "operating_income": None,
        "interest_coverage": None,
        "total_debt": None,
        "maintenance_capex_est": None,
        "audit_series": {},
        "splits": bundle["splits"],
        "dividend_payments": bundle.get("dividends") or [],
        "roic_dropped": {},
        "tag_used": {},
        "dividend_per_share": ttm_dps,
        "dividend_yield": (ttm_dps / price) if (ttm_dps and price) else None,
        "dividend_growth_5yr": None,
        "dividend_growth_10yr": None,
        "payout_ratio": None,
        "payout_ratio_annual": None,
        "payout_ratio_display": None,
        "eps_gap_pct": None,
        "eps_gap_flag": False,
        "sticker_eps_base": None,
        "sector_auto": None,
        "sic": None,
        "sic_description": None,
        "fund_fallback": None,
        "chowder": None,
        "years_to_10pct_yield_on_cost": None,
        "fcf_dividend_coverage": None,
        "ttm_used": False,
        "ttm_as_of": None,
        "annual_eps": None,
        "last_fy_end": None,
    }, "full"


def _evaluate(ticker: str, prune_unvaluable: bool) -> Tuple[Dict[str, Any], Optional[str]]:
    """Returns (snapshot, where_to_cache) with where_to_cache in
    {"full", "pruned", None}. Transient failures are never cached."""
    raw, status = fetch_raw_companyfacts(ticker)
    if raw is None:
        if status == "not_covered":
            if prune_unvaluable:
                # Scan mode: no Yahoo call for a ticker that can't be
                # valued anyway — the fund path is for single-ticker
                # and portfolio use, not for scanning a universe.
                # "pruned", never "full": caching this under the full
                # key would serve the error to normal lookups (SCHD's
                # fund snapshot) for the whole 24h TTL after any scan.
                return _error(ticker, "No SEC filings found (not a US 10-K filer, or ticker unknown)", PERMANENT), "pruned"
            return _fund_snapshot(ticker)
        return _error(ticker, "Couldn't reach SEC EDGAR (try again shortly)", TRANSIENT), None

    try:
        unadjusted = _build_financial_history(raw)
    except Exception:
        return _error(ticker, "Couldn't parse SEC data", TRANSIENT), None

    eps0 = unadjusted["_eps_history"]
    if not eps0:
        if prune_unvaluable:
            return _error(ticker, "No annual EPS in SEC filings", PERMANENT), "full"
        # SEC-covered but no annual EPS surface (FBTC/EZBC/RVI/JMKE/ANT
        # trusts and funds; BRK-B, whose Class A/B EPS never files as
        # annual USD/shares): the old code returned a permanent NO DATA
        # error, so these holdings contributed no price and no income
        # forever. Fall back to the Yahoo fund path — price + TTM
        # distributions, no Sticker/Quality/signal. The ticker stays
        # NO DATA only if the fund path itself fails.
        fund, where = _fund_snapshot(ticker)
        if fund.get("error"):
            return fund, where
        fund = dict(fund)
        fund["name"] = raw.get("entityName") or fund.get("name")
        fund["fund_fallback"] = "no_annual_eps"
        fund.update(_sector_fields(ticker, fund["name"]))
        return fund, where

    if prune_unvaluable:
        # Scan mode: skip the Yahoo call for companies that can't get a
        # Sticker Price anyway (loss-making, or no positive EPS growth).
        # Splits don't change the sign of EPS or of its growth. The EPS
        # check uses the trailing-12-month EPS when there is one — the
        # same base the Sticker uses — with the annual value as fallback.
        _ttm_prune = (unadjusted.get("_ttm") or {}).get("eps")
        cur = _ttm_prune if _ttm_prune is not None else eps0.get(0)
        growth0, _growth_source0 = _growth_estimate(eps0, unadjusted.get("_eps_history_by_date"))
        if cur is None or cur <= 0:
            return _error(ticker, "EPS is zero or negative", PERMANENT), "pruned"
        if growth0 is None or growth0 < 0.05:
            # Under the 5% floor there is no Sticker (see
            # valuation_from_snapshot), so scanning it is wasted work.
            # BUT prune growth is split-UNadjusted: a 2:1 split turns
            # a true 8% grower into a 0.8% CAGR. If median YoY (split-
            # robust) clears the floor, don't prune — the full
            # split-adjusted evaluation decides.
            _eps_hist = unadjusted.get("_eps_history_by_date") or {}
            _med = median_yoy_growth(_eps_hist)
            if _med is None or _med < 0.05 or len(_eps_hist) < 6:
                return _error(ticker, "No positive EPS growth history", PERMANENT), "pruned"

    bundle, pstatus = get_price_history(ticker)
    if bundle is None:
        if pstatus == "empty":
            return _error(ticker, "No price data on Yahoo (delisted, or Yahoo throttling)", TRANSIENT), None
        return _error(ticker, "Couldn't reach Yahoo Finance (try again shortly)", TRANSIENT), None

    try:
        hist = _build_financial_history(raw, bundle["splits"])
        eps = hist["_eps_history"]
        ttm = hist.get("_ttm") or {}
        ttm_eps = ttm.get("eps")
        # Sticker base is trailing-12-month EPS when the 10-Q data
        # supports it; growth, P/E, and the Big Five stay annual.
        current_eps = ttm_eps if ttm_eps is not None else eps.get(0)
        growth_rate, growth_source = _growth_estimate(eps, hist.get("_eps_history_by_date"))
        hist_pe = historical_median_pe(bundle["closes"], hist["_eps_history_by_date"])
        gatekeeper = evaluate_business_quality(hist)
        streak = consecutive_dividend_growth_years(hist["_dividends_per_share_history"])
    except Exception:
        return _error(ticker, "Couldn't compute valuation inputs", TRANSIENT), None

    _ttm_fcf = ttm.get("free_cash_flow")
    _fcf_for_div = {0: _ttm_fcf} if _ttm_fcf is not None else (hist.get("Free_Cash_Flow") or {})
    div_metrics = _dividend_metrics(
        hist.get("_dividends_per_share_history") or {},
        # Payout = annual DPS / annual EPS (Miller's ratio is an annual
        # concept); TTM EPS made it jump on one strong/weak quarter.
        eps.get(0) if eps.get(0) is not None else current_eps,
        bundle["last_close"],
        _fcf_for_div,
        hist.get("_shares_outstanding_history") or {},
        # Forward DPS from declared payments since the last fiscal
        # year-end (new payer / mid-year raise) — income/yield only.
        ttm_candidate=bundle.get("dps_candidate"),
        ttm_candidate_date=bundle.get("dps_candidate_date"),
    )
    snapshot = {
        "ticker": ticker,
        "built_at": time.time(),
        "name": raw.get("entityName"),
        "error": None,
        "error_kind": None,
        "current_price": bundle["last_close"],
        "price_date": bundle["last_date"],
        "price_asof": time.time(),
        "current_eps": current_eps,
        "growth_rate": growth_rate,
        "growth_source": growth_source,
        "historical_pe": hist_pe,
        # Quality Score is the renamed 80/10/10 Big Five + Debt + CapEx
        # score; Moat Score is the separate competitive-moat footprint.
        # Old gatekeeper dicts (pre-rename) carry only "moat_score" and
        # it WAS the quality score — map it, and leave moat None rather
        # than reading the old value as a moat score.
        "quality_score": gatekeeper.get("quality_score", gatekeeper.get("moat_score")),
        "moat_score": gatekeeper.get("moat_score") if "quality_score" in gatekeeper else None,
        "gatekeeper": gatekeeper,
        "dividend_streak": streak,
        "split_count": len(bundle["splits"]),
        # Trailing-12-month inputs (missing from older cached snapshots —
        # callers must use .get() with a fallback): ttm_used says the
        # Sticker base is TTM, annual_eps is the last fiscal-year EPS
        # for comparison, last_fy_end is the latest 10-K fiscal year-end.
        "ttm_used": bool(ttm.get("used")),
        "ttm_as_of": ttm.get("as_of"),
        "annual_eps": ttm.get("annual_eps"),
        # EPS-base gap: when the TTM EPS the Sticker is built on
        # deviates >35% from the latest annual EPS, a one-off gain or
        # loss in the TTM window flows straight into the Sticker
        # (GOOGL's Q2-2026 ~$77B investment gain: TTM $19.15 vs annual
        # $10.81, +77%). The card discloses the gap and the base used;
        # the Sticker itself is unchanged.
        "eps_gap_pct": (
            (current_eps - ttm["annual_eps"]) / ttm["annual_eps"]
            if current_eps is not None and ttm.get("annual_eps")
            and isinstance(ttm.get("annual_eps"), (int, float))
            and not isinstance(ttm.get("annual_eps"), bool)
            and math.isfinite(ttm["annual_eps"]) and ttm["annual_eps"] > 0
            and isinstance(current_eps, (int, float)) and math.isfinite(current_eps)
            else None
        ),
        "eps_gap_flag": bool(
            current_eps is not None and ttm.get("annual_eps")
            and isinstance(ttm.get("annual_eps"), (int, float))
            and not isinstance(ttm.get("annual_eps"), bool)
            and math.isfinite(ttm["annual_eps"]) and ttm["annual_eps"] > 0
            and isinstance(current_eps, (int, float)) and math.isfinite(current_eps)
            and abs((current_eps - ttm["annual_eps"]) / ttm["annual_eps"]) > 0.35
        ),
        "sticker_eps_base": "TTM" if ttm.get("used") else "annual",
        # Auto-detected sector from the SEC submissions SIC, cached
        # with the snapshot. Effective sector = manual tag if set,
        # else this (signals.effective_sector).
        **_sector_fields(ticker, raw.get("entityName")),
        "last_fy_end": hist.get("_last_fy_end"),
        # Extra numbers for the ticker card (missing from older cached
        # snapshots — callers must use .get() with a fallback):
        "owner_earnings": ttm.get("owner_earnings") if ttm.get("owner_earnings") is not None else (hist.get("_owner_earnings_history") or {}).get(0),
        "shares_history": hist.get("_shares_outstanding_history") or {},
        # Display-only accuracy numbers (audit table, SBC, interest
        # coverage, total debt, split list). Missing from older cached
        # snapshots; callers must use .get() with a fallback.
        "free_cash_flow": ttm.get("free_cash_flow") if ttm.get("free_cash_flow") is not None else (hist.get("Free_Cash_Flow") or {}).get(0),
        "net_income": (hist.get("Net_Income") or {}).get(0),
        "sbc": (hist.get("Share_Based_Compensation") or {}).get(0),
        "sbc_adjusted_fcf": (hist.get("SBC_Adjusted_FCF") or {}).get(0),
        "interest_expense": (hist.get("Interest_Expense") or {}).get(0),
        "operating_income": (hist.get("Operating_Income") or {}).get(0),
        "interest_coverage": (hist.get("_interest_coverage_history") or {}).get(0),
        "total_debt": (hist.get("Total_Debt") or {}).get(0),
        "maintenance_capex_est": (hist.get("_maintenance_capex_history") or {}).get(0),
        "audit_series": hist.get("_audit_series") or {},
        "splits": bundle["splits"],
        "dividend_payments": bundle.get("dividends") or [],
        # ROIC dropouts and SEC tags used — missing from older cached
        # snapshots, so callers must use .get() with a fallback.
        "roic_dropped": hist.get("_roic_dropped") or {},
        "tag_used": hist.get("_tag_used") or {},
        # Dividend-growth metrics — dividend tab only (Miller / Van Knapp).
        # Missing from older cached snapshots; callers must use .get().
        **div_metrics,
    }
    return snapshot, "full"


def _refresh_price_if_stale(snapshot: Dict[str, Any], key: str, price_max_age: float) -> Dict[str, Any]:
    if snapshot.get("error"):
        return snapshot
    if time.time() - snapshot.get("price_asof", 0) <= price_max_age:
        return snapshot
    latest = get_latest_price(snapshot["ticker"])
    if latest is None:
        return snapshot  # keep the older price rather than fail
    refreshed = dict(snapshot)
    refreshed["current_price"], refreshed["price_date"] = latest
    refreshed["price_asof"] = time.time()
    # Yield-derived fields were computed at the build-time price;
    # fundamentals live 24h while price refreshes hourly, so recompute
    # them at the new price or the card shows a stale yield.
    dps = refreshed.get("dividend_per_share")
    price = refreshed["current_price"]
    if not (isinstance(price, (int, float)) and price > 0 and price == price):
        return snapshot
    if not dps:
        refreshed["dividend_yield"] = None
        refreshed["chowder"] = None
        refreshed["years_to_10pct_yield_on_cost"] = None
    if dps and price and price > 0:
        refreshed["dividend_yield"] = dps / price
        growth5 = refreshed.get("dividend_growth_5yr")
        if growth5 is not None:
            refreshed["chowder"] = refreshed["dividend_yield"] + growth5
            if refreshed["dividend_yield"] >= 0.10:
                refreshed["years_to_10pct_yield_on_cost"] = 0.0
            elif growth5 > 0:
                refreshed["years_to_10pct_yield_on_cost"] = (
                    math.log(0.10 / refreshed["dividend_yield"]) / math.log(1.0 + growth5))
            else:
                refreshed["years_to_10pct_yield_on_cost"] = None
    cache_set(key, refreshed)
    return refreshed


def _is_no_dash_non_common(ticker: str) -> bool:
    """No-dash warrant/unit/right tickers (4+ chars ending W/U/R, e.g. a
    SPAC warrant ABCDW): blocked only when stripping the suffix
    yields a ticker with the SAME CIK in the SEC map — the warrant
    shares the common issuer's filings, so common EPS against the
    warrant price would fabricate a valuation. Legit tickers ending
    W/U (no same-CIK base) pass; unknown map = pass (no false block
    on an SEC outage)."""
    if (len(ticker) < 4 or ticker[-1] not in ("W", "U", "R") or "-" in ticker
            or get_cik_for_ticker is None):
        return False
    try:
        cik = get_cik_for_ticker(ticker)
        base_cik = get_cik_for_ticker(ticker[:-1])
    except Exception:
        return False
    return cik is not None and base_cik is not None and cik == base_cik


def build_snapshot(
    ticker: str, price_max_age: float = 3600, prune_unvaluable: bool = False
) -> Dict[str, Any]:
    """
    Fundamentals are cached for 24h; the price is re-fetched when older than
    `price_max_age` seconds (cheap call). Never raises. On failure returns
    {"ticker", "error", "error_kind"} -- error_kind "transient" means worth
    retrying, "permanent" means the company can't be valued.
    """
    ticker = normalize_ticker(ticker)
    if not ticker:
        return _error("", "Empty ticker", PERMANENT)
    if _is_no_dash_non_common(ticker) or _NON_COMMON_SUFFIX.search(ticker):
        # Preferred/warrant/unit/right sharing the common CIK: valuing
        # common EPS against a ~$25 preferred price fabricates a BUY.
        # Same shapes universe.py excludes from scans; block lookup too.
        return _error(ticker,
                      "Non-common security (preferred/warrant/unit/right) — "
                      "not valued against common-stock fundamentals",
                      PERMANENT)
    full_key = f"snapshot:v{SNAPSHOT_CACHE_VERSION}:{ticker}"
    pruned_key = f"snapshot_pruned:v{SNAPSHOT_CACHE_VERSION}:{ticker}"

    hit = None
    try:
        hit = cache_get(full_key, SNAPSHOT_TTL_SECONDS)
        if hit is not None and not isinstance(hit, dict):
            hit = None
        if hit is not None:
            # Fundamentals expire on built_at, not cache-write time:
            # price refresh rewrites the snapshot and restamped the
            # cache TTL, so viewed-daily tickers never rebuilt.
            built_at = hit.get("built_at") or 0
            if time.time() - built_at <= SNAPSHOT_TTL_SECONDS:
                return _refresh_price_if_stale(hit, full_key, price_max_age)
            if (not hit.get("error")
                    and time.time() - built_at <= 7 * SNAPSHOT_TTL_SECONDS
                    and time.time() - (hit.get("_stale_attempt_at") or 0) < 3600):
                # Recently failed to rebuild: serve stale without
                # hammering SEC/Yahoo on every render.
                return _refresh_price_if_stale(hit, full_key, price_max_age)
        if prune_unvaluable:
            pruned = cache_get(pruned_key, SNAPSHOT_TTL_SECONDS)
            if isinstance(pruned, dict):
                return pruned

        snapshot, store_as = _evaluate(ticker, prune_unvaluable)
        if store_as == "full":
            cache_set(full_key, snapshot)
        elif store_as == "pruned":
            cache_set(pruned_key, snapshot)
        if (snapshot.get("error") and snapshot.get("error_kind") == TRANSIENT
                and hit is not None and not hit.get("error")
                and time.time() - (hit.get("built_at") or 0) <= 7 * SNAPSHOT_TTL_SECONDS):
            # Expired-but-good beats fresh error: serve yesterday's
            # fundamentals (price-refreshed) through an EDGAR hiccup
            # instead of flipping holdings to NO DATA. Stamp the
            # attempt so renders don't re-evaluate for an hour.
            stale = dict(hit)
            stale["_stale_attempt_at"] = time.time()
            cache_set(full_key, stale)
            return _refresh_price_if_stale(stale, full_key, price_max_age)
        return snapshot
    except Exception:
        if isinstance(hit, dict) and not hit.get("error"):
            return hit
        return _error(ticker, "Unexpected error while fetching data", TRANSIENT)


def valuation_from_snapshot(
    snapshot: Dict[str, Any],
    discount_rate: float = 0.15,
    max_growth_rate: float = DEFAULT_MAX_GROWTH_RATE,
) -> Dict[str, Any]:
    """
    Sticker/MOS from a snapshot. The growth rate fed to the Sticker Price is
    min(historical EPS CAGR, max_growth_rate): extrapolating a 40% EPS CAGR
    ten years out produces absurd Sticker Prices, and in a market-wide scan
    those outliers would crowd the top of the "most undervalued" list.
    """
    out: Dict[str, Any] = {
        "sticker_price": None,
        "margin_of_safety_price": None,
        "undervalued_pct": None,
        "growth_used": None,
        "action": None,
        "note": None,
    }
    if snapshot.get("is_fund"):
        # Funds never get a Sticker, and determine_action's conservative
        # fallback (OVERPRICED_AVOID when inputs are missing) would be a
        # false "avoid" — so no action at all.
        out["note"] = "Fund — no Sticker Price (not a 10-K filer)"
        return out
    price = snapshot.get("current_price")
    eps = snapshot.get("current_eps")
    growth = snapshot.get("growth_rate")
    pe = snapshot.get("historical_pe")

    def _finite(v):
        return (v is not None and isinstance(v, (int, float))
                and not isinstance(v, bool) and math.isfinite(v))

    if not _finite(eps) or eps <= 0:
        out["note"] = "EPS is zero or negative, so no Sticker Price"
    elif not _finite(growth):
        out["note"] = "Not enough EPS history to estimate growth"
    elif growth <= 0:
        out["note"] = "EPS hasn't been growing, so no Sticker Price"
    elif growth < 0.05:
        # The 5% floor the median-YoY fallback already had, applied to
        # the CAGR path too: near-zero growth through the formula
        # (exit P/E = 2x growth%) produces a garbage Sticker — EPS
        # $1.60 -> $1.61 over a decade priced at $0.05 with an
        # OVERPRICED_AVOID verdict. Under 5% growth the method's
        # answer is no Sticker, not a false avoid.
        out["note"] = "EPS growth under 5%/yr — too slow for a Rule #1 Sticker Price"
    elif not _finite(pe):
        out["note"] = "No historical P/E (couldn't pair past EPS with past prices)"
    else:
        used = min(growth, max_growth_rate)
        sticker = calculate_sticker_price(eps, used, pe, discount_rate)
        if sticker is None:
            out["note"] = "Sticker Price couldn't be computed"
        else:
            out["growth_used"] = used
            out["sticker_price"] = sticker
            out["margin_of_safety_price"] = calculate_margin_of_safety(sticker)
            if _finite(price) and price > 0 and sticker > 0:
                out["undervalued_pct"] = (sticker - price) / sticker * 100.0

    if out["sticker_price"] is not None and not _finite(price):
        out["note"] = "No current price, so no buy/hold/avoid call"
    out["action"] = determine_action(price, out["sticker_price"], out["margin_of_safety_price"])
    return out

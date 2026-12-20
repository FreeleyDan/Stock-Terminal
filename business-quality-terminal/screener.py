"""
screener.py

Market scanner. Two separate steps so that nothing is ever refetched just
because a slider moved:

  scan_snapshots(tickers)   -- fetch a snapshot for every ticker (threaded,
      SEC-throttled, disk-cached so an interrupted scan resumes where it
      stopped).
  rank_snapshots(snapshots, ...) -- instant: apply discount rate, growth
      cap and filters, sort by how far below Sticker Price each trades.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional

from gatekeeper import BIG_FIVE_METRICS
from valuation import TRANSIENT, build_snapshot, valuation_from_snapshot

try:
    from signals import quality_score
except ImportError:  # deployed signals.py can lag the repo behind screener.py
    def quality_score(snapshot: Dict[str, Any]) -> float:
        """
        Local copy of signals.quality_score, used only when the deployed
        signals.py predates it — so a stale deploy can never break the
        scanner. Same fallback rule: "quality_score" when present, else
        the pre-rename "moat_score" (which WAS the quality score).
        """
        q = snapshot.get("quality_score") if "quality_score" in snapshot else snapshot.get("moat_score")
        return q if isinstance(q, (int, float)) and q == q and abs(q) != float("inf") else 0.0


def dividend_safety_score(
    payout_ratio: Optional[float],
    fcf_dividend_coverage: Optional[float],
    debt_ratio: Optional[float],
    dividend_streak: Optional[int],
    dividend_growth_5yr: Optional[float],
    big_five_passes: Optional[int],
    sector: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Stock Terminal Dividend Safety Score — our own score, NOT Simply
    Safe Dividends' score. Transparent, backward-looking only, built
    from SEC/Yahoo data the app already collects.

    Components (100 total):
    - Payout & coverage, 25: payout tier and FCF-cover tier, limited by
      the weaker of the two (a great payout with weak FCF cover is not
      safe, and vice versa). If only one is known, that one stands.
    - Balance sheet, 20: long-term debt / owner earnings.
    - Dividend history, 20: consecutive years of dividend increases.
    - Dividend growth, 20: 5-year dividend growth rate.
    - Earnings/FCF quality, 15: Big Five passes at the 10% hurdle.

    Missing data scores 0 for that component and is listed in
    "missing" — unknown is never treated as safe. Bands: 80-100 Very
    Safe, 60-79 Safe, 40-59 Borderline, 20-39 Unsafe, 0-19 Very Unsafe.
    Utilities/REITs legitimately pay out more, so a high payout alone
    will score them lower — that is a known limit, not a data error.
    """
    def _finite(v):
        return v if (isinstance(v, (int, float)) and not isinstance(v, bool)
                     and v == v and abs(v) != float("inf")) else None
    payout_ratio = _finite(payout_ratio)
    fcf_dividend_coverage = _finite(fcf_dividend_coverage)
    debt_ratio = _finite(debt_ratio)
    dividend_streak = _finite(dividend_streak)
    dividend_growth_5yr = _finite(dividend_growth_5yr)
    big_five_passes = _finite(big_five_passes)

    def _payout_tier(p: Optional[float]) -> Optional[int]:
        if p is None or p != p or p < 0:
            # Negative payout (manual-entry typo / signed value) is
            # missing data, not a perfect payout.
            return None
        # Sector-aware payout tiers. `sector` is the EFFECTIVE sector
        # the caller resolved (manual tag when set, else the
        # auto-detected sector from the SEC SIC). Utilities legitimately pay out more
        # (Miller: up to 70-85%); REITs pay out most of FFO, so an EPS
        # payout looks high even when the FFO payout is fine — REIT
        # tiers are therefore looser and carry a caution in the UI.
        if sector == "Utility":
            if p <= 0.70:
                return 25
            if p <= 0.85:
                return 18
            if p <= 0.90:
                return 8
            return 0
        if sector == "REIT":
            if p <= 0.85:
                return 25
            if p <= 0.95:
                return 18
            if p <= 1.10:
                return 8
            return 0
        if p <= 0.50:
            return 25
        if p <= 0.65:
            return 18
        if p <= 0.80:
            return 8
        return 0

    def _fcf_tier(c: Optional[float]) -> Optional[int]:
        if c is None or c != c:
            return None
        if c >= 1.5:
            return 25
        if c >= 1.0:
            return 18
        if c >= 0.5:
            return 8
        return 0

    missing: List[str] = []
    payout_tier = _payout_tier(payout_ratio)
    fcf_tier = _fcf_tier(fcf_dividend_coverage)
    if payout_tier is None and fcf_tier is None:
        payout_component = 0
        missing.append("payout / FCF coverage")
    elif payout_tier is None:
        payout_component = fcf_tier  # type: ignore[assignment]
        missing.append("payout ratio")
    elif fcf_tier is None:
        payout_component = payout_tier
        missing.append("FCF coverage")
    else:
        payout_component = min(payout_tier, fcf_tier)

    if debt_ratio is None or debt_ratio != debt_ratio or debt_ratio < 0:
        balance_component = 0
        missing.append("debt ratio")
    elif debt_ratio <= 1.0:
        balance_component = 20
    elif debt_ratio <= 2.0:
        balance_component = 15
    elif debt_ratio <= 3.0:
        balance_component = 10
    else:
        balance_component = 0

    if dividend_streak is None:
        history_component = 0
        missing.append("dividend streak")
    elif dividend_streak >= 25:
        history_component = 20
    elif dividend_streak >= 15:
        history_component = 17
    elif dividend_streak >= 10:
        history_component = 14
    elif dividend_streak >= 5:
        history_component = 10
    elif dividend_streak >= 1:
        history_component = 5
    else:
        history_component = 0

    if dividend_growth_5yr is None or dividend_growth_5yr != dividend_growth_5yr:
        growth_component = 0
        missing.append("5yr dividend growth")
    elif dividend_growth_5yr >= 0.08:
        growth_component = 20
    elif dividend_growth_5yr >= 0.04:
        growth_component = 14
    elif dividend_growth_5yr >= 0:
        growth_component = 7
    else:
        growth_component = 0

    if big_five_passes is None:
        quality_component = 0
        missing.append("Big Five passes")
    elif big_five_passes >= 4:
        quality_component = 15
    elif big_five_passes == 3:
        quality_component = 10
    elif big_five_passes == 2:
        quality_component = 5
    else:
        quality_component = 0

    total = payout_component + balance_component + history_component + growth_component + quality_component
    if total >= 80:
        band = "Very Safe"
    elif total >= 60:
        band = "Safe"
    elif total >= 40:
        band = "Borderline"
    elif total >= 20:
        band = "Unsafe"
    else:
        band = "Very Unsafe"
    return {
        "score": total,
        "band": band,
        "sector": sector,
        "components": {
            "payout_coverage": payout_component,
            "balance_sheet": balance_component,
            "dividend_history": history_component,
            "dividend_growth": growth_component,
            "earnings_quality": quality_component,
        },
        "missing": missing,
    }


def big_five_pass_count(snapshot: Dict[str, Any], hurdle: float) -> int:
    """How many of the Big Five pass at `hurdle`, using stored CAGRs.

    For each metric, take the longest horizon with a CAGR (10yr, then
    5yr, 3yr, 1yr) and count it as a pass if that CAGR is above the
    hurdle. This reuses the CAGRs already in the snapshot's gatekeeper
    result, so stepping the hurdle down does not require a refetch.
    """
    big_five = (snapshot.get("gatekeeper") or {}).get("big_five") or {}
    passes = 0
    for metric in BIG_FIVE_METRICS:
        horizons = big_five.get(metric) or {}
        for h in (10, 5, 3, 1):
            entry = horizons.get(h) or horizons.get(str(h)) or {}
            cagr = entry.get("cagr")
            if (not isinstance(cagr, (int, float)) or isinstance(cagr, bool)
                    or cagr != cagr or abs(cagr) == float("inf")):
                continue
            if cagr > hurdle + 1e-9:  # strict >, float-safe (gatekeeper parity)
                passes += 1
            break
    return passes

SCAN_WORKERS = 4
SCAN_PRICE_MAX_AGE_SECONDS = 24 * 60 * 60  # a scan uses prices up to a day old
MAX_CONSECUTIVE_TRANSIENT_FAILURES = 8
TRANSIENT_RETRY_DELAY_SECONDS = 2.0


def scan_snapshots(
    tickers: List[str],
    workers: int = SCAN_WORKERS,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    max_consecutive_transient: int = MAX_CONSECUTIVE_TRANSIENT_FAILURES,
    retry_delay: float = TRANSIENT_RETRY_DELAY_SECONDS,
    partial_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Returns {"snapshots": [valid snapshots], "errors": {ticker: message},
             "total": n, "done": n, "aborted": None | str}.

    If SEC or Yahoo starts failing in a row (throttling), the scan stops
    early with `aborted` set instead of hammering them; re-run later and it
    resumes, because finished tickers are already cached. Never raises
    (except KeyboardInterrupt/Streamlit rerun, which stop the pool cleanly).

    Partial saving: every 25 tickers (and at the end of an aborted run),
    `partial_callback` is called with a partial result dict whose
    "aborted" field says it is partial. The app saves that to disk, so
    closing the browser mid-scan no longer loses the ranked table —
    the next session loads the partial scan and Scan resumes it from
    the per-ticker cache.
    """
    from data_fetcher import normalize_ticker as _norm
    unique = list(dict.fromkeys(_norm(t) for t in tickers if isinstance(t, str) and t.strip()))
    unique = [t for t in unique if t]
    total = len(unique)
    snapshots: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}
    stop = threading.Event()

    def task(ticker: str):
        if stop.is_set():
            return ticker, None
        snap = build_snapshot(ticker, price_max_age=SCAN_PRICE_MAX_AGE_SECONDS, prune_unvaluable=True)
        if snap.get("error") and snap.get("error_kind") == TRANSIENT and not stop.is_set():
            time.sleep(retry_delay)
            snap = build_snapshot(ticker, price_max_age=SCAN_PRICE_MAX_AGE_SECONDS, prune_unvaluable=True)
        return ticker, snap

    done = 0
    consecutive_transient = 0
    _recent_transient: List[bool] = []
    aborted: Optional[str] = None
    executor = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        futures = [executor.submit(task, t) for t in unique]
        for future in as_completed(futures):
            ticker, snap = future.result()
            if snap is None:  # skipped after an abort
                continue
            done += 1
            if snap.get("error"):
                errors[ticker] = snap["error"]
                if snap.get("error_kind") == TRANSIENT:
                    consecutive_transient += 1
                    _recent_transient.append(True)
                else:
                    consecutive_transient = 0
                    _recent_transient.append(False)
            else:
                snapshots.append(snap)
                consecutive_transient = 0
                _recent_transient.append(False)
            _recent_transient = _recent_transient[-40:]

            if progress_callback is not None:
                try:
                    progress_callback(done, total, ticker)
                except Exception:
                    pass

            if partial_callback is not None and done % 25 == 0:
                try:
                    partial_callback(
                        {
                            "snapshots": list(snapshots),
                            "errors": dict(errors),
                            "total": total,
                            "done": done,
                            "aborted": "Partial scan — saved as it goes. Click Scan again to resume/complete it.",
                        }
                    )
                except Exception:
                    pass

            if (consecutive_transient >= max_consecutive_transient
                    or (len(_recent_transient) >= 40 and sum(_recent_transient[-40:]) >= 24)) and aborted is None:
                aborted = (
                    f"Stopped after {consecutive_transient} failures in a row \u2014 SEC or Yahoo "
                    "looks like it's throttling. Wait a few minutes and click Scan again; "
                    "finished tickers are cached, so it resumes where it left off."
                )
                stop.set()
                executor.shutdown(wait=False, cancel_futures=True)
                if partial_callback is not None:
                    try:
                        partial_callback({"snapshots": list(snapshots), "errors": dict(errors),
                                          "total": total, "done": done, "aborted": aborted})
                    except Exception:
                        pass
                break
    finally:
        # Also runs when Streamlit interrupts the script mid-scan: don't
        # leave thousands of queued fetches running in the background.
        stop.set()
        executor.shutdown(wait=False, cancel_futures=True)

    return {"snapshots": snapshots, "errors": errors, "total": total, "done": done, "aborted": aborted}


def rank_snapshots(
    snapshots: List[Dict[str, Any]],
    discount_rate: float = 0.15,
    max_growth_rate: float = 0.15,
    min_dividend_years: int = 0,
    min_moat_score: float = 0.0,
    top_n: int = 25,
    min_big_five_passes: int = 0,
    big_five_hurdle: Optional[float] = None,
    include_overvalued: bool = False,
) -> Dict[str, Any]:
    """Most undervalued first, i.e. largest (Sticker - Price) / Sticker.

    Quality filters (dividend streak, quality, Big Five passes) are applied
    BEFORE sorting by price, so a cheap weak business cannot outrank a
    wonderful one on price alone. When `big_five_hurdle` is given, a row
    must pass at least `min_big_five_passes` of the Big Five at that
    hurdle; when it is None, no Big Five filter is applied.
    """
    valued = 0
    rows: List[Dict[str, Any]] = []
    for snap in snapshots:
        if not isinstance(snap, dict) or not snap.get("ticker") or snap.get("current_price") is None:
            continue  # malformed cached snapshot must not kill the tab
        try:
            val = valuation_from_snapshot(snap, discount_rate, max_growth_rate)
        except Exception:
            continue
        if val["sticker_price"] is None or val["undervalued_pct"] is None:
            continue
        valued += 1
        if val["undervalued_pct"] <= 0 and not include_overvalued:
            # At/above Sticker is not undervalued; counting it as a
            # match suppressed the hurdle step-down and SCHD fallback
            # and listed overvalued names as the result. The dividend
            # tab passes include_overvalued: growers above Sticker are
            # still growers.
            continue
        _streak = snap.get("dividend_streak") or 0
        if _streak != _streak or _streak < min_dividend_years:
            continue
        if quality_score(snap) < min_moat_score:
            continue
        passes = big_five_pass_count(snap, big_five_hurdle) if big_five_hurdle is not None else big_five_pass_count(snap, 0.10)
        if big_five_hurdle is not None and passes < min_big_five_passes:
            continue
        rows.append(
            {
                "ticker": snap["ticker"],
                "name": snap.get("name"),
                "current_price": snap["current_price"],
                "sticker_price": val["sticker_price"],
                "margin_of_safety_price": val["margin_of_safety_price"],
                "undervalued_pct": val["undervalued_pct"],
                "growth_used": val["growth_used"],
                "growth_source": snap.get("growth_source"),
                "quality_score": quality_score(snap),
                # Pre-rename snapshots carry only "moat_score" (which WAS
                # quality) — show no Moat Score for those rather than the
                # wrong number; the quality value is in "quality_score".
                "moat_score": snap.get("moat_score") if "quality_score" in snap else None,
                "action": val["action"],
                "dividend_streak": snap.get("dividend_streak", 0),
                "big_five_passes": passes,
                # Dividend-growth metrics (dividend tab only; None for
                # older cached snapshots — the tab shows "—" for those).
                "dividend_per_share": snap.get("dividend_per_share"),
                "dividend_yield": snap.get("dividend_yield"),
                "dividend_growth_5yr": snap.get("dividend_growth_5yr"),
                "dividend_growth_10yr": snap.get("dividend_growth_10yr"),
                "payout_ratio": snap.get("payout_ratio"),
                "payout_ratio_display": snap.get("payout_ratio_display"),
                "chowder": snap.get("chowder"),
                "years_to_10pct_yield_on_cost": snap.get("years_to_10pct_yield_on_cost"),
                "fcf_dividend_coverage": snap.get("fcf_dividend_coverage"),
            }
        )
    rows.sort(key=lambda r: r["undervalued_pct"], reverse=True)
    return {"top_results": rows[:top_n], "matched_count": len(rows), "valued_count": valued}


def stepped_rank_snapshots(
    snapshots: List[Dict[str, Any]],
    discount_rate: float = 0.15,
    max_growth_rate: float = 0.15,
    min_dividend_years: int = 0,
    min_moat_score: float = 0.0,
    top_n: int = 25,
    min_big_five_passes: int = 4,
    start_hurdle: float = 0.10,
    floor_hurdle: float = 0.05,
    include_overvalued: bool = False,
) -> Dict[str, Any]:
    """Rank with the Rule #1 hurdle stepped down 1% at a time if empty.

    Starts at `start_hurdle` (10% by default). If no stock passes
    `min_big_five_passes` of the Big Five at that hurdle (plus the other
    filters), the hurdle drops exactly 1 percentage point and the ranking
    is retried, down to `floor_hurdle`. If nothing passes even at the
    floor, the result carries `schd_fallback=True`: per the user's locked
    rule, SCHD is the fallback for an empty / disqualified list. SCHD
    itself is an ETF, not a 10-K filer, so it is never given a fake
    Sticker Price here — the fallback is a message, not a row.
    """
    hurdle = start_hurdle
    last_ranked: Dict[str, Any] = {"top_results": [], "matched_count": 0, "valued_count": 0}
    while hurdle >= floor_hurdle - 1e-9:
        hurdle = round(hurdle, 2)
        ranked = rank_snapshots(
            snapshots,
            discount_rate,
            max_growth_rate,
            min_dividend_years,
            min_moat_score,
            top_n,
            min_big_five_passes=min_big_five_passes,
            big_five_hurdle=hurdle,
            include_overvalued=include_overvalued,
        )
        last_ranked = ranked
        if ranked["matched_count"] > 0:
            return {
                "ranked": ranked,
                "hurdle_used": hurdle,
                "stepped_down": hurdle < start_hurdle,
                "schd_fallback": False,
            }
        hurdle -= 0.01
    return {
        "ranked": last_ranked,
        "hurdle_used": None,
        "stepped_down": True,
        "schd_fallback": True,
    }

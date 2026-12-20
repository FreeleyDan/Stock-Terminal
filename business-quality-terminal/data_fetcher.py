"""
data_fetcher.py

Pulls annual financial-statement history from SEC EDGAR's free XBRL
"companyfacts" API (data.sec.gov) -- NOT yfinance, because Yahoo's free
statement feed only exposes ~4 years of annual history. yfinance is used
ONLY for price history (current price, split history, and the historical
prices needed to compute a multi-year P/E), since EDGAR has no market data.

EDGAR pitfalls handled on purpose:
  - SEC requires a descriptive User-Agent (app name + real contact email)
    on every request, and asks for <= 10 requests/second (throttled here).
  - XBRL facts live under different unit keys ("USD", "USD/shares",
    "shares") -- mapped per field, never just "USD".
  - Tags can live under different taxonomy namespaces (us-gaap, dei, ...).
  - Only 10-K / 10-K/A facts for annual history; duration facts only
    ~300-400 day spans. 10-Q / 10-Q/A facts (~50-140 day spans) feed
    trailing-12-month values only — the Sticker base, never the Big Five.
  - Restatements: the most recently *filed* value for a period wins.
  - Fiscal year-ends are matched to years_ago (0/1/3/5/10) by nearest date
    within a tolerance window, not by column position.
  - EDGAR has no "Invested Capital" tag -- derived as Equity + Debt - Cash.
  - STOCK SPLITS: per-share figures (EPS, dividends/share) and share counts
    are reported as originally filed, so they are NOT comparable across a
    split. They are adjusted here using each fact's *filed* date and the
    split history from yfinance.

Caching: a small TTL pickle cache on disk (survives restarts, so a long
multi-hour scan can resume). Failed lookups (None) are never cached.
"""

from __future__ import annotations

import functools
import hashlib
import os
import pickle
import shutil
import statistics
import threading
import time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

SEC_USER_AGENT = "BusinessQualityTerminal Jakob Freele jakobfreele@gmail.com"

SEC_HEADERS = {
    "User-Agent": SEC_USER_AGENT,
    "Accept-Encoding": "gzip, deflate",
    "Host": "data.sec.gov",
}
SEC_TICKER_HEADERS = {
    "User-Agent": SEC_USER_AGENT,
    "Accept-Encoding": "gzip, deflate",
}

TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"

VALID_FORMS = {"10-K", "10-K/A"}
DURATION_MIN_DAYS = 320
DURATION_MAX_DAYS = 390

# Quarterly facts (10-Q / 10-Q/A) are used ONLY for trailing-12-month
# values — the Sticker base. A quarter is ~90 days; the wide window
# tolerates 13-week quarters and odd short periods after a year-end change.
QUARTERLY_FORMS = {"10-Q", "10-Q/A"}
QUARTER_DURATION_MIN_DAYS = 50
QUARTER_DURATION_MAX_DAYS = 140

TARGET_HORIZONS = [0, 1, 3, 5, 10]
# Flat window (not scaled by horizon): fiscal year-ends are defined by a
# calendar rule, so drift does not accumulate over the years. A wide window
# would silently match a ~8.5-year-old figure as "10 years ago".
HORIZON_TOLERANCE_DAYS = 60

CACHE_TTL_SECONDS = 6 * 60 * 60
DISK_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")

# SEC asks for <= 10 requests/sec; stay well under it, across all threads.
SEC_MIN_INTERVAL_SECONDS = 0.12

TAG_CANDIDATES: Dict[str, List[str]] = {
    "Net_Income": ["NetIncomeLoss", "ProfitLoss"],
    "EPS": ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted", "EarningsPerShareBasic"],
    # Contract/net revenue first: "Revenues" can include other income,
    # and mixing definitions across years fakes growth.
    "Sales": ["SalesRevenueNet", "RevenueFromContractWithCustomerExcludingAssessedTax",
              "RevenueFromContractWithCustomerIncludingAssessedTax", "Revenues",
              # Bank net revenue (interest income net of interest
              # expense + noninterest income): SOFI's contract revenue
              # is only a component; the component guard below lets
              # this total win when it is 2x+ the preferred tag.
              "RevenuesNetOfInterestExpense"],
    # Gross profit feeds the Moat Score (gross-margin level + stability).
    # It is a plain duration metric like Sales — same payload, no extra
    # SEC call.
    "Gross_Profit": ["GrossProfit"],
    "Operating_Cash_Flow": ["NetCashProvidedByUsedInOperatingActivities",
                            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "Cap_Ex": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsForCapitalImprovements",
        "PaymentsToAcquireProductiveAssets", "PaymentsToAcquireOtherProductiveAssets",
    ],
    "Depreciation_Amortization": [
        "DepreciationDepletionAndAmortization",
        "DepreciationAmortizationAndAccretionNet",
        "Depreciation",
    ],
    "Stockholders_Equity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    # Lease-inclusive tags first: they are the superset (debt + capital/
    # finance leases) and some filers (KO) report ONLY these — without
    # them Long_Term_Debt was empty, the Debt Test undetermined, and
    # total debt/ROIC understated.
    "Long_Term_Debt": ["LongTermDebtAndCapitalLeaseObligations",
                       "LongTermDebtNoncurrent",
                       "ConvertibleDebtNoncurrent",
                       "NotesPayable",
                       "ConvertibleLongTermNotesPayable",
                       "OtherLongTermDebtNoncurrent",
                       "FinanceLeaseLiabilityNoncurrent",
                       "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
                       "LongTermDebt",
                       "DebtLongtermAndShorttermCombinedAmount"],
    "Short_Term_Debt": ["LongTermDebtAndCapitalLeaseObligationsCurrent",
                        "LongTermDebtCurrent", "DebtCurrent",
                        "ConvertibleDebtCurrent", "ShortTermBorrowings",
                        "FinanceLeaseLiabilityCurrent"],
    "Cash": [
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    ],
    "Shares_Outstanding": [
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "WeightedAverageNumberOfSharesOutstandingBasic",
        "CommonStockSharesOutstanding",
    ],
    "Dividends_Per_Share": [
        "CommonStockDividendsPerShareDeclared",
        "CommonStockDividendsPerShareCashPaid",
    ],
    # Display-only accuracy metrics (never feed the Sticker, Quality, or a
    # signal): stock-based compensation, interest expense, operating
    # income. SBC is the cash-flow add-back tag most filers report.
    "Share_Based_Compensation": [
        "ShareBasedCompensation",
        "ShareBasedCompensationExpense",
    ],
    "Interest_Expense": ["InterestExpense", "InterestAndDebtExpense"],
    "Operating_Income": ["OperatingIncomeLoss"],
}

METRIC_UNIT: Dict[str, str] = {
    "Net_Income": "USD",
    "EPS": "USD/shares",
    "Sales": "USD",
    "Gross_Profit": "USD",
    "Operating_Cash_Flow": "USD",
    "Cap_Ex": "USD",
    "Depreciation_Amortization": "USD",
    "Stockholders_Equity": "USD",
    "Long_Term_Debt": "USD",
    "Short_Term_Debt": "USD",
    "Cash": "USD",
    "Shares_Outstanding": "shares",
    "Dividends_Per_Share": "USD/shares",
    "Share_Based_Compensation": "USD",
    "Interest_Expense": "USD",
    "Operating_Income": "USD",
}

# Long_Term_Debt candidates that include current maturities.
_LT_DEBT_TOTAL_TAGS = {
    "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
    "LongTermDebt",
    "DebtLongtermAndShorttermCombinedAmount",
}

# Long-term debt candidates that are DISTINCT balance-sheet components
# (plain noncurrent debt, convertibles, notes payable, other, finance
# leases): a filer reporting several of these owes the SUM, not the
# max — the old per-date MAX silently halved debt for exactly that
# shape (LTDNC 500 + ConvertibleNC 300 read as 500, Debt Test passed
# at 2.5x on a true 4.0x). Aggregate tags are the opposite shape —
# they already contain the components, so components must never SUM
# on top of them (total line 1000 + its own subset 800 read as 1800).
# Two aggregate tiers: the lease-inclusive noncurrent tag
# (LongTermDebtAndCapitalLeaseObligations) is a SCOPE aggregate — it
# is the filer's whole noncurrent debt+lease line, so when it is
# present it IS the LT figure and components only fill dates where
# it is absent. The _LT_DEBT_TOTAL_TAGS (totals including current
# maturities / combined LT+ST amounts) are TOTAL aggregates: in the
# non-fills path they cap via max(aggregate, component sum); in the
# fills-only LT path they are used unless the component sum is at
# least half the aggregate (a credible noncurrent portion — HIMS
# shape: convertible 972 vs combined 1800 stays 972), so a sliver
# component (a 10 finance-lease line) can no longer suppress a real
# 500 total down to 10. One documented superset relation inside the
# components: the lease-inclusive tags already contain finance-lease
# liabilities, so FinanceLeaseLiability* is dropped from the sum when
# its lease-inclusive sibling is present at the same date.
_LT_DEBT_COMPONENT_TAGS = {
    "LongTermDebtNoncurrent",
    "ConvertibleDebtNoncurrent",
    "NotesPayable",
    "ConvertibleLongTermNotesPayable",
    "OtherLongTermDebtNoncurrent",
    "FinanceLeaseLiabilityNoncurrent",
}
# Lease-inclusive LT totals: aggregates, never components. The
# IncludingCurrentMaturities variant is also in _LT_DEBT_TOTAL_TAGS.
_LEASE_INCLUSIVE_LT_TAGS = {
    "LongTermDebtAndCapitalLeaseObligations",
    "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
}
_ST_DEBT_AGGREGATE_TAGS = {"DebtCurrent"}
_ST_DEBT_COMPONENT_TAGS = {
    "LongTermDebtAndCapitalLeaseObligationsCurrent",
    "LongTermDebtCurrent",
    "ConvertibleDebtCurrent",
    "ShortTermBorrowings",
    "FinanceLeaseLiabilityCurrent",
}
_DEBT_INCLUDED_IN = {
    "FinanceLeaseLiabilityNoncurrent": "LongTermDebtAndCapitalLeaseObligations",
    "FinanceLeaseLiabilityCurrent": "LongTermDebtAndCapitalLeaseObligationsCurrent",
}


def _debt_combined_value(tag_values, aggregate_tags, aggregate_fills_only=False):
    """Combine same-date debt-tag values into one debt figure. Only
    positive finite values count (a negatively-tagged component must
    not net against real debt). Lease-inclusive LT totals are
    aggregates, not components. Non-fills path: max(scope aggregate,
    total aggregate, sum of distinct components) — an aggregate caps
    the sum, never adds to it. Fills-only path (Long_Term_Debt
    series): a scope aggregate IS the figure; a total aggregate
    (which includes current maturities) is used unless the component
    sum reaches at least half of it, in which case the components
    are the credible noncurrent portion. None when no usable value
    is present."""
    def _usable(v):
        return (isinstance(v, (int, float)) and not isinstance(v, bool)
                and v == v and abs(v) != float("inf") and v > 0)
    _agg_tags = set(aggregate_tags) | _LEASE_INCLUSIVE_LT_TAGS
    comps = {t: v for t, v in tag_values.items()
             if t not in _agg_tags and _usable(v)}
    for _comp, _sup in _DEBT_INCLUDED_IN.items():
        if _comp in comps and (_sup in comps or _usable(tag_values.get(_sup))):
            del comps[_comp]
    comp_sum = sum(comps.values()) if comps else None
    scope_agg = tag_values.get("LongTermDebtAndCapitalLeaseObligations")
    scope_agg = scope_agg if _usable(scope_agg) else None
    agg_vals = [tag_values[t] for t in _agg_tags
                if t != "LongTermDebtAndCapitalLeaseObligations"
                and _usable(tag_values.get(t))]
    agg = max(agg_vals) if agg_vals else None
    if aggregate_fills_only:
        if scope_agg is not None:
            return scope_agg
        if agg is not None:
            # Components are the noncurrent portion of the total:
            # trust them only when they account for at least half
            # of it; a sliver component must not suppress the total.
            if comp_sum is not None and comp_sum >= 0.5 * agg:
                return comp_sum
            return agg
        return comp_sum
    vals = [v for v in (comp_sum, scope_agg, agg) if v is not None]
    return max(vals) if vals else None


DURATION_METRICS = {
    "Net_Income",
    "EPS",
    "Sales",
    "Gross_Profit",
    "Operating_Cash_Flow",
    "Cap_Ex",
    "Depreciation_Amortization",
    "Shares_Outstanding",
    "Dividends_Per_Share",
    "Share_Based_Compensation",
    "Interest_Expense",
    "Operating_Income",
}
INSTANT_METRICS = {"Stockholders_Equity", "Long_Term_Debt", "Short_Term_Debt", "Cash"}

# Metrics that are NOT comparable across a stock split unless adjusted.
PER_SHARE_METRICS = {"EPS", "Dividends_Per_Share"}  # divide by later splits
SHARE_COUNT_METRICS = {"Shares_Outstanding"}  # multiply by later splits


# ---------------------------------------------------------------------------
# Disk cache (pickle: preserves int keys; None results are never cached)
# ---------------------------------------------------------------------------

def _cache_path(key: str) -> str:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return os.path.join(DISK_CACHE_DIR, f"{digest}.pkl")


def cache_get_with_age(key: str) -> Optional[Tuple[Any, float]]:
    """Returns (data, age_in_seconds) or None if absent/unreadable."""
    try:
        with open(_cache_path(key), "rb") as f:
            payload = pickle.load(f)
        age = time.time() - payload["cached_at"]
        if age < 0:
            return None  # clock skew / restored backup: never immortal
        return payload["data"], age
    except Exception:
        return None


def cache_get(key: str, ttl: float = CACHE_TTL_SECONDS) -> Optional[Any]:
    hit = cache_get_with_age(key)
    if hit is None:
        return None
    data, age = hit
    return data if age <= ttl else None


def cache_set(key: str, data: Any) -> None:
    try:
        os.makedirs(DISK_CACHE_DIR, exist_ok=True)
        path = _cache_path(key)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as f:
            pickle.dump({"cached_at": time.time(), "data": data}, f)
        os.replace(tmp, path)
    except Exception:
        pass  # a cache write failure must never break a fetch


def clear_cache() -> None:
    shutil.rmtree(DISK_CACHE_DIR, ignore_errors=True)


def cache_delete(key: str) -> None:
    try:
        os.remove(_cache_path(key))
    except OSError:
        pass


def cached(ttl_seconds: float = CACHE_TTL_SECONDS):
    """TTL disk-cache decorator. Results of None are never cached, so a
    transient network failure can't get stuck for the whole TTL."""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            key = f"{func.__module__}.{func.__name__}:{args}:{sorted(kwargs.items())}"
            hit = cache_get(key, ttl_seconds)
            if hit is not None:
                return hit
            result = func(*args, **kwargs)
            if result is not None:
                cache_set(key, result)
            return result

        def delete(*args, **kwargs):
            key = f"{func.__module__}.{func.__name__}:{args}:{sorted(kwargs.items())}"
            cache_delete(key)

        wrapper.delete = delete
        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# SEC access (throttled), ticker -> CIK
# ---------------------------------------------------------------------------

_sec_lock = threading.Lock()
_sec_last_request = [0.0]


def sec_get(url: str, headers: Dict[str, str], timeout: float = 30):
    """requests.get with a global (cross-thread) SEC rate limit."""
    with _sec_lock:
        wait = SEC_MIN_INTERVAL_SECONDS - (time.monotonic() - _sec_last_request[0])
        if wait > 0:
            time.sleep(wait)
        _sec_last_request[0] = time.monotonic()
    return requests.get(url, headers=headers, timeout=timeout)


def normalize_ticker(ticker: str) -> str:
    """'brk.b' -> 'BRK-B' (the form both SEC and Yahoo use)."""
    return str(ticker or "").strip().upper().replace(".", "-").replace("/", "-")


@cached()
def _fetch_ticker_map_raw() -> Optional[Dict[str, Any]]:
    try:
        resp = sec_get(TICKER_MAP_URL, SEC_TICKER_HEADERS, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


_cik_map_memo: Dict[str, Any] = {"map": None, "at": 0.0, "failed_at": 0.0}


def _get_ticker_to_cik() -> Optional[Dict[str, int]]:
    """ticker -> CIK dict, built once from SEC's map and memoized."""
    now = time.time()
    if _cik_map_memo["map"] is not None and now - _cik_map_memo["at"] < CACHE_TTL_SECONDS:
        return _cik_map_memo["map"]
    if now - _cik_map_memo.get("failed_at", 0.0) < 300:
        return None  # negative cache: SEC outage must not stampede
    raw = _fetch_ticker_map_raw()
    if not isinstance(raw, dict):
        _cik_map_memo["failed_at"] = now
        return None
    mapping: Dict[str, int] = {}
    for entry in raw.values():
        try:
            mapping.setdefault(normalize_ticker(entry.get("ticker", "")), int(entry["cik_str"]))
        except Exception:
            continue
    if not mapping:
        _cik_map_memo["failed_at"] = now
        return None
    _cik_map_memo["map"] = mapping
    _cik_map_memo["at"] = now
    return mapping


def get_cik_for_ticker(ticker: str) -> Optional[int]:
    mapping = _get_ticker_to_cik()
    if mapping is None:
        return None
    return mapping.get(normalize_ticker(ticker))


_name_map_memo: Dict[str, Any] = {"entries": None, "at": 0.0}


def _match_companies(entries: List[Dict[str, Any]], query: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Pure matcher over [{ticker, title, cik}]: title-starts-with first,
    then ticker-starts-with, then substring in title, then substring in
    ticker; alphabetical inside each rank. Deduped by ticker."""
    q = normalize_ticker(query).lower()
    if not q or limit <= 0:
        return []
    ranked: List[Tuple[int, str, Dict[str, Any]]] = []
    seen = set()
    for e in entries:
        ticker = (e.get("ticker") or "").strip().upper()
        title = (e.get("title") or "").strip()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        t = title.lower()
        tk = ticker.lower()
        if tk == q:
            rank = -1  # exact ticker beats title-prefix matches
        elif t.startswith(q):
            rank = 0
        elif tk.startswith(q):
            rank = 1
        elif q in t:
            rank = 2
        elif q in tk:
            rank = 3
        else:
            continue
        ranked.append((rank, title, {"ticker": ticker, "title": title, "cik": e.get("cik")}))
    ranked.sort(key=lambda r: (r[0], r[1]))
    return [r[2] for r in ranked[:limit]]


def search_companies_by_name(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    """[{ticker, title, cik}] for SEC filers whose company name or ticker
    matches the query. Uses SEC's company_tickers.json, memoized for a
    day. Returns [] on any failure — ticker entry always still works."""
    now = time.time()
    if _name_map_memo["entries"] is not None and now - _name_map_memo["at"] < CACHE_TTL_SECONDS:
        return _match_companies(_name_map_memo["entries"], query, limit)
    raw = _fetch_ticker_map_raw()
    if raw is None:
        return []
    entries: List[Dict[str, Any]] = []
    for entry in raw.values():
        try:
            entries.append({
                "ticker": normalize_ticker(entry.get("ticker", "")),
                "title": str(entry.get("title") or ""),
                "cik": int(entry["cik_str"]),
            })
        except Exception:
            continue
    _name_map_memo["entries"] = entries
    _name_map_memo["at"] = now
    return _match_companies(entries, query, limit)


def fetch_raw_companyfacts(ticker: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Returns (payload, status). status is "ok", "not_covered" (SEC has no
    XBRL company facts for this ticker -- permanent), or "transient"
    (network/HTTP problem -- worth retrying later).
    """
    try:
        mapping = _get_ticker_to_cik()
        if mapping is None:
            return None, "transient"
        cik = mapping.get(normalize_ticker(ticker))
        if cik is None:
            return None, "not_covered"
        resp = sec_get(COMPANYFACTS_URL.format(cik=cik), SEC_HEADERS, timeout=30)
        if resp.status_code == 404:
            return None, "not_covered"
        if resp.status_code != 200:
            return None, "transient"
        return resp.json(), "ok"
    except Exception:
        return None, "transient"


# ---------------------------------------------------------------------------
# Sector auto-detection (SEC submissions SIC)
# ---------------------------------------------------------------------------

def classify_sector(sic: Any, name: Optional[str] = None) -> Optional[str]:
    """Map an SEC SIC code to the app's coarse sector buckets.

    Returns "REIT", "Utility", or None. Only classifications the app
    actually treats differently are returned — everything else is None
    (no bucket), never a guess:
      - 6798 (Real Estate Investment Trusts) -> REIT, unconditionally.
      - 6799 (Investors, NEC) is a mixed bucket: REIT only when the
        registrant name itself carries REIT evidence ("REIT" or
        "real estate investment trust").
      - 49xx (electric / gas / sanitary services) -> Utility.
    Accepts the SIC as int or str ("6798"); anything unparsable -> None.
    """
    try:
        code = int(str(sic).strip())
    except (TypeError, ValueError):
        return None
    if code == 6798:
        return "REIT"
    if code == 6799:
        text = str(name or "").upper()
        if "REAL ESTATE INVESTMENT TRUST" in text or " REIT" in f" {text}":
            return "REIT"
        return None
    if 4900 <= code <= 4999:
        return "Utility"
    return None


@cached()
def _fetch_submissions_for_cik(cik: int) -> Optional[Dict[str, Any]]:
    """SEC submissions payload for a CIK (carries sic / sicDescription /
    name). Cached like the ticker map; failures are never cached."""
    try:
        resp = sec_get(SUBMISSIONS_URL.format(cik=int(cik)), SEC_HEADERS, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def get_sector_info(ticker: str, name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """{"sic", "sic_description", "sector_auto"} from SEC submissions.

    sector_auto is classify_sector()'s bucket ("REIT" / "Utility" /
    None). `name` (e.g. the companyfacts entityName) supplements the
    submissions registrant name as REIT evidence for SIC 6799.
    Returns None when the ticker has no CIK or SEC is unreachable —
    callers treat that as "no auto sector", never as an error.
    """
    cik = get_cik_for_ticker(ticker)
    if cik is None:
        return None
    payload = _fetch_submissions_for_cik(cik)
    if not isinstance(payload, dict):
        return None
    raw_sic = payload.get("sic")
    try:
        sic = int(str(raw_sic).strip()) if raw_sic is not None else None
    except (TypeError, ValueError):
        sic = None
    evidence_name = payload.get("name") or name
    return {
        "sic": sic,
        "sic_description": (str(payload.get("sicDescription")).strip()
                            if payload.get("sicDescription") else None),
        "sector_auto": classify_sector(sic, evidence_name),
    }


# ---------------------------------------------------------------------------
# XBRL extraction helpers
# ---------------------------------------------------------------------------

def _days_between(start_str: str, end_str: str) -> Optional[int]:
    try:
        y1, m1, d1 = (int(x) for x in start_str.split("-"))
        y2, m2, d2 = (int(x) for x in end_str.split("-"))
        return (date(y2, m2, d2) - date(y1, m1, d1)).days
    except Exception:
        return None


_STANDARD_TAXONOMIES = ("us-gaap", "dei", "ifrs-full")


def _iter_taxonomy_facts(raw_companyfacts: Dict[str, Any], tag: str):
    """Yield (taxonomy, fact_entry) for `tag` from standard namespaces
    only. Custom extension taxonomies can reuse a standard tag name
    with different semantics — a custom NetIncomeLoss must not
    override the us-gaap one."""
    facts = raw_companyfacts.get("facts", {})
    for taxonomy_name in _STANDARD_TAXONOMIES:
        taxonomy_facts = facts.get(taxonomy_name) or {}
        if tag in taxonomy_facts:
            yield taxonomy_name, taxonomy_facts[tag]


def _extract_tag_series_full(
    raw_companyfacts: Dict[str, Any], tag: str, expected_unit: str, is_duration: bool,
    forms: Optional[set] = None, dur_min: int = DURATION_MIN_DAYS, dur_max: int = DURATION_MAX_DAYS,
) -> Dict[str, Tuple[float, str]]:
    """{period_end: (value, filed_date)} after every filter in the module
    docstring (unit key, namespaces, 10-K forms, annual duration, latest
    filing wins). Pass quarterly forms/duration for 10-Q facts."""
    _forms = forms if forms is not None else VALID_FORMS
    best: Dict[str, Dict[str, Any]] = {}
    for _taxonomy, fact_entry in _iter_taxonomy_facts(raw_companyfacts, tag):
        entries = fact_entry.get("units", {}).get(expected_unit)
        if not entries:
            continue
        for item in entries:
            if item.get("form", "") not in _forms:
                continue
            end_date = item.get("end")
            if not end_date:
                continue
            if is_duration:
                start_date = item.get("start")
                if not start_date:
                    continue
                span = _days_between(start_date, end_date)
                if span is None or not (dur_min <= span <= dur_max):
                    continue
            filed = item.get("filed", "")
            existing = best.get(end_date)
            if existing is None or filed > existing.get("filed", "") or (
                filed == existing.get("filed", "")
                and item.get("form", "").endswith("/A")
                and not existing.get("form", "").endswith("/A")
            ):
                best[end_date] = item
    return {
        end: (float(fact["val"]), fact.get("filed", ""))
        for end, fact in best.items()
        if isinstance(fact.get("val"), (int, float)) and not isinstance(fact.get("val"), bool)
        and fact["val"] == fact["val"] and abs(fact["val"]) != float("inf")
    }


def _extract_tag_series(
    raw_companyfacts: Dict[str, Any], tag: str, expected_unit: str, is_duration: bool
) -> Dict[str, float]:
    full = _extract_tag_series_full(raw_companyfacts, tag, expected_unit, is_duration)
    return {end: val for end, (val, _filed) in full.items()}


def _split_factor(filed_date: str, splits: Optional[List[Tuple[str, float]]]) -> float:
    """Product of split ratios that happened AFTER `filed_date`."""
    factor = 1.0
    for split_date, ratio in splits or []:
        if ratio > 0 and split_date > filed_date:
            factor *= ratio
    return factor


def _get_best_tag_series_with_tag(
    raw_companyfacts: Dict[str, Any],
    metric_key: str,
    splits: Optional[List[Tuple[str, float]]] = None,
    quarterly: bool = False,
) -> Tuple[Dict[str, float], Optional[str]]:
    """Best-tag series, split-adjusted where the metric is per-share or
    a share count. Returns (series, primary_tag). With quarterly=True
    the series is built from 10-Q facts instead of 10-K facts.

    BUG FIX (2026-11-04): the old version returned the FIRST candidate
    tag with any data. That silently truncated history when the first
    tag only exists for recent years — e.g. AAPL Sales under "Revenues"
    exists only from ~2015, while "SalesRevenueNet" has the full history,
    so early Sales horizons looked missing and Big Five passes / Quality
    were understated. Now every candidate tag's full series is built
    and merged date-by-date. Candidate order is preference order: the
    preferred tag wins dates it covers, later tags fill gaps only
    (2026-12-17: coverage-first merging let broader tags override the
    correct one). The primary tag (supplier of the latest value) is
    returned so the UI can show which SEC tag supplied each metric.
    """
    expected_unit = METRIC_UNIT[metric_key]
    is_duration = metric_key in DURATION_METRICS
    _forms = QUARTERLY_FORMS if quarterly else VALID_FORMS
    _dur_min = QUARTER_DURATION_MIN_DAYS if quarterly else DURATION_MIN_DAYS
    _dur_max = QUARTER_DURATION_MAX_DAYS if quarterly else DURATION_MAX_DAYS

    per_tag: List[Tuple[str, Dict[str, float]]] = []
    for tag in TAG_CANDIDATES[metric_key]:
        full = _extract_tag_series_full(raw_companyfacts, tag, expected_unit, is_duration, _forms, _dur_min, _dur_max)
        if not full:
            continue
        series: Dict[str, float] = {}
        for end, (val, filed) in full.items():
            factor = _split_factor(filed, splits)
            if metric_key in PER_SHARE_METRICS:
                series[end] = val / factor
            elif metric_key in SHARE_COUNT_METRICS:
                series[end] = val * factor
            else:
                series[end] = val
        per_tag.append((tag, series))
    if not per_tag:
        return {}, None
    # Candidate order is preference order (NetIncomeLoss before
    # ProfitLoss, LongTermDebtNoncurrent before LongTermDebt): the
    # preferred tag wins every date it covers, later tags fill gaps
    # only. Coverage-first merging let a broader tag with more
    # year-ends override the correct tag on all shared dates.
    merged: Dict[str, float] = {}
    supplier: Dict[str, str] = {}
    if metric_key in ("Long_Term_Debt", "Short_Term_Debt"):
        # Debt candidates are not alternatives for one line: distinct
        # components SUM, aggregate tags cap the sum (see
        # _debt_combined_value). Preference/MAX merging understated
        # debt whenever a filer split it across tags.
        _agg = _LT_DEBT_TOTAL_TAGS if metric_key == "Long_Term_Debt" else _ST_DEBT_AGGREGATE_TAGS
        _fills = metric_key == "Long_Term_Debt"
        _by_date: Dict[str, Dict[str, float]] = {}
        for _tag, _series in per_tag:
            for _end, _val in _series.items():
                _by_date.setdefault(_end, {})[_tag] = _val
        for _end, _tv in _by_date.items():
            _combined = _debt_combined_value(_tv, _agg, aggregate_fills_only=_fills)
            if _combined is None:
                continue
            merged[_end] = _combined
            supplier[_end] = max(_tv, key=lambda t: _tv[t])
        primary_tag = supplier.get(max(merged)) if merged else per_tag[0][0]
        return merged, primary_tag
    for tag, series in per_tag:
        for end, val in series.items():
            if end not in merged:
                merged[end] = val
                supplier[end] = tag
            elif metric_key in ("Long_Term_Debt", "Short_Term_Debt") and val > merged[end] and not (
                    metric_key == "Long_Term_Debt"
                    and tag in _LT_DEBT_TOTAL_TAGS
                    and supplier[end] not in _LT_DEBT_TOTAL_TAGS):
                # Same-definition debt candidates: per-date MAX. A
                # lease-current sliver (10) must not shadow the real
                # current debt (DebtCurrent 500) just because the
                # lease tag is preferred; likewise NotesPayable /
                # convertible noncurrent vs a small plain tag. But a
                # TOTAL tag (incl. current maturities) never replaces
                # a noncurrent value at the same date — that would
                # double-count current debt in the Debt Test; totals
                # only fill dates with no noncurrent tag.
                merged[end] = val
                supplier[end] = tag
            elif metric_key == "Sales" and tag in ("Revenues", "RevenuesNetOfInterestExpense") and val > 0 and merged[end] < 0.5 * val:
                # Preferred tag is only a revenue component (MET/AMT
                # shape): total revenue wins when 2x+ the component.
                merged[end] = val
                supplier[end] = tag
    primary_tag = supplier.get(max(merged)) if merged else per_tag[0][0]
    return merged, primary_tag


def _get_best_tag_series(
    raw_companyfacts: Dict[str, Any],
    metric_key: str,
    splits: Optional[List[Tuple[str, float]]] = None,
    quarterly: bool = False,
) -> Dict[str, float]:
    """Best-tag series (see _get_best_tag_series_with_tag)."""
    series, _tag = _get_best_tag_series_with_tag(raw_companyfacts, metric_key, splits, quarterly)
    return series


def _get_interim_series(
    raw_companyfacts: Dict[str, Any], metric_key: str,
    splits: Optional[List[Tuple[str, float]]] = None,
) -> Dict[str, Tuple[float, int]]:
    """{period_end: (value, span_days)} from 10-Q facts, keeping the
    LONGEST span per end date — the year-to-date fact (6/9 months)
    where one exists, else the single quarter. Split-adjusted like
    the annual series; candidate preference order wins shared ends."""
    expected_unit = METRIC_UNIT[metric_key]
    merged: Dict[str, Tuple[float, int, str]] = {}
    for tag in TAG_CANDIDATES[metric_key]:
        best: Dict[str, Tuple[float, str, int, str]] = {}
        for _taxonomy, fact_entry in _iter_taxonomy_facts(raw_companyfacts, tag):
            entries = fact_entry.get("units", {}).get(expected_unit)
            if not entries:
                continue
            for item in entries:
                if item.get("form", "") not in QUARTERLY_FORMS:
                    continue
                end_date, start_date = item.get("end"), item.get("start")
                if not end_date or not start_date:
                    continue
                span = _days_between(start_date, end_date)
                if span is None or not (50 <= span <= 320):
                    continue
                if (not isinstance(item.get("val"), (int, float)) or isinstance(item.get("val"), bool)
                        or item["val"] != item["val"] or abs(item["val"]) == float("inf")):
                    continue
                filed = item.get("filed", "")
                existing = best.get(end_date)
                if existing is None or span > existing[2] or (span == existing[2] and filed > existing[1]):
                    best[end_date] = (float(item["val"]), filed, span, start_date)
        for end, (val, filed, span, start_date) in best.items():
            if end in merged and merged[end][1] >= span:
                # Longest span wins across tags too: a preferred tag
                # with only single-quarter facts must not block a
                # later tag's 9-month YTD at the same end date.
                continue
            factor = _split_factor(filed, splits)
            if metric_key in PER_SHARE_METRICS:
                val = val / factor
            elif metric_key in SHARE_COUNT_METRICS:
                val = val * factor
            merged[end] = (val, span, start_date)
    return merged


def _ttm_from_series(
    annual_by_date: Dict[str, float], interim_by_date: Dict[str, Tuple[float, int, str]]
) -> Tuple[Optional[float], Optional[str], bool]:
    """Trailing-12-month value. Returns (value, as_of_end, used_ttm).

    TTM = latest annual + latest interim YTD − same YTD a year
    earlier (end within 45 days of latest-minus-365, span within 25
    days). The interim fact is the longest span ending at the latest
    period end — 9-month YTD in Q3, 6-month in Q2, single quarter
    in Q1 — so the identity holds in every quarter. (The old
    single-quarter version was only a true TTM in Q1; in Q2/Q3 it
    summed four non-contiguous quarters.) Falls back to the annual
    value when no matching prior interim exists, so a partial TTM
    never ships."""
    if not annual_by_date:
        return None, None, False
    _a_end = max(annual_by_date)
    _a_val = annual_by_date[_a_end]
    if not interim_by_date:
        return _a_val, _a_end, False
    # Latest usable interim first: a lone single-quarter Q3 fact must
    # not block an earlier usable Q2 YTD.
    for _q_end in sorted(interim_by_date, reverse=True):
        if _q_end <= _a_end:
            break
        _gap = _days_between(_a_end, _q_end)
        if _gap is None or _gap > 400:
            continue
        _q_val, _q_span, _q_start = interim_by_date[_q_end]
        _start_gap = _days_between(_a_end, _q_start)
        if _start_gap is None or not (-15 <= _start_gap <= 20):
            continue
        try:
            _q_end_d = date.fromisoformat(_q_end)
        except ValueError:
            continue
        _target = _q_end_d - timedelta(days=365)
        _best: Optional[str] = None
        _best_diff: Optional[int] = None
        for _d, (_v, _span, _st) in interim_by_date.items():
            if abs(_span - _q_span) > 25:
                continue
            try:
                _dd = date.fromisoformat(_d)
            except ValueError:
                continue
            _diff = abs((_dd - _target).days)
            if _diff <= 45 and (_best_diff is None or _diff < _best_diff):
                _best, _best_diff = _d, _diff
        if _best is not None:
            return _a_val + _q_val - interim_by_date[_best][0], _q_end, True
    return _a_val, _a_end, False


def _map_series_to_horizons(series: Dict[str, float], anchor: Optional[str] = None) -> Dict[int, float]:
    """{end_date: value} -> {years_ago: value} by nearest fiscal year-end
    within HORIZON_TOLERANCE_DAYS (not by raw column position). With an
    anchor (latest FY end across core metrics), horizons are relative
    to it: a metric whose tag stopped years ago gets no horizon 0
    instead of presenting decade-old values as current."""
    if not series:
        return {}
    sorted_dates = sorted(series.keys(), reverse=True)
    # A series NEWER than the anchor (BVPS/SBC/coverage when equity
    # or SBC tags run a year ahead of EPS) is current, not dropped:
    # horizons anchor to whichever is later. A series older than the
    # anchor still gets no horizon 0 (stale-as-current guard).
    most_recent = max(anchor, sorted_dates[0]) if anchor else sorted_dates[0]
    result: Dict[int, float] = {}
    if anchor is None or sorted_dates[0] >= anchor:
        result[0] = series[sorted_dates[0]]
    else:
        _gap = _days_between(sorted_dates[0], anchor)
        if _gap is not None and abs(_gap) <= HORIZON_TOLERANCE_DAYS:
            result[0] = series[sorted_dates[0]]

    for target_years in TARGET_HORIZONS:
        if target_years == 0:
            continue
        target_days = target_years * 365.25
        best_date, best_diff = None, None
        for candidate in sorted_dates:
            days_back = _days_between(candidate, most_recent)
            if days_back is None:
                continue
            diff = abs(days_back - target_days)
            if diff <= HORIZON_TOLERANCE_DAYS and (best_diff is None or diff < best_diff):
                best_diff, best_date = diff, candidate
        if best_date is not None:
            result[target_years] = series[best_date]
    return result


def _combine_horizon_dicts(a: Dict[int, float], b: Dict[int, float], op) -> Dict[int, float]:
    result = {}
    for years_ago, a_val in a.items():
        b_val = b.get(years_ago)
        if b_val is None:
            continue
        try:
            combined = op(a_val, b_val)
            if combined is not None:
                result[years_ago] = combined
        except Exception:
            continue
    return result


def _near_value(series: Dict[str, float], end: str, tol_days: int = 10):
    """Value at `end` or the nearest date within tol (52/53-week
    tagging offsets components by a few days)."""
    if end in series:
        return series[end]
    best, best_diff = None, None
    for cand in series:
        diff = _days_between(cand, end)
        if diff is None:
            continue
        diff = abs(diff)
        if diff <= tol_days and (best_diff is None or diff < best_diff):
            best, best_diff = cand, diff
    return series[best] if best is not None else None


def _combine_date_series(a: Dict[str, float], b: Dict[str, float], op,
                         tol_days: int = 10) -> Dict[str, float]:
    """Combine two {fiscal_year_end: value} series by DATE (near-match
    within tol_days for 52/53-week ends), never by years-ago key.
    Horizon-key combining mixed fiscal years whenever one metric's
    series anchored a year off the others (FY25 OCF minus FY24 CapEx
    presented as current FCF)."""
    out: Dict[str, float] = {}
    if not a or not b:
        return out
    b_dates = sorted(b.keys())
    used_b = set()
    # Exact-date pairs first: greedy near-matching let a stub/offset
    # end steal the b value belonging to the exact FY end.
    _order = sorted(a.keys(), key=lambda e: (e not in b, e))
    for end in _order:
        a_val = a[end]
        b_val = b.get(end) if end not in used_b else None
        if b_val is not None:
            used_b.add(end)
        if b_val is None:
            best, best_diff = None, None
            for cand in b_dates:
                if cand in used_b:
                    continue  # one b value pairs with one a end only
                diff = _days_between(cand, end)
                if diff is None:
                    continue
                diff = abs(diff)
                if diff <= tol_days and (best_diff is None or diff < best_diff):
                    best, best_diff = cand, diff
            if best is None:
                continue
            used_b.add(best)
            b_val = b[best]
        try:
            val = op(a_val, b_val)
        except Exception:
            continue
        if val is not None:
            out[end] = val
    return out


def _build_financial_history(
    raw_companyfacts: Dict[str, Any], splits: Optional[List[Tuple[str, float]]] = None
) -> Dict[str, Any]:
    """
    raw companyfacts payload -> the financial_history dict gatekeeper.py
    consumes. Pass `splits` ([(iso_date, ratio)]) to split-adjust EPS,
    dividends/share and share counts.
    """
    raw_series: Dict[str, Dict[str, float]] = {}
    tag_used: Dict[str, str] = {}
    for metric in TAG_CANDIDATES:
        series, tag = _get_best_tag_series_with_tag(raw_companyfacts, metric, splits)
        raw_series[metric] = series
        if tag is not None:
            tag_used[metric] = tag
    # CapEx is a cash outflow; some filers tag it negative. FCF/OE
    # subtract it, so normalize to positive magnitude.
    raw_series["Cap_Ex"] = {d: abs(v) for d, v in raw_series["Cap_Ex"].items()}
    if not raw_series["Shares_Outstanding"]:
        # CommonStockSharesOutstanding is an instant dei fact — the
        # duration filter rejects it in the candidate merge.
        _instant = _extract_tag_series_full(raw_companyfacts, "CommonStockSharesOutstanding",
                                            "shares", is_duration=False)
        raw_series["Shares_Outstanding"] = {
            d: v * _split_factor(filed, splits) for d, (v, filed) in _instant.items() if v > 0}
    _anchor_candidates = [max(raw_series[m]) for m in ("EPS", "Net_Income", "Sales") if raw_series.get(m)]
    _anchor = max(_anchor_candidates) if _anchor_candidates else None
    by_horizon = {m: _map_series_to_horizons(s, _anchor) for m, s in raw_series.items()}

    net_income = by_horizon["Net_Income"]
    eps = by_horizon["EPS"]
    sales = by_horizon["Sales"]
    op_cash_flow = by_horizon["Operating_Cash_Flow"]
    cap_ex = by_horizon["Cap_Ex"]
    dep_amort = by_horizon["Depreciation_Amortization"]
    equity = by_horizon["Stockholders_Equity"]
    lt_debt = by_horizon["Long_Term_Debt"]
    st_debt = by_horizon["Short_Term_Debt"]
    cash = by_horizon["Cash"]
    shares = by_horizon["Shares_Outstanding"]

    # Combined metrics are built DATE-first from the raw series, then
    # horizon-mapped. Combining horizon dicts by years-ago key mixed
    # fiscal years whenever one metric anchored a year off the others.
    _fcf_by_date = _combine_date_series(
        raw_series["Operating_Cash_Flow"], raw_series["Cap_Ex"], lambda a, b: a - b)
    free_cash_flow = _map_series_to_horizons(_fcf_by_date, _anchor)
    _ni_da_by_date = _combine_date_series(
        raw_series["Net_Income"], raw_series["Depreciation_Amortization"], lambda a, b: a + b)
    _oe_by_date = _combine_date_series(_ni_da_by_date, raw_series["Cap_Ex"], lambda a, b: a - b)
    owner_earnings = _map_series_to_horizons(_oe_by_date, _anchor)

    # Total debt by date: LT + ST (either may be absent for a filer with
    # only one kind; absent = 0 for that component, one definition used
    # by horizon ROIC, audit ROIC, and the Total Debt display alike).
    # LongTermDebt (total, incl. current) must not be added to ST debt
    # again: total = max(noncurrent + ST, total-tag) per date.
    _NC_DEBT_TAGS = ("LongTermDebtAndCapitalLeaseObligations",
                     "LongTermDebtNoncurrent", "ConvertibleDebtNoncurrent",
                     "NotesPayable", "ConvertibleLongTermNotesPayable",
                     "OtherLongTermDebtNoncurrent",
                     "FinanceLeaseLiabilityNoncurrent")
    _nc_series = [
        _extract_tag_series(raw_companyfacts, _t, "USD", False)
        for _t in _NC_DEBT_TAGS]
    _tot_series = [
        _extract_tag_series(raw_companyfacts, _t, "USD", False)
        for _t in ("LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
                   "LongTermDebt", "DebtLongtermAndShorttermCombinedAmount")]
    _total_debt_by_date: Dict[str, float] = {}
    _all_ends = set(raw_series["Short_Term_Debt"])
    for _ser in _nc_series + _tot_series:
        _all_ends |= set(_ser)
    for _end in _all_ends:
        # Component sum across distinct noncurrent tags (notes,
        # convertibles, leases are separate obligations, not
        # alternatives for one balance-sheet line).
        # Distinct noncurrent components SUM (same rule as the
        # Long_Term_Debt series); the aggregate total tags stay in
        # _tot and cap via the max() below, never added on top.
        _nc_by_tag = {}
        for _tag, _ser in zip(_NC_DEBT_TAGS, _nc_series):
            _v = _near_value(_ser, _end)
            if _v is not None:
                _nc_by_tag[_tag] = _v
        _nc = _debt_combined_value(_nc_by_tag, set()) if _nc_by_tag else None
        _tot_vals = [v for v in (_near_value(_ser, _end) for _ser in _tot_series)
                     if v is not None]
        _tot = max(_tot_vals) if _tot_vals else None
        _st = _near_value(raw_series["Short_Term_Debt"], _end)
        if _nc is None and _tot is None and _st is None:
            continue
        _parts = (_nc or 0.0) + (_st or 0.0)
        _total_debt_by_date[_end] = max(_parts, _tot or 0.0)
    total_debt = _map_series_to_horizons(_total_debt_by_date, _anchor)

    # Invested capital by date: equity + total debt - cash. Missing
    # debt/cash at an equity date = 0 (debt-free filers often report
    # no debt tag); equity itself is required.
    _ic_by_date: Dict[str, float] = {}
    for _end, _eq in (raw_series.get("Stockholders_Equity") or {}).items():
        _debt = _near_value(_total_debt_by_date, _end)
        _cash = _near_value(raw_series.get("Cash") or {}, _end)
        if _debt is None and _cash is None:
            # Neither debt nor cash reported near this date: IC would
            # be equity alone dressed as invested capital. Require at
            # least one reported; the other defaults to 0 (debt-free
            # filers often report no debt tag).
            continue
        _debt = _debt or 0.0
        _cash = _cash or 0.0
        try:
            _ic_by_date[_end] = float(_eq) + float(_debt) - float(_cash)
        except (TypeError, ValueError):
            continue
    invested_capital = _map_series_to_horizons(_ic_by_date, _anchor)

    # Non-positive invested capital (e.g. buyback-driven negative equity at
    # MCD/SBUX) makes ROIC meaningless, so those horizons are dropped —
    # but they are now RECORDED in _roic_dropped instead of vanishing
    # silently, so the UI can say why ROIC (and the Quality points it feeds)
    # is missing for those horizons.
    _roic_by_date = {}
    for end, ni in (raw_series.get("Net_Income") or {}).items():
        _ic = _near_value(_ic_by_date, end)
        if _ic is not None and _ic > 0:
            _roic_by_date[end] = ni / _ic
    roic = _map_series_to_horizons(_roic_by_date, _anchor)
    roic_dropped: Dict[int, str] = {}
    for y in net_income:
        if y in roic:
            continue
        ic = invested_capital.get(y)
        if ic is not None and ic <= 0:
            roic_dropped[y] = (
                "invested capital ≤ 0 (equity + debt − cash), so ROIC is meaningless — "
                "common at buyback-heavy companies with negative equity"
            )
        else:
            roic_dropped[y] = (
                "invested capital unavailable (missing equity, debt, or cash in SEC filings)"
            )

    # Anchored like the core metrics: a stale equity/shares tag must not
    # relabel its last value as current (horizon 0).
    equity_per_share = _map_series_to_horizons(_combine_date_series(
        raw_series["Stockholders_Equity"], raw_series["Shares_Outstanding"],
        lambda a, b: a / b if b else None), _anchor)

    # Display-only accuracy metrics (never feed the Sticker, Quality, or a
    # signal). SBC-adjusted FCF subtracts stock-based compensation from
    # free cash flow — SBC is a real cost to owners (dilution), even
    # though it never leaves as cash. Interest coverage is operating
    # income / interest expense. Maintenance capex is estimated as D&A
    # (a rough proxy, not a reported number — the app labels it as such).
    sbc = by_horizon["Share_Based_Compensation"]
    interest = by_horizon["Interest_Expense"]
    op_income = by_horizon["Operating_Income"]
    sbc_adjusted_fcf = _map_series_to_horizons(_combine_date_series(
        _fcf_by_date, raw_series["Share_Based_Compensation"], lambda a, b: a - b), _anchor)
    interest_coverage = _map_series_to_horizons(_combine_date_series(
        raw_series["Operating_Income"], raw_series["Interest_Expense"],
        lambda a, b: a / b if b and b > 0 else None), _anchor)

    # Audit series reuse the same date-combined series as the horizon
    # dicts, so the audit table and Big Five can never disagree.

    # Trailing-12-month values from 10-Q facts: the Sticker base (current
    # EPS, owner earnings, FCF) uses the latest four quarters instead of
    # the last completed fiscal year, so a Sticker isn't a year stale the
    # day after a 10-K. Big Five, growth, and P/E stay annual. Each
    # component's TTM is computed from its own quarterly series, so the
    # windows can differ by a quarter when a filing is missing — the
    # headline `used` flag tracks the EPS TTM, which drives the Sticker.
    _ttm_metrics = ("EPS", "Net_Income", "Depreciation_Amortization", "Cap_Ex", "Operating_Cash_Flow")
    _q_series = {m: _get_interim_series(raw_companyfacts, m, splits) for m in _ttm_metrics}
    _q_series["Cap_Ex"] = {d: (abs(v), sp, st) for d, (v, sp, st) in _q_series["Cap_Ex"].items()}
    _ttm_vals: Dict[str, Any] = {}
    _ttm_asof: Optional[str] = None
    _ttm_used = False
    for _m in _ttm_metrics:
        _val, _asof, _used = _ttm_from_series(raw_series.get(_m) or {}, _q_series.get(_m) or {})
        _ttm_vals[_m] = _val
        if _m == "EPS":
            _ttm_used = _used
            _ttm_asof = _asof
    _ttm_oe: Optional[float] = None
    if (_ttm_vals.get("Net_Income") is not None and _ttm_vals.get("Depreciation_Amortization") is not None
            and _ttm_vals.get("Cap_Ex") is not None):
        _ttm_oe = _ttm_vals["Net_Income"] + _ttm_vals["Depreciation_Amortization"] - _ttm_vals["Cap_Ex"]
    _ttm_fcf: Optional[float] = None
    if _ttm_vals.get("Operating_Cash_Flow") is not None and _ttm_vals.get("Cap_Ex") is not None:
        _ttm_fcf = _ttm_vals["Operating_Cash_Flow"] - _ttm_vals["Cap_Ex"]

    # Debt-free evidence for the Debt Test: no positive debt-tag
    # value (LT or ST, incl. total-debt series) in the last two
    # fiscal years AND balance-sheet evidence at the latest FY
    # (equity and cash both reported near the anchor). Without the
    # balance sheet, absent debt tags prove nothing — a filer whose
    # tags we don't read (bank shape) stays undetermined.
    _debt_free_evidence = False
    if _anchor:
        _eq_now = _near_value(raw_series.get("Stockholders_Equity") or {}, _anchor, tol_days=60)
        _cash_now = _near_value(raw_series.get("Cash") or {}, _anchor, tol_days=60)
        # The anchor itself must be current (~18 months): a filer
        # whose latest FY is years old proves nothing about today's
        # balance sheet. Equity must be positive (negative-equity
        # filers are not "debt-free" in any useful sense) and cash
        # present and non-negative.
        _anchor_age = _days_between(_anchor, date.today().isoformat())
        _recent_debt = False
        for _ser in (raw_series.get("Long_Term_Debt") or {},
                     raw_series.get("Short_Term_Debt") or {},
                     _total_debt_by_date):
            for _end, _val in _ser.items():
                _back = _days_between(_end, _anchor)
                if _back is not None and -60 <= _back <= 550 and _val and _val > 0:
                    _recent_debt = True
        _debt_free_evidence = (
            _eq_now is not None and _eq_now > 0
            and _cash_now is not None and _cash_now >= 0
            and _anchor_age is not None and -60 <= _anchor_age <= 550
            and not _recent_debt)

    return {
        "_debt_free_evidence": _debt_free_evidence,
        "ROIC": roic,
        "Equity_Per_Share": equity_per_share,
        "EPS": eps,
        "Sales": sales,
        "Free_Cash_Flow": free_cash_flow,
        "Long_Term_Debt": {0: lt_debt[0]} if 0 in lt_debt else {},
        "Owner_Earnings": {0: owner_earnings[0]} if 0 in owner_earnings else {},
        "Cap_Ex": {0: cap_ex[0]} if 0 in cap_ex else {},
        "Net_Income": {0: net_income[0]} if 0 in net_income else {},
        "Share_Based_Compensation": {0: sbc[0]} if 0 in sbc else {},
        "Interest_Expense": {0: interest[0]} if 0 in interest else {},
        # Full horizon dicts (not just year 0): the Moat Score reads
        # gross/operating margins across horizons for level + stability.
        "Gross_Profit": by_horizon["Gross_Profit"],
        "Operating_Income": op_income,
        "SBC_Adjusted_FCF": {0: sbc_adjusted_fcf[0]} if 0 in sbc_adjusted_fcf else {},
        "Total_Debt": {0: total_debt[0]} if 0 in total_debt else {},
        "_sbc_adjusted_fcf_history": sbc_adjusted_fcf,
        "_interest_coverage_history": interest_coverage,
        "_total_debt_history": total_debt,
        "_maintenance_capex_history": dep_amort,
        "_audit_series": {
            "ROIC": _roic_by_date,
            "Equity_Per_Share": _combine_date_series(
                raw_series.get("Stockholders_Equity"), raw_series.get("Shares_Outstanding"),
                lambda a, b: a / b if b else None,
            ),
            "EPS": raw_series.get("EPS", {}),
            "Sales": raw_series.get("Sales", {}),
            "Free_Cash_Flow": _combine_date_series(
                raw_series.get("Operating_Cash_Flow"), raw_series.get("Cap_Ex"),
                lambda a, b: a - b,
            ),
        },
        "_owner_earnings_history": owner_earnings,
        "_cap_ex_history": cap_ex,
        "_net_income_history": net_income,
        "_eps_history": eps,
        "_shares_outstanding_history": shares,
        "_invested_capital_history": invested_capital,
        "_roic_dropped": roic_dropped,
        "_tag_used": tag_used,
        # Trailing-12-month Sticker inputs (see above) and the latest
        # fiscal year-end — how old the annual numbers are.
        "_ttm": {
            "eps": _ttm_vals.get("EPS"),
            "owner_earnings": _ttm_oe,
            "free_cash_flow": _ttm_fcf,
            "net_income": _ttm_vals.get("Net_Income"),
            "used": _ttm_used,
            "as_of": _ttm_asof,
            "annual_eps": (by_horizon.get("EPS") or {}).get(0),
        },
        "_last_fy_end": max(raw_series["EPS"].keys()) if raw_series.get("EPS") else None,
        # Full {fiscal_year_end: value} series (split-adjusted), not
        # horizon-mapped: dividend streaks need every year, and the
        # historical P/E needs each year's EPS paired with its own price.
        "_dividends_per_share_history": raw_series.get("Dividends_Per_Share", {}),
        "_eps_history_by_date": raw_series.get("EPS", {}),
    }


def get_financial_history(ticker: str) -> Optional[Dict[str, Any]]:
    """Convenience wrapper (no split adjustment). Never raises."""
    raw, status = fetch_raw_companyfacts(ticker)
    if raw is None:
        return None
    try:
        return _build_financial_history(raw)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Prices (yfinance): history + splits, latest price, historical P/E
# ---------------------------------------------------------------------------

PRICE_HISTORY_YEARS = 16  # enough to cover splits since a 10-year-old filing


def _dividends_from_history(hist: Any, days: int = 400) -> List[Tuple[str, float]]:
    """Dividend payments (date, $/share) from a yfinance history frame,
    most recent last; keeps the last ~`days` days (by date, not count —
    a weekly payer's last 12 payments are only a quarter of its TTM).
    The frame already carries the Dividends column when actions=True,
    so this costs no extra fetch. The default 400-day list is what the
    snapshot stores for display; the TTM/candidate math asks for 800
    days so a payment can be judged against its prior-year same-month
    counterpart (see _drop_special_payments)."""
    out: List[Tuple[str, float]] = []
    try:
        if "Dividends" not in hist.columns:
            return out
        for idx, v in zip(hist.index, hist["Dividends"]):
            v = float(v)
            if v == v and 0 < v < float("inf"):
                out.append((idx.strftime("%Y-%m-%d"), v))
    except Exception:
        return out
    if out:
        cutoff = (date.fromisoformat(out[-1][0]) - timedelta(days=days)).isoformat()
        out = [(d, v) for d, v in out if d > cutoff]
    return out[-60:]


def _parse_payments(payments: List[Tuple[str, float]], splits=None) -> List[Tuple[Any, float]]:
    """[(date_str, $/share)] -> sorted [(date, split-adjusted $/share)].
    Yahoo amounts are raw: a payment before a split is in pre-split
    shares, so adjust to current share terms or TTM yield reads
    multiples too high for a year after a split."""
    parsed: List[Tuple[Any, float]] = []
    for d, v in payments or []:
        try:
            _pd = date.fromisoformat(d)
            v = float(v)
        except (ValueError, TypeError):
            continue
        if not (v == v and 0 < v < float("inf")):
            continue
        for _sd, _ratio in (splits or []):
            try:
                if _ratio and _ratio > 0 and date.fromisoformat(_sd) > _pd:
                    v = v / _ratio
            except (ValueError, TypeError):
                continue
        parsed.append((_pd, v))
    parsed.sort()
    return parsed


def _median_floats(xs: List[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _drop_special_payments(parsed: List[Tuple[Any, float]]) -> List[Tuple[Any, float]]:
    """Remove one-off special payments (>2.5x the typical payment).

    The comparison base is seasonal: a payment is judged against the
    median of payments in the SAME calendar month (prior years) when
    one exists — an international fund's December year-end distribution
    is routinely 3-4x its other quarters, and judging it against the
    all-payment median dropped it as a "special", gutting TTM income
    (VXUS read ~$0.62 against a true ~$2.15). To be dropped, a payment
    must dwarf BOTH that seasonal base and the all-payment median:
    the same-month base alone misfires on a raise (NVDA's first
    December at the new $0.25 rate vs last December's $0.01), while a
    genuine one-off special dwarfs both. It must also be ISOLATED —
    no other payment at >= half its size anywhere in the list. A
    special is a one-off by definition; a raised rate repeats, and
    with a long old-rate history both medians sit at the old rate, so
    size alone would drop a genuine 25x raise (NVDA 0.01 -> 0.25)
    payment by payment. Needs the ~800-day payment list to see
    prior-year counterparts; on a shorter list December has no
    counterpart and the all-payment base governs."""
    if len(parsed) < 4:
        return parsed
    kept: List[Tuple[Any, float]] = []
    for i, (d, v) in enumerate(parsed):
        same_month = [amt for j, (od, amt) in enumerate(parsed)
                      if j != i and od.month == d.month]
        base = _median_floats(
            [amt for j, (_od, amt) in enumerate(parsed) if j != i])
        if same_month:
            base = max(base, _median_floats(same_month))
        _isolated = not any(j != i and amt >= 0.5 * v
                            for j, (_od, amt) in enumerate(parsed))
        if base > 0 and v > 2.5 * base and _isolated:
            continue
        kept.append((d, v))
    return kept if len(kept) >= 3 else parsed


def _payment_frequency(parsed: List[Tuple[Any, float]]) -> Optional[int]:
    """Payments per year (52/12/4/2/1) from the median gap between
    consecutive payments, or None when it can't be established."""
    if len(parsed) < 3:
        return None
    gaps = sorted((parsed[i + 1][0] - parsed[i][0]).days for i in range(len(parsed) - 1))
    med = gaps[len(gaps) // 2]
    for lo, hi, n in ((5, 10, 52), (20, 40, 12), (75, 110, 4),
                      (150, 200, 2), (300, 400, 1)):
        if lo <= med <= hi:
            return n
    return None


def _ttm_dividends(payments: List[Tuple[str, float]], splits=None) -> Optional[float]:
    """Trailing-12-month dividends per share from [(date, $/share)].
    The payment frequency is read from the median gap between recent
    payments (monthly -> last 12, quarterly -> last 4, semiannual ->
    last 2, annual -> last 1); when the frequency can't be established
    the sum of payments in the 365 days up to the latest payment is
    used. A plain 365-day window would catch five quarterly payments
    whenever the year-ago distribution lands on the boundary, so the
    count is set by frequency, not by the window. One-off specials are
    dropped first (seasonally — see _drop_special_payments). None
    when there are no payments."""
    if not payments:
        return None
    _parsed = _parse_payments(payments, splits)
    if not _parsed:
        return None
    if (date.today() - _parsed[-1][0]).days > 400:
        # Suspended dividend: never present years-old payments as a
        # live trailing yield.
        return None
    _parsed = _drop_special_payments(_parsed)
    _n = _payment_frequency(_parsed)
    if _n is not None:
        return sum(v for _d, v in _parsed[-_n:])
    latest = _parsed[-1][0]
    cutoff = latest - timedelta(days=365)
    total = sum(v for d, v in _parsed if d > cutoff)
    return total if total > 0 else None


def _declared_dps_candidate(payments: List[Tuple[str, float]], splits=None):
    """Forward annual DPS implied by recent declared payments:
    (dps, latest_payment_date_str) or (None, None).

    Base figure is the TTM sum at the established payment frequency.
    When the latest payment's rate has already REPEATED (another
    payment within 0.5% of it in the last ~400 days — a raise actually
    paid at least twice, e.g. NVDA 0.01 -> 0.25/quarter), the run rate
    (latest x payments/year) replaces the TTM sum if higher, because
    a mid-year raise otherwise takes a full year to reach the income
    figure. A lone unrepeated latest payment never annualizes — it
    may be a special or a seasonal spike — so gradual monthly raisers
    (O, +$0.002-0.004/month) stay on the TTM sum. Run-rate uplift is
    monthly/quarterly only: semiannual/annual payments are routinely
    uneven across the year. Stale payers (>400 days since the last
    payment) get no candidate."""
    _parsed = _parse_payments(payments, splits)
    if not _parsed:
        return None, None
    if (date.today() - _parsed[-1][0]).days > 400:
        return None, None
    _regular = _drop_special_payments(_parsed)
    _latest_date = _regular[-1][0]
    _n = _payment_frequency(_regular)
    if _n is not None:
        _ttm = sum(v for _d, v in _regular[-_n:])
    else:
        _cutoff = _latest_date - timedelta(days=365)
        _ttm = sum(v for d, v in _regular if d > _cutoff)
    if _ttm <= 0:
        return None, None
    _candidate = _ttm
    if _n in (4, 12) and len(_regular) >= 3:
        _latest_v = _regular[-1][1]
        _repeated = any(
            abs(v - _latest_v) <= 0.005 * _latest_v
            for d, v in _regular[:-1]
            if (_latest_date - d).days <= 400
        )
        if _repeated:
            _candidate = max(_candidate, _latest_v * _n)
    return _candidate, _latest_date.isoformat()


def get_price_history(ticker: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    One yfinance call -> daily (split-adjusted, NOT dividend-adjusted)
    closes + the stock-split history. Returns (bundle, status) with status
    "ok", "empty" (Yahoo has no data -- delisted/unknown) or "error".
    bundle = {"closes": {date: close}, "splits": [(date, ratio)],
              "last_close": float, "last_date": str,
              "dividends": [(date, $/share)], "ttm_dividends": float|None,
              "dps_candidate": float|None, "dps_candidate_date": str|None}
    """
    try:
        import yfinance as yf

        start = (date.today() - timedelta(days=365 * PRICE_HISTORY_YEARS)).isoformat()
        try:
            hist = yf.Ticker(normalize_ticker(ticker)).history(
                start=start, auto_adjust=False, actions=True, timeout=25
            )
        except TypeError:
            hist = yf.Ticker(normalize_ticker(ticker)).history(
                start=start, auto_adjust=False, actions=True
            )
        if hist is None or hist.empty:
            return None, "empty"
        closes = {
            idx.strftime("%Y-%m-%d"): float(c)
            for idx, c in zip(hist.index, hist["Close"])
            if c == c and 0 < float(c) < float("inf")  # drop NaN/zero/inf
        }
        if not closes:
            return None, "empty"
        splits: List[Tuple[str, float]] = []
        if "Stock Splits" in hist.columns:
            for idx, v in zip(hist.index, hist["Stock Splits"]):
                v = float(v)
                if v == v and 0 < v < float("inf") and v != 1.0:
                    splits.append((idx.strftime("%Y-%m-%d"), v))
        dividends = _dividends_from_history(hist)
        # TTM / forward-DPS math runs on ~800 days of payments so a
        # payment can be judged against its prior-year same-month
        # counterpart (December year-end distributions); the stored
        # "dividends" list stays at ~400 days for display/upcoming use.
        dividends_wide = _dividends_from_history(hist, days=800)
        cand, cand_date = _declared_dps_candidate(dividends_wide, splits)
        last_date = max(closes)
        return (
            {"closes": closes, "splits": splits, "dividends": dividends,
             "ttm_dividends": _ttm_dividends(dividends_wide, splits),
             "dps_candidate": cand, "dps_candidate_date": cand_date,
             "last_close": closes[last_date], "last_date": last_date},
            "ok",
        )
    except Exception:
        return None, "error"


def get_latest_price(ticker: str) -> Optional[Tuple[float, str]]:
    """Cheap latest close -> (price, date), or None on failure."""
    try:
        import yfinance as yf

        try:
            hist = yf.Ticker(normalize_ticker(ticker)).history(period="5d", auto_adjust=False, timeout=15)
        except TypeError:
            hist = yf.Ticker(normalize_ticker(ticker)).history(period="5d", auto_adjust=False)
        if hist is None or hist.empty:
            return None
        closes = [(idx.strftime("%Y-%m-%d"), float(c)) for idx, c in zip(hist.index, hist["Close"])
                  if c == c and 0 < float(c) < float("inf")]
        if not closes:
            return None
        last_date, price = max(closes)
        return price, last_date
    except Exception:
        return None


def _nearest_price_on_or_before(
    price_by_date: Dict[str, float], target_date_str: str, max_lookback_days: int = 10
) -> Optional[float]:
    """Close on target date or the nearest prior trading day."""
    try:
        y, m, d = (int(x) for x in target_date_str.split("-"))
        target = date(y, m, d)
        for offset in range(0, max_lookback_days + 1):
            candidate = (target - timedelta(days=offset)).isoformat()
            if candidate in price_by_date:
                return price_by_date[candidate]
        return None
    except Exception:
        return None


def historical_median_pe(
    closes: Dict[str, float], eps_by_date: Dict[str, float]
) -> Optional[float]:
    """
    Multi-year historical P/E: each past fiscal year's (split-adjusted) EPS
    paired with the close on/near THAT year-end, then the median ratio.
    Median (not mean) so one year of near-zero EPS can't blow the average
    up. Loss years are skipped. None if no year can be paired.

    Why not today's P/E: if "historical PE" is today's price/EPS, Sticker
    Price becomes proportional to today's price (while under the growth
    cap) and "% undervalued" stops depending on price at all.
    """
    _pos_eps = sorted(float(v) for v in (eps_by_date or {}).values()
                      if isinstance(v, (int, float)) and v > 0)
    _med_eps = _pos_eps[len(_pos_eps) // 2] if _pos_eps else 0.0
    ratios = []
    _used_ends: List[str] = []
    for end_date, eps_val in sorted((eps_by_date or {}).items(), reverse=True):
        try:
            eps_val = float(eps_val)
        except (TypeError, ValueError):
            continue
        if eps_val <= 0 or (_med_eps > 0 and eps_val < 0.05 * _med_eps):
            continue  # near-zero EPS year: ratio is noise, clipped or not
        if any(abs(_days_between(end_date, u) or 9999) < 270 for u in _used_ends):
            continue  # stub/FY-change ends must not double-weight a year
        price = _nearest_price_on_or_before(closes, end_date)
        if price is not None and price > 0:
            # Clip, don't drop: dropping >100 years biased the median
            # down and gave persistently high-multiple names no P/E at
            # all (hence no Sticker). The 2x-growth cap binds anyway.
            ratios.append(min(price / eps_val, 100.0))
            _used_ends.append(end_date)
    if len(ratios) < 3:
        # Two ratios like [15, 400] median to 207 and feed the Sticker
        # P/E cap; too little history is no P/E, honestly.
        return None
    return statistics.median(ratios)

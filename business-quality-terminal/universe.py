"""
universe.py

Ticker universes for the market scanner:
  - S&P 500 (Wikipedia constituent table)
  - Every common-stock listing on NYSE + Nasdaq (SEC's exchange-tagged
    ticker file, ~6,000 symbols). OTC/pink-sheet names are excluded; funds,
    shells and loss-makers drop out quickly during the scan itself.
"""

from __future__ import annotations

import re
from io import StringIO
from typing import List

import pandas as pd
import requests

from data_fetcher import (
    SEC_TICKER_HEADERS,
    SEC_USER_AGENT,
    _get_ticker_to_cik,
    cached,
    normalize_ticker,
    sec_get,
)

WIKIPEDIA_SP500_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
SEC_EXCHANGE_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
US_EXCHANGES = {"NYSE", "NASDAQ"}

# Used ONLY if the live fetch fails, so the scanner degrades visibly
# (a ~50 ticker universe) instead of crashing.
_FALLBACK_TICKERS: List[str] = [
    "AAPL", "MSFT", "AMZN", "GOOGL", "META", "NVDA", "BRK-B", "TSLA", "UNH",
    "JNJ", "V", "XOM", "WMT", "JPM", "PG", "MA", "HD", "CVX", "MRK", "ABBV",
    "PEP", "KO", "COST", "AVGO", "MCD", "PFE", "TMO", "CSCO", "ACN", "ABT",
    "DHR", "LIN", "VZ", "ADBE", "NKE", "CRM", "NEE", "TXN", "PM", "WFC",
    "RTX", "UNP", "BMY", "QCOM", "UPS", "HON", "ORCL", "SBUX", "LOW", "IBM",
]


@cached(ttl_seconds=24 * 60 * 60)
def _fetch_sp500_tickers():
    """Live S&P 500 list, or None on failure (None is never cached, so
    one transient Wikipedia failure cannot shrink the scan universe
    to the fallback list for 24h)."""
    try:
        resp = requests.get(
            WIKIPEDIA_SP500_URL, headers={"User-Agent": SEC_USER_AGENT}, timeout=15
        )
        resp.raise_for_status()
        table = pd.read_html(StringIO(resp.text))[0]
        tickers = [normalize_ticker(t) for t in table["Symbol"].astype(str)]
        tickers = list(dict.fromkeys(t for t in tickers if t and t != "NAN"))
        return tickers if len(tickers) >= 400 else None
    except Exception:
        return None


def get_sp500_tickers() -> List[str]:
    return _fetch_sp500_tickers() or list(_FALLBACK_TICKERS)


# Non-common securities sharing the common stock's CIK: preferreds
# (BAC-PL), warrants (-W/-WS), units (-U), rights (-R). Scanning one
# values common EPS against a ~$25 preferred price and can surface
# it as a Top 25 candidate. Class shares (BRK-B, BF-B) stay.
_NON_COMMON_SUFFIX = re.compile(r"-(P[A-Z]?|W|WS|WT|WTA|U|UN|R|RT|RI)$")


@cached(ttl_seconds=24 * 60 * 60)
def _fetch_all_us_listed_tickers():
    """NYSE + Nasdaq common tickers from SEC's exchange file, one per
    CIK (dual-class duplicates scan once). None on failure — never
    cached, so a transient SEC failure cannot shrink the universe
    for 24h."""
    try:
        resp = sec_get(SEC_EXCHANGE_TICKERS_URL, SEC_TICKER_HEADERS, timeout=30)
        resp.raise_for_status()
        payload = resp.json()
        fields = payload["fields"]
        t_idx, e_idx = fields.index("ticker"), fields.index("exchange")
        c_idx = fields.index("cik") if "cik" in fields else None
        by_cik = {}
        plain = set()
        for row in payload["data"]:
            if str(row[e_idx]).upper() not in US_EXCHANGES or not row[t_idx]:
                continue
            ticker = normalize_ticker(row[t_idx])
            if not ticker or _NON_COMMON_SUFFIX.search(ticker):
                continue
            if c_idx is None:
                plain.add(ticker)
                continue
            cik = row[c_idx]
            # Prefer no-hyphen, then -B class, then shortest/alpha.
            rank = ("-" in ticker, not ticker.endswith("-B"), len(ticker), ticker)
            if cik not in by_cik or rank < by_cik[cik][0]:
                by_cik[cik] = (rank, ticker)
        tickers = sorted(plain) if c_idx is None else sorted(t for _r, t in by_cik.values())
        return tickers if len(tickers) >= 1000 else None
    except Exception:
        return None


def get_all_us_listed_tickers() -> List[str]:
    tickers = _fetch_all_us_listed_tickers()
    if tickers:
        return tickers
    # Fall back to the SMALL list only. The full ticker->CIK map is
    # OTC/pink/funds/warrants with no dedupe — thousands long, so the
    # app's fallback-size guard wouldn't trigger and a transient SEC
    # failure became a multi-hour OTC scan labeled NYSE+Nasdaq,
    # overwriting the saved scan.
    return list(_FALLBACK_TICKERS)

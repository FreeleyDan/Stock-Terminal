"""
storage.py

Persists the portfolio, watchlist, and Buffett notes to user_data.json
next to the app so they survive restarts. (On Streamlit Community Cloud
the filesystem is ephemeral — a sleep/restart can wipe these files, which
is why the app also offers Download for the portfolio and saves
the last scan to a file. Export anything you want to keep.)

Google Sheets backend: when Streamlit secrets carry a sheet id and a
service-account credential, the same data ALSO lives in a Google Sheet
(worksheet "data": header row + one JSON chunk per row), and the Sheet is
the source of truth — a Cloud reboot can no longer wipe the portfolio
(it did exactly that on Nov 6, 2026). The local file stays as a cache
and fallback. Sheets only engages for the default DATA_FILE path, so
test paths always stay local. gspread is imported lazily, so a missing
dependency can never crash startup; every Sheets failure falls back to
local and a save never raises.

Last-scan results are saved as a pickle (not JSON) because snapshots
carry integer-keyed gatekeeper dicts that JSON would turn into strings.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import pickle
import shutil
import threading
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from data_fetcher import normalize_ticker

DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_data.json")
SCAN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_scan.pkl")

NOTE_FIELDS = ("meaning", "management", "moat_type", "thesis", "sell_trigger")

# Manual dividend data the user fills in when SEC filings don't carry a
# field. Stored per ticker, and ALWAYS flagged as manual in the UI (✏️) —
# manual values never pretend to be pulled data. Only these fields can
# be set manually, and only in the dividend tab.
MANUAL_FIELDS = (
    "dividend_per_share",  # $ per share, latest annual
    "payout_ratio",  # decimal, e.g. 0.54 for 54%
    "dividend_growth_5yr",  # decimal CAGR, e.g. 0.10 for 10%
    "dividend_streak",  # int, consecutive years of dividend increases
    "fcf_dividend_coverage",  # x, free cash flow per share / DPS
    "debt_ratio",  # x, long-term debt / owner earnings
)

# Manual sector tag (string, not numeric): user-entered and flagged
# ✏️. It is the OVERRIDE, not the only source: snapshots also carry
# an auto-detected sector ("sector_auto", from the SEC submissions
# SIC — data_fetcher.classify_sector), and the effective sector used
# by signals / the dividend safety score is manual when set, else
# auto (signals.effective_sector).
MANUAL_SECTOR_OPTIONS = ("Utility", "REIT", "Other / standard")


def _empty() -> Dict[str, Any]:
    return {
        "portfolio": [], "watchlist": [], "notes": {}, "manual": {},
        "portfolios": {"Main": []}, "watchlists": {"Main": []},
        "portfolio_cash": {"Main": 0.0}, "scan_presets": {"undervalued": {}, "dividend": {}},
        "signal_log": [], "portfolio_account_types": {"Main": "Not set"},
        "tax_rates": {"lt_pct": 0.0, "st_pct": 0.0, "ca_pct": 0.0}, "sales_log": [],
        "dividend_income_goal": 0.0,
        "dividend_watch": {}, "dividend_goal_history": [],
        "holdings_baseline": {}, "filing_notes": {},
    }


def _parse_date(value: Any) -> Optional[str]:
    """Normalize a date to YYYY-MM-DD, or None if it is not a real date.
    Accepts 'YYYY-MM-DD' and 'MM-DD-YYYY' strings and date/datetime
    objects. Storage stays YYYY-MM-DD; the UI shows MM-DD-YYYY."""
    if value is None or value == "":
        return None
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d")
        except Exception:
            return None
    text = str(value).strip()[:10]
    from datetime import datetime as _dt
    for _fmt in ("%Y-%m-%d", "%m-%d-%Y"):
        try:
            return _dt.strptime(text, _fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    return None


def today_pt(now: Optional[datetime] = None) -> date:
    """Today's date in the user's timezone (America/Los_Angeles).

    Streamlit Cloud servers run UTC, so a bare datetime.now() rolls
    over to tomorrow in the PT evening (~4-5 PM) — a day early for
    long/short-term tax status, sale dates, and month boundaries in
    the goal history. Every "today" the user sees should come from
    here. `now` is injectable for tests: a naive value is read as
    UTC, an aware value is converted."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:
        tz = timezone(timedelta(hours=-8))  # PST offset; DST off by an hour at worst
    if now is None:
        return datetime.now(tz).date()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(tz).date()


def _clean_holding(row: Any) -> Optional[Dict[str, Any]]:
    """One holding: ticker, shares, avg_cost, plus optional target_pct
    (0-100, % of account), drip (bool), and purchase_date (YYYY-MM-DD).
    Missing optionals stay None/False. Purchase date is a single-lot
    assumption: if you bought in multiple lots, one date cannot split
    long-term vs short-term per lot — the UI says so."""
    if not isinstance(row, dict) or not normalize_ticker(row.get("ticker", "")):
        return None
    _shares = _to_float(row.get("shares"))
    _cost = _to_float(row.get("avg_cost"))
    holding: Dict[str, Any] = {
        "ticker": normalize_ticker(row["ticker"]),
        "shares": _shares if (_shares is not None and _shares >= 0) else None,
        "avg_cost": _cost if (_cost is not None and _cost >= 0) else None,
    }
    target = _to_float(row.get("target_pct"))
    if target is not None:
        holding["target_pct"] = max(0.0, min(100.0, target))
    _drip = row.get("drip")
    holding["drip"] = _drip if isinstance(_drip, bool) else (
        str(_drip).strip().lower() in ("true", "1", "yes") if _drip is not None else False)
    purchase_date = _parse_date(row.get("purchase_date"))
    if purchase_date:
        holding["purchase_date"] = purchase_date
    return holding


ACCOUNT_TYPES = ("Taxable", "Roth IRA", "Traditional IRA", "Not set")


def _dedupe_holdings(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge duplicate rows for the same ticker in one portfolio.

    Holdings are single-lot by design (see _clean_holding), so two
    rows for one ticker are always the same position entered twice —
    but the code paths disagreed about them: the Dashboard summed
    both, record-a-sale's share check read the last row while its
    reduction loop hit every row, and the rebase merge keyed by
    ticker collapsed them silently. Merging here, once, makes every
    consumer see the same single row: shares summed, avg_cost
    share-weighted over the rows that carry both, earliest purchase
    date, DRIP if any row drips, first target_pct seen."""
    merged: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for row in rows:
        ticker = row["ticker"]
        if ticker not in merged:
            merged[ticker] = dict(row)
            order.append(ticker)
            continue
        cur = merged[ticker]
        cur_sh, new_sh = cur.get("shares"), row.get("shares")
        if cur_sh is None and new_sh is None:
            total_sh = None
        else:
            total_sh = (cur_sh or 0.0) + (new_sh or 0.0)
        # Share-weighted cost over rows carrying both shares and cost.
        _num = 0.0
        _den = 0.0
        for r in (cur, row):
            if r.get("shares") is not None and r.get("avg_cost") is not None:
                _num += r["shares"] * r["avg_cost"]
                _den += r["shares"]
        if _den > 0:
            cur["avg_cost"] = _num / _den
        elif cur.get("avg_cost") is None:
            cur["avg_cost"] = row.get("avg_cost")
        cur["shares"] = total_sh
        _dates = [d for d in (cur.get("purchase_date"), row.get("purchase_date")) if d]
        if _dates:
            cur["purchase_date"] = min(_dates)
        elif "purchase_date" in cur and cur.get("purchase_date") is None:
            cur.pop("purchase_date", None)
        cur["drip"] = bool(cur.get("drip") or row.get("drip"))
        if cur.get("target_pct") is None and row.get("target_pct") is not None:
            cur["target_pct"] = row["target_pct"]
    return [merged[t] for t in order]


def _clean_portfolios(raw: Any, legacy: Any) -> Dict[str, List[Dict[str, Any]]]:
    """Named portfolios. Legacy single-list files migrate to {"Main": [...]}.
    Empty names are dropped; a file with no portfolios at all gets Main."""
    portfolios: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(raw, dict):
        for name, rows in raw.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(rows, list):
                continue
            cleaned = [h for h in (_clean_holding(r) for r in rows) if h is not None]
            portfolios[name.strip()] = _dedupe_holdings(cleaned)
    if isinstance(legacy, list) and legacy and not any(portfolios.values()):
        # Present-but-empty named portfolios must not suppress a full
        # legacy list — that silently vanished holdings on clean.
        cleaned = [h for h in (_clean_holding(r) for r in legacy) if h is not None]
        if cleaned:
            portfolios["Main"] = _dedupe_holdings(cleaned)
    if not portfolios:
        portfolios["Main"] = []
    return portfolios


def _clean_watchlists(raw: Any, legacy: Any) -> Dict[str, List[str]]:
    watchlists: Dict[str, List[str]] = {}
    if isinstance(raw, dict):
        for name, tickers in raw.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(tickers, list):
                continue
            cleaned = list(dict.fromkeys(t for t in (normalize_ticker(t) for t in tickers) if t))
            watchlists[name.strip()] = cleaned
    if isinstance(legacy, list) and legacy and not any(watchlists.values()):
        cleaned = list(dict.fromkeys(t for t in (normalize_ticker(t) for t in legacy) if t))
        if cleaned:
            watchlists["Main"] = cleaned
    if not watchlists:
        watchlists["Main"] = []
    return watchlists


def _clean_manual(raw_manual: Any) -> Dict[str, Any]:
    """Validate manual entries: known fields only, numeric, streak as int."""
    manual: Dict[str, Any] = {}
    if not isinstance(raw_manual, dict):
        return manual
    for ticker, entry in raw_manual.items():
        clean_ticker = normalize_ticker(ticker or "")
        if not clean_ticker or not isinstance(entry, dict):
            continue
        clean: Dict[str, Any] = {}
        for k in MANUAL_FIELDS:
            if k not in entry or entry.get(k) is None or entry.get(k) == "":
                continue
            if k == "dividend_streak":
                if isinstance(entry[k], bool):
                    continue
                try:
                    _streak = int(entry[k])
                except (TypeError, ValueError):
                    continue
                if 0 <= _streak <= 100:
                    clean[k] = _streak
            else:
                v = _to_float(entry.get(k))
                _lo = -1.0 if k == "dividend_growth_5yr" else 0.0
                # Magnitude caps: a typo'd extra zero (DPS $1,610, payout
                # 5400%) must not poison income/filters/safety. Reject
                # the field, same as out-of-range lows.
                _hi = {"dividend_per_share": 10000.0, "payout_ratio": 5.0,
                       "dividend_growth_5yr": 1.0,
                       "fcf_dividend_coverage": 1000.0,
                       "debt_ratio": 1000.0}.get(k, float("inf"))
                if v is not None and _lo <= v <= _hi:
                    clean[k] = v
        sector = entry.get("sector")
        if isinstance(sector, str) and sector in MANUAL_SECTOR_OPTIONS:
            clean["sector"] = sector
        if clean:
            manual[clean_ticker] = clean
    return manual


def _to_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None  # True is not 1.0 shares / $1.00 DPS
    try:
        f = float(value)
        # NaN and Inf -> None (Inf persisted as JSON Infinity and
        # poisoned totals/filters downstream).
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _clean_dividend_watch(raw_watch: Any) -> Dict[str, Any]:
    """Validate the payout baselines for the dividend-cut watch: one entry
    per ticker with the last seen payout ratio and the date it was set.
    (Dividend cuts themselves are judged from the actual payment history
    in the snapshot, not from this baseline.)"""
    watch: Dict[str, Any] = {}
    if not isinstance(raw_watch, dict):
        return watch
    for ticker, entry in raw_watch.items():
        clean_ticker = normalize_ticker(ticker or "")
        if not clean_ticker or not isinstance(entry, dict):
            continue
        watch[clean_ticker] = {
            "payout": _to_float(entry.get("payout")),
            "date": _parse_date(entry.get("date")),
        }
    return watch


def _clean_dividend_goal_history(raw_history: Any) -> List[Dict[str, Any]]:
    """Validate the monthly income-vs-goal log: one entry per YYYY-MM month."""
    history: List[Dict[str, Any]] = []
    if not isinstance(raw_history, list):
        return history
    for entry in raw_history:
        if not isinstance(entry, dict):
            continue
        month = str(entry.get("month", ""))[:7]
        if len(month) != 7 or month[4] != "-":
            continue
        try:
            _mm = int(month[5:7])
            int(month[:4])
        except ValueError:
            continue
        if not (1 <= _mm <= 12):
            continue
        history.append({
            "month": month,
            "income": _to_float(entry.get("income")) or 0.0,
            "goal": _to_float(entry.get("goal")) or 0.0,
            "buys": _to_float(entry.get("buys")) or 0.0,
            "raises": _to_float(entry.get("raises")) or 0.0,
        })
    by_month = {e["month"]: e for e in history}
    history = [by_month[m] for m in sorted(by_month)]
    return history[-24:]


def _clean_holdings_baseline(raw_baseline: Any) -> Dict[str, Any]:
    """Validate the last-seen holdings state used to attribute income
    changes: one entry per ticker with shares, DPS, income and the date
    it was seen."""
    baseline: Dict[str, Any] = {}
    if not isinstance(raw_baseline, dict):
        return baseline
    for ticker, entry in raw_baseline.items():
        # Keys are "Portfolio|TICKER" (portfolio case preserved) or a
        # legacy bare ticker. Normalizing the whole key uppercased the
        # portfolio name, so every load missed the baseline and
        # attribution never accumulated.
        raw_key = str(ticker or "")
        if "|" in raw_key:
            pf_part, _, tk_part = raw_key.partition("|")
            clean_ticker = f"{pf_part.strip()}|{normalize_ticker(tk_part)}"
            if not pf_part.strip() or not normalize_ticker(tk_part):
                continue
        else:
            clean_ticker = normalize_ticker(raw_key)
        if not clean_ticker or not isinstance(entry, dict):
            continue
        baseline[clean_ticker] = {
            "shares": _to_float(entry.get("shares")),
            "dps": _to_float(entry.get("dps")),
            "income": _to_float(entry.get("income")),
            "date": _parse_date(entry.get("date")),
        }
    return baseline


def _clean_loaded(data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate/clean a parsed user-data dict (from disk or Sheets)."""
    if not isinstance(data, dict):
        return _empty()

    portfolios = _clean_portfolios(data.get("portfolios"), data.get("portfolio", []))
    watchlists = _clean_watchlists(data.get("watchlists"), data.get("watchlist", []))
    # Legacy keys stay populated (first portfolio / watchlist) so older
    # callers keep working; new code should use portfolios/watchlists.
    portfolio = portfolios.get("Main") or next(iter(portfolios.values()), [])
    watchlist = watchlists.get("Main") or next(iter(watchlists.values()), [])
    cash: Dict[str, float] = {}
    raw_cash = data.get("portfolio_cash", {}) or {}
    if isinstance(raw_cash, dict):
        for name, v in raw_cash.items():
            f = _to_float(v)
            if isinstance(name, str) and name.strip() and f is not None:
                cash[name.strip()] = max(0.0, f)
    presets: Dict[str, Dict[str, Any]] = {"undervalued": {}, "dividend": {}}
    raw_presets = data.get("scan_presets", {}) or {}
    if isinstance(raw_presets, dict):
        for tab in ("undervalued", "dividend"):
            tab_presets = raw_presets.get(tab, {}) or {}
            if isinstance(tab_presets, dict):
                presets[tab] = {}
                for k, v in tab_presets.items():
                    if not isinstance(k, str) or not isinstance(v, dict) or k == "(sliders)":
                        continue
                    clean_v = {}
                    for pk, pv in v.items():
                        if pk == "quality_first":
                            clean_v[pk] = pv is True or pv == "true"
                        elif pk in ("div_years",):
                            f = _to_float(pv)
                            clean_v[pk] = int(f) if f is not None else 5
                        else:
                            f = _to_float(pv)
                            if f is not None:
                                clean_v[pk] = f
                    presets[tab][k] = clean_v
    log: List[Dict[str, Any]] = []
    for entry in (data.get("signal_log") if isinstance(data.get("signal_log"), list) else []):
        if isinstance(entry, dict) and entry.get("date") and normalize_ticker(entry.get("ticker", "")):
            log.append({
                "date": str(entry["date"])[:10], "ticker": normalize_ticker(entry["ticker"]),
                "portfolio": str(entry.get("portfolio", "") or ""),
                "price": _to_float(entry.get("price")), "sticker": _to_float(entry.get("sticker")),
                "signal": str(entry.get("signal", "")), "lean": str(entry.get("lean", "")),
            })
    notes: Dict[str, Any] = {}
    raw_notes = data.get("notes", {}) or {}
    if isinstance(raw_notes, dict):
        for ticker, note in raw_notes.items():
            clean_ticker = normalize_ticker(ticker or "")
            if not clean_ticker or not isinstance(note, dict):
                continue
            notes[clean_ticker] = {k: note.get(k, "") for k in NOTE_FIELDS}
            # Meaning / Management are 1-5 sliders; coerce anything else to "".
            for k in ("meaning", "management"):
                try:
                    _v = int(notes[clean_ticker][k])
                    notes[clean_ticker][k] = _v if 0 <= _v <= 5 else ""
                except (TypeError, ValueError):
                    notes[clean_ticker][k] = ""
            for k in NOTE_FIELDS:
                if k not in ("meaning", "management") and not isinstance(notes[clean_ticker].get(k), str):
                    notes[clean_ticker][k] = str(notes[clean_ticker].get(k) or "")
    filing_notes: Dict[str, Any] = {}
    raw_filing_notes = data.get("filing_notes", {}) or {}
    if isinstance(raw_filing_notes, dict):
        for ticker, note in raw_filing_notes.items():
            clean_ticker = normalize_ticker(ticker or "")
            if not clean_ticker or not isinstance(note, dict):
                continue
            filing_notes[clean_ticker] = {k: note.get(k, "") for k in FILING_NOTE_FIELDS}
    account_types: Dict[str, str] = {}
    raw_types = data.get("portfolio_account_types", {}) or {}
    if isinstance(raw_types, dict):
        for name, v in raw_types.items():
            if isinstance(name, str) and name.strip() and v in ACCOUNT_TYPES:
                account_types[name.strip()] = v
    for name in portfolios:
        account_types.setdefault(name, "Not set")
    raw_rates = data.get("tax_rates", {}) or {}
    if not isinstance(raw_rates, dict):
        raw_rates = {}
    tax_rates = {
        "lt_pct": max(0.0, min(50.0, _to_float(raw_rates.get("lt_pct")) or 0.0)),
        "st_pct": max(0.0, min(50.0, _to_float(raw_rates.get("st_pct")) or 0.0)),
        "ca_pct": max(0.0, min(20.0, _to_float(raw_rates.get("ca_pct")) or 0.0)),
    }
    sales: List[Dict[str, Any]] = []
    for entry in (data.get("sales_log") if isinstance(data.get("sales_log"), list) else []):
        if isinstance(entry, dict) and normalize_ticker(entry.get("ticker", "")) and _parse_date(entry.get("date")):
            sales.append({
                "date": _parse_date(entry["date"]), "ticker": normalize_ticker(entry["ticker"]),
                "portfolio": str(entry.get("portfolio", "")) or "",
                "shares": _to_float(entry.get("shares")), "sale_price": _to_float(entry.get("sale_price")),
                "avg_cost": _to_float(entry.get("avg_cost")), "gain": _to_float(entry.get("gain")),
                "term": str(entry.get("term", "")) or "",
                "purchase_date": _parse_date(entry.get("purchase_date")),
            })
    return {
        "portfolio": portfolio, "watchlist": list(dict.fromkeys(watchlist)),
        "portfolios": portfolios, "watchlists": watchlists, "portfolio_cash": cash,
        "scan_presets": presets, "signal_log": log,
        "portfolio_account_types": account_types, "tax_rates": tax_rates, "sales_log": sales,
        "dividend_income_goal": max(0.0, _to_float(data.get("dividend_income_goal")) or 0.0),
        "dividend_watch": _clean_dividend_watch(data.get("dividend_watch")),
        "dividend_goal_history": _clean_dividend_goal_history(data.get("dividend_goal_history")),
        "holdings_baseline": _clean_holdings_baseline(data.get("holdings_baseline")),
        "notes": notes, "manual": _clean_manual(data.get("manual", {})),
        "filing_notes": filing_notes,
    }


# ---------------------------------------------------------------------------
# Google Sheets backend (persistent storage)
# ---------------------------------------------------------------------------
# Config comes from Streamlit secrets (the app runs unattended on Cloud):
#   [stock_terminal]
#   sheet_id = "..."
#   [gcp_service_account]
#   type = "service_account"
#   ... (the service-account JSON)
# ...or the env vars STOCK_TERMINAL_SHEET_ID / STOCK_TERMINAL_GCP_SA_JSON
# (handy for local testing). The service account needs the Google Sheets
# API and the Google Drive API enabled, and the sheet shared with it as
# Editor (gspread opens the spreadsheet by key, which uses Drive).
# Single user, single container: last-writer-wins by saved-at timestamp.

SHEETS_WORKSHEET = "data"
SHEETS_MARKER = "STOCK-TERMINAL-DATA"
SHEETS_CHUNK_CHARS = 40000  # Sheets cells cap at 50,000 chars
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Versioned backups (Nov 19, 2026): every changed state is also stamped
# into a "backups" worksheet in the same spreadsheet — one block per
# backup (header row + JSON chunks, same 40k chunking as the live sheet).
# A backup never overwrites the live data; the newest backup is only
# restored automatically when BOTH the live sheet and the local file come
# up empty/wiped (see load_user_data). BACKUP_KEEP hourly backups is
# ~3 days; the nightly Drive copy covers anything older.
SHEETS_BACKUPS_WORKSHEET = "backups"
BACKUP_MARKER = "STOCK-TERMINAL-BACKUP"
BACKUP_KEEP = 72
BACKUP_MIN_SECONDS = 15 * 60  # at most one backup per 15 min while the state keeps changing

_SHEETS_CONFIG: Optional[Tuple[Optional[str], Optional[Dict[str, Any]]]] = None
_LAST_SHEETS_SAVED_AT: Optional[str] = None

# Backup bookkeeping, per process: the hash/time/count of the last backup
# written (or learned from the sheet on first use after a restart), so a
# save only writes a backup when the state actually changed.
_LAST_BACKUP_HASH: Optional[str] = None
_LAST_BACKUP_AT: float = 0.0  # wall-clock seconds, from the backup's saved_at
_LAST_BACKUP_COUNT: int = 0
# A save whose backup was throttled (inside BACKUP_MIN_SECONDS of the
# last one) parks its state here; the next load/save after the window
# flushes it. Without this, a throttled state was only ever backed up
# if a LATER save happened to land after the window — a user who made
# one edit session and closed the app could have zero versioned
# backups of that state.
_PENDING_BACKUP: Optional[Tuple[str, Dict[str, Any]]] = None

# One cached sheet read serves every load_user_data() call for a minute.
# The app calls load_user_data() dozens of times per Streamlit rerun —
# and once per snapshot on the Dividend tab — so without this a few
# clicks exhaust the Sheets API's 60-reads-per-minute-per-user quota and
# every load/save reports the sheet unreachable. A cached read can be up
# to 60s stale vs. edits made outside the app; the app's own writes
# update the cache immediately, so its own saves are never stale.
_SHEETS_READ_TTL_SECONDS = 60.0
_SHEETS_READ_CACHE: Optional[Tuple[float, Optional[Dict[str, Any]], Optional[str], str]] = None
# Last state handed to a caller + its Sheet saved-at: save_user_data
# rebases onto fresher Sheet state slice-by-slice (keys the caller
# didn't change take the fresh value) instead of lost-updating.
#
# The base is PER SESSION: Streamlit serves every browser tab/session
# from one process, so a single process-global base meant tab A's
# save rebased against tab B's load whenever B loaded in between —
# slices A never touched but that differed from B's base were treated
# as "A changed them" and A's stale copy overwrote the fresh Sheet
# value. Bases are keyed by Streamlit session id when one is
# available; _LAST_LOAD_BASE remains the fallback for non-Streamlit
# contexts (tests, producers) and mirrors the most recent set.
_LAST_LOAD_BASE: Optional[Tuple[Optional[str], Dict[str, Any]]] = None
_SESSION_BASES: Dict[str, Tuple[Optional[str], Dict[str, Any]]] = {}


def _current_session_id() -> Optional[str]:
    """The Streamlit session id for this run, or None outside the
    app (tests, cron producers). Never raises."""
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        ctx = get_script_run_ctx()
        return ctx.session_id if ctx is not None else None
    except Exception:
        return None


def _get_base() -> Optional[Tuple[Optional[str], Dict[str, Any]]]:
    sid = _current_session_id()
    if sid is not None and sid in _SESSION_BASES:
        return _SESSION_BASES[sid]
    return _LAST_LOAD_BASE


def _set_base(value: Optional[Tuple[Optional[str], Dict[str, Any]]]) -> None:
    global _LAST_LOAD_BASE
    _LAST_LOAD_BASE = value
    sid = _current_session_id()
    if sid is not None:
        if value is None:
            _SESSION_BASES.pop(sid, None)
        else:
            _SESSION_BASES[sid] = value


def _reset_sheets_read_cache() -> None:
    """Tests only: forget the cached sheet read."""
    global _SHEETS_READ_CACHE
    _SHEETS_READ_CACHE = None


def _sheets_config() -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """(sheet_id, service-account dict) or (None, None). Cached per run."""
    global _SHEETS_CONFIG
    if _SHEETS_CONFIG is not None:
        return _SHEETS_CONFIG
    result: Tuple[Optional[str], Optional[Dict[str, Any]]] = (None, None)
    try:
        env_id = os.environ.get("STOCK_TERMINAL_SHEET_ID", "").strip()
        env_sa = os.environ.get("STOCK_TERMINAL_GCP_SA_JSON", "").strip()
        if env_id and env_sa:
            result = (env_id, json.loads(env_sa))
        else:
            import streamlit as st  # lazy: storage is also used by tests
            secrets = st.secrets
            sheet_id = None
            creds = None
            for _key in ("stock_terminal_sheet_id",):
                try:
                    sheet_id = secrets.get(_key)
                except Exception:
                    pass
            for _key in ("gcp_service_account",):
                try:
                    creds = secrets.get(_key)
                except Exception:
                    pass
            if not sheet_id or not creds:
                try:
                    section = secrets.get("stock_terminal") or {}
                    sheet_id = sheet_id or section.get("sheet_id")
                    creds = creds or section.get("service_account")
                except Exception:
                    pass
            if isinstance(creds, str):
                try:
                    creds = json.loads(creds)
                except Exception:
                    creds = None
            if sheet_id and creds:
                result = (str(sheet_id), dict(creds))
    except Exception:
        result = (None, None)
    _SHEETS_CONFIG = result
    return result


def _reset_sheets_config_cache() -> None:
    """Tests only: forget the cached Sheets config so env changes take effect."""
    global _SHEETS_CONFIG
    _SHEETS_CONFIG = None


def _set_backend_flag(value: str) -> None:
    """Tell the UI which store is live (Dashboard caption). No-op outside Streamlit."""
    try:
        import streamlit as st
        st.session_state["storage_backend"] = value
    except Exception:
        pass


def _set_restore_note(saved_at: Optional[str]) -> None:
    """Remember (for this session only) that the live data was restored
    from a backup, so the UI can say so. No-op outside Streamlit. The
    backend flag itself stays "sheets" — an older app.py ignores this
    extra session key entirely, so a stale deploy can never show a wrong
    storage message because of it."""
    try:
        import streamlit as st
        if saved_at:
            st.session_state["storage_restored_from"] = saved_at
    except Exception:
        pass


def _sheets_worksheet(sheet_id: str, creds: Dict[str, Any]):
    """Open (creating if needed) the 'data' worksheet. Raises on failure."""
    import gspread  # lazy: a missing dep must not break startup
    from google.oauth2.service_account import Credentials

    credentials = Credentials.from_service_account_info(creds, scopes=SHEETS_SCOPES)
    client = gspread.authorize(credentials)
    book = client.open_by_key(sheet_id)
    try:
        return book.worksheet(SHEETS_WORKSHEET)
    except Exception:
        return book.add_worksheet(SHEETS_WORKSHEET, rows=1000, cols=2)


def _sheets_split(text: str) -> List[str]:
    return [text[i:i + SHEETS_CHUNK_CHARS] for i in range(0, len(text), SHEETS_CHUNK_CHARS)] or [""]


def _sheets_read(worksheet) -> Tuple[Optional[Dict[str, Any]], Optional[str], str]:
    """(data, saved_at_iso, state) with state in {"ok", "empty", "corrupt"}.
    "empty" = no marker row yet (fresh sheet). "corrupt" = marker present
    but the JSON won't parse — never overwrite it blindly."""
    try:
        rows = worksheet.get_all_values()
    except Exception:
        return None, None, "corrupt"
    if not rows or not rows[0] or rows[0][0] != SHEETS_MARKER:
        return None, None, "empty"
    header = rows[0]
    saved_at = header[1] if len(header) > 1 else None
    try:
        count = int(header[2]) if len(header) > 2 else 0
    except (TypeError, ValueError):
        return None, None, "corrupt"
    chunks = []
    for r in rows[1:1 + count]:
        if r:
            chunks.append(r[0])
    try:
        data = json.loads("".join(chunks))
    except Exception:
        return None, None, "corrupt"
    if not isinstance(data, dict):
        return None, None, "corrupt"
    return data, saved_at, "ok"


def _open_worksheet(sheet_id: str, creds: Dict[str, Any]):
    """Open the 'data' worksheet, or None on failure (never raises)."""
    try:
        return _sheets_worksheet(sheet_id, creds)
    except Exception:
        return None


def _cached_sheets_read(sheet_id: str, creds: Dict[str, Any]):
    """(data, saved_at, state, worksheet-or-None). A fresh cache hit makes
    no API call and opens no worksheet; callers that need to write must
    open the worksheet themselves. Raises when the sheet can't be opened
    or read and there is no fresh cache to serve. Callers get a deep copy
    of cached data, so mutating a loaded dict never poisons the cache."""
    global _SHEETS_READ_CACHE
    now = time.monotonic()
    if _SHEETS_READ_CACHE is not None:
        read_at, cached_data, cached_saved_at, cached_state = _SHEETS_READ_CACHE
        if now - read_at < _SHEETS_READ_TTL_SECONDS:
            return copy.deepcopy(cached_data), cached_saved_at, cached_state, None
    ws = _sheets_worksheet(sheet_id, creds)
    data, saved_at, state = _sheets_read(ws)
    _SHEETS_READ_CACHE = (now, data, saved_at, state)
    return copy.deepcopy(data), saved_at, state, ws


def _sheets_write(worksheet, data: Dict[str, Any]) -> bool:
    """Replace the sheet contents with header + JSON chunks. Never raises."""
    global _LAST_SHEETS_SAVED_AT, _SHEETS_READ_CACHE
    try:
        text = json.dumps(data, separators=(",", ":"))
        chunks = _sheets_split(text)
        now = datetime.now(timezone.utc).isoformat()
        values = [[SHEETS_MARKER, now, str(len(chunks))]] + [[c] for c in chunks]
        worksheet.clear()
        worksheet.update("A1", values, value_input_option="RAW")
        _LAST_SHEETS_SAVED_AT = now
        # A successful write proves the sheet holds exactly this data —
        # warm the read cache so the next load needs no API call.
        _SHEETS_READ_CACHE = (time.monotonic(), json.loads(text), now, "ok")
        return True
    except Exception:
        return False


def _backup_hash(data: Dict[str, Any]) -> str:
    """Stable fingerprint of a state dict, for 'did anything change?'."""
    try:
        return hashlib.sha256(json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()
    except Exception:
        return ""


def _backups_worksheet(sheet_id: str, creds: Dict[str, Any]):
    """Open (creating if needed) the 'backups' worksheet. Raises on failure."""
    ws = _sheets_worksheet(sheet_id, creds)
    book = ws.spreadsheet
    try:
        return book.worksheet(SHEETS_BACKUPS_WORKSHEET)
    except Exception:
        return book.add_worksheet(SHEETS_BACKUPS_WORKSHEET, rows=1000, cols=2)


def _read_backups(ws) -> List[Dict[str, Any]]:
    """Parse the backups worksheet into [{saved_at, sha, data, start_row}],
    oldest first. Unparseable blocks are skipped, never fatal."""
    out: List[Dict[str, Any]] = []
    try:
        rows = ws.get_all_values()
    except Exception:
        return out
    i = 0
    while i < len(rows):
        r = rows[i] or []
        if r and r[0] == BACKUP_MARKER:
            saved_at = r[1] if len(r) > 1 else None
            try:
                count = int(r[2]) if len(r) > 2 else 0
            except (TypeError, ValueError):
                count = 0
            sha = r[3] if len(r) > 3 else ""
            if count <= 0 or count > 200:
                i += 1  # corrupt header: scan on, don't skip later blocks
                continue
            chunks = []
            for cr in rows[i + 1:i + 1 + count]:
                if cr:
                    chunks.append(cr[0])
            try:
                data = json.loads("".join(chunks))
            except Exception:
                data = None
            if isinstance(data, dict) and (not sha or _backup_hash(data) == sha):
                out.append({"saved_at": saved_at, "sha": sha, "data": data, "start_row": i + 1})
                i += 1 + count
            else:
                i += 1  # unparseable/sha-mismatch: rescan from next row
        else:
            i += 1
    return out


def _write_backup(ws, data: Dict[str, Any], saved_at: str) -> bool:
    """Append one backup block (header + chunks). Never raises."""
    try:
        text = json.dumps(data, separators=(",", ":"))
        chunks = _sheets_split(text)
        sha = _backup_hash(data)
        values = [[BACKUP_MARKER, saved_at, str(len(chunks)), sha]] + [[c] for c in chunks]
        ws.append_rows(values, value_input_option="RAW")
        return True
    except Exception:
        return False


def _prune_backups(ws, backups: List[Dict[str, Any]]) -> None:
    """Drop the oldest backup blocks once the count is well over
    BACKUP_KEEP, keeping the newest BACKUP_KEEP. One delete_rows call on
    the leading rows — never a clear+rewrite, so a failed prune can't
    take the kept backups with it. Never raises."""
    if len(backups) <= BACKUP_KEEP + 8:
        return
    keep = backups[-BACKUP_KEEP:]
    first_kept_row = keep[0].get("start_row") or 1
    if first_kept_row <= 1:
        return
    try:
        ws.delete_rows(1, first_kept_row - 1)
    except Exception:
        pass


def _flush_pending_backup(sheet_id: str, creds: Dict[str, Any]) -> None:
    """Write a previously throttled backup once its window has
    passed. Called at the top of _maybe_backup and from
    load_user_data (loads happen on every render, so a parked backup
    lands within one page view of the window passing). Never raises."""
    global _PENDING_BACKUP
    if _PENDING_BACKUP is None:
        return
    if _LAST_BACKUP_HASH and time.time() - _LAST_BACKUP_AT < BACKUP_MIN_SECONDS:
        return  # window not yet passed
    _pending = _PENDING_BACKUP
    _PENDING_BACKUP = None
    _maybe_backup(sheet_id, creds, _pending[1])


def _maybe_backup(sheet_id: str, creds: Dict[str, Any], data: Dict[str, Any]) -> None:
    """Write a versioned backup when the state changed since the last one
    (and at least BACKUP_MIN_SECONDS passed). Best-effort: never raises,
    never breaks the save that just succeeded. Callers only invoke it on
    the Sheet path, after a successful live write — a guard-refused save
    never reaches here, so a refused save writes no backup."""
    global _LAST_BACKUP_HASH, _LAST_BACKUP_AT, _LAST_BACKUP_COUNT, _PENDING_BACKUP
    try:
        sha = _backup_hash(data)
        if not sha:
            return
        if _looks_wiped(data):
            # A backup of an empty state can never restore anything, and
            # as the newest block it could shadow a real backup. Fresh
            # installs (the only saves that look wiped) write no backup.
            return
        if _LAST_BACKUP_HASH is None:
            # First backup check in this process: learn the last backup
            # from the sheet so a restart doesn't re-backup unchanged data.
            try:
                prior = _read_backups(_backups_worksheet(sheet_id, creds))
                if prior:
                    _LAST_BACKUP_HASH = prior[-1].get("sha") or ""
                    _LAST_BACKUP_COUNT = len(prior)
                    try:
                        _LAST_BACKUP_AT = datetime.fromisoformat(prior[-1].get("saved_at")).timestamp()
                    except Exception:
                        pass
            except Exception:
                pass
        # An older throttled state is still owed a backup: flush it
        # before this save's own throttle decision (it is the older
        # state, so it goes first; this save may then park itself).
        if _PENDING_BACKUP is not None and _PENDING_BACKUP[0] != sha:
            _flush_pending_backup(sheet_id, creds)
        if sha == _LAST_BACKUP_HASH:
            if _PENDING_BACKUP is not None and _PENDING_BACKUP[0] == sha:
                _PENDING_BACKUP = None  # this state is now backed up
            return
        if _LAST_BACKUP_HASH and time.time() - _LAST_BACKUP_AT < BACKUP_MIN_SECONDS:
            # Throttled: park the state so the next load/save after
            # the window writes it, instead of dropping it on the
            # floor (the previous behavior — see _PENDING_BACKUP).
            _PENDING_BACKUP = (sha, copy.deepcopy(data))
            return
        ws = _backups_worksheet(sheet_id, creds)
        saved_at = datetime.now(timezone.utc).isoformat()
        if _write_backup(ws, data, saved_at):
            _LAST_BACKUP_HASH = sha
            _LAST_BACKUP_AT = time.time()
            _LAST_BACKUP_COUNT += 1
            if _PENDING_BACKUP is not None and _PENDING_BACKUP[0] == sha:
                _PENDING_BACKUP = None
            if _LAST_BACKUP_COUNT > BACKUP_KEEP + 8:
                try:
                    _prune_backups(ws, _read_backups(ws))
                    _LAST_BACKUP_COUNT = BACKUP_KEEP
                except Exception:
                    pass
    except Exception:
        pass


def _pick_restore_backup(backups: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Newest backup that is not itself a partial wipe. Backups are
    written on ordinary saves, so the newest blocks can BE the wipe
    (2026-12-17: newest backups held 1/0 and 17/0 holdings). Pick the
    newest whose holdings total is not drastically below the best
    total any backup holds; fall back to the newest overall."""
    if not backups:
        return None
    totals = [_holdings_total(b.get("data")) for b in backups]
    best = max(totals)
    newest = backups[-1]
    if not _drastic_shrink(best, totals[-1], 10):
        return newest
    newest_ts = _parse_sheet_ts(newest.get("saved_at"))
    for backup, total in zip(reversed(backups), reversed(totals)):
        if _drastic_shrink(best, total, 10):
            continue
        # Healthy candidate: use it only if it is within 7 days of the
        # newest backup. Older than that, the drop was probably a
        # legitimate deletion the user lived with — restoring it would
        # resurrect a deleted portfolio.
        cand_ts = _parse_sheet_ts(backup.get("saved_at"))
        if newest_ts is not None and cand_ts is not None and (newest_ts - cand_ts) <= 7 * 86400:
            return backup
        # Unparseable timestamps: don't resurrect on a guess.
        return newest
    return newest


def _restore_newest_backup(sheet_id: str, creds: Dict[str, Any]):
    """Write the newest usable backup into the live 'data' worksheet
    and return (data, saved_at). Returns (None, None) when there is no
    usable backup. Never raises."""
    global _LAST_SHEETS_SAVED_AT, _LAST_BACKUP_HASH
    try:
        backups = _read_backups(_backups_worksheet(sheet_id, creds))
        newest = _pick_restore_backup(backups)
        if newest is None:
            return None, None
        data = newest["data"]
        saved_at = newest.get("saved_at")
        live = _open_worksheet(sheet_id, creds)
        if live is None:
            return None, None
        if _sheets_write(live, data):
            _LAST_SHEETS_SAVED_AT = saved_at
            _LAST_BACKUP_HASH = newest.get("sha") or ""
            return data, saved_at
        return None, None
    except Exception:
        return None, None


# Top 25 scan persistence (Dec 10, 2026): the last scan lives in a local
# pickle, and Streamlit Cloud wipes the container filesystem on
# sleep/restart — the Nov 18 scan was gone by Dec 10 for exactly that
# reason. The "scan" worksheet in the same spreadsheet is the durable
# backup, mirroring the versioned-backups pattern above: one block per
# sync (header row + base64-pickled scan in 40k chunks). Base64, not
# JSON, because snapshots carry integer-keyed gatekeeper dicts that
# JSON would turn into strings. The local pickle stays the primary
# copy — the sheet is only read when the local file is missing, and
# a failed sync never breaks the save that just succeeded.
SHEETS_SCAN_WORKSHEET = "scan"
SCAN_MARKER = "STOCK-TERMINAL-SCAN"
SCAN_KEEP = 3  # keep the newest 3 scan blocks; older ones are pruned
SCAN_MIN_SECONDS = 15 * 60  # at most one scan sync per 15 min unless forced

_LAST_SCAN_HASH: Optional[str] = None
_LAST_SCAN_AT: float = 0.0  # wall-clock seconds, from the scan's saved_at


def _scan_count(scan: Dict[str, Any], key: str) -> int:
    v = scan.get(key) if isinstance(scan, dict) else None
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else 0


def scan_is_complete(scan: Any) -> bool:
    """A scan worth protecting: it finished its whole universe
    (done >= total), was not aborted, and produced at least one
    usable snapshot — an all-error run (done == total, every ticker
    failed) is NOT complete, whatever its "completed" flag says."""
    if not isinstance(scan, dict) or scan.get("aborted"):
        return False
    total, done = _scan_count(scan, "total"), _scan_count(scan, "done")
    snapshots = scan.get("snapshots") if isinstance(scan.get("snapshots"), list) else []
    errors = scan.get("errors") if isinstance(scan.get("errors"), dict) else {}
    return total > 0 and done >= total and len(snapshots) > 0 and len(errors) < total


def scan_would_downgrade(existing: Any, new: Any) -> bool:
    """True when saving `new` over `existing` would lose a complete
    scan: a partial / aborted / all-error run, or a complete scan of
    a SMALLER universe (a 5-ticker custom list must not replace the
    saved S&P 500 scan)."""
    if not scan_is_complete(existing):
        return False
    if not scan_is_complete(new):
        return True
    return _scan_count(new, "total") < _scan_count(existing, "total")


def _scan_worksheet(sheet_id: str, creds: Dict[str, Any]):
    """Open (creating if needed) the 'scan' worksheet. Raises on failure."""
    ws = _sheets_worksheet(sheet_id, creds)
    book = ws.spreadsheet
    try:
        return book.worksheet(SHEETS_SCAN_WORKSHEET)
    except Exception:
        return book.add_worksheet(SHEETS_SCAN_WORKSHEET, rows=1000, cols=2)


def _scan_block_sha(pickled: bytes) -> str:
    try:
        return hashlib.sha256(pickled).hexdigest()
    except Exception:
        return ""


def _read_scan_blocks(ws) -> List[Dict[str, Any]]:
    """Parse the scan worksheet into [{saved_at, sha, scan, start_row}],
    oldest first. Unparseable blocks are skipped, never fatal."""
    out: List[Dict[str, Any]] = []
    try:
        rows = ws.get_all_values()
    except Exception:
        return out
    i = 0
    while i < len(rows):
        r = rows[i] or []
        if r and r[0] == SCAN_MARKER:
            saved_at = r[1] if len(r) > 1 else None
            try:
                count = int(r[2]) if len(r) > 2 else 0
            except (TypeError, ValueError):
                count = 0
            sha = r[3] if len(r) > 3 else ""
            if count <= 0 or count > 500:
                i += 1
                continue
            chunks = []
            for cr in rows[i + 1:i + 1 + count]:
                if cr:
                    chunks.append(cr[0])
            scan = None
            try:
                payload = json.loads("".join(chunks))
                if isinstance(payload, dict) and isinstance(payload.get("b64"), str):
                    _raw = base64.b64decode(payload["b64"])
                    if payload.get("z"):
                        _raw = zlib.decompress(_raw)
                    if not sha or hashlib.sha256(_raw).hexdigest() == sha:
                        scan = pickle.loads(_raw)
            except Exception:
                scan = None
            if isinstance(scan, dict) and isinstance(scan.get("snapshots"), list):
                out.append({"saved_at": saved_at, "sha": sha, "scan": scan, "start_row": i + 1})
                i += 1 + count
            else:
                i += 1
        else:
            i += 1
    return out


def _write_scan_block(ws, scan: Dict[str, Any], saved_at: str) -> bool:
    """Append one scan block (header + base64-pickled chunks). Never raises."""
    try:
        pickled = pickle.dumps(scan)
        # zlib before base64: scan snapshots compress ~3-5x, and the
        # reader refuses blocks over 500 chunks (~20MB) — an
        # uncompressed full-universe scan could exceed that and
        # become silently unrestorable. The header sha stays over
        # the raw pickle, as before. Older uncompressed blocks (no
        # "z" flag) still read back.
        text = json.dumps({"b64": base64.b64encode(zlib.compress(pickled)).decode("ascii"), "z": 1},
                          separators=(",", ":"))
        chunks = _sheets_split(text)
        sha = _scan_block_sha(pickled)
        values = [[SCAN_MARKER, saved_at, str(len(chunks)), sha]] + [[c] for c in chunks]
        ws.append_rows(values, value_input_option="RAW")
        return True
    except Exception:
        return False


def _prune_scan_blocks(ws, blocks: List[Dict[str, Any]]) -> None:
    """Drop the oldest scan blocks once the count is well over SCAN_KEEP,
    keeping the newest SCAN_KEEP. One delete_rows call on the leading
    rows — never a clear+rewrite, so a failed prune can't take the kept
    scans with it. Never raises."""
    if len(blocks) <= SCAN_KEEP + 8:
        return
    keep = blocks[-SCAN_KEEP:]
    first_kept_row = keep[0].get("start_row") or 1
    # Never prune the newest COMPLETE scan: a run of partial syncs
    # after it must not push it out of the keep window — restore
    # prefers it over every partial.
    for block in reversed(blocks):
        if scan_is_complete(block.get("scan")):
            first_kept_row = min(first_kept_row, block.get("start_row") or first_kept_row)
            break
    if first_kept_row <= 1:
        return
    try:
        ws.delete_rows(1, first_kept_row - 1)
    except Exception:
        pass


def sync_scan_to_sheet(scan: Dict[str, Any], force: bool = False) -> bool:
    """Back up a scan result into the 'scan' worksheet. Best-effort:
    returns False (never raises) when Sheets isn't configured, the scan
    is unchanged since the last sync, or the throttle says wait. A
    completed scan passes force=True so it always lands; partial saves
    during a run are throttled to one sync per SCAN_MIN_SECONDS."""
    global _LAST_SCAN_HASH, _LAST_SCAN_AT
    try:
        if not isinstance(scan, dict) or not isinstance(scan.get("snapshots"), list):
            return False
        sheet_id, creds = _sheets_config()
        if not sheet_id or not creds:
            return False
        pickled = pickle.dumps(scan)
        sha = _scan_block_sha(pickled)
        if not sha:
            return False
        if _LAST_SCAN_HASH is None:
            # First sync check in this process: learn the last synced
            # scan from the sheet so a restart doesn't re-sync the same one.
            try:
                prior = _read_scan_blocks(_scan_worksheet(sheet_id, creds))
                if prior:
                    _LAST_SCAN_HASH = prior[-1].get("sha") or ""
                    try:
                        _LAST_SCAN_AT = datetime.fromisoformat(prior[-1].get("saved_at")).timestamp()
                    except Exception:
                        pass
            except Exception:
                pass
        if sha == _LAST_SCAN_HASH:
            return False
        # Throttle BEFORE the downgrade-guard read below: this runs
        # on every partial save during a scan (every 25 tickers), and
        # re-reading every scan block from the Sheet each time burned
        # read quota for a sync that was usually going to be refused
        # anyway. The guard only needs re-checking once a sync
        # actually lands.
        if not force and _LAST_SCAN_HASH and time.time() - _LAST_SCAN_AT < SCAN_MIN_SECONDS:
            return False
        # A partial / all-error / smaller-universe scan never lands
        # in the sheet over a complete larger one — force only
        # bypasses the throttle, not this guard.
        try:
            _prior_blocks = _read_scan_blocks(_scan_worksheet(sheet_id, creds))
        except Exception:
            _prior_blocks = []
        for _block in reversed(_prior_blocks):
            if scan_is_complete(_block.get("scan")):
                if scan_would_downgrade(_block["scan"], scan):
                    return False
                break
        ws = _scan_worksheet(sheet_id, creds)
        saved_at = datetime.now(timezone.utc).isoformat()
        if _write_scan_block(ws, scan, saved_at):
            _LAST_SCAN_HASH = sha
            _LAST_SCAN_AT = time.time()
            try:
                _prune_scan_blocks(ws, _read_scan_blocks(ws))
            except Exception:
                pass
            return True
        return False
    except Exception:
        return False


def restore_scan_from_sheet():
    """Return (scan, saved_at) from the newest parseable scan block in
    the 'scan' worksheet, healing the local pickle on the way so the
    next load is local. Returns (None, None) when Sheets isn't
    configured or no usable block exists. Never raises."""
    global _LAST_SCAN_HASH, _LAST_SCAN_AT
    try:
        sheet_id, creds = _sheets_config()
        if not sheet_id or not creds:
            return None, None
        blocks = _read_scan_blocks(_scan_worksheet(sheet_id, creds))
        if not blocks:
            return None, None
        # Prefer the newest COMPLETED scan: partial mid-run syncs land
        # after it and must not shadow it on restore.
        newest = blocks[-1]
        for block in reversed(blocks):
            if scan_is_complete(block.get("scan")):
                newest = block
                break
        scan = newest["scan"]
        saved_at = newest.get("saved_at")
        save_last_scan(scan, force=True)
        try:
            _LAST_SCAN_HASH = newest.get("sha") or ""
            _LAST_SCAN_AT = datetime.fromisoformat(saved_at).timestamp()
        except Exception:
            pass
        try:
            ts = datetime.fromisoformat(saved_at).timestamp() if saved_at else None
        except Exception:
            ts = None
        return scan, ts
    except Exception:
        return None, None


def _load_from_file(path: str) -> Dict[str, Any]:
    """Read + clean the local JSON file. Never raises; a corrupt file is
    moved aside (.corrupt) and replaced by an empty one."""
    if not os.path.exists(path):
        return _empty()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("bad shape")
    except Exception:
        try:
            shutil.move(path, path + ".corrupt")
        except Exception:
            pass
        return _empty()
    return _clean_loaded(data)


def _file_mtime(path: str) -> Optional[float]:
    try:
        return os.path.getmtime(path)
    except Exception:
        return None


def _parse_sheet_ts(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except Exception:
        return None


def _looks_wiped(data: Any) -> bool:
    """True when a data dict carries none of the user-entered content a
    wipe loses: no holdings, no watchlist tickers, no notes, no manual
    data, no sales, no signal-log entries. The dividend goal, goal
    history and holdings baseline are deliberately NOT checked — the
    Nov 18 wipe kept all three (they are recomputed from holdings), so
    they cannot tell a wipe from a genuinely empty state."""
    if not isinstance(data, dict):
        return True
    portfolios = data.get("portfolios") if isinstance(data.get("portfolios"), dict) else {}
    holdings = sum(len(v) for v in portfolios.values() if isinstance(v, list))
    legacy = data.get("portfolio")
    if isinstance(legacy, list):
        holdings += len(legacy)
    watchlists = data.get("watchlists") if isinstance(data.get("watchlists"), dict) else {}
    tickers = sum(len(v) for v in watchlists.values() if isinstance(v, list))
    legacy_wl = data.get("watchlist")
    if isinstance(legacy_wl, list):
        tickers += len(legacy_wl)
    return (holdings == 0 and tickers == 0
            and not _has_meaningful_content(data.get("notes"))
            and not _has_meaningful_content(data.get("manual"))
            and not data.get("sales_log") and not data.get("signal_log")
            and not _has_meaningful_content(data.get("filing_notes")))


def _has_meaningful_content(value: Any) -> bool:
    """True when a notes/manual/filing-notes value carries real
    content. A blank note ({"NKE": {"meaning": "", "moat_type": ""}})
    is not content and must not defeat the wipe guard."""
    if isinstance(value, dict):
        return any(_has_meaningful_content(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_meaningful_content(v) for v in value)
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None and value is not False


def load_user_data(path: str = DATA_FILE) -> Dict[str, Any]:
    """Never raises. When Google Sheets is configured (and this is the
    default DATA_FILE path — test paths always stay local), the Sheet is
    the source of truth and the local file is a cache/fallback:
    - Sheet empty + local has data -> migrate local up once.
    - Sheet has data -> last-writer-wins by saved-at timestamp, so a
      local save made during a Sheets outage heals the Sheet on next load.
    - Sheet unreachable/corrupt -> local file, so the app keeps working."""
    global _LAST_SHEETS_SAVED_AT
    local = _load_from_file(path)
    _set_base((None, copy.deepcopy(local)))
    if os.path.abspath(path) != DATA_FILE:
        _set_backend_flag("local")
        return local
    sheet_id, creds = _sheets_config()
    if not sheet_id or not creds:
        _set_backend_flag("local")
        return local
    # A backup throttled by an earlier save is flushed here once its
    # window has passed (loads happen on every render). Best-effort.
    try:
        _flush_pending_backup(sheet_id, creds)
    except Exception:
        pass
    try:
        sheet_data, sheet_saved_at, state, ws = _cached_sheets_read(sheet_id, creds)
    except Exception:
        _set_backend_flag("sheets-unavailable")
        return local
    if state == "corrupt":
        _set_backend_flag("sheets-unavailable")
        return local
    if state == "empty":
        if not _looks_wiped(local):
            # A cache hit opens no worksheet — open one only when a write
            # is actually needed.
            ws = ws or _open_worksheet(sheet_id, creds)
            if ws is not None and _sheets_write(ws, local):
                _set_backend_flag("sheets")
            else:
                _set_backend_flag("sheets-unavailable")
        else:
            # Live sheet empty AND local cache empty. A fresh install looks
            # exactly the same — but a fresh install has no backups, so the
            # restore below is a no-op there. If backups exist, the live
            # state was lost; recover the newest one instead of starting
            # from nothing.
            restored, restored_at = _restore_newest_backup(sheet_id, creds)
            if restored is not None:
                _set_backend_flag("sheets")
                _set_restore_note(restored_at)
                try:
                    _write_local_file(_clean_loaded(restored), path)
                except Exception:
                    pass
                return _clean_loaded(restored)
            _set_backend_flag("sheets")
        return local
    # state == "ok": last-writer-wins by saved-at timestamp — except a
    # local file that looks wiped (no holdings, watchlists, notes, manual
    # data, sales, or signal log) never heals the Sheet: that is the
    # Nov 18 wipe shape, and healing from it would overwrite good Sheet
    # data with an empty state. Fall through to the Sheet-wins path
    # instead, which also repairs the local file.
    sheet_data_clean = _clean_loaded(sheet_data)
    local_mtime = _file_mtime(path)
    sheet_ts = _parse_sheet_ts(sheet_saved_at)
    _local_wiped = _looks_wiped(local)
    _sheet_wiped = _looks_wiped(sheet_data_clean)
    if _sheet_wiped and not _local_wiped:
        # Sheet wiped externally, local cache still good: local wins
        # and heals the Sheet even if the wipe's saved-at is newer.
        # (Sheet-wins here returned the wipe AND overwrote the good
        # local copy — the Nov 18 shape with roles reversed.)
        ws = ws or _open_worksheet(sheet_id, creds)
        if ws is not None and _sheets_write(ws, local):
            _set_backend_flag("sheets")
        else:
            _set_backend_flag("sheets-unavailable")
        return local
    if _sheet_wiped and _local_wiped:
        # Both stores look wiped — the Nov 18 shape, but after the guard
        # this can only come from damage outside the app. Recover the
        # newest versioned backup instead of returning an empty state.
        restored, restored_at = _restore_newest_backup(sheet_id, creds)
        if restored is not None:
            _set_backend_flag("sheets")
            _set_restore_note(restored_at)
            try:
                _write_local_file(_clean_loaded(restored), path)
            except Exception:
                pass
            return _clean_loaded(restored)
        # No backup to restore: fall through to the Sheet-wins path below,
        # which returns the (empty) Sheet data without overwriting anything.
    if (local_mtime is not None and sheet_ts is not None and local_mtime > sheet_ts
            and local != sheet_data_clean
            and not (_local_wiped and not _sheet_wiped)
            and not _save_would_shrink(sheet_data_clean, local)):
        # The shrink condition matters: a partial local file (holdings
        # gone, signal log present) with a newer mtime must not heal
        # over a good Sheet — fall through to Sheet-wins instead.
        ws = ws or _open_worksheet(sheet_id, creds)
        if ws is not None and _sheets_write(ws, local):
            _set_backend_flag("sheets")
        else:
            _set_backend_flag("sheets-unavailable")
        return local
    if sheet_saved_at:
        _LAST_SHEETS_SAVED_AT = sheet_saved_at
    _set_backend_flag("sheets")
    if local != sheet_data_clean:
        try:
            _write_local_file(sheet_data_clean, path)
        except Exception:
            pass
    _set_base((sheet_saved_at, copy.deepcopy(sheet_data_clean)))
    return sheet_data_clean


def last_saved_display(path: str = DATA_FILE) -> Optional[str]:
    """When user_data.json was last written on this server, or the Sheet's
    saved-at time when Sheets is the live store; None if nothing saved.
    Used for the persistence note in the UI: Streamlit Cloud's filesystem
    is ephemeral, so a restart or sleep can wipe the file, and the export
    download is the permanent copy. The file's mtime is the save time —
    no extra field needed."""
    if _LAST_SHEETS_SAVED_AT:
        try:
            return datetime.fromisoformat(_LAST_SHEETS_SAVED_AT).strftime("%Y-%m-%d %H:%M UTC")
        except Exception:
            return _LAST_SHEETS_SAVED_AT[:16]
    try:
        mtime = os.path.getmtime(path)
    except Exception:
        return None
    return datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _write_local_file(data: Dict[str, Any], path: str) -> bool:
    """Atomic local write. Returns False (never raises) on failure."""
    try:
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def _holdings_total(data: Any) -> int:
    if not isinstance(data, dict):
        return 0
    portfolios = data.get("portfolios") or {}
    total = sum(len(v) for v in portfolios.values() if isinstance(v, list))
    if total == 0:
        # A pre-named-portfolios backup carries its holdings only in
        # the legacy "portfolio" list; counting just the dict scored
        # it 0, so the restore picker misjudged it as a wipe and
        # skipped it. (Counted only when the dict is empty — cleaned
        # data mirrors the first portfolio into the legacy key, so
        # counting both would double-count.)
        legacy = data.get("portfolio")
        if isinstance(legacy, list):
            total = len(legacy)
    return total


def _drastic_shrink(stored: int, new: int, minimum: int) -> bool:
    """True when a save would cut a stored list of at least `minimum`
    entries to less than half. Legitimate editing removes a row or
    two at a time; losing most of a portfolio in one save is the
    stale-editor-frame wipe shape (2026-12-17: an editor frame built
    from a bad load showed empty, and the next edit saved 1 holding
    over 26). Callers with a genuine bulk removal pass allow_shrink."""
    # <=, not <: wiping one of two equal portfolios lands exactly on
    # half, and that is precisely the shape being guarded against.
    return stored >= minimum and new * 2 <= stored


def _watchlist_total(data: Any) -> int:
    if not isinstance(data, dict):
        return 0
    watchlists = data.get("watchlists") or {}
    return sum(len(v) for v in watchlists.values() if isinstance(v, list))


def _save_would_shrink(stored: Any, new: Any, allow_holdings_shrink: bool = False,
                       allow_filing_shrink: bool = False) -> bool:
    """True when writing `new` over `stored` would lose user data in
    bulk: holdings or watchlist tickers cut to half or less, or any
    shrink of the sales log / filing notes. allow_holdings_shrink
    (editor deletions, record-a-sale, delete portfolio) waives ONLY
    the holdings/watchlist drastic checks — never sales/filing."""
    if not allow_holdings_shrink:
        if _drastic_shrink(_holdings_total(stored), _holdings_total(new), 10):
            return True
        if _drastic_shrink(_watchlist_total(stored), _watchlist_total(new), 5):
            return True
    for key in ("sales_log",) if allow_filing_shrink else ("sales_log", "filing_notes"):
        old = stored.get(key) if isinstance(stored, dict) else None
        cur = new.get(key) if isinstance(new, dict) else None
        if isinstance(old, (list, dict)) and len(old) > 0:
            if not isinstance(cur, (list, dict)) or len(cur) < len(old):
                return True
    return False


def _merge_holding_rows(base_rows: Any, fresh_rows: Any, new_rows: Any) -> List[Dict[str, Any]]:
    """Three-way merge of one portfolio's holdings, keyed by ticker.

    base = what the saving caller loaded, fresh = what's stored now,
    new = what the caller wants to save. Whole-slice replace lost an
    external (other tab / producer) append whenever a stale tab saved
    any edit to the same portfolio; merging per row keeps both sides:
    a row the caller didn't touch takes the fresh version, a row the
    caller edited takes the caller's, a row only one side has survives
    unless the other side changed it after the caller deleted it."""
    def _by_ticker(rows: Any) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows or []:
            if isinstance(r, dict) and r.get("ticker"):
                out[r["ticker"]] = r
        return out

    base = _by_ticker(base_rows)
    fresh = _by_ticker(fresh_rows)
    new = _by_ticker(new_rows)
    merged: Dict[str, Dict[str, Any]] = {}
    for ticker in dict.fromkeys(list(fresh) + list(new) + list(base)):
        b, f, n = base.get(ticker), fresh.get(ticker), new.get(ticker)
        if n is None:
            # Caller dropped it: honor the deletion unless the fresh
            # copy changed since the caller's load (external edit wins
            # over a stale deletion — no silent data loss).
            if f is not None and f != b:
                merged[ticker] = f
        elif f is None:
            # Not stored anymore (or never was): the caller's row is
            # an add, or an edit of a row deleted elsewhere — keep it.
            merged[ticker] = n
        elif b is not None and n == b:
            merged[ticker] = f  # caller untouched -> external version
        else:
            merged[ticker] = n  # caller edited (or both added) -> caller's
    ordered = [merged[t] for t in fresh if t in merged]
    ordered += [merged[t] for t in new if t in merged and t not in fresh]
    return ordered


def _merge_portfolios(base: Any, fresh: Any, new: Any) -> Any:
    """_merge_holding_rows lifted to the portfolios dict: per-name
    three-way merge so one tab's edit to Roth can't drop another
    tab's append to Robinhood, and vice versa."""
    if not (isinstance(base, dict) and isinstance(fresh, dict) and isinstance(new, dict)):
        return new
    merged: Dict[str, Any] = {}
    for name in dict.fromkeys(list(fresh) + list(new) + list(base)):
        b, f, n = base.get(name), fresh.get(name), new.get(name)
        if n is None:
            if f is not None and f != b:
                merged[name] = f
        elif f is None:
            merged[name] = n
        elif b is not None and n == b:
            merged[name] = f
        else:
            merged[name] = _merge_holding_rows(b or [], f, n)
    return merged


def _merge_watchlist_rows(base_list: Any, fresh_list: Any, new_list: Any) -> List[str]:
    """Three-way merge of one watchlist's tickers: caller's additions
    and removals apply on top of the fresh list, so external additions
    the caller never saw survive the caller's save."""
    base = list(base_list or [])
    fresh = list(fresh_list or [])
    new = list(new_list or [])
    removed = {t for t in base if t not in new}
    merged = [t for t in fresh if t not in removed]
    for t in new:
        if t not in base and t not in merged:
            merged.append(t)
    return merged


def _merge_watchlists(base: Any, fresh: Any, new: Any) -> Any:
    if not (isinstance(base, dict) and isinstance(fresh, dict) and isinstance(new, dict)):
        return new
    merged: Dict[str, Any] = {}
    for name in dict.fromkeys(list(fresh) + list(new) + list(base)):
        b, f, n = base.get(name), fresh.get(name), new.get(name)
        if n is None:
            if f is not None and f != b:
                merged[name] = f
        elif f is None:
            merged[name] = n
        elif b is not None and n == b:
            merged[name] = f
        else:
            merged[name] = _merge_watchlist_rows(b or [], f, n)
    return merged


def _merge_dict_slice(base: Any, fresh: Any, new: Any) -> Any:
    """Per-key three-way merge for the plain dict slices (notes,
    manual, filing_notes, holdings_baseline, dividend_watch,
    portfolio_cash, portfolio_account_types, tax_rates, scan_presets)
    — the _merge_holding_rows rule lifted to keys: a key the caller
    didn't touch takes the fresh value, a key the caller edited takes
    the caller's, a key only one side has survives unless the other
    side changed it after the caller deleted it."""
    if not (isinstance(base, dict) and isinstance(fresh, dict) and isinstance(new, dict)):
        return new
    merged: Dict[str, Any] = {}
    for key in dict.fromkeys(list(fresh) + list(new) + list(base)):
        if key not in new:
            # Caller dropped it: honor the deletion unless the fresh
            # copy changed since the caller's load (external edit wins
            # over a stale deletion — no silent data loss).
            if key in fresh and fresh.get(key) != base.get(key):
                merged[key] = fresh[key]
        elif key not in fresh:
            merged[key] = new[key]
        elif key in base and new.get(key) == base.get(key):
            merged[key] = fresh[key]  # caller untouched -> external version
        else:
            merged[key] = new[key]  # caller edited (or both added) -> caller's
    return merged


def _sale_identity(entry: Any) -> Optional[Tuple[Any, ...]]:
    if not isinstance(entry, dict):
        return None
    return (entry.get("date"), entry.get("ticker"), entry.get("portfolio", ""),
            entry.get("shares"), entry.get("sale_price"))


def _merge_sales_log(base: Any, fresh: Any, new: Any) -> Any:
    """Union-merge the append-only sales log by entry identity:
    entries either side recorded survive. The fresh (stored) order
    leads; caller-only entries append in the caller's order. A
    whole-slice replace here silently dropped the other tab's
    recorded sale whenever two tabs saved in the same window."""
    if not (isinstance(fresh, list) and isinstance(new, list)):
        return new
    merged = list(fresh)
    seen = {_sale_identity(e) for e in merged}
    for e in new:
        ident = _sale_identity(e)
        if ident is not None and ident not in seen:
            seen.add(ident)
            merged.append(e)
    return merged


def _merge_signal_log(base: Any, fresh: Any, new: Any) -> Any:
    """Union-merge the signal log by its (date, ticker, portfolio)
    key — the same key append_signal_log dedupes on. A key the
    caller updated since its load takes the caller's row; every
    other key takes the fresh row; rows only one side has survive.
    (The Portfolio tab appends signal rows on ordinary renders, so
    two open tabs collide on this slice constantly.)"""
    if not (isinstance(fresh, list) and isinstance(new, list)):
        return new

    def _key(e: Any) -> Optional[Tuple[Any, ...]]:
        if not isinstance(e, dict):
            return None
        return (e.get("date"), e.get("ticker"), e.get("portfolio", ""))

    base_by = {_key(e): e for e in (base or []) if _key(e) is not None}
    new_by = {_key(e): e for e in new if _key(e) is not None}
    merged: List[Any] = []
    seen = set()
    for e in fresh:
        k = _key(e)
        if k is None:
            merged.append(e)
            continue
        seen.add(k)
        n = new_by.get(k)
        if n is not None and n != base_by.get(k) and n != e:
            merged.append(n)  # caller updated this key since its load
        else:
            merged.append(e)
    for e in new:
        k = _key(e)
        if k is not None and k not in seen:
            seen.add(k)
            merged.append(e)
    return merged[-2000:]


def _merge_goal_history(base: Any, fresh: Any, new: Any) -> Any:
    """Union-merge dividend_goal_history by month: a month the
    caller changed since its load takes the caller's entry, every
    other month takes the fresh one; months only one side has
    survive. Sorted, capped at 24 like the cleaner."""
    if not (isinstance(fresh, list) and isinstance(new, list)):
        return new

    def _by_month(rows: Any) -> Dict[str, Any]:
        return {e.get("month"): e for e in (rows or [])
                if isinstance(e, dict) and e.get("month")}

    base_by, fresh_by, new_by = _by_month(base), _by_month(fresh), _by_month(new)
    merged: Dict[str, Any] = {}
    for month in dict.fromkeys(list(fresh_by) + list(new_by) + list(base_by)):
        b, f, n = base_by.get(month), fresh_by.get(month), new_by.get(month)
        if n is None:
            if f is not None:
                merged[month] = f
        elif f is None:
            merged[month] = n
        elif b is not None and n == b:
            merged[month] = f
        else:
            merged[month] = n
    return [merged[m] for m in sorted(merged)][-24:]


def _rebase_onto_fresh(base: Dict[str, Any], stored: Dict[str, Any],
                       data: Dict[str, Any]) -> Dict[str, Any]:
    """Rebase a caller's save onto fresher stored state: slices the
    caller didn't change since its load (base) take the stored
    value; slices the caller changed merge — portfolios/watchlists
    per row, append-only logs by union, dict slices per key — so a
    stale tab's save can't lost-update another tab's work."""
    merged = copy.deepcopy(stored)
    for _k, _v in data.items():
        if _v != base.get(_k):
            merged[_k] = _v
    # Portfolios/watchlists merge at row level, not whole-slice:
    # a stale tab saving an edit to one holding must not drop a
    # holding another tab appended to the same portfolio.
    if data.get("portfolios") != base.get("portfolios"):
        merged["portfolios"] = _merge_portfolios(
            base.get("portfolios"), stored.get("portfolios"),
            data.get("portfolios"))
        if isinstance(merged.get("portfolios"), dict) and merged["portfolios"]:
            merged["portfolio"] = (
                merged["portfolios"].get("Main")
                or next(iter(merged["portfolios"].values()), []))
    if data.get("watchlists") != base.get("watchlists"):
        merged["watchlists"] = _merge_watchlists(
            base.get("watchlists"), stored.get("watchlists"),
            data.get("watchlists"))
        if isinstance(merged.get("watchlists"), dict) and merged["watchlists"]:
            merged["watchlist"] = (
                merged["watchlists"].get("Main")
                or next(iter(merged["watchlists"].values()), []))
    # Append-only slices union-merge instead of whole-slice replace.
    if data.get("sales_log") != base.get("sales_log"):
        merged["sales_log"] = _merge_sales_log(
            base.get("sales_log"), stored.get("sales_log"), data.get("sales_log"))
    if data.get("signal_log") != base.get("signal_log"):
        merged["signal_log"] = _merge_signal_log(
            base.get("signal_log"), stored.get("signal_log"), data.get("signal_log"))
    if data.get("dividend_goal_history") != base.get("dividend_goal_history"):
        merged["dividend_goal_history"] = _merge_goal_history(
            base.get("dividend_goal_history"), stored.get("dividend_goal_history"),
            data.get("dividend_goal_history"))
    # Remaining dict slices merge per key, like holdings rows.
    for _dk in ("notes", "manual", "filing_notes", "holdings_baseline",
                "dividend_watch", "portfolio_cash", "portfolio_account_types",
                "tax_rates", "scan_presets"):
        if data.get(_dk) != base.get(_dk):
            merged[_dk] = _merge_dict_slice(
                base.get(_dk), stored.get(_dk), data.get(_dk))
    return merged


def save_user_data(data: Dict[str, Any], path: str = DATA_FILE,
                   allow_holdings_shrink: bool = False,
                   allow_filing_shrink: bool = False) -> bool:
    """Save to the Sheet when configured (default path only), always keeping
    the local file as a fallback copy. A Sheet failure never loses the save
    — it lands locally and heals the Sheet on the next load. Never raises.

    Guard: a save that looks wiped (see _looks_wiped) never overwrites a
    Sheet or local file that still holds the user's data — that is the
    Nov 18 wipe shape, when an auto-save persisted an empty load over
    full portfolios. The save is dropped (returns False) and the UI flag
    is set to "sheets-guard" so the status line can say so; the next load
    re-reads the good Sheet data. A deliberate delete-all-holdings keeps
    the signal log (written on every Portfolio render), so it does not
    look wiped and still saves.
    """
    # (rebase base is per-session now; see _get_base/_set_base)
    if os.path.abspath(path) != DATA_FILE:
        _set_backend_flag("local")
        _ok = _write_local_file(data, path)
        if _ok:
            _set_base((None, copy.deepcopy(data)))
        return _ok
    sheet_id, creds = _sheets_config()
    if not sheet_id or not creds:
        # Local-only still gets the shrink guard: a bad load must not
        # persist emptiness just because Sheets is unconfigured.
        _set_backend_flag("local")
        try:
            _stored_local = _load_from_file(path)
        except Exception:
            _stored_local = {}
        # Same rebase as the Sheets path: if the file changed since
        # this caller's load (another tab/session, a producer), merge
        # instead of lost-updating the whole dict.
        _local_base = _get_base()
        if _local_base is not None and _stored_local != _local_base[1]:
            data = _rebase_onto_fresh(_local_base[1], _stored_local, data)
        if _save_would_shrink(_stored_local, data, allow_holdings_shrink, allow_filing_shrink):
            _set_backend_flag("sheets-guard")
            return False
        _ok = _write_local_file(data, path)
        if _ok:
            _set_base((None, copy.deepcopy(data)))
        return _ok
    if _looks_wiped(data) and not allow_holdings_shrink:
        _stored_has_content = False
        try:
            _sd, _sa, _state, _ws = _cached_sheets_read(sheet_id, creds)
            _stored_has_content = _state == "ok" and _sd is not None and not _looks_wiped(_sd)
        except Exception:
            pass
        if not _stored_has_content:
            try:
                _stored_has_content = not _looks_wiped(_load_from_file(path))
            except Exception:
                pass
        if _stored_has_content:
            _set_backend_flag("sheets-guard")
            return False
    # Fresh read before every Sheet write (bypass the 60s cache):
    # helpers load-mutate-write the whole dict, so a stale cached read
    # clobbers external writes (filing-notes producer, another tab),
    # and a corrupt/unreadable Sheet must NEVER be overwritten from a
    # stale local fallback — that turned a read blip into data loss.
    _stored = None
    try:
        _reset_sheets_read_cache()
        _sd, _sa, _state, _ws = _cached_sheets_read(sheet_id, creds)
        if _state == "corrupt":
            _set_backend_flag("sheets-unavailable")
            _write_local_file(data, path)
            return False
        if _state == "ok" and _sd is not None:
            _stored = _sd
    except Exception:
        _set_backend_flag("sheets-unavailable")
        _write_local_file(data, path)
        return False
    if _stored is None:
        try:
            _stored = _load_from_file(path)
        except Exception:
            _stored = {}
    elif _get_base() is not None and _sa != _get_base()[0]:
        data = _rebase_onto_fresh(_get_base()[1], _stored, data)
    if _save_would_shrink(_clean_loaded(_stored), data, allow_holdings_shrink, allow_filing_shrink):
        _set_backend_flag("sheets-guard")
        return False
    try:
        ws = _sheets_worksheet(sheet_id, creds)
        if _sheets_write(ws, data):
            _set_backend_flag("sheets")
            # Rebase base = what we just wrote: without this, the
            # NEXT save in this process merges against the pre-save
            # load and can resurrect slices this save changed.
            _set_base((_LAST_SHEETS_SAVED_AT, copy.deepcopy(data)))
            try:
                _write_local_file(data, path)
            except Exception:
                pass
            _maybe_backup(sheet_id, creds, data)
            return True
    except Exception:
        pass
    _set_backend_flag("sheets-unavailable")
    _ok = _write_local_file(data, path)
    if _ok:
        _set_base((None, copy.deepcopy(data)))
    return _ok


def save_portfolio(holdings: List[Dict[str, Any]], name: str = "Main", path: str = DATA_FILE,
                   allow_shrink: bool = False) -> bool:
    """Save one named portfolio, preserving the others. Legacy single-arg
    calls save to Main, as before. Refuses a drastic shrink of this
    portfolio (see _drastic_shrink) unless allow_shrink — the caller
    passes it only when the user actually deleted those rows."""
    data = load_user_data(path)
    portfolios = dict(data.get("portfolios") or {})
    cleaned = [h for h in (_clean_holding(r) for r in holdings) if h is not None]
    stored = portfolios.get(name) or []
    if not allow_shrink and _drastic_shrink(len(stored), len(cleaned), 5):
        _set_backend_flag("sheets-guard")
        return False
    portfolios[name] = cleaned
    data["portfolios"] = portfolios
    if name == "Main":
        data["portfolio"] = portfolios["Main"]
    return save_user_data(data, path, allow_holdings_shrink=allow_shrink)


def delete_portfolio(name: str, path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    portfolios = dict(data.get("portfolios") or {})
    if name not in portfolios or len(portfolios) <= 1:
        return False
    portfolios.pop(name, None)
    cash = dict(data.get("portfolio_cash") or {})
    cash.pop(name, None)
    types = dict(data.get("portfolio_account_types") or {})
    types.pop(name, None)
    data["portfolios"] = portfolios
    data["portfolio_cash"] = cash
    data["portfolio_account_types"] = types
    # Orphaned baseline/signal entries resurrect if the name is reused.
    baseline = dict(data.get("holdings_baseline") or {})
    data["holdings_baseline"] = {k: v for k, v in baseline.items()
                                 if not str(k).startswith(f"{name}|")}
    data["signal_log"] = [e for e in (data.get("signal_log") or [])
                          if not (isinstance(e, dict) and e.get("portfolio") == name)]
    data["portfolio"] = portfolios.get("Main") or next(iter(portfolios.values()), [])
    return save_user_data(data, path, allow_holdings_shrink=True)


def save_watchlist(tickers: List[str], name: str = "Main", path: str = DATA_FILE,
                   allow_shrink: bool = False) -> bool:
    data = load_user_data(path)
    watchlists = dict(data.get("watchlists") or {})
    cleaned = list(dict.fromkeys(t for t in (normalize_ticker(t) for t in tickers) if t))
    stored = watchlists.get(name) or []
    if not allow_shrink and _drastic_shrink(len(stored), len(cleaned), 5):
        _set_backend_flag("sheets-guard")
        return False
    watchlists[name] = cleaned
    data["watchlists"] = watchlists
    if name == "Main":
        data["watchlist"] = watchlists["Main"]
    return save_user_data(data, path, allow_holdings_shrink=allow_shrink)


def delete_watchlist(name: str, path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    watchlists = dict(data.get("watchlists") or {})
    if name not in watchlists or len(watchlists) <= 1:
        return False
    watchlists.pop(name, None)
    data["watchlists"] = watchlists
    data["watchlist"] = watchlists.get("Main") or next(iter(watchlists.values()), [])
    return save_user_data(data, path, allow_holdings_shrink=True)


def save_cash(portfolio_name: str, cash: float, path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    cash_map = dict(data.get("portfolio_cash") or {})
    cash_map[portfolio_name] = max(0.0, _to_float(cash) or 0.0)
    data["portfolio_cash"] = cash_map
    return save_user_data(data, path)


def save_account_type(portfolio_name: str, account_type: str, path: str = DATA_FILE) -> bool:
    if account_type not in ACCOUNT_TYPES:
        return False
    data = load_user_data(path)
    types = dict(data.get("portfolio_account_types") or {})
    types[portfolio_name] = account_type
    data["portfolio_account_types"] = types
    return save_user_data(data, path)


def delete_account_type(portfolio_name: str, path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    types = dict(data.get("portfolio_account_types") or {})
    types.pop(portfolio_name, None)
    data["portfolio_account_types"] = types
    return save_user_data(data, path)


def save_tax_rates(lt_pct: float, st_pct: float, ca_pct: float, path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    def _rate(v):
        f = _to_float(v)
        return max(0.0, min(100.0, f)) if f is not None else 0.0
    data["tax_rates"] = {"lt_pct": _rate(lt_pct), "st_pct": _rate(st_pct), "ca_pct": _rate(ca_pct)}
    return save_user_data(data, path)


def save_dividend_goal(goal: float, path: str = DATA_FILE) -> bool:
    """Save the annual dividend income goal ($/yr) tracked on the Dashboard."""
    data = load_user_data(path)
    data["dividend_income_goal"] = max(0.0, _to_float(goal) or 0.0)
    return save_user_data(data, path)


def save_dividend_watch(watch: Dict[str, Any], path: str = DATA_FILE) -> bool:
    """Save the dividend-watch payout baselines (last seen payout ratio per ticker)."""
    data = load_user_data(path)
    data["dividend_watch"] = watch or {}
    return save_user_data(data, path)


def record_dividend_goal_month(month: str, income: float, goal: float, buys: float = 0.0, raises: float = 0.0, path: str = DATA_FILE) -> bool:
    """Upsert one monthly income-vs-goal point (one entry per month, latest wins); keeps the last 24 months.
    buys/raises split the month's income change into new shares vs dividend raises ($/yr)."""
    data = load_user_data(path)
    history = [e for e in (data.get("dividend_goal_history") or []) if e.get("month") != month]
    history.append({"month": month, "income": max(0.0, _to_float(income) or 0.0),
                    "goal": max(0.0, _to_float(goal) or 0.0),
                    "buys": _to_float(buys) or 0.0, "raises": _to_float(raises) or 0.0})
    history.sort(key=lambda e: e.get("month", ""))
    data["dividend_goal_history"] = history[-24:]
    return save_user_data(data, path)


def save_holdings_baseline(baseline: Dict[str, Any], path: str = DATA_FILE) -> bool:
    """Save the last-seen holdings state used to attribute income changes."""
    data = load_user_data(path)
    data["holdings_baseline"] = baseline or {}
    return save_user_data(data, path)


def save_baseline_and_goal_month(baseline: Dict[str, Any], month: str, income: float,
                                 goal: float, buys: float = 0.0, raises: float = 0.0,
                                 path: str = DATA_FILE) -> bool:
    """Baseline + goal-month in ONE save. Saved separately, a failure
    between them either lost the month's attribution (baseline moved,
    goal didn't) or double-counted it next render (goal recorded,
    baseline didn't)."""
    data = load_user_data(path)
    data["holdings_baseline"] = baseline or {}
    history = [e for e in (data.get("dividend_goal_history") or []) if e.get("month") != month]
    history.append({
        "month": month,
        "income": max(0.0, _to_float(income) or 0.0),
        "goal": max(0.0, _to_float(goal) or 0.0),
        "buys": _to_float(buys) or 0.0,
        "raises": _to_float(raises) or 0.0,
    })
    history.sort(key=lambda e: e.get("month", ""))
    data["dividend_goal_history"] = history[-24:]
    return save_user_data(data, path)


def append_sale(entry: Dict[str, Any], path: str = DATA_FILE) -> bool:
    """Append one recorded sale. Gain/term should already be computed
    by the caller; this only validates and stores the entry."""
    date = _parse_date(entry.get("date"))
    ticker = normalize_ticker(entry.get("ticker", ""))
    if not date or not ticker:
        return False
    data = load_user_data(path)
    sales = list(data.get("sales_log") or [])
    sales.append({
        "date": date, "ticker": ticker, "portfolio": str(entry.get("portfolio", "")) or "",
        "shares": _to_float(entry.get("shares")), "sale_price": _to_float(entry.get("sale_price")),
        "avg_cost": _to_float(entry.get("avg_cost")), "gain": _to_float(entry.get("gain")),
        "term": str(entry.get("term", "")) or "", "purchase_date": _parse_date(entry.get("purchase_date")),
    })
    data["sales_log"] = sales
    return save_user_data(data, path)


def save_scan_preset(tab: str, name: str, values: Dict[str, Any], path: str = DATA_FILE) -> bool:
    if tab not in ("undervalued", "dividend") or not name.strip() or name.strip() == "(sliders)":
        return False
    data = load_user_data(path)
    presets = data.get("scan_presets") or {"undervalued": {}, "dividend": {}}
    presets.setdefault(tab, {})[name.strip()] = values
    data["scan_presets"] = presets
    return save_user_data(data, path)


def delete_scan_preset(tab: str, name: str, path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    presets = data.get("scan_presets") or {}
    if name in (presets.get(tab) or {}):
        presets[tab].pop(name, None)
        data["scan_presets"] = presets
        return save_user_data(data, path)
    return False


def append_signal_log(entries: List[Dict[str, Any]], path: str = DATA_FILE) -> bool:
    """Append signal-log entries, one per (date, ticker). Today's entry
    for a ticker is updated (not duplicated) if it is logged again, so
    re-checking during the day refreshes today's price/signal instead
    of piling up rows. Past days are never rewritten. Capped at 2000
    entries (oldest dropped)."""
    if not entries:
        return True
    data = load_user_data(path)
    log = [e for e in (data.get("signal_log") or []) if isinstance(e, dict)]
    by_key = {(e.get("date"), e.get("ticker"), e.get("portfolio", "")): i for i, e in enumerate(log)}
    changed = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        date = str(entry.get("date", ""))[:10]
        ticker = normalize_ticker(entry.get("ticker", ""))
        if not date or not ticker:
            continue
        clean = {
            "date": date, "ticker": ticker,
            "portfolio": str(entry.get("portfolio", "") or ""),
            "price": _to_float(entry.get("price")), "sticker": _to_float(entry.get("sticker")),
            "signal": str(entry.get("signal", "")), "lean": str(entry.get("lean", "")),
        }
        key = (date, ticker, clean["portfolio"])
        if key in by_key:
            if log[by_key[key]] != clean:
                log[by_key[key]] = clean
                changed = True
        else:
            by_key[key] = len(log)
            log.append(clean)
            changed = True
    if not changed:
        return True  # unchanged today: no Sheet write per render
    data["signal_log"] = log[-2000:]
    return save_user_data(data, path)


def save_notes(notes: Dict[str, Any], path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    data["notes"] = notes
    return save_user_data(data, path)


def save_note(ticker: str, note: Dict[str, Any], path: str = DATA_FILE) -> bool:
    data = load_user_data(path)
    notes = dict(data.get("notes", {}) or {})
    notes[normalize_ticker(ticker)] = {k: note.get(k, "") for k in NOTE_FIELDS}
    data["notes"] = notes
    return save_user_data(data, path)


FILING_NOTE_FIELDS = ("text", "as_of", "filing", "source_url")


def save_filing_note(ticker: str, note: Dict[str, Any], path: str = DATA_FILE) -> bool:
    """Store one ticker's filing note (latest 10-K/10-Q 'what changed').
    Display-only: nothing here touches scores, signals, or rankings.
    Empty text clears the note."""
    data = load_user_data(path)
    filing_notes = data.get("filing_notes", {}) or {}
    clean_ticker = normalize_ticker(ticker)
    if not clean_ticker:
        return False
    if not (note or {}).get("text"):
        filing_notes.pop(clean_ticker, None)
    else:
        filing_notes[clean_ticker] = {k: note.get(k, "") for k in FILING_NOTE_FIELDS}
    data["filing_notes"] = filing_notes
    # Clearing is a deliberate count shrink; without the allowance the
    # shrink guard refuses it forever.
    return save_user_data(data, path, allow_filing_shrink=True)


def save_manual(ticker: str, fields: Dict[str, Any], path: str = DATA_FILE) -> bool:
    """Merge manual fields for one ticker. Empty fields dict clears it."""
    data = load_user_data(path)
    manual = data.get("manual", {}) or {}
    clean_ticker = normalize_ticker(ticker)
    if not clean_ticker:
        return False
    if not fields:
        manual.pop(clean_ticker, None)
    else:
        merged = dict(manual.get(clean_ticker, {}))
        # Explicit None/"" deletes the field (blank in the form means
        # back to the pulled value); absent keys keep the old value.
        for k, v in fields.items():
            if v is None or v == "":
                merged.pop(k, None)
        merged.update(_clean_manual({clean_ticker: fields}).get(clean_ticker, {}))
        if merged:
            manual[clean_ticker] = merged
        else:
            manual.pop(clean_ticker, None)
    data["manual"] = manual
    return save_user_data(data, path)


def clear_manual(ticker: str, path: str = DATA_FILE) -> bool:
    return save_manual(ticker, {}, path)


def save_last_scan(scan: Dict[str, Any], path: str = SCAN_FILE, force: bool = False) -> bool:
    """Save a scan result + timestamp. Never raises; returns False on failure."""
    try:
        # A partial / aborted / all-error / smaller-universe scan
        # never overwrites a complete larger-universe saved scan.
        _existing, _existing_at = load_last_scan(path)
        if not force and scan_would_downgrade(_existing, scan):
            return False
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as f:
            pickle.dump({"saved_at": time.time(), "scan": scan}, f)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def load_last_scan(path: str = SCAN_FILE) -> Tuple[Optional[Dict[str, Any]], Optional[float]]:
    """Returns (scan, saved_at_epoch) or (None, None). Never raises."""
    try:
        with open(path, "rb") as f:
            payload = pickle.load(f)
        return payload.get("scan"), payload.get("saved_at")
    except Exception:
        return None, None


def parse_imported_data(data: Any) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any], Dict[str, Any]]:
    """Validate an uploaded portfolio JSON. Raises ValueError on bad shape.

    Accepted shape: {"portfolio": [{"ticker", "shares", "avg_cost"}],
    "watchlist": ["AAPL", ...], "notes": {"AAPL": {...}},
    "manual": {"AAPL": {...}}} — portfolio is required, watchlist/notes/
    manual are optional and default to empty.
    """
    if not isinstance(data, dict) or not isinstance(data.get("portfolio"), list):
        raise ValueError("Expected a JSON object with a 'portfolio' list")
    portfolio = []
    for row in data["portfolio"]:
        if not isinstance(row, dict) or not normalize_ticker(row.get("ticker", "")):
            continue
        # _clean_holding keeps target_pct / drip / purchase_date; the
        # old inline copy dropped all three, so a legacy-format import
        # silently lost targets, DRIP flags and tax-lot dates.
        cleaned_row = _clean_holding(row)
        if cleaned_row is not None:
            portfolio.append(cleaned_row)
    watchlist = []
    for t in data.get("watchlist", []) or []:
        if normalize_ticker(t):
            watchlist.append(normalize_ticker(t))
    notes: Dict[str, Any] = {}
    raw_notes = data.get("notes", {}) or {}
    if isinstance(raw_notes, dict):
        for ticker, note in raw_notes.items():
            if normalize_ticker(ticker or "") and isinstance(note, dict):
                notes[normalize_ticker(ticker)] = {k: note.get(k, "") for k in NOTE_FIELDS}
    manual = _clean_manual(data.get("manual", {}))
    return portfolio, list(dict.fromkeys(watchlist)), notes, manual


def parse_imported_full(data: Any) -> Dict[str, Any]:
    """Full import: named portfolios/watchlists if present, else the
    legacy single portfolio/watchlist as Main. Raises ValueError if
    neither a portfolios dict nor a portfolio list is present."""
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object with portfolios or a portfolio list")
    portfolios: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(data.get("portfolios"), dict):
        portfolios = _clean_portfolios(data.get("portfolios"), [])
    if not portfolios and isinstance(data.get("portfolio"), list):
        portfolio, _, _, _ = parse_imported_data(data)
        portfolios = {"Main": portfolio}
    if not portfolios:
        raise ValueError("Expected a JSON object with portfolios or a portfolio list")
    watchlists: Dict[str, List[str]] = {}
    if isinstance(data.get("watchlists"), dict):
        watchlists = _clean_watchlists(data.get("watchlists"), [])
    if not watchlists:
        _, watchlist, _, _ = parse_imported_data({"portfolio": [], "watchlist": data.get("watchlist", []) or []})
        watchlists = {"Main": watchlist} if watchlist else {"Main": []}
    _, _, notes, manual = parse_imported_data({"portfolio": [], "watchlist": [], "notes": data.get("notes", {}), "manual": data.get("manual", {})})
    cash: Dict[str, float] = {}
    raw_cash = data.get("portfolio_cash", {}) or {}
    if isinstance(raw_cash, dict):
        for name, v in raw_cash.items():
            f = _to_float(v)
            if isinstance(name, str) and f is not None:
                cash[name.strip()] = max(0.0, f)
    result: Dict[str, Any] = {
        "portfolios": portfolios, "watchlists": watchlists, "portfolio_cash": cash,
        "notes": notes, "manual": manual,
        "scan_presets": data.get("scan_presets", {}) if isinstance(data.get("scan_presets"), dict) else {},
        "signal_log": data.get("signal_log", []) if isinstance(data.get("signal_log"), list) else [],
    }
    # A full backup carries more than portfolios: tax rates, account
    # types, the dividend goal/watch/history, the holdings baseline,
    # sales log and filing notes. The old return dropped all of them,
    # so restoring a "full" backup silently lost that data. Clean them
    # exactly as a normal load does and carry them through.
    _extra = _clean_loaded({**data, "portfolios": portfolios, "watchlists": watchlists})
    for _key in ("tax_rates", "portfolio_account_types", "dividend_income_goal",
                 "sales_log", "dividend_watch", "dividend_goal_history",
                 "holdings_baseline", "filing_notes"):
        result[_key] = _extra[_key]
    return result

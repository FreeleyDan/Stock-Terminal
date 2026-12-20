"""Value-investor 13F holdings — eye check only.

Reads the latest Form 13F-HR for a small list of value managers directly
from SEC EDGAR (no paid API, no third-party scraper). A holding here is
never a buy signal and never changes a Sticker, MOS, Top 25 rank, or
portfolio signal in this app.

Limits, stated in the UI wherever these numbers are shown:
- 13F is quarterly and due up to 45 days after quarter-end, so the
  latest filing can be ~4 months old. Trades since quarter-end are
  invisible. Shorts, cash, bonds, and non-US positions are excluded.
- Matching is by issuer NAME, not CUSIP, because SEC companyfacts does
  not give a ticker->CUSIP map. Class shares (e.g. GOOG vs GOOGL, or
  BRK-A vs BRK-B) share an issuer name and are flagged as ambiguous
  instead of guessed. A "not found" means "not found by name in the
  latest 13F", not a proof the manager owns nothing in the company.
- Amendment type is read from the 13F-HR/A cover and carried on the
  row as amendment_label / partial_amendment: a NEW HOLDINGS amendment
  only ADDS positions (partial — a name absent from it may still be
  held under the original filing); a RESTATEMENT is complete.
- Phil Town is NOT a 13F filer — he manages the Rule One Fund (RULRX),
  a mutual fund that files N-PORT. That row is produced by
  fetch_latest_nport / check_nport below and is included in the SAME
  table as the 13F managers (same check_holdings call, same button),
  marked with source "N-PORT" so the filing type is never hidden.
- Nomad Investment Partnership (wound down in 2014) has no current
  filing and is listed in NON_13F, never as a holding.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

from data_fetcher import sec_get

import functools
import time as _time

# Manual TTL cache: st.cache_data has no per-key delete, so an error
# result couldn't be evicted for one manager without wiping all.
_cache_store: Dict[Any, Any] = {}


def _cache(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        key = (func.__name__, args, tuple(sorted(kwargs.items())))
        hit = _cache_store.get(key)
        if hit is not None and _time.time() - hit[0] < 24 * 60 * 60:
            return hit[1]
        result = func(*args, **kwargs)
        _cache_store[key] = (_time.time(), result)
        return result

    def delete(*args, **kwargs):
        _cache_store.pop((func.__name__, args, tuple(sorted(kwargs.items()))), None)

    wrapper.delete = delete
    return wrapper

SEC_USER_AGENT = "BusinessQualityTerminal Jakob Freele jakobfreele@gmail.com"
SEC_HEADERS = {"User-Agent": SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate"}

# Filing entities verified against SEC EDGAR / SEC filing URLs in research
# 2026-11-04. Berkshire and Dalal Street CIKs appear in SEC Archives URLs;
# Himalaya and Aquamarine Zurich CIKs appear in multiple 13F trackers.
# If a submissions fetch fails, that manager shows an error, never a
# fabricated "not held".
MANAGERS: List[Dict[str, Any]] = [
    {"person": "Warren Buffett", "manager": "Berkshire Hathaway Inc", "cik": 1067983},
    {"person": "Li Lu", "manager": "Himalaya Capital Management LLC", "cik": 1709323},
    {"person": "Mohnish Pabrai", "manager": "Dalal Street, LLC", "cik": 1549575},
    {"person": "Guy Spier", "manager": "Aquamarine Zurich AG", "cik": 1953324},
    # Added 2026-11-04 at the user's request. CIKs verified against SEC
    # submissions (data.sec.gov/submissions/CIK....json) the same day:
    # each name below matches the filer and each has a 13F-HR for report
    # 2026-06-30. Note the accession prefix can differ from the CIK
    # (e.g. Weitz 0001821268-26-000133, Southeastern 0001398344-26-014641)
    # — the filing directory still uses the CIK, and fetch_latest_13f
    # reads the accession from submissions, so it fetches correctly.
    {"person": "Bill Nygren", "manager": "Harris Associates L.P.", "cik": 813917},
    {"person": "Christopher Davis", "manager": "Davis Selected Advisers", "cik": 1036325},
    {"person": "Francois Rochon", "manager": "Giverny Capital Inc.", "cik": 1641864},
    {"person": "Wallace Weitz", "manager": "Weitz Investment Management, Inc.", "cik": 883965},
    {"person": "Mason Hawkins", "manager": "Southeastern Asset Management Inc.", "cik": 807985},
]

NON_13F: List[Dict[str, str]] = [
    # Phil Town used to live here — he now has a row in the main table
    # (source "N-PORT", Rule One Fund, World Funds Trust CIK 1396092,
    # series S000065131; manager since 2019). Only Nomad remains here.
    {"person": "Nomad Investment Partnership", "note": "Closed — wound down in 2014 and capital returned, so there is no current 13F to check."},
]

_SUFFIXES = {
    "INC", "CORP", "CORPORATION", "CO", "COMPANY", "COMPANIES", "LLC", "LTD",
    "LIMITED", "PLC", "LP", "LLP", "DEL", "DE", "NEW", "NV", "SA", "AG",
    "GROUP", "THE", "AND",
}

# 13F issuer names abbreviate heavily ("MARRIOTT INTL", "LOWES COS",
# "HILTON WORLDWIDE HLDGS") while the companyfacts name the target is
# matched against is spelled out ("Marriott International"). Expand the
# abbreviations on BOTH sides (same function) so they meet in the middle.
_ABBREVIATIONS = {
    "INTL": "INTERNATIONAL",
    "HLDGS": "HOLDINGS",
    "HLDG": "HOLDINGS",
    "COS": "COMPANIES",
}


def normalize_issuer_name(name: str) -> str:
    """'Berkshire Hathaway Inc Del' -> 'BERKSHIRE HATHAWAY'.

    Legal suffixes (INC, CORP, GROUP, ...) are stripped only from the
    END of the name: GROUP mid-name is part of the issuer's name, not a
    suffix, and stripping it anywhere made e.g. a "... GROUP ..." issuer
    collapse onto a different company. "&" and "and" are equivalent,
    and apostrophe splits are rejoined ("O REILLY" from a spaced
    O'REILLY, "MCDONALD S" -> "MCDONALDS").
    """
    if not name:
        return ""
    text = str(name).upper().replace("\u2019", "'").replace("&", " AND ")
    text = re.sub(r"[^A-Z0-9 ]", " ", text.replace("'", ""))
    text = re.sub(r"\bN V\b", "NV", text)
    words = [_ABBREVIATIONS.get(w, w) for w in text.split()]
    # Rejoin apostrophe splits: a leading single letter belongs to the
    # next word (O REILLY), a trailing lone S belongs to the last word.
    merged: List[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        if i == 0 and len(w) == 1 and len(words) > 1:
            merged.append(w + words[i + 1])
            i += 2
            continue
        if w == "S" and merged and i == len(words) - 1:
            merged[-1] = merged[-1] + "S"
            i += 1
            continue
        merged.append(w)
        i += 1
    words = merged
    while words and words[-1] in _SUFFIXES:
        words.pop()
    return " ".join(words).strip()


def _issuer_matches(issuer_norm: str, target: str) -> bool:
    """Issuer-name match with word boundaries. Bare prefix matching
    made target "APPLE" match "APPLEBEES INTERNATIONAL", and a
    one-letter ticker-as-target ("T", "A" when company_name is None)
    match every issuer starting with that letter."""
    if not issuer_norm or not target:
        return False
    if issuer_norm == target:
        return True
    if len(target) < 3 or len(issuer_norm) < 3:
        return False
    _extra_ok = {"CL", "CLASS", "A", "B", "C", "COM", "COMMON", "STK", "STOCK"}
    if issuer_norm.startswith(target + " "):
        return all(w in _extra_ok for w in issuer_norm[len(target) + 1:].split())
    if target.startswith(issuer_norm + " "):
        return all(w in _extra_ok for w in target[len(issuer_norm) + 1:].split())
    return False


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_infotable_xml(xml_text: str) -> List[Dict[str, Any]]:
    """Parse a 13F informationTable XML document into holdings."""
    root = ET.fromstring(xml_text)
    holdings: List[Dict[str, Any]] = []
    for node in root.iter():
        if _local(node.tag) != "infoTable":
            continue
        fields: Dict[str, str] = {}
        for child in node.iter():
            key = _local(child.tag)
            if key in ("nameOfIssuer", "cusip", "value", "sshPrnamt", "sshPrnamtType", "putCall") and child.text:
                fields[key] = child.text.strip()
        try:
            # Verified against Dalal Street Q2 2026: XML value is already
            # dollars (517,194 AMR shares x ~$165 = $85,305,978, exactly the
            # XML value). Do NOT multiply by 1,000 — that gave $85B.
            value = int(float(fields.get("value", "0")))
        except Exception:
            value = 0
        try:
            shares = int(float(fields.get("sshPrnamt", "0")))
        except Exception:
            shares = 0
        holdings.append({
            "issuer": fields.get("nameOfIssuer", ""),
            "cusip": fields.get("cusip", ""),
            "value": value,
            "shares": shares,
            "amount_type": fields.get("sshPrnamtType", "SH"),
            "put_call": fields.get("putCall", ""),
        })
    return holdings


def _submissions(cik: int) -> Optional[Dict[str, Any]]:
    try:
        resp = sec_get(
            f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
            headers=SEC_HEADERS, timeout=30,
        )
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception:
        return None


def _latest_13f_filing(sub: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    recent = sub.get("filings", {}).get("recent", {}) or {}
    forms = recent.get("form") or []
    best = None
    for i, form in enumerate(forms):
        if form not in ("13F-HR", "13F-HR/A"):
            continue
        try:
            report = recent["reportDate"][i]
            filed = recent["filingDate"][i]
            accession = recent["accessionNumber"][i]
            primary = recent["primaryDocument"][i]
        except Exception:
            continue
        # Prefer the latest report date, then the latest filing date;
        # an amendment (HR/A) for the same report date wins on filing date.
        key = (report or "", filed or "", 1 if form == "13F-HR/A" else 0)
        if best is None or key > best[0]:
            best = (key, {"accession": accession, "filing_date": filed,
                          "report_date": report, "primary_document": primary, "form": form})
    return best[1] if best else None



def _value_scale_for_holdings(holdings: List[Dict[str, Any]]) -> int:
    """1 if a 13F's XML values are dollars, 1000 if they are thousands.

    Some filers report value in dollars (Berkshire, Dalal Street,
    Himalaya — verified: shares x price = XML value), others in
    thousands as the form specifies (Aquamarine: BRK-B 97,600 shares,
    XML value 48,838 — $0.50/share in dollars, $500 in thousands).

    Only common-stock rows vote: PRN rows are bond principal (~$1
    implied) and PUT/CALL rows are option notionals — a few $1/share
    puts used to drag the median under $10 and scale a whole
    dollar-denominated filing x1000. The scale (1 or 1000) that puts
    more implied prices inside the plausible listed-stock range
    ($0.25-$2,000) wins; ties fall back to the old median rule
    (median implied price under $10 -> thousands). A filing consisting
    solely of a >$2,000/share name reported in thousands is
    indistinguishable from dollars and stays unscaled — known limit.
    """
    import statistics as _statistics
    implied = [h["value"] / h["shares"] for h in holdings
               if h.get("shares", 0) > 0 and h.get("value", 0) > 0
               and (h.get("amount_type") or "SH") != "PRN"
               and not (h.get("put_call") or "")]
    if not implied:
        return 1
    lo, hi = 0.25, 2000.0
    frac_dollars = sum(1 for p in implied if lo <= p <= hi) / len(implied)
    frac_thousands = sum(1 for p in implied if lo <= p * 1000 <= hi) / len(implied)
    if frac_thousands != frac_dollars:
        return 1000 if frac_thousands > frac_dollars else 1
    return 1000 if _statistics.median(implied) < 10 else 1


def _apply_value_unit(holdings: List[Dict[str, Any]]) -> int:
    """Scale values in place if the filing is in thousands; returns
    the multiplier applied (1 or 1000)."""
    scale = _value_scale_for_holdings(holdings)
    if scale != 1:
        for h in holdings:
            h["value"] *= scale
    return scale


def _select_infotable(parsed_by_name: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Pick the complete information schedule from candidate XMLs:
    most holdings wins; an infotable-named file wins ties."""
    best: List[Dict[str, Any]] = []
    best_key = None
    for name, parsed in parsed_by_name.items():
        low = name.lower()
        name_score = 1 if ("infotable" in low or "informationtable" in low
                           or "information_table" in low) else 0
        key = (len(parsed), name_score)
        if best_key is None or key > best_key:
            best_key = key
            best = parsed
    return best


def _amendment_type_from_xml(xml_text: str) -> str:
    """amendmentType from a 13F cover XML ('NEW HOLDINGS' /
    'RESTATEMENT'), '' when absent or unparseable."""
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return ""
    for el in root.iter():
        if _local(el.tag) == "amendmentType" and el.text:
            return el.text.strip().upper()
    return ""


def _amendment_fields(form: str, amendment_type: str) -> Dict[str, Any]:
    """Label an amendment filing. A NEW HOLDINGS amendment only ADDS
    positions — it is a partial filing, so 'not found by name' in it
    must never read as 'the manager does not hold it'. A RESTATEMENT
    replaces the original filing in full."""
    if not form or "/A" not in form:
        return {"amendment_type": "", "partial_amendment": False, "amendment_label": ""}
    if amendment_type == "NEW HOLDINGS":
        return {"amendment_type": amendment_type, "partial_amendment": True,
                "amendment_label": "Amendment (New Holdings) — adds holdings only, partial filing"}
    if amendment_type == "RESTATEMENT":
        return {"amendment_type": amendment_type, "partial_amendment": False,
                "amendment_label": "Amendment (Restatement) — complete filing"}
    if amendment_type:
        return {"amendment_type": amendment_type, "partial_amendment": False,
                "amendment_label": f"Amendment ({amendment_type.title()})"}
    return {"amendment_type": "", "partial_amendment": False,
            "amendment_label": "Amendment (type unknown)"}


def _fetch_amendment_info(filing: Dict[str, Any], base: str) -> Dict[str, Any]:
    """For a 13F-HR/A, read amendmentType off the cover document."""
    form = filing.get("form") or ""
    if "/A" not in form:
        return _amendment_fields(form, "")
    atype = ""
    names = []
    if filing.get("primary_document"):
        names.append(filing["primary_document"])
    if "primary_doc.xml" not in names:
        names.append("primary_doc.xml")
    for name in names:
        url = name if name.startswith("http") else f"{base}/{name}"
        try:
            resp = sec_get(url, headers=SEC_HEADERS, timeout=30)
            if resp.status_code != 200:
                continue
            atype = _amendment_type_from_xml(resp.text)
            if atype:
                break
        except Exception:
            continue
    return _amendment_fields(form, atype)


@_cache
def _fetch_latest_13f_cached(cik: int) -> Dict[str, Any]:
    """Latest 13F holdings for one manager, or {'error': ...}."""
    sub = _submissions(cik)
    if not sub:
        return {"error": "Couldn't reach SEC EDGAR for this manager"}
    filing = _latest_13f_filing(sub)
    if not filing:
        return {"error": "No 13F-HR filing found for this manager"}
    accession_nodash = filing["accession"].replace("-", "")
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession_nodash}"
    # Information-table filename varies by filer: Dalal Street uses
    # infotable.xml, Berkshire uses a numeric file (56757.xml in Q2 2026).
    # So list the filing directory and try each XML file (other than the
    # cover primary_doc) until one parses into holdings.
    candidates: List[str] = []
    try:
        idx = sec_get(f"{base}/index.json", headers=SEC_HEADERS, timeout=30)
        if idx.status_code == 200:
            for item in (idx.json().get("directory", {}).get("item") or []):
                name = item.get("name", "")
                if name.lower().endswith(".xml") and "index" not in name.lower():
                    candidates.append(name)
            # Prefer a file literally named infotable.xml, then the rest.
            candidates.sort(key=lambda n: (0 if n.lower() == "infotable.xml" else 1, n))
    except Exception:
        candidates = []
    amendment = _fetch_amendment_info(filing, base)
    if filing.get("primary_document"):
        candidates.append(filing["primary_document"])
    if "infotable.xml" not in candidates:
        candidates.append("infotable.xml")
    # Try EVERY candidate XML and keep the most complete schedule:
    # first-parse-wins could return a partial or wrong schedule that
    # happened to sort first. Completeness = most infoTable rows; a
    # file actually named infotable wins ties.
    parsed_by_name: Dict[str, List[Dict[str, Any]]] = {}
    for name in dict.fromkeys(candidates):
        url = name if name.startswith("http") else f"{base}/{name}"
        # primary_document may be a path like xslForm13F_X02/primary_doc.xml
        try:
            resp = sec_get(url, headers=SEC_HEADERS, timeout=30)
            if resp.status_code != 200:
                continue
            parsed = parse_infotable_xml(resp.text)
            if parsed:
                parsed_by_name[name] = parsed
        except Exception:
            continue
    holdings = _select_infotable(parsed_by_name)
    last_error = "Couldn't download the 13F information table"
    if not holdings:
        return {"error": last_error, **filing}
    # Unit heuristic (see _value_scale_for_holdings): dollars vs
    # thousands is decided from common-stock rows only.
    value_scale = _apply_value_unit(holdings)
    total = sum(h["value"] for h in holdings)
    for h in holdings:
        h["pct_portfolio"] = (h["value"] / total) if total else None
    return {"holdings": holdings, "total_value": total,
            "value_multiplier": value_scale, **amendment, **filing}


def fetch_latest_13f(cik: int) -> Dict[str, Any]:
    data = _fetch_latest_13f_cached(cik)
    if data.get("error"):
        # One transient EDGAR failure must not read "fetch failed"
        # for that manager all day.
        try:
            _fetch_latest_13f_cached.delete(cik)
        except Exception:
            pass
    return data


def check_holdings(ticker: str, company_name: Optional[str]) -> List[Dict[str, Any]]:
    """One row per manager: holds? (by issuer name), matches, or error.

    This is the single entry point the UI calls — one button, one table.
    It covers the 13F managers in MANAGERS plus Phil Town's Rule One
    Fund, whose row comes from check_nport and is marked source "N-PORT"
    (a mutual-fund filing, not a 13F) instead of living in a separate
    expander. Never returns a bare 'not held' for a manager whose filing
    could not be fetched — that row carries an error instead.
    """
    target = normalize_issuer_name(company_name or ticker)
    rows: List[Dict[str, Any]] = []
    for mgr in MANAGERS:
        data = fetch_latest_13f(int(mgr["cik"]))
        row: Dict[str, Any] = {
            "person": mgr["person"], "manager": mgr["manager"], "source": "13F",
            "report_date": data.get("report_date"), "filing_date": data.get("filing_date"),
            "holds": False, "matches": [], "ambiguous": False, "error": data.get("error"),
            "partial_amendment": bool(data.get("partial_amendment")),
            "amendment_label": data.get("amendment_label") or "",
        }
        if data.get("error") or "holdings" not in data:
            rows.append(row)
            continue
        matches_by_cusip: Dict[str, Dict[str, Any]] = {}
        for h in data["holdings"]:
            issuer_norm = normalize_issuer_name(h["issuer"])
            if not target or not issuer_norm:
                continue
            if _issuer_matches(issuer_norm, target):
                key = f"{h['cusip']}|{h['put_call']}|{h.get('amount_type') or 'SH'}"
                if key in matches_by_cusip:
                    agg = matches_by_cusip[key]
                    agg["shares"] += h["shares"]
                    agg["value"] += h["value"]
                    agg["pct_portfolio"] = (agg["pct_portfolio"] or 0) + (h["pct_portfolio"] or 0)
                else:
                    matches_by_cusip[key] = dict(h)
        # Berkshire's 13F lists the same issuer many times (other
        # managers); aggregating by CUSIP gives one row per class.
        matches = list(matches_by_cusip.values())
        row["matches"] = matches
        # A PUT is a bearish bet, PRN is bond principal — neither is
        # holding the stock.
        def _is_stock(m):
            return not (m.get("put_call") or "") and (m.get("amount_type") or "SH") != "PRN"
        row["holds"] = any(_is_stock(m) for m in matches)
        # More than one CUSIP under the same issuer name = class shares:
        # do not guess which class the ticker is.
        row["ambiguous"] = len({m["cusip"] for m in matches if _is_stock(m)}) > 1
        rows.append(row)
    # Phil Town in the same table: same shape as a 13F row, source
    # "N-PORT" so the UI can label the filing type.
    nport_row = check_nport(ticker, company_name)
    nport_row["source"] = "N-PORT"
    rows.append(nport_row)
    return rows


# ---------------------------------------------------------------------------
# N-PORT — Rule One Fund (Phil Town), a mutual fund, not a 13F filer.
# Verified 2026-11-04: World Funds Trust CIK 1396092, series
# S000065131 "Rule One Fund", latest public NPORT-P at the time was
# report 2026-06-30, filed 2026-08-25, accession 0001396092-26-000449,
# net assets $189,470,810.80, 41 invstOrSec entries (12 common-stock
# EC, plus derivatives DE and a money-market STIV).
# Only assetCat == "EC" (common stock) entries count as holdings here:
# derivatives on the same issuer (e.g. CALL/PUT Netflix) and the
# Federated money-market position are excluded, and a "Default" name
# falls back to the entry's title, which is the real issuer name.
# The raw XML is the filing-directory primary_doc.xml — NOT the
# xslFormNPORT-P_X01/primary_doc.xml path, which SEC serves as a
# rendered HTML view with no usable holding tags.
RULE_ONE_CIK = 1396092
RULE_ONE_SERIES_ID = "S000065131"


def parse_nport_xml(xml_text: str) -> Dict[str, Any]:
    """Parse a raw NPORT-P XML document into its fund + EC holdings."""
    root = ET.fromstring(xml_text)
    series_name = series_id = report_date = ""
    net_assets: Optional[float] = None
    holdings: List[Dict[str, Any]] = []
    for el in root.iter():
        key = _local(el.tag)
        if key == "seriesName" and el.text:
            series_name = el.text.strip()
        elif key == "seriesId" and el.text and not series_id:
            series_id = el.text.strip()
        elif key == "repPdDate" and el.text:
            report_date = el.text.strip()
        elif key == "netAssets" and el.text:
            try:
                net_assets = float(el.text)
            except Exception:
                net_assets = None
    for node in root.iter():
        if _local(node.tag) != "invstOrSec":
            continue
        fields: Dict[str, str] = {}
        for child in node:
            key = _local(child.tag)
            if key in ("name", "title", "cusip", "balance", "valUSD", "pctVal", "assetCat") and child.text:
                fields[key] = child.text.strip()
        if fields.get("assetCat") != "EC":
            continue
        name = fields.get("name", "") or ""
        if name == "Default":
            name = fields.get("title", "") or ""
        # A negative balance is a SHORT position and a missing/zero
        # balance is no position at all — neither is a holding. Both
        # used to parse as shares 0 / negative and count as held.
        if "balance" not in fields:
            continue
        try:
            shares = float(fields["balance"])
        except Exception:
            continue
        if shares <= 0:
            continue
        try:
            value = float(fields.get("valUSD", "0"))
        except Exception:
            value = 0.0
        try:
            pct = float(fields.get("pctVal", "0")) / 100.0
        except Exception:
            pct = None
        if not name or fields.get("cusip") in ("", "N/A"):
            continue
        holdings.append({
            "issuer": name, "title": fields.get("title", ""),
            "cusip": fields.get("cusip", ""), "shares": shares,
            "value": value, "pct_portfolio": pct,
        })
    return {
        "series_name": series_name, "series_id": series_id,
        "report_date": report_date, "net_assets": net_assets,
        "holdings": holdings,
    }



def _pick_latest_nport(candidates: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Latest N-PORT candidate by (report date, filing date)."""
    if not candidates:
        return None
    return max(candidates,
               key=lambda c: (c.get("report_date") or "", c.get("filing_date") or ""))


@_cache
def _fetch_latest_nport_cached(cik: int = RULE_ONE_CIK, series_id: str = RULE_ONE_SERIES_ID) -> Dict[str, Any]:
    """Latest public NPORT-P for one series, or {'error': ...}.

    Walks the trust's recent NPORT-P filings newest-first and returns
    the first whose parsed seriesId matches. Each candidate is one
    small XML fetch; the whole walk is cached for 24h like the 13Fs.
    """
    sub = _submissions(cik)
    if not sub:
        return {"error": "Couldn't reach SEC EDGAR for the Rule One Fund"}
    recent = sub.get("filings", {}).get("recent", {}) or {}
    forms = recent.get("form") or []
    # Collect EVERY filing for this series and pick the latest by
    # REPORT date: submissions order is filing-date order, so a late
    # amendment to an old quarter used to win over the newer quarter's
    # report and silently regress the row.
    candidates: List[Dict[str, Any]] = []
    for i, form in enumerate(forms):
        if form not in ("NPORT-P", "NPORT-P/A"):
            continue
        try:
            accession = recent["accessionNumber"][i]
            filed = recent["filingDate"][i]
            report = recent["reportDate"][i]
        except Exception:
            continue
        base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}"
        try:
            resp = sec_get(f"{base}/primary_doc.xml", headers=SEC_HEADERS, timeout=30)
            if resp.status_code != 200:
                continue
            parsed = parse_nport_xml(resp.text)
        except Exception:
            continue
        if parsed.get("series_id") != series_id:
            continue
        entry = dict(parsed)
        entry.update({
            "accession": accession, "filing_date": filed, "form": form,
            # The submissions report date is authoritative when the
            # XML's repPdDate is empty; an empty parsed date must not
            # overwrite it.
            "report_date": parsed.get("report_date") or report,
        })
        candidates.append(entry)
    best = _pick_latest_nport(candidates)
    if best is None:
        return {"error": "No public N-PORT filing found for the Rule One Fund in the trust's recent filings"}
    return best


def fetch_latest_nport(cik: int = RULE_ONE_CIK, series_id: str = RULE_ONE_SERIES_ID) -> Dict[str, Any]:
    data = _fetch_latest_nport_cached(cik, series_id)
    if data.get("error"):
        try:
            _fetch_latest_nport_cached.delete(cik, series_id)
        except Exception:
            pass
    return data


def check_nport(ticker: str, company_name: Optional[str]) -> Dict[str, Any]:
    """Does the Rule One Fund hold this ticker, by issuer name?

    Helper used by check_holdings to build the Phil Town row in the
    same table as the 13F managers — not a separate UI function.
    Returns the same shape as one 13F row, plus the fund's net assets
    so the UI can show the position as a % of the fund.
    """
    target = normalize_issuer_name(company_name or ticker)
    data = fetch_latest_nport()
    row: Dict[str, Any] = {
        "person": "Phil Town", "manager": "Rule One Fund (RULRX)",
        "report_date": data.get("report_date"), "filing_date": data.get("filing_date"),
        "holds": False, "matches": [], "ambiguous": False, "error": data.get("error"),
        "net_assets": data.get("net_assets"), "series_name": data.get("series_name"),
    }
    if data.get("error") or "holdings" not in data:
        return row
    matches_by_cusip: Dict[str, Dict[str, Any]] = {}
    for h in data["holdings"]:
        issuer_norm = normalize_issuer_name(h["issuer"])
        if not target or not issuer_norm:
            continue
        if _issuer_matches(issuer_norm, target):
            key = h["cusip"]
            if key in matches_by_cusip:
                agg = matches_by_cusip[key]
                agg["shares"] += h["shares"]
                agg["value"] += h["value"]
                agg["pct_portfolio"] = (agg["pct_portfolio"] or 0) + (h["pct_portfolio"] or 0)
            else:
                matches_by_cusip[key] = dict(h)
    matches = list(matches_by_cusip.values())
    row["matches"] = matches
    row["holds"] = bool(matches)
    row["ambiguous"] = len({m["cusip"] for m in matches}) > 1
    return row

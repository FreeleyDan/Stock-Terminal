"""
signals.py

Rule-based BUY / SELL flags. Pure functions (no I/O) built on a snapshot
and its valuation. These are mechanical screens on the model's numbers,
not financial advice.

BUY (Rule #1: a wonderful business at a margin-of-safety price):
  BUY        price <= Margin of Safety price, Quality Score >= minimum,
             and the Debt Test has not failed (same gate as adding)
  NEAR BUY   quality OK, Debt Test not failed, and price within
             `near_buy_pct`% above the MOS price
  CHEAP, WEAK QUALITY   price <= MOS price but Quality Score below the minimum
  WAIT       otherwise
  NO VALUATION  no Sticker Price could be computed

SELL (Rule #1: sell when price reaches fair value, or the business changes):
  SELL       price >= Sticker Price
  REVIEW     price within `approach_pct`% below Sticker, OR Quality Score
             below `min_moat_hold`, OR the Debt Test failed, OR (optional)
             down more than `max_loss_pct`% vs your cost
  HOLD       none of the above

Missing evidence is NOT deterioration: a snapshot with no Quality Score,
or one flagged financial_limited_data (financial-sector shape — CapEx /
owner earnings / FCF not reported, so quality rests on partial inputs),
gets REVIEW with lean UNKNOWN, never a LEAN SELL. Funds (is_fund) are
guarded here, in this module, so no caller can accidentally signal one.
A holding whose effective sector is REIT is likewise capped at
REVIEW / UNKNOWN — the GAAP-EPS framework does not apply to REITs.
The effective sector is the manual sector tag when set, else the
auto-detected sector from the SEC submissions SIC (snapshot
"sector_auto": SIC 6798, or 6799 with REIT name evidence).

PORTFOLIO (for something you already own — BUY means "add", not a first buy):
  BUY        owned, price <= MOS price, Quality Score >= buy minimum, and no
             quality REVIEW flag (low quality / failed Debt Test)
  NEAR BUY   owned, quality OK, price within `near_buy_pct`% above MOS price
  SELL / REVIEW / HOLD  as in SELL above
Each signal comes with plain-English reasons.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

BUY = "BUY"
NEAR_BUY = "NEAR BUY"
WEAK = "CHEAP, WEAK QUALITY"
WAIT = "WAIT"
NO_VALUATION = "NO VALUATION"

SELL = "SELL"
REVIEW = "REVIEW"
HOLD = "HOLD"

BUY_RANK = {BUY: 0, NEAR_BUY: 1, WEAK: 2, WAIT: 3, NO_VALUATION: 4}
SELL_RANK = {SELL: 0, REVIEW: 1, HOLD: 2, NO_VALUATION: 3}
# Portfolio rows sort with the most actionable first: SELL, then BUY/ADD,
# then NEAR BUY, then REVIEW, then HOLD.
PORTFOLIO_RANK = {SELL: 0, BUY: 1, NEAR_BUY: 2, REVIEW: 3, WEAK: 3, HOLD: 4, NO_VALUATION: 5}

def display_signal(sig) -> str:
    """Definitive display label: REVIEW splits by lean into
    LEAN SELL / LEAN HOLD; UNKNOWN lean stays REVIEW.
    Internal signal/rank unchanged."""
    if not isinstance(sig, dict):
        return str(sig)
    if sig.get("signal") != REVIEW:
        return sig.get("signal") or ""
    lean = sig.get("lean")
    if lean == "SELL":
        return "LEAN SELL"
    if lean == "KEEP":
        return "LEAN HOLD"
    return REVIEW



def _money(v: Optional[float]) -> str:
    return "\u2014" if v is None else f"${v:,.2f}"


def _debt_failed(snapshot: Dict[str, Any]) -> bool:
    """Gatekeeper Debt Test fail OR a manual debt_ratio > 3x: a
    user-entered ratio gates BUY exactly like a pulled fail."""
    gk = snapshot.get("gatekeeper") or {}
    if (gk.get("debt_test") or {}).get("status") == "fail":
        return True
    manual = snapshot.get("debt_ratio_manual")
    return _finite(manual) and manual > 3.0


def _debt_fail_reason(snapshot: Dict[str, Any]) -> str:
    gk = snapshot.get("gatekeeper") or {}
    if (gk.get("debt_test") or {}).get("status") == "fail":
        return "Debt Test failed (long-term debt > 3x owner earnings)"
    return (f"Debt Test failed on your manual debt ratio "
            f"({snapshot.get('debt_ratio_manual'):g}x > 3x owner earnings)")


def quality_score(snapshot: Dict[str, Any]) -> float:
    """The Quality Score (renamed 80/10/10 Big Five + Debt + CapEx score)
    for a snapshot. Snapshots built before the rename carry only
    "moat_score" — and that WAS the quality score — so fall back to it
    only when "quality_score" is absent. (With a new snapshot,
    "moat_score" is the separate competitive-moat footprint, never the
    quality value.) Missing/None reads as 0.0."""
    if "quality_score" in snapshot:
        q = snapshot.get("quality_score")
        return q if _finite(q) else 0.0
    q = snapshot.get("moat_score")
    return q if _finite(q) else 0.0


def _quality_value(snapshot: Dict[str, Any]) -> Optional[float]:
    """The Quality Score as an Optional: None when the snapshot carries
    no usable score at all. quality_score() collapses missing to 0.0
    for display/filter use, but the signal functions must distinguish
    "no evidence" (None) from "worst possible quality" (0.0) — mapping
    None to 0 made a gold trust (GLD) read as deteriorated."""
    if "quality_score" in snapshot:
        q = snapshot.get("quality_score")
        return float(q) if _finite(q) else None
    q = snapshot.get("moat_score")
    return float(q) if _finite(q) else None


def _financial_limited(snapshot: Dict[str, Any]) -> bool:
    """Financial-sector shape: CapEx / owner earnings / FCF all absent,
    so the Quality Score and Debt Test rest on partial inputs. The flag
    lives on the gatekeeper dict; older snapshots may carry it at the
    top level."""
    if snapshot.get("financial_limited_data"):
        return True
    return bool((snapshot.get("gatekeeper") or {}).get("financial_limited_data"))


def _quality_unavailable(snapshot: Dict[str, Any]) -> bool:
    """True when no quality lean can be drawn: no Quality Score at all,
    or a financial-limited snapshot whose score is partial-evidence."""
    return _quality_value(snapshot) is None or _financial_limited(snapshot)


def _quality_unavailable_reason(snapshot: Dict[str, Any]) -> str:
    if _financial_limited(snapshot):
        return ("Quality Score rests on limited data (financial — no CapEx / "
                "owner earnings / FCF reported), so no quality lean can be drawn")
    return "No Quality Score available, so no quality lean can be drawn"


def _is_fund(snapshot: Dict[str, Any]) -> bool:
    return bool(snapshot.get("is_fund"))


def effective_sector(snapshot: Dict[str, Any]) -> Optional[str]:
    """The sector that governs sector-aware logic: the manual tag
    ("sector_manual", user-entered in the app) when set, else the
    auto-detected sector ("sector_auto", from the SEC submissions
    SIC — see data_fetcher.classify_sector). None when neither
    exists. A manual tag ALWAYS overrides the auto detection, in
    both directions (tagging a REIT "Utility" un-caps it; tagging
    anything "REIT" caps it)."""
    manual = snapshot.get("sector_manual")
    if isinstance(manual, str) and manual:
        return manual
    auto = snapshot.get("sector_auto")
    if isinstance(auto, str) and auto:
        return auto
    return None


_BIG_FIVE_LABELS = {
    "ROIC": "ROIC",
    "Equity_Per_Share": "Equity/share (BVPS)",
    "EPS": "EPS",
    "Sales": "Sales",
    "Free_Cash_Flow": "Free cash flow",
}


def _buy_disclosures(snapshot: Dict[str, Any]) -> List[str]:
    """Caveats attached to BUY / NEAR BUY reasons — strength the headline
    hides: any Big Five metric FAILING at the 1-year horizon (the long
    horizons can pass while the latest year deteriorates), and a TTM
    EPS base below the latest annual EPS (the Sticker is built on the
    weaker trailing number). Disclosure only — never changes the signal."""
    out: List[str] = []
    big_five = (snapshot.get("gatekeeper") or {}).get("big_five") or {}
    failing_1yr = []
    for metric, label in _BIG_FIVE_LABELS.items():
        horizons = big_five.get(metric) or {}
        cell = horizons.get(1) or horizons.get("1") or {}
        if isinstance(cell, dict) and cell.get("status") == "fail":
            failing_1yr.append(label)
    if failing_1yr:
        out.append("Heads-up: 1-yr Big Five failing — " + ", ".join(failing_1yr)
                   + " (longer horizons pass, the latest year does not)")
    cur = snapshot.get("current_eps")
    ann = snapshot.get("annual_eps")
    if snapshot.get("ttm_used") and _finite(cur) and _finite(ann) and cur < ann:
        out.append(f"Heads-up: TTM EPS {_money(cur)} is below the latest annual EPS "
                   f"{_money(ann)} — the Sticker is built on the weaker trailing year")
    return out


def buy_signal(
    snapshot: Dict[str, Any],
    valuation: Dict[str, Any],
    min_moat_score: float = 60.0,
    near_buy_pct: float = 15.0,
) -> Dict[str, Any]:
    price = snapshot.get("current_price")
    mos = valuation.get("margin_of_safety_price")
    sticker = valuation.get("sticker_price")
    if _is_fund(snapshot):
        return {"signal": NO_VALUATION,
                "reasons": ["Fund — no Sticker Price, Quality Score, or signal"],
                "pct_above_buy": None}
    if _quality_unavailable(snapshot):
        return {"signal": NO_VALUATION,
                "reasons": [_quality_unavailable_reason(snapshot)
                            + " — no buy call can be made"],
                "pct_above_buy": None}
    quality = quality_score(snapshot)

    if not _finite(price) or price <= 0 or not _finite(mos) or mos <= 0 or not _finite(sticker) or sticker <= 0:
        return {"signal": NO_VALUATION, "reasons": [valuation.get("note") or "No valuation available"], "pct_above_buy": None}

    pct_above = (price / mos - 1.0) * 100.0
    if not math.isfinite(pct_above):
        pct_above = None
    quality_ok = quality >= min_moat_score
    gk = snapshot.get("gatekeeper") or {}
    debt_failed = _debt_failed(snapshot)
    reasons: List[str] = []

    if price <= mos:
        reasons.append(f"Price {_money(price)} is at/below the margin-of-safety price {_money(mos)}")
        if quality_ok and not debt_failed:
            reasons.append(f"Quality Score {quality:g} meets the {min_moat_score:g} minimum")
            reasons.extend(_buy_disclosures(snapshot))
            signal = BUY
        else:
            if not quality_ok:
                reasons.append(f"But Quality Score {quality:g} is below the {min_moat_score:g} minimum")
            if debt_failed:
                reasons.append("But the " + _debt_fail_reason(snapshot) + " — no buy until the balance sheet passes")
            signal = WEAK
    elif quality_ok and not debt_failed and pct_above is not None and pct_above <= near_buy_pct:
        reasons.append(f"Price is {pct_above:.1f}% above the {_money(mos)} buy price (within {near_buy_pct:g}%)")
        reasons.extend(_buy_disclosures(snapshot))
        signal = NEAR_BUY
    else:
        reasons.append(f"Price is {pct_above:.1f}% above the {_money(mos)} buy price"
                       if pct_above is not None else
                       f"Price is far above the {_money(mos)} buy price")
        if not quality_ok:
            reasons.append(f"Quality Score {quality:g} is below the {min_moat_score:g} minimum")
        if debt_failed:
            reasons.append(_debt_fail_reason(snapshot) + " — no buy until the balance sheet passes")
        signal = WAIT
    return {"signal": signal, "reasons": reasons, "pct_above_buy": pct_above}


def sell_signal(
    snapshot: Dict[str, Any],
    valuation: Dict[str, Any],
    avg_cost: Optional[float] = None,
    approach_pct: float = 10.0,
    min_moat_hold: float = 40.0,
    max_loss_pct: float = 0.0,
) -> Dict[str, Any]:
    if _is_fund(snapshot):
        return {"signal": REVIEW,
                "reasons": ["Fund — no Sticker Price, Quality Score, or signal"],
                "lean": "UNKNOWN",
                "lean_note": "Fund — price and distributions only, no keep/sell lean"}
    price = snapshot.get("current_price")
    sticker = valuation.get("sticker_price")
    quality = _quality_value(snapshot)
    quality_unavailable = _quality_unavailable(snapshot)
    gk = snapshot.get("gatekeeper") or {}

    signal = HOLD
    reasons: List[str] = []
    no_valuation = False
    approaching = False
    low_quality = False
    loss_hit = False

    def escalate(new: str) -> None:
        nonlocal signal
        if SELL_RANK[new] < SELL_RANK[signal]:
            signal = new

    if not _finite(price) or not _finite(sticker) or price <= 0 or sticker <= 0:
        escalate(REVIEW)
        no_valuation = True
        reasons.append((valuation.get("note") or "No valuation available") + " \u2014 can't judge price vs fair value")
    elif price >= sticker:
        escalate(SELL)
        reasons.append(f"Price {_money(price)} is at/above Sticker Price {_money(sticker)} (fair value reached)")
    elif price >= sticker * (1 - approach_pct / 100.0):
        escalate(REVIEW)
        approaching = True
        reasons.append(f"Price is within {approach_pct:g}% of Sticker Price {_money(sticker)}")

    if quality_unavailable:
        # Missing/partial quality evidence is not deterioration: it
        # never produces a quality sell lean. It does block a clean
        # HOLD — the business can't be vouched for either way.
        reasons.append(_quality_unavailable_reason(snapshot))
        if signal == HOLD:
            escalate(REVIEW)
    elif quality is not None and quality < min_moat_hold:
        escalate(REVIEW)
        low_quality = True
        reasons.append(f"Quality Score {quality:g} is below {min_moat_hold:g}")

    debt_failed = _debt_failed(snapshot)
    if debt_failed:
        escalate(REVIEW)
        reasons.append(_debt_fail_reason(snapshot))

    if max_loss_pct > 0 and avg_cost and price is not None and avg_cost > 0:
        loss_pct = (avg_cost - price) / avg_cost * 100.0
        if loss_pct >= max_loss_pct:
            escalate(REVIEW)
            loss_hit = True
            reasons.append(f"Down {loss_pct:.1f}% vs your cost (your {max_loss_pct:g}% limit)")

    if not reasons:
        reasons.append("Below fair value with acceptable quality")
    if signal == SELL:
        lean, lean_note = "SELL", "Fair value reached"
    elif signal == HOLD:
        lean, lean_note = "KEEP", "Below fair value with acceptable quality"
    elif low_quality or debt_failed or loss_hit:
        lean, lean_note = "SELL", "Business quality deteriorated or loss limit hit"
    elif approaching:
        lean, lean_note = "KEEP", "Hold until Sticker Price, then sell"
    else:
        lean, lean_note = "UNKNOWN", "No valuation or no quality evidence — price alone cannot say keep or sell"
    return {"signal": signal, "reasons": reasons, "lean": lean, "lean_note": lean_note}


def portfolio_signal(
    snapshot: Dict[str, Any],
    valuation: Dict[str, Any],
    avg_cost: Optional[float] = None,
    approach_pct: float = 10.0,
    min_moat_hold: float = 40.0,
    max_loss_pct: float = 0.0,
    min_moat_buy: float = 60.0,
    near_buy_pct: float = 15.0,
) -> Dict[str, Any]:
    """BUY / NEAR BUY / HOLD / REVIEW / SELL for a holding you already own.

    Priority, in order: SELL (fair value reached) > REVIEW for a quality
    problem (low quality or failed Debt Test — never add to a deteriorating
    business just because it is cheap) > BUY / NEAR BUY (wonderful business
    at or near its MOS price) > REVIEW for price approaching Sticker or
    for a loss vs cost beyond the limit > HOLD.

    A loss vs cost alone does not block a BUY: being down is not a
    business-quality signal, and a wonderful business that fell to its
    MOS price can still be an add. It is still noted in the reasons.

    Every result also carries a "lean" — a keep/sell reading of the
    signal, because REVIEW alone does not say which way to lean:
      SELL signal / quality REVIEW -> lean SELL (fair value reached,
        or the business itself changed — the Rule #1 sell trigger)
      WEAK REVIEW (cheap but quality too weak to add) -> lean KEEP
        (hold, do not add)
      approaching-Sticker REVIEW -> lean KEEP (hold until Sticker,
        then sell)
      loss-limit REVIEW -> lean SELL (your loss limit was hit;
        only keep if the thesis is unchanged and you can say why)
      BUY -> lean ADD, NEAR BUY / HOLD -> lean KEEP, no valuation ->
        lean UNKNOWN (price alone cannot judge it).
      Missing Quality Score, financial-limited data, a fund snapshot,
        or an effective REIT sector (manual tag, else auto-detected)
        -> REVIEW, lean UNKNOWN: absence of evidence is never read
        as deterioration.
    The lean is a reading of the reasons, not a new signal: a SELL
    signal still means sell, and a BUY signal still means add.
    """
    if _is_fund(snapshot):
        return {"signal": REVIEW,
                "reasons": ["Fund — no Sticker Price, Quality Score, or signal"],
                "lean": "UNKNOWN",
                "lean_note": "Fund — price and distributions only, no keep/sell lean"}
    if effective_sector(snapshot) == "REIT":
        # REIT (manual tag, or auto-detected from the SEC SIC):
        # GAAP EPS is depreciation-depressed by construction, so the
        # Sticker/Debt/Quality framework misreads the business. Cap
        # at REVIEW/UNKNOWN — the dividend tab's REIT-aware safety
        # treatment is the right lens.
        _auto = not snapshot.get("sector_manual")
        return {"signal": REVIEW,
                "reasons": [("REIT (auto-detected from SEC filings) — see Dividend tab: "
                             if _auto else "REIT — see Dividend tab: ")
                            + "the GAAP EPS framework doesn't apply to REITs, "
                              "so no keep/sell lean here"],
                "lean": "UNKNOWN",
                "lean_note": "REIT — see Dividend tab"}
    price = snapshot.get("current_price")
    sticker = valuation.get("sticker_price")
    mos = valuation.get("margin_of_safety_price")
    quality = quality_score(snapshot)
    debt_failed = _debt_failed(snapshot)
    quality_unavailable = _quality_unavailable(snapshot)
    # Missing/partial quality evidence is NOT deterioration: only a
    # real score below the hold minimum (or a failed Debt Test, which
    # is separate balance-sheet evidence) earns the SELL lean.
    quality_review = (not quality_unavailable and quality < min_moat_hold) or debt_failed

    if (not _finite(price) or not _finite(sticker) or not _finite(mos)
            or price <= 0 or sticker <= 0 or mos <= 0):
        sell = sell_signal(snapshot, valuation, avg_cost, approach_pct, min_moat_hold, max_loss_pct)
        if quality_review:
            return {"signal": REVIEW, "reasons": sell["reasons"], "lean": "SELL",
                    "lean_note": "Business quality deteriorated — a changed business is the Rule #1 sell trigger"}
        return {"signal": REVIEW, "reasons": sell["reasons"], "lean": "UNKNOWN",
                "lean_note": "No valuation — price alone cannot say keep or sell"}

    if price >= sticker:
        return {
            "signal": SELL,
            "reasons": [f"Price {_money(price)} is at/above Sticker Price {_money(sticker)} (fair value reached)"],
            "lean": "SELL", "lean_note": "Fair value reached",
        }

    if quality_review:
        reasons = []
        if not quality_unavailable and quality < min_moat_hold:
            reasons.append(f"Quality Score {quality:g} is below {min_moat_hold:g} — do not add")
        if debt_failed:
            reasons.append(_debt_fail_reason(snapshot) + " — do not add")
        return {"signal": REVIEW, "reasons": reasons, "lean": "SELL",
                "lean_note": "Business quality deteriorated — a changed business is the Rule #1 sell trigger"}

    if quality_unavailable:
        return {"signal": REVIEW,
                "reasons": [_quality_unavailable_reason(snapshot)
                            + " — hold the position, but no add and no sell lean from quality"],
                "lean": "UNKNOWN",
                "lean_note": "Quality evidence missing or partial — no keep/sell lean"}

    buy = buy_signal(snapshot, valuation, min_moat_buy, near_buy_pct)
    _loss_note = []
    if max_loss_pct > 0 and avg_cost and avg_cost > 0 and price is not None:
        _loss_pct = (avg_cost - price) / avg_cost * 100.0
        if _loss_pct >= max_loss_pct:
            _loss_note = [f"Down {_loss_pct:.1f}% vs your cost (your {max_loss_pct:g}% limit) — noted, not blocking the add"]
    if buy["signal"] == BUY:
        return {"signal": BUY, "reasons": ["Owned holding — add signal:"] + buy["reasons"] + _loss_note,
                "lean": "ADD", "lean_note": "Wonderful business at/below its buy price"}
    if buy["signal"] == NEAR_BUY:
        return {"signal": NEAR_BUY, "reasons": ["Owned holding — near-add signal:"] + buy["reasons"] + _loss_note,
                "lean": "KEEP", "lean_note": "Close to its buy price — hold until it reaches it"}
    if buy["signal"] == WEAK:
        return {"signal": REVIEW, "reasons": buy["reasons"] + ["Do not add — quality is too weak"],
                "lean": "KEEP", "lean_note": "Cheap but too weak to add — hold, do not add"}

    reasons: List[str] = []
    approaching = price >= sticker * (1 - approach_pct / 100.0)
    if approaching:
        reasons.append(f"Price is within {approach_pct:g}% of Sticker Price {_money(sticker)}")
    loss_hit = False
    if max_loss_pct > 0 and avg_cost and price is not None and avg_cost > 0:
        loss_pct = (avg_cost - price) / avg_cost * 100.0
        if loss_pct >= max_loss_pct:
            loss_hit = True
            reasons.append(f"Down {loss_pct:.1f}% vs your cost (your {max_loss_pct:g}% limit)")
    if reasons:
        if loss_hit:
            return {"signal": REVIEW, "reasons": reasons, "lean": "SELL",
                    "lean_note": "Loss limit hit — consider exiting unless the thesis is unchanged"}
        return {"signal": REVIEW, "reasons": reasons, "lean": "KEEP",
                "lean_note": "Hold until Sticker Price, then sell"}
    return {"signal": HOLD, "reasons": ["Below fair value with acceptable quality"],
            "lean": "KEEP", "lean_note": "Below fair value with acceptable quality"}

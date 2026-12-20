"""
calculations.py

Pure, side-effect-free financial math for a Rule #1 Investing (Phil Town) /
Buffett-style "business quality" analysis. No I/O, no external calls.

Every function is wrapped in try/except and returns None on any bad input
(non-numeric, zero/negative where undefined, missing data) so callers
(gatekeeper.py, app.py) never need to guard against exceptions bubbling up
from here -- they only need to check for None.
"""

from __future__ import annotations

import math
import statistics
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple


def calculate_cagr(
    start_value: float, end_value: float, periods: float
) -> Optional[float]:
    """
    Compound Annual Growth Rate.

    Rationale (Rule #1 / Phil Town "Big Five" growth test):
    Every Big Five metric (ROIC, Equity/Share, EPS, Sales, Free Cash Flow)
    is judged by its historical CAGR over 1/3/5/10-year windows. A wonderful
    business compounds these metrics at >=10%/year -- roughly the long-run
    return Buffett considers the minimum worth the risk of owning a single
    business instead of an index fund. CAGR (not simple average growth) is
    used because it correctly accounts for compounding over multi-year
    windows.

    Formula: (end_value / start_value) ** (1 / periods) - 1

    Returns None if start_value <= 0, end_value <= 0 (CAGR is undefined /
    not meaningful across a sign change, e.g. negative-to-positive equity),
    periods <= 0, or inputs are non-numeric.
    """
    if any(isinstance(v, bool) for v in (start_value, end_value, periods)):
        return None
    try:
        start_value = float(start_value)
        end_value = float(end_value)
        periods = float(periods)
        if not all(math.isfinite(v) for v in (start_value, end_value, periods)):
            return None
        if start_value <= 0 or end_value <= 0 or periods <= 0:
            return None
        result = (end_value / start_value) ** (1.0 / periods) - 1.0
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def calculate_owner_earnings(
    net_income: float, depreciation_amortization: float, cap_ex: float
) -> Optional[float]:
    """
    Owner Earnings (Buffett's preferred substitute for reported EPS/net
    income as a measure of true cash-generating power).

    Rationale: In his 1986 shareholder letter, Buffett defined owner
    earnings as the cash a business could distribute to owners without
    impairing its competitive position or unit volume -- net income plus
    non-cash depreciation/amortization charges, less the capital
    expenditure required to maintain the business. It strips out the
    accounting non-cash add-backs and nets out the reinvestment a business
    MUST make just to stand still, giving a cleaner picture than GAAP net
    income of what a business could actually pay out.

    Formula: net_income + depreciation_amortization - cap_ex

    Note: cap_ex is expected as a positive number representing cash spent
    on capital expenditures (this module does not assume a sign
    convention from the raw XBRL fact -- normalize sign in data_fetcher.py
    before calling this).

    Returns None on non-numeric input.
    """
    try:
        net_income = float(net_income)
        depreciation_amortization = float(depreciation_amortization)
        cap_ex = float(cap_ex)
        if not all(math.isfinite(v) for v in (net_income, depreciation_amortization, cap_ex)):
            return None
        result = net_income + depreciation_amortization - cap_ex
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def calculate_sticker_price(
    current_eps: float,
    estimated_growth_rate: float,
    historical_pe: float,
    discount_rate: float = 0.15,
) -> Optional[float]:
    """
    Sticker Price -- Phil Town's "what is this business worth today"
    number, built directly from Rule #1 Investing's "Four Ms" valuation
    method (itself a simplified, retail-friendly version of a discounted
    cash flow on EPS).

    Method:
      1. Project EPS 10 years forward at estimated_growth_rate.
      2. Apply a projected future P/E equal to
         min(historical_pe, 2 * growth_rate_as_a_whole_number).
         Rationale: Phil Town caps the exit multiple at 2x the growth
         rate (e.g. a 15% grower gets at most a 30 P/E) as a sanity
         check against paying a "story premium" for growth that a
         business's own historical trading multiple wouldn't support --
         you use whichever of the two is MORE conservative (the min).
      3. Future stock value = projected EPS (year 10) * future PE.
      4. Discount that future value back to the present at
         discount_rate (Phil Town's default "minimum acceptable rate of
         return" is 15%, and the app now defaults to 15% per the user's
         choice; callers should still pass their own required return).

    growth_rate_as_whole_number: estimated_growth_rate is expected as a
    decimal (0.12 for 12%); internally converted to 12 for the 2x-cap
    comparison against historical_pe, which is itself expressed as a
    plain multiple (e.g. 18.5).

    Returns None if current_eps <= 0 (the method is not meaningful for a
    business with no current earnings), estimated_growth_rate <= -1
    (would imply negative-or-worse compounding), historical_pe <= 0, or
    discount_rate <= -1, or on any non-numeric input.
    """
    if any(isinstance(v, bool) for v in
           (current_eps, estimated_growth_rate, historical_pe, discount_rate)):
        return None
    try:
        current_eps = float(current_eps)
        estimated_growth_rate = float(estimated_growth_rate)
        historical_pe = float(historical_pe)
        discount_rate = float(discount_rate)
        if not all(math.isfinite(v) for v in
                   (current_eps, estimated_growth_rate, historical_pe, discount_rate)):
            return None
        if current_eps <= 0:
            return None
        if estimated_growth_rate <= -1.0:
            return None
        if historical_pe <= 0:
            return None
        if discount_rate <= -1.0:
            return None

        periods = 10
        projected_eps = current_eps * ((1.0 + estimated_growth_rate) ** periods)

        growth_rate_as_whole_number = estimated_growth_rate * 100.0
        future_pe = min(historical_pe, 2.0 * growth_rate_as_whole_number)
        if future_pe <= 0:
            # A non-positive growth estimate collapses the 2x-growth cap
            # to <= 0, which makes the future-value step meaningless.
            return None

        future_value = projected_eps * future_pe
        sticker_price = future_value / ((1.0 + discount_rate) ** periods)
        return sticker_price if math.isfinite(sticker_price) else None
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def calculate_ddm_value(
    dividend_per_share: float,
    dividend_growth_rate: float,
    discount_rate: float,
) -> Optional[float]:
    """
    Gordon growth Dividend Discount Model value — dividend tab only.

    Value = DPS * (1 + growth) / (discount - growth). This is a
    cross-check on the Rule #1 EPS sticker, not a replacement for it:
    it values only the dividend stream, so it will usually be lower
    than an EPS sticker for a company that retains most earnings.
    Returns None if DPS <= 0, growth < 0, or discount <= growth
    (the formula explodes when growth meets or exceeds the discount
    rate, which is a sign the growth assumption is not sustainable).
    """
    if any(isinstance(v, bool) for v in
           (dividend_per_share, dividend_growth_rate, discount_rate)):
        return None
    try:
        dps = float(dividend_per_share)
        g = float(dividend_growth_rate)
        r = float(discount_rate)
        if not all(math.isfinite(v) for v in (dps, g, r)):
            return None
        if dps <= 0 or g < 0 or r - g < 0.02 - 1e-9:
            # 1e-9 slack: 0.15-0.13 is 0.019999... in float, but a true
            # 2pp spread is exactly at the guard and must value.
            # Within 2pp of the discount rate the Gordon formula
            # explodes (g=14.9%, r=15% -> 1149x DPS); no cap, no value.
            return None
        result = dps * (1.0 + g) / (r - g)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def calculate_margin_of_safety(sticker_price: float) -> Optional[float]:
    """
    Margin of Safety (MOS) Price.

    Rationale: Phil Town's Rule #1 -- "don't lose money" -- is operationalized
    by never paying more than half of a business's calculated intrinsic
    (sticker) value. The 50% discount is a deliberate margin of error: it
    cushions against optimistic growth-rate assumptions, forecasting error,
    and the risk that a wonderful business's moat erodes faster than
    expected. Buying at or below the MOS price aims to roughly double your
    money over the payback of the valuation even if the sticker price
    estimate itself was too high.

    Formula: sticker_price * 0.50

    Returns None if sticker_price is None, non-numeric, or <= 0.
    """
    try:
        sticker_price = float(sticker_price)
        if not math.isfinite(sticker_price) or sticker_price <= 0:
            return None
        return sticker_price * 0.50
    except (TypeError, ValueError):
        return None


def estimate_growth_rate_from_eps_history(eps_history: Dict[int, float]) -> Optional[float]:
    """
    Estimates a forward growth rate for the Sticker Price calculation
    from historical EPS CAGR, preferring the longest available horizon
    (10yr) and falling back to shorter ones (5/3/1yr) if longer history
    isn't available.

    Rationale: a simplification of Rule #1 Investing's growth-rate step.
    A full workflow also weighs analyst estimates and Sales/Equity
    growth, but EPS CAGR is a defensible single proxy when only SEC
    EDGAR history is wired up (no analyst-estimate data source here).

    eps_history: {years_ago: eps_value}, where 0 is the most recent
    fiscal year. Returns None if the current year's EPS is missing or
    non-positive, or if no prior horizon has usable data.
    """
    try:
        def _get(h):
            v = eps_history.get(h)
            return eps_history.get(str(h)) if v is None else v
        current_eps = _get(0)
        if current_eps is None or isinstance(current_eps, bool) or current_eps <= 0:
            return None
        for years_ago in (10, 5, 3, 1):
            past_eps = _get(years_ago)
            if past_eps is None:
                continue
            cagr = calculate_cagr(past_eps, current_eps, years_ago)
            if cagr is not None:
                return cagr
        return None
    except (TypeError, AttributeError):
        return None


def median_yoy_growth(series_by_date: Dict[str, float]) -> Optional[float]:
    """
    Median year-over-year growth across consecutive fiscal year-ends.

    A CAGR is end-to-end: one terrible base year (or one great year) can
    flatter or flatten it, so it can hide what a business typically did.
    The median YoY shows the typical year's growth instead. Each step is
    annualized by the actual days between year-ends (they are ~365 days
    apart, but filings can shift), and only steps where both values are
    positive count — a change across a loss year or a sign change is not
    a growth rate. Returns None with fewer than two usable steps.
    Mostly display (the audit eye-check). Its one valuation role is the
    gated cyclical fallback in valuation.py, which uses it only when the
    endpoint CAGR is non-positive for a consistently profitable company.
    It never feeds the Moat Score.
    """
    try:
        dated: List[tuple] = []
        for end, val in (series_by_date or {}).items():
            if isinstance(val, bool):
                continue
            try:
                y, m, d = (int(x) for x in str(end).split("-"))
                dated.append((date(y, m, d), float(val)))
            except (TypeError, ValueError):
                continue  # one bad date drops one entry, not the series
        dated.sort()
        steps: List[float] = []
        for (d1, v1), (d2, v2) in zip(dated, dated[1:]):
            days = (d2 - d1).days
            if (days < 200 or days > 550 or v1 <= 0 or v2 <= 0
                    or not math.isfinite(v1) or not math.isfinite(v2)):
                continue
            step = (v2 / v1) ** (365.25 / days) - 1.0
            if math.isfinite(step):
                steps.append(step)
        if len(steps) < 2:
            return None
        result = statistics.median(steps)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _parsed_payments(payments) -> List[Tuple[date, float]]:
    """[(date, $/share)] from raw payment pairs, sorted, positive only.
    Bad entries are dropped rather than raising."""
    out: List[Tuple[date, float]] = []
    try:
        for d, v in payments or []:
            try:
                y, m, dd = (int(x) for x in str(d).split("-"))
                amt = float(v)
                when = date(y, m, dd)  # invalid calendar date drops the entry
            except (TypeError, ValueError):
                continue
            if amt > 0 and math.isfinite(amt):
                out.append((when, amt))
    except TypeError:
        return []
    out.sort()
    return out


def estimate_next_dividend(payments, today: Optional[date] = None) -> Optional[Tuple[str, float]]:
    """
    Estimate the next dividend payment (ISO date, $/share) from the
    payment history [(date, $/share)], most recent last.

    The typical interval is the median gap between recent payments
    (monthly ~30d, quarterly ~91d, semiannual, annual); the next date
    is the last payment plus that interval, rolled forward past today.
    The amount is the last per-share payment, unless it looks like a
    one-off special (more than double the median of the last four), in
    which case the median is used. Returns None with fewer than three
    payments, an unusable interval, or a last payment over 400 days
    ago (the payer may have stopped — no estimate is better than a
    stale one). An estimate, never a promise: companies move dates
    and amounts.
    """
    try:
        parsed = _parsed_payments(payments)
        if len(parsed) < 3:
            return None
        today = today or date.today()
        future = [(d, a) for d, a in parsed if d > today]
        if future:
            # The NEAREST future-dated payment is the upcoming one; a
            # far-future entry (declared special, data error) must not
            # skip the nearer payment or bypass the staleness guard.
            next_d, next_a = future[0]
            if (next_d - today).days > 400:
                return None
            past_amts = [a for d, a in parsed if d <= today][-4:]
            if past_amts and next_a > 2.0 * statistics.median(past_amts):
                next_a = statistics.median(past_amts)  # declared special
            return next_d.isoformat(), next_a
        last_date, last_amt = parsed[-1]
        if (today - last_date).days > 400:
            return None
        recent = parsed[-9:]
        # Exclude special-sized payments from the interval: an extra
        # mid-quarter special creates two short gaps that drag the
        # median interval (and the estimated date) weeks early.
        median_recent_amt = statistics.median([a for _, a in recent])
        regular = [(d, a) for d, a in recent if a <= 2.0 * median_recent_amt]
        if len(regular) >= 3:
            recent = regular
        gaps = [(b[0] - a[0]).days for a, b in zip(recent, recent[1:])]
        interval = statistics.median(gaps)
        if interval < 5 or interval > 400:
            return None
        if (today - last_date).days > 2.0 * interval + 45:
            # Missed ~2 payments: the payer has likely stopped. A flat
            # 400-day guard fabricated upcoming payments for quarterly
            # payers 9+ months silent.
            return None
        step = timedelta(days=int(round(interval)))
        next_date = last_date + step
        for _ in range(60):
            if next_date > today:
                break
            next_date += step
        if next_date <= today:
            return None
        recent_amts = [amt for _, amt in parsed[-4:]]
        median_amt = statistics.median(recent_amts)
        amount = median_amt if last_amt > 2.0 * median_amt else last_amt
        return next_date.isoformat(), amount
    except (TypeError, ValueError, OverflowError):
        return None


def estimate_upcoming_dividends(payments, today: Optional[date] = None,
                                horizon_days: int = 90) -> List[Tuple[str, float]]:
    """All estimated payments in the next `horizon_days`, rolling the
    typical interval forward from the next payment. A monthly payer
    contributes ~3 payments to a 90-day window, not 1."""
    today = today or date.today()
    _all_parsed = _parsed_payments(payments)
    _future_declared = [(d, a) for d, a in _all_parsed if d > today]
    _past_only = [(d.isoformat(), a) for d, a in _all_parsed if d <= today]
    nxt = estimate_next_dividend(_past_only, today=today) if _future_declared else estimate_next_dividend(payments, today=today)
    if nxt is None and not _future_declared:
        return []
    parsed = [(d, a) for d, a in _parsed_payments(payments) if d <= today]
    recent = parsed[-9:]
    if recent:
        # Same special exclusion as estimate_next_dividend: a special
        # 30d after a regular otherwise halves the interval and
        # fabricates payments inside the window.
        _med = statistics.median([a for _, a in recent])
        _regular = [(d, a) for d, a in recent if a <= 2.0 * _med]
        if len(_regular) >= 3:
            recent = _regular
    gaps = [(b[0] - a[0]).days for a, b in zip(recent, recent[1:]) if (b[0] - a[0]).days >= 5]
    interval = statistics.median(gaps) if gaps else 91
    if interval < 5 or interval > 400:
        interval = 91
    step = timedelta(days=int(round(interval)))
    out: List[Tuple[str, float]] = []
    end = today + timedelta(days=horizon_days)
    if nxt is not None:
        d = date.fromisoformat(nxt[0])
        while d <= end and len(out) < 20:
            out.append((d.isoformat(), nxt[1]))
            d += step
    # Declared future payments (incl. specials at actual amount) are
    # real income too, and a declared payment REPLACES any estimate
    # landing within a week of it — the declared date/amount is the
    # fact, the estimate is the guess (a declared $0.60 raise must
    # not show as the $0.50 estimate just because they share a week).
    for fd, fa in _future_declared:
        if fd <= end:
            out = [o for o in out
                   if abs((fd - date.fromisoformat(o[0])).days) > 7]
            out.append((fd.isoformat(), fa))
    out.sort()
    return out[:20]


def dividends_received_per_share(payments, today: Optional[date] = None, days: int = 365) -> float:
    """
    Sum of per-share payments in the trailing `days` window ending
    today. Multiply by shares for an estimated cash-received figure —
    estimated because it applies today's share count to the whole
    window (shares bought mid-window received less). 0.0 when there
    are no payments in the window.
    """
    try:
        today = today or date.today()
        start = today - timedelta(days=days)
        return sum(amt for d, amt in _parsed_payments(payments) if start < d <= today)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def arorc_cash_secured_put(
    strike: float, premium: float, dte: float
) -> Optional[Dict[str, float]]:
    """
    ARORC for a cash-secured (naked) Rule #1 put — Sheet 1 of the user's
    ARORC_Calculator.xlsx, formula-for-formula:

        Risk Capital (RC) = Strike - Premium            (B5  = B6 - B7)
        RORC              = Premium / RC                (B8  = B7 / B5)
        Multiplier        = 365 / DTE                   (B9  = 365 / B10)
        ARORC             = RORC * Multiplier           (B11 = B8 * B9)

    RC is the cash actually at risk per share if assigned (you pay the
    strike but keep the premium); the sheet's column C shows it per
    contract (RC * 100), mirrored here as risk_capital_per_contract.

    Returns None on bad input: non-numeric/bool, strike <= 0,
    premium < 0, DTE <= 0, or RC <= 0 (premium >= strike means there is
    no risk capital left to earn a return on).
    """
    if any(isinstance(v, bool) for v in (strike, premium, dte)):
        return None
    try:
        strike = float(strike)
        premium = float(premium)
        dte = float(dte)
        if not all(math.isfinite(v) for v in (strike, premium, dte)):
            return None
        if strike <= 0 or premium < 0 or dte <= 0:
            return None
        risk_capital = strike - premium
        if risk_capital <= 0:
            return None
        rorc = premium / risk_capital
        multiplier = 365.0 / dte
        result = {
            "risk_capital": risk_capital,
            "risk_capital_per_contract": risk_capital * 100.0,
            "rorc": rorc,
            "multiplier": multiplier,
            "arorc": rorc * multiplier,
        }
        return result if all(math.isfinite(v) for v in result.values()) else None
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def arorc_covered_call(
    cost_basis: float, strike: float, premium: float, dte: float
) -> Optional[Dict[str, float]]:
    """
    ARORC for a covered call. Returns follow the broker convention:
    they divide by the FULL cost basis (the static and if-called
    returns brokers quote), not by the net capital:

        Static Return     = Premium / Cost Basis
        Multiplier        = 365 / DTE
        Static ARORC      = Static Return * Multiplier

    Risk Capital (RC = Cost Basis - Premium) is still computed and
    returned, but it is a display-only figure — the cash effectively
    committed once the premium comes back — and is NOT the
    denominator of any return here.

    "Static" is the outcome if the shares are not called away: the
    premium is the whole profit. If the call is exercised, the profit
    per share also includes the gain from cost basis up to the strike:

        If-Called Profit = (Strike - Cost Basis) + Premium
        If-Called Return = If-Called Profit / Cost Basis
        If-Called ARORC  = If-Called Return * Multiplier

    The downside cushion is the premium as a fraction of cost basis —
    how far the shares can fall before the position is under water.

    The strike carries no ordering constraint beyond being positive:
    a strike below cost basis is a legitimate (if defensive) call to
    sell, and its if-called return simply comes out negative.

    Returns None on bad input: non-numeric/bool, cost_basis <= 0,
    strike <= 0, premium < 0, DTE <= 0, or premium >= cost_basis
    (no risk capital left to earn a return on). A zero premium is a
    valid (if pointless) call to sell and returns a 0% static return,
    matching the put modes' zero-premium handling.
    """
    if any(isinstance(v, bool) for v in (cost_basis, strike, premium, dte)):
        return None
    try:
        cost_basis = float(cost_basis)
        strike = float(strike)
        premium = float(premium)
        dte = float(dte)
        if not all(math.isfinite(v) for v in (cost_basis, strike, premium, dte)):
            return None
        if cost_basis <= 0 or strike <= 0 or premium < 0 or dte <= 0:
            return None
        risk_capital = cost_basis - premium
        if risk_capital <= 0:
            return None
        static_return = premium / cost_basis
        multiplier = 365.0 / dte
        if_called_profit = (strike - cost_basis) + premium
        if_called_return = if_called_profit / cost_basis
        result = {
            "risk_capital": risk_capital,
            "risk_capital_per_contract": risk_capital * 100.0,
            "rorc": static_return,
            "static_rorc": static_return,
            "multiplier": multiplier,
            "arorc": static_return * multiplier,
            "static_arorc": static_return * multiplier,
            "if_called_profit": if_called_profit,
            "if_called_profit_per_share": if_called_profit,
            "if_called_profit_per_contract": if_called_profit * 100.0,
            "if_called_return": if_called_return,
            "if_called_arorc": if_called_return * multiplier,
            "downside_cushion": premium / cost_basis,
            "cushion": premium / cost_basis,
        }
        return result if all(math.isfinite(v) for v in result.values()) else None
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def arorc_put_credit_spread(
    price: float,
    short_strike: float,
    long_strike: float,
    premium_collected: float,
    premium_paid: float,
    dte: float,
) -> Optional[Dict[str, float]]:
    """
    ARORC for a put credit spread — the core block of Sheet2 of the
    user's ARORC_Calculator.xlsx, formula-for-formula:

        % OTM        = 1 - Short Strike / Price         (B14 = 1 - B13/B4)
        Width        = Short Strike - Long Strike       (B17 = B13 - B16)
        Credit       = Premium Collected - Premium Paid (B20 = B18 - B19)
        Risk Capital = Width - Credit                   (B21 = B17 - B20)
        Return on RC = Credit / RC                      (B22 = B20 / B21)
        Multiplier   = 365 / DTE                        (B23 = 365 / B7)
        ARORC        = Return on RC * Multiplier        (B24 = B22 * B23)

    RC is the max loss per share (the spread can only lose the width
    minus the credit kept). Sheet2's strike-picker (floors/sticker),
    probability/delta, adjusted % OTM and Kelly rows are unfinished
    WIP in the workbook and deliberately not implemented here.

    Returns None on bad input: non-numeric/bool, price <= 0,
    long_strike <= 0, short_strike <= long_strike (no width),
    premiums < 0, DTE <= 0, credit < 0 (a debit spread is not a
    credit spread — its max loss is the debit paid, not width minus
    a negative credit), credit >= width, or RC <= 0.
    """
    values = (price, short_strike, long_strike,
              premium_collected, premium_paid, dte)
    if any(isinstance(v, bool) for v in values):
        return None
    try:
        price, short_strike, long_strike, premium_collected, premium_paid, dte = (
            float(v) for v in values
        )
        if not all(math.isfinite(v) for v in (
                price, short_strike, long_strike,
                premium_collected, premium_paid, dte)):
            return None
        if price <= 0 or long_strike <= 0 or short_strike <= long_strike:
            return None
        if premium_collected < 0 or premium_paid < 0 or dte <= 0:
            return None
        width = short_strike - long_strike
        credit = premium_collected - premium_paid
        risk_capital = width - credit
        if credit < 0 or credit >= width or risk_capital <= 0:
            return None
        return_on_rc = credit / risk_capital
        multiplier = 365.0 / dte
        result = {
            "credit": credit,
            "credit_per_contract": credit * 100.0,
            "width": width,
            "risk_capital": risk_capital,
            "risk_capital_per_contract": risk_capital * 100.0,
            "return_on_rc": return_on_rc,
            "multiplier": multiplier,
            "arorc": return_on_rc * multiplier,
            "pct_otm": 1.0 - short_strike / price,
        }
        return result if all(math.isfinite(v) for v in result.values()) else None
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None

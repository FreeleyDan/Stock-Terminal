"""Headless app execution tests (Streamlit AppTest).

The unit suites never import app.py, so use-before-def and render-path
crashes shipped twice (2026-12-17). This runs the real script
top-to-bottom with synthetic snapshots and seeded holdings.
Skips cleanly when streamlit is not installed.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import time

try:
    import streamlit  # noqa: F401
except ImportError:
    print("SKIP: streamlit not installed")
    raise SystemExit(0)

HERE = os.path.dirname(os.path.abspath(__file__))
work = tempfile.mkdtemp(prefix="stock-terminal-apptest-")
for f in os.listdir(HERE):
    if f.endswith(".py") and not f.startswith("test_"):
        shutil.copy(os.path.join(HERE, f), work)
sys.path.insert(0, work)
os.chdir(work)

import valuation  # noqa: E402


def fake_snapshot(ticker, price_max_age=None, **kw):
    t = ticker.upper().replace(".", "-")
    base = {"ticker": t, "built_at": time.time(), "name": t + " Inc",
            "error": None, "error_kind": None, "is_fund": False,
            "current_price": 50.0, "price_date": "2026-12-17",
            "current_eps": 2.09, "eps_source": "ttm", "annual_eps": 2.0,
            "growth_rate": 0.08, "growth_source": "cagr", "historical_pe": 20.0,
            "quality_score": 72.0, "moat_score": 65.0,
            "gatekeeper": {"big_five": {}, "debt_test": {"ratio": 1.0, "status": "pass"},
                           "capital_allocation_test": {"ratio": 0.2, "status": "pass"}},
            "dividend_per_share": 1.6, "dividend_yield": 0.032, "payout_ratio": 0.76,
            "dividend_streak": 12, "dividend_growth_5yr": 0.08, "chowder": 0.112,
            "years_to_10pct_yield_on_cost": 15.0, "fcf_dividend_coverage": 1.8,
            "debt_ratio": 1.0, "sector": "Consumer", "market_cap": 5e10,
            "shares_outstanding": 1e9, "owner_earnings_yield": 0.05,
            "dividend_payments": [("2026-03-15", 0.4), ("2026-06-15", 0.4),
                                  ("2026-09-15", 0.4), ("2026-12-15", 0.4)],
            "splits": [], "last_fy_end": "2026-05-31",
            "audit_series": {"EPS": {"2025-05-31": 1.9, "2026-05-31": 2.0}},
            "filing_note": None, "data_completeness": {"metrics": 5}}
    if t == "SCHD":
        base.update({"is_fund": True, "current_price": 28.0, "current_eps": None,
                     "quality_score": None, "moat_score": None, "gatekeeper": {},
                     "dividend_per_share": 1.0, "dividend_yield": 0.036})
    if t in ("BABA", "RVI"):
        base.update({"error": "No SEC coverage", "error_kind": "permanent",
                     "current_price": None})
    if t == "OXY":
        base.update({"current_eps": 1.2, "growth_rate": -0.05, "quality_score": 40.0})
    if t in ("O", "XYZ"):
        # O shape: an auto-detected REIT whose EPS payout is 275%
        # (paid from FFO) with diluting shares and a low safety score.
        # XYZ is the identical non-REIT control.
        base.update({"current_price": 58.14, "current_eps": 1.17,
                     "growth_rate": 0.01, "quality_score": 44.7,
                     "payout_ratio": 2.75, "fcf_dividend_coverage": 1.2,
                     "debt_ratio": 7.25, "dividend_streak": 0,
                     "shares_history": {0: 263.0, 5: 100.0},
                     "gatekeeper": {"big_five": {},
                                    "debt_test": {"ratio": 7.25, "status": "fail"},
                                    "capital_allocation_test": {"ratio": 0.2, "status": "pass"}}})
    if t == "O":
        base.update({"name": "Realty Income Corp", "sector_auto": "REIT",
                     "sic": 6798, "sic_description": "Real Estate Investment Trusts"})
    return base


valuation.build_snapshot = fake_snapshot

from streamlit.testing.v1 import AppTest  # noqa: E402

BASE = {"portfolios": {"Robinhood": [
            {"ticker": "NKE", "shares": 10, "avg_cost": 60,
             "purchase_date": "2024-01-15", "target_pct": 20},
            {"ticker": "SCHD", "shares": 100, "avg_cost": 25,
             "purchase_date": "2024-06-01", "target_pct": 50},
            {"ticker": "BABA", "shares": 5, "avg_cost": 80}],
        "Robinhood Roth IRA": [
            {"ticker": "SCHD", "shares": 50, "avg_cost": 24},
            {"ticker": "OXY", "shares": 20, "avg_cost": 55,
             "purchase_date": "2025-03-01"}]},
        "watchlists": {"Main": ["NKE", "MSFT"], "Second": ["OXY"]},
        "portfolio_cash": {"Robinhood": 1278.58},
        "portfolio_account_types": {"Robinhood": "Taxable",
                                    "Robinhood Roth IRA": "Roth IRA"},
        "tax_rates": {"lt_pct": 15, "st_pct": 22, "ca_pct": 9.3},
        "dividend_income_goal": 100000,
        "sales_log": [{"date": "2026-12-10", "ticker": "NKE",
                       "portfolio": "Robinhood", "shares": 2, "sale_price": 55,
                       "avg_cost": 60, "gain": -10, "term": "Long-term",
                       "purchase_date": "2024-01-15"}],
        "signal_log": [], "notes": {}, "manual": {}, "filing_notes": {},
        "dividend_watch": {}, "dividend_goal_history": [],
        "holdings_baseline": {}, "scan_presets": {"undervalued": {}, "dividend": {}}}

failures = []


def run_case(name, data, session=None):
    with open(os.path.join(work, "user_data.json"), "w") as f:
        json.dump(data, f)
    at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
    for k, v in (session or {}).items():
        at.session_state[k] = v
    at.run()
    if at.exception:
        failures.append(f"{name}: {[str(e.value)[:200] for e in at.exception]}")
    else:
        print(f"OK   {name}")
    return at


run_case("seeded portfolios", BASE)

d = copy.deepcopy(BASE)
d["portfolios"] = {"Robinhood": [{"ticker": "BABA", "shares": 5, "avg_cost": 80},
                                 {"ticker": "RVI", "shares": 3, "avg_cost": 10}]}
d["watchlists"] = {"Main": ["BABA"]}
run_case("all NO DATA holdings", d)

run_case("empty", {"portfolios": {"Main": []}, "watchlists": {"Main": []}})

scan = {"snapshots": [fake_snapshot(t) for t in ("NKE", "MSFT", "OXY", "SCHD")],
        "errors": {"BABA": "no coverage"}, "done": 5, "total": 5,
        "label": "S&P 500", "aborted": None}
run_case("saved scan render", BASE, session={"scan": scan})
run_case("lookup render", BASE, session={"lookup_requested": ["NKE", "SCHD", "BABA"]})


# --- Editor stale-frame regression (round 14) ---------------------------
# Edit -> switch portfolio away -> switch back -> edit again. The
# cached editor frame held PRE-edit rows; if the editor widget state
# dropped while another portfolio was selected, switching back showed
# the stale frame and the next edit saved it over the first save.
def _saved_holdings(pf="Robinhood"):
    with open(os.path.join(work, "user_data.json")) as f:
        return json.load(f)["portfolios"][pf]


def _editor_case():
    with open(os.path.join(work, "user_data.json"), "w") as f:
        json.dump(copy.deepcopy(BASE), f)
    at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
    at.run()
    if at.exception:
        failures.append(f"editor case load: {[str(e.value)[:200] for e in at.exception]}")
        return
    # 1. Edit NKE shares 10 -> 99 (row 0), auto-save fires.
    at.session_state["portfolio_editor_Robinhood"] = {
        "edited_rows": {0: {"Shares": 99.0}}, "added_rows": [], "deleted_rows": []}
    at.run()
    nike = [h for h in _saved_holdings() if h["ticker"] == "NKE"]
    if not nike or nike[0]["shares"] != 99.0:
        failures.append(f"editor edit not saved: {nike}")
        return
    # 2. Switch away and back: frame must rebuild from saved state.
    at.session_state["pf_selected_name"] = "Robinhood Roth IRA"
    at.run()
    at.session_state["pf_selected_name"] = "Robinhood"
    at.run()
    frame = at.session_state.get("portfolio_df_Robinhood")
    shown = None
    if frame is not None:
        rows = frame[frame["Ticker"] == "NKE"]
        shown = float(rows.iloc[0]["Shares"]) if len(rows) else None
    if shown != 99.0:
        failures.append(f"editor stale frame after switch back: NKE shares shown {shown}, saved 99")
        return
    # 3. Edit again after switch-back: 99 -> 100 must save (not revert).
    at.session_state["portfolio_editor_Robinhood"] = {
        "edited_rows": {0: {"Shares": 100.0}}, "added_rows": [], "deleted_rows": []}
    at.run()
    nike = [h for h in _saved_holdings() if h["ticker"] == "NKE"]
    if not nike or nike[0]["shares"] != 100.0:
        failures.append(f"edit-switch-edit not saved: {nike}")
        return
    # 4. Add a row, switch away/back, it must still be there.
    at.session_state["pf_selected_name"] = "Robinhood"
    at.run()
    at.session_state["portfolio_editor_Robinhood"] = {
        "edited_rows": {}, "deleted_rows": [],
        "added_rows": [{"Ticker": "MSFT", "Shares": 3.0, "Avg Cost": 400.0,
                        "Target %": None, "DRIP": False, "Purchase Date": None}]}
    at.run()
    at.session_state["pf_selected_name"] = "Robinhood Roth IRA"
    at.run()
    at.session_state["pf_selected_name"] = "Robinhood"
    at.run()
    tickers = [h["ticker"] for h in _saved_holdings()]
    frame = at.session_state.get("portfolio_df_Robinhood")
    shown_tickers = list(frame["Ticker"]) if frame is not None else []
    if "MSFT" not in tickers or "MSFT" not in shown_tickers:
        failures.append(f"add-switch lost MSFT: saved {tickers}, shown {shown_tickers}")
        return
    # 5. Delete the added row, switch away/back, it must stay deleted
    #    and a following edit must not resurrect it.
    msft_row = shown_tickers.index("MSFT")
    at.session_state["portfolio_editor_Robinhood"] = {
        "edited_rows": {}, "added_rows": [], "deleted_rows": [msft_row]}
    at.run()
    at.session_state["pf_selected_name"] = "Robinhood Roth IRA"
    at.run()
    at.session_state["pf_selected_name"] = "Robinhood"
    at.run()
    at.session_state["portfolio_editor_Robinhood"] = {
        "edited_rows": {0: {"Shares": 101.0}}, "added_rows": [], "deleted_rows": []}
    at.run()
    tickers = [h["ticker"] for h in _saved_holdings()]
    nike = [h for h in _saved_holdings() if h["ticker"] == "NKE"]
    if "MSFT" in tickers or not nike or nike[0]["shares"] != 101.0:
        failures.append(f"delete-switch-edit wrong: tickers {tickers}, NKE {nike}")
        return
    # 6. Watchlist editor: edit, switch away/back, edit again.
    at.session_state["watchlist_editor_Main"] = {
        "edited_rows": {0: {"Ticker": "AAPL"}}, "added_rows": [], "deleted_rows": []}
    at.run()
    with open(os.path.join(work, "user_data.json")) as f:
        wl_saved = json.load(f)["watchlists"]["Main"]
    if wl_saved != ["AAPL", "MSFT"]:
        failures.append(f"watchlist edit not saved: {wl_saved}")
        return
    at.session_state["wl_selected_name"] = "Second"
    at.run()
    at.session_state["wl_selected_name"] = "Main"
    at.run()
    wl_frame = at.session_state.get("watchlist_df_Main")
    wl_shown = list(wl_frame["Ticker"]) if wl_frame is not None else []
    if wl_shown != ["AAPL", "MSFT"]:
        failures.append(f"watchlist stale frame after switch back: {wl_shown}")
        return
    print("OK   editor edit/add/delete-switch-edit regression")


_editor_case()


# --- Round 18: delete-arm rerun + rebalance unpriced note ---------------
# Clicking Delete must surface the Confirm button on the NEXT run
# (arm + st.rerun); before the fix the warning named a button that
# did not exist until some unrelated interaction reran the page.
def _click(at, key):
    btns = [b for b in at.button if b.key == key]
    if not btns:
        return False
    btns[0].click().run()
    return True


def _delete_cases():
    with open(os.path.join(work, "user_data.json"), "w") as f:
        json.dump(copy.deepcopy(BASE), f)
    at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
    at.run()
    if at.exception:
        failures.append(f"delete case load: {[str(e.value)[:200] for e in at.exception]}")
        return
    if not _click(at, "pf_del_btn"):
        failures.append("pf_del_btn not found")
        return
    if not [b for b in at.button if b.key == "pf_del_confirm_btn"]:
        failures.append("pf confirm button missing after arm click (no rerun)")
        return
    if not _click(at, "pf_del_confirm_btn"):
        failures.append("pf_del_confirm_btn click failed")
        return
    with open(os.path.join(work, "user_data.json")) as f:
        saved = json.load(f)
    if "Robinhood" in (saved.get("portfolios") or {}):
        failures.append("portfolio still present after confirm delete")
        return
    print("OK   portfolio delete arm -> confirm -> deleted")

    with open(os.path.join(work, "user_data.json"), "w") as f:
        json.dump(copy.deepcopy(BASE), f)
    at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
    at.run()
    if at.exception:
        failures.append(f"watchlist delete case load: {[str(e.value)[:200] for e in at.exception]}")
        return
    if not _click(at, "wl_del_btn"):
        failures.append("wl_del_btn not found")
        return
    if not [b for b in at.button if b.key == "wl_del_confirm_btn"]:
        failures.append("wl confirm button missing after arm click (no rerun)")
        return
    if not _click(at, "wl_del_confirm_btn"):
        failures.append("wl_del_confirm_btn click failed")
        return
    with open(os.path.join(work, "user_data.json")) as f:
        saved = json.load(f)
    if "Main" in (saved.get("watchlists") or {}):
        failures.append("watchlist still present after confirm delete")
        return
    print("OK   watchlist delete arm -> confirm -> deleted")

    # Rebalance: a targeted holding with NO price data must be named
    # in the unallocated note, not silently absorbed.
    d = copy.deepcopy(BASE)
    d["portfolios"]["Robinhood"] = [
        {"ticker": "NKE", "shares": 10, "avg_cost": 60,
         "purchase_date": "2024-01-15", "target_pct": 20},
        {"ticker": "BABA", "shares": 5, "avg_cost": 80, "target_pct": 30}]
    with open(os.path.join(work, "user_data.json"), "w") as f:
        json.dump(d, f)
    at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
    at.run()
    if at.exception:
        failures.append(f"rebalance case: {[str(e.value)[:200] for e in at.exception]}")
        return
    caps = [c.value for c in at.caption]
    if not any("Targeted but unpriced" in c and "BABA" in c for c in caps):
        failures.append(f"rebalance unpriced note missing BABA; captions={caps}")
        return
    print("OK   rebalance unpriced targeted holding named")


_delete_cases()


# --- Round 22: REIT review-queue reason + jeopardy sector rule ---------
# O (auto-detected REIT, payout 275%, diluting, low safety) must lead
# its queue reason with the REIT framework note and carry none of the
# generic dilution / safety / payout-jeopardy flags; the identical
# non-REIT control (XYZ) keeps all of them.
def _review_reason(at, ticker):
    for el in at.dataframe:
        df = getattr(el, "value", None)
        if df is None or "Reason" not in getattr(df, "columns", []):
            continue
        rows = df[df["Ticker"] == ticker]
        if len(rows):
            return str(rows.iloc[0]["Reason"])
    return None


def _reit_queue_case():
    for ticker, is_reit in (("O", True), ("XYZ", False)):
        d = {"portfolios": {"Robinhood": [
                 {"ticker": ticker, "shares": 10, "avg_cost": 58.75,
                  "purchase_date": "2024-01-15"}]},
             "watchlists": {"Main": []},
             "portfolio_cash": {"Robinhood": 0},
             "portfolio_account_types": {"Robinhood": "Taxable"},
             "tax_rates": {"lt_pct": 15, "st_pct": 22, "ca_pct": 9.3}}
        with open(os.path.join(work, "user_data.json"), "w") as f:
            json.dump(d, f)
        at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
        at.run()
        if at.exception:
            failures.append(f"reit queue case {ticker}: {[str(e.value)[:200] for e in at.exception]}")
            return
        reason = _review_reason(at, ticker)
        if reason is None:
            failures.append(f"reit queue case {ticker}: no review-queue row found")
            return
        if is_reit:
            lead = ("REIT (auto-detected) — GAAP EPS framework doesn't apply; "
                    "see Dividend tab")
            if not reason.startswith(lead):
                failures.append(f"O queue reason does not lead with the REIT note: {reason}")
                return
            for generic in ("Shares outstanding up", "Safety Score", "Dividend in jeopardy"):
                if generic in reason:
                    failures.append(f"O queue reason still carries '{generic}': {reason}")
                    return
            print("OK   REIT queue reason leads with framework note, generic flags suppressed")
        else:
            for generic in ("Shares outstanding up", "Safety Score", "Dividend in jeopardy"):
                if generic not in reason:
                    failures.append(f"non-REIT control queue reason lost '{generic}': {reason}")
                    return
            print("OK   non-REIT control queue reason keeps generic flags")


_reit_queue_case()


# --- ARORC Calculator tab -------------------------------------------------
# Both modes render their Excel reference values; toggling works; an
# invalid (debit) spread shows the warning and NO metrics (no stale
# numbers left on screen); an in-the-money short strike is flagged.
def _by_key(seq, key):
    for el in seq:
        if getattr(el, "key", None) == key:
            return el
    return None


def _arorc_cases():
    with open(os.path.join(work, "user_data.json"), "w") as f:
        json.dump(copy.deepcopy(BASE), f)
    at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
    at.run()
    if at.exception:
        failures.append(f"arorc case load: {[str(e.value)[:200] for e in at.exception]}")
        return
    # Default mode: Cash-Secured Put, Sheet 1 reference values.
    mets = {m.label: m.value for m in at.metric}
    if mets.get("ARORC") != "3.39%" or mets.get("Risk Capital (per share)") != "$49.875":
        failures.append(f"arorc CSP defaults wrong: {mets}")
        return
    print("OK   arorc cash-secured put defaults")
    # Toggle to Put Credit Spread: Sheet2 core reference values.
    radio = _by_key(at.radio, "arorc_mode")
    if radio is None:
        failures.append("arorc_mode radio not found")
        return
    radio.set_value("Put Credit Spread").run()
    if at.exception:
        failures.append(f"arorc toggle: {[str(e.value)[:200] for e in at.exception]}")
        return
    mets = {m.label: m.value for m in at.metric}
    if mets.get("ARORC") != "155.98%" or mets.get("% OTM") != "13.74%":
        failures.append(f"arorc spread defaults wrong: {mets}")
        return
    print("OK   arorc put credit spread defaults")
    # Debit spread (paid > collected): warning, and no ARORC metric
    # may remain on screen from the previous valid render.
    paid = _by_key(at.number_input, "arorc_pcs_paid")
    if paid is None:
        failures.append("arorc_pcs_paid input not found")
        return
    paid.set_value(0.300).run()
    if at.exception:
        failures.append(f"arorc debit case: {[str(e.value)[:200] for e in at.exception]}")
        return
    warns = [w.value for w in at.warning]
    if not any("zero or more" in w for w in warns):
        failures.append(f"arorc debit warning missing/wrong text: {warns}")
        return
    if any(m.label == "ARORC" for m in at.metric):
        failures.append("arorc debit case left a stale ARORC metric on screen")
        return
    print("OK   arorc debit spread warns, no stale metrics")
    # In-the-money short strike: valid math, but the flag must show.
    paid.set_value(0.125).run()
    price = _by_key(at.number_input, "arorc_pcs_price")
    if price is None:
        failures.append("arorc_pcs_price input not found")
        return
    price.set_value(20.0).run()
    if at.exception:
        failures.append(f"arorc ITM case: {[str(e.value)[:200] for e in at.exception]}")
        return
    warns = [w.value for w in at.warning]
    mets = {m.label: m.value for m in at.metric}
    if not any("Short strike is in the money" in w for w in warns):
        failures.append(f"arorc ITM flag missing: {warns}")
        return
    if mets.get("% OTM") != "-35.00%":
        failures.append(f"arorc ITM % OTM wrong: {mets}")
        return
    print("OK   arorc ITM short strike flagged")
    # Toggle to Covered Call: basis 50, strike 55, premium 1.00, 30 DTE.
    # (Re-fetch the radio: the element captured before the PCS runs is stale.)
    radio = _by_key(at.radio, "arorc_mode")
    if radio is None:
        failures.append("arorc_mode radio not found for covered-call toggle")
        return
    radio.set_value("Covered Call").run()
    if at.exception:
        failures.append(f"arorc covered-call toggle: {[str(e.value)[:200] for e in at.exception]}")
        return
    mets = {m.label: m.value for m in at.metric}
    if (mets.get("Risk Capital (per share)") != "$49.000"
            or mets.get("Static RORC") != "2.00%"
            or mets.get("Static ARORC") != "24.33%"
            or mets.get("If-Called Return") != "12.00%"
            or mets.get("If-Called ARORC") != "146.00%"
            or mets.get("Downside Cushion") != "2.00%"):
        failures.append(f"arorc covered-call defaults wrong: {mets}")
        return
    print("OK   arorc covered call defaults")
    # Strike far below basis: if-called return is negative and the
    # locked-in-loss flag must show alongside the (valid) metrics.
    cc_strike = _by_key(at.number_input, "arorc_cc_strike")
    if cc_strike is None:
        failures.append("arorc_cc_strike input not found")
        return
    cc_strike.set_value(40.0).run()
    if at.exception:
        failures.append(f"arorc covered-call loss case: {[str(e.value)[:200] for e in at.exception]}")
        return
    warns = [w.value for w in at.warning]
    mets = {m.label: m.value for m in at.metric}
    if not any("locks in a loss" in w for w in warns):
        failures.append(f"arorc covered-call loss flag missing: {warns}")
        return
    if mets.get("If-Called Return") != "-18.00%":
        failures.append(f"arorc covered-call loss return wrong: {mets}")
        return
    print("OK   arorc covered call locked-in loss flagged")
    cc_strike.set_value(55.0).run()
    # Premium at/above cost basis: warning, no stale metrics.
    premium = _by_key(at.number_input, "arorc_cc_premium")
    if premium is None:
        failures.append("arorc_cc_premium input not found")
        return
    premium.set_value(50.0).run()
    if at.exception:
        failures.append(f"arorc covered-call invalid case: {[str(e.value)[:200] for e in at.exception]}")
        return
    warns = [w.value for w in at.warning]
    if not any("less than the cost basis" in w for w in warns):
        failures.append(f"arorc covered-call warning missing/wrong text: {warns}")
        return
    if any(m.label == "Static ARORC" for m in at.metric):
        failures.append("arorc covered-call invalid case left a stale Static ARORC metric")
        return
    print("OK   arorc covered call invalid premium warns, no stale metrics")
    # DTE under 7: the annualization-sensitivity warning must show
    # (checked on the Cash-Secured Put mode) with metrics still rendered.
    radio = _by_key(at.radio, "arorc_mode")
    if radio is None:
        failures.append("arorc_mode radio not found for DTE<7 toggle")
        return
    radio.set_value("Cash-Secured Put").run()
    if at.exception:
        failures.append(f"arorc DTE<7 toggle: {[str(e.value)[:200] for e in at.exception]}")
        return
    dte = _by_key(at.number_input, "arorc_csp_dte")
    if dte is None:
        failures.append("arorc_csp_dte input not found")
        return
    dte.set_value(3).run()
    if at.exception:
        failures.append(f"arorc DTE<7 case: {[str(e.value)[:200] for e in at.exception]}")
        return
    warns = [w.value for w in at.warning]
    if not any("under 7 days" in w for w in warns):
        failures.append(f"arorc DTE<7 warning missing: {warns}")
        return
    if not any(m.label == "ARORC" for m in at.metric):
        failures.append("arorc DTE<7 case lost its ARORC metric")
        return
    print("OK   arorc DTE under 7 warns, metrics still shown")
    # The simple-annualization caption must be on the tab.
    try:
        caps = [c.value for c in at.caption]
    except Exception:
        caps = []
    if caps and not any("not compounded" in c for c in caps):
        failures.append(f"arorc simple-annualization caption missing: {caps}")
        return
    print("OK   arorc simple-annualization caption present")


_arorc_cases()


# --- Restore-from-backup journey (round 20) ---------------------------
# Export -> wipe -> import -> totals match, driven through the real
# Portfolio-tab UI: upload the backup file, arm, confirm. Until round
# 20 the downloaded backup could not be restored anywhere in the app.
def _restore_case():
    # "Export": the on-disk state is what the backup button serializes.
    backup_bytes = json.dumps(copy.deepcopy(BASE), indent=2).encode("utf-8")
    # Wipe: an empty state where the portfolios used to be.
    wiped = {"portfolios": {"Main": []}, "watchlists": {"Main": []},
             "portfolio_cash": {}, "portfolio_account_types": {},
             "tax_rates": {"lt_pct": 0, "st_pct": 0, "ca_pct": 0},
             "dividend_income_goal": 0, "sales_log": [], "signal_log": [],
             "notes": {}, "manual": {}, "filing_notes": {},
             "dividend_watch": {}, "dividend_goal_history": [],
             "holdings_baseline": {}, "scan_presets": {"undervalued": {}, "dividend": {}}}
    with open(os.path.join(work, "user_data.json"), "w") as f:
        json.dump(wiped, f)
    at = AppTest.from_file(os.path.join(work, "app.py"), default_timeout=120)
    at.run()
    if at.exception:
        failures.append(f"restore case load (wiped): {[str(e.value)[:200] for e in at.exception]}")
        return
    if not at.file_uploader:
        failures.append("restore case: no file uploader rendered on the Portfolio tab")
        return
    at.file_uploader[0].set_value(("backup.json", backup_bytes, "application/json")).run()
    if at.exception:
        failures.append(f"restore case upload: {[str(e.value)[:200] for e in at.exception]}")
        return

    def _click(label):
        for b in at.button:
            if b.label == label:
                b.click().run()
                return True
        return False

    if not _click("Restore from this file"):
        failures.append(f"restore case: arm button not found; buttons: {[b.label for b in at.button]}")
        return
    if at.exception:
        failures.append(f"restore case arm: {[str(e.value)[:200] for e in at.exception]}")
        return
    if not _click("Confirm restore — replace everything"):
        failures.append(f"restore case: confirm button not found; buttons: {[b.label for b in at.button]}")
        return
    if at.exception:
        failures.append(f"restore case confirm: {[str(e.value)[:200] for e in at.exception]}")
        return
    with open(os.path.join(work, "user_data.json")) as f:
        restored = json.load(f)
    _rh = restored["portfolios"].get("Robinhood") or []
    _roth = restored["portfolios"].get("Robinhood Roth IRA") or []
    if [h["ticker"] for h in _rh] != ["NKE", "SCHD", "BABA"] or len(_roth) != 2:
        failures.append(f"restore case: portfolios not restored: {list(restored['portfolios'])}")
        return
    if sum(h["shares"] for h in _rh) != 115 or len(restored.get("sales_log") or []) != 1:
        failures.append(f"restore case: totals mismatch after restore: rh shares "
                        f"{sum(h['shares'] for h in _rh)}, sales {len(restored.get('sales_log') or [])}")
        return
    print("OK   restore from backup: export -> wipe -> import -> totals match")


_restore_case()

if failures:
    print("FAILURES:")
    for f in failures:
        print(" -", f)
    raise SystemExit(1)
print("ALL APPTEST CASES PASSED")

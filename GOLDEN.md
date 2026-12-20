# GOLDEN.md — Stock-Terminal Oracle Registry

> **Standing rule:** A new or changed calculation does not ship without a registry
> entry in this file. Agent-written tests whose expected values came from the
> implementation's own output are labelled **oracle-free** and do **not** count
> toward confidence. An entry is **reconciled** only when its expected value comes
> from an identifiable external source — a user workbook, an external service, a
> raw SEC filing recomputed by hand, or a broker record — never from running the
> app itself. Existing calculations with no identifiable external oracle are
> entered as oracle-free, honestly, and are not retro-fitted.
>
> Spec source: `~/workspace/overnight-expertise/specs/4-stock-terminal-pipeline.md`,
> step 9. Background: `~/workspace/overnight-expertise/app-building-and-coding.md`
> §1.1 / §5.5 ("the oracle problem").
>
> Compiled: 2026-12-20. **Not a claim that the app is bug-free.** Status counts
> at compilation: **7 reconciled, 9 oracle-free, out of 16 entries** (see the
> summary at the end; Dividend Metrics is reconciled only within the limited
> scope stated in its entry).

## How to read this registry

- **Oracle** — the external source the calculation was checked against, with the
  concrete inputs and expected outputs, copied from the reconciliation record.
- **Last reconciled** — the date of that check in the records, not the date this
  file was compiled.
- **Tolerance** — the precision at which the check held, as recorded. Where no
  tolerance was recorded, this says so instead of inventing one.
- **Status** — `reconciled` or `oracle-free (convention-defined)` /
  `oracle-free (implementation-derived)` / `oracle-free (no external example found)`.

## Summary table

| # | Calculation | Oracle | Last reconciled | Tolerance | Status |
|---|---|---|---|---|---|
| 1 | Sticker / MOS | None found | — | — | oracle-free |
| 2 | Quality | None found for the composite (ROIC component only — see §2) | — | — | oracle-free |
| 3 | Moat | None found | — | — | oracle-free |
| 4 | Big Five | None found | — | — | oracle-free |
| 5 | Debt Test | Raw SEC EDGAR companyfacts, hand-recomputed | 2026-12-18 / 2026-12-19 | Identical to raw SEC at reported precision (see §5) | reconciled |
| 6 | Dividend Safety (Miller / Van Knapp) | None found for the 0–100 score | — | — | oracle-free |
| 7 | Chowder | None found | — | — | oracle-free |
| 8 | DDM | None found | — | — | oracle-free |
| 9 | TTM EPS | Raw SEC EDGAR companyfacts, hand-recomputed | 2026-12-18 / 2026-12-19 | At reported precision (see §9) | reconciled |
| 10 | Dividend metrics (DPS / growth / streak) | Raw SEC EDGAR companyfacts + declared-DPS run-rate, hand-verified | 2026-12-19 | At reported precision, DPS only (see §10) | reconciled — limited scope |
| 11 | ARORC — Cash-Secured Put | User workbook `ARORC_Calculator.xlsx`, sheet `ARORC` | 2026-12-19 | Reproduces Excel exactly (recorded wording) | reconciled |
| 12 | ARORC — Put Credit Spread | User workbook `ARORC_Calculator.xlsx`, sheet `Sheet2` | 2026-12-19 | Reproduces Excel exactly (recorded wording) | reconciled |
| 13 | ARORC — Covered Call | None — broker convention, added 2026-12-19 | — | — | oracle-free (convention-defined) |
| 14 | Tax estimates (term / gain) | None external — AppTest journeys only | — | — | oracle-free (implementation-derived) |
| 15 | Dividend totals | Track Your Dividends (external service) | 2026-12-19 | Gap fully explained, itemised in §15 — not exact equality | reconciled |
| 16 | Sector classification (SIC) | SEC submissions SIC (external source data) | 2026-12-19 | Exact bucket for the verified case (see §16) | reconciled — limited scope |

Supporting reconciliation (not counted as a calculation above): share counts and
cost bases synced from Robinhood on 2026-12-18 matched Robinhood exactly, zero
mismatches — individual cost $13,162.57, Roth cost $35,512.78 at first sync; cash
individual $9,613.75, Roth $2,818.04. This grounds the holdings inputs that the
dividend-total and tax calculations consume; it does not by itself reconcile any
formula above.

---

## 1. Sticker / MOS

- **Definition in code:** `calculations.calculate_sticker_price` /
  `calculate_margin_of_safety` in `calculations.py` (Rule #1: future EPS from
  current EPS and estimated growth, future P/E, discounted at 15% by default;
  MOS = 50% of Sticker). Related: `estimate_growth_rate_from_eps_history`,
  gated median-YoY EPS growth fallback (5% floor, Dec 11, 2026).
- **Oracle:** None found. No published Rule #1 worked example, hand-worked
  filing, or signed-off spreadsheet for a Sticker/MOS value was ever reconciled
  in `~/memory/topics/stock-terminal.md`, in
  `~/workspace/overnight-expertise/`, or in the v9 / push code and tests searched
  on 2026-12-20. `Sheet2` of the ARORC workbook contains a `STICKER` cell
  (70, alongside price 31.3) — it is a manual input to that sheet, not a worked
  Sticker calculation, so it is **not** an oracle for this formula.
- **Status:** **oracle-free.** Note, per standing record: MOS variants do not
  beat SPY — Sticker is valuation discipline only, never a trading system.

## 2. Quality

- **Definition in code:** `signals.quality_score` (with a fallback copy in
  `screener.py`); scored as earned/100 with horizon-evidence weighting;
  includes the debt-free bonus: a genuinely debt-free company shows Debt Test
  PASS 0.00x with +10 Quality (evidence-gated; pushed `bab55eca`, 2026-12-18).
- **Oracle:** None found for the composite score. The only Quality values in
  the records are app outputs observed live (e.g. NKE Quality 24.0 on
  2026-12-17; LULU Quality 58 → 68 on 2026-12-18 when the +10 debt-free bonus
  was applied) — expected values read off the implementation, so they do not
  count as an oracle.
- **Partial component evidence (does not change the status):** one Quality
  input, ROIC, was hand-corrected from raw SEC tags — KO ROIC corrected
  59.9% → 19.9% after lease-inclusive tags (2026-12-18/19). That reconciles
  an input for one ticker, not the Quality composite.
- **Status:** **oracle-free.**

## 3. Moat

- **Definition in code:** Moat Score, separate from Quality, 0–100: ROIC level
  30 + ROIC persistence 25 + gross margin 25 + revenue stability 10 +
  operating-margin stability 10; each part needs ≥3 observations else 0 and
  flagged missing.
- **Oracle:** None found. No external worked example of the composite, and no
  hand-recomputed Moat value for any ticker, appears in the records searched.
- **Status:** **oracle-free.**

## 4. Big Five

- **Definition in code:** Rule #1 Big Five growth test — ROIC, Equity/Share,
  EPS, Sales, Free Cash Flow judged by CAGR over 1/3/5/10-year windows against
  the 10% hurdle (`calculations.calculate_cagr`).
- **Oracle:** None found. Inputs for individual tickers were hand-verified
  from raw SEC companyfacts (e.g. SOFI Sales $3.613B, 2026-12-18/19 — see §5),
  but no external worked example reconciling a Big Five pass count, a CAGR
  value, or the 1-yr cells (e.g. the four failing 1-yr Big Five cells disclosed
  on LULU's card on 2026-12-19) was found in the records searched.
- **Status:** **oracle-free.**

## 5. Debt Test

- **Definition in code:** total debt vs. earnings, expressed as a multiple
  (x); finance-lease debt counts; debt components summed capped by aggregates
  (fixed 2026-12-19, `011eb0b9`).
- **Oracle:** Raw SEC EDGAR companyfacts, hand-recomputed 2026-12-18/19:
  - KO — total debt $43.94B; Debt Test 3.50x, **FAIL**; (ROIC corrected
    59.9% → 19.9% after lease-inclusive tags — see §2.)
  - O — debt $25.03B; 7.25x, **FAIL**.
  - HIMS — convertible debt $972.6M, **FAIL**.
  - SOFI — debt $1.815B; 3.84x, **FAIL**; Sales $3.613B.
  - LULU — debt-free, **PASS 0.0** (drives the Quality change in §2).
- **Last reconciled:** 2026-12-19 — after the debt-sum fix (`011eb0b9`), the
  record states debt figures for KO / O / HIMS / SOFI / LULU were "identical
  before/after vs raw SEC."
- **Tolerance:** Identical at the precision reported above ($0.01B / 0.01x as
  recorded). No tighter tolerance was recorded.
- **Status:** **reconciled.**

## 6. Dividend Safety (Miller / Van Knapp)

- **Definition in code:** Dividend tab criteria — yield, 5-yr growth, payout
  max 65% (Miller <60% non-utilities), FCF coverage, 10-by-10 (years to 10%
  yield-on-cost), jeopardy flag — feeding the app's Dividend Safety Score
  0–100 (80+ Very Safe, 60+ Safe, 40+ Borderline, 20+ Unsafe).
  `screener.dividend_safety_score` states in its own docstring that it is
  "our own score, NOT Simply [Safe Dividends]" — i.e. a house composite built
  from published Miller / Van Knapp thresholds, not a published score.
- **Oracle:** None found. The thresholds are published conventions, but no
  worked example — a ticker whose Safety Score was computed independently
  outside the app and compared — was ever reconciled in the records searched.
  A convention for the inputs is not an oracle for the composite score.
- **Status:** **oracle-free.**

## 7. Chowder

- **Definition in code:** Chowder number = yield + 5-yr dividend growth,
  hurdle 8%+ (part of the dividend metrics in `valuation._dividend_metrics`).
- **Oracle:** None found. No external worked Chowder example for any ticker
  was reconciled in the records searched. (Growth inputs stay on the annual
  series by design — see §10 — but that design choice was not itself checked
  against an external worked example.)
- **Status:** **oracle-free.**

## 8. DDM

- **Definition in code:** `calculations.calculate_ddm_value` — dividend
  discount model value from DPS, growth, and discount rate (15% discount in
  the dividend tab). A 100x percentage bug in DDM was found and fixed in the
  Round-3 sweep (2026-12-18, `dafa9133`).
- **Oracle:** None found. The tests covering DDM in `test_all.py` (e.g. the
  2pp-spread float-slack case) derive their expected values from the
  implementation's own behaviour, and the 100x fix was verified internally.
  No hand-worked or published DDM example was reconciled in the records
  searched.
- **Status:** **oracle-free (implementation-derived tests only).**

## 9. TTM EPS

- **Definition in code:** TTM from SEC facts — annual + YTD − prior-year YTD
  (`data_fetcher._ttm_from_series`); the identity was corrected in Dec 2026
  sweeps to hold every quarter, not only Q1, and verified live at the time
  (NKE TTM EPS $2.09 unchanged).
- **Oracle:** Raw SEC EDGAR companyfacts, hand-recomputed 2026-12-18/19:
  - GOOGL — TTM EPS $19.15 vs annual $10.81, a +77% gap explained by a ~$77B
    one-off Q2 2026 gain; the app flags this gap on the card.
  - (NVDA's card likewise flags a TTM-vs-annual gap, +90%, per the
    2026-12-19 record; no hand-recomputed NVDA TTM EPS figure was recorded,
    so NVDA is not counted as part of this oracle.)
- **Last reconciled:** 2026-12-18 / 2026-12-19.
- **Tolerance:** At reported precision ($0.01 EPS as recorded). No tighter
  tolerance was recorded.
- **Status:** **reconciled** — for the GOOGL case above. General TTM EPS for
  other tickers has no recorded hand-recomputed oracle.

## 10. Dividend metrics (DPS / growth / streak)

- **Definition in code:** `valuation._dividend_metrics`,
  `consecutive_dividend_growth_years`, `_regular_dps_series`; declared-DPS
  run-rate is used for income/yield only, while growth / Chowder / payout stay
  on the annual series (cache v14, 2026-12-19).
- **Oracle:** Raw SEC EDGAR companyfacts plus declared dividends,
  hand-verified 2026-12-18/19:
  - NVDA DPS $1.00 (declared run-rate); PYPL DPS $0.56; GOOGL DPS $0.88;
    O DPS $3.254.
  - VXUS TTM DPS 2.151; VWO TTM DPS 1.498 (pre-December-posting — see §15).
- **Last reconciled:** 2026-12-19.
- **Tolerance:** At reported precision as recorded above.
- **Status:** **reconciled — limited scope.** The reconciliation covers DPS
  values for the named tickers only. **Dividend growth rates and growth
  streaks have no recorded external worked example and are oracle-free within
  this entry**; do not cite this entry as reconciling them.

## 11. ARORC — Cash-Secured Put

- **Definition in code:** `calculations.arorc_cash_secured_put` —
  RC = Strike − Premium; RORC = Premium / RC; ARORC = RORC × 365 / DTE.
- **Oracle:** The user's workbook `~/workspace/user/files/ARORC_Calculator.xlsx`,
  sheet `ARORC`. Formulas read directly from the workbook on 2026-12-20:
  `RC = B6 − B7`, `RORC = B7 / B5`, `Multiplier = 365 / B10`,
  `ARORC = B8 × B9`.
  - Inputs: strike 50, premium 0.125, DTE 27.
  - Expected: RC 49.875; RORC 0.2506%; ARORC 3.388%.
- **Last reconciled:** 2026-12-19 — the ARORC tab was recorded as reproducing
  Excel exactly (pushed `793427d4`, AppTest coverage `86bb61e0`, live-verified).
- **Tolerance:** Exact to rounding at displayed precision, per the recorded
  "reproduce Excel exactly" check.
- **Status:** **reconciled.**
- **Caveat (from the overnight brief):** Excel is the oracle because the
  user's sheet is the spec — if the sheet is wrong, the check enforces it.

## 12. ARORC — Put Credit Spread

- **Definition in code:** `calculations.arorc_put_credit_spread` —
  credit = collected − paid; RC = width − credit; return = credit / RC;
  ARORC = return × 365 / DTE; %OTM = 1 − short strike / price.
- **Oracle:** The same workbook, sheet `Sheet2`. Formulas read directly from
  the workbook on 2026-12-20: `%OTM = 1 − (B13 / B4)`,
  `Credit = B18 − B19`, `RC = B17 − B20`, `Return = B20 / B21`,
  `Multiplier = 365 / B7`, `ARORC = B22 × B23`.
  - Inputs: price 31.3, short strike 27, long strike 26, collected 0.225,
    paid 0.125, DTE 26.
  - Expected: credit 0.10; RC 0.90; return 11.11%; ARORC 155.98%;
    %OTM 13.74%.
- **Last reconciled:** 2026-12-19 (same ARORC tab verification as §11).
- **Tolerance:** Exact to rounding at displayed precision, per the recorded
  "reproduce Excel exactly" check.
- **Status:** **reconciled.**
- **Out of scope:** `Sheet2`'s floor/sticker strike picker, probability/delta,
  and Kelly cells are manual ThinkOrSwim read-offs, not formulas, and were
  deliberately left out of the app — they are not part of this entry.

## 13. ARORC — Covered Call

- **Definition in code:** `calculations.arorc_covered_call` — returns divided
  by full cost basis (broker convention, fixed 2026-12-19, `8f835325`):
  static return = premium / basis; if-called return =
  (strike − basis + premium) / basis; each annualised × 365 / DTE; plus
  downside cushion. Added 2026-12-19 (`39e2d9cf`); strike below basis is
  allowed and shows a negative if-called return.
- **Oracle:** **None.** There is no workbook oracle for this mode — the
  workbook covers only the two modes in §11–§12. The worked values are
  convention-defined, from the broker convention adopted on 2026-12-19:
  - Inputs: basis 50, strike 55, premium 1.00, DTE 30.
  - Values: static 2.00%; static ARORC 24.33%; if-called 12.00%;
    if-called ARORC 146.00%.
- **Status:** **oracle-free (convention-defined).** These values must not be
  cited as externally reconciled.

## 14. Tax estimates (term / gain)

- **Definition in code:** Purchase Date, Tax Term / Days to LT, Est Tax,
  record-a-sale with tax-year summary, wash-sale warnings (Roth repurchase
  permanently disallowed), tax summary excludes Roth sales.
- **Oracle:** None external found. The only verification in the records is
  the recorded-sale arithmetic verified in AppTest journeys on 2026-12-19 —
  e.g. an NKE partial sale with gain −$20.00, long-term. That arithmetic is
  **implementation-derived**: the expected value came from the app's own
  recorded-sale flow, not from a broker 1099, a tax-preparer worksheet, or
  any source outside the implementation.
- **Status:** **oracle-free (implementation-derived),** per the standing rule
  in the header. To upgrade this entry, reconcile a recorded sale against a
  broker realised-gain record for the same sale.

## 15. Dividend totals

- **Definition in code:** Portfolio dividend income ($/yr) summed from
  per-holding DPS × shares, using declared-DPS run-rate for income (see §10).
- **Oracle:** Track Your Dividends (trackyourdividends.com), an external
  service, synced manually to match Robinhood exactly on 2026-12-18:
  TYD per-account at sync — Robinhood $52/yr, Roth $1,200/yr; TYD total
  $1,252/yr.
- **Reconciliation (2026-12-19):** the user flagged TYD $1,252/yr against a
  lower app figure; after the fund-fallback / declared-DPS fix the app showed
  **$1,212.88/yr**. The remaining gap to $1,252/yr was **fully explained**,
  itemised as:
  - TYD includes an XYLG one-off special dividend: **+$8.56**;
  - VWO December distribution not yet posted at reconciliation time:
    **~$19** (timing);
  - TTM window differences on SCHD / NVDY: **~$4**.
  RVI is $0 income on both sides.
- **Later live figure (not a separate reconciliation):** on 2026-12-19 after
  the fund-fallback fix, the app showed total portfolio value $59,917.06 and
  dividend income $1,214.66/yr. Holdings and prices had changed, so this is
  recorded as a live observation, not as a new TYD tie-out.
- **Last reconciled:** 2026-12-19.
- **Tolerance:** Not exact equality — reconciliation means every dollar of
  difference is itemised above. Any future gap that is not itemised in this
  form is unreconciled, however small.
- **Status:** **reconciled.** Caution: TYD is a manually synced second copy
  and goes stale on any trade; a reconciliation is valid only as of its date.

## 16. Sector classification (SIC)

- **Definition in code:** `data_fetcher.classify_sector` /
  `get_sector_info` (pushed `bebd2a9c`, live 2026-12-19) — reads the SEC
  submissions SIC: 6798 = REIT; 6799 + REIT name evidence = REIT;
  49xx = Utility. A manual tag is an override only; the effective sector is
  manual else auto, everywhere signals/safety use it.
- **Oracle:** SEC submissions SIC itself (external source data), verified
  live on 2026-12-19 for O: the card showed "REIT (auto-detected — SIC 6798)"
  and O showed REVIEW/UNKNOWN in the Roth portfolio with no manual tag.
- **Last reconciled:** 2026-12-19.
- **Tolerance:** Exact bucket match for the verified case.
- **Status:** **reconciled — limited scope.** Only the O / SIC 6798 case is
  externally verified in the records. The unit checks in `test_all.py` for
  the other SIC branches (6799 with/without name evidence, 4900–4999,
  non-matching SICs, unparsable input) derive their expected values from the
  stated mapping convention, not from verified SEC records for those
  tickers, and do not extend this reconciliation to those branches.

---

## Evidence gaps found while compiling (2026-12-20)

1. **No published Rule #1 worked example was ever reconciled** for Sticker/MOS,
   Big Five, Quality, or Moat — despite spec step 9 naming "a published Rule #1
   worked example" as the intended oracle for them. Until one is worked by
   hand and entered here, those four entries stay oracle-free.
2. **Dividend Safety and Chowder rest on published thresholds, not worked
   examples.** Miller / Van Knapp thresholds and the 8% Chowder hurdle define
   the formulas; no ticker's score/number was ever computed independently and
   compared.
3. **DDM's only tests are implementation-derived**, including after the
   Round-3 100x fix — the fix is internally verified, externally unreconciled.
4. **Tax estimates have no broker/tax-source oracle.** The NKE −$20.00 LT
   AppTest example is the strongest evidence available and it is
   implementation-derived (§14).
5. **Dividend growth and streak (§10) and the non-6798 SIC branches (§16)**
   are oracle-free inside otherwise reconciled entries — the limited-scope
   wording in those entries is deliberate.
6. **Tolerances were rarely recorded numerically.** Where the records said
   only "reproduce Excel exactly" or "identical vs raw SEC," this registry
   quotes that wording rather than inventing a numeric tolerance.
7. **GOOGL is the only hand-recomputed TTM EPS oracle (§9).** NVDA's
   TTM-vs-annual gap is flagged in the app (+90%) but no hand-recomputed
   NVDA TTM EPS figure was recorded.

## Maintenance

- On any calculation change: update that calculation's entry in the same
  change — oracle, last-reconciled date, tolerance, status — or mark it
  oracle-free. A change with no registry update does not ship.
- On any new reconciliation: record the external source, the concrete inputs
  and expected outputs, the date, and the tolerance actually observed.
- The count of oracle-free calculations should only move down over time
  (spec step 9 success criterion). Moving an entry from oracle-free to
  reconciled requires naming the external source in the entry itself.

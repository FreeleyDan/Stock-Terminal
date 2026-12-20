# Stock-Terminal Supervised Test Restore Drill — Log

- **Date:** 2026-12-20 (America/Los_Angeles)
- **Drill window (UTC):** 2026-12-20T18:29:54Z → 2026-12-20T18:30:37Z — **elapsed ~43 seconds**
- **Backup used:** `nightly-backups/stock-terminal-backup-2026-12-20.json` (newest nightly backup)
- **Live Sheet:** untouched. The live "Stock Terminal data" spreadsheet (ID `14zpT4Ch-ypS1AhEt3yyZvwVsCZJcly_NQWpcvyBp8xw`) was never written to; all writes went to the scratch spreadsheet below.
- **Scratch spreadsheet:** "Stock Terminal DRILL scratch 2026-12-20"
  - ID: `1pQ3YaM87T_K2e6HTWy1qc81Fu6BV4YxwUhxIsOPqEPk`
  - URL: https://docs.google.com/spreadsheets/d/1pQ3YaM87T_K2e6HTWy1qc81Fu6BV4YxwUhxIsOPqEPk/edit
  - Worksheet `data` holds the backup in the app's exact chunk format: header row `[STOCK-TERMINAL-DATA, saved_at_iso, chunk_count=3]`, then 3 chunks of 40,000 chars of compact JSON in column A (83,725 chars total), written RAW via values update — replicating `storage._sheets_write`.
  - **Note:** a second, empty spreadsheet with the same title was accidentally created seconds later (ID `1LrDajsAGT6YmsvkqkNY7oxb1kzdefh-Ko_XEPQxOzq4`) when the first create call's output was truncated before its ID printed and the command was re-run. It contains no drill data. Both sheets are left in place as evidence; the ID above is the drill sheet.
- **Scratch working dir:** `~/workspace/research/restore-drill-2026-12-20/` (`drill_expected.json`, `drill_restored.json`, `restored_state.json`, `figures.py`, `drill_boot.py`, `values_payload.json`, `values_get_raw.json`)

## Expected vs restored figures

Read-back was reassembled exactly as `storage._sheets_read` does (marker check → chunk count → join → `json.loads`), then passed through `storage._clean_loaded`.

| Portfolio | Holdings (exp / restored) | Total shares (exp / restored) | Cost basis $ (exp / restored) | Cash $ (exp / restored) |
|---|---|---|---|---|
| Robinhood | 9 / 9 | 46.342479 / 46.342479 | 4,517.19 / 4,517.19 | 9,613.75 / 9,613.75 |
| Robinhood Roth IRA | 20 / 20 | 711.551919 / 711.551919 | 33,019.58 / 33,019.58 | 2,818.04 / 2,818.04 |
| Penny Per Day | 0 / 0 | 0 / 0 | 0.00 / 0.00 | 0.00 / 0.00 |
| **Grand total** | **29 / 29** | **757.894398 / 757.894398** | **37,536.77 / 37,536.77** | **12,431.79 / 12,431.79** |

## Discrepancies

**None.** Every figure matches. Stronger check: the reassembled JSON is deep-equal to the backup file, and the state after `storage._clean_loaded` is also deep-equal to the backup file.

## Boot leg

- Copied the v9 app `.py` files (non-test) to a temp dir, wrote the restored state as `user_data.json` there, stubbed `valuation.build_snapshot` with the `fake_snapshot` pattern from `test_apptest.py`, and ran `AppTest.from_file` on `app.py` (venv streamlit 1.68.0).
- **Result: BOOT OK** — `app.py` ran top-to-bottom with no exception (only pre-existing `use_container_width` deprecation warnings).
- **Caveat (service-account credentials):** no GCP service-account JSON exists locally — it lives only in Streamlit Cloud secrets — so `storage`'s Sheets path cannot engage locally. The boot leg therefore exercised the app's local-file path (`user_data.json`) with the restored state, not a live Sheets read by the app itself. The Sheets round-trip itself was verified separately above via the Google Workspace CLI (write to scratch → read back → reassemble with the app's own `_sheets_read` logic).

## Standing note — 2026-12-16 gap

There is **no nightly JSON backup for 2026-12-16** (the nightly run was recorded as succeeded but produced no file; the backups directory jumps from 2026-12-15 to 2026-12-17). For that night, the in-Sheet `backups` worksheet is the only restore source spanning it.

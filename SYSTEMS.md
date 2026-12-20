# Stock-Terminal — Systems Map

*Written 2026-12-20 (spec 4, step 2). The incident document: if the app, its
data, or its backups are in trouble at 11 PM, start here instead of doing
archaeology. Secret **names** only — never values.*

## The app

| Thing | Value |
|---|---|
| Live app | https://stock-terminal-j5hzh4kqmdsuuumgzecmkq.streamlit.app/ (Streamlit Community Cloud) |
| GitHub repo | `FreeleyDan/Stock-Terminal` (public, branch `main`) |
| App entry point | `business-quality-terminal/app.py` (the Cloud main file must be exactly this path) |
| Local working tree | `~/workspace/research/stock-terminal-v9/` (flat; not a git repo) |
| Push staging | `~/workspace/research/stock-terminal-push/` + NUL-separated paths file `~/workspace/research/stock-terminal-push-paths.txt` (14 paths, must end in NUL) |
| Push tool | `/opt/hatch/bin/github push-files` (snapshot sync; workflow files under `.github/` return **403** through the GitHub App — push those another way or leave staged) |
| Headless test venv | `~/workspace/research/stock-terminal-venv` (streamlit 1.68.0) — run `test_apptest.py` with its python |
| Test suites | `test_all.py`, `test_synthetic.py`, `test_tag_roic.py`, `test_accuracy_displays.py` (unit; never import app.py), `test_apptest.py` (Streamlit AppTest; the only suite that executes app.py) |

## Stores and IDs

| Store | ID / location | Notes |
|---|---|---|
| **Source of truth: Google Sheet "Stock Terminal data"** | Spreadsheet ID `14zpT4Ch-ypS1AhEt3yyZvwVsCZJcly_NQWpcvyBp8xw` | Worksheets: `data` (live state: row 1 = `[STOCK-TERMINAL-DATA, saved_at_iso, chunk_count]`, then 40k-char JSON chunks in column A), `backups` (versioned state backups, keep 72, 15-min hash-gated, SHA-verified), scan worksheet (saved Top-25 scans, keep 3, zlib+base64) |
| Local fallback/cache | `user_data.json` next to the app (Cloud) / in the v9 tree (local) | Sheets engage only for the default data path with credentials configured; local file is the fallback, never the master when Sheets are reachable |
| Nightly backup JSONs (Drive) | Drive root folder (parent id `0AP5GOdaNZfD2Uk9PVA` = My Drive root), files named `stock-terminal-backup-YYYY-MM-DD.json` | Uploaded by the nightly cron; `canDelete`/`canTrash` are true — **not** immutable (Phase 4 3-2-1-1-0 score: the "1 offline/immutable" digit FAILs until a drill takes a copy off Google) |
| Nightly backup JSONs (local VM) | `~/workspace/research/stock-terminal-v9/nightly-backups/` | Same files, MD5-identical to Drive (verified 2026-12-20 for the Dec 20 file: `67a9c676…`). 31 dated files, 2026-11-19 → 2026-12-20, **with one hole: 2026-12-16 (see below)** |
| Verify ledger | `nightly-backups/verify-ledger.jsonl` | One line per `verify_nightly_backup.py` run (added 2026-12-20) |
| GCP project | `stock-terminal-514117` | Service account `stock-terminal@stock-terminal-514117.iam.gserviceaccount.com` (Sheets + Drive APIs; Sheet shared with it as Editor) |
| Robinhood (read/sync source) | Accounts: individual ••••2984, Roth IRA ••••3482, Penny Per Day (agentic) ••••3600 | Sync workspace `~/workspace/research/robinhood-sync/`; a managed "Smart Income" account exists and is **not** synced — leave it alone |

### The Dec 16 gap (permanent record — do not fabricate the file)

`stock-terminal-backup-2026-12-16.json` exists **nowhere**: not in Drive, not
local. The Dec 16, 2026 nightly run was **skipped ("account is out of
tokens") yet recorded as "succeeded"** — the specimen failure this whole
pipeline exists to prevent recurring silently. Nearest nightly restore
points around it: Dec 15 and Dec 17. The only restore source spanning that
night is the in-Sheet `backups` worksheet (63 entries / 41 unique SHA-256s
at the Phase 4 inspection). This gap stays on the record permanently.

## Secrets (names only)

- Streamlit Cloud secrets: `[stock_terminal]` section / `stock_terminal_sheet_id`, and the `[gcp_service_account]` table (the SA JSON above).
- Local env-var equivalents (testing only): `STOCK_TERMINAL_SHEET_ID`, `STOCK_TERMINAL_GCP_SA_JSON`. **No SA JSON exists on this VM** — it lives only in Streamlit secrets; local Sheets-path testing needs it supplied, never copied into the repo or chat.
- NFL pool app (separate app, Jakob-only step, still pending): Streamlit Secrets `PICKS_GITHUB_REPO` / `PICKS_GITHUB_TOKEN` — Muse must not ask for the values.

## Cron inventory (Stock-Terminal-relevant)

| Job id | Schedule (PT) | What it does | Monitored? |
|---|---|---|---|
| `stock-terminal-nightly-drive-backup` | Daily ~03:46 | Runs `nightly_drive_backup.sh` (Sheet → dated JSON, local + Drive), then `verify_nightly_backup.py`; success requires the verifier's VERIFIED, not the run's own status. Silent on success; failures reported to the Stock Terminal side chat | Local layer (see below) |
| `stock-terminal-backup-morning-verify` | Daily ~08:30–08:49 | Dead man's switch (local layer, added 2026-12-20): re-runs the verifier for today's date; a missing/failed/mismatched backup — including a nightly run that never ran — is reported to the Stock Terminal side chat the same morning | — |
| `stock-terminal-filing-notes-weekly` | Weekly Mon ~10:24 | Refreshes filing notes; reports new/updated/failures only | Not yet |

**External dead man's switch: PENDING Jakob's signup.** Spec 4 step 3 calls
for a hosted heartbeat monitor (Healthchecks.io free Hobbyist tier, 20
checks, $0 as read Dec 2026 — re-verify at signup). No account has been
created (Muse does not create accounts in Jakob's name). Until it exists,
the local verifier + morning-verify cron are the only layers, and they
share a failure mode with the jobs they watch (same scheduler) — say so in
any status report. Other consequential jobs (Daily Top 10, card sweeps,
briefings, X post) get checks when the account exists.

## Backup layout (Phase 4, re-verified 2026-12-20)

Four copy sets of the state exist: (1) the live Sheet `data` worksheet,
(2) the Sheet's internal `backups` worksheet (versioned, keep 72),
(3) dated JSONs in Drive, (4) the same dated JSONs on the local VM.
3-2-1-1-0: 3 copies PASS · 2 media PASS (qualified — second "medium" is the
VM disk) · 1 offsite PASS (qualified) · **1 offline/immutable FAIL** ·
**0 errors FAIL until the first restore drill passes** (drill log:
`DRILL-LOG.md`; restorability before a drill is *unknown*, never "fine").

## Restore procedure

1. **In-app (preferred):** Portfolio tab → "Restore from a backup file
   (JSON)" → upload a nightly JSON → preview (portfolios / holdings /
   sales counts) → two-step confirm. Restores save to Sheets like any
   other save. (Added Dec 19, 2026.)
2. **Automatic:** if the live Sheet and local file both come up
   empty/wiped, `load_user_data` restores the newest non-partial backup
   from the `backups` worksheet (within 7 days) on next load.
3. **Scratch drill / manual verification:** the Dec 20, 2026 drill
   procedure in `DRILL-LOG.md` — create a scratch spreadsheet, write the
   backup in the app's chunk format, read back, reassemble, compare
   counts/totals. Never practise on the live Sheet.
4. After any restore: verify Dashboard totals (total value, dividend
   income/yr, per-portfolio holdings counts) against the backup's
   recorded figures before telling Jakob it worked.

## Deploy checklist (every push, no exceptions)

1. **Warn Jakob to download a full backup (JSON) from the app BEFORE any
   reboot.** No reboot advice without it.
2. All five suites green locally, including AppTest
   (`test_apptest.py` with the venv python) — the unit suites never
   import app.py.
3. Deploy rule (AGENTS.md, three Nov 5, 2026 incidents): never
   bare-import a newly added cross-module name at app.py top level —
   try/except ImportError with an identical local fallback; guard
   extended-signature call sites (try new call, TypeError → old call).
   Verify with a stale-module simulation before pushing.
4. Copy all 14 paths v9 → staging, push with `github push-files`,
   verify the new head SHA.
5. After deploy: live-check the Dashboard (no error banner; totals sane)
   and say plainly which tabs were *not* opened. Refresh once after
   deploys.

## Open items this document tracks

- Healthchecks.io signup (Jakob) → then wire ping-on-verified-success
  (`job && ping`, `/start` + `/fail` pings, graces from observed lateness)
  for the jobs in spec 4 step 3, with a controlled missed-run test each.
- Quarterly restore drill (first: `DRILL-LOG.md`, 2026-12-20) + one
  backup copy taken off Google at drill time (Jakob's medium choice).
- CI gate: `.github/workflows/tests.yml` built locally in staging
  2026-12-20; **not yet live** — GitHub App pushes 403 on workflow files.
- Tier 3 storage migration (source of truth off Sheets) is a **separate
  tracked item**, not part of this pipeline: one more wipe-class incident
  moves it to #1 immediately.

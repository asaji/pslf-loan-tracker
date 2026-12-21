# AI Agent Operating Instructions (`AGENTS.md`)

This repository is an **audit-grade, AI-managed record system** for federal student loans (such as those serviced by **MOHELA** and tracked via **studentaid.gov / FSA / NSLDS**), with primary focus on **PSLF payment count reconciliation, billing/payment integrity, and dispute evidence preservation**.

Follow these rules strictly in every session.

---

## 1. Non-Negotiable Integrity & Privacy Rules

1. **Never delete, overwrite, or modify archived source files** under `borrowers/<borrower>/archive/{fsa,mohela,nslds,employment_pslf,payments_bank,disputes,other}/`, and **never mix records across borrowers**.
2. **Never push a populated personal vault to a remote Git repository** (especially any public remote). Once `./loanctl init` has been run, a local-only Git `pre-push` hook protects your local audit repo from accidental pushes.
3. **Never fabricate or guess dates, dollar amounts, loan IDs, payment counts, or reference numbers.** Every claim entered into `borrowers/<borrower>/data/*.csv` must cite one or more `doc_id`s from that borrower's `data/document_manifest.csv`. If a figure is illegible or ambiguous, leave it blank or mark `needs_review` in `notes` and ask the user.
4. **Never write virtual environments, caches, or bytecode inside cloud-synced folders.** Always invoke commands through `./loanctl` (which sets `PYTHONDONTWRITEBYTECODE=1`) and keep temporary/lock files in `/tmp` or `~/.local/share/student-loan-records/`.
5. **Preserve chronological truth.** Do not overwrite historical discrepancy notes when FSA or a servicer later changes a number; record the new state with `last_checked_date` and keep the prior observation documented in `notes` or a new snapshot.

---

## 2. Standard Intake Workflow (New Monthly Downloads)

Each borrower has an isolated vault under `borrowers/<borrower>/` (create vaults with `./loanctl init --name <name>` or `./loanctl add-borrower <name>`). Always pass `-b <borrower>` for mutating commands.

Each vault's `borrower.json` records the borrower's name exactly as printed on `MyStudentData.txt` (set it with `./loanctl set-identity -b <borrower> --first ... --last ...`; never guess it — ask the user). Ingest then **blocks** an NSLDS export whose student name doesn't match, and always **blocks** a file whose identical copy is already archived for another borrower. Blocked files stay in the inbox and `ingest` exits 1. Do not re-run with `--allow-identity-mismatch` or `--allow-shared` unless the user confirms the file belongs in this vault (e.g., a genuinely joint document).

When the user drops new PDFs, screenshots, or `MyStudentData.txt` into `borrowers/<borrower>/00_inbox/new/`:

1. Run `./loanctl scan -b <borrower> --inbox new` to preview files and check for duplicates.
2. Run `./loanctl ingest -b <borrower> --inbox new` to hash, deduplicate, extract text/OCR, archive, and auto-parse any NSLDS file.
3. If an NSLDS file was ingested, run `./loanctl nslds-diff -b <borrower>` and report **every CRITICAL or WARNING finding** immediately to the user (e.g., PSLF count drop, retroactive status edit, unexpected balance increase).
4. Inspect every new row in `borrowers/<borrower>/data/document_manifest.csv` with `review_status == raw`:
   - Read its extracted text file (`borrowers/<borrower>/archive/extracted_text/<doc_id>.txt`). If `text_chars` is tiny or OCR looks garbled on a screenshot/PDF, visually inspect the archived image/PDF directly before entering numbers.
   - Correct `source`, `doc_type`, `document_date`, `period_start`, `period_end`, `loan_ids`, and `tags` in `data/document_manifest.csv` if auto-classification missed anything.
   - Update the relevant ledgers in `borrowers/<borrower>/data/`:
     - `loans.csv` (or run `./loanctl sync-nslds-loans -b <borrower>` when appropriate)
     - `employers.csv` (new ECF signed/submitted/processed dates)
     - `pslf_monthly_tracker.csv` (month-by-month expected vs. FSA vs. MOHELA status, `buyback_eligible`, `discrepancy_flag`, `evidence_doc_ids`)
     - `payments_ledger.csv` (billing statements, payments, principal/interest split, bank confirmation)
     - `status_history.csv` (forbearance, deferment, SAVE/IBR/PAYE transitions, IDR recert dates)
     - `disputes_log.csv` & `communications_log.csv` (case numbers, responses, rep IDs, follow-up dates)
   - Mark the manifest row `review_status = cataloged` (or `verified` once cross-checked against a second independent source such as bank statement + servicer statement).
5. Run `./loanctl verify`, `./loanctl reconcile`, and `./loanctl report`.
6. Summarize all changes, new alerts, and any items needing user clarification, then make a clean local Git commit (`git add -A && git commit -m "..."`).

---

## 3. Historical Backlog Review & Cataloging Protocol

When reviewing prior historical documents:

1. Never delete originals from external folders; ingest from `borrowers/<borrower>/00_inbox/backlog/` or use `./loanctl ingest -b <borrower> --source-dir "<path>" --copy --tag backlog`.
2. Process `review_status == raw` rows in **ordered passes**:
   - **Pass 1 (Inventory):** Group documents chronologically and by source (`nslds`, `fsa`, `mohela`, `employment_pslf`, `payments_bank`, `disputes`, `other`); identify missing months or gaps in records.
   - **Pass 2 (Master Entities):** Populate `data/loans.csv` (including consolidated/paid-off loans with `consolidated_into_loan_id` and `active_flag=no`) and `data/employers.csv`.
   - **Pass 3 (PSLF Timeline):** Run `./loanctl generate-pslf-grid -b <borrower> --start YYYY-MM --end YYYY-MM` and populate `data/pslf_monthly_tracker.csv` from oldest to newest, flagging every missing, misclassified, or buyback-eligible month with exact `evidence_doc_ids`.
   - **Pass 4 (Payments & Statuses):** Populate `data/payments_ledger.csv` and `data/status_history.csv`.
   - **Pass 5 (Disputes & Communications):** Log prior escalations, reconsideration requests, and CFPB/Ombudsman filings in `data/disputes_log.csv` and `data/communications_log.csv`.
3. Present a clear catalog summary table to the user highlighting covered periods, missing documentation, discrepancies found, and recommended next actions.

---

## 4. Enumerated Values Reference

Keep CSV values consistent with `ENUMS` in `scripts/common.py` so automated validation and reconciliation work cleanly:

- `document_manifest.csv`:
  - `source`: `fsa`, `mohela`, `nslds`, `employment_pslf`, `payments_bank`, `disputes`, `other`
  - `review_status`: `raw`, `cataloged`, `verified`
- `pslf_monthly_tracker.csv`:
  - `employment_certified`: `yes`, `pending_ecf`, `eligible_uncertified`, `no`
  - `payment_made`: `yes`, `no`, `zero_dollar_idr`, `waived_covid`
  - `expected_pslf_status`: `qualifying`, `eligible_needs_ecf`, `ineligible_buyback_candidate`, `ineligible`
  - `fsa_reported_status`: `qualifying`, `needs_employment_certification`, `ineligible`, `missing`, `unknown`
  - `mohela_reported_status`: `qualifying`, `ineligible`, `missing`, `n/a`, `unknown`
  - `discrepancy_flag`: `none`, `missing_month`, `misclassified_ineligible`, `ecf_not_applied`, `forbearance_error`, `count_dropped`, `other`
  - `buyback_eligible`: `yes`, `potential`, `no`
- `disputes_log.csv`:
  - `agency`: `MOHELA`, `FSA_Reconsideration`, `FSA_Feedback`, `FSA_Ombudsman`, `CFPB`, `Congressional`, `State_AG`
  - `status`: `open`, `waiting_agency`, `escalated`, `resolved`, `closed`, `withdrawn`

---

## 5. Key CLI Commands

```bash
./loanctl doctor
./loanctl init --name alex
./loanctl borrowers
./loanctl add-borrower jordan
./loanctl set-identity -b alex --first FIRST --last LAST
./loanctl status
./loanctl scan -b alex --inbox all
./loanctl ingest -b alex --inbox new
./loanctl ingest -b jordan --inbox backlog --tag backlog
./loanctl nslds-diff --all
./loanctl sync-nslds-loans -b alex
./loanctl generate-pslf-grid -b jordan --start 2020-01 --end 2026-12
./loanctl new-dispute -b alex --agency FSA_Reconsideration --category pslf_count --summary "..."
./loanctl export-packet -b alex DISP-2026-001
./loanctl verify
./loanctl reconcile
./loanctl report
./loanctl ui                             # Localhost-only audit web app (127.0.0.1:8765)
```

Concurrency: every CSV write and read-modify-write holds a per-vault lock (`common.vault_lock`, lock files in `~/.local/share/student-loan-records/locks/`, falling back to system temp dir if unwritable). Any custom script editing CSVs must wrap the full read-modify-write in `with vault_lock(vault / "data"):`. The web UI enforces a strict loopback `Host` allowlist (`127.0.0.1`/`localhost`/`::1`) and session token; do not weaken these guards.

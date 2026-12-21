# Backlog Review & Cataloging Guide (Pre-2026 Historical Documents)

Use this workflow to safely review, deduplicate, OCR, catalog, and reconcile historical documents from prior years (FedLoan, Great Lakes, legacy MOHELA, MOHELA platform transition, older FSA PDFs, screenshots, ECFs, and bank records) without risking any loss of originals.

---

## Step 1 — Stage Historical Files Safely

Choose **one** of these two safe options:

- **Option A (Copy into Inbox — safest if originals live in another folder):**
  Copy (do not move) your prior PDFs, screenshots, and `.txt` exports into `00_inbox/backlog/` (subfolders inside `00_inbox/backlog/` are supported — original relative paths are preserved in metadata).
- **Option B (Direct Copy-Ingest from an external folder):**
  Run `./loanctl ingest --source-dir "/path/to/prior/docs" --copy --tag backlog`. Using `--copy` guarantees the source folder is strictly read-only.

---

## Step 2 — Dry-Run Scan & Inventory

Before archiving anything, run a dry-run scan to inspect file counts, duplicates, and auto-classification guesses:

```bash
./loanctl scan --inbox backlog
```

Review the scan summary:
- Exact SHA-256 duplicates are automatically skipped.
- Non-document clutter (`.DS_Store`, temp files) is automatically ignored.

---

## Step 3 — Ingest, Hash & Extract Text / OCR

Run ingestion on the backlog:

```bash
./loanctl ingest --inbox backlog --tag backlog
```

What this automatically does for every file:
1. Computes SHA-256 hash and skips exact duplicates.
2. Runs `pdftotext -layout` on PDFs (with automatic `pdftoppm` + `tesseract` OCR fallback for scanned image-only PDFs), `tesseract` OCR on screenshots (`png`, `jpg`, `jpeg`, `heic`, `tiff`, `webp`), and direct UTF-8 read on `.txt`/`.csv`/`.json`/`.md`/`.html` files.
3. Classifies `source` (`fsa`, `mohela`, `nslds`, `employment_pslf`, `payments_bank`, `disputes`, `other`) and `doc_type` using filename + extracted text heuristics.
4. Copies/moves the file into `archive/<source>/YYYY-MM-DD__<source>__<doc_type>__<slug>__<sha8>.<ext>`.
5. Writes plain extracted text to `archive/extracted_text/<doc_id>.txt`.
6. Parses any FSA `MyStudentData.txt` exports into `data/nslds_snapshots/`.
7. Appends a `review_status=raw` row to `data/document_manifest.csv`.

---

## Step 4 — Systematic AI-Assisted Review & Data Population

Once ingested, ask your AI assistant to review `data/document_manifest.csv` rows where `review_status == raw` in chronological batches (oldest first, or grouped by document type):

1. **Batch 1 — Loan Master & NSLDS Exports:** Populate `data/loans.csv` (mapping every loan across FSA Award ID, MOHELA sequence/ID, and consolidation lineage).
2. **Batch 2 — Employers & ECFs:** Populate `data/employers.csv` with every qualifying employer, start/end dates, and ECF submission/certification history.
3. **Batch 3 — PSLF Count Letters & Screenshots:** Generate the monthly grid (`./loanctl generate-pslf-grid`) and populate `data/pslf_monthly_tracker.csv` with FSA/MOHELA reported counts vs. expected counts, flagging every missing/misclassified/buyback-eligible month.
4. **Batch 4 — Billing Statements, Payment History & Bank Proof:** Populate `data/payments_ledger.csv` and `data/status_history.csv`.
5. **Batch 5 — Prior Disputes, Messages & Call Logs:** Populate `data/disputes_log.csv` and `data/communications_log.csv`.
6. Update each reviewed manifest row from `raw` → `cataloged` (or `verified` once cross-checked against a second source).

---

## Step 5 — Audit, Verify & Commit

```bash
./loanctl verify
./loanctl reconcile
./loanctl report
git add -A
git commit -m "Backlog intake: cataloged historical FSA & MOHELA records"
```

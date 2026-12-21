# PSLF & Federal Student Loan Audit Tracker (FSA & MOHELA)

A **100% local, plain-text-first, AI-friendly audit toolkit and localhost web app** for federal student loan borrowers tracking **studentaid.gov (FSA / NSLDS)**, **MOHELA** (or other federal servicers), and **Public Service Loan Forgiveness (PSLF)** counts.

Built for borrowers tired of missing payment counts, servicer platform transitions, silent retroactive NSLDS status changes, forbearance billing errors, and assembling evidence packets for FSA Reconsideration, the FSA Ombudsman, or the CFPB.

> **Privacy First — Read Before Using:**
> Never push your personal student loan records (PDFs, screenshots, `MyStudentData.txt`, or populated CSVs) to a public GitHub repository. After cloning or using this template, run `./loanctl init` to create your local borrower vault and install a `pre-push` Git hook that blocks accidental pushes of private financial records.

---

## Key Capabilities

- **Zero-Dependency Local Engine:** Pure Python 3.10+ stdlib + native `poppler` (`pdftotext`/`pdfinfo`/`pdftoppm`) and `tesseract` OCR. No cloud servers, no `node_modules`, no virtual environments or bytecode caches inside cloud-synced folders like iCloud Drive or Dropbox.
- **Isolated Multi-Borrower Vaults:** Track one borrower or an entire household (`borrowers/alex/`, `borrowers/jordan/`). Cross-borrower SHA-256 duplicate guards and optional NSLDS legal-name identity checks prevent accidentally filing one spouse's documents in the other's vault.
- **Immutable Document & Screenshot Archive:** Standardizes filenames (`YYYY-MM-DD__source__doc_type__slug__sha8.ext`), deduplicates by SHA-256, extracts text from digital PDFs, OCRs screenshots and mixed/scanned PDFs, warns on OCR truncation or evicted iCloud placeholders, and verifies integrity via `./loanctl verify`.
- **FSA NSLDS (`MyStudentData.txt`) Snapshot Parser & Silent-Change Diffing:** Parses dated FSA `MyStudentData.txt` exports into structured JSON snapshots and diffs consecutive exports to flag PSLF matched-month drops, vanished loans, retroactive status edits (including multiple same-date statuses), servicer changes, and unexpected interest/principal jumps.
- **Automated Cross-Table PSLF Reconciliation:** Reconciles expected vs. FSA vs. MOHELA monthly statuses, `payments_ledger.csv`, `status_history.csv`, consolidation-loan NSLDS counts, buyback candidates, and overdue dispute follow-ups.
- **Localhost-Only Audit Web App (`./loanctl ui`):** Runs strictly on `127.0.0.1` with a Household / Borrower switcher, interactive **PSLF 120-Month Grid**, **Split-Screen Evidence Auditor** (original PDF/screenshot alongside OCR text, live SHA-256 status, cross-table citations, and audit metadata editing), NSLDS diffs, and one-click packet export.
- **Submission-Ready Dispute Evidence Packets:** `./loanctl export-packet -b <borrower> <DISPUTE_ID>` verifies SHA-256 hashes of every referenced exhibit, copies numbered exhibits, and compiles a clean `00_PACKET_INDEX.md` ready for MOHELA, FSA Reconsideration, FSA Ombudsman, or CFPB filings.
- **AI-Agent Ready (`AGENTS.md`):** Includes strict operating instructions so an AI assistant (including interactive browser capture sessions) can consistently ingest, OCR, catalog, and reconcile new monthly downloads without guessing dates or fabricating figures.

---

## Prerequisites

- **Python 3.10+**
- **Poppler** (`pdftotext`, `pdfinfo`, `pdftoppm`) and **Tesseract OCR** (`tesseract`)
- *(Optional)* **Git** for a strictly local audit history of plain-text CSVs and extracted OCR text

Install Poppler & Tesseract:

```bash
# macOS (Homebrew)
brew install poppler tesseract

# Ubuntu / Debian
sudo apt install poppler-utils tesseract-ocr

# Windows (winget)
winget install oschwartz10612.Poppler UB-Mannheim.TesseractOCR
```

Verify your environment anytime with:

```bash
./loanctl doctor
```

---

## Quick Start

```bash
# 1. Check required local tools
./loanctl doctor

# 2. Initialize your first borrower vault (e.g., "alex") and install the local-only pre-push privacy hook
./loanctl init --name alex

# (Optional) Add a second borrower (e.g., a spouse) in a completely isolated vault
./loanctl add-borrower jordan

# 3. Record each borrower's legal name exactly as printed on MyStudentData.txt
#    (enables automatic mismatch blocking if an NSLDS export is dropped in the wrong inbox)
./loanctl set-identity -b alex --first ALEX --last SMITH

# 4. Drop downloaded PDFs, screenshots, and MyStudentData.txt into:
#    borrowers/alex/00_inbox/new/       (ongoing monthly downloads)
#    borrowers/alex/00_inbox/backlog/   (historical documents)

# 5. Preview and ingest
./loanctl scan -b alex
./loanctl ingest -b alex --inbox new

# 6. Bootstrap loans.csv from your latest FSA NSLDS snapshot & scaffold monthly PSLF rows
./loanctl sync-nslds-loans -b alex
./loanctl generate-pslf-grid -b alex --start 2020-01 --end 2026-12

# 7. Verify SHA-256 integrity, reconcile, and build static offline HTML/Markdown reports
./loanctl verify
./loanctl reconcile
./loanctl report

# 8. Launch the localhost-only interactive Audit Web App (http://127.0.0.1:8765)
./loanctl ui
```

---

## Directory Layout (After `./loanctl init`)

| Path | Purpose |
|---|---|
| `borrowers/<id>/00_inbox/{new,backlog}/` | Drop monthly downloads (`new/`) or historical records (`backlog/`) here |
| `borrowers/<id>/archive/<source>/` | Immutable, SHA-256-verified source files (`fsa`, `mohela`, `nslds`, `employment_pslf`, `payments_bank`, `disputes`, `other`) |
| `borrowers/<id>/archive/extracted_text/` | Searchable plain-text / OCR mirror of every archived file |
| `borrowers/<id>/data/*.csv` | Master ledgers (`loans`, `employers`, `document_manifest`, `pslf_monthly_tracker`, `payments_ledger`, `status_history`, `disputes_log`, `communications_log`) |
| `borrowers/<id>/data/nslds_snapshots/` | Parsed JSON snapshots from FSA `MyStudentData.txt` exports |
| `borrowers/<id>/data/borrower.json` | Optional NSLDS identity name guard (set via `./loanctl set-identity`) |
| `borrowers/<id>/reports/` | Generated per-borrower `dashboard.html`, `audit_summary.md`, `nslds_diff_report.md`, and `packets/` |
| `reports/` | Combined `household_dashboard.html` and `household_summary.md` when tracking multiple borrowers |
| `disputes/TEMPLATE_dispute_case.md` | Shared Markdown dispute narrative template |
| `workflows/` | Step-by-step checklists for monthly capture, backlog review, and NSLDS exports |
| `scripts/` | Pure-Python CLI toolkit and localhost web server (`./loanctl`) |
| `AGENTS.md` | Strict operating manual for AI coding/browser assistants managing your vault |

---

## Workflow Guides

- [Monthly Capture Checklist](workflows/monthly_capture_checklist.md)
- [Backlog Review & Cataloging Guide](workflows/backlog_intake_guide.md)
- [FSA NSLDS / MyAidData Export & Diff Guide](workflows/nslds_export_guide.md)
- [AI Agent Operating Instructions](AGENTS.md)
- [Security & Privacy Architecture](SECURITY.md)

## Running the Test Suite

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests/test_suite.py -v
```

## Disclaimer

This project is an independent, open-source personal record-keeping and audit tool. It is **not** affiliated with the U.S. Department of Education, Federal Student Aid (FSA), MOHELA, or any loan servicer, and does **not** constitute legal, tax, or financial advice. Always verify calculations against official notices and consult a qualified advisor or legal aid attorney for formal disputes.

## License

[MIT](LICENSE)

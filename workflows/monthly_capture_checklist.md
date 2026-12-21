# Monthly Capture Checklist (studentaid.gov & MOHELA)

Run this once per month (ideally **3–5 business days after your monthly payment clears**, or on a fixed day like the 15th if in forbearance), plus **immediately** after any ECF submission, IDR recertification, servicer notice, or dispute response.

Drop every downloaded file and screenshot into `00_inbox/new/`, then run:

```bash
./loanctl scan
./loanctl ingest --inbox new
./loanctl reconcile
./loanctl report
```

---

## Part A — studentaid.gov (FSA)

1. **MyAidData / NSLDS Raw Export (CRITICAL — catches silent retroactive changes)**
   - Go to **Dashboard → View Details → Download My Aid Data** (`MyStudentData.txt`).
   - Save directly to `00_inbox/new/` (keep the filename or prefix `YYYY-MM-DD_fsa_mystudentdata.txt`).
   - *See [nslds_export_guide.md](nslds_export_guide.md) for exact steps.*
2. **PSLF Payment Count Summary**
   - Go to **My Aid → PSLF/TEPSLF Payment Progress**.
   - Print page to PDF **or** take full-page screenshots showing each loan's:
     - Qualifying Payments count
     - Payments Needing Employment Certification
     - Ineligible Payments count
     - Remaining Payments to 120
3. **PSLF Month-by-Month Payment Details**
   - Open the payment history view showing individual months (especially any new months, recently certified months, or disputed/ineligible months).
   - Print to PDF or capture screenshots showing the exact status reason codes (e.g., *Ineligible due to forbearance*, *Employment not certified*, *Qualifying*).
4. **My Activity & Correspondence**
   - Go to **My Activity** → check PSLF Forms, IDR Applications, Reconsideration Requests, and Feedback cases.
   - Download any new PDFs (e.g., Qualifying Payment Update letters, ECF processed letters) and screenshot open case statuses/dates.

---

## Part B — MOHELA (`mohela.studentaid.gov`)

1. **Monthly Billing Statement PDF**
   - Download the current month's billing statement PDF (even if `$0.00` due or in administrative forbearance — this proves billing status and accrued interest).
2. **Account Summary & Loan Details**
   - Print to PDF or screenshot the Account Summary showing:
     - Total balance (principal + accrued unpaid interest)
     - Individual loan statuses, interest rates, repayment plan, next due date, and IDR renewal/recertification date.
3. **Payment History**
   - Export or print-to-PDF the **Payment History** view showing payment date, amount, principal/interest allocation, and reversal/adjustment lines.
4. **Inbox / Messages & Letters**
   - Open **Inbox → Documents We Sent You** and download **every** unread PDF letter (forbearance notices, billing schedule updates, autopay confirmations, IDR notices, correspondence responses).
   - Screenshot any secure-message threads you sent or received (save confirmation numbers!).
5. **Autopay / Pending Changes**
   - If enrolled in Auto Pay or awaiting an IDR/forbearance change, screenshot the active status page if anything changed this month.

---

## Part C — Bank & Employer Proof (As Applicable)

- **Bank Confirmation:** If a payment cleared this month, save the bank transaction receipt or statement snippet to `00_inbox/new/` (name with `bank_` so auto-classification tags it `payments_bank`).
- **Employer / PSLF Form (Annual or Job Change):** Save the signed ECF PDF, FSA submission confirmation, and employer email confirmations.

---

## Part D — Ingestion, Reconciliation & Git Commit

1. Preview what will be archived:
   ```bash
   ./loanctl scan
   ```
2. Ingest, extract text/OCR, and auto-parse any NSLDS export:
   ```bash
   ./loanctl ingest --inbox new
   ```
3. Run NSLDS snapshot diff (if a new `MyStudentData.txt` was captured):
   ```bash
   ./loanctl nslds-diff
   ```
4. Review new documents (or ask your AI assistant to review `review_status=raw` items in `data/document_manifest.csv` and update `pslf_monthly_tracker.csv`, `payments_ledger.csv`, `status_history.csv`, and `disputes_log.csv`).
5. Rebuild reports and inspect discrepancies:
   ```bash
   ./loanctl reconcile
   ./loanctl report
   ```
6. Commit the updated plain-text audit trail locally:
   ```bash
   git status
   git add -A
   git commit -m "Monthly capture YYYY-MM: FSA, MOHELA, and PSLF reconciliation"
   ```

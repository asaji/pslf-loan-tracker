# Dispute Case: {{DISPUTE_ID}} — {{TITLE}}

- **Opened:** {{OPENED_DATE}}
- **Agency / Target:** {{AGENCY}} (e.g., `MOHELA`, `FSA_Reconsideration`, `FSA_Feedback`, `FSA_Ombudsman`, `CFPB`, `Congressional`, `State_AG`)
- **Case / Confirmation Number:** {{CASE_NUMBER}}
- **Status:** `open`
- **Affected Loans:** {{LOAN_IDS}}
- **Affected Months:** {{AFFECTED_MONTHS}}
- **Next Follow-Up Date:** {{NEXT_FOLLOWUP_DATE}}

---

## 1. Issue Summary (Plain Facts)

State clearly and neutrally what went wrong, citing exact dates, loan IDs, and dollar amounts or payment counts.

## 2. Specific Requested Remedy

- [ ] Restore / credit qualifying PSLF payment count for months: ...
- [ ] Correct loan status / retroactive forbearance / interest accrual for period: ...
- [ ] Provide written confirmation with updated loan-level breakdown.

## 3. Chronological Timeline

| Date | Event / Action | Counterparty / Ref # | Evidence `doc_id` |
|---|---|---|---|
| YYYY-MM-DD | ... | ... | `DOC-...` |

## 4. Discrepancy Breakdown (Expected vs. Servicer/FSA Reported)

| Month / Item | Loan ID | Expected | FSA Reported | MOHELA Reported | Supporting Proof |
|---|---|---|---|---|---|
| YYYY-MM | `LOAN-01` | Qualifying | Ineligible / Missing | Paid | `DOC-...` |

## 5. Evidence Index

Attach or reference all verified documents (run `./loanctl export-packet {{DISPUTE_ID}}` to bundle these automatically):

- `DOC-...` — Description (SHA-256 verified in `data/document_manifest.csv`)

## 6. Follow-Up & Escalation Notes

- Escalation ladder if unresolved after 15–30 business days:
  1. MOHELA Supervisor / Resolution Center (record rep ID + call reference)
  2. FSA PSLF Reconsideration Request / FSA Feedback Center (`studentaid.gov/feedback-center`)
  3. CFPB Complaint (`consumerfinance.gov/complaint`)
  4. FSA Ombudsman Group & Congressional Constituent Services

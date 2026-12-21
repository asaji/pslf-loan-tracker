# How to Export & Diff FSA MyAidData (NSLDS)

The **My Aid Data** text file (`MyStudentData.txt`) from `studentaid.gov` is the single most valuable raw artifact in federal student loan record-keeping. It contains the underlying NSLDS database fields for every loan, including:

- `Loan Award ID` (the stable cross-servicer identifier)
- `Loan PSLF Cumulative Matched Months`
- `Loan Status` and `Loan Status Effective Date`
- `Loan Outstanding Principal Balance` and `Loan Outstanding Interest Balance`
- `Loan Repayment Plan Type` and `Loan Contact Name` (servicer)

Because FSA and servicers occasionally make **silent retroactive changes** to status dates, PSLF matched months, or balances without sending a notice, saving a dated snapshot every month lets this project diff snapshots automatically.

---

## Export Steps

1. Log in to [studentaid.gov](https://studentaid.gov).
2. Click your name / **Dashboard** → **My Aid** (or **View Details**).
3. Click **Download My Aid Data** in the upper right.
4. Confirm the download prompt to save `MyStudentData.txt`.
5. Move or copy `MyStudentData.txt` into `00_inbox/new/` (you do not need to rename it, though prefixing `YYYY-MM-DD_` is welcome).

---

## Ingest & Diff

```bash
# Ingests the file, archives it under archive/nslds/, and writes a parsed JSON snapshot to data/nslds_snapshots/
./loanctl ingest --inbox new

# Compares the two most recent snapshots (or all consecutive pairs with --all)
./loanctl nslds-diff
./loanctl nslds-diff --all
```

The diff report is saved to `reports/nslds_diff_report.md` and critical alerts (like PSLF count drops or retroactive status changes) automatically appear in `reports/dashboard.html`.

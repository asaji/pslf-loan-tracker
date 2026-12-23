"""Automated unit & integration tests for the Student Loan & PSLF Records toolkit."""

from __future__ import annotations

import datetime as dt
import json
import re
import os
import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from build_report import export_dispute_packet, write_household_reports, write_reports
from common import (
    SCHEMAS,
    append_csv_row,
    init_borrower_vault,
    list_borrowers,
    parse_iso_date,
    read_csv,
    resolve_borrower_vault,
    sha256_file,
    validate_data,
    verify_archive_integrity,
    vault_lock,
    write_borrower_profile,
    write_csv,
)
import ingest as ingest_mod
import loanctl as loanctl_mod
import web_ui as web_ui_mod
from ingest import (
    classify_document,
    discover_icloud_placeholders,
    extract_text_with_warnings,
    infer_document_date,
    ingest_folder,
    scan_folder,
)
from nslds_parser import (
    diff_snapshots,
    is_nslds_text,
    parse_nslds_text,
    run_nslds_diff,
    save_snapshot,
    sync_loans_from_latest_snapshot,
)
from reconcile import generate_pslf_grid, reconcile_all

SAMPLE_NSLDS_V1 = """File Source:U.S. DEPARTMENT OF EDUCATION, NATIONAL STUDENT LOAN DATA SYSTEM (NSLDS)
File Request Date:01/15/2026
Student First Name:JANE
Student Last Name:DOE
Loan Type:DIRECT CONSOLIDATED UNSUBSIDIZED
Loan Award ID:123456789U21G00001
Loan Date:06/15/2021
Loan Amount:$45,000.00
Loan Disbursed Amount:$45,000.00
Loan Disbursement Date:06/15/2021
Loan Disbursement Amount:$45,000.00
Loan Outstanding Principal Balance:$42,500.00
Loan Outstanding Principal Balance as of Date:01/10/2026
Loan Outstanding Interest Balance:$500.00
Loan Outstanding Interest Balance as of Date:01/10/2026
Loan Interest Rate:6.125%
Loan PSLF Cumulative Matched Months:84
Loan Repayment Plan Type:Saving on a Valuable Education (SAVE)
Loan Contact Name:DEPT OF ED/MOHELA
Loan Status:FB
Loan Status Description:FORBEARANCE
Loan Status Effective Date:08/01/2024
Loan Status:RP
Loan Status Description:IN REPAYMENT
Loan Status Effective Date:10/01/2023
Grant Type:FEDERAL PELL GRANT
Grant Amount:$5,000.00
"""

SAMPLE_NSLDS_V2_REGRESSION = """File Source:U.S. DEPARTMENT OF EDUCATION, NATIONAL STUDENT LOAN DATA SYSTEM (NSLDS)
File Request Date:02/15/2026
Student First Name:JANE
Student Last Name:DOE
Loan Type:DIRECT CONSOLIDATED UNSUBSIDIZED
Loan Award ID:123456789U21G00001
Loan Date:06/15/2021
Loan Amount:$45,000.00
Loan Disbursed Amount:$45,000.00
Loan Disbursement Date:06/15/2021
Loan Disbursement Amount:$45,000.00
Loan Outstanding Principal Balance:$42,500.00
Loan Outstanding Principal Balance as of Date:02/10/2026
Loan Outstanding Interest Balance:$750.00
Loan Outstanding Interest Balance as of Date:02/10/2026
Loan Interest Rate:6.125%
Loan PSLF Cumulative Matched Months:82
Loan Repayment Plan Type:Saving on a Valuable Education (SAVE)
Loan Contact Name:DEPT OF ED/MOHELA
Loan Status:FB
Loan Status Description:FORBEARANCE
Loan Status Effective Date:08/01/2024
Loan Status:DA
Loan Status Description:DEFERRED
Loan Status Effective Date:10/01/2023
"""


def _init_temp_workspace(root: Path) -> None:
    for rel in [
        "00_inbox/new",
        "00_inbox/backlog",
        "archive/fsa",
        "archive/mohela",
        "archive/nslds",
        "archive/employment_pslf",
        "archive/payments_bank",
        "archive/disputes",
        "archive/other",
        "archive/extracted_text",
        "data/nslds_snapshots",
        "disputes",
        "reports",
    ]:
        (root / rel).mkdir(parents=True, exist_ok=True)
    for csv_name in SCHEMAS:
        write_csv(csv_name, [], data_dir=root / "data")


class StudentLoanToolkitTests(unittest.TestCase):
    def test_nslds_parsing_and_silent_regression_diff(self) -> None:
        self.assertTrue(is_nslds_text(SAMPLE_NSLDS_V1))
        s1 = parse_nslds_text(SAMPLE_NSLDS_V1, source_doc_id="DOC-2026-0001")
        s2 = parse_nslds_text(SAMPLE_NSLDS_V2_REGRESSION, source_doc_id="DOC-2026-0002")

        self.assertEqual(s1["summary"]["loan_count"], 1)
        self.assertEqual(s1["summary"]["grant_count"], 1)
        self.assertEqual(s1["loans"][0]["pslf_cumulative_matched_months"], 84)
        self.assertEqual(len(s1["loans"][0]["status_history"]), 2)

        diff = diff_snapshots(s1, s2)
        self.assertGreaterEqual(diff["critical_count"], 2)
        fields = {(f["severity"], f["field"]) for f in diff["findings"]}
        self.assertIn(("CRITICAL", "pslf_cumulative_matched_months"), fields)
        self.assertIn(("CRITICAL", "status_history"), fields)
        self.assertIn(("WARNING", "outstanding_interest"), fields)

    def test_end_to_end_ingest_dedupe_reconcile_report_and_packet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)

            # Drop two NSLDS snapshots, one MOHELA text notice, and one duplicate copy
            inbox_new = root / "00_inbox" / "new"
            (inbox_new / "2026-01-15_MyStudentData.txt").write_text(SAMPLE_NSLDS_V1, encoding="utf-8")
            (inbox_new / "2026-02-15_MyStudentData.txt").write_text(SAMPLE_NSLDS_V2_REGRESSION, encoding="utf-8")
            (inbox_new / "2026-02-01_mohela_billing_statement.txt").write_text(
                "MOHELA Billing Statement\nStatement Date: 02/01/2026\nAmount Due: $250.00\n",
                encoding="utf-8",
            )
            (inbox_new / "2026-02-01_mohela_billing_statement_copy.txt").write_text(
                "MOHELA Billing Statement\nStatement Date: 02/01/2026\nAmount Due: $250.00\n",
                encoding="utf-8",
            )

            # Scan dry-run should see 4 files, 1 duplicate
            scanned = scan_folder(inbox_new, root=root)
            self.assertEqual(len(scanned), 4)
            self.assertEqual(sum(1 for x in scanned if x["duplicate_of"]), 1)

            # Ingest
            res = ingest_folder(inbox_new, root=root, copy_only=False)
            self.assertEqual(res["ingested_count"], 3)
            self.assertEqual(res["skipped_duplicate_count"], 1)
            self.assertEqual(len(res["nslds_snapshots_created"]), 2)

            # Verify archive integrity (SHA-256)
            ver = verify_archive_integrity(root=root)
            self.assertTrue(ver["passed"])
            self.assertEqual(ver["verified_ok"], 3)

            # Sync loans from NSLDS snapshot
            sync_res = sync_loans_from_latest_snapshot(
                snapshots_dir=root / "data" / "nslds_snapshots",
                data_dir=root / "data",
            )
            self.assertEqual(sync_res["added"], 1)
            loans = read_csv("loans.csv", data_dir=root / "data")
            self.assertEqual(loans[0]["loan_id"], "LOAN-01")
            self.assertEqual(loans[0]["fsa_award_id"], "123456789U21G00001")

            # Generate PSLF grid and simulate one discrepant + buyback month
            grid_res = generate_pslf_grid("2026-01", "2026-03", root=root)
            self.assertEqual(grid_res["added"], 3)

            manifest = read_csv("document_manifest.csv", data_dir=root / "data")
            mohela_doc = next(m for m in manifest if m["source"] == "mohela")

            # Add dispute linked to that month & doc
            append_csv_row(
                "disputes_log.csv",
                {
                    "dispute_id": "DISP-2026-001",
                    "opened_date": "2026-02-20",
                    "agency": "FSA_Reconsideration",
                    "category": "pslf_count",
                    "status": "open",
                    "case_number": "CASE-9999",
                    "loan_ids": "LOAN-01",
                    "affected_months": "2026-02",
                    "summary": "PSLF count dropped from 84 to 82 and Feb 2026 marked ineligible",
                    "requested_remedy": "Restore 2 qualifying months",
                    "last_action_date": "2026-02-20",
                    "next_followup_date": "2026-03-10",
                    "resolved_date": "",
                    "outcome": "",
                    "evidence_doc_ids": mohela_doc["doc_id"],
                    "narrative_path": "",
                    "notes": "",
                },
                data_dir=root / "data",
            )

            pslf_rows = read_csv("pslf_monthly_tracker.csv", data_dir=root / "data")
            pslf_rows[0]["expected_pslf_status"] = "qualifying"
            pslf_rows[0]["fsa_reported_status"] = "qualifying"
            pslf_rows[1]["expected_pslf_status"] = "qualifying"
            pslf_rows[1]["fsa_reported_status"] = "ineligible"
            pslf_rows[1]["discrepancy_flag"] = "forbearance_error"
            pslf_rows[1]["buyback_eligible"] = "yes"
            pslf_rows[1]["dispute_id"] = "DISP-2026-001"
            pslf_rows[1]["evidence_doc_ids"] = mohela_doc["doc_id"]
            write_csv("pslf_monthly_tracker.csv", pslf_rows, data_dir=root / "data")

            # Add a bank-confirmed payment not posted by servicer
            append_csv_row(
                "payments_ledger.csv",
                {
                    "payment_id": "PAY-2026-001",
                    "payment_date": "2026-02-05",
                    "due_date": "2026-02-10",
                    "loan_id": "LOAN-01",
                    "servicer": "MOHELA",
                    "billing_period": "2026-02",
                    "amount_billed": "250.00",
                    "amount_paid": "250.00",
                    "bank_confirmed": "yes",
                    "servicer_posted": "no",
                    "pslf_counted": "no",
                    "discrepancy_flag": "missing_on_mohela",
                    "evidence_doc_ids": mohela_doc["doc_id"],
                },
                data_dir=root / "data",
            )

            # Run NSLDS diff report, reconcile, and build HTML/MD reports
            diffs, diff_path = run_nslds_diff(
                snapshots_dir=root / "data" / "nslds_snapshots",
                reports_dir=root / "reports",
                compare_all=True,
            )
            self.assertEqual(len(diffs), 1)
            self.assertTrue(diff_path.exists())

            summary = reconcile_all(root=root)
            self.assertEqual(summary["kpis"]["discrepancy_month_rows"], 1)
            self.assertEqual(summary["kpis"]["buyback_candidate_rows"], 1)
            self.assertEqual(summary["kpis"]["payment_anomaly_count"], 1)
            self.assertGreaterEqual(summary["kpis"]["critical_alert_count"], 2)

            md_path, html_path = write_reports(summary, root=root)
            self.assertIn("LOAN-01", md_path.read_text(encoding="utf-8"))
            html_content = html_path.read_text(encoding="utf-8")
            self.assertIn("Student Loan &amp; PSLF Audit Dashboard", html_content)
            self.assertIn("DISP-2026-001", html_content)

            # Export submission-ready dispute packet
            pkt_dir, problems = export_dispute_packet("DISP-2026-001", root=root)
            self.assertEqual(problems, [])
            self.assertTrue((pkt_dir / "00_PACKET_INDEX.md").exists())
            exhibits = list((pkt_dir / "exhibits").glob("Exhibit_01__*"))
            self.assertEqual(len(exhibits), 1)

    def test_image_ocr_ingestion(self) -> None:
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            inbox = root / "00_inbox" / "new"
            img_path = inbox / "2026-03-01_mohela_screen.png"

            img = Image.new("RGB", (900, 220), color="white")
            draw = ImageDraw.Draw(img)
            draw.text((30, 40), "MOHELA Account Summary", fill="black")
            draw.text((30, 100), "Statement Date: 03/01/2026", fill="black")
            img.save(img_path)

            res = ingest_folder(inbox, root=root)
            self.assertEqual(res["ingested_count"], 1)
            rec = res["ingested"][0]
            self.assertEqual(rec["source"], "mohela")
            self.assertEqual(rec["ocr_method"], "tesseract")



SAMPLE_NSLDS_SPLIT_TYPE = """File Source:U.S. DEPARTMENT OF EDUCATION, NATIONAL STUDENT LOAN DATA SYSTEM (NSLDS)
File Request Date:03/15/2026
Loan Type Code:D6
Loan Type Description:DIRECT CONSOLIDATED UNSUBSIDIZED
Loan Award ID:123456789U21G00001
Loan Outstanding Principal Balance:$42,500.00
Loan Outstanding Principal Balance Date:03/10/2026
Loan PSLF Cumulative Matched Months:84
Loan Repayment Plan Type Description:INCOME-BASED REPAYMENT
Loan Status:RP
Loan Status Description:IN REPAYMENT
Loan Status Effective Date:10/01/2023
Loan Type Code:D5
Loan Type Description:DIRECT CONSOLIDATED SUBSIDIZED
Loan Award ID:123456789S21G00001
Loan Outstanding Principal Balance:$10,000.00
Loan PSLF Cumulative Matched Months:84
Grant Type Code:P
Grant Type Description:FEDERAL PELL GRANT
Grant Amount:$5,000.00
"""


class AuditRegressionTests(unittest.TestCase):
    """Regression tests for issues found in the December 2026 code audit."""

    # 1. Boilerplate complaint/CFPB/ombudsman text must not turn a statement into a dispute
    def test_servicer_boilerplate_does_not_classify_as_dispute(self) -> None:
        stmt = (
            "MOHELA\nBilling Statement\nStatement Date: 03/01/2026\nAmount Due: $250.00\n"
            + "Account details...\n" * 30
            + "If you have a complaint, contact the Consumer Financial Protection Bureau "
            "at consumerfinance.gov or the FSA Ombudsman Group."
        )
        self.assertEqual(classify_document(Path("statement.pdf"), stmt), ("mohela", "billing_statement"))
        # Real dispute documents are still recognized by filename or title
        self.assertEqual(classify_document(Path("2026-03-01_cfpb_complaint.pdf"), "anything")[0], "disputes")
        self.assertEqual(
            classify_document(Path("letter.pdf"), "PSLF Reconsideration Request\nBorrower: ...")[0], "disputes"
        )

    # 2. Filename keywords must match whole words only
    def test_filename_keywords_match_whole_words(self) -> None:
        self.assertEqual(classify_document(Path("MOHELA_attachment.pdf"), "MOHELA Account Summary")[0], "mohela")
        self.assertEqual(classify_document(Path("coach_letter.png"), "MOHELA letter")[0], "mohela")
        self.assertEqual(classify_document(Path("ACH_confirmation.pdf"), "")[0], "payments_bank")
        self.assertEqual(classify_document(Path("bank-statement-2026-01.pdf"), "")[0], "payments_bank")
        self.assertEqual(classify_document(Path("2025_W-2.pdf"), "")[0], "employment_pslf")
        # Substrings inside other words must not set doc_type
        self.assertNotEqual(classify_document(Path("x.pdf"), "Payee: MOHELA")[1], "idr_notice")
        self.assertNotEqual(classify_document(Path("x.pdf"), "PSLF info. Fee: $120.00")[1], "pslf_count_update")
        self.assertEqual(
            classify_document(Path("pslf_progress.png"), "PSLF qualifying progress 84 of 120")[1], "pslf_count_update"
        )

    # 3. Undated documents are left blank and flagged, never given the file's mtime
    def test_undated_document_is_not_given_a_guessed_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            inbox = root / "00_inbox" / "new"
            f = inbox / "MOHELA_letter.txt"
            f.write_text("MOHELA letter about your account. No date anywhere.", encoding="utf-8")
            os.utime(f, (1600000000, 1600000000))  # 2020-09-13
            self.assertEqual(infer_document_date(f, f.read_text()), "")

            res = ingest_folder(inbox, root=root)
            rec = res["ingested"][0]
            self.assertEqual(rec["document_date"], "")
            self.assertIn("needs_review", rec["notes"])
            self.assertIn("undated__", rec["archived_path"])
            self.assertNotIn("2020", rec["doc_id"])
            self.assertTrue(rec["doc_id"].startswith(f"DOC-{dt.date.today().year}-"))

    # 4. Split "Loan Type Code"/"Loan Type Description" exports parse, and 0-loan parses are loud
    def test_nslds_split_type_format_and_zero_loan_warning(self) -> None:
        snap = parse_nslds_text(SAMPLE_NSLDS_SPLIT_TYPE, source_doc_id="DOC-2026-0009")
        self.assertEqual(snap["summary"]["loan_count"], 2)
        self.assertEqual(snap["summary"]["grant_count"], 1)
        loan = snap["loans"][0]
        self.assertEqual(loan["loan_type"], "DIRECT CONSOLIDATED UNSUBSIDIZED")
        self.assertEqual(loan["loan_type_code"], "D6")
        self.assertEqual(loan["pslf_cumulative_matched_months"], 84)
        self.assertEqual(loan["outstanding_principal_as_of"], "2026-03-10")
        self.assertEqual(loan["repayment_plan_type"], "INCOME-BASED REPAYMENT")
        self.assertEqual(snap["parse_warnings"], [])
        # Original single-line format still works
        self.assertEqual(parse_nslds_text(SAMPLE_NSLDS_V1)["summary"]["loan_count"], 1)

        unknown = "File Source:U.S. DEPARTMENT OF EDUCATION\nFile Request Date:01/15/2026\nLoan Award ID:X\nWidget Kind:D6\n"
        self.assertTrue(is_nslds_text(unknown))
        bad = parse_nslds_text(unknown, source_doc_id="DOC-BAD")
        self.assertEqual(bad["summary"]["loan_count"], 0)
        self.assertTrue(bad["parse_warnings"])
        diff = diff_snapshots(bad, bad)
        self.assertIn(("CRITICAL", "parse_failure"), {(f["severity"], f["field"]) for f in diff["findings"]})

    # 6. New loan IDs continue after the highest existing number
    def test_sync_does_not_reuse_loan_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            snaps = data / "nslds_snapshots"
            write_csv("loans.csv", [{"loan_id": "LOAN-02", "fsa_award_id": "OTHER"}], data_dir=data)
            save_snapshot(parse_nslds_text(SAMPLE_NSLDS_V1, source_doc_id="DOC-X"), snaps)
            sync_loans_from_latest_snapshot(snapshots_dir=snaps, data_dir=data)
            ids = [r["loan_id"] for r in read_csv("loans.csv", data_dir=data)]
            self.assertEqual(ids, ["LOAN-02", "LOAN-03"])

    # 7. Integrity checks run even when tables are empty; enums are enforced; blank hashes fail verify
    def test_validation_is_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            append_csv_row(
                "pslf_monthly_tracker.csv",
                {
                    "year_month": "2026-01",
                    "loan_id": "LOAN-01",
                    "evidence_doc_ids": "DOC-FAKE-9999",
                    "expected_pslf_status": "qualifyng",
                },
                data_dir=data,
            )
            warnings = "\n".join(validate_data(root))
            self.assertIn("unknown evidence doc_id 'DOC-FAKE-9999'", warnings)
            self.assertIn("unknown loan_id 'LOAN-01'", warnings)
            self.assertIn("invalid expected_pslf_status 'qualifyng'", warnings)

            (root / "archive/mohela/a.pdf").write_text("x", encoding="utf-8")
            write_csv(
                "document_manifest.csv",
                [{"doc_id": "DOC-1", "sha256": "", "archived_path": "archive/mohela/a.pdf"}],
                data_dir=data,
            )
            ver = verify_archive_integrity(root=root)
            self.assertFalse(ver["passed"])
            self.assertEqual(ver["verified_ok"], 0)
            self.assertEqual(len(ver["missing_hashes"]), 1)

    # 5. Packets rebuild exhibits from scratch, verify hashes, and report missing/changed files
    def test_packet_verifies_exhibits_and_clears_stale_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            a = root / "archive/mohela/a.pdf"
            b = root / "archive/mohela/b.pdf"
            a.write_text("original a", encoding="utf-8")
            b.write_text("original b", encoding="utf-8")
            write_csv(
                "document_manifest.csv",
                [
                    {"doc_id": "DOC-1", "sha256": sha256_file(a), "archived_path": "archive/mohela/a.pdf"},
                    {"doc_id": "DOC-2", "sha256": sha256_file(b), "archived_path": "archive/mohela/b.pdf"},
                    {"doc_id": "DOC-3", "sha256": "0" * 64, "archived_path": "archive/mohela/missing.pdf"},
                ],
                data_dir=data,
            )
            write_csv("disputes_log.csv", [{"dispute_id": "DISP-1", "evidence_doc_ids": "DOC-1;DOC-2"}], data_dir=data)
            pkt, problems = export_dispute_packet("DISP-1", root=root)
            self.assertEqual(problems, [])
            self.assertEqual(
                sorted(x.name for x in (pkt / "exhibits").iterdir()), ["Exhibit_01__a.pdf", "Exhibit_02__b.pdf"]
            )

            # Evidence list shrinks: stale exhibits must disappear
            write_csv("disputes_log.csv", [{"dispute_id": "DISP-1", "evidence_doc_ids": "DOC-2"}], data_dir=data)
            pkt, problems = export_dispute_packet("DISP-1", root=root)
            self.assertEqual(sorted(x.name for x in (pkt / "exhibits").iterdir()), ["Exhibit_01__b.pdf"])

            # Tampered and missing files are excluded and reported
            b.write_text("tampered", encoding="utf-8")
            write_csv(
                "disputes_log.csv", [{"dispute_id": "DISP-1", "evidence_doc_ids": "DOC-1;DOC-2;DOC-3;DOC-4"}], data_dir=data
            )
            pkt, problems = export_dispute_packet("DISP-1", root=root)
            self.assertEqual(sorted(x.name for x in (pkt / "exhibits").iterdir()), ["Exhibit_01__a.pdf"])
            joined = "\n".join(problems)
            self.assertEqual(len(problems), 3)
            self.assertIn("SHA-256 MISMATCH", joined)
            self.assertIn("archived file missing", joined)
            self.assertIn("not in document_manifest.csv", joined)
            self.assertIn("INCOMPLETE PACKET", (pkt / "00_PACKET_INDEX.md").read_text(encoding="utf-8"))

    # 8. Reconcile compares MOHELA vs FSA, payments_ledger vs tracker, and status_history vs tracker automatically
    def test_reconcile_compares_mohela_fsa_payments_and_status_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            write_csv(
                "loans.csv",
                [{"loan_id": "LOAN-01", "loan_label": "Direct Unsub", "nslds_loan_type": "DIRECT UNSUBSIDIZED", "active_flag": "yes"}],
                data_dir=data,
            )
            # No hand-entered discrepancy_flag on any row (all "none")
            write_csv(
                "pslf_monthly_tracker.csv",
                [
                    {
                        "year_month": "2026-01",
                        "loan_id": "LOAN-01",
                        "mohela_reported_status": "qualifying",
                        "fsa_reported_status": "ineligible",
                        "discrepancy_flag": "none",
                    },
                    {
                        "year_month": "2026-02",
                        "loan_id": "LOAN-01",
                        "payment_made": "no",
                        "fsa_reported_status": "missing",
                        "discrepancy_flag": "none",
                    },
                    {
                        "year_month": "2026-03",
                        "loan_id": "LOAN-01",
                        "loan_status": "Forbearance",
                        "repayment_plan": "SAVE",
                        "fsa_reported_status": "ineligible",
                        "discrepancy_flag": "none",
                    },
                ],
                data_dir=data,
            )
            write_csv(
                "payments_ledger.csv",
                [
                    {
                        "payment_id": "PAY-1",
                        "payment_date": "2026-02-05",
                        "billing_period": "2026-02",
                        "loan_id": "LOAN-01",
                        "amount_paid": "250.00",
                        "bank_confirmed": "yes",
                        "servicer_posted": "yes",
                        "pslf_counted": "yes",
                    }
                ],
                data_dir=data,
            )
            write_csv(
                "status_history.csv",
                [
                    {
                        "status_event_id": "ST-1",
                        "effective_date": "2026-03-01",
                        "end_date": "2026-03-31",
                        "loan_id": "LOAN-01",
                        "source": "mohela",
                        "loan_status": "In Repayment",
                        "repayment_plan": "IBR",
                        "counts_for_pslf": "yes",
                    }
                ],
                data_dir=data,
            )

            summary = reconcile_all(root=root)
            cats = {a["category"] for a in summary["alerts"]}
            self.assertIn("PSLF_MOHELA_FSA_MISMATCH", cats)
            self.assertIn("PAYMENT_TRACKER_MISMATCH", cats)
            self.assertIn("STATUS_TRACKER_MISMATCH", cats)
            self.assertEqual(summary["kpis"]["discrepancy_month_rows"], 3)
            self.assertEqual(summary["loans"][0]["discrepancy_months"], 3)

    # 9. Consolidation loans do not trigger false PSLF_NSLDS_MISMATCH when NSLDS includes pre-consolidation months
    def test_reconcile_consolidation_loan_nslds_no_false_alarm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            snaps = data / "nslds_snapshots"
            save_snapshot(parse_nslds_text(SAMPLE_NSLDS_V1, source_doc_id="DOC-1"), snaps)
            sync_loans_from_latest_snapshot(snapshots_dir=snaps, data_dir=data)
            # Only 2 post-consolidation months tracked, while NSLDS reports 84 cumulative matched months
            write_csv(
                "pslf_monthly_tracker.csv",
                [
                    {"year_month": "2026-01", "loan_id": "LOAN-01", "fsa_reported_status": "qualifying"},
                    {"year_month": "2026-02", "loan_id": "LOAN-01", "fsa_reported_status": "qualifying"},
                ],
                data_dir=data,
            )
            summary = reconcile_all(root=root)
            nslds_alerts = [a for a in summary["alerts"] if a["category"] == "PSLF_NSLDS_MISMATCH"]
            self.assertEqual(nslds_alerts, [])

            # However, if NSLDS reports FEWER months than tracked qualifying months on a consolidation loan, alert!
            lower_nslds = SAMPLE_NSLDS_V1.replace(
                "Loan PSLF Cumulative Matched Months:84", "Loan PSLF Cumulative Matched Months:1"
            ).replace("File Request Date:01/15/2026", "File Request Date:01/20/2026")
            save_snapshot(parse_nslds_text(lower_nslds, source_doc_id="DOC-2"), snaps)
            summary_low = reconcile_all(root=root)
            self.assertTrue(any(a["category"] == "PSLF_NSLDS_MISMATCH" for a in summary_low["alerts"]))

            # Non-consolidation loan with NSLDS 84 vs 2 tracked rows MUST still alert
            non_consol = SAMPLE_NSLDS_V1.replace(
                "Loan Type:DIRECT CONSOLIDATED UNSUBSIDIZED", "Loan Type:DIRECT UNSUBSIDIZED"
            ).replace("File Request Date:01/15/2026", "File Request Date:01/25/2026")
            save_snapshot(parse_nslds_text(non_consol, source_doc_id="DOC-3"), snaps)
            loans = read_csv("loans.csv", data_dir=data)
            loans[0]["nslds_loan_type"] = "DIRECT UNSUBSIDIZED"
            loans[0]["loan_label"] = "DIRECT UNSUBSIDIZED (2021)"
            write_csv("loans.csv", loans, data_dir=data)
            summary_non = reconcile_all(root=root)
            self.assertTrue(any(a["category"] == "PSLF_NSLDS_MISMATCH" for a in summary_non["alerts"]))

    # 10. Crash-safe ingest: inbox file stays intact and archive has no orphans if manifest commit fails
    def test_ingest_crash_safety_and_atomic_csv_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            inbox = root / "00_inbox" / "new"
            src = inbox / "2026-04-01_mohela_statement.txt"
            src.write_text("MOHELA Billing Statement\nStatement Date: 04/01/2026\nAmount Due: $100.00\n", encoding="utf-8")

            with mock.patch.object(ingest_mod, "append_csv_row", side_effect=OSError("simulated disk full")):
                with self.assertRaises(OSError):
                    ingest_folder(inbox, root=root, copy_only=False)

            # Original file MUST still exist in inbox; no orphan archived file or extracted text; no stray .tmp files
            self.assertTrue(src.exists())
            self.assertEqual(list((root / "archive" / "mohela").iterdir()), [])
            self.assertEqual(list((root / "archive" / "extracted_text").iterdir()), [])
            self.assertEqual(read_csv("document_manifest.csv", data_dir=root / "data"), [])
            self.assertEqual(list((root / "data").glob("*.tmp")), [])

            # Subsequent normal ingest succeeds cleanly
            res = ingest_folder(inbox, root=root, copy_only=False)
            self.assertEqual(res["ingested_count"], 1)
            self.assertFalse(src.exists())
            self.assertEqual(len(read_csv("document_manifest.csv", data_dir=root / "data")), 1)
            self.assertEqual(list((root / "data").glob("*.tmp")), [])

    # 11. OCR handles mixed digital+scanned PDFs, warns loudly when page cap truncates, and detects *.icloud placeholders
    def test_mixed_pdf_ocr_page_cap_warning_and_icloud_placeholders(self) -> None:
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            inbox = root / "00_inbox" / "new"

            # Create a real 3-page scanned PDF via Pillow
            pages = []
            for label in ("MOHELA PAGE ONE", "SCANNED PAGE TWO MOHELA", "MOHELA PAGE THREE"):
                im = Image.new("RGB", (900, 220), color="white")
                d = ImageDraw.Draw(im)
                d.text((30, 60), label, fill="black")
                pages.append(im)
            scanned_pdf = inbox / "2026-04-10_mohela_scanned.pdf"
            pages[0].save(scanned_pdf, "PDF", save_all=True, append_images=pages[1:])

            # Cap at 2 pages on a 3-page scanned PDF -> must warn loudly, never silently truncate
            text, method, ocr_warns = extract_text_with_warnings(scanned_pdf, max_ocr_pages=2)
            self.assertEqual(method, "pdftoppm+tesseract")
            self.assertTrue(ocr_warns)
            self.assertIn("truncated at 2 of 3", ocr_warns[0])

            # Mixed PDF: simulate page 1 having >=40 chars digital text while page 2 & 3 are scanned images
            real_run_cmd = ingest_mod._run_cmd

            def fake_run_cmd(args: list[str], timeout: int = 120) -> tuple[int, str, str]:
                if args and args[0] == "pdftotext":
                    return (
                        0,
                        "MOHELA Cover Letter with more than forty non-whitespace characters of digital text.\x0c\x0c\x0c",
                        "",
                    )
                return real_run_cmd(args, timeout=timeout)

            with mock.patch.object(ingest_mod, "_run_cmd", side_effect=fake_run_cmd):
                mixed_text, mixed_method, mixed_warns = extract_text_with_warnings(scanned_pdf, max_ocr_pages=5)
            self.assertEqual(mixed_method, "pdftotext+tesseract")
            self.assertEqual(mixed_warns, [])
            self.assertIn("Cover Letter", mixed_text)
            self.assertIn("OCR Page 2", mixed_text)
            self.assertIn("OCR Page 3", mixed_text)

            # Evicted iCloud placeholder in inbox must be detected and reported, never silently ignored
            icloud_stub = inbox / ".2026-04-12_evicted_statement.pdf.icloud"
            icloud_stub.write_text("placeholder", encoding="utf-8")
            self.assertEqual(len(discover_icloud_placeholders(inbox)), 1)

            res = ingest_folder(inbox, root=root, max_ocr_pages=2)
            self.assertEqual(res["icloud_placeholders"], [".2026-04-12_evicted_statement.pdf.icloud"])
            self.assertTrue(res["ocr_warnings"])
            self.assertIn("needs_review: OCR truncated", res["ingested"][0]["notes"])

            # Verify flags evicted archived file explicitly
            archived_rel = res["ingested"][0]["archived_path"]
            archived_abs = root / archived_rel
            archived_abs.unlink()
            (archived_abs.parent / f".{archived_abs.name}.icloud").write_text("evicted", encoding="utf-8")
            ver = verify_archive_integrity(root=root)
            self.assertFalse(ver["passed"])
            self.assertEqual(ver["missing_files"][0].get("icloud_evicted"), "yes")

    # 12. sync-nslds-loans preserves prior balances/status/servicers in notes and previous_servicers
    def test_sync_nslds_preserves_prior_values_and_servicer_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            snaps = data / "nslds_snapshots"

            v1_fedloan = SAMPLE_NSLDS_V1.replace("Loan Contact Name:DEPT OF ED/MOHELA", "Loan Contact Name:FEDLOAN SERVICING")
            save_snapshot(parse_nslds_text(v1_fedloan, source_doc_id="DOC-2026-0001"), snaps)
            sync_loans_from_latest_snapshot(snapshots_dir=snaps, data_dir=data)

            save_snapshot(parse_nslds_text(SAMPLE_NSLDS_V2_REGRESSION, source_doc_id="DOC-2026-0002"), snaps)
            sync_loans_from_latest_snapshot(snapshots_dir=snaps, data_dir=data)

            row = read_csv("loans.csv", data_dir=data)[0]
            self.assertEqual(row["current_interest"], "750.00")
            self.assertEqual(row["current_servicer"], "DEPT OF ED/MOHELA")
            self.assertIn("FEDLOAN SERVICING", row["previous_servicers"])
            self.assertIn("500.00 -> 750.00", row["notes"])
            self.assertIn("FEDLOAN SERVICING -> DEPT OF ED/MOHELA", row["notes"])

            # Re-running sync on the same snapshot must not duplicate the history entry
            notes_before = row["notes"]
            sync_loans_from_latest_snapshot(snapshots_dir=snaps, data_dir=data)
            self.assertEqual(read_csv("loans.csv", data_dir=data)[0]["notes"], notes_before)

    # 13. Direct Parent PLUS loans must NOT be marked pslf_eligible_loan=yes
    def test_direct_parent_plus_not_marked_pslf_eligible(self) -> None:
        nslds_plus = """File Source:U.S. DEPARTMENT OF EDUCATION, NATIONAL STUDENT LOAN DATA SYSTEM (NSLDS)
File Request Date:03/15/2026
Loan Type Code:D4
Loan Type Description:DIRECT PLUS PARENT
Loan Award ID:111111111P21G00001
Loan Outstanding Principal Balance:$20,000.00
Loan Type:DIRECT PLUS
Loan Award ID:111111111P22G00002
Loan Outstanding Principal Balance:$15,000.00
Loan Type Code:D3
Loan Type Description:DIRECT PLUS GRADUATE
Loan Award ID:111111111G22G00003
Loan Outstanding Principal Balance:$12,000.00
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            snaps = data / "nslds_snapshots"
            save_snapshot(parse_nslds_text(nslds_plus, source_doc_id="DOC-PLUS"), snaps)
            sync_loans_from_latest_snapshot(snapshots_dir=snaps, data_dir=data)
            by_award = {r["fsa_award_id"]: r for r in read_csv("loans.csv", data_dir=data)}
            self.assertEqual(by_award["111111111P21G00001"]["pslf_eligible_loan"], "no")
            self.assertIn("Consolidation", by_award["111111111P21G00001"]["notes"])
            self.assertEqual(by_award["111111111P22G00002"]["pslf_eligible_loan"], "check")
            self.assertEqual(by_award["111111111G22G00003"]["pslf_eligible_loan"], "yes")

    # 14. Non-ISO dates are flagged by validate_data and do not break overdue checks via string comparison
    def test_non_iso_dates_flagged_and_do_not_break_overdue_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            self.assertIsNone(parse_iso_date("03/10/2099"))
            self.assertIsNone(parse_iso_date("2026-02-30"))
            self.assertEqual(parse_iso_date("2026-03-10"), dt.date(2026, 3, 10))

            write_csv(
                "disputes_log.csv",
                [
                    {
                        "dispute_id": "DISP-FUTURE-BADFMT",
                        "opened_date": "2026-01-01",
                        "agency": "MOHELA",
                        "status": "open",
                        "next_followup_date": "03/10/2099",  # lexicographically < "2026-..."!
                        "summary": "Future follow-up entered in MM/DD/YYYY",
                    },
                    {
                        "dispute_id": "DISP-PAST-VALID",
                        "opened_date": "2026-01-01",
                        "agency": "MOHELA",
                        "status": "open",
                        "next_followup_date": "2020-01-15",
                        "summary": "Actually overdue",
                    },
                    {
                        "dispute_id": "DISP-BAD-CALENDAR",
                        "opened_date": "2026-02-30",
                        "agency": "MOHELA",
                        "status": "open",
                        "next_followup_date": "2099-12-31",
                        "summary": "Invalid calendar date",
                    },
                ],
                data_dir=data,
            )
            warnings = "\n".join(validate_data(root))
            self.assertIn("invalid next_followup_date '03/10/2099'", warnings)
            self.assertIn("invalid opened_date '2026-02-30'", warnings)

            summary = reconcile_all(root=root)
            overdue_alerts = [a for a in summary["alerts"] if a["category"] == "OVERDUE_DISPUTE"]
            self.assertEqual(len(overdue_alerts), 1)
            self.assertIn("DISP-PAST-VALID", overdue_alerts[0]["message"])
            self.assertNotIn("DISP-FUTURE-BADFMT", overdue_alerts[0]["message"])

    # 15. Same-date NSLDS status history entries do not collapse and edits/removals are detected
    def test_nslds_same_date_status_history_does_not_collapse(self) -> None:
        base_same_day = """File Source:U.S. DEPARTMENT OF EDUCATION, NATIONAL STUDENT LOAN DATA SYSTEM (NSLDS)
File Request Date:01/15/2026
Loan Type:DIRECT CONSOLIDATED UNSUBSIDIZED
Loan Award ID:123456789U21G00001
Loan Outstanding Principal Balance:$42,500.00
Loan Status:FB
Loan Status Description:FORBEARANCE
Loan Status Effective Date:08/01/2024
Loan Status:RP
Loan Status Description:IN REPAYMENT
Loan Status Effective Date:08/01/2024
"""
        dropped_one = """File Source:U.S. DEPARTMENT OF EDUCATION, NATIONAL STUDENT LOAN DATA SYSTEM (NSLDS)
File Request Date:02/15/2026
Loan Type:DIRECT CONSOLIDATED UNSUBSIDIZED
Loan Award ID:123456789U21G00001
Loan Outstanding Principal Balance:$42,500.00
Loan Status:RP
Loan Status Description:IN REPAYMENT
Loan Status Effective Date:08/01/2024
"""
        edited_first = base_same_day.replace(
            "File Request Date:01/15/2026", "File Request Date:02/15/2026"
        ).replace("Loan Status:FB\nLoan Status Description:FORBEARANCE", "Loan Status:DA\nLoan Status Description:DEFERRED")

        s1 = parse_nslds_text(base_same_day, source_doc_id="DOC-1")
        s2_drop = parse_nslds_text(dropped_one, source_doc_id="DOC-2")
        s2_edit = parse_nslds_text(edited_first, source_doc_id="DOC-3")

        diff_drop = diff_snapshots(s1, s2_drop)
        self.assertIn(("CRITICAL", "status_history"), {(f["severity"], f["field"]) for f in diff_drop["findings"]})

        diff_edit = diff_snapshots(s1, s2_edit)
        self.assertIn(("CRITICAL", "status_history"), {(f["severity"], f["field"]) for f in diff_edit["findings"]})

    # 16. NSLDS servicer selects Current Servicer contact, never a school or lender listed first
    def test_nslds_servicer_ignores_school_and_lender_contacts(self) -> None:
        nslds_contacts = """File Source:U.S. DEPARTMENT OF EDUCATION, NATIONAL STUDENT LOAN DATA SYSTEM (NSLDS)
File Request Date:03/15/2026
Loan Type:DIRECT UNSUBSIDIZED
Loan Award ID:123456789U21G00001
Loan Outstanding Principal Balance:$10,000.00
Loan Contact Type:Current School
Loan Contact Name:STATE UNIVERSITY
Loan Contact Type:Current Lender
Loan Contact Name:U.S. DEPARTMENT OF EDUCATION
Loan Contact Type:Current Servicer
Loan Contact Name:DEPT OF ED/MOHELA
Loan Type:DIRECT SUBSIDIZED
Loan Award ID:123456789S21G00002
Loan Outstanding Principal Balance:$5,000.00
Loan Contact Type:Current School
Loan Contact Name:STATE UNIVERSITY
Loan Contact Type:Current Lender
Loan Contact Name:U.S. DEPARTMENT OF EDUCATION
"""
        snap = parse_nslds_text(nslds_contacts, source_doc_id="DOC-CONTACTS")
        self.assertEqual(snap["loans"][0]["servicer_name"], "DEPT OF ED/MOHELA")
        self.assertEqual(snap["loans"][1]["servicer_name"], "")

    # 17. AGENTS.md documents the real external gitdir hook path (not a nonexistent local hooks/ dir)
    def test_agents_md_documents_pre_push_hook_without_personal_paths(self) -> None:
        agents_text = (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("pre-push", agents_text)
        self.assertNotIn("/Users/", agents_text)

    # 18. Multi-borrower vaults stay strictly isolated, require explicit -b on mutating CLI ops, and build household reports
    def test_multi_borrower_isolation_and_household_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v_alex = init_borrower_vault("Alex", project_root=root)
            v_jordan = init_borrower_vault("Jordan", project_root=root)
            self.assertEqual(list_borrowers(root), ["alex", "jordan"])
            self.assertEqual(resolve_borrower_vault("JORDAN", root), v_jordan)

            # Ingest distinct documents & NSLDS snapshots into each borrower's vault
            (v_alex / "00_inbox/new/2026-01-15_MyStudentData.txt").write_text(SAMPLE_NSLDS_V1, encoding="utf-8")
            jordan_nslds = SAMPLE_NSLDS_V1.replace("123456789U21G00001", "987654321U21G00099").replace(
                "Loan Outstanding Principal Balance:$42,500.00", "Loan Outstanding Principal Balance:$18,000.00"
            )
            (v_jordan / "00_inbox/new/2026-01-15_MyStudentData.txt").write_text(jordan_nslds, encoding="utf-8")

            ingest_folder(v_alex / "00_inbox/new", root=v_alex)
            ingest_folder(v_jordan / "00_inbox/new", root=v_jordan)
            sync_loans_from_latest_snapshot(v_alex / "data/nslds_snapshots", v_alex / "data")
            sync_loans_from_latest_snapshot(v_jordan / "data/nslds_snapshots", v_jordan / "data")

            alex_loans = read_csv("loans.csv", data_dir=v_alex / "data")
            jordan_loans = read_csv("loans.csv", data_dir=v_jordan / "data")
            self.assertEqual(len(alex_loans), 1)
            self.assertEqual(len(jordan_loans), 1)
            self.assertEqual(alex_loans[0]["fsa_award_id"], "123456789U21G00001")
            self.assertEqual(jordan_loans[0]["fsa_award_id"], "987654321U21G00099")

            # _resolve_targets enforces explicit --borrower on mutating commands when >1 borrower exists
            with self.assertRaises(SystemExit):
                loanctl_mod._resolve_targets(None, require_single=True, project_root=root)
            with self.assertRaises(SystemExit):
                loanctl_mod._resolve_targets("all", require_single=True, project_root=root)
            self.assertEqual(loanctl_mod._resolve_targets("jordan", require_single=True, project_root=root), [("jordan", v_jordan)])
            self.assertEqual(
                loanctl_mod._resolve_targets(None, require_single=False, project_root=root),
                [("alex", v_alex), ("jordan", v_jordan)],
            )

            # Parser accepts -b before or after subcommand
            parser = loanctl_mod.build_parser()
            self.assertEqual(parser.parse_args(["-b", "jordan", "status"]).borrower, "jordan")
            self.assertEqual(parser.parse_args(["status", "-b", "jordan"]).borrower, "jordan")
            self.assertIsNone(parser.parse_args(["status"]).borrower)

            # Household reports combine totals and link both individual dashboards
            summaries = {
                "alex": reconcile_all(root=v_alex),
                "jordan": reconcile_all(root=v_jordan),
            }
            write_reports(summaries["alex"], root=v_alex, borrower_label="Alex")
            write_reports(summaries["jordan"], root=v_jordan, borrower_label="Jordan")
            h_md, h_html = write_household_reports(summaries, root=root)
            md_txt = h_md.read_text(encoding="utf-8")
            html_txt = h_html.read_text(encoding="utf-8")
            self.assertIn("Alex", md_txt)
            self.assertIn("Jordan", md_txt)
            self.assertIn("$61,500.00", md_txt)  # (42500+500) + (18000+500)
            self.assertIn("../borrowers/alex/reports/dashboard.html", html_txt)
            self.assertIn("../borrowers/jordan/reports/dashboard.html", html_txt)



class SecondAuditRegressionTests(unittest.TestCase):
    """Regression tests for issues found in the second December 2026 audit (multi-borrower update)."""

    # 1. Appending a row must not touch existing rows, hand-added columns, or spacing
    def test_append_preserves_existing_bytes_and_extra_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            header = ",".join(SCHEMAS["communications_log.csv"]) + ",my_private_note"
            original = header + "\r\n" + "COMM-1,2026-01-01,MOHELA,phone,outbound,  rep 42  ,,,,called,,,,,keep this\r\n"
            (data / "communications_log.csv").write_text(original, encoding="utf-8", newline="")
            append_csv_row("communications_log.csv", {"comm_id": "COMM-2", "date_time": "2026-01-02"}, data_dir=data)
            after = (data / "communications_log.csv").read_bytes().decode("utf-8")
            self.assertTrue(after.startswith(original))
            rows = read_csv("communications_log.csv", data_dir=data)
            self.assertEqual([r["comm_id"] for r in rows], ["COMM-1", "COMM-2"])
            self.assertEqual(rows[0]["my_private_note"], "keep this")
            self.assertEqual(list(data.glob("*.tmp")), [])

            # A full rewrite (e.g. generate-pslf-grid / sync) keeps the extra column too
            write_csv("communications_log.csv", rows, data_dir=data)
            self.assertEqual(read_csv("communications_log.csv", data_dir=data)[0]["my_private_note"], "keep this")

            # Values for columns the file doesn't have are refused, not silently dropped
            with self.assertRaises(ValueError):
                append_csv_row("communications_log.csv", {"comm_id": "X", "not_a_column": "v"}, data_dir=data)

    def test_malformed_row_is_reported_and_never_rewritten_away(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            header = ",".join(SCHEMAS["status_history.csv"])
            line = "S1,2026-01-01,,LOAN-01,mohela,Forbearance,IBR,100,,admin, covid,no,,\r\n"  # unquoted comma
            (data / "status_history.csv").write_text(header + "\r\n" + line, encoding="utf-8", newline="")
            self.assertTrue(any("more fields than the header" in w for w in validate_data(root)))
            with self.assertRaises(ValueError):
                write_csv("status_history.csv", read_csv("status_history.csv", data_dir=data), data_dir=data)
            append_csv_row("status_history.csv", {"status_event_id": "S2"}, data_dir=data)
            self.assertIn(line, (data / "status_history.csv").read_bytes().decode("utf-8"))

    # 2a. A file already archived for the other borrower is blocked (unless --allow-shared)
    def test_cross_borrower_duplicate_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = init_borrower_vault("alex", project_root=root)
            k = init_borrower_vault("jordan", project_root=root)
            body = "MOHELA Billing Statement\nStatement Date: 03/01/2026\nAmount Due: $250.00\n"
            for v in (a, k):
                (v / "00_inbox/new/2026-03-01_mohela_statement.txt").write_text(body, encoding="utf-8")
            self.assertEqual(ingest_folder(a / "00_inbox/new", root=a)["ingested_count"], 1)

            self.assertEqual(scan_folder(k / "00_inbox/new", root=k)[0]["shared_with"], "alex:DOC-2026-0001")
            res = ingest_folder(k / "00_inbox/new", root=k)
            self.assertEqual(res["ingested_count"], 0)
            self.assertEqual(len(res["blocked"]), 1)
            self.assertIn("alex:DOC-2026-0001", res["blocked"][0]["reason"])
            self.assertTrue((k / "00_inbox/new/2026-03-01_mohela_statement.txt").exists())

            res = ingest_folder(k / "00_inbox/new", root=k, allow_shared=True)
            self.assertEqual(res["ingested_count"], 1)
            self.assertIn("shared document", res["ingested"][0]["notes"])

    # 2b. An NSLDS export with another person's name is blocked once borrower.json is set
    def test_nslds_identity_mismatch_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = init_borrower_vault("alex", project_root=root)
            init_borrower_vault("jordan", project_root=root)
            inbox = a / "00_inbox/new"

            # No profile yet: ingested, but flagged needs_review
            (inbox / "2026-01-15_MyStudentData.txt").write_text(SAMPLE_NSLDS_V1, encoding="utf-8")
            res = ingest_folder(inbox, root=a)
            self.assertEqual(res["ingested_count"], 1)
            self.assertIn("borrower identity not checked", res["ingested"][0]["notes"])

            write_borrower_profile(a, "Jane", "Doe")
            other = SAMPLE_NSLDS_V2_REGRESSION.replace("JANE", "JORDAN").replace("DOE", "OTHER")
            (inbox / "2026-02-15_MyStudentData.txt").write_text(other, encoding="utf-8")
            res = ingest_folder(inbox, root=a)
            self.assertEqual(res["ingested_count"], 0)
            self.assertIn("JORDAN OTHER", res["blocked"][0]["reason"])
            self.assertEqual(len(list((a / "data/nslds_snapshots").glob("*.json"))), 1)

            # Matching name ingests cleanly with no identity note
            (inbox / "2026-02-15_MyStudentData.txt").write_text(SAMPLE_NSLDS_V2_REGRESSION, encoding="utf-8")
            res = ingest_folder(inbox, root=a)
            self.assertEqual(res["ingested_count"], 1)
            self.assertNotIn("identity", res["ingested"][0]["notes"])

    # 3. Same status/plan in different words is not a conflict; real conflicts give one grouped alert
    def test_status_wording_normalized_and_alerts_grouped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            write_csv("loans.csv", [{"loan_id": "LOAN-01", "active_flag": "yes"}], data_dir=data)
            write_csv(
                "status_history.csv",
                [{"status_event_id": "S1", "effective_date": "2024-01-01", "loan_id": "LOAN-01", "source": "mohela",
                  "loan_status": "In Repayment", "repayment_plan": "IBR", "counts_for_pslf": "yes"}],
                data_dir=data,
            )
            rows = [{"year_month": f"2024-{m:02d}", "loan_id": "LOAN-01", "loan_status": "RP",
                     "repayment_plan": "Income-Based Repayment", "fsa_reported_status": "qualifying",
                     "expected_pslf_status": "qualifying"} for m in range(1, 13)]
            write_csv("pslf_monthly_tracker.csv", rows, data_dir=data)
            s = reconcile_all(root=root)
            self.assertEqual([a for a in s["alerts"] if a["category"] == "STATUS_TRACKER_MISMATCH"], [])
            self.assertEqual(s["kpis"]["discrepancy_month_rows"], 0)

            # Unrecognized wording is not compared
            for r in rows:
                r["repayment_plan"] = "Some New Plan"
            write_csv("pslf_monthly_tracker.csv", rows, data_dir=data)
            self.assertEqual(reconcile_all(root=root)["kpis"]["discrepancy_month_rows"], 0)

            # A real conflict (forbearance in tracker) for 12 months -> 12 flagged months, ONE alert
            for r in rows:
                r["repayment_plan"] = "IBR"
                r["loan_status"] = "Administrative Forbearance"
            write_csv("pslf_monthly_tracker.csv", rows, data_dir=data)
            s = reconcile_all(root=root)
            st = [a for a in s["alerts"] if a["category"] == "STATUS_TRACKER_MISMATCH"]
            self.assertEqual(len(st), 1)
            self.assertIn("12 month(s): 2024-01..2024-12", st[0]["message"])
            self.assertEqual(s["kpis"]["discrepancy_month_rows"], 12)

    # 4. Existing archive files, extracted text, and snapshots are never overwritten
    def test_ingest_never_overwrites_existing_archive_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            inbox = root / "00_inbox/new"
            src = inbox / "2026-04-01_mohela_statement.txt"
            src.write_text("MOHELA Billing Statement\nStatement Date: 04/01/2026\nAmount Due: $100.00\n", encoding="utf-8")
            proposed = scan_folder(inbox, root=root)[0]["proposed_filename"]
            orphan = root / "archive/mohela" / proposed
            orphan.write_text("orphan from an earlier run", encoding="utf-8")

            res = ingest_folder(inbox, root=root)
            self.assertEqual(res["ingested_count"], 0)
            self.assertIn("refusing to overwrite", res["blocked"][0]["reason"])
            self.assertEqual(orphan.read_text(encoding="utf-8"), "orphan from an earlier run")
            self.assertTrue(src.exists())

            with self.assertRaises(FileExistsError):
                ingest_mod._atomic_copy_file(src, orphan)
            snap = parse_nslds_text(SAMPLE_NSLDS_V1, source_doc_id="DOC-1")
            save_snapshot(snap, root / "data/nslds_snapshots")
            with self.assertRaises(FileExistsError):
                save_snapshot(snap, root / "data/nslds_snapshots")

    # 5. With borrower vaults present, library calls without an explicit path are refused
    def test_missing_root_is_refused_in_multi_borrower_layout(self) -> None:
        import common as common_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_borrower_vault("alex", project_root=root)
            with mock.patch.object(common_mod, "PROJECT_ROOT", root):
                with self.assertRaises(ValueError):
                    read_csv("loans.csv")
                with self.assertRaises(ValueError):
                    reconcile_all()
                with self.assertRaises(ValueError):
                    ingest_folder(Path("/nonexistent"))

    # 6. Full CSV rewrites (generate-pslf-grid, sync-nslds-loans) preserve existing cell whitespace
    def test_full_rewrites_preserve_existing_whitespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            snaps = data / "nslds_snapshots"

            write_csv(
                "loans.csv",
                [
                    {
                        "loan_id": "LOAN-01",
                        "loan_label": "  My Spaced Label  ",
                        "fsa_award_id": "OTHER-LOAN",
                        "active_flag": "yes",
                        "notes": "  keep exact spacing  ",
                    }
                ],
                data_dir=data,
            )
            save_snapshot(parse_nslds_text(SAMPLE_NSLDS_V1, source_doc_id="DOC-WS"), snaps)
            sync_loans_from_latest_snapshot(snapshots_dir=snaps, data_dir=data)
            raw_loans = read_csv("loans.csv", data_dir=data, preserve_whitespace=True)
            loan1 = next(r for r in raw_loans if r["loan_id"].strip() == "LOAN-01")
            self.assertEqual(loan1["loan_label"], "  My Spaced Label  ")
            self.assertEqual(loan1["notes"], "  keep exact spacing  ")

            write_csv(
                "pslf_monthly_tracker.csv",
                [
                    {
                        "year_month": "2026-01",
                        "loan_id": "LOAN-01",
                        "notes": "  manual alignment note  ",
                    }
                ],
                data_dir=data,
            )
            generate_pslf_grid("2026-01", "2026-03", loan_ids=["LOAN-01"], root=root)
            raw_pslf = read_csv("pslf_monthly_tracker.csv", data_dir=data, preserve_whitespace=True)
            jan = next(r for r in raw_pslf if r["year_month"].strip() == "2026-01")
            self.assertEqual(jan["notes"], "  manual alignment note  ")
            self.assertEqual(len(raw_pslf), 3)

    # 7. MOHELA-vs-FSA and payment-vs-tracker alerts are grouped with compressed month ranges
    def test_mohela_fsa_and_payment_tracker_alerts_are_grouped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            write_csv("loans.csv", [{"loan_id": "LOAN-01", "active_flag": "yes"}], data_dir=data)

            tracker_rows = [
                {
                    "year_month": f"2025-{m:02d}",
                    "loan_id": "LOAN-01",
                    "mohela_reported_status": "qualifying",
                    "fsa_reported_status": "ineligible",
                    "discrepancy_flag": "none",
                }
                for m in range(1, 7)
            ] + [
                {
                    "year_month": f"2025-{m:02d}",
                    "loan_id": "LOAN-01",
                    "payment_made": "no",
                    "fsa_reported_status": "unknown",
                    "discrepancy_flag": "none",
                }
                for m in range(7, 13)
            ]
            write_csv("pslf_monthly_tracker.csv", tracker_rows, data_dir=data)

            pay_rows = [
                {
                    "payment_id": f"PAY-2025-{m:02d}",
                    "payment_date": f"2025-{m:02d}-05",
                    "billing_period": f"2025-{m:02d}",
                    "loan_id": "LOAN-01",
                    "amount_paid": "200.00",
                    "bank_confirmed": "yes",
                    "servicer_posted": "yes",
                }
                for m in range(7, 13)
            ]
            write_csv("payments_ledger.csv", pay_rows, data_dir=data)

            s = reconcile_all(root=root)
            mf_alerts = [a for a in s["alerts"] if a["category"] == "PSLF_MOHELA_FSA_MISMATCH"]
            pt_alerts = [a for a in s["alerts"] if a["category"] == "PAYMENT_TRACKER_MISMATCH"]
            self.assertEqual(len(mf_alerts), 1)
            self.assertIn("6 month(s): 2025-01..2025-06", mf_alerts[0]["message"])
            self.assertEqual(len(pt_alerts), 1)
            self.assertIn("6 month(s): 2025-07..2025-12", pt_alerts[0]["message"])
            self.assertEqual(s["kpis"]["discrepancy_month_rows"], 12)


class WebUITests(unittest.TestCase):
    """Tests for the localhost-only audit web app (scripts/web_ui.py)."""

    def test_refuses_non_loopback_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_borrower_vault("alex", project_root=root)
            with self.assertRaises(ValueError):
                web_ui_mod.create_server(project_root=root, host="0.0.0.0", port=0)

    def test_household_borrower_detail_path_jail_and_metadata_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v_alex = init_borrower_vault("alex", project_root=root)
            v_jordan = init_borrower_vault("jordan", project_root=root)

            (v_alex / "00_inbox/new/2026-01-15_MyStudentData.txt").write_text(SAMPLE_NSLDS_V1, encoding="utf-8")
            (v_alex / "00_inbox/new/2026-02-01_mohela_statement.txt").write_text(
                "MOHELA Billing Statement\nStatement Date: 02/01/2026\nAmount Due: $250.00\n",
                encoding="utf-8",
            )
            ingest_folder(v_alex / "00_inbox/new", root=v_alex)
            sync_loans_from_latest_snapshot(v_alex / "data/nslds_snapshots", v_alex / "data")

            manifest = read_csv("document_manifest.csv", data_dir=v_alex / "data")
            mohela_doc = next(m for m in manifest if m["source"] == "mohela")
            doc_id = mohela_doc["doc_id"]

            append_csv_row(
                "pslf_monthly_tracker.csv",
                {
                    "year_month": "2026-02",
                    "loan_id": "LOAN-01",
                    "fsa_reported_status": "ineligible",
                    "expected_pslf_status": "qualifying",
                    "evidence_doc_ids": doc_id,
                },
                data_dir=v_alex / "data",
            )

            hh = web_ui_mod.get_household_payload(root)
            self.assertEqual([b["id"] for b in hh["borrowers"]], ["alex", "jordan"])
            self.assertEqual(hh["totals"]["active_loan_count"], 1)
            self.assertEqual(hh["totals"]["total_documents"], 2)

            ov = web_ui_mod.get_borrower_payload(root, "alex")
            self.assertEqual(len(ov["nslds_snapshots"]), 1)
            self.assertEqual(len(ov["pslf_rows"]), 1)

            det = web_ui_mod.get_document_detail(root, "alex", doc_id)
            self.assertEqual(det["sha_status"], "verified")
            self.assertIn("Amount Due: $250.00", det["extracted_text"])
            self.assertIn("pslf_monthly_tracker.csv", det["citations"])

            fpath, ctype = web_ui_mod.resolve_document_file(root, "alex", doc_id)
            self.assertTrue(fpath.exists())
            self.assertTrue(ctype.startswith("text/plain"))

            # Valid metadata audit update succeeds and persists atomically
            updated = web_ui_mod.update_document_metadata(
                root,
                "alex",
                doc_id,
                {"review_status": "verified", "document_date": "2026-02-01", "notes": "Checked against PDF"},
            )
            self.assertEqual(updated["review_status"], "verified")
            self.assertEqual(updated["notes"], "Checked against PDF")

            # Immutable fields, invalid enums, and non-ISO dates are rejected
            with self.assertRaises(ValueError):
                web_ui_mod.update_document_metadata(root, "alex", doc_id, {"sha256": "0" * 64})
            with self.assertRaises(ValueError):
                web_ui_mod.update_document_metadata(root, "alex", doc_id, {"review_status": "bogus"})
            with self.assertRaises(ValueError):
                web_ui_mod.update_document_metadata(root, "alex", doc_id, {"document_date": "02/01/2026"})

            # Path traversal outside archive/ is blocked even if manifest is tampered
            rows = read_csv("document_manifest.csv", data_dir=v_alex / "data")
            rows[0]["archived_path"] = "data/loans.csv"
            write_csv("document_manifest.csv", rows, data_dir=v_alex / "data")
            with self.assertRaises(FileNotFoundError):
                web_ui_mod.resolve_document_file(root, "alex", rows[0]["doc_id"])

            # Jordan's vault remains completely empty/isolated
            jordan_ov = web_ui_mod.get_borrower_payload(root, "jordan")
            self.assertEqual(jordan_ov["summary"]["kpis"]["total_documents"], 0)
            self.assertEqual(v_jordan.name, "jordan")

    def test_http_server_csrf_and_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v_alex = init_borrower_vault("alex", project_root=root)
            init_borrower_vault("jordan", project_root=root)
            (v_alex / "00_inbox/new/2026-03-01_mohela_statement.txt").write_text(
                "MOHELA Billing Statement\nStatement Date: 03/01/2026\nAmount Due: $125.00\n",
                encoding="utf-8",
            )

            app = web_ui_mod.AuditApp(project_root=root)
            token = app.csrf_token
            LOCAL = {"Host": "127.0.0.1:8765"}

            # Index HTML embeds CSRF token and sets nosniff
            status, hdrs, html_bytes = app.handle_request("GET", "/", LOCAL)
            self.assertEqual(status, 200)
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
            self.assertIn(token, html_bytes.decode("utf-8"))

            # POST without CSRF token -> 403 Forbidden
            st, _, _ = app.handle_request("POST", "/api/borrowers/alex/actions/verify", dict(LOCAL), b"{}")
            self.assertEqual(st, 403)

            # POST with evil Origin header -> 403 Forbidden even with valid token
            st, _, _ = app.handle_request(
                "POST",
                "/api/borrowers/alex/actions/verify",
                {**LOCAL, "X-Loanctl-Token": token, "Origin": "https://evil.example"},
                b"{}",
            )
            self.assertEqual(st, 403)

            # POST ingest with valid token succeeds
            st, _, body = app.handle_request(
                "POST",
                "/api/borrowers/alex/actions/ingest",
                {**LOCAL, "X-Loanctl-Token": token, "Origin": "http://127.0.0.1:8765"},
                json.dumps({"inbox": "new"}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["result"]["ingested_count"], 1)
            doc_id = payload["result"]["ingested"][0]["doc_id"]

            # GET file endpoint serves archived document inline
            st, fhdrs, fbytes = app.handle_request("GET", f"/api/borrowers/alex/docs/{doc_id}/file", {**LOCAL, "X-Loanctl-Token": token})
            self.assertEqual(st, 200)
            self.assertIn("inline;", fhdrs.get("Content-Disposition", ""))
            self.assertIn("Amount Due: $125.00", fbytes.decode("utf-8"))

            # POST document audit update via HTTP validates and saves
            st, _, _ = app.handle_request(
                "POST",
                f"/api/borrowers/alex/docs/{doc_id}",
                {**LOCAL, "X-Loanctl-Token": token},
                json.dumps({"review_status": "verified", "document_date": "2026-03-01"}).encode("utf-8"),
            )
            self.assertEqual(st, 200)

            st_bad, _, _ = app.handle_request(
                "POST",
                f"/api/borrowers/alex/docs/{doc_id}",
                {**LOCAL, "X-Loanctl-Token": token},
                json.dumps({"document_date": "03/01/2026"}).encode("utf-8"),
            )
            self.assertEqual(st_bad, 400)

            # POST verify returns clean integrity check
            st_v, _, vbody = app.handle_request(
                "POST",
                "/api/borrowers/alex/actions/verify",
                {**LOCAL, "X-Loanctl-Token": token},
                b"{}",
            )
            self.assertEqual(st_v, 200)
            self.assertTrue(json.loads(vbody.decode("utf-8"))["ok"])



class WebUISecurityRegressionTests(unittest.TestCase):
    """Regression tests for the final December 2026 audit of the localhost web UI."""

    def _setup(self, tmp: str):
        root = Path(tmp)
        a = init_borrower_vault("alex", project_root=root)
        init_borrower_vault("jordan", project_root=root)
        inbox = a / "00_inbox/new"
        (inbox / "2026-03-01_mohela_statement.txt").write_text(
            "MOHELA Billing Statement\nStatement Date: 03/01/2026\nAmount Due: $250.00\nSSN ***-**-1234\n", encoding="utf-8"
        )
        (inbox / "2026-03-02_mohela_page.html").write_text(
            "<html><script>fetch('/')</script>MOHELA account</html>", encoding="utf-8"
        )
        (inbox / "2026-03-03_mohela_letter.pdf").write_bytes(b"%PDF-1.4 fake")
        ingest_folder(inbox, root=root / "borrowers" / "alex")
        manifest = read_csv("document_manifest.csv", data_dir=a / "data")
        by_ext = {m["file_ext"]: m["doc_id"] for m in manifest}
        return root, a, web_ui_mod.AuditApp(project_root=root), by_ext

    # 1. DNS rebinding: non-loopback (or missing) Host gets nothing, not even the page/token
    def test_non_loopback_host_is_refused_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, a, app, ids = self._setup(tmp)
            tok = app.csrf_token
            detail = f"/api/borrowers/alex/docs/{ids['txt']}/detail"
            for host in ("evil.example:8765", "evil.example", "127.0.0.1.evil.example:8765", ""):
                hdrs = {"Host": host, "X-Loanctl-Token": tok} if host else {"X-Loanctl-Token": tok}
                for method, path in (("GET", "/"), ("GET", "/api/household"), ("GET", detail)):
                    st, _, body = app.handle_request(method, path, hdrs)
                    self.assertEqual(st, 403, (host, path))
                    self.assertNotIn(tok, body.decode("utf-8"))
                    self.assertNotIn("SSN", body.decode("utf-8"))
            for host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765"):
                st, _, _ = app.handle_request("GET", detail, {"Host": host, "X-Loanctl-Token": tok})
                self.assertEqual(st, 200, host)

    def test_api_reads_require_session_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, a, app, ids = self._setup(tmp)
            local = {"Host": "127.0.0.1:8765"}
            self.assertEqual(app.handle_request("GET", "/api/household", local)[0], 403)
            self.assertEqual(app.handle_request("GET", "/api/household", {**local, "X-Loanctl-Token": "nope"})[0], 403)
            st, _, body = app.handle_request(
                "GET", f"/api/borrowers/alex/docs/{ids['pdf']}/detail", {**local, "X-Loanctl-Token": app.csrf_token}
            )
            file_url = json.loads(body)["file_url"]
            self.assertIn("?t=", file_url)
            self.assertEqual(app.handle_request("GET", file_url, local)[0], 200)  # <iframe>/<img> path
            self.assertEqual(app.handle_request("GET", file_url.split("?")[0], local)[0], 403)

    # 2. Archived HTML never renders as a live page; strict CSP on the app and on files
    def test_archived_files_served_inert_with_csp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, a, app, ids = self._setup(tmp)
            h = {"Host": "127.0.0.1:8765", "X-Loanctl-Token": app.csrf_token}
            st, hdrs, _ = app.handle_request("GET", f"/api/borrowers/alex/docs/{ids['html']}/file", h)
            self.assertEqual(st, 200)
            self.assertEqual(hdrs["Content-Type"], "text/plain; charset=utf-8")
            self.assertIn("sandbox", hdrs["Content-Security-Policy"])
            st, hdrs, _ = app.handle_request("GET", f"/api/borrowers/alex/docs/{ids['pdf']}/file", h)
            self.assertEqual(hdrs["Content-Type"], "application/pdf")
            st, hdrs, _ = app.handle_request("GET", "/", {"Host": "127.0.0.1:8765"})
            csp = hdrs["Content-Security-Policy"]
            self.assertIn("connect-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("default-src 'none'", csp)

    # 3. A UI edit and a concurrent append (another thread) both survive
    def test_metadata_edit_does_not_lose_concurrent_append(self) -> None:
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root, a, app, ids = self._setup(tmp)
            data = a / "data"
            real_read = web_ui_mod.read_csv
            read_done = threading.Event()

            def slow_read(*args, **kwargs):
                rows = real_read(*args, **kwargs)
                read_done.set()
                time.sleep(0.4)  # widen the read-modify-write window
                return rows

            def appender():
                read_done.wait(5)
                append_csv_row(
                    "document_manifest.csv",
                    {"doc_id": "DOC-2026-0099", "sha256": "f" * 64, "archived_path": "archive/mohela/x.pdf"},
                    data_dir=data,
                )

            t = threading.Thread(target=appender)
            with mock.patch.object(web_ui_mod, "read_csv", slow_read):
                t.start()
                web_ui_mod.update_document_metadata(root, "alex", ids["txt"], {"review_status": "cataloged"})
            t.join(5)
            rows = {r["doc_id"]: r for r in read_csv("document_manifest.csv", data_dir=data)}
            self.assertIn("DOC-2026-0099", rows)
            self.assertEqual(rows[ids["txt"]]["review_status"], "cataloged")

    def test_vault_lock_is_reentrant_and_cross_process(self) -> None:
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            with vault_lock(data):
                with vault_lock(data):  # nested: must not deadlock
                    append_csv_row("communications_log.csv", {"comm_id": "C1"}, data_dir=data)

            marker = Path(tmp) / "held"
            code = (
                "import sys,time; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from common import vault_lock\n"
                "with vault_lock(Path(sys.argv[2])):\n    Path(sys.argv[3]).write_text('x'); time.sleep(1.0)\n"
            )
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            proc = subprocess.Popen(
                [sys.executable, "-c", code, str(PROJECT_ROOT / "scripts"), str(data), str(marker)], env=env
            )
            for _ in range(100):
                if marker.exists():
                    break
                time.sleep(0.05)
            start = time.monotonic()
            append_csv_row("communications_log.csv", {"comm_id": "C2"}, data_dir=data)
            waited = time.monotonic() - start
            proc.wait(10)
            self.assertGreater(waited, 0.5)
            self.assertEqual([r["comm_id"] for r in read_csv("communications_log.csv", data_dir=data)], ["C1", "C2"])

    # 4. Values passed into inline handlers can't break out of the JS string
    def test_inline_handler_arguments_are_js_safe(self) -> None:
        import shutil
        import subprocess

        html = (PROJECT_ROOT / "scripts/ui_static/index.html").read_text(encoding="utf-8")
        self.assertNotIn("'${esc(", html)
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        fns = html[html.index("function esc(v)") : html.index("function fmtMoney")]
        payload = "x');alert(1);//\"</button><img src=x onerror=alert(2)>"
        js = (
            fns
            + "const attr = jsArg(" + json.dumps(payload) + ");"
            # Browser behavior: decode HTML entities in the attribute, then run it as JS
            + "const decoded = attr.replace(/&quot;/g,'\"').replace(/&#39;/g,\"'\").replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&');"
            + "let got; function f(v){got=v;} eval('f(' + decoded + ')');"
            + "if (/[\"<>]/.test(attr)) throw new Error('unescaped char in attribute');"
            + "if (got !== " + json.dumps(payload) + ") throw new Error('mismatch'); console.log('ok');"
        )
        out = subprocess.run([node, "-e", js], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "ok", out.stderr)

    # 5. vault_lock falls back cleanly to system temp dir if ~/.local/share is unwritable (e.g. sandboxed runs)
    def test_vault_lock_falls_back_when_external_dir_unwritable(self) -> None:
        import common as common_mod

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            unwritable = Path("/dev/null/cannot-create-locks")
            with mock.patch.object(common_mod, "EXTERNAL_DATA_DIR", unwritable):
                with vault_lock(data):
                    append_csv_row("communications_log.csv", {"comm_id": "C-FALLBACK"}, data_dir=data)
            rows = read_csv("communications_log.csv", data_dir=data)
            self.assertEqual([r["comm_id"] for r in rows], ["C-FALLBACK"])



    # 6. Public CLI doctor and init pre-push hook installation
    def test_doctor_and_init_pre_push_hook(self) -> None:
        import subprocess

        checks = loanctl_mod.run_doctor_checks()
        self.assertIn("python3", checks)
        self.assertTrue(checks["python3"]["ok"])
        self.assertIn("pdftotext", checks)
        self.assertIn("tesseract", checks)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            hook = loanctl_mod.install_pre_push_hook(repo)
            self.assertIsNotNone(hook)
            assert hook is not None
            self.assertTrue(hook.exists())
            self.assertIn("ALLOW_SENSITIVE_PUSH", hook.read_text(encoding="utf-8"))
            self.assertTrue(os.access(hook, os.X_OK))


class UIReviewRegressionTests(unittest.TestCase):
    """Fixes from the live UI review (2026-12-20)."""

    # 1. "Expiration Date" (OMB form expiry) and "Update" must not be read as the document date
    def test_date_inference_skips_expiration_due_and_future_dates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "AlexSamplePSLF.pdf"
            f.write_text("x")
            text = "OMB No. 1845-0110\nForm Approved\nExpiration Date: 01/31/2027\nPSLF Form\nDate: 10/06/2026\n"
            self.assertEqual(infer_document_date(f, text), "2026-10-06")
            # Only an expiration date -> blank (needs review), never the expiry
            self.assertEqual(infer_document_date(f, "Expiration Date: 01/31/2027\n"), "")
            # A due date is not the statement date
            self.assertEqual(infer_document_date(f, "Payment Due Date: 01/01/2027\nStatement Date: 12/04/2026"), "2026-12-04")
            # 'Update' contains 'date' but is not a date label
            self.assertEqual(infer_document_date(f, "Qualifying Payment Update 03/01/2026"), "")
            # Future dates are never the document date
            self.assertEqual(infer_document_date(f, "Date: 01/01/2099"), "")

    # 2. Many payments with the same problem on one loan become ONE alert, not one per payment
    def test_payment_anomaly_alerts_are_grouped_per_loan_and_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            data = root / "data"
            write_csv("loans.csv", [{"loan_id": "LOAN-01", "active_flag": "yes"}], data_dir=data)
            pays = [
                {"payment_id": f"PAY-{m:04d}", "payment_date": f"2026-{m:02d}-01", "loan_id": "LOAN-01",
                 "amount_billed": "100.00", "amount_paid": "100.00", "pslf_counted": "no"}
                for m in range(1, 7)
            ]
            pays.append({"payment_id": "PAY-0099", "payment_date": "2026-08-01", "loan_id": "LOAN-01",
                         "amount_billed": "100.00", "amount_paid": "40.00"})
            write_csv("payments_ledger.csv", pays, data_dir=data)
            s = reconcile_all(root=root)
            pa = [a for a in s["alerts"] if a["category"] == "PAYMENT_ANOMALY"]
            self.assertEqual(len(pa), 2, pa)
            grouped = [a for a in pa if "6 payment(s)" in a["message"]]
            self.assertEqual(len(grouped), 1)
            self.assertIn("2026-01..2026-06", grouped[0]["message"])
            self.assertIn("PAY-0001", grouped[0]["message"])
            # Underpayment keeps its own alert with the amounts
            self.assertTrue(any("PAY-0099" in a["message"] and "$40.00<$100.00" in a["message"] for a in pa))
            # Per-payment detail is still available to the UI
            self.assertEqual(len(s["payment_anomalies"]), 7)

    # 3. KPI exposes the NSLDS count for active loans so the UI can label tracker vs NSLDS numbers
    def test_kpis_include_nslds_count_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_temp_workspace(root)
            s = reconcile_all(root=root)
            self.assertIn("max_nslds_matched_active", s["kpis"])
            self.assertIsNone(s["kpis"]["max_nslds_matched_active"])

    # 4. Every function an inline handler calls must be a GLOBAL function. One misplaced edit nested
    #    them inside selectTab(), which blanked the whole page; evaluate the real script to catch that.
    def test_inline_handlers_call_global_functions(self) -> None:
        import shutil
        import subprocess

        html = (PROJECT_ROOT / "scripts/ui_static/index.html").read_text(encoding="utf-8")
        script = html[html.index("<script>") + len("<script>") : html.index("</script>")]
        called = set(re.findall(r'\bon(?:click|change|input|submit)="(\w+)\(', html))
        called |= {"onGlobalKey", "renderAlertGroups", "renderDocQueue", "renderDocPane", "defaultLoanId", "renderJsonDocument"}
        # Opening a different document resets the preview to the original file
        body = script[script.index("async function loadDocDetail(") :]
        body = body[: body.index("\n}\n")]
        self.assertIn('state.previewTab = "file"', body)
        # The search box is built once and only the queue re-renders on input
        self.assertRegex(script, r"function onDocSearch\(q\) \{\s*state\.docSearch = q;\s*renderDocQueue\(\);")

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        stub = (
            "const el = () => ({ addEventListener(){}, classList: { toggle(){}, add(){}, remove(){} }, innerHTML: '', "
            "querySelector: () => null, querySelectorAll: () => [], textContent: '', className: '' });"
            "globalThis.document = { querySelectorAll: () => [], getElementById: el, addEventListener(){} };"
            "globalThis.fetch = async () => ({ ok: false, status: 500, json: async () => ({}), text: async () => '' });"
            "globalThis.CSS = { escape: x => x };"
        )
        check = (
            "const names = " + json.dumps(sorted(called)) + ";"
            "const bad = names.filter(n => typeof globalThis[n] !== 'function');"
            "console.log(JSON.stringify(bad));"
        )
        runner = (
            "const vm = require('vm');" + stub
            + "vm.runInThisContext(" + json.dumps(script) + ");"
            + "setTimeout(() => {" + check + "}, 50);"
        )
        out = subprocess.run([node, "-e", runner], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "[]", out.stdout + out.stderr)

    # 5. MOHELA JSON captures prepend a whole-row cell; the preview drops it so columns line up
    def test_json_preview_aligns_mohela_capture_rows(self) -> None:
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        html = (PROJECT_ROOT / "scripts/ui_static/index.html").read_text(encoding="utf-8")
        script = html[html.index("<script>") + len("<script>") : html.index("</script>")]
        fns = script[script.index("function esc(v)") : script.index("function fmtMoney")]
        fns += script[script.index("function cleanCell(") : script.index("function docKind(")]
        sample = {"url": "https://example.invalid/x", "tables": [{"headers": ["Date", "Loan", "Total"],
                  "rows": [["Hide more information\n 12/01/2026 \n 1-01 \n -$55.56", "12/01/2026", "1-01", "-$55.56"]]}]}
        js = fns + "const h = renderJsonDocument(" + json.dumps(sample) + ");" \
            "const row = h.split('<tbody>')[1].split('</tr>')[0];" \
            "console.log(row.includes('<td>12/01/2026</td><td>1-01</td><td>-$55.56</td>') && !row.includes('Hide') ? 'ok' : row);"
        out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "ok", out.stdout + out.stderr)

if __name__ == "__main__":
    unittest.main()

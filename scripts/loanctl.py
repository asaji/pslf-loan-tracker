#!/usr/bin/env python3
"""Unified CLI for Student Loan & PSLF Records Management (FSA & MOHELA), with multi-borrower vaults."""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_report import export_dispute_packet, write_household_reports, write_reports
from common import (
    DISPUTES_DIR,
    ENUMS,
    PROJECT_ROOT,
    append_csv_row,
    init_borrower_vault,
    read_borrower_profile,
    write_borrower_profile,
    list_borrowers,
    next_sequential_id,
    read_csv,
    relpath_str,
    resolve_borrower_vault,
    slugify,
    today_iso,
    validate_data,
    vault_lock,
    verify_archive_integrity,
)
from ingest import discover_files, discover_icloud_placeholders, ingest_folder, scan_folder
from nslds_parser import run_nslds_diff, sync_loans_from_latest_snapshot
from reconcile import generate_pslf_grid, reconcile_all
from web_ui import run_ui


def _resolve_targets(
    borrower_arg: str | None,
    *,
    require_single: bool = False,
    allow_all_flag: bool = True,
    project_root: Path = PROJECT_ROOT,
) -> list[tuple[str, Path]]:
    borrowers = list_borrowers(project_root)
    if not borrowers:
        return [("", project_root)]

    if borrower_arg and borrower_arg.strip().lower() != "all":
        try:
            vault = resolve_borrower_vault(borrower_arg, project_root)
        except ValueError as exc:
            raise SystemExit(f"Error: {exc}") from exc
        return [(vault.name, vault)]

    if borrower_arg and borrower_arg.strip().lower() == "all":
        if require_single or not allow_all_flag:
            raise SystemExit(
                f"Error: --borrower all is not allowed for this command. Specify one borrower: {', '.join(borrowers)}."
            )
        return [(bid, project_root / "borrowers" / bid) for bid in borrowers]

    # borrower_arg is None
    if require_single:
        if len(borrowers) == 1:
            bid = borrowers[0]
            return [(bid, project_root / "borrowers" / bid)]
        raise SystemExit(
            f"Error: Multiple borrowers exist ({', '.join(borrowers)}). "
            f"Specify --borrower <name> (e.g. -b {borrowers[0]})."
        )
    return [(bid, project_root / "borrowers" / bid) for bid in borrowers]


def _resolve_inbox(vault: Path, inbox: str | None, source_dir: str | None) -> list[Path]:
    if source_dir:
        return [Path(source_dir).expanduser().resolve()]
    inbox_dir = vault / "00_inbox"
    if inbox == "new":
        return [inbox_dir / "new"]
    if inbox == "backlog":
        return [inbox_dir / "backlog"]
    return [inbox_dir / "new", inbox_dir / "backlog"]


def _label(bid: str) -> str:
    return bid.title() if bid else ""


def cmd_borrowers(args: argparse.Namespace) -> int:
    borrowers = list_borrowers(PROJECT_ROOT)
    if not borrowers:
        print("Single-borrower layout at repository root (no borrowers/ vaults configured).")
        return 0
    print(f"Configured borrowers ({len(borrowers)}):")
    for bid in borrowers:
        print(f"  - {bid}  (borrowers/{bid}/)")
    return 0


def cmd_add_borrower(args: argparse.Namespace) -> int:
    try:
        vault = init_borrower_vault(args.name, project_root=PROJECT_ROOT)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Initialized borrower vault '{vault.name}' at {relpath_str(vault)}")
    return 0


def cmd_set_identity(args: argparse.Namespace) -> int:
    bid, vault = _resolve_targets(args.borrower, require_single=True)[0]
    write_borrower_profile(vault, args.first, args.last)
    prof = read_borrower_profile(vault)
    print(
        f"[{bid or 'default'}] NSLDS identity set to {prof['nslds_first_name']} {prof['nslds_last_name']} "
        f"({relpath_str(vault / 'borrower.json')})"
    )
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    targets = _resolve_targets(args.borrower, require_single=bool(args.source_dir))
    total = 0
    dups = 0
    for bid, vault in targets:
        prefix = f"[{bid}] " if bid else ""
        for d in _resolve_inbox(vault, args.inbox, args.source_dir):
            items = scan_folder(d, root=vault)
            evicted = discover_icloud_placeholders(d)
            print(f"\n=== {prefix}Scan: {d} ({len(items)} supported files) ===")
            for it in items:
                total += 1
                dup_note = f" [DUPLICATE of {it['duplicate_of']}]" if it["duplicate_of"] else ""
                if it["duplicate_of"]:
                    dups += 1
                print(
                    f"  - {it['relative_path']} -> {it['proposed_filename']} "
                    f"({it['size_bytes']:,} B){dup_note}"
                )
                if it.get("shared_with"):
                    print(f"    !! ALREADY ARCHIVED FOR ANOTHER BORROWER: {it['shared_with']} (ingest will skip it)")
                if it.get("identity_check") and not it["identity_check"].startswith("match"):
                    print(f"    !! IDENTITY: {it['identity_check']}")
            for p in evicted:
                print(f"  !! EVICTED ICLOUD PLACEHOLDER (not downloaded locally): {relpath_str(p, d)}")
                print("     Download it in Finder (or run `brctl download`) before ingesting.")
    print(f"\nSummary: {total} files found, {dups} exact duplicates, {total - dups} ready to ingest.")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    # Require explicit -b <name> (or -b all when ingesting each borrower's own inbox) if multiple borrowers exist
    if args.source_dir:
        targets = _resolve_targets(args.borrower, require_single=True, allow_all_flag=False)
    elif args.borrower and args.borrower.strip().lower() == "all":
        targets = _resolve_targets("all", require_single=False)
    else:
        targets = _resolve_targets(args.borrower, require_single=True)

    copy_only = args.copy or bool(args.source_dir)
    tags = [t.strip() for t in (args.tag or []) if t.strip()]
    any_blocked = False

    for bid, vault in targets:
        btag = f"[{bid}] " if bid else ""
        for d in _resolve_inbox(vault, args.inbox, args.source_dir):
            dir_tags = list(tags)
            if d.name == "backlog" and "backlog" not in dir_tags:
                dir_tags.append("backlog")
            res = ingest_folder(
                source_dir=d,
                root=vault,
                copy_only=copy_only,
                source_override=args.source,
                doc_type_override=args.doc_type,
                extra_tags=dir_tags,
                dry_run=args.dry_run,
                allow_shared=args.allow_shared,
                allow_identity_mismatch=args.allow_identity_mismatch,
            )
            mode = "DRY-RUN" if args.dry_run else ("COPIED" if copy_only else "MOVED")
            print(
                f"{btag}[{mode}] {d}: ingested={res['ingested_count']}, "
                f"skipped_duplicates={res['skipped_duplicate_count']}, "
                f"nslds_snapshots={len(res['nslds_snapshots_created'])}"
            )
            for rec in res["ingested"]:
                print(
                    f"  + {rec['doc_id']} | {rec['source']}/{rec['doc_type']} | "
                    f"{rec['document_date']} | {rec['ocr_method']} ({rec['text_chars']} chars) | {rec['archived_path']}"
                )
            for snap in res["nslds_snapshots_created"]:
                print(f"  * NSLDS snapshot saved: {snap}")
            for rec in res["ingested"]:
                if "needs_review" in rec.get("notes", ""):
                    print(f"  ! {rec['doc_id']} NEEDS REVIEW: {rec['notes']}")
            for w in res.get("parse_warnings", []):
                print(f"  !! NSLDS PARSE WARNING {w}")
            for w in res.get("ocr_warnings", []):
                print(f"  !! OCR WARNING {w}")
            for p in res.get("icloud_placeholders", []):
                print(f"  !! EVICTED ICLOUD PLACEHOLDER SKIPPED: {p} (download locally in Finder / `brctl download` first)")
            for b in res.get("blocked", []):
                any_blocked = True
                print(f"  !! BLOCKED (not ingested): {b['file']}: {b['reason']}")
    return 1 if any_blocked else 0


def cmd_verify(args: argparse.Namespace) -> int:
    targets = _resolve_targets(args.borrower, require_single=False)
    all_ok = True
    for bid, vault in targets:
        prefix = f"[{bid}] " if bid else ""
        res = verify_archive_integrity(root=vault)
        warnings = validate_data(root=vault)
        print(
            f"{prefix}Archive Integrity: {res['verified_ok']}/{res['total_manifest_rows']} files SHA-256 verified | "
            f"missing={len(res['missing_files'])} | hash_mismatches={len(res['hash_mismatches'])} | "
            f"missing_hash={len(res['missing_hashes'])} | missing_text={len(res['missing_extracted_text'])}"
        )
        for item in res["missing_files"]:
            evicted_note = " (evicted to iCloud — download locally first)" if item.get("icloud_evicted") else ""
            print(f"  [MISSING FILE] {item['doc_id']}: {item['path']}{evicted_note}")
        for item in res["hash_mismatches"]:
            print(f"  [HASH MISMATCH] {item['doc_id']}: {item['path']}")
        for item in res["missing_hashes"]:
            print(f"  [NO RECORDED HASH] {item['doc_id']}: {item['path']}")
        for item in res["missing_extracted_text"]:
            print(f"  [MISSING TEXT] {item['doc_id']}: {item['path']}")

        print(f"{prefix}Referential Integrity Warnings: {len(warnings)}")
        for w in warnings:
            print(f"  [WARN] {w}")
        if not (res["passed"] and not warnings):
            all_ok = False
    return 0 if all_ok else 1


def cmd_nslds_diff(args: argparse.Namespace) -> int:
    targets = _resolve_targets(args.borrower, require_single=False)
    for bid, vault in targets:
        prefix = f"[{bid}] " if bid else ""
        diffs, out_path = run_nslds_diff(
            snapshots_dir=vault / "data" / "nslds_snapshots",
            reports_dir=vault / "reports",
            compare_all=args.all,
        )
        print(f"{prefix}Wrote NSLDS diff report: {relpath_str(out_path)}")
        if not diffs:
            print(f"{prefix}Need at least two snapshots in {relpath_str(vault / 'data' / 'nslds_snapshots')} to compare.")
            continue
        for d in diffs:
            print(
                f"  {d['old_snapshot_date']} -> {d['new_snapshot_date']}: "
                f"{d['critical_count']} CRITICAL, {d['warning_count']} WARNING, {d['info_count']} INFO"
            )
            for f in d["findings"]:
                if f["severity"] in ("CRITICAL", "WARNING"):
                    print(f"    [{f['severity']}] {f['message']}")
    return 0


def cmd_sync_nslds_loans(args: argparse.Namespace) -> int:
    bid, vault = _resolve_targets(args.borrower, require_single=True)[0]
    res = sync_loans_from_latest_snapshot(
        snapshots_dir=vault / "data" / "nslds_snapshots",
        data_dir=vault / "data",
        dry_run=args.dry_run,
    )
    if bid:
        res["borrower"] = bid
    print(json.dumps(res, indent=2))
    return 0


def cmd_generate_pslf_grid(args: argparse.Namespace) -> int:
    bid, vault = _resolve_targets(args.borrower, require_single=True)[0]
    loan_ids = [x.strip() for x in args.loans.split(",") if x.strip()] if args.loans else None
    res = generate_pslf_grid(
        start_ym=args.start,
        end_ym=args.end,
        loan_ids=loan_ids,
        employer_id=args.employer or "",
        root=vault,
        dry_run=args.dry_run,
    )
    if bid:
        res["borrower"] = bid
    print(json.dumps(res, indent=2))
    return 0


def cmd_new_dispute(args: argparse.Namespace) -> int:
    bid, vault = _resolve_targets(args.borrower, require_single=True)[0]
    # Lock so two concurrent new-dispute runs can't both take the same DISP-YYYY-NNN id
    with vault_lock(vault / "data"):
        return _new_dispute_locked(args, bid, vault)


def _new_dispute_locked(args: argparse.Namespace, bid: str, vault: Path) -> int:
    data_dir = vault / "data"
    disputes_dir = vault / "disputes"
    disputes_dir.mkdir(parents=True, exist_ok=True)

    existing = read_csv("disputes_log.csv", data_dir=data_dir)
    dispute_id = next_sequential_id("DISP", [r.get("dispute_id", "") for r in existing], width=3)
    opened = today_iso()
    slug = slugify(args.summary, max_len=36)
    narrative_path = disputes_dir / f"{dispute_id}__{slug}.md"

    template_path = disputes_dir / "TEMPLATE_dispute_case.md"
    if not template_path.exists():
        template_path = DISPUTES_DIR / "TEMPLATE_dispute_case.md"
    if template_path.exists():
        content = template_path.read_text(encoding="utf-8")
        replacements = {
            "{{DISPUTE_ID}}": dispute_id,
            "{{TITLE}}": args.summary,
            "{{OPENED_DATE}}": opened,
            "{{AGENCY}}": args.agency,
            "{{CASE_NUMBER}}": args.case_number or "Pending",
            "{{LOAN_IDS}}": args.loans or "ALL",
            "{{AFFECTED_MONTHS}}": args.months or "TBD",
            "{{NEXT_FOLLOWUP_DATE}}": args.followup or "TBD",
        }
        for k, v in replacements.items():
            content = content.replace(k, v)
    else:
        content = f"# Dispute Case: {dispute_id} — {args.summary}\n"

    narrative_path.write_text(content, encoding="utf-8")
    row = {
        "dispute_id": dispute_id,
        "opened_date": opened,
        "agency": args.agency,
        "category": args.category,
        "status": "open",
        "case_number": args.case_number or "",
        "loan_ids": args.loans or "",
        "affected_months": args.months or "",
        "summary": args.summary,
        "requested_remedy": args.remedy or "",
        "last_action_date": opened,
        "next_followup_date": args.followup or "",
        "resolved_date": "",
        "outcome": "",
        "evidence_doc_ids": args.evidence or "",
        "narrative_path": relpath_str(narrative_path, vault),
        "notes": "",
    }
    append_csv_row("disputes_log.csv", row, data_dir=data_dir)
    prefix = f"[{bid}] " if bid else ""
    print(f"{prefix}Created dispute {dispute_id}")
    print(f"  Narrative: {relpath_str(narrative_path)}")
    return 0


def cmd_export_packet(args: argparse.Namespace) -> int:
    bid, vault = _resolve_targets(args.borrower, require_single=True)[0]
    packet_dir, problems = export_dispute_packet(args.dispute_id, root=vault)
    prefix = f"[{bid}] " if bid else ""
    print(f"{prefix}Exported dispute evidence packet: {relpath_str(packet_dir)}")
    for prob in problems:
        print(f"  [EXHIBIT PROBLEM] {prob}")
    if problems:
        print("  Packet is INCOMPLETE: fix the problems above before submitting it.")
        return 1
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    targets = _resolve_targets(args.borrower, require_single=False)
    if args.json:
        if len(targets) == 1 and not targets[0][0]:
            print(json.dumps(reconcile_all(root=targets[0][1]), indent=2))
        elif len(targets) == 1 and args.borrower and args.borrower.lower() != "all":
            print(json.dumps(reconcile_all(root=targets[0][1]), indent=2))
        else:
            out = {bid or "default": reconcile_all(root=vault) for bid, vault in targets}
            print(json.dumps(out, indent=2))
        return 0

    for bid, vault in targets:
        summary = reconcile_all(root=vault)
        k = summary["kpis"]
        prefix = f"[{bid}] " if bid else ""
        print(
            f"{prefix}Reconciliation ({summary['generated_date']}): "
            f"Active Loans={k['active_loan_count']} | Balance=${k['total_active_balance']:,.2f} | "
            f"Max FSA PSLF={k['max_fsa_qualifying']}/120 | Discrepancies={k['discrepancy_month_rows']} | "
            f"Buyback={k['buyback_candidate_rows']} | Open Disputes={k['open_dispute_count']} | "
            f"Alerts={k['critical_alert_count']} crit / {k['warning_alert_count']} warn"
        )
        for a in summary["alerts"]:
            print(f"  [{a['severity']}] {a['category']}: {a['message']}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    targets = _resolve_targets(args.borrower, require_single=False)
    summaries: dict[str, dict] = {}
    for bid, vault in targets:
        run_nslds_diff(
            snapshots_dir=vault / "data" / "nslds_snapshots",
            reports_dir=vault / "reports",
            compare_all=True,
        )
        summary = reconcile_all(root=vault)
        md_path, html_path = write_reports(summary, root=vault, borrower_label=_label(bid))
        print(f"Generated {relpath_str(md_path)}")
        print(f"Generated {relpath_str(html_path)}")
        if bid:
            summaries[bid] = summary

    # When multi-borrower vaults exist, keep the household overview dashboard up to date too
    all_borrowers = list_borrowers(PROJECT_ROOT)
    if all_borrowers:
        full_summaries = {}
        for bid in all_borrowers:
            if bid in summaries:
                full_summaries[bid] = summaries[bid]
            else:
                full_summaries[bid] = reconcile_all(root=PROJECT_ROOT / "borrowers" / bid)
        h_md, h_html = write_household_reports(full_summaries, root=PROJECT_ROOT)
        print(f"Generated {relpath_str(h_md)}")
        print(f"Generated {relpath_str(h_html)}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    targets = _resolve_targets(args.borrower, require_single=False)
    for bid, vault in targets:
        new_cnt = len(discover_files(vault / "00_inbox" / "new"))
        backlog_cnt = len(discover_files(vault / "00_inbox" / "backlog"))
        summary = reconcile_all(root=vault)
        k = summary["kpis"]
        heading = f"=== Student Loan Records Status ({_label(bid)}) ===" if bid else "=== Student Loan Records Status ==="
        print(heading)
        print(f"Inbox waiting:      new={new_cnt}, backlog={backlog_cnt}")
        print(
            f"Archived documents: {k['total_documents']} "
            f"(raw={k['unreviewed_raw_documents']}, cataloged={k['cataloged_documents']}, verified={k['verified_documents']})"
        )
        print(f"NSLDS snapshots:    {k['nslds_snapshot_count']}")
        print(f"Active loans:       {k['active_loan_count']} (${k['total_active_balance']:,.2f})")
        print(
            f"PSLF (max loan):    FSA={k['max_fsa_qualifying']}/120, "
            f"Expected={k['max_expected_qualifying_incl_uncertified']}/120, "
            f"Discrepancies={k['discrepancy_month_rows']}, Buyback={k['buyback_candidate_rows']}"
        )
        print(f"Open disputes:      {k['open_dispute_count']} (overdue={k['overdue_dispute_count']})")
        print(f"Active alerts:      {k['critical_alert_count']} CRITICAL, {k['warning_alert_count']} WARNING")
    return 0


PRE_PUSH_HOOK = """#!/bin/sh
# Safety guard installed by `./loanctl init`:
# This repository contains private student loan & PII records (NSLDS exports,
# billing statements, employer EINs, bank proof). It is meant to remain LOCAL.
if [ "${ALLOW_SENSITIVE_PUSH:-0}" != "1" ]; then
  echo "BLOCKED: Refusing to push private student loan records to a remote repository."
  echo "If you intentionally configured an encrypted private backup remote, override with:"
  echo "  ALLOW_SENSITIVE_PUSH=1 git push ..."
  exit 1
fi
"""


def install_pre_push_hook(project_root: Path = PROJECT_ROOT) -> Path | None:
    """Install a local-only Git pre-push privacy guard when running inside a Git repo."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "--git-path", "hooks/pre-push"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    hook_path = Path(proc.stdout.strip())
    if not hook_path.is_absolute():
        hook_path = (project_root / hook_path).resolve()
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    if not hook_path.exists():
        hook_path.write_text(PRE_PUSH_HOOK, encoding="utf-8")
        hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook_path


def run_doctor_checks() -> dict[str, dict[str, object]]:
    """Inspect local runtime dependencies (Python, poppler, tesseract, git, optional sips)."""
    is_mac = platform.system() == "Darwin"
    checks: dict[str, dict[str, object]] = {
        "python3": {
            "ok": sys.version_info >= (3, 10),
            "required": True,
            "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        }
    }
    for tool, required, purpose in [
        ("pdftotext", True, "PDF text extraction (poppler)"),
        ("pdfinfo", True, "PDF page counting for mixed-PDF OCR (poppler)"),
        ("pdftoppm", True, "PDF rasterization for scanned-PDF OCR (poppler)"),
        ("tesseract", True, "OCR for screenshots and scanned PDFs"),
        ("git", False, "Local-only audit commit history"),
        ("sips", False, "macOS HEIC-to-PNG screenshot conversion" if is_mac else "macOS only (optional)"),
    ]:
        found = shutil.which(tool)
        checks[tool] = {
            "ok": bool(found) or (not required and tool == "sips" and not is_mac),
            "required": required,
            "path": found or "",
            "detail": found or f"missing ({purpose})",
        }
    return checks


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = run_doctor_checks()
    print("=== Loanctl Environment Doctor ===")
    missing_req = []
    for name, info in checks.items():
        tag = "OK  " if info["ok"] else ("MISS" if info["required"] else "OPT ")
        print(f"  [{tag}] {name:<10} {info['detail']}")
        if info["required"] and not info["ok"]:
            missing_req.append(name)
    if missing_req:
        print("\nMissing required tools:", ", ".join(missing_req))
        print("Install with:")
        print("  macOS (Homebrew):  brew install poppler tesseract")
        print("  Ubuntu / Debian:   sudo apt install poppler-utils tesseract-ocr")
        print("  Windows (winget):  winget install oschwartz10612.Poppler UB-Mannheim.TesseractOCR")
        return 1
    print("\nAll required tools are installed and ready.")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    vault = init_borrower_vault(args.borrower_name, project_root=PROJECT_ROOT)
    print(f"Initialized borrower vault '{vault.name}' at {relpath_str(vault)}")
    if not args.no_hook:
        hook_path = install_pre_push_hook(PROJECT_ROOT)
        if hook_path:
            print(f"Local-only Git pre-push privacy hook active at {hook_path}")
        else:
            print("Note: Not inside a Git repository; skipped pre-push hook installation.")
    print("\nNext steps:")
    print(f"  1. Record your exact NSLDS legal name: ./loanctl set-identity -b {vault.name} --first FIRST --last LAST")
    print(f"  2. Drop FSA/MOHELA files into {relpath_str(vault / '00_inbox' / 'new')}/")
    print(f"  3. Run: ./loanctl ingest -b {vault.name} --inbox new")
    print("  4. Launch local audit UI: ./loanctl ui")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    return run_ui(project_root=PROJECT_ROOT, port=args.port, open_browser=not args.no_open)


def _add_borrower_arg(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "-b",
        "--borrower",
        default=argparse.SUPPRESS,
        help="Target borrower ID (e.g. alex, jordan) or 'all' where supported.",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loanctl",
        description="Manage studentaid.gov (FSA), MOHELA, and PSLF records across one or more borrowers.",
    )
    p.add_argument(
        "-b",
        "--borrower",
        default=None,
        help="Target borrower ID (e.g. alex, jordan) or 'all' where supported.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check local dependencies (Python, poppler, tesseract, git).")
    p_doc.set_defaults(func=cmd_doctor)

    p_init = sub.add_parser("init", help="Initialize a borrower vault and install the local-only Git pre-push privacy guard.")
    p_init.add_argument("--name", dest="borrower_name", default="me", help="First borrower vault name (default: me)")
    p_init.add_argument("--no-hook", action="store_true", help="Skip installing the local-only Git pre-push hook.")
    p_init.set_defaults(func=cmd_init)

    p_list = sub.add_parser("borrowers", help="List configured borrower vaults.")
    p_list.set_defaults(func=cmd_borrowers)

    p_add = sub.add_parser("add-borrower", help="Create a new isolated borrower vault under borrowers/<name>/.")
    p_add.add_argument("name", help="Borrower name/ID (e.g. alex, jordan)")
    p_add.set_defaults(func=cmd_add_borrower)

    p_id = sub.add_parser(
        "set-identity", help="Record the borrower's name as printed on NSLDS exports (catches misfiled files)."
    )
    _add_borrower_arg(p_id)
    p_id.add_argument("--first", required=True, help="First name exactly as on MyStudentData.txt")
    p_id.add_argument("--last", required=True, help="Last name exactly as on MyStudentData.txt")
    p_id.set_defaults(func=cmd_set_identity)

    p_scan = sub.add_parser("scan", help="Dry-run scan inbox or external folder before ingesting.")
    _add_borrower_arg(p_scan)
    p_scan.add_argument("--inbox", choices=["new", "backlog", "all"], default="all")
    p_scan.add_argument("--source-dir", help="Optional external directory to scan read-only (requires -b).")
    p_scan.set_defaults(func=cmd_scan)

    p_ing = sub.add_parser("ingest", help="Ingest, hash, deduplicate, OCR, and archive documents.")
    _add_borrower_arg(p_ing)
    p_ing.add_argument("--inbox", choices=["new", "backlog", "all"], default="new")
    p_ing.add_argument("--source-dir", help="Optional external directory to ingest (defaults to --copy; requires -b).")
    p_ing.add_argument("--copy", action="store_true", help="Copy files instead of moving them.")
    p_ing.add_argument("--source", help="Override auto-detected source (fsa, mohela, nslds, employment_pslf, payments_bank, disputes, other).")
    p_ing.add_argument("--doc-type", help="Override auto-detected doc_type.")
    p_ing.add_argument("--tag", action="append", help="Attach tag(s) to ingested records.")
    p_ing.add_argument("--dry-run", action="store_true", help="Preview ingestion without writing files.")
    p_ing.add_argument(
        "--allow-shared",
        action="store_true",
        help="Ingest a file even if the identical file is already archived for another borrower (joint documents).",
    )
    p_ing.add_argument(
        "--allow-identity-mismatch",
        action="store_true",
        help="Ingest an NSLDS export even if its student name differs from this borrower's borrower.json.",
    )
    p_ing.set_defaults(func=cmd_ingest)

    p_ver = sub.add_parser("verify", help="Verify SHA-256 hashes of all archived files and CSV referential integrity.")
    _add_borrower_arg(p_ver)
    p_ver.set_defaults(func=cmd_verify)

    p_diff = sub.add_parser("nslds-diff", help="Diff FSA NSLDS snapshots to detect silent retroactive changes.")
    _add_borrower_arg(p_diff)
    p_diff.add_argument("--all", action="store_true", help="Diff every consecutive snapshot pair.")
    p_diff.set_defaults(func=cmd_nslds_diff)

    p_sync = sub.add_parser("sync-nslds-loans", help="Bootstrap or update loans.csv from the latest NSLDS snapshot.")
    _add_borrower_arg(p_sync)
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.set_defaults(func=cmd_sync_nslds_loans)

    p_grid = sub.add_parser("generate-pslf-grid", help="Scaffold monthly rows in pslf_monthly_tracker.csv.")
    _add_borrower_arg(p_grid)
    p_grid.add_argument("--start", required=True, help="Start month YYYY-MM")
    p_grid.add_argument("--end", required=True, help="End month YYYY-MM")
    p_grid.add_argument("--loans", help="Comma-separated loan_ids (defaults to all active loans in loans.csv).")
    p_grid.add_argument("--employer", help="Default employer_id for scaffolded rows.")
    p_grid.add_argument("--dry-run", action="store_true")
    p_grid.set_defaults(func=cmd_generate_pslf_grid)

    p_disp = sub.add_parser("new-dispute", help="Create a new dispute row + Markdown case narrative.")
    _add_borrower_arg(p_disp)
    p_disp.add_argument("--agency", required=True, choices=sorted(ENUMS["disputes_log.csv"]["agency"]))
    p_disp.add_argument("--category", required=True, help="e.g., pslf_count, forbearance_error, billing, payment_missing")
    p_disp.add_argument("--summary", required=True, help="Short plain-fact summary")
    p_disp.add_argument("--remedy", help="Requested remedy")
    p_disp.add_argument("--loans", help="Semicolon-separated loan_ids")
    p_disp.add_argument("--months", help="Affected months (e.g., 2024-06..2025-02)")
    p_disp.add_argument("--case-number", help="Confirmation or case number")
    p_disp.add_argument("--followup", help="Next follow-up date YYYY-MM-DD")
    p_disp.add_argument("--evidence", help="Semicolon-separated evidence doc_ids")
    p_disp.set_defaults(func=cmd_new_dispute)

    p_pkt = sub.add_parser("export-packet", help="Compile a submission-ready evidence packet for a dispute ID.")
    _add_borrower_arg(p_pkt)
    p_pkt.add_argument("dispute_id", help="e.g., DISP-2026-001")
    p_pkt.set_defaults(func=cmd_export_packet)

    p_rec = sub.add_parser("reconcile", help="Run cross-table PSLF, payment, dispute, and NSLDS audit checks.")
    _add_borrower_arg(p_rec)
    p_rec.add_argument("--json", action="store_true", help="Output full reconciliation JSON.")
    p_rec.set_defaults(func=cmd_reconcile)

    p_rep = sub.add_parser("report", help="Generate per-borrower dashboards/summaries and household overview.")
    _add_borrower_arg(p_rep)
    p_rep.set_defaults(func=cmd_report)

    p_st = sub.add_parser("status", help="Show quick project status overview.")
    _add_borrower_arg(p_st)
    p_st.set_defaults(func=cmd_status)

    p_ui = sub.add_parser("ui", help="Launch the local localhost-only web app for viewing and auditing records.")
    p_ui.add_argument("--port", type=int, default=8765, help="Local port on 127.0.0.1 (default: 8765)")
    p_ui.add_argument("--no-open", action="store_true", help="Do not automatically open the browser.")
    p_ui.set_defaults(func=cmd_ui)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

"""Parser and snapshot diff engine for FSA MyAidData / NSLDS exports (MyStudentData.txt & JSON)."""

from __future__ import annotations

from collections import Counter
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from common import (
    vault_lock,
    resolve_root,
    DATA_DIR,
    NSLDS_SNAPSHOTS_DIR,
    REPORTS_DIR,
    atomic_write_text,
    parse_float,
    parse_int,
    read_csv,
    today_iso,
    write_csv,
)


# A loan/grant block starts at its type line. Exports have been seen both with a single "Loan Type:" line and
# with split "Loan Type Code:" / "Loan Type Description:" lines, so accept either.
LOAN_TYPE_KEYS = ("Loan Type", "Loan Type Code", "Loan Type Description")
GRANT_TYPE_KEYS = ("Grant Type", "Grant Type Code", "Grant Type Description")


def _first(raw: dict[str, Any], *keys: str) -> str:
    """Return the first non-empty value among alternative field names used by different export versions."""
    for k in keys:
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def is_nslds_text(text: str) -> bool:
    """Detect whether a text payload looks like an FSA MyStudentData.txt export."""
    sample = text[:8000]
    markers = [
        "File Source:U.S. DEPARTMENT OF EDUCATION",
        "Loan Award ID:",
        "Loan PSLF Cumulative Matched Months:",
        "Loan Type:",
        "Loan Status Effective Date:",
        "File Request Date:",
    ]
    hits = sum(1 for m in markers if m.lower() in sample.lower())
    return hits >= 2


def _parse_us_date(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return raw


def parse_nslds_text(text: str, source_doc_id: str = "", captured_date: str = "") -> dict[str, Any]:
    """Parse FSA MyStudentData.txt colon-delimited records into a structured JSON snapshot."""
    header: dict[str, str] = {}
    loans: list[dict[str, Any]] = []
    grants: list[dict[str, Any]] = []

    current_section = "header"
    current_record: dict[str, Any] | None = None
    pending_status: dict[str, str] | None = None
    pending_disb: dict[str, str] | None = None
    pending_contact: dict[str, str] | None = None

    def flush_pending_status(rec: dict[str, Any] | None) -> None:
        nonlocal pending_status
        if rec is not None and pending_status:
            rec.setdefault("_status_history", []).append(pending_status)
        pending_status = None

    def flush_pending_disb(rec: dict[str, Any] | None) -> None:
        nonlocal pending_disb
        if rec is not None and pending_disb:
            rec.setdefault("_disbursements", []).append(pending_disb)
        pending_disb = None

    def flush_pending_contact(rec: dict[str, Any] | None) -> None:
        nonlocal pending_contact
        if rec is not None and pending_contact:
            rec.setdefault("_contacts", []).append(pending_contact)
        pending_contact = None

    def finalize_record() -> None:
        nonlocal current_record
        if current_record is None:
            return
        flush_pending_status(current_record)
        flush_pending_disb(current_record)
        flush_pending_contact(current_record)
        if current_section == "loan":
            loans.append(_normalize_loan_record(current_record))
        elif current_section == "grant":
            grants.append(current_record)
        current_record = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()

        if key in LOAN_TYPE_KEYS or key in GRANT_TYPE_KEYS:
            section = "loan" if key in LOAN_TYPE_KEYS else "grant"
            type_keys = LOAN_TYPE_KEYS if section == "loan" else GRANT_TYPE_KEYS
            # Continue the current block only for its own type lines (e.g. Code then Description);
            # once any other field has been seen, or the type key repeats, this line starts a new record.
            same_block = (
                current_record is not None
                and current_section == section
                and key not in current_record
                and all(k in type_keys or k.startswith("_") for k in current_record)
            )
            if not same_block:
                finalize_record()
                current_section = section
                current_record = (
                    {"_status_history": [], "_disbursements": [], "_contacts": []} if section == "loan" else {}
                )
            assert current_record is not None
            current_record[key] = val
            continue

        if current_section == "header":
            header[key] = val
            continue

        if current_record is None:
            continue

        # Capture repeating status history triplets in NSLDS loan records
        if current_section == "loan" and key in (
            "Loan Status",
            "Loan Status Description",
            "Loan Status Effective Date",
        ):
            if key == "Loan Status" and pending_status is not None:
                flush_pending_status(current_record)
            if pending_status is None:
                pending_status = {}
            if key == "Loan Status":
                pending_status["status"] = val
            elif key == "Loan Status Description":
                pending_status["description"] = val
            elif key == "Loan Status Effective Date":
                pending_status["effective_date"] = _parse_us_date(val)
            # Keep first (most recent in NSLDS order) on top-level record too
            current_record.setdefault(key, val)
            continue

        # Capture repeating disbursement pairs
        if current_section == "loan" and key in ("Loan Disbursement Date", "Loan Disbursement Amount"):
            if key == "Loan Disbursement Date" and pending_disb is not None:
                flush_pending_disb(current_record)
            if pending_disb is None:
                pending_disb = {}
            if key == "Loan Disbursement Date":
                pending_disb["date"] = _parse_us_date(val)
            elif key == "Loan Disbursement Amount":
                pending_disb["amount"] = val
            current_record.setdefault(key, val)
            continue

        # Capture repeating contact blocks (Current Servicer, Current Lender, School, Guaranty Agency)
        if current_section == "loan" and key in ("Loan Contact Type", "Loan Contact Name"):
            if key == "Loan Contact Type" and pending_contact is not None:
                flush_pending_contact(current_record)
            elif key == "Loan Contact Name" and pending_contact is not None and "name" in pending_contact:
                flush_pending_contact(current_record)
            if pending_contact is None:
                pending_contact = {}
            if key == "Loan Contact Type":
                pending_contact["type"] = val
            else:
                pending_contact["name"] = val

        # If a key repeats in a loan block (e.g., multiple contacts), store list or keep first non-empty
        if key in current_record and current_record[key] != val:
            multi_key = f"{key} (all)"
            existing_list = current_record.setdefault(multi_key, [current_record[key]])
            if val not in existing_list:
                existing_list.append(val)
        else:
            current_record[key] = val

    finalize_record()

    file_request_date = _parse_us_date(header.get("File Request Date", ""))
    snapshot_date = captured_date or file_request_date or today_iso()

    parse_warnings: list[str] = []
    if not loans:
        parse_warnings.append(
            "No loan records were parsed. If this export lists loans, its format is not recognized by "
            "nslds_parser.py; do not rely on diffs from this snapshot until the parser is fixed."
        )

    total_principal = round(sum(l.get("outstanding_principal") or 0.0 for l in loans), 2)
    total_interest = round(sum(l.get("outstanding_interest") or 0.0 for l in loans), 2)
    pslf_counts = [l["pslf_cumulative_matched_months"] for l in loans if l.get("pslf_cumulative_matched_months") is not None]

    return {
        "schema_version": 1,
        "snapshot_date": snapshot_date,
        "file_request_date": file_request_date,
        "source_doc_id": source_doc_id,
        "file_source": header.get("File Source", ""),
        "summary": {
            "loan_count": len(loans),
            "grant_count": len(grants),
            "total_outstanding_principal": total_principal,
            "total_outstanding_interest": total_interest,
            "total_balance": round(total_principal + total_interest, 2),
            "max_pslf_matched_months": max(pslf_counts) if pslf_counts else None,
        },
        "parse_warnings": parse_warnings,
        "loans": loans,
        "grants": grants,
    }


def _select_servicer_name(raw: dict[str, Any], contacts: list[dict[str, str]]) -> str:
    """Pick the servicer contact, never accidentally returning a school/lender/guaranty agency."""
    for c in contacts:
        ctype = (c.get("type") or "").lower()
        cname = (c.get("name") or "").strip()
        if cname and "current servicer" in ctype:
            return cname
    for c in contacts:
        ctype = (c.get("type") or "").lower()
        cname = (c.get("name") or "").strip()
        if cname and "servicer" in ctype:
            return cname
    explicit = _first(raw, "Current Loan Servicer", "Loan Servicer")
    if explicit:
        return explicit
    # Fall back to Loan Contact Name only when contacts are untyped (no Loan Contact Type lines present)
    has_typed_contacts = any((c.get("type") or "").strip() for c in contacts)
    if not has_typed_contacts:
        return (raw.get("Loan Contact Name") or "").strip()
    return ""


def _classify_pslf_loan_eligibility(loan_type: str, loan_type_code: str = "") -> tuple[str, str]:
    """Classify PSLF loan eligibility; Direct Parent PLUS is NOT directly PSLF-eligible without consolidation."""
    lt = (loan_type or "").upper()
    code = (loan_type_code or "").upper().strip()
    if code == "D4" or "PARENT" in lt:
        return "no", "Direct Parent PLUS loans are not PSLF-eligible unless consolidated into a Direct Consolidation Loan"
    if code == "D7" or ("DIRECT" in lt and "PLUS" in lt and "GRAD" not in lt):
        return "check", "Verify whether this Direct PLUS loan is Graduate PLUS (eligible) or Parent PLUS (requires consolidation)"
    if code in {"D0", "D1", "D2", "D3", "D5", "D6"} or "DIRECT" in lt:
        return "yes", ""
    return "check", ""


def _normalize_loan_record(raw: dict[str, Any]) -> dict[str, Any]:
    status_history = raw.get("_status_history", [])
    disbursements = raw.get("_disbursements", [])
    contacts = raw.get("_contacts", [])

    # NSLDS lists the current/most recent status first; ensure clean normalized current fields
    current_status = status_history[0].get("status", "") if status_history else raw.get("Loan Status", "")
    current_status_desc = (
        status_history[0].get("description", "") if status_history else raw.get("Loan Status Description", "")
    )
    current_status_eff = (
        status_history[0].get("effective_date", "")
        if status_history
        else _parse_us_date(raw.get("Loan Status Effective Date", ""))
    )

    servicer = _select_servicer_name(raw, contacts)

    clean_raw = {k: v for k, v in raw.items() if not k.startswith("_")}

    return {
        "loan_award_id": raw.get("Loan Award ID", ""),
        "loan_type": _first(raw, "Loan Type Description", "Loan Type", "Loan Type Code"),
        "loan_type_code": raw.get("Loan Type Code", ""),
        "loan_date": _parse_us_date(raw.get("Loan Date", "")),
        "loan_amount": parse_float(raw.get("Loan Amount")),
        "disbursed_amount": parse_float(raw.get("Loan Disbursed Amount")),
        "outstanding_principal": parse_float(raw.get("Loan Outstanding Principal Balance")),
        "outstanding_principal_as_of": _parse_us_date(
            _first(raw, "Loan Outstanding Principal Balance as of Date", "Loan Outstanding Principal Balance Date")
        ),
        "outstanding_interest": parse_float(raw.get("Loan Outstanding Interest Balance")),
        "outstanding_interest_as_of": _parse_us_date(
            _first(raw, "Loan Outstanding Interest Balance as of Date", "Loan Outstanding Interest Balance Date")
        ),
        "interest_rate_pct": parse_float(raw.get("Loan Interest Rate")),
        "pslf_cumulative_matched_months": parse_int(raw.get("Loan PSLF Cumulative Matched Months")),
        "current_loan_status": current_status,
        "current_loan_status_description": current_status_desc,
        "current_loan_status_effective_date": current_status_eff,
        "repayment_plan_type": _first(
            raw, "Loan Repayment Plan Type", "Loan Repayment Plan Type Description", "Loan Repayment Plan Type Code"
        ),
        "repayment_plan_begin_date": _parse_us_date(raw.get("Loan Repayment Plan Begin Date", "")),
        "servicer_name": servicer,
        "school_name": _first(raw, "School Name", "Loan Attending School Name"),
        "contacts": contacts,
        "status_history": status_history,
        "disbursements": disbursements,
        "raw_fields": clean_raw,
    }


def save_snapshot(snapshot: dict[str, Any], snapshots_dir: Path | None = None) -> Path:
    target_dir = snapshots_dir if snapshots_dir is not None else resolve_root(None) / "data" / "nslds_snapshots"
    target_dir.mkdir(parents=True, exist_ok=True)
    snap_date = snapshot.get("snapshot_date") or today_iso()
    doc_id = snapshot.get("source_doc_id") or "manual"
    safe_doc = re.sub(r"[^a-zA-Z0-9_-]+", "_", doc_id)
    out_path = target_dir / f"{snap_date}__{safe_doc}.json"
    if out_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing NSLDS snapshot: {out_path}")
    atomic_write_text(out_path, json.dumps(snapshot, indent=2, sort_keys=False) + "\n")
    return out_path


def list_snapshots(snapshots_dir: Path | None = None) -> list[Path]:
    target_dir = snapshots_dir if snapshots_dir is not None else resolve_root(None) / "data" / "nslds_snapshots"
    if not target_dir.exists():
        return []
    return sorted(p for p in target_dir.glob("*.json") if p.is_file())


def _loan_key(loan: dict[str, Any]) -> str:
    award_id = (loan.get("loan_award_id") or "").strip()
    if award_id:
        return award_id
    return f"{loan.get('loan_type', '')}|{loan.get('loan_date', '')}|{loan.get('loan_amount', '')}"


def diff_snapshots(old_snap: dict[str, Any], new_snap: dict[str, Any]) -> dict[str, Any]:
    """Compare two NSLDS snapshots and flag silent retroactive edits, count drops, and balance changes."""
    old_map = {_loan_key(l): l for l in old_snap.get("loans", [])}
    new_map = {_loan_key(l): l for l in new_snap.get("loans", [])}

    findings: list[dict[str, Any]] = []

    for label, snap in (("old", old_snap), ("new", new_snap)):
        if not snap.get("loans"):
            findings.append(
                {
                    "severity": "CRITICAL",
                    "loan_key": "(snapshot)",
                    "field": "parse_failure",
                    "old": "",
                    "new": "",
                    "message": (
                        f"The {label} snapshot ({snap.get('snapshot_date', '')}, {snap.get('source_doc_id', '')}) "
                        "has 0 parsed loans. The export format may not be recognized; this diff cannot be trusted."
                    ),
                }
            )

    all_keys = sorted(set(old_map.keys()) | set(new_map.keys()))
    for key in all_keys:
        old_l = old_map.get(key)
        new_l = new_map.get(key)

        if old_l and not new_l:
            findings.append(
                {
                    "severity": "CRITICAL",
                    "loan_key": key,
                    "field": "loan_presence",
                    "old": old_l.get("loan_type", ""),
                    "new": "MISSING",
                    "message": f"Loan {key} disappeared from NSLDS export.",
                }
            )
            continue

        if new_l and not old_l:
            findings.append(
                {
                    "severity": "INFO",
                    "loan_key": key,
                    "field": "loan_presence",
                    "old": "ABSENT",
                    "new": new_l.get("loan_type", ""),
                    "message": f"New loan {key} ({new_l.get('loan_type', '')}) appeared in NSLDS export.",
                }
            )
            continue

        assert old_l is not None and new_l is not None

        # 1. PSLF cumulative matched months
        old_pslf = old_l.get("pslf_cumulative_matched_months")
        new_pslf = new_l.get("pslf_cumulative_matched_months")
        if old_pslf != new_pslf:
            if old_pslf is not None and new_pslf is not None and new_pslf < old_pslf:
                sev = "CRITICAL"
                msg = f"PSLF matched months DECREASED on {key}: {old_pslf} -> {new_pslf}!"
            elif old_pslf is not None and new_pslf is None:
                sev = "CRITICAL"
                msg = f"PSLF matched months CLEARED on {key}: {old_pslf} -> blank!"
            else:
                sev = "INFO"
                msg = f"PSLF matched months changed on {key}: {old_pslf} -> {new_pslf}."
            findings.append(
                {
                    "severity": sev,
                    "loan_key": key,
                    "field": "pslf_cumulative_matched_months",
                    "old": old_pslf,
                    "new": new_pslf,
                    "message": msg,
                }
            )

        # 2. Principal & interest balances
        old_prin = old_l.get("outstanding_principal")
        new_prin = new_l.get("outstanding_principal")
        if old_prin is not None and new_prin is not None and abs(new_prin - old_prin) >= 0.01:
            delta = round(new_prin - old_prin, 2)
            sev = "WARNING" if delta > 0 else "INFO"
            findings.append(
                {
                    "severity": sev,
                    "loan_key": key,
                    "field": "outstanding_principal",
                    "old": old_prin,
                    "new": new_prin,
                    "message": f"Principal changed on {key}: ${old_prin:,.2f} -> ${new_prin:,.2f} (delta {delta:+,.2f}).",
                }
            )

        old_int = old_l.get("outstanding_interest")
        new_int = new_l.get("outstanding_interest")
        if old_int is not None and new_int is not None and abs(new_int - old_int) >= 0.01:
            delta = round(new_int - old_int, 2)
            status_desc = (new_l.get("current_loan_status_description") or "").lower()
            sev = "WARNING" if (delta > 0 and "forbearance" in status_desc) else "INFO"
            findings.append(
                {
                    "severity": sev,
                    "loan_key": key,
                    "field": "outstanding_interest",
                    "old": old_int,
                    "new": new_int,
                    "message": f"Outstanding interest changed on {key}: ${old_int:,.2f} -> ${new_int:,.2f} (delta {delta:+,.2f}).",
                }
            )

        # 3. Current status, repayment plan, servicer, interest rate
        for field_name, label, sev in [
            ("current_loan_status", "Loan status", "WARNING"),
            ("current_loan_status_effective_date", "Status effective date", "WARNING"),
            ("repayment_plan_type", "Repayment plan", "WARNING"),
            ("servicer_name", "Servicer", "WARNING"),
            ("interest_rate_pct", "Interest rate %", "WARNING"),
        ]:
            ov = old_l.get(field_name)
            nv = new_l.get(field_name)
            if ov != nv:
                findings.append(
                    {
                        "severity": sev,
                        "loan_key": key,
                        "field": field_name,
                        "old": ov,
                        "new": nv,
                        "message": f"{label} changed on {key}: '{ov}' -> '{nv}'.",
                    }
                )

        # 4. Retroactive edits to historical status_history entries (preserve multiple same-date statuses)
        old_hist: dict[str, Counter[tuple[str, str]]] = {}
        for h in old_l.get("status_history", []):
            eff = h.get("effective_date", "")
            if eff:
                old_hist.setdefault(eff, Counter())[(h.get("status", ""), h.get("description", ""))] += 1
        new_hist: dict[str, Counter[tuple[str, str]]] = {}
        for h in new_l.get("status_history", []):
            eff = h.get("effective_date", "")
            if eff:
                new_hist.setdefault(eff, Counter())[(h.get("status", ""), h.get("description", ""))] += 1

        def _fmt_pairs(counter: Counter[tuple[str, str]]) -> str:
            parts: list[str] = []
            for (st, desc), cnt in sorted(counter.items()):
                label = f"{st} ({desc})" if desc else st
                parts.extend([label] * cnt)
            return ", ".join(parts)

        for eff_date in sorted(old_hist.keys()):
            old_c = old_hist[eff_date]
            new_c = new_hist.get(eff_date)
            if not new_c:
                findings.append(
                    {
                        "severity": "CRITICAL",
                        "loan_key": key,
                        "field": "status_history",
                        "old": f"{eff_date}: {_fmt_pairs(old_c)}",
                        "new": "REMOVED",
                        "message": f"Retroactive removal of historical status on {key} for {eff_date} ({_fmt_pairs(old_c)}).",
                    }
                )
            elif new_c != old_c:
                removed = old_c - new_c
                added = new_c - old_c
                if removed and not added:
                    findings.append(
                        {
                            "severity": "CRITICAL",
                            "loan_key": key,
                            "field": "status_history",
                            "old": f"{eff_date}: {_fmt_pairs(removed)}",
                            "new": f"{eff_date}: {_fmt_pairs(new_c)}",
                            "message": f"Retroactive removal of same-date status on {key} for {eff_date}: removed {_fmt_pairs(removed)}.",
                        }
                    )
                else:
                    findings.append(
                        {
                            "severity": "CRITICAL",
                            "loan_key": key,
                            "field": "status_history",
                            "old": f"{eff_date}: {_fmt_pairs(old_c)}",
                            "new": f"{eff_date}: {_fmt_pairs(new_c)}",
                            "message": f"Retroactive status edit on {key} for {eff_date}: {_fmt_pairs(old_c)} -> {_fmt_pairs(new_c)}.",
                        }
                    )

    severity_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    findings.sort(key=lambda f: (severity_rank.get(f["severity"], 9), f["loan_key"], f["field"]))

    return {
        "old_snapshot_date": old_snap.get("snapshot_date", ""),
        "old_doc_id": old_snap.get("source_doc_id", ""),
        "new_snapshot_date": new_snap.get("snapshot_date", ""),
        "new_doc_id": new_snap.get("source_doc_id", ""),
        "critical_count": sum(1 for f in findings if f["severity"] == "CRITICAL"),
        "warning_count": sum(1 for f in findings if f["severity"] == "WARNING"),
        "info_count": sum(1 for f in findings if f["severity"] == "INFO"),
        "findings": findings,
    }


def render_diff_markdown(diffs: list[dict[str, Any]]) -> str:
    lines = [
        "# FSA NSLDS / MyAidData Snapshot Diff Report",
        "",
        f"Generated: {today_iso()}",
        "",
    ]
    if not diffs:
        lines.append("Need at least two NSLDS snapshots in `data/nslds_snapshots/` to compute a diff.")
        lines.append("")
        return "\n".join(lines)

    for diff in diffs:
        lines.append(
            f"## {diff['old_snapshot_date']} ({diff['old_doc_id']}) → "
            f"{diff['new_snapshot_date']} ({diff['new_doc_id']})"
        )
        lines.append("")
        lines.append(
            f"- **Critical alerts:** {diff['critical_count']} | "
            f"**Warnings:** {diff['warning_count']} | "
            f"**Info changes:** {diff['info_count']}"
        )
        lines.append("")
        if not diff["findings"]:
            lines.append("No differences detected between these snapshots.")
            lines.append("")
            continue
        lines.append("| Severity | Loan Award ID | Field | Old | New | Details |")
        lines.append("|---|---|---|---|---|---|")
        for f in diff["findings"]:
            lines.append(
                f"| **{f['severity']}** | `{f['loan_key']}` | `{f['field']}` | "
                f"{f['old']} | {f['new']} | {f['message']} |"
            )
        lines.append("")
    return "\n".join(lines)


def run_nslds_diff(
    snapshots_dir: Path | None = None,
    reports_dir: Path | None = None,
    compare_all: bool = False,
) -> tuple[list[dict[str, Any]], Path]:
    snaps = list_snapshots(snapshots_dir)
    diffs: list[dict[str, Any]] = []
    if len(snaps) >= 2:
        pairs = list(zip(snaps[:-1], snaps[1:])) if compare_all else [(snaps[-2], snaps[-1])]
        for old_p, new_p in pairs:
            old_snap = json.loads(old_p.read_text(encoding="utf-8"))
            new_snap = json.loads(new_p.read_text(encoding="utf-8"))
            diffs.append(diff_snapshots(old_snap, new_snap))

    out_dir = reports_dir if reports_dir is not None else resolve_root(None) / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "nslds_diff_report.md"
    atomic_write_text(out_path, render_diff_markdown(diffs))
    return diffs, out_path


def sync_loans_from_latest_snapshot(
    snapshots_dir: Path | None = None,
    data_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Locked wrapper: holds the vault lock for the whole read-modify-write (see common.vault_lock)."""
    with vault_lock(data_dir if data_dir is not None else resolve_root(None) / "data"):
        return _sync_loans_from_latest_snapshot_locked(snapshots_dir=snapshots_dir, data_dir=data_dir, dry_run=dry_run)


def _sync_loans_from_latest_snapshot_locked(
    snapshots_dir: Path | None = None,
    data_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Bootstrap or refresh data/loans.csv balances/status from the latest NSLDS snapshot."""
    snaps = list_snapshots(snapshots_dir)
    if not snaps:
        return {"updated": 0, "added": 0, "message": "No NSLDS snapshots found."}
    latest = json.loads(snaps[-1].read_text(encoding="utf-8"))
    existing = read_csv("loans.csv", data_dir=data_dir, preserve_whitespace=True)
    by_award = {r["fsa_award_id"].strip(): r for r in existing if r.get("fsa_award_id", "").strip()}

    added = 0
    updated = 0
    # Number new loans after the highest existing LOAN-NN (row count would reuse IDs after gaps/deletions)
    existing_nums = [
        int(m.group(1)) for r in existing if (m := re.match(r"^LOAN-(\d+)$", r.get("loan_id", "").strip()))
    ]
    next_num = max(existing_nums, default=0) + 1

    for loan in latest.get("loans", []):
        award_id = loan.get("loan_award_id", "").strip()
        if not award_id:
            continue
        pslf_elig, pslf_elig_note = _classify_pslf_loan_eligibility(
            loan.get("loan_type", ""), loan.get("loan_type_code", "")
        )
        is_sub = "SUBSIDIZED" in (loan.get("loan_type") or "").upper() and "UNSUBSIDIZED" not in (
            loan.get("loan_type") or ""
        ).upper()
        sub_label = "subsidized" if is_sub else ("unsubsidized" if "UNSUBSIDIZED" in (loan.get("loan_type") or "").upper() else "")
        prin = loan.get("outstanding_principal")
        active = "yes" if (prin is None or prin > 0) else "no"
        snap_date = latest.get("snapshot_date") or today_iso()
        snap_doc = latest.get("source_doc_id") or snaps[-1].name

        if award_id in by_award:
            row = by_award[award_id]
            proposed: dict[str, str] = {
                "current_principal": "" if prin is None else f"{prin:.2f}",
                "active_flag": active,
            }
            if loan.get("outstanding_interest") is not None:
                proposed["current_interest"] = f"{loan['outstanding_interest']:.2f}"
            if loan.get("interest_rate_pct") is not None:
                proposed["interest_rate_pct"] = f"{loan['interest_rate_pct']:.3f}"
            if loan.get("servicer_name"):
                proposed["current_servicer"] = loan["servicer_name"]
            if loan.get("repayment_plan_type"):
                proposed["repayment_plan"] = loan["repayment_plan_type"]
            if loan.get("current_loan_status_description") or loan.get("current_loan_status"):
                proposed["loan_status"] = loan.get("current_loan_status_description") or loan.get("current_loan_status")

            changes: list[str] = []
            for field, new_val in proposed.items():
                old_val = row.get(field, "").strip()
                if old_val != new_val:
                    if old_val:
                        changes.append(f"{field}: {old_val} -> {new_val}")
                    if field == "current_servicer" and old_val:
                        prev_list = [s.strip() for s in row.get("previous_servicers", "").split(";") if s.strip()]
                        if old_val not in prev_list:
                            prev_list.append(old_val)
                            row["previous_servicers"] = ";".join(prev_list)
                    row[field] = new_val

            if changes:
                prev_ver = row.get("last_verified_date", "").strip()
                ver_tag = f"; prev verified {prev_ver}" if prev_ver else ""
                history_entry = f"[sync {snap_date} {snap_doc}{ver_tag}] " + "; ".join(changes)
                existing_notes = row.get("notes", "")
                row["notes"] = f"{existing_notes} | {history_entry}" if existing_notes.strip() else history_entry
            if row.get("last_verified_date", "").strip() != snap_date:
                row["last_verified_date"] = snap_date
            updated += 1
        else:
            loan_id = f"LOAN-{next_num:02d}"
            next_num += 1
            note_parts = [f"Bootstrapped from NSLDS snapshot {latest.get('source_doc_id', '')}".strip()]
            if pslf_elig_note:
                note_parts.append(pslf_elig_note)
            new_row = {
                "loan_id": loan_id,
                "loan_label": f"{loan.get('loan_type', 'Federal Loan')} ({loan.get('loan_date', '')[:4]})".strip(),
                "fsa_award_id": award_id,
                "mohela_loan_seq": "",
                "nslds_loan_type": loan.get("loan_type", ""),
                "subsidized_status": sub_label,
                "disbursement_date": loan.get("loan_date", ""),
                "original_principal": "" if loan.get("loan_amount") is None else f"{loan['loan_amount']:.2f}",
                "current_principal": "" if prin is None else f"{prin:.2f}",
                "current_interest": ""
                if loan.get("outstanding_interest") is None
                else f"{loan['outstanding_interest']:.2f}",
                "interest_rate_pct": ""
                if loan.get("interest_rate_pct") is None
                else f"{loan['interest_rate_pct']:.3f}",
                "current_servicer": loan.get("servicer_name", ""),
                "previous_servicers": "",
                "repayment_plan": loan.get("repayment_plan_type", ""),
                "loan_status": loan.get("current_loan_status_description") or loan.get("current_loan_status", ""),
                "pslf_eligible_loan": pslf_elig,
                "consolidated_into_loan_id": "",
                "active_flag": active,
                "last_verified_date": snap_date,
                "notes": "; ".join(note_parts),
            }
            existing.append(new_row)
            by_award[award_id] = new_row
            added += 1

    if not dry_run and (added or updated):
        write_csv("loans.csv", existing, data_dir=data_dir)
    return {
        "snapshot": snaps[-1].name,
        "added": added,
        "updated": updated,
        "dry_run": dry_run,
    }

"""PSLF, payment, dispute, and NSLDS reconciliation engine."""

from __future__ import annotations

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
    PROJECT_ROOT,
    iter_year_months,
    parse_float,
    parse_iso_date,
    read_csv,
    split_refs,
    today_iso,
    validate_data,
    write_csv,
)
from nslds_parser import diff_snapshots, list_snapshots


# loan_status / repayment_plan are free text in both status_history.csv and pslf_monthly_tracker.csv.
# Map common wordings to a category and compare categories only; anything unrecognized is NOT compared
# (an unknown wording is not evidence of a conflict).
_PLAN_PATTERNS: list[tuple[str, str]] = [
    ("save", r"\bsave\b|\brepaye\b|saving on a valuable education|revised pay as you earn"),
    ("paye", r"\bpaye\b|pay as you earn"),
    ("ibr", r"\bibr\b|income[- ]based"),
    ("icr", r"\bicr\b|income[- ]contingent"),
    ("rap", r"\brap\b|repayment assistance plan"),
    ("graduated", r"graduated"),
    ("extended", r"extended"),
    ("standard", r"standard"),
]
_STATUS_PATTERNS: list[tuple[str, str]] = [
    ("forbearance", r"^fb$|forbear"),
    ("deferment", r"^da$|defer"),
    ("grace", r"^ig$|\bgrace\b"),
    ("paid_consolidated", r"^pc$|paid.*consolidat"),
    ("paid_in_full", r"^p[fn]$|paid in full"),
    ("default", r"^d[fl]$|default"),
    ("repayment", r"^rp$|repayment|repaying"),
]


def _categorize(value: str, patterns: list[tuple[str, str]]) -> str:
    v = (value or "").strip().lower()
    if not v:
        return ""
    for cat, pat in patterns:
        if re.search(pat, v):
            return cat
    return ""


def normalize_plan(value: str) -> str:
    return _categorize(value, _PLAN_PATTERNS)


def normalize_loan_status(value: str) -> str:
    return _categorize(value, _STATUS_PATTERNS)


def _month_ranges(months: list[str]) -> str:
    """Compress sorted YYYY-MM strings into 'a..b' runs."""
    out: list[str] = []
    ms = sorted(set(months))
    i = 0
    while i < len(ms):
        j = i
        while j + 1 < len(ms) and iter_year_months(ms[j], ms[j + 1])[1:] == [ms[j + 1]]:
            j += 1
        out.append(ms[i] if i == j else f"{ms[i]}..{ms[j]}")
        i = j + 1
    return ", ".join(out)


def generate_pslf_grid(
    start_ym: str,
    end_ym: str,
    loan_ids: list[str] | None = None,
    employer_id: str = "",
    root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Locked wrapper: holds the vault lock for the whole read-modify-write (see common.vault_lock)."""
    with vault_lock(resolve_root(root) / "data"):
        return _generate_pslf_grid_locked(start_ym=start_ym, end_ym=end_ym, loan_ids=loan_ids, employer_id=employer_id, root=root, dry_run=dry_run)


def _generate_pslf_grid_locked(
    start_ym: str,
    end_ym: str,
    loan_ids: list[str] | None = None,
    employer_id: str = "",
    root: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Scaffold missing (year_month, loan_id) rows in data/pslf_monthly_tracker.csv without overwriting existing rows."""
    base = resolve_root(root)
    data_dir = base / "data"
    loans = read_csv("loans.csv", data_dir=data_dir)
    if loan_ids:
        target_loans = loan_ids
    else:
        target_loans = [
            r["loan_id"]
            for r in loans
            if r.get("loan_id") and (r.get("active_flag", "yes").lower() != "no")
        ]
    if not target_loans:
        return {"added": 0, "message": "No target loans found. Add rows to data/loans.csv or pass --loans."}

    existing = read_csv("pslf_monthly_tracker.csv", data_dir=data_dir, preserve_whitespace=True)
    existing_keys = {(r.get("year_month", "").strip(), r.get("loan_id", "").strip()) for r in existing}
    months = iter_year_months(start_ym, end_ym)

    new_rows: list[dict[str, str]] = []
    for ym in months:
        for lid in target_loans:
            if (ym, lid) in existing_keys:
                continue
            new_rows.append(
                {
                    "year_month": ym,
                    "loan_id": lid,
                    "employer_id": employer_id,
                    "employment_certified": "no" if not employer_id else "eligible_uncertified",
                    "repayment_plan": "",
                    "loan_status": "",
                    "payment_made": "",
                    "expected_pslf_status": "",
                    "fsa_reported_status": "unknown",
                    "mohela_reported_status": "unknown",
                    "discrepancy_flag": "none",
                    "buyback_eligible": "no",
                    "evidence_doc_ids": "",
                    "dispute_id": "",
                    "last_checked_date": "",
                    "notes": "",
                }
            )

    if new_rows and not dry_run:
        combined = existing + new_rows
        combined.sort(key=lambda r: (r.get("year_month", "").strip(), r.get("loan_id", "").strip()))
        write_csv("pslf_monthly_tracker.csv", combined, data_dir=data_dir)

    return {
        "added": len(new_rows),
        "months": len(months),
        "loans": target_loans,
        "dry_run": dry_run,
    }


def reconcile_all(root: Path | None = None) -> dict[str, Any]:
    """Run full cross-table audit across loans, PSLF tracker, payments, disputes, documents, and NSLDS."""
    base = resolve_root(root)
    data_dir = base / "data"
    snaps_dir = data_dir / "nslds_snapshots"
    today = today_iso()
    today_date = dt.date.fromisoformat(today)

    loans = read_csv("loans.csv", data_dir=data_dir)
    employers = read_csv("employers.csv", data_dir=data_dir)
    manifest = read_csv("document_manifest.csv", data_dir=data_dir)
    pslf_rows = read_csv("pslf_monthly_tracker.csv", data_dir=data_dir)
    payments = read_csv("payments_ledger.csv", data_dir=data_dir)
    statuses = read_csv("status_history.csv", data_dir=data_dir)
    disputes = read_csv("disputes_log.csv", data_dir=data_dir)
    comms = read_csv("communications_log.csv", data_dir=data_dir)

    # Load latest NSLDS snapshot & latest diff if >= 2 snapshots exist
    snap_paths = list_snapshots(snaps_dir)
    latest_nslds: dict[str, Any] | None = None
    latest_nslds_diff: dict[str, Any] | None = None
    nslds_by_award: dict[str, dict[str, Any]] = {}
    if snap_paths:
        latest_nslds = json.loads(snap_paths[-1].read_text(encoding="utf-8"))
        for l in latest_nslds.get("loans", []):
            if l.get("loan_award_id"):
                nslds_by_award[l["loan_award_id"]] = l
    if len(snap_paths) >= 2:
        prev_nslds = json.loads(snap_paths[-2].read_text(encoding="utf-8"))
        assert latest_nslds is not None
        latest_nslds_diff = diff_snapshots(prev_nslds, latest_nslds)

    # 1. Per-loan PSLF summary
    pslf_by_loan: dict[str, list[dict[str, str]]] = {}
    for row in pslf_rows:
        pslf_by_loan.setdefault(row.get("loan_id", "UNKNOWN"), []).append(row)

    loan_summaries: list[dict[str, Any]] = []
    discrepant_months: list[dict[str, str]] = []
    buyback_months: list[dict[str, str]] = []
    alerts: list[dict[str, str]] = []

    known_loan_ids = [r["loan_id"] for r in loans if r.get("loan_id")]
    extra_loan_ids = sorted(set(pslf_by_loan.keys()) - set(known_loan_ids))
    loan_lookup = {r["loan_id"]: r for r in loans if r.get("loan_id")}
    active_loan_ids = [
        r["loan_id"] for r in loans if r.get("loan_id") and (r.get("active_flag", "yes").lower() != "no")
    ]

    # Map consolidation targets to their pre-consolidation source loan_ids
    consolidated_children: dict[str, list[str]] = {}
    for r in loans:
        parent_id = r.get("consolidated_into_loan_id", "").strip()
        child_id = r.get("loan_id", "").strip()
        if parent_id and child_id:
            consolidated_children.setdefault(parent_id, []).append(child_id)

    # Index tracker rows by (year_month, loan_id) for cross-table checks
    tracker_index: dict[tuple[str, str], dict[str, str]] = {
        (r.get("year_month", ""), r.get("loan_id", "")): r for r in pslf_rows
    }
    discrepant_by_key: dict[tuple[str, str], dict[str, str]] = {}

    def _flag_tracker_discrepancy(row: dict[str, str], reason: str) -> None:
        key = (row.get("year_month", ""), row.get("loan_id", ""))
        existing = discrepant_by_key.get(key)
        if existing is None:
            copy = dict(row)
            dflag = copy.get("discrepancy_flag", "").lower()
            if not dflag or dflag == "none":
                copy["discrepancy_flag"] = reason
            discrepant_by_key[key] = copy
            discrepant_months.append(copy)
        else:
            cur = existing.get("discrepancy_flag", "")
            if reason and reason not in cur:
                existing["discrepancy_flag"] = f"{cur}; {reason}" if cur and cur != "none" else reason

    total_active_principal = 0.0
    total_active_interest = 0.0

    for lid in known_loan_ids + extra_loan_ids:
        lmeta = loan_lookup.get(lid, {})
        rows = sorted(pslf_by_loan.get(lid, []), key=lambda r: r.get("year_month", ""))

        prin = parse_float(lmeta.get("current_principal")) or 0.0
        intr = parse_float(lmeta.get("current_interest")) or 0.0
        is_active = (lmeta.get("active_flag", "yes").lower() != "no")
        if is_active:
            total_active_principal += prin
            total_active_interest += intr

        exp_qual = 0
        exp_needs_ecf = 0
        fsa_qual = 0
        fsa_needs_ecf = 0
        fsa_inelig = 0
        buyback_cnt = 0
        mohela_fsa_months: dict[tuple[str, str], list[str]] = {}

        for r in rows:
            exp_st = r.get("expected_pslf_status", "").lower()
            fsa_st = r.get("fsa_reported_status", "").lower()
            mohela_st = r.get("mohela_reported_status", "").lower()
            dflag = r.get("discrepancy_flag", "").lower()
            bb = r.get("buyback_eligible", "").lower()

            if exp_st == "qualifying":
                exp_qual += 1
            elif exp_st == "eligible_needs_ecf":
                exp_needs_ecf += 1

            if fsa_st == "qualifying":
                fsa_qual += 1
            elif fsa_st == "needs_employment_certification":
                fsa_needs_ecf += 1
            elif fsa_st in ("ineligible", "missing"):
                fsa_inelig += 1

            if bb in ("yes", "potential"):
                buyback_cnt += 1
                buyback_months.append(r)

            implicit_mismatch = (
                (exp_st == "qualifying" and fsa_st not in ("", "unknown", "qualifying"))
                or (exp_st == "eligible_needs_ecf" and fsa_st in ("ineligible", "missing"))
            )
            mohela_fsa_mismatch = (
                mohela_st not in ("", "unknown", "n/a")
                and fsa_st not in ("", "unknown")
                and (
                    (mohela_st == "qualifying" and fsa_st != "qualifying")
                    or (mohela_st in ("ineligible", "missing") and fsa_st == "qualifying")
                )
            )
            if dflag and dflag != "none":
                _flag_tracker_discrepancy(r, dflag)
            if implicit_mismatch:
                _flag_tracker_discrepancy(r, f"mismatch:{exp_st}_vs_fsa:{fsa_st}")
            if mohela_fsa_mismatch:
                reason = f"mismatch:mohela:{mohela_st}_vs_fsa:{fsa_st}"
                _flag_tracker_discrepancy(r, reason)
                mohela_fsa_months.setdefault((mohela_st, fsa_st), []).append(r.get("year_month", ""))

        for (mohela_st, fsa_st), months in mohela_fsa_months.items():
            alerts.append(
                {
                    "severity": "WARNING",
                    "category": "PSLF_MOHELA_FSA_MISMATCH",
                    "message": (
                        f"Loan {lid}: MOHELA reports '{mohela_st}' but FSA reports '{fsa_st}' "
                        f"in {len(months)} month(s): {_month_ranges(months)}."
                    ),
                }
            )

        award_id = lmeta.get("fsa_award_id", "")
        nslds_loan = nslds_by_award.get(award_id, {})
        nslds_pslf = nslds_loan.get("pslf_cumulative_matched_months")

        # Consolidation loans carry pre-consolidation qualifying months in NSLDS that may not
        # appear as rows under the consolidation loan's own ID in pslf_monthly_tracker.csv.
        is_consolidation = bool(consolidated_children.get(lid)) or (
            "CONSOLIDAT" in (lmeta.get("nslds_loan_type", "") + " " + lmeta.get("loan_label", "")).upper()
        )
        combined_qual_months = {r.get("year_month", "") for r in rows if r.get("fsa_reported_status", "").lower() == "qualifying"}
        for child_id in consolidated_children.get(lid, []):
            for cr in pslf_by_loan.get(child_id, []):
                if cr.get("fsa_reported_status", "").lower() == "qualifying":
                    combined_qual_months.add(cr.get("year_month", ""))
        combined_fsa_qual = len(combined_qual_months)

        if nslds_pslf is not None and rows:
            if is_consolidation:
                # Only alert on consolidation loans if NSLDS reports FEWER months than tracked qualifying months
                if nslds_pslf < combined_fsa_qual:
                    alerts.append(
                        {
                            "severity": "WARNING",
                            "category": "PSLF_NSLDS_MISMATCH",
                            "message": (
                                f"Consolidation loan {lid} ({award_id}): NSLDS shows only {nslds_pslf} cumulative "
                                f"matched months, fewer than {combined_fsa_qual} tracked FSA-qualifying months."
                            ),
                        }
                    )
            elif nslds_pslf != fsa_qual:
                alerts.append(
                    {
                        "severity": "WARNING",
                        "category": "PSLF_NSLDS_MISMATCH",
                        "message": (
                            f"Loan {lid} ({award_id}): NSLDS shows {nslds_pslf} cumulative matched months, "
                            f"but pslf_monthly_tracker.csv has {fsa_qual} FSA-qualifying rows."
                        ),
                    }
                )

        loan_summaries.append(
            {
                "loan_id": lid,
                "loan_label": lmeta.get("loan_label", lid),
                "fsa_award_id": award_id,
                "mohela_loan_seq": lmeta.get("mohela_loan_seq", ""),
                "active": is_active,
                "is_consolidation": is_consolidation,
                "current_principal": round(prin, 2),
                "current_interest": round(intr, 2),
                "total_balance": round(prin + intr, 2),
                "interest_rate_pct": lmeta.get("interest_rate_pct", ""),
                "repayment_plan": lmeta.get("repayment_plan", ""),
                "loan_status": lmeta.get("loan_status", ""),
                "tracked_months": len(rows),
                "expected_qualifying": exp_qual,
                "expected_needs_ecf": exp_needs_ecf,
                "fsa_qualifying": fsa_qual,
                "combined_fsa_qualifying": combined_fsa_qual,
                "fsa_needs_ecf": fsa_needs_ecf,
                "fsa_ineligible_or_missing": fsa_inelig,
                "nslds_matched_months": nslds_pslf,
                "buyback_candidates": buyback_cnt,
                "discrepancy_months": 0,  # finalized after cross-table checks below
                "remaining_to_120_fsa": max(0, 120 - fsa_qual),
                "remaining_to_120_expected": max(0, 120 - (exp_qual + exp_needs_ecf)),
                "remaining_with_buyback": max(0, 120 - (exp_qual + exp_needs_ecf + buyback_cnt)),
            }
        )

    # 2. Payment ledger anomalies & cross-check against pslf_monthly_tracker.csv
    payment_anomalies: list[dict[str, str]] = []
    payment_anomaly_groups: dict[tuple[str, ...], dict[str, Any]] = {}
    payment_tracker_groups: dict[tuple[str, str], tuple[list[str], list[str]]] = {}
    for p in payments:
        reasons: list[str] = []
        dflag = p.get("discrepancy_flag", "").lower()
        if dflag and dflag != "none":
            reasons.append(f"flagged:{dflag}")
        if p.get("bank_confirmed", "").lower() == "yes" and p.get("servicer_posted", "").lower() not in ("yes", ""):
            reasons.append("bank_confirmed_not_posted_by_servicer")
        billed = parse_float(p.get("amount_billed"))
        paid = parse_float(p.get("amount_paid"))
        if billed is not None and paid is not None and billed > 0 and paid + 0.01 < billed:
            reasons.append(f"paid_less_than_billed(${paid:.2f}<${billed:.2f})")
        if paid is not None and paid > 0 and p.get("pslf_counted", "").lower() == "no":
            reasons.append("payment_made_but_not_pslf_counted")
        if reasons:
            item = dict(p)
            item["anomaly_reasons"] = "; ".join(reasons)
            payment_anomalies.append(item)
            # Group alerts by (loan, reasons) so 20 months of the same problem read as one alert.
            # paid_less_than_billed carries amounts, so it stays per payment.
            group_key = (p.get("loan_id", ""), item["anomaly_reasons"])
            if "paid_less_than_billed" in item["anomaly_reasons"]:
                group_key = group_key + (p.get("payment_id", ""),)
            g = payment_anomaly_groups.setdefault(group_key, {"months": [], "pids": [], "undated": 0})
            ym = (p.get("payment_date") or p.get("due_date") or "")[:7]
            if re.match(r"^\d{4}-(0[1-9]|1[0-2])$", ym):
                g["months"].append(ym)
            else:
                g["undated"] += 1
            if p.get("payment_id"):
                g["pids"].append(p["payment_id"])

        # Cross-check payment against matching pslf_monthly_tracker row(s)
        bp = p.get("billing_period", "")
        if re.match(r"^\d{4}-(0[1-9]|1[0-2])$", bp):
            pay_ym = bp
        elif parse_iso_date(p.get("due_date")):
            pay_ym = p["due_date"][:7]
        elif parse_iso_date(p.get("payment_date")):
            pay_ym = p["payment_date"][:7]
        else:
            pay_ym = ""

        if pay_ym:
            plid = p.get("loan_id", "").strip()
            target_lids = active_loan_ids if plid.upper() == "ALL" else ([plid] if plid else [])
            for lid in target_lids:
                trow = tracker_index.get((pay_ym, lid))
                if trow is None:
                    continue
                t_paid = trow.get("payment_made", "").lower()
                t_fsa = trow.get("fsa_reported_status", "").lower()
                p_counted = p.get("pslf_counted", "").lower()
                bank_ok = p.get("bank_confirmed", "").lower() == "yes"
                posted_ok = p.get("servicer_posted", "").lower() == "yes"
                has_paid = (paid is not None and paid > 0) or bank_ok

                conflicts: list[str] = []
                if has_paid and t_paid == "no":
                    conflicts.append("payment_in_ledger_but_tracker_payment_made_no")
                if has_paid and (bank_ok or posted_ok) and t_fsa in ("ineligible", "missing"):
                    conflicts.append(f"confirmed_payment_but_fsa_{t_fsa}")
                if p_counted == "yes" and t_fsa in ("ineligible", "missing"):
                    conflicts.append(f"ledger_pslf_counted_yes_but_fsa_{t_fsa}")
                elif p_counted == "no" and t_fsa == "qualifying":
                    conflicts.append("ledger_pslf_counted_no_but_fsa_qualifying")

                for c_reason in conflicts:
                    _flag_tracker_discrepancy(trow, f"payment_mismatch:{c_reason}")
                    g_months, g_pids = payment_tracker_groups.setdefault((lid, c_reason), ([], []))
                    g_months.append(pay_ym)
                    if p.get("payment_id"):
                        g_pids.append(p["payment_id"])

    for gkey, g in payment_anomaly_groups.items():
        lid, reasons = gkey[0], gkey[1]
        n = len(g["pids"]) or (len(g["months"]) + g["undated"])
        when = _month_ranges(g["months"]) if g["months"] else "undated"
        if g["undated"] and g["months"]:
            when += f", {g['undated']} undated"
        alerts.append(
            {
                "severity": "WARNING",
                "category": "PAYMENT_ANOMALY",
                "message": (
                    f"Loan {lid or '(no loan)'}: {n} payment(s) with {reasons} in {when}"
                    f" (payments: {', '.join(g['pids'])})."
                ),
            }
        )

    for (lid, c_reason), (g_months, g_pids) in sorted(payment_tracker_groups.items()):
        pid_note = f" (payments: {', '.join(sorted(set(g_pids)))})" if g_pids else ""
        alerts.append(
            {
                "severity": "WARNING",
                "category": "PAYMENT_TRACKER_MISMATCH",
                "message": (
                    f"Loan {lid}: {c_reason} in {len(set(g_months))} month(s): "
                    f"{_month_ranges(g_months)}{pid_note}."
                ),
            }
        )

    # 2b. Cross-check status_history.csv against pslf_monthly_tracker.csv
    # Sort events per (loan_id, source) so open-ended events stop at the next event's effective_date
    status_groups: dict[tuple[str, str], list[dict[str, str]]] = {}
    for s in statuses:
        if parse_iso_date(s.get("effective_date")):
            status_groups.setdefault((s.get("loan_id", "").strip(), s.get("source", "").strip().lower()), []).append(s)

    for (slid, _src), group in status_groups.items():
        group.sort(key=lambda r: r.get("effective_date", ""))
        target_lids = active_loan_ids if slid.upper() == "ALL" else ([slid] if slid else [])
        for idx, s in enumerate(group):
            eff_ym = s["effective_date"][:7]
            end_d = parse_iso_date(s.get("end_date"))
            if end_d:
                end_ym: str | None = end_d.isoformat()[:7]
            elif idx + 1 < len(group):
                next_eff = dt.date.fromisoformat(group[idx + 1]["effective_date"])
                prev_day = next_eff - dt.timedelta(days=1)
                end_ym = prev_day.isoformat()[:7]
            else:
                end_ym = None

            s_counts = s.get("counts_for_pslf", "").lower()
            s_status = normalize_loan_status(s.get("loan_status", ""))
            s_plan = normalize_plan(s.get("repayment_plan", ""))

            for lid in target_lids:
                # One alert per (event, loan, reason), listing the affected months, instead of one per month
                months_by_reason: dict[str, list[str]] = {}
                for trow in pslf_by_loan.get(lid, []):
                    ym = trow.get("year_month", "")
                    if not ym or ym < eff_ym or (end_ym is not None and ym > end_ym):
                        continue
                    t_fsa = trow.get("fsa_reported_status", "").lower()
                    t_exp = trow.get("expected_pslf_status", "").lower()
                    t_status = normalize_loan_status(trow.get("loan_status", ""))
                    t_plan = normalize_plan(trow.get("repayment_plan", ""))

                    conflicts = []
                    if s_counts == "yes" and t_fsa in ("ineligible", "missing"):
                        conflicts.append(f"status_counts_for_pslf_yes_but_fsa_{t_fsa}")
                    elif s_counts == "no" and (t_exp == "qualifying" or t_fsa == "qualifying"):
                        conflicts.append("status_counts_for_pslf_no_but_tracker_qualifying")
                    if s_status and t_status and s_status != t_status:
                        conflicts.append(f"status_history({s_status})_vs_tracker({t_status})")
                    if s_plan and t_plan and s_plan != t_plan:
                        conflicts.append(f"plan_history({s_plan})_vs_tracker({t_plan})")

                    for c_reason in conflicts:
                        _flag_tracker_discrepancy(trow, f"status_mismatch:{c_reason}")
                        months_by_reason.setdefault(c_reason, []).append(ym)

                for c_reason, months in months_by_reason.items():
                    alerts.append(
                        {
                            "severity": "WARNING",
                            "category": "STATUS_TRACKER_MISMATCH",
                            "message": (
                                f"Loan {lid}, status event {s.get('status_event_id', '')}: {c_reason} "
                                f"in {len(months)} month(s): {_month_ranges(months)}."
                            ),
                        }
                    )

    # Finalize per-loan discrepancy counts after all cross-table checks
    discrep_counts_by_loan: dict[str, int] = {}
    for (_ym, lid) in discrepant_by_key:
        discrep_counts_by_loan[lid] = discrep_counts_by_loan.get(lid, 0) + 1
    for lsum in loan_summaries:
        lsum["discrepancy_months"] = discrep_counts_by_loan.get(lsum["loan_id"], 0)

    # 3. Disputes & overdue follow-ups (strict ISO date comparison, never string <)
    closed_statuses = {"resolved", "closed", "withdrawn"}
    open_disputes = [d for d in disputes if d.get("status", "open").lower() not in closed_statuses]
    overdue_disputes = []
    for d in open_disputes:
        fdate = d.get("next_followup_date", "")
        parsed_fdate = parse_iso_date(fdate)
        if parsed_fdate is not None and parsed_fdate < today_date:
            overdue_disputes.append(d)
            alerts.append(
                {
                    "severity": "CRITICAL",
                    "category": "OVERDUE_DISPUTE",
                    "message": f"Dispute {d.get('dispute_id')} ({d.get('agency')}) follow-up was due {fdate}: {d.get('summary')}",
                }
            )

    overdue_comms = []
    for c in comms:
        fdate = c.get("followup_due_date", "")
        parsed_fdate = parse_iso_date(fdate)
        if parsed_fdate is not None and parsed_fdate < today_date and c.get("promises_made"):
            overdue_comms.append(c)

    # 4. NSLDS diff alerts
    if latest_nslds_diff:
        for f in latest_nslds_diff.get("findings", []):
            if f["severity"] in ("CRITICAL", "WARNING"):
                alerts.append(
                    {
                        "severity": f["severity"],
                        "category": "NSLDS_DIFF",
                        "message": f"[NSLDS {latest_nslds_diff['old_snapshot_date']}->{latest_nslds_diff['new_snapshot_date']}] {f['message']}",
                    }
                )

    # 5. Document review backlog
    raw_docs = [m for m in manifest if m.get("review_status", "raw").lower() == "raw"]
    cataloged_docs = [m for m in manifest if m.get("review_status", "").lower() == "cataloged"]
    verified_docs = [m for m in manifest if m.get("review_status", "").lower() == "verified"]
    low_text_docs = [
        m for m in manifest if (int(m.get("text_chars") or 0) < 25) and m.get("file_ext", "").lower() in ("pdf", "png", "jpg", "jpeg", "heic")
    ]

    # 6. Referential integrity warnings
    integrity_warnings = validate_data(root=base)
    for w in integrity_warnings:
        alerts.append({"severity": "WARNING", "category": "DATA_INTEGRITY", "message": w})

    sev_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
    alerts.sort(key=lambda a: (sev_rank.get(a["severity"], 9), a["category"], a["message"]))

    max_fsa_qual = max((l["fsa_qualifying"] for l in loan_summaries), default=0)
    active_nslds = [l["nslds_matched_months"] for l in loan_summaries if l["active"] and l["nslds_matched_months"] is not None]
    max_nslds_active = max(active_nslds) if active_nslds else None
    max_exp_qual = max((l["expected_qualifying"] + l["expected_needs_ecf"] for l in loan_summaries), default=0)

    return {
        "generated_date": today,
        "kpis": {
            "active_loan_count": sum(1 for l in loan_summaries if l["active"]),
            "total_loan_count": len(loan_summaries),
            "total_active_principal": round(total_active_principal, 2),
            "total_active_interest": round(total_active_interest, 2),
            "total_active_balance": round(total_active_principal + total_active_interest, 2),
            "max_fsa_qualifying": max_fsa_qual,
            "max_nslds_matched_active": max_nslds_active,
            "max_expected_qualifying_incl_uncertified": max_exp_qual,
            "discrepancy_month_rows": len(discrepant_months),
            "buyback_candidate_rows": len(buyback_months),
            "payment_anomaly_count": len(payment_anomalies),
            "open_dispute_count": len(open_disputes),
            "overdue_dispute_count": len(overdue_disputes),
            "total_documents": len(manifest),
            "unreviewed_raw_documents": len(raw_docs),
            "cataloged_documents": len(cataloged_docs),
            "verified_documents": len(verified_docs),
            "low_text_ocr_documents": len(low_text_docs),
            "nslds_snapshot_count": len(snap_paths),
            "critical_alert_count": sum(1 for a in alerts if a["severity"] == "CRITICAL"),
            "warning_alert_count": sum(1 for a in alerts if a["severity"] == "WARNING"),
        },
        "alerts": alerts,
        "loans": loan_summaries,
        "employers": employers,
        "discrepant_months": discrepant_months,
        "buyback_months": buyback_months,
        "payment_anomalies": payment_anomalies,
        "open_disputes": open_disputes,
        "all_disputes": disputes,
        "communications": comms,
        "overdue_comms": overdue_comms,
        "status_history": statuses,
        "documents": manifest,
        "latest_nslds": latest_nslds,
        "latest_nslds_diff": latest_nslds_diff,
        "integrity_warnings": integrity_warnings,
    }

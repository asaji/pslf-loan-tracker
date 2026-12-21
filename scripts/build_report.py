"""Generate Markdown audit summaries, static single-file HTML dashboard, and dispute evidence packets."""

from __future__ import annotations

import html
import shutil
from pathlib import Path
from typing import Any

from common import (
    resolve_root,
    PROJECT_ROOT,
    REPORTS_DIR,
    atomic_write_text,
    read_csv,
    sha256_file,
    split_refs,
    today_iso,
)


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val))


def build_audit_markdown(summary: dict[str, Any], borrower_label: str = "") -> str:
    k = summary["kpis"]
    title = f"# Student Loan & PSLF Audit Summary — {borrower_label}" if borrower_label else "# Student Loan & PSLF Audit Summary"
    lines = [
        title,
        "",
        f"Generated: `{summary['generated_date']}`",
        "",
        "## Key Metrics",
        "",
        f"- **Active Loans:** {k['active_loan_count']} (Total tracked: {k['total_loan_count']})",
        f"- **Total Active Balance:** ${k['total_active_balance']:,.2f} "
        f"(Principal: ${k['total_active_principal']:,.2f} | Interest: ${k['total_active_interest']:,.2f})",
        f"- **Highest FSA Qualifying PSLF Count:** {k['max_fsa_qualifying']} / 120 "
        f"(Expected incl. uncertified: {k['max_expected_qualifying_incl_uncertified']} / 120)",
        f"- **Discrepant PSLF Month-Rows:** {k['discrepancy_month_rows']} | **Buyback Candidates:** {k['buyback_candidate_rows']}",
        f"- **Payment Anomalies:** {k['payment_anomaly_count']}",
        f"- **Open Disputes:** {k['open_dispute_count']} (Overdue follow-ups: {k['overdue_dispute_count']})",
        f"- **Archived Documents:** {k['total_documents']} "
        f"(Raw/unreviewed: {k['unreviewed_raw_documents']}, Cataloged: {k['cataloged_documents']}, Verified: {k['verified_documents']})",
        f"- **NSLDS Snapshots:** {k['nslds_snapshot_count']}",
        f"- **Alerts:** {k['critical_alert_count']} CRITICAL, {k['warning_alert_count']} WARNING",
        "",
    ]

    if summary["alerts"]:
        lines.append("## Active Alerts")
        lines.append("")
        for a in summary["alerts"]:
            lines.append(f"- **[{a['severity']}]** `{a['category']}` — {a['message']}")
        lines.append("")

    lines.append("## Per-Loan PSLF Progress")
    lines.append("")
    if not summary["loans"]:
        lines.append("_No loans recorded yet in `data/loans.csv`. Ingest an FSA NSLDS export and run `./loanctl sync-nslds-loans`, or add rows to `data/loans.csv`._")
        lines.append("")
    else:
        lines.append("| Loan ID | Label | Balance | Status | FSA Qual | Exp Qual (+Uncert) | NSLDS | Buyback | Discrep | Rem to 120 (FSA) |")
        lines.append("|---|---|---:|---|---:|---:|---:|---:|---:|---:|")
        for l in summary["loans"]:
            nslds_v = "—" if l["nslds_matched_months"] is None else str(l["nslds_matched_months"])
            lines.append(
                f"| `{l['loan_id']}` | {l['loan_label']} | ${l['total_balance']:,.2f} | {l['loan_status'] or '—'} | "
                f"{l['fsa_qualifying']} | {l['expected_qualifying']} (+{l['expected_needs_ecf']}) | {nslds_v} | "
                f"{l['buyback_candidates']} | {l['discrepancy_months']} | {l['remaining_to_120_fsa']} |"
            )
        lines.append("")

    lines.append("## Open Disputes & Escalations")
    lines.append("")
    if not summary["open_disputes"]:
        lines.append("_No open disputes logged in `data/disputes_log.csv`._")
        lines.append("")
    else:
        lines.append("| Dispute ID | Agency | Status | Case # | Affected Months | Next Follow-Up | Summary |")
        lines.append("|---|---|---|---|---|---|---|")
        for d in summary["open_disputes"]:
            lines.append(
                f"| `{d.get('dispute_id')}` | {d.get('agency')} | {d.get('status')} | {d.get('case_number') or '—'} | "
                f"{d.get('affected_months') or '—'} | {d.get('next_followup_date') or '—'} | {d.get('summary')} |"
            )
        lines.append("")

    lines.append("## Discrepant PSLF Months")
    lines.append("")
    if not summary["discrepant_months"]:
        lines.append("_No PSLF month discrepancies currently flagged._")
        lines.append("")
    else:
        lines.append("| Month | Loan | Expected | FSA Reported | Flag | Buyback | Dispute | Evidence |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for r in summary["discrepant_months"]:
            lines.append(
                f"| {r.get('year_month')} | `{r.get('loan_id')}` | {r.get('expected_pslf_status')} | "
                f"{r.get('fsa_reported_status')} | `{r.get('discrepancy_flag')}` | {r.get('buyback_eligible')} | "
                f"{r.get('dispute_id') or '—'} | {r.get('evidence_doc_ids') or '—'} |"
            )
        lines.append("")

    return "\n".join(lines)


def build_dashboard_html(summary: dict[str, Any], borrower_label: str = "") -> str:
    """Build a self-contained, zero-CDN offline HTML audit dashboard."""
    k = summary["kpis"]
    title_suffix = f" — {borrower_label}" if borrower_label else ""

    alert_items = []
    for a in summary["alerts"]:
        cls = "crit" if a["severity"] == "CRITICAL" else "warn"
        alert_items.append(
            f'<div class="alert {cls}"><span class="badge {cls}">{_esc(a["severity"])}</span> '
            f'<code>{_esc(a["category"])}</code> — {_esc(a["message"])}</div>'
        )
    alerts_html = (
        "\n".join(alert_items)
        if alert_items
        else '<div class="alert ok">No active CRITICAL or WARNING alerts detected.</div>'
    )

    loan_rows = []
    for l in summary["loans"]:
        pct_fsa = min(100.0, (l["fsa_qualifying"] / 120.0) * 100.0)
        pct_exp = min(100.0, ((l["expected_qualifying"] + l["expected_needs_ecf"]) / 120.0) * 100.0)
        nslds_v = "—" if l["nslds_matched_months"] is None else str(l["nslds_matched_months"])
        loan_rows.append(
            f"<tr>"
            f"<td><strong>{_esc(l['loan_id'])}</strong><div class='sub'>{_esc(l['fsa_award_id'])}</div></td>"
            f"<td>{_esc(l['loan_label'])}<div class='sub'>{_esc(l['repayment_plan'])} · {_esc(l['loan_status'])}</div></td>"
            f"<td class='num'>${l['total_balance']:,.2f}<div class='sub'>P: ${l['current_principal']:,.2f} · I: ${l['current_interest']:,.2f}</div></td>"
            f"<td style='min-width:190px'>"
            f"<div class='bar-wrap'><div class='bar-exp' style='width:{pct_exp:.1f}%'></div>"
            f"<div class='bar-fsa' style='width:{pct_fsa:.1f}%'></div></div>"
            f"<div class='sub'>FSA: <strong>{l['fsa_qualifying']}</strong> / 120 · Exp: <strong>{l['expected_qualifying']}</strong> (+{l['expected_needs_ecf']} uncert) · NSLDS: {nslds_v}</div>"
            f"</td>"
            f"<td class='num'>{l['buyback_candidates']}</td>"
            f"<td class='num {'bad-num' if l['discrepancy_months'] else ''}'>{l['discrepancy_months']}</td>"
            f"<td class='num'>{l['remaining_to_120_fsa']}</td>"
            f"</tr>"
        )
    loans_table_body = (
        "\n".join(loan_rows)
        if loan_rows
        else "<tr><td colspan='7' class='empty'>No loans recorded yet. Populate data/loans.csv or run ./loanctl sync-nslds-loans after ingesting MyStudentData.txt.</td></tr>"
    )

    discrep_rows = []
    for r in summary["discrepant_months"]:
        discrep_rows.append(
            f"<tr>"
            f"<td>{_esc(r.get('year_month'))}</td>"
            f"<td><code>{_esc(r.get('loan_id'))}</code></td>"
            f"<td>{_esc(r.get('expected_pslf_status'))}</td>"
            f"<td>{_esc(r.get('fsa_reported_status'))}</td>"
            f"<td><span class='pill warn'>{_esc(r.get('discrepancy_flag'))}</span></td>"
            f"<td>{_esc(r.get('buyback_eligible'))}</td>"
            f"<td>{_esc(r.get('dispute_id') or '—')}</td>"
            f"<td>{_esc(r.get('evidence_doc_ids') or '—')}</td>"
            f"<td>{_esc(r.get('notes'))}</td>"
            f"</tr>"
        )
    discrep_body = (
        "\n".join(discrep_rows)
        if discrep_rows
        else "<tr><td colspan='9' class='empty'>No discrepant PSLF months flagged.</td></tr>"
    )

    dispute_rows = []
    for d in summary["all_disputes"]:
        st = (d.get("status") or "open").lower()
        pill_cls = "ok" if st in ("resolved", "closed") else "crit"
        dispute_rows.append(
            f"<tr>"
            f"<td><code>{_esc(d.get('dispute_id'))}</code></td>"
            f"<td>{_esc(d.get('opened_date'))}</td>"
            f"<td>{_esc(d.get('agency'))}</td>"
            f"<td><span class='pill {pill_cls}'>{_esc(d.get('status'))}</span></td>"
            f"<td>{_esc(d.get('case_number') or '—')}</td>"
            f"<td>{_esc(d.get('affected_months') or '—')}</td>"
            f"<td>{_esc(d.get('next_followup_date') or '—')}</td>"
            f"<td>{_esc(d.get('summary'))}</td>"
            f"</tr>"
        )
    disputes_body = (
        "\n".join(dispute_rows)
        if dispute_rows
        else "<tr><td colspan='8' class='empty'>No disputes logged yet. Use ./loanctl new-dispute to create one.</td></tr>"
    )

    doc_rows = []
    for m in reversed(summary["documents"]):
        arch_rel = "../" + m.get("archived_path", "") if m.get("archived_path") else ""
        txt_rel = "../" + m.get("extracted_text_path", "") if m.get("extracted_text_path") else ""
        rs = (m.get("review_status") or "raw").lower()
        pill_cls = "ok" if rs == "verified" else ("info" if rs == "cataloged" else "warn")
        doc_rows.append(
            f"<tr data-search='{_esc((m.get('doc_id','') + ' ' + m.get('original_filename','') + ' ' + m.get('source','') + ' ' + m.get('doc_type','') + ' ' + m.get('tags','') + ' ' + rs).lower())}'>"
            f"<td><code>{_esc(m.get('doc_id'))}</code></td>"
            f"<td>{_esc(m.get('document_date'))}</td>"
            f"<td>{_esc(m.get('source'))}</td>"
            f"<td>{_esc(m.get('doc_type'))}</td>"
            f"<td><span class='pill {pill_cls}'>{_esc(rs)}</span></td>"
            f"<td><a href='{_esc(arch_rel)}'>{_esc(m.get('original_filename'))}</a></td>"
            f"<td><a href='{_esc(txt_rel)}'>text ({_esc(m.get('text_chars'))} chars)</a></td>"
            f"<td>{_esc(m.get('tags'))}</td>"
            f"</tr>"
        )
    docs_body = (
        "\n".join(doc_rows)
        if doc_rows
        else "<tr><td colspan='8' class='empty'>No archived documents yet. Drop files into 00_inbox/new/ or 00_inbox/backlog/ and run ./loanctl ingest.</td></tr>"
    )

    nslds_diff_rows = []
    if summary.get("latest_nslds_diff") and summary["latest_nslds_diff"].get("findings"):
        for f in summary["latest_nslds_diff"]["findings"]:
            cls = "crit" if f["severity"] == "CRITICAL" else ("warn" if f["severity"] == "WARNING" else "info")
            nslds_diff_rows.append(
                f"<tr>"
                f"<td><span class='pill {cls}'>{_esc(f['severity'])}</span></td>"
                f"<td><code>{_esc(f['loan_key'])}</code></td>"
                f"<td><code>{_esc(f['field'])}</code></td>"
                f"<td>{_esc(f['old'])}</td>"
                f"<td>{_esc(f['new'])}</td>"
                f"<td>{_esc(f['message'])}</td>"
                f"</tr>"
            )
    nslds_diff_body = (
        "\n".join(nslds_diff_rows)
        if nslds_diff_rows
        else "<tr><td colspan='6' class='empty'>No NSLDS snapshot diffs yet (requires 2+ MyStudentData.txt exports).</td></tr>"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Student Loan &amp; PSLF Audit Dashboard{_esc(title_suffix)}</title>
<style>
  :root {{
    --bg: #f6f8fa; --card: #ffffff; --ink: #1f2328; --muted: #59636e;
    --border: #d0d7de; --accent: #0969da; --ok: #1a7f37; --warn: #9a6700; --crit: #cf222e;
    --ok-bg: #dafbe1; --warn-bg: #fff8c5; --crit-bg: #ffebe9; --info-bg: #ddf4ff;
  }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: var(--bg); color: var(--ink); line-height: 1.45; }}
  header {{ background: #0d1117; color: #fff; padding: 20px 28px; display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 12px; }}
  header h1 {{ margin: 0; font-size: 20px; }}
  header .meta {{ font-size: 13px; color: #9ea7b3; }}
  main {{ max-width: 1280px; margin: 22px auto; padding: 0 20px 48px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px 16px; }}
  .kpi .label {{ font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }}
  .kpi .val {{ font-size: 24px; font-weight: 700; margin-top: 4px; }}
  .kpi .sub {{ font-size: 12px; color: var(--muted); margin-top: 2px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 18px; margin-bottom: 20px; overflow-x: auto; }}
  h2 {{ margin: 0 0 12px; font-size: 16px; }}
  .alert {{ padding: 10px 12px; border-radius: 6px; margin-bottom: 8px; font-size: 13px; border: 1px solid transparent; }}
  .alert.crit {{ background: var(--crit-bg); border-color: #ff8182; }}
  .alert.warn {{ background: var(--warn-bg); border-color: #d4a72c; }}
  .alert.ok {{ background: var(--ok-bg); border-color: #4ac26b; }}
  .badge, .pill {{ display: inline-block; font-size: 11px; font-weight: 600; padding: 2px 7px; border-radius: 999px; }}
  .crit {{ color: var(--crit); background: var(--crit-bg); }}
  .warn {{ color: var(--warn); background: var(--warn-bg); }}
  .ok {{ color: var(--ok); background: var(--ok-bg); }}
  .info {{ color: var(--accent); background: var(--info-bg); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
  th {{ font-size: 12px; color: var(--muted); background: #f6f8fa; white-space: nowrap; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .bad-num {{ color: var(--crit); font-weight: 700; }}
  .sub {{ font-size: 11px; color: var(--muted); }}
  .empty {{ text-align: center; color: var(--muted); padding: 20px; font-style: italic; }}
  .bar-wrap {{ position: relative; height: 10px; background: #eaeef2; border-radius: 5px; overflow: hidden; margin-bottom: 4px; }}
  .bar-exp {{ position: absolute; left: 0; top: 0; bottom: 0; background: #9cd2ff; }}
  .bar-fsa {{ position: absolute; left: 0; top: 0; bottom: 0; background: var(--accent); }}
  .tabs {{ display: flex; gap: 6px; margin-bottom: 14px; flex-wrap: wrap; }}
  .tab-btn {{ border: 1px solid var(--border); background: var(--card); padding: 7px 14px; border-radius: 6px; cursor: pointer; font-size: 13px; font-weight: 600; color: var(--ink); }}
  .tab-btn.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .tab-panel {{ display: none; }}
  .tab-panel.active {{ display: block; }}
  .filter-input {{ width: 100%; max-width: 380px; padding: 7px 10px; border: 1px solid var(--border); border-radius: 6px; margin-bottom: 12px; font-size: 13px; }}
  a {{ color: var(--accent); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
<header>
  <h1>Student Loan &amp; PSLF Audit Dashboard (FSA &amp; MOHELA){_esc(title_suffix)}</h1>
  <div class="meta">Generated: {_esc(summary['generated_date'])} · Local Offline Report</div>
</header>
<main>
  <div class="kpi-grid">
    <div class="kpi"><div class="label">Active Balance</div><div class="val">${k['total_active_balance']:,.2f}</div><div class="sub">{k['active_loan_count']} active loans</div></div>
    <div class="kpi"><div class="label">PSLF Progress (Max)</div><div class="val">{k['max_fsa_qualifying']} / 120</div><div class="sub">Expected: {k['max_expected_qualifying_incl_uncertified']} / 120</div></div>
    <div class="kpi"><div class="label">Discrepant Months</div><div class="val" style="color:{'var(--crit)' if k['discrepancy_month_rows'] else 'var(--ok)'}">{k['discrepancy_month_rows']}</div><div class="sub">Buyback candidates: {k['buyback_candidate_rows']}</div></div>
    <div class="kpi"><div class="label">Open Disputes</div><div class="val">{k['open_dispute_count']}</div><div class="sub">Overdue: {k['overdue_dispute_count']}</div></div>
    <div class="kpi"><div class="label">Archived Docs</div><div class="val">{k['total_documents']}</div><div class="sub">Raw/unreviewed: {k['unreviewed_raw_documents']}</div></div>
    <div class="kpi"><div class="label">NSLDS Snapshots</div><div class="val">{k['nslds_snapshot_count']}</div><div class="sub">Alerts: {k['critical_alert_count']} crit / {k['warning_alert_count']} warn</div></div>
  </div>

  <div class="card">
    <h2>Audit Alerts</h2>
    {alerts_html}
  </div>

  <div class="card">
    <h2>Per-Loan PSLF Progress</h2>
    <table>
      <thead>
        <tr>
          <th>Loan ID</th><th>Loan / Plan / Status</th><th class="num">Balance</th>
          <th>PSLF Count (Blue = FSA, Light = Expected)</th>
          <th class="num">Buyback</th><th class="num">Discrep</th><th class="num">Rem (FSA)</th>
        </tr>
      </thead>
      <tbody>{loans_table_body}</tbody>
    </table>
  </div>

  <div class="tabs">
    <button class="tab-btn active" onclick="openTab('tab-discrep', this)">Discrepant Months ({len(summary['discrepant_months'])})</button>
    <button class="tab-btn" onclick="openTab('tab-disputes', this)">Disputes ({len(summary['all_disputes'])})</button>
    <button class="tab-btn" onclick="openTab('tab-nslds', this)">NSLDS Diff</button>
    <button class="tab-btn" onclick="openTab('tab-docs', this)">Document Archive ({len(summary['documents'])})</button>
  </div>

  <div id="tab-discrep" class="card tab-panel active">
    <h2>Discrepant PSLF Months</h2>
    <table>
      <thead><tr><th>Month</th><th>Loan</th><th>Expected</th><th>FSA Reported</th><th>Flag</th><th>Buyback</th><th>Dispute</th><th>Evidence</th><th>Notes</th></tr></thead>
      <tbody>{discrep_body}</tbody>
    </table>
  </div>

  <div id="tab-disputes" class="card tab-panel">
    <h2>Disputes &amp; Escalations</h2>
    <table>
      <thead><tr><th>ID</th><th>Opened</th><th>Agency</th><th>Status</th><th>Case #</th><th>Affected Months</th><th>Next Follow-Up</th><th>Summary</th></tr></thead>
      <tbody>{disputes_body}</tbody>
    </table>
  </div>

  <div id="tab-nslds" class="card tab-panel">
    <h2>Latest FSA NSLDS Snapshot Diff</h2>
    <table>
      <thead><tr><th>Severity</th><th>Loan Award ID</th><th>Field</th><th>Old</th><th>New</th><th>Details</th></tr></thead>
      <tbody>{nslds_diff_body}</tbody>
    </table>
  </div>

  <div id="tab-docs" class="card tab-panel">
    <h2>Document Archive Catalog</h2>
    <input class="filter-input" type="text" placeholder="Filter by doc_id, filename, source, type, tag, or status..." oninput="filterDocs(this.value)">
    <table id="docs-table">
      <thead><tr><th>Doc ID</th><th>Date</th><th>Source</th><th>Type</th><th>Status</th><th>Archived File</th><th>Extracted Text</th><th>Tags</th></tr></thead>
      <tbody>{docs_body}</tbody>
    </table>
  </div>
</main>
<script>
function openTab(id, btn) {{
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById(id).classList.add('active');
  btn.classList.add('active');
}}
function filterDocs(q) {{
  const needle = (q || '').trim().toLowerCase();
  document.querySelectorAll('#docs-table tbody tr').forEach(tr => {{
    const hay = tr.getAttribute('data-search') || '';
    tr.style.display = (!needle || hay.includes(needle)) ? '' : 'none';
  }});
}}
</script>
</body>
</html>
"""


def write_reports(
    summary: dict[str, Any], root: Path | None = None, borrower_label: str = ""
) -> tuple[Path, Path]:
    base = resolve_root(root)
    out_dir = base / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "audit_summary.md"
    html_path = out_dir / "dashboard.html"
    atomic_write_text(md_path, build_audit_markdown(summary, borrower_label=borrower_label))
    atomic_write_text(html_path, build_dashboard_html(summary, borrower_label=borrower_label))
    return md_path, html_path


def write_household_reports(
    per_borrower_summaries: dict[str, dict[str, Any]], root: Path | None = None
) -> tuple[Path, Path]:
    """Generate combined household overview reports linking each borrower's isolated dashboard."""
    base = root or PROJECT_ROOT
    out_dir = base / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    today = today_iso()

    total_bal = round(sum(s["kpis"]["total_active_balance"] for s in per_borrower_summaries.values()), 2)
    total_loans = sum(s["kpis"]["active_loan_count"] for s in per_borrower_summaries.values())
    total_discrep = sum(s["kpis"]["discrepancy_month_rows"] for s in per_borrower_summaries.values())
    total_disputes = sum(s["kpis"]["open_dispute_count"] for s in per_borrower_summaries.values())
    total_crit = sum(s["kpis"]["critical_alert_count"] for s in per_borrower_summaries.values())
    total_warn = sum(s["kpis"]["warning_alert_count"] for s in per_borrower_summaries.values())
    total_docs = sum(s["kpis"]["total_documents"] for s in per_borrower_summaries.values())

    md_lines = [
        "# Household Student Loan & PSLF Summary",
        "",
        f"Generated: `{today}`",
        "",
        "## Combined Totals",
        "",
        f"- **Borrowers Tracked:** {len(per_borrower_summaries)} ({', '.join(b.title() for b in per_borrower_summaries)})",
        f"- **Combined Active Balance:** ${total_bal:,.2f} across {total_loans} active loans",
        f"- **Total Discrepant PSLF Month-Rows:** {total_discrep} | **Open Disputes:** {total_disputes}",
        f"- **Total Archived Documents:** {total_docs}",
        f"- **Total Alerts:** {total_crit} CRITICAL, {total_warn} WARNING",
        "",
        "## Per-Borrower Overview",
        "",
        "| Borrower | Active Loans | Active Balance | Max FSA PSLF | Discrep Months | Buyback | Open Disputes | Alerts (Crit/Warn) | Audit Report |",
        "|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    html_rows = []
    for bid, s in per_borrower_summaries.items():
        k = s["kpis"]
        label = bid.title()
        md_lines.append(
            f"| **{label}** | {k['active_loan_count']} | ${k['total_active_balance']:,.2f} | "
            f"{k['max_fsa_qualifying']} / 120 | {k['discrepancy_month_rows']} | {k['buyback_candidate_rows']} | "
            f"{k['open_dispute_count']} | {k['critical_alert_count']} / {k['warning_alert_count']} | "
            f"[audit_summary.md](../borrowers/{bid}/reports/audit_summary.md) |"
        )
        html_rows.append(
            f"<tr>"
            f"<td><strong>{_esc(label)}</strong></td>"
            f"<td class='num'>{k['active_loan_count']}</td>"
            f"<td class='num'>${k['total_active_balance']:,.2f}</td>"
            f"<td class='num'>{k['max_fsa_qualifying']} / 120</td>"
            f"<td class='num'>{k['discrepancy_month_rows']}</td>"
            f"<td class='num'>{k['buyback_candidate_rows']}</td>"
            f"<td class='num'>{k['open_dispute_count']}</td>"
            f"<td class='num'>{k['critical_alert_count']} crit / {k['warning_alert_count']} warn</td>"
            f"<td><a href='../borrowers/{_esc(bid)}/reports/dashboard.html'>Open {_esc(label)} Dashboard &rarr;</a></td>"
            f"</tr>"
        )
    md_lines.append("")

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Household Student Loan &amp; PSLF Dashboard</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f6f8fa; color: #1f2328; }}
  header {{ background: #0d1117; color: #fff; padding: 20px 28px; display: flex; justify-content: space-between; align-items: baseline; }}
  header h1 {{ margin: 0; font-size: 20px; }}
  main {{ max-width: 1180px; margin: 22px auto; padding: 0 20px 48px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .kpi {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 14px 16px; }}
  .kpi .label {{ font-size: 12px; color: #59636e; text-transform: uppercase; }}
  .kpi .val {{ font-size: 24px; font-weight: 700; margin-top: 4px; }}
  .card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 18px; overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  th, td {{ text-align: left; padding: 10px; border-bottom: 1px solid #d0d7de; }}
  th {{ font-size: 12px; color: #59636e; background: #f6f8fa; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  a {{ color: #0969da; text-decoration: none; font-weight: 600; }}
  a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
<header>
  <h1>Household Student Loan &amp; PSLF Dashboard</h1>
  <div style="font-size:13px;color:#9ea7b3">Generated: {_esc(today)}</div>
</header>
<main>
  <div class="kpi-grid">
    <div class="kpi"><div class="label">Combined Active Balance</div><div class="val">${total_bal:,.2f}</div></div>
    <div class="kpi"><div class="label">Active Loans</div><div class="val">{total_loans}</div></div>
    <div class="kpi"><div class="label">Discrepant Months</div><div class="val">{total_discrep}</div></div>
    <div class="kpi"><div class="label">Open Disputes</div><div class="val">{total_disputes}</div></div>
    <div class="kpi"><div class="label">Archived Docs</div><div class="val">{total_docs}</div></div>
    <div class="kpi"><div class="label">Alerts</div><div class="val">{total_crit} crit / {total_warn} warn</div></div>
  </div>
  <div class="card">
    <h2 style="margin-top:0;font-size:16px">Borrowers</h2>
    <table>
      <thead><tr><th>Borrower</th><th class="num">Loans</th><th class="num">Balance</th><th class="num">Max FSA PSLF</th><th class="num">Discrep</th><th class="num">Buyback</th><th class="num">Disputes</th><th class="num">Alerts</th><th>Dashboard</th></tr></thead>
      <tbody>{''.join(html_rows)}</tbody>
    </table>
  </div>
</main>
</body>
</html>
"""
    md_path = out_dir / "household_summary.md"
    html_path = out_dir / "household_dashboard.html"
    atomic_write_text(md_path, "\n".join(md_lines))
    atomic_write_text(html_path, html_doc)
    return md_path, html_path


def export_dispute_packet(dispute_id: str, root: Path | None = None) -> tuple[Path, list[str]]:
    """Compile a self-contained evidence packet folder for CFPB / FSA Reconsideration / Ombudsman submission.

    Every exhibit is re-hashed against document_manifest.csv before it is copied. Returns
    (packet_dir, problems); a non-empty problems list means the packet is incomplete.
    """
    base = resolve_root(root)
    data_dir = base / "data"
    disputes = read_csv("disputes_log.csv", data_dir=data_dir)
    match = next((d for d in disputes if d.get("dispute_id") == dispute_id), None)
    if not match:
        raise ValueError(f"Dispute '{dispute_id}' not found in data/disputes_log.csv")

    manifest = read_csv("document_manifest.csv", data_dir=data_dir)
    doc_map = {m["doc_id"]: m for m in manifest if m.get("doc_id")}
    pslf_rows = [r for r in read_csv("pslf_monthly_tracker.csv", data_dir=data_dir) if r.get("dispute_id") == dispute_id]
    comm_rows = [c for c in read_csv("communications_log.csv", data_dir=data_dir) if c.get("dispute_id") == dispute_id]

    doc_ids: list[str] = []
    for ref in split_refs(match.get("evidence_doc_ids")):
        if ref not in doc_ids:
            doc_ids.append(ref)
    for row in pslf_rows:
        for ref in split_refs(row.get("evidence_doc_ids")):
            if ref not in doc_ids:
                doc_ids.append(ref)
    for c in comm_rows:
        for ref in split_refs(c.get("evidence_doc_ids")):
            if ref not in doc_ids:
                doc_ids.append(ref)

    packet_dir = base / "reports" / "packets" / f"{dispute_id}_packet"
    exhibits_dir = packet_dir / "exhibits"
    # The exhibits folder is generated output: rebuild it from scratch so exhibits from an earlier
    # export (with different numbering or evidence) can never end up in this packet.
    if exhibits_dir.exists():
        shutil.rmtree(exhibits_dir)
    exhibits_dir.mkdir(parents=True, exist_ok=True)

    problems: list[str] = []
    exhibit_lines = []
    for idx, doc_id in enumerate(doc_ids, start=1):
        meta = doc_map.get(doc_id)
        if not meta:
            problems.append(f"Exhibit {idx:02d} ({doc_id}): not in document_manifest.csv")
            exhibit_lines.append(f"| Exhibit {idx:02d} | `{doc_id}` | — | — | **NOT INCLUDED: missing from manifest** |")
            continue
        src_file = base / meta.get("archived_path", "")
        expected_sha = meta.get("sha256", "")
        exhibit_name = f"Exhibit_{idx:02d}__{src_file.name}"
        status = ""
        if not meta.get("archived_path") or not src_file.is_file():
            status = "**NOT INCLUDED: archived file missing**"
        elif not expected_sha:
            status = "**NOT INCLUDED: no SHA-256 recorded in manifest**"
        elif sha256_file(src_file) != expected_sha:
            status = "**NOT INCLUDED: SHA-256 MISMATCH (file changed since archiving)**"
        if status:
            problems.append(f"Exhibit {idx:02d} ({doc_id}, {meta.get('archived_path', '')}): {status.strip('*')}")
            exhibit_lines.append(
                f"| Exhibit {idx:02d} | `{doc_id}` | {meta.get('document_date')} | "
                f"{meta.get('source')} / {meta.get('doc_type')} | {status} |"
            )
            continue
        shutil.copy2(src_file, exhibits_dir / exhibit_name)
        exhibit_lines.append(
            f"| Exhibit {idx:02d} | `{doc_id}` | {meta.get('document_date')} | "
            f"{meta.get('source')} / {meta.get('doc_type')} | SHA-256 verified `{expected_sha[:16]}...` (`exhibits/{exhibit_name}`) |"
        )

    lines = [
        f"# Evidence Packet: {dispute_id}",
        "",
        f"Compiled: `{today_iso()}`",
        "",
        "## Case Metadata",
        "",
        f"- **Dispute ID:** `{dispute_id}`",
        f"- **Agency / Target:** {match.get('agency')}",
        f"- **Category:** {match.get('category')}",
        f"- **Status:** {match.get('status')}",
        f"- **Case / Reference #:** {match.get('case_number') or 'Pending'}",
        f"- **Opened:** {match.get('opened_date')}",
        f"- **Affected Loans:** {match.get('loan_ids') or '—'}",
        f"- **Affected Months:** {match.get('affected_months') or '—'}",
        "",
        "## Summary of Issue",
        "",
        match.get("summary") or "_No summary recorded._",
        "",
        "## Requested Remedy",
        "",
        match.get("requested_remedy") or "_No remedy recorded._",
        "",
        "## Linked PSLF Tracker Discrepancies",
        "",
    ]

    if pslf_rows:
        lines.append("| Month | Loan | Expected | FSA Reported | Discrepancy Flag | Evidence |")
        lines.append("|---|---|---|---|---|---|")
        for r in pslf_rows:
            lines.append(
                f"| {r.get('year_month')} | `{r.get('loan_id')}` | {r.get('expected_pslf_status')} | "
                f"{r.get('fsa_reported_status')} | `{r.get('discrepancy_flag')}` | {r.get('evidence_doc_ids')} |"
            )
    else:
        lines.append("_No PSLF monthly tracker rows directly linked via `dispute_id`._")

    lines.extend(["", "## Linked Communications Log", ""])
    if comm_rows:
        lines.append("| Date/Time | Counterparty | Channel | Rep | Ref # | Summary | Promises Made |")
        lines.append("|---|---|---|---|---|---|---|")
        for c in comm_rows:
            lines.append(
                f"| {c.get('date_time')} | {c.get('counterparty')} | {c.get('channel')} | "
                f"{c.get('rep_name_or_id') or '—'} | {c.get('reference_number') or '—'} | "
                f"{c.get('summary')} | {c.get('promises_made') or '—'} |"
            )
    else:
        lines.append("_No communication log entries linked via `dispute_id`._")

    lines.extend(["", "## Exhibits Index", ""])
    if problems:
        lines.append(
            f"> **INCOMPLETE PACKET:** {len(problems)} exhibit(s) could not be included or verified. "
            "Do not submit until resolved."
        )
        lines.append("")
    elif exhibit_lines:
        lines.append("All exhibits below were re-hashed against `data/document_manifest.csv` at compile time and matched.")
        lines.append("")
    if exhibit_lines:
        lines.append("| Exhibit | Doc ID | Document Date | Source / Type | Checksum & File |")
        lines.append("|---|---|---|---|---|")
        lines.extend(exhibit_lines)
    else:
        lines.append("_No evidence `doc_id`s linked yet._")

    narrative_rel = match.get("narrative_path", "")
    if narrative_rel and (base / narrative_rel).exists():
        lines.extend(
            [
                "",
                "---",
                "",
                "## Case Narrative",
                "",
                (base / narrative_rel).read_text(encoding="utf-8"),
            ]
        )

    (packet_dir / "00_PACKET_INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return packet_dir, problems

"""Zero-dependency localhost-only web server for viewing and auditing student loan & PSLF records."""

from __future__ import annotations

import json
import re
import secrets
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from build_report import export_dispute_packet
from common import (
    ENUMS,
    PROJECT_ROOT,
    list_borrowers,
    parse_iso_date,
    read_borrower_profile,
    read_csv,
    relpath_str,
    resolve_borrower_vault,
    sha256_file,
    split_refs,
    validate_data,
    vault_lock,
    verify_archive_integrity,
    write_csv,
)
from ingest import discover_files, discover_icloud_placeholders, ingest_folder
from nslds_parser import diff_snapshots, list_snapshots, sync_loans_from_latest_snapshot
from reconcile import reconcile_all

UI_HTML_PATH = Path(__file__).resolve().parent / "ui_static" / "index.html"

# Only metadata/audit fields may be updated from the UI; chain-of-custody fields are immutable.
EDITABLE_DOC_FIELDS = (
    "review_status",
    "document_date",
    "period_start",
    "period_end",
    "source",
    "doc_type",
    "loan_ids",
    "tags",
    "notes",
)
DATE_DOC_FIELDS = ("document_date", "period_start", "period_end")

# Only these archived file types are served with their native type; browsers render them without running
# page scripts in this origin. All other types are served as text/plain or as a download.
INLINE_BINARY_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

LOOPBACK_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}

# The app page: scripts/styles only from this page, network requests only back to this server (so injected
# code could not send data elsewhere), no plugins, and the page can't be framed by other sites.
APP_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
    "img-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# Archived non-PDF files: fully sandboxed, no scripts, no network.
FILE_CSP = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"


def _host_is_loopback(host_header: str) -> bool:
    """True only if the Host header names a loopback host (defeats DNS-rebinding attacks)."""
    if not host_header:
        return False
    try:
        hostname = urllib.parse.urlsplit(f"//{host_header}").hostname
    except ValueError:
        return False
    return hostname in LOOPBACK_HOSTNAMES


def _list_vaults(project_root: Path) -> dict[str, Path]:
    borrowers = list_borrowers(project_root)
    if borrowers:
        return {bid: project_root / "borrowers" / bid for bid in borrowers}
    return {"default": project_root}


def _resolve_vault(project_root: Path, bid: str) -> Path:
    borrowers = list_borrowers(project_root)
    if not borrowers:
        if bid in ("default", ""):
            return project_root
        raise ValueError(f"Unknown borrower '{bid}'.")
    return resolve_borrower_vault(bid, project_root)


def get_household_payload(project_root: Path) -> dict[str, Any]:
    vaults = _list_vaults(project_root)
    borrowers_out: list[dict[str, Any]] = []
    totals = {
        "active_loan_count": 0,
        "total_active_balance": 0.0,
        "discrepancy_month_rows": 0,
        "buyback_candidate_rows": 0,
        "open_dispute_count": 0,
        "unreviewed_raw_documents": 0,
        "total_documents": 0,
        "critical_alert_count": 0,
        "warning_alert_count": 0,
        "inbox_new": 0,
        "inbox_backlog": 0,
    }
    for bid, vault in vaults.items():
        summary = reconcile_all(root=vault)
        k = summary["kpis"]
        inbox_new = len(discover_files(vault / "00_inbox" / "new"))
        inbox_backlog = len(discover_files(vault / "00_inbox" / "backlog"))
        icloud_new = [relpath_str(p, vault / "00_inbox" / "new") for p in discover_icloud_placeholders(vault / "00_inbox" / "new")]
        icloud_backlog = [relpath_str(p, vault / "00_inbox" / "backlog") for p in discover_icloud_placeholders(vault / "00_inbox" / "backlog")]
        profile = read_borrower_profile(vault)
        borrowers_out.append(
            {
                "id": bid,
                "label": bid.title(),
                "profile": profile,
                "kpis": k,
                "alerts": summary["alerts"][:12],
                "inbox_new": inbox_new,
                "inbox_backlog": inbox_backlog,
                "icloud_placeholders": icloud_new + icloud_backlog,
            }
        )
        for key in (
            "active_loan_count",
            "discrepancy_month_rows",
            "buyback_candidate_rows",
            "open_dispute_count",
            "unreviewed_raw_documents",
            "total_documents",
            "critical_alert_count",
            "warning_alert_count",
        ):
            totals[key] += int(k.get(key, 0))
        totals["total_active_balance"] = round(totals["total_active_balance"] + float(k.get("total_active_balance", 0.0)), 2)
        totals["inbox_new"] += inbox_new
        totals["inbox_backlog"] += inbox_backlog

    return {
        "borrowers": borrowers_out,
        "totals": totals,
        "enums": {
            table: {field: sorted(vals) for field, vals in fields.items()}
            for table, fields in ENUMS.items()
        },
    }


def get_borrower_payload(project_root: Path, bid: str) -> dict[str, Any]:
    vault = _resolve_vault(project_root, bid)
    data_dir = vault / "data"
    summary = reconcile_all(root=vault)

    pslf_rows = read_csv("pslf_monthly_tracker.csv", data_dir=data_dir)
    payments = read_csv("payments_ledger.csv", data_dir=data_dir)
    snaps_dir = data_dir / "nslds_snapshots"
    snap_paths = list_snapshots(snaps_dir)
    snaps_meta = []
    diffs_all = []
    loaded_snaps: list[dict[str, Any]] = []
    for sp in snap_paths:
        snap = json.loads(sp.read_text(encoding="utf-8"))
        loaded_snaps.append(snap)
        snaps_meta.append(
            {
                "filename": sp.name,
                "snapshot_date": snap.get("snapshot_date", ""),
                "source_doc_id": snap.get("source_doc_id", ""),
                "summary": snap.get("summary", {}),
                "parse_warnings": snap.get("parse_warnings", []),
            }
        )
    for old_s, new_s in zip(loaded_snaps[:-1], loaded_snaps[1:]):
        diffs_all.append(diff_snapshots(old_s, new_s))

    inbox_new_files = [relpath_str(p, vault / "00_inbox" / "new") for p in discover_files(vault / "00_inbox" / "new")]
    inbox_backlog_files = [relpath_str(p, vault / "00_inbox" / "backlog") for p in discover_files(vault / "00_inbox" / "backlog")]
    icloud_new = [relpath_str(p, vault / "00_inbox" / "new") for p in discover_icloud_placeholders(vault / "00_inbox" / "new")]
    icloud_backlog = [relpath_str(p, vault / "00_inbox" / "backlog") for p in discover_icloud_placeholders(vault / "00_inbox" / "backlog")]

    return {
        "borrower": {"id": bid, "label": bid.title(), "profile": read_borrower_profile(vault)},
        "summary": summary,
        "pslf_rows": pslf_rows,
        "payments": payments,
        "nslds_snapshots": list(reversed(snaps_meta)),
        "nslds_diffs": list(reversed(diffs_all)),
        "inbox": {
            "new": inbox_new_files,
            "backlog": inbox_backlog_files,
            "icloud_new": icloud_new,
            "icloud_backlog": icloud_backlog,
        },
        "enums": {
            table: {field: sorted(vals) for field, vals in fields.items()}
            for table, fields in ENUMS.items()
        },
    }


def get_document_detail(project_root: Path, bid: str, doc_id: str) -> dict[str, Any]:
    vault = _resolve_vault(project_root, bid)
    data_dir = vault / "data"
    manifest = read_csv("document_manifest.csv", data_dir=data_dir)
    doc = next((r for r in manifest if r.get("doc_id") == doc_id), None)
    if doc is None:
        raise FileNotFoundError(f"Document '{doc_id}' not found for borrower '{bid}'.")

    # Live SHA-256 check on this file
    archived_rel = doc.get("archived_path", "")
    archived_abs = (vault / archived_rel).resolve() if archived_rel else None
    archive_root = (vault / "archive").resolve()
    sha_status = "missing_file"
    if archived_abs and archived_abs.is_relative_to(archive_root) and archived_abs.exists():
        expected_sha = doc.get("sha256", "")
        if not expected_sha:
            sha_status = "missing_hash"
        elif sha256_file(archived_abs) == expected_sha:
            sha_status = "verified"
        else:
            sha_status = "mismatch"
    elif archived_abs and (archived_abs.parent / f".{archived_abs.name}.icloud").exists():
        sha_status = "icloud_evicted"

    text_rel = doc.get("extracted_text_path", "")
    extracted_text = ""
    if text_rel:
        text_abs = (vault / text_rel).resolve()
        if text_abs.is_relative_to(archive_root) and text_abs.exists():
            extracted_text = text_abs.read_text(encoding="utf-8", errors="replace")

    # Gather every ledger row citing this doc_id so the user can audit AI-extracted claims against the source
    citations: dict[str, list[dict[str, str]]] = {}
    for table in (
        "pslf_monthly_tracker.csv",
        "payments_ledger.csv",
        "status_history.csv",
        "disputes_log.csv",
        "communications_log.csv",
        "employers.csv",
    ):
        matches = [r for r in read_csv(table, data_dir=data_dir) if doc_id in split_refs(r.get("evidence_doc_ids"))]
        if matches:
            citations[table] = matches

    return {
        "doc": doc,
        "sha_status": sha_status,
        "extracted_text": extracted_text,
        "citations": citations,
        "file_url": f"/api/borrowers/{urllib.parse.quote(bid)}/docs/{urllib.parse.quote(doc_id)}/file",
    }


def resolve_document_file(project_root: Path, bid: str, doc_id: str) -> tuple[Path, str]:
    vault = _resolve_vault(project_root, bid)
    manifest = read_csv("document_manifest.csv", data_dir=vault / "data")
    doc = next((r for r in manifest if r.get("doc_id") == doc_id), None)
    if doc is None:
        raise FileNotFoundError(f"Document '{doc_id}' not found.")
    archived_rel = doc.get("archived_path", "")
    if not archived_rel:
        raise FileNotFoundError(f"Document '{doc_id}' has no archived_path.")
    archive_root = (vault / "archive").resolve()
    target = (vault / archived_rel).resolve()
    if not target.is_relative_to(archive_root) or not target.is_file():
        raise FileNotFoundError(f"Archived file missing or outside archive root: {archived_rel}")
    ext = target.suffix.lower()
    if ext in INLINE_BINARY_TYPES:
        return target, INLINE_BINARY_TYPES[ext]
    # Everything else (including archived .html/.htm pages, .eml, .json, .csv) is shown as inert plain text so
    # nothing inside an archived document can ever execute in the app's origin.
    if ext in (".heic", ".tif", ".tiff"):
        return target, "application/octet-stream"
    return target, "text/plain; charset=utf-8"


def update_document_metadata(project_root: Path, bid: str, doc_id: str, updates: dict[str, Any]) -> dict[str, str]:
    vault = _resolve_vault(project_root, bid)
    data_dir = vault / "data"

    # Reject unknown / immutable fields loudly
    disallowed = [k for k in updates if k not in EDITABLE_DOC_FIELDS]
    if disallowed:
        raise ValueError(f"Immutable or unknown field(s) cannot be edited: {', '.join(sorted(disallowed))}")

    # Validate enums and dates strictly against AGENTS.md / common.py rules
    doc_enums = ENUMS["document_manifest.csv"]
    for field in ("source", "review_status"):
        if field in updates:
            val = str(updates[field] or "").strip()
            if val and val not in doc_enums[field]:
                raise ValueError(
                    f"Invalid {field} '{val}' (allowed: {', '.join(sorted(doc_enums[field]))})"
                )

    for dfield in DATE_DOC_FIELDS:
        if dfield in updates:
            val = str(updates[dfield] or "").strip()
            if val and parse_iso_date(val) is None:
                raise ValueError(f"Invalid {dfield} '{val}' (expected YYYY-MM-DD)")

    # Hold the vault lock across read-modify-write so a concurrent ingest/append (CLI, agent, or another
    # request thread) can't be overwritten by this rewrite.
    with vault_lock(data_dir):
        rows = read_csv("document_manifest.csv", data_dir=data_dir, preserve_whitespace=True)
        target_row = next((r for r in rows if r.get("doc_id", "").strip() == doc_id), None)
        if target_row is None:
            raise FileNotFoundError(f"Document '{doc_id}' not found in document_manifest.csv.")

        for field, val in updates.items():
            target_row[field] = "" if val is None else str(val).strip()

        write_csv("document_manifest.csv", rows, data_dir=data_dir)
    return {k: v.strip() for k, v in target_row.items() if not k.startswith("__")}


class AuditApp:
    """Testable HTTP router and CSRF-protected controller for the localhost audit web UI."""

    def __init__(self, project_root: Path = PROJECT_ROOT, csrf_token: str | None = None) -> None:
        self.project_root = project_root
        self.csrf_token = csrf_token or secrets.token_urlsafe(24)
        html_template = UI_HTML_PATH.read_text(encoding="utf-8")
        self.rendered_html = html_template.replace("{{CSRF_TOKEN}}", self.csrf_token).encode("utf-8")

    @staticmethod
    def _json_response(payload: Any, status: int = HTTPStatus.OK) -> tuple[int, dict[str, str], bytes]:
        raw = json.dumps(payload).encode("utf-8")
        return (
            int(status),
            {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
            raw,
        )

    def _check_csrf(self, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes] | None:
        lower_h = {k.lower(): v for k, v in headers.items()}
        token = lower_h.get("x-loanctl-token", "")
        if not secrets.compare_digest(token, self.csrf_token):
            return self._json_response({"error": "Forbidden: missing or invalid session CSRF token."}, HTTPStatus.FORBIDDEN)
        origin = lower_h.get("origin", "")
        if origin:
            parsed = urllib.parse.urlparse(origin)
            if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                return self._json_response({"error": "Forbidden: non-local Origin header."}, HTTPStatus.FORBIDDEN)
        return None

    def handle_request(
        self,
        method: str,
        raw_path: str,
        headers: dict[str, str] | None = None,
        body_bytes: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = headers or {}
        lower_h = {k.lower(): v for k, v in hdrs.items()}
        parsed = urllib.parse.urlparse(raw_path)
        path = parsed.path

        # Every request (page, API, files) must be addressed to a loopback hostname. A DNS-rebinding page
        # reaches this server with its own hostname in Host, so it gets nothing, not even the token.
        if not _host_is_loopback(lower_h.get("host", "")):
            return self._json_response({"error": "Forbidden: non-local Host header."}, HTTPStatus.FORBIDDEN)

        if method == "GET":
            if path in ("/", "/index.html"):
                return (
                    int(HTTPStatus.OK),
                    {
                        "Content-Type": "text/html; charset=utf-8",
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": APP_CSP,
                        "X-Frame-Options": "DENY",
                        "Referrer-Policy": "no-referrer",
                    },
                    self.rendered_html,
                )
            # API reads need the session token too (header from fetch, or ?t= for <iframe>/<img> file URLs)
            query_token = urllib.parse.parse_qs(parsed.query).get("t", [""])[0]
            supplied = lower_h.get("x-loanctl-token", "") or query_token
            if not secrets.compare_digest(supplied, self.csrf_token):
                return self._json_response({"error": "Forbidden: missing or invalid session token."}, HTTPStatus.FORBIDDEN)
            try:
                if path == "/api/household":
                    return self._json_response(get_household_payload(self.project_root))

                parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
                if len(parts) == 4 and parts[:2] == ["api", "borrowers"] and parts[3] == "overview":
                    return self._json_response(get_borrower_payload(self.project_root, parts[2]))

                if len(parts) == 6 and parts[:2] == ["api", "borrowers"] and parts[3] == "docs" and parts[5] == "detail":
                    detail = get_document_detail(self.project_root, parts[2], parts[4])
                    detail["file_url"] += "?t=" + urllib.parse.quote(self.csrf_token)
                    return self._json_response(detail)

                if len(parts) == 6 and parts[:2] == ["api", "borrowers"] and parts[3] == "docs" and parts[5] == "file":
                    file_path, ctype = resolve_document_file(self.project_root, parts[2], parts[4])
                    disposition = "attachment" if ctype == "application/octet-stream" else "inline"
                    safe_name = re.sub(r'[^A-Za-z0-9._-]', "_", file_path.name)
                    file_headers = {
                        "Content-Type": ctype,
                        "Content-Disposition": f'{disposition}; filename="{safe_name}"',
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Referrer-Policy": "no-referrer",
                    }
                    if ctype != "application/pdf":
                        # Browsers' PDF viewers don't run PDF scripts in this origin; sandbox everything else.
                        file_headers["Content-Security-Policy"] = FILE_CSP
                    return int(HTTPStatus.OK), file_headers, file_path.read_bytes()

                return self._json_response({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except FileNotFoundError as exc:
                return self._json_response({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                return self._json_response({"error": f"Server error: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        if method == "POST":
            csrf_err = self._check_csrf(hdrs)
            if csrf_err is not None:
                return csrf_err
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
            try:
                if len(body_bytes) > 2 * 1024 * 1024:
                    raise ValueError("Request body too large.")
                body = json.loads(body_bytes.decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object body.")

                if len(parts) == 5 and parts[:2] == ["api", "borrowers"] and parts[3] == "docs":
                    updated = update_document_metadata(self.project_root, parts[2], parts[4], body)
                    return self._json_response({"ok": True, "doc": updated})

                if len(parts) == 5 and parts[:2] == ["api", "borrowers"] and parts[3] == "actions":
                    bid, action = parts[2], parts[4]
                    vault = _resolve_vault(self.project_root, bid)

                    if action == "verify":
                        integrity = verify_archive_integrity(root=vault)
                        warnings = validate_data(root=vault)
                        return self._json_response(
                            {"ok": integrity["passed"] and not warnings, "integrity": integrity, "warnings": warnings}
                        )

                    if action == "ingest":
                        inbox_name = str(body.get("inbox") or "new").strip().lower()
                        if inbox_name not in ("new", "backlog"):
                            raise ValueError("inbox must be 'new' or 'backlog'.")
                        tags = ["backlog"] if inbox_name == "backlog" else []
                        res = ingest_folder(
                            source_dir=vault / "00_inbox" / inbox_name,
                            root=vault,
                            copy_only=bool(body.get("copy_only", False)),
                            extra_tags=tags,
                            allow_shared=bool(body.get("allow_shared", False)),
                            allow_identity_mismatch=bool(body.get("allow_identity_mismatch", False)),
                        )
                        return self._json_response({"ok": not res.get("blocked"), "result": res})

                    if action == "sync-nslds":
                        res = sync_loans_from_latest_snapshot(
                            snapshots_dir=vault / "data" / "nslds_snapshots",
                            data_dir=vault / "data",
                            dry_run=bool(body.get("dry_run", False)),
                        )
                        return self._json_response({"ok": True, "result": res})

                    if action == "export-packet":
                        dispute_id = str(body.get("dispute_id") or "").strip()
                        if not dispute_id:
                            raise ValueError("dispute_id is required.")
                        pkt_dir, problems = export_dispute_packet(dispute_id, root=vault)
                        return self._json_response(
                            {
                                "ok": not problems,
                                "packet_path": relpath_str(pkt_dir, self.project_root),
                                "problems": problems,
                            }
                        )

                return self._json_response({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except FileNotFoundError as exc:
                return self._json_response({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                return self._json_response({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                return self._json_response({"error": f"Server error: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        return self._json_response({"error": "Method not allowed"}, HTTPStatus.METHOD_NOT_ALLOWED)


def create_server(
    project_root: Path = PROJECT_ROOT,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> tuple[ThreadingHTTPServer, str]:
    """Create a localhost-only ThreadingHTTPServer bound to 127.0.0.1 with per-session CSRF token."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Refusing to bind student loan audit UI to a non-loopback address.")

    app = AuditApp(project_root=project_root)

    class AuditRequestHandler(BaseHTTPRequestHandler):
        server_version = "LoanctlAuditUI/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            hdrs = {k: v for k, v in self.headers.items()}
            status, out_headers, payload = app.handle_request(method, self.path, hdrs, body)
            self.send_response(status)
            for hk, hv in out_headers.items():
                self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

    server = ThreadingHTTPServer((host, port), AuditRequestHandler)
    return server, app.csrf_token


def run_ui(project_root: Path = PROJECT_ROOT, port: int = 8765, open_browser: bool = True) -> int:
    server, _token = create_server(project_root=project_root, host="127.0.0.1", port=port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"Student Loan & PSLF Audit UI running locally at {url}")
    print("Bound strictly to 127.0.0.1 (localhost only). Press Ctrl-C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down local audit UI.")
    finally:
        server.server_close()
    return 0

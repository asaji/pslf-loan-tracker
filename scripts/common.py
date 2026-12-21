"""Shared constants, schemas, CSV/JSON helpers, and integrity utilities."""

from __future__ import annotations

import contextlib
import csv
import fcntl
import threading
import datetime as dt
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BORROWERS_DIR = PROJECT_ROOT / "borrowers"
DATA_DIR = PROJECT_ROOT / "data"
ARCHIVE_DIR = PROJECT_ROOT / "archive"
EXTRACTED_TEXT_DIR = ARCHIVE_DIR / "extracted_text"
INBOX_DIR = PROJECT_ROOT / "00_inbox"
REPORTS_DIR = PROJECT_ROOT / "reports"
DISPUTES_DIR = PROJECT_ROOT / "disputes"
NSLDS_SNAPSHOTS_DIR = DATA_DIR / "nslds_snapshots"

# Keep temporary files / optional caches outside iCloud Drive to avoid sync churn
EXTERNAL_DATA_DIR = Path.home() / ".local" / "share" / "student-loan-records"

SCHEMAS: dict[str, list[str]] = {
    "loans.csv": [
        "loan_id",
        "loan_label",
        "fsa_award_id",
        "mohela_loan_seq",
        "nslds_loan_type",
        "subsidized_status",
        "disbursement_date",
        "original_principal",
        "current_principal",
        "current_interest",
        "interest_rate_pct",
        "current_servicer",
        "previous_servicers",
        "repayment_plan",
        "loan_status",
        "pslf_eligible_loan",
        "consolidated_into_loan_id",
        "active_flag",
        "last_verified_date",
        "notes",
    ],
    "employers.csv": [
        "employer_id",
        "employer_name",
        "ein",
        "employer_type",
        "start_date",
        "end_date",
        "hours_per_week",
        "qualifying_status",
        "last_ecf_signed_date",
        "last_ecf_submitted_date",
        "last_ecf_processed_date",
        "certified_through_date",
        "evidence_doc_ids",
        "notes",
    ],
    "document_manifest.csv": [
        "doc_id",
        "sha256",
        "original_filename",
        "archived_path",
        "extracted_text_path",
        "file_ext",
        "file_size_bytes",
        "source",
        "doc_type",
        "document_date",
        "captured_at",
        "period_start",
        "period_end",
        "loan_ids",
        "tags",
        "review_status",
        "ocr_method",
        "text_chars",
        "notes",
    ],
    "pslf_monthly_tracker.csv": [
        "year_month",
        "loan_id",
        "employer_id",
        "employment_certified",
        "repayment_plan",
        "loan_status",
        "payment_made",
        "expected_pslf_status",
        "fsa_reported_status",
        "mohela_reported_status",
        "discrepancy_flag",
        "buyback_eligible",
        "evidence_doc_ids",
        "dispute_id",
        "last_checked_date",
        "notes",
    ],
    "payments_ledger.csv": [
        "payment_id",
        "payment_date",
        "due_date",
        "loan_id",
        "servicer",
        "billing_period",
        "amount_billed",
        "amount_paid",
        "principal_applied",
        "interest_applied",
        "fees_applied",
        "ending_principal",
        "ending_interest",
        "payment_method",
        "autopay_flag",
        "bank_confirmed",
        "servicer_posted",
        "pslf_counted",
        "status_on_due_date",
        "discrepancy_flag",
        "evidence_doc_ids",
        "notes",
    ],
    "status_history.csv": [
        "status_event_id",
        "effective_date",
        "end_date",
        "loan_id",
        "source",
        "loan_status",
        "repayment_plan",
        "monthly_payment_amount",
        "idr_recert_date",
        "forbearance_or_deferment_type",
        "counts_for_pslf",
        "evidence_doc_ids",
        "notes",
    ],
    "disputes_log.csv": [
        "dispute_id",
        "opened_date",
        "agency",
        "category",
        "status",
        "case_number",
        "loan_ids",
        "affected_months",
        "summary",
        "requested_remedy",
        "last_action_date",
        "next_followup_date",
        "resolved_date",
        "outcome",
        "evidence_doc_ids",
        "narrative_path",
        "notes",
    ],
    "communications_log.csv": [
        "comm_id",
        "date_time",
        "counterparty",
        "channel",
        "direction",
        "rep_name_or_id",
        "reference_number",
        "dispute_id",
        "loan_ids",
        "summary",
        "promises_made",
        "followup_due_date",
        "evidence_doc_ids",
        "notes",
    ],
}

# Allowed values from AGENTS.md section 4. Blank is always allowed (scaffolded / not yet reviewed).
ENUMS: dict[str, dict[str, set[str]]] = {
    "document_manifest.csv": {
        "source": {"fsa", "mohela", "nslds", "employment_pslf", "payments_bank", "disputes", "other"},
        "review_status": {"raw", "cataloged", "verified"},
    },
    "pslf_monthly_tracker.csv": {
        "employment_certified": {"yes", "pending_ecf", "eligible_uncertified", "no"},
        "payment_made": {"yes", "no", "zero_dollar_idr", "waived_covid"},
        "expected_pslf_status": {"qualifying", "eligible_needs_ecf", "ineligible_buyback_candidate", "ineligible"},
        "fsa_reported_status": {"qualifying", "needs_employment_certification", "ineligible", "missing", "unknown"},
        "mohela_reported_status": {"qualifying", "ineligible", "missing", "n/a", "unknown"},
        "discrepancy_flag": {
            "none",
            "missing_month",
            "misclassified_ineligible",
            "ecf_not_applied",
            "forbearance_error",
            "count_dropped",
            "other",
        },
        "buyback_eligible": {"yes", "potential", "no"},
    },
    "disputes_log.csv": {
        "agency": {
            "MOHELA",
            "FSA_Reconsideration",
            "FSA_Feedback",
            "FSA_Ombudsman",
            "CFPB",
            "Congressional",
            "State_AG",
        },
        "status": {"open", "waiting_agency", "escalated", "resolved", "closed", "withdrawn"},
    },
}

# Columns that must be strict ISO YYYY-MM-DD dates when non-empty.
DATE_FIELDS: dict[str, list[str]] = {
    "loans.csv": ["disbursement_date", "last_verified_date"],
    "employers.csv": [
        "start_date",
        "end_date",
        "last_ecf_signed_date",
        "last_ecf_submitted_date",
        "last_ecf_processed_date",
        "certified_through_date",
    ],
    "document_manifest.csv": ["document_date", "period_start", "period_end"],
    "pslf_monthly_tracker.csv": ["last_checked_date"],
    "payments_ledger.csv": ["payment_date", "due_date"],
    "status_history.csv": ["effective_date", "end_date", "idr_recert_date"],
    "disputes_log.csv": ["opened_date", "last_action_date", "next_followup_date", "resolved_date"],
    "communications_log.csv": ["followup_due_date"],
}

ARCHIVE_SUBDIRS = {
    "fsa": "fsa",
    "mohela": "mohela",
    "nslds": "nslds",
    "employment_pslf": "employment_pslf",
    "payments_bank": "payments_bank",
    "disputes": "disputes",
    "other": "other",
}

VAULT_SUBDIRS = [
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
]


def normalize_borrower_id(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_")
    if not cleaned or cleaned == "all":
        raise ValueError(f"Invalid borrower name '{name}' (must be alphanumeric and cannot be 'all').")
    return cleaned


def list_borrowers(project_root: Path | None = None) -> list[str]:
    """Return sorted borrower IDs under borrowers/, or [] if running in legacy single-vault layout."""
    bdir = (project_root or PROJECT_ROOT) / "borrowers"
    if not bdir.exists():
        return []
    return sorted(p.name for p in bdir.iterdir() if p.is_dir() and not p.name.startswith(".") and (p / "data").is_dir())


def resolve_borrower_vault(borrower_id: str, project_root: Path | None = None) -> Path:
    base = project_root or PROJECT_ROOT
    bid = normalize_borrower_id(borrower_id)
    vault = base / "borrowers" / bid
    if not (vault / "data").is_dir():
        available = list_borrowers(base)
        hint = f" Available borrowers: {', '.join(available)}." if available else ""
        raise ValueError(f"Unknown borrower '{borrower_id}'.{hint}")
    return vault


def init_borrower_vault(borrower_name: str, project_root: Path | None = None) -> Path:
    """Create a complete isolated borrower vault under borrowers/<id>/ without overwriting existing CSVs."""
    base = project_root or PROJECT_ROOT
    bid = normalize_borrower_id(borrower_name)
    vault = base / "borrowers" / bid
    for rel in VAULT_SUBDIRS:
        sub = vault / rel
        sub.mkdir(parents=True, exist_ok=True)
        if rel.startswith(("00_inbox/", "archive/", "data/nslds_snapshots")):
            gitkeep = sub / ".gitkeep"
            if not gitkeep.exists():
                gitkeep.touch()
    data_dir = vault / "data"
    for csv_name in SCHEMAS:
        csv_path = data_dir / csv_name
        if not csv_path.exists():
            write_csv(csv_name, [], data_dir=data_dir)
    return vault


def resolve_root(root: Path | None) -> Path:
    """Return root, or PROJECT_ROOT only in the legacy single-vault layout.

    With borrowers/<id>/ vaults, a missing root would silently read/write a stray top-level data/ folder
    that belongs to no borrower, so callers must pass the borrower vault explicitly.
    """
    if root is not None:
        return root
    if list_borrowers(PROJECT_ROOT):
        raise ValueError(
            "This project uses borrowers/<id>/ vaults: pass the borrower vault path explicitly "
            "(e.g. root=resolve_borrower_vault('alex'))."
        )
    return PROJECT_ROOT


def resolve_data_dir(data_dir: Path | None) -> Path:
    return data_dir if data_dir is not None else resolve_root(None) / "data"


BORROWER_PROFILE = "borrower.json"


def read_borrower_profile(vault: Path) -> dict[str, Any]:
    path = vault / BORROWER_PROFILE
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def write_borrower_profile(vault: Path, first_name: str, last_name: str) -> Path:
    """Record the borrower's legal name as it appears on FSA/NSLDS exports (used to catch misfiled files)."""
    profile = read_borrower_profile(vault)
    profile["nslds_first_name"] = first_name.strip().upper()
    profile["nslds_last_name"] = last_name.strip().upper()
    return atomic_write_text(vault / BORROWER_PROFILE, json.dumps(profile, indent=2) + "\n")


def household_hash_index(vault: Path) -> dict[str, str]:
    """Map sha256 -> '<borrower>:<doc_id>' for every OTHER borrower vault next to this one."""
    index: dict[str, str] = {}
    if vault.parent.name != "borrowers":
        return index
    for sibling in sorted(vault.parent.iterdir()):
        if sibling == vault or not (sibling / "data").is_dir():
            continue
        for r in read_csv("document_manifest.csv", data_dir=sibling / "data"):
            if r.get("sha256"):
                index[r["sha256"]] = f"{sibling.name}:{r.get('doc_id', '')}"
    return index


_LOCKS_GUARD = threading.Lock()
_VAULT_LOCKS: dict[str, list[Any]] = {}  # key -> [RLock, fd or None, depth]


def _open_lock_file(key: str) -> int:
    """Open per-vault lock file outside iCloud Drive; fall back to system temp dir if HOME is restricted."""
    candidates = [EXTERNAL_DATA_DIR / "locks", get_temp_dir() / "locks"]
    last_err: OSError | None = None
    for lock_dir in candidates:
        try:
            lock_dir.mkdir(parents=True, exist_ok=True)
            return os.open(lock_dir / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            last_err = exc
    assert last_err is not None
    raise last_err


@contextlib.contextmanager
def vault_lock(data_dir: Path):
    """Exclusive, reentrant lock for one vault's data/ CSVs, across threads AND processes.

    Hold it around any read-modify-write of a CSV (and whole ingest runs) so concurrent writers
    (CLI, an AI agent, web UI threads) can't overwrite each other's rows. Lock files live outside
    iCloud Drive (~/.local/share/student-loan-records/locks/, falling back to temp dir if unwritable),
    keyed by the vault's resolved path.
    """
    key = hashlib.sha256(str(Path(data_dir).resolve()).encode("utf-8")).hexdigest()[:32]
    with _LOCKS_GUARD:
        entry = _VAULT_LOCKS.setdefault(key, [threading.RLock(), None, 0])
    rlock: threading.RLock = entry[0]
    rlock.acquire()
    try:
        if entry[2] == 0:
            fd = _open_lock_file(key)
            fcntl.flock(fd, fcntl.LOCK_EX)
            entry[1] = fd
        entry[2] += 1
        try:
            yield
        finally:
            entry[2] -= 1
            if entry[2] == 0 and entry[1] is not None:
                fcntl.flock(entry[1], fcntl.LOCK_UN)
                os.close(entry[1])
                entry[1] = None
    finally:
        rlock.release()


def get_temp_dir() -> Path:
    """Return a writable temporary directory outside iCloud Drive."""
    base = Path(tempfile.gettempdir()) / "student-loan-records-tmp"
    base.mkdir(parents=True, exist_ok=True)
    return base


def today_iso() -> str:
    return dt.date.today().isoformat()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def slugify(text: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    if not cleaned:
        cleaned = "file"
    return cleaned[:max_len].strip("-") or "file"


OVERFLOW_KEY = "__overflow__"
LINE_KEY = "__line__"


def read_csv(
    filename: str, data_dir: Path | None = None, *, preserve_whitespace: bool = False
) -> list[dict[str, str]]:
    base = resolve_data_dir(data_dir)
    path = base / filename
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        rows = []
        for row in reader:
            if not any((",".join(v) if isinstance(v, list) else (v or "")).strip() for v in row.values()):
                continue
            if preserve_whitespace:
                clean = {k: ("" if v is None else v) for k, v in row.items() if k is not None}
            else:
                clean = {k: (v or "").strip() for k, v in row.items() if k is not None}
            overflow = row.get(None)  # type: ignore[call-overload]
            if overflow is not None:
                # More fields than header columns (e.g. an unquoted comma). Keep it visible instead of
                # dropping it; validate_data reports it and write_csv refuses to rewrite the file.
                clean[OVERFLOW_KEY] = ",".join(overflow) or "<empty extra field>"
                clean[LINE_KEY] = str(reader.line_num)
            rows.append(clean)
        return rows


def parse_iso_date(value: str | None) -> dt.date | None:
    """Strictly parse YYYY-MM-DD; returns None for blank or malformed/non-ISO dates."""
    if not value:
        return None
    s = value.strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return None
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> Path:
    """Atomically write text via a same-directory temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def write_csv(filename: str, rows: Iterable[dict[str, Any]], data_dir: Path | None = None) -> Path:
    base = resolve_data_dir(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    with vault_lock(base):
        return _write_csv_locked(filename, rows, base)


def _write_csv_locked(filename: str, rows: Iterable[dict[str, Any]], data_dir: Path) -> Path:
    base = resolve_data_dir(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    path = base / filename
    rows = list(rows)
    bad = [r for r in rows if r.get(OVERFLOW_KEY)]
    if bad:
        raise ValueError(
            f"Refusing to rewrite {path}: line(s) {', '.join(r.get(LINE_KEY, '?') for r in bad)} have more fields "
            "than the header (likely an unquoted comma). Fix them by hand first so no data is lost."
        )
    # Keep any extra columns the user added by hand (after the schema columns, in their existing order)
    fieldnames = list(SCHEMAS[filename])
    existing_header = _read_header(path)
    for col in existing_header + [k for r in rows for k in r.keys()]:
        if col and col not in fieldnames and col not in (OVERFLOW_KEY, LINE_KEY):
            fieldnames.append(col)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=base)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({k: "" if row.get(k) is None else str(row.get(k)) for k in fieldnames})
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _read_header(path: Path) -> list[str]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open("r", encoding="utf-8", newline="") as fh:
        return next(csv.reader(fh), [])


def append_csv_row(filename: str, row: dict[str, Any], data_dir: Path | None = None) -> Path:
    base = resolve_data_dir(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    with vault_lock(base):
        return _append_csv_row_locked(filename, row, base)


def _append_csv_row_locked(filename: str, row: dict[str, Any], data_dir: Path) -> Path:
    """Append one row, leaving every existing byte of the file untouched.

    The new file content (old bytes + one CSV line) is written to a same-directory temp file and swapped
    in with os.replace, so a crash leaves either the old file or the new one, never a half-written row.
    Existing rows are never re-parsed or re-serialized, so hand-added columns, spacing and quoting survive.
    """
    base = resolve_data_dir(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    path = base / filename
    header = _read_header(path)
    if not header:
        header = list(SCHEMAS[filename])
        prefix = ""
    else:
        with path.open("r", encoding="utf-8", newline="") as fh:  # newline="": keep line endings byte-for-byte
            prefix = fh.read()
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += "\r\n"
    unknown = [k for k, v in row.items() if k not in header and v not in (None, "")]
    if unknown:
        raise ValueError(f"{path} header has no column(s) {unknown}; refusing to drop their values.")
    buf = io.StringIO()
    writer = csv.writer(buf)
    if not prefix:
        writer.writerow(header)
    writer.writerow(["" if row.get(k) is None else str(row.get(k)) for k in header])
    return atomic_write_text(path, prefix + buf.getvalue())


def next_sequential_id(prefix: str, existing_ids: Iterable[str], year: int | None = None, width: int = 4) -> str:
    yr = year or dt.date.today().year
    pattern = re.compile(rf"^{re.escape(prefix)}-{yr}-(\d+)$")
    max_num = 0
    for item in existing_ids:
        match = pattern.match(item.strip())
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"{prefix}-{yr}-{max_num + 1:0{width}d}"


def parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    cleaned = re.sub(r"[$,%\s]", "", str(value).strip())
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    cleaned = re.sub(r"[,\s]", "", str(value).strip())
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def iter_year_months(start_ym: str, end_ym: str) -> list[str]:
    sy, sm = map(int, start_ym.split("-"))
    ey, em = map(int, end_ym.split("-"))
    if (sy, sm) > (ey, em):
        raise ValueError(f"start_ym ({start_ym}) must be <= end_ym ({end_ym})")
    out: list[str] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def split_refs(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in re.split(r"[;,]+", value) if part.strip()]


def relpath_str(path: Path, root: Path | None = None) -> str:
    base = root or PROJECT_ROOT
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def verify_archive_integrity(root: Path | None = None) -> dict[str, Any]:
    """Re-hash every file in document_manifest.csv and verify file + extracted text exist."""
    base = resolve_root(root)
    data_dir = base / "data"
    manifest = read_csv("document_manifest.csv", data_dir=data_dir)
    ok_count = 0
    missing_files: list[dict[str, str]] = []
    hash_mismatches: list[dict[str, str]] = []
    missing_hashes: list[dict[str, str]] = []
    missing_text: list[dict[str, str]] = []

    for row in manifest:
        doc_id = row.get("doc_id", "")
        archived_rel = row.get("archived_path", "")
        expected_sha = row.get("sha256", "")
        text_rel = row.get("extracted_text_path", "")

        archived_abs = base / archived_rel
        if not archived_rel or not archived_abs.exists():
            placeholder = archived_abs.parent / f".{archived_abs.name}.icloud" if archived_rel else None
            entry = {"doc_id": doc_id, "path": archived_rel}
            if placeholder and placeholder.exists():
                entry["icloud_evicted"] = "yes"
            missing_files.append(entry)
        elif not expected_sha:
            # A row with no recorded hash cannot be integrity-checked: never count it as verified.
            missing_hashes.append({"doc_id": doc_id, "path": archived_rel})
        else:
            actual_sha = sha256_file(archived_abs)
            if actual_sha != expected_sha:
                hash_mismatches.append(
                    {
                        "doc_id": doc_id,
                        "path": archived_rel,
                        "expected": expected_sha,
                        "actual": actual_sha,
                    }
                )
            else:
                ok_count += 1

        if text_rel and not (base / text_rel).exists():
            missing_text.append({"doc_id": doc_id, "path": text_rel})

    return {
        "total_manifest_rows": len(manifest),
        "verified_ok": ok_count,
        "missing_files": missing_files,
        "hash_mismatches": hash_mismatches,
        "missing_hashes": missing_hashes,
        "missing_extracted_text": missing_text,
        "passed": not missing_files and not hash_mismatches and not missing_hashes and not missing_text,
    }


def validate_data(root: Path | None = None) -> list[str]:
    """Check referential integrity across CSV tables."""
    base = resolve_root(root)
    data_dir = base / "data"
    warnings: list[str] = []

    loans = read_csv("loans.csv", data_dir=data_dir)
    employers = read_csv("employers.csv", data_dir=data_dir)
    manifest = read_csv("document_manifest.csv", data_dir=data_dir)
    pslf = read_csv("pslf_monthly_tracker.csv", data_dir=data_dir)
    payments = read_csv("payments_ledger.csv", data_dir=data_dir)
    statuses = read_csv("status_history.csv", data_dir=data_dir)
    disputes = read_csv("disputes_log.csv", data_dir=data_dir)
    comms = read_csv("communications_log.csv", data_dir=data_dir)

    loan_ids = {r["loan_id"] for r in loans if r.get("loan_id")}
    employer_ids = {r["employer_id"] for r in employers if r.get("employer_id")}
    doc_ids = {r["doc_id"] for r in manifest if r.get("doc_id")}
    dispute_ids = {r["dispute_id"] for r in disputes if r.get("dispute_id")}

    # Duplicate check on PSLF (year_month, loan_id)
    seen_pslf: set[tuple[str, str]] = set()
    for i, row in enumerate(pslf, start=2):
        ym = row.get("year_month", "")
        lid = row.get("loan_id", "")
        if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", ym):
            warnings.append(f"pslf_monthly_tracker.csv:{i} invalid year_month '{ym}'")
        if (ym, lid) in seen_pslf:
            warnings.append(f"pslf_monthly_tracker.csv:{i} duplicate (year_month, loan_id)=({ym}, {lid})")
        seen_pslf.add((ym, lid))
        if lid and lid not in loan_ids:
            warnings.append(f"pslf_monthly_tracker.csv:{i} unknown loan_id '{lid}'")
        eid = row.get("employer_id", "")
        if eid and eid not in employer_ids:
            warnings.append(f"pslf_monthly_tracker.csv:{i} unknown employer_id '{eid}'")
        did = row.get("dispute_id", "")
        if did and did not in dispute_ids:
            warnings.append(f"pslf_monthly_tracker.csv:{i} unknown dispute_id '{did}'")
        for doc_ref in split_refs(row.get("evidence_doc_ids")):
            if doc_ref not in doc_ids:
                warnings.append(f"pslf_monthly_tracker.csv:{i} unknown evidence doc_id '{doc_ref}'")

    for table_name, rows in [
        ("payments_ledger.csv", payments),
        ("status_history.csv", statuses),
        ("disputes_log.csv", disputes),
        ("communications_log.csv", comms),
        ("employers.csv", employers),
    ]:
        for i, row in enumerate(rows, start=2):
            for doc_ref in split_refs(row.get("evidence_doc_ids")):
                if doc_ref not in doc_ids:
                    warnings.append(f"{table_name}:{i} unknown evidence doc_id '{doc_ref}'")
            if "loan_id" in row and row.get("loan_id") and row["loan_id"].upper() != "ALL":
                if row["loan_id"] not in loan_ids:
                    warnings.append(f"{table_name}:{i} unknown loan_id '{row['loan_id']}'")
            if "loan_ids" in row and row.get("loan_ids"):
                for lid in split_refs(row.get("loan_ids")):
                    if lid.upper() != "ALL" and lid not in loan_ids:
                        warnings.append(f"{table_name}:{i} unknown loan_id '{lid}'")

    all_tables = {
        "loans.csv": loans,
        "employers.csv": employers,
        "document_manifest.csv": manifest,
        "pslf_monthly_tracker.csv": pslf,
        "payments_ledger.csv": payments,
        "status_history.csv": statuses,
        "disputes_log.csv": disputes,
        "communications_log.csv": comms,
    }
    for table_name, field_enums in ENUMS.items():
        for i, row in enumerate(all_tables[table_name], start=2):
            for field_name, allowed in field_enums.items():
                val = row.get(field_name, "")
                if val and val not in allowed:
                    warnings.append(
                        f"{table_name}:{i} invalid {field_name} '{val}' (allowed: {', '.join(sorted(allowed))})"
                    )

    for table_name, rows_ in all_tables.items():
        for i, row in enumerate(rows_, start=2):
            if row.get(OVERFLOW_KEY):
                warnings.append(
                    f"{table_name}: line {row.get(LINE_KEY, i)} has more fields than the header "
                    f"(extra: '{row[OVERFLOW_KEY]}'); likely an unquoted comma"
                )

    for table_name, date_cols in DATE_FIELDS.items():
        for i, row in enumerate(all_tables[table_name], start=2):
            for col in date_cols:
                val = row.get(col, "")
                if val and parse_iso_date(val) is None:
                    warnings.append(f"{table_name}:{i} invalid {col} '{val}' (expected YYYY-MM-DD)")

    for i, row in enumerate(comms, start=2):
        dt_val = row.get("date_time", "")
        if dt_val and parse_iso_date(dt_val[:10]) is None:
            warnings.append(f"communications_log.csv:{i} invalid date_time '{dt_val}' (expected YYYY-MM-DD...)")

    return warnings

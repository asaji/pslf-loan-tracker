"""Document ingestion, SHA-256 deduplication, PDF/image OCR extraction, and auto-classification."""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from common import (
    vault_lock,
    household_hash_index,
    read_borrower_profile,
    resolve_root,
    ARCHIVE_DIR,
    ARCHIVE_SUBDIRS,
    DATA_DIR,
    EXTRACTED_TEXT_DIR,
    NSLDS_SNAPSHOTS_DIR,
    PROJECT_ROOT,
    append_csv_row,
    atomic_write_text,
    get_temp_dir,
    next_sequential_id,
    now_iso,
    read_csv,
    relpath_str,
    sha256_file,
    slugify,
)
from nslds_parser import is_nslds_text, parse_nslds_text, save_snapshot

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".heic",
    ".webp",
    ".tif",
    ".tiff",
    ".txt",
    ".csv",
    ".json",
    ".html",
    ".htm",
    ".md",
    ".eml",
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"}
TEXT_EXTENSIONS = {".txt", ".csv", ".json", ".html", ".htm", ".md", ".eml"}
IGNORED_NAMES = {".ds_store", ".gitkeep", "thumbs.db"}


def _run_cmd(args: list[str], timeout: int = 120) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"Command not found: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out: {' '.join(args)}"


def _pdf_page_count(pdf_path: Path) -> int | None:
    rc, out, _ = _run_cmd(["pdfinfo", str(pdf_path)], timeout=30)
    if rc != 0:
        return None
    m = re.search(r"^Pages:\s+(\d+)", out, re.MULTILINE)
    return int(m.group(1)) if m else None


def _ocr_pdf_pages(pdf_path: Path, page_numbers: list[int]) -> dict[int, str]:
    """Rasterize and OCR specific 1-indexed pages of a PDF into a temp dir outside iCloud."""
    results: dict[int, str] = {}
    if not page_numbers:
        return results
    with tempfile.TemporaryDirectory(dir=get_temp_dir()) as tmpdir:
        tmp = Path(tmpdir)
        for pnum in page_numbers:
            prefix = tmp / f"p{pnum:04d}"
            rc, _, _ = _run_cmd(
                ["pdftoppm", "-png", "-r", "200", "-f", str(pnum), "-l", str(pnum), str(pdf_path), str(prefix)],
                timeout=60,
            )
            if rc != 0:
                continue
            imgs = sorted(tmp.glob(f"p{pnum:04d}-*.png"))
            if not imgs:
                continue
            rc2, out2, _ = _run_cmd(["tesseract", str(imgs[0]), "stdout", "--psm", "3"], timeout=60)
            if rc2 == 0 and out2.strip():
                results[pnum] = out2.strip()
    return results


def extract_text_with_warnings(path: Path, max_ocr_pages: int = 25) -> tuple[str, str, list[str]]:
    """Extract text from PDF, image, HEIC, or plain-text file. Returns (text, method, warnings)."""
    ext = path.suffix.lower()
    warnings: list[str] = []

    if ext in TEXT_EXTENSIONS:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "", "read_error", ["Failed to read text file"]
        return text, "utf8_text", warnings

    if ext == ".pdf":
        rc, out, _ = _run_cmd(["pdftotext", "-layout", str(path), "-"])
        total_pages = _pdf_page_count(path)

        # Split pdftotext output by form-feed page breaks to inspect each page individually
        raw_pages = out.split("\x0c") if rc == 0 else []
        if raw_pages and raw_pages[-1] == "":
            raw_pages.pop()

        if total_pages is None:
            total_pages = len(raw_pages) if raw_pages else None

        # Normalize per-page text list to match total_pages when known
        if total_pages and len(raw_pages) < total_pages:
            raw_pages.extend([""] * (total_pages - len(raw_pages)))

        if raw_pages:
            sparse_pages = [
                idx for idx, ptxt in enumerate(raw_pages, start=1) if len(re.sub(r"\s+", "", ptxt)) < 40
            ]
            digital_pages = [idx for idx in range(1, len(raw_pages) + 1) if idx not in sparse_pages]

            if not sparse_pages:
                return out, "pdftotext", warnings

            # Determine which sparse pages to OCR, and warn loudly if capped
            pages_to_ocr = sparse_pages[:max_ocr_pages]
            skipped_count = len(sparse_pages) - len(pages_to_ocr)
            if skipped_count > 0:
                warnings.append(
                    f"OCR truncated at {max_ocr_pages} of {len(sparse_pages)} scanned pages "
                    f"(total PDF pages: {len(raw_pages)}; {skipped_count} scanned pages not OCR'd)"
                )

            ocr_map = _ocr_pdf_pages(path, pages_to_ocr)
            if digital_pages:
                # Mixed PDF: preserve digital text pages and interleave OCR'd scanned pages in page order
                combined_chunks: list[str] = []
                for idx, ptxt in enumerate(raw_pages, start=1):
                    if idx in ocr_map:
                        combined_chunks.append(f"--- [OCR Page {idx}] ---\n{ocr_map[idx]}")
                    elif ptxt.strip():
                        combined_chunks.append(ptxt.strip())
                method = "pdftotext+tesseract" if ocr_map else "pdftotext"
                return "\n\n".join(combined_chunks), method, warnings

            # Fully scanned PDF (no digital pages)
            if ocr_map:
                chunks = [f"--- [OCR Page {p}] ---\n{ocr_map[p]}" for p in pages_to_ocr if p in ocr_map]
                return "\n\n".join(chunks), "pdftoppm+tesseract", warnings
            return out, "pdftotext_empty", warnings

        # Fallback when pdftotext failed or returned 0 pages
        ocr_text, trunc_warn = _ocr_pdf(path, max_pages=max_ocr_pages, total_pages=total_pages)
        if trunc_warn:
            warnings.append(trunc_warn)
        if ocr_text.strip():
            return ocr_text, "pdftoppm+tesseract", warnings
        return out, "pdftotext_empty", warnings

    if ext == ".heic":
        with tempfile.TemporaryDirectory(dir=get_temp_dir()) as tmpdir:
            png_path = Path(tmpdir) / "converted.png"
            rc, _, _ = _run_cmd(["sips", "-s", "format", "png", str(path), "--out", str(png_path)])
            if rc == 0 and png_path.exists():
                rc2, out2, _ = _run_cmd(["tesseract", str(png_path), "stdout", "--psm", "3"])
                if rc2 == 0:
                    return out2, "sips+tesseract", warnings
        return "", "heic_ocr_failed", warnings

    if ext in IMAGE_EXTENSIONS:
        rc, out, _ = _run_cmd(["tesseract", str(path), "stdout", "--psm", "3"])
        if rc == 0:
            return out, "tesseract", warnings
        return "", "tesseract_failed", warnings

    return "", "unsupported", warnings


def extract_text(path: Path, max_ocr_pages: int = 25) -> tuple[str, str]:
    """Extract text from PDF, image, HEIC, or plain-text file. Returns (text, method)."""
    text, method, _warnings = extract_text_with_warnings(path, max_ocr_pages=max_ocr_pages)
    return text, method


def _ocr_pdf(pdf_path: Path, max_pages: int = 25, total_pages: int | None = None) -> tuple[str, str]:
    trunc_warn = ""
    if total_pages is not None and total_pages > max_pages:
        trunc_warn = (
            f"OCR truncated at {max_pages} of {total_pages} pages "
            f"({total_pages - max_pages} pages not OCR'd)"
        )
    with tempfile.TemporaryDirectory(dir=get_temp_dir()) as tmpdir:
        prefix = Path(tmpdir) / "page"
        rc, _, _ = _run_cmd(
            ["pdftoppm", "-png", "-r", "200", "-l", str(max_pages), str(pdf_path), str(prefix)],
            timeout=180,
        )
        if rc != 0:
            return "", trunc_warn
        pages = sorted(Path(tmpdir).glob("page-*.png"))
        chunks: list[str] = []
        for idx, page_img in enumerate(pages, start=1):
            rc2, out2, _ = _run_cmd(["tesseract", str(page_img), "stdout", "--psm", "3"], timeout=60)
            if rc2 == 0 and out2.strip():
                chunks.append(f"--- [OCR Page {idx}] ---\n{out2.strip()}")
        return "\n\n".join(chunks), trunc_warn


def infer_document_date_with_source(path: Path, text: str) -> tuple[str, str]:
    """Infer YYYY-MM-DD from filename, NSLDS header, or document text.

    Returns (date, how_found). When no date is found, returns ("", "not_found"): the file's
    modification time is NOT used, because it reflects when the file was downloaded or copied,
    not the document's date, and AGENTS.md forbids guessing dates.
    """
    name = path.name

    # 1. Explicit YYYY-MM-DD or YYYY_MM_DD in filename
    m = re.search(r"(20\d{2})[-_](0[1-9]|1[0-2])[-_](0[1-9]|[12]\d|3[01])", name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}", "filename"

    # 2. Compact YYYYMMDD in filename
    m = re.search(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)", name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}", "filename"

    # 3. MM-DD-YYYY or MM_DD_YYYY in filename
    m = re.search(r"(0[1-9]|1[0-2])[-_](0[1-9]|[12]\d|3[01])[-_](20\d{2})", name)
    if m:
        return f"{m.group(3)}-{m.group(1)}-{m.group(2)}", "filename"

    # 4. NSLDS File Request Date
    m = re.search(r"File Request Date:\s*(\d{2}/\d{2}/20\d{2})", text[:2000])
    if m:
        try:
            return dt.datetime.strptime(m.group(1), "%m/%d/%Y").date().isoformat(), "nslds_header"
        except ValueError:
            pass

    # 5. Date near top of text (e.g., Statement Date, Date:, Month DD, YYYY, MM/DD/YYYY)
    # Skip labels that name a date other than the document's own (form expiration, payment due,
    # "valid through"), and anything after today: those are never the document date.
    head = text[:2500]
    today = dt.date.today().isoformat()
    for m in re.finditer(
        r"\b(?:Statement Date|Date|Letter Date|Generated|As of)\b\s*[:\-]?\s*"
        r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+20\d{2}|\d{1,2}/\d{1,2}/20\d{2})",
        head,
        re.IGNORECASE,
    ):
        before = head[max(0, m.start() - 24) : m.start()].lower()
        if re.search(r"(expir|exp\.|omb|due|valid|through|thru|effective)\s*$", before):
            continue
        parsed = _parse_flexible_date(m.group(1))
        if parsed and parsed <= today:
            return parsed, "text"

    return "", "not_found"


def infer_document_date(path: Path, text: str) -> str:
    """Infer YYYY-MM-DD, or "" when no date can be found (never guessed)."""
    return infer_document_date_with_source(path, text)[0]


def _file_mtime_date(path: Path) -> str:
    return dt.datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()


def _parse_flexible_date(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw.strip()).replace("Sept.", "Sep").replace("Sept ", "Sep ")
    for fmt in ("%m/%d/%Y", "%B %d, %Y", "%b %d, %Y", "%b. %d, %Y", "%B %d %Y", "%b %d %Y"):
        try:
            return dt.datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


_DISPUTE_NAME_TOKENS = {"cfpb", "ombudsman", "reconsideration", "congressional", "complaint", "dispute"}
_EMPLOYMENT_NAME_TOKENS = {"ecf", "employer", "w2"}
_BANK_NAME_TOKENS = {"bank", "chase", "bofa", "wells", "schwab", "checking", "ach"}

# Servicer statements and letters routinely carry boilerplate such as "you may file a complaint with
# the Consumer Financial Protection Bureau" or "contact the FSA Ombudsman". Text-based dispute detection
# therefore only looks at the document's opening lines (its title area), never the whole body.
_DISPUTE_TITLE_RE = re.compile(
    r"\b(complaint|reconsideration request|ombudsman|congressional inquiry|dispute)\b", re.IGNORECASE
)
_DISPUTE_TITLE_CHARS = 300


def _name_tokens(name_l: str) -> set[str]:
    """Split a lowercase filename into whole-word tokens; 'w-2'/'w_2' become 'w2', 'pslf_form' stays one token too."""
    stem = name_l.rsplit(".", 1)[0]
    stem = re.sub(r"(?<![a-z0-9])w[-_ ]?2(?![a-z0-9])", "w2", stem)
    tokens = set(re.split(r"[^a-z0-9]+", stem))
    if "pslf_form" in stem or "pslf-form" in stem:
        tokens.add("pslf_form")
    tokens.discard("")
    return tokens


def _has_word(pattern: str, text: str) -> bool:
    # Letters/digits on either side mean it's part of a longer word ("payee", "library"); "_" and "-" do not.
    return re.search(rf"(?<![a-z0-9])(?:{pattern})(?![a-z0-9])", text) is not None


def classify_document(path: Path, text: str) -> tuple[str, str]:
    """Heuristically classify (source, doc_type) from filename and extracted text."""
    name_l = path.name.lower()
    text_l = text[:12000].lower()
    combined = f"{name_l}\n{text_l}"
    ext = path.suffix.lower()
    tokens = _name_tokens(name_l)

    if is_nslds_text(text) or "mystudentdata" in name_l or "nslds" in name_l:
        return "nslds", "nslds_export"

    # Source classification
    source = "other"
    if tokens & _DISPUTE_NAME_TOKENS or _DISPUTE_TITLE_RE.search(text[:_DISPUTE_TITLE_CHARS]):
        source = "disputes"
    elif tokens & (_EMPLOYMENT_NAME_TOKENS | {"pslf_form"}) or (
        "public service loan forgiveness (pslf) & temporary expanded pslf (tepslf) certification" in text_l
    ):
        source = "employment_pslf"
    elif tokens & _BANK_NAME_TOKENS:
        source = "payments_bank"
    elif "mohela" in combined:
        source = "mohela"
    elif any(k in combined for k in ("studentaid.gov", "federal student aid", "u.s. department of education")) or _has_word(
        "pslf|tepslf", combined
    ):
        source = "fsa"

    # Document type classification
    doc_type = "screenshot" if ext in (IMAGE_EXTENSIONS | {".heic"}) else "document"
    # A PSLF count reference such as "84 of 120" or "84/120" (not a dollar amount like $120.00)
    pslf_count_ref = re.search(r"\b\d{1,3}\s*(?:of|/)\s*120\b(?![.,]\d)", text_l) is not None
    if source == "employment_pslf":
        doc_type = "ecf_form"
    elif source == "payments_bank":
        doc_type = "bank_proof"
    elif source == "disputes":
        doc_type = "dispute_filing"
    elif "billing statement" in combined or "statement date" in text_l or "amount due" in text_l:
        doc_type = "billing_statement"
    elif "qualifying payment" in combined or (
        _has_word("pslf", combined) and ("payment count" in combined or pslf_count_ref)
    ):
        doc_type = "pslf_count_update"
    elif "payment history" in combined:
        doc_type = "payment_history"
    elif _has_word("forbearance|deferment", combined):
        doc_type = "forbearance_notice"
    elif "income-driven" in combined or "save plan" in combined or "recertification" in combined or _has_word(
        "idr|ibr|paye", combined
    ):
        doc_type = "idr_notice"
    elif any(k in combined for k in ("account summary", "loan details", "my aid")):
        doc_type = "account_summary"
    elif _has_word("message|inbox|correspondence|letter", combined):
        doc_type = "correspondence"

    return source, doc_type


def discover_icloud_placeholders(source_dir: Path) -> list[Path]:
    """Detect evicted iCloud Drive placeholder files (*.icloud) so they are never silently skipped."""
    if not source_dir.exists():
        return []
    return sorted(p for p in source_dir.rglob("*.icloud") if p.is_file())


def discover_files(source_dir: Path) -> list[Path]:
    if not source_dir.exists():
        return []
    files: list[Path] = []
    for p in sorted(source_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.name.lower() in IGNORED_NAMES or p.name.startswith("._") or p.suffix.lower() == ".icloud":
            continue
        if p.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        files.append(p)
    return files


def scan_folder(
    source_dir: Path,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Dry-run scan of an inbox or external directory without moving or modifying any files."""
    base = resolve_root(root)
    manifest = read_csv("document_manifest.csv", data_dir=base / "data")
    existing_hashes = {r["sha256"]: r["doc_id"] for r in manifest if r.get("sha256")}
    other_vault_hashes = household_hash_index(base)

    items: list[dict[str, Any]] = []
    seen_in_batch: dict[str, str] = {}
    for file_path in discover_files(source_dir):
        sha = sha256_file(file_path)
        dup_of = existing_hashes.get(sha) or seen_in_batch.get(sha)
        if not dup_of:
            seen_in_batch[sha] = file_path.name
        # Quick metadata preview (skip heavy OCR during scan if PDF/text is quick; light text peek for txt/pdf)
        preview_text = ""
        if file_path.suffix.lower() in TEXT_EXTENSIONS:
            preview_text = file_path.read_text(encoding="utf-8", errors="replace")[:8000]
        elif file_path.suffix.lower() == ".pdf":
            rc, out, _ = _run_cmd(["pdftotext", "-f", "1", "-l", "2", str(file_path), "-"], timeout=20)
            if rc == 0:
                preview_text = out[:8000]
        source, doc_type = classify_document(file_path, preview_text)
        doc_date = infer_document_date(file_path, preview_text)
        slug = slugify(file_path.stem)
        proposed_name = f"{doc_date or 'undated'}__{source}__{doc_type}__{slug}__{sha[:8]}{file_path.suffix.lower()}"
        items.append(
            {
                "path": str(file_path),
                "relative_path": relpath_str(file_path, source_dir),
                "size_bytes": file_path.stat().st_size,
                "sha256": sha,
                "duplicate_of": dup_of or "",
                "source": source,
                "doc_type": doc_type,
                "document_date": doc_date,
                "proposed_filename": proposed_name,
                "shared_with": other_vault_hashes.get(sha, ""),
                "identity_check": (
                    "; ".join(check_borrower_identity(base, preview_text))
                    if source == "nslds" and is_nslds_text(preview_text)
                    else ""
                ),
            }
        )
    return items


def nslds_student_name(text: str) -> tuple[str, str]:
    """Return (first, last) from a MyStudentData.txt header, uppercased; blanks if absent."""
    head = text[:4000]
    first = re.search(r"^\s*Student First Name\s*:\s*(.*)$", head, re.MULTILINE | re.IGNORECASE)
    last = re.search(r"^\s*Student Last Name\s*:\s*(.*)$", head, re.MULTILINE | re.IGNORECASE)
    return (
        (first.group(1).strip().upper() if first else ""),
        (last.group(1).strip().upper() if last else ""),
    )


def check_borrower_identity(vault: Path, text: str) -> tuple[str, str]:
    """Compare an NSLDS export's student name with the vault's borrower.json.

    Returns (status, message): status is "match", "mismatch", "no_profile", or "no_name_in_file".
    """
    profile = read_borrower_profile(vault)
    want_first = profile.get("nslds_first_name", "")
    want_last = profile.get("nslds_last_name", "")
    got_first, got_last = nslds_student_name(text)
    if not (want_first and want_last):
        return "no_profile", (
            f"borrower identity not checked: {vault.name}/borrower.json has no name "
            f"(run ./loanctl set-identity -b {vault.name} --first ... --last ...)"
        )
    if not (got_first or got_last):
        return "no_name_in_file", "NSLDS export has no Student First/Last Name lines; borrower identity not checked"
    if got_first != want_first or got_last != want_last:
        return "mismatch", (
            f"NSLDS export is for {got_first} {got_last}, but this vault belongs to {want_first} {want_last}"
        )
    return "match", ""


def _atomic_copy_file(src: Path, dst: Path) -> None:
    """Copy a file into dst via a same-directory temp file + fsync + os.replace."""
    if dst.exists():
        # Archived source files are immutable (AGENTS.md rule 1): never replace one.
        raise FileExistsError(f"Refusing to overwrite existing archive file: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        shutil.copy2(src, tmp_path)
        with tmp_path.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_path, dst)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def ingest_folder(
    source_dir: Path,
    root: Path | None = None,
    copy_only: bool = False,
    source_override: str | None = None,
    doc_type_override: str | None = None,
    extra_tags: list[str] | None = None,
    dry_run: bool = False,
    max_ocr_pages: int = 25,
    allow_shared: bool = False,
    allow_identity_mismatch: bool = False,
) -> dict[str, Any]:
    """Locked wrapper: holds the vault lock for the whole read-modify-write (see common.vault_lock)."""
    with vault_lock(resolve_root(root) / "data"):
        return _ingest_folder_locked(source_dir=source_dir, root=root, copy_only=copy_only, source_override=source_override, doc_type_override=doc_type_override, extra_tags=extra_tags, dry_run=dry_run, max_ocr_pages=max_ocr_pages, allow_shared=allow_shared, allow_identity_mismatch=allow_identity_mismatch)


def _ingest_folder_locked(
    source_dir: Path,
    root: Path | None = None,
    copy_only: bool = False,
    source_override: str | None = None,
    doc_type_override: str | None = None,
    extra_tags: list[str] | None = None,
    dry_run: bool = False,
    max_ocr_pages: int = 25,
    allow_shared: bool = False,
    allow_identity_mismatch: bool = False,
) -> dict[str, Any]:
    """Ingest, deduplicate, extract text/OCR, archive, and register documents in document_manifest.csv."""
    base = resolve_root(root)
    data_dir = base / "data"
    archive_dir = base / "archive"
    extracted_dir = archive_dir / "extracted_text"
    snapshots_dir = data_dir / "nslds_snapshots"

    manifest = read_csv("document_manifest.csv", data_dir=data_dir)
    existing_hashes = {r["sha256"]: r["doc_id"] for r in manifest if r.get("sha256")}
    existing_doc_ids = [r["doc_id"] for r in manifest if r.get("doc_id")]

    ingested: list[dict[str, Any]] = []
    skipped_duplicates: list[dict[str, str]] = []
    nslds_parsed: list[str] = []
    parse_warnings: list[str] = []
    ocr_warnings: list[str] = []
    blocked: list[dict[str, str]] = []
    other_vault_hashes = household_hash_index(base)
    icloud_placeholders = [relpath_str(p, source_dir) for p in discover_icloud_placeholders(source_dir)]

    files = discover_files(source_dir)
    for file_path in files:
        sha = sha256_file(file_path)
        if sha in existing_hashes:
            skipped_duplicates.append(
                {
                    "file": relpath_str(file_path, source_dir),
                    "duplicate_of": existing_hashes[sha],
                }
            )
            continue

        notes_list: list[str] = []
        file_rel = relpath_str(file_path, source_dir)
        shared_with = other_vault_hashes.get(sha)
        if shared_with:
            if not allow_shared:
                blocked.append(
                    {
                        "file": file_rel,
                        "reason": f"identical file already archived for another borrower ({shared_with}); "
                        "left in inbox. If it truly belongs to both, re-run with --allow-shared.",
                    }
                )
                continue
            notes_list.append(f"shared document: identical file also archived as {shared_with}")

        text, ocr_method, file_ocr_warnings = extract_text_with_warnings(file_path, max_ocr_pages=max_ocr_pages)
        auto_source, auto_doc_type = classify_document(file_path, text)
        source = source_override or auto_source
        if source not in ARCHIVE_SUBDIRS:
            source = "other"
        doc_type = doc_type_override or auto_doc_type

        if source == "nslds" and is_nslds_text(text):
            id_status, id_msg = check_borrower_identity(base, text)
            if id_status == "mismatch" and not allow_identity_mismatch:
                blocked.append({"file": file_rel, "reason": f"{id_msg}; left in inbox (wrong borrower's folder?)"})
                continue
            if id_status != "match":
                notes_list.append(f"needs_review: {id_msg}")

        doc_date, _found_by = infer_document_date_with_source(file_path, text)
        if not doc_date:
            notes_list.append(
                "needs_review: document_date not found in filename or text; enter it from the document "
                f"(file modified {_file_mtime_date(file_path)}, not used)"
            )
        # Undated documents get an ID in the year they were ingested
        doc_year = int(doc_date[:4]) if doc_date else dt.date.today().year
        doc_id = next_sequential_id("DOC", existing_doc_ids, year=doc_year, width=4)
        for w in file_ocr_warnings:
            ocr_warnings.append(f"{doc_id}: {w}")
            notes_list.append(f"needs_review: {w}")

        slug = slugify(file_path.stem)
        ext = file_path.suffix.lower()
        archived_name = f"{doc_date or 'undated'}__{source}__{doc_type}__{slug}__{sha[:8]}{ext}"
        target_dir = archive_dir / ARCHIVE_SUBDIRS[source]
        archived_path = target_dir / archived_name
        extracted_path = extracted_dir / f"{doc_id}.txt"

        orig_rel = file_rel
        conflict = next((p for p in (archived_path, extracted_path) if p.exists()), None)
        if conflict is not None:
            blocked.append(
                {
                    "file": file_rel,
                    "reason": f"{relpath_str(conflict, base)} already exists but is not in the manifest; "
                    "refusing to overwrite it. Investigate before re-ingesting.",
                }
            )
            continue
        tags_list = list(extra_tags or [])
        if source == "nslds" and "nslds" not in tags_list:
            tags_list.append("nslds")
        tags_str = ";".join(dict.fromkeys(t.strip() for t in tags_list if t.strip()))

        record = {
            "doc_id": doc_id,
            "sha256": sha,
            "original_filename": orig_rel,
            "archived_path": relpath_str(archived_path, base),
            "extracted_text_path": relpath_str(extracted_path, base),
            "file_ext": ext.lstrip("."),
            "file_size_bytes": str(file_path.stat().st_size),
            "source": source,
            "doc_type": doc_type,
            "document_date": doc_date,
            "captured_at": now_iso(),
            "period_start": "",
            "period_end": "",
            "loan_ids": "",
            "tags": tags_str,
            "review_status": "raw",
            "ocr_method": ocr_method,
            "text_chars": str(len(text)),
            "notes": "; ".join(notes_list),
        }

        if not dry_run:
            created_paths: list[Path] = []
            try:
                # Crash-safe order: copy to archive -> write extracted text -> parse NSLDS ->
                # commit manifest row atomically -> ONLY THEN remove source file from inbox.
                _atomic_copy_file(file_path, archived_path)
                created_paths.append(archived_path)

                header_block = (
                    f"doc_id: {doc_id}\n"
                    f"original_filename: {orig_rel}\n"
                    f"archived_path: {record['archived_path']}\n"
                    f"source: {source}\n"
                    f"doc_type: {doc_type}\n"
                    f"document_date: {doc_date}\n"
                    f"sha256: {sha}\n"
                    f"ocr_method: {ocr_method}\n"
                    f"{'=' * 72}\n\n"
                )
                atomic_write_text(extracted_path, header_block + text)
                created_paths.append(extracted_path)

                snap_rel: str | None = None
                if source == "nslds" and is_nslds_text(text):
                    snap = parse_nslds_text(text, source_doc_id=doc_id, captured_date=doc_date)
                    snap_path = save_snapshot(snap, snapshots_dir=snapshots_dir)
                    created_paths.append(snap_path)
                    snap_rel = relpath_str(snap_path, base)
                    for w in snap.get("parse_warnings", []):
                        parse_warnings.append(f"{doc_id}: {w}")
                        notes_list.append(f"needs_review: NSLDS parse warning: {w}")
                    record["notes"] = "; ".join(notes_list)

                append_csv_row("document_manifest.csv", record, data_dir=data_dir)
                if snap_rel:
                    nslds_parsed.append(snap_rel)
            except BaseException:
                # Roll back newly written archive/extracted/snapshot artifacts; original inbox file is untouched.
                for p in reversed(created_paths):
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

            if not copy_only:
                file_path.unlink()

        existing_doc_ids.append(doc_id)
        existing_hashes[sha] = doc_id
        ingested.append(record)

    return {
        "source_dir": str(source_dir),
        "dry_run": dry_run,
        "copy_only": copy_only,
        "ingested_count": len(ingested),
        "skipped_duplicate_count": len(skipped_duplicates),
        "nslds_snapshots_created": nslds_parsed,
        "parse_warnings": parse_warnings,
        "ocr_warnings": ocr_warnings,
        "icloud_placeholders": icloud_placeholders,
        "blocked": blocked,
        "ingested": ingested,
        "skipped_duplicates": skipped_duplicates,
    }

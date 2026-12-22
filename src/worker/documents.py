"""Embedded document classification, validation, conversion, and Markdown sanitization.

Runs directly inside the worker image (no external sidecar). Text attachments
(.md, .markdown, .txt, .csv, .json) are validated and passed through as UTF-8
(cp1252 inputs are transcoded to <stem>.converted.md). Office and PDF
attachments (.pdf, .docx, .xlsx, .xls, .pptx) are validated for magic bytes
and container/PDF integrity, then converted with MarkItDown(enable_plugins=False)
inside a bounded child subprocess so memory is reclaimed immediately and hung
conversions cannot stall the SQS poll loop.

Legacy .doc (Word 97-2003) is intentionally unsupported in v1.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
DEFAULT_CONVERT_TIMEOUT_SECONDS = 60.0
MAX_ORIGINAL_NAME_CHARS = 180

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}
)
TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".markdown", ".txt", ".csv", ".json"}
)
OFFICE_EXTENSIONS: frozenset[str] = frozenset(
    {".pdf", ".docx", ".xlsx", ".xls", ".pptx"}
)
LEGACY_UNSUPPORTED_EXTENSIONS: frozenset[str] = frozenset({".doc"})
KNOWN_EXTENSIONS: frozenset[str] = (
    IMAGE_EXTENSIONS | TEXT_EXTENSIONS | OFFICE_EXTENSIONS | LEGACY_UNSUPPORTED_EXTENSIONS
)

_IMAGE_MIMES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"}
)
_TEXT_MIMES: frozenset[str] = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/x-markdown",
        "text/csv",
        "application/csv",
        "application/json",
    }
)
_OFFICE_MIMES: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}

_OOXML_REQUIRED_MEMBER: dict[str, str] = {
    ".docx": "word/document.xml",
    ".xlsx": "xl/workbook.xml",
    ".pptx": "ppt/presentation.xml",
}
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

_ALLOWED_CHILD_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "HOME")

# Markdown table sanitization regexes and thresholds.
_RE_SEPARATOR_ROW = re.compile(r"^\|\s*[-:]+\s*(\|\s*[-:]+\s*)+\|?\s*$")
_RE_NAN_CELL = re.compile(r"(?<=\|) *NaN *(?=\|)")
_RE_UNNAMED_CELL = re.compile(r"(?<=\|) *Unnamed:\s*\d+ *(?=\|)")
_RE_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_RE_TRAILING_WS = re.compile(r"[ \t]+$", flags=re.MULTILINE)
_RE_BLANK_WS_LINE = re.compile(r"^[ \t]+$", flags=re.MULTILINE)
_RE_DECORATIVE_RULE = re.compile(r"^[\-=\*_\u00b7]{3,}\s*$", flags=re.MULTILINE)
_RE_MULTI_NEWLINE = re.compile(r"\n{3,}")
_RE_NAME_CONTROL = re.compile(r"[\r\n\t\x00-\x1f\x7f|]+")
_SPARSE_THRESHOLD = 0.55


@dataclass(frozen=True)
class DocumentResult:
    """Outcome of validating and optionally converting a document attachment."""

    category: str
    status: str  # "passthrough" | "ok" | "failed"
    readable_path: str | None = None
    conversion: str = "passthrough"  # "passthrough" | "ok" | "failed:<reason>"
    reason: str | None = None
    error: str | None = None
    char_count: int | None = None


def _failed(category: str, reason: str, error: str) -> DocumentResult:
    return DocumentResult(
        category=category,
        status="failed",
        readable_path=None,
        conversion=f"failed:{reason}",
        reason=reason,
        error=error,
    )


def sanitize_original_name(name: str | None) -> str | None:
    """Strip control characters and delimiters from an untrusted filename."""
    if not isinstance(name, str):
        return None
    cleaned = _RE_NAME_CONTROL.sub(" ", name).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_ORIGINAL_NAME_CHARS:
        cleaned = cleaned[: MAX_ORIGINAL_NAME_CHARS - 1] + "..."
    return cleaned


def normalize_extension(ext: str | None) -> str | None:
    """Normalize an extension string to lowercase with a leading dot."""
    if not isinstance(ext, str):
        return None
    value = ext.strip().lower()
    if not value:
        return None
    if not value.startswith("."):
        value = "." + value
    if len(value) > 11 or not value[1:].isalnum():
        return None
    return value


def resolve_extension(
    *,
    file_name: str | None = None,
    file_path: str | None = None,
    mime_type: str | None = None,
    declared_extension: str | None = None,
) -> str | None:
    """Pick the normalized file extension from explicit metadata or MIME fallback."""
    normalized_declared = normalize_extension(declared_extension)
    if normalized_declared is not None:
        return normalized_declared
    for candidate in (file_name, file_path):
        if isinstance(candidate, str) and candidate:
            suffix = normalize_extension(Path(candidate).suffix)
            if suffix is not None:
                return suffix
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime in _OFFICE_MIMES:
        return _OFFICE_MIMES[mime]
    if mime == "application/json":
        return ".json"
    if mime in ("text/csv", "application/csv"):
        return ".csv"
    if mime in ("text/markdown", "text/x-markdown"):
        return ".md"
    if mime == "text/plain":
        return ".txt"
    return None


def classify_document(
    *,
    file_name: str | None = None,
    file_path: str | None = None,
    mime_type: str | None = None,
    declared_category: str | None = None,
    declared_extension: str | None = None,
) -> str:
    """Classify an attachment as image, text, office, or unsupported."""
    ext = resolve_extension(
        file_name=file_name,
        file_path=file_path,
        mime_type=mime_type,
        declared_extension=declared_extension,
    )
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in TEXT_EXTENSIONS:
        return "text"
    if ext in OFFICE_EXTENSIONS:
        return "office"
    if ext in LEGACY_UNSUPPORTED_EXTENSIONS:
        return "unsupported"

    # Explicit unrecognized extensions (e.g. .zip, .exe) are never promoted by category/MIME.
    if normalize_extension(declared_extension) is not None:
        return "unsupported"
    for candidate in (file_name, file_path):
        if isinstance(candidate, str) and normalize_extension(Path(candidate).suffix) is not None:
            return "unsupported"

    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime.startswith("image/") or mime in _IMAGE_MIMES:
        return "image"
    if mime in _OFFICE_MIMES:
        return "office"
    if mime in _TEXT_MIMES or mime.startswith("text/"):
        return "text"

    if declared_category in ("image", "text", "office"):
        return declared_category
    return "unsupported"


# --- Markdown sanitization ---


def _is_separator_row(line: str) -> bool:
    return bool(_RE_SEPARATOR_ROW.match(line))


def _sanitize_table_line(line: str) -> str:
    """Replace NaN and Unnamed:N placeholders with empty Markdown cells."""
    line = _RE_NAN_CELL.sub(" ", line)
    line = _RE_UNNAMED_CELL.sub(" ", line)
    return line


def _is_table_row_all_empty(line: str) -> bool:
    if not line.startswith("|") or _is_separator_row(line):
        return False
    cells = [c.strip() for c in line.strip("|").split("|")]
    return all(c == "" for c in cells)


def _table_sparsity(rows: list[str]) -> float:
    total = 0
    empty = 0
    for row in rows:
        if _is_separator_row(row):
            continue
        cells = [c.strip() for c in row.strip("|").split("|")]
        total += len(cells)
        empty += sum(1 for c in cells if c == "")
    return empty / total if total > 0 else 0.0


def _flatten_table_row(row: str) -> str:
    cells = [c.strip() for c in row.strip("|").split("|")]
    non_empty = [c for c in cells if c]
    if not non_empty:
        return ""
    if len(non_empty) == 1:
        return non_empty[0]
    if len(non_empty) == 2:
        return f"**{non_empty[0]}:** {non_empty[1]}"
    return f"**{non_empty[0]}:** {' | '.join(non_empty[1:])}"


def _maybe_flatten_table(block: list[str]) -> list[str]:
    data_rows = [r for r in block if not _is_separator_row(r)]
    if not data_rows or _table_sparsity(data_rows) < _SPARSE_THRESHOLD:
        return block
    result: list[str] = []
    for row in block:
        if _is_separator_row(row):
            continue
        text = _flatten_table_row(row)
        if text:
            result.append(text)
    return result


def _process_tables(text: str) -> str:
    """Clean Markdown tables: strip NaN/Unnamed, empty rows, orphan separators, sparse tables."""
    lines = text.split("\n")
    cleaned: list[str] = []

    # Phase 1: sanitize NaN/Unnamed cells and drop completely empty rows.
    for line in lines:
        if line.startswith("|") and not _is_separator_row(line):
            line = _sanitize_table_line(line)
            if _is_table_row_all_empty(line):
                continue
        cleaned.append(line)

    # Phase 2: remove orphan separator rows with no preceding header/data row.
    no_orphans: list[str] = []
    for idx, line in enumerate(cleaned):
        if _is_separator_row(line):
            prev = next(
                (cleaned[j] for j in range(idx - 1, -1, -1) if cleaned[j].strip()),
                "",
            )
            if not prev.startswith("|") or _is_separator_row(prev):
                continue
        no_orphans.append(line)

    # Phase 3: flatten sparse form-like tables into key/value lines.
    final: list[str] = []
    i = 0
    while i < len(no_orphans):
        line = no_orphans[i]
        if line.startswith("|"):
            block: list[str] = []
            while i < len(no_orphans) and no_orphans[i].startswith("|"):
                block.append(no_orphans[i])
                i += 1
            final.extend(_maybe_flatten_table(block))
        else:
            final.append(line)
            i += 1

    return "\n".join(final)


def sanitize_markdown(text: str) -> str:
    """Normalize converted Markdown output for compact, clean LLM consumption."""
    if not text:
        return ""

    text = _RE_CONTROL_CHARS.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _process_tables(text)
    text = _RE_TRAILING_WS.sub("", text)
    text = _RE_BLANK_WS_LINE.sub("", text)
    text = _RE_DECORATIVE_RULE.sub("", text)
    text = _RE_MULTI_NEWLINE.sub("\n\n", text)

    lines = text.split("\n")
    deduped = [lines[0]] if lines else []
    for line in lines[1:]:
        if line != deduped[-1]:
            deduped.append(line)
    text = "\n".join(deduped)

    return text.strip()


# --- Integrity checks ---


def _write_atomic_utf8(destination: Path, text: str) -> None:
    part = destination.with_name(destination.name + ".part")
    try:
        part.write_text(text, encoding="utf-8")
        part.replace(destination)
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _check_magic_bytes(path: Path, ext: str) -> tuple[bool, str | None]:
    """Validate file header magic bytes match the expected Office/PDF extension."""
    try:
        with path.open("rb") as handle:
            head = handle.read(8)
    except OSError as exc:
        return False, f"could not read file ({type(exc).__name__})"
    if ext == ".pdf":
        if not head.startswith(b"%PDF"):
            return False, "file does not have a valid PDF signature"
        return True, None
    if ext in _OOXML_REQUIRED_MEMBER:
        if not any(head.startswith(magic) for magic in _ZIP_MAGICS):
            return False, f"file does not have a valid {ext} archive signature"
        return True, None
    if ext == ".xls":
        if not head.startswith(_OLE2_MAGIC):
            return False, "file does not have a valid legacy Excel (.xls) signature"
        return True, None
    return False, f"unsupported document extension {ext}"


def _validate_office_container(path: Path, ext: str) -> tuple[str | None, str | None]:
    """Verify container/PDF structure before MarkItDown runs.

    MarkItDown falls back to PlainTextConverter on invalid PDF/ZIP inputs and
    emits raw bytes or UTF-16 gibberish without raising an exception.
    Returns (reason, error) on failure or (None, None) when valid.
    """
    if ext in _OOXML_REQUIRED_MEMBER:
        required = _OOXML_REQUIRED_MEMBER[ext]
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = set(zf.namelist())
                if required not in names:
                    return (
                        "corrupted_file",
                        f"file is not a valid {ext} document (missing {required})",
                    )
                zf.read(required)
        except (zipfile.BadZipFile, OSError, KeyError, RuntimeError):
            return "corrupted_file", f"file is corrupted or not a valid {ext} archive"
        return None, None

    if ext == ".pdf":
        try:
            from pdfminer.pdfdocument import PDFDocument, PDFPasswordIncorrect
            from pdfminer.pdfparser import PDFParser
        except ImportError:
            return None, None
        try:
            with path.open("rb") as handle:
                parser = PDFParser(handle)
                PDFDocument(parser)
        except PDFPasswordIncorrect:
            return (
                "password_protected",
                "PDF is password-protected or encrypted and cannot be read",
            )
        except Exception:
            return "corrupted_file", "PDF is corrupted or could not be parsed"
        return None, None

    return None, None


def _classify_conversion_exception(exc: BaseException, ext: str) -> tuple[str, str]:
    detail = str(exc).lower()
    if (
        "password" in detail
        or "encrypt" in detail
        or "filenotdecrypted" in detail
        or "pdfpasswordincorrect" in detail
    ):
        return (
            "password_protected",
            f"{ext} file is password-protected or encrypted and cannot be read",
        )
    if (
        "compdocerror" in detail
        or "xlrderror" in detail
        or "badzipfile" in detail
        or "syntaxerror" in detail
        or "corrupt" in detail
    ):
        return "corrupted_file", f"{ext} file is corrupted or could not be parsed"
    return "conversion_failed", f"could not convert {ext} file ({type(exc).__name__})"


# --- Text & Office processors ---


def _process_text_file(path: Path, size: int) -> DocumentResult:
    if size > MAX_DOCUMENT_BYTES:
        return _failed(
            "text",
            "file_too_large",
            f"document exceeds the {MAX_DOCUMENT_BYTES // (1024 * 1024)} MB limit",
        )
    if size == 0:
        return _failed("text", "empty_file", "document is empty")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return _failed("text", "read_error", f"could not read document ({type(exc).__name__})")
    if b"\x00" in raw:
        return _failed(
            "text",
            "binary_content",
            "file contains binary null bytes and is not valid plain text",
        )
    try:
        text = raw.decode("utf-8")
        if not text.strip():
            return _failed("text", "empty_file", "document contains only whitespace")
        return DocumentResult(
            category="text",
            status="passthrough",
            readable_path=str(path),
            conversion="passthrough",
            char_count=len(text),
        )
    except UnicodeDecodeError:
        pass

    try:
        text = raw.decode("cp1252")
    except UnicodeDecodeError:
        return _failed(
            "text",
            "encoding_error",
            "document encoding is neither valid UTF-8 nor Windows-1252",
        )
    if not text.strip():
        return _failed("text", "empty_file", "document contains only whitespace")
    converted_path = path.with_name(f"{path.stem}.converted.md")
    try:
        _write_atomic_utf8(converted_path, text)
    except OSError as exc:
        return _failed(
            "text",
            "write_error",
            f"could not save transcoded document ({type(exc).__name__})",
        )
    return DocumentResult(
        category="text",
        status="ok",
        readable_path=str(converted_path),
        conversion="ok",
        char_count=len(text),
    )


def _child_env() -> dict[str, str]:
    """Build a minimal environment without worker secrets for untrusted file conversion."""
    env: dict[str, str] = {"PYTHONDONTWRITEBYTECODE": "1"}
    for key in _ALLOWED_CHILD_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    worker_parent = str(Path(__file__).resolve().parent.parent)
    existing_pp = os.environ.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{worker_parent}{os.pathsep}{existing_pp}" if existing_pp else worker_parent
    )
    return env


def _convert_office_in_current_process(path: Path, ext: str) -> dict[str, Any]:
    """Run integrity check, MarkItDown conversion, and Markdown sanitization."""
    reason, error = _validate_office_container(path, ext)
    if reason is not None:
        return {"ok": False, "reason": reason, "error": error}

    try:
        from markitdown import MarkItDown

        converter = MarkItDown(enable_plugins=False)
        result = converter.convert(str(path))
        raw_markdown = result.text_content or ""
    except Exception as exc:  # noqa: BLE001 - report structured conversion error
        reason, error = _classify_conversion_exception(exc, ext)
        return {"ok": False, "reason": reason, "error": error}

    cleaned = sanitize_markdown(raw_markdown)
    if not cleaned:
        return {
            "ok": False,
            "reason": "empty_output",
            "error": (
                f"no readable text was extracted from {ext}; "
                "the file may be scanned/image-only or empty"
            ),
        }
    return {"ok": True, "markdown": cleaned, "char_count": len(cleaned)}


def _process_office_file(
    path: Path,
    size: int,
    ext: str,
    *,
    timeout_seconds: float = DEFAULT_CONVERT_TIMEOUT_SECONDS,
) -> DocumentResult:
    if size > MAX_DOCUMENT_BYTES:
        return _failed(
            "office",
            "file_too_large",
            f"document exceeds the {MAX_DOCUMENT_BYTES // (1024 * 1024)} MB limit",
        )
    if size == 0:
        return _failed("office", "empty_file", "document is empty")

    ok_magic, magic_error = _check_magic_bytes(path, ext)
    if not ok_magic:
        return _failed("office", "corrupted_file", magic_error or "invalid file signature")

    timeout = max(1.0, float(timeout_seconds))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "worker.documents", "--convert", str(path), ext],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_child_env(),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _failed(
            "office",
            "timeout",
            f"document conversion timed out after {timeout:g}s",
        )
    except OSError as exc:
        return _failed(
            "office",
            "conversion_failed",
            f"could not start document converter ({type(exc).__name__})",
        )

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return _failed(
            "office",
            "conversion_failed",
            f"document converter exited with no output (code {proc.returncode})",
        )
    # Parse only the final JSON line in case a dependency printed a warning to stdout.
    json_line = raw_out.splitlines()[-1]
    try:
        payload = json.loads(json_line)
    except ValueError:
        return _failed(
            "office",
            "conversion_failed",
            "document converter returned invalid JSON output",
        )
    if not isinstance(payload, dict):
        return _failed("office", "conversion_failed", "document converter returned invalid payload")
    if not payload.get("ok"):
        reason = str(payload.get("reason") or "conversion_failed")
        error = str(payload.get("error") or f"could not convert {ext} file")
        return _failed("office", reason, error)

    markdown = payload.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        return _failed(
            "office",
            "empty_output",
            f"no readable text was extracted from {ext}; the file may be scanned/image-only or empty",
        )

    converted_path = path.with_name(f"{path.stem}.converted.md")
    try:
        _write_atomic_utf8(converted_path, markdown)
    except OSError as exc:
        return _failed(
            "office",
            "write_error",
            f"could not save converted markdown ({type(exc).__name__})",
        )
    return DocumentResult(
        category="office",
        status="ok",
        readable_path=str(converted_path),
        conversion="ok",
        char_count=len(markdown),
    )


def process_document(
    path: Path,
    *,
    original_name: str | None = None,
    mime_type: str | None = None,
    declared_category: str | None = None,
    declared_extension: str | None = None,
    size_bytes: int | None = None,
    timeout_seconds: float = DEFAULT_CONVERT_TIMEOUT_SECONDS,
) -> DocumentResult:
    """Validate and (for Office/PDF or cp1252 text) convert a downloaded document."""
    category = classify_document(
        file_name=original_name,
        file_path=str(path),
        mime_type=mime_type,
        declared_category=declared_category,
        declared_extension=declared_extension,
    )
    ext = resolve_extension(
        file_name=original_name,
        file_path=str(path),
        mime_type=mime_type,
        declared_extension=declared_extension,
    )

    if category == "image":
        return DocumentResult(
            category="image",
            status="passthrough",
            readable_path=str(path),
            conversion="passthrough",
        )

    if category == "unsupported":
        if ext in LEGACY_UNSUPPORTED_EXTENSIONS:
            return _failed(
                "unsupported",
                "unsupported_legacy_doc",
                "legacy .doc (Word 97-2003) files are not supported yet; please convert to .docx or .pdf",
            )
        label = ext or (mime_type or "unknown type")
        return _failed(
            "unsupported",
            "unsupported_type",
            f"unsupported document type ({label})",
        )

    if size_bytes is None:
        try:
            size_bytes = path.stat().st_size
        except OSError as exc:
            return _failed(
                category,
                "read_error",
                f"could not inspect document ({type(exc).__name__})",
            )

    if category == "text":
        return _process_text_file(path, size_bytes)

    assert ext is not None
    return _process_office_file(path, size_bytes, ext, timeout_seconds=timeout_seconds)


def _main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[1] != "--convert":
        sys.stderr.write("usage: python -m worker.documents --convert <path> <ext>\n")
        return 2
    target = Path(argv[2])
    ext = normalize_extension(argv[3]) or target.suffix.lower()
    result = _convert_office_in_current_process(target, ext)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))

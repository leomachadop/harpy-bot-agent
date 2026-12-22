"""Tests for embedded document classification, sanitization, validation, and conversion."""

from __future__ import annotations

import io
import json
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest
from pptx import Presentation

from worker import documents
from worker.documents import (
    MAX_DOCUMENT_BYTES,
    _child_env,
    classify_document,
    normalize_extension,
    process_document,
    sanitize_markdown,
    sanitize_original_name,
)


# --- Synthetic real-format file builders ---


def make_minimal_pdf(text: str | None) -> bytes:
    """Build a valid minimal single-page PDF (blank when text is None)."""
    if text is not None:
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    else:
        stream = b""
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def make_encrypted_pdf() -> bytes:
    """Build a minimal PDF with a Standard /Encrypt dictionary rejecting empty password."""
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
        b"3 0 obj\n<< /Filter /Standard /V 2 /R 3 /Length 128 /O <"
        + b"00" * 32
        + b"> /U <"
        + b"00" * 32
        + b"> /P -4 >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n"
        b"0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R /Encrypt 3 0 R /ID [<"
        + b"01" * 16
        + b"> <"
        + b"01" * 16
        + b">] >>\n"
        b"startxref\n250\n%%EOF\n"
    )


def make_minimal_docx(paragraphs: list[str]) -> bytes:
    """Build a valid minimal OOXML .docx archive containing the given paragraphs."""
    body_xml = "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body>{body_xml}</w:body></w:document>",
        )
    return buf.getvalue()


def make_minimal_xlsx(rows: list[list[object]], *, sheet_name: str = "Data") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_minimal_pptx(title: str, body: str) -> bytes:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = title
    slide.placeholders[1].text = body
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def make_minimal_biff8_xls(sheet_name: str, label: str, number: float) -> bytes:
    """Build a minimal valid OLE2/CFB BIFF8 .xls workbook readable by xlrd/MarkItDown."""
    def rec(rec_id: int, data: bytes) -> bytes:
        return struct.pack("<HH", rec_id, len(data)) + data

    s_bytes = label.encode("latin-1")
    label_data = struct.pack("<HHHHB", 0, 0, 0, len(s_bytes), 0) + s_bytes
    sh_bytes = sheet_name.encode("latin-1")
    wb_head = (
        rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0x0DBB, 0x07CC, 0, 0x0206))
        + rec(0x0042, struct.pack("<H", 1252))
        + rec(0x0022, struct.pack("<H", 0))
    )
    boundsheet_size = 4 + 2 + 1 + 1 + len(sh_bytes)
    sheet_offset = len(wb_head) + 4 + boundsheet_size + 4
    boundsheet = struct.pack("<IHBB", sheet_offset, 0, len(sh_bytes), 0) + sh_bytes
    wb_mid = rec(0x0085, boundsheet) + rec(0x000A, b"")
    ws = (
        rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0x0DBB, 0x07CC, 0, 0x0206))
        + rec(0x0200, struct.pack("<IIHH", 0, 2, 0, 1))
        + rec(0x0204, label_data)
        + rec(0x0203, struct.pack("<HHHd", 1, 0, 0, number))
        + rec(0x000A, b"")
    )
    stream = wb_head + wb_mid + ws

    sec_size = 512
    n_stream_secs = (len(stream) + sec_size - 1) // sec_size
    stream_padded = stream.ljust(n_stream_secs * sec_size, b"\x00")
    dir_sec, fat_sec, first_data = 0, 1, 2
    end_of_chain, free_sect, fat_sect = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD

    fat = [free_sect] * 128
    fat[dir_sec] = end_of_chain
    fat[fat_sec] = fat_sect
    for i in range(n_stream_secs):
        fat[first_data + i] = (first_data + i + 1) if i + 1 < n_stream_secs else end_of_chain
    fat_bytes = struct.pack("<128I", *fat)

    def dir_entry(name: str, entry_type: int, child: int, start_sec: int, size: int) -> bytes:
        raw_name = (name + "\x00").encode("utf-16le")
        buf = bytearray(128)
        buf[: len(raw_name)] = raw_name
        struct.pack_into("<H", buf, 64, len(raw_name))
        buf[66] = entry_type
        buf[67] = 1
        struct.pack_into("<III", buf, 68, 0xFFFFFFFF, 0xFFFFFFFF, child)
        struct.pack_into("<II", buf, 116, start_sec, size)
        return bytes(buf)

    dir_bytes = (
        dir_entry("Root Entry", 5, 1, end_of_chain, 0)
        + dir_entry("Workbook", 2, 0xFFFFFFFF, first_data, len(stream))
        + b"\x00" * 256
    )
    header = bytearray(512)
    header[:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<HHHHH", header, 24, 0x003E, 0x0003, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIII", header, 44, 1, dir_sec, 0, 0, end_of_chain, 0, end_of_chain)
    difat = [fat_sec] + [free_sect] * 108
    struct.pack_into("<109I", header, 76, *difat)
    return bytes(header) + dir_bytes + fat_bytes + stream_padded


# --- Classification & metadata helpers ---


@pytest.mark.parametrize(
    ("file_name", "mime_type", "declared_category", "expected"),
    [
        ("notes.md", "application/octet-stream", None, "text"),
        ("NOTES.MARKDOWN", None, None, "text"),
        ("readme.txt", "text/plain", None, "text"),
        ("report.csv", "text/csv", None, "text"),
        ("data.json", "application/json", None, "text"),
        ("doc.pdf", "application/pdf", None, "office"),
        ("spec.docx", "application/octet-stream", None, "office"),
        ("sheet.xlsx", None, None, "office"),
        ("legacy.xls", "application/vnd.ms-excel", None, "office"),
        ("deck.pptx", None, None, "office"),
        ("photo.JPG", "image/jpeg", None, "image"),
        ("shot.png", None, None, "image"),
        ("old.doc", "application/msword", "office", "unsupported"),
        ("archive.zip", "application/zip", "office", "unsupported"),
        ("run.exe", "application/octet-stream", "text", "unsupported"),
        (None, "application/pdf", None, "office"),
        (None, "text/markdown", None, "text"),
        (None, "text/plain; charset=utf-8", None, "text"),
        (None, "image/webp", None, "image"),
        (None, None, "office", "office"),
        (None, None, None, "unsupported"),
    ],
)
def test_classify_document(file_name, mime_type, declared_category, expected):
    assert (
        classify_document(
            file_name=file_name,
            mime_type=mime_type,
            declared_category=declared_category,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PDF", ".pdf"),
        (" .Xlsx ", ".xlsx"),
        ("md", ".md"),
        ("", None),
        ("bad/ext", None),
        ("toolongextensionname", None),
        (None, None),
    ],
)
def test_normalize_extension(raw, expected):
    assert normalize_extension(raw) == expected


def test_sanitize_original_name_strips_control_chars_and_pipes():
    assert sanitize_original_name("report\nfake|line\r\t.pdf") == "report fake line .pdf"
    assert sanitize_original_name("   \n\t  ") is None
    long_name = "a" * 250 + ".pdf"
    cleaned = sanitize_original_name(long_name)
    assert cleaned is not None and len(cleaned) <= 183


# --- sanitize_markdown ---


def test_sanitize_markdown_empty_and_control_chars():
    assert sanitize_markdown("") == ""
    assert sanitize_markdown("hello\x00world\x07\r\nline2   \n\t  \n\n\nline3") == "helloworld\nline2\n\nline3"


def test_sanitize_markdown_strips_nan_unnamed_empty_rows_and_orphan_separators():
    raw = "\n".join(
        [
            "| --- | --- | --- |",
            "| Name | Unnamed: 1 | Value |",
            "| --- | --- | --- |",
            "| Alice | NaN | 100 |",
            "| NaN | Unnamed: 2 |   |",
            "| Bob | ok | 200 |",
        ]
    )
    cleaned = sanitize_markdown(raw)
    assert "NaN" not in cleaned
    assert "Unnamed:" not in cleaned
    assert "| Alice | | 100 |" in cleaned
    assert "| Bob | ok | 200 |" in cleaned
    assert not cleaned.startswith("| ---")


def test_sanitize_markdown_flattens_sparse_table_and_preserves_dense_table():
    sparse = "\n".join(
        [
            "| Field |  |  | Value |",
            "| --- | --- | --- | --- |",
            "| Invoice |  |  | INV-42 |",
            "| Notes |  |  |  |",
            "| A | B | C |  |",
            "| Empty |  |  |  |",
        ]
    )
    flat = sanitize_markdown(sparse)
    assert "**Field:** Value" in flat
    assert "**Invoice:** INV-42" in flat
    assert "Notes" in flat
    assert "**A:** B | C" in flat

    dense = "\n".join(
        [
            "| Item | Qty | Price |",
            "| --- | --- | --- |",
            "| Apple | 2 | 5.00 |",
            "| Pear | 3 | 7.50 |",
        ]
    )
    preserved = sanitize_markdown(dense)
    assert "| Item | Qty | Price |" in preserved
    assert "| Apple | 2 | 5.00 |" in preserved


def test_sanitize_markdown_removes_decorative_rules_and_dedupes_lines():
    raw = "Title\n----\n====\n****\nRepeat\nRepeat\n\n\n\nEnd"
    assert sanitize_markdown(raw) == "Title\n\nRepeat\n\nEnd"


# --- Text pass-through & validation ---


@pytest.mark.parametrize("ext", [".md", ".markdown", ".txt", ".csv", ".json"])
def test_text_passthrough_preserves_original_utf8_file(tmp_path: Path, ext: str):
    path = tmp_path / f"sample{ext}"
    path.write_text("Hello café\n", encoding="utf-8")

    result = process_document(path, original_name=f"sample{ext}", mime_type="application/octet-stream")

    assert result.category == "text"
    assert result.status == "passthrough"
    assert result.conversion == "passthrough"
    assert result.readable_path == str(path)
    assert result.char_count is not None and result.char_count > 0
    assert not list(tmp_path.glob("*.converted.md"))


def test_text_cp1252_is_transcoded_to_utf8_converted_md(tmp_path: Path):
    path = tmp_path / "relatorio.txt"
    text = "Relatório financeiro — ação R$ 150,00"
    path.write_bytes(text.encode("cp1252"))

    result = process_document(path, original_name="relatorio.txt")

    assert result.status == "ok"
    assert result.conversion == "ok"
    assert result.readable_path is not None
    converted = Path(result.readable_path)
    assert converted.name == "relatorio.converted.md"
    assert converted.read_text(encoding="utf-8") == text


def test_text_rejects_empty_whitespace_binary_and_oversized(tmp_path: Path):
    empty = tmp_path / "empty.md"
    empty.write_bytes(b"")
    r_empty = process_document(empty, original_name="empty.md")
    assert r_empty.status == "failed" and r_empty.reason == "empty_file"

    ws = tmp_path / "ws.txt"
    ws.write_text("   \n\t  ", encoding="utf-8")
    r_ws = process_document(ws, original_name="ws.txt")
    assert r_ws.status == "failed" and r_ws.reason == "empty_file"

    binary = tmp_path / "fake.md"
    binary.write_bytes(b"hello\x00world")
    r_bin = process_document(binary, original_name="fake.md")
    assert r_bin.status == "failed" and r_bin.reason == "binary_content"

    big = tmp_path / "big.md"
    big.write_text("small", encoding="utf-8")
    r_big = process_document(big, original_name="big.md", size_bytes=MAX_DOCUMENT_BYTES + 1)
    assert r_big.status == "failed" and r_big.reason == "file_too_large"


def test_text_rejects_undecodable_bytes(tmp_path: Path):
    # 0x81 is unassigned in cp1252 and invalid as standalone UTF-8.
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"abc\x81def")
    result = process_document(bad, original_name="bad.txt")
    assert result.status == "failed"
    assert result.reason == "encoding_error"


# --- Real Office & PDF conversion via embedded subprocess ---


def test_real_pdf_converts_to_cleaned_markdown(tmp_path: Path):
    pdf = tmp_path / "statement.pdf"
    pdf.write_bytes(make_minimal_pdf("Harpy Embedded PDF 123"))

    result = process_document(pdf, original_name="statement.pdf", mime_type="application/pdf")

    assert result.category == "office"
    assert result.status == "ok"
    assert result.conversion == "ok"
    assert result.readable_path is not None
    converted = Path(result.readable_path)
    assert converted.name == "statement.converted.md"
    assert "Harpy Embedded PDF 123" in converted.read_text(encoding="utf-8")


def test_blank_scanned_pdf_reports_empty_output(tmp_path: Path):
    pdf = tmp_path / "scanned.pdf"
    pdf.write_bytes(make_minimal_pdf(None))

    result = process_document(pdf, original_name="scanned.pdf")

    assert result.status == "failed"
    assert result.reason == "empty_output"
    assert result.conversion == "failed:empty_output"
    assert "scanned" in (result.error or "").lower()


def test_password_protected_pdf_reports_password_protected(tmp_path: Path):
    pdf = tmp_path / "locked.pdf"
    pdf.write_bytes(make_encrypted_pdf())

    result = process_document(pdf, original_name="locked.pdf")

    assert result.status == "failed"
    assert result.reason == "password_protected"
    assert "password" in (result.error or "").lower()


@pytest.mark.parametrize(
    "content",
    [
        b"not a pdf at all",
        b"%PDF-1.4\nnot really a valid pdf structure!!!",
    ],
)
def test_corrupted_pdf_is_rejected_without_plaintext_fallback(tmp_path: Path, content: bytes):
    pdf = tmp_path / "corrupt.pdf"
    pdf.write_bytes(content)

    result = process_document(pdf, original_name="corrupt.pdf")

    assert result.status == "failed"
    assert result.reason == "corrupted_file"
    assert not list(tmp_path.glob("*.converted.md"))


def test_real_docx_converts_to_markdown(tmp_path: Path):
    docx = tmp_path / "notes.docx"
    docx.write_bytes(make_minimal_docx(["First Harpy Paragraph", "Second Harpy Paragraph"]))

    result = process_document(docx, original_name="notes.docx")

    assert result.category == "office"
    assert result.status == "ok"
    assert result.readable_path is not None
    content = Path(result.readable_path).read_text(encoding="utf-8")
    assert "First Harpy Paragraph" in content
    assert "Second Harpy Paragraph" in content


@pytest.mark.parametrize(
    "content",
    [
        b"plain bytes pretending to be docx",
        b"PK\x03\x04not a real zip archive",
    ],
)
def test_corrupted_docx_is_rejected_without_gibberish(tmp_path: Path, content: bytes):
    docx = tmp_path / "bad.docx"
    docx.write_bytes(content)

    result = process_document(docx, original_name="bad.docx")

    assert result.status == "failed"
    assert result.reason == "corrupted_file"


def test_zip_missing_word_document_xml_rejected_as_docx(tmp_path: Path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "not a docx")
    docx = tmp_path / "wrong.docx"
    docx.write_bytes(buf.getvalue())

    result = process_document(docx, original_name="wrong.docx")
    assert result.status == "failed"
    assert result.reason == "corrupted_file"


def test_real_xlsx_converts_and_sanitizes_nan_and_unnamed(tmp_path: Path):
    xlsx = tmp_path / "budget.xlsx"
    xlsx.write_bytes(
        make_minimal_xlsx(
            [
                ["Category", None, "Amount"],
                ["Health", None, 450.5],
                ["Car", "fixed", 1259.96],
            ],
            sheet_name="Expenses",
        )
    )

    result = process_document(xlsx, original_name="budget.xlsx")

    assert result.status == "ok"
    assert result.readable_path is not None
    content = Path(result.readable_path).read_text(encoding="utf-8")
    assert "Expenses" in content
    assert "Health" in content
    assert "1259.96" in content
    assert "NaN" not in content
    assert "Unnamed:" not in content


def test_real_xlsx_sparse_form_flattens_rows(tmp_path: Path):
    xlsx = tmp_path / "form.xlsx"
    xlsx.write_bytes(
        make_minimal_xlsx(
            [
                ["Field", None, None, None, "Value"],
                ["Owner", None, None, None, "Leo"],
                ["Month", None, None, None, "Dec 2026"],
                [None, None, None, None, None],
            ]
        )
    )

    result = process_document(xlsx, original_name="form.xlsx")
    assert result.status == "ok"
    assert result.readable_path is not None
    content = Path(result.readable_path).read_text(encoding="utf-8")
    assert "**Owner:** Leo" in content
    assert "**Month:** Dec 2026" in content


def test_corrupted_xlsx_and_pptx_rejected(tmp_path: Path):
    for ext in (".xlsx", ".pptx"):
        f = tmp_path / f"bad{ext}"
        f.write_bytes(b"PK\x03\x04garbage")
        result = process_document(f, original_name=f"bad{ext}")
        assert result.status == "failed" and result.reason == "corrupted_file"


def test_real_xls_converts_to_markdown(tmp_path: Path):
    xls = tmp_path / "legacy.xls"
    xls.write_bytes(make_minimal_biff8_xls("Sheet1", "Harpy Legacy XLS", 98.75))

    result = process_document(xls, original_name="legacy.xls")

    assert result.status == "ok", result
    assert result.readable_path is not None
    content = Path(result.readable_path).read_text(encoding="utf-8")
    assert "Harpy Legacy XLS" in content
    assert "98.75" in content


def test_corrupted_xls_rejected(tmp_path: Path):
    bad_sig = tmp_path / "notsig.xls"
    bad_sig.write_bytes(b"not an ole file")
    r1 = process_document(bad_sig, original_name="notsig.xls")
    assert r1.status == "failed" and r1.reason == "corrupted_file"

    bad_ole = tmp_path / "badole.xls"
    bad_ole.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"garbage" * 20)
    r2 = process_document(bad_ole, original_name="badole.xls")
    assert r2.status == "failed" and r2.reason == "corrupted_file"


def test_real_pptx_converts_to_markdown(tmp_path: Path):
    pptx = tmp_path / "slides.pptx"
    pptx.write_bytes(make_minimal_pptx("Quarterly Summary", "Revenue grew 12%"))

    result = process_document(pptx, original_name="slides.pptx")

    assert result.status == "ok"
    assert result.readable_path is not None
    content = Path(result.readable_path).read_text(encoding="utf-8")
    assert "Quarterly Summary" in content
    assert "Revenue grew 12%" in content


def test_unsupported_legacy_doc_and_zip(tmp_path: Path):
    legacy = tmp_path / "old.doc"
    legacy.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"x" * 16)
    r_doc = process_document(legacy, original_name="old.doc")
    assert r_doc.status == "failed"
    assert r_doc.reason == "unsupported_legacy_doc"
    assert ".docx" in (r_doc.error or "")

    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"PK\x03\x04abc")
    r_zip = process_document(archive, original_name="bundle.zip")
    assert r_zip.status == "failed"
    assert r_zip.reason == "unsupported_type"


def test_office_oversized_and_empty_fail_before_subprocess(tmp_path: Path):
    pdf = tmp_path / "huge.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    with patch.object(documents.subprocess, "run") as mock_run:
        r_big = process_document(pdf, original_name="huge.pdf", size_bytes=MAX_DOCUMENT_BYTES + 1)
        r_empty = process_document(pdf, original_name="huge.pdf", size_bytes=0)
    assert mock_run.call_count == 0
    assert r_big.status == "failed" and r_big.reason == "file_too_large"
    assert r_empty.status == "failed" and r_empty.reason == "empty_file"


def test_office_timeout_and_bad_subprocess_output(tmp_path: Path):
    pdf = tmp_path / "slow.pdf"
    pdf.write_bytes(make_minimal_pdf("hello"))

    with patch.object(
        documents.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="x", timeout=2.0)
    ):
        r_timeout = process_document(pdf, original_name="slow.pdf", timeout_seconds=2.0)
    assert r_timeout.status == "failed" and r_timeout.reason == "timeout"

    fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="not-json", stderr="")
    with patch.object(documents.subprocess, "run", return_value=fake_proc):
        r_bad = process_document(pdf, original_name="slow.pdf")
    assert r_bad.status == "failed" and r_bad.reason == "conversion_failed"

    empty_proc = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom")
    with patch.object(documents.subprocess, "run", return_value=empty_proc):
        r_empty = process_document(pdf, original_name="slow.pdf")
    assert r_empty.status == "failed" and r_empty.reason == "conversion_failed"


def test_child_env_strips_worker_secrets(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "super-secret-aws")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "super-secret-tg")
    monkeypatch.setenv("HERMES_ADMIN_API_KEY", "super-secret-hermes")
    monkeypatch.setenv("LANG", "C.UTF-8")
    env = _child_env()
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "TELEGRAM_BOT_TOKEN" not in env
    assert "HERMES_ADMIN_API_KEY" not in env
    assert env["LANG"] == "C.UTF-8"
    assert "PYTHONPATH" in env


def test_documents_module_cli_returns_json(tmp_path: Path):
    pdf = tmp_path / "cli.pdf"
    pdf.write_bytes(make_minimal_pdf("CLI conversion works"))
    proc = subprocess.run(
        [sys.executable, "-m", "worker.documents", "--convert", str(pdf), ".pdf"],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert "CLI conversion works" in payload["markdown"]


def test_documents_module_cli_usage_error():
    proc = subprocess.run(
        [sys.executable, "-m", "worker.documents"],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=15,
        check=False,
    )
    assert proc.returncode == 2


def test_image_category_passthrough(tmp_path: Path):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    result = process_document(img, original_name="pic.png", mime_type="image/png")
    assert result.category == "image"
    assert result.status == "passthrough"
    assert result.readable_path == str(img)

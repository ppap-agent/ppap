"""Read-only P3 file checks. No model, rule matching or audit creation."""

from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import fitz
import olefile
import xlrd
from documents.excel.loader import ExcelLoader, ExcelLoadError, ExcelLoadOptions
from documents.input_formats import DOCUMENT_SUFFIXES, PHOTO_SUFFIXES, PICTURE_SUFFIXES, archive_filename
from documents.word.legacy import LegacyDocConversionError, convert_legacy_doc_to_docx
from docx import Document
from lxml.etree import XMLSyntaxError, iterparse
from product.files import MAX_UPLOAD_BYTES

_MAX_ARCHIVE_ENTRIES = 4096
_MAX_EXPANDED_BYTES = 128 * 1024 * 1024
_MAX_VISITS = 1_000_000
_MAX_TEXT_BYTES = 16 * 1024 * 1024


# Comparison kinds a picture may be handed in as. Tried on 2026-12-11 with the installed UAES checkers: every clause
# that looks at a drawing picture answers 待审核 and says what it could not read; none fails, none calls the drawing
# missing. A quality plan (E12) handed in as a picture makes the clauses that read it fail outright, and a deviation
# list (E11A) picture is passed over as if no list were there, so those stay documents.
_PICTURE_KINDS = frozenset({"图纸"})
_OFFICE_ZIP = {".xlsx", ".xlsm", ".docx"}
_ARCHIVE_REASON = "压缩包不能直接审核，请先解压，再分别上传原件。"
_ENCRYPTED_REASON = "文件已加密，请提供未加密的原件。"
_DAMAGED_REASON = "文件损坏或格式不符，请核对格式并重新导出原件。"


class _EncryptedFile(Exception):
    pass


class _CheckLimitError(Exception):
    """Checking stopped at a safety budget; file validity is still unknown."""


def _within(value: int, limit: int) -> None:
    if value > limit:
        raise _CheckLimitError


def _check_archive(content: bytes) -> None:
    with ZipFile(BytesIO(content)) as archive:
        entries = archive.infolist()
        _within(len(entries), _MAX_ARCHIVE_ENTRIES)
        _within(sum(entry.file_size for entry in entries), _MAX_EXPANDED_BYTES)
        if len({entry.filename for entry in entries}) != len(entries):
            raise ValueError("duplicate archive entry")
        if any(entry.flag_bits & 1 for entry in entries):
            raise _EncryptedFile
        expanded = 0
        for entry in entries:
            with archive.open(entry) as stream:
                while chunk := stream.read(64 * 1024):
                    expanded += len(chunk)
                    _within(expanded, _MAX_EXPANDED_BYTES)
        visits = text_bytes = 0
        for entry in entries:
            if not entry.filename.lower().endswith((".xml", ".rels")):
                continue
            with archive.open(entry) as stream:
                parser = iterparse(stream, events=("end",), resolve_entities=False, no_network=True)
                for _, element in parser:
                    visits += 1
                    _within(visits, _MAX_VISITS)
                    text_bytes += sum(len(value.encode("utf-8")) for value in (element.text or "", element.tail or "", *element.attrib.values()))
                    _within(text_bytes, _MAX_TEXT_BYTES)
                    element.clear()
                    while element.getprevious() is not None:
                        del element.getparent()[0]
                if parser.root.getroottree().docinfo.doctype:
                    raise ValueError("document type declarations are not supported")


def _excel_has_content(content: bytes, suffix: str) -> bool:
    if suffix == ".xls":
        # Bound the legacy loader's cell materialization before conversion.
        with xlrd.open_workbook(file_contents=content, formatting_info=True, on_demand=True) as source:
            _within(source.nsheets, 256)
            visits = 0
            for index in range(source.nsheets):
                sheet = source.sheet_by_index(index)
                visits += sheet.nrows * sheet.ncols
                _within(visits, _MAX_VISITS)
                source.unload_sheet(index)
    workbook = ExcelLoader.load_workbook(BytesIO(content), ExcelLoadOptions(read_only=True, data_only=False))
    has_content = False
    try:
        _within(len(workbook.worksheets), 256)
        declared_visits = actual_visits = 0
        for sheet in workbook.worksheets:
            declared_visits += (sheet.max_row or 0) * (sheet.max_column or 0)
            _within(declared_visits, _MAX_VISITS)
            if workbook.read_only:
                # Producer dimensions can be absent or smaller than actual cells.
                sheet.reset_dimensions()
            for row in sheet.iter_rows(values_only=True):
                actual_visits += len(row)
                _within(actual_visits, _MAX_VISITS)
                has_content |= any(value is not None and str(value).strip() for value in row)
    finally:
        workbook.close()
    return has_content


def validate_file(filename: str, content: bytes, *, scope: dict | None = None) -> dict:
    suffix = Path(filename).suffix.lower()
    if not content:
        return {"state": "invalid", "reasons": ["接收的文件为 0 字节，请检查原件后重新上传。"]}
    if archive_filename(filename) or content.startswith((b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c")) or (suffix in PHOTO_SUFFIXES and content.startswith((b"PK\x03\x04", b"PK\x05\x06"))):
        return {"state": "invalid", "reasons": [_ARCHIVE_REASON]}
    if scope == {"customer_preference": "UAES", "preset_key": "U13"}:
        from documents.photo_inputs import validate_photo_input

        return validate_photo_input(filename, content)
    # The task's caller declares what this file is (the store accepts no other use of this scope), so nothing has to
    # be read from it to find its type.
    declared = scope.get("declared_type") if isinstance(scope, dict) and set(scope) == {"declared_type"} else None
    if scope is not None and not (isinstance(declared, str) and declared):
        return {"state": "error", "reasons": ["无法确认本次文件检查范围，请重新选择客户和文件用途"]}
    if suffix in PICTURE_SUFFIXES and declared in _PICTURE_KINDS:
        from documents.photo_inputs import validate_photo_input

        # The same bounded decoding as a sample photo; only whether the picture opens is taken from it.
        state = validate_photo_input(filename, content)["state"]
        reasons = {"valid": [], "invalid": [_DAMAGED_REASON]}.get(state, ["图片超出安全读取限制或暂时无法读取，尚未完成检查"])
        return {"state": state, "reasons": reasons}
    if suffix not in DOCUMENT_SUFFIXES:
        return {"state": "invalid", "reasons": ["非审核支持格式"]}
    try:
        if suffix == ".doc":
            # Keep the converter's 25 MiB input limit and fail-closed sandbox.
            content = convert_legacy_doc_to_docx(content, filename)
            suffix = ".docx"
        if suffix in _OFFICE_ZIP:
            if content.startswith(olefile.MAGIC):
                with olefile.OleFileIO(BytesIO(content)) as storage:
                    if storage.exists("EncryptedPackage") and storage.exists("EncryptionInfo"):
                        raise _EncryptedFile
            _check_archive(content)
        if suffix == ".docx":
            document = Document(BytesIO(content))
            has_content = any(node.text and node.text.strip() for node in document.element.body.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"))
        elif suffix == ".pdf":
            if len(content) > MAX_UPLOAD_BYTES:
                return {"state": "error", "reasons": [f"普通 PDF 大小为 {len(content):,} 字节，超过 {MAX_UPLOAD_BYTES // 1024**2} MiB 上限，请分卷后上传。"]}
            with fitz.open(stream=content, filetype="pdf") as document:
                if document.needs_pass or document.is_encrypted:
                    raise _EncryptedFile
                if not document.is_pdf or document.is_repaired or not document.page_count:
                    return {"state": "invalid", "reasons": [_DAMAGED_REASON]}
                if document.page_count > 1000:
                    return {"state": "error", "reasons": [f"普通 PDF 共 {document.page_count:,} 页，超过 1,000 页上限，请分卷后上传。"]}
                has_content = False
                text_bytes = 0
                for page in document:
                    text = page.get_text()
                    text_bytes += len(text.encode("utf-8"))
                    _within(text_bytes, _MAX_TEXT_BYTES)
                    has_content |= bool(text.strip())
                    if not text.strip() and page.get_image_info():
                        # Decode scans one at a time, never allocating a page-sized bitmap at source resolution.
                        scale = min(1.0, 768 / max(1, page.rect.width, page.rect.height))
                        preview = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY, alpha=False)
                        has_content |= not preview.is_unicolor
                if document.is_repaired:
                    return {"state": "invalid", "reasons": [_DAMAGED_REASON]}
            if not has_content:
                return {"state": "invalid", "reasons": ["PDF 页面为空白或没有可读取的文字和图像，请核对原件。"]}
        else:
            has_content = _excel_has_content(content, suffix)
    except _EncryptedFile:
        return {"state": "invalid", "reasons": [_ENCRYPTED_REASON]}
    except LegacyDocConversionError as exc:
        if exc.code == "input_too_large":
            return {"state": "error", "reasons": ["旧版 Word 文件超出安全转换限制，请另存为 DOCX 后再试"]}
        if exc.code == "invalid_legacy_doc":
            return {"state": "invalid", "reasons": [_DAMAGED_REASON]}
        return {"state": "error", "reasons": ["文件检查暂不可用，请稍后重试"]}
    except _CheckLimitError:
        return {"state": "error", "reasons": ["文件检查超出安全限制，暂时无法完成检查"]}
    except ExcelLoadError as exc:
        if isinstance(exc.__cause__ or exc.__context__, (MemoryError, OSError, RuntimeError)):
            return {"state": "error", "reasons": ["文件检查暂不可用，请稍后重试"]}
        return {"state": "invalid", "reasons": [_DAMAGED_REASON]}
    except XMLSyntaxError as exc:
        if any(error.type_name == "ERR_RESOURCE_LIMIT" for error in exc.error_log):
            return {"state": "error", "reasons": ["文件检查超出安全限制，暂时无法完成检查"]}
        return {"state": "invalid", "reasons": [_DAMAGED_REASON]}
    except fitz.FileDataError:
        return {"state": "invalid", "reasons": [_DAMAGED_REASON]}
    except xlrd.XLRDError as exc:
        return {"state": "invalid", "reasons": [_ENCRYPTED_REASON if "encrypted" in str(exc).casefold() else _DAMAGED_REASON]}
    except (BadZipFile, ValueError, KeyError):
        return {"state": "invalid", "reasons": [_DAMAGED_REASON]}
    except Exception:
        # Internal failures do not prove that the customer's file is invalid.
        return {"state": "error", "reasons": ["文件检查暂不可用，请稍后重试"]}
    return {"state": "valid", "reasons": []} if has_content else {"state": "invalid", "reasons": ["文件中没有可读取的内容"]}

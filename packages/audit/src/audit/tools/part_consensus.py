"""Part-number corroboration from native, explicitly labelled original fields."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import fitz
from documents.excel import load_excel_workbook
from documents.files.printed import printed_text
from docx import Document
from openpyxl.worksheet.worksheet import Worksheet

from audit.contracts import GroupContextInput
from audit.tools.compare import split_part_level

_TEXT_LABEL = r"客户零件号|零件号|Part\s+Number|Part\s+No\."
_EXCEL_LABEL = rf"零件号/最新更改水平|Part\s+No/零件号|零件号\s*Part\s+Number|零件编号|产品件号|物料编号|{_TEXT_LABEL}"
_NUMBERED_PART = r"[A-Za-z0-9][A-Za-z0-9._/-]*\d[A-Za-z0-9._/-]*|\d"
_PART_ATOM = re.compile(r"[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*")
_PLACEHOLDERS = {"n/a", "na", "none", "tbd"}
_EXCEL_FIELD = re.compile(rf"^(?P<label>{_EXCEL_LABEL})(?:\s*[:：]\s*|\s+|$)(?P<value>.*)$", re.I)
_WORD_LABEL = re.compile(rf"^(?:{_TEXT_LABEL})\s*[:：]?$", re.I)
_WORD_FIELD = re.compile(rf"^(?:{_TEXT_LABEL})(?:\s*[:：]\s*|\s+)(.+)$", re.I)
_PDF_FIELD = re.compile(rf"^\s*(?:{_TEXT_LABEL})\s*[:：]\s*({_NUMBERED_PART})\s*$", re.I)
_DETAIL_LABELS = frozenset(
    (
        "编号",
        "序号",
        "工序号",
        "工序编号",
        "零件/工序号",
        "工序名称",
        "工序名称/操作描述",
        "操作描述",
        "过程步骤",
        "特性名称",
        "产品特性",
        "过程特性",
        "特殊特性",
        "特性",
        "特性分类",
        "特性描述",
        "特性值",
        "特性类别",
        "规格/公差",
        "分类",
        "items/项目",
        "sc/特殊特性",
        "测量设备",
    )
)


def part_consensus_key(value: str, *, case_sensitive: bool = False) -> str:
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))
    return compact if case_sensitive else compact.casefold()


def _field_keys(value: object, *, case_sensitive: bool = False, with_level: bool = False) -> set[str]:
    text = unicodedata.normalize("NFKC", str(value)).strip() if value is not None else ""
    if not text or _WORD_LABEL.fullmatch(text):
        return set()
    if with_level and "/" in text:
        pair = split_part_level(text)
        if pair is None:
            return set()
        text = pair[0]
    keys = set()
    for group in re.split(r"[,;、|\r\n]+", text):
        raw_words = group.split()
        words = raw_words if case_sensitive else [word.casefold() for word in raw_words]
        written_parts = [word for word in words if re.fullmatch(r"[A-Za-z]+[._/-]?\d[A-Za-z0-9._/-]*", word)]
        if len(written_parts) > 1:
            keys.update(written_parts)
        else:
            key = part_consensus_key(group, case_sensitive=case_sensitive)
            if key.casefold() not in _PLACEHOLDERS and _PART_ATOM.fullmatch(key) and (len(words) == 1 or any(char.isdigit() for char in key)):
                keys.add(key)
    return keys


def worksheet_part_keys(sheet: Worksheet, *, case_sensitive: bool = False) -> set[str]:
    """Read a worksheet's header identity or the part column of a list without a header identity."""
    if sheet.sheet_state != "visible":
        return set()
    keys: set[str] = set()
    last_row = sheet.max_row
    for row in sheet.iter_rows():
        cells = [cell for cell in row if cell.data_type != "e" and cell.value is not None and str(cell.value).strip()]
        labels = {part_consensus_key(str(cell.value)) for cell in cells}
        fields = [(index, field) for index, cell in enumerate(cells) if (field := _EXCEL_FIELD.fullmatch(unicodedata.normalize("NFKC", str(cell.value)).strip()))]
        field_indices = {index for index, _ in fields}
        detail = len(labels & _DETAIL_LABELS) >= 2 or bool(labels & _DETAIL_LABELS and any(not field["value"] for _, field in fields))
        part_columns = []
        for index, field in fields:
            cell = cells[index]
            area = next((area for area in sheet.merged_cells.ranges if cell.coordinate in area), None)
            right_limit = (area.max_col if area else cell.column) + 9
            value = field["value"]
            with_level = "最新更改水平" in field["label"]
            if not value and detail:
                part_columns.append((cell.column, with_level))
                continue
            if not value and index + 1 < len(cells) and (index + 1) not in field_indices and cells[index + 1].column <= right_limit:
                value = str(cells[index + 1].value)
            if found := _field_keys(value, case_sensitive=case_sensitive, with_level=with_level):
                keys.update(found)
            elif not field["value"] and not (with_level and value):
                below = area.max_row + 1 if area else cell.row + 1
                if below <= last_row:
                    keys.update(_field_keys(sheet.cell(below, cell.column).value, case_sensitive=case_sensitive, with_level=with_level))
        if detail:
            if not keys:
                for column, with_level in part_columns:
                    for number in range(row[0].row + 1, last_row + 1):
                        value = sheet.cell(number, column).value
                        if value is not None and not _EXCEL_FIELD.fullmatch(unicodedata.normalize("NFKC", str(value)).strip()):
                            keys.update(_field_keys(value, case_sensitive=case_sensitive, with_level=with_level))
                        if len(keys) > 1:
                            return keys
            break
        if len(keys) > 1:
            break
    return keys


def _excel_keys(path: str, *, case_sensitive: bool) -> set[str]:
    workbook = load_excel_workbook(path)
    try:
        return {key for sheet in workbook.worksheets for key in worksheet_part_keys(sheet, case_sensitive=case_sensitive)}
    finally:
        workbook.close()


def _word_keys(path: str, *, case_sensitive: bool) -> set[str]:
    document = Document(path)
    values = [match[1] for paragraph in document.paragraphs if (match := _WORD_FIELD.fullmatch(paragraph.text.strip()))]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            values.extend(right for left, right in zip(cells, cells[1:]) if _WORD_LABEL.fullmatch(left))
    return {key for value in values for key in _field_keys(value, case_sensitive=case_sensitive)}


def _pdf_keys(path: str, *, case_sensitive: bool) -> set[str]:
    with fitz.open(path) as pdf:
        if pdf.needs_pass or not 1 <= pdf.page_count <= 40:
            return set()
        return {part_consensus_key(match[1], case_sensitive=case_sensitive) for page in pdf for line in printed_text(page).splitlines() if (match := _PDF_FIELD.fullmatch(line))}


@lru_cache(maxsize=1024)
def _native_part_key(path: str, mtime_ns: int, size: int, case_sensitive: bool = False) -> str | None:
    suffix = Path(path).suffix.lower()
    try:
        if suffix in {".xlsx", ".xlsm", ".xls"}:
            keys = _excel_keys(path, case_sensitive=case_sensitive)
        elif suffix == ".docx":
            keys = _word_keys(path, case_sensitive=case_sensitive)
        elif suffix == ".pdf":
            keys = _pdf_keys(path, case_sensitive=case_sensitive)
        else:
            return None
    except Exception:
        # An unsupported, corrupt, or inaccessible original cannot corroborate an identity.
        return None
    return next(iter(keys)) if len(keys) == 1 else None


def _part_key(file_url: str, *, case_sensitive: bool = False) -> str | None:
    try:
        path = Path(file_url).resolve()
        stat = path.stat()
    except (OSError, RuntimeError, ValueError):
        return None
    return _native_part_key(str(path), stat.st_mtime_ns, stat.st_size, case_sensitive)


def has_batch_part_consensus(
    batch: GroupContextInput | None,
    *,
    own_version: str,
    own_part: str,
    peer_version: str,
    peer_part: str,
    case_sensitive: bool = False,
) -> bool:
    own_key = part_consensus_key(own_part, case_sensitive=case_sensitive)
    peer_key = part_consensus_key(peer_part, case_sensitive=case_sensitive)
    if batch is None or not own_key or not peer_key or own_key == peer_key or len({own_version, peer_version, *batch.by_audit_id} - batch.unavailable_files.keys()) <= 2:
        return False

    support = {own_key: {own_version}, peer_key: {peer_version}}
    excluded = {own_version, peer_version, *batch.unavailable_files}
    for file_id, item in batch.by_audit_id.items():
        if file_id not in excluded and (key := _part_key(item.file_url, case_sensitive=case_sensitive)):
            support.setdefault(key, set()).add(file_id)
    own_count = len(support[own_key])
    return own_count >= 2 and all(len(files) < own_count for key, files in support.items() if key != own_key)

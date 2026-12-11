"""Read numbered annotations from one complete drawing, preserving the page cited for each inscription."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import fitz
from documents.ai import AIError
from documents.excel.visual import has_region_graphics, render_xlsx_pdf
from documents.files.text_rows import scanned_pages
from pydantic import BaseModel, ConfigDict, ValidationError

from audit.checker_lib.uaes.identity import drawing_parts
from audit.contracts import EvidenceSource
from audit.tools.audit_ir import Read, Unread
from audit.tools.read import evidence_source
from audit.tools.visual import VisualFactsUnavailable, transcribe


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Entry(_Strict):
    index: str
    requirement: str | None
    bbox: list[int]


class _Page(_Strict):
    part: str | None
    drawing_number: str | None
    name: str | None
    subject_bbox: list[int] | None
    drawing: bool | None
    fully_examined: bool | None
    entries: list[_Entry]


@dataclass(frozen=True)
class Drawing:
    part: str
    name: str
    entries: dict[str, Read[str] | Unread]
    subjects: tuple[EvidenceSource, ...]
    pages: tuple[EvidenceSource, ...]


_PROMPT = (
    "只抄录这张气泡工程图纸中明确写出的内容，不判审核结果。drawing表示确为带圈号或引出线定位的尺寸工程图；目录、索引表或引用不是原图。"
    "part只抄标题栏“零件号/物料编号”栏，drawing_number只抄标题栏“图号/DWG No.”栏，两栏各抄各的、不互相代填；标题栏没有该栏填null，有该栏但看不清填空字符串；"
    "首次用于、材料、所属图纸、参考图纸等其他栏和文件名都不抄。name只抄标题栏的零件名；subject_bbox圈住这些栏。每个气泡摘录其编号及本号对应的全部尺寸要求原文，含名义尺寸、上下公差、形位公差及基准。"
    "辨识不全或图中另有通用公差、单位、基准未能唯一归到该项时，requirement为null。不得计算、公差补全或改写。bbox圈编号和它指向的标注。"
    "坐标均为此页0–1000；只有整页清楚、全部图纸标注确实查完，才可写fully_examined=true。不要只看能读的标注。"
)


def _box(value):
    return value is not None and len(value) == 4 and 0 <= value[0] < value[2] <= 1000 and 0 <= value[1] < value[3] <= 1000


def numbered_drawing(path: Path, sheet: str | None, version: str, record, *, expected_digest: str | None = None) -> Drawing | None:
    """One model read per rendered page, at most four pages of one candidate; no offline substitute or truncated inventory."""
    if not sheet and (path.suffix.lower() != ".pdf" or scanned_pages(str(path))):
        return None
    content = path.read_bytes()
    digest = sha256(content).hexdigest()
    if expected_digest and expected_digest != digest:
        return None
    if sheet:
        if path.suffix.lower() not in {".xlsx", ".xlsm"} or not has_region_graphics(content, sheet_name=sheet, cell_range=None):
            return None
        try:
            content = render_xlsx_pdf(content, sheet_name=sheet, cell_range=None)
        except (RuntimeError, OSError, ValueError):
            return None
    with fitz.open(stream=content, filetype="pdf") as pages:
        if not 1 <= len(pages) <= 4:
            return None
        parts, names = set(), set()
        subjects, pages_read = [], []
        entries: dict[str, Read[str] | Unread] = {}
        entry_count = 0
        for page in pages:
            dpi = min(180, max(36, int(2400 * 72 / max(page.rect.width, page.rect.height))))
            image = page.get_pixmap(dpi=dpi).tobytes("png")
            try:
                facts = _Page.model_validate(transcribe([image], _PROMPT, _Page.model_json_schema(), name="numbered_drawing"))
            except (ValidationError, VisualFactsUnavailable):
                return None
            except AIError as exc:
                if exc.code == "invalid_output":
                    return None
                raise
            loc = {"kind": "workbook_render_region" if sheet else "pdf_region", "page": page.number + 1, "engine": "ocr_llm", "source_sha256": digest}
            if sheet:
                loc["sheet"] = sheet

            def witness(box, excerpt):
                if sheet:
                    at = {**loc, "bbox": box, "coordinate_system": "render_image_0_to_1000"}
                else:
                    if page.rotation:
                        return False
                    at = {**loc, "bbox": [v * side / 1000 for v, side in zip(box, [page.rect.width, page.rect.height] * 2, strict=True)], "coordinate_system": "pdf_points_unrotated"}
                record(at, excerpt, version, visual=True)
                return evidence_source(version, at, excerpt, visual=True)

            if facts.drawing is not True or facts.fully_examined is not True:
                return None
            # Never borrow one page's identity for a second, unidentified part. Without a part field the title
            # block's 图号 states the part number (identity.drawing_parts); a printed part field is never replaced.
            own = drawing_parts([facts.part], [facts.drawing_number], part_field=facts.part is not None)
            written = f"零件号：{facts.part}" if facts.part is not None else f"图号：{facts.drawing_number}（标题栏没有零件号栏）"
            if len(own) != 1 or not facts.name or not _box(facts.subject_bbox) or not (subject := witness(facts.subject_bbox, f"{written}；零件名称：{facts.name}")):
                return None
            subjects.append(subject)
            parts.add(own.pop())
            names.add(facts.name.strip())
            entry_count += len(facts.entries)
            for entry in facts.entries:
                index = entry.index.strip()
                if not _box(entry.bbox) or not index or not (source := witness(entry.bbox, f"{entry.index}：{entry.requirement or '不清'}")):
                    return None
                entries[index] = Read(entry.requirement, source, inline_label=index) if entry.requirement else Unread("气泡标注的尺寸要求未能完整读出", source)
            if not (page_read := witness([0, 0, 1000, 1000], f"已读完整图页；有{len(facts.entries)}个编号")):
                return None
            pages_read.append(page_read)
        if len(parts) != 1 or len(names) != 1 or not entries or len(entries) != entry_count:
            return None
        return Drawing(parts.pop(), names.pop(), entries, tuple(subjects), tuple(pages_read))

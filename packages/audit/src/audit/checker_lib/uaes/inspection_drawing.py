"""Read numbered annotations from one complete drawing, preserving the page cited for each inscription."""

from __future__ import annotations

from dataclasses import dataclass

import fitz
from documents.excel.visual import has_region_graphics, render_xlsx_pdf
from documents.original import Original

from audit.checker_lib.uaes.identity import drawing_parts
from audit.contracts import EvidenceSource
from audit.models import ExcelSheet, ModelObservation, PdfPage
from audit.tools.audit_ir import Read, Unread
from audit.tools.read import evidence_source
from audit.tools.visual import transcribe, visual_frame


class _Entry(ModelObservation):
    index: str
    cavity: str | None
    requirement: str | None
    geometry: str | None
    datum: str | None
    bbox: list[int]


class _Page(ModelObservation):
    part: str | None
    drawing_number: str | None
    name: str | None
    subject_bbox: list[int] | None
    drawing: bool | None
    fully_examined: bool | None
    entries: list[_Entry]


class _RevisionPage(_Page):
    drawing_revision: str | None


@dataclass(frozen=True)
class DrawingMark:
    source: EvidenceSource
    requirement: Read[str] | Unread
    geometry: str | None
    datum: str | None


@dataclass(frozen=True)
class Drawing:
    part: str
    name: str
    entries: dict[str, dict[str | None, DrawingMark]]
    subjects: tuple[EvidenceSource, ...]
    pages: tuple[EvidenceSource, ...]
    revisions: tuple[str, ...]


_PROMPT = (
    "只抄录这张气泡工程图纸中明确写出的内容，不判审核结果。drawing表示确为带圈号或引出线定位的尺寸工程图；目录、索引表或引用不是原图。"
    "part只抄标题栏“零件号/物料编号”栏，drawing_number只抄标题栏“图号/DWG No.”栏，两栏各抄各的、不互相代填；标题栏没有该栏填null，有该栏但看不清填空字符串；"
    "首次用于、材料、所属图纸、参考图纸等其他栏和文件名都不抄。name只抄标题栏的零件名；subject_bbox圈住这些栏。"
    "逐个抄录气泡编号index及其尺寸要求。若同号分穴标注，每穴单列一条，cavity只抄明示的穴号，不从排列推断。"
    "requirement照录名义尺寸、上下公差与单位。geometry照录形位公差符号和公差值，datum照录对应基准，保留顺序和分隔符。"
    "cavity、geometry、datum没有相应标注填null，有标注但不清或归属不明填空字符串。尺寸辨识不全或通用公差、单位未能唯一归到该项时，requirement为null。"
    "不得计算、公差补全或改写。bbox圈编号和它指向的全部标注。"
    "坐标均为此页0–1000；只有整页清楚、全部图纸标注确实查完，才可写fully_examined=true。不要只看能读的标注。"
)


def _box(value):
    return value is not None and len(value) == 4 and 0 <= value[0] < value[2] <= 1000 and 0 <= value[1] < value[3] <= 1000


def numbered_drawing(original: Original, sheet: str | None, record, *, read_revision: bool) -> Drawing | None:
    """Read each rendered page of one frozen drawing, including image-only PDF pages."""
    path, version = original.path, original.file_version_id
    if not sheet and path.suffix.lower() != ".pdf":
        return None
    content = original.content
    if sheet:
        if path.suffix.lower() not in {".xlsx", ".xlsm"} or not has_region_graphics(content, sheet_name=sheet, cell_range=None):
            return None
        try:
            content = render_xlsx_pdf(content, sheet_name=sheet, cell_range=None)
        except (RuntimeError, OSError, ValueError):
            return None
    with fitz.open(stream=content, filetype="pdf") as pages:
        parts, names = set(), set()
        subjects, pages_read, revisions = [], [], []
        prompt = _PROMPT
        if read_revision:
            prompt += "drawing_revision只抄图纸标题栏中当前的图纸版次，并将其纳入subject_bbox。不能用表单版本、日期或历史更改记录代替，没有或读不清填null。"
        entries: dict[str, dict[str | None, DrawingMark]] = {}
        for page in pages:
            dpi = min(180, max(36, int(2400 * 72 / max(page.rect.width, page.rect.height))))
            image = page.get_pixmap(dpi=dpi).tobytes("png")
            facts = transcribe(
                [image],
                prompt,
                _RevisionPage if read_revision else _Page,
                name="numbered_drawing",
                frames=(visual_frame(ExcelSheet(sheet=sheet) if sheet else PdfPage(page=page.number + 1), version=version),),
            )
            loc = {"kind": "workbook_render_region" if sheet else "pdf_region", "page": page.number + 1, "engine": "ocr_llm"}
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
            if isinstance(facts, _RevisionPage):
                revisions.append((facts.drawing_revision or "").strip())
                written += f"；图纸版次：{revisions[-1] or '未读出'}"
            if len(own) != 1 or not facts.name or not _box(facts.subject_bbox) or not (subject := witness(facts.subject_bbox, f"{written}；零件名称：{facts.name}")):
                return None
            subjects.append(subject)
            parts.add(own.pop())
            names.add(facts.name.strip())
            for entry in facts.entries:
                index = entry.index.strip()
                cavity = entry.cavity.strip() if entry.cavity is not None else None
                marks = entries.setdefault(index, {})
                lines = [f"{index}：{entry.requirement or '不清'}"]
                for label, value in (("穴号", cavity), ("形位公差", entry.geometry), ("基准", entry.datum)):
                    if value is not None:
                        lines.append(f"{label}：{value or '不清'}")
                if not _box(entry.bbox) or not index or cavity in marks or not (source := witness(entry.bbox, "\n".join(lines))):
                    return None
                requirement = Read(entry.requirement, source, inline_label=index) if entry.requirement else Unread("气泡标注的尺寸要求未能完整读出", source)
                marks[cavity] = DrawingMark(source, requirement, entry.geometry, entry.datum)
            if not (page_read := witness([0, 0, 1000, 1000], f"已读完整图页；有{len(facts.entries)}个编号")):
                return None
            pages_read.append(page_read)
        if len(parts) != 1 or len(names) != 1 or not entries:
            return None
        return Drawing(parts.pop(), names.pop(), entries, tuple(subjects), tuple(pages_read), tuple(revisions))

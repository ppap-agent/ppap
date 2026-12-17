"""Read material grades and execution standards from a specification or a related material record."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import unescape

from documents.files.printed import printed_text
from documents.files.text_rows import pdf_line_regions, word_body_paragraphs, worksheet_rows
from documents.pdf.observations import drawing_title_image
from documents.table.address import ref

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.contracts import AuditInput, EvidenceSource
from audit.models import ModelObservation, PdfPage
from audit.tools.batch import version_of
from audit.tools.compare import compact, fold_ascii_width
from audit.tools.records import single
from audit.tools.visual import transcribe, visual_frame

DRAWING = ("图纸", "drawing")


ISIR = ("初始样品检验报告", "ISIR", "材料报告", "检验报告")


# The label a drawing or an ISIR material report writes its material (grade and standard) after.
MATERIAL_LABELS = ("材料牌号", "材料", "材质", "Material", "MATERIAL")


class TitleBlock(ModelObservation):
    material: str | None


MATERIAL_PROMPT = (
    "这是一份零件图纸右下角标题栏区域的图像。请按 JSON Schema 转写，只转写，不判断。\n"
    "material：“材料 / MATERIAL”栏的内容（牌号与标准号照原样转写，保留空格）；栏位空白写空字符串；图中没有该栏或看不清写 null。"
)


def material_field_lines(path: str) -> Iterator[tuple[str, dict | None]]:
    """Read text with its position. A page, sheet or blank row ends a material record."""
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        for page, regions in pdf_line_regions(path):
            yield "<PAGE>", None
            for text, bbox in regions:
                yield text, {"kind": "pdf_region", "page": page, "bbox": bbox, "coordinate_system": "pdf_points_unrotated"}
    elif suffix in {".xlsx", ".xlsm", ".xls"}:
        for sheet, rows in worksheet_rows(path):
            yield "<SHEET>", None
            for row, values in enumerate(rows, 1):
                if not any(values):
                    yield "<ROW>", None
                column = 0
                while column < len(values):
                    text = values[column]
                    if text and column + 1 < len(values) and values[column + 1] and (field_kind(text) or text.rstrip(":：") in MATERIAL_LABELS):
                        column += 1
                        text = f"{text.rstrip(':：')}：{values[column]}"
                    if text:
                        yield text, {"kind": "xlsx_cell", "sheet": sheet, "cell": ref(row, column + 1)}
                    column += 1
    elif suffix == ".docx":
        yield from word_body_paragraphs(path)


def labelled_material(lines: list[tuple[str, dict | None]], witness) -> list[str]:
    """Values written after a material label ("材料：AlSi12(Fe) DIN EN 1706")."""
    labels = "|".join(re.escape(label) for label in sorted(MATERIAL_LABELS, key=len, reverse=True))
    found = []
    for index, (line, _) in enumerate(lines):
        parts = re.split("[:：]", line, maxsplit=1)
        if len(parts) == 2 and re.fullmatch(rf"\s*(?:{labels})\s*(?:/\s*[A-Za-z ]+)?\s*", unicodedata.normalize("NFKC", parts[0])):
            value = parts[1].strip()
            if value:
                witness("material", value, index)
                found.append(fold_ascii_width(value))
    return list(dict.fromkeys(found))


# An explicit grade field and its execution-standard field in the same uninterrupted record.
# In particular the real Bosch spec's "Material number" is not its "Material abbreviation".
GRADE_FIELDS = {"材料牌号", "牌号", "grade", "materialgrade", "materialabbreviation"}


STANDARD_FIELDS = {"执行标准", "执行标准号", "标准号", "qualitystandard", "materialstandard", "standardnumber"}


def field_kind(label: str) -> str:
    key = compact(label)
    return "grade" if key in GRADE_FIELDS else "standard" if key in STANDARD_FIELDS else ""


def exact(value: str) -> str:
    return " ".join(value.split())


_Partial = tuple[str | None, str | None]


def grade_records(lines: list[tuple[str, dict | None]], witness) -> tuple[list[tuple[str, str]], list[_Partial]]:
    records: list[tuple[str, str]] = []
    partial: list[_Partial] = []
    row: dict[str, str] = {}
    explicit: set[str] = set()

    def end_record() -> None:
        # A single-role mismatch must be grounded in the label's own value, not
        # in the unrelated line that the paired reader accepted as a candidate.
        if len(row) == 1 and explicit:
            partial.append((row.get("grade"), row.get("standard")))
        row.clear()
        explicit.clear()

    index = 0
    while index < len(lines):
        label_at = index
        text = lines[index][0].strip()
        index += 1
        label, *tail = re.split("[:：]", text, maxsplit=1)
        kind = field_kind(label)
        if not kind:
            end_record()
            continue
        if kind in row:
            end_record()
        value = tail[0].strip() if tail else ""
        same_label = bool(value)
        if not value and index < len(lines) and not field_kind(re.split("[:：]", lines[index][0], maxsplit=1)[0]) and not lines[index][0].strip().startswith("<"):
            value = lines[index][0].strip()
            index += 1
        if index - 1 != label_at or not value:
            witness(kind + "_label", label, label_at)
        if not value:
            end_record()
            continue
        row[kind] = exact(value)
        if same_label:
            explicit.add(kind)
        witness(kind, value, index - 1)
        if row.keys() >= {"grade", "standard"}:
            records.append((row["grade"], row["standard"]))
            end_record()
    end_record()
    return list(dict.fromkeys(records)), partial


def drawing_title_material(item: AuditInput, reads: OriginalReads) -> tuple[list[str], tuple[EvidenceSource, ...]]:
    path = str(item.file_url)
    # A PDF drawing's title block is often lettered outside the text layer: transcribe its material field.
    import fitz

    with fitz.open(path) as document:
        if not len(document) or not printed_text(document[0]).strip():
            return [], ()  # Scanned drawing pages are not an OCR source.
        page = document[0]
        image, bbox = drawing_title_image(page)
        if page.rotation:
            bbox = list(fitz.Rect(bbox) * page.derotation_matrix)
    x0, y0, x1, y1 = bbox
    frame = visual_frame(PdfPage(page=1, region=(x0, y0, x1, y1)), version=version_of(item))
    material = transcribe([image], MATERIAL_PROMPT, TitleBlock, frames=(frame,)).material
    anchor = reads.record({"kind": "pdf_region", "page": 1, "bbox": bbox, "coordinate_system": "pdf_points_unrotated"}, material, version_of(item), visual=True)
    return ([material], (anchor,)) if material else ([], ())


@dataclass(frozen=True)
class MaterialGrades:
    pairs: list[tuple[str, str]]
    combined: list[str]
    partial: list[_Partial]

    witnesses: dict[tuple[str, str], list[EvidenceSource]] = field(default_factory=dict)

    def operand(self, role: str, value: str, record: _Partial) -> tuple[str, tuple[EvidenceSource, ...]]:
        if direct := self.witnesses.get((role, value)):
            return value, tuple(direct)
        combined = " ".join(item for item in record if item)
        sources = self.witnesses.get(("material", combined))
        if not sources or not record[0]:
            return value, ()
        # The combined field has already been resolved into grade followed by standard.
        # Preserve the original operand, including full-width characters.
        words = sources[0].excerpt.split()
        grade_words = len(record[0].split())
        raw = " ".join(words[:grade_words] if role == "grade" else words[grade_words:])
        return (raw, tuple(sources)) if exact(fold_ascii_width(raw)) == value else (value, ())

    def unambiguous(self) -> _Partial | None:
        """Incomplete records may corroborate a pair, never contradict it or supply an unrelated half."""
        candidate = single(self.pairs or self.partial)
        if candidate is None or any(any(v is not None and v != c for v, c in zip(row, candidate)) for row in self.partial):
            return None
        return candidate


def material_records(item: AuditInput, reads: OriginalReads, *, source: Literal["材料规范", "图纸", "ISIR材料报告"]) -> MaterialGrades:
    version = version_of(item)
    path = Path(item.file_url)

    cited: dict[int, tuple[str, str]] = {}

    def witness(key: str, raw: str, at: int) -> None:
        # A combined material field can also look like a grade. Cite its position once.
        cited[at] = (key, raw)

    witnesses: dict[tuple[str, str], list[EvidenceSource]] = {}
    lines = list(material_field_lines(str(path)))
    pairs, partial = grade_records(lines, witness)
    combined = []
    if source != "材料规范" and not pairs:
        combined = labelled_material(lines, witness)
    for at, (key, value) in cited.items():
        _, location = lines[at]
        if location is not None:
            if path.suffix.lower() == ".docx":
                value = unescape(value)
            elif key in {"grade", "standard"}:
                value = exact(value)
            anchor = reads.record({**location, "fact": key}, value, version)
            index = fold_ascii_width(value) if key == "material" else value
            witnesses.setdefault((key, exact(index)), []).append(anchor)
    if source == "图纸" and not (pairs or combined) and path.suffix.lower() == ".pdf":
        combined, observed = drawing_title_material(item, reads)
        if combined:
            witnesses["material", exact(combined[0])] = list(observed)
    return MaterialGrades(pairs, combined, partial, witnesses)

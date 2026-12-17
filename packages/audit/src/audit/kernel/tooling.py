from typing import Literal

import fitz
from documents.pdf.scan_grid import indexed_images
from openpyxl.worksheet.worksheet import Worksheet

from audit.models import ModelObservation, PdfPage
from audit.proofs import ReadFailure
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedFields, undetermined_unread
from audit.tools.layout_extractors import WorksheetFacts
from audit.tools.scan_transcription import TranscribedPage, render_matrix
from audit.tools.visual import read_detail, visual_frame


class _WrittenCells(ModelObservation):
    indices: list[int]


def _written_pair(carrier: CarrierWorkbook, scan: TranscribedPage, row: int, left: int, right: int) -> bool | ReadFailure:
    """Two written cells can prove row membership without supplying either cell's text."""
    pair = scan.pair
    (grid,) = pair.grids
    indices = {i for i, (r, c, end, stop) in enumerate(grid.spans) if r + 1 == end == row and left <= c + 1 and stop <= right and scan.unmasked(row, c + 1)}
    if len(indices) < 2:
        return False
    frame = visual_frame(PdfPage(page=scan.page), version=carrier.file_version_id)
    prompt = "蓝色序号右边各有一格原件。只列出格内明确有填写文字、数字或符号的序号。底色、表格线、水印、空白、蓝色序号和看不清的格不计。"
    agreed = indices.copy()
    with fitz.open(carrier.doc.path) as pdf:
        page = pdf[scan.page - 1]
        for dpi in pair.dpis:
            raster = page.get_pixmap(matrix=render_matrix(page, dpi, pair.rotation)).tobytes("png")
            written: set[int] = set()
            for keys, tile in indexed_images(raster, pair.grids, dpi / pair.dpis[0], limit=12, selected=indices, enlarge=True):
                result = read_detail(tile, prompt, _WrittenCells, frame)
                if isinstance(result, ReadFailure):
                    return result
                if any(not 1 <= i <= len(keys) for i in result.indices):
                    return False
                written.update(keys[i - 1] for i in result.indices)
            agreed.intersection_update(written)
    return len(agreed) >= 2


def _row_kind(values: list[str | None], process: int) -> Literal["end", "empty", "item", "skip", "unknown"]:
    if any("编制" in (v or "") for v in values):
        return "end"
    key = values[process]
    if key and "请填写" in key:
        return "skip"
    count = sum(bool(v) for v in values)
    if key or count >= 2:
        return "item"
    if None in values:
        return "unknown"
    return "skip" if count else "empty"


def confirmation_rows(carrier: CarrierWorkbook, sheet: Worksheet, first: int, process: int, confirm: int) -> SelectedFields:
    """L10 and N12 require the same process band, merged cells and end markers."""
    left, right = sorted((process, confirm))
    grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
    entries = []
    gaps = []
    empty = 0
    scan = carrier.scan_table(sheet)
    for row in range(first, sheet.max_row + 1):
        band = {col: grid.read(row, col) for col in range(left, right + 1)}
        text = {col: "".join(str(fact.raw).split()) for col, fact in band.items() if isinstance(fact, Read)}
        point = f"{sheet.title}!R{row}!实物确认"
        missing = [v for v in band.values() if isinstance(v, Unread)]
        failure = None
        # Two readings can establish membership without agreeing on unrelated names.
        # Only the independently confirmed value can be submitted to the criterion.
        if missing and scan:
            lines = [[text.get(c, v.strip() if v is not None else None) for c, v in enumerate(line[left - 1 : right], left)] for line in scan.row_pair(row)]
            kinds = {_row_kind(line, process - left) for line in lines}
            if "unknown" in kinds and "end" not in kinds and text.get(process) == "" and any(any(line) for line in lines):
                written = _written_pair(carrier, scan, row, left, right)
                if isinstance(written, ReadFailure):
                    failure = written
                elif written:
                    kinds = {"item"}
        elif missing:
            kinds = {"unknown"}
        else:
            kinds = {_row_kind(list(text.values()), process - left)}
        if kinds == {"end"}:
            break
        if len(kinds) > 1 or "unknown" in kinds:
            gaps.append(
                undetermined_unread(
                    carrier,
                    point_id=point + "/范围",
                    scope_label="工艺类型至实物确认",
                    reason=failure.reason if failure else missing[0].reason,
                    sources=tuple(v.source for v in missing if v.source),
                    failure=failure,
                )
            )
            # A disputed row is not a stop marker. Continue until an actual
            # end marker or a possible run of six blanks obscures the domain.
            if "end" in kinds:
                break
            empty = 0 if kinds <= {"item", "skip"} or any(text.values()) else empty + 1
            if empty == 6:
                break
            continue
        empty = empty + 1 if "empty" in kinds else 0
        if empty == 6:
            break
        if "item" in kinds:
            entries.append((point, carrier.translate_fact(band[confirm])))
    return SelectedFields(tuple(entries), tuple(gaps))

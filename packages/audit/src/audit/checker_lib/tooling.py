"""Selection shared by the tooling acceptance reports."""

import re

from openpyxl.worksheet.worksheet import Worksheet

from audit.proofs import EachRow, FormFields, InSetExpect, Signature, TextPattern
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedFields, undetermined_unread
from audit.tools.layout_extractors import WorksheetFacts

TOOLING_CONFIRM = InSetExpect(allowed=("有", "无"))


def mold_dimensions(customer: str) -> EachRow:
    size = TextPattern(re.compile(r"\d+(?:\.\d+)?(?:×\d+(?:\.\d+)?){2}"), "模具设计尺寸须按数字×数字×数字填写，不带单位")
    return EachRow(customer, "工艺类型", ("模具设计尺寸",), size)


def confirmation_rows(carrier: CarrierWorkbook, sheet: Worksheet, first: int, process: int, confirm: int) -> SelectedFields:
    """L10 and N12 require the same process band, merged cells and end markers."""
    left, right = sorted((process, confirm))
    grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
    entries = []
    gaps = []
    empty = 0
    for row in range(first, sheet.max_row + 1):
        band = {col: grid.read(row, col) for col in range(left, right + 1)}
        text = {col: "".join(str(fact.raw).split()) for col, fact in band.items() if isinstance(fact, Read)}
        if any("编制" in value for value in text.values()):
            break
        point = f"{sheet.title}!R{row}!实物确认"
        missing = [v for v in band.values() if isinstance(v, Unread)]
        key = text.get(process)
        if missing:
            # Unknown content can hide the end marker. Never skip this row as a blank separator.
            gaps.append(undetermined_unread(carrier, point_id=point + "/范围", scope_label="工艺类型至实物确认", reason=missing[0].reason, sources=tuple(v.source for v in missing if v.source)))
            break
        count = sum(bool(v) for v in text.values())
        empty = 0 if count else empty + 1
        if empty == 6:
            break
        if key and "请填写" in key or not key and count < 2:
            continue
        entries.append((point, carrier.translate_fact(band[confirm])))
    return SelectedFields(tuple(entries), tuple(gaps))


def signatures(customer: str, *, picture_alone: bool) -> FormFields:
    signature = Signature(picture_alone, ("管理部门", "负责人", "合作伙伴"))
    return FormFields(customer, {"编制": signature, "审核": signature})

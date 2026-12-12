"""Shared roles for capacity and issue reports. Customers select the sheet and blank policy."""

from functools import partial
from typing import Any

from openpyxl.worksheet.worksheet import Worksheet

from audit.kinds import PpapDocumentType
from audit.proofs import DelimitedPair, FormFields, InSetExpect, NonEmptyExpect, ReadScope
from audit.tools.audit_ir import MissingSlot, RawFact
from audit.tools.carrier_proofs import CarrierWorkbook, SelectedFields, open_carrier_workbook, violated_scope
from audit.tools.layout_extractors import FieldBindSpec

CAPACITY_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.PLANT_CAPACITY_EVALUATION_REPORT)
ISSUE_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.XIR_ASSEMBLY_ISSUE_REPORT)
CAPACITY_FIELDS = ("零件名称", "零件号", "供应商名称", "供应商编码", "产能评估总体结论")
ISSUE_FIELDS = ("车型", "供应商名称", "零件编号", "零件名称")


def required(customer: str, fields: tuple[str, ...], blanks: tuple[str, ...] = ()) -> FormFields:
    return FormFields(customer, dict.fromkeys(fields, NonEmptyExpect(blank_tokens=blanks)))


def absent_header(carrier: CarrierWorkbook, roles: tuple[str, ...], scope: ReadScope) -> dict[str, RawFact[Any]]:
    # When every worksheet is excluded, the search witness is the workbook itself.
    if not scope.total and not scope.searched_sources:
        scope = ReadScope(total=1, checked=1, searched_sources=(carrier.file_scope(),))
    return dict.fromkeys(roles, MissingSlot(scope))


def issue_fields(carrier: CarrierWorkbook, roles: tuple[str, ...], sheet: Worksheet | None, scope: ReadScope) -> dict[str, RawFact[Any]]:
    if sheet is None:
        return absent_header(carrier, roles, scope)
    specs = {role: FieldBindSpec((role, "零件号") if role == "零件编号" else (role,), directions=("right",), max_offset=8) for role in roles}
    return carrier.bind_fields(sheet, specs, max_rows=120, max_cols=50)[0]


ANNUAL_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.ANNUAL_TEST_REQUIREMENTS)
QUALITY = InSetExpect(allowed=("关键件", "重要件", "一般件"))
SUPPLIER = DelimitedPair("-", "供应商代码", "供应商全称", code_prefix=True)
VEHICLE = NonEmptyExpect(blank_tokens=("NA",))
ANNUAL_ANCHORS = ("质量等级", "试验项目", "测试频率", "供应商代码-全称", "供应商名称", "样本数量", "车型")
ANNUAL_LABELS = (*ANNUAL_ANCHORS, "试验要求", "试验标准/方法", "试验要求栏", "签署栏")


def annual_fields(carrier: CarrierWorkbook, rule: str, role: str, sheets: tuple[Worksheet, ...], scope: ReadScope) -> SelectedFields:
    if not sheets:
        failure = violated_scope(carrier, point_id="annual", requirement="须有年度试验要求表格", observation="原件中未找到年度试验要求表格", rule_text=rule, scope=scope)
        return SelectedFields((), (failure,))
    aliases = ("供应商名称", "供应商代码-全称") if role == "供应商名称" else (role,)
    entries = []
    for sheet in sheets:
        spec = FieldBindSpec(
            aliases, directions=("below",), max_offset=sheet.max_row or 1, stop_labels=ANNUAL_LABELS, stop_rows=("试验要求栏", "签署栏"), any_written=VEHICLE if role == "车型" else None
        )
        facts, _ = carrier.bind_fields(sheet, {role: spec}, max_rows=sheet.max_row or 1, max_cols=sheet.max_column or 1)
        entries.append((f"{sheet.title}!{role}", facts[role]))
    return SelectedFields(tuple(entries))

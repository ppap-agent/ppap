"""Shared roles for capacity and issue reports. Customers select the sheet and blank policy."""

from functools import partial
from typing import Any

from openpyxl.worksheet.worksheet import Worksheet

from audit.kinds import PpapDocumentType
from audit.proofs import FormFields, NonEmptyExpect, ReadScope
from audit.tools.audit_ir import MissingSlot, RawFact
from audit.tools.carrier_proofs import CarrierWorkbook, open_carrier_workbook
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

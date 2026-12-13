"""Shared roles for capacity, issue and test reports. Customers select the sheet and blank policy."""

import re
from functools import partial
from typing import Any

from openpyxl.worksheet.worksheet import Worksheet

from audit.kinds import PpapDocumentType
from audit.proofs import CellSearch, DelimitedPair, FormFields, HistoryDate, InSetExpect, NonEmptyExpect, ReadScope, WrittenValue
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import CarrierWorkbook, CellValues, SelectedFields, open_carrier_workbook, violated_scope
from audit.tools.layout_extractors import FieldBindSpec, WorksheetFacts

TEST_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.DPVR)
NUMBER_LABELS = ("试验报告编号", "检测报告编号", "报告编号", "文件编号", "编号", "Report No", "Report No.", "Report Number")
REPORT_NUMBER = WrittenValue(NUMBER_LABELS, ("/", "NA"))
SAMPLE_QUANTITY = WrittenValue(
    ("样品数量", "样本数量", "样品数", "样本数", "测试样品数量", "试验样本描述", "数量", "Sample quantity"), ("/", "NA"), ("详见", "参见", "说明", "备注", "附件", "附页", "同上")
)
CAPACITY_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.PLANT_CAPACITY_EVALUATION_REPORT)
ISSUE_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.XIR_ASSEMBLY_ISSUE_REPORT)
CAPACITY_FIELDS = ("零件名称", "零件号", "供应商名称", "供应商编码", "产能评估总体结论")
ISSUE_FIELDS = ("车型", "供应商名称", "零件编号", "零件名称")


def required(customer: str, fields: tuple[str, ...], blanks: tuple[str, ...] = ()) -> FormFields:
    return FormFields(customer, dict.fromkeys(fields, NonEmptyExpect(blank_tokens=blanks)))


def absent_header(carrier: CarrierWorkbook, roles: tuple[str, ...], scope: ReadScope | None = None) -> dict[str, RawFact[Any]]:
    # When every worksheet is excluded, the search witness is the workbook itself.
    if scope is None or (not scope.total and not scope.searched_sources):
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


FIXTURE_REPORT = partial(open_carrier_workbook, doc_type=PpapDocumentType.CHECKING_FIXTURE_APPROVAL_REPORT)


def fixture_title(customer: str) -> CellSearch:
    return CellSearch(customer, "检具清单标题", "“项目检具清单”前须紧接车型代号（1至5个英文字母加1至4位数字）", re.compile(r"[A-Za-z]{1,5}[0-9]{1,4}项目检具清单"))


def fixture_titles(carrier: CarrierWorkbook, sheets: tuple[Worksheet, ...], *, prefix_at_left: bool) -> CellValues:
    if len(sheets) != 1:
        return CellValues(carrier.select_sheets()[1], ())
    grid = WorksheetFacts(sheets[0], carrier.file_version_id, carrier.uncomputed)
    height, width = min(grid.max_row, 12), min(grid.max_col, 12)
    area = grid.region(1, 1, height, width)
    cells: list[Read[str] | Unread] = []
    for row in range(1, height + 1):
        for col in range(1, width + 1):
            if grid.anchor(row, col) != (row, col) or not grid.is_filled(row, col):
                continue
            fact = grid.read(row, col)
            if isinstance(fact, Unread):
                cells.append(fact)
                continue
            text = "".join(str(fact.raw).split())
            if "项目检具清单" not in text:
                continue
            cells.append(Read(text, fact.source))
            adjacent = col - 1 if prefix_at_left else grid.bounds(row, col)[3] + 1
            if 1 <= adjacent <= width and grid.is_filled(row, adjacent):
                other = grid.read(row, adjacent)
                if isinstance(other, Unread):
                    cells.append(other)
                else:
                    value = "".join(str(other.raw).split())
                    if prefix_at_left:
                        cells.append(Read(value + text, fact.source, other.source))
                    else:
                        cells.append(Read(text + value, other.source, fact.source))
            break
        else:
            continue
        break
    return CellValues(ReadScope(total=1, checked=1, searched_sources=(area,)), tuple(cells))


def revision_dates(customer: str, *, blanks: tuple[str, ...] = ()) -> FormFields:
    return FormFields(customer, {"PFMEA开始日期": HistoryDate("first", blanks), "PFMEA修订日期": HistoryDate("last", blanks)})

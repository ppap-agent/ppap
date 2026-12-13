"""Process special-characteristics list title and required fields."""

import re
from functools import partial

from audit.checker_lib.nio.proof_shard_c import SCL, SCL_NAMES, Proof, cell, header_problem, named_sheets, table_rows
from audit.clauses import clause
from audit.proofs import CellSearch, EachRow, NonEmptyExpect
from audit.tools.audit_ir import Read, Unread
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, CellValues, SelectedRows, open_carrier_workbook
from audit.tools.layout_extractors import ColumnBindSpec

_TABLE = partial(open_carrier_workbook, doc_type=SCL)
_COLUMNS = {
    "零件编号": ColumnBindSpec(("零件编号", "零件号", "零件\n编号"), exact=True),
    "零件名称": ColumnBindSpec(("零件名称", "零件\n名称"), exact=True),
    "特性分类": ColumnBindSpec(("特性分类",), exact=True),
    "特性描述": ColumnBindSpec(("特性描述",), exact=True),
    "特性值": ColumnBindSpec(("特性值",), exact=True),
    "特性类别": ColumnBindSpec(("特殊特性类别", "特性类别"), exact=True),
    "特殊特性种类": ColumnBindSpec(("特殊特性种类",), exact=True),
    "控制方法（制造过程）": ColumnBindSpec(("控制方法（制造过程）", "控制方法(制造过程)", "控制方法"), exact=True),
    "防错方案描述": ColumnBindSpec(("防错方案描述",), exact=True),
    "频次": ColumnBindSpec(("频次", "频率"), exact=True),
    "样本数": ColumnBindSpec(("样本数", "数量"), exact=True),
}
_EXCLUDED = ("变更", "填写说明")


@clause(
    "N04:1",
    formats=STANDARD_TABLE_FORMATS,
    read=_TABLE,
    obligations=CellSearch("蔚来", "特殊特性清单标题", "在特殊特性清单标题的同一单元格内，先填写产品编号再写标题", re.compile(r"(?:[A-Za-z]\d{4,}|\d{5,}).*特殊特性清单", re.S), unit="cell"),
)
def clause_1(carrier: CarrierWorkbook, field: str) -> CellValues:
    sheets, scope = named_sheets(carrier, include=SCL_NAMES, exclude=_EXCLUDED)
    cells: list[Read[str] | Unread] = []
    for sheet in sheets:
        for row in range(1, min(sheet.max_row, 3) + 1):
            for col in range(1, min(sheet.max_column, 8) + 1):
                value = cell(carrier, sheet, row, col)
                cells.append(Unread("特殊特性清单标题内容无法确认", value.source) if value.unread else Read(value.text, value.source))
    return CellValues(scope, tuple(cells))


@clause("N04:2", formats=STANDARD_TABLE_FORMATS, read=_TABLE, obligations=EachRow("蔚来", "零件编号", tuple(_COLUMNS)[1:], NonEmptyExpect()))
def clause_2(carrier: CarrierWorkbook, rule: str, columns: tuple[str, ...]) -> SelectedRows:
    proof = Proof(carrier, rule, "完整填写特殊特性清单中已标明零件编号和名称的明细行")
    sheets, selection = named_sheets(carrier, include=SCL_NAMES, exclude=_EXCLUDED)
    if not sheets:
        proof.miss("未找到特殊特性清单工作表", *selection.searched_sources)
        return SelectedRows((), tuple(proof.outcomes))
    sheet = sheets[0]
    rows, headers, scope = table_rows(carrier, sheet, _COLUMNS, columns, anchors=("零件编号",), inherit=columns, stop="备注", header_rows=sheet.max_row, stop_after_empty=8)
    if missing := [name for name in columns if name not in headers]:
        header_problem(proof, scope, f"缺少清单列：{'、'.join(missing)}")
        return SelectedRows((), tuple(proof.outcomes))
    eligible = []
    for row in rows:
        identity = [row.fields[key] for key in ("零件编号", "零件名称")]
        if any(isinstance(item, Read) and (item.raw is None or not str(item.raw).strip()) for item in identity):
            continue
        if unread := [item for item in identity if isinstance(item, Unread)]:
            proof.gap("零件编号或零件名称无法确认", *(v.source for v in unread if v.source))
            continue
        eligible.append((f"{sheet.title}!R{row.row_index}", row))
    if not eligible and not proof.outcomes:
        proof.miss("特殊特性清单主数据区未识别到有效数据行", *scope.searched_sources)
    return SelectedRows(tuple(eligible), tuple(proof.outcomes))

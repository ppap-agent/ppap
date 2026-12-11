"""Process special-characteristics list title and required fields."""

import re

from audit.checker_lib.nio.proof_shard_c import SCL, SCL_NAMES, cell, header_problem, named_sheets, read_clause, result_cell, span, table_rows
from audit.clauses import Original, PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.layout_extractors import ColumnBindSpec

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
_IDENTIFIERS = ("零件编号", "零件名称")


@clause("N04:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N04:1", SCL, "在特殊特性清单标题的同一单元格内，先填写产品编号再写标题") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        sheets, scope = named_sheets(carrier, include=SCL_NAMES, exclude=_EXCLUDED)
        unread = []
        for sheet in sheets:
            for row in range(1, min(sheet.max_row, 3) + 1):
                for column in range(1, min(sheet.max_column, 8) + 1):
                    value = cell(carrier, sheet, row, column)
                    if value.unread:
                        unread.append(value.source)
                    prefix, title, _ = value.text.partition("特殊特性清单")
                    if title:
                        if re.search(r"[A-Za-z]\d{4,}|\d{5,}", prefix):
                            proof.met(value.source)
                        else:
                            proof.miss("特殊特性清单标题前未识别到产品编号", value.source)
                        return proof.finish()
        if unread:
            proof.gap("特殊特性清单标题内容无法确认", *unread)
        else:
            proof.miss("未找到特殊特性清单标题", *scope.searched_sources)
        return proof.finish()


@clause("N04:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with read_clause(doc, batch, "N04:2", SCL, "完整填写特殊特性清单中已标明零件编号和名称的明细行") as proof:
        carrier = proof.carrier
        if carrier.issue is not None:
            return proof.finish()
        sheets, selection = named_sheets(carrier, include=SCL_NAMES, exclude=_EXCLUDED)
        if not sheets:
            proof.miss("未找到特殊特性清单工作表", *selection.searched_sources)
            return proof.finish()
        sheet = sheets[0]
        rows, headers, scope = table_rows(
            carrier,
            sheet,
            _COLUMNS,
            tuple(_COLUMNS),
            anchors=_IDENTIFIERS,
            inherit=tuple(_COLUMNS),
            stop="备注",
            header_rows=12,
        )
        if set(headers) != set(_COLUMNS):
            header_problem(proof, scope, f"缺少清单列：{'、'.join(name for name in _COLUMNS if name not in headers)}")
            return proof.finish()
        next_number = rows[0].row_index if rows else 0
        checked = 0
        empty_parts = 0
        for row in rows:
            empty_parts += row.row_index - next_number
            next_number = row.row_index + 1
            if empty_parts >= 8:
                break
            part, name = (result_cell(row.fields[key]) for key in _IDENTIFIERS)
            assert part is not None and name is not None
            if part.unread or name.unread:
                proof.gap("零件编号或零件名称无法确认", part.source, name.source)
                continue
            if not part.present():
                empty_parts += 1
                continue
            empty_parts = 0
            if not name.present():
                continue
            checked += 1
            for label in tuple(key for key in _COLUMNS if key not in _IDENTIFIERS):
                value = result_cell(row.fields[label])
                assert value is not None
                proof.empty(label, value)
        if not checked and not proof.outcomes:
            proof.miss("特殊特性清单主数据区未识别到有效数据行", *scope.searched_sources)
        return proof.finish(span(carrier, sheet))

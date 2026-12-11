"""RuleContext workbook binding and UAES strict section row observation tests."""

from types import MappingProxyType

import pytest
from audit.checker_lib.uaes.capability import DRAWING, combine
from audit.checker_lib.uaes.resources.capability import DRAWING_SECTION
from audit.engine.rule_engine.context import MAX_CELL_READS, GuardStop, RuleContext
from audit.engine.rule_engine.contracts import DomainTokensModel, RuleResource
from audit.engine.rule_engine.fluent import Table
from audit.tools.table_layout import strict_section
from openpyxl import Workbook


def test_a_question_uses_the_bound_workbook_value_not_the_target_sheet() -> None:
    target = Workbook()
    target.active.title = "特殊特性清单"
    target.active["B2"] = "目标文件的值"
    related = Workbook()
    related.active.title = "特殊特性清单"
    related.active["B2"] = "关联文件的值"
    resource = RuleResource(
        sheets=MappingProxyType({}),
        sections=MappingProxyType({}),
        columns=MappingProxyType({}),
        field_blocks=MappingProxyType({}),
        fields=MappingProxyType({}),
        tokens=DomainTokensModel(),
    )
    ctx = RuleContext(None, target, resource, file_version_id="target-version")
    ctx.bind_workbook(target, "target-version")
    ctx.bind_workbook(related, "related-version")
    ctx.note_cell("特殊特性清单", 2, 2, file_version_id="related-version", excerpt="伪造摘录")
    ctx.ask("list-meaning", "按哪份清单理解？", (("target", "目标", "按目标文件理解"), ("related", "关联", "按关联文件理解")))
    source = ctx.questions()[0]["sources"][0]
    assert source["document_id"] == "related-version"
    assert source["excerpt"] == "关联文件的值"
    assert source["locator"] == {"kind": "xlsx_cell", "sheet": "特殊特性清单", "cell": "B2"}
    target.close()
    related.close()


def test_related_cell_reads_do_not_erase_the_target_file() -> None:
    resource = RuleResource(
        sheets=MappingProxyType({}),
        sections=MappingProxyType({}),
        columns=MappingProxyType({}),
        field_blocks=MappingProxyType({}),
        fields=MappingProxyType({}),
        tokens=DomainTokensModel(),
    )
    target = Workbook()
    target.active.title = "过程流程图"
    target.active["A2"] = "焊接"
    related_book = Workbook()
    related_book.active.title = "特殊特性清单"
    for row in range(1, MAX_CELL_READS + 9):
        related_book.active.cell(row, 1, str(row))
    ctx = RuleContext(None, target, resource, file_version_id="target-version")
    ctx.bind_workbook(target, "target-version")
    ctx.bind_workbook(related_book, "related-version")
    ctx.note_cell("过程流程图", 2, 1, file_version_id="target-version", excerpt="伪造摘录")
    ctx.note_cell("不存在的表", 1, 1, file_version_id="target-version")
    for row in range(1, MAX_CELL_READS + 9):
        ctx.note_cell("特殊特性清单", row, 1, file_version_id="related-version")

    reads = ctx.cell_reads()
    assert ("target-version", "过程流程图", 2, 1) in reads
    assert ctx.cell_excerpt("target-version", "过程流程图", 2, 1) == "焊接"
    assert all(item[1] != "不存在的表" for item in reads)
    related = [item for item in reads if item[0] == "related-version"]
    assert len(related) == MAX_CELL_READS
    assert related[0] == ("related-version", "特殊特性清单", 9, 1)
    assert ctx.cell_reads_truncated()
    target.close()
    related_book.close()


def test_allowing_unresolved_row_anchors_is_opt_in() -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "图纸全部特殊特性"
    sheet.append(["特性名称", "类型"])
    sheet.append(["#VALUE!", "定量"])
    sheet.append(["长度", "定量"])
    ctx = RuleContext(None, workbook, combine(DRAWING))
    located = strict_section(Table(ctx).sheet("图纸全量特性页"), DRAWING_SECTION, "图纸:name", "图纸:nature")
    assert located is not None
    section, columns = located
    with pytest.raises(GuardStop) as stopped:
        list(section.rows_from(columns))
    assert stopped.value.status == "UNABLE"
    observed = list(section.rows_from(columns, allow_unresolved_anchors=True))
    assert [(row.row_index, row.observation("图纸:name").state) for row in observed] == [(2, "unresolved"), (3, "known")]
    workbook.close()

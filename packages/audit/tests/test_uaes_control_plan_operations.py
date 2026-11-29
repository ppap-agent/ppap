"""Control plan rows belong to the operation the drawn name column puts them under."""

import json

import pytest
from audit.checker_lib.uaes.control_plan import operation_owners
from audit.engine.rule_engine import RuleContext, Table
from audit.engine.rule_engine.contracts import RuleResourceModel, SheetModel, index_rule_resource
from openpyxl import Workbook
from openpyxl.styles import Border, Side


def _sheet(names, *, lines=(), merged=()):
    workbook = Workbook()
    ws = workbook.active
    ws.title = "CP"
    ws.append(["工序名称"])
    for name in names:
        ws.append([name])
    for row in lines:
        ws.cell(row, 1).border = Border(top=Side(style="thin"))
    for top, bottom in merged:
        ws.merge_cells(start_row=top, end_row=bottom, start_column=1, end_column=1)
    resource = index_rule_resource(RuleResourceModel(sheets=(SheetModel(canonical_name="计划", include_keywords=("cp",)),), sections=(), columns=()))
    ctx = RuleContext(None, workbook, resource, file_version_id="cp")
    return Table(ctx).sheet("计划")


def test_a_name_centred_in_an_unlined_block_owns_the_whole_block():
    # 776 operation 90: the name sits mid-block, nothing drawn above or below it.
    sheet = _sheet([None, None, "S700", None, None], lines=(2, 7))
    assert operation_owners(sheet, 1, range(2, 7), set()) == {row: ("S700",) for row in range(2, 7)}


def test_a_line_ends_a_block_so_a_blank_row_below_it_is_not_carried():
    sheet = _sheet(["熔化", None, None, "保温"], lines=(2, 4, 5))
    assert operation_owners(sheet, 1, range(2, 6), set()) == {2: ("熔化",), 3: ("熔化",), 4: (), 5: ("保温",)}


def test_rows_between_two_names_with_no_line_between_them_stay_open():
    # 776 operations 80/90: a merged name, then rows with no line before the next name.
    sheet = _sheet(["激光打标", None, None, None, "S700", None], lines=(2,), merged=((2, 3),))
    owners = operation_owners(sheet, 1, range(2, 8), set())
    assert owners[2] == owners[3] == ("激光打标",)
    assert owners[4] == owners[5] == ("激光打标", "S700")
    assert owners[6] == owners[7] == ("S700",)


def test_repeated_page_headings_are_not_names():
    sheet = _sheet(["清洗", "工序名称", None], lines=(2,))
    assert operation_owners(sheet, 1, range(2, 5), {3}) == {2: ("清洗",), 3: ("清洗",), 4: ("清洗",)}


def test_resource_alternatives_apply_to_the_whole_sheet_not_one_row_at_a_time(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_1
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "控制计划"
    for row in (("工序名称/操作描述", "设备/工装", "生产设备", "评价/测量技术"), ("喷涂", "喷头", "", "外观"), ("磁检", "", "线圈", "磁粉")):
        sheet.append(row)
    source = tmp_path / "供应方改版.xlsx"
    book.save(source)
    result = clause_1(source)
    assert result.status == "NG", result.suggestions
    assert "方式1" in result.suggestions and "方式2" in result.suggestions

    sheet["B3"] = "线圈"
    book.save(source)
    assert clause_1(source).status == "PASS"


def test_match_keys_share_one_record_not_an_independent_union_of_cells():
    from audit.tools.relations import matching_rows

    # Neither the key names nor their written values are tied to a UAES form.
    rows = [{"name": ["A", "B"], "limit": ["10"]}, {"name": ["C"], "limit": ["20"]}]
    assert not matching_rows(rows, ("A", lambda r: r["name"]), ("20", lambda r: r["limit"]))
    assert matching_rows(rows, ("B", lambda r: r["name"]), ("10", lambda r: r["limit"])) == [rows[0]]


def test_recognised_but_unreadable_by_this_reader_keeps_its_priority(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_1, clause_13
    from docx import Document

    source = tmp_path / "提交的控制计划.docx"
    Document().save(source)
    for check in (clause_1, clause_13):
        result = check(source)
        assert (result.status, result.priority, result.checks_performed, result.evidence) == ("UNABLE", "P1", None, None)


@pytest.mark.parametrize(
    ("size", "interval", "status"),
    [
        ("3件", "每2小时", "PASS"),
        ("全检", "", "PASS"),
        ("2件", "每1小时", "NG"),
        ("2件/腔", "每班", "UNABLE"),
        ("2件/腔", "每4小时", "NG"),
        ("6件", "每班", "UNABLE"),
    ],
)
def test_sampling_compares_minimum_quantity_and_maximum_interval_between_originals(tmp_path, size, interval, status):
    from audit.checkers.uaes.U08.checker import clause_13
    from audit.contracts import AuditInput, GroupContextInput

    def submitted(filename, title, rows):
        path = tmp_path / filename
        book = Workbook()
        book.active.title = title
        for row in rows:
            book.active.append(row)
        book.save(path)
        book.close()
        return path

    part = ("零件号", "TX-81")
    cp = submitted("control.xlsx", "控制计划", [part, ("工序名称/操作描述", "评价/测量技术", "产品特性", "规格/描述", "样本容量", "频率"), ("拉伸", "量规", "步距", "12±0.2", size, interval)])
    pg = submitted("purchase.xlsx", "PGQP1", [part, ("Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "其他"), ("步距", "12±0.2", "量规", "3件 每2小时")])
    peer = AuditInput(audit_id="other", file_url=str(pg))
    item = clause_13(cp, GroupContextInput(by_doc_type={"E12": [peer]}, by_audit_id={"other": peer}))
    assert item.status == status, item.suggestions
    locations = {(doc["file_version_id"], doc["cell"]) for ref in item.evidence.sources if (doc := json.loads(ref.locator)).get("kind") == "xlsx_cell"}
    assert {("other", "D3"), (cp.name, "E3")} <= locations


def test_two_columns_for_one_role_are_not_resolved_by_first_matching_heading(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_1

    book = Workbook()
    sheet = book.active
    sheet.title = "控制计划"
    sheet.append(("工序名称/操作描述", "设备/工装", "机器、装置、夹具、工装", "评价/测量技术"))
    sheet.append(("压接", "压机", "", "目视"))
    source = tmp_path / "不同的供应商布局.xlsx"
    book.save(source)
    book.close()

    item = clause_1(source)
    assert item.status == "UNABLE"
    assert "未能唯一定位该类生产资源列" in item.suggestions


def test_independent_header_history_and_drawing_failures_are_retained_together(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_6

    book = Workbook()
    sheet = book.active
    sheet.title = "控制计划"
    for row in [("零件号", "TX-42"), ("创建日期", "2026-05-22"), ("工序名称/操作描述", "评价/测量技术"), ("铆接", "量规")]:
        sheet.append(row)
    source = tmp_path / "新的控制计划.xlsx"
    book.save(source)
    book.close()

    item = clause_6(source)
    assert item.status == "NG"
    assert "独立表头字段缺失" in item.suggestions
    assert "没有可用的独立变更履历记录" in item.suggestions
    assert "未提交图纸独立文件" in item.suggestions
    assert item.supply is None  # Several independent failures cannot be represented as one missing file.

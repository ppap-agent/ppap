"""Control plan rows belong to the operation the drawn name column puts them under."""

from pathlib import Path

import pytest
from audit.checker_core import ProofChecker
from audit.checker_lib.uaes.control_plan import operation_owners
from audit.clauses import Clause
from audit.engine.rule_engine import RuleContext, Table
from audit.engine.rule_engine.contracts import RuleResourceModel, SheetModel, index_rule_resource
from audit.evidence import resolve
from audit.presets import preset_rule
from audit.proofs import ClauseProof, SupplyDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook
from openpyxl.styles import Border, Side


def verified(item, target, batch=None):
    """The proof passes the host verification against the frozen clause text and the originals it cites."""
    proof = item.proof
    assert isinstance(proof, ClauseProof) and proof.status == item.status and not item.diagnostic_points
    # Peers are the files the batch submits, each under its own id; without a batch, the workbooks beside the plan.
    originals = {target.name: target, **{peer.stem: peer for peer in target.parent.glob("*.xlsx") if peer != target}}
    originals.update({audit_id: Path(str(entry.file_url)) for audit_id, entry in (batch.by_audit_id if batch else {}).items() if Path(str(entry.file_url)) != target})

    def original_text(version, locator):
        observed = resolve(Original(version, originals[version]).snapshot, locator)
        return "\n".join(observed.values) if observed.known else None

    versions = {*originals, *(source.file_version_id for source in proof.cited_sources())}
    versions.update(version for point in proof.proof_points() if isinstance(point, SupplyDefect) for version in point.checked_versions)
    rule_text = next(clause.text for clause in preset_rule("UAES", "U08").clauses if clause.id == item.clause_id)
    checked = ProofChecker.check_evidence(proof, target_version=target.name, allowed_versions=versions, rule_text=rule_text, text_reader=original_text)
    assert checked.ok, checked.errors
    return proof


@pytest.fixture(autouse=True)
def every_proof_is_sound(monkeypatch):
    """Whatever a clause here concludes, its proof passes the host verification."""
    call = Clause.__call__

    def checked(self, source, batch=None, **kwargs):
        item = call(self, source, batch, **kwargs)
        if item.proof is not None and source.suffix.lower() in {".xlsx", ".xlsm"}:
            verified(item, source, batch)
        return item

    monkeypatch.setattr(Clause, "__call__", checked)


def defects(proof):
    """The supplier's points: what the proof states as violated."""
    return [point for point in proof.proof_points() if not isinstance(point, UnreadGap)]


def complete(proof):
    """No point is left open: every listed repair is the whole of it."""
    return not [point for point in proof.proof_points() if isinstance(point, UnreadGap)]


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


@pytest.mark.parametrize(
    ("step", "first_action", "second_action", "first", "child", "expected", "count"),
    [
        ("3.卷绕", "设备点检", "上料", "卷绕机", None, "PASS", 1),
        ("3.卷绕", "设备点检", "上料", None, "卷绕机", "NG", 1),
        ("3.手工包装", "人工目视检查", "自动清洗", "/", None, "NG", 1),
        ("3-1", "安装模具", "冲压", "电动叉车", None, "NG", 2),
    ],
)
def test_resource_inheritance_needs_one_named_step(tmp_path, step, first_action, second_action, first, child, expected, count):
    from audit.checkers.uaes.U08.checker import clause_1

    book = Workbook()
    sheet = book.active
    sheet.title = "控制计划"
    sheet.append(("工序号", "过程名称操作描述", "设备/工装", "评价/测量技术"))
    sheet.append((step, first_action, first, "目视"))
    sheet.append((None, second_action, child, "量规"))
    sheet.merge_cells("A2:A3")
    source = tmp_path / "控制计划.xlsx"
    book.save(source)
    item = clause_1(source)
    assert item.status == expected and item.proof.scope.total == count
    sites = {s.locator.cell for s in item.proof.cited_sources() if s.locator.kind == "xlsx_cell"}
    assert ({"A2", "C2"} if count == 1 else {"B3", "C3"}) <= sites


def test_distinct_operations_survive_shared_name_and_repeated_number_on_another_sheet(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_1

    book = Workbook()
    book.active.title = "控制计划"
    book.create_sheet("续页控制计划")
    for sheet in book:
        sheet.append(("工序号", "工序名称/操作描述", "设备/工装", "评价/测量技术"))
        sheet.append(("10", "冲压", "冲床", "量规"))
        sheet.append((0, None, "冲床", "量规"))
        sheet.merge_cells("B2:B3")
    book.active.append(("20.清洗", None, None, "目视"))
    book.worksheets[1]["C3"] = None
    source = tmp_path / "控制计划.xlsx"
    book.save(source)
    item = clause_1(source)
    assert item.status == "NG" and item.proof.scope.total == 5
    sites = {(s.locator.sheet, s.locator.cell) for s in item.proof.cited_sources() if s.locator.kind == "xlsx_cell"}
    assert {("续页控制计划", cell) for cell in ("A3", "B2", "C3")} | {("控制计划", "A4"), ("控制计划", "C4")} <= sites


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
        assert (result.status, result.priority, result.checks_performed) == ("UNABLE", "P1", None)
        assert result.proof is not None and result.evidence is not None and result.evidence.used == "none" and result.evidence.sources == ()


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
    locations = {(ref.file_version_id, ref.locator.cell) for ref in item.evidence.sources if ref.locator.kind == "xlsx_cell"}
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


def test_resource_text_in_a_data_row_cannot_create_a_header(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_1

    rows = [("工序名称/操作描述", "评价/测量技术", "备注"), ("磨削", "目视", "生产设备"), ("车削", "量规", "车床")]
    plan = _submit_workbook(tmp_path / "plan.xlsx", [("控制计划", rows)])
    assert clause_1(plan).status == "NG"


def test_production_heading_sharing_the_first_column_is_not_reported_as_absent(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_1

    for heading in ("机器/装置/夹具/工装", "设备/工装"):
        rows = [("", "", heading), ("工序名称/操作描述", "评价/测量技术", "生产设备"), ("清洗", "目视", None), ("车削", "量规", "车床")]
        item = clause_1(_submit_workbook(tmp_path / "plan.xlsx", [("控制计划", rows)]))
        assert item.status == "NG"
        assert "未另设该类生产资源列" in item.suggestions and "表头没有标为" not in item.suggestions
        (point,) = defects(item.proof)
        assert "是同一列" in point.observation and "未见" not in point.observation
        # The first way's column is named by its kind, not by a heading the original may not use.
        assert "“机器/装置/夹具/工装”" not in point.observation


def test_differing_header_contents_are_not_called_missing_cells(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_6

    rows = [("零件名称", "弹簧", "零件名称", "压簧"), ("零件号", "TX-42"), ("控制计划编号", "CP-001"), ("供应商名称", "某公司"), ("供应商代码", "S01")]
    rows += [("编制人", "张三"), ("版本号", "A"), ("创建日期", "2026-05-22"), ("工序名称/操作描述", "评价/测量技术"), ("铆接", "量规")]
    item = clause_6(_submit_workbook(tmp_path / "plan.xlsx", [("控制计划", rows), ("变更履历", [("日期", "变更内容"), ("2026-05-22", "初版")])]))
    assert item.status == "NG"
    assert "零件名称（多处写有不同内容）" in item.suggestions
    assert "没有字段格" not in item.suggestions and "补齐" not in item.suggestions


def test_differing_plan_numbers_are_not_called_unfilled(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_6

    rows = [("零件名称", "弹簧"), ("零件号", "TX-42"), ("控制计划编号", "CP-A01", "控制计划编号", "CP-A02"), ("供应商名称", "某公司"), ("供应商代码", "S01")]
    rows += [("编制人", "张三"), ("版本号", "A"), ("创建日期", "2026-05-22"), ("工序名称/操作描述", "评价/测量技术"), ("铆接", "量规")]
    item = clause_6(_submit_workbook(tmp_path / "plan.xlsx", [("控制计划", rows), ("变更履历", [("日期", "变更内容"), ("2026-05-22", "初版")])]))
    assert item.status == "NG"
    assert "控制计划编号（多处写有不同内容）" in item.suggestions
    assert "视为未填）" not in item.suggestions and "补齐" not in item.suggestions


def test_independent_header_and_history_failures_are_retained_together(tmp_path):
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
    assert "独立表头字段未见以登记标签命名的字段格或视为未填" in item.suggestions
    assert "未读到变更履历；表头日期不能替代最后一条变更日期" in item.suggestions
    assert {"change-history", "header:编制人"} <= {point.point_id for point in defects(item.proof)}
    assert any(isinstance(point, SupplyDefect) and point.document == "图纸" for point in defects(item.proof))


def _submit_workbook(path, sheets):
    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets:
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    book.save(path)
    book.close()
    return path


def _same_round(**sources):
    from audit.contracts import AuditInput, GroupContextInput

    by_type = {kind: [AuditInput(audit_id=path.stem, file_url=str(path))] for kind, path in sources.items()}
    return GroupContextInput(by_doc_type=by_type, by_audit_id={item.audit_id: item for files in by_type.values() for item in files})


@pytest.mark.parametrize(("production_resource", "expected"), [(None, "NG"), ("车床", "UNABLE")])
def test_unreadable_continuation_does_not_erase_two_failed_resource_alternatives(tmp_path, production_resource, expected):
    from audit.checkers.uaes.U08.checker import clause_1

    header = ("工序名称/操作描述", "设备/工装", "评价/测量技术")
    plan = _submit_workbook(tmp_path / "plan.xlsx", [("生产控制计划", [header, ("机加工", production_resource, "量规")]), ("续页控制计划", [header])])
    item = clause_1(plan)
    assert item.status == expected
    assert "续页控制计划" in item.suggestions
    if expected == "NG":
        assert all(term in item.suggestions for term in ("机加工", "生产资源", "生产设备", "工装设备"))
        assert any(getattr(source.locator, "cell", None) == "B2" and source.excerpt == "" for source in item.evidence.sources)


def test_broken_drawing_keeps_independent_defects_and_cannot_prove_non_submission(tmp_path):
    from audit.checkers.uaes.U08.checker import clause_6

    plan = _submit_workbook(
        tmp_path / "plan.xlsx",
        [("生产控制计划", [("项目", "P-10"), ("零件号", "TX-42"), ("零件名称", "阀座"), ("工序名称/操作描述", "评价/测量技术"), ("机加工", "量规")])],
    )
    drawing = tmp_path / "drawing.xlsx"
    drawing.write_bytes(b"partial upload")
    item = clause_6(plan, _same_round(图纸=drawing))
    assert item.status == "NG" and not complete(item.proof)
    assert "图纸身份或日期核查未完成" in item.suggestions
    assert "独立表头字段未见以登记标签命名的字段格或视为未填" in item.suggestions and "未读到变更履历；表头日期不能替代" in item.suggestions
    assert not any(isinstance(point, SupplyDefect) for point in item.proof.proof_points()) and "未提交图纸" not in item.suggestions


@pytest.mark.parametrize("fault", ["unreadable-section", "unreadable-identity"])
@pytest.mark.parametrize("covered", [False, True])
def test_cross_document_gaps_survive_unreadable_independent_peer(tmp_path, fault, covered):
    from audit.checkers.uaes.U08.checker import clause_7, clause_8

    part = ("零件号", "TX-42")
    operation = "抛丸" if covered else "机加工"
    header = ("工序名称/操作描述", "评价/测量技术", "产品特性", "规格/描述", "特殊特性")
    row = (operation, "量规", "孔径", "30±0.1" if covered else "31±0.1", "SC")
    plan = _submit_workbook(tmp_path / "plan.xlsx", [("生产控制计划", [part, header, row])])
    pfd = _submit_workbook(tmp_path / "flow.xlsx", [("流程图", [part, ("过程描述", "产品特性", "特殊特性"), ("抛丸", "孔径 30±0.1", "SC")])])
    fmea_rows = [part, ("说明", "未取得表格")] if fault == "unreadable-section" else [("说明", "无件号")]
    fmea = _submit_workbook(tmp_path / "risk.xlsx", [("PFMEA", fmea_rows)])
    pgqp1 = _submit_workbook(
        tmp_path / "purchase.xlsx",
        [
            (
                "PGQP1",
                [
                    part,
                    ("Process/工艺", "Description/描述"),
                    (operation, "记录"),
                    ("3.Special requirements",),
                    ("Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"),
                    ("孔径", row[3], "量规"),
                ],
            )
        ],
    )
    batch = _same_round(**{"过程流程图": pfd, "潜在过程失效模式及后果分析": fmea, "E12": pgqp1})
    for check, expected_value in ((clause_7, "抛丸"), (clause_8, "孔径 30±0.1")):
        item = check(plan, batch)
        assert item.status == ("UNABLE" if covered else "NG"), item.suggestions
        # A proved flow defect must not hide an independent PFMEA gap.
        assert "PFMEA" in item.suggestions and "需人工复核" in item.suggestions
        if not covered:
            assert not complete(item.proof)
            assert expected_value in item.suggestions
            assert "工序名称/操作描述中未读到以下工序" in item.suggestions or "配对不上" in item.suggestions
            assert any(source.file_version_id == "flow" and source.excerpt == expected_value for source in item.evidence.sources)


@pytest.mark.parametrize("name", ["不合格品处理", "仅目视检查", "Notching"])
def test_identical_operation_names_match_and_unread_pfmea_stays_open(tmp_path, name):
    from audit.checkers.uaes.U08.checker import clause_7

    part = ("零件号", "TX-42")
    plan = _submit_workbook(tmp_path / "plan.xlsx", [("生产控制计划", [part, ("工序名称/操作描述", "评价/测量技术", "产品特性"), (name, "目视", "外观")])])
    pfd = _submit_workbook(tmp_path / "flow.xlsx", [("流程图", [part, ("过程描述", "产品特性", "特殊特性"), (name, "外观", "/")])])
    fmea = _submit_workbook(tmp_path / "risk.xlsx", [("PFMEA", [part, ("说明", "未取得表格")])])
    pgqp1 = _submit_workbook(tmp_path / "purchase.xlsx", [("PGQP1", [part, ("Process/工艺", "Description/描述"), (name, "记录")])])
    item = clause_7(plan, _same_round(**{"过程流程图": pfd, "潜在过程失效模式及后果分析": fmea, "E12": pgqp1}))
    assert item.status == "UNABLE", item.suggestions
    assert "PFMEA" in item.suggestions
    assert not defects(item.proof)
    assert "未能按单个工序比对" not in item.suggestions

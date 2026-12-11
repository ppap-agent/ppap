"""Whether a PFMEA cell cites lessons learned: the word alone is not a citation, a named source is."""

import pytest
from audit.checker_lib.uaes.fmea import Rows


@pytest.mark.parametrize(
    ("text", "cited"),
    [("经验教训：参考F01R10Y776 8D报告", True), ("Lessons learned: 2023 customer complaint #A12", True), ("经验教训 Lessons Learned", False)],
)
def test_the_clause_word_itself_cites_lessons_learned_when_it_names_a_source(text, cited):
    assert (Rows.lesson(text) is not None) is cited


@pytest.mark.parametrize(
    ("citation", "status"),
    [("经验教训：参考 TS-95 工单中的压接开裂投诉", "PASS"), ("经验教训：参考以往经验", "UNABLE"), ("技术资料附件", "NG")],
)
def test_a_revision_record_does_not_replace_the_concrete_citation(tmp_path, citation, status):
    from audit.checkers.uaes.U07.checker import require_citation_and_record
    from openpyxl import Workbook

    path = tmp_path / "unfamiliar-layout.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "修订记事"
    sheet["C8"] = citation
    for col, (header, value) in enumerate(zip(("版本号", "修改日期", "修改内容", "修改人"), ("B", "2026-03-11", "更新工序", "王工")), start=2):
        sheet.cell(12, col, header)
        sheet.cell(13, col, value)
    book.save(path)
    book.close()
    result = require_citation_and_record(path)
    assert result.status == status, result.suggestions
    assert any(getattr(s.locator, "cell", None) == "D13" and s.excerpt == "更新工序" for s in result.evidence.sources)


@pytest.mark.parametrize(
    ("rating", "effect", "risk", "owner_and_date", "expected", "finding"),
    [
        (9, "安全", 360, "王工 2026-05-01", "PASS", "RPN均等于"),
        (9, "安全", 360, "2026-05-01", "NG", "没有写责任人"),
        (9, "安全", 359, "王工 2026-05-01", "NG", "RPN 写的是 359"),
        (12, "#VALUE!", 480, "王工 2026-05-01", "NG", "初始S实际为「12」"),
        (4.5, "轻微外观", 180, "王工 2026-05-01", "NG", "为整数"),
        (9, "#VALUE!", 360, "王工 2026-05-01", "UNABLE", "失效后果"),
    ],
)
def test_risk_calculation_and_same_row_action_obligations(tmp_path, rating, effect, risk, owner_and_date, expected, finding):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from openpyxl import Workbook

    path = tmp_path / "another-layout.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA A"
    labels = ("潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测\nDetect", "RPN", "建议措施", "责任人/目标完成日期")
    values = ("变形", effect, "装夹偏移", rating, 4, 10, "无探测措施", risk, "增加定位肩", owner_and_date)
    for col, (label, value) in enumerate(zip(labels, values, strict=True), start=4):
        sheet.cell(4, col, label)
        sheet.cell(9, col, value)
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == expected, result.suggestions
    assert finding in result.suggestions


@pytest.mark.parametrize("role", ["过程流程图", "流程图", "PROCESS_FLOW_CHART", "T09", "PFD", "过程流程图（PFD）"])
@pytest.mark.parametrize(
    ("counterpart_step", "operation", "expected"),
    [("57.1", "压接", "PASS"), ("57", "清洗", "UNABLE"), ("570", "压接", "PASS")],
)
def test_operation_number_alone_is_not_the_process_witness(tmp_path, counterpart_step, operation, expected, role):
    from audit.checkers.uaes.U07.checker import cover_by_number_and_name
    from audit.contracts import AuditInput, GroupContextInput
    from openpyxl import Workbook

    def save(filename, title, labels, values):
        path = tmp_path / filename
        book = Workbook()
        sheet = book.active
        sheet.title = title
        sheet.append(labels)
        sheet.append(values)
        book.save(path)
        book.close()
        return path

    flow = save("flow.xlsx", "过程流程图", ("STP工序号", "过程描述\nProcess description"), ("57", "压接"))
    pfmea = save(
        "analysis.xlsx",
        "PFMEA A",
        ("工序号", "项目/功能", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"),
        (counterpart_step, operation, "接头脱出", "定位失误", 8, 3, 4),
    )
    item = AuditInput(audit_id="flow", file_url=str(flow))
    batch = GroupContextInput(by_audit_id={item.audit_id: item}, by_doc_type={role: [item]})
    result = cover_by_number_and_name(pfmea, batch)
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("step", "operation"), [("57", "压接"), ("99", "焊接")])
def test_a_flow_review_record_cannot_supply_the_operations_for_pfmea(tmp_path, step, operation):
    from audit.checkers.uaes.U07.checker import cover_by_number_and_name
    from audit.contracts import AuditInput, GroupContextInput
    from openpyxl import Workbook

    pfmea = tmp_path / "analysis.xlsx"
    book = Workbook()
    book.active.title = "PFMEA"
    book.active.append(["工序号", "项目/功能", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"])
    book.active.append(["57", "压接", "接头脱出", "定位失误", 8, 3, 4])
    book.save(pfmea)
    book.close()

    record = tmp_path / "review.xlsx"
    book = Workbook()
    book.active.title = "流程图评审记录"
    book.active.append(["STP工序号", "过程描述\nProcess description", "评审意见"])
    book.active.append([step, operation, "旧版工序，不再适用"])
    book.save(record)
    book.close()
    peer = AuditInput(audit_id="review", file_url=str(record))
    result = cover_by_number_and_name(pfmea, GroupContextInput(by_audit_id={peer.audit_id: peer}, by_doc_type={"流程图评审记录": [peer]}))
    assert result.status == "NA", result.suggestions


def test_cannot_hide_an_absent_feature_list_with_an_unreadable_classification_picture(tmp_path):
    from audit.checkers.uaes.U07.checker import cover_by_identity_and_keys
    from audit.contracts import AuditInput, GroupContextInput
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image
    from PIL import Image as Raster

    path = tmp_path / "analysis.xlsx"
    picture = tmp_path / "annotation.png"
    Raster.new("RGB", (20, 20), "white").save(picture)
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["项目/功能", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"])
    sheet.append(["压接", "接头脱出", "定位失误", 8, 3, 4])
    sheet.add_image(Image(picture), "G2")
    book.save(path)
    book.close()

    peer = tmp_path / "other.xlsx"
    book = Workbook()
    book.save(peer)
    book.close()
    undisclosed = AuditInput(audit_id="unknown-source", file_url=str(peer))
    for roles in ({}, {" ": [undisclosed]}, {"Unknown": [undisclosed]}, {"未知类型": [undisclosed]}):
        group = GroupContextInput(by_audit_id={undisclosed.audit_id: undisclosed}, by_doc_type=roles)
        control = cover_by_identity_and_keys(path, group)
        assert control.status == "UNABLE", control.suggestions
        assert all(point.kind != "supply_defect" for point in control.proof.proof_points())
    result = cover_by_identity_and_keys(path)
    assert result.status == "NG", result.suggestions
    assert "未提交独立特殊特性清单" in result.suggestions
    assert any(p.kind == "supply_defect" and p.mode == "missing" for p in result.proof.proof_points())


@pytest.mark.parametrize(("role", "expected"), [("Unknown", "UNABLE"), ("T09", "UNABLE"), ("PFD", "UNABLE"), ("流程图评审记录", "NA"), ("图纸", "NA")])
def test_unreadable_peer_only_excludes_absence_if_it_could_be_a_process_flow(tmp_path, role, expected):
    from audit.checkers.uaes.U07.checker import cover_by_number_and_name
    from audit.contracts import GroupContextInput
    from openpyxl import Workbook

    path = tmp_path / "pfmea.xlsx"
    book = Workbook()
    book.active.title = "PFMEA"
    book.save(path)
    book.close()
    item = cover_by_number_and_name(path, GroupContextInput(unavailable_files={"peer": role}))
    assert item.status == expected


def test_without_a_cause_column_item_six_is_reported_unchecked(tmp_path):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from openpyxl import Workbook

    path = tmp_path / "no-cause-column.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA A"
    labels = ("潜在失效模式", "潜在失效后果", "严重度", "频度", "探测度", "探测\nDetect", "RPN", "建议措施", "责任人/目标完成日期")
    values = ("变形", "安全", 9, 4, 10, "无探测措施", 360, "增加定位肩", "王工 2026-05-01")
    for col, (label, value) in enumerate(zip(labels, values, strict=True), start=4):
        sheet.cell(4, col, label)
        sheet.cell(9, col, value)
    book.save(path)
    book.close()
    result = compare_row_values(path)
    # Every row is scored, but with no cause column no row was checked as a failure-cause row.
    assert result.status == "PASS", result.suggestions
    assert "第6项未核对" in result.suggestions
    assert "无空白或占位" not in result.suggestions

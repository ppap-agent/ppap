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
        (9, "安全", 360, "2026年5月1日", "NG", "没有写责任人"),
        (9, "安全", 360, "N/A，2026年5月", "NG", "没有写责任人"),
        (9, "安全", 360, "2026年5月1日 王工", "PASS", "RPN均等于"),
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


@pytest.mark.parametrize(
    ("caption", "extra", "missing"),
    [
        ("Recommended By", ["Actual Completion Date"], {"建议措施", "目标日期"}),
        ("建议措施", ["实际完成日期", "目标完成日期"], set()),
        ("建议措施", ["目标完成日期", "目标完成日期"], {"目标日期"}),
    ],
)
def test_planned_actions_need_unambiguous_original_columns(tmp_path, caption, extra, missing):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Met, Undetermined
    from openpyxl import Workbook

    path = tmp_path / "followup.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", caption, "责任人", *extra])
    sheet.append(["裂纹", "安全", "压力过大", 9, 2, 3, 54, "陈工" if caption == "Recommended By" else "加装限位", "王工", *(["2027-01-12"] * len(extra))])
    book.save(path)
    book.close()
    proof = compare_row_values(path).proof
    actions = [out for out in proof.outcomes if isinstance(out, Met) and (out.point_id or "").endswith("/risk-action")]
    assert {out.gap.scope_label for out in proof.outcomes if isinstance(out, Undetermined)} & {"目标日期", "建议措施", "责任人"} == missing
    if missing:
        assert not actions
    else:
        (action,) = actions
        assert {s.locator.cell for s in action.witnesses} & {"J2", "K2"} == {"K2"}


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_high_risk_and_implemented_action_have_distinct_same_row_witnesses(tmp_path):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Met, Violated
    from openpyxl import Workbook

    path = tmp_path / "actions.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "建议措施", "责任人", "目标完成日期", "采取的措施", "S′", "O′", "D′", "RPN′", "探测\nDetect"])
    sheet.append(["划伤", "轻微外观", "装夹偏移", 4, 4, 7, 112, "增加限位", "王工", "2027-01-12", "已加限位", 4, 2, 4, 32, "人工抽检"])
    sheet.append(["凹痕", "轻微外观", "压力过大", 4, 4, 7, 112, "调整压力", "", "2027-02-12", "", 4, 2, 4, 32, "人工抽检"])
    book.save(path)
    book.close()
    proof = compare_row_values(path).proof
    witnesses = [{s.locator.cell for s in out.witnesses} for out in proof.outcomes if isinstance(out, Met)]
    assert any({"H2", "I2", "J2"} <= sites and ("G2" in sites or {"D2", "E2", "F2"} <= sites) for sites in witnesses)
    assert any({"K2", "L2", "M2", "N2"} <= sites for sites in witnesses)
    # A second printed product proves neither an implemented action nor an owner.
    assert any({"O3", "L3", "M3", "N3"} <= sites for sites in witnesses)
    assert not any(sites & {"I3", "K3"} for sites in witnesses)
    (defect,) = (out.defect for out in proof.outcomes if isinstance(out, Violated))
    assert "责任人" in defect.requirement and "I3" in {s.locator.cell for s in defect.sources}


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(
    ("column", "printed", "detection", "mismatch"),
    [("RPN", 126, 8, True), ("RPN", 126, "=A10", False), ("RPN", 126, 7, True), ("AP", "H", 7, True)],
    ids=["both-high", "uncalculated", "only-print-high", "only-print-high-ap"],
)
def test_printed_high_risk_requires_action_independently_of_calculation(tmp_path, column, printed, detection, mismatch):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Undetermined, UnreadGap, Violated
    from openpyxl import Workbook

    path = tmp_path / "declared-risk.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", column, "建议措施", "责任人/目标完成日期", "采取的措施"])
    sheet.append(["表面破损", "报废", "压力过高", 7, 2, detection, printed, "无", "", "无"])
    book.save(path)
    book.close()
    proof = compare_row_values(path).proof
    defects = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    (action,) = [d for d in defects if "建议措施" in d.requirement]
    sites = {s.locator.cell for s in action.sources}
    assert {"H2", "I2"} <= sites
    assert "G2" in sites or (detection == 8 and {"D2", "E2", "F2"} <= sites)
    assert any(isinstance(out, Undetermined) and isinstance(out.gap, UnreadGap) and "公式" in out.gap.reason for out in proof.outcomes) == isinstance(detection, str)
    assert len(defects) == 1 + mismatch
    if mismatch:
        (calculation,) = (d for d in defects if column in d.requirement)
        assert {s.locator.cell for s in calculation.sources} == {"D2", "E2", "F2", "G2"}


@pytest.mark.parametrize("heading", ["Sev’", "Sev‘", "Sev″", "Severe Impact", "S′", "严重度′", "Ｓｅｖ＇"])
def test_native_rating_needs_an_initial_heading_not_a_matching_prefix(tmp_path, heading):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", heading, "频度", "探测度", "探测控制", "RPN"])
    sheet.append(["划伤", "轻微外观", "工装磨损", 2, 4, 4, "人工抽检", 32])
    path = tmp_path / "ratings.xlsx"
    book.save(path)
    book.close()
    item = compare_row_values(path)
    assert item.status == "UNABLE"
    assert {check.field for check in item.proof.target_checks} == {"初始O", "初始D"}


@pytest.mark.parametrize("separator", ["实施的措施", "対策結果", "Ａｃｔｉｏｎ　Ｒｅｓｕｌｔｓ"])
def test_initial_ratings_exclude_class_marks_and_the_next_rating_group(tmp_path, separator):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Violated
    from openpyxl import Workbook

    path = tmp_path / "ratings.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "Severity", "Occurrence", "Ｄ", "RPN", "类别", separator, "S", "O", "D", "RPN"])
    sheet.append(["划伤", "轻微外观", "工装磨损", 4, 3, 4, 49, "S", "已落实", 4, 2, 4, 32])
    sheet.append(["磨损", "配合异常", "振动", 4, 3, 4, 48, "SC", "已落实", 4, 2, 4, 32])
    book.save(path)
    book.close()
    proof = compare_row_values(path).proof
    assert {check.locator.cell for check in proof.target_checks} == {"D2", "E2", "F2", "D3", "E3", "F3"}
    (defect,) = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    assert {s.locator.cell for s in defect.sources} == {"G2", "D2", "E2", "F2"}


def test_revision_compares_priorities_even_when_the_product_moves_the_other_way(tmp_path):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Violated
    from openpyxl import Workbook

    path = tmp_path / "revision.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "AP", "实施的措施", "S′", "O′", "D′", "RPN′", "AP′"])
    sheet.append(["划伤", "轻微外观", "工装磨损", 4, 4, 4, 64, "L", "已加防护罩", 4, 8, 1, 32, "M"])
    sheet.append(["磨损", "配合异常", "振动", 4, 8, 1, 32, "M", "已定位", 4, 4, 4, 64, "L"])
    book.save(path)
    book.close()
    proof = compare_row_values(path).proof
    (increase,) = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    assert "AP" in increase.requirement and {source.locator.cell for source in increase.sources} == {"H2", "I2", "N2"}


def test_missing_initial_score_does_not_cancel_checks_after_an_action(tmp_path):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Violated, outcome_sources
    from openpyxl import Workbook

    path = tmp_path / "post-action.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "采取的措施", "Detail No.", "S", "O", "D"])
    sheet.append(["不平", "轻微外观", "夹具松动", 3, None, 7, None, "已加强点检", 3, 3, 2, 13])
    book.save(path)
    book.close()
    defects = [out for out in compare_row_values(path).proof.outcomes if isinstance(out, Violated)]
    cells = {source.locator.cell for d in defects for source in outcome_sources(d)}
    assert cells >= {"E2", "L2"} and "I2" not in cells


@pytest.mark.parametrize(
    ("role", "counterpart_step", "operation", "expected"),
    [
        *((role, "57.1", "压接", "PASS") for role in ("过程流程图", "流程图", "PROCESS_FLOW_CHART", "T09", "PFD", "过程流程图（PFD）")),
        ("过程流程图", "57", "清洗", "NG"),
        ("过程流程图", "570", "压接", "PASS"),
    ],
)
def test_operation_number_alone_is_not_the_process_witness(tmp_path, role, counterpart_step, operation, expected):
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


@pytest.fixture
def check_attached_flow(tmp_path, frozen_uaes_proofs):
    from audit.checkers.uaes.U07.checker import cover_by_number_and_name
    from audit.contracts import AuditInput, GroupContextInput
    from openpyxl import Workbook

    path = tmp_path / "pfmea.xlsx"
    book = Workbook()
    book.active.title = "PFMEA"
    book.active.append(("零件号", "AB12"))
    book.active.append(("工序号", "项目/功能", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"))
    book.active.append(("57", "压接", "接头脱出", "定位失误", 8, 3, 4))
    book.save(path)

    def check(plan):
        peer = AuditInput(audit_id="peer", file_url=str(plan))
        return cover_by_number_and_name(path, GroupContextInput(by_audit_id={"peer": peer}, by_doc_type={"控制计划": [peer]}))

    return check


@pytest.mark.parametrize(("title", "part", "expected"), [("过程流程图", "AB12", "PASS"), ("附件", "AB12", "PASS"), ("PFD", "CD34", "UNABLE"), ("流程图评审记录", "AB12", "NA")])
def test_only_the_attached_flow_sheet_can_supply_operations(tmp_path, check_attached_flow, title, part, expected):
    from openpyxl import Workbook

    plan = tmp_path / "plan.xlsx"
    book = Workbook()
    book.active.title = "控制计划"
    for sheet, step, process in ((book.active, "60", "打磨"), (book.create_sheet(title), "57", "压接")):
        if sheet.title == "附件":
            sheet.append(("Process flow chart",))
        sheet.append(("零件号", part))
        sheet.append(("STP工序号", "过程描述\nProcess description"))
        sheet.append((step, process))
    book.save(plan)
    item = check_attached_flow(plan)
    assert item.status == expected, item.suggestions
    if expected == "PASS":
        assert {s.locator.sheet for s in item.proof.cited_sources() if s.file_version_id == "peer"} == {title}


@pytest.mark.parametrize(("part", "shared_page", "expected"), [("AB12", False, "PASS"), ("CD34", False, "UNABLE"), ("AB12", True, "PASS")])
def test_only_the_attached_flow_section_can_supply_a_chart_step(tmp_path, check_attached_flow, part, shared_page, expected):
    import fitz

    plan = tmp_path / "plan.pdf"
    with fitz.open() as doc:
        chart, control = ("Process flow chart", "57", "压接"), ("Control plan", "60", "打磨")
        for index, (title, step, operation) in enumerate((chart, control) if shared_page else (control, chart)):
            page = doc[0] if shared_page and index else doc.new_page()
            top = 270 if shared_page and index else 0
            page.insert_text((20, top + 32), title)
            page.insert_text((20, top + 70), f"Part Number: {part if title == chart[0] else 'XY56'}")
            for x in (20, 115, 300):
                page.draw_line((x, top + 90), (x, top + 154))
            for y in (90, 122, 154):
                page.draw_line((20, top + y), (300, top + y))
            page.insert_text((30, top + 107), "Step")
            page.insert_text((130, top + 107), "Operation description")
            page.insert_text((30, top + 138), step)
            page.insert_text((130, top + 138), operation, fontname="china-s")
        doc.save(plan)
    item = check_attached_flow(plan)
    assert item.status == expected, item.suggestions
    if expected == "PASS":
        assert {s.locator.page for s in item.proof.cited_sources() if s.file_version_id == "peer"} == {1 if shared_page else 2}


@pytest.mark.parametrize("title", ["Process flow chart", "过程流程图 Process flow chart V3", None])
def test_attached_scan_needs_the_route_not_just_labels(tmp_path, check_attached_flow, title):
    from types import SimpleNamespace

    import fitz
    from audit.engine.runtime import bind_runtime
    from audit.tools.scan_transcription import FailedPage, Manifest, ScanPair, TranscribedPage
    from documents.excel import load_excel_workbook

    plan = tmp_path / "plan.pdf"
    with fitz.open() as document, fitz.open() as image:
        page = image.new_page()
        page.insert_text((40, 40), title or "Process flow chart", fontname="china-s")
        page.insert_text((40, 100), "57. Crimp")
        document.new_page().insert_image(page.rect, stream=page.get_pixmap().tobytes("png"))
        document.new_page().insert_text((40, 40), "Control plan")
        document.save(plan)
    if title:
        words = {"title": title, "header": [{"label": "57. Crimp", "value": ""}], "tables": []}
        pair = ScanPair(rotation=0, dpis=(150, 200), readings=(words, words))
        scan = Manifest((TranscribedPage(1, pair, (), ()),))
    else:
        scan = Manifest(failed=(FailedPage(1, "model_failed:timeout"),))
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(plan), scan), load_workbook_auto=lambda f: load_excel_workbook(f.location))
    with bind_runtime(runtime):
        item = check_attached_flow(plan)
    assert item.status == "UNABLE" and bool(item.proof.execution_gap) == (title is None)
    assert any(site.file_version_id == "peer" and site.locator.page == 1 for gap in item.proof.scope.unread for site in gap.sources)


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
    # A complete score tuple cannot establish coverage of every failure cause.
    assert result.status == "UNABLE", result.suggestions
    assert "第6项未核对" in result.suggestions
    assert "无空白或占位" not in result.suggestions


def test_frozen_scoring_criteria_change_independently_of_the_original(tmp_path):
    from dataclasses import replace

    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.contracts import GroupContextInput, RuleInput
    from audit.presets import preset_clause_text
    from openpyxl import Workbook

    path = tmp_path / "ratings.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测控制", "RPN", "采取的措施"])
    sheet.append(["划伤", "轻微外观", "工装磨损", 4, 4, 4, "人工抽检", 64, "无"])
    book.save(path)
    book.close()
    text = preset_clause_text("UAES", "PFMEA:2")

    def run(clause, rule):
        frozen = RuleInput(rule_id="U07", rules=[dict(id="PFMEA:2", rule_to_check=rule)])
        return clause(path, GroupContextInput(rules_by_id={path.name: frozen}))

    assert run(compare_row_values, text).status == "PASS"
    for old, new in (("初始 S ≥ 9", "初始 S ≥ 8"), ("RPN＞100", "RPN＞120"), ("相同控制条件", "相同工序"), ("人工抽检却 D≤3", "人工抽检却 D≤4")):
        assert run(compare_row_values, text.replace(old, new)).status == "ERR"
    assert run(compare_row_values, text.replace("黑色涂抹遮挡块", "空白栏")).status == "ERR"
    assert run(compare_row_values, text + "\n\n试制件只查严重度。").status == "ERR"
    changed = replace(compare_row_values, obligations=replace(compare_row_values.obligations, manual_sample_max=4))
    assert run(changed, text).status == "ERR"
    updated = run(changed, text.replace("人工抽检却 D≤3", "人工抽检却 D≤4"))
    assert updated.status == "NG" and "D=4≤4" in updated.suggestions


@pytest.mark.parametrize(("field", "before", "after"), [("RPN", 64, 84), ("AP", "L", "H")])
def test_revised_print_contradicts_the_ratings_and_increases_the_declared_risk(tmp_path, field, before, after):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Violated, outcome_sources
    from openpyxl import Workbook

    path = tmp_path / "revision.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", field, "实施的措施", "S′", "O′", "D′", field + "′"])
    sheet.append(["划伤", "轻微外观", "工装磨损", 4, 4, 4, before, "已加防护罩", 4, 3, 3, after])
    book.save(path)
    book.close()

    proof = compare_row_values(path).proof
    defects = [{source.locator.cell for source in outcome_sources(out)} for out in proof.outcomes if isinstance(out, Violated)]
    # 4×3×3 = 36 (AP L). The printed value independently exceeds the initial value.
    assert any({"I2", "J2", "K2", "L2"} <= sites for sites in defects)
    assert any({"G2", "H2", "L2"} <= sites for sites in defects)


@pytest.fixture
def scanned_ratings(tmp_path, monkeypatch):
    """Supply located observations at the scan boundary, without opening a PDF or invoking OCR."""
    from types import SimpleNamespace

    from audit.checker_lib.uaes.evidence import OriginalReads
    from audit.checker_lib.uaes.risk_analysis_rules import SCORE_RULES
    from audit.checker_lib.uaes.tables import ScanSheet, TableFacts
    from audit.contracts import AuditInput, GroupContextInput
    from audit.engine.rule_engine import RuleContext
    from audit.kernel.risk_analysis import compare_row_values
    from audit.models import PdfPage
    from documents.original import Original
    from documents.pdf import PdfSpec
    from openpyxl import Workbook
    from openpyxl.cell import MergedCell

    doc = Original("scan", tmp_path / "analysis.pdf")
    target = AuditInput(audit_id="scan", file_url=str(doc.path))
    scope = RuleContext(None, None, file_version_id="scan")
    facts = TableFacts(scope, OriginalReads(doc), "", None, {"scan": (doc, PdfSpec())})
    read = Rows(doc, GroupContextInput(by_audit_id={"scan": target}), facts)
    monkeypatch.setattr(facts, "unread_pages", lambda item: [])

    def check(*actions, initial="RPN", revised="RPN", failure=None, separate_causes=False, without_crop=()):
        book = Workbook()
        scope.bind_workbook(book, "scan")
        sheet = book.active
        sheet.append(["失效模式", "失效原因", "失效后果", "预防控制", "探测控制", "严重度", "频度", "探测度", initial, "采取的措施", "S", "O", "D", revised])
        sheet.append(["划伤", "刮擦", "轻微外观", "物理防错", "人工抽检", "4", "4", "4", "64", *actions[0]])
        for action in actions[1:]:
            sheet.append([None] * 9 + list(action))
        shared = set(range(1, 10))
        if separate_causes:
            shared.remove(2)
            sheet.cell(3, 2).value = "工装振动"
        if len(actions) > 1:
            for col in shared:
                sheet.merge_cells(start_row=2, start_column=col, end_row=sheet.max_row, end_column=col)
        sites, observations = {}, {}
        for row in sheet:
            for cell in row:
                if isinstance(cell, MergedCell):
                    continue
                r, c = cell.row, cell.column
                bottom = sheet.max_row if r == 2 and c in shared else r
                sites[r, c] = PdfPage(page=1, region=(20 * (c - 1), 20 * (r - 1), 20 * c, 20 * bottom))
                observations[r, c] = (cell.value, cell.value)
        panel = ScanSheet(scope, sheet, 1, sites, observations, without_crop=set(without_crop))
        printed = {site: sheet.cell(*key).value for key, site in sites.items()}
        page = SimpleNamespace(pair=SimpleNamespace(grids=(True,)), reread_cell=lambda path, source: failure or printed[source.locator])
        monkeypatch.setattr(facts, "scan_sheets", lambda: (panel,))
        monkeypatch.setattr(facts, "transcribed_page", lambda version, number: page)
        monkeypatch.setattr("audit.tools.scan_transcription.crosscheck_cells", lambda path, version, pages, wanted: {site: printed[site] for site in wanted})
        return compare_row_values(read, SCORE_RULES), sites

    return check


def test_midrange_occurrence_and_low_detection_reminders_cover_each_applicable_row(tmp_path):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from openpyxl import Workbook

    path = tmp_path / "reminders.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "预防控制", "探测控制", "严重度", "频度", "探测度", "RPN", "采取的措施"])
    for row, control in enumerate(("无", "无预防控制", "未设预防措施", "No preventive controls", "无接触式防错"), 2):
        o, d = (row + 2 if row < 6 else 4), (4 if row == 2 else 2)
        sheet.append([f"划伤{row}", "轻微外观", "夹具偏移", control, "自动防错", 3, o, d, 3 * o * d, "无"])
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == "PASS", result.suggestions
    for reminder, applicable in (("无预防控制", range(2, 6)), ("复核探测度评分", range(3, 7))):
        notes = [text for text in result.proof.notes if reminder in text]
        assert [row for row in range(2, 7) if any(f"第{row}行" in text for text in notes)] == list(applicable)


def test_detail_text_cannot_supply_a_missing_risk_header(tmp_path):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from openpyxl import Workbook

    path = tmp_path / "header.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测控制", "备注", "AP", "采取的措施"])
    sheet.append(["划伤", "轻微外观", "工装磨损", 4, 4, 4, "人工抽检", "不采用 RPN", "L", "无"])
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == "PASS", result.suggestions


@pytest.mark.parametrize(("revised", "expected"), [("N/A", "PASS"), (18, "NG")])
def test_no_action_exempts_blank_revised_scores_but_not_a_printed_equation(tmp_path, revised, expected):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from openpyxl import Workbook

    path = tmp_path / "revisions.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测控制", "RPN", "Ｓ ＇", "O’", "D′", "RPN'"])
    row = ["划伤", "轻微外观", "工装磨损", 2, 4, 4, "人工抽检", 32]
    if revised == "N/A":
        sheet.insert_cols(9)
        sheet.cell(1, 9, "采取的措施")
        sheet.append([*row, "无", "N/A", "/", "无", revised])
    else:
        sheet.append([*row, 2, 4, 4, revised])
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == expected, result.suggestions


def test_obscured_action_leaves_applicability_unknown_even_with_revised_ratings(scanned_ratings):
    from audit.proofs import Undetermined

    proof, sites = scanned_ratings(("■", "3", "8", "8", "192"))
    assert proof.status == "UNABLE"
    assert any(source.locator == sites[2, 10] for out in proof.outcomes if isinstance(out, Undetermined) for source in out.gap.sources)


def test_revision_reread_timeout_keeps_the_failure_and_the_revised_cell(scanned_ratings):
    from audit.proofs import ReadFailure, Undetermined, Violated

    proof, sites = scanned_ratings(("已加防护罩", "11", "3", "3", "36"), failure=ReadFailure.TIMEOUT)
    gaps = [out.gap for out in proof.outcomes if isinstance(out, Undetermined)]
    assert any(gap.failure == ReadFailure.TIMEOUT and sites[2, 11] in {source.locator for source in gap.sources} for gap in gaps)
    assert not any(isinstance(out, Violated) for out in proof.outcomes)


@pytest.mark.parametrize("separate_causes", [False, True])
def test_two_actions_sharing_one_initial_rating_are_checked_independently(scanned_ratings, separate_causes):
    from audit.proofs import Met, Violated, outcome_sources

    proof, sites = scanned_ratings(("已加防护罩", "4", "3", "3", "36"), ("已更换夹具", "4", "9", "3", "108"), separate_causes=separate_causes)
    for row in (2, 3):
        expected = {sites[row, col] for col in range(11, 15)}
        assert sum(isinstance(out, Met) and {s.locator for s in out.witnesses} == expected for out in proof.outcomes) == 1
    defects = [{source.locator for source in outcome_sources(out)} for out in proof.outcomes if isinstance(out, Violated)]
    assert any({sites[2, 9], sites[3, 10], sites[3, 14]} <= sources for sources in defects)
    assert all(sites[2, 10] not in sources and sites[2, 14] not in sources for sources in defects)


@pytest.mark.parametrize(("printed", "valid", "invalid"), [("32\n60", 2, 0), ("32\n65", 1, 1), ("32", 0, 0)])
def test_parallel_score_lines_need_independent_operands_even_behind_one_hidden_action(scanned_ratings, printed, valid, invalid):
    from audit.proofs import Met, Undetermined, Violated, outcome_sources

    proof, sites = scanned_ratings(("■", "4\n5", "2\n3", "4\n4", printed))
    operands = {sites[2, c] for c in range(11, 15)}
    grouped = [out for out in proof.outcomes if {s.locator for s in outcome_sources(out)} == operands]
    assert sum(isinstance(out, Met) for out in grouped) == valid
    assert sum(isinstance(out, Violated) for out in grouped) == invalid
    assert any(isinstance(out, Undetermined) for out in proof.outcomes)
    if invalid:
        assert any(isinstance(out, Violated) and "第2组" in out.defect.observation for out in grouped)


@pytest.mark.parametrize(("heading", "printed"), [("RPN", "32\n60"), ("AP", "H\nM")])
def test_parallel_revisions_cannot_use_an_unconfirmed_risk_column(scanned_ratings, heading, printed):
    from audit.proofs import Undetermined, outcome_sources

    proof, sites = scanned_ratings(("已加防护罩", "4\n5", "2\n3", "4\n4", printed), revised=heading, without_crop={(2, 14)})
    affected = [out for out in proof.outcomes if any(s.locator == sites[2, 14] for s in outcome_sources(out))]
    assert affected and all(isinstance(out, Undetermined) for out in affected)


@pytest.mark.parametrize(("heading", "printed"), [("RPN", "64"), ("行动优先级", "M")])
def test_only_the_revised_risk_header_is_legible(scanned_ratings, heading, printed):
    from audit.proofs import Undetermined, Violated, outcome_sources

    proof, sites = scanned_ratings(("已加防护罩", "4", "3", "3", printed), initial="■", revised=heading)
    defects = [{source.locator for source in outcome_sources(out)} for out in proof.outcomes if isinstance(out, Violated)]
    assert any({sites[2, c] for c in range(11, 15)} <= sources for sources in defects)
    assert all(not any(sites[2, c] in sources for c in range(6, 10)) for sources in defects)
    assert any(isinstance(out, Undetermined) for out in proof.outcomes)


@pytest.mark.parametrize(("parent", "last", "complete"), [("Action Results", "Det", True), ("Action Results", None, False), ("Process Controls", "Det", False)])
def test_split_results_heading_needs_an_action_and_a_complete_local_rating_group(parent, last, complete):
    from audit.checker_lib.uaes.fmea import _scan_score_layout
    from audit.checker_lib.uaes.tables import ScanSheet
    from audit.engine.rule_engine import RuleContext
    from openpyxl import Workbook

    sheet = Workbook().active
    sheet.append(["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", parent, None, None, None, None])
    sheet.append([None] * 6 + ["Action Taken", "Sev", "Occ", last, "RPN"])
    sheet.merge_cells("A1:A2")
    sheet.merge_cells("H1:K1")
    observed = {(cell.row, cell.column): (cell.value, cell.value) for row in sheet for cell in row if cell.value}
    layout = _scan_score_layout(ScanSheet(RuleContext(None, None), sheet, 1, {}, observed))
    assert layout.current["探测度"] == 5
    if complete:
        assert [layout.actions[key] for key in ("S'", "O'", "D'", "RPN'")] == [8, 9, 10, 11]
    else:
        assert not {"S'", "O'", "D'"} & layout.actions.keys()


@pytest.mark.parametrize(
    ("second", "revised"),
    [
        (("Ｓ　′", "Ｏ ＇", "改进后检出度", "Revised Risk Priority Number"), True),
        (("Ｓ ＇", "O’", "Dʹ", "RPN'"), True),
        (("Severity", "发生度", "Det", "风险优先数"), False),
    ],
)
def test_score_phase_survives_aliases_only_when_both_readings_agree(second, revised):
    from audit.checker_lib.uaes.fmea import _scan_score_layout
    from audit.checker_lib.uaes.tables import ScanSheet
    from audit.engine.rule_engine import RuleContext
    from openpyxl import Workbook

    sheet = Workbook().active
    sheet.append(["失效模式", "失效原因", "失效后果", "S'", "O′", "D'", "RPN′", "建议措施"])
    observed = {(1, c.column): (c.value, c.value) for c in sheet[1]}
    for col, label in enumerate(second, 4):
        observed[1, col] = (sheet.cell(1, col).value, label)
    layout = _scan_score_layout(ScanSheet(RuleContext(None, None), sheet, 1, {}, observed))
    assert not {"严重度", "频度", "探测度"} & layout.current.keys() and "RPN" not in layout.actions
    assert [layout.actions.get(name) for name in ("S'", "O'", "D'", "RPN'")] == ([4, 5, 6, 7] if revised else [None] * 4)


@pytest.mark.parametrize("phase", ["uninterrupted", "disputed_action", "unlabelled_span", "改进后", "′", "revised", "‘", "″"])
def test_score_phase_requires_positive_header_evidence_independent_of_later_actions(phase):
    from audit.checker_lib.uaes.fmea import _scan_score_layout
    from audit.checker_lib.uaes.tables import ScanSheet
    from audit.engine.rule_engine import RuleContext
    from openpyxl import Workbook

    head = ["失效模式", "失效原因", "失效后果", "预防控制", "探测控制"]
    scores = ["严重度", "频度", "探测度", "RPN"]
    if phase == "unlabelled_span":
        tail = [None] * 5 + scores
    elif phase in {"uninterrupted", "disputed_action"}:
        tail = scores + ["采取的措施" if phase == "disputed_action" else None]
    else:
        tail = [name + phase if phase in ("′", "‘", "″") else phase + name for name in scores] + ["建议措施"]
    sheet = Workbook().active
    sheet.append([*head, *tail])
    observed = {(1, cell.column): (cell.value, cell.value) for cell in sheet[1] if cell.value}
    if phase == "disputed_action":
        observed[1, 10] += ("备注",)
    layout = _scan_score_layout(ScanSheet(RuleContext(None, None), sheet, 1, {}, observed))
    assert "采取的措施" not in layout.actions
    if phase in {"uninterrupted", "disputed_action"}:
        assert [layout.current[name] for name in scores[:3]] == [6, 7, 8] and layout.actions["RPN"] == 9
    else:
        assert not layout.current.keys() & set(scores) and "RPN" not in layout.actions
        if phase in ("‘", "″"):
            assert not {"S'", "O'", "D'", "RPN'"} & layout.actions.keys()
        elif phase != "unlabelled_span":
            assert [layout.actions[name] for name in ("S'", "O'", "D'", "RPN'")] == [6, 7, 8, 9]


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(
    ("span", "ratings", "unread"),
    [
        ("G3:H3", {"F3"}, {"频度", "探测度"}),
        ("F3:G3", {"H3"}, {"严重度", "频度"}),
        ("H3:I3", {"F3", "G3"}, {"探测度", "RPN"}),
        ("D3:E3", {"F3", "G3", "H3"}, {"预防控制", "探测控制"}),
    ],
)
def test_joined_fields_do_not_erase_an_independent_high_risk_or_supply_two_values(tmp_path, span, ratings, unread):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Undetermined, Violated
    from openpyxl import Workbook

    path = tmp_path / "joined.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "预防控制", "探测控制", "严重度", "频度", "探测度", "RPN", "建议措施", "责任人/目标完成日期", "采取的措施"])
    sheet.append(["划伤", "轻微外观", "刮擦", "物理防错", "人工抽检", 4, 4, 4, 64, "无", "无", "无"])
    sheet.append(["破损", "安全", "超压", "无", "人工抽检", 9, 4, 4, 144, "无", "无", "无"])
    sheet.merge_cells(span)
    sheet["A4"] = "改版理由"
    sheet.merge_cells("A4:L4")
    book.save(path)
    book.close()

    result = compare_row_values(path)
    assert result.status == "NG"
    assert {check.locator.cell for check in result.proof.target_checks} == {"F2", "G2", "H2", *ratings}
    (action,) = [o.defect for o in result.proof.outcomes if isinstance(o, Violated)]
    assert "建议措施" in action.requirement
    assert {"J3", "K3"} <= {s.locator.cell for s in action.sources}
    assert unread <= {o.gap.scope_label for o in result.proof.outcomes if isinstance(o, Undetermined)}


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("end", "expected"), [("K2", "PASS"), ("L2", "UNABLE")])
def test_a_wide_action_field_cannot_also_prove_an_independent_owner_and_deadline(tmp_path, end, expected):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Undetermined
    from openpyxl import Workbook

    path = tmp_path / "action.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "预防控制", "探测控制", "严重度", "频度", "探测度", "RPN", "建议措施", None, "责任人/目标完成日期", "采取的措施"])
    sheet.append(["破损", "安全", "超压", "无", "人工抽检", 9, 4, 4, 144, "增设限位器 2026-10-11", None, "李工 2026-10-11", "无"])
    sheet.merge_cells("J1:K1")
    sheet.merge_cells(f"J2:{end}")
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == expected
    if expected == "UNABLE":
        assert {"建议措施", "责任人", "目标日期"} <= {o.gap.scope_label for o in result.proof.outcomes if isinstance(o, Undetermined)}


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("joined", "expected"), [(False, "PASS"), (True, "UNABLE")])
def test_no_action_allows_blank_revisions_but_not_an_unassigned_printed_value(tmp_path, joined, expected):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from openpyxl import Workbook

    path = tmp_path / "inactive.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测控制", "RPN", "采取的措施", "S′", "O′", "D′", "RPN′"])
    sheet.append(["划伤", "轻微外观", "磨损", 2, 4, 4, "人工抽检", 32, "无"])
    if joined:
        sheet["J2"], sheet["K2"], sheet["L2"] = 2, 4, 8
        sheet.merge_cells("L2:M2")
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("printed", "expected"), [("47", "NG"), ("48", "UNABLE")])
def test_an_unread_revised_score_can_leave_a_provably_impossible_product(scanned_ratings, printed, expected):
    from audit.proofs import Undetermined, Violated, outcome_sources
    from audit.tools.scan_transcription import UNREADABLE

    proof, sites = scanned_ratings(("已加防护罩", "4", "3", UNREADABLE, printed))
    assert proof.status == expected
    assert any(sites[2, 13] in {s.locator for s in out.gap.sources} for out in proof.outcomes if isinstance(out, Undetermined))
    if printed == "47":
        (defect,) = [out for out in proof.outcomes if isinstance(out, Violated)]
        assert {s.locator for s in outcome_sources(defect)} == {sites[2, c] for c in (11, 12, 14)}


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("second", "expected"), [([], "PASS"), (["改造工装", None, "已改造工装", 9, 2, 3, 54], "NG"), (["改造工装", "王工 2026-10-12", "已改造工装", 9, 2, 3, 54], "PASS")])
def test_independent_recommendations_share_the_risk_but_not_an_unmerged_owner(tmp_path, second, expected):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Met, Violated
    from openpyxl import Workbook

    path = tmp_path / "actions.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "预防控制", "探测控制", "严重度", "频度", "探测度", "RPN", "建议措施", "责任人/目标完成日期", "采取的措施", "S′", "O′", "D′", "RPN′"])
    sheet.append(["破损", "安全", "超压", "物理防错", "人工抽检", 9, 4, 4, 144, "增加限位器", "李工 2026-10-11", "已加限位器", 9, 3, 3, 81])
    sheet.append([None] * 9 + second)
    for column in range(1, 10):
        sheet.merge_cells(start_row=2, start_column=column, end_row=3, end_column=column)
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == expected, result.suggestions
    positive = [{s.locator.cell for s in out.witnesses} for out in result.proof.outcomes if isinstance(out, Met) and out.point_id]
    assert any({"J2", "K2"} <= sites and sites & {"F2", "I2"} for sites in positive)
    assert any({"J3", "K3"} <= sites and sites & {"F2", "I2"} for sites in positive) == bool(second and expected == "PASS")
    if expected == "NG":
        (missing,) = [out.defect for out in result.proof.outcomes if isinstance(out, Violated)]
        cells = {s.locator.cell for s in missing.sources}
        assert "K3" in cells and "K2" not in cells


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("end", "expected"), [("I2", "NG"), ("J2", "UNABLE")])
def test_a_control_spanning_the_risk_column_cannot_prove_absence_or_matching_conditions(tmp_path, end, expected):
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.proofs import Undetermined
    from openpyxl import Workbook

    path = tmp_path / "controls.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["潜在失效模式", "潜在失效后果", "潜在失效原因", "预防控制", "严重度", "频度", "探测度", "探测控制", None, "RPN", "采取的措施"])
    sheet.append(["划伤", "轻微外观", "磨损", "物理防错", 2, 4, 4, "无", None, 32, "无"])
    sheet.append(["划伤", "轻微外观", "磨损", "物理防错", 2, 4, 10, "无", None, 80, "无"])
    sheet.merge_cells("H1:I1")
    sheet.merge_cells(f"H2:{end}")
    sheet.merge_cells("H3:I3")
    book.save(path)
    book.close()
    result = compare_row_values(path)
    assert result.status == expected, result.suggestions
    if expected == "UNABLE":
        assert {"探测控制", "RPN"} <= {o.gap.scope_label for o in result.proof.outcomes if isinstance(o, Undetermined)}

"""Fresh original files, not archived verdict strings: trace an independent process requirement to its operands."""

import json

import fitz
from audit.checkers.uaes.U07.checker import compare_row_values, cover_by_identity_and_keys, cover_by_keys, cover_by_number_and_name, require_citation_and_record
from audit.checkers.uaes.U16.checker import compare_symbols, cover_groups, require_imprint, require_marks_and_legend
from audit.contracts import AuditInput, GroupContextInput
from openpyxl import Workbook


def book(path, name, rows):
    with_workbook = Workbook()
    ws = with_workbook.active
    ws.title = name
    for row in rows:
        ws.append(row)
    with_workbook.save(path)
    with_workbook.close()
    return path


def batch(path, kind):
    item = AuditInput(audit_id="counterpart", file_url=str(path))
    return GroupContextInput(by_audit_id={item.audit_id: item}, by_doc_type={kind: [item]})


def points(result):
    assert result.status == "NG", result.suggestions
    assert result.diagnostic_points
    assert all(source in result.evidence.sources for point in result.diagnostic_points for source in point.sources)
    return result.diagnostic_points


def locs(point):
    return [json.loads(s.locator) for s in point.sources]


def test_citation_and_revision_have_independent_owners(tmp_path):
    path = tmp_path / "h.xlsx"
    rows = [["版本号", "修改日期", "修改内容", "修改人"], ["B", "2026-04-17", "变更加工参数"]]
    absent = points(require_citation_and_record(book(path, "记录", rows)))
    assert {p.point_id.split(":")[0] for p in absent} == {"lesson-citation", "revision-record"}
    rows[1].append("郑")
    (remain,) = points(require_citation_and_record(book(path, "记录", rows)))
    assert remain.point_id.startswith("lesson-citation")
    assert locs(remain)[0]["sheet"] == "记录"


def test_score_verified_cells_and_distinct_arithmetic_operands(tmp_path):
    path = tmp_path / "s.xlsx"
    head = ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测\nDetect", "RPN", "建议措施", "责任人/目标完成日期"]
    rows = [head, ["变形", "安全", "偏移", 11, 4, 10, "无探测措施", 1, "改造夹具", "郑 2026-04-30"], ["扭曲", "安全", "错位", 9, 4, 10, "无探测措施", 359, "增加销钉", "郑 2026-04-30"]]
    first = points(compare_row_values(book(path, "PFMEA A", rows)))
    limit = next(p for p in first if p.kind == "out_of_range")
    assert limit.value == 11 and limit.upper == 10 and locs(limit)[0]["cell"] == "D2"
    arithmetic = next(p for p in first if p.point_id.startswith("risk-product"))
    assert {site["cell"] for site in locs(arithmetic)} == {"H3", "D3", "E3", "F3"}
    rows[2][7] = 360
    assert [p.point_id for p in points(compare_row_values(book(path, "PFMEA A", rows)))] == [limit.point_id]


def test_feature_class_is_not_a_defect_owned_by_the_reference_document(tmp_path):
    part = ["零件号", "P-943"]
    pf = book(
        tmp_path / "study.xlsx", "PFMEA", [part, ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"], ["椭圆度", "3±1", "变形", "夹持偏移", 5, 4, 6, "CC"]]
    )
    counterpart = book(tmp_path / "list.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["椭圆度", "3±1", "SC"]])
    (mismatch,) = points(cover_by_identity_and_keys(pf, batch(counterpart, "T12")))
    assert mismatch.kind == "mismatch" and (mismatch.expected, mismatch.actual) == ("SC", "CC")
    assert [(site["sheet"], site["cell"]) for site in locs(mismatch)[:2]] == [("特殊特性清单", "C3"), ("PFMEA", "H3")]
    pg = book(tmp_path / "pg.xlsx", "PGQP1", [part, ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"], ["孔深", "SC", "光学仪", "13±1"]])
    (absent,) = points(cover_by_keys(pf, batch(pg, "E12")))
    assert absent.kind == "condition_failed"
    assert {(site["sheet"], site.get("cell")) for site in locs(absent)[:2]} == {("PGQP1", "A3"), ("PGQP1", "D3")}
    assert all(site["kind"] == "xlsx_range" and site["sheet"] == "PFMEA" for site in locs(absent)[2:])


def test_missing_step_keeps_source_and_checked_scope_without_a_fictitious_cell(tmp_path):
    pf = book(tmp_path / "analysis.xlsx", "PFMEA A", [["工序号", "项目/功能", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"], [12, "压接", "连接松脱", "夹持偏移", 5, 4, 6]])
    flow = book(tmp_path / "chart.xlsx", "过程流程图", [["STP工序号", "运输", "过程描述\nProcess description"], [12, None, "压接"], [58, "○", "淬火"]])
    (missing,) = points(cover_by_number_and_name(pf, batch(flow, "过程流程图")))
    assert [s.excerpt for s in missing.sources[:2]] == ["58", "淬火"]
    assert all(site["kind"] == "xlsx_range" and site["sheet"] == "PFMEA A" for site in locs(missing)[2:])


def test_flow_feature_is_on_the_operation_not_the_legend(tmp_path):
    path = tmp_path / "native.xlsx"
    rows = [["STP工序号", "加工", "过程描述\nProcess description", "产品特性", "标识Identification"], ["10", "○", "压接", "关键特性：耐压值", "K1"], ["注释Notes", "SC 特殊特性", "K1 关键工序"]]
    (feature,) = points(require_marks_and_legend(book(path, "过程流程图", rows)))
    assert [s["cell"] for s in locs(feature)] == ["D2"]
    rows[1][3] += " SC"
    assert require_marks_and_legend(book(path, "过程流程图", rows)).status == "PASS"


def test_flow_comparison_anchors_the_operation_and_legend(tmp_path):
    path = tmp_path / "inspection.xlsx"
    rows = [["STP工序号", "加工", "检验", "过程描述\nProcess description"], ["10", "○", None, "最终检验"], ["注释Notes", "○加工", "□检验"]]
    (error,) = points(compare_symbols(book(path, "过程流程图", rows)))
    assert error.point_id.startswith("inspection-symbol")
    assert {s.excerpt for s in error.sources} >= {"最终检验", "○加工"}
    rows[1][1:3] = [None, "□"]
    assert compare_symbols(book(path, "过程流程图", rows)).status == "PASS"


def test_closed_scope_exposes_each_missing_node_not_the_last_good_row(tmp_path):
    path = tmp_path / "terms.xlsx"
    rows = [["来料免检"], ["发运免检"], ["拟设置异常处理工序"]]
    result = cover_groups(book(path, "提交说明", rows))
    assert {p.point_id for p in points(result)} == {"node:异常处理", "node:成品仓储与交付"}
    assert all(locs(p) == [{"kind": "xlsx_range", "sheet": "提交说明", "start": "A1", "end": "A3", "file_version_id": path.name}] for p in result.diagnostic_points)
    rows.append(["无独立成品仓储段"])
    assert [p.point_id for p in points(cover_groups(book(path, "提交说明", rows)))] == ["node:异常处理"]


def test_unseen_imprint_is_not_a_closed_page_search(tmp_path, monkeypatch):
    path = tmp_path / "stamp.pdf"
    with fitz.open() as doc:
        for text in ("Flow chart", "Second sheet"):
            doc.new_page().insert_text((40, 50), text)
        doc.save(path)
    receipts = [True, False]

    def run():
        responses = iter(receipts)
        monkeypatch.setattr("audit.checker_lib.uaes.process_flow.Chart.transcribe", staticmethod(lambda *_: dict(fully_examined=next(responses), seal_present=False, controlled_stamp=False, bbox=[])))
        return require_imprint(path)

    open_result = run()
    assert open_result.status == "UNABLE" and not any(p.kind == "condition_failed" for p in open_result.diagnostic_points)
    receipts[1] = True
    (imprint,) = points(run())
    assert {s["page"] for s in locs(imprint)} == {1, 2}


def test_early_numeric_failure_does_not_claim_the_deferred_description_was_checked(tmp_path, monkeypatch):
    def not_called(*_):
        raise AssertionError("a decisive numerical defect must not add model reads")

    monkeypatch.setattr("audit.checkers.uaes.U07.checker.read_categories", not_called)
    rows = [["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN"], ["变形", "乘员受伤", "偏移", 5, 4, 4, 79]]
    result = compare_row_values(book(tmp_path / "risk.xlsx", "PFMEA", rows))
    (arithmetic,) = points(result)
    assert arithmetic.point_id.startswith("risk-product") and not result.diagnostic_complete


def test_missing_classification_requires_fully_identified_header_not_a_table_lookup_miss(tmp_path):
    path = tmp_path / "no-class.xlsx"
    rows = [["潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"], ["变形", "偏移", 5, 4, 6]]
    result = cover_by_identity_and_keys(book(path, "PFMEA", rows))
    (missing,) = points(result)
    assert missing.kind == "condition_failed" and missing.point_id.startswith("classification-column")
    assert [(s["sheet"], s["start"], s["end"]) for s in locs(missing)] == [("PFMEA", "A1", "E1")]
    assert not result.diagnostic_complete  # The cross-file comparisons have not run.
    rows[0].append("本厂缩写未确认")
    rows[1].append("△")
    result = cover_by_identity_and_keys(book(path, "PFMEA", rows))
    assert result.status == "NG" and not result.diagnostic_points and not result.diagnostic_complete


def test_every_unmarked_numbered_name_is_its_own_point(tmp_path):
    header = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    rows = [header, ["71#平行度5", "0.1", "超差", "夹持偏移", 5, 4, 6, "5"], ["72#垂直度5", "0.2", "超差", "夹持偏移", 5, 4, 6, None], ["73#位置度5", "0.3", "超差", "夹持偏移", 5, 4, 6, None]]
    found = points(cover_by_identity_and_keys(book(tmp_path / "marks.xlsx", "PFMEA", rows)))
    assert [p.point_id.split(":")[0] for p in found] == ["marked-row-classification"] * 2
    assert [[loc["cell"] for loc in locs(p)] for p in found] == [["A3", "H3"], ["A4", "H4"]]
    rows[2][-1] = "5"
    (remain,) = points(cover_by_identity_and_keys(book(tmp_path / "marks.xlsx", "PFMEA", rows)))
    assert [loc["cell"] for loc in locs(remain)] == ["A4", "H4"]

"""Native public-clause counterexamples; visual-substitution tests exercise receipt handling, not model accuracy."""

from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checker_lib.uaes.fmea import TABLES
from audit.checkers.uaes.U07.checker import compare_row_values, cover_by_identity_and_keys, cover_by_keys, cover_by_number_and_name, require_citation_and_record
from audit.checkers.uaes.U16.checker import compare_symbols, cover_groups, require_marks_and_legend
from audit.contracts import AuditInput, GroupContextInput
from audit.presets import preset_rule
from audit.proofs import ClauseProof
from documents.original import Original
from openpyxl import Workbook


def checked(clause, path, context=None):
    result = clause(path, context)
    if result.status == "ERR":
        assert result.proof is None
        return result

    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    verified = verify(clause, proof, path, context)
    assert verified.ok, verified.errors
    return result


def verify(clause, proof, path, context):
    leaf = {"PFMEA": "U07", "PFD": "U16"}[clause.identifier.split(":")[0]]
    rule = next(row for row in preset_rule("UAES", leaf).clauses if row.id == clause.identifier)
    paths = {path.name: path}
    for item in context.by_audit_id.values() if context else ():
        paths[item.audit_id] = Path(item.file_url)
        if version := (item.file_metadata or {}).get("file_version_id"):
            paths[version] = Path(item.file_url)

    return ProofChecker.verify_clause_proof(
        proof,
        target_version=path.name,
        allowed_versions=paths,
        rule_text=rule.text,
        text_reader=proof_text_reader(paths, group=context or GroupContextInput(by_audit_id={path.name: AuditInput(audit_id=path.name, file_url=str(path))})),
        field_criteria=clause.criteria_at((context or GroupContextInput()).audit_at),
    )


def write_book(path, *sheets):
    book = Workbook()
    for i, (name, rows) in enumerate(sheets):
        sheet = book.create_sheet(name) if i else book.active
        sheet.title = name
        for row in rows:
            sheet.append(row)
    book.save(path)
    book.close()
    return path


def batch(kind, path):
    item = AuditInput(audit_id="counterpart-native", file_url=str(path))
    return GroupContextInput(by_audit_id={item.audit_id: item}, by_doc_type={kind: [item]})


def test_complete_revision_after_thirty_partial_records(tmp_path):
    header = ["版本号", "修改日期", "修改内容", "修改人"]
    rows = [["经验教训：参考 TS-95 工单中的压接开裂投诉"], header, *([["A", "", "更改工艺", "李工"]] * 31), ["B", "2025-12-01", "修订压接", "赵工"]]
    result = checked(require_citation_and_record, write_book(tmp_path / "history.xlsx", ("履历", rows)))
    assert result.status == "PASS", result.suggestions
    assert any(s.excerpt == "修订压接" for s in result.evidence.sources)


@pytest.mark.parametrize(
    ("anchor", "has_revision", "expected"),
    [("D5", True, "NG"), ("B2", True, "UNABLE"), ("C9", True, "UNABLE"), ("D5", False, "NG")],
)
def test_pfmea_citation_and_revision_search_their_own_graphic_regions(tmp_path, anchor, has_revision, expected):
    from openpyxl.drawing.image import Image
    from PIL import Image as Raster

    path = tmp_path / "study.xlsx"
    image = tmp_path / "annotation.png"
    Raster.new("RGB", (4, 4), "black").save(image)
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    sheet.append(["版本号", "修改日期", "修改内容", "修改人"])
    sheet.append(["A", "2026-12-01", "变更尺寸", "测试" if has_revision else None])
    sheet.append([])
    sheet.append(ANALYSIS)
    sheet.append(["工序10", "尺寸", "偏移", "夹具定位", 5, 3, 4])
    sheet.append(["工序20", "角度", "超差", "旋转", 5, 3, 4])
    sheet.append(["附件"])
    sheet.add_image(Image(image), anchor)
    book.save(path)
    book.close()

    item = checked(require_citation_and_record, path)
    assert item.status == expected, item.suggestions
    defects = [outcome.defect for outcome in item.proof.outcomes if outcome.kind == "violated"]
    if anchor == "D5":
        (defect,) = defects
        assert defect.point_id.startswith("lesson-citation:")
        assert {s.locator.start for s in defect.sources} == {"A1", "A7"}
        assert ("修改记录检索未完成" in item.suggestions) == (not has_revision)
    else:
        assert not defects
        assert anchor in item.suggestions
    assert any(outcome.kind == "met" and "修改记录有效" in outcome.summary for outcome in item.proof.outcomes) == has_revision


@pytest.mark.parametrize("layout", ["adjacent", "parallel", "footer"])
def test_pfmea_revision_rows_belong_to_the_change_history(tmp_path, layout):
    citation = ["经验教训：参考 TS-95 工单中的压接开裂投诉"]
    labels = ["版本号", "修改日期", "修改内容", "修改人"]
    revision = ["A", "2026-12-01", "变更尺寸", "李工"]
    operation = ["工序10", "尺寸", "偏移", "夹具定位", 5, 3, 4, "SC"]
    if layout == "adjacent":
        rows = [citation, labels, [*revision[:3], None], ["质量资料"], ANALYSIS, operation]
    elif layout == "parallel":
        rows = [citation, [*ANALYSIS, *labels], [*operation, *revision]]
    else:
        rows = [citation, ANALYSIS, operation, revision, labels]

    result = checked(require_citation_and_record, write_book(tmp_path / "pfmea.xlsx", ("PFMEA", rows)))
    if layout == "adjacent":
        assert result.status == "NG", result.suggestions
        assert [p.point_id.split(":")[0] for p in result.proof.proof_points()] == ["revision-record"]
    else:
        assert result.status == "PASS", result.suggestions
        revision_sources = next(o.witnesses for o in result.proof.outcomes if o.kind == "met" and "修改记录有效" in o.summary)
        assert {s.excerpt for s in revision_sources} == set(revision)


@pytest.mark.parametrize(("header", "expected"), [(True, "UNABLE"), (False, "NG")])
def test_pfmea_ambiguous_lesson_is_relevant_only_in_the_citation_scope(tmp_path, header, expected):
    vague = "参考以往经验"
    rows = [
        ["版本号", "修改日期", "修改内容", "修改人"],
        ["A", "2026-12-01", "变更尺寸", "李工"],
        [vague if header else "质量资料"],
        ANALYSIS,
        ["工序10", "尺寸", "偏移", "夹具定位" if header else vague, 5, 3, 4, "SC"],
    ]
    result = checked(require_citation_and_record, write_book(tmp_path / "pfmea.xlsx", ("PFMEA", rows)))
    assert result.status == expected, result.suggestions
    assert ("笼统的经验表述" in result.suggestions) == header


@pytest.mark.parametrize(("later_operation", "expected"), [(False, "UNABLE"), (True, "NG")])
def test_pfmea_covers_later_flow_steps_after_an_unreadable_number(tmp_path, later_operation, expected):
    flow_rows = [["STP工序号", "过程描述\nProcess description"], ["57", "压接"], ["代号待核", "超声探伤"]]
    if later_operation:
        flow_rows.append(["80", "喷漆"])
    flow = write_book(tmp_path / "flow.xlsx", ("过程流程图", flow_rows))
    pfmea = write_book(
        tmp_path / "analysis.xlsx",
        ("PFMEA", [["工序号", "项目/功能", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"], ["57", "压接", "偏移", "定位", 5, 3, 4]]),
    )
    item = checked(cover_by_number_and_name, pfmea, batch("过程流程图", flow))
    assert item.status == expected, item.suggestions
    assert any("第3行" in gap.reason and "超声探伤" in gap.reason for gap in item.proof.scope.unread)
    if later_operation:
        assert any("喷漆" in o.defect.observation for o in item.proof.outcomes if o.kind == "violated")


@pytest.mark.parametrize(("taken", "priority", "expected"), [("已完成设计变更", "H", "PASS"), ("调整夹具，无设计变更", "H", "NG"), ("已完成设计变更", "H/L", "NG"), ("拟修改设计", "H", "UNABLE")])
def test_actual_change_and_single_action_priority(tmp_path, taken, priority, expected):
    headers = ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测\nDetect", "行动优先级", "建议措施", "责任人/目标完成日期", "采取的措施", "S", "O", "D"]
    values = ["变形", "安全", "装夹偏移", 9, 4, 10, "无探测措施", priority, "增加定位肩", "王工 2026-05-01", taken, 6, 4, 10]
    result = checked(compare_row_values, write_book(tmp_path / "risk.xlsx", ("PFMEA A", [headers, [], [], values])))
    assert result.status == expected, result.suggestions


DEFINITION = ["项目名称", "P940"]
PART = ["零件号", "P-786"]
ANALYSIS = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]


@pytest.mark.parametrize(("definition", "sign", "expected"), [("ZQ 表示重要特性，与 SC 等价", "SC", "PASS"), ("ZQ 表示重要特性，与 SC 等价", "CC", "NG"), ("相关文件可能涉及 ZQ", "ZQ", "UNABLE")])
def test_symbol_meaning_is_from_this_list_only(tmp_path, definition, sign, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, DEFINITION, ANALYSIS, ["椭圆度", "3±1", "口部椭圆", "偏移", 5, 4, 6, sign]]))
    scl = write_book(tmp_path / "list.xlsx", ("特殊特性清单", [PART, DEFINITION, ["图例：" + definition], ["特殊特性名称", "特性值", "特性类别"], ["椭圆度", "3±1", "ZQ"]]))
    result = checked(cover_by_identity_and_keys, pf, batch("T12", scl))
    assert result.status == expected, result.suggestions
    if expected == "PASS":
        assert any(s.excerpt and definition in s.excerpt and s.file_version_id == "counterpart-native" for s in result.evidence.sources)


@pytest.mark.parametrize(("target_spec", "expected"), [("3±1", "PASS"), ("3±2", "NG")])
def test_quality_plan_joins_name_and_spec_and_reads_its_class(tmp_path, target_spec, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", target_spec, "椭圆度", "夹持偏移", 5, 4, 6, "SC"]]))
    pg = write_book(tmp_path / "plan.xlsx", ("PGQP1", [PART, ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"], ["椭圆度", "SC", "光学仪", "3±1"]]))
    result = checked(cover_by_keys, pf, batch("E12", pg))
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize("submitted", [False, True])
def test_quality_plan_supply_defects_are_verified(tmp_path, submitted):
    study = write_book(tmp_path / "study.xlsx", ("PFMEA", [PART, ANALYSIS, ["椭圆度", "3±1", "椭圆度", "夹持偏移", 5, 4, 6, "SC"]]))
    context = None
    if submitted:
        headers = ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"]
        plan = write_book(tmp_path / "plan.xlsx", ("PGQP1", [["零件号：P-111"], headers, ["椭圆度", "SC", "光学仪", "3±1"]]))
        context = batch("E12", plan)

    result = checked(cover_by_keys, study, context)
    (defect,) = result.proof.proof_points()
    assert result.status == "NG" and defect.kind == "supply_defect"
    assert defect.mode == ("wrong_part" if submitted else "missing")
    if submitted:
        assert defect.part_number == "P-786"
        assert defect.found_part_number == "P-111"
        assert defect.sources[0].excerpt == "零件号：P-111"


def test_an_absent_process_flow_is_not_applicable(tmp_path):
    study = write_book(tmp_path / "study.xlsx", ("PFMEA", [["工序号", *ANALYSIS], ["10", "压接", "", "连接松脱", "夹持偏移", 5, 4, 6, "SC"]]))
    result = checked(cover_by_number_and_name, study)
    assert result.status == "NA"
    assert result.proof.outcomes[0].kind == "not_applicable"


@pytest.mark.parametrize(("desc", "expected"), [("转运", "PASS"), ("转运中同步热处理：固溶淬火", "NG")])
def test_only_a_pure_move_is_exempt(tmp_path, desc, expected):
    pf = write_book(tmp_path / "study.xlsx", ("PFMEA", [["工序号", *ANALYSIS], ["10", "压接", "", "连接松脱", "夹持偏移", 5, 4, 6, "SC"]]))
    flow = write_book(tmp_path / "flow.xlsx", ("过程流程图", [["STP工序号", "运输", "过程描述\nProcess description"], ["10", None, "压接"], ["20", "○", desc]]))
    result = checked(cover_by_number_and_name, pf, batch("过程流程图", flow))
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("symbol", "expected"), [(" SC", "PASS"), ("", "NG")])
def test_a_legend_is_not_an_operation_characteristic(tmp_path, symbol, expected):
    rows = [
        ["STP工序号", "加工", "过程描述\nProcess description", "产品特性", "标识Identification"],
        ["10", "○", "压接", "关键特性：耐压值" + symbol, "K1"],
        ["注释Notes", "SC 特殊特性", "K1 关键工序"],
    ]
    result = checked(require_marks_and_legend, write_book(tmp_path / "native.xlsx", ("过程流程图", rows)))
    assert result.status == expected, result.suggestions


def test_undecoded_operation_mark_is_a_read_gap(tmp_path):
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "=B3", "压接"], ["20", "○", "装配"], ["注释Notes", "K 关键工序"]]
    result = checked(require_marks_and_legend, write_book(tmp_path / "formula.xlsx", ("过程流程图", rows)))
    assert result.status == "UNABLE"
    assert all(point.kind == "unread_gap" for point in result.proof.proof_points())
    assert any(point.scope_label == "关键工序标记" for point in result.proof.proof_points())


def test_unread_revision_field_cannot_prove_the_absence_of_an_input_or_record(tmp_path):
    rows = [["版本号", "修改日期", "修改内容", "修改人"], ["B", "2026-04-17", "=A1", "郑"]]
    result = checked(require_citation_and_record, write_book(tmp_path / "unknown.xlsx", ("变更履历", rows)))
    assert result.status == "UNABLE"
    assert all(point.kind == "unread_gap" for point in result.proof.proof_points())


def test_unread_key_mark_layout_returns_a_proof_gap(tmp_path):
    path = write_book(tmp_path / "layout.xlsx", ("过程流程图", [["STP工序号", "过程描述"], ["10", "压接"]]))
    result = checked(require_marks_and_legend, path)
    assert result.status == "UNABLE"
    (gap,) = result.proof.proof_points()
    assert gap.kind == "unread_gap" and gap in result.proof.scope.unread


@pytest.mark.parametrize(("code", "expected"), [("PQ", "PASS"), ("DX", "NG"), ("XY", "NG")])
def test_controlled_code_and_legend_across_native_sheets(tmp_path, code, expected):
    header = ["STP工序号", "过程分类代码", "过程描述\nProcess description"]
    rows = [header, ["10", code, "成品检验"], ["注释Notes", "受控制图标准 DOC-77", "PQ＝□检验；DX＝○加工"]]
    second = [header, ["20", "DX", "压接"]]
    result = checked(compare_symbols, write_book(tmp_path / "flow.xlsx", ("过程流程图A", rows), ("过程流程图B", second)))
    assert result.status == expected, result.suggestions


@pytest.mark.parametrize(("middle", "last_code", "expected"), [("备注", "XY", "NG"), ("备注", "PQ", "PASS"), ("注塑", "PQ", "UNABLE")])
def test_flow_symbol_search_reads_beyond_a_note_or_unclassified_step(tmp_path, middle, last_code, expected):
    rows = [
        ["STP工序号", "过程分类代码", "过程描述\nProcess description"],
        ["10", "PQ", "成品检验"],
        [middle, "", "交接班说明" if middle == "备注" else "成型"],
        ["20", last_code, "成品检验"],
        ["注释Notes", "受控制图标准 DOC-77", "PQ＝□检验；DX＝○加工"],
    ]
    result = checked(compare_symbols, write_book(tmp_path / "flow.xlsx", ("过程流程图", rows)))
    assert result.status == expected, result.suggestions
    if expected == "NG":
        assert any("XY" in o.defect.observation and "工序20" in o.defect.observation for o in result.proof.outcomes if o.kind == "violated")
    if expected == "UNABLE":
        assert any("第3行" in gap.reason and "注塑" in gap.reason for gap in result.proof.scope.unread)


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        ("不设独立异常处理工序", "PASS"),
        ("拟不设独立异常处理工序，尚未获准，现行流程正常执行", "NG"),
        ("不设独立异常处理工序的申请已被驳回", "UNABLE"),
        ("参见《不设独立异常处理工序审批流程》", "UNABLE"),
        ("不同意不设独立异常处理工序", "UNABLE"),
    ],
)
def test_effective_and_proposed_exemptions(tmp_path, note, expected):
    rows = [["来料免检"], ["发运免检"], ["单件试制无成品仓储"], [note]]
    result = checked(cover_groups, write_book(tmp_path / "declarations.xlsx", ("提交说明", rows)))
    assert result.status == expected, result.suggestions
    if expected == "PASS":
        assert {getattr(s.locator, "cell", None) for s in result.evidence.sources} >= {"A1", "A2", "A3", "A4"}


@pytest.mark.parametrize(("used", "coverage", "expected"), [("□", True, "PASS"), ("○", True, "NG"), ("?", False, "UNABLE")])
def test_pdf_symbols_are_compared_in_code_against_located_legend(tmp_path, monkeypatch, used, coverage, expected):
    path = tmp_path / "diagram.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((40, 50), "Flow diagram, station 70 final inspection")
        doc.save(path)
    receipt = {
        "operations_fully_examined": True,
        "legend_fully_examined": coverage,
        "standard_references": [],
        "operations": [
            {"step": "70", "description": "最终检验", "activity_label": "", "form": "glyph", "marks": [used], "quote": "70 最终检验 " + used, "bbox": [50, 95, 490, 145], "marks_fully_examined": True}
        ],
        "legend": [{"mark": mark, "glyph": mark, "activity": name, "quote": f"{mark} {name}", "bbox": [50, y, 300, y + 20]} for mark, name, y in [("□", "检验", 225), ("○", "加工", 250)]],
    }
    # A degenerate mark cannot prove either a pass or a defect. Re-read the same page once.
    invalid = {**receipt, "operations": [{**receipt["operations"][0], "bbox": [50, 95, 50, 145]}]}
    answers = iter([invalid, receipt])
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: next(answers))
    result = checked(compare_symbols, path)
    assert next(answers, None) is None
    assert result.status == expected, result.suggestions
    assert any(s.excerpt == f"70 最终检验 {used}" and getattr(s.locator, "page", None) == 1 for s in result.evidence.sources)


@pytest.mark.parametrize(("lane", "expected"), [("活动", "UNABLE"), ("加工", "NG")])
@pytest.mark.parametrize("source", ["native", "page"])
def test_same_broad_legend_is_not_an_independent_activity_type(tmp_path, monkeypatch, lane, expected, source):
    if source == "native":
        rows = [
            ["STP工序号", lane, "检验", "过程描述\nProcess description"],
            ["10", "○", None, "磨削"],
            ["20", "△", None, "压接"],
            ["30", None, "□", "最终检验"],
            ["注释Notes", "○工位", "△工位", "□检验"],
        ]
        path = write_book(tmp_path / "chart.xlsx", ("过程流程图", rows))
    else:
        path = tmp_path / "chart.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_text((40, 50), "Process chart")
            doc.save(path)
        entries = [("磨削", lane, "○", "工位"), ("压接", lane, "△", "工位"), ("最终检验", "检验", "□", "检验")]
        receipt = {
            "operations_fully_examined": True,
            "legend_fully_examined": True,
            "standard_references": [],
            "operations": [
                {
                    "step": str(i),
                    "description": desc,
                    "activity_label": label,
                    "form": "checked_lane",
                    "marks": [mark],
                    "quote": f"{i} {desc} {label} {mark}",
                    "bbox": [20, i * 10, 500, i * 10 + 8],
                    "marks_fully_examined": True,
                }
                for i, (desc, label, mark, _) in enumerate(entries, 1)
            ],
            "legend": [{"mark": mark, "glyph": mark, "activity": name, "quote": f"{mark} {name}", "bbox": [30, 400 + i * 10, 300, 408 + i * 10]} for i, (_, _, mark, name) in enumerate(entries)],
        }
        monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: receipt)
    result = checked(compare_symbols, path)
    assert result.status == expected, result.suggestions
    # A table names the lane a symbol stands in; a page reading names the operation's own activity.
    conflict = "“加工”栏中的工序用了不同符号" if source == "native" else "实际工序的活动类别同为"
    assert ("不能据此判符号混用" if expected == "UNABLE" else conflict) in result.suggestions


def write_flow_pdf(path, *tables):
    with fitz.open() as document:
        page = document.new_page()
        for grid, y in zip(tables, (40, 260), strict=False):
            width, height, left = 145, 34, 30
            columns = len(grid[0])
            for i in range(columns + 1):
                x = left + i * width
                page.draw_line((x, y), (x, y + len(grid) * height))
            for j in range(len(grid) + 1):
                top = y + j * height
                page.draw_line((left, top), (left + columns * width, top))
            for j, row in enumerate(grid):
                for i, word in enumerate(row):
                    page.insert_text((left + i * width + 4, y + j * height + 20), word, fontname="china-s", fontsize=11)
        document.save(path)
    return path


@pytest.mark.parametrize(
    ("extra_tables", "study_steps", "expected"),
    [
        ([["工序号", "过程描述"], ["68", "研磨"]], [57], "NG"),
        ([["工序号", "过程描述", "产品特性"], ["68 / 69", "研磨", "粗糙度"]], [57, 68], "NG"),
        ([["工序号", "过程描述"], ["68 / 69", "研磨"]], [57, 68, 69], "PASS"),
        ([["工序号", "工序示意"], ["68", "研磨"]], [57], "UNABLE"),
        ([["工序号", "过程描述"], ["68 ?", "研磨"]], [57], "UNABLE"),
        ([["工序号", "过程描述"], ["68", "研磨"], ["69 ?", "打磨"]], [57], "NG"),
    ],
)
def test_native_pdf_selects_every_relevant_table_and_number(tmp_path, extra_tables, study_steps, expected):
    pdf = write_flow_pdf(tmp_path / "flow.pdf", [["工序号", "过程描述", "产品特性"], ["57", "压接", "外径"]], extra_tables)
    study = write_book(
        tmp_path / "analysis.xlsx",
        ("PFMEA A", [["工序号", *ANALYSIS], *[[step, "压接" if step == 57 else "研磨", "", "压接脱出" if step == 57 else "尺寸偏差", "定位失误", 8, 3, 4, ""] for step in study_steps]]),
    )
    result = checked(cover_by_number_and_name, study, batch("过程流程图", pdf))
    assert result.status == expected, result.suggestions
    if expected == "NG":
        assert any(s.excerpt == "研磨" and getattr(s.locator, "page", None) == 1 and getattr(s.locator, "region", ())[:2] == (175, 294) for s in result.evidence.sources)


def test_native_pfmea_step_cites_each_operand_in_its_own_cell(tmp_path):
    path = write_flow_pdf(tmp_path / "study.pdf", [["工序号", "项目/功能", "失效模式"], ["57", "压接", "端子脱出"], ["68", "研磨", "尺寸偏差"]])
    doc = Original("study", path)
    submission = AuditInput(audit_id="study", file_url=str(path))
    with TABLES(doc, GroupContextInput(by_audit_id={"study": submission})) as (read, _finish):
        steps, gaps = read.pdf_step_items()
        assert not gaps
        (item,) = steps["57"]
        read.at(item, "工序号", "功能", "失效模式")
        sources = read.facts.reads.sources
        assert {s.excerpt.strip() for s in sources} == {"57", "压接", "端子脱出"}
        assert len({s.locator for s in sources}) == 3
        original_text = proof_text_reader({"study": path})
        for source in sources:
            assert original_text("study", source.locator).strip() == source.excerpt.strip()


def test_native_pdf_rejects_a_proof_for_another_process_at_the_same_path(tmp_path):
    path = write_flow_pdf(tmp_path / "flow.pdf", [["工序号", "过程描述"], ["68", "研磨"]])
    study = write_book(tmp_path / "analysis.xlsx", ("PFMEA A", [["工序号", *ANALYSIS], [57, "压接", "", "压接脱出", "定位失误", 8, 3, 4, ""]]))
    item = AuditInput(audit_id="counterpart", file_url=str(path), file_metadata={"file_version_id": "frozen-flow"})
    context = GroupContextInput(by_audit_id={item.audit_id: item}, by_doc_type={"过程流程图": [item]})
    before = checked(cover_by_number_and_name, study, context)
    assert before.status == "NG", before.suggestions
    path.unlink()
    write_flow_pdf(path, [["工序号", "过程描述"], ["57", "压接"]])
    after = checked(cover_by_number_and_name, study, context)
    assert after.status == "PASS", after.suggestions
    assert not verify(cover_by_number_and_name, before.proof, study, context).ok


def test_unreadable_pdf_does_not_erase_a_known_missing_step_in_another_original(tmp_path):
    valid = write_flow_pdf(tmp_path / "flow.pdf", [["工序号", "过程描述"], ["68", "研磨"]])
    corrupted = tmp_path / "damaged.pdf"
    corrupted.write_text("not a PDF")
    study = write_book(tmp_path / "analysis.xlsx", ("PFMEA A", [["工序号", *ANALYSIS], [57, "压接", "", "压接脱出", "定位失误", 8, 3, 4, ""]]))
    correct = AuditInput(audit_id="counterpart", file_url=str(valid))
    broken = AuditInput(audit_id="damaged", file_url=str(corrupted))
    for files in ([correct, broken], [broken, correct]):
        context = GroupContextInput(by_audit_id={item.audit_id: item for item in files}, by_doc_type={"过程流程图": files})
        result = checked(cover_by_number_and_name, study, context)
        assert result.status == "NG", result.suggestions
        assert any(s.excerpt == "68" and getattr(s.locator, "page", None) == 1 for s in result.evidence.sources)


@pytest.mark.parametrize(
    ("remaining", "related", "expected"),
    [
        (False, "none", "NG"),
        (False, "unknown", "UNABLE"),
        (False, "unavailable", "UNABLE"),
        (False, "typed-unavailable", "UNABLE"),
        (False, "declaration", "PASS"),
        (False, "proposed", "NG"),
        (False, "typed-note", "PASS"),
        (False, "control-plan", "NG"),
        (True, "unavailable", "PASS"),
    ],
)
def test_pfd4_missing_node_depends_on_the_frozen_submission(tmp_path, remaining, related, expected):
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"], ["30", "○", "成品入库"]]
    if remaining:
        rows.append(["40", "○", "返工"])
    flow = write_book(tmp_path / "flow.xlsx", ("过程流程图", rows))
    primary = AuditInput(audit_id=flow.name, file_url=str(flow))
    items = {primary.audit_id: primary}
    if related in {"unknown", "declaration", "proposed", "typed-note", "control-plan"}:
        path = write_book(
            tmp_path / "other.xlsx",
            ("提交说明" if related not in {"unknown", "control-plan"} else "附件", [["不设独立异常处理工序" if related in {"declaration", "typed-note"} else "拟不设独立异常处理工序"]]),
        )
        items[path.name] = AuditInput(audit_id=path.name, file_url=str(path))
    context = GroupContextInput(
        by_audit_id=items,
        by_doc_type={"控制计划": [items["other.xlsx"]]} if related in {"typed-note", "control-plan"} else {},
        unavailable_files={"lost": None if related == "unavailable" else "控制计划"} if related in {"unavailable", "typed-unavailable"} else {},
    )
    result = checked(cover_groups, flow, context)
    assert result.status == expected
    if related == "proposed":
        (defect,) = (outcome.defect for outcome in result.proof.outcomes if outcome.kind == "violated")
        assert defect.point_id == "node:异常处理"
        assert any(s.file_version_id == "other.xlsx" and s.locator.start == "A1" for s in defect.sources)
    if related in {"declaration", "typed-note"}:
        assert any(s.file_version_id == "other.xlsx" and s.locator.cell == "A1" for s in result.evidence.sources)
    if expected == "UNABLE":
        assert not any(o.kind == "violated" for o in result.proof.outcomes)


@pytest.mark.parametrize(("statement", "expected"), [("不设独立异常处理工序", "PASS"), ("不设独立异常处理工序的说法不成立", "UNABLE"), ("拟不设独立异常处理工序", "NG")])
def test_submission_note_uses_the_same_statement_and_scope_as_the_flow(tmp_path, statement, expected):
    flow = write_book(tmp_path / "flow.xlsx", ("提交说明", [["来料免检"], ["发运免检"], ["整批直发无独立仓储段"]]))
    note = tmp_path / "note.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((20, 60), "提交说明", fontname="china-s")
        doc.new_page().insert_text((20, 60), statement, fontname="china-s")
        doc.save(note)
    primary = AuditInput(audit_id=flow.name, file_url=str(flow))
    related = AuditInput(audit_id=note.name, file_url=str(note), file_metadata={"original_filename": "提交说明.pdf"})
    result = checked(cover_groups, flow, GroupContextInput(by_audit_id={flow.name: primary, note.name: related}))
    assert result.status == expected
    cited = [source for source in result.evidence.sources if source.file_version_id == note.name]
    if expected == "PASS":
        assert [(source.locator.page, source.excerpt) for source in cited] == [(2, statement)]
    if expected == "NG":
        assert {source.locator.page for source in cited} == {1, 2}
